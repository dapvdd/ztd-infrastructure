"""Device-only pull bootstrap tests; never modify the host operating system."""

import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pull_bootstrap as pull


def wire_manifest():
    return {
        "profile_id": "p1",
        "device_id": "raspi-one",
        "revision": 1,
        "state": "REGISTERED",
        "provisioning_url": "https://example.com",
        "monitoring_hub_id": "",
        "monitoring_url": "",
        "monitoring_state": "MONITORING_PENDING",
        "artifacts": [
            {"name": "agent", "url": "/artifact", "sha256": "a" * 64, "size_bytes": 1}
        ],
    }


def test_validated_owner_hubbrain_activation_requires_complete_explicit_config():
    data = wire_manifest()
    data['components'] = {'hubbrain': {'activate': True, 'config': {'hub_id': 'hub1', 'hub_name': 'name', 'hub_key': 'k' * 32, 'monitoring_url': 'https://monitor.example', 'tls_ca_pem': 'provided-ca'}}}
    assert pull.PullSchema.manifest(data, 'https://example.com')['components']['hubbrain']['activate']
    del data['components']['hubbrain']['config']['hub_key']
    with pytest.raises(ValueError): pull.PullSchema.manifest(data, 'https://example.com')


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com/a",
        "https://evil.test/a",
        "//evil.test/a",
        "https://user@example.com/a",
        "https://example.com:444/a",
    ],
)
def test_artifacts_cannot_escape_authenticated_origin(url):
    with pytest.raises(ValueError):
        pull.same_origin("https://example.com", url)


def test_relative_artifact_is_https():
    assert (
        pull.same_origin("https://example.com", "/api/v1/pull/artifacts/x")
        == "https://example.com/api/v1/pull/artifacts/x"
    )


def archive(name, kind=tarfile.REGTYPE):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as out:
        item = tarfile.TarInfo(name)
        item.type = kind
        item.linkname = "/etc/shadow"
        item.size = 0
        out.addfile(item, io.BytesIO())
    return buffer.getvalue()


@pytest.mark.parametrize(
    "name,kind",
    [
        ("../escape", tarfile.REGTYPE),
        ("/etc/shadow", tarfile.REGTYPE),
        ("agent_v2.py", tarfile.SYMTYPE),
        ("wheels/../../escape.whl", tarfile.REGTYPE),
    ],
)
def test_archive_rejects_malicious_metadata(tmp_path, name, kind):
    payload = archive(name, kind)
    with pytest.raises(ValueError):
        pull.extract_agent(
            payload, hashlib.sha256(payload).hexdigest(), tmp_path / "stage"
        )
    assert not (tmp_path / "escape").exists()


def test_digest_failure_writes_no_payload(tmp_path):
    with pytest.raises(ValueError):
        pull.extract_agent(archive("agent_v2.py"), "0" * 64, tmp_path / "stage")
    assert not (tmp_path / "stage").exists()


def test_archive_decompression_budget_checked_before_writes(tmp_path):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as out:
        for index in range(129):
            item = tarfile.TarInfo(f"wheels/{index}.whl")
            out.addfile(item, io.BytesIO())
    payload = buffer.getvalue()
    with pytest.raises(ValueError):
        pull.extract_agent(
            payload, hashlib.sha256(payload).hexdigest(), tmp_path / "stage"
        )
    assert not (tmp_path / "stage").exists()


def test_state_atomic_resume(tmp_path):
    store = pull.StateStore(tmp_path / "private", owner=None)
    store.save({"device_id": "raspi-one", "token": "secret", "stage": "registered"})
    assert store.load()["stage"] == "registered"
    store.save({**store.load(), "stage": "installed"})
    assert store.load()["device_id"] == "raspi-one"
    assert len(list(store.directory.iterdir())) == 1
    if os.name != "nt":
        assert store.directory.stat().st_mode & 0o777 == 0o700
        assert store.path.stat().st_mode & 0o777 == 0o600


def test_state_rejects_symlink(tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    try:
        (tmp_path / "private").symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip("symlink privilege unavailable")
    with pytest.raises(ValueError):
        pull.StateStore(tmp_path / "private", owner=None)


@pytest.mark.skipif(os.name == "nt", reason="POSIX ownership checks")
def test_runtime_rejects_untrusted_ancestor_and_world_writable_state(tmp_path):
    with pytest.raises(ValueError):
        pull.StateStore(tmp_path / "root-only", owner=0)
    store = pull.StateStore(tmp_path / "state", owner=None)
    store.save({"token": "private"})
    store.path.chmod(0o666)
    with pytest.raises(ValueError):
        store.load()


def test_manifest_no_shell_or_foreign_origin():
    valid = wire_manifest()
    assert pull.PullSchema.manifest(valid, "https://example.com")["agent"][
        "url"
    ].startswith("https:")
    with pytest.raises(ValueError):
        pull.PullSchema.manifest(
            {**valid, "commands": ["touch /root/pwn"]}, "https://example.com"
        )
    with pytest.raises(ValueError):
        pull.PullSchema.manifest(
            {
                **valid,
                "artifacts": [
                    {
                        "name": "agent",
                        "url": "https://evil.test/x",
                        "sha256": "a" * 64,
                        "size_bytes": 1,
                    }
                ],
            },
            "https://example.com",
        )


def test_initialize_acquires_the_shared_bootstrap_lock(tmp_path, monkeypatch):
    """--initialize must serialize with the enabled service through run.lock."""
    config_root = tmp_path / 'etc-ztd'
    config_root.mkdir()
    per_device = config_root / 'device.json'
    per_device.write_text(json.dumps({'device_id': 'raspi-one', 'origin': 'https://example.com'}))
    state_root = tmp_path / 'bootstrap-state'
    state_root.mkdir()
    monkeypatch.setattr(pull, 'CONFIG_ROOT', config_root, raising=False)
    monkeypatch.setattr(pull, 'STATE_ROOT', state_root, raising=False)
    monkeypatch.setattr(pull, 'os', SimpleNamespace(
        name='posix', geteuid=lambda: 0, umask=lambda mode: None))
    monkeypatch.setattr(pull, 'configuration_directory', lambda path: None)
    monkeypatch.setattr(pull, 'resume_initialization', lambda imported, store: {})
    monkeypatch.setattr(pull, 'atomic_write', lambda *a, **k: None)
    monkeypatch.setattr(pull, 'protected_directory', lambda *a, **k: None)
    monkeypatch.setattr(pull, 'validate_runtime_tree', lambda *a, **k: None)
    monkeypatch.setattr(pull, 'command', lambda *a, **k: None)
    seen = []
    fake_fcntl = types.ModuleType('fcntl')
    fake_fcntl.LOCK_EX = 2
    fake_fcntl.LOCK_NB = 4
    fake_fcntl.flock = lambda lock, op: seen.append(op)
    monkeypatch.setitem(sys.modules, 'fcntl', fake_fcntl)
    monkeypatch.setattr(sys, 'argv', ['pull_bootstrap.py', '--initialize', '--config', str(per_device)])
    pull.main()
    assert seen == [fake_fcntl.LOCK_EX | fake_fcntl.LOCK_NB]


def test_manifest_accepts_authenticated_configuration_pointer_from_api():
    data = wire_manifest()
    data["configuration_revision"] = 0
    data["configuration_url"] = "/api/v1/pull/configuration"
    parsed = pull.PullSchema.manifest(data, "https://example.com")
    assert parsed["configuration_revision"] == 0
    assert parsed["configuration_url"] == "https://example.com/api/v1/pull/configuration"


def test_retry_backoff_is_capped():
    assert [pull.retry_delay(x) for x in [0, 1, 2, 10000]] == [5, 10, 20, 300]


def test_env_rejects_injection():
    with pytest.raises(ValueError):
        pull.environment({"ZTD_DEVICE_PASSWORD": "secret\nExecStart=/evil"})


def test_completed_stage_is_not_reinstalled(tmp_path):
    store = pull.StateStore(tmp_path / "state", owner=None)
    store.save(
        {"stage": "installed", "device_id": "raspi-one", "profile_id": "p1",
         "device_credential": "secret"}
    )
    calls = []

    class Client:
        origin = "https://example.com"

        def request(self, method, path, token="", data=None):
            calls.append(path)
            return wire_manifest()

    runner = pull.BootstrapRunner(
        Client(), store, lambda manifest: pytest.fail("reinstalled")
    )
    runner.step()
    assert calls == ["/api/v1/pull/heartbeat", "/api/v1/pull/manifest"]
    # The installed stage still stores the fresh manifest; it just does not
    # run the installer again.
    assert store.load()["manifest"]["device_id"] == "raspi-one"


def _hub_payload_bytes():
    """Minimal valid HubBrain artifact: digest-verified tar.gz of pinned names."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name in ("main.py", "filter.py"):
            content = f"# fixture {name}\n".encode()
            info = tarfile.TarInfo(name)
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))
    return buffer.getvalue()


def _wire_manifest_with_hubbrain(payload: bytes):
    manifest = wire_manifest()
    manifest["artifacts"] = [
        {"name": "agent", "url": "/artifact", "sha256": "a" * 64, "size_bytes": 1},
        {
            "name": "hubbrain",
            "url": "/hub-artifact",
            "sha256": hashlib.sha256(payload).hexdigest(),
            "size_bytes": len(payload),
        },
    ]
    return manifest


def _installed_store(tmp_path, **extra):
    store = pull.StateStore(tmp_path / "state", owner=None)
    state = {
        "stage": "installed",
        "device_id": "raspi-one",
        "profile_id": "p1",
        "device_credential": "secret",
    }
    state.update(extra)
    store.save(state)
    return store


class _ManifestClient:
    """Fake HTTPS client serving one wire manifest; records downloads."""

    origin = "https://example.com"

    def __init__(self, manifest, payload=None):
        self.manifest = manifest
        self.payload = payload
        self.calls = []
        self.downloads = []

    def request(self, method, path, token="", data=None):
        self.calls.append(path)
        if path == "/api/v1/pull/manifest":
            return self.manifest
        return {}

    def download(self, path, token):
        self.downloads.append(path)
        if self.payload is None:
            raise AssertionError(f"unexpected download of {path}")
        return self.payload


def test_installed_stage_stores_fresh_manifest(tmp_path):
    """A fresh manifest replaces the install-time snapshot in state.json."""
    store = _installed_store(
        tmp_path,
        manifest={**wire_manifest(), "monitoring_url": "", "monitoring_hub_id": ""},
    )
    fresh = wire_manifest()
    fresh["monitoring_url"] = "https://monitoring.example.com"
    fresh["monitoring_hub_id"] = "raspi-one"
    client = _ManifestClient(fresh)
    runner = pull.BootstrapRunner(client, store, lambda manifest: pytest.fail("reinstalled"))
    runner.step()
    stored = store.load()["manifest"]
    assert stored["monitoring_url"] == "https://monitoring.example.com"
    assert stored["monitoring_hub_id"] == "raspi-one"
    assert client.downloads == []


def test_installed_stage_stages_new_hubbrain_artifact(tmp_path, monkeypatch):
    """A newly-appearing HubBrain artifact is staged and handed to reconcile."""
    import hubbrain_runtime

    payload = _hub_payload_bytes()
    store = _installed_store(tmp_path, manifest=wire_manifest())
    client = _ManifestClient(_wire_manifest_with_hubbrain(payload), payload)
    staged_root = tmp_path / "hubbrain-staged"
    status_path = tmp_path / "hubbrain-status.json"
    monkeypatch.setattr(pull, "HUBBRAIN_STAGED_ROOT", staged_root)
    monkeypatch.setattr(pull, "HUBBRAIN_STATUS_PATH", status_path)
    reconciled = []

    def fake_reconcile(self, manifest, source_path=None):
        reconciled.append((manifest, source_path))
        return {"status": "MONITORING_PENDING", "active": False}

    monkeypatch.setattr(hubbrain_runtime.HubBrainRuntime, "reconcile", fake_reconcile)
    runner = pull.BootstrapRunner(client, store, lambda manifest: pytest.fail("reinstalled"))
    runner.step()
    # PullSchema.manifest normalizes artifact URLs to absolute same-origin URLs.
    assert client.downloads == ["https://example.com/hub-artifact"]
    assert len(reconciled) == 1
    manifest, source_path = reconciled[0]
    assert manifest["hubbrain"]["sha256"] == hashlib.sha256(payload).hexdigest()
    assert source_path is not None
    assert str(source_path).startswith(str(staged_root))
    assert (Path(source_path) / "main.py").is_file()
    assert (Path(source_path) / "filter.py").is_file()
    status = json.loads(status_path.read_text())
    assert status["source_path"] == str(source_path)
    assert status["sha256"] == hashlib.sha256(payload).hexdigest()


def test_installed_stage_skips_staging_when_source_path_exists(tmp_path):
    """A checkpoint that already has a source_path is never re-staged."""
    payload = _hub_payload_bytes()
    store = _installed_store(
        tmp_path,
        manifest=wire_manifest(),
        hubbrain={"source_path": "/opt/ztd/hubbrain-staged/old-123", "active": False},
    )
    client = _ManifestClient(_wire_manifest_with_hubbrain(payload), payload=None)
    runner = pull.BootstrapRunner(client, store, lambda manifest: pytest.fail("reinstalled"))
    runner.step()
    assert client.downloads == []
    assert store.load()["hubbrain"]["source_path"] == "/opt/ztd/hubbrain-staged/old-123"
    assert (
        store.load()["manifest"]["hubbrain"]["sha256"]
        == hashlib.sha256(payload).hexdigest()
    )


def test_agent_runtime_heartbeat_is_opt_in_and_reports_no_monitoring_claim(monkeypatch):
    import agent_v2

    monkeypatch.delenv("ZTD_PULL_HEARTBEAT", raising=False)
    calls = []

    class Response:
        def raise_for_status(self):
            pass

    class HTTP:
        def post(self, url, **kwargs):
            calls.append((url, kwargs))
            return Response()

    agent_v2.send_pull_heartbeat(HTTP(), "https://example.com", "raspi-one", True, 10)
    assert not calls
    monkeypatch.setenv("ZTD_PULL_HEARTBEAT", "1")
    monkeypatch.setenv("ZTD_DEVICE_PASSWORD", "device-runtime-password")
    agent_v2.send_pull_heartbeat(HTTP(), "https://example.com", "raspi-one", True, 10)
    url, kwargs = calls[0]
    assert url == "https://example.com/api/v1/pull/heartbeat"
    assert kwargs["auth"] == ("raspi-one", "device-runtime-password")
    assert kwargs["json"]["capabilities"]["component"] == "agent_v2"
    assert kwargs["json"]["capabilities"]["monitoring_operational"] is False
    assert kwargs["verify"] is True


def test_http_client_rejects_invalid_origin_and_checks_tls():
    import ssl

    for url in [
        "http://example.com",
        "https://example.com/path",
        "https://u:p@example.com",
    ]:
        with pytest.raises(ValueError):
            pull.HTTPSClient(url)
    client = pull.HTTPSClient("https://example.com")
    assert client.context.check_hostname
    assert client.context.verify_mode == ssl.CERT_REQUIRED


def test_redirect_never_forwards_credentials():
    with pytest.raises(ValueError):
        pull.NoRedirect().redirect_request(
            None, None, 302, "redirect", {}, "https://evil.test"
        )


def test_interrupted_install_reuses_registered_identity(tmp_path):
    store = pull.StateStore(tmp_path / "state", owner=None)
    store.save(
        {
            "stage": "registered",
            "device_id": "raspi-one",
            "profile_id": "p1",
            "device_credential": "secret",
        }
    )
    calls = []
    manifest = wire_manifest()

    class Client:
        origin = "https://example.com"

        def request(self, method, path, token="", data=None):
            calls.append(path)
            return manifest

    runner = pull.BootstrapRunner(
        Client(), store, lambda data: (_ for _ in ()).throw(InterruptedError())
    )
    with pytest.raises(InterruptedError):
        runner.step()
    assert store.load()["stage"] == "registered"
    assert store.load()["manifest"]["device_id"] == "raspi-one"
    runner.install = lambda data: None
    runner.step()
    assert store.load()["stage"] == "installed"
    assert "/api/v1/pull/register" not in calls


def test_initialization_config_uses_assigned_identity_and_new_durable_credential():
    config = {
        "profile_id": "p1",
        "device_id": "raspi-one",
        "origin": "https://example.com",
        "enrollment_token": "a" * 40,
        "expires_at": "2026-12-01T00:00:00Z",
    }
    first = pull.initial_state(config)
    assert first["device_id"] == "raspi-one"
    assert first["profile_id"] == "p1"
    assert len(first["device_credential"]) >= 32
    assert pull.initial_state(config)["device_credential"] != first["device_credential"]
    with pytest.raises(ValueError):
        pull.initial_state({**config, "origin": "http://example.com"})


def test_initialization_replay_preserves_credential_after_activation_failure(tmp_path):
    config = {
        "profile_id": "p1",
        "device_id": "raspi-one",
        "provisioning_url": "https://example.com",
        "enrollment_token": "a" * 40,
    }
    store = pull.StateStore(tmp_path / "state", owner=None)
    first = pull.resume_initialization(config, store)
    store.save(first)  # interruption during daemon-reload/enable after durable state
    replay = pull.resume_initialization(config, store)
    assert replay["device_credential"] == first["device_credential"]
    with pytest.raises(ValueError):
        pull.resume_initialization({**config, "profile_id": "different"}, store)


@pytest.mark.skipif(os.name == "nt", reason="Linux root entrypoint")
@pytest.mark.parametrize("failed_command", ["daemon-reload", "enable"])
def test_main_initialization_resumes_after_systemd_failure(
    tmp_path, monkeypatch, failed_command
):
    """Run the real entrypoint with only host paths/privileges/systemd isolated."""
    source = tmp_path / "bundle"
    source.mkdir()
    for name in [
        "pull_bootstrap.py",
        "bootstrap_install.py",
        "ztd-pull-bootstrap.service",
    ]:
        (source / name).write_bytes((Path(pull.__file__).parent / name).read_bytes())
    config = tmp_path / "initialization.json"
    config.write_text(
        json.dumps(
            {
                "profile_id": "p1",
                "device_id": "raspi-one",
                "provisioning_url": "https://example.com",
                "enrollment_token": "a" * 40,
            }
        )
    )
    original_path = Path

    def sandbox_path(value):
        path = original_path(value)
        if str(path).startswith(("/etc/", "/var/", "/opt/")):
            return tmp_path / str(path).lstrip("/")
        return path

    for name in ["etc/systemd/system", "etc/ztd", "var/lib", "opt"]:
        (tmp_path / name).mkdir(parents=True, exist_ok=True)
    original_protected = pull.protected_directory
    original_store = pull.StateStore
    monkeypatch.setattr(
        pull, "StateStore", lambda path: original_store(path, owner=None)
    )
    monkeypatch.setattr(pull, "Path", sandbox_path)
    monkeypatch.setattr(pull, "__file__", str(source / "pull_bootstrap.py"))
    monkeypatch.setattr(pull.os, "geteuid", lambda: 0)
    monkeypatch.setattr(
        pull,
        "protected_directory",
        lambda path, owner=0: original_protected(path, owner=None),
    )
    # Source ownership is tested separately; this sandbox belongs to the test user.
    monkeypatch.setattr(pull, "validate_runtime_tree", lambda path: None)
    monkeypatch.setattr(
        sys, "argv", ["pull_bootstrap.py", "--initialize", "--config", str(config)]
    )
    failed = False
    activated = False

    def systemd(argv):
        nonlocal failed, activated
        if failed_command in argv and not failed:
            failed = True
            raise subprocess.CalledProcessError(1, argv)
        if "enable" in argv:
            activated = True

    monkeypatch.setattr(pull, "command", systemd)
    old_umask = os.umask(0o077)
    try:
        with pytest.raises(subprocess.CalledProcessError):
            pull.main()
        state_file = tmp_path / "var/lib/ztd-bootstrap/state.json"
        before = json.loads(state_file.read_text())
        pull.main()
        after = json.loads(state_file.read_text())
    finally:
        os.umask(old_umask)
    assert activated
    assert after["device_credential"] == before["device_credential"]
    assert after["profile_id"] == "p1"
    assert (tmp_path / "etc/systemd/system/ztd-pull-bootstrap.service").is_file()
    assert (tmp_path / "opt/ztd-bootstrap/pull_bootstrap.py").read_bytes() == (
        source / "pull_bootstrap.py"
    ).read_bytes()


@pytest.mark.skipif(os.name == "nt", reason="POSIX traversal permissions")
def test_public_configuration_ca_remains_traversable_on_restart(tmp_path):
    path = tmp_path / "etc-ztd"
    pull.configuration_directory(path, owner=None)
    pull.atomic_write(path / "pull-ca.pem", b"public CA", 0o644)
    pull.atomic_write(path / "agent.env", b"secret", 0o600)
    pull.configuration_directory(path, owner=None)
    assert path.stat().st_mode & 0o777 == 0o755
    assert (path / "pull-ca.pem").stat().st_mode & 0o777 == 0o644
    assert (path / "agent.env").stat().st_mode & 0o777 == 0o600


def test_existing_runtime_tree_cannot_contain_symlink(tmp_path):
    folder = tmp_path / "release"
    folder.mkdir()
    try:
        (folder / "agent_v2.py").symlink_to(tmp_path / "outside")
    except OSError:
        pytest.skip("symlink privilege unavailable")
    with pytest.raises(ValueError):
        pull.validate_runtime_tree(folder)


def test_broker_conflict_is_detected_before_write(tmp_path):
    root = tmp_path / "mosquitto"
    (root / "conf.d").mkdir(parents=True)
    (root / "mosquitto.conf").write_text("include_dir /etc/mosquitto/conf.d\n")
    pull.validate_broker_config(root)
    (root / "conf.d/old.conf").write_text("listener 1883\nallow_anonymous true\n")
    with pytest.raises(ValueError):
        pull.validate_broker_config(root)


def test_optional_hub_source_is_verified_and_never_activated(tmp_path):
    manifest = wire_manifest()
    artifact = {"name": "hubbrain", "sha256": "b" * 64, "size_bytes": 1, "url": "/hub"}
    manifest["artifacts"].append(artifact)
    manifest["components"] = {
        "hubbrain": {
            "activate": False,
            "state": "MONITORING_PENDING",
            "source_available": True,
            "reason": "Owner config pending",
        }
    }
    assert (
        pull.PullSchema.manifest(manifest, "https://example.com")["hubbrain"]["url"]
        == "https://example.com/hub"
    )
    manifest["components"]["hubbrain"]["activate"] = True
    with pytest.raises(ValueError):
        pull.PullSchema.manifest(manifest, "https://example.com")
    for name in ["../escape", ".env", "cert.crt"]:
        payload = archive(name)
        with pytest.raises(ValueError):
            pull.extract_hubbrain(
                payload, hashlib.sha256(payload).hexdigest(), tmp_path / "hub"
            )
    payload = archive("main.py")
    pull.extract_hubbrain(
        payload, hashlib.sha256(payload).hexdigest(), tmp_path / "hub"
    )
    assert (tmp_path / "hub/main.py").is_file()


def test_golden_image_customization_only_stages_non_secret_files(tmp_path):
    import importlib.util

    script = (
        Path(__file__).resolve().parents[3] / "scripts/image/stage_pull_bootstrap.py"
    )
    spec = importlib.util.spec_from_file_location("image_stage", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    root = tmp_path / "image"
    root.mkdir()
    try:
        module.stage_image(root, Path(pull.__file__).parent)
    except OSError as exc:
        if os.name == "nt" and getattr(exc, "winerror", None) == 1314:
            pytest.skip("Windows symlink privilege unavailable")
        raise
    assert (root / "opt/ztd-bootstrap/pull_bootstrap.py").is_file()
    assert (
        root / "etc/systemd/system/multi-user.target.wants/ztd-pull-bootstrap.service"
    ).is_symlink()
    assert not (root / "var/lib/ztd-bootstrap/state.json").exists()
    state_dir = root / "var/lib/ztd-bootstrap"
    assert state_dir.is_dir()
    if os.name != "nt":
        assert state_dir.stat().st_mode & 0o777 == 0o700
    (state_dir / "state.json").write_text("secret")
    with pytest.raises(ValueError):
        module.stage_image(root, Path(pull.__file__).parent)
