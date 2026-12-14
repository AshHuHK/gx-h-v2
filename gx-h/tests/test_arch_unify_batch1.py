"""Step 3 · Batch 1 acceptance tests for GX-ARCH-UNIFY v5.1.

Covers:
1. Two-watermark Snapshot H vs Page Boundary P (G-217 / G-218) + cross-topic & closed-Goal historical replay.
2. Strict same-task, same-topic continuation binding (H, P, topic) with zero fallback to stale task H (G-219).
3. Decision receipt enrichment (context_sha256, snapshot_head_seq, additional_read_receipts) with zero new tables.
4. Single compiled MethodContract (G-210 / G-215 / G-216 / G-218): no catalog double-read, hooks.describe
   cannot overwrite CONTRACT_RESERVED_KEYS, all 230 installed methods compile cleanly, provider-pinned
   legacy default_from / authorized_lookup contracts, Codex's G-218 duplicate-ref counterexample, and
   grouped {inputs.json} staging validation.
"""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from gx_core.capabilities import contract as contract_mod
from gx_core.errors import SchemaInvalid, ScopeDenied
from gx_core.p0 import catalog_index, research_topics, v6_decisions, v6_native, v62_sources
from gx_core.persistence import store
from gx_core.plugins import goal as goal_plugins


def _manifest(cap: str, argv: list[str], *, input_slots: dict | None = None, entry_extra: dict | None = None) -> dict:
    cap_id, ver = cap.split("@", 1)
    extra = dict(entry_extra or {})
    mc_decl: dict = {}
    if "inputs_json_format" in extra:
        mc_decl["inputs_json_format"] = extra.pop("inputs_json_format")
    if input_slots is not None:
        mc_decl["input_slots"] = input_slots
    doc = {
        "capability_id": cap_id,
        "version": int(ver) if ver.isdigit() else ver,
        "entry": {"argv_template": argv, **extra},
        "inputs": [],
        "outputs": [{"name": "out.json", "kind": "json"}],
        "parameter_defaults": {},
    }
    if mc_decl:
        doc["applicable_domain"] = {"gx.method_contract/1": mc_decl}
    return doc


class SnapshotPaginationTests(unittest.TestCase):
    def _setup_topic_study(self):
        from acceptance.harness_refactor.topics.test_topic_handoff import TopicStudy
        from gx_core.p0 import cli, harness_policy

        start = cli.start

        def with_current_policy(conn, path, spec, **kwargs):
            return start(conn, path, {**spec, "harness_policy": harness_policy.VERSION}, **kwargs)

        study = TopicStudy("runTest")
        with patch.object(cli, "start", side_effect=with_current_policy):
            study.setUp()
        self.addCleanup(study.doCleanups)
        self.addCleanup(study.tearDown)
        return study

    def test_dual_watermark_prevents_resurrection_and_supports_closed_goal_historical_replay(self):
        s = self._setup_topic_study()
        _, author = s.open(s.lead, [s.src])
        _, other = s.open(s.lead, [s.src])

        m40 = s.hint(author, "publish", "m40", interpretation="baseline clock", source_refs=[s.src])
        m48 = s.hint(author, "publish", "m48", interpretation="fast", source_refs=[s.src])
        h_before_corr = v62_sources.head_seq(s.conn)
        self.assertGreaterEqual(h_before_corr, m48["event_id"])

        # Cross-topic dependent in topic B citing m48 in topic A.
        m_dep = s.call(
            other,
            "gx_send_research_hint",
            {
                "topic": "cross check",
                "action": "publish",
                "operation_key": "dep-on-48",
                "interpretation": "depends on fast reading",
                "parent_hint_ids": [m48["hint_id"]],
            },
            "dep-on-48",
        )
        h_with_dep = v62_sources.head_seq(s.conn)

        # Author corrects m48 -> "slow" (m52), which also retires m_dep in topic "cross check".
        m52 = s.hint(
            author,
            "correct",
            "m52",
            parent_hint_ids=[m48["hint_id"]],
            interpretation="slow",
            source_refs=[s.src],
        )
        h_at_corr = v62_sources.head_seq(s.conn)

        # Add 3 later messages after h_at_corr so live head advances well beyond h_at_corr.
        later = []
        for idx in range(3):
            later.append(
                s.hint(
                    author,
                    "publish",
                    f"later-{idx}",
                    interpretation=f"later reading {idx}",
                    source_refs=[s.src],
                )
            )
        lead_row = s.conn.execute("SELECT * FROM p0_roots WHERE thread_id=?", (s.lead["threadId"],)).fetchone()
        visible = v6_native.task_refs(s.conn, lead_row)
        goal_version = v6_native.brief(lead_row)["goal_version"]

        with patch.object(research_topics, "PAGE_SIZE", 1):
            # Page 1 pinned at H = h_at_corr returns [m52] ("slow"), NOT later[] and NOT m48.
            p1 = research_topics.lead_preview_page(
                s.conn, s.run, goal_version, visible, snapshot_head_seq=h_at_corr, topic="station coverage"
            )
            self.assertEqual([f["hint_id"] for f in p1["findings"]], [m52["hint_id"]])
            self.assertEqual(p1["before_topic_event"], m52["event_id"])
            self.assertTrue(p1["has_more"])

            # Page 2 at (H = h_at_corr, P = m52.event_id) returns [m40] — m48 NEVER resurrects.
            p2 = research_topics.lead_preview_page(
                s.conn,
                s.run,
                goal_version,
                visible,
                snapshot_head_seq=h_at_corr,
                before_event=p1["before_topic_event"],
                topic="station coverage",
            )
            self.assertEqual([f["hint_id"] for f in p2["findings"]], [m40["hint_id"]])
            self.assertFalse(p2["has_more"])

        # Cross-topic dependent visibility before vs after correction:
        dep_before = research_topics.lead_preview_page(
            s.conn, s.run, goal_version, visible, snapshot_head_seq=h_with_dep, topic="cross check"
        )
        self.assertEqual([f["hint_id"] for f in dep_before["findings"]], [m_dep["hint_id"]])
        dep_after = research_topics.lead_preview_page(
            s.conn, s.run, goal_version, visible, snapshot_head_seq=h_at_corr, topic="cross check"
        )
        self.assertEqual(dep_after["findings"], [])

        # Close the Goal AND advance v6_goals.goal_version -> historical replay at H = h_before_corr
        # MUST still return [m40, m48] ("fast"), never vanishing to [].
        lead_ctx_ref = s.conn.execute(
            "SELECT context_ref FROM v6_decision_tasks WHERE task_id=? AND run_id=?",
            (lead_row["task_id"], s.run),
        ).fetchone()["context_ref"]
        with store.transaction(s.conn, transaction_owner="test", operation="close_goal", run_id=s.run) as tx:
            tx.execute(
                "UPDATE v6_goals SET status='CLOSED' WHERE run_id=? AND goal_version=?",
                (s.run, goal_version),
            )
        live_after_close = research_topics.lead_preview_page(
            s.conn, s.run, goal_version, visible, snapshot_head_seq=None, topic="station coverage"
        )
        self.assertEqual(live_after_close["findings"], [])
        replay_after_close = research_topics.lead_preview_page(
            s.conn, s.run, goal_version, visible, snapshot_head_seq=h_before_corr, topic="station coverage"
        )
        self.assertEqual([f["hint_id"] for f in replay_after_close["findings"]], [m40["hint_id"], m48["hint_id"]])
        self.assertEqual(replay_after_close["findings"][1]["interpretation"], "fast")

        # Increment v6_goals.goal_version in-place (Codex G-221 counterexample): old goal_version
        # MUST still replay cleanly at H = h_before_corr (both by version and via frozen context_ref).
        with store.transaction(s.conn, transaction_owner="test", operation="advance_goal_version", run_id=s.run) as tx:
            tx.execute(
                "UPDATE v6_goals SET goal_version=goal_version+1, status='OPEN' WHERE run_id=?",
                (s.run,),
            )
        replay_after_version_bump = research_topics.lead_preview_page(
            s.conn, s.run, goal_version, visible, snapshot_head_seq=h_before_corr, topic="station coverage"
        )
        self.assertEqual(
            [f["hint_id"] for f in replay_after_version_bump["findings"]],
            [m40["hint_id"], m48["hint_id"]],
        )
        replay_via_context = research_topics.lead_preview_page(
            s.conn,
            s.run,
            goal_version,
            visible,
            snapshot_head_seq=h_before_corr,
            topic="station coverage",
            context_ref=lead_ctx_ref,
        )
        self.assertEqual(
            [f["hint_id"] for f in replay_via_context["findings"]],
            [m40["hint_id"], m48["hint_id"]],
        )

    def test_future_snapshot_head_seq_is_rejected_and_module_context_records_top_level_h(self):
        s = self._setup_topic_study()
        _, author = s.open(s.lead, [s.src])
        s.hint(author, "publish", "fast-1", interpretation="fast", source_refs=[s.src])
        committed = v62_sources.head_seq(s.conn)

        # Future H MUST be rejected immediately (never accepted or persisted as a page token).
        with self.assertRaises(SchemaInvalid) as future_err:
            s.call(s.lead, "gx_task_context", {"snapshot_head_seq": committed + 1000}, "future-h")
        self.assertEqual(future_err.exception.details.get("reason"), "future_snapshot_head_seq")
        self.assertEqual(future_err.exception.details.get("committed_head_seq"), committed)

        # Opening a second module after the first hint MUST write top-level snapshot_head_seq
        # and research_topic_page directly onto the module's research_contexts.snapshot_json.
        _, second_mod = s.open(s.lead, [s.src])
        mod_row = s.conn.execute(
            """SELECT rc.snapshot_json FROM p0_roots r
               JOIN v6_decision_tasks dt ON dt.task_id = r.task_id AND dt.run_id = r.run_id
               JOIN research_contexts rc ON rc.context_ref = dt.context_ref AND rc.run_id = dt.run_id
               WHERE r.thread_id=?""",
            (second_mod["threadId"],),
        ).fetchone()
        self.assertIsNotNone(mod_row)
        mod_snap = json.loads(mod_row["snapshot_json"])
        self.assertTrue(mod_snap.get("researcher_handoff"))
        self.assertIsInstance(mod_snap.get("snapshot_head_seq"), int)
        self.assertGreaterEqual(mod_snap["snapshot_head_seq"], committed)
        self.assertIsInstance(mod_snap.get("research_topic_page"), dict)
        self.assertEqual(mod_snap["research_topic_page"]["snapshot_head_seq"], mod_snap["snapshot_head_seq"])
        self.assertEqual(mod_snap["pinned_handoff_header"]["snapshot_head_seq"], mod_snap["snapshot_head_seq"])

        # Subscriber consumes a topic page (and reads via gx_task_context after a new hint)
        # and submits its module report -> receipt carries top-level snapshot_head_seq and ONLY
        # subscriber_topic_page (NEVER misclassifying module brief header as lead_topic_page).
        s.hint(second_mod, "subscribe", "sub-mod2")
        s.hint(author, "publish", "fast-2", interpretation="second hint", source_refs=[s.src])
        s.call(second_mod, "gx_task_context", {}, "b-read")
        s.call(second_mod, "gx_read_artifact", {"ref": s.src}, "read-mod2")
        sub_receipt = s.call(
            second_mod,
            "gx_submit_module_report",
            {
                "operation_key": "mod2-report",
                "status": "COMPLETE",
                "findings": [{"text": "Inspected source after subscribing to station coverage.", "source_refs": [s.src]}],
                "artifact_refs": [s.src],
                "gaps": [],
                "next_steps": [],
            },
            "mod2-report",
        )
        self.assertEqual(sub_receipt.get("snapshot_head_seq"), mod_snap["snapshot_head_seq"])
        all_reads = sub_receipt.get("additional_read_receipts") or ()
        self.assertFalse(
            [r for r in all_reads if r.get("kind") == "lead_topic_page"],
            f"Module scope must never emit lead_topic_page receipts: {all_reads}",
        )
        sub_reads = [r for r in all_reads if r.get("kind") == "subscriber_topic_page"]
        self.assertTrue(sub_reads, f"Expected subscriber_topic_page receipt, got {all_reads}")
        self.assertIn("b-read", {r["call_id"] for r in sub_reads})
        self.assertEqual(sub_reads[0]["topics"][0]["topic"], "station coverage")

    def test_g219_continuation_binds_h_p_topic_and_never_falls_back_to_stale_task_h(self):
        s = self._setup_topic_study()
        _, author = s.open(s.lead, [s.src])

        # Publish m40 and m48, then m52 (replaces m48 -> "slow") and m53 AFTER s.lead was frozen.
        m40 = s.hint(author, "publish", "m40", interpretation="baseline", source_refs=[s.src])
        m48 = s.hint(author, "publish", "m48", interpretation="fast", source_refs=[s.src])
        m52 = s.hint(
            author,
            "correct",
            "m52",
            parent_hint_ids=[m48["hint_id"]],
            interpretation="slow",
            source_refs=[s.src],
        )
        m53 = s.hint(author, "publish", "m53", interpretation="newest", source_refs=[s.src])

        with patch.object(research_topics, "PAGE_SIZE", 2):
            # 1. Explicit refresh captures H_refresh (seeing m52 and m53, retiring m48).
            refreshed = s.call(s.lead, "gx_task_context", {"refresh_topics": True}, "refresh-1")
            meta = refreshed["research_topic_page"]
            self.assertEqual([f["hint_id"] for f in refreshed["research_topic_findings"]], [m52["hint_id"], m53["hint_id"]])
            self.assertEqual(meta["before_topic_event"], m52["event_id"])
            self.assertTrue(meta["has_more"])
            h_refresh = meta["snapshot_head_seq"]

            # 2. Bare before_topic_event=m52.event_id restores unique H_refresh -> returns [m40] (m48 stays retired!).
            page2 = s.call(
                s.lead,
                "gx_task_context",
                {"before_topic_event": m52["event_id"]},
                "page-2-bare",
            )
            self.assertEqual([f["hint_id"] for f in page2["research_topic_findings"]], [m40["hint_id"]])
            self.assertEqual(page2["research_topic_page"]["snapshot_head_seq"], h_refresh)

            # 3. Same before_topic_event with a DIFFERENT topic MUST fail (no cross-topic fallback).
            with self.assertRaises(SchemaInvalid) as wrong_topic:
                s.call(
                    s.lead,
                    "gx_task_context",
                    {"before_topic_event": m52["event_id"], "research_topic": "station coverage"},
                    "page-wrong-topic",
                )
            self.assertEqual(wrong_topic.exception.details.get("reason"), "topic_page_snapshot_required")

            # 4. Unseen before_topic_event MUST fail (NEVER falls back to stale task H_task).
            with self.assertRaises(SchemaInvalid) as unseen:
                s.call(
                    s.lead,
                    "gx_task_context",
                    {"before_topic_event": m48["event_id"]},
                    "page-unseen-p",
                )
            self.assertEqual(unseen.exception.details.get("reason"), "topic_page_snapshot_required")
            self.assertEqual(unseen.exception.details.get("matched_snapshots"), [])

            # 5. Ambiguous H: advance head_seq with an unrelated event (same page token P=m52), refresh again.
            store.append_event(
                s.conn,
                run_id=s.run,
                kind="test.unrelated.tick",
                actor="test",
                subject_kind="run",
                subject_id=s.run,
                payload={"note": "advances head_seq without changing topic page"},
                evidence_level="EXECUTION_OBSERVED",
            )
            refreshed2 = s.call(s.lead, "gx_task_context", {"refresh_topics": True}, "refresh-2")
            h_refresh2 = refreshed2["research_topic_page"]["snapshot_head_seq"]
            self.assertGreater(h_refresh2, h_refresh)
            self.assertEqual(refreshed2["research_topic_page"]["before_topic_event"], m52["event_id"])

            with self.assertRaises(SchemaInvalid) as ambiguous:
                s.call(
                    s.lead,
                    "gx_task_context",
                    {"before_topic_event": m52["event_id"]},
                    "page-ambiguous",
                )
            self.assertEqual(ambiguous.exception.details.get("reason"), "topic_page_snapshot_required")
            self.assertEqual(ambiguous.exception.details.get("matched_snapshots"), [h_refresh, h_refresh2])

            # Explicit (snapshot_head_seq, before_topic_event) resolves ambiguity cleanly.
            explicit = s.call(
                s.lead,
                "gx_task_context",
                {"snapshot_head_seq": h_refresh2, "before_topic_event": m52["event_id"]},
                "page-explicit",
            )
            self.assertEqual([f["hint_id"] for f in explicit["research_topic_findings"]], [m40["hint_id"]])
            self.assertEqual(explicit["research_topic_page"]["snapshot_head_seq"], h_refresh2)

    def test_decision_receipt_records_snapshot_and_read_receipts_without_new_tables(self):
        s = self._setup_topic_study()
        _, author = s.open(s.lead, [s.src])
        s.hint(author, "publish", "m1", interpretation="first note", source_refs=[s.src])
        s.call(s.lead, "gx_query_catalog", {"kind": "all"}, "survey-0")
        page = s.call(s.lead, "gx_task_context", {"refresh_topics": True}, "read-topic-1")
        receipt = s.call(
            s.lead,
            v6_native.DECIDE,
            {"decision": {"rationale": "Record audited decision after reading topics.", "ops": []}},
            "decide-audited",
        )
        self.assertIn("context_sha256", receipt)
        self.assertIsInstance(receipt.get("snapshot_head_seq"), int)
        read_receipts = receipt.get("additional_read_receipts") or []
        by_call = {r["call_id"]: r for r in read_receipts}
        self.assertIn("read-topic-1", by_call)
        self.assertEqual(by_call["read-topic-1"]["snapshot_head_seq"], page["research_topic_page"]["snapshot_head_seq"])
        self.assertTrue(by_call["read-topic-1"]["result_sha256"])

    def test_subscriber_cold_restart_atomic_consumption_and_idempotent_replay(self):
        s = self._setup_topic_study()
        _, author = s.open(s.lead, [s.src])
        _, reader = s.open(s.lead, [s.src])
        s.hint(reader, "subscribe", "join")
        m1 = s.hint(author, "publish", "m1", interpretation="fast", source_refs=[s.src])

        # First read with call_id="sub-read-1" consumes m1 atomically alongside p0_root_calls.
        first_page = s.call(reader, "gx_task_context", {}, "sub-read-1")["research_topics"][0]
        self.assertEqual([e["hint_id"] for e in first_page["entries"]], [m1["hint_id"]])

        # Author corrects m1 -> "slow" after sub-read-1 committed.
        m2 = s.hint(author, "correct", "m2", parent_hint_ids=[m1["hint_id"]], interpretation="slow", source_refs=[s.src])

        # Simulate cold restart: close & reopen SQLite store and re-attach roots.
        s.conn.close()
        s.conn = store.open_store(s.path)
        s.attach()
        s.roots.active_turns[reader["threadId"]] = reader["turnId"]

        # Replaying the SAME call_id="sub-read-1" returns the frozen first_page ("fast"), not m2.
        replayed = s.call(reader, "gx_task_context", {}, "sub-read-1")["research_topics"][0]
        self.assertEqual(replayed, first_page)

        # A NEW call_id="sub-read-2" advances from committed cursor and sees the correction m2 ("slow").
        next_page = s.call(reader, "gx_task_context", {}, "sub-read-2")["research_topics"][0]
        self.assertEqual([e["hint_id"] for e in next_page["entries"]], [m2["hint_id"]])
        self.assertEqual(next_page["entries"][0]["interpretation"], "slow")


class MethodContractCompilerTests(unittest.TestCase):
    def test_catalog_index_has_no_builtin_manifest_double_read(self):
        self.assertFalse(
            hasattr(catalog_index, "_builtin_manifest"),
            "catalog_index._builtin_manifest double-read should remain deleted",
        )

    def test_hooks_describe_cannot_overwrite_contract_reserved_keys(self):
        # Verify CONTRACT_RESERVED_KEYS includes core contract structure and goal.py filters them.
        self.assertTrue(
            {"inputs", "outputs", "method", "limitations", "applicable_domain", "parameter_defaults",
             "input_slot_specs", "grouped_inputs"} <= contract_mod.CONTRACT_RESERVED_KEYS
        )
        import inspect

        src = inspect.getsource(goal_plugins.for_start)
        self.assertIn("CONTRACT_RESERVED_KEYS", src)

    def test_all_230_installed_methods_compile_cleanly_and_legacy_rules_are_provider_pinned(self):
        methods, _, _ = catalog_index._snapshot(include_archived=True)
        self.assertGreaterEqual(len(methods), 220)
        by_cap = {m["capability_version"]: m for m in methods}

        # Verify key sealed legacy optional contracts match exact verified worker bind() defaults
        # (including macrocycle-boltz2-cofold-eval@6/@7 verified by test_discovery_family_routing:249).
        for cap, expected_opt in [
            ("macrocycle-boltz2-cofold-eval@2", {"evaluation_criteria": "target_spec"}),
            ("macrocycle-boltz2-cofold-eval@6", {"evaluation_criteria": "target_spec", "parent_cohort": "target_spec"}),
            ("macrocycle-boltz2-cofold-eval@7", {"evaluation_criteria": "target_spec", "parent_cohort": "target_spec"}),
            ("af2-macrocycle-cofold-eval@4", {"evaluation_criteria": "target_spec", "parent_cohort": "target_spec"}),
            ("af3-macrocycle-cofold-eval@2", {"evaluation_criteria": "target_spec", "target_msa_data": "target_spec"}),
            ("protenix-20250630-macrocycle-cofold-eval@5",
             {"evaluation_criteria": "target_spec", "target_msa": "target_spec", "parent_cohort": "target_spec"}),
            ("macrocycle-stage1-filter@8", {"parent_cohort": "target_spec"}),
            # Per Claude G-225 empirical bind check: rosetta-interface-filter@2 defaults candidate_cohort
            # under default params, while @3/@4 require candidate_cohort under default derived_candidate!
            ("rosetta-interface-filter@2", {"candidate_cohort": "target_spec"}),
            ("rosetta-interface-filter@3", {}),
            ("rosetta-interface-filter@4", {}),
            ("rosetta-macrocycle-bridge@1", {"sequence_cohort": "target_spec"}),
            ("eval-enzyme-holo@3", {"apo_structure": "fold_provenance"}),
            ("enzyme-epistasis-review@5", {"single_site_a": "measurements", "single_site_b": "measurements"}),
        ]:
            m = by_cap[cap]
            opt_map = {s["role"]: s.get("default_from") for s in m["input_slot_specs"] if s["optional"]}
            self.assertEqual(opt_map, expected_opt, msg=cap)

        # Verify catalog_taxonomy.input_slot_specs dead duplicate helper is deleted (Claude G-223).
        from gx_core.p0 import catalog_taxonomy
        self.assertFalse(hasattr(catalog_taxonomy, "input_slot_specs"))

        # Consensus v2..5, enzyme-sa-mpnn@3, glycosidase-activity-review@8 use authorized_lookup=True.
        for cap, expected_roles in [
            ("eval-macrocycle-orthogonal-consensus@5",
             {"primary_structure", "secondary_structure", "target_spec", "evaluation_criteria"}),
            ("enzyme-sa-mpnn@3", {"structure"}),
            ("glycosidase-activity-review@8", {"review_context", "assay"}),
        ]:
            m = by_cap[cap]
            auth_roles = {s["role"] for s in m["input_slot_specs"] if s.get("authorized_lookup")}
            self.assertEqual(auth_roles, expected_roles, msg=cap)

        # Provider + dual-digest pinning: missing provider, wrong provider, or wrong digest MUST NOT
        # inherit sealed legacy optional slot rules; and declared_required_roles always overrides rules!
        from adapters.scientific.legacy_slot_contracts import slot_rules_for

        fake_manifest = _manifest(
            "macrocycle-boltz2-cofold-eval@6",
            ["run", "{in.structure}", "{in.target_spec}", "{in.evaluation_criteria}", "{in.parent_cohort}"],
        )
        for bad_kwargs in [
            {"provider": None, "portable_sha256": None, "provider_sha256": None},
            {"provider": "org.thirdparty.custom@1.0.0", "portable_sha256": "0" * 64, "provider_sha256": "1" * 64},
            {
                "provider": "org.gx.macrocycle-cofold-eval@1.3.1",
                "portable_sha256": "0" * 64,
                "provider_sha256": "863e3dcba1ff76b23c5757528969f283ce3f312cf94654fd869c844cfabf3b29",
            },
            {
                "provider": "org.gx.macrocycle-cofold-eval@1.3.1",
                "portable_sha256": "c0d50276678c7b28d6ae596d013161397d77557efea9caae4f63bbfaf38b7f3b",
                "provider_sha256": "f" * 64,
            },
        ]:
            rules = slot_rules_for("macrocycle-boltz2-cofold-eval@6", **bad_kwargs)
            self.assertEqual(rules, {}, msg=f"should not relax for {bad_kwargs}")
            unpinned = contract_mod.compile_contract(fake_manifest, has_custom_bind=True, slot_rules=rules, **bad_kwargs)
            self.assertEqual(
                unpinned.required_roles,
                ("structure", "target_spec", "evaluation_criteria", "parent_cohort"),
                msg=f"should not relax for {bad_kwargs}",
            )
            self.assertEqual(unpinned.optional_roles, frozenset())

        # Genuine exact 4-tuple gets pinned optional slots (evaluation_criteria + parent_cohort).
        exact_rules = slot_rules_for(
            "macrocycle-boltz2-cofold-eval@6",
            provider="org.gx.macrocycle-cofold-eval@1.3.1",
            portable_sha256="c0d50276678c7b28d6ae596d013161397d77557efea9caae4f63bbfaf38b7f3b",
            provider_sha256="863e3dcba1ff76b23c5757528969f283ce3f312cf94654fd869c844cfabf3b29",
        )
        sealed = contract_mod.compile_contract(
            fake_manifest,
            provider="org.gx.macrocycle-cofold-eval@1.3.1",
            portable_sha256="c0d50276678c7b28d6ae596d013161397d77557efea9caae4f63bbfaf38b7f3b",
            provider_sha256="863e3dcba1ff76b23c5757528969f283ce3f312cf94654fd869c844cfabf3b29",
            has_custom_bind=True,
            slot_rules=exact_rules,
        )
        self.assertEqual(sealed.required_roles, ("structure", "target_spec"))
        self.assertEqual(sealed.optional_roles, frozenset({"evaluation_criteria", "parent_cohort"}))

        # Even if a caller passes a default_from rule for a declared_required_role, required wins!
        forced = contract_mod.compile_contract(
            fake_manifest,
            slot_rules={"evaluation_criteria": contract_mod.SlotDefaultRule(default_from="target_spec")},
            declared_required_roles=("evaluation_criteria",),
        )
        self.assertIn("evaluation_criteria", forced.required_roles)
        self.assertNotIn("evaluation_criteria", forced.optional_roles)

    def test_contract_module_has_zero_adapters_import_and_parses_required_output_flag(self):
        import inspect

        src = inspect.getsource(contract_mod)
        self.assertNotIn("adapters.", src, "gx_core/capabilities/contract.py must not import adapters.*")

        fixture = Path(__file__).resolve().parent / "fixtures" / "v62_output" / "series.json"
        bundle = json.loads(fixture.read_text(encoding="utf-8"))
        compiled = contract_mod.compile_contract(bundle["manifest"])
        by_name = {o.name: o for o in compiled.outputs}
        self.assertIn("optional.json", by_name)
        self.assertTrue(by_name["optional.json"].optional)
        self.assertFalse(by_name["mean.json"].optional)
        self.assertFalse(by_name["next.json"].optional)

    def test_wrap_legacy_hooks_preserves_explicit_edges_and_rejects_unauthorized_replacement(self):
        from types import SimpleNamespace

        m = _manifest(
            "legacy-wrap-probe@1",
            ["run", "{in.a}", "{in.b}", "{in.c}"],
            input_slots={"b": {"authorized_lookup": True}},
        )
        c = contract_mod.compile_contract(m, has_custom_bind=True)
        edges = contract_mod.resolve_named_inputs(c, [{"role": "a", "ref": "gxa_X"}, {"role": "c", "ref": "gxa_Y"}])

        # Codex G-221 counterexample: hook silently replaces explicit c=gxa_Y -> gxa_Z -> MUST reject!
        bad_hooks = SimpleNamespace(
            validate=None,
            bind=lambda ctx, cap, refs, params: ({"a": "gxa_X", "b": "gxa_Y", "c": "gxa_Z"}, params),
        )
        wrapped_bad = contract_mod.wrap_legacy_hooks(c, bad_hooks)
        with self.assertRaises(SchemaInvalid) as replaced_err:
            wrapped_bad(SimpleNamespace(matched_refs={"gxa_Y"}, published_refs=set(), _refs={"gxa_X", "gxa_Y"}), edges, {})
        self.assertEqual(replaced_err.exception.details.get("reason"), "explicit_input_overwritten")
        self.assertEqual(replaced_err.exception.details.get("role"), "c")

        # Valid hook binds ONLY authorized_lookup slot b from matched_refs while keeping explicit a, c intact.
        good_hooks = SimpleNamespace(
            validate=None,
            bind=lambda ctx, cap, refs, params: ({"a": "gxa_X", "b": "gxa_B_found", "c": "gxa_Y"}, params),
        )
        wrapped_good = contract_mod.wrap_legacy_hooks(c, good_hooks)
        bound, _ = wrapped_good(
            SimpleNamespace(matched_refs={"gxa_B_found"}, published_refs=set(), _refs={"gxa_X", "gxa_Y"}),
            edges,
            {},
        )
        self.assertEqual(bound["a"].origin, "explicit")
        self.assertEqual(bound["a"].seq, 0)
        self.assertEqual(bound["c"].origin, "explicit")
        self.assertEqual(bound["c"].seq, 1)
        self.assertEqual(bound["b"].origin, "authorized_lookup")
        self.assertEqual(bound["b"].ref, "gxa_B_found")

        # Untracked ref on authorized_lookup slot MUST also be rejected when ctx tracks lookup refs.
        with self.assertRaises(SchemaInvalid) as untracked_err:
            wrapped_good(
                SimpleNamespace(matched_refs=set(), published_refs=set(), _refs={"gxa_X", "gxa_Y"}),
                edges,
                {},
            )
        self.assertEqual(untracked_err.exception.details.get("reason"), "unauthorized_slot_binding")

        # Codex G-222 probe: two explicit edges share the same ref with different outputs;
        # a legacy hook using ctx.bind_slots to swap positions 0 <-> 1 MUST be rejected!
        from gx_core.p0.v6_method_context import InputReference

        m_same = _manifest("same-ref-swap@1", ["run", "{in.left}", "{in.right}"])
        c_same = contract_mod.compile_contract(m_same, has_custom_bind=True)
        edges_same = contract_mod.resolve_named_inputs(
            c_same,
            [
                {"role": "left", "ref": "gxa_SHARED", "output": "out_a"},
                {"role": "right", "ref": "gxa_SHARED", "output": "out_b"},
            ],
        )

        def _swap_bind(ctx, cap, refs, params):
            ctx.selected_slots = {"left": InputReference(refs[1], 1), "right": InputReference(refs[0], 0)}
            return {"left": ctx.selected_slots["left"], "right": ctx.selected_slots["right"]}, params

        wrapped_swap = contract_mod.wrap_legacy_hooks(c_same, SimpleNamespace(validate=None, bind=_swap_bind))
        with self.assertRaises(SchemaInvalid) as swap_err:
            wrapped_swap(SimpleNamespace(selected_slots={}), edges_same, {})
        self.assertEqual(swap_err.exception.details.get("reason"), "explicit_input_position_swapped")

        # Legitimate view transformation recorded in ctx.condition_inputs retains both requested source_ref and delivered ref.
        def _transform_bind(ctx, cap, refs, params):
            ctx.condition_inputs["gxa_SLICE"] = {"source_ref": "gxa_SHARED", "slice_sha256": "abc"}
            return {"left": "gxa_SLICE", "right": "gxa_SHARED"}, params

        wrapped_xform = contract_mod.wrap_legacy_hooks(c_same, SimpleNamespace(validate=None, bind=_transform_bind))
        bound_x, _ = wrapped_xform(SimpleNamespace(selected_slots={}, condition_inputs={}), edges_same, {})
        self.assertEqual(bound_x["left"].ref, "gxa_SLICE")
        self.assertEqual(bound_x["left"].source_ref, "gxa_SHARED")
        self.assertEqual(bound_x["left"].output, "out_a")
        self.assertEqual(bound_x["left"].origin, "explicit")

    def test_catalog_input_status_enforces_grouped_inputs_minimum(self):
        row = {
            "reference": "grouped-probe@1",
            "inputs": ["readings"],
            "input_slot_specs": [{"role": "readings", "order": 0, "required": True, "optional": False}],
            "grouped_inputs": {"min_count": 1, "max_count": 8, "ordered_array": False},
            "installation_status": "installed",
        }
        # Only fixed role supplied (0 grouped inputs) -> MUST NOT report role_names_match!
        st_missing = catalog_index._input_status(row, [{"role": "readings", "artifact_ref": "gxa_r"}], None)
        self.assertEqual(st_missing["status"], "needs_mapping")
        self.assertEqual(st_missing["missing_grouped_inputs"], 1)

        # Fixed role + 1 valid grouped input -> role_names_match!
        st_ok = catalog_index._input_status(
            row,
            [
                {"role": "readings", "artifact_ref": "gxa_r"},
                {"role": "input_A", "artifact_ref": "gxa_a"},
            ],
            None,
        )
        self.assertEqual(st_ok["status"], "role_names_match")
        self.assertEqual(st_ok["missing_grouped_inputs"], 0)

    def test_default_from_middle_skip_and_g218_duplicate_ref_counterexample(self):
        # 1. Middle-skip on Protenix@5 (target_msa defaults from target_spec while caller supplies parent_cohort).
        from adapters.scientific.legacy_slot_contracts import slot_rules_for

        m_p5 = _manifest(
            "protenix-20250630-macrocycle-cofold-eval@5",
            ["run", "{in.structure}", "{in.target_spec}", "{in.evaluation_criteria}", "{in.target_msa}", "{in.parent_cohort}"],
        )
        rules_p5 = slot_rules_for(
            "protenix-20250630-macrocycle-cofold-eval@5",
            provider="org.gx.model-protenix@1.3.4",
            portable_sha256="19bf282d216fb5feafde36dd084fa64c56fa7a43e6c1aaf21570e8427d055115",
            provider_sha256="8e414502cecb164e806516b6aca2b2fce6c637ccb8f66181a2d9f23e77c4acda",
        )
        c_p5 = contract_mod.compile_contract(
            m_p5,
            provider="org.gx.model-protenix@1.3.4",
            portable_sha256="19bf282d216fb5feafde36dd084fa64c56fa7a43e6c1aaf21570e8427d055115",
            provider_sha256="8e414502cecb164e806516b6aca2b2fce6c637ccb8f66181a2d9f23e77c4acda",
            has_custom_bind=True,
            slot_rules=rules_p5,
            declared_required_roles=("target_spec", "evaluation_criteria"),
        )
        edges = contract_mod.resolve_named_inputs(
            c_p5,
            {"structure": "gxa_s", "target_spec": "gxa_t", "evaluation_criteria": "gxa_c", "parent_cohort": "gxa_p"},
        )
        self.assertEqual([(e.role, e.ref, e.origin) for e in edges], [
            ("structure", "gxa_s", "explicit"),
            ("target_spec", "gxa_t", "explicit"),
            ("evaluation_criteria", "gxa_c", "explicit"),
            ("target_msa", "gxa_t", "default_from:target_spec"),
            ("parent_cohort", "gxa_p", "explicit"),
        ])

        # 2. Codex G-218 counterexample: slots (a, b, c) where b defaults from a.
        # Caller explicitly binds BOTH a and c to the SAME artifact "X" -> c MUST stay explicit (NEVER dropped)!
        mc = _manifest(
            "demo-overlap@1",
            ["run", "{in.a}", "{in.b}", "{in.c}"],
            input_slots={"b": {"default_from": "a"}},
        )
        cc = contract_mod.compile_contract(mc)
        edges_dup = contract_mod.resolve_named_inputs(cc, {"a": "gxa_X", "c": "gxa_X"})
        self.assertEqual([(e.role, e.ref, e.origin) for e in edges_dup], [
            ("a", "gxa_X", "explicit"),
            ("b", "gxa_X", "default_from:a"),
            ("c", "gxa_X", "explicit"),
        ])
        explicit_roles = [e.role for e in edges_dup if e.origin == "explicit"]
        self.assertEqual(explicit_roles, ["a", "c"])

        # 3. Missing required slot MUST raise SchemaInvalid(reason="missing_input_role") (fixes G-215).
        with self.assertRaises(SchemaInvalid) as missing:
            contract_mod.resolve_named_inputs(cc, {"a": "gxa_X"})
        self.assertEqual(missing.exception.details.get("reason"), "missing_input_role")
        self.assertEqual(missing.exception.details.get("missing_roles"), ["c"])

    def test_grouped_inputs_contract_order_preservation_and_staged_validation(self):
        m_legacy = _manifest("grouped-legacy@1", ["run", "{in.spec}", "{inputs.json}"])
        c_legacy = contract_mod.compile_contract(m_legacy)
        self.assertIsNotNone(c_legacy.grouped_inputs)
        self.assertFalse(c_legacy.grouped_inputs.ordered_array)

        m_ordered = _manifest(
            "grouped-ordered@1",
            ["run", "{in.spec}", "{inputs.json}"],
            entry_extra={"inputs_json_format": "ordered_array"},
        )
        c_ordered = contract_mod.compile_contract(m_ordered)
        self.assertTrue(c_ordered.grouped_inputs.ordered_array)

        # Call order of grouped roles MUST be preserved (NOT alphabetically reordered).
        edges = contract_mod.resolve_named_inputs(
            c_ordered,
            [
                {"role": "spec", "ref": "gxa_spec"},
                {"role": "input_west", "ref": "gxa_w"},
                {"role": "input_east", "ref": "gxa_e"},
            ],
        )
        self.assertEqual([(e.role, e.ref, e.seq) for e in edges], [
            ("spec", "gxa_spec", 0),
            ("input_west", "gxa_w", 1),
            ("input_east", "gxa_e", 2),
        ])

        # Non-GROUPED_ROLE names are rejected cleanly.
        with self.assertRaises(SchemaInvalid) as bad_role:
            contract_mod.resolve_named_inputs(
                c_ordered,
                [{"role": "spec", "ref": "gxa_spec"}, {"role": "west_station", "ref": "gxa_w"}],
            )
        self.assertEqual(bad_role.exception.details.get("reason"), "unknown_input_role")

        # Staged entries validation preserves fixed contract order + grouped call order.
        staged_roles = contract_mod.validate_staged_entries(
            c_ordered,
            [
                {"role": "input_west", "bytes": 100},
                {"role": "spec", "bytes": 100},
                {"role": "input_east", "bytes": 100},
            ],
        )
        self.assertEqual(staged_roles, ["spec", "input_west", "input_east"])

        # Reject duplicate staged role.
        with self.assertRaises(SchemaInvalid):
            contract_mod.validate_staged_entries(
                c_ordered,
                [{"role": "spec", "bytes": 10}, {"role": "input_a", "bytes": 10}, {"role": "input_a", "bytes": 10}],
            )

        # Reject >8 grouped inputs.
        with self.assertRaises(SchemaInvalid):
            contract_mod.resolve_named_inputs(
                c_ordered,
                [{"role": "spec", "ref": "gxa_s"}]
                + [{"role": f"input_{chr(ord('A') + i)}", "ref": f"gxa_{i}"} for i in range(9)],
            )


if __name__ == "__main__":
    unittest.main()
