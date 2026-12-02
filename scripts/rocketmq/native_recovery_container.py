#!/usr/bin/env python3
"""Launch one reviewed native-recovery container under the Linux coordinator."""
import argparse
import fcntl
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import platform
import re
import socket
import stat
import subprocess
import time

from cutover_step import absolute, private_bytes, reviewed
from start_boundary import Boundary, BoundaryError, _digest, _encoded, _json, _publish, _read, _step


DOCKER = ('/usr/bin/docker', '--host', 'unix:///var/run/docker.sock')
NATIVE = '/opt/native-recovery/native-recovery'
ADMIN_SCRIPT = '/run/native-recovery/native-admin.sh'
COMMANDS = {'recover', 'resolve-notice', 'verify-resolution'}
INPUTS = ('config', 'manifest', 'export', 'request', 'approval')
PRIVATE_FILE_LIMIT = 65536
LEGACY_PLAN = 'm3-native-recovery-container/v1'
ISOLATED_BRIDGE_PLAN = 'm3-native-recovery-container/v2'
REVIEWED_MEMBERS_PLAN = 'm3-native-recovery-container/v3'
TRANSPORT_GATE_PLAN = 'm3-native-recovery-container/v4'
MEMBER_PLANS = (REVIEWED_MEMBERS_PLAN, TRANSPORT_GATE_PLAN)
ISOLATED_PLANS = (ISOLATED_BRIDGE_PLAN, *MEMBER_PLANS)
IPV4_GATEWAY_MODE = 'com.docker.network.bridge.gateway_mode_ipv4'
DNS_LABEL = re.compile(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?')
TRANSPORT_GATE_ROOT = Path('/run/fangcun-native-recovery')
TRANSPORT_GATE_MOUNT = '/run/native-recovery-transport'
TRANSPORT_GATE_SECONDS = 6
TRANSPORT_GATE_SCRIPT = r"""set -eu
limit=$1
digest=$2
shift 2
ready=/run/native-recovery-transport/ready
attempt=0
while [ "$attempt" -le "$limit" ]; do
    if [ -e "$ready" ] || [ -L "$ready" ]; then
        [ -f "$ready" ] && [ ! -L "$ready" ] || exit 78
        actual=$(/usr/bin/sha256sum "$ready") || exit 78
        [ "${actual%% *}" = "$digest" ] || exit 78
        exec "$@"
    fi
    [ "$attempt" != "$limit" ] || exit 78
    /bin/sleep 1
    attempt=$((attempt + 1))
done
exit 78
"""


def private_directory(path):
    if path.resolve(strict=True) != path or ',' in str(path):
        raise BoundaryError('noncanonical private path')
    info = path.stat()
    if not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o700 or info.st_uid != os.geteuid():
        raise BoundaryError('private executor-owned directory required')
    return path


def input_digest(path, expected):
    if path.resolve(strict=True) != path:
        raise BoundaryError('noncanonical reviewed input')
    if hashlib.sha256(private_bytes(path, PRIVATE_FILE_LIMIT)).hexdigest() != _digest(expected):
        raise BoundaryError('reviewed native input differs')


def require_member_plan(members):
    if not isinstance(members, dict) or not 1 <= len(members) <= 16:
        raise BoundaryError('reviewed network members required')
    for container_id, member in members.items():
        _digest(container_id)
        if not isinstance(member, dict) or set(member) != {'endpoint_id', 'ipv4_address'}:
            raise BoundaryError('exact reviewed network member required')
        _digest(member['endpoint_id'])
        address = member['ipv4_address']
        if not isinstance(address, str) or str(ipaddress.IPv4Interface(address)) != address:
            raise BoundaryError('canonical reviewed network member address required')


def transport_gate_directory(gate):
    if not isinstance(gate, dict) or set(gate) != {'id', 'marker_sha256', 'hosts'}:
        raise BoundaryError('exact reviewed transport gate required')
    if not isinstance(gate['id'], str) or not re.fullmatch('[a-f0-9]{32}', gate['id']):
        raise BoundaryError('exact reviewed transport gate ID required')
    _digest(gate['marker_sha256'])
    transport_hosts(gate)
    path = TRANSPORT_GATE_ROOT / gate['id']
    for directory in (TRANSPORT_GATE_ROOT, path):
        try:
            info = directory.lstat()
        except OSError as error:
            raise BoundaryError('root-owned transport gate directory required') from error
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o755
                or directory.resolve(strict=True) != directory):
            raise BoundaryError('root-owned transport gate directory required')
    if any(path.iterdir()):
        raise BoundaryError('transport gate must be empty before container start')
    return path


def transport_hosts(gate):
    hosts = gate['hosts']
    if not isinstance(hosts, dict) or len(hosts) != 2:
        raise BoundaryError('reviewed MySQL and MongoDB hosts required')
    formatted = []
    for name, address in hosts.items():
        if (not isinstance(name, str) or len(name) > 253 or not any('a' <= c <= 'z' for c in name)
                or not all(DNS_LABEL.fullmatch(label) for label in name.split('.'))):
            raise BoundaryError('canonical reviewed transport hostname required')
        try:
            peer = ipaddress.IPv4Address(address)
        except ipaddress.AddressValueError as error:
            raise BoundaryError('canonical reviewed transport address required') from error
        if str(peer) != address or peer.is_unspecified or peer.is_loopback or peer.is_multicast or peer.is_link_local:
            raise BoundaryError('canonical reviewed transport address required')
        formatted.append(f'{name}:{peer}')
    return sorted(formatted)


def arguments(plan, env):
    fields = {'schema', 'command', 'directory', 'host', 'image_id', 'source_sha',
              'network_id', 'network_name', 'binding_sha256', 'step', 'inputs', 'java'}
    schema = plan.get('schema')
    if schema in MEMBER_PLANS:
        fields.add('network_members')
    if schema == TRANSPORT_GATE_PLAN:
        fields.add('transport_gate')
    if set(plan) - {'prior_terminal'} != fields or schema not in (LEGACY_PLAN, *ISOLATED_PLANS):
        raise BoundaryError('exact reviewed container plan required')
    if schema in MEMBER_PLANS:
        require_member_plan(plan['network_members'])
    if schema == TRANSPORT_GATE_PLAN:
        transport_gate_directory(plan['transport_gate'])
    prior = plan.get('prior_terminal')
    if 'prior_terminal' in plan:
        if not isinstance(prior, dict) or set(prior) != {'step_plan_sha256', 'observation_sha256'}:
            raise BoundaryError('exact prior terminal review required')
        _digest(prior['step_plan_sha256'])
        _digest(prior['observation_sha256'])
    action = plan['command']
    if not isinstance(action, str) or action not in COMMANDS:
        raise BoundaryError('exact native command required')
    if (plan['host'] != socket.gethostname() or
            not isinstance(plan['source_sha'], str) or not re.fullmatch('[0-9a-f]{40}', plan['source_sha']) or
            not isinstance(plan['network_name'], str) or
            not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}', plan['network_name']) or
            plan['network_name'] in {'bridge', 'host', 'none'} or
            not isinstance(plan['image_id'], str) or not plan['image_id'].startswith('sha256:')):
        raise BoundaryError('reviewed host, source, image and dedicated network required')
    _digest(plan['image_id'][7:])
    _digest(plan['network_id'])
    directory = private_directory(absolute(plan['directory']))
    binding = _digest(plan['binding_sha256'])
    step = _step(plan['step'])
    step_sha = _digest(env.get('M3_COORDINATOR_STEP_PLAN_SHA256'))
    if (env.get('M3_COORDINATOR_DIRECTORY'), env.get('M3_COORDINATOR_BINDING_SHA256'),
            env.get('M3_COORDINATOR_STEP')) != (str(directory), binding, step):
        raise BoundaryError('exact current coordinator context required')
    material = private_directory(directory.parent / 'inputs')
    java = private_directory(material / 'java')
    tls = private_directory(java / 'tls')
    if ({p.name for p in material.iterdir()} != {name + '.json' for name in INPUTS} | {'java'} or
            {p.name for p in java.iterdir()} != {'tls', 'tools.yml', 'native-admin.sh'} or
            {p.name for p in tls.iterdir()} != {'server.crt'}):
        raise BoundaryError('unexpected mounted materials')
    if not isinstance(plan['java'], dict) or set(plan['java']) != {'tools', 'ca', 'admin_script'}:
        raise BoundaryError('reviewed Java inputs required')
    input_digest(java / 'tools.yml', plan['java']['tools'])
    input_digest(tls / 'server.crt', plan['java']['ca'])
    input_digest(java / 'native-admin.sh', plan['java']['admin_script'])
    cli, inputs = frozen_native_arguments(plan, directory, step_sha)
    for name, path, digest in inputs:
        if name == 'receipt':
            private_directory(path.parent)
        input_digest(path, digest)
    config = _json(private_bytes(material / 'config.json', PRIVATE_FILE_LIMIT))
    if not isinstance(config, dict) or (config.get('native_admin_script'), config.get('native_admin_script_sha256')) != (
            ADMIN_SCRIPT, plan['java']['admin_script']):
        raise BoundaryError('reviewed configuration must select the mounted native admin script')
    return directory, material, java, step_sha, cli



def frozen_native_arguments(plan, directory, step_sha):
    action = plan['command']
    expected = set(INPUTS) if action == 'recover' else set(INPUTS) | {'receipt'}
    if not isinstance(plan['inputs'], dict) or set(plan['inputs']) != expected:
        raise BoundaryError('exact reviewed native inputs required')
    cli = [action, '--directory', str(directory), '--binding-sha', _digest(plan['binding_sha256']),
           '--step', _step(plan['step']), '--step-plan-sha', _digest(step_sha)]
    inputs = []
    for name in sorted(expected):
        item = plan['inputs'][name]
        if name == 'receipt':
            if not isinstance(item, dict) or set(item) != {'attempt', 'sha256'} or (
                    not isinstance(item['attempt'], str) or not re.fullmatch(r'native-attempt-[0-9]+', item['attempt'])):
                raise BoundaryError('receipt must belong to the exact operation')
            path = directory / item['attempt'] / 'receipt.json'
            digest = _digest(item['sha256'])
        else:
            path = directory.parent / 'inputs' / (name + '.json')
            digest = _digest(item)
        cli += ['--' + name, str(path), '--' + name + '-sha', digest]
        inputs.append((name, path, digest))
    return cli, inputs


def bind_mounts(directory, material, java, protected):
    return [(str(directory), str(directory), True), (str(material), str(material), False),
            (str(java), '/run/native-recovery', False), *((str(path), str(path), False) for path in protected)]


def runtime_command(plan, cli):
    native = ['/usr/bin/timeout', '--signal=TERM', '--kill-after=12s', '195s', NATIVE, *cli]
    if plan['schema'] == TRANSPORT_GATE_PLAN:
        return ['/bin/sh', '-c', TRANSPORT_GATE_SCRIPT, 'native-recovery-transport',
                str(TRANSPORT_GATE_SECONDS), plan['transport_gate']['marker_sha256'], *native]
    return native


def create_args(plan, name, cli, mounts):
    entrypoint, *cmd = runtime_command(plan, cli)
    hosts = transport_hosts(plan['transport_gate']) if plan['schema'] == TRANSPORT_GATE_PLAN else ()
    return ['create', '--name', name, '--pull', 'never', '--platform', 'linux/amd64',
            '--label', 'native.recovery.step=' + name.removeprefix('native-container-'),
            '--hostname', plan['host'], '--network', plan['network_id'],
            '--read-only', '--user', '3000:3000', '--restart', 'no',
            '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
            '--pids-limit', '64', '--memory', '384m', '--cpus', '1',
            *[arg for host in hosts for arg in ('--add-host', host)],
            *[arg for source, destination, writable in mounts for arg in (
                '--mount', f'type=bind,src={source},dst={destination}' + ('' if writable else ',readonly'))],
            '--entrypoint', entrypoint, plan['image_id'], *cmd]


def docker(args, *, timeout=5):
    result = subprocess.run([*DOCKER, *args], check=True, capture_output=True, text=True, timeout=timeout,
                            env={'PATH': '/usr/bin:/bin', 'LANG': 'C', 'HOME': '/nonexistent'})
    return result.stdout.strip()


def require_reviewed_network(plan):
    network, = json.loads(docker(['network', 'inspect', plan['network_id']]))
    if (network['Id'], network['Name'], network['Driver'], network['Scope']) != (
            plan['network_id'], plan['network_name'], 'bridge', 'local'):
        raise BoundaryError('reviewed local network differs')
    if plan['schema'] in ISOLATED_PLANS and (
            network.get('Internal') is not True or network.get('EnableIPv4') is not True or
            network.get('EnableIPv6') is not False or
            (network.get('Options') or {}).get(IPV4_GATEWAY_MODE) != 'isolated'):
        raise BoundaryError('reviewed isolated IPv4 bridge required')
    if plan['schema'] in MEMBER_PLANS:
        expected, members = plan['network_members'], network.get('Containers')
        if not isinstance(members, dict) or members.keys() != expected.keys():
            raise BoundaryError('reviewed network member inventory differs')
        for container_id, member in expected.items():
            actual = members[container_id]
            if (actual['EndpointID'], actual['IPv4Address'], actual['IPv6Address']) != (
                    member['endpoint_id'], member['ipv4_address'], ''):
                raise BoundaryError('reviewed network member endpoint differs')


def require_issued(fd, plan, directory, step_sha, *, read=_read):
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        pass
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        raise BoundaryError('coordinator lock is not held')
    step_bytes = read(fd, 'reviewed-step-' + step_sha + '.json')
    step = _json(step_bytes)
    state = _json(read(fd, 'state.json'))
    binding = plan['binding_sha256']
    if (hashlib.sha256(step_bytes).hexdigest() != step_sha or
            (step['directory'], step['binding_sha256'], step['host'], step['step']) != (
                str(directory), binding, plan['host'], plan['step']) or
            step['timeout_seconds'] < 240 or
            ('prior_terminal' in plan and step['kind'] != 'forward-repair') or
            (step['kind'], state['phase']) not in {
                ('runtime-start', 'runtime_start_issued'), ('forward-repair', 'forward_repair_issued')} or
            (state['binding_sha256'], state['step']) != (binding, plan['step'])):
        raise BoundaryError('live issued coordinator step differs')
    names = ['binding.json', 'state.json', 'first-runtime-start.json', 'reviewed-step-' + step_sha + '.json']
    if step['kind'] == 'forward-repair':
        names.append('repair-approval-' + step_sha + '.json')
    for name in names:
        read(fd, name)
    return tuple(directory / name for name in names)


def inspect_exit(target, name, image, network):
    container, = json.loads(docker(['container', 'inspect', target]))
    state = container['State']
    cid = _digest(container['Id'])
    if (target not in {name, cid} or
            (container['Name'], container['Image'], state['Status'], state['Running'], container['RestartCount']) != (
                '/' + name, image, 'exited', False, 0) or
            (container['Config']['Labels'] or {}).get('native.recovery.step') != name.removeprefix('native-container-') or
            [v['NetworkID'] for v in container['NetworkSettings']['Networks'].values()] != [network]):
        raise BoundaryError('exact recovery container terminal state unknown')
    return {'container_id': cid, 'exit_code': state['ExitCode'], 'oom_killed': state['OOMKilled'],
            'started_at': state['StartedAt'], 'finished_at': state['FinishedAt']}


def require_created(cid, name, plan, mounts, cli):
    container, = json.loads(docker(['container', 'inspect', cid]))
    config, host, state = (container[field] for field in ('Config', 'HostConfig', 'State'))
    networks = container['NetworkSettings']['Networks']
    network = networks.get(plan['network_name'], {})
    if (container['Id'], container['Name'], container['Image'], state['Status'], state['Running'],
            config['User'], (config['Labels'] or {}).get('native.recovery.step')) != (
            cid, '/' + name, plan['image_id'], 'created', False, '3000:3000', name.removeprefix('native-container-')):
        raise BoundaryError('created recovery container identity differs')
    # Docker can leave the endpoint ID blank until start. NetworkMode is bound at create.
    if (set(networks) != {plan['network_name']} or host['NetworkMode'] != plan['network_id'] or
            network['NetworkID'] not in {'', plan['network_id']}):
        raise BoundaryError('created recovery container network differs')
    if (not host['ReadonlyRootfs'] or host['Privileged'] or host['CapAdd'] or host['CapDrop'] != ['ALL'] or
            host['SecurityOpt'] != ['no-new-privileges'] or host['RestartPolicy']['Name'] != 'no' or
            (host['Memory'], host['NanoCpus'], host['PidsLimit']) != (384 * 1024**2, 10**9, 64) or
            any(host.get(field) for field in ('Devices', 'DeviceRequests', 'PortBindings', 'PublishAllPorts',
                                              'VolumesFrom', 'Binds'))):
        raise BoundaryError('created recovery container sandbox differs')
    actual = [(mount['Source'], mount['Destination'], mount['RW']) for mount in container['Mounts']]
    if any(mount['Type'] != 'bind' for mount in container['Mounts']) or sorted(actual) != sorted(mounts):
        raise BoundaryError('created recovery container mounts differ')
    if plan['schema'] == TRANSPORT_GATE_PLAN:
        entrypoint, *cmd = runtime_command(plan, cli)
        if (config.get('Entrypoint'), config.get('Cmd')) != ([entrypoint], cmd):
            raise BoundaryError('created recovery transport entrypoint differs')
        if sorted(host.get('ExtraHosts') or []) != transport_hosts(plan['transport_gate']):
            raise BoundaryError('created recovery transport hosts differ')


def terminal_observation(fd, previous_name):
    issued = _json(_read(fd, previous_name + '-issued.json'))
    prior_step = _digest(issued['step_plan_sha256'])
    if previous_name != 'native-container-' + prior_step or issued['name'] != previous_name:
        raise BoundaryError('prior issue record differs')
    try:
        created = _json(_read(fd, previous_name + '-created.json'))
    except FileNotFoundError:
        target = previous_name
    else:
        target = _digest(created['container_id'])
    return {'schema': 'm3-native-recovery-terminal-observation/v1',
            'step_plan_sha256': prior_step, 'execution_authorized': False,
            'terminal': inspect_exit(target, previous_name, issued['image_id'], issued['network_id'])}


def observe_prior(plan, step_sha):
    if platform.system() != 'Linux' or (os.geteuid(), os.getegid()) != (3000, 3000) or plan['host'] != socket.gethostname():
        raise BoundaryError('exact Linux recovery executor required')
    directory = private_directory(absolute(plan['directory']))
    with Boundary(directory, plan['binding_sha256']) as operation:
        return terminal_observation(operation.fd, 'native-container-' + _digest(step_sha))


def run_container(fd, plan, directory, material, java, step_sha, cli, protected, deadline):
    name = 'native-container-' + step_sha
    prior = plan.get('prior_terminal')
    reconciled = None
    for previous in os.listdir(fd):
        if re.fullmatch(r'native-container-[0-9a-f]{64}-issued\.json', previous):
            previous_name = previous.removesuffix('-issued.json')
            if previous_name == name:
                raise FileExistsError('exact recovery step was already issued')
            issued = _json(_read(fd, previous))
            if plan['command'] == 'recover' and plan['inputs']['request'] == issued['request_sha256']:
                raise BoundaryError('recovery requires a new request after an issued attempt')
            try:
                terminal = _json(_read(fd, previous_name + '-exit.json'))
            except FileNotFoundError:
                try:
                    terminal = _json(_read(fd, previous_name + '-reconciled.json'))['terminal']
                except FileNotFoundError:
                    if not prior or previous_name != 'native-container-' + prior['step_plan_sha256']:
                        raise BoundaryError('previous recovery container exit is unknown') from None
                    observation = terminal_observation(fd, previous_name)
                    if hashlib.sha256(_encoded(observation)).hexdigest() != prior['observation_sha256']:
                        raise BoundaryError('reviewed prior terminal observation differs')
                    reconciled = (previous_name, observation)
                    continue
            if terminal_observation(fd, previous_name)['terminal'] != terminal:
                raise BoundaryError('previous recovery container exit differs')
    if prior is not None and reconciled is None:
        raise BoundaryError('reviewed prior terminal does not identify an unresolved launch')
    if deadline - time.monotonic() < 219:
        raise BoundaryError('insufficient budget for an additional recovery container')
    if reconciled:
        previous_name, observation = reconciled
        _publish(fd, previous_name + '-reconciled.json',
                 {'terminal': observation['terminal'], 'reviewed_by_step_plan_sha256': step_sha,
                  'observation_sha256': prior['observation_sha256']})
    _publish(fd, name + '-issued.json', {'name': name, 'image_id': plan['image_id'],
                                       'network_id': plan['network_id'], 'step_plan_sha256': step_sha,
                                       'request_sha256': plan['inputs']['request']})
    mounts = bind_mounts(directory, material, java, protected)
    gated = plan['schema'] == TRANSPORT_GATE_PLAN
    if gated:
        gate = transport_gate_directory(plan['transport_gate'])
        mounts.append((str(gate), TRANSPORT_GATE_MOUNT, False))
    cid = _digest(docker(create_args(plan, name, cli, mounts)))
    _publish(fd, name + '-created.json', {'container_id': cid})
    require_created(cid, name, plan, mounts, cli)
    if plan['schema'] in ISOLATED_PLANS:
        require_reviewed_network(plan)
    if gated:
        transport_gate_directory(plan['transport_gate'])
    if deadline - time.monotonic() < 214 + (TRANSPORT_GATE_SECONDS if gated else 0):
        raise BoundaryError('insufficient budget to start the exact recovery container')
    docker(['start', cid])
    wait_budget = deadline - time.monotonic() - 6
    if wait_budget <= 0:
        raise BoundaryError('container deadline exhausted')
    code = docker(['wait', cid], timeout=wait_budget)
    terminal = inspect_exit(cid, name, plan['image_id'], plan['network_id'])
    if str(terminal['exit_code']) != code:
        raise BoundaryError('exact recovery container terminal state unknown')
    _publish(fd, name + '-exit.json', terminal)
    if code != '0' or terminal['oom_killed']:
        raise BoundaryError('recovery container exited unsuccessfully')


def launch(plan, env):
    if platform.system() != 'Linux' or (os.geteuid(), os.getegid()) != (3000, 3000):
        raise BoundaryError('exact Linux recovery executor required')
    deadline = time.monotonic() + 228
    directory, material, java, step_sha, cli = arguments(plan, env)
    image, = json.loads(docker(['image', 'inspect', plan['image_id']]))
    if (image['Id'], image['Os'], image['Architecture'], image['Config']['User'],
            (image['Config']['Labels'] or {}).get('org.opencontainers.image.revision')) != (
            plan['image_id'], 'linux', 'amd64', '3000:3000', plan['source_sha']):
        raise BoundaryError('reviewed local image differs')
    require_reviewed_network(plan)
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        protected = require_issued(fd, plan, directory, step_sha)
        if plan['command'] != 'recover':
            protected += (directory / plan['inputs']['receipt']['attempt'] / 'receipt.json',)
        run_container(fd, plan, directory, material, java, step_sha, cli, protected, deadline)
    finally:
        os.close(fd)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--plan', required=True, type=Path)
    parser.add_argument('--reviewed-sha256', required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--execute', action='store_true')
    mode.add_argument('--observe-prior', metavar='STEP_PLAN_SHA256')
    args = parser.parse_args()
    try:
        plan = reviewed(args.plan, args.reviewed_sha256)
        if args.observe_prior:
            print(_encoded(observe_prior(plan, args.observe_prior)).decode(), end='')
            return 0
        if args.execute:
            launch(plan, os.environ)
        else:
            arguments(plan, os.environ)
        print(json.dumps({'status': 'container_exited' if args.execute else 'plan_verified',
                          'execution_authorized': False}))
        return 0
    except (OSError, ValueError, KeyError, TypeError, BoundaryError, subprocess.SubprocessError):
        print('{"status":"unavailable","execution_authorized":false}')
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
