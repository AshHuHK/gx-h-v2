import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugins/installed/org.gx.eval-cards.macrocycle"

def member(name, evaluation, pose, seed, value):
    return {"member_id":name,"candidate_id":name,"evaluation_id":evaluation,"seed":seed,"chemistry":"linear",
            "structure":{"path":pose+".cif"}, "length":65,
            "raw_measurements":{"binder_mean_plddt":92,"iptm":value,"ipae_angstrom":3}}

def run_card(rows, version):
    script = next(PLUGIN.glob(f"*/job-scripts/eval_protein_binder_standard_v{version}.py"))
    with tempfile.TemporaryDirectory() as temp:
        path = Path(temp)
        doc={"schema":"gx.candidate_cohort/4","candidates":rows}
        src=path/"report.json"
        src.write_text(json.dumps(doc))
        subprocess.run([sys.executable,"-B",str(script),"--report-json",str(src),"--out",temp],check=True,capture_output=True)
        return json.loads((path/"eval-verdict.json").read_bytes())

class BinderStatistics(unittest.TestCase):
    def test_denominators_with_import_alias_and_an_independent_same_value(self):
        from gx_core.p0.version_routing import resolve_with_receipt
        cap="eval-protein-binder-standard"
        ver=resolve_with_receipt(cap,dict(enabled={cap+"@3",cap+"@4"},selectable=set(),disabled=set(),is_banned=lambda _:False))[0]
        version=ver.rsplit("@",1)[1]
        a=member("X","ev1","pose-a",11,0.86)
        b=member("Y","ev2","pose-b",11,0.43)
        for rows,n,d in (([a,b,a],1,2),([a,b,dict(a,seed=12)],2,3)):
            with self.subTest(expected=(n,d)):
                out=run_card(rows,version)
                self.assertEqual((out["passed_count"],out["evaluated_count"]),(n,d))
                rate=next(s for s in out["evidence_summary"] if s["statistic"]=="pass_rate")
                self.assertEqual((rate["n_received"],rate["n_used"],rate["numerator"],rate["denominator"]),(3,d,n,d))
                self.assertEqual(len(rate["source_rows"]),3)
        self.assertEqual(run_card([a,b,a],"3")["passed_count"],2)

    def test_per_conformer_readings_and_representative_are_order_independent(self):
        a=member("X","ev1","pose-a",11,0.86)
        b=member("X","ev2","pose-b",27,0.92)
        seen=[]
        for rows in ([a,b],[b,a]):
            out=run_card(rows,"4")
            measured={(m["conformer"],m["seed"]): next(x["measured"] for x in m["checks"] if x["metric"]=="iptm")
                      for m in out["members"]}
            self.assertEqual(measured,{("pose-a.cif",11):.86,("pose-b.cif",27):.92})
            rep=out["representative"]
            self.assertIn("selection_basis",rep)
            pointer=rep["source_row"]["row_id"]
            self.assertEqual(rows[int(pointer.rsplit("/",1)[1])]["evaluation_id"],rep["evaluation_id"])
            seen.append((rep["evaluation_id"],rep["conformer"]))
        self.assertEqual(seen[0],seen[1])
