"""Consumer contract for the signed orthogonal consensus reader."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gx_core.p0.consensus_inputs import ADAPTER, READER, bind_cohorts
from .test_phase1_commit1c import EC3_V3_SCRIPT, _load_mod, _open_temp_db, _run_real_job_settle, _seed_run


class ConsensusInputTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict("os.environ"))
        self.conn, self.assets = _open_temp_db(Path(self.enterContext(tempfile.TemporaryDirectory())))
        self.addCleanup(self.conn.close)
        self.run_id = "gxr_reader_test"
        _seed_run(self.conn, self.run_id)
        self.reader = _load_mod("test_signed_ec3_reader", EC3_V3_SCRIPT)

    def settle(self, job_id, cap, cohort, inputs=()):
        kind = "gx_candidate_cohort"
        result = _run_real_job_settle(self.conn, self.assets, run_id=self.run_id, job_id=job_id,
            capability_id=cap, capability_version="1", admission_inputs=list(inputs),
            outputs_contract=[{"name":"cohort.json", "kind":kind, "required":True}],
            staged_files={"cohort.json":json.dumps(cohort).encode()})
        self.assertEqual(result["status"], "SUCCEEDED")
        return self.conn.execute("SELECT artifact_ref FROM artifacts WHERE job_id=? AND kind=?", (job_id, kind)).fetchone()[0]

    def test_signed_reader_consumes_bound_flag_and_sealed_lineage_without_new_measurement(self):
        cap = "af2-macrocycle-cofold-eval"
        parent = self.settle("gxj_generation", "rfd4-macrocycle-design", {"candidates":[]})
        pin = self.assets.describe(parent)
        parent_input = {"role":"parent_cohort", "artifact_ref":parent, "sha256":pin["sha256"]}
        candidate = {"member_id":"control", "raw_measurements":{"chemical_identity_confirmed_flag":1},
                     "evaluation_lineage":{"parent_cohort_sha256":pin["sha256"]}}
        doc = {"schema":"gx.candidate_cohort/4", "produced_by":{"capability":cap+"@1"},
               "candidates":[candidate, {"member_id":"unmeasured"},
                             {**candidate, "evaluation_lineage":{"parent_cohort_sha256":"9"*64}},
                             {**candidate, "raw_measurements":{"chemical_identity_confirmed_flag":0}}]}
        source = self.settle("gxj_evaluation", cap, doc, [parent_input])
        bound = dict(primary_cohort=source, secondary_cohort=source, evaluation_criteria=parent)
        prepared = bind_cohorts(self.conn, self.run_id, READER, bound)
        view = self.assets.read_json(prepared["primary_cohort"])
        self.assertEqual(prepared, bind_cohorts(self.conn, self.run_id, READER, bound))
        self.assertEqual(self.assets.read_json(source), doc)
        self.assertEqual(prepared["primary_cohort"], prepared["secondary_cohort"])
        self.assertEqual(prepared["evaluation_criteria"], parent)
        self.assertEqual(view["input_representation"]["adapter"], ADAPTER)
        self.assertEqual(view["input_representation"]["source"]["artifact_ref"], source)
        original = self.reader._extract_side_summary(doc, candidate, struct_path=None, struct_sha=None)
        readings = [self.reader._extract_side_summary(view, row, struct_path=None, struct_sha=None) for row in view["candidates"]]
        self.assertIsNone(original["chemical_identity_confirmed"])
        self.assertEqual(original["generator_families"], [])
        self.assertEqual(readings[0]["generator_families"], ["rfd4"])
        self.assertIs(readings[0]["chemical_identity_confirmed"], True)
        self.assertIsNone(readings[1]["chemical_identity_confirmed"])
        self.assertEqual(readings[2]["generator_families"], [])
        self.assertIs(readings[3]["chemical_identity_confirmed"], False)
        self.assertEqual(view["candidates"][0]["chemical_identity"]["basis"], "producer_reported")
        self.assertEqual(bind_cohorts(self.conn, self.run_id, READER.replace("@3","@2"), bound), bound)
