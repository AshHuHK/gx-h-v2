"""Step 18 Phase 6 Stage 6-Bio Verification:
1. Strict 0 files / 0 B diff in gx-h/gx_core vs Main Track freeze commit 7db77e5f
   (exact tree SHA-1 e5b16a82da5f5e7d42d0dfc7cd6abf1b4c3c7486), 0 .pyc in gx-h/plugins,
   verify-catalog 4-field pass, and Phase 7 deferral of colabfold/seq-ligandmpnn preserved.
2. macrocycle_design 16/16 = 100% parameter_specs coverage (11 Step 16 + 5 Stage 6-Bio families)
   plus 4-cell version routing gates (full scope -> new head, narrow legacy -> prev head,
   explicit pin preserved, exact package digests).
3. Declarative parameter_specs validation + v6_jobs.py:414/:434 omitted-default-parameter
   submission invariant + all domain/cross-parameter invariants retained in slimmed plugin.py.
4. Real plugin.py same-responsibility parameter boilerplate deletion across all 5 packages
   (-177 LOC total) AND real cross-edge bio.* object_type compatibility / mismatch rejection
   (bio.structure/1, bio.target_spec/1, bio.candidate_cohort/4, bio.evaluation_criteria/2)
   with three-state legacy compatibility preserved.
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

HARNESS_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = HARNESS_ROOT.parent
for p in (str(HARNESS_ROOT), str(REPO_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from acceptance.harness_refactor.modules.research_study import ResearchStudy
from gx_core import config
from gx_core.capabilities import contract as cap_contract, manifest as cap_manifest
from gx_core.errors import SchemaInvalid
from gx_core.p0 import capability_views, catalog_index, harness_policy, v6_jobs, version_routing
from gx_core.plugins import catalog as plugin_catalog, loader as plugin_loader

MAINTRACK_FREEZE_COMMIT = "7db77e5f36ee3d617921dcef6e17f023690820a7"
STAGE6_FINAL_COMMIT = "1ab28c57306f568e916d9afaf770d4bee55710ac"
LOCKED_CORE_TREE_SHA1 = "e5b16a82da5f5e7d42d0dfc7cd6abf1b4c3c7486"
SUPERSEDED_MACROCYCLE_COLLECTION_FAMILIES = frozenset({
    "af3-msa-template-search",
    "eval-protein-binder-standard",
})

ALL_16_MACROCYCLE_FAMILIES = (
    "af2-macrocycle-cofold-eval",
    "af3-macrocycle-cofold-eval",
    "colabdesign-macrocycle-design",
    "eval-macrocycle-interface-developability",
    "eval-macrocycle-orthogonal-consensus",
    "eval-macrocycle-profile-freeze",
    "macrocycle-boltz2-cofold-eval",
    "macrocycle-boltzgen-generate",
    "macrocycle-stage1-filter",
    "macrocycle-target-prep",
    "mpnn-sequence-design",
    "protenix-20250630-macrocycle-cofold-eval",
    "rfd4-macrocycle-design",
    "rfpeptides-macrocycle-design",
    "rosetta-interface-filter",
    "rosetta-macrocycle-bridge",
)

# (pkg_id, old_pver, new_pver, family, new_cap, prev_cap, narrow_scope, collections)
STAGE6_BIO_5 = (
    (
        "org.gx.model-colabdesign", "2.1.0", "2.2.0",
        "colabdesign-macrocycle-design", "colabdesign-macrocycle-design@3", "colabdesign-macrocycle-design@2",
        {"colabdesign-macrocycle-design@2", "colabdesign-macrocycle-design@1"},
        ("macrocycle_design", "protein_design"),
    ),
    (
        "org.gx.macrocycle-boltzgen", "1.3.0", "1.4.0",
        "macrocycle-boltzgen-generate", "macrocycle-boltzgen-generate@6", "macrocycle-boltzgen-generate@5",
        {"macrocycle-boltzgen-generate@5", "macrocycle-boltzgen-generate@4"},
        ("macrocycle_design",),
    ),
    (
        "org.gx.seq-mpnn", "1.3.0", "1.4.0",
        "mpnn-sequence-design", "mpnn-sequence-design@5", "mpnn-sequence-design@4",
        {"mpnn-sequence-design@4", "mpnn-sequence-design@3"},
        ("macrocycle_design", "protein_design"),
    ),
    (
        "org.gx.model-protenix", "1.4.0", "1.6.0",
        "protenix-20250630-macrocycle-cofold-eval",
        "protenix-20250630-macrocycle-cofold-eval@7", "protenix-20250630-macrocycle-cofold-eval@6",
        {"protenix-20250630-macrocycle-cofold-eval@6", "protenix-20250630-macrocycle-cofold-eval@5"},
        ("macrocycle_design", "fold_orthogonal"),
    ),
    (
        "org.gx.biophys-filter", "1.4.0", "1.5.0",
        "rosetta-interface-filter", "rosetta-interface-filter@6", "rosetta-interface-filter@5",
        {"rosetta-interface-filter@5", "rosetta-interface-filter@4"},
        ("macrocycle_design", "protein_design"),
    ),
)

_BOILERPLATE_RE = re.compile(
    r"ALLOWED_PARAMS|MACRO_PARAMS|unknown\s*=\s*sorted\(set\(|isinstance\([^,]+,\s*bool\)|"
    r"not isinstance\([^,]+,\s*\(?(?:int|float|str)|def _(?:bool_str|clean_str|norm_bool_str|norm_opt)\b|"
    r"\bnot in\s+(?:WEIGHT_SETS|MODES|CYCLIC_OPTS|FILTER_SETS|SCORING_ROLES|\(\"cyclic_binder|\(\"pssm_semigreedy)"
)


class Step18Phase6BioTests(unittest.TestCase):
    def test_01_strict_zero_core_diff_exact_tree_anchor_and_catalog_invariants(self):
        """Stage 6-Bio hard iron rule: historical Stage 6-Bio (7db77e5f..1ab28c57) had 0 files / 0 B gx_core diff, plus live catalog & zero-pyc invariants."""
        tree_sha = subprocess.check_output(
            ["git", "rev-parse", f"{STAGE6_FINAL_COMMIT}:gx-h/gx_core"], cwd=REPO_ROOT, text=True
        ).strip()
        self.assertEqual(tree_sha, LOCKED_CORE_TREE_SHA1)

        wt_diff = subprocess.check_output(
            ["git", "diff", f"{MAINTRACK_FREEZE_COMMIT}..{STAGE6_FINAL_COMMIT}", "--", "gx-h/gx_core"], cwd=REPO_ROOT, text=True
        )
        self.assertEqual(wt_diff, "", f"gx-h/gx_core modified in Stage 6-Bio range {MAINTRACK_FREEZE_COMMIT}..{STAGE6_FINAL_COMMIT}!")

        # Historical Phase 6 deferral record: colabfold and seq-ligandmpnn remained untouched throughout Stage 6-Bio
        for deferred in ("gx-h/plugins/installed/org.gx.model-colabfold", "gx-h/plugins/installed/org.gx.seq-ligandmpnn"):
            rc_def = subprocess.run(
                ["git", "diff", "--exit-code", f"{MAINTRACK_FREEZE_COMMIT}..{STAGE6_FINAL_COMMIT}", "--", deferred], cwd=REPO_ROOT
            ).returncode
            self.assertEqual(rc_def, 0, f"Deferred Phase 7 package modified during Stage 6-Bio: {deferred}")

        pycs = list((HARNESS_ROOT / "plugins").rglob("*.pyc"))
        self.assertEqual(pycs, [], f"Stray .pyc under gx-h/plugins: {pycs}")

        proc = subprocess.run(
            [sys.executable, "-B", str(REPO_ROOT / "bin/gx-p0"), "plugin", "verify-catalog"],
            cwd=REPO_ROOT, capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        doc = json.loads(proc.stdout)
        self.assertTrue(doc["ok"], doc)
        self.assertEqual(doc["problems"], [], doc)
        self.assertEqual(doc["checked"]["static_catalog_index"], "valid", doc)

    def test_02_macrocycle_design_16_of_16_parameter_specs_and_4cell_routing(self):
        """All 16/16 macrocycle_design default families have declarative parameter_specs + 4-cell routing gates."""
        cfg = config.CONFIG_DIR
        wp = json.loads((cfg / "workflow_packages.json").read_text(encoding="utf-8"))
        rmc = wp["research_method_collections"]
        pinned_digests = {row["path"]: row["sha256"] for row in wp["plugins"]}

        # Track 7D catalog reverse-check: dynamically derive macrocycle_design families from workflow_packages.json
        derived_macro_families = {
            cap.split("@", 1)[0]
            for caps in rmc["macrocycle_design"].values()
            for cap in caps
        }
        self.assertEqual(set(ALL_16_MACROCYCLE_FAMILIES) - derived_macro_families, set())
        self.assertEqual(
            derived_macro_families - set(ALL_16_MACROCYCLE_FAMILIES),
            SUPERSEDED_MACROCYCLE_COLLECTION_FAMILIES,
        )

        frozen = capability_views.freeze_scope({
            "harness_policy": harness_policy.VERSION,
            "discovery_policy": capability_views.DISCOVERY_POLICY,
        })
        frozen_methods = {item["method"] for item in frozen["capability_options"]}
        full_scope = {"enabled": set(), "selectable": frozen_methods, "disabled": set(), "is_banned": lambda _: False}

        with tempfile.TemporaryDirectory(prefix="gx_s18_bio_audit_") as td:
            with ResearchStudy(
                Path(td) / "ws",
                spec_updates={
                    "project": "s18-bio-audit",
                    "research_effort": "medium",
                    "capability_collections": ["macrocycle_design", "fold_orthogonal", "protein_design"],
                },
            ) as s:
                rinp = json.loads(s.conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (s.run_id,)).fetchone()[0])["inputs"]
                brief = s.brief(s.lead)

                # 16/16 macrocycle_design default families all declare parameter_specs
                for fam in ALL_16_MACROCYCLE_FAMILIES:
                    with self.subTest(all16_family=fam):
                        decl = version_routing.family_declaration(fam)
                        self.assertTrue(decl["compatibility_confirmed"])
                        head = decl["verified_default"]
                        det = catalog_index.query(
                            s.conn, s.run_id, brief,
                            {"kind": "method", "reference": head}, rinp,
                            available_tools={"gx_query_catalog", "gx_select_capability", "gx_decide_revision"},
                        )
                        self.assertEqual(det["parameter_contract_state"], "all_defaulted", (fam, head))
                        self.assertEqual(det["required_parameters"], [], (fam, head))
                        self.assertTrue(det["parameter_specs"], (fam, head))

                # 4-cell routing & exact digest verification for all 5 Stage 6-Bio families
                for pid, _, new_pver, fam, new_cap, prev_cap, narrow_set, cols in STAGE6_BIO_5:
                    with self.subTest(stage6_bio_family=fam, new_cap=new_cap):
                        pkg_rel = f"{pid}/{new_pver}"
                        self.assertEqual(
                            pinned_digests.get(pkg_rel),
                            plugin_catalog.package_digest(HARNESS_ROOT / "plugins/installed" / pkg_rel),
                        )
                        for col in cols:
                            self.assertIn(f"{pid}@{new_pver}", rmc[col])
                            self.assertIn(new_cap, rmc[col][f"{pid}@{new_pver}"])
                        self.assertIn(new_cap, frozen_methods)
                        self.assertIn(prev_cap, frozen_methods)

                        # Cell 1: full scope -> new head
                        res_full, _, err_full, rec_full = version_routing.resolve_with_receipt(fam, full_scope)
                        self.assertIsNone(err_full)
                        self.assertEqual(res_full, new_cap)
                        self.assertEqual(rec_full["resolution_source"], "verified_default_route")
                        # Cell 2: narrow legacy scope -> prev_cap (never selection_required!)
                        narrow_scope = {"enabled": set(), "selectable": set(narrow_set), "disabled": set(), "is_banned": lambda _: False}
                        res_fb, _, err_fb, _ = version_routing.resolve_with_receipt(fam, narrow_scope)
                        self.assertIsNone(err_fb)
                        self.assertEqual(res_fb, prev_cap)
                        # Cell 3: explicit legacy pin -> preserved verbatim
                        res_pin, _, err_pin, rec_pin = version_routing.resolve_with_receipt(prev_cap, full_scope)
                        self.assertIsNone(err_pin)
                        self.assertEqual(res_pin, prev_cap)
                        self.assertEqual(rec_pin["resolution_source"], "explicit_pin")

    def test_03_declarative_parameter_specs_v6_jobs_434_omitted_defaults_and_domain_invariants(self):
        """v6_jobs.py:414/:434 omitted-default submission invariant + declarative & domain checks on all 5 bio methods."""
        installed = HARNESS_ROOT / "plugins/installed"
        selected = [(pid, new_pver) for pid, _, new_pver, *_ in STAGE6_BIO_5]
        reg = plugin_loader.bootstrap(selected=selected)
        self.assertEqual(reg.failures, {}, reg.failures)

        for pid, _, new_pver, fam, new_cap, *_ in STAGE6_BIO_5:
            with self.subTest(capability=new_cap):
                mdoc = json.loads((installed / pid / new_pver / "methods" / f"{fam}.json").read_text(encoding="utf-8"))
                manifest = mdoc["manifest"]
                defaults = dict(manifest.get("parameter_defaults") or {})
                pspecs = cap_contract.project_parameter_specs(manifest)
                self.assertIsNotNone(pspecs)
                self.assertEqual(set(pspecs), set(defaults))

                # v6_jobs.py:414 + :434 omitted-default-parameter invariant: passing {} merges defaults & validates cleanly
                eff = cap_manifest.effective_parameters(manifest, {})
                self.assertEqual(eff, defaults)
                cap_contract.validate_declared_parameters(manifest, eff)
                gm = reg.get(pid, new_pver).contributions.goal_methods[new_cap]
                sample_inputs = ["gxa_s", "gxa_t", "gxa_c"] if fam == "rosetta-interface-filter" else ["gxa_s", "gxa_t"]
                gm.validate(None, new_cap, sample_inputs, eff, producers={"gxa_s": "n1", "gxa_t": "n1", "gxa_c": "n1"})
                ports, clean = gm.bind(None, new_cap, sample_inputs, eff)
                self.assertEqual(ports["structure"], "gxa_s")
                self.assertEqual(ports["target_spec"], "gxa_t")
                self.assertEqual(set(clean), set(defaults))

                # Unknown parameter & bool-for-scalar rejected declaratively BEFORE plugin validate
                with self.assertRaises(SchemaInvalid):
                    cap_contract.validate_declared_parameters(manifest, {**defaults, "__unknown__": 1})
                first_k = next(iter(pspecs))
                with self.assertRaises(SchemaInvalid):
                    cap_contract.validate_declared_parameters(manifest, {**defaults, first_k: True})

        # Slimmed plugin domain / cross-parameter invariants remain enforced:
        def _def(pid, pver, fam):
            return dict(json.loads((installed / pid / pver / "methods" / f"{fam}.json").read_text())["manifest"]["parameter_defaults"])

        # 1) colabdesign@3
        cd_gm = reg.get("org.gx.model-colabdesign", "2.2.0").contributions.goal_methods["colabdesign-macrocycle-design@3"]
        cd_def = _def("org.gx.model-colabdesign", "2.2.0", "colabdesign-macrocycle-design")
        for bad in (
            {**cd_def, "protocol": "cyclic_binder_hallucination", "use_multimer": "false", "num_models": 3},
            {**cd_def, "hotspots": "-A10"},
        ):
            with self.assertRaises(ValueError):
                cd_gm.validate(None, "colabdesign-macrocycle-design@3", ["s", "t"], bad, producers={})

        # 2) boltzgen@6
        bg_gm = reg.get("org.gx.macrocycle-boltzgen", "1.4.0").contributions.goal_methods["macrocycle-boltzgen-generate@6"]
        bg_def = _def("org.gx.macrocycle-boltzgen", "1.4.0", "macrocycle-boltzgen-generate")
        for bad in (
            {**bg_def, "length_min": 14, "length_max": 8},
            {**bg_def, "step_scale": 0.0},
            {**bg_def, "noise_scale": 0.0},
            {**bg_def, "forbidden_clearance_angstrom": 0.0},
            {**bg_def, "inverse_fold_avoid": "-CYS"},
        ):
            with self.assertRaises(ValueError):
                bg_gm.validate(None, "macrocycle-boltzgen-generate@6", ["s", "t"], bad, producers={})

        # 3) mpnn@5
        mp_gm = reg.get("org.gx.seq-mpnn", "1.4.0").contributions.goal_methods["mpnn-sequence-design@5"]
        mp_def = _def("org.gx.seq-mpnn", "1.4.0", "mpnn-sequence-design")
        for bad in ({**mp_def, "sampling_temp": 0.0}, {**mp_def, "binder_chain": "-B"}):
            with self.assertRaises(ValueError):
                mp_gm.validate(None, "mpnn-sequence-design@5", ["s", "t"], bad, producers={})

        # 4) protenix@7
        px_gm = reg.get("org.gx.model-protenix", "1.6.0").contributions.goal_methods["protenix-20250630-macrocycle-cofold-eval@7"]
        px_def = _def("org.gx.model-protenix", "1.6.0", "protenix-20250630-macrocycle-cofold-eval")
        for bad in (
            {**px_def, "seeds": "101,bad"},
            {**px_def, "hotspot_contact_cutoff": 0.0},
            {**px_def, "forbidden_clearance_angstrom": 0.0},
            {**px_def, "binder_chain": "-B"},
        ):
            with self.assertRaises(ValueError):
                px_gm.validate(None, "protenix-20250630-macrocycle-cofold-eval@7", ["s", "t"], bad, producers={})

        # 5) rosetta-interface-filter@6
        rf_gm = reg.get("org.gx.biophys-filter", "1.5.0").contributions.goal_methods["rosetta-interface-filter@6"]
        rf_def = _def("org.gx.biophys-filter", "1.5.0", "rosetta-interface-filter")
        with self.assertRaises(ValueError):
            rf_gm.validate(None, "rosetta-interface-filter@6", ["s", "t", "c"], {**rf_def, "candidate_id": "-x"}, producers={"c": "n1"})
        with self.assertRaisesRegex(ValueError, "missing_candidate_cohort"):
            rf_gm.validate(None, "rosetta-interface-filter@6", ["s", "t"], rf_def, producers={})
        with self.assertRaisesRegex(ValueError, "candidate_cohort_spoof_blocked"):
            rf_gm.validate(None, "rosetta-interface-filter@6", ["s", "t", "t"], rf_def, producers={})

        # Track 7D real v6_jobs.py:414/:434 end-to-end callsite ordering test (merge defaults BEFORE validate_declared_parameters)
        from unittest import mock
        from gx_core.artifacts.service import ArtifactService
        with tempfile.TemporaryDirectory(prefix="gx_s19_v6jobs_414_434_") as td:
            with ResearchStudy(
                Path(td) / "ws",
                spec_updates={
                    "project": "s19-v6jobs-order",
                    "capability_collections": ["macrocycle_design", "fold_orthogonal", "protein_design"],
                },
            ) as s:
                svc = ArtifactService(s.conn)
                struct_ref = svc.publish_bytes(
                    namespace=s.run_id, rel_path="s.pdb", kind="file:pdb",
                    data=b"ATOM      1  N   ALA A   1       0.000   0.000   0.000  1.00 20.00           N\nEND\n",
                    media_type="chemical/x-pdb", run_id=s.run_id, actor="test", origin="INGEST",
                    provenance={"object_type": "bio.structure/1"},
                ).artifact_ref
                spec_ref = svc.publish_bytes(
                    namespace=s.run_id, rel_path="spec.json", kind="file:json_report",
                    data=json.dumps({"target_chain": "A", "binder_chain": "B", "hotspots": ["A1"]}).encode("utf-8"),
                    media_type="application/json", run_id=s.run_id, actor="test", origin="INGEST",
                    provenance={"object_type": "bio.target_spec/1"},
                ).artifact_ref
                cohort_ref = svc.publish_bytes(
                    namespace=s.run_id, rel_path="cohort.json", kind="file:json_report",
                    data=json.dumps({"candidates": [{"candidate_id": "c1", "sequence": "ACDEFGH"}]}).encode("utf-8"),
                    media_type="application/json", run_id=s.run_id, actor="test", origin="INGEST",
                    provenance={"object_type": "bio.candidate_cohort/4"},
                ).artifact_ref
                s.conn.commit()
                for pid, _, new_pver, fam, new_cap, *_ in STAGE6_BIO_5:
                    with self.subTest(v6_jobs_callsite=new_cap):
                        mdoc = json.loads((installed / pid / new_pver / "methods" / f"{fam}.json").read_text(encoding="utf-8"))
                        gm = reg.get(pid, new_pver).contributions.goal_methods[new_cap]
                        inputs = [struct_ref, spec_ref, cohort_ref] if fam == "rosetta-interface-filter" else [struct_ref, spec_ref]
                        call_order: list[str] = []
                        orig_eff = v6_jobs.manifest.effective_parameters
                        orig_val = v6_jobs.capability_contract.validate_declared_parameters

                        def _spy_eff(m, p, _o=orig_eff):
                            call_order.append("effective_parameters")
                            return _o(m, p)

                        def _spy_val(m, p, _o=orig_val):
                            call_order.append("validate_declared_parameters")
                            self.assertEqual(set(p), set(m["parameter_defaults"]))
                            return _o(m, p)

                        with mock.patch.object(v6_jobs, "authorized_method", return_value=({"manifest": mdoc["manifest"], "bundle": None}, None)), \
                             mock.patch.object(v6_jobs.goal_plugins, "method", return_value=gm), \
                             mock.patch.object(v6_jobs.manifest, "effective_parameters", side_effect=_spy_eff), \
                             mock.patch.object(v6_jobs.capability_contract, "validate_declared_parameters", side_effect=_spy_val):
                            # Omitting ALL defaulted parameters (parameters={}) MUST pass real v6_jobs.validate_node (414 merges before 434 validates)!
                            v6_jobs.validate_node(
                                s.conn, s.run_id,
                                {"branch": "b1", "capability": new_cap, "inputs": inputs, "parameters": {}, "depends_on": []},
                                node_ids={cohort_ref: "macrocycle-boltzgen-generate@6"} if fam == "rosetta-interface-filter" else (),
                                visible_refs=tuple(inputs),
                            )
                            self.assertEqual(call_order[:2], ["effective_parameters", "validate_declared_parameters"])
                        # Unknown parameter MUST fail declaratively at v6_jobs.py:434!
                        with mock.patch.object(v6_jobs, "authorized_method", return_value=({"manifest": mdoc["manifest"], "bundle": None}, None)), \
                             mock.patch.object(v6_jobs.goal_plugins, "method", return_value=gm), \
                             self.assertRaises(SchemaInvalid):
                            v6_jobs.validate_node(
                                s.conn, s.run_id,
                                {"branch": "b1", "capability": new_cap, "inputs": inputs, "parameters": {"__unknown__": 1}, "depends_on": []},
                                node_ids={cohort_ref: "macrocycle-boltzgen-generate@6"} if fam == "rosetta-interface-filter" else (),
                                visible_refs=tuple(inputs),
                            )

    def test_04_boilerplate_slimming_and_bio_object_type_cross_edge_enforcement(self):
        """Real plugin.py boilerplate deletion across all 5 packages + D5 bio.* cross-edge object_type enforcement."""
        installed = HARNESS_ROOT / "plugins/installed"
        total_old_loc = total_new_loc = 0
        for pid, old_pver, new_pver, fam, *_ in STAGE6_BIO_5:
            old_txt = (installed / pid / old_pver / "plugin.py").read_text(encoding="utf-8")
            new_txt = (installed / pid / new_pver / "plugin.py").read_text(encoding="utf-8")
            old_loc = len(old_txt.splitlines())
            new_loc = len(new_txt.splitlines())
            total_old_loc += old_loc
            total_new_loc += new_loc
            self.assertLess(new_loc, old_loc, f"{pid} plugin.py did not shrink: {old_loc} -> {new_loc}")
            old_bp = sum(1 for ln in old_txt.splitlines() if _BOILERPLATE_RE.search(ln))
            new_bp = sum(1 for ln in new_txt.splitlines() if _BOILERPLATE_RE.search(ln))
            self.assertGreater(old_bp, 0, f"Expected boilerplate in {pid}/{old_pver}")
            # >= 85% whole-file deletion (and 0 parameter-validator matches; seq-mpnn retains only 1 spec_ref guard in chain-mapping helper)
            self.assertLessEqual(new_bp, 1 if pid == "org.gx.seq-mpnn" else 0, f"Leftover scalar boilerplate in {pid}/{new_pver}: {new_bp} lines")
            self.assertGreaterEqual((old_bp - new_bp) / old_bp, 0.85, (pid, old_bp, new_bp))
        self.assertGreaterEqual(total_old_loc - total_new_loc, 150)

        # Real SQLite D5 _validate_input_object_types enforcement across bio.* cross-step edges
        with tempfile.TemporaryDirectory(prefix="gx_s18_bio_ot_") as td:
            with ResearchStudy(
                Path(td) / "ws",
                spec_updates={"project": "s18-bio-ot", "capability_collections": ["macrocycle_design"]},
            ) as s:
                def _insert_art(ref: str, ot: str | None) -> None:
                    prov = json.dumps({"object_type": ot} if ot else {})
                    s.conn.execute(
                        "INSERT INTO artifacts(artifact_ref, run_id, kind, namespace, rel_path, sha256, bytes, provenance_json, created_at) "
                        "VALUES(?, ?, 'file:json_report', 'run', ?, ?, 16, ?, '2026-12-20T00:00:00Z')",
                        (ref, s.run_id, f"inputs/{ref}.json", "0" * 64, prov),
                    )

                _insert_art("gxa_struct_typed", "bio.structure/1")
                _insert_art("gxa_spec_typed", "bio.target_spec/1")
                _insert_art("gxa_cohort_typed", "bio.candidate_cohort/4")
                _insert_art("gxa_legacy_untyped", None)
                s.conn.commit()

                rf_m = json.loads((installed / "org.gx.biophys-filter/1.5.0/methods/rosetta-interface-filter.json").read_text())["manifest"]
                bg_m = json.loads((installed / "org.gx.macrocycle-boltzgen/1.4.0/methods/macrocycle-boltzgen-generate.json").read_text())["manifest"]

                # Exact typed match passes
                v6_jobs._validate_input_object_types(
                    s.conn, s.run_id, "rosetta-interface-filter@6", rf_m,
                    ["structure", "target_spec", "candidate_cohort"],
                    ["gxa_struct_typed", "gxa_spec_typed", "gxa_cohort_typed"],
                    producers={},
                )
                # Legacy untyped upstream artifact (e.g. target-prep@7) passes (three-state compatibility)
                v6_jobs._validate_input_object_types(
                    s.conn, s.run_id, "macrocycle-boltzgen-generate@6", bg_m,
                    ["structure", "target_spec"],
                    ["gxa_legacy_untyped", "gxa_legacy_untyped"],
                    producers={},
                )
                # Mismatched cross-edge type (passing structure into candidate_cohort slot) REJECTED!
                with self.assertRaises(SchemaInvalid) as ctx1:
                    v6_jobs._validate_input_object_types(
                        s.conn, s.run_id, "rosetta-interface-filter@6", rf_m,
                        ["structure", "target_spec", "candidate_cohort"],
                        ["gxa_struct_typed", "gxa_spec_typed", "gxa_struct_typed"],
                        producers={},
                    )
                self.assertEqual(ctx1.exception.details["reason"], "object_type_incompatible")
                self.assertEqual(ctx1.exception.details["expected_object_type"], "bio.candidate_cohort/4")
                self.assertEqual(ctx1.exception.details["actual_object_type"], "bio.structure/1")

                # Mismatched cross-edge type (passing candidate_cohort into target_spec slot) REJECTED!
                with self.assertRaises(SchemaInvalid) as ctx2:
                    v6_jobs._validate_input_object_types(
                        s.conn, s.run_id, "macrocycle-boltzgen-generate@6", bg_m,
                        ["structure", "target_spec"],
                        ["gxa_struct_typed", "gxa_cohort_typed"],
                        producers={},
                    )
                self.assertEqual(ctx2.exception.details["reason"], "object_type_incompatible")
                self.assertEqual(ctx2.exception.details["expected_object_type"], "bio.target_spec/1")
                self.assertEqual(ctx2.exception.details["actual_object_type"], "bio.candidate_cohort/4")


if __name__ == "__main__":
    unittest.main()
