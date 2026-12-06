"""Physical conditions through a signed CPU method, worker argv, settlement and reuse."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from gx_core.artifacts import ArtifactService
from gx_core.p0 import design_charter, manifest, v6_decisions
from gx_core.persistence import store
from tests import test_v62_outputs as series
from tests.test_v6_decisions import bind_native_fixture, branch, draft
from tests import test_v6_named_ports as named_ports


class PhysicalConditions(unittest.TestCase):
    def run_worker(self, versions, *, units, repeats=(), field="duration"):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        db = store.open_store(work / "gx.db")
        self.addCleanup(db.close)
        package = shutil.copytree(series.FIXTURE, work / "package")
        declaration = package / "gx_plugin.json"
        plugin = json.loads(declaration.read_bytes())
        plugin["extensions"].append({"id": "time-reader", "contract": "goal_method", "version": "1.0"})
        declaration.write_text(json.dumps(plugin))
        (package / "plugin.py").write_text(
            'def describe(cap):\n'
            f'    return {{"parameter_units":{units!r}}}\n'
            'def register(ctx):\n'
            '    ctx.capabilities.add_manifest("series.json")\n'
            '    ctx.goal_methods.register("instrument-series@1", describe=describe)\n')
        method_file = package / "series.json"
        method = json.loads(method_file.read_bytes())
        m = method["manifest"]
        m["method_card"]["applicable_domain"] = {"randomness": {"mode": "deterministic"}}
        m["entry"]["argv_template"].append("{param." + field + "}")
        for output in m["outputs"]:
            output["media_type"] = "application/json"
        method_file.write_text(json.dumps(method))
        (package / "measure.py").write_text(
            'import json, sys\nfrom pathlib import Path\nfrom decimal import Decimal\n'
            'out = Path(sys.argv[2])\nvalue = Decimal(sys.argv[3])\n'
            'scalar = int(value) if value == value.to_integral_value() else sys.argv[3]\n'
            f'field, fixed_unit = {field!r}, {units.get(field)!r}\n'
            '(out / "mean.json").write_text(json.dumps({"argv_value": scalar, "worker_unit":fixed_unit}))\n'
            '(out / "next.json").write_text(json.dumps({field: scalar, "conditioned_on":[field]}))\n')
        self.enterContext(patch.object(series, "FIXTURE", package))
        extra = []
        for i, (value, unit) in enumerate(versions):
            path = work / f"v{i}.json"
            path.write_text(json.dumps({"schema": "gx.research_conditions/1", "conditions": {
                field: {"role": "factor", "required_value": value, **({"unit": unit} if unit is not None else {})}}}))
            extra.append({"role": f"v{i}", "path": str(path), "media_type": "application/json"})
        self.run, raw = series.start_series_goal(self, db, work, extra_files=extra)
        files = json.loads(db.execute("SELECT inputs_json FROM runs WHERE run_id=?",
                                      (self.run,)).fetchone()[0])["files"]
        nodes = [dict(op="add_node", node=f"local:n{i}", branch=f"local:b{i}", capability=series.METHOD,
                      inputs=[raw], parameters={field: value}, depends_on=[],
                      **({"independent_repeat": True} if i in repeats else {}),
                      question="Evaluate this duration.") for i, (value, _) in enumerate(versions)]
        body = draft(*[{**branch(f"b{i}"), "budget_limits": {"cpu_seconds": 60, "job_submissions": 1}}
                       for i in range(len(nodes))], *nodes)
        body["adopt_governing_versions"] = [dict(role="research_conditions", branch=f"local:b{i}",
                                                 artifact_ref=entry["artifact_ref"]) for i, entry in enumerate(files[1:])]
        decision = v6_decisions.adopt(db, **bind_native_fixture(db, self.run, work), decision=body)
        nids = [decision["aliases"][n["node"]] for n in nodes]
        states = named_ports.NamedOutputs.settle(self, nids, db)
        evidence = []
        assets = ArtifactService(db)
        for nid in nids:
            row = states[nid]
            self.assertIn(row["status"], ("SUCCEEDED", "REUSED"), dict(row))
            request = json.loads(db.execute("SELECT request_json FROM v6_job_attempts WHERE node_id=?", (nid,)).fetchone()[0])
            frozen = request["binding"]["research_condition_slice"]
            job = manifest.read_manifest(db, row["job_id"])
            out = next(o for o in job["completion"]["outputs"] if o["output_name"] == "mean.json")
            trace, = design_charter.settlement_view(db, self.run, db.execute("SELECT max(event_id) FROM events").fetchone()[0],
                                                    job_ids=[row["job_id"]])
            evidence.append(dict(job=row["job_id"], status=row["status"], source=frozen["versions"]["research_conditions"],
                                 fixture_worker_sha256=hashlib.sha256((package / "measure.py").read_bytes()).hexdigest(),
                                 output_sha256=assets.describe(out["artifact_ref"])["sha256"],
                                 required=frozen["conditions"][field], subscription=frozen["subscribed"][field], slice_sha256=frozen["slice_sha256"],
                                 exec_key=request["binding"]["exec_key"], parameters=request["parameters"],
                                 worker_value=assets.read_json(out["artifact_ref"])["argv_value"],
                                 worker_unit=assets.read_json(out["artifact_ref"])["worker_unit"],
                                 model_scope=trace["conditions"][field]["model_scope"]))
        return evidence

    def test_fixed_second_worker(self):
        evidence = self.run_worker([(1, "min"), (1, "s"), (60, "s")], units={"duration": "s"})
        if location := os.environ.get("GX_UNITS_EVIDENCE_FILE"):
            Path(location).write_text(json.dumps(evidence, indent=2) + "\n")
        self.assertEqual([e["worker_value"] for e in evidence], [60, 1, 60])
        self.assertEqual([e["model_scope"] for e in evidence], ["MATCH"] * 3)
        for key in ("slice_sha256", "exec_key", "job"):
            self.assertEqual(evidence[0][key], evidence[2][key])
            self.assertNotEqual(evidence[0][key], evidence[1][key])
        self.assertEqual(len({e["source"]["artifact_ref"] for e in evidence}), 3)

    def test_equal_exact_fractional_argv_and_distinct_precision(self):
        a, b, other = self.run_worker([("1.23456789012345678900", "s"), ("1.234567890123456789", "s"),
                                       ("1.234567890123456788", "s")], units={"duration": "s"})
        self.assertEqual(a["worker_value"], "1.234567890123456789")
        self.assertEqual(a["worker_value"], b["worker_value"])
        self.assertEqual(a["job"], b["job"])
        self.assertNotEqual(a["job"], other["job"])
        self.assertEqual([e["model_scope"] for e in (a, b, other)], ["MATCH"] * 3)

    def test_declared_seconds_with_mass_worker_remains_executable(self):
        wrong, right = self.run_worker([(1, "min"), (1, "g")], field="quantity", units={"quantity": "g"})
        self.assertEqual([v["status"] for v in (wrong, right)], ["SUCCEEDED", "SUCCEEDED"])
        self.assertEqual([v["worker_unit"] for v in (wrong, right)], ["g", "g"])
        self.assertEqual([v["model_scope"] for v in (wrong, right)], ["MISMATCH", "MATCH"])
        self.assertEqual(wrong["subscription"]["unit_status"], "UNIT_INCOMPATIBLE")

    def test_worker_concentration_and_length_keep_distinct_identities(self):
        molar, nano, length, repeat = self.run_worker(
            [("0.000000001", "M"), (1, "nM"), (1, "nm"), (1, "nM")],
            units={"quantity": "nM"}, field="quantity", repeats=[3])
        self.assertEqual([v["model_scope"] for v in (molar, nano, length, repeat)], ["MATCH", "MATCH", "MISMATCH", "MATCH"])
        self.assertEqual(molar["job"], nano["job"])
        self.assertEqual(len({nano["job"], length["job"], repeat["job"]}), 3)
        self.assertEqual(length["subscription"]["unit_status"], "UNIT_INCOMPATIBLE")

    def test_implicit_seconds_and_independent_repeat(self):
        original, repeat = self.run_worker([(1, None), (1, None)], units={"duration": "s"}, repeats=[1])
        self.assertEqual((original["worker_value"], original["model_scope"]), (1, "MATCH"))
        self.assertEqual((repeat["worker_value"], repeat["model_scope"]), (1, "MATCH"))
        self.assertNotEqual(original["job"], repeat["job"])

    def test_unknown_scalar_worker_runs_without_attesting_units(self):
        evidence = self.run_worker([(1, "min"), (1, "s"), (1, None)], units={})
        self.assertEqual([e["worker_value"] for e in evidence], [1, 1, 1])
        self.assertEqual([e["model_scope"] for e in evidence], ["UNASSESSED"] * 3)
        self.assertEqual(len({e["slice_sha256"] for e in evidence}), 3)
        self.assertEqual(len({e["job"] for e in evidence}), 3)

    def test_generic_parameter_sharing_a_legacy_name_has_no_implicit_unit(self):
        same_name, = self.run_worker([(1, None)], units={}, field="duration_minutes")
        self.assertEqual(same_name["subscription"]["unit_status"], "UNIT_UNKNOWN")
        self.assertEqual(same_name["model_scope"], "UNASSESSED")


class DimensionalEvidence(unittest.TestCase):
    def test_independent_readings_and_dimensionality(self):
        from gx_core.p0.scientific_units import canonical_quantity, convert_value, json_decimal
        from decimal import Decimal

        legacy = design_charter.declared_conditions({"schema": "gx.glycosidase_activity_assay/1",
                                                     "ph": 7, "duration_minutes": 1, "temperature_c": 20})
        self.assertEqual({k: v["unit"] for k, v in legacy.items()}, {"ph": "pH", "duration_minutes": "min", "temperature_c": "degC"})
        generic = design_charter.condition_readings({"conditions": {"ph": {"required_value": 7}}},
                                                    model_inputs={"ph": 7}, observations={"ph": 7})
        self.assertEqual(generic["ph"]["model_scope"], "UNASSESSED")
        self.assertEqual(canonical_quantity("-0.00", "s"), canonical_quantity(0, "s"))
        self.assertEqual(json.loads("1.234567890123456789", parse_float=json_decimal), "1.234567890123456789")
        self.assertEqual(json.loads("1.125", parse_float=json_decimal), 1.125)
        self.assertNotEqual(canonical_quantity("1.00000000000000000000000000001", "s"), canonical_quantity(1, "s"))
        self.assertTrue(design_charter._same_requirement({"required_value": "1", "unit": "min"},
                                                        {"required_value": 60, "unit": "s"}))
        self.assertEqual(convert_value("1", "µM", "nM"), Decimal("1000"))
        self.assertEqual(convert_value("1", "nm", "Å"), Decimal("10"))
        self.assertIsNone(convert_value("1", "nM", "nm"))
        self.assertIsNone(convert_value("1", "1", "nM"))
        self.assertIsNone(convert_value("1", None, "1"))
        self.assertEqual(canonical_quantity(1, "ratio"), canonical_quantity(100, "%"))
        self.assertEqual(convert_value("20", "°C", "K"), Decimal("293.15"))
        self.assertEqual(convert_value(32, "degF", "°C"), Decimal(0))
        self.assertEqual(canonical_quantity(32, "degF"), canonical_quantity("273.15", "K"))
        self.assertEqual(convert_value("20", "delta_degC", "ΔK"), Decimal("20"))
        self.assertIsNone(convert_value("20", "delta_degC", "K"))
        self.assertNotEqual(canonical_quantity(1, "delta_degC"), canonical_quantity(1, "K"))
        sub = {"conditions": {"duration": {"required_value": 1, "unit": "min"}},
               "subscribed": {"duration": {"parameter_unit": "s"}}}
        measured = design_charter.condition_readings(sub, model_inputs={"duration": 60}, observations={"duration": 1})
        self.assertEqual(measured["duration"]["model_scope"], "MATCH")
        self.assertEqual(measured["duration"]["observation_reason"], "UNIT_UNKNOWN")
        measured = design_charter.condition_readings(sub, model_inputs={"duration": {"value": 1, "unit": "s"}},
                                                     observations={"duration":{"value":60,"unit":"s"}})
        self.assertEqual((measured["duration"]["model_scope"], measured["duration"]["observation_scope"]),
                         ("MISMATCH", "MATCH"))
