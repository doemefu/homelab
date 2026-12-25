#!/usr/bin/env python3
"""Render the CI runner charts as playbook 56 deploys them and check the result (homelab#420).

The Helm values of the two chart tasks are Jinja expressions in infra/playbooks/56_ci_runner.yml. This script reads
those expressions from the playbook and evaluates them with Ansible itself, so nothing here can drift from what the
playbook does. It covers every entry of ci_runner_repositories, also the ones that are switched off:

- image, command, securityContext and volume mounts of the shared values file survive the merge;
- the runner pod has the sizes of its entry, and max_runners pods fill the namespace's ResourceQuota exactly;
- the anti-affinity names the runner namespace of another entry and the label ARC sets on runner pods;
- the playbook loops over the enabled entries only.

Runs in CI (job "Test CI Runner Charts"). Needs helm 3, kustomize, and a Python with ansible-core (which brings PyYAML).
Exit: 0 = as expected, 1 = a difference or a failed command.
"""

import json
import pathlib
import re
import subprocess
import sys
import tempfile

import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.plugins.loader import init_plugin_loader
from ansible.template import Templar

ROOT = pathlib.Path(__file__).resolve().parent.parent
PLAYBOOK = ROOT / "infra/playbooks/56_ci_runner.yml"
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


def check_controller(item, objects):
    name = f"{item['name']}: controller"
    values = yaml.safe_load((ROOT / "cluster/values/gha-runner-scale-set-controller.yaml").read_text())
    pod = only(objects, "Deployment")["spec"]["template"]["spec"]
    container = pod["containers"][0]
    check(f"{name} image tag", container["image"].partition(":")[2], values["image"]["tag"])
    check(f"{name} affinity", pod["affinity"], values["affinity"])
    check(f"{name} securityContext", container["securityContext"], values["securityContext"])
    check(f"{name} resources", container["resources"], values["resources"])
    check(f"{name} watches", f"--watch-single-namespace={item['runner_namespace']}" in container["args"], True)
    check(f"{name} ClusterRoles", [o["metadata"]["name"] for o in objects if o["kind"].startswith("ClusterRole")], [])


def check_runner(item, repositories, objects):
    name = item["name"]
    shared = yaml.safe_load((ROOT / "cluster/values/gha-runner-scale-set.yaml").read_text())["template"]["spec"]
    scale_set = only(objects, "AutoscalingRunnerSet")
    pod = scale_set["spec"]["template"]["spec"]
    check(f"{name}: namespace", scale_set["metadata"]["namespace"], item["runner_namespace"])
    check(f"{name}: maxRunners", scale_set["spec"]["maxRunners"], item["max_runners"])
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


def main():
    repositories = template(PLAY_VARS["ci_runner_repositories"])
    check("ci_runner_active", template(PLAY_VARS["ci_runner_active"]), [r for r in repositories if r["enabled"]])
    for task in PLAY["tasks"]:
        if "ci_runner_repositories" in str({k: v for k, v in task.items() if k != "name"}):
            problems.append(f"task {task['name']!r} uses ci_runner_repositories instead of ci_runner_active")

    charts = {t["kubernetes.core.helm"]["chart_ref"].rpartition("/")[2]: t
              for t in PLAY["tasks"] if "kubernetes.core.helm" in t}
    for item in repositories:
        check_controller(item, render(charts["gha-runner-scale-set-controller"], item))
        check_runner(item, repositories, render(charts["gha-runner-scale-set"], item))
        print(f"checked {item['name']} (enabled: {item['enabled']})")

    for problem in problems:
        print(f"::error::{problem}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
