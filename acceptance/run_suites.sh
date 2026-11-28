#!/bin/bash
# Run the three locked regression suites and report each verdict by exit code.
# Also used to record a green baseline before a change, and to compare the two branches.
# Verdict is the exit code of each runner, never the tail of its output.
set -u -o pipefail
cd "$(dirname "$0")/.."
LOG=${1:?usage: run_baseline.sh <logdir>}
mkdir -p "$LOG"

declare -A SUITES=(
  [historical]="acceptance/harness_final/regressions.py"
  [harness]="acceptance/harness_refactor/integration/regressions.py"
  [engineering]="acceptance/harness_integrity/deploy/regressions.py"
  [science_plugins]="acceptance/science_plugins/regressions.py"
)

summary="$LOG/summary.txt"
: > "$summary"
for name in historical harness engineering science_plugins; do
  runner="${SUITES[$name]}"
  echo "=== $name : $runner" | tee -a "$summary"
  start=$(date -u +%s)
  nice -n 10 .venv/bin/python -B "$runner" >"$LOG/$name.log" 2>&1
  code=$?
  end=$(date -u +%s)
  ran=$(grep -oE '^Ran [0-9]+ test' "$LOG/$name.log" | tail -1 | grep -oE '[0-9]+')
  tally=$(grep -E '^(OK|FAILED)' "$LOG/$name.log" | tail -1)
  printf '    exit=%s  ran=%s  %s  (%ss)\n' "$code" "${ran:-?}" "${tally:-<no verdict line>}" "$((end-start))" | tee -a "$summary"
done
echo "=== done" | tee -a "$summary"
