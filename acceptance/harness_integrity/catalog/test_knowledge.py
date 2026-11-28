"""Normal package install, verified source, Lead discovery and scoped researcher reuse."""
import ast
from contextlib import redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from acceptance.harness_refactor.catalog import test_open_discovery
from gx_core import config
from gx_core.hostobs import codex_roles, host_policy
from gx_core.p0 import cli
from gx_core.plugins.catalog import package_digest

ROOT = Path(__file__).resolve().parents[3]
PLUGIN = "org.gx.percentile-comparability"
PROVIDER = PLUGIN + "@1.0.0"
SKILL = "percentile-comparability@1"
PACKAGE = ROOT / "gx-h/plugins/installed" / PLUGIN / "1.0.0"


class Knowledge(unittest.TestCase):
    admit = test_open_discovery.OpenDiscovery.admit

    def cli(self, *args):
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.main(["plugin", *args])
        self.assertEqual(code, 0, out.getvalue())
        return json.loads(out.getvalue())

    def test_install_verify_repeat_and_evidence(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        deploy = folder / "station"
        cfg = deploy / "config"
        cfg.mkdir(parents=True)
        registry = cfg / "workflow_packages.json"
        installation = json.loads((config.CONFIG_DIR / "workflow_packages.json").read_bytes())
        registry.write_text(json.dumps(dict(installation, plugins=[])))
        self.enterContext(patch.object(config, "HARNESS_ROOT", deploy))
        self.enterContext(patch.object(config, "CONFIG_DIR", cfg))
        digest = self.cli("digest", str(PACKAGE))["sha256"]
        first = self.cli("install", str(PACKAGE), "--sha256", digest)
        self.assertEqual(self.cli("install", str(PACKAGE), "--sha256", digest), first)
        self.assertEqual(len(self.cli("list")["plugins"]), 1)
        verified = self.cli("verify", PROVIDER)["plugins"][0]
        self.assertEqual(verified["contributions"], dict(knowledge_skills=[SKILL], tools=[], capabilities=[], workflows=[]))
        self.assertEqual(verified["sha256"], digest)
        self.assertIsNone(verified["namespace"])
        source = (PACKAGE / "source.txt").read_bytes()
        card = json.loads((PACKAGE / "skill.json").read_bytes())
        self.assertEqual(card["source"]["sha256"], hashlib.sha256(source).hexdigest())
        provenance = json.loads(Path(__file__).with_name("source-receipt.json").read_bytes())
        self.assertEqual(hashlib.sha256(source).hexdigest(), provenance["excerpt_sha256"])

    def test_original_wheel_excerpt(self):
        provenance = json.loads(Path(__file__).with_name("source-receipt.json").read_bytes())
        wheel = Path(os.environ.get("GX_NUMPY_SOURCE_WHEEL", ROOT / "release-assets/python" / provenance["wheel"]))
        if wheel.exists() or "GX_NUMPY_SOURCE_WHEEL" in os.environ:
            self.assertEqual(hashlib.sha256(wheel.read_bytes()).hexdigest(), provenance["wheel_sha256"])
            with zipfile.ZipFile(wheel) as archive:
                member = archive.read(provenance["member"])
        else:
            from importlib.metadata import distribution
            installed = distribution("numpy")
            self.assertEqual(installed.version, "1.26.4")
            member = installed.locate_file(provenance["member"]).read_bytes()
        self.assertEqual(hashlib.sha256(member).hexdigest(), provenance["member_sha256"])
        source = (PACKAGE / "source.txt").read_bytes()
        module = ast.parse(member)
        percentile = next(n for n in module.body if getattr(n, "name", "") == "percentile")
        self.assertEqual(source, (ast.get_docstring(percentile) + "\n").encode())
        self.assertEqual((percentile.lineno, percentile.end_lineno), (3993, 4284))

    def test_bad_ground_or_code_never_installs(self):
        from gx_core.plugins.cli import _install
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        registry = folder / "workflow_packages.json"
        registry.write_text('{"plugins":[]}')
        for defect, reason in (("digest", "digest"), ("quote", "quote"), ("offset", "char_start"),
                               ("code", "Knowledge packages")):
            with self.subTest(defect=defect):
                copy = folder / defect
                shutil.copytree(PACKAGE, copy)
                card = json.loads((copy / "skill.json").read_bytes())
                if defect == "code":
                    (copy / "inference.py").write_text("raise RuntimeError()")
                elif defect == "offset":
                    card["source"]["char_start"] = 0
                    (copy / "skill.json").write_text(json.dumps(card))
                else:
                    card["source"]["sha256" if defect == "digest" else "quote"] = "different source content"
                    (copy / "skill.json").write_text(json.dumps(card))
                with self.assertRaisesRegex(ValueError, reason):
                    _install(copy, package_digest(copy), folder / "installed", registry)
        self.assertEqual(json.loads(registry.read_bytes()), {"plugins":[]})

    def test_warm_lead_query_sees_later_install(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        site = shutil.copytree(config.CONFIG_DIR, folder / "config")
        registry = site / "workflow_packages.json"
        table = json.loads(registry.read_bytes())
        table["plugins"] = [row for row in table["plugins"] if row["path"] != PLUGIN + "/1.0.0"]
        registry.write_text(json.dumps(table))
        self.enterContext(patch.object(config, "CONFIG_DIR", site))
        s, lead = self.admit("Which quantiles can these two instrument reports compare?")
        s.call(lead, "gx_query_catalog", {"kind":"all", "pi_method_scope":[]}, "opening")
        question = {"kind":"skill", "query":SKILL}
        self.assertEqual(s.call(lead, "gx_query_catalog", question, "before-install")["total"], 0)
        self.cli("install", str(PACKAGE), "--sha256", package_digest(PACKAGE))
        self.cli("verify", PROVIDER)
        updated = s.call(lead, "gx_query_catalog", question, "after-install")
        self.assertEqual(updated["items"][0]["reference"], SKILL)
        self.assertFalse(updated["items"][0]["execution_granted"])

    def test_catalog_roles_outputs_and_second_project_reuse(self):
        from gx_core.errors import GxError
        receipts = []
        for quantity, question in (("temperature", "Are station temperature percentiles comparable across instruments?"),
                                   ("pressure", "Can pooled and per-channel pressure percentiles be compared?")):
            measurement = f"measured {quantity}"
            s, lead = self.admit(question, {"research_effort":"medium", "research_modules":["ad_hoc@1"],
                "input_files":[{"role":"procedure_source", "path":str(PACKAGE/"source.txt")}]})
            lead_row = s.conn.execute("SELECT * FROM p0_roots WHERE task_id=?", (lead.task_id,)).fetchone()
            prompt = s.roots._settings(dict(lead_row), new=True)["developerInstructions"]
            self.assertIn("Skills, databases, methods and recipes", prompt)
            overview = s.call(lead, "gx_query_catalog", {"kind":"all","pi_method_scope":[], "limit":1}, "overview")
            self.assertEqual(len(overview["items"]), 1)
            for kind in ("database", "method", "recipe", "skill"):
                self.assertGreater(overview["matched_by_kind"][kind], 0)
            search = s.call(lead, "gx_query_catalog", {"kind":"skill","query":"percentile QC",
                "required_outputs":["comparability assessment", measurement]}, "search")
            row = next(i for i in search["items"] if i["reference"] == SKILL)
            self.assertEqual(row["use"], "knowledge_only")
            self.assertEqual(row["status"], "available")
            self.assertFalse(row["execution_granted"])
            self.assertEqual(row["required_outputs_missing"], [measurement])
            detail = s.call(lead, "gx_query_catalog", {"kind":"skill","reference":SKILL,"provider":PROVIDER}, "OpenSkill")
            self.assertIn("percentile defaults to linear", " ".join(detail["spec"]["instructions"]))
            self.assertEqual(detail["spec"]["source"], json.loads((PACKAGE/"skill.json").read_bytes())["source"])
            with self.assertRaises(GxError):
                s.call(lead, "gx_select_capability", {"action":"enable","revision":0,"method":SKILL}, "select-as-method")
            historical = s.call(lead, "gx_query_catalog", {"kind":"skill","reference":"gx-understand@legacy"}, "archived")
            self.assertEqual(historical["status"], "reference_only")
            self.assertFalse(historical["execution_granted"])
            req = s.open_args("read", inputs=s.materials, caps=[], limits={"tokens":6000,"api_calls":2,"worker_tasks":2})
            req.update(module_id="ad_hoc", focus="Review the instrument summary definitions.",
                       expected_delivery="Report comparability and missing metadata.")
            worker = s.bind(s.call(lead, "gx_open_module", req, "delegate")["task_id"])
            worker_row = s.conn.execute("SELECT * FROM p0_roots WHERE task_id=?", (worker.task_id,)).fetchone()
            self.assertIn("first search your scoped catalog", s.roots._settings(dict(worker_row), new=True)["developerInstructions"])
            found = s.call(worker, "gx_query_catalog", {"kind":"skill","reference":SKILL}, "worker")
            self.assertEqual(found["spec"], detail["spec"])
            s.call(worker, "gx_read_artifact", {"ref":s.materials[0]}, "read-original")
            finding = ("The documented default pools observations across channels. A pooled percentile and each "
                       "channel's percentile describe different groups. These definitions alone cannot establish "
                       f"a change in an individual sensor's {quantity}.")
            report = s.report(worker, s.materials[0], text=finding)
            self.assertGreater(report["wake_event_id"], 0)
            self.assertIn(s.materials[0], report["source_refs"])
            count, = s.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()
            self.assertEqual(count, 0)
            receipts.append({"question":question, "run":s.run_id, "lead_task":lead.task_id,
                             "module_task":worker.task_id, "matched_by_kind":overview["matched_by_kind"],
                             "package_sha256":row["digest"], "source_sha256":detail["spec"]["source"]["sha256"],
                             "skill":detail["reference"], "use":row["use"], "execution_granted":row["execution_granted"],
                             "required_outputs_missing":row["required_outputs_missing"], "historical_status":historical["status"],
                             "report_ref":report["report_ref"], "lead_wake_event":report["wake_event_id"],
                             "finding":finding, "jobs":count})
        self.assertNotEqual(receipts[0]["run"], receipts[1]["run"])
        for key in ("package_sha256", "source_sha256", "skill"):
            self.assertEqual(receipts[0][key], receipts[1][key])
        if path := os.getenv("GX_SKILL_DISCOVERY_RECEIPT"):
            Path(path).write_text(json.dumps({"transport":"controlled native callbacks", "runs":receipts},
                                             indent=2, ensure_ascii=False) + "\n")

    def test_all_installed_native_projections(self):
        for model in host_policy.PROJECT_MODELS:
            for floor in (None, *host_policy.PROJECT_WORKER_EFFORT_FLOORS):
                doc, _ = host_policy._native_policy_for_model(model, floor)
                self.assertEqual(host_policy.native_role_pins(doc),
                                 {k:v["sha256"] for k,v in codex_roles.shipped(doc).items()})
        if (ROOT / "gx-h/.codex/agents").is_dir():
            for role in codex_roles.shipped_files():
                self.assertEqual((ROOT / "gx-h" / role["path"]).read_bytes(), role["content"])
