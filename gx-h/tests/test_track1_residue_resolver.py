"""Track 1 Item 7A tests: shared residue_resolver.py (chains, schemes, ins_codes, explicit_map, uniprot/imgt, runtime/closeout parity)."""

import json
import tempfile
import unittest
from pathlib import Path

from gx_core.artifacts import ArtifactService
from gx_core.native_release import native_state
from gx_core.p0 import evidence_audit_closeout, manifest, sci_verification, upgrade_flags
from gx_core.persistence import records, store
from gx_libs import gx_struct_math as sm


def _make_pdb_line(
    serial: int,
    atom: str,
    comp: str,
    chain: str,
    resseq: int,
    x: float,
    y: float,
    z: float,
    ins_code: str = " ",
    elem: str = "C",
) -> str:
    ic = ins_code if ins_code else " "
    return (
        f"ATOM  {serial:5d}  {atom:<3s} {comp:>3s} {chain:1s}{resseq:4d}{ic:1s}   "
        f"{x:8.3f}{y:8.3f}{z:8.3f}  1.00 20.00          {elem:>2s}"
    )


def _build_multichain_ins_pdb() -> str:
    """Build a synthetic receptor (chains A & B with insertion code 52A on A) + cyclic ligand C."""
    lines = []
    ser = 1
    # Chain A: auth numbers [-1, 0, 1, 2, 52, 52A, 53] (labels 1..7)
    # Sequence: M A K L Y S V
    chain_a = [
        (-1, " ", "MET", 20.0, 0.0, 0.0),
        (0, " ", "ALA", 16.0, 0.0, 0.0),
        (1, " ", "LYS", 3.0, 0.0, 0.0),   # label 3, auth 1 -> contacts ligand!
        (2, " ", "LEU", 12.0, 0.0, 0.0),
        (52, " ", "TYR", 3.2, 3.0, 0.0),  # label 5, auth 52 -> contacts ligand!
        (52, "A", "SER", 3.2, -3.0, 0.0), # label 6, auth 52A -> contacts ligand!
        (53, " ", "VAL", 14.0, 0.0, 0.0),
    ]
    for resseq, ic, comp, x, y, z in chain_a:
        lines.append(_make_pdb_line(ser, "N", comp, "A", resseq, x - 0.5, y, z, ic, "N"))
        ser += 1
        lines.append(_make_pdb_line(ser, "CA", comp, "A", resseq, x, y, z, ic, "C"))
        ser += 1
        lines.append(_make_pdb_line(ser, "C", comp, "A", resseq, x + 0.5, y, z, ic, "C"))
        ser += 1

    # Chain B: auth numbers [1, 2, 3] (same auth number 1 as Chain A!)
    # Sequence: K D E
    chain_b = [
        (1, " ", "LYS", 0.0, 0.0, 3.1),   # B:1 -> contacts ligand!
        (2, " ", "ASP", 0.0, 0.0, 12.0),
        (3, " ", "GLU", 0.0, 0.0, 16.0),
    ]
    for resseq, ic, comp, x, y, z in chain_b:
        lines.append(_make_pdb_line(ser, "N", comp, "B", resseq, x - 0.5, y, z, ic, "N"))
        ser += 1
        lines.append(_make_pdb_line(ser, "CA", comp, "B", resseq, x, y, z, ic, "C"))
        ser += 1
        lines.append(_make_pdb_line(ser, "C", comp, "B", resseq, x + 0.5, y, z, ic, "C"))
        ser += 1

    # Cyclic ligand chain C positioned near A:1 (3,0,0), A:52 (3.2,3,0), A:52A (3.2,-3,0), B:1 (0,0,3.1)
    # Closed head-to-tail: C of last residue near N of first residue (~1.33 A)
    lig_res = [
        (1, "GLY", (0.0, 0.0, 0.0), (0.0, 0.8, 0.0), (0.8, 1.5, 0.0)),
        (2, "ALA", (0.5, 2.5, 0.0), (0.5, 3.0, 0.0), (0.5, 3.5, 0.0)),
        (3, "GLY", (0.5, -2.5, 0.0), (0.5, -3.0, 0.0), (0.0, -1.33, 0.0)),
    ]
    for rnum, comp, n_xyz, ca_xyz, c_xyz in lig_res:
        lines.append(_make_pdb_line(ser, "N", comp, "C", rnum, *n_xyz, " ", "N"))
        ser += 1
        lines.append(_make_pdb_line(ser, "CA", comp, "C", rnum, *ca_xyz, " ", "C"))
        ser += 1
        lines.append(_make_pdb_line(ser, "C", comp, "C", rnum, *c_xyz, " ", "C"))
        ser += 1
    lines.append("END")
    return "\n".join(lines) + "\n"


def _build_renumbered_1_to_n_cif() -> str:
    """Predicted mmCIF where Protenix renumbered Chain A strictly 1..7 (dropping -1, 0, gap, and 52A)."""
    atoms = [
        # Chain A: M A K L Y S V renumbered 1..7
        ("A", 1, 1, "MET", (20.0, 0.0, 0.0)),
        ("A", 2, 2, "ALA", (16.0, 0.0, 0.0)),
        ("A", 3, 3, "LYS", (3.2, 0.0, 0.0)),   # corresponds to target auth 1 / label 3!
        ("A", 4, 4, "LEU", (12.0, 0.0, 0.0)),
        ("A", 5, 5, "TYR", (3.5, 3.0, 0.0)),   # corresponds to target auth 52 / label 5!
        ("A", 6, 6, "SER", (3.5, -3.0, 0.0)),  # corresponds to target auth 52A / label 6!
        ("A", 7, 7, "VAL", (14.0, 0.0, 0.0)),
        # Chain C ligand
        ("C", 1, 1, "GLY", (0.0, 0.0, 0.0)),
        ("C", 2, 2, "ALA", (0.5, 3.0, 0.0)),
        ("C", 3, 3, "GLY", (0.5, -3.0, 0.0)),
    ]
    lines = [
        "data_pred",
        "loop_",
        "_atom_site.group_PDB",
        "_atom_site.id",
        "_atom_site.type_symbol",
        "_atom_site.label_atom_id",
        "_atom_site.label_comp_id",
        "_atom_site.label_asym_id",
        "_atom_site.label_seq_id",
        "_atom_site.auth_asym_id",
        "_atom_site.auth_seq_id",
        "_atom_site.pdbx_PDB_ins_code",
        "_atom_site.Cartn_x",
        "_atom_site.Cartn_y",
        "_atom_site.Cartn_z",
        "_atom_site.occupancy",
        "_atom_site.B_iso_or_equiv",
    ]
    sid = 1
    for ch, lseq, aseq, comp, (x, y, z) in atoms:
        if ch == "C" and lseq == 1:
            coords = [
                ("N", (0.0, 0.0, 0.0), "N"),
                ("CA", (0.0, 0.8, 0.0), "C"),
                ("C", (0.8, 1.5, 0.0), "C"),
                ("O", (1.2, 1.5, 0.5), "O"),
            ]
        elif ch == "C" and lseq == 2:
            coords = [
                ("N", (0.1, 2.6, 0.0), "N"),
                ("CA", (0.5, 3.0, 0.0), "C"),
                ("C", (0.5, 3.5, 0.0), "C"),
                ("O", (0.5, 3.5, 0.6), "O"),
                ("CB", (0.0, 3.2, -0.7), "C"),
            ]
        elif ch == "C" and lseq == 3:
            coords = [
                ("N", (0.5, -2.5, 0.0), "N"),
                ("CA", (0.5, -3.0, 0.0), "C"),
                ("C", (0.0, -1.33, 0.0), "C"),
                ("O", (-0.5, -1.33, 0.5), "O"),
            ]
        else:
            coords = [
                ("N", (x - 0.4, y, z), "N"),
                ("CA", (x, y, z), "C"),
                ("C", (x + 0.4, y, z), "C"),
                ("O", (x + 0.4, y, z + 0.5), "O"),
            ]
        for aname, (ax, ay, az), elem in coords:
            lines.append(
                f"ATOM {sid} {elem} {aname} {comp} {ch} {lseq} {ch} {aseq} ? {ax:.3f} {ay:.3f} {az:.3f} 1.00 20.00"
            )
            sid += 1
    lines.extend([
        "loop_",
        "_struct_conn.id",
        "_struct_conn.conn_type_id",
        "_struct_conn.ptnr1_label_asym_id",
        "_struct_conn.ptnr1_label_seq_id",
        "_struct_conn.ptnr1_auth_asym_id",
        "_struct_conn.ptnr1_auth_seq_id",
        "_struct_conn.ptnr1_label_atom_id",
        "_struct_conn.ptnr2_label_asym_id",
        "_struct_conn.ptnr2_label_seq_id",
        "_struct_conn.ptnr2_auth_asym_id",
        "_struct_conn.ptnr2_auth_seq_id",
        "_struct_conn.ptnr2_label_atom_id",
        "covale1 covale C 3 C 3 C C 1 C 1 N",
    ])
    return "\n".join(lines) + "\n"


class Track1ResidueResolverTests(unittest.TestCase):
    def test_01_deduplicate_author_and_label_same_physical_keep_distinct_chains_and_ins_codes(self):
        parsed = sm.parse_structure_text(_build_multichain_ins_pdb(), source_path="complex.pdb")
        target_spec = {
            "entities": [
                {"chain": "A", "role": "target", "sequence": "MAKLYSV"},
                {"chain": "B", "role": "target", "sequence": "KDE"},
            ],
            "numbering": [
                {
                    "chain": "A",
                    "from_scheme": "label",
                    "to_scheme": "author",
                    "explicit_map": [
                        {"from": 1, "to": -1},
                        {"from": 2, "to": 0},
                        {"from": 3, "to": 1},
                        {"from": 4, "to": 2},
                        {"from": 5, "to": 52},
                        {"from": 6, "to": "52A"},
                        {"from": 7, "to": 53},
                    ],
                },
                {
                    "chain": "B",
                    "from_scheme": "label",
                    "to_scheme": "author",
                    "offset": 0,
                    "valid_over": [{"start": 1, "end": 3}],
                },
            ],
        }
        # Specify A:1 via BOTH author=1 AND label=3 (same physical LYS!), PLUS A:52, A:52A, and B:1!
        hotspots = [
            {"chain": "A", "scheme": "author", "number": 1, "expected_residue": "LYS"},
            {"chain": "A", "scheme": "label", "number": 3, "expected_residue": "LYS"},
            {"chain": "A", "scheme": "author", "number": 52, "expected_residue": "TYR"},
            {"chain": "A", "scheme": "author", "number": 52, "ins_code": "A", "expected_residue": "SER"},
            {"chain": "B", "scheme": "author", "number": 1, "expected_residue": "LYS"},
        ]
        rep = sm.check_clashes_and_hotspots(
            parsed,
            ligand_chain_id="C",
            receptor_chain_id="A",
            hotspots=hotspots,
            min_hotspot_hits=4,
            target_spec=target_spec,
            reference_structure=None,
        )
        # 5 declarations -> 4 distinct physical residues (A:1 counted ONCE despite author+label duplication,
        # while A:52, A:52A, and B:1 are ALL counted independently!)
        self.assertEqual(rep["effective_hotspot_hits"], 4, rep)
        self.assertEqual(rep["raw_hotspot_hits"], 4, rep)
        self.assertEqual(rep["hotspot_verdict"], "MET")
        dups = [d for d in rep["hotspot_details"] if d.get("duplicate_of_physical_residue")]
        self.assertEqual(len(dups), 1)
        self.assertEqual(dups[0]["declared_scheme"], "label")
        self.assertEqual(dups[0]["declared_number"], 3)
        self.assertFalse(dups[0]["counted_for_hits"])

    def test_02_non_uniform_explicit_map_without_reference_structure_both_directions(self):
        pred = sm.parse_structure_text(_build_renumbered_1_to_n_cif(), source_path="pred.cif")
        for direction, emap in (
            (
                ("label", "author"),
                [
                    {"from": 1, "to": -1},
                    {"from": 2, "to": 0},
                    {"from": 3, "to": 1},
                    {"from": 4, "to": 2},
                    {"from": 5, "to": 52},
                    {"from": 6, "to": "52A"},
                    {"from": 7, "to": 53},
                ],
            ),
            (
                ("author", "label"),
                [
                    {"from": -1, "to": 1},
                    {"from": 0, "to": 2},
                    {"from": 1, "to": 3},
                    {"from": 2, "to": 4},
                    {"from": 52, "to": 5},
                    {"from": "52A", "to": 6},
                    {"from": 53, "to": 7},
                ],
            ),
        ):
            with self.subTest(direction=direction):
                target_spec = {
                    "entities": [{"chain": "A", "role": "target", "sequence": "MAKLYSV"}],
                    "numbering": [
                        {
                            "chain": "A",
                            "from_scheme": direction[0],
                            "to_scheme": direction[1],
                            "valid_over": [{"start": 1, "end": 7}],
                            "explicit_map": emap,
                        }
                    ],
                }
                hotspots = [
                    {"chain": "A", "scheme": "author", "number": 1, "expected_residue": "LYS"},
                    {"chain": "A", "scheme": "author", "number": 52, "expected_residue": "TYR"},
                    {"chain": "A", "scheme": "author", "number": 52, "ins_code": "A", "expected_residue": "SER"},
                ]
                # NO reference_structure supplied — ONLY TargetSpec + predicted mmCIF!
                rep = sm.check_clashes_and_hotspots(
                    pred,
                    ligand_chain_id="C",
                    receptor_chain_id="A",
                    hotspots=hotspots,
                    min_hotspot_hits=3,
                    target_spec=target_spec,
                    reference_structure=None,
                )
                self.assertEqual(rep["effective_hotspot_hits"], 3, rep)
                self.assertEqual(rep["hotspot_verdict"], "MET")
                mapped_nums = [d["resolved_auth_seq_id"] for d in rep["hotspot_details"]]
                self.assertEqual(mapped_nums, [3, 5, 6])

    def test_03_uniprot_imgt_missing_or_ambiguous_marks_only_affected_metric_unassessed(self):
        pred = sm.parse_structure_text(_build_renumbered_1_to_n_cif(), source_path="pred.cif")
        target_spec = {
            "entities": [{"chain": "A", "role": "target", "sequence": "MAKLYSV"}],
            "numbering": [
                {
                    "chain": "A",
                    "from_scheme": "label",
                    "to_scheme": "author",
                    "explicit_map": [
                        {"from": 1, "to": -1},
                        {"from": 2, "to": 0},
                        {"from": 3, "to": 1},
                        {"from": 4, "to": 2},
                        {"from": 5, "to": 52},
                        {"from": 6, "to": "52A"},
                        {"from": 7, "to": 53},
                    ],
                },
                {
                    "chain": "A",
                    "from_scheme": "imgt",
                    "to_scheme": "author",
                    "explicit_map": [
                        {"from": 104, "to": 52},         # unique valid IMGT mapping
                        {"from": 105, "to": [1, 53]},    # genuinely ambiguous IMGT mapping!
                    ],
                },
            ],
        }
        # 1) Missing uniprot mapping (no uniprot table at all) -> MUST NOT fall back to author 3!
        rep_missing = sm.check_clashes_and_hotspots(
            pred,
            ligand_chain_id="C",
            receptor_chain_id="A",
            hotspots=[
                {"chain": "A", "scheme": "uniprot", "number": 3, "expected_residue": "LYS"},
                {"chain": "A", "scheme": "imgt", "number": 104, "expected_residue": "TYR"},
            ],
            min_hotspot_hits=2,
            target_spec=target_spec,
            reference_structure=None,
        )
        self.assertEqual(rep_missing["hotspot_verdict"], "UNASSESSED")
        self.assertEqual(rep_missing["effective_hotspot_hits"], 1)
        self.assertEqual(rep_missing["unresolved_hotspot_count"], 1)
        self.assertEqual(rep_missing["hotspot_details"][0]["resolution_status"], "UNRESOLVED_MISSING")
        self.assertEqual(rep_missing["hotspot_details"][1]["resolution_status"], "RESOLVED")
        # Unrelated geometry metrics remain fully assessed!
        self.assertEqual(rep_missing["all_atom_clash_status"], "PASS")
        closure = sm.check_specified_closure(pred, "C", chemistry="head_to_tail_amide", require_struct_conn=True)
        self.assertEqual(closure["verdict"], "PASS")

        # 2) Ambiguous IMGT mapping -> UNRESOLVED_AMBIGUOUS -> hotspot_verdict == UNASSESSED!
        rep_amb = sm.check_clashes_and_hotspots(
            pred,
            ligand_chain_id="C",
            receptor_chain_id="A",
            hotspots=[
                {"chain": "A", "scheme": "imgt", "number": 104, "expected_residue": "TYR"},
                {"chain": "A", "scheme": "imgt", "number": 105},
            ],
            min_hotspot_hits=2,
            target_spec=target_spec,
            reference_structure=None,
        )
        self.assertEqual(rep_amb["hotspot_verdict"], "UNASSESSED")
        self.assertEqual(rep_amb["hotspot_details"][1]["resolution_status"], "UNRESOLVED_AMBIGUOUS")

    def test_04_runtime_sci_verification_and_closeout_recomputation_match_identically(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            with native_state(state_dir):
                conn = store.open_store(state_dir / "gx.db")
                self.addCleanup(conn.close)
                with store.transaction(conn):
                    run_id = records.create_run(
                        conn,
                        objective="Verify runtime/closeout resolver parity",
                        actor="test",
                        project_ref="test",
                        inputs={"feature_flags": {upgrade_flags.FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT: True}},
                    )
                assets = ArtifactService(conn)
                target_spec_doc = {
                    "schema": "gx.target_spec/1",
                    "target_id": "SYNTH_TEST",
                    "entities": [{"chain": "A", "role": "target", "sequence": "MAKLYSV"}],
                    "numbering": [
                        {
                            "chain": "A",
                            "from_scheme": "label",
                            "to_scheme": "author",
                            "valid_over": [{"start": 1, "end": 7}],
                            "explicit_map": [
                                {"from": 1, "to": -1},
                                {"from": 2, "to": 0},
                                {"from": 3, "to": 1},
                                {"from": 4, "to": 2},
                                {"from": 5, "to": 52},
                                {"from": 6, "to": "52A"},
                                {"from": 7, "to": 53},
                            ],
                        }
                    ],
                    "hotspot_residues": [
                        {"chain": "A", "scheme": "author", "number": 1, "expected_residue": "LYS"},
                        {"chain": "A", "scheme": "label", "number": 3, "expected_residue": "LYS"},
                        {"chain": "A", "scheme": "author", "number": 52, "expected_residue": "TYR"},
                        {"chain": "A", "scheme": "author", "number": 52, "ins_code": "A", "expected_residue": "SER"},
                        {"chain": "A", "scheme": "uniprot", "number": 999},
                    ],
                }
                criteria_doc = {
                    "schema": "gx.evaluation_criteria/1",
                    "dimensions": {
                        "site_contact": {"min_hotspot_hits": 4, "contact_cutoff_angstrom": 4.0},
                        "geometry": {"min_clash_angstrom": 2.0, "require_struct_conn": True},
                    },
                }
                ts_pub = assets.publish_bytes(
                    namespace=run_id, rel_path="inputs/target_spec.json", kind="gx_target_spec",
                    data=json.dumps(target_spec_doc), run_id=run_id, actor="test",
                )
                crit_pub = assets.publish_bytes(
                    namespace=run_id, rel_path="inputs/criteria.json", kind="gx_evaluation_criteria",
                    data=json.dumps(criteria_doc), run_id=run_id, actor="test",
                )
                pred_text = _build_renumbered_1_to_n_cif()
                job_id = "gxj_parity0001"
                with store.transaction(conn):
                    conn.execute(
                        "INSERT INTO jobs(job_id, run_id, capability_id, capability_version, status, "
                        "idempotency_key, submit_intent_json, input_manifest_ref, created_at) "
                        "VALUES(?,?,?,?,?,?,?,?,?)",
                        (
                            job_id,
                            run_id,
                            "protenix-macrocycle-eval",
                            "2",
                            "SUCCEEDED",
                            "idem_parity_0001",
                            "{}",
                            ts_pub.artifact_ref,
                            "2026-12-03T00:00:00Z",
                        ),
                    )
                pred_pub = assets.publish_bytes(
                    namespace=run_id, rel_path="jobs/pred.cif", kind="mmcif_structure",
                    data=pred_text, run_id=run_id, job_id=job_id, actor="test",
                )
                cohort_doc = {
                    "schema": "gx.candidate_cohort/1",
                    "target_id": "SYNTH_TEST",
                    "target_spec_sha256": ts_pub.sha256,
                    "evaluation_criteria_sha256": crit_pub.sha256,
                    "candidates": [
                        {
                            "candidate_id": "cand_1",
                            "sequence": "GAG",
                            "canonical_entity_key": "cyclo(GAG)",
                            "chemistry": "head_to_tail_amide",
                            "structure": {"artifact_ref": pred_pub.artifact_ref, "sha256": pred_pub.sha256, "path": "pred.cif"},
                            "raw_measurements": {"iptm": 0.85},
                            "verdicts": {"overall_verdict": "PASS"},
                            "evaluation_lineage": {
                                "target_spec_sha256": ts_pub.sha256,
                                "evaluation_criteria_sha256": crit_pub.sha256,
                                "annotated_structure_sha256": pred_pub.sha256,
                            },
                        }
                    ],
                }
                cohort_pub = assets.publish_bytes(
                    namespace=run_id, rel_path="jobs/cohort.json", kind="gx_candidate_cohort",
                    data=json.dumps(cohort_doc), run_id=run_id, job_id=job_id, actor="test",
                )
                # Write a minimal admission manifest matching GX's exact list-of-inputs contract
                adm_doc = {
                    "run_id": run_id,
                    "job_id": job_id,
                    "capability": {"id": "protenix-macrocycle-eval", "version": "2"},
                    "inputs": [
                        {"role": "target_spec", "artifact_ref": ts_pub.artifact_ref, "sha256": ts_pub.sha256},
                        {"role": "evaluation_criteria", "artifact_ref": crit_pub.artifact_ref, "sha256": crit_pub.sha256},
                    ],
                }
                adm_pub = assets.publish_bytes(
                    namespace=run_id, rel_path="manifests/adm.json", kind="job_admission",
                    data=json.dumps(adm_doc), run_id=run_id, job_id=job_id, actor="test",
                )
                with store.transaction(conn):
                    conn.execute(
                        "UPDATE jobs SET input_manifest_ref=? WHERE job_id=?", (adm_pub.artifact_ref, job_id)
                    )
                    conn.execute(
                        "INSERT INTO p0_execution_manifests(job_id, admission_json, admission_sha256) VALUES(?,?,?)",
                        (job_id, json.dumps(adm_doc), adm_pub.sha256),
                    )
                    store.append_event(
                        conn, run_id=run_id, kind="job.transition", actor="test",
                        subject_kind="job", subject_id=job_id, new_state="SUCCEEDED", payload={"job_id": job_id},
                    )

                # 1) Runtime scientific verification (`sci_verification.py`)
                runtime_rep = sci_verification.verify_staged_job_outputs(
                    conn=conn,
                    run_id=run_id,
                    job_id=job_id,
                    capability="protenix-macrocycle-eval@2",
                    admission=adm_doc,
                    staged_files={"pred.cif": (Path(pred_pub.path), pred_pub.sha256)},
                    staged_docs={"cohort.json": cohort_doc},
                )
                rt_ch = runtime_rep["layer3_coordinate_recomputation"]["structures"][0]["clashes_and_hotspots"]

                # 2) Closeout evidence table recomputation (`evidence_audit_closeout.py`)
                ev_table = evidence_audit_closeout.build_evidence_table(conn, run_id)
                cl_audit = ev_table["evaluation_records"][0]["hotspot_audit"]
                hs_row = next(r for r in ev_table["rows"] if r["metric_id"] == "effective_hotspot_hits")

                # Exact parity between runtime and closeout on identical inputs!
                self.assertEqual(rt_ch["effective_hotspot_hits"], 3, rt_ch)
                self.assertEqual(cl_audit["effective_hotspot_hits"], 3, cl_audit)
                self.assertEqual(rt_ch["raw_hotspot_hits"], cl_audit["raw_hotspot_hits"])
                self.assertEqual(rt_ch["unresolved_hotspot_count"], 1)
                self.assertEqual(cl_audit["unresolved_hotspot_count"], 1)
                self.assertEqual(rt_ch["hotspot_verdict"], "UNASSESSED")
                self.assertEqual(cl_audit["hotspot_verdict"], "UNASSESSED")
                self.assertEqual(hs_row["status"], "UNASSESSED")


if __name__ == "__main__":
    unittest.main()
