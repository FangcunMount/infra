import base64
import json
import struct
from types import SimpleNamespace
import unittest

from f07_stock_timeout_evidence import (
    ENTRY, FIRST_FILE, MAX_QUEUE_RECORDS, REVIVE_CURSOR, STORE, TOPIC, capture, queue_entries,
)
from test_readable_pop_record import fixture


PROJECT = 'rocketmq-m2-123456789abc'
BROKER = PROJECT + '-broker-1'
CONTAINER = 'a' * 64
IMAGE = 'sha256:' + 'c' * 64
ENV = dict(GITHUB_ACTIONS='true', RUNNER_OS='Linux', RUNNER_ENVIRONMENT='github-hosted')
IDENTITY = dict(t='private-topic', c='private-group', q=1, so=10, pt=100000, bn='broker-a')


class StockFixture:
    def __init__(self, bodies, cursor=0):
        self.index_path = f'{STORE}/consumequeue/{TOPIC}/0/{FIRST_FILE}'
        self.commitlog = f'{STORE}/commitlog/{FIRST_FILE}'
        self.raw = {}
        self.calls = []
        self.cursor_reads = 0
        self.index_reads = 0
        self.scrapes = 0
        self.cursor_after = cursor
        self.cursor = cursor
        self.changed_index = False
        self.wrong_image = False
        self.metrics_change = False
        self.broker_restarted = False
        self.inspect_count = 0
        prefix = []
        for position, (tag, document) in enumerate(bodies):
            physical = (position + 1) * 1024
            payload = bytearray(fixture(tag=tag, body=document))
            struct.pack_into('>qq', payload, 20, position, physical)
            self.raw[(self.commitlog, physical)] = bytes(payload)
            prefix.append(ENTRY.pack(physical, len(payload), 0))
        self.index = b''.join(prefix).ljust((MAX_QUEUE_RECORDS + 1) * ENTRY.size, b'\x00')
        self.sample = dict(offset_buffer=0, checkpoint_buffer=0, timing=0, timer_series_present=True,
                           revive_lag={str(q): len(bodies) - cursor - 1 if q == 0 else 0 for q in range(8)},
                           raw_sha256='e' * 64)
        self.proof = {'go': {'baseline_timeout': {'last_sample': self.sample}}}

    def run(self, command, *, timeout):
        self.calls.append(command)
        if command == ['docker', 'inspect', BROKER]:
            self.inspect_count += 1
            labels = {'com.docker.compose.project': PROJECT, 'com.docker.compose.service': 'broker'}
            row = dict(Id=CONTAINER, Image='wrong' if self.wrong_image else IMAGE, Config={'Labels': labels},
                       State=dict(Running=True, StartedAt='other' if self.broker_restarted and self.inspect_count > 1 else 't0'))
            return SimpleNamespace(stdout=json.dumps([row]))
        assert command[:5] == ['docker', 'exec', CONTAINER, 'sh', '-ec']
        path, offset, size = command[-3], int(command[-2]), int(command[-1])
        if path == self.index_path:
            self.index_reads += 1
            raw = bytes(len(self.index)) if self.changed_index and self.index_reads > 1 else self.index
        elif path == STORE + '/config/consumerOffset.json':
            self.cursor_reads += 1
            position = self.cursor if self.cursor_reads == 1 else self.cursor_after
            raw = ('{"offsetTable":{"'+REVIVE_CURSOR+'":{0:'+str(position)+'}}}').encode()
        else:
            raw = self.raw[(path, offset)]
        return SimpleNamespace(stdout=base64.b64encode(raw[:size]).decode())

    def read(self, required):
        assert required
        self.scrapes += 1
        altered = {'timing': 1} if self.metrics_change and self.scrapes > 1 else {}
        return self.sample | altered

    def capture(self, env=ENV):
        return capture(self.run, self, BROKER, PROJECT, IMAGE, env)


def ck(**changes):
    return ('ck', IDENTITY | dict(n=2, d=[0, 2]) | changes)


def ack(**changes):
    return ('ack', IDENTITY | dict(ao=12) | changes)


class StockTimeoutEvidenceTest(unittest.TestCase):
    def test_matches_single_and_batch_ack_without_exporting_raw_metadata(self):
        sample = StockFixture([ck(), ack(), ('bAck', IDENTITY | {'aol': [10, 12]})])
        result = sample.capture()
        rows = result['queues']['0']['tail_records']
        self.assertEqual(len(rows), 2)
        self.assertEqual({row['relation'] for row in rows}, {'ack_after_committed_checkpoint'})
        self.assertEqual({row['record']['physical_offset'] for row in rows}, {2048, 3072})
        self.assertEqual({row['checkpoint']['queue_offset'] for row in rows}, {0})
        self.assertEqual(result['queues']['0']['persisted_cursor'], 0)
        self.assertEqual(result['queues']['0']['exclusive_end'], 3)
        self.assertNotIn('private', json.dumps(result))

    def test_unmatched_duplicate_coverage_and_new_checkpoint_keep_distinct_uncertainty(self):
        for bodies, cursor, relation in (
            ([ck(), ack(pt=999)], 0, 'unmatched_ack'),
            ([ck(), ck(), ack()], 1, 'ambiguous_checkpoint'),
            ([ck(), ack(ao=11)], 0, 'checkpoint_coverage_mismatch'),
            ([ck(), ck(pt=999)], 0, 'uncommitted_checkpoint'),
        ):
            with self.subTest(relation=relation):
                row, = StockFixture(bodies, cursor).capture()['queues']['0']['tail_records']
                self.assertEqual(row['relation'], relation)
                self.assertNotIn('checkpoint_identity_sha256', row)

    def test_rejects_drift_and_wrong_runtime(self):
        for changes, reason in (
            ({'cursor_after': 1}, 'boundary_changed'),
            ({'changed_index': True}, 'consumequeue_changed'),
            ({'metrics_change': True}, 'boundary_changed'),
            ({'broker_restarted': True}, 'boundary_changed'),
            ({'wrong_image': True}, 'broker_identity'),
        ):
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, reason):
                sample = StockFixture([ck(), ack()])
                sample.__dict__.update(changes)
                sample.capture()

    def test_stale_persisted_cursor_and_read_error_cannot_explain_original_lag(self):
        sample = StockFixture([ck(), ack()])
        sample.sample['revive_lag']['0'] = 2
        with self.assertRaisesRegex(ValueError, 'cannot_explain'):
            sample.capture()
        sample = StockFixture([ck(), ack()])
        path = (sample.commitlog, 2048)
        sample.raw[path] = sample.raw[path][:-1]
        with self.assertRaisesRegex(ValueError, 'short_read'):
            sample.capture()

    def test_bounds_and_hosted_guard_before_read(self):
        full = ENTRY.pack(100, 100, 0) * (MAX_QUEUE_RECORDS + 1)
        with self.assertRaisesRegex(ValueError, 'bounded_nonempty'):
            queue_entries(full)
        with self.assertRaisesRegex(ValueError, 'first_consumequeue'):
            queue_entries(full[:-1])
        sample = StockFixture([ck(), ack()])
        with self.assertRaisesRegex(ValueError, 'hosted_isolated'):
            sample.capture(ENV | {'DOCKER_HOST': 'fixture.invalid'})
        self.assertFalse(sample.calls)


if __name__ == '__main__':
    unittest.main()
