"""Only the unclaimed Run decision can absorb a second commissioned result."""
from contextlib import closing
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from gx_core.artifacts import ArtifactService
from gx_core.native_release import native_state
from gx_core.p0 import harness_policy, v6_decisions, v6_goal, v6_jobs
from gx_core.persistence import store
from tests import test_v62_outputs as series
from tests.test_v6_decisions import bind_native_fixture, branch, draft


class PendingLead(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(native_state(self.work))
        self.db = self.enterContext(closing(store.open_store(self.work / 'gx.db')))
        self.run_id, raw = series.start_series_goal(
            self, self.db, self.work, module_policy={'brief_bytes': 4096},
            extra_spec={'harness_policy': harness_policy.VERSION})
        v6_goal.record_observation(self.db, self.run_id, raw, source='measurement',
                                   acquisition=series.acquired('sample'))
        call = bind_native_fixture(self.db, self.run_id, self.work)
        nodes = [dict(op='add_node', branch='local:sample', node='local:' + name, capability=series.METHOD,
                      inputs=[raw], parameters={}, question='Read series ' + name) for name in ('a', 'b')]
        request = draft({**branch(), 'budget_limits': {'job_submissions': 2, 'cpu_seconds': 120}}, *nodes)
        request['reconsider_when'] = [dict(event='job_settled', subject_ref=n['node']) for n in nodes]
        self.aliases = v6_decisions.adopt(self.db, **call, decision=request)['aliases']
        self.settle('a')
        self.ready = self.tick()
        self.assertIsNotNone(self.ready)

    def settle(self, name):
        node = self.db.execute('SELECT * FROM v6_nodes WHERE node_id=?', (self.aliases['local:' + name],)).fetchone()
        v6_jobs._finish(self.db, node, 'CANCELLED', reason='Source unavailable')

    def tick(self):
        return v6_goal.ensure_task(self.db, self.run_id)

    def status(self, task):
        return self.db.execute('SELECT status FROM tasks WHERE task_id=?', (task,)).fetchone()[0]

    def test_rollback_then_one_replacement_without_a_new_wake(self):
        self.settle('b')
        def published():
            return self.db.execute("SELECT count(*) FROM artifacts WHERE kind='research_brief'").fetchone()[0]
        before = published()
        with patch.object(v6_goal, 'persist_brief', side_effect=RuntimeError('rejected write')):
            with self.assertRaisesRegex(RuntimeError, 'rejected write'):
                self.tick()
        self.assertEqual(self.status(self.ready), 'READY')
        self.assertEqual(published(), before)
        new = self.tick()
        self.assertEqual(self.status(self.ready), 'CANCELLED')
        self.assertEqual(self.status(new), 'READY')
        self.assertEqual(published(), before + 1)
        self.assertIsNone(self.tick())
        snapshot = self.db.execute(
            'SELECT snapshot_json FROM v6_decision_tasks JOIN research_contexts USING(context_ref) WHERE task_id=?',
            (new,)).fetchone()[0]
        self.assertEqual([n['status'] for n in json.loads(snapshot)['nodes']], ['CANCELLED', 'CANCELLED'])

    def test_already_claimed_input_is_immutable(self):
        bind_native_fixture(self.db, self.run_id, self.work, task_id=self.ready)
        self.settle('b')
        self.assertIsNone(self.tick())
        self.assertEqual(self.status(self.ready), 'CLAIMED')

    def test_directory_sync_error_does_not_leave_an_unregistered_brief(self):
        self.settle('b')
        original = ArtifactService.install_prepared
        targets = []

        def fail_sync(service, prepared):
            targets.append(prepared.target)
            with patch('gx_core.artifacts.service.sync_directory_chain', side_effect=OSError('directory sync')):
                return original(service, prepared)

        with patch.object(ArtifactService, 'install_prepared', fail_sync):
            with self.assertRaisesRegex(OSError, 'directory sync'):
                self.tick()
        self.assertEqual(self.status(self.ready), 'READY')
        target, = targets
        self.assertFalse(target.exists())
        self.assertIsNotNone(self.tick())
