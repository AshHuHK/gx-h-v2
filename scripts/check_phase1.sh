#!/usr/bin/env bash
# Isolated CPU control plane and official app-server local fixtures. Every failed
# gate stays visible. No attempt to open an account or update a deployed state.
set -euo pipefail
umask 077
root="$(cd "$(dirname "$0")/.." && pwd -P)"
cd "$root"
out="${1:?Supply a NEW directory for test logs}"
mkdir "$out"
out="$(cd "$out" && pwd -P)"
scratch="$(mktemp -d /tmp/gx-phase1.XXXXXXXX)"
trap 'rm -rf -- "$scratch"' EXIT
export HOME="$scratch" CODEX_HOME="$scratch/codex" XDG_CACHE_HOME="$scratch/.cache"
mkdir "$CODEX_HOME"
while read -r key; do
    case "$key" in
        GX_*|OPENAI_*|KIMI_*|MOONSHOT_*|CODEX_API_KEY) unset "$key";;
    esac
done < <(compgen -e)
export PATH="$root/.venv/bin:$PATH" PYTHONPATH="$root:$root/gx-h:$root/gx-h/tests"
export PYTHONDONTWRITEBYTECODE=1
test -x "$root/.venv/bin/python"
fail=0
run_check() {
    local name="$1" status=0
    shift
    "$@" >"$out/$name.log" 2>&1 || status=$?
    printf '%s\t%d\n' "$name" "$status" | tee -a "$out/status.tsv"
    if (( status )); then fail=1; fi
}
# Keep each group usable independently during development.
case "${2:-all}" in
    all|methods|native|grid|outcomes) ;;
    *) echo "choose all, methods, native, grid or outcomes" >&2; exit 2;;
esac
if [[ ${2:-all} == all || ${2:-} == methods ]]; then
    cd gx-h
    run_check changes python -B -m unittest -v tests.test_phase1_operations tests.test_phase1_projection \
        tests.test_phase1_diagnostics tests.test_phase1_verifier tests.test_phase1_receipt_conflicts \
        tests.test_phase1_owner tests.test_phase1_router tests.test_phase1_pools \
        tests.test_phase15_method_entry tests.test_phase15_handoff_edges tests.test_phase1_receipt_sources \
        tests.test_phase15_legacy_diagnostics tests.test_phase15_cold_goal tests.test_phase16_rewire \
        tests.test_phase17_observation_contract tests.test_phase17_equivalence \
        tests.test_phase17_observation_parameters tests.test_phase17_observation_sources \
        tests.test_phase17_observation_module tests.test_scientific_units tests.test_v621_named_outputs \
        tests.test_phase17_observation_late tests.test_phase17_observation_cancel \
        tests.test_phase17_observation_audit tests.test_snapshot_integrity_and_reevaluation \
        tests.test_v62b_goal_brief tests.test_guidance_delivery_attempts tests.test_track23_deciding_guidance \
        tests.test_track24_autonomous_guidance tests.test_source_decision_receipts
    run_check bindings python -B -m unittest -v tests.test_v6_named_ports tests.test_v6_decisions \
        tests.test_v6_jobs tests.test_v6_prospective_jobs tests.test_v6_operator_recovery \
        tests.test_v62_graph tests.test_science_input_resolution tests.test_science_input_edges \
        tests.test_slice_member_origins tests.test_slice_selection_receipts \
        tests.test_consensus_reader_representation tests.test_p0_publication_receipts
    cd "$root"
fi
if [[ ${2:-all} == all || ${2:-} == methods || ${2:-} == outcomes ]]; then
    cd gx-h
    # Noninteractive Bash backgrounds can inherit SIG_IGN. Give the CLI
    # signal tests the same disposition they have in an interactive launch.
    run_check outcomes env --default-signal=INT python -B -m unittest -v tests.test_v611_prerequisites tests.test_v61_schema \
        tests.test_v62_outputs tests.test_v31_response_attribution tests.test_v31_terminal_products \
        tests.test_v6_native tests.test_local_job tests.test_science_capability_views \
        tests.test_grid_job_recovery tests.test_v31_interrupted_meter tests.test_v21_workspace_queue \
        tests.test_p2a_idle
    cd "$root"
fi
if [[ ${2:-all} == all || ${2:-} == native ]]; then
    run_check candidate bash scripts/check_codex_candidate.sh
    run_check management python -B scripts/check_native_management.py
    for seat in lead module; do
        run_check "revision-$seat" python -B scripts/probe_codex_pools.py --revision "$seat"
    done
    for i in 1 2 3 4 5; do
        run_check "named-$i" python -B scripts/probe_codex_pools.py --named
    done
fi
if [[ ${2:-all} == all || ${2:-} == grid ]]; then
    for scenario in normal interrupt; do
        args=()
        if [[ "$scenario" == interrupt ]]; then args+=(--interrupt-worker); fi
        run_check "grid-$scenario" python -B acceptance/e2e_grid.py --output "$out/grid-$scenario" \
            --timeout 120 "${args[@]}"
        run_check "audit-$scenario" python -B acceptance/check_grid_recovery.py --output "$out/grid-$scenario"
    done
fi
exit "$fail"
