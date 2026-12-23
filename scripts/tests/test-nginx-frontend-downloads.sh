#!/usr/bin/env bash
# /downloads deep links on the frontend image's nginx (frontend-archive#598).
#
# dist/downloads/ is a real directory (it holds manifest.json) AND /downloads is
# an SPA route. `try_files $uri $uri/ /index.html` matched the directory, found
# no index file, and answered 403 before the SPA fallback; the directory
# redirect also leaked the container port (":5000") in its Location header.
#
# Runs the real testnet/nginx-frontend.conf in the same pinned nginx image the
# Dockerfile serves with, bound to loopback only, over a fixture dist/:
#   /downloads, /downloads/   200 and the SPA index.html
#   /downloads/manifest.json  200 and the manifest JSON, byte for byte
#   /downloads/<file>.<ext> and /downloads/SHA256SUMS* that are NOT on disk
#                             404, not the SPA (a missing checksum, signature or
#                             binary must not look like it exists)
#   /downloads/<file> on disk 200 and the file
#   /downloads/<no-extension> 200 SPA fallback (unchanged)
#   /no-such-route            200 SPA fallback (unchanged)
#   /assets/missing.js        404 (a missing asset is not the SPA)
#   no Location header names :5000
#   every HTML page           Cache-Control: no-cache, once
#   /assets/<file> on disk    a year, immutable; other files get no such header
#
# usage: test-nginx-frontend-downloads.sh [CONF]   (default: testnet/nginx-frontend.conf)
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
CONF="${1:-$ROOT/testnet/nginx-frontend.conf}"
DOCKERFILE="$ROOT/testnet/Dockerfile.frontend"
TMP="$(mktemp -d)"
CID=""
cleanup() { [[ -n "$CID" ]] && docker rm -f "$CID" >/dev/null 2>&1; rm -rf "$TMP"; }
trap cleanup EXIT
FAILED=()
fail() { echo "  FAIL: $*" >&2; FAILED+=("$1"); }

if ! docker version >/dev/null 2>&1 || ! command -v curl >/dev/null 2>&1; then
  echo "NGINX_DOWNLOADS=VOID docker and curl are required; nothing was served" >&2
  exit 1
fi
IMAGE="$(sed -n -E 's/^FROM (nginx:[^ ]+).*/\1/p' "$DOCKERFILE" | head -1)"
[[ -n "$IMAGE" ]] || { echo "NGINX_DOWNLOADS=VOID no nginx image in $DOCKERFILE" >&2; exit 1; }

mkdir -p "$TMP/dist/downloads" "$TMP/dist/assets"
printf '<!doctype html><title>spa-index</title>\n' > "$TMP/dist/index.html"
printf '{"releases":[]}\n' > "$TMP/dist/downloads/manifest.json"
printf 'console.log(1)\n' > "$TMP/dist/assets/app.js"
printf 'present-archive\n' > "$TMP/dist/downloads/present.tar.gz"

# wrfcoin-backend only has to resolve for nginx to start; nothing is proxied.
CID="$(docker run -d --add-host wrfcoin-backend:127.0.0.1 -p 127.0.0.1::5000 \
  -v "$TMP/dist:/usr/share/nginx/html:ro" -v "$CONF:/etc/nginx/conf.d/default.conf:ro" "$IMAGE")" \
  || { echo "NGINX_DOWNLOADS=VOID could not start $IMAGE" >&2; exit 1; }
PORT="$(docker port "$CID" 5000/tcp | sed -n -E '1s/.*:([0-9]+)$/\1/p')"
BASE="http://127.0.0.1:$PORT"
for _ in $(seq 1 50); do curl -s -o /dev/null "$BASE/health" && break; sleep 0.2; done
curl -s -o /dev/null "$BASE/health" || { docker logs "$CID" >&2; echo "NGINX_DOWNLOADS=VOID nginx did not come up" >&2; exit 1; }

# probe NAME PATH WANT-STATUS [WANT-BODY-SUBSTRING]
probe() {
  local name="$1" path="$2" want="$3" body="${4-}" got
  got="$(curl -s -D "$TMP/$name.hdr" -o "$TMP/$name.body" -w '%{http_code}' "$BASE$path")"
  if [[ "$got" != "$want" ]]; then
    fail "$name" "GET $path returned $got, expected $want"
  elif [[ -n "$body" ]] && ! grep -Fq -- "$body" "$TMP/$name.body"; then
    fail "$name" "GET $path body lacks: $body"
  else
    echo "  ok    $name (GET $path -> $got)"
  fi
  if grep -iE '^location:.*:5000' "$TMP/$name.hdr" >/dev/null; then
    fail "${name}_port_leak" "GET $path leaked :5000 in Location"
  fi
}

echo "nginx $IMAGE, conf ${CONF#"$ROOT"/}"
probe downloads_bare /downloads 200 spa-index
probe downloads_slash /downloads/ 200 spa-index
probe downloads_manifest /downloads/manifest.json 200 '"releases"'
cmp -s "$TMP/downloads_manifest.body" "$TMP/dist/downloads/manifest.json" || fail downloads_manifest_bytes "manifest body differs from the file"
probe downloads_present_file /downloads/present.tar.gz 200 present-archive
for missing in SHA256SUMS SHA256SUMS.asc manifest.json.asc wrfcoin-node.exe \
               wrfcoin-wallet.apk wrfcoin-cli.tar.gz wrfcoin-cli.zip nested/dir/file.bin; do
  probe "downloads_missing_${missing//[^A-Za-z0-9]/_}" "/downloads/$missing" 404
  if grep -Fq spa-index "$TMP/downloads_missing_${missing//[^A-Za-z0-9]/_}.body"; then
    fail "downloads_missing_${missing//[^A-Za-z0-9]/_}_spa" "GET /downloads/$missing served the SPA index"
  fi
done
probe downloads_spa_deep_link /downloads/no-extension 200 spa-index
probe spa_fallback /no-such-route 200 spa-index
probe missing_asset /assets/missing.js 404
probe real_asset /assets/app.js 200 'console.log'
probe start_page / 200 spa-index
probe index_file /index.html 200 spa-index

# cache_is NAME WANT: every Cache-Control line the probe NAME got, joined with "|".
cache_is() {
  local got
  got="$(tr -d '\r' < "$TMP/$1.hdr" | sed -n -E 's/^cache-control: *//Ip' | paste -sd'|')"
  if [[ "$got" == "$2" ]]; then echo "  ok    $1 Cache-Control: ${got:-none}"; else fail "$1_cache" "$1 has Cache-Control '$got', expected '$2'"; fi
}
for html in start_page index_file downloads_bare downloads_slash downloads_spa_deep_link spa_fallback; do cache_is "$html" no-cache; done
cache_is real_asset 'max-age=31536000|public, immutable'
cache_is missing_asset ''
cache_is downloads_manifest ''
grep -qi '^content-security-policy:' "$TMP/start_page.hdr" || fail start_page_csp "the start page lost its Content-Security-Policy"

if [[ ${#FAILED[@]} -gt 0 ]]; then
  echo "NGINX_DOWNLOADS=FAIL cases: ${FAILED[*]}" >&2
  exit 1
fi
echo NGINX_DOWNLOADS=PASS
