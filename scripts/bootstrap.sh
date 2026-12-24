#!/usr/bin/env bash
# Builds the Heimdall lab on a local kind cluster, in seven steps:
#   kind cluster -> images -> secrets -> Gitea -> GitOps repo (+ Heimdall's bot) -> Argo CD -> root app
# This is the only imperative part of the lab: once the root app exists, Argo CD
# deploys everything else from the GitOps repository in Gitea.
# Safe to run again, and the way to update a running lab: each step checks what
# already exists, and step 5 pushes platform changes to Gitea as a new commit.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=scripts/lib.sh
source "$ROOT/scripts/lib.sh"
# shellcheck source=platform/versions.env
source "$ROOT/platform/versions.env"

CLUSTER="heimdall"
# image tag -> build context
IMAGES=(
  "url-shortener:0.2.1 demo/url-shortener"
  "heimdall:0.4.3 services/heimdall"
)
GITEA_URL="http://localhost:3300"
GITEA_USER="gitea_admin"
GITOPS_ORG="heimdall"
GITOPS_REPO="gitops"
# Heimdall's Gitea user: pushes branches and opens pull requests, cannot touch main.
GITEA_BOT="heimdall-bot"
SECRETS_DIR="$ROOT/.secrets"
SYNC_TIMEOUT="${SYNC_TIMEOUT:-900}"

require docker kind kubectl helm git curl openssl python3
docker info >/dev/null 2>&1 || die "Docker is not running"

# kind shares the host's inotify limits. With the defaults (128 instances), the
# kubelet cannot follow every log file and log shipping silently loses streams.
if [ "$(cat /proc/sys/fs/inotify/max_user_instances 2>/dev/null || echo 0)" -lt 512 ]; then
  warn "fs.inotify.max_user_instances is below 512: some pod logs will not reach Loki."
  warn "Fix: sudo sysctl -w fs.inotify.max_user_instances=512 fs.inotify.max_user_watches=524288"
fi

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

# gitea_push <dir> [git push options]: pushes main to the GitOps repository.
# The auth header goes through the environment, so it never shows in ps.
gitea_push() {
  local dir=$1 auth
  shift
  auth="$(printf '%s:%s' "$GITEA_USER" "$GITEA_PASSWORD" | base64 | tr -d '\n')"
  GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=http.extraHeader GIT_CONFIG_VALUE_0="Authorization: Basic $auth" \
    git -C "$dir" push -q "$@" "$GITEA_URL/$GITOPS_ORG/$GITOPS_REPO.git" main
}

commit_all() { # <dir> <message>
  git -C "$1" add -A
  git -C "$1" -c user.name="Heimdall bootstrap" -c user.email="bootstrap@heimdall.local" commit -q -m "$2"
}

seed_gitops_repo() {
  local tmp
  tmp="$(mktemp -d)"
  cp -R "$ROOT/gitops/." "$tmp/"
  git -C "$tmp" init -q -b main
  commit_all "$tmp" "Initial GitOps state"
  gitea_push "$tmp" --force
  rm -rf "$tmp"
}

# Platform files come from this repository. envs/ is left alone: after the first
# push it belongs to Gitea, where Heimdall's pull requests are merged.
sync_gitops_platform() {
  local tmp version
  tmp="$(mktemp -d)"
  git clone -q "$GITEA_URL/$GITOPS_ORG/$GITOPS_REPO.git" "$tmp"
  find "$tmp" -mindepth 1 -maxdepth 1 ! -name .git ! -name envs -exec rm -rf {} +
  find "$ROOT/gitops" -mindepth 1 -maxdepth 1 ! -name envs -exec cp -R {} "$tmp/" \;
  git -C "$tmp" add -A
  if git -C "$tmp" diff --cached --quiet; then
    ok "platform files already up to date"
  else
    version="$(git -C "$ROOT" rev-parse --short HEAD 2>/dev/null || echo local)"
    git -C "$tmp" diff --cached --stat | tail -1 | sed 's/^ */  /'
    commit_all "$tmp" "Sync platform from heimdall-sre $version"
    gitea_push "$tmp"
    ok "platform files pushed as a new commit (envs/ untouched)"
  fi
  rm -rf "$tmp"
}

# bot_token_works <token>: the token in the cluster still opens Gitea's API.
bot_token_works() {
  [ -n "$1" ] && [ "$(printf 'header = "Authorization: token %s"\n' "$1" |
    curl -sS -o /dev/null -w '%{http_code}' -K - "$GITEA_URL/api/v1/user")" = 200 ]
}

# ensure_gitea_bot: the heimdall-bot user, write access to the GitOps repository, and
# an API token in the secret heimdall/heimdall-gitea. The bot's password is random,
# used once to create the token, and never stored.
ensure_gitea_bot() {
  local token password status response
  token="$(kubectl -n heimdall get secret heimdall-gitea -o jsonpath='{.data.token}' 2>/dev/null | base64 -d || true)"
  password="$(random_password)"
  status="$(gitea_api POST /admin/users "{\"username\":\"$GITEA_BOT\",\"email\":\"$GITEA_BOT@heimdall.local\",\"password\":\"$password\",\"must_change_password\":false,\"login_name\":\"$GITEA_BOT\",\"source_id\":0}")"
  case "$status" in 201 | 422) ;; *) die "could not create the Gitea user $GITEA_BOT (HTTP $status)" ;; esac
  status="$(gitea_api PUT "/repos/$GITOPS_ORG/$GITOPS_REPO/collaborators/$GITEA_BOT" '{"permission":"write"}')"
  [ "$status" = 204 ] || die "could not give $GITEA_BOT write access to $GITOPS_ORG/$GITOPS_REPO (HTTP $status)"
  if bot_token_works "$token"; then
    ok "$GITEA_BOT: write access to $GITOPS_ORG/$GITOPS_REPO, token in heimdall/heimdall-gitea"
    return
  fi
  # New token: reset the password (the user may predate this run), replace the old token.
  status="$(gitea_api PATCH "/admin/users/$GITEA_BOT" "{\"password\":\"$password\",\"must_change_password\":false,\"login_name\":\"$GITEA_BOT\",\"source_id\":0}")"
  [ "$status" = 200 ] || die "could not reset the password of $GITEA_BOT (HTTP $status)"
  printf 'user = "%s:%s"\n' "$GITEA_BOT" "$password" |
    curl -sS -o /dev/null -K - -X DELETE "$GITEA_URL/api/v1/users/$GITEA_BOT/tokens/heimdall" || true
  response="$(printf 'user = "%s:%s"\n' "$GITEA_BOT" "$password" |
    curl -sS -K - -X POST -H 'Content-Type: application/json' \
      -d '{"name":"heimdall","scopes":["write:repository","write:issue","read:user"]}' \
      "$GITEA_URL/api/v1/users/$GITEA_BOT/tokens")"
  token="$(printf '%s' "$response" | python3 -c 'import json, sys; print(json.load(sys.stdin).get("sha1", ""))' 2>/dev/null || true)"
  [ -n "$token" ] || die "could not create an API token for $GITEA_BOT"
  kubectl apply -f - >/dev/null <<YAML
apiVersion: v1
kind: Secret
metadata:
  name: heimdall-gitea
  namespace: heimdall
type: Opaque
stringData:
  token: "$token"
YAML
  # A running Heimdall reads the token at start: restart it if it exists already.
  kubectl -n heimdall rollout restart deployment/heimdall >/dev/null 2>&1 || true
  ok "$GITEA_BOT: write access to $GITOPS_ORG/$GITOPS_REPO, new token in heimdall/heimdall-gitea"
}

# protect_main: only the admin (a human) pushes to main and merges pull requests.
protect_main() {
  local body status
  body="{\"rule_name\":\"main\",\"branch_name\":\"main\",\"enable_push\":true,\"enable_push_whitelist\":true,\"push_whitelist_usernames\":[\"$GITEA_USER\"],\"enable_force_push\":true,\"enable_force_push_allowlist\":true,\"force_push_allowlist_usernames\":[\"$GITEA_USER\"],\"enable_merge_whitelist\":true,\"merge_whitelist_usernames\":[\"$GITEA_USER\"]}"
  status="$(gitea_api POST "/repos/$GITOPS_ORG/$GITOPS_REPO/branch_protections" "$body")"
  if [ "$status" != 201 ]; then
    status="$(gitea_api PATCH "/repos/$GITOPS_ORG/$GITOPS_REPO/branch_protections/main" "$body")"
    [ "$status" = 200 ] || die "could not protect main (HTTP $status)"
  fi
  ok "main protected: only $GITEA_USER pushes and merges"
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
if grep -qx "$CLUSTER" <<<"$(kind get clusters 2>/dev/null)"; then
  ok "already exists"
else
  kind create cluster --config "$ROOT/platform/kind/cluster.yaml" --wait 180s
fi
kubectl config use-context "kind-$CLUSTER" >/dev/null

step "2/7" "images"
for entry in "${IMAGES[@]}"; do
  read -r image context <<<"$entry"
  docker build --quiet -t "$image" "$ROOT/$context" >/dev/null
  kind load docker-image "$image" --name "$CLUSTER" >/dev/null
  ok "$image built and loaded into the cluster"
done

step "3/7" "secrets"
for ns in gitea monitoring heimdall; do ensure_namespace "$ns"; done
GITEA_PASSWORD="$(ensure_secret gitea gitea-admin username "$GITEA_USER" password)"
GRAFANA_PASSWORD="$(ensure_secret monitoring grafana-admin admin-user admin admin-password)"
ok "admin passwords: gitea/gitea-admin, monitoring/grafana-admin"
# Alertmanager authenticates to Heimdall's webhook with this token.
ensure_token heimdall-webhook token monitoring heimdall
ok "webhook token: heimdall-webhook in monitoring and heimdall"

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
  seed_gitops_repo
  ok "seeded from gitops/"
else
  sync_gitops_platform
fi
ensure_gitea_bot
protect_main

step "6/7" "Argo CD $ARGOCD_CHART_VERSION"
helm repo add argo https://argoproj.github.io/argo-helm --force-update >/dev/null
helm upgrade --install argocd argo/argo-cd --version "$ARGOCD_CHART_VERSION" \
  --namespace argocd --create-namespace --values "$ROOT/platform/argocd/values.yaml" \
  --wait --timeout 10m >/dev/null
ok "http://localhost:8080"

step "7/7" "root application"
kubectl apply -f "$ROOT/platform/argocd/root-app.yaml" >/dev/null
# On a running lab, have Argo CD read the commit pushed in step 5 now, rather than at
# its next poll (up to 3 minutes): otherwise the wait below could pass on the old state.
if kubectl -n argocd annotate applications.argoproj.io --all argocd.argoproj.io/refresh=normal \
  --overwrite >/dev/null 2>&1; then
  sleep 10
fi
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

# The console's Chaos Lab page reads the results recorded in chaos/results.jsonl.
if [[ -f "$ROOT/chaos/results.jsonl" ]]; then
  python3 "$ROOT/chaos/lab.py" publish >/dev/null || warn "Chaos Lab results not published to the console: make benchmark-publish"
fi

printf '\n%sHeimdall lab is up.%s\n' "$C_BOLD" "$C_RESET"
cat <<EOF
  Argo CD    http://localhost:8080
  Grafana    http://localhost:3000   (dashboard "Heimdall · url-shortener (prod)")
  Gitea      $GITEA_URL/$GITOPS_ORG/$GITOPS_REPO
  Demo API   http://localhost:8000
  Heimdall   http://localhost:4000           (console; API under /api/v1)

  Passwords: make creds   (saved in .secrets/credentials.env, never committed)
  Checks:    make verify
EOF

# Diagnosis by the local LLM needs Ollama on the host and the relay (make llm-relay).
# Without them Heimdall still works: it diagnoses with its rules engine only.
llm_status="$(curl -fsS --max-time 5 http://localhost:4000/api/v1/llm 2>/dev/null || true)"
if ! printf '%s' "$llm_status" | python3 -c 'import json, sys; s = json.load(sys.stdin); sys.exit(0 if s["reachable"] and s["model_present"] else 1)' 2>/dev/null; then
  echo
  warn "Heimdall cannot reach its LLM yet: it diagnoses with its rules engine only."
  warn "Start Ollama on the host, then run: make llm-relay"
fi
