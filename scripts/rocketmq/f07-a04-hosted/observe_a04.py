"""Bind the A04 handshake, relay path, and closeout to one reviewed operation."""
import argparse
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import select
import signal
import subprocess
import time

from relay_tcp_path import binding, collect, inspect_container, require, verify

EMPTY_TCP = {'accepted': [], 'outgoing': []}
HOST_ENV = {'PATH': '/usr/bin:/bin', 'LANG': 'C'}
MAX_RECEIPT = 4096


def candidate_identity(plan):
    candidate = plan['candidate']
    item = inspect_container(candidate['id'])
    state = item['State']
    require(item['Id'] == candidate['id'] and item['Image'] == candidate['image']
            and state['Running'] and state['Pid'] == candidate['pid']
            and state['StartedAt'] == candidate['started_at']
            and not item['HostConfig']['PortBindings'], 'candidate process or port exposure changed')
    [network] = item['NetworkSettings']['Networks'].values()
    require(network['NetworkID'] == plan['relay']['ingress']['network_id']
            and network['EndpointID'] == candidate['endpoint_id']
            and network['IPAddress'] == plan['candidate_ipv4'], 'candidate isolation binding changed')
    with Path(f"/proc/{state['Pid']}/ns/net").open('rb') as namespace:
        inode = os.fstat(namespace.fileno()).st_ino
    require(inode == candidate['netns_inode'], 'candidate network namespace changed')
    return candidate


def start_in_namespace(plan, plan_path, digest, ca_path, *, python='/usr/bin/python3'):
    candidate = candidate_identity(plan)
    with Path(f"/proc/{candidate['pid']}/ns/net").open('rb') as namespace:
        descriptor = namespace.fileno()
        require(os.fstat(descriptor).st_ino == candidate['netns_inode'], 'candidate changed before namespace entry')
        argv = ['/usr/bin/nsenter', f'--net=/proc/self/fd/{descriptor}', '--',
                python, '-B', str(Path(__file__).with_name('hold_tls.py')),
                str(plan_path), digest, str(ca_path)]
        return subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, env=HOST_ENV, pass_fds=(descriptor,))


def receive(proc):
    data = bytearray()
    deadline = time.monotonic() + 9
    while not data.endswith(b'\n') and len(data) < MAX_RECEIPT:
        remaining = deadline - time.monotonic()
        require(remaining > 0 and select.select([proc.stdout], [], [], remaining)[0], 'TLS handshake receipt timed out')
        chunk = os.read(proc.stdout.fileno(), MAX_RECEIPT - len(data))
        require(chunk, 'TLS handshake produced no complete receipt')
        data.extend(chunk)
    require(data.endswith(b'\n') and data.count(b'\n') == 1, 'TLS handshake receipt was not a single bounded record')
    return json.loads(data)


def close_probe(proc):
    try:
        proc.stdin.close()
        code = proc.wait(timeout=2)
        return {'exit_code': code, 'forced': False}
    except subprocess.TimeoutExpired:
        proc.kill()
        return {'exit_code': proc.wait(timeout=2), 'forced': True}
    finally:
        proc.stdout.close()


def confirm_closed(observe, before, save):
    deadline = time.monotonic() + 5
    while True:
        after = observe()
        save('relay-after', after)
        require(after['relay_identity'] == before['relay_identity'], 'relay changed before closeout')
        if after['tcp'] == EMPTY_TCP:
            return after
        require(time.monotonic() < deadline, 'relay socket did not clear after closing the TLS probe')
        time.sleep(0.1)


def coordinate(plan, digest, observe, read_candidate, launch, save):
    candidate = read_candidate()
    require(candidate == plan['candidate'], 'candidate differs from reviewed plan')
    before = observe()
    save('relay-before', before)
    require(before['tcp'] == EMPTY_TCP, 'relay already has live connections')
    child = launch()
    evidence = None
    try:
        receipt = receive(child)
        save('client', receipt)
        require(receipt['netns_inode'] == candidate['netns_inode'], 'TLS probe did not enter reviewed candidate namespace')
        during = observe()
        save('relay-during', during)
        require(read_candidate() == candidate and child.poll() is None, 'candidate or TLS hold changed during capture')
        evidence = verify(plan, digest, before, during, receipt)
    finally:
        try:
            close = close_probe(child)
            save('client-close', close)
            after = confirm_closed(observe, before, save)
            require(close == {'exit_code': 0, 'forced': False}, 'TLS probe did not close normally')
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as cleanup_error:
            save('cleanup-refused', {'error_type': type(cleanup_error).__name__, 'reason': str(cleanup_error)})
            if evidence is not None:
                raise
    require(read_candidate() == candidate, 'candidate changed before closeout')
    result = {**evidence, 'candidate': candidate, 'relay_socket_closed': True,
              'closed_at': after['observed_at']}
    save('a04-path-passed', result)
    return result


def validate_plan(plan, ca_path):
    binding(plan)
    candidate = plan['candidate']
    require(re.fullmatch('[a-f0-9]{64}', candidate['id'])
            and re.fullmatch('sha256:[a-f0-9]{64}', candidate['image'])
            and re.fullmatch('[a-f0-9]{64}', candidate['endpoint_id'])
            and all(type(candidate[k]) is int and candidate[k] > 0 for k in ('pid', 'netns_inode')),
            'invalid candidate binding')
    require(0 < ca_path.stat().st_size <= 262144 and sha256(ca_path.read_bytes()).hexdigest() == plan['ca_sha256'],
            'reviewed CA digest differs')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('plan', type=Path)
    parser.add_argument('reviewed_sha256')
    parser.add_argument('ca', type=Path)
    parser.add_argument('output', type=Path, help='new directory under the current private operation directory')
    args = parser.parse_args()
    args.plan = args.plan.resolve(strict=True)
    args.ca = args.ca.resolve(strict=True)
    parent = args.output.parent.resolve(strict=True)
    metadata = parent.stat()
    require(metadata.st_uid == os.geteuid() and metadata.st_mode & 0o077 == 0,
            'output parent must be private and owned by this operator')
    output = parent / args.output.name
    output.mkdir(mode=0o700)

    def save(name, report):
        if name == 'relay-after':
            name += '-' + str(time.monotonic_ns())
        with (output / f'{name}.json').open('x') as stream:
            json.dump(report, stream, indent=2)
            stream.write('\n')

    def terminate(_signum, _frame):
        raise InterruptedError('A04 observer received SIGTERM')

    signal.signal(signal.SIGTERM, terminate)
    try:
        raw = args.plan.read_bytes()
        digest = sha256(raw).hexdigest()
        require(digest == args.reviewed_sha256, 'reviewed plan digest differs')
        plan = json.loads(raw)
        validate_plan(plan, args.ca)
        result = coordinate(plan, digest, lambda: collect(plan, digest), lambda: candidate_identity(plan),
                            lambda: start_in_namespace(plan, args.plan, digest, args.ca), save)
    except (OSError, KeyboardInterrupt, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        save('a04-path-refused', {'verified': False, 'error_type': type(error).__name__,
                                 'reason': str(error), 'observed_at': datetime.now(timezone.utc).isoformat()})
        parser.exit(1, 'A04 path proof refused. See the operation evidence directory.\n')
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    os.umask(0o077)
    main()
