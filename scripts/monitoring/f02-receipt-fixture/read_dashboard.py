"""Read the provisioned dashboard and query its expressions through Grafana."""
import json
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


def from_grafana(targets, start, stop, *, instant):
    payload = {"from": str(start), "to": str(stop), "queries": [
        dict(target, instant=instant, range=not instant, intervalMs=1000, maxDataPoints=20)
        for target in targets
    ]}
    results = json.loads(request(GRAFANA + "/api/ds/query", json.dumps(payload).encode()))["results"]
    measured = {}
    for key, result in results.items():
        assert not result.get("error") and result.get("status", 200) == 200, result
        measured[key] = [value for frame in result.get("frames", ())
                         for i, field in enumerate(frame["schema"]["fields"]) if field["type"] == "number"
                         for value in frame["data"]["values"][i] if value is not None]
    return {target["refId"]: measured.get(target["refId"], []) for target in targets}


def main():
    dashboard = ready(lambda: get(GRAFANA + "/api/dashboards/uid/event-transactions"))["dashboard"]
    assert [panel["id"] for panel in dashboard["panels"]] == list(range(1, 11)), dashboard["panels"]
    panel = dashboard["panels"][-1]
    defaults = panel["fieldConfig"]["defaults"]
    assert defaults["noValue"] == "不可用" and defaults["custom"]["spanNulls"] is False
    targets = panel["targets"]
    assert {target["refId"]: target["expr"] for target in targets} == PANEL_QUERIES
    old, = dashboard["panels"][2]["targets"]
    gaps, = dashboard["panels"][8]["targets"]
    checks = {}
    for phase, pair in ((1, ([], [])), (2, ([7], [0])), (3, ([7], [2])), (4, ([], []))):
        if phase != 1:
            request(f"http://fixture:8080/{phase}", b"")
        ready(lambda: prom("fixture_phase") == [phase])
        assert prom("up") == [1], "scrape failed"
        now = int(time.time() * 1000)
        values = from_grafana(targets, now - 2000, now, instant=True)
        assert [values["A"], values["B"]] == list(pair), (phase, values)
        full = from_grafana([old], now - 2000, now, instant=True)
        assert full[old["refId"]] == [], full
        history = from_grafana([gaps], now - 2000, now, instant=True)
        assert history[gaps["refId"]] == ([] if phase == 4 else [51]), history
        if phase == 3:
            # Grafana aligns range times to its evaluation step. Wait until
            # a range evaluation can include the independently observed scrape.
            def reached_range_step():
                end = int(time.time() * 1000)
                ranged = from_grafana(targets, end - 15000, end, instant=False)
                return ranged["A"][-1:] == [7] and ranged["B"][-1:] == [2]
            ready(reached_range_step)
        checks[str(phase)] = {"verified_subset": values, "unverified": history[gaps["refId"]],
                              "full_awaiting": full[old["refId"]], "up": 1}
    print(json.dumps({"provisioned_panels": 10, "range_query_verified": True, "phases": checks}))


if __name__ == "__main__":
    main()
