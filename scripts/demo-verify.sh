#!/usr/bin/env bash
# Second half of the demo, after you merged Heimdall's pull request in Gitea:
#   1. Wait until Argo CD has applied the change and Heimdall has seen it live.
#   2. Replay the load that killed Redis before (300 MB, at the same pace), with traffic.
#   3. Wait for Heimdall's verdict: verified (no restart), or not fixed.
#   4. Remove the demo data from Redis, and print the incident.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=scripts/lib.sh
source "$ROOT/scripts/lib.sh"

require kubectl curl python3
HEIMDALL="http://localhost:4000"
API="http://localhost:8000"
FILL_MB="${FILL_MB:-300}"
REDIS=(kubectl -n prod exec url-shortener-redis-0 -c redis -- redis-cli)
TRAFFIC_PID=""
APPENDONLY=""  # Redis persistence before the fill, restored on exit

stop_traffic() {
  if [ -n "$TRAFFIC_PID" ]; then
    kill "$TRAFFIC_PID" 2>/dev/null || true
    TRAFFIC_PID=""
  fi
}
cleanup() {
  stop_traffic
  # Also when interrupted: no demo data left behind, persistence as it was.
  if [ -n "$APPENDONLY" ]; then
    demo_redis_restore "$APPENDONLY" >/dev/null
    APPENDONLY=""
  fi
}
trap cleanup EXIT

# remediation_state: "<ref> <status> <pull request url>" of the latest incident with a remediation.
remediation_state() {
  curl -fsS "$HEIMDALL/api/v1/incidents?limit=50" | python3 -c '
import json, sys
for i in json.load(sys.stdin):
    if i["remediation_status"]:
        print(i["ref"], i["remediation_status"], i["pull_request"])
        break'
}

state="$(remediation_state)"
[ -n "$state" ] || die "no pull request from Heimdall yet: run 'make demo' first"
read -r ref status pr_url <<<"$state"
case "$status" in
  proposed) die "$ref: pull request not merged yet. Merge it as gitea_admin (make creds): $pr_url" ;;
  declined) die "$ref: the pull request was closed without merging. Run 'make demo' again." ;;
  verified | not_fixed | reverted | rollout_failed) die "$ref is already concluded ($status). Run 'make demo' again." ;;
esac

step "1/4" "$ref: waiting for the change to be live"
waited=0
while [ "$status" = merged ]; do
  [ "$waited" -ge 600 ] && die "not applied after 600s: check the url-shortener application in Argo CD"
  info "merged, waiting for Argo CD to apply it and the rollout to complete (${waited}s)"
  sleep 10
  waited=$((waited + 10))
  read -r _ status _ <<<"$(remediation_state)"
done
[ "$status" = applied ] || die "$ref: unexpected state $status"
limit="$(kubectl -n prod get statefulset url-shortener-redis \
  -o jsonpath='{.spec.template.spec.containers[?(@.name=="redis")].resources.limits.memory}')"
ok "live: Redis memory limit is now $limit"

step "2/4" "replay the load that killed Redis: $FILL_MB MB, 10 MB every 2 s, with traffic"
(
  while true; do
    curl -s -o /dev/null -X POST "$API/links" -H 'Content-Type: application/json' -d '{"url":"https://example.com"}'
    sleep 0.2
  done
) &
TRAFFIC_PID=$!
APPENDONLY="$("${REDIS[@]}" CONFIG GET appendonly | tail -n 1)"
"${REDIS[@]}" CONFIG SET appendonly no >/dev/null
for batch in $(seq 1 $((FILL_MB / 10))); do
  script="for i=1,100 do redis.call('SET','chaos:$batch:'..i,string.rep('x',100000)) end return 'ok'"
  if ! "${REDIS[@]}" EVAL "$script" 0 >/dev/null 2>&1; then
    warn "Redis stopped answering after about $((batch * 10)) MB"
    break
  fi
  sleep 2
done
used="$("${REDIS[@]}" INFO memory 2>/dev/null | awk -F: '/^used_memory_human:/ { print $2 }' | tr -d '\r' || true)"
ok "Redis holds ${used:-?} and still answers"
stop_traffic

step "3/4" "waiting for Heimdall's verdict"
waited=0
while [ "$status" = applied ]; do
  [ "$waited" -ge 600 ] && die "no verdict after 600s: 'kubectl -n heimdall logs deploy/heimdall'"
  info "watching for restarts (${waited}s)"
  sleep 15
  waited=$((waited + 15))
  read -r _ status _ <<<"$(remediation_state)"
done

step "4/4" "clean up the demo data"
restored="$APPENDONLY"
removed="$(demo_redis_restore "$APPENDONLY")"
APPENDONLY=""
ok "removed $removed demo keys, persistence back to appendonly=$restored"

print_incident "$ref"
echo
info "Heimdall's verdict is also a comment on the pull request: $pr_url"
