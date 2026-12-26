#!/usr/bin/env python3
"""Render the CI runner charts as playbook 56 deploys them and check the result (homelab#420).

The Helm values of the two chart tasks are Jinja expressions in infra/playbooks/56_ci_runner.yml. This script reads
those expressions from the playbook and evaluates them with Ansible itself, so nothing here can drift from what the
playbook does. It covers every entry of ci_runner_repositories, also the ones that are switched off:

- image, command, securityContext and volume mounts of the shared values file survive the merge;
- the runner pod has the sizes of its entry, and max_runners pods fill the namespace's ResourceQuota exactly;
- the anti-affinity names the runner namespace of another entry and the label ARC sets on runner pods;
- the init container is there, is no larger than the runner, and its script fails closed (it is run here);
- controller and listener stay off the runner's node, and no Role reaches beyond the entry's two namespaces;
- the playbook loops over the enabled entries only.

Runs in CI (job "Test CI Runner Charts"). Needs helm 3, kustomize, internet access, bash and timeout, and a Python with
ansible-core (which brings PyYAML).
Exit: 0 = as expected, 1 = a difference or a failed command.
"""

import json
import os
import pathlib
import re
import socket
import subprocess
import sys
import threading
import tempfile

import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.plugins.loader import init_plugin_loader
from ansible.template import Templar

ROOT = pathlib.Path(__file__).resolve().parent.parent
PLAYBOOK = ROOT / "infra/playbooks/56_ci_runner.yml"
RUNNER_VALUES = ROOT / "cluster/values/gha-runner-scale-set.yaml"
UNITS = {"": 1, "m": 0.001, "Mi": 2**20, "Gi": 2**30}

init_plugin_loader()
LOADER = DataLoader()
PLAY = LOADER.load_from_file(str(PLAYBOOK), trusted_as_template=True)[0]
PLAY_VARS = {**PLAY["vars"], "playbook_dir": str(PLAYBOOK.parent), "helm_binary": "helm"}

problems = []


def check(name, actual, expected):
    if actual != expected:
        problems.append(f"{name}: expected {expected!r}, got {actual!r}")


def template(value, **variables):
    return Templar(loader=LOADER, variables={**PLAY_VARS, **variables}).template(value)


def quantity(text):
    number, unit = re.fullmatch(r"([\d.]+)(\D*)", str(text)).groups()
    return round(float(number) * UNITS[unit], 3)


def render(task, item):
    """Return the objects of the chart that `task` deploys for repository `item`."""
    args = template(task["kubernetes.core.helm"], item=item, **task.get("vars", {}))
    with tempfile.NamedTemporaryFile("w", suffix=".json") as values:
        json.dump(args["values"], values)
        values.flush()
        output = subprocess.run(
            ["helm", "template", args["name"], args["chart_ref"], "--version", args["chart_version"],
             "--namespace", args["release_namespace"], "--values", values.name],
            check=True, text=True, stdout=subprocess.PIPE,
        ).stdout
    return [o for o in yaml.safe_load_all(output) if o]


def only(objects, kind):
    found = [o for o in objects if o["kind"] == kind]
    check(f"number of {kind} objects", len(found), 1)
    return found[0]


def quota(item):
    output = subprocess.run(
        ["kustomize", "build", ROOT / "cluster/ci-runner" / item["name"]],
        check=True, text=True, stdout=subprocess.PIPE,
    ).stdout
    objects = [o for o in yaml.safe_load_all(output) if o]
    namespaces = {o["metadata"]["name"] for o in objects if o["kind"] == "Namespace"}
    check(f"{item['name']}: namespaces", namespaces, {item["system_namespace"], item["runner_namespace"]})
    found = only(objects, "ResourceQuota")
    check(f"{item['name']}: quota namespace", found["metadata"]["namespace"], item["runner_namespace"])
    return found["spec"]["hard"]


def check_rbac(item, objects):
    """No cluster-wide rights; every Role is in the entry's namespaces, and only the controller gets rights."""
    name = f"{item['name']}: RBAC"
    namespaces = {item["system_namespace"], item["runner_namespace"]}
    controller = ("ServiceAccount", "arc-controller", item["system_namespace"])
    check(f"{name} cluster-wide", [o["metadata"]["name"] for o in objects if o["kind"].startswith("ClusterRole")], [])
    roles = [o for o in objects if o["kind"] in ("Role", "RoleBinding")]
    check(f"{name} exists", bool(roles), True)
    for role in roles:
        label = f"{name} {role['kind']} {role['metadata']['name']}"
        check(f"{label} in the entry's namespaces", role["metadata"]["namespace"] in namespaces, True)
        if role["kind"] == "RoleBinding":
            check(f"{label} roleRef", role["roleRef"]["kind"], "Role")
            subjects = [(s["kind"], s["name"], s.get("namespace")) for s in role["subjects"]]
            check(f"{label} subjects", subjects, [controller])


def check_off_runner_node(name, pod):
    """The pod must not be able to run on mba2, where the runner pods are."""
    terms = pod["affinity"]["nodeAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"]["nodeSelectorTerms"]
    rule = {"key": "kubernetes.io/hostname", "operator": "NotIn", "values": ["mba2"]}
    check(f"{name}: every node selector term excludes mba2", [rule in t["matchExpressions"] for t in terms], [True])


def check_controller(item, objects):
    name = f"{item['name']}: controller"
    values = yaml.safe_load((ROOT / "cluster/values/gha-runner-scale-set-controller.yaml").read_text())
    pod = only(objects, "Deployment")["spec"]["template"]["spec"]
    container = pod["containers"][0]
    check(f"{name} image tag", container["image"].partition(":")[2], values["image"]["tag"])
    check(f"{name} affinity", pod["affinity"], values["affinity"])
    check_off_runner_node(name, pod)
    check(f"{name} securityContext", container["securityContext"], values["securityContext"])
    check(f"{name} resources", container["resources"], values["resources"])
    check(f"{name} watches", f"--watch-single-namespace={item['runner_namespace']}" in container["args"], True)


def check_runner(item, repositories, objects):
    name = item["name"]
    values = yaml.safe_load(RUNNER_VALUES.read_text())
    shared = values["template"]["spec"]
    scale_set = only(objects, "AutoscalingRunnerSet")
    pod = scale_set["spec"]["template"]["spec"]
    check(f"{name}: namespace", scale_set["metadata"]["namespace"], item["runner_namespace"])
    check(f"{name}: maxRunners", scale_set["spec"]["maxRunners"], item["max_runners"])
    check(f"{name}: GitHub URL", scale_set["spec"]["githubConfigUrl"], f"https://github.com/{item['github_repository']}")
    check(f"{name}: GitHub Secret", scale_set["spec"]["githubConfigSecret"], "github-app")
    subjects = [s for o in objects if o["kind"] == "RoleBinding" for s in o["subjects"]]
    controller = {"kind": "ServiceAccount", "name": "arc-controller", "namespace": item["system_namespace"]}
    check(f"{name}: the controller's service account is bound", controller in subjects, True)
    check(f"{name}: listenerTemplate", scale_set["spec"]["listenerTemplate"], values["listenerTemplate"])
    check_off_runner_node(f"{name}: listener", scale_set["spec"]["listenerTemplate"]["spec"])
    check(f"{name}: number of containers and volumes", (len(pod["containers"]), len(pod["volumes"])), (1, 1))

    # Everything of the shared file is still there. Only resources, sizeLimit and affinity are new.
    container = dict(pod["containers"][0])
    resources = container.pop("resources", None)
    check(f"{name}: container", container, shared["containers"][0])
    for key in ("image", "command", "securityContext", "volumeMounts"):
        check(f"{name}: container has {key}", bool(container.get(key)), True)
    check(f"{name}: image digest", bool(re.search(r":[\d.]+@sha256:[0-9a-f]{64}$", container.get("image", ""))), True)
    for key in ("nodeSelector", "priorityClassName", "securityContext", "automountServiceAccountToken"):
        check(f"{name}: pod {key}", pod.get(key, "missing"), shared[key])

    check(f"{name}: init containers", pod.get("initContainers"), shared["initContainers"])
    init = shared["initContainers"][0]
    check(f"{name}: init container image", init["image"], container.get("image"))
    check(f"{name}: init container securityContext", init["securityContext"], container.get("securityContext"))
    for kind, amounts in item["resources"].items():
        for resource, amount in amounts.items():
            fits = quantity(init["resources"][kind][resource]) <= quantity(amount)
            check(f"{name}: init container {kind}.{resource} fits into the runner's", fits, True)

    check(f"{name}: resources", resources, item["resources"])
    check(f"{name}: volume", pod["volumes"][0], {"name": "work", "emptyDir": {"sizeLimit": item["work_size_limit"]}})
    disk = item["resources"]["limits"]["ephemeral-storage"]
    check(f"{name}: work volume below the disk limit", quantity(item["work_size_limit"]) < quantity(disk), True)

    hard = quota(item)
    check(f"{name}: quota pods", hard["pods"], str(item["max_runners"]))
    for kind, amounts in item["resources"].items():
        for resource, amount in amounts.items():
            total = round(quantity(amount) * item["max_runners"], 3)
            check(f"{name}: quota {kind}.{resource}", quantity(hard[f"{kind}.{resource}"]), total)

    expected = None
    if "anti_affinity_namespace" in item:
        others = [r["runner_namespace"] for r in repositories if r["name"] != name]
        check(f"{name}: anti-affinity namespace is another entry's", item["anti_affinity_namespace"] in others, True)
        expected = {"podAntiAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": [{
            "namespaces": [item["anti_affinity_namespace"]],
            "labelSelector": {"matchLabels": {"actions-ephemeral-runner": "True"}},
            "topologyKey": "kubernetes.io/hostname",
        }]}}
    check(f"{name}: affinity", pod.get("affinity"), expected)


def check_wait_script():
    """Run the script of the init container against free and open ports on this machine."""
    init = yaml.safe_load(RUNNER_VALUES.read_text())["template"]["spec"]["initContainers"][0]
    node, api = ("127.0.0.1", 10250), ("127.0.0.1", 10251)

    def run(name, expected_code, reached=None, **variables):
        variables = {"PATH": os.environ["PATH"], "HOST_IP": node[0], "API_IP": api[0], "API_PORT": str(api[1]),
                     "WAIT_SECONDS": "15", **variables}
        result = subprocess.run(init["command"] + init["args"], env=variables, timeout=60, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        check(f"wait script, {name}: exit code", result.returncode, expected_code)
        if reached:
            check(f"wait script, {name}: log", f"reachable at least once: {reached}\n" in result.stdout, True)

    run("both blocked, HTTPS works", 0, "node=no api=no")
    run("no HOST_IP", 1, HOST_IP="")
    run("no API_IP", 1, API_IP="")
    run("no tools", 1, PATH="/nonexistent", WAIT_SECONDS="1")
    with socket.create_server(node):
        run("only the node reachable", 1, "node=yes api=no", WAIT_SECONDS="6")
    with socket.create_server(api):
        run("only the API reachable", 1, "node=no api=yes", WAIT_SECONDS="6")
    # The policy starts to work later: both targets answer at first and are closed after three seconds.
    with socket.create_server(node) as first, socket.create_server(api) as second:
        for server in (first, second):
            threading.Timer(3, server.close).start()
        run("blocked after three seconds", 0, "node=yes api=yes", WAIT_SECONDS="30")


def main():
    repositories = template(PLAY_VARS["ci_runner_repositories"])
    check("ci_runner_active", template(PLAY_VARS["ci_runner_active"]), [r for r in repositories if r["enabled"]])
    for task in PLAY["tasks"]:
        loop = str(task.get("loop"))
        looped = "ci_runner_active" in loop or "ci_runner_installed.results" in loop
        check(f"task {task['name']!r} loops over the enabled entries", looped, task["name"] != "Create the PriorityClass")
        check(f"task {task['name']!r} uses the unfiltered list", "ci_runner_repositories" in str(task), False)

    charts = {t["kubernetes.core.helm"]["chart_ref"].rpartition("/")[2]: t
              for t in PLAY["tasks"] if "kubernetes.core.helm" in t}
    for item in repositories:
        controller = render(charts["gha-runner-scale-set-controller"], item)
        scale_set = render(charts["gha-runner-scale-set"], item)
        check_controller(item, controller)
        check_runner(item, repositories, scale_set)
        check_rbac(item, controller + scale_set)
        print(f"checked {item['name']} (enabled: {item['enabled']})")

    check_wait_script()

    for problem in problems:
        print(f"::error::{problem}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
