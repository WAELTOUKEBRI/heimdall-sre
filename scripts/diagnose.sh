#!/usr/bin/env bash
# Runs the diagnosis of an incident again, for instance after Ollama was down or
# after a change to the prompt, waits for it, then prints the incident.
#   scripts/diagnose.sh INC-0005     (make diagnose REF=INC-0005)
# The call needs the webhook token: it is read from the cluster and passed to curl
# through stdin, so it never shows on a command line.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=scripts/lib.sh
source "$ROOT/scripts/lib.sh"

require kubectl curl python3
HEIMDALL="http://localhost:4000"
ref="${1:-}"
[[ "$ref" =~ ^INC-[0-9]+$ ]] || die "usage: make diagnose REF=INC-0005 (see make incidents)"

token="$(kubectl -n heimdall get secret heimdall-webhook -o jsonpath='{.data.token}' | base64 -d)"
[ -n "$token" ] || die "webhook token not found (secret heimdall/heimdall-webhook)"
status="$(printf 'header = "Authorization: Bearer %s"\n' "$token" |
  curl -sS -o /dev/null -w '%{http_code}' -X POST -K - "$HEIMDALL/api/v1/incidents/$ref/diagnose")"
case "$status" in
  202) ok "diagnosis of $ref started" ;;
  404) die "$ref does not exist (make incidents)" ;;
  *) die "Heimdall answered HTTP $status" ;;
esac

waited=0
while true; do
  state="$(curl -fsS "$HEIMDALL/api/v1/incidents/$ref" | python3 -c 'import json, sys; print(json.load(sys.stdin)["diagnosis_status"])')"
  case "$state" in pending | running) ;; *) break ;; esac
  [ "$waited" -ge 300 ] && die "no diagnosis after 300s: 'kubectl -n heimdall logs deploy/heimdall'"
  info "diagnosis in progress (${waited}s)"
  sleep 5
  waited=$((waited + 5))
done
print_incident "$ref"
