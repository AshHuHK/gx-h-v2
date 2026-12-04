"""Replay a blocked native scorer and an Amber failure without model weights or GPUs."""
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

INSTALLED = Path(__file__).resolve().parents[1] / 'plugins/installed'


def job_script(package, filename):
    return sorted((INSTALLED / package).glob('*/job-scripts/' + filename))[-1]


class AmberDiagnostics(unittest.TestCase):
    def test_new_work_selects_the_diagnostic_version_and_honors_an_explicit_pin(self):
        from gx_core.p0.version_routing import resolve_with_receipt

        family = "colabfold-af2-fold"
        scope = dict(enabled={family + "@2", family + "@3"}, selectable=set(), disabled=set(), is_banned=lambda _: False)
        self.assertEqual(resolve_with_receipt(family, scope)[0], family + "@3")
        self.assertEqual(resolve_with_receipt(family + "@2", scope)[0], family + "@2")

    def test_amber_failure_retains_only_matching_unrelaxed_coordinates(self):
        script = job_script('org.gx.model-colabfold','colabfold_af2_fold.py')
        spec = importlib.util.spec_from_file_location('gx_test_colabfold',script)
        fold = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(fold)
        name = 'query_unrelaxed_alphafold2_ptm_model_1_seed_000.pdb'
        with tempfile.TemporaryDirectory() as tmp:
            d=Path(tmp)
            (d/'params').mkdir()
            for path in ['params/download_finished.txt','params/download_complexes_multimer_v3_finished.txt','colabfold_batch']:
                (d/path).touch()
            (d/'input.fasta').write_text('>query\nACDEG\n')
            pdb=''.join(f"ATOM  {i:5d}  CA  {aa} A{i:4d}    {float(i):8.3f}{1.:8.3f}{2.:8.3f}{1.:6.2f}{90.:6.2f}           C\n"
                        for i,aa in enumerate(('ALA','CYS','ASP','GLU','GLY'),1))
            for case in ('valid','wrong-sequence','bad-quality','missing'):
                with self.subTest(case=case):
                    out=d/case
                    def failed(argv,stdout,**kwargs):
                        folder=Path(argv[-1])
                        if case!='missing':
                            coord=pdb.replace('CYS','ALA') if case=='wrong-sequence' else pdb
                            (folder/name).write_text(coord)
                            (folder/name.replace('unrelaxed','scores').replace('.pdb','.json')).write_text(
                                json.dumps({'plddt': [999 if case=='bad-quality' else 90]*5}))
                        stdout.write('amber_minimize: Minimization failed after 100 attempts.\n')
                        return subprocess.CompletedProcess(argv,1)
                    argv=[str(script),'--input',str(d/'input.fasta'),'--msa-a3m',str(d/'input.fasta'),
                          '--data-dir',str(d),'--model-type','auto','--num-models','1','--num-recycles','1',
                          '--num-seeds','1','--random-seed','0','--amber-relax','true','--use-gpu-relax','false','--out',str(out)]
                    with patch.object(sys,'argv',argv),patch.object(sys,'executable',str(d/'python')), \
                            patch.object(fold,'verify_all_af2_weights',return_value={}),patch.object(subprocess,'run',side_effect=failed):
                        with self.assertRaises(fold.Refused):
                            fold.main()
                    self.assertFalse((out/'inference.json').exists())
                    receipt=out/'unrelaxed-references.json'
                    if case=='valid':
                        data=json.loads(receipt.read_text())
                        self.assertEqual(data['relaxation'],'FAILED')
                        ref,=data['structures']
                        self.assertEqual((out/ref['path']).read_text(),pdb)
                        self.assertEqual(ref['sha256'],hashlib.sha256(pdb.encode()).hexdigest())
                    else:
                        self.assertFalse(receipt.exists())
