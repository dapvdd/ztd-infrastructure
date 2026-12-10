"""Pinned HubBrain lifecycle; Monitoring readiness never changes core progress.

Caller serializes reconcile with the bootstrap lock. Only authenticated manifests
and digest-verified, root-owned staging paths may be passed here. No upstream
credential is generated: hub identity/key/CA must come from its authorized owner.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import ssl
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

PINNED_COMMIT = "3afa0a954fac1b92cf9df7a29ed13bc82b5352e6"
SOURCE_HASHES = {
    "main.py": "e069f755e41708a86681c4f09f794cb4c909e98705509318484369203b6e08ea",
    "filter.py": "515450a94dfb3025fa1091f3b0161e6ad11aa996f75faaac100b57db09400f17",
}
DEPENDENCIES = b"paho-mqtt==2.2.0\nrequests==2.32.3\npython-dotenv==1.0.1\nurllib3==2.2.3\n"


def validate_config(config: dict[str, Any]) -> dict[str, str]:
    """Only the pinned contract is accepted; endpoint paths are locally defined."""
    if set(config) != {"hub_id", "hub_name", "hub_key", "monitoring_url", "tls_ca_pem"}:
        raise ValueError("Unsupported HubBrain configuration")
    if any(not isinstance(v, str) or not v.strip() for v in config.values()):
        raise ValueError("Missing owner configuration")
    for key in ("hub_id", "hub_name", "hub_key", "monitoring_url"):
        if any(ord(c) < 32 or ord(c) == 127 for c in config[key]):
            raise ValueError("Invalid configuration characters")
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", config["hub_id"]):
        raise ValueError("Invalid Monitoring identity")
    if len(config["hub_key"]) < 16:
        raise ValueError("Owner key is too short")
    origin = urlsplit(config["monitoring_url"])
    if (origin.scheme != "https" or not origin.hostname or origin.username
            or origin.password or origin.path not in ("", "/") or origin.query or origin.fragment):
        raise ValueError("Monitoring must be an HTTPS origin")
    origin.port  # validate numeric port before side effects
    return {**config, "monitoring_url": config["monitoring_url"].rstrip("/")}


class HubBrainRuntime:
    """Reconcile repeatedly, including after core installation and process restart.

    Store is a StateStore-compatible object. ``command`` takes trusted argv only.
    The root override and pair/clock injection support disposable fixture tests.
    """

    def __init__(self, store: Any, command: Callable[[list[str]], None], *,
                 root: Path = Path("/"), pair: Callable[[dict[str, str]], str] | None = None,
                 clock: Callable[[], float] = time.time, mqtt_port: int = 1883) -> None:
        self.store, self.command, self.root = store, command, root
        self.pair = pair or self._pair
        self.clock = clock
        # Disposable fixtures may run an authenticated broker on an ephemeral port.
        self.mqtt_port = mqtt_port

    def path(self, absolute: str) -> Path:
        return self.root / absolute.lstrip("/")

    def verify_source(self, path: Path) -> None:
        """Verify actual executable bytes, not just an untrusted revision label."""
        from pull_bootstrap import validate_runtime_tree
        if os.name != "nt":
            validate_runtime_tree(path)
        for name, digest in SOURCE_HASHES.items():
            file = path / name
            if file.is_symlink() or not file.is_file() or hashlib.sha256(file.read_bytes().replace(b"\r\n", b"\n")).hexdigest() != digest:
                raise ValueError("HubBrain does not match pinned executable source")

    def _pair(self, config: dict[str, str]) -> str:
        from pull_bootstrap import NoRedirect
        context = ssl.create_default_context(cadata=config["tls_ca_pem"])
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
            urllib.request.HTTPSHandler(context=context), NoRedirect())
        request = urllib.request.Request(config["monitoring_url"] + "/api/hubs/pair",
            data=json.dumps({"hub_id": config["hub_id"], "hub_name": config["hub_name"]}).encode(),
            headers={"Content-Type": "application/json", "X-Hub-Key": config["hub_key"]}, method="POST")
        with opener.open(request, timeout=10) as response:
            raw = response.read(65537)
            code = response.status
        if len(raw) > 65536:
            raise ValueError("Oversize pairing response")
        body = json.loads(raw)
        expected = {200: "paired", 202: "pending_approval"}.get(code)
        if not expected or not isinstance(body, dict) or body.get("hub_id") != config["hub_id"] or body.get("status") != expected:
            raise ValueError("Unconfirmed pairing response")
        return expected

    def _write(self, path: Path, data: bytes, mode: int = 0o600) -> None:
        from pull_bootstrap import atomic_write
        import stat
        # Inspect every existing ancestor before mkdir follows any links.
        for parent in [*reversed(path.parent.absolute().parents), path.parent]:
            if parent.is_symlink():
                raise ValueError("Symlink runtime ancestor")
            if parent.exists() and os.name != "nt":
                info = parent.stat()
                if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
                    raise ValueError("Runtime ancestor must be protected and root-owned")
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.parent.is_symlink():
            raise ValueError("Symlink runtime parent")
        atomic_write(path, data, mode)

    def _install(self, source: Path) -> Path:
        """Install verified code/dependencies even while owner configuration is absent."""
        self.verify_source(source)
        releases = self.path("/opt/ztd/hubbrain-releases")
        self._write(releases / "SOURCE_COMMIT", (PINNED_COMMIT + "\n").encode(), 0o644)
        releases.chmod(0o755)
        release = Path(tempfile.mkdtemp(prefix=PINNED_COMMIT[:12] + "-", dir=releases))
        for name in SOURCE_HASHES:
            self._write(release / name, (source / name).read_bytes(), 0o644)
        self._write(release / "requirements-ztd.txt", DEPENDENCIES, 0o644)
        self.command(["/usr/bin/python3", "-m", "venv", str(release / "venv")])
        python = str(release / "venv/bin/python")
        self.command([python, "-m", "pip", "install", "--disable-pip-version-check", "-r", str(release / "requirements-ztd.txt")])
        # Releases contain only public code/dependencies; service needs traversal.
        for entry in [release, *release.rglob("*")]:
            if not entry.is_symlink():
                entry.chmod(0o755 if entry.is_dir() or entry.parent.name == "bin" else 0o644)
        return release

    def _activate(self, release: Path, config: dict[str, str], password: str) -> None:
        from pull_bootstrap import environment
        python = str(release / "venv/bin/python")
        ca = self.path("/etc/ztd/hubbrain-ca.pem")
        self._write(ca, config["tls_ca_pem"].encode(), 0o644)
        base = config["monitoring_url"]
        self._write(self.path("/etc/ztd/hubbrain.env"), environment({
            "HUB_ID": config["hub_id"], "HUB_KEY": config["hub_key"],
            "MQTT_HOST": "127.0.0.1", "MQTT_PORT": str(self.mqtt_port), "MQTT_USER": "ztd-local",
            "MQTT_PASS": password, "MQTT_TOPIC": "hs109rs/#",
            "SERVER_URL": base + "/api/iot", "SERVER_DEVICES_URL": base + "/api/devices",
            "SERVER_COMMANDS_URL": base + "/api/hub/commands", "SERVER_UNAPPROVED_URL": base + "/api/iot/unapproved",
            "TLS_CERT_PATH": str(ca), "EDGE_CACHE_DB_PATH": "/var/lib/ztd-hubbrain/edge_cache.db",
            "ALLOW_INSECURE_DEV_KEYS": "false", "MAX_PENDING_ROWS": "20000",
        }))
        unit = f"""[Unit]
Description=Pinned Monitoring HubBrain (independent from ZTD core)
After=network-online.target mosquitto.service
Wants=network-online.target
[Service]
DynamicUser=yes
StateDirectory=ztd-hubbrain
WorkingDirectory=/var/lib/ztd-hubbrain
EnvironmentFile=/etc/ztd/hubbrain.env
ExecStart={python} {release}/main.py
Restart=always
RestartSec=10
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=yes
UMask=0077
[Install]
WantedBy=multi-user.target
"""
        self._write(self.path("/etc/systemd/system/hubbrain.service"), unit.encode(), 0o644)
        for args in (["daemon-reload"], ["enable", "hubbrain.service"],
                     ["restart", "hubbrain.service"], ["is-active", "--quiet", "hubbrain.service"]):
            self.command(["systemctl", *args])

    def reconcile(self, manifest: dict[str, Any], source_path: Path | None = None) -> dict[str, Any]:
        """Return sanitized status, persist retry checkpoints, never throw outage to core.

        components.hubbrain = {activate: true, config: {hub_id, hub_name,
        hub_key, monitoring_url (HTTPS origin), tls_ca_pem}}. Omission waits;
        explicit activate:false disables a previously enabled runtime.
        """
        state = self.store.load()
        checkpoint = state.get("hubbrain", {})
        result = {"status": "MONITORING_PENDING", "active": checkpoint.get("active", False),
                  "operational_verified": False, "source_commit": PINNED_COMMIT}
        try:
            if source_path is not None:
                self.verify_source(source_path)
                checkpoint["source_path"] = str(source_path)
            if checkpoint.get("source_path") and not checkpoint.get("runtime_path"):
                checkpoint["runtime_path"] = str(self._install(Path(checkpoint["source_path"])))
            spec = manifest.get("components", {}).get("hubbrain", {})
            if not spec or "config" not in spec:
                result["reason"] = "Owner configuration required"
            elif spec.get("activate") is False:
                self.command(["systemctl", "disable", "--now", "hubbrain.service"])
                checkpoint.pop("applied", None)
                result["active"] = False
            else:
                if spec.get("activate") is not True or set(spec) != {"activate", "config"}:
                    raise ValueError("Unsupported lifecycle configuration")
                config = validate_config(spec["config"])
                fingerprint = hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()
                if checkpoint.get("requested") != fingerprint:
                    checkpoint.update(requested=fingerprint, attempt=0, next_retry_at=0)
                if self.clock() >= checkpoint.get("next_retry_at", 0):
                    pairing = self.pair(config)
                    if pairing not in {"pending_approval", "paired"}:
                        raise ValueError("Unconfirmed pairing")
                    result["pairing_status"] = pairing
                    if pairing == "paired":
                        source = Path(checkpoint["source_path"]) if checkpoint.get("source_path") else None
                        if source is None:
                            result["reason"] = "Pinned source required"
                        else:
                            password = state.get("mqtt_password", "")
                            if not isinstance(password, str) or len(password) < 16:
                                raise ValueError("Local MQTT identity required")
                            if checkpoint.get("applied") != fingerprint:
                                self._activate(Path(checkpoint["runtime_path"]), config, password)
                                checkpoint["applied"] = fingerprint
                            else:
                                self.command(["systemctl", "start", "hubbrain.service"])
                                self.command(["systemctl", "is-active", "--quiet", "hubbrain.service"])
                            result.update(status="MONITORING_ACTIVE", active=True)
                            checkpoint.update(attempt=0, next_retry_at=0)
                    else:
                        checkpoint["next_retry_at"] = self.clock() + 30
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            attempt = min(int(checkpoint.get("attempt", 0)) + 1, 100)
            checkpoint.update(attempt=attempt, next_retry_at=self.clock() + min(5 * 2 ** min(attempt - 1, 6), 300))
            result["reason"] = "Monitoring reconciliation incomplete; retry scheduled"
        checkpoint["active"] = result["active"]
        state["hubbrain"] = checkpoint
        self.store.save(state)
        self._write(self.path("/etc/ztd/hubbrain-status.json"), json.dumps(result).encode())
        return result
