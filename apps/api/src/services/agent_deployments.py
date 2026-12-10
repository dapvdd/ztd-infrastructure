"""Single-process, durable file-backed desired deployments and agent receipts."""

from __future__ import annotations

import json
import re
import threading
import uuid
from pathlib import Path
from typing import Any

from src.services.module_deployments import validate_acknowledgment, validate_config

LOCK = threading.RLock()


class AgentDeploymentStore:
    """Small MVP queue, scoped by authenticated device; no synthetic completion."""

    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir(parents=True, exist_ok=True)

    def _path(self, deployment_id: str) -> Path:
        if not re.fullmatch(r"module-[a-f0-9]{32}", deployment_id):
            raise KeyError(deployment_id)
        return self.root / (deployment_id + ".json")

    def _write(self, job: dict[str, Any]) -> None:
        path = self._path(job["deployment_id"])
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(job, indent=2), encoding="utf-8")
        temporary.replace(path)

    def get(self, deployment_id: str) -> dict[str, Any]:
        with LOCK:
            try:
                job: dict[str, Any] = json.loads(
                    self._path(deployment_id).read_text(encoding="utf-8")
                )
                return job
            except FileNotFoundError as exc:
                raise KeyError(deployment_id) from exc

    def create(
        self, device_id: str, module: str, config: dict[str, Any]
    ) -> dict[str, Any]:
        normalized = validate_config(module, config)
        if not isinstance(device_id, str) or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", device_id
        ):
            raise ValueError("Invalid device ID")
        with LOCK:
            job = {
                "deployment_id": "module-" + uuid.uuid4().hex,
                "device_id": device_id,
                "module": module,
                "config": normalized,
                "status": "queued",
                "mode": "AGENT_V2",
                "real_device_verified": False,
            }
            self._write(job)
            return job

    def desired(self, device_id: str) -> dict[str, Any] | None:
        with LOCK:
            for path in sorted(
                self.root.glob("module-*.json"), key=lambda p: p.stat().st_mtime_ns
            ):
                job = json.loads(path.read_text(encoding="utf-8"))
                if job["device_id"] == device_id and job["status"] in {
                    "queued",
                    "running",
                }:
                    job["status"] = "running"
                    self._write(job)
                    return {k: job[k] for k in ("deployment_id", "module", "config")}
        return None

    def report(
        self, device_id: str, deployment_id: str, result: dict[str, Any]
    ) -> dict[str, Any]:
        with LOCK:
            job = self.get(deployment_id)
            if job["device_id"] != device_id:
                raise KeyError(deployment_id)
            if (
                result.get("deployment_id") != deployment_id
                or result.get("module") != job["module"]
            ):
                raise ValueError("Result identity mismatch")
            if job["status"] in {"completed", "failed"}:
                # real_device_verified is server-derived, so it must not
                # participate in the client-result equality check: a retry
                # of an identical result from an older agent (flag False)
                # is the same execution as the stored normalized one.
                stored = {
                    k: v
                    for k, v in (job.get("result") or {}).items()
                    if k != "real_device_verified"
                }
                incoming = {
                    k: v for k, v in result.items() if k != "real_device_verified"
                }
                if stored == incoming:
                    return job
                raise ValueError("Conflicting terminal result")
            # The flag is derived here from evidence the backend itself
            # re-validates on an authenticated report; a client-supplied
            # value is never trusted. True only for a completed report
            # with exit 0, a matching acknowledgment, and an observation
            # applying the requested config (incl. a real hostname).
            # Every other outcome stays False.
            verified = False
            if result.get("status") == "completed":
                # Reuse the same ACK validator as the actual executor.
                ack_file = self.root / (deployment_id + ".ack.tmp")
                try:
                    ack_file.write_text(
                        json.dumps(result.get("acknowledgment")), encoding="utf-8"
                    )
                    validate_acknowledgment(ack_file, deployment_id)
                finally:
                    ack_file.unlink(missing_ok=True)
                observation = result.get("observation")
                if (
                    result.get("exit_code") != 0
                    or not isinstance(observation, dict)
                    or observation.get("sample_label") != job["config"]["sample_label"]
                    or not observation.get("hostname")
                ):
                    raise ValueError("Missing successful execution/config evidence")
                verified = True
            elif (
                result.get("status") != "failed"
                or not isinstance(result.get("error"), str)
                or not result["error"]
            ):
                raise ValueError("Invalid execution result")
            job.update(
                status=result["status"],
                result={**result, "real_device_verified": verified},
                real_device_verified=verified,
            )
            self._write(job)
            return job
