# GitOps repository

This directory is the desired state of the lab. `scripts/bootstrap.sh` pushes it to
the in-cluster Gitea as `heimdall/gitops`, and Argo CD syncs it from there.

Ownership after the first push:

- `envs/` belongs to Gitea. Heimdall's fixes are pull requests on it, merged by a
  human. `make up` never overwrites it (`RESEED=1 make up` starts over from here).
- Everything else (the platform) comes from this repository: `make up` pushes the
  changes to Gitea as a new commit.

Contents:

- `apps/`: Argo CD Applications, deployed by the root app (app of apps), in sync waves:
  0 kube-prometheus-stack and metrics-server, 1 Loki, Alloy and dashboards,
  2 the workload, 3 Heimdall.
- `platform/`: Helm values of the platform components and of Heimdall, Grafana dashboards.
- `charts/`: Helm charts of the demo workload and of Heimdall.
- `envs/prod/url-shortener/values.yaml`: production values of the workload.
