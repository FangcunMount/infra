"""Qualify synthetic OCI identity, socket access and a bridge on nested Docker overlayfs."""
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
from tarfile import open as tar_open
from tempfile import TemporaryDirectory
import time


DIND = 'docker.io/library/docker@sha256:df0a33cee340ca6bf54b991776aa7b0adecd2f11f426e91a855205c4dede6687'
PYTHON = 'docker.io/library/python@sha256:a61cbd76a882645de7f91423329fe43a67eed60d7da24f9e5331414bb3618b20'
SOCKET = '/r03/daemon.sock'
SELECTED = '192.0.2.0/28'
BACKEND = '198.51.100.0/28'
FRONT_ADDR = '192.0.2.3'
PRIVATE_ADDR = '198.51.100.3'
PAYLOAD = 'isolated-r03-fixture'
MODE = 'com.docker.network.bridge.gateway_mode_ipv4'


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def command(*args, timeout=12, check=True, capture=True):
    return subprocess.run(args, check=check, text=True, capture_output=capture, timeout=timeout)


def docker(*args, timeout=12):
    return command('docker', *args, timeout=timeout).stdout.strip()


def get_one(text):
    row, = json.loads(text)
    return row


def archive_identity(archive):
    with tar_open(archive, mode='r:') as saved:
        def read_json(member):
            meta = saved.getmember(member)
            require(meta.isfile() and meta.size < 1024 * 1024, 'invalid synthetic OCI metadata')
            with saved.extractfile(meta) as stream:
                return stream.read()

        def blob(digest):
            require(re.fullmatch('sha256:[a-f0-9]{64}', digest), 'invalid OCI digest')
            data = read_json('blobs/' + digest.replace(':', '/', 1))
            require('sha256:' + sha256(data).hexdigest() == digest, 'OCI metadata bytes differ from digest')
            return json.loads(data)

        entries = json.loads(read_json('index.json'))['manifests']
        require(len(entries) == 1, 'synthetic archive has more than one top-level image')
        selected = entries[0]['digest']
        manifest = blob(selected)
        if 'manifests' in manifest:
            require(len(manifest['manifests']) == 1, 'synthetic archive contains multiple platforms')
            selected = manifest['manifests'][0]['digest']
            manifest = blob(selected)
        config = manifest['config']['digest']
        metadata = blob(config)
        require((metadata['os'], metadata['architecture']) == ('linux', 'amd64')
                and selected != config, 'synthetic archive image identity is unexpected')
        return selected, config, metadata['rootfs']['diff_ids']


IDENTITY_CHECK = r'''
import json, os, socket, stat, sys
sock = '/r03/daemon.sock'
info = os.stat(sock)
assert stat.S_ISSOCK(info.st_mode)
assert [info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)] == [0, 999, 0o660]
allow = sys.argv[1] == "allow"
os.setgroups([999] if allow else [])
os.setresgid(3000, 3000, 3000)
os.setresuid(3000, 3000, 3000)
assert os.getuid() == os.geteuid() == 3000
assert os.getgid() == os.getegid() == 3000
assert os.getgroups() == ([999] if allow else [])
with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
    client.settimeout(3)
    try:
        client.connect(sock)
    except PermissionError:
        assert not allow
    else:
        assert allow
        client.sendall(b"GET /_ping HTTP/1.0\r\nHost: localhost\r\n\r\n")
        chunks = []
        while data := client.recv(4096):
            chunks.append(data)
        response = b"".join(chunks)
        assert response.startswith(b"HTTP/1.0 200") and response.rsplit(b"\r\n\r\n", 1)[-1] == b"OK"
print(json.dumps(dict(uid=os.getuid(), gid=os.getgid(), groups=os.getgroups(),
                      read_only_ping=allow, permission_denied=not allow)))
'''

BACKEND_SCRIPT = '''
import socketserver
class Backend(socketserver.BaseRequestHandler):
    def handle(self):
        self.request.sendall(b"isolated-r03-fixture")
with socketserver.TCPServer(("0.0.0.0", 8081), Backend) as service:
    service.serve_forever()
'''

RELAY_SCRIPT = '''
import socket, socketserver
class Relay(socketserver.BaseRequestHandler):
    def handle(self):
        with socket.create_connection(("198.51.100.3", 8081), 3) as upstream:
            data = upstream.recv(1024)
            if data == b"isolated-r03-fixture":
                self.request.sendall(data)
with socketserver.TCPServer(("192.0.2.3", 8081), Relay) as service:
    service.serve_forever()
'''

CLIENT_SCRIPT = '''
import json, os, socket, sys, time
assert os.getuid() == os.geteuid() == os.getgid() == os.getegid() == 3000
for _ in range(20):
    try:
        with socket.create_connection(("192.0.2.3", 8081), 1) as channel:
            channel.settimeout(1)
            assert channel.recv(1024) == b"isolated-r03-fixture"
            break
    except OSError:
        time.sleep(.2)
else:
    raise AssertionError("owned relay never answered")
denied = []
for address in (("198.51.100.3", 8081), ("192.0.2.3", 10911)):
    try:
        with socket.create_connection(address, 1):
            raise AssertionError("direct backend or unforwarded port reached")
    except OSError:
        denied.append(address)
routes = [row.split() for row in open("/proc/net/route").read().splitlines()[1:]]
assert all(row[1] != "00000000" for row in routes)
print(json.dumps(dict(forwarded=True, direct_backend_denied=True, unforwarded_port_denied=True,
                      default_ipv4_route_absent=True, uid=os.getuid(), gid=os.getgid())))
'''


def main():
    require(os.environ.get('GITHUB_ACTIONS') == 'true'
            and os.environ.get('RUNNER_ENVIRONMENT') == 'github-hosted'
            and os.environ.get('RUNNER_OS') == 'Linux' and os.environ.get('RUNNER_ARCH') == 'X64'
            and not os.environ.get('DOCKER_HOST') and not os.environ.get('DOCKER_CONTEXT'),
            'an unmodified GitHub-hosted Linux Docker context is required')
    require(os.environ.get('GITHUB_REF') == 'refs/heads/codex/f07-r03-hosted-overlayfs-20261130',
            'diagnostic branch required')
    run_id, attempt = os.environ['GITHUB_RUN_ID'], os.environ['GITHUB_RUN_ATTEMPT']
    require(all(re.fullmatch('[0-9]+', item) for item in (run_id, attempt)), 'invalid job identity')
    tag = f'f07-r03-hosted:{run_id}-{attempt}'
    daemon = f'f07-r03-daemon-{run_id}-{attempt}'
    volume = f'f07-r03-socket-{run_id}-{attempt}'
    label = 'org.fangcunmount.f07.r03'
    require(daemon not in docker('ps', '-a', '--format', '{{.Names}}').splitlines(), 'daemon name already exists')
    require(volume not in docker('volume', 'ls', '--format', '{{.Name}}').splitlines(), 'volume name already exists')

    def inner(*args, timeout=12):
        return docker('exec', '-e', f'DOCKER_HOST=unix://{SOCKET}', daemon, 'docker', *args, timeout=timeout)

    docker('pull', '--platform', 'linux/amd64', DIND, timeout=150)
    docker('pull', '--platform', 'linux/amd64', PYTHON, timeout=150)
    outer_image = get_one(docker('image', 'inspect', PYTHON))
    docker('tag', PYTHON, tag)
    volume_created = False
    try:
        docker('volume', 'create', '--label', f'{label}={daemon}', volume)
        volume_created = True
        docker('run', '-d', '--name', daemon, '--label', f'{label}={daemon}', '--network', 'none',
               '--privileged', '--mount', f'type=volume,source={volume},target=/r03',
               '--entrypoint', 'dockerd', DIND, '-H', f'unix://{SOCKET}', '--feature', 'containerd-snapshotter=true')
        outer = get_one(docker('inspect', daemon))
        require(outer['HostConfig']['NetworkMode'] == 'none'
                and not outer['HostConfig']['PortBindings']
                and not any(mount['Type'] == 'bind' for mount in outer['Mounts']), 'daemon unexpectedly exposed')
        for _ in range(30):
            try:
                versions = json.loads(inner('version', '--format', '{{json .Server}}'))
                break
            except subprocess.CalledProcessError:
                time.sleep(1)
        else:
            raise RuntimeError('owned nested docker did not start')
        require(versions['Version'] == '29.4.1' and versions['ApiVersion'] == '1.54'
                and (versions['Os'], versions['Arch']) == ('linux', 'amd64'), 'wrong fixture Docker API')
        engine = json.loads(inner('info', '--format', '{{json .}}'))
        require(engine['Driver'] == 'overlayfs'
                and dict(engine['DriverStatus']).get('driver-type') == 'io.containerd.snapshotter.v1',
                'nested engine did not use containerd overlayfs')
        require(not inner('image', 'ls', '-aq') and not inner('ps', '-aq'), 'inner store is not empty')
        docker('exec', daemon, 'chgrp', '999', SOCKET)
        docker('exec', daemon, 'chmod', '0660', SOCKET)
        identities = {}
        for action in ('deny', 'allow'):
            raw = docker('run', '--rm', '--network', 'none', '--read-only',
                         '--mount', f'type=volume,source={volume},target=/r03,readonly',
                         PYTHON, 'python3', '-B', '-c', IDENTITY_CHECK, action)
            identities[action] = json.loads(raw)

        with TemporaryDirectory(dir=os.environ['RUNNER_TEMP']) as scratch:
            archive = Path(scratch) / 'synthetic-image.tar'
            docker('image', 'save', '--platform', 'linux/amd64', '-o', str(archive), tag, timeout=75)
            manifest, config, diff_ids = archive_identity(archive)
            with archive.open('rb') as stream:
                subprocess.run(['docker', 'exec', '-i', '-e', f'DOCKER_HOST=unix://{SOCKET}',
                                daemon, 'docker', 'image', 'load', '--platform', 'linux/amd64'],
                               stdin=stream, capture_output=True, check=True, timeout=90)
        inner_image = get_one(inner('image', 'inspect', tag))
        manifest_image = get_one(inner('image', 'inspect', manifest))
        require(inner_image['RootFS']['Layers'] == outer_image['RootFS']['Layers'] == diff_ids
                and (inner_image['Os'], inner_image['Architecture']) == ('linux', 'amd64'),
                'nested probe image differs')
        require(inner_image['Id'] == manifest_image['Id'] == manifest
                and inner_image['Descriptor']['digest'] == manifest, 'OCI manifest did not bind the loaded image')
        config_check = command('docker', 'exec', '-e', f'DOCKER_HOST=unix://{SOCKET}',
                               daemon, 'docker', 'image', 'inspect', config, check=False)
        if config_check.returncode:
            require(re.search(r'no such image|no such object|not found', config_check.stderr, re.IGNORECASE),
                    'config digest lookup failed for an unexpected reason')
        else:
            require(get_one(config_check.stdout)['Id'] == manifest, 'config digest resolved to another image')
        pinned = inner('create', '--pull', 'never', '--platform', 'linux/amd64', '--user', '3000:3000',
                       '--network', 'none', '--read-only', '--cap-drop', 'ALL', '--security-opt',
                       'no-new-privileges', manifest, 'python3', '--version')
        pinned_info = get_one(inner('container', 'inspect', pinned))
        require(pinned_info['Image'] == pinned_info['ImageManifestDescriptor']['digest'] == manifest
                and pinned_info['State']['Status'] == 'created' and not pinned_info['State']['Running'],
                'created-only container is not pinned to the inspected OCI manifest')
        inner('container', 'rm', pinned)
        bridge = inner('network', 'create', '--driver', 'bridge', '--internal', '--ipv4=true', '--ipv6=false',
                       '--subnet', SELECTED, '-o', f'{MODE}=isolated', 'r03-selected')
        inner('network', 'create', '--driver', 'bridge', '--internal', '--subnet', BACKEND, 'r03-backend')
        bridge_info = get_one(inner('network', 'inspect', bridge))
        require(bridge_info['Internal'] and bridge_info['EnableIPv4'] and not bridge_info['EnableIPv6']
                and bridge_info['Options'][MODE] == 'isolated', 'selected bridge does not satisfy requested mode')
        bridge_address = docker('exec', daemon, 'ip', '-4', 'addr', 'show', 'dev', 'br-'+bridge[:12])
        require(not re.search(r'(?m)^\s*inet\s', bridge_address), 'isolated bridge has an IPv4 gateway address')
        limits = ('--read-only', '--user', '3000:3000', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges')
        inner('run', '--pull', 'never', '-d', '--name', 'r03-backend-http', '--network', 'r03-backend',
              '--ip', PRIVATE_ADDR, *limits, tag, 'python3', '-B', '-c', BACKEND_SCRIPT)
        inner('create', '--pull', 'never', '--name', 'r03-fixed-relay', '--network', 'r03-selected',
              '--ip', FRONT_ADDR, *limits, tag, 'python3', '-B', '-c', RELAY_SCRIPT)
        inner('network', 'connect', 'r03-backend', 'r03-fixed-relay')
        inner('start', 'r03-fixed-relay')
        client = json.loads(inner('run', '--pull', 'never', '--rm', '--network', 'r03-selected', *limits,
                                  tag, 'python3', '-B', '-c', CLIENT_SCRIPT, timeout=20))
        relay = get_one(inner('inspect', 'r03-fixed-relay'))
        require(set(relay['NetworkSettings']['Networks']) == {'r03-selected', 'r03-backend'}
                and not relay['HostConfig']['PortBindings'], 'relay identity or port exposure differs')
        result = {'schema': 'f07-r03-hosted-overlayfs/v1', 'at': datetime.now(timezone.utc).isoformat(),
                  'source': os.environ['GITHUB_SHA'], 'docker': versions['Version'], 'api': versions['ApiVersion'],
                  'storage_driver': engine['Driver'], 'snapshotter': dict(engine['DriverStatus'])['driver-type'],
                  'outer_network_disabled': True, 'socket_identity': identities,
                  'internal_ipv4_isolated_bridge': True, 'bridge_ipv4_address_absent': True,
                  'probe_layers_verified': True, 'probe': client, 'production_access': False,
                  'synthetic_oci_identity': {'manifest': manifest, 'config': config,
                                             'image_id': inner_image['Id'], 'ordered_diff_id_count': len(diff_ids),
                                             'created_image': pinned_info['Image'],
                                             'created_manifest': pinned_info['ImageManifestDescriptor']['digest'],
                                             'config_lookup_resolved': config_check.returncode == 0},
                  'dind_manifest': DIND, 'python_manifest': PYTHON, 'serverd_qualification_completed': False}
    finally:
        # The exact outer objects belong to this disposable workflow only.
        command('docker', 'rm', '-f', '-v', daemon, check=False)
        if volume_created:
            docker('volume', 'rm', volume)
        docker('image', 'rm', tag)
    require(daemon not in docker('ps', '-a', '--format', '{{.Names}}').splitlines()
            and volume not in docker('volume', 'ls', '--format', '{{.Name}}').splitlines(),
            'owned objects remained after cleanup')
    print(json.dumps(result | {'owned_daemon_and_socket_volume_removed': True}, indent=2))


if __name__ == '__main__':
    try:
        main()
    except subprocess.CalledProcessError as error:
        print((error.stderr or '')[-1200:], file=sys.stderr)
        raise
