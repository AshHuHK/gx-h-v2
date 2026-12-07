"""Distinguish verbatim conformer handoffs from new conformers and project in-flight bound claims."""
import hashlib
import json
import shutil
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from hypothesis import given, settings, strategies as st

from gx_core.p0 import (
    design_charter,
    manifest,
    research_report,
    upgrade_flags,
    v6_decisions,
    v6_goal,
    v6_jobs,
    v6_native,
)
from gx_core.p0.evidence_audit_closeout import build_evidence_table
from gx_core.persistence import store
from tests import test_v62_outputs as series
from tests import test_v6_named_ports as named_ports
from tests.test_declared_consumer_preflight import TWO_CHAINS
from tests.test_reviewer_binding_scope import GENERATOR
from tests.test_track25_consensus_families import cohort, criteria
from tests.test_unified_assessment_receipts import claimed_range
from tests.test_v6_decisions import bind_native_fixture, branch, draft
from tests.test_wave3_integrated_upgrade import _attach_run_flags


HANDOFF_CAP = "fixture-conformer-handoff@1"
RELAX_CAP = "fixture-conformer-relax@1"
DOWNSTREAM_CAP = "fixture-downstream-review@1"


def _build_two_candidate_cif():
    coordinate = TWO_CHAINS.replace("1.346 3 1", "1.33 3 1")
    for old, new in (
        ("1 3.000 5 1", "1 23.000 5 1"),
        ("4.000 5 1", "24.000 5 1"),
        ("1.200 5 1", "21.200 5 1"),
        ("0.000 5 1", "20.000 5 1"),
    ):
        coordinate = coordinate.replace(old, new)
    bond_loop = "#\nloop_\n_struct_conn"
    coordinate = coordinate.replace(
        bond_loop,
        """ATOM 9 C C ALA P 1 P 1 2.4 4.3 1
ATOM 10 O O ALA P 1 P 1 2.8 5 1
ATOM 11 C CB ALA P 1 P 1 2.2 3 0
ATOM 12 N N GLY P 2 P 2 0.7 5 1
ATOM 13 O O GLY P 2 P 2 -0.5 3.1 2
"""
        + bond_loop,
    )
    as_body = coordinate.replace("GLY P", "SER P").replace("P 2 GLY", "P 2 SER")
    as_body = as_body.replace(
        bond_loop,
        "ATOM 14 C CB SER P 2 P 2 1.8 4 2\nATOM 15 O OG SER P 2 P 2 2.2 4 3\n" + bond_loop,
    )
    return coordinate, as_body


class HandoffAndInflightClaims(unittest.TestCase):
    def _setup_workspace(self, *, outcome="fail", perturb_coordinate=False, hops=1):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        db = self.enterContext(closing(store.open_store(tmp / "gx.db")))
        pkg = shutil.copytree(series.FIXTURE, tmp / "package")
        plugin_path = pkg / "gx_plugin.json"
        desc = json.loads(plugin_path.read_bytes())
        desc["extensions"].extend([
            {"id": "handoff", "contract": "capability", "version": "1.0"},
            {"id": "relax", "contract": "capability", "version": "1.0"},
            {"id": "downstream", "contract": "capability", "version": "1.0"},
            {"id": "goals", "contract": "goal_method", "version": "1.0"},
        ])
        plugin_path.write_text(json.dumps(desc))

        target = dict(
            schema="gx.target_spec/1",
            target_id="handoff-fixture",
            entities=[dict(role="target", chain="A"), dict(role="binder", chain="P")],
            design_constraints=dict(chemistry="head_to_tail_amide"),
        )
        target_sha = hashlib.sha256(json.dumps(target).encode()).hexdigest()
        frozen = criteria(1, False, direct=False)
        frozen["target_spec_sha256"] = target_sha
        frozen["dimensions"]["geometry"].update(
            required=True,
            closure_required=True,
            chemistry="head_to_tail_amide",
            bond_range_angstrom=[1.28, 1.38],
        )
        rule_path = tmp / "criteria.json"
        rule_path.write_text(json.dumps(frozen))
        criteria_sha = hashlib.sha256(rule_path.read_bytes()).hexdigest()

        ag_cif, as_cif = _build_two_candidate_cif()
        cohort_doc = cohort("AG", 1, criteria_sha, "MET")
        cohort_doc["candidates"].clear()
        sources = {}
        for name, output, body in (("AG", "selected.cif", ag_cif), ("AS", "control.cif", as_cif)):
            entry, = cohort(name, 1, criteria_sha, "MET")["candidates"]
            entry.update(
                sequence=name,
                structure=dict(
                    artifact_ref=output,
                    sha256=hashlib.sha256(body.encode()).hexdigest(),
                    format="mmcif",
                ),
            )
            entry["evaluation_lineage"].update(target_spec_sha256=target_sha)
            cohort_doc["candidates"].append(entry)
            sources[output] = body
        sources["cohort.json"] = json.dumps(cohort_doc)

        roles = ["target_spec", "evaluation_criteria"]
        base_manifest = json.loads((pkg / "series.json").read_bytes())
        specs = (
            (
                GENERATOR,
                "series.json",
                "measure.py",
                roles,
                [
                    ("selected.cif", "cif_structure", "chemical/x-cif"),
                    ("control.cif", "cif_structure", "chemical/x-cif"),
                    ("cohort.json", "gx_candidate_cohort", "application/json"),
                ],
            ),
            (
                HANDOFF_CAP,
                "handoff.json",
                "handoff.py",
                [*roles, "structure"],
                [("remeasured.cif", "cif_structure", "chemical/x-cif")],
            ),
            (
                RELAX_CAP,
                "relax.json",
                "relax.py",
                [*roles, "structure"],
                [("relaxed.cif", "cif_structure", "chemical/x-cif")],
            ),
            (
                DOWNSTREAM_CAP,
                "downstream.json",
                "downstream.py",
                [*roles, "structure"],
                [("check.json", "reader_check", "application/json")],
            ),
        )
        for method, filename, script, ports, outputs in specs:
            d = dict(base_manifest, manifest=dict(base_manifest["manifest"]), entry_script=script)
            m = d["manifest"]
            m.update(
                capability_id=method.partition("@")[0],
                source={"path": "{harness}/plugins/installed/org.example.instrument-series/1.0.0/" + script},
                entry={
                    "argv_template": [
                        "{env.python}", "-I", "-B", "{entry_script}",
                        *["{in." + r + "}" for r in ports],
                        "{out.dir}",
                    ]
                },
                outputs=[
                    dict(name=n, kind="file:" + k, media_type=media, required=True, nature="model_prediction", source_roles=ports)
                    for n, k, media in outputs
                ],
            )
            (pkg / filename).write_text(json.dumps(d))

        (pkg / "measure.py").write_text(
            "from pathlib import Path\nimport sys\nout=Path(sys.argv[-1])\n"
            + "\n".join(f"(out / {k!r}).write_text({v!r})" for k, v in sources.items())
            + "\n"
        )
        (pkg / "handoff.py").write_text(
            "from pathlib import Path\nimport sys\n"
            "(Path(sys.argv[-1])/'remeasured.cif').write_bytes(Path(sys.argv[-2]).read_bytes())\n"
        )
        (pkg / "relax.py").write_text(
            "from pathlib import Path\nimport sys\n"
            "text = Path(sys.argv[-2]).read_text()\n"
            "relaxed = text.replace('2.4 4.3 1', '2.45 4.31 1.02')\n"
            "(Path(sys.argv[-1])/'relaxed.cif').write_text(relaxed)\n"
        )
        switch = tmp / "outcome"
        switch.write_text(outcome)
        (pkg / "downstream.py").write_text(
            "from pathlib import Path\nimport json, sys\n"
            f"outcome = Path({str(switch)!r}).read_text()\n"
            "assert Path(sys.argv[-2]).read_bytes()\n"
            "if outcome == 'crash': raise SystemExit('downstream crash')\n"
            "doc = {'scope': {'candidate': 'AG'}, 'check': outcome == 'pass'}\n"
            "(Path(sys.argv[-1])/'check.json').write_text(json.dumps(doc))\n"
        )

        rules = {
            GENERATOR: {"frozen_closure_geometry": claimed_range([0.128, 0.138])},
            DOWNSTREAM_CAP: {
                "independent_check": dict(
                    metric_id="check",
                    expected=True,
                    output_name="check.json",
                    scope={"candidate": "AG"},
                )
            },
        }
        (pkg / "plugin.py").write_text(
            f"def contract(capability):\n"
            f"    return dict(version='fixture.handoff/1', target_role='target_spec', "
            f"criteria_role='evaluation_criteria', required_claims={rules!r}.get(capability, {{}}))\n"
            f"def register(ctx):\n"
            f"    for name in ('series.json', 'handoff.json', 'relax.json', 'downstream.json'):\n"
            f"        ctx.capabilities.add_manifest(name)\n"
            f"    for method in {(GENERATOR, HANDOFF_CAP, RELAX_CAP, DOWNSTREAM_CAP)!r}:\n"
            f"        ctx.goal_methods.register(method, science_contract=contract)\n"
        )
        (tmp / "release").mkdir()
        (tmp / "release/contracts").symlink_to(Path(series.__file__).resolve().parents[1] / "contracts")

        start = v6_goal.start

        def start_all(conn, spec, **opts):
            return start(conn, dict(spec, capabilities=[GENERATOR, HANDOFF_CAP, RELAX_CAP, DOWNSTREAM_CAP]), **opts)

        with patch.object(series, "FIXTURE", pkg), patch.object(v6_goal, "start", start_all):
            run_id, src = series.start_series_goal(
                self, db, tmp, readings=target, extra_files=[{"role": "evaluation_criteria", "path": str(rule_path)}]
            )
        self.run = run_id
        _attach_run_flags(db, run_id, {upgrade_flags.FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT: True})
        refs = [
            f["artifact_ref"]
            for f in json.loads(db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run_id,)).fetchone()[0])["files"]
        ]
        return tmp, db, run_id, src, refs, hashlib.sha256(ag_cif.encode()).hexdigest()

    def _dispatch(self, tmp, db, run_id, capability, refs, *, local_name, branch_id=None, parent=None, output_port=None, independent=False):
        v6_goal.ensure_task(db, run_id)
        node = dict(
            op="add_node",
            branch=branch_id or "local:b",
            node="local:" + local_name,
            capability=capability,
            inputs=refs,
            parameters={},
            depends_on=[parent] if parent else [],
            question=f"Execute {local_name}.",
        )
        if independent:
            node["independent_repeat"] = True
        if parent and output_port:
            node["input_ports"] = [{"index": 2, "output": output_port}]
        ops = [] if branch_id else [{**branch("b"), "budget_limits": {"cpu_seconds": 60, "job_submissions": 8}}]
        adopted = v6_decisions.adopt(db, **bind_native_fixture(db, run_id, tmp), decision=draft(*ops, node))
        node_id = adopted["aliases"]["local:" + local_name]
        state = named_ports.NamedOutputs.settle(self, [node_id], db)[node_id]
        return state, adopted["aliases"].get("local:b", branch_id)

    def _run_pipeline(self, *, outcome="fail", mode="verbatim", hops=1):
        tmp, db, run_id, src, refs, ag_sha = self._setup_workspace(outcome=outcome)
        gen, branch_id = self._dispatch(tmp, db, run_id, GENERATOR, refs, local_name="gen")
        self.assertEqual(gen["status"], "SUCCEEDED", dict(gen))

        prev_node = gen["node_id"]
        prev_port = "selected.cif"
        if mode == "verbatim":
            for hop in range(hops):
                prev, _ = self._dispatch(
                    tmp, db, run_id, HANDOFF_CAP, [refs[0], refs[1], prev_node],
                    local_name=f"handoff_{hop}", branch_id=branch_id, parent=prev_node, output_port=prev_port,
                    independent=hop > 0,
                )
                self.assertEqual(prev["status"], "SUCCEEDED", dict(prev))
                prev_node, prev_port = prev["node_id"], "remeasured.cif"
        elif mode == "relax":
            relaxed, _ = self._dispatch(
                tmp, db, run_id, RELAX_CAP, [refs[0], refs[1], prev_node],
                local_name="relax", branch_id=branch_id, parent=prev_node, output_port=prev_port,
            )
            self.assertEqual(relaxed["status"], "SUCCEEDED", dict(relaxed))
            prev_node, prev_port = relaxed["node_id"], "relaxed.cif"

        rev, _ = self._dispatch(
            tmp, db, run_id, DOWNSTREAM_CAP, [refs[0], refs[1], prev_node],
            local_name="rev", branch_id=branch_id, parent=prev_node, output_port=prev_port,
        )
        expected_worker = "FAILED" if outcome == "crash" else "SUCCEEDED"
        self.assertEqual(rev["status"], expected_worker, dict(rev))
        return tmp, db, run_id, src, refs, branch_id, gen, rev, ag_sha

    def _close_and_export(self, tmp, db, run_id, src):
        v6_goal.ensure_task(db, run_id)
        v6_decisions.adopt(
            db,
            **bind_native_fixture(db, run_id, tmp),
            decision=v6_native._close_decision(
                dict(conclusion="Closeout after review.", evidence_refs=[src], stop_reason="SCIENTIFIC_COMPLETION")
            ),
        )
        v6_jobs.advance(db, run_id)
        exported = research_report.export(db, run_id, tmp, {})
        return json.loads(Path(exported["result"]).read_bytes())

    def test_verbatim_handoff_preserves_original_conformer_denominator_across_hops(self):
        for hops in (1, 2):
            with self.subTest(hops=hops):
                case = HandoffAndInflightClaims()
                try:
                    tmp, db, run_id, src, _, _, _, rev, ag_sha = case._run_pipeline(
                        outcome="fail", mode="verbatim", hops=hops
                    )
                    result = case._close_and_export(tmp, db, run_id, src)
                finally:
                    case.doCleanups()
                row, = [r for r in result["evidence_table"]["rows"] if r["dimension"] == "independent_check"]
                self.assertEqual((row["scope_type"], row["status"], row["affects_promotion"]), ("conformer", "UNMET", True))
                self.assertEqual(row["conformer_structure_sha256"], ag_sha)
                self.assertEqual(row["bound_evaluations"][0]["cohort_pointer"], "/candidates/0")
                self.assertEqual(
                    {m["candidate"]: m["molecule_verdict"] for m in result["molecule_adjudications"]},
                    {"AG": "UNMET", "AS": "PROMOTABLE"},
                )
                self.assertEqual(result["promotable_candidates"], ["AS"])

    @settings(max_examples=6, deadline=None, derandomize=True, database=None)
    @given(outcome=st.sampled_from(("pass", "fail", "crash")))
    def test_verbatim_handoff_matches_direct_review_scientific_verdict(self, outcome):
        case_direct = HandoffAndInflightClaims()
        try:
            t1, db1, r1, s1, *_ = case_direct._run_pipeline(outcome=outcome, mode="direct")
            res_direct = case_direct._close_and_export(t1, db1, r1, s1)
        finally:
            case_direct.doCleanups()
        case_handoff = HandoffAndInflightClaims()
        try:
            t2, db2, r2, s2, *_ = case_handoff._run_pipeline(outcome=outcome, mode="verbatim", hops=1)
            res_handoff = case_handoff._close_and_export(t2, db2, r2, s2)
        finally:
            case_handoff.doCleanups()
        verdicts_direct = {m["candidate"]: m["molecule_verdict"] for m in res_direct["molecule_adjudications"]}
        verdicts_handoff = {m["candidate"]: m["molecule_verdict"] for m in res_handoff["molecule_adjudications"]}
        self.assertEqual(verdicts_handoff, verdicts_direct)
        self.assertEqual(res_handoff["promotable_candidates"], res_direct["promotable_candidates"])

    def test_genuine_new_conformer_keeps_parent_lineage_without_overwriting_parent_verdict(self):
        tmp, db, run_id, src, _, _, _, rev, ag_sha = self._run_pipeline(outcome="fail", mode="relax")
        result = self._close_and_export(tmp, db, run_id, src)
        row, = [r for r in result["evidence_table"]["rows"] if r["dimension"] == "independent_check"]
        self.assertEqual(row["scope_type"], "conformer")
        self.assertEqual(row["conformer_relation"], "new_conformer")
        self.assertEqual(row["status"], "UNMET")
        self.assertFalse(row["affects_promotion"])
        self.assertNotEqual(row["conformer_structure_sha256"], ag_sha)
        self.assertTrue(row["conformer_artifact_ref"].startswith("gxa_"))
        parent = row["parent_candidate_ref"]
        self.assertEqual(parent["candidate"], "AG")
        self.assertEqual(parent["cohort_pointer"], "/candidates/0")
        self.assertEqual(parent["conformer_structure_sha256"], ag_sha)
        self.assertEqual(len(row["lineage_chain"]), 2)
        self.assertEqual(row["lineage_chain"][0]["conformer_structure_sha256"], ag_sha)
        self.assertEqual(row["lineage_chain"][1]["conformer_structure_sha256"], row["conformer_structure_sha256"])
        # Original conformer AG and sibling AS stay untouched by the new conformer's failure.
        self.assertEqual(
            {m["candidate"]: m["molecule_verdict"] for m in result["molecule_adjudications"]},
            {"AG": "PROMOTABLE", "AS": "PROMOTABLE"},
        )
        self.assertEqual(set(result["promotable_candidates"]), {"AG", "AS"})
        # The new conformer itself gets its own formal scope adjudication.
        scopes = result["evidence_table"]["claim_scope_adjudications"]
        self.assertEqual(len(scopes), 1)
        self.assertEqual(scopes[0]["status"], "UNMET")
        self.assertEqual(scopes[0]["scope"]["conformer_structure_sha256"], row["conformer_structure_sha256"])

    def test_inflight_bound_claim_is_visible_mid_run_and_updates_in_place_at_settlement(self):
        for mode in ("direct", "verbatim"):
            with self.subTest(mode=mode):
                case = HandoffAndInflightClaims()
                try:
                    tmp, db, run_id, src, refs, branch_id, gen, rev, _ = case._run_pipeline(outcome="fail", mode=mode)
                    transitions = db.execute(
                        "SELECT event_id, new_state FROM events WHERE run_id=? AND subject_id=? AND kind='job.transition' ORDER BY event_id",
                        (run_id, rev["job_id"]),
                    ).fetchall()
                    inflight_events = [(eid, st) for eid, st in transitions if st in ("SUBMITTING", "SUBMITTED", "RUNNING")]
                    settled_event = next(eid for eid, st in transitions if st == "SUCCEEDED")
                    self.assertTrue(inflight_events, f"expected in-flight transitions, got {transitions}")

                    settled_table = build_evidence_table(db, run_id, through_event=settled_event)
                    settled_row, = [r for r in settled_table["rows"] if r.get("job_id") == rev["job_id"] and r["dimension"] == "independent_check"]
                    self.assertEqual((settled_row["status"], settled_row["affects_promotion"]), ("UNMET", True))
                    self.assertNotIn("in_flight", settled_row)

                    for ev_id, state in inflight_events:
                        mid = build_evidence_table(db, run_id, through_event=ev_id)
                        mid_rows = [r for r in mid["rows"] if r.get("job_id") == rev["job_id"] and r["dimension"] == "independent_check"]
                        self.assertEqual(len(mid_rows), 1, f"missing in-flight slot at event {ev_id} ({state})")
                        slot = mid_rows[0]
                        self.assertEqual(slot["claim_binding_id"], settled_row["claim_binding_id"])
                        self.assertEqual(slot["job_id"], settled_row["job_id"])
                        self.assertEqual(slot["status"], "UNASSESSED")
                        self.assertTrue(slot["in_flight"])
                        self.assertEqual(slot["worker_state"], state)
                        self.assertTrue(slot["affects_promotion"])
                        verdicts = {m["candidate"]: m["molecule_verdict"] for m in mid["molecule_adjudications"]}
                        self.assertEqual(verdicts, {"AG": "UNASSESSED", "AS": "PROMOTABLE"})
                        self.assertEqual(mid["summary_facts"]["promotable_candidates"], ["AS"])

                    # Lead can still dispatch another job without being blocked by pending/UNMET AG.
                    extra, _ = case._dispatch(
                        tmp, db, run_id, HANDOFF_CAP, [refs[0], refs[1], gen["node_id"]],
                        local_name="sibling_handoff", branch_id=branch_id, parent=gen["node_id"], output_port="control.cif",
                    )
                    self.assertEqual(extra["status"], "SUCCEEDED")
                    result = case._close_and_export(tmp, db, run_id, src)
                    self.assertEqual(result["promotable_candidates"], ["AS"])
                    self.assertEqual(db.execute("SELECT status FROM v6_goals WHERE run_id=?", (run_id,)).fetchone()[0], "CLOSED")
                finally:
                    case.doCleanups()


if __name__ == "__main__":
    unittest.main()
