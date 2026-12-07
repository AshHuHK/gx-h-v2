#!/bin/bash
# Run all required regression suites, aggregate real per-module unittest counts
# (passed/failed/errors/skipped/env_unexecuted), optionally enforce
# --station-release-gate (failing non-zero whenever any station-required test
# is skipped, env_unexecuted, missing, failed, or errored), write
# summary.txt + summary.json, and exit non-zero on any failure.
set -u -o pipefail
cd "$(dirname "$0")/.."

LOG=""
STATION_GATE=0
GATE_MANIFEST="acceptance/station_release_gate.json"

while [ "$#" -gt 0 ]; do
  case "$1" in
    --station-release-gate)
      STATION_GATE=1
      shift
      ;;
    --gate-manifest)
      shift
      if [ "$#" -eq 0 ]; then
        echo "usage: run_suites.sh [--station-release-gate] [--gate-manifest <path>] <logdir>" >&2
        exit 2
      fi
      GATE_MANIFEST="$1"
      shift
      ;;
    --gate-manifest=*)
      GATE_MANIFEST="${1#--gate-manifest=}"
      shift
      ;;
    -h|--help)
      echo "usage: run_suites.sh [--station-release-gate] [--gate-manifest <path>] <logdir>"
      exit 0
      ;;
    -*)
      echo "Unknown option: $1" >&2
      exit 2
      ;;
    *)
      if [ -z "$LOG" ]; then
        LOG="$1"
        shift
      else
        echo "Unexpected positional argument: $1" >&2
        exit 2
      fi
      ;;
  esac
done

if [ -z "$LOG" ]; then
  echo "usage: run_suites.sh [--station-release-gate] [--gate-manifest <path>] <logdir>" >&2
  exit 2
fi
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
  [handoff_cpu]="acceptance/plugin_handoff/regressions.py"
  [dual_pool]="gx-h/tests/test_dual_pool_mode_a.py"
)

ORDER_STR="${GX_RUN_SUITES_ORDER:-historical harness engineering science_plugins dual_pool handoff_cpu}"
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

  parsed=$("$PY" -B - "$LOG/$name.log" "$name" "$runner" "$code" "$dur" <<'PY'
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
# Match verbose unittest lines and optional structured outcome records:
#   Form A (single line):   test_foo (pkg.mod.Cls.test_foo) ... ok / skipped '...' / FAIL / ERROR
#   Form B (two lines):     test_foo (pkg.mod.Cls.test_foo)
#                           Docstring text ... ok / skipped '...' / FAIL / ERROR
#   Form C (warning split): test_foo (pkg.mod.Cls.test_foo) ... /path:123: DeprecationWarning: ...
#                             code line
#                           ok
#   Form D (subTest fail):  test_foo (pkg.mod.Cls.test_foo) ...
#                             test_foo (pkg.mod.Cls.test_foo) (case='a') ... FAIL
#   Structured record:      GX_TEST_OUTCOME: {"test_id": "...", "status": "ok", ...}
STATUS_PATTERN = r"(?P<status>ok|FAIL|ERROR|expected failure|unexpected success|skipped\s+.*)"
header_single_re = re.compile(
    rf"^(?P<short>\S+)\s+\((?P<tid>[A-Za-z_][A-Za-z0-9_./-]*)\)\s+\.\.\.\s+{STATUS_PATTERN}$"
)
header_split_re = re.compile(
    r"^(?P<short>\S+)\s+\((?P<tid>[A-Za-z_][A-Za-z0-9_./-]*)\)\s+\.\.\.(?:\s+.*)?$"
)
header_only_re = re.compile(
    r"^(?P<short>\S+)\s+\((?P<tid>[A-Za-z_][A-Za-z0-9_./-]*)\)\s*$"
)
subtest_outcome_re = re.compile(
    rf"^(?P<short>\S+)\s+\((?P<tid>[A-Za-z_][A-Za-z0-9_./-]*)\)\s+\(.*\)\s+\.\.\.\s+{STATUS_PATTERN}$"
)
doc_outcome_re = re.compile(rf"^.*\.\.\.\s+{STATUS_PATTERN}$")
doc_split_re = re.compile(r"^.*\.\.\.(?:\s+.*)?$")
bare_outcome_re = re.compile(rf"^{STATUS_PATTERN}$")
structured_prefix = "GX_TEST_OUTCOME:"

STATUS_SEVERITY = {
    "ok": 0,
    "expected_failure": 1,
    "skipped": 2,
    "env_unexecuted": 2,
    "unexpected_success": 3,
    "failed": 4,
    "error": 5,
}

def _record_outcome(outcomes, tid, raw_st, *, preserve_worst=False):
    if raw_st == "ok":
        entry = {"status": "ok"}
    elif raw_st.startswith("skipped"):
        reason = raw_st[len("skipped"):].strip().strip("'\"")
        is_env = bool(env_skip_re.search(raw_st))
        entry = {
            "status": "env_unexecuted" if is_env else "skipped",
            "reason": reason,
        }
    elif raw_st == "FAIL":
        entry = {"status": "failed"}
    elif raw_st == "ERROR":
        entry = {"status": "error"}
    elif raw_st == "expected failure":
        entry = {"status": "expected_failure"}
    elif raw_st == "unexpected success":
        entry = {"status": "unexpected_success"}
    else:
        return
    if preserve_worst and tid in outcomes:
        prev = outcomes[tid]
        if STATUS_SEVERITY.get(prev.get("status", "ok"), 0) > STATUS_SEVERITY.get(entry["status"], 0):
            return
    outcomes[tid] = entry

test_outcomes = {}
pending_tid = None
pending_awaiting_bare = False

for line in lines:
    stripped = line.strip()
    if not stripped:
        continue
    if stripped.startswith(structured_prefix):
        try:
            payload = json.loads(stripped[len(structured_prefix):].strip())
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict) and isinstance(payload.get("test_id"), str) and isinstance(payload.get("status"), str):
            test_outcomes[payload["test_id"]] = {
                k: v for k, v in payload.items() if k in ("status", "reason")
            }
        continue
    if stripped.startswith(("====", "----")) or ran_re.match(stripped):
        pending_tid = None
        pending_awaiting_bare = False
        continue

    m1 = header_single_re.match(stripped)
    if m1:
        _record_outcome(test_outcomes, m1.group("tid"), m1.group("status").strip())
        pending_tid = None
        pending_awaiting_bare = False
        continue

    m_sub = subtest_outcome_re.match(stripped)
    if m_sub:
        _record_outcome(test_outcomes, m_sub.group("tid"), m_sub.group("status").strip(), preserve_worst=True)
        continue

    m_split = header_split_re.match(stripped)
    if m_split:
        pending_tid = m_split.group("tid")
        pending_awaiting_bare = True
        continue

    m2 = header_only_re.match(stripped)
    if m2:
        pending_tid = m2.group("tid")
        pending_awaiting_bare = False
        continue

    if pending_tid is not None:
        m_doc = doc_outcome_re.match(stripped)
        if m_doc:
            _record_outcome(test_outcomes, pending_tid, m_doc.group("status").strip(), preserve_worst=True)
            pending_tid = None
            pending_awaiting_bare = False
            continue
        if pending_awaiting_bare:
            m_bare = bare_outcome_re.match(stripped)
            if m_bare:
                _record_outcome(test_outcomes, pending_tid, m_bare.group("status").strip(), preserve_worst=True)
                pending_tid = None
                pending_awaiting_bare = False
                continue
        elif doc_split_re.match(stripped):
            pending_awaiting_bare = True
            continue

for idx, line in enumerate(lines):
    m = ran_re.match(line.strip())
    if m:
        ran_total += int(m.group(1))
        blocks += 1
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
    "test_outcomes": test_outcomes,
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

"$PY" -B - "$LOG" "$overall_rc" "$STATION_GATE" "$GATE_MANIFEST" "${ORDER[@]}" <<'PY' | tee -a "$summary"
import json, sys
from pathlib import Path

log_dir = Path(sys.argv[1])
overall_rc = int(sys.argv[2])
station_gate_enabled = bool(int(sys.argv[3]))
gate_manifest_path = Path(sys.argv[4])
order = sys.argv[5:]

suites = []
outcomes_by_suite = {}
totals = {"ran": 0, "passed": 0, "failed": 0, "errors": 0, "skipped": 0, "env_unexecuted": 0, "duration_s": 0}
failed_names = []
for name in order:
    p = log_dir / f"{name}.summary.json"
    if p.is_file():
        rec = json.loads(p.read_text(encoding="utf-8"))
        outcomes_by_suite[name] = rec.get("test_outcomes") or {}
        compact_rec = {k: v for k, v in rec.items() if k != "test_outcomes"}
        suites.append(compact_rec)
        for k in totals:
            totals[k] += int(rec.get(k, 0))
        if rec.get("status") != "PASS":
            failed_names.append(name)
    else:
        failed_names.append(name)

station_gate_report = {"enabled": station_gate_enabled}
if station_gate_enabled:
    release_flavor = "full" if Path("gx-h/examples/p01_inventory.py").is_file() else "slim"
    station_gate_report["manifest"] = str(gate_manifest_path)
    station_gate_report["release_flavor"] = release_flavor
    if not gate_manifest_path.is_file():
        station_gate_report["status"] = "FAIL"
        station_gate_report["error"] = f"Station release gate manifest not found: {gate_manifest_path}"
        overall_rc = 1
    else:
        manifest = json.loads(gate_manifest_path.read_text(encoding="utf-8"))
        checked = []
        violations = []
        suite_defs = manifest.get("suites") or {}
        for sname in order:
            sdef = suite_defs.get(sname)
            if not isinstance(sdef, dict):
                continue
            req_list = list(sdef.get("required_tests") or [])
            if release_flavor == "full":
                req_list.extend(sdef.get("full_only_required_tests") or [])
            observed = outcomes_by_suite.get(sname) or {}
            for tid in req_list:
                entry = observed.get(tid)
                if entry is None:
                    # Also check suffix match for direct-script unittest IDs (e.g. dual_pool)
                    alt = next((v for k, v in observed.items() if k.endswith("." + tid) or tid.endswith("." + k)), None)
                    entry = alt
                if entry is None:
                    violations.append({"suite": sname, "test_id": tid, "status": "not_executed", "reason": "required station test did not run"})
                elif entry.get("status") != "ok":
                    violations.append({
                        "suite": sname,
                        "test_id": tid,
                        "status": entry.get("status"),
                        "reason": entry.get("reason", ""),
                    })
                else:
                    checked.append({"suite": sname, "test_id": tid, "status": "ok"})
        station_gate_report["required_checked"] = len(checked) + len(violations)
        station_gate_report["required_passed"] = len(checked)
        station_gate_report["violations"] = violations
        station_gate_report["status"] = "PASS" if not violations else "FAIL"
        if violations:
            overall_rc = 1

if failed_names:
    overall_rc = 1

doc = {
    "status": "PASS" if overall_rc == 0 else "FAIL",
    "exit_code": overall_rc,
    "failed_suites": failed_names,
    "totals": totals,
    "station_release_gate": station_gate_report,
    "suites": suites,
}
(log_dir / "summary.json").write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
if station_gate_enabled:
    print(
        f"=== STATION_RELEASE_GATE status={station_gate_report.get('status')} "
        f"flavor={station_gate_report.get('release_flavor')} "
        f"required_passed={station_gate_report.get('required_passed', 0)}/"
        f"{station_gate_report.get('required_checked', 0)} "
        f"violations={len(station_gate_report.get('violations', []))}"
    )
    for v in station_gate_report.get("violations", []):
        print(f"    GATE_VIOLATION [{v['suite']}] {v['test_id']}: {v['status']} ({v.get('reason', '')})")
print(
    f"=== TOTAL status={doc['status']} exit={overall_rc} ran={totals['ran']} "
    f"passed={totals['passed']} failed={totals['failed']} errors={totals['errors']} "
    f"skipped={totals['skipped']} env_unexecuted={totals['env_unexecuted']} "
    f"failed_suites={failed_names}"
)
sys.exit(overall_rc)
PY
final_rc=$?
exit "$final_rc"
