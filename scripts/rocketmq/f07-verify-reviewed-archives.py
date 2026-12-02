"""Re-read the three known hosted artifacts with a read-only Actions token."""
from gzip import GzipFile
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
from zipfile import ZipFile


REPOSITORY = 'FangcunMount/infra'
PRODUCT = '729ec83e2e2fc29fd9a6fce4765ae9f6e4aa7ffe'
INPUTS = {
    'ai': (46851004115, 'c945d1dedb8f293748fc481b354e2978ee1bf736', 'isolated-exercised-recovery-image-'),
    'qs': (46851002846, '5b24a4257b7c64a80a2bd27e1f3046d47b5a5fbf', 'qs-isolated-exercised-recovery-image-'),
    'field': (46851007626, 'a76003c413ccea1f2a35d23d5754a4c83c723a3c', 'f07-field-qualification-image-'),
}
ROOT = Path(__file__).resolve().parents[2]
LAUNCHERS = ('cutover_step.py', 'native_recovery_container.py', 'native_recovery_transport.py', 'start_boundary.py')


def api(suffix):
    data = subprocess.check_output(['gh', 'api', f'repos/{REPOSITORY}/actions/{suffix}'], timeout=30)
    return json.loads(data)


def payloads(path, paths):
    result = {}
    with tarfile.open(path) as archive:
        with archive.extractfile('index.json') as stream:
            descriptor, = json.load(stream)['manifests']
        with archive.extractfile('blobs/' + descriptor['digest'].replace(':', '/')) as stream:
            layers = json.load(stream)['layers']
        for layer in layers:
            with archive.extractfile('blobs/' + layer['digest'].replace(':', '/')) as compressed:
                with tarfile.open(fileobj=compressed, mode='r|*') as tar:
                    for entry in tar:
                        name = entry.name.removeprefix('./')
                        if name in paths:
                            assert entry.isfile() and name not in result and entry.size <= 64 * 1024 * 1024
                            with tar.extractfile(entry) as contents:
                                result[name] = file_digest(contents, 'sha256').hexdigest()
    assert result.keys() == paths
    return result


def verify(kind, run_id, head, prefix, directory):
    run = api(f'runs/{run_id}')
    assert (run['id'], run['head_sha'], run['status'], run['conclusion'], run['event']) == (
        run_id, head, 'completed', 'success', 'workflow_dispatch')
    item, = [artifact for artifact in api(f'runs/{run_id}/artifacts')['artifacts'] if artifact['name'].startswith(prefix)]
    assert item['workflow_run']['id'] == run_id and item['workflow_run']['head_sha'] == head
    path = directory / 'artifact.zip'
    with path.open('xb') as result:
        subprocess.run(['gh','api',f'repos/{REPOSITORY}/actions/artifacts/{item["id"]}/zip'],
                       stdout=result, stderr=subprocess.DEVNULL, timeout=230, check=True)
    with path.open('rb') as stream:
        outer = file_digest(stream, 'sha256').hexdigest()
    assert item['digest'] == 'sha256:' + outer and path.stat().st_size == item['size_in_bytes']
    field = kind == 'field'
    image_tar = 'field-recovery-image.tar.gz' if field else 'exercised-recovery-image.tar.gz'
    manifest_name = 'image-manifest.json' if field else 'exercised-recovery-image.json'
    coordinator_name = 'coordinator.json' if field else 'native-container-coordinator.json'
    with ZipFile(path) as bundle:
        assert bundle.testzip() is None and len(set(bundle.namelist())) == len(bundle.namelist())
        manifest = json.loads(bundle.read(manifest_name))
        coordinator = json.loads(bundle.read(coordinator_name))
        assert manifest['image_id'] == coordinator['image_id']
        assert manifest['source_sha'] == coordinator['source_sha'] == (PRODUCT if field else head)
        assert coordinator['linux_coordinator'] and coordinator['failed_before_native_effect']
        assert coordinator['owned_fixture_cleaned'] and coordinator['production'] is False
        signatures = {}
        if field:
            assert set(bundle.namelist()) == set(LAUNCHERS) | {
                'SHA256SUMS', image_tar, manifest_name, 'image.id', 'version.json', coordinator_name, 'sdk-module.json'}
            for name in LAUNCHERS:
                actual = bundle.read(name)
                expected = subprocess.check_output(['git','show',f'{PRODUCT}:scripts/rocketmq/{name}'], cwd=ROOT/'reviewed-product')
                assert actual == expected
                signatures[name] = sha256(actual).hexdigest()
            version = json.loads(bundle.read('version.json'))
        else:
            assert set(bundle.namelist()) == {image_tar, manifest_name, coordinator_name}
            version = None
        raw = directory / 'image.tar'
        with bundle.open(image_tar) as compressed, GzipFile(fileobj=compressed) as archive, raw.open('xb') as contents:
            shutil.copyfileobj(archive, contents, length=1024 * 1024)
    check = json.loads(subprocess.check_output([
        'python3','-B',str(ROOT/'reviewed-product/tools/rocketmq-native-recovery/image/verify-archive.py'),str(raw),
        '--source',manifest['source_sha'],'--image',manifest['image_id']
    ], timeout=90))
    assert check == manifest
    payload = payloads(raw, {
        'opt/native-recovery/native-managed.jar', 'opt/native-recovery/managed-java.sh',
        'opt/native-recovery/native-recovery'})
    if field:
        assert version['source_sha'] == PRODUCT and version['sdk_version'] == 'v0.6.1'
        assert version['binary_sha256'] == payload['opt/native-recovery/native-recovery']
    return dict(run_id=run_id, artifact_id=item['id'], head_sha=head, image_id=manifest['image_id'],
                source_sha=manifest['source_sha'], archive_sha256=manifest['archive_sha256'], zip_sha256=outer,
                zip_bytes=path.stat().st_size, layers=manifest['layers_verified'],
                launchers=signatures, payload=payload)


def main():
    assert os.environ.get('GITHUB_ACTIONS') == 'true'
    assert os.environ.get('RUNNER_ENVIRONMENT') == 'github-hosted'
    assert os.environ.get('GITHUB_REPOSITORY') == REPOSITORY
    assert os.environ.get('GITHUB_REF') == 'refs/heads/codex/f07-b02-relay-user-archive-ci-20261202'
    verified = {}
    for case, specification in INPUTS.items():
        with tempfile.TemporaryDirectory(prefix='f07-reviewed-archive-') as scratch:
            verified[case] = verify(case, *specification, Path(scratch))
    for component in ('native-managed.jar', 'managed-java.sh'):
        assert len({entry['payload']['opt/native-recovery/' + component] for entry in verified.values()}) == 1
    print(json.dumps(dict(product_sha=PRODUCT, artifacts=verified, production=False), indent=2))


if __name__ == '__main__':
    main()
