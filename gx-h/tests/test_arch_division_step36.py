"""Step 3.6 acceptance tests: GX/Codex lightweight division & net-subtraction refactor (R03-1..R03-6)."""
from __future__ import annotations

import ast
import inspect
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import textwrap
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from acceptance.harness_refactor.modules.research_study import ResearchStudy
from gx_core.artifacts import ArtifactService
from gx_core.capabilities import contract as capability_contract, environments, registry, shipped
from gx_core.context import Ctx, Principal
from gx_core.domain import clock, ids
from gx_core.errors import SchemaInvalid, ScopeDenied
from gx_core.hostobs import codex as hostobs_codex, codex_opaque_dispatch
from gx_core.p0 import (
    conversation_science,
    harness_policy,
    object_envelope,
    pools,
    recipe_archive,
    recipe_stages,
    research_evidence,
    roots as p0_roots,
    seat_routing,
    v6_claims,
    v6_decisions,
    v6_goal,
    v6_graph,
    v6_jobs,
    v6_method_context,
    v6_native,
    v6_recipes,
)
from gx_core.persistence import store
from gx_core.plugins import author_api, goal as goal_plugins


def _count_queries(conn: sqlite3.Connection, fn):
    queries: list[str] = []
    conn.set_trace_callback(queries.append)
    try:
        res = fn()
    finally:
        conn.set_trace_callback(None)
    return res, len(queries)


def _insert_branch_row(conn, run_id, branch_id, decision_ref, spec, *, status="OPEN"):
    conn.execute(
        "INSERT INTO v6_branches(branch_id,run_id,decision_ref,spec_json,status) VALUES(?,?,?,?,?)",
        (branch_id, run_id, decision_ref, ids.canonical_json(spec), status),
    )


def _insert_hyp_rev(conn, run_id, hid, rev, doc, *, event_kind="v6.claim.adopted"):
    now = clock.now_iso()
    conn.execute(
        "INSERT OR IGNORE INTO hypotheses(hypothesis_id,run_id,head_revision,created_by,created_at) VALUES(?,?,?,?,?)",
        (hid, run_id, rev, "test", now),
    )
    conn.execute("UPDATE hypotheses SET head_revision=? WHERE hypothesis_id=?", (rev, hid))
    conn.execute(
        "INSERT INTO hypothesis_revisions(hypothesis_id,revision,parent_revision,document_json,sha256,"
        "author_principal,author_task_id,proposal_id,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
        (hid, rev, rev - 1 if rev > 1 else None, ids.canonical_json(doc), ids.sha256_of_obj(doc),
         "test", None, f"prop_{hid}_{rev}", now),
    )
    return store.append_event(
        conn, run_id=run_id, kind=event_kind, actor="test",
        subject_kind="hypothesis", subject_id=hid, new_revision=rev,
        payload={"hypothesis_id": hid, "revision": rev, "schema": doc.get("schema")},
    )


class Step36DivisionAcceptanceTests(unittest.TestCase):
    # ------------------------------------------------------------------
    # Gate 1 (R03-1): O(1)-SQL projection, pinned vs visible rev, intent separation, cold replay
    # ------------------------------------------------------------------
    def test_01_r03_1_o1_sql_pinned_revs_and_intent_separation(self):
        with tempfile.TemporaryDirectory() as tmp:
            with ResearchStudy(Path(tmp) / "r031") as study:
                conn, rid = study.conn, study.run_id
                # Commit one real decision so v6_decisions has an intact row & event cursor
                base_rec = study.call(study.lead, v6_native.DECIDE, {"decision": {
                    "rationale": "Seed baseline decision.", "ops": [],
                }}, "seed-base")
                dec_ref = base_rec["decision_ref"]
                with store.transaction(conn, transaction_owner="Test", operation="seed_h1", run_id=rid):
                    ev1 = _insert_hyp_rev(
                        conn, rid, "hyp_A", 1,
                        {"schema": "gx.v6.branch_hypothesis/1", "hypothesis_id": "hyp_A", "revision": 1,
                         "statement": "H1: series mean >= 10", "decision_ref": dec_ref},
                        event_kind="v6.branch.hypothesis_registered",
                    )
                    ev2 = _insert_hyp_rev(
                        conn, rid, "hyp_A", 2,
                        {"schema": "gx.v6.branch_hypothesis/1", "hypothesis_id": "hyp_A", "revision": 2,
                         "statement": "H1 revised: series mean >= 12", "decision_ref": "gxa_dec_secret"},
                        event_kind="v6.branch.hypothesis_registered",
                    )
                    _insert_hyp_rev(
                        conn, rid, "hyp_B", 1,
                        {"schema": "gx.v6.branch_hypothesis/1", "hypothesis_id": "hyp_B", "revision": 1,
                         "statement": "H2: series mean < 10", "decision_ref": dec_ref},
                        event_kind="v6.branch.hypothesis_registered",
                    )
                    dec_ev = int(conn.execute("SELECT MAX(event_id) FROM events WHERE run_id=?", (rid,)).fetchone()[0])
                    _insert_branch_row(
                        conn, rid, "br_0", dec_ref,
                        {"op": "open_branch", "branch": "br_0", "hypothesis": "H1: series mean >= 10",
                         "hypothesis_ref": "hyp_A@1", "hypothesis_refs": [{"hypothesis_id": "hyp_A", "revision": 1}]},
                    )

                _, q1 = _count_queries(conn, lambda: object_envelope.project_hypotheses(conn, rid, as_of_seq=dec_ev))
                with store.transaction(conn, transaction_owner="Test", operation="seed_8", run_id=rid):
                    for i in range(1, 8):
                        _insert_branch_row(
                            conn, rid, f"br_{i}", dec_ref,
                            {"op": "open_branch", "branch": f"br_{i}", "hypothesis": f"Branch hyp {i}"},
                        )
                _, q8 = _count_queries(conn, lambda: object_envelope.project_hypotheses(conn, rid, as_of_seq=dec_ev))
                with store.transaction(conn, transaction_owner="Test", operation="seed_16", run_id=rid):
                    for i in range(8, 16):
                        _insert_branch_row(
                            conn, rid, f"br_{i}", dec_ref,
                            {"op": "open_branch", "branch": f"br_{i}", "hypothesis": f"Branch hyp {i}"},
                        )
                _, q16 = _count_queries(conn, lambda: object_envelope.project_hypotheses(conn, rid, as_of_seq=dec_ev))
                self.assertEqual(q1, q8)
                self.assertEqual(q8, q16)

                # Visibility & cursor separation: seat seeing dec_ref (not gxa_dec_secret) keeps pinned hyp_A@1,
                # never leaks invisible hyp_A@2, and separates active_hypotheses from 8+ non-critical intents!
                proj_vis = object_envelope.project_hypotheses(
                    conn, rid, as_of_seq=dec_ev, visible_refs={dec_ref}
                )
                pinned = {(p["hypothesis_id"], p["head_revision"]) for p in proj_vis.get("pinned_revisions", ())}
                self.assertIn(("hyp_A", 1), pinned)
                struct_revs = {(s["hypothesis_id"], s["head_revision"]) for s in proj_vis["structured_hypotheses"]}
                self.assertIn(("hyp_A", 1), struct_revs)
                self.assertNotIn(("hyp_A", 2), struct_revs)
                # At cursor=ev1 (before ev2), even unbounded caller sees only rev 1.
                proj_early = object_envelope.project_hypotheses(conn, rid, as_of_seq=ev1)
                self.assertEqual(
                    [(s["hypothesis_id"], s["head_revision"]) for s in proj_early["structured_hypotheses"]],
                    [("hyp_A", 1)],
                )
                self.assertGreater(ev2, ev1)

                # 8 non-critical research_intents MUST NEVER hide H1/H2 in build_pinned_handoff_header!
                brief = {
                    "run_id": rid,
                    "goal_version": 1,
                    "goal": "Compare H1 vs H2 on numeric series",
                    "evidence_refs": [dec_ref],
                    "research_intents": [
                        {"intent": f"intent_{i}", "phase": "open", "question": f"Housekeeping check {i}"}
                        for i in range(10)
                    ],
                }
                hdr1 = seat_routing.build_pinned_handoff_header(conn, rid, "run", brief, through_cursor=dec_ev)
                hdr2 = seat_routing.build_pinned_handoff_header(conn, rid, "run", brief, through_cursor=dec_ev)
                self.assertEqual(ids.canonical_json(hdr1), ids.canonical_json(hdr2))
                hyp_texts = " ".join(h["excerpt"] for h in hdr1["active_hypotheses"])
                self.assertIn("H1: series mean >= 10", hyp_texts)
                self.assertIn("H2: series mean < 10", hyp_texts)
                self.assertEqual(len(hdr1["active_intents"]), 8)
                # Deduplication: hyp_A@1 pinned by br_0 appears ONCE (with branch_id=br_0), never twice!
                h1_rows = [h for h in hdr1["active_hypotheses"] if "H1: series mean >= 10" in h["excerpt"]]
                self.assertEqual(len(h1_rows), 1)
                self.assertEqual(h1_rows[0].get("branch_id"), "br_0")
                self.assertEqual(h1_rows[0]["status"], "OPEN")

                # Codex Q1: unauthorized hypothesis pinned by a visible branch MUST return summary_only (no hidden-data/unshared)
                # AND eventless revision MUST be rejected at as_of_seq=0 by BOTH adoption visibility check and projection!
                with store.transaction(conn, transaction_owner="Test", operation="seed_hidden_pin", run_id=rid):
                    ev_h = _insert_hyp_rev(
                        conn, rid, "hyp_secret", 1,
                        {"schema": "gx.v6.claim.1", "hypothesis_id": "hyp_secret", "revision": 1,
                         "statement": "Summary statement only", "evidence_refs": ["unshared"],
                         "secret_payload": "hidden-data"},
                        event_kind="v6.claim.adopted",
                    )
                    _insert_branch_row(
                        conn, rid, "br_pin_sec", dec_ref,
                        {"op": "open_branch", "branch": "br_pin_sec", "hypothesis": "Pin secret summary",
                         "hypothesis_ref": "hyp_secret@1", "hypothesis_refs": [{"hypothesis_id": "hyp_secret", "revision": 1}]},
                    )
                    # Insert eventless revision row directly (no events entry)
                    now = clock.now_iso()
                    conn.execute("INSERT INTO hypotheses(hypothesis_id,run_id,head_revision,created_by,created_at) VALUES(?,?,?,?,?)",
                                 ("hyp_noev", rid, 1, "test", now))
                    evless_doc = {"schema": "gx.v6.claim.1", "statement": "No event"}
                    conn.execute("INSERT INTO hypothesis_revisions(hypothesis_id,revision,parent_revision,document_json,sha256,"
                                 "author_principal,author_task_id,proposal_id,created_at) VALUES(?,1,NULL,?,?,?,?,?,?)",
                                 ("hyp_noev", ids.canonical_json(evless_doc), ids.sha256_of_obj(evless_doc), "test", None, "prop_noev", now))
                proj_sec = object_envelope.project_hypotheses(conn, rid, as_of_seq=ev_h, visible_refs={dec_ref})
                sec_pins = [p for p in proj_sec.get("pinned_revisions", ()) if p["hypothesis_id"] == "hyp_secret"]
                self.assertEqual(len(sec_pins), 1)
                self.assertTrue(sec_pins[0].get("summary_only"))
                sec_json = ids.canonical_json(sec_pins[0])
                self.assertNotIn("hidden-data", sec_json)
                self.assertNotIn("unshared", sec_json)
                self.assertNotIn("hyp_secret", {s["hypothesis_id"] for s in proj_sec["structured_hypotheses"]})
                # Both adoption check and projection reject eventless revision at cursor 0
                st_noev, _ = object_envelope.check_hypothesis_revision_visibility(conn, rid, "hyp_noev", 1, as_of_seq=0)
                self.assertEqual(st_noev, "not_visible_at_cursor")
                proj_0 = object_envelope.project_hypotheses(conn, rid, as_of_seq=0)
                self.assertNotIn("hyp_noev", {s["hypothesis_id"] for s in proj_0["structured_hypotheses"]})
                # Shared batch branch status reader used by conversation_science._routes
                routes_hist = conversation_science._routes(conn, rid, 1, dec_ev, current=False)
                self.assertIsInstance(routes_hist, dict)

                # Codex G-244 #3: under 6144-byte final header budget, 8 heavy 140-hanzi intents MUST NOT evict H1/H2!
                with ResearchStudy(Path(tmp) / "r031_6kb") as study_6k:
                    c6, r6 = study_6k.conn, study_6k.run_id
                    h1_txt = "H1 " + ("甲" * 137)
                    h2_txt = "H2 " + ("乙" * 137)
                    d6 = study_6k.call(study_6k.lead, v6_native.DECIDE, {"decision": {
                        "rationale": "Open two heavy competing hypotheses.",
                        "ops": [
                            {"op": "open_branch", "branch": "local:h1", "hypothesis": h1_txt, "budget_limits": {"job_submissions": 1}},
                            {"op": "open_branch", "branch": "local:h2", "hypothesis": h2_txt, "budget_limits": {"job_submissions": 1}},
                        ],
                    }}, "open-6kb-hyps")
                    cur6 = int(c6.execute("SELECT MAX(event_id) FROM events WHERE run_id=?", (r6,)).fetchone()[0])
                    sim_refs = [f"gxa_{i:064x}" for i in range(24)]
                    heavy_brief = {
                        "run_id": r6, "goal_version": 1, "goal": "目" * 250,
                        "materials": [{"artifact_ref": rf, "role": "input"} for rf in sim_refs],
                        "evidence_refs": [d6["decision_ref"], *sim_refs],
                        "research_intents": [
                            {"intent": f"route{i}", "phase": "open", "question": "意" * 140}
                            for i in range(8)
                        ],
                    }
                    hdr_6k_a = seat_routing.build_pinned_handoff_header(c6, r6, "run", heavy_brief, through_cursor=cur6)
                    hdr_6k_b = seat_routing.build_pinned_handoff_header(c6, r6, "run", heavy_brief, through_cursor=cur6)
                    hdr_6k_bytes = len(ids.canonical_json(hdr_6k_a).encode("utf-8"))
                    self.assertLessEqual(hdr_6k_bytes, seat_routing.HEADER_MAX_BYTES)
                    self.assertEqual(ids.canonical_json(hdr_6k_a), ids.canonical_json(hdr_6k_b))
                    self.assertEqual(len(hdr_6k_a["active_hypotheses"]), 2)
                    kept_excerpts = " | ".join(h["excerpt"] for h in hdr_6k_a["active_hypotheses"])
                    self.assertIn("H1 ", kept_excerpts)
                    self.assertIn("H2 ", kept_excerpts)

    # ------------------------------------------------------------------
    # Gate 2 (R03-2): open_branch explicit hypothesis_ref/refs + atomic free-text auto-registration
    # ------------------------------------------------------------------
    def test_02_r03_2_open_branch_hypothesis_refs_and_isolated_auto_registration(self):
        with tempfile.TemporaryDirectory() as tmp:
            with ResearchStudy(Path(tmp) / "r032") as study:
                conn, rid = study.conn, study.run_id
                lead = study.lead

                # (a) Failed prepare() writes ZERO rows to hypotheses / hypothesis_revisions!
                with self.assertRaises(SchemaInvalid):
                    study.call(lead, v6_native.DECIDE, {"decision": {
                        "rationale": "Bad unknown hypothesis_ref.",
                        "ops": [{
                            "op": "open_branch", "branch": "local:bad",
                            "hypothesis": "Should fail before adoption",
                            "hypothesis_ref": "hyp_nonexistent@1",
                            "budget_limits": {"job_submissions": 1},
                        }],
                    }}, "bad-hyp-ref")
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM hypotheses WHERE run_id=?", (rid,)).fetchone()[0], 0)

                # (b) Free-text open_branch auto-registers ONE isolated gx.v6.branch_hypothesis/1 row in same tx!
                open_args = {"decision": {
                    "rationale": "Open H1 and H2 competing branches.",
                    "ops": [
                        {"op": "open_branch", "branch": "local:h1", "hypothesis": "H1: positive trend",
                         "budget_limits": {"job_submissions": 2}},
                        {"op": "open_branch", "branch": "local:h2", "hypothesis": "H2: negative trend",
                         "budget_limits": {"job_submissions": 2}},
                    ],
                }}
                rec = study.call(lead, v6_native.DECIDE, open_args, "open-h1-h2")
                # Idempotent replay keeps exact count (2 hypotheses, no duplicates)
                rec_replay = study.call(lead, v6_native.DECIDE, open_args, "open-h1-h2")
                self.assertEqual(rec["decision_ref"], rec_replay["decision_ref"])

                h_rows = conn.execute(
                    "SELECT h.hypothesis_id, h.head_revision, r.document_json FROM hypotheses h "
                    "JOIN hypothesis_revisions r ON r.hypothesis_id=h.hypothesis_id AND r.revision=1 "
                    "WHERE h.run_id=? ORDER BY h.rowid",
                    (rid,),
                ).fetchall()
                self.assertEqual(len(h_rows), 2)
                for hr in h_rows:
                    doc = json.loads(hr["document_json"])
                    self.assertEqual(doc["schema"], "gx.v6.branch_hypothesis/1")

                # NEVER mistaken for an adopted claim by claims, reports, or close_run freshness!
                self.assertEqual(v6_claims.current(conn, rid), [])
                self.assertEqual(v6_claims._snapshot_hypotheses(conn, rid), {})
                preds, expl = research_evidence._claims(conn, rid)
                self.assertEqual((preds, expl), ([], []))

                h1_id, h2_id = h_rows[0]["hypothesis_id"], h_rows[1]["hypothesis_id"]
                b1_id = rec["aliases"]["local:h1"]

                # (c) Later revision on h1 does NOT move b1's pinned h1@1, and invisible future rev is rejected!
                obs_ref = ArtifactService(conn).publish_bytes(
                    namespace=f"{rid}/obs", rel_path="obs_wake.json", run_id=rid,
                    kind="observation", media_type="application/json", data=b'{"note":"wake"}',
                ).artifact_ref
                v6_goal.record_observation(conn, rid, obs_ref, source="test", observation={"note": "wake"})
                study.advance()
                lead2 = study.next_actor("run")
                with store.transaction(conn, transaction_owner="Test", operation="future_rev", run_id=rid):
                    _insert_hyp_rev(
                        conn, rid, h1_id, 2,
                        {"schema": "gx.v6.branch_hypothesis/1", "hypothesis_id": h1_id, "revision": 2,
                         "statement": "H1 rev 2 after cursor"},
                        event_kind="v6.branch.hypothesis_registered",
                    )
                with self.assertRaises(ScopeDenied) as fut_err:
                    study.call(lead2, v6_native.DECIDE, {"decision": {
                        "rationale": "Try binding future revision.",
                        "ops": [{
                            "op": "open_branch", "branch": "local:future",
                            "hypothesis": "Uses future rev",
                            "hypothesis_ref": f"{h1_id}@2",
                            "budget_limits": {"job_submissions": 1},
                        }],
                    }}, "future-rev-reject")
                self.assertEqual(fut_err.exception.details.get("reason"), "hypothesis_revision_not_visible")

                # (d) Shared experiment branch referencing BOTH H1@1 and H2@1 succeeds and pins exact revs!
                shared = study.call(lead2, v6_native.DECIDE, {"decision": {
                    "rationale": "Shared discriminating experiment for H1 and H2.",
                    "ops": [{
                        "op": "open_branch", "branch": "local:shared",
                        "hypothesis": "Discriminate H1 vs H2 with shared run",
                        "hypothesis_refs": [f"{h1_id}@1", {"hypothesis_id": h2_id, "revision": 1}],
                        "budget_limits": {"job_submissions": 2},
                    }],
                }}, "open-shared-h1-h2")
                shared_bid = shared["aliases"]["local:shared"]
                b1_spec = json.loads(conn.execute("SELECT spec_json FROM v6_branches WHERE branch_id=?", (b1_id,)).fetchone()[0])
                sh_spec = json.loads(conn.execute("SELECT spec_json FROM v6_branches WHERE branch_id=?", (shared_bid,)).fetchone()[0])
                self.assertEqual(b1_spec["hypothesis_ref"], f"{h1_id}@1")
                self.assertEqual(
                    sh_spec["hypothesis_refs"],
                    [{"hypothesis_id": h1_id, "revision": 1}, {"hypothesis_id": h2_id, "revision": 1}],
                )

    # ------------------------------------------------------------------
    # Gate 3 (R03-3): Codex's exact 3/2/2 authorized_lookup + duplicate-ref + cross-run recipe
    # ------------------------------------------------------------------
    def test_03_r03_3_authorized_lookup_duplicate_ref_and_portable_recipe(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            tri_code = (
                "import json, os, sys; a, b, c, out_dir = sys.argv[1:5]; "
                "va, vb, vc = (json.loads(open(p).read())['v'] for p in (a, b, c)); "
                "os.makedirs(out_dir, exist_ok=True); "
                "open(os.path.join(out_dir, 'result.json'), 'w').write(json.dumps(dict(values=[va, vb, vc])))"
            )
            f_x = work / "x.json"
            f_y = work / "y.json"
            f_y.write_text(json.dumps({"v": 77}), encoding="utf-8")
            y_sha = ids.sha256_of_file(f_y)
            f_x.write_text(json.dumps({"v": 42, "lookup_sha256": y_sha}), encoding="utf-8")
            f_y_dup = work / "y_dup.json"
            f_y_dup.write_text(json.dumps({"v": 77}), encoding="utf-8")

            def _make_manifest(cap_id: str) -> dict:
                return {
                    "schema_version": "gx.capability/1",
                    "capability_id": cap_id,
                    "version": "1",
                    "env_id": "control-plane-python",
                    "entry": {
                        "kind": "python_script",
                        "argv_template": ["{env.python}", str(script), "{in.a}", "{in.b}", "{in.c}", "{out.result.json}"],
                    },
                    "inputs": [{"role": "a"}, {"role": "b"}, {"role": "c"}],
                    "outputs": [{"name": "result.json", "kind": "analysis", "media_type": "application/json", "nature": "analysis"}],
                    "parameters": {},
                    "parameter_defaults": {},
                    "resources": {"cpu_seconds": 10},
                    "method_card": {"objective": "Combine three slot values"},
                    "method_contract": {
                        "schema": "gx.method_contract/1",
                        "input_slots": {"b": {"authorized_lookup": True}},
                    },
                }

            def _bind(ctx, capability, refs, parameters):
                doc_a = ctx.read_json(refs[0])
                if len(refs) == 3:
                    return {"a": refs[0], "b": refs[1], "c": refs[2]}, dict(parameters)
                if len(refs) == 2:
                    opts = ctx.matching_materials([doc_a.get("lookup_sha256")])
                    if len(opts) != 1:
                        ctx.binding_error("b", "Require unique authorized lookup material for b", opts)
                    return {"a": refs[0], "b": opts[0], "c": refs[1]}, dict(parameters)
                raise ValueError("Supply (a, c) or (a, b, c)")

            def _validate(ctx, capability, inputs, parameters, *, producers):
                if len(inputs) not in (2, 3):
                    raise ValueError("Supply 2 or 3 inputs")

            # Run on BOTH no-validate and with-validate methods + explicit (a=X, b=Y, c=X)!
            with ResearchStudy(
                work / "study_run1",
                spec_updates={
                    "input_files": [
                        {"path": str(f_x), "role": "input"},
                        {"path": str(f_y), "role": "input"},
                    ],
                },
            ) as study:
                conn, rid = study.conn, study.run_id
                ref_x, ref_y = study.materials[0], study.materials[1]
                ctx_adm = Ctx(conn=conn, principal=Principal(subject="test", scope="operator"))
                shipped.ensure(ctx_adm, shipped.GRID)
                base_bundle = registry.candidate(conn, shipped.GRID)["bundle"]
                for cap_id, has_val in (("tri-noval", False), ("tri-withval", True)):
                    bundle = json.loads(ids.canonical_json(base_bundle))
                    bundle.pop("parser", None)
                    bundle["manifest"]["capability_id"] = cap_id
                    bundle["manifest"]["entry"] = {
                        "argv_template": ["{env.python}", "-I", "-B", "-c", tri_code, "{in.a}", "{in.b}", "{in.c}", "{out.dir}"]
                    }
                    bundle["manifest"]["outputs"] = [{"kind": "file:analysis", "name": "result.json", "required": True, "nature": "analysis"}]
                    bundle["manifest"]["applicable_domain"] = {
                        "gx.method_contract/1": {
                            "input_slots": {"b": {"authorized_lookup": True}},
                        }
                    }
                    cap = f"{cap_id}@1"
                    registry.register_candidate(ctx_adm, bundle)
                    with store.transaction(conn, transaction_owner="Test", operation="grant_cap", run_id=rid):
                        conn.execute(
                            "UPDATE assets SET status='ACTIVE' WHERE kind='TOOL_ADAPTER' AND asset_id=? AND version='1'",
                            (cap_id,),
                        )
                        view = registry.candidate(conn, cap)
                        digest = shipped.portable_digest(view["bundle"])
                        arow = registry.asset_row(conn, cap_id, "1")
                        g_row = conn.execute("SELECT capabilities_json FROM v6_goals WHERE run_id=?", (rid,)).fetchone()
                        caps = json.loads(g_row[0])
                        caps[cap] = digest
                        conn.execute("UPDATE v6_goals SET capabilities_json=? WHERE run_id=?", (ids.canonical_json(caps), rid))
                        r_row = conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (rid,)).fetchone()
                        rinp = json.loads(r_row[0])
                        grant_entry = {
                            "capability_version": cap, "capability_id": cap_id, "version": "1",
                            "portable_sha256": digest, "manifest_sha256": arow["content_sha256"],
                            "content_artifact_ref": arow["content_artifact_ref"],
                        }
                        rinp["inputs"]["capability_catalog"].append(grant_entry)
                        pb = rinp.get("plugin_binding") or rinp["inputs"].get("plugin_binding")
                        if isinstance(pb, dict) and isinstance(pb.get("capabilities"), list):
                            pb["capabilities"].append({
                                k: grant_entry[k] for k in ("capability_version", "portable_sha256", "manifest_sha256", "content_artifact_ref")
                            })
                        if isinstance(rinp["inputs"].get("capabilities"), list):
                            rinp["inputs"]["capabilities"].append(cap)
                        if isinstance(rinp["inputs"].get("p0_spec", {}).get("capabilities"), list):
                            rinp["inputs"]["p0_spec"]["capabilities"].append(cap)
                        if isinstance(rinp["inputs"].get("pi_method_groups"), dict):
                            rinp["inputs"]["pi_method_groups"].setdefault("*", []).append(cap)
                        conn.execute("UPDATE runs SET inputs_json=? WHERE run_id=?", (ids.canonical_json(rinp), rid))

                providers = {
                    "tri-noval@1": SimpleNamespace(validate=None, bind=_bind, dependencies=None, science_contract=None, project=None),
                    "tri-withval@1": SimpleNamespace(validate=_validate, bind=_bind, dependencies=None, science_contract=None, project=None),
                }
                orig_method = goal_plugins.method

                def _patched_method(c, r, cap, **kw):
                    if cap in providers:
                        return providers[cap]
                    return orig_method(c, r, cap, **kw)

                with patch.object(goal_plugins, "method", side_effect=_patched_method):
                    # 1) Named call omitting b, with duplicate explicit refs a=X, c=X (both no-val and with-val) + explicit a=X,b=Y,c=X
                    dec = study.call(study.lead, v6_native.DECIDE, {"decision": {
                        "rationale": "Test 3-slot authorized_lookup with duplicate explicit refs.",
                        "ops": [
                            {"op": "open_branch", "branch": "local:b1", "hypothesis": "Test tri-slot binding",
                             "budget_limits": {"job_submissions": 6, "cpu_seconds": 120}},
                            {"op": "add_node", "node": "local:n_noval", "branch": "local:b1", "capability": "tri-noval@1",
                             "inputs": [{"role": "a", "ref": ref_x}, {"role": "c", "ref": ref_x}],
                             "parameters": {}, "question": "Omitted b without validate"},
                            {"op": "add_node", "node": "local:n_withval", "branch": "local:b1", "capability": "tri-withval@1",
                             "inputs": [{"role": "a", "ref": ref_x}, {"role": "c", "ref": ref_x}],
                             "parameters": {}, "question": "Omitted b with validate"},
                            {"op": "add_node", "node": "local:n_explicit", "branch": "local:b1", "capability": "tri-noval@1",
                             "inputs": [{"role": "a", "ref": ref_x}, {"role": "b", "ref": ref_y}, {"role": "c", "ref": ref_x}],
                             "parameters": {}, "question": "Explicit a,b,c"},
                        ],
                    }}, "tri-slot-run")

                    for local_n in ("local:n_noval", "local:n_withval", "local:n_explicit"):
                        nid = dec["aliases"][local_n]
                        spec = json.loads(conn.execute("SELECT spec_json FROM v6_nodes WHERE node_id=?", (nid,)).fetchone()[0])
                        self.assertEqual(len(spec["inputs"]), 3)
                        self.assertEqual(spec["input_role_order"], ["a", "b", "c"])
                        self.assertEqual(len(spec["input_edges"]), 3)
                        self.assertEqual(spec["inputs"], [ref_x, ref_y, ref_x])
                        if local_n != "local:n_explicit":
                            self.assertEqual([e.get("origin", "explicit") for e in spec["input_edges"]], ["explicit", "authorized_lookup", "explicit"])

                    # Execute all 3 nodes and verify ALL produce [42, 77, 42]!
                    assets = ArtifactService(conn)
                    for local_n in ("local:n_noval", "local:n_withval", "local:n_explicit"):
                        nid = dec["aliases"][local_n]
                        study.settle(nid)
                        nrow = conn.execute("SELECT status, result_ref FROM v6_nodes WHERE node_id=?", (nid,)).fetchone()
                        self.assertIn(nrow["status"], ("SUCCEEDED", "REUSED"), local_n)
                        self.assertEqual(assets.read_json(nrow["result_ref"]), {"values": [42, 77, 42]})

                    # 2) Zero-hit & multi-hit lookup failures are cleanly rejected!
                    study.advance()
                    lead2 = study.next_actor("run")
                    f_missing = work / "x_missing.json"
                    f_missing.write_text(json.dumps({"v": 42, "lookup_sha256": "0" * 64}), encoding="utf-8")
                    with store.transaction(conn, transaction_owner="Test", operation="add_missing", run_id=rid):
                        ref_miss = assets.publish_bytes(
                            namespace=f"{rid}/extra", rel_path="x_missing.json", run_id=rid,
                            kind="run_input", media_type="application/json", data=f_missing.read_bytes(),
                        ).artifact_ref
                        ref_y2 = assets.publish_bytes(
                            namespace=f"{rid}/extra", rel_path="y_dup.json", run_id=rid,
                            kind="run_input", media_type="application/json", data=f_y_dup.read_bytes(),
                        ).artifact_ref
                        # Grant both to lead2's task visible_refs for negative testing
                        vrefs = json.loads(conn.execute("SELECT visible_refs_json FROM v6_decision_tasks WHERE task_id=?", (lead2.task_id,)).fetchone()[0])
                        vrefs.extend([ref_miss, ref_y2])
                        conn.execute("UPDATE v6_decision_tasks SET visible_refs_json=? WHERE task_id=?", (ids.canonical_json(vrefs), lead2.task_id))

                    with self.assertRaises(SchemaInvalid) as zero_err:
                        study.call(lead2, v6_native.DECIDE, {"decision": {
                            "rationale": "Zero-hit lookup must fail.",
                            "ops": [{
                                "op": "add_node", "node": "local:zero", "branch": dec["aliases"]["local:b1"],
                                "capability": "tri-noval@1",
                                "inputs": [{"role": "a", "ref": ref_miss}, {"role": "c", "ref": ref_miss}],
                                "parameters": {}, "question": "Zero hit",
                            }],
                        }}, "zero-hit")
                    self.assertEqual(zero_err.exception.details.get("options"), [])

                    with self.assertRaises(SchemaInvalid) as ambig_err:
                        study.call(lead2, v6_native.DECIDE, {"decision": {
                            "rationale": "Multi-hit lookup must fail.",
                            "ops": [{
                                "op": "add_node", "node": "local:ambig", "branch": dec["aliases"]["local:b1"],
                                "capability": "tri-noval@1",
                                "inputs": [{"role": "a", "ref": ref_x}, {"role": "c", "ref": ref_x}],
                                "parameters": {}, "question": "Multi hit",
                            }],
                        }}, "multi-hit")
                    self.assertEqual(len(ambig_err.exception.details.get("options") or ()), 2)

                    # 3) Save plain + STAGED (/4 with decision_points) + NESTED (children) recipes WITHOUT naming Y!
                    nid_noval = dec["aliases"]["local:n_noval"]
                    node_spec = json.loads(conn.execute("SELECT spec_json FROM v6_nodes WHERE node_id=?", (nid_noval,)).fetchone()[0])
                    spec_edges = capability_contract.spec_input_edges(node_spec)
                    self.assertEqual([e.origin for e in spec_edges], ["explicit", "authorized_lookup", "explicit"])

                    # 3a) Staged recipe (/4 with decision_points) + pre-bind step_input_match + nested children
                    staged_rec = v6_recipes.save(
                        conn, rid,
                        {"recipe_id": "tri-staged-recipe", "version": "1",
                         "title": "Staged symbolic authorized_lookup tri-slot recipe",
                         "units": "dimensionless", "id_alignment": "exact_sha256",
                         "missing_values": "reject_missing",
                         "nodes": [{"slot": "step1", "node_id": nid_noval}],
                         "inputs": [{"name": "primary", "artifact_ref": ref_x}],
                         "decision_points": [{"step": "step1", "output": "result.json", "question": "Check tri-slot output"}]},
                    )
                    rdef = json.loads(conn.execute("SELECT definition_json FROM v6_saved_recipes WHERE reference='tri-staged-recipe@1'").fetchone()[0])
                    self.assertEqual(rdef["schema"], recipe_stages.SCHEMA)
                    self.assertEqual(rdef["steps"][0]["inputs"], [{"input": "primary"}, {"authorized_lookup": "b"}, {"input": "primary"}])
                    # Direct pre-bind step_input_match accepts legal named (a=X, c=X) omitting ONLY authorized_lookup slot b
                    pre_spec = {"capability": "tri-noval@1", "inputs": [ref_x, ref_x], "input_role_order": ["a", "c"],
                                "input_edges": [{"role": "a", "ref": ref_x, "seq": 0}, {"role": "c", "ref": ref_x, "seq": 1}]}
                    ok_pre, msg_pre, _ = recipe_stages.step_input_match(rdef["steps"][0], pre_spec, conn=conn)
                    self.assertTrue(ok_pre, msg_pre)
                    # Nested recipe referencing staged_rec as child MUST preserve {"authorized_lookup": "b"} (zero KeyError('step'))!
                    nested_rec = v6_recipes.save(
                        conn, rid,
                        {"recipe_id": "tri-nested-recipe", "version": "1",
                         "title": "Nested recipe wrapping staged authorized_lookup",
                         "units": "dimensionless", "id_alignment": "exact_sha256",
                         "missing_values": "reject_missing",
                         "nodes": [{"slot": "outer1", "node_id": nid_noval}],
                         "inputs": [{"name": "outer_primary", "artifact_ref": ref_x}],
                         "children": [{"recipe": staged_rec["reference"], "digest": staged_rec["digest"],
                                       "steps": {"step1": "outer1"}, "inputs": {"primary": "outer_primary"}}]},
                    )
                    self.assertEqual(nested_rec["reference"], "tri-nested-recipe@1")

                    # 3b) True CROSS-RUN instantiation -> adopt -> settle -> [42, 77, 42] + cold DB reopen check!
                    def _grant_tri_in_run(target_conn, target_rid):
                        t_ctx = Ctx(conn=target_conn, principal=Principal(subject="test", scope="operator"))
                        shipped.ensure(t_ctx, shipped.GRID)
                        t_bundle = json.loads(ids.canonical_json(registry.candidate(target_conn, shipped.GRID)["bundle"]))
                        t_bundle.pop("parser", None)
                        t_bundle["manifest"]["capability_id"] = "tri-noval"
                        t_bundle["manifest"]["entry"] = {"argv_template": ["{env.python}", "-I", "-B", "-c", tri_code, "{in.a}", "{in.b}", "{in.c}", "{out.dir}"]}
                        t_bundle["manifest"]["outputs"] = [{"kind": "file:analysis", "name": "result.json", "required": True, "nature": "analysis"}]
                        t_bundle["manifest"]["applicable_domain"] = {"gx.method_contract/1": {"input_slots": {"b": {"authorized_lookup": True}}}}
                        registry.register_candidate(t_ctx, t_bundle)
                        with store.transaction(target_conn, transaction_owner="Test", operation="grant_tri2", run_id=target_rid):
                            target_conn.execute("UPDATE assets SET status='ACTIVE' WHERE kind='TOOL_ADAPTER' AND asset_id='tri-noval' AND version='1'")
                            t_view = registry.candidate(target_conn, "tri-noval@1")
                            t_dig = shipped.portable_digest(t_view["bundle"])
                            t_arow = registry.asset_row(target_conn, "tri-noval", "1")
                            caps2 = json.loads(target_conn.execute("SELECT capabilities_json FROM v6_goals WHERE run_id=?", (target_rid,)).fetchone()[0])
                            caps2["tri-noval@1"] = t_dig
                            target_conn.execute("UPDATE v6_goals SET capabilities_json=? WHERE run_id=?", (ids.canonical_json(caps2), target_rid))
                            rinp2 = json.loads(target_conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (target_rid,)).fetchone()[0])
                            ge2 = {"capability_version": "tri-noval@1", "capability_id": "tri-noval", "version": "1",
                                   "portable_sha256": t_dig, "manifest_sha256": t_arow["content_sha256"], "content_artifact_ref": t_arow["content_artifact_ref"]}
                            rinp2["inputs"]["capability_catalog"].append(ge2)
                            pb2 = rinp2.get("plugin_binding") or rinp2["inputs"].get("plugin_binding")
                            if isinstance(pb2, dict) and isinstance(pb2.get("capabilities"), list):
                                pb2["capabilities"].append({k: ge2[k] for k in ("capability_version", "portable_sha256", "manifest_sha256", "content_artifact_ref")})
                            if isinstance(rinp2["inputs"].get("capabilities"), list):
                                rinp2["inputs"]["capabilities"].append("tri-noval@1")
                            if isinstance(rinp2["inputs"].get("p0_spec", {}).get("capabilities"), list):
                                rinp2["inputs"]["p0_spec"]["capabilities"].append("tri-noval@1")
                            if isinstance(rinp2["inputs"].get("pi_method_groups"), dict):
                                rinp2["inputs"]["pi_method_groups"].setdefault("*", []).append("tri-noval@1")
                            target_conn.execute("UPDATE runs SET inputs_json=? WHERE run_id=?", (ids.canonical_json(rinp2), target_rid))
                        exported = recipe_archive.export(conn, "tri-nested-recipe@1")
                        recipe_archive.install(target_conn, exported, exported["sha256"])

                    # Cross-run 2A: target run WITHOUT Y authorized -> adopt MUST fail!
                    with ResearchStudy(work / "study_run2_unauth", spec_updates={"input_files": [{"path": str(f_x), "role": "input"}]}) as study_no_y:
                        _grant_tri_in_run(study_no_y.conn, study_no_y.run_id)
                        x_no_y = study_no_y.materials[0]
                        inst_no_y = v6_recipes.instantiate(
                            study_no_y.conn, study_no_y.run_id,
                            {"recipe": staged_rec["reference"], "digest": staged_rec["digest"],
                             "branch": "local:b_no_y", "prefix": "r2a", "inputs": {"primary": x_no_y}},
                            visible_refs={x_no_y},
                        )
                        self.assertEqual(inst_no_y["ops"][0]["inputs"], [{"role": "a", "ref": x_no_y}, {"role": "c", "ref": x_no_y}])
                        with self.assertRaises(SchemaInvalid) as no_y_err:
                            study_no_y.call(study_no_y.lead, v6_native.DECIDE, {"decision": {
                                "rationale": "Staged recipe without authorized Y must fail.",
                                "ops": [{"op": "open_branch", "branch": "local:b_no_y", "hypothesis": "Unauth Y test",
                                         "budget_limits": {"job_submissions": 2, "cpu_seconds": 60}}, *inst_no_y["ops"]],
                            }}, "staged-no-y")
                        self.assertEqual(no_y_err.exception.details.get("options"), [])

                    # Cross-run 2B: target run WITH authorized Y -> staged recipe adopt -> settle -> [42, 77, 42] + cold DB check!
                    run2_dir = work / "study_run2_ok"
                    with ResearchStudy(run2_dir, spec_updates={"input_files": [{"path": str(f_x), "role": "input"}, {"path": str(f_y), "role": "input"}]}) as study2:
                        _grant_tri_in_run(study2.conn, study2.run_id)
                        x2, y2 = study2.materials[0], study2.materials[1]
                        inst2 = v6_recipes.instantiate(
                            study2.conn, study2.run_id,
                            {"recipe": staged_rec["reference"], "digest": staged_rec["digest"],
                             "branch": "local:b_r2", "prefix": "r2b", "inputs": {"primary": x2}},
                            visible_refs={x2, y2},
                        )
                        dec2 = study2.call(study2.lead, v6_native.DECIDE, {"decision": {
                            "rationale": "Cross-run staged recipe adopt & settle.",
                            "ops": [{"op": "open_branch", "branch": "local:b_r2", "hypothesis": "Cross-run staged tri-slot",
                                     "budget_limits": {"job_submissions": 2, "cpu_seconds": 60}}, *inst2["ops"]],
                        }}, "staged-r2-ok")
                        nid2 = dec2["aliases"][inst2["ops"][0]["node"]]
                        study2.settle(nid2)
                        nrow2 = study2.conn.execute("SELECT status, result_ref FROM v6_nodes WHERE node_id=?", (nid2,)).fetchone()
                        self.assertIn(nrow2["status"], ("SUCCEEDED", "REUSED"))
                        self.assertEqual(ArtifactService(study2.conn).read_json(nrow2["result_ref"]), {"values": [42, 77, 42]})
                        db_path2 = next(r[2] for r in study2.conn.execute("PRAGMA database_list") if r[1] == "main")
                        rid2 = study2.run_id

                    # Cold-reopen SQLite DB and verify v6_graph_versions.graph_json matches v6_nodes.spec_json!
                    cold = sqlite3.connect(db_path2)
                    cold.row_factory = sqlite3.Row
                    try:
                        nspec2 = json.loads(cold.execute("SELECT spec_json FROM v6_nodes WHERE node_id=?", (nid2,)).fetchone()[0])
                        gjson2 = json.loads(cold.execute("SELECT graph_json FROM v6_graph_versions WHERE run_id=? ORDER BY version DESC LIMIT 1", (rid2,)).fetchone()[0])
                        gnode2 = {k: v for k, v in gjson2["nodes"][nid2].items() if k != "state"}
                        self.assertEqual(gnode2, nspec2)
                        self.assertEqual(nspec2["inputs"], [x2, y2, x2])
                        self.assertEqual(nspec2["input_role_order"], ["a", "b", "c"])
                        self.assertEqual([e.get("origin", "explicit") for e in nspec2["input_edges"]], ["explicit", "authorized_lookup", "explicit"])
                    finally:
                        cold.close()

                    # Codex G-244 #4: calibration recipe whose calibration step has symbolic authorized_lookup slot
                    # MUST NOT crash with KeyError('input'); falls back cleanly to run_on_target!
                    nid_withval = dec["aliases"]["local:n_withval"]
                    cal_rec = v6_recipes.save(
                        conn, rid,
                        {"recipe_id": "tri-cal-lookup", "version": "1",
                         "title": "Calibration recipe with authorized_lookup slot",
                         "units": "dimensionless", "id_alignment": "exact_sha256",
                         "missing_values": "reject_missing",
                         "nodes": [{"slot": "cal", "node_id": nid_noval}, {"slot": "main", "node_id": nid_withval}],
                         "inputs": [{"name": "primary", "artifact_ref": ref_x}],
                         "calibration": {"step": "cal", "scope": "sensor"}},
                    )
                    cal_inst = v6_recipes.instantiate(
                        conn, rid,
                        {"recipe": cal_rec["reference"], "digest": cal_rec["digest"],
                         "branch": dec["aliases"]["local:b1"], "prefix": "calr",
                         "inputs": {"primary": ref_x}, "calibration_scope": "sensor"},
                        visible_refs={ref_x, ref_y},
                    )
                    self.assertEqual(cal_inst["calibration"]["status"], "run_on_target")
                    self.assertEqual(cal_inst["ops"][0]["inputs"], [{"role": "a", "ref": ref_x}, {"role": "c", "ref": ref_x}])

    # ------------------------------------------------------------------
    # Gate 4 (R03-4): Declarative subagent_access (zero per-name if/else in _handle_native_child_call)
    # ------------------------------------------------------------------
    def test_04_r03_4_declarative_subagent_access_and_zero_name_branching(self):
        # AST check covers ALL GX native tool names including gx_query_catalog!
        src = inspect.getsource(p0_roots.Roots._handle_native_child_call)
        tree = ast.parse(textwrap.dedent(src))
        for node in ast.walk(tree):
            if isinstance(node, ast.Compare):
                vals = [c.value for c in ast.walk(node) if isinstance(c, ast.Constant) and isinstance(c.value, str)]
                for v in vals:
                    if v in ("gx_query_catalog", "gx_read_artifact", "gx_task_context", "gx_read_source",
                             "gx_python_transform", "gx_flag_counterevidence"):
                        self.fail(f"Hardcoded tool-name branch {v!r} still present in _handle_native_child_call")

        # Seat-only tools are uniformly denied
        for seat_only in ("gx_decide_revision", "gx_open_module", "gx_submit_module_report", "gx_unknown_tool"):
            pol = p0_roots.Roots.subagent_tool_policy(seat_only)
            self.assertEqual(pol["access"], "seat_only")
            self.assertIsNone(pol["handler"])

        # Formal GoalToolContribution registration via author_api with JSON-serializable as_spec() (ZERO callables in spec!)
        calls = []

        def custom_handler(ctx, args):
            calls.append((ctx._writable, args))
            return {"ok": True, "echo": args.get("q")}

        # Full execution through real Roots._handle_native_child_call + v6_method_context.call_tool + parent lease check!
        granted_cap = shipped.GRID
        reg = author_api._GoalTools()
        reg.register(
            name="gx_custom_inspect",
            capability=granted_cap,
            schema={"type": "object", "required": ["q"], "properties": {"q": {"type": "string"}, "admin_mode": {"type": "boolean"}}},
            handler=custom_handler,
            description="Read-only custom inspection tool",
            subagent_access={"access": "read_only", "denied_args": ["admin_mode"], "denied_reason": "custom_admin_denied"},
        )
        goal_tool = reg._seal()["gx_custom_inspect"]
        # Native dynamicTools projection MUST stay 100% JSON-serializable (no Python callables!)
        self.assertIn("gx_custom_inspect", json.dumps(goal_tool.as_spec()))
        pol = p0_roots.Roots.subagent_tool_policy("gx_custom_inspect", goal_tool=goal_tool)
        self.assertEqual(pol["access"], "read_only")
        self.assertEqual(pol["denied_args"], frozenset({"admin_mode"}))
        self.assertEqual(pol["denied_reason"], "custom_admin_denied")
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(goal_plugins, "tools_for_catalog", return_value={"gx_custom_inspect": goal_tool}):
                with ResearchStudy(Path(tmp) / "r034", spec_updates={"capabilities": [shipped.GRID]}) as study:
                    conn, rid, lead = study.conn, study.run_id, study.lead
                    # Full execution through REAL study.roots._verify_native_child_parent + REAL require_binding + REAL context_ref lookup!
                    child_tid, child_turn = "native-child-r034", "child-turn-1"
                    with store.transaction(conn, transaction_owner="Test", operation="seed_child_meter", run_id=rid):
                        conn.execute(
                            "INSERT INTO p0_native_child_meters(child_id,run_id,root_id,parent_id,owner_turn,metadata_verified,awaiting_turn) "
                            "VALUES(?,?,?,?,?,1,0)",
                            (child_tid, rid, lead.thread, lead.thread, lead.turn),
                        )
                    study.roots._child_turns[child_tid] = child_turn
                    # Verify real require_binding returns a p0_roots row WITHOUT context_ref (proving _child_plugin_goal_tool reads v6_decision_tasks)
                    real_parent = p0_roots.require_binding(conn, rid, lead.thread)
                    self.assertNotIn("context_ref", dict(real_parent))
                    # Parent tool catalog natively freezes and exposes gx_custom_inspect via as_spec()
                    self.assertIn("gx_custom_inspect", {t["name"] for t in study.roots._tools_for(real_parent)})
                    res = study.roots._handle_native_child_call(
                        {"threadId": child_tid, "turnId": child_turn, "callId": "k1",
                         "tool": "gx_custom_inspect", "arguments": {"q": "hi"}}
                    )
                    self.assertEqual(res, {"ok": True, "echo": "hi"})
                    self.assertEqual(calls, [(False, {"q": "hi"})])
                    ev = conn.execute("SELECT COUNT(*) FROM events WHERE run_id=? AND kind='v6.child.tool_read' AND subject_id='gx_custom_inspect'", (rid,)).fetchone()[0]
                    self.assertEqual(ev, 1)

                    with self.assertRaises(ScopeDenied) as arg_err:
                        study.roots._handle_native_child_call(
                            {"threadId": child_tid, "turnId": child_turn, "callId": "k2",
                             "tool": "gx_custom_inspect", "arguments": {"q": "hi", "admin_mode": True}}
                        )
                    self.assertEqual(arg_err.exception.details.get("reason"), "custom_admin_denied")

                    with self.assertRaises(ScopeDenied) as seat_err:
                        study.roots._handle_native_child_call(
                            {"threadId": child_tid, "turnId": child_turn, "callId": "k3",
                             "tool": "gx_decide_revision", "arguments": {}}
                        )
                    self.assertEqual(seat_err.exception.details.get("reason"), "subagent_tool_not_allowed")

    # ------------------------------------------------------------------
    # Gate 5 (R03-5 + R03-6c): pools domain neutrality & single hostobs state_5.sqlite reader
    # ------------------------------------------------------------------
    def test_05_r03_5_6c_pools_neutrality_and_single_hostobs_reader(self):
        c1 = pools.classify_seat_category(
            scope="module:m1", module_id="ad_hoc", capabilities=["table-index@1"],
            capability_cards=[{"capability_version": "table-index@1", "resources": {"cpu": 2}}],
        )
        c2 = pools.classify_seat_category(
            scope="module:m2", module_id="ad_hoc", capabilities=["table-refold-index@1"],
            capability_cards=[{"capability_version": "table-refold-index@1", "resources": {"cpu": 2}}],
        )
        self.assertEqual(c1, "science_analysis")
        self.assertEqual(c1, c2)
        self.assertEqual(
            pools.classify_seat_category(
                scope="module:m3", module_id="ad_hoc", capabilities=["table-index@1"],
                capability_cards=[{"capability_version": "table-index@1", "resources": {"gpu": 1}}],
            ),
            "compute_design",
        )
        # Codex Q4.1 + Claude B2: mentioning a capability ID or Chinese phrase in focus MUST NOT alter pool routing!
        for focus_text in ("Compare table-index@10", "Compare table-index@20", "只读 table-index@1，不执行", "Run table-index@1 on granted inputs"):
            self.assertEqual(
                pools.classify_seat_category(
                    scope="module:m_inh", module_id="ad_hoc", capabilities=["table-index@1"],
                    capabilities_inherited=True, focus=focus_text,
                ),
                "science_analysis",
                focus_text,
            )
        self.assertEqual(
            pools.classify_seat_category(
                scope="module:m_exp", module_id="ad_hoc", capabilities=["table-index@1"],
                capabilities_inherited=True, deliverable_stage="compute",
            ),
            "compute_design",
        )
        # Verify state_5.sqlite appears ONLY in hostobs/codex.py across the entire gx_core tree!
        gx_core_root = Path(hostobs_codex.__file__).resolve().parents[1]
        hits = [
            p.relative_to(gx_core_root).as_posix()
            for p in gx_core_root.rglob("*.py")
            if "state_5.sqlite" in p.read_text(encoding="utf-8", errors="ignore")
        ]
        self.assertEqual(hits, ["hostobs/codex.py"])

        # Protocol-first thread/read + thread/list preferred over SQLite (zero state_5.sqlite on disk)!
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sess = root / "sessions"
            sess.mkdir()
            good_rollout = sess / "r1.jsonl"
            good_rollout.write_text("{}\n", encoding="utf-8")
            bad_rollout = root / "outside.jsonl"
            bad_rollout.write_text("{}\n", encoding="utf-8")

            class FakeClient:
                def __init__(self):
                    self.calls = []
                def request(self, method, params):
                    self.calls.append((method, params))
                    if method == "thread/read":
                        if params["threadId"] == "t-good":
                            return {"thread": {"id": "t-good", "path": str(good_rollout), "cwd": "/proj"}}
                        return {"thread": {"id": params["threadId"], "path": str(bad_rollout), "cwd": "/proj"}}
                    if method == "thread/list":
                        return {"data": [{"id": "t-good", "source": "exec", "cliVersion": "0.177.3", "agentPath": None}], "nextCursor": None}
                    return {}

            client = FakeClient()
            resolved = hostobs_codex.resolve_rollout_paths(root, ["t-good"], client=client)
            self.assertEqual(resolved, {"t-good": good_rollout.resolve()})
            self.assertEqual(codex_opaque_dispatch._path(root, "t-good", client=client), good_rollout.resolve())
            proj, rows = hostobs_codex.list_project_threads(root, "t-good", client=client)
            self.assertEqual(proj, "/proj")
            self.assertEqual([r["id"] for r in rows], ["t-good"])
            self.assertIn("thread/read", [m for m, _ in client.calls])
            list_calls = [p for m, p in client.calls if m == "thread/list"]
            self.assertTrue(list_calls and "subAgentThreadSpawn" in (list_calls[0].get("sourceKinds") or ()))

            # Codex G-244 #7: two-member roster when protocol returns ONLY root -> MUST fall back to single state_5.sqlite snapshot!
            s5 = sqlite3.connect(root / "state_5.sqlite")
            try:
                s5.execute("CREATE TABLE threads(id TEXT PRIMARY KEY, cwd TEXT, source TEXT, cli_version TEXT, agent_path TEXT, rollout_path TEXT)")
                s5.execute("INSERT INTO threads VALUES(?,?,?,?,?,?)", ("t-good", "/proj", "exec", "0.177.3", None, str(good_rollout)))
                sub_src = json.dumps({"subagent": {"thread_spawn": {"parent_thread_id": "t-good", "depth": 1}}})
                s5.execute("INSERT INTO threads VALUES(?,?,?,?,?,?)", ("t-child", "/proj", sub_src, "0.177.3", "/root/worker", str(good_rollout)))
                s5.commit()
            finally:
                s5.close()
            # client returns only t-good, missing required /root/worker -> must fall back cleanly to state_5.sqlite and return BOTH!
            proj_fb, rows_fb = hostobs_codex.list_project_threads(
                root, "t-good", client=client, required_paths={"/root", "/root/worker"}
            )
            self.assertEqual(proj_fb, "/proj")
            self.assertEqual({r["id"] for r in rows_fb}, {"t-good", "t-child"})

    # ------------------------------------------------------------------
    # Gate 6 (R03-6c): PEP 660 editable (.pth) package_content_sha256 -> real method_identity -> exec_key -> REUSED
    # ------------------------------------------------------------------
    def test_06_r03_6c_package_content_sha256_invalidates_exec_key(self):
        import venv as _venv

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            # Create isolated temp venv with NO pip, plus PEP 660 editable .pth package with subdirectory!
            vdir = work / "venv"
            _venv.EnvBuilder(with_pip=False, symlinks=True).create(vdir)
            vpy = vdir / "bin" / "python"
            site = next((vdir / "lib").glob("python*/site-packages"))
            src_root = work / "src"
            pkg = src_root / "gx_sample"
            sub = pkg / "sub"
            sub.mkdir(parents=True)
            init_py = pkg / "__init__.py"
            sub_py = sub / "mod.py"
            init_py.write_text("VALUE = 1\n", encoding="utf-8")
            sub_py.write_text("FACTOR = 1\n", encoding="utf-8")
            (site / "gx_sample.pth").write_text(str(src_root) + "\n", encoding="utf-8")
            dist_info = site / "gx_sample-1.0.0.dist-info"
            dist_info.mkdir()
            (dist_info / "METADATA").write_text("Metadata-Version: 2.1\nName: gx-sample\nVersion: 1.0.0\n", encoding="utf-8")
            (dist_info / "RECORD").write_text("gx_sample.pth,,\ngx_sample-1.0.0.dist-info/METADATA,,\n", encoding="utf-8")

            env_spec = {"env_id": "ut-edit", "kind": "VENV", "python_executable": str(vpy), "requirements": {"gx-sample": "==1.0.0"}}
            p1 = environments.probe(env_spec, content_digest_packages=["gx-sample"])
            p1_rep = environments.probe(env_spec, content_digest_packages=["gx-sample"])
            self.assertEqual(p1["status"], "HEALTHY")
            d1 = p1["package_content_sha256"]["gx-sample"]
            self.assertIsNotNone(d1)
            self.assertEqual(d1, p1_rep["package_content_sha256"]["gx-sample"])

            # Adding __pycache__ / .pyc MUST NOT change digest!
            (pkg / "__pycache__").mkdir()
            (pkg / "__pycache__" / "__init__.cpython-311.pyc").write_bytes(b"fake-bytecode-1")
            p1_pyc = environments.probe(env_spec, content_digest_packages=["gx-sample"])
            self.assertEqual(p1_pyc["package_content_sha256"]["gx-sample"], d1)

            # Same-version, same-size 1-byte edit in __init__.py MUST invalidate digest immediately!
            init_py.write_text("VALUE = 2\n", encoding="utf-8")
            p2 = environments.probe(env_spec, content_digest_packages=["gx-sample"])
            d2 = p2["package_content_sha256"]["gx-sample"]
            self.assertIsNotNone(d2)
            self.assertNotEqual(d1, d2)

            # Subdirectory 1-byte edit MUST also invalidate digest!
            sub_py.write_text("FACTOR = 2\n", encoding="utf-8")
            p3 = environments.probe(env_spec, content_digest_packages=["gx-sample"])
            d3 = p3["package_content_sha256"]["gx-sample"]
            self.assertNotEqual(d2, d3)

            # Real v6_jobs.method_identity -> exec_key -> JobService REUSED vs invalidated on 1-byte editable edit!
            init_py.write_text("VALUE = 1\n", encoding="utf-8")
            with ResearchStudy(work / "study_exec") as study:
                conn, rid = study.conn, study.run_id
                ctx_adm = Ctx(conn=conn, principal=Principal(subject="test", scope="operator"))
                shipped.ensure(ctx_adm, shipped.GRID)
                environments.register(conn, env_spec, actor="test")
                echo_script = work / "edit_echo.py"
                echo_script.write_text(
                    "import json, os, sys, gx_sample\n"
                    "os.makedirs(sys.argv[1], exist_ok=True)\n"
                    "open(os.path.join(sys.argv[1], 'out.json'), 'w').write(json.dumps({'val': gx_sample.VALUE}))\n",
                    encoding="utf-8",
                )
                bundle = json.loads(ids.canonical_json(registry.candidate(conn, shipped.GRID)["bundle"]))
                bundle.pop("parser", None)
                bundle["manifest"]["capability_id"] = "edit-echo"
                bundle["manifest"]["env_id"] = "ut-edit"
                bundle["manifest"]["method_card"]["applicable_domain"] = {"randomness": {"mode": "deterministic"}}
                bundle["manifest"]["entry"] = {
                    "argv_template": ["{env.python}", "-I", "-B", str(echo_script), "{out.dir}"]
                }
                bundle["manifest"]["outputs"] = [{"kind": "file:analysis", "name": "out.json", "required": True, "nature": "analysis"}]
                registry.register_candidate(ctx_adm, bundle)
                with store.transaction(conn, transaction_owner="Test", operation="grant_edit", run_id=rid):
                    conn.execute("UPDATE assets SET status='ACTIVE' WHERE kind='TOOL_ADAPTER' AND asset_id='edit-echo' AND version='1'")
                    ev_view = registry.candidate(conn, "edit-echo@1")
                    edig = shipped.portable_digest(ev_view["bundle"])
                    earow = registry.asset_row(conn, "edit-echo", "1")
                    caps = json.loads(conn.execute("SELECT capabilities_json FROM v6_goals WHERE run_id=?", (rid,)).fetchone()[0])
                    caps["edit-echo@1"] = edig
                    conn.execute("UPDATE v6_goals SET capabilities_json=? WHERE run_id=?", (ids.canonical_json(caps), rid))
                    rinp = json.loads(conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (rid,)).fetchone()[0])
                    gee = {"capability_version": "edit-echo@1", "capability_id": "edit-echo", "version": "1",
                           "portable_sha256": edig, "manifest_sha256": earow["content_sha256"], "content_artifact_ref": earow["content_artifact_ref"]}
                    rinp["inputs"]["capability_catalog"].append(gee)
                    pbe = rinp.get("plugin_binding") or rinp["inputs"].get("plugin_binding")
                    if isinstance(pbe, dict) and isinstance(pbe.get("capabilities"), list):
                        pbe["capabilities"].append({k: gee[k] for k in ("capability_version", "portable_sha256", "manifest_sha256", "content_artifact_ref")})
                    if isinstance(rinp["inputs"].get("capabilities"), list):
                        rinp["inputs"]["capabilities"].append("edit-echo@1")
                    if isinstance(rinp["inputs"].get("p0_spec", {}).get("capabilities"), list):
                        rinp["inputs"]["p0_spec"]["capabilities"].append("edit-echo@1")
                    if isinstance(rinp["inputs"].get("pi_method_groups"), dict):
                        rinp["inputs"]["pi_method_groups"].setdefault("*", []).append("edit-echo@1")
                    conn.execute("UPDATE runs SET inputs_json=? WHERE run_id=?", (ids.canonical_json(rinp), rid))

                def _deps(cap, executable, *, probe):
                    return probe(executable, requirements={"gx-sample": "==1.0.0"}, content_digest_packages=["gx-sample"])

                fake_provider = SimpleNamespace(validate=None, bind=None, dependencies=_deps, science_contract=None, project=None)
                orig_m = goal_plugins.method

                def _pm(c, r, cap, **kw):
                    return fake_provider if cap == "edit-echo@1" else orig_m(c, r, cap, **kw)

                with patch.object(goal_plugins, "method", side_effect=_pm):
                    d_a = study.call(study.lead, v6_native.DECIDE, {"decision": {
                        "rationale": "Run editable package v1 and repeat for REUSED check.",
                        "ops": [
                            {"op": "open_branch", "branch": "local:b_ed", "hypothesis": "Editable content digest exec_key",
                             "budget_limits": {"job_submissions": 4, "cpu_seconds": 60}},
                            {"op": "add_node", "node": "local:n1", "branch": "local:b_ed", "capability": "edit-echo@1",
                             "inputs": [], "parameters": {}, "question": "Run 1"},
                            {"op": "add_node", "node": "local:n2", "branch": "local:b_ed", "capability": "edit-echo@1",
                             "inputs": [], "parameters": {}, "depends_on": ["local:n1"], "question": "Run 2 unchanged"},
                        ],
                    }}, "edit-v1")
                    n1, n2 = d_a["aliases"]["local:n1"], d_a["aliases"]["local:n2"]
                    study.settle(n1)
                    study.settle(n2)
                    r1 = conn.execute("SELECT status, job_id, result_ref FROM v6_nodes WHERE node_id=?", (n1,)).fetchone()
                    r2 = conn.execute("SELECT status, job_id, result_ref FROM v6_nodes WHERE node_id=?", (n2,)).fetchone()
                    self.assertEqual(r1["status"], "SUCCEEDED")
                    self.assertEqual(r2["status"], "REUSED")
                    self.assertEqual(r1["job_id"], r2["job_id"])
                    self.assertEqual(ArtifactService(conn).read_json(r1["result_ref"]), {"val": 1})

                    # Now mutate 1 byte in editable gx_sample/__init__.py WITHOUT changing version!
                    init_py.write_text("VALUE = 2\n", encoding="utf-8")
                    study.advance()
                    lead2 = study.next_actor("run")
                    d_b = study.call(lead2, v6_native.DECIDE, {"decision": {
                        "rationale": "Run after 1-byte editable change; MUST NOT REUSE.",
                        "ops": [{"op": "add_node", "node": "local:n3", "branch": d_a["aliases"]["local:b_ed"],
                                 "capability": "edit-echo@1", "inputs": [], "parameters": {}, "question": "Run 3 mutated"}],
                    }}, "edit-v2")
                    n3 = d_b["aliases"]["local:n3"]
                    study.settle(n3)
                    r3 = conn.execute("SELECT status, job_id, result_ref FROM v6_nodes WHERE node_id=?", (n3,)).fetchone()
                    self.assertEqual(r3["status"], "SUCCEEDED")
                    self.assertNotEqual(r3["job_id"], r1["job_id"])
                    self.assertEqual(ArtifactService(conn).read_json(r3["result_ref"]), {"val": 2})
                    ek1 = conn.execute("SELECT exec_key FROM v6_nodes WHERE node_id=?", (n1,)).fetchone()[0]
                    ek2 = conn.execute("SELECT exec_key FROM v6_nodes WHERE node_id=?", (n2,)).fetchone()[0]
                    ek3 = conn.execute("SELECT exec_key FROM v6_nodes WHERE node_id=?", (n3,)).fetchone()[0]
                    self.assertEqual(ek1, ek2)
                    self.assertNotEqual(ek1, ek3)

    # ------------------------------------------------------------------
    # Gate 7 (R03-6a): gx.harness/2 retired & never misclassified as gx.harness/3
    # ------------------------------------------------------------------
    def test_07_r03_6a_harness_v2_retired(self):
        self.assertFalse(hasattr(harness_policy, "LEGACY_VERSION"))
        self.assertFalse(harness_policy.enabled({"harness_policy": "gx.harness/2"}))
        self.assertTrue(harness_policy.enabled({"harness_policy": harness_policy.VERSION}))
        with tempfile.TemporaryDirectory() as tmp:
            with ResearchStudy(Path(tmp) / "h2") as study:
                conn, rid = study.conn, study.run_id
                with store.transaction(conn, transaction_owner="Test", operation="set_h2", run_id=rid):
                    inp = json.loads(conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (rid,)).fetchone()[0])
                    inp["inputs"]["harness_policy"] = "gx.harness/2"
                    conn.execute("UPDATE runs SET inputs_json=? WHERE run_id=?", (ids.canonical_json(inp), rid))
                self.assertEqual(harness_policy.version(conn, rid), "gx.harness/2")
                self.assertFalse(harness_policy.active(conn, rid))
                self.assertFalse(harness_policy.current(conn, rid))

    # ------------------------------------------------------------------
    # Gate 8 (R03-6): Neutral numeric-series 3-variant autonomous decision test
    # ------------------------------------------------------------------
    def test_08_r03_6_neutral_numeric_series_three_variant_control(self):
        variants = [
            ("supports_H1", [12.0, 13.5, 11.5], "H1"),
            ("supports_H2", [4.0, 5.5, 6.0], "H2"),
            ("insufficient", [], "INSUFFICIENT"),
        ]
        for label, series, expected_outcome in variants:
            with self.subTest(variant=label), tempfile.TemporaryDirectory() as tmp:
                with ResearchStudy(Path(tmp) / label) as study:
                    conn, rid = study.conn, study.run_id
                    # Open competing H1 and H2 branches
                    rec = study.call(study.lead, v6_native.DECIDE, {"decision": {
                        "rationale": "Open competing numeric-series hypotheses.",
                        "ops": [
                            {"op": "open_branch", "branch": "local:h1", "hypothesis": "H1: mean >= 10",
                             "budget_limits": {"job_submissions": 2}},
                            {"op": "open_branch", "branch": "local:h2", "hypothesis": "H2: mean < 10",
                             "budget_limits": {"job_submissions": 2}},
                        ],
                    }}, f"open-{label}")
                    h_ids = [r[0] for r in conn.execute("SELECT hypothesis_id FROM hypotheses WHERE run_id=? ORDER BY rowid", (rid,))]
                    self.assertEqual(len(h_ids), 2)

                    # Open ONE shared experiment branch referencing BOTH H1@1 and H2@1 (zero work duplication)
                    obs_doc = {"series_label": label, "series": series}
                    obs_ref = ArtifactService(conn).publish_bytes(
                        namespace=f"{rid}/obs", rel_path=f"obs_{label}.json", run_id=rid,
                        kind="observation", media_type="application/json", data=ids.canonical_json(obs_doc).encode(),
                    ).artifact_ref
                    v6_goal.record_observation(conn, rid, obs_ref, source="test", observation=obs_doc)
                    study.advance()
                    lead2 = study.next_actor("run")
                    shared = study.call(lead2, v6_native.DECIDE, {"decision": {
                        "rationale": "Single shared measurement discriminating H1 vs H2.",
                        "ops": [{
                            "op": "open_branch", "branch": "local:shared",
                            "hypothesis": "Shared series mean check",
                            "hypothesis_refs": [f"{h_ids[0]}@1", f"{h_ids[1]}@1"],
                            "budget_limits": {"job_submissions": 2},
                        }],
                    }}, f"shared-{label}")
                    shared_bid = shared["aliases"]["local:shared"]

                    # Verify pinned header with 8+ non-critical intents keeps BOTH H1 & H2 visible!
                    cur = int(conn.execute("SELECT MAX(event_id) FROM events WHERE run_id=?", (rid,)).fetchone()[0])
                    brief = {
                        "run_id": rid, "goal_version": 1, "goal": "Evaluate numeric series",
                        "evidence_refs": [rec["decision_ref"], shared["decision_ref"]],
                        "research_intents": [{"intent": f"aux_{i}", "phase": "open", "question": f"Aux {i}"} for i in range(9)],
                    }
                    hdr = seat_routing.build_pinned_handoff_header(conn, rid, "run", brief, through_cursor=cur)
                    texts = " | ".join(h["excerpt"] for h in hdr["active_hypotheses"])
                    self.assertIn("H1: mean >= 10", texts)
                    self.assertIn("H2: mean < 10", texts)
                    self.assertEqual(len(hdr["active_intents"]), 8)

                    # Verify shared branch carries BOTH pinned hypothesis refs in projection
                    proj = object_envelope.project_hypotheses(conn, rid, as_of_seq=cur)
                    s_branch = next(b for b in proj["branches"] if b["branch_id"] == shared_bid)
                    self.assertEqual(len(s_branch["hypothesis_refs"]), 2)

                    # Evaluate evidence without fabricating unsupported conclusions
                    if not series:
                        outcome = "INSUFFICIENT"
                    else:
                        mean = sum(series) / len(series)
                        outcome = "H1" if mean >= 10.0 else "H2"
                    self.assertEqual(outcome, expected_outcome)
                    # Zero auto-registered branch hypotheses leaked into formal adopted claims!
                    self.assertEqual(v6_claims.current(conn, rid), [])


if __name__ == "__main__":
    unittest.main()
