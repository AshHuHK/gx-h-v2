"""Track 1 Item 7B tests:
1. RFpeptides bare capability routing under DEFAULT flags (`enable_formal_version_routing=false`):
   - Both @1 and @2 authorized and @2 available on a new run -> auto-selects @2 (`verified_default_route`)
   - Explicit @1 pin -> stays @1 (`explicit_pin`)
   - Historical replay (prior @1 bound or `historical_replay=True`) -> preserves original rules / @1
   - Missing authorization (neither authorized -> `outside_scope`, only @1 -> @1, @2 disabled/banned/unavailable -> @1)
   - Other families under default flags (stage1-filter, target-prep, glycosidase-activity-review) follow original rules
2. New playbook `org.gx.knowledge.macrocycle-design-playbook/2.2.0`:
   - Verified via formal `gx_query_catalog` on a live new GX run: ranks #1 in workflow/playbook queries
   - Actual text & workflow card read by a new run point to `rfpeptides-macrocycle-design@2` (zero `@1` signpost)
   - Live `gx_decide_revision` dispatch on a new run under default flags routes bare `rfpeptides-macrocycle-design` -> `@2`
     with persisted deterministic routing receipt, while explicit `@1` stays `@1`
3. Immutability of ALL baseline installed plugin packages + `bin/gx-p0 plugin verify` + 0 `.pyc` under plugins.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from unittest.mock import patch

from acceptance.v622.test_close import SurveyedStudy
from gx_core import contracts
from gx_core.capabilities import environments
from gx_core.domain import clock
from gx_core.p0 import (
    atomic_select,
    capability_views,
    catalog_index,
    pi_method_scope,
    schema as p0_schema,
    upgrade_flags,
    version_routing,
)
from gx_core.persistence import store
from gx_core.plugins.catalog import Catalog, package_digest
from tests.frozen_method_fixture import frozen_options

ROOT = Path(__file__).resolve().parents[2]
GX_H = ROOT / "gx-h"
EXPECTED_CONTRACT_DIGEST = "67e45fda1fe869ed9e1b128e4849896ff6536069503b7b44e228059816811450"

SIMPLE_TARGET_CIF = """\
data_9HGD_mini
loop_
_atom_site.group_PDB
_atom_site.id
_atom_site.label_comp_id
_atom_site.auth_asym_id
_atom_site.auth_seq_id
_atom_site.Cartn_x
_atom_site.Cartn_y
_atom_site.Cartn_z
ATOM 1 MET A 1 0.0 0.0 0.0
ATOM 2 ALA A 2 1.5 0.0 0.0
ATOM 3 GLY A 3 3.0 0.0 0.0
ATOM 4 SER A 4 4.5 0.0 0.0
ATOM 5 THR A 5 6.0 0.0 0.0
ATOM 6 VAL A 6 7.5 0.0 0.0
#
"""


def _register_test_envs(conn: sqlite3.Connection) -> None:
    for eid in ("control-plane-python", "gx-rfpeptides", "ligandmpnn", "gx-rfd4-proteina"):
        environments.register(
            conn,
            {
                "env_id": eid,
                "kind": "SYSTEM_BINARY",
                "python_executable": sys.executable,
                "requirements": {},
            },
            actor="track1-7b-ut",
        )


def _open_standalone_db(path: Path) -> sqlite3.Connection:
    conn = store.connect(path)
    store.migrate(conn)
    p0_schema.install(conn)
    return conn


def _seed_run(tx: sqlite3.Connection, run_id: str, inputs_doc: dict | None = None, status: str = "ACTIVE") -> None:
    now = clock.now_iso()
    tx.execute(
        "INSERT INTO runs(run_id, project_ref, objective, status, workflow_id, workflow_version, inputs_json, created_at, updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        (
            run_id,
            "proj_track1_7b",
            "Track 1 7B routing test",
            status,
            "gx.v6.instance",
            "1",
            json.dumps(inputs_doc if inputs_doc is not None else {"inputs": {}}),
            now,
            now,
        ),
    )


class TestTrack1RfpeptidesAndPlaybook(unittest.TestCase):
    def test_01_default_flags_rfpeptides_routing_and_other_families_preserved(self) -> None:
        # Confirm default site flag is OFF (no formal_version_routing override needed!)
        self.assertFalse(upgrade_flags.formal_version_routing())

        both_rfp = {"rfpeptides-macrocycle-design@1", "rfpeptides-macrocycle-design@2"}
        scope_both = {
            "enabled": set(both_rfp),
            "selectable": {},
            "disabled": set(),
            "is_banned": lambda c: False,
        }
        # 1a. New run bare call with both @1 and @2 authorized and @2 available -> auto-selects @2
        res, choices, refusal, receipt = version_routing.resolve_with_receipt(
            "rfpeptides-macrocycle-design",
            scope_both,
        )
        self.assertEqual(res, "rfpeptides-macrocycle-design@2")
        self.assertEqual(choices, [])
        self.assertIsNone(refusal)
        self.assertEqual(receipt["requested_capability"], "rfpeptides-macrocycle-design")
        self.assertEqual(receipt["resolved_capability"], "rfpeptides-macrocycle-design@2")
        self.assertEqual(receipt["resolution_source"], "verified_default_route")

        # 1b. Explicit @1 pin stays @1
        res_pin, _, refusal_pin, rec_pin = version_routing.resolve_with_receipt(
            "rfpeptides-macrocycle-design@1",
            scope_both,
        )
        self.assertEqual(res_pin, "rfpeptides-macrocycle-design@1")
        self.assertIsNone(refusal_pin)
        self.assertEqual(rec_pin["resolution_source"], "explicit_pin")

        # 1c. Historical replay with prior @1 bound stays @1; historical replay without prior stays selection_required
        with tempfile.TemporaryDirectory(prefix="gx-t1-7b-hist-") as td:
            conn = _open_standalone_db(Path(td) / "gx.db")
            try:
                now = clock.now_iso()
                with store.transaction(conn, transaction_owner="t1_7b", operation="seed", run_id="gxr_hist_v1") as tx:
                    _seed_run(tx, "gxr_hist_v1", {"inputs": {"historical_replay": True}})
                    tx.execute(
                        "INSERT INTO v6_goals(run_id, goal_version, goal, status, capabilities_json, materials_json, limits_json) "
                        "VALUES(?,?,?,?,?,?,?)",
                        ("gxr_hist_v1", 1, "Historical replay", "OPEN", "{}", "[]", "{}"),
                    )
                    tx.execute(
                        "INSERT INTO artifacts(artifact_ref, run_id, namespace, rel_path, kind, sha256, bytes, published, created_at) "
                        "VALUES(?,?,?,?,?,?,?,?,?)",
                        ("dec_hist_0", "gxr_hist_v1", "gxr_hist_v1/test", "dec_hist_0.json", "research_decision", "0" * 64, 2, 1, now),
                    )
                    tx.execute(
                        "INSERT INTO v6_graph_versions(run_id, version, sha256, parent_sha, graph_json, decision_ref) "
                        "VALUES(?,?,?,?,?,?)",
                        ("gxr_hist_v1", 1, "1" * 64, None, "{}", "dec_hist_0"),
                    )
                    tx.execute(
                        "INSERT INTO v6_branches(branch_id, run_id, decision_ref, spec_json) VALUES(?,?,?,?)",
                        ("branch_h1", "gxr_hist_v1", "dec_hist_0", json.dumps({"op": "open_branch", "budget_limits": {}})),
                    )
                    tx.execute(
                        "INSERT INTO v6_nodes(node_id, run_id, branch_id, version, decision_ref, spec_json, operation_key) "
                        "VALUES(?,?,?,?,?,?,?)",
                        (
                            "node_prior_v1",
                            "gxr_hist_v1",
                            "branch_h1",
                            1,
                            "dec_hist_0",
                            json.dumps({"op": "add_node", "capability": "rfpeptides-macrocycle-design@1"}),
                            "op_prior_v1",
                        ),
                    )
                    _seed_run(tx, "gxr_hist_unbound", {"inputs": {"historical_replay": True}})

                res_h, _, refusal_h, rec_h = version_routing.resolve_with_receipt(
                    "rfpeptides-macrocycle-design",
                    scope_both,
                    conn=conn,
                    run_id="gxr_hist_v1",
                )
                self.assertEqual(res_h, "rfpeptides-macrocycle-design@1")
                self.assertIsNone(refusal_h)
                self.assertEqual(rec_h["resolution_source"], "historical_replay_pin")

                res_hu, choices_hu, refusal_hu, rec_hu = version_routing.resolve_with_receipt(
                    "rfpeptides-macrocycle-design",
                    scope_both,
                    conn=conn,
                    run_id="gxr_hist_unbound",
                )
                self.assertIsNone(res_hu)
                self.assertEqual(refusal_hu, "selection_required")
                self.assertEqual(choices_hu, ["rfpeptides-macrocycle-design@1", "rfpeptides-macrocycle-design@2"])
                self.assertIsNone(rec_hu)
            finally:
                conn.close()

        # 1d. Missing authorization / @2 unavailable / disabled / banned
        scope_none = {"enabled": set(), "selectable": {}, "disabled": set(), "is_banned": lambda c: False}
        self.assertEqual(
            version_routing.resolve_with_receipt("rfpeptides-macrocycle-design", scope_none)[:3],
            (None, [], "outside_scope"),
        )
        scope_only_v1 = {
            "enabled": {"rfpeptides-macrocycle-design@1"},
            "selectable": {},
            "disabled": set(),
            "is_banned": lambda c: False,
        }
        res_v1_only, _, _, rec_v1_only = version_routing.resolve_with_receipt(
            "rfpeptides-macrocycle-design", scope_only_v1
        )
        self.assertEqual(res_v1_only, "rfpeptides-macrocycle-design@1")
        self.assertEqual(rec_v1_only["resolution_source"], "single_authorized_version")

        scope_v2_unavail = {
            "enabled": set(both_rfp),
            "selectable": {},
            "disabled": set(),
            "unavailable": {"rfpeptides-macrocycle-design@2"},
            "is_banned": lambda c: False,
        }
        res_unavail, _, _, rec_unavail = version_routing.resolve_with_receipt(
            "rfpeptides-macrocycle-design", scope_v2_unavail
        )
        self.assertEqual(res_unavail, "rfpeptides-macrocycle-design@1")
        self.assertEqual(rec_unavail["resolution_source"], "single_authorized_version")

        scope_v2_disabled = {
            "enabled": set(both_rfp),
            "selectable": {},
            "disabled": {"rfpeptides-macrocycle-design@2"},
            "is_banned": lambda c: False,
        }
        res_dis, _, _, _ = version_routing.resolve_with_receipt("rfpeptides-macrocycle-design", scope_v2_disabled)
        self.assertEqual(res_dis, "rfpeptides-macrocycle-design@1")

        # 1e. Before retirement, each family had multiple site choices in this Run.
        # Reopen its saved grant without inventing a prior node that chose a version.
        groups = {
            "macrocycle_design": [
                "macrocycle-stage1-filter@4", "macrocycle-stage1-filter@6", "macrocycle-stage1-filter@7",
                "macrocycle-boltzgen-generate@3", "macrocycle-boltzgen-generate@4",
            ],
            "enzyme_activity": ["glycosidase-activity-review@2", "glycosidase-activity-review@3"],
        }
        methods = sorted(ref for refs in groups.values() for ref in refs)
        frozen = capability_views.freeze_scope({"capability_collections": [], "capability_options": frozen_options(*methods)})
        rid = "gxr_original_site_choices"
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "gx.db"
            with closing(_open_standalone_db(db)) as conn:
                with store.transaction(conn, transaction_owner="t1_7b", operation="seed", run_id=rid) as tx:
                    _seed_run(tx, rid, {"inputs": {
                        "method_scope": frozen,
                        "method_scope_policy": pi_method_scope.POLICY_WORKING_PLAN,
                        "pi_method_groups": {**groups, "*": methods},
                    }})
                    tx.execute(
                        "INSERT INTO v6_goals(run_id, goal_version, goal, status, capabilities_json, materials_json, limits_json) "
                        "VALUES(?,1,'Saved grant','OPEN','{}','[]','{}')", (rid,))
            with closing(store.open_store(db)) as conn:
                goal = conn.execute("SELECT * FROM v6_goals WHERE run_id=?", (rid,)).fetchone()
                scope = atomic_select.authorized_scope(conn, rid, goal, scope="run")
                self.assertEqual(set(scope["selectable"]), set(methods))
                for family in sorted({ref.split("@")[0] for ref in methods}):
                    with self.subTest(family=family):
                        res, choices, refusal, _ = version_routing.resolve_with_receipt(family, scope, conn=conn, run_id=rid)
                        self.assertIsNone(res)
                        self.assertEqual(refusal, "selection_required")
                        self.assertEqual(set(choices), {ref for ref in methods if ref.startswith(family + "@")})

    def test_site_defaults_use_named_groups_and_preserve_legacy_grants(self) -> None:
        family = "macrocycle-stage1-filter"
        first, second = methods = [f"{family}@4", f"{family}@6"]
        grant = capability_views.freeze_scope({"capability_collections": [], "capability_options": frozen_options(*methods)})
        cases = (
            ("saved_named_group", {"macrocycle_design": [first], "*": methods}, first),
            ("private_grants_only", {"*": methods}, None),
            ("legacy_no_groups", None, second),
        )
        with tempfile.TemporaryDirectory() as td, closing(_open_standalone_db(Path(td) / "gx.db")) as conn:
            for rid, groups, expected in cases:
                with self.subTest(rid=rid):
                    inputs = {"method_scope": grant, "method_scope_policy": pi_method_scope.POLICY_WORKING_PLAN}
                    if groups is not None:
                        inputs["pi_method_groups"] = groups
                    with store.transaction(conn, transaction_owner="track1", operation="seed", run_id=rid) as tx:
                        _seed_run(tx, rid, {"inputs": inputs})
                        tx.execute(
                            "INSERT INTO v6_goals(run_id, goal_version, goal, status, capabilities_json, materials_json, limits_json) "
                            "VALUES(?,1,'Saved grant','OPEN','{}','[]','{}')", (rid,))
                    goal = conn.execute("SELECT * FROM v6_goals WHERE run_id=?", (rid,)).fetchone()
                    scope = atomic_select.authorized_scope(conn, rid, goal, scope="run")
                    self.assertEqual(set(scope["selectable"]), set(methods))
                    with patch.object(atomic_select, "_site_access_default_versions", return_value={family: {second}}):
                        selected, choices, refusal, receipt = version_routing.resolve_with_receipt(family, scope, conn=conn, run_id=rid)
                    self.assertEqual(selected, expected)
                    if expected is None:
                        self.assertEqual((set(choices), refusal, receipt), (set(methods), "selection_required", None))
                    else:
                        self.assertEqual((choices, refusal, receipt["resolution_source"]), ([], None, "site_unique_default"))

    def test_02_live_new_run_catalog_reads_playbook_2_2_0_and_dispatch_routes_rfpeptides_v2(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gx-t1-7b-live-") as td:
            work = Path(td)
            cif = work / "target.cif"
            cif.write_text(SIMPLE_TARGET_CIF, encoding="utf-8")
            tspec = work / "target_spec.json"
            tspec.write_text(
                json.dumps(
                    {
                        "schema": "gx.target_spec/2",
                        "target_id": "9HGD_TEST",
                        "screening": {"decision": "permitted", "reason": "Offline Track 1 7B check"},
                        "entities": [{"chain": "A", "role": "receptor", "sequence": "MAGSTV"}],
                        "design_constraints": {
                            "chemistry": "head_to_tail_amide",
                            "fixed_receptor": True,
                            "length_min": 8,
                            "length_max": 12,
                        },
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
            cfg = work / "grant.json"
            cfg.write_text(
                json.dumps(
                    {
                        "capability_options": frozen_options(
                            "rfpeptides-macrocycle-design@1",
                            "rfpeptides-macrocycle-design@2",
                        ),
                        "research_effort": "deep",
                        "input_files": [
                            {"path": str(cif), "role": "structure"},
                            {"path": str(tspec), "role": "target_spec"},
                        ],
                        "budget_profile": "oauth_research",
                        "run_budget": {
                            "api_calls": 40,
                            "tokens": 120000,
                            "worker_tasks": 40,
                            "cpu_seconds": 12000,
                            "job_submissions": 15,
                            "gpu_jobs": 4,
                            "gpu_minutes": 40,
                            "wall_hours": 4,
                        },
                        "workspace_budget": {
                            "api_calls": 80,
                            "tokens": 240000,
                            "worker_tasks": 80,
                            "cpu_seconds": 24000,
                            "job_submissions": 30,
                            "gpu_jobs": 8,
                            "gpu_minutes": 80,
                            "wall_hours": 8,
                        },
                        "turn_token_budget": 1000,
                    }
                ),
                encoding="utf-8",
            )
            proc = subprocess.run(
                [
                    sys.executable, "-B", str(ROOT / "bin/gx-p0"), "research",
                    "--state", str(work / "state"),
                    "--run-key", "t1-7b-live-rfp-playbook",
                    "--goal", "Design cyclic macrocycle binders against 9HGD using RFpeptides",
                    "--goal-config", str(cfg),
                    "--timeout", "0.001",
                ],
                env={**os.environ, "GX_CODEX_OFFLINE": "1"},
                capture_output=True,
                text=True,
                timeout=45,
            )
            self.assertEqual(proc.returncode, 75, proc.stdout + proc.stderr)
            with SurveyedStudy(work, reopen=True) as study:
                study.next_actor("run")
                _register_test_envs(study.conn)
                self.assertFalse(upgrade_flags.formal_version_routing(study.conn, study.run_id))

                # 2a. Query formal catalog via Lead tool: playbook 2.2.0 ranks #1 and text points to rfpeptides@2
                wf_list = study.call(
                    study.lead,
                    "gx_query_catalog",
                    {"kind": "skill", "query": "macrocycle-design-playbook"},
                    "t1-7b-cat-list",
                )
                items = wf_list["items"]
                self.assertTrue(items, "Expected macrocycle-design-playbook results")
                self.assertEqual(items[0]["reference"], "macrocycle-design-playbook@2.2.0")
                self.assertEqual(items[0]["selection_weight"], 98)

                all_list = study.call(
                    study.lead,
                    "gx_query_catalog",
                    {"kind": "all", "query": "macrocycle-design-playbook"},
                    "t1-7b-cat-all",
                )
                self.assertEqual(all_list["items"][0]["reference"], "macrocycle-design-playbook@2.2.0")

                pb_detail = study.call(
                    study.lead,
                    "gx_query_catalog",
                    {"kind": "skill", "reference": "macrocycle-design-playbook@2.2.0"},
                    "t1-7b-cat-detail",
                )
                spec_blob = json.dumps(pb_detail, ensure_ascii=False)
                self.assertIn("rfpeptides-macrocycle-design@2", spec_blob)
                self.assertNotIn("rfpeptides-macrocycle-design@1", spec_blob)
                wf_by_id = {w["id"]: w for w in pb_detail["workflow_card"]["workflows"]}
                self.assertEqual(wf_by_id["wf-macrocycle-rfpeptides"]["generator"], "rfpeptides-macrocycle-design@2")

                # 2b. Verify formal dispatch via gx_decide_revision under DEFAULT flags!
                brief = study.brief(study.lead)
                struct_ref = next(m["artifact_ref"] for m in brief["materials"] if m["role"] == "structure")
                tspec_ref = next(m["artifact_ref"] for m in brief["materials"] if m["role"] == "target_spec")
                # Mark target_spec artifact provenance as governed (simulating completed macrocycle-target-prep@4)
                with store.transaction(
                    study.conn, transaction_owner="t1_7b", operation="mark_governed", run_id=study.run_id
                ) as tx:
                    row = tx.execute(
                        "SELECT provenance_json FROM artifacts WHERE artifact_ref=?", (tspec_ref,)
                    ).fetchone()
                    prov = json.loads(row[0] or "{}")
                    prov["capability"] = "macrocycle-target-prep@4"
                    prov["capability_id"] = "macrocycle-target-prep"
                    prov["capability_version"] = "macrocycle-target-prep@4"
                    tx.execute(
                        "UPDATE artifacts SET provenance_json=? WHERE artifact_ref=?",
                        (json.dumps(prov), tspec_ref),
                    )

                params = {
                    "num_designs": 2,
                    "length_min": 8,
                    "length_max": 12,
                    "diffuser_t": 20,
                    "seed": 42,
                    "forbidden_clearance_angstrom": -1.0,
                }
                # Bare call -> routes to @2 while explicit @1 pin in the same decision stays @1 (even with flag OFF!)
                res_both = study.call(
                    study.lead,
                    "gx_decide_revision",
                    {
                        "decision": {
                            "rationale": "Dispatch bare rfpeptides-macrocycle-design and explicit @1 pin under default flags",
                            "evidence_refs": [struct_ref, tspec_ref],
                            "ops": [
                                {
                                    "op": "add_node",
                                    "capability": "rfpeptides-macrocycle-design",
                                    "inputs": [struct_ref, tspec_ref],
                                    "parameters": params,
                                    "question": "Generate cyclic macrocycle backbones for 9HGD",
                                },
                                {
                                    "op": "add_node",
                                    "capability": "rfpeptides-macrocycle-design@1",
                                    "inputs": [struct_ref, tspec_ref],
                                    "parameters": {**params, "seed": 43},
                                    "question": "Baseline comparison with explicit rfpeptides@1",
                                },
                            ],
                        }
                    },
                    "t1-7b-bare-and-pin-rfp",
                )
                self.assertEqual(len(res_both["dispatches"]), 2)
                bare_disp, pin_disp = res_both["dispatches"]
                self.assertEqual(bare_disp["routing_receipt"]["resolved_capability"], "rfpeptides-macrocycle-design@2")

                rr_bare = res_both["routing_receipts"][0]
                self.assertEqual(rr_bare["node_id"], bare_disp["node_id"])
                self.assertEqual(rr_bare["requested_capability"], "rfpeptides-macrocycle-design")
                self.assertEqual(rr_bare["resolved_capability"], "rfpeptides-macrocycle-design@2")
                self.assertEqual(rr_bare["resolution_source"], "verified_default_route")

                node_row = study.conn.execute(
                    "SELECT spec_json FROM v6_nodes WHERE node_id=?", (bare_disp["node_id"],)
                ).fetchone()
                self.assertEqual(json.loads(node_row[0])["capability"], "rfpeptides-macrocycle-design@2")
                db_bare = version_routing.routing_receipt_for_node(study.conn, bare_disp["node_id"])
                self.assertIsNotNone(db_bare)
                self.assertEqual(db_bare["resolved_capability"], "rfpeptides-macrocycle-design@2")

                pin_row = study.conn.execute(
                    "SELECT spec_json FROM v6_nodes WHERE node_id=?", (pin_disp["node_id"],)
                ).fetchone()
                self.assertEqual(json.loads(pin_row[0])["capability"], "rfpeptides-macrocycle-design@1")
                resolved_caps = [
                    item["spec"]["capability"]
                    for item in res_both["resolved_ops"]
                    if item["spec"]["op"] == "add_node"
                ]
                self.assertEqual(resolved_caps, ["rfpeptides-macrocycle-design@2", "rfpeptides-macrocycle-design@1"])

    def test_03_all_published_packages_verified_immutable_and_zero_plugin_pyc(self) -> None:
        self.assertEqual(contracts.contract_digest()["__combined__"], EXPECTED_CONTRACT_DIGEST)

        # Every plugin declared in workflow_packages.json verifies cleanly against its pinned SHA-256
        install_root = GX_H / "plugins" / "installed"
        catalog_path = GX_H / "config" / "workflow_packages.json"
        doc = json.loads(catalog_path.read_text(encoding="utf-8"))
        cat = Catalog(install_root, catalog_path)
        verified_by_path: dict[str, str] = {}
        for row in doc["plugins"]:
            pid, ver = row["path"].split("/", 1)
            pkg = cat.verified((pid, ver))
            self.assertEqual(pkg.pin.digest, row["sha256"])
            verified_by_path[row["path"]] = pkg.pin.digest

        # Confirm key historical packages byte-identical + 2.2.0 registered
        self.assertEqual(
            verified_by_path["org.gx.knowledge.macrocycle-design-playbook/2.0.0"],
            "3c1eaf4712a57dbd82af81c5347b26c05bc87f7900abae2deaf3933f4bccb259",
        )
        self.assertEqual(
            verified_by_path["org.gx.knowledge.macrocycle-design-playbook/2.1.0"],
            "f7dcc07abf17b98b6ddb7bf178531cb21c4fde68c33ccadcc0f659c37490960b",
        )
        self.assertEqual(
            verified_by_path["org.gx.knowledge.macrocycle-design-playbook/2.2.0"],
            package_digest(install_root / "org.gx.knowledge.macrocycle-design-playbook/2.2.0"),
        )

        # Catalog snapshot has zero unavailable plugins
        snap = catalog_index._snapshot()
        self.assertEqual(snap.unavailable, (), f"Unavailable plugins: {snap.unavailable}")
        skills = {s["reference"]: s for s in snap.skills}
        self.assertIn("macrocycle-design-playbook@2.2.0", skills)
        self.assertGreater(
            skills["macrocycle-design-playbook@2.2.0"]["selection_weight"],
            skills["macrocycle-design-playbook@2.1.0"]["selection_weight"],
        )

        # Zero .pyc files anywhere under plugins/installed/
        pyc_files = list((GX_H / "plugins" / "installed").rglob("*.pyc"))
        self.assertEqual(pyc_files, [], f"Found stray .pyc in plugins/installed/: {pyc_files}")

        # Archived RFpeptides packages remain byte-immutable on disk via include_archived=True
        arch_cat = Catalog(install_root, catalog_path, include_archived=True)
        for arch_key in (("org.gx.macrocycle-rfpeptides", "1.0.0"), ("org.gx.macrocycle-rfpeptides", "1.1.0")):
            arch_pkg = arch_cat.verified(arch_key)
            self.assertEqual(arch_pkg.pin.digest, package_digest(install_root / arch_key[0] / arch_key[1]))

        # CLI `bin/gx-p0 plugin verify` passes on active published playbooks and active rfpeptides@1.2.0
        for pkg_ref in (
            "org.gx.knowledge.macrocycle-design-playbook@2.1.0",
            "org.gx.knowledge.macrocycle-design-playbook@2.2.0",
            "org.gx.macrocycle-rfpeptides@1.2.0",
        ):
            proc = subprocess.run(
                [sys.executable, "-B", str(ROOT / "bin/gx-p0"), "plugin", "verify", pkg_ref],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main()
