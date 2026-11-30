"""Read the provisioned dashboard and query its expressions through Grafana."""
from hashlib import sha256
import json
from pathlib import Path
import time
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

GRAFANA = "http://grafana:3000"
PROMETHEUS = "http://prometheus:9090"
PANEL_QUERIES = {
    "A": "qs_server_ai_mq_verified_anchor_commands",
    "B": "qs_server_ai_mq_verified_anchor_awaiting_command_receipts",
}


def request(url, payload=None):
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    with urlopen(Request(url, data=payload, headers=headers), timeout=2) as response:
        return response.read()


def get(url):
    return json.loads(request(url))


def ready(func):
    deadline = time.monotonic() + 60
    while True:
        try:
            result = func()
            if result:
                return result
        except URLError:
            if time.monotonic() >= deadline:
                raise
        if time.monotonic() >= deadline:
            raise TimeoutError("fixture readiness timeout")
        time.sleep(.4)


def prom(query):
    result = get(PROMETHEUS + "/api/v1/query?" + urlencode({"query": query}))
    assert result["status"] == "success" and result["data"]["resultType"] == "vector", result
    return [float(row["value"][1]) for row in result["data"]["result"]]


def grafana_frames(targets, start, stop, *, instant):
    payload = {"from": str(start), "to": str(stop), "queries": [
        dict(target, instant=instant, range=not instant, intervalMs=1000, maxDataPoints=20)
        for target in targets
    ]}
    results = json.loads(request(GRAFANA + "/api/ds/query", json.dumps(payload).encode()))["results"]
    frames = {}
    for key, result in results.items():
        assert not result.get("error") and result.get("status", 200) == 200, result
        frames[key] = result.get("frames", [])
    return {target["refId"]: frames.get(target["refId"], []) for target in targets}


def from_grafana(targets, start, stop, *, instant):
    return {ref_id: [value for frame in frames
                     for i, field in enumerate(frame["schema"]["fields"]) if field["type"] == "number"
                     for value in frame["data"]["values"][i] if value is not None]
            for ref_id, frames in grafana_frames(targets, start, stop, instant=instant).items()}


STAGES = [
    ('empty', [0], [0], [0], [0], [1], [1]),
    ('complete', [3], [2], [2], [0], [1], [1]),
    ('mixed_pending', [2], [1], [], [2], [0], [1]),
    ('mixed_zero', [2], [0], [], [2], [0], [1]),
    ('late_query_failure', [], [], [], [], [0], [1]),
    ('complete', [3], [2], [2], [0], [1], [1]),
    (None, [], [], [], [], [], [0]),
    ('mixed_zero', [2], [0], [], [2], [0], [1]),
]


def epoch_ms():
    return int(time.time() * 1000)


def range_proof(targets, start, gap_start, gap_end, recovery):
    def observed():
        frames = grafana_frames(targets, start, epoch_ms(), instant=False)
        checked = {}
        for ref_id, frames_for_ref in frames.items():
            if not frames_for_ref:
                return None
            frame, = frames_for_ref
            fields = frame['schema']['fields']
            time_field, = [field for field in fields if field['type'] == 'time']
            step = time_field['config']['interval']
            columns = {field['type']: frame['data']['values'][index] for index, field in enumerate(fields)}
            pairs = list(zip(columns['time'], columns['number'], strict=True))
            inside = [value for at, value in pairs if gap_start <= at <= gap_end]
            before = [at for at, value in pairs if at < gap_start and value is not None]
            after = [(at, value) for at, value in pairs if at > gap_end and value is not None]
            if not before or not after:
                return None
            assert not [value for value in inside if value is not None]
            assert after[-1][1] == recovery[ref_id][0]
            assert step > 0 and after[0][0] - before[-1] > step
            checked[ref_id] = dict(step_ms=step, last_before=before[-1], first_after=after[0][0], gap_samples=inside)
        return checked
    return ready(observed)


def main():
    raw_dashboard = ready(lambda: get(GRAFANA + '/api/dashboards/uid/event-transactions'))
    dashboard = raw_dashboard['dashboard']
    panels = {item['id']:item for item in dashboard['panels']}
    assert list(panels) == list(range(1,11))
    defaults = panels[10]['fieldConfig']['defaults']
    assert defaults['noValue'] == '不可用' and defaults['custom']['spanNulls'] is False
    targets = panels[10]['targets']
    assert {target['refId']:target['expr'] for target in targets} == PANEL_QUERIES
    old, = panels[3]['targets']
    gaps, = panels[9]['targets']
    raw_readback = []
    ranges = {}
    gap_hold = {}
    for phase, (case, a, b, full, missing, available, up) in enumerate(STAGES, 1):
        request(f'http://fixture:8080/{phase}', b'')
        expected = {'A':a,'B':b,'full':full,'unverified':missing,'observation_available':available,'up':up}
        marker = [] if case is None else [phase]
        ready(lambda: prom('fixture_phase') == marker and prom('up') == up)

        def read_instant():
            stamp = epoch_ms()
            item = from_grafana(targets, stamp - 2000, stamp, instant=True)
            item.update(full=from_grafana([old], stamp - 2000, stamp, instant=True)[old['refId']],
                        unverified=from_grafana([gaps], stamp - 2000, stamp, instant=True)[gaps['refId']],
                        observation_available=prom('qs_server_ai_mq_observation_available'), up=prom('up'))
            return item if item == expected else None

        actual = ready(read_instant)
        actual.update(phase=phase, case=case or 'http_503')
        if case is not None:
            native = (Path('/test/snapshots') / (case + '.prom')).read_bytes()
            response = request('http://fixture:8080/metrics')
            assert response == native + f'fixture_phase {phase}\n'.encode()
            actual['input_sha256'] = sha256(native).hexdigest()
        raw_readback.append(actual)
        if phase in (4, 6):
            gap_hold[phase + 1] = epoch_ms() - 1500
        if phase in (5, 7):
            start = epoch_ms()
            time.sleep(3.5)
            gap_hold[phase] = (gap_hold[phase], start, epoch_ms())
        if phase in (6, 8):
            start, lo, hi = gap_hold[phase - 1]
            ranges['sql_200' if phase == 6 else 'http_503'] = range_proof(targets, start, lo, hi, actual)

    print(json.dumps(dict(dashboard_uid=dashboard['uid'], panels=len(panels), replay=raw_readback, ranges=ranges),
                     indent=2))


if __name__ == '__main__':
    main()
