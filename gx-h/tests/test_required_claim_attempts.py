"""A transient failure, retry and cached consumer share the admitted scientific requirement."""
import json
import shutil
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from gx_core.p0 import design_charter, research_report, upgrade_flags, v6_decisions, v6_goal, v6_jobs, v6_native
from gx_core.persistence import store
from tests import test_v62_outputs as series
from tests.test_v6_decisions import bind_native_fixture, branch, draft
from tests import test_v6_named_ports as named_ports
from tests.test_wave3_integrated_upgrade import _attach_run_flags


class RequiredClaimAttempts(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.enterContext(closing(store.open_store(self.work / "gx.db")))
        package = shutil.copytree(series.FIXTURE, self.work / "package")
        self.available = self.work / "instrument-ready"
        script = package / "measure.py"
        script.write_text("from pathlib import Path\n"
                          f"if not Path({str(self.available)!r}).exists():\n"
                          "    raise SystemExit('instrument offline')\n" + script.read_text())
        plugin = package / "gx_plugin.json"
        descriptor = json.loads(plugin.read_bytes())
        descriptor["extensions"].append({"id": "contract", "contract": "goal_method", "version": "1.0"})
        plugin.write_text(json.dumps(descriptor))
        rule = {"metric_id": "value", "output_name": "mean.json", "operator": ">=", "threshold": 3}
        contract = {"version": "fixture.instrument/1", "required_claims": {"instrument_mean": rule}}
        (package / "plugin.py").write_text(
            f"def contract(capability):\n    return {contract!r}\n"
            'def register(ctx):\n    ctx.capabilities.add_manifest("series.json")\n'
            f'    ctx.goal_methods.register("{series.METHOD}", science_contract=contract)\n')
        self.enterContext(patch.object(series, "FIXTURE", package))
        (self.work / "release").mkdir()
        (self.work / "release/contracts").symlink_to(Path(series.__file__).resolve().parents[1] / "contracts")
        self.run, self.source = series.start_series_goal(self, self.db, self.work)
        _attach_run_flags(self.db, self.run, {upgrade_flags.FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT: True})
        self.branch = None

    def measure(self, name):
        node = dict(op="add_node", node="local:" + name, branch=self.branch or "local:b", capability=series.METHOD,
                    inputs=[self.source], parameters={}, depends_on=[], question="Measure this archived series.")
        operations = [] if self.branch else [{**branch("b"), "budget_limits": {"cpu_seconds": 60, "job_submissions": 3}}]
        v6_goal.ensure_task(self.db, self.run)
        result = v6_decisions.adopt(self.db, **bind_native_fixture(self.db, self.run, self.work),
                                    decision=draft(*operations, node))
        if not self.branch:
            self.branch = result["aliases"]["local:b"]
        nid = result["aliases"]["local:" + name]
        return dict(named_ports.NamedOutputs.settle(self, [nid], self.db)[nid])

    def brief(self):
        v6_goal.ensure_task(self.db, self.run)
        return json.loads(self.db.execute("SELECT snapshot_json FROM research_contexts WHERE run_id=? "
            "ORDER BY event_cursor DESC LIMIT 1", (self.run,)).fetchone()[0])

    def close(self):
        close = v6_native._close_decision({"conclusion": "The instrument results are recorded.",
                                          "evidence_refs": [self.source], "stop_reason": "SCIENTIFIC_COMPLETION"})
        v6_decisions.adopt(self.db, **bind_native_fixture(self.db, self.run, self.work), decision=close)
        v6_jobs.advance(self.db, self.run)
        exported = research_report.export(self.db, self.run, self.work, {})
        result = Path(exported["result"])
        self.assertEqual(self.db.execute("SELECT status FROM v6_goals WHERE run_id=?", (self.run,)).fetchone()[0], "CLOSED")
        return json.loads(result.read_bytes()), result.with_name("REPORT.md").read_text()

    def test_failed_worker_can_close_with_named_missing_output(self):
        job = self.measure("first")
        self.assertEqual(job["status"], "FAILED")
        brief = self.brief()
        report, markdown = self.close()
        pending = [row for row in report["evidence_table"]["rows"] if row["dimension"] == "instrument_mean"]
        self.assertEqual([(r["job_id"], r["output_name"], r["status"]) for r in pending],
                         [(job["job_id"], "mean.json", "UNASSESSED")])
        self.assertIn("instrument_mean", markdown)
        self.assertEqual(brief["scientific_settlements"][0]["required_claim_assessments"][0]["status"], "UNASSESSED")

    def test_successful_retry_and_cache_preserve_the_failed_cursor(self):
        first = self.measure("first")
        failed = self.brief()
        self.available.touch()
        retry = self.measure("retry")
        self.brief()
        cached = self.measure("cached")
        final = self.brief()
        report, markdown = self.close()
        self.assertEqual((first["status"], retry["status"], cached["status"]), ("FAILED", "SUCCEEDED", "REUSED"))
        self.assertEqual(retry["job_id"], cached["job_id"])
        jobs = [first["job_id"], retry["job_id"]]
        old = design_charter.settlement_view(self.db, self.run, failed["trigger"]["through_cursor"], job_ids=jobs)
        self.assertEqual([(r["status"], r["job_id"]) for s in old for r in s["required_claim_assessments"]],
                         [("UNASSESSED", first["job_id"])])
        original, = [s for s in final["scientific_settlements"] if s["job_id"] == first["job_id"]]
        self.assertEqual(original["superseded_by_job_id"], retry["job_id"])
        self.assertEqual(original["superseded_claim_assessments"], old[0]["required_claim_assessments"])
        self.assertEqual([(r["status"], r["job_id"]) for s in final["scientific_settlements"]
                          for r in s["required_claim_assessments"]], [("MET", retry["job_id"])])
        self.assertEqual([(r["value"], r["status"]) for r in report["evidence_table"]["rows"]
                          if r["dimension"] == "instrument_mean"], [(3, "MET")])
        self.assertIn("instrument_mean", markdown)
