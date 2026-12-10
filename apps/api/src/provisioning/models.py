"""Provisioning identity is deliberately independent of MQTT discovery."""

from datetime import datetime

from sqlalchemy import (
    JSON,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class ProvisioningBase(DeclarativeBase):
    pass


class RegisteredDevice(ProvisioningBase):
    __tablename__ = "provisioning_devices"
    # Mirror migration 003_provisioning_v2 (CHECK (hostname IS NULL OR
    # hostname = device_id)) so SQLite test runs enforce it too instead
    # of passing silently while Postgres rejects the same insert.
    __table_args__ = (
        CheckConstraint(
            "hostname IS NULL OR hostname = device_id",
            name="provisioning_devices_check",
        ),
    )
    device_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    credential_hash: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    registered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    hostname: Mapped[str | None] = mapped_column(String(100))
    approval_status: Mapped[str] = mapped_column(String(20), default="PENDING")
    approval_revision: Mapped[int] = mapped_column(Integer, default=0)
    approval_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    configuration_revision: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # Additive v3 columns (all nullable). Existing rows remain unmapped/unknown.
    monitoring_hub_id: Mapped[str | None] = mapped_column(String(100), default=None)
    monitoring_instance: Mapped[str | None] = mapped_column(String(100), default=None)
    binding_id: Mapped[str | None] = mapped_column(String(100), default=None)
    binding_generation: Mapped[int | None] = mapped_column(Integer, default=None)
    commissioning_status: Mapped[str | None] = mapped_column(String(30), default=None)
    commissioning_revision: Mapped[int | None] = mapped_column(Integer, default=None)
    heartbeat_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )


class CatalogModule(ProvisioningBase):
    __tablename__ = "provisioning_modules"
    name: Mapped[str] = mapped_column(String(50), primary_key=True)
    repo_url: Mapped[str] = mapped_column(String(500))
    commit: Mapped[str] = mapped_column(String(40))
    approved: Mapped[bool]


class Assignment(ProvisioningBase):
    __tablename__ = "provisioning_assignments"
    device_id: Mapped[str] = mapped_column(
        ForeignKey("provisioning_devices.device_id"), primary_key=True
    )
    module_name: Mapped[str] = mapped_column(
        ForeignKey("provisioning_modules.name"), primary_key=True
    )
    repo_url: Mapped[str] = mapped_column(String(500))
    commit: Mapped[str] = mapped_column(String(40))
    configuration: Mapped[dict[str, int]] = mapped_column(JSON)
    withdrawn: Mapped[bool] = mapped_column(default=False)


class ApprovalEvent(ProvisioningBase):
    __tablename__ = "provisioning_approval_events"
    device_id: Mapped[str] = mapped_column(
        ForeignKey("provisioning_devices.device_id"), primary_key=True
    )
    revision: Mapped[int] = mapped_column(Integer, primary_key=True)
    event_id: Mapped[str] = mapped_column(String(100), unique=True)
    payload: Mapped[dict[str, object]] = mapped_column(JSON)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ProvisioningClaim(ProvisioningBase):
    __tablename__ = "provisioning_claims"
    claim_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    device_id: Mapped[str] = mapped_column(
        ForeignKey("provisioning_devices.device_id"), nullable=False
    )
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    redeemed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ProvisioningDesiredPlan(ProvisioningBase):
    __tablename__ = "provisioning_desired_plans"
    plan_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    device_id: Mapped[str] = mapped_column(
        ForeignKey("provisioning_devices.device_id"), nullable=False
    )
    stage: Mapped[str] = mapped_column(String(50), nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    content_digest: Mapped[str] = mapped_column(String(128), nullable=False)
    issued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    payload: Mapped[dict[str, object]] = mapped_column(JSON, nullable=False)


class ProvisioningExecutionEvent(ProvisioningBase):
    __tablename__ = "provisioning_execution_events"
    event_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    device_id: Mapped[str] = mapped_column(
        ForeignKey("provisioning_devices.device_id"), nullable=False
    )
    revision: Mapped[int | None] = mapped_column(Integer)
    stage: Mapped[str | None] = mapped_column(String(50))
    result: Mapped[str | None] = mapped_column(String(50))
    attempt_id: Mapped[str | None] = mapped_column(String(100))
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    payload: Mapped[dict[str, object]] = mapped_column(JSON, nullable=False)


class ProvisioningHeartbeat(ProvisioningBase):
    __tablename__ = "provisioning_heartbeats"
    device_id: Mapped[str] = mapped_column(
        ForeignKey("provisioning_devices.device_id"), primary_key=True
    )
    sequence: Mapped[int] = mapped_column(Integer, primary_key=True)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), primary_key=True
    )
    boot_id: Mapped[str | None] = mapped_column(String(100))
    payload: Mapped[dict[str, object]] = mapped_column(JSON, nullable=False)


class ProvisioningOutbox(ProvisioningBase):
    __tablename__ = "provisioning_outbox"
    outbox_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    device_id: Mapped[str] = mapped_column(
        ForeignKey("provisioning_devices.device_id"), nullable=False
    )
    event_type: Mapped[str] = mapped_column(String(100), nullable=False)
    payload: Mapped[dict[str, object]] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    retry_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
