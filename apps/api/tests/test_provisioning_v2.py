"""Behavioral provisioning contracts; no production service connections."""

from datetime import UTC

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from src.database import get_db
from src.main import app


@pytest.fixture(autouse=True)
def isolated_db(monkeypatch):
    from src.provisioning.models import ProvisioningBase

    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    # Enforce SQLite foreign keys (off by default) so flush-ordering
    # bugs that Postgres rejects are also caught here.
    @event.listens_for(engine, "connect")
    def _enable_sqlite_fk(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    ProvisioningBase.metadata.create_all(engine)

    def sessions():
        with Session(engine) as session:
            yield session

    app.dependency_overrides[get_db] = sessions
    monkeypatch.setenv(
        "ZTD_PROVISIONING_ADMIN_TOKEN", "test-admin-token-with-enough-entropy"
    )
    monkeypatch.setenv(
        "ZTD_MONITORING_TOKEN", "test-monitoring-token-with-enough-entropy"
    )
    monkeypatch.setenv(
        "ZTD_MODULE_REPOSITORIES", "https://github.com/NICEganteng/modulraspipmld.git"
    )
    yield engine
    app.dependency_overrides.clear()
    engine.dispose()


ADMIN = {"Authorization": "Bearer test-admin-token-with-enough-entropy"}
MONITORING = {"Authorization": "Bearer test-monitoring-token-with-enough-entropy"}
PREFIX = "/api/v2/provisioning"


def enroll(client, device_id="raspi-test-01"):
    response = client.post(
        PREFIX + "/devices", headers=ADMIN, json={"device_id": device_id}
    )
    assert response.status_code == 201, response.text
    return (device_id, response.json()["password"])


def register(client, auth):
    return client.post(PREFIX + "/register", auth=auth, json={"hostname": auth[0]})


def test_registration_is_persistent_idempotent_and_gated():
    client = TestClient(app)
    auth = enroll(client)
    first = register(client, auth)
    assert first.status_code == 200
    assert first.json()["registration_status"] == "REGISTERED"
    assert first.json()["approval_status"] == "PENDING"
    assert register(client, auth).json() == first.json()
    assert client.get(PREFIX + "/status", auth=auth).json() == first.json()
    assert client.get(PREFIX + "/manifest", auth=auth).status_code == 403
    assert (
        client.post(
            PREFIX + "/devices", headers=ADMIN, json={"device_id": auth[0]}
        ).status_code
        == 409
    )
    assert len(client.get(PREFIX + "/devices", headers=ADMIN).json()) == 1
    assert "password" not in client.get(PREFIX + "/devices", headers=ADMIN).text


@pytest.mark.parametrize(
    "payload",
    [
        {"device_id": "bad"},
        {"device_id": "raspi-test-01", "approval_status": "APPROVED"},
    ],
)
def test_invalid_enrollment(payload):
    assert (
        TestClient(app)
        .post(PREFIX + "/devices", headers=ADMIN, json=payload)
        .status_code
        == 422
    )


def test_invalid_registration_and_credentials():
    client = TestClient(app)
    auth = enroll(client)
    assert (
        client.post(
            PREFIX + "/register", auth=auth, json={"hostname": "wrong"}
        ).status_code
        == 422
    )
    assert (
        client.post(
            PREFIX + "/register",
            auth=auth,
            json={"hostname": auth[0], "approval_status": "APPROVED"},
        ).status_code
        == 422
    )
    assert (
        client.get(PREFIX + "/status", auth=(auth[0], "incorrect")).status_code == 401
    )
    assert client.get(PREFIX + "/manifest").status_code == 401
    assert client.get(PREFIX + "/devices", auth=auth).status_code == 401


def decision(status="APPROVED", revision=1):
    from datetime import datetime, timedelta

    return {
        "schema_version": "1",
        "event_id": f"event-{revision}",
        "revision": revision,
        "status": status,
        "actor": "monitoring:technician-7",
        "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
    }


def approve(client, auth, payload=None):
    return client.put(
        PREFIX + f"/integrations/monitoring/devices/{auth[0]}/approval",
        headers=MONITORING,
        json=payload or decision(),
    )


def test_external_approval_replay_revocation_and_manifest():
    client = TestClient(app)
    auth = enroll(client)
    register(client, auth)
    payload = decision()
    assert approve(client, auth, payload).status_code == 200
    manifest = client.get(PREFIX + "/manifest", auth=auth)
    assert manifest.status_code == 200
    assert manifest.json()["modules"] == []
    assert manifest.json()["assignment_status"] == "EMPTY"
    assert manifest.json()["schema_version"] == "2"
    assert client.get(PREFIX + "/manifest", auth=auth).json() == manifest.json()
    assert approve(client, auth, payload).status_code == 200
    assert approve(client, auth, decision("REVOKED", 1)).status_code == 409
    assert approve(client, auth, decision("REVOKED", 2)).status_code == 200
    assert client.get(PREFIX + "/manifest", auth=auth).status_code == 403
    assert approve(client, auth, payload).status_code == 409
    assert approve(client, auth, decision("APPROVED", 3)).status_code == 409


def test_approval_requires_monitoring_identity_and_registration(monkeypatch):
    client = TestClient(app)
    auth = enroll(client)
    path = PREFIX + f"/integrations/monitoring/devices/{auth[0]}/approval"
    assert client.put(path, auth=auth, json=decision()).status_code == 401
    assert client.put(path, headers=ADMIN, json=decision()).status_code == 401
    assert approve(client, auth).status_code == 409
    register(client, auth)
    monkeypatch.delenv("ZTD_MONITORING_TOKEN")
    assert approve(client, auth).status_code == 503
    assert client.get(PREFIX + "/manifest", auth=auth).status_code == 403


def test_rejected_and_expired_devices_cannot_fetch_manifest():
    from datetime import datetime, timedelta

    client = TestClient(app)
    auth = enroll(client)
    register(client, auth)
    assert approve(client, auth, decision("REJECTED")).status_code == 200
    assert client.get(PREFIX + "/manifest", auth=auth).status_code == 403
    second = enroll(client, "raspi-test-02")
    register(client, second)
    payload = decision()
    payload["expires_at"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    assert approve(client, second, payload).status_code == 422


MODULE = {
    "repo_url": "https://github.com/NICEganteng/modulraspipmld.git",
    "commit": "a" * 40,
    "approved": True,
}


def test_assignments_are_authorized_validated_and_synchronized():
    client = TestClient(app)
    auth = enroll(client)
    register(client, auth)
    approve(client, auth)
    path = PREFIX + f"/devices/{auth[0]}/assignments/temperature"
    assert (
        client.put(PREFIX + "/modules/temperature", auth=auth, json=MODULE).status_code
        == 401
    )
    assert client.put(path, headers=ADMIN, json={}).status_code == 404
    assert (
        client.put(
            PREFIX + "/modules/temperature", headers=ADMIN, json=MODULE
        ).status_code
        == 200
    )
    assert client.put(path, auth=auth, json={}).status_code == 401
    assigned = client.put(
        path, headers=ADMIN, json={"configuration": {"sample_interval_seconds": 30}}
    )
    assert assigned.status_code == 200
    first = client.get(PREFIX + "/manifest", auth=auth).json()
    assert first["modules"][0]["commit"] == "a" * 40
    assert first["modules"][0]["configuration"] == {"sample_interval_seconds": 30}
    assert (
        client.put(
            path, headers=ADMIN, json={"configuration": {"sample_interval_seconds": 30}}
        ).status_code
        == 200
    )
    assert client.get(PREFIX + "/manifest", auth=auth).json() == first
    assert (
        client.put(
            path, headers=ADMIN, json={"configuration": {"password": "forbidden"}}
        ).status_code
        == 422
    )
    assert (
        client.put(
            PREFIX + "/modules/temperature",
            headers=ADMIN,
            json={**MODULE, "commit": "b" * 40},
        ).status_code
        == 200
    )
    updated = client.get(PREFIX + "/manifest", auth=auth).json()
    assert updated["modules"][0]["commit"] == "a" * 40  # assignments pin snapshots
    assert client.put(path, headers=ADMIN, json={}).status_code == 200
    assert (
        client.get(PREFIX + "/manifest", auth=auth).json()["modules"][0]["commit"]
        == "b" * 40
    )
    assert client.delete(path, headers=ADMIN).status_code == 204
    assert client.delete(path, headers=ADMIN).status_code == 204
    assert client.get(PREFIX + "/manifest", auth=auth).json()["modules"] == []


@pytest.mark.parametrize(
    "change",
    [
        {"repo_url": "https://evil.example/a.git"},
        {"commit": "main"},
        {"repo_url": "file:///tmp/repo"},
    ],
)
def test_catalog_rejects_untrusted_sources(change):
    assert (
        TestClient(app)
        .put(PREFIX + "/modules/temperature", headers=ADMIN, json={**MODULE, **change})
        .status_code
        == 422
    )


def test_cross_device_manifest_denied():
    client = TestClient(app)
    auth = enroll(client)
    other = enroll(client, "raspi-other-01")
    register(client, auth)
    approve(client, auth)
    assert (
        client.get(
            PREFIX + "/manifest", auth=auth, params={"device_id": other[0]}
        ).status_code
        == 403
    )
    assert client.get(PREFIX + f"/devices/{other[0]}", auth=auth).status_code == 401


def test_unknown_device_cannot_register() -> None:
    # Removing device authentication would let arbitrary identities enroll.
    client = TestClient(app)
    response = client.post(
        "/api/v2/provisioning/register",
        auth=("raspi-unknown", "not-a-device-credential"),
        json={"hostname": "raspi-unknown"},
    )
    assert response.status_code == 401


def test_enrollment_requires_admin() -> None:
    client = TestClient(app)
    response = client.post(
        "/api/v2/provisioning/devices", json={"device_id": "raspi-test-01"}
    )
    assert response.status_code == 401


def test_claim_with_default_os_hostname_regression(isolated_db):
    """Regression: claiming a device whose OS hostname is 'raspberrypi' must
    not store that hostname in RegisteredDevice (Postgres CHECK
    hostname = device_id) and must not let the discovery UPDATE overtake the
    profile INSERT (FK). Runs with production-like autoflush=False sessions
    and SQLite FK enforcement, matching both production failures."""
    from datetime import datetime, timedelta, timezone

    from sqlalchemy.orm import sessionmaker

    from src.database import Base as InventoryBase
    from src.provisioning.models import RegisteredDevice
    from src.routes.pull import DiscoveryDevice, PullProfile

    engine = isolated_db
    now = datetime.now(timezone.utc)
    InventoryBase.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(
            DiscoveryDevice(
                device_id="raspi-ztd9",
                token_hash="a" * 64,
                token_expires_at=now + timedelta(hours=1),
                credential_hash="b" * 64,
                hostname="raspberrypi",
                capabilities={},
                created_at=now,
                discovered_at=now,
            )
        )
        session.commit()

    no_flush = sessionmaker(bind=engine, autoflush=False)

    def sessions():
        with no_flush() as session:
            yield session

    app.dependency_overrides[get_db] = sessions
    client = TestClient(app)
    response = client.post(
        "/api/v1/pull/discovery/raspi-ztd9/claim",
        headers=ADMIN,
        json={
            "device_id": "raspi-ztd9",
            "device_name": "raspi ztd 9",
            "provisioning_url": "https://10.33.102.142",
            "monitoring_hub_id": "",
            "monitoring_url": "",
        },
    )
    assert response.status_code == 200, response.text
    with Session(engine) as session:
        enrolled = session.get(RegisteredDevice, "raspi-ztd9")
        assert enrolled is not None
        assert enrolled.hostname == "raspi-ztd9"
        row = session.get(DiscoveryDevice, "raspi-ztd9")
        assert row is not None
        assert row.hostname == "raspberrypi"
        assert row.profile_id is not None
        profile = session.get(PullProfile, row.profile_id)
        assert profile is not None
        assert profile.device_id == "raspi-ztd9"


def test_registered_device_hostname_check_enforced(isolated_db):
    """The model must carry the Postgres CHECK so SQLite CI catches an
    enrollment with hostname != device_id instead of passing silently."""
    from datetime import datetime, timezone

    from sqlalchemy.exc import IntegrityError

    from src.provisioning.models import RegisteredDevice

    engine = isolated_db
    now = datetime.now(timezone.utc)
    with Session(engine) as session:
        session.add(
            RegisteredDevice(
                device_id="raspi-ck1",
                credential_hash="c" * 64,
                created_at=now,
                updated_at=now,
                hostname="raspberrypi",
            )
        )
        with pytest.raises(IntegrityError):
            session.commit()


def _seed_assigned_profile(engine, device_id="raspi-put1"):
    """Seed an ASSIGNED profile + enrolled device directly (no claim flow)."""
    from datetime import datetime, timezone

    from src.provisioning.models import RegisteredDevice
    from src.routes.pull import PullProfile

    now = datetime.now(timezone.utc)
    with Session(engine) as session:
        session.add(
            RegisteredDevice(
                device_id=device_id,
                credential_hash="d" * 64,
                created_at=now,
                updated_at=now,
                hostname=device_id,
                monitoring_hub_id="",
            )
        )
        session.add(
            PullProfile(
                id="930169af-0000-4000-8000-000000000001",
                device_id=device_id,
                device_name="raspi put 1",
                provisioning_url="https://10.33.102.142",
                monitoring_hub_id="",
                monitoring_url="",
                state="MONITORING_PENDING",
                created_at=now,
                updated_at=now,
                capabilities={},
                artifact_digest="e" * 64,
                artifact=b"agent",
                hubbrain_artifact=None,
                hubbrain_digest=None,
            )
        )
        session.commit()
    return "930169af-0000-4000-8000-000000000001"


def test_update_profile_monitoring_fields(isolated_db):
    """PUT /profiles/{id} updates only monitoring coordination fields on an
    assigned profile; identity, provisioning URL, state and enrollment stay
    untouched, and a later re-claim with the new values would match."""
    from src.provisioning.models import RegisteredDevice
    from src.routes.pull import PullProfile

    engine = isolated_db
    profile_id = _seed_assigned_profile(engine)
    client = TestClient(app)
    response = client.put(
        f"/api/v1/pull/profiles/{profile_id}",
        headers=ADMIN,
        json={
            "monitoring_hub_id": "raspi-ztd3",
            "monitoring_url": "https://10.33.102.141",
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["monitoring_hub_id"] == "raspi-ztd3"
    assert response.json()["monitoring_url"] == "https://10.33.102.141"
    assert response.json()["device_id"] == "raspi-put1"
    assert response.json()["provisioning_url"] == "https://10.33.102.142"
    assert response.json()["state"] == "MONITORING_PENDING"
    with Session(engine) as session:
        profile = session.get(PullProfile, profile_id)
        assert profile.monitoring_hub_id == "raspi-ztd3"
        assert profile.monitoring_url == "https://10.33.102.141"
        assert profile.device_name == "raspi put 1"
        assert profile.hubbrain_artifact is None
        device = session.get(RegisteredDevice, "raspi-put1")
        assert device.monitoring_hub_id == "raspi-ztd3"
        assert device.hostname == "raspi-put1"


def test_update_profile_monitoring_validation(isolated_db):
    """PUT /profiles/{id} rejects a non-HTTPS monitoring URL, unknown profile
    ids, and unauthenticated callers without touching the profile."""
    from src.routes.pull import PullProfile

    engine = isolated_db
    profile_id = _seed_assigned_profile(engine)
    client = TestClient(app)
    bad_url = client.put(
        f"/api/v1/pull/profiles/{profile_id}",
        headers=ADMIN,
        json={"monitoring_hub_id": "raspi-ztd3", "monitoring_url": "http://10.33.102.141"},
    )
    assert bad_url.status_code == 422, bad_url.text
    missing = client.put(
        "/api/v1/pull/profiles/930169af-0000-4000-8000-000000000099",
        headers=ADMIN,
        json={"monitoring_hub_id": "raspi-ztd3", "monitoring_url": "https://10.33.102.141"},
    )
    assert missing.status_code == 404, missing.text
    no_auth = client.put(
        f"/api/v1/pull/profiles/{profile_id}",
        json={"monitoring_hub_id": "raspi-ztd3", "monitoring_url": "https://10.33.102.141"},
    )
    assert no_auth.status_code == 401, no_auth.text
    with Session(engine) as session:
        profile = session.get(PullProfile, profile_id)
        assert profile.monitoring_hub_id == ""
        assert profile.monitoring_url == ""
