"""Scientific graph edges retain the producer identity when the consumer binds its port."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from gx_core.artifacts import ArtifactService
from gx_core.p0 import consumption_gate, manifest, v6_decisions
from gx_core.persistence import store
from tests import test_v62_outputs as series, test_v6_named_ports as graph_fixture
from tests.test_declared_consumer_preflight import TWO_CHAINS
from tests.test_v6_decisions import bind_native_fixture, branch, draft


class EmptyGraphInput(unittest.TestCase):
    def graph(self, dispositions, *, selected=True):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        package = shutil.copytree(series.FIXTURE, tmp / "package")
        spec = package / "series.json"
        bundle = json.loads(spec.read_bytes())
        if selected:
            bundle["manifest"]["applicable_domain"] = {
                "gx.science_handoff/1": {"port_purposes": {"readings": "general_downstream"}}}
        bundle["manifest"]["outputs"] = [{
            "name": "candidate-cohort.json", "kind": "file:gx_candidate_cohort", "required": True,
            "media_type": "application/json", "nature": "analysis", "source_roles": ["readings"],
        }]
        spec.write_text(json.dumps(bundle))
        (package / "measure.py").write_text(
            "import json, sys\nfrom pathlib import Path\n"
            "data = json.loads(Path(sys.argv[1]).read_bytes())\n"
            "(Path(sys.argv[2])/'candidate-cohort.json').write_text(json.dumps(data.get('cohort', data)))\n"
        )
        self.enterContext(patch.object(series, "FIXTURE", package))
        db = self.enterContext(closing(store.open_store(tmp / "gx.db")))
        (tmp / "release").mkdir()
        (tmp / "release/contracts").symlink_to(Path(series.__file__).resolve().parents[1] / "contracts",
                                                target_is_directory=True)
        structure = tmp / "shared.cif"
        structure.write_text(TWO_CHAINS)
        digest = hashlib.sha256(structure.read_bytes()).hexdigest()
        members = []
        for name, rejected in dispositions:
            row = dict(candidate_id=name, chemistry="linear", structure={"sha256": digest})
            if rejected:
                row["verdicts"] = dict(overall_verdict="REJECTED", passed_all=False)
            members.append(row)
        cohort = dict(schema="gx.candidate_cohort/4", target_id="fixture", cohort_id="scan", candidates=members)
        self.run, original = series.start_series_goal(self, db, tmp, readings={"cohort":cohort},
                                                      extra_files=[{"role":"coordinates","path":str(structure)}])
        def node(name, ref, **kw):
            return dict(op="add_node", branch="local:sample", node="local:"+name, capability=series.METHOD,
                        inputs=[ref], parameters={}, depends_on=[] if ref == original else [ref],
                        question="Inspect the candidate set.", **kw)

        graph = draft({**branch(), "budget_limits": {"job_submissions": 3, "cpu_seconds": 60}},
                      node("producer", original), node("default", "local:producer"),
                      node("named", "local:producer", input_ports=[{"index": 0, "output": "candidate-cohort.json"}]))
        call = bind_native_fixture(db, self.run, tmp)
        aliases = v6_decisions.adopt(db, **call, decision=graph)["aliases"]
        nodes = {name: aliases["local:"+name] for name in ("producer", "default", "named")}
        all_rows = graph_fixture.NamedOutputs.settle(self, nodes.values(), db)
        rows = {name: all_rows[node_id] for name, node_id in nodes.items()}
        self.assertEqual(rows["producer"]["status"], "SUCCEEDED")
        self.assertEqual(ArtifactService(db).read_json(rows["producer"]["result_ref"]), cohort)
        return db, rows

    def assert_skipped(self, db, rows):
        for path in ("named", "default"):
            with self.subTest(path=path):
                self.assertEqual(rows[path]["status"], "SKIPPED_UPSTREAM_EMPTY")
                self.assertIsNone(rows[path]["job_id"])
        self.assertEqual(db.execute("SELECT count(*) FROM jobs WHERE run_id=?", (self.run,)).fetchone()[0], 1)

    def test_confirmed_empty_producer_skips_each_graph_edge(self):
        db, rows = self.graph([])
        (summary,) = db.execute("SELECT summary_json FROM p0_sci_verification_receipts WHERE job_id=?",
                                (rows["producer"]["job_id"],)).fetchone()
        self.assertEqual(json.loads(summary)["overall_scientific_verdict"], consumption_gate.NATIVE_EMPTY_STATUS)
        self.assert_skipped(db, rows)

    def test_all_rejected_producer_skips_each_graph_edge(self):
        db, rows = self.graph([("B", True)])
        self.assert_skipped(db, rows)

    def test_eligible_member_with_same_structure_as_rejected_member_reaches_worker(self):
        db, rows = self.graph([("A", False), ("B", True)])
        assets = ArtifactService(db)
        for path in ("named", "default"):
            with self.subTest(path=path):
                consumer = rows[path]
                self.assertIn(consumer["status"], ("SUCCEEDED", "REUSED"))
                [bound] = manifest.read_manifest(db, consumer["job_id"])["admission"]["inputs"]
                self.assertEqual(bound["role"], "readings")
                self.assertNotEqual(bound["artifact_ref"], rows["producer"]["result_ref"])
                for ref in (bound["artifact_ref"], consumer["result_ref"]):
                    self.assertEqual([r["candidate_id"] for r in assets.read_json(ref)["candidates"]], ["A"])


    def test_ordinary_analysis_reads_the_complete_cohort(self):
        db, rows = self.graph([("A", False), ("B", True)], selected=False)
        parent = rows["producer"]["result_ref"]
        for edge in ("named", "default"):
            node = rows[edge]
            self.assertIn(node["status"], ("SUCCEEDED", "REUSED"))
            entry, = manifest.read_manifest(db, node["job_id"])["admission"]["inputs"]
            self.assertEqual(entry["artifact_ref"], parent)
            self.assertEqual([r["candidate_id"] for r in ArtifactService(db).read_json(node["result_ref"])["candidates"]],
                             ["A", "B"])
