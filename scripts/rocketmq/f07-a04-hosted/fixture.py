"""Exercise the exact A04 observer on a disposable hosted Linux Docker daemon."""

from hashlib import sha256
import json
import os
from pathlib import Path
import re
import ssl
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

from relay_tcp_path import EMPTY_TCP, inspect_container, require

IMAGE = "docker.io/library/python@sha256:a61cbd76a882645de7f91423329fe43a67eed60d7da24f9e5331414bb3618b20"
DOCKER = ("/usr/bin/docker", "--host", "unix:///var/run/docker.sock")
BACKEND = r"""
import socketserver, ssl, sys
ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
ctx.load_cert_chain("/identity/tls.pem", "/identity/tls.key")
ctx.set_alpn_protocols(["h2"])
ctx.num_tickets = 0
class Server(socketserver.BaseRequestHandler):
    def handle(self):
        with ctx.wrap_socket(self.request, server_side=True) as client:
            client.settimeout(8)
            if client.recv(1):
                raise RuntimeError("unexpected application bytes")
            print("empty-close", flush=True)
with socketserver.TCPServer((sys.argv[1], 8081), Server) as listener:
    print("ready", flush=True)
    listener.serve_forever()
"""
RELAY = r"""
from contextlib import ExitStack
import select, socket, socketserver, sys


def loopback_connection(resources, family, address):
    listener = resources.enter_context(socket.socket(family))
    listener.bind((address, 0))
    listener.listen(1)
    listener.settimeout(2)
    client = resources.enter_context(socket.socket(family))
    client.settimeout(2)
    client.connect(listener.getsockname())
    peer, _ = listener.accept()
    resources.enter_context(peer)


class Relay(socketserver.BaseRequestHandler):
    def handle(self):
        with ExitStack() as resources:
            upstream = resources.enter_context(socket.create_connection(
                (sys.argv[1], 8081), timeout=3, source_address=("198.51.100.2", 0)
            ))
            if sys.argv[2] == "extra-ipv4":
                loopback_connection(resources, socket.AF_INET, "127.0.0.1")
            elif sys.argv[2] == "extra-ipv6":
                loopback_connection(resources, socket.AF_INET6, "::1")
            sources = {self.request: upstream, upstream: self.request}
            while sources:
                readable, _, _ = select.select(tuple(sources), (), (), 8)
                if not readable:
                    raise TimeoutError("fixture relay did not close")
                for source in readable:
                    peer = sources[source]
                    data = source.recv(65536)
                    if data:
                        peer.sendall(data)
                    else:
                        sources.pop(source)
                        peer.shutdown(socket.SHUT_WR)
with socketserver.TCPServer(("192.0.2.2", 8081), Relay) as listener:
    print("ready", flush=True)
    listener.serve_forever()
"""


def docker(*args, timeout=18):
    return subprocess.check_output((*DOCKER, *args), text=True, timeout=timeout).strip()


def network_binding(item, name):
    entry = item["NetworkSettings"]["Networks"][name]
    return {"network_id": entry["NetworkID"], "endpoint_id": entry["EndpointID"], "address": entry["IPAddress"]}


def wait_log(container, expected):
    deadline = time.monotonic() + 7
    while expected not in docker("logs", container).splitlines():
        require(time.monotonic() < deadline, f"fixture log missing: {expected}")
        time.sleep(.1)


def main():
    require(os.environ["RUNNER_ENVIRONMENT"] == "github-hosted"
            and os.environ["RUNNER_OS"] == "Linux" and os.environ["RUNNER_ARCH"] == "X64"
            and os.environ["GITHUB_REF"] == "refs/heads/codex/f07-a04-hosted-path-20261130"
            and os.geteuid() == 0, "a disposable GitHub-hosted Linux x64 job is required")
    run, attempt = os.environ["GITHUB_RUN_ID"], os.environ["GITHUB_RUN_ATTEMPT"]
    require(all(re.fullmatch("[0-9]+", part) for part in (run, attempt)), "invalid hosted run ID")
    prefix = f"f07-a04-{run}-{attempt}"
    label = f"org.fangcunmount.f07.a04={prefix}"
    networks, containers = [], []

    def network(suffix, subnet, *options):
        name = f"{prefix}-{suffix}"
        networks.append(docker("network", "create", "--internal", "--ipv4=true", "--ipv6=false",
                               "--subnet", subnet, "--label", label, *options, name))
        return name

    def create(name, network_name, address, python, *args, options=()):
        container = docker("create", "--name", f"{prefix}-{name}", "--label", label,
                           "--pull", "never", "--network", network_name, "--ip", address,
                           "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                           *options, IMAGE, "python3", "-B", "-c", python, *args)
        containers.append(container)
        return container

    docker("pull", "--platform", "linux/amd64", IMAGE, timeout=150)
    server = json.loads(docker("version", "--format", "{{json .Server}}"))
    with TemporaryDirectory(prefix=prefix + "-") as private:
        root = Path(private)
        identity = root / "identity"
        identity.mkdir(mode=0o700)
        certificate = identity / "tls.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-subj", "/CN=broker.fixture", "-addext", "subjectAltName=DNS:broker.fixture",
                        "-keyout", identity / "tls.key", "-out", certificate],
                       check=True, capture_output=True, timeout=12)
        cases = {}
        try:
            front = network("front", "192.0.2.0/28", "-o", "com.docker.network.bridge.gateway_mode_ipv4=isolated")
            back = network("back", "198.51.100.0/28")
            front_info, = json.loads(docker("network", "inspect", front))
            require(front_info["Internal"] and front_info["Options"]["com.docker.network.bridge.gateway_mode_ipv4"]
                    == "isolated", "front proxy bridge was not isolated")
            candidate_id = create("candidate", front, "192.0.2.3", "import time; time.sleep(90)",
                                  options=("--user", "3000:3000"))
            docker("start", candidate_id)
            candidate = inspect_container(candidate_id)
            pid = candidate["State"]["Pid"]
            namespace = Path(f"/proc/{pid}/ns/net").stat().st_ino
            require(namespace != Path("/proc/self/ns/net").stat().st_ino, "candidate shared the host namespace")
            route = Path(f"/proc/{pid}/net/route").read_text().splitlines()[1:]
            require(not any(row.split()[1] == "00000000" for row in route), "candidate had a default IPv4 route")
            for label_case, address in (
                ("reviewed", "198.51.100.3"), ("wrong", "198.51.100.4"),
                ("extra-ipv4", "198.51.100.3"), ("extra-ipv6", "198.51.100.3"),
            ):
                # Only synthetic certificates are mounted. The host Docker socket reaches the observer alone.
                backend = create(f"{label_case}-backend", back, address, BACKEND, address,
                                 options=("--mount", f"type=bind,source={identity},target=/identity,readonly"))
                relay_id = create(f"{label_case}-relay", front, "192.0.2.2", RELAY, address, label_case)
                docker("network", "connect", "--ip", "198.51.100.2", back, relay_id)
                docker("start", backend, relay_id)
                wait_log(backend, "ready")
                wait_log(relay_id, "ready")
                relay = inspect_container(relay_id)
                require(pid != relay["State"]["Pid"] and namespace != Path(
                    f"/proc/{relay['State']['Pid']}/ns/net").stat().st_ino, "fixture namespaces overlapped")
                plan = {
                    "port": 8081, "tls_name": "broker.fixture", "candidate_ipv4": "192.0.2.3",
                    "broker_ipv4": "198.51.100.3", "ca_sha256": sha256(certificate.read_bytes()).hexdigest(),
                    "peer_sha256": sha256(ssl.PEM_cert_to_DER_cert(certificate.read_text())).hexdigest(),
                    "candidate": {"id": candidate["Id"], "image": candidate["Image"], "pid": pid,
                                  "started_at": candidate["State"]["StartedAt"], "netns_inode": namespace,
                                  "endpoint_id": network_binding(candidate, front)["endpoint_id"]},
                    "relay": {"id": relay["Id"], "image": relay["Image"],
                              "ingress": network_binding(relay, front), "egress": network_binding(relay, back)},
                }
                plan_path, output = root / f"{label_case}-plan.json", root / label_case
                payload = json.dumps(plan, sort_keys=True).encode()
                plan_path.write_bytes(payload)
                proc = subprocess.run([sys.executable, "-B", Path(__file__).with_name("observe_a04.py"),
                                       plan_path, sha256(payload).hexdigest(), certificate, output],
                                      capture_output=True, text=True, timeout=32)
                rows = {file.stem: json.loads(file.read_bytes()) for file in output.glob("*.json")}
                require(rows["client"]["tls_verified"] and rows["client"]["netns_inode"] == namespace
                        and rows["client-close"] == {"exit_code": 0, "forced": False},
                        "exact observer did not verify and close the candidate TLS handshake")
                require("cleanup-refused" not in rows
                        and any(key.startswith("relay-after-") and row["tcp"] == EMPTY_TCP
                                for key, row in rows.items()), "fixture relay sockets were not released")
                if label_case == "reviewed":
                    require(proc.returncode == 0 and rows["a04-path-passed"]["verified"],
                            "reviewed Docker path refused")
                else:
                    reason = "unique reviewed Broker backend" if label_case == "wrong" else "additional established TCP connection"
                    require(proc.returncode == 1 and "a04-path-passed" not in rows
                            and reason in rows["a04-path-refused"]["reason"],
                            f"{label_case} did not fail the socket-path check")
                during = rows["relay-during"]["tcp"]
                expected_extra = {"unexpected_ipv4": 2 if label_case == "extra-ipv4" else 0,
                                  "unexpected_ipv6": 2 if label_case == "extra-ipv6" else 0}
                require(all(during[key] == count for key, count in expected_extra.items()),
                        "real Linux socket counts do not match the fixture")
                require(set(rows["relay-during"]["socket_table_sha256"]) == {"tcp", "tcp6"},
                        "the observer did not retain both Linux table digests")
                wait_log(backend, "empty-close")
                cases[label_case] = rows
                docker("rm", "-f", relay_id, backend)
                containers.remove(relay_id)
                containers.remove(backend)
        finally:
            for container in reversed(containers):
                docker("rm", "-f", container)
            for identifier in reversed(networks):
                docker("network", "rm", identifier)
    require(not docker("ps", "-aq", "--filter", f"label={label}")
            and not docker("network", "ls", "-q", "--filter", f"label={label}"),
            "owned fixture resources remained after cleanup")
    print(json.dumps({"schema": "f07-r03-a04-hosted-path/v2", "source": os.environ["GITHUB_SHA"],
                      "engine": server["Version"], "api": server["ApiVersion"],
                      "hosted_fixture": True, "serverd_qualification_completed": False,
                      "production_access": False, "owned_resources_removed": True,
                      "candidate_default_ipv4_route_absent": True, "cases": cases}, indent=2))


if __name__ == "__main__":
    main()
