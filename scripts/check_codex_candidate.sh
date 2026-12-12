#!/usr/bin/env bash
# Local conformance checks in disposable homes. No inference on a real account.
set -euo pipefail
umask 077
repo="$(cd "$(dirname "$0")/.." && pwd -P)"
cd "$repo"
scratch="$(mktemp -d /tmp/gx-host-check.XXXXXXXX)"
trap 'rm -rf -- "$scratch"' EXIT
export HOME="$scratch" CODEX_HOME="$scratch/codex" XDG_CACHE_HOME="$scratch/.cache"
mkdir -p "$CODEX_HOME"
# Scrub inherited account / deployment state. Preserve all network policy settings.
while read -r key; do
    case "$key" in
        GX_*|OPENAI_*|CODEX_API_KEY|MOONSHOT_API_KEY|KIMI_API_KEY|KIMI_API_BASE) unset "$key" ;;
    esac
done < <(compgen -e)
export PATH="$repo/.venv/bin:$PATH" PYTHONPATH="$repo:$repo/gx-h:$repo/gx-h/tests"
export PYTHONDONTWRITEBYTECODE=1
test -x "$repo/.venv/bin/python"
python -B scripts/render_codex_pin.py --check
python -B scripts/probe_codex_pools.py
python -B gx-h/tests/runtime_paged_history.py
cd gx-h
python -B -m unittest \
    tests.test_app_server_client \
    tests.test_p0_roots \
    tests.test_p0_deployment \
    tests.test_dual_pool_mode_a \
    tests.test_native_pool_isolation \
    tests.test_legacy_pool_receipts \
    tests.test_native_block_attribution \
    tests.test_native_crash_receipts \
    tests.test_native_facades \
    tests.test_native_named_receipt \
    tests.test_native_observation_identity \
    tests.test_native_router \
    tests.test_native_spawn \
    tests.test_native_team_subjects \
    tests.test_p0_context_acknowledgments \
    tests.test_p0_provider_refresh \
    tests.test_p0_root_delivery \
    tests.test_v61_native_contract \
    tests.test_v6_native \
    tests.test_p0_meter_recovery \
    tests.test_v21_activity \
    tests.test_v2_rollback
