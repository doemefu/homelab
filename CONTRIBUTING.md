# Development Guide — Working on This Infrastructure Repository

This document provides instructions, reminders, and useful information for developers and agents working on **this infrastructure repository itself** (not for deploying apps on the platform — see [APP-DEPLOYMENT.md](APP-DEPLOYMENT.md) for that).

---

## Working Model

Follow this loop for **every change** to this repository:

1. **Research first**: Find source-of-truth files before editing
2. **Keep diffs small**: No unrelated refactors, no opportunistic rewrites
3. **Respect ownership**: Flux-managed and Ansible-managed areas must not be mixed
4. **Protect secrets**: Plaintext secrets never belong in Git; use SOPS-backed vars
5. **Prove consistency**: Commands/URLs/ports in docs must match manifests/playbooks
6. **Lint always**: At minimum `ansible-lint infra/`; CI runs the full suite (see "CI & Required Checks" below)
7. **Verify idempotency**: Second Ansible run must produce 0 changes

---

## Fast File Map

**Where to change what**:

| Topic | File(s) | Playbook |
|-------|---------|----------|
| Node bootstrap / base hardening | `infra/playbooks/00_bootstrap.yml`, `10_base.yml` | - |
| SSH hardening (keys only, no password, no root) | `infra/roles/hardening/` | `10_base.yml` |
| UFW firewall rules | `infra/roles/hardening/tasks/main.yml` | `10_base.yml` |
| k3s installation / configuration | `infra/playbooks/20_k3s.yml`, `infra/roles/k3s/` | `20_k3s.yml` |
| k3s version pinning | `infra/roles/k3s/defaults/main.yml` (`k3s_version`) | `20_k3s.yml` |
| Longhorn storage | `infra/playbooks/30_longhorn.yml`, `cluster/values/longhorn.yaml` | `30_longhorn.yml` |
| Longhorn recurring snapshot/trim schedule and retention | `infra/playbooks/30_longhorn.yml` (the `daily-snapshot`, `metrics-snapshot-cleanup` and `metrics-filesystem-trim` RecurringJob tasks) | `30_longhorn.yml` |
| Longhorn recurring snapshot per-volume exclusions (PVC labels) | the playbook owning the PVC — today `infra/playbooks/41_monitoring.yml` (Prometheus PVC) and `cluster/values/victoria-logs-single.yaml` (logs) | `41_monitoring.yml`, `42_logging.yml` |
| Default StorageClass | `infra/playbooks/30_longhorn.yml` (sets longhorn as default) | `30_longhorn.yml` |
| App-data backup script (components, retention, verification) | `scripts/backup-app-data.sh` | none (run the script) |
| restic repository copy script (copy, verification, retention) | `scripts/copy-restic-repo.sh` | none (run the script; `--dry-run` changes nothing) |
| cert-manager / TLS | `infra/playbooks/40_platform.yml`, `cluster/values/cert-manager.yaml` | `40_platform.yml` |
| Cloudflare Tunnel | `infra/playbooks/40_platform.yml`, `cluster/values/cloudflared.yaml` | `40_platform.yml` |
| Cloudflare Tunnel ingress list | `infra/playbooks/40_platform.yml` (`cf_ingress_body` fact) | `40_platform.yml` |
| Traefik configuration | `infra/playbooks/40_platform.yml` (HelmChartConfig) | `40_platform.yml` |
| Monitoring (Prometheus/Grafana/Alertmanager) | `infra/playbooks/41_monitoring.yml`, `cluster/values/kube-prometheus-stack.yaml` | `41_monitoring.yml` |
| Log pipeline (store, collector, which logs are collected) | `infra/playbooks/42_logging.yml`, `cluster/values/{victoria-logs-single,fluent-bit}.yaml`, `cluster/monitoring/logging/`; test `scripts/test-log-pipeline.py` | `42_logging.yml` |
| Alertmanager Discord webhook | `infra/playbooks/41_monitoring.yml` (Helm values) | `41_monitoring.yml` |
| Shared app infrastructure | `infra/playbooks/50_apps_infra.yml`, `cluster/values/{postgresql,influxdb2}.yaml` | `50_apps_infra.yml` |
| n8n runtime | `infra/playbooks/52_n8n.yml`, `cluster/apps/n8n/` | `52_n8n.yml` |
| LiteLLM runtime | `infra/playbooks/53_litellm.yml`, `cluster/apps/litellm/` | `53_litellm.yml` |
| Open WebUI / Club Assistant runtime | `infra/playbooks/54_club_assistant.yml`, `cluster/apps/open-webui/` | `54_club_assistant.yml` |
| Self-hosted CI runner (optional) | `infra/playbooks/56_ci_runner.yml`, `cluster/ci-runner/`, `cluster/values/gha-runner-scale-set*.yaml` | `56_ci_runner.yml` |
| App secrets / DB bootstrap | `infra/playbooks/59_app_services.yml` | `59_app_services.yml` |
| Flux GitOps | `cluster/apps/{auth-service,device-service,furchert-ch,data-service,mcp-hub}/`, `cluster/flux-system/apps-sync.yaml` | manual `kubectl apply` |
| Node inventory / IPs | `infra/inventory/hosts.yml` | - |
| Common variables (non-secret) | `infra/inventory/group_vars/all.yml` | - |
| Secrets (SOPS) | `infra/inventory/group_vars/all.sops.yml` | - |
| Control-plane specific vars | `infra/inventory/group_vars/k3s_server.yml` | - |
| Worker specific vars | `infra/inventory/group_vars/k3s_agent.yml` | - |
| Mac-specific vars | `infra/inventory/group_vars/mac.yml` | - |
| Helm values | `cluster/values/<chart>.yaml` | Referenced by playbooks |
| Ansible collection version pins | `infra/requirements.yml` | - (manual bump, see "Ansible Collection Updates (Manual)") |
| Helm chart freshness tracking | `.github/helm-tracking/Chart.yaml`, `.github/workflows/helm-chart-freshness.yml` | - (weekly automated check, see "Helm Chart Version Tracking") |

---

## Local Setup

### Prerequisites (Mac)

```bash
# Ansible + lint
pip install ansible ansible-lint --break-system-packages
ansible-galaxy collection install -r infra/requirements.yml -p ~/.ansible/collections

# Kubernetes tooling (for M2+)
# Helm 3 only: see the "Helm 4 Warning" below (pre-flight check, #36)
brew install helm@3 kubectl

# helm-diff plugin, pinned. Without it kubernetes.core.helm warns and falls back to a values comparison,
# which reports the InfluxDB task in 50_apps_infra.yml as "changed" on every run (homelab#66)
# Intel Mac:
/usr/local/opt/helm@3/bin/helm plugin install https://github.com/databus23/helm-diff --version v3.15.13
# Apple Silicon:
/opt/homebrew/opt/helm@3/bin/helm plugin install https://github.com/databus23/helm-diff --version v3.15.13

# Secrets + GitOps CLI
brew install sops age fluxcd/tap/flux

# jq (used by the Longhorn snapshot runbook commands)
brew install jq
```

> **Helm 4 Warning**: `brew install helm` installs Helm 4.x. The playbooks are written and tested for Helm 3 only: kubernetes.core 6.5.0 can drive Helm 4, but its `helm` module documents different defaults for Helm v4 (e.g. server-side apply), and some tasks call the helm CLI directly. Use helm@3. `helm_binary` in `infra/inventory/group_vars/all.yml` is the first `helm` on PATH, and every Helm playbook stops at a pre-flight check (`infra/playbooks/tasks/helm-v3-preflight.yml`, #36) if it is not Helm 3. Put Helm 3 first on PATH, or pass it per run:
> - Intel-Mac: `-e helm_binary=/usr/local/opt/helm@3/bin/helm`
> - Apple Silicon: `-e helm_binary=/opt/homebrew/opt/helm@3/bin/helm`

### age Key Setup (Once, Stored Outside Repo)

```bash
# Generate key
mkdir -p ~/.config/age
age-keygen -o ~/.config/age/homelab.key

# Add to shell profile (required by sops and Ansible vars plugin)
echo 'export SOPS_AGE_KEY_FILE=~/.config/age/homelab.key' >> ~/.zshrc
source ~/.zshrc
```

The public key in `.sops.yaml` must match your age key. Contact the repo owner if you need access.

### Initialize Secrets (One-Time After Clone)

```bash
# Copy the example file
cp infra/inventory/group_vars/all.sops.yml.example \
   infra/inventory/group_vars/all.sops.yml

# Edit the file, replacing all CHANGE_ME entries with actual values
# Then encrypt in-place:
sops -e -i infra/inventory/group_vars/all.sops.yml
```

---

## Ansible Development Workflow

### Before Every Change

```bash
# Lint everything
ansible-lint infra/

# Dry-run against a single node
ansible-playbook infra/playbooks/<playbook>.yml --check --diff -l <node>
```

### After Changes

```bash
# Real run, single node
ansible-playbook infra/playbooks/<playbook>.yml -l <node>

# Idempotency check — second run must produce 0 changes
ansible-playbook infra/playbooks/<playbook>.yml -l <node>
# → Expect: PLAY RECAP: changed=0
```

### For Documentation-Only Changes

```bash
# Verify referenced facts against source files
# Search for references in docs:
rg -n "playbook|host|port|service" README.md INTERFACES.md DEPLOYMENT.md APP-DEPLOYMENT.md

# Verify those references exist in actual files:
rg -n "<same_pattern>" infra/playbooks/ cluster/apps/ cluster/values/ infra/inventory/
```

### Bootstrap a New Node (Initial Setup, Run Once)

```bash
ansible-playbook infra/playbooks/00_bootstrap.yml \
  -e ansible_user=<initial-node-user> -l <node> --become
```

> **Note**: The `-e ansible_user=<initial-user>` sets the **connection user** (existing account on the node). The **created** user is always `ansible` (hardcoded). After bootstrap, all subsequent playbooks connect as the `ansible` user.

> **Important**: Use `-e`, not `-u` — `group_vars/all.yml` sets `ansible_user: ansible` and takes precedence over `-u`.

---

## Code Style

### Ansible

- **Indentation**: 2 spaces, no tabs
- **Task names**: Every task MUST have a descriptive `name:` starting with uppercase letter
- **Variable naming**: Prefix with role name (e.g., `hardening_lan_subnet`, `mac_tweaks_kernel_modules`)
- **No hardcoded IPs/hostnames**: Use inventory variables
- **Architecture conditions**: Use `ansible_architecture`, never hostname-based conditionals:
  ```yaml
  when: ansible_architecture == "x86_64"   # MBA nodes
  when: ansible_architecture == "aarch64"  # Raspberry Pi nodes
  ```
- **Service start tasks**: Newly installed services need `ignore_errors: "{{ ansible_check_mode }}"` on start/restart tasks and handlers so `--check` mode doesn't fail
- **Handlers**: Use handlers for service restarts, not inline tasks

### Kubernetes / Helm

- **Helm values**: All overrides in `cluster/values/<chart-name>.yaml` — nothing inline in playbooks
- **Pinned versions**: NO `latest` for images, charts, or k3s — always pin versions
- **Namespaces**: Only these are permitted: `platform`, `longhorn-system`, `monitoring`, `apps`, `flux-system`, and the CI runner pairs `ci-finance`, `ci-finance-system`, `ci-club`, `ci-club-system` (ADR 0006); the enforced list is `policy/kubernetes/namespace-allowlist.rego`
- **ServiceMonitors**: Must live in `monitoring` namespace with label `release: kube-prometheus-stack` — never in `apps`
- **Resource limits**: REQUIRED for all workloads in `apps` namespace

### Secrets

- **NEVER** commit plaintext secrets — ever
- **Always** encrypt with SOPS before committing: `sops -e -i <file>`
- Files matching `.sops.yaml` rules are auto-encrypted on `sops -e -i`
- Use `no_log: true` on sensitive Ansible tasks

### YAML

- 2-space indentation
- No trailing whitespace
- Quotes around strings that could be misinterpreted (e.g., `"yes"`, `"no"`, strings with colons)

---

## Known Lint Rules (ansible-lint production profile)

| Issue | Fix |
|-------|-----|
| Task name starts lowercase | Capitalize: `"Fail2ban ..."` not `"fail2ban ..."` |
| `var-naming[no-role-prefix]` | Prefix vars with role name: `mac_tweaks_*` |
| `args[module]` on loop with template value | Use explicit tasks instead of loop for static choices |
| `stdout_callback = yaml` | Use `stdout_callback = ansible.builtin.default` + `result_format = yaml` |
| `validate:` on SSH drop-in | Don't use `validate:` for `/etc/ssh/sshd_config.d/*.conf` — `sshd -t` needs a full config file |

---

## Repository Conventions

### Worklog Requirement

**Every change** to this repository MUST have a corresponding worklog in `.claude/worklogs/`.

Worklog template: `.claude/worklog-template.md`

### Version Pinning

- **NO `latest` tags** — all versions must be pinned
- k3s version: `infra/roles/k3s/defaults/main.yml` (`k3s_version`)
- Helm chart versions: In `cluster/values/<chart>.yaml` (`version:` field) or in playbook `chart_version:`
- Container images: Pinned tags in deployment manifests — see
  `.github/dependabot.yml`'s `docker` ecosystem entries for which image
  locations are covered automatically
- Ansible collections: `infra/requirements.yml` (exact pins — Dependabot
  cannot track these; see "Ansible Collection Updates" below)

### Ansible Collection Updates (Manual)

`infra/requirements.yml` pins every Ansible collection to an exact
version. "ansible-galaxy" is not a supported Dependabot
package-ecosystem (tracked upstream at
`github.com/dependabot/dependabot-core#3522`, open since 2021, still
unimplemented), so these bumps are manual:

1. Check the current version: `ansible-galaxy collection list`.
2. Check the latest published version via the Galaxy API:
   `https://galaxy.ansible.com/api/v3/plugin/ansible/content/published/collections/index/<namespace>/<name>/`
   (`highest_version.version` in the JSON response).
3. Bump the `version:` field in `infra/requirements.yml`, re-install
   (`ansible-galaxy collection install -r infra/requirements.yml -p ~/.ansible/collections`),
   and re-run the affected playbook(s) with `--check --diff` before a
   real run.

### Helm Chart Version Tracking (Automated Freshness Check)
- Container images: Pinned tags for every image; the 11 platform images listed in "Digest-Pinned Platform Images" below also carry a digest (`repo:tag@sha256:...`) — Flux-managed app images (auth-service, device-service, furchert-ch, data-service) stay tag-pinned via `ImagePolicy`/Flux image automation instead
- Python packages: `infra/requirements.yml`
- GitHub Actions `uses:` steps: full commit SHA with a `# vX.Y.Z` comment in `.github/workflows/{ci,codeql,helm-chart-freshness}.yml` — see the header comment in `ci.yml` for the re-pinning procedure (`gh api repos/<owner>/<repo>/git/ref/tags/<tag>`). The `Check Action Pins` job (`scripts/check-action-pins.py`, parses the workflow YAML) fails on any `uses:` value that is not a local path, a full commit SHA or a `docker://…@sha256:` digest. Dependabot's `github-actions` entry has a 7-day `cooldown` for version updates (security updates skip it)
- CI-downloaded binaries (shellcheck, actionlint, kustomize, kubeconform, conftest, promtool in `ci.yml`): sha256-verified against the upstream release's own checksum before extraction, and the verified binary itself is the one that runs — ShellCheck in a single step with no third-party action (homelab-device-service#126)

### Digest-Pinned Platform Images

The 11 platform images (open-webui, litellm, n8n, cloudflared, pgvector,
postgres-exporter, mosquitto, mosquitto-exporter, coroot-node-agent,
victoria-logs, fluent-bit) are pinned by **tag
and digest** (`repo:tag@sha256:...`), not tag alone — a tag can be
repointed upstream/registry-side without changing what's in git, but a
digest can't. The `image:`/`image.tag` line with its multi-arch **index**
digest is the source of truth. The comment above it says what matters for
an upgrade. Leave version and digest out of it for the images that Dependabot
bumps (open-webui, litellm, n8n), because Dependabot changes only the
image line. If a comment does say "Pinned <version>" or names a digest, it
must match: the CI job `Check Image Pins` fails otherwise.

**Locations:**
- `cluster/apps/{open-webui,litellm,n8n}/deployment.yaml` — `image:` field
- `cluster/monitoring/coroot-node-agent/daemonset.yaml` — `image:` field (in the
  CI kubeconform/conftest loops like the three above)
- `cluster/values/cloudflared.yaml` — `image.tag` (see that file's own
  comment for why the digest lives in `tag` rather than a dedicated field)
- `cluster/values/{victoria-logs-single,fluent-bit}.yaml` — `image.tag`, bumped
  together with the chart version in `42_logging.yml`
- `infra/playbooks/50_apps_infra.yml` — `image:` field for pgvector,
  postgres-exporter, mosquitto, and mosquitto-exporter (embedded
  `kubernetes.core.k8s` tasks)

**Bumping a digest (whether moving to a new tag, or re-verifying the current one):**

1. Resolve the **multi-arch index digest** — never a per-platform one, since this
   cluster mixes arm64 (raspi5) and amd64 (mba1, mba2) nodes — and confirm
   both architectures are present, per INTERFACES.md § 11 "Multi-Architecture
   Interface" (`docker buildx imagetools inspect <repo>:<tag>`; its top "Digest:"
   line is the index digest to use in `repo:tag@sha256:<digest>`). If either
   architecture is missing, do not pin (the image wouldn't run on part of the cluster).
2. Update the `image:` (or `image.tag`) line to `repo:<new-tag>@sha256:<index-digest>`
   and any version, digest or resolution date in the comment above it.
3. Validate:
   - all of them: `python3 scripts/check-image-pins.py` (CI job `Check Image Pins`) checks that
     every image reference in `cluster/`, `infra/playbooks/` and `infra/roles/` has the form
     `repo:tag@sha256:<64-hex-digest>` and matches its comment.
   - `cluster/apps/{open-webui,litellm,n8n}/deployment.yaml`: also covered by
     `scripts/validate-manifests.sh` and the
     `| conftest test --policy policy/kubernetes/ --all-namespaces -` loop in
     "Reproducing each check locally" below (open-webui, litellm, and n8n are already
     in both directory lists; `deny-latest-image.rego` already accepts any `@sha256:...`-suffixed
     reference regardless of tag).
   - `cluster/values/{victoria-logs-single,fluent-bit}.yaml`: the CI job `Test Log Pipeline`
     also runs both images with the rendered config.
   - `cluster/values/cloudflared.yaml` and `infra/playbooks/50_apps_infra.yml`
     (pgvector, postgres-exporter, mosquitto, mosquitto-exporter): not rendered by
     `kustomize build` and out of scope for CI's `enforce-cluster-policies` job (see
     `.github/workflows/ci.yml` / `policy/kubernetes/README.md`) — run `ansible-lint
     infra/`; `check-image-pins.py` is the only automated check of these images.
4. `ansible-playbook infra/playbooks/50_apps_infra.yml --check --diff` (or the
   matching playbook) should show only the intended image-line change, no drift.

### Helm Chart Version Tracking (Dependabot Bumps)

Helm chart versions live inline in Ansible playbooks under
`infra/playbooks/` (look for `chart_version:`). A scheduled GitHub
Actions workflow, `.github/workflows/helm-chart-freshness.yml`, checks a
tracking-only umbrella chart at `.github/helm-tracking/Chart.yaml`
against each chart's live repository weekly (and on manual
`workflow_dispatch`) and opens/updates a single tracking issue titled
"Helm chart versions behind upstream (automated)" when any chart falls
behind. (This replaced Dependabot's `helm` ecosystem, which pointed at
the same tracking chart for over three months without ever opening a
PR despite real available updates — see `.github/dependabot.yml`'s
comment block for the investigation.)

The same workflow compares the CI runner image and the ARC charts (ADR 0006)
with their GitHub releases. Their pins are read from where they are used
(`cluster/values/gha-runner-scale-set.yaml`, `ci_runner_chart_version` in
`56_ci_runner.yml`), so they have no entry in the tracking chart. An outdated
runner image also gets a comment with a date, because GitHub stops serving old
runners (`DEPLOYMENT.md` "CI runner", "Updates").

**When that issue appears:**

1. Read the comment above the outdated dependency in
   `.github/helm-tracking/Chart.yaml` — it names the
   `infra/playbooks/<file>.yml` that holds the real pin.
2. Bump the `version:` field for that dependency in
   `.github/helm-tracking/Chart.yaml`, and in the same PR update the
   matching `chart_version: "..."` line in that playbook.
3. Skim the chart's upstream release notes for breaking changes
   (`https://github.com/<owner>/<chart>/releases` or the chart
   repository's index).
4. If the chart ships CRDs (cert-manager, kube-prometheus-stack,
   longhorn), check the chart's upgrade notes for required CRD
   updates and apply them before the playbook run. A
   kube-prometheus-stack bump that changes the Prometheus version also
   bumps `PROMETHEUS_VERSION` and `PROMETHEUS_SHA256` of the
   `test-prometheus-rules` job in `.github/workflows/ci.yml`.
5. Merge, then run the relevant playbook
   (`ansible-playbook infra/playbooks/<file>.yml -l <node>`) to pick
   up the new chart. The tracking issue is closed automatically by the
   next scheduled workflow run once all charts are current again.

**Never install or render** `.github/helm-tracking/Chart.yaml` — it is
tracking metadata only. The header of that file documents the full
rationale.

### IP Addresses

- Node IPs are **static or DHCP-reserved** in `infra/inventory/hosts.yml`
- k3s requires **stable node IPs**
- Never hardcode IPs in role code — use inventory variables

### File Ownership Guardrails

**NEVER mix these ownership models**:

| Resource | Owner | Do NOT |
|----------|-------|-------|
| n8n resources | Ansible (`52_n8n.yml`) | Add to `cluster/apps/kustomization.yaml` |
| LiteLLM resources | Ansible (`53_litellm.yml`) | Add to `cluster/apps/kustomization.yaml` |
| Open WebUI (Club Assistant) resources | Ansible (`54_club_assistant.yml`) | Add to `cluster/apps/kustomization.yaml` |
| Flux resources | Flux CD | Manually `kubectl apply` |
| App secrets | Ansible (`59_app_services.yml`) | Commit plaintext to git |

### Standard App Ownership

- **Flux-managed**: `auth-service`, `device-service`, `furchert-ch`, `data-service`
- **Ansible-managed**: `n8n`, `litellm`, `open-webui` (Club Assistant), PostgreSQL, InfluxDB, Mosquitto
- **Platform-managed**: cert-manager, cloudflared, Traefik, Longhorn, kube-prometheus-stack

---

## Documentation Ownership

Each file has a specific purpose to prevent drift:

| File | Responsibility | What belongs here |
|------|---------------|-------------------|
| **README.md** | Platform context | What this repo is, architecture, features, public URLs, APIs, status, repo structure |
| **INTERFACES.md** | Integration contracts | How services interact with the platform, namespace contract, service discovery, API/auth interfaces |
| **CONTRIBUTING.md** | Contributor workflow | This file — how to work on the repo, local setup, Ansible workflow, style guides |
| **DEPLOYMENT.md** | Cluster operations | How to deploy/operate the cluster, prerequisites, step-by-step, health checks, troubleshooting |
| **APP-DEPLOYMENT.md** | App developer guide | How external developers deploy THEIR apps on this platform |

---

## Adding New Components

### Adding a Flux-Managed App

**Prerequisites**:
- App has its own Git repository
- App uses timestamped image tags (`main-YYYYMMDDTHHmmss`)
- App needs automatic image updates

**Steps**:

1. Create Flux config directory:
   ```bash
   mkdir -p cluster/apps/<app-name>
   ```

2. Create these files in `cluster/apps/<app-name>/`:
   
   **kustomization.yaml**:
   ```yaml
   apiVersion: kustomize.config.k8s.io/v1beta1
   kind: Kustomization
   resources:
     - source.yaml
     - sync.yaml
     - imagerepo.yaml
     - imagepolicy.yaml
     - imageupdate.yaml
   ```
   
   **source.yaml**:
   ```yaml
   apiVersion: source.toolkit.fluxcd.io/v1
   kind: GitRepository
   metadata:
     name: <app-name>
     namespace: flux-system
   spec:
     interval: 10m
     url: git@github.com:doemefu/<app-name>.git
     secretRef:
       name: <app-name>-flux-auth
     branch: main
   ```
   
   **imagerepo.yaml**:
   ```yaml
   apiVersion: image.toolkit.fluxcd.io/v1
   kind: ImageRepository
   metadata:
     name: <app-name>
     namespace: flux-system
   spec:
     image: ghcr.io/doemefu/<app-name>
     interval: 10m
     secretRef:
       name: ghcr-auth
   ```
   
   **imagepolicy.yaml**:
   ```yaml
   apiVersion: image.toolkit.fluxcd.io/v1
   kind: ImagePolicy
   metadata:
     name: <app-name>
     namespace: flux-system
   spec:
     imageRepositoryRef:
       name: <app-name>
       namespace: flux-system
     filter:
       pattern: "^main-[0-9]{8}T[0-9]{6}$"
     policy:
       alphabetical:
         order: asc
   ```
   
   **imageupdate.yaml**:
   ```yaml
   apiVersion: image.toolkit.fluxcd.io/v1
   kind: ImageUpdateAutomation
   metadata:
     name: <app-name>
     namespace: flux-system
   spec:
     interval: 5m
     sourceRef:
       kind: GitRepository
       name: <app-name>
       namespace: flux-system
     update:
       strategy: Setters
       path: ./k8s
     git:
       commit:
         author:
           name: flux
           email: flux@example.com
         messageTemplate: "{{ .Object }}"
       push:
         branch: main
   ```

3. Add to cluster apps:
   ```bash
   # Edit cluster/apps/kustomization.yaml
   # Add <app-name> to resources list
   ```

4. **App repository setup**:
   - Create `k8s/` directory with all manifests
   - Create `k8s/kustomization.yaml` listing all manifest files
   - Add marker: `image: ghcr.io/...:main-<timestamp> # {"$imagepolicy": "flux-system:<app-name>"}`
   - Create SSH deploy key (write access) and store as Secret in `flux-system` namespace

5. Register Flux:
   ```bash
   kubectl apply -f cluster/flux-system/apps-sync.yaml
   ```

**Reference**: See `cluster/apps/device-service/` as a complete example.

### Adding a New Ansible Role

1. Get explicit approval (CLAUDE.md non-negotiable)
2. Check for existing coverage: `rg <concern> infra/roles/`
3. Structure:
   ```
   infra/roles/<role>/
     defaults/
       main.yml
     tasks/
       main.yml
     handlers/
       main.yml
   ```
4. All variables default in `defaults/main.yml`, prefixed with role name
5. Lint: `ansible-lint infra/roles/<role>/` must pass production profile
6. Verify idempotency: second run produces 0 changes

---

## Useful Commands Cheat Sheet

### Git

```bash
git status
git diff --stat
git log --oneline -- <path>
git grep "search_string"
```

### Ansible

```bash
ansible all --list-hosts
ansible-playbook <playbook>.yml --list-tags
ansible-playbook <playbook>.yml --tags "tag1,tag2"
ansible-playbook <playbook>.yml --check --diff
ansible-playbook <playbook>.yml -l <node>
ansible <node> -m setup
ansible <node> -m command -a "<command>"
```

### Kubernetes

```bash
export KUBECONFIG=~/.kube/homelab.yaml
kubectl get all -A
kubectl get pods -A -o wide
kubectl get events -A --sort-by='.lastTimestamp'
kubectl top nodes
kubectl top pods -A
kubectl port-forward -n <ns> svc/<svc> <local>:<remote>
kubectl logs -n <ns> <pod> [-f | --previous]
kubectl exec -it -n <ns> <pod> -- /bin/bash
kubectl describe -n <ns> <type>/<name>
```

### Flux

```bash
flux check
flux get all -A
flux get sources git -n flux-system
flux get kustomizations -n flux-system
flux reconcile kustomization <app> -n flux-system --with-source
flux logs -n flux-system --kind=Kustomization --name=<app>
flux suspend image update <app> -n flux-system
flux resume image update <app> -n flux-system
```

### SOPS

```bash
sops infra/inventory/group_vars/all.sops.yml
sops -e -i <file>
sops -d <file>
sops --decrypt --extract '["key"]' <file>
```

### Search

```bash
rg "pattern" .
rg -n "pattern"
rg -l "pattern"
rg -A 2 -B 2 "pattern"
rg --type yaml "pattern"
```

---

## Common Pitfalls

1. **Secrets in plaintext**: Run `git grep -n "password\|secret\|token\|key" --and --not -- ".sops.yml"` before committing
2. **Mixed ownership**: Don't add `n8n` or `litellm` to Flux `kustomization.yaml`
3. **Latest tags**: Always pin versions. Use `rg "latest" infra/ cluster/` to find violations
4. **Architecture**: Always verify images support both architectures before deploying
5. **Resource limits**: Always set for `apps` namespace. Check with `kubectl top pods -n apps`
6. **Documentation consistency**: After any code change, verify all references in docs match
7. **Stale `helm_repository` entries**: `kubernetes.core.helm_repository` (collection >=6.5.0)
   strips the trailing slash from `repo_url` and hard-fails ("Repository already have a
   repository named influxdata") if the locally cached Helm repo entry still has one — this hits
   `50_apps_infra.yml`'s InfluxData repo task on every run until fixed. Fix:
   `helm repo remove influxdata && helm repo add influxdata https://helm.influxdata.com`
8. **Sizing exporter sidecar CPU limits from idle usage**: `CPUThrottlingHigh` can fire on a
   scrape-only sidecar (e.g. `postgres-exporter`) even at tiny average CPU usage. Check the 24h
   throttled-CFS-period ratio in Prometheus
   (`rate(container_cpu_cfs_throttled_periods_total[24h]) /
   rate(container_cpu_cfs_periods_total[24h])`), not just `kubectl top`, before deciding whether
   to raise `limits.cpu` (see #68 — `requests` stayed unchanged, only `limits.cpu` moved
   100m → 250m).

---

## CI & Required Checks

Every push to a non-`main` branch and every PR targeting `main` runs the `CI`
workflow (`.github/workflows/ci.yml`). It's a single workflow with discrete,
self-descriptive jobs aggregated into one required `CI Summary` status check.

### Job dependency graph

```
detect-changes  (Detect Changed Areas — dorny/paths-filter dispatcher)
      │
      ├─► lint-yaml                       (Lint YAML)
      ├─► lint-shell                      (Lint Shell Scripts)
      ├─► lint-workflows                  (Lint GitHub Workflows — actionlint)
      ├─► check-action-pins               (Check Action Pins — uses: allowlist)
      ├─► check-image-pins                (Check Image Pins — tag, digest, comment)
      ├─► ansible-lint                    (Ansible Lint)
      ├─► validate-kubernetes-manifests   (kustomize build → kubeconform)
      ├─► test-prometheus-rules           (Test Prometheus Rules — promtool)
      └─► enforce-cluster-policies        (kustomize build → conftest)
                          │
                          ▼
                   ci-summary  (CI Summary — required status check)
```

Path filtering keeps PRs fast: a `cluster/`-only change skips Ansible Lint, an
`infra/`-only change skips kubeconform and conftest (except
`infra/roles/k3s/defaults/main.yml`, which holds the Kubernetes version), a
docs-only change skips both, and so on. A change to `ci.yml` itself runs every
job. The filters use `predicate-quantifier: some-with-excludes`, so a `!…`
pattern only excludes; a file that changes a job's result must be listed in that
job's filter. `CI Summary` is the only check the branch ruleset requires; it
passes when every dependency is `success` or `skipped` and fails on any
`failure`/`cancelled`.

### What each check enforces

| Check | Enforces |
|---|---|
| Lint YAML | Repo-wide YAML style (`.yamllint`); `infra/` is excluded (ansible-lint runs its own). |
| Lint Shell Scripts | `shellcheck` (pinned version; release asset checked against a pinned sha256) over `scripts/`. |
| Lint GitHub Workflows | `actionlint` over `.github/workflows/`. |
| Check Action Pins | `scripts/check-action-pins.py`: parses `.github/workflows/`; every `uses` value is a local path, `owner/repo@<40-hex SHA>` or `docker://…@sha256:<digest>`. |
| Check Image Pins | `scripts/check-image-pins.py`: every container image reference in `cluster/`, `infra/playbooks/` and `infra/roles/` has a tag and a digest, and a "Pinned <version>" comment or a digest in the comment matches it. |
| Ansible Lint | `ansible-lint` (production profile) over `infra/`. |
| Validate Kubernetes Manifests | `scripts/validate-manifests.sh`: `kustomize build` for each per-app overlay, the plain monitoring manifests and the root `cluster/` kustomization (the generated Flux bundle), validated by `kubeconform` (strict + CRD catalog). Blocking for the live Kubernetes version, taken from `k3s_version` in `infra/roles/k3s/defaults/main.yml`; report-only (warnings and a job summary) for the next two minor versions (`X.Y+1.0`, `X.Y+2.0`). A built-in kind whose apiVersion has no schema for a version counts as invalid (removed API). |
| Test Prometheus Rules | `scripts/promtool-test-rules.sh`: `promtool check rules` and the unit tests in `cluster/values/tests/*.test.yml` for the custom rules in `cluster/values/kube-prometheus-stack.yaml`. Runs when that file, the tests, the script or `ci.yml` change. |
| Enforce Cluster Policies | Conftest/OPA policies in `policy/kubernetes/` enforcing the CLAUDE.md non-negotiables (no `:latest`, resource limits in `apps`, namespace allowlist, no `cluster-admin` for `apps` subjects). |

### Reproducing each check locally

```bash
# YAML
pip install "yamllint==1.35.1"
yamllint -c .yamllint .

# Shell — CI runs shellcheck over the whole scripts/ dir
find scripts -type f -name '*.sh' -print0 | xargs -0 shellcheck

# GitHub Actions workflows (checksum from the upstream release, same as CI — see .github/workflows/ci.yml)
curl -fsSLO https://github.com/rhysd/actionlint/releases/download/v1.7.7/actionlint_1.7.7_linux_amd64.tar.gz
# `&&`-chained (not a bare sequence) so a checksum mismatch actually stops the install —
# unlike a bare `set -e`-less script, this doesn't rely on the caller's shell options.
echo "023070a287cd8cccd71515fedc843f1985bf96c436b7effaecce67290e7e0757  actionlint_1.7.7_linux_amd64.tar.gz" | sha256sum -c - \
  && sudo tar -xzf actionlint_1.7.7_linux_amd64.tar.gz -C /usr/local/bin actionlint
actionlint

# Action pins (allowlist; needs PyYAML, CI pins pyyaml==6.0.3)
python3 scripts/check-action-pins.py

# Container image pins (needs PyYAML as above)
python3 -m unittest discover -s scripts/tests
python3 scripts/check-image-pins.py

# Ansible
ansible-lint infra/

# Kubernetes schema validation (live version blocking, next two minors report-only;
# override the next versions with KUBERNETES_NEXT_VERSIONS="1.33.13 1.34.12")
brew install kustomize kubeconform jq
scripts/validate-manifests.sh

# Prometheus rules — promtool from the Prometheus release that CI pins
# (PROMETHEUS_VERSION in ci.yml; take the checksum for your platform from the release's sha256sums.txt)
pip install "pyyaml==6.0.3"
PROMTOOL=/path/to/promtool scripts/promtool-test-rules.sh

# Cluster policies — CI evaluates each rendered directory with --all-namespaces
brew install conftest
conftest verify --policy policy/kubernetes/
for d in cluster/apps/auth-service cluster/apps/device-service cluster/apps/data-service \
         cluster/apps/mcp-hub cluster/apps/litellm cluster/apps/n8n cluster/apps/open-webui \
         cluster/apps/club-mcp cluster/monitoring/coroot-node-agent cluster/monitoring/logging \
         cluster/apps cluster; do
  kustomize build "$d" | conftest test --policy policy/kubernetes/ --all-namespaces -
done
```

### Branch ruleset

`main` is protected by the committed GitHub ruleset at
`.github/rulesets/main-branch.json`. It requires:

- A pull request with at least one approving review (stale reviews dismissed on push).
- Status checks `CI Summary` and `CodeQL` green, on a branch up-to-date with `main`.
- No force-push, no branch deletion.

Renaming the `CI Summary` or `CodeQL` job display names breaks the ruleset
silently — see `.github/rulesets/README.md` for the name contract and the
`gh api` commands to install/update the ruleset.

