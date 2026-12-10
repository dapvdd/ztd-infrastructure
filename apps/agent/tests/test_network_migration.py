"""Controlled NetworkManager simulation: never executes nmcli on host."""
import sys
from pathlib import Path
import pytest
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import network_migration as net
import pull_bootstrap as pull


def desired():
    return {'revision': 'one', 'interface': 'wlan0', 'ssid': 'target', 'auth': {'type': 'wpa-psk', 'psk': 'not-a-real-password'}}


class NMFixture:
    def __init__(self): self.calls = []; self.ready = True
    def __call__(self, argv):
        self.calls.append(argv)
        if argv[:4] == ['-g', 'GENERAL.CON-UUID', 'device', 'show']: return 'old-uuid'
        if argv[:2] == ['-g', 'GENERAL.STATE,GENERAL.CON-UUID,IP4.ADDRESS,IP4.ROUTE']:
            return ('100 (connected)\n' + self.uuid + '\n192.0.2.3/24\ndst = 0.0.0.0/0, nh = 192.0.2.1, mt = 600') if self.ready else '30 (disconnected)\n\n\n'
        if argv[:2] == ['connection', 'load']: return ''
        if argv[:2] == ['connection', 'up']: self.uuid = argv[3]
        return ''


def test_commit_requires_association_ip_route_and_authenticated_ztd(tmp_path):
    store = pull.StateStore(tmp_path / 'state', owner=None)
    nm = NMFixture()
    migration = net.NetworkMigration(store, tmp_path / 'profiles', nm, lambda: True)
    result = migration.apply(desired())
    assert result['state'] == 'COMMITTED'
    assert result['checks'] == {'association': True, 'ip': True, 'route': True, 'ztd_https': True}
    assert not any('not-a-real-password' in str(call) for call in nm.calls)
    assert (tmp_path / 'profiles' / 'ztd-network.nmconnection').stat().st_size
    assert ['connection', 'modify', 'uuid', result['uuid'], 'connection.autoconnect', 'yes', 'connection.autoconnect-priority', '100'] in nm.calls


def test_failed_ztd_rolls_back_and_bounded_retry_survives_restart(tmp_path):
    store = pull.StateStore(tmp_path / 'state', owner=None)
    nm = NMFixture()
    for _ in range(5):
        result = net.NetworkMigration(store, tmp_path / 'profiles', nm, lambda: False).apply(desired())
    assert result['state'] == 'FAILED'
    assert result['attempts'] == 3
    assert ['connection', 'up', 'uuid', 'old-uuid', 'ifname', 'wlan0'] in nm.calls
    assert not any('delete' in call for call in nm.calls)


def test_interrupted_activation_restores_staging_before_new_attempt(tmp_path):
    store = pull.StateStore(tmp_path / 'state', owner=None)
    store.save({'network': {'state': 'ACTIVATING', 'previous_uuid': 'old-uuid', 'interface': 'wlan0', 'attempts': 1, 'revision': 'one', 'uuid': 'target'}})
    nm = NMFixture()
    net.NetworkMigration(store, tmp_path / 'profiles', nm, lambda: True).apply(desired())
    assert nm.calls[:2] == [
        ['connection', 'modify', 'uuid', 'target', 'connection.autoconnect', 'no'],
        ['connection', 'up', 'uuid', 'old-uuid', 'ifname', 'wlan0']]


@pytest.mark.parametrize('auth', [{'type': 'wpa-eap'}, {'type': 'wpa-eap', 'eap': 'peap', 'identity': 'user', 'password': 'pass', 'phase2_auth': 'mschapv2'}, {'type': 'open', 'psk': 'secret'}, {'type': 'wpa-psk', 'psk': 'short'}])
def test_rejects_insecure_or_implicit_auth(auth):
    config = desired(); config['auth'] = auth
    with pytest.raises(ValueError): net.validate_network(config)


def test_monitoring_is_not_a_network_health_gate(tmp_path):
    nm = NMFixture(); store = pull.StateStore(tmp_path / 'state', owner=None)
    assert net.NetworkMigration(store, tmp_path / 'profiles', nm, lambda: True).apply(desired())['state'] == 'COMMITTED'


def test_committed_restart_reactivates_target_not_staging(tmp_path):
    store = pull.StateStore(tmp_path / 'state', owner=None); nm = NMFixture()
    obj = net.NetworkMigration(store, tmp_path / 'profiles', nm, lambda: True)
    target = obj.apply(desired())['uuid']
    nm.calls.clear()
    assert obj.apply(desired())['state'] == 'COMMITTED'
    assert ['connection', 'up', 'uuid', target, 'ifname', 'wlan0'] in nm.calls


def test_installed_runner_polls_configuration_and_reports_separate_capabilities(tmp_path):
    store = pull.StateStore(tmp_path / 'state', owner=None)
    store.save({'stage': 'installed', 'device_id': 'raspi-one', 'profile_id': 'p1', 'device_credential': 's' * 32})
    calls = []
    manifest = {
        'profile_id': 'p1', 'device_id': 'raspi-one', 'revision': 1, 'state': 'REGISTERED',
        'provisioning_url': 'https://example.com', 'monitoring_hub_id': '', 'monitoring_url': '',
        'monitoring_state': 'MONITORING_PENDING',
        'artifacts': [{'name': 'agent', 'url': '/artifact', 'sha256': 'a' * 64, 'size_bytes': 1}],
    }
    class Client:
        origin = 'https://example.com'
        def request(self, method, path, token='', data=None):
            calls.append((path, token, data))
            if path.endswith('/configuration'): return {'revision': 1, 'network': desired(), 'monitoring': None}
            if path.endswith('/manifest'): return manifest
            return {}
    applied = []
    runner = pull.BootstrapRunner(Client(), store, lambda manifest: None, configure=lambda config: applied.append(config) or {'network': {'state': 'COMMITTED'}, 'hubbrain': {'active': False}, 'monitoring': {'reachable': False}})
    runner.step()
    assert applied[0]['revision'] == 1
    heartbeat = next(data for path, _, data in calls if path.endswith('/heartbeat'))
    assert heartbeat['capabilities']['network']['state'] == 'COMMITTED'
    assert heartbeat['capabilities']['monitoring']['reachable'] is False
    assert next(token for path, token, _ in calls if path.endswith('/configuration')) == ('raspi-one', 's' * 32)
    # The installed stage validates and stores the fresh manifest.
    assert store.load()['manifest']['device_id'] == 'raspi-one'
