"""A frozen confidence gate keeps its own scale throughout a real CPU run."""
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from gx_core.p0 import conversation_science, manifest, research_report, sci_verification, v6_goal, v62_lead, v62_outputs
from tests import test_handoff_and_inflight_claims as cpu


def gate(metric, operator, threshold):
    return dict(metric=metric, operator=operator, threshold=threshold, scope="complex",
                required=True, origin="pi_specified")


class FrozenConfidenceScales(unittest.TestCase):
    def run_study(self, rules, scores, *, claims=True, declared=None, version="1", schema="gx.evaluation_criteria/2",
                  dimensions=None, metrics=None, cohort_name="cohort.json", method=None):
        engine = cpu.HandoffAndInflightClaims()
        self.addCleanup(engine.doCleanups)
        make_criteria, make_cohort, start = cpu.criteria, cpu.cohort, cpu.series.start_series_goal

        capability = (method or cpu.GENERATOR.partition("@")[0]) + "@" + version

        def criteria(*args, **kwargs):
            doc = dict(make_criteria(*args, **kwargs), schema=schema, confidence_gates=rules)
            for name, changes in (dimensions or {}).items():
                doc["dimensions"][name].update(changes)
            return doc

        def cohort(name, *args, **kwargs):
            doc = make_cohort(name, *args, **kwargs)
            if "complex_binder_pose_rmsd_angstrom" in scores[name]:
                doc["candidates"][0]["raw_measurements"].pop("complex_binder_pose_rmsd_angstrom")
            doc["candidates"][0]["scores"] = [
                dict(metric=metric, value=value, capability=cpu.GENERATOR, **({"unit": unit} if unit else {}))
                for metric, (value, unit) in scores[name].items()
            ]
            return doc

        def register(owner, db, work, **opts):
            pkg = work / "package"
            if not claims:
                plugin = pkg / "plugin.py"
                plugin.write_text(plugin.read_text() + "\nprovider = contract\n"
                                  "def contract(capability):\n"
                                  "    return dict(provider(capability), required_claims={})\n")
            if declared:
                card = pkg / "series.json"
                body = json.loads(card.read_bytes())
                body["manifest"]["version"] = version
                port = next(o for o in body["manifest"]["outputs"] if o["name"] == "cohort.json")
                port["name"] = cohort_name
                writer = pkg / "measure.py"
                writer.write_text(writer.read_text().replace("'cohort.json'", repr(cohort_name)))
                port["metric_specs"] = {
                    name: dict(reader="json/1", op="decimal/1", pointer=f"/candidates/0/scores/{i}/value",
                               unit=unit, places=3)
                    for i, (name, unit) in enumerate(declared.items())
                }
                card.write_text(json.dumps(body))
            return start(owner, db, work, **opts)

        with patch.object(cpu, "criteria", criteria), patch.object(cpu, "cohort", cohort), \
             patch.object(cpu, "GENERATOR", capability), patch.object(cpu.series, "start_series_goal", register):
            tmp, conn, rid, src, refs, _ = engine._setup_workspace()
        job, _ = engine._dispatch(tmp, conn, rid, capability, refs, local_name="confidence")
        self.assertEqual(job["status"], "SUCCEEDED", dict(job))
        admission = manifest.read_manifest(conn, job["job_id"])["admission"]
        self.assertEqual(bool(admission["science_contract"].get("required_claims")), claims)
        v6_goal.ensure_task(conn, rid)
        brief = json.loads(conn.execute("SELECT snapshot_json FROM research_contexts WHERE run_id=? "
                           "ORDER BY event_cursor DESC LIMIT 1", (rid,)).fetchone()[0])
        _, delivered = v62_lead.deliver(conn, brief, 500_000)
        result = engine._close_and_export(tmp, conn, rid, src)
        cursor = result["report_view"]["as_of_seq"]
        pi = conversation_science.project(conn, rid, before_event=cursor)
        run = conn.execute("SELECT * FROM runs WHERE run_id=?", (rid,)).fetchone()
        goal = conn.execute("SELECT * FROM v6_goals WHERE run_id=?", (rid,)).fetchone()
        at_close = v6_goal._brief(conn, run, goal, cpu.v6_decisions.head(conn, rid), [], cursor, None)
        _, closing_delivery = v62_lead.deliver(conn, at_close, 500_000)
        files = research_report.export(conn, rid, tmp, {}, as_of_seq=cursor)
        md = Path(files["report"]).read_text()
        fields = ("candidate", "metric_id", "value", "unit", "operator", "threshold", "threshold_unit",
                  "status", "criteria_source_ref", "source_artifact_ref")
        def facts(rows):
            return [{k: r.get(k) for k in fields} for r in rows if (r.get("metric_id") in metrics if metrics else r.get("dimension") == "confidence_gate")]
        self.assertEqual(facts(delivered["scientific_assessments"]), facts(closing_delivery["scientific_assessments"]))
        self.assertEqual(facts(pi["evidence_table"]["rows"]), facts(result["evidence_table"]["rows"]))
        return dict(job_id=job["job_id"], worker=job["status"], run=result["goal_status"],
                    bound=admission["science_contract"], lead=facts(delivered["scientific_assessments"]),
                    pi=facts(pi["evidence_table"]["rows"]), formal=facts(result["evidence_table"]["rows"]),
                    promotable=result["promotable_candidates"], markdown=md)

    def test_confidence_gates_scale_before_execution_with_and_without_claims(self):
        for claims in (False, True):
            for scaled in (False, True):
                with self.subTest(claims=claims, scaled=scaled):
                    case = self.run_study(
                        [gate("iptm", "ge", .80), gate("pae", "le", 5)],
                        {"AG": {"iptm": (20, "%") if scaled else (.2, "1"), "pae": (4, "nm") if scaled else (40, "angstrom")},
                         "AS": {"iptm": (90, "%") if scaled else (.9, "1"), "pae": (.4, "nm") if scaled else (4, "angstrom")}},
                        claims=claims)
                    self.assertEqual((case["run"], case["promotable"]), ("CLOSED", ["AS"]))
                    self.assertEqual(case["lead"], case["pi"])
                    self.assertEqual(case["lead"], case["formal"])
                    self.assertEqual(len(case["formal"]), 4)
                    for row in case["formal"]:
                        status = "UNMET" if row["candidate"] == "AG" else "MET"
                        threshold, unit = (.8, "1") if row["metric_id"] == "iptm" else (5, "angstrom")
                        self.assertEqual((row["status"], row["threshold"], row["threshold_unit"]), (status, threshold, unit))
                        self.assertTrue(row["criteria_source_ref"] and row["source_artifact_ref"])
                        self.assertTrue(any(row["candidate"] in line and row["metric_id"] in line
                            and f"{threshold:g} {unit}" in line and f"**{status}**" in line
                            for line in case["markdown"].splitlines()))
                    self.assertEqual({g["metric"]: g["unit"] for g in case["bound"]["confidence_gates"]},
                                     {"iptm": "1", "pae": "angstrom"})

    def test_method_output_scale_cannot_change_a_frozen_gate(self):
        for version, output_unit in (("1", "1"), ("2", "percent")):
            with self.subTest(version=version):
                case = self.run_study([gate("iptm", "ge", .8)],
                                      {"AG": {"iptm": (.4, "1")}, "AS": {"iptm": (40, "%")}},
                                      declared={"iptm": output_unit}, version=version)
                self.assertEqual((case["run"], case["promotable"]), ("CLOSED", []))
                self.assertEqual(case["lead"], case["formal"])
                self.assertEqual(case["pi"], case["formal"])
                self.assertEqual([(r["status"], r["threshold_unit"]) for r in case["formal"]],
                                 [("UNMET", "1"), ("UNMET", "1")])

    def test_sealed_v2_gate_remains_the_reference_for_replay(self):
        # This is the bound criteria fragment from a 38c6fbe admission. Only the
        # historical writer is substituted; all readers consume its sealed receipt.
        historical = dict(gate("iptm", "ge", .8), unit="percent")
        with patch.object(v62_outputs, "frozen_confidence_gates", return_value=[historical]):
            case = self.run_study([gate("iptm", "ge", .8)],
                                  {"AG": {"iptm": (.4, "1")}, "AS": {"iptm": (40, "%")}},
                                  declared={"iptm": "percent"})
        self.assertEqual((case["run"], case["promotable"]), ("CLOSED", ["AG", "AS"]))
        self.assertEqual({(r["status"], r["threshold_unit"]) for r in case["formal"]}, {("MET", "percent")})
        self.assertEqual(case["formal"], case["lead"])

    def test_bare_cohort_score_uses_its_vocabulary_independently_of_percent_cutoff(self):
        rules = [dict(gate(metric, "ge", 80), unit="%") for metric in ("iptm", "open_label")]
        case = self.run_study(rules, {"AG": {"iptm": (.4, None), "open_label": (.9, None)},
                                      "AS": {"iptm": (.9, None), "open_label": (90, "%")}},
                              schema="gx.evaluation_criteria/3")
        self.assertEqual(case["formal"], case["lead"])
        self.assertEqual(case["formal"], case["pi"])
        self.assertEqual(case["promotable"], ["AS"])
        self.assertEqual({(r["candidate"], r["metric_id"], r["unit"], r["threshold_unit"], r["status"])
                          for r in case["formal"]},
                         {("AG", "iptm", "1", "%", "UNMET"), ("AS", "iptm", "1", "%", "MET"),
                          ("AG", "open_label", "", "%", "UNASSESSED"), ("AS", "open_label", "%", "%", "MET")})

    def test_open_and_ambiguous_scales_belong_to_criteria_version(self):
        rules = [gate("plddt", "ge", .8), gate("open_label", "ge", .8)]
        readings = {"plddt": (.4, "1"), "open_label": (.4, "1")}
        case = self.run_study(rules, {"AG": readings, "AS": readings}, declared={"plddt": "%", "open_label": "%"})
        self.assertEqual({(row["status"], row["threshold_unit"], row["value"]) for row in case["formal"]},
                         {("UNASSESSED", None, .4)})
        self.assertEqual(case["lead"], case["formal"])
        self.assertEqual(case["pi"], case["formal"])

    def test_revision_accepts_explicit_scale_and_preserves_v2_validation(self):
        rule = dict(gate("custom_signal", "ge", 80), unit="%")
        criteria = dict(cpu.criteria(1, False, False), confidence_gates=[rule])
        self.assertFalse(sci_verification.validate_science_io_document(criteria)["valid"])
        criteria["schema"] = "gx.evaluation_criteria/3"
        validation = sci_verification.validate_science_io_document(criteria)
        self.assertTrue(validation["valid"], validation["errors"])
        case = self.run_study([rule], {"AG": {"custom_signal": (.4, None), "exploratory": (9, "nm")},
                                "AS": {"custom_signal": (.90, "1")}}, declared={"custom_signal": "1"},
                              schema=criteria["schema"], metrics={"custom_signal", "exploratory"},
                              cohort_name="instrument-readings.json", method="independent-meter")
        self.assertEqual((case["run"], case["promotable"]), ("CLOSED", ["AS"]))
        self.assertEqual(case["formal"], case["pi"])
        scored = [r for r in case["formal"] if r["metric_id"] == "custom_signal"]
        self.assertEqual(scored, [r for r in case["lead"] if r["metric_id"] == "custom_signal"])
        self.assertEqual({(r["status"], r["unit"], r["threshold_unit"]) for r in scored},
                         {("UNMET", "1", "%"), ("MET", "1", "%")})
        exploratory, = [r for r in case["formal"] if r["metric_id"] == "exploratory"]
        self.assertEqual((exploratory["value"], exploratory["status"]), (9, "OBSERVED_NO_THRESHOLD"))

    def test_pose_and_site_preserve_units_from_the_score_endpoint(self):
        pose = "complex_binder_pose_rmsd_angstrom"
        case = self.run_study([], {"AG": {pose: (.5, "nm")}, "AS": {pose: (5, "angstrom")}}, metrics={pose})
        self.assertEqual((case["run"], case["promotable"]), ("CLOSED", []))
        self.assertEqual(case["formal"], case["lead"])
        self.assertEqual(case["formal"], case["pi"])
        self.assertEqual({(r["value"], r["unit"], r["threshold_unit"], r["status"]) for r in case["formal"]},
                         {(.5, "nm", "angstrom", "UNMET"), (5, "angstrom", "angstrom", "UNMET")})
        site, coverage = "hotspot_hits", "hotspot_coverage"
        case = self.run_study([], {"AG": {site: (2, "nm"), coverage: (80, "%")},
                                  "AS": {site: (2, "1"), coverage: (.8, "1")}},
                              dimensions={"site_contact": {"required": True, "min_hotspot_hits": 2,
                                                            "min_hotspot_coverage": .75}},
                              metrics={site, coverage})
        self.assertEqual((case["run"], case["promotable"]), ("CLOSED", ["AS"]))
        self.assertEqual(case["formal"], case["lead"])
        self.assertEqual(case["formal"], case["pi"])
        self.assertEqual({(r["candidate"], r["metric_id"], r["status"]) for r in case["formal"]},
                         {("AG", site, "UNASSESSED"), ("AS", site, "MET"),
                          ("AG", coverage, "MET"), ("AS", coverage, "MET")})
        self.assertEqual({(r["candidate"], r["value"], r["unit"]) for r in case["formal"]
                          if r["metric_id"] == site}, {("AG", 2, "nm"), ("AS", 2, "1")})
        self.assertTrue(all(r["threshold_unit"] == "1" for r in case["formal"]))
        self.assertTrue(any(site in line and "2 nm" in line and "UNASSESSED" in line
                            for line in case["markdown"].splitlines()))
