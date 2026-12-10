"""HTTPS pull provisioning; enrollment never implies monitoring approval.

Credentials are generated and persisted by the client before registration. The
server stores only hashes, permitting response-loss recovery without reissuing
secrets. Production TLS is terminated by the trusted reverse proxy.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import io
import os
import secrets
import subprocess
import tarfile
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBasicCredentials
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import JSON, DateTime, ForeignKey, Integer, LargeBinary, String, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, Session, mapped_column

from src.auth.dependencies import get_current_admin, get_current_user
from src.database import get_db
from src.models import Device
from src.provisioning.auth import basic, credential_hash, device_identity, token_guard
from src.provisioning.models import ProvisioningBase, RegisteredDevice
from src.routes.bootstrap import BootstrapRequest, agent_payload
from src.routes.dashboard_bff import _check_csrf

router = APIRouter(prefix="/api/v1/pull", tags=["HTTPS pull provisioning"])
admin_router = APIRouter(prefix="/api/dashboard/pull", tags=["Dashboard pull"])

State = Literal[
    "AUTHORIZED",
    "REGISTERED",
    "CORE_PROVISIONING",
    "CORE_PROVISIONED",
    "MONITORING_PENDING",
    "FAILED",
    "RETRY_PENDING",
]


class PullProfile(ProvisioningBase):
    """Immutable desired core deployment and one device-bound authorization."""

    __tablename__ = "pull_profiles"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    device_id: Mapped[str] = mapped_column(String(32), unique=True)
    device_name: Mapped[str] = mapped_column(String(100))
    provisioning_url: Mapped[str] = mapped_column(String(512))
    monitoring_hub_id: Mapped[str] = mapped_column(String(64))
    monitoring_url: Mapped[str] = mapped_column(String(512))
    state: Mapped[str] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    token_hash: Mapped[str | None] = mapped_column(String(64))
    token_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    redeemed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    agent_heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    capabilities: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    stage: Mapped[str | None] = mapped_column(String(100))
    message: Mapped[str | None] = mapped_column(String(2000))
    artifact_digest: Mapped[str] = mapped_column(String(64))
    artifact: Mapped[bytes] = mapped_column(LargeBinary)
    hubbrain_artifact: Mapped[bytes | None] = mapped_column(LargeBinary)
    hubbrain_digest: Mapped[str | None] = mapped_column(String(64))


class PullEvent(ProvisioningBase):
    """Durable idempotency ledger; event IDs scoped to a deployment."""

    __tablename__ = "pull_events"
    profile_id: Mapped[str] = mapped_column(
        ForeignKey("pull_profiles.id"), primary_key=True
    )
    event_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class DiscoveryDevice(ProvisioningBase):
    """Device-bound bootstrap authority, distinct from profile enrollment."""

    __tablename__ = "pull_discovery_devices"
    device_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    token_hash: Mapped[str] = mapped_column(String(64))
    token_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    credential_hash: Mapped[str | None] = mapped_column(String(64), unique=True)
    hostname: Mapped[str | None] = mapped_column(String(100))
    capabilities: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    discovered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    assigned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    profile_id: Mapped[str | None] = mapped_column(ForeignKey("pull_profiles.id"), unique=True)


class PullConfiguration(ProvisioningBase):
    """Sensitive desired config: only admin writes and the owning device reads."""

    __tablename__ = "pull_configurations"
    profile_id: Mapped[str] = mapped_column(ForeignKey("pull_profiles.id"), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer)
    network: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    monitoring: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class StrictInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ProfileInput(StrictInput):
    device_id: str = Field(pattern=r"^raspi-[a-z0-9-]{3,20}$")
    device_name: str = Field(default="", max_length=100)
    provisioning_url: str = Field(max_length=512)
    monitoring_hub_id: str = Field(
        default="", max_length=64, pattern=r"^(?:[A-Za-z0-9][A-Za-z0-9._-]*)?$"
    )
    monitoring_url: str = Field(default="", max_length=512)

    @field_validator("provisioning_url")
    @classmethod
    def https_origin(cls, value: str) -> str:
        """Require trusted HTTPS origins, never arbitrary artifact URLs."""
        return BootstrapRequest.validate_server_url(value)

    @field_validator("monitoring_url")
    @classmethod
    def optional_https_origin(cls, value: str) -> str:
        return BootstrapRequest.validate_server_url(value) if value else ""


class AuthorizationInput(StrictInput):
    expires_in_seconds: int = Field(default=900, ge=60, le=86400)


class RegistrationInput(StrictInput):
    profile_id: str = Field(min_length=1, max_length=36)
    device_id: str = Field(pattern=r"^raspi-[a-z0-9-]{3,20}$")
    enrollment_token: str = Field(min_length=32, max_length=256)
    device_credential: str = Field(min_length=32, max_length=256)
    hostname: str = Field(
        min_length=1, max_length=100, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$"
    )
    capabilities: dict[str, Any] = Field(default_factory=dict)


class DiscoveryAuthorizationInput(AuthorizationInput):
    device_id: str = Field(pattern=r"^raspi-[a-z0-9-]{3,20}$")


class DiscoveryRegistrationInput(StrictInput):
    device_id: str = Field(pattern=r"^raspi-[a-z0-9-]{3,20}$")
    discovery_token: str = Field(min_length=32, max_length=256)
    device_credential: str = Field(min_length=32, max_length=256)
    hostname: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    capabilities: dict[str, Any] = Field(default_factory=dict)


class NetworkConfiguration(StrictInput):
    revision: str = Field(min_length=1, max_length=128, pattern=r"^[^\x00-\x1f\x7f]+$")
    interface: str = Field(pattern=r"^[a-zA-Z0-9_.:-]{1,15}$")
    ssid: str = Field(min_length=1, max_length=32, pattern=r"^[^\x00-\x1f\x7f]+$")
    auth: dict[str, str]

    @field_validator("ssid")
    @classmethod
    def ssid_bytes(cls, value: str) -> str:
        if len(value.encode()) > 32:
            raise ValueError("SSID exceeds 32 UTF-8 bytes")
        return value

    @field_validator("auth")
    @classmethod
    def explicit_auth(cls, value: dict[str, str]) -> dict[str, str]:
        import re
        from pathlib import PurePosixPath

        required = {"type"}
        kind = value.get("type")
        if kind == "wpa-psk":
            required.add("psk")
            psk = value.get("psk", "")
            if not (8 <= len(psk) <= 63 or re.fullmatch(r"[0-9a-fA-F]{64}", psk)):
                raise ValueError("Invalid PSK")
        elif kind == "wpa-eap":
            required |= {"eap", "identity", "ca_cert", "domain_suffix_match"}
            if value.get("eap") in {"peap", "ttls"}:
                required |= {"password", "phase2_auth"}
                if value.get("phase2_auth") not in {"mschapv2", "pap", "chap", "mschap"}:
                    raise ValueError("Explicit phase2 authentication required")
            elif value.get("eap") == "tls":
                required |= {"client_cert", "private_key", "private_key_password"}
            else:
                raise ValueError("Explicit EAP method required")
            if not re.fullmatch(r"[A-Za-z0-9.-]+", value.get("domain_suffix_match", "")):
                raise ValueError("Explicit EAP server name required")
            for key in ("ca_cert", "client_cert", "private_key"):
                if key in required and (not value.get(key, "").startswith("/etc/ztd/")
                                        or ".." in PurePosixPath(value.get(key, "")).parts):
                    raise ValueError("Trust material must be provisioned under /etc/ztd")
        elif kind != "open":
            raise ValueError("Explicit network authentication required")
        if set(value) != required or any(not v or any(ord(c) < 32 or ord(c) == 127 for c in v) for v in value.values()):
            raise ValueError("Missing, extra or unsafe authentication fields")
        return value


class MonitoringConfiguration(StrictInput):
    hub_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    hub_name: str = Field(min_length=1, max_length=100, pattern=r"^[^\x00-\x1f\x7f]+$")
    hub_key: str = Field(min_length=32, max_length=256, pattern=r"^[^\x00-\x20\x7f]+$")
    monitoring_url: str = Field(max_length=512)
    tls_ca_pem: str = Field(default="", max_length=65536)

    @field_validator("monitoring_url")
    @classmethod
    def https_url(cls, value: str) -> str:
        return BootstrapRequest.validate_server_url(value)


class ConfigurationInput(StrictInput):
    network: NetworkConfiguration | None = None
    monitoring: MonitoringConfiguration | None = None


class ProgressInput(StrictInput):
    event_id: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9._:-]+$")
    state: Literal[
        "CORE_PROVISIONING",
        "CORE_PROVISIONED",
        "MONITORING_PENDING",
        "FAILED",
        "RETRY_PENDING",
    ]
    stage: str = Field(min_length=1, max_length=100)
    message: str | None = Field(default=None, max_length=2000)


class HeartbeatInput(StrictInput):
    capabilities: dict[str, Any] | None = None
    reporter: Literal["bootstrap", "agent_v2"] = "bootstrap"


def timestamp() -> datetime:
    """UTC server evidence timestamp, independent of device clock."""
    return datetime.now(UTC)


def aware(value: datetime) -> datetime:
    """SQLite tests lack timezone metadata; production uses timestamptz."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def admin_boundary(request: Request, _: Any = Depends(get_current_admin)) -> None:
    """Session RBAC plus same-origin mutation protection."""
    _check_csrf(request)


def optional_session(request: Request, db: Session = Depends(get_db)) -> Any:
    """Resolve cookie when present; service credentials need no fake session."""
    if not request.cookies.get("ztd_session"):
        return None
    return get_current_admin(get_current_user(request, db))


def service_or_session(request: Request, user: Any = Depends(optional_session)) -> None:
    """Only direct API supports existing server-side service admin bearer."""
    header = request.headers.get("authorization", "")
    if header.lower().startswith("bearer "):
        token_guard(
            HTTPAuthorizationCredentials(scheme="Bearer", credentials=header[7:]),
            "ZTD_PROVISIONING_ADMIN_TOKEN",
        )
        return
    if user is None:
        raise HTTPException(401, "Admin session or service credential required")
    _check_csrf(request)


def private(response: Response) -> None:
    """Never cache credentials or provisioning evidence in shared caches."""
    response.headers["Cache-Control"] = "no-store"


def view(profile: PullProfile) -> dict[str, Any]:
    """Expose evidence, never credential hashes or artifact contents."""
    result = {
        name: getattr(profile, name)
        for name in (
            "id",
            "device_id",
            "device_name",
            "provisioning_url",
            "monitoring_hub_id",
            "monitoring_url",
            "state",
            "created_at",
            "updated_at",
            "redeemed_at",
            "heartbeat_at",
            "capabilities",
            "stage",
            "message",
            "agent_heartbeat_at",
        )
    }
    # SQLite reloads timezone=True columns as naive values. These timestamps
    # are written in UTC; retain that meaning at the JSON serialization boundary.
    for name, value in result.items():
        if isinstance(value, datetime):
            result[name] = aware(value)
    return result


def hubbrain_payload() -> bytes | None:
    """Export only tracked pinned hub source, never local config or .git.

    Dirty tracked source is rejected; untracked operator secrets are never
    included because git archive reads the immutable commit object.
    """
    from pathlib import Path

    from src.services.bootstrap_jobs import PINNED_MONITORING_HUB_COMMIT

    configured = os.environ.get("ZTD_MONITORING_HUB_SOURCE")
    if not configured:
        return None
    source = Path(configured).resolve()
    try:

        def git(*args: str) -> bytes:
            return subprocess.check_output(
                ["git", "-C", str(source), *args], stderr=subprocess.DEVNULL, timeout=30
            )

        if git("rev-parse", "HEAD").decode().strip() != PINNED_MONITORING_HUB_COMMIT:
            return None
        if git("status", "--porcelain", "--untracked-files=no").strip():
            return None
        root = Path(git("rev-parse", "--show-toplevel").decode().strip()).resolve()
        hub = source if source.name.lower() == "hub" else source / "hub"
        relative = hub.relative_to(root).as_posix()
        raw = git(
            "archive", "--format=tar", f"{PINNED_MONITORING_HUB_COMMIT}:{relative}"
        )
        output = io.BytesIO()
        with tarfile.open(fileobj=io.BytesIO(raw)) as src, tarfile.open(
            fileobj=output, mode="w"
        ) as dst:
            for name in ("filter.py", "main.py", "requirements.txt"):
                entry = src.getmember(name)
                if not entry.isfile():
                    return None
                content = src.extractfile(entry)
                if content is None:
                    return None
                data = content.read()
                info = tarfile.TarInfo(name)
                info.size = len(data)
                info.mode = 0o644
                dst.addfile(info, io.BytesIO(data))
        return gzip.compress(output.getvalue(), mtime=0)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError, tarfile.TarError):
        return None


def profile_by_id(db: Session, profile_id: str) -> PullProfile:
    """Lock deployment during state and token mutations."""
    row = db.scalar(
        select(PullProfile)
        .where(PullProfile.id == profile_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if row is None:
        raise HTTPException(404, "Pull profile not found")
    return row


def own_profile(db: Session, identity: RegisteredDevice) -> PullProfile:
    """Authorize by stable credential identity, never source IP."""
    row = db.scalar(
        select(PullProfile)
        .where(PullProfile.device_id == identity.device_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if row is None or row.redeemed_at is None:
        raise HTTPException(403, "Device has no registered pull deployment")
    return row


@admin_router.post("/profiles", status_code=201, dependencies=[Depends(admin_boundary)])
@router.post("/profiles", status_code=201, dependencies=[Depends(service_or_session)])
def create_profile(
    payload: ProfileInput, response: Response, db: Session = Depends(get_db)
) -> dict[str, Any]:
    """Snapshot a verified agent archive without changing existing devices."""
    if db.get(RegisteredDevice, payload.device_id) is not None:
        raise HTTPException(
            409, "Identity already enrolled; existing credentials are preserved"
        )
    row = build_profile(payload)
    db.add(row)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "Device already has a pull profile") from exc
    private(response)
    return view(row)


class MonitoringProfileInput(StrictInput):
    """Owner Monitoring coordination metadata only; identity stays immutable."""

    monitoring_hub_id: str = Field(
        default="", max_length=64, pattern=r"^(?:[A-Za-z0-9][A-Za-z0-9._-]*)?$"
    )
    monitoring_url: str = Field(default="", max_length=512)

    @field_validator("monitoring_url")
    @classmethod
    def optional_https_origin(cls, value: str) -> str:
        return BootstrapRequest.validate_server_url(value) if value else ""


@admin_router.put("/profiles/{profile_id}", dependencies=[Depends(admin_boundary)])
@router.put("/profiles/{profile_id}", dependencies=[Depends(service_or_session)])
def update_profile_monitoring(
    profile_id: str, payload: MonitoringProfileInput, response: Response,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Update only owner Monitoring coordination fields on an assigned profile.

    Identity, enrollment credential, artifact snapshot, provisioning URL and
    state are immutable: there is no API to change them after claim, and
    re-claim with different values is rejected as a conflicting replay.
    Monitoring URL / hub ID are coordination metadata; changing them must not
    invalidate the device's enrollment or installed state.
    """
    profile = profile_by_id(db, profile_id)
    profile.monitoring_hub_id = payload.monitoring_hub_id
    profile.monitoring_url = payload.monitoring_url
    profile.updated_at = timestamp()
    device = db.get(RegisteredDevice, profile.device_id)
    if device is not None:
        device.monitoring_hub_id = payload.monitoring_hub_id
        device.updated_at = timestamp()
    if profile.hubbrain_artifact is None:
        hub = hubbrain_payload()
        if hub is not None:
            profile.hubbrain_artifact = hub
            profile.hubbrain_digest = hashlib.sha256(hub).hexdigest()
    db.commit()
    private(response)
    return view(profile)

def build_profile(payload: ProfileInput) -> PullProfile:
    """Prepare an immutable snapshot; caller owns the transaction."""
    try:
        encoded, expected = agent_payload()
        artifact = base64.b64decode(encoded, validate=True)
    except (OSError, ValueError) as exc:
        raise HTTPException(503, "Agent payload unavailable") from exc
    digest = hashlib.sha256(artifact).hexdigest()
    if not secrets.compare_digest(digest, expected):
        raise HTTPException(503, "Agent payload integrity failure")
    now = timestamp()
    values = payload.model_dump()
    values["device_name"] = payload.device_name or payload.device_id
    hub = hubbrain_payload()
    return PullProfile(
        id=str(uuid4()),
        **values,
        state="AUTHORIZED",
        created_at=now,
        updated_at=now,
        capabilities={},
        artifact_digest=digest,
        artifact=artifact,
        hubbrain_artifact=hub,
        hubbrain_digest=hashlib.sha256(hub).hexdigest() if hub else None,
    )


@admin_router.get("/profiles", dependencies=[Depends(admin_boundary)])
@router.get("/profiles", dependencies=[Depends(service_or_session)])
def list_profiles(
    response: Response,
    offset: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Paginated dashboard evidence, not a fabricated monitoring status."""
    rows = list(
        db.scalars(
            select(PullProfile)
            .order_by(PullProfile.created_at, PullProfile.id)
            .offset(offset)
            .limit(limit + 1)
        )
    )
    private(response)
    return {
        "items": [view(row) for row in rows[:limit]],
        "next_offset": offset + limit if len(rows) > limit else None,
    }


@admin_router.post(
    "/profiles/{profile_id}/authorization", dependencies=[Depends(admin_boundary)]
)
@router.post(
    "/profiles/{profile_id}/authorization", dependencies=[Depends(service_or_session)]
)
def authorize(
    profile_id: str,
    payload: AuthorizationInput,
    response: Response,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Issue single-use expiring enrollment; reissuance revokes prior token."""
    row = profile_by_id(db, profile_id)
    if row.redeemed_at:
        raise HTTPException(
            409, "Enrollment already consumed; device credential preserved"
        )
    token = secrets.token_urlsafe(32)
    row.token_hash = credential_hash(token)
    row.token_expires_at = timestamp() + timedelta(seconds=payload.expires_in_seconds)
    row.updated_at = timestamp()
    db.commit()
    private(response)
    return {
        "profile_id": row.id,
        "device_id": row.device_id,
        "enrollment_token": token,
        "expires_at": aware(row.token_expires_at),
    }


@router.post("/register")
def register(
    payload: RegistrationInput, response: Response, db: Session = Depends(get_db)
) -> dict[str, Any]:
    """Redeem once, with idempotent recovery for identical persisted credential."""
    row = profile_by_id(db, payload.profile_id)
    if (
        row.device_id != payload.device_id
        or not row.token_hash
        or not secrets.compare_digest(
            row.token_hash, credential_hash(payload.enrollment_token)
        )
    ):
        raise HTTPException(401, "Invalid enrollment authorization")
    device = db.get(RegisteredDevice, row.device_id)
    digest = credential_hash(payload.device_credential)
    if row.redeemed_at:
        if device is None or not secrets.compare_digest(device.credential_hash, digest):
            raise HTTPException(409, "Enrollment consumed by another credential")
    else:
        if row.token_expires_at is None or aware(row.token_expires_at) <= timestamp():
            raise HTTPException(401, "Enrollment authorization expired")
        if device is not None:
            raise HTTPException(
                409, "Identity already enrolled; existing credentials preserved"
            )
        now = timestamp()
        device = RegisteredDevice(
            device_id=row.device_id,
            credential_hash=digest,
            created_at=now,
            registered_at=now,
            updated_at=now,
            # CHECK (hostname IS NULL OR hostname = device_id): the real OS
            # hostname is kept on the discovery row / Device inventory.
            hostname=row.device_id,
            monitoring_hub_id=row.monitoring_hub_id,
        )
        db.add(device)
        # Inventory visibility is not liveness. Preserve any existing REAL_SSH
        # registry data, and never manufacture last_seen/IP/ONLINE evidence.
        if db.get(Device, row.device_id) is None:
            db.add(
                Device(
                    id=row.device_id,
                    hostname=payload.hostname,
                    status="OFFLINE",
                    created_at=now,
                    last_seen=None,
                )
            )
        row.redeemed_at = now
        row.updated_at = now
        row.state = "REGISTERED"
        row.capabilities = payload.capabilities
        try:
            db.commit()
        except IntegrityError as exc:
            db.rollback()
            raise HTTPException(
                409, "Concurrent enrollment; retry identical registration"
            ) from exc
    private(response)
    # Stable response even after provisioning progresses; lost response safe.
    return {
        "profile_id": row.id,
        "device_id": row.device_id,
        "state": "REGISTERED",
        "manifest_url": "/api/v1/pull/manifest",
    }


@router.get("/manifest")
def manifest(
    response: Response,
    identity: RegisteredDevice = Depends(device_identity),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """All artifacts are relative to the same authenticated HTTPS origin."""
    row = own_profile(db, identity)
    configuration = db.get(PullConfiguration, row.id)
    private(response)
    artifacts = [
        {
            "name": "agent",
            "sha256": row.artifact_digest,
            "size_bytes": len(row.artifact),
            "url": f"/api/v1/pull/artifacts/{row.artifact_digest}",
        }
    ]
    if row.hubbrain_artifact is not None:
        artifacts.append(
            {
                "name": "hubbrain",
                "sha256": row.hubbrain_digest,
                "size_bytes": len(row.hubbrain_artifact),
                "url": f"/api/v1/pull/artifacts/{row.hubbrain_digest}",
            }
        )
    return {
        "profile_id": row.id,
        "device_id": row.device_id,
        "revision": 1,
        "configuration_revision": configuration.revision if configuration else 0,
        "configuration_url": "/api/v1/pull/configuration",
        "state": row.state,
        "provisioning_url": row.provisioning_url,
        "monitoring_hub_id": row.monitoring_hub_id,
        "monitoring_url": row.monitoring_url,
        "monitoring_state": "MONITORING_PENDING",
        "artifacts": artifacts,
        "components": {
            "hubbrain": {
                "state": "MONITORING_PENDING",
                "activate": False,
                "source_available": row.hubbrain_artifact is not None,
                "reason": (
                    "Owner monitoring configuration and approval required"
                    if row.hubbrain_artifact
                    else "Pinned source unavailable; owner monitoring configuration pending"
                ),
            }
        },
    }


@router.get("/artifacts/{digest}")
def artifact(
    digest: str,
    identity: RegisteredDevice = Depends(device_identity),
    db: Session = Depends(get_db),
) -> Response:
    """Only serve this deployment's immutable content-addressed snapshot."""
    row = own_profile(db, identity)
    if row.hubbrain_digest and secrets.compare_digest(row.hubbrain_digest, digest):
        content = row.hubbrain_artifact
    elif secrets.compare_digest(row.artifact_digest, digest):
        content = row.artifact
    else:
        raise HTTPException(404, "Artifact is not authorized for this deployment")
    return Response(
        content,
        media_type="application/gzip",
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
    )


TRANSITIONS = {
    "REGISTERED": {"CORE_PROVISIONING", "FAILED"},
    "CORE_PROVISIONING": {"CORE_PROVISIONING", "CORE_PROVISIONED", "FAILED"},
    "CORE_PROVISIONED": {"MONITORING_PENDING", "FAILED"},
    "MONITORING_PENDING": {"MONITORING_PENDING", "FAILED"},
    "FAILED": {"FAILED", "RETRY_PENDING"},
    "RETRY_PENDING": {"CORE_PROVISIONING", "FAILED"},
}


def discovery_row(db: Session, device_id: str) -> DiscoveryDevice | None:
    return db.scalar(select(DiscoveryDevice).where(DiscoveryDevice.device_id == device_id)
                     .with_for_update().execution_options(populate_existing=True))


@router.get("/configuration")
def get_configuration(response: Response, identity: RegisteredDevice = Depends(device_identity),
                      db: Session = Depends(get_db)) -> dict[str, Any]:
    profile = own_profile(db, identity)
    row = db.get(PullConfiguration, profile.id)
    private(response)
    return {"revision": row.revision if row else 0,
            "network": row.network if row else None,
            "monitoring": row.monitoring if row else None}


@admin_router.put("/profiles/{profile_id}/configuration", dependencies=[Depends(admin_boundary)])
@router.put("/profiles/{profile_id}/configuration", dependencies=[Depends(service_or_session)])
def put_configuration(profile_id: str, payload: ConfigurationInput, response: Response,
                      db: Session = Depends(get_db)) -> dict[str, Any]:
    profile = profile_by_id(db, profile_id)
    row = db.get(PullConfiguration, profile_id)
    values = payload.model_dump()
    if row is None:
        row = PullConfiguration(profile_id=profile_id, revision=1, updated_at=timestamp(), **values)
        db.add(row)
    elif row.network != values["network"] or row.monitoring != values["monitoring"]:
        row.network, row.monitoring = values["network"], values["monitoring"]
        row.revision += 1
        row.updated_at = timestamp()
    if payload.monitoring and profile.hubbrain_artifact is None:
        hub = hubbrain_payload()
        if hub is not None:
            profile.hubbrain_artifact = hub
            profile.hubbrain_digest = hashlib.sha256(hub).hexdigest()
    db.commit()
    private(response)
    return {"revision": row.revision, "network_configured": row.network is not None,
            "monitoring_configured": row.monitoring is not None}


@admin_router.post("/discovery/authorization", dependencies=[Depends(admin_boundary)])
@router.post("/discovery/authorization", dependencies=[Depends(service_or_session)])
def authorize_discovery(payload: DiscoveryAuthorizationInput, response: Response,
                        db: Session = Depends(get_db)) -> dict[str, Any]:
    """Issue or rotate a short-lived, single-device discovery authorization."""
    row = discovery_row(db, payload.device_id)
    if ((row and row.discovered_at) or db.get(RegisteredDevice, payload.device_id)
            or db.scalar(select(PullProfile).where(PullProfile.device_id == payload.device_id))):
        raise HTTPException(409, "Identity already discovered or configured; credentials preserved")
    token = secrets.token_urlsafe(32)
    now = timestamp()
    if row is None:
        row = DiscoveryDevice(device_id=payload.device_id, created_at=now, capabilities={})
        db.add(row)
    row.token_hash = credential_hash(token)
    row.token_expires_at = now + timedelta(seconds=payload.expires_in_seconds)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "Concurrent discovery authorization; retry") from exc
    private(response)
    return {"device_id": row.device_id, "discovery_token": token,
            "expires_at": aware(row.token_expires_at)}


@router.post("/discovery/register")
def register_discovery(payload: DiscoveryRegistrationInput, response: Response,
                       db: Session = Depends(get_db)) -> dict[str, Any]:
    row = discovery_row(db, payload.device_id)
    if row is None or not secrets.compare_digest(row.token_hash, credential_hash(payload.discovery_token)):
        raise HTTPException(401, "Invalid discovery authorization")
    digest = credential_hash(payload.device_credential)
    if row.discovered_at:
        if (not secrets.compare_digest(row.credential_hash or "", digest)
                or row.hostname != payload.hostname or row.capabilities != payload.capabilities):
            raise HTTPException(409, "Conflicting discovery replay")
    else:
        if aware(row.token_expires_at) <= timestamp():
            raise HTTPException(401, "Discovery authorization expired")
        if db.get(RegisteredDevice, payload.device_id) is not None:
            raise HTTPException(409, "Identity already registered; credentials preserved")
        row.credential_hash, row.hostname = digest, payload.hostname
        row.capabilities, row.discovered_at = payload.capabilities, timestamp()
        try:
            db.commit()
        except IntegrityError as exc:
            db.rollback()
            raise HTTPException(409, "Conflicting discovery identity") from exc
    private(response)
    return {"state": "PENDING_CONFIGURATION"}


@router.get("/discovery/assignment")
def discovery_assignment(response: Response,
                         credentials: HTTPBasicCredentials | None = Depends(basic),
                         db: Session = Depends(get_db)) -> dict[str, Any]:
    if credentials is None:
        raise HTTPException(401, "Durable discovery device credential required")
    row = db.get(DiscoveryDevice, credentials.username)
    if (row is None or row.discovered_at is None
            or not secrets.compare_digest(row.credential_hash or "", credential_hash(credentials.password))):
        raise HTTPException(401, "Invalid discovery credential")
    private(response)
    if row.profile_id is None:
        return {"state": "PENDING_CONFIGURATION"}
    profile = db.get(PullProfile, row.profile_id)
    identity = db.get(RegisteredDevice, row.device_id)
    if identity is None or not secrets.compare_digest(identity.credential_hash, row.credential_hash):
        raise HTTPException(409, "Assigned identity credential changed")
    return {"state": "ASSIGNED", "registered": True, "profile_id": profile.id,
            "device_id": row.device_id, "provisioning_url": profile.provisioning_url}


@admin_router.get("/discovery", dependencies=[Depends(admin_boundary)])
@router.get("/discovery", dependencies=[Depends(service_or_session)])
def list_discovery(response: Response, offset: int = Query(0, ge=0),
                   limit: int = Query(100, ge=1, le=500),
                   db: Session = Depends(get_db)) -> dict[str, Any]:
    rows = list(db.scalars(select(DiscoveryDevice).where(DiscoveryDevice.discovered_at.is_not(None))
                          .order_by(DiscoveryDevice.created_at, DiscoveryDevice.device_id)
                          .offset(offset).limit(limit + 1)))
    private(response)
    return {"items": [{"device_id": row.device_id, "hostname": row.hostname,
                       "capabilities": row.capabilities, "discovered_at": aware(row.discovered_at),
                       "state": "ASSIGNED" if row.profile_id else "PENDING_CONFIGURATION",
                       "profile_id": row.profile_id} for row in rows[:limit]],
            "next_offset": offset + limit if len(rows) > limit else None}


@admin_router.post("/discovery/{device_id}/claim", dependencies=[Depends(admin_boundary)])
@router.post("/discovery/{device_id}/claim", dependencies=[Depends(service_or_session)])
def claim_discovery(device_id: str, payload: ProfileInput, response: Response,
                    db: Session = Depends(get_db)) -> dict[str, Any]:
    row = discovery_row(db, device_id)
    if row is None or row.discovered_at is None:
        raise HTTPException(404, "Discovered device not found")
    if payload.device_id != device_id:
        raise HTTPException(409, "Claim identity mismatch")
    if row.profile_id:
        profile = db.get(PullProfile, row.profile_id)
        expected = payload.model_dump()
        expected["device_name"] = payload.device_name or payload.device_id
        if any(getattr(profile, key) != value for key, value in expected.items()):
            raise HTTPException(409, "Conflicting assignment replay")
    else:
        if db.get(RegisteredDevice, device_id) is not None:
            raise HTTPException(409, "Identity already enrolled; credentials preserved")
        profile = build_profile(payload)
        now = timestamp()
        profile.state, profile.redeemed_at = "REGISTERED", now
        profile.capabilities = row.capabilities
        db.add(profile)
        # Option B: flush the profile INSERT first so the discovery
        # UPDATE below never overtakes it (FK); the session runs
        # autoflush=False, so without this the commit orders UPDATE first.
        db.flush()
        db.add(RegisteredDevice(device_id=device_id, credential_hash=row.credential_hash,
                                # CHECK (hostname IS NULL OR hostname = device_id):
                                # the OS hostname (e.g. 'raspberrypi') must not land
                                # here; it stays in pull_discovery_devices.hostname.
                                hostname=device_id, created_at=now, registered_at=now,
                                updated_at=now, monitoring_hub_id=profile.monitoring_hub_id))
        if db.get(Device, device_id) is None:
            db.add(Device(id=device_id, hostname=row.hostname, status="OFFLINE",
                          created_at=now, last_seen=None))
        row.profile_id, row.assigned_at = profile.id, now
        try:
            db.commit()
        except IntegrityError as exc:
            db.rollback()
            raise HTTPException(409, "Conflicting assignment; existing identity preserved") from exc
    private(response)
    return view(profile)


@router.post("/progress")
def progress(
    payload: ProgressInput,
    response: Response,
    identity: RegisteredDevice = Depends(device_identity),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Persist real client execution evidence and failure/retry transitions."""
    row = own_profile(db, identity)
    body = payload.model_dump()
    previous = db.get(PullEvent, (row.id, payload.event_id))
    if previous:
        if previous.payload != body:
            raise HTTPException(409, "Conflicting event replay")
    else:
        if payload.state not in TRANSITIONS.get(row.state, set()):
            raise HTTPException(409, "Invalid provisioning transition")
        now = timestamp()
        row.state, row.stage, row.message = (
            payload.state,
            payload.stage,
            payload.message,
        )
        row.updated_at = now
        db.add(
            PullEvent(
                profile_id=row.id,
                event_id=payload.event_id,
                payload=body,
                received_at=now,
            )
        )
        db.commit()
    private(response)
    return {"profile_id": row.id, "device_id": row.device_id, "state": row.state}


@router.post("/heartbeat")
def heartbeat(
    payload: HeartbeatInput,
    response: Response,
    identity: RegisteredDevice = Depends(device_identity),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Record provisioning connectivity without asserting monitoring readiness."""
    row = own_profile(db, identity)
    now = timestamp()
    if payload.reporter == "agent_v2":
        row.agent_heartbeat_at = now
    else:
        row.heartbeat_at = now
    row.updated_at = now
    if payload.capabilities is not None:
        row.capabilities = payload.capabilities
    db.commit()
    private(response)
    return {
        "device_id": row.device_id,
        "state": row.state,
        "heartbeat_at": row.heartbeat_at,
        "agent_heartbeat_at": row.agent_heartbeat_at,
        "reporter": payload.reporter,
    }
