# ADR 0006 — Self-hosted CI Runner on the Cluster for Private Repositories

**Status:** Accepted (owner, 2026-12-25). Proposed 2026-12-21, deferred 2026-12-22. Nothing is deployed until the owner runs playbook `56_ci_runner.yml`
**Decider:** the owner
**Scope:** `homelab` (infrastructure): namespaces, Helm values, playbook 56, runbook. Consumers: the private repositories `homelab-finance` (first) and `club-assistant` (second)
**Tracking:** `doemefu/homelab#420`. Related: `#419` (disk space on mba2, closed), `#412` and `#367` (reliability of mba2, open), `#460` (node hardening)

---

## Context

The test runs of `homelab-finance` (`./mvnw -B verify`, JDK 25, SQLite, no Docker, no cluster access) are short, frequent and use GitHub-hosted runners. The owner asked whether they can use the unused capacity of the cluster, possibly as a self-hosted GitHub runner. Several light jobs of `club-assistant` (linters, Python tests, manifest checks) could use it too.

### Capacity (checked 2026-12-25)

- mba2 has room for one large or two small runs next to its other pods, in CPU, memory and disk. Images, `emptyDir` and Longhorn replicas share one file system there; the space problem of `#419` is solved.
- mba1 carries PostgreSQL and is the failover target for the apps of mba2, so it gets no runner.
- mba2 reboots about every 5 days (`#367`) and can lose its pod network (`#412`).

### GitHub facts (official docs, read 2026-12-21)

- **Cost:** self-hosted runners are free and do not reduce the included usage, also in private repositories ([billing](https://docs.github.com/en/billing/concepts/product-billing/github-actions)). GitHub announced a per-minute charge for them for March 2026 and postponed it in December 2025 without a new date ([announcement](https://github.com/resources/insights/2026-pricing-changes-for-github-actions)). It can come back.
- **Public repositories:** self-hosted runners should almost never be used there, because anyone can open a pull request ([secure use](https://docs.github.com/en/actions/reference/security/secure-use#hardening-for-self-hosted-runners)). In a private repository, everyone who can open a pull request can run code on the runner.
- **Updates:** GitHub's sources disagree. The [changelog of 2026-06-12](https://github.blog/changelog/2026-06-12-github-actions-minimum-version-enforcement-timeline-for-self-hosted-runners/) says a runner gets no jobs when it is not updated within 30 days of a newer release, the [runner reference](https://docs.github.com/en/actions/reference/runners/self-hosted-runners#runner-software-updates-on-self-hosted-runners) says 63 days. We plan for 30. After a critical security update, jobs stop until the runner is updated. Actions Runner Controller switches the runner's self-update off, so the image must be bumped.
- **No automatic fallback:** a job whose runner is missing stays queued and is cancelled after 24 hours ([limits](https://docs.github.com/en/actions/reference/limits)). `timeout-minutes` limits how long a job runs, not how long it waits.
- **Kubernetes versions:** GitHub publishes no support matrix, and the charts set no `kubeVersion`. Controller 0.15.1 is built with the v0.37 client libraries; the cluster runs v1.32.13. It uses only core, RBAC and its own v1 CRDs, so it should work. This is not tested before the rollout.

## Options

### A. Stay on GitHub-hosted runners

No component, no credential in the cluster, clean virtual machine per run, no dependency on two old laptops. Costs compute usage.

### B. Actions Runner Controller (ARC), one registration per repository

GitHub's own controller. A listener waits for jobs and starts one pod per job; the pod registers with a single-use configuration and is deleted afterwards.

- **For:** ephemeral without own code; the GitHub credential stays with controller and listener and never enters the runner pod; with `watchSingleNamespace` the controller needs only namespaced Roles, no ClusterRole.
- **Against:** two charts and four CRDs. An upgrade means uninstall, delete CRDs, install again, because Helm does not update CRDs. Two small pods run permanently per repository.

### C. One simple runner without a controller

| Variant | Verdict |
|---|---|
| Ephemeral pod that fetches its own registration | Needs the same GitHub credential as ARC, plus own code that creates a registration per job, restarts pods and keeps the credential away from the job. This rebuilds ARC. |
| Persistent runner, registered once by hand | Needs no permanent GitHub credential in the cluster, which is its real advantage. But jobs share one file system, so one job can prepare the next one's environment, and a lost pod means registering again by hand. |

## Decision

The owner decided on 2026-12-25:

1. **Option B, ARC 0.15.1, as standby capacity.** The cluster is there anyway: it is used when needed and idle otherwise (0 runner pods).
2. **GitHub-hosted runners stay the default in every workflow.** The variable `CI_RUNNER` selects the default place for the jobs that carry the expression under "Fallback". It is **not an access control**: any workflow of a registered repository can name the runner directly. Only removing the scale set stops code from running on the cluster.
3. **Two private repositories, one GitHub App each:** `homelab-finance` first. `club-assistant` is prepared but switched off in the playbook (`enabled: false`) until the first one has passed its pilot. Public repositories stay excluded; the playbook checks this.
4. **Dependabot pull requests always run on GitHub-hosted runners,** so that an updated third-party dependency does not run on the cluster before somebody has looked at it. Like the variable, this holds only for jobs that carry the expression.

The hosted usage of the two repositories alone would not justify the component (option A was the recommendation of the draft). The owner accepts that in exchange for the reserve.

### Gates before the rollout

- The memory gate below has passed (done, 2026-12-26).
- All two-replica Longhorn volumes are `healthy` and mba2 has at least 45 GB available (disk budget below).
- The workflows have the switch described under "Fallback" and are green on hosted runners with the variable unset.
- The weekly freshness workflow reports newer runner and ARC releases.

`#419` is closed. `#412` and `#367` stay open and do not block an optional runner: the self-heal for the pod network and the planned reboot of mba2 are live; mainly a test and the rollout on mba1 are missing. The worst case for CI is a lost run and a switch back to hosted runners.

### Design

| Topic | Choice | Reason |
|---|---|---|
| Namespaces | Per repository `ci-<name>-system` (controller, listener, permanent credential copy) and `ci-<name>` (runner pods, credential Secret) | GitHub recommends separate namespaces. Repositories share only the CRDs, the PriorityClass and the node |
| Credential | One GitHub App per repository, owned by the personal account, installed on that repository only: `Administration` read and write, `Metadata` read | GitHub's recommendation. An App issues short-lived tokens and does not expire silently. A fine-grained token needs the same `Administration` permission and expires. This credential is the strongest argument against the runner (see below) |
| Placement | Runner pods on mba2 only; controller and listener on any node except mba2 | mba1 carries the database. If mba2 is off, the fallback applies. The GitHub credential is not on the node that runs repository code |
| Sizes | `homelab-finance`: 1 pod, limit 3 CPU / 3 GiB / 5 GiB disk. `club-assistant`: up to 2 pods, limit 1 CPU / 1 GiB / 3 GiB disk each | What mba2 can carry, see "Memory". The playbook holds the sizes per repository; everything else of the runner pod is shared |
| Parallel runs | Per repository enforced twice, by `maxRunners` and a ResourceQuota. Between the repositories by a required pod anti-affinity on the finance runner against runner pods in `ci-club` | A quota works per namespace only, and both repositories together would not fit. The scheduler applies the rule in both directions; the pod that comes second stays `Pending` and its job waits. A steady queue of one repository can delay the other. How ARC handles a pod that is `Pending` for more than a few minutes is not tested; the pilot includes one such case |
| Priority | PriorityClass `ci-runner`, value -1000, never preempts | The scheduler may displace a run for any other pod. It has no effect when memory runs out |
| Pod security | `restricted` enforced on both namespaces; non-root, no capabilities, no privilege escalation, seccomp `RuntimeDefault`. The runner pod has no service-account token | |
| Network | No ingress. Egress to cluster DNS and to public addresses on TCP 443. Controller and listener also reach the Kubernetes API | Pods, Services, nodes and the LAN are in the excluded ranges. An init container holds the job back until the policy works (see below) |
| Images | Pinned by digest (controller, listener, runner), charts by version | |
| Maven cache | No volume. `actions/setup-java` with `cache: maven` keeps working, and GitHub stores the cache | See below |

**Disk budget on mba2:** at most 6 GiB for runner pods (two of `club-assistant`; work directory, container layer, logs) plus about 2 GB for the runner image (451 MB compressed; the unpacked size is an estimate), so about 8.5 GB. Longhorn needs 36.0 GB available to rebuild the PostgreSQL replica (`#419`). Together that is 44.4 GB, rounded up to the gate of 45 GB. The kubelet measures ephemeral storage periodically and then evicts the pod; it is not a file system quota, so a short overshoot is possible. The limit counts bytes only, not inodes, and nothing limits the disk throughput, which a run shares with the Longhorn replicas on mba2; the pilot watches the volume latency. During an image update two images can be present.

The disk request is only 100 MiB, the limits stay. Under disk pressure the kubelet first evicts pods that use more than they requested, then goes by priority, so a run is the first to go.

**The GitHub credential is the strongest argument against this component.** The cluster permanently holds, per repository, a key with `Administration` write access to it. The owner accepts this risk.

- **No smaller permission is enough.** Every endpoint that registers a runner on a repository requires `Administration` write ([permissions](https://docs.github.com/en/rest/authentication/permissions-required-for-github-apps#repository-permissions-for-administration)), and ARC documents the same. The narrow permission `Self-hosted runners` exists only for organizations. Moving a repository into an organization would allow it, but it changes ownership and billing, so it is not proposed here.
- **If the key leaks,** its holder can add collaborators and deploy keys with write access, and so read and change the code; remove branch protection; register own runners that receive the repository's jobs together with their secrets; make the repository public; or delete it. The key works from anywhere until it is deleted in the App.
- **What limits this:** one App per repository, so a leak affects one repository; the key is never mounted in a runner pod; controller and listener do not run on the runner's node. The key is stored in the cluster like every other Secret; protection at rest is tracked in `#157`. Cluster-admin and components with cluster-wide Secret access can read it.
- **The only way to avoid it** is the persistent runner of option C, with its own disadvantages, or option A.

**Memory.** One finance run or two small ones fit next to the other pods of mba2, both together would not; hence the rule in "Parallel runs".

- **Low request on purpose.** The request is 256 MiB, the limits stay at 3 GiB and 1 GiB. A low request makes a large CI process the preferred victim when the node runs out of memory; the pilot verifies this. It is not a guarantee, because small runner processes can still outlive other pods.
- **The price:** the scheduler sees only the request, so it may place other pods on mba2 while a run uses its limit.
- **PriorityClass does not help here.** The OOM killer does not know it.

**Memory gate.** Each JVM takes at most a quarter of the container's memory as heap by default, about 768 MiB of 3 GiB, and Maven and the test JVM run side by side. Therefore the jobs ran on a hosted runner inside the pinned runner image first, as non-root, without capabilities and without swap. The gate: no OOM kill, and at least 500 MiB left for the runner agent, which ran outside that container. What counts is the peak of anonymous memory; `memory.peak` includes the page cache.

Passed on 2026-12-26:

| | `homelab-finance` `verify` | `club-assistant`, six jobs |
|---|---|---|
| Limits in the test | 2 CPUs (the hosted runner has no more), 3 GiB | 1 CPU, 1 GiB |
| Peak anonymous memory | 1831 MiB (`memory.peak` 1915 MiB) | 32 to 145 MiB |
| OOM kills | 0 | 0 |
| Left below the limit | about 1240 MiB | at least 879 MiB |
| Time | 427 s, against 338 s for the normal test step | 3 to 20 s each |
| Other | 5770 tests, 0 failed, 54 skipped (the same classes as on `main`) | at most 811 MB on disk |

Not covered: a run with 3 CPUs, and the memory of the runner agent itself. The pilot shows both.

**Disk use** by the pilot's own numbers: JDK about 380 MB, `target/` about 70 MB, `.git` 41 MB, `~/.m2/repository` at most 1.0 GB. That is about 1.5 GB of the 5 GiB limit. The runner image contains what the Maven wrapper needs (git, sh, curl, unzip; checked in the image's Dockerfile for v2.339.1).

**What the NetworkPolicy cannot do:**

- It knows addresses, not host names. A job can send data to any public HTTPS server, and through DNS lookups. It can also resolve internal Service names, but not connect to them.
- Our own public host names are reachable, as for any internet client.
- The policy controller programs a new pod only shortly after its start. The init container `wait-for-network-policy` covers this gap for job code: it probes the kubelet of its own node and the Kubernetes API Service, and lets the runner start only after both were blocked three times in a row while public HTTPS works. Without the policy the kubelet answers only while it runs and the host firewall admits the pod range; the API Service is the second target because the policy controller and the kubelet are parts of the same `k3s-agent`. After 60 seconds without that it fails, and no job code runs. It checks the state at the start of the pod only, not later changes, and it is tested on the cluster only in the pilot.
- It does not protect against a kernel exploit. A runner pod shares the kernel with the other pods on mba2.

**Maven cache:** a persistent volume would survive between runs, so one run could plant a changed artifact for all later runs, including those of `main`. It would also put many small writes on Longhorn, replicated to a second node. The GitHub cache is separated by branch: a pull request can read the cache of `main` but not write to it. The price is one download per run over the home connection.

### Failure of the node during a run

mba2 reboots about every 5 days, planned at 06:10 (`#367`). A run at that moment is lost. GitHub marks the job as failed after it loses contact with the runner; it does not repeat it. Re-run it by hand. While mba2 is off, new jobs stay queued. A runner pod of a dead node can keep its place until the node is back or the pod is deleted (`DEPLOYMENT.md` "CI runner", "mba2 died during a run").

### Fallback

The jobs use

```yaml
runs-on: ${{ github.event.pull_request.user.login != 'dependabot[bot]' && vars.CI_RUNNER || 'ubuntu-26.04' }}
```

Without the variable every run uses a GitHub-hosted runner. Setting the variable to `homelab-cluster` switches new runs to the cluster, deleting it switches back, without a commit. A pull request opened by Dependabot is hosted, whatever the variable says; after the merge its code runs like any other. Jobs that need Docker, service containers or `sudo` stay hosted without the switch, because the runner pod has none of them. Runs that are already queued for the cluster have to be cancelled and started again. The switch is manual: somebody has to notice that runs are waiting.

## Consequences

- **Positive:** CI minutes are no longer a hard limit for the private repositories. While the variable is unset, only the controller and the listener run.
- **Negative, once deployed:** one powerful GitHub credential per repository in the cluster; code from a repository runs on a node that also runs platform services; a runner image update within 30 days of every runner release; chart upgrades with an uninstall; a manual fallback.
- **Speed is unknown.** mba2 is an old laptop with 4 CPU threads. The pilot measures it. If a run of `club-assistant` takes more than twice as long as hosted, its variable stays unset.

## When to look again

- GitHub introduces the postponed charge for self-hosted runners.
- A third private repository should be registered: repeat the disk and memory calculation, and check who can push to that repository, because every such person can run code on mba2.
- The pilot's runs are much slower than on GitHub, or runs get lost more than occasionally: go back to option A and remove the component (`DEPLOYMENT.md` "CI runner", "Removal").
