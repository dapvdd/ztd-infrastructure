"""Shared allowlisted executor for local jobs and Agent V2."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

MODULE_NAME = "edge-host-observer"


def validate_config(module: str, config: dict[str, Any]) -> dict[str, str]:
    """Only packaged code and non-secret bounded config may be executed."""
    if module != MODULE_NAME:
        raise ValueError("Unknown executable module")
    label = config.get("sample_label", "local-edge")
    if (
        set(config) - {"sample_label"}
        or not isinstance(label, str)
        or not re.fullmatch(r"[A-Za-z0-9 ._-]{1,80}", label)
    ):
        raise ValueError("Only sample_label (1-80 plain characters) is supported")
    return {"sample_label": label}


def validate_acknowledgment(path: Path, deployment_id: str) -> dict[str, Any]:
    """Reject missing, stale or unsuccessful module acknowledgments."""
    try:
        ack = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError("Module execution acknowledgment missing or invalid") from exc
    if not isinstance(ack, dict) or any(
        ack.get(k) != v
        for k, v in {
            "deployment_id": deployment_id,
            "module": MODULE_NAME,
            "status": "executed",
        }.items()
    ):
        raise ValueError("Module execution acknowledgment does not match deployment")
    return ack


def deploy_local_module(
    workspace: Path,
    module: str,
    config: dict[str, Any],
    *,
    deployment_id: str | None = None,
) -> dict[str, Any]:
    """Stage packaged code/config and require process success plus matching ACK."""
    normalized = validate_config(module, config)
    deployment_id = deployment_id or "module-" + uuid.uuid4().hex
    if not re.fullmatch(r"module-[a-f0-9]{32}", deployment_id):
        raise ValueError("Invalid deployment ID")
    target = workspace / "module-deployments" / deployment_id
    target.mkdir(parents=True, exist_ok=True)
    result: dict[str, Any] = {
        "deployment_id": deployment_id,
        "module": module,
        "mode": "LOCAL_DEMO",
        "real_device_verified": False,
        "artifact_dir": str(target),
        "status": "failed",
    }
    try:
        shutil.copy2(
            Path(__file__).parent / "modules" / MODULE_NAME / "main.py",
            target / "main.py",
        )
        (target / "config.json").write_text(json.dumps(normalized), encoding="utf-8")
        proc = subprocess.run(
            [sys.executable, "main.py", "--deployment-id", deployment_id],
            cwd=target,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        result.update(exit_code=proc.returncode, logs=proc.stdout[-4000:])
        if proc.returncode != 0:
            raise ValueError("Executable module process failed")
        result["acknowledgment"] = validate_acknowledgment(
            target / "ack.json", deployment_id
        )
        observation = json.loads(
            (target / "observation.json").read_text(encoding="utf-8")
        )
        if (
            not isinstance(observation, dict)
            or observation.get("sample_label") != normalized["sample_label"]
            or not observation.get("hostname")
        ):
            raise ValueError("Module did not apply the requested configuration")
        result.update(observation=observation, status="completed")
        # Real execution proven on this host: process exit 0, a matching
        # acknowledgment, and an observation applying the requested config.
        # This attestation is only ever set here; every failure path keeps
        # the initialized False. The backend re-validates the same evidence
        # and derives the stored flag itself, so a client cannot fake it.
        result["real_device_verified"] = True
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        result["error"] = (
            "Module execution timed out"
            if isinstance(exc, subprocess.TimeoutExpired)
            else str(exc)
        )
    temporary = target / "deployment.tmp"
    temporary.write_text(json.dumps(result, indent=2), encoding="utf-8")
    temporary.replace(target / "deployment.json")
    return result
