"""Dashboard bootstrap job execution APIs (Slice 1 MVP).

Provides real job orchestration for:
- REAL_SSH: canonical full-provisioning path. Remote Raspberry Pi bootstrap over
  SSH; installs/configures Mosquitto + HubBrain + Agent V2 with checkpointed
  stages and remote verification. Physical hardware acceptance remains unverified
  until Stage G evidence exists.
- LOCAL_DEMO: disposable local execution with real staging/validation and
  explicitly simulated (non-device) service verification.

Separate from downloadable on-target installer (/api/*/bootstrap/raspberry),
which is Agent-only and runs on the Raspberry Pi itself.

Endpoints are session-authenticated and ADMIN-only, matching the dashboard
bootstrap control boundary.
"""

from __future__ import annotations

import json
from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from src.database import get_db
from src.routes.dashboard_bff import _check_csrf, _current_user, _require_admin
from src.services.bootstrap_jobs import _validate_real_ssh_endpoint, get_job_manager
from pathlib import Path
from src.services.module_deployments import deploy_local_module
from src.services.bootstrap_binding import establish_binding, inspect_binding, prepare_real_ssh, validate_agent_credential
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

router = APIRouter(prefix="/api/dashboard/bootstrap/jobs", tags=["Bootstrap Jobs"])


def _auth_admin(request: Request, db=Depends(get_db)) -> str:
    username = _current_user(request, db)
    _require_admin(request, db)
    return username


class BindingInput(BaseModel):
    monitoring_url: str
    monitoring_hub_id: str
    binding_generation: int = Field(ge=0, strict=True)


@router.get('/bindings/{device_id}')
def get_binding(device_id: str, db: Session = Depends(get_db),
                _admin: str = Depends(_auth_admin)) -> dict:
    return {"binding": inspect_binding(db, device_id)}


@router.put('/bindings/{device_id}')
def put_binding(device_id: str, payload: BindingInput, request: Request,
                db: Session = Depends(get_db), _admin: str = Depends(_auth_admin)) -> dict:
    _check_csrf(request)
    return {"binding": establish_binding(db, device_id, payload.monitoring_url,
                                         payload.monitoring_hub_id, payload.binding_generation)}


@router.post('/preflight')
def preflight(payload: Dict[str, Any], request: Request, db: Session = Depends(get_db),
              _admin: str = Depends(_auth_admin)) -> dict:
    _check_csrf(request)
    runtime = prepare_real_ssh(db, payload)
    runtime.clear()
    return {"ready": True, "binding": inspect_binding(db, str(payload.get("ztd_device_id") or "")),
            "scope": "binding_and_server_credentials", "monitoring_approval_verified": False,
            "agent_connectivity_verified": False, "physical_verified": False}


@router.post('/{job_id}/modules', response_model=dict)
def deploy_module(job_id: str, payload: Dict[str, Any], request: Request,
                  _admin: str = Depends(_auth_admin)) -> Dict[str, Any]:
    """Execute a packaged module on a completed disposable local target."""
    _check_csrf(request)
    manager = get_job_manager()
    try:
        job = manager.get_job(job_id)
    except KeyError:
        raise HTTPException(404, 'Bootstrap job not found')
    if job.get('mode') != 'LOCAL_DEMO' or job.get('status') != 'completed':
        raise HTTPException(409, 'Requires a completed LOCAL_DEMO bootstrap target')
    config = payload.get('config', {})
    if not isinstance(config, dict):
        raise HTTPException(422, 'config must be an object')
    try:
        result = deploy_local_module(Path(job['workspace']), str(payload.get('module', '')), config)
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    manager.store.append_event(job_id, {
        'type': 'module_deployment_' + result['status'],
        'message': f"Module {result['module']}: {result['status']}",
        'deployment_id': result['deployment_id'],
    })
    return {'deployment': result}


@router.post("", response_model=dict)
def start_bootstrap_job(
    payload: Dict[str, Any],
    request: Request,
    _admin: str = Depends(_auth_admin),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    _check_csrf(request)
    mode = str(payload.get("mode") or "LOCAL_DEMO").upper()
    if mode not in {"LOCAL_DEMO", "REAL_SSH"}:
        raise HTTPException(422, "mode must be LOCAL_DEMO or REAL_SSH")

    # minimal validation / normalization; secrets remain runtime-only and are
    # redacted before persistence/logging by the job manager.
    req = dict(payload)
    req["mode"] = mode
    if mode == "REAL_SSH":
        req = prepare_real_ssh(db, req)
        validate_agent_credential(db, req)
        if not (req.get("host") or req.get("target_ip") or req.get("hostname")):
            raise HTTPException(422, "REAL_SSH requires host/target_ip")
        if not (req.get("username") or req.get("ssh_user")):
            raise HTTPException(422, "REAL_SSH requires username/ssh_user")
        if not (req.get("ssh_password") or req.get("ssh_private_key")):
            raise HTTPException(422, "REAL_SSH requires runtime-provided ssh_password or ssh_private_key")
        try:
            req["provisioning_url"] = _validate_real_ssh_endpoint("provisioning_url", req.get("provisioning_url"))
            req["monitoring_url"] = _validate_real_ssh_endpoint("monitoring_url", req.get("monitoring_url"))
        except ValueError as exc:
            raise HTTPException(422, str(exc))

    manager = get_job_manager()
    job = manager.create_job(req)
    return {"job": job}


@router.get("", response_model=dict)
def list_bootstrap_jobs(
    request: Request,
    _admin: str = Depends(_auth_admin),
) -> Dict[str, Any]:
    manager = get_job_manager()
    jobs = manager.list_jobs()
    # lightweight summaries
    summaries = []
    for j in jobs[:50]:
        summaries.append({
            "job_id": j.get("job_id"),
            "mode": j.get("mode"),
            "status": j.get("status"),
            "current_stage": j.get("current_stage"),
            "created_at": j.get("created_at"),
            "started_at": j.get("started_at"),
            "finished_at": j.get("finished_at"),
            "error": j.get("error"),
            "retry_count": j.get("retry_count", 0),
            "real_device_verified": (j.get("result") or {}).get("real_device_verified"),
        })
    return {"jobs": summaries}


@router.get("/{job_id}", response_model=dict)
def get_bootstrap_job(
    job_id: str,
    request: Request,
    _admin: str = Depends(_auth_admin),
    events_after: int = Query(0, ge=0),
    events_limit: int = Query(200, ge=1, le=2000),
) -> Dict[str, Any]:
    manager = get_job_manager()
    try:
        job = manager.get_job(job_id)
    except KeyError:
        raise HTTPException(404, "Bootstrap job not found")
    events = manager.get_events(job_id, after=events_after)
    sliced = events[:events_limit]
    next_after = events_after + len(sliced)
    return {
        "job": job,
        "events": sliced,
        "events_after": events_after,
        "next_events_after": next_after,
        "has_more_events": len(events) > len(sliced),
    }


@router.get("/{job_id}/events", response_model=dict)
def get_bootstrap_job_events(
    job_id: str,
    request: Request,
    _admin: str = Depends(_auth_admin),
    after: int = Query(0, ge=0),
    limit: int = Query(200, ge=1, le=2000),
) -> Dict[str, Any]:
    manager = get_job_manager()
    try:
        _ = manager.get_job(job_id)
    except KeyError:
        raise HTTPException(404, "Bootstrap job not found")
    events = manager.get_events(job_id, after=after)
    sliced = events[:limit]
    next_after = after + len(sliced)
    return {
        "job_id": job_id,
        "events": sliced,
        "after": after,
        "next_after": next_after,
        "has_more": len(events) > len(sliced),
    }


@router.post("/{job_id}/retry", response_model=dict)
async def retry_bootstrap_job(
    job_id: str,
    request: Request,
    _admin: str = Depends(_auth_admin),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    _check_csrf(request)
    manager = get_job_manager()
    try:
        previous = manager.get_job(job_id)
        runtime = None
        if previous.get("mode") == "REAL_SSH":
            fresh = await request.json()
            if not isinstance(fresh, dict):
                raise HTTPException(422, "Fresh runtime credential object required")
            original = previous["request"]
            # No retry may change its selected device or administrative association.
            merged = {k: v for k, v in original.items() if k not in {
                "hub_key", "monitoring_hub_key", "ssh_password", "ssh_private_key",
                "ssh_passphrase", "ztd_device_password", "device_password", "mqtt_pass", "mqtt_password",
            }}
            allowed = {"ssh_password", "ssh_private_key", "ssh_passphrase", "ztd_device_password"}
            if set(fresh) - allowed:
                raise HTTPException(422, "Retry accepts fresh runtime credentials only")
            merged.update(fresh)
            if not any(fresh.get(k) for k in ("ssh_password", "ssh_private_key")) or not fresh.get("ztd_device_password"):
                raise HTTPException(422, "Fresh SSH and Agent credentials required")
            runtime = prepare_real_ssh(db, merged)
            validate_agent_credential(db, runtime)
        job = manager.retry_job(job_id, runtime_request=runtime)
    except KeyError:
        raise HTTPException(404, "Bootstrap job not found")
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    return {"job": job}
