"""Read resource counters for a bound, running Linux capacity fixture."""
from argparse import ArgumentParser
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import time


ID = re.compile(r'[a-f0-9]{64}')
PROJECT = re.compile(r'qs-perf-full-[a-f0-9]{12}')
APPLICATIONS = {'api', 'collection', 'worker'}
COMPOSE_DEPS = ('mysql', 'redis', 'mongo', 'nameserver')
CGROUP = Path('/sys/fs/cgroup')
PROC = Path('/proc')
MAX_BROKER_PROCESSES = 128
MAX_COMMAND_BYTES = 16384
JAVA_ROLES = {
    b'org.apache.rocketmq.broker.BrokerStartup': 'broker_main',
    b'OffsetFenceProbe': 'offset_fence',
    b'org.apache.rocketmq.tools.command.MQAdminStartup': 'mqadmin',
}
JAVA_OPTIONS_WITH_VALUE = frozenset((
    b'-cp', b'-classpath', b'--class-path', b'-p', b'--module-path',
    b'--upgrade-module-path', b'--add-modules', b'--add-exports', b'--add-opens',
    b'--add-reads', b'--limit-modules', b'--patch-module',
))


def require(ok, message):
    if not ok:
        raise ValueError(message)


def output(command, *args):
    return subprocess.check_output([*command, *args], timeout=10, text=True)


def process_binding(pid, identity):
    proc = PROC / str(pid)
    _, _, tail = (proc / 'stat').read_text().rpartition(') ')
    start = int(tail.split()[19])
    line, = [line[3:] for line in (proc / 'cgroup').read_text().splitlines() if line.startswith('0::')]
    relative = Path(line)
    require(relative.is_absolute() and '..' not in relative.parts, 'invalid unified cgroup path')
    expected_names = {identity, 'docker-' + identity + '.scope'}
    require(expected_names.intersection(relative.parts), 'process cgroup lacks the bound container ID')
    path = CGROUP / relative.relative_to('/')
    require(path.resolve(strict=True) == path, 'cgroup path differs')
    info = path.stat()
    require(stat.S_ISDIR(info.st_mode), 'cgroup no longer exists')
    return start, str(path), info.st_dev, info.st_ino


def bind(command, ready):
    project = ready['project']
    require(PROJECT.fullmatch(project) and set(ready['containers']) == APPLICATIONS, 'unexpected fixture project or role inventory')
    engine = json.loads(output(command, 'info', '--format', '{{json .}}'))
    require(engine.get('ID') == ready['docker_daemon_id'] and engine.get('OSType') == 'linux'
            and engine.get('CgroupVersion') == '2', 'bound Linux cgroup v2 daemon required')
    owned = {'broker': ready['broker'], **ready['containers']}
    for role in COMPOSE_DEPS:
        cid, = output(command, 'ps', '-q', '--no-trunc', '--filter', f'label=com.docker.compose.project={project}',
                      '--filter', f'label=com.docker.compose.service={role}').split()
        owned[role] = cid
    require(all(ID.fullmatch(cid) for cid in owned.values()) and len(set(owned.values())) == len(owned),
            'expected unique complete fixture IDs')
    inspected = json.loads(output(command, 'inspect', *owned.values()))
    by_id = {item['Id']:item for item in inspected}
    require(by_id.keys() == set(owned.values()), 'Docker readback does not match fixture roles')
    bindings = {}
    for role, cid in owned.items():
        item = by_id[cid]
        state = item['State']
        label = 'org.fangcunmount.f06.fixture' if role in APPLICATIONS else 'com.docker.compose.project'
        require(item['Config']['Labels'].get(label) == project and state['Running']
                and type(state['Pid']) is int and state['Pid'] > 0, 'fixture identity or running state changed')
        if role in set(COMPOSE_DEPS) | {'broker'}:
            require(item['Config']['Labels'].get('com.docker.compose.service') == role, 'unexpected Compose role')
        start, path, device, inode = process_binding(state['Pid'], cid)
        bindings[role] = dict(container=cid, pid=state['Pid'], starttime_ticks=start, path=path,
                              device=device, inode=inode, started_at=state['StartedAt'])
    return bindings


def scalar(path):
    raw = path.read_text().strip()
    return None if raw == 'max' else int(raw)


def counters(path, selected=None):
    values = {}
    for line in path.read_text().splitlines():
        key, number = line.split()
        require(key not in values, 'duplicate cgroup counter')
        if selected is None or key in selected:
            values[key] = int(number)
    return values


def java_role(raw):
    if not raw or len(raw) > MAX_COMMAND_BYTES:
        return 'unclassified'
    executable, *arguments = raw.rstrip(b'\0').split(b'\0')
    if executable.rsplit(b'/', 1)[-1] != b'java':
        return 'unclassified'
    tokens = iter(arguments)
    for option in tokens:
        if option in JAVA_OPTIONS_WITH_VALUE:
            next(tokens, None)
        elif option in (b'-jar', b'-m', b'--module') or option.startswith((b'@', b'--module=')):
            return 'unclassified'
        elif not option.startswith(b'-'):
            return JAVA_ROLES.get(option, 'unclassified')
    return 'unclassified'


def broker_java(path, row):
    try:
        with (path / 'cgroup.procs').open() as file:
            pids = [int(item) for item in file.read(8193).split()]
    except (OSError, ValueError) as error:
        return {'sample_error': type(error).__name__}
    if len(pids) > MAX_BROKER_PROCESSES:
        return {'sample_error': 'process_budget_exceeded'}
    members = []
    unavailable = 0
    for pid in sorted(set(pids)):
        proc = PROC / str(pid)
        try:
            binding = process_binding(pid, row['container'])
            if binding[1:] != (row['path'], row['device'], row['inode']):
                unavailable += 1
                continue
            if (proc / 'comm').read_text().strip() != 'java':
                continue
            with (proc / 'cmdline').open('rb') as file:
                role = java_role(file.read(MAX_COMMAND_BYTES + 1))
            rss, = [int(line.split()[1]) for line in (proc / 'status').read_text().splitlines()
                    if line.startswith('VmRSS:')]
            require(process_binding(pid, row['container']) == binding, 'Java process identity changed during read')
            members.append({'pid':pid, 'starttime_ticks':binding[0], 'role':role, 'rss_kib':rss,
                            'container_initial_process':pid == row['pid']})
        except (OSError, ValueError, IndexError):
            unavailable += 1
    return {'direct_processes':len(set(pids)), 'unavailable':unavailable, 'members':members}


def sample(row, *, track_java=False):
    path = Path(row['path'])
    expected = row['starttime_ticks'], row['path'], row['device'], row['inode']
    try:
        require(process_binding(row['pid'], row['container']) == expected, 'process changed')
        value = {
            'memory': {key: scalar(path / ('memory.' + key)) for key in ('current', 'max')},
            'memory_events': counters(path / 'memory.events'),
            'memory_stats': counters(path / 'memory.stat', {'anon','file','shmem','kernel','slab','pgmajfault'}),
            'cpu_stat': counters(path / 'cpu.stat'),
            'pids_current': scalar(path / 'pids.current'),
        }
        if track_java:
            value['java_processes'] = broker_java(path, row)
        require(process_binding(row['pid'], row['container']) == expected, 'process changed during read')
        return value
    except (OSError, ValueError, IndexError) as exc:
        return {'sample_error': type(exc).__name__}


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--socket', required=True, type=Path)
    parser.add_argument('--interval', type=float, default=1)
    parser.add_argument('--count', type=int)
    parser.add_argument('--ready', type=Path, default=Path('app-ready.json'))
    args = parser.parse_args()
    require(0.2 <= args.interval <= 30 and (args.count is None or 0 < args.count <= 10000), 'invalid polling budget')
    require((CGROUP / 'cgroup.controllers').is_file(), 'Linux cgroup v2 mount required')
    socket = args.socket.resolve(strict=True)
    require(args.socket.is_absolute() and stat.S_ISSOCK(socket.stat().st_mode), 'bound local Unix socket required')
    command = ['env', '-u', 'DOCKER_CONTEXT', '-u', 'DOCKER_HOST', 'docker', '--host', 'unix://' + str(socket)]
    ready_file = args.ready.resolve(strict=True)
    directory = ready_file.parent
    require(not (directory / 'resource-monitor-stop').exists(), 'resource observer is already stopped')
    bindings = bind(command, json.loads(ready_file.read_bytes()))
    with (directory / 'resource-cgroup-binding.json').open('x') as file:
        json.dump(bindings, file, indent=2)
    observed = 0
    with (directory / 'resource-cgroup-samples.jsonl').open('x', buffering=1) as out:
        while not (directory / 'resource-monitor-stop').exists() and (args.count is None or observed < args.count):
            started = time.monotonic()
            when = datetime.now(timezone.utc).isoformat()
            samples = {role: sample(row, track_java=role == 'broker') for role, row in bindings.items()}
            duration = (time.monotonic() - started) * 1000
            out.write(json.dumps(dict(observed_at=when, duration_ms=duration, containers=samples), separators=(',', ':')) + '\n')
            observed += 1
            sentinel = directory / 'resource-monitor-ready'
            if all('memory' in value for value in samples.values()) and not sentinel.exists():
                sentinel.touch(exist_ok=False)
            if args.count is None or observed < args.count:
                time.sleep(max(0.05, args.interval - (time.monotonic() - started)))


if __name__ == '__main__':
    main()
