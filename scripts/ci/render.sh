#!/bin/sh
# Renders every Helm chart of the lab with the exact values used in the cluster,
# so the next CI jobs validate the manifests Argo CD will apply.
#   rendered/workload/  our own charts (url-shortener, heimdall): must pass every check
#   rendered/platform/  upstream charts with our values
#   rendered/argocd/    the Argo CD Applications themselves
# POSIX sh: the alpine/helm image has no bash.
set -eu

OUT=rendered
rm -rf "$OUT"
mkdir -p "$OUT/workload" "$OUT/platform" "$OUT/argocd"

# shellcheck source=platform/versions.env
. platform/versions.env

# Chart version of a GitOps-managed component, read from its Application so it cannot drift.
version_of() {
  awk '/targetRevision:/ { print $2; exit }' "gitops/apps/$1.yaml"
}

helm repo add argo https://argoproj.github.io/argo-helm >/dev/null
helm repo add gitea-charts https://dl.gitea.com/charts/ >/dev/null
helm repo add prometheus-community https://prometheus-community.github.io/helm-charts >/dev/null
helm repo add grafana https://grafana.github.io/helm-charts >/dev/null
helm repo add grafana-community https://grafana-community.github.io/helm-charts >/dev/null
helm repo add metrics-server https://kubernetes-sigs.github.io/metrics-server/ >/dev/null
helm repo update >/dev/null

local_chart() { # <release> <chart dir> <namespace> <values>
  echo "== $1 (local chart)"
  helm lint --strict "$2" --values "$4"
  helm template "$1" "$2" --namespace "$3" --values "$4" >"$OUT/workload/$1.yaml"
}

local_chart url-shortener gitops/charts/url-shortener prod gitops/envs/prod/url-shortener/values.yaml
local_chart heimdall gitops/charts/heimdall heimdall gitops/platform/heimdall/values.yaml

render() { # <release> <chart> <version> <namespace> <values>
  echo "== $1: $2 $3"
  helm template "$1" "$2" --version "$3" --namespace "$4" --values "$5" >"$OUT/platform/$1.yaml"
}

render kps prometheus-community/kube-prometheus-stack "$(version_of kube-prometheus-stack)" monitoring \
  gitops/platform/kube-prometheus-stack/values.yaml
render loki grafana-community/loki "$(version_of loki)" monitoring gitops/platform/loki/values.yaml
render alloy grafana/alloy "$(version_of alloy)" monitoring gitops/platform/alloy/values.yaml
render metrics-server metrics-server/metrics-server "$(version_of metrics-server)" kube-system \
  gitops/platform/metrics-server/values.yaml
render argocd argo/argo-cd "$ARGOCD_CHART_VERSION" argocd platform/argocd/values.yaml
render gitea gitea-charts/gitea "$GITEA_CHART_VERSION" gitea platform/gitea/values.yaml

cp gitops/apps/*.yaml platform/argocd/root-app.yaml "$OUT/argocd/"

echo "Rendered:"
find "$OUT" -name '*.yaml' -exec wc -l {} +
