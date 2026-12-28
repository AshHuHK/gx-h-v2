"""Track 1 Item 4 regression tests: node-level applicability, port parity, table-row reopen, PI interaction."""

import json
import tempfile
import unittest
from pathlib import Path

from acceptance.harness_refactor.modules.research_study import ResearchStudy
from acceptance.v622.test_close import CloseStudy
from gx_core.artifacts import ArtifactService
from gx_core.errors import SchemaInvalid
from gx_core.p0 import catalog_index, intent, method_selection_guard, prerequisites, research_dialogue, v62_modules
from gx_core.persistence import records, store


class Track1DispatchReopenPITests(unittest.TestCase):
    def test_01_method_applicability_ignores_parent_branch_keyword_bleed(self):
        cards = catalog_index.installed_methods()
        by_cap = {c["capability_version"]: c for c in cards}
        bindcraft_card = by_cap["bindcraft-binder-campaign@2"]
        apnovo_card = by_cap["apnovo-motif-scaffold@1"]

        # Parent branch compares cyclic peptides vs linear controls; a node explicitly
        # asking for a linear control must NOT be blocked by the parent branch's "环肽" keyword.
        check_linear = method_selection_guard.assess_node_selection(
            capability="bindcraft-binder-campaign@2",
            card_meta=bindcraft_card,
            question="为靶点设计线性对照肽 (linear control) 与环肽对照组做基线对比",
            branch_hypothesis="比较环肽与线性对照在靶点口袋的结合效果",
            input_roles=["target_pdb"],
            installed_cards=cards,
        )
        self.assertNotEqual(check_linear["verdict"], "conflict", check_linear)

        # Prose-only wording without an explicit cyclic TargetSpec contract must NOT trigger a conflict.
        check_prose_only = method_selection_guard.assess_node_selection(
            capability="apnovo-motif-scaffold@1",
            card_meta=apnovo_card,
            question="从头设计大环环肽 (de novo cyclic peptide) 结合剂",
            branch_hypothesis="比较环肽与线性对照",
            input_roles=["target_pdb"],
            installed_cards=cards,
        )
        self.assertEqual(check_prose_only["verdict"], "match", check_prose_only)

        # Conversely, an explicit cyclic TargetSpec contract with a strictly incompatible
        # motif-scaffolding tool MUST report a structured_contract conflict.
        check_conflict = method_selection_guard.assess_node_selection(
            capability="apnovo-motif-scaffold@1",
            card_meta=apnovo_card,
            question="从头设计大环环肽 (de novo cyclic peptide) 结合剂",
            branch_hypothesis="比较环肽与线性对照",
            target_spec_doc={"design_constraints": {"chemistry": "head_to_tail_amide"}},
            input_roles=["target_pdb"],
            installed_cards=cards,
        )
        self.assertEqual(check_conflict["verdict"], "conflict", check_conflict)
        self.assertEqual(check_conflict["conflict_basis"], "structured_contract", check_conflict)
        self.assertIn("cyclic peptide", check_conflict["reason"])

    def test_02_port_preflight_and_formal_binding_parity(self):
        from gx_core.native_release import native_state

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "state"
            with native_state(state_dir):
                conn = store.open_store(state_dir / "gx.db")
                self.addCleanup(conn.close)
                with store.transaction(conn):
                    run_id = records.create_run(conn, objective="port parity test", actor="test", project_ref="test")
                assets = ArtifactService(conn)
                lit_ref = assets.publish_bytes(
                    namespace=run_id,
                    rel_path="inputs/paper.txt",
                    kind="literature_note",
                    media_type="text/plain",
                    data=(
                        "Background: GABARAP macrocycle affinity measurements reported in Table 1.\n"
                        "Methods: SPR binding assay at pH 7.4.\n"
                    ),
                    run_id=run_id,
                    actor="test",
                    provenance={},
                ).artifact_ref
                pdb_ref = assets.publish_bytes(
                    namespace=run_id,
                    rel_path="inputs/target.pdb",
                    kind="pdb",
                    media_type="chemical/x-pdb",
                    data=(
                        "ATOM      1  N   MET A   1      11.104  13.207   2.100  1.00 20.00           N\n"
                        "END\n"
                    ),
                    run_id=run_id,
                    actor="test",
                    provenance={},
                ).artifact_ref

                text_method = {
                    "capability_id": "text-analyzer",
                    "version": "1",
                    "entry": {"argv_template": ["python3", "run.py", "--in", "{in.source}"]},
                    "inputs": [{"role": "source", "required": True}],
                    "parameters": [],
                    "method_card": {},
                    "input_roles": {
                        "source": {
                            "description": "Text source or literature passage document (plain text or JSON)",
                        }
                    },
                }
                struct_method = {
                    "capability_id": "bindcraft-binder-campaign",
                    "version": "2",
                    "entry": {"argv_template": ["python3", "run.py", "--pdb", "{in.target_pdb}"]},
                    "inputs": [{"role": "target_pdb", "required": True}],
                    "parameters": [],
                    "method_card": {},
                    "input_roles": {
                        "target_pdb": {
                            "description": "Target protein PDB or mmCIF coordinate structure file",
                            "media_types": ["chemical/x-pdb", "chemical/x-mmcif"],
                        }
                    },
                }

                from gx_core.p0 import v6_jobs

                # 1) Valid literature attachment passes a text `source` port in BOTH preflight AND formal binding!
                prerequisites.validate_port_contracts(
                    conn, run_id, "text-analyzer@1", text_method, ["source"], [lit_ref], {}
                )
                bound_text, _ = v6_jobs.bind_inputs(
                    conn, run_id, "text-analyzer@1", {"manifest": text_method}, [lit_ref], {}, writable=False
                )
                self.assertEqual(bound_text, {"source": lit_ref})

                # 2) Same literature attachment is REJECTED on a structure coordinate port in BOTH preflight AND formal binding!
                with self.assertRaises(SchemaInvalid) as err:
                    prerequisites.validate_port_contracts(
                        conn,
                        run_id,
                        "bindcraft-binder-campaign@2",
                        struct_method,
                        ["target_pdb"],
                        [lit_ref],
                        {},
                    )
                self.assertEqual(err.exception.details["reason"], "input_contract_mismatch")
                self.assertEqual(err.exception.details["role"], "target_pdb")

                with self.assertRaises(SchemaInvalid) as err_bind:
                    v6_jobs.bind_inputs(
                        conn,
                        run_id,
                        "bindcraft-binder-campaign@2",
                        {"manifest": struct_method},
                        [lit_ref],
                        {},
                        writable=False,
                    )
                self.assertEqual(err_bind.exception.details["reason"], "input_contract_mismatch")
                self.assertEqual(err_bind.exception.details["role"], "target_pdb")

                # 3) Genuine PDB structure passes the coordinate port in BOTH preflight AND formal binding!
                prerequisites.validate_port_contracts(
                    conn,
                    run_id,
                    "bindcraft-binder-campaign@2",
                    struct_method,
                    ["target_pdb"],
                    [pdb_ref],
                    {},
                )
                bound_pdb, _ = v6_jobs.bind_inputs(
                    conn,
                    run_id,
                    "bindcraft-binder-campaign@2",
                    {"manifest": struct_method},
                    [pdb_ref],
                    {},
                    writable=False,
                )
                self.assertEqual(bound_pdb, {"target_pdb": pdb_ref})

    def test_03_same_table_row_unit_or_denominator_correction_allows_same_method_and_dedupes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            table = path / "table.md"
            table.write_text(
                "# Table 1. Assay measurements\n\n"
                "| sample | value | unit | denominator |\n"
                "| :-- | --: | :-- | :-- |\n"
                "| Alpha | 150 | nM | per_complex |\n"
                "| Beta | 2.0 | uM | per_complex |\n",
                encoding="utf-8",
            )
            with ResearchStudy(
                path,
                spec_updates={
                    "capabilities": ["fixture-grid@1"],
                    "input_files": [{"path": str(table), "role": "material"}],
                },
            ) as s:
                ref = s.materials[0]

                def decide(actor, key, ops, reason, refs=()):
                    return s.call(
                        actor,
                        "gx_decide_revision",
                        {"decision": {"ops": ops, "rationale": reason, "evidence_refs": list(refs)}},
                        key,
                    )

                opened = decide(
                    s.lead,
                    "open",
                    [
                        {"op": "open_intent", "intent": "local:assay", "question": "Which sample has stronger affinity?"},
                        {"op": "open_intent", "intent": "local:control", "question": "Are assay units normalized?"},
                    ],
                    "Evaluate Table 1 affinities.",
                )
                route = opened["aliases"]["local:assay"]
                actor = s.next_actor("run")
                passage = s.call(actor, "gx_read_source", {"source_ref": ref, "segment_id": "p2"}, "read-table")
                old_claim = "Beta (2.0) appears numerically lower than Alpha (150)."
                first = decide(
                    actor,
                    "settle",
                    [
                        {"op": "converge_intent", "intent": route, "revision": 1, "evidence_refs": [ref]},
                        {"op": "open_intent", "intent": "local:units", "question": "Verify concentration unit scale."},
                    ],
                    old_claim,
                    [ref],
                )

                # Reopen with SAME method name but concrete table-row unit correction (uM -> nM)
                actor = s.next_actor("run")
                same_method = "Compare Table 1 binding affinity values across samples."
                unit_fix = {
                    "segment_id": passage["segment_id"],
                    "table_row": "Alpha / Beta rows (Table 1)",
                    "correction_kind": "unit",
                    "original_unit": "raw numeric without nM/uM conversion",
                    "revised_unit": "nM (2.0 uM = 2000 nM)",
                    "original_claim": old_claim,
                    "revised_claim": "Alpha (150 nM) is >13x tighter than Beta (2000 nM) after unit normalization.",
                    "original_method": same_method,
                    "revised_method": same_method,
                }
                op = {
                    "op": "reopen_intent",
                    "intent": route,
                    "revision": 2,
                    "evidence_refs": [ref],
                    "reinterpretation": unit_fix,
                }
                reopened = decide(actor, "unit-reopen", [op], "Convert Beta from uM to nM before comparing.", [ref])
                graph = json.loads(
                    s.rows(
                        "SELECT graph_json FROM v6_graph_versions WHERE run_id=? AND version=?",
                        s.run_id,
                        reopened["result_head"]["version"],
                    )[0]["graph_json"]
                )
                basis = graph["intents"][route]["reopen_basis"]
                self.assertEqual(basis["prior_interpretation"]["claim"], old_claim)
                self.assertEqual(basis["prior_decision_ref"], first["decision_ref"])
                self.assertEqual(basis["table_row"], "Alpha / Beta rows (Table 1)")
                self.assertEqual(basis["revised_unit"], "nM (2.0 uM = 2000 nM)")

                # Re-converge, then verify identical repeat unit correction is deduplicated/rejected
                actor = s.next_actor("run")
                decide(
                    actor,
                    "resettle",
                    [
                        {"op": "converge_intent", "intent": route, "revision": 3, "evidence_refs": [ref]},
                        {"op": "open_intent", "intent": "local:postcheck", "question": "Confirm assay ranking."},
                    ],
                    unit_fix["revised_claim"],
                    [ref],
                )
                actor = s.next_actor("run")
                with self.assertRaisesRegex(SchemaInvalid, "already"):
                    decide(
                        actor,
                        "dup-unit",
                        [{**op, "revision": 4}],
                        "Repeat same unit correction.",
                        [ref],
                    )

                # And bare same-method without table_row + unit/denominator correction still fails!
                bare_same = {
                    "segment_id": passage["segment_id"],
                    "original_claim": old_claim,
                    "revised_claim": "Different claim without method or unit change.",
                    "original_method": same_method,
                    "revised_method": same_method,
                }
                with self.assertRaises(SchemaInvalid):
                    decide(
                        actor,
                        "bare-same-method",
                        [{**op, "revision": 4, "reinterpretation": bare_same}],
                        "Bare same method without correction.",
                        [ref],
                    )

    def test_04_pi_questions_default_async_and_local_intent_refreshes_only_affected_branch(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "pi_async_scope"
            with CloseStudy(work) as s:
                mod_a = s.open("branch-a", inputs=[s.materials[0]])
                mod_b = s.open("branch-b", inputs=[s.materials[1]], caps=[])
                cap_a = json.loads(
                    s.conn.execute(
                        "SELECT grant_json FROM v62_modules WHERE module_instance_id=?",
                        (mod_a["module_instance_id"],),
                    ).fetchone()[0]
                )["capabilities"][0]
                actor_a = s.bind(mod_a["task_id"])
                actor_b = s.bind(mod_b["task_id"])

                # 1) Omitting `blocking` in pi_questions defaults to False (asynchronous/non-blocking)
                res_q = s.call(
                    actor_a,
                    "gx_decide_revision",
                    {
                        "decision": {
                            "mode": "resolve",
                            "ops": [],
                            "rationale": "Proceed while checking a preference asynchronously with the PI.",
                            "evidence_refs": [s.materials[0]],
                            "pi_questions": [
                                {"question": "Prefer SI units or raw counts in the appendix?"}
                            ],
                        }
                    },
                    "ask-async-default",
                )
                self.assertEqual(len(res_q["pi_questions"]), 1)
                self.assertFalse(res_q["pi_questions"][0]["blocking"])
                self.assertFalse(research_dialogue.blocked(s.conn, s.run_id, scope=mod_a["scope"]))

                # Advance so module A gets its next active task; module B still has its active task
                s.advance()
                a_task_before = v62_modules._task(s.conn, v62_modules._module(s.conn, s.run_id, mod_a["scope"]))
                b_task_before = v62_modules._task(s.conn, v62_modules._module(s.conn, s.run_id, mod_b["scope"]))
                lead_task_before = s.conn.execute(
                    "SELECT t.task_id, t.status FROM v6_decision_tasks d JOIN tasks t USING(task_id) "
                    "WHERE d.run_id=? AND d.scope='run' ORDER BY d.rowid DESC LIMIT 1",
                    (s.run_id,),
                ).fetchone()
                self.assertIn(a_task_before["status"], ("READY", "CLAIMED", "RUNNING"))
                self.assertIn(b_task_before["status"], ("READY", "CLAIMED", "RUNNING"))

                # 2) Local condition change targeting branch A refreshes ONLY module A (not module B or Run Lead!)
                intent.bind_main(s.conn, s.run_id, "test-pi-main") if not s.conn.execute(
                    "SELECT 1 FROM p0_intent_main WHERE run_id=? AND thread_id<>''", (s.run_id,)
                ).fetchone() else None
                main_thread = s.conn.execute(
                    "SELECT thread_id FROM p0_intent_main WHERE run_id=?", (s.run_id,)
                ).fetchone()[0]

                def pi_change(msg_id, items):
                    intent.stage_input(s.conn, s.run_id, msg_id, {"kind": "change", "items": items})
                    return intent.accept_input(s.conn, s.run_id, main_thread, f"turn-{msg_id}", msg_id)

                local_res = pi_change(
                    "local-cond-a",
                    [
                        {
                            "item_id": f"branch:{mod_a['branch_id']}:cutoff",
                            "item_type": "priority",
                            "expected_version": 0,
                            "value": {"branch_id": mod_a["branch_id"], "note": "Focus on top 5% cutoff"},
                        }
                    ],
                )
                self.assertEqual(local_res["status"], "committed")
                a_after_local = s.conn.execute(
                    "SELECT status FROM tasks WHERE task_id=?", (a_task_before["task_id"],)
                ).fetchone()[0]
                b_after_local = s.conn.execute(
                    "SELECT status FROM tasks WHERE task_id=?", (b_task_before["task_id"],)
                ).fetchone()[0]
                lead_after_local = s.conn.execute(
                    "SELECT status FROM tasks WHERE task_id=?", (lead_task_before["task_id"],)
                ).fetchone()[0]
                self.assertEqual(a_after_local, "CANCELLED")
                self.assertEqual(b_after_local, b_task_before["status"])
                self.assertEqual(lead_after_local, lead_task_before["status"])

                # Advancing modules creates a refreshed task for A without pausing B
                s.advance()
                a_task_refreshed = v62_modules._task(s.conn, v62_modules._module(s.conn, s.run_id, mod_a["scope"]))
                b_task_after = v62_modules._task(s.conn, v62_modules._module(s.conn, s.run_id, mod_b["scope"]))
                self.assertNotEqual(a_task_refreshed["task_id"], a_task_before["task_id"])
                self.assertEqual(a_task_refreshed["status"], "READY")
                self.assertEqual(b_task_after["task_id"], b_task_before["task_id"])

                # 3) Permission change (`method_ban`) banning mod_a's capability affects module A (which holds it)
                #    and Run Lead, while module B (caps=[]) remains untouched!
                ban_res = pi_change(
                    "ban-grid",
                    [
                        {
                            "item_id": "ban-grid-method",
                            "item_type": "method_ban",
                            "expected_version": 0,
                            "value": {"forbidden_capabilities": [cap_a]},
                        }
                    ],
                )
                self.assertEqual(ban_res["status"], "committed")
                self.assertEqual(
                    s.conn.execute("SELECT status FROM tasks WHERE task_id=?", (a_task_refreshed["task_id"],)).fetchone()[0],
                    "CANCELLED",
                )
                self.assertEqual(
                    s.conn.execute("SELECT status FROM tasks WHERE task_id=?", (b_task_before["task_id"],)).fetchone()[0],
                    b_task_before["status"],
                )
                self.assertEqual(
                    s.conn.execute("SELECT status FROM tasks WHERE task_id=?", (lead_task_before["task_id"],)).fetchone()[0],
                    "CANCELLED",
                )


if __name__ == "__main__":
    unittest.main()
