"""C3 v2. Request the same observable across two independently installed CPU methods."""
from contextlib import closing
import json
from pathlib import Path
import tempfile
import time
import unittest

from gx_core.artifacts import ArtifactService
from gx_core.errors import SchemaInvalid, ScopeDenied, StaleRevision
from gx_core.p0 import harness_policy, manifest, v6_decisions, v6_goal, v62_outputs
from gx_core.p0.roots import Roots
from gx_core.persistence import store
from tests import test_phase16_rewire as rewire, test_v62_outputs as series
from tests.test_v6_decisions import draft


def angle(**changes):
    spec = dict(op="decimal/1", reader="json/1", pointer="/value", places=3,
                unit="deg", quantity_kind="angle", observable="series.angle.mean@1",
                conditions={"window_s": {"const": 3600}}, scope={"window_s": "/window_s"})
    return {key: value for key, value in (spec | changes).items() if value is not None}


def instrument(path, name, spec, *, gate=None, measured_window=3600, paired=False):
    """The first method has a default window. The other has a fixed window."""
    old = name == "sample"
    methods = [(name, 1)] + ([("report", 1)] if old else [])
    rewire.write_methods(path, methods)
    package = path / (name + ".json")
    wrapper = json.loads(package.read_bytes())
    method = wrapper["manifest"]
    role, metric = ("signal", "sample_angle") if old else ("series", "reported_angle")
    roles = ["target", "reference"] if paired else [role]
    method["outputs"][0].update(source_roles=roles, metric_specs={metric: spec})
    defaults = {"win": 3600, "solver": "sum"} if old else {"precision": "fp64"}
    method["parameter_defaults"] = defaults
    argv = method["entry"]["argv_template"]
    argv[-2:-1] = ["{in." + r + "}" for r in roles] + ["{param." + k + "}" for k in defaults]
    algorithm = "sum(xs) / len(xs)" if old else "statistics.fmean(xs)"
    if spec.get("observable") == "series.angle.max@1":
        algorithm = "max(xs)"
    if paired:
        algorithm += " - statistics.fmean(json.loads(Path(sys.argv[2]).read_bytes())['readings'])"
    method["method_card"].update(objective="Report the instrument angle.", estimator=algorithm,
                                   mechanism="Summarize samples within the integration window.",
                                   applicable_domain={"randomness": {"mode": "deterministic"}})
    package.write_text(json.dumps(wrapper))
    barrier = "" if gate is None else f"""
gate = Path({str(gate)!r})
gate.with_suffix('.started').touch()
while gate.parent.exists() and not gate.exists():
    time.sleep(.025)
"""
    (path / (name + ".py")).write_text(f"""import json, statistics, sys, time
from pathlib import Path
{barrier}
sample = json.loads(Path(sys.argv[1]).read_bytes())
xs = sample["readings"] if "readings" in sample else [sample["value"]]
window = {f"int(sys.argv[{len(roles)+1}])" if old else repr(measured_window)}
result = {{"value": {algorithm}, "window_s": window}}
(Path(sys.argv[-1]) / "reading.json").write_text(json.dumps(result))
""")


class Observable(unittest.TestCase):
    add = rewire.Rewire.add
    bind = rewire.Rewire.bind
    decide = rewire.Rewire.decide
    state = rewire.Rewire.state
    settle = rewire.Rewire.settle
    reconsider = rewire.Rewire.reconsider

    def start(self, *, old=None, new=None, window=None, measured_window=3600, upstream=False,
              paired=False, cached=False, solo=False, pause_new=False):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.enterContext(closing(store.open_store(self.tmp / "gx.db")))
        self.assets = ArtifactService(self.db)
        base, replacement = self.tmp / "angle-base", self.tmp / "angle-new"
        self.gate = self.tmp / "release-b"
        self.addCleanup(self.gate.touch)
        instrument(base, "sample", old or angle(conditions={"window_s": {"param": "win"}}),
                   gate=self.gate, paired=paired)
        self.second_gate = self.tmp / "release-c"
        self.addCleanup(self.second_gate.touch)
        instrument(replacement, "independent", new or angle(), measured_window=measured_window,
                   paired=paired, gate=self.second_gate if pause_new else None)
        duplicate = self.tmp / "other.json"
        readings = {"readings": [1, 3, 5]}
        duplicate.write_text(json.dumps(readings))
        self.run, self.raw = series.start_series_goal(
            self, self.db, self.tmp, readings=readings, extra_plugins=[base, replacement],
            extra_files=[dict(role="other", path=str(duplicate))], extra_spec={
                "harness_policy": harness_policy.VERSION,
                "plugins": ["org.example.instrument-series@1.0.0", "org.example.angle-base@1.0.0",
                            "org.example.angle-new@1.0.0"],
                "capabilities": [series.METHOD, "sample@1", "independent@1", "report@1"]})
        v6_goal.record_observation(self.db, self.run, self.raw, source="instrument",
                                   acquisition=series.acquired("s1"))
        self.ids = {}
        self.roots = Roots(self.db, run_id=self.run, cwd=self.tmp)
        self.bind()
        self.upstream, self.paired = upstream, paired
        inputs = json.loads(self.db.execute("SELECT inputs_json FROM runs").fetchone()[0])
        self.other = next(item["artifact_ref"] for item in inputs["files"] if item["role"] == "other")
        b = self.add("B", "sample@1", "A" if upstream else None, "mean.json" if upstream else None)
        b["inputs"][0]["role"] = "signal"
        if paired:
            b["inputs"] = [dict(role="target", ref=self.raw), dict(role="reference", ref=self.other)]
        if window is not None:
            b["parameters"]["win"] = window
        branch = dict(op="open_branch", branch="local:sample", hypothesis="stable angle",
                      alternative="sensor drift", method_family="instrument",
                      discriminating_observation="mean angle", stop_condition="angle reported",
                      budget_limits={"job_submissions": 8, "cpu_seconds": 360})
        ops = [branch, self.add("A", series.METHOD, None), b, self.add("E", "report@1", "B"),
               self.add("F", "report@1", "A", "next.json")]
        if cached:
            if cached == "other":
                second = self.add("A2", series.METHOD, None)
                second["inputs"][0]["ref"] = self.other
                ops.append(second)
                previous = self.add("preview", "independent@1", "A2", "mean.json")
            else:
                previous = self.add("preview", "independent@1", None)
            previous["inputs"][0]["role"] = "series"
            previous["parameters"] = {"precision": "fp64"}
            ops.append(previous)
        self.decide(*([branch, b] if solo else ops))

    def replacement(self, *, claim=True, source=None, withdraw=True):
        c = self.add("C", "independent@1", "A" if self.upstream else None,
                     "mean.json" if self.upstream else None)
        c["inputs"][0]["role"] = "series"
        c["parameters"] = {"precision": "fp64"}
        if source:
            c["inputs"][0]["ref"] = source
        if self.paired:
            c["inputs"] = [dict(role="target", ref=self.other), dict(role="reference", ref=self.raw)]
        if claim:
            c["equivalent_to"] = self.ids["B"]
        ops = [c, self.add("E2", "report@1", "C")]
        if withdraw:
            ops.insert(0, dict(op="cancel_node", node=self.ids["E"], reason="New estimator"))
        return ops

    def denied(self, reason, **changes):
        self.reconsider()
        head = v6_decisions.head(self.db, self.run)
        before = [tuple(self.state(n)) for n in ("B", "E")]
        with self.assertRaises(SchemaInvalid) as exc:
            self.decide(*self.replacement(**changes), call_id="denied")
        self.assertEqual(exc.exception.details.get("field"), "ops[1].equivalent_to", exc.exception)
        allowed = (reason,) if isinstance(reason, str) else reason
        self.assertIn(exc.exception.details.get("reason"), allowed, exc.exception)
        self.assertEqual(v6_decisions.head(self.db, self.run), head)
        self.assertEqual([tuple(self.state(n)) for n in ("B", "E")], before)
        self.assertEqual(self.db.execute("SELECT count(*) FROM jobs").fetchone()[0], 0)

    def settlement(self, name):
        rows = self.db.execute("SELECT payload_json FROM events WHERE kind='v6.node.settled' AND subject_id=?",
                               (self.ids[name],)).fetchall()
        self.assertEqual(len(rows), 1)
        return json.loads(rows[0][0])

    def test_window_difference(self):
        self.start(window=86400)
        self.denied("observation_incompatible")

    def test_legacy_pair_cannot_claim_equivalence(self):
        legacy = angle(observable=None, conditions=None)
        self.start(old=legacy, new=legacy)
        self.denied("observation_unknown")

    def test_normal_switch_needs_no_observable(self):
        legacy = angle(observable=None, conditions=None)
        self.start(old=legacy, new=legacy)
        self.reconsider()
        self.decide(*self.replacement(claim=False))
        self.gate.touch()
        self.settle("E2", "B", "F")
        self.assertEqual(self.state("E2")["status"], "SUCCEEDED")
        self.assertEqual(self.assets.read_json(self.state("E2")["result_ref"]), {"value": 3})

    def test_same_name_different_statistic(self):
        self.start(new=angle(observable="series.angle.max@1"))
        self.denied("observation_incompatible")

    def test_degrees_and_radians_are_not_the_same_wire_unit(self):
        self.start(new=angle(unit="rad"))
        self.denied("observation_incompatible")

    def test_boolean_condition_is_not_integer_one(self):
        self.start(window=1, new=angle(conditions={"window_s": {"const": True}}))
        self.denied("observation_incompatible")

    def test_missing_observable(self):
        self.start(new=angle(observable=None, conditions=None))
        self.denied("observation_unknown")

    def test_both_conditions_omitted(self):
        no_declaration = angle(conditions=None, scope=None)
        self.start(old=no_declaration, new=no_declaration)
        self.denied("observation_unknown")

    def test_extra_condition_key(self):
        self.start(new=angle(conditions={}, scope=None))
        self.denied(("observation_unknown", "observation_incompatible"))

    def test_equal_units_with_both_quantity_kinds_unknown(self):
        incomplete = angle(quantity_kind=None, unit="1")
        self.start(old=incomplete, new=incomplete)
        self.denied("observation_unknown")

    def test_equal_unrecognized_units(self):
        incomplete = angle(unit="arbitrary_local_scale")
        self.start(old=incomplete, new=incomplete)
        self.denied("observation_unknown")

    def test_no_conditions_explicit(self):
        unconditional = angle(conditions={}, scope=None)
        self.start(old=unconditional, new=unconditional)
        self.reconsider()
        self.decide(*self.replacement())
        self.assertEqual(json.loads(self.state("C")["spec_json"])["equivalent_to"], self.ids["B"])

    def test_same_digest_different_observation(self):
        self.start()
        self.assertNotEqual(self.other, self.raw)
        self.assertEqual(self.assets.describe(self.other)["sha256"], self.assets.describe(self.raw)["sha256"])
        self.denied("observation_incompatible", source=self.other)

    def test_two_observations_cannot_swap_target_reference(self):
        self.start(paired=True)
        self.denied(("observation_unknown", "observation_incompatible"))

    def test_same_unpublished_input_is_unknown(self):
        self.start(upstream=True)
        self.denied("observation_unknown")

    def test_explicit_research_pivot_after_incompatible_claim(self):
        self.start(new=angle(observable="series.angle.max@1"))
        self.denied("observation_incompatible")
        self.decide(*self.replacement(claim=False), call_id="pivot")
        self.gate.touch()
        self.settle("E2", "B", "F")
        self.assertNotIn("equivalent_to", json.loads(self.state("C")["spec_json"]))
        self.assertNotIn("observation_equivalence", self.settlement("C"))
        self.assertEqual(self.assets.read_json(self.state("E2")["result_ref"]), {"value": 5})

    def prepare(self, *ops):
        root = self.roots._binding(self.call["threadId"])
        return v6_decisions.prepare(
            self.db, run_id=self.run, task_id=root["task_id"], lease_id=root["lease_id"],
            thread_id=root["thread_id"], turn_id=self.call["turnId"], call_id="stale", decision=draft(*ops))

    def test_newer_graph_rejects_prepared_equivalence(self):
        self.start()
        self.reconsider()
        plan = self.prepare(*self.replacement())
        self.decide(dict(op="cancel_node", node=self.ids["E"], reason="Withdraw old plan"),
                    dict(op="cancel_node", node=self.ids["B"], reason="Withdraw old plan"),
                    call_id="new-head")
        head = v6_decisions.head(self.db, self.run)
        with self.assertRaises((ScopeDenied, StaleRevision)):
            v6_decisions.commit(self.db, plan)
        self.assertEqual(v6_decisions.head(self.db, self.run), head)
        self.assertEqual(self.db.execute("SELECT count(*) FROM v6_nodes").fetchone()[0], 4)
        self.assertEqual(self.db.execute("SELECT count(*) FROM jobs").fetchone()[0], 0)

    def test_renamed_role_default_window_and_late_original(self):
        self.start(upstream=True)
        self.settle("F")
        deadline = time.monotonic() + 5
        while not self.gate.with_suffix(".started").exists():
            if time.monotonic() >= deadline:
                self.fail("B did not start")
            time.sleep(.025)
        self.assertEqual(self.state("B")["status"], "RUNNING")
        original = [tuple(self.state(n)) for n in ("A", "B", "F")]
        self.reconsider()
        self.decide(*self.replacement())
        self.settle("E2")
        self.assertEqual([tuple(self.state(n)) for n in ("A", "B", "F")], original)
        self.assertEqual(self.state("C")["status"], "SUCCEEDED")
        self.assertEqual(self.settlement("C")["observation_equivalence"],
                         dict(status="confirmed", reason=None, equivalent_to=self.ids["B"]))
        self.assertEqual(self.state("E2")["status"], "SUCCEEDED")
        self.assertEqual(self.assets.read_json(self.state("E2")["result_ref"]), {"value": 3})
        adopted = [tuple(self.state(n)) for n in ("C", "E2")]
        self.gate.touch()
        self.settle("B")
        self.assertEqual(self.state("B")["status"], "SUCCEEDED")
        self.assertEqual([tuple(self.state(n)) for n in ("C", "E2")], adopted)
        b, c = [self.state(n)["result_ref"] for n in ("B", "C")]
        self.assertNotEqual(b, c)
        inp, = manifest.read_manifest(self.db, self.state("E2")["job_id"])["admission"]["inputs"]
        self.assertEqual(inp["artifact_ref"], c)
        info = v62_outputs.classify(self.db, self.run, self.state("E2")["result_ref"])
        self.assertNotIn(b, [x["artifact_ref"] for x in info["data_refs"]])
        self.assertEqual([x["artifact_ref"] for x in info["original_observations"]], [self.raw])
        self.assertEqual(self.db.execute("SELECT count(*) FROM jobs").fetchone()[0], 5)

    def test_post_execution_scope_conflict_preserves_job_blocks_consumer(self):
        self.start(measured_window=86400)
        self.reconsider()
        self.decide(*self.replacement())
        self.gate.touch()
        self.settle("E2", "B", "F")
        c, e = self.state("C"), self.state("E2")
        self.assertEqual(c["status"], "FAILED")
        self.assertEqual((e["status"], e["job_id"]), ("BLOCKED", None))
        status, = self.db.execute("SELECT status FROM jobs WHERE job_id=?", (c["job_id"],)).fetchone()
        self.assertEqual(status, "SUCCEEDED")
        output, = v62_outputs.published_outputs(self.db, self.run, c["job_id"])
        self.assertEqual(self.assets.read_json(output["artifact_ref"])["window_s"], 86400)
        self.assertEqual(self.assets.describe(output["artifact_ref"])["job_id"], c["job_id"])
        receipt = self.settlement("C")
        self.assertEqual(receipt["observation_equivalence"],
                         dict(status="rejected", reason="observation_scope_conflict", equivalent_to=self.ids["B"]))
        self.assertEqual((receipt["status"], receipt["observed_job_status"]), ("FAILED", "SUCCEEDED"))

    def test_cached_scope_conflict_must_not_be_reused_as_equivalent(self):
        self.start(measured_window=86400, cached=True)
        self.settle("preview")
        previous = self.state("preview")
        self.assertEqual(previous["status"], "SUCCEEDED")
        self.assertEqual(self.assets.read_json(previous["result_ref"])["window_s"], 86400)
        self.reconsider()
        self.decide(*self.replacement())
        self.gate.touch()
        self.settle("E2", "F", "B")
        c, e = self.state("C"), self.state("E2")
        self.assertEqual((c["status"], c["job_id"]), ("FAILED", previous["job_id"]))
        self.assertEqual((e["status"], e["job_id"]), ("BLOCKED", None))
        self.assertEqual(self.settlement("C")["observation_equivalence"],
                         dict(status="rejected", reason="observation_scope_conflict", equivalent_to=self.ids["B"]))
        self.assertEqual(tuple(previous), tuple(self.state("preview")))

    def test_settled_original_refutes_its_own_declaration(self):
        # The old contract froze 3600. The old Job actually emitted 86400.
        self.start(old=angle(), window=86400)
        self.gate.touch()
        self.settle("E", "F")
        old = self.state("B")
        self.assertEqual(old["status"], "SUCCEEDED")
        self.assertEqual(self.assets.read_json(old["result_ref"])["window_s"], 86400)
        self.reconsider()
        head = v6_decisions.head(self.db, self.run)
        c, downstream = self.replacement(withdraw=False)
        with self.assertRaises(SchemaInvalid) as exc:
            self.decide(c, downstream)
        self.assertIn(exc.exception.details.get("reason"), ("observation_incompatible", "observation_unknown"))
        self.assertEqual(exc.exception.details.get("field"), "ops[0].equivalent_to")
        self.assertEqual(v6_decisions.head(self.db, self.run), head)
        self.assertEqual(tuple(self.state("B")), tuple(old))

    def test_same_head_rechecks_original_before_commit(self):
        self.start(solo=True, old=angle(), window=86400)
        self.reconsider()
        head = v6_decisions.head(self.db, self.run)
        self.assertEqual(self.state("B")["status"], "PENDING")
        c, downstream = self.replacement(withdraw=False)
        plan = self.prepare(c, downstream)
        self.gate.touch()
        self.settle("B")
        self.assertEqual(self.state("B")["status"], "SUCCEEDED")
        self.assertEqual(v6_decisions.head(self.db, self.run), head)
        with self.assertRaises(StaleRevision):
            v6_decisions.commit(self.db, plan)
        self.assertEqual(v6_decisions.head(self.db, self.run), head)
        self.assertEqual(self.db.execute("SELECT count(*) FROM v6_nodes").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM jobs").fetchone()[0], 1)

    def test_rejected_claim_must_not_become_a_new_equivalence_baseline(self):
        self.start(measured_window=86400)
        self.reconsider()
        self.decide(*self.replacement())
        self.gate.touch()
        self.settle("E2", "F", "B")
        self.assertEqual(self.state("C")["status"], "FAILED")
        self.assertEqual(self.settlement("C")["observation_equivalence"]["reason"], "observation_scope_conflict")
        ref = self.assets.put(run_id=self.run, content='{"review":"check window"}', kind="observation",
                              media_type="application/json", put_by="test", origin="INGEST").artifact_ref
        v6_goal.record_observation(self.db, self.run, ref, source="review")
        self.assertIsNotNone(v6_goal.ensure_task(self.db, self.run))
        self.bind()
        head = v6_decisions.head(self.db, self.run)
        d = self.add("D", "sample@1", None)
        d["inputs"][0]["role"] = "signal"
        d["equivalent_to"] = self.ids["C"]
        with self.assertRaises(SchemaInvalid) as exc:
            self.decide(d)
        self.assertEqual(exc.exception.details["field"], "ops[0].equivalent_to")
        self.assertIn(exc.exception.details["reason"], ("observation_unknown", "observation_incompatible"))
        self.assertEqual(v6_decisions.head(self.db, self.run), head)

    def test_private_cache_same_digest_different_publication(self):
        self.start(upstream=True, cached="other")
        self.settle("preview", "F")
        previous = self.state("preview")
        self.assertEqual(previous["status"], "SUCCEEDED")
        refs = [self.state(k)["result_ref"] for k in ("A", "A2")]
        self.assertNotEqual(*refs)
        self.assertEqual(*(self.assets.describe(ref)["sha256"] for ref in refs))
        self.reconsider()
        self.decide(*self.replacement())
        self.gate.touch()
        self.settle("B", "E2")
        c, e = self.state("C"), self.state("E2")
        self.assertEqual(tuple(previous), tuple(self.state("preview")))
        self.assertEqual(c["status"], "SUCCEEDED")
        self.assertNotEqual(c["job_id"], previous["job_id"])
        actual, = manifest.read_manifest(self.db, c["job_id"])["admission"]["inputs"]
        self.assertEqual(actual["artifact_ref"], refs[0])
        self.assertEqual(e["status"], "SUCCEEDED")

    def test_baseline_refuted_after_admission_before_dispatch(self):
        self.start(old=angle(), window=86400)
        self.reconsider()
        cancel, c, downstream = self.replacement()
        c["depends_on"] = [self.ids["B"]]
        self.decide(cancel, c, downstream)
        self.gate.touch()
        self.settle("B", "C", "E2", "F")
        old = self.state("B")
        self.assertEqual(old["status"], "SUCCEEDED")
        self.assertEqual(self.assets.read_json(old["result_ref"])["window_s"], 86400)
        c, e = self.state("C"), self.state("E2")
        self.assertIn(c["status"], ("BLOCKED", "FAILED"))
        self.assertIsNone(c["job_id"])
        self.assertEqual((e["status"], e["job_id"]), ("BLOCKED", None))
        self.assertEqual(self.db.execute("SELECT count(*) FROM jobs").fetchone()[0], 3)

    def test_pending_withdrawal_and_equivalence_commit_together(self):
        self.start()
        self.reconsider()
        cancel, candidate, downstream = self.replacement()
        self.decide(cancel, dict(op="cancel_node", node=self.ids["B"], reason="New estimator"),
                    candidate, downstream)
        self.settle("B", "E", "E2", "F")
        for name in ("B", "E"):
            old = self.state(name)
            self.assertEqual((old["status"], old["job_id"]), ("CANCELLED", None))
        self.assertEqual(self.settlement("C")["observation_equivalence"],
                         dict(status="confirmed", reason=None, equivalent_to=self.ids["B"]))
        self.assertEqual(self.state("E2")["status"], "SUCCEEDED")
        self.assertEqual(self.db.execute("SELECT count(*) FROM jobs").fetchone()[0], 4)

    def test_baseline_refuted_while_replacement_is_running(self):
        self.start(old=angle(), window=86400, pause_new=True)
        self.reconsider()
        self.decide(*self.replacement())
        self.settle("F")
        self.assertEqual(self.state("C")["status"], "RUNNING")
        self.gate.touch()
        self.settle("B")
        self.assertEqual(self.state("C")["status"], "RUNNING")
        self.assertEqual(self.assets.read_json(self.state("B")["result_ref"])["window_s"], 86400)
        self.second_gate.touch()
        self.settle("C", "E2")
        receipt = self.settlement("C")
        self.assertEqual((receipt["status"], receipt["observed_job_status"]), ("FAILED", "SUCCEEDED"))
        self.assertEqual(receipt["observation_equivalence"],
                         dict(status="rejected", reason="observation_scope_conflict", equivalent_to=self.ids["B"]))
        self.assertEqual((self.state("E2")["status"], self.state("E2")["job_id"]), ("BLOCKED", None))
