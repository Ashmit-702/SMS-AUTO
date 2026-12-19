#!/usr/bin/env bash
# Apply the upstream whatsapp-web.js compatibility fix used by the working VPS.
# Usage: WWEBJS_NODE_MODULES=/path/to/node_modules bash whatsapp/apply-upstream-fix.sh
set -Eeuo pipefail

MODULES_DIR="${WWEBJS_NODE_MODULES:-$(cd "$(dirname "$0")" && pwd)/node_modules}"
TARGET="$MODULES_DIR/whatsapp-web.js/src/Client.js"
COMMIT="38eb45b"
URL="https://raw.githubusercontent.com/wwebjs/whatsapp-web.js/${COMMIT}/src/Client.js"

if [[ ! -f "$TARGET" ]]; then
  echo "whatsapp-web.js Client.js not found: $TARGET" >&2
  echo "Install whatsapp dependencies first, or set WWEBJS_NODE_MODULES." >&2
  exit 1
fi

TMP="$(mktemp)"
trap 'rm -f "$TMP"' EXIT
curl -fL --retry 3 "$URL" -o "$TMP"
grep -q 'WAWebBackendEventBus' "$TMP" || { echo 'Downloaded source does not contain expected compatibility fix.' >&2; exit 1; }
node --check "$TMP"
cp -a "$TARGET" "$TARGET.backup-$(date +%Y%m%d-%H%M%S)"
install -m 0644 "$TMP" "$TARGET"
node --check "$TARGET"
echo "Applied whatsapp-web.js upstream compatibility fix $COMMIT to $TARGET"
