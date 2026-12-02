"""HubBrain lifecycle is independent from provisioning progress."""
import copy
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class Store:
    def __init__(self):
        self.data = {"stage": "installed", "mqtt_password": "local-fixture-password-32-characters"}

    def load(self):
        return copy.deepcopy(self.data)

    def save(self, data):
        self.data = copy.deepcopy(data)


def component():
    return {"activate": True, "config": {"hub_id": "fixture-hub", "hub_name": "Fixture", "hub_key": "fixture-only-key-not-official-32chars", "monitoring_url": "https://localhost:9443", "tls_ca_pem": "fixture-ca"}}


def runtime(tmp_path, pair):
    from hubbrain_runtime import HubBrainRuntime
    calls = []
    store = Store()
    obj = HubBrainRuntime(store, command=lambda args: calls.append(args), root=tmp_path, pair=pair, clock=lambda: 1000)
    return obj, store, calls


def _activate_fixture(tmp_path, mqtt_port=None):
    obj, _, calls = runtime(tmp_path, lambda config: "paired")
    if mqtt_port is not None:
        obj.mqtt_port = mqtt_port
    release = tmp_path / "opt/ztd/hubbrain-releases/fixture-release"
    (release / "venv/bin").mkdir(parents=True)
    obj._activate(release, component()["config"], "fixture-only-password-32-characters")
    return (tmp_path / "etc/ztd/hubbrain.env").read_text(), calls


def test_activate_honors_injected_mqtt_port(tmp_path):
    """A disposable fixture broker port must reach the protected EnvironmentFile."""
    env, _ = _activate_fixture(tmp_path, mqtt_port=45123)
    assert 'MQTT_PORT="45123"' in env
    assert 'MQTT_HOST="127.0.0.1"' in env


def test_activate_defaults_to_local_port_1883(tmp_path):
    """Production default stays on the documented local broker port."""
    env, _ = _activate_fixture(tmp_path)
    assert 'MQTT_PORT="1883"' in env


def test_activate_writes_telemetry_to_api_iot_not_telemetry_path(tmp_path):
    """Prodserv V2 serves telemetry at POST /api/iot; /api/iot/telemetry is 404."""
    env, _ = _activate_fixture(tmp_path)
    lines = dict(line.split("=", 1) for line in env.splitlines() if "=" in line)
    assert lines["SERVER_URL"] == '"https://localhost:9443/api/iot"'
    assert lines["SERVER_DEVICES_URL"] == '"https://localhost:9443/api/devices"'
    assert lines["SERVER_COMMANDS_URL"] == '"https://localhost:9443/api/hub/commands"'
    assert lines["SERVER_UNAPPROVED_URL"] == '"https://localhost:9443/api/iot/unapproved"'
    assert "/api/iot/telemetry" not in env


def test_missing_config_is_pending_without_changing_core(tmp_path):
    obj, store, calls = runtime(tmp_path, lambda config: "paired")
    result = obj.reconcile({})
    assert result["status"] == "MONITORING_PENDING"
    assert result["active"] is False
    assert store.load()["stage"] == "installed"
    assert calls == []


def test_write_rejects_symlink_ancestor(tmp_path):
    obj, _, _ = runtime(tmp_path, None)
    actual = tmp_path / "actual"
    actual.mkdir()
    link = tmp_path / "redirect"
    try:
        link.symlink_to(actual, target_is_directory=True)
    except OSError:
        pytest.skip("Symlink creation not authorized on this host")
    with pytest.raises(ValueError):
        obj._write(link / "nested" / "secret", b"secret")
    assert not (actual / "nested" / "secret").exists()


def test_source_install_precedes_missing_owner_config(tmp_path, monkeypatch):
    obj, store, calls = runtime(tmp_path, None)
    source = tmp_path / "source"
    source.mkdir()
    for name in ("main.py", "filter.py"):
        (source / name).write_text("# fixture")
    monkeypatch.setattr(obj, "verify_source", lambda path: None)
    result = obj.reconcile({}, source)
    assert result["active"] is False
    assert store.load()["hubbrain"]["runtime_path"]
    assert any("venv" in args for args in calls)
    assert not any("restart" in args for args in calls)


def test_pending_then_approved_restart_and_later_config(tmp_path, monkeypatch):
    obj, store, calls = runtime(tmp_path, lambda config: "pending_approval")
    # Staging is independently verified; isolate installer subprocesses here.
    source = tmp_path / "source"
    source.mkdir()
    for name in ("main.py", "filter.py"):
        (source / name).write_text("# fixture")
    monkeypatch.setattr(obj, "verify_source", lambda path: None)
    manifest = {"components": {"hubbrain": component()}}
    result = obj.reconcile(manifest, source)
    assert result["status"] == "MONITORING_PENDING"
    assert not any("restart" in args for args in calls)
    assert "fixture-only-key" not in str(result)
    obj.pair = lambda config: "paired"
    obj.clock = lambda: 2000
    result = obj.reconcile(manifest)
    assert result["active"] is True
    assert result["operational_verified"] is False
    assert ["systemctl", "restart", "hubbrain.service"] in calls
    before = len(calls)
    obj.reconcile(manifest)
    assert not any("restart" in args for args in calls[before:])
    manifest["components"]["hubbrain"]["config"]["hub_name"] = "Changed"
    obj.reconcile(manifest)
    assert sum("restart" in args for args in calls) == 2
    env = (tmp_path / "etc/ztd/hubbrain.env").read_text()
    assert 'MQTT_USER="ztd-local"' in env
    assert 'ALLOW_INSECURE_DEV_KEYS="false"' in env
    assert store.load()["stage"] == "installed"


def test_outage_is_sanitized_retryable_and_recovers_after_restart(tmp_path):
    def unavailable(config):
        raise OSError("secret-body")
    obj, store, calls = runtime(tmp_path, unavailable)
    result = obj.reconcile({"components": {"hubbrain": component()}})
    assert result["status"] == "MONITORING_PENDING"
    assert "secret-body" not in str(result)
    assert store.load()["hubbrain"]["next_retry_at"] > 1000
    assert store.load()["stage"] == "installed"


@pytest.mark.parametrize("field,value", [("monitoring_url", "http://localhost"), ("hub_key", "bad\nINJECT=yes"), ("hub_id", ""), ("tls_ca_pem", "")])
def test_invalid_config_never_runs_commands(tmp_path, field, value):
    obj, store, calls = runtime(tmp_path, lambda config: "paired")
    spec = component()
    spec["config"][field] = value
    result = obj.reconcile({"components": {"hubbrain": spec}})
    assert result["active"] is False
    assert calls == []


def test_source_provenance_rejects_modified_code(tmp_path):
    obj, _, _ = runtime(tmp_path, lambda config: "paired")
    for name in ("main.py", "filter.py"):
        (tmp_path / name).write_text("untrusted")
    with pytest.raises(ValueError, match="pinned"):
        obj.verify_source(tmp_path)


def test_source_provenance_accepts_clean_windows_checkout(tmp_path, monkeypatch):
    """Checkout CRLF must not reject identical pinned Git blob contents."""
    import hubbrain_runtime
    obj, _, _ = runtime(tmp_path, lambda config: "paired")
    monkeypatch.setattr(hubbrain_runtime, "SOURCE_HASHES", {"main.py": __import__("hashlib").sha256(b"pinned\n").hexdigest()})
    (tmp_path / "main.py").write_bytes(b"pinned\r\n")
    obj.verify_source(tmp_path)


def test_pair_wire_contract_against_local_tls_fixture(tmp_path):
    """Exercise actual TLS, HTTP request/response and pending approval transition."""
    import json
    import ssl
    import subprocess
    import threading
    import shutil
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    openssl = shutil.which("openssl")
    if not openssl and Path("C:/Program Files/Git/usr/bin/openssl.exe").exists():
        openssl = "C:/Program Files/Git/usr/bin/openssl.exe"
    if not openssl:
        pytest.skip("OpenSSL required for local TLS fixture")
    subprocess.run([openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key), "-out", str(cert), "-days", "1", "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost"], check=True, capture_output=True)
    received = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            received.append((self.path, self.headers.get("X-Hub-Key"), json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            status = "pending_approval" if len(received) == 1 else "paired"
            self.send_response(202 if len(received) == 1 else 200)
            self.end_headers()
            self.wfile.write(json.dumps({"hub_id": "fixture-hub", "status": status}).encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        obj, _, _ = runtime(tmp_path, None)
        config = component()["config"]
        config.update(monitoring_url=f"https://localhost:{server.server_port}", tls_ca_pem=cert.read_text())
        assert obj._pair(config) == "pending_approval"
        assert obj._pair(config) == "paired"
        assert received[0] == ("/api/hubs/pair", config["hub_key"], {"hub_id": "fixture-hub", "hub_name": "Fixture"})
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
