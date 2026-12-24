#!/bin/bash
# Start the made-up site, open pages on a phone and a desktop, check them and
# save pictures. See ../SKILL.md.
#   check.sh                     the race pages and Best Bets
#   check.sh /ml-data /history   those pages ({today} and {past} are meeting ids)
#   check.sh --keep              leave the site running to click around in
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
OUT="${VERIFY_OUT:-$(mktemp -d -t formanalyst-verify-XXXX)}"
mkdir -p "$OUT"
KEEP=0; [ "${1:-}" = "--keep" ] && { KEEP=1; shift; }
"$HERE/safe.sh" python "$HERE/preview.py" >"$OUT/ready.json" 2>"$OUT/server.log" &
SERVER=$!
trap '[ $KEEP = 1 ] || kill $SERVER 2>/dev/null || true' EXIT
for _ in $(seq 600); do
  grep -q '"cookie"' "$OUT/ready.json" 2>/dev/null && break
  kill -0 $SERVER 2>/dev/null || { echo "The site did not start:"; tail -30 "$OUT/server.log"; exit 2; }
  sleep 1
done
grep -q '"cookie"' "$OUT/ready.json" || { echo "The site took too long to start"; exit 2; }
CODE=0
node "$HERE/check.js" "$OUT" "$@" || CODE=$?
[ $KEEP = 1 ] && echo "Still running (process $SERVER). Details: $OUT/ready.json"
exit $CODE
