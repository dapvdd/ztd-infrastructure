"""Reproducible offline tooling for ZTD Golden Image integration.

This toolkit never mounts or writes the host root, never executes ARM64 code,
never flashes a device, and never touches an attached USB disk. It operates on
image FILES and on explicitly mounted COPY roots only.

Run `--self-test` for dependency-free unit checks. Subcommands are designed to
be called from an operator shell in WSL2 (root) against a copied base image.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

TOOLKIT_VERSION = "1.0.0"
SECTOR_BYTES = 512

# Published official artifact (downloads.raspberrypi.com, verified 2026-11-27).
# The operator must still download the file and verify its published SHA256.
OFFICIAL_BASE = {
    "release_directory": "raspios_lite_arm64/images/raspios_lite_arm64-2026-10-06/",
    "filename": "2026-10-06-raspios-trixie-arm64-lite.img.xz",
    "sha256": "483db18a48da399b5b7022ffae9a07bc6d99daab30e593aedac09b69ff422843",
    "sha256_sidecar": "2026-10-06-raspios-trixie-arm64-lite.img.xz.sha256",
    "signature": "2026-10-06-raspios-trixie-arm64-lite.img.xz.sig",
    "url": ("https://downloads.raspberrypi.com/raspios_lite_arm64/images/"
            "raspios_lite_arm64-2026-10-06/2026-10-06-raspios-trixie-arm64-lite.img.xz"),
}
FILENAME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}-raspios-trixie-arm64-lite\.img(?:\.xz)?$")
DEVICE_ID_RE = re.compile(r"^raspi-[a-z0-9-]{3,20}$")
SERIAL_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")
REASON_RE = re.compile(r"^[A-Z0-9_]{3,64}$")

FORBIDDEN_IMAGE_PATHS = (
    "var/lib/ztd-bootstrap/state.json",
    "etc/ztd/device.json",
    "etc/ztd/agent.env",
    "etc/ztd/hubbrain.env",
    "etc/ztd/firstboot.env",
    "etc/mosquitto/ztd-passwd",
    "root/enrollment.json",
    "root/discovery.json",
)
SYSTEMD_UNIT_DIRS = {
    PurePosixPath("/lib/systemd/system"),
    PurePosixPath("/usr/lib/systemd/system"),
}
PROTECTED_HOST_ROOTS = {
    Path("/"), Path("/etc"), Path("/var"), Path("/opt"), Path("/usr"),
    Path("/home"), Path("/root"), Path("/boot"), Path("/dev"), Path("/proc"),
    Path("/sys"), Path("/mnt"), Path("/media"),
}

SECRET_KEY_RE = re.compile(
    r"(?i)[\"']?\b(?:discovery_token|enrollment_token|device_credential|hub_key|"
    r"mqtt_pass|password|passwd|psk|private_key|client_secret|api_secret)\b[\"']?"
    r"\s*(?::|=)\s*[\"']([A-Za-z0-9+/=_-]{16,})[\"']"
)
PRIVATE_KEY_RE = re.compile(r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----")
PLACEHOLDER_RE = re.compile(r"(?i)(?:test-only|example|replace|change|dummy|placeholder|sample|redacted)")


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _require_root(label: str) -> None:
    if os.name != "posix" or not hasattr(os, "geteuid") or os.geteuid() != 0:
        raise ValueError(f"{label} requires Linux root")


def _safe_root(root: Path) -> Path:
    resolved = root.resolve(strict=True)
    if not resolved.is_dir():
        raise ValueError("Image root must be a directory")
    if resolved in PROTECTED_HOST_ROOTS or resolved == Path(resolved.anchor):
        raise ValueError("Refusing the host filesystem root")
    return resolved


def _chown_root(path: Path) -> None:
    if os.name == "posix" and hasattr(os, "geteuid") and os.geteuid() == 0:
        os.chown(path, 0, 0)


def atomic_write(path: Path, content: bytes, mode: int) -> None:
    """Write root-owned content with fsync + rename; never follow a symlink."""
    if path.is_symlink():
        raise ValueError("Refusing symlink destination")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".ztd-new-", dir=path.parent)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as output:
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
        _chown_root(Path(temporary))
        os.replace(temporary, path)
        # Directory fsync is only available where O_DIRECTORY exists (POSIX).
        directory_flag = getattr(os, "O_DIRECTORY", None)
        if directory_flag is not None:
            directory_fd = os.open(path.parent, os.O_RDONLY | directory_flag)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def write_json(path: Path, value: dict[str, Any], mode: int = 0o600) -> None:
    atomic_write(path, (json.dumps(value, sort_keys=True, indent=2) + "\n").encode(), mode)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def scan_secret_text(text: str, label: str) -> None:
    """Reject literal reusable secrets; field names and placeholders are fine."""
    if PRIVATE_KEY_RE.search(text):
        raise ValueError(f"Private key material in {label}")
    for match in SECRET_KEY_RE.finditer(text):
        if not PLACEHOLDER_RE.search(match.group(1)):
            raise ValueError(f"Literal secret value in {label}")


def assert_protected_file(path: Path, mode: int = 0o600, trusted_base: Path | None = None) -> bytes:
    """Require a root-owned regular file with protected parents (no FAT/tmp).

    `trusted_base` is only for isolated synthetic self-tests; production callers
    must leave it unset so the whole path up to the filesystem root is checked.
    """
    resolved = path.resolve(strict=True)
    info = resolved.lstat()
    if not stat.S_ISREG(info.st_mode) or resolved.is_symlink():
        raise ValueError("Authorization input must be a regular file")
    if os.name == "posix" and hasattr(os, "geteuid"):
        if info.st_uid != 0 or info.st_mode & 0o077:
            raise ValueError("Authorization input must be root-owned mode 0600")
        stop = trusted_base.resolve(strict=True) if trusted_base is not None else None
        for parent in [resolved.parent, *resolved.parents]:
            parent_info = parent.lstat()
            if stat.S_ISLNK(parent_info.st_mode) or not stat.S_ISDIR(parent_info.st_mode):
                raise ValueError("Authorization path traverses a link/non-directory")
            if parent_info.st_uid != 0 or parent_info.st_mode & 0o022:
                raise ValueError("Authorization path must be root-owned, not group/world writable")
            if stop is not None and parent == stop:
                break
    if stat.S_IMODE(info.st_mode) != mode:
        raise ValueError(f"Authorization input must be mode {mode:04o}")
    return resolved.read_bytes()


def normalize_https(origin: str) -> str:
    parts = urllib.parse.urlsplit(origin)
    if (parts.scheme != "https" or not parts.hostname or parts.username
            or parts.password or parts.fragment or parts.path not in {"", "/"}):
        raise ValueError("Origin must be a bare HTTPS origin")
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, "", "", ""))


def parse_partition_table(image: Path) -> dict[str, Any]:
    """Parse MBR or GPT partition offsets without parted/fdisk/sfdisk."""
    if not image.is_file():
        raise ValueError("Image file does not exist")
    size = image.stat().st_size
    with image.open("rb") as source:
        prefix = source.read(SECTOR_BYTES * 4)
    if len(prefix) < SECTOR_BYTES or prefix[510:512] != b"\x55\xaa":
        raise ValueError("No MBR/GPT signature found")

    mbr_types = {0x0B: "bootfs", 0x0C: "bootfs", 0x83: "rootfs", 0xEE: "protective"}
    gpt_types = {
        "c12a7328-f81f-11d2-ba4b-00a0c93ec93b": "bootfs",
        "0fc63daf-8483-4772-8e79-3d69d8477de4": "rootfs",
        "ebd0a0a2-b9e5-4433-87c0-68b6b72699c7": "bootfs",
    }

    if prefix[450] == 0xEE:
        header = prefix[SECTOR_BYTES:SECTOR_BYTES * 2]
        if header[:8] != b"EFI PART":
            raise ValueError("Invalid GPT header")
        entry_lba = int.from_bytes(header[72:80], "little")
        entry_count = int.from_bytes(header[80:84], "little")
        entry_size = int.from_bytes(header[84:88], "little")
        if not 128 <= entry_size <= 4096 or entry_count > 8192:
            raise ValueError("Invalid GPT entry geometry")
        with image.open("rb") as source:
            source.seek(entry_lba * SECTOR_BYTES)
            entries = source.read(entry_count * entry_size)
        partitions: list[dict[str, Any]] = []
        for index in range(entry_count):
            entry = entries[index * entry_size:(index + 1) * entry_size]
            if not entry or entry[:16] == b"\x00" * 16:
                continue
            type_guid = "-".join((entry[:4].hex(), entry[4:6].hex(), entry[6:8].hex(),
                                  entry[8:10].hex(), entry[10:16].hex()))
            start = int.from_bytes(entry[32:40], "little")
            end = int.from_bytes(entry[40:48], "little")
            if end < start or (end + 1) * SECTOR_BYTES > size:
                raise ValueError("Invalid GPT partition bounds")
            partitions.append({
                "index": index + 1,
                "name": gpt_types.get(type_guid.lower(), f"part{index + 1}"),
                "type": type_guid.lower(),
                "start_sector": start,
                "end_sector": end,
                "start_byte": start * SECTOR_BYTES,
                "size_bytes": (end - start + 1) * SECTOR_BYTES,
            })
        return {"scheme": "gpt", "image_bytes": size, "partitions": partitions}

    partitions = []
    for index in range(4):
        entry = prefix[446 + index * 16:446 + (index + 1) * 16]
        kind = entry[4]
        if not kind or kind == 0xEE:
            continue
        start = int.from_bytes(entry[8:12], "little")
        count = int.from_bytes(entry[12:16], "little")
        if not start or not count or (start + count) * SECTOR_BYTES > size:
            raise ValueError("Invalid MBR partition bounds")
        partitions.append({
            "index": index + 1,
            "name": mbr_types.get(kind, f"part{index + 1}"),
            "type": f"0x{kind:02x}",
            "start_sector": start,
            "end_sector": start + count - 1,
            "start_byte": start * SECTOR_BYTES,
            "size_bytes": count * SECTOR_BYTES,
        })
    return {"scheme": "mbr", "image_bytes": size, "partitions": partitions}


def find_partition(image: Path, name: str) -> dict[str, Any]:
    table = parse_partition_table(image)
    matches = [part for part in table["partitions"] if part["name"] == name]
    if len(matches) != 1:
        raise ValueError(f"Expected exactly one {name} partition, found {len(matches)}")
    return matches[0]


def assert_clean_root(root: Path, allow_injected: bool = False) -> None:
    """Fail closed on initialized devices, shared secrets or unsafe links."""
    resolved = _safe_root(root)
    for relative in FORBIDDEN_IMAGE_PATHS:
        if allow_injected and relative == "etc/ztd/device.json":
            continue
        if (resolved / relative).exists() or (resolved / relative).is_symlink():
            raise ValueError(f"Initialized image must not be cloned: {relative}")

    scan_roots = [
        resolved / "opt/ztd-bootstrap",
        resolved / "etc/systemd/system",
        resolved / "etc/ztd",
    ]
    for base in scan_roots:
        if not base.exists():
            continue
        for path in base.rglob("*"):
            relative = path.relative_to(resolved)
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode):
                target = os.readlink(path)
                target_path = PurePosixPath(target)
                # `systemctl enable` creates the two relative links below;
                # official Raspberry Pi OS ships distro unit links into /lib
                # or /usr/lib, plus /dev/null masks. ZTD units cannot be
                # masked; links under etc/ztd or opt/ztd-bootstrap fail closed.
                ztd_unit = path.name in {"ztd-pull-bootstrap.service", "ztd-firstboot.service"}
                expected_enablement = (
                    relative.parent == Path("etc/systemd/system/multi-user.target.wants")
                    and ztd_unit
                    and target == f"../{path.name}"
                )
                official_systemd_link = (
                    not ztd_unit
                    and relative.parts[:3] == ("etc", "systemd", "system")
                    and ".." not in target_path.parts
                    and (target_path == PurePosixPath("/dev/null")
                         or target_path.parent in SYSTEMD_UNIT_DIRS)
                )
                if not (expected_enablement or official_systemd_link):
                    raise ValueError(f"Symlink in protected image path: {relative}")
            if stat.S_ISREG(info.st_mode):
                if path.suffix in {".key", ".pem"}:
                    if path.name != "pull-ca.pem":
                        raise ValueError(f"Private key material in image: {relative}")
                    text = path.read_text(errors="replace")
                    if "BEGIN CERTIFICATE" not in text or "PRIVATE KEY" in text:
                        raise ValueError("Public trust anchor must be a certificate only")
                scan_secret_text(path.read_text(errors="replace"), str(relative))

    staging = resolved / "etc/ztd/staging-network.json"
    if staging.exists():
        desired = json.loads(staging.read_text(encoding="utf-8"))
        auth = desired.get("auth")
        kit_wpa2 = auth == {"type": "wpa-psk", "psk": "ztdraspi"}
        if desired.get("ssid") != "ztdraspi" or not (auth == {"type": "open"} or kit_wpa2):
            raise ValueError("Staging profile must be ztdraspi (open or kit WPA2 PSK)")

    provenance = resolved / "opt/ztd-bootstrap/IMAGE-PROVENANCE.json"
    if provenance.exists():
        metadata = json.loads(provenance.read_text(encoding="utf-8"))
        if metadata.get("target", {}).get("architecture") != "aarch64":
            raise ValueError("Provenance does not declare ARM64")
        if metadata.get("secrets", {}).get("generic_tokens") is not False:
            raise ValueError("Provenance does not assert credential-free image")


def verify_units(root: Path, run_systemd_analyze: bool = False) -> dict[str, Any]:
    resolved = _safe_root(root)
    units = {
        "ztd-pull-bootstrap.service": {
            "condition": "ConditionPathExists=/var/lib/ztd-bootstrap/state.json",
            "exec": "/opt/ztd-bootstrap/pull_bootstrap.py",
        },
        "ztd-firstboot.service": {
            "network": "NetworkManager.service",
            "exec": "/opt/ztd-bootstrap/firstboot.py",
        },
    }
    report: dict[str, Any] = {"static": {}, "systemd_analyze": None}
    for name, expectations in units.items():
        unit = resolved / "etc/systemd/system" / name
        if not unit.is_file() or unit.is_symlink():
            raise ValueError(f"Missing unit: {name}")
        text = unit.read_text(encoding="utf-8")
        for section in ("[Unit]", "[Service]", "[Install]"):
            if section not in text:
                raise ValueError(f"{name} missing {section}")
        if "WantedBy=multi-user.target" not in text:
            raise ValueError(f"{name} is not wanted by multi-user.target")
        if expectations["exec"] not in text:
            raise ValueError(f"{name} ExecStart mismatch")
        if not (resolved / expectations["exec"].lstrip("/")).is_file():
            raise ValueError(f"{name} ExecStart target missing")
        if "condition" in expectations and expectations["condition"] not in text:
            raise ValueError("Pull unit lost its first-boot state condition")
        if "network" in expectations and expectations["network"] not in text:
            raise ValueError("Firstboot unit lost NetworkManager ordering")
        link = resolved / "etc/systemd/system/multi-user.target.wants" / name
        if not link.is_symlink() or os.readlink(link) != f"../{name}":
            raise ValueError(f"{name} is not enabled offline")
        report["static"][name] = "valid"
    if run_systemd_analyze:
        analyzer = shutil_which("systemd-analyze")
        if analyzer:
            results = {}
            for name in units:
                completed = subprocess.run(
                    [analyzer, f"--root={resolved}", "verify", name],
                    capture_output=True, text=True, check=False,
                )
                results[name] = {
                    "returncode": completed.returncode,
                    "stdout": completed.stdout.strip(),
                    "stderr": completed.stderr.strip(),
                }
            report["systemd_analyze"] = results
    return report


def shutil_which(name: str) -> str | None:
    for candidate in os.environ.get("PATH", "").split(os.pathsep):
        path = Path(candidate) / name
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
    return None


def inject_device_authorization(
    root: Path,
    authorization: Path,
    *,
    expected_serial: str,
    origin: str,
    expires_at: str | None = None,
    ca_file: Path | None = None,
    inventory: Path | None = None,
    trusted_base: Path | None = None,
) -> dict[str, Any]:
    """Inject one device's credential-free binding inputs into a copy root.

    Never logs, prints or persists the token outside the protected device.json.
    Expiry and one-time replay enforcement are enforced by the issuer at
    /api/v1/pull/discovery/register; firstboot retires the local file after a
    successful exchange.
    """
    resolved = _safe_root(root)
    if (resolved / "var/lib/ztd-bootstrap/state.json").exists():
        raise ValueError("Refusing injection into an initialized image")
    raw = assert_protected_file(authorization, 0o600, trusted_base)
    try:
        record = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ValueError("Invalid authorization record") from None
    if not isinstance(record, dict) or set(record) != {"device_id", "origin", "discovery_token"}:
        raise ValueError("Authorization record must contain exactly three fields")
    device_id = record["device_id"]
    token = record["discovery_token"]
    if not isinstance(device_id, str) or not DEVICE_ID_RE.fullmatch(device_id):
        raise ValueError("Invalid device identity")
    if (not isinstance(token, str) or not 32 <= len(token) <= 256
            or any(ord(char) < 33 or ord(char) > 126 for char in token)):
        raise ValueError("Invalid discovery token")
    if not isinstance(SERIAL_RE.fullmatch(expected_serial or ""), re.Match):
        raise ValueError("Expected hardware serial is required")
    normalized = normalize_https(origin)
    if normalize_https(record["origin"]) != normalized:
        raise ValueError("Authorization origin does not match operator origin")
    if inventory is not None:
        inventory_data = json.loads(assert_protected_file(inventory, 0o600, trusted_base))
        if inventory_data.get(device_id) != expected_serial:
            raise ValueError("Device identity is not bound to expected hardware serial")
    if expires_at:
        try:
            expiry = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
        except ValueError:
            raise ValueError("Invalid expiry timestamp") from None
        if expiry.tzinfo is None or expiry <= datetime.now(timezone.utc):
            raise ValueError("Authorization expiry must be in the future")

    existing = resolved / "etc/ztd/device.json"
    if existing.exists() or existing.is_symlink():
        if not existing.is_symlink() and json.loads(existing.read_text()) == record:
            pass  # idempotent replay after an interrupted first boot
        else:
            raise ValueError("Conflicting per-device authorization already injected")

    ztd = resolved / "etc/ztd"
    state_dir = resolved / "var/lib/ztd-bootstrap"
    ztd.mkdir(parents=True, exist_ok=True)
    state_dir.mkdir(parents=True, exist_ok=True)
    ztd.chmod(0o755)
    state_dir.chmod(0o700)
    _chown_root(ztd)
    _chown_root(state_dir)
    write_json(existing, record, 0o600)

    if ca_file is not None:
        certificate = assert_protected_file(ca_file, 0o644)
        if b"BEGIN CERTIFICATE" not in certificate or b"PRIVATE KEY" in certificate:
            raise ValueError("Only a public certificate may be injected")
        atomic_write(ztd / "pull-ca.pem", certificate, 0o644)

    metadata = {
        "schema": "ztd.device-injection/v1",
        "device_id": device_id,
        "origin": normalized,
        "expected_serial": expected_serial,
        "expires_at": expires_at,
        "injected_at": _now(),
        "retired": False,
        "retire_reason": None,
        "runtime_contract": {
            "config": "/etc/ztd/device.json",
            "fields": ["device_id", "origin", "discovery_token"],
            "retirement": "firstboot deletes device.json after successful discovery/register",
            "replay_guard": "issuer enforces single-use token bound to device_id and origin",
        },
    }
    write_json(state_dir / "authorization-meta.json", metadata, 0o600)
    return {"device_id": device_id, "origin": normalized, "expires_at": expires_at,
            "wrote": ["/etc/ztd/device.json", "/var/lib/ztd-bootstrap/authorization-meta.json"]}


def retire_device_authorization(root: Path, reason: str) -> dict[str, Any]:
    resolved = _safe_root(root)
    if not REASON_RE.fullmatch(reason):
        raise ValueError("Retire reason must be an uppercase operator code")
    device_json = resolved / "etc/ztd/device.json"
    if device_json.exists() or device_json.is_symlink():
        device_json.unlink()
    metadata_path = resolved / "var/lib/ztd-bootstrap/authorization-meta.json"
    metadata = json.loads(metadata_path.read_text(encoding="utf-8")) if metadata_path.exists() else {}
    metadata.update({"retired": True, "retire_reason": reason, "retired_at": _now()})
    write_json(metadata_path, metadata, 0o600)
    return {"retired": True, "device_id": metadata.get("device_id"), "reason": reason}


def mount_partition(image: Path, mountpoint: Path, partition: str = "rootfs",
                    readonly: bool = True) -> dict[str, Any]:
    _require_root("Mounting an image partition")
    part = find_partition(image, partition)
    mountpoint.mkdir(parents=True, exist_ok=True)
    if any(line.split()[1] == str(mountpoint) for line in Path("/proc/mounts").read_text().splitlines()
           if len(line.split()) > 1):
        raise ValueError("Mountpoint is already in use")
    fstype = "ext4" if partition == "rootfs" else "vfat"
    options = "ro" if readonly else "rw"
    subprocess.run(
        ["mount", "-t", fstype, "-o", f"loop,offset={part['start_byte']},{options},nodev,nosuid",
         str(image), str(mountpoint)], check=True,
    )
    entry = next((line for line in Path("/proc/mounts").read_text().splitlines()
                  if len(line.split()) > 1 and line.split()[1] == str(mountpoint)), None)
    if entry is None or ("ro," not in entry.split()[3] and entry.split()[3] != "ro"):
        if readonly:
            subprocess.run(["umount", str(mountpoint)], check=False)
            raise ValueError("Read-only mount validation failed")
    return {"mountpoint": str(mountpoint), "partition": part, "readonly": readonly,
            "mount_options": entry.split()[3] if entry else ""}


def unmount(mountpoint: Path) -> None:
    _require_root("Unmounting an image partition")
    resolved = mountpoint.resolve(strict=True)
    if resolved in PROTECTED_HOST_ROOTS or resolved == Path(resolved.anchor):
        raise ValueError("Refusing to unmount a host root")
    subprocess.run(["umount", str(resolved)], check=True)


def fsck_partition(image: Path, partition: str = "rootfs") -> dict[str, Any]:
    """Run e2fsck -n on a detached loop device; never modify the image."""
    _require_root("Filesystem integrity check")
    part = find_partition(image, partition)
    if part["name"] != "rootfs":
        raise ValueError("e2fsck is only supported for the ext4 rootfs")
    loop = subprocess.run(
        ["losetup", "--find", "--show", "--offset", str(part["start_byte"]),
         "--sizelimit", str(part["size_bytes"]), str(image)],
        check=True, capture_output=True, text=True,
    ).stdout.strip()
    try:
        result = subprocess.run(["e2fsck", "-fn", loop], capture_output=True, text=True, check=False)
    finally:
        subprocess.run(["losetup", "--detach", loop], check=False)
    if result.returncode != 0:
        raise ValueError(f"e2fsck failed: {result.stdout} {result.stderr}")
    return {"partition": partition, "returncode": result.returncode,
            "summary": result.stdout.strip().splitlines()[-1] if result.stdout.strip() else ""}


def verify_base(base: Path, published_sha256_file: Path | None = None,
                expected_sha256: str | None = None) -> dict[str, Any]:
    if not FILENAME_RE.fullmatch(base.name):
        raise ValueError("Base image filename must match the published Raspberry Pi OS Lite ARM64 pattern")
    if published_sha256_file is not None:
        lines = [line for line in published_sha256_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        matching = [line.split()[0] for line in lines if len(line.split()) >= 2 and line.split()[1] == base.name]
        if len(matching) != 1:
            raise ValueError("Published SHA256 sidecar has no unique entry for this filename")
        expected_sha256 = matching[0]
    if not expected_sha256 or not re.fullmatch(r"[0-9a-f]{64}", expected_sha256):
        raise ValueError("A 64-character published SHA256 is required")
    actual = sha256_file(base)
    if actual != expected_sha256:
        raise ValueError("Base image SHA256 does not match the published checksum")
    return {"filename": base.name, "sha256": actual, "verified": True,
            "source": "published-sha256" if published_sha256_file else "operator-supplied-sha256"}


def copy_for_build(source: Path, destination: Path, expected_sha256: str | None = None) -> dict[str, Any]:
    if source.resolve() == destination.resolve():
        raise ValueError("Build copy must be a different path from the base image")
    if not source.is_file():
        raise ValueError("Base image file not found")
    if expected_sha256 and sha256_file(source) != expected_sha256:
        raise ValueError("Base image checksum changed before copy")
    if destination.exists():
        raise ValueError("Refusing to overwrite an existing build copy")
    destination.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["cp", "--reflink=auto", "--", str(source), str(destination)], check=True)
    copied = sha256_file(destination)
    if expected_sha256 and copied != expected_sha256:
        raise ValueError("Build copy checksum mismatch")
    return {"source": str(source), "destination": str(destination), "sha256": copied}


def verify_final(image: Path, expected_sha256: str, mountpoint: Path) -> dict[str, Any]:
    actual = sha256_file(image)
    if actual != expected_sha256:
        raise ValueError("Final image checksum mismatch")
    mount = mount_partition(image, mountpoint, "rootfs", readonly=True)
    try:
        assert_clean_root(Path(mount["mountpoint"]))
        units = verify_units(Path(mount["mountpoint"]))
    finally:
        unmount(Path(mount["mountpoint"]))
    return {"sha256": actual, "partitions": parse_partition_table(image)["partitions"],
            "clean": True, "units": units["static"]}


def _load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true", help="run dependency-free self-tests")
    parser.add_argument("--version", action="version", version=TOOLKIT_VERSION)
    sub = parser.add_subparsers(dest="command")

    official = sub.add_parser("official-base", help="print required base image and checksum workflow")
    official.set_defaults(func=lambda args: print(json.dumps(OFFICIAL_BASE, indent=2)))

    base = sub.add_parser("verify-base", help="verify published filename and SHA256")
    base.add_argument("--base", type=Path, required=True)
    base.add_argument("--published-sha256-file", type=Path)
    base.add_argument("--expected-sha256")
    base.set_defaults(func=lambda args: print(json.dumps(
        verify_base(args.base, args.published_sha256_file, args.expected_sha256), indent=2)))

    inspect = sub.add_parser("inspect", help="discover MBR/GPT partition offsets")
    inspect.add_argument("--image", type=Path, required=True)
    inspect.set_defaults(func=lambda args: print(json.dumps(parse_partition_table(args.image), indent=2)))

    copy = sub.add_parser("copy-for-build", help="verify then copy a base image (never the USB)")
    copy.add_argument("--source", type=Path, required=True)
    copy.add_argument("--destination", type=Path, required=True)
    copy.add_argument("--expected-sha256")
    copy.set_defaults(func=lambda args: print(json.dumps(
        copy_for_build(args.source, args.destination, args.expected_sha256), indent=2)))

    mount_cmd = sub.add_parser("mount-ro", help="mount a copied image partition read-only")
    mount_cmd.add_argument("--image", type=Path, required=True)
    mount_cmd.add_argument("--mountpoint", type=Path, required=True)
    mount_cmd.add_argument("--partition", default="rootfs")
    mount_cmd.set_defaults(func=lambda args: print(json.dumps(
        mount_partition(args.image, args.mountpoint, args.partition, True), indent=2)))

    mount_rw = sub.add_parser("mount-rw", help="mount a copied image partition read-write for staging")
    mount_rw.add_argument("--image", type=Path, required=True)
    mount_rw.add_argument("--mountpoint", type=Path, required=True)
    mount_rw.add_argument("--partition", default="rootfs")
    mount_rw.set_defaults(func=lambda args: print(json.dumps(
        mount_partition(args.image, args.mountpoint, args.partition, False), indent=2)))

    umount = sub.add_parser("unmount", help="unmount an explicitly mounted image root")
    umount.add_argument("--mountpoint", type=Path, required=True)
    umount.set_defaults(func=lambda args: (unmount(args.mountpoint), print("UNMOUNTED")))

    clean = sub.add_parser("assert-clean", help="reject initialized/secret-bearing roots")
    clean.add_argument("--root", type=Path, required=True)
    clean.set_defaults(func=lambda args: (assert_clean_root(args.root), print("CLEAN")))

    units = sub.add_parser("verify-units", help="validate offline systemd unit files and enablement")
    units.add_argument("--root", type=Path, required=True)
    units.add_argument("--systemd-analyze", action="store_true")
    units.set_defaults(func=lambda args: print(json.dumps(
        verify_units(args.root, args.systemd_analyze), indent=2)))

    inject = sub.add_parser("inject-device", help="inject one device's protected authorization inputs")
    inject.add_argument("--root", type=Path, required=True)
    inject.add_argument("--authorization", type=Path, required=True)
    inject.add_argument("--expected-serial", required=True)
    inject.add_argument("--origin", required=True)
    inject.add_argument("--expires-at")
    inject.add_argument("--ca-file", type=Path)
    inject.add_argument("--inventory", type=Path)
    inject.set_defaults(func=lambda args: print(json.dumps(inject_device_authorization(
        args.root, args.authorization, expected_serial=args.expected_serial, origin=args.origin,
        expires_at=args.expires_at, ca_file=args.ca_file, inventory=args.inventory), indent=2)))

    retire = sub.add_parser("retire-device-authorization", help="remove consumed authorization material")
    retire.add_argument("--root", type=Path, required=True)
    retire.add_argument("--reason", required=True)
    retire.set_defaults(func=lambda args: print(json.dumps(
        retire_device_authorization(args.root, args.reason), indent=2)))

    check = sub.add_parser("fsck", help="read-only e2fsck of the ext4 rootfs")
    check.add_argument("--image", type=Path, required=True)
    check.add_argument("--partition", default="rootfs")
    check.set_defaults(func=lambda args: print(json.dumps(fsck_partition(args.image, args.partition), indent=2)))

    checksum = sub.add_parser("checksum", help="compute or write a SHA256 sidecar")
    checksum.add_argument("--file", type=Path, required=True)
    checksum.add_argument("--output", type=Path)
    checksum.set_defaults(func=lambda args: _checksum_command(args.file, args.output))

    final = sub.add_parser("verify-final", help="checksum + read-only clean/unit verification")
    final.add_argument("--image", type=Path, required=True)
    final.add_argument("--expected-sha256", required=True)
    final.add_argument("--mountpoint", type=Path, required=True)
    final.set_defaults(func=lambda args: print(json.dumps(
        verify_final(args.image, args.expected_sha256, args.mountpoint), indent=2)))
    return parser


def _checksum_command(path: Path, output: Path | None) -> None:
    digest = sha256_file(path)
    line = f"{digest}  {path.name}\n"
    if output:
        output.write_text(line, encoding="utf-8")
    print(line, end="")


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.self_test:
        from image_self_test import run
        return run()
    if not getattr(args, "func", None):
        parser.print_help()
        return 2
    try:
        args.func(args)
    except (ValueError, OSError, json.JSONDecodeError, subprocess.CalledProcessError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
