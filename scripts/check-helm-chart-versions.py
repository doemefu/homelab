#!/usr/bin/env python3
"""Check whether any Helm chart pinned in .github/helm-tracking/Chart.yaml
has a newer version available upstream. The CI runner (ADR 0006) is checked too:
the runner image and the ARC charts have no chart index, so their pins are read
from where they are used and compared with the GitHub releases (GITHUB_RELEASES).

This replaces Dependabot's "helm" package-ecosystem, which ran for ~14
weekly cycles (2026-05-27 to 2026-09-04) against this same tracking chart
without ever opening a PR, despite real available updates on 4 of its 6
charts. See .github/dependabot.yml and CONTRIBUTING.md "Helm Chart Version
Tracking" for the full story. Run by
.github/workflows/helm-chart-freshness.yml on a weekly schedule, or
manually for a one-off check:

    python3 scripts/check-helm-chart-versions.py [--dry-run]

Exits 1 only on script misuse (the tracking Chart.yaml has no
`dependencies:` entries at all) — that is a config error, not an
infrastructure blip. Every other outcome, including every single chart
being unreachable, exits 0 and is surfaced via the `has_errors` output
instead, so the calling workflow can still open/update the tracking
issue with a partial (or fully failed) report rather than silently
dropping it — the exact silent-failure mode this script replaces
Dependabot's helm ecosystem to avoid (see the plan's "R3" risk note in
the #62 worklog).

--dry-run prints the report only, skipping the GITHUB_OUTPUT lines the
workflow step consumes; it exists purely as a local debugging aid run
by hand — no CI caller uses this flag.
"""

import argparse
import datetime
import http.client
import json
import os
import re
import sys
import urllib.error
import urllib.request
import uuid
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
CHART_YAML = REPO_ROOT / ".github" / "helm-tracking" / "Chart.yaml"
RUNNER_VALUES = REPO_ROOT / "cluster" / "values" / "gha-runner-scale-set.yaml"
RUNNER_PLAYBOOK = REPO_ROOT / "infra" / "playbooks" / "56_ci_runner.yml"
USER_AGENT = "homelab-helm-chart-freshness-check (+https://github.com/doemefu/homelab)"
RUNNER_UPDATE_DAYS = 30


def semver_key(version):
    """Semver-aware sort key.

    Numeric release segments compare numerically, with trailing zero
    segments stripped before comparison so unequal segment counts still
    compare correctly by *value* — e.g. "2.0" and "2.0.0" must be equal for
    ordering purposes, not "2.0" < "2.0.0" purely because its tuple is
    shorter (a naive string-sort attempt hit exactly this class of bug
    during #62's research, on real data: "69.3.1" sorted below "9.4.9" as
    plain strings). A *fixed-width* padding scheme was tried first and
    rejected: it silently reintroduced the same bug class for any version
    with more segments than the padding width (e.g. "1.0.0.0.0.0.1" vs.
    "1.0.0" with a width of 6) — stripping trailing zeros instead has no
    such ceiling, because Python's own tuple comparison already handles
    differing lengths correctly once meaningless trailing zeros are gone
    (a real non-zero segment past the common prefix legitimately makes a
    version greater, e.g. "1.0.0.1" > "1.0.0", and plain lexicographic
    tuple comparison gives exactly that without any padding).

    A pre-release suffix (anything after the first "-") always sorts BELOW
    a bare release with the same numeric segments, per semver precedence
    (e.g. "1.7.2-rc1" < "1.7.2"), rather than "below" as an accident of a
    longer key tuple — this matters here because some of the chart
    repositories checked (e.g. cert-manager's) list alpha/beta/rc releases
    interleaved with stable ones in the same index.

    Hand-rolled instead of using the `packaging` library's `Version`/`parse`
    (which would handle this correctly out of the box) because adding a new
    pip dependency needs Dominic's explicit approval (repo non-negotiable);
    this script sticks to PyYAML, already required for the Chart.yaml read.
    """
    stripped = version.lstrip("vV").split("+", 1)[0]  # ignore build metadata
    release_part, _, prerelease_part = stripped.partition("-")

    release_segments = []
    for segment in release_part.split("."):
        match = re.match(r"^\d+", segment)
        release_segments.append(int(match.group()) if match else 0)
    while len(release_segments) > 1 and release_segments[-1] == 0:
        release_segments.pop()

    has_prerelease = bool(prerelease_part)
    prerelease_segments = []
    if has_prerelease:
        for part in re.split(r"[.\-]", prerelease_part):
            match = re.match(r"^\d+$", part)
            # Numeric identifiers sort before alphanumeric ones at the same
            # position, per semver precedence rules.
            prerelease_segments.append((0, int(part)) if match else (1, part))

    # `not has_prerelease` ranks any bare release above a prerelease of the
    # same numeric version (False < True in Python, so prerelease's False
    # sorts first / lower).
    return (tuple(release_segments), not has_prerelease, tuple(prerelease_segments))


def fetch_index(repository_url):
    url = repository_url.rstrip("/") + "/index.yaml"
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=30) as response:
        return yaml.safe_load(response.read())


def latest_version(index, chart_name):
    entries = (index or {}).get("entries", {}).get(chart_name)
    if not entries:
        return None
    versions = [entry["version"] for entry in entries if "version" in entry]
    if not versions:
        return None
    return max(versions, key=semver_key)


def runner_pin():
    values = yaml.safe_load(RUNNER_VALUES.read_text())
    image = values["template"]["spec"]["containers"][0]["image"]
    return image.partition("@")[0].rpartition(":")[2]


def arc_pin():
    return yaml.safe_load(RUNNER_PLAYBOOK.read_text())[0]["vars"]["ci_runner_chart_version"]


RUNNER = "actions-runner image"
# (name, repository, prefix of the release tags, function that reads the pin)
GITHUB_RELEASES = (
    (RUNNER, "actions/runner", "v", runner_pin),
    ("ARC charts", "actions/actions-runner-controller", "gha-runner-scale-set-", arc_pin),
)


def fetch_releases(repository):
    headers = {"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"}
    if os.environ.get("GH_TOKEN"):  # without it: 60 requests per hour and IP address
        headers["Authorization"] = "Bearer " + os.environ["GH_TOKEN"]
    url = "https://api.github.com/repos/{}/releases?per_page=100".format(repository)
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=30) as response:
        return json.load(response)


def newer_releases(releases, prefix, pinned):
    """Return [(version, publication date)] of the stable releases above `pinned`, oldest version first."""
    stable = [
        (release["tag_name"][len(prefix):], release["published_at"][:10])
        for release in releases
        if release["tag_name"].startswith(prefix)
        and not release["draft"]
        and not release["prerelease"]
    ]
    if not stable:
        raise ValueError("no stable release with a tag {}*".format(prefix))
    newer = [entry for entry in stable if semver_key(entry[0]) > semver_key(pinned)]
    return sorted(newer, key=lambda entry: semver_key(entry[0]))


def check_github_releases(outdated, current, errors):
    """Extend the three lists; return the reminder text for the runner image ("" if it is current)."""
    reminder = ""
    for name, repository, prefix, read_pin in GITHUB_RELEASES:
        url = "https://github.com/" + repository
        try:
            pinned = read_pin()
            newer = newer_releases(fetch_releases(repository), prefix, pinned)
            due = newer and min(
                datetime.date.fromisoformat(published) for _, published in newer
            ) + datetime.timedelta(days=RUNNER_UPDATE_DAYS)
        except (
            OSError,  # URLError, HTTPError, timeouts, a missing file
            http.client.HTTPException,  # e.g. a truncated answer
            ValueError,
            LookupError,
            TypeError,
            AttributeError,
            yaml.YAMLError,
        ) as exc:
            message = "{}: {}".format(type(exc).__name__, exc)
            errors.append((name, url, message))
            if name == RUNNER:
                reminder = "The {} could not be checked for updates: {}".format(name, message)
            continue
        if not newer:
            current.append((name, pinned))
            continue
        outdated.append((name, pinned, newer[-1][0], url))
        if name == RUNNER:
            reminder = (
                "The {} {} is behind {}. Update it by {}: GitHub may send no jobs to a runner that is more than "
                '{} days behind a newer release (DEPLOYMENT.md "CI runner", "Updates").'
            ).format(name, pinned, newer[-1][0], due, RUNNER_UPDATE_DAYS)
    return reminder


def build_report(outdated, current, errors, runner_reminder=""):
    lines = ["# Helm chart freshness report", ""]
    if runner_reminder:
        lines.extend(["**{}**".format(runner_reminder), ""])
    if outdated:
        lines.append("| Chart | Pinned | Latest | Repository |")
        lines.append("|-------|--------|--------|------------|")
        for name, pinned, latest, repo in outdated:
            lines.append("| {} | {} | {} | {} |".format(name, pinned, latest, repo))
    elif errors:
        # No chart is confirmed outdated, but not every chart could be
        # checked either — say so explicitly rather than falling through to
        # the "all current" line, which would misreport a pure connectivity
        # failure as "everything is up to date".
        lines.append(
            "{} chart(s) or release(s) could not be checked (see Errors below); "
            "nothing outdated detected among the rest.".format(len(errors))
        )
    else:
        lines.append("All tracked charts and releases are at their latest available version.")
    if current:
        lines.append("")
        lines.append(
            "Up to date: "
            + ", ".join("{} ({})".format(name, version) for name, version in current)
        )
    if errors:
        lines.append("")
        lines.append("Errors (could not determine latest version):")
        for name, repo, message in errors:
            lines.append("- {} ({}): {}".format(name, repo, message))
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the report only, skip writing GITHUB_OUTPUT",
    )
    args = parser.parse_args()

    chart = yaml.safe_load(CHART_YAML.read_text())
    dependencies = chart.get("dependencies", [])

    if not dependencies:
        # Script/config misuse, not an infrastructure failure — there is
        # nothing meaningful to report, so don't write GITHUB_OUTPUT or open
        # a tracking issue over it; fail loudly in the Actions log instead.
        print(
            "ERROR: no dependencies found in {} — nothing to check.".format(
                CHART_YAML
            ),
            file=sys.stderr,
        )
        return 1

    outdated = []
    current = []
    errors = []
    for dependency in dependencies:
        name = pinned = repository = None
        try:
            name = dependency["name"]
            pinned = dependency["version"]
            repository = dependency["repository"]
            index = fetch_index(repository)
            latest = latest_version(index, name)
        except (
            urllib.error.URLError,
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
            yaml.YAMLError,
        ) as exc:
            # Broad on purpose: a chart repository is untrusted external
            # input — a 200 response with a non-YAML body (yaml.YAMLError),
            # an unexpectedly shaped index.yaml (AttributeError/TypeError),
            # or a malformed entry in our own Chart.yaml (KeyError) must all
            # degrade to a per-chart error, never crash the whole run.
            errors.append(
                (
                    name or "<malformed dependency entry>",
                    repository or "<unknown>",
                    "{}: {}".format(type(exc).__name__, exc),
                )
            )
            continue
        if latest is None:
            errors.append((name, repository, "chart name not found in index.yaml"))
            continue
        if semver_key(latest) > semver_key(pinned):
            outdated.append((name, pinned, latest, repository))
        else:
            current.append((name, pinned))

    runner_reminder = check_github_releases(outdated, current, errors)

    report = build_report(outdated, current, errors, runner_reminder)
    print(report)

    if not args.dry_run:
        github_output = os.environ.get("GITHUB_OUTPUT")
        if github_output:
            with open(github_output, "a") as handle:
                handle.write("outdated={}\n".format("true" if outdated else "false"))
                handle.write("has_errors={}\n".format("true" if errors else "false"))
                # A random, unguessable delimiter — the report body embeds
                # `name`/`version` strings read from *external*,
                # untrusted sources, so a fixed delimiter string
                # could in principle be used to inject extra key=value
                # lines into GITHUB_OUTPUT if an upstream index ever
                # contained a matching line.
                delimiter = "helm_freshness_report_{}".format(uuid.uuid4().hex)
                handle.write("report<<{}\n{}\n{}\n".format(delimiter, report, delimiter))
                handle.write("runner_reminder<<{}\n{}\n{}\n".format(delimiter, runner_reminder, delimiter))

    # Every per-chart failure — including every single chart failing — is
    # surfaced through `has_errors` / the report text, never through the
    # process exit code: GITHUB_OUTPUT is always written above (unless
    # --dry-run), so the workflow's "open/update tracking issue" step still
    # runs and the failure becomes a visible, actionable issue instead of a
    # silently swallowed one — exactly the failure mode being fixed by
    # replacing Dependabot's helm ecosystem with this script. Exit 1 is
    # reserved for the script-misuse case above (empty dependencies list),
    # which happens before any output is written.
    return 0


if __name__ == "__main__":
    sys.exit(main())
