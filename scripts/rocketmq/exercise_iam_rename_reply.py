"""Exercise response loss around a single IAM table rename on disposable MySQL."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import threading
import time

ROOT_PASSWORD = "synthetic-f05-root-only"
ACTOR_PASSWORD = "synthetic-f05-rename-only"
OBJECTS = {"domain_event_outbox":"iam_domain_event_outbox_history","rm_outbox":"iam_rm_outbox_history"}
CLIENT_QUERY_ATTRIBUTES = 1 << 27
SOURCES = (
    "000006_add_domain_event_outbox.up.sql",
    "000038_standard_message_outbox.up.sql",
    "000039_reliable_messaging_failure_state.up.sql",
)


def checked(argv, *, raw=None, timeout=30):
    result=subprocess.run(argv,input=raw,capture_output=True,timeout=timeout,check=False)
    if result.returncode:
        raise RuntimeError(f"{argv[0]} isolated fixture returned {result.returncode}: {result.stderr.decode(errors='replace')[-250:]}")
    return result.stdout


def docker(*args, **kwargs):
    return checked(["docker","--host","unix:///var/run/docker.sock",*args],**kwargs)


def inventory():
    return {group:sorted(docker(*args).splitlines()) for group,args in
            (("containers",("ps","-aq","--no-trunc")),("networks",("network","ls","-q","--no-trunc")),
             ("volumes",("volume","ls","-q")))}


def load_packet(stream):
    def exact(n):
        data=b""
        while len(data)<n:
            chunk=stream.recv(n-len(data))
            if not chunk:
                return None
            data+=chunk
        return data
    head=exact(4)
    if head is None:
        return None
    body=exact(int.from_bytes(head[:3],"little"))
    if body is None:
        return None
    return head,body


def exact_query(body, uses_attributes, sql):
    if not body.startswith(b"\x03"):
        return False
    text = body[1:]
    if uses_attributes:
        # This fixture supplies zero attributes and exactly one parameter set.
        if not text.startswith(b"\x00\x01"):
            return False
        text = text[2:]
    return text.strip().removesuffix(b";") == sql.encode()


def rejected_call(port, sql, stage):
    listener=socket.create_server(("127.0.0.1",0))
    listener.settimeout(15)
    listen_port=listener.getsockname()[1]
    mark=threading.Event()
    dropped=threading.Event()
    result={"ddl_client_packets":0,"ddl_forwarded":False,"ok_discarded":False}
    faults=[]

    def observe():
        try:
            downstream,_=listener.accept()
            with downstream, socket.create_connection(("127.0.0.1",port),timeout=12) as upstream:
                downstream.settimeout(12)

                def close_pair():
                    for item in (downstream,upstream):
                        try:
                            item.shutdown(socket.SHUT_RDWR)
                        except OSError:
                            pass

                def send_reply():
                    try:
                        while (reply:=load_packet(upstream)) is not None:
                            header,body=reply
                            if mark.is_set():
                                assert stage=="after-commit" and body[:1]==b"\x00", "expected an actual MySQL DDL OK"
                                result["ok_discarded"]=True
                                dropped.set()
                                close_pair()
                                return
                            downstream.sendall(header+body)
                    except (OSError,AssertionError) as error:
                        if not dropped.is_set():
                            faults.append(type(error).__name__)
                        close_pair()

                reply_thread=threading.Thread(target=send_reply)
                reply_thread.start()
                try:
                    login=load_packet(downstream)
                    assert login is not None and login[0][3]==1 and len(login[1])>=32
                    login_header,login_body=login
                    uses_attributes=bool(int.from_bytes(login_body[:4],"little") & CLIENT_QUERY_ATTRIBUTES)
                    upstream.sendall(login_header+login_body)
                    while (query:=load_packet(downstream)) is not None:
                        header,body=query
                        if exact_query(body,uses_attributes,sql):
                            result["query_attribute_prefix_observed"]=uses_attributes
                            result["ddl_client_packets"]+=1
                            assert result["ddl_client_packets"]==1
                            if stage=="before-dispatch":
                                dropped.set()
                                close_pair()
                                break
                            result["ddl_forwarded"]=True
                            mark.set()
                        upstream.sendall(header+body)
                finally:
                    close_pair()
                    reply_thread.join(timeout=3)
                    assert not reply_thread.is_alive()
        except (OSError, AssertionError) as error:
            if not dropped.is_set():
                faults.append(type(error).__name__)
        finally:
            listener.close()

    observer=threading.Thread(target=observe)
    observer.start()
    actor=subprocess.run(["mysql","--no-defaults","--protocol=TCP","--host=127.0.0.1",f"--port={listen_port}",
                          "--user=executor","--skip-reconnect","--ssl-mode=DISABLED","--get-server-public-key",
                          "--database=iam_fixture","--connect-timeout=5","--execute",sql],
                         env={**os.environ,"MYSQL_PWD":ACTOR_PASSWORD},capture_output=True,timeout=18)
    observer.join(timeout=5)
    assert not observer.is_alive() and not faults, f"isolated proxy did not close cleanly: {faults}"
    codes=[int(match) for match in re.findall(rb"ERROR (\d+)\b",actor.stderr)]
    assert not actor.stdout and dropped.is_set() and result["ddl_client_packets"]==1, (
        f"{stage}: target SQL was not interrupted; mysql result {actor.returncode}, error numbers {codes}")
    assert result["ddl_forwarded"]==result["ok_discarded"]==(stage=="after-commit")
    assert actor.returncode!=0 and len(codes)==1 and codes[0] in (2006,2013), (
        f"{stage}: mysql result {actor.returncode}, error numbers {codes}")
    return result | {"client_exit":actor.returncode,"mysql_client_error":codes[0]}


def root_client(cid,sql,database=True):
    argv=["exec","-i","-e",f"MYSQL_PWD={ROOT_PASSWORD}",cid,"mysql","-uroot","--batch",
          "--skip-column-names","--binary-as-hex","--raw"]
    if database:
        argv.append("iam_fixture")
    return docker(*argv,raw=sql.encode() if isinstance(sql,str) else sql)


def snapshot(cid):
    names=root_client(cid,"SELECT TABLE_NAME FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE() AND TABLE_TYPE='BASE TABLE' ORDER BY TABLE_NAME;").decode().splitlines()
    assert set(names)<=(set(OBJECTS)|set(OBJECTS.values())|{"schema_migrations"})
    assert root_client(cid,"SELECT version,dirty FROM schema_migrations;").strip()==b"45\t0"
    result={}
    for orig,hist in OBJECTS.items():
        observed,=[name for name in (orig,hist) if name in names]
        create=root_client(cid,f"SHOW CREATE TABLE `{observed}`;").split(b"\t",1)[1]
        assert create.startswith(f"CREATE TABLE `{observed}`".encode())
        canonical=create.replace(f"CREATE TABLE `{observed}`".encode(),f"CREATE TABLE `{orig}`".encode(),1)
        rows=root_client(cid,f"SELECT * FROM `{observed}` ORDER BY id;")
        assert rows.strip()
        result[orig]={"name":observed,"ddl_sha256":sha256(canonical).hexdigest(),"rows_sha256":sha256(rows).hexdigest()}
    return result


def setup(cid,migrations):
    root_client(cid,"CREATE DATABASE iam_fixture;",database=False)
    for name in SOURCES:
        root_client(cid,(migrations/name).read_bytes())
    root_client(cid,"""
CREATE TABLE schema_migrations(version INT NOT NULL,dirty BOOLEAN NOT NULL);
INSERT INTO schema_migrations VALUES(45,FALSE);
INSERT INTO domain_event_outbox(event_id,event_type,aggregate_type,aggregate_id,topic_name,payload_json,status,next_attempt_at,published_at)
VALUES('fixture-e1','test-event','fixture','fixture-root','fixture-only','{"status":"known"}','published','2026-11-30','2026-11-30');
INSERT INTO rm_outbox(producer,message_id,destination,event_type,schema_version,scope,content_type,occurred_at,payload,fingerprint,state,next_attempt_at,transport_confirmed_at)
VALUES('fixture','m1','fixture-only','test-event','1','fixture','application/octet-stream','2026-11-30',X'FF00137F',UNHEX(REPEAT('AB',32)),'published','2026-11-30','2026-11-30');
CREATE USER 'executor'@'%' IDENTIFIED BY 'synthetic-f05-rename-only';
""")
    for name in (*OBJECTS,*OBJECTS.values()):
        root_client(cid,f"GRANT ALTER,DROP,CREATE,INSERT ON iam_fixture.`{name}` TO 'executor'@'%';")


def run(version,iam):
    migrations=iam/"internal/pkg/migration/migrations"
    expected=checked(["git","-C",str(iam),"rev-parse","HEAD"]).decode().strip()
    assert expected=="d96b3f6a286382394fe81d975c7429c4ce051931"
    image=f"mysql:{version}"
    before=inventory()
    cid=docker("run","-d","--publish","127.0.0.1::3306","--tmpfs","/var/lib/mysql:rw,size=512m",
              "--memory","1024m","--cpus","2","--env",f"MYSQL_ROOT_PASSWORD={ROOT_PASSWORD}",image).decode().strip()
    try:
        for _ in range(70):
            ready=subprocess.run(["docker","--host","unix:///var/run/docker.sock","exec","-e",f"MYSQL_PWD={ROOT_PASSWORD}",
                                  cid,"mysql","-uroot","-N","-e","SELECT VERSION()"],capture_output=True,timeout=4)
            if ready.returncode==0 and ready.stdout.startswith(version.encode()):
                exposure=docker("port",cid,"3306/tcp").decode().strip()
                if exposure.startswith("127.0.0.1:") and exposure.count(":")==1:
                    port=int(exposure.split(":")[1])
                    try:
                        with socket.create_connection(("127.0.0.1",port),timeout=0.5):
                            break
                    except OSError:
                        pass
            time.sleep(1)
        else:
            raise RuntimeError("disposable MySQL did not start on the expected loopback listener")
        exact=ready.stdout.decode().strip()
        setup(cid,migrations)
        base=snapshot(cid)
        records=[]
        for source,history in OBJECTS.items():
            for direction,old,new in (("forward",source,history),("rollback",history,source)):
                for stage in ("before-dispatch","after-commit"):
                    observed=rejected_call(port,f"RENAME TABLE `{old}` TO `{new}`",stage)
                    after=snapshot(cid)
                    assert after=={k:(v | {"name":(old if stage=="before-dispatch" else new)}) if k==source else v
                                   for k,v in base.items()}, "the independent catalog or retained rows differ"
                    records.append({"object":source,"direction":direction,"cut":stage,"observed_name":after[source]["name"],
                                    "independent_new_connection":True,"other_object_and_ledger_unchanged":True,
                                    "all_definitions_and_rows_verified":True,**observed})
        assert snapshot(cid)==base
        image_id=docker("inspect","-f","{{.Image}}",cid).decode().strip()
    finally:
        docker("rm","-fv",cid)
        assert inventory()==before, "fixture objects remain"
    return {"fixture":True,"mysql_version":exact,"image_id":image_id,"iam_source":expected,
            "ddl_source_sha256":{name:sha256((migrations/name).read_bytes()).hexdigest() for name in SOURCES},
            "loopback_only":True,"production_tls_used":False,"fixtures_removed":True,"scenarios":records}


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version",choices=("8.0.36","8.4.13"))
    parser.add_argument("iam",type=Path)
    opts=parser.parse_args()
    print(json.dumps(run(opts.version,opts.iam),indent=2))
