"""Read and verify a single established IPv4 path through the named R03 relay."""
import argparse
from datetime import datetime, timezone
from hashlib import sha256
from ipaddress import IPv4Address
import json
from pathlib import Path
import re
import subprocess

HOLD_SECONDS = 15
EMPTY_TCP = {'accepted': [], 'outgoing': [], 'unexpected_ipv4': 0, 'unexpected_ipv6': 0}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def load(path):
    return json.loads(path.read_bytes())


def endpoint(value):
    ip, port = value.split(':')
    return str(IPv4Address(bytes.fromhex(ip)[::-1])), int(port, 16)


def established_rows(table):
    lines = table.splitlines()
    require(bool(lines), 'empty Linux TCP table')
    header = lines[0].split()[:4]
    require(len(header) == 4 and header[:2] == ['sl', 'local_address']
            and header[2] in ('rem_address', 'remote_address')
            and header[3] == 'st', 'unrecognized Linux TCP table')
    rows = []
    for line in lines[1:]:
        fields = line.split()
        if not fields:
            continue
        require(len(fields) >= 4 and re.fullmatch('[0-9A-F]{2}', fields[3]),
                'invalid Linux TCP row')
        if fields[3] == '01':
            rows.append((fields[1], fields[2]))
    return rows


def relay_sockets(tcp4, tcp6, ingress, egress, port):
    rows = [{'local': list(endpoint(local)), 'remote': list(endpoint(remote))}
            for local, remote in established_rows(tcp4)]
    accepted = [row for row in rows if row['local'] == [ingress, port]]
    outgoing = [row for row in rows if row['local'][0] == egress]
    return {'accepted': accepted, 'outgoing': outgoing,
            'unexpected_ipv4': len(rows) - len(accepted) - len(outgoing),
            'unexpected_ipv6': len(established_rows(tcp6))}


def binding(plan):
    require(plan['port'] == 8081, 'expected the existing Broker TLS port')
    require(all(re.fullmatch('[a-f0-9]{64}', plan[key]) for key in ('ca_sha256', 'peer_sha256')),
            'expected reviewed CA and server certificate digests')
    relay = plan['relay']
    require(re.fullmatch('[a-f0-9]{64}', relay['id'])
            and re.fullmatch('sha256:[a-f0-9]{64}', relay['image']), 'relay identity is not immutable')
    for side in ('ingress', 'egress'):
        entry = relay[side]
        require(re.fullmatch('[a-f0-9]{64}', entry['network_id'])
                and re.fullmatch('[a-f0-9]{64}', entry['endpoint_id']), 'missing relay network or endpoint identity')
        IPv4Address(entry['address'])
    require(relay['ingress']['network_id'] != relay['egress']['network_id'], 'relays need distinct network sides')
    addresses = [relay['ingress']['address'], relay['egress']['address'],
                 plan['candidate_ipv4'], plan['broker_ipv4']]
    require(len(set(map(IPv4Address, addresses))) == 4, 'the four IPv4 endpoints must be distinct')
    return relay


def inspect_container(container_id):
    require(re.fullmatch('[a-f0-9]{64}', container_id), 'invalid container ID')
    result = subprocess.check_output(
        ['/usr/bin/docker', '--host', 'unix:///var/run/docker.sock',
         'inspect', '--type', 'container', container_id],
        timeout=2, stderr=subprocess.DEVNULL,
        env={'PATH': '/usr/bin:/bin', 'LANG': 'C'},
    )
    [item] = json.loads(result)
    return item


def read_inspect(relay):
    item = inspect_container(relay['id'])
    state = item['State']
    require(item['Id'] == relay['id'] and item['Image'] == relay['image'] and state['Running']
            and state['Pid'] > 0 and not item['HostConfig']['PortBindings'], 'relay identity or exposure changed')
    observed = {
        entry['NetworkID']: {'network_id': entry['NetworkID'], 'endpoint_id': entry['EndpointID'],
                             'address': entry['IPAddress']}
        for entry in item['NetworkSettings']['Networks'].values()
    }
    require(observed == {relay[key]['network_id']: relay[key] for key in ('ingress', 'egress')},
            'relay network binding changed')
    pid = state['Pid']
    namespace = Path(f'/proc/{pid}/ns/net').stat().st_ino
    return {'id': item['Id'], 'image': item['Image'], 'started_at': state['StartedAt'],
            'pid': pid, 'netns_inode': namespace, 'networks': observed}


def collect(plan, plan_sha):
    relay = binding(plan)
    identity = read_inspect(relay)
    directory = Path(f"/proc/{identity['pid']}/net")
    sources = {name: (directory / name).read_bytes() for name in ('tcp', 'tcp6')}
    matched = relay_sockets(sources['tcp'].decode('ascii'), sources['tcp6'].decode('ascii'),
                            relay['ingress']['address'], relay['egress']['address'], plan['port'])
    require(read_inspect(relay) == identity, 'relay or network namespace changed during capture')
    return {'observed_at': datetime.now(timezone.utc).isoformat(), 'plan_sha256': plan_sha,
            'relay_identity': identity, 'tcp': matched, 'read_only': True,
            'socket_table_sha256': {name: sha256(raw).hexdigest() for name, raw in sources.items()}}


def verify(plan, plan_sha, before, during, client):
    relay = binding(plan)
    require(all(row['read_only'] is True and row['plan_sha256'] == plan_sha for row in (before, during, client)),
            'path evidence is not bound to the same plan')
    require(before['relay_identity'] == during['relay_identity'], 'relay or network namespace changed')
    runtime = during['relay_identity']
    require(runtime['id'] == relay['id'] and runtime['image'] == relay['image']
            and runtime['networks'] == {relay[key]['network_id']: relay[key] for key in ('ingress', 'egress')},
            'observed relay differs from the reviewed plan')
    stamps = [datetime.fromisoformat(row['observed_at'].replace('Z', '+00:00')) for row in (before, client, during)]
    require(stamps[0] <= stamps[1] <= stamps[2], 'socket proof chronology invalid')
    require((stamps[2] - stamps[1]).total_seconds() <= HOLD_SECONDS, 'socket capture is outside the TLS hold time')
    require(before['tcp'] == EMPTY_TCP, 'relay already has live connections')
    port = plan['port']
    local, remote = client['local'], client['remote']
    require(client['application_bytes'] == 0 and client['tls_verified'] is True and client['alpn'] == 'h2'
            and client['protocol'] in ('TLSv1.2', 'TLSv1.3')
            and client['peer_sha256'] == plan['peer_sha256'] and local[0] == plan['candidate_ipv4']
            and type(local[1]) is int and 0 < local[1] <= 65535
            and remote == [relay['ingress']['address'], port], 'client transport differs from the reviewed TLS path')
    require(during['tcp']['accepted'] == [{'local': remote, 'remote': local}],
            'candidate was not the unique accepted connection')
    require(during['tcp']['unexpected_ipv4'] == 0 and during['tcp']['unexpected_ipv6'] == 0,
            'relay has an additional established TCP connection')
    outgoing = during['tcp']['outgoing']
    require(len(outgoing) == 1 and outgoing[0]['local'][0] == relay['egress']['address']
            and outgoing[0]['remote'] == [plan['broker_ipv4'], port], 'relay did not use the unique reviewed Broker backend')
    return {'verified': True, 'plan_sha256': plan_sha, 'observed_at': stamps[2].isoformat(),
            'accepted': during['tcp']['accepted'][0], 'forwarded': outgoing[0],
            'relay_identity': runtime, 'tls_protocol': client['protocol'], 'application_bytes': 0,
            'purpose': 'r03-8081-socket-path-evidence'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('plan', type=Path)
    parser.add_argument('reviewed_sha256')
    parser.add_argument('--verify', nargs=3, metavar=('BEFORE', 'DURING', 'CLIENT'), type=Path)
    args = parser.parse_args()
    try:
        raw = args.plan.read_bytes()
        actual = sha256(raw).hexdigest()
        require(actual == args.reviewed_sha256, 'reviewed plan digest differs')
        plan = json.loads(raw)
        if args.verify:
            report = verify(plan, actual, *map(load, args.verify))
        else:
            report = collect(plan, actual)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        parser.exit(1, f'Relay path evidence refused: {error}\n')
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()
