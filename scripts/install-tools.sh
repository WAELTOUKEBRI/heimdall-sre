#!/usr/bin/env bash
# Installs kind, kubectl and helm into ~/.local/bin at the pinned versions.
# Each download is checked against the checksum published next to it.
# A tool already installed is left alone; FORCE=1 reinstalls.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=scripts/lib.sh
source "$ROOT/scripts/lib.sh"
# shellcheck source=platform/versions.env
source "$ROOT/platform/versions.env"

BIN_DIR="${BIN_DIR:-$HOME/.local/bin}"
FORCE="${FORCE:-0}"

case "$(uname -m)" in
  x86_64) ARCH=amd64 ;;
  aarch64 | arm64) ARCH=arm64 ;;
  *) die "unsupported architecture $(uname -m)" ;;
esac

require curl sha256sum tar
mkdir -p "$BIN_DIR"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

needed() {
  if [ "$FORCE" != 1 ] && command -v "$1" >/dev/null 2>&1; then
    ok "$1 already installed ($(command -v "$1")), skipped"
    return 1
  fi
}

# verify <file> <expected_sha256>
verify() {
  echo "$2  $1" | sha256sum --check --quiet || die "checksum mismatch for $1"
}

if needed kind; then
  url="https://kind.sigs.k8s.io/dl/$KIND_VERSION/kind-linux-$ARCH"
  curl -fsSLo "$WORK/kind" "$url"
  verify "$WORK/kind" "$(curl -fsSL "$url.sha256sum" | awk '{print $1}')"
  install -m 0755 "$WORK/kind" "$BIN_DIR/kind"
  ok "kind $KIND_VERSION"
fi

if needed kubectl; then
  url="https://dl.k8s.io/release/$KUBECTL_VERSION/bin/linux/$ARCH/kubectl"
  curl -fsSLo "$WORK/kubectl" "$url"
  verify "$WORK/kubectl" "$(curl -fsSL "$url.sha256")"
  install -m 0755 "$WORK/kubectl" "$BIN_DIR/kubectl"
  ok "kubectl $KUBECTL_VERSION"
fi

if needed helm; then
  archive="helm-$HELM_VERSION-linux-$ARCH.tar.gz"
  curl -fsSLo "$WORK/$archive" "https://get.helm.sh/$archive"
  verify "$WORK/$archive" "$(curl -fsSL "https://get.helm.sh/$archive.sha256sum" | awk '{print $1}')"
  tar -xzf "$WORK/$archive" -C "$WORK"
  install -m 0755 "$WORK/linux-$ARCH/helm" "$BIN_DIR/helm"
  ok "helm $HELM_VERSION"
fi

case ":$PATH:" in
  *":$BIN_DIR:"*) ;;
  *) warn "$BIN_DIR is not in your PATH: add  export PATH=\"$BIN_DIR:\$PATH\"  to ~/.zshrc" ;;
esac
