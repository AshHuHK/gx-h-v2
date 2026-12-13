"""G-010.1. Both the target and the reference change the measured difference."""
import json
import unittest
from unittest.mock import patch

from gx_core.errors import SchemaInvalid
from gx_core.p0 import manifest, v6_decisions, v6_goal
from tests import test_phase17_equivalence as fixture


class ObservationSources(unittest.TestCase):
    def start(self, *, partial):
        case = fixture.Observable()
        self.addCleanup(case.doCleanups)
        write = fixture.instrument

        def paired(path, name, spec, **kwargs):
            write(path, name, spec, **kwargs)
            if partial:
                # Edit the fixture before installation and pinning. The executable still reads both.
                file = path / (name + ".json")
                bundle = json.loads(file.read_bytes())
                bundle["manifest"]["outputs"][0]["source_roles"] = ["target"]
                file.write_text(json.dumps(bundle))

        with patch.object(fixture, "instrument", paired):
            case.start(paired=True)
        changed = case.assets.put(run_id=case.run, content='{"readings":[13,15,17]}',
            kind="observation", media_type="application/json", put_by="test", origin="INGEST").artifact_ref
        self.assertNotEqual(case.assets.describe(changed)["sha256"], case.assets.describe(case.other)["sha256"])
        v6_goal.record_observation(case.db, case.run, changed, source="second-reference")
        self.assertIsNotNone(v6_goal.ensure_task(case.db, case.run))
        case.bind()
        cancel, c, downstream = case.replacement()
        # Reverse wire order to prove that the identity follows each role.
        c["inputs"] = [dict(role="reference", ref=changed if partial else case.other),
                       dict(role="target", ref=case.raw)]
        return case, (cancel, c, downstream)

    def test_different_reference_hidden_from_source_roles_is_unknown(self):
        case, ops = self.start(partial=True)
        head = v6_decisions.head(case.db, case.run)
        with self.assertRaises(SchemaInvalid) as error:
            case.decide(*ops)
        self.assertEqual(error.exception.details["reason"], "observation_unknown")
        self.assertEqual(error.exception.details["field"], "ops[1].equivalent_to")
        self.assertEqual(v6_decisions.head(case.db, case.run), head)
        self.assertEqual([case.state(n)["status"] for n in ("B", "E")], ["PENDING", "PENDING"])
        self.assertEqual(case.db.execute("SELECT count(*) FROM jobs").fetchone()[0], 0)

    def test_explicit_sources_keep_both_roles_across_methods(self):
        case, ops = self.start(partial=False)
        case.decide(*ops)
        case.gate.touch()
        case.settle("B", "E2", "F")
        for name in ("B", "C"):
            row = case.state(name)
            self.assertEqual(row["status"], "SUCCEEDED")
            receipt = manifest.read_manifest(case.db, row["job_id"])["admission"]
            self.assertEqual({v["role"]: v["artifact_ref"] for v in receipt["inputs"]},
                             {"target": case.raw, "reference": case.other})
        self.assertEqual(case.settlement("C")["observation_equivalence"],
                         dict(status="confirmed", reason=None, equivalent_to=case.ids["B"]))
        self.assertEqual(case.assets.read_json(case.state("E2")["result_ref"]), {"value": 0})
