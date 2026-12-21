#!/usr/bin/env bash
# End-to-end check of a running API: health, readiness, create, redirect, validation, 404.
# Usage: scripts/smoke_test.sh <base_url>
set -euo pipefail

BASE_URL="${1:?usage: smoke_test.sh <base_url>}"
TARGET="https://github.com/WAELTOUKEBRI"

fail() { echo "FAIL: $*" >&2; exit 1; }

echo "1) GET /healthz and /readyz"
grep -q '"ok"' <<<"$(curl -fsS "$BASE_URL/healthz")" || fail "liveness"
grep -q '"ready"' <<<"$(curl -fsS "$BASE_URL/readyz")" || fail "readiness (Redis)"

echo "2) POST /links"
code=$(curl -fsS -X POST "$BASE_URL/links" \
  -H 'Content-Type: application/json' \
  -d "{\"url\": \"$TARGET\"}" \
  | python3 -c 'import json, sys; print(json.load(sys.stdin)["code"])')
echo "   short code: $code"

echo "3) GET /$code redirects"
location=$(curl -sS -o /dev/null -w '%{redirect_url}' "$BASE_URL/$code")
[ "$location" = "$TARGET" ] || fail "expected redirect to $TARGET, got '$location'"

echo "4) invalid URL is rejected"
status=$(curl -sS -o /dev/null -w '%{http_code}' -X POST "$BASE_URL/links" \
  -H 'Content-Type: application/json' -d '{"url": "ftp://example.com"}')
[ "$status" = "400" ] || fail "expected 400, got $status"

echo "5) unknown code returns 404"
status=$(curl -sS -o /dev/null -w '%{http_code}' "$BASE_URL/zzzzzzz")
[ "$status" = "404" ] || fail "expected 404, got $status"

echo "All smoke tests passed"
