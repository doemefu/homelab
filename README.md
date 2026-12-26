# Homelab Platform — Infrastructure Overview

This is the **Infrastructure-as-Code** repository for a heterogeneous Kubernetes homelab cluster running on Raspberry Pis and MacBook Airs. This repository provides the platform layer; application code lives in separate repositories and is deployed onto this platform.

---

## Architecture

### Network Topology

```text
Internet → Cloudflare Tunnel → cloudflared (in-cluster) → ClusterIP Services
                                       │                  (per-host routes in
                                       │                   infra/playbooks/40_platform.yml)
                                       ▼
                                LAN (192.168.1.0/24)

Traefik handles in-cluster Ingress only (cert-manager-issued TLS, intra-LAN
hostnames). Public hostnames bypass Traefik — Cloudflare Tunnel routes them
directly to the backing Service per the rules in 40_platform.yml.
```

### Node Inventory

> raspi4 (Raspberry Pi 4, 192.168.1.163) was removed from the cluster on 2026-12-12; see [DEPLOYMENT.md](DEPLOYMENT.md) "Node removal: raspi4 (2026-12-12)".

| Hostname | Hardware | Arch | RAM | k3s Role | IP Address |
|----------|----------|------|-----|-----------|------------|
| `raspi5` | Raspberry Pi 5 | arm64 | 8 GB | Control-Plane + Worker | 192.168.1.61 |
| `mba1` | MacBook Air 2020 (i5) | amd64 | 8 GB | Worker | 192.168.1.66 |
| `mba2` | MacBook Air 2019 (i5) | amd64 | 8 GB | Worker | 192.168.1.16 |

### Namespace Layout

| Namespace | Purpose | Managed By |
|-----------|---------|------------|
| `platform` | Cluster infrastructure (cert-manager, cloudflared, Traefik) | Ansible |
| `longhorn-system` | Longhorn distributed storage | Helm (k3s) |
| `monitoring` | Prometheus, Grafana, Alertmanager, ServiceMonitors | Ansible/Helm |
| `apps` | Application workloads + shared infrastructure (PostgreSQL, InfluxDB, Mosquitto, n8n, LiteLLM, Open WebUI) | Mixed |
| `flux-system` | Flux CD controllers | Flux (self-managed) |
| `ci-finance`, `ci-finance-system`, `ci-club`, `ci-club-system` | Optional CI runner (ADR 0006); exist only after playbook 56, the `ci-club` pair once `club-assistant` is enabled | Ansible |

---

## Technology Stack

### Provisioning & Configuration
- **Provisioning**: Ansible (idempotent, self-discovering playbooks)
- **Secrets Management**: SOPS + age (no plaintext secrets in git)
- **GitOps**: Flux CD (image automation for auth-service, device-service, furchert-ch, data-service, mcp-hub)

### Kubernetes Platform
- **Distribution**: k3s v1.32.13+k3s1, containerd 2.1.5 (lightweight, embedded SQLite datastore on the single control plane, ServiceLB)
- **Ingress**: Traefik (with Cloudflare Tunnel)
- **TLS**: cert-manager v1.17.1 with Let's Encrypt (DNS-01 challenge via Cloudflare)
- **CNI**: Flannel (VXLAN overlay; WireGuard can be selected with `k3s_flannel_backend`, see [DEPLOYMENT.md](DEPLOYMENT.md#encrypt-pod-traffic-between-nodes-wireguard))

### Storage
- **Primary**: Longhorn v1.7.2 (distributed block storage, RF=2, default StorageClass)
- **Fallback**: local-path (non-default, for node-local/ephemeral storage)
- **Backup**: Restic (daily at 03:00 on raspi5, repository on root filesystem; covers `/etc/rancher/k3s`, the k3s server token, and a consistent copy of the k3s SQLite datastore); manual, verified copies of the repository to the operator's Mac via `scripts/copy-restic-repo.sh` into `backups/restic/<run>/` — see DEPLOYMENT.md "Off-node copy to the operator's Mac (#91)"
- **Snapshots**: Longhorn RecurringJob `daily-snapshot` (daily at 02:00 node-local time, retain 7, `groups: [default]` — auto-covers postgresql/influxdb2/mosquitto/n8n/open-webui plus grafana; the Prometheus TSDB volume is excluded into a separate `metrics` group, which takes no snapshots and instead runs a nightly filesystem trim (`metrics-filesystem-trim`, 05:00), see DEPLOYMENT.md "Excluded volumes: the metrics group (#101)"); local-only, not an off-cluster backup — see DEPLOYMENT.md "Recurring Snapshots (#63)"
- **Off-cluster app data**: manual dumps to the operator's Mac via `scripts/backup-app-data.sh` (pg_dumpall + per-database dumps, `influx backup`, n8n exports, PVC archives for n8n/open-webui/grafana, mosquitto.db) into `backups/<run>/`; there is no Longhorn `BackupTarget`, and the dumps are LAN-local, not off-site — see DEPLOYMENT.md "App-data backups to the operator's Mac (#64)"

### Observability
- **Metrics**: kube-prometheus-stack v69.3.1 (Prometheus operator)
- **Dashboards**: Grafana (public at `https://grafana.furchert.ch`)
- **Alerting**: Alertmanager with Discord webhook receiver
- **Exporters**: Node Exporter (DaemonSet, incl. textfile collector), postgres-exporter, mosquitto-exporter
- **Backup alerting**: restic and the Longhorn recurring jobs alert to Discord on failure or
  staleness (#92) — see [DEPLOYMENT.md § Alerting Decisions](DEPLOYMENT.md#alerting-decisions);
  the Mac-side app-data dumps are a manual monthly check
- **Not monitored**: kube-controller-manager, kube-scheduler, kube-proxy — k3s runs these
  embedded in the server/agent process bound to `127.0.0.1` with no exposed scrape endpoints;
  their chart scrape configs and alert rule groups are disabled in
  `cluster/values/kube-prometheus-stack.yaml` (see
  [DEPLOYMENT.md § Alerting Decisions](DEPLOYMENT.md#alerting-decisions))
- **Network-monitoring alerting**: data-service is scraped via a ServiceMonitor; `NetmonCollectorStale`
  and `NetmonDataServiceDown` (rule group `homelab-netmon`) alert to Discord — see
  [DEPLOYMENT.md § data-service NM-1](DEPLOYMENT.md#data-service-nm-1-cloudflare-keys-scrape-and-alerts)

### External Access
- **Tunnel Provider**: Cloudflare Tunnel (cloudflared v0.1.2 helm chart), 2 replicas on different nodes with a PodDisruptionBudget (#322)
- **DNS**: Cloudflare-managed domains

### Application Infrastructure (Shared Services in `apps` namespace)
- **PostgreSQL**: v17 (pgvector 0.8.6-pg17 image, with postgres-exporter v0.20.1)
- **InfluxDB**: v2.x (with 30d retention, `homelab` org)
- **Mosquitto**: v2.1.2-alpine MQTT broker (with mosquitto-exporter v0.6.3)

### Application Runtimes
- **n8n**: v2.37.10 (workflow automation, Ansible-managed; image changes need `-e n8n_image_change_ack`, see DEPLOYMENT.md)
- **LiteLLM**: v1.100.0 (AI gateway, OpenAI-compatible, non-root image, Ansible-managed)
- **Open WebUI (Club Assistant)**: v0.11.4 (chat UI, Ansible-managed via `54_club_assistant.yml`, public at `club.furchert.ch`)

---

## Platform Features

| Area | Feature | Source of Truth |
|------|---------|-----------------|
| **Provisioning** | Idempotent node bootstrap, base hardening, storage setup | `infra/playbooks/00_bootstrap.yml`, `10_base.yml`, `infra/roles/{base,hardening,storage,mac_tweaks,netmon_node}` |
| **Kubernetes** | k3s install/upgrade, Traefik config, cert-manager, Cloudflare tunnel | `infra/playbooks/20_k3s.yml`, `40_platform.yml` |
| **Storage** | Longhorn as default StorageClass (RF=2), local-path as non-default fallback | `infra/playbooks/30_longhorn.yml`, `cluster/values/longhorn.yaml` |
| **Observability** | kube-prometheus-stack, ServiceMonitors, Alertmanager→Discord, coroot-node-agent egress metrics (NM-2, spike-gated), pod logs in VictoriaLogs via Fluent Bit (#120) | `infra/playbooks/41_monitoring.yml`, `42_logging.yml`, `cluster/values/{kube-prometheus-stack,victoria-logs-single,fluent-bit}.yaml`, `cluster/monitoring/{coroot-node-agent,logging}/` |
| **Shared Infrastructure** | PostgreSQL 17, InfluxDB 2, Mosquitto 2 (+ exporters) | `infra/playbooks/50_apps_infra.yml`, `cluster/values/{postgresql,influxdb2}.yaml` |
| **App Runtimes** | n8n, LiteLLM, Open WebUI (Club Assistant) | `infra/playbooks/52_n8n.yml`, `53_litellm.yml`, `54_club_assistant.yml` |
| **CI runner (optional)** | Self-hosted GitHub Actions runner for private repositories, standby, not Flux | `infra/playbooks/56_ci_runner.yml`, `cluster/ci-runner/` |
| **App Secrets/Bootstrap** | Auth/device/n8n/litellm secrets + DB bootstrap | `infra/playbooks/59_app_services.yml` |
| **GitOps** | Flux CD sync + image automation for auth-service/device-service/furchert-ch/data-service/mcp-hub | `cluster/flux-system/apps-sync.yaml`, `cluster/apps/{auth-service,device-service,furchert-ch,data-service,mcp-hub}` |
| **Backup** | Restic node backups (daily 03:00) + Longhorn recurring volume snapshots (daily 02:00, retain 7, `groups: [default]`, Prometheus TSDB excluded into the `metrics` group, trimmed nightly instead — #101, #106) + manual app-data dumps and restic repository copies to the operator's Mac (#64, #91) | `infra/roles/storage/`, `infra/playbooks/10_base.yml`, `infra/playbooks/30_longhorn.yml`, `scripts/backup-app-data.sh`, `scripts/copy-restic-repo.sh` |

---

## Public URLs and API Surfaces

All external access is via Cloudflare Tunnel. Canonical hostnames are configured in `infra/playbooks/40_platform.yml`.

### Endpoints

| URL | Type | Backing Service | Port | Notes |
|-----|------|------------------|------|-------|
| `ssh.furchert.ch` | SSH access | Node raspi5 | 22 | Cloudflare Access SSH proxy |
| `https://grafana.furchert.ch` | Web UI | `kube-prometheus-stack-grafana.monitoring.svc` | 80 | Grafana dashboard, login: admin |
| `https://auth.furchert.ch` | Service API | `auth-service.apps.svc:8080` | 8080 | JWT authentication service |
| `https://device.furchert.ch` | Service API | `device-service.apps.svc:8081` | 8081 | IoT device management service |
| `https://n8n.furchert.ch` | Web UI + Webhooks | `n8n.apps.svc:80` | 80 | Workflow automation platform (container: 5678) |
| `https://ai.furchert.ch` | OpenAI-compatible API + UI | `litellm.apps.svc:4000` | 4000 | LiteLLM AI gateway |
| `https://club.furchert.ch` | Web UI | `open-webui.apps.svc:80` | 80 | Club Assistant (Open WebUI) chat UI (container: 8080) |
| `https://mcp.furchert.ch/mcp` | MCP endpoint | `mcp-hub.apps.svc:8083` | 8083 | Read-only mail and calendar tools for the claude.ai connector (OAuth via auth-service) |
| `https://furchert.ch` | Web UI | `furchert-ch.apps.svc:3000` | 3000 | Public site (Next.js); apex only — `www.furchert.ch` is a Cloudflare 301 redirect to apex, not a tunnel route |

### OIDC/OAuth2 Endpoints (Auth Service)

| URL | Purpose | Used By |
|-----|---------|---------|
| `https://auth.furchert.ch/.well-known/openid-configuration` | OIDC discovery | OIDC clients that configure themselves from the issuer |
| `https://auth.furchert.ch/oauth2/authorize` | Authorization endpoint | LiteLLM SSO |
| `https://auth.furchert.ch/oauth2/token` | Token endpoint | LiteLLM SSO |
| `https://auth.furchert.ch/userinfo` | UserInfo endpoint | LiteLLM SSO |

### LiteLLM API Endpoints

| Method | Path | Description |
|--------|------|-------------|
| GET | `/health/liveliness` | Liveness probe |
| GET | `/health/readiness` | Readiness probe |
| GET | `/v1/models` | List available models |
| POST | `/v1/chat/completions` | OpenAI-compatible chat completions |
| GET | `/ui` | Web dashboard |

**Authentication**: Bearer token — `Authorization: Bearer <LITELLM_MASTER_KEY>`

**Available Routes**: `mistral-large`, `mistral-small`, `mistral-devstral`, `mistral-magistral`, `mistral-codestral` (all via latest aliases, Mistral-only; Anthropic disabled)

---

## Internal Service Endpoints

Services available for in-cluster consumption via Kubernetes DNS.

### Shared Infrastructure (`apps` namespace)

| Service | FQDN | Port | Notes |
|---------|------|------|-------|
| PostgreSQL 17 | `postgresql.apps.svc.cluster.local` | 5432 | Metrics: `:9187/metrics` (postgres-exporter) |
| InfluxDB 2 | `influxdb2.apps.svc.cluster.local` | 80 | Metrics: `/metrics` (same port; container listens on 8086) |
| Mosquitto 2 | `mosquitto.apps.svc.cluster.local` | 1883 | MQTT broker, ClusterIP (in-cluster only); broker users with passwords and per-user ACLs (homelab#122) |
| Mosquitto Exporter | `mosquitto-metrics.apps.svc.cluster.local` | 9234 | Prometheus metrics endpoint |
| LiteLLM | `litellm.apps.svc.cluster.local` | 4000 | AI gateway |
| n8n | `n8n.apps.svc.cluster.local` | 80 | Workflow automation (container: 5678) |

### Flux-Managed Services

| Service | FQDN | Port | Status |
|---------|------|------|--------|
| auth-service | `auth-service.apps.svc.cluster.local` | 8080 | Deployed, Flux-managed |
| device-service | `device-service.apps.svc.cluster.local` | 8081 | Deployed, Flux-managed |
| furchert-ch | `furchert-ch.apps.svc.cluster.local` | 3000 | Deployed, Flux-managed |
| data-service | `data-service.apps.svc.cluster.local` | 8082 | Deployed, Flux-managed (no tunnel route) |
| mcp-hub | `mcp-hub.apps.svc.cluster.local` | 8083 | Deployed, Flux-managed; public as `mcp.furchert.ch` |

> Home Assistant was removed from the cluster on 2026-12-12 (a separate install outside the cluster replaces it).

---

## Current Status

### Milestones Completed

| # | Status | Deliverable |
|---|--------|-------------|
| M1 | ✅ Done | Ansible baseline + hardening — all 4 nodes |
| M2 | ✅ Done | k3s cluster + Traefik + cert-manager + Cloudflare Tunnel |
| M3 | ✅ Done | Longhorn v1.7.2 + RF=2 + Worker-Failover test |
| M4 | ✅ Done | Monitoring (kube-prometheus-stack v69.3.1 + Grafana) + Restic Backups |
| M5 | ✅ Done | Production-ready: examples/ created, Grafana PVC, Alertmanager → Discord |
| M6 | ✅ Done | App infrastructure: PostgreSQL 17, InfluxDB 2, Mosquitto 2, Home Assistant |
| M7 | ✅ Done | Flux CD GitOps: auto-deployments for auth-service + device-service |
| M8 | ✅ Done | LiteLLM AI gateway v1.83.7-stable.patch.1 + public endpoint |

### Resolved Issues

| Item | Description | Status |
|------|-------------|--------|
| mba1/mba2 SSH tunnel | No Cloudflare Tunnel hostname for mba1/mba2; off-LAN they are reached through raspi5 as SSH jump host | ⚠️ Open (see below) |
| Off-cluster app-data backups + restore tests | Manual app-data dumps to the operator's Mac + restic datastore fix implemented via #64 — see [DEPLOYMENT.md](DEPLOYMENT.md) "App-data backups to the operator's Mac (#64)" | ✅ Resolved (#64) — first run 2026-09-08, restore tests (a) PostgreSQL + (b) PVC archive PASS (DEPLOYMENT.md restore test log) |
| `KubeControllerManagerDown` / `KubeSchedulerDown` / `KubeProxyDown` | Fired as permanent critical false positives since install (2026-05-16) — k3s embeds these 3 components with zero exposed scrape targets | ✅ Resolved (#68) — scrape configs + alert rule groups disabled, see [DEPLOYMENT.md § Alerting Decisions](DEPLOYMENT.md#alerting-decisions) |
| k3s kine/SQLite compaction stall | Datastore grew to 5 GB on raspi5 (2026-09-23) after kine's online compactor stalled for ~5 days, degrading the API server | ⚠️ Mitigated, follow-ups open (#129) — offline compaction runbook + script added, see [DEPLOYMENT.md § k3s datastore (kine/SQLite) maintenance](DEPLOYMENT.md#k3s-datastore-kinesqlite-maintenance) |

> **Note on worker SSH**: mba1 and mba2 have no Cloudflare Tunnel hostname; the only SSH route in `cf_ingress_body` (`infra/playbooks/40_platform.yml`) is `ssh.furchert.ch` → raspi5. Off-LAN, the other nodes are reached through raspi5 as SSH jump host, see [DEPLOYMENT.md](DEPLOYMENT.md) "Off-LAN kubectl / Ansible Access".

---

## Security Baseline

| Area | Configuration |
|------|---------------|
| **SSH** | Keys only, `PasswordAuthentication no`, `PermitRootLogin no`, `MaxAuthTries 3` |
| **Firewall (UFW)** | Default deny incoming; LAN-only rules for k3s, Longhorn, Node Exporter ports |
| **Secrets** | SOPS + age encryption; no plaintext in git; age key stored outside repo |
| **Container Images** | No `:latest` tags anywhere; the platform images (list: CONTRIBUTING.md) are pinned by tag **and** SHA-256 digest (`repo:tag@sha256:...`, #57) — see CONTRIBUTING.md § "Digest-Pinned Platform Images" |
| **External Exposure** | Exclusively via Cloudflare Tunnel (no public IPs, no port forwarding) |
| **Namespaces** | Isolated: `platform`, `longhorn-system`, `monitoring`, `apps`, `flux-system`; optional `ci-*` pairs for the CI runner (ADR 0006) |
| **Storage** | Longhorn default (RF=2), local-path non-default fallback |
| **Access Control** | No cluster-admin ServiceAccounts in `apps` namespace |

---

## Repository Structure

```text
infra/
  inventory/
    hosts.yml                 # Node IPs and group assignments
    group_vars/
      all.yml                  # Common variables (non-secret)
      all.sops.yml             # Encrypted secrets (SOPS + age)
      all.sops.yml.example     # Template with CHANGE_ME placeholders
      k3s_server.yml           # Control-plane specific vars
      k3s_agent.yml            # Worker node vars
      mac.yml                  # Mac-specific tweaks
      docker_hosts.yml         # Docker host configuration
  playbooks/                 # Sequential deployment (00_bootstrap → 59_app_services)
    00_bootstrap.yml          # Initial node setup (Python, ansible user, SSH key)
    10_base.yml               # Base packages, hardening, UFW, fail2ban
    20_k3s.yml                # k3s installation and configuration
    30_longhorn.yml           # Longhorn storage system
    40_platform.yml           # cert-manager, Cloudflare Tunnel, Traefik
    41_monitoring.yml         # kube-prometheus-stack (Helm)
    42_logging.yml            # Log pipeline: VictoriaLogs + Fluent Bit (Helm)
    50_apps_infra.yml         # Shared app infrastructure (PostgreSQL, InfluxDB, Mosquitto)
    52_n8n.yml                 # n8n deployment (Ansible-managed)
    53_litellm.yml            # LiteLLM deployment (Ansible-managed)
    54_club_assistant.yml     # Open WebUI / Club Assistant deployment (Ansible-managed)
    56_ci_runner.yml          # Optional: self-hosted CI runner for private repositories (ADR 0006)
    59_app_services.yml       # App secrets and bootstrap (auth, n8n, litellm)
  roles/
    base/                     # Hostname, timezone, NTP, packages, unattended-upgrades
    hardening/                # UFW, fail2ban, SSH hardening
    storage/                  # Restic, backup directories, external mount
    mac_tweaks/               # Lid-close fix, T2 kernel modules, scheduled reboot (#102)
    k3s/                      # k3s server + agent install
    longhorn_prereqs/         # open-iscsi, nfs-common, kernel modules
    observability_agent/      # Node Exporter preparation (placeholder)

cluster/
  flux-system/                # Flux CD bootstrap and GitOps sync
    gotk-components.yaml       # Flux controllers (auto-generated)
    gotk-sync.yaml             # Flux configuration sync
    apps-sync.yaml             # Kustomization for app reconciliation
  apps/                       # Application manifests
    kustomization.yaml          # Lists Flux-managed apps
    auth-service/              # Flux reconciliation objects
      source.yaml              # GitRepository resource
      sync.yaml                # Kustomization resource
      imagerepo.yaml           # ImageRepository for GHCR
      imagepolicy.yaml         # ImagePolicy for tag filtering
      imageupdate.yaml         # ImageUpdateAutomation for write-back
    device-service/            # Same structure as auth-service
    furchert-ch/               # Same structure as auth-service
    data-service/              # Same structure as auth-service
    mcp-hub/                   # Same structure as auth-service
    n8n/                       # Ansible-managed manifests
      deployment.yaml
      service.yaml
      pvc.yaml
      kustomization.yaml
    litellm/                   # Ansible-managed manifests
      configmap.yaml
      deployment.yaml
      service.yaml
      kustomization.yaml
    open-webui/                # Ansible-managed manifests (Club Assistant)
      pvc.yaml
      deployment.yaml
      service.yaml
      kustomization.yaml
  ci-runner/                  # CI runner namespaces and policies (56_ci_runner.yml, not Flux; ADR 0006)
  monitoring/                 # Plain monitoring manifests
    coroot-node-agent/         # Ansible-managed (41_monitoring.yml): DaemonSet, Service, ServiceMonitor
    logging/                   # Ansible-managed (42_logging.yml): StorageClass, NetworkPolicies
  platform/                   # Helm chart references (remote charts)
  values/                     # Pinned Helm values
    kube-prometheus-stack.yaml # Prometheus/Grafana/Alertmanager config
    cloudflared.yaml           # Cloudflare Tunnel Helm values
    victoria-logs-single.yaml  # Log store config
    fluent-bit.yaml            # Log collector config
    longhorn.yaml              # Longhorn storage config
    cert-manager.yaml          # cert-manager config
    postgresql.yaml            # PostgreSQL 17 config
    influxdb2.yaml              # InfluxDB 2 config

examples/                    # Reference manifests for app deployments
  simple-deployment.yml      # Basic deployment + service template
  with-postgres.yml           # App with PostgreSQL backend
  with-ingress-public.yml     # Cloudflare Tunnel exposure
  helm-values-template.yml    # Helm values starting point

docs/                        # Architecture and planning documents
  01-homelab-platform.md      # Full platform specification
  050-iot-app-rewrite.md      # IoT app migration plan
  051-architecture-current.md # Legacy monolith architecture
  052-architecture-target.md  # Target microservices architecture
  080-mcp-hub.md              # MCP hub cross-repo contract (canonical)
  100-web-analytics.md        # Web analytics cross-repo contract (canonical)
  090-disaster-recovery.md    # Rebuild order from git + backups, scenarios, RTO/RPO, gaps (draft)
  fleet-invariants.md         # Rules every service keeps across repos (INV-LOGOUT-1: ID tokens are never bearers)
  adr/                        # ADRs (0002 network telemetry ownership, 0003 MCP hub authorization, 0004 k3s datastore (accepted), 0006 self-hosted CI runner (accepted); 0001 in the parent workspace)
  plans/                      # Feature plans
  specs/                      # Architecture specifications

scripts/                     # Utility scripts
  smoke-test-litellm.sh       # LiteLLM health and endpoint verification
  check-helm-chart-versions.py # Weekly Helm chart freshness check (invoked by .github/workflows/helm-chart-freshness.yml)
  test-log-pipeline.py        # End-to-end test of the log pipeline config (CI only)
  kine-offline-compact.sh     # k3s kine/SQLite offline compaction runbook (#129) — see DEPLOYMENT.md
  kine-offline-compact.py     # Offline compaction SQL, invoked by kine-offline-compact.sh

.claude/                      # Claude agent configuration (workflow rules, agents, worklogs, memory)
.github/                      # GitHub workflows
```

---

## Related Repositories

This repository provides the **platform infrastructure**. Application services that run on this cluster live in their own repositories:

| Repository | Description | Status | Deployment |
|------------|-------------|--------|------------|
| [homelab-auth-service](https://github.com/doemefu/homelab-auth-service) | JWT authentication service — user CRUD, token issuance, JWKS endpoint | Deployed | Flux-managed |
| [homelab-device-service](https://github.com/doemefu/homelab-device-service) | Real-time IoT device management — MQTT, InfluxDB writer, WebSocket, scheduling | Deployed | Flux-managed |
| [furchert-ch](https://github.com/doemefu/furchert-ch) | Public site (Next.js, DE/EN) + OIDC-gated `/dashboard` | Deployed | Flux-managed |
| [homelab-data-service](https://github.com/doemefu/homelab-data-service) | Analytical data plane (ADR 0002): network telemetry in Postgres DB `data_service` (schema `netmon`) + historical sensor data (InfluxDB); schedules live in device-service (ADR 0001) — contract `docs/060-network-monitoring.md` | Deployed | Flux-managed |
| [homelab-mcp-hub](https://github.com/doemefu/homelab-mcp-hub) | Read-only mail and calendar MCP endpoint for Claude (`docs/080-mcp-hub.md`) | Deployed | Flux-managed |

Architecture and migration planning documents are in `docs/`.

---

## Next Steps

| Task | File |
|------|------|
| Understand how to deploy apps on this platform | **[APP-DEPLOYMENT.md](APP-DEPLOYMENT.md)** |
| View platform interfaces and contracts | **[INTERFACES.md](INTERFACES.md)** |
| Contribute to this infrastructure repo | **[CONTRIBUTING.md](CONTRIBUTING.md)** |
| Deploy or operate the cluster | **[DEPLOYMENT.md](DEPLOYMENT.md)** |
