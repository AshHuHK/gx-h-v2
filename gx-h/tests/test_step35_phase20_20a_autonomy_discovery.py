"""Phase 20 Batch 20A regression & verification suite (GX Step 35).

Covers every converged 20A engineering deliverable:
  1. Locked scipy==1.13.1 runtime identity, BLAS thread caps, missing-package diagnostics,
     and transform_runtime delivery across Run Lead, Module Lead, and native subagents.
  2. Immediate same-task & module self-reuse via gx_python_transform, Counterexample A
     safe rebinding (declared roles, pure same-type swap guard, explicit slot_0/slot_1
     mapping, honest positional_unverified labeling), and fast-path retraction re-check.
  3. Blueprint big-module discovery: allowlist/wildcard input_roles alignment with
     v62b_handoff, pre-compression relevance ranking (exact ID > verified gap_fit > broad
     alias, zero guaranteed quota), sort-before-cap in v62_lead._cap_module_catalog, and
     M5 Merge #1 shared v62_catalog.catalog_module_row equivalence.
  4. Removal of v62_modules ad_hoc-only same-turn derived handoff special case with full
     consumer-by-consumer closure checks (consultation, narrow input_roles, retraction).
  5. Versioned org.gx.research-survey@1.2.0 declarations allowing medium + deep access
     to hypothesis_space@2 & offline_literature_mechanism@2 with 100% legacy @1 compat.
  6. S1 (SABIO-RK / Yeast S288C+UniProt+Rhea) and S2 (PCNA + local JATS full-text)
     real biological metadata & disjoint source-level holdout verification.
"""
from __future__ import annotations

from contextlib import closing
import gzip
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from acceptance.v621 import test_claim_publication as publication
from acceptance.v62a.interleavings_fixture import draft
from gx_core import config
from gx_core.artifacts import ArtifactService
from gx_core.capabilities import shipped
from gx_core.errors import IdempotencyConflict, SchemaInvalid, ScopeDenied
from gx_core.p0 import (
    capability_summary,
    capability_views,
    catalog_index,
    harness_policy,
    python_transform,
    v62_catalog,
    v62_lead,
    v62_modules,
    v62_native,
    v62_sources,
    v621_policy,
    v6_goal,
)
from gx_core.persistence import store
from tests.test_science_claim_recovery import ClaimStudy, DIFFERENCES


class Phase20Batch20ATests(ClaimStudy):
    opening_observation = True

    def test_01_scipy_runtime_identity_missing_pkg_diag_and_all_seat_hints(self):
        env_id = python_transform.runtime_environment_identity()
        self.assertEqual(len(env_id["lock_sha256"]), 64)
        self.assertIn("numpy", env_id["packages"])
        self.assertIn("scipy", env_id["packages"])
        self.assertIn("scipy", env_id["package_digests"])

        # 1) Execute real scipy.stats + scipy.optimize.minimize(Nelder-Mead) inside isolated transform
        scipy_code = (
            "import json, os\n"
            "from pathlib import Path\n"
            "from scipy import stats, optimize\n"
            "u = stats.mannwhitneyu([1.0, 2.0, 3.0, 4.0], [10.0, 11.0, 12.0, 13.0], alternative='two-sided')\n"
            "res = optimize.minimize(lambda x: (x[0] - 2.5)**2 + (x[1] + 1.25)**2, [0.0, 0.0], method='Nelder-Mead')\n"
            "out = {\n"
            "  'pvalue': float(u.pvalue),\n"
            "  'x': [round(float(v), 4) for v in res.x],\n"
            "  'omp': os.environ.get('OMP_NUM_THREADS'),\n"
            "  'openblas': os.environ.get('OPENBLAS_NUM_THREADS'),\n"
            "}\n"
            "Path(OUTPUT_PATH).write_text(json.dumps(out), encoding='utf-8')\n"
        )
        res = self.call(
            "gx_python_transform",
            {"inputs": [self.source], "code": scipy_code, "output_filename": "scipy_opt.json", "operation_key": "scipy-1"},
            "run-scipy",
        )
        self.assertEqual(res["runtime_env_sha256"], env_id["lock_sha256"])
        body = self.s.read_json_artifact(self.lead, res["artifact_ref"], "read-scipy")
        self.assertLess(body["pvalue"], 0.05)
        self.assertAlmostEqual(body["x"][0], 2.5, places=2)
        self.assertAlmostEqual(body["x"][1], -1.25, places=2)
        self.assertEqual(body["omp"], "1")
        self.assertEqual(body["openblas"], "1")

        prov = json.loads(
            self.db.execute("SELECT provenance_json FROM artifacts WHERE artifact_ref=?", (res["artifact_ref"],)).fetchone()[0]
        )
        self.assertEqual(prov["runtime_env_sha256"], env_id["lock_sha256"])
        self.assertEqual(prov["runtime_python"], env_id["python"])

        # Idempotent match under same runtime_env_sha256 returns same artifact
        hit = self.call(
            "gx_python_transform",
            {"inputs": [self.source], "code": scipy_code, "output_filename": "scipy_opt.json", "operation_key": "scipy-1"},
            "run-scipy-retry",
        )
        self.assertTrue(hit["reused"])
        self.assertEqual(hit["artifact_ref"], res["artifact_ref"])

        # Legacy row (without runtime_env_sha256 in provenance) remains readable/matchable
        legacy_prov = {k: v for k, v in prov.items() if k != "runtime_env_sha256"}
        self.db.execute("UPDATE artifacts SET provenance_json=? WHERE artifact_ref=?", (json.dumps(legacy_prov), res["artifact_ref"]))
        hit_legacy = self.call(
            "gx_python_transform",
            {"inputs": [self.source], "code": scipy_code, "output_filename": "scipy_opt.json", "operation_key": "scipy-1"},
            "run-scipy-legacy",
        )
        self.assertEqual(hit_legacy["artifact_ref"], res["artifact_ref"])

        # Mismatched runtime_env_sha256 on new row triggers IdempotencyConflict
        bad_env_prov = {**prov, "runtime_env_sha256": "0" * 64}
        self.db.execute("UPDATE artifacts SET provenance_json=? WHERE artifact_ref=?", (json.dumps(bad_env_prov), res["artifact_ref"]))
        with self.assertRaises(IdempotencyConflict):
            self.call(
                "gx_python_transform",
                {"inputs": [self.source], "code": scipy_code, "output_filename": "scipy_opt.json", "operation_key": "scipy-1"},
                "run-scipy-env-drift",
            )
        # Restore provenance
        self.db.execute("UPDATE artifacts SET provenance_json=? WHERE artifact_ref=?", (json.dumps(prov), res["artifact_ref"]))

        # 2) Inline missing-package diagnostic returns missing_module + available_packages
        with self.assertRaises(SchemaInvalid) as missing_cm:
            self.call(
                "gx_python_transform",
                {"inputs": [self.source], "code": "import definitely_missing_pkg_xyz\n", "output_filename": "bad.json"},
                "missing-pkg",
            )
        self.assertEqual(missing_cm.exception.details.get("missing_module"), "definitely_missing_pkg_xyz")
        self.assertIn("scipy", missing_cm.exception.details.get("available_packages", {}))
        self.assertIn("available offline packages", str(missing_cm.exception))

        # 3) Run Lead empty gx_task_context includes transform_runtime with scipy
        ctx_lead = self.call("gx_task_context", {}, "ctx-lead-rt")
        self.assertIn("transform_runtime", ctx_lead)
        self.assertIn("scipy", ctx_lead["transform_runtime"]["probed_packages"])
        self.assertEqual(ctx_lead["transform_runtime"]["runtime_env_sha256"], env_id["lock_sha256"])

    def test_02_same_task_and_module_self_reuse_counterexample_a_and_fastpath_retraction(self):
        # Add a second same-type JSON observation so we have two same-type inputs [A, B]
        orig1 = self.transform()
        ref1 = orig1["artifact_ref"]
        self.s.read_json_artifact(self.lead, ref1, "read-orig1")
        # 1) Same-task immediate reuse by Run Lead BEFORE task acceptance
        imm = self.call(
            "gx_python_transform",
            {"inputs": [self.source], "reuse_code_from": ref1, "output_filename": "imm.json", "operation_key": "imm-op"},
            "same-task-imm",
        )
        self.assertEqual(imm["reuse_code_from"], ref1)
        self.assertEqual(imm["input_binding_mode"], "exact_same_inputs")
        self.assertEqual(imm["script_sha256"], orig1["script_sha256"])

        # Advance to get a second same-type observation `obs2`
        self.call("gx_decide_revision", {"decision": draft(evidence=[self.source, ref1])}, "accept-t1")
        cli = publication.ClaimPublication()
        cli.gx, cli.folder = self.s, self.work
        obs2 = cli.observe("obs2", {"readings": [10, 12, 15]}, data=[])
        self.next_lead()
        self.s.read_json_artifact(self.lead, obs2, "read-obs2")

        # 2) Counterexample A: unnamed 2-table diff script
        diff_code = (
            "import json\nfrom pathlib import Path\n"
            "a = json.loads(Path(INPUTS[0]['path']).read_text())['readings']\n"
            "b = json.loads(Path(INPUTS[1]['path']).read_text())['readings']\n"
            "Path(OUTPUT_PATH).write_text(json.dumps({'diff0': a[0] - b[0]}))\n"
        )
        pair_orig = self.call(
            "gx_python_transform",
            {"inputs": [self.source, obs2], "code": diff_code, "output_filename": "pair.json"},
            "pair-orig",
        )
        pair_ref = pair_orig["artifact_ref"]
        self.assertEqual(self.s.read_json_artifact(self.lead, pair_ref, "read-pair")["diff0"], 1 - 10)

        # (a) Pure same-type swap [obs2, self.source] WITHOUT input_roles is REFUSED!
        with self.assertRaises(SchemaInvalid) as swap_cm:
            self.call(
                "gx_python_transform",
                {"inputs": [obs2, self.source], "reuse_code_from": pair_ref, "output_filename": "swap_bad.json"},
                "pair-swap-bad",
            )
        self.assertEqual(swap_cm.exception.details.get("reason"), "ambiguous_reuse_input_binding")
        self.assertEqual(len(swap_cm.exception.details.get("original_slots", ())), 2)

        # (b) Explicit slot_0/slot_1 mapping succeeds and canonically orders [obs2, self.source], without leaking slot_0 into INPUT_BY_ROLE
        role_probe_code = (
            "import json\nfrom pathlib import Path\n"
            "a = json.loads(Path(INPUTS[0]['path']).read_text())['readings']\n"
            "b = json.loads(Path(INPUTS[1]['path']).read_text())['readings']\n"
            "Path(OUTPUT_PATH).write_text(json.dumps({'diff0': a[0] - b[0], 'roles': sorted(INPUT_BY_ROLE.keys())}))\n"
        )
        rp_orig = self.call(
            "gx_python_transform",
            {"inputs": [self.source, obs2], "code": role_probe_code, "output_filename": "rp.json"},
            "rp-orig",
        )
        rp_swap = self.call(
            "gx_python_transform",
            {
                "inputs": [self.source, obs2],
                "input_roles": {"slot_0": obs2, "slot_1": self.source},
                "reuse_code_from": rp_orig["artifact_ref"],
                "output_filename": "rp_swap.json",
            },
            "rp-swap-ok",
        )
        self.assertEqual(rp_swap["input_binding_mode"], "explicit_slot_mapping")
        self.assertEqual(rp_swap["parent_artifact_refs"], [obs2, self.source])
        rp_body = self.s.read_json_artifact(self.lead, rp_swap["artifact_ref"], "read-rp-swap")
        self.assertEqual(rp_body["diff0"], 10 - 1)
        self.assertEqual(rp_body["roles"], [])

        # (c) Named-role original reorders canonically regardless of `inputs` order & rejects missing roles
        named_code = (
            "import json\nfrom pathlib import Path\n"
            "base = json.loads(Path(INPUT_PATH_BY_ROLE['baseline']).read_text())['readings']\n"
            "cand = json.loads(Path(INPUT_PATH_BY_ROLE['candidate']).read_text())['readings']\n"
            "Path(OUTPUT_PATH).write_text(json.dumps({'delta0': cand[0] - base[0]}))\n"
        )
        named_orig = self.call(
            "gx_python_transform",
            {
                "inputs": [self.source, obs2],
                "input_roles": {"baseline": self.source, "candidate": obs2},
                "code": named_code,
                "output_filename": "named.json",
            },
            "named-orig",
        )
        with self.assertRaises(SchemaInvalid) as missing_role_cm:
            self.call(
                "gx_python_transform",
                {"inputs": [obs2, self.source], "reuse_code_from": named_orig["artifact_ref"], "output_filename": "named_miss.json"},
                "named-miss",
            )
        self.assertEqual(missing_role_cm.exception.details.get("reason"), "missing_declared_input_roles")

        named_ok = self.call(
            "gx_python_transform",
            {
                "inputs": [self.source, obs2],
                "input_roles": {"baseline": obs2, "candidate": self.source},
                "reuse_code_from": named_orig["artifact_ref"],
                "output_filename": "named_ok.json",
            },
            "named-ok",
        )
        self.assertEqual(named_ok["input_binding_mode"], "declared_roles")
        self.assertEqual(named_ok["parent_artifact_refs"], [obs2, self.source])
        self.assertEqual(self.s.read_json_artifact(self.lead, named_ok["artifact_ref"], "read-named-ok")["delta0"], 1 - 10)

        # (d) New same-type pair without roles keeps legacy positional compatibility and labels positional_unverified
        self.s.read_json_artifact(self.lead, rp_orig["artifact_ref"], "read-rp-orig")
        self.call("gx_decide_revision", {"decision": draft(evidence=[self.source, obs2, pair_ref])}, "accept-t2")
        obs3 = cli.observe("obs3", {"readings": [20, 22, 24]}, data=[])
        self.next_lead()
        self.s.read_json_artifact(self.lead, obs3, "read-obs3")
        pos_new = self.call(
            "gx_python_transform",
            {"inputs": [obs3, obs2], "reuse_code_from": pair_ref, "output_filename": "pos_new.json", "operation_key": "pos-retract-test"},
            "pos-new",
        )
        self.assertEqual(pos_new["input_binding_mode"], "positional_unverified")
        self.assertEqual(self.s.read_json_artifact(self.lead, pos_new["artifact_ref"], "read-pos-new")["diff0"], 20 - 10)

        # 3) Fast-path retraction check on _match_idempotent & check_live_receipt
        assets = ArtifactService(self.db)
        raw = assets.read_bytes(self.source)
        with store.transaction(self.db):
            v62_sources.persist_index(
                self.db, self.run_id, self.source, assets.describe(self.source)["sha256"],
                "series.json", "text", len(raw), {}, v62_sources.document_index(raw, "text"),
            )
            sid, = self.db.execute("SELECT source_id FROM sources WHERE blob_artifact_ref=?", (self.source,)).fetchone()
            store.transition(self.db, machine="source", subject_id=sid, to_state="RETRACTED", actor="observer")
        # Retracted parent of pair_ref must now block BOTH idempotent hit and cached receipt check!
        with self.assertRaises(ScopeDenied):
            self.call(
                "gx_python_transform",
                {"inputs": [obs3, obs2], "reuse_code_from": pair_ref, "output_filename": "pos_new.json", "operation_key": "pos-retract-test"},
                "pos-new-retracted",
            )
        with self.assertRaises(ScopeDenied):
            python_transform.check_live_receipt(self.db, self.run_id, "gx_python_transform", pos_new, recipient=self.lead.thread)


class Phase20Batch20ADiscoveryAndCatalogTests(unittest.TestCase):
    def test_03_module_discovery_allowlist_ranking_sort_before_cap_and_m5_merge(self):
        # 1) Module input_roles allowlist & wildcard semantics aligned with v62b_handoff
        lit_mod = {
            "reference": "offline_literature_mechanism@2",
            "kind": "module",
            "status": "available",
            "input_roles": ["literature", "source", "test_fixture", "source_evidence", "source_review"],
            "focuses": ["literature", "mechanism"],
            "purpose": "Trace proposed mechanisms, competing explanations and gaps to passages.",
            "cost_class": "local_read",
            "readonly": True,
        }
        hyp_mod = {
            "reference": "hypothesis_space@2",
            "kind": "module",
            "status": "available",
            "input_roles": ["module_report", "observation", "analysis"],
            "published_inputs_only": True,
            "focuses": ["hypothesis"],
            "purpose": "Build falsifiable alternatives and identify discriminating measurements.",
            "cost_class": "local_read",
            "readonly": True,
        }
        wild_mod = {
            "reference": "discriminating_experiment@1",
            "kind": "module",
            "status": "available",
            "input_roles": ["*"],
            "focuses": ["experiment", "discrimination"],
            "purpose": "Design and run discriminating experiments or model comparisons.",
            "cost_class": "local_cpu",
            "can_python_transform": True,
            "effective_method_count": 3,
        }
        lit_mat = capability_summary.normalize_visible_materials(
            {"materials": [{"artifact_ref": "gxa_lit1", "role": "literature", "name": "paper.xml", "published": True}]}
        )
        mfit_lit = capability_summary.evaluate_material_fit(lit_mod, lit_mat)
        self.assertEqual(mfit_lit["state"], "matched")
        self.assertEqual(mfit_lit["missing_slots"], [])
        self.assertEqual(mfit_lit["needs_binding_slots"], [])

        # Wildcard module on empty materials stays neutral (NOT missing!)
        mfit_wild_empty = capability_summary.evaluate_material_fit(wild_mod, [])
        self.assertEqual(mfit_wild_empty["state"], "matched")
        self.assertEqual(mfit_wild_empty["missing_slots"], [])

        # Unmatched allowlist emits a single needs_binding, NEVER N missing_required_role complaints
        mfit_lit_mismatch = capability_summary.evaluate_material_fit(
            lit_mod,
            capability_summary.normalize_visible_materials({"materials": [{"artifact_ref": "gxa_x", "role": "observation", "name": "obs.json"}]}),
        )
        self.assertEqual(mfit_lit_mismatch["state"], "needs_binding")
        self.assertEqual(len(mfit_lit_mismatch["needs_binding_slots"]), 1)
        self.assertEqual(mfit_lit_mismatch["missing_slots"], [])

        # published_inputs_only=True rejects unpublished-only material as needs_binding
        unpub_mat = capability_summary.normalize_visible_materials(
            {"materials": [{"artifact_ref": "gxa_o", "role": "observation", "name": "draft.json", "published": False}]}
        )
        mfit_hyp_unpub = capability_summary.evaluate_material_fit(hyp_mod, unpub_mat)
        self.assertEqual(mfit_hyp_unpub["state"], "needs_binding")

        # 2) Pre-compression ranking: exact ID (2) > active gap_fit (>0) > broad alias (1), zero guaranteed quota
        sig = capability_summary.extract_discovery_signals({
            "goal": "Compare protein sequences using fast alignment and resolve the competing mechanism in literature.",
            "research_intents": [{"question": "Resolve mechanism conflict", "research_roles": ["mechanism", "literature"]}],
            "materials": [{"artifact_ref": "gxa_lit1", "role": "literature", "name": "paper.xml", "published": True}],
        })
        broad_alias_method = {
            "reference": "generic-align@1",
            "kind": "method",
            "aliases": ["fast alignment"],
            "purpose": "Align protein sequences quickly.",
            "cost_class": "local_cpu",
            "status": "available",
        }
        exact_id_method = {
            "reference": "exact-named-tool@1",
            "kind": "method",
            "purpose": "Unrelated tool.",
            "cost_class": "local_cpu",
            "status": "available",
        }
        ranked = capability_summary.rank_discovery_candidates(
            [broad_alias_method, lit_mod], sig, lit_mat, ranking_mode="a2", routing_families={},
        )
        self.assertEqual(ranked[0]["row"]["reference"], "offline_literature_mechanism@2")
        # Exact ID mention still beats everything
        sig_exact = capability_summary.extract_discovery_signals({
            "goal": "Run exact-named-tool@1 and resolve mechanism in literature.",
            "research_intents": [{"question": "Resolve mechanism", "research_roles": ["mechanism"]}],
        })
        ranked_exact = capability_summary.rank_discovery_candidates(
            [lit_mod, exact_id_method], sig_exact, lit_mat, ranking_mode="a2", routing_families={},
        )
        self.assertEqual(ranked_exact[0]["row"]["reference"], "exact-named-tool@1")

        # Compact 1-line module card includes actionable py / methods / ro fields
        card_wild = capability_summary._build_compact_card(
            {"row": wild_mod, "material_fit": mfit_wild_empty},
            scope="run",
            bound_tools=frozenset({"gx_open_module"}),
            can_instantiate_recipe=False,
            current=True,
            scope_info=None,
            dep_state_by_key={},
            layout_mode="a3",
            ranking_mode="a2",
        )
        self.assertTrue(card_wild.get("py"))
        self.assertEqual(card_wild.get("methods"), 3)
        self.assertEqual(card_wild.get("entry"), "gx_open_module")
        card_lit = capability_summary._build_compact_card(
            {"row": lit_mod, "material_fit": mfit_lit},
            scope="run",
            bound_tools=frozenset({"gx_open_module"}),
            can_instantiate_recipe=False,
            current=True,
            scope_info=None,
            dep_state_by_key={},
            layout_mode="a3",
            ranking_mode="a2",
        )
        self.assertTrue(card_lit.get("ro"))
        self.assertNotIn("py", card_lit)

        # 3) Sort-before-cap in v62_lead._cap_module_catalog drops least-relevant tail, NOT registration tail
        mods_reg_order = [
            {"module_id": "data_inventory", "version": "3", "purpose": "Inventory local files.", "output": "module_report_bundle", "cost_class": "local_read", "focuses": ["inventory"]},
            {"module_id": "method_workflow_survey", "version": "2", "purpose": "Shortlist workflows.", "output": "module_report_bundle", "cost_class": "local_read", "focuses": ["workflow"]},
            {"module_id": "offline_literature_mechanism", "version": "2", "purpose": "Trace proposed mechanisms in literature.", "output": "module_report_bundle", "cost_class": "local_read", "focuses": ["literature", "mechanism"]},
        ]
        # Budget fits ONLY 1 module item (~170-210 bytes)
        one_cap = len(json.dumps(mods_reg_order[2], sort_keys=True, separators=(",", ":")).encode("utf-8")) + 20
        kept = v62_lead._cap_module_catalog(
            mods_reg_order, cs_bytes=0, cap_limit=one_cap,
            context_pkt={"goal": "Resolve competing mechanism passages in literature.", "research_intents": [{"question": "Check mechanism", "research_roles": ["literature", "mechanism"]}]},
        )
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0]["module_id"], "offline_literature_mechanism")

    def test_04_named_module_same_turn_handoff_parity_and_module_self_reuse(self):
        # Start a clean medium 6.2.4 study with formal modules (discriminating_experiment@1, investigation@1, offline_literature_mechanism@2)
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            obs_file = work / "obs.json"
            obs_file.write_text(json.dumps({"readings": [2, 5, 9]}), encoding="utf-8")
            obs2_file = work / "obs2.json"
            obs2_file.write_text(json.dumps({"readings": [10, 14, 19]}), encoding="utf-8")
            from acceptance.harness_refactor.modules.research_study import ResearchStudy
            from tests.scripted_read_transport import ConfirmedReads

            class ConfirmedResearchStudy(ConfirmedReads, ResearchStudy):
                pass

            spec = {
                "research_effort": "medium",
                "capabilities": [shipped.GRID],
                "input_files": [
                    {"role": "observation", "path": str(obs_file)},
                    {"role": "observation", "path": str(obs2_file)},
                ],
            }
            with ConfirmedResearchStudy(work / "study", spec_updates=spec) as study:
                lead = study.lead
                mats = study.brief(lead)["materials"]
                m1, m2 = mats[0]["artifact_ref"], mats[1]["artifact_ref"]

                # Verify M5 Merge #1: catalog_index(kind='module') returns enriched tools/py/readonly/input_roles
                qmods = study.call(lead, "gx_query_catalog", {"kind": "module", "limit": 20}, "q-mods")
                by_ref = {item["reference"]: item for item in qmods["items"]}
                self.assertIn("hypothesis_space@2", by_ref)
                self.assertIn("offline_literature_mechanism@2", by_ref)
                self.assertTrue(by_ref["investigation@1"].get("can_python_transform"))
                self.assertTrue(by_ref["offline_literature_mechanism@2"].get("readonly"))
                self.assertEqual(by_ref["investigation@1"].get("input_roles"), ["*"])

                # Lead creates a same-turn derived transform
                xf = study.call(
                    lead,
                    "gx_python_transform",
                    {"inputs": [m1], "code": DIFFERENCES, "output_filename": "lead_delta.json"},
                    "lead-xf",
                )
                xf_ref = xf["artifact_ref"]

                # 0) Sanity check: delegation_options capability narrowing stays enforced on named modules
                with self.assertRaises(ScopeDenied) as cap_cm:
                    study.call(
                        lead,
                        v62_native.OPEN,
                        {
                            "module_id": "investigation", "module_version": "1", "round": 1,
                            "focus": "Disallowed capability", "expected_delivery": "Report",
                            "input_refs": [m1, m2], "operation_key": "open-inv-badcap",
                            "capabilities": [shipped.GRID],
                            "sub_budget": {"api_calls": 6, "tokens": 12000, "worker_tasks": 2},
                        },
                        "open-inv-badcap",
                    )
                self.assertEqual(cap_cm.exception.details.get("reason"), "capability_exceeds_parent_grant")

                # 1) Named module (investigation@1) BEFORE full-body read -> derived_delivery_required (identical to ad_hoc!)
                with self.assertRaises(ScopeDenied) as nr_cm:
                    study.call(
                        lead,
                        v62_native.OPEN,
                        {
                            "module_id": "investigation", "module_version": "1", "round": 1,
                            "focus": "Investigate derived deltas", "expected_delivery": "Report",
                            "input_refs": [xf_ref, m1, m2], "operation_key": "open-inv-noread",
                            "capabilities": [],
                            "sub_budget": {"api_calls": 6, "tokens": 12000, "worker_tasks": 2},
                        },
                        "open-inv-noread",
                    )
                self.assertEqual(nr_cm.exception.details.get("reason"), "derived_delivery_required")

                # Confirm full-body read of xf_ref
                self.assertEqual(study.read_json_artifact(lead, xf_ref, "read-lead-xf")["deltas"], [3, 4])

                # 2) Negative closure check: consultation worker with same-turn transform STILL refused!
                with self.assertRaises(ScopeDenied):
                    study.call(
                        lead,
                        v62_native.OPEN,
                        {
                            "module_id": "ad_hoc", "module_version": "1", "round": 1,
                            "focus": "Consultation no bypass", "expected_delivery": "Report",
                            "input_refs": [xf_ref], "operation_key": "open-consult-bad",
                            "consultation_kind": "consultation",
                            "capabilities": [],
                            "tools": ["gx_read_artifact", "gx_submit_module_report"],
                            "sub_budget": {"api_calls": 4, "tokens": 6000, "worker_tasks": 1},
                        },
                        "open-consult-bad",
                    )

                # 3) Negative closure check: named module with narrow input_roles (offline_literature_mechanism@2) STILL refuses derived_transform!
                with self.assertRaises(ScopeDenied):
                    study.call(
                        lead,
                        v62_native.OPEN,
                        {
                            "module_id": "offline_literature_mechanism", "module_version": "2", "round": 1,
                            "focus": "Lit only", "expected_delivery": "Report",
                            "input_refs": [xf_ref], "operation_key": "open-lit-bad",
                            "capabilities": [],
                            "sub_budget": {"api_calls": 4, "tokens": 6000, "worker_tasks": 1},
                        },
                        "open-lit-bad",
                    )

                # 4) Positive parity check: qualified named module (investigation@1) AFTER full-body read SUCCEEDS!
                opened = study.call(
                    lead,
                    v62_native.OPEN,
                    {
                        "module_id": "investigation", "module_version": "1", "round": 1,
                        "focus": "Investigate derived deltas", "expected_delivery": "Report",
                        "input_refs": [xf_ref, m1, m2], "operation_key": "open-inv-ok",
                        "capabilities": [],
                        "sub_budget": {"api_calls": 6, "tokens": 12000, "worker_tasks": 2},
                    },
                    "open-inv-ok",
                )
                mod_root = study.bind(opened["task_id"])

                # Verify Module Lead receives transform_runtime on empty gx_task_context
                mod_ctx = study.call(mod_root, "gx_task_context", {}, "mod-ctx-rt")
                self.assertIn("transform_runtime", mod_ctx)
                self.assertIn("scipy", mod_ctx["transform_runtime"]["probed_packages"])

                # Verify Module Lead tool menu has reuse_code_from (allow_reuse=True) and NO draft_ref
                mod_row = study.roots._binding(mod_root.thread)
                mod_tools = {t["name"]: t for t in study.roots._tools_for(mod_row)}
                xf_props = mod_tools["gx_python_transform"]["inputSchema"]["properties"]
                self.assertIn("reuse_code_from", xf_props)
                self.assertNotIn("draft_ref", xf_props)

                # Module Lead writes a direct transform and immediately reuses it in the SAME task on m2!
                mod_xf1 = study.call(
                    mod_root,
                    "gx_python_transform",
                    {"inputs": [m1], "code": DIFFERENCES, "output_filename": "m1_delta.json"},
                    "mod-xf1",
                )
                mod_xf2 = study.call(
                    mod_root,
                    "gx_python_transform",
                    {"inputs": [m2], "reuse_code_from": mod_xf1["artifact_ref"], "output_filename": "m2_delta.json"},
                    "mod-xf2",
                )
                self.assertEqual(mod_xf2["reuse_code_from"], mod_xf1["artifact_ref"])
                self.assertEqual(mod_xf2["script_sha256"], mod_xf1["script_sha256"])
                self.assertEqual(study.read_json_artifact(mod_root, mod_xf2["artifact_ref"], "read-mod-xf2")["deltas"], [4, 5])

                # Module Lead CANNOT reuse Lead's xf_ref directly (belongs to run scope, not this module!)
                with self.assertRaises(ScopeDenied):
                    study.call(
                        mod_root,
                        "gx_python_transform",
                        {"inputs": [m2], "reuse_code_from": xf_ref, "output_filename": "steal.json"},
                        "mod-steal-lead",
                    )

                # Native subagent under Lead receives transform_runtime on empty gx_task_context
                parent_row = study.roots._binding(lead.thread)
                child_ctx = study.roots._child_task_context(
                    "child_thread_rt", "child_turn_1", "child_call_1", {}, {}, parent_row, "oauth", None,
                )
                self.assertIn("transform_runtime", child_ctx)
                self.assertIn("scipy", child_ctx["transform_runtime"]["probed_packages"])

    def test_05_medium_versioned_declarations_and_legacy_compat(self):
        med = v62_catalog.for_start({"research_effort": "medium", "harness_policy": harness_policy.VERSION})
        med_pairs = {(m["module_id"], m["version"]) for m in med["modules"]}
        self.assertIn(("hypothesis_space", "2"), med_pairs)
        self.assertIn(("offline_literature_mechanism", "2"), med_pairs)
        self.assertNotIn(("hypothesis_space", "1"), med_pairs)
        self.assertNotIn(("offline_literature_mechanism", "1"), med_pairs)

        deep = v62_catalog.for_start({"research_effort": "deep", "harness_policy": harness_policy.VERSION})
        deep_pairs = {(m["module_id"], m["version"]) for m in deep["modules"]}
        self.assertIn(("hypothesis_space", "2"), deep_pairs)
        self.assertIn(("offline_literature_mechanism", "2"), deep_pairs)
        self.assertEqual(len(deep["modules"]), 10)

        # Explicit @1 on deep still works cleanly
        exp1 = v62_catalog.for_start({
            "research_effort": "deep",
            "harness_policy": harness_policy.VERSION,
            "research_modules": ["hypothesis_space@1", "offline_literature_mechanism@1"],
        })
        self.assertEqual([(m["module_id"], m["version"]) for m in exp1["modules"]], [("hypothesis_space", "1"), ("offline_literature_mechanism", "1")])

        # Legacy policies remain 100% @1-only on deep and exclude both on medium
        for pv in (v621_policy.LEGACY, v621_policy.PREVIOUS, v621_policy.V622, v621_policy.V623):
            leg_m = v62_catalog.for_start({"research_effort": "medium", "evidence_policy": pv, "historical_replay": True})
            leg_d = v62_catalog.for_start({"research_effort": "deep", "evidence_policy": pv, "historical_replay": True})
            self.assertEqual([m["module_id"] for m in leg_m["modules"] if m["module_id"] in ("hypothesis_space", "offline_literature_mechanism")], [])
            self.assertEqual(
                [(m["module_id"], m["version"]) for m in leg_d["modules"] if m["module_id"] in ("hypothesis_space", "offline_literature_mechanism")],
                [("hypothesis_space", "1"), ("offline_literature_mechanism", "1")],
            )

    def test_06_s1_s2_real_bio_metadata_and_source_holdout_probes(self):
        gx_data = Path("/inspire/ssd/project/sais-lifescience/public/linzq_hzh/gx/data")
        sabio_path = gx_data / "enzyme-native-public/sabio-rk/sabio_rk_food_ecs_20261202.jsonl.gz"
        if not sabio_path.is_file():
            self.skipTest("External real biological data snapshots not mounted in this environment")
        # S1: SABIO-RK metadata & publication multiplicity + disjoint source-level split
        rows = []
        with gzip.open(sabio_path, "rt", encoding="utf-8") as fh:
            for line in fh:
                if line.strip():
                    rows.append(json.loads(line))
        self.assertEqual(len(rows), 1211)
        pubs = {}
        pubmed_nonempty = set()
        for r in rows:
            pub = r.get("publication") if isinstance(r.get("publication"), dict) else {}
            pid = str(pub.get("publication_id") or "").strip()
            if pid:
                pubs[pid] = pubs.get(pid, 0) + 1
                if str(pub.get("pubmed_id") or "").strip():
                    pubmed_nonempty.add(pid)
        self.assertEqual(len(pubs), 85)
        self.assertEqual(len(pubmed_nonempty), 84)
        self.assertEqual(sum(1 for c in pubs.values() if c > 1), 72)
        self.assertEqual(max(pubs.values()), 146)
        # Disjoint publication-level holdout split for Run 1 vs Run 2 (zero source leakage)
        sorted_pids = sorted(pubs)
        split_a, split_b = set(sorted_pids[::2]), set(sorted_pids[1::2])
        self.assertEqual(split_a & split_b, set())
        self.assertGreater(len(split_a), 30)
        self.assertGreater(len(split_b), 30)

        # S2: Local deposited structures + full-text JATS XML availability
        repo_root = config.HARNESS_ROOT.parent
        pcna_cifs = sorted((repo_root / "examples/pcna").rglob("*.cif"))
        self.assertGreaterEqual(len(pcna_cifs), 3)
        bglb_jats = repo_root / "examples/bglb-retrospective/data/article.xml"
        self.assertTrue(bglb_jats.is_file())
        jats_text = bglb_jats.read_text(encoding="utf-8", errors="replace")
        self.assertIn("<article", jats_text)


if __name__ == "__main__":
    unittest.main()
