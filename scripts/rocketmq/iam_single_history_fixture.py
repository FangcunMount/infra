"""Lift the existing broker test into one approved single-history fixture layout."""
from hashlib import sha256
import json


LAYOUTS = {
    'legacy-history': ('domain_event_outbox', 'iam_domain_event_outbox_history',
                       'iam_domain_event_outbox_history', 'rm_outbox'),
    'standard-history': ('rm_outbox', 'iam_rm_outbox_history',
                         'domain_event_outbox', 'iam_rm_outbox_history'),
}
SOURCE = 'd96b3f6a286382394fe81d975c7429c4ce051931'
MARKER = 'M5_IAM_SINGLE_HISTORY '


def prepare(source, directory, layout, revision):
    if layout not in LAYOUTS or revision != SOURCE:
        raise RuntimeError('expected the exact #185 single-history fixture source')
    original, renamed, legacy, standard = LAYOUTS[layout]
    path = source / 'internal/pkg/migration/transaction_broker_host_integration_test.go'
    raw = path.read_bytes()
    program = raw.decode()
    imported = '\t"github.com/FangcunMount/iam/v5/internal/apiserver/container/platform"'
    selected = '\tcatalogConfig, err := eventcatalog.Load("../../../configs/events-m3.yaml")'
    counted = 'db.Table("rm_outbox").Count(&count).Error'
    finished = '\tt.Log(`M3_HOST_RECEIPT '
    for anchor in (imported, selected, counted, finished):
        if program.count(anchor) != 1:
            raise RuntimeError('unexpected exact IAM fixture source')
    program = program.replace(imported, imported +
        '\n\t"github.com/FangcunMount/iam/v5/internal/apiserver/infra/mysql/eventoutbox"')
    program = program.replace(selected, f'''\tif _, err := pool.ExecContext(t.Context(), "RENAME TABLE {original} TO {renamed}"); err != nil {{
        t.Fatal("isolated historical layout setup failed")
    }}
    if err := eventoutbox.CheckTransactionHandoff(t.Context(), db); err != nil {{
        t.Fatal("exact compatibility predicate refused the single historical layout")
    }}
{selected}''')
    program = program.replace(counted, f'db.Table("{standard}").Count(&count).Error')
    receipt = json.dumps({'layout':layout, 'renamed_collection':renamed, 'legacy_table':legacy,
                          'standard_table':standard, 'compatibility_verified':True, 'outbox_rows':0},
                         separators=(',', ':'))
    program = program.replace(finished, f'''\tif err = db.Table("{legacy}").Count(&count).Error; err != nil || count != 0 {{
        t.Fatal("original host notification changed the legacy outbox")
    }}
    t.Log(`{MARKER}{receipt}`)
{finished}''')
    other = directory / 'iam-single-history-fixture.go'
    other.write_text(program)
    overlay = directory / 'iam-single-history-overlay.json'
    overlay.write_text(json.dumps({'Replace': {str(path): str(other)}}))
    return overlay, sha256(raw).hexdigest()


def read_proof(log, layout, original_sha):
    candidates = [line.split(MARKER, 1)[1] for line in log.splitlines() if MARKER in line]
    if len(candidates) != 1:
        raise RuntimeError('single-history success evidence missing')
    receipt = json.loads(candidates[0])
    if receipt['layout'] != layout or receipt['outbox_rows'] != 0 or not receipt['compatibility_verified']:
        raise RuntimeError('single-history success evidence drift')
    return receipt | {'original_test_sha256': original_sha}
