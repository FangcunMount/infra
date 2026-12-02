"""Test original-name TCP dialing through namespace-local DNAT with synthetic peers."""
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import os
import re
import subprocess
import time

from prior_fixture import DIND, PYTHON, SOCKET, docker, get_one

ORIGINAL_MQ = "203.0.113.10"
ORIGINAL_SQL = "203.0.113.20"
ORIGINAL_MONGO = "203.0.113.30"
SQL_NAME = "mysql.original.test"
MONGO_NAME = "mongo.original.test"
CANDIDATE = "192.0.2.6"
RELAY = "192.0.2.3"
BACKEND = "198.51.100.3"
PORTS = (8081, 9876, 10911, 3306, 27017)
ORIGINAL = dict.fromkeys((8081, 9876, 10911), ORIGINAL_MQ) | {3306: ORIGINAL_SQL, 27017: ORIGINAL_MONGO}
# The nested daemon does not delegate resource-controller cgroups. The
# transport test uses the same restrictions as the previous nested fixture.
LIMITS = ("--read-only", "--user", "3000:3000", "--cap-drop", "ALL", "--security-opt", "no-new-privileges")
MODE = "com.docker.network.bridge.gateway_mode_ipv4"

BACKEND_CODE = r'''
from hashlib import sha256
from socketserver import BaseRequestHandler, ThreadingTCPServer
from threading import Thread
import ipaddress,json,ssl,struct
ports=(8081,9876,10911,3306,27017)
class Server(ThreadingTCPServer):
    allow_reuse_address=True
    daemon_threads=True
class Peer(BaseRequestHandler):
    def handle(self):
        port=self.server.server_address[1]
        self.request.settimeout(3)
        tls=self.server.peer_tls
        try:
            sock=self.request if tls is None else tls.wrap_socket(self.request,server_side=True)
        except ssl.SSLError:
            return
        with sock:
            raw=sock.makefile('rb',buffering=0).readline(128)
            if not raw:
                return
            request=raw.strip().decode()
            reply={'port':port,'request':request}
            if port==8081:
                assert sock.selected_alpn_protocol()=='h2'
                reply['announced']='203.0.113.10:8081'
            if port==9876:
                reply['announced']='203.0.113.10:10911'
            if port==10911:
                reply['store_host']='203.0.113.10:10911'
                reply['physical_id']=(ipaddress.ip_address('203.0.113.10').packed+struct.pack('!IQ',10911,32794)).hex()
            if port==27017:
                reply['announced']='mongo.original.test:27017'
            sock.sendall(json.dumps(reply).encode()+b'\n')
servers=[]
for port in ports:
    srv=Server(('198.51.100.3',port),Peer)
    srv.peer_tls=None
    if port!=27017:
        srv.peer_tls=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        srv.peer_tls.load_cert_chain('/fixture/cert-%d.pem'%port,'/fixture/key-%d.pem'%port)
        if port==8081:
            srv.peer_tls.set_alpn_protocols(['h2'])
    servers.append(srv)
    Thread(target=srv.serve_forever,daemon=True).start()
print('ports-ready',flush=True)
import time
time.sleep(500)
'''

RELAY_CODE = r'''
from socketserver import BaseRequestHandler, ThreadingTCPServer
from threading import Thread
import socket,time
def copy(source,dest):
    try:
        while raw := source.recv(65536):
            dest.sendall(raw)
    except OSError:
        pass
    finally:
        try: dest.shutdown(socket.SHUT_WR)
        except OSError: pass
class Relay(BaseRequestHandler):
    def handle(self):
        if self.client_address[0]!='192.0.2.6':
            return
        with socket.create_connection(('198.51.100.3',self.server.server_address[1]),3) as backend:
            self.request.settimeout(4)
            backend.settimeout(4)
            out=Thread(target=copy,args=(self.request,backend),daemon=True)
            out.start()
            copy(backend,self.request)
            out.join(4)
threads=[]
for port in (8081,9876,10911,3306,27017):
    srv=ThreadingTCPServer(('192.0.2.3',port),Relay)
    srv.daemon_threads=True
    threads.append(srv)
    Thread(target=srv.serve_forever,daemon=True).start()
print('ports-ready',flush=True)
time.sleep(500)
'''

CLIENT_CODE = r'''
from hashlib import sha256
import ipaddress,json,os,socket,ssl,struct,sys
assert os.geteuid()==os.getegid()==3000
status={key: value.strip() for line in open('/proc/self/status')
        if ':' in line for key, value in [line.split(':',1)]}
assert int(status['CapEff'],16)==0 and status['NoNewPrivs']=='1'
assert all(line.split()[1]!='00000000' for line in open('/proc/net/route').readlines()[1:])
def denied(address, port):
    try:
        with socket.create_connection((address,port),1):
            return False
    except OSError:
        return True
def relay_rejects_unmapped_sibling():
    with socket.create_connection(('192.0.2.3',8081),1) as raw:
        raw.settimeout(1)
        return raw.recv(1)==b''
if sys.argv[1]=='sibling':
    assert denied('203.0.113.10',8081) and relay_rejects_unmapped_sibling()
    print(json.dumps({'no_candidate_mapping':True,'relay_denied_payload':True}))
    raise SystemExit(0)
if sys.argv[1]=='before':
    assert denied('203.0.113.10',8081)
    print(json.dumps({'origin_unreachable_before_namespace_mapping':True}))
    raise SystemExit(0)
pins=json.load(open('/fixture/pins.json'))
def request(address, port, text, bad_name=None):
    raw=socket.create_connection((address,port),2)
    raw.settimeout(2)
    if port==27017:
        sock=raw
    else:
        policy=ssl.create_default_context(cafile='/fixture/cert-%d.pem'%port)
        policy.minimum_version=ssl.TLSVersion.TLSv1_2
        if port==8081: policy.set_alpn_protocols(['h2'])
        try:
            sock=policy.wrap_socket(raw,server_hostname=bad_name or address)
        except BaseException:
            raw.close()
            raise
        assert sha256(sock.getpeercert(binary_form=True)).hexdigest()==pins[str(port)]
        if port==8081: assert sock.selected_alpn_protocol()=='h2'
    with sock:
        sock.sendall(text.encode()+b'\n')
        answer=json.loads(sock.makefile('rb',buffering=0).readline(8192))
    assert answer['request']==text and answer['port']==port
    return answer
assert denied('192.0.2.3',8081) and denied('198.51.100.3',8081)
assert denied('203.0.113.10',9090) and denied('203.0.113.20',8081)
try:
    request('203.0.113.10',8081,'wrong-name','wrong.original.test')
except ssl.SSLCertVerificationError:
    pass
else:
    raise AssertionError('wrong TLS identity was accepted')
route=request('203.0.113.10',8081,'sdk-route')['announced'].rsplit(':',1)
assert route==['203.0.113.10','8081']
request(route[0],int(route[1]),'sdk-redial')
broker=request('203.0.113.10',9876,'nameserver-announcement')['announced'].rsplit(':',1)
assert broker==['203.0.113.10','10911']
located=request(broker[0],int(broker[1]),'metadata')
raw=bytes.fromhex(located['physical_id'])
ip,port,offset=str(ipaddress.IPv4Address(raw[:4])),*struct.unpack('!IQ',raw[4:])
assert (ip,port,offset)==('203.0.113.10',10911,32794)
observed=request(ip,port,'physical-id-redial')
store=observed['store_host'].rsplit(':',1)
assert store==[ip,str(port)]
request(store[0],int(store[1]),'store-host-redial')
assert socket.gethostbyname('mysql.original.test')=='203.0.113.20'
request('mysql.original.test',3306,'sql-tls')
assert socket.gethostbyname('mongo.original.test')=='203.0.113.30'
mongo=request('mongo.original.test',27017,'hello')['announced'].rsplit(':',1)
assert mongo==['mongo.original.test','27017']
request(mongo[0],int(mongo[1]),'member-redial')
print(json.dumps({'ports':[8081,9876,10911,3306,27017],
'sdk_announcement_redial':True,'java_physical_id_and_store_host_redial':True,
'mysql_original_dns_and_tls':True,'mongo_original_member_redial':True,
'wrong_tls_identity_rejected':True,'relay_and_backend_direct_refused':True,
'cross_service_and_unapproved_port_refused':True,'synthetic_protocols':True,'uid':os.geteuid(),
'cap_eff':status['CapEff'],'no_new_privs':status['NoNewPrivs'],'default_route_absent':True}))
'''


def prepare_fixture(path):
    pins = {}
    for port in PORTS[:-1]:
        name = f"DNS:{SQL_NAME}" if port == 3306 else f"IP:{ORIGINAL_MQ}"
        cert, key = path / f"cert-{port}.pem", path / f"key-{port}.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
                        "-noenc", "-days", "2", "-subj", f"/CN=fixture-{port}", "-addext", f"subjectAltName={name}",
                        "-keyout", str(key), "-out", str(cert)], check=True, capture_output=True, timeout=8)
        for file in (cert, key):
            file.chmod(0o444)
        der = subprocess.check_output(["openssl", "x509", "-in", str(cert), "-outform", "der"], timeout=8)
        pins[port] = sha256(der).hexdigest()
    (path / "pins.json").write_text(json.dumps(pins))
    (path / "pins.json").chmod(0o444)


def main():
    assert os.environ.get("GITHUB_ACTIONS") == "true"
    assert os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
    assert os.environ.get("RUNNER_OS") == "Linux" and os.environ.get("RUNNER_ARCH") == "X64"
    assert os.environ.get("GITHUB_REPOSITORY") == "FangcunMount/infra"
    assert os.environ.get("GITHUB_REF") == "refs/heads/codex/f07-b02-netns-20261202"
    assert not os.environ.get("DOCKER_HOST") and not os.environ.get("DOCKER_CONTEXT")
    run_id, attempt = os.environ["GITHUB_RUN_ID"], os.environ["GITHUB_RUN_ATTEMPT"]
    assert all(re.fullmatch("[0-9]+", part) for part in (run_id, attempt))
    name = f"f07-b02-fixture-{run_id}-{attempt}"
    label = "codex.f07.b02"
    image = "f07-b02-synthetic:" + run_id + "-" + attempt
    assert name not in docker("ps", "-a", "--format", "{{.Names}}").splitlines()
    docker("pull", "--platform", "linux/amd64", DIND, timeout=150)
    docker("pull", "--platform", "linux/amd64", PYTHON, timeout=150)
    docker("tag", PYTHON, image)

    def inner(*args, timeout=14):
        try:
            return docker("exec", "-e", "DOCKER_HOST=unix://" + SOCKET, name, "docker", *args, timeout=timeout)
        except subprocess.CalledProcessError as error:
            message = (error.stderr or "").strip()
            raise RuntimeError(f"fixture Docker {args[0]} failed ({error.returncode}): {message[-2500:]}") from None

    created = False
    socket_volume = name + "-sock"
    assert socket_volume not in docker("volume", "ls", "--format", "{{.Name}}").splitlines()
    volume_created = False
    try:
        docker("volume", "create", "--label", f"{label}={name}", socket_volume)
        volume_created = True
        docker("run", "-d", "--name", name, "--label", f"{label}={name}", "--network", "none",
               "--privileged", "--mount", f"type=volume,source={socket_volume},target=/r03",
               "--entrypoint", "dockerd", DIND, "-H", "unix://" + SOCKET,
               "--feature", "containerd-snapshotter=true")
        created = True
        outer = get_one(docker("inspect", name))
        assert outer["HostConfig"]["NetworkMode"] == "none"
        assert not outer["HostConfig"]["PortBindings"] and not any(m["Type"] == "bind" for m in outer["Mounts"])
        for _ in range(30):
            try:
                version = json.loads(inner("version", "--format", "{{json .Server}}"))
                break
            except RuntimeError:
                time.sleep(1)
        else:
            details = docker("logs", "--tail", "24", name)
            raise RuntimeError("nested daemon did not start\n" + details)
        assert version["Version"] == "29.4.1" and version["ApiVersion"] == "1.54"
        with TemporaryDirectory(dir=os.environ["RUNNER_TEMP"]) as tmp:
            scratch = Path(tmp)
            archive = scratch / "synthetic.tar"
            docker("image", "save", "--platform", "linux/amd64", "-o", str(archive), image, timeout=80)
            with archive.open("rb") as stream:
                subprocess.run(["docker", "exec", "-i", "-e", "DOCKER_HOST=unix://" + SOCKET, name,
                                "docker", "image", "load", "--platform", "linux/amd64"],
                               stdin=stream, capture_output=True, check=True, timeout=90)
            fixture = scratch / "fixture"
            fixture.mkdir(mode=0o755)
            fixture.chmod(0o755)
            prepare_fixture(fixture)
            docker("cp", str(fixture), name + ":/fixture")
        mount = ("--mount", "type=bind,source=/fixture,target=/fixture,readonly")
        front = inner("network", "create", "--driver", "bridge", "--internal", "--ipv4=true", "--ipv6=false",
                      "--subnet", "192.0.2.0/28", "-o", MODE+"=isolated", "operational")
        inner("network", "create", "--driver", "bridge", "--internal", "--subnet", "198.51.100.0/28", "backend")
        backend = inner("run", "--pull", "never", "-d", "--name", "b02-backend", "--network", "backend",
                        "--ip", BACKEND, *LIMITS, *mount, image, "python3", "-B", "-c", BACKEND_CODE)
        relay = inner("create", "--pull", "never", "--name", "b02-relay", "--network", front, "--ip", RELAY,
                      *LIMITS, image, "python3", "-B", "-c", RELAY_CODE)
        inner("network", "connect", "backend", relay)
        inner("start", relay)
        for cid in (backend, relay):
            for _ in range(20):
                if "ports-ready" in inner("logs", cid):
                    break
                if get_one(inner("inspect", cid))["State"]["Status"] != "running":
                    raise RuntimeError("fixture peer exited")
                time.sleep(.2)
            else:
                raise RuntimeError("fixture peer did not get ready")

        def launch(role, address):
            return inner("run", "--pull", "never", "-d", "--name", role, "--label", f"{label}={name}",
                         "--network", front, "--ip", address, "--add-host", f"{SQL_NAME}:{ORIGINAL_SQL}",
                         "--add-host", f"{MONGO_NAME}:{ORIGINAL_MONGO}", *LIMITS, *mount, image, "sleep", "480")

        candidate = launch("b02-candidate", CANDIDATE)
        sibling = launch("b02-sibling", "192.0.2.7")
        row = get_one(inner("inspect", candidate))
        links = row["NetworkSettings"]["Networks"]
        assert row["Id"] == candidate and row["Config"]["Labels"][label] == name and row["State"]["Running"]
        assert row["HostConfig"]["NetworkMode"] in {front, "operational"} and row["Config"]["User"] == "3000:3000"
        assert not row["HostConfig"]["Privileged"] and not row["HostConfig"]["PortBindings"]
        assert len(links) == 1 and links["operational"]["IPAddress"] == CANDIDATE
        assert links["operational"]["NetworkID"] == front
        p = row["State"]["Pid"]
        assert isinstance(p, int) and p > 1
        own = docker("exec", name, "readlink", f"/proc/{p}/ns/net")
        parent = docker("exec", name, "readlink", "/proc/self/ns/net")
        sibling_pid = get_one(inner("inspect", sibling))["State"]["Pid"]
        other = docker("exec", name, "readlink", f"/proc/{sibling_pid}/ns/net")
        assert len({own, parent, other}) == 3

        def namespace(*args):
            assert docker("exec", name, "readlink", f"/proc/{p}/ns/net") == own
            return docker("exec", name, "nsenter", "-t", str(p), "-n", *args)

        def client(cid, phase):
            return json.loads(inner("exec", cid, "python3", "-B", "-c", CLIENT_CODE, phase, timeout=28))

        before = client(candidate, "before")
        host_rules_before = stable_rules(docker("exec", name, "iptables-save"))
        host_routes_before = docker("exec", name, "ip", "-4", "route")
        sibling_rules_before = stable_rules(docker("exec", name, "nsenter", "-t", str(sibling_pid), "-n", "iptables-save"))
        ifaces = namespace("ip", "-o", "-4", "addr", "show")
        nic, = [line.split()[1].split("@", 1)[0] for line in ifaces.splitlines() if CANDIDATE+"/28" in line]
        assert re.fullmatch(r"[a-z0-9]+", nic)
        for host in sorted(set(ORIGINAL.values())):
            assert ip_in_test_range(host)
            namespace("ip", "-4", "route", "add", host + "/32", "via", RELAY, "dev", nic)
        for port, origin in ORIGINAL.items():
            namespace("iptables", "-t", "nat", "-A", "OUTPUT", "-d", origin + "/32", "-p", "tcp",
                      "--dport", str(port), "-j", "DNAT", "--to-destination", f"{RELAY}:{port}")
            namespace("iptables", "-A", "OUTPUT", "-d", RELAY + "/32", "-p", "tcp", "--dport", str(port),
                      "-m", "conntrack", "--ctstate", "DNAT", "--ctorigdst", origin, "--ctorigdstport", str(port),
                      "-j", "ACCEPT")
        namespace("iptables", "-A", "OUTPUT", "-j", "REJECT")
        assert stable_rules(docker("exec", name, "iptables-save")) == host_rules_before
        assert docker("exec", name, "ip", "-4", "route") == host_routes_before
        assert stable_rules(docker("exec", name, "nsenter", "-t", str(sibling_pid), "-n", "iptables-save")) == sibling_rules_before
        before_rules = stable_rules(namespace("iptables-save"))
        positive = client(candidate, "after")
        neg = client(sibling, "sibling")
        assert stable_rules(namespace("iptables-save")) == before_rules
        rule_counters = namespace("iptables", "-t", "nat", "-nvxL", "OUTPUT")
        nat_packets = [int(parts[0]) for text in rule_counters.splitlines()
                       if (parts := text.split()) and len(parts) >= 3 and parts[2] == "DNAT"]
        assert len(nat_packets) == len(PORTS) and min(nat_packets) > 0
        inner("container", "rm", "-f", candidate, sibling, relay, backend)
        inner("network", "rm", front, "backend")
        assert not inner("ps", "-aq") and not inner("network", "ls", "-q", "--filter", "name=operational")
        report = dict(commit=os.environ["GITHUB_SHA"], docker_version=version["Version"], outer_no_network=True,
                      parent_rules_and_route_equal=True, sibling_rules_equal=True, before=before,
                      candidate=positive, sibling=neg, original_to_relay_connection_counts=nat_packets,
                      temporary_inner_resources_removed=True, synthetic_only=True, cgroup_controller_limits_tested=False)
    finally:
        if created:
            assert get_one(docker("inspect", name))["Config"]["Labels"][label] == name
            docker("container", "rm", "-fv", name)
            assert name not in docker("ps", "-a", "--format", "{{.Names}}").splitlines()
        if volume_created:
            assert get_one(docker("volume", "inspect", socket_volume))["Labels"][label] == name
            docker("volume", "rm", socket_volume)
            assert socket_volume not in docker("volume", "ls", "--format", "{{.Name}}").splitlines()
        docker("image", "rm", image)
    print(json.dumps(report | {"outer_daemon_removed": True, "at_utc": datetime.now(timezone.utc).isoformat()}, indent=2))


def stable_rules(raw):
    lines = (re.sub(r"\[\d+:\d+\]", "[0:0]", line) for line in raw.splitlines() if not line.startswith("#"))
    return "\n".join(lines)


def ip_in_test_range(host):
    return re.fullmatch(r"203[.]0[.]113[.](10|20|30)", host) is not None


if __name__ == "__main__":
    main()
