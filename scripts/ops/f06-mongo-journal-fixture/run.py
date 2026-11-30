"""Replay the once-only ServerC guard on an isolated MongoDB 7.0.31 replica set."""
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import io
import json
import multiprocessing
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

from catalog_identity import catalog_bytes, catalog_sha256

HERE = Path(__file__).resolve().parent
IMAGE = "mongo@sha256:a8f480ae7d56f04302f9eb2e00ac2e41f7bbb7ff040730bbdc3a008d6b1fd50c"
COMMAND = {
    "renameCollection": "qs.rm_outbox",
    "to": "qs.qs_rm_outbox_history",
    "dropTarget": False,
    "writeConcern": {"w": "majority", "j": True, "wtimeout": 5000},
    "maxTimeMS": 1000,
}


def encode(value):
    return json.dumps(value, separators=(",", ":")).encode()


def docker(*args, timeout=30, data=None, stdin=None, stdout=subprocess.PIPE):
    result = subprocess.run(("/usr/bin/docker", *args), timeout=timeout, input=data, stdin=stdin,
                            stdout=stdout, stderr=subprocess.PIPE)
    if result.returncode:
        raise RuntimeError(f"fixture Docker {args[0]} failed: {result.stderr.decode(errors='replace')[-250:]}")
    return result.stdout


def guardable(cid, name, label):
    entry, = json.loads(docker("inspect", "--type", "container", cid))
    cfg = entry["HostConfig"]
    assert entry["Id"] == cid and entry["Name"] == "/" + name
    assert entry["Config"]["Labels"]["org.fangcunmount.f06.journal"] == label
    assert cfg["NetworkMode"] == "none" and not any(cfg[key] for key in ("Binds", "PortBindings", "Privileged"))
    assert set(cfg["Tmpfs"]) == {"/data/db", "/data/configdb"}
    assert not any(item["Type"] in ("bind", "volume") for item in entry["Mounts"])
    return [cid, entry["Image"], entry["State"]["StartedAt"], entry["RestartCount"]]


class FixtureOS:
    # The fixture supplies ServerC scope without invoking any production host.
    @staticmethod
    def geteuid():
        return 0

    def __getattr__(self, key):
        return getattr(os, key)


class FixtureHostname:
    def read_text(self):
        return "serverc"


def scope(root, cid, name, op):
    sys.argv[:] = ["protection_helpers.py", op, "fixture"]
    context = {}
    exec(compile((HERE / "protection_helpers.py").read_bytes(), "protection_helpers.py", "exec"), context)

    def path(value):
        return FixtureHostname() if value == "/etc/hostname" else Path(value)

    def local_docker(*args, **options):
        if args[0] != "exec" or args[1 + (args[1] == "-i")] != cid:
            raise ValueError("ServerC helpers may reach only the owned container")
        guardable(cid, name, op)
        return docker(*args, **options)

    context.update(ROOT=root, SOURCE_ID=cid, os=FixtureOS(), Path=path,
                   source=lambda: guardable(cid, name, op), docker=local_docker, catalog_sha256=catalog_sha256,
                   catalog_bytes=catalog_bytes)
    return context


def mongo(cid, raw):
    return json.loads(docker("exec", "-i", cid, "/usr/bin/mongosh", "--nodb", "--quiet", "--norc",
                             "--file", "/dev/stdin", data=raw.encode()))


def wait_mongo(cid, condition):
    test = "const a=new Mongo('mongodb://127.0.0.1:27017/?directConnection=true').getDB('admin');"
    deadline = time.monotonic() + 35
    while time.monotonic() < deadline:
        try:
            if mongo(cid, test + "print(JSON.stringify(!!(" + condition + ")));"):
                return
        except RuntimeError:
            time.sleep(0.4)
    raise TimeoutError("isolated MongoDB did not become ready")


def execute_guard(context, packet):
    context["PACKET"] = packet
    exec(compile((HERE / "rename-guard-remote.py").read_bytes(), "rename-guard-remote.py", "exec"), context)


def worker(root, cid, name, op, packet, barrier, results):
    context = scope(root, cid, name, op)
    local_docker = context["docker"]

    def send(*args, **options):
        data = options["data"]
        if b'const result=admin.runCommand({"renameCollection"' in data:
            consumed = json.loads((root / (op + ".consumed")).read_bytes())
            assert consumed["command"] == packet["command"] and consumed["approval_sha256"] == packet["approval_sha256"]
            outcome = json.loads(local_docker(*args, **options))
            results.put(("database_result", outcome))
            raise TimeoutError("simulated lost response after Mongo committed")
        raw = local_docker(*args, **options)
        barrier.wait(timeout=15)
        return raw

    context["docker"] = send
    try:
        execute_guard(context, packet)
    except FileExistsError:
        results.put(("duplicate_consume_refused", True))
    except TimeoutError as error:
        results.put(("lost_response", str(error)))
    except Exception as error:
        results.put(("unexpected", f"{type(error).__name__}: {error}"))


def fixture(root, cid, name, op):
    context = scope(root, cid, name, op)
    auth = context["AUTH"]
    indexes = json.loads((HERE / "index-migration.json").read_bytes())
    specs = next(item["indexes"] for item in indexes if item.get("createIndexes") == "rm_outbox")
    result = mongo(cid, context["NO_AUTH"] + r"""
      admin.createUser({user:process.env.MONGO_INITDB_ROOT_USERNAME,
         pwd:process.env.MONGO_INITDB_ROOT_PASSWORD,roles:[{role:'root',db:'admin'}]});
      print(JSON.stringify({user:true}));""")
    assert result == {"user": True}
    result = mongo(cid, auth + "const indexes=" + json.dumps(specs) + r""";
      const db=admin.getSiblingDB('qs'),wc={w:'majority',j:true,wtimeout:5000};
      if(db.runCommand({create:'rm_outbox',writeConcern:wc}).ok!==1) quit(22);
      if(db.runCommand({createIndexes:'rm_outbox',indexes,writeConcern:wc}).ok!==1) quit(23);
      print(JSON.stringify(db.runCommand({insert:'fixture_keep',documents:[{_id:'sentinel',value:'retain'}],writeConcern:wc})));
    """)
    assert result["ok"] == 1 and "writeConcernError" not in result
    before = context["snapshot"](cid, True)
    assert len(before["rm_outbox"]["indexes"]) == 6 and before["rm_outbox"]["bson"]["documents"] == 0
    assert before["fixture_keep"]["bson"]["documents"] == 1
    context["save"]("source.json", before)
    with (root / "qs-mongo.archive.gz").open("xb") as dump:
        context["read_source"]("--db=qs", "--archive", "--gzip", "--quiet", stdout=dump)
        dump.flush()
        os.fsync(dump.fileno())
    primary = mongo(cid, auth + r"""
      const digest=x=>require('crypto').createHash('sha256').update(EJSON.stringify(x,{relaxed:false})).digest('hex');
      const h=admin.runCommand({hello:1});const a=admin.runCommand({connectionStatus:1,showPrivileges:true}).authInfo;
      const grants=a.authenticatedUserPrivileges.map(r=>[JSON.stringify(r.resource),[...r.actions].sort()]);
      grants.sort((x,y)=>x[0].localeCompare(y[0]));
      print(JSON.stringify({primary:digest([h.setName,h.primary,h.topologyVersion.processId,h.electionId,h.setVersion]),
        account:digest([a.authenticatedUsers,grants])}));""")
    (root / "review").mkdir()
    expiry = (datetime.now(timezone.utc) + timedelta(seconds=95)).isoformat()
    context["save"]("review/window.json", {"operation": op, "latest_forward_start": expiry})
    context["save"]("review/site.json", {"fixture_only": True})
    baseline_sha = context["lookup_file"]("source.json")["sha256"]
    context["save"]("review/backup-proof.json", {"input_bytes_sha256": {"source": baseline_sha}})
    packet = dict(
        expires=expiry, approval_sha256=sha256(b"fixture only").hexdigest(),
        window_sha256=context["lookup_file"]("review/window.json")["sha256"],
        site_sha256=context["lookup_file"]("review/site.json")["sha256"],
        backup_proof_sha256=context["lookup_file"]("review/backup-proof.json")["sha256"],
        source_sha256=baseline_sha, archive_sha256=context["lookup_file"]("qs-mongo.archive.gz")["sha256"],
        mongo_container_identity=context["source"](), command=dict(COMMAND, comment=op),
        primary_sha256=primary["primary"], account_sha256=primary["account"], dispatch_attempted=True,
    )
    try:
        execute_guard(scope(root, cid, name, op), dict(packet, expires=datetime.now(timezone.utc).isoformat()))
    except AssertionError:
        assert not (root / (op + ".consumed")).exists()
    else:
        raise AssertionError("expired approval reached a database command")

    fork = multiprocessing.get_context("fork")
    queue, barrier = fork.Queue(), fork.Barrier(2)
    children = [fork.Process(target=worker, args=(root, cid, name, op, packet, barrier, queue)) for _ in range(2)]
    for child in children:
        child.start()
    events = [queue.get(timeout=30) for _ in range(3)]
    for child in children:
        child.join(timeout=8)
        assert child.exitcode == 0
    assert sorted(key for key, _ in events) == ["database_result", "duplicate_consume_refused", "lost_response"], events
    replies = dict(events)
    assert replies["database_result"] == {"ok": 1, "code": 0, "writeConcernError": False}, replies
    consumed = root / (op + ".consumed")
    assert consumed.is_file() and not (root / "rename-response.json").exists()
    consumed_sha = sha256(consumed.read_bytes()).hexdigest()

    try:
        execute_guard(scope(root, cid, name, op), packet)
    except AssertionError as error:
        assert str(error) == "approval already consumed" and sha256(consumed.read_bytes()).hexdigest() == consumed_sha
    else:
        raise AssertionError("retry reached a fresh database command")
    def observe():
        observer = scope(root, cid, name, op)
        observer["PACKET"] = packet
        with redirect_stdout(io.StringIO()) as stream:
            exec(compile((HERE / "rename-outcome-remote.py").read_bytes(), "rename-outcome-remote.py", "exec"), observer)
        return json.loads(stream.getvalue())

    observed = observe()
    assert all(receipt["oplog_span"]["anchorPresent"] and receipt["oplog_span"]["descending"]
               for receipt in (observed["before"], observed["after"])), observed
    assert all(receipt["oplog_span"]["otherCommittedRenames"] == 0 for receipt in (observed["before"], observed["after"])), observed
    assert observed["outcome"] == "history-ready-for-independent-review" and observed["response"] is None
    assert observed["consumed_sha256"] == consumed_sha
    old_entry, = observed["after"]["renames"]
    assert old_entry["uuid"] == before["rm_outbox"]["uuid"] and old_entry["noDropTarget"]
    current = context["snapshot"](cid, True)
    assert current["fixture_keep"] == before["fixture_keep"]
    hist = current["qs_rm_outbox_history"]
    assert hist["uuid"] == before["rm_outbox"]["uuid"] and hist["bson"]["documents"] == 0
    assert catalog_bytes({"indexes": hist["indexes"]}) == catalog_bytes({"indexes": before["rm_outbox"]["indexes"]})
    reverse = {
        "renameCollection": COMMAND["to"], "to": COMMAND["renameCollection"],
        "dropTarget": False, "writeConcern": COMMAND["writeConcern"],
    }
    assert mongo(cid, auth + "print(JSON.stringify(admin.runCommand("+json.dumps(reverse)+")));")["ok"] == 1
    assert context["snapshot"](cid, True) == before
    reverse_observed = observe()
    assert reverse_observed["outcome"] == "hold-other-namespace-rename"
    assert reverse_observed["after"]["oplog_span"]["otherCommittedRenames"] == 1

    # Push the consumed bound out of the 512-record projection without touching
    # the QS namespace, using only this local disposable replica-set database.
    churn = mongo(cid, auth + r"""
        const i=admin.getSiblingDB('fixture_churn');
        const result=i.runCommand({insert:'churn',documents:[{_id:1,n:0}],writeConcern:{w:1}});
        if(result.ok!==1)quit(30);
        for(let n=1;n<=530;n++) {
          const r=i.runCommand({update:'churn',updates:[{q:{_id:1},u:{$set:{n}}}],writeConcern:{w:1}});
          if(r.ok!==1||r.nModified!==1)quit(31);
        }
        const r=i.runCommand({update:'churn',updates:[{q:{_id:1},u:{$set:{n:531}}}],
           writeConcern:{w:'majority',j:true,wtimeout:5000}});
        if(r.ok!==1||r.nModified!==1||r.writeConcernError)quit(32);
        print(JSON.stringify({writes:532}));
    """)
    assert churn == {"writes": 532}
    rolled = observe()
    assert rolled["outcome"] == "hold-incomplete-oplog-coverage" and rolled["after"]["scanned"] == 512
    assert rolled["after"]["oplog_span"]["anchorPresent"] is False
    assert sha256(consumed.read_bytes()).hexdigest() == consumed_sha
    return dict(expired_refused_before_consumption=True, simultaneous_guard_processes=2,
                readbacks={"majority":observed,"reverse":reverse_observed,"rolled":rolled},
                pre_rename_anchor=json.loads(consumed.read_bytes())["before_rename_applied_optime"],
                fixture_churn_writes=churn["writes"],
                exclusive_consumption_records=1, successful_server_commands=1, majority_matching_entries=1,
                response_lost_and_never_persisted=True, replay_refused=True, preserved_target_uuid_and_indexes=True,
                retained_document_unchanged=True, outcome=observed["outcome"], consume_sha256=consumed_sha,
                before_catalog_sha256=catalog_sha256(before), after_catalog_sha256=catalog_sha256(current))


def main():
    assert os.environ["RUNNER_ENVIRONMENT"] == "github-hosted" and os.environ["RUNNER_ARCH"] == "X64"
    assert os.environ["GITHUB_REF"] == "refs/heads/codex/f06-mongo-oplog-coverage-20261201"
    assert not os.environ.get("DOCKER_HOST") and not os.environ.get("DOCKER_CONTEXT")
    op = datetime.now(timezone.utc).strftime("f06-mongo-%Y%m%dt%H%M%Sz")
    name = op + "-journal-test"
    docker("pull", "--platform", "linux/amd64", IMAGE, timeout=160)
    layers = json.loads(docker("image", "inspect", "--format", "{{json .RootFS.Layers}}", IMAGE))
    assert layers == json.loads((HERE / "expected-rootfs.json").read_bytes())
    os.environ["MONGO_INITDB_ROOT_USERNAME"] = "fixture-root"
    os.environ["MONGO_INITDB_ROOT_PASSWORD"] = secrets.token_urlsafe(24)
    cid = docker("run", "-d", "--name", name, "--label", "org.fangcunmount.f06.journal=" + op,
                 "--platform", "linux/amd64", "--pull", "never", "--network", "none",
                 "--memory", "768m", "--cpus", "1", "--tmpfs", "/data/db:size=512m",
                 "--tmpfs", "/data/configdb:size=32m", "-e", "MONGO_INITDB_ROOT_USERNAME",
                 "-e", "MONGO_INITDB_ROOT_PASSWORD", "--entrypoint", "/usr/bin/mongod", IMAGE,
                 "--bind_ip", "127.0.0.1", "--replSet", "f06fixture", "--wiredTigerCacheSizeGB", "0.25").decode().strip()
    try:
        wait_mongo(cid, "a.runCommand({ping:1}).ok===1")
        assert mongo(cid, "const a=new Mongo('mongodb://127.0.0.1:27017/?directConnection=true').getDB('admin'); "
                          "print(JSON.stringify(a.runCommand({replSetInitiate:{_id:'f06fixture',"
                          "members:[{_id:0,host:'127.0.0.1:27017'}]}})));")["ok"] == 1
        wait_mongo(cid, "a.runCommand({hello:1}).isWritablePrimary&&a.version()==='7.0.31'")
        with TemporaryDirectory(prefix=name + "-") as directory:
            result = fixture(Path(directory), cid, name, op)
    finally:
        guardable(cid, name, op)
        docker("rm", "-f", "-v", cid)
    assert not docker("ps", "-aq", "--filter", "label=org.fangcunmount.f06.journal=" + op).strip()
    print(json.dumps(dict(result, source=os.environ["GITHUB_SHA"], mongo="7.0.31", image=IMAGE,
                          production_connections=0, owned_fixture_removed=True), indent=2))


if __name__ == "__main__":
    main()
