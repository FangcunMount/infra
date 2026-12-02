"""Reuse the synthetic ports and certificates from the verified network fixture."""

from hashlib import sha256

import json, re, subprocess

ORIGINAL_MQ = "203.0.113.10"

SQL_NAME = "mysql.original.test"

PORTS = (8081, 9876, 10911, 3306, 27017)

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

def stable_rules(raw):
    lines = (re.sub(r"\[\d+:\d+\]", "[0:0]", line) for line in raw.splitlines() if not line.startswith("#"))
    return "\n".join(lines)
