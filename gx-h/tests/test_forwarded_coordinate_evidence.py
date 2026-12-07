"""Ordinary CPU transfers retain the measured instance and contemporaneous receipts."""
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from gx_core.artifacts import ArtifactService
from gx_core.p0 import consumption_gate as gate, manifest, research_report, v6_goal, v62_sources, v62_outputs
from gx_core.persistence import store
from gx_core.web import research
from tests import test_coordinate_handoff_instances as coordinates
from tests import test_handoff_and_inflight_claims as cpu


class ForwardedCoordinateEvidence(unittest.TestCase):
    def pipeline(self, *, two=False):
        case = cpu.HandoffAndInflightClaims()
        self.addCleanup(case.doCleanups)
        start = cpu.series.start_series_goal
        ag, other = cpu._build_two_candidate_cif()

        def install(*args, **kwargs):
            pkg = cpu.series.FIXTURE
            script = pkg / 'handoff.py'
            if two:
                config = pkg / 'handoff.json'
                doc = json.loads(config.read_bytes())
                body = doc['manifest']
                body['entry']['argv_template'].insert(-1, '{in.control_coordinates}')
                body['outputs'][0]['source_roles'].append('control_coordinates')
                config.write_text(json.dumps(doc))
                script.write_text(script.read_text().replace('sys.argv[-2]', 'sys.argv[-3]'))
            else:
                with script.open('a') as out:
                    out.write("with (Path(sys.argv[-1]) / 'remeasured.cif').open('a') as f: f.write('\\n# archival copy\\n')\n")
            return start(*args, **kwargs)

        with (patch.object(cpu, 'HANDOFF_CAP', 'document-archive@1'),
              patch.object(cpu.series, 'start_series_goal', install),
              patch.object(cpu, '_build_two_candidate_cif', return_value=(coordinates.add_chain_q(ag), other))):
            tmp, db, rid, src, refs, _ = case._setup_workspace()
            gen, branch = case._dispatch(tmp, db, rid, cpu.GENERATOR, refs, local_name='gen')
            outputs = {o['output_name']: o for o in manifest.read_manifest(db, gen['job_id'])['completion']['outputs']}
            steps = [outputs['selected.cif']]
            parent, port = gen['node_id'], 'selected.cif'
            for hop in range(1 if two else 2):
                inputs = [*refs, parent]
                if two:
                    inputs.append(parent)
                draft = cpu.draft
                def select_ports(*ops):
                    if two:
                        ops[-1]['input_ports'].append({'index': 3, 'output': 'control.cif'})
                    return draft(*ops)
                with patch.object(cpu, 'draft', select_ports):
                    sent, _ = case._dispatch(tmp, db, rid, cpu.HANDOFF_CAP, inputs, local_name=f'copy{hop}',
                                             branch_id=branch, parent=parent, output_port=port, independent=hop > 0)
                self.assertEqual(sent['status'], 'SUCCEEDED', dict(sent))
                receipt = manifest.read_manifest(db, sent['job_id'])
                if two:
                    self.assertEqual({p['artifact_ref'] for p in receipt['admission']['inputs'][-2:]},
                                     {steps[0]['artifact_ref'], outputs['control.cif']['artifact_ref']})
                result, = receipt['completion']['outputs']
                steps.append(result)
                parent, port = sent['node_id'], 'remeasured.cif'
            rev, _ = case._dispatch(tmp, db, rid, cpu.DOWNSTREAM_CAP, [*refs, parent], local_name='review',
                                    branch_id=branch, parent=parent, output_port=port)
            self.assertEqual(rev['status'], 'SUCCEEDED', dict(rev))
        return case, tmp, db, rid, src, steps

    def test_two_coordinate_inputs_resolve_one_selected_structure_across_readers(self):
        case, tmp, db, rid, src, steps = self.pipeline(two=True)
        self.assertEqual(steps[0]['sha256'], steps[-1]['sha256'])
        assets = ArtifactService(db)
        child, parent = (assets.describe(o['artifact_ref']) for o in reversed(steps))
        for selection, same in (({'model_id': '1', 'chains': ('A', 'P', 'Q')}, True),
                                ({'model_id': '1', 'chains': ('A', 'P')}, False)):
            self.assertIs(v62_outputs._same_coordinate_instance(assets, child, parent, {}, selection), same)
        forwarded = steps[-1]['artifact_ref']
        allowed = gate.check_artifact_consumable(db, rid, forwarded, consumer_capability='collector@1',
                consumption_path='direct_artifact_ref', explicit_purpose=gate.PURPOSE_BACKBONE)
        self.assertTrue(allowed['eligible'] and allowed['checked'], allowed)
        result = case._close_and_export(tmp, db, rid, src)
        self.assertEqual((result['goal_status'], result['promotable_candidates']), ('CLOSED', ['AS']))
        row, = [r for r in result['evidence_table']['rows'] if r['dimension'] == 'independent_check']
        self.assertEqual((row['status'], row['affects_promotion']), ('UNMET', True))
        subject, = row['bound_evaluations']
        self.assertEqual(subject['conformer_structure_sha256'], steps[0]['sha256'])
        cursor = result['report_view']['as_of_seq']
        run = db.execute('SELECT * FROM runs WHERE run_id=?', (rid,)).fetchone()
        goal = db.execute('SELECT * FROM v6_goals WHERE run_id=?', (rid,)).fetchone()
        packet = json.loads(db.execute('SELECT snapshot_json FROM research_contexts WHERE run_id=? '
            'ORDER BY event_cursor DESC LIMIT 1', (rid,)).fetchone()[0])
        lead = v6_goal._brief(db, run, goal, packet['head'], [], cursor, None)
        pi = research.basis(tmp, run['project_ref'], rid, {'before_event': [str(cursor)]})
        for rows in ([r for job in lead['scientific_settlements'] for r in job.get('required_claim_assessments', [])],
                     pi['evidence_table']['rows']):
            same, = [r for r in rows if r.get('claim_binding_id') == row['claim_binding_id']]
            self.assertEqual((same['status'], same['affects_promotion'], same['bound_evaluations']),
                             ('UNMET', True, [subject]))
        paths = research_report.export(db, rid, tmp, {}, as_of_seq=cursor)
        self.assertIn(row['claim_binding_id'], Path(paths['report']).read_text())

    def test_positive_middle_does_not_erase_effective_refutation(self):
        case, tmp, db, rid, src, steps = self.pipeline()
        self.assertEqual(len({o['sha256'] for o in steps}), 3)
        assets = ArtifactService(db)
        crit = 'test-frozen-criteria'
        def record(step, status):
            item = assets.describe(step['artifact_ref'])
            doc = dict(consumption_eligibility=[dict(member_id='AG', criteria_sha256=crit,
                    downstream_purpose=gate.PURPOSE_BACKBONE, structure_sha256=step['sha256'],
                    output_name=step['output_name'], eligibility_status=status, reason=status)])
            data = json.dumps(doc).encode()
            pub = assets.publish_bytes(namespace=rid + '/review', rel_path=status + '.json',
                    kind='measurement', media_type='application/json', run_id=rid, data=data,
                    evidence_origin={'kind':'PRIMARY_ACQUIRED', 'history_complete': True, 'activity_id':status})
            index = v62_sources.document_index(data, 'json')
            with store.transaction(db):
                sid = v62_sources.persist_index(db, rid, pub.artifact_ref, pub.sha256, status, 'json',
                                                len(data), {}, index)
                ev = store.append_event(db, run_id=rid, kind='fixture.review', actor='test')
                gate.record_receipt_and_eligibility(db, run_id=rid, job_id=item['job_id'], capability='review@1',
                    receipt_artifact_ref=pub.artifact_ref, receipt_sha256=pub.sha256, receipt_doc=doc,
                    published_by_name={step['output_name']:step}, settlement_event_id=ev)
            return ev, sid

        def states(cursor):
            states = []
            for step in steps:
                try:
                    gate.check_artifact_consumable(db, rid, step['artifact_ref'], consumer_capability='collector@1',
                        consumption_path='direct_artifact_ref', explicit_purpose=gate.PURPOSE_BACKBONE,
                        member_id='AG', criteria_sha256=crit, through_event=cursor)
                    states.append('ELIGIBLE')
                except gate.ConsumptionEligibilityBlocked as exc:
                    states.append(exc.details['eligibility_status'])
            return states

        record(steps[0], 'INELIGIBLE_UNASSESSED')
        mid, _ = record(steps[1], 'ELIGIBLE')
        self.assertEqual(states(mid), ['INELIGIBLE_UNASSESSED', 'ELIGIBLE', 'ELIGIBLE'])
        bad, sid = record(steps[0], 'INELIGIBLE_REJECTED')
        self.assertEqual(states(bad), ['INELIGIBLE_REJECTED'] * 3)
        with store.transaction(db):
            store.transition(db, machine='source', subject_id=sid, to_state='RETRACTED', actor='operator')
        self.assertEqual(states(v62_sources.head_seq(db)), states(mid))
        self.assertEqual(states(bad), ['INELIGIBLE_REJECTED'] * 3)
        self.assertEqual(case._close_and_export(tmp, db, rid, src)['goal_status'], 'CLOSED')


if __name__ == '__main__':
    unittest.main()
