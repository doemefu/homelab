#!/usr/bin/env python3
"""End-to-end test of the log pipeline configuration (homelab#120).

Renders both Helm charts at the versions pinned in infra/playbooks/42_logging.yml
with the values from cluster/values/, starts the pinned Fluent Bit and
VictoriaLogs images with the rendered config, arguments and security settings,
feeds made-up container logs and compares what the store returns:

- only allowlisted containers arrive (no LiteLLM, no unlisted app, not Fluent
  Bit's own log), and lines with client addresses, user names or request content
  are dropped;
- namespace, pod, container, node, stream and time are set, and a line that
  containerd split is joined again;
- no part of a very long line gets past a drop rule;
- records read while the store is down are delivered once it is up.

Runs in CI (job "Test Log Pipeline"). Needs docker, helm 3, sudo (the log files
are root:root 0640 as on a node) and PyYAML.
Exit: 0 = as expected, 1 = a difference or a container that does not work.
"""

import json
import pathlib
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
PLAYBOOK = ROOT / "infra/playbooks/42_logging.yml"
VALUES = {"victoria-logs": "victoria-logs-single.yaml", "fluent-bit": "fluent-bit.yaml"}
NETWORK = "log-pipeline-test"
STORE = "http://127.0.0.1:9428"
PG = "2026-01-01 00:00:00.000 UTC [42] "  # PostgreSQL log_line_prefix

# (namespace, container, stream, line, expected in the store)
LINES = [
    ("apps", "auth-service", "stdout", "auth-service started", True),
    ("apps", "furchert-ch", "stderr", "furchert-ch warning", True),
    ("apps", "device-service", "stdout", "Connected to MQTT broker", True),
    ("apps", "device-service", "stdout", "Control command: topic='t' payload='p'", False),
    ("apps", "postgresql", "stderr", PG + "LOG:  checkpoint complete", True),
    ("apps", "postgresql", "stderr", PG + "ERROR:  relation does not exist", True),
    ("apps", "postgresql", "stderr", PG + "STATEMENT:  SELECT 'content'", False),
    ("apps", "postgresql", "stderr", "\tFROM continuation", False),
    ("apps", "postgresql", "stderr", "a line without a known start", False),
    ("apps", "litellm", "stdout", "litellm line", False),
    ("apps", "open-webui", "stdout", "open-webui line", False),
    ("apps", "mosquitto", "stdout", "mosquitto line", False),
    ("apps", "n8n", "stdout", "n8n line", False),
    ("apps", "mcp-hub", "stdout", "mcp-hub line", False),
    ("apps", "new-app", "stdout", "an app nobody has reviewed", False),
    ("monitoring", "grafana", "stdout", "logger=plugins msg=loaded", True),
    ("monitoring", "grafana", "stdout", "logger=context remote_addr=192.0.2.1 status=200", False),
    ("monitoring", "grafana", "stdout", "logger=auth uname=someone", False),
    ("monitoring", "grafana", "stdout", "", False),
    ("monitoring", "fluent-bit", "stderr", "own log", False),
    ("platform", "cloudflared", "stderr", "ERR dest=https://example.org/path originService=http://x", True),
    ("platform", "cloudflared", "stderr", "ERR dest=https://example.org/path?code=1 originService=http://x", False),
    ("kube-system", "coredns", "stdout", "[INFO] plugin/reload", True),
    ("other", "thing", "stdout", "a namespace that is not listed", False),
]
# Lines that containerd split into parts: (namespace, container, stream, parts, expected in the store)
SPLIT = [
    ("longhorn-system", "longhorn-manager", "stdout", ["first half, ", "second half"], True),
    # Fluent Bit cuts a joined record at 2 MiB. The rest, here about 50 KB, becomes a record of its own without the
    # keyword, small enough for the store to accept it.
    ("apps", "postgresql", "stderr", [PG + "STATEMENT:  SELECT "] + ["x" * 16000] * 134, False),
]


def run(*command, **options):
    return subprocess.run([str(c) for c in command], check=True, text=True, capture_output=True, **options).stdout


def helm_tasks():
    tasks = yaml.safe_load(PLAYBOOK.read_text())[0]["tasks"]
    return {t["kubernetes.core.helm"]["name"]: t["kubernetes.core.helm"] for t in tasks if "kubernetes.core.helm" in t}


def render(task):
    """Return the rendered objects of a release as {kind: object}."""
    output = run(
        "helm", "template", task["name"], task["chart_ref"], "--repo", task["chart_repo_url"],
        "--version", task["chart_version"], "--namespace", task["release_namespace"],
        "--values", ROOT / "cluster/values" / VALUES[task["name"]],
        "--api-versions", "monitoring.coreos.com/v1",
    )
    return {o["kind"]: o for o in yaml.safe_load_all(output) if o}


def pod_name(container):
    return f"{container}-7c9f8d6b5-abcde"


def write_logs(directory):
    """Write the lines in CRI format, as containerd does; return the expected records."""
    start = datetime.now(timezone.utc) - timedelta(minutes=5)
    files, expected = {}, set()
    entries = [(ns, c, stream, [line], keep) for ns, c, stream, line, keep in LINES]
    entries.extend(SPLIT)
    for number, (namespace, container, stream, parts, keep) in enumerate(entries):
        for index, part in enumerate(parts):
            stamp = start + timedelta(seconds=number, microseconds=index + 1)
            flag = "F" if index == len(parts) - 1 else "P"
            local = stamp.astimezone(timezone(timedelta(hours=1)))  # nodes log in local time
            line = f"{local.strftime('%Y-%m-%dT%H:%M:%S.%f')}000+01:00 {stream} {flag} {part}\n"
            files.setdefault((namespace, container), []).append(line)
        if keep:
            expected.add((namespace, pod_name(container), container, "ci-node", stream, "".join(parts), number))
    (directory / "containers").mkdir()
    for (namespace, container), lines in files.items():
        target = directory / "pods" / f"{namespace}_{pod_name(container)}_uid" / container / "0.log"
        target.parent.mkdir(parents=True)
        target.write_text("".join(lines))
        link = directory / "containers" / f"{pod_name(container)}_{namespace}_{container}-{'a1' * 32}.log"
        link.symlink_to(pathlib.Path("/var/log/pods") / target.relative_to(directory / "pods"))
    return expected, start


def query():
    data = urllib.parse.urlencode({"query": "_time:1h *", "limit": 1000}).encode()
    try:
        with urllib.request.urlopen(f"{STORE}/select/logsql/query", data, timeout=5) as response:
            return [json.loads(line) for line in response.read().splitlines()]
    except (urllib.error.URLError, OSError):
        return []


def as_record(row, start):
    stamp = datetime.fromisoformat(row["_time"].replace("Z", "+00:00"))
    fields = [row.get(k) for k in ("namespace", "pod", "container", "node", "stream", "_msg")]
    return (*fields, int((stamp - start).total_seconds()))


def test(work):
    tasks = helm_tasks()
    store = render(tasks["victoria-logs"])["StatefulSet"]["spec"]["template"]["spec"]["containers"][0]
    objects = render(tasks["fluent-bit"])
    collector = objects["DaemonSet"]["spec"]["template"]["spec"]["containers"][0]
    (work / "conf").mkdir()
    for name, content in objects["ConfigMap"]["data"].items():
        (work / "conf" / name).write_text(content)
    host = next(
        line.split()[1] for line in objects["ConfigMap"]["data"]["fluent-bit.conf"].splitlines()
        if line.split()[:1] == ["Host"]
    )
    logs = work / "log"
    logs.mkdir()
    expected, start = write_logs(logs)
    (work / "state").mkdir()
    work.chmod(0o755)
    run("sudo", "chown", "-R", "root:root", logs, work / "state")
    run("sudo", "find", logs / "pods", "-type", "f", "-exec", "chmod", "0640", "{}", "+")

    hardening = ["--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges"]
    run("docker", "network", "create", NETWORK)
    # The collector starts first, so everything is read while the store is still missing.
    run(
        "docker", "run", "--detach", "--name", "fluent-bit", "--network", NETWORK, *hardening,
        "--user", collector["securityContext"]["runAsUser"], "--env", "NODE_NAME=ci-node",
        "--volume", f"{work}/conf:/fluent-bit/etc/conf:ro",
        "--volume", f"{logs}/containers:/var/log/containers:ro",
        "--volume", f"{logs}/pods:/var/log/pods:ro",
        "--volume", f"{work}/state:/var/lib/fluent-bit",
        "--entrypoint", collector["command"][0], collector["image"], *collector["args"],
    )
    time.sleep(20)
    run(
        "docker", "run", "--detach", "--name", "victoria-logs", "--network", NETWORK, *hardening,
        "--network-alias", host, "--user", "1000:2000", "--tmpfs", "/storage:uid=1000,gid=2000",
        "--publish", "127.0.0.1:9428:9428", store["image"], *store["args"],
    )

    deadline = time.time() + 240
    while time.time() < deadline and not expected <= {as_record(row, start) for row in query()}:
        time.sleep(3)
    time.sleep(15)  # anything that should have been dropped gets the chance to show up
    rows = query()
    actual = sorted((as_record(row, start) for row in rows), key=str)
    for record in sorted(expected - set(actual), key=str):
        print(f"missing:    {str(record)[:300]}")
    for record in sorted(set(actual) - expected, key=str):
        print(f"unexpected: {str(record)[:300]}")
    if len(actual) != len(set(actual)):
        print("duplicate records in the store")
    fields = {key for row in rows for key in row}
    extra = fields - {"_time", "_msg", "_stream", "_stream_id", "namespace", "pod", "container", "node", "stream"}
    if extra:
        print(f"unexpected fields: {sorted(extra)}")
    return actual == sorted(expected, key=str) and not extra


def main():
    with tempfile.TemporaryDirectory() as directory:
        work = pathlib.Path(directory)
        passed = False
        try:
            passed = test(work)
        except subprocess.CalledProcessError as error:
            print(f"{error.cmd[0]} failed: {error.stderr}")
        finally:
            if not passed:
                for name in ("fluent-bit", "victoria-logs"):
                    print(f"--- {name}", flush=True)
                    subprocess.run(["docker", "logs", "--tail", "60", name], stderr=subprocess.STDOUT, check=False)
            for name in ("fluent-bit", "victoria-logs"):
                subprocess.run(["docker", "rm", "--force", name], capture_output=True, check=False)
            subprocess.run(["docker", "network", "rm", NETWORK], capture_output=True, check=False)
            subprocess.run(["sudo", "rm", "-rf", work / "log", work / "state"], check=False)
    print("Log pipeline test passed." if passed else "Log pipeline test FAILED.")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
