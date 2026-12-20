#!/usr/bin/env bash
# Build the web app's stylesheet with the Tailwind standalone CLI (no Node toolchain).
#
#   scripts/build-css.sh           # writes src/invoiceflow/web/static/app.css
#   scripts/build-css.sh --check   # fails if the committed app.css is not up to date (CI)
#
# The CLI is downloaded once into .cache/ at a pinned version, and its SHA-256 is checked
# against the values below (from the release's sha256sums.txt) before it runs.
set -euo pipefail

VERSION="v4.3.5"
declare -A SHA256=(
  [linux-x64]="e47695cee3f0d90623a91f3939b08bdee610eb5ad99340adff9d4145b284d6cc"
  [linux-arm64]="ffcd0d21dbd7c605dc12743ff0c0b47debc963c86b399674084c1c8f2c96ecad"
  [macos-x64]="a63702686a3ed048b3135d84a73be49ea9d47f880c9b20e54b3ef60934ad8cdf"
  [macos-arm64]="f3f4f5d1727e2b693b8f1c9a1492b5dd87008c86ea286bee1589cb458e6235fc"
)

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
INPUT="$ROOT/src/invoiceflow/web/styles/app.css"
OUTPUT="$ROOT/src/invoiceflow/web/static/app.css"

case "$(uname -s)-$(uname -m)" in
  Linux-x86_64) PLATFORM="linux-x64" ;;
  Linux-aarch64 | Linux-arm64) PLATFORM="linux-arm64" ;;
  Darwin-x86_64) PLATFORM="macos-x64" ;;
  Darwin-arm64) PLATFORM="macos-arm64" ;;
  *) echo "error: no pinned Tailwind CLI for $(uname -s) $(uname -m)" >&2; exit 1 ;;
esac

BIN="$ROOT/.cache/tailwindcss-$VERSION-$PLATFORM"
if [[ ! -x "$BIN" ]]; then
  mkdir -p "$ROOT/.cache"
  url="https://github.com/tailwindlabs/tailwindcss/releases/download/$VERSION/tailwindcss-$PLATFORM"
  echo "downloading Tailwind CLI $VERSION ($PLATFORM)" >&2
  curl -fsSL -o "$BIN.part" "$url"
  actual="$( (sha256sum "$BIN.part" 2>/dev/null || shasum -a 256 "$BIN.part") | cut -d' ' -f1)"
  if [[ "$actual" != "${SHA256[$PLATFORM]}" ]]; then
    rm -f "$BIN.part"
    echo "error: SHA-256 mismatch for $url" >&2
    exit 1
  fi
  chmod +x "$BIN.part"
  mv "$BIN.part" "$BIN"
fi

if [[ "${1:-}" == "--check" ]]; then
  built="$(mktemp)"
  trap 'rm -f "$built"' EXIT
  (cd "$ROOT" && "$BIN" --input "$INPUT" --output "$built" --minify 2>/dev/null)
  if ! cmp -s "$built" "$OUTPUT"; then
    echo "error: $OUTPUT is out of date; run scripts/build-css.sh and commit it" >&2
    exit 1
  fi
  echo "app.css is up to date"
else
  (cd "$ROOT" && "$BIN" --input "$INPUT" --output "$OUTPUT" --minify)
fi
