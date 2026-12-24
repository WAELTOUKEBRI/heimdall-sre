#!/usr/bin/env bash
# End-to-end checks of a running lab. Runs every check, then exits non-zero if any failed.
#   GitOps:      every Argo CD Application is Synced and Healthy
#   Workload:    API and Redis are ready, the smoke test passes through the NodePort
#   Metrics:     Prometheus scrapes both API replicas and has loaded the alert rules
#   Logs:        Loki has received logs from the prod namespace
#   Heimdall:    ready, webhook protected, alerts routed to it, read-only access, LLM reachable
#   GitOps PRs:  Heimdall's bot can open pull requests, main only accepts a human's merge
#   Consoles:    Argo CD, Grafana and Gitea answer
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=scripts/lib.sh
source "$ROOT/scripts/lib.sh"

require kubectl curl python3
trap stop_port_forwards EXIT

PROM_PORT=19090
LOKI_PORT=13100
AM_PORT=19093
HEIMDALL_SA="system:serviceaccount:heimdall:heimdall"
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
  [ -n "$states" ] && ! grep -vq ' Synced Healthy$' <<<"$states"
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

webhook_requires_token() {
  [ "$(curl -s -o /dev/null -w '%{http_code}' -X POST http://localhost:4000/api/v1/alerts \
    -H 'Content-Type: application/json' -d '{}')" = 401 ]
}

# End-to-end route check: a probe alert for a namespace Heimdall does not watch is
# posted to Alertmanager. Heimdall receives it and counts it as ignored, so the
# route is proven without opening an incident.
ignored_count() {
  curl -fsS http://localhost:4000/metrics |
    awk '/^heimdall_alerts_received_total\{outcome="ignored_namespace"\}/ { v = $2 } END { print v + 0 }'
}

send_probe_alert() {
  local ends
  ends="$(date -u -d '+2 min' +%Y-%m-%dT%H:%M:%SZ)"
  curl -fsS -o /dev/null -X POST "http://127.0.0.1:$AM_PORT/api/v2/alerts" -H 'Content-Type: application/json' \
    -d "[{\"labels\":{\"alertname\":\"HeimdallRouteProbe\",\"severity\":\"warning\",\"namespace\":\"verify-probe\"},\"annotations\":{\"summary\":\"make verify probe\"},\"endsAt\":\"$ends\"}]"
}

probe_reached_heimdall() {
  [ "$(ignored_count)" -gt "$PROBE_BASELINE" ]
}

alerts_reach_heimdall() {
  PROBE_BASELINE="$(ignored_count)"
  retry 30 send_probe_alert || return 1
  retry 90 probe_reached_heimdall
}

heimdall_scraped() {
  prom_query 'sum(up{namespace="heimdall"})' |
    python3 -c 'import json, sys; r = json.load(sys.stdin)["data"]["result"]; sys.exit(0 if r and float(r[0]["value"][1]) >= 1 else 1)'
}

# The model runs on the host (Ollama) and is reached through scripts/llm-relay.sh.
llm_ready() {
  local status
  status="$(curl -fsS --max-time 10 http://localhost:4000/api/v1/llm)" || return 1
  if printf '%s' "$status" | python3 -c 'import json, sys; s = json.load(sys.stdin); sys.exit(0 if s["enabled"] and s["reachable"] and s["model_present"] else 1)'; then
    return 0
  fi
  warn "$(printf '%s' "$status" | python3 -c 'import json, sys; s = json.load(sys.stdin); print(s.get("error") or "no LLM configured (llm.url is empty)")')"
  warn "start Ollama on the host, then run 'make llm-relay' (Heimdall uses its rules engine meanwhile)"
  return 1
}

# Heimdall writes to Gitea as heimdall-bot: push branches and open pull requests only.
bot_ready() {
  curl -fsS --max-time 15 http://localhost:4000/api/v1/remediation | python3 -c '
import json, sys
s = json.load(sys.stdin)
ok = s.get("reachable") and s.get("bot") == "heimdall-bot" and s.get("can_push") and not s.get("is_admin")
if not ok:
    print(f"  remediation status: {s}", file=sys.stderr)
sys.exit(0 if ok else 1)'
}

main_protected() {
  local password
  password="$(kubectl -n gitea get secret gitea-admin -o jsonpath='{.data.password}' | base64 -d)"
  printf 'user = "gitea_admin:%s"\n' "$password" |
    curl -fsS -K - http://localhost:3300/api/v1/repos/heimdall/gitops/branch_protections/main |
    python3 -c '
import json, sys
p = json.load(sys.stdin)
admin = ["gitea_admin"]
ok = (p.get("enable_push_whitelist") and p.get("push_whitelist_usernames") == admin
      and p.get("enable_merge_whitelist") and p.get("merge_whitelist_usernames") == admin)
sys.exit(0 if ok else 1)'
}

can() { kubectl auth can-i "$@" --as="$HEIMDALL_SA" >/dev/null 2>&1; }
cannot() { ! can "$@"; }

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

step "Heimdall" "the agent"
check "Heimdall ready on :4000" curl -fsS -o /dev/null http://localhost:4000/readyz
check "webhook refuses calls without the token (401)" webhook_requires_token
check "Heimdall metrics scraped by Prometheus" retry 90 heimdall_scraped
port_forward monitoring kps-alertmanager "$AM_PORT" 9093
check "a probe alert travels Alertmanager -> Heimdall" alerts_reach_heimdall
check "Heimdall reaches its LLM through the relay, model pulled" llm_ready
check "Heimdall can read pods and events in prod" can list pods -n prod
check "Heimdall cannot read Secrets" cannot get secrets -n prod
check "Heimdall cannot change workloads" cannot patch deployments -n prod
check "Heimdall cannot delete pods" cannot delete pods -n prod
check "Heimdall cannot read other namespaces" cannot list pods -n monitoring
# The console: served by Heimdall, with a Content-Security-Policy that allows this origin only.
console_served() {
  local headers
  headers="$(curl -fsS -D - -o /dev/null http://localhost:4000/)" || return 1
  grep -qi "^content-security-policy: default-src 'none'; script-src 'self'" <<<"$headers"
}


step "GitOps PRs" "remediation by pull request"
check "Heimdall opens pull requests as heimdall-bot (write, not admin)" bot_ready
check "main is protected: only gitea_admin pushes and merges" main_protected

step "Consoles" "web interfaces"
check "Argo CD answers on :8080" curl -fsS -o /dev/null http://localhost:8080/healthz
check "Grafana answers on :3000" curl -fsS -o /dev/null http://localhost:3000/api/health
check "GitOps repo visible in Gitea on :3300" curl -fsS -o /dev/null http://localhost:3300/api/v1/repos/heimdall/gitops
check "Heimdall console on :4000, strict CSP" console_served

echo
if [ "$FAILURES" -gt 0 ]; then
  die "$FAILURES check(s) failed"
fi
printf '%sAll checks passed.%s\n' "$C_GREEN" "$C_RESET"
