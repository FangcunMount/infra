"""Own a routed recovery container and real Broker/SQL peers on hosted Linux."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
import ipaddress
import json
import os
import re
import shlex
import subprocess
import sys
import time

from ci_coordinated_recovery import (
    CoordinatedRecovery, RECOVERY_BROKER_IP, RECOVERY_MONGO_HOST,
    RECOVERY_MYSQL_HOST, RECOVERY_NAMESERVER_HOST,
)
from final_image_candidate import ci_guard
from native_recovery_container import (
    TRANSPORT_GATE_MOUNT, TRANSPORT_GATE_PLAN, TRANSPORT_GATE_ROOT, runtime_command,
    transport_gate_directory, transport_hosts,
)
from start_boundary import _digest, _encoded

ENV = 'GITHUB_ACTIONS,GITHUB_REPOSITORY,GITHUB_REF,RUNNER_ENVIRONMENT,RUNNER_OS,RUNNER_ARCH'
AI_REF = 'refs/heads/codex/f07-b02-ai-original-routed-20261202'
QS_REF = 'refs/heads/codex/f07-b02-qs-original-routed-20261202'
DATABASES = {'mysql': ('3306', RECOVERY_MYSQL_HOST), 'mongo': ('27017', RECOVERY_MONGO_HOST)}
LABEL = 'codex.f07.routed-project'
RELAY = '192.0.2.3'
PEERS = 'docker.io/library/python@sha256:a61cbd76a882645de7f91423329fe43a67eed60d7da24f9e5331414bb3618b20'
RELAY_CODE = """
from socketserver import BaseRequestHandler, ThreadingTCPServer
from threading import Thread
import json, select, socket, sys, time
targets=json.loads(sys.argv[1])
class Relay(BaseRequestHandler):
    def handle(self):
        port=self.server.server_address[1]
        try:
            with socket.create_connection((targets[str(port)],port),3) as backend:
                peers={self.request:backend,backend:self.request}
                active=set(peers)
                while active:
                    readable=select.select(active,[],[],30)[0]
                    if not readable: return
                    for sock in readable:
                        raw=sock.recv(65536)
                        if raw: peers[sock].sendall(raw)
                        else:
                            active.remove(sock)
                            peers[sock].shutdown(socket.SHUT_WR)
        except OSError:
            return
servers=[]
for port in targets:
    server=ThreadingTCPServer(('192.0.2.3',int(port)),Relay)
    server.daemon_threads=True
    Thread(target=server.serve_forever,daemon=True).start()
    servers.append(server)
print('ready',flush=True)
time.sleep(1400)
"""


def guard():
    ci_guard(os.environ)
    assert os.environ.get('GITHUB_REPOSITORY') == 'FangcunMount/infra'
    ref = os.environ.get('GITHUB_REF')
    assert ref in (AI_REF, QS_REF)
    return ref


def cmd(*args, text=None, timeout=7, fds=()):
    p = subprocess.run(args, input=text, capture_output=True, text=True, timeout=timeout, pass_fds=fds)
    if p.returncode:
        raise RuntimeError(f'owned fixture command failed ({p.returncode}): {p.stderr[-1200:]}')
    return p.stdout.strip()


def docker(*args):
    return cmd('/usr/bin/docker', *args)


def inspect(kind, item):
    record, = json.loads(docker(kind, 'inspect', item))
    return record


def normalized(rules):
    return '\n'.join(re.sub(r'\[\d+:\d+\]', '[0:0]', line)
                     for line in rules.splitlines() if not line.startswith('#'))


def publish(path, data):
    staged=path.with_name('.'+path.name+'.staged')
    with os.fdopen(os.open(staged, os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW, 0o444), 'wb') as f:
        f.write(data); f.flush(); os.fsync(f.fileno())
    os.link(staged,path)
    staged.unlink()
    fd=os.open(path.parent,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def configure(fd, candidate, mapping):
    def scoped(*args, **kwargs):
        return cmd('/usr/bin/nsenter', '--net=/proc/self/fd/'+str(fd), *args, fds=(fd,), **kwargs)

    assert 'F07_GATE' not in normalized(scoped('/usr/sbin/iptables-save'))
    assert not json.loads(scoped('/usr/sbin/ip','-j','-4','route','show','default'))
    links=json.loads(scoped('/usr/sbin/ip','-j','-4','address','show'))
    iface,=[row['ifname'] for row in links if candidate in {item['local'] for item in row.get('addr_info',())}]
    assert re.fullmatch('[a-zA-Z0-9]+',iface)
    destinations=sorted(set(mapping.values()))
    scoped('/usr/sbin/ip','-4','-batch','-',text=''.join(f'route add {ip}/32 via {RELAY} dev {iface}\n' for ip in destinations))
    rules={'nat': [], 'filter': []}
    for port, ip in mapping.items():
        base=['-p','tcp','--dport',port]
        rules['nat'].append(['-d',ip+'/32',*base,'-j','DNAT','--to-destination',RELAY+':'+port])
        rules['filter'].append(['-d',RELAY+'/32',*base,'-m','conntrack','--ctstate','DNAT','--ctorigdst',ip,
                              '--ctorigdstport',port,'-j','ACCEPT'])
    rules['filter'].append(['-j','REJECT'])
    batch=[]
    for table, entries in rules.items():
        batch.extend((f'*{table}',':F07_GATE - [0:0]','-I OUTPUT 1 -j F07_GATE'))
        batch.extend('-A F07_GATE '+shlex.join(rule) for rule in entries)
        batch.append('COMMIT')
    scoped('/usr/sbin/iptables-restore','--noflush',text='\n'.join(batch)+'\n')
    for table, entries in rules.items():
        output=scoped('/usr/sbin/iptables','-t',table,'-S','OUTPUT').splitlines()
        assert [r for r in output if r.startswith('-A OUTPUT ')][0]=='-A OUTPUT -j F07_GATE'
        actual=scoped('/usr/sbin/iptables','-t',table,'-S','F07_GATE').splitlines()
        assert sum(r.startswith('-A F07_GATE ') for r in actual)==len(entries)
        for rule in entries:
            scoped('/usr/sbin/iptables','-t',table,'-C','F07_GATE',*rule)
    for address in destinations:
        route,=json.loads(scoped('/usr/sbin/ip','-j','-4','route','get',address))
        assert (route['gateway'],route['dev'],route['prefsrc'])==(RELAY,iface,candidate)
    assert not json.loads(scoped('/usr/sbin/ip','-j','-4','route','show','default'))
    return sha256(normalized(scoped('/usr/sbin/iptables-save')).encode()).hexdigest()


def release(spec):
    ref = guard()
    assert os.geteuid()==0
    assert spec['database'] == 'mysql' or (ref == QS_REF and spec['database'] == 'mongo')
    database_port, database_host = DATABASES[spec['database']]
    step=_digest(spec['step_sha'])
    command=spec['command']
    assert command in ('recover','resolve-notice','verify-resolution')
    name='native-container-'+step
    gate=transport_gate_directory(spec['transport_gate'])
    mapping=spec['mapping']
    assert len(mapping)==4 and {'9876','10911',database_port} < mapping.keys()
    assert not ({'3306', '27017'} - {database_port}) & mapping.keys()
    assert mapping['10911']==RECOVERY_BROKER_IP
    assert all(port==str(int(port)) and 1<=int(port)<=65535 for port in mapping)
    assert all(str(ipaddress.IPv4Address(ip))==ip and ip.startswith('172.31.80.') for ip in mapping.values())
    token=bytes.fromhex(spec['marker'])
    assert len(token)==32 and sha256(token).hexdigest()==spec['transport_gate']['marker_sha256']
    assert spec['transport_gate']['hosts']=={
        database_host:mapping[database_port], RECOVERY_NAMESERVER_HOST:mapping['9876']}
    deadline=time.monotonic()+25
    while time.monotonic()<deadline:
        matches=docker('ps','--no-trunc','-q','--filter','name=^/'+name+'$').splitlines()
        if matches:
            cid,=matches
            _digest(cid)
            break
        time.sleep(.08)
    else:
        raise RuntimeError('owned coordinated container never started')

    def identity():
        row=inspect('container',cid)
        assert row['Id']==cid and row['Name']=='/'+name and row['Image']==spec['image']
        assert row['Config']['Labels']['native.recovery.step']==step and row['Config']['User']=='3000:3000'
        host=row['HostConfig']
        plan={'schema':TRANSPORT_GATE_PLAN,'transport_gate':spec['transport_gate']}
        entrypoint,*prefix=runtime_command(plan,[command])
        assert row['Config']['Entrypoint']==[entrypoint] and row['Config']['Cmd'][:len(prefix)]==prefix
        assert host['ReadonlyRootfs'] and not host['Privileged'] and host['CapDrop']==['ALL'] and not host['PortBindings']
        assert sorted(host['ExtraHosts'])==transport_hosts(spec['transport_gate'])
        assert [(m['Source'],m['RW']) for m in row['Mounts'] if m['Destination']==TRANSPORT_GATE_MOUNT]==[(str(gate),False)]
        net=inspect('network',spec['network'])
        assert net['Labels'][LABEL]==spec['project'] and net['Internal'] and not net['EnableIPv6']
        assert net['Options']['com.docker.network.bridge.gateway_mode_ipv4']=='isolated'
        members=net['Containers']
        assert set(members)=={cid,spec['relay']}
        assert members[spec['relay']]['EndpointID']==spec['relay_endpoint']
        assert members[spec['relay']]['IPv4Address']==RELAY+'/28'
        endpoint,=row['NetworkSettings']['Networks'].values()
        assert endpoint['NetworkID']==spec['network'] and members[cid]['EndpointID']==endpoint['EndpointID']
        assert ipaddress.IPv4Address(endpoint['IPAddress']) in ipaddress.IPv4Network('192.0.2.0/28')
        state=row['State']
        assert state['Running'] and type(state['Pid']) is int and state['Pid']>1
        return state['Pid'],state['StartedAt'],endpoint['EndpointID'],endpoint['IPAddress']

    first=identity()
    pid=first[0]
    parent=normalized(cmd('/usr/sbin/iptables-save'))
    with open(f'/proc/{pid}/ns/net','rb') as namespace:
        ns=os.fstat(namespace.fileno())
        assert ns.st_ino!=os.stat('/proc/self/ns/net').st_ino
        digest=configure(namespace.fileno(),first[3],mapping)
        again=os.stat(f'/proc/{pid}/ns/net')
        assert (again.st_dev,again.st_ino)==(ns.st_dev,ns.st_ino) and identity()==first
        assert parent==normalized(cmd('/usr/sbin/iptables-save'))
        report=dict(step=step,command=command,container_id=cid,pid=pid,namespace_inode=ns.st_ino,
                    started_at=first[1],namespace_device=ns.st_dev,
                    endpoint=first[2],rules_sha256=digest,ports=sorted(map(int,mapping)),root_rules_unchanged=True,
                    database=spec['database'])
        publish(gate/'transport.json',_encoded(report))
        publish(gate/'ready',token)
    print(json.dumps(report))


class RoutedRecovery(CoordinatedRecovery):
    container_plan_schema=TRANSPORT_GATE_PLAN

    def __init__(self, root, repo, broker, project, image, proof, run, grpc_port, *, owner='ai.mysql'):
        ref = guard()
        assert (ref == AI_REF and owner == 'ai.mysql') or (ref == QS_REF and owner in ('qs.mysql', 'qs.mongo'))
        include_mongo = ref == QS_REF
        self.database = owner.split('.')[1]
        database_port, database_host = DATABASES[self.database]
        super().__init__(root,repo,broker,project,image,proof,run,mongo=include_mongo)
        self.project=project
        net=inspect('network',self.network)
        addresses={}
        for member in net['Containers']:
            row=inspect('container',member)
            role=row['Config']['Labels']['com.docker.compose.service']
            addresses[role]=net['Containers'][member]['IPv4Address'].split('/')[0]
        services = {'broker', 'mysql', 'nameserver'} | ({'mongo'} if include_mongo else set())
        assert set(addresses) == services and addresses['broker'] == RECOVERY_BROKER_IP
        assert grpc_port not in (9876, 10911, 3306, 27017)
        self.mapping = {str(grpc_port): addresses['broker'], '9876': addresses['nameserver'],
                        '10911': addresses['broker'], database_port: addresses[self.database]}
        self.hosts = {database_host: addresses[self.database], RECOVERY_NAMESERVER_HOST: addresses['nameserver']}
        backend=self.network
        self.name=project+'-routed'
        self.network=self.relay=None
        self.gates={}
        self.gate_root=False
        self.relay_name=project+'-routed-relay'
        try:
            run(['docker','pull','--platform','linux/amd64',PEERS],timeout=150)
            pinned=inspect('image',PEERS)['Id']
            assert not TRANSPORT_GATE_ROOT.exists()
            cmd('/usr/bin/sudo','-n','mkdir','-m','0755',str(TRANSPORT_GATE_ROOT))
            self.gate_root=True
            self.network=_digest(docker('network','create','--driver','bridge','--internal','--ipv6=false',
                '--subnet','192.0.2.0/28','--opt','com.docker.network.bridge.gateway_mode_ipv4=isolated',
                '--label',LABEL+'='+project,self.name))
            self.relay=_digest(docker('create','--pull','never','--name',self.relay_name,'--label',LABEL+'='+project,
                '--network',self.network,'--ip',RELAY,'--user','3000:3000','--cap-drop','ALL','--read-only',
                '--security-opt','no-new-privileges',pinned,'python3','-B','-c',RELAY_CODE,json.dumps(self.mapping)))
            docker('network','connect',backend,self.relay)
            docker('start',self.relay)
            for _ in range(20):
                if docker('logs',self.relay)=='ready':
                    break
                time.sleep(.1)
            else:
                raise RuntimeError('owned real-service relay did not start')
            front=inspect('network',self.network)['Containers']
            assert set(front)=={self.relay}
            self.network_members={self.relay:dict(endpoint_id=front[self.relay]['EndpointID'],
                                                  ipv4_address=front[self.relay]['IPv4Address'])}
            self.network_members_sha256=sha256(_encoded(self.network_members)).hexdigest()
        except BaseException:
            self.clean_transport()
            raise

    def extra_container_plan(self, step):
        token=os.urandom(32)
        gate=dict(id=sha256(os.urandom(32)).hexdigest()[:32],marker_sha256=sha256(token).hexdigest(),hosts=self.hosts)
        cmd('/usr/bin/sudo','-n','mkdir','-m','0755',str(TRANSPORT_GATE_ROOT/gate['id']))
        self.gates[step]=(gate,token)
        return {'transport_gate':gate}

    def start_coordinator(self, plan, digest, op):
        name=json.loads(cmd('/usr/bin/sudo','-n','/usr/bin/cat',str(plan)))['step']
        gate,token=self.gates[name]
        container=json.loads(cmd('/usr/bin/sudo','-n','/usr/bin/cat',str(self.root/(name+'-container.json'))))
        request=dict(step_sha=digest,command=container['command'],image=self.image,transport_gate=gate,marker=token.hex(),
                     mapping=self.mapping,database=self.database,network=self.network,relay=self.relay,project=self.project,
                     relay_endpoint=self.network_members[self.relay]['endpoint_id'])
        with ThreadPoolExecutor(max_workers=1) as pool:
            handle=pool.submit(super().start_coordinator,plan,digest,op)
            try:
                name_filter='name=^/native-container-'+digest+'$'
                deadline=time.monotonic()+25
                while not docker('ps','--no-trunc','-q','--filter',name_filter):
                    if handle.done():
                        return handle.result()
                    if time.monotonic()>=deadline:
                        raise RuntimeError('coordinator did not start the owned routed container')
                    time.sleep(.08)
                raw=cmd('/usr/bin/sudo','-n','--preserve-env='+ENV,'/usr/bin/python3','-B',str(Path(__file__).resolve()),
                        '--release',text=json.dumps(request),timeout=33)
                result=json.loads(raw)
                assert result['step']==digest and result['command']==container['command']
                assert result['root_rules_unchanged']
                self.proof.setdefault('routed_transport_steps',[]).append(result)
            except BaseException:
                self.proof['routed_release_failed']=container['command']
                raise
            return handle.result()

    def clean_transport(self):
        if self.relay:
            row=inspect('container',self.relay)
            assert row['Config']['Labels'][LABEL]==self.project and row['Name']=='/'+self.relay_name
            docker('container','rm','-f',self.relay)
        if self.network:
            row=inspect('network',self.network)
            assert row['Labels'][LABEL]==self.project and row['Name']==self.name
            docker('network','rm',self.network)
        for gate,_ in self.gates.values():
            path=TRANSPORT_GATE_ROOT/gate['id']
            for child in path.iterdir():
                assert child.name in {'ready','transport.json','.ready.staged','.transport.json.staged'}
                cmd('/usr/bin/sudo','-n','unlink',str(child))
            cmd('/usr/bin/sudo','-n','rmdir',str(path))
        if self.gate_root:
            cmd('/usr/bin/sudo','-n','rmdir',str(TRANSPORT_GATE_ROOT))
        self.proof['routed_resources_removed']=True

    def cleanup(self):
        try:
            super().cleanup()
        finally:
            self.clean_transport()


if __name__=='__main__':
    if sys.argv[1:]==['--release']:
        release(json.load(sys.stdin))
    else:
        raise SystemExit(2)
