#!/bin/bash
# Run all required regression suites, aggregate real per-module unittest counts
# (passed/failed/errors/skipped/env_unexecuted), write summary.txt + summary.json,
# and exit non-zero whenever ANY required suite fails or errors.
set -u -o pipefail
cd "$(dirname "$0")/.."
LOG=${1:?usage: run_suites.sh <logdir>}
mkdir -p "$LOG"

PY=".venv/bin/python"
if [ ! -x "$PY" ]; then
  PY="$(command -v python3)"
fi

declare -A SUITES=(
  [historical]="acceptance/harness_final/regressions.py"
  [harness]="acceptance/harness_refactor/integration/regressions.py"
  [engineering]="acceptance/harness_integrity/deploy/regressions.py"
  [science_plugins]="acceptance/science_plugins/regressions.py"
  [dual_pool]="gx-h/tests/test_dual_pool_mode_a.py"
)

ORDER_STR="${GX_RUN_SUITES_ORDER:-historical harness engineering science_plugins dual_pool}"
read -r -a ORDER <<< "$ORDER_STR"

summary="$LOG/summary.txt"
summary_json="$LOG/summary.json"
: > "$summary"

overall_rc=0
failed_suites=()

for name in "${ORDER[@]}"; do
  runner="${SUITES[$name]:-}"
  if [ -z "$runner" ]; then
    echo "=== $name : <unknown suite>" | tee -a "$summary"
    overall_rc=1
    failed_suites+=("$name")
    continue
  fi
  echo "=== $name : $runner" | tee -a "$summary"
  start=$(date -u +%s)
  if [ ! -f "$runner" ]; then
    echo "MISSING_RUNNER: $runner" > "$LOG/$name.log"
    code=127
  elif [ "$name" = "dual_pool" ]; then
    PYTHONPATH=".:gx-h:gx-h/tests" GX_CODEX_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1 \
      nice -n 10 "$PY" -B -m unittest -v "$runner" >"$LOG/$name.log" 2>&1
    code=$?
  else
    nice -n 10 "$PY" -B "$runner" >"$LOG/$name.log" 2>&1
    code=$?
  fi
  end=$(date -u +%s)
  dur=$((end - start))

  parsed=$("$PY" - "$LOG/$name.log" "$name" "$runner" "$code" "$dur" <<'PY'
import json, re, sys
from pathlib import Path

log_path = Path(sys.argv[1])
suite_name = sys.argv[2]
runner = sys.argv[3]
exit_code = int(sys.argv[4])
duration_s = int(sys.argv[5])

text = log_path.read_text(encoding="utf-8", errors="replace") if log_path.is_file() else ""
lines = text.splitlines()

ran_total = 0
failures_total = 0
errors_total = 0
skipped_total = 0
expected_failures_total = 0
unexpected_successes_total = 0
blocks = 0

ran_re = re.compile(r"^Ran\s+(\d+)\s+tests?\s+in\b")
verdict_re = re.compile(r"^(OK|FAILED)(?:\s+\(([^)]+)\))?\s*$")
env_skip_re = re.compile(
    r"(GX_ASH_PROJ_ROOT|mount|conda|gpu|weights|boltz|protenix|rosetta|not installed|unavailable|missing .*asset|offline)",
    re.IGNORECASE,
)

for idx, line in enumerate(lines):
    m = ran_re.match(line.strip())
    if m:
        ran_total += int(m.group(1))
        blocks += 1
        # Look ahead a few lines for the paired OK / FAILED summary line
        for j in range(idx + 1, min(len(lines), idx + 8)):
            vm = verdict_re.match(lines[j].strip())
            if vm:
                details = vm.group(2) or ""
                for tok in details.split(","):
                    tok = tok.strip()
                    if "=" not in tok:
                        continue
                    k, v = tok.split("=", 1)
                    try:
                        n = int(v.strip())
                    except ValueError:
                        continue
                    k = k.strip().lower()
                    if k == "failures":
                        failures_total += n
                    elif k == "errors":
                        errors_total += n
                    elif k == "skipped":
                        skipped_total += n
                    elif k == "expected failures":
                        expected_failures_total += n
                    elif k == "unexpected successes":
                        unexpected_successes_total += n
                break

# Count environment-unexecuted skips separately from logic skips
env_unexecuted = 0
for line in lines:
    if "... skipped " in line or line.strip().startswith("skipped "):
        if env_skip_re.search(line):
            env_unexecuted += 1
env_unexecuted = min(env_unexecuted, skipped_total)
non_env_skipped = max(0, skipped_total - env_unexecuted)
passed_total = max(0, ran_total - failures_total - errors_total - skipped_total - unexpected_successes_total)

suite_failed = (
    exit_code != 0
    or failures_total > 0
    or errors_total > 0
    or unexpected_successes_total > 0
    or (ran_total == 0 and blocks == 0)
)
status = "FAIL" if suite_failed else "PASS"

rec = {
    "suite": suite_name,
    "runner": runner,
    "status": status,
    "exit_code": exit_code,
    "duration_s": duration_s,
    "blocks": blocks,
    "ran": ran_total,
    "passed": passed_total,
    "failed": failures_total + unexpected_successes_total,
    "errors": errors_total,
    "skipped": non_env_skipped,
    "env_unexecuted": env_unexecuted,
    "expected_failures": expected_failures_total,
    "log": str(log_path),
}
(log_path.parent / f"{suite_name}.summary.json").write_text(
    json.dumps(rec, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
)
print(
    f"    status={status}  exit={exit_code}  ran={ran_total}  passed={passed_total}  "
    f"failed={rec['failed']}  errors={errors_total}  skipped={non_env_skipped}  "
    f"env_unexecuted={env_unexecuted}  blocks={blocks}  ({duration_s}s)"
)
sys.exit(1 if suite_failed else 0)
PY
  )
  parse_rc=$?
  echo "$parsed" | tee -a "$summary"
  if [ "$code" -ne 0 ] || [ "$parse_rc" -ne 0 ]; then
    overall_rc=1
    failed_suites+=("$name")
  fi
done

"$PY" - "$LOG" "$overall_rc" "${ORDER[@]}" <<'PY' | tee -a "$summary"
import json, sys
from pathlib import Path

log_dir = Path(sys.argv[1])
overall_rc = int(sys.argv[2])
order = sys.argv[3:]

suites = []
totals = {"ran": 0, "passed": 0, "failed": 0, "errors": 0, "skipped": 0, "env_unexecuted": 0, "duration_s": 0}
failed_names = []
for name in order:
    p = log_dir / f"{name}.summary.json"
    if p.is_file():
        rec = json.loads(p.read_text(encoding="utf-8"))
        suites.append(rec)
        for k in totals:
            totals[k] += int(rec.get(k, 0))
        if rec.get("status") != "PASS":
            failed_names.append(name)
    else:
        failed_names.append(name)

if failed_names:
    overall_rc = 1

doc = {
    "status": "PASS" if overall_rc == 0 else "FAIL",
    "exit_code": overall_rc,
    "failed_suites": failed_names,
    "totals": totals,
    "suites": suites,
}
(log_dir / "summary.json").write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
print(
    f"=== TOTAL status={doc['status']} exit={overall_rc} ran={totals['ran']} "
    f"passed={totals['passed']} failed={totals['failed']} errors={totals['errors']} "
    f"skipped={totals['skipped']} env_unexecuted={totals['env_unexecuted']} "
    f"failed_suites={failed_names}"
)
PY

exit "$overall_rc"
