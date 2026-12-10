# GitOps repository

This directory is the desired state of the lab. `scripts/bootstrap.sh` pushes it to
the in-cluster Gitea as `heimdall/gitops`, and Argo CD syncs it from there.

After the first push, the Gitea copy is the source of truth: Heimdall's fixes are
pull requests on that repository, merged by a human. To start over from this
directory, run `RESEED=1 make up`.

- `apps/`: Argo CD Applications, deployed by the root app (app of apps), in sync waves:
  0 kube-prometheus-stack and metrics-server, 1 Loki, Alloy and dashboards, 2 the workload.
- `platform/`: Helm values of the platform components, Grafana dashboards.
- `charts/url-shortener/`: chart of the demo workload.
- `envs/prod/url-shortener/values.yaml`: production values.
