#!/usr/bin/env bash
# End-to-end checks of a running lab. Runs every check, then exits non-zero if any failed.
#   GitOps:      every Argo CD Application is Synced and Healthy
#   Workload:    API and Redis are ready, the smoke test passes through the NodePort
#   Metrics:     Prometheus scrapes both API replicas and has loaded the alert rules
#   Logs:        Loki has received logs from the prod namespace
#   Consoles:    Argo CD, Grafana and Gitea answer
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=scripts/lib.sh
source "$ROOT/scripts/lib.sh"

require kubectl curl python3
trap stop_port_forwards EXIT

PROM_PORT=19090
LOKI_PORT=13100
FAILURES=0

check() {
  local label=$1
  shift
  if "$@"; then
    ok "$label"
  else
    warn "FAILED: $label"
    FAILURES=$((FAILURES + 1))
  fi
}

# retry <seconds> <command...>: new targets and logs take a little while to appear.
retry() {
  local timeout=$1 waited=0
  shift
  until "$@"; do
    [ "$waited" -ge "$timeout" ] && return 1
    sleep 5
    waited=$((waited + 5))
  done
}

all_apps_healthy() {
  local states
  states="$(app_states)"
  [ -n "$states" ] && ! printf '%s\n' "$states" | grep -vq ' Synced Healthy$'
}

prom_query() {
  curl -fsS --get "http://127.0.0.1:$PROM_PORT/api/v1/query" --data-urlencode "query=$1"
}

api_targets_up() {
  prom_query 'sum(up{namespace="prod", service="url-shortener-api"})' |
    python3 -c 'import json, sys; r = json.load(sys.stdin)["data"]["result"]; sys.exit(0 if r and float(r[0]["value"][1]) >= 2 else 1)'
}

rules_loaded() {
  curl -fsS "http://127.0.0.1:$PROM_PORT/api/v1/rules" |
    python3 -c 'import json, sys; g = {x["name"] for x in json.load(sys.stdin)["data"]["groups"]}; sys.exit(0 if {"url-shortener.slo", "url-shortener.workload"} <= g else 1)'
}

loki_has_prod_logs() {
  curl -fsS --get "http://127.0.0.1:$LOKI_PORT/loki/api/v1/query" \
    --data-urlencode 'query=sum(count_over_time({namespace="prod"}[15m]))' |
    python3 -c 'import json, sys; r = json.load(sys.stdin)["data"]["result"]; sys.exit(0 if r and float(r[0]["value"][1]) > 0 else 1)'
}

loki_has_events() {
  curl -fsS --get "http://127.0.0.1:$LOKI_PORT/loki/api/v1/query" \
    --data-urlencode 'query=sum(count_over_time({job=~".*kubernetes-events.*"}[1h]))' |
    python3 -c 'import json, sys; r = json.load(sys.stdin)["data"]["result"]; sys.exit(0 if r and float(r[0]["value"][1]) > 0 else 1)'
}

step "GitOps" "Argo CD applications"
check "all applications Synced and Healthy" all_apps_healthy

step "Workload" "url-shortener in namespace prod"
check "API deployment rolled out" kubectl -n prod rollout status deployment/url-shortener-api --timeout=120s
check "Redis statefulset rolled out" kubectl -n prod rollout status statefulset/url-shortener-redis --timeout=120s
check "smoke test through http://localhost:8000" "$ROOT/demo/url-shortener/scripts/smoke_test.sh" http://localhost:8000
check "API exposes Prometheus metrics" bash -c 'curl -fsS http://localhost:8000/metrics | grep -q "http_requests_total"'

step "Metrics" "Prometheus"
port_forward monitoring kps-prometheus "$PROM_PORT" 9090
check "both API replicas scraped (up == 2)" retry 90 api_targets_up
check "url-shortener alert rules loaded" retry 60 rules_loaded

step "Logs" "Loki"
port_forward monitoring loki-gateway "$LOKI_PORT" 80
check "logs from namespace prod received" retry 120 loki_has_prod_logs
check "Kubernetes events received" retry 120 loki_has_events

step "Consoles" "web interfaces"
check "Argo CD answers on :8080" curl -fsS -o /dev/null http://localhost:8080/healthz
check "Grafana answers on :3000" curl -fsS -o /dev/null http://localhost:3000/api/health
check "GitOps repo visible in Gitea on :3300" curl -fsS -o /dev/null http://localhost:3300/api/v1/repos/heimdall/gitops

echo
if [ "$FAILURES" -gt 0 ]; then
  die "$FAILURES check(s) failed"
fi
printf '%sAll checks passed.%s\n' "$C_GREEN" "$C_RESET"
