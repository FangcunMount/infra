"""Own a routed recovery container and real Broker/SQL peers on hosted Linux."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
import json
import os
import re
import subprocess
import sys
import time
import tempfile

from ci_coordinated_recovery import CoordinatedRecovery, RECOVERY_BROKER_IP, RECOVERY_MONGO_HOST, RECOVERY_MYSQL_HOST, RECOVERY_NAMESERVER_HOST
from final_image_candidate import ci_guard
from native_recovery_container import (
    TRANSPORT_GATE_PLAN, TRANSPORT_GATE_ROOT,
)
from native_recovery_transport import SCHEMA, relay_snapshot
from start_boundary import _digest, _encoded

ENV = 'GITHUB_ACTIONS,GITHUB_REPOSITORY,GITHUB_REF,RUNNER_ENVIRONMENT,RUNNER_OS,RUNNER_ARCH'
QS_REF = 'refs/heads/codex/f07-b02-relay-user-qs-ci-20261202'
DATABASES = {'qs.mysql': ('mysql', '3306', RECOVERY_MYSQL_HOST),
             'qs.mongo': ('mongo', '27017', RECOVERY_MONGO_HOST)}
LABEL = 'codex.f07.routed-project'
RELAY = '192.0.2.3'
RELAY_USER = '101:101'
PEERS = 'docker.io/library/python@sha256:a61cbd76a882645de7f91423329fe43a67eed60d7da24f9e5331414bb3618b20'
RELAY_CODE = """
from socketserver import BaseRequestHandler, ThreadingTCPServer
from threading import Thread
import json, select, socket, sys, time
with open(sys.argv[1]) as config:
    targets=json.load(config)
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
    assert os.environ.get('GITHUB_REPOSITORY') == 'FangcunMount/infra' and os.environ.get('GITHUB_REF') == QS_REF
    return QS_REF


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


def relay_config(project):
    assert re.fullmatch(r'rocketmq-m2-[a-f0-9]{12}', project)
    return TRANSPORT_GATE_ROOT / (project + '-relay.json')


def stage_relay(spec):
    guard()
    assert os.geteuid() == 0
    config = relay_config(spec['project'])
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    with os.fdopen(os.open(config, flags, 0o444), 'wb') as stream:
        os.fchmod(stream.fileno(), 0o444)
        stream.write(_encoded(spec['mapping']))
        stream.flush()
        os.fsync(stream.fileno())


def release(spec):
    guard()
    assert os.geteuid() == 0
    assert spec['owner'] in DATABASES
    image = inspect('container', spec['relay'])
    config = relay_config(spec['project'])
    net = inspect('network', spec['network'])
    ingress = net['Containers'][spec['relay']]
    assert ingress['IPv4Address'] == RELAY + '/28' and ingress['EndpointID'] == spec['relay_endpoint']
    runtime = relay_snapshot(image)
    plan = dict(schema=SCHEMA, host=spec['container']['host'], not_before=int(time.time()) - 1,
                expires_at=int(time.time()) + 30, grpc_port=spec['grpc_port'], owner=spec['owner'],
                step_plan_sha256=spec['step_sha'], container=spec['container'],
                routes=[dict(address=peer, port=int(port), relay_port=int(port))
                        for port, peer in spec['mapping'].items()],
                relay=dict(container_id=spec['relay'], image_id=image['Image'], user=RELAY_USER,
                           started_at=image['State']['StartedAt'], endpoint_id=ingress['EndpointID'],
                           ipv4_interface=ingress['IPv4Address'], runtime_sha256=sha256(_encoded(runtime)).hexdigest(),
                           configuration=dict(source=str(config), destination='/etc/f07-relay.json',
                                              sha256=sha256(config.read_bytes()).hexdigest())))
    with tempfile.TemporaryDirectory(prefix='f07-ci-reviewed-') as directory:
        directory = Path(directory)
        raw = _encoded(plan)
        marker = bytes.fromhex(spec['marker'])
        for name, data in (('plan.json', raw), ('marker', marker)):
            path = directory / name
            path.write_bytes(data)
            path.chmod(0o600)
        resource = Path(__file__).with_name('native_recovery_transport.py')
        process = subprocess.run(['/usr/bin/python3','-B', str(resource), '--plan', str(directory / 'plan.json'),
                                      '--reviewed-sha256', sha256(raw).hexdigest(), '--marker-file',
                                      str(directory / 'marker'), '--execute'], capture_output=True,
                                     text=True, timeout=26)
        if process.returncode:
            raise RuntimeError('reviewed field transport helper rejected the owned recovery path')
        proof = json.loads(process.stdout)
        proof['database'] = DATABASES[spec['owner']][0]
        print(_encoded(proof).decode())


class RoutedRecovery(CoordinatedRecovery):
    container_plan_schema=TRANSPORT_GATE_PLAN

    def __init__(self, root, repo, broker, project, image, proof, run, grpc_port, *, owner):
        guard()
        self.owner=owner
        service, database_port, database_host = DATABASES[owner]
        super().__init__(root,repo,broker,project,image,proof,run,mongo=True)
        self.project=project
        self.grpc_port=grpc_port
        self.relay_material=None
        net=inspect('network',self.network)
        addresses={}
        for member in net['Containers']:
            row=inspect('container',member)
            role=row['Config']['Labels']['com.docker.compose.service']
            addresses[role]=net['Containers'][member]['IPv4Address'].split('/')[0]
        assert set(addresses)=={'broker','nameserver','mysql','mongo'} and addresses['broker']==RECOVERY_BROKER_IP
        assert grpc_port not in (9876,10911,3306,27017)
        self.mapping={str(grpc_port):addresses['broker'],'9876':addresses['nameserver'],
                      '10911':addresses['broker'],database_port:addresses[service]}
        self.hosts={database_host:addresses[service],RECOVERY_NAMESERVER_HOST:addresses['nameserver']}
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
            self.relay_material=relay_config(project)
            cmd('/usr/bin/sudo','-n','--preserve-env='+ENV,'/usr/bin/python3','-B',str(Path(__file__).resolve()),
                '--stage-relay',text=json.dumps(dict(project=project,mapping=self.mapping)))
            self.network=_digest(docker('network','create','--driver','bridge','--internal','--ipv6=false',
                '--subnet','192.0.2.0/28','--opt','com.docker.network.bridge.gateway_mode_ipv4=isolated',
                '--label',LABEL+'='+project,self.name))
            self.relay=_digest(docker('create','--pull','never','--name',self.relay_name,'--label',LABEL+'='+project,
                '--network',self.network,'--ip',RELAY,'--user',RELAY_USER,'--cap-drop','ALL','--read-only',
                '--security-opt','no-new-privileges', '--mount',
                f'type=bind,src={self.relay_material},dst=/etc/f07-relay.json,readonly',
                pinned,'python3','-B','-c',RELAY_CODE,'/etc/f07-relay.json'))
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
        request=dict(step_sha=digest,container=container,grpc_port=self.grpc_port,marker=token.hex(),owner=self.owner,
                     mapping=self.mapping,network=self.network,relay=self.relay,project=self.project,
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
        if self.relay_material and self.relay_material.exists():
            cmd('/usr/bin/sudo','-n','unlink',str(self.relay_material))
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
    elif sys.argv[1:]==['--stage-relay']:
        stage_relay(json.load(sys.stdin))
    else:
        raise SystemExit(2)
