"""CPU controls for signed package intake and purpose-specific historical projections."""
from contextlib import closing
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

from gx_core import config
from gx_core.artifacts import ArtifactService
from gx_core.capabilities import environments, manifest, shipped
from gx_core.context import Ctx, Principal
from gx_core.p0 import consumption_gate as gate
from gx_core.persistence import store
from gx_core.plugins import cli, loader
from gx_core.plugins.catalog import package_digest
from tests.test_declared_consumer_preflight import TWO_CHAINS
from tests.test_scoped_structure_handoff import FIXTURES
from tests.test_phase1_commit1c import _seed_run


class RegisteredHandoffPurposes(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.conn = self.enterContext(closing(store.open_store(self.work / "gx.db")))
        self.run = "gxr_handoff"
        _seed_run(self.conn, self.run)
        self.assets = ArtifactService(self.conn)
        gate.ensure_tables(self.conn)

    def put(self, name, content, kind="mmcif_structure"):
        return self.assets.publish_bytes(namespace=self.run, run_id=self.run, rel_path=name, kind=kind,
                                        media_type="application/json" if kind == "receipt" else "chemical/x-mmcif",
                                        data=content)

    def legacy(self, artifact, *, receipt=None, purpose=gate.PURPOSE_GENERAL, status="ELIGIBLE"):
        self.conn.execute("""
            INSERT INTO p0_consumption_eligibility
            (run_id, member_id, structure_sha256, downstream_purpose, job_id, artifact_ref, output_name,
             eligibility_status, reason, receipt_artifact_ref, receipt_sha256, recorded_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""", (
            self.run, "member", artifact.sha256, purpose, "archived", artifact.artifact_ref, "structure.cif",
            status, "archived_verdict", receipt.artifact_ref if receipt else None,
            receipt.sha256 if receipt else None, "2026-01-01"))

    def test_original_covalent_use_rechecks_original_bytes_on_the_scoped_chain(self):
        cases = [
            ("linear", (FIXTURES / "1qys/1qys.cif").read_bytes(), None, False),
            ("deposited", (FIXTURES / "6ben/6BEN.cif").read_bytes(), None, True),
            ("native", TWO_CHAINS, "P", True),
            ("missing-on-A", TWO_CHAINS + "# A\n", "A", False),
            ("ambiguous", TWO_CHAINS + "# ambiguous\n", None, False),
            ("derived", TWO_CHAINS.replace("edge_p covale", "covale_gx1 covale"), "P", False),
            ("noncovalent", TWO_CHAINS.replace("edge_p covale", "edge_p hydrog"), "P", False),
        ]
        for label, content, chain, expected in cases:
            with self.subTest(label=label):
                artifact = self.put(label + ".cif", content)
                receipt = None
                if chain:
                    report = {"sha256": artifact.sha256, "ligand_chain": chain}
                    receipt = self.put(label + ".json", json.dumps({
                        "layer3_coordinate_recomputation": {"structures": [report]}}), "receipt")
                self.legacy(artifact, receipt=receipt)
                for purpose, status in [(gate.PURPOSE_RAW_COVALENT, "ELIGIBLE" if expected else "INELIGIBLE_UNASSESSED"),
                                        (gate.PURPOSE_GENERAL, "ELIGIBLE")]:
                    row, = gate._query_eligibility_rows(self.conn, self.run, artifact_ref=artifact.artifact_ref,
                                                        purpose=purpose)
                    self.assertEqual(row["eligibility_status"], status)
                    self.assertEqual(row["downstream_purpose"], purpose)
                    options = {"consumer_capability": "consumer@1", "explicit_purpose": purpose,
                               "consumption_path": "direct_artifact_ref"}
                    if status.endswith("UNASSESSED"):
                        self.assertEqual(row["reason"], "missing_original_covalent_connectivity")
                        with self.assertRaises(gate.ConsumptionEligibilityBlocked) as blocked:
                            gate.check_artifact_consumable(self.conn, self.run, artifact.artifact_ref, **options)
                        self.assertEqual(blocked.exception.details["eligibility_status"], status)
                    else:
                        used = gate.check_artifact_consumable(self.conn, self.run, artifact.artifact_ref, **options)
                        self.assertTrue(used["eligible"] and used["checked"])

    def test_simulated_mpnn_upgrade_registers_and_resolves_declared_backbone_use(self):
        name = "org.gx.seq-mpnn"
        version = "1.3.0"
        base = "mpnn-sequence-design"
        capability = base + "@4"
        self.assertNotIn(capability, gate.VERSIONED_PORT_METADATA)
        source = self.work / "source"
        shutil.copytree(config.HARNESS_ROOT / "plugins/installed" / name / "1.2.0", source)
        metadata = source / "gx_plugin.json"
        metadata.write_text(json.dumps({**json.loads(metadata.read_bytes()), "version": version}))
        provider = source / "plugin.py"
        provider.write_text(provider.read_text().replace(base + "@3", capability))
        method_ref = "methods/" + base + ".json"
        bundle = json.loads((source / method_ref).read_bytes())
        doc = bundle["manifest"]
        doc["version"] = "4"
        doc.setdefault("applicable_domain", {})["gx.science_handoff/1"] = {
            "port_purposes": {"structure": gate.PURPOSE_BACKBONE}}
        (source / method_ref).write_text(json.dumps(bundle))
        root = self.work / "plugins/installed"
        catalog = self.work / "catalog.json"
        catalog.write_text('{"plugins":[]}')
        cli._install(source, package_digest(source), root, catalog)
        registered = loader.bootstrap(root, catalog, [(name, version)])
        self.assertFalse(registered.failures)
        environments.register(self.conn, {"env_id": doc["env_id"], "kind": "SYSTEM_BINARY",
                                          "python_executable": sys.executable}, actor="cpu-release")
        with patch.object(manifest, "HARNESS_ROOT", self.work):
            result = shipped.attach(Ctx(self.conn, Principal("cpu-release", "operator")), method_ref,
                                    package=registered.get(name, version))
        self.assertEqual(result["capability_version"], capability)
        document = gate.registered_manifest(self.conn, capability)
        self.assertEqual(gate.resolve_port_purpose(capability, port_role="structure", manifest_doc=document),
                         (gate.PURPOSE_BACKBONE, True))
        self.assertEqual(gate.resolve_port_purpose(capability, port_role="target_spec", manifest_doc=document),
                         (gate.PURPOSE_AUDIT_READONLY, False))
        # A declared role does not implicitly set the purpose of an unnamed port.
        self.assertEqual(gate.downstream_purpose_for_capability(capability, manifest_doc=document), gate.PURPOSE_GENERAL)
        self.assertEqual(gate.downstream_purpose_for_capability(
            capability, port_role="structure", manifest_doc=document), gate.PURPOSE_BACKBONE)
        explicit = json.loads(json.dumps(document))
        explicit["applicable_domain"]["gx.science_handoff/1"]["port_purposes"]["default"] = gate.PURPOSE_BACKBONE
        self.assertEqual(gate.downstream_purpose_for_capability(capability, manifest_doc=explicit), gate.PURPOSE_BACKBONE)
        artifact = self.put("backbone.cif", (FIXTURES / "1qys/1qys.cif").read_bytes())
        self.legacy(artifact, purpose=gate.PURPOSE_BACKBONE, status="BACKBONE_ONLY_ELIGIBLE")
        used = gate.check_artifact_consumable(self.conn, self.run, artifact.artifact_ref,
                                              consumer_capability=capability, consumption_path="direct_artifact_ref",
                                              output_name="structure")
        self.assertTrue(used["eligible"])
        self.assertTrue(used["checked"])
        self.assertEqual(used["purpose"], gate.PURPOSE_BACKBONE)
        target = self.put("target.json", "{}", kind="attachment")
        entries = [{"role": "target_spec", "artifact_ref": target.artifact_ref},
                   {"role": "structure", "artifact_ref": artifact.artifact_ref}]
        cached = gate.check_cache_reuse_consumable(self.conn, self.run, consumer_capability=capability,
                                                   source_node={}, input_refs=[], bound_entries=entries)
        self.assertTrue(cached["eligible"] and cached["checked"])
