"""Read revive metadata from the owned disposable stock Broker after a POP timeout."""
import base64
import json
import re
import struct
import time

from final_image_candidate import ci_guard
from f07_ack_tail_evidence import FIRST_FILE, STORE, TOPIC, decode_system_record, digest, match_ack, unique

ENTRY = struct.Struct('>qiq')
MAX_QUEUE_RECORDS = 128
MAX_CAPTURE_RECORDS = 128
SEGMENT_LIMIT = 128 * 1024 * 1024
CURSOR_FILE_LIMIT = 256 * 1024
IDENTITY_FIELDS = ('t', 'c', 'q', 'so', 'pt', 'bn')
REVIVE_CURSOR = TOPIC + '@CID_RMQ_SYS_REVIVE_GROUP'


def queue_entries(raw):
    if len(raw) != (MAX_QUEUE_RECORDS + 1) * ENTRY.size:
        raise ValueError('first_consumequeue_range_not_fully_read')
    values = list(ENTRY.iter_unpack(raw))
    while values and values[-1] == (0, 0, 0):
        values.pop()
    if len(values) > MAX_QUEUE_RECORDS or not values:
        raise ValueError('bounded_nonempty_revive_index_required')
    if any(not (0 <= offset < SEGMENT_LIMIT and 91 <= size <= 65536 and offset + size <= SEGMENT_LIMIT)
           for offset, size, _ in values):
        raise ValueError('unreadable_revive_index_or_commitlog_segment')
    return values


def classify(records, cursor):
    matched = []
    checkpoints = {}
    for summary, document in records:
        if summary['queue_offset'] > cursor or summary['kind'] != 'ck':
            continue
        key = tuple(document.get(field) for field in IDENTITY_FIELDS)
        if all(type(value) in (int, str) for value in key):
            checkpoints.setdefault(key, []).append((summary, document))
    for summary, document in records:
        if summary['queue_offset'] <= cursor:
            continue
        row = {'record': summary, 'relation': 'uncommitted_checkpoint'}
        if summary['kind'] in ('ack', 'bAck'):
            row['relation'] = 'unmatched_ack'
            key = tuple(document.get(field) for field in IDENTITY_FIELDS)
            candidates = checkpoints.get(key, []) if all(type(value) in (int, str) for value in key) else []
            if len(candidates) > 1:
                row['relation'] = 'ambiguous_checkpoint'
            elif len(candidates) == 1:
                checkpoint, body = candidates[0]
                try:
                    binding = match_ack(body, document, summary['kind'])
                except (KeyError, TypeError, ValueError):
                    row['relation'] = 'checkpoint_coverage_mismatch'
                else:
                    row.update(relation='ack_after_committed_checkpoint', checkpoint=checkpoint,
                               checkpoint_identity_sha256=binding)
        matched.append(row)
    return matched


def capture(run, observe, broker, project, image, env):
    ci_guard(env)
    if not re.fullmatch(r'rocketmq-m2-[a-f0-9]{12}', project) or broker != project + '-broker-1':
        raise ValueError('owned_stock_project_required')
    timeout = observe.proof.get('go', {}).get('baseline_timeout')
    if not timeout or not timeout['last_sample'] or not any(timeout['last_sample']['revive_lag'].values()):
        return {'state': 'not_applicable'}
    last = timeout['last_sample']
    deadline = time.monotonic() + 25

    def invoke(arguments):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError('stock_capture_deadline_exceeded')
        return run(['docker', *arguments], timeout=min(4, remaining)).stdout

    def identity():
        item, = json.loads(invoke(['inspect', broker]))
        labels = item['Config']['Labels']
        if (labels.get('com.docker.compose.project') != project
                or labels.get('com.docker.compose.service') != 'broker'
                or item['Image'] != image or not item['State']['Running']
                or not re.fullmatch('[a-f0-9]{64}', item['Id'])):
            raise ValueError('owned_stock_broker_identity_required')
        return {'id': item['Id'], 'image': item['Image'], 'started_at': item['State']['StartedAt']}

    owned = identity()

    def read(path, offset, size):
        result = invoke(['exec', owned['id'], 'sh', '-ec',
                         'test -f "$1" && test ! -L "$1" || exit 1; dd if="$1" iflag=skip_bytes,count_bytes skip="$2" count="$3" status=none | base64',
                         'stock-revive', path, str(offset), str(size)])
        return base64.b64decode(''.join(result.split()), validate=True)

    def cursors():
        raw = read(STORE + '/config/consumerOffset.json', 0, CURSOR_FILE_LIMIT + 1)
        if not raw or len(raw) > CURSOR_FILE_LIMIT:
            raise ValueError('bounded_persisted_offsets_required')
        doc = json.loads(re.sub(rb'([,{]\s*)([0-7])(\s*:)', rb'\1"\2"\3', raw), object_pairs_hook=unique)
        return doc['offsetTable'][REVIVE_CURSOR], digest(raw)

    def same_gauges(left, right):
        return all(left[key] == right[key] for key in
                   ('offset_buffer', 'checkpoint_buffer', 'timing', 'timer_series_present', 'revive_lag'))

    first = observe.read(last['timer_series_present'])
    if not same_gauges(last, first):
        raise ValueError('terminal_metrics_changed_before_capture')
    prior_cursors, prior_hash = cursors()
    queues = {}
    total_records = 0
    indexes = {}
    for number, lag in first['revive_lag'].items():
        if lag == 0:
            continue
        index = f'{STORE}/consumequeue/{TOPIC}/{number}/{FIRST_FILE}'
        raw_index = read(index, 0, (MAX_QUEUE_RECORDS + 1) * ENTRY.size)
        entries = queue_entries(raw_index)
        total_records += len(entries)
        if total_records > MAX_CAPTURE_RECORDS:
            raise ValueError('bounded_stock_metadata_scan_required')
        cursor = prior_cursors.get(number)
        if type(cursor) is not int or not -1 <= cursor < len(entries) or len(entries) - cursor - 1 != lag:
            raise ValueError('persisted_cursor_cannot_explain_live_revive_lag')
        decoded = []
        for position, (physical, size, _) in enumerate(entries):
            raw = read(f'{STORE}/commitlog/{FIRST_FILE}', physical, size)
            if len(raw) != size:
                raise ValueError('stock_revive_commitlog_short_read')
            decoded.append(decode_system_record(raw, queue=int(number), queue_offset=position, physical_offset=physical))
        indexes[index] = raw_index
        queues[number] = {'persisted_cursor': cursor, 'exclusive_end': len(entries),
                          'consumequeue_prefix_sha256': digest(raw_index), 'tail_records': classify(decoded, cursor)}
    for index, raw_index in indexes.items():
        if read(index, 0, len(raw_index)) != raw_index:
            raise ValueError('stock_revive_consumequeue_changed')
    later_cursors, later_hash = cursors()
    last_seen = observe.read(last['timer_series_present'])
    if (any(prior_cursors.get(q) != later_cursors.get(q) for q in queues)
            or not same_gauges(first, last_seen) or identity() != owned):
        raise ValueError('stock_revive_capture_boundary_changed')
    return {'state': 'captured', 'broker': owned, 'terminal_sample_sha256': last['raw_sha256'],
            'persisted_offsets_sha256': [prior_hash, later_hash], 'queues': queues,
            'read_only': True, 'production_access': False}
