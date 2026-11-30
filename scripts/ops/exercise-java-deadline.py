"""Isolate Docker exec deadline behavior with a synthetic Java 17 process."""
import argparse
import json
from pathlib import Path
import runpy
import subprocess
import tempfile
import time

DOCKER = ["docker", "--host", "unix:///var/run/docker.sock"]
JAVA = "/opt/java/openjdk/bin/java"
JAVA_MEMORY = ["-Xms32m", "-Xmx128m", "-XX:MaxDirectMemorySize=32m"]
DEADLINE = ["timeout", "-k", "1s", "11s"]


def run(*args, timeout=24):
    return subprocess.check_output([*DOCKER, *args], timeout=timeout, text=True).strip()


def inventory():
    return {
        "containers": sorted(run("ps","-aq","--no-trunc").splitlines()),
        "networks": sorted(run("network","ls","-q","--no-trunc").splitlines()),
        "volumes": sorted(run("volume","ls","-q").splitlines()),
    }


def experiment(api, image, classes, mode):
    cid = run("run","-d","--network","none","--memory","384m","--memory-swap","384m","--cpus","1",
              "--label","org.fangcunmount.capacity.fixture=java-deadline",
              "--mount",f"type=bind,src={classes},dst=/probe,readonly","--entrypoint",JAVA,image,
              "-Xmx32m","-XX:ActiveProcessorCount=1","-cp","/probe","org.apache.rocketmq.broker.BrokerStartup")
    child = None
    try:
        info,=json.loads(run("container","inspect",cid))
        pid=info["State"]["Pid"]
        original=api["process_binding"](pid,cid)
        start,path,device,inode=original
        bound=dict(container=cid,pid=pid,starttime_ticks=start,path=path,device=device,inode=inode)
        assert info["HostConfig"]["NetworkMode"] == "none"
        samples=[]
        origin=time.monotonic()

        def sample():
            datum=api["sample"](bound,track_java=True)
            assert "sample_error" not in datum, "initial JVM identity or cgroup drifted"
            roles=datum["java_processes"]
            by_role={item["role"]:item for item in roles["members"]}
            assert by_role["broker_main"]["pid"] == pid
            assert datum["memory_events"]["oom_kill"] == 0 and datum["memory_events"]["oom"] == 0
            probes=tuple((item["pid"],item["starttime_ticks"]) for item in roles["members"] if item["role"]=="offset_fence")
            assert len(probes)<=1, "probe count exceeded the one reviewed launch"
            hit=dict(elapsed=round(time.monotonic()-origin,4),present=len(probes),unavailable=roles["unavailable"],
                     memory_bytes=datum["memory"]["current"])
            samples.append(hit)
            return probes

        started=False
        for _ in range(35):
            try:
                assert not sample()
                started=True
                break
            except KeyError:
                time.sleep(0.08)
        assert started, "fixture main JVM did not become visible"
        origin=time.monotonic()
        samples.clear()
        args=[JAVA,*JAVA_MEMORY,"-XX:ActiveProcessorCount=1","-XX:+UseSerialGC","-cp","/probe",
              "OffsetFenceProbe","unreported-synthetic-argument"]
        command=args if mode=="client-only" else [*DEADLINE,*args]
        child=subprocess.Popen([*DOCKER,"exec",cid,*command],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        identity=()
        disconnected=False
        absence=None
        end=origin+(6 if mode=="client-only" else 15)
        detach=mode in ("client-only","wrapped-disconnect")
        while time.monotonic()<end:
            since=time.monotonic()-origin
            probes=sample()
            if probes:
                assert not identity or probes==identity, "not the same JVM over time"
                identity=probes
            if detach and not disconnected and since>=1.5:
                assert identity and child.poll() is None, "client was not active before simulated timeout"
                child.kill()
                child.wait(timeout=2)
                disconnected=True
            if disconnected and mode=="client-only" and since>=4.5:
                assert probes==identity
                break
            if not probes and identity and since>=11 and (disconnected or child.poll() is not None):
                time.sleep(0.15)
                if not sample():
                    absence=since
                    break
            time.sleep(0.10)
        assert identity and (not detach or disconnected), "synthetic Java process or client timeout not captured"
        if mode=="client-only":
            assert absence is None and samples[-1]["elapsed"]>=4.5 and samples[-1]["present"]==1
        else:
            assert absence is not None and 11<=absence<=14.5, "wrapped JVM did not leave with the container deadline"
            if mode=="wrapped-connected":
                assert child.wait(timeout=1)==137, "TERM-resistant JVM did not exercise the force deadline"
        assert api["process_binding"](pid,cid)==original
        return {
            "mode":mode,"synthetic_offset_fence":True,"network_none":True,
            "broker_main_stayed_up":True,"oom_events":0,"client_disconnected":disconnected,
            "jvm_present_at_end":bool(samples[-1]["present"]),"absence_observed_seconds":absence,
            "elapsed_last_sample_seconds":samples[-1]["elapsed"],"capture_points":len(samples),
            "governed_client_exit":child.returncode if not detach else None,
            "maximum_cgroup_bytes":max(row["memory_bytes"] for row in samples),
        }
    finally:
        if child is not None and child.poll() is None:
            child.kill()
            child.wait(timeout=2)
        run("rm","-f",cid)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sampler",type=Path)
    parser.add_argument("image")
    args=parser.parse_args()
    api=runpy.run_path(str(args.sampler))
    before=inventory()
    results=[]
    try:
        with tempfile.TemporaryDirectory(prefix="qs-java-timeout-") as temporary:
            folder=Path(temporary)
            folder.chmod(0o755)
            normal=folder/"BrokerStartup.java"
            child=folder/"OffsetFenceProbe.java"
            normal.write_text("package org.apache.rocketmq.broker; public class BrokerStartup { public static void main(String[] a) throws Exception { Thread.sleep(120000); } }")
            child.write_text("public class OffsetFenceProbe { public static void main(String[] a) throws Exception { Runtime.getRuntime().addShutdownHook(new Thread(() -> { try { Thread.sleep(30000); } catch (InterruptedException e) {} })); Thread.sleep(90000); } }")
            subprocess.run(["javac","--release","17","-d",temporary,str(normal),str(child)],check=True,timeout=15)
            for mode in ("client-only","wrapped-disconnect","wrapped-connected"):
                results.append(experiment(api,args.image,folder,mode))
    finally:
        assert inventory()==before, "fixture container, network or volume inventory changed"
    print(json.dumps({"schema":"qs-capacity-java-deadline/v1","isolated_fixture":True,
                      "readable_real_broker":False,"formal_capacity_run":False,
                      "deadline_seconds":11,"kill_grace_seconds":1,"inventory_equal":True,
                      "results":results},indent=2))


if __name__ == "__main__":
    main()
