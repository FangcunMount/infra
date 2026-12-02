"""Hosted-only proof of the v4 wait path with the real native-recovery CLI."""
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import os
import subprocess
import sys

from native_recovery_container import (
    NATIVE, TRANSPORT_GATE_MOUNT, TRANSPORT_GATE_PLAN, TRANSPORT_GATE_ROOT, create_args,
)

PUBLIC_BASE = 'docker.io/library/eclipse-temurin:17-jre-jammy@sha256:b3054a20e1a851574cdb1692dd0db5310c647e62214a2a7abecbec1b9e3ae8f1'


def run(*args, timeout=15, check=True):
    result = subprocess.run(args, text=True, capture_output=True, timeout=timeout)
    if check and result.returncode:
        raise RuntimeError(f"{args[0]} failed ({result.returncode}): {result.stderr[-1800:]}")
    return result


def inspect(cid):
    row, = json.loads(run('docker', 'container', 'inspect', cid).stdout)
    return row


def case(image, binary, binary_sha, mode, scratch):
    token = os.urandom(32)
    gate_id = sha256(os.urandom(32)).hexdigest()[:32]
    gate = TRANSPORT_GATE_ROOT / gate_id
    step = sha256(os.urandom(32)).hexdigest()
    name = 'native-container-' + step
    marker = gate / 'ready'
    staging = gate / '.ready-staged'
    args = create_args({'schema': TRANSPORT_GATE_PLAN, 'host': 'fixture-linux', 'network_id': 'none',
                        'image_id': image, 'transport_gate': {
                            'id': gate_id, 'marker_sha256': sha256(token).hexdigest()}},
                       name, ['version'], [(str(gate), TRANSPORT_GATE_MOUNT, False), (str(binary), NATIVE, False)])
    run('sudo', '-n', 'mkdir', '-m', '0755', str(gate))
    cid = None
    try:
        # Reuse the exact candidate entrypoint and mount construction. This
        # diagnostic command has no network, no inputs and no operation locks.
        cid = run('docker', *args).stdout.strip()
        row = inspect(cid)
        assert row['Id'] == cid and row['Name'] == '/' + name
        assert row['Config']['Labels']['native.recovery.step'] == step
        assert row['Config']['User'] == '3000:3000'
        host = row['HostConfig']
        assert host['NetworkMode'] == 'none' and not host['PortBindings']
        assert host['ReadonlyRootfs'] and not host['Privileged'] and host['CapDrop'] == ['ALL']
        assert (host['PidsLimit'], host['Memory'], host['NanoCpus']) == (64, 402653184, 10**9)
        assert not any(m['RW'] for m in row['Mounts'])
        assert str(gate) == next(m['Source'] for m in row['Mounts'] if m['Destination'] == TRANSPORT_GATE_MOUNT)
        run('docker', 'start', cid)
        assert inspect(cid)['State']['Running'] and not run('docker', 'logs', cid).stdout
        if mode == 'valid':
            denied = run('docker', 'exec', cid, '/bin/sh', '-c',
                         'printf unsafe > /run/native-recovery-transport/ready', check=False)
            assert denied.returncode and 'Read-only file system' in denied.stderr
        if mode != 'absent':
            source = scratch / (mode + '.token')
            source.write_bytes(token if mode == 'valid' else b'fixture wrong digest')
            run('sudo', '-n', 'install', '-o', 'root', '-g', 'root', '-m', '0444', str(source), str(staging))
            run('sudo', '-n', 'mv', '--', str(staging), str(marker))
        terminal = int(run('docker', 'wait', cid, timeout=15).stdout.strip())
        state = inspect(cid)['State']
        assert state['Status'] == 'exited' and not state['OOMKilled'] and state['ExitCode'] == terminal
        reported = run('docker', 'logs', cid)
        assert not reported.stderr, f'{mode} exited {terminal}: {reported.stderr[-1800:]}'
        if mode == 'valid':
            version = json.loads(reported.stdout)
            assert terminal == 0 and version['source_sha'] == os.environ['GITHUB_SHA']
            assert version['binary_sha256'] == binary_sha and version['sdk_version'] == 'v0.6.1'
            return {'exit_code': terminal, 'version': version, 'candidate_gate_write_refused': True}
        assert terminal == 78 and not reported.stdout
        return {'exit_code': terminal, 'native_cli_stdout_empty': True}
    finally:
        if cid is not None:
            row = inspect(cid)
            assert row['Name'] == '/' + name and row['Config']['Labels']['native.recovery.step'] == step
            run('docker', 'container', 'rm', '-f', cid)
        for item in (marker, staging):
            if item.exists():
                run('sudo', '-n', 'unlink', str(item))
        run('sudo', '-n', 'rmdir', str(gate))


def main():
    assert os.environ.get('GITHUB_ACTIONS') == 'true' and os.environ.get('GITHUB_REPOSITORY') == 'FangcunMount/infra'
    assert os.environ.get('RUNNER_ENVIRONMENT') == 'github-hosted' and os.environ.get('RUNNER_OS') == 'Linux'
    assert os.environ.get('RUNNER_ARCH') == 'X64' and not any(key in os.environ for key in ('DOCKER_HOST', 'DOCKER_CONTEXT'))
    assert os.environ.get('GITHUB_REF') == 'refs/heads/codex/f07-b02-gate-fixture-20261202'
    binary = Path(sys.argv[1]).resolve(strict=True)
    assert binary.parent == Path(os.environ['RUNNER_TEMP']).resolve(strict=True)
    binary.chmod(0o555)
    binary_sha = sha256(binary.read_bytes()).hexdigest()
    run('docker', 'pull', '--platform', 'linux/amd64', PUBLIC_BASE, timeout=150)
    info, = json.loads(run('docker', 'image', 'inspect', PUBLIC_BASE).stdout)
    assert info['Os'] == 'linux' and info['Architecture'] == 'amd64'
    before = run('docker', 'ps', '-aq', '--no-trunc').stdout.splitlines()
    assert not TRANSPORT_GATE_ROOT.exists()
    run('sudo', '-n', 'mkdir', '-m', '0755', str(TRANSPORT_GATE_ROOT))
    try:
        with TemporaryDirectory(dir=os.environ['RUNNER_TEMP']) as raw:
            modes = {mode: case(info['Id'], binary, binary_sha, mode, Path(raw))
                     for mode in ('valid', 'wrong', 'absent')}
    finally:
        run('sudo', '-n', 'rmdir', str(TRANSPORT_GATE_ROOT))
    assert sorted(before) == sorted(run('docker', 'ps', '-aq', '--no-trunc').stdout.splitlines())
    print(json.dumps({'source': os.environ['GITHUB_SHA'], 'cases': modes, 'network_mode': 'none',
                      'resources_removed': True, 'native_cli_command': 'version',
                      'production_execution_authorized': False}, indent=2))


if __name__ == '__main__':
    main()
