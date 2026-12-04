import json
import unittest

from gx_core.errors import ResourceDenied
from gx_core.p0 import v6_jobs, v6_native
from tests.test_wave2_brain_autonomy import _open_wave25_study


class GPUWaitTransitions(unittest.TestCase):
    def test_new_estimate_updates_parked_node_without_repeating_wait_event(self):
        study = _open_wave25_study(self)
        decision = study.call(study.lead, v6_native.DECIDE, {"decision": {
            "rationale": "Read the archived coordinate record.",
            "ops": [{"op": "add_node", "node": "local:qc", "capability": "deposited-polymer-record-qc@1",
                     "inputs": [study.materials[0]], "parameters": {}, "question": "Check the archive."}]}},
            "wait-test")
        node = v6_jobs._node(study.conn, study.run_id, decision["aliases"]["local:qc"])

        def sample(seconds):
            v6_jobs._record_wait(study.conn, node, ResourceDenied(f"GPU queue ahead: {seconds} seconds",
                                 details={"rule": "gpu_queue_wait", "ahead_seconds": seconds,
                                          "queue_wait_seconds": 1800}))

        def event_count():
            return study.conn.execute("SELECT count(*) FROM events WHERE subject_id=? AND kind='v6.node.waiting'",
                                      (node["node_id"],)).fetchone()[0]

        sample(2179)
        sample(2178)
        self.assertEqual(event_count(), 1)
        state = study.conn.execute("SELECT wait_json FROM v6_node_waits WHERE node_id=?", (node["node_id"],)).fetchone()
        self.assertEqual(json.loads(state[0])["details"]["ahead_seconds"], 2178)
        v6_jobs._record_wait(study.conn, node, ResourceDenied("other resource", details={"rule": "other"}))
        sample(2177)
        self.assertEqual(event_count(), 3)
