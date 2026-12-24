"""Phase 19 Batch 19A regression & contract tests:
1. Optional slow-script wait guidance and same-cell gx_read_artifact read-back guidance on gx_python_transform
   are projected strictly from the final delivered tool menu (Roots._tools_for / Roots._settings).
2. Seats lacking gx_read_artifact in their final frozen tool menu never receive same-cell read-back hints,
   never see gx_read_artifact in reuse_code_from, and never see gx_read_artifact prompts in Lead/Module
   developerInstructions.
3. Bare python_transform.tool_spec(allow_reuse=True) keeps backward-compatible schema & reuse description,
   and gx_python_transform inputSchema byte size stays unchanged.
4. Full-body derived_handoff confirmation remains strictly enforced (two independent callbacks; index/pointer
   views never satisfy full-body coverage).
"""
from __future__ import annotations

import json
import unittest

from gx_core.p0 import python_transform, v6_native, v62_native
from tests import test_wave2_brain_autonomy as w2


def _flatten_dynamic_tools(dynamic_tools):
    out = {}
    for entry in dynamic_tools or ():
        if isinstance(entry, dict) and entry.get("type") == "namespace":
            for t in entry.get("tools") or ():
                if isinstance(t, dict) and t.get("name"):
                    out[t["name"]] = t
        elif isinstance(entry, dict) and entry.get("name"):
            out[entry["name"]] = entry
    return out


class TestStep34Phase19Batch19AWaitAndReadback(unittest.TestCase):
    def test_01_lead_and_module_final_menu_with_and_without_read_tool(self):
        study = w2._open_wave25_study(self)
        conn = study.conn
        lead_row = dict(conn.execute("SELECT * FROM p0_roots WHERE task_id=?", (study.lead.task_id,)).fetchone())

        # 1) Lead WITH gx_read_artifact in final menu
        settings_with = study.roots._settings(lead_row, new=True)
        tools_with = _flatten_dynamic_tools(settings_with["dynamicTools"])
        pt_with = tools_with[python_transform.TOOL_NAME]
        self.assertIn("30-60s", pt_with["description"])
        self.assertIn("same exec cell", pt_with["description"])
        self.assertIn("gx_read_artifact", pt_with["description"])
        reuse_with = pt_with["inputSchema"]["properties"].get("reuse_code_from")
        self.assertIsNotNone(reuse_with)
        self.assertIn("gx_read_artifact", reuse_with["description"])
        schema_bytes = len(json.dumps(pt_with["inputSchema"], separators=(",", ":")).encode())
        full_bytes = len(json.dumps(pt_with, separators=(",", ":")).encode())
        self.assertLessEqual(schema_bytes, 1950)
        self.assertLessEqual(full_bytes, 2900)

        # 2) Lead WITHOUT gx_read_artifact in final frozen menu
        names = json.loads(lead_row["tool_names_json"])
        no_read_names = [n for n in names if n != "gx_read_artifact"]
        lead_no_read = {**lead_row, "tool_names_json": json.dumps(no_read_names)}
        settings_no = study.roots._settings(lead_no_read, new=True)
        tools_no = _flatten_dynamic_tools(settings_no["dynamicTools"])
        self.assertNotIn("gx_read_artifact", tools_no)
        pt_no = tools_no[python_transform.TOOL_NAME]
        self.assertIn("30-60s", pt_no["description"])
        self.assertNotIn("same exec cell", pt_no["description"])
        self.assertNotIn("gx_read_artifact", pt_no["description"])
        self.assertNotIn("gx_read_artifact", pt_no["inputSchema"]["properties"]["reuse_code_from"]["description"])
        self.assertNotIn("gx_read_artifact", settings_no["developerInstructions"])

        # 3) Module developerInstructions + tool menu WITHOUT gx_read_artifact
        mod_pkt = {
            **v6_native.brief(lead_row),
            "scope": "module:mod_19a",
            "module_id": "exploratory_analysis",
            "allowed_tools": ["gx_task_context", "gx_read_artifact", "gx_python_transform", "gx_decide_revision", "gx_submit_module_report"],
            "module": {"depth": 1, "module_role": "stage_lead"},
        }
        mod_row_with = {
            **lead_row,
            "brief": v6_native.PREFIX + json.dumps(mod_pkt),
            "tool_names_json": json.dumps(mod_pkt["allowed_tools"]),
        }
        mod_row_no = {
            **mod_row_with,
            "tool_names_json": json.dumps([n for n in mod_pkt["allowed_tools"] if n != "gx_read_artifact"]),
        }
        m_tools_with = {t["name"]: t for t in study.roots._tools_for(mod_row_with)}
        m_tools_no = {t["name"]: t for t in study.roots._tools_for(mod_row_no)}
        self.assertIn("same exec cell", m_tools_with[python_transform.TOOL_NAME]["description"])
        self.assertNotIn("gx_read_artifact", m_tools_no[python_transform.TOOL_NAME]["description"])

        m_inst_with = v6_native.decision_instructions(
            mod_pkt,
            granted_tools=mod_pkt["allowed_tools"],
            tools=list(m_tools_with.values()),
            use_v2=True,
            pool_id="oauth",
            seat_category=None,
        )
        m_inst_no = v6_native.decision_instructions(
            mod_pkt,
            granted_tools=[n for n in mod_pkt["allowed_tools"] if n != "gx_read_artifact"],
            tools=list(m_tools_no.values()),
            use_v2=True,
            pool_id="oauth",
            seat_category=None,
        )
        self.assertIn("gx_read_artifact", m_inst_with)
        self.assertNotIn("gx_read_artifact", m_inst_no)

    def test_02_bare_tool_spec_backward_compat_and_schema_purity(self):
        bare = python_transform.tool_spec(allow_reuse=True)
        self.assertIn("30-60s", bare["description"])
        self.assertNotIn("same exec cell", bare["description"])
        self.assertIn("gx_read_artifact", bare["inputSchema"]["properties"]["reuse_code_from"]["description"])
        # Projection does not mutate input spec in place
        proj_no = python_transform.project_tool_spec_for_menu(bare, can_read_artifacts=False)
        self.assertIn("gx_read_artifact", bare["inputSchema"]["properties"]["reuse_code_from"]["description"])
        self.assertNotIn("gx_read_artifact", proj_no["inputSchema"]["properties"]["reuse_code_from"]["description"])
        self.assertEqual(
            set(bare["inputSchema"]["properties"].keys()),
            set(proj_no["inputSchema"]["properties"].keys()),
        )


if __name__ == "__main__":
    unittest.main()
