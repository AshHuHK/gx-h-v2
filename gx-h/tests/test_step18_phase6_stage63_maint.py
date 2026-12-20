"""Step 18 Phase 6 Stage 6.3 (10% Maintenance Trio — 0 B gx_core):
1. Shared read-only `verify-catalog` 4-field assertion (rc=0, ok=true, problems=[],
   static_catalog_index='valid') + corrupted-index failing control (upgrading Family A a21ebaa8 5 tests).
2. Cross-module behavior test for `v6_jobs.py:1297-1306` <-> `consensus_inputs.py:76-90`
   (positive valid publication + missing-pin / wrong-consumer / tampered-sha256 / mismatched-source rejections).
3. Stage 6.3 0 B gx_core guardrail, cumulative <= +80 net LOC, AST multiset gate, and 0 .pyc check.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

HARNESS_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = HARNESS_ROOT.parent
for _p in (str(HARNESS_ROOT), str(REPO_ROOT), str(HARNESS_ROOT / "gx_libs")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from gx_core.artifacts.service import ArtifactService
from gx_core.domain import ids
from gx_core.errors import SchemaInvalid
from gx_core.p0 import consensus_inputs, schema as p0_schema, science
from gx_core.persistence import records, store
from gx_core import budgets
from tests.test_step18_phase6_stage61 import (
    PHASE5_FINAL_COMMIT,
    new_ast_import_violations,
    scan_gx_core_import_multiset,
)

STAGE62_COMMIT = "c9ab66f4920ec2bb28cefda43e89edb3b94a7874"


def run_readonly_verify_catalog(harness_root: Path, *, config_dir: Path | None = None) -> tuple[int, dict]:
    """Run read-only `gx_core.p0.cli plugin verify-catalog` (never writes index) and parse JSON report."""
    env = {
        **os.environ,
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONPATH": str(harness_root),
    }
    if config_dir is not None:
        env["GX_CONFIG_DIR"] = str(config_dir)
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "gx_core.p0.cli", "plugin", "verify-catalog"],
        cwd=str(harness_root),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    payload = json.loads(proc.stdout) if proc.stdout.strip().startswith("{") else {"raw_stdout": proc.stdout, "raw_stderr": proc.stderr}
    return proc.returncode, payload


def assert_readonly_verify_catalog_valid(tc: unittest.TestCase, harness_root: Path) -> dict:
    """Family A 4-field read-only assertion: rc==0, ok==True, problems==[], static_catalog_index=='valid'."""
    rc, doc = run_readonly_verify_catalog(harness_root)
    tc.assertEqual(rc, 0, f"verify-catalog exited {rc}: {doc}")
    tc.assertIs(doc.get("ok"), True, doc)
    tc.assertEqual(doc.get("problems"), [], doc)
    tc.assertEqual((doc.get("checked") or {}).get("static_catalog_index"), "valid", doc)
    return doc


class Step18Phase6Stage63MaintTests(unittest.TestCase):
    def test_01_verify_catalog_four_field_and_corrupted_index_failing_control(self):
        """Read-only verify-catalog 4-field check PASSES on real repo and FAILS loudly on corrupted static_catalog_index.json."""
        doc = assert_readonly_verify_catalog_valid(self, HARNESS_ROOT)
        self.assertGreaterEqual(doc["checked"]["active_packages"], 133)

        # Positive failing control: corrupt static_catalog_index.json in an isolated temp harness copy -> MUST fail!
        with tempfile.TemporaryDirectory(prefix="gx_corrupt_idx_") as td:
            iso_h = Path(td) / "gx-h"
            iso_h.mkdir()
            shutil.copytree(HARNESS_ROOT / "gx_core", iso_h / "gx_core", ignore=shutil.ignore_patterns("__pycache__"))
            for sub in ("gx_libs", "plugins", "contracts", "adapters"):
                src = HARNESS_ROOT / sub
                if src.exists():
                    (iso_h / sub).symlink_to(src, target_is_directory=True)
            shutil.copytree(HARNESS_ROOT / "config", iso_h / "config", ignore=shutil.ignore_patterns(".plugin-install.lock"))
            idx_path = iso_h / "config/static_catalog_index.json"
            idx_doc = json.loads(idx_path.read_text(encoding="utf-8"))
            # Tamper active_methods list by dropping one entry -> index no longer matches installed plugins!
            self.assertTrue(idx_doc.get("active_methods"))
            idx_doc["active_methods"] = idx_doc["active_methods"][1:]
            idx_path.write_text(json.dumps(idx_doc, indent=2) + "\n", encoding="utf-8")

            rc_bad, doc_bad = run_readonly_verify_catalog(iso_h)
            self.assertNotEqual(rc_bad, 0, f"Corrupted static_catalog_index MUST fail verify-catalog: {doc_bad}")
            self.assertIs(doc_bad.get("ok"), False, doc_bad)
            self.assertTrue(doc_bad.get("problems"), doc_bad)
            self.assertNotEqual((doc_bad.get("checked") or {}).get("static_catalog_index"), "valid", doc_bad)

    def test_02_v6_jobs_consensus_inputs_cross_module_contract(self):
        """Cross-module behavior test for v6_jobs.py:1297-1306 <-> consensus_inputs.py:76-90."""
        with tempfile.TemporaryDirectory(prefix="gx_s63_consensus_") as td:
            db_path = Path(td) / "gx.db"
            conn = store.open_store(db_path)
            try:
                p0_schema.install(conn)
                actor = "test-maint"
                budget_ref = budgets.create_root(conn, run_id=None, actor=actor)
                with store.transaction(conn) as tx:
                    run_id = records.create_run(tx, objective="consensus view contract test", project_ref="maint", actor=actor, budget_ref=budget_ref)

                # Publish an immutable parent cohort artifact with candidates whose candidate_view enriches rows
                parent_doc = {
                    "schema": "gx.candidate_cohort/4",
                    "candidates": [
                        {"candidate_id": "cand_01", "sequence": "ACDEFGHIK", "raw_measurements": {"chemical_identity_confirmed_flag": 1}},
                    ],
                }
                parent_ref = science._publish(
                    conn, run_id, "worker-inputs", "candidate_cohort", parent_doc,
                    schema_ref="gx.candidate_cohort/4",
                )
                cap = "eval-macrocycle-orthogonal-consensus@7"
                bound = {"cohort": parent_ref}
                view_pins: dict[str, dict] = {}
                contract = {"input_views": {"cohort": consensus_inputs.ADAPTER}}

                # Run bind_cohorts (v6_jobs.py:1297)
                delivered = consensus_inputs.bind_cohorts(
                    conn, run_id, cap, bound, projections=view_pins, contract=contract,
                )
                self.assertIn("cohort", delivered)
                self.assertNotEqual(delivered["cohort"], parent_ref, "Expected bind_cohorts to publish a derived consensus_input_view")
                self.assertIn("cohort", view_pins)

                # 1) Positive: exact v6_jobs.py:1298-1305 loop PASSES confirmed_view!
                def verify_v6_jobs_gate(b_map, d_map, pins_map):
                    for role in b_map.keys() | d_map.keys() | pins_map.keys():
                        source, target = b_map.get(role), d_map.get(role)
                        if (role in pins_map or source != target) and not consensus_inputs.confirmed_view(
                            conn, run_id, cap, source, target, pins_map.get(role)
                        ):
                            raise SchemaInvalid("Consumer input view lacks a matching publication", details={
                                "reason": "platform_slot_binding_mismatch", "capability": cap, "role": role,
                                "stage": "consumer_view", "source_ref": source, "bound_artifact_ref": target,
                            })

                verify_v6_jobs_gate(bound, delivered, view_pins)
                self.assertTrue(
                    consensus_inputs.confirmed_view(conn, run_id, cap, parent_ref, delivered["cohort"], view_pins["cohort"])
                )

                # 2) Negative controls: every single mismatch MUST fail confirmed_view & raise platform_slot_binding_mismatch!
                pin_ok = dict(view_pins["cohort"])
                bad_cases = [
                    ("missing_pin", bound, delivered, {}),
                    ("wrong_adapter", bound, delivered, {"cohort": {**pin_ok, "adapter": "forged/1"}}),
                    ("tampered_view_sha", bound, delivered, {"cohort": {**pin_ok, "sha256": "0" * 64}}),
                    ("tampered_source_sha", bound, delivered, {"cohort": {**pin_ok, "source_sha256": "f" * 64}}),
                    ("tampered_slice_sha", bound, delivered, {"cohort": {**pin_ok, "slice_sha256": "a" * 64}}),
                ]
                for label, b_m, d_m, p_m in bad_cases:
                    with self.subTest(case=label):
                        with self.assertRaises(SchemaInvalid) as cm:
                            verify_v6_jobs_gate(b_m, d_m, p_m)
                        self.assertEqual(cm.exception.details.get("reason"), "platform_slot_binding_mismatch")
                        self.assertEqual(cm.exception.details.get("stage"), "consumer_view")

                # 3) Negative control: wrong consumer capability MUST fail confirmed_view!
                self.assertFalse(
                    consensus_inputs.confirmed_view(conn, run_id, "other-consumer@1", parent_ref, delivered["cohort"], pin_ok)
                )
            finally:
                conn.close()

    def test_03_stage63_zero_core_delta_and_guardrails(self):
        """Stage 6.3 maint commit (f8beb3af) added 0 B to gx-h/gx_core vs Stage 6.2; cumulative <= +80; AST multiset gate clean."""
        diff_63 = subprocess.check_output(
            ["git", "-C", str(REPO_ROOT), "diff", STAGE62_COMMIT, "f8beb3afeaab48bc805391ce25fa2492d150d84d", "--", "gx-h/gx_core"], text=True
        )
        self.assertEqual(diff_63, "", f"Stage 6.3 maint commit MUST NOT modify gx_core:\n{diff_63[:400]}")
        numstat = subprocess.check_output(
            ["git", "-C", str(REPO_ROOT), "diff", "--numstat", f"{PHASE5_FINAL_COMMIT}..1ab28c57306f568e916d9afaf770d4bee55710ac", "--", "gx-h/gx_core"], text=True
        )
        added = deleted = 0
        for line in numstat.splitlines():
            parts = line.split("\t")
            if len(parts) >= 3 and parts[0].isdigit() and parts[1].isdigit():
                added += int(parts[0])
                deleted += int(parts[1])
        self.assertLessEqual(added - deleted, 80)
        _, observed, _ = scan_gx_core_import_multiset(HARNESS_ROOT / "gx_core")
        self.assertEqual(new_ast_import_violations(observed), {})
        self.assertEqual(list((HARNESS_ROOT / "plugins").rglob("*.pyc")), [])


if __name__ == "__main__":
    unittest.main()
