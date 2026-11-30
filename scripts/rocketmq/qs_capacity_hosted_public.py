"""Pull and start public dependencies of the QS capacity fixture on a disposable runner."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from time import monotonic, sleep

from qs_capacity_fixture_host import Binding


BRANCH = 'refs/heads/codex/qs-capacity-standalone-20261130'
DOCKER = None
LABEL = 'org.fangcunmount.qs.public-capacity-preflight'
ROOT = Path(__file__).resolve().parent


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def docker(*args, timeout=15, check=True):
    require(DOCKER is not None, 'explicit owned daemon required')
    return subprocess.run([*DOCKER, *args], capture_output=True, text=True, timeout=timeout, check=check)


def only(result):
    row, = json.loads(result.stdout)
    return row


def usable_disk(path):
    if os.access(path, os.X_OK):
        return shutil.disk_usage(path).free
    p = subprocess.run(['sudo', '-n', 'df', '-B1', '--output=avail', path], check=True,
                       capture_output=True, text=True, timeout=5)
    return int(p.stdout.strip().splitlines()[-1])


def wait(command, name):
    deadline = monotonic() + 60
    while monotonic() < deadline:
        if docker(*command, timeout=5, check=False).returncode == 0:
            return
        sleep(0.5)
    raise RuntimeError(f'public {name} fixture did not become ready')


def probe_prometheus(cid):
    deadline = monotonic() + 30
    while monotonic() < deadline:
        state = json.loads(docker('inspect', '--format', '{{json .State}}', cid).stdout)
        if not state['Running'] or state['Pid'] <= 0:
            log = docker('logs', '--tail', '12', cid, check=False)
            raise RuntimeError(f'public Prometheus exited during startup: {log.stdout}{log.stderr}')
        command = ['sudo', '-n', '/usr/bin/nsenter', '--target', str(state['Pid']), '--net', '--',
                   '/usr/bin/curl', '--noproxy', '*', '--fail', '--silent', '--max-time', '2',
                   'http://127.0.0.1:9090/-/ready']
        check = subprocess.run(command, capture_output=True, timeout=4)
        if check.returncode == 0:
            return
        sleep(0.5)
    raise RuntimeError('public Prometheus readiness failed from its own network namespace')


START = {
    'mysql': (('--memory', '960m', '--cpus', '1', '--tmpfs', '/var/lib/mysql:rw,size=768m',
               '-e', 'MYSQL_ALLOW_EMPTY_PASSWORD=yes'),
              ('--innodb-buffer-pool-size=128M', '--skip-log-bin', '--skip-networking')),
    'mongo': (('--memory', '768m', '--tmpfs', '/data/db:rw,size=512m',
               '--tmpfs', '/data/configdb:rw,size=64m'),
              ('mongod', '--bind_ip', '127.0.0.1', '--replSet', 'm1dev', '--wiredTigerCacheSizeGB', '0.25')),
    'redis': (('--tmpfs', '/data:rw,size=128m'), ('redis-server', '--save', '', '--appendonly', 'no')),
    'prometheus': (('--tmpfs', '/prometheus:size=96m,mode=1777',), ()),
}


def probe(name, cid):
    exec_args = ('exec', cid)
    if name == 'mysql':
        boot = ('logs', cid)
        deadline = monotonic() + 60
        while monotonic() < deadline and 'MySQL init process done' not in docker(*boot).stdout:
            sleep(0.5)
        require(monotonic() < deadline, 'public mysql initialization did not finish')
        wait((*exec_args, 'mysql', '--protocol=socket', '-uroot', '-Nse', 'SELECT 1'), name)
    elif name == 'mongo':
        base = (*exec_args, 'mongosh', '--quiet', '--eval')
        wait((*base, 'if (db.adminCommand({ping:1}).ok !== 1) quit(1)'), name)
        docker(*base, 'if (rs.initiate({_id:"m1dev",members:[{_id:0,host:"127.0.0.1:27017"}]}).ok !== 1) quit(1)')
        wait((*base, 'if (!db.hello().isWritablePrimary) quit(1)'), name)
    elif name == 'redis':
        wait((*exec_args, 'sh', '-ec', '[ "$(redis-cli ping)" = PONG ]'), name)
    else:
        probe_prometheus(cid)


def main():
    global DOCKER
    env = os.environ
    require(env.get('GITHUB_ACTIONS') == 'true' and env.get('RUNNER_ENVIRONMENT') == 'github-hosted'
            and env.get('RUNNER_OS') == 'Linux' and env.get('RUNNER_ARCH') == 'X64'
            and env.get('GITHUB_REF') == BRANCH and not env.get('DOCKER_HOST') and not env.get('DOCKER_CONTEXT'),
            'public probe requires its dedicated GitHub-hosted Linux x64 job')
    run, attempt = env['GITHUB_RUN_ID'], env['GITHUB_RUN_ATTEMPT']
    require(all(re.fullmatch('[0-9]+', item) for item in (run, attempt)), 'invalid synthetic job identity')
    owner = run + '-' + attempt
    images = json.loads((ROOT / 'qs-capacity-public-images.json').read_bytes())
    require(set(images) == set(START), 'exactly four public images are expected')
    binding = Binding.load(env['QS_CAPACITY_HOST_BINDING'])
    require(binding.verified() == 'amd64', 'formal Linux binding refused the owned daemon')
    DOCKER = binding.command()
    engine = json.loads(docker('info', '--format', '{{json .}}').stdout)
    require(engine['ID'] != env['QS_SYSTEM_ENGINE_ID'] and engine['DockerRootDir'] == env['QS_OWNED_DOCKER_ROOT'],
            'bound fixture is not the independent daemon')
    require(engine['Driver'] == 'overlayfs'
            and ['driver-type', 'io.containerd.snapshotter.v1'] in engine['DriverStatus'],
            'expected containerd overlayfs image store')
    require(engine['CgroupVersion'] == '2', 'expected real cgroup v2')
    require(engine['OSType'] == 'linux' and engine['Architecture'] == 'x86_64', 'unexpected engine platform')
    store = engine['DockerRootDir']
    scratch = env['RUNNER_TEMP']
    initial_free = {key: usable_disk(path) for key, path in (('docker', store), ('scratch', scratch))}
    rows = {}
    for name, expected in images.items():
        ref = expected['registry_ref']
        require(ref.startswith('docker.io/') and ref.rpartition('@')[2] == expected['manifest'],
                'the public reference is not manifest pinned')
        before = monotonic()
        docker('pull', '--platform', 'linux/amd64', ref, timeout=145)
        readback = only(docker('image', 'inspect', ref))
        require((readback['Os'], readback['Architecture']) == ('linux', 'amd64')
                and any(tag.rpartition('@')[2] == expected['manifest'] for tag in readback['RepoDigests'])
                and readback['Id'] in (expected['config'], expected['manifest']), 'unexpected public image identity')
        rows[name] = {'manifest': expected['manifest'], 'engine_id': readback['Id'], 'size_bytes': readback['Size'],
                      'pull_seconds': round(monotonic() - before, 3)}
    after_pulls = {key: usable_disk(path) for key, path in (('docker', store), ('scratch', scratch))}

    containers = {}
    try:
        for name, (options, command) in START.items():
            cid = docker('run', '-d', '--name', f'qs-capacity-public-{owner}-{name}', '--label', f'{LABEL}={owner}',
                         '--platform', 'linux/amd64', '--pull', 'never', '--network', 'none', *options,
                         images[name]['registry_ref'], *command).stdout.strip()
            containers[name] = cid
            obj = only(docker('container', 'inspect', cid))
            require(obj['Config']['Labels'][LABEL] == owner and obj['Image'] == rows[name]['engine_id']
                    and obj['HostConfig']['NetworkMode'] == 'none' and not obj['HostConfig']['PortBindings'],
                    'a dependency started on an unexpected container or network')
        for name, cid in containers.items():
            start = monotonic()
            probe(name, cid)
            rows[name]['ready'] = True
            rows[name]['probe_seconds'] = round(monotonic() - start, 3)
        stats = docker('stats', '--no-stream', '--format', '{{json .}}', *containers.values(), timeout=10)
        readings = {item['Name']: item['MemUsage'] for item in map(json.loads, stats.stdout.splitlines())}
        for name, cid in containers.items():
            match = only(docker('container', 'inspect', cid))
            require(match['State']['Running'] and not match['State']['OOMKilled'], 'public dependency stopped unexpectedly')
            rows[name]['memory_sample'] = readings[match['Name'].removeprefix('/')]
        after_start = {key: usable_disk(path) for key, path in (('docker', store), ('scratch', scratch))}
    finally:
        for cid in reversed(containers.values()):
            docker('rm', '-f', '-v', cid)
    require(not docker('ps', '-aq').stdout.strip(), 'owned probe contains a leftover container')
    print(json.dumps({
        'schema': 'qs-capacity-hosted-public/v1', 'source': env['GITHUB_SHA'],
        'cpu_count': len(os.sched_getaffinity(0)), 'engine_memory_bytes': engine['MemTotal'],
        'engine_version': engine['ServerVersion'], 'engine_driver': engine['Driver'],
        'isolated_binding_verified': True, 'distinct_system_daemon': True,
        'cgroup_version': engine['CgroupVersion'], 'containerd_overlayfs': True,
        'all_images_native_amd64': True, 'port_bindings': 0,
        'free_bytes': {'before_pulls': initial_free, 'after_pulls': after_pulls, 'after_start': after_start},
        'images': rows, 'owned_containers_removed': True, 'private_inputs_transferred': False,
        'production_access': False, 'formal_capacity_run_executed': False,
    }, indent=2))


if __name__ == '__main__':
    main()
