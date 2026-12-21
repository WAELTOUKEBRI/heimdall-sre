#!/usr/bin/env bash
# Shared helpers for the lab scripts. Sourced, not executed.

if [ -t 1 ]; then
  C_BOLD=$'\e[1m' C_DIM=$'\e[2m' C_GREEN=$'\e[32m' C_YELLOW=$'\e[33m' C_RED=$'\e[31m' C_RESET=$'\e[0m'
else
  C_BOLD="" C_DIM="" C_GREEN="" C_YELLOW="" C_RED="" C_RESET=""
fi

step() { printf '\n%s[%s] %s%s\n' "$C_BOLD" "$1" "$2" "$C_RESET"; }
info() { printf '  %s%s%s\n' "$C_DIM" "$*" "$C_RESET"; }
ok() { printf '  %s✓%s %s\n' "$C_GREEN" "$C_RESET" "$*"; }
warn() { printf '  %s!%s %s\n' "$C_YELLOW" "$C_RESET" "$*" >&2; }
die() {
  printf '%sError:%s %s\n' "$C_RED" "$C_RESET" "$*" >&2
  exit 1
}

# require <command>...: stop early with a clear message if a tool is missing.
require() {
  local missing=()
  for cmd in "$@"; do
    command -v "$cmd" >/dev/null 2>&1 || missing+=("$cmd")
  done
  if [ "${#missing[@]}" -gt 0 ]; then
    die "missing tools: ${missing[*]} (run 'make tools' for kind, kubectl and helm)"
  fi
}

# wait_http <url> <timeout_seconds>: wait until the URL answers with a 2xx.
wait_http() {
  local url=$1 timeout=$2 waited=0
  until curl -fsS -o /dev/null "$url" 2>/dev/null; do
    [ "$waited" -ge "$timeout" ] && die "no answer from $url after ${timeout}s"
    sleep 3
    waited=$((waited + 3))
  done
}

ensure_namespace() {
  kubectl create namespace "$1" --dry-run=client -o yaml | kubectl apply -f - >/dev/null
}

# random_password: 24 alphanumeric characters.
random_password() {
  openssl rand -base64 48 | tr -dc 'A-Za-z0-9' | cut -c1-24
}

# ensure_secret <namespace> <name> <user_key> <user> <password_key>
# Creates the secret once with a random password, then prints the password.
# The password goes through stdin, never through command-line arguments.
ensure_secret() {
  local ns=$1 name=$2 user_key=$3 user=$4 password_key=$5 password
  if kubectl -n "$ns" get secret "$name" >/dev/null 2>&1; then
    kubectl -n "$ns" get secret "$name" -o "jsonpath={.data.$password_key}" | base64 -d
    return
  fi
  password="$(random_password)"
  kubectl apply -f - >/dev/null <<YAML
apiVersion: v1
kind: Secret
metadata:
  name: $name
  namespace: $ns
type: Opaque
stringData:
  $user_key: "$user"
  $password_key: "$password"
YAML
  printf '%s' "$password"
}

# PIDs of the port-forwards started by port_forward, stopped by stop_port_forwards.
PORT_FORWARD_PIDS=()

# port_forward <namespace> <service> <local_port> <remote_port>
port_forward() {
  local ns=$1 svc=$2 local_port=$3 remote_port=$4 waited=0
  kubectl -n "$ns" port-forward "svc/$svc" "$local_port:$remote_port" >/dev/null 2>&1 &
  PORT_FORWARD_PIDS+=("$!")
  until (exec 3<>"/dev/tcp/127.0.0.1/$local_port") 2>/dev/null; do
    [ "$waited" -ge 30 ] && die "port-forward to $ns/$svc did not start"
    sleep 1
    waited=$((waited + 1))
  done
}

stop_port_forwards() {
  local pid
  for pid in "${PORT_FORWARD_PIDS[@]}"; do
    kill "$pid" 2>/dev/null || true
  done
}

# app_states: one line per Argo CD Application: "<name> <sync> <health>".
app_states() {
  kubectl -n argocd get applications.argoproj.io \
    -o jsonpath='{range .items[*]}{.metadata.name}{" "}{.status.sync.status}{" "}{.status.health.status}{"\n"}{end}' \
    2>/dev/null
}

# ensure_token <secret> <key> <namespace>...: one random token, stored in a Secret
# of the same name in every namespace given. An existing token is kept, so
# running the bootstrap again never breaks a running pair of services.
ensure_token() {
  local name=$1 key=$2 token="" ns
  shift 2
  for ns in "$@"; do
    if kubectl -n "$ns" get secret "$name" >/dev/null 2>&1; then
      token="$(kubectl -n "$ns" get secret "$name" -o "jsonpath={.data.$key}" | base64 -d)"
      break
    fi
  done
  [ -n "$token" ] || token="$(openssl rand -hex 32)"
  for ns in "$@"; do
    kubectl apply -f - >/dev/null <<YAML
apiVersion: v1
kind: Secret
metadata:
  name: $name
  namespace: $ns
type: Opaque
stringData:
  $key: "$token"
YAML
  done
}

# demo_redis <args>: redis-cli in the demo's Redis pod.
demo_redis() { kubectl -n prod exec url-shortener-redis-0 -c redis -- redis-cli "$@"; }

# demo_redis_restore <appendonly>: removes the demo's chaos:* keys, then puts persistence
# back as it was. Safe to call twice, and on a Redis that just restarted. Prints the
# number of keys removed. KEYS is fine on this small demo database, not on a real one.
demo_redis_restore() {
  local removed
  removed="$(demo_redis EVAL "local n = 0 for _, k in ipairs(redis.call('KEYS', 'chaos:*')) do redis.call('DEL', k) n = n + 1 end return n" 0 2>/dev/null || echo 0)"
  demo_redis CONFIG SET appendonly "${1:-yes}" >/dev/null 2>&1 || true
  printf '%s' "${removed:-0}"
}

# print_incident <ref>: an incident as a human reads it: alerts, evidence, diagnosis, timeline.
print_incident() {
  INCIDENT_JSON="$(curl -fsS "${HEIMDALL:-http://localhost:4000}/api/v1/incidents/$1")" python3 - <<'PY'
import json, os, textwrap

i = json.loads(os.environ["INCIDENT_JSON"])


def wrap(text, indent="       "):
    return textwrap.fill(text, width=100, initial_indent=indent, subsequent_indent=indent, break_on_hyphens=False)

print(f"\n{i['ref']}  [{i['severity'].upper()}]  {i['title']}")
print("Alerts:")
for a in i["alerts"]:
    print(f"  - {a['alertname']} ({a['severity']}, {a['status']})")
print(f"Evidence ({i['evidence_status']}):")
for e in i["evidence"]:
    flag = "   << QUARANTINED" if e["suspicious"] else ""
    print(f"  {e['id']:>3}  [{e['kind']}] {e['title']}{flag}")
    print(wrap(e["summary"]))
for err in i["evidence_errors"]:
    print(f"    ! {err}")


def cites(ids):
    return f" [{', '.join(ids)}]" if ids else ""

d = i.get("diagnosis")
if d:
    if d["source"] == "llm":
        check = {True: "rules engine agrees", False: "rules engine DISAGREES", None: "no rule to compare"}
        who = f"{d['model']} in {d['duration_seconds']:.1f}s, {check[d['rules_agree']]}"
    else:
        who = f"rules engine, {d['rule']} rule"
    print(f"Diagnosis ({who}):")
    print(wrap(d["summary"], "  "))
    print("  Root cause:" + cites(d["root_cause"]["evidence"]))
    print(wrap(d["root_cause"]["statement"]))
    print("  Hypotheses:")
    for h in d["hypotheses"]:
        print(wrap(f"{h['verdict'].upper()}: {h['statement']} {h['reason']}{cites(h['evidence'])}"))
    a = d["action"]
    print(f"  Proposed action: {a['kind']} {a['target']}  (confidence {d['confidence']:.2f}){cites(a['evidence'])}")
    print(wrap(a["rationale"]))
    if d.get("second_opinion"):
        print(wrap("Second opinion: " + d["second_opinion"], "  "))
    for reason in d.get("llm_rejections", []):
        print(f"    ! LLM answer not used: {reason}")
    r = d.get("rejected_answer")
    if r:
        print(f"      (the model proposed {r['action']['kind']} {r['action']['target'] or '-'}, "
              f"confidence {r['confidence']})")
else:
    print(f"Diagnosis: {i.get('diagnosis_status', 'pending')}")

r = i.get("remediation")
if r:
    c = r["change"]
    print(f"Remediation ({r['status']}): {c['key']} {c['old']} -> {c['new']} in {c['file']}")
    print(f"  Pull request #{r['pull_request']['number']}: {r['pull_request']['url']}")
    print(f"  Rule: {r['rationale']}")
    if r.get("revert"):
        print(f"  Revert #{r['revert']['number']}: {r['revert']['url']}")
    if r.get("verdict"):
        print(wrap(r["verdict"], "  "))
elif i.get("remediation_note"):
    print(f"Remediation: {i['remediation_note']}")
print("Timeline:")
for t in i["timeline"]:
    print(f"  {t['at'][11:19]}  {t['message']}")
PY
}
