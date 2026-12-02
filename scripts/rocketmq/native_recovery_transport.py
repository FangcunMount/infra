#!/usr/bin/env python3
"""Install a reviewed relay path only in the waiting recovery container's netns."""
import argparse
from contextlib import contextmanager
from hashlib import sha256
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
from native_recovery_container import (
    IPV4_GATEWAY_MODE, TRANSPORT_GATE_MOUNT, TRANSPORT_GATE_PLAN,
    docker, frozen_native_arguments, require_issued, runtime_command, transport_gate_directory, transport_hosts,
)
from start_boundary import BoundaryError, _digest, _encoded, _json, _step


SCHEMA = 'm3-native-recovery-transport/v1'
DATABASE_PORTS = {'qs.mysql': 3306, 'ai.mysql': 3306, 'qs.mongo': 27017}
CHAIN = 'F07_GATE'
EXECUTOR = 3000


def require(condition, message):
    if not condition:
        raise BoundaryError(message)


def address(text):
    peer = ipaddress.IPv4Address(text)
    require(str(peer) == text and not any((peer.is_unspecified, peer.is_loopback,
            peer.is_multicast, peer.is_link_local, peer.is_reserved)), 'reviewed IPv4 endpoint required')
    return peer


def image_id(value):
    require(isinstance(value, str) and value.startswith('sha256:'), 'reviewed image required')
    return _digest(value[7:])


def inputs(plan):
    require(set(plan) == {'schema', 'host', 'not_before', 'expires_at', 'owner', 'step_plan_sha256',
                         'container', 'relay', 'routes', 'grpc_port'} and plan['schema'] == SCHEMA,
            'exact reviewed transport plan required')
    require(plan['host'] == socket.gethostname() and type(plan['not_before']) is int
            and type(plan['expires_at']) is int and plan['not_before'] < plan['expires_at'],
            'reviewed host and window required')
    _digest(plan['step_plan_sha256'])
    db_port = DATABASE_PORTS[plan['owner']]
    grpc = plan['grpc_port']
    require(type(grpc) is int and 1 <= grpc <= 65535 and grpc not in (9876, 10911, 3306, 27017),
            'exact reviewed Broker data port required')

    container = plan['container']
    require(container['schema'] == TRANSPORT_GATE_PLAN and container['host'] == plan['host']
            and container['command'] in {'recover', 'resolve-notice', 'verify-resolution'},
            'reviewed v4 recovery launch required')
    directory = absolute(container['directory'])
    frozen_native_arguments(container, directory, plan['step_plan_sha256'])
    _digest(container['binding_sha256'])
    _step(container['step'])
    image_id(container['image_id'])
    _digest(container['network_id'])
    gate = container['transport_gate']
    require(set(gate) == {'id', 'marker_sha256', 'hosts'} and re.fullmatch('[a-f0-9]{32}', gate['id']),
            'exact reviewed marker identity required')
    _digest(gate['marker_sha256'])
    transport_hosts(gate)

    relay = plan['relay']
    require(set(relay) == {'container_id', 'image_id', 'started_at', 'endpoint_id', 'ipv4_interface',
                           'configuration', 'runtime_sha256', 'user'}, 'exact reviewed relay required')
    user = relay['user']
    require(isinstance(user, str) and re.fullmatch(r'[1-9][0-9]{0,9}:[1-9][0-9]{0,9}', user)
            and all(int(identity) < 2**32 - 1 for identity in user.split(':')),
            'reviewed non-root relay UID and GID required')
    _digest(relay['container_id'])
    image_id(relay['image_id'])
    _digest(relay['runtime_sha256'])
    _digest(relay['endpoint_id'])
    ingress = ipaddress.IPv4Interface(relay['ipv4_interface'])
    require(str(ingress) == relay['ipv4_interface'], 'canonical relay address required')
    address(str(ingress.ip))
    require(container['network_members'] == {
        relay['container_id']: {'endpoint_id': relay['endpoint_id'], 'ipv4_address': str(ingress)}},
        'reviewed bridge membership must be one relay')
    configuration = relay['configuration']
    require(set(configuration) == {'source', 'destination', 'sha256'}, 'reviewed relay configuration required')
    absolute(configuration['source'])
    absolute(configuration['destination'])
    _digest(configuration['sha256'])

    routes = {}
    listeners = {}
    require(isinstance(plan['routes'], list) and 4 <= len(plan['routes']) <= 16, 'bounded reviewed peers required')
    for item in plan['routes']:
        require(set(item) == {'address', 'port', 'relay_port'}, 'exact reviewed peer required')
        peer = address(item['address'])
        port, listener = item['port'], item['relay_port']
        require(type(port) is int and type(listener) is int and 1 <= listener <= 65535 and peer not in ingress.network,
                'reviewed destination and relay listener required')
        key = str(peer), port
        require(key not in routes, 'duplicate original peer')
        require(listeners.setdefault(listener, port) == port, 'relay listener aliases different services')
        routes[key] = listener
    require({port for _, port in routes} == {grpc, 9876, 10911, db_port}, 'only the reviewed service ports are allowed')
    # Host overrides preserve the original NameServer and database names.
    host_addresses = set(gate['hosts'].values())
    ns_addresses = {peer for peer, port in routes if port == 9876}
    db_addresses = {peer for peer, port in routes if port == db_port}
    require(host_addresses <= ns_addresses | db_addresses and host_addresses & ns_addresses
            and host_addresses & db_addresses, 'host overrides must match reviewed NameServer and database routes')
    return ingress, routes


def command(*argv, text=None, fds=()):
    result = subprocess.run(argv, input=text, pass_fds=fds, capture_output=True, text=True,
                            timeout=3, check=True, env={'PATH': '/usr/sbin:/usr/bin:/bin', 'LANG': 'C'})
    return result.stdout.strip()


def canonical_rules(raw):
    return '\n'.join(re.sub(r'\[\d+:\d+\]', '[0:0]', line) for line in raw.splitlines() if not line.startswith('#'))


def ruleset(relay_ip, routes):
    rules = {'nat': [], 'filter': []}
    for (peer, port), listener in sorted(routes.items()):
        rules['nat'].append(['-d', peer + '/32', '-p', 'tcp', '--dport', str(port),
                             '-j', 'DNAT', '--to-destination', f'{relay_ip}:{listener}'])
        rules['filter'].append(['-d', relay_ip + '/32', '-p', 'tcp', '--dport', str(listener),
                                '-m', 'conntrack', '--ctstate', 'DNAT', '--ctorigdst', peer,
                                '--ctorigdstport', str(port), '-j', 'ACCEPT'])
    rules['filter'].append(['-j', 'REJECT'])
    return rules


def configure(fd, candidate, relay, routes):
    def scoped(*args, **kwargs):
        return command('/usr/bin/nsenter', '--net=/proc/self/fd/' + str(fd), *args, fds=(fd,), **kwargs)

    require(CHAIN not in canonical_rules(scoped('/usr/sbin/iptables-save')), 'candidate rules already installed')
    require(not json.loads(scoped('/usr/sbin/ip', '-j', '-4', 'route', 'show', 'default')), 'candidate has a default route')
    links = json.loads(scoped('/usr/sbin/ip', '-j', '-4', 'address', 'show'))
    iface, = [row['ifname'] for row in links if candidate in {entry['local'] for entry in row.get('addr_info', ())}]
    require(re.fullmatch('[A-Za-z0-9]+', iface), 'reviewed candidate interface required')

    rules = ruleset(relay, routes)
    batch = []
    for table, entries in rules.items():
        batch.extend((f'*{table}', f':{CHAIN} - [0:0]', f'-I OUTPUT 1 -j {CHAIN}'))
        batch.extend(f'-A {CHAIN} ' + ' '.join(rule) for rule in entries)
        batch.append('COMMIT')
    scoped('/usr/sbin/iptables-restore', '--noflush', text='\n'.join(batch) + '\n')
    destinations = sorted({peer for peer, _ in routes})
    scoped('/usr/sbin/ip', '-4', '-batch', '-',
           text=''.join(f'route add {peer}/32 via {relay} dev {iface}\n' for peer in destinations))

    for table, entries in rules.items():
        output = scoped('/usr/sbin/iptables', '-t', table, '-S', 'OUTPUT').splitlines()
        first = next(line for line in output if line.startswith('-A OUTPUT '))
        require(first == f'-A OUTPUT -j {CHAIN}', 'candidate output gate is not first')
        actual = scoped('/usr/sbin/iptables', '-t', table, '-S', CHAIN).splitlines()
        require(sum(line.startswith(f'-A {CHAIN} ') for line in actual) == len(entries), 'extra gate rule')
        if table == 'filter':
            require(actual[-1].startswith(f'-A {CHAIN} -j REJECT'), 'terminal candidate rejection differs')
        for rule in entries:
            scoped('/usr/sbin/iptables', '-t', table, '-C', CHAIN, *rule)
    for peer in destinations:
        route, = json.loads(scoped('/usr/sbin/ip', '-j', '-4', 'route', 'get', peer))
        require((route['gateway'], route['dev'], route['prefsrc']) == (relay, iface, candidate), 'candidate route differs')
    require(not json.loads(scoped('/usr/sbin/ip', '-j', '-4', 'route', 'show', 'default')), 'candidate has a default route')
    return sha256(canonical_rules(scoped('/usr/sbin/iptables-save')).encode()).hexdigest()


def inspect(kind, key):
    item, = json.loads(docker([kind, 'inspect', key]))
    return item


def relay_snapshot(row):
    config, host, state = row['Config'], row['HostConfig'], row['State']
    return {'image': row['Image'], 'user': config['User'], 'entrypoint': config['Entrypoint'], 'args': config['Cmd'],
            'environment': config['Env'], 'readonly_root': host['ReadonlyRootfs'], 'networks': row['NetworkSettings']['Networks'],
            'mounts': row['Mounts'], 'pid': state['Pid'], 'started_at': state['StartedAt']}


def check_relay(relay):
    row = inspect('container', relay['container_id'])
    config, host, state = row['Config'], row['HostConfig'], row['State']
    require(row['Id'] == relay['container_id'] and row['Image'] == relay['image_id']
            and state['Running'] and state['StartedAt'] == relay['started_at'], 'reviewed relay identity differs')
    require(config['User'] == relay['user'] and host['ReadonlyRootfs'] and not host['Privileged']
            and not host['CapAdd'] and host['CapDrop'] == ['ALL'] and not host['PortBindings'],
            'reviewed relay sandbox differs')
    require(sha256(_encoded(relay_snapshot(row))).hexdigest() == relay['runtime_sha256'], 'reviewed relay runtime differs')
    material = relay['configuration']
    source = absolute(material['source'])
    matches = [(mount['Type'], mount['Source'], mount['RW']) for mount in row['Mounts']
               if mount['Destination'] == material['destination']]
    require(matches == [('bind', str(source), False)] and source.resolve(strict=True) == source, 'relay configuration mount differs')
    fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022
                and info.st_size <= 65536, 'reviewed bounded root-owned relay configuration required')
        pid = state['Pid']
        require(type(pid) is int and pid > 1, 'reviewed relay process required')
        mounted = Path(f'/proc/{pid}/root') / material['destination'].lstrip('/')
        inside = os.open(mounted, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(inside, 'rb') as bound:
            attached = os.fstat(bound.fileno())
            require((info.st_dev, info.st_ino) == (attached.st_dev, attached.st_ino),
                    'relay still has a different mounted configuration')
            raw = bound.read(65537)
    require(len(raw) <= 65536 and sha256(raw).hexdigest() == material['sha256'], 'reviewed relay configuration differs')


def check_candidate(plan, cid, name, gate, ingress):
    c, relay = plan['container'], plan['relay']
    row = inspect('container', cid)
    config, host, state = row['Config'], row['HostConfig'], row['State']
    require((row['Id'], row['Name'], row['Image'], config['User'], config['Hostname'],
             config['Labels'].get('native.recovery.step')) ==
            (cid, '/' + name, c['image_id'], '3000:3000', c['host'], plan['step_plan_sha256']),
            'waiting recovery container differs')
    approved, _ = frozen_native_arguments(c, Path(c['directory']), plan['step_plan_sha256'])
    entrypoint, *args = runtime_command(c, approved)
    require(config['Entrypoint'] == [entrypoint] and config['Cmd'] == args
            and sorted(host['ExtraHosts']) == transport_hosts(c['transport_gate']), 'reviewed waiting command differs')
    require(host['ReadonlyRootfs'] and not host['Privileged'] and not host['CapAdd'] and host['CapDrop'] == ['ALL']
            and host['SecurityOpt'] == ['no-new-privileges'] and host['RestartPolicy']['Name'] == 'no'
            and (host['Memory'], host['NanoCpus'], host['PidsLimit']) == (384 * 1024**2, 10**9, 64)
            and not any(host.get(key) for key in ('Devices', 'DeviceRequests', 'PortBindings', 'PublishAllPorts',
                                                  'VolumesFrom', 'Binds')), 'reviewed waiting sandbox differs')
    mounts = [(m['Type'], m['Source'], m['RW']) for m in row['Mounts'] if m['Destination'] == TRANSPORT_GATE_MOUNT]
    require(mounts == [('bind', str(gate), False)], 'reviewed marker mount differs')
    net = inspect('network', c['network_id'])
    require((net['Id'], net['Name'], net['Driver'], net['Scope'], net['Internal'], net['EnableIPv4'], net['EnableIPv6'])
            == (c['network_id'], c['network_name'], 'bridge', 'local', True, True, False)
            and net['Options'].get(IPV4_GATEWAY_MODE) == 'isolated', 'reviewed isolated bridge differs')
    members = net['Containers']
    require(set(members) == {cid, relay['container_id']}, 'reviewed bridge inventory differs')
    relay_member = members[relay['container_id']]
    require((relay_member['EndpointID'], relay_member['IPv4Address'], relay_member['IPv6Address']) ==
            (relay['endpoint_id'], str(ingress), ''), 'reviewed relay bridge endpoint differs')
    endpoints = row['NetworkSettings']['Networks']
    candidate = endpoints[c['network_name']]
    peer = address(candidate['IPAddress'])
    require(set(endpoints) == {c['network_name']} and host['NetworkMode'] == c['network_id']
            and candidate['NetworkID'] == c['network_id'] and peer in ingress.network and peer != ingress.ip,
            'reviewed waiting endpoint differs')
    endpoint = _digest(candidate['EndpointID'])
    require((members[cid]['EndpointID'], members[cid]['IPv4Address'], members[cid]['IPv6Address']) ==
            (endpoint, f'{peer}/{ingress.network.prefixlen}', ''), 'candidate bridge membership differs')
    require(state['Running'] and state['Status'] == 'running' and row['RestartCount'] == 0
            and type(state['Pid']) is int and state['Pid'] > 1, 'candidate is not waiting on the live bridge')
    return state['Pid'], state['StartedAt'], endpoint, str(peer)


def executor_evidence(fd, name):
    nofollow = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(name, nofollow, dir_fd=fd), 'rb') as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600
                and info.st_nlink == 1 and info.st_uid == EXECUTOR and info.st_size <= 16384,
                'bounded recovery executor evidence required')
        raw = stream.read(16385)
    require(len(raw) <= 16384, 'bounded recovery executor evidence required')
    return raw


def issued_candidate(fd, c, step):
    require_issued(fd, c, Path(c['directory']), step, read=executor_evidence)
    name = 'native-container-' + step
    issued = _json(executor_evidence(fd, name + '-issued.json'))
    require(issued == {'name': name, 'image_id': c['image_id'], 'network_id': c['network_id'],
                       'step_plan_sha256': step, 'request_sha256': _digest(c['inputs']['request'])},
            'issued container receipt differs')
    created = _json(executor_evidence(fd, name + '-created.json'))
    require(set(created) == {'container_id'}, 'created container receipt differs')
    return _digest(created['container_id'])


def publish(fd, name, data):
    staged = '.' + name + '.staged'
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    with os.fdopen(os.open(staged, flags, 0o444, dir_fd=fd), 'wb') as stream:
        os.fchmod(stream.fileno(), 0o444)
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    os.link(staged, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
    os.unlink(staged, dir_fd=fd)
    os.fsync(fd)


@contextmanager
def namespace_gate(gate, flags):
    fd = os.open(gate, flags)
    try:
        yield fd
    finally:
        os.close(fd)


def in_window(plan):
    require(plan['not_before'] <= time.time() < plan['expires_at'], 'reviewed transport window expired')


def execute(plan, token, plan_sha):
    require(platform.system() == 'Linux' and os.geteuid() == 0, 'reviewed Linux root transport executor required')
    ingress, routes = inputs(plan)
    c, step = plan['container'], plan['step_plan_sha256']
    require(len(token) == 32 and sha256(token).hexdigest() == c['transport_gate']['marker_sha256'],
            'reviewed readiness marker differs')
    in_window(plan)
    gate = transport_gate_directory(c['transport_gate'])
    check_relay(plan['relay'])
    name = 'native-container-' + step
    path = absolute(c['directory'])
    require(path.resolve(strict=True) == path, 'canonical operation directory required')
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    dir_fd = os.open(path, flags)
    try:
        info = os.fstat(dir_fd)
        require(info.st_uid == EXECUTOR and stat.S_IMODE(info.st_mode) == 0o700, 'recovery operation owner differs')
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            in_window(plan)
            ids = docker(['ps', '--no-trunc', '-q', '--filter', 'name=^/' + name + '$']).splitlines()
            if ids:
                cid, = ids
                require(_digest(cid) == issued_candidate(dir_fd, c, step), 'running container is not the issued candidate')
                break
            time.sleep(.08)
        else:
            raise BoundaryError('reviewed recovery container did not start')
        first = check_candidate(plan, cid, name, gate, ingress)
        pid, started, endpoint, peer = first
        parent = canonical_rules(command('/usr/sbin/iptables-save'))
        with open(f'/proc/{pid}/ns/net', 'rb') as namespace:
            ns = os.fstat(namespace.fileno())
            parent_ns = os.stat('/proc/self/ns/net')
            require((ns.st_dev, ns.st_ino) != (parent_ns.st_dev, parent_ns.st_ino), 'host namespace refused')
            with namespace_gate(gate, flags) as gate_fd:
                gate_info = os.fstat(gate_fd)
                require(gate_info.st_uid == 0 and stat.S_IMODE(gate_info.st_mode) == 0o755
                        and not os.listdir(gate_fd), 'root-owned empty marker directory required')
                installed = configure(namespace.fileno(), peer, str(ingress.ip), routes)
                again = os.stat(f'/proc/{pid}/ns/net')
                require((again.st_dev, again.st_ino) == (ns.st_dev, ns.st_ino)
                        and check_candidate(plan, cid, name, gate, ingress) == first, 'candidate changed during installation')
                check_relay(plan['relay'])
                require(issued_candidate(dir_fd, c, step) == cid, 'coordinator issue changed')
                require(canonical_rules(command('/usr/sbin/iptables-save')) == parent, 'host rules changed')
                in_window(plan)
                current = transport_gate_directory(c['transport_gate']).stat()
                require((current.st_dev, current.st_ino) == (gate_info.st_dev, gate_info.st_ino), 'marker mount changed')
                report = dict(step=step, command=c['command'], container_id=cid, pid=pid,
                              namespace_inode=ns.st_ino, namespace_device=ns.st_dev, started_at=started,
                              endpoint=endpoint, rules_sha256=installed, transport_plan_sha256=plan_sha,
                              ports=sorted({port for _, port in routes}), relay_user=plan['relay']['user'],
                              root_rules_unchanged=True)
                publish(gate_fd, 'transport.json', _encoded(report))
                publish(gate_fd, 'ready', token)
                return report
    finally:
        os.close(dir_fd)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--plan', required=True, type=Path)
    parser.add_argument('--reviewed-sha256', required=True)
    parser.add_argument('--execute', action='store_true')
    parser.add_argument('--marker-file', type=Path)
    args = parser.parse_args()
    try:
        require(bool(args.marker_file) == args.execute, 'marker file is used only by the approved execute entry')
        plan = reviewed(args.plan, args.reviewed_sha256)
        if args.execute:
            receipt = execute(plan, private_bytes(args.marker_file, 32), args.reviewed_sha256)
            print(_encoded(receipt).decode())
        else:
            inputs(plan)
            print('{"status":"plan_verified","execution_authorized":false}')
        return 0
    except (OSError, ValueError, KeyError, TypeError, StopIteration, BoundaryError, subprocess.SubprocessError):
        print('{"status":"unavailable","execution_authorized":false}')
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
