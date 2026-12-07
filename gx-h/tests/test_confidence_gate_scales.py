"""A frozen confidence gate keeps its own scale throughout a real CPU run."""
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from gx_core.p0 import conversation_science, manifest, research_report, v6_goal, v62_lead
from tests import test_handoff_and_inflight_claims as cpu


def gate(metric, operator, threshold):
    return dict(metric=metric, operator=operator, threshold=threshold, scope="complex",
                required=True, origin="pi_specified")


class FrozenConfidenceScales(unittest.TestCase):
    def run_study(self, rules, scores, *, claims=True, declared=None, version="1"):
        engine = cpu.HandoffAndInflightClaims()
        self.addCleanup(engine.doCleanups)
        make_criteria, make_cohort, start = cpu.criteria, cpu.cohort, cpu.series.start_series_goal

        capability = cpu.GENERATOR.partition("@")[0] + "@" + version

        def criteria(*args, **kwargs):
            return dict(make_criteria(*args, **kwargs), confidence_gates=rules)

        def cohort(name, *args, **kwargs):
            doc = make_cohort(name, *args, **kwargs)
            doc["candidates"][0]["scores"] = [
                dict(metric=metric, value=value, unit=unit, capability=cpu.GENERATOR)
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
        pi = conversation_science.project(conn, rid)
        result = engine._close_and_export(tmp, conn, rid, src)
        files = research_report.export(conn, rid, tmp, {})
        md = Path(files["report"]).read_text()
        fields = ("candidate", "metric_id", "value", "unit", "operator", "threshold", "threshold_unit",
                  "status", "criteria_source_ref", "source_artifact_ref")
        def facts(rows):
            return [{k: r.get(k) for k in fields} for r in rows if r.get("dimension") == "confidence_gate"]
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

    def test_open_name_and_plddt_use_the_bound_declaration_and_preserve_unknown(self):
        for version, unit, status in (("1", "1", "UNMET"), ("2", "percent", "MET")):
            with self.subTest(unit=unit):
                measurements = {"plddt": (.4, "1"), "open_label": (.4, "1"), "undocumented": (9, "nm")}
                case = self.run_study([gate(metric, "ge", .8) for metric in measurements],
                                      {"AG": measurements, "AS": measurements},
                                      declared={"plddt": unit, "open_label": unit}, version=version)
                self.assertEqual(case["promotable"], [])
                for row in case["formal"]:
                    unknown = row["metric_id"] == "undocumented"
                    self.assertEqual((row["status"], row["threshold_unit"], row["value"]),
                                     ("UNASSESSED", None, 9) if unknown else (status, unit, .4))
                self.assertEqual(case["formal"], case["lead"])
                self.assertEqual(case["formal"], case["pi"])
