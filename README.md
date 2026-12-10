# Heimdall – AI SRE guardian

[![pipeline](https://gitlab.com/wael_toukebri/heimdall-sre/badges/main/pipeline.svg)](https://gitlab.com/wael_toukebri/heimdall-sre/-/pipelines)

Heimdall watches a Kubernetes workload, finds the root cause of an incident from
metrics, logs and events, and proposes the fix as a **pull request** on the GitOps
repository. A human approves it, Argo CD applies it, and Heimdall checks that the
service is healthy again.

The AI never writes to the cluster. Every change goes through Git, policy checks
and a human review.

> **Status: step 1 of 6, the platform base:** a GitOps-managed cluster with monitoring,
> logs and an instrumented demo workload. The Heimdall agent comes next.

## Design principles

- **GitOps only.** Argo CD is the only component that changes the cluster. Heimdall
  has read-only access and proposes changes by pull request.
- **No evidence, no claim.** Every statement in a diagnosis cites the metric, log line
  or event it rests on.
- **Logs are data, never instructions.** Text found in logs cannot steer the agent
  (prompt-injection defence).
- **Measured, not claimed.** A chaos benchmark injects known faults and scores the
  diagnoses against them, failures included.
- **Runs on a laptop, for free.** kind, an in-cluster Gitea and a local LLM (Ollama).
  No cloud account needed.

## Architecture

```mermaid
flowchart LR
  subgraph kind["kind cluster"]
    direction LR
    gitea[("Gitea<br/>GitOps repo")] -->|watched by| argocd["Argo CD<br/>app of apps"]
    argocd -->|deploys| app["url-shortener<br/>API + Redis"]
    argocd -->|deploys| mon["Prometheus<br/>Alertmanager<br/>Grafana"]
    argocd -->|deploys| logs["Loki + Alloy"]
    app -->|/metrics| mon
    app -->|pod logs, events| logs
  end
  heimdall["Heimdall agent<br/>(step 2 to 4)"] -. reads .-> mon
  heimdall -. reads .-> logs
  heimdall -. pull request .-> gitea
  human(["SRE"]) -->|approves| gitea
```

## What step 1 delivers

| Component | Version | Role |
|---|---|---|
| kind | v0.33.0 | One-node Kubernetes cluster, ports bound to 127.0.0.1 only |
| Gitea | chart 12.7.0 | In-cluster Git server holding the desired state |
| Argo CD | chart 10.20.9 | App of apps: syncs everything in `gitops/apps` |
| kube-prometheus-stack | chart 94.6.0 | Prometheus, Alertmanager, Grafana, kube-state-metrics |
| Loki | chart 21.6.7 | Log store, monolithic mode |
| Grafana Alloy | chart 1.16.1 | Ships pod logs and Kubernetes events to Loki |
| metrics-server | chart 3.14.0 | Feeds the API's HorizontalPodAutoscaler |
| url-shortener | 0.2.0 | Demo workload: FastAPI + Redis, hardened, with metrics, SLO alerts and a dashboard |

The demo workload exposes request and latency metrics per route. Its chart ships a
ServiceMonitor, SLO alert rules (5xx ratio, p95 latency, unavailable replicas,
OOMKilled containers, Redis restarts) and a Grafana dashboard.

## Quick start

Requirements: Docker, about 8 GB of free memory, and `make`, `git`, `curl`,
`openssl`, `python3`.

```bash
make tools    # kind, kubectl and helm at pinned versions, checksums verified
make up       # about 10 minutes on the first run
make verify   # end-to-end checks
make creds    # generated passwords (stored in .secrets/, never committed)
```

| Console | URL |
|---|---|
| Argo CD | http://localhost:8080 |
| Grafana | http://localhost:3000 |
| Gitea (GitOps repo) | http://localhost:3300/heimdall/gitops |
| Demo API | http://localhost:8000 |

`make down` deletes the cluster.

`make verify` checks that every Argo CD application is synced and healthy, that the
smoke test passes through the NodePort, that Prometheus scrapes both API replicas and
has loaded the alert rules, and that Loki receives logs and Kubernetes events.

## Repository layout

```
platform/          bootstrap-time config: kind, Gitea, Argo CD, pinned versions
gitops/            desired state, pushed to the in-cluster Gitea and synced by Argo CD
  apps/            one Argo CD Application per component
  platform/        values for the monitoring stack, Grafana dashboards
  charts/          url-shortener Helm chart
  envs/prod/       production values: the file Heimdall will propose changes to
demo/              url-shortener source code and tests
scripts/           install-tools, bootstrap, verify; CI helpers
```

## CI

GitLab CI on a self-hosted runner:

- **lint**: ShellCheck, yamllint, Hadolint
- **test**: demo app tests (pytest, ruff), dashboard JSON check
- **build**: every Helm chart rendered with the lab values; demo image build
- **validate**: kubeconform on the rendered manifests, CRDs included
- **security**: Gitleaks on the full history, Trivy on the manifests, the Dockerfile and the image

## Roadmap

| Step | Scope | Status |
|---|---|---|
| 1 | Platform base: kind, Gitea, Argo CD, monitoring, logs, demo workload, CI | In progress |
| 2 | Evidence collection: Alertmanager webhook, PromQL, LogQL and events, incident store | |
| 3 | Diagnosis: rules and a local LLM with structured, evidence-cited output | |
| 4 | Remediation: policy-checked patch, pull request, post-sync verification, rollback | |
| 5 | Chaos Lab and benchmark, web console | |
| 6 | Demo video and write-up | |
