#!/bin/bash
# The whole test suite, four parts at a time. Same tests as
# "pytest tests -q", less waiting. Exit code 1 when anything fails.
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
cd "$HERE/../../../.."
OUT="$(mktemp -d -t formanalyst-tests-XXXX)"
"$HERE/safe.sh" true || exit 2
# Part 1 trains models on every processor, so it runs on its own. The other
# slow files get a part each. The promotion test relies on tables made by
# test_betfair_check, so those two stay together, in that order.
SLOW="daily_refit exotics_report opponent_quality_form point_in_time_rates"
{
  echo "tests/test_feature_ablation.py"
  for name in $SLOW; do echo "tests/test_$name.py"; done
  echo "tests/test_betfair_check.py tests/test_champion_challenger_promotion.py"
  skip="$(printf 'tests/test_%s.py\n' feature_ablation $SLOW betfair_check champion_challenger_promotion)"
  ls tests/test_*.py | grep -vxF "$skip" | xargs -n 10
} > "$OUT/parts"

# Some test files put stand-ins for pandas, requests and others in place when
# nothing has loaded the real ones yet, so each part loads the app first (-p).
# In one big run an earlier file has already done that.
run_part() {   # run_part <number> <files...>; CAPS holds extra settings
  local n=$1; shift
  "$HERE/safe.sh" env $CAPS python -m pytest -p app -q --durations=3 "$@" > "$OUT/$n.log" 2>&1
  echo $? > "$OUT/$n.code"
}
export -f run_part
export HERE OUT CAPS=""
run_part 1 $(head -1 "$OUT/parts")
# One thread each from here: without these, model training in the four parts
# fights over the processors and a 2-second test takes 5 minutes.
CAPS="OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 LOKY_MAX_CPU_COUNT=1"
nl -ba "$OUT/parts" | tail -n +2 | xargs -P 4 -L 1 bash -c 'run_part "$@"' _

bad=0
for n in $(seq "$(wc -l < "$OUT/parts")"); do
  code="$(cat "$OUT/$n.code" 2>/dev/null || echo missing)"
  tail -1 "$OUT/$n.log"
  [ "$code" = 0 ] || { bad=1; echo "FAILED part $n (code $code):"; grep -E "^(FAILED|ERROR)" "$OUT/$n.log" || tail -20 "$OUT/$n.log"; }
done
[ $bad = 0 ] && echo "ALL TESTS PASSED" || echo "TESTS FAILED. Logs: $OUT"
exit $bad
