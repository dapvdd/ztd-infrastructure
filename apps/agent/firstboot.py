"""Protected per-device discovery; the durable credential survives every retry."""
from __future__ import annotations

import json
import os
import re
import secrets
import stat
import argparse
import subprocess
import time
import platform
import socket
from pathlib import Path
from typing import Any

from pull_bootstrap import API, HTTPSClient, StateStore, protected_directory


def device_metadata(device_id: str) -> dict[str, Any]:
    def clean(value: str) -> str:
        return ''.join(c for c in value if 32 <= ord(c) < 127)[:256] or 'unknown'
    model = platform.machine()
    try:
        model = Path('/proc/device-tree/model').read_text().rstrip('\x00\n')
    except OSError: pass
    return {'hostname': clean(socket.gethostname()), 'capabilities': {
        'bootstrap': 'https-pull', 'network': 'networkmanager', 'hardware': clean(model),
        'os': clean(platform.platform()), 'architecture': clean(platform.machine()),
        'bootstrap_version': 'sprint6-discovery-v1'}}


def _trusted_file(path: Path, owner: int | None, write_mask: int, description: str) -> bytes:
    for parent in [path.parent, *path.absolute().parents]:
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
            raise ValueError('Firstboot trust path contains a link/non-directory')
        if os.name != 'nt' and owner is not None and (info.st_uid != owner or info.st_mode & 0o022):
            raise ValueError('Firstboot trust path must be root-owned and protected')
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or (os.name != 'nt' and (
        info.st_mode & write_mask or (owner is not None and info.st_uid != owner)
    )):
        raise ValueError(description)
    return path.read_bytes()


def protected_file(path: Path, owner: int | None = 0) -> bytes:
    """Reject removable/shared-writable secret sources, links and public bits."""
    return _trusted_file(path, owner, 0o077, 'Firstboot input must be a protected owner-only regular file')


def public_trust_file(path: Path, owner: int | None = 0) -> bytes:
    """Validate service-readable CA material: owner-owned, never group/world writable."""
    return _trusted_file(path, owner, 0o022, 'Public trust material must be owner-owned and non-writable')


def initialize(config: Path, store: StateStore, owner: int | None = 0) -> None:
    existing = store.load()
    if existing:
        return
    imported = json.loads(protected_file(config, owner))
    if set(imported) != {'device_id', 'origin', 'discovery_token'}:
        raise ValueError('Unexpected firstboot fields')
    if not re.fullmatch(r'raspi-[a-z0-9-]{3,20}', imported['device_id']):
        raise ValueError('Invalid stable device identity')
    token = imported['discovery_token']
    if not isinstance(token, str) or not 32 <= len(token) <= 256 or any(ord(c) < 33 or ord(c) > 126 for c in token):
        raise ValueError('Invalid discovery token')
    origin = HTTPSClient(imported['origin']).origin
    store.save({**imported, 'origin': origin, 'device_credential': secrets.token_urlsafe(32),
                'stage': 'discovery', **device_metadata(imported['device_id'])})


def discover(client: Any, store: StateStore, config: Path) -> bool:
    state = store.load()
    if state.get('stage') not in {'discovery', 'discovered'}:
        return True
    if state['stage'] == 'discovery':
        client.request('POST', API + '/discovery/register', '', {
            key: state[key] for key in ('device_id', 'discovery_token', 'device_credential', 'hostname', 'capabilities')
        })
        state['stage'] = 'discovered'
        state.pop('discovery_token', None)
        store.save(state)
    # A lost response is replayed using the same durable credential.
    if config.exists() or config.is_symlink():
        protected_file(config, store.owner)
        config.unlink()
    assignment = client.request('GET', API + '/discovery/assignment', (state['device_id'], state['device_credential']))
    if assignment.get('state') == 'PENDING_CONFIGURATION':
        return False
    if (assignment.get('state') != 'ASSIGNED' or assignment.get('registered') is not True
            or assignment.get('device_id') != state['device_id']
            or not isinstance(assignment.get('profile_id'), str) or not 1 <= len(assignment['profile_id']) <= 36
            or assignment.get('provisioning_url') != state['origin']):
        raise ValueError('Invalid discovery assignment')
    state.update(profile_id=assignment['profile_id'], stage='registered')
    store.save(state)
    return True


def connect_staging(config: Path, store: StateStore, command: Any = None) -> None:
    """Activate only administrator-supplied credentials, never invent Wi-Fi facts."""
    if not config.exists() and not config.is_symlink(): return
    from network_migration import keyfile, nmcli, validate_network
    from pull_bootstrap import atomic_write
    import uuid
    command = command or nmcli
    state = store.load()
    if state.get('network', {}).get('state') == 'COMMITTED': return
    desired = validate_network(json.loads(protected_file(config, store.owner)))
    staging = state.get('staging', {})
    if staging.get('state') == 'ACTIVATED_UNVERIFIED':
        current = command(['-g', 'GENERAL.CON-UUID', 'device', 'show', desired['interface']]).strip()
        if current == staging.get('uuid'): return
    staging = {'uuid': staging.get('uuid', str(uuid.uuid4())), 'state': 'ACTIVATING'}
    state['staging'] = staging; store.save(state)
    profiles = store.directory / 'staging-profile'
    protected_directory(profiles, store.owner)
    profile = profiles / 'ztd-staging.nmconnection'
    atomic_write(profile, keyfile(desired, staging['uuid']))
    try:
        command(['connection', 'load', str(profile)])
        command(['connection', 'modify', 'uuid', staging['uuid'], 'connection.autoconnect', 'yes', 'connection.autoconnect-priority', '-100'])
        command(['connection', 'up', 'uuid', staging['uuid'], 'ifname', desired['interface']])
    except (OSError, ValueError, subprocess.SubprocessError):
        staging['state'] = 'ACTIVATION_FAILED'; state['staging'] = staging; store.save(state)
        raise
    staging['state'] = 'ACTIVATED_UNVERIFIED'; state['staging'] = staging; store.save(state)


def configure_runtime(client: Any, store: StateStore, configuration: dict[str, Any]) -> dict[str, Any]:
    from network_migration import NetworkMigration
    if set(configuration) != {'revision', 'network', 'monitoring'}:
        raise ValueError('Invalid configuration response')
    state = store.load()
    def authenticated_check() -> bool:
        client.request('GET', API + '/configuration', (state['device_id'], state['device_credential']))
        return True
    result: dict[str, Any] = {'network': {'state': 'NOT_REQUESTED'},
                              'hubbrain': {'active': False}, 'monitoring': {'state': 'PENDING_CONFIGURATION'}}
    if configuration['network'] is not None:
        network = NetworkMigration(store, Path('/etc/NetworkManager/system-connections'),
                                   ztd_check=authenticated_check).apply(configuration['network'])
        result['network'] = network
        if network.get('state') in {'FAILED', 'ROLLED_BACK'}:
            # Never advertise coordination success while the device is back on
            # staging or offline. The bounded retry keeps the failure replayable.
            raise ValueError('Target network unavailable')
    from hubbrain_runtime import HubBrainRuntime
    from pull_bootstrap import command
    manifest = dict(store.load().get('manifest', {}))
    if configuration['monitoring'] is not None:
        # Validation belongs inside reconcile's guarded block: incomplete owner
        # Monitoring input is non-fatal and must not block the core heartbeat.
        manifest['components'] = {'hubbrain': {'activate': True, 'config': configuration['monitoring']}}
    monitoring = HubBrainRuntime(store, command).reconcile(manifest)
    result['hubbrain'] = {'active': monitoring['active'], 'source_commit': monitoring['source_commit']}
    result['monitoring'] = monitoring
    return result


def run_once(config: Path, store: StateStore, client: Any, poll: Any) -> None:
    initialize(config, store, owner=store.owner)
    if discover(client, store, config):
        poll(client, store)


def main() -> None:
    from pull_bootstrap import BootstrapRunner, DeviceInstaller, retry_delay
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state-dir', type=Path, default=Path(os.environ.get('ZTD_FIRSTBOOT_STATE_DIR', '/var/lib/ztd-bootstrap')))
    parser.add_argument('--config', type=Path, default=Path(os.environ.get('ZTD_FIRSTBOOT_CONFIG', '/etc/ztd/device.json')))
    parser.add_argument('--ca-file', type=Path, default=Path(os.environ.get('ZTD_FIRSTBOOT_CA_FILE', '/etc/ztd/pull-ca.pem')))
    parser.add_argument('--staging-config', type=Path, default=Path(os.environ.get('ZTD_FIRSTBOOT_STAGING_CONFIG', '/etc/ztd/staging-network.json')))
    parser.add_argument('--once', action='store_true')
    args = parser.parse_args()
    if os.name != 'posix' or os.geteuid() != 0: parser.error('Requires target Linux root')
    os.umask(0o077)
    store = StateStore(args.state_dir)
    import fcntl
    # A second firstboot (e.g. a manual run beside the service) must exit
    # cleanly instead of crash-looping on the non-blocking lock.
    lock_file = (store.directory / 'run.lock').open('a')
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("firstboot: another bootstrap process holds run.lock; exiting", flush=True)
        lock_file.close()
        return
    with lock_file:
        while True:
            try:
                initialize(args.config, store)
                state = store.load()
                if args.ca_file.exists() or args.ca_file.is_symlink():
                    public_trust_file(args.ca_file)
                    ca = str(args.ca_file)
                else: ca = None
                client = HTTPSClient(state['origin'], ca)
                if args.staging_config.exists() or args.staging_config.is_symlink():
                    connect_staging(args.staging_config, store)
                if discover(client, store, args.config):
                    BootstrapRunner(client, store, DeviceInstaller(client, store, ca),
                                    configure=lambda config: configure_runtime(client, store, config)).run(args.once)
                    return
                # --once still polls until the device is assigned: the
                # stamp (ExecStartPost) must only fire after a successful
                # handoff, and claiming happens from the dashboard while
                # the Pi is already running (no reboot required).
                time.sleep(30)
            except (OSError, ValueError, subprocess.SubprocessError):
                state = store.load()
                state['firstboot_attempt'] = min(state.get('firstboot_attempt', 0) + 1, 100)
                store.save(state)
                if args.once: raise RuntimeError('Firstboot incomplete; retry saved') from None
                time.sleep(retry_delay(state['firstboot_attempt'] - 1))


if __name__ == '__main__':
    main()
