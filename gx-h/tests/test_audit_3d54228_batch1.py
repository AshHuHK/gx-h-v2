"""Batch 1 regression & property tests for GX-H 3d54228 audit fixes (#5, #4, #8, #1, #2, #9)."""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from gx_core.artifacts import ArtifactService
from gx_core.domain import ids
from gx_core.jobs.service import JobService
from gx_core.p0 import (
    consumption_gate,
    evidence_audit_closeout,
    manifest,
    research_routes,
    scientific_units,
    upgrade_flags,
    v62_outputs,
)
from gx_core.p0.scientific_readings import frozen_criteria
import gx_struct_math as sm
from gx_struct_math.parser import CANONICAL_SIDECHAIN_HEAVY
from tests import test_track25_consensus_families as consensus_fixture
from tests.test_phase1_commit1c import _publish_file, _run_real_job_settle
from tests.test_recorded_conformer_digests import MODEL, STRUCTURE, Settled


class TemperatureQuantityKindTests(unittest.TestCase):
    """#5: Observation and threshold parse their own unit and quantity_kind independently."""

    def test_delta_temperature_cannot_satisfy_absolute_temperature_threshold(self):
        self.assertEqual(
            scientific_units.assess_reading(20, {"operator": ">=", "threshold": 10, "unit": "degC"}, unit="delta_degC"),
            "UNASSESSED",
        )
        self.assertEqual(
            scientific_units.assess_reading(20, {"operator": ">=", "threshold": 10, "unit": "delta_degC"}, unit="degC"),
            "UNASSESSED",
        )
        self.assertEqual(
            scientific_units.assess_reading(
                20, {"operator": ">=", "threshold": 10, "unit": "degC"}, unit="degC", quantity_kind="temperature_difference"
            ),
            "UNASSESSED",
        )
        self.assertEqual(
            scientific_units.assess_reading(
                20,
                {"operator": ">=", "threshold": 10, "unit": "degC", "quantity_kind": "absolute_temperature"},
                unit="delta_degC",
            ),
            "UNASSESSED",
        )

    def test_same_temperature_kind_comparisons_remain_valid(self):
        self.assertEqual(
            scientific_units.assess_reading(20, {"operator": ">=", "threshold": 10, "unit": "delta_degC"}, unit="delta_degC"),
            "MET",
        )
        self.assertEqual(
            scientific_units.assess_reading(20, {"operator": ">=", "threshold": 10, "unit": "ΔK"}, unit="delta_degC"),
            "MET",
        )
        self.assertEqual(
            scientific_units.assess_reading(20, {"operator": ">=", "threshold": 10, "unit": "degC"}, unit="degC"),
            "MET",
        )
        self.assertEqual(
            scientific_units.assess_reading(20, {"operator": ">=", "threshold": 283.15, "unit": "K"}, unit="degC"),
            "MET",
        )
        self.assertEqual(
            scientific_units.assess_reading(
                20,
                {"operator": ">=", "threshold": 10, "unit": "degC", "quantity_kind": "temperature_difference"},
                unit="degC",
                quantity_kind="temperature_difference",
            ),
            "MET",
        )

    def test_contradictory_delta_unit_and_absolute_kind_is_rejected(self):
        self.assertIsNone(scientific_units.unit_spec("delta_degC", "absolute_temperature"))
        self.assertEqual(
            scientific_units.assess_reading(
                20, {"operator": ">=", "threshold": 10, "unit": "degC"}, unit="delta_degC", quantity_kind="absolute_temperature"
            ),
            "UNASSESSED",
        )


class ConsensusRmsdUnificationTests(unittest.TestCase):
    """#4: Settlement, required reader, and optional reader enforce identical RMSD domain and frozen threshold."""

    def test_required_and_optional_paths_agree_on_invalid_and_threshold_cases(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        note = tmp / "inventory.txt"
        note.write_text("Synthetic consensus measurements.")
        study, _ = consensus_fixture._open_fresh_study(
            self, run_key="audit-rmsd", goal="Audit consensus RMSD readings.",
            input_files=[{"role": "inventory", "path": str(note)}],
        )
        conn, run = study.conn, study.run_id
        consensus_fixture._attach_run_flags(conn, run, {upgrade_flags.FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT: True})
        assets = ArtifactService(conn)

        by_mode = {}
        for label, required in (("required", True), ("optional", False)):
            rule = consensus_fixture.criteria(2, required)
            ref = consensus_fixture._insert_published_json_artifact(
                conn, run, filename=f"{label}-criteria.json", kind="gx_evaluation_criteria", payload=rule,
            )
            pin = assets.describe(ref)["sha256"]
            document = consensus_fixture.ec3_report("base", pin, "MET")
            template = document["molecules"].pop()
            for sample, value in (("negative", -1.0), ("boolean", True), ("zero", 0.0), ("positive", 1.0), ("above", 3.0)):
                name = f"{label}-{sample}"
                item = dict(template, canonical_entity_key=name, candidate=name, target_spec_sha256="1" * 64)
                item[v62_outputs.CONSENSUS_METRIC] = value
                if sample == "above":
                    item["inter_model_rmsd_threshold_angstrom"] = 5.0
                if sample == "negative":
                    # Even if report claims UNMET on a bogus negative value, invalid RMSD stays UNASSESSED.
                    item["inter_model_rmsd_status"] = "UNMET"
                    item["consensus_disposition"] = "CONSENSUS_REJECTED"
                document["molecules"].append(item)
            data = json.dumps(document).encode()
            contract = {"criteria_sha256": pin, "criteria_rules": v62_outputs.criteria_rules(frozen_criteria(rule), ())}
            original_settle = JobService._settle

            def with_contract(service, row, outcome):
                adm = json.loads(
                    conn.execute("SELECT admission_json FROM p0_execution_manifests WHERE job_id=?", (row["job_id"],)).fetchone()[0]
                )
                adm["science_contract"] = contract
                conn.execute(
                    "UPDATE p0_execution_manifests SET admission_json=?, admission_sha256=? WHERE job_id=?",
                    (json.dumps(adm), ids.sha256_of_obj(adm), row["job_id"]),
                )
                return original_settle(service, row, outcome)

            job_id = f"job-{label}"
            with patch.object(JobService, "_settle", with_contract):
                job = _run_real_job_settle(
                    conn, assets, run_id=run, job_id=job_id, capability_id="fixture-consensus-reader",
                    capability_version="1",
                    admission_inputs=[{"role": "evaluation_criteria", "artifact_ref": ref, "sha256": pin}],
                    outputs_contract=[{"name": "report.json", "kind": "json_report", "required": True}],
                    staged_files={"report.json": data},
                )
            self.assertEqual(job["status"], "SUCCEEDED")
            sealed = manifest.read_manifest(conn, job_id)["completion"]["reading_assessments"]["outputs"]["report.json"]
            by_mode[label] = {
                document["molecules"][int(ptr.split("/")[2])]["candidate"]: rows[0]["status"]
                for ptr, rows in sealed.items()
            }

        for label in ("required", "optional"):
            self.assertEqual(
                by_mode[label],
                {f"{label}-zero": "MET", f"{label}-positive": "MET", f"{label}-above": "UNMET"},
            )

        table = evidence_audit_closeout.build_evidence_table(conn, run)
        rows = {
            rec["candidate"]: rec["metrics"][0]
            for rec in table["evaluation_records"]
            if rec.get("architecture_family") == "gx_consensus"
        }
        for label in ("required", "optional"):
            self.assertEqual(rows[f"{label}-negative"]["status"], "UNASSESSED")
            self.assertIsNone(rows[f"{label}-negative"]["value"])
            self.assertEqual(rows[f"{label}-boolean"]["status"], "UNASSESSED")
            self.assertIsNone(rows[f"{label}-boolean"]["value"])
            self.assertEqual(rows[f"{label}-zero"]["status"], "MET")
            self.assertEqual(rows[f"{label}-zero"]["value"], 0.0)
            self.assertEqual(rows[f"{label}-positive"]["status"], "MET")
            self.assertEqual(rows[f"{label}-positive"]["value"], 1.0)
            self.assertEqual(rows[f"{label}-above"]["status"], "UNMET")
            self.assertEqual(rows[f"{label}-above"]["threshold"], 2.0)
            self.assertEqual(rows[f"{label}-above"]["reported_threshold_angstrom"], 5.0)

    def test_consensus_assessment_rejects_negative_and_boolean(self):
        self.assertEqual(v62_outputs.consensus_assessment({}, 0, -1.0, 2.0)["status"], "UNASSESSED")
        self.assertEqual(v62_outputs.consensus_assessment({}, 0, True, 2.0)["status"], "UNASSESSED")
        self.assertEqual(v62_outputs.consensus_assessment({}, 0, 0.0, 2.0)["status"], "MET")


class ChemicalComponentIdentityTests(unittest.TestCase):
    """#8: Non-polymer entities (DME/DPH) stay out of peptide identity; DSE/PYL counts match CCD."""

    def test_table_counts_and_non_polymer_exclusion(self):
        self.assertNotIn("DME", CANONICAL_SIDECHAIN_HEAVY)
        self.assertNotIn("DPH", CANONICAL_SIDECHAIN_HEAVY)
        self.assertEqual(CANONICAL_SIDECHAIN_HEAVY["DSE"], 3)
        self.assertEqual(CANONICAL_SIDECHAIN_HEAVY["PYL"], 13)

        nonpoly_cif = "\n".join([
            "data_np",
            "loop_", "_entity.id", "_entity.type", "1 non-polymer", "#",
            "loop_", "_struct_asym.id", "_struct_asym.entity_id", "P 1", "#",
            "loop_",
            "_atom_site.group_PDB", "_atom_site.id", "_atom_site.type_symbol", "_atom_site.label_atom_id",
            "_atom_site.label_comp_id", "_atom_site.label_asym_id", "_atom_site.label_entity_id",
            "_atom_site.label_seq_id", "_atom_site.auth_asym_id", "_atom_site.auth_seq_id",
            "_atom_site.Cartn_x", "_atom_site.Cartn_y", "_atom_site.Cartn_z",
            "HETATM 1 C CA DPH P 1 . P 1 1.0 1.0 1.0",
            "HETATM 2 C C DPH P 1 . P 1 2.0 1.0 1.0",
            "HETATM 3 O O DPH P 1 . P 1 3.0 1.0 1.0",
            "HETATM 4 C CB DPH P 1 . P 1 1.0 2.0 1.0",
            "#",
        ])
        parsed = sm.parse_mmcif_text(nonpoly_cif)
        self.assertIsNone(parsed.chain("P"))
        self.assertEqual(len(parsed.raw_atoms), 4)

        # Even without _entity declaration, DPH/DME are never labeled as D-Phe / D-Met.
        no_entity_cif = "\n".join([
            "data_dph",
            "loop_",
            "_atom_site.group_PDB", "_atom_site.id", "_atom_site.type_symbol", "_atom_site.label_atom_id",
            "_atom_site.label_comp_id", "_atom_site.label_asym_id", "_atom_site.label_seq_id",
            "_atom_site.auth_asym_id", "_atom_site.auth_seq_id",
            "_atom_site.Cartn_x", "_atom_site.Cartn_y", "_atom_site.Cartn_z",
            "HETATM 1 C CA DPH P 1 P 1 1.0 1.0 1.0",
            "HETATM 2 C C DPH P 1 P 1 2.0 1.0 1.0",
            "HETATM 3 O O DPH P 1 P 1 3.0 1.0 1.0",
            "#",
        ])
        ch = sm.parse_mmcif_text(no_entity_cif).chain("P")
        self.assertIsNotNone(ch)
        self.assertEqual(ch.sequence, "X")
        self.assertIsNone(ch.residues[0].declared_chirality)


class ChiralityAndSidechainDecouplingTests(unittest.TestCase):
    """#1 and #2: Chirality verdicts, partial-missing centers, near-planar distortion, sidechain/clash decoupling."""

    @staticmethod
    def _ala_cif(cb_z: float) -> str:
        return "\n".join([
            "data_ala",
            "loop_",
            "_atom_site.group_PDB", "_atom_site.id", "_atom_site.type_symbol", "_atom_site.label_atom_id",
            "_atom_site.label_comp_id", "_atom_site.label_asym_id", "_atom_site.label_seq_id",
            "_atom_site.auth_asym_id", "_atom_site.auth_seq_id",
            "_atom_site.Cartn_x", "_atom_site.Cartn_y", "_atom_site.Cartn_z",
            "ATOM 1 N N ALA P 1 P 1 2.0 1.0 1.0",
            "ATOM 2 C CA ALA P 1 P 1 1.0 1.0 1.0",
            "ATOM 3 C C ALA P 1 P 1 1.0 2.0 1.0",
            "ATOM 4 O O ALA P 1 P 1 0.0 2.0 1.0",
            f"ATOM 5 C CB ALA P 1 P 1 2.0 2.0 {cb_z}",
            "#",
        ])

    def test_near_planar_same_sign_is_not_counted_as_inversion(self):
        # h = +1 -> PASS; h = -1 -> CONTRADICTED (1 inversion); h = +0.01 -> NEAR_PLANAR, 0 inversions, UNASSESSED.
        pos = sm.check_chirality(sm.parse_mmcif_text(self._ala_cif(2.0)).chain("P"), declared_chiralities=["L"])
        self.assertEqual((pos["verdict"], pos["inverted_centers"], pos["near_planar_centers"]), ("PASS", 0, 0))

        inv = sm.check_chirality(sm.parse_mmcif_text(self._ala_cif(0.0)).chain("P"), declared_chiralities=["L"])
        self.assertEqual((inv["verdict"], inv["inverted_centers"], inv["near_planar_centers"]), ("CONTRADICTED", 1, 0))

        flat = sm.check_chirality(sm.parse_mmcif_text(self._ala_cif(1.01)).chain("P"), declared_chiralities=["L"])
        self.assertEqual((flat["verdict"], flat["inverted_centers"], flat["near_planar_centers"]), ("UNASSESSED", 0, 1))
        self.assertEqual(flat["per_residue"][0]["status"], "NEAR_PLANAR_DISTORTED")

    def test_poly_gly_and_unmodeled_construct_and_partial_missing_ca(self):
        # 1. Pure poly-Gly -> NOT_APPLICABLE
        poly_gly = "\n".join([
            "data_gly",
            "loop_", "_entity_poly_seq.entity_id", "_entity_poly_seq.num", "_entity_poly_seq.mon_id",
            "1 1 GLY", "1 2 GLY", "#",
            "loop_", "_struct_asym.id", "_struct_asym.entity_id", "P 1", "#",
            "loop_",
            "_atom_site.group_PDB", "_atom_site.id", "_atom_site.type_symbol", "_atom_site.label_atom_id",
            "_atom_site.label_comp_id", "_atom_site.label_asym_id", "_atom_site.label_entity_id",
            "_atom_site.label_seq_id", "_atom_site.auth_asym_id", "_atom_site.auth_seq_id",
            "_atom_site.Cartn_x", "_atom_site.Cartn_y", "_atom_site.Cartn_z",
            "ATOM 1 N N GLY P 1 1 P 1 0.0 0.0 0.0",
            "ATOM 2 C CA GLY P 1 1 P 1 1.4 0.0 0.0",
            "ATOM 3 C C GLY P 1 1 P 1 2.0 1.3 0.0",
            "ATOM 4 O O GLY P 1 1 P 1 2.0 2.5 0.0",
            "ATOM 5 N N GLY P 1 2 P 2 3.3 1.3 0.0",
            "ATOM 6 C CA GLY P 1 2 P 2 4.5 2.0 0.0",
            "ATOM 7 C C GLY P 1 2 P 2 5.8 1.2 0.0",
            "ATOM 8 O O GLY P 1 2 P 2 6.8 1.8 0.0",
            "#",
        ])
        ch_gly = sm.check_chirality(sm.parse_mmcif_text(poly_gly).chain("P"))
        self.assertEqual(ch_gly["verdict"], "NOT_APPLICABLE")
        self.assertEqual(ch_gly["expected_centers"], 0)

        # 2. Modeled residues are all Gly, but construct declares unmodeled chiral ALA at pos 3 -> UNASSESSED!
        gly_with_unmodeled_ala = poly_gly.replace("1 2 GLY", "1 2 GLY\n1 3 ALA")
        ch_unmod = sm.check_chirality(sm.parse_mmcif_text(gly_with_unmodeled_ala).chain("P"))
        self.assertEqual(ch_unmod["verdict"], "UNASSESSED")
        self.assertEqual(ch_unmod["unmodeled_chiral_centers"], 1)

        # 3. Two Alanines: residue 1 measurable, residue 2 missing CA -> partial center cannot pass whole chain!
        two_ala = "\n".join([
            "data_twoala",
            "loop_",
            "_atom_site.group_PDB", "_atom_site.id", "_atom_site.type_symbol", "_atom_site.label_atom_id",
            "_atom_site.label_comp_id", "_atom_site.label_asym_id", "_atom_site.label_seq_id",
            "_atom_site.auth_asym_id", "_atom_site.auth_seq_id",
            "_atom_site.Cartn_x", "_atom_site.Cartn_y", "_atom_site.Cartn_z",
            "ATOM 1 N N ALA P 1 P 1 2.0 1.0 1.0",
            "ATOM 2 C CA ALA P 1 P 1 1.0 1.0 1.0",
            "ATOM 3 C C ALA P 1 P 1 1.0 2.0 1.0",
            "ATOM 4 O O ALA P 1 P 1 0.0 2.0 1.0",
            "ATOM 5 C CB ALA P 1 P 1 2.0 2.0 2.0",
            "ATOM 6 N N ALA P 2 P 2 5.0 1.0 1.0",
            "ATOM 7 C C ALA P 2 P 2 6.0 2.0 1.0",
            "ATOM 8 O O ALA P 2 P 2 7.0 2.0 1.0",
            "ATOM 9 C CB ALA P 2 P 2 6.0 3.0 2.0",
            "#",
        ])
        ch_partial = sm.check_chirality(sm.parse_mmcif_text(two_ala).chain("P"))
        self.assertEqual(ch_partial["verdict"], "UNASSESSED")
        self.assertEqual((ch_partial["expected_centers"], ch_partial["evaluated_centers"], ch_partial["missing_cb_centers"]), (2, 1, 1))

    def test_partial_sidechain_and_definite_clash_and_receipt_projection(self):
        # Partial Lys with only CB (1/5 = 0.20) -> all_atom_assessable=False, clash UNASSESSED,
        # verified_dimensions excludes all_atom_sidechains, general_downstream stays ELIGIBLE (Red Line 2).
        partial_lys = MODEL.decode().replace("ALA P", "LYS P").replace("P 1 ALA", "P 1 LYS")
        parsed = sm.parse_mmcif_text(partial_lys)
        lig = parsed.chain("P")
        self.assertEqual(lig.sidechain_completeness, "PARTIAL")
        self.assertFalse(lig.all_atom_assessable)
        self.assertTrue(lig.has_non_backbone_sidechains)
        clash = sm.check_clashes_and_hotspots(parsed, ligand_chain_id="P", receptor_chain_id="A")
        self.assertEqual(clash["all_atom_clash_status"], "UNASSESSED")
        self.assertEqual(clash["observed_all_atom_clash_status"], "PASS")

        # Partial Lys WITH definite observed clash (CB of res 1 collides with CB of res 3 at < 2.0 A) -> FAIL!
        clashing_partial = "\n".join([
            "data_clash_partial",
            "loop_",
            "_atom_site.group_PDB", "_atom_site.id", "_atom_site.type_symbol", "_atom_site.label_atom_id",
            "_atom_site.label_comp_id", "_atom_site.label_asym_id", "_atom_site.label_seq_id",
            "_atom_site.auth_asym_id", "_atom_site.auth_seq_id",
            "_atom_site.Cartn_x", "_atom_site.Cartn_y", "_atom_site.Cartn_z",
            "ATOM 1 N N LYS P 1 P 1 0.0 0.0 0.0",
            "ATOM 2 C CA LYS P 1 P 1 1.4 0.0 0.0",
            "ATOM 3 C C LYS P 1 P 1 2.0 1.3 0.0",
            "ATOM 4 O O LYS P 1 P 1 2.0 2.5 0.0",
            "ATOM 5 C CB LYS P 1 P 1 5.0 5.0 5.0",
            "ATOM 6 N N GLY P 2 P 2 3.3 1.3 0.0",
            "ATOM 7 C CA GLY P 2 P 2 4.5 2.0 0.0",
            "ATOM 8 C C GLY P 2 P 2 5.8 1.2 0.0",
            "ATOM 9 O O GLY P 2 P 2 6.8 1.8 0.0",
            "ATOM 10 N N LYS P 3 P 3 8.0 1.2 0.0",
            "ATOM 11 C CA LYS P 3 P 3 9.4 1.2 0.0",
            "ATOM 12 C C LYS P 3 P 3 10.0 2.5 0.0",
            "ATOM 13 O O LYS P 3 P 3 10.0 3.7 0.0",
            "ATOM 14 C CB LYS P 3 P 3 5.5 5.0 5.0",
            "#",
        ])
        cp = sm.parse_mmcif_text(clashing_partial)
        self.assertFalse(cp.chain("P").all_atom_assessable)
        c_rep = sm.check_clashes_and_hotspots(cp, ligand_chain_id="P")
        self.assertEqual(c_rep["all_atom_clash_status"], "FAIL")
        self.assertEqual(c_rep["observed_all_atom_clash_status"], "FAIL")

        # Settlement projection check: partial Lys stays ELIGIBLE in consumption_gate (no dispatch regression),
        # while verified_dimensions omits all_atom_sidechains; missing CA omits chirality.
        case = Settled()
        case.setUp()
        self.addCleanup(case.doCleanups)
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        target_path = work / "target.json"
        target_path.write_text(json.dumps({
            "schema": "gx.target_spec/1", "target_id": "audit",
            "entities": [{"role": "target", "chain": "A"}, {"role": "binder", "chain": "P"}],
        }))
        target = _publish_file(
            case.conn, case.assets, run_id=case.run_id, namespace=case.run_id + "/in",
            rel_path="target.json", src=target_path, kind="gx_target_spec", origin="INGEST",
        )
        binding = [{"role": "target_spec", "artifact_ref": target["artifact_ref"], "sha256": target["sha256"]}]

        case.settle("gxj_partial_lys", files={"model.cif": partial_lys.encode()}, outputs=[STRUCTURE], inputs=binding)
        pin = manifest.read_manifest(case.conn, "gxj_partial_lys")["completion"]["sci_verification_receipt"]
        receipt = json.loads(case.assets.read_bytes(pin["artifact_ref"], expected_sha256=pin["sha256"]))
        gen = next(e for e in receipt["consumption_eligibility"] if e["downstream_purpose"] == consumption_gate.PURPOSE_GENERAL)
        self.assertEqual(gen["eligibility_status"], "ELIGIBLE")
        self.assertNotIn("all_atom_sidechains", gen["verified_dimensions"])
        self.assertEqual(gen["missing_dimensions"], [])

        no_ca = "\n".join(
            line for line in MODEL.decode().splitlines()
            if not (len(line.split()) > 6 and line.split()[0] == "ATOM" and line.split()[3] == "CA" and line.split()[5] == "P")
        ) + "\n"
        case.settle("gxj_no_ca", files={"model.cif": no_ca.encode()}, outputs=[STRUCTURE], inputs=binding)
        pin2 = manifest.read_manifest(case.conn, "gxj_no_ca")["completion"]["sci_verification_receipt"]
        receipt2 = json.loads(case.assets.read_bytes(pin2["artifact_ref"], expected_sha256=pin2["sha256"]))
        gen2 = next(e for e in receipt2["consumption_eligibility"] if e["downstream_purpose"] == consumption_gate.PURPOSE_GENERAL)
        self.assertEqual(receipt2["layer3_coordinate_recomputation"]["structures"][0]["chirality"]["verdict"], "UNASSESSED")
        self.assertNotIn("chirality", gen2["verified_dimensions"])


class CrossAccountArchiveExportTests(unittest.TestCase):
    """#9: PermissionError on historical host paths falls back cleanly to local rollout copy."""

    def _seed_conn(self, host_path: str) -> sqlite3.Connection:
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript("""
            CREATE TABLE p0_usage_host_histories (run_id TEXT, root_id TEXT, thread_id TEXT, path TEXT);
            CREATE TABLE p0_root_turn_usage (thread_id TEXT, turn_id TEXT, terminal_status TEXT);
            CREATE TABLE p0_root_deliveries (thread_id TEXT, turn_id TEXT, state TEXT);
            CREATE TABLE p0_root_calls (thread_id TEXT, turn_id TEXT, call_id TEXT, result_json TEXT);
            CREATE TABLE p0_v6_native_calls (thread_id TEXT, turn_id TEXT, call_id TEXT, request_json TEXT);
        """)
        conn.execute("INSERT INTO p0_usage_host_histories VALUES ('r1', 't1', 't1', ?)", (host_path,))
        conn.execute("INSERT INTO p0_root_turn_usage VALUES ('t1', 'turn1', 'completed')")
        return conn

    def _write_rollout(self, path: Path, thread: str = "t1") -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = [
            json.dumps({"type": "session_meta", "payload": {"id": thread, "session_id": thread, "model_provider": "kimi"}}),
            json.dumps({"type": "event_msg", "timestamp": "2026-12-09T00:00:01Z", "payload": {"type": "turn_started", "turn_id": "turn1"}}),
            json.dumps({"type": "turn_context", "timestamp": "2026-12-09T00:00:02Z", "payload": {"turn_id": "turn1", "model": "k3.1-pro"}}),
            json.dumps({"type": "response_item", "timestamp": "2026-12-09T00:00:03Z", "payload": {"type": "message", "role": "assistant", "turn_id": "turn1"}}),
            json.dumps({"type": "event_msg", "timestamp": "2026-12-09T00:00:04Z", "payload": {"type": "turn_complete", "turn_id": "turn1"}}),
        ]
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def test_untraversable_and_unreadable_host_paths_fall_back_to_local_copy(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        state_dir = tmp / "state"
        state_dir.mkdir()
        local_rollout = tmp / "codex_home_kimi" / "sessions" / "2026" / "rollout-2026-t1.jsonl"
        self._write_rollout(local_rollout)

        root = {"thread_id": "t1", "provider": "kimi", "model": "k3.1-pro", "pool_id": "kimi"}
        conn = self._seed_conn("/restricted/host/rollout-2026-t1.jsonl")
        self.addCleanup(conn.close)

        real_is_file = Path.is_file

        def deny_restricted_stat(self_path):
            if str(self_path).startswith("/restricted/"):
                raise PermissionError(13, "Permission denied", str(self_path))
            return real_is_file(self_path)

        with patch.object(Path, "is_file", deny_restricted_stat):
            turns = research_routes._turns(conn, "r1", state_dir, root)
        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0]["classification"], "NATIVE_MODEL")

        # Case 2: host path is stat-able (is_file=True) but open() raises PermissionError -> still falls back!
        host_unreadable = tmp / "host_copy.jsonl"
        host_unreadable.write_text("secret", encoding="utf-8")
        conn2 = self._seed_conn(str(host_unreadable))
        self.addCleanup(conn2.close)
        real_open = Path.open

        def deny_host_open(self_path, *args, **kwargs):
            if self_path == host_unreadable:
                raise PermissionError(13, "Permission denied", str(self_path))
            return real_open(self_path, *args, **kwargs)

        with patch.object(Path, "open", deny_host_open):
            turns2 = research_routes._turns(conn2, "r1", state_dir, root)
        self.assertEqual(len(turns2), 1)
        self.assertEqual(turns2[0]["classification"], "NATIVE_MODEL")

        # Case 3: No readable copy anywhere -> no PermissionError, returns UNVERIFIED turn cleanly.
        local_rollout.unlink()
        with patch.object(Path, "is_file", deny_restricted_stat):
            turns3 = research_routes._turns(conn, "r1", state_dir, root)
        self.assertEqual(len(turns3), 1)
        self.assertEqual(turns3[0]["classification"], "UNVERIFIED")


if __name__ == "__main__":
    unittest.main()
