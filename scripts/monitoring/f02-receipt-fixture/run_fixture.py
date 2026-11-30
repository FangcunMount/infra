"""Provision the exact candidate in isolated hosted Grafana and Prometheus."""
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
GRAFANA = "grafana/grafana@sha256:b71d75d22fbd3b15eecee7bad2f2bb6bea909dfcfbb41baf02c2a5dc73364b62"
PROMETHEUS = "prom/prometheus@sha256:69961df6ffa67598048a31aa2822d61f3c93b91d7db24e44d9bb03f99d520da9"
PYTHON = "python@sha256:a61cbd76a882645de7f91423329fe43a67eed60d7da24f9e5331414bb3618b20"


def docker(*args, timeout=35):
    return subprocess.check_output(("/usr/bin/docker", *args), text=True, timeout=timeout).strip()


def main():
    assert os.environ["RUNNER_ENVIRONMENT"] == "github-hosted" and os.environ["RUNNER_ARCH"] == "X64"
    assert os.environ["GITHUB_REF"] == "refs/heads/codex/f02-native-grafana-20261130"
    dashboard = ROOT / "components/grafana/dashboards/event-transactions.json"
    baseline = (HERE / "base-dashboard.json").read_bytes()
    assert sha256(baseline).hexdigest() == "2647e3e2291e5d31cb190276403a0845268f1a746a6763921af24924e2a509e2"
    assert json.loads(baseline)["panels"] == json.loads(dashboard.read_bytes())["panels"][:9]
    assert sha256(dashboard.read_bytes()).hexdigest() == "d3be47a16c478c5d6aeb9cf648c8378aef19530c5e769350f015f2b045f2cc42"
    version = os.environ["F02_MYSQL"]
    provenance = json.loads((HERE / "snapshots/provenance.json").read_bytes())
    inputs = provenance["cases"][version]
    snapshots = HERE / "snapshots" / version
    for name, digest in inputs["case_sha256"].items():
        assert sha256((snapshots / name).read_bytes()).hexdigest() == digest
    prefix = "f02-coverage-" + os.environ["GITHUB_RUN_ID"] + "-" + os.environ["GITHUB_RUN_ATTEMPT"]
    label = "org.fangcunmount.f02.fixture=" + prefix
    for image in (GRAFANA, PROMETHEUS, PYTHON):
        docker("pull", "--platform", "linux/amd64", image, timeout=180)
    network = docker("network", "create", "--internal", "--label", label, prefix)
    containers = []

    def start(name, image, *args, options=()):
        identifier = docker("run", "-d", "--pull", "never", "--network", network, "--network-alias", name,
                            "--name", prefix + "-" + name, "--label", label, *options, image, *args)
        containers.append(identifier)
        observed, = json.loads(docker("inspect", identifier))
        assert not observed["HostConfig"]["PortBindings"], "fixture exposed a host port"
        assert len(observed["NetworkSettings"]["Networks"]) == 1
        return identifier

    def bind(path, destination):
        return ("--mount", f"type=bind,source={path},target={destination},readonly")

    try:
        with TemporaryDirectory() as private:
            work = Path(private)
            share = work / "provisioning"
            for name in ("dashboards", "datasources"):
                (share / name).mkdir(parents=True, exist_ok=True)
            (share / "dashboards/provider.yml").write_text(
                "apiVersion: 1\nproviders:\n  - name: fixture\n    type: file\n"
                "    options:\n      path: /fixture\n"
            )
            (share / "datasources/prometheus.yml").write_text(
                "apiVersion: 1\ndatasources:\n  - name: fixture\n    type: prometheus\n"
                "    uid: prometheus\n    access: proxy\n    url: http://prometheus:9090\n"
                "    jsonData:\n      httpMethod: GET\n      timeInterval: 1s\n"
            )
            config = work / "prometheus.yml"
            config.write_text("global:\n  scrape_interval: 1s\n  scrape_timeout: 1s\n"
                              "scrape_configs:\n- job_name: qs-apiserver\n"
                              "  static_configs:\n  - targets: ['fixture:8080']\n")
            # Docker mounts only these synthetic files. The two images run as
            # different unprivileged users inside the private fixture.
            for folder in (share, share / "dashboards", share / "datasources"):
                folder.chmod(0o755)
            for file in (config, share / "dashboards/provider.yml", share / "datasources/prometheus.yml"):
                file.chmod(0o644)
            exporter, runner = HERE / "exporter.py", HERE / "read_dashboard.py"
            start("fixture", PYTHON, "python3", "-B", "/test/exporter.py",
                  options=(*bind(exporter, "/test/exporter.py"), *bind(runner, "/test/read_dashboard.py"), *bind(snapshots, "/test/snapshots")))
            prom = start("prometheus", PROMETHEUS, "--config.file=/etc/prometheus/prometheus.yml",
                         "--storage.tsdb.path=/prometheus", options=(
                             *bind(config, "/etc/prometheus/prometheus.yml"), "--tmpfs", "/prometheus:mode=1777"
                         ))
            start("grafana", GRAFANA, options=(
                *bind(share, "/etc/grafana/provisioning"), *bind(dashboard, "/fixture/event-transactions.json"),
                "--tmpfs", "/var/lib/grafana:uid=472,gid=0,mode=0700",
                "-e", "GF_AUTH_ANONYMOUS_ENABLED=true", "-e", "GF_AUTH_ANONYMOUS_ORG_ROLE=Viewer",
                "-e", "GF_USERS_ALLOW_SIGN_UP=false", "-e", "GF_ANALYTICS_REPORTING_ENABLED=false",
                "-e", "GF_ANALYTICS_CHECK_FOR_UPDATES=false",
            ))
            try:
                sha, _ = docker("exec", prom, "sha256sum", "/bin/prometheus").split()
                assert sha == "300e3d0c27c23d0e02b0e86cc9cfd4723a29bd9ec7249118b2f7889633acf24b"
                evidence = json.loads(docker("exec", containers[0], "python3", "-B", "/test/read_dashboard.py", timeout=90))
            except (subprocess.SubprocessError, AssertionError):
                for identifier in containers:
                    print(docker("logs", "--tail", "15", identifier), file=sys.stderr)
                raise
    finally:
        if containers:
            docker("rm", "-f", "-v", *containers)
        docker("network", "rm", network)
    assert not docker("ps", "-aq", "--filter", "label=" + label)
    assert not docker("network", "ls", "-q", "--filter", "label=" + label)
    evidence.update(source=os.environ["GITHUB_SHA"], dashboard_sha256=sha256(dashboard.read_bytes()).hexdigest(),
                    grafana_digest=GRAFANA, prometheus_digest=PROMETHEUS, prometheus_binary_sha256=sha,
                    owned_resources_removed=True, production_access=False, mysql_fixture=version, native_snapshot_source=provenance["qs_source"],
                    original_native_run=provenance["native_run"], original_native_artifact=inputs)
    print(json.dumps(evidence, indent=2))


if __name__ == "__main__":
    main()
