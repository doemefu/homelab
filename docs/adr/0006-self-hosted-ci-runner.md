# ADR 0006 — Self-hosted CI Runner on the Cluster for Private Repositories

**Status:** Proposed (2026-12-21). Nothing is deployed. The files of this change have no effect until the owner runs playbook `56_ci_runner.yml`
**Decider:** the owner
**Scope:** `homelab` (infrastructure): namespaces, Helm values, playbook 56, runbook. Pilot consumer: the private repository `homelab-finance`
**Tracking:** `doemefu/homelab#420`; gates `#419` (disk space on mba2), `#412` (pod network self-healing on mba2)
**Numbering:** 0005 is taken by the draft log pipeline ADR (PR #298)

---

## Context

The test runs of `homelab-finance` (`./mvnw -B verify`, JDK 25, SQLite, no Docker, no cluster access) are short, frequent and use GitHub-hosted runners. The owner asked whether they can use the unused capacity of the cluster, possibly as a self-hosted GitHub runner.

### Capacity (read-only, 2026-12-21 23:31 CET)

| | mba1 | mba2 |
|---|---|---|
| Allocatable CPU / memory | 8 / 7.56 GiB | 4 / 7.63 GiB |
| Requests CPU / memory | 26 % / 45 % | 21 % / 14 % |
| Limits CPU / memory | 113 % / 165 % | 53 % / 35 % |
| CPU cores used, 7 days, average / p95 | 0.35 / 0.38 | 0.50 / 0.53 (node off for about half of the window) |
| Root file system free | 292 GiB | 24.4 GiB |

- mba1 has disk space, but it carries PostgreSQL, the only Prometheus replica and most apps, and its memory limits are already overcommitted.
- mba2 has free CPU and memory, but not disk: images, `emptyDir` and Longhorn replicas share one file system, and Longhorn currently lacks space there for the second PostgreSQL replica (`#419`).
- The kubelets have no memory eviction threshold. Under memory pressure the kernel's OOM killer picks the victim, not Kubernetes.
- mba2 hard-resets about every 5 days, once stayed off for 4 days, and can lose its pod network (`#412`).

### GitHub facts (official docs, read 2026-12-21)

- **Cost:** self-hosted runners are free and do not reduce the included usage, also in private repositories ([billing](https://docs.github.com/en/billing/concepts/product-billing/github-actions)). GitHub announced a per-minute charge for them for March 2026 and postponed it in December 2025 without a new date ([announcement](https://github.com/resources/insights/2026-pricing-changes-for-github-actions)). It can come back.
- **Public repositories:** self-hosted runners should almost never be used there, because anyone can open a pull request ([secure use](https://docs.github.com/en/actions/reference/security/secure-use#hardening-for-self-hosted-runners)). In a private repository, everyone who can open a pull request can run code on the runner.
- **Updates:** a runner more than 63 days behind a newer release gets no jobs ([reference](https://docs.github.com/en/actions/reference/runners/self-hosted-runners#runner-software-updates-on-self-hosted-runners)). Actions Runner Controller switches the runner's self-update off, so the image must be bumped.
- **No automatic fallback:** a job whose runner is missing stays queued and is cancelled after 24 hours ([limits](https://docs.github.com/en/actions/reference/limits)). `timeout-minutes` limits how long a job runs, not how long it waits.
- **Kubernetes versions:** GitHub publishes no support matrix, and the charts set no `kubeVersion`. Controller 0.15.1 is built with the v0.37 client libraries; the cluster runs v1.32.13. It uses only core, RBAC and its own v1 CRDs, so it should work. This is not tested.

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

## Decision (proposed)

1. **For the pilot repository alone: stay with option A.** Its GitHub-hosted usage is not a real constraint, and it does not justify a new platform component. The billing comparison is kept outside this public repository.
2. **If the owner wants the runner anyway, or adds further private repositories: option B, ARC 0.15.1,** as prepared in this change, after the gates below. Further private repositories are possible, one registration each. Public repositories stay excluded; the playbook checks this.
3. **GitHub-hosted runners stay the default in every workflow.** The cluster is used only while a repository variable says so.

### Gates before a rollout

- `#419` solved: the PostgreSQL volume is healthy with two replicas, and mba2 has at least 45 GB available (disk budget below).
- `#412` live on mba2.
- One run of `verify` on a GitHub-hosted runner under a 3 GiB memory limit passes, and its peak memory is recorded here. The pilot repository does this in its own pull request.
- The workflow has the switch described under "Fallback".
- A reminder for the 63-day runner limit exists.

### Design

| Topic | Choice | Reason |
|---|---|---|
| Namespaces | Per repository `ci-<name>-system` (controller, listener, permanent credential copy) and `ci-<name>` (runner pods, credential Secret) | GitHub recommends separate namespaces. Repositories share only the CRDs, the PriorityClass and the node |
| Credential | One GitHub App per repository, owned by the personal account, installed on that repository only: `Administration` read and write, `Metadata` read | GitHub's recommendation. An App issues short-lived tokens and does not expire silently. A fine-grained token needs the same `Administration` permission and expires. This credential is the strongest argument against the runner (see below) |
| Placement | Runner pods on mba2 only; controller and listener on any node except mba2 | mba1 carries the database. If mba2 is off, the fallback applies. The GitHub credential is not on the node that runs repository code |
| Resources | Request 0.5 CPU, 3 GiB memory, 5 GiB ephemeral storage. Limit 3 CPU, 3 GiB, 5 GiB | Memory request equals limit. With one runner, all memory limits on mba2 add up to about 5.7 GiB of 7.63 GiB, so the runner does not overcommit the node. **Unproven:** whether 3 GiB is enough (see below) |
| Parallel runs | 1 per repository, enforced twice: `maxRunners` and a ResourceQuota | One run at a time is what mba2 can carry. Two runners of this size would pass the scheduler, but overcommit the memory (limits about 8.7 GiB). A second repository therefore needs smaller runners or another placement |
| Priority | PriorityClass `ci-runner`, value -1000, never preempts | Every other pod may displace a run |
| Pod security | `restricted` enforced on both namespaces; non-root, no capabilities, no privilege escalation, seccomp `RuntimeDefault`. The runner pod has no service-account token | |
| Network | No ingress. Egress to cluster DNS and to public addresses on TCP 443. Controller and listener also reach the Kubernetes API | Pods, Services, nodes and the LAN are in the excluded ranges |
| Images | Pinned by digest (controller, listener, runner), charts by version | |
| Maven cache | No volume. `actions/setup-java` with `cache: maven` keeps working, and GitHub stores the cache | See below |

**Disk budget on mba2:** at most 5 GiB per runner pod (work directory, container layer, logs) plus about 2 GB for the runner image (451 MB compressed; the unpacked size is an estimate), so about 7 GB. Longhorn needs 36.0 GB available for the second PostgreSQL replica (`#419`). Together that is 43.4 GB, rounded up to the gate of 45 GB. The kubelet measures ephemeral storage periodically and then evicts the pod; it is not a file system quota, so a short overshoot is possible. During an image update two images can be present.

**The GitHub credential is the strongest argument against this component.** The cluster would permanently hold a key with `Administration` write access to a private repository.

- **No smaller permission is enough.** Every endpoint that registers a runner on a repository requires `Administration` write ([permissions](https://docs.github.com/en/rest/authentication/permissions-required-for-github-apps#repository-permissions-for-administration)), and ARC documents the same. The narrow permission `Self-hosted runners` exists only for organizations. Moving a repository into an organization would allow it, but it changes ownership and billing, so it is not proposed here.
- **If the key leaks,** its holder can add collaborators and deploy keys with write access, and so read and change the code; remove branch protection; register own runners that receive the repository's jobs together with their secrets; make the repository public; or delete it. The key works from anywhere until it is deleted in the App.
- **What limits this:** one App per repository, so a leak affects one repository; the key is never mounted in a runner pod; controller and listener do not run on the runner's node. The key still sits in the cluster's datastore, unencrypted until `#157`, and so in its backups, and anyone with cluster-admin rights can read it.
- **The only way to avoid it** is the persistent runner of option C, with its own disadvantages, or option A.

**Memory is unproven.** The peak memory of `verify` has not been measured, and the pilot repository sets no heap limit. In a 3 GiB container each JVM takes at most a quarter as heap by default, about 768 MiB, and Maven and the test JVM run side by side. Whether the tests pass this way is open, hence the gate above.

**Disk use** by the pilot's own numbers: JDK about 380 MB, `target/` about 70 MB, `.git` 41 MB, `~/.m2/repository` at most 1.0 GB. That is about 1.5 GB of the 5 GiB limit. The runner image contains what the Maven wrapper needs (git, sh, curl, unzip; checked in the image's Dockerfile for v2.339.1).

**What the NetworkPolicy cannot do:**

- It knows addresses, not host names. A job can send data to any public HTTPS server, and through DNS lookups.
- Our own public host names are reachable, as for any internet client.
- The policy controller programs a new pod shortly after its start, so the first moments are not covered.
- It does not protect against a kernel exploit. A runner pod shares the kernel with the other pods on mba2.

**Maven cache:** a persistent volume would survive between runs, so one run could plant a changed artifact for all later runs, including those of `main`. It would also put many small writes on Longhorn, replicated to a second node. The GitHub cache is separated by branch: a pull request can read the cache of `main` but not write to it. The price is one download per run over the home connection.

### Failure of the node during a run

The run is lost. GitHub marks the job as failed after it loses contact with the runner; it does not repeat it. Re-run it by hand. While mba2 is off, new jobs stay queued.

### Fallback

The workflow uses `runs-on: ${{ vars.CI_RUNNER || 'ubuntu-26.04' }}`. Without the variable every run uses a GitHub-hosted runner. Setting the variable to `homelab-cluster` switches new runs to the cluster, deleting it switches back, without a commit. Runs that are already queued for the cluster have to be cancelled and started again. The switch is manual: somebody has to notice that runs are waiting.

## Consequences

- **Positive:** a prepared design is ready if more private repositories need runs. Nothing changes until the playbook runs.
- **Negative, once deployed:** a powerful GitHub credential in the cluster; code from a repository runs on a node that also runs platform services; runner image updates at least every two months; chart upgrades with an uninstall; a manual fallback.
- **Speed is unknown.** mba2 is an old laptop with 4 CPU threads. The pilot has to measure whether a run is faster or slower than on a GitHub-hosted runner.

## When to look again

- GitHub introduces the postponed charge for self-hosted runners.
- A second private repository should be registered: repeat the disk and memory calculation, and check who can push to that repository, because every such person can run code on mba2.
- The pilot's runs are slower than on GitHub, or runs get lost more than occasionally: go back to option A and remove the component (`DEPLOYMENT.md` "CI runner", "Removal").
