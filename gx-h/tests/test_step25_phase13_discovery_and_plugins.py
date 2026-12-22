"""Step 25 (Phase 13) deterministic tests: non-bio discovery projection semantics, object-type algebra, and Wave 1A plugins."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from acceptance.harness_refactor.modules.research_study import ResearchStudy
from gx_core.artifacts.service import ArtifactService
from gx_core.capabilities import contract as cap_contract, shipped
from gx_core.errors import SchemaInvalid
from gx_core.p0 import catalog_index, v6_recipes, v62_catalog, v62_native
from gx_core.persistence import store


class TestStep25Phase13PlatformAndDiscovery(unittest.TestCase):
    """Non-bio discovery projection semantics and domain object-type algebra (0 B gx_core)."""

    def test_01_object_type_syntax_and_major_version_algebra(self):
        """Domain packs declare `<namespace>.<name>/<major>` via OBJECT_TYPE_RE with 0 B core edits."""
        self.assertEqual(
            cap_contract.validate_object_type("bio.macrocycle_candidates/1"),
            "bio.macrocycle_candidates/1",
        )
        for bad in ("bio.macrocycle_candidates/0", "Bio.macrocycle_candidates/1", "macrocycle_candidates/1", "bio.x/v1"):
            with self.assertRaises(SchemaInvalid):
                cap_contract.validate_object_type(bad)
        self.assertTrue(cap_contract.object_types_compatible("bio.macrocycle_candidates/1", "bio.macrocycle_candidates/1"))
        self.assertFalse(cap_contract.object_types_compatible("bio.macrocycle_candidates/1", "bio.macrocycle_candidates/2"))
        self.assertIsNone(cap_contract.object_types_compatible("bio.macrocycle_candidates/1", None))
        self.assertIsNone(cap_contract.object_types_compatible(None, "bio.macrocycle_candidates/1"))

    def test_02_non_bio_discovery_entry_actions_and_decline_reuse(self):
        """Verify runtime entry_action projection across skill, recipe (unbound / preview_then_adopt / preview_only), and method,
        plus declining reuse in favor of an independent gx_python_transform computation.

        Note: Seeding a recipe into the temporary fixture DB tests discovery projection semantics ONLY;
        it does NOT constitute live autonomous Lead recipe adoption evidence.
        """
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "phase13_discovery"
            grid_file = Path(tmp) / "grid.json"
            grid_file.write_text(
                json.dumps(
                    {
                        "fixture_version": "1",
                        "synthetic": True,
                        "method_id": "fixture-grid",
                        "method_version": "1",
                        "candidates": [{"candidate_id": "c1", "x": 2.0}, {"candidate_id": "c2", "x": 5.0}],
                    }
                ),
                encoding="utf-8",
            )

            with ResearchStudy(
                work,
                spec_updates={
                    "research_effort": "medium",
                    "capabilities": [shipped.GRID],
                    "input_files": [{"path": str(grid_file), "role": "grid"}],
                },
            ) as s:
                # Seed two saved recipes:
                # (1) exact pinned provider -> preview_then_adopt when bound
                # (2) unknown provider_pin -> preview_only (callable=True, preview_only=True, executable_workflow=False)
                with store.transaction(s.conn):
                    s.conn.execute(
                        "INSERT INTO v6_saved_recipes VALUES(?,?,?,?,?)",
                        (
                            "grid-reusable@1",
                            "a" * 64,
                            json.dumps(
                                {
                                    "schema": "gx.research-recipe/2",
                                    "reference": "grid-reusable@1",
                                    "title": "Fixture grid reusable workflow",
                                    "id_alignment": "candidate_id",
                                    "missing_values": "report_explicitly",
                                    "units": "score",
                                    "inputs": {"grid": {"role": "grid"}},
                                    "steps": [
                                        {
                                            "slot": "baseline",
                                            "capability": shipped.GRID,
                                            "method_digest": shipped.pin(shipped.GRID),
                                            "outputs": ["scores.json"],
                                        }
                                    ],
                                }
                            ),
                            s.run_id,
                            "{}",
                        ),
                    )
                    s.conn.execute(
                        "INSERT INTO v6_saved_recipes VALUES(?,?,?,?,?)",
                        (
                            "grid-preview-only@1",
                            "c" * 64,
                            json.dumps(
                                {
                                    "schema": "gx.research-recipe/2",
                                    "reference": "grid-preview-only@1",
                                    "title": "Fixture grid preview-only workflow (mismatched provider pin)",
                                    "id_alignment": "candidate_id",
                                    "missing_values": "report_explicitly",
                                    "units": "score",
                                    "inputs": {"grid": {"role": "grid"}},
                                    "steps": [
                                        {
                                            "slot": "baseline",
                                            "capability": shipped.GRID,
                                            "method_digest": shipped.pin(shipped.GRID),
                                            "provider_pin": {
                                                "plugin": {
                                                    "id": "org.gx.unmatched-provider",
                                                    "version": "9.9.9",
                                                    "sha256": "d" * 64,
                                                }
                                            },
                                            "outputs": ["scores.json"],
                                        }
                                    ],
                                }
                            ),
                            s.run_id,
                            "{}",
                        ),
                    )

                # 1) Static knowledge skill: readable only (kind="skill", execution_granted=False, action="read_only")
                skill_list = s.call(s.lead, v62_native.QUERY, {"kind": "skill", "limit": 10}, "q-skills")
                self.assertGreater(skill_list["total"], 0)
                static_skills = [it for it in skill_list["items"] if it.get("execution_granted") is False]
                self.assertGreater(len(static_skills), 0)
                sk = static_skills[0]
                self.assertEqual(sk["kind"], "skill")
                self.assertEqual(sk["entry_action"]["action"], "read_only")
                self.assertFalse(sk["entry_action"]["callable"])

                # 2) Callable method on authorized capability: action="execute", callable=True
                m_detail = s.call(
                    s.lead, v62_native.QUERY, {"kind": "method", "reference": shipped.GRID}, "q-method"
                )
                self.assertEqual(m_detail["kind"], "method")
                self.assertEqual(m_detail["entry_action"]["action"], "execute")
                self.assertTrue(m_detail["entry_action"]["callable"])

                # 3) Seeded recipe in unbound context vs bound preview_then_adopt vs bound preview_only
                rec_unbound = s.call(
                    s.lead, v62_native.QUERY, {"kind": "recipe", "reference": "grid-reusable@1"}, "q-rec-unbound"
                )
                self.assertEqual(rec_unbound["kind"], "recipe")
                self.assertFalse(rec_unbound["executable_workflow"])
                self.assertEqual(rec_unbound["entry_action"]["reason"], "tool_not_bound")

                rec_adopt = v62_catalog.query(
                    s.conn,
                    s.run_id,
                    s.brief(s.lead),
                    {"kind": "recipe", "reference": "grid-reusable@1"},
                    can_instantiate_recipe=True,
                    available_tools={v6_recipes.INSTANTIATE},
                )
                self.assertEqual(rec_adopt["kind"], "recipe")
                self.assertEqual(rec_adopt["entry_action"]["action"], "preview_then_adopt")
                self.assertTrue(rec_adopt["entry_action"]["callable"])
                self.assertTrue(rec_adopt["entry_action"]["preview_only"])
                self.assertTrue(rec_adopt["executable_workflow"])

                # 3b) Bound preview_only projection (insufficient provider closure equivalence):
                # callable=True, preview_only=True, action="preview_only", executable_workflow=False!
                rec_prev = catalog_index._annotate_row_views_and_workflow(
                    {
                        "kind": "recipe",
                        "reference": "grid-preview-only@1",
                        "status": "preview_only",
                        "title": "Fixture grid preview-only workflow",
                        "steps": [{"slot": "baseline", "capability": shipped.GRID}],
                    },
                    "run",
                    can_instantiate_recipe=True,
                    available_tools=frozenset({v6_recipes.INSTANTIATE}),
                    modern=True,
                )
                self.assertEqual(rec_prev["kind"], "recipe")
                self.assertEqual(rec_prev["entry_action"]["action"], "preview_only")
                self.assertTrue(rec_prev["entry_action"]["callable"])
                self.assertTrue(rec_prev["entry_action"]["preview_only"])
                self.assertFalse(rec_prev["executable_workflow"])
                self.assertFalse(rec_prev["execution_granted"])

                # 4) Declining reuse: Lead runs an independent gx_python_transform without adopting either recipe or giving a skip reason
                xform = s.call(
                    s.lead,
                    "gx_python_transform",
                    {
                        "inputs": [s.materials[0]],
                        "output_filename": "mean_x.json",
                        "code": (
                            "import json\n"
                            "doc = json.loads(open(INPUTS[0]['path']).read())\n"
                            "xs = [c['x'] for c in doc['candidates']]\n"
                            "open(OUTPUT_PATH, 'w').write(json.dumps({'n': len(xs), 'mean_x': sum(xs)/len(xs)}))\n"
                        ),
                    },
                    "decline-reuse-transform",
                )
                self.assertTrue(xform["artifact_ref"].startswith("gxa_"))
                out_doc = ArtifactService(s.conn).read_json(xform["artifact_ref"])
                self.assertEqual(out_doc, {"n": 2, "mean_x": 3.5})


if __name__ == "__main__":
    unittest.main()
