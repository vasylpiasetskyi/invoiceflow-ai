#!/usr/bin/env bash
# Checks a running production stack over HTTPS, the way a visitor uses it:
# /health, the landing page, "View demo", the document list, and one PDF preview
# through FILES_DOMAIN. No LLM is needed. Used by CI; works by hand too:
#
#   deploy/smoke-test.sh [--env-file .env.prod]
#
# For APP_DOMAIN=localhost (Caddy's own CA) it trusts that CA, read from the caddy
# container; for a real domain the system's CAs apply.
set -euo pipefail

cd "$(dirname "$0")/.."
ENV_FILE=.env.prod
if [[ "${1:-}" == "--env-file" ]]; then ENV_FILE="$2"; fi
compose=(docker compose -f docker-compose.prod.yml --env-file "$ENV_FILE")

value() { # a setting from the env file, without an inline comment
  sed -n "s/^$1=\([^ #]*\).*/\1/p" "$ENV_FILE" | tail -n 1
}
APP_DOMAIN="$(value APP_DOMAIN)"
FILES_DOMAIN="$(value FILES_DOMAIN)"
APP="https://$APP_DOMAIN"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

curl_args=(--silent --show-error --max-time 20)
if [[ "$APP_DOMAIN" == localhost || "$APP_DOMAIN" == *.localhost ]]; then
  for _ in $(seq 30); do
    "${compose[@]}" exec -T caddy cat /data/caddy/pki/authorities/local/root.crt \
      >"$work/ca.crt" 2>/dev/null && break
    sleep 1
  done
  curl_args+=(--cacert "$work/ca.crt"
    --resolve "$APP_DOMAIN:443:127.0.0.1" --resolve "$FILES_DOMAIN:443:127.0.0.1"
    --resolve "$APP_DOMAIN:80:127.0.0.1")
fi
get() { curl "${curl_args[@]}" "$@"; }
fail() { echo "FAIL: $*" >&2; exit 1; }
ok() { echo "ok: $*"; }

# The demo seed is a one-off; wait for it to finish (it is quick: no LLM calls). Found by
# its labels with plain docker, not `docker compose wait`: some Compose versions see
# only running containers, and the seed may already have exited.
project="$("${compose[@]}" config --format json |
  python3 -c 'import json, sys; print(json.load(sys.stdin)["name"])')"
seed_state=""
for _ in $(seq 120); do
  seed_state="$(docker ps -a \
    --filter "label=com.docker.compose.project=$project" \
    --filter "label=com.docker.compose.service=seed-demo" \
    --format '{{.State}}' | head -n 1)"
  [[ "$seed_state" == exited ]] && break
  sleep 1
done
[[ "$seed_state" == exited ]] || fail "seed-demo did not finish (state: ${seed_state:-no container})"
seed_id="$(docker ps -aq \
  --filter "label=com.docker.compose.project=$project" \
  --filter "label=com.docker.compose.service=seed-demo" | head -n 1)"
seed_exit="$(docker inspect --format '{{.State.ExitCode}}' "$seed_id")"
[[ "$seed_exit" == 0 ]] || fail "seed-demo exited with code $seed_exit"
ok "seed-demo finished"

code="$(get -o /dev/null -w '%{http_code}' "http://$APP_DOMAIN/health")"
[[ "$code" == 308 ]] || fail "http:// should redirect to https:// (got $code)"
ok "http redirects to https"

health=""
for _ in $(seq 30); do # Caddy may still be getting its certificate
  health="$(get "$APP/health" 2>/dev/null)" && break
  sleep 1
done
[[ "$health" == *'"status":"ok"'* ]] || fail "/health over https: $health"
ok "/health"

headers="$(get -D - -o "$work/landing.html" "$APP/")"
grep -q "View demo" "$work/landing.html" || fail "landing page has no View demo"
grep -qi "^strict-transport-security:" <<<"$headers" || fail "no HSTS header"
ok "landing page over https, with HSTS"

jar="$work/cookies"
code="$(get -o /dev/null -w '%{http_code}' -c "$jar" -X POST -H "Origin: $APP" "$APP/demo")"
[[ "$code" == 303 ]] || fail "View demo should redirect (got $code)"
grep -q "Secure" <(get -D - -o /dev/null -c "$jar" -X POST -H "Origin: $APP" "$APP/demo") ||
  fail "session cookie is not Secure"
get -b "$jar" "$APP/app/documents" >"$work/list.html"
document="$(grep -o 'id="doc-[0-9a-f-]\{36\}"' "$work/list.html" | head -n 1 | cut -c9-44)"
[[ -n "$document" ]] || fail "the demo list shows no documents"
ok "View demo opens the document list"

detail_headers="$(get -D - -o "$work/detail.html" -b "$jar" "$APP/app/documents/$document")"
grep -qi "^content-security-policy:.*frame-src https://$FILES_DOMAIN" <<<"$detail_headers" ||
  fail "the page's CSP does not allow frames from $FILES_DOMAIN"
pdf_url="$(grep -o '<iframe src="[^"#]*' "$work/detail.html" | head -n 1 | cut -c14- |
  sed 's/&amp;/\&/g')"
[[ "$pdf_url" == "https://$FILES_DOMAIN/"* ]] || fail "preview link is not on FILES_DOMAIN: $pdf_url"
type="$(get -o "$work/preview.pdf" -w '%{http_code} %{content_type}' "$pdf_url")"
[[ "$type" == "200 application/pdf" ]] || fail "PDF preview: $type"
[[ "$(head -c 5 "$work/preview.pdf")" == "%PDF-" ]] || fail "PDF preview is not a PDF"
ok "PDF preview through $FILES_DOMAIN"

echo "smoke test passed"
