"""Use deposited alternatives without allowing a clash to vote on a different hotspot."""
from contextlib import ExitStack
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from gx_struct_math import check_clashes_and_hotspots, parse_mmcif_text
from tests import test_faithful_structure_readings as deposited


def interface_text(xs):
    def move(a):
        # Isolate two atom pairs from the rest of the structure.
        for i, name in enumerate(a['label_atom_id']):
            a['Cartn_x'][i], a['Cartn_y'][i], a['Cartn_z'][i] = str(100 + 20*i), '0', '0'
        ligand = deposited.idx(a, 1, 'CA')
        a['Cartn_x'][ligand] = '0'
        receptor = [i for i, chain in enumerate(a['label_asym_id']) if chain == 'A']
        near, contact = receptor[:2]
        a['Cartn_x'][contact] = '3'
        a['Cartn_x'][near] = str(xs[0])
        for x in xs[1:]:
            for col in a.values():
                col.append(col[near])
            a['Cartn_x'][-1] = str(x)
            a['id'][-1] = str(len(a['id']))
    return deposited.fixture(atoms=move)


def audit(struct, threshold, hotspots=None):
    return check_clashes_and_hotspots(struct, ligand_chain_id='P', receptor_chain_id='A',
        hotspots=hotspots or [dict(chain='A', scheme='author', number=1)], min_hotspot_hits=threshold)


class DepositedContactStates(unittest.TestCase):
    def test_same_address_clash_and_threshold(self):
        for xs in ([0.5], [1.5], [0.5, 1.5], [1.5, 0.5], [1.5, 6], [6, 1.5]):
            with self.subTest(xs=xs):
                read = audit(parse_mmcif_text(interface_text(xs)), 1)
                if 6 in xs:
                    self.assertEqual(read['cross_interface_severe_clash_count_range'], [0, 1])
                    self.assertEqual(read['effective_hotspot_hits_range'], [0, 1])
                    self.assertEqual(read['hotspot_verdict'], 'UNASSESSED')
                else:
                    self.assertEqual((read['cross_interface_severe_clash_count'],
                                      read['effective_hotspot_hits'], read['hotspot_verdict']), (1, 0, 'UNMET'))

    def test_shared_ligand_alternate_moves_between_hotspots_without_changing_total(self):
        def atoms(columns):
            template = {key: values[0] for key, values in columns.items()}
            for values in columns.values():
                values.clear()
            columns['label_alt_id'] = []
            for chain, seq, x, alt in [('A', 1, 0, '.'), ('A', 2, 20, '.'),
                                      ('P', 1, 3, 'A'), ('P', 1, 17, 'B')]:
                atom = dict(template, id=str(len(columns['id']) + 1), label_atom_id='CA', type_symbol='C',
                            label_asym_id=chain, auth_asym_id=chain, label_seq_id=str(seq), auth_seq_id=str(seq),
                            Cartn_x=str(x), Cartn_y='0', Cartn_z='0', label_alt_id=alt)
                for key in columns:
                    columns[key].append(atom[key])
        model = parse_mmcif_text(deposited.fixture(atoms=atoms))
        sites = [dict(chain='A', scheme='author', number=i) for i in (1, 2)]
        read = audit(model, 1, sites)
        self.assertEqual([site['effective_hit'] for site in read['hotspot_details']], [None, None])
        self.assertEqual((read['effective_hotspot_hits_range'], read['hotspot_verdict']), ([1, 1], 'MET'))

    def test_alternative_hit_counts_reach_the_closed_evidence_table(self):
        from gx_core.artifacts import ArtifactService
        from tests import test_unified_assessment_receipts as worker

        for positions, threshold, expected, limits in (([1.5, 0.5], 1, 'UNMET', [0, 0]),
                ([1.5, 6], 1, 'UNASSESSED', [0, 1]), ([6, 1.5], 2, 'UNMET', [0, 1])):
            with self.subTest(positions=positions, threshold=threshold), ExitStack() as cleanup:
                case = worker.UnifiedAssessmentReceipts()
                cleanup.callback(case.doCleanups)
                start = worker.series.start_series_goal

                def bind_hotspot(test, conn, work, *, readings, extra_files):
                    target = dict(readings, hotspot_residues=[dict(chain='A', scheme='author', number=1)])
                    path = Path(extra_files[0]['path'])
                    raw = path.read_bytes()
                    criteria = json.loads(raw)
                    old_target = criteria['target_spec_sha256']
                    criteria['target_spec_sha256'] = hashlib.sha256(json.dumps(target).encode()).hexdigest()
                    criteria['dimensions']['site_contact'].update(required=True, min_hotspot_hits=threshold)
                    path.write_text(json.dumps(criteria))
                    script = worker.series.FIXTURE / 'measure.py'
                    script.write_text(script.read_text().replace(old_target, criteria['target_spec_sha256'])
                        .replace(hashlib.sha256(raw).hexdigest(), hashlib.sha256(path.read_bytes()).hexdigest()))
                    return start(test, conn, work, readings=target, extra_files=extra_files)

                with patch.object(worker, 'TWO_CHAINS', interface_text(positions)), \
                     patch.object(worker.series, 'start_series_goal', bind_hotspot):
                    _, result, md = case.study({'frozen_closure_geometry': worker.claimed_range([0.128, 0.138])},
                                              [('GG', 'GG', 1.33)], {})
                conn, _, job, _ = case.artifacts
                ref, = conn.execute('SELECT receipt_artifact_ref FROM p0_sci_verification_receipts WHERE job_id=?',
                                    (job,)).fetchone()
                settled, = ArtifactService(conn).read_json(ref)['layer3_coordinate_recomputation']['structures']
                deposited_contacts = settled['clashes_and_hotspots']
                self.assertEqual(deposited_contacts['effective_hotspot_hits_range'], limits)
                self.assertEqual(deposited_contacts['hotspot_verdict'], expected)
                row, = [r for r in result['evidence_table']['rows'] if r['metric_id'] == 'effective_hotspot_hits'
                        and r.get('source_artifact_ref')]
                self.assertEqual((row['value_range'], row['threshold'], row['status']), (limits, threshold, expected))
                self.assertEqual(result['goal_status'], 'CLOSED')
                self.assertTrue(any('effective_hotspot_hits' in line and expected in line for line in md.splitlines()))

    def test_locked_stage1_can_read_ambiguous_count_and_host_retains_full_range(self):
        from tests.test_phase1_commit1c import CONTROLS_DIR, STAGE1_V7_SCRIPT
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            structure, target = work / 'deposited.cif', work / 'target.json'
            structure.write_text(interface_text([1.5, 6]))
            target.write_text(json.dumps({'schema':'gx.target_spec/2', 'target_id':'external',
                'entities':[{'chain':'A','role':'target'}, {'chain':'P','role':'binder'}]}))
            proc = subprocess.run([sys.executable, '-I', '-B', str(STAGE1_V7_SCRIPT),
                '--structure', str(structure), '--target-spec', str(target), '--binder-chain', 'P',
                '--controls', str(CONTROLS_DIR), '--out', str(work / 'output')], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            qc = json.loads((work/'output'/'stage1-qc.json').read_bytes())
            self.assertIsInstance(qc['clashes']['cross_interface_severe_clash_count'], int)
            self.assertEqual(qc['clashes']['cross_interface_severe_clash_count_range'], [0, 1])
            host = check_clashes_and_hotspots(parse_mmcif_text(structure.read_text()), ligand_chain_id='P',
                receptor_chain_id='A', resolved_measurement=True)
            self.assertEqual((host['cross_interface_severe_clash_count'],
                              host['cross_interface_severe_clash_status']), (None, 'UNASSESSED'))

    def test_7zkr_measures_each_frozen_quantity(self):
        root = Path(__file__).parent / 'fixtures/phase1_portable/7zkr'
        model = parse_mmcif_text((root/'af2_ffdd.cif').read_text())
        target = json.loads((root/'target-spec.json').read_bytes())
        for threshold, verdict in ((1, 'MET'), (2, 'UNMET')):
            read = check_clashes_and_hotspots(model, ligand_chain_id='B', receptor_chain_id='A',
                target_spec=target, hotspots=target['hotspot_residues'], min_hotspot_hits=threshold)
            self.assertEqual((read['cross_interface_severe_clash_count'], read['effective_hotspot_hits'],
                              read['hotspot_verdict']), (2, 1, verdict))


class ContactLocality(unittest.TestCase):
    def test_independent_alternates_grow_with_local_contacts(self):
        from unittest.mock import patch
        from gx_struct_math import geometry

        def independent(count):
            def atoms(columns):
                template = {k: v[0] for k, v in columns.items()}
                for col in columns.values():
                    col.clear()
                columns['label_alt_id'] = []
                for index in range(1, count + 1):
                    for chain, dx, alt in [('P', 0, '.'), ('A', 1, 'A'), ('A', 5, 'B')]:
                        atom = dict(template, label_atom_id='CA', type_symbol='C', label_alt_id=alt,
                                    label_asym_id=chain, auth_asym_id=chain, label_seq_id=str(index),
                                    auth_seq_id=str(index), Cartn_x=str(index*20 + dx), Cartn_y='0', Cartn_z='0',
                                    id=str(len(columns['id'])+1))
                        for key in columns:
                            columns[key].append(atom[key])
            return parse_mmcif_text(deposited.fixture(atoms=atoms))

        for count in (4, 32, 128):
            with self.subTest(count=count), patch.object(geometry, '_dist', wraps=geometry._dist) as measured:
                result = check_clashes_and_hotspots(independent(count), ligand_chain_id='P', receptor_chain_id='A')
                self.assertEqual(result['cross_interface_severe_clash_count_range'], [0, count])
                self.assertLessEqual(measured.call_count, 2*count)

    def test_deposited_6eqe(self):
        data = Path(__file__).resolve().parents[2] / 'examples/ispetase-immobilization/materials/6EQE.cif'
        struct = parse_mmcif_text(data.read_text())
        self.assertEqual(struct.chain('A').length, 265)
        self.assertTrue(any(a.alt_id for a in struct.raw_atoms))
        result = check_clashes_and_hotspots(struct, ligand_chain_id='A')
        self.assertEqual(result['intra_ring_clash_count_range'], [0, 0])
