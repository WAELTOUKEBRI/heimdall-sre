#!/usr/bin/env bash
# The path from Heimdall's pod to the model running on the host.
#
#   Heimdall pod -> kind network gateway:11435 -> socat (this relay) -> 127.0.0.1:11434 (Ollama)
#
# Ollama listens on the host's loopback only, which pods cannot reach. The relay
# listens on the gateway of the kind Docker network, an address that pods reach and
# that is not exposed to the LAN, and forwards to Ollama. It runs as a systemd
# service, so it survives reboots and comes back when the kind network is recreated.
#
#   scripts/llm-relay.sh install   install and start the service (asks for sudo)
#   scripts/llm-relay.sh status    show where the relay listens and test the path
#   scripts/llm-relay.sh remove    stop and remove the service
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=scripts/lib.sh
source "$ROOT/scripts/lib.sh"

UNIT="heimdall-llm-relay"
UNIT_FILE="/etc/systemd/system/$UNIT.service"
RUNNER="/usr/local/bin/$UNIT"
PORT="${LLM_RELAY_PORT:-11435}"
OLLAMA="${OLLAMA_URL:-http://127.0.0.1:11434}"
MODEL="${HEIMDALL_LLM_MODEL:-qwen3.5:4b}"
LAB_VALUES="$ROOT/gitops/platform/heimdall/values.yaml"

kind_gateway() {
  docker network inspect kind -f '{{range .IPAM.Config}}{{.Gateway}} {{end}}' 2>/dev/null |
    tr ' ' '\n' | grep -F . | head -n 1
}

# The URL Heimdall is configured with, in the GitOps values of the lab.
configured_url() {
  sed -n 's/^ *url: *"\{0,1\}\(http[^"]*\)"\{0,1\} *$/\1/p' "$LAB_VALUES" | head -n 1
}

ollama_ready() {
  curl -fsS --max-time 5 "$OLLAMA/api/tags" | python3 -c '
import json, sys
names = {m["name"] for m in json.load(sys.stdin).get("models", [])}
model = sys.argv[1]
sys.exit(0 if model in names or model + ":latest" in names else 3)' "$MODEL"
}

check_ollama() {
  local code=0
  ollama_ready || code=$?
  case "$code" in
    0) ok "Ollama answers on $OLLAMA and $MODEL is pulled" ;;
    3) die "$MODEL is not pulled: run 'ollama pull $MODEL' (in PowerShell on Windows)" ;;
    *) die "Ollama does not answer on $OLLAMA: start it (on Windows: the Ollama app in the tray)" ;;
  esac
}

install_relay() {
  require docker curl python3 systemctl sudo
  command -v socat >/dev/null 2>&1 || die "socat is missing: sudo apt install -y socat"
  check_ollama
  local gw
  gw="$(kind_gateway)"
  [ -n "$gw" ] || warn "no kind network yet: the relay will start listening once 'make up' has created it"

  step "1/2" "relay service $UNIT"
  # The runner looks the gateway up at every start: it follows the kind network
  # if the cluster is recreated with another address.
  sudo tee "$RUNNER" >/dev/null <<EOF
#!/bin/sh
# Installed by heimdall-sre scripts/llm-relay.sh: kind network gateway:$PORT -> Ollama.
gw="\$(docker network inspect kind -f '{{range .IPAM.Config}}{{.Gateway}} {{end}}' 2>/dev/null | tr ' ' '\\n' | grep -F . | head -n 1)"
[ -n "\$gw" ] || { echo "kind network not found, retrying" >&2; exit 1; }
exec socat "TCP-LISTEN:$PORT,bind=\$gw,reuseaddr,fork" "TCP:${OLLAMA#http://}"
EOF
  sudo chmod 755 "$RUNNER"
  sudo tee "$UNIT_FILE" >/dev/null <<EOF
[Unit]
Description=Heimdall LLM relay: kind network gateway:$PORT -> Ollama on the host
After=docker.service network-online.target
Wants=docker.service

[Service]
ExecStart=$RUNNER
User=$(id -un)
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF
  sudo systemctl daemon-reload
  sudo systemctl enable --now "$UNIT" >/dev/null 2>&1
  sudo systemctl restart "$UNIT"
  ok "$UNIT enabled: starts with the machine, restarts if it stops"

  step "2/2" "path to the model"
  if [ -n "$gw" ]; then
    sleep 1
    relay_status
  fi
}

relay_status() {
  local gw url
  gw="$(kind_gateway)"
  [ -n "$gw" ] || die "no kind network: run 'make up' first"
  if systemctl is-active --quiet "$UNIT"; then
    ok "$UNIT is running"
  else
    die "$UNIT is not running: run 'make llm-relay' (logs: journalctl -u $UNIT)"
  fi
  if curl -fsS --max-time 5 -o /dev/null "http://$gw:$PORT/api/version"; then
    ok "Ollama reachable through the relay at http://$gw:$PORT"
  else
    die "nothing answers on http://$gw:$PORT: is Ollama running? (journalctl -u $UNIT)"
  fi
  url="$(configured_url)"
  if [ "$url" = "http://$gw:$PORT" ]; then
    ok "Heimdall is configured with this address (gitops/platform/heimdall/values.yaml)"
  else
    warn "Heimdall is configured with ${url:-no LLM URL}, but the relay listens on http://$gw:$PORT."
    warn "Set llm.url to http://$gw:$PORT in gitops/platform/heimdall/values.yaml, then run 'make up'."
  fi
}

remove_relay() {
  sudo systemctl disable --now "$UNIT" >/dev/null 2>&1 || true
  sudo rm -f "$UNIT_FILE" "$RUNNER"
  sudo systemctl daemon-reload
  ok "$UNIT removed: Heimdall diagnoses with its rules only"
}

case "${1:-status}" in
  install) install_relay ;;
  status) relay_status ;;
  remove) remove_relay ;;
  *) die "usage: $0 install|status|remove" ;;
esac
