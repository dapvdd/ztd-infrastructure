from __future__ import annotations

import ipaddress
import json
import os
import queue
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional
from urllib.parse import urlsplit

# Pinned Monitoring hub source revision for local implementation/demo.
# Do not blindly clone moving main; this records the reviewed upstream state.
PINNED_MONITORING_HUB_COMMIT = "3afa0a954fac1b92cf9df7a29ed13bc82b5352e6"
PINNED_MONITORING_HUB_COMMIT_SHORT = "3afa0a9"


def _validate_real_ssh_endpoint(name: str, value: Any) -> str:
    """REAL_SSH endpoints must be reachable from the target Pi, not localhost."""
    raw = str(value or "").strip()
    try:
        parsed = urlsplit(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a valid HTTPS origin") from exc
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.path not in ("", "/")
    ):
        raise ValueError(f"{name} must be an HTTPS origin without credentials, query, or fragment")
    host = parsed.hostname.lower().rstrip(".")
    if host == "localhost":
        raise ValueError(f"{name} must be reachable from the target Raspberry Pi; localhost is not allowed for REAL_SSH")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None and (ip.is_loopback or ip.is_unspecified):
        raise ValueError(f"{name} must be reachable from the target Raspberry Pi; loopback/unspecified addresses are not allowed for REAL_SSH")
    return raw.rstrip("/")

DEFAULT_STAGES = [
    "validate_input",
    "pin_sources",
    "prepare_workspace",
    "stage_hubbrain_runtime",
    "stage_agent_v2",
    "provision_target",
    "verify_agent_v2",
    "verify_hubbrain",
    "finalize",
]

SECRET_KEYS = {
    "ssh_password",
    "ssh_private_key",
    "ssh_passphrase",
    "hub_key",
    "monitoring_hub_key",
    "mqtt_pass",
    "mqtt_password",
    "ztd_device_password",
    "device_password",
    "wifi_password",
    "tailscale_auth_key",
    "private_key",
    "password",
    "passphrase",
}

REDACTED = "***REDACTED***"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _job_root() -> Path:
    root = os.environ.get("ZTD_BOOTSTRAP_JOB_DIR")
    if root:
        return Path(root)
    return Path(tempfile.gettempdir()) / "ztd-bootstrap-jobs"


def _ensure_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


def _safe_id(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", value).strip("-") or "job"


def redact_secrets(value: Any, key_hint: str | None = None) -> Any:
    if key_hint and key_hint.lower() in SECRET_KEYS:
        return REDACTED
    if isinstance(value, dict):
        return {k: redact_secrets(v, str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [redact_secrets(v) for v in value]
    if isinstance(value, tuple):
        return tuple(redact_secrets(v) for v in value)
    if isinstance(value, str):
        redacted = value
        # best-effort masking for common KEY=secret patterns in command/log text
        for k in SECRET_KEYS:
            redacted = re.sub(rf"({re.escape(k)}\s*[=:]\s*)([^\s,;]+)", r"\1" + REDACTED, redacted, flags=re.IGNORECASE)
        return redacted
    return value


class JobStore:
    def __init__(self, root: Path | None = None):
        self.root = _ensure_dir(root or _job_root())
        self.runtime_secrets: Dict[str, List[str]] = {}

    def sanitize(self, job_id: str, value: Any) -> Any:
        value = redact_secrets(value)
        if isinstance(value, dict):
            return {k: self.sanitize(job_id, v) for k, v in value.items()}
        if isinstance(value, list):
            return [self.sanitize(job_id, v) for v in value]
        if isinstance(value, str):
            for secret in self.runtime_secrets.get(job_id, []):
                value = value.replace(secret, REDACTED)
        return value

    def job_dir(self, job_id: str) -> Path:
        return _ensure_dir(self.root / job_id)

    def state_path(self, job_id: str) -> Path:
        return self.job_dir(job_id) / "state.json"

    def events_path(self, job_id: str) -> Path:
        return self.job_dir(job_id) / "events.jsonl"

    def write_state(self, state: Dict[str, Any]) -> None:
        job_id = state["job_id"]
        path = self.state_path(job_id)
        tmp = path.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
        payload = json.dumps(self.sanitize(job_id, state), indent=2, ensure_ascii=False)
        tmp.write_text(payload, encoding="utf-8")
        last_exc: Exception | None = None
        for _ in range(10):
            try:
                os.replace(tmp, path)
                last_exc = None
                break
            except PermissionError as exc:
                last_exc = exc
                time.sleep(0.05)
        if last_exc is not None:
            # fallback: direct write (best effort) to avoid losing terminal state
            path.write_text(payload, encoding="utf-8")
            try:
                if tmp.exists():
                    tmp.unlink()
            except Exception:
                pass

    def read_state(self, job_id: str) -> Dict[str, Any]:
        path = self.state_path(job_id)
        if not path.exists():
            raise KeyError(job_id)
        # write_state replaces this file atomically; on Windows a concurrent
        # reader can hit the brief replace window. Retry boundedly, then let a
        # persistent permission error surface.
        for _ in range(10):
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except PermissionError:
                time.sleep(0.05)
        return json.loads(path.read_text(encoding="utf-8"))

    def append_event(self, job_id: str, event: Dict[str, Any]) -> Dict[str, Any]:
        safe = self.sanitize(job_id, event)
        safe.setdefault("ts", utc_now())
        safe.setdefault("job_id", job_id)
        with self.events_path(job_id).open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(safe, ensure_ascii=False) + "\n")
        return safe

    def read_events(self, job_id: str, after: int = 0) -> List[Dict[str, Any]]:
        path = self.events_path(job_id)
        if not path.exists():
            return []
        events = []
        with path.open("r", encoding="utf-8") as fh:
            for idx, line in enumerate(fh):
                if idx < after:
                    continue
                line = line.strip()
                if not line:
                    continue
                try:
                    events.append(json.loads(line))
                except Exception:
                    events.append({"ts": utc_now(), "type": "log", "message": line, "job_id": job_id})
        return events


def _initial_state(job_id: str, request: Dict[str, Any]) -> Dict[str, Any]:
    mode = request.get("mode", "LOCAL_DEMO")
    stages = []
    for name in DEFAULT_STAGES:
        stages.append({
            "name": name,
            "status": "pending",
            "started_at": None,
            "finished_at": None,
            "checkpoint": None,
            "error": None,
            "detail": None,
        })
    return {
        "job_id": job_id,
        "mode": mode,
        "status": "queued",
        "current_stage": None,
        "created_at": utc_now(),
        "started_at": None,
        "finished_at": None,
        "updated_at": utc_now(),
        "pinned_sources": {
            "monitoring_hub_commit": PINNED_MONITORING_HUB_COMMIT,
            "monitoring_hub_commit_short": PINNED_MONITORING_HUB_COMMIT_SHORT,
        },
        "request": redact_secrets(request),
        "stages": stages,
        "result": None,
        "error": None,
        "retry_count": 0,
        "workspace": None,
        "verification": {
            "agent_v2": {"verified": False, "mode": None, "detail": None},
            "hubbrain": {"verified": False, "mode": None, "detail": None},
        },
    }


class BootstrapJobManager:
    def __init__(self, store: JobStore | None = None):
        self.store = store or JobStore()
        self._threads: Dict[str, threading.Thread] = {}
        self._lock = threading.RLock()
        self._runtime: Dict[str, Dict[str, Any]] = {}

    def create_job(self, request: Dict[str, Any]) -> Dict[str, Any]:
        job_id = f"bootstrap-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:8]}"
        state = _initial_state(job_id, request)
        if state["mode"] == "REAL_SSH":
            self._runtime[job_id] = dict(request)
        self.store.runtime_secrets[job_id] = [str(v) for k, v in request.items()
                                            if k.lower() in SECRET_KEYS and v and v != REDACTED]
        self.store.write_state(state)
        self.store.append_event(job_id, {
            "type": "job_created",
            "message": f"Bootstrap job created in {state['mode']} mode",
            "mode": state["mode"],
            "pinned_sources": state["pinned_sources"],
        })
        self.start_job(job_id)
        return self.get_job(job_id)

    def get_job(self, job_id: str) -> Dict[str, Any]:
        return self.store.read_state(job_id)

    def list_jobs(self) -> List[Dict[str, Any]]:
        jobs = []
        if not self.store.root.exists():
            return jobs
        for child in self.store.root.iterdir():
            if child.is_dir() and (child / "state.json").exists():
                try:
                    jobs.append(self.store.read_state(child.name))
                except Exception:
                    continue
        jobs.sort(key=lambda j: j.get("created_at", ""), reverse=True)
        return jobs

    def get_events(self, job_id: str, after: int = 0) -> List[Dict[str, Any]]:
        # ensure job exists
        self.get_job(job_id)
        return self.store.read_events(job_id, after=after)

    def start_job(self, job_id: str, from_stage: str | None = None) -> None:
        with self._lock:
            existing = self._threads.get(job_id)
            if existing and existing.is_alive():
                return
            thread = threading.Thread(target=self._run_job, args=(job_id, from_stage), daemon=True)
            self._threads[job_id] = thread
            thread.start()

    def retry_job(self, job_id: str, runtime_request: Dict[str, Any] | None = None) -> Dict[str, Any]:
        with self._lock:
            worker = self._threads.get(job_id)
            if worker and worker.is_alive() and isinstance(worker, threading.Thread):
                # Terminal status is written by _emit before the worker's finally
                # block runs. A caller that just observed that status may retry
                # while cleanup is still in progress; give a real worker a bounded
                # join. Workers that are still genuinely active are still rejected
                # below; non-thread worker doubles have no cleanup phase.
                worker.join(timeout=2.0)
            worker = self._threads.get(job_id)
            if worker and worker.is_alive():
                raise ValueError("Job worker is still active; retry after cleanup")
            return self._retry_job_locked(job_id, runtime_request)

    def _retry_job_locked(self, job_id: str, runtime_request: Dict[str, Any] | None = None) -> Dict[str, Any]:
        state = self.get_job(job_id)
        if state.get("mode") == "REAL_SSH" and not runtime_request:
            raise ValueError("REAL_SSH retry requires fresh runtime credentials and binding validation")
        if state.get("status") == "running":
            raise ValueError("Job is already running")
        failed_stage = None
        for stage in state.get("stages", []):
            if stage.get("status") == "failed":
                failed_stage = stage["name"]
                break
        if not failed_stage:
            # allow retry from last non-completed stage if not succeeded
            for stage in state.get("stages", []):
                if stage.get("status") != "completed":
                    failed_stage = stage["name"]
                    break
        if not failed_stage:
            raise ValueError("No failed or pending stage to retry")
        if state.get("mode") == "REAL_SSH":
            # Re-upload credentials and rebuild from the pinned source on retry.
            failed_stage = "validate_input"
            for stage in state["stages"]:
                stage["status"] = "pending"
        if runtime_request is not None:
            self._runtime[job_id] = dict(runtime_request)
            self.store.runtime_secrets[job_id] = [str(v) for k, v in runtime_request.items()
                                                if k.lower() in SECRET_KEYS and v and v != REDACTED]
        state["status"] = "queued"
        state["error"] = None
        state["finished_at"] = None
        state["retry_count"] = int(state.get("retry_count", 0)) + 1
        # reset failed stage and subsequent stages
        seen = False
        for stage in state.get("stages", []):
            if stage["name"] == failed_stage:
                seen = True
            if seen and stage.get("status") != "completed":
                stage["status"] = "pending"
                stage["started_at"] = None
                stage["finished_at"] = None
                stage["error"] = None
                stage["detail"] = None
                stage["checkpoint"] = None
        self.store.write_state(state)
        self.store.append_event(job_id, {
            "type": "job_retry_requested",
            "message": f"Retry requested from stage {failed_stage}",
            "stage": failed_stage,
            "retry_count": state["retry_count"],
        })
        self.start_job(job_id, from_stage=failed_stage)
        return self.get_job(job_id)

    def _update_stage(self, state: Dict[str, Any], stage_name: str, **updates: Any) -> Dict[str, Any]:
        for stage in state.get("stages", []):
            if stage["name"] == stage_name:
                stage.update(updates)
                return stage
        raise KeyError(stage_name)

    def _emit(self, job_id: str, state: Dict[str, Any], event_type: str, message: str, **extra: Any) -> None:
        payload = {"type": event_type, "message": message, **extra}
        if "stage" not in payload and state.get("current_stage"):
            payload["stage"] = state.get("current_stage")
        self.store.append_event(job_id, payload)
        state["updated_at"] = utc_now()
        self.store.write_state(state)

    def _run_job(self, job_id: str, from_stage: str | None = None) -> None:
        state = self.get_job(job_id)
        request = self._runtime.pop(job_id, None)
        mode = state.get("mode", "LOCAL_DEMO")
        if request is None:
            if mode == "REAL_SSH":
                state.update(status="failed", error="Runtime context expired; submit fresh credentials")
                self.store.write_state(state)
                return
            request = state.get("request", {})
        state["status"] = "running"
        state["started_at"] = state.get("started_at") or utc_now()
        state["finished_at"] = None
        state["error"] = None
        self._emit(job_id, state, "job_started", f"Bootstrap execution started ({mode})", mode=mode)

        runner = LocalDemoRunner(self, job_id) if mode == "LOCAL_DEMO" else RealSshRunner(self, job_id)
        try:
            runner.run(state, request, from_stage=from_stage)
            # determine final status
            failed = [s for s in state["stages"] if s.get("status") == "failed"]
            if failed:
                state["status"] = "failed"
                state["error"] = failed[0].get("error") or f"Stage {failed[0]['name']} failed"
                self._emit(job_id, state, "job_failed", state["error"], stage=failed[0]["name"])
            else:
                state["status"] = "completed"
                state["result"] = state.get("result") or {
                    "mode": mode,
                    "message": "Bootstrap completed",
                    "pinned_sources": state.get("pinned_sources"),
                    "verification": state.get("verification"),
                }
                self._emit(job_id, state, "job_completed", "Bootstrap job completed", result=redact_secrets(state["result"]))
        except Exception as exc:
            state["status"] = "failed"
            state["error"] = str(exc)
            self._emit(job_id, state, "job_failed", f"Unhandled job failure: {exc}")
        finally:
            state["finished_at"] = utc_now()
            state["current_stage"] = None
            state["updated_at"] = utc_now()
            self.store.write_state(state)
            request.clear()
            self.store.runtime_secrets.pop(job_id, None)


class BaseRunner:
    def __init__(self, manager: BootstrapJobManager, job_id: str):
        self.manager = manager
        self.job_id = job_id
        self.store = manager.store

    def emit(self, state: Dict[str, Any], event_type: str, message: str, **extra: Any) -> None:
        self.manager._emit(self.job_id, state, event_type, message, **extra)

    def stage_start(self, state: Dict[str, Any], name: str) -> Dict[str, Any]:
        stage = self.manager._update_stage(state, name, status="running", started_at=utc_now(), error=None)
        state["current_stage"] = name
        self.emit(state, "stage_started", f"Stage started: {name}", stage=name)
        return stage

    def stage_complete(self, state: Dict[str, Any], name: str, detail: Any = None, checkpoint: str | None = None) -> None:
        self.manager._update_stage(state, name, status="completed", finished_at=utc_now(), detail=detail, checkpoint=checkpoint or "done")
        self.emit(state, "stage_completed", f"Stage completed: {name}", stage=name, detail=redact_secrets(detail), checkpoint=checkpoint or "done")

    def stage_fail(self, state: Dict[str, Any], name: str, error: str, detail: Any = None) -> None:
        self.manager._update_stage(state, name, status="failed", finished_at=utc_now(), error=error, detail=detail)
        self.emit(state, "stage_failed", f"Stage failed: {name}: {error}", stage=name, error=error, detail=redact_secrets(detail))

    def should_run(self, state: Dict[str, Any], name: str, from_stage: str | None) -> bool:
        stages = [s["name"] for s in state.get("stages", [])]
        if from_stage and name in stages and from_stage in stages:
            if stages.index(name) < stages.index(from_stage):
                stage = next(s for s in state["stages"] if s["name"] == name)
                return stage.get("status") != "completed"
        stage = next(s for s in state["stages"] if s["name"] == name)
        return stage.get("status") != "completed"


def _run_cmd(cmd: List[str], cwd: Path | None = None, timeout: int = 300) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(cmd, cwd=str(cwd) if cwd else None, capture_output=True, text=True, timeout=timeout)
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except FileNotFoundError as exc:
        return 127, "", str(exc)
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout if isinstance(exc.stdout, str) else (exc.stdout.decode(errors="replace") if exc.stdout else "")
        err = exc.stderr if isinstance(exc.stderr, str) else (exc.stderr.decode(errors="replace") if exc.stderr else "")
        return 124, out, (err + "\nTIMEOUT").strip()


def _copy_tree_contents(src: Path, dst: Path) -> None:
    dst.mkdir(parents=True, exist_ok=True)
    for item in src.iterdir():
        target = dst / item.name
        if (item.name in {".git", "__pycache__", "venv", ".venv"}
                or item.name.startswith(".env") or item.suffix in {".db", ".key", ".pem", ".crt"}):
            continue
        if item.is_dir():
            shutil.copytree(item, target, dirs_exist_ok=True,
                            ignore=shutil.ignore_patterns('.env*', '*.db*', '*.key', '*.pem', '*.crt', '__pycache__', 'venv', '.venv'))
        else:
            shutil.copy2(item, target)


def _resolve_monitoring_hub_source(request: Dict[str, Any]) -> Path:
    configured = request.get("monitoring_hub_source") or os.environ.get("ZTD_MONITORING_HUB_SOURCE")
    if configured:
        p = Path(str(configured))
        if p.name.lower() == "hub" and p.exists():
            return p
        if (p / "hub").exists():
            return p / "hub"
        if p.exists():
            return p
    default_repo = Path(r"C:\Users\user\Development\proyek-monitoring-dtedi")
    if (default_repo / "hub").exists():
        return default_repo / "hub"
    raise FileNotFoundError("Monitoring hub source not found; set monitoring_hub_source or ZTD_MONITORING_HUB_SOURCE")


def _resolve_agent_source() -> Path:
    # this file: apps/api/src/services/bootstrap_jobs.py -> repo root worktree/apps/agent
    here = Path(__file__).resolve()
    for parent in [here.parents[4] if len(here.parents) >= 5 else None, here.parents[3] if len(here.parents) >= 4 else None]:
        if not parent:
            continue
        candidate = parent / "apps" / "agent"
        if candidate.exists():
            return candidate
    # fallback relative to cwd
    cwd_candidate = Path.cwd() / "apps" / "agent"
    if cwd_candidate.exists():
        return cwd_candidate
    raise FileNotFoundError("Agent V2 source directory not found")


def _render_hub_env(req: Dict[str, Any]) -> str:
    _validate_runtime_env(req, ["hub_key", "mqtt_pass"])
    hub_id = req.get("monitoring_hub_id") or req.get("hub_id") or "hub-demo"
    hub_key = req.get("hub_key") or req.get("monitoring_hub_key") or "REPLACE_AT_RUNTIME"
    server_base = req.get("monitoring_url") or req.get("server_url") or "https://monitoring.example.com"
    server_base = str(server_base).rstrip("/")
    mqtt_host = req.get("mqtt_host") or "localhost"
    mqtt_port = str(req.get("mqtt_port") or "1883")
    mqtt_user = req.get("mqtt_user") or hub_id
    mqtt_pass = req.get("mqtt_pass") or req.get("mqtt_password") or "REPLACE_AT_RUNTIME"
    mqtt_topic = req.get("mqtt_topic") or "hs109rs/#"
    text = (
        f"MQTT_HOST={mqtt_host}\n"
        f"MQTT_PORT={mqtt_port}\n"
        f"MQTT_TOPIC={mqtt_topic}\n"
        f"MQTT_USER={mqtt_user}\n"
        f"MQTT_PASS={mqtt_pass}\n"
        f"HUB_ID={hub_id}\n"
        f"HUB_KEY={hub_key}\n"
        f"SERVER_URL={server_base}/api/iot\n"
        f"SERVER_DEVICES_URL={server_base}/api/devices\n"
        f"SERVER_UNAPPROVED_URL={server_base}/api/iot/unapproved\n"
        f"SERVER_COMMANDS_URL={server_base}/api/hub/commands\n"
        f"TLS_CERT_PATH=/etc/ztd/monitoring-ca.pem\n"
        f"EDGE_CACHE_DB_PATH=edge_cache.db\n"
    )
    return _quote_environment(text) if req.get("mode") == "REAL_SSH" else text


def _render_agent_env(req: Dict[str, Any]) -> str:
    _validate_runtime_env(req, ["ztd_device_password"])
    device_id = req.get("ztd_device_id") or req.get("device_id") or "raspi-demo"
    device_password = req.get("ztd_device_password") or req.get("device_password") or "REPLACE_AT_RUNTIME"
    prov = req.get("provisioning_url") or "https://provisioning.example.com"
    mon = req.get("monitoring_url") or "https://monitoring.example.com"
    hub_id = req.get("monitoring_hub_id") or req.get("hub_id") or "hub-demo"
    text = (
        f"ZTD_DEVICE_ID={device_id}\n"
        f"ZTD_DEVICE_PASSWORD={device_password}\n"
        f"ZTD_PROVISIONING_URL={prov}\n"
        f"ZTD_MONITORING_URL={mon}\n"
        f"ZTD_MONITORING_HUB_ID={hub_id}\n"
        f"ZTD_HUBBRAIN_CONFIG_OWNER=installer\n"
        "ZTD_TLS_CA_BUNDLE=/etc/ztd/monitoring-ca.pem\n"
    )
    return _quote_environment(text) if req.get("mode") == "REAL_SSH" else text


def _quote_environment(text: str) -> str:
    # systemd EnvironmentFile quoting preserves spaces, quotes, dollars and slashes.
    lines = []
    for line in text.splitlines():
        key, value = line.split("=", 1)
        value = value.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`")
        lines.append(f'{key}="{value}"')
    return "\n".join(lines) + "\n"


def _validate_runtime_env(req: Dict[str, Any], required: List[str]) -> None:
    if req.get("mode") != "REAL_SSH":
        return
    for key in required:
        if not req.get(key) or req[key] in {REDACTED, "REPLACE_AT_RUNTIME"}:
            raise ValueError("Missing runtime credentials")
    for key, value in req.items():
        if isinstance(value, str) and key not in {"ssh_private_key"} and any(c in value for c in "\r\n\x00"):
            raise ValueError("Runtime configuration must contain single-line values")


class LocalDemoRunner(BaseRunner):
    def run(self, state: Dict[str, Any], request: Dict[str, Any], from_stage: str | None = None) -> None:
        job_dir = self.store.job_dir(self.job_id)
        workspace = Path(state.get("workspace") or (job_dir / "workspace"))
        workspace.mkdir(parents=True, exist_ok=True)
        state["workspace"] = str(workspace)
        self.store.write_state(state)

        mode = "LOCAL_DEMO"
        self.emit(state, "log", f"LOCAL_DEMO: disposable workspace at {workspace}", level="info")
        self.emit(state, "log", "LOCAL_DEMO executes real file/staging/validation steps but does not install or verify services on a Raspberry Pi.", level="warning")

        # 1. validate_input
        if self.should_run(state, "validate_input", from_stage):
            self.stage_start(state, "validate_input")
            try:
                required = ["ztd_device_id", "provisioning_url", "monitoring_url", "monitoring_hub_id"]
                missing = [k for k in required if not str(request.get(k) or "").strip()]
                # allow device_id alias
                if "ztd_device_id" in missing and str(request.get("device_id") or "").strip():
                    missing.remove("ztd_device_id")
                if missing:
                    raise ValueError(f"Missing required fields: {', '.join(missing)}")
                self.emit(state, "log", f"Input validated for device {request.get('ztd_device_id') or request.get('device_id')}", level="info")
                self.stage_complete(state, "validate_input", detail={"mode": mode, "device_id": request.get("ztd_device_id") or request.get("device_id")})
            except Exception as exc:
                self.stage_fail(state, "validate_input", str(exc))
                return

        # 2. pin_sources
        hub_source = None
        agent_source = None
        source_commit = None
        if self.should_run(state, "pin_sources", from_stage):
            self.stage_start(state, "pin_sources")
            try:
                hub_source = _resolve_monitoring_hub_source(request)
                agent_source = _resolve_agent_source()
                self.emit(state, "log", f"Monitoring hub source: {hub_source}", level="info")
                self.emit(state, "log", f"Agent V2 source: {agent_source}", level="info")
                # determine actual commit of monitoring repo if available
                mon_repo = hub_source.parent if hub_source.name == "hub" else None
                if mon_repo and (mon_repo / ".git").exists():
                    rc, out, err = _run_cmd(["git", "rev-parse", "HEAD"], cwd=mon_repo, timeout=20)
                    if rc == 0:
                        source_commit = out.strip()
                        self.emit(state, "log", f"Monitoring source HEAD: {source_commit}", level="info")
                pinned = PINNED_MONITORING_HUB_COMMIT
                allow_unpinned = bool(request.get("allow_unpinned_source"))
                pin_match = (source_commit == pinned) if source_commit else None
                if source_commit and source_commit != pinned and not allow_unpinned:
                    raise ValueError(
                        f"Monitoring hub source is not at pinned commit {pinned}. Found {source_commit}. "
                        "Checkout the pinned revision or pass allow_unpinned_source=true for an explicit local override."
                    )
                detail = {
                    "hub_source": str(hub_source),
                    "agent_source": str(agent_source),
                    "source_commit": source_commit,
                    "pinned_commit": pinned,
                    "pin_match": pin_match,
                    "pinned": bool(pin_match) if source_commit else False,
                }
                state["pinned_sources"].update({"source_commit": source_commit, "pin_match": pin_match})
                self.stage_complete(state, "pin_sources", detail=detail, checkpoint=source_commit or pinned)
            except Exception as exc:
                self.stage_fail(state, "pin_sources", str(exc))
                return
        else:
            try:
                hub_source = _resolve_monitoring_hub_source(request)
                agent_source = _resolve_agent_source()
            except Exception:
                hub_source = hub_source
                agent_source = agent_source

        # 3. prepare_workspace
        if self.should_run(state, "prepare_workspace", from_stage):
            self.stage_start(state, "prepare_workspace")
            try:
                for sub in ["hub", "agent", "etc", "state", "logs"]:
                    (workspace / sub).mkdir(parents=True, exist_ok=True)
                self.emit(state, "log", f"Prepared disposable workspace layout under {workspace}", level="info")
                self.stage_complete(state, "prepare_workspace", detail={"workspace": str(workspace)})
            except Exception as exc:
                self.stage_fail(state, "prepare_workspace", str(exc))
                return

        # 4. stage_hubbrain_runtime
        if self.should_run(state, "stage_hubbrain_runtime", from_stage):
            self.stage_start(state, "stage_hubbrain_runtime")
            try:
                if hub_source is None:
                    hub_source = _resolve_monitoring_hub_source(request)
                dest = workspace / "hub"
                if dest.exists():
                    shutil.rmtree(dest)
                _copy_tree_contents(hub_source, dest)
                required_files = ["main.py", "requirements.txt"]
                missing = [f for f in required_files if not (dest / f).exists()]
                if missing:
                    raise ValueError(f"HubBrain runtime missing required files after staging: {missing}")
                hub_env = _render_hub_env(request)
                (workspace / "etc" / "hub.env").write_text(hub_env, encoding="utf-8")
                self.emit(state, "log", f"Staged HubBrain runtime files to {dest}", level="info")
                self.emit(state, "log", "Rendered hub.env with runtime-supplied values (secrets redacted in logs/state)", level="info")
                self.stage_complete(state, "stage_hubbrain_runtime", detail={
                    "files": sorted([p.name for p in dest.iterdir() if p.is_file()])[:50],
                    "env_file": str(workspace / "etc" / "hub.env"),
                    "pinned_commit": state.get("pinned_sources", {}).get("monitoring_hub_commit"),
                })
            except Exception as exc:
                self.stage_fail(state, "stage_hubbrain_runtime", str(exc))
                return

        # 5. stage_agent_v2
        if self.should_run(state, "stage_agent_v2", from_stage):
            self.stage_start(state, "stage_agent_v2")
            try:
                if agent_source is None:
                    agent_source = _resolve_agent_source()
                dest = workspace / "agent"
                if dest.exists():
                    shutil.rmtree(dest)
                _copy_tree_contents(agent_source, dest)
                required_files = ["agent_v2.py", "hubbrain_adapter.py"]
                missing = [f for f in required_files if not (dest / f).exists()]
                if missing:
                    raise ValueError(f"Agent V2 runtime missing required files after staging: {missing}")
                agent_env = _render_agent_env(request)
                (workspace / "etc" / "agent.env").write_text(agent_env, encoding="utf-8")
                self.emit(state, "log", f"Staged Agent V2 runtime files to {dest}", level="info")
                self.emit(state, "log", "Rendered agent.env with runtime-supplied values (secrets redacted in logs/state)", level="info")
                self.stage_complete(state, "stage_agent_v2", detail={
                    "files": sorted([p.name for p in dest.iterdir() if p.is_file()])[:50],
                    "env_file": str(workspace / "etc" / "agent.env"),
                })
            except Exception as exc:
                self.stage_fail(state, "stage_agent_v2", str(exc))
                return

        # 6. provision_target
        if self.should_run(state, "provision_target", from_stage):
            self.stage_start(state, "provision_target")
            try:
                # Real local execution steps: create venv (best effort), compile checks
                venv_dir = workspace / "venv"
                venv_ok = False
                venv_detail = None
                if not venv_dir.exists():
                    self.emit(state, "log", "Creating local demo Python virtual environment (real execution)...", level="info")
                    rc, out, err = _run_cmd([os.environ.get("PYTHON", "python"), "-m", "venv", str(venv_dir)], timeout=180)
                    combined = (out + "\n" + err).strip()
                    if combined:
                        for line in combined.splitlines()[-20:]:
                            self.emit(state, "log", line, level="info")
                    if rc == 0:
                        venv_ok = True
                        venv_detail = "created"
                    else:
                        venv_detail = f"venv creation failed (rc={rc}); continuing with syntax/structure checks"
                        self.emit(state, "log", venv_detail, level="warning")
                else:
                    venv_ok = True
                    venv_detail = "existing"
                # syntax checks are real execution
                checks = []
                py = os.environ.get("PYTHON", "python")
                for label, path in [
                    ("hubbrain.main", workspace / "hub" / "main.py"),
                    ("agent_v2", workspace / "agent" / "agent_v2.py"),
                    ("hubbrain_adapter", workspace / "agent" / "hubbrain_adapter.py"),
                ]:
                    if path.exists():
                        rc, out, err = _run_cmd([py, "-m", "py_compile", str(path)], timeout=60)
                        checks.append({"target": label, "rc": rc, "ok": rc == 0, "stderr": (err or "").strip()[-400:]})
                        self.emit(state, "log", f"py_compile {label}: {'ok' if rc == 0 else 'failed'}", level="info" if rc == 0 else "error")
                    else:
                        checks.append({"target": label, "rc": 2, "ok": False, "stderr": "missing"})
                if any(not c["ok"] for c in checks):
                    raise ValueError(f"Provisioning validation failed: {checks}")
                self.emit(state, "log", "LOCAL_DEMO provision_target completed: artifacts staged and validated in disposable workspace (no remote device changes).", level="info")
                self.stage_complete(state, "provision_target", detail={
                    "mode": mode,
                    "workspace": str(workspace),
                    "venv": {"ok": venv_ok, "detail": venv_detail},
                    "checks": checks,
                    "note": "Disposable local target; no Raspberry Pi system services installed.",
                })
            except Exception as exc:
                self.stage_fail(state, "provision_target", str(exc))
                return

        # 7. verify_agent_v2
        if self.should_run(state, "verify_agent_v2", from_stage):
            self.stage_start(state, "verify_agent_v2")
            try:
                agent_py = workspace / "agent" / "agent_v2.py"
                agent_env = workspace / "etc" / "agent.env"
                ok = agent_py.exists() and agent_env.exists()
                detail = {
                    "verified": bool(ok),
                    "verification_mode": "LOCAL_DEMO_SIMULATED",
                    "installed_on_real_device": False,
                    "artifacts": {"agent_v2.py": agent_py.exists(), "agent.env": agent_env.exists()},
                    "note": "Agent V2 service/process verification on a real Raspberry Pi is not performed in LOCAL_DEMO.",
                }
                state.setdefault("verification", {})["agent_v2"] = {
                    "verified": bool(ok),
                    "mode": "LOCAL_DEMO_SIMULATED",
                    "detail": detail["note"],
                }
                if not ok:
                    raise ValueError("Agent V2 verification failed: required artifacts missing")
                self.emit(state, "log", "Agent V2 verification: artifacts present (LOCAL_DEMO_SIMULATED, not a real-device service verification)", level="warning")
                self.stage_complete(state, "verify_agent_v2", detail=detail)
            except Exception as exc:
                self.stage_fail(state, "verify_agent_v2", str(exc))
                return

        # 8. verify_hubbrain
        if self.should_run(state, "verify_hubbrain", from_stage):
            self.stage_start(state, "verify_hubbrain")
            try:
                hub_main = workspace / "hub" / "main.py"
                hub_env = workspace / "etc" / "hub.env"
                ok = hub_main.exists() and hub_env.exists()
                detail = {
                    "verified": bool(ok),
                    "verification_mode": "LOCAL_DEMO_SIMULATED",
                    "installed_on_real_device": False,
                    "artifacts": {"main.py": hub_main.exists(), "hub.env": hub_env.exists()},
                    "pinned_commit": state.get("pinned_sources", {}).get("monitoring_hub_commit"),
                    "note": "HubBrain service/process verification on a real Raspberry Pi is not performed in LOCAL_DEMO.",
                }
                state.setdefault("verification", {})["hubbrain"] = {
                    "verified": bool(ok),
                    "mode": "LOCAL_DEMO_SIMULATED",
                    "detail": detail["note"],
                }
                if not ok:
                    raise ValueError("HubBrain verification failed: required artifacts missing")
                self.emit(state, "log", "HubBrain verification: artifacts present (LOCAL_DEMO_SIMULATED, not a real-device service verification)", level="warning")
                self.stage_complete(state, "verify_hubbrain", detail=detail)
            except Exception as exc:
                self.stage_fail(state, "verify_hubbrain", str(exc))
                return

        # 9. finalize
        if self.should_run(state, "finalize", from_stage):
            self.stage_start(state, "finalize")
            try:
                result = {
                    "mode": mode,
                    "status": "completed",
                    "workspace": str(workspace),
                    "pinned_sources": state.get("pinned_sources"),
                    "verification": state.get("verification"),
                    "real_device_verified": False,
                    "note": "LOCAL_DEMO completed with real local execution and artifact validation. Real Raspberry Pi installation/service verification requires REAL_SSH against a reachable target.",
                }
                state["result"] = result
                self.emit(state, "log", "Finalize: job completed (LOCAL_DEMO).", level="info")
                self.stage_complete(state, "finalize", detail=result)
            except Exception as exc:
                self.stage_fail(state, "finalize", str(exc))
                return


def _remote_bash(script: str) -> str:
    # return a single bash -lc command with safely quoted heredoc payload
    return "bash -s <<'ZTD_REMOTE_SCRIPT'\n" + script + "\nZTD_REMOTE_SCRIPT\n"


class RealSshRunner(BaseRunner):
    def run(self, state: Dict[str, Any], request: Dict[str, Any], from_stage: str | None = None) -> None:
        mode = "REAL_SSH"
        host = request.get("host") or request.get("target_ip") or request.get("hostname")
        port = int(request.get("port") or 22)
        username = request.get("username") or request.get("ssh_user")
        password = request.get("ssh_password")
        pkey_text = request.get("ssh_private_key")
        passphrase = request.get("ssh_passphrase")
        if not host or not username:
            state["status"] = "failed"
            self.stage_fail(state, "validate_input", "REAL_SSH requires host and username")
            return
        if not password and not pkey_text:
            state["status"] = "failed"
            self.stage_fail(state, "validate_input", "REAL_SSH requires runtime-provided ssh_password or ssh_private_key")
            return

        # stage 1 validate
        if self.should_run(state, "validate_input", from_stage):
            self.stage_start(state, "validate_input")
            try:
                required = ["ztd_device_id", "provisioning_url", "monitoring_url", "monitoring_hub_id"]
                missing = [k for k in required if not str(request.get(k) or "").strip()]
                if "ztd_device_id" in missing and str(request.get("device_id") or "").strip():
                    missing.remove("ztd_device_id")
                if missing:
                    raise ValueError(f"Missing required fields: {', '.join(missing)}")
                request["provisioning_url"] = _validate_real_ssh_endpoint("provisioning_url", request.get("provisioning_url"))
                request["monitoring_url"] = _validate_real_ssh_endpoint("monitoring_url", request.get("monitoring_url"))
                self.emit(state, "log", f"Validated REAL_SSH request for {username}@{host}:{port}", level="info")
                self.stage_complete(state, "validate_input", detail={"host": host, "port": port, "username": username})
            except Exception as exc:
                self.stage_fail(state, "validate_input", str(exc))
                return

        # stage 2 pin sources (local pin record; remote install uses uploaded/pinned content)
        hub_source = None
        agent_source = None
        if self.should_run(state, "pin_sources", from_stage):
            self.stage_start(state, "pin_sources")
            try:
                hub_source = _resolve_monitoring_hub_source(request)
                agent_source = _resolve_agent_source()
                mon_repo = hub_source.parent if hub_source.name == "hub" else None
                source_commit = None
                if mon_repo and (mon_repo / ".git").exists():
                    rc, out, err = _run_cmd(["git", "rev-parse", "HEAD"], cwd=mon_repo, timeout=20)
                    if rc == 0:
                        source_commit = out.strip()
                pinned = PINNED_MONITORING_HUB_COMMIT
                if source_commit != pinned:
                    raise ValueError(f"Monitoring hub source is not at pinned commit {pinned}. Found {source_commit}.")
                rc, changes, _ = _run_cmd(["git", "status", "--porcelain", "--untracked-files=normal", "--", "hub"], cwd=mon_repo, timeout=20)
                if rc != 0 or changes.strip():
                    raise ValueError("Monitoring hub source must be an unchanged pinned checkout")
                state["pinned_sources"].update({"source_commit": source_commit, "pin_match": (source_commit == pinned) if source_commit else None})
                self.stage_complete(state, "pin_sources", detail={"source_commit": source_commit, "pinned_commit": pinned})
            except Exception as exc:
                self.stage_fail(state, "pin_sources", str(exc))
                return
        else:
            try:
                hub_source = _resolve_monitoring_hub_source(request)
                agent_source = _resolve_agent_source()
            except Exception:
                pass

        # stage 3 prepare_workspace (local staging bundle)
        staging_dir = Path(self.store.job_dir(self.job_id)) / "remote-staging"
        if self.should_run(state, "prepare_workspace", from_stage):
            self.stage_start(state, "prepare_workspace")
            try:
                if staging_dir.exists():
                    shutil.rmtree(staging_dir)
                (staging_dir / "hub").mkdir(parents=True, exist_ok=True)
                (staging_dir / "agent").mkdir(parents=True, exist_ok=True)
                (staging_dir / "etc").mkdir(parents=True, exist_ok=True)
                self.emit(state, "log", f"Prepared local remote-staging bundle at {staging_dir}", level="info")
                self.stage_complete(state, "prepare_workspace", detail={"staging_dir": str(staging_dir)})
            except Exception as exc:
                self.stage_fail(state, "prepare_workspace", str(exc))
                return

        # stage 4 stage_hubbrain_runtime
        if self.should_run(state, "stage_hubbrain_runtime", from_stage):
            self.stage_start(state, "stage_hubbrain_runtime")
            try:
                if hub_source is None:
                    hub_source = _resolve_monitoring_hub_source(request)
                dest = staging_dir / "hub"
                if dest.exists():
                    shutil.rmtree(dest)
                _copy_tree_contents(hub_source, dest)
                _render_hub_env(request)  # Validate only: no local secret-bearing file.
                self.stage_complete(state, "stage_hubbrain_runtime", detail={"hub_files": len(list(dest.rglob('*')))})
            except Exception as exc:
                self.stage_fail(state, "stage_hubbrain_runtime", str(exc))
                return

        # stage 5 stage_agent_v2
        if self.should_run(state, "stage_agent_v2", from_stage):
            self.stage_start(state, "stage_agent_v2")
            try:
                if agent_source is None:
                    agent_source = _resolve_agent_source()
                dest = staging_dir / "agent"
                if dest.exists():
                    shutil.rmtree(dest)
                _copy_tree_contents(agent_source, dest)
                _render_agent_env(request)  # Validate only: no local secret-bearing file.
                self.stage_complete(state, "stage_agent_v2", detail={"agent_files": len(list(dest.rglob('*')))})
            except Exception as exc:
                self.stage_fail(state, "stage_agent_v2", str(exc))
                return

        # For remaining stages we need paramiko and SSH connectivity
        try:
            import paramiko  # type: ignore
        except Exception as exc:
            msg = f"paramiko is required for REAL_SSH mode but is not available: {exc}"
            for name in ["provision_target", "verify_agent_v2", "verify_hubbrain", "finalize"]:
                if self.should_run(state, name, from_stage):
                    self.stage_start(state, name)
                    self.stage_fail(state, name, msg)
            return

        client = paramiko.SSHClient()
        client.load_system_host_keys()
        known_hosts = os.environ.get("ZTD_BOOTSTRAP_KNOWN_HOSTS")
        if known_hosts:
            client.load_host_keys(known_hosts)
        client.set_missing_host_key_policy(paramiko.RejectPolicy())
        connect_kwargs: Dict[str, Any] = {
            "hostname": host,
            "port": port,
            "username": username,
            "timeout": 20,
            "banner_timeout": 20,
            "auth_timeout": 20,
            "look_for_keys": False,
            "allow_agent": False,
        }
        if pkey_text:
            try:
                key_obj = None
                for key_cls in (paramiko.RSAKey, paramiko.Ed25519Key, paramiko.ECDSAKey):
                    try:
                        key_obj = key_cls.from_private_key(__import__("io").StringIO(pkey_text), password=passphrase)
                        break
                    except Exception:
                        continue
                if key_obj is None:
                    raise ValueError("Unsupported or invalid SSH private key format")
                connect_kwargs["pkey"] = key_obj
            except Exception as exc:
                for name in ["provision_target", "verify_agent_v2", "verify_hubbrain", "finalize"]:
                    if self.should_run(state, name, from_stage):
                        self.stage_start(state, name)
                        self.stage_fail(state, name, f"SSH key error: {exc}")
                return
        if password:
            connect_kwargs["password"] = password

        try:
            self.emit(state, "log", f"Connecting to {username}@{host}:{port} via SSH...", level="info")
            client.connect(**connect_kwargs)
            self.emit(state, "log", "SSH connection established.", level="info")
        except Exception as exc:
            for name in ["provision_target", "verify_agent_v2", "verify_hubbrain", "finalize"]:
                if self.should_run(state, name, from_stage):
                    self.stage_start(state, name)
                    self.stage_fail(state, name, f"SSH connection failed: {exc}")
            return

        try:
            sftp = client.open_sftp()
        except Exception as exc:
            client.close()
            for name in ["provision_target", "verify_agent_v2", "verify_hubbrain", "finalize"]:
                if self.should_run(state, name, from_stage):
                    self.stage_start(state, name)
                    self.stage_fail(state, name, f"SFTP unavailable: {exc}")
            return

        remote_base = f"/tmp/ztd-bootstrap-{_safe_id(self.job_id)}"
        remote_state = f"{remote_base}/state"
        remote_hub = f"{remote_base}/hub"
        remote_agent = f"{remote_base}/agent"
        remote_etc = f"{remote_base}/etc"

        def rexec(command: str, timeout: int = 300, stage: str | None = None) -> tuple[int, str, str]:
            self.emit(state, "log", f"$ {redact_secrets(command)}", level="info", stage=stage or state.get("current_stage"))
            stdin, stdout, stderr = client.exec_command(command, timeout=timeout)
            try:
                if stdin:
                    stdin.close()
            except Exception:
                pass
            out_chunks = []
            err_chunks = []
            # stream stdout incrementally
            chan = stdout.channel
            start = time.time()
            while True:
                if chan.recv_ready():
                    data = chan.recv(4096).decode("utf-8", errors="replace")
                    if data:
                        out_chunks.append(data)
                        # Remote programs can echo escaped or chunked credentials.
                        # Keep output in this execution only, never in job events.
                if chan.recv_stderr_ready():
                    data = chan.recv_stderr(4096).decode("utf-8", errors="replace")
                    if data:
                        err_chunks.append(data)
                        # Do not persist untrusted remote stderr either.
                if chan.exit_status_ready() and not chan.recv_ready() and not chan.recv_stderr_ready():
                    break
                if time.time() - start > timeout:
                    try:
                        chan.close()
                    except Exception:
                        pass
                    return 124, "".join(out_chunks), "".join(err_chunks) + "\nTIMEOUT"
                time.sleep(0.2)
            rc = chan.recv_exit_status() if chan.exit_status_ready() else -1
            if rc == -1:
                # Channel closed without clean exit status; wait briefly for status propagation.
                deadline = time.time() + 5
                while time.time() < deadline and not chan.exit_status_ready():
                    time.sleep(0.2)
                if chan.exit_status_ready():
                    rc = chan.recv_exit_status()
            return rc, "".join(out_chunks), "".join(err_chunks)

        def remote_mkdirs(path: str) -> None:
            parts = path.strip("/").split("/")
            cur = ""
            for part in parts:
                cur += "/" + part
                try:
                    sftp.stat(cur)
                except IOError:
                    sftp.mkdir(cur)

        try:
            # 6 provision_target: upload and run remote install steps with checkpoints
            if self.should_run(state, "provision_target", from_stage):
                self.stage_start(state, "provision_target")
                try:
                    for d in [remote_base, remote_state, remote_hub, remote_agent, remote_etc]:
                        remote_mkdirs(d)
                    self.emit(state, "log", f"Uploading staged HubBrain and Agent V2 runtime to {remote_base} ...", level="info", stage="provision_target")

                    def put_dir(local_dir: Path, remote_dir: str):
                        remote_mkdirs(remote_dir)
                        for root, dirs, files in os.walk(local_dir):
                            rel = os.path.relpath(root, local_dir)
                            rdir = remote_dir if rel == "." else remote_dir + "/" + rel.replace("\\", "/")
                            remote_mkdirs(rdir)
                            for f in files:
                                lp = Path(root) / f
                                rp = rdir + "/" + f
                                sftp.put(str(lp), rp)

                    put_dir(staging_dir / "hub", remote_hub)
                    put_dir(staging_dir / "agent", remote_agent)
                    # Create private remote directory before transferring credentials;
                    # SFTP.open('w') alone can briefly create world-readable files.
                    sftp.chmod(remote_base, 0o700)
                    sftp.chmod(remote_etc, 0o700)
                    for filename, contents in (("hub.env", _render_hub_env(request)),
                                               ("agent.env", _render_agent_env(request))):
                        remote_path = remote_etc + "/" + filename
                        with sftp.file(remote_path, "w") as fh:
                            sftp.chmod(remote_path, 0o600)
                            fh.write(contents)
                    ca_path = os.environ.get("ZTD_MONITORING_CA_BUNDLE")
                    if not ca_path or not Path(ca_path).is_file():
                        raise ValueError("Server Monitoring CA bundle is required")
                    sftp.put(ca_path, remote_etc + "/monitoring-ca.pem")
                    self.emit(state, "log", "Upload complete.", level="info", stage="provision_target")

                    # generate and run remote unified bootstrap script (checkpointed)
                    remote_script = self._build_remote_script(request, remote_base, remote_hub, remote_agent, remote_etc, remote_state)
                    script_path = f"{remote_base}/run_bootstrap.sh"
                    with sftp.file(script_path, "w") as fh:
                        fh.write(remote_script)
                    rexec(f"chmod +x {shlex.quote(script_path)}", timeout=30, stage="provision_target")
                    script_cmd = f"sudo -n bash {shlex.quote(script_path)}"
                    rc, out, err = rexec(script_cmd, timeout=1800, stage="provision_target")
                    for _retry in range(2):
                        if rc != -1:
                            break
                        self.emit(state, "log", f"SSH channel dropped (rc=-1); reconnecting and retrying provision script (attempt {_retry + 2}/3)...", level="warning", stage="provision_target")
                        try:
                            try:
                                sftp.close()
                            except Exception:
                                pass
                            try:
                                client.close()
                            except Exception:
                                pass
                        except Exception:
                            pass
                        time.sleep(5)
                        # reconnect
                        client = paramiko.SSHClient()
                        client.load_system_host_keys()
                        known_hosts = os.environ.get("ZTD_BOOTSTRAP_KNOWN_HOSTS")
                        if known_hosts:
                            client.load_host_keys(known_hosts)
                        client.set_missing_host_key_policy(paramiko.RejectPolicy())
                        connect_kwargs2 = dict(connect_kwargs)
                        client.connect(**connect_kwargs2)
                        sftp = client.open_sftp()
                        # recreate rexec bound to new client
                        def _rexec2(command: str, timeout: int = 300, stage: str | None = None) -> tuple[int, str, str]:
                            self.emit(state, "log", f"$ {redact_secrets(command)}", level="info", stage=stage or state.get("current_stage"))
                            stdin, stdout, stderr = client.exec_command(command, timeout=timeout)
                            try:
                                if stdin:
                                    stdin.close()
                            except Exception:
                                pass
                            out_chunks = []
                            err_chunks = []
                            chan = stdout.channel
                            start = time.time()
                            while True:
                                if chan.recv_ready():
                                    data = chan.recv(4096).decode("utf-8", errors="replace")
                                    if data:
                                        out_chunks.append(data)
                                if chan.recv_stderr_ready():
                                    data = chan.recv_stderr(4096).decode("utf-8", errors="replace")
                                    if data:
                                        err_chunks.append(data)
                                if chan.exit_status_ready() and not chan.recv_ready() and not chan.recv_stderr_ready():
                                    break
                                if time.time() - start > timeout:
                                    try:
                                        chan.close()
                                    except Exception:
                                        pass
                                    return 124, "".join(out_chunks), "".join(err_chunks) + "\nTIMEOUT"
                                time.sleep(0.2)
                            rc2 = chan.recv_exit_status() if chan.exit_status_ready() else -1
                            if rc2 == -1:
                                deadline = time.time() + 5
                                while time.time() < deadline and not chan.exit_status_ready():
                                    time.sleep(0.2)
                                if chan.exit_status_ready():
                                    rc2 = chan.recv_exit_status()
                            return rc2, "".join(out_chunks), "".join(err_chunks)
                        rexec = _rexec2
                        rc, out, err = rexec(script_cmd, timeout=1800, stage="provision_target")
                    if rc != 0:
                        tail = (out or "")[-1500:] + "\n---stderr---\n" + (err or "")[-1500:]
                        raise ValueError(f"Remote bootstrap script failed with exit code {rc}: {tail[-3000:]}")
                    ck_cmd = (
                        f"test -f {shlex.quote(remote_state)}/remote_install_mosquitto.done && echo MOSQUITTO_INSTALL_CK; "
                        f"test -f {shlex.quote(remote_state)}/remote_verify_mosquitto.done && echo MOSQUITTO_VERIFY_CK; true"
                    )
                    _, ck_out, _ = rexec(ck_cmd, timeout=30, stage="provision_target")
                    self.stage_complete(state, "provision_target", detail={
                        "remote_base": remote_base,
                        "exit_code": rc,
                        "checkpoints": {
                            "remote_install_mosquitto": "MOSQUITTO_INSTALL_CK" in ck_out,
                            "remote_verify_mosquitto": "MOSQUITTO_VERIFY_CK" in ck_out,
                        },
                        "mosquitto": {
                            "config_path": "/etc/mosquitto/conf.d/ztd-bootstrap.conf",
                            "passwd_path": "/etc/mosquitto/ztd-passwd",
                            "service": "mosquitto",
                            "default_bind": str(request.get("mqtt_bind_address") or request.get("mosquitto_bind_address") or "127.0.0.1"),
                            "port": str(request.get("mqtt_port") or 1883),
                        },
                    })
                except Exception as exc:
                    self.stage_fail(state, "provision_target", str(exc))
                    return

            # 7 verify_agent_v2
            if self.should_run(state, "verify_agent_v2", from_stage):
                self.stage_start(state, "verify_agent_v2")
                try:
                    # verification: files/service presence and status on remote
                    cmd = (
                        "set -e; "
                        "test -f /opt/ztd/agent_v2.py; "
                        "sudo -n test -f /etc/ztd/agent.env; "
                        "sudo -n systemctl is-enabled ztd-agent-v2 >/dev/null; "
                        "for i in 1 2 3 4 5 6 7 8 9 10; do sudo -n systemctl is-active ztd-agent-v2 >/dev/null && break; sleep 3; done; "
                        "sudo -n systemctl is-active ztd-agent-v2 >/dev/null; "
                        "echo AGENT_V2_FILES_OK"
                    )
                    rc, out, err = rexec(cmd, timeout=120, stage="verify_agent_v2")
                    ok = rc == 0 and "AGENT_V2_FILES_OK" in out
                    detail = {
                        "verified": bool(ok),
                        "verification_mode": "REAL_SSH_REMOTE_CHECK",
                        "installed_on_real_device": True,
                        "remote_checks": {"files_ok": "AGENT_V2_FILES_OK" in out, "exit_code": rc},
                        "note": "Remote file/service checks executed over SSH. Active service health depends on runtime credentials and device environment.",
                    }
                    state.setdefault("verification", {})["agent_v2"] = {"verified": bool(ok), "mode": "REAL_SSH_REMOTE_CHECK", "detail": detail["note"]}
                    if not ok:
                        raise ValueError("Remote Agent V2 verification failed")
                    self.stage_complete(state, "verify_agent_v2", detail=detail)
                except Exception as exc:
                    self.stage_fail(state, "verify_agent_v2", str(exc))
                    return

            # 8 verify_hubbrain
            if self.should_run(state, "verify_hubbrain", from_stage):
                self.stage_start(state, "verify_hubbrain")
                try:
                    mqtt_port = str(request.get("mqtt_port") or 1883).strip()
                    if not mqtt_port.isdigit():
                        mqtt_port = "1883"
                    cmd = (
                        "set -e; "
                        "test -f /opt/ztd/hubbrain/main.py; "
                        "sudo -n test -f /etc/ztd/hubbrain.env; "
                        "sudo -n systemctl is-enabled ztd-hubbrain >/dev/null; "
                        "for i in 1 2 3 4 5 6 7 8 9 10; do sudo -n systemctl is-active ztd-hubbrain >/dev/null && break; sleep 3; done; "
                        "sudo -n systemctl is-active ztd-hubbrain >/dev/null; "
                        "sudo -n systemctl is-enabled mosquitto >/dev/null; "
                        "sudo -n systemctl is-active mosquitto >/dev/null; "
                        f"ss -lnt 2>/dev/null | grep -q ':{mqtt_port} ' || ss -lnt | grep -q ':{mqtt_port} '; "
                        "test -f /etc/mosquitto/conf.d/ztd-bootstrap.conf; "
                        "sudo -n test -f /etc/mosquitto/ztd-passwd; "
                        "echo HUBBRAIN_FILES_OK; "
                        "echo MOSQUITTO_OK"
                    )
                    rc, out, err = rexec(cmd, timeout=120, stage="verify_hubbrain")
                    hub_ok = rc == 0 and "HUBBRAIN_FILES_OK" in out
                    mqtt_ok = rc == 0 and "MOSQUITTO_OK" in out
                    ok = hub_ok and mqtt_ok
                    detail = {
                        "verified": bool(ok),
                        "verification_mode": "REAL_SSH_REMOTE_CHECK",
                        "installed_on_real_device": True,
                        "remote_checks": {
                            "hubbrain_files_ok": "HUBBRAIN_FILES_OK" in out,
                            "mosquitto_ok": "MOSQUITTO_OK" in out,
                            "exit_code": rc,
                        },
                        "note": "Remote HubBrain and Mosquitto file/service/listener checks executed over SSH. Authenticated pub/sub readiness checkpoint runs during provision_target. Runtime connectivity depends on credentials/network/Monitoring availability.",
                    }
                    state.setdefault("verification", {})["hubbrain"] = {"verified": bool(hub_ok), "mode": "REAL_SSH_REMOTE_CHECK", "detail": detail["note"]}
                    state.setdefault("verification", {})["mosquitto"] = {"verified": bool(mqtt_ok), "mode": "REAL_SSH_REMOTE_CHECK", "detail": "Mosquitto service/listener/config/passwd checks executed over SSH; authenticated pub/sub disposable-credential check runs in provision_target checkpoint."}
                    if not ok:
                        raise ValueError("Remote HubBrain/Mosquitto verification failed")
                    self.stage_complete(state, "verify_hubbrain", detail=detail)
                except Exception as exc:
                    self.stage_fail(state, "verify_hubbrain", str(exc))
                    return

            # 9 finalize
            if self.should_run(state, "finalize", from_stage):
                self.stage_start(state, "finalize")
                try:
                    result = {
                        "mode": mode,
                        "status": "completed",
                        "target": {"host": host, "port": port, "username": username},
                        "pinned_sources": state.get("pinned_sources"),
                        "verification": state.get("verification"),
                        "real_device_verified": False,
                        "ssh_installation_verified": True,
                        "monitoring_approval_verified": False,
                        "agent_connectivity_verified": False,
                        "note": "REAL_SSH bootstrap executed remotely with checkpointed script and remote verification checks.",
                    }
                    state["result"] = result
                    self.stage_complete(state, "finalize", detail=result)
                except Exception as exc:
                    self.stage_fail(state, "finalize", str(exc))
                    return
        finally:
            for filename in ("hub.env", "agent.env"):
                try:
                    sftp.remove(remote_etc + "/" + filename)
                except IOError:
                    pass
            try:
                sftp.close()
            except Exception:
                pass
            try:
                client.close()
            except Exception:
                pass

    def _build_remote_script(self, request: Dict[str, Any], remote_base: str, remote_hub: str, remote_agent: str, remote_etc: str, remote_state: str) -> str:
        # Unified remote bootstrap: installs HubBrain runtime (Monitoring hub files) + Agent V2 with checkpoints.
        # Secrets are read from uploaded env files in remote staging (0600) written by SFTP; script avoids echoing secret values.
        mqtt_port = str(request.get("mqtt_port") or 1883).strip()
        if not mqtt_port.isdigit() or not (1 <= int(mqtt_port) <= 65535):
            mqtt_port = "1883"
        mqtt_bind = str(request.get("mqtt_bind_address") or request.get("mosquitto_bind_address") or "127.0.0.1").strip()
        # Restrict bind address to safe local/LAN literal forms; default to localhost.
        if not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", mqtt_bind):
            mqtt_bind = "127.0.0.1"
        allow_mosquitto_reconfigure = str(
            request.get("allow_mosquitto_reconfigure")
            or os.environ.get("ZTD_ALLOW_MOSQUITTO_RECONFIGURE", "")
        ).strip().lower() in {"1", "true", "yes"}
        mqtt_tls_ready = str(request.get("mqtt_tls_ready") or "").strip().lower() in {"1", "true", "yes"}
        hub_service = r'''[Unit]
Description=ZTD HubBrain V5 Edge Gateway
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=root
WorkingDirectory=/opt/ztd/hubbrain
EnvironmentFile=/etc/ztd/hubbrain.env
ExecStart=/opt/ztd/hubbrain/venv/bin/python /opt/ztd/hubbrain/main.py
Restart=on-failure
RestartSec=10
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
'''
        agent_service = r'''[Unit]
Description=ZTD V2 Pi Agent - authenticated provisioning client
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=ztd
Group=ztd
EnvironmentFile=/etc/ztd/agent.env
ExecStart=/opt/ztd/agent/venv/bin/python /opt/ztd/agent_v2.py
Restart=on-failure
RestartSec=30
StandardOutput=journal
StandardError=journal
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ReadWritePaths=/var/lib/ztd /etc/ztd

[Install]
WantedBy=multi-user.target
'''
        mosquitto_conf = f"""# ZTD-managed Mosquitto configuration (REAL_SSH bootstrap)
# Default bind is localhost-only. Expose beyond localhost only with explicit
# network/topology confirmation for ESP32 access.
per_listener_settings false
listener {mqtt_port} {mqtt_bind}
allow_anonymous false
password_file /etc/mosquitto/ztd-passwd
log_dest syslog
log_type error
log_type warning
log_type notice
log_type information
# MQTT TLS is configurable for a future verified contract; not assumed required.
# listener 8883
# cafile /etc/mosquitto/certs/ca.crt
# certfile /etc/mosquitto/certs/server.crt
# keyfile /etc/mosquitto/certs/server.key
# require_certificate false
"""
        # Use python to safely embed multiline strings? easier: direct heredocs in bash
        script = f"""#!/bin/bash
set -euo pipefail
umask 077
BASE={shlex.quote(remote_base)}
HUB_SRC={shlex.quote(remote_hub)}
AGENT_SRC={shlex.quote(remote_agent)}
ETC_SRC={shlex.quote(remote_etc)}
STATE={shlex.quote(remote_state)}
ALLOW_MOSQUITTO_RECONFIGURE={'1' if allow_mosquitto_reconfigure else '0'}
MQTT_PORT={shlex.quote(mqtt_port)}
MQTT_BIND={shlex.quote(mqtt_bind)}
MQTT_TLS_READY={'1' if mqtt_tls_ready else '0'}
mkdir -p "$STATE"
log() {{ echo "[REMOTE $(date '+%Y-%m-%dT%H:%M:%S%z')] $*"; }}
mark_done() {{ touch "$STATE/$1.done"; log "CHECKPOINT_DONE $1"; }}
is_done() {{ [ -f "$STATE/$1.done" ]; }}
read_env_value() {{
  python3 - "$1" "$2" <<'PY'
import sys
path, key = sys.argv[1], sys.argv[2]
for line in open(path, encoding='utf-8', errors='ignore'):
    if line.startswith(key + '='):
        value = line.split('=', 1)[1].rstrip('\\n')
        if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
            value = value[1:-1].replace('\\\\\"', '"').replace('\\\\$', '$').replace('\\\\`', '`').replace('\\\\\\\\', '\\\\')
        print(value)
        break
PY
}}
mosquitto_apply_credentials() {{
  local mqtt_user mqtt_pass
  mqtt_user="$(read_env_value "$ETC_SRC/hub.env" MQTT_USER)"
  mqtt_pass="$(read_env_value "$ETC_SRC/hub.env" MQTT_PASS)"
  if [ -z "$mqtt_user" ] || [ -z "$mqtt_pass" ]; then
    log "ERROR: MQTT credentials missing from staged hub.env"
    return 1
  fi
  install -d -m 755 /etc/mosquitto
  # Preserve unrelated broker accounts: create file only when missing, otherwise update/add the ZTD user.
  if [ ! -f /etc/mosquitto/ztd-passwd ]; then
    mosquitto_passwd -b -c /etc/mosquitto/ztd-passwd "$mqtt_user" "$mqtt_pass" >/dev/null
  else
    mosquitto_passwd -b /etc/mosquitto/ztd-passwd "$mqtt_user" "$mqtt_pass" >/dev/null
  fi
  chown root:mosquitto /etc/mosquitto/ztd-passwd 2>/dev/null || chown root:root /etc/mosquitto/ztd-passwd
  chmod 640 /etc/mosquitto/ztd-passwd
}}

# stage_remote_prepare
if ! is_done remote_prepare; then
  log "STAGE remote_prepare: creating target directories"
  sudo mkdir -p /opt/ztd/hubbrain /opt/ztd/agent /etc/ztd /var/lib/ztd || mkdir -p /opt/ztd/hubbrain /opt/ztd/agent /etc/ztd /var/lib/ztd
  mark_done remote_prepare
else
  log "STAGE remote_prepare: skipped (checkpoint)"
fi

# stage_remote_install_mosquitto
if ! is_done remote_install_mosquitto; then
  log "STAGE remote_install_mosquitto: installing/configuring local Mosquitto broker"
  MOSQUITTO_INSTALLED=0
  if command -v dpkg >/dev/null 2>&1 && dpkg -s mosquitto >/dev/null 2>&1; then MOSQUITTO_INSTALLED=1; fi
  if [ "$MOSQUITTO_INSTALLED" = "1" ]; then
    log "Mosquitto package already installed"
  fi
  if [ -f /etc/mosquitto/conf.d/ztd-bootstrap.conf ]; then
    log "Existing ZTD-managed Mosquitto config detected"
  elif [ "$MOSQUITTO_INSTALLED" = "1" ] && [ "$ALLOW_MOSQUITTO_RECONFIGURE" != "1" ]; then
    # Avoid overwriting an operator-managed Mosquitto installation without explicit confirmation.
    # Allow first-time ZTD management only when no non-ZTD conf.d files/passwd are present.
    if [ "$(find /etc/mosquitto/conf.d -maxdepth 1 -type f ! -name 'ztd-bootstrap.conf' 2>/dev/null | wc -l)" -gt 0 ] || [ -f /etc/mosquitto/passwd ]; then
      log "ERROR: existing Mosquitto configuration detected; set allow_mosquitto_reconfigure=true to let ZTD manage broker config"
      exit 3
    fi
    if command -v systemctl >/dev/null 2>&1 && systemctl is-active --quiet mosquitto 2>/dev/null; then
      log "ERROR: active Mosquitto service detected without ZTD-managed config; set allow_mosquitto_reconfigure=true to proceed"
      exit 3
    fi
  fi
  if ! command -v mosquitto >/dev/null 2>&1; then
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -y
    apt-get install -y mosquitto mosquitto-clients
  fi
  if ! command -v mosquitto_passwd >/dev/null 2>&1 || ! command -v mosquitto_pub >/dev/null 2>&1 || ! command -v mosquitto_sub >/dev/null 2>&1; then
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -y
    apt-get install -y mosquitto-clients
  fi
  install -d -m 755 /etc/mosquitto/conf.d
  cat > /etc/mosquitto/conf.d/ztd-bootstrap.conf <<'MOSQ'
{mosquitto_conf}MOSQ
  # Avoid duplicate listener conflicts with non-ZTD config on the same port.
  if grep -RInE "^[[:space:]]*listener[[:space:]]+${{MQTT_PORT}}\\b" /etc/mosquitto/mosquitto.conf /etc/mosquitto/conf.d 2>/dev/null | grep -v '/etc/mosquitto/conf.d/ztd-bootstrap.conf:' | grep -q .; then
    log "ERROR: existing Mosquitto listener on port ${{MQTT_PORT}} conflicts with ZTD bootstrap config; resolve manually or set allow_mosquitto_reconfigure after review"
    exit 3
  fi
  mosquitto_apply_credentials
  install -d -m 755 /var/lib/mosquitto
  chown mosquitto:mosquitto /var/lib/mosquitto 2>/dev/null || true
  systemctl enable mosquitto
  systemctl restart mosquitto
  mark_done remote_install_mosquitto
else
  log "STAGE remote_install_mosquitto: skipped (checkpoint)"
fi

# stage_remote_verify_mosquitto
if ! is_done remote_verify_mosquitto; then
  log "STAGE remote_verify_mosquitto: verifying local broker readiness and authenticated pub/sub"
  for i in 1 2 3 4 5 6 7 8 9 10; do
    if ss -lnt 2>/dev/null | grep -q ":${{MQTT_PORT}} "; then break; fi
    sleep 2
  done
  ss -lnt 2>/dev/null | grep -q ":${{MQTT_PORT}} " || (log "ERROR: Mosquitto not listening on configured port"; exit 4)
  MQTT_USER="$(read_env_value "$ETC_SRC/hub.env" MQTT_USER)"
  MQTT_PASS="$(read_env_value "$ETC_SRC/hub.env" MQTT_PASS)"
  if [ -z "$MQTT_USER" ] || [ -z "$MQTT_PASS" ]; then
    log "ERROR: MQTT credentials missing for readiness check"
    exit 4
  fi
  # Authenticated pub/sub check with disposable test credentials.
  # Preserve unrelated broker accounts: upsert ZTD user, add disposable user, then remove disposable user.
  DISPOSABLE_USER="ztd-bs-$(date +%s)-$RANDOM"
  DISPOSABLE_PASS="$(python3 -c 'import secrets; print(secrets.token_hex(16))')"
  if [ ! -f /etc/mosquitto/ztd-passwd ]; then
    mosquitto_passwd -b -c /etc/mosquitto/ztd-passwd "$MQTT_USER" "$MQTT_PASS" >/dev/null
  else
    mosquitto_passwd -b /etc/mosquitto/ztd-passwd "$MQTT_USER" "$MQTT_PASS" >/dev/null
  fi
  mosquitto_passwd -b /etc/mosquitto/ztd-passwd "$DISPOSABLE_USER" "$DISPOSABLE_PASS" >/dev/null
  chown root:mosquitto /etc/mosquitto/ztd-passwd 2>/dev/null || chown root:root /etc/mosquitto/ztd-passwd
  chmod 640 /etc/mosquitto/ztd-passwd
  systemctl reload mosquitto || systemctl restart mosquitto
  sleep 2
  CHECK_TOPIC="ztd/bootstrap/readiness/$DISPOSABLE_USER"
  MQTT_TEST_HOST="$MQTT_BIND"
  if [ "$MQTT_TEST_HOST" = "0.0.0.0" ] || [ "$MQTT_TEST_HOST" = "::" ]; then MQTT_TEST_HOST="127.0.0.1"; fi
  ( timeout 10 mosquitto_sub -h "$MQTT_TEST_HOST" -p "$MQTT_PORT" -u "$DISPOSABLE_USER" -P "$DISPOSABLE_PASS" -C 1 -t "$CHECK_TOPIC" >/tmp/ztd-mqtt-check.out 2>/tmp/ztd-mqtt-check.err ) &
  SUB_PID=$!
  sleep 1
  timeout 10 mosquitto_pub -h "$MQTT_TEST_HOST" -p "$MQTT_PORT" -u "$DISPOSABLE_USER" -P "$DISPOSABLE_PASS" -t "$CHECK_TOPIC" -m readiness-ok >/tmp/ztd-mqtt-pub.err 2>&1
  wait "$SUB_PID" || (log "ERROR: authenticated MQTT pub/sub readiness check failed"; mosquitto_passwd -D /etc/mosquitto/ztd-passwd "$DISPOSABLE_USER" >/dev/null || true; systemctl reload mosquitto || systemctl restart mosquitto; exit 4)
  grep -q readiness-ok /tmp/ztd-mqtt-check.out || (log "ERROR: MQTT readiness payload mismatch"; mosquitto_passwd -D /etc/mosquitto/ztd-passwd "$DISPOSABLE_USER" >/dev/null || true; systemctl reload mosquitto || systemctl restart mosquitto; exit 4)
  mosquitto_passwd -D /etc/mosquitto/ztd-passwd "$DISPOSABLE_USER" >/dev/null || true
  systemctl reload mosquitto || systemctl restart mosquitto
  rm -f /tmp/ztd-mqtt-check.out /tmp/ztd-mqtt-check.err /tmp/ztd-mqtt-pub.err
  mark_done remote_verify_mosquitto
else
  log "STAGE remote_verify_mosquitto: skipped (checkpoint)"
fi

# stage_remote_install_hubbrain
if ! is_done remote_install_hubbrain; then
  log "STAGE remote_install_hubbrain: installing HubBrain runtime from pinned staged source"
  rm -rf /opt/ztd/hubbrain/*
  cp -a "$HUB_SRC"/. /opt/ztd/hubbrain/
  if [ ! -f /opt/ztd/hubbrain/main.py ]; then echo "HubBrain main.py missing" >&2; exit 2; fi
  if command -v python3 >/dev/null 2>&1; then
    python3 -m venv /opt/ztd/hubbrain/venv
    /opt/ztd/hubbrain/venv/bin/pip install -r "$AGENT_SRC/hubbrain-requirements-ztd.txt"
    /opt/ztd/hubbrain/venv/bin/pip check
  fi
  install -m 600 -D "$ETC_SRC/hub.env" /etc/ztd/hubbrain.env
  install -m 644 -D "$ETC_SRC/monitoring-ca.pem" /etc/ztd/monitoring-ca.pem
  cat > /tmp/ztd-hubbrain.service <<'UNIT'
{hub_service}UNIT
  if command -v sudo >/dev/null 2>&1; then sudo cp /tmp/ztd-hubbrain.service /etc/systemd/system/ztd-hubbrain.service; else cp /tmp/ztd-hubbrain.service /etc/systemd/system/ztd-hubbrain.service || true; fi
  systemctl daemon-reload
  systemctl enable ztd-hubbrain
  systemctl restart ztd-hubbrain
  mark_done remote_install_hubbrain
else
  log "STAGE remote_install_hubbrain: skipped (checkpoint)"
fi

# stage_remote_install_agent_v2
if ! is_done remote_install_agent_v2; then
  log "STAGE remote_install_agent_v2: installing Agent V2 runtime"
  if ! getent group ztd >/dev/null 2>&1; then groupadd -r ztd 2>/dev/null || true; fi
  if ! getent passwd ztd >/dev/null 2>&1; then useradd -r -g ztd -d /var/lib/ztd -s /usr/sbin/nologin -c 'ZTD Agent Daemon' ztd 2>/dev/null || true; fi
  install -m 644 -D "$AGENT_SRC/agent_v2.py" /opt/ztd/agent_v2.py
  install -m 644 -D "$AGENT_SRC/module_runtime.py" /opt/ztd/module_runtime.py
  install -m 644 -D "$AGENT_SRC/module_transport.py" /opt/ztd/module_transport.py
  python3 -m venv /opt/ztd/agent/venv
  /opt/ztd/agent/venv/bin/pip install -r "$AGENT_SRC/requirements.txt"
  /opt/ztd/agent/venv/bin/pip check
  install -m 644 -D "$AGENT_SRC/modules/edge-host-observer/main.py" /opt/ztd/modules/edge-host-observer/main.py
  if [ -f "$AGENT_SRC/hubbrain_adapter.py" ]; then install -m 644 -D "$AGENT_SRC/hubbrain_adapter.py" /opt/ztd/hubbrain_adapter.py; fi
  chmod 755 /opt/ztd /opt/ztd/modules
  chmod -R a+rX /opt/ztd/agent /opt/ztd/modules
  install -m 600 -D "$ETC_SRC/agent.env" /etc/ztd/agent.env
  chown -R ztd:ztd /var/lib/ztd
  chown root:ztd /etc/ztd
  chown ztd:ztd /etc/ztd/agent.env
  chmod 750 /etc/ztd /var/lib/ztd 2>/dev/null || true
  cat > /tmp/ztd-agent-v2.service <<'UNIT'
{agent_service}UNIT
  if command -v sudo >/dev/null 2>&1; then sudo cp /tmp/ztd-agent-v2.service /etc/systemd/system/ztd-agent-v2.service; else cp /tmp/ztd-agent-v2.service /etc/systemd/system/ztd-agent-v2.service || true; fi
  systemctl daemon-reload
  systemctl enable ztd-agent-v2
  systemctl restart ztd-agent-v2
  mark_done remote_install_agent_v2
else
  log "STAGE remote_install_agent_v2: skipped (checkpoint)"
fi

# Refresh credentials/config even when installation checkpoints already exist.
# Runtime contains no secrets; keep it root-owned but service-readable.
chmod 755 /opt/ztd
chmod -R a+rX /opt/ztd/agent /opt/ztd/modules
install -m 600 "$ETC_SRC/hub.env" /etc/ztd/hubbrain.env
install -m 600 -o ztd -g ztd "$ETC_SRC/agent.env" /etc/ztd/agent.env
if [ -f /etc/mosquitto/conf.d/ztd-bootstrap.conf ] && command -v mosquitto_passwd >/dev/null 2>&1; then
  install -d -m 755 /etc/mosquitto/conf.d
  cat > /etc/mosquitto/conf.d/ztd-bootstrap.conf <<'MOSQ'
{mosquitto_conf}MOSQ
  mosquitto_apply_credentials
  systemctl reload mosquitto || systemctl restart mosquitto || true
fi
systemctl restart ztd-hubbrain ztd-agent-v2

log "REMOTE_BOOTSTRAP_DONE"
"""
        return script


# module-level singleton for simple in-process API usage
_job_manager: BootstrapJobManager | None = None

def get_job_manager() -> BootstrapJobManager:
    global _job_manager
    if _job_manager is None:
        _job_manager = BootstrapJobManager()
    return _job_manager
