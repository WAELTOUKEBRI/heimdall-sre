#!/usr/bin/env bash
# Builds the Heimdall lab on a local kind cluster, in seven steps:
#   kind cluster -> demo image -> admin secrets -> Gitea -> GitOps repo -> Argo CD -> root app
# This is the only imperative part of the lab: once the root app exists, Argo CD
# deploys everything else from the GitOps repository in Gitea.
# Safe to run again: each step checks what already exists.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=scripts/lib.sh
source "$ROOT/scripts/lib.sh"
# shellcheck source=platform/versions.env
source "$ROOT/platform/versions.env"

CLUSTER="heimdall"
DEMO_IMAGE="url-shortener:0.2.0"
GITEA_URL="http://localhost:3300"
GITEA_USER="gitea_admin"
GITOPS_ORG="heimdall"
GITOPS_REPO="gitops"
SECRETS_DIR="$ROOT/.secrets"
SYNC_TIMEOUT="${SYNC_TIMEOUT:-900}"

require docker kind kubectl helm git curl openssl python3
docker info >/dev/null 2>&1 || die "Docker is not running"

# gitea_api <method> <path> [json]: calls the Gitea API as the admin user and
# prints the HTTP status. Credentials go through curl's stdin config, not argv.
gitea_api() {
  local method=$1 path=$2 data=${3:-}
  local args=(-sS -o /dev/null -w '%{http_code}' -X "$method" -H 'Content-Type: application/json' -K -)
  [ -n "$data" ] && args+=(--data "$data")
  printf 'user = "%s:%s"\n' "$GITEA_USER" "$GITEA_PASSWORD" | curl "${args[@]}" "$GITEA_URL/api/v1$path"
}

repo_is_empty() {
  curl -fsS "$GITEA_URL/api/v1/repos/$GITOPS_ORG/$GITOPS_REPO" |
    python3 -c 'import json, sys; print(str(json.load(sys.stdin)["empty"]).lower())'
}

push_gitops_content() {
  local tmp auth
  tmp="$(mktemp -d)"
  cp -R "$ROOT/gitops/." "$tmp/"
  git -C "$tmp" init -q -b main
  git -C "$tmp" add -A
  git -C "$tmp" -c user.name="Heimdall bootstrap" -c user.email="bootstrap@heimdall.local" \
    commit -q -m "Initial GitOps state"
  auth="$(printf '%s:%s' "$GITEA_USER" "$GITEA_PASSWORD" | base64 | tr -d '\n')"
  # The auth header is passed through the environment, so it never shows in ps.
  GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=http.extraHeader GIT_CONFIG_VALUE_0="Authorization: Basic $auth" \
    git -C "$tmp" push -q --force "$GITEA_URL/$GITOPS_ORG/$GITOPS_REPO.git" main
  rm -rf "$tmp"
}

wait_for_apps() {
  local expected waited=0 states total healthy
  expected=$(($(find "$ROOT/gitops/apps" -name '*.yaml' | wc -l) + 1)) # + the root app
  while true; do
    states="$(app_states)"
    total="$(printf '%s\n' "$states" | grep -c . || true)"
    healthy="$(printf '%s\n' "$states" | grep -c ' Synced Healthy$' || true)"
    info "$healthy/$expected applications synced and healthy (${waited}s)"
    [ "$total" -ge "$expected" ] && [ "$healthy" -eq "$total" ] && return 0
    if [ "$waited" -ge "$SYNC_TIMEOUT" ]; then
      printf '%s\n' "$states" | grep -v ' Synced Healthy$' >&2 || true
      die "applications not healthy after ${SYNC_TIMEOUT}s (see 'make status')"
    fi
    sleep 15
    waited=$((waited + 15))
  done
}

step "1/7" "kind cluster '$CLUSTER'"
if kind get clusters 2>/dev/null | grep -qx "$CLUSTER"; then
  ok "already exists"
else
  kind create cluster --config "$ROOT/platform/kind/cluster.yaml" --wait 180s
fi
kubectl config use-context "kind-$CLUSTER" >/dev/null

step "2/7" "demo image $DEMO_IMAGE"
docker build --quiet -t "$DEMO_IMAGE" "$ROOT/demo/url-shortener" >/dev/null
kind load docker-image "$DEMO_IMAGE" --name "$CLUSTER" >/dev/null
ok "built and loaded into the cluster"

step "3/7" "admin credentials"
ensure_namespace gitea
ensure_namespace monitoring
GITEA_PASSWORD="$(ensure_secret gitea gitea-admin username "$GITEA_USER" password)"
GRAFANA_PASSWORD="$(ensure_secret monitoring grafana-admin admin-user admin admin-password)"
ok "secrets gitea/gitea-admin and monitoring/grafana-admin"

step "4/7" "Gitea $GITEA_CHART_VERSION"
helm repo add gitea-charts https://dl.gitea.com/charts/ --force-update >/dev/null
helm upgrade --install gitea gitea-charts/gitea --version "$GITEA_CHART_VERSION" \
  --namespace gitea --values "$ROOT/platform/gitea/values.yaml" --wait --timeout 6m >/dev/null
wait_http "$GITEA_URL/api/healthz" 120
ok "$GITEA_URL"

step "5/7" "GitOps repository $GITOPS_ORG/$GITOPS_REPO"
status="$(gitea_api POST /orgs "{\"username\":\"$GITOPS_ORG\",\"visibility\":\"public\"}")"
case "$status" in 201 | 422) ;; *) die "could not create the Gitea organization (HTTP $status)" ;; esac
status="$(gitea_api POST "/orgs/$GITOPS_ORG/repos" \
  "{\"name\":\"$GITOPS_REPO\",\"private\":false,\"default_branch\":\"main\",\"description\":\"Desired state of the lab, applied by Argo CD\"}")"
case "$status" in 201 | 409) ;; *) die "could not create the Gitea repository (HTTP $status)" ;; esac
if [ "$(repo_is_empty)" = "true" ] || [ "${RESEED:-0}" = 1 ]; then
  push_gitops_content
  ok "seeded from gitops/"
else
  ok "already has history, left as is (RESEED=1 overwrites it)"
fi

step "6/7" "Argo CD $ARGOCD_CHART_VERSION"
helm repo add argo https://argoproj.github.io/argo-helm --force-update >/dev/null
helm upgrade --install argocd argo/argo-cd --version "$ARGOCD_CHART_VERSION" \
  --namespace argocd --create-namespace --values "$ROOT/platform/argocd/values.yaml" \
  --wait --timeout 10m >/dev/null
ok "http://localhost:8080"

step "7/7" "root application"
kubectl apply -f "$ROOT/platform/argocd/root-app.yaml" >/dev/null
wait_for_apps

ARGOCD_PASSWORD="$(kubectl -n argocd get secret argocd-initial-admin-secret \
  -o jsonpath='{.data.password}' | base64 -d)"
mkdir -p "$SECRETS_DIR"
chmod 700 "$SECRETS_DIR"
umask 077
cat >"$SECRETS_DIR/credentials.env" <<EOF
# Lab credentials, generated by scripts/bootstrap.sh. Not committed (.gitignore).
ARGOCD_URL=http://localhost:8080
ARGOCD_USER=admin
ARGOCD_PASSWORD=$ARGOCD_PASSWORD
GRAFANA_URL=http://localhost:3000
GRAFANA_USER=admin
GRAFANA_PASSWORD=$GRAFANA_PASSWORD
GITEA_URL=$GITEA_URL
GITEA_USER=$GITEA_USER
GITEA_PASSWORD=$GITEA_PASSWORD
EOF

printf '\n%sHeimdall lab is up.%s\n' "$C_BOLD" "$C_RESET"
cat <<EOF
  Argo CD    http://localhost:8080
  Grafana    http://localhost:3000   (dashboard "Heimdall · url-shortener (prod)")
  Gitea      $GITEA_URL/$GITOPS_ORG/$GITOPS_REPO
  Demo API   http://localhost:8000

  Passwords: make creds   (saved in .secrets/credentials.env, never committed)
  Checks:    make verify
EOF
