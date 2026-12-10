"""Root-only HTTPS pull provisioning. No manifest supplied code is executed.

The HTTPS API is the trust anchor for artifact digests; it must authenticate the
device before returning a manifest. All wire-format adaptation lives in PullSchema.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import shutil
import ssl
import stat
import subprocess
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

from bootstrap_install import unpack_payload

API = "/api/v1/pull"
MAX_DOWNLOAD = 100 * 1024 * 1024
CONFIG_ROOT = Path("/etc/ztd")
STATE_ROOT = Path("/var/lib/ztd-bootstrap")
HUBBRAIN_STAGED_ROOT = Path("/opt/ztd/hubbrain-staged")
HUBBRAIN_STATUS_PATH = Path("/etc/ztd/hubbrain-status.json")


def same_origin(base: str, reference: str) -> str:
    """Reject downgrade, credentials, fragments, and cross-origin URLs."""
    origin = urllib.parse.urlsplit(base)
    target = urllib.parse.urlsplit(urllib.parse.urljoin(base + "/", reference))
    if (
        origin.scheme != "https"
        or not origin.hostname
        or origin.username
        or origin.password
        or target.scheme != "https"
        or target.username
        or target.password
        or target.fragment
        or target.hostname != origin.hostname
        or (target.port or 443) != (origin.port or 443)
    ):
        raise ValueError("Only same-origin HTTPS URLs without userinfo are allowed")
    return urllib.parse.urlunsplit(target)


def protected_directory(path: Path, owner: int | None = 0) -> None:
    """Require protected ancestors and a real, private directory (Linux runtime)."""
    if os.name != "nt":
        for parent in [*reversed(path.absolute().parents), path]:
            if not parent.exists() and not parent.is_symlink():
                continue
            info = parent.lstat()
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                raise ValueError("Protected path contains a non-directory or symlink")
            if owner is not None and (info.st_uid != owner or info.st_mode & 0o022):
                raise ValueError(
                    "Protected path must be root-owned and not writable by others"
                )
    elif path.is_symlink():
        raise ValueError("Protected directory cannot be a symlink")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.chmod(0o700)


def atomic_write(path: Path, content: bytes, mode: int = 0o600) -> None:
    """Persist content with fsync + rename inside an already protected directory."""
    if path.is_symlink():
        raise ValueError("Refusing symlink destination")
    fd, name = tempfile.mkstemp(prefix=".new-", dir=path.parent)
    try:
        os.chmod(name, mode)
        with os.fdopen(fd, "wb") as output:
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
        os.replace(name, path)
        if os.name != "nt":
            directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def configuration_directory(path: Path, owner: int | None = 0) -> None:
    """Protected but traversable public CA parent; credentials remain file mode600."""
    protected_directory(path, owner)
    path.chmod(0o755)


class StateStore:
    """Durable credentials and retry checkpoints, never stored in shared staging."""

    def __init__(self, directory: Path, owner: int | None = 0) -> None:
        protected_directory(directory, owner)
        self.directory = directory
        self.path = directory / "state.json"
        self.owner = owner

    def load(self) -> dict[str, Any]:
        if self.path.is_symlink():
            raise ValueError("State cannot be a symlink")
        if not self.path.exists():
            return {}
        info = self.path.stat()
        if os.name != "nt" and (
            info.st_mode & 0o077
            or (self.owner is not None and info.st_uid != self.owner)
        ):
            raise ValueError("State must be owner-only")
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            # Invalid wire value, not a caller's programming error.
            raise ValueError("Invalid state")  # noqa: TRY004
        return data

    def save(self, data: dict[str, Any]) -> None:
        atomic_write(self.path, json.dumps(data, sort_keys=True).encode())


def extract_agent(payload: bytes, digest: str, destination: Path) -> None:
    """Verify digest before creation, then unpack into a new private directory."""
    if not re.fullmatch("[a-f0-9]{64}", digest) or not hmac.compare_digest(
        hashlib.sha256(payload).hexdigest(), digest
    ):
        raise ValueError("Agent payload digest mismatch")
    with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as archive:
        total = 0
        for count, member in enumerate(archive, start=1):
            total += member.size
            if count > 128 or total > MAX_DOWNLOAD:
                raise ValueError("Agent archive exceeds extraction budget")
    destination.mkdir(mode=0o700, exist_ok=False)
    try:
        unpack_payload(payload, digest, destination)
    except BaseException:
        shutil.rmtree(destination)
        raise


def environment(values: dict[str, str]) -> bytes:
    """Render literal systemd EnvironmentFile values, not shell commands."""
    lines = []
    for key, value in values.items():
        if not re.fullmatch("[A-Z][A-Z0-9_]*", key) or any(
            ord(char) < 32 or ord(char) == 127 for char in value
        ):
            raise ValueError("Invalid environment value")
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        lines.append(f'{key}="{escaped}"')
    return ("\n".join(lines) + "\n").encode()


def extract_hubbrain(payload: bytes, digest: str, destination: Path) -> None:
    """Stage only the known official pinned source; never execute its scripts."""
    if not hmac.compare_digest(hashlib.sha256(payload).hexdigest(), digest):
        raise ValueError("HubBrain digest mismatch")
    allowed = {
        "AGENTS.md",
        "CheckSecv5.sh",
        "Dockerfile",
        "README.txt",
        "filter.py",
        "main.py",
        "requirements.txt",
        "test_edge_resilience.py",
        "test_telemetry_filter.py",
    }
    with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as archive:
        members: list[tarfile.TarInfo] = []
        total = 0
        for member in archive:
            total += member.size
            if len(members) >= 32 or total > MAX_DOWNLOAD:
                raise ValueError("HubBrain archive exceeds extraction budget")
            members.append(member)
        seen: set[str] = set()
        for member in members:
            if (
                member.name not in allowed
                or not member.isfile()
                or member.name in seen
                or member.size > 10_000_000
            ):
                raise ValueError("Unsafe HubBrain source member")
            seen.add(member.name)
        destination.mkdir(mode=0o700, exist_ok=False)
        for member in members:
            content = archive.extractfile(member)
            if content is None:
                raise ValueError("Missing HubBrain source content")
            atomic_write(destination / member.name, content.read(), 0o644)


def retry_delay(attempt: int) -> int:
    """Bounded backoff, including corrupt/unbounded retry counters."""
    return int(min(5 * 2 ** min(max(attempt, 0), 6), 300))


def initial_state(imported: dict[str, Any]) -> dict[str, Any]:
    """Validate downloaded initialization metadata before persisting credentials."""
    if set(imported) - {
        "profile_id",
        "device_id",
        "origin",
        "provisioning_url",
        "enrollment_token",
        "expires_at",
    }:
        raise ValueError("Unexpected initialization config fields")
    origin = imported.get("provisioning_url", imported.get("origin", ""))
    client = HTTPSClient(origin)
    if "origin" in imported and imported["origin"] != origin:
        raise ValueError("Conflicting origins")
    if not re.fullmatch(r"raspi-[a-z0-9-]{3,20}", imported.get("device_id", "")):
        raise ValueError("Invalid assigned device identity")
    token = imported.get("enrollment_token", "")
    if (
        not isinstance(token, str)
        or not 32 <= len(token) <= 256
        or any(ord(c) < 33 for c in token)
    ):
        raise ValueError("Invalid authorization token")
    profile = imported.get("profile_id", "")
    if not isinstance(profile, str) or not 1 <= len(profile) <= 36:
        raise ValueError("Invalid profile ID")
    return {
        "origin": client.origin,
        "device_id": imported["device_id"],
        "profile_id": profile,
        "enrollment_token": token,
        "device_credential": secrets.token_urlsafe(32),
        "stage": "new",
        "hostname": imported["device_id"],
        "capabilities": {"bootstrap": "https-pull"},
    }


def resume_initialization(
    imported: dict[str, Any], store: StateStore
) -> dict[str, Any]:
    """Replay service activation without rotating identity or enrolled credential."""
    proposed = initial_state(imported)
    existing = store.load()
    if existing:
        for key in ("profile_id", "device_id", "origin", "enrollment_token"):
            if existing.get(key) != proposed[key]:
                raise ValueError(
                    "Initialization does not match durable device authorization"
                )
        return existing
    return proposed


def validate_runtime_tree(root: Path) -> None:
    """Reject pre-existing links or non-root mutable release contents."""
    for path in [root, *root.rglob("*")]:
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode) or not (
            stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)
        ):
            raise ValueError("Runtime tree must contain only regular files/directories")
        if os.name != "nt" and (info.st_uid != 0 or info.st_mode & 0o022):
            raise ValueError("Runtime tree must be root-owned and protected")


def validate_broker_config(root: Path) -> None:
    """Leave legacy configuration untouched; block conflicting listeners/auth."""
    paths = [root / "mosquitto.conf", *(root / "conf.d").glob("*.conf")]
    for path in paths:
        if path.name == "ztd-pull.conf" or not path.exists():
            continue
        if path.is_symlink():
            raise ValueError("Broker configuration symlinks require operator review")
        for line in path.read_text(encoding="utf-8").splitlines():
            directive = line.strip().split(" ", 1)[0]
            if directive in {
                "listener",
                "port",
                "bind_address",
                "allow_anonymous",
                "password_file",
                "plugin",
                "auth_plugin",
                "per_listener_settings",
            }:
                raise ValueError(
                    "Existing broker listeners/auth require operator reconciliation"
                )


class PullSchema:
    """Isolated v1 contract adapter; reject execution directives, fail closed."""

    @staticmethod
    def manifest(data: dict[str, Any], origin: str) -> dict[str, Any]:
        allowed = {
            "profile_id",
            "device_id",
            "revision",
            "state",
            "provisioning_url",
            "monitoring_hub_id",
            "monitoring_url",
            "monitoring_state",
            "artifacts",
            "components",
            "configuration_revision",
            "configuration_url",
        }
        if set(data) - allowed:
            raise ValueError("Unsupported manifest fields")
        configuration_revision = data.get("configuration_revision", 0)
        if (
            isinstance(configuration_revision, bool)
            or not isinstance(configuration_revision, int)
            or configuration_revision < 0
        ):
            raise ValueError("Invalid configuration revision")
        configuration_url = data.get("configuration_url")
        if configuration_url is not None:
            configuration_url = same_origin(origin, configuration_url)
        artifacts = data.get("artifacts", [])
        if not isinstance(artifacts, list) or not 1 <= len(artifacts) <= 2:
            raise ValueError("Expected Agent and optional HubBrain artifacts")
        normalized = {}
        for item in artifacts:
            if not isinstance(item, dict) or set(item) - {
                "name",
                "url",
                "sha256",
                "size_bytes",
            }:
                raise ValueError("Invalid artifact")
            name = item.get("name")
            if name not in {"agent", "hubbrain"} or name in normalized:
                raise ValueError("Unknown or duplicate artifact")
            if (
                not re.fullmatch("[a-f0-9]{64}", item.get("sha256", ""))
                or not isinstance(item.get("size_bytes"), int)
                or not 0 < item["size_bytes"] <= MAX_DOWNLOAD
            ):
                raise ValueError("Invalid artifact digest/size")
            normalized[name] = {**item, "url": same_origin(origin, item["url"])}
        if "agent" not in normalized:
            raise ValueError("Missing Agent artifact")
        components = data.get("components", {})
        if not isinstance(components, dict) or set(components) - {"hubbrain"}:
            raise ValueError("Unsupported components")
        hub_spec = components.get('hubbrain', {})
        if not isinstance(hub_spec, dict) or set(hub_spec) - {'activate', 'config', 'state', 'source_available', 'reason'}:
            raise ValueError('Invalid HubBrain lifecycle specification')
        if hub_spec.get('activate', False) is not False:
            from hubbrain_runtime import validate_config
            if hub_spec.get('activate') is not True or set(hub_spec) != {'activate', 'config'} or not isinstance(hub_spec.get('config'), dict):
                raise ValueError('Explicit owner configuration required')
            validate_config(hub_spec['config'])
        agent = normalized["agent"]
        if (
            not isinstance(agent, dict)
            or set(agent) - {"name", "url", "sha256", "size_bytes"}
            or agent.get("name") != "agent"
        ):
            raise ValueError("Invalid agent artifact")
        digest = agent.get("sha256", "")
        if not isinstance(digest, str) or not re.fullmatch("[a-f0-9]{64}", digest):
            raise ValueError("Manifest must supply SHA256")
        url = same_origin(origin, agent["url"])
        if not re.fullmatch(r"raspi-[a-z0-9-]{3,20}", data.get("device_id", "")):
            raise ValueError("Invalid device identity")
        if same_origin(origin, data["provisioning_url"]).rstrip("/") != origin.rstrip(
            "/"
        ):
            raise ValueError("Provisioning origin mismatch")
        if (
            not isinstance(agent.get("size_bytes"), int)
            or not 0 < agent["size_bytes"] <= MAX_DOWNLOAD
        ):
            raise ValueError("Invalid artifact size")
        result = {**data, **normalized, "agent": {**agent, "url": url}}
        if "configuration_revision" in data:
            result["configuration_revision"] = configuration_revision
        if configuration_url is not None:
            result["configuration_url"] = configuration_url
        return result


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """No redirects: never forward authorization to another location."""

    def redirect_request(
        self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str
    ) -> None:
        raise ValueError("HTTP redirects are forbidden")


class HTTPSClient:
    """Small stdlib-only client, system/private public CA trust, no insecure mode."""

    def __init__(self, origin: str, ca: str | None = None) -> None:
        self.origin = same_origin(origin, origin).rstrip("/")
        parsed = urllib.parse.urlsplit(self.origin)
        if parsed.path or parsed.query:
            raise ValueError("Server must be an HTTPS origin, not a path")
        self.context = ssl.create_default_context(cafile=ca)
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPSHandler(context=self.context),
            NoRedirect(),
        )

    def download(self, path: str, token: tuple[str, str]) -> bytes:
        request = urllib.request.Request(
            same_origin(self.origin, path),
            headers={"Authorization": self.authorization(token)},
        )
        with self.opener.open(request, timeout=60) as response:
            payload = response.read(MAX_DOWNLOAD + 1)
        if len(payload) > MAX_DOWNLOAD:
            raise ValueError("Response exceeds maximum size")
        return bytes(payload)

    @staticmethod
    def authorization(token: tuple[str, str]) -> str:
        return "Basic " + base64.b64encode(":".join(token).encode()).decode()

    def request(
        self,
        method: str,
        path: str,
        token: tuple[str, str] | str = "",
        data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        if token:
            if not isinstance(token, tuple):
                raise ValueError("Expected device Basic credentials")
            headers["Authorization"] = self.authorization(token)
        request = urllib.request.Request(
            same_origin(self.origin, path),
            data=json.dumps(data).encode() if data is not None else None,
            headers=headers,
            method=method,
        )
        with self.opener.open(request, timeout=30) as response:
            raw = response.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise ValueError("JSON response too large")
        result = json.loads(raw)
        if not isinstance(result, dict):
            # Invalid wire value, not a caller's programming error.
            raise ValueError("Expected JSON object")  # noqa: TRY004
        return result


class BootstrapRunner:
    """Checkpoint after each durable boundary; interrupted installs are replayed."""

    def __init__(
        self, client: Any, store: StateStore, install: Callable[[dict[str, Any]], None],
        configure: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ) -> None:
        self.client, self.store, self.install = client, store, install
        self.configure = configure

    def step(self) -> None:
        state = self.store.load()
        token = (state["device_id"], state["device_credential"])
        if state.get("stage") in {"discovery", "discovered"}:
            # firstboot owns discovery/assignment; stepping here would
            # crash on the not-yet-issued profile_id, so wait for it to
            # promote the stage instead of crash-looping.
            return
        if state.get("stage") == "installed":
            capabilities: dict[str, Any] = {"core_installed": True}
            if self.configure is not None:
                configuration = self.client.request('GET', API + '/configuration', token)
                capabilities.update(self.configure(configuration))
            self.client.request(
                "POST",
                API + "/heartbeat",
                token,
                {"reporter": "bootstrap", "capabilities": capabilities},
            )
            # Manifest evolution: an installed device keeps polling the fresh
            # manifest. Store it so state.json tracks the deployment, and
            # stage a newly-appearing HubBrain artifact the same way
            # install() does — otherwise a device installed before the
            # artifact existed would never get a source_path and reconcile
            # would stall at "Pinned source required". Unknown artifacts
            # still fail closed via PullSchema.manifest.
            raw = self.client.request("GET", API + "/manifest", token)
            manifest = PullSchema.manifest(raw, self.client.origin)
            if (
                manifest["device_id"] != state["device_id"]
                or manifest["profile_id"] != state.get("profile_id")
            ):
                raise ValueError("Manifest identity mismatch")
            # configure() above may have persisted a HubBrain checkpoint;
            # reload so storing the manifest does not clobber it.
            state = self.store.load()
            state["manifest"] = manifest
            self.store.save(state)
            checkpoint = self.store.load().get("hubbrain", {})
            if "hubbrain" in manifest and not checkpoint.get("source_path"):
                self._stage_hubbrain(manifest)
            return
        if state.get("stage") != "registered":
            self.client.request(
                "POST",
                API + "/register",
                "",
                {
                    key: state[key]
                    for key in (
                        "profile_id",
                        "device_id",
                        "enrollment_token",
                        "device_credential",
                        "hostname",
                        "capabilities",
                    )
                },
            )
            state["stage"] = "registered"
            self.store.save(state)
        raw = self.client.request("GET", API + "/manifest", token)
        manifest = PullSchema.manifest(raw, self.client.origin)
        if (
            manifest["device_id"] != state["device_id"]
            or manifest["profile_id"] != state["profile_id"]
        ):
            raise ValueError("Manifest identity mismatch")
        # Store issued credentials before side effects; registration replay is safe.
        state["manifest"] = manifest
        self.store.save(state)
        pending = self.store.load().get("progress_event")
        if pending:
            self.progress(pending["state"], pending["stage"])
        server_state = self.store.load().get("server_state", manifest["state"])
        if server_state == "FAILED":
            self.progress("RETRY_PENDING", "retry")
        elif server_state == "CORE_PROVISIONED":
            self.progress("MONITORING_PENDING", "monitoring")
            state = self.store.load()
            state["stage"] = "installed"
            self.store.save(state)
            return
        elif server_state == "MONITORING_PENDING":
            state = self.store.load()
            state["stage"] = "installed"
            self.store.save(state)
            return
        self.progress("CORE_PROVISIONING", "install")
        self.install(manifest)
        self.progress("CORE_PROVISIONED", "core")
        self.progress("MONITORING_PENDING", "monitoring")
        state = self.store.load()
        state["stage"] = "installed"
        state["attempt"] = 0
        self.store.save(state)

    def _stage_hubbrain(self, manifest: dict[str, Any]) -> None:
        """Stage a HubBrain artifact for an already-installed device.

        Mirrors the HubBrain block of DeviceInstaller.__call__: download the
        digest-verified artifact with device credentials, extract it to a
        content-addressed staging directory, then hand it to reconcile()
        with source_path so the checkpoint is persisted. Only called when
        the checkpoint has no source_path yet.
        """
        artifact = manifest["hubbrain"]
        state = self.store.load()
        hub_payload = self.client.download(
            artifact["url"], (state["device_id"], state["device_credential"])
        )
        if len(hub_payload) != artifact["size_bytes"]:
            raise ValueError("HubBrain size mismatch")
        work = Path(tempfile.mkdtemp(prefix="install-", dir=self.store.directory))
        try:
            hub_stage = work / "hubbrain"
            extract_hubbrain(hub_payload, artifact["sha256"], hub_stage)
            hub_root = HUBBRAIN_STAGED_ROOT
            protected_directory(hub_root)
            target = Path(
                tempfile.mkdtemp(prefix=artifact["sha256"][:12] + "-", dir=hub_root)
            )
            shutil.copytree(hub_stage, target, dirs_exist_ok=True)
            validate_runtime_tree(target)
            atomic_write(
                HUBBRAIN_STATUS_PATH,
                json.dumps(
                    {
                        "status": "MONITORING_PENDING",
                        "active": False,
                        "source_path": str(target),
                        "sha256": artifact["sha256"],
                        "reason": "Official source staged; owner configuration and dependencies pending",
                    }
                ).encode(),
            )
            from hubbrain_runtime import HubBrainRuntime

            HubBrainRuntime(self.store, command).reconcile(manifest, source_path=target)
        finally:
            shutil.rmtree(work)

    def progress(self, status: str, stage: str) -> None:
        """Persist an event before sending, replay identical event after response loss."""
        state = self.store.load()
        pending = state.get("progress_event")
        if pending and pending["state"] != status:
            self.client.request(
                "POST",
                API + "/progress",
                (state["device_id"], state["device_credential"]),
                pending,
            )
            pending = None
        event = pending or {
            "event_id": secrets.token_hex(16),
            "state": status,
            "stage": stage,
        }
        state["progress_event"] = event
        self.store.save(state)
        self.client.request(
            "POST",
            API + "/progress",
            (state["device_id"], state["device_credential"]),
            event,
        )
        state.pop("progress_event", None)
        state["server_state"] = status
        self.store.save(state)

    def run(self, once: bool = False) -> None:
        """Retry without leaking exception bodies or credentials to the journal."""
        while True:
            try:
                remaining = self.store.load().get("next_retry_at", 0) - time.time()
                if remaining > 0:
                    time.sleep(min(remaining, 300))
                self.step()
                if once:
                    return
                time.sleep(60)
            except (OSError, ValueError, subprocess.SubprocessError):
                state = self.store.load()
                if state.get("stage") == "registered":
                    try:
                        self.progress("FAILED", "bootstrap")
                    except (OSError, ValueError):
                        pass  # original pending event remains replayable
                    state = self.store.load()
                attempt = min(int(state.get("attempt", 0)) + 1, 100)
                state["attempt"] = attempt
                state["next_retry_at"] = time.time() + retry_delay(attempt - 1)
                self.store.save(state)
                if once:
                    raise RuntimeError(
                        "Bootstrap incomplete; retry state saved"
                    ) from None
                time.sleep(max(0, state["next_retry_at"] - time.time()))


def command(args: list[str], input_data: bytes | None = None) -> None:
    """Only locally-defined argv, no shell; suppress secret-bearing tool output."""
    subprocess.run(
        args,
        input=input_data,
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=600,
        env={
            **os.environ,
            "DEBIAN_FRONTEND": "noninteractive",
            "TMPDIR": "/var/lib/ztd-bootstrap/tmp",
        },
    )


class DeviceInstaller:
    """Debian 13 ARM64 installer; all paths fixed locally, never by a manifest."""

    def __init__(self, client: HTTPSClient, store: StateStore, ca: str | None) -> None:
        self.client, self.store, self.ca = client, store, ca

    def __call__(self, manifest: dict[str, Any]) -> None:
        import grp
        import pwd

        configuration_directory(Path("/etc/ztd"))
        protected_directory(Path("/opt/ztd"))
        Path("/opt/ztd").chmod(0o755)
        protected_directory(self.store.directory / "tmp")
        # HTTPS + authenticated manifest + digest are required before extraction.
        state = self.store.load()
        payload = self.client.download(
            manifest["agent"]["url"], (state["device_id"], state["device_credential"])
        )
        if len(payload) != manifest["agent"]["size_bytes"]:
            raise ValueError("Artifact size mismatch")
        work = Path(tempfile.mkdtemp(prefix="install-", dir=self.store.directory))
        try:
            stage = work / "agent"
            extract_agent(payload, manifest["agent"]["sha256"], stage)
            required = ["agent_v2.py", "requirements.lock"]
            if any(not (stage / name).is_file() for name in required):
                raise ValueError("Incomplete Agent artifact")
            command(["apt-get", "update"])
            command(
                [
                    "apt-get",
                    "install",
                    "-y",
                    "python3-venv",
                    "mosquitto",
                    "mosquitto-clients",
                ]
            )
            try:
                account = pwd.getpwnam("ztd")
            except KeyError:
                command(
                    [
                        "useradd",
                        "--system",
                        "--home-dir",
                        "/var/lib/ztd",
                        "--shell",
                        "/usr/sbin/nologin",
                        "ztd",
                    ]
                )
                account = pwd.getpwnam("ztd")
            # Fully build a content-addressed release before atomic service switch.
            releases = Path("/opt/ztd/releases")
            protected_directory(releases)
            releases.chmod(0o755)
            release = releases / manifest["agent"]["sha256"]
            if release.exists() or release.is_symlink():
                # venv creates trusted symlinks itself, so never overlay an old tree.
                # Build a new private random release, then select it in the unit.
                release = Path(
                    tempfile.mkdtemp(
                        prefix=manifest["agent"]["sha256"][:12] + "-", dir=releases
                    )
                )
            shutil.copytree(stage, release, dirs_exist_ok=True)
            validate_runtime_tree(release)
            release.chmod(0o755)
            command(["/usr/bin/python3", "-m", "venv", str(release / "venv")])
            command(
                [
                    str(release / "venv/bin/python"),
                    "-m",
                    "pip",
                    "install",
                    "--no-index",
                    "--find-links",
                    str(release / "wheels"),
                    "--require-hashes",
                    "-r",
                    str(release / "requirements.lock"),
                ]
            )
            # Root umask protects staging, but immutable runtime must be service-readable.
            for entry in release.rglob("*"):
                if not entry.is_symlink():
                    entry.chmod(
                        0o755 if entry.is_dir() or entry.parent.name == "bin" else 0o644
                    )
            device_state = Path("/var/lib/ztd")
            device_state.mkdir(mode=0o700, exist_ok=True)
            os.chown(device_state, account.pw_uid, account.pw_gid)
            env = {
                "ZTD_DEVICE_ID": state["device_id"],
                "ZTD_DEVICE_PASSWORD": state["device_credential"],
                "ZTD_PROVISIONING_URL": self.client.origin,
                "ZTD_AGENT_STATE_FILE": "/var/lib/ztd/state.json",
                "ZTD_TLS_CA_BUNDLE": "/etc/ssl/certs/ca-certificates.crt",
                "ZTD_HUBBRAIN_CONFIG_OWNER": "installer",
            }
            env["ZTD_PULL_HEARTBEAT"] = "1"
            if self.ca:
                env["ZTD_TLS_CA_BUNDLE"] = self.ca
            atomic_write(Path("/etc/ztd/agent.env"), environment(env))
            unit = f"""[Unit]
Description=ZTD Agent V2
After=network-online.target mosquitto.service
Wants=network-online.target
[Service]
User=ztd
Group=ztd
EnvironmentFile=/etc/ztd/agent.env
ExecStart={release}/venv/bin/python {release}/agent_v2.py
Restart=on-failure
RestartSec=30
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=/var/lib/ztd
[Install]
WantedBy=multi-user.target
"""
            atomic_write(
                Path("/etc/systemd/system/ztd-agent-v2.service"), unit.encode(), 0o644
            )
            self.broker(grp.getgrnam("mosquitto").gr_gid)
            # Do not synthesize Monitoring credentials or install unverified HubBrain.
            atomic_write(
                HUBBRAIN_STATUS_PATH,
                b'{"status":"pending_official_source","active":false}\n',
            )
            if "hubbrain" in manifest:
                artifact = manifest["hubbrain"]
                hub_payload = self.client.download(
                    artifact["url"], (state["device_id"], state["device_credential"])
                )
                if len(hub_payload) != artifact["size_bytes"]:
                    raise ValueError("HubBrain size mismatch")
                hub_stage = work / "hubbrain"
                extract_hubbrain(hub_payload, artifact["sha256"], hub_stage)
                hub_root = HUBBRAIN_STAGED_ROOT
                protected_directory(hub_root)
                target = Path(
                    tempfile.mkdtemp(prefix=artifact["sha256"][:12] + "-", dir=hub_root)
                )
                shutil.copytree(hub_stage, target, dirs_exist_ok=True)
                validate_runtime_tree(target)
                atomic_write(
                    HUBBRAIN_STATUS_PATH,
                    json.dumps(
                        {
                            "status": "MONITORING_PENDING",
                            "active": False,
                            "source_path": str(target),
                            "sha256": artifact["sha256"],
                            "reason": "Official source staged; owner configuration and dependencies pending",
                        }
                    ).encode(),
                )
                from hubbrain_runtime import HubBrainRuntime
                HubBrainRuntime(self.store, command).reconcile(manifest, source_path=target)
            command(["systemctl", "daemon-reload"])
            command(["systemctl", "enable", "ztd-agent-v2.service"])
            command(["systemctl", "restart", "ztd-agent-v2.service"])
            command(["systemctl", "is-active", "--quiet", "ztd-agent-v2.service"])
        finally:
            shutil.rmtree(work)

    def broker(self, broker_gid: int) -> None:
        """Persistent unique local MQTT identity; anonymous publication must fail."""
        state = self.store.load()
        state.setdefault("mqtt_password", secrets.token_urlsafe(32))
        self.store.save(state)
        password = state["mqtt_password"]
        validate_broker_config(Path("/etc/mosquitto"))
        password_file = Path("/etc/mosquitto/ztd-passwd")
        # Feed plaintext privately, then have mosquitto hash it in-place. No argv secret.
        atomic_write(password_file, f"ztd-local:{password}\n".encode(), 0o640)
        command(["mosquitto_passwd", "-U", str(password_file)])
        os.chown(password_file, 0, broker_gid)
        password_file.chmod(0o640)
        config = b"listener 1883 127.0.0.1\nallow_anonymous false\npassword_file /etc/mosquitto/ztd-passwd\n"
        atomic_write(Path("/etc/mosquitto/conf.d/ztd-pull.conf"), config, 0o644)
        command(["systemctl", "enable", "mosquitto.service"])
        command(["systemctl", "restart", "mosquitto.service"])
        command(["systemctl", "is-active", "--quiet", "mosquitto.service"])
        # libmosquitto reads -u/-P from the root-only XDG config, not /proc argv.
        config_home = self.store.directory / "mqtt-check"
        protected_directory(config_home)
        atomic_write(
            config_home / "mosquitto_pub", f"-u ztd-local\n-P {password}\n".encode()
        )
        env = {
            **os.environ,
            "XDG_CONFIG_HOME": str(config_home),
            "HOME": str(config_home),
        }
        try:
            subprocess.run(
                [
                    "mosquitto_pub",
                    "-h",
                    "127.0.0.1",
                    "-t",
                    "ztd/readiness",
                    "-m",
                    "ready",
                ],
                env=env,
                check=True,
                timeout=15,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            anonymous = subprocess.run(
                [
                    "mosquitto_pub",
                    "-h",
                    "127.0.0.1",
                    "-t",
                    "ztd/readiness",
                    "-m",
                    "anonymous",
                ],
                env={**env, "XDG_CONFIG_HOME": str(self.store.directory / "tmp")},
                check=False,
                timeout=15,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            if anonymous.returncode == 0:
                raise ValueError("Broker accepted anonymous publication")
        finally:
            shutil.rmtree(config_home)


def main() -> None:
    """Initialize via local trusted bundle or run the enabled first-boot service."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--initialize", action="store_true")
    parser.add_argument("--origin")
    parser.add_argument("--config", type=Path)
    parser.add_argument("--ca-file", type=Path)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    if os.name != "posix" or os.geteuid() != 0:
        parser.error("Run as root on the target Debian device")
    os.umask(0o077)
    config = CONFIG_ROOT
    configuration_directory(config)
    store = StateStore(STATE_ROOT)
    # firstboot uses run.lock; this process uses bootstrap.lock, so the two
    # services never race for one lock. flock still serializes console
    # invocations, --initialize, and the enabled service among themselves.
    import fcntl

    with (store.directory / "bootstrap.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.initialize:
            if not args.config:
                parser.error("--initialize requires --config reviewed per-device JSON")
            imported = json.loads(args.config.read_text(encoding="utf-8"))
            state = resume_initialization(imported, store)
            if args.ca_file:
                atomic_write(config / "pull-ca.pem", args.ca_file.read_bytes(), 0o644)
                ssl.create_default_context(cafile=str(config / "pull-ca.pem"))
                state["ca"] = str(config / "pull-ca.pem")
            source = Path(__file__).resolve().parent
            protected_directory(source)
            validate_runtime_tree(source)
            runtime = Path("/opt/ztd-bootstrap")
            protected_directory(runtime)
            for name in ["pull_bootstrap.py", "bootstrap_install.py", "firstboot.py", "network_migration.py", "hubbrain_runtime.py"]:
                atomic_write(runtime / name, (source / name).read_bytes(), 0o644)
            service = source / "ztd-pull-bootstrap.service"
            atomic_write(
                Path("/etc/systemd/system/ztd-pull-bootstrap.service"),
                service.read_bytes(),
                0o644,
            )
            store.save(state)
            command(["systemctl", "daemon-reload"])
            command(["systemctl", "enable", "--now", "ztd-pull-bootstrap.service"])
            return
        state = store.load()
        client = HTTPSClient(state["origin"], state.get("ca"))
        BootstrapRunner(
            client, store, DeviceInstaller(client, store, state.get("ca")),
            configure=lambda configuration: __import__('firstboot').configure_runtime(client, store, configuration),
        ).run(args.once)


if __name__ == "__main__":
    main()
