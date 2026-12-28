"""Phase 24 Batch 4 tests: scientific contract repairs, brief/discovery slimming, and top-5 friction fixes."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

GX_H_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = GX_H_ROOT.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(GX_H_ROOT) not in sys.path:
    sys.path.insert(0, str(GX_H_ROOT))

from acceptance.v622.test_close import CloseStudy
from gx_core.artifacts import ArtifactService
from gx_core.errors import SchemaInvalid, ScopeDenied, StaleRevision
from gx_core.p0 import (
    capability_summary,
    catalog_facts,
    catalog_index,
    catalog_taxonomy,
    method_selection_guard,
    sci_verification,
    v623_endpoint_use,
    v62_catalog,
    v62_lead,
    v62_rounds,
    v62_sources,
    v6_decisions,
    version_routing,
    workspace_objects,
)
from gx_core.persistence import records, store


class TestPhase24Batch4ContractsAndDeBureaucracy(unittest.TestCase):
    def test_01_version_routing_gemmi_preserves_insertion_codes(self):
        """Gemmi mmCIF extraction preserves insertion codes (ALA 14, ALA 14A, GLY 15 -> 'AAG')."""
        cif = (
            "data_ins_test\n"
            "loop_\n"
            "_atom_site.group_PDB\n"
            "_atom_site.id\n"
            "_atom_site.type_symbol\n"
            "_atom_site.label_atom_id\n"
            "_atom_site.label_comp_id\n"
            "_atom_site.label_asym_id\n"
            "_atom_site.label_entity_id\n"
            "_atom_site.label_seq_id\n"
            "_atom_site.pdbx_PDB_ins_code\n"
            "_atom_site.Cartn_x\n"
            "_atom_site.Cartn_y\n"
            "_atom_site.Cartn_z\n"
            "_atom_site.occupancy\n"
            "_atom_site.B_iso_or_equiv\n"
            "_atom_site.auth_seq_id\n"
            "_atom_site.auth_comp_id\n"
            "_atom_site.auth_asym_id\n"
            "_atom_site.auth_atom_id\n"
            "_atom_site.pdbx_PDB_model_num\n"
            "ATOM 1 C CA ALA A 1 1 ? 0.0 0.0 0.0 1.0 20.0 14 ALA A CA 1\n"
            "ATOM 2 C CA ALA A 1 2 A 3.8 0.0 0.0 1.0 20.0 14 ALA A CA 1\n"
            "ATOM 3 C CA GLY A 1 3 ? 7.6 0.0 0.0 1.0 20.0 15 GLY A CA 1\n"
        )
        self.assertEqual(version_routing.extract_chain_sequences_from_mmcif(cif), {"A": "AAG"})

    def test_02_method_selection_guard_never_flips_hard_block_on_prose_wording(self):
        cards = catalog_index.installed_methods()
        by_cap = {c["capability_version"]: c for c in cards}

        # With identical non-cyclic structured inputs (even fixed target + forbidden_residues),
        # varying question prose MUST NEVER trigger a structured_contract hard-block!
        non_cyclic_ts = {
            "entities": [{"chain": "A", "role": "target"}],
            "forbidden_residues": [{"chain": "A", "number": 42, "scheme": "author"}],
        }
        for q in (
            "Minimize clashes during motif scaffolding",
            "Avoid clashes during motif scaffolding",
            "Sample globular protein binders. Exclude all macrocycles.",
            "Design a de novo cyclic peptide binder",
        ):
            res = method_selection_guard.assess_node_selection(
                capability="apnovo-motif-scaffold@4",
                card_meta=by_cap["apnovo-motif-scaffold@4"],
                question=q,
                target_spec_doc=non_cyclic_ts,
                installed_cards=cards,
            )
            self.assertNotEqual(res.get("conflict_basis"), "structured_contract", (q, res))
            decision = {
                "ops": [{"op": "add_node", "node": "n1", "branch": "b1", "capability": "apnovo-motif-scaffold@4",
                         "question": q, "inputs": []}]
            }
            # enforce_decision_nodes must NEVER hard-block on prose alone
            assessments = method_selection_guard.enforce_decision_nodes(None, "run_x", decision)
            self.assertEqual(len(assessments), 1)

        # Conversely, an explicit cyclic TargetSpec contract MUST consistently produce structured_contract
        # regardless of whether question prose mentions motif scaffolding or binder design!
        cyclic_ts = {"design_constraints": {"chemistry": "head_to_tail_amide"}}
        for q in (
            "Design a binder",
            "Generate a protein scaffold around a conditioning motif",
            "Avoid clashes during motif scaffolding",
        ):
            res_struct = method_selection_guard.assess_node_selection(
                capability="apnovo-motif-scaffold@4",
                card_meta=by_cap["apnovo-motif-scaffold@4"],
                question=q,
                target_spec_doc=cyclic_ts,
                installed_cards=cards,
            )
            self.assertEqual(res_struct["verdict"], "conflict", (q, res_struct))
            self.assertEqual(res_struct["conflict_basis"], "structured_contract", (q, res_struct))

    def test_03_formal_reading_summary_declares_free_text_audit_scope_not_evaluated(self):
        res = v623_endpoint_use.formal_reading_summary([], zh=False)
        self.assertFalse(res["overclaim_detected"])
        self.assertEqual(res["unendorsed_narrative_objects"], [])
        self.assertEqual(res["free_text_audit_scope"], "not_evaluated")

    def test_04_brief_slimming_dedupes_goal_and_preserves_big_modules_within_1536b(self):
        goal_text = "Investigate multi-liability antibody developability and S310F epitope escape resilience. " * 25
        brief = {
            "run_id": "gxr_test",
            "scope": "run",
            "goal_version": 1,
            "head": {"version": 1, "sha256": "0" * 64},
            "research_effort": "deep",
            "goal": goal_text,
            "catalog_discovery": {
                "question": goal_text,
                "required_outputs": [goal_text],
                "available_inputs": [],
                "queried_explicitly": False,
            },
            "archived_charter_references": [
                {
                    "archive_id": "arch_1",
                    "charter_id": "ch_1",
                    "source_run_id": "gxr_old",
                    "preset_id": None,
                    "promotion_status": "archived",
                    "operator_versions": {"huge": "x" * 1500},
                    "applicability_scope": {"blob": "y" * 1500},
                }
            ],
            "capability_summary": {
                "scope": "run",
                "counts": {"authorized": 193, "installed": 219},
                "top_ready_methods": [
                    {"ref": "antibody-prep-developability@2", "cost": "local_cpu", "entry": "gx_run_step", "in": ["structure"]},
                    {"ref": "abflow-cdr-redesign@1", "cost": "gpu", "entry": "gx_run_step", "in": ["structure", "target_spec"]},
                    {"ref": "iggm-antibody-design@2", "cost": "gpu", "entry": "gx_run_step", "in": ["structure", "target_spec"]},
                ],
                "compatible_recipes": [
                    {"ref": "prior-workflow-candidate-antibody-prep-developab-11111111@v-1", "steps": 1, "entry": "gx_instantiate_recipe"},
                    {"ref": "prior-workflow-candidate-antibody-prep-developab-22222222@v-2", "steps": 1, "entry": "gx_instantiate_recipe"},
                    {"ref": "prior-workflow-candidate-antibody-prep-developab-33333333@v-3", "steps": 1, "entry": "gx_instantiate_recipe"},
                ],
                "entries": {"compute": "gx_run_step", "details": "gx_query_catalog"},
                "folding_non_blocking": True,
            },
            "module_catalog": [
                {"module_id": "hypothesis_space", "version": "2", "purpose": "Formulate competing hypotheses."},
                {"module_id": "method_workflow_survey", "version": "2", "purpose": "Survey installed models and workflows."},
            ],
        }
        orig_len = v62_lead._size(brief)
        _, pkt = v62_lead.deliver(None, deepcopy(brief), 65536)
        new_len = v62_lead._size(pkt)
        self.assertLess(new_len, orig_len - 4000)
        self.assertNotIn("question", pkt["catalog_discovery"])
        self.assertNotIn("required_outputs", pkt["catalog_discovery"])
        self.assertNotIn("operator_versions", pkt["archived_charter_references"][0])
        budget = v62_lead.measure_discovery_budget(pkt)
        self.assertLessEqual(budget["combined_bytes"], capability_summary.MAX_SUMMARY_BYTES)
        self.assertGreaterEqual(len(pkt.get("module_catalog") or ()), 1)

    def test_05_catalog_action_semantics_and_structural_producer_discovery(self):
        from gx_core.native_release import native_state
        from gx_core.p0 import capability_views, harness_policy, v6_goal

        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td) / "state"
            with native_state(state_dir):
                conn = store.open_store(state_dir / "gx.db")
                self.addCleanup(conn.close)
                rid_cat = v6_goal.start(
                    conn,
                    {
                        "project": "proj-b4",
                        "mode": "goal",
                        "objective": "Catalog action semantics & producer discovery check",
                        "workspace_api": 1,
                        "harness_policy": harness_policy.VERSION,
                        "discovery_policy": capability_views.DISCOVERY_POLICY,
                        "workspace": {"objective_scope": "run"},
                    },
                    run_key="b4-cat-check",
                    current=None,
                )["run_id"]
                cat_brief = json.loads(
                    conn.execute(
                        "SELECT c.snapshot_json FROM research_contexts c JOIN v6_decision_tasks d USING(context_ref) WHERE d.run_id=? LIMIT 1",
                        (rid_cat,),
                    ).fetchone()[0]
                )
                cat_inputs = json.loads(conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (rid_cat,)).fetchone()[0])["inputs"]

                # Query enzyme-thermompnn@3 detail card with gx_run_step available
                res = catalog_index.query(
                    conn,
                    rid_cat,
                    cat_brief,
                    {"kind": "method", "reference": "enzyme-thermompnn@3"},
                    cat_inputs,
                    available_tools=frozenset({"gx_run_step", "gx_query_catalog", "gx_decide_revision"}),
                )
                self.assertTrue(res.get("callable_now"))
                self.assertEqual(res.get("binding_state"), "auto_bind_on_run")
                self.assertIn("gx_run_step", res.get("action_hint", ""))
                prods = res.get("produced_by_methods") or {}
                self.assertIn("panel", prods)
                panel_refs = {p["reference"] for p in prods["panel"]}
                self.assertTrue(any(r.startswith("enzyme-panel-build@") for r in panel_refs), panel_refs)

                # Query protenix-v2-fold-msa@1 -> discovers MSA producers for msa_a3m
                res_msa = catalog_index.query(
                    conn,
                    rid_cat,
                    cat_brief,
                    {"kind": "method", "reference": "protenix-v2-fold-msa@1"},
                    cat_inputs,
                    available_tools=frozenset({"gx_run_step", "gx_query_catalog"}),
                )
                msa_prods = (res_msa.get("produced_by_methods") or {}).get("msa_a3m") or []
                msa_refs = {p["reference"] for p in msa_prods}
                self.assertTrue(
                    any(r.startswith(("af3-msa-template-search@", "colabfold-mmseqs-search@")) for r in msa_refs),
                    msa_refs,
                )

                # Readiness single source of truth: catalog_facts._ready matches catalog_taxonomy.environment_readiness
                env_cache_a: dict = {}
                env_cache_b: dict = {}
                deps = {"env_id": "control-plane-python", "program": "env.python", "data": (), "weights": ()}
                self.assertEqual(
                    catalog_facts._ready(conn, deps, env_cache_a),
                    catalog_taxonomy.environment_readiness(
                        conn, deps, env_cache_b, installed=True, reference_only=False
                    )["dependency_ready"],
                )

    def test_06_gx_fetch_ingest_material_readable_via_gx_read_source_without_duplicate_download(self):
        with tempfile.TemporaryDirectory() as td, CloseStudy(Path(td)) as study:
            svc = ArtifactService(study.conn)
            xml_bytes = (
                b"<?xml version='1.0' encoding='UTF-8'?>"
                b"<article><front><article-meta><title-group>"
                b"<article-title>HER2 S310F Pertuzumab Escape Study</article-title>"
                b"</title-group></article-meta></front>"
                b"<body><sec><title>Results</title>"
                b"<p>Pertuzumab N54S reduced binding affinity 4-fold in SPR assays.</p>"
                b"</sec></body></article>"
            )
            with store.transaction(study.conn):
                art = svc.publish_bytes(
                    namespace=f"{study.run_id}/workspace/test",
                    rel_path="PMC9999999.xml",
                    kind="fetched_material",
                    media_type="application/xml",
                    data=xml_bytes,
                    run_id=study.run_id,
                    actor=study.lead.thread,
                    origin="INGEST",
                    provenance={
                        "source_rel_path": "work/raw/PMC9999999.xml",
                        "fetch": {"original_url": "https://example.org/PMC9999999.xml", "final_url": "https://example.org/PMC9999999.xml"},
                    },
                    evidence_origin={"kind": "PRIMARY_ACQUIRED", "history_complete": True, "acquisition_kind": "recorded_fetch"},
                )
                host_put = svc.publish_bytes(
                    namespace=f"{study.run_id}/workspace/test",
                    rel_path="notes.txt",
                    kind="workspace_file",
                    media_type="text/plain",
                    data=b"Scratch workspace note",
                    run_id=study.run_id,
                    actor=study.lead.thread,
                    origin="HOST_PUT",
                    provenance={},
                )

            # Pre-indexing outside any SQLite write transaction succeeds cleanly (including chunked persistence)
            self.assertFalse(study.conn.in_transaction)
            sid_pre = v62_sources.prepare_source_index(study.conn, study.run_id, art.artifact_ref, scope="run")
            self.assertIsNotNone(sid_pre)
            self.assertFalse(study.conn.in_transaction)

            # Same-run authorized fetched_material XML can be read via gx_read_source even when
            # can_read_artifact returns False (as with binary PDFs where gx_read_artifact has no inline text).
            src_row = v62_sources._source(
                study.conn, study.run_id, art.artifact_ref,
                can_read_artifact=lambda _: False, allow_fetched=True,
            )
            self.assertEqual(src_row["blob_artifact_ref"], art.artifact_ref)
            self.assertEqual(src_row["status"], "PARSED")
            prov = json.loads(src_row["provenance_json"])
            self.assertEqual(prov.get("source_kind"), "recorded_fetch")

            # Authorized fetched PDF also resolves even when can_read_artifact returns False
            minimal_pdf = (
                b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
                b"2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
                b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 200 200]/Contents 4 0 R/Resources<</Font<</F1 5 0 R>>>>>>endobj\n"
                b"4 0 obj<</Length 44>>stream\nBT /F1 12 Tf 10 100 Td (D1.3 hotspot) Tj ET\nendstream\nendobj\n"
                b"5 0 obj<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>endobj\n"
                b"xref\n0 6\n0000000000 65535 f \n0000000009 00000 n \n0000000056 00000 n \n"
                b"0000000111 00000 n \n0000000237 00000 n \n0000000331 00000 n \n"
                b"trailer<</Size 6/Root 1 0 R>>\nstartxref\n400\n%%EOF\n"
            )
            with store.transaction(study.conn):
                pdf_art = svc.publish_bytes(
                    namespace=f"{study.run_id}/workspace/test",
                    rel_path="England1997.pdf",
                    kind="fetched_material",
                    media_type="application/pdf",
                    data=minimal_pdf,
                    run_id=study.run_id,
                    actor=study.lead.thread,
                    origin="INGEST",
                    provenance={"source_rel_path": "work/raw/England1997.pdf", "fetch": {"final_url": "https://example.org/England1997.pdf"}},
                )
            pdf_sid = v62_sources.prepare_source_index(study.conn, study.run_id, pdf_art.artifact_ref, scope="run")
            self.assertIsNotNone(pdf_sid)
            pdf_row = v62_sources._source(
                study.conn, study.run_id, pdf_art.artifact_ref,
                can_read_artifact=lambda _: False, allow_fetched=True,
            )
            self.assertEqual(pdf_row["status"], "PARSED")
            self.assertEqual(pdf_row["kind"], "pdf")

            # Blind seat MUST NOT pre-index or read fetched_material via allow_fetched=False
            self.assertIsNone(
                v62_sources.prepare_source_index(
                    study.conn, study.run_id, art.artifact_ref,
                    scope="run", packet={"module_id": "evidence_audit"},
                )
            )
            with self.assertRaises(ScopeDenied) as ctx_blind:
                v62_sources._source(study.conn, study.run_id, art.artifact_ref, allow_fetched=False)
            self.assertEqual(ctx_blind.exception.details.get("reason"), "source_not_registered")

            # Ordinary HOST_PUT workspace file MUST STILL be refused by gx_read_source (fail-closed!)
            with self.assertRaises(ScopeDenied) as ctx:
                v62_sources._source(study.conn, study.run_id, host_put.artifact_ref, can_read_artifact=lambda _: True, allow_fetched=True)
            self.assertEqual(ctx.exception.details.get("reason"), "source_not_registered")

    def test_07_late_evidence_exempts_delivered_child_workspace_step_but_keeps_unread_blocking(self):
        with tempfile.TemporaryDirectory() as td, CloseStudy(Path(td)) as study:
            svc = ArtifactService(study.conn)
            with store.transaction(study.conn):
                study.conn.execute(
                    """CREATE TABLE IF NOT EXISTS workspace_steps (
                        run_id TEXT NOT NULL, node_id TEXT NOT NULL,
                        capability TEXT NOT NULL, activity_ref TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    )"""
                )
                child_thread = "child-thread-001"
                act_art = svc.publish_bytes(
                    namespace=f"{study.run_id}/ws",
                    rel_path="activity.json",
                    kind="workspace_activity",
                    media_type="application/json",
                    data=b"{}",
                    run_id=study.run_id,
                    actor=child_thread,
                    origin="HOST_PUT",
                    provenance={},
                )
                res_art = svc.publish_bytes(
                    namespace=f"{study.run_id}/ws",
                    rel_path="result.json",
                    kind="job_result",
                    media_type="application/json",
                    data=b'{"ok":true}',
                    run_id=study.run_id,
                    actor=child_thread,
                    origin="JOB_OUTPUT",
                    provenance={},
                )
                ws_info = study.conn.execute("PRAGMA table_info(workspace_steps)").fetchall()
                row_vals = {
                    "op_id": "op_child_1",
                    "run_id": study.run_id,
                    "node_id": "node_child_1",
                    "method": "antibody-prep-developability@2",
                    "capability": "antibody-prep-developability@2",
                    "request_sha": "a" * 64,
                    "activity_ref": act_art.artifact_ref,
                    "created_at": "2026-12-28T00:00:00Z",
                }
                cols = [r[1] for r in ws_info if r[1] in row_vals]
                marks = ",".join("?" for _ in cols)
                study.conn.execute(
                    f"INSERT INTO workspace_steps({','.join(cols)}) VALUES({marks})",
                    tuple(row_vals[c] for c in cols),
                )
                cur = study.conn.execute("SELECT coalesce(max(event_id), 0) FROM events WHERE run_id=?", (study.run_id,)).fetchone()[0]
                ev = store.append_event(
                    study.conn,
                    run_id=study.run_id,
                    kind="v6.node.settled",
                    actor="gx:job",
                    subject_kind="node",
                    subject_id="node_child_1",
                    payload={"status": "SUCCEEDED", "result_ref": res_art.artifact_ref},
                )
            # 1) Initial: before permission or delivery -> MUST block as late_evidence!
            self.assertEqual(
                v62_rounds.late_evidence(study.conn, study.run_id, cur, closing_actor=study.lead.thread, visible_refs=[]),
                ev,
            )
            # 2) Grant read permission via _allow_refs ONLY (no actual delivery to Lead) -> MUST STILL BLOCK!
            lead_root_key, = study.conn.execute(
                "SELECT root_key FROM p0_roots WHERE run_id=? AND thread_id=?",
                (study.run_id, study.lead.thread),
            ).fetchone()
            with store.transaction(study.conn):
                study.roots._allow_refs(lead_root_key, [res_art.artifact_ref])
            self.assertEqual(
                v62_rounds.late_evidence(study.conn, study.run_id, cur, closing_actor=study.lead.thread, visible_refs=[]),
                ev,
            )
            # 3) Child's own gx.evidence.delivered (recipient != Lead) -> MUST STILL BLOCK!
            with store.transaction(study.conn):
                store.append_event(
                    study.conn,
                    run_id=study.run_id,
                    kind="gx.evidence.delivered",
                    actor=child_thread,
                    subject_kind="artifact",
                    subject_id=res_art.artifact_ref,
                    payload={
                        "artifact_ref": res_art.artifact_ref,
                        "recipient_id": child_thread,
                        "observed_stage": "TOOL_OUTPUT_CONFIRMED",
                    },
                )
            self.assertEqual(
                v62_rounds.late_evidence(study.conn, study.run_id, cur, closing_actor=study.lead.thread, visible_refs=[]),
                ev,
            )
            # 4) After Lead has an explicit confirmed delivery receipt -> exempted cleanly!
            with store.transaction(study.conn):
                store.append_event(
                    study.conn,
                    run_id=study.run_id,
                    kind="gx.evidence.delivered",
                    actor=study.lead.thread,
                    subject_kind="artifact",
                    subject_id=res_art.artifact_ref,
                    payload={
                        "artifact_ref": res_art.artifact_ref,
                        "recipient_id": study.lead.thread,
                        "observed_stage": "TOOL_OUTPUT_CONFIRMED",
                    },
                )
            self.assertIsNone(
                v62_rounds.late_evidence(study.conn, study.run_id, cur, closing_actor=study.lead.thread, visible_refs=[])
            )

    def test_08_closeout_consolidates_all_blockers_and_separates_sci_verdict_from_execution(self):
        with tempfile.TemporaryDirectory() as td, CloseStudy(Path(td)) as study:
            svc = ArtifactService(study.conn)
            dt = study.conn.execute(
                "SELECT task_id, context_ref FROM v6_decision_tasks WHERE run_id=? LIMIT 1", (study.run_id,)
            ).fetchone()
            bref = study.conn.execute("SELECT budget_ref FROM budgets LIMIT 1").fetchone()[0]
            with store.transaction(study.conn):
                rep_art = svc.publish_bytes(
                    namespace=f"{study.run_id}/mod",
                    rel_path="mod_report.json",
                    kind="module_report",
                    media_type="application/json",
                    data=b'{"schema":"gx.v62.module_report/1","summary":"done","findings":[]}',
                    run_id=study.run_id,
                    actor="mod-thread-1",
                    origin="BACKEND",
                    provenance={},
                )
                now = "2026-12-28T00:00:00Z"
                # Insert two modules: one COMPLETE (unseen report) and one OPEN (blocking closeout)
                study.conn.execute(
                    """INSERT INTO v62_modules(
                        module_instance_id, run_id, scope, branch_id, module_id, module_version,
                        goal_version, round, focus, expected_delivery, status,
                        parent_task_id, parent_context_ref, open_key, request_sha256,
                        receipt_json, grant_json, budget_ref, budget_json, snapshot_json, wake_json
                    ) VALUES(?, ?, 'module:m1', 'b_m1', 'hypothesis_space', '2',
                             1, 1, 'focus1', 'report', 'COMPLETE',
                             ?, ?, 'ok1', ?, '{}', '{}', ?, '{}', '{}', '{}')""",
                    ("m_unseen_1", study.run_id, dt["task_id"], dt["context_ref"], "a" * 64, bref),
                )
                study.conn.execute(
                    """INSERT INTO v62_module_reports(
                        module_instance_id, run_id, report_ref, operation_key, request_sha256, receipt_json
                    ) VALUES(?, ?, ?, 'op_rep_1', ?, '{}')""",
                    ("m_unseen_1", study.run_id, rep_art.artifact_ref, "b" * 64),
                )
                study.conn.execute(
                    """INSERT INTO v62_modules(
                        module_instance_id, run_id, scope, branch_id, module_id, module_version,
                        goal_version, round, focus, expected_delivery, status,
                        parent_task_id, parent_context_ref, open_key, request_sha256,
                        receipt_json, grant_json, budget_ref, budget_json, snapshot_json, wake_json
                    ) VALUES(?, ?, 'module:m2', 'b_m2', 'method_workflow_survey', '2',
                             1, 1, 'focus2', 'report', 'OPEN',
                             ?, ?, 'ok2', ?, '{}', '{}', ?, '{}', '{}', '{}')""",
                    ("m_open_2", study.run_id, dt["task_id"], dt["context_ref"], "c" * 64, bref),
                )
                # Insert one scientific verification receipt to verify separation from execution_summary
                study.conn.execute(
                    """INSERT INTO p0_sci_verification_receipts(
                        job_id, run_id, capability, receipt_artifact_ref, receipt_sha256,
                        overall_scientific_verdict, schema_valid, chiral_inversion_count,
                        receptor_mutation_count, operator_version, summary_json, recorded_at
                    ) VALUES('job_sci_1', ?, 'antibody-prep-developability@2', ?, ?, 'VERIFIED', 1, 0, 0, 'test/1', '{}', ?)""",
                    (study.run_id, rep_art.artifact_ref, "a" * 64, now),
                )

            task = {"run_id": study.run_id, "scope": "run", "goal_version": 1, "event_cursor": 0, "visible_refs_json": "[]"}
            root = {"thread_id": study.lead.thread, "lease_id": "lease_1"}
            with self.assertRaises(StaleRevision) as ctx:
                v6_decisions._require_close_context(study.conn, study.run_id, task, root, "turn_1", {"ops": []})
            self.assertEqual(ctx.exception.details.get("reason"), "unseen_module_report")
            all_b = ctx.exception.details.get("all_blockers") or []
            blocker_reasons = [b["reason"] for b in all_b]
            self.assertIn("unseen_module_report", blocker_reasons)
            self.assertIn("open_modules_pending", blocker_reasons)

            # _build_closeout_evidence_record reflects adopted claims & separates scientific verification
            rec = v6_decisions._build_closeout_evidence_record(
                study.conn,
                study.run_id,
                task,
                {"evidence_refs": []},
                {},
                wp_close=False,
                adopted_claims=[
                    {"claim_id": "c1", "status": "supported"},
                    {"claim_id": "c2", "maturity": {"rule": "gx.claim-maturity/1", "stage": "idea"}},
                ],
            )
            self.assertEqual(rec["evidence_support"]["claims_count"], 2)
            self.assertEqual(rec["scientific_verification_summary"], {"VERIFIED": 1})
            self.assertEqual(rec["claim_maturity_summary"], {"supported": 1, "idea": 1})

    def test_09_object_type_fallback_and_claim_refusal_source_facts(self):
        from unittest.mock import patch
        from gx_core.p0 import v624_operations, v6_claims

        # 1) v624_operations._probe_fields falls back to unique unambiguous object_type match when role differs
        fake_method = {
            "capability_id": "abflow-cdr-redesign",
            "version": "1",
            "entry": {"argv_template": ["python", "{in.structure}", "{in.target_spec}"]},
            "applicable_domain": {
                "gx.method_contract/1": {
                    "input_slots": {
                        "structure": {"object_type": "bio.structure/1"},
                        "target_spec": {"object_type": "bio.target_spec/2"},
                    }
                }
            },
        }
        snapshot = {
            "materials": [
                {"artifact_ref": "gxa_struct_1", "role": "complex_pdb", "object_type": "bio.structure/1"},
                {"artifact_ref": "gxa_spec_2", "role": "antibody_spec", "object_type": "bio.target_spec/2"},
            ]
        }
        ops = [{"op": "add_node", "node": "n1", "branch": "b1", "capability": "abflow-cdr-redesign@1", "inputs": []}]
        with patch("gx_core.capabilities.registry.candidate", return_value={"manifest": fake_method}), \
             patch("gx_core.plugins.goal.method", return_value=None):
            v624_operations._probe_fields(
                None, "run_x", snapshot, ops,
                allowed={"abflow-cdr-redesign@1"}, local={},
            )
        self.assertEqual(ops[0]["inputs"], ["gxa_struct_1", "gxa_spec_2"])

        # 2) Verify v6_claims refusal helper renders source_facts & admissible_levels in Correction.reply()
        err = SchemaInvalid("level unsupported", details={"proposed_level": "supported"})
        explained = v6_claims.explain(
            err,
            "claim_ground",
            "level",
            source_facts=[{"artifact_ref": "gxa_1", "source_class": "input"}],
            admissible_levels=["open", "insufficient"],
        )
        reply = explained.claim_correction.reply("SCHEMA_INVALID")
        self.assertEqual(reply.get("admissible_levels"), ["open", "insufficient"])
        self.assertEqual(reply.get("source_facts"), [{"artifact_ref": "gxa_1", "source_class": "input"}])

    def test_10_roots_callback_never_triggers_reentrant_verify_child_reads(self):
        from types import SimpleNamespace
        from gx_core.p0 import roots

        class _FakeConn:
            in_transaction = False

        class _FakeRoots:
            run_id = "r_test_no_reentrant"
            conn = _FakeConn()
            clients = {}
            client = object()
            terminal_products = None
            mode = SimpleNamespace(decision_tools=())
            delivery = SimpleNamespace(attribution=SimpleNamespace(outcome=lambda *a, **k: None))
            _pending_child_reads = {"child_1": True}
            verify_calls = 0

            def _from_pool(self, pool_id, params):
                return params

            def _verify_child_reads(self, *, allow_repause=False):
                self.verify_calls += 1
                raise AssertionError("Nested _verify_child_reads inside App Server callback is forbidden!")

            def _call(self, p, *, pool_id=None, observation=None):
                raise ScopeDenied(
                    "GX is verifying the native child and its active turn. Retry tool.",
                    details={"reason": "verifying_native_child", "retryable": True},
                )

            def _project_refusal(self, tool, exc, status, observation):
                return "DENIED", {"error": str(exc), "reason": exc.details.get("reason"), "retryable": True}

        fake = _FakeRoots()
        received = SimpleNamespace(message={"method": "item/tool/call", "params": {"tool": "gx_query_catalog", "threadId": "t1", "turnId": "u1"}})
        resp = roots.Roots._callback(fake, received)
        self.assertEqual(fake.verify_calls, 0)
        self.assertFalse(resp["success"])
        self.assertIn("verifying_native_child", resp["contentItems"][0]["text"])

    def test_11_target_spec_v2_hotspot_numbering_and_expected_residue_contract(self):
        """1.1.0 opendde2/iggm consumers honor scheme, numbering_offsets, insertion_code, and expected_residue."""
        import subprocess

        ab_py = Path("/inspire/ssd/project/sais-lifescience/public/linzq_hzh/gx/envs/gx-abflow/bin/python")
        if not ab_py.is_file():
            self.skipTest("Local gx-abflow env with gemmi not present")
        odde_script = GX_H_ROOT / "plugins/installed/org.gx.model-opendde2/1.1.0/job-scripts/opendde2_run.py"
        probe_code = f"""
import importlib.util, tempfile, gemmi
from pathlib import Path
spec = importlib.util.spec_from_file_location("odde", {str(odde_script)!r})
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

st = gemmi.Structure()
st.name = "numtest"
m = gemmi.Model("1")
ch = gemmi.Chain("A")
for anum, ic, lseq, rname, x in (
    (10, " ", 1, "ALA", 0.0),
    (11, " ", 2, "TYR", 3.8),
    (11, "A", 3, "GLY", 7.6),
):
    r = gemmi.Residue()
    r.name = rname
    r.seqid = gemmi.SeqId(anum, ic)
    r.label_seq = lseq
    r.het_flag = "A"
    r.subchain = "A"
    a = gemmi.Atom()
    a.name = "CA"
    a.element = gemmi.Element("C")
    a.pos = gemmi.Position(x, 0.0, 0.0)
    r.add_atom(a)
    ch.add_residue(r)
m.add_chain(ch)
st.add_model(m)
st.setup_entities()
st.assign_label_seq_id()
with tempfile.TemporaryDirectory() as td:
    p = Path(td) / "t.cif"
    st.make_mmcif_document().write_file(str(p))
    # 1) Label position 2 with explicit numbering_offset (author = label + 9) maps to polymer index 2 (TYR), NOT 1!
    ts_ok = {{
        "entities": [{{"chain": "A", "role": "target"}}],
        "numbering_offsets": [{{"chain": "A", "from_scheme": "label", "to_scheme": "author", "offset": 9}}],
        "hotspot_residues": [{{"chain": "A", "number": 2, "scheme": "label", "expected_residue": "TYR"}}],
    }}
    assert mod._parse_epitope_indices("", ts_ok, p) == [2], mod._parse_epitope_indices("", ts_ok, p)

    # 1b) Explicit insertion_code 11A maps to polymer index 3 (GLY), whereas 11 without insertion_code maps to 2 (TYR)
    ts_ic_ok = {{
        "entities": [{{"chain": "A", "role": "target"}}],
        "hotspot_residues": [{{"chain": "A", "number": 11, "insertion_code": "A", "scheme": "author", "expected_residue": "GLY"}}],
    }}
    assert mod._parse_epitope_indices("", ts_ic_ok, p) == [3], mod._parse_epitope_indices("", ts_ic_ok, p)

    # 2) Missing insertion_code MUST refuse loudly (never silently substitute 10 for 10A)
    ts_bad_ic = {{
        "entities": [{{"chain": "A", "role": "target"}}],
        "hotspot_residues": [{{"chain": "A", "number": 10, "insertion_code": "A", "scheme": "author"}}],
    }}
    try:
        mod._parse_epitope_indices("", ts_bad_ic, p)
        raise AssertionError("Expected SystemExit on missing insertion_code")
    except SystemExit:
        pass

    # 3) Mismatched expected_residue MUST refuse loudly
    ts_bad_aa = {{
        "entities": [{{"chain": "A", "role": "target"}}],
        "hotspot_residues": [{{"chain": "A", "number": 11, "scheme": "author", "expected_residue": "TRP"}}],
    }}
    try:
        mod._parse_epitope_indices("", ts_bad_aa, p)
        raise AssertionError("Expected SystemExit on expected_residue mismatch")
    except SystemExit:
        pass

    # 4) Omitted scheme when author != label MUST refuse loudly
    ts_no_scheme = {{
        "entities": [{{"chain": "A", "role": "target"}}],
        "hotspot_residues": [{{"chain": "A", "number": 10}}],
    }}
    try:
        mod._parse_epitope_indices("", ts_no_scheme, p)
        raise AssertionError("Expected SystemExit when scheme omitted while author != label")
    except SystemExit:
        pass
print("HOTSPOT_CONTRACT_OK")
"""
        res = subprocess.run([str(ab_py), "-I", "-B", "-c", probe_code], capture_output=True, text=True, check=False)
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertIn("HOTSPOT_CONTRACT_OK", res.stdout)


if __name__ == "__main__":
    unittest.main()
