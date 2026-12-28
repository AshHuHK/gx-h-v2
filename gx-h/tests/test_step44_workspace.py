"""Phase 24 Batch 1 regression & acceptance tests: unrestricted isolated workstation, shared Run/plugin
object workspace, non-terminating gx run steps, universal untyped object discovery, H0/B, and rigor red lines."""
from __future__ import annotations

import http.server
import json
import os
from pathlib import Path
import socketserver
import tempfile
import threading
import unittest
from unittest.mock import patch

from gx_core.artifacts import ArtifactService
from gx_core.artifacts.service import authorized_object_type_records
from gx_core.domain import clock
from gx_core.errors import SchemaInvalid, ScopeDenied
from gx_core.p0 import (
    object_discovery,
    profiles,
    response_attribution,
    schema as p0_schema,
    v62_sources,
    v6_decisions,
    v6_goal,
    v6_jobs,
    v6_native,
    workspace_objects,
    workspace_steps,
    workstation,
)
from gx_core.persistence import store


class _LocalRedirectHandler(http.server.BaseHTTPRequestHandler):
    payload = b"hour,main_kwh,sub_a,sub_b\n1,10,5,3\n2,20,9,9\n"

    def log_message(self, format, *args):  # noqa: A002
        return

    def do_GET(self):
        # Handle proxy-style absolute URLs as well as origin-form paths for simulated Clash proxy!
        path = self.path
        if path.startswith("http://") or path.startswith("https://"):
            from urllib.parse import urlsplit
            path = urlsplit(path).path
        if path == "/redirect":
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{self.server.server_address[1]}/data.csv?token=supersecret99")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/csv")
        self.send_header("Content-Length", str(len(self.payload)))
        self.end_headers()
        self.wfile.write(self.payload)


class Phase24WorkspaceFreedomAndRigorTests(unittest.TestCase):
    def _open_db(self, tmp: Path):
        db_path = tmp / "state" / "gx.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = store.open_store(db_path)
        p0_schema.install(conn)
        return conn

    def _start_workspace_run(self, conn, *, run_key: str, project: str = "proj-p24", capabilities=None, workspace_api: int = 1):
        from argparse import Namespace
        spec = {
            "project": project,
            "mode": "goal",
            "objective": f"Test workspace run {run_key}",
            "workspace_api": workspace_api,
            "workspace": {"objective_scope": "run"},
        }
        if capabilities:
            spec["capabilities"] = list(capabilities)
        snap = v6_goal.start(conn, spec, run_key=run_key, current=None)
        return snap["run_id"]

    def test_01_universal_untyped_object_discovery_and_sibling_slot_fix(self):
        """Untyped published artifacts appear as type_source='undeclared' (malformed & conflicted derived
        still excluded fail-closed); adding object_type to a sibling output slot no longer breaks an
        untyped slot in v6_jobs.validate_node."""
        with tempfile.TemporaryDirectory() as td:
            conn = self._open_db(Path(td))
            try:
                rid = self._start_workspace_run(conn, run_key="p24-untyped-1")
                svc = ArtifactService(conn)
                csv_art = svc.publish_bytes(
                    namespace=f"{rid}/data", rel_path="rows.csv", kind="csv_table",
                    media_type="text/csv", data=b"a,b\n1,2\n", run_id=rid, actor="lead", origin="BACKEND",
                )
                typed_art = svc.publish_bytes(
                    namespace=f"{rid}/data", rel_path="typed.json", kind="json_report",
                    media_type="application/json", data=b'{"x":1}', run_id=rid, actor="lead", origin="BACKEND",
                    provenance={"object_type": "meter.raw_telemetry/1"},
                )
                bad_ot_art = svc.publish_bytes(
                    namespace=f"{rid}/data", rel_path="bad.json", kind="json_report",
                    media_type="application/json", data=b'{"x":2}', run_id=rid, actor="lead", origin="BACKEND",
                    provenance={"object_type": "NOT VALID TYPE!!!"},
                )

                # Default include_untyped=False keeps backward compat; include_untyped=True reveals csv_art!
                strict_recs = authorized_object_type_records(conn, rid, [csv_art.artifact_ref, typed_art.artifact_ref, bad_ot_art.artifact_ref])
                self.assertNotIn(csv_art.artifact_ref, strict_recs)
                self.assertIn(typed_art.artifact_ref, strict_recs)
                self.assertNotIn(bad_ot_art.artifact_ref, strict_recs)

                open_recs = authorized_object_type_records(
                    conn, rid, [csv_art.artifact_ref, typed_art.artifact_ref, bad_ot_art.artifact_ref],
                    include_untyped=True,
                )
                self.assertEqual(
                    open_recs[csv_art.artifact_ref],
                    {"object_type": None, "derived": False, "type_source": "undeclared"},
                )
                self.assertEqual(open_recs[typed_art.artifact_ref]["object_type"], "meter.raw_telemetry/1")
                # Malformed object_type stays excluded fail-closed!
                self.assertNotIn(bad_ot_art.artifact_ref, open_recs)

                # Sibling-slot contamination regression (Codex GXStep44 R01 counterexample)
                # using real signed `gx.method_contract/1` slot declarations!
                from gx_core.capabilities import contract as cap_contract
                producer_manifest = {
                    "capability_id": "prod-cap", "version": "1",
                    "inputs": [],
                    "outputs": [
                        {"name": "rows.csv", "kind": "file:csv_table", "media_type": "text/csv"},
                        {"name": "summary.json", "kind": "file:json_report", "media_type": "application/json"},
                    ],
                    "applicable_domain": {
                        "gx.method_contract/1": {
                            "output_slots": {"summary.json": {"object_type": "stats.summary/1"}},
                        }
                    },
                }
                consumer_manifest = {
                    "capability_id": "cons-cap", "version": "1",
                    "method_card": {},
                    "inputs": [{"role": "table", "required": True}],
                    "entry": {"argv_template": ["{in.table}"]},
                    "outputs": [{"name": "out.json", "kind": "file:json_report", "media_type": "application/json"}],
                    "parameters": {},
                    "applicable_domain": {
                        "gx.method_contract/1": {
                            "input_slots": {"table": {"object_type": "table.rows/1"}},
                        }
                    },
                }
                self.assertEqual(cap_contract.manifest_output_object_types(producer_manifest), {"summary.json": "stats.summary/1"})
                self.assertEqual(cap_contract.manifest_input_object_types(consumer_manifest), {"table": "table.rows/1"})
                spec_untyped = {
                    "op": "add_node", "node": "n2", "branch": "b1", "capability": "cons-cap@1",
                    "inputs": ["n1"], "input_ports": [{"index": 0, "output": "rows.csv"}], "depends_on": ["n1"], "parameters": {},
                }
                spec_incompatible = {
                    "op": "add_node", "node": "n3", "branch": "b1", "capability": "cons-cap@1",
                    "inputs": ["n1"], "input_ports": [{"index": 0, "output": "summary.json"}], "depends_on": ["n1"], "parameters": {},
                }
                with (
                    patch.object(v6_jobs, "authorized_method", return_value=({"manifest": consumer_manifest, "bundle": {}}, None)),
                    patch.object(v6_jobs.registry, "candidate", return_value={"manifest": producer_manifest, "bundle": {}}),
                    patch.object(v6_jobs, "_validate_contract_inputs"),
                    patch.object(v6_jobs.manifest, "effective_parameters", return_value={}),
                ):
                    # 1) Untyped rows.csv alongside typed sibling summary.json MUST pass!
                    v6_jobs.validate_node(conn, rid, spec_untyped, node_ids={"n1": "prod-cap@1"})
                    # 2) Incompatible typed summary.json (stats.summary/1 != table.rows/1) MUST fail!
                    with self.assertRaises(SchemaInvalid) as bad_cm:
                        v6_jobs.validate_node(conn, rid, spec_incompatible, node_ids={"n1": "prod-cap@1"})
                    self.assertEqual((bad_cm.exception.details or {}).get("reason"), "input_contract_mismatch")
            finally:
                conn.close()

    def test_02_h0_telemetry_b_prompt_and_access_config_unlock(self):
        """H0 records previous_claim_ref_state immune to 8-field truncation; B aligns lead guidance
        to direct short checks; access_config(workspace_api=1) unlocks capabilities while keeping host guards."""
        # H0: 12-key gx_stage_claim still records previous_claim_ref_state='explicit'
        args_12 = {
            "statement": "s", "level": "open", "scope": "sc", "criteria": "c",
            "limitations": "l", "rationale": "r", "evidence_refs": ["gxa_1"],
            "previous_claim_ref": "clm_prev_1", "chain_pairs": ["A:B"],
            "hypothesis_refs": ["hyp_1@1"], "prediction": {"target": "x"}, "evidence_check": {"grade": "x"},
        }
        diag = json.loads(response_attribution._diagnostic(
            {"path": "v6_native", "code": "SCHEMA_INVALID", "details": {"reason": "claim_references"}},
            "SCHEMA_INVALID", args_12, tool="gx_stage_claim",
        ))
        self.assertEqual(diag["previous_claim_ref_state"], "explicit")

        diag_none = json.loads(response_attribution._diagnostic(
            {"path": "v6_native", "code": "SUCCESS", "details": {}},
            "SUCCESS", {"statement": "s"}, tool="gx_stage_claim",
        ))
        self.assertEqual(diag_none["previous_claim_ref_state"], "none")

        # B: lead short_consultation_guidance defaults to direct execution and gates gx_open_module on can_open_module
        g_no_open = v6_goal.short_consultation_guidance(use_native_subagent=True, can_open_module=False, role="lead")
        self.assertIn("directly in the current thread", g_no_open)
        self.assertNotIn("gx_open_module", g_no_open)
        g_with_open = v6_goal.short_consultation_guidance(use_native_subagent=True, can_open_module=True, role="lead")
        self.assertIn("gx_open_module", g_with_open)

        # access_config: legacy keeps all locked; workspace_api=1 unlocks capabilities while keeping host guards!
        legacy_cfg = v6_native.access_config(workspace_api=0)
        ws_cfg = v6_native.access_config(workspace_api=1)
        self.assertFalse(legacy_cfg["features.view_image"])
        self.assertTrue(ws_cfg["features.view_image"])
        self.assertTrue(ws_cfg["features.code_mode.enabled"])
        self.assertEqual(ws_cfg["project_doc_max_bytes"], 0)
        self.assertTrue(ws_cfg["features.skip_host_skill_discovery"])
        self.assertFalse(ws_cfg["features.memories"])

    def test_03_workstation_fetch_exec_shared_runs_blind_and_clash_fail_closed(self):
        """End-to-end isolated workstation: Clash-enforced fetch with URL redaction, arbitrary multi-file
        code execution via gx_exec (zero host credential leak), cross-run shared objects, retraction
        propagation across workspace_edges, Clash fail-closed, and strict blind-seat isolation."""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            conn = self._open_db(tmp)
            # Start simulated local proxy/origin HTTP server
            server = socketserver.TCPServer(("127.0.0.1", 0), _LocalRedirectHandler)
            port = server.server_address[1]
            th = threading.Thread(target=server.serve_forever, daemon=True)
            th.start()
            try:
                rid1 = self._start_workspace_run(conn, run_key="p24-run1", project="proj-shared")
                rid2 = self._start_workspace_run(conn, run_key="p24-run2", project="proj-shared")
                rid_other = self._start_workspace_run(conn, run_key="p24-other-proj", project="proj-shared")
                with store.transaction(conn):
                    conn.execute("UPDATE runs SET project_ref=? WHERE run_id=?", ("proj-other", rid_other))

                fake_proxy_env = {
                    "HTTP_PROXY": f"http://127.0.0.1:{port}",
                    "HTTPS_PROXY": f"http://127.0.0.1:{port}",
                    "ALL_PROXY": f"http://127.0.0.1:{port}",
                    "NO_PROXY": "localhost,127.0.0.1,::1",
                    "http_proxy": f"http://127.0.0.1:{port}",
                    "https_proxy": f"http://127.0.0.1:{port}",
                    "all_proxy": f"http://127.0.0.1:{port}",
                    "no_proxy": "localhost,127.0.0.1,::1",
                }
                ws1 = workstation.WorkstationSession(
                    conn, rid1, workstation.workstation_dir_for_run(conn, rid1),
                    actor="lead-1", check_proxy=False,
                )
                try:
                    # 1. Fail-closed when Clash is unavailable (MUST raise ConnectionError, NEVER direct fallback!)
                    with patch.object(profiles, "clash_env", side_effect=ConnectionError("Clash unavailable")):
                        with self.assertRaises(ConnectionError):
                            workstation.fetch_url(
                                conn, rid1, f"http://127.0.0.1:{port}/redirect", root_dir=ws1.root_dir,
                            )

                    # 2. Fetch through proxy with redirect + sensitive token redaction -> auto-sealed HOST_PUT!
                    with patch.object(profiles, "clash_env", return_value=fake_proxy_env):
                        fetched = workstation.fetch_url(
                            conn, rid1, f"http://127.0.0.1:{port}/redirect", root_dir=ws1.root_dir,
                        )
                    self.assertTrue(fetched["artifact_ref"].startswith("gxa_"))
                    self.assertNotIn("supersecret99", fetched["final_url"])
                    self.assertIn("redacted", fetched["final_url"])
                    self.assertTrue(Path(fetched["object_path"]).is_file())

                    # 3. Arbitrary multi-file coding + `import gx` + zero host credential leak in gx_exec!
                    with (
                        patch.dict(os.environ, {"OPENAI_API_KEY": "sk-host-secret-must-not-leak", "KIMI_API_KEY": "kimi-secret"}),
                        patch.object(profiles, "proxy_settings", return_value=fake_proxy_env),
                    ):
                        res = ws1.exec_command(
                            f"""
mkdir -p src out
cat > src/helper.py <<'EOF'
def parse_csv(path):
    rows = [line.strip().split(',') for line in open(path).read().splitlines()[1:] if line.strip()]
    return [{{'hour': int(r[0]), 'main': int(r[1]), 'sub': int(r[2]) + int(r[3])}} for r in rows]
EOF
cat > src/run_prep.py <<'EOF'
import json, os, sys
import gx
from helper import parse_csv
assert 'OPENAI_API_KEY' not in os.environ, 'HOST CREDENTIAL LEAKED!'
assert 'KIMI_API_KEY' not in os.environ, 'HOST CREDENTIAL LEAKED!'
rows = parse_csv(sys.argv[1])
objs = gx.objects()
assert len(objs) >= 1
with open('out/summary.json', 'w') as fh:
    json.dump({{'rows': rows, 'main_total': sum(r['main'] for r in rows), 'sub_total': sum(r['sub'] for r in rows)}}, fh)
print('PREP_OK', len(objs))
EOF
python3 src/run_prep.py {fetched['object_path']}
""",
                            input_refs=[fetched["artifact_ref"]],
                        )
                    self.assertEqual(res["exit_code"], 0, res["stderr"])
                    self.assertIn("PREP_OK", res["stdout"])
                    self.assertEqual(len(res["sealed_outputs"]), 1)
                    summary_ref = res["sealed_outputs"][0]["artifact_ref"]

                    # 4. Run 2 (same project) automatically sees Run 1's objects under runs/<rid1>/objects/
                    # and can resolve/import them; other project CANNOT see Run 1!
                    ws2 = workstation.WorkstationSession(
                        conn, rid2, workstation.workstation_dir_for_run(conn, rid2),
                        actor="lead-2", check_proxy=False,
                    )
                    ws_other = workstation.WorkstationSession(
                        conn, rid_other, workstation.workstation_dir_for_run(conn, rid_other),
                        actor="lead-other", check_proxy=False,
                    )
                    try:
                        cross_path = ws2.root_dir / "runs" / rid1 / "objects" / summary_ref / "summary.json"
                        self.assertTrue(cross_path.is_file())
                        imported_ref, info = workspace_objects.resolve_ref_or_path(
                            conn, rid2, str(cross_path), actor="lead-2", root_dir=ws2.root_dir,
                        )
                        self.assertEqual(info["resolution"], "cross_run_path")
                        # Idempotent re-import returns exact same local ref!
                        imported_ref_2, _ = workspace_objects.resolve_ref_or_path(
                            conn, rid2, f"{rid1}:{summary_ref}", actor="lead-2", root_dir=ws2.root_dir,
                        )
                        self.assertEqual(imported_ref_2, imported_ref)

                        # Different project sees ZERO objects from rid1 and fails closed on import!
                        self.assertFalse((ws_other.root_dir / "runs" / rid1).exists())
                        with self.assertRaises(ScopeDenied):
                            workspace_objects.import_cross_run_ref(conn, rid_other, rid1, summary_ref, actor="lead-other")

                        # 5. Strict Blind Seat Isolation: ZERO other-run visibility, ZERO network fetch, ONLY blind_refs!
                        ws_blind = workstation.WorkstationSession(
                            conn, rid1, workstation.workstation_dir_for_run(conn, rid1, blind=True, seat_tag="audit1"),
                            actor="blind-1", scope="module:blind_audit", blind=True, blind_refs=[fetched["artifact_ref"]],
                            check_proxy=False,
                        )
                        try:
                            self.assertFalse((ws_blind.root_dir / "runs").exists())
                            self.assertTrue((ws_blind.root_dir / "objects" / fetched["artifact_ref"]).is_dir())
                            self.assertFalse((ws_blind.root_dir / "objects" / summary_ref).exists())
                            with self.assertRaises(ScopeDenied) as b_err:
                                workstation.fetch_url(
                                    conn, rid1, f"http://127.0.0.1:{port}/redirect",
                                    root_dir=ws_blind.root_dir, blind=True,
                                )
                            self.assertEqual((b_err.exception.details or {}).get("reason"), "blind_isolation_violation")
                        finally:
                            ws_blind.close()

                        # 6. Retraction propagation across workspace_edges (fetched -> summary -> cross-run import)
                        # while preserving an independent same-SHA copy!
                        raw_bytes = ArtifactService(conn).read_bytes(fetched["artifact_ref"])
                        indep_copy = ArtifactService(conn).publish_bytes(
                            namespace=f"{rid1}/independent", rel_path="indep.csv", kind="fetched_material",
                            media_type="text/csv", data=raw_bytes, run_id=rid1, actor="lead-1", origin="HOST_PUT",
                        )
                        self.assertEqual(indep_copy.sha256, fetched["sha256"])
                        with store.transaction(conn):
                            sid = v62_sources.persist_index(
                                conn, rid1, fetched["artifact_ref"], fetched["sha256"],
                                "data.csv", "text", len(raw_bytes), {},
                                v62_sources.document_index(raw_bytes, "text"),
                            )
                            store.transition(conn, machine="source", subject_id=sid, to_state="RETRACTED", actor="observer")
                        self.assertTrue(v62_sources.instance_retracted(conn, rid1, fetched["artifact_ref"]))
                        self.assertTrue(v62_sources.instance_retracted(conn, rid1, summary_ref))
                        self.assertTrue(v62_sources.instance_retracted(conn, rid2, imported_ref))
                        # Independent same-SHA copy stays NOT retracted!
                        self.assertFalse(v62_sources.instance_retracted(conn, rid1, indep_copy.artifact_ref))
                    finally:
                        ws2.close()
                        ws_other.close()
                finally:
                    ws1.close()
            finally:
                server.shutdown()
                server.server_close()
                conn.close()

    def test_04_non_terminating_workspace_step_real_plugin_and_snapshot_immutability(self):
        """Real installed plugin execution via workspace_steps.submit_step (`meter-telemetry-ingest@3` ->
        `meter-energy-balance@3`) with ZERO fake v6_decisions, snapshot immutability when work/ is edited,
        idempotent op_id replay, and local rerun on parameter change without rerunning upstream!"""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            conn = self._open_db(tmp)
            try:
                # Start a workspace_api=1 Run with NO capabilities pre-listed: open-by-default auto-pins!
                rid = self._start_workspace_run(conn, run_key="p24-real-step-1", project="proj-steps")
                ws = workstation.WorkstationSession(
                    conn, rid, workstation.workstation_dir_for_run(conn, rid),
                    actor="lead-step", check_proxy=False,
                )
                try:
                    # Write raw meter JSON + spec JSON inside work/ (via plain files, no manual registration!)
                    raw_path = ws.work_dir / "out" / "raw.json"
                    raw_path.parent.mkdir(parents=True, exist_ok=True)
                    window = {"start": "2026-01-01T00:00:00Z", "end": "2026-01-01T02:00:00Z"}
                    raw_doc = {
                        "site_id": "site_alpha",
                        "unit": "kWh",
                        "window": window,
                        "expected_channels": ["hvac", "lab"],
                        "reported_loss_kwh": 0.0,
                        "intervals": [
                            {"ts": "2026-01-01T00:00:00Z", "main_kwh": 100.0, "submeters": {"hvac": 60.0, "lab": 38.0}},
                            {"ts": "2026-01-01T01:00:00Z", "main_kwh": 100.0, "submeters": {"hvac": 60.0, "lab": 38.0}},
                        ],
                    }
                    raw_path.write_text(json.dumps(raw_doc), encoding="utf-8")
                    spec_path = ws.work_dir / "out" / "spec.json"
                    spec_path.write_text(json.dumps({
                        "site_id": "site_alpha", "unit": "kWh", "window": window,
                        "expected_channels": ["hvac", "lab"], "tolerance_kwh": 5.0,
                    }), encoding="utf-8")

                    # Submit step 1 via real GX plugin `meter-telemetry-ingest@3` (auto-pinned, non-terminating!)
                    r1 = workspace_steps.submit_step(
                        conn, rid,
                        capability="meter-telemetry-ingest@3",
                        inputs={"raw_telemetry": str(raw_path)},
                        op_id="ingest-1",
                        root_dir=ws.root_dir,
                        wait=True,
                        timeout_s=120.0,
                    )
                    self.assertIn(r1["status"], ("SUCCEEDED", "REUSED"), r1)
                    self.assertTrue(r1["outputs"], r1)
                    series_out = next(iter(r1["outputs"].values()))
                    self.assertTrue(Path(series_out["path"]).is_file())

                    # ZERO fake v6_decisions rows created!
                    self.assertEqual(conn.execute("SELECT count(*) FROM v6_decisions WHERE run_id=?", (rid,)).fetchone()[0], 0)

                    # Mutate work/out/raw.json AFTER step 1 -> step 1's sealed snapshot & replay keep original SHA!
                    raw_path.write_text('{"corrupted": true}', encoding="utf-8")
                    # Idempotent replay with same op_id returns same node_id and job_id (ZERO extra job)!
                    jobs_before = conn.execute("SELECT count(*) FROM jobs WHERE run_id=?", (rid,)).fetchone()[0]
                    r1_replay = workspace_steps.submit_step(
                        conn, rid,
                        capability="meter-telemetry-ingest@3",
                        inputs={"raw_telemetry": r1["resolutions"][0]["artifact_ref"]},
                        op_id="ingest-1",
                        root_dir=ws.root_dir,
                        wait=True,
                    )
                    self.assertEqual(r1_replay["node_id"], r1["node_id"])
                    self.assertEqual(r1_replay["job_id"], r1["job_id"])
                    self.assertEqual(conn.execute("SELECT count(*) FROM jobs WHERE run_id=?", (rid,)).fetchone()[0], jobs_before)

                    # Conflicting replay on same op_id MUST fail!
                    with self.assertRaises(SchemaInvalid):
                        workspace_steps.submit_step(
                            conn, rid,
                            capability="meter-telemetry-ingest@3",
                            inputs={"raw_telemetry": str(spec_path)},
                            op_id="ingest-1",
                            root_dir=ws.root_dir,
                        )

                    # Step 2: feed step 1's output directly into `meter-energy-balance@3` via projected object path!
                    r2 = workspace_steps.submit_step(
                        conn, rid,
                        capability="meter-energy-balance@3",
                        inputs={"telemetry_series": series_out["path"], "meter_spec": str(spec_path)},
                        op_id="balance-tol5",
                        root_dir=ws.root_dir,
                        wait=True,
                        timeout_s=120.0,
                    )
                    self.assertIn(r2["status"], ("SUCCEEDED", "REUSED"), r2)
                    bal_out = next(v for k, v in r2["outputs"].items() if k.endswith(".json"))
                    bal_doc = json.loads(Path(bal_out["path"]).read_text(encoding="utf-8"))
                    self.assertEqual(bal_doc["status"], "conserved")
                    self.assertAlmostEqual(float(bal_doc["conservation_residual_kwh"]), -4.0, places=3)

                    # Local parameter change (tolerance 5.0 -> 1.0): upstream ingest NOT re-run, only balance runs!
                    spec_path.write_text(json.dumps({
                        "site_id": "site_alpha", "unit": "kWh", "window": window,
                        "expected_channels": ["hvac", "lab"], "tolerance_kwh": 1.0,
                    }), encoding="utf-8")
                    r3 = workspace_steps.submit_step(
                        conn, rid,
                        capability="meter-energy-balance@3",
                        inputs={"telemetry_series": series_out["artifact_ref"], "meter_spec": str(spec_path)},
                        op_id="balance-tol1",
                        root_dir=ws.root_dir,
                        wait=True,
                        timeout_s=120.0,
                    )
                    self.assertIn(r3["status"], ("SUCCEEDED", "REUSED"), r3)
                    bal3_out = next(v for k, v in r3["outputs"].items() if k.endswith(".json"))
                    bal3_doc = json.loads(Path(bal3_out["path"]).read_text(encoding="utf-8"))
                    self.assertEqual(bal3_doc["status"], "conservation_anomaly")
                    self.assertAlmostEqual(float(bal3_doc["conservation_residual_kwh"]), -4.0, places=3)
                    # Also verify op_id=None auto-generates a valid workspace step op_id (live-run regression)!
                    spec_path.write_text(json.dumps({
                        "site_id": "site_alpha", "unit": "kWh", "window": window,
                        "expected_channels": ["hvac", "lab"], "tolerance_kwh": 6.0,
                    }), encoding="utf-8")
                    r3_auto = workspace_steps.submit_step(
                        conn, rid,
                        capability="meter-energy-balance@3",
                        inputs={"telemetry_series": series_out["artifact_ref"], "meter_spec": str(spec_path)},
                        op_id=None,
                        root_dir=ws.root_dir,
                        wait=True,
                        timeout_s=120.0,
                    )
                    self.assertTrue(r3_auto["op_id"].startswith("wsop_"))
                    self.assertIn(r3_auto["status"], ("SUCCEEDED", "REUSED"), r3_auto)
                    # Same-turn closeout: Lead's own settled workspace_step with visible result_ref is NOT stale late_evidence;
                    # a different actor or unseen result_ref STILL triggers late_evidence fail-closed!
                    from gx_core.p0 import v62_rounds
                    all_vis = {
                        r1["result_ref"], r2["result_ref"], r3["result_ref"], r3_auto["result_ref"],
                    }
                    self.assertIsNone(v62_rounds.late_evidence(conn, rid, 0, closing_actor="workstation", visible_refs=all_vis))
                    self.assertIsNotNone(v62_rounds.late_evidence(conn, rid, 0, closing_actor="other-seat", visible_refs=all_vis))
                    self.assertIsNotNone(v62_rounds.late_evidence(conn, rid, 0, closing_actor="workstation", visible_refs=set()))
                    # Total jobs for ingest == 1 (ZERO upstream reruns!)
                    ingest_jobs = conn.execute(
                        "SELECT count(*) FROM jobs WHERE run_id=? AND capability_id='meter-telemetry-ingest'",
                        (rid,),
                    ).fetchone()[0]
                    self.assertEqual(ingest_jobs, 1)
                finally:
                    ws.close()
            finally:
                conn.close()

    def test_05_kernel_isolation_cross_run_branches_and_rigor_hardening(self):
        """Regression coverage for GXStep45 R01 P0/P1/P2 audit findings:
        - Kernel unprivileged UID isolation + 0600 DB + immutable objects/ + symlink rejection (P0-01/P1-01)
        - Globally unique Run-scoped workspace branches across two Runs (P1-04)
        - Unseen FAILED/BLOCKED/CANCELLED settlements NEVER suppressed by late_evidence (P1-05)
        - Empty blind_refs=() fail-closed on resolve_ref_or_path & step_status + stale view pruning (P1-03)
        - Explicitly disabled capability NEVER auto-re-enabled (P1-07)
        - Independent same-SHA seal_file retraction + multi-version cross-run import coexistence (P2-02)
        """
        from gx_core.p0 import capability_views, v62_rounds

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            conn = self._open_db(tmp)
            try:
                rid1 = self._start_workspace_run(conn, run_key="p24-h-run1", project="proj-hard")
                rid2 = self._start_workspace_run(conn, run_key="p24-h-run2", project="proj-hard")
                ws1 = workstation.WorkstationSession(
                    conn, rid1, workstation.workstation_dir_for_run(conn, rid1),
                    actor="lead-1", check_proxy=False,
                )
                ws2 = workstation.WorkstationSession(
                    conn, rid2, workstation.workstation_dir_for_run(conn, rid2),
                    actor="lead-2", check_proxy=False,
                )
                try:
                    # 1. Independent same-SHA sealing (P1-5 / P2-02): retracting #1 keeps #2 intact!
                    f_same = ws1.work_dir / "raw" / "dup.csv"
                    f_same.parent.mkdir(parents=True, exist_ok=True)
                    f_same.write_text("x,y\n1,2\n", encoding="utf-8")
                    art_a = workspace_objects.seal_file(conn, rid1, f_same, actor="lead-1", work_root=ws1.work_dir)
                    art_b = workspace_objects.seal_file(conn, rid1, f_same, actor="lead-1", work_root=ws1.work_dir)
                    self.assertNotEqual(art_a.artifact_ref, art_b.artifact_ref)
                    self.assertEqual(art_a.sha256, art_b.sha256)
                    ws1.refresh_views()
                    self.assertTrue((ws1.root_dir / "objects" / art_a.artifact_ref / "dup.csv").is_file())
                    with store.transaction(conn):
                        sid = v62_sources.persist_index(
                            conn, rid1, art_a.artifact_ref, art_a.sha256,
                            "dup.csv", "text", 8, {}, v62_sources.document_index(b"x,y\n1,2\n", "text"),
                        )
                        store.transition(conn, machine="source", subject_id=sid, to_state="RETRACTED", actor="audit")
                    self.assertTrue(v62_sources.instance_retracted(conn, rid1, art_a.artifact_ref))
                    self.assertFalse(v62_sources.instance_retracted(conn, rid1, art_b.artifact_ref))
                    # Stale projected view pruning (P1-2): retracted art_a disappears from objects/ on refresh!
                    ws1.refresh_views()
                    self.assertFalse((ws1.root_dir / "objects" / art_a.artifact_ref).exists())
                    self.assertTrue((ws1.root_dir / "objects" / art_b.artifact_ref / "dup.csv").is_file())

                    # 2. Cross-Run import of two different versions of same filename `spec.json` coexists (P2-02)!
                    f_spec = ws1.work_dir / "raw" / "spec.json"
                    f_spec.write_text('{"v": 1}', encoding="utf-8")
                    sp1 = workspace_objects.seal_file(conn, rid1, f_spec, actor="lead-1", work_root=ws1.work_dir)
                    f_spec.write_text('{"v": 2}', encoding="utf-8")
                    sp2 = workspace_objects.seal_file(conn, rid1, f_spec, actor="lead-1", work_root=ws1.work_dir)
                    imp1 = workspace_objects.import_cross_run_ref(conn, rid2, rid1, sp1.artifact_ref, actor="lead-2")
                    imp2 = workspace_objects.import_cross_run_ref(conn, rid2, rid1, sp2.artifact_ref, actor="lead-2")
                    self.assertNotEqual(imp1, imp2)

                    # 3. Symlink escape rejected by seal_file / _ensure_within (P1-01)!
                    host_sentinel = tmp / "host_secret.txt"
                    host_sentinel.write_text("TOP_SECRET_CREDENTIAL", encoding="utf-8")
                    os.chmod(host_sentinel, 0o600)
                    evil_link = ws1.work_dir / "out" / "leak.txt"
                    evil_link.symlink_to(host_sentinel)
                    with self.assertRaises(ScopeDenied):
                        workspace_objects.seal_file(conn, rid1, evil_link, actor="lead-1", work_root=ws1.work_dir)
                    evil_link.unlink()

                    # 4. Kernel per-seat distinct UID + Clash-only netns + blind empty netns isolation when running as root (P0-01)!
                    if os.geteuid() == 0:
                        obj_b_path = ws1.root_dir / "objects" / art_b.artifact_ref / "dup.csv"
                        db_file = tmp / "state" / "gx.db"
                        iso_cmd = f"""
python3 - <<'PYEOF'
import os
uid_line = open("/proc/self/uid_map").read().strip().splitlines()[0].split()
outer_uid = int(uid_line[1])
assert 200_000_000 <= outer_uid < 300_000_000, f"expected ordinary per-Run outer uid in 200M..299.9M, got {{outer_uid}} ({{uid_line}})"
for target in ({str(host_sentinel)!r}, {str(db_file)!r}):
    try:
        open(target, "rb").read(1)
        raise AssertionError(f"READ SUCCEEDED ON {{target}}")
    except PermissionError:
        pass
try:
    open({str(obj_b_path)!r}, "ab").write(b"tamper")
    raise AssertionError("TAMPERED READ-ONLY OBJECT!")
except PermissionError:
    pass
print("KERNEL_ISOLATION_VERIFIED", outer_uid)
PYEOF
"""
                        iso_res = ws1.exec_command(iso_cmd)
                        self.assertEqual(iso_res["exit_code"], 0, iso_res["stderr"])
                        self.assertEqual(iso_res["isolation_mode"], "per_seat_uid_and_clash_netns")
                        self.assertIn("KERNEL_ISOLATION_VERIFIED", iso_res["stdout"])

                        # Blind seat gets DIFFERENT kernel UID AND real kernel empty network namespace (unshare --user --net)!
                        ws_blind_net = workstation.WorkstationSession(
                            conn, rid1, workstation.workstation_dir_for_run(conn, rid1, blind=True, seat_tag="netns1"),
                            actor="blind-net-1", scope="module:blind_audit", blind=True,
                            blind_refs=[art_b.artifact_ref], check_proxy=False,
                        )
                        try:
                            b_res = ws_blind_net.exec_command(f"""
python3 - <<'PYEOF'
import os, socket
import gx
objs = gx.objects()
assert len(objs) == 1
# Raw TCP even to localhost MUST fail with ENETUNREACH/ECONNREFUSED inside empty kernel netns!
s = socket.socket()
try:
    s.connect(("127.0.0.1", 7890))
    raise AssertionError("BLIND TCP CONNECTED!")
except OSError as exc:
    assert exc.errno in (101, 111), f"unexpected errno {{exc.errno}}"
# Ordinary seat's 0700 work dir AND 0750/0440 shared projections/index MUST be kernel-unreadable from blind seat!
for forbidden_path in ({str(ws1.work_dir)!r}, {str(ws1.root_dir / "objects")!r}, {str(ws1.root_dir / "index.jsonl")!r}):
    try:
        if os.path.isdir(forbidden_path):
            os.listdir(forbidden_path)
        else:
            open(forbidden_path, "rb").read(1)
        raise AssertionError(f"BLIND SEAT ACCESSED ORDINARY PATH {{forbidden_path}}!")
    except PermissionError:
        pass
print("BLIND_NETNS_AND_UID_VERIFIED", os.readlink("/proc/self/ns/net"))
PYEOF
""")
                            self.assertEqual(b_res["exit_code"], 0, b_res["stderr"])
                            self.assertEqual(b_res["isolation_mode"], "per_seat_uid_and_blind_netns")
                            self.assertIn("BLIND_NETNS_AND_UID_VERIFIED", b_res["stdout"])
                            host_netns = os.readlink("/proc/self/ns/net")
                            self.assertNotIn(host_netns, b_res["stdout"])
                        finally:
                            ws_blind_net.close()

                    # 5. Cross-Run branch ownership (P1-04): Run 1 & Run 2 get distinct Run-scoped branches!
                    window = {"start": "2026-01-01T00:00:00Z", "end": "2026-01-01T02:00:00Z"}
                    raw_doc = {
                        "site_id": "site_alpha", "unit": "kWh", "window": window,
                        "expected_channels": ["hvac"], "reported_loss_kwh": 0.0,
                        "intervals": [
                            {"ts": "2026-01-01T00:00:00Z", "main_kwh": 10.0, "submeters": {"hvac": 10.0}},
                            {"ts": "2026-01-01T01:00:00Z", "main_kwh": 10.0, "submeters": {"hvac": 10.0}},
                        ],
                    }
                    r1_raw = ws1.work_dir / "raw" / "m1.json"
                    r1_raw.write_text(json.dumps(raw_doc), encoding="utf-8")
                    r2_raw = ws2.work_dir / "raw" / "m2.json"
                    r2_raw.write_text(json.dumps(raw_doc), encoding="utf-8")
                    st1 = workspace_steps.submit_step(
                        conn, rid1, capability="meter-telemetry-ingest@3",
                        inputs={"raw_telemetry": str(r1_raw)}, op_id="b-r1", actor="lead-1",
                        root_dir=ws1.root_dir, wait=True, timeout_s=60.0,
                    )
                    st2 = workspace_steps.submit_step(
                        conn, rid2, capability="meter-telemetry-ingest@3",
                        inputs={"raw_telemetry": str(r2_raw)}, op_id="b-r2", actor="lead-2",
                        root_dir=ws2.root_dir, wait=True, timeout_s=60.0,
                    )
                    self.assertNotEqual(st1["branch_id"], st2["branch_id"])
                    mismatched = conn.execute(
                        "SELECT count(*) FROM v6_nodes n JOIN v6_branches b USING(branch_id) WHERE n.run_id <> b.run_id"
                    ).fetchone()[0]
                    self.assertEqual(mismatched, 0)

                    # 6. Empty blind_refs=() denies resolve_ref_or_path AND foreign step_status (P1-03)!
                    with self.assertRaises(ScopeDenied) as b_ref_err:
                        workspace_objects.resolve_ref_or_path(
                            conn, rid1, art_b.artifact_ref, actor="blind-empty",
                            root_dir=ws1.root_dir, blind=True, blind_refs=(),
                        )
                    self.assertEqual((b_ref_err.exception.details or {}).get("reason"), "blind_isolation_violation")
                    with self.assertRaises(ScopeDenied) as b_st_err:
                        workspace_steps.step_status(
                            conn, rid1, node_id=st1["node_id"], advance=False,
                            actor="blind-empty", blind=True, blind_refs=(),
                        )
                    self.assertEqual((b_st_err.exception.details or {}).get("reason"), "blind_isolation_violation")

                    # 7. Unseen FAILED / BLOCKED / CANCELLED settlements NEVER suppressed by late_evidence (P1-05)!
                    last_ev = conn.execute("SELECT COALESCE(MAX(event_id), 0) FROM events WHERE run_id=?", (rid1,)).fetchone()[0]
                    for bad_status in ("FAILED", "BLOCKED", "CANCELLED"):
                        with store.transaction(conn):
                            ev_id = store.append_event(
                                conn, run_id=rid1, kind="v6.node.settled", actor="GX",
                                subject_kind="node", subject_id=st1["node_id"],
                                payload={"node_id": st1["node_id"], "status": bad_status, "result_ref": None},
                            )
                        self.assertEqual(
                            v62_rounds.late_evidence(conn, rid1, last_ev, closing_actor="lead-1", visible_refs={st1["result_ref"]}),
                            ev_id,
                        )
                        last_ev = ev_id

                    # 8. Explicitly disabled capability NEVER auto-re-enabled (P1-07)!
                    cur_cap = capability_views.current(conn, rid1)
                    capability_views.change(
                        conn, rid1, disable="meter-telemetry-ingest@3",
                        expected_revision=cur_cap["revision"], request_id="pi-withdraw-1", actor="operator",
                    )
                    with self.assertRaises(ScopeDenied) as dis_err:
                        workspace_steps.submit_step(
                            conn, rid1, capability="meter-telemetry-ingest@3",
                            inputs={"raw_telemetry": str(r1_raw)}, op_id="b-r1-after-disable", actor="lead-1",
                            root_dir=ws1.root_dir,
                        )
                    self.assertEqual((dis_err.exception.details or {}).get("reason"), "capability_explicitly_disabled")

                    # 9. R02 Adversarial Closures:
                    # (a) Per-seat Unix socket attribution (P1-06): actor A vs actor B sharing same root_dir get DISTINCT sockets!
                    ws1_b = workstation.WorkstationSession(
                        conn, rid1, ws1.root_dir, actor="lead-1-peer", scope="run", check_proxy=False,
                    )
                    try:
                        s_a = ws1.start_bridge()
                        s_b = ws1_b.start_bridge()
                        self.assertNotEqual(s_a, s_b)
                    finally:
                        ws1_b.close()

                    # (b) Blind seat replay hijack blocked (P1-03)!
                    with self.assertRaises(ScopeDenied) as bh_err:
                        workspace_steps.submit_step(
                            conn, rid1, capability="meter-telemetry-ingest@3",
                            inputs={"raw_telemetry": st1["resolutions"][0]["artifact_ref"]},
                            op_id="b-r1", actor="blind-hijack", root_dir=ws1.root_dir,
                            blind=True, blind_refs=(),
                        )
                    self.assertEqual((bh_err.exception.details or {}).get("reason"), "blind_isolation_violation")

                    # (c) Replay validation covers relative out/ path, objects/ path, omitted inputs, AND list inputs (P2-01)!
                    rel_raw = "raw/m1.json"
                    rep_rel = workspace_steps.submit_step(
                        conn, rid1, capability="meter-telemetry-ingest@3",
                        inputs={"raw_telemetry": rel_raw}, op_id="b-r1", actor="lead-1", root_dir=ws1.root_dir,
                    )
                    self.assertEqual(rep_rel["node_id"], st1["node_id"])
                    obj_raw = str(ws1.root_dir / "objects" / st1["resolutions"][0]["artifact_ref"] / "m1.json")
                    rep_obj = workspace_steps.submit_step(
                        conn, rid1, capability="meter-telemetry-ingest@3",
                        inputs={"raw_telemetry": obj_raw}, op_id="b-r1", actor="lead-1", root_dir=ws1.root_dir,
                    )
                    self.assertEqual(rep_obj["node_id"], st1["node_id"])
                    # Omitted inputs on replay MUST conflict!
                    with self.assertRaises(SchemaInvalid):
                        workspace_steps.submit_step(
                            conn, rid1, capability="meter-telemetry-ingest@3",
                            inputs=None, op_id="b-r1", actor="lead-1", root_dir=ws1.root_dir,
                        )
                    # Positional list input replay: unchanged passes, changed item conflicts!
                    st_list = workspace_steps.submit_step(
                        conn, rid2, capability="meter-telemetry-ingest@3",
                        inputs=[str(r2_raw)], op_id="list-op-1", actor="lead-2",
                        root_dir=ws2.root_dir, wait=True, timeout_s=60.0,
                    )
                    st_list_ok = workspace_steps.submit_step(
                        conn, rid2, capability="meter-telemetry-ingest@3",
                        inputs=["raw/m2.json"], op_id="list-op-1", actor="lead-2", root_dir=ws2.root_dir,
                    )
                    self.assertEqual(st_list_ok["node_id"], st_list["node_id"])
                    r2_other = ws2.work_dir / "raw" / "m2_other.json"
                    r2_other.write_text('{"different": true}', encoding="utf-8")
                    with self.assertRaises(SchemaInvalid):
                        workspace_steps.submit_step(
                            conn, rid2, capability="meter-telemetry-ingest@3",
                            inputs=[str(r2_other)], op_id="list-op-1", actor="lead-2", root_dir=ws2.root_dir,
                        )

                    # 10. R04/R05 Final Seal Regressions:
                    # (a) Host-wide collision-free & non-exhausting UID/GID allocation across TWO independent state DBs
                    #     + >2,600 historical Runs (proves zero cross-DB collision AND zero 2,499-Run exhaustion!)
                    #     + 0750/0550/0440 root:seat_gid projection permissions verified!
                    if os.geteuid() == 0:
                        db_a = store.connect(tmp / "state_a" / "gx.db")
                        db_b = store.connect(tmp / "state_b" / "gx.db")
                        try:
                            iso_reg = tmp / "test_seat_ids.db"
                            with patch.dict(os.environ, {"GX_SEAT_UID_REGISTRY": str(iso_reg)}):
                                ua_ord = workstation._resolve_seat_ids(db_a, run_id="same_run_1", scope="run", actor="lead", blind=False)
                                ub_ord = workstation._resolve_seat_ids(db_b, run_id="same_run_1", scope="run", actor="lead", blind=False)
                                ua_bl = workstation._resolve_seat_ids(db_a, run_id="same_run_1", scope="module:b1", actor="b1", blind=True)
                                ub_bl = workstation._resolve_seat_ids(db_b, run_id="same_run_1", scope="module:b1", actor="b1", blind=True)
                                self.assertNotEqual(ua_ord[0], ub_ord[0])
                                self.assertNotEqual(ua_bl[0], ub_bl[0])
                                self.assertEqual(len({ua_ord[0], ub_ord[0], ua_bl[0], ub_bl[0]}), 4)
                                # Simulate 2,600 historical runs already allocated -> #2,601 succeeds cleanly!
                                import sqlite3 as _sq
                                rc = _sq.connect(str(iso_reg))
                                try:
                                    rc.execute(
                                        "INSERT INTO host_seat_ids(seat_key, uid, created_at) VALUES(?,?,?)",
                                        ("hist:2600", 200_002_600, clock.now_iso()),
                                    )
                                    rc.commit()
                                finally:
                                    rc.close()
                                u_after = workstation._resolve_seat_ids(db_a, run_id="run_2601", scope="run", actor="lead", blind=False)
                                self.assertEqual(u_after[0], 200_002_601)
                                # Two DB files sharing the SAME parent directory & Run ID MUST get distinct workstation dirs!
                                db_same1 = store.connect(tmp / "shared_dir" / "a.db")
                                db_same2 = store.connect(tmp / "shared_dir" / "b.db")
                                try:
                                    d1 = workstation.workstation_dir_for_run(db_same1, "same_run_1")
                                    d2 = workstation.workstation_dir_for_run(db_same2, "same_run_1")
                                    self.assertNotEqual(d1, d2)
                                finally:
                                    db_same1.close()
                                    db_same2.close()
                                # Sequential in-memory DBs MUST get distinct UIDs even if Python reuses memory address!
                                m1 = _sq.connect(":memory:")
                                u_m1 = workstation._resolve_seat_ids(m1, run_id="mem_run", scope="run", actor="lead", blind=False)
                                m1.close()
                                m2 = _sq.connect(":memory:")
                                try:
                                    u_m2 = workstation._resolve_seat_ids(m2, run_id="mem_run", scope="run", actor="lead", blind=False)
                                    self.assertNotEqual(u_m1[0], u_m2[0])
                                finally:
                                    m2.close()
                        finally:
                            db_a.close()
                            db_b.close()
                        self.assertEqual(os.stat(ws1.root_dir).st_mode & 0o777, 0o750)
                        self.assertEqual(os.stat(ws1.root_dir / "objects").st_mode & 0o777, 0o550)
                        self.assertEqual(os.stat(ws1.root_dir / "index.jsonl").st_mode & 0o777, 0o440)
                        # Child-directory EIO / EACCES failures during ACL traversal MUST propagate (zero silent skips)!
                        import errno as _errno
                        real_lstat = os.lstat
                        real_open = os.open
                        for err_code in (_errno.EIO, _errno.EACCES):
                            def _fail_subdir_lstat(p, *a, _ec=err_code, **kw):
                                if kw.get("dir_fd") is not None and str(p) == art_b.artifact_ref:
                                    raise OSError(_ec, "injected child dir lstat failure")
                                return real_lstat(p, *a, **kw)
                            with patch.object(os, "lstat", side_effect=_fail_subdir_lstat):
                                with self.assertRaises(OSError) as acl_err:
                                    workstation._enforce_projection_acl(ws1.root_dir, os.stat(ws1.root_dir).st_gid)
                            self.assertEqual(acl_err.exception.errno, err_code)
                            def _fail_subdir_open(p, *a, _ec=err_code, **kw):
                                if kw.get("dir_fd") is not None and str(p) == art_b.artifact_ref:
                                    raise OSError(_ec, "injected child dir open failure")
                                return real_open(p, *a, **kw)
                            with patch.object(os, "open", side_effect=_fail_subdir_open):
                                with self.assertRaises(OSError) as open_err:
                                    workstation._enforce_projection_acl(ws1.root_dir, os.stat(ws1.root_dir).st_gid)
                            self.assertEqual(open_err.exception.errno, err_code)

                    # (b) Unregistered module scope MUST fail closed; registered canonical v62_modules branch MUST enforce
                    #     v62_modules.require_active + v6_jobs._module_grant + cross-scope replay block!
                    with self.assertRaises(ScopeDenied) as unreg_err:
                        workspace_steps.submit_step(
                            conn, rid2, capability="meter-telemetry-ingest@3",
                            inputs={"raw_telemetry": str(r2_raw)}, op_id="mod-branch-op-1",
                            actor="mod-worker-1", scope="module:mod_iso_1",
                            root_dir=ws2.root_dir, wait=True, timeout_s=60.0,
                        )
                    self.assertEqual((unreg_err.exception.details or {}).get("reason"), "module_not_registered")
                    # Canonical v62_modules branch tagged with module_instance_id so BOTH v62_modules.require_active
                    # AND v6_jobs._module_grant execute authentically with zero mocks!
                    from gx_core.p0 import v62_catalog
                    has_canon = False
                    with store.transaction(conn):
                        b_dec = conn.execute("SELECT decision_ref FROM v6_branches WHERE run_id=? LIMIT 1", (rid2,)).fetchone()
                        parent_t = conn.execute("SELECT task_id FROM v6_decision_tasks WHERE run_id=? LIMIT 1", (rid2,)).fetchone()
                        parent_c = conn.execute("SELECT context_ref FROM research_contexts WHERE run_id=? LIMIT 1", (rid2,)).fetchone()
                        parent_b = conn.execute("SELECT budget_ref FROM budgets WHERE run_id=? LIMIT 1", (rid2,)).fetchone()
                        run_row2 = conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (rid2,)).fetchone()
                        goal_row2 = conn.execute("SELECT goal_version, capabilities_json, limits_json FROM v6_goals WHERE run_id=?", (rid2,)).fetchone()
                        if b_dec and parent_t and parent_c and parent_b and run_row2 and goal_row2:
                            r_in = json.loads(run_row2["inputs_json"])
                            cat = r_in.setdefault("inputs", {}).setdefault("research_catalog", {})
                            choices = list(v62_catalog.module_choices(cat))
                            if choices:
                                choice = choices[0]
                            else:
                                choice = {
                                    "module_id": "focus_mod",
                                    "version": "1",
                                    "plugin": "test.focus",
                                    "declaration_sha256": "a" * 64,
                                    "name": "Focus Module",
                                    "kind": "focus",
                                }
                                cat.setdefault("modules", []).append(choice)
                                conn.execute("UPDATE runs SET inputs_json=? WHERE run_id=?", (json.dumps(r_in), rid2))
                            live_methods = json.loads(goal_row2["capabilities_json"])
                            mod_caps = ["meter-telemetry-ingest@3"]
                            asset_pins = {
                                k: (list(v) if v is not None else None)
                                for k, v in v6_decisions._capability_pins(conn, mod_caps).items()
                            }
                            mod_grant = {
                                "plugin": choice["plugin"],
                                "declaration_sha256": choice["declaration_sha256"],
                                "capabilities": mod_caps,
                            }
                            mod_snap = {
                                "module_id": choice["module_id"],
                                "module_version": choice["version"],
                                "materials": [],
                                "target_claims": [],
                                "method_pins": {"meter-telemetry-ingest@3": live_methods["meter-telemetry-ingest@3"]},
                                "asset_pins": asset_pins,
                            }
                            canon_spec = {
                                "budget_limits": json.loads(goal_row2["limits_json"] or "{}"),
                                "module_instance_id": "mod_canon_99",
                            }
                            conn.execute(
                                "INSERT OR IGNORE INTO v6_branches(branch_id, run_id, decision_ref, spec_json, status) VALUES(?,?,?,?,?)",
                                ("mod_canonical_b1", rid2, b_dec["decision_ref"], json.dumps(canon_spec), "OPEN"),
                            )
                            conn.execute(
                                """INSERT INTO v62_modules(
                                       module_instance_id, run_id, scope, branch_id, module_id, module_version,
                                       goal_version, round, focus, expected_delivery, status,
                                       parent_task_id, parent_context_ref, open_key, request_sha256,
                                       receipt_json, grant_json, budget_ref, budget_json, snapshot_json,
                                       wake_json
                                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                                (
                                    "mod_canon_99", rid2, "module:mod_canon_99", "mod_canonical_b1",
                                    choice["module_id"], choice["version"], int(goal_row2["goal_version"]),
                                    1, "test", "summary", "OPEN",
                                    parent_t["task_id"], parent_c["context_ref"], "ok1", "0" * 64,
                                    "{}", json.dumps(mod_grant),
                                    parent_b["budget_ref"], "{}", json.dumps(mod_snap),
                                    "{}",
                                ),
                            )
                            has_canon = True
                    self.assertTrue(has_canon)
                    # Granted capability succeeds with a FRESH job on canonical module branch under v6_jobs._module_grant!
                    r2_mod_doc = dict(raw_doc, site_id="site_mod_canon")
                    r2_mod_raw = ws2.work_dir / "raw" / "m2_mod.json"
                    r2_mod_raw.write_text(json.dumps(r2_mod_doc), encoding="utf-8")
                    st_mod_canon = workspace_steps.submit_step(
                        conn, rid2, capability="meter-telemetry-ingest@3",
                        inputs={"raw_telemetry": str(r2_mod_raw)}, op_id="mod-canon-op-1",
                        actor="mod-canon-worker", scope="module:mod_canon_99",
                        root_dir=ws2.root_dir, wait=True, timeout_s=60.0,
                    )
                    self.assertEqual(st_mod_canon["branch_id"], "mod_canonical_b1")
                    self.assertEqual(st_mod_canon["status"], "SUCCEEDED")
                    # Explicit branch override on a module seat MUST be rejected!
                    with self.assertRaises(ScopeDenied) as ov_err:
                        workspace_steps.submit_step(
                            conn, rid2, capability="meter-telemetry-ingest@3",
                            inputs={"raw_telemetry": str(r2_raw)}, op_id="mod-override-op",
                            actor="mod-canon-worker", scope="module:mod_canon_99",
                            branch_id=st2["branch_id"], root_dir=ws2.root_dir,
                        )
                    self.assertEqual((ov_err.exception.details or {}).get("reason"), "module_branch_mismatch")
                    # Lead targeting a module-owned branch MUST be rejected!
                    with self.assertRaises(ScopeDenied) as lead_ov_err:
                        workspace_steps.submit_step(
                            conn, rid2, capability="meter-telemetry-ingest@3",
                            inputs={"raw_telemetry": str(r2_raw)}, op_id="lead-hijack-mod-branch",
                            actor="lead-2", scope="run",
                            branch_id="mod_canonical_b1", root_dir=ws2.root_dir,
                        )
                    self.assertEqual((lead_ov_err.exception.details or {}).get("reason"), "module_branch_mismatch")
                    # Cross-scope replay (module replaying Lead's op_id) MUST be rejected!
                    with self.assertRaises(ScopeDenied) as xscope_err:
                        workspace_steps.submit_step(
                            conn, rid2, capability="meter-telemetry-ingest@3",
                            inputs={"raw_telemetry": str(r2_raw)}, op_id="b-r2",
                            actor="mod-canon-worker", scope="module:mod_canon_99",
                            root_dir=ws2.root_dir,
                        )
                    self.assertEqual((xscope_err.exception.details or {}).get("reason"), "scope_branch_mismatch")
                    # Non-blind workspace_api=1 module CAN run any active installed site capability via gx_run_step!
                    r2_spec = ws2.work_dir / "raw" / "m2_spec.json"
                    r2_spec.write_text(json.dumps({"site_id": "site_mod_canon", "expected_channels": ["hvac"], "tolerance_kwh": 1.0}), encoding="utf-8")
                    series_canon = next(v for v in st_mod_canon["outputs"].values() if v["name"].endswith(".json"))
                    st_open_mod = workspace_steps.submit_step(
                        conn, rid2, capability="meter-energy-balance@3",
                        inputs={"telemetry_series": series_canon["artifact_ref"], "meter_spec": str(r2_spec)},
                        op_id="mod-ungranted-op",
                        actor="mod-canon-worker", scope="module:mod_canon_99",
                        root_dir=ws2.root_dir, wait=True, timeout_s=30.0,
                    )
                    self.assertEqual(st_open_mod["status"], "SUCCEEDED")
                    self.assertIsNotNone(st_open_mod["job_id"])
                    # Meanwhile, a blind/isolated module without that grant is STILL blocked by v6_jobs._module_grant!
                    blind_grant = {**mod_grant, "communication": "isolated"}
                    conn.execute(
                        "UPDATE v62_modules SET grant_json=? WHERE module_instance_id=?",
                        (json.dumps(blind_grant), "mod_canon_99"),
                    )
                    conn.commit()
                    try:
                        st_blind_ungranted = workspace_steps.submit_step(
                            conn, rid2, capability="meter-energy-balance@3",
                            inputs={"telemetry_series": series_canon["artifact_ref"], "meter_spec": str(r2_spec)},
                            op_id="mod-blind-ungranted-op",
                            actor="mod-canon-worker", scope="module:mod_canon_99",
                            root_dir=ws2.root_dir, wait=True, timeout_s=30.0,
                        )
                        self.assertIn(st_blind_ungranted["status"], ("FAILED", "BLOCKED", "PENDING"))
                        self.assertIsNone(st_blind_ungranted["job_id"])
                    except ScopeDenied:
                        pass
                    conn.execute(
                        "UPDATE v62_modules SET grant_json=? WHERE module_instance_id=?",
                        (json.dumps(mod_grant), "mod_canon_99"),
                    )
                    conn.commit()

                    # (c) Concurrent identical-file submission race (P2-01): second caller racing with same raw file
                    #     succeeds idempotently AND adopts committed winner's canonical resolution artifact_ref!
                    race_op_ok = "conc-identical-op-1"
                    orig_norm_ok = workspace_steps._normalize_step_inputs
                    inj_ok: dict[str, Any] = {"done": False, "winner": None}
                    def _inject_identical_winner(*a, **kw):
                        res = orig_norm_ok(*a, **kw)
                        if not inj_ok["done"]:
                            inj_ok["done"] = True
                            inj_ok["winner"] = workspace_steps.submit_step(
                                conn, rid2, capability="meter-telemetry-ingest@3",
                                inputs={"raw_telemetry": str(r2_raw)}, op_id=race_op_ok,
                                actor="lead-2", scope="run", root_dir=ws2.root_dir, wait=False,
                            )
                        return res
                    with patch.object(workspace_steps, "_normalize_step_inputs", side_effect=_inject_identical_winner):
                        st_conc = workspace_steps.submit_step(
                            conn, rid2, capability="meter-telemetry-ingest@3",
                            inputs={"raw_telemetry": str(r2_raw)}, op_id=race_op_ok,
                            actor="lead-2", scope="run", root_dir=ws2.root_dir, wait=True, timeout_s=60.0,
                        )
                    self.assertIn(st_conc["status"], ("SUCCEEDED", "REUSED"))
                    self.assertEqual(
                        st_conc["resolutions"][0]["artifact_ref"],
                        inj_ok["winner"]["resolutions"][0]["artifact_ref"],
                    )
                    # Nonblocking replay (`wait=False`) MUST also project output files onto disk!
                    st_nb = workspace_steps.submit_step(
                        conn, rid2, capability="meter-telemetry-ingest@3",
                        inputs={"raw_telemetry": str(r2_raw)}, op_id=race_op_ok,
                        actor="lead-2", scope="run", root_dir=ws2.root_dir, wait=False,
                    )
                    nb_out = next(v for v in st_nb["outputs"].values() if v["name"].endswith(".json"))
                    self.assertTrue(Path(nb_out["path"]).is_file())

                    race_op = "blind-race-op-1"
                    orig_norm = workspace_steps._normalize_step_inputs
                    injected = {"done": False}
                    def _inject_race(*a, **kw):
                        res = orig_norm(*a, **kw)
                        if not injected["done"]:
                            injected["done"] = True
                            with store.transaction(conn):
                                svc_r = ArtifactService(conn)
                                act_r = svc_r.publish_bytes(
                                    namespace=f"{rid2}/race", rel_path="race.json", kind="workspace_step",
                                    media_type="application/json", data=b"{}", run_id=rid2, actor="lead-2", origin="HOST_PUT",
                                )
                                conn.execute(
                                    """INSERT INTO workspace_steps(
                                           run_id, op_id, request_sha, activity_ref, node_id, generation, created_at
                                       ) VALUES(?,?,?,?,?,?,?)""",
                                    (rid2, race_op, "0" * 64, act_r.artifact_ref, st2["node_id"], 1, clock.now_iso()),
                                )
                        return res
                    r2_ref = st2["resolutions"][0]["artifact_ref"]
                    with patch.object(workspace_steps, "_normalize_step_inputs", side_effect=_inject_race):
                        with self.assertRaises(ScopeDenied) as race_err:
                            workspace_steps.submit_step(
                                conn, rid2, capability="meter-telemetry-ingest@3",
                                inputs={"raw_telemetry": r2_ref}, op_id=race_op,
                                actor="blind-racer", scope="module:mod_canon_99",
                                root_dir=ws2.root_dir, blind=True, blind_refs=[r2_ref],
                            )
                    self.assertEqual((race_err.exception.details or {}).get("reason"), "blind_isolation_violation")

                    # (d) record_edges rejects conflicting lineage ordinal fail-closed (P2-02)!
                    with self.assertRaises(SchemaInvalid):
                        with store.transaction(conn):
                            workspace_objects.record_edges(
                                conn, dst_run=rid1, dst_ref=sp1.artifact_ref,
                                edges=[{"relation": "test_rel", "ordinal": 0, "src_run": rid1, "src_ref": art_b.artifact_ref}],
                            )
                            workspace_objects.record_edges(
                                conn, dst_run=rid1, dst_ref=sp1.artifact_ref,
                                edges=[{"relation": "test_rel", "ordinal": 0, "src_run": rid1, "src_ref": sp2.artifact_ref}],
                            )

                    # (e) Mandatory Clash proxy immune to NO_PROXY="*" (P1-02)!
                    with (
                        patch.dict(os.environ, {"NO_PROXY": "*", "no_proxy": "*"}),
                        patch.object(profiles, "clash_env", return_value={"HTTP_PROXY": "http://127.0.0.1:1", "HTTPS_PROXY": "http://127.0.0.1:1"}),
                    ):
                        # Even if origin is localhost and NO_PROXY="*", fetch_url MUST try proxy port 1 and fail!
                        with self.assertRaises(OSError):
                            workstation.fetch_url(
                                conn, rid1, "http://127.0.0.1:80/should-not-bypass", root_dir=ws1.root_dir,
                            )
                finally:
                    ws2.close()
                    ws1.close()
            finally:
                conn.close()

    def test_06_phase24_batch2_clash_netns_provenance_and_watermark(self):
        """Phase 24 Batch 2 acceptance tests:
        1. Kernel-enforced Clash-only netns for ordinary arbitrary shell commands: HTTP via Clash proxy
           bridge succeeds, raw external TCP gets ENETUNREACH (101), host localhost services get ECONNREFUSED,
           and dead Clash fails closed when check_proxy=True.
        2. Truthful workstation provenance: gx_fetch -> ELIGIBLE/RECORDED_FETCH (unblocking certified plugin
           formal readings!), gx_exec -> UNKNOWN/RECORDED_WORKSTATION_EXEC (never faking VERIFIED_ORIGIN or
           misleading ORIGIN_UNPROVEN!), cross-run import -> DERIVED_SAME_SOURCE, retraction propagation wins
           everywhere, and historical Batch 1 HOST_PUT artifacts upcast read-only cleanly.
        3. Incremental projection watermark skips redundant unchanged re-projections and invalidates on
           new artifacts, retractions, or blind_refs changes.
        """
        with tempfile.TemporaryDirectory(prefix="gx-p24-b2-") as td:
            tmp = Path(td)
            conn = self._open_db(tmp)
            try:
                rid1 = self._start_workspace_run(conn, run_key="b2-run-1", project="proj-b2")
                rid2 = self._start_workspace_run(conn, run_key="b2-run-2", project="proj-b2")

                # Start (a) mock Clash HTTP proxy and (b) forbidden host-only localhost service on host netns.
                clash_srv = socketserver.TCPServer(("127.0.0.1", 0), _LocalRedirectHandler)
                clash_port = clash_srv.server_address[1]
                clash_th = threading.Thread(target=clash_srv.serve_forever, daemon=True)
                clash_th.start()

                class _SecretHostHandler(http.server.BaseHTTPRequestHandler):
                    def log_message(self, format, *args):  # noqa: A002
                        return
                    def do_GET(self):
                        self.send_response(200)
                        self.end_headers()
                        self.wfile.write(b"HOST_INTERNAL_SECRET_SERVICE")

                secret_srv = socketserver.TCPServer(("127.0.0.1", 0), _SecretHostHandler)
                secret_port = secret_srv.server_address[1]
                secret_th = threading.Thread(target=secret_srv.serve_forever, daemon=True)
                secret_th.start()

                proxy_env = {
                    "HTTP_PROXY": f"http://127.0.0.1:{clash_port}",
                    "HTTPS_PROXY": f"http://127.0.0.1:{clash_port}",
                    "http_proxy": f"http://127.0.0.1:{clash_port}",
                    "https_proxy": f"http://127.0.0.1:{clash_port}",
                    "NO_PROXY": "localhost,127.0.0.1,::1",
                    "no_proxy": "localhost,127.0.0.1,::1",
                }
                ws1 = workstation.WorkstationSession(
                    conn, rid1, workstation.workstation_dir_for_run(conn, rid1),
                    actor="lead-b2", check_proxy=True,
                )
                try:
                    with (
                        patch.object(profiles, "clash_env", return_value=proxy_env),
                        patch.object(profiles, "proxy_settings", return_value=proxy_env),
                    ):
                        # 1. Ordinary shell inside kernel Clash-only netns:
                        #    - Proxy request via HTTP_PROXY -> private lo -> AF_UNIX -> host Clash mock -> SUCCEEDS!
                        #    - Raw external TCP 1.1.1.1:443 -> kernel ENETUNREACH (101)!
                        #    - Raw host localhost secret_port -> kernel ECONNREFUSED (111)!
                        #    - import gx (AF_UNIX) -> SUCCEEDS!
                        net_res = ws1.exec_command(f"""
python3 - <<'PYEOF'
import os, socket, urllib.request
import gx

# A. HTTP request via private Clash loopback bridge MUST succeed!
proxy_url = os.environ["HTTP_PROXY"]
assert proxy_url.startswith("http://127.0.0.1:") and not proxy_url.endswith(":{clash_port}"), proxy_url
opener = urllib.request.build_opener(urllib.request.ProxyHandler({{"http": proxy_url}}))
body = opener.open("http://example.org/final.csv", timeout=10).read().decode()
assert "hour,main_kwh,sub_a,sub_b" in body, body

# B. Raw external TCP (bypassing HTTP_PROXY!) MUST fail with kernel ENETUNREACH (101)!
ext = socket.socket()
ext.settimeout(3.0)
try:
    ext.connect(("1.1.1.1", 443))
    raise AssertionError("DIRECT EXTERNAL TCP BYPASSED CLASH!")
except OSError as exc:
    assert exc.errno == 101, f"expected ENETUNREACH(101), got {{exc.errno}}"

# C. Host-netns localhost service (e.g. Workbench) MUST be unreachable (ECONNREFUSED) from private netns!
sec = socket.socket()
sec.settimeout(3.0)
try:
    sec.connect(("127.0.0.1", {secret_port}))
    raise AssertionError("REACHED HOST LOCALHOST SERVICE FROM PRIVATE NETNS!")
except OSError as exc:
    assert exc.errno in (101, 111), f"expected ECONNREFUSED/ENETUNREACH, got {{exc.errno}}"

# D. AF_UNIX GX bridge still works inside private netns!
assert isinstance(gx.methods(limit=3), list)
print("CLASH_NETNS_VERIFIED", os.readlink("/proc/self/ns/net"))
PYEOF
""")
                        self.assertEqual(net_res["exit_code"], 0, net_res["stderr"])
                        self.assertIn("clash_netns", net_res["isolation_mode"])
                        self.assertIn("CLASH_NETNS_VERIFIED", net_res["stdout"])
                        self.assertNotIn(os.readlink("/proc/self/ns/net"), net_res["stdout"])

                        # E. Pure offline local script STILL succeeds when Clash is offline (Architect P1),
                        #    while actual outbound requests (HTTP via dead Clash OR gx_fetch) fail closed!
                        dead_proxy = {
                            "HTTP_PROXY": "http://127.0.0.1:1",
                            "HTTPS_PROXY": "http://127.0.0.1:1",
                            "http_proxy": "http://127.0.0.1:1",
                            "https_proxy": "http://127.0.0.1:1",
                        }
                        with (
                            patch.object(profiles, "proxy_settings", return_value=dead_proxy),
                            patch.object(profiles, "clash_env", side_effect=ConnectionError("Clash unavailable")),
                        ):
                            off_res = ws1.exec_command("python3 -c 'print(\"OFFLINE_OK\", 2+2)'")
                            self.assertEqual(off_res["exit_code"], 0, off_res["stderr"])
                            self.assertIn("OFFLINE_OK 4", off_res["stdout"])
                            out_fail = ws1.exec_command(
                                "python3 -c 'import urllib.request; urllib.request.urlopen(\"http://example.org/x\", timeout=3)'"
                            )
                            self.assertNotEqual(out_fail["exit_code"], 0)
                            with self.assertRaises(ConnectionError):
                                workstation.fetch_url(conn, rid1, "http://example.org/x", root_dir=ws1.root_dir)

                        # F. Host-owned 0660 root:seat_gid socket ACLs + SO_PEERCRED + process-subtree check (Codex P1-04)!
                        if os.geteuid() == 0:
                            for sp in (ws1._socket_path, *ws1._clash_bridge.socket_paths):
                                st_s = os.stat(sp)
                                self.assertEqual(st_s.st_uid, 0)
                                self.assertEqual(st_s.st_mode & 0o777, 0o660)
                        # Sibling subprocess (even under the EXACT same host UID!) MUST be rejected by SO_PEERCRED
                        # subtree check when trying to hit ws1's RPC OR Clash bridge sockets!
                        import subprocess as _subp
                        for sock_target in (ws1._socket_path, ws1._clash_bridge.http_sock_path):
                            sib = _subp.run(
                                [
                                    "python3", "-c",
                                    f"import socket; s=socket.socket(socket.AF_UNIX); s.settimeout(2); "
                                    f"s.connect({str(sock_target)!r});\n"
                                    f"try:\n"
                                    f"    s.sendall(b'{{\"method\":\"methods\"}}\\n'); data=s.recv(4096)\n"
                                    f"except (ConnectionResetError, BrokenPipeError):\n"
                                    f"    data=b''\n"
                                    f"assert data == b'', f'UNEXPECTED REPLY {{data!r}}'",
                                ],
                                capture_output=True, text=True,
                            )
                            self.assertEqual(sib.returncode, 0, f"{sock_target}: {sib.stderr}")

                        # 2. Truthful workstation provenance + direct buffer fetch publish (P0-02) + custody + retraction!
                        fetched = workstation.fetch_url(
                            conn, rid1, f"http://127.0.0.1:{clash_port}/final.csv",
                            root_dir=ws1.root_dir, actor="lead-b2",
                        )
                        f_ref = fetched["artifact_ref"]
                        # Verify published artifact bytes equal downloaded response even if work/raw/ is mutated!
                        Path(fetched["path"]).write_text("MUTATED_AFTER_FETCH\n", encoding="utf-8")
                        self.assertEqual(
                            ArtifactService(conn).read_bytes(f_ref),
                            _LocalRedirectHandler.payload,
                        )
                        exec_res = ws1.exec_command(
                            f"python3 -c 'import pathlib; pathlib.Path(\"out/derived.txt\").write_text(\"from_fetch\\n\")'",
                            input_refs=[f_ref],
                        )
                        self.assertEqual(exec_res["exit_code"], 0, exec_res["stderr"])
                        e_ref = exec_res["sealed_outputs"][0]["artifact_ref"]
                        imp_ref = workspace_objects.import_cross_run_ref(conn, rid2, rid1, f_ref, actor="lead-b2")

                        head = v62_sources.head_seq(conn)
                        eq1 = v62_sources.EvidenceQuery(conn, rid1, head, "v623", "LEAD")
                        eq2 = v62_sources.EvidenceQuery(conn, rid2, head, "v623", "LEAD")
                        a_fetch = eq1.source(f_ref)
                        a_exec = eq1.source(e_ref)
                        a_imp = eq2.source(imp_ref)
                        self.assertEqual((a_fetch.status, a_fetch.reason_code), ("ELIGIBLE", "RECORDED_FETCH"))
                        self.assertEqual((a_exec.status, a_exec.reason_code), ("UNKNOWN", "RECORDED_WORKSTATION_EXEC"))
                        self.assertEqual((a_imp.status, a_imp.reason_code), ("ELIGIBLE", "RECORDED_FETCH"))

                        end_fetch = v62_sources.source_endorsement(conn, rid1, head, f_ref)
                        end_exec = v62_sources.source_endorsement(conn, rid1, head, e_ref)
                        self.assertEqual(end_fetch["at_close"], "NOT_RETRACTED")
                        self.assertEqual(end_exec["at_close"], "RECORDED_WORKSTATION_EXEC")

                        # P0-03: Unattested synthetic HOST_PUT with spoofed fetch metadata MUST NOT gain ELIGIBLE/RECORDED_FETCH!
                        with store.transaction(conn):
                            spoofed_fetch = ArtifactService(conn).publish_bytes(
                                namespace=f"{rid1}/spoof", rel_path="spoof.cif", kind="fetched_material",
                                media_type="text/plain", data=b"spoofed_bytes\n", run_id=rid1, actor="lead-b2",
                                origin="HOST_PUT",
                                provenance={"fetch": {"provenance_level": "recorded_fetch", "proxy_used": True}},
                            )
                            legacy_exec = ArtifactService(conn).publish_bytes(
                                namespace=f"{rid1}/legacy", rel_path="old.json", kind="workspace_output",
                                media_type="application/json", data=b'{"ok":true}', run_id=rid1, actor="lead-b2",
                                origin="HOST_PUT",
                                provenance={"provenance_level": "recorded_exec", "command_sha256": "a" * 64, "exit_code": 0},
                            )
                            # P1-01: Historical Batch 1 BACKEND cross-run import (no evidence_origin, only workspace_edges)
                            # inherits parent custody & retraction cleanly!
                            leg_imp = ArtifactService(conn).publish_bytes(
                                namespace=f"{rid2}/legacy_imp", rel_path="final.csv", kind="fetched_material",
                                media_type="text/csv", data=_LocalRedirectHandler.payload, run_id=rid2, actor="lead-b2",
                                origin="BACKEND", provenance={"imported_from_run": rid1, "imported_from_ref": f_ref},
                            )
                            workspace_objects.record_edges(
                                conn, dst_run=rid2, dst_ref=leg_imp.artifact_ref,
                                edges=[{"relation": "cross_run_import", "src_run": rid1, "src_ref": f_ref, "src_sha": fetched["sha256"]}],
                            )
                        eq_leg = v62_sources.EvidenceQuery(conn, rid1, v62_sources.head_seq(conn), "v623", "LEAD")
                        self.assertEqual(
                            (eq_leg.source(spoofed_fetch.artifact_ref).status, eq_leg.source(spoofed_fetch.artifact_ref).reason_code),
                            ("UNKNOWN", "ORIGIN_UNPROVEN"),
                        )
                        self.assertEqual(
                            (eq_leg.source(legacy_exec.artifact_ref).status, eq_leg.source(legacy_exec.artifact_ref).reason_code),
                            ("UNKNOWN", "RECORDED_WORKSTATION_EXEC"),
                        )

                        # P0-01: Cross-run import of a plugin output that consumed an unverified script input MUST preserve
                        # the producer's operand custody (UNKNOWN before withdrawal, INELIGIBLE/SOURCE_RETRACTED after)!
                        window = {"start": "2026-01-01T00:00:00Z", "end": "2026-01-01T02:00:00Z"}
                        m_raw_doc = {
                            "site_id": "site_p01", "unit": "kWh", "window": window,
                            "expected_channels": ["hvac"], "reported_loss_kwh": 0.0,
                            "intervals": [
                                {"ts": "2026-01-01T00:00:00Z", "main_kwh": 10.0, "submeters": {"hvac": 10.0}},
                                {"ts": "2026-01-01T01:00:00Z", "main_kwh": 10.0, "submeters": {"hvac": 10.0}},
                            ],
                        }
                        # Produce raw telemetry via gx_exec (unverified script!) with input_refs=[f_ref]
                        script_raw = ws1.exec_command(
                            f"python3 - <<'PYEOF'\nimport pathlib\npathlib.Path('out/p01_raw.json').write_text({json.dumps(m_raw_doc)!r})\nPYEOF",
                            input_refs=[f_ref],
                        )
                        self.assertEqual(script_raw["exit_code"], 0, script_raw["stderr"])
                        script_raw_ref = script_raw["sealed_outputs"][0]["artifact_ref"]
                        st_r1 = workspace_steps.submit_step(
                            conn, rid1, capability="meter-telemetry-ingest@3",
                            inputs={"raw_telemetry": script_raw_ref}, op_id="p01-r1-ingest",
                            actor="lead-b2", root_dir=ws1.root_dir, wait=True, timeout_s=60.0,
                        )
                        self.assertIn(st_r1["status"], ("SUCCEEDED", "REUSED"))
                        r1_series_ref = next(v["artifact_ref"] for v in st_r1["outputs"].values() if v["name"].endswith(".json"))
                        # Cross-run import r1_series_ref into rid2, then run downstream meter-energy-balance@3 in rid2!
                        ws2 = workstation.WorkstationSession(
                            conn, rid2, workstation.workstation_dir_for_run(conn, rid2),
                            actor="lead-b2", check_proxy=False,
                        )
                        try:
                            imp_series_ref = workspace_objects.import_cross_run_ref(conn, rid2, rid1, r1_series_ref, actor="lead-b2")
                            spec2 = ws2.work_dir / "raw" / "spec2.json"
                            spec2.write_text(json.dumps({"site_id": "site_p01", "expected_channels": ["hvac"], "tolerance_kwh": 1.0}), encoding="utf-8")
                            st_r2 = workspace_steps.submit_step(
                                conn, rid2, capability="meter-energy-balance@3",
                                inputs={"telemetry_series": imp_series_ref, "meter_spec": str(spec2)},
                                op_id="p01-r2-balance", actor="lead-b2", root_dir=ws2.root_dir, wait=True, timeout_s=60.0,
                            )
                            self.assertIn(st_r2["status"], ("SUCCEEDED", "REUSED"))
                            r2_bal_ref = next(v["artifact_ref"] for v in st_r2["outputs"].values() if v["name"].endswith(".json"))
                            eq2_p01 = v62_sources.EvidenceQuery(conn, rid2, v62_sources.head_seq(conn), "v623", "LEAD")
                            # Cross-run downstream plugin MUST NOT become ELIGIBLE / VERIFIED_ORIGIN when upstream consumed script output!
                            p01_before = eq2_p01._untyped_input_support(imp_series_ref, frozenset())
                            self.assertEqual((p01_before.status, p01_before.reason_code), ("UNKNOWN", "RECORDED_WORKSTATION_EXEC"))
                            p01_bal_before = eq2_p01._untyped_input_support(r2_bal_ref, frozenset())
                            self.assertEqual((p01_bal_before.status, p01_bal_before.reason_code), ("UNKNOWN", "RECORDED_WORKSTATION_EXEC"))
                            # Architect R02 P0: ENDORSE_QUALITATIVE AND source_endorsement MUST ALSO match producer operand custody!
                            from gx_core.p0 import v621_policy as _v621p
                            eq2_pol = v62_sources.EvidenceQuery(conn, rid2, v62_sources.head_seq(conn), _v621p.pinned(conn, rid2), "LEAD")
                            self.assertEqual(
                                (eq2_pol.assess(imp_series_ref, "ENDORSE_QUALITATIVE").status,
                                 eq2_pol.assess(imp_series_ref, "ENDORSE_QUALITATIVE").reason_code),
                                ("UNKNOWN", "RECORDED_WORKSTATION_EXEC"),
                            )
                            self.assertEqual(
                                (eq2_pol.assess(r2_bal_ref, "ENDORSE_QUALITATIVE").status,
                                 eq2_pol.assess(r2_bal_ref, "ENDORSE_QUALITATIVE").reason_code),
                                ("UNKNOWN", "RECORDED_WORKSTATION_EXEC"),
                            )
                            self.assertEqual(
                                v62_sources.source_endorsement(conn, rid2, v62_sources.head_seq(conn), r2_bal_ref)["at_close"],
                                "RECORDED_WORKSTATION_EXEC",
                            )
                            # Codex R02 P0-01: implicit output_declarations[].source_roles=None binds ALL admitted inputs,
                            # AND fails closed on a real job whose producer manifest is missing/unsealed!
                            from gx_core.domain import ids as _gx_ids
                            impl_job = "job_p01_implicit_roles"
                            unsealed_job = "job_p01_missing_manifest"
                            script_raw_sha = script_raw["sealed_outputs"][0]["sha256"]
                            with store.transaction(conn):
                                for jid in (impl_job, unsealed_job):
                                    conn.execute(
                                        "INSERT INTO jobs(job_id, run_id, capability_id, capability_version, status, "
                                        "idempotency_key, submit_intent_json, input_manifest_ref, created_at) "
                                        "VALUES (?,?,?,?,?,?,?,?,?)",
                                        (jid, rid1, "custom.implicit", "1", "SUCCEEDED",
                                         f"idem-{jid}", "{}", script_raw_ref, "2026-01-01T00:00:00Z"),
                                    )
                                impl_out = ArtifactService(conn).publish_bytes(
                                    namespace=f"{rid1}/impl_out", rel_path="out.json", kind="analysis_output",
                                    media_type="application/json", data=b'{"v":1}\n', run_id=rid1, job_id=impl_job,
                                    actor="lead-b2", origin="JOB_OUTPUT",
                                )
                                unsealed_out = ArtifactService(conn).publish_bytes(
                                    namespace=f"{rid1}/unsealed_out", rel_path="out.json", kind="analysis_output",
                                    media_type="application/json", data=b'{"v":2}\n', run_id=rid1, job_id=unsealed_job,
                                    actor="lead-b2", origin="JOB_OUTPUT",
                                )
                                # Sealed manifest WITHOUT source_roles on output_declarations -> MUST bind all admitted inputs!
                                adm_doc = {
                                    "job_id": impl_job, "run_id": rid1,
                                    "capability": {"id": "custom.implicit", "version": "1"},
                                    "science_contract": {},
                                    "inputs": [{"role": "primary_in", "artifact_ref": script_raw_ref, "sha256": script_raw_sha}],
                                    "output_declarations": [{"name": "out.json"}],
                                }
                                adm_sha = _gx_ids.sha256_of_obj(adm_doc)
                                comp_doc = {
                                    "job_id": impl_job, "admission_sha256": adm_sha, "status": "SUCCEEDED",
                                    "outputs": [{"output_name": "out.json", "declaration_name": "out.json",
                                                 "artifact_ref": impl_out.artifact_ref, "sha256": impl_out.sha256}],
                                }
                                comp_sha = _gx_ids.sha256_of_obj(comp_doc)
                                conn.execute(
                                    "INSERT INTO p0_execution_manifests(job_id, admission_json, admission_sha256, completion_json, completion_sha256) "
                                    "VALUES (?,?,?,?,?)",
                                    (impl_job, json.dumps(adm_doc), adm_sha, json.dumps(comp_doc), comp_sha),
                                )
                                # Historical Batch 1 BACKEND cross-run import of impl_out (no evidence_origin, only workspace_edges!)
                                leg_impl_imp = ArtifactService(conn).publish_bytes(
                                    namespace=f"{rid2}/leg_impl_imp", rel_path="out.json", kind="analysis_output",
                                    media_type="application/json", data=b'{"v":1}\n', run_id=rid2, actor="lead-b2",
                                    origin="BACKEND", provenance={"imported_from_run": rid1, "imported_from_ref": impl_out.artifact_ref},
                                )
                                workspace_objects.record_edges(
                                    conn, dst_run=rid2, dst_ref=leg_impl_imp.artifact_ref,
                                    edges=[{"relation": "cross_run_import", "src_run": rid1, "src_ref": impl_out.artifact_ref, "src_sha": impl_out.sha256}],
                                )
                            eq2_impl = v62_sources.EvidenceQuery(conn, rid2, v62_sources.head_seq(conn), _v621p.pinned(conn, rid2), "LEAD")
                            self.assertEqual(
                                (eq2_impl.assess(leg_impl_imp.artifact_ref, "ENDORSE_QUALITATIVE").status,
                                 eq2_impl.assess(leg_impl_imp.artifact_ref, "ENDORSE_QUALITATIVE").reason_code),
                                ("UNKNOWN", "RECORDED_WORKSTATION_EXEC"),
                            )
                            eq1_unsealed = v62_sources.EvidenceQuery(conn, rid1, v62_sources.head_seq(conn), _v621p.pinned(conn, rid1), "LEAD")
                            self.assertEqual(eq1_unsealed.assess(unsealed_out.artifact_ref, "ENDORSE_QUALITATIVE").status, "UNKNOWN")

                            # --- R04 Regression Suite for Architect R03 (P0, P1) & Codex R03 (P0-01..03, P1-01..02) ---
                            indep_fetched = workstation.fetch_url(
                                conn, rid1, f"http://127.0.0.1:{clash_port}/final.csv?indep=1",
                                root_dir=ws1.root_dir, actor="lead-b2",
                            )
                            indep_ref = indep_fetched["artifact_ref"]
                            indep_sha = indep_fetched["sha256"]

                            # 1) Codex P1-02: script -> plugin -> outer script chain + deeper mixed -> via_plugin -> deep_script!
                            outer_script = ws1.exec_command(
                                "python3 -c 'import pathlib; pathlib.Path(\"out/outer.txt\").write_text(\"from_plugin\\n\")'",
                                input_refs=[r1_series_ref],
                            )
                            self.assertEqual(outer_script["exit_code"], 0, outer_script["stderr"])
                            outer_script_ref = outer_script["sealed_outputs"][0]["artifact_ref"]

                            # 0) Codex R04 P1-03 & Codex R07 P1-02: artifact named `meta.json` MUST return `payload_meta.json`
                            #    (NEVER the GX sidecar `meta.json`) across fetch_url, exec_command auto-seal, SDK seal_file, AND step_status!
                            meta_fetched = workstation.fetch_url(
                                conn, rid1, f"http://127.0.0.1:{clash_port}/meta.json",
                                root_dir=ws1.root_dir, actor="lead-b2",
                            )
                            meta_obj_path = Path(meta_fetched["object_path"])
                            self.assertEqual(meta_obj_path.name, "payload_meta.json")
                            self.assertEqual(meta_obj_path.read_bytes(), _LocalRedirectHandler.payload)
                            sidecar_doc = json.loads((meta_obj_path.parent / "meta.json").read_text(encoding="utf-8"))
                            self.assertEqual(sidecar_doc["workspace_path"], str(meta_obj_path))

                            meta_exec = ws1.exec_command(
                                "python3 -c 'import pathlib; pathlib.Path(\"out/meta.json\").write_text(\"{\\\"payload\\\": 1}\\n\")'",
                            )
                            self.assertEqual(meta_exec["exit_code"], 0, meta_exec["stderr"])
                            meta_exec_path = Path(meta_exec["sealed_outputs"][0]["object_path"])
                            self.assertEqual(meta_exec_path.name, "payload_meta.json")
                            self.assertEqual(meta_exec_path.read_text(encoding="utf-8"), '{"payload": 1}\n')

                            sdk_meta_res = ws1.exec_command(
                                "python3 -c 'import json, pathlib, gx; p=pathlib.Path(\"sdk_meta/meta.json\"); p.parent.mkdir(exist_ok=True); p.write_text(\"{\\\"sdk\\\": 2}\\n\"); print(json.dumps(gx.seal(str(p))))'",
                            )
                            self.assertEqual(sdk_meta_res["exit_code"], 0, sdk_meta_res["stderr"])
                            sdk_meta_doc = json.loads(sdk_meta_res["stdout"].strip().splitlines()[-1])
                            sdk_meta_path = Path(sdk_meta_doc["object_path"])
                            self.assertEqual(sdk_meta_path.name, "payload_meta.json")
                            self.assertEqual(sdk_meta_path.read_text(encoding="utf-8"), '{"sdk": 2}\n')

                            # step_status for a plugin output named `meta.json` (both job_id outputs AND fallback result_ref path)
                            with store.transaction(conn):
                                mstep_job = "job_r08_meta_out"
                                conn.execute(
                                    "INSERT INTO jobs(job_id, run_id, capability_id, capability_version, status, "
                                    "idempotency_key, submit_intent_json, input_manifest_ref, created_at) "
                                    "VALUES (?,?,?,?,?,?,?,?,?)",
                                    (mstep_job, rid1, "custom.r08", "1", "SUCCEEDED", "idem-r08-meta", "{}", f_ref, "2026-01-01T00:00:00Z"),
                                )
                                meta_job_art = ArtifactService(conn).publish_bytes(
                                    namespace=f"{rid1}/r08_meta", rel_path="files/meta.json", kind="json_report",
                                    media_type="application/json", data=b'{"metric": 42}\n',
                                    run_id=rid1, job_id=mstep_job, actor="lead-b2", origin="JOB_OUTPUT",
                                    provenance={"output_name": "meta.json"},
                                )
                                b_row = conn.execute("SELECT branch_id, decision_ref FROM v6_branches WHERE run_id=? LIMIT 1", (rid1,)).fetchone()
                                conn.execute(
                                    "INSERT INTO v6_nodes(node_id, run_id, branch_id, version, decision_ref, "
                                    "spec_json, operation_key, status, job_id, result_ref) VALUES (?,?,?,?,?,?,?,?,?,?)",
                                    ("wsn_r08_meta_1", rid1, b_row["branch_id"], 1, b_row["decision_ref"], "{}", "op-r08-m1", "SUCCEEDED", mstep_job, meta_job_art.artifact_ref),
                                )
                                conn.execute(
                                    "INSERT INTO v6_nodes(node_id, run_id, branch_id, version, decision_ref, "
                                    "spec_json, operation_key, status, job_id, result_ref) VALUES (?,?,?,?,?,?,?,?,?,?)",
                                    ("wsn_r08_meta_2", rid1, b_row["branch_id"], 1, b_row["decision_ref"], "{}", "op-r08-m2", "SUCCEEDED", None, meta_job_art.artifact_ref),
                                )
                            ws1.refresh_views()
                            for m_nid in ("wsn_r08_meta_1", "wsn_r08_meta_2"):
                                st_meta = workspace_steps.step_status(conn, rid1, node_id=m_nid, advance=False, root_dir=ws1.root_dir)
                                m_entry = st_meta["outputs"]["meta.json"]
                                m_path = Path(m_entry["path"])
                                self.assertEqual(m_path.name, "payload_meta.json")
                                self.assertEqual(m_path.read_bytes(), b'{"metric": 42}\n')

                            # 2) Architect P0 + Codex P0-02: Dual-endpoint output (left=script, right=indep_ref),
                            #    both direct AND imported into rid2 (modern + historical BACKEND)!
                            dual_job = "job_r04_dual_ep"
                            via_job = "job_r05_via_dual_whole"
                            mid_mixed_job = "job_r06_mid_mixed_ctrl"
                            mixed_ce_job = "job_r07_mixed_claim_and_epdep"
                            good_eval_job = "job_r07_good_eval_order"
                            # 3) Codex P0-03: Implicit source_roles=None, 2 inputs (indep_ref + script_raw_ref), 2 scalar endpoints!
                            multi_impl_job = "job_r04_multi_impl"
                            # 4) Codex P0-01: Downstream claim explicitly consuming endpoint `left` of a job with MISSING manifest!
                            downstream_missing_job = "job_r04_ds_missing_manifest"
                            # 5) Architect P1 + Codex P1-01: Job with CORRUPTED manifest completion digest (integrity_mismatch)!
                            corrupt_job = "job_r04_corrupt_manifest"
                            with store.transaction(conn):
                                for jid in (dual_job, via_job, mid_mixed_job, mixed_ce_job, good_eval_job, multi_impl_job, downstream_missing_job, corrupt_job):
                                    conn.execute(
                                        "INSERT INTO jobs(job_id, run_id, capability_id, capability_version, status, "
                                        "idempotency_key, submit_intent_json, input_manifest_ref, created_at) "
                                        "VALUES (?,?,?,?,?,?,?,?,?)",
                                        (jid, rid1, "custom.r04", "1", "SUCCEEDED",
                                         f"idem-{jid}", "{}", script_raw_ref, "2026-01-01T00:00:00Z"),
                                    )
                                dual_out = ArtifactService(conn).publish_bytes(
                                    namespace=f"{rid1}/dual_out", rel_path="dual.json", kind="analysis_output",
                                    media_type="application/json", data=b'{"left":1,"right":2}\n',
                                    run_id=rid1, job_id=dual_job, actor="lead-b2", origin="JOB_OUTPUT",
                                )
                                via_out = ArtifactService(conn).publish_bytes(
                                    namespace=f"{rid1}/via_out", rel_path="via.json", kind="analysis_output",
                                    media_type="application/json", data=b'{"sum":3}\n',
                                    run_id=rid1, job_id=via_job, actor="lead-b2", origin="JOB_OUTPUT",
                                )
                                mid_mixed_out = ArtifactService(conn).publish_bytes(
                                    namespace=f"{rid1}/mid_mixed", rel_path="mid.json", kind="analysis_output",
                                    media_type="application/json", data=b'{"derived_ep":1,"ctrl_ep":9}\n',
                                    run_id=rid1, job_id=mid_mixed_job, actor="lead-b2", origin="JOB_OUTPUT",
                                )
                                mixed_ce_out = ArtifactService(conn).publish_bytes(
                                    namespace=f"{rid1}/mixed_ce", rel_path="mixed_ce.json", kind="analysis_output",
                                    media_type="application/json", data=b'{"left":1,"right":2,"total":3}\n',
                                    run_id=rid1, job_id=mixed_ce_job, actor="lead-b2", origin="JOB_OUTPUT",
                                )
                                good_eval_out = ArtifactService(conn).publish_bytes(
                                    namespace=f"{rid1}/good_eval", rel_path="good.json", kind="analysis_output",
                                    media_type="application/json", data=b'{"v":7}\n',
                                    run_id=rid1, job_id=good_eval_job, actor="lead-b2", origin="JOB_OUTPUT",
                                )
                                multi_impl_out = ArtifactService(conn).publish_bytes(
                                    namespace=f"{rid1}/multi_impl", rel_path="multi.json", kind="analysis_output",
                                    media_type="application/json", data=b'{"m1":1,"m2":2}\n',
                                    run_id=rid1, job_id=multi_impl_job, actor="lead-b2", origin="JOB_OUTPUT",
                                )
                                ds_miss_out = ArtifactService(conn).publish_bytes(
                                    namespace=f"{rid1}/ds_miss", rel_path="ds.json", kind="analysis_output",
                                    media_type="application/json", data=b'{"val":3}\n',
                                    run_id=rid1, job_id=downstream_missing_job, actor="lead-b2", origin="JOB_OUTPUT",
                                )
                                corrupt_out = ArtifactService(conn).publish_bytes(
                                    namespace=f"{rid1}/corrupt_out", rel_path="bad.json", kind="analysis_output",
                                    media_type="application/json", data=b'{"v":9}\n',
                                    run_id=rid1, job_id=corrupt_job, actor="lead-b2", origin="JOB_OUTPUT",
                                )
                                # Dual-endpoint manifest (`left` -> script_raw_ref, `right` -> indep_ref)
                                dual_adm = {
                                    "job_id": dual_job, "run_id": rid1,
                                    "capability": {"id": "custom.r04", "version": "1"},
                                    "science_contract": {
                                        "claim_dependencies": {
                                            "dual.json": {
                                                "left": {"required_roles": ["left_in"], "metrics": ["left"]},
                                                "right": {"required_roles": ["right_in"], "metrics": ["right"]},
                                            }
                                        }
                                    },
                                    "inputs": [
                                        {"role": "left_in", "artifact_ref": script_raw_ref, "sha256": script_raw_sha},
                                        {"role": "right_in", "artifact_ref": indep_ref, "sha256": indep_sha},
                                    ],
                                    "output_declarations": [{
                                        "name": "dual.json",
                                        "source_roles": ["left_in", "right_in"],
                                        "metric_specs": {"left": {"unit": "1"}, "right": {"unit": "1"}},
                                    }],
                                }
                                dual_adm_sha = _gx_ids.sha256_of_obj(dual_adm)
                                dual_comp = {
                                    "job_id": dual_job, "admission_sha256": dual_adm_sha, "status": "SUCCEEDED",
                                    "outputs": [{
                                        "output_name": "dual.json", "declaration_name": "dual.json",
                                        "artifact_ref": dual_out.artifact_ref, "sha256": dual_out.sha256,
                                        "claim_dependencies": {
                                            "left": {"inputs": [{"role": "left_in", "artifact_ref": script_raw_ref, "sha256": script_raw_sha}], "metrics": ["left"], "missing_roles": []},
                                            "right": {"inputs": [{"role": "right_in", "artifact_ref": indep_ref, "sha256": indep_sha}], "metrics": ["right"], "missing_roles": []},
                                        },
                                    }],
                                }
                                conn.execute(
                                    "INSERT INTO p0_execution_manifests VALUES (?,?,?,?,?)",
                                    (dual_job, json.dumps(dual_adm), dual_adm_sha, json.dumps(dual_comp), _gx_ids.sha256_of_obj(dual_comp)),
                                )
                                # Whole-file intermediate plugin consuming dual_out (Codex R04 P1-02)
                                via_adm = {
                                    "job_id": via_job, "run_id": rid1,
                                    "capability": {"id": "custom.r04", "version": "1"},
                                    "science_contract": {},
                                    "inputs": [{"role": "src", "artifact_ref": dual_out.artifact_ref, "sha256": dual_out.sha256}],
                                    "output_declarations": [{"name": "via.json", "source_roles": ["src"]}],
                                }
                                via_adm_sha = _gx_ids.sha256_of_obj(via_adm)
                                via_comp = {
                                    "job_id": via_job, "admission_sha256": via_adm_sha, "status": "SUCCEEDED",
                                    "outputs": [{"output_name": "via.json", "declaration_name": "via.json",
                                                 "artifact_ref": via_out.artifact_ref, "sha256": via_out.sha256}],
                                }
                                conn.execute(
                                    "INSERT INTO p0_execution_manifests VALUES (?,?,?,?,?)",
                                    (via_job, json.dumps(via_adm), via_adm_sha, json.dumps(via_comp), _gx_ids.sha256_of_obj(via_comp)),
                                )
                                # Codex R05 P1-03: intermediate mixed-endpoint plugin (derived_ep=dual_out whole-file, ctrl_ep=indep_ref)
                                mid_adm = {
                                    "job_id": mid_mixed_job, "run_id": rid1,
                                    "capability": {"id": "custom.r04", "version": "1"},
                                    "science_contract": {
                                        "claim_dependencies": {
                                            "mid.json": {
                                                "derived_ep": {"required_roles": ["up_mixed"], "metrics": ["derived_ep"]},
                                                "ctrl_ep": {"required_roles": ["ctrl_in"], "metrics": ["ctrl_ep"]},
                                            }
                                        }
                                    },
                                    "inputs": [
                                        {"role": "up_mixed", "artifact_ref": dual_out.artifact_ref, "sha256": dual_out.sha256},
                                        {"role": "ctrl_in", "artifact_ref": indep_ref, "sha256": indep_sha},
                                    ],
                                    "output_declarations": [{
                                        "name": "mid.json",
                                        "source_roles": ["up_mixed", "ctrl_in"],
                                        "metric_specs": {"derived_ep": {"unit": "1"}, "ctrl_ep": {"unit": "1"}},
                                    }],
                                }
                                mid_adm_sha = _gx_ids.sha256_of_obj(mid_adm)
                                mid_comp = {
                                    "job_id": mid_mixed_job, "admission_sha256": mid_adm_sha, "status": "SUCCEEDED",
                                    "outputs": [{
                                        "output_name": "mid.json", "declaration_name": "mid.json",
                                        "artifact_ref": mid_mixed_out.artifact_ref, "sha256": mid_mixed_out.sha256,
                                        "claim_dependencies": {
                                            "derived_ep": {"inputs": [{"role": "up_mixed", "artifact_ref": dual_out.artifact_ref, "sha256": dual_out.sha256}], "metrics": ["derived_ep"], "missing_roles": []},
                                            "ctrl_ep": {"inputs": [{"role": "ctrl_in", "artifact_ref": indep_ref, "sha256": indep_sha}], "metrics": ["ctrl_ep"], "missing_roles": []},
                                        },
                                    }],
                                }
                                conn.execute(
                                    "INSERT INTO p0_execution_manifests VALUES (?,?,?,?,?)",
                                    (mid_mixed_job, json.dumps(mid_adm), mid_adm_sha, json.dumps(mid_comp), _gx_ids.sha256_of_obj(mid_comp)),
                                )
                                # Codex #1 R06 P0-02 == Codex2 R06 P0-01: explicit claim for `right` + default endpoint_dependency for `left`!
                                mce_adm = {
                                    "job_id": mixed_ce_job, "run_id": rid1,
                                    "capability": {"id": "custom.r04", "version": "1"},
                                    "science_contract": {
                                        "claim_dependencies": {
                                            "mixed_ce.json": {
                                                "right": {"required_roles": ["right_in"], "metrics": ["right"]},
                                            }
                                        }
                                    },
                                    "inputs": [
                                        {"role": "left_in", "artifact_ref": script_raw_ref, "sha256": script_raw_sha},
                                        {"role": "right_in", "artifact_ref": indep_ref, "sha256": indep_sha},
                                    ],
                                    "output_declarations": [{
                                        "name": "mixed_ce.json",
                                        "source_roles": ["left_in", "right_in"],
                                        "metric_specs": {"left": {"unit": "1"}, "right": {"unit": "1"}},
                                    }],
                                }
                                mce_adm_sha = _gx_ids.sha256_of_obj(mce_adm)
                                mce_comp = {
                                    "job_id": mixed_ce_job, "admission_sha256": mce_adm_sha, "status": "SUCCEEDED",
                                    "outputs": [{
                                        "output_name": "mixed_ce.json", "declaration_name": "mixed_ce.json",
                                        "artifact_ref": mixed_ce_out.artifact_ref, "sha256": mixed_ce_out.sha256,
                                        "claim_dependencies": {
                                            "right": {"inputs": [{"role": "right_in", "artifact_ref": indep_ref, "sha256": indep_sha}], "metrics": ["right"], "missing_roles": []},
                                        },
                                    }],
                                }
                                conn.execute(
                                    "INSERT INTO p0_execution_manifests VALUES (?,?,?,?,?)",
                                    (mixed_ce_job, json.dumps(mce_adm), mce_adm_sha, json.dumps(mce_comp), _gx_ids.sha256_of_obj(mce_comp)),
                                )
                                # Codex #1 R06 P0-01: second eligible producer with explicit claim for `[B, A]` vs `[A, B]` parent-order test!
                                ge_adm = {
                                    "job_id": good_eval_job, "run_id": rid1,
                                    "capability": {"id": "custom.r04", "version": "1"},
                                    "science_contract": {
                                        "claim_dependencies": {
                                            "good.json": {"v": {"required_roles": ["good_in"], "metrics": ["v"]}},
                                        }
                                    },
                                    "inputs": [{"role": "good_in", "artifact_ref": indep_ref, "sha256": indep_sha}],
                                    "output_declarations": [{"name": "good.json", "source_roles": ["good_in"], "metric_specs": {"v": {"unit": "1"}}}],
                                }
                                ge_adm_sha = _gx_ids.sha256_of_obj(ge_adm)
                                ge_comp = {
                                    "job_id": good_eval_job, "admission_sha256": ge_adm_sha, "status": "SUCCEEDED",
                                    "outputs": [{
                                        "output_name": "good.json", "declaration_name": "good.json",
                                        "artifact_ref": good_eval_out.artifact_ref, "sha256": good_eval_out.sha256,
                                        "claim_dependencies": {
                                            "v": {"inputs": [{"role": "good_in", "artifact_ref": indep_ref, "sha256": indep_sha}], "metrics": ["v"], "missing_roles": []},
                                        },
                                    }],
                                }
                                conn.execute(
                                    "INSERT INTO p0_execution_manifests VALUES (?,?,?,?,?)",
                                    (good_eval_job, json.dumps(ge_adm), ge_adm_sha, json.dumps(ge_comp), _gx_ids.sha256_of_obj(ge_comp)),
                                )
                                # Multi-parent DERIVED_SAME_SOURCE copies in BOTH orders `[dual_out, good_eval_out]` and `[good_eval_out, dual_out]`!
                                copy_ab = ArtifactService(conn).publish_bytes(
                                    namespace=f"{rid1}/copy_ab", rel_path="ab.json", kind="analysis_output",
                                    media_type="application/json", data=b'{"v":7}\n', run_id=rid1, actor="lead-b2", origin="BACKEND",
                                    evidence_origin={"kind": "DERIVED_SAME_SOURCE", "parents": [dual_out.artifact_ref, good_eval_out.artifact_ref], "activity_id": "copy_ab"},
                                )
                                copy_ba = ArtifactService(conn).publish_bytes(
                                    namespace=f"{rid1}/copy_ba", rel_path="ba.json", kind="analysis_output",
                                    media_type="application/json", data=b'{"v":7}\n', run_id=rid1, actor="lead-b2", origin="BACKEND",
                                    evidence_origin={"kind": "DERIVED_SAME_SOURCE", "parents": [good_eval_out.artifact_ref, dual_out.artifact_ref], "activity_id": "copy_ba"},
                                )
                                # Architect R06 P0-01: newly submitted HOST_PUT raw_telemetry (`ORIGIN_UNPROVEN`) into real meter plugins!
                                m_raw_hp = {**m_raw_doc, "site_id": "site_hp_r07"}
                                hostput_raw = ArtifactService(conn).publish_bytes(
                                    namespace=f"{rid1}/hostput_raw", rel_path="raw_hostput.json", kind="raw_telemetry",
                                    media_type="application/json", data=json.dumps(m_raw_hp).encode("utf-8"),
                                    run_id=rid1, actor="lead-b2", origin="HOST_PUT",
                                )
                                # Implicit multi-input multi-endpoint manifest (NO source_roles!)
                                multi_adm = {
                                    "job_id": multi_impl_job, "run_id": rid1,
                                    "capability": {"id": "custom.r04", "version": "1"},
                                    "science_contract": {},
                                    "inputs": [
                                        {"role": "a", "artifact_ref": indep_ref, "sha256": indep_sha},
                                        {"role": "b", "artifact_ref": script_raw_ref, "sha256": script_raw_sha},
                                    ],
                                    "output_declarations": [{
                                        "name": "multi.json",
                                        "metric_specs": {"m1": {"unit": "1"}, "m2": {"unit": "1"}},
                                    }],
                                }
                                multi_adm_sha = _gx_ids.sha256_of_obj(multi_adm)
                                multi_comp = {
                                    "job_id": multi_impl_job, "admission_sha256": multi_adm_sha, "status": "SUCCEEDED",
                                    "outputs": [{
                                        "output_name": "multi.json", "declaration_name": "multi.json",
                                        "artifact_ref": multi_impl_out.artifact_ref, "sha256": multi_impl_out.sha256,
                                    }],
                                }
                                conn.execute(
                                    "INSERT INTO p0_execution_manifests VALUES (?,?,?,?,?)",
                                    (multi_impl_job, json.dumps(multi_adm), multi_adm_sha, json.dumps(multi_comp), _gx_ids.sha256_of_obj(multi_comp)),
                                )
                                # Downstream claim consuming endpoint `ep1` of unsealed_out (whose manifest is MISSING!)
                                ds_adm = {
                                    "job_id": downstream_missing_job, "run_id": rid1,
                                    "capability": {"id": "custom.r04", "version": "1"},
                                    "science_contract": {
                                        "claim_dependencies": {
                                            "ds.json": {
                                                "val": {"required_roles": ["up"], "input_endpoints": {"up": "ep1"}, "metrics": ["val"]},
                                            }
                                        }
                                    },
                                    "inputs": [{"role": "up", "artifact_ref": unsealed_out.artifact_ref, "sha256": unsealed_out.sha256}],
                                    "output_declarations": [{"name": "ds.json", "source_roles": ["up"], "metric_specs": {"val": {"unit": "1"}}}],
                                }
                                ds_adm_sha = _gx_ids.sha256_of_obj(ds_adm)
                                ds_comp = {
                                    "job_id": downstream_missing_job, "admission_sha256": ds_adm_sha, "status": "SUCCEEDED",
                                    "outputs": [{
                                        "output_name": "ds.json", "declaration_name": "ds.json",
                                        "artifact_ref": ds_miss_out.artifact_ref, "sha256": ds_miss_out.sha256,
                                        "claim_dependencies": {
                                            "val": {
                                                "inputs": [{"role": "up", "artifact_ref": unsealed_out.artifact_ref, "sha256": unsealed_out.sha256, "endpoint": "ep1"}],
                                                "metrics": ["val"], "missing_roles": [],
                                            }
                                        },
                                    }],
                                }
                                conn.execute(
                                    "INSERT INTO p0_execution_manifests VALUES (?,?,?,?,?)",
                                    (downstream_missing_job, json.dumps(ds_adm), ds_adm_sha, json.dumps(ds_comp), _gx_ids.sha256_of_obj(ds_comp)),
                                )
                                # Corrupted manifest (mismatched completion_sha256 -> integrity_mismatch!)
                                corr_adm = {
                                    "job_id": corrupt_job, "run_id": rid1,
                                    "capability": {"id": "custom.r04", "version": "1"},
                                    "science_contract": {},
                                    "inputs": [{"role": "in", "artifact_ref": indep_ref, "sha256": indep_sha}],
                                    "output_declarations": [{"name": "bad.json"}],
                                }
                                corr_adm_sha = _gx_ids.sha256_of_obj(corr_adm)
                                corr_comp = {
                                    "job_id": corrupt_job, "admission_sha256": corr_adm_sha, "status": "SUCCEEDED",
                                    "outputs": [{"output_name": "bad.json", "declaration_name": "bad.json",
                                                 "artifact_ref": corrupt_out.artifact_ref, "sha256": corrupt_out.sha256}],
                                }
                                conn.execute(
                                    "INSERT INTO p0_execution_manifests VALUES (?,?,?,?,?)",
                                    (corrupt_job, json.dumps(corr_adm), corr_adm_sha, json.dumps(corr_comp), "0" * 64),
                                )
                                # Historical BACKEND import of dual_out into rid2
                                dual_leg_imp = ArtifactService(conn).publish_bytes(
                                    namespace=f"{rid2}/dual_leg_imp", rel_path="dual.json", kind="analysis_output",
                                    media_type="application/json", data=b'{"left":1,"right":2}\n',
                                    run_id=rid2, actor="lead-b2", origin="BACKEND",
                                    provenance={"imported_from_run": rid1, "imported_from_ref": dual_out.artifact_ref},
                                )
                                workspace_objects.record_edges(
                                    conn, dst_run=rid2, dst_ref=dual_leg_imp.artifact_ref,
                                    edges=[{"relation": "cross_run_import", "src_run": rid1, "src_ref": dual_out.artifact_ref, "src_sha": dual_out.sha256}],
                                )
                            st_hp_r1 = workspace_steps.submit_step(
                                conn, rid1, capability="meter-telemetry-ingest@3",
                                inputs={"raw_telemetry": hostput_raw.artifact_ref}, op_id="r07-hp-r1",
                                actor="lead-b2", root_dir=ws1.root_dir, wait=True, timeout_s=60.0,
                            )
                            self.assertIn(st_hp_r1["status"], ("SUCCEEDED", "REUSED"))
                            hp_r1_series = next(v["artifact_ref"] for v in st_hp_r1["outputs"].values() if v["name"].endswith(".json"))
                            hp_imp_series = workspace_objects.import_cross_run_ref(conn, rid2, rid1, hp_r1_series, actor="lead-b2")
                            spec2_hp = ws2.work_dir / "raw" / "spec2_hp.json"
                            spec2_hp.write_text(json.dumps({"site_id": "site_hp_r07", "expected_channels": ["hvac"], "tolerance_kwh": 1.0}), encoding="utf-8")
                            st_hp_r2 = workspace_steps.submit_step(
                                conn, rid2, capability="meter-energy-balance@3",
                                inputs={"telemetry_series": hp_imp_series, "meter_spec": str(spec2_hp)},
                                op_id="r07-hp-r2", actor="lead-b2", root_dir=ws2.root_dir, wait=True, timeout_s=60.0,
                            )
                            self.assertIn(st_hp_r2["status"], ("SUCCEEDED", "REUSED"), st_hp_r2)
                            hp_r2_bal = next(v["artifact_ref"] for v in st_hp_r2["outputs"].values() if v["name"].endswith(".json"))
                            hp_head = v62_sources.head_seq(conn)
                            eq1_hp = v62_sources.EvidenceQuery(conn, rid1, hp_head, _v621p.pinned(conn, rid1), "LEAD")
                            eq2_hp = v62_sources.EvidenceQuery(conn, rid2, hp_head, _v621p.pinned(conn, rid2), "LEAD")
                            eq1_hp.index_scientific_rows([{"measurement_key": "mk_hp_s", "source_artifact_ref": hp_r1_series, "status": "OBSERVED_NO_THRESHOLD", "dimension": "series"}])
                            eq2_hp.index_scientific_rows([{"measurement_key": "mk_hp_b", "source_artifact_ref": hp_r2_bal, "status": "OBSERVED_NO_THRESHOLD", "dimension": "balance"}])
                            # Architect R06 P0-01: Explicitly bound HOST_PUT data (`ORIGIN_UNPROVEN`) MUST stay UNKNOWN (NEVER ELIGIBLE)!
                            self.assertEqual(
                                (eq1_hp.assess(hp_r1_series, "REPORT_FORMAL_METRIC", measurement={"measurement_key": "mk_hp_s"}).status,
                                 eq1_hp.assess(hp_r1_series, "REPORT_FORMAL_METRIC", measurement={"measurement_key": "mk_hp_s"}).reason_code),
                                ("UNKNOWN", "ORIGIN_UNPROVEN"),
                            )
                            self.assertEqual(
                                (eq2_hp.assess(hp_r2_bal, "REPORT_FORMAL_METRIC", measurement={"measurement_key": "mk_hp_b"}).status,
                                 eq2_hp.assess(hp_r2_bal, "REPORT_FORMAL_METRIC", measurement={"measurement_key": "mk_hp_b"}).reason_code),
                                ("UNKNOWN", "ORIGIN_UNPROVEN"),
                            )
                            self.assertEqual(eq2_hp.assess(hp_r2_bal, "REPORT_FORMAL_METRIC").status, "UNKNOWN")
                            self.assertEqual(eq2_hp.assess_scientific_row_custody(hp_r2_bal, {"dimension": "balance"}).status, "UNKNOWN")
                            dual_imp_ref = workspace_objects.import_cross_run_ref(conn, rid2, rid1, dual_out.artifact_ref, actor="lead-b2")
                            multi_imp_ref = workspace_objects.import_cross_run_ref(conn, rid2, rid1, multi_impl_out.artifact_ref, actor="lead-b2")
                            deep_script = ws1.exec_command(
                                "python3 -c 'import pathlib; pathlib.Path(\"out/deep.txt\").write_text(\"via_dual\\n\")'",
                                input_refs=[via_out.artifact_ref],
                            )
                            self.assertEqual(deep_script["exit_code"], 0, deep_script["stderr"])
                            deep_script_ref = deep_script["sealed_outputs"][0]["artifact_ref"]
                            deep_nested_script = ws1.exec_command(
                                "python3 -c 'import pathlib; pathlib.Path(\"out/deep_nested.txt\").write_text(\"via_mid_mixed\\n\")'",
                                input_refs=[mid_mixed_out.artifact_ref],
                            )
                            self.assertEqual(deep_nested_script["exit_code"], 0, deep_nested_script["stderr"])
                            deep_nested_ref = deep_nested_script["sealed_outputs"][0]["artifact_ref"]

                            # Architect R05 P0-01: deleting OR corrupting Run A's manifest (`meter-telemetry-ingest@3`)
                            # MUST NEVER upgrade Run B's downstream `meter-energy-balance@3` unbound `measurement_key`
                            # or untyped formal assessment from UNKNOWN to ELIGIBLE!
                            r1_job_id = st_r1["job_id"]
                            for a_mode in ("missing", "corrupt"):
                                a_db = tmp / f"arch_r05_{a_mode}.db"
                                ac = store.open_store(a_db)
                                try:
                                    conn.backup(ac)
                                    if a_mode == "missing":
                                        ac.execute("DELETE FROM p0_execution_manifests WHERE job_id=?", (r1_job_id,))
                                    else:
                                        ac.execute("UPDATE p0_execution_manifests SET completion_sha256=? WHERE job_id=?", ("0" * 64, r1_job_id))
                                    ac.commit()
                                    a_head = v62_sources.head_seq(ac)
                                    aeq2 = v62_sources.EvidenceQuery(ac, rid2, a_head, _v621p.pinned(ac, rid2), "LEAD")
                                    aeq2.index_scientific_rows([
                                        {"measurement_key": "mk_balance", "source_artifact_ref": r2_bal_ref, "status": "OBSERVED_NO_THRESHOLD", "dimension": "balance"},
                                    ])
                                    self.assertEqual(aeq2.assess(r2_bal_ref, "ENDORSE_QUALITATIVE").status, "UNKNOWN", a_mode)
                                    self.assertEqual(aeq2.assess(r2_bal_ref, "REPORT_FORMAL_METRIC").status, "UNKNOWN", a_mode)
                                    self.assertEqual(
                                        aeq2.assess(r2_bal_ref, "REPORT_FORMAL_METRIC", measurement={"measurement_key": "mk_balance"}).status,
                                        "UNKNOWN", a_mode,
                                    )
                                finally:
                                    ac.close()

                            head_r04 = v62_sources.head_seq(conn)
                            eq1_r04 = v62_sources.EvidenceQuery(conn, rid1, head_r04, _v621p.pinned(conn, rid1), "LEAD")
                            eq2_r04 = v62_sources.EvidenceQuery(conn, rid2, head_r04, _v621p.pinned(conn, rid2), "LEAD")
                            # P0-01: missing upstream manifest -> downstream endpoint-consuming claim MUST be UNKNOWN, NOT ELIGIBLE!
                            self.assertEqual(eq1_r04.endpoint_support(ds_miss_out.artifact_ref, "val").status, "UNKNOWN")
                            self.assertEqual(v62_sources.source_endorsement(conn, rid1, head_r04, ds_miss_out.artifact_ref)["current"], "UNKNOWN")
                            # P0-02 (before withdrawal): mixed script+verified endpoints -> UNKNOWN/RECORDED_WORKSTATION_EXEC on direct + both imports!
                            for q, r_id, ref_x in (
                                (eq1_r04, rid1, dual_out.artifact_ref),
                                (eq2_r04, rid2, dual_imp_ref),
                                (eq2_r04, rid2, dual_leg_imp.artifact_ref),
                            ):
                                self.assertEqual(
                                    (q.assess(ref_x, "ENDORSE_QUALITATIVE").status, q.assess(ref_x, "ENDORSE_QUALITATIVE").reason_code),
                                    ("UNKNOWN", "RECORDED_WORKSTATION_EXEC"),
                                )
                                self.assertEqual(v62_sources.source_endorsement(conn, r_id, head_r04, ref_x)["current"], "RECORDED_WORKSTATION_EXEC")
                            self.assertEqual(eq1_r04.endpoint_support(dual_out.artifact_ref, "right").status, "ELIGIBLE")
                            # P0-03 (before withdrawal): implicit multi-input multi-endpoint -> UNKNOWN/RECORDED_WORKSTATION_EXEC!
                            self.assertEqual(
                                (eq1_r04.assess(multi_impl_out.artifact_ref, "ENDORSE_QUALITATIVE").status,
                                 eq1_r04.assess(multi_impl_out.artifact_ref, "ENDORSE_QUALITATIVE").reason_code),
                                ("UNKNOWN", "RECORDED_WORKSTATION_EXEC"),
                            )
                            self.assertEqual(
                                (eq2_r04.assess(multi_imp_ref, "ENDORSE_QUALITATIVE").status,
                                 eq2_r04.assess(multi_imp_ref, "ENDORSE_QUALITATIVE").reason_code),
                                ("UNKNOWN", "RECORDED_WORKSTATION_EXEC"),
                            )
                            # P1-01 / Architect P1: corrupted manifest digest MUST NOT raise SchemaInvalid -> returns UNKNOWN!
                            self.assertEqual(eq1_r04.assess(corrupt_out.artifact_ref, "ENDORSE_QUALITATIVE").status, "UNKNOWN")
                            self.assertEqual(v62_sources.source_endorsement(conn, rid1, head_r04, corrupt_out.artifact_ref)["current"], "UNKNOWN")
                            # P1-02 (before withdrawal): outer script over plugin over script -> UNKNOWN/RECORDED_WORKSTATION_EXEC!
                            self.assertEqual(
                                (eq1_r04.source(outer_script_ref).status, eq1_r04.source(outer_script_ref).reason_code),
                                ("UNKNOWN", "RECORDED_WORKSTATION_EXEC"),
                            )
                        finally:
                            ws2.close()

                        # 3. Incremental projection watermark:
                        #    - Unchanged refresh skips cleanly (skipped_unchanged=True)
                        #    - Transient artifact read failure NEVER persists watermark -> next refresh recovers automatically (P1-02)!
                        #    - Damaged projection (missing OR byte-altered payload!) invalidates cache automatically (P1-03)!
                        p_first = ws1.refresh_views()
                        p_second = ws1.refresh_views()
                        self.assertTrue(p_second.get("skipped_unchanged"))
                        # Alter 1 byte of projected payload (keeping exact file length!) -> MUST miss cache and restore!
                        proj_f = ws1.root_dir / "objects" / f_ref / "final.csv"
                        orig_bytes = proj_f.read_bytes()
                        os.chmod(proj_f, 0o600)
                        proj_f.write_bytes(b"X" + orig_bytes[1:])
                        p_tamper = ws1.refresh_views()
                        self.assertFalse(p_tamper.get("skipped_unchanged"))
                        self.assertEqual(proj_f.read_bytes(), orig_bytes)
                        # Alter 1 byte of projected meta.json (same length!) -> MUST miss cache and restore!
                        proj_meta = ws1.root_dir / "objects" / f_ref / "meta.json"
                        orig_meta = proj_meta.read_bytes()
                        os.chmod(proj_meta, 0o600)
                        proj_meta.write_bytes(orig_meta[:-2] + b"X\n")
                        p_meta_tamper = ws1.refresh_views()
                        self.assertFalse(p_meta_tamper.get("skipped_unchanged"))
                        self.assertEqual(proj_meta.read_bytes(), orig_meta)
                        # Codex R05 P1-04: Pre-R05 `.projection_state.json` lacking `layout_version` MUST miss cache
                        # on resume and repair any R04 colliding `meta.json` payload!
                        st_path = ws1.root_dir / ".projection_state.json"
                        st_doc = json.loads(st_path.read_bytes().decode("utf-8"))
                        st_doc.pop("layout_version", None)
                        os.chmod(st_path, 0o600)
                        st_path.write_text(json.dumps(st_doc), encoding="utf-8")
                        p_upgrade = ws1.refresh_views()
                        self.assertFalse(p_upgrade.get("skipped_unchanged"))
                        self.assertEqual(meta_obj_path.read_bytes(), _LocalRedirectHandler.payload)
                        # Delete projected payload -> next refresh MUST miss cache and restore the file!
                        os.chmod(proj_f.parent, 0o700)
                        proj_f.unlink()
                        p_heal = ws1.refresh_views()
                        self.assertFalse(p_heal.get("skipped_unchanged"))
                        self.assertTrue(proj_f.is_file())
                        # Simulate transient ArtifactService.read_bytes failure -> must NOT cache incomplete projection!
                        with patch.object(ArtifactService, "read_bytes", side_effect=OSError("transient disk error")):
                            p_err = ws1.refresh_views(force=True)
                        self.assertFalse(p_err.get("complete"))
                        self.assertFalse((ws1.root_dir / ".projection_state.json").exists())
                        p_recov = ws1.refresh_views()
                        self.assertFalse(p_recov.get("skipped_unchanged"))
                        self.assertTrue(p_recov.get("complete"))
                        self.assertTrue(proj_f.is_file())

                        # Retracting f_ref MUST invalidate watermark AND propagate INELIGIBLE / SOURCE_RETRACTED to
                        # f_ref, e_ref, imp_ref, legacy Batch 1 import leg_imp, AND cross-run downstream plugin r2_bal_ref!
                        f_bytes = ArtifactService(conn).read_bytes(f_ref)
                        with store.transaction(conn):
                            sid = v62_sources.persist_index(
                                conn, rid1, f_ref, fetched["sha256"],
                                "final.csv", "text", len(f_bytes), {},
                                v62_sources.document_index(f_bytes, "text"),
                            )
                            store.transition(conn, machine="source", subject_id=sid, to_state="RETRACTED", actor="audit")
                        p_after_ret = ws1.refresh_views()
                        self.assertFalse(p_after_ret.get("skipped_unchanged"))
                        head_ret = v62_sources.head_seq(conn)
                        eq1_ret = v62_sources.EvidenceQuery(conn, rid1, head_ret, "v623", "LEAD")
                        eq2_ret = v62_sources.EvidenceQuery(conn, rid2, head_ret, "v623", "LEAD")
                        self.assertEqual((eq1_ret.source(f_ref).status, eq1_ret.source(f_ref).reason_code), ("INELIGIBLE", "SOURCE_RETRACTED"))
                        self.assertEqual((eq1_ret.source(e_ref).status, eq1_ret.source(e_ref).reason_code), ("INELIGIBLE", "SOURCE_RETRACTED"))
                        self.assertEqual((eq2_ret.source(imp_ref).status, eq2_ret.source(imp_ref).reason_code), ("INELIGIBLE", "SOURCE_RETRACTED"))
                        self.assertEqual((eq2_ret.source(leg_imp.artifact_ref).status, eq2_ret.source(leg_imp.artifact_ref).reason_code), ("INELIGIBLE", "SOURCE_RETRACTED"))
                        p01_after = eq2_ret._untyped_input_support(imp_series_ref, frozenset())
                        self.assertEqual((p01_after.status, p01_after.reason_code), ("INELIGIBLE", "SOURCE_RETRACTED"))
                        p01_bal_after = eq2_ret._untyped_input_support(r2_bal_ref, frozenset())
                        self.assertEqual((p01_bal_after.status, p01_bal_after.reason_code), ("INELIGIBLE", "SOURCE_RETRACTED"))
                        # Architect R02 P0: after Run 1 withdrawal, BOTH ENDORSE_QUALITATIVE AND source_endorsement MUST flip to INELIGIBLE / RETRACTED!
                        eq2_pol_ret = v62_sources.EvidenceQuery(conn, rid2, head_ret, _v621p.pinned(conn, rid2), "LEAD")
                        self.assertEqual(
                            (eq2_pol_ret.assess(imp_series_ref, "ENDORSE_QUALITATIVE").status,
                             eq2_pol_ret.assess(imp_series_ref, "ENDORSE_QUALITATIVE").reason_code),
                            ("INELIGIBLE", "SOURCE_RETRACTED"),
                        )
                        self.assertEqual(
                            (eq2_pol_ret.assess(r2_bal_ref, "ENDORSE_QUALITATIVE").status,
                             eq2_pol_ret.assess(r2_bal_ref, "ENDORSE_QUALITATIVE").reason_code),
                            ("INELIGIBLE", "SOURCE_RETRACTED"),
                        )
                        self.assertEqual(
                            v62_sources.source_endorsement(conn, rid2, head_ret, imp_series_ref)["current"],
                            "RETRACTED",
                        )
                        self.assertEqual(
                            v62_sources.source_endorsement(conn, rid2, head_ret, r2_bal_ref)["current"],
                            "RETRACTED",
                        )
                        self.assertEqual(
                            (eq2_pol_ret.assess(leg_impl_imp.artifact_ref, "ENDORSE_QUALITATIVE").status,
                             eq2_pol_ret.assess(leg_impl_imp.artifact_ref, "ENDORSE_QUALITATIVE").reason_code),
                            ("INELIGIBLE", "SOURCE_RETRACTED"),
                        )
                        self.assertEqual(
                            v62_sources.source_endorsement(conn, rid2, head_ret, leg_impl_imp.artifact_ref)["current"],
                            "RETRACTED",
                        )
                        # --- R04 Post-Withdrawal Checks ---
                        eq1_pol_ret = v62_sources.EvidenceQuery(conn, rid1, head_ret, _v621p.pinned(conn, rid1), "LEAD")
                        # Architect P0 + Codex P0-02: mixed-endpoint direct + modern import + legacy BACKEND import
                        # MUST ALL flip whole-artifact endorsement to INELIGIBLE/SOURCE_RETRACTED & RETRACTED,
                        # while independent `right` endpoint STILL stays ELIGIBLE!
                        self.assertEqual(eq1_pol_ret.endpoint_support(dual_out.artifact_ref, "left").reason_code, "SOURCE_RETRACTED")
                        self.assertEqual(eq1_pol_ret.endpoint_support(dual_out.artifact_ref, "right").status, "ELIGIBLE")
                        self.assertEqual(eq2_pol_ret.endpoint_support(dual_imp_ref, "right").status, "ELIGIBLE")
                        for q, r_id, ref_x in (
                            (eq1_pol_ret, rid1, dual_out.artifact_ref),
                            (eq2_pol_ret, rid2, dual_imp_ref),
                            (eq2_pol_ret, rid2, dual_leg_imp.artifact_ref),
                        ):
                            self.assertEqual(
                                (q.assess(ref_x, "ENDORSE_QUALITATIVE").status, q.assess(ref_x, "ENDORSE_QUALITATIVE").reason_code),
                                ("INELIGIBLE", "SOURCE_RETRACTED"),
                            )
                            self.assertEqual(v62_sources.source_endorsement(conn, r_id, head_ret, ref_x)["current"], "RETRACTED")
                        # Codex P0-03: implicit multi-input multi-endpoint -> INELIGIBLE/SOURCE_RETRACTED & RETRACTED!
                        for q, r_id, ref_x in (
                            (eq1_pol_ret, rid1, multi_impl_out.artifact_ref),
                            (eq2_pol_ret, rid2, multi_imp_ref),
                        ):
                            self.assertEqual(
                                (q.assess(ref_x, "ENDORSE_QUALITATIVE").status, q.assess(ref_x, "ENDORSE_QUALITATIVE").reason_code),
                                ("INELIGIBLE", "SOURCE_RETRACTED"),
                            )
                            self.assertEqual(v62_sources.source_endorsement(conn, r_id, head_ret, ref_x)["current"], "RETRACTED")
                        # Codex P1-02 & R05 P1-03: script -> plugin -> outer_script, deeper mixed -> via_plugin -> deep_script,
                        # AND nested mixed-endpoint with independent control -> deep_nested_script MUST ALL flip to SOURCE_RETRACTED!
                        for ref_deep in (outer_script_ref, via_out.artifact_ref, deep_script_ref, mid_mixed_out.artifact_ref, deep_nested_ref):
                            self.assertEqual(
                                (eq1_pol_ret.assess(ref_deep, "ENDORSE_QUALITATIVE").status,
                                 eq1_pol_ret.assess(ref_deep, "ENDORSE_QUALITATIVE").reason_code),
                                ("INELIGIBLE", "SOURCE_RETRACTED"),
                            )
                            self.assertEqual(v62_sources.source_endorsement(conn, rid1, head_ret, ref_deep)["current"], "RETRACTED")
                        self.assertEqual(
                            (eq1_pol_ret.source(deep_script_ref).status, eq1_pol_ret.source(deep_script_ref).reason_code),
                            ("INELIGIBLE", "SOURCE_RETRACTED"),
                        )
                        self.assertEqual(
                            (eq1_pol_ret.source(deep_nested_ref).status, eq1_pol_ret.source(deep_nested_ref).reason_code),
                            ("INELIGIBLE", "SOURCE_RETRACTED"),
                        )
                        # Codex R05 P0-01: Multi-claim output (`dual_out`: `left`=retracted, `right`=independent ELIGIBLE):
                        # unbound `measurement_key` (`closure_dist`) MUST return INELIGIBLE/SOURCE_RETRACTED on BOTH parent & import,
                        # while bound `right` stays ELIGIBLE!
                        eq1_pol_ret.index_scientific_rows([
                            {"measurement_key": "mk_dual_unbound", "source_artifact_ref": dual_out.artifact_ref, "status": "OBSERVED_NO_THRESHOLD", "dimension": "closure_dist"},
                            {"measurement_key": "mk_dual_right", "source_artifact_ref": dual_out.artifact_ref, "status": "OBSERVED_NO_THRESHOLD", "dimension": "right"},
                        ])
                        eq2_pol_ret.index_scientific_rows([
                            {"measurement_key": "mk_dual_imp_unbound", "source_artifact_ref": dual_imp_ref, "status": "OBSERVED_NO_THRESHOLD", "dimension": "closure_dist"},
                            {"measurement_key": "mk_dual_imp_right", "source_artifact_ref": dual_imp_ref, "status": "OBSERVED_NO_THRESHOLD", "dimension": "right"},
                        ])
                        self.assertEqual(
                            (eq1_pol_ret.assess(dual_out.artifact_ref, "REPORT_FORMAL_METRIC", measurement={"measurement_key": "mk_dual_unbound"}).status,
                             eq1_pol_ret.assess(dual_out.artifact_ref, "REPORT_FORMAL_METRIC", measurement={"measurement_key": "mk_dual_unbound"}).reason_code),
                            ("INELIGIBLE", "SOURCE_RETRACTED"),
                        )
                        self.assertEqual(
                            (eq2_pol_ret.assess(dual_imp_ref, "REPORT_FORMAL_METRIC", measurement={"measurement_key": "mk_dual_imp_unbound"}).status,
                             eq2_pol_ret.assess(dual_imp_ref, "REPORT_FORMAL_METRIC", measurement={"measurement_key": "mk_dual_imp_unbound"}).reason_code),
                            ("INELIGIBLE", "SOURCE_RETRACTED"),
                        )
                        self.assertEqual(
                            eq1_pol_ret.assess(dual_out.artifact_ref, "REPORT_FORMAL_METRIC", measurement={"measurement_key": "mk_dual_right"}).status,
                            "ELIGIBLE",
                        )
                        self.assertEqual(
                            eq2_pol_ret.assess(dual_imp_ref, "REPORT_FORMAL_METRIC", measurement={"measurement_key": "mk_dual_imp_right"}).status,
                            "ELIGIBLE",
                        )
                        # Codex #1 R06 P0-02 == Codex2 R06 P0-01: mixed explicit `claims=['right']` + default `endpoint_dependencies=['left']`!
                        eq1_pol_ret.index_scientific_rows([
                            {"measurement_key": "mk_mce_total", "source_artifact_ref": mixed_ce_out.artifact_ref, "status": "OBSERVED_NO_THRESHOLD", "dimension": "total"},
                            {"measurement_key": "mk_mce_right", "source_artifact_ref": mixed_ce_out.artifact_ref, "status": "OBSERVED_NO_THRESHOLD", "dimension": "right"},
                            {"measurement_key": "mk_copy_ab", "source_artifact_ref": copy_ab.artifact_ref, "status": "OBSERVED_NO_THRESHOLD", "dimension": "closure_dist"},
                            {"measurement_key": "mk_copy_ba", "source_artifact_ref": copy_ba.artifact_ref, "status": "OBSERVED_NO_THRESHOLD", "dimension": "closure_dist"},
                        ])
                        self.assertEqual(
                            (eq1_pol_ret.assess(mixed_ce_out.artifact_ref, "REPORT_FORMAL_METRIC", measurement={"measurement_key": "mk_mce_total"}).status,
                             eq1_pol_ret.assess(mixed_ce_out.artifact_ref, "REPORT_FORMAL_METRIC", measurement={"measurement_key": "mk_mce_total"}).reason_code),
                            ("INELIGIBLE", "SOURCE_RETRACTED"),
                        )
                        self.assertEqual(
                            eq1_pol_ret.assess_scientific_row_custody(mixed_ce_out.artifact_ref, {"dimension": "total"}).reason_code,
                            "SOURCE_RETRACTED",
                        )
                        self.assertEqual(
                            eq1_pol_ret.assess(mixed_ce_out.artifact_ref, "REPORT_FORMAL_METRIC", measurement={"measurement_key": "mk_mce_right"}).status,
                            "ELIGIBLE",
                        )
                        # Codex #1 R06 P0-01: Multi-parent order `[A, B]` AND `[B, A]` MUST BOTH return INELIGIBLE/SOURCE_RETRACTED!
                        for mk_ord, ref_ord in (("mk_copy_ab", copy_ab.artifact_ref), ("mk_copy_ba", copy_ba.artifact_ref)):
                            self.assertEqual(
                                (eq1_pol_ret.assess(ref_ord, "REPORT_FORMAL_METRIC", measurement={"measurement_key": mk_ord}).status,
                                 eq1_pol_ret.assess(ref_ord, "REPORT_FORMAL_METRIC", measurement={"measurement_key": mk_ord}).reason_code),
                                ("INELIGIBLE", "SOURCE_RETRACTED"),
                            )
                            self.assertEqual(
                                eq1_pol_ret.assess_scientific_row_custody(ref_ord, {"dimension": "closure_dist"}).reason_code,
                                "SOURCE_RETRACTED",
                            )
                        # Codex R04 P0-01: REPORT_FORMAL_METRIC (measurement=None AND measurement_key) MUST enforce producer operand custody!
                        self.assertEqual(
                            (eq1_pol_ret.assess(r1_series_ref, "REPORT_FORMAL_METRIC").status,
                             eq1_pol_ret.assess(r1_series_ref, "REPORT_FORMAL_METRIC").reason_code),
                            ("INELIGIBLE", "SOURCE_RETRACTED"),
                        )
                        self.assertEqual(
                            (eq2_pol_ret.assess(imp_series_ref, "REPORT_FORMAL_METRIC").status,
                             eq2_pol_ret.assess(imp_series_ref, "REPORT_FORMAL_METRIC").reason_code),
                            ("INELIGIBLE", "SOURCE_RETRACTED"),
                        )
                        self.assertEqual(
                            eq1_pol_ret.assess(corrupt_out.artifact_ref, "REPORT_FORMAL_METRIC").status,
                            "UNKNOWN",
                        )
                        eq1_pol_ret.index_scientific_rows([
                            {"measurement_key": "mk_r1", "source_artifact_ref": r1_series_ref, "status": "OBSERVED_NO_THRESHOLD", "dimension": "series"},
                            {"measurement_key": "mk_unsealed", "source_artifact_ref": unsealed_out.artifact_ref, "status": "OBSERVED_NO_THRESHOLD", "dimension": "series"},
                        ])
                        eq2_pol_ret.index_scientific_rows([
                            {"measurement_key": "mk_imp", "source_artifact_ref": imp_series_ref, "status": "OBSERVED_NO_THRESHOLD", "dimension": "series"},
                        ])
                        self.assertEqual(
                            (eq1_pol_ret.assess(r1_series_ref, "REPORT_FORMAL_METRIC", measurement={"measurement_key": "mk_r1"}).status,
                             eq1_pol_ret.assess(r1_series_ref, "REPORT_FORMAL_METRIC", measurement={"measurement_key": "mk_r1"}).reason_code),
                            ("INELIGIBLE", "SOURCE_RETRACTED"),
                        )
                        self.assertEqual(
                            (eq2_pol_ret.assess(imp_series_ref, "REPORT_FORMAL_METRIC", measurement={"measurement_key": "mk_imp"}).status,
                             eq2_pol_ret.assess(imp_series_ref, "REPORT_FORMAL_METRIC", measurement={"measurement_key": "mk_imp"}).reason_code),
                            ("INELIGIBLE", "SOURCE_RETRACTED"),
                        )
                        self.assertEqual(
                            eq1_pol_ret.assess(unsealed_out.artifact_ref, "REPORT_FORMAL_METRIC", measurement={"measurement_key": "mk_unsealed"}).status,
                            "UNKNOWN",
                        )
                        # Codex R04 P0-02: Dropped `p0_execution_manifests` table MUST fail closed to UNKNOWN (NEVER ELIGIBLE)!
                        dropped_db = tmp / "dropped_manifests.db"
                        dconn = store.open_store(dropped_db)
                        try:
                            conn.backup(dconn)
                            dconn.execute("DROP TABLE p0_execution_manifests")
                            dconn.commit()
                            d_head = v62_sources.head_seq(dconn)
                            deq1 = v62_sources.EvidenceQuery(dconn, rid1, d_head, _v621p.pinned(dconn, rid1), "LEAD")
                            deq2 = v62_sources.EvidenceQuery(dconn, rid2, d_head, _v621p.pinned(dconn, rid2), "LEAD")
                            self.assertEqual(deq1.assess(r1_series_ref, "ENDORSE_QUALITATIVE").status, "UNKNOWN")
                            self.assertEqual(deq2.assess(imp_series_ref, "ENDORSE_QUALITATIVE").status, "UNKNOWN")
                            self.assertEqual(v62_sources.source_endorsement(dconn, rid1, d_head, r1_series_ref)["current"], "UNKNOWN")
                            self.assertEqual(v62_sources.source_endorsement(dconn, rid2, d_head, imp_series_ref)["current"], "UNKNOWN")
                        finally:
                            dconn.close()
                finally:
                    ws1.close()
                    clash_srv.shutdown()
                    clash_srv.server_close()
                    secret_srv.shutdown()
                    secret_srv.server_close()
            finally:
                conn.close()

    def test_07_r05_report_rebuild_with_corrupt_or_missing_manifest_preserves_independent_readings(self):
        """Architect R04 P1 & Codex R04 P1-01: two independent CPU jobs A & B in one closed run;
        deleting OR corrupting Job A's manifest MUST preserve Job B's formal readings during report rebuild
        while withholding Job A's metrics as UNASSESSED / CLAIM_DEPENDENCIES_UNPROVEN (no ValueError / SchemaInvalid)."""
        import shutil as _shutil
        from contextlib import ExitStack, closing
        from types import SimpleNamespace
        from gx_core.p0 import manifest as p0_manifest, report_view, research_report, v6_decisions, v6_goal, v6_jobs, v62_sources, v621_policy
        from tests import test_endpoint_lineage_branches as ep_branches
        from tests import test_v62_outputs as series
        from tests import test_v6_named_ports as named_ports
        from tests.test_enzyme_pipeline_v3 import lead, native_state
        from tests.test_v6_decisions import bind_native_fixture, branch, draft

        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            with ExitStack() as resources:
                resources.enter_context(native_state(directory))
                db = resources.enter_context(closing(store.open_store(directory / "gx.db")))
                resources.enter_context(patch.object(series, "FIXTURE", ep_branches.package_at(directory, "left", False)))
                (directory / "release").mkdir()
                (directory / "release/contracts").symlink_to(Path(series.__file__).resolve().parents[1] / "contracts")
                extra = []
                for name, value in (("ref_a1", 2), ("ref_a2", 3), ("ref_b1", 5), ("ref_b2", 1)):
                    orig = directory / f"{name}.json"
                    orig.write_text(json.dumps({"value": value}), encoding="utf-8")
                    extra.append({"role": name, "path": str(orig)})
                run, first = series.start_series_goal(
                    SimpleNamespace(enterContext=resources.enter_context), db, directory,
                    readings={"left": 20, "right": 20}, extra_files=extra,
                )
                # Enable FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT (Codex #1 P1-01 == Codex2 P1-01!)
                from gx_core.p0 import upgrade_flags as _uf
                from tests.test_wave3_integrated_upgrade import _attach_run_flags
                _attach_run_flags(db, run, {_uf.FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT: True})
                files = json.loads(db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run,)).fetchone()[0])["files"]
                refs = {f["role"]: f["artifact_ref"] for f in files}
                node_a = dict(
                    op="add_node", node="local:jobA", branch="local:b", capability=series.METHOD,
                    inputs=[first, refs["ref_a1"], refs["ref_a2"]], parameters={}, depends_on=[],
                    question="Calibrate series A.",
                )
                node_b = dict(
                    op="add_node", node="local:jobB", branch="local:b", capability=series.METHOD,
                    inputs=[first, refs["ref_b1"], refs["ref_b2"]], parameters={}, depends_on=[],
                    question="Calibrate series B.",
                )
                decision = draft({**branch("b"), "budget_limits": {"cpu_seconds": 100, "job_submissions": 2}}, node_a, node_b)
                aliases = v6_decisions.adopt(db, **bind_native_fixture(db, run, directory), decision=decision)["aliases"]
                nid_a, nid_b = aliases["local:jobA"], aliases["local:jobB"]
                settled = named_ports.NamedOutputs.settle(
                    SimpleNamespace(run=run, assertTrue=self.assertTrue, assertEqual=self.assertEqual, fail=self.fail),
                    [nid_a, nid_b],
                    db,
                )
                self.assertEqual(settled[nid_a]["status"], "SUCCEEDED")
                self.assertEqual(settled[nid_b]["status"], "SUCCEEDED")
                job_a = settled[nid_a]["job_id"]
                pub_a, = p0_manifest.read_manifest(db, job_a)["completion"]["outputs"]
                pub_b, = p0_manifest.read_manifest(db, settled[nid_b]["job_id"])["completion"]["outputs"]
                v6_goal.ensure_task(db, run)
                call = lead(db, run, directory)
                selected = []
                for pub in (pub_a, pub_b):
                    ref = pub["artifact_ref"]
                    for ep in call("gx_read_artifact", {"ref": ref, "endpoint_offset": 0})["endpoint_rows"]:
                        selected.append(f"{ref}#{ep['key']}")
                call("gx_decide_revision", {"decision": {
                    "rationale": "Compared independent calibrations A and B.",
                    "evidence_refs": [pub_a["artifact_ref"], pub_b["artifact_ref"]],
                    "metric_refs": selected,
                    "ops": [{"op": "close_run", "reason": "Retain both calibrations.", "claim_refs": [], "unresolved": []}],
                }})
                v6_jobs.advance(db, run)

                # 1. Baseline export: all 4 formal readings (A: 18, 17; B: 15, 19) present & cold-read verifies!
                base_paths = research_report.export(db, run, directory / "exp_base", {})
                base_doc = json.loads(Path(base_paths["result"]).read_bytes())
                self.assertEqual(len(base_doc["formal_readings"]), 4)
                view0, _ = report_view.cold_read_report(Path(base_paths["result"]))
                report_view.verify_export(view0, Path(base_paths["result"]), Path(base_paths["report"]))

                # 2-8. Missing manifest, corrupted completion_sha256, truncated completion/admission JSON,
                #      non-object `inputs` item, dropped table, AND dual-rehashed structural mutations covering ALL
                #      Architect/Codex/Codex2 R11 variants (scalar, null/missing inputs/output_declarations/completion.outputs,
                #      null/missing pin sha256, and empty inputs on an output with bound operands):
                from gx_core.domain import ids as _gx_ids7
                rehash_mutations = {
                    "rehashed_scalar_inputs": lambda a, co: a.update(inputs=1),
                    "rehashed_null_inputs": lambda a, co: a.update(inputs=None),
                    "rehashed_missing_inputs": lambda a, co: a.pop("inputs", None),
                    "rehashed_null_decls": lambda a, co: a.update(output_declarations=None),
                    "rehashed_missing_decls": lambda a, co: a.pop("output_declarations", None),
                    "rehashed_null_outputs": lambda a, co: co.update(outputs=None),
                    "rehashed_missing_outputs": lambda a, co: co.pop("outputs", None),
                    "rehashed_null_pin_sha": lambda a, co: a["inputs"][0].update(sha256=None),
                    "rehashed_missing_pin_sha": lambda a, co: a["inputs"][0].pop("sha256", None),
                    "rehashed_empty_inputs": lambda a, co: a.update(inputs=[]),
                    # R12 Architect + Codex #1 + Codex2 convergence: binding, claim_dependencies, unhashable & missing names!
                    "rehashed_drop_source_input_ref": lambda a, co: co["outputs"][0]["source_inputs"].pop(1),
                    "rehashed_empty_source_inputs": lambda a, co: co["outputs"][0].update(source_inputs=[]),
                    "rehashed_missing_source_inputs": lambda a, co: co["outputs"][0].pop("source_inputs", None),
                    "rehashed_null_source_inputs": lambda a, co: co["outputs"][0].update(source_inputs=None),
                    "rehashed_empty_decls": lambda a, co: a.update(output_declarations=[]),
                    "rehashed_drop_decl_ref_role": lambda a, co: a["output_declarations"][0].update(
                        source_roles=[r for r in a["output_declarations"][0]["source_roles"] if r != "reference"]
                    ),
                    "rehashed_claim_drop_ref": lambda a, co: co["outputs"][0]["claim_dependencies"]["left"]["inputs"].pop(),
                    "rehashed_claim_swap_right": lambda a, co: co["outputs"][0]["claim_dependencies"]["left"].update(
                        inputs=list(co["outputs"][0]["claim_dependencies"]["right"]["inputs"])
                    ),
                    "rehashed_claim_null_inputs": lambda a, co: co["outputs"][0]["claim_dependencies"]["left"].update(inputs=None),
                    "rehashed_claim_missing_inputs": lambda a, co: co["outputs"][0]["claim_dependencies"]["left"].pop("inputs", None),
                    "rehashed_unhashable_source_role": lambda a, co: co["outputs"][0]["source_inputs"][0].update(role=["readings"]),
                    "rehashed_unhashable_claim_sha": lambda a, co: co["outputs"][0]["claim_dependencies"]["left"]["inputs"][0].update(sha256={"k": 1}),
                    "rehashed_missing_output_name": lambda a, co: co["outputs"][0].pop("output_name", None),
                    "rehashed_missing_decl_name": lambda a, co: a["output_declarations"][0].pop("name", None),
                    "rehashed_missing_decl_kind": lambda a, co: a["output_declarations"][0].pop("kind", None),
                    # R13 Codex2 P1-01 & Codex #1 P1-02/P1-03: metric_specs reader/null, missing run_id/capability/status,
                    # null claim_dependencies map, wrong output sha/nonexistent ref, and removed runner_sha256!
                    "rehashed_drop_reader": lambda a, co: a["output_declarations"][0]["metric_specs"]["left"].pop("reader", None),
                    "rehashed_null_metric_spec": lambda a, co: a["output_declarations"][0]["metric_specs"].update(left=None),
                    "rehashed_missing_adm_run_id": lambda a, co: a.pop("run_id", None),
                    "rehashed_missing_adm_capability": lambda a, co: a.pop("capability", None),
                    "rehashed_missing_comp_status": lambda a, co: co.pop("status", None),
                    "rehashed_null_claim_deps_map": lambda a, co: a["science_contract"].update(claim_dependencies=None),
                    "rehashed_wrong_output_sha": lambda a, co: co["outputs"][0].update(sha256="f" * 64),
                    "rehashed_nonexistent_output_ref": lambda a, co: co["outputs"][0].update(artifact_ref="gxa_nonexistent_r13"),
                    "rehashed_drop_runner_sha": lambda a, co: co["outputs"][0].pop("runner_sha256", None),
                    # R14 Codex #1 P1-02 & P1-03: missing cap.id/version/parameters, bad metric_scopes, cross-job output rebind!
                    "rehashed_missing_cap_id": lambda a, co: a["capability"].pop("id", None),
                    "rehashed_missing_cap_version": lambda a, co: a["capability"].pop("version", None),
                    "rehashed_missing_adm_parameters": lambda a, co: a.pop("parameters", None),
                    "rehashed_list_metric_scopes": lambda a, co: a["science_contract"].update(metric_scopes=[]),
                    "rehashed_null_metric_scopes_entry": lambda a, co: a["science_contract"].update(metric_scopes={"mean.json": None}),
                    "rehashed_nested_metric_scopes": lambda a, co: a["science_contract"].update(metric_scopes={"mean.json": {"left": ["/left"]}}),
                    "rehashed_rebind_to_job_b": lambda a, co: co["outputs"][0].update(
                        artifact_ref=pub_b["artifact_ref"], sha256=pub_b["sha256"], runner_sha256=pub_b["sha256"]
                    ),
                }
                modes = (
                    "missing", "corrupt", "truncated", "truncated_admission",
                    "malformed_input_item", *rehash_mutations.keys(), "dropped_table",
                )
                for mode in modes:
                    copy_db = directory / f"gx_{mode}.db"
                    c = store.open_store(copy_db)
                    try:
                        db.backup(c)
                        if mode == "missing":
                            c.execute("DELETE FROM p0_execution_manifests WHERE job_id=?", (job_a,))
                        elif mode == "corrupt":
                            c.execute("UPDATE p0_execution_manifests SET completion_sha256=? WHERE job_id=?", ("0" * 64, job_a))
                        elif mode == "truncated":
                            c.execute("UPDATE p0_execution_manifests SET completion_json=? WHERE job_id=?", ('{"broken', job_a))
                        elif mode == "truncated_admission":
                            c.execute("UPDATE p0_execution_manifests SET admission_json=? WHERE job_id=?", ('{"broken', job_a))
                        elif mode == "malformed_input_item":
                            # Valid JSON where `inputs` contains a bare string instead of an object, plus an evaluation_criteria
                            # artifact so `evidence_audit_closeout.py:1869` exercises its `json_each($.inputs)` path!
                            ArtifactService(c).publish_bytes(
                                namespace=f"{run}/crit", rel_path="criteria.json", kind="evaluation_criteria",
                                media_type="application/json",
                                data=json.dumps({"schema": "gx.evaluation_criteria/1", "criteria_id": "c1", "promotion_rules": [{"metric": "x", "op": ">=", "value": 1}]}).encode("utf-8"),
                                run_id=run, actor="lead", origin="HOST_PUT",
                            )
                            orig_adm = json.loads(c.execute("SELECT admission_json FROM p0_execution_manifests WHERE job_id=?", (job_a,)).fetchone()[0])
                            orig_adm["inputs"] = [first, *(orig_adm.get("inputs") or [])[1:]]
                            c.execute("UPDATE p0_execution_manifests SET admission_json=? WHERE job_id=?", (json.dumps(orig_adm), job_a))
                        elif mode in rehash_mutations:
                            row_m = c.execute("SELECT admission_json, completion_json FROM p0_execution_manifests WHERE job_id=?", (job_a,)).fetchone()
                            orig_adm = json.loads(row_m[0])
                            orig_comp = json.loads(row_m[1])
                            rehash_mutations[mode](orig_adm, orig_comp)
                            new_adm_sha = _gx_ids7.sha256_of_obj(orig_adm)
                            orig_comp["admission_sha256"] = new_adm_sha
                            new_comp_sha = _gx_ids7.sha256_of_obj(orig_comp)
                            c.execute(
                                "UPDATE p0_execution_manifests SET admission_json=?, admission_sha256=?, completion_json=?, completion_sha256=? WHERE job_id=?",
                                (json.dumps(orig_adm), new_adm_sha, json.dumps(orig_comp), new_comp_sha, job_a),
                            )
                        else:
                            c.execute("DROP TABLE p0_execution_manifests")
                        c.commit()
                        # Full report rebuild MUST succeed FIRST on a completely fresh query (independent of direct queries)!
                        paths = research_report.export(c, run, directory / f"exp_{mode}", {})
                        doc = json.loads(Path(paths["result"]).read_bytes())
                        # Direct formal metric assessment on Job A -> UNKNOWN (never SchemaInvalid / JSONDecodeError / OperationalError / ELIGIBLE)
                        eq = v62_sources.EvidenceQuery(c, run, v62_sources.head_seq(c), v621_policy.pinned(c, run), "LEAD")
                        for entry in base_doc["final_decision"]["used_endpoints"]:
                            if entry["source_ref"] == pub_a["artifact_ref"]:
                                res_a = eq.assess(entry["source_ref"], "REPORT_FORMAL_METRIC", measurement=entry)
                                self.assertEqual(res_a.status, "UNKNOWN", f"{mode}: {res_a}")
                        # Fresh-query qualitative endorsement on Job A -> UNKNOWN (NEVER ELIGIBLE, even with finding_refs!)
                        eq_end = v62_sources.EvidenceQuery(c, run, v62_sources.head_seq(c), v621_policy.pinned(c, run), "LEAD")
                        end_a = eq_end.assess(pub_a["artifact_ref"], "ENDORSE_QUALITATIVE")
                        self.assertEqual(end_a.status, "UNKNOWN", f"{mode}: {end_a}")
                        end_a_ref = eq_end.assess(pub_a["artifact_ref"], "ENDORSE_QUALITATIVE", finding_refs=[pub_b["artifact_ref"]])
                        self.assertEqual(end_a_ref.status, "UNKNOWN", f"{mode}: {end_a_ref}")
                        # Codex #1 R13 P1-02: invented metric_ref MUST return None & fail decision_readings even when unsealed!
                        if mode in ("missing", "rehashed_drop_source_input_ref", "rehashed_drop_reader"):
                            a_entry = next(e for e in base_doc["final_decision"]["used_endpoints"] if e["source_ref"] == pub_a["artifact_ref"])
                            self.assertIsNone(eq.endpoint_reading(pub_a["artifact_ref"], "metric_invented_r13", a_entry["event_id"]))
                            d_row = c.execute(
                                "SELECT * FROM v6_decisions WHERE run_id=? AND decision_ref=?",
                                (run, base_doc["final_decision"]["decision_ref"]),
                            ).fetchone()
                            fake_adopted = json.loads(d_row["receipt_json"])
                            fake_adopted["endpoint_use"]["used_metric_refs"] = ["metric_invented_r13"]
                            fake_adopted["endpoint_use"]["receipts"]["metric_invented_r13"] = dict(
                                fake_adopted["endpoint_use"]["receipts"][a_entry["metric_ref"]]
                            )
                            with self.assertRaises(ValueError):
                                research_report.decision_readings(c, run, d_row, fake_adopted)
                        active_b = {(r["source_ref"], r["metric_id"]): r["value"] for r in doc["formal_readings"]}
                        if mode == "dropped_table":
                            self.assertEqual(active_b, {}, f"{mode}: {active_b}")
                            self.assertEqual(len(doc["final_decision"].get("withheld_readings", ())), 4)
                        else:
                            self.assertEqual(
                                active_b,
                                {(pub_b["artifact_ref"], "left"): 15, (pub_b["artifact_ref"], "right"): 19},
                                f"{mode}: {active_b}",
                            )
                            withheld_a = [
                                w for w in doc["final_decision"].get("withheld_readings", ())
                                if w["source_ref"] == pub_a["artifact_ref"]
                            ]
                            self.assertEqual(len(withheld_a), 2, f"{mode}: {withheld_a}")
                            self.assertTrue(all(w["status"] == "UNASSESSED" for w in withheld_a))
                        # R14 Codex #1 P1-02: rebinding Job A's output to Job B's artifact MUST flag integrity error & never attribute B!
                        if mode == "rehashed_rebind_to_job_b":
                            job_a_ev = next(j for j in doc["jobs"] if j["job_id"] == job_a)
                            self.assertTrue(job_a_ev.get("manifest_integrity_error"), job_a_ev)
                            self.assertEqual(job_a_ev.get("outputs"), [], job_a_ev)
                        v_mode, _ = report_view.cold_read_report(Path(paths["result"]))
                        report_view.verify_export(v_mode, Path(paths["result"]), Path(paths["report"]))
                    finally:
                        c.close()

    def test_08_r07_explicitly_bound_host_put_data_stays_unknown_in_evidence_table_and_measurement_key(self):
        """Architect R06 P0-01: newly submitted HOST_PUT structure (`ORIGIN_UNPROVEN`) explicitly bound by
        `macrocycle-closure-check@4` MUST yield `UNKNOWN / ORIGIN_UNPROVEN` on `closure_distance_angstrom`
        in `build_evidence_table`, `assess_scientific_row_custody`, and `REPORT_FORMAL_METRIC(measurement_key)`,
        while keeping independent `controls_passed` ELIGIBLE and original run input ELIGIBLE."""
        import hashlib
        from acceptance.v62a.interleavings_fixture import branch, draft
        from gx_core.capabilities import manifest as method_manifest
        from gx_core.p0 import evidence_audit_closeout, manifest as p0_manifest, upgrade_flags, v621_policy
        from tests.frozen_method_fixture import frozen_options
        from tests.test_declared_consumer_preflight import FIXTURES
        from tests.test_wave2_brain_autonomy import _open_wave25_study

        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            structure = FIXTURES / "6ben/6BEN.cif"
            sha = hashlib.sha256(structure.read_bytes()).hexdigest()
            spec = {
                "schema": "gx.target_spec/1",
                "target_id": "chain-control",
                "entities": [{"role": "target", "chain": "A", "label_asym_id": "A"}],
                "structure": {"format": "mmcif", "artifact_ref": structure.name, "sha256": sha},
                "design_constraints": {"chemistry": "head_to_tail_amide"},
            }
            target = work / "target-spec.json"
            target.write_text(json.dumps(spec), encoding="utf-8")
            study = _open_wave25_study(
                self,
                extra_spec={
                    "research_effort": "quick",
                    "capability_options": frozen_options("macrocycle-closure-check@4"),
                    "feature_flags": {upgrade_flags.FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT: True},
                },
                input_files=[{"role": "structure", "path": str(structure)}, {"role": "target_spec", "path": str(target)}],
            )
            conn, rid = study.conn, study.run_id
            orig_struct, target_ref = study.materials
            resolve = method_manifest.resolve_path

            def resolve_fixture(template, **kw):
                if template == "{harness}/var/science-data/cyclic-closure-controls":
                    return FIXTURES / "cyclic_closure_controls"
                return resolve(template, **kw)

            node = dict(
                op="add_node", branch="local:check", node="local:measure",
                capability="macrocycle-closure-check@4", inputs=study.materials,
                parameters={}, depends_on=[], question="Original deposited structure.",
            )
            prop = draft(
                dict(branch("check"), budget_limits={"job_submissions": 4, "cpu_seconds": 600}),
                node,
                watches=[{"event": "job_settled", "subject_ref": "local:measure"}],
            )
            with patch.object(method_manifest, "resolve_path", side_effect=resolve_fixture):
                edit = study.call(study.lead, v6_native.DECIDE, {"decision": prop}, "measure")
                j1 = study.settle(edit["aliases"]["local:measure"])
            self.assertEqual(j1["status"], "SUCCEEDED")
            out_orig = p0_manifest.read_manifest(conn, j1["job_id"])["completion"]["outputs"][0]["artifact_ref"]

            hp_struct = ArtifactService(conn).publish_bytes(
                namespace=f"{rid}/hp", rel_path="6BEN_hp.cif", kind="structure_model",
                media_type="chemical/x-mmcif", data=structure.read_bytes(),
                run_id=rid, actor="lead", origin="HOST_PUT",
            ).artifact_ref
            ws = workstation.WorkstationSession(
                conn, rid, workstation.workstation_dir_for_run(conn, rid), actor="lead", check_proxy=False,
            )
            try:
                with patch.object(method_manifest, "resolve_path", side_effect=resolve_fixture):
                    st_hp = workspace_steps.submit_step(
                        conn, rid, capability="macrocycle-closure-check@4",
                        inputs={"structure": hp_struct, "target_spec": target_ref},
                        op_id="mc-hp-r07", actor="lead", root_dir=ws.root_dir, wait=True, timeout_s=60.0,
                    )
                self.assertEqual(st_hp["status"], "SUCCEEDED", st_hp)
                out_hp = next(
                    v["artifact_ref"] for v in st_hp["outputs"].values()
                    if v["name"].endswith(".json") and "receipt" not in v["name"]
                )
                self.assertNotEqual(out_orig, out_hp)
                tbl = evidence_audit_closeout.build_evidence_table(conn, rid)
                eq = v62_sources.EvidenceQuery(conn, rid, v62_sources.head_seq(conn), v621_policy.pinned(conn, rid), "LEAD")
                eq.index_scientific_rows(tbl["rows"])

                orig_row = next(r for r in tbl["rows"] if r["source_artifact_ref"] == out_orig and r.get("metric_id") == "closure_distance_angstrom")
                hp_row = next(r for r in tbl["rows"] if r["source_artifact_ref"] == out_hp and r.get("metric_id") == "closure_distance_angstrom")
                self.assertEqual(eq.source(orig_struct).status, "ELIGIBLE")
                self.assertEqual(eq.endpoint_support(out_orig, "closed_candidates").status, "ELIGIBLE")
                self.assertEqual(eq.endpoint_support(out_orig, "controls_passed").status, "ELIGIBLE")
                self.assertFalse(orig_row.get("adjudication_exclusion"))
                self.assertEqual(eq.assess_scientific_row_custody(out_orig, orig_row).status, "ELIGIBLE")
                self.assertEqual(
                    eq.assess(out_orig, "REPORT_FORMAL_METRIC", measurement={"measurement_key": orig_row["measurement_key"]}).status,
                    "ELIGIBLE",
                )

                self.assertEqual((eq.source(hp_struct).status, eq.source(hp_struct).reason_code), ("UNKNOWN", "ORIGIN_UNPROVEN"))
                self.assertEqual(
                    (eq.endpoint_support(out_hp, "closed_candidates").status, eq.endpoint_support(out_hp, "closed_candidates").reason_code),
                    ("UNKNOWN", "ORIGIN_UNPROVEN"),
                )
                self.assertEqual(eq.endpoint_support(out_hp, "controls_passed").status, "ELIGIBLE")
                self.assertIn("ORIGIN_UNPROVEN", hp_row.get("adjudication_exclusion") or [])
                self.assertEqual(
                    (eq.assess_scientific_row_custody(out_hp, hp_row).status, eq.assess_scientific_row_custody(out_hp, hp_row).reason_code),
                    ("UNKNOWN", "ORIGIN_UNPROVEN"),
                )
                self.assertEqual(
                    (eq.assess(out_hp, "REPORT_FORMAL_METRIC", measurement={"measurement_key": hp_row["measurement_key"]}).status,
                     eq.assess(out_hp, "REPORT_FORMAL_METRIC", measurement={"measurement_key": hp_row["measurement_key"]}).reason_code),
                    ("UNKNOWN", "ORIGIN_UNPROVEN"),
                )

                # Codex #1 R07 P0-01: HOST_PUT structure + sibling multi-endpoint DERIVED_SAME_SOURCE target_spec
                # (all nested endpoints ELIGIBLE!) MUST NEVER mask `structure`'s ORIGIN_UNPROVEN!
                from gx_core.domain import ids as _ids
                with store.transaction(conn):
                    aux_job = "job_r08_valid_dual"
                    conn.execute(
                        "INSERT INTO jobs(job_id, run_id, capability_id, capability_version, status, "
                        "idempotency_key, submit_intent_json, input_manifest_ref, created_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?)",
                        (aux_job, rid, "custom.aux", "1", "SUCCEEDED", "idem-r08-aux", "{}", orig_struct, "2026-01-01T00:00:00Z"),
                    )
                    aux_out = ArtifactService(conn).publish_bytes(
                        namespace=f"{rid}/aux_dual", rel_path="aux.json", kind="analysis_output",
                        media_type="application/json", data=b'{"e1":1,"e2":2}\n',
                        run_id=rid, job_id=aux_job, actor="lead", origin="JOB_OUTPUT",
                    )
                    orig_sha = conn.execute("SELECT sha256 FROM artifacts WHERE artifact_ref=?", (orig_struct,)).fetchone()[0]
                    tref_sha = conn.execute("SELECT sha256 FROM artifacts WHERE artifact_ref=?", (target_ref,)).fetchone()[0]
                    aux_adm = {
                        "job_id": aux_job, "run_id": rid, "capability": {"id": "custom.aux", "version": "1"},
                        "science_contract": {
                            "claim_dependencies": {
                                "aux.json": {
                                    "e1": {"required_roles": ["a"], "metrics": ["e1"]},
                                    "e2": {"required_roles": ["b"], "metrics": ["e2"]},
                                }
                            }
                        },
                        "inputs": [
                            {"role": "a", "artifact_ref": orig_struct, "sha256": orig_sha},
                            {"role": "b", "artifact_ref": target_ref, "sha256": tref_sha},
                        ],
                        "output_declarations": [{"name": "aux.json", "kind": "file:json_report", "source_roles": ["a", "b"], "metric_specs": {"e1": {"unit": "1"}, "e2": {"unit": "1"}}}],
                    }
                    aux_adm_sha = _ids.sha256_of_obj(aux_adm)
                    aux_comp = {
                        "job_id": aux_job, "admission_sha256": aux_adm_sha, "status": "SUCCEEDED",
                        "outputs": [{
                            "output_name": "aux.json", "declaration_name": "aux.json", "kind": "json_report",
                            "artifact_ref": aux_out.artifact_ref, "sha256": aux_out.sha256,
                            "claim_dependencies": {
                                "e1": {"inputs": [{"role": "a", "artifact_ref": orig_struct, "sha256": orig_sha}], "metrics": ["e1"], "missing_roles": []},
                                "e2": {"inputs": [{"role": "b", "artifact_ref": target_ref, "sha256": tref_sha}], "metrics": ["e2"], "missing_roles": []},
                            },
                        }],
                    }
                    conn.execute(
                        "INSERT INTO p0_execution_manifests VALUES (?,?,?,?,?)",
                        (aux_job, json.dumps(aux_adm), aux_adm_sha, json.dumps(aux_comp), _ids.sha256_of_obj(aux_comp)),
                    )
                    transformed_spec = ArtifactService(conn).publish_bytes(
                        namespace=f"{rid}/spec_xform", rel_path="target-spec-xform.json", kind="target_spec",
                        media_type="application/json", data=target.read_bytes(),
                        run_id=rid, actor="lead", origin="BACKEND",
                        evidence_origin={"kind": "DERIVED_SAME_SOURCE", "parents": [target_ref, aux_out.artifact_ref], "activity_id": "xform_spec"},
                    ).artifact_ref
                with patch.object(method_manifest, "resolve_path", side_effect=resolve_fixture):
                    st_hp2 = workspace_steps.submit_step(
                        conn, rid, capability="macrocycle-closure-check@4",
                        inputs={"structure": hp_struct, "target_spec": transformed_spec},
                        op_id="mc-hp-xform-r08", actor="lead", root_dir=ws.root_dir, wait=True, timeout_s=60.0,
                    )
                self.assertEqual(st_hp2["status"], "SUCCEEDED", st_hp2)
                out_hp2 = next(
                    v["artifact_ref"] for v in st_hp2["outputs"].values()
                    if v["name"].endswith(".json") and "receipt" not in v["name"]
                )
                tbl2 = evidence_audit_closeout.build_evidence_table(conn, rid)
                eq2 = v62_sources.EvidenceQuery(conn, rid, v62_sources.head_seq(conn), v621_policy.pinned(conn, rid), "LEAD")
                eq2.index_scientific_rows(tbl2["rows"])
                hp2_row = next(r for r in tbl2["rows"] if r["source_artifact_ref"] == out_hp2 and r.get("metric_id") == "closure_distance_angstrom")
                self.assertIn("ORIGIN_UNPROVEN", hp2_row.get("adjudication_exclusion") or [])
                self.assertEqual(
                    (eq2.assess_scientific_row_custody(out_hp2, hp2_row).status, eq2.assess_scientific_row_custody(out_hp2, hp2_row).reason_code),
                    ("UNKNOWN", "ORIGIN_UNPROVEN"),
                )
                self.assertEqual(
                    (eq2.assess(out_hp2, "REPORT_FORMAL_METRIC", measurement={"measurement_key": hp2_row["measurement_key"]}).status,
                     eq2.assess(out_hp2, "REPORT_FORMAL_METRIC", measurement={"measurement_key": hp2_row["measurement_key"]}).reason_code),
                    ("UNKNOWN", "ORIGIN_UNPROVEN"),
                )
                self.assertEqual(eq2.endpoint_support(out_hp2, "controls_passed").status, "ELIGIBLE")

                # Codex #1 R08 P1-01: stock molecular `macrocycle-closure-check@4` report export MUST NOT crash with
                # sqlite3.OperationalError: malformed JSON when `admission.inputs[0]` is replaced by its bare string ref!
                from acceptance.v623.test_close_metrics import EndpointClose
                from gx_core.p0 import report_view, research_report
                # Supersede stale task opened before st_hp/st_hp2 arrived so the new brief includes all settled jobs.
                conn.execute("UPDATE tasks SET status='CANCELLED' WHERE run_id=? AND status IN ('READY','CLAIMED','RUNNING')", (rid,))
                conn.commit()
                close_actor = study.next_actor("run")
                page = EndpointClose.read_page(self, study, close_actor, out_orig, 0, "read-mc-r09")
                close_res = study.call(
                    close_actor,
                    "gx_close_run",
                    {
                        "conclusion": "Checked macrocycle closure on deposited structure.",
                        "evidence_refs": [out_orig],
                        "metric_refs": [f"{out_orig}#{r['key']}" for r in page["endpoint_rows"]],
                        "unresolved": [],
                    },
                    "close-mc-r09",
                )
                self.assertEqual(close_res["outcome"], "adopted")
                study.advance()
                base_mc = research_report.export(conn, rid, work / "exp_mc_base", {})
                bv, _ = report_view.cold_read_report(Path(base_mc["result"]))
                report_view.verify_export(bv, Path(base_mc["result"]), Path(base_mc["report"]))

                # Codex #1 & Codex2 R08/R09/R10/R11 P0+P1: stock molecular `macrocycle-closure-check@4` report export
                # MUST NOT crash OR falsely endorse malformed `admission.inputs` (bare string, scalar `1`, list `role`,
                # dict `artifact_ref`, null `sha256`, removed `structure` pin, null/missing `inputs`/`output_declarations`),
                # EVEN when BOTH `admission_sha256` AND `completion_sha256` are recomputed to match!
                base_mal_dir = Path(conn.execute("PRAGMA database_list").fetchone()[2]).parent
                for mal_mode in (
                    "bare_string", "scalar_inputs", "list_role", "dict_ref", "null_sha", "removed_structure",
                    "null_inputs", "missing_inputs",
                    "comp_null_claim_inputs", "comp_partial_claim_inputs", "comp_unhashable_src_role", "comp_missing_output_name",
                ):
                    for rehash_both in (False, True):
                        mal_db = base_mal_dir / f"gx_mc_mal_{mal_mode}_{int(rehash_both)}.db"
                        mconn = store.open_store(mal_db)
                        try:
                            conn.backup(mconn)
                            mrow = mconn.execute(
                                "SELECT admission_json, completion_json FROM p0_execution_manifests WHERE job_id=?",
                                (j1["job_id"],),
                            ).fetchone()
                            orig_adm = json.loads(mrow[0])
                            orig_comp = json.loads(mrow[1])
                            orig_inputs = list(orig_adm.get("inputs") or [])
                            comp_out0 = orig_comp["outputs"][0]
                            if mal_mode == "bare_string":
                                orig_adm["inputs"] = [orig_struct, *orig_inputs[1:]]
                            elif mal_mode == "scalar_inputs":
                                orig_adm["inputs"] = 1
                            elif mal_mode == "list_role":
                                orig_adm["inputs"] = [{**orig_inputs[0], "role": ["structure"]}, *orig_inputs[1:]]
                            elif mal_mode == "dict_ref":
                                orig_adm["inputs"] = [{**orig_inputs[0], "artifact_ref": {"ref": orig_struct}}, *orig_inputs[1:]]
                            elif mal_mode == "null_sha":
                                orig_adm["inputs"] = [{**orig_inputs[0], "sha256": None}, *orig_inputs[1:]]
                            elif mal_mode == "removed_structure":
                                orig_adm["inputs"] = [p for p in orig_inputs if p.get("role") != "structure"]
                            elif mal_mode == "null_inputs":
                                orig_adm["inputs"] = None
                            elif mal_mode == "missing_inputs":
                                orig_adm.pop("inputs", None)
                            elif mal_mode == "comp_null_claim_inputs":
                                comp_out0["claim_dependencies"]["assessment"]["inputs"] = None
                            elif mal_mode == "comp_partial_claim_inputs":
                                comp_out0["claim_dependencies"]["assessment"]["inputs"] = [
                                    p for p in comp_out0["claim_dependencies"]["assessment"]["inputs"] if p.get("role") != "structure"
                                ]
                            elif mal_mode == "comp_unhashable_src_role":
                                comp_out0["source_inputs"][0]["role"] = ["structure"]
                            else:
                                comp_out0.pop("output_name", None)
                            if rehash_both:
                                new_a_sha = _ids.sha256_of_obj(orig_adm)
                                orig_comp["admission_sha256"] = new_a_sha
                                new_c_sha = _ids.sha256_of_obj(orig_comp)
                                mconn.execute(
                                    "UPDATE p0_execution_manifests SET admission_json=?, admission_sha256=?, completion_json=?, completion_sha256=? WHERE job_id=?",
                                    (json.dumps(orig_adm), new_a_sha, json.dumps(orig_comp), new_c_sha, j1["job_id"]),
                                )
                            else:
                                mconn.execute(
                                    "UPDATE p0_execution_manifests SET admission_json=?, completion_json=? WHERE job_id=?",
                                    (json.dumps(orig_adm), json.dumps(orig_comp), j1["job_id"]),
                                )
                            mconn.commit()
                            m_tbl = evidence_audit_closeout.build_evidence_table(mconn, rid)
                            self.assertIsInstance(m_tbl.get("rows"), list, (mal_mode, rehash_both))
                            meq = v62_sources.EvidenceQuery(mconn, rid, v62_sources.head_seq(mconn), v621_policy.pinned(mconn, rid), "LEAD")
                            meq.index_scientific_rows(m_tbl["rows"])
                            m_row = next(r for r in m_tbl["rows"] if r["source_artifact_ref"] == out_orig and r.get("metric_id") == "closure_distance_angstrom")
                            self.assertEqual(meq.assess_scientific_row_custody(out_orig, m_row).status, "UNKNOWN", (mal_mode, rehash_both))
                            self.assertEqual(
                                meq.assess(out_orig, "REPORT_FORMAL_METRIC", measurement={"measurement_key": m_row["measurement_key"]}).status,
                                "UNKNOWN", (mal_mode, rehash_both),
                            )
                            self.assertEqual(meq.assess(out_orig, "ENDORSE_QUALITATIVE").status, "UNKNOWN", (mal_mode, rehash_both))
                            m_paths = research_report.export(mconn, rid, work / f"exp_mc_{mal_mode}_{int(rehash_both)}", {})
                            m_view, _ = report_view.cold_read_report(Path(m_paths["result"]))
                            report_view.verify_export(m_view, Path(m_paths["result"]), Path(m_paths["report"]))
                        finally:
                            mconn.close()
            finally:
                ws.close()
                conn.close()

    def test_09_r08_nested_endpoints_never_mask_sibling_artifact_hash_mismatch(self):
        """Codex2 R07 P0-01 + Architect/Codex/Codex2 R08 P0-01: 3-stage calibration chain (S1 -> S2 -> S3)
        consuming whole-file upstream multi-endpoint outputs plus independent calibration inputs D (at S2) and E (at S3):
        - Intact D: S2 and S3 unbound `total` are ELIGIBLE in BOTH input orders `[readings, D]` and `[D, readings]`.
        - Tampered D (`ARTIFACT_HASH_MISMATCH`) OR `HOST_PUT` D (`ORIGIN_UNPROVEN`): BOTH S2 AND S3 (`total`,
          `assess_scientific_row_custody`, `measurement_key`, AND `ENDORSE_QUALITATIVE`) fail closed identically in BOTH orders!
        - Retracted S1 left source: BOTH S2 AND S3 flip to `INELIGIBLE / SOURCE_RETRACTED` in BOTH orders."""
        from gx_core.domain import ids as _ids
        from gx_core.p0 import v621_policy

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            conn = self._open_db(tmp)
            try:
                p_l = tmp / "l.json"
                p_r = tmp / "r.json"
                p_d = tmp / "d.json"
                p_e = tmp / "e.json"
                p_l.write_text('{"v": 1}\n', encoding="utf-8")
                p_r.write_text('{"v": 2}\n', encoding="utf-8")
                p_d.write_text('{"v": 2}\n', encoding="utf-8")
                p_e.write_text('{"v": 8}\n', encoding="utf-8")
                snap = v6_goal.start(
                    conn,
                    {
                        "project": "proj-r08",
                        "mode": "goal",
                        "objective": "R09 3-stage whole-file custody + sibling hash/origin preservation",
                        "workspace_api": 1,
                        "workspace": {"objective_scope": "run"},
                        "input_files": [
                            {"role": "l", "path": str(p_l)},
                            {"role": "r", "path": str(p_r)},
                            {"role": "calib_d", "path": str(p_d)},
                            {"role": "calib_e", "path": str(p_e)},
                        ],
                    },
                    run_key="r08-hash-mask",
                    current=None,
                )
                rid = snap["run_id"]
                in_files = json.loads(conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (rid,)).fetchone()[0])["files"]
                in_by_role = {f["role"]: f for f in in_files}
                l_ref, l_sha = in_by_role["l"]["artifact_ref"], in_by_role["l"]["sha256"]
                r_ref, r_sha = in_by_role["r"]["artifact_ref"], in_by_role["r"]["sha256"]
                d_ref, d_sha = in_by_role["calib_d"]["artifact_ref"], in_by_role["calib_d"]["sha256"]
                e_ref, e_sha = in_by_role["calib_e"]["artifact_ref"], in_by_role["calib_e"]["sha256"]
                svc = ArtifactService(conn)
                with store.transaction(conn):
                    d_hp = svc.publish_bytes(
                        namespace=f"{rid}/d_hp", rel_path="d_hp.json", kind="raw_data",
                        media_type="application/json", data=b'{"v": 2}\n',
                        run_id=rid, actor="lead", origin="HOST_PUT",
                    )
                    j1 = "job_r09_s1"
                    j2_rd, j2_dr = "job_r09_s2_rd", "job_r09_s2_dr"
                    j3_rd, j3_dr = "job_r09_s3_rd", "job_r09_s3_dr"
                    j2_hp_rd, j3_hp_rd = "job_r09_s2_hp_rd", "job_r09_s3_hp_rd"
                    j2_split_a, j3_split_a = "job_r10_s2_abase", "job_r10_s3_abase"
                    j2_split_z, j3_split_z = "job_r10_s2_zbase", "job_r10_s3_zbase"
                    for jid in (j1, j2_rd, j2_dr, j3_rd, j3_dr, j2_hp_rd, j3_hp_rd, j2_split_a, j3_split_a, j2_split_z, j3_split_z):
                        conn.execute(
                            "INSERT INTO jobs(job_id, run_id, capability_id, capability_version, status, "
                            "idempotency_key, submit_intent_json, input_manifest_ref, created_at) "
                            "VALUES (?,?,?,?,?,?,?,?,?)",
                            (jid, rid, "custom.calib", "1", "SUCCEEDED", f"idem-{jid}", "{}", l_ref, "2026-01-01T00:00:00Z"),
                        )
                    s1_out = svc.publish_bytes(
                        namespace=f"{rid}/s1", rel_path="s1.json", kind="analysis_output",
                        media_type="application/json", data=b'{"left": -3, "right": 3}\n',
                        run_id=rid, job_id=j1, actor="lead", origin="JOB_OUTPUT",
                    )
                    s2_rd_out = svc.publish_bytes(
                        namespace=f"{rid}/s2_rd", rel_path="s2.json", kind="analysis_output",
                        media_type="application/json", data=b'{"left": -5, "right": 1, "total": -4}\n',
                        run_id=rid, job_id=j2_rd, actor="lead", origin="JOB_OUTPUT",
                    )
                    s2_dr_out = svc.publish_bytes(
                        namespace=f"{rid}/s2_dr", rel_path="s2.json", kind="analysis_output",
                        media_type="application/json", data=b'{"left": -5, "right": 1, "total": -4}\n',
                        run_id=rid, job_id=j2_dr, actor="lead", origin="JOB_OUTPUT",
                    )
                    s3_rd_out = svc.publish_bytes(
                        namespace=f"{rid}/s3_rd", rel_path="s3.json", kind="analysis_output",
                        media_type="application/json", data=b'{"left": -13, "right": -7, "total": -20}\n',
                        run_id=rid, job_id=j3_rd, actor="lead", origin="JOB_OUTPUT",
                    )
                    s3_dr_out = svc.publish_bytes(
                        namespace=f"{rid}/s3_dr", rel_path="s3.json", kind="analysis_output",
                        media_type="application/json", data=b'{"left": -13, "right": -7, "total": -20}\n',
                        run_id=rid, job_id=j3_dr, actor="lead", origin="JOB_OUTPUT",
                    )
                    s2_hp_out = svc.publish_bytes(
                        namespace=f"{rid}/s2_hp", rel_path="s2.json", kind="analysis_output",
                        media_type="application/json", data=b'{"left": -5, "right": 1, "total": -4}\n',
                        run_id=rid, job_id=j2_hp_rd, actor="lead", origin="JOB_OUTPUT",
                    )
                    s3_hp_out = svc.publish_bytes(
                        namespace=f"{rid}/s3_hp", rel_path="s3.json", kind="analysis_output",
                        media_type="application/json", data=b'{"left": -13, "right": -7, "total": -20}\n',
                        run_id=rid, job_id=j3_hp_rd, actor="lead", origin="JOB_OUTPUT",
                    )
                    s2_sa_out = svc.publish_bytes(
                        namespace=f"{rid}/s2_sa", rel_path="s2.json", kind="analysis_output",
                        media_type="application/json", data=b'{"left": -5, "right": 1, "total": -4}\n',
                        run_id=rid, job_id=j2_split_a, actor="lead", origin="JOB_OUTPUT",
                    )
                    s3_sa_out = svc.publish_bytes(
                        namespace=f"{rid}/s3_sa", rel_path="s3.json", kind="analysis_output",
                        media_type="application/json", data=b'{"left": -13, "right": -7, "total": -20}\n',
                        run_id=rid, job_id=j3_split_a, actor="lead", origin="JOB_OUTPUT",
                    )
                    s2_sz_out = svc.publish_bytes(
                        namespace=f"{rid}/s2_sz", rel_path="s2.json", kind="analysis_output",
                        media_type="application/json", data=b'{"left": -5, "right": 1, "total": -4}\n',
                        run_id=rid, job_id=j2_split_z, actor="lead", origin="JOB_OUTPUT",
                    )
                    s3_sz_out = svc.publish_bytes(
                        namespace=f"{rid}/s3_sz", rel_path="s3.json", kind="analysis_output",
                        media_type="application/json", data=b'{"left": -13, "right": -7, "total": -20}\n',
                        run_id=rid, job_id=j3_split_z, actor="lead", origin="JOB_OUTPUT",
                    )
                    s1_adm = {
                        "job_id": j1, "run_id": rid, "capability": {"id": "custom.calib", "version": "1"},
                        "science_contract": {
                            "claim_dependencies": {
                                "s1.json": {
                                    "left": {"required_roles": ["l"], "metrics": ["left"]},
                                    "right": {"required_roles": ["r"], "metrics": ["right"]},
                                }
                            }
                        },
                        "inputs": [
                            {"role": "l", "artifact_ref": l_ref, "sha256": l_sha},
                            {"role": "r", "artifact_ref": r_ref, "sha256": r_sha},
                        ],
                        "output_declarations": [{"name": "s1.json", "source_roles": ["l", "r"], "metric_specs": {"left": {"unit": "1"}, "right": {"unit": "1"}}}],
                    }
                    s1_adm_sha = _ids.sha256_of_obj(s1_adm)
                    s1_comp = {
                        "job_id": j1, "admission_sha256": s1_adm_sha, "status": "SUCCEEDED",
                        "outputs": [{
                            "output_name": "s1.json", "declaration_name": "s1.json",
                            "artifact_ref": s1_out.artifact_ref, "sha256": s1_out.sha256,
                            "claim_dependencies": {
                                "left": {"inputs": [{"role": "l", "artifact_ref": l_ref, "sha256": l_sha}], "metrics": ["left"], "missing_roles": []},
                                "right": {"inputs": [{"role": "r", "artifact_ref": r_ref, "sha256": r_sha}], "metrics": ["right"], "missing_roles": []},
                            },
                        }],
                    }
                    conn.execute("INSERT INTO p0_execution_manifests VALUES (?,?,?,?,?)",
                                 (j1, json.dumps(s1_adm), s1_adm_sha, json.dumps(s1_comp), _ids.sha256_of_obj(s1_comp)))

                    def _insert_stage(jid, out_art, fname, pair):
                        roles = [p["role"] for p in pair]
                        adm = {
                            "job_id": jid, "run_id": rid, "capability": {"id": "custom.calib", "version": "1"},
                            "science_contract": {
                                "claim_dependencies": {
                                    fname: {
                                        "left": {"required_roles": roles, "metrics": ["left"]},
                                        "right": {"required_roles": roles, "metrics": ["right"]},
                                    }
                                }
                            },
                            "inputs": pair,
                            "output_declarations": [{"name": fname, "source_roles": roles, "metric_specs": {"left": {"unit": "1"}, "right": {"unit": "1"}}}],
                        }
                        adm_sha = _ids.sha256_of_obj(adm)
                        comp = {
                            "job_id": jid, "admission_sha256": adm_sha, "status": "SUCCEEDED",
                            "outputs": [{
                                "output_name": fname, "declaration_name": fname,
                                "artifact_ref": out_art.artifact_ref, "sha256": out_art.sha256,
                                "claim_dependencies": {
                                    "left": {"inputs": pair, "metrics": ["left"], "missing_roles": []},
                                    "right": {"inputs": pair, "metrics": ["right"], "missing_roles": []},
                                },
                            }],
                        }
                        conn.execute("INSERT INTO p0_execution_manifests VALUES (?,?,?,?,?)",
                                     (jid, json.dumps(adm), adm_sha, json.dumps(comp), _ids.sha256_of_obj(comp)))

                    pin_s1 = {"role": "readings", "artifact_ref": s1_out.artifact_ref, "sha256": s1_out.sha256}
                    pin_d = {"role": "calib_d", "artifact_ref": d_ref, "sha256": d_sha}
                    pin_d_hp = {"role": "calib_d", "artifact_ref": d_hp.artifact_ref, "sha256": d_hp.sha256}
                    pin_e = {"role": "calib_e", "artifact_ref": e_ref, "sha256": e_sha}
                    _insert_stage(j2_rd, s2_rd_out, "s2.json", [pin_s1, pin_d])
                    _insert_stage(j2_dr, s2_dr_out, "s2.json", [pin_d, pin_s1])
                    _insert_stage(j3_rd, s3_rd_out, "s3.json", [{"role": "readings", "artifact_ref": s2_rd_out.artifact_ref, "sha256": s2_rd_out.sha256}, pin_e])
                    _insert_stage(j3_dr, s3_dr_out, "s3.json", [pin_e, {"role": "readings", "artifact_ref": s2_dr_out.artifact_ref, "sha256": s2_dr_out.sha256}])
                    _insert_stage(j2_hp_rd, s2_hp_out, "s2.json", [pin_s1, pin_d_hp])
                    _insert_stage(j3_hp_rd, s3_hp_out, "s3.json", [{"role": "readings", "artifact_ref": s2_hp_out.artifact_ref, "sha256": s2_hp_out.sha256}, pin_e])

                    # Codex #1 & Codex2 R09 P0-01: split multi-claim per endpoint (`a_base` vs `z_base` + `left_cal`/`right_cal`)!
                    def _insert_split_stage(jid, out_art, fname, base_name, readings_pin, calib_pin):
                        c_left_role = {"role": "reference", "artifact_ref": calib_pin["artifact_ref"], "sha256": calib_pin["sha256"]}
                        c_right_role = {"role": "sibling", "artifact_ref": calib_pin["artifact_ref"], "sha256": calib_pin["sha256"]}
                        claims_spec = {
                            base_name: {"required_roles": ["readings"], "metrics": ["left", "right"]},
                            "left_cal": {"required_roles": ["reference"], "metrics": ["left"]},
                            "right_cal": {"required_roles": ["sibling"], "metrics": ["right"]},
                        }
                        # Sort claim dict keys to explicitly exercise `a_base` before vs `z_base` after `left_cal`/`right_cal`!
                        ordered_spec = {k: claims_spec[k] for k in sorted(claims_spec)}
                        ordered_comp = {
                            k: (
                                {"inputs": [readings_pin], "metrics": ["left", "right"], "missing_roles": []}
                                if k == base_name
                                else {"inputs": [c_left_role if k == "left_cal" else c_right_role], "metrics": ["left" if k == "left_cal" else "right"], "missing_roles": []}
                            )
                            for k in ordered_spec
                        }
                        adm = {
                            "job_id": jid, "run_id": rid, "capability": {"id": "custom.calib.split", "version": "1"},
                            "science_contract": {"claim_dependencies": {fname: ordered_spec}},
                            "inputs": [readings_pin, c_left_role, c_right_role],
                            "output_declarations": [{"name": fname, "source_roles": ["readings", "reference", "sibling"], "metric_specs": {"left": {"unit": "1"}, "right": {"unit": "1"}}}],
                        }
                        adm_sha = _ids.sha256_of_obj(adm)
                        comp = {
                            "job_id": jid, "admission_sha256": adm_sha, "status": "SUCCEEDED",
                            "outputs": [{"output_name": fname, "declaration_name": fname, "artifact_ref": out_art.artifact_ref, "sha256": out_art.sha256, "claim_dependencies": ordered_comp}],
                        }
                        conn.execute("INSERT INTO p0_execution_manifests VALUES (?,?,?,?,?)",
                                     (jid, json.dumps(adm), adm_sha, json.dumps(comp), _ids.sha256_of_obj(comp)))

                    _insert_split_stage(j2_split_a, s2_sa_out, "s2.json", "a_base", pin_s1, pin_d)
                    _insert_split_stage(j3_split_a, s3_sa_out, "s3.json", "a_base", {"role": "readings", "artifact_ref": s2_sa_out.artifact_ref, "sha256": s2_sa_out.sha256}, pin_e)
                    _insert_split_stage(j2_split_z, s2_sz_out, "s2.json", "z_base", pin_s1, pin_d)
                    _insert_split_stage(j3_split_z, s3_sz_out, "s3.json", "z_base", {"role": "readings", "artifact_ref": s2_sz_out.artifact_ref, "sha256": s2_sz_out.sha256}, pin_e)

                all_rows = [
                    {"measurement_key": "mk_s2_rd", "source_artifact_ref": s2_rd_out.artifact_ref, "status": "OBSERVED_NO_THRESHOLD", "dimension": "total"},
                    {"measurement_key": "mk_s2_dr", "source_artifact_ref": s2_dr_out.artifact_ref, "status": "OBSERVED_NO_THRESHOLD", "dimension": "total"},
                    {"measurement_key": "mk_s3_rd", "source_artifact_ref": s3_rd_out.artifact_ref, "status": "OBSERVED_NO_THRESHOLD", "dimension": "total"},
                    {"measurement_key": "mk_s3_dr", "source_artifact_ref": s3_dr_out.artifact_ref, "status": "OBSERVED_NO_THRESHOLD", "dimension": "total"},
                    {"measurement_key": "mk_s2_hp", "source_artifact_ref": s2_hp_out.artifact_ref, "status": "OBSERVED_NO_THRESHOLD", "dimension": "total"},
                    {"measurement_key": "mk_s3_hp", "source_artifact_ref": s3_hp_out.artifact_ref, "status": "OBSERVED_NO_THRESHOLD", "dimension": "total"},
                    {"measurement_key": "mk_s2_sa", "source_artifact_ref": s2_sa_out.artifact_ref, "status": "OBSERVED_NO_THRESHOLD", "dimension": "total"},
                    {"measurement_key": "mk_s3_sa", "source_artifact_ref": s3_sa_out.artifact_ref, "status": "OBSERVED_NO_THRESHOLD", "dimension": "total"},
                    {"measurement_key": "mk_s2_sz", "source_artifact_ref": s2_sz_out.artifact_ref, "status": "OBSERVED_NO_THRESHOLD", "dimension": "total"},
                    {"measurement_key": "mk_s3_sz", "source_artifact_ref": s3_sz_out.artifact_ref, "status": "OBSERVED_NO_THRESHOLD", "dimension": "total"},
                ]
                check_pairs = (
                    (s2_rd_out.artifact_ref, "mk_s2_rd"), (s2_dr_out.artifact_ref, "mk_s2_dr"),
                    (s3_rd_out.artifact_ref, "mk_s3_rd"), (s3_dr_out.artifact_ref, "mk_s3_dr"),
                    (s2_sa_out.artifact_ref, "mk_s2_sa"), (s3_sa_out.artifact_ref, "mk_s3_sa"),
                    (s2_sz_out.artifact_ref, "mk_s2_sz"), (s3_sz_out.artifact_ref, "mk_s3_sz"),
                )
                # 1) Intact D: S2 & S3 unbound `total` ELIGIBLE across both orders AND both split claim names!
                eq_ok = v62_sources.EvidenceQuery(conn, rid, v62_sources.head_seq(conn), v621_policy.pinned(conn, rid), "LEAD")
                eq_ok.index_scientific_rows(all_rows)
                for ref_x, mk_x in check_pairs:
                    self.assertEqual(eq_ok.assess(ref_x, "REPORT_FORMAL_METRIC", measurement={"measurement_key": mk_x}).status, "ELIGIBLE", mk_x)
                for ref_x, mk_x in ((s2_hp_out.artifact_ref, "mk_s2_hp"), (s3_hp_out.artifact_ref, "mk_s3_hp")):
                    r_mk = eq_ok.assess(ref_x, "REPORT_FORMAL_METRIC", measurement={"measurement_key": mk_x})
                    r_end = eq_ok.assess(ref_x, "ENDORSE_QUALITATIVE")
                    self.assertEqual((r_mk.status, r_mk.reason_code), ("UNKNOWN", "ORIGIN_UNPROVEN"))
                    self.assertEqual((r_end.status, r_end.reason_code), ("UNKNOWN", "ORIGIN_UNPROVEN"))

                # 2) Tamper D's original bytes (`ARTIFACT_HASH_MISMATCH`): BOTH S2 AND S3 fail closed across all orders & claim names!
                d_row = conn.execute("SELECT namespace, rel_path FROM artifacts WHERE artifact_ref=?", (d_ref,)).fetchone()
                d_file = svc.resolve_path(d_row["namespace"], d_row["rel_path"])
                d_file.chmod(0o644)
                d_file.write_bytes(b'{"v": 5}\n')
                eq_bad = v62_sources.EvidenceQuery(conn, rid, v62_sources.head_seq(conn), v621_policy.pinned(conn, rid), "LEAD")
                eq_bad.index_scientific_rows(all_rows)
                for ref_x, mk_x in check_pairs:
                    r_mk = eq_bad.assess(ref_x, "REPORT_FORMAL_METRIC", measurement={"measurement_key": mk_x})
                    r_row = eq_bad.assess_scientific_row_custody(ref_x, {"dimension": "total"})
                    r_end = eq_bad.assess(ref_x, "ENDORSE_QUALITATIVE")
                    self.assertEqual((r_mk.status, r_mk.reason_code), ("UNKNOWN", "ARTIFACT_HASH_MISMATCH"), mk_x)
                    self.assertEqual((r_row.status, r_row.reason_code), ("UNKNOWN", "ARTIFACT_HASH_MISMATCH"), mk_x)
                    self.assertEqual((r_end.status, r_end.reason_code), ("UNKNOWN", "ARTIFACT_HASH_MISMATCH"), mk_x)

                # 3) Retract S1 left source: SOURCE_RETRACTED takes priority at BOTH S2 AND S3 across all orders & claim names!
                l_bytes = svc.read_bytes(l_ref)
                with store.transaction(conn):
                    sid_l = v62_sources.persist_index(
                        conn, rid, l_ref, l_sha, "l.json", "text", len(l_bytes), {},
                        v62_sources.document_index(l_bytes, "text"),
                    )
                    store.transition(conn, machine="source", subject_id=sid_l, to_state="RETRACTED", actor="audit")
                eq_ret = v62_sources.EvidenceQuery(conn, rid, v62_sources.head_seq(conn), v621_policy.pinned(conn, rid), "LEAD")
                eq_ret.index_scientific_rows(all_rows)
                for ref_x, mk_x in check_pairs:
                    r_mk = eq_ret.assess(ref_x, "REPORT_FORMAL_METRIC", measurement={"measurement_key": mk_x})
                    r_end = eq_ret.assess(ref_x, "ENDORSE_QUALITATIVE")
                    self.assertEqual((r_mk.status, r_mk.reason_code), ("INELIGIBLE", "SOURCE_RETRACTED"), mk_x)
                    self.assertEqual((r_end.status, r_end.reason_code), ("INELIGIBLE", "SOURCE_RETRACTED"), mk_x)

                # Codex2 R10 P0-01: upstream output mixing scalar endpoints (`left`/`right` -> `[r_ref]` ELIGIBLE)
                # with an unmapped explicit claim (`calibration`, `metrics=[]` -> `[r_ref, l_ref]` RETRACTED):
                # whole-file read & ENDORSE_QUALITATIVE MUST include `calibration`, blocking downstream `s2_u.left`
                # and propagating `INELIGIBLE / SOURCE_RETRACTED` while preserving `s1_u.left`/`s1_u.right`!
                with store.transaction(conn):
                    j1_u, j2_u = "job_r11_s1_unmapped", "job_r11_s2_unmapped"
                    for jid in (j1_u, j2_u):
                        conn.execute(
                            "INSERT INTO jobs(job_id, run_id, capability_id, capability_version, status, "
                            "idempotency_key, submit_intent_json, input_manifest_ref, created_at) "
                            "VALUES (?,?,?,?,?,?,?,?,?)",
                            (jid, rid, "custom.unmapped", "1", "SUCCEEDED", f"idem-{jid}", "{}", r_ref, "2026-01-01T00:00:00Z"),
                        )
                    s1_u = svc.publish_bytes(
                        namespace=f"{rid}/s1_u", rel_path="s1_u.json", kind="analysis_output",
                        media_type="application/json", data=b'{"left": 4, "right": 4, "adjusted": -2}\n',
                        run_id=rid, job_id=j1_u, actor="lead", origin="JOB_OUTPUT",
                    )
                    s2_u = svc.publish_bytes(
                        namespace=f"{rid}/s2_u", rel_path="s2_u.json", kind="analysis_output",
                        media_type="application/json", data=b'{"left": -2, "right": 4, "adjusted": -2}\n',
                        run_id=rid, job_id=j2_u, actor="lead", origin="JOB_OUTPUT",
                    )
                    pin_r_ok = {"role": "readings", "artifact_ref": r_ref, "sha256": r_sha}
                    pin_l_ret = {"role": "reference", "artifact_ref": l_ref, "sha256": l_sha}
                    adm_u1 = {
                        "job_id": j1_u, "run_id": rid, "capability": {"id": "custom.unmapped", "version": "1"},
                        "science_contract": {
                            "claim_dependencies": {
                                "s1_u.json": {
                                    "base": {"required_roles": ["readings"], "metrics": ["left", "right"]},
                                    "calibration": {"required_roles": ["readings", "reference"], "metrics": []},
                                }
                            }
                        },
                        "inputs": [pin_r_ok, pin_l_ret],
                        "output_declarations": [{"name": "s1_u.json", "source_roles": ["readings", "reference"], "metric_specs": {"left": {"unit": "1"}, "right": {"unit": "1"}}}],
                    }
                    adm_u1_sha = _ids.sha256_of_obj(adm_u1)
                    comp_u1 = {
                        "job_id": j1_u, "admission_sha256": adm_u1_sha, "status": "SUCCEEDED",
                        "outputs": [{
                            "output_name": "s1_u.json", "declaration_name": "s1_u.json",
                            "artifact_ref": s1_u.artifact_ref, "sha256": s1_u.sha256,
                            "claim_dependencies": {
                                "base": {"inputs": [pin_r_ok], "metrics": ["left", "right"], "missing_roles": []},
                                "calibration": {"inputs": [pin_r_ok, pin_l_ret], "metrics": [], "missing_roles": []},
                            },
                        }],
                    }
                    conn.execute("INSERT INTO p0_execution_manifests VALUES (?,?,?,?,?)",
                                 (j1_u, json.dumps(adm_u1), adm_u1_sha, json.dumps(comp_u1), _ids.sha256_of_obj(comp_u1)))
                    pin_s1_u = {"role": "readings", "artifact_ref": s1_u.artifact_ref, "sha256": s1_u.sha256}
                    adm_u2 = {
                        "job_id": j2_u, "run_id": rid, "capability": {"id": "custom.unmapped", "version": "1"},
                        "science_contract": {
                            "claim_dependencies": {
                                "s2_u.json": {
                                    "base": {"required_roles": ["readings"], "metrics": ["left", "right"]},
                                }
                            }
                        },
                        "inputs": [pin_s1_u],
                        "output_declarations": [{"name": "s2_u.json", "source_roles": ["readings"], "metric_specs": {"left": {"unit": "1"}, "right": {"unit": "1"}}}],
                    }
                    adm_u2_sha = _ids.sha256_of_obj(adm_u2)
                    comp_u2 = {
                        "job_id": j2_u, "admission_sha256": adm_u2_sha, "status": "SUCCEEDED",
                        "outputs": [{
                            "output_name": "s2_u.json", "declaration_name": "s2_u.json",
                            "artifact_ref": s2_u.artifact_ref, "sha256": s2_u.sha256,
                            "claim_dependencies": {
                                "base": {"inputs": [pin_s1_u], "metrics": ["left", "right"], "missing_roles": []},
                            },
                        }],
                    }
                    conn.execute("INSERT INTO p0_execution_manifests VALUES (?,?,?,?,?)",
                                 (j2_u, json.dumps(adm_u2), adm_u2_sha, json.dumps(comp_u2), _ids.sha256_of_obj(comp_u2)))
                eq_u = v62_sources.EvidenceQuery(conn, rid, v62_sources.head_seq(conn), v621_policy.pinned(conn, rid), "LEAD")
                eq_u.index_scientific_rows([
                    {"measurement_key": "mk_u1_l", "source_artifact_ref": s1_u.artifact_ref, "status": "OBSERVED_NO_THRESHOLD", "dimension": "left"},
                    {"measurement_key": "mk_u1_adj", "source_artifact_ref": s1_u.artifact_ref, "status": "OBSERVED_NO_THRESHOLD", "dimension": "adjusted"},
                    {"measurement_key": "mk_u2_l", "source_artifact_ref": s2_u.artifact_ref, "status": "OBSERVED_NO_THRESHOLD", "dimension": "left"},
                    {"measurement_key": "mk_u2_adj", "source_artifact_ref": s2_u.artifact_ref, "status": "OBSERVED_NO_THRESHOLD", "dimension": "adjusted"},
                ])
                # S1 independent scalar `left` stays ELIGIBLE; S1 `adjusted` & whole-file ENDORSE flip to SOURCE_RETRACTED!
                self.assertEqual(eq_u.assess(s1_u.artifact_ref, "REPORT_FORMAL_METRIC", measurement={"measurement_key": "mk_u1_l"}).status, "ELIGIBLE")
                self.assertEqual(
                    (eq_u.assess(s1_u.artifact_ref, "REPORT_FORMAL_METRIC", measurement={"measurement_key": "mk_u1_adj"}).status,
                     eq_u.assess(s1_u.artifact_ref, "REPORT_FORMAL_METRIC", measurement={"measurement_key": "mk_u1_adj"}).reason_code),
                    ("INELIGIBLE", "SOURCE_RETRACTED"),
                )
                self.assertEqual(
                    (eq_u.assess(s1_u.artifact_ref, "ENDORSE_QUALITATIVE").status,
                     eq_u.assess(s1_u.artifact_ref, "ENDORSE_QUALITATIVE").reason_code),
                    ("INELIGIBLE", "SOURCE_RETRACTED"),
                )
                # S2 whole-file read of S1 MUST NOT be ELIGIBLE on `left`, and MUST be SOURCE_RETRACTED on `adjusted` & ENDORSE!
                self.assertNotEqual(eq_u.assess(s2_u.artifact_ref, "REPORT_FORMAL_METRIC", measurement={"measurement_key": "mk_u2_l"}).status, "ELIGIBLE")
                self.assertEqual(
                    (eq_u.assess(s2_u.artifact_ref, "REPORT_FORMAL_METRIC", measurement={"measurement_key": "mk_u2_adj"}).status,
                     eq_u.assess(s2_u.artifact_ref, "REPORT_FORMAL_METRIC", measurement={"measurement_key": "mk_u2_adj"}).reason_code),
                    ("INELIGIBLE", "SOURCE_RETRACTED"),
                )
                self.assertEqual(
                    (eq_u.assess(s2_u.artifact_ref, "ENDORSE_QUALITATIVE").status,
                     eq_u.assess(s2_u.artifact_ref, "ENDORSE_QUALITATIVE").reason_code),
                    ("INELIGIBLE", "SOURCE_RETRACTED"),
                )
            finally:
                conn.close()

    def test_10_r12_two_hop_upstream_claim_and_endpoint_omissions_never_bypass_withdrawal(self):
        """Codex #1 R12 P0-01 & P0-02: two-hop CPU calibration chain (`cite_all=False`, only downstream child cited,
        upstream `ref_b` withdrawn, initial value `4 - 7 - 2 = -5`):
        - Variant A (P0-01): upstream declares two claims (`data` + `calibration`) both covering `left`; deleting
          `calibration` from upstream admission `science_contract.claim_dependencies` (with stale OR recomputed digests)
          MUST fail closed to UNKNOWN and keep `-5` withheld in verified export (never ELIGIBLE!).
        - Variant B (P0-02): upstream declares `left` via `source_roles` + `metric_specs` with no finer claims;
          dropping `reference` from upstream completion `endpoint_dependencies.left.inputs` (or setting inputs=None /
          missing / unhashable, with stale OR recomputed digests) MUST fail closed to UNKNOWN and keep `-5` withheld!"""
        from contextlib import ExitStack, closing
        from types import SimpleNamespace
        from gx_core.domain import ids as _ids10
        from gx_core.p0 import manifest as p0_manifest, report_view, research_report, v6_decisions, v6_goal, v6_jobs, v62_sources, v621_policy
        from tests import test_endpoint_lineage_branches as ep_branches
        from tests import test_v62_outputs as series
        from tests import test_v6_named_ports as named_ports
        from tests.test_enzyme_pipeline_v3 import lead, native_state
        from tests.test_v6_decisions import bind_native_fixture, branch, draft

        def _make_chain_pkg(pkg_dir: Path, *, with_two_claims: bool) -> Path:
            pkg = ep_branches.package_at(pkg_dir, "left", False)
            spec_p = pkg / "series.json"
            spec = json.loads(spec_p.read_bytes())
            out_decl = spec["manifest"]["outputs"][0]
            out_decl["metric_specs"] = {
                "left": dict(reader="json/1", op="decimal/1", pointer="/left", unit="1", places=0),
            }
            spec_p.write_text(json.dumps(spec), encoding="utf-8")
            if with_two_claims:
                contract = {
                    "version": "two-claims-left/1",
                    "claim_dependencies": {
                        "mean.json": {
                            "data": {"required_roles": ["readings"], "input_endpoints": {"readings": "left"}, "metrics": ["left"]},
                            "calibration": {"required_roles": ["reference"], "metrics": ["left"]},
                        }
                    },
                }
                plugin_code = (
                    f"def contract(capability):\n    return {contract!r}\n"
                    'def validate(ctx, capability, refs, parameters, *, producers):\n'
                    '    if len(refs) not in (2,3): raise ValueError("Expected 2 or 3 refs")\n'
                    'def bind(ctx, capability, refs, parameters):\n'
                    '    return dict(readings=refs[0], reference=refs[1], sibling=refs[-1]), parameters\n'
                    'def register(ctx):\n    ctx.capabilities.add_manifest("series.json")\n'
                    '    ctx.goal_methods.register("instrument-series@1", validate=validate, bind=bind, science_contract=contract)\n'
                )
            else:
                plugin_code = (
                    'def validate(ctx, capability, refs, parameters, *, producers):\n'
                    '    if len(refs) not in (2,3): raise ValueError("Expected 2 or 3 refs")\n'
                    'def bind(ctx, capability, refs, parameters):\n'
                    '    return dict(readings=refs[0], reference=refs[1], sibling=refs[-1]), parameters\n'
                    'def register(ctx):\n    ctx.capabilities.add_manifest("series.json")\n'
                    '    ctx.goal_methods.register("instrument-series@1", validate=validate, bind=bind)\n'
                )
            (pkg / "plugin.py").write_text(plugin_code, encoding="utf-8")
            return pkg

        def _dual_delete_calibration(a, co):
            a["science_contract"]["claim_dependencies"]["mean.json"].pop("calibration", None)
            co["outputs"][0]["claim_dependencies"].pop("calibration", None)

        def _dual_rebind_calibration_to_sibling(a, co):
            a["science_contract"]["claim_dependencies"]["mean.json"]["calibration"]["required_roles"] = ["sibling"]
            sib_pin = next(p for p in a["inputs"] if p.get("role") == "sibling")
            co["outputs"][0]["claim_dependencies"]["calibration"]["inputs"] = [
                {k: sib_pin[k] for k in ("role", "artifact_ref", "sha256")}
            ]

        def _dual_remove_ref_all(a, co):
            a["output_declarations"][0]["source_roles"] = [
                r for r in a["output_declarations"][0]["source_roles"] if r != "reference"
            ]
            co["outputs"][0]["source_inputs"] = [
                p for p in co["outputs"][0]["source_inputs"] if p.get("role") != "reference"
            ]
            co["outputs"][0]["endpoint_dependencies"]["left"]["inputs"] = [
                p for p in co["outputs"][0]["endpoint_dependencies"]["left"]["inputs"] if p.get("role") != "reference"
            ]

        def _dual_remove_ref_omit_ep(a, co):
            a["output_declarations"][0]["source_roles"] = [
                r for r in a["output_declarations"][0]["source_roles"] if r != "reference"
            ]
            co["outputs"][0]["source_inputs"] = [
                p for p in co["outputs"][0]["source_inputs"] if p.get("role") != "reference"
            ]
            co["outputs"][0].pop("endpoint_dependencies", None)

        def _strip_schemas(fn):
            def _wrapped(a, co):
                fn(a, co)
                a.pop("schema", None)
                co.pop("schema", None)
            return _wrapped

        for variant, with_two_claims, muts in (
            (
                "p0_01_drop_adm_claim",
                True,
                {
                    "drop_calibration_clause": lambda a, co: a["science_contract"]["claim_dependencies"]["mean.json"].pop("calibration"),
                    "clear_science_contract": lambda a, co: a.update(science_contract={}),
                    "delete_science_contract": lambda a, co: a.pop("science_contract", None),
                    "dual_delete_calibration": _dual_delete_calibration,
                    "dual_rebind_calibration_to_sibling": _dual_rebind_calibration_to_sibling,
                    "dual_delete_calibration_no_schema": _strip_schemas(_dual_delete_calibration),
                    "dual_rebind_calibration_no_schema": _strip_schemas(_dual_rebind_calibration_to_sibling),
                },
            ),
            (
                "p0_02_partial_ep_deps",
                False,
                {
                    "drop_ep_reference": lambda a, co: co["outputs"][0]["endpoint_dependencies"]["left"].update(
                        inputs=[p for p in co["outputs"][0]["endpoint_dependencies"]["left"]["inputs"] if p.get("role") != "reference"]
                    ),
                    "null_ep_inputs": lambda a, co: co["outputs"][0]["endpoint_dependencies"]["left"].update(inputs=None),
                    "missing_ep_inputs": lambda a, co: co["outputs"][0]["endpoint_dependencies"]["left"].pop("inputs", None),
                    "unhashable_ep_role": lambda a, co: co["outputs"][0]["endpoint_dependencies"]["left"]["inputs"][0].update(role=["readings"]),
                    "dual_remove_ref_all": _dual_remove_ref_all,
                    "dual_remove_ref_omit_ep": _dual_remove_ref_omit_ep,
                    "dual_remove_ref_all_no_schema": _strip_schemas(_dual_remove_ref_all),
                    "dual_remove_ref_omit_ep_no_schema": _strip_schemas(_dual_remove_ref_omit_ep),
                    "null_adm_claim_deps_map": lambda a, co: a.update(science_contract={"claim_dependencies": None}),
                },
            ),
        ):
            with tempfile.TemporaryDirectory() as tmp:
                directory = Path(tmp)
                with ExitStack() as resources:
                    resources.enter_context(native_state(directory))
                    db = resources.enter_context(closing(store.open_store(directory / "gx.db")))
                    resources.enter_context(patch.object(series, "FIXTURE", _make_chain_pkg(directory, with_two_claims=with_two_claims)))
                    (directory / "release").mkdir()
                    (directory / "release/contracts").symlink_to(Path(series.__file__).resolve().parents[1] / "contracts")
                    extra = []
                    for name, value in (("ref_b", 7), ("ref_c", 1), ("subtract_d", 2)):
                        orig = directory / f"{name}.json"
                        orig.write_text(json.dumps({"value": value}), encoding="utf-8")
                        extra.append({"role": name, "path": str(orig)})
                    run, first = series.start_series_goal(
                        SimpleNamespace(enterContext=resources.enter_context), db, directory,
                        readings={"left": 4, "right": 4}, extra_files=extra,
                    )
                    files = json.loads(db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run,)).fetchone()[0])["files"]
                    refs = {f["role"]: f["artifact_ref"] for f in files}
                    assets = ArtifactService(db)
                    ref_b_ref = refs["ref_b"]
                    raw_b = assets.read_bytes(ref_b_ref)
                    sid_b = v62_sources.persist_index(
                        db, run, ref_b_ref, assets.describe(ref_b_ref)["sha256"], "ref_b.json",
                        "json", len(raw_b), {}, v62_sources.document_index(raw_b, "json"),
                    )
                    n0 = dict(
                        op="add_node", node="local:step0", branch="local:b", capability=series.METHOD,
                        inputs=[first, refs["ref_b"], refs["ref_c"]], parameters={}, depends_on=[],
                        question="Upstream calibration.",
                    )
                    n1 = dict(
                        op="add_node", node="local:step1", branch="local:b", capability=series.METHOD,
                        inputs=["local:step0", refs["subtract_d"]], parameters={}, depends_on=["local:step0"],
                        input_ports=[{"index": 0, "output": "mean.json"}],
                        question="Downstream calibration.",
                    )
                    decision = draft({**branch("b"), "budget_limits": {"cpu_seconds": 100, "job_submissions": 2}}, n0, n1)
                    aliases = v6_decisions.adopt(db, **bind_native_fixture(db, run, directory), decision=decision)["aliases"]
                    nid0, nid1 = aliases["local:step0"], aliases["local:step1"]
                    settled = named_ports.NamedOutputs.settle(
                        SimpleNamespace(run=run, assertTrue=self.assertTrue, assertEqual=self.assertEqual, fail=self.fail),
                        [nid0, nid1], db,
                    )
                    self.assertEqual(settled[nid0]["status"], "SUCCEEDED")
                    self.assertEqual(settled[nid1]["status"], "SUCCEEDED")
                    job0 = settled[nid0]["job_id"]
                    pub0, = p0_manifest.read_manifest(db, job0)["completion"]["outputs"]
                    parent_ref = pub0["artifact_ref"]
                    pub1, = p0_manifest.read_manifest(db, settled[nid1]["job_id"])["completion"]["outputs"]
                    child_ref = pub1["artifact_ref"]
                    v6_goal.ensure_task(db, run)
                    call = lead(db, run, directory)
                    rows1 = call("gx_read_artifact", {"ref": child_ref, "endpoint_offset": 0})["endpoint_rows"]
                    call("gx_decide_revision", {"decision": {
                        "rationale": "Cite downstream calibrated left reading only.",
                        "evidence_refs": [child_ref],
                        "metric_refs": [f"{child_ref}#{r['key']}" for r in rows1],
                        "ops": [{"op": "close_run", "reason": "Retain downstream calibration.", "claim_refs": [], "unresolved": []}],
                    }})
                    v6_jobs.advance(db, run)

                    # Baseline before retraction: formal reading left = -5
                    pre_paths = research_report.export(db, run, directory / "exp_pre", {})
                    pre_doc = json.loads(Path(pre_paths["result"]).read_bytes())
                    self.assertEqual([r["value"] for r in pre_doc["formal_readings"]], [-5], variant)
                    child_ep = pre_doc["final_decision"]["used_endpoints"][0]

                    # Withdraw upstream ref_b -> intact control withholds -5 as INELIGIBLE / SOURCE_RETRACTED!
                    with store.transaction(db):
                        store.transition(db, machine="source", subject_id=sid_b, to_state="RETRACTED", actor="auditor")
                    intact_paths = research_report.export(db, run, directory / "exp_intact", {})
                    intact_doc = json.loads(Path(intact_paths["result"]).read_bytes())
                    self.assertEqual(intact_doc["formal_readings"], [], variant)
                    self.assertEqual(intact_doc["final_decision"]["withheld_readings"][0]["reason_code"], "SOURCE_RETRACTED", variant)
                    # Codex #1 R13 P1-01: nonempty finding_refs on ordinary child output MUST NOT bypass withdrawal!
                    eq_intact = v62_sources.EvidenceQuery(db, run, v62_sources.head_seq(db), v621_policy.pinned(db, run), "LEAD")
                    q_with_ref = eq_intact.assess(child_ref, "ENDORSE_QUALITATIVE", finding_refs=[parent_ref])
                    self.assertEqual((q_with_ref.status, q_with_ref.reason_code), ("INELIGIBLE", "SOURCE_RETRACTED"), variant)

                    for mname, mut_fn in muts.items():
                        for rehash in (False, True):
                            copy_db = directory / f"gx_{mname}_{int(rehash)}.db"
                            c = store.open_store(copy_db)
                            try:
                                db.backup(c)
                                row0 = c.execute(
                                    "SELECT admission_json, completion_json FROM p0_execution_manifests WHERE job_id=?",
                                    (job0,),
                                ).fetchone()
                                adm0 = json.loads(row0[0])
                                comp0 = json.loads(row0[1])
                                mut_fn(adm0, comp0)
                                if rehash:
                                    a_sha = _ids10.sha256_of_obj(adm0)
                                    comp0["admission_sha256"] = a_sha
                                    c_sha = _ids10.sha256_of_obj(comp0)
                                    c.execute(
                                        "UPDATE p0_execution_manifests SET admission_json=?, admission_sha256=?, completion_json=?, completion_sha256=? WHERE job_id=?",
                                        (json.dumps(adm0), a_sha, json.dumps(comp0), c_sha, job0),
                                    )
                                else:
                                    c.execute(
                                        "UPDATE p0_execution_manifests SET admission_json=?, completion_json=? WHERE job_id=?",
                                        (json.dumps(adm0), json.dumps(comp0), job0),
                                    )
                                c.commit()
                                eq = v62_sources.EvidenceQuery(c, run, v62_sources.head_seq(c), v621_policy.pinned(c, run), "LEAD")
                                res_f = eq.assess(child_ref, "REPORT_FORMAL_METRIC", measurement=child_ep)
                                self.assertEqual(res_f.status, "UNKNOWN", (variant, mname, rehash, res_f))
                                eq_q = v62_sources.EvidenceQuery(c, run, v62_sources.head_seq(c), v621_policy.pinned(c, run), "LEAD")
                                res_q = eq_q.assess(child_ref, "ENDORSE_QUALITATIVE")
                                self.assertEqual(res_q.status, "UNKNOWN", (variant, mname, rehash, res_q))
                                res_q_ref = eq_q.assess(child_ref, "ENDORSE_QUALITATIVE", finding_refs=[parent_ref])
                                self.assertEqual(res_q_ref.status, "UNKNOWN", (variant, mname, rehash, res_q_ref))
                                m_paths = research_report.export(c, run, directory / f"exp_{mname}_{int(rehash)}", {})
                                m_doc = json.loads(Path(m_paths["result"]).read_bytes())
                                self.assertEqual(m_doc["formal_readings"], [], (variant, mname, rehash, m_doc["formal_readings"]))
                                self.assertEqual(len(m_doc["final_decision"].get("withheld_readings", ())), 1, (variant, mname, rehash))
                                self.assertEqual(m_doc["final_decision"]["withheld_readings"][0]["status"], "UNASSESSED")
                                mv, _ = report_view.cold_read_report(Path(m_paths["result"]))
                                report_view.verify_export(mv, Path(m_paths["result"]), Path(m_paths["report"]))
                            finally:
                                c.close()

    def test_11_r13_three_endpoint_compact_row_recovery_and_invented_id_rejection(self):
        """Codex #1 R13/R14 P1-01/P1-02 + Architect R14 P1-01 + Codex2 R14 P1-01/P1-02:
        Real 3-endpoint pages under PAGE_BYTES across three layouts:
        - `standard`: 2 full IDs (`left`, `right`) + 1 row-only (`zz`)
        - `two_row_only`: 1 full ID (`left`) + 2 row-only (`right`, `zz`)
        - `left_row_only`: large `left` scope so full IDs are (`right`, `zz`) and `left` is row-only at index 0
        Verifies:
        1. Every `withheld_readings` entry maps `(metric_ref -> exact baseline metric_id)` 1-to-1 (never swapped,
           never hex key!) and `REPORT.md` names the exact withheld metric (`left`/`right`/`zz`).
        2. Cross-source alias (`pub_b#rkey_a`) and invented prefix (`metric_invented#rkey_a`) BOTH return None
           from `endpoint_reading` AND raise `ValueError` in `decision_readings` even when unsealed!"""
        from contextlib import ExitStack, closing
        from types import SimpleNamespace
        from gx_core.domain import ids as _ids11
        from gx_core.p0 import manifest as p0_manifest, report_view, research_report, v6_decisions, v6_goal, v6_jobs, v62_sources, v621_policy
        from tests import test_endpoint_lineage_branches as ep_branches
        from tests import test_v62_outputs as series
        from tests import test_v6_named_ports as named_ports
        from tests.test_enzyme_pipeline_v3 import lead, native_state
        from tests.test_v6_decisions import bind_native_fixture, branch, draft

        for layout in ("standard", "two_row_only", "left_row_only"):
            with tempfile.TemporaryDirectory() as tmp:
                directory = Path(tmp)
                with ExitStack() as resources:
                    resources.enter_context(native_state(directory))
                    db = resources.enter_context(closing(store.open_store(directory / "gx.db")))
                    pkg = ep_branches.package_at(directory, "left", False)
                    spec_p = pkg / "series.json"
                    spec = json.loads(spec_p.read_bytes())
                    out_decl = spec["manifest"]["outputs"][0]
                    out_decl["metric_specs"]["zz"] = dict(reader="json/1", op="decimal/1", pointer="/zz", unit="1", places=0)
                    if layout == "two_row_only":
                        for mk in ("left", "right", "zz"):
                            out_decl["metric_specs"][mk]["scope"] = {"observation_ids": "/observations"}
                    elif layout == "left_row_only":
                        out_decl["metric_specs"]["left"]["scope"] = {"observation_ids": "/observations"}
                    spec_p.write_text(json.dumps(spec), encoding="utf-8")
                    (pkg / "measure.py").write_text(
                        "import json, sys\nfrom pathlib import Path\nbase, b, c, out = map(Path, sys.argv[1:])\n"
                        "values = json.loads(base.read_bytes())\n"
                        "values['left'] -= json.loads(b.read_bytes())['value']\n"
                        "values['right'] -= json.loads(c.read_bytes())['value']\n"
                        "values['zz'] = values['left'] + values['right']\n"
                        "values['observations'] = list(range(240))\n"
                        "(out / 'mean.json').write_text(json.dumps(values))\n",
                        encoding="utf-8",
                    )
                    resources.enter_context(patch.object(series, "FIXTURE", pkg))
                    (directory / "release").mkdir()
                    (directory / "release/contracts").symlink_to(Path(series.__file__).resolve().parents[1] / "contracts")
                    extra = []
                    for name, value in (("ref_a1", 2), ("ref_a2", 3), ("ref_b1", 5), ("ref_b2", 1)):
                        orig = directory / f"{name}.json"
                        orig.write_text(json.dumps({"value": value}), encoding="utf-8")
                        extra.append({"role": name, "path": str(orig)})
                    run, first = series.start_series_goal(
                        SimpleNamespace(enterContext=resources.enter_context), db, directory,
                        readings={"left": 20, "right": 20}, extra_files=extra,
                    )
                    files = json.loads(db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run,)).fetchone()[0])["files"]
                    refs = {f["role"]: f["artifact_ref"] for f in files}
                    node_a = dict(op="add_node", node="local:jobA", branch="local:b", capability=series.METHOD,
                                  inputs=[first, refs["ref_a1"], refs["ref_a2"]], parameters={}, depends_on=[], question="A")
                    node_b = dict(op="add_node", node="local:jobB", branch="local:b", capability=series.METHOD,
                                  inputs=[first, refs["ref_b1"], refs["ref_b2"]], parameters={}, depends_on=[], question="B")
                    decision = draft({**branch("b"), "budget_limits": {"cpu_seconds": 100, "job_submissions": 2}}, node_a, node_b)
                    aliases = v6_decisions.adopt(db, **bind_native_fixture(db, run, directory), decision=decision)["aliases"]
                    nid_a, nid_b = aliases["local:jobA"], aliases["local:jobB"]
                    settled = named_ports.NamedOutputs.settle(
                        SimpleNamespace(run=run, assertTrue=self.assertTrue, assertEqual=self.assertEqual, fail=self.fail),
                        [nid_a, nid_b], db,
                    )
                    job_a = settled[nid_a]["job_id"]
                    pub_a, = p0_manifest.read_manifest(db, job_a)["completion"]["outputs"]
                    pub_b, = p0_manifest.read_manifest(db, settled[nid_b]["job_id"])["completion"]["outputs"]
                    v6_goal.ensure_task(db, run)
                    call = lead(db, run, directory)
                    page_a = call("gx_read_artifact", {"ref": pub_a["artifact_ref"], "endpoint_offset": 0})
                    page_b = call("gx_read_artifact", {"ref": pub_b["artifact_ref"], "endpoint_offset": 0})
                    self.assertEqual(len(page_a["endpoint_rows"]), 3, layout)
                    self.assertLess(len(page_a["verified_metrics"]), 3, layout)
                    if layout == "two_row_only":
                        self.assertEqual(len(page_a["verified_metrics"]), 1, layout)
                    selected = [f"{pub_a['artifact_ref']}#{r['key']}" for r in page_a["endpoint_rows"]] + [
                        f"{pub_b['artifact_ref']}#{r['key']}" for r in page_b["endpoint_rows"]
                    ]
                    call("gx_decide_revision", {"decision": {
                        "rationale": f"Cite all 3 endpoints on A and B ({layout}).",
                        "evidence_refs": [pub_a["artifact_ref"], pub_b["artifact_ref"]],
                        "metric_refs": selected,
                        "ops": [{"op": "close_run", "reason": "Retain all 6 readings.", "claim_refs": [], "unresolved": []}],
                    }})
                    v6_jobs.advance(db, run)
                    base_paths = research_report.export(db, run, directory / "exp_base", {})
                    base_doc = json.loads(Path(base_paths["result"]).read_bytes())
                    self.assertEqual(len(base_doc["formal_readings"]), 6, layout)
                    base_a_ids = {
                        r["metric_ref"]: r["metric_id"]
                        for r in base_doc["formal_readings"]
                        if r["source_ref"] == pub_a["artifact_ref"]
                    }
                    self.assertEqual(set(base_a_ids.values()), {"left", "right", "zz"}, layout)

                    for mode, fn in (
                        ("missing_manifest", None),
                        ("drop_runner_sha", lambda a, co: co["outputs"][0].pop("runner_sha256", None)),
                        ("change_left_places", lambda a, co: a["output_declarations"][0]["metric_specs"]["left"].update(places=2)),
                    ):
                        c = store.open_store(directory / f"gx_{mode}.db")
                        try:
                            db.backup(c)
                            if mode == "missing_manifest":
                                c.execute("DELETE FROM p0_execution_manifests WHERE job_id=?", (job_a,))
                            else:
                                row_m = c.execute("SELECT admission_json, completion_json FROM p0_execution_manifests WHERE job_id=?", (job_a,)).fetchone()
                                adm, comp = json.loads(row_m[0]), json.loads(row_m[1])
                                fn(adm, comp)
                                a_sha = _ids11.sha256_of_obj(adm)
                                comp["admission_sha256"] = a_sha
                                c_sha = _ids11.sha256_of_obj(comp)
                                c.execute(
                                    "UPDATE p0_execution_manifests SET admission_json=?, admission_sha256=?, completion_json=?, completion_sha256=? WHERE job_id=?",
                                    (json.dumps(adm), a_sha, json.dumps(comp), c_sha, job_a),
                                )
                            c.commit()
                            paths = research_report.export(c, run, directory / f"exp_{mode}", {})
                            doc = json.loads(Path(paths["result"]).read_bytes())
                            md_text = Path(paths["report"]).read_text(encoding="utf-8")
                            active_b = {(r["source_ref"], r["metric_id"]): r["value"] for r in doc["formal_readings"]}
                            self.assertEqual(
                                active_b,
                                {(pub_b["artifact_ref"], "left"): 15, (pub_b["artifact_ref"], "right"): 19, (pub_b["artifact_ref"], "zz"): 34},
                                (layout, mode),
                            )
                            withheld_a = [w for w in doc["final_decision"].get("withheld_readings", ()) if w["source_ref"] == pub_a["artifact_ref"]]
                            self.assertEqual(len(withheld_a), 3, (layout, mode, withheld_a))
                            self.assertTrue(all(w["status"] == "UNASSESSED" for w in withheld_a))
                            # Exact 1-to-1 `(metric_ref -> metric_id)` attribution (NEVER swapped, NEVER hex key!)
                            got_a_ids = {w["metric_ref"]: w["metric_id"] for w in withheld_a}
                            self.assertEqual(got_a_ids, base_a_ids, (layout, mode, got_a_ids, base_a_ids))
                            for mk in ("left", "right", "zz"):
                                self.assertIn(f"{mk} · UNASSESSED", md_text, (layout, mode, mk))
                            v_mode, _ = report_view.cold_read_report(Path(paths["result"]))
                            report_view.verify_export(v_mode, Path(paths["result"]), Path(paths["report"]))
                            # Cross-source `#rkey_a`, invented-prefix `#rkey_a`, and invented full ID MUST all be rejected!
                            eq = v62_sources.EvidenceQuery(c, run, v62_sources.head_seq(c), v621_policy.pinned(c, run), "LEAD")
                            a_entry = next(e for e in base_doc["final_decision"]["used_endpoints"] if e["source_ref"] == pub_a["artifact_ref"])
                            rkey_a = page_a["endpoint_rows"][-1]["key"]
                            d_row = c.execute(
                                "SELECT * FROM v6_decisions WHERE run_id=? AND decision_ref=?",
                                (run, base_doc["final_decision"]["decision_ref"]),
                            ).fetchone()
                            for bogus_id in (
                                "metric_invented_3ep",
                                f"metric_invented#{rkey_a}",
                                f"{pub_b['artifact_ref']}#{rkey_a}",
                            ):
                                self.assertIsNone(
                                    eq.endpoint_reading(pub_a["artifact_ref"], bogus_id, a_entry["event_id"]),
                                    (layout, mode, bogus_id),
                                )
                                fake_adopted = json.loads(d_row["receipt_json"])
                                fake_adopted["endpoint_use"]["used_metric_refs"] = [bogus_id]
                                fake_adopted["endpoint_use"]["receipts"][bogus_id] = dict(
                                    fake_adopted["endpoint_use"]["receipts"][a_entry["metric_ref"]]
                                )
                                with self.assertRaises(ValueError, msg=(layout, mode, bogus_id)):
                                    research_report.decision_readings(c, run, d_row, fake_adopted)
                        finally:
                            c.close()

    def test_12_r16_signed_report_per_reading_and_per_finding_retraction_isolation(self):
        """R16 Over-Defense Rollback & Exact Dependency Attribution:
        1. Two-material (`2RE9`, `2O0O`), 6-reading (`coverage` x 3 masks each) real signed module report:
           - Normal retraction of Material A (`2RE9`): Material B's 3 independent readings MUST stay ELIGIBLE
             and remain in `formal_readings`; Material A's 3 readings MUST move to `withheld_readings` with
             `status='UNASSESSED', reason_code='SOURCE_RETRACTED'`; `cold_read_report` & `verify_export` PASS.
           - Multi-finding qualitative endorsement: finding citing A -> `INELIGIBLE / SOURCE_RETRACTED`;
             finding citing B -> `ELIGIBLE`.
           - One missing producer manifest (before retraction): 5 valid readings survive in `formal_readings`,
             only the 1 damaged reading moves to `withheld_readings` (`UNASSESSED / CLAIM_DEPENDENCIES_UNPROVEN`).
           - Direct raw parent A attached alongside job outputs: Material B's 3 readings STILL survive!
        2. Sole-source signed module report (`EndpointClose.measured`):
           - Normal retraction of its sole input material MUST retract both `ENDORSE_QUALITATIVE` and
             `source_endorsement(..., report_ref)['current'] == 'RETRACTED'` (never `ELIGIBLE` / `NOT_RETRACTED`)."""
        import time
        from acceptance.v621.test_verified_metrics import METHOD as _M12, SOURCE_METADATA as _SM12
        from acceptance.v622 import test_reports as report_fixture
        from acceptance.v622.test_close import CloseStudy, close_decision
        from acceptance.v623.test_close_metrics import EndpointClose
        from acceptance.v62a.interleavings_fixture import draft as _draft12
        from gx_core.p0 import report_view, research_report, v6_jobs, v6_native, v62_sources, v621_policy

        # --- Part 1: Two-material, 6-reading signed report (Retract A, Preserve B3; Missing 1 manifest, Preserve 5) ---
        ep_helper = EndpointClose()
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = {
            "research_effort": "deep", "research_modules": ["data_inventory@2"],
            "plugins": ["org.gx.protein@0.3.0"], "capabilities": [_M12],
            "initial_job_limit": 6, "module_policy": {"report_bytes": 512, "brief_bytes": 4096},
        }
        s = self.enterContext(CloseStudy(directory / "run", spec_updates=config))
        mat_a, mat_b = s.materials[:2]
        for ref, accession in zip((mat_a, mat_b), ("2RE9", "2O0O"), strict=True):
            acquisition = json.loads(_SM12.with_name(accession + ".json").read_bytes())
            v6_goal.record_observation(s.conn, s.run_id, ref, source="archive-" + accession, acquisition=acquisition)
        grant = s.open_args(
            "multi", inputs=[mat_a, mat_b], caps=[_M12],
            limits={"job_submissions": 6, "cpu_seconds": 220, "api_calls": 8, "worker_tasks": 8, "tokens": 8000},
        )
        module = s.call(s.lead, "gx_open_module", {**grant, "module_version": "2"}, "commission")
        actor = s.bind(module["task_id"])
        s.call(s.lead, v6_native.DECIDE, {"decision": _draft12()}, "wait")
        ops = [
            s.node(actor, f"input-{i}-{mask}", input_ref=ref, capability=_M12, parameters={"mask": mask})
            for i, ref in enumerate((mat_a, mat_b)) for mask in ("common_ca", "common_backbone", "ordered_backbone")
        ]
        s.call(actor, v6_native.DECIDE, {"decision": _draft12(*ops, watches=[{"event": "job_settled", "subject_ref": op["node"]} for op in ops])}, "measure")
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            v6_jobs.advance(s.conn, s.run_id)
            nodes = s.rows("SELECT node_id,job_id,result_ref,status FROM v6_nodes ORDER BY node_id")
            if all(n["status"] in v6_jobs.NODE_TERMINAL for n in nodes):
                break
            time.sleep(0.03)
        self.assertEqual([n["status"] for n in nodes], ["SUCCEEDED"] * 6, nodes)
        s.advance()
        actor = s.next_actor(module["scope"])
        assets = ArtifactService(s.conn)
        out_by_mat = {mat_a: [], mat_b: []}
        for n in nodes:
            adm = json.loads(s.conn.execute("SELECT admission_json FROM p0_execution_manifests WHERE job_id=?", (n["job_id"],)).fetchone()[0])
            in_refs = {p["artifact_ref"] for p in adm.get("inputs", ())}
            if mat_a in in_refs:
                out_by_mat[mat_a].append(n["result_ref"])
            elif mat_b in in_refs:
                out_by_mat[mat_b].append(n["result_ref"])
        self.assertEqual((len(out_by_mat[mat_a]), len(out_by_mat[mat_b])), (3, 3))
        out_a_set = set(out_by_mat[mat_a])
        out_b_set = set(out_by_mat[mat_b])

        all_outs = out_by_mat[mat_a] + out_by_mat[mat_b]
        for i, ref in enumerate(all_outs):
            ep_helper.read_page(s, actor, ref, 0, f"worker-page-{i}")
        submitted_2f = s.report(
            actor,
            out_by_mat[mat_a][0],
            key="two-findings-six-readings",
            findings=[
                {"text": "Material A backbone coverage summary.", "source_refs": [out_by_mat[mat_a][0]]},
                {"text": "Material B backbone coverage summary.", "source_refs": [out_by_mat[mat_b][0]]},
            ],
            artifact_refs=all_outs,
            metric_refs=[{"artifact_ref": r, "metric_id": "coverage"} for r in all_outs],
        )
        lead_actor, _, _ = report_fixture.ReportEvidence.delivered_report(self, s, submitted_2f)
        rep2_ref = submitted_2f["report_ref"]
        rep2_doc = assets.read_json(rep2_ref)
        self.assertEqual(len(rep2_doc["verified_metrics"]), 6)

        # Lead receives all 6 endpoints via the signed report and closes the run citing all 6
        p0 = ep_helper.read_page(s, lead_actor, rep2_ref, 0, "lead-rep2-p0")
        p1 = ep_helper.read_page(s, lead_actor, rep2_ref, p0["next_endpoint_offset"], "lead-rep2-p1")
        cited_keys = [f"{rep2_ref}#{r['key']}" for r in (*p0["endpoint_rows"], *p1["endpoint_rows"])]
        self.assertEqual(len(cited_keys), 6)
        dec = close_decision([rep2_ref])
        dec["metric_refs"] = cited_keys
        dec.update(rationale="Retain all six coverage readings across two materials.")
        s.call(lead_actor, v6_native.DECIDE, {"decision": dec}, "close-six")
        s.advance()
        def _export_copy(conn_obj, tag: str) -> dict:
            exp_dir = directory / f"exp_{tag}"
            exp_dir.mkdir(parents=True, exist_ok=True)
            if not (exp_dir / "artifacts").exists():
                (exp_dir / "artifacts").symlink_to(s.state / "artifacts")
            return research_report.export(conn_obj, s.run_id, exp_dir, {})

        base_paths = _export_copy(s.conn, "base_6")
        base_res = json.loads(Path(base_paths["result"]).read_bytes())
        self.assertEqual(len(base_res["formal_readings"]), 6)
        bv, _ = report_view.cold_read_report(Path(base_paths["result"]))
        report_view.verify_export(bv, Path(base_paths["result"]), Path(base_paths["report"]))

        # Sub-case 1A: Missing manifest on ONE of Material A's 3 jobs -> 5 valid readings survive, 1 withheld!
        c_miss = store.open_store(s.state / "gx_miss_1.db")
        try:
            s.conn.backup(c_miss)
            job_a0 = next(n["job_id"] for n in nodes if n["result_ref"] == out_by_mat[mat_a][0])
            c_miss.execute("DELETE FROM p0_execution_manifests WHERE job_id=?", (job_a0,))
            c_miss.commit()
            miss_paths = _export_copy(c_miss, "miss_1")
            miss_res = json.loads(Path(miss_paths["result"]).read_bytes())
            self.assertEqual(len(miss_res["formal_readings"]), 5)
            miss_wh = miss_res["final_decision"].get("withheld_readings", [])
            self.assertEqual(len(miss_wh), 1)
            self.assertEqual((miss_wh[0]["status"], miss_wh[0]["reason_code"]), ("UNASSESSED", "CLAIM_DEPENDENCIES_UNPROVEN"))
            mv, _ = report_view.cold_read_report(Path(miss_paths["result"]))
            report_view.verify_export(mv, Path(miss_paths["result"]), Path(miss_paths["report"]))
        finally:
            c_miss.close()

        # Sub-case 1B: Normal retraction of Material A (`2RE9`) -> A's 3 readings withheld, B's 3 readings preserved!
        raw_a = assets.read_bytes(mat_a)
        sid_a = v62_sources.persist_index(
            s.conn, s.run_id, mat_a, assets.describe(mat_a)["sha256"], "mat_a.cif",
            "text", len(raw_a), {}, v62_sources.document_index(raw_a, "text"),
        )
        with store.transaction(s.conn):
            store.transition(s.conn, machine="source", subject_id=sid_a, to_state="RETRACTED", actor="auditor")

        ret_paths = _export_copy(s.conn, "ret_a")
        ret_res = json.loads(Path(ret_paths["result"]).read_bytes())
        ret_formal = ret_res["formal_readings"]
        ret_wh = ret_res["final_decision"].get("withheld_readings", [])
        self.assertEqual(len(ret_formal), 3, ret_formal)
        self.assertEqual(len(ret_wh), 3, ret_wh)
        by_mref = {m["metric_ref"]: m["artifact_ref"] for m in rep2_doc["verified_metrics"]}
        self.assertEqual({by_mref[r["metric_ref"]] for r in ret_formal}, out_b_set)
        self.assertEqual({by_mref[w["metric_ref"]] for w in ret_wh}, out_a_set)
        self.assertTrue(all((w["status"], w["reason_code"]) == ("UNASSESSED", "SOURCE_RETRACTED") for w in ret_wh))
        rv, _ = report_view.cold_read_report(Path(ret_paths["result"]))
        report_view.verify_export(rv, Path(ret_paths["result"]), Path(ret_paths["report"]))

        # Qualitative per-finding isolation: whole report & Finding A -> INELIGIBLE/SOURCE_RETRACTED; Finding B -> ELIGIBLE!
        eq_ret = v62_sources.EvidenceQuery.current(s.conn, s.run_id, "LEAD")
        q_whole = eq_ret.assess(rep2_ref, "ENDORSE_QUALITATIVE")
        self.assertEqual((q_whole.status, q_whole.reason_code), ("INELIGIBLE", "SOURCE_RETRACTED"))
        q_fa = eq_ret.assess(rep2_ref, "ENDORSE_QUALITATIVE", finding_refs=[out_by_mat[mat_a][0]])
        self.assertEqual((q_fa.status, q_fa.reason_code), ("INELIGIBLE", "SOURCE_RETRACTED"))
        q_fb = eq_ret.assess(rep2_ref, "ENDORSE_QUALITATIVE", finding_refs=[out_by_mat[mat_b][0]])
        self.assertEqual(q_fb.status, "ELIGIBLE", q_fb)
        # Per-row custody with explicit original_measurement_ref keeps B ELIGIBLE & retracts A!
        self.assertEqual(
            eq_ret.assess_scientific_row_custody(rep2_ref, {"original_measurement_ref": out_by_mat[mat_b][0], "metric_id": "coverage"}).status,
            "ELIGIBLE",
        )
        self.assertEqual(
            eq_ret.assess_scientific_row_custody(rep2_ref, {"original_measurement_ref": out_by_mat[mat_a][0], "metric_id": "coverage"}).status,
            "INELIGIBLE",
        )

        # Sub-case 1C: Even if raw retracted Material A is directly listed in report_ref's parents, B's 3 readings survive!
        c_dir = store.open_store(s.state / "gx_direct_raw_a.db")
        try:
            s.conn.backup(c_dir)
            ev_row = c_dir.execute(
                "SELECT event_id, payload_json FROM events WHERE run_id=? AND subject_id=? AND kind='artifact.published' LIMIT 1",
                (s.run_id, rep2_ref),
            ).fetchone()
            ev_pay = json.loads(ev_row["payload_json"])
            if mat_a not in ev_pay["evidence_origin"]["parents"]:
                ev_pay["evidence_origin"]["parents"].append(mat_a)
            c_dir.execute("UPDATE events SET payload_json=? WHERE event_id=?", (json.dumps(ev_pay), ev_row["event_id"]))
            c_dir.commit()
            dir_paths = _export_copy(c_dir, "direct_raw_a")
            dir_res = json.loads(Path(dir_paths["result"]).read_bytes())
            self.assertEqual(len(dir_res["formal_readings"]), 3)
            self.assertEqual({by_mref[r["metric_ref"]] for r in dir_res["formal_readings"]}, out_b_set)
            self.assertEqual(len(dir_res["final_decision"].get("withheld_readings", [])), 3)
            dv, _ = report_view.cold_read_report(Path(dir_paths["result"]))
            report_view.verify_export(dv, Path(dir_paths["result"]), Path(dir_paths["report"]))
        finally:
            c_dir.close()

        # --- Part 2: Sole-source signed report (`EndpointClose.measured`) -> normal retraction retracts conclusion! ---
        with tempfile.TemporaryDirectory() as solo_td:
            solo_dir = Path(solo_td)
            with patch("acceptance.v622.test_reports.Scenario", CloseStudy):
                s_solo, assets_solo, _, _, out_solo, worker_solo = report_fixture.ReportEvidence.measured_output(
                    self, solo_dir, module_policy={"report_bytes": 512, "brief_bytes": 4096},
                )
            solo_mat = s_solo.materials[0]
            solo_sub = s_solo.report(
                worker_solo,
                out_solo,
                key="solo-conclusion",
                findings=[{"text": "Deposited backbone coverage measured.", "source_refs": [out_solo]}],
                metric_refs=[{"artifact_ref": out_solo, "metric_id": "coverage"}],
            )
            lead_solo, _, _ = report_fixture.ReportEvidence.delivered_report(self, s_solo, solo_sub)
            solo_rep = solo_sub["report_ref"]
            # Before retraction: report conclusion is ELIGIBLE / NOT_RETRACTED
            eq_pre = v62_sources.EvidenceQuery.current(s_solo.conn, s_solo.run_id, "LEAD")
            self.assertEqual(eq_pre.assess(solo_rep, "ENDORSE_QUALITATIVE").status, "ELIGIBLE")
            close_seq = v62_sources.head_seq(s_solo.conn)
            # Retract sole input material -> report conclusion MUST flip to INELIGIBLE / SOURCE_RETRACTED!
            raw_solo = assets_solo.read_bytes(solo_mat)
            sid_solo = v62_sources.persist_index(
                s_solo.conn, s_solo.run_id, solo_mat, assets_solo.describe(solo_mat)["sha256"], "solo.cif",
                "text", len(raw_solo), {}, v62_sources.document_index(raw_solo, "text"),
            )
            with store.transaction(s_solo.conn):
                store.transition(s_solo.conn, machine="source", subject_id=sid_solo, to_state="RETRACTED", actor="auditor")
            eq_post = v62_sources.EvidenceQuery.current(s_solo.conn, s_solo.run_id, "LEAD")
            q_solo = eq_post.assess(solo_rep, "ENDORSE_QUALITATIVE")
            self.assertEqual((q_solo.status, q_solo.reason_code), ("INELIGIBLE", "SOURCE_RETRACTED"))
            q_solo_f = eq_post.assess(solo_rep, "ENDORSE_QUALITATIVE", finding_refs=[out_solo])
            self.assertEqual((q_solo_f.status, q_solo_f.reason_code), ("INELIGIBLE", "SOURCE_RETRACTED"))
            end_solo = v62_sources.source_endorsement(s_solo.conn, s_solo.run_id, close_seq, solo_rep)
            self.assertEqual(end_solo["current"], "RETRACTED")

    def test_13_batch21_live_bio_root_cause_fixes(self):
        """Regression suite for GXStep47 Batch 2.1 live-biology fixes:
        (1) gx_fetch HTTP 404/429/500, timeout, and unavailable Clash proxy map to recoverable
            UpstreamError / ProxyUnavailable via Roots._callback without crashing sibling roots;
        (2) Unified non-blind workspace authority across modules, direct native children, and
            shared scientific artifact reads (excluding sci_verification_receipt & pi_private_branch);
        (3) Successor inherits frozen workspace_api=1 (explicit and feature_flags);
        (4) OAuth brain mode defaults omitted budget_profile to oauth_research without breaking replay;
        (5) Report attribution distinguishes plugin job outputs from direct workstation scripts;
        (6) Catalog entry_action projects gx_run_step directly and ranks runnable methods ahead of reference_only.
        """
        from gx_core.errors import ProxyUnavailable, UpstreamError
        from gx_core.p0 import catalog_index, research, research_page, successor

        # --- (1) gx_fetch network errors -> UpstreamError / ProxyUnavailable (recoverable!) ---
        class _ErrHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # noqa: A002
                return

            def do_GET(self):
                from urllib.parse import urlsplit
                path = urlsplit(self.path).path if self.path.startswith(("http://", "https://")) else self.path
                if path == "/404":
                    self.send_response(404)
                    self.end_headers()
                    return
                if path == "/429":
                    self.send_response(429)
                    self.end_headers()
                    return
                if path == "/500":
                    self.send_response(500)
                    self.end_headers()
                    return
                if path == "/slow":
                    import time as _t
                    _t.sleep(0.35)
                    self.send_response(200)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(b"ok")

        with tempfile.TemporaryDirectory() as td:
            conn = self._open_db(Path(td))
            try:
                rid = self._start_workspace_run(conn, run_key="b21-fetch-1")
                ws_root = Path(td) / "ws_fetch"
                ws_root.mkdir()
                with socketserver.TCPServer(("127.0.0.1", 0), _ErrHandler) as srv:
                    port = srv.server_address[1]
                    t = threading.Thread(target=srv.serve_forever, daemon=True)
                    t.start()
                    try:
                        proxy_url = f"http://127.0.0.1:{port}"
                        fake_proxy = {"HTTP_PROXY": proxy_url, "HTTPS_PROXY": proxy_url}
                        with patch.object(profiles, "clash_env", return_value=fake_proxy):
                            for code in (404, 429, 500):
                                with self.assertRaises(UpstreamError) as cm:
                                    workstation.fetch_url(
                                        conn, rid, f"http://example.invalid/{code}?token=secret123",
                                        root_dir=ws_root, wrap_network_errors=True,
                                    )
                                self.assertEqual(cm.exception.code, "UPSTREAM_ERROR")
                                self.assertEqual(cm.exception.details.get("status_code"), code)
                                self.assertNotIn("secret123", cm.exception.details.get("url", ""))
                            # Timeout -> UpstreamError(fetch_timeout)
                            with self.assertRaises(UpstreamError) as tcm:
                                workstation.fetch_url(
                                    conn, rid, "http://example.invalid/slow",
                                    root_dir=ws_root, timeout_s=0.05, wrap_network_errors=True,
                                )
                            self.assertEqual(tcm.exception.details.get("reason"), "fetch_timeout")
                        # Proxy unavailable -> ProxyUnavailable
                        with patch.object(profiles, "clash_env", side_effect=ConnectionError("Clash down")):
                            with self.assertRaises(ProxyUnavailable) as pcm:
                                workstation.fetch_url(
                                    conn, rid, "http://example.invalid/ok",
                                    root_dir=ws_root, wrap_network_errors=True,
                                )
                            self.assertEqual(pcm.exception.code, "PROXY_UNAVAILABLE")
                        # Confirm zero fake fetched_material artifacts were published on failed fetches!
                        cnt = conn.execute("SELECT count(*) FROM artifacts WHERE run_id=? AND kind='fetched_material'", (rid,)).fetchone()[0]
                        self.assertEqual(cnt, 0)
                    finally:
                        srv.shutdown()

                # --- (2) Unified shared scientific visibility excludes sci_verification_receipt & pi_private_branch ---
                svc = ArtifactService(conn)
                pub_art = svc.publish_bytes(
                    namespace=f"{rid}/data", rel_path="shared.csv", kind="csv_table",
                    media_type="text/csv", data=b"x,y\n1,2\n", run_id=rid, actor="lead", origin="BACKEND",
                )
                rcpt_art = svc.publish_bytes(
                    namespace=f"{rid}/ver", rel_path="receipt.json", kind="sci_verification_receipt",
                    media_type="application/json", data=b'{"schema":"gx.sci_verification_receipt/1"}',
                    run_id=rid, actor="verifier", origin="BACKEND",
                )
                priv_art = svc.publish_bytes(
                    namespace=f"{rid}/priv", rel_path="secret.csv", kind="csv_table",
                    media_type="text/csv", data=b"k,v\n1,9\n", run_id=rid, actor="lead", origin="BACKEND",
                    provenance={"pi_private_branch": "branch_secret"},
                )
                objs = {o["artifact_ref"] for o in workspace_objects.shared_run_objects(conn, rid)}
                self.assertIn(pub_art.artifact_ref, objs)
                self.assertNotIn(rcpt_art.artifact_ref, objs)
                self.assertNotIn(priv_art.artifact_ref, objs)

                rid2 = self._start_workspace_run(conn, run_key="b21-fetch-2")
                self.assertIsNotNone(workspace_objects.is_shareable_scientific_artifact(conn, rid2, pub_art.artifact_ref))
                self.assertIsNone(workspace_objects.is_shareable_scientific_artifact(conn, rid2, rcpt_art.artifact_ref))
                self.assertIsNone(workspace_objects.is_shareable_scientific_artifact(conn, rid2, priv_art.artifact_ref))
                with self.assertRaises(ScopeDenied):
                    workspace_objects.import_cross_run_ref(conn, rid2, src_run_id=rid, src_ref=priv_art.artifact_ref, actor="lead")
                with self.assertRaises(ScopeDenied):
                    workspace_objects.import_cross_run_ref(conn, rid2, src_run_id=rid, src_ref=rcpt_art.artifact_ref, actor="lead")
                # Same-run resolve_ref_or_path enforces the exact same visibility boundary across ALL 3 spellings
                # (bare ref, <run_id>:<ref>, and runs/<run_id>/objects/<ref>/file), including blind & authorized_refs!
                (ws_root / "runs" / rid / "objects" / pub_art.artifact_ref).mkdir(parents=True, exist_ok=True)
                (ws_root / "runs" / rid / "objects" / pub_art.artifact_ref / "shared.csv").write_text("x,y\n1,2\n", encoding="utf-8")
                (ws_root / "runs" / rid / "objects" / rcpt_art.artifact_ref).mkdir(parents=True, exist_ok=True)
                (ws_root / "runs" / rid / "objects" / rcpt_art.artifact_ref / "receipt.json").write_text("{}", encoding="utf-8")
                (ws_root / "runs" / rid / "objects" / priv_art.artifact_ref).mkdir(parents=True, exist_ok=True)
                (ws_root / "runs" / rid / "objects" / priv_art.artifact_ref / "secret.csv").write_text("k,v\n1,9\n", encoding="utf-8")
                for spelling in (
                    pub_art.artifact_ref,
                    f"{rid}:{pub_art.artifact_ref}",
                    f"runs/{rid}/objects/{pub_art.artifact_ref}/shared.csv",
                ):
                    resolved_pub, _ = workspace_objects.resolve_ref_or_path(
                        conn, rid, spelling, actor="lead", root_dir=ws_root,
                    )
                    self.assertEqual(resolved_pub, pub_art.artifact_ref)
                for bad_art, fname in ((rcpt_art, "receipt.json"), (priv_art, "secret.csv")):
                    for spelling in (
                        bad_art.artifact_ref,
                        f"{rid}:{bad_art.artifact_ref}",
                        f"runs/{rid}/objects/{bad_art.artifact_ref}/{fname}",
                    ):
                        with self.assertRaises(ScopeDenied):
                            workspace_objects.resolve_ref_or_path(
                                conn, rid, spelling, actor="lead", root_dir=ws_root,
                            )
                        # Foreign private artifact & receipt MUST stay denied even in authorized_refs or blind_refs!
                        with self.assertRaises(ScopeDenied):
                            workspace_objects.resolve_ref_or_path(
                                conn, rid, spelling, actor="lead", root_dir=ws_root,
                                authorized_refs=(bad_art.artifact_ref,),
                            )
                        with self.assertRaises(ScopeDenied):
                            workspace_objects.resolve_ref_or_path(
                                conn, rid, spelling, actor="lead", root_dir=ws_root,
                                blind=True, blind_refs=(bad_art.artifact_ref,),
                            )
                with self.assertRaises(ScopeDenied):
                    workspace_objects.import_cross_run_ref(conn, rid, src_run_id=rid, src_ref=priv_art.artifact_ref, actor="lead")
                with self.assertRaises(ScopeDenied):
                    workspace_objects.import_cross_run_ref(conn, rid, src_run_id=rid, src_ref=rcpt_art.artifact_ref, actor="lead")
                # Own private branch can resolve its own private artifact across all 3 spellings; foreign branch cannot
                for spelling in (
                    priv_art.artifact_ref,
                    f"{rid}:{priv_art.artifact_ref}",
                    f"runs/{rid}/objects/{priv_art.artifact_ref}/secret.csv",
                ):
                    resolved_own_priv, _ = workspace_objects.resolve_ref_or_path(
                        conn, rid, spelling, actor="lead", root_dir=ws_root, allowed_private_branch="branch_secret",
                    )
                    self.assertEqual(resolved_own_priv, priv_art.artifact_ref)
                    with self.assertRaises(ScopeDenied):
                        workspace_objects.resolve_ref_or_path(
                            conn, rid, spelling, actor="lead", root_dir=ws_root, allowed_private_branch="other_branch",
                        )
                # Blind seat tools exclude gx_fetch; ordinary seat includes gx_fetch
                self.assertEqual(
                    workspace_objects.workspace_tools_for_seat(conn, rid, scope="module:m1", packet={"module_id": "investigation", "module": {"communication": "shared"}}),
                    ("gx_exec", "gx_run_step", "gx_fetch"),
                )
                self.assertEqual(
                    workspace_objects.workspace_tools_for_seat(conn, rid, scope="module:m2", packet={"module_id": "investigation", "module": {"communication": "isolated"}}),
                    ("gx_exec", "gx_run_step"),
                )
                self.assertEqual(
                    workspace_objects.workspace_tools_for_seat(conn, rid, scope="module:m3", packet={"module_id": "investigation", "module": {"open_key": "recipe-holdout-1"}}),
                    ("gx_exec", "gx_run_step"),
                )
                # Native callback registry: research_closeout.LINK MUST stay bound to v6_native.call!
                import inspect as _inspect
                from gx_core.p0 import research_closeout as _rc, seat_routing as _sr, v6_jobs as _v6j
                self.assertIs(v6_native.callback_for(_rc.LINK), v6_native.call)
                _inspect.signature(v6_native.callback_for(_rc.LINK)).bind(object(), {})
                # Persisted seat_category='evidence_audit' with communication='shared' MUST remain blind!
                with store.transaction(conn):
                    _sr.persist_scope_seat(conn, rid, "module:m_audit_shared", {
                        "pool_id": "default", "model_provider": "openai", "model": "gpt-5",
                        "reasoning_effort": "high", "seat_category": "evidence_audit", "role": "audit",
                    })
                self.assertTrue(
                    workspace_objects.is_blind_seat(
                        conn=conn, run_id=rid, scope="module:m_audit_shared",
                        packet={"module_id": "investigation", "module": {"communication": "shared"}},
                    )
                )
                self.assertEqual(
                    workspace_objects.workspace_tools_for_seat(
                        conn, rid, scope="module:m_audit_shared",
                        packet={"module_id": "investigation", "module": {"communication": "shared"}},
                    ),
                    ("gx_exec", "gx_run_step"),
                )

                # --- (3) Successor inherits frozen workspace_api=1 (direct & feature_flags) ---
                rid_ff = self._start_workspace_run(conn, run_key="b21-ff-wapi", workspace_api=0)
                # Simulate feature_flags.workspace_api=1 frozen in inputs
                inp_row = conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (rid_ff,)).fetchone()
                inp_doc = json.loads(inp_row["inputs_json"])
                inp_doc["inputs"]["workspace_api"] = 1
                conn.execute("UPDATE runs SET inputs_json=? WHERE run_id=?", (json.dumps(inp_doc), rid_ff))
                conn.commit()
                from gx_core.p0 import research_report
                fake_close_dec = {"decision_ref": "gxa_close", "reason": "done", "rationale": "ok", "used_endpoints": [], "rendered": {"reason": "done"}}
                for parent_rid in (rid, rid_ff):
                    parent_row = conn.execute("SELECT * FROM runs WHERE run_id=?", (parent_rid,)).fetchone()
                    with patch.object(research_report, "closing_decision", return_value=fake_close_dec):
                        succ_spec = successor._spec(conn, Path(td) / "state", parent_row, {"goal_version": 1, "closed_event": 1, "decision_ref": "gxa_close"}, "m-succ", "Follow up", {})
                    self.assertEqual(succ_spec.get("workspace_api"), 1)

                # --- (4) Active brain modes (oauth/kimi/mode-a & model_profile) default budget_profile without mutating p0_spec ---
                with tempfile.TemporaryDirectory() as td_o1, tempfile.TemporaryDirectory() as td_o2, \
                        tempfile.TemporaryDirectory() as td_m1:
                    conn_o1 = self._open_db(Path(td_o1))
                    conn_o2 = self._open_db(Path(td_o2))
                    conn_m1 = self._open_db(Path(td_m1))
                    try:
                        with profiles.selection_scope(brain_mode="oauth"):
                            rid_oauth = self._start_workspace_run(conn_o1, run_key="b21-oauth-def", project="proj-oauth-def")
                            row_o = conn_o1.execute("SELECT * FROM runs WHERE run_id=?", (rid_oauth,)).fetchone()
                            inp_o = json.loads(row_o["inputs_json"])["inputs"]
                            self.assertEqual(inp_o.get("budget_profile"), "oauth_research")
                            self.assertNotIn("budget_profile", inp_o["p0_spec"])
                            self.assertGreater(json.loads(row_o["budget_json"])["tokens"], 1_000_000_000)
                            # Successor inherits effective frozen budget_profile="oauth_research"
                            with patch.object(research_report, "closing_decision", return_value=fake_close_dec):
                                succ_o = successor._spec(conn_o1, Path(td_o1) / "state", row_o, {"goal_version": 1, "closed_event": 1, "decision_ref": "gxa_close"}, "m-succ-o", "Follow up", {})
                            self.assertEqual(succ_o.get("budget_profile"), "oauth_research")
                            # Explicit p0 still honored
                            spec_exp = {
                                "project": "proj-oauth-exp", "mode": "goal", "objective": "Explicit p0",
                                "budget_profile": "p0", "workspace": {"objective_scope": "run"},
                            }
                            snap_exp = v6_goal.start(conn_o2, spec_exp, run_key="b21-oauth-exp", current=None)
                            row_exp = conn_o2.execute("SELECT inputs_json FROM runs WHERE run_id=?", (snap_exp["run_id"],)).fetchone()
                            self.assertEqual(json.loads(row_exp["inputs_json"])["inputs"]["p0_spec"].get("budget_profile"), "p0")
                            self.assertEqual(json.loads(row_exp["inputs_json"])["inputs"].get("budget_profile"), "p0")
                        # Kimi/mode-a explicit medium -> oauth_research; deep -> oauth_deep_large;
                        # model_profile replay survives profile deletion (P1) and reads profile only once (P2).
                        kimi_env = {"KIMI_API_KEY": "sk-test-key-00000000000000000000"}
                        with patch.dict(os.environ, kimi_env):
                            for mode_idx, bm in enumerate(("kimi", "mode-a")):
                                with tempfile.TemporaryDirectory() as td_bm1, tempfile.TemporaryDirectory() as td_bm2:
                                    c_bm1 = self._open_db(Path(td_bm1))
                                    c_bm2 = self._open_db(Path(td_bm2))
                                    try:
                                        with profiles.selection_scope(brain_mode=bm, state_dir=Path(td_bm1)):
                                            spec_med = {
                                                "project": f"proj-{bm}-med", "mode": "goal", "objective": f"Medium {bm} run",
                                                "research_effort": "medium", "workspace_api": 1, "workspace": {"objective_scope": "run"},
                                            }
                                            snap_m = v6_goal.start(c_bm1, spec_med, run_key=f"b21-{bm}-med", current=None)
                                            row_m = c_bm1.execute("SELECT * FROM runs WHERE run_id=?", (snap_m["run_id"],)).fetchone()
                                            inp_m = json.loads(row_m["inputs_json"])["inputs"]
                                            self.assertEqual(inp_m.get("budget_profile"), "oauth_research")
                                            self.assertNotIn("budget_profile", inp_m["p0_spec"])
                                            self.assertGreater(json.loads(row_m["budget_json"])["tokens"], 1_000_000_000)

                                            spec_deep = {
                                                "project": f"proj-{bm}-deep", "mode": "goal", "objective": f"Deep {bm} run",
                                                "research_effort": "deep", "workspace_api": 1, "workspace": {"objective_scope": "run"},
                                            }
                                            snap_d = v6_goal.start(c_bm2, spec_deep, run_key=f"b21-{bm}-deep", current=None)
                                            row_d = c_bm2.execute("SELECT * FROM runs WHERE run_id=?", (snap_d["run_id"],)).fetchone()
                                            inp_d = json.loads(row_d["inputs_json"])["inputs"]
                                            self.assertEqual(inp_d.get("budget_profile"), "oauth_deep_large")
                                            self.assertNotIn("budget_profile", inp_d["p0_spec"])
                                            self.assertGreater(json.loads(row_d["budget_json"])["tokens"], 1_000_000_000)
                                            self.assertGreaterEqual(json.loads(row_d["budget_json"])["gpu_jobs"], 128)
                                    finally:
                                        c_bm1.close()
                                        c_bm2.close()
                            # P1 + P2: single read_overrides() per admission & saved-run replay after deleting profile file
                            kimi_src = Path(__file__).resolve().parents[1] / "config" / "profiles" / "kimi-full.json"
                            tmp_prof = Path(td_m1) / "ephemeral_kimi_profile.json"
                            tmp_prof.write_text(kimi_src.read_text(encoding="utf-8"), encoding="utf-8")
                            orig_read = profiles.read_overrides
                            read_calls = []

                            def _counting_read():
                                read_calls.append(1)
                                return orig_read()

                            with patch.object(profiles, "read_overrides", side_effect=_counting_read):
                                with profiles.selection_scope(model_profile=str(tmp_prof), state_dir=Path(td_m1), inherit=False):
                                    spec_mp = {
                                        "project": "proj-mp-kimi", "mode": "goal", "objective": "Model profile replay test",
                                        "research_effort": "deep", "workspace_api": 1, "workspace": {"objective_scope": "run"},
                                    }
                                    snap_mp = v6_goal.start(conn_m1, spec_mp, run_key="b21-mp-kimi", current=None)
                                    self.assertEqual(len(read_calls), 1, "Admission must read model_profile exactly once (no host/budget TOCTOU)")
                                    row_mp = conn_m1.execute("SELECT * FROM runs WHERE run_id=?", (snap_mp["run_id"],)).fetchone()
                                    self.assertEqual(json.loads(row_mp["inputs_json"])["inputs"].get("budget_profile"), "oauth_deep_large")
                                    self.assertEqual(json.loads(row_mp["agent_policy_json"]).get("p0_brain_mode"), "kimi")
                                    # Delete profile file and replay start with saved current row -> must succeed without re-reading profile
                                    tmp_prof.unlink()
                                    snap_replay = v6_goal.start(conn_m1, spec_mp, run_key="b21-mp-kimi", current=row_mp)
                                    self.assertEqual(snap_replay["run_id"], snap_mp["run_id"])
                                    self.assertEqual(len(read_calls), 1, "Replaying saved start must not re-read deleted model_profile")
                    finally:
                        for c in (conn_o1, conn_o2, conn_m1):
                            c.close()
                # Replay: omitted matches omitted; explicit oauth_research against legacy spec lacking budget_profile MUST reject!
                self.assertTrue(research._same_goal({"objective": "Q", "project": "p"}, {"objective": "Q", "project": "p"}))
                self.assertFalse(research._same_goal({"objective": "Q", "project": "p"}, {"objective": "Q", "project": "p", "budget_profile": "oauth_research"}))
                self.assertFalse(research._same_goal({"objective": "Q", "project": "p"}, {"objective": "Q", "project": "p", "budget_profile": "tiny"}))

                # --- (5) Report attribution distinguishes plugin job output vs direct workstation script ---
                from gx_core.p0 import report_view
                fake_doc = {
                    "run_id": rid,
                    "goal": "G",
                    "goal_status": "CLOSED",
                    "closure": {"committed_event": 9, "closed_event": 10, "decision_ref": "gxa_dec1"},
                    "final_decision": {
                        "decision_ref": "gxa_dec1",
                        "reason": "Done",
                        "rationale": "Done",
                        "source_retraction_review": [
                            {"source_ref": "gxa_job1", "at_close": "RECORDED_WORKSTATION_EXEC", "current": "RECORDED_WORKSTATION_EXEC", "producer_origin": "job_output"},
                            {"source_ref": "gxa_ws1", "at_close": "RECORDED_WORKSTATION_EXEC", "current": "RECORDED_WORKSTATION_EXEC"},
                        ],
                    },
                    "execution_summary": {"status": "no_jobs", "jobs_executed": 0, "jobs_succeeded": 0, "jobs_failed": 0},
                    "jobs": [],
                    "materials": [],
                    "deliveries": [],
                    "hypotheses": [],
                    "routes": {},
                    "post_read_actions": [],
                    "comparison_plans": [],
                    "exploratory_claims": [],
                    "predictions": [],
                    "substantive_counterevidence": [],
                    "rejected_decisions": [],
                    "evidence_support": {"support_class": "no_jobs"},
                    "formal_readings": [],
                    "report_view": {
                        "schema_version": "gx.report_view/1",
                        "scope_id": rid,
                        "as_of_seq": 10,
                        "rule_version": "gx.evidence/6.2.4",
                        "recipient_seat": "LEAD",
                        "interpretation": {"author": "Lead", "decision_ref": "gxa_dec1", "conclusion": "Done", "rationale": "Done", "limitations": []},
                        "references": [],
                        "claims": [],
                        "metrics": [],
                        "measurements": [],
                        "formal_summary": "",
                        "inventory_summary": "",
                        "material_counts": {},
                    },
                }
                rendered = research_page.page(report_view.ReportView.from_document(fake_doc))
                self.assertIn("gxa_job1 · Plugin Job output (upstream workstation input unverified)", rendered)
                self.assertIn("gxa_ws1 · Recorded workstation output (unverified script)", rendered)

                # --- (6) Catalog entry_action projects gx_run_step directly ---
                sample_method = {
                    "reference": "deposited-backbone-qc@1",
                    "kind": "method",
                    "status": "selectable",
                    "plugin_category": "method_model",
                    "installation_status": "installed",
                }
                act_ws = catalog_index._project_entry_action(
                    sample_method, "module:m1",
                    available_tools=frozenset({"gx_run_step", "gx_decide_revision", "gx_select_capability"}),
                    modern=True,
                )
                self.assertTrue(act_ws["callable"])
                self.assertEqual(act_ws["entry_tool"], "gx_run_step")
                self.assertEqual(act_ws["action"], "execute")
                self.assertEqual(act_ws["alternate_entry_tool"], "gx_decide_revision")
                # Without gx_run_step (workspace_api=0), legacy select_then_execute behavior is unchanged!
                act_leg = catalog_index._project_entry_action(
                    sample_method, "module:m1",
                    available_tools=frozenset({"gx_decide_revision", "gx_select_capability"}),
                    modern=True,
                )
                self.assertEqual(act_leg["entry_tool"], "gx_decide_revision")
                self.assertEqual(act_leg["action"], "select_then_execute")
            finally:
                conn.close()

    def test_14_batch21_roots_callback_fetch_error_and_native_child_workspace(self):
        """End-to-end Roots._callback tests for Batch 2.1:
        (a) gx_fetch HTTP 404 returns success=False with UPSTREAM_ERROR + status_code=404 (never crashes callback);
        (b) Direct native_child executes gx_exec via Roots._callback under parent FK, replays idempotently,
            and two children reusing the same call_id do not collide;
        (c) Non-blind root & child read shared cross-run scientific artifact via gx_read_artifact while
            proof-only sci_verification_receipt and pi_private_branch remain denied;
        (d) Opened module brief in workspace_api=1 carries workspace_api=1 and gx_exec/gx_fetch/gx_run_step.
        """
        from gx_core.p0 import roots as p0_roots, v62_modules

        class _404Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # noqa: A002
                return

            def do_GET(self):
                self.send_response(404)
                self.end_headers()

        class _Frame:
            def __init__(self, msg):
                self.message = msg

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            conn = self._open_db(tmp)
            try:
                rid1 = self._start_workspace_run(conn, run_key="b21-e2e-r1", project="proj-b21-e2e")
                svc = ArtifactService(conn)
                r1_pub = svc.publish_bytes(
                    namespace=f"{rid1}/data", rel_path="prior_result.json", kind="json_report",
                    media_type="application/json", data=b'{"metric":42,"source":"run1"}',
                    run_id=rid1, actor="lead", origin="BACKEND",
                )
                r1_priv = svc.publish_bytes(
                    namespace=f"{rid1}/priv", rel_path="priv.json", kind="json_report",
                    media_type="application/json", data=b'{"secret":1}',
                    run_id=rid1, actor="lead", origin="BACKEND",
                    provenance={"pi_private_branch": "secret_branch"},
                )
                r1_rcpt = svc.publish_bytes(
                    namespace=f"{rid1}/ver", rel_path="sci-receipt.json", kind="sci_verification_receipt",
                    media_type="application/json", data=b'{"schema":"gx.sci_verification_receipt/1"}',
                    run_id=rid1, actor="verifier", origin="BACKEND",
                )

                rid2 = self._start_workspace_run(conn, run_key="b21-e2e-r2", project="proj-b21-e2e")
                rt = p0_roots.Roots(conn, run_id=rid2, cwd=tmp / "state")
                task = conn.execute("SELECT task_id FROM tasks WHERE run_id=? LIMIT 1", (rid2,)).fetchone()
                row = rt._claim(task["task_id"])
                parent_tid = "thr-parent-b21"
                parent_turn = "turn-parent-1"
                conn.execute(
                    "UPDATE p0_roots SET thread_id=?, state='bound' WHERE root_key=?",
                    (parent_tid, row["root_key"]),
                )
                conn.execute(
                    "UPDATE leases SET principal=? WHERE lease_id=?",
                    (parent_tid, row["lease_id"]),
                )
                conn.commit()
                rt.active_turns[parent_tid] = parent_turn

                # (a) gx_fetch HTTP 404 through Roots._callback -> success=False, UPSTREAM_ERROR, status_code=404!
                with socketserver.TCPServer(("127.0.0.1", 0), _404Handler) as srv:
                    port = srv.server_address[1]
                    t = threading.Thread(target=srv.serve_forever, daemon=True)
                    t.start()
                    try:
                        proxy_url = f"http://127.0.0.1:{port}"
                        with patch.object(profiles, "clash_env", return_value={"HTTP_PROXY": proxy_url, "HTTPS_PROXY": proxy_url}):
                            resp = rt._callback(_Frame({
                                "id": 1,
                                "method": "item/tool/call",
                                "params": {
                                    "threadId": parent_tid,
                                    "turnId": parent_turn,
                                    "callId": "call-fetch-404",
                                    "tool": "gx_fetch",
                                    "arguments": {"url": "http://example.invalid/missing.cif?api_key=leakme"},
                                },
                            }))
                        self.assertFalse(resp["success"])
                        body = json.loads(resp["contentItems"][0]["text"])
                        self.assertEqual(body["code"], "UPSTREAM_ERROR", body)
                        self.assertEqual(body["status_code"], 404)
                        self.assertNotIn("leakme", body.get("url", ""))
                    finally:
                        srv.shutdown()

                # (b) Register two direct native children & execute gx_exec via Roots._callback!
                parent_bound = rt._binding(parent_tid)
                for cid, cturn in (("thr-child-A", "cturn-A1"), ("thr-child-B", "cturn-B1")):
                    conn.execute(
                        """INSERT INTO p0_native_child_meters(child_id, run_id, root_id, parent_id, owner_turn, metadata_verified, awaiting_turn, awaiting_call_id)
                           VALUES(?,?,?,?,?,1,0,NULL)""",
                        (cid, rid2, parent_tid, parent_tid, parent_turn),
                    )
                    conn.execute(
                        """INSERT INTO p0_native_child_usage(child_id, turn_id, owner_turn, terminal)
                           VALUES(?,?,?,0)""",
                        (cid, cturn, parent_turn),
                    )
                    rt._child_turns[cid] = cturn
                conn.commit()

                fake_orig = {"task_id": parent_bound["task_id"], "attempt": parent_bound["attempt"], "pool_id": rt._pool_for_row(parent_bound)}
                with patch.object(rt.delivery, "turn_ownership", return_value=fake_orig), \
                     patch.object(rt, "_parent_allows_native_child", return_value=True):
                    # Two distinct children reuse the EXACT SAME callId="shared-call-1" with different commands -> no collision!
                    r_a = rt._callback(_Frame({
                        "id": 2,
                        "method": "item/tool/call",
                        "params": {
                            "threadId": "thr-child-A",
                            "turnId": "cturn-A1",
                            "callId": "shared-call-1",
                            "tool": "gx_exec",
                            "arguments": {"command": "echo CHILD_A_OK"},
                        },
                    }))
                    self.assertTrue(r_a["success"], r_a)
                    out_a = json.loads(r_a["contentItems"][0]["text"])
                    self.assertIn("CHILD_A_OK", out_a["stdout"])
                    r_b = rt._callback(_Frame({
                        "id": 3,
                        "method": "item/tool/call",
                        "params": {
                            "threadId": "thr-child-B",
                            "turnId": "cturn-B1",
                            "callId": "shared-call-1",
                            "tool": "gx_exec",
                            "arguments": {"command": "echo CHILD_B_OK"},
                        },
                    }))
                    self.assertTrue(r_b["success"], r_b)
                    out_b = json.loads(r_b["contentItems"][0]["text"])
                    self.assertIn("CHILD_B_OK", out_b["stdout"])
                    # Replay child A with identical args -> idempotent cached return!
                    r_a2 = rt._callback(_Frame({
                        "id": 4,
                        "method": "item/tool/call",
                        "params": {
                            "threadId": "thr-child-A",
                            "turnId": "cturn-A1",
                            "callId": "shared-call-1",
                            "tool": "gx_exec",
                            "arguments": {"command": "echo CHILD_A_OK"},
                        },
                    }))
                    self.assertTrue(r_a2["success"], r_a2)
                    self.assertEqual(json.loads(r_a2["contentItems"][0]["text"])["stdout"], out_a["stdout"])

                    # (c) Cross-run shared scientific artifact read via gx_read_artifact succeeds for child & parent;
                    #     private_branch and sci_verification_receipt remain SCOPE_DENIED!
                    read_ok = rt._callback(_Frame({
                        "id": 5,
                        "method": "item/tool/call",
                        "params": {
                            "threadId": "thr-child-A",
                            "turnId": "cturn-A1",
                            "callId": "read-cross-pub",
                            "tool": "gx_read_artifact",
                            "arguments": {"ref": r1_pub.artifact_ref},
                        },
                    }))
                    self.assertTrue(read_ok["success"], read_ok)
                    self.assertEqual(json.loads(read_ok["contentItems"][0]["text"])["metric"], 42)
                    for denied_ref, cid_name in ((r1_priv.artifact_ref, "read-cross-priv"), (r1_rcpt.artifact_ref, "read-cross-rcpt")):
                        read_no = rt._callback(_Frame({
                            "id": 6,
                            "method": "item/tool/call",
                            "params": {
                                "threadId": "thr-child-A",
                                "turnId": "cturn-A1",
                                "callId": cid_name,
                                "tool": "gx_read_artifact",
                                "arguments": {"ref": denied_ref},
                            },
                        }))
                        self.assertFalse(read_no["success"], (denied_ref, read_no))

                # (d) Module brief under workspace_api=1 includes workspace_api=1 & workstation tools in allowed_tools!
                b_art = svc.publish_bytes(
                    namespace=f"{rid2}/dec", rel_path="dec_b21.json", kind="v6_decision",
                    media_type="application/json", data=b"{}", run_id=rid2, actor="lead", origin="BACKEND",
                )
                conn.execute(
                    "INSERT OR IGNORE INTO v6_branches(branch_id, run_id, decision_ref, spec_json, status) VALUES(?,?,?,?,?)",
                    ("b_mod_b21", rid2, b_art.artifact_ref, "{}", "OPEN"),
                )
                goal_row = conn.execute("SELECT goal_version FROM v6_goals WHERE run_id=?", (rid2,)).fetchone()
                parent_b = conn.execute("SELECT budget_ref FROM runs WHERE run_id=?", (rid2,)).fetchone()
                parent_c = conn.execute("SELECT context_ref FROM v6_decision_tasks WHERE task_id=?", (parent_bound["task_id"],)).fetchone()
                inp2_doc = json.loads(conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (rid2,)).fetchone()["inputs_json"])
                inp2_doc["inputs"]["research_catalog"] = {
                    "modules": [{"module_id": "investigation", "version": "1", "plugin": "test@1", "declaration_sha256": "a" * 64}],
                }
                conn.execute("UPDATE runs SET inputs_json=? WHERE run_id=?", (json.dumps(inp2_doc), rid2))
                mod_grant = {
                    "tools": ["gx_task_context", "gx_read_artifact", "gx_submit_module_report"],
                    "capabilities": [],
                    "input_refs": [],
                    "plugin": "test@1",
                    "declaration_sha256": "a" * 64,
                }
                mod_snap = {
                    "goal": "G", "instructions": "Work", "capabilities": [], "materials": [],
                    "target_claims": [], "method_pins": {}, "asset_pins": {},
                    "module_id": "investigation", "module_version": "1",
                }
                conn.execute(
                    """INSERT INTO v62_modules(
                           module_instance_id, run_id, scope, branch_id, module_id, module_version,
                           goal_version, round, focus, expected_delivery, status,
                           parent_task_id, parent_context_ref, open_key, request_sha256,
                           receipt_json, grant_json, budget_ref, budget_json, snapshot_json, wake_json
                       ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    ("mod_b21_1", rid2, "module:mod_b21_1", "b_mod_b21", "investigation", "1",
                     int(goal_row["goal_version"]), 1, "focus", "report", "OPEN",
                     parent_bound["task_id"], parent_c["context_ref"], "ok-b21", "0" * 64,
                     "{}", json.dumps(mod_grant), parent_b["budget_ref"], "{}", json.dumps(mod_snap), "{}"),
                )
                conn.commit()
                mod_row = conn.execute("SELECT * FROM v62_modules WHERE module_instance_id='mod_b21_1'").fetchone()
                mb = v62_modules._brief(conn, mod_row, [], [])
                self.assertEqual(mb.get("workspace_api"), 1)
                for wt in ("gx_exec", "gx_run_step", "gx_fetch"):
                    self.assertIn(wt, mb["allowed_tools"])
                # Verify module instructions generated by v6_native include Workspace API v1!
                m_instr = v6_native.decision_instructions(
                    mb,
                    granted_tools=frozenset(mb["allowed_tools"]),
                    tools=(),
                    use_v2=True,
                    pool_id="oauth",
                    seat_category="module_worker",
                )
                self.assertIn("[Workspace API v1 — Full Autonomous Workstation]", m_instr)
                self.assertIn("cwd ALREADY inside work/", m_instr)
                # (e) Module with persisted seat_category='evidence_audit' and communication='shared' MUST NOT bypass capability grants in v6_jobs._module_grant!
                from gx_core.p0 import seat_routing as _sr2, v6_jobs as _v6j2
                conn.execute(
                    "INSERT OR IGNORE INTO v6_branches(branch_id, run_id, decision_ref, spec_json, status) VALUES(?,?,?,?,?)",
                    ("b_mod_audit", rid2, b_art.artifact_ref, "{}", "OPEN"),
                )
                audit_grant = {
                    "tools": ["gx_task_context", "gx_read_artifact", "gx_submit_module_report"],
                    "capabilities": [],
                    "input_refs": [],
                    "communication": "shared",
                    "plugin": "test@1",
                    "declaration_sha256": "a" * 64,
                }
                conn.execute(
                    """INSERT INTO v62_modules(
                           module_instance_id, run_id, scope, branch_id, module_id, module_version,
                           goal_version, round, focus, expected_delivery, status,
                           parent_task_id, parent_context_ref, open_key, request_sha256,
                           receipt_json, grant_json, budget_ref, budget_json, snapshot_json, wake_json
                       ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    ("mod_audit_b21", rid2, "module:mod_audit_b21", "b_mod_audit", "investigation", "1",
                     int(goal_row["goal_version"]), 1, "audit", "report", "OPEN",
                     parent_bound["task_id"], parent_c["context_ref"], "ok-audit-b21", "1" * 64,
                     "{}", json.dumps(audit_grant), parent_b["budget_ref"], "{}", json.dumps(mod_snap), "{}"),
                )
                with store.transaction(conn):
                    _sr2.persist_scope_seat(conn, rid2, "module:mod_audit_b21", {
                        "pool_id": "default", "model_provider": "openai", "model": "gpt-5",
                        "reasoning_effort": "high", "seat_category": "evidence_audit", "role": "audit",
                    })
                ws_step_art = svc.publish_bytes(
                    namespace=f"{rid2}/ws", rel_path="step_audit.json", kind="workspace_step",
                    media_type="application/json", data=b"{}", run_id=rid2, actor="audit", origin="BACKEND",
                )
                sample_cap = "synthetic-cap@1"
                run_caps = json.loads(conn.execute("SELECT capabilities_json FROM v6_goals WHERE run_id=?", (rid2,)).fetchone()["capabilities_json"] or "{}")
                if not run_caps:
                    run_caps[sample_cap] = "0" * 64
                    conn.execute("UPDATE v6_goals SET capabilities_json=? WHERE run_id=?", (json.dumps(run_caps), rid2))
                else:
                    sample_cap = next(iter(run_caps))
                conn.execute(
                    """INSERT OR IGNORE INTO workspace_steps(run_id, op_id, request_sha, activity_ref, node_id, generation, created_at)
                       VALUES(?,?,?,?,?,1,'2026-12-27T00:00:00Z')""",
                    (rid2, "op-audit-bypass-check", "2" * 64, ws_step_art.artifact_ref, "wsn_audit_check"),
                )
                conn.execute(
                    """INSERT OR IGNORE INTO workspace_steps(run_id, op_id, request_sha, activity_ref, node_id, generation, created_at)
                       VALUES(?,?,?,?,?,1,'2026-12-27T00:00:00Z')""",
                    (rid2, "op-normal-ws-check", "3" * 64, ws_step_art.artifact_ref, "wsn_normal_check"),
                )
                conn.commit()
                # Ordinary shared module with workspace_steps row IS admitted for active Run capability
                fake_normal_node = {
                    "run_id": rid2,
                    "node_id": "wsn_normal_check",
                    "branch_id": "b_mod_b21",
                    "job_id": None,
                    "branch_spec": json.dumps({"module_instance_id": "mod_b21_1"}),
                }
                _v6j2._module_grant(conn, fake_normal_node, {"capability": sample_cap})
                # Audit seat (seat_category='evidence_audit', communication='shared') MUST be denied!
                fake_audit_node = {
                    "run_id": rid2,
                    "node_id": "wsn_audit_check",
                    "branch_id": "b_mod_audit",
                    "job_id": None,
                    "branch_spec": json.dumps({"module_instance_id": "mod_audit_b21"}),
                }
                with self.assertRaises(ScopeDenied):
                    _v6j2._module_grant(conn, fake_audit_node, {"capability": sample_cap})
            finally:
                conn.close()

    def test_15_batch211_m3_brief_blocked_exit_and_catalog_run_step_example(self):
        """Regression suite for GXStep48 Batch 2.1.1 closeout fixes (C + E + A):
        (C) brief['workstation'] exposes runs_dir + prior_runs (Lead & non-blind modules, excluded for blind),
            matching project_workspace_views fresh & cache-hit prior_run_counts;
        (E) Driver.drive returns driver='blocked' cleanly on mixed ACCEPTED+BLOCKED states with zero runnable
            work (without mutating Run status or falsely exiting while a job is RUNNING), roots surfaces
            codexErrorInfo/codex_error_info in attempt-failure reasons, and cli.main returns 76 for blocked;
        (A) catalog_index dispatch_example and capability_summary (including native_child project_for_tools)
            render schema-valid gx_run_step calls when gx_run_step is bound, preserving add_node for legacy seats.
        """
        from gx_core.p0 import (
            capability_summary,
            catalog_index,
            cli as p0_cli,
            driver as p0_driver,
            roots as p0_roots,
            seat_routing,
            v62_modules,
        )

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            conn = self._open_db(tmp)
            try:
                # --- (C) M3 cross-run prior_runs visibility in Lead & non-blind module briefs ---
                rid1 = self._start_workspace_run(conn, run_key="b211-m3-r1", project="proj-b211")
                base_r1_cnt = len(workspace_objects.shared_run_objects(conn, rid1, include_retracted=False))
                svc = ArtifactService(conn)
                a_cif1 = svc.publish_bytes(
                    namespace=f"{rid1}/raw", rel_path="1N8Z.cif", kind="fetched_material",
                    media_type="text/plain", data=b"data_1N8Z\n", run_id=rid1, actor="lead", origin="BACKEND",
                )
                a_cif2 = svc.publish_bytes(
                    namespace=f"{rid1}/raw", rel_path="1S78.cif", kind="fetched_material",
                    media_type="text/plain", data=b"data_1S78\n", run_id=rid1, actor="lead", origin="BACKEND",
                )
                # Control/private items must NEVER be counted in prior_runs!
                svc.publish_bytes(
                    namespace=f"{rid1}/ver", rel_path="rcpt.json", kind="sci_verification_receipt",
                    media_type="application/json", data=b"{}", run_id=rid1, actor="ver", origin="BACKEND",
                )
                svc.publish_bytes(
                    namespace=f"{rid1}/priv", rel_path="priv.csv", kind="csv_table",
                    media_type="text/csv", data=b"a,b\n1,2\n", run_id=rid1, actor="lead", origin="BACKEND",
                    provenance={"pi_private_branch": "secret_b"},
                )
                exp_r1_cnt = base_r1_cnt + 2

                rid2 = self._start_workspace_run(conn, run_key="b211-m3-r2", project="proj-b211")
                # Check project_workspace_views fresh & cache-hit prior_run_counts parity
                ws2_dir = tmp / "ws_r2_proj"
                proj1 = workspace_objects.project_workspace_views(conn, rid2, ws2_dir, blind=False)
                proj2 = workspace_objects.project_workspace_views(conn, rid2, ws2_dir, blind=False)
                self.assertFalse(proj1["skipped_unchanged"])
                self.assertTrue(proj2["skipped_unchanged"])
                self.assertEqual(proj1["prior_run_counts"].get(rid1), exp_r1_cnt)
                self.assertEqual(proj2["prior_run_counts"], proj1["prior_run_counts"])

                # Lead brief in rid2 exposes runs_dir + prior_runs with rid1 count & sample_objects!
                ctx_row = conn.execute(
                    "SELECT c.snapshot_json FROM research_contexts c JOIN v6_decision_tasks d USING(context_ref) WHERE d.run_id=? LIMIT 1",
                    (rid2,),
                ).fetchone()
                lead_brief = json.loads(ctx_row["snapshot_json"])
                ws_info = lead_brief["workstation"]
                self.assertTrue(ws_info["runs_dir"].endswith("/runs"))
                self.assertIn("prior_runs", ws_info)
                pr1 = next(p for p in ws_info["prior_runs"] if p["run_id"] == rid1)
                self.assertEqual(pr1["object_count"], exp_r1_cnt)
                self.assertEqual(pr1["index_path"], ws_info["index_path"])
                sample_names = {s["name"] for s in pr1["sample_objects"]}
                self.assertTrue({"1N8Z.cif", "1S78.cif"}.issubset(sample_names))
                self.assertNotIn("rcpt.json", sample_names)
                self.assertNotIn("priv.csv", sample_names)

                # Non-blind module brief gets prior_runs; blind module brief gets NO workstation dict!
                b_art = svc.publish_bytes(
                    namespace=f"{rid2}/dec", rel_path="dec.json", kind="v6_decision",
                    media_type="application/json", data=b"{}", run_id=rid2, actor="lead", origin="BACKEND",
                )
                task2 = conn.execute("SELECT task_id, context_ref FROM v6_decision_tasks WHERE run_id=? LIMIT 1", (rid2,)).fetchone()
                goal2 = conn.execute("SELECT goal_version FROM v6_goals WHERE run_id=?", (rid2,)).fetchone()
                bud2 = conn.execute("SELECT budget_ref FROM runs WHERE run_id=?", (rid2,)).fetchone()
                mod_snap = {"goal": "G", "instructions": "W", "capabilities": [], "materials": [], "target_claims": [], "method_pins": {}, "asset_pins": {}}
                for mid, bid, comm in (("mod_vis_211", "b_vis_211", "shared"), ("mod_blind_211", "b_blind_211", "isolated")):
                    conn.execute(
                        "INSERT OR IGNORE INTO v6_branches(branch_id, run_id, decision_ref, spec_json, status) VALUES(?,?,?,?,?)",
                        (bid, rid2, b_art.artifact_ref, "{}", "OPEN"),
                    )
                    mgrant = {"tools": ["gx_task_context", "gx_read_artifact", "gx_submit_module_report"], "capabilities": [], "input_refs": [], "communication": comm}
                    conn.execute(
                        """INSERT INTO v62_modules(
                               module_instance_id, run_id, scope, branch_id, module_id, module_version,
                               goal_version, round, focus, expected_delivery, status,
                               parent_task_id, parent_context_ref, open_key, request_sha256,
                               receipt_json, grant_json, budget_ref, budget_json, snapshot_json, wake_json
                           ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (mid, rid2, f"module:{mid}", bid, "investigation", "1", int(goal2["goal_version"]),
                         1, "f", "r", "OPEN", task2["task_id"], task2["context_ref"], f"ok-{mid}", "0" * 64,
                         "{}", json.dumps(mgrant), bud2["budget_ref"], "{}", json.dumps(mod_snap), "{}"),
                    )
                conn.commit()
                mb_vis = v62_modules._brief(conn, conn.execute("SELECT * FROM v62_modules WHERE module_instance_id='mod_vis_211'").fetchone(), [], [])
                self.assertIn("workstation", mb_vis)
                self.assertEqual(mb_vis["workstation"]["prior_runs"][0]["run_id"], rid1)
                self.assertEqual(mb_vis["workstation"]["prior_runs"][0]["object_count"], exp_r1_cnt)
                mb_blind = v62_modules._brief(conn, conn.execute("SELECT * FROM v62_modules WHERE module_instance_id='mod_blind_211'").fetchone(), [], [])
                self.assertNotIn("workstation", mb_blind)

                # --- (A) catalog_index dispatch_example & capability_summary gx_run_step parity ---
                from gx_core.p0 import capability_views, harness_policy as _hp
                target_cap = "antibody-prep-developability@1"
                rid_cat = v6_goal.start(
                    conn,
                    {
                        "project": "proj-b211",
                        "mode": "goal",
                        "objective": "Catalog dispatch example check",
                        "workspace_api": 1,
                        "harness_policy": _hp.VERSION,
                        "discovery_policy": capability_views.DISCOVERY_POLICY,
                        "workspace": {"objective_scope": "run"},
                    },
                    run_key="b211-cat-check",
                    current=None,
                )["run_id"]
                cat_brief = json.loads(
                    conn.execute(
                        "SELECT c.snapshot_json FROM research_contexts c JOIN v6_decision_tasks d USING(context_ref) WHERE d.run_id=? LIMIT 1",
                        (rid_cat,),
                    ).fetchone()[0]
                )
                cat_inputs = json.loads(conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (rid_cat,)).fetchone()[0])["inputs"]
                det_ws = catalog_index.query(
                    conn, rid_cat, cat_brief,
                    {"kind": "method", "reference": target_cap}, cat_inputs,
                    available_tools=frozenset({"gx_run_step", "gx_query_catalog", "gx_decide_revision"}),
                )
                self.assertEqual(det_ws["entry_action"]["entry_tool"], "gx_run_step")
                ex_ws = det_ws["dispatch_example"]
                self.assertEqual(ex_ws["tool"], "gx_run_step")
                rs_schema = workstation.run_step_tool_spec()["inputSchema"]
                rs_args = ex_ws["arguments"]
                self.assertEqual(rs_args["capability"], target_cap)
                self.assertIsInstance(rs_args["inputs"], dict)
                self.assertIsInstance(rs_args["parameters"], dict)
                self.assertIsInstance(rs_args["wait"], bool)
                self.assertTrue(set(rs_args.keys()).issubset(set(rs_schema["properties"].keys())))
                self.assertTrue(set(rs_schema["required"]).issubset(set(rs_args.keys())))
                # Without gx_run_step (legacy seat): add_node preserved identically!
                det_leg = catalog_index.query(
                    conn, rid_cat, cat_brief,
                    {"kind": "method", "reference": target_cap}, cat_inputs,
                    available_tools=frozenset({"gx_query_catalog", "gx_decide_revision"}),
                )
                self.assertEqual(det_leg["dispatch_example"]["op"], "add_node")
                # capability_summary.project_for_tools for direct native_child with gx_run_step (NO gx_decide_revision!)
                sample_sum = {
                    "scope": "run",
                    "discovery": {"cards": [{"kind": "method", "ref": target_cap, "entry": "add_node", "action": "execute"}]},
                    "entries": {"compute": "add_node (direct bind; unprobed auto-probe)", "details_and_playbooks": "gx_query_catalog"},
                }
                child_ws_sum = capability_summary.project_summary_for_tools(sample_sum, frozenset({"gx_run_step", "gx_query_catalog"}))
                self.assertTrue(child_ws_sum["entries"]["compute"].startswith("gx_run_step"))
                self.assertEqual(child_ws_sum["discovery"]["cards"][0]["entry"], "gx_run_step")
                child_leg_sum = capability_summary.project_summary_for_tools(sample_sum, frozenset({"gx_query_catalog"}))
                self.assertTrue(child_leg_sum["entries"]["compute"].startswith("read_only"))
                self.assertEqual(child_leg_sum["discovery"]["cards"][0]["entry"], "read_only")

                # --- (E) Driver.drive all-BLOCKED clean exit (mixed ACCEPTED + BLOCKED) + codexErrorInfo + CLI exit 76 ---
                # Simulate PETase-style mixed state: 1 ACCEPTED + 1 BLOCKED task, 0 active jobs
                t_existing = conn.execute("SELECT task_id FROM tasks WHERE run_id=? LIMIT 1", (rid2,)).fetchone()["task_id"]
                with store.transaction(conn):
                    conn.execute("UPDATE tasks SET status='BLOCKED', lease_id=NULL WHERE task_id=?", (t_existing,))
                    store.append_event(
                        conn, kind="task.transition", run_id=rid2, actor="backend",
                        subject_kind="task", subject_id=t_existing,
                        reason="out of attempts (3 of 3): Official Codex turn failed (bio_policy)",
                        evidence_level="EXECUTION_OBSERVED", payload={},
                    )
                    conn.execute(
                        "INSERT INTO tasks(task_id, run_id, kind, role, status, attempt, max_attempts, created_at, updated_at) "
                        "VALUES('gxt_b211_acc', ?, 'v6_decision', 'lead', 'ACCEPTED', 1, 3, '2026-12-27T00:00:00Z', '2026-12-27T00:00:00Z')",
                        (rid2,),
                    )
                import time as _time
                with patch.dict(os.environ, {"GX_CODEX_OFFLINE": "1"}):
                    t0 = _time.monotonic()
                    drv = p0_driver.Driver(conn, tmp / "state", rid2)
                    try:
                        res_blk = drv.drive(10.0)
                    finally:
                        drv.close()
                self.assertEqual(res_blk["driver"], "blocked")
                self.assertLess(_time.monotonic() - t0, 8.0)
                self.assertIn("bio_policy", res_blk["reason"])
                self.assertEqual(len(res_blk["blocked_tasks"]), 1)
                self.assertEqual(res_blk["blocked_tasks"][0]["task_id"], t_existing)
                # Run status MUST stay ACTIVE (recoverable, not force-paused or closed!)
                self.assertEqual(conn.execute("SELECT status FROM runs WHERE run_id=?", (rid2,)).fetchone()["status"], "ACTIVE")

                # Negative guard 1: if a scheduled research_joins deadline is waiting on an OPEN module,
                # Driver MUST NOT exit blocked early! (Uses real catalog choice + real research_joins.register on rid_cat)
                from gx_core.p0 import research_joins as _rj, v62_catalog as _v62cat
                cat_choices = _v62cat.module_choices(cat_inputs.get("research_catalog") or {})
                self.assertTrue(cat_choices, "expected real module choices in catalog run")
                ch0 = cat_choices[0]
                t_cat = conn.execute("SELECT task_id, context_ref FROM v6_decision_tasks WHERE run_id=? LIMIT 1", (rid_cat,)).fetchone()
                gv_cat = int(conn.execute("SELECT goal_version FROM v6_goals WHERE run_id=?", (rid_cat,)).fetchone()["goal_version"])
                bud_cat = conn.execute("SELECT budget_ref FROM runs WHERE run_id=?", (rid_cat,)).fetchone()
                b_cat = ArtifactService(conn).publish_bytes(
                    namespace=f"{rid_cat}/branch_join", rel_path="b.json", kind="decision",
                    media_type="application/json", data=b"{}\n", run_id=rid_cat, actor="test", origin="BACKEND",
                )
                cat_snap = {
                    "module_id": ch0["module_id"], "module_version": ch0["version"],
                    "goal": "G", "instructions": "W", "capabilities": [], "materials": [],
                    "target_claims": [], "method_pins": {}, "asset_pins": {},
                }
                cat_grant = {
                    "plugin": ch0["plugin"], "declaration_sha256": ch0["declaration_sha256"],
                    "tools": ["gx_task_context"], "capabilities": [], "input_refs": [], "communication": "shared",
                }
                with store.transaction(conn):
                    conn.execute("UPDATE tasks SET status='BLOCKED', lease_id=NULL WHERE task_id=?", (t_cat["task_id"],))
                    store.append_event(
                        conn, kind="task.transition", run_id=rid_cat, actor="backend",
                        subject_kind="task", subject_id=t_cat["task_id"],
                        reason="out of attempts (3 of 3): blocked while join waiting",
                        evidence_level="EXECUTION_OBSERVED", payload={},
                    )
                    conn.execute(
                        "INSERT OR IGNORE INTO v6_branches(branch_id, run_id, decision_ref, spec_json, status) VALUES(?,?,?,?,?)",
                        ("b_join_211", rid_cat, b_cat.artifact_ref, "{}", "OPEN"),
                    )
                    conn.execute(
                        """INSERT INTO v62_modules(
                               module_instance_id, run_id, scope, branch_id, module_id, module_version,
                               goal_version, round, focus, expected_delivery, status,
                               parent_task_id, parent_context_ref, open_key, request_sha256,
                               receipt_json, grant_json, budget_ref, budget_json, snapshot_json, wake_json
                           ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        ("mod_join_211", rid_cat, "module:mod_join_211", "b_join_211", ch0["module_id"], ch0["version"], gv_cat,
                         1, "f", "r", "OPEN", t_cat["task_id"], t_cat["context_ref"], "ok-mod_join_211", "0" * 64,
                         "{}", json.dumps(cat_grant), bud_cat["budget_ref"], "{}", json.dumps(cat_snap), "{}"),
                    )
                    conn.execute(
                        """INSERT INTO p0_module_guidance(
                               guidance_id, run_id, module_instance_id, scope, round_index, status,
                               requester_task_id, requester_thread_id, requester_turn_id, requester_call_id,
                               reason, created_at
                           ) VALUES(?,?,?,?,1,'OPEN',?,?,?,?,?,?)""",
                        ("gxg_join_211", rid_cat, "mod_join_211", "module:mod_join_211",
                         t_cat["task_id"], "thr-j-211", "turn-j-211", "call-j-211", "awaiting lead", "2026-12-27T00:00:00Z"),
                    )
                _rj.register(conn, rid_cat, {
                    "key": "join-b211",
                    "question": "awaiting scheduled join",
                    "mode": "any",
                    "timeout_seconds": 30.0,
                    "ports": [{"slot": "p1", "required": False, "alternatives": [{"module_instance_id": "mod_join_211", "output_name": "report"}]}],
                })
                self.assertIsNotNone(_rj.next_deadline_seconds(conn, rid_cat))
                with patch.dict(os.environ, {"GX_CODEX_OFFLINE": "1"}):
                    drv_j = p0_driver.Driver(conn, tmp / "state", rid_cat)
                    try:
                        res_j = drv_j.drive(0.25)
                    finally:
                        drv_j.close()
                self.assertEqual(res_j["driver"], "time_limit")
                self.assertIsNotNone(_rj.next_deadline_seconds(conn, rid_cat))

                # Negative guard 2: if a non-terminal job is still RUNNING, Driver MUST NOT falsely return blocked!
                with store.transaction(conn):
                    conn.execute(
                        "INSERT INTO jobs(job_id, run_id, capability_id, capability_version, status, idempotency_key, submit_intent_json, input_manifest_ref, created_at) "
                        "VALUES('gxj_b211_running', ?, 'meter-telemetry-ingest', '3', 'RUNNING', 'idem-b211', '{}', ?, '2026-12-27T00:00:00Z')",
                        (rid2, b_art.artifact_ref),
                    )
                with patch.dict(os.environ, {"GX_CODEX_OFFLINE": "1"}):
                    drv2 = p0_driver.Driver(conn, tmp / "state", rid2)
                    try:
                        res_run = drv2.drive(0.25)
                    finally:
                        drv2.close()
                self.assertEqual(res_run["driver"], "time_limit")

                # Live retry_delay pruning regression: a previously resumable attempt that exhausts to BLOCKED
                # MUST NOT leave a stale retry_delay entry blocking Driver._cycles from returning driver="blocked"!
                with tempfile.TemporaryDirectory() as td_rd:
                    rd_tmp = Path(td_rd)
                    conn_rd = self._open_db(rd_tmp)
                    try:
                        rid_rd = self._start_workspace_run(conn_rd, run_key="b211-retry-prune", project="proj-b211-rd")
                        t_rd = conn_rd.execute("SELECT task_id FROM tasks WHERE run_id=? LIMIT 1", (rid_rd,)).fetchone()["task_id"]
                        with store.transaction(conn_rd):
                            conn_rd.execute("UPDATE tasks SET status='RUNNING', attempt=1 WHERE task_id=?", (t_rd,))
                        drv_rd = p0_driver.Driver(conn_rd, rd_tmp / "state", rid_rd)
                        drv_rd._sent[(t_rd, 1)] = "turn-prev"
                        seen_calls = {"n": 0}
                        def _fake_worker_turn(_c, _rk, cached=True):
                            seen_calls["n"] += 1
                            if seen_calls["n"] == 1:
                                return ("turn-prev", True)
                            return (None, False)
                        try:
                            with patch.dict(os.environ, {"GX_CODEX_OFFLINE": "1"}), \
                                 patch.object(p0_driver.waits, "worker_turn", side_effect=_fake_worker_turn):
                                gen = drv_rd.passes(_time.monotonic() + 5.0)
                                next(gen)  # prime
                                next(gen)  # cycle 1: populates retry_delay[(t_rd, 1)]
                                self.assertEqual(seen_calls["n"], 1)
                                self.assertTrue(bool(drv_rd._dispatch_deadlines))
                                # Now the attempt exhausts to BLOCKED with no active jobs/turns
                                with store.transaction(conn_rd):
                                    conn_rd.execute("UPDATE tasks SET status='BLOCKED', lease_id=NULL WHERE task_id=?", (t_rd,))
                                    store.append_event(
                                        conn_rd, kind="task.transition", run_id=rid_rd, actor="backend",
                                        subject_kind="task", subject_id=t_rd,
                                        reason="out of attempts (3 of 3): retry_delay pruned",
                                        evidence_level="EXECUTION_OBSERVED", payload={},
                                    )
                                drv_rd.wake()
                                try:
                                    for _ in range(10):
                                        next(gen)
                                    self.fail("Driver did not exit blocked after retry_delay pruning")
                                except StopIteration as stop_ev:
                                    res_rd = stop_ev.value
                                self.assertEqual(res_rd["driver"], "blocked")
                                self.assertIn("retry_delay pruned", res_rd["reason"])
                        finally:
                            drv_rd.close()
                    finally:
                        conn_rd.close()

                # Real unmocked CLI parity: `run --state` AND `run --state --run-id` MUST both return 76 on a blocked run
                # (including when an earlier COMPLETED run exists in the same workspace)!
                with tempfile.TemporaryDirectory() as td_cli:
                    cli_tmp = Path(td_cli)
                    with p0_cli.native_state(cli_tmp / "state"):
                        conn_cli = self._open_db(cli_tmp)
                        try:
                            rid_done = self._start_workspace_run(conn_cli, run_key="b211-cli-done", project="proj-b211-cli")
                            with store.transaction(conn_cli):
                                conn_cli.execute("UPDATE runs SET status='COMPLETED' WHERE run_id=?", (rid_done,))
                            rid_cli = self._start_workspace_run(conn_cli, run_key="b211-cli-parity", project="proj-b211-cli")
                            t_cli = conn_cli.execute("SELECT task_id FROM tasks WHERE run_id=? LIMIT 1", (rid_cli,)).fetchone()["task_id"]
                            with store.transaction(conn_cli):
                                conn_cli.execute("UPDATE tasks SET status='BLOCKED', lease_id=NULL WHERE task_id=?", (t_cli,))
                                store.append_event(
                                    conn_cli, kind="task.transition", run_id=rid_cli, actor="backend",
                                    subject_kind="task", subject_id=t_cli,
                                    reason="out of attempts (3 of 3): exhausted",
                                    evidence_level="EXECUTION_OBSERVED", payload={},
                                )
                        finally:
                            conn_cli.close()
                    with patch.dict(os.environ, {"GX_CODEX_OFFLINE": "1"}), patch.object(p0_cli, "show") as sh_mock:
                        rc_ws = p0_cli.main(["run", "--state", str(cli_tmp / "state"), "--timeout", "10"])
                        ws_res = sh_mock.call_args[0][0]
                        rc_rid = p0_cli.main(["run", "--state", str(cli_tmp / "state"), "--run-id", rid_cli, "--timeout", "10"])
                        rid_res = sh_mock.call_args[0][0]
                    self.assertEqual(rc_ws, 76)
                    self.assertEqual(rc_rid, 76)
                    self.assertEqual(ws_res.get("driver"), "blocked")
                    self.assertEqual(rid_res.get("driver"), "blocked")
                    self.assertEqual(ws_res.get("reason"), rid_res.get("reason"))
                    self.assertEqual(len(ws_res.get("blocked_tasks") or ()), 1)
                    self.assertIn(rid_cli, ws_res.get("blocked_waits") or {})

                # roots.py turn error extraction: codexErrorInfo / codex_error_info AND embedded-URL credential redaction!
                rt_err = p0_roots.Roots(conn, run_id=rid1, cwd=tmp / "state_err")
                t_err = conn.execute("SELECT task_id FROM tasks WHERE run_id=? LIMIT 1", (rid1,)).fetchone()["task_id"]
                claimed = rt_err._claim(t_err)
                tid_err = "thr-err-211"
                turn_err = "turn-err-211"
                with store.transaction(conn):
                    conn.execute("UPDATE p0_roots SET thread_id=?, state='bound' WHERE root_key=?", (tid_err, claimed["root_key"]))
                    conn.execute("UPDATE leases SET principal=? WHERE lease_id=?", (tid_err, claimed["lease_id"]))
                    conn.execute(
                        "INSERT INTO p0_root_deliveries(run_id, event_id, thread_id, client_id, text_sha256, human, interrupt, state, method, turn_id) "
                        "VALUES(?,?,?,?,?,0,0,'acknowledged','turn/start',?)",
                        (rid1, f"start:{claimed['root_key']}", tid_err, "cli-err", "0" * 64, turn_err),
                    )
                from types import SimpleNamespace as _NS
                rt_err._observe(_NS(message={
                    "method": "turn/completed",
                    "params": {
                        "threadId": tid_err,
                        "turn": {
                            "id": turn_err,
                            "status": "failed",
                            "error": {"codex_error_info": "bio_policy", "message": "flagged"},
                        },
                    },
                }))
                f_row = conn.execute(
                    "SELECT reason FROM science_settlements WHERE run_id=? AND task_id=? ORDER BY rowid DESC LIMIT 1",
                    (rid1, t_err),
                ).fetchone()
                self.assertIsNotNone(f_row)
                self.assertIn("bio_policy", f_row["reason"])
                # Real roots._observe embedded-URL credential redaction across domain, IPv4, IPv6, and `)` credentials
                with store.transaction(conn):
                    conn.execute("UPDATE tasks SET max_attempts=10 WHERE task_id=?", (t_err,))
                for idx_u, (raw_err_msg, forbidden_parts, expected_host) in enumerate((
                    (
                        "upstream failed on https://alice:secretpass@api.example/x?token=tok999 ok",
                        ("alice", "secretpass", "tok999"),
                        "https://api.example/x?token=",
                    ),
                    (
                        "ipv4 failed on https://bob:pw444@127.0.0.1/x?token=v4tok ok",
                        ("bob", "pw444", "v4tok"),
                        "https://127.0.0.1/x?token=",
                    ),
                    (
                        "ipv6 failed on https://[::1]/x?token=v6marker ok",
                        ("v6marker",),
                        "https://[::1]/x?token=",
                    ),
                    (
                        "paren failed on https://user:abc)xyz@example.test/x?token=pmarker ok",
                        ("abc)xyz", "pmarker"),
                        "https://example.test/x?token=",
                    ),
                )):
                    claimed_u = rt_err._claim(t_err)
                    tid_u = f"thr-err-211-url-{idx_u}"
                    turn_u = f"turn-err-211-url-{idx_u}"
                    with store.transaction(conn):
                        conn.execute("UPDATE p0_roots SET thread_id=?, state='bound' WHERE root_key=?", (tid_u, claimed_u["root_key"]))
                        conn.execute("UPDATE leases SET principal=? WHERE lease_id=?", (tid_u, claimed_u["lease_id"]))
                        conn.execute(
                            "INSERT INTO p0_root_deliveries(run_id, event_id, thread_id, client_id, text_sha256, human, interrupt, state, method, turn_id) "
                            "VALUES(?,?,?,?,?,0,0,'acknowledged','turn/start',?)",
                            (rid1, f"start:{claimed_u['root_key']}", tid_u, "cli-err", "0" * 64, turn_u),
                        )
                    rt_err._observe(_NS(message={
                        "method": "turn/completed",
                        "params": {
                            "threadId": tid_u,
                            "turn": {"id": turn_u, "status": "failed", "error": {"message": raw_err_msg}},
                        },
                    }))
                    f_row_u = conn.execute(
                        "SELECT reason FROM science_settlements WHERE run_id=? AND task_id=? ORDER BY rowid DESC LIMIT 1",
                        (rid1, t_err),
                    ).fetchone()
                    self.assertIsNotNone(f_row_u)
                    self.assertIn(expected_host, f_row_u["reason"])
                    self.assertIn("redacted", f_row_u["reason"])
                    for secret_s in forbidden_parts:
                        self.assertNotIn(secret_s, f_row_u["reason"])

                # CLI exception & structured cause redaction (no raw credentials/tokens on stderr)
                import io as _io
                err_buf = _io.StringIO()
                inner_cause = RuntimeError("cause https://[::1]/y?token=ctok123")
                inner_cause.code = "UPSTREAM_ERROR"
                inner_cause.details = {"reason": "bad https://u:pw)x@ex.test/z?token=dtok456"}
                outer_exc = RuntimeError("outer https://u2:pw2@api.test/w?token=otok789")
                outer_exc.__cause__ = inner_cause
                with patch.object(p0_cli, "execute", side_effect=outer_exc), patch("sys.stderr", err_buf):
                    self.assertEqual(p0_cli.main(["status", "--state", str(tmp)]), 1)
                err_txt = err_buf.getvalue()
                for leak in ("ctok123", "dtok456", "otok789", "pw)x", "pw2"):
                    self.assertNotIn(leak, err_txt)
                self.assertIn("https://ex.test/z?token=", err_txt)
                self.assertIn("https://api.test/w?token=", err_txt)

                # CLI exit code mapping: blocked -> 76, time_limit -> 75, normal -> 0
                with patch.object(p0_cli, "execute", return_value={"driver": "blocked", "reason": "bio_policy"}), \
                     patch.object(p0_cli, "show"), patch.object(p0_cli, "record_displayed_previews"):
                    self.assertEqual(p0_cli.main(["status", "--state", str(tmp)]), 76)
                with patch.object(p0_cli, "execute", return_value={"driver": "time_limit"}), \
                     patch.object(p0_cli, "show"), patch.object(p0_cli, "record_displayed_previews"):
                    self.assertEqual(p0_cli.main(["status", "--state", str(tmp)]), 75)
                with patch.object(p0_cli, "execute", return_value={"status": "STOPPED"}), \
                     patch.object(p0_cli, "show"), patch.object(p0_cli, "record_displayed_previews"):
                    self.assertEqual(p0_cli.main(["status", "--state", str(tmp)]), 0)
            finally:
                conn.close()

    def test_16_phase24_batch3_usability_routing_and_workflows(self):
        """Regression suite for GXStep49 Phase 24 Batch 3 (3A + 3B + 3C-1 + 3D):
        - 3A: manifest.py unlocks workspace_steps HOST_PUT / derived_transform / cross_run_import cohorts
              and workspace-supplied unadopted governed roles (incl. Boltz2 embedded criteria & mixed adopted),
              while keeping forged JOB_OUTPUT, non-ws nodes, legacy runs, and branch adoption mismatches fail-closed.
        - 3B: workspace_steps._ensure_capability_granted uses atomic_select.resolve_capability_ref / version_routing
              (honoring defaults, fallbacks, quarantine refusal on bare names, explicit pins); list_site_methods
              collapses families before pagination with objective & readiness; catalog_index exposes exact
              major-version produced_by_methods, slot_accepts, and conservative unique-match autofill.
        - 3C-1: prior_runs sample_objects deduplicates (name, sha256) and prioritizes scientific data/outputs.
        - 3D: auto-candidate grouping in catalog_index & capability_summary; strictly read-only workflow_steps_plan;
              end-to-end 2-step gx_run_step -> same-turn gx_save_recipe -> successor gx_instantiate_recipe + rebind.
        """
        from gx_core.p0 import (
            capability_summary,
            capability_views,
            catalog_index,
            harness_policy as _hp,
            manifest as p0_manifest,
            recipe_views,
            seat_routing,
            v6_native,
            v6_recipes,
        )
        from gx_core.errors import SchemaInvalid as _SI, ScopeDenied as _SD

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            conn = self._open_db(tmp)
            try:
                rid1 = self._start_workspace_run(conn, run_key="b3-run1", project="proj-b3")
                rid2 = self._start_workspace_run(conn, run_key="b3-run2", project="proj-b3")
                rid_leg = self._start_workspace_run(conn, run_key="b3-legacy", project="proj-b3", workspace_api=0)
                svc = ArtifactService(conn)

                # --- (3A) Manifest workspace_steps cohort & governed-role decoupling (strict integrity preserved) ---
                coh_payload = json.dumps({"schema": "gx.candidate_cohort/4", "candidates": [{"id": "c1", "sequence": "EVQLVESGGGLVQPGGSLRLSC"}]}).encode("utf-8")
                coh_host = svc.publish_bytes(
                    namespace=f"{rid1}/ws_coh", rel_path="panel_host.json", kind="workspace_output",
                    media_type="application/json", data=coh_payload, run_id=rid1, actor="lead", origin="HOST_PUT",
                    provenance={"object_type": "bio.candidate_cohort/4"},
                )
                coh_xform = svc.publish_bytes(
                    namespace=f"{rid1}/xform", rel_path="HER2-Fv-panel.json", kind="derived_transform",
                    media_type="application/json", data=coh_payload, run_id=rid1, actor="lead", origin="BACKEND",
                    provenance={"object_type": "bio.candidate_cohort/4"},
                )
                coh_forged_job = svc.publish_bytes(
                    namespace=f"{rid1}/forged", rel_path="forged.json", kind="candidate_cohort",
                    media_type="application/json", data=coh_payload, run_id=rid1, job_id="gxj_nonexistent",
                    actor="lead", origin="JOB_OUTPUT", provenance={"object_type": "bio.candidate_cohort/4"},
                )
                coh_r1_src = svc.publish_bytes(
                    namespace=f"{rid1}/src_coh", rel_path="r1_panel.json", kind="workspace_output",
                    media_type="application/json", data=coh_payload, run_id=rid1, actor="lead", origin="HOST_PUT",
                    provenance={"object_type": "bio.candidate_cohort/4"},
                )
                coh_r2_imp = workspace_objects.import_cross_run_ref(
                    conn, rid2, rid1, coh_r1_src.artifact_ref, actor="lead",
                )
                ts_plain = svc.publish_bytes(
                    namespace=f"{rid1}/ts", rel_path="target_spec_plain.json", kind="workspace_output",
                    media_type="application/json",
                    data=json.dumps({"schema": "gx.target_spec/1", "receptor_chains": ["A"], "binder_chains": ["B"]}).encode("utf-8"),
                    run_id=rid1, actor="lead", origin="HOST_PUT", provenance={"object_type": "bio.target_spec/1"},
                )
                ts_embed = svc.publish_bytes(
                    namespace=f"{rid1}/ts_e", rel_path="target_spec_embed.json", kind="workspace_output",
                    media_type="application/json",
                    data=json.dumps({
                        "schema": "gx.target_spec/2",
                        "receptor_chains": ["A"],
                        "evaluation_criteria": {"schema": "gx.evaluation_criteria/1", "metrics": ["iptm"]},
                    }).encode("utf-8"),
                    run_id=rid1, actor="lead", origin="HOST_PUT", provenance={"object_type": "bio.target_spec/2"},
                )
                ec_art = svc.publish_bytes(
                    namespace=f"{rid1}/ec", rel_path="eval_criteria.json", kind="workspace_output",
                    media_type="application/json",
                    data=json.dumps({"schema": "gx.evaluation_criteria/1", "metrics": ["iptm"]}).encode("utf-8"),
                    run_id=rid1, actor="lead", origin="HOST_PUT", provenance={"object_type": "bio.evaluation_criteria/1"},
                )
                ws_step_art = svc.publish_bytes(
                    namespace=f"{rid1}/ws_step", rel_path="step.json", kind="workspace_step",
                    media_type="application/json", data=b"{}\n", run_id=rid1, actor="lead", origin="BACKEND",
                )
                ws_step_art2 = svc.publish_bytes(
                    namespace=f"{rid2}/ws_step", rel_path="step.json", kind="workspace_step",
                    media_type="application/json", data=b"{}\n", run_id=rid2, actor="lead", origin="BACKEND",
                )
                with store.transaction(conn):
                    conn.execute(
                        "INSERT INTO workspace_steps(run_id, op_id, request_sha, activity_ref, node_id, generation, created_at) "
                        "VALUES(?, 'op-b3-1', ?, ?, 'wsn_b3_1', 1, '2026-12-28T00:00:00Z')",
                        (rid1, "1" * 64, ws_step_art.artifact_ref),
                    )
                    conn.execute(
                        "INSERT INTO workspace_steps(run_id, op_id, request_sha, activity_ref, node_id, generation, created_at) "
                        "VALUES(?, 'op-b3-2', ?, ?, 'wsn_b3_2', 1, '2026-12-28T00:00:00Z')",
                        (rid2, "2" * 64, ws_step_art2.artifact_ref),
                    )

                ws_owner = {"kind": "graph_node", "node_id": "wsn_b3_1", "branch_id": f"ws_{rid1}"}
                non_ws_owner = {"kind": "graph_node", "node_id": "gxn_formal_1", "branch_id": f"ws_{rid1}"}
                # 1) HOST_PUT & derived_transform & cross_run_import cohorts succeed on workspace_steps with honest provenance!
                rec_host = p0_manifest._verify_branch_adopted_versions(
                    conn, rid1, ws_owner, {},
                    [{"role": "sequences_input", "artifact_ref": coh_host.artifact_ref, "sha256": coh_host.sha256, "bytes": coh_host.bytes}],
                    capability="antibody-prep-developability@1", required_governed_roles=[],
                )
                self.assertEqual(rec_host["checked_lineage_inputs"][0]["lineage_status"], "workspace_authored_cohort")
                rec_xform = p0_manifest._verify_branch_adopted_versions(
                    conn, rid1, ws_owner, {},
                    [{"role": "sequences_input", "artifact_ref": coh_xform.artifact_ref, "sha256": coh_xform.sha256, "bytes": coh_xform.bytes}],
                    capability="antibody-prep-developability@1", required_governed_roles=[],
                )
                self.assertEqual(rec_xform["checked_lineage_inputs"][0]["lineage_status"], "derived_transform_cohort")
                rec_imp = p0_manifest._verify_branch_adopted_versions(
                    conn, rid2, {"kind": "graph_node", "node_id": "wsn_b3_2", "branch_id": f"ws_{rid2}"}, {},
                    [{"role": "sequences_input", "artifact_ref": coh_r2_imp, "sha256": coh_r1_src.sha256, "bytes": coh_r1_src.bytes}],
                    capability="antibody-prep-developability@1", required_governed_roles=[],
                )
                self.assertEqual(rec_imp["checked_lineage_inputs"][0]["lineage_status"], "cross_run_imported_cohort")
                self.assertEqual(rec_imp["checked_lineage_inputs"][0]["src_run"], rid1)
                # 1b) Filtered cohort view over a workspace_authored_cohort recursively preserves workspace_step=True!
                coh_view = svc.publish_bytes(
                    namespace=f"{rid1}/filtered_views", rel_path="view_host.json", kind="gx_candidate_cohort",
                    media_type="application/json", data=coh_payload, run_id=rid1, actor="lead", origin="BACKEND",
                    provenance={"parent_cohort_artifact_ref": coh_host.artifact_ref, "parent_cohort_sha256": coh_host.sha256},
                )
                rec_view = p0_manifest._verify_branch_adopted_versions(
                    conn, rid1, ws_owner, {},
                    [{"role": "sequences_input", "artifact_ref": coh_view.artifact_ref, "sha256": coh_view.sha256, "bytes": coh_view.bytes}],
                    capability="antibody-prep-developability@1", required_governed_roles=[],
                )
                self.assertEqual(rec_view["checked_lineage_inputs"][0]["lineage_status"], "verified_filtered_cohort_view")
                self.assertEqual(rec_view["checked_lineage_inputs"][0]["parent_lineage"]["lineage_status"], "workspace_authored_cohort")
                # 2) Forged JOB_OUTPUT cohort STILL refused even on workspace_steps!
                with self.assertRaises(_SI):
                    p0_manifest._verify_branch_adopted_versions(
                        conn, rid1, ws_owner, {},
                        [{"role": "sequences_input", "artifact_ref": coh_forged_job.artifact_ref, "sha256": coh_forged_job.sha256, "bytes": coh_forged_job.bytes}],
                        capability="antibody-prep-developability@1", required_governed_roles=[],
                    )
                # 3) Non-workspace-step node STILL refuses unadopted HOST_PUT / derived_transform cohort!
                with self.assertRaises(_SI):
                    p0_manifest._verify_branch_adopted_versions(
                        conn, rid1, non_ws_owner, {},
                        [{"role": "sequences_input", "artifact_ref": coh_xform.artifact_ref, "sha256": coh_xform.sha256, "bytes": coh_xform.bytes}],
                        capability="antibody-prep-developability@1", required_governed_roles=[],
                    )
                # 4) Required governed roles on workspace_steps: supplied unadopted succeeds (status != verified),
                #    Boltz2 embedded criteria works, missing criteria STILL fails, and formal adoption mismatch STILL fails!
                rec_gov = p0_manifest._verify_branch_adopted_versions(
                    conn, rid1, ws_owner, {},
                    [
                        {"role": "target_spec", "artifact_ref": ts_plain.artifact_ref, "sha256": ts_plain.sha256, "bytes": ts_plain.bytes},
                        {"role": "evaluation_criteria", "artifact_ref": ec_art.artifact_ref, "sha256": ec_art.sha256, "bytes": ec_art.bytes},
                    ],
                    capability="macrocycle-boltz2-cofold-eval@9", required_governed_roles=["target_spec", "evaluation_criteria"],
                )
                self.assertEqual(rec_gov["status"], "workspace_supplied_unadopted")
                self.assertNotEqual(rec_gov["status"], "verified")
                rec_emb = p0_manifest._verify_branch_adopted_versions(
                    conn, rid1, ws_owner, {},
                    [{"role": "target_spec", "artifact_ref": ts_embed.artifact_ref, "sha256": ts_embed.sha256, "bytes": ts_embed.bytes}],
                    capability="macrocycle-boltz2-cofold-eval@9", required_governed_roles=["target_spec", "evaluation_criteria"],
                )
                self.assertEqual(rec_emb["status"], "workspace_supplied_unadopted")
                self.assertTrue(any(c.get("supplied_via") == "embedded_in_target_spec" for c in rec_emb["checked_roles"]))
                with self.assertRaises(_SI):
                    p0_manifest._verify_branch_adopted_versions(
                        conn, rid1, ws_owner, {},
                        [{"role": "target_spec", "artifact_ref": ts_plain.artifact_ref, "sha256": ts_plain.sha256, "bytes": ts_plain.bytes}],
                        capability="macrocycle-boltz2-cofold-eval@9", required_governed_roles=["target_spec", "evaluation_criteria"],
                    )
                # Formal branch adoption on target_spec + workspace-supplied unadopted evaluation_criteria -> mixed (NOT verified),
                # while supplying wrong target_spec -> STILL refused!
                dec_art = svc.publish_bytes(
                    namespace=f"{rid1}/dec", rel_path="dec.json", kind="research_decision",
                    media_type="application/json", data=b"{}\n", run_id=rid1, actor="lead", origin="BACKEND",
                )
                with store.transaction(conn):
                    seat_routing.record_branch_adopted_versions(
                        conn, rid1, branch_id=f"ws_{rid1}",
                        decision_ref=dec_art.artifact_ref, event_id=1,
                        artifact_refs=[ts_plain.artifact_ref],
                    )
                rec_mix = p0_manifest._verify_branch_adopted_versions(
                    conn, rid1, ws_owner, {},
                    [
                        {"role": "target_spec", "artifact_ref": ts_plain.artifact_ref, "sha256": ts_plain.sha256, "bytes": ts_plain.bytes},
                        {"role": "evaluation_criteria", "artifact_ref": ec_art.artifact_ref, "sha256": ec_art.sha256, "bytes": ec_art.bytes},
                    ],
                    capability="macrocycle-boltz2-cofold-eval@9", required_governed_roles=["target_spec", "evaluation_criteria"],
                )
                self.assertEqual(rec_mix["status"], "mixed_adopted_and_workspace_supplied")
                with self.assertRaises(_SI):
                    p0_manifest._verify_branch_adopted_versions(
                        conn, rid1, ws_owner, {},
                        [
                            {"role": "target_spec", "artifact_ref": ts_embed.artifact_ref, "sha256": ts_embed.sha256, "bytes": ts_embed.bytes},
                            {"role": "evaluation_criteria", "artifact_ref": ec_art.artifact_ref, "sha256": ec_art.sha256, "bytes": ec_art.bytes},
                        ],
                        capability="macrocycle-boltz2-cofold-eval@9", required_governed_roles=["target_spec", "evaluation_criteria"],
                    )

                # --- (3B) Unified routing in workspace_steps + collapsed list_site_methods + catalog_index producers/autofill ---
                # 1) Bare family routing respects version_routing (meter-telemetry-ingest -> @2, NOT naive integer max @3!)
                resolved_meter = workspace_steps._ensure_capability_granted(conn, rid1, "meter-telemetry-ingest")
                self.assertEqual(resolved_meter, "meter-telemetry-ingest@2")
                # 2) Bare quarantined-only family refuses automatic selection, while explicit @1 remains selectable!
                q_only_index = {"active_methods": [{"capability_version": "mpnn-sequence-design@1", "provider": "p", "provider_sha256": "0" * 64}]}
                with patch("gx_core.plugins.static_catalog_index.build_index", return_value=q_only_index):
                    with self.assertRaises(_SI) as q_ctx:
                        workspace_steps._ensure_capability_granted(conn, rid2, "mpnn-sequence-design")
                    self.assertEqual((q_ctx.exception.details or {}).get("reason"), "no_verified_default_version")
                # Explicit @1 passes routing check (not quarantined-blocked when explicitly pinned)
                with patch("gx_core.plugins.static_catalog_index.build_index", return_value=q_only_index), \
                     patch.object(capability_views, "current", return_value={"active": {"mpnn-sequence-design@1"}, "revision": 1}):
                    self.assertEqual(workspace_steps._ensure_capability_granted(conn, rid2, "mpnn-sequence-design@1"), "mpnn-sequence-design@1")
                # Legacy workspace_api=0 still refuses ungranted site capability
                with self.assertRaises(_SD):
                    workspace_steps._ensure_capability_granted(conn, rid_leg, "antibody-prep-developability@1")

                # 3) list_site_methods collapses families BEFORE pagination, preserves all_versions=True & exact @ queries
                collapsed = workspace_steps.list_site_methods(limit=500, conn=conn, run_id=rid1)
                expanded = workspace_steps.list_site_methods(limit=500, all_versions=True, conn=conn, run_id=rid1)
                self.assertLess(len(collapsed), len(expanded))
                self.assertGreater(len(collapsed), 80)
                page2 = workspace_steps.list_site_methods(limit=5, offset=5, conn=conn, run_id=rid1)
                self.assertEqual([m["capability_version"] for m in page2], [m["capability_version"] for m in collapsed[5:10]])
                ab_list = workspace_steps.list_site_methods(query="antibody-prep-developability", conn=conn, run_id=rid1)
                self.assertEqual(len(ab_list), 1)
                self.assertTrue(bool(ab_list[0].get("objective")))
                self.assertIn("environment_readiness", ab_list[0])
                ab_slots = {s["role"]: s for s in ab_list[0]["inputs"]}
                self.assertEqual(ab_slots["structure"]["object_type"], "bio.structure/1")
                # 3b) Workstation RPC & SDK propagation for methods(offset=..., all_versions=...)
                ws_rpc = workstation.WorkstationSession(
                    conn, rid1, tmp / "ws_rpc_b3", actor="lead", blind=False,
                )
                try:
                    rpc_collapsed = ws_rpc._dispatch_rpc("methods", {"limit": 5, "offset": 5, "all_versions": False})
                    rpc_expanded = ws_rpc._dispatch_rpc("methods", {"limit": 500, "offset": 0, "all_versions": True})
                    self.assertEqual([m["capability_version"] for m in rpc_collapsed], [m["capability_version"] for m in collapsed[5:10]])
                    self.assertEqual(len(rpc_expanded), len(expanded))
                    self.assertIn("environment_readiness", rpc_collapsed[0])
                finally:
                    ws_rpc.close()

                # 4) catalog_index method detail: exact major-version produced_by_methods + conservative autofill
                rid_cat = v6_goal.start(
                    conn,
                    {
                        "project": "proj-b3",
                        "mode": "goal",
                        "objective": "Catalog producer & autofill check",
                        "workspace_api": 1,
                        "harness_policy": _hp.VERSION,
                        "discovery_policy": capability_views.DISCOVERY_POLICY,
                        "workspace": {"objective_scope": "run"},
                    },
                    run_key="b3-cat-check",
                    current=None,
                )["run_id"]
                cat_brief = json.loads(
                    conn.execute(
                        "SELECT c.snapshot_json FROM research_contexts c JOIN v6_decision_tasks d USING(context_ref) WHERE d.run_id=? LIMIT 1",
                        (rid_cat,),
                    ).fetchone()[0]
                )
                cat_inputs = json.loads(conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (rid_cat,)).fetchone()[0])["inputs"]
                # Rosetta@6 wants bio.target_spec/1 -> must NOT falsely list antibody-prep-developability@1 (emits /2)!
                det_ros = catalog_index.query(
                    conn, rid_cat, cat_brief,
                    {"kind": "method", "reference": "rosetta-interface-filter@6"}, cat_inputs,
                    available_tools=frozenset({"gx_run_step", "gx_query_catalog"}),
                )
                ros_ts_prods = [p["reference"] for p in (det_ros.get("produced_by_methods") or {}).get("target_spec", [])]
                self.assertNotIn("antibody-prep-developability@1", ros_ts_prods)
                # Conservative autofill on antibody-prep-developability@1: 1 unique bio.structure/1 -> autofilled; 2 -> NOT autofilled!
                st_a = svc.publish_bytes(
                    namespace=f"{rid_cat}/s1", rel_path="a.cif", kind="workspace_output",
                    media_type="chemical/x-cif", data=b"data_a\n", run_id=rid_cat, actor="lead", origin="HOST_PUT",
                    provenance={"object_type": "bio.structure/1"},
                )
                det_ab1 = catalog_index.query(
                    conn, rid_cat, cat_brief,
                    {"kind": "method", "reference": "antibody-prep-developability@1"}, cat_inputs,
                    available_tools=frozenset({"gx_run_step", "gx_query_catalog"}),
                )
                self.assertEqual(det_ab1["dispatch_example"]["arguments"]["inputs"]["structure"], st_a.artifact_ref)
                self.assertEqual(det_ab1["autofilled_inputs"]["structure"], st_a.artifact_ref)
                self.assertTrue(bool((det_ab1.get("spec") or {}).get("method", {}).get("objective")))
                self.assertIn("FASTA", str((det_ab1.get("spec") or {}).get("method", {}).get("mechanism") or ""))
                svc.publish_bytes(
                    namespace=f"{rid_cat}/s2", rel_path="b.cif", kind="workspace_output",
                    media_type="chemical/x-cif", data=b"data_b\n", run_id=rid_cat, actor="lead", origin="HOST_PUT",
                    provenance={"object_type": "bio.structure/1"},
                )
                det_ab2 = catalog_index.query(
                    conn, rid_cat, cat_brief,
                    {"kind": "method", "reference": "antibody-prep-developability@1"}, cat_inputs,
                    available_tools=frozenset({"gx_run_step", "gx_query_catalog"}),
                )
                self.assertTrue(det_ab2["dispatch_example"]["arguments"]["inputs"]["structure"].startswith("<"))
                self.assertNotIn("structure", det_ab2.get("autofilled_inputs") or {})

                # --- (3C-1) prior_runs diversified representative sampling ---
                # Publish duplicate fetched structure + newer internal decisions in rid1; rid2 brief MUST surface
                # the fetched structure & workspace data ahead of internal research_decision JSONs (deduping identical sha)!
                f1 = svc.publish_bytes(
                    namespace=f"{rid1}/fetch1", rel_path="6OGE.cif", kind="fetched_material",
                    media_type="chemical/x-cif", data=b"data_6oge\n", run_id=rid1, actor="lead", origin="INGEST",
                )
                svc.publish_bytes(
                    namespace=f"{rid1}/fetch2", rel_path="6OGE.cif", kind="fetched_material",
                    media_type="chemical/x-cif", data=b"data_6oge\n", run_id=rid1, actor="lead", origin="INGEST",
                )
                for idx_d in range(10):
                    svc.publish_bytes(
                        namespace=f"{rid1}/dec_{idx_d}", rel_path=f"entry-{idx_d}.json", kind="research_decision",
                        media_type="application/json", data=f'{{"d":{idx_d}}}\n'.encode("utf-8"),
                        run_id=rid1, actor="lead", origin="BACKEND",
                    )
                ws_sum = workspace_objects.workstation_brief_summary(
                    conn, rid2, ws_dir=tmp / "ws_b3_sum", blind=False, sample_limit=6,
                )
                r1_entry = next(p for p in ws_sum["prior_runs"] if p["run_id"] == rid1)
                sample_names = [o["name"] for o in r1_entry["sample_objects"]]
                self.assertIn("6OGE.cif", sample_names)
                self.assertEqual(sample_names.count("6OGE.cif"), 1)
                self.assertTrue(all(o["kind"] != "research_decision" for o in r1_entry["sample_objects"]))
                self.assertTrue(any(o.get("origin") == "INGEST" for o in r1_entry["sample_objects"]))

                # --- (3D) End-to-end 2-step gx_run_step -> same-turn gx_save_recipe -> successor instantiate + rebind + grouping ---
                rid_w1 = v6_goal.start(
                    conn,
                    {
                        "project": "proj-b3",
                        "mode": "goal",
                        "objective": "Two-step workspace workflow save and reuse",
                        "workspace_api": 1,
                        "harness_policy": _hp.VERSION,
                        "discovery_policy": capability_views.DISCOVERY_POLICY,
                        "workspace": {"objective_scope": "run"},
                    },
                    run_key="b3-wf-r1",
                    current=None,
                )["run_id"]
                t_w1_row = conn.execute(
                    "SELECT t.task_id, c.snapshot_json FROM v6_decision_tasks t JOIN research_contexts c USING(context_ref) WHERE t.run_id=? LIMIT 1",
                    (rid_w1,),
                ).fetchone()
                brief_w1 = json.loads(t_w1_row["snapshot_json"])
                # workspace_api=1 Run Lead immediately has gx_save_recipe available for same-turn saving!
                self.assertIn(v6_recipes.SAVE, v6_native.lead_tool_names(brief_w1, conn=conn, run_id=rid_w1))
                # Execute real 2-step pipeline (meter-telemetry-ingest@3 -> meter-energy-balance@3) via workspace_steps!
                ws_root_w1 = tmp / "ws_wf_r1"
                (ws_root_w1 / "work").mkdir(parents=True, exist_ok=True)
                w1_win = {"start": "2026-01-01T00:00:00Z", "end": "2026-01-01T02:00:00Z"}
                raw_json = ws_root_w1 / "work" / "raw.json"
                raw_json.write_text(json.dumps({
                    "site_id": "site_b3", "unit": "kWh", "window": w1_win,
                    "expected_channels": ["hvac", "lab"], "reported_loss_kwh": 0.0,
                    "intervals": [
                        {"ts": "2026-01-01T00:00:00Z", "main_kwh": 100.0, "submeters": {"hvac": 60.0, "lab": 38.0}},
                        {"ts": "2026-01-01T01:00:00Z", "main_kwh": 100.0, "submeters": {"hvac": 60.0, "lab": 38.0}},
                    ],
                }), encoding="utf-8")
                spec_json = ws_root_w1 / "work" / "spec.json"
                spec_json.write_text(json.dumps({
                    "site_id": "site_b3", "unit": "kWh", "window": w1_win,
                    "expected_channels": ["hvac", "lab"], "tolerance_kwh": 5.0,
                }), encoding="utf-8")
                step1 = workspace_steps.submit_step(
                    conn, rid_w1, capability="meter-telemetry-ingest@3",
                    inputs={"raw_telemetry": str(raw_json)}, parameters={}, op_id="wf-step-1",
                    root_dir=ws_root_w1, wait=True, timeout_s=60.0,
                )
                self.assertIn(step1["status"], ("SUCCEEDED", "REUSED"), step1)
                bound_meter_prov = step1.get("provider")
                self.assertTrue(isinstance(bound_meter_prov, str) and bound_meter_prov.startswith("org.gx.meter-energy-audit@"), step1)
                # R4 replay provider matrix (Architect R3 P1 / Codex2 R3 P1 / Codex#1 R3 P1-2):
                # 1) Omitting provider replays identically; 2) Passing exact bound provider replays identically;
                # 3) Passing conflicting provider on SAME op_id raises SchemaInvalid without creating any new node/job!
                step1_rep_none = workspace_steps.submit_step(
                    conn, rid_w1, capability="meter-telemetry-ingest@3",
                    inputs={"raw_telemetry": str(raw_json)}, parameters={}, op_id="wf-step-1",
                    root_dir=ws_root_w1, wait=True, timeout_s=60.0,
                )
                self.assertEqual(step1_rep_none["node_id"], step1["node_id"])
                self.assertEqual(step1_rep_none.get("provider"), bound_meter_prov)
                step1_rep_same = workspace_steps.submit_step(
                    conn, rid_w1, capability="meter-telemetry-ingest@3", provider=bound_meter_prov,
                    inputs={"raw_telemetry": str(raw_json)}, parameters={}, op_id="wf-step-1",
                    root_dir=ws_root_w1, wait=True, timeout_s=60.0,
                )
                self.assertEqual(step1_rep_same["node_id"], step1["node_id"])
                nodes_before_bad = conn.execute("SELECT COUNT(*) FROM v6_nodes WHERE run_id=?", (rid_w1,)).fetchone()[0]
                jobs_before_bad = conn.execute("SELECT COUNT(*) FROM jobs WHERE run_id=?", (rid_w1,)).fetchone()[0]
                with self.assertRaises(_SI) as rep_bad_ctx:
                    workspace_steps.submit_step(
                        conn, rid_w1, capability="meter-telemetry-ingest@3", provider="org.gx.meter-energy-audit@1.2.0",
                        inputs={"raw_telemetry": str(raw_json)}, parameters={}, op_id="wf-step-1",
                        root_dir=ws_root_w1, wait=True, timeout_s=60.0,
                    )
                self.assertEqual((rep_bad_ctx.exception.details or {}).get("reason"), "workspace_step_provider_conflict")
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM v6_nodes WHERE run_id=?", (rid_w1,)).fetchone()[0], nodes_before_bad)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM jobs WHERE run_id=?", (rid_w1,)).fetchone()[0], jobs_before_bad)
                # Historical receipt fallback (without saved `provider` key) recovers provider from sealed manifest / binding!
                legacy_prov = workspace_steps._recorded_step_provider_readonly(
                    conn, rid_w1, {"node_id": step1["node_id"], "capability": "meter-telemetry-ingest@3"},
                )
                self.assertEqual(legacy_prov, bound_meter_prov)
                # Codex#1 R4 P1: revision-0 admission manifest using `execution_provider.provider` (without `goal_capability`)
                # MUST recover the executed provider even when the capability was later withdrawn & an alternate option existed!
                from gx_core.plugins import goal as _goal_r5
                self.assertEqual(
                    _goal_r5._frozen_admission_binding({
                        "execution_provider": {"provider": {"id": "org.gx.protein", "version": "0.2.0", "sha256": "a" * 64}},
                    })[0].version,
                    "0.2.0",
                )
                cur_w1_adm = conn.execute(
                    "SELECT m.admission_json, n.job_id FROM v6_nodes n JOIN p0_execution_manifests m USING(job_id) "
                    "WHERE n.run_id=? AND n.node_id=?",
                    (rid_w1, step1["node_id"]),
                ).fetchone()
                self.assertIsNotNone(cur_w1_adm)
                adm_rev0 = json.loads(cur_w1_adm["admission_json"])
                adm_rev0.pop("goal_capability", None)
                adm_rev0.pop("module_capability", None)
                adm_rev0["execution_provider"] = {
                    "provider": {"id": "org.gx.protein", "version": "0.2.0", "sha256": "a" * 64},
                }
                with patch.object(
                    workspace_steps, "run_bound_providers",
                    return_value={"meter-telemetry-ingest@3": "org.gx.protein@0.1.0-v6.1"},
                ):
                    with store.transaction(conn):
                        conn.execute(
                            "UPDATE p0_execution_manifests SET admission_json=? WHERE job_id=?",
                            (json.dumps(adm_rev0), cur_w1_adm["job_id"]),
                        )
                    try:
                        self.assertEqual(
                            workspace_steps._recorded_step_provider_readonly(
                                conn, rid_w1, {"node_id": step1["node_id"], "capability": "meter-telemetry-ingest@3"},
                            ),
                            "org.gx.protein@0.2.0",
                        )
                    finally:
                        with store.transaction(conn):
                            conn.execute(
                                "UPDATE p0_execution_manifests SET admission_json=? WHERE job_id=?",
                                (cur_w1_adm["admission_json"], cur_w1_adm["job_id"]),
                            )
                s1_raw_ref = step1["resolutions"][0]["artifact_ref"]
                s1_out_ref = next(iter(step1["outputs"].values()))["artifact_ref"]
                step2 = workspace_steps.submit_step(
                    conn, rid_w1, capability="meter-energy-balance@3",
                    inputs={"telemetry_series": s1_out_ref, "meter_spec": str(spec_json)}, parameters={}, op_id="wf-step-2",
                    root_dir=ws_root_w1, wait=True, timeout_s=60.0,
                )
                self.assertIn(step2["status"], ("SUCCEEDED", "REUSED"), step2)
                s2_spec_ref = next(r["artifact_ref"] for r in step2["resolutions"] if r.get("role") == "meter_spec")
                # Same-turn real gx_save_recipe (authorize + prepare + publish) using Turn 0 snapshot (before any refresh)!
                from gx_core.p0 import roots as _p0_roots
                _rt_w1 = _p0_roots.Roots(conn, run_id=rid_w1, cwd=tmp / "ws_wf_r1_rt")
                claimed_w1 = _rt_w1._claim(t_w1_row["task_id"])
                with store.transaction(conn):
                    conn.execute("UPDATE p0_roots SET thread_id='thr-b3-w1', state='bound' WHERE root_key=?", (claimed_w1["root_key"],))
                    conn.execute("UPDATE leases SET principal='thr-b3-w1' WHERE lease_id=?", (claimed_w1["lease_id"],))
                    conn.execute(
                        "INSERT INTO p0_root_deliveries(run_id, event_id, thread_id, client_id, text_sha256, human, interrupt, state, method, turn_id) "
                        "VALUES(?,?,?,?,?,0,0,'acknowledged','turn/start','trn-b3-w1')",
                        (rid_w1, f"start:{claimed_w1['root_key']}", "thr-b3-w1", "cli-w1", "0" * 64),
                    )
                _rt_w1._allow_refs(claimed_w1["root_key"], [s1_raw_ref, s1_out_ref, s2_spec_ref])
                save_args = {
                    "title": "Meter Ingest and Energy Balance",
                    "nodes": [
                        {"slot": "ingest", "node_id": step1["node_id"]},
                        {"slot": "balance", "node_id": step2["node_id"]},
                    ],
                    "inputs": [
                        {"name": "raw_telemetry", "artifact_ref": s1_raw_ref},
                        {"name": "meter_spec", "artifact_ref": s2_spec_ref},
                    ],
                }
                ident_w1 = {"run_id": rid_w1, "task_id": t_w1_row["task_id"], "lease_id": claimed_w1["lease_id"], "thread_id": "thr-b3-w1", "turn_id": "trn-b3-w1", "call_id": "cll-b3-w1"}
                v6_recipes.authorize(conn, ident_w1, v6_recipes.SAVE, save_args)
                defn_wf, srcs_wf = v6_recipes.prepare(conn, rid_w1, save_args)
                saved_wf = v6_recipes.publish(conn, rid_w1, defn_wf, srcs_wf)
                self.assertEqual(len(defn_wf["steps"]), 2)

                with store.transaction(conn):
                    conn.execute("UPDATE v6_goals SET status='CLOSED' WHERE run_id=?", (rid_w1,))
                    conn.execute("UPDATE runs SET status='STOPPED' WHERE run_id=?", (rid_w1,))

                # Successor Run 2: inspect saved 2-step recipe via catalog_index (strictly read-only!) AND instantiate it!
                rid_w2 = v6_goal.start(
                    conn,
                    {
                        "project": "proj-b3",
                        "mode": "goal",
                        "objective": "Reuse saved two-step meter workflow on new telemetry",
                        "workspace_api": 1,
                        "harness_policy": _hp.VERSION,
                        "discovery_policy": capability_views.DISCOVERY_POLICY,
                        "workspace": {"objective_scope": "run"},
                    },
                    run_key="b3-wf-r2",
                    current=None,
                )["run_id"]
                t_w2_row = conn.execute(
                    "SELECT t.task_id, c.snapshot_json FROM v6_decision_tasks t JOIN research_contexts c USING(context_ref) WHERE t.run_id=? LIMIT 1",
                    (rid_w2,),
                ).fetchone()
                brief_w2 = json.loads(t_w2_row["snapshot_json"])
                inp_w2 = json.loads(conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (rid_w2,)).fetchone()[0])["inputs"]
                ev_before = conn.execute("SELECT MAX(event_id) FROM events WHERE run_id=?", (rid_w2,)).fetchone()[0]
                nodes_before = conn.execute("SELECT COUNT(*) FROM v6_nodes WHERE run_id=?", (rid_w2,)).fetchone()[0]
                det_rec = catalog_index.query(
                    conn, rid_w2, brief_w2,
                    {"kind": "recipe", "reference": saved_wf["reference"]}, inp_w2,
                    can_instantiate_recipe=True,
                    available_tools=frozenset({"gx_run_step", "gx_query_catalog", "gx_instantiate_recipe", "gx_decide_revision"}),
                )
                # Strictly read-only preview: zero events or nodes written!
                self.assertEqual(conn.execute("SELECT MAX(event_id) FROM events WHERE run_id=?", (rid_w2,)).fetchone()[0], ev_before)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM v6_nodes WHERE run_id=?", (rid_w2,)).fetchone()[0], nodes_before)
                ws_plan = det_rec.get("workflow_steps_plan")
                self.assertIsNotNone(ws_plan)
                self.assertTrue(ws_plan["read_only_preview"])
                self.assertEqual(len(ws_plan["steps"]), 2)
                self.assertTrue(all(s["can_run_via_gx_run_step"] for s in ws_plan["steps"]))
                self.assertEqual(ws_plan["steps"][0]["gx_run_step"]["tool"], "gx_run_step")

                # Instantiate saved 2-step recipe in Run 2 with cross-run imported inputs -> emits BOTH ops AND workflow_steps_plan!
                imp_w2_raw = workspace_objects.import_cross_run_ref(
                    conn, rid_w2, rid_w1, s1_raw_ref, actor="lead",
                )
                imp_w2_spec = workspace_objects.import_cross_run_ref(
                    conn, rid_w2, rid_w1, s2_spec_ref, actor="lead",
                )
                workspace_steps._ensure_capability_granted(conn, rid_w2, "meter-telemetry-ingest@3")
                workspace_steps._ensure_capability_granted(conn, rid_w2, "meter-energy-balance@3")
                inst_ans = v6_recipes.instantiate(
                    conn, rid_w2,
                    {
                        "recipe": saved_wf["reference"],
                        "digest": saved_wf["digest"],
                        "branch": "local:wf-rebind",
                        "prefix": "r2",
                        "inputs": {"raw_telemetry": imp_w2_raw, "meter_spec": imp_w2_spec},
                    },
                    visible_refs={imp_w2_raw, imp_w2_spec},
                )
                self.assertIn("workflow_steps_plan", inst_ans)
                self.assertTrue(inst_ans["workflow_steps_plan"]["all_steps_runnable_via_gx_run_step"])
                self.assertEqual(inst_ans["workflow_steps_plan"]["steps"][0]["gx_run_step"]["arguments"]["inputs"]["raw_telemetry"], imp_w2_raw)
                # Codex2 P1 E2E: independent_repeat=True marks workflow_steps_plan non-runnable & directs to ops!
                inst_rep = v6_recipes.instantiate(
                    conn, rid_w2,
                    {
                        "recipe": saved_wf["reference"],
                        "digest": saved_wf["digest"],
                        "branch": "local:wf-rebind-repeat",
                        "prefix": "r2rep",
                        "independent_repeat": True,
                        "inputs": {"raw_telemetry": imp_w2_raw, "meter_spec": imp_w2_spec},
                    },
                    visible_refs={imp_w2_raw, imp_w2_spec},
                )
                self.assertTrue(all(op.get("independent_repeat") is True for op in inst_rep["ops"]))
                self.assertFalse(inst_rep["workflow_steps_plan"]["all_steps_runnable_via_gx_run_step"])
                self.assertEqual(inst_rep["workflow_steps_plan"].get("recommended_path"), "ops")
                self.assertTrue(all("independent_repeat" in (s.get("non_run_step_reasons") or ()) for s in inst_rep["workflow_steps_plan"]["steps"]))
                # Execute Step 1 + Step 2 in Run 2 from the plan, then modify ONLY Step 2 (new spec tolerance) -> Step 1 unchanged (M4)!
                ws_root_w2 = tmp / "ws_wf_r2"
                (ws_root_w2 / "work").mkdir(parents=True, exist_ok=True)
                r2_s1 = workspace_steps.submit_step(
                    conn, rid_w2, capability="meter-telemetry-ingest@3",
                    inputs={"raw_telemetry": imp_w2_raw}, parameters={}, op_id="r2-ingest",
                    root_dir=ws_root_w2, wait=True, timeout_s=60.0,
                )
                self.assertIn(r2_s1["status"], ("SUCCEEDED", "REUSED"), r2_s1)
                r2_s1_out = next(iter(r2_s1["outputs"].values()))["artifact_ref"]
                spec_w2_tight = ws_root_w2 / "work" / "spec_tight.json"
                spec_w2_tight.write_text(json.dumps({
                    "site_id": "site_b3", "unit": "kWh", "window": w1_win,
                    "expected_channels": ["hvac", "lab"], "tolerance_kwh": 1.0,
                }), encoding="utf-8")
                r2_s2 = workspace_steps.submit_step(
                    conn, rid_w2, capability="meter-energy-balance@3",
                    inputs={"telemetry_series": r2_s1_out, "meter_spec": str(spec_w2_tight)}, parameters={}, op_id="r2-balance-tight",
                    root_dir=ws_root_w2, wait=True, timeout_s=60.0,
                )
                self.assertIn(r2_s2["status"], ("SUCCEEDED", "REUSED"), r2_s2)
                # Confirm Step 1 node was never re-run (only 1 ingest job in rid_w2!) and advisory preview sees same-run Step 1 output!
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM jobs WHERE run_id=? AND capability_id='meter-telemetry-ingest'", (rid_w2,)).fetchone()[0],
                    1,
                )
                det_rec_after = catalog_index.query(
                    conn, rid_w2, brief_w2,
                    {"kind": "recipe", "reference": saved_wf["reference"]}, inp_w2,
                    can_instantiate_recipe=True,
                    available_tools=frozenset({"gx_run_step", "gx_query_catalog", "gx_instantiate_recipe", "gx_decide_revision"}),
                )
                self.assertTrue(bool(det_rec_after["workflow_steps_plan"]["steps"][0].get("same_run_existing_outputs")))

                # Codex2 R2 P1 + Codex#1 R2 P1-3: disabling step 1 (meter-telemetry-ingest@3) via capability_views.change
                # marks ONLY ingest non-runnable (`explicitly_disabled`) in detail & slice(['ingest']), while slice(['balance'])
                # stays editable & runnable (`all_steps_runnable_via_gx_run_step=True`), with 0 DB writes during preview!
                cur_w2 = capability_views.current(conn, rid_w2)
                capability_views.change(
                    conn, rid_w2, disable="meter-telemetry-ingest@3",
                    expected_revision=cur_w2["revision"], request_id="b3r3-disable-ingest", actor="lead",
                )
                chg_before = conn.total_changes
                det_dis = catalog_index.query(
                    conn, rid_w2, brief_w2,
                    {"kind": "recipe", "reference": saved_wf["reference"]}, inp_w2,
                    can_instantiate_recipe=True,
                    available_tools=frozenset({"gx_run_step", "gx_query_catalog", "gx_instantiate_recipe", "gx_decide_revision"}),
                )
                sl_ing = catalog_index.query(
                    conn, rid_w2, brief_w2,
                    {"kind": "recipe", "reference": saved_wf["reference"], "slice_steps": ["ingest"]}, inp_w2,
                    can_instantiate_recipe=True,
                    available_tools=frozenset({"gx_run_step", "gx_query_catalog", "gx_instantiate_recipe", "gx_decide_revision"}),
                )
                sl_bal = catalog_index.query(
                    conn, rid_w2, brief_w2,
                    {"kind": "recipe", "reference": saved_wf["reference"], "slice_steps": ["balance"]}, inp_w2,
                    can_instantiate_recipe=True,
                    available_tools=frozenset({"gx_run_step", "gx_query_catalog", "gx_instantiate_recipe", "gx_decide_revision"}),
                )
                self.assertEqual(conn.total_changes, chg_before)
                self.assertFalse(det_dis["workflow_steps_plan"]["all_steps_runnable_via_gx_run_step"])
                det_by_slot = {s["slot"]: s for s in det_dis["workflow_steps_plan"]["steps"]}
                self.assertFalse(det_by_slot["ingest"]["can_run_via_gx_run_step"])
                self.assertIn("explicitly_disabled", det_by_slot["ingest"]["non_run_step_reasons"])
                self.assertTrue(det_by_slot["balance"]["can_run_via_gx_run_step"])
                self.assertFalse(sl_ing["workflow_steps_plan"]["all_steps_runnable_via_gx_run_step"])
                self.assertIn("explicitly_disabled", sl_ing["workflow_steps_plan"]["steps"][0]["non_run_step_reasons"])
                self.assertTrue(sl_bal["workflow_steps_plan"]["all_steps_runnable_via_gx_run_step"])
                self.assertTrue(sl_bal["workflow_steps_plan"]["steps"][0]["can_run_via_gx_run_step"])

                # Test recipe_views.group_auto_candidate_recipe_rows directly on 3 identical-interface parameter variants:
                base_def = {
                    "schema": "gx.research-recipe/4",
                    "inputs": {"structure": {"kind": "fetched_material", "media_type": "chemical/x-cif"}},
                    "steps": [{"slot": "s1", "capability": "antibody-prep-developability@1", "method_digest": "a" * 64,
                               "inputs": [{"input": "structure"}], "outputs": [{"name": "out.json", "nature": "analysis"}],
                               "depends_on": [], "parameters": {"heavy_chain": "B"}}],
                    "provider_pins": {},
                }
                fake_defs = {}
                fake_rows = []
                for idx_v, hc in enumerate(("B", "D", "F")):
                    d_v = {**base_def, "reference": f"prior-cand-ab-{idx_v}@v-{idx_v}",
                           "steps": [{**base_def["steps"][0], "parameters": {"heavy_chain": hc}}]}
                    dig_v = f"{idx_v}" * 64
                    fake_defs[(d_v["reference"], dig_v)] = d_v
                    fake_rows.append({
                        "reference": d_v["reference"], "digest": dig_v, "kind": "recipe",
                        "title": "Prior workflow candidate: antibody-prep-developability@1",
                        "candidate_only": True, "methods": {"s1": "antibody-prep-developability@1"},
                        "inputs": base_def["inputs"],
                    })
                grouped = recipe_views.group_auto_candidate_recipe_rows(fake_rows, fake_defs)
                self.assertEqual(len(grouped), 1)
                self.assertEqual(grouped[0]["variant_count"], 3)
                self.assertEqual(grouped[0]["step_count"], 1)
                self.assertEqual(grouped[0]["steps_summary"], ["antibody-prep-developability@1"])
                self.assertEqual(len(grouped[0]["variant_references"]), 2)
            finally:
                conn.close()

    def test_17_phase24_batch3_r2_panel_audit_regressions(self):
        """Regression coverage for all 8 P1 findings from the 4-brain Batch 3 R1 code audit:
        - Codex#1 P1-1: cross-run import recursively verifies source-run lineage (blocks forged JOB_OUTPUT).
        - Codex#1 P1-2: same plain target_spec supplied as evaluation_criteria without embedded criteria is rejected.
        - Architect P1-2: multi-provider pin honors Goal bound_options regardless of row order and refuses ambiguous pins.
        - Codex#1 P1-3: workspace routing preserves frozen pi_method_groups (af3-fold@3) and Run-aware list_site_methods.
        - Architect P1-1 / Codex#1 P1-4: empty module vis_refs never leaks another module's private node/job/result_ref.
        - Architect P1-3: pinned_deployment_missing card marks workflow_steps_plan non-runnable while staying editable.
        - Codex#1 P1-5: public catalog detail/slice workflow_steps_plan never discloses private saved parameters.
        - Codex2 P1 / Codex#1 P1-6: independent_repeat & already-bound staged steps are faithfully projected in plan.
        """
        from gx_core.p0 import (
            capability_views,
            catalog_index,
            harness_policy as _hp,
            manifest as p0_manifest,
            recipe_views,
            v6_recipes,
        )
        from gx_core.errors import SchemaInvalid as _SI

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            conn = self._open_db(tmp)
            try:
                rid1 = self._start_workspace_run(conn, run_key="b3r2-run1", project="proj-b3r2")
                rid2 = self._start_workspace_run(conn, run_key="b3r2-run2", project="proj-b3r2")
                svc = ArtifactService(conn)

                # Register workspace_steps rows for rid1 and rid2
                ws_a1 = svc.publish_bytes(
                    namespace=f"{rid1}/ws_st", rel_path="s.json", kind="workspace_step",
                    media_type="application/json", data=b"{}\n", run_id=rid1, actor="lead", origin="BACKEND",
                )
                ws_a2 = svc.publish_bytes(
                    namespace=f"{rid2}/ws_st", rel_path="s.json", kind="workspace_step",
                    media_type="application/json", data=b"{}\n", run_id=rid2, actor="lead", origin="BACKEND",
                )
                with store.transaction(conn):
                    conn.execute(
                        "INSERT INTO workspace_steps(run_id, op_id, request_sha, activity_ref, node_id, generation, created_at) "
                        "VALUES(?, 'op-r2-1', ?, ?, 'wsn_r2_1', 1, '2026-12-28T00:00:00Z')",
                        (rid1, "a" * 64, ws_a1.artifact_ref),
                    )
                    conn.execute(
                        "INSERT INTO workspace_steps(run_id, op_id, request_sha, activity_ref, node_id, generation, created_at) "
                        "VALUES(?, 'op-r2-2', ?, ?, 'wsn_r2_2', 1, '2026-12-28T00:00:00Z')",
                        (rid2, "b" * 64, ws_a2.artifact_ref),
                    )
                ws_owner1 = {"kind": "graph_node", "node_id": "wsn_r2_1", "branch_id": f"ws_{rid1}"}
                ws_owner2 = {"kind": "graph_node", "node_id": "wsn_r2_2", "branch_id": f"ws_{rid2}"}

                # 1) Codex#1 P1-1: forged JOB_OUTPUT cohort imported cross-run into rid2 MUST still fail closed!
                coh_bytes = json.dumps({"schema": "gx.candidate_cohort/4", "candidates": [{"id": "c1", "sequence": "EVQLVES"}]}).encode("utf-8")
                forged_r1 = svc.publish_bytes(
                    namespace=f"{rid1}/forged_coh", rel_path="forged.json", kind="candidate_cohort",
                    media_type="application/json", data=coh_bytes, run_id=rid1, job_id="gxj_does_not_exist",
                    actor="lead", origin="JOB_OUTPUT", provenance={"object_type": "bio.candidate_cohort/4"},
                )
                forged_imp_r2 = workspace_objects.import_cross_run_ref(conn, rid2, rid1, forged_r1.artifact_ref, actor="lead")
                with self.assertRaises(_SI):
                    p0_manifest._verify_branch_adopted_versions(
                        conn, rid2, ws_owner2, {},
                        [{"role": "sequences_input", "artifact_ref": forged_imp_r2, "sha256": forged_r1.sha256, "bytes": forged_r1.bytes}],
                        capability="antibody-prep-developability@1", required_governed_roles=[],
                    )
                # Legitimate HOST_PUT cohort imported cross-run succeeds with chained source_lineage!
                legit_r1 = svc.publish_bytes(
                    namespace=f"{rid1}/legit_coh", rel_path="legit.json", kind="workspace_output",
                    media_type="application/json", data=coh_bytes, run_id=rid1, actor="lead", origin="HOST_PUT",
                    provenance={"object_type": "bio.candidate_cohort/4"},
                )
                legit_imp_r2 = workspace_objects.import_cross_run_ref(conn, rid2, rid1, legit_r1.artifact_ref, actor="lead")
                imp_rec = p0_manifest._verify_branch_adopted_versions(
                    conn, rid2, ws_owner2, {},
                    [{"role": "sequences_input", "artifact_ref": legit_imp_r2, "sha256": legit_r1.sha256, "bytes": legit_r1.bytes}],
                    capability="antibody-prep-developability@1", required_governed_roles=[],
                )
                self.assertEqual(imp_rec["checked_lineage_inputs"][0]["lineage_status"], "cross_run_imported_cohort")
                self.assertEqual(imp_rec["checked_lineage_inputs"][0]["source_lineage"]["lineage_status"], "workspace_authored_cohort")

                # 2) Codex#1 P1-2: plain target_spec (NO embedded evaluation_criteria) supplied under BOTH roles MUST fail!
                plain_ts = svc.publish_bytes(
                    namespace=f"{rid1}/plain_ts", rel_path="plain_ts.json", kind="workspace_output",
                    media_type="application/json",
                    data=json.dumps({"schema": "gx.target_spec/1", "receptor_chains": ["A"]}).encode("utf-8"),
                    run_id=rid1, actor="lead", origin="HOST_PUT", provenance={"object_type": "bio.target_spec/1"},
                )
                with self.assertRaises(_SI):
                    p0_manifest._verify_branch_adopted_versions(
                        conn, rid1, ws_owner1, {},
                        [
                            {"role": "target_spec", "artifact_ref": plain_ts.artifact_ref, "sha256": plain_ts.sha256, "bytes": plain_ts.bytes},
                            {"role": "evaluation_criteria", "artifact_ref": plain_ts.artifact_ref, "sha256": plain_ts.sha256, "bytes": plain_ts.bytes},
                        ],
                        capability="macrocycle-boltz2-cofold-eval@9",
                        required_governed_roles=["target_spec", "evaluation_criteria"],
                    )

                # 3) Architect P1-2: multi-provider pin honors Goal bound_options regardless of row order & refuses ambiguous pins!
                row_a = {"capability_version": "dual-prov-cap@1", "provider": "pkg-a@1.0.0", "provider_sha256": "a" * 64, "portable_sha256": "1" * 64}
                row_b = {"capability_version": "dual-prov-cap@1", "provider": "pkg-b@1.0.0", "provider_sha256": "b" * 64, "portable_sha256": "2" * 64}
                # (a) Without Goal provider pin -> refuses with needs_exact_provider
                with patch("gx_core.plugins.static_catalog_index.build_index", return_value={"active_methods": [row_a, row_b]}):
                    with self.assertRaises(_SI) as mp_ctx:
                        workspace_steps._ensure_capability_granted(conn, rid1, "dual-prov-cap@1")
                    self.assertEqual((mp_ctx.exception.details or {}).get("reason"), "needs_exact_provider")
                # (b) With Goal bound_options pinning pkg-b@1.0.0 -> BOTH [row_a, row_b] and [row_b, row_a] pass pkg-b@1.0.0!
                bound_b = {"dual-prov-cap@1": {"method": "dual-prov-cap@1", "provider": "pkg-b@1.0.0", "provider_digest": "b" * 64, "digest": "2" * 64}}
                for order in ([row_a, row_b], [row_b, row_a]):
                    captured = {}
                    def _fake_change(_conn, _rid, **kw):
                        captured.update(kw)
                        return {"revision": 1}
                    with patch("gx_core.plugins.static_catalog_index.build_index", return_value={"active_methods": order}), \
                         patch.object(capability_views, "bound_options", return_value=bound_b), \
                         patch.object(capability_views, "current", return_value={"active": {}, "revision": 0}), \
                         patch.object(capability_views, "change", side_effect=_fake_change):
                        self.assertEqual(workspace_steps._ensure_capability_granted(conn, rid1, "dual-prov-cap@1"), "dual-prov-cap@1")
                    self.assertEqual(captured.get("provider"), "pkg-b@1.0.0")
                    self.assertEqual(captured.get("expected_provider_digest"), "b" * 64)

                # 4) Codex#1 P1-3: frozen pi_method_groups preserved & Run-aware list_site_methods matches bare dispatch!
                rid_af = v6_goal.start(
                    conn,
                    {
                        "project": "proj-b3r2",
                        "mode": "goal",
                        "objective": "AF3 frozen group routing & MPNN withdrawal check",
                        "workspace_api": 1,
                        "harness_policy": _hp.VERSION,
                        "discovery_policy": capability_views.DISCOVERY_POLICY,
                        "workspace": {"objective_scope": "run"},
                        "capabilities": ["af3-fold@3"],
                    },
                    run_key="b3r2-af3-routing",
                    current=None,
                )["run_id"]
                self.assertEqual(workspace_steps._ensure_capability_granted(conn, rid_af, "af3-fold"), "af3-fold@3")
                af_listed = workspace_steps.list_site_methods(query="af3-fold", conn=conn, run_id=rid_af)
                self.assertTrue(any(m["capability_version"] == "af3-fold@3" for m in af_listed))
                # Withdraw mpnn-sequence-design@5 in rid_af -> browser recommends @4 (matching bare dispatch), explicit @5 shows disabled!
                with store.transaction(conn):
                    store.append_event(
                        conn, run_id=rid_af, kind=capability_views.EVENT, actor="lead",
                        subject_kind="capability", subject_id="mpnn-sequence-design@5",
                        payload={"disabled": "mpnn-sequence-design@5", "revision": 99},
                    )
                mpnn_listed = workspace_steps.list_site_methods(query="mpnn-sequence-design", conn=conn, run_id=rid_af)
                self.assertEqual([m["capability_version"] for m in mpnn_listed], ["mpnn-sequence-design@4"])
                mpnn_exact = workspace_steps.list_site_methods(query="mpnn-sequence-design@5", conn=conn, run_id=rid_af)
                self.assertEqual(len(mpnn_exact), 1)
                self.assertEqual(mpnn_exact[0].get("run_status"), "disabled")

                # 5) Architect P1-1 / Codex#1 P1-4: empty module vis_refs NEVER leaks foreign module node/job/result_ref!
                mod_a_out = svc.publish_bytes(
                    namespace=f"{rid1}/mod_a", rel_path="secret_a.json", kind="analysis_output",
                    media_type="application/json", data=b'{"secret":1}\n', run_id=rid1, actor="mod_a", origin="JOB_OUTPUT",
                )
                mod_dec = svc.publish_bytes(
                    namespace=f"{rid1}/mod_dec", rel_path="dec.json", kind="research_decision",
                    media_type="application/json", data=b"{}\n", run_id=rid1, actor="lead", origin="BACKEND",
                )
                t_r1 = conn.execute(
                    "SELECT task_id, context_ref FROM v6_decision_tasks WHERE run_id=? LIMIT 1", (rid1,),
                ).fetchone()
                b_r1 = conn.execute("SELECT budget_ref FROM budgets WHERE run_id=? LIMIT 1", (rid1,)).fetchone()
                gv_r1 = conn.execute(
                    "SELECT COALESCE(MAX(version), 0) FROM v6_graph_versions WHERE run_id=?", (rid1,),
                ).fetchone()[0]
                with store.transaction(conn):
                    if gv_r1 == 0:
                        gv_r1 = 1
                        conn.execute(
                            "INSERT INTO v6_graph_versions(run_id, version, sha256, parent_sha, graph_json, decision_ref) "
                            "VALUES(?, 1, ?, NULL, '{}', ?)",
                            (rid1, "0" * 64, mod_dec.artifact_ref),
                        )
                    for mid, br in (("mod_a", "br_mod_a"), ("mod_b", "br_mod_b")):
                        conn.execute(
                            "INSERT INTO v6_branches(branch_id, run_id, decision_ref, spec_json, status) "
                            "VALUES(?, ?, ?, '{}', 'OPEN')",
                            (br, rid1, mod_dec.artifact_ref),
                        )
                        conn.execute(
                            "INSERT INTO v62_modules(module_instance_id, run_id, scope, branch_id, module_id, module_version, "
                            "goal_version, round, focus, expected_delivery, status, parent_task_id, parent_context_ref, "
                            "open_key, request_sha256, receipt_json, grant_json, budget_ref, budget_json, snapshot_json, wake_json) "
                            "VALUES(?, ?, ?, ?, 'm', '1', 1, 1, 'f', 'd', 'OPEN', ?, ?, ?, ?, '{}', '{}', ?, '{}', '{}', '{}')",
                            (mid, rid1, f"module:{mid}", br, t_r1["task_id"], t_r1["context_ref"], f"ok-{mid}", "1" * 64, b_r1["budget_ref"]),
                        )
                    conn.execute(
                        "INSERT INTO v6_nodes(node_id, run_id, branch_id, version, decision_ref, spec_json, operation_key, status, job_id, result_ref) "
                        "VALUES('gxn_secret_a', ?, 'br_mod_a', ?, ?, ?, 'op_secret_a', 'SUCCEEDED', NULL, ?)",
                        (rid1, gv_r1, mod_dec.artifact_ref, json.dumps({"capability": "meter-telemetry-ingest@3"}), mod_a_out.artifact_ref),
                    )
                brief_mod_b = {"scope": "module:mod_b", "evidence_refs": [], "nodes": []}
                leaked_empty = catalog_index._same_run_reusable_outputs_readonly(conn, rid1, brief_mod_b, materials=[])
                self.assertEqual(leaked_empty, {})
                brief_mod_b_extra = {"scope": "module:mod_b", "evidence_refs": [legit_r1.artifact_ref], "nodes": []}
                leaked_extra = catalog_index._same_run_reusable_outputs_readonly(conn, rid1, brief_mod_b_extra, materials=[])
                self.assertEqual(leaked_extra, {})
                # Own-branch node IS visible to module A itself!
                brief_mod_a = {"scope": "module:mod_a", "evidence_refs": [mod_a_out.artifact_ref], "nodes": []}
                own_a = catalog_index._same_run_reusable_outputs_readonly(conn, rid1, brief_mod_a, materials=[])
                self.assertIn("meter-telemetry-ingest@3", own_a)
                self.assertEqual(own_a["meter-telemetry-ingest@3"][0]["node_id"], "gxn_secret_a")

                # 6) Architect P1-3: pinned_deployment_missing marks plan step non-runnable while staying editable!
                one_step_def = {
                    "schema": "gx.research-recipe/4",
                    "inputs": {"raw_telemetry": {"kind": "raw_telemetry"}},
                    "steps": [{
                        "slot": "ingest",
                        "capability": "meter-telemetry-ingest@3",
                        "method_digest": "d" * 64,
                        "inputs": [{"input": "raw_telemetry"}],
                        "input_role_order": ["raw_telemetry"],
                        "outputs": [{"name": "series.json", "nature": "analysis"}],
                        "depends_on": [],
                        "parameters": {"secret_note": "PRIVATE_PARAM_PROBE_773"},
                    }],
                    "provider_pins": {"meter-telemetry-ingest@3": None},
                }
                missing_card = {
                    "kind": "method",
                    "reference": "meter-telemetry-ingest@3",
                    "digest": "d" * 64,
                    "provider": None,
                    "status": "pinned_deployment_missing",
                    "installation_status": "unavailable",
                    "parameter_specs": {"threshold": {"type": "float", "default": 1.5}},
                }
                plan_missing = recipe_views.project_workspace_steps_plan(
                    one_step_def, "e" * 64, reference="rec-miss@1", base_rows=[missing_card],
                    include_saved_parameters=False,
                )
                self.assertTrue(plan_missing["editable"])
                self.assertFalse(plan_missing["all_steps_runnable_via_gx_run_step"])
                self.assertFalse(plan_missing["steps"][0]["can_run_via_gx_run_step"])
                self.assertIn("pinned_deployment_missing", plan_missing["steps"][0]["non_run_step_reasons"])
                # 7) Codex#1 P1-5: public preview NEVER discloses PRIVATE_PARAM_PROBE_773, uses declared default instead!
                self.assertNotIn("PRIVATE_PARAM_PROBE_773", json.dumps(plan_missing))
                self.assertEqual(plan_missing["steps"][0]["gx_run_step"]["arguments"]["parameters"], {"threshold": 1.5})

                # 8) Codex2 P1 + Codex#1 P1-6: independent_repeat & already-bound staged steps projected faithfully!
                avail_card = {**missing_card, "status": "available", "installation_status": "installed"}
                plan_repeat = recipe_views.project_workspace_steps_plan(
                    one_step_def, "e" * 64, reference="rec-rep@1", base_rows=[avail_card],
                    input_bindings={"raw_telemetry": legit_r1.artifact_ref},
                    include_saved_parameters=True,
                    instantiated_ops_by_slot={
                        "ingest": {
                            "op": "add_node", "node": "local:r-ingest", "capability": "meter-telemetry-ingest@3",
                            "independent_repeat": True, "parameters": {"threshold": 2.0},
                        }
                    },
                )
                self.assertFalse(plan_repeat["all_steps_runnable_via_gx_run_step"])
                self.assertEqual(plan_repeat.get("recommended_path"), "ops")
                self.assertFalse(plan_repeat["steps"][0]["can_run_via_gx_run_step"])
                self.assertIn("independent_repeat", plan_repeat["steps"][0]["non_run_step_reasons"])
                self.assertEqual(plan_repeat["steps"][0].get("recommended_path"), "ops")

                plan_bound = recipe_views.project_workspace_steps_plan(
                    one_step_def, "e" * 64, reference="rec-bound@1", base_rows=[avail_card],
                    input_bindings={"raw_telemetry": legit_r1.artifact_ref},
                    include_saved_parameters=True,
                    instantiated_ops_by_slot={},
                    bound_steps={"ingest": "gxn_already_done"},
                )
                self.assertEqual(plan_bound["steps"], [])
                self.assertFalse(plan_bound["all_steps_runnable_via_gx_run_step"])
                self.assertEqual(plan_bound["already_bound_steps"], {"ingest": "gxn_already_done"})

                # 9) Codex#1 R2 P1-2: Real installed multi-provider methods superseded via goal.select_providers_from_index
                #    (`tl1a-coordinate-quality@1`, `tl1a-geometry@1`, `tl1a-review@1`) MUST resolve uniquely to org.gx.protein@0.2.0!
                for tl1a_cap in ("tl1a-coordinate-quality@1", "tl1a-geometry@1", "tl1a-review@1"):
                    cap_tl = {}
                    def _fake_tl_change(_conn, _rid, **kw):
                        cap_tl.update(kw)
                        return {"revision": 1}
                    with patch.object(capability_views, "current", return_value={"active": {}, "revision": 0}), \
                         patch.object(capability_views, "change", side_effect=_fake_tl_change):
                        self.assertEqual(workspace_steps._ensure_capability_granted(conn, rid1, tl1a_cap), tl1a_cap)
                    self.assertEqual(cap_tl.get("provider"), "org.gx.protein@0.2.0")

                # 10) Architect R2 P1: Optional `provider` on gx_run_step / _ensure_capability_granted + recipe provider projection/mismatch!
                from gx_core.errors import VersionImmutable as _VI
                # (a) Explicit provider disambiguates truly ambiguous dual-provider cap directly in 1 call:
                cap_exp = {}
                def _fake_exp_change(_conn, _rid, **kw):
                    cap_exp.update(kw)
                    return {"revision": 1}
                with patch("gx_core.plugins.static_catalog_index.build_index", return_value={"active_methods": [row_a, row_b]}), \
                     patch.object(capability_views, "current", return_value={"active": {}, "revision": 0}), \
                     patch.object(capability_views, "change", side_effect=_fake_exp_change):
                    self.assertEqual(
                        workspace_steps._ensure_capability_granted(conn, rid1, "dual-prov-cap@1", provider="pkg-a@1.0.0"),
                        "dual-prov-cap@1",
                    )
                self.assertEqual(cap_exp.get("provider"), "pkg-a@1.0.0")
                # (b) Explicit provider conflicting with Goal bound_options raises VersionImmutable!
                with patch("gx_core.plugins.static_catalog_index.build_index", return_value={"active_methods": [row_a, row_b]}), \
                     patch.object(capability_views, "bound_options", return_value=bound_b):
                    with self.assertRaises(_VI):
                        workspace_steps._ensure_capability_granted(conn, rid1, "dual-prov-cap@1", provider="pkg-a@1.0.0")
                # (c) Recipe previews on dual-provider cards A & B carry exact provider when unbound, and flag mismatch when bound to B!
                card_pa = {
                    "kind": "method", "reference": "dual-prov-cap@1", "digest": "1" * 64,
                    "provider": "pkg-a@1.0.0", "provider_sha256": "a" * 64, "_spec_provider_digest": "a" * 64,
                    "status": "needs_exact_provider", "installation_status": "installed",
                }
                card_pb = {
                    "kind": "method", "reference": "dual-prov-cap@1", "digest": "1" * 64,
                    "provider": "pkg-b@1.0.0", "provider_sha256": "b" * 64, "_spec_provider_digest": "b" * 64,
                    "status": "needs_exact_provider", "installation_status": "installed",
                }
                rec_def_a = {
                    "schema": "gx.research-recipe/4",
                    "inputs": {"x": {"kind": "raw_telemetry"}},
                    "steps": [{"slot": "s1", "capability": "dual-prov-cap@1", "method_digest": "1" * 64,
                               "inputs": [{"input": "x"}], "input_role_order": ["x"], "outputs": [], "depends_on": [], "parameters": {}}],
                    "provider_pins": {"dual-prov-cap@1": {"plugin": {"id": "pkg-a", "version": "1.0.0", "sha256": "a" * 64}}},
                }
                rec_def_b = {
                    **rec_def_a,
                    "provider_pins": {"dual-prov-cap@1": {"plugin": {"id": "pkg-b", "version": "1.0.0", "sha256": "b" * 64}}},
                }
                plan_pa_unbound = recipe_views.project_workspace_steps_plan(
                    rec_def_a, "1" * 64, reference="rec-a@1", base_rows=[card_pa, card_pb],
                )
                plan_pb_unbound = recipe_views.project_workspace_steps_plan(
                    rec_def_b, "2" * 64, reference="rec-b@1", base_rows=[card_pa, card_pb],
                )
                self.assertTrue(plan_pa_unbound["all_steps_runnable_via_gx_run_step"])
                self.assertEqual(plan_pa_unbound["steps"][0]["gx_run_step"]["arguments"].get("provider"), "pkg-a@1.0.0")
                self.assertTrue(plan_pb_unbound["all_steps_runnable_via_gx_run_step"])
                self.assertEqual(plan_pb_unbound["steps"][0]["gx_run_step"]["arguments"].get("provider"), "pkg-b@1.0.0")
                plan_pa_vs_bound_b = recipe_views.project_workspace_steps_plan(
                    rec_def_a, "1" * 64, reference="rec-a@1", base_rows=[card_pa, card_pb],
                    bound_providers={"dual-prov-cap@1": "pkg-b@1.0.0"},
                )
                self.assertFalse(plan_pa_vs_bound_b["all_steps_runnable_via_gx_run_step"])
                self.assertIn("provider_mismatch", plan_pa_vs_bound_b["steps"][0]["non_run_step_reasons"])
                self.assertEqual(plan_pa_vs_bound_b["steps"][0]["provider_mismatch"], {"pinned": "pkg-a@1.0.0", "bound": "pkg-b@1.0.0"})
                self.assertTrue(plan_pa_vs_bound_b["editable"])

                # 11) Codex#1 R2 P1-1: Isolated module holding ONLY a secondary output of a foreign 2-output job MUST NOT
                #     have the job's primary result_ref disclosed in `_same_run_reusable_outputs_readonly`!
                sec_a_out = svc.publish_bytes(
                    namespace=f"{rid1}/mod_a_sec", rel_path="secondary_a.json", kind="analysis_output",
                    media_type="application/json", data=b'{"sec":2}\n', run_id=rid1, actor="mod_a", origin="JOB_OUTPUT",
                )
                with store.transaction(conn):
                    conn.execute(
                        "UPDATE v62_modules SET grant_json=? WHERE run_id=? AND scope='module:mod_b'",
                        (json.dumps({"communication": "isolated"}), rid1),
                    )
                brief_mod_b_sec = {"scope": "module:mod_b", "evidence_refs": [sec_a_out.artifact_ref], "nodes": []}
                leaked_sec = catalog_index._same_run_reusable_outputs_readonly(
                    conn, rid1, brief_mod_b_sec, materials=[{"artifact_ref": sec_a_out.artifact_ref}],
                )
                self.assertEqual(leaked_sec, {})
                self.assertNotIn(mod_a_out.artifact_ref, json.dumps(leaked_sec))

                # 12) Codex#1 R2 P1-3: `v6_recipes.instantiate` when `_preview_method_resolution` fails (`resolved_ok=False`)
                #     MUST mark that step non-runnable (`deployment_unavailable`) in `workflow_steps_plan`!
                plan_unavail = recipe_views.project_workspace_steps_plan(
                    one_step_def, "e" * 64, reference="rec-unavail@1",
                    input_bindings={"raw_telemetry": legit_r1.artifact_ref},
                    include_saved_parameters=True,
                    instantiated_ops_by_slot={
                        "ingest": {"op": "add_node", "node": "local:u-ingest", "capability": "meter-telemetry-ingest@3", "parameters": {}}
                    },
                    unavailable_capabilities={"meter-telemetry-ingest@3"},
                )
                self.assertFalse(plan_unavail["all_steps_runnable_via_gx_run_step"])
                self.assertIn("deployment_unavailable", plan_unavail["steps"][0]["non_run_step_reasons"])
                # Verify gx_run_step tool schema accepts optional `provider` cleanly:
                self.assertIn("provider", workstation.run_step_tool_spec()["inputSchema"]["properties"])
                self.assertNotIn("provider", workstation.run_step_tool_spec()["inputSchema"]["required"])

                # 13) Codex#1 R3 P1-1: Methods outside a Run's frozen `pi_method_scope.ceiling` MUST report
                #     `run_status='outside_run_scope'` (not 'selectable'), reject via ScopeDenied(pi_method_scope),
                #     and mark recipe `workflow_steps_plan` non-runnable (`outside_run_scope`, still editable=True)!
                from gx_core.p0 import pi_method_scope as _pms_r4
                from gx_core.errors import ScopeDenied as _SD
                af_ceil = _pms_r4.ceiling(conn, rid_af)
                self.assertIsNotNone(af_ceil)
                self.assertNotIn("tl1a-coordinate-quality@1", af_ceil)
                tl_af_cards = workspace_steps.list_site_methods(
                    query="tl1a-coordinate-quality", all_versions=True, conn=conn, run_id=rid_af,
                )
                self.assertGreaterEqual(len(tl_af_cards), 1)
                self.assertTrue(all(c.get("run_status") == "outside_run_scope" for c in tl_af_cards), tl_af_cards)
                with self.assertRaises(_SD) as ceil_ctx:
                    workspace_steps._ensure_capability_granted(conn, rid_af, "tl1a-coordinate-quality@1")
                self.assertEqual((ceil_ctx.exception.details or {}).get("reason"), "pi_method_scope")
                tl_rec_def = {
                    "schema": "gx.research-recipe/4",
                    "inputs": {"structure": {"kind": "fetched_material"}},
                    "steps": [{"slot": "qc", "capability": "tl1a-coordinate-quality@1", "method_digest": "1" * 64,
                               "inputs": [{"input": "structure"}], "input_role_order": ["structure"],
                               "outputs": [], "depends_on": [], "parameters": {}}],
                    "provider_pins": {"tl1a-coordinate-quality@1": {"plugin": {"id": "org.gx.protein", "version": "0.2.0", "sha256": "f" * 64}}},
                }
                tl_plan = recipe_views.project_workspace_steps_plan(
                    tl_rec_def, "3" * 64, reference="tl1a-qc@1",
                    allowed_capabilities=set(af_ceil),
                )
                self.assertTrue(tl_plan["editable"])
                self.assertFalse(tl_plan["all_steps_runnable_via_gx_run_step"])
                self.assertIn("outside_run_scope", tl_plan["steps"][0]["non_run_step_reasons"])
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
