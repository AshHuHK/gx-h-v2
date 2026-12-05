"""Apply the handoff declaration contract at the public CLI and the workspace mount."""
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from gx_core import config
from gx_core.capabilities import environments, manifest, shipped
from gx_core.context import Ctx, Principal
from gx_core.errors import SchemaInvalid
from gx_core.persistence import store
from gx_core.plugins import cli, loader
from gx_core.plugins.author_api import RegistrationContext
from gx_core.plugins.catalog import Catalog, package_digest


class HandoffDeclarationAdmission(unittest.TestCase):
    def test_partial_method_document_during_bootstrap(self):
        for entry in ({}, {"entry": {}}, {"entry": {"argv_template": [None]}}):
            with self.subTest(entry=entry):
                self.assertEqual(manifest.handoff_problems(entry), [])
                name = "gx.science_handoff/1"
                method = {**entry, "applicable_domain": {name: {"port_purposes": {"structure": "audit_readonly"}}}}
                self.assertEqual(manifest.handoff_problems(method), [
                    f"applicable_domain.{name}: resolving input ports requires manifest.entry.argv_template (array of strings)"
                ])

    def test_identical_package_at_verify_and_mount(self):
        name = "org.gx.seq-mpnn"
        method = "mpnn-sequence-design"
        ref = f"methods/{method}.json"
        extension = "gx.science_handoff/1"
        port_path = f"applicable_domain.{extension}.port_purposes"
        fixtures = [
            ("valid fixed and default", False, {"port_purposes": {
                "structure": "backbone_downstream", "default": "general_downstream"}}, False, None),
            ("valid grouped", True, {"port_purposes": {"input_A": "audit_readonly"}}, True, None),
            ("historical opt-out", False, None, False, None),
            ("misspelled port", False, {"port_purposes": {"struture": "general_downstream"}},
             False, f"{port_path}.struture: unknown input port"),
            ("wrong extension key", True, {"port_purpos": {}}, False,
             f"method_card.applicable_domain.{extension}.port_purpos: unknown field"),
            ("invalid purpose", True, {"port_purposes": {"structure": "unrecognized"}}, False,
             f"method_card.{port_path}.structure: unknown purpose 'unrecognized'"),
            ("grouped port without grouped input", False, {"port_purposes": {"input_A": "audit_readonly"}},
             False, f"{port_path}.input_A: unknown input port"),
        ]
        stage = Path(self.enterContext(tempfile.TemporaryDirectory()))
        harness = stage / "gx-h"
        (stage / "bin").mkdir()
        executable = stage / "bin/gx-p0"
        shutil.copy2(config.HARNESS_ROOT.parent / "bin/gx-p0", executable)
        for directory in ("gx_core", "config", "contracts"):
            shutil.copytree(config.HARNESS_ROOT / directory, harness / directory,
                            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        catalog = harness / "config/workflow_packages.json"
        catalog.write_text(json.dumps({**json.loads(catalog.read_bytes()), "plugins": []}))
        root = harness / "plugins/installed"

        for i, (label, method_scope, declaration, grouped, error) in enumerate(fixtures):
            with self.subTest(label=label):
                source = stage / f"source-{i}"
                version = f"1.31.{i}"
                shutil.copytree(config.HARNESS_ROOT / "plugins/installed" / name / "1.2.0", source)
                metadata = source / "gx_plugin.json"
                metadata.write_text(json.dumps({**json.loads(metadata.read_bytes()), "version": version}))
                provider = source / "plugin.py"
                provider.write_text(provider.read_text().replace(method + "@3", method + "@42"))
                bundle = json.loads((source / ref).read_bytes())
                document = bundle["manifest"]
                document["version"] = "42"
                owner = document["method_card"] if method_scope else document
                domain = owner.setdefault("applicable_domain", {})
                if declaration is not None:
                    domain[extension] = declaration
                if grouped:
                    document["entry"]["argv_template"].append("{inputs.json}")
                (source / ref).write_text(json.dumps(bundle))

                digest = package_digest(source)
                cli._install(source, digest, root, catalog)
                package_ref = f"{name}@{version}"
                proc = subprocess.run([sys.executable, "-B", executable, "plugin", "verify", package_ref],
                                      cwd=stage, text=True, capture_output=True,
                                      env={**os.environ, "GX_SCOPE": "operator", "GX_PROJECTS": "*",
                                           "GX_SUBJECT": "fixture-operator", "PYTHONPATH": str(config.HARNESS_ROOT),
                                           "PYTHONDONTWRITEBYTECODE": "1"})
                self.assertIn(proc.returncode, (0, 1), proc.stderr)
                self.assertTrue(proc.stdout, proc.stderr)
                verify = json.loads(proc.stdout)
                # The mount must receive exactly the same reviewed bytes even when bootstrap refuses them.
                sealed = Catalog(root, catalog).verified((name, version))
                self.assertEqual(sealed.pin.digest, digest)
                with closing(store.open_store(stage / f"{i}.db")) as conn, patch.object(manifest, "HARNESS_ROOT", harness):
                    environments.register(conn, {"env_id": document["env_id"], "kind": "SYSTEM_BINARY",
                                                 "python_executable": sys.executable}, actor="cpu-release")
                    ctx = Ctx(conn, Principal("cpu-release", "operator"))
                    if error:
                        package = loader.LoadedPlugin(sealed.pin, sealed.manifest, None,
                                                      RegistrationContext().freeze(), sealed.files)
                        with self.subTest(entry="mount"):
                            with self.assertRaises(SchemaInvalid) as caught:
                                shipped.attach(ctx, ref, package=package)
                            self.assertIn(error, caught.exception.details["problems"])
                        self.assertEqual(proc.returncode, 1)
                        self.assertIn(error, verify["failures"][package_ref])
                        self.assertEqual(verify["plugins"], [])
                    else:
                        self.assertEqual((proc.returncode, verify["failures"]), (0, {}), verify)
                        self.assertEqual(verify["plugins"][0]["sha256"], digest)
                        registered = loader.bootstrap(root, catalog, [(name, version)]).get(name, version)
                        receipt = shipped.attach(ctx, ref, package=registered)
                        self.assertEqual(receipt["capability_version"], method + "@42")
