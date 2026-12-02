"""Exercise the launched CLI and its reviewed network in one isolated hosted container."""
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import os
import re
import shlex
import subprocess
import sys
import time

from ci_transport_peers import BACKEND_CODE, CLIENT_CODE, PORTS, RELAY_CODE, prepare_fixture, stable_rules
from native_recovery_container import (
    NATIVE, TRANSPORT_GATE_MOUNT, TRANSPORT_GATE_PLAN, TRANSPORT_GATE_ROOT, create_args,
    runtime_command, transport_gate_directory, transport_hosts,
)

BASE = 'docker.io/library/eclipse-temurin:17-jre-jammy@sha256:b3054a20e1a851574cdb1692dd0db5310c647e62214a2a7abecbec1b9e3ae8f1'
PEER_IMAGE = 'docker.io/library/python@sha256:a61cbd76a882645de7f91423329fe43a67eed60d7da24f9e5331414bb3618b20'
CANDIDATE, RELAY, BACKEND = '192.0.2.6', '192.0.2.3', '198.51.100.3'
ORIGINS = dict.fromkeys((8081, 9876, 10911), '203.0.113.10') | {3306: '203.0.113.20', 27017: '203.0.113.30'}
HOSTS = {'mysql.original.test': ORIGINS[3306], 'mongo.original.test': ORIGINS[27017]}
LABEL = 'codex.f07.bound-fixture'
PRESERVED = 'GITHUB_ACTIONS,GITHUB_REPOSITORY,GITHUB_REF,RUNNER_ENVIRONMENT,RUNNER_OS,RUNNER_ARCH'
MODE = 'com.docker.network.bridge.gateway_mode_ipv4'


def guard():
    assert os.environ.get('GITHUB_ACTIONS') == 'true' and os.environ.get('GITHUB_REPOSITORY') == 'FangcunMount/infra'
    assert os.environ.get('GITHUB_REF') == 'refs/heads/codex/f07-b02-path-bound-20261202'
    assert (os.environ.get('RUNNER_ENVIRONMENT'), os.environ.get('RUNNER_OS'), os.environ.get('RUNNER_ARCH')) == (
        'github-hosted', 'Linux', 'X64')
    assert not any(key in os.environ for key in ('DOCKER_HOST', 'DOCKER_CONTEXT'))


def run(*args, source=None, check=True, timeout=12, fds=()):
    result = subprocess.run(args, text=True, input=source, capture_output=True, timeout=timeout, pass_fds=fds)
    if check and result.returncode:
        raise RuntimeError(f"{args[0]} {args[1]} failed ({result.returncode}): {result.stderr[-1500:]}")
    return result


def docker(*args, **kw):
    return run('/usr/bin/docker', *args, **kw).stdout.strip()


def inspect(kind, name):
    row, = json.loads(docker(kind, 'inspect', name))
    return row


def named(row, name, label, identity):
    assert row['Id'] == identity and row['Name'].removeprefix('/') == name
    labels = row['Labels'] if 'Labels' in row else row['Config']['Labels']
    assert labels[label]


def proof_bytes(value):
    return (json.dumps(value, sort_keys=True, separators=(',', ':')) + '\n').encode()


def fixed_publication(directory, filename, payload):
    staged = directory / ('.' + filename + '.staged')
    with os.fdopen(os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o444), 'wb') as stream:
        stream.write(payload)
        stream.flush()
        os.fsync(stream.fileno())
    os.link(staged, directory / filename)
    staged.unlink()
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def rule_specs():
    nat, filtr = [], []
    for port, original in ORIGINS.items():
        base = ['-p', 'tcp', '--dport', str(port)]
        nat.append(['-d', original + '/32', *base, '-j', 'DNAT', '--to-destination', f'{RELAY}:{port}'])
        filtr.append(['-d', RELAY + '/32', *base, '-m', 'conntrack', '--ctstate', 'DNAT',
                      '--ctorigdst', original, '--ctorigdstport', str(port), '-j', 'ACCEPT'])
    return {'nat': nat, 'filter': [*filtr, ['-j', 'REJECT']]}


def root_install(path, expected):
    guard()
    assert os.geteuid() == 0 and re.fullmatch('[a-f0-9]{64}', expected)
    raw = Path(path).read_bytes()
    assert 0 < len(raw) <= 20000 and sha256(raw).hexdigest() == expected
    request = json.loads(raw)
    plan, cid, pid = (request[key] for key in ('plan', 'container_id', 'pid'))
    assert plan['schema'] == TRANSPORT_GATE_PLAN and plan['transport_gate']['hosts'] == HOSTS
    trusted = transport_gate_directory(plan['transport_gate'])
    marker = bytes.fromhex(request['marker'])
    assert len(marker) == 32 and sha256(marker).hexdigest() == plan['transport_gate']['marker_sha256']

    def identity():
        current = inspect('container', cid)
        named(current, request['name'], LABEL, cid)
        s, props, config = map(current.__getitem__, ('State', 'HostConfig', 'Config'))
        assert s['Running'] and s['Pid'] == pid and s['StartedAt'] == request['started_at']
        assert current['Image'] == plan['image_id'] and config['User'] == '3000:3000'
        assert (config['Entrypoint'], config['Cmd']) == (['/bin/sh'], runtime_command(plan, ['version'])[1:])
        assert sorted(props['ExtraHosts']) == transport_hosts(plan['transport_gate'])
        assert not props['Privileged'] and props['CapDrop'] == ['ALL'] and not props['PortBindings']
        assert [m['Source'] for m in current['Mounts']
                if m['Destination'] == TRANSPORT_GATE_MOUNT and not m['RW']] == [str(trusted)]
        network = inspect('network', plan['network_id'])
        assert network['Id'] == plan['network_id'] and network['Internal'] and not network['EnableIPv6']
        assert network['Options'][MODE] == 'isolated'
        assert set(network['Containers']) == {cid, request['relay_id']}
        members = network['Containers']
        for item, address in ((cid,CANDIDATE),(request['relay_id'],RELAY)):
            assert members[item]['IPv4Address'] == address + '/28'
            assert members[item]['EndpointID'] == request['endpoints'][item]
        return current

    identity()
    with open(f'/proc/{pid}/ns/net', 'rb') as handle:
        fd = handle.fileno()
        pin = os.fstat(fd)
        assert (pin.st_dev, pin.st_ino) == tuple(request['namespace'])
        assert pin.st_ino != os.stat('/proc/self/ns/net').st_ino

        def scoped(*args, **kw):
            return run('/usr/bin/nsenter', '--net=/proc/self/fd/' + str(fd), *args, fds=(fd,), **kw).stdout

        initial = stable_rules(scoped('/usr/sbin/iptables-save'))
        assert 'F07_GATE' not in initial
        assert not json.loads(scoped('/usr/sbin/ip', '-j', '-4', 'route', 'show', 'default'))
        links = json.loads(scoped('/usr/sbin/ip', '-j', '-4', 'address', 'show'))
        interface, = [link['ifname'] for link in links
                     if any(item['local'] == CANDIDATE for item in link.get('addr_info',()))]
        assert re.fullmatch('[a-zA-Z0-9]+', interface)
        parent = stable_rules(run('/usr/sbin/iptables-save').stdout)
        routes = '\n'.join(f'route add {dest}/32 via {RELAY} dev {interface}' for dest in sorted(set(ORIGINS.values())))
        scoped('/usr/sbin/ip', '-4', '-batch', '-', source=routes + '\n')
        batch = []
        rules = rule_specs()
        for table, entries in rules.items():
            batch.extend((f'*{table}', ':F07_GATE - [0:0]', '-I OUTPUT 1 -j F07_GATE'))
            batch.extend('-A F07_GATE ' + shlex.join(rule) for rule in entries)
            batch.append('COMMIT')
        scoped('/usr/sbin/iptables-restore', '--noflush', source='\n'.join(batch) + '\n')
        normalized = stable_rules(scoped('/usr/sbin/iptables-save'))
        assert stable_rules(run('/usr/sbin/iptables-save').stdout) == parent
        for table, entries in rules.items():
            reply = scoped('/usr/sbin/iptables', '-t', table, '-S', 'OUTPUT').splitlines()
            assert [line for line in reply if line.startswith('-A OUTPUT ')][0] == '-A OUTPUT -j F07_GATE'
            checked = scoped('/usr/sbin/iptables', '-t', table, '-S', 'F07_GATE').splitlines()
            assert sum(line.startswith('-A F07_GATE ') for line in checked) == len(entries)
            for rule in entries:
                scoped('/usr/sbin/iptables', '-t', table, '-C', 'F07_GATE', *rule)
        for dest in sorted(set(ORIGINS.values())):
            actual, = json.loads(scoped('/usr/sbin/ip', '-j', '-4', 'route', 'get', dest))
            assert actual['gateway'] == RELAY and actual['dev'] == interface and actual['prefsrc'] == CANDIDATE
        assert not json.loads(scoped('/usr/sbin/ip','-j','-4','route','show','default'))
        # Use the candidate network namespace with the same unprivileged UID.
        # Original-name lookup is separately exercised inside the candidate.
        fixture = request['fixture']
        code = CLIENT_CODE.replace('/fixture/', fixture + '/')
        code = code.replace('socket.create_connection((address,port),2)',
            'socket.create_connection(({"mysql.original.test":"203.0.113.20","mongo.original.test":"203.0.113.30"}.get(address,address),port),2)')
        code = '\n'.join(line for line in code.splitlines() if not line.startswith('assert socket.gethostbyname('))
        observed = json.loads(scoped('/usr/bin/setpriv', '--reuid=3000', '--regid=3000', '--clear-groups',
                                      '--bounding-set=-all', '--no-new-privs',
                                      '/usr/bin/python3', '-B', '-c', code, 'after'))
        for name, address in HOSTS.items():
            answers = docker('exec', cid, '/usr/bin/getent', 'ahostsv4', name).splitlines()
            assert {line.split()[0] for line in answers} == {address}
        current = identity()
        assert current['State']['Pid'] == pid
        again = os.stat(f'/proc/{pid}/ns/net')
        assert (again.st_dev, again.st_ino) == (pin.st_dev, pin.st_ino)
        assert normalized == stable_rules(scoped('/usr/sbin/iptables-save'))
        receipt = dict(container_id=cid, pid=pid, namespace_inode=pin.st_ino, endpoint=request['endpoints'][cid],
                       rules_sha256=sha256(normalized.encode()).hexdigest(), observed=observed,
                       candidate_dns_matches=True, root_network_unchanged=True)
        fixed_publication(trusted, 'transport.json', proof_bytes(receipt))
        fixed_publication(trusted, 'ready', marker)
        print(json.dumps(receipt))


def run_fixture(binary):
    guard()
    assert os.geteuid() != 0 and binary.parent == Path(os.environ['RUNNER_TEMP']).resolve(strict=True)
    binary.chmod(0o555)
    digest = sha256(binary.read_bytes()).hexdigest()
    for image in (BASE,PEER_IMAGE):
        docker('pull','--platform','linux/amd64',image,timeout=150)
    base = inspect('image', BASE)['Id']
    peers = inspect('image', PEER_IMAGE)['Id']
    prefix = 'f07-b02-' + os.environ['GITHUB_RUN_ID']
    assert re.fullmatch(r'f07-b02-\d+',prefix)
    label = (f'{LABEL}={prefix}',)
    resources, networks = [], []
    gates = []
    before = docker('ps','-aq','--no-trunc').splitlines()
    assert not TRANSPORT_GATE_ROOT.exists()
    run('/usr/bin/sudo','-n','mkdir','-m','0755',str(TRANSPORT_GATE_ROOT))
    try:
        with TemporaryDirectory(prefix=prefix+'-', dir='/tmp') as raw:
            scratch = Path(raw)
            scratch.chmod(0o755)
            fixture = scratch / 'fixture'
            fixture.mkdir(mode=0o755)
            fixture.chmod(0o755)
            prepare_fixture(fixture)

            def bridge(role, addr, isolated=False):
                args = ('--opt', MODE+'=isolated') if isolated else ()
                name = prefix+'-'+role
                identity = docker('network','create','--driver','bridge','--internal','--ipv6=false',
                                  '--subnet',addr,'--label',*label,*args,name)
                networks.append((name,identity))
                return name,identity

            front_name, front = bridge('candidate','192.0.2.0/28',True)
            _, back = bridge('backend','198.51.100.0/28')
            limits = ('--read-only','--user','3000:3000','--cap-drop','ALL','--security-opt','no-new-privileges')
            back_name, relay_name = prefix+'-peer',prefix+'-relay'
            server = docker('run','-d','--pull','never','--name',back_name,'--label',*label,
                            '--network',back,'--ip',BACKEND,*limits,
                            '--mount',f'type=bind,src={fixture},dst=/fixture,readonly',
                            peers,'python3','-B','-c',BACKEND_CODE)
            resources.append((back_name,server))
            relay = docker('create','--pull','never','--name',relay_name,'--label',*label,
                           '--network',front,'--ip',RELAY,*limits,peers,'python3','-B','-c',RELAY_CODE)
            resources.append((relay_name,relay))
            docker('network','connect',back,relay)
            docker('start',relay)
            for cid in (server, relay):
                for _ in range(30):
                    if 'ports-ready' in docker('logs',cid):
                        break
                    assert inspect('container',cid)['State']['Running']
                    time.sleep(.1)
                else:
                    raise RuntimeError('synthetic peer did not start')

            outcomes = {}
            for mode in ('drift', 'valid'):
                marker = os.urandom(32)
                gate_id = sha256(marker).hexdigest()[:32]
                gate = TRANSPORT_GATE_ROOT / gate_id
                run('/usr/bin/sudo','-n','mkdir','-m','0755',str(gate))
                gates.append(gate)
                step_sha = sha256(os.urandom(32)).hexdigest()
                name = 'native-container-' + step_sha
                plan = {'schema':TRANSPORT_GATE_PLAN,'network_id':front,'network_name':front_name,'host':'fixture-linux',
                        'image_id':base,'transport_gate':{'id':gate_id,'hosts':HOSTS,'marker_sha256':sha256(marker).hexdigest()}}
                cmd = create_args(plan,name,['version'],[(str(gate),TRANSPORT_GATE_MOUNT,False),(str(binary),NATIVE,False)])
                cid = docker(*cmd[:1],'--label',*label,'--ip',CANDIDATE,*cmd[1:])
                resources.append((name,cid))
                docker('start',cid)
                row = inspect('container',cid)
                assert row['State']['Running'] and not docker('logs',cid)
                pid = row['State']['Pid']
                ns = run('/usr/bin/sudo','-n','/usr/bin/stat','-Lc','%d %i',f'/proc/{pid}/ns/net').stdout
                device,inode = map(int,ns.split())
                if mode == 'drift':
                    inode += 1
                members = inspect('network',front)['Containers']
                request = dict(plan=plan,name=name,container_id=cid,pid=pid,relay_id=relay,
                               started_at=row['State']['StartedAt'],namespace=[device,inode],marker=marker.hex(),
                               endpoints={key:members[key]['EndpointID'] for key in (cid,relay)},fixture=str(fixture))
                path = scratch / (mode+'.json')
                raw = proof_bytes(request)
                path.write_bytes(raw)
                path.chmod(0o600)
                command = run('/usr/bin/sudo','-n','--preserve-env='+PRESERVED,'/usr/bin/python3','-B',
                              str(Path(__file__).resolve()),'--install',str(path),sha256(raw).hexdigest(),check=False)
                terminal = int(docker('wait',cid,timeout=15))
                output = run('/usr/bin/docker','logs',cid)
                if mode == 'drift':
                    assert command.returncode and terminal == 78 and not output.stdout and not list(gate.iterdir())
                    outcomes[mode] = dict(exit=terminal,gate_empty=True)
                else:
                    if command.returncode or terminal:
                        raise RuntimeError(f'bound CLI failed {terminal}: {command.stderr[-2400:]} {output.stderr[-600:]}')
                    setup = json.loads(command.stdout)
                    assert proof_bytes(setup) == (gate/'transport.json').read_bytes() and (gate/'ready').read_bytes() == marker
                    version = json.loads(output.stdout)
                    assert version['source_sha'] == os.environ['GITHUB_SHA'] and version['binary_sha256'] == digest
                    outcomes[mode] = dict(exit=terminal,transport=setup,version=version)
                named(inspect('container',cid),name,LABEL,cid)
                docker('container','rm',cid)
                resources.remove((name,cid))
    finally:
        for name,cid in reversed(resources):
            named(inspect('container',cid),name,LABEL,cid)
            docker('container','rm','-f',cid)
        for name,nid in reversed(networks):
            named(inspect('network',nid),name,LABEL,nid)
            docker('network','rm',nid)
        for gate in gates:
            for child in gate.iterdir():
                assert child.name in {'ready','transport.json','.ready.staged','.transport.json.staged'}
                run('/usr/bin/sudo','-n','unlink',str(child))
            run('/usr/bin/sudo','-n','rmdir',str(gate))
        run('/usr/bin/sudo','-n','rmdir',str(TRANSPORT_GATE_ROOT))
    assert sorted(before) == sorted(docker('ps','-aq','--no-trunc').splitlines())
    print(json.dumps(dict(outcomes=outcomes,temporary_resources_removed=True,
                          command='version', synthetic_transport_only=True),indent=2))


if __name__ == '__main__':
    if sys.argv[1] == '--install':
        root_install(sys.argv[2],sys.argv[3])
    else:
        run_fixture(Path(sys.argv[1]).resolve(strict=True))
