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


class PredictionDiagnostics(unittest.TestCase):
    def test_new_work_selects_the_diagnostic_version_and_honors_an_explicit_pin(self):
        from gx_core.p0.version_routing import resolve_with_receipt

        family = "horizyn1-author-search"
        scope = dict(enabled={family + "@2", family + "@3"}, selectable=set(), disabled=set(), is_banned=lambda _: False)
        self.assertEqual(resolve_with_receipt(family, scope)[0], family + "@3")
        self.assertEqual(resolve_with_receipt(family + "@2", scope)[0], family + "@2")

    def test_timeout_records_last_stage_without_publishing_a_ranking(self):
        from threading import Event, Thread
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            entry = d / "adapters/scientific/enzyme_horizyn/entry.py"
            entry.parent.mkdir(parents=True)
            entry.write_text('import time,sys\ndef run(args):\n print("fixture entered",file=sys.stderr,flush=True)\n time.sleep(90)\n')
            entry.with_name('adapter.py').write_text('def parse(*args):raise AssertionError("no ranking")')
            (d/'query.json').write_text('{}')
            (d/'contract.py').write_text('def normalize(request,pool):return request')
            args = [sys.executable, '-IB', str(job_script('org.gx.enzyme-horizyn-author-public','score.py')),
                    '--pool-name','horizyn_author','--query',str(d/'query.json'),'--contract',str(d/'contract.py'),
                    '--native-entry',str(entry),'--out-dir',str(d/'out')]
            for name in ('targets','source','config','checkpoint','author-fasta'):
                args.extend(['--'+name,str(d/'unused')])
            with subprocess.Popen(args, stderr=subprocess.PIPE, text=True) as proc:
                entered = Event()
                messages = []
                def read_log():
                    for line in proc.stderr:
                        messages.append(line)
                        if 'fixture entered' in line:
                            entered.set()
                reader = Thread(target=read_log)
                reader.start()
                try:
                    self.assertTrue(entered.wait(8), ''.join(messages))
                finally:
                    proc.kill()
                    proc.wait()
                    reader.join()
                self.assertNotEqual(proc.returncode,0)
                self.assertFalse((d/'out/report.json').exists())
                self.assertTrue(any('"stage": "native_scoring"' in line and 'elapsed_seconds' in line for line in messages))
