"""Comprehensive regression & feature tests for GX v3.1 (zero bureaucracy, STAGE0_DIFF=0)."""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import struct
import sys
import tempfile
import threading
import time
import unittest
import zlib

HARNESS_ROOT = Path(__file__).resolve().parents[2]
if str(HARNESS_ROOT) not in sys.path:
    sys.path.insert(0, str(HARNESS_ROOT))
if str(HARNESS_ROOT.parent) not in sys.path:
    sys.path.insert(0, str(HARNESS_ROOT.parent))

from gx_core.errors import IdempotencyConflict, SchemaInvalid, ScopeDenied
from gx_core.v2.artifacts import ArtifactStore
from gx_core.v2.budgets import BudgetLedger
from gx_core.v2.compute import ComputeEngine
from gx_core.v2.store import open_store
from gx_core.v3.agent_loop import ResearchAgentLoop
from gx_core.v3.catalog import V3VerifierRegistry
from gx_core.v3.evidence import scan_all_events
from gx_core.v3.mcp_server import GXv3MCPServer
from gx_core.v3.session import ResearchSession, resident_tool_schemas


def _tiny_png_bytes() -> bytes:
    """Build a valid 1x1 RGBA PNG using pure stdlib (no Pillow required)."""
    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0)
    idat = zlib.compress(b"\x00\xff\x00\x00\xff")
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def _make_session(root: Path, *, load_installed: bool = False, run_name: str = "r1"):
    store = open_store(root / "proj.db")
    arts = ArtifactStore(store, root / "objects")
    bud = BudgetLedger(store)
    if store.conn.execute("SELECT 1 FROM budgets WHERE budget_ref='b1'").fetchone() is None:
        bud.init_budget("b1", {"job_submissions": 500, "cpu_seconds": 360000})
    eng = ComputeEngine(store, arts, bud, root / "jobs", verifier_registry=V3VerifierRegistry())
    run = store.create_run(run_name)
    sess = ResearchSession(
        store, arts, bud, eng,
        run_id=run["run_id"], work_dir=root / "work", budget_ref="b1",
        load_installed_catalog=load_installed,
    )
    return store, arts, bud, eng, run, sess


class TestGXv31PlatformUpgrades(unittest.TestCase):
    def test_01_script_gx_out_dir_lifted_ram_cap_and_explicit_diagnostics(self) -> None:
        """Scripts see GX_OUT_DIR without --out, don't OOM at 256 MiB, and surface explicit exit/guard diagnostics."""
        with tempfile.TemporaryDirectory(prefix="gx_v31_t1_") as td:
            store, _arts, _bud, _eng, _run, sess = _make_session(Path(td))
            try:
                # 1. Zero-ceremony script using ONLY os.environ['GX_OUT_DIR'] (no --out CLI flag!) + >260 MiB allocation
                (sess.work_dir / "env_out_big.py").write_text(
                    "import json, os\nfrom pathlib import Path\n"
                    "buf = bytearray(270 * 1024 * 1024)\n"
                    "buf[0] = 42; buf[-1] = 99\n"
                    "out = Path(os.environ['GX_OUT_DIR'])\n"
                    "(out / 'ok.json').write_text(json.dumps({'mb': len(buf)//(1024*1024), 'sum': buf[0]+buf[-1]}))\n",
                    encoding="utf-8",
                )
                r_ok = sess.dispatch("gx_run", {"method": "./env_out_big.py"})
                self.assertEqual(r_ok["status"], "SUCCEEDED", r_ok)
                self.assertEqual(r_ok["exit_code"], 0)
                self.assertIn("env_python", r_ok)
                self.assertIn("ok.json", r_ok["outputs"])
                prev = sess.dispatch("gx_find", {"ref": r_ok["outputs"]["ok.json"]})
                self.assertEqual(prev["preview"], {"mb": 270, "sum": 141})

                # 2. Explicit failure diagnostics on nonzero exit
                (sess.work_dir / "fail_code.py").write_text("import sys\nprint('boom', file=sys.stderr)\nsys.exit(7)\n", encoding="utf-8")
                r_fail = sess.dispatch("gx_run", {"method": "./fail_code.py"})
                self.assertEqual(r_fail["status"], "FAILED")
                self.assertEqual(r_fail["exit_code"], 7)
                self.assertIn("boom", r_fail.get("stderr_tail", ""))

                # 3. Explicit guard_abort diagnostic when caller deliberately sets a tight ops.memory_mib
                (sess.work_dir / "tight_oom.py").write_text(
                    "import time\nbuf = bytearray(80 * 1024 * 1024)\nfor i in range(0, len(buf), 4096): buf[i] = 1\ntime.sleep(1.5)\n",
                    encoding="utf-8",
                )
                r_oom = sess.dispatch("gx_run", {"method": "./tight_oom.py", "ops": {"memory_mib": 16}})
                self.assertEqual(r_oom["status"], "FAILED")
                self.assertTrue(r_oom.get("guard_abort"), f"Expected explicit guard_abort in {r_oom}")
            finally:
                sess.close()
                store.close()

    def test_02_cpu_core_spreading_disjoint_across_concurrent_jobs(self) -> None:
        """Concurrent jobs spread across disjoint CPU cores instead of piling onto cores 0..N (STAGE0_DIFF=0)."""
        if not (hasattr(os, "sched_getaffinity") and hasattr(os, "sched_setaffinity")):
            self.skipTest("sched_getaffinity unavailable on this platform")
        avail = sorted(os.sched_getaffinity(0))
        if len(avail) < 8:
            self.skipTest(f"Need >=8 CPU cores for spreading check; got {len(avail)}")

        with tempfile.TemporaryDirectory(prefix="gx_v31_t2_") as td:
            store, _arts, _bud, eng, _run, sess = _make_session(Path(td))
            try:
                orig_aff = set(os.sched_getaffinity(0))
                (sess.work_dir / "spin_aff.py").write_text(
                    "GX_METHOD_SPEC = {'id': 'spin-aff@1', 'resources': {'cpu_threads': 2, 'wall_seconds': 30, 'memory_mib': None}}\n"
                    "import json, os, time\nfrom pathlib import Path\n"
                    "cores = sorted(os.sched_getaffinity(0))\n"
                    "time.sleep(2.5)\n"
                    "(Path(os.environ['GX_OUT_DIR']) / 'cores.json').write_text(json.dumps({'cores': cores}))\n",
                    encoding="utf-8",
                )
                n_jobs = min(6, len(avail) // 2)
                launched = []
                for idx in range(n_jobs):
                    launched.append(sess.dispatch("gx_run", {"method": "./spin_aff.py", "params": {"idx": idx}, "wait": False}))
                # Host thread affinity must be restored immediately after launch!
                self.assertEqual(set(os.sched_getaffinity(0)), orig_aff)

                seen_cores: list[int] = []
                for j in launched:
                    done = eng.wait(j["job_id"], timeout_seconds=20.0)
                    self.assertEqual(done["status"], "SUCCEEDED", done)
                    comp = sess.artifacts.read_json(str(done["completion_ref"]), run_id=sess.run_id)
                    cref = comp["outputs"]["cores.json"]["artifact_ref"]
                    cvals = sess.artifacts.read_json(cref, run_id=sess.run_id)["cores"]
                    self.assertEqual(len(cvals), 2)
                    seen_cores.extend(cvals)
                # Every concurrent 2-thread job received completely disjoint cores (max overlap = 1)!
                self.assertEqual(len(seen_cores), len(set(seen_cores)), f"Overlapping cores across concurrent jobs: {seen_cores}")
            finally:
                sess.close()
                store.close()

    def test_03_background_subagent_durable_completion_and_outbox_delivery(self) -> None:
        """Background subagents persist subagent.completed + outbox on success, nonzero rc, and exception; no 1800s timeout."""
        from gx_core.v3 import mcp_server as mcp_mod
        src = Path(mcp_mod.__file__).read_text(encoding="utf-8")
        self.assertNotIn("timeout=1800", src)

        with tempfile.TemporaryDirectory(prefix="gx_v31_t3_") as td:
            store, _arts, _bud, _eng, run, sess = _make_session(Path(td))
            try:
                def runner(child_id: str, question: str, _info: dict):
                    time.sleep(0.05)
                    if "raise" in question:
                        raise RuntimeError("boom_bg")
                    if "nonzero" in question:
                        return {"seat_id": child_id, "returncode": 2, "stderr_tail": "bad_exit"}
                    return {"seat_id": child_id, "returncode": 0, "output_tail": "bg_done_payload"}

                sess.set_child_runner(runner)
                d1 = sess.dispatch("gx_delegate", {"question": "normal bg", "background": True})
                d2 = sess.dispatch("gx_delegate", {"question": "nonzero bg", "background": True})
                d3 = sess.dispatch("gx_delegate", {"question": "raise bg", "background": True})
                for d in (d1, d2, d3):
                    self.assertEqual(d["status"], "RUNNING")
                # Wait for background threads to finish
                deadline = time.monotonic() + 5.0
                while sess.active_background_children() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertEqual(sess.active_background_children(), [])

                comp_evs = [ev for ev in scan_all_events(store, run["run_id"]) if ev["kind"] == "subagent.completed"]
                self.assertEqual(len(comp_evs), 3)
                by_seat = {ev["payload"]["seat_id"]: ev["payload"] for ev in comp_evs}
                self.assertEqual(by_seat[d1["seat_id"]]["status"], "OK")
                self.assertIn("bg_done_payload", by_seat[d1["seat_id"]]["output_tail"])
                self.assertEqual(by_seat[d2["seat_id"]]["status"], "FAILED")
                self.assertEqual(by_seat[d2["seat_id"]]["returncode"], 2)
                self.assertEqual(by_seat[d3["seat_id"]]["status"], "FAILED")
                self.assertIn("boom_bg", by_seat[d3["seat_id"]]["error"])

                # MCP server drains all 3 subagent.completed notifications and acks their outbox entries!
                srv = GXv3MCPServer(sess, seat_id="lead")
                resp = srv.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "gx_find", "arguments": {"kind": "jobs"}}})
                body = json.loads(resp["result"]["content"][0]["text"])
                notes = body.get("_gx_notifications") or []
                sub_notes = [n for n in notes if n.startswith("[Subagent finished]:")]
                self.assertEqual(len(sub_notes), 3, notes)
                pending_sub = [ob for ob in store.pending_outbox(run["run_id"]) if ob["kind"] == "subagent.completed"]
                self.assertEqual(pending_sub, [])
            finally:
                sess.close()
                store.close()

    def test_04_clean_hypothesis_board_and_accurate_evidence_appendix(self) -> None:
        """Ordinary board notes don't mint hyp:<eid>, and refuting-only obs never appear under Valid Supporting Observations."""
        with tempfile.TemporaryDirectory(prefix="gx_v31_t4_") as td:
            store, _arts, _bud, _eng, _run, sess = _make_session(Path(td))
            try:
                sess.dispatch("gx_send", {"to": "board", "text": "Proposing H1", "hypothesis_id": "H1", "relation": "propose"}, issue="iss1")
                sess.dispatch("gx_send", {"to": "board", "text": "Proposing H2", "hypothesis_id": "H2", "relation": "propose", "prediction": {"metric": "ddg", "direction": "le", "threshold": -2.0}}, issue="iss1")
                # Ordinary status note & observation-only send MUST NOT mint bogus hyp:<eid>!
                sess.dispatch("gx_send", {"to": "board", "text": "Finished round 1 preprocessing"}, issue="iss1")
                sess.dispatch("gx_send", {
                    "to": "board", "text": "Log obs supporting H1",
                    "observation": {"observation_id": "obs_sup_1", "supports": ["H1"]},
                }, issue="iss1")
                sess.dispatch("gx_send", {
                    "to": "board", "text": "Log refuting-only obs for H2",
                    "observation": {"observation_id": "obs_refute_only", "refutes": ["H2"]},
                }, issue="iss1")
                sess.dispatch("gx_send", {
                    "to": "board", "text": "Failed numeric prediction for H2",
                    "observation": {"observation_id": "obs_pred_fail", "hypothesis_ids": ["H2"], "metric": "ddg", "value": 3.5},
                }, issue="iss1")

                board = sess.dispatch("gx_find", {"kind": "board"})["board"]
                hyps = set(board["issues"]["iss1"]["hypotheses"].keys())
                self.assertEqual(hyps, {"H1", "H2"}, f"Bogus hyp:<eid> leaked into board: {hyps}")

                pub = sess.dispatch("gx_publish", {"report": "H1 supported; H2 refuted.", "verdict": "SUPPORTED", "claims": ["H1"]}, issue="iss1")
                self.assertTrue(pub["sealed"], pub)
                et = pub["evidence_table"]
                self.assertEqual(et["valid_supporting_observations"], ["obs_sup_1"])
                self.assertEqual(set(et["valid_refuting_observations"]), {"obs_refute_only", "obs_pred_fail"})
                self.assertIn("Valid Supporting Observations (1)**: `['obs_sup_1']`", pub["rendered_report"])
                self.assertIn("Valid Refuting Observations (2)", pub["rendered_report"])
            finally:
                sess.close()
                store.close()

    def test_05_multimodal_mcp_image_preview_artifact_local_and_blind_bundle(self) -> None:
        """Magic-byte sniffed images return native MCP image blocks on octet-stream artifacts, local files & blind bundles."""
        with tempfile.TemporaryDirectory(prefix="gx_v31_t5_") as td:
            store, arts, _bud, _eng, run, sess = _make_session(Path(td))
            try:
                png = _tiny_png_bytes()
                png_b64 = base64.b64encode(png).decode("ascii")
                # 1. Sealed as application/octet-stream (just like ComputeEngine!)
                art = arts.seal(run["run_id"], png, media_type="application/octet-stream")
                # 2. Local unsealed file in work/
                (sess.work_dir / "fig1.png").write_bytes(png)

                srv = GXv3MCPServer(sess, seat_id="lead")
                for ref_arg in (art.ref, "fig1.png"):
                    resp = srv.handle_request({"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "gx_find", "arguments": {"ref": ref_arg}}})
                    blocks = resp["result"]["content"]
                    self.assertEqual(len(blocks), 2, f"Expected text+image MCP blocks for {ref_arg}: {blocks}")
                    self.assertEqual(blocks[0]["type"], "text")
                    self.assertNotIn("_mcp_image", json.loads(blocks[0]["text"]))
                    self.assertEqual(blocks[1], {"type": "image", "data": png_b64, "mimeType": "image/png"})

                # 3. Blind seat can preview bundled PNG inside $GX_BLIND_BUNDLE, CANNOT escape bundle!
                if os.geteuid() == 0:
                    delg = sess.dispatch("gx_delegate", {"question": "Inspect figure", "refs": [art.ref], "blind": True})
                    bsrv = GXv3MCPServer(sess, seat_id=delg["seat_id"])
                    b_ok = bsrv.handle_request({"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "gx_find", "arguments": {"ref": "item_001.dat"}}})
                    self.assertFalse(b_ok["result"]["isError"], b_ok)
                    self.assertEqual(len(b_ok["result"]["content"]), 2)
                    self.assertEqual(b_ok["result"]["content"][1]["mimeType"], "image/png")
                    with self.assertRaises(ScopeDenied):
                        sess.gx_find(ref="../out/escape.png", seat_id=delg["seat_id"])
            finally:
                sess.close()
                store.close()

    def test_06_paper2skill_pdf_lossless_xlsx_and_doi_arxiv_fetch(self) -> None:
        """Progressive PDF preview (pypdf), lossless pure-stdlib XLSX preview (hidden sheet, W/X cols, formulas) & arXiv/DOI fetch."""
        import zipfile
        from pypdf import PdfWriter
        from pypdf.generic import ContentStream, DictionaryObject, NameObject

        with tempfile.TemporaryDirectory(prefix="gx_v31_t6_") as td:
            root = Path(td)
            fetched_urls: list[str] = []

            def fake_fetch(u: str) -> tuple[bytes, str]:
                fetched_urls.append(u)
                return b"%PDF-1.4\n%fake\n", "application/octet-stream"

            store, arts, bud, eng, run, sess = _make_session(root)
            sess._fetch_transport = fake_fetch
            try:
                # 1. arXiv & DOI shorthand resolution + PDF magic-byte media_type sniffing
                r_ax = sess.dispatch("gx_fetch", {"url": "arxiv:2401.12345"})
                self.assertEqual(r_ax["resolved_url"], "https://arxiv.org/pdf/2401.12345.pdf")
                self.assertEqual(r_ax["media_type"], "application/pdf")
                r_doi = sess.dispatch("gx_fetch", {"url": "doi:10.1038/s41586-024-00001-1"})
                self.assertEqual(r_doi["resolved_url"], "https://doi.org/10.1038/s41586-024-00001-1")
                self.assertEqual(fetched_urls, ["https://arxiv.org/pdf/2401.12345.pdf", "https://doi.org/10.1038/s41586-024-00001-1"])

                # 2. Lossless OOXML XLSX workbook with visible + hidden sheet, formula, and W vs X unit shift (sealed as octet-stream!)
                xlsx_path = root / "work" / "robot_bench.xlsx"
                with zipfile.ZipFile(str(xlsx_path), "w") as zf:
                    zf.writestr(
                        "xl/workbook.xml",
                        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets>'
                        '<sheet name="Assay24h" sheetId="1" r:id="rId1"/>'
                        '<sheet name="HiddenQC" sheetId="2" state="hidden" r:id="rId2"/>'
                        '</sheets></workbook>',
                    )
                    zf.writestr(
                        "xl/_rels/workbook.xml.rels",
                        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
                        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet2.xml"/>'
                        '</Relationships>',
                    )
                    zf.writestr(
                        "xl/sharedStrings.xml",
                        '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                        '<si><t>Sample</t></si><si><t>Conc_uM</t></si><si><t>Conc_nM</t></si>'
                        '<si><t>UOX8</t></si><si><t>Flag</t></si><si><t>PlateLeak</t></si>'
                        '</sst>',
                    )
                    zf.writestr(
                        "xl/worksheets/sheet1.xml",
                        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                        '<dimension ref="A1:Y2"/><sheetData>'
                        '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="W1" t="s"><v>1</v></c><c r="X1" t="s"><v>2</v></c></row>'
                        '<row r="2"><c r="A2" t="s"><v>3</v></c><c r="W2"><v>0.05</v></c><c r="X2"><v>50</v></c><c r="Y2"><f>X2/1000</f></c></row>'
                        '</sheetData></worksheet>',
                    )
                    zf.writestr(
                        "xl/worksheets/sheet2.xml",
                        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                        '<dimension ref="A1:B1"/><sheetData>'
                        '<row r="1"><c r="A1" t="s"><v>4</v></c><c r="B1" t="s"><v>5</v></c></row>'
                        '</sheetData></worksheet>',
                    )
                xlsx_ref = arts.seal(run["run_id"], xlsx_path.read_bytes(), media_type="application/octet-stream").ref

                px1 = sess.dispatch("gx_find", {"ref": xlsx_ref})
                self.assertEqual(px1["format"], "xlsx")
                sheet_map = {s["name"]: s["state"] for s in px1["sheets"]}
                self.assertEqual(sheet_map, {"Assay24h": "visible", "HiddenQC": "hidden"})
                self.assertEqual(px1["rows"][0]["cells"]["W"], "Conc_uM")
                self.assertEqual(px1["rows"][0]["cells"]["X"], "Conc_nM")
                self.assertEqual(px1["rows"][1]["formulas"]["Y"], "=X2/1000")

                px_hid = sess.dispatch("gx_find", {"ref": xlsx_ref, "query": "sheet=HiddenQC;rows=1-5"})
                self.assertEqual(px_hid["selected_sheet"], "HiddenQC")
                self.assertEqual(px_hid["rows"][0]["cells"], {"A": "Flag", "B": "PlateLeak"})

                # 3. Paper2Skill-style PDF inventory + page slice on real 2-page PDF
                pdf_path = root / "work" / "paper.pdf"
                writer = PdfWriter()
                for idx_p, txt in enumerate(["Title: PETase Kinetic Study Figure 1", "Methods: Table 1 reports kcat at 37 C"], start=1):
                    pg = writer.add_blank_page(width=300, height=300)
                    font = DictionaryObject({
                        NameObject("/Type"): NameObject("/Font"),
                        NameObject("/Subtype"): NameObject("/Type1"),
                        NameObject("/BaseFont"): NameObject("/Helvetica"),
                    })
                    pg[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})})
                    stream = ContentStream(None, writer)
                    stream._data = f"BT /F1 12 Tf 20 200 Td ({txt}) Tj ET".encode("latin1")
                    pg[NameObject("/Contents")] = writer._add_object(stream)
                    writer.add_outline_item(title=f"Section {idx_p}", page_number=idx_p - 1)
                with pdf_path.open("wb") as fh:
                    writer.write(fh)

                p_inv = sess.dispatch("gx_find", {"ref": "paper.pdf"})
                self.assertEqual(p_inv["format"], "pdf")
                self.assertEqual(p_inv["total_pages"], 2)
                self.assertEqual(len(p_inv["outline"]), 2)
                self.assertIn("Figure 1", p_inv["page_index"][0].get("refs", []))
                self.assertIn("PETase Kinetic Study", p_inv["page_1_excerpt"])

                p_sl = sess.dispatch("gx_find", {"ref": "paper.pdf", "query": "pages=2-2"})
                self.assertEqual(p_sl["format"], "pdf_pages")
                self.assertEqual(len(p_sl["pages"]), 1)
                self.assertIn("Table 1 reports kcat", p_sl["pages"][0]["text"])
            finally:
                sess.close()
                store.close()

    def test_07_method_cards_limitations_and_post_filter_on_artifact_refs(self) -> None:
        """gx_find surfaces limitations & full on-demand method cards; post_filter reads TSV refs directly & propagates R15."""
        with tempfile.TemporaryDirectory(prefix="gx_v31_t7_") as td:
            store, arts, _bud, _eng, run, sess = _make_session(Path(td), load_installed=True)
            try:
                # 1. Summary includes limitations_hint; gx_find(ref=...) returns full on-demand Method Card!
                hits = sess.dispatch("gx_find", {"query": "deposited-macrocycle-qc"})["items"]
                qc_sum = next(it for it in hits if it["id"] == "deposited-macrocycle-qc@1")
                self.assertIn("Single polypeptide", qc_sum.get("limitations_hint", ""))

                card = sess.dispatch("gx_find", {"ref": "deposited-macrocycle-qc@1"})
                self.assertEqual(card["kind"], "method_card")
                self.assertIn("Single polypeptide label chain", card["limitations"])
                self.assertIn("objective", card["method_card"])
                self.assertTrue(card["env_python"])

                # 2. post_filter is discoverable in gx_find and reads a TSV artifact ref directly without inline rows/criteria_version!
                pf_hits = sess.dispatch("gx_find", {"query": "post_filter"})["items"]
                self.assertTrue(any(it["id"] == "post_filter" for it in pf_hits))
                pf_card = sess.dispatch("gx_find", {"ref": "post_filter"})
                self.assertEqual(pf_card["kind"], "method_card")

                tsv_data = "id\tddg\tstatus\nm1\t-2.5\tOK\nm2\t0.5\tOK\nm3\t-4.0\tFAILED\nm4\t\tOK\n"
                tsv_art = arts.seal(run["run_id"], tsv_data.encode("utf-8"), media_type="text/tab-separated-values")
                sess.record_source("screen_tsv", tsv_art.ref)
                pf_res = sess.dispatch("gx_run", {
                    "method": "post_filter",
                    "inputs": [{"role": "table", "ref": tsv_art.ref}],
                    "params": {"metric": "ddg", "threshold": -1.0, "direction": "le"},
                }, issue="pf_art")
                self.assertEqual(pf_res["passed_ids"], ["m1"])
                self.assertEqual(pf_res["failed_ids"], ["m2"])
                self.assertEqual(pf_res["excluded_ids"], ["m3"])
                self.assertEqual(pf_res["missing_ids"], ["m4"])
                self.assertEqual(pf_res["total_count"], 4)
                self.assertTrue(pf_res["artifact_ref"])

                # Retracting input TSV propagates through source.derived to post_filter's sealed artifact!
                sess.record_observation({"observation_id": "obs_pf", "issue": "pf_art", "supports": ["H_pf"], "output_ref": pf_res["artifact_ref"]})
                self.assertTrue(sess.gx_publish("m1 passed", verdict="SUPPORTED", claims=["H_pf"], issue="pf_art")["sealed"])
                sess.retract_source("screen_tsv", ref=tsv_art.ref, reason="plate_swap")
                self.assertFalse(sess.gx_publish("m1 passed", verdict="SUPPORTED", claims=["H_pf"], issue="pf_art")["sealed"])
            finally:
                sess.close()
                store.close()

    def test_08_opt_in_cross_run_compute_reuse_safety_and_retraction_propagation(self) -> None:
        """ops={'reuse': True} hits on verified installed jobs across runs, misses on scripts/heldout/retracted, propagates R15."""
        with tempfile.TemporaryDirectory(prefix="gx_v31_t8_") as td:
            root = Path(td)
            store, arts, bud, eng, r1, s1 = _make_session(root, load_installed=True, run_name="reuse-r1")
            r2 = store.create_run("reuse-r2")
            r3 = store.create_run("reuse-r3")
            s2 = ResearchSession(store, arts, bud, eng, run_id=r2["run_id"], work_dir=root / "work", budget_ref="b1", load_installed_catalog=True)
            s3 = ResearchSession(store, arts, bud, eng, run_id=r3["run_id"], work_dir=root / "work", budget_ref="b1", load_installed_catalog=True)
            try:
                # Keep resident tool schema unchanged (7 tools, <= 2910 B)
                schemas = resident_tool_schemas()
                self.assertEqual(len(schemas), 7)
                self.assertLessEqual(len(json.dumps(schemas, ensure_ascii=False, separators=(",", ":")).encode("utf-8")), 2910)

                window = {"start": "2026-11-01T00:00:00Z", "end": "2026-11-01T01:00:00Z"}
                raw_bytes = json.dumps({
                    "site_id": "site-r", "unit": "kWh", "window": window, "cadence_minutes": 30,
                    "expected_channels": ["a", "b"], "reported_loss_kwh": 0.0,
                    "intervals": [
                        {"ts": "2026-11-01T00:00:00Z", "main_kwh": 50.0, "submeters": {"a": 30.0, "b": 19.0}},
                        {"ts": "2026-11-01T00:30:00Z", "main_kwh": 50.0, "submeters": {"a": 30.0, "b": 19.0}},
                    ],
                }).encode("utf-8")
                spec_bytes = json.dumps({"site_id": "site-r", "unit": "kWh", "window": window, "tolerance_kwh": 5.0, "expected_channels": ["a", "b"]}).encode("utf-8")

                # Run 1 runs ingest + balance (INDEPENDENTLY_VERIFIED)
                raw1 = arts.seal(r1["run_id"], raw_bytes, media_type="application/json")
                spec1 = arts.seal(r1["run_id"], spec_bytes, media_type="application/json")
                s1.record_source("meter_raw_1", raw1.ref)
                ing1 = s1.dispatch("gx_run", {"method": "meter-telemetry-ingest@3", "inputs": [{"role": "raw_telemetry", "ref": raw1.ref}]})
                bal1 = s1.dispatch("gx_run", {"method": "meter-energy-balance@3", "inputs": [{"role": "telemetry_series", "ref": ing1["outputs"]["telemetry_series.json"]}, {"role": "meter_spec", "ref": spec1.ref}]})
                self.assertEqual(bal1["scientific_verdict"], "VERIFIED")

                # Run 2 seals identical input bytes and calls gx_run with ops={"reuse": True} -> ZERO new jobs submitted!
                raw2 = arts.seal(r2["run_id"], raw_bytes, media_type="application/json")
                spec2 = arts.seal(r2["run_id"], spec_bytes, media_type="application/json")
                ing2 = s2.dispatch("gx_run", {"method": "meter-telemetry-ingest@3", "inputs": [{"role": "raw_telemetry", "ref": raw2.ref}], "ops": {"reuse": True}})
                self.assertTrue(ing2["reused"])
                self.assertEqual(ing2["reused_from_run"], r1["run_id"])
                bal2 = s2.dispatch("gx_run", {
                    "method": "meter-energy-balance@3",
                    "inputs": [{"role": "telemetry_series", "ref": ing2["outputs"]["telemetry_series.json"]}, {"role": "meter_spec", "ref": spec2.ref}],
                    "ops": {"reuse": True},
                })
                self.assertTrue(bal2["reused"])
                self.assertEqual(bal2["scientific_verdict"], "VERIFIED")
                r2_jobs = store.conn.execute("SELECT COUNT(*) FROM jobs WHERE run_id=?", (r2["run_id"],)).fetchone()[0]
                self.assertEqual(r2_jobs, 0, "Reuse hit must NOT spawn a new job!")

                # Run 2 publishing with require_verified=True citing reused output SEALS as INDEPENDENTLY_VERIFIED!
                pub2 = s2.dispatch("gx_publish", {"report": "Conserved via verified reused output.", "refs": [bal2["outputs"]["balance.json"]], "verdict": "SUPPORTED", "require_verified": True})
                self.assertTrue(pub2["sealed"], pub2)
                self.assertEqual(pub2["verification_tier"], "INDEPENDENTLY_VERIFIED")

                # Retract original source in Run 1 BEFORE Run 2 runs any fresh job -> Run 2's reused output MUST BLOCK AND Run 3 MUST MISS reuse!
                s1.retract_source("meter_raw_1", ref=raw1.ref, reason="sensor_drift")
                pub2_after = s2.dispatch("gx_publish", {"report": "Conserved via verified reused output.", "refs": [bal2["outputs"]["balance.json"]], "verdict": "SUPPORTED", "require_verified": True})
                self.assertFalse(pub2_after["sealed"], "Retraction in Run 1 MUST invalidate Run 2's reused output!")

                raw3 = arts.seal(r3["run_id"], raw_bytes, media_type="application/json")
                ing3 = s3.dispatch("gx_run", {"method": "meter-telemetry-ingest@3", "inputs": [{"role": "raw_telemetry", "ref": raw3.ref}], "ops": {"reuse": True}})
                self.assertFalse(ing3.get("reused", False), "Run 3 MUST NOT reuse a job whose upstream source was retracted!")

                # Without ops={"reuse": True}, Run 2 runs fresh!
                ing2_fresh = s2.dispatch("gx_run", {"method": "meter-telemetry-ingest@3", "inputs": [{"role": "raw_telemetry", "ref": raw2.ref}]})
                self.assertFalse(ing2_fresh.get("reused", False))

                # Free local script with mutable side helper MUST NEVER falsely reuse across runs!
                (root / "work" / "side_factor.py").write_text("FACTOR = 3\n", encoding="utf-8")
                (root / "work" / "use_side.py").write_text(
                    "import json, os, side_factor\nfrom pathlib import Path\n"
                    "(Path(os.environ['GX_OUT_DIR'])/'v.json').write_text(json.dumps({'v': side_factor.FACTOR}))\n",
                    encoding="utf-8",
                )
                rs1 = s1.dispatch("gx_run", {"method": "./use_side.py", "ops": {"reuse": True}})
                self.assertEqual(s1.gx_find(ref=rs1["outputs"]["v.json"])["preview"], {"v": 3})
                (root / "work" / "side_factor.py").write_text("FACTOR = 5\n", encoding="utf-8")
                rs2 = s2.dispatch("gx_run", {"method": "./use_side.py", "ops": {"reuse": True}})
                self.assertFalse(rs2.get("reused", False))
                self.assertEqual(s2.gx_find(ref=rs2["outputs"]["v.json"])["preview"], {"v": 5})

                # ops.reuse="false" (non-bool) rejected cleanly; heldout_seeds bypasses reuse!
                with self.assertRaises(SchemaInvalid):
                    s2.dispatch("gx_run", {"method": "meter-telemetry-ingest@3", "inputs": [{"role": "raw_telemetry", "ref": raw2.ref}], "ops": {"reuse": "false"}})
                ho_res = s2.dispatch("gx_run", {
                    "method": "meter-telemetry-ingest@3",
                    "inputs": [{"role": "raw_telemetry", "ref": raw2.ref}],
                    "params": {"search_seeds": [1], "heldout_seeds": [77]},
                    "ops": {"reuse": True},
                })
                self.assertFalse(ho_res.get("reused", False), "heldout_seeds must NEVER hit reuse cache!")
            finally:
                s1.close(); s2.close(); s3.close(); store.close()

    def test_09_seat1_seat2_rigor_closures_proxy_xlsx_pdf_board_reuse_and_bg(self) -> None:
        """Closes all Seat 1 P0/P1 and Seat 2 P1 findings with zero added bureaucracy."""
        import urllib.request
        import zipfile
        from gx_core.v3.evidence import fold, run_post_filter
        from gx_core.v3.materials import load_rows_from_material, preview_material
        from gx_core.v3.session import _ClashProxyEnforcer, CLASH_HTTP_PROXY

        # 1. P0-5 + HTTPS Host header: Mandatory Clash proxy routes to 127.0.0.1:7890 while preserving destination Host: arxiv.org!
        enf = _ClashProxyEnforcer(CLASH_HTTP_PROXY)
        old_np = os.environ.get("NO_PROXY")
        os.environ["NO_PROXY"] = "*"
        try:
            req_ext = urllib.request.Request("https://arxiv.org/pdf/2401.12345.pdf")
            enf.https_request(req_ext)
            self.assertEqual(req_ext.host, "127.0.0.1:7890")
            self.assertEqual(req_ext.get_header("Host"), "arxiv.org")
            req_loc = urllib.request.Request("http://127.0.0.1:9999/test")
            enf.http_request(req_loc)
            self.assertEqual(req_loc.host, "127.0.0.1:9999")
        finally:
            if old_np is None:
                os.environ.pop("NO_PROXY", None)
            else:
                os.environ["NO_PROXY"] = old_np

        with tempfile.TemporaryDirectory(prefix="gx_v31_t9_") as td:
            root = Path(td)
            store, arts, bud, eng, r1, s1 = _make_session(root, load_installed=True, run_name="rigor-r1")
            r2 = store.create_run("rigor-r2")
            s2 = ResearchSession(store, arts, bud, eng, run_id=r2["run_id"], work_dir=root / "work", budget_ref="b1", load_installed_catalog=True)
            try:
                # 2. P0-4: Conflicting obs (even with supports=["H_conf"] ALONE, no hypothesis_ids!) does NOT endorse H!
                s1.dispatch("gx_send", {"to": "board", "text": "H_conf", "hypothesis_id": "H_conf", "relation": "propose", "prediction": {"metric": "x", "direction": "le", "threshold": 0.0}}, issue="p04")
                s1.dispatch("gx_send", {
                    "to": "board", "text": "Conflict via supports alone",
                    "observation": {"observation_id": "obs_conf", "supports": ["H_conf"], "metric": "x", "value": 5.0},
                }, issue="p04")
                pub_c = s1.gx_publish("Trying to support H_conf", verdict="SUPPORTED", claims=["H_conf"], issue="p04")
                self.assertFalse(pub_c["sealed"], "Obs failing H's numeric prediction must NOT endorse H even via supports alone!")

                # P0-2: Whole-table consumption traverses row-only ancestry; same-ms cross-run retraction works!
                f_brd = fold([
                    {"event_id": 1, "ts": 1000, "run_id": "run_a", "kind": "source.retracted", "payload": {"origin_run": "run_z", "source_id": "s1"}},
                    {"event_id": 2, "ts": 1000, "run_id": "run_z", "kind": "source.acquired", "payload": {"origin_run": "run_z", "source_id": "s1", "ref": "art_z"}},
                    {"event_id": 3, "ts": 1001, "run_id": "run_a", "kind": "source.derived", "payload": {"origin_run": "run_a", "ref": "tbl_a", "row_lineage": [{"row_id": "r1", "parent_edges": [{"origin_run": "run_z", "ref": "art_z"}]}]}},
                ], primary_run_id="run_a")
                self.assertIn("run_z::art_z", f_brd["retracted_refs"])
                from gx_core.v3.evidence import resolve_retraction
                r_st_wt, _ = resolve_retraction(
                    [{"origin_run": "run_a", "ref": "tbl_a"}],
                    {tuple(x.split("::", 1)) for x in f_brd["retracted_sources"]},
                    {tuple(x.split("::", 1)) for x in f_brd["retracted_refs"]},
                    {tuple(k.split("::", 1)): v for k, v in f_brd["derived_parents"].items()},
                    derived_row_parents={tuple(k.split("::", 2)): v for k, v in f_brd["derived_row_parents"].items()},
                )
                self.assertEqual(r_st_wt, "RETRACTED")

                # P1-2 & callable ops.reuse: live literature search is NOT reusable; Python callables keep ops.reuse!
                ax_spec = s1.catalog.resolve_method("arxiv-search@2")
                self.assertIsNotNone(ax_spec)
                self.assertFalse(ax_spec.reusable)
                seen_ops: dict = {}
                s1.add_tool("echo_ops", lambda inputs, params, ops: seen_ops.update(ops) or {"ok": True})
                s1.dispatch("gx_run", {"method": "echo_ops", "ops": {"reuse": "custom_val"}})
                self.assertEqual(seen_ops.get("reuse"), "custom_val")

                # 3. P0-1 & P0-3: Reuse returns job_id=None, op_id idempotent, interrupted reuse doesn't steal unrelated job, job_id-only obs respects retraction!
                window = {"start": "2026-11-01T00:00:00Z", "end": "2026-11-01T01:00:00Z"}
                raw_b = json.dumps({
                    "site_id": "sr", "unit": "kWh", "window": window, "cadence_minutes": 30,
                    "expected_channels": ["a"], "reported_loss_kwh": 0.0,
                    "intervals": [{"ts": "2026-11-01T00:00:00Z", "main_kwh": 10.0, "submeters": {"a": 10.0}}, {"ts": "2026-11-01T00:30:00Z", "main_kwh": 10.0, "submeters": {"a": 10.0}}],
                }).encode("utf-8")
                spec_b = json.dumps({"site_id": "sr", "unit": "kWh", "window": window, "tolerance_kwh": 2.0, "expected_channels": ["a"]}).encode("utf-8")
                raw1 = arts.seal(r1["run_id"], raw_b, media_type="application/json")
                spec1 = arts.seal(r1["run_id"], spec_b, media_type="application/json")
                s1.record_source("m_raw", raw1.ref)
                j_ing = s1.dispatch("gx_run", {"method": "meter-telemetry-ingest@3", "inputs": [{"role": "raw_telemetry", "ref": raw1.ref}]})
                j_bal = s1.dispatch("gx_run", {"method": "meter-energy-balance@3", "inputs": [{"role": "telemetry_series", "ref": j_ing["outputs"]["telemetry_series.json"]}, {"role": "meter_spec", "ref": spec1.ref}]})
                self.assertEqual(j_bal["scientific_verdict"], "VERIFIED")

                # Verified refuting-only obs (using j_bal) must NOT satisfy require_verified=True for exploratory H_exp!
                s1.record_observation({"observation_id": "obs_ref_ver", "issue": "p04_ver", "refutes": ["H_other"], "job_id": j_bal["job_id"], "output_ref": j_bal["outputs"]["balance.json"], "output_name": "balance.json"})
                s1.record_observation({"observation_id": "obs_exp_sup", "issue": "p04_ver", "supports": ["H_exp"]})
                self.assertFalse(s1.gx_publish("Claiming verified", verdict="SUPPORTED", require_verified=True, issue="p04_ver")["sealed"])

                # Same op_id on reuse returns IDENTICAL output ref; job_id is None!
                raw2 = arts.seal(r2["run_id"], raw_b, media_type="application/json")
                reu_a = s2.dispatch("gx_run", {"method": "meter-telemetry-ingest@3", "inputs": [{"role": "raw_telemetry", "ref": raw2.ref}], "ops": {"reuse": True}, "op_id": "op_reuse_1"})
                reu_b = s2.dispatch("gx_run", {"method": "meter-telemetry-ingest@3", "inputs": [{"role": "raw_telemetry", "ref": raw2.ref}], "ops": {"reuse": True}, "op_id": "op_reuse_1"})
                self.assertIsNone(reu_a["job_id"])
                self.assertEqual(reu_a["outputs"], reu_b["outputs"])

                # Interrupted reuse call recovers via op_id (NOT unrelated latest job!), AND unexecuted single call NEVER steals unrel.txt!
                (root / "work" / "unrel.py").write_text("import os\nfrom pathlib import Path\n(Path(os.environ['GX_OUT_DIR'])/'unrel.txt').write_text('x')\n", encoding="utf-8")
                s2.dispatch("gx_run", {"method": "./unrel.py"})
                with store.tx():
                    store.append(r2["run_id"], "agent.message", "lead", {
                        "seat_id": "lead",
                        "message": {"role": "assistant", "content": "", "tool_calls": [{"id": "tc_reu", "type": "function", "function": {"name": "gx_run", "arguments": json.dumps({"method": "meter-telemetry-ingest@3", "ops": {"reuse": True}, "op_id": "op_reuse_1"})}}]},
                    })
                loop2 = ResearchAgentLoop(s2, llm=lambda *a, **kw: {"content": "ok", "tool_calls": []})
                rebuilt, _ = loop2._reconstruct_messages("lead", "go", blind=False)
                rec_msg = json.loads([m["content"] for m in rebuilt if m.get("tool_call_id") == "tc_reu"][-1])
                self.assertEqual(rec_msg["status"], "recovered_after_interruption")
                self.assertIn("telemetry_series.json", rec_msg.get("outputs", {}))
                self.assertNotIn("unrel.txt", rec_msg.get("outputs", {}))
                # Unexecuted ordinary single tool call with fresh op_id MUST NOT steal unrel.txt!
                with store.tx():
                    store.append(r2["run_id"], "agent.message", "lead", {
                        "seat_id": "lead",
                        "message": {"role": "assistant", "content": "", "tool_calls": [{"id": "tc_never", "type": "function", "function": {"name": "gx_run", "arguments": json.dumps({"method": "meter-telemetry-ingest@3", "op_id": "never_ran_op"})}}]},
                    })
                rebuilt2, _ = loop2._reconstruct_messages("lead", "go", blind=False)
                rec_never = json.loads([m["content"] for m in rebuilt2 if m.get("tool_call_id") == "tc_never"][-1])
                self.assertEqual(rec_never["status"], "not_executed_before_interruption")
                self.assertNotIn("job_id", rec_never)

                # Unchanged local-file cache-miss retry with same op_id succeeds idempotently; modified bytes raise IdempotencyConflict!
                raw_miss_b = raw_b.replace(b'"sr"', b'"sr_miss"')
                (root / "work" / "raw_path.json").write_bytes(raw_miss_b)
                lp1 = s2.dispatch("gx_run", {"method": "meter-telemetry-ingest@3", "inputs": [{"role": "raw_telemetry", "path": "raw_path.json"}], "ops": {"reuse": True}, "op_id": "by-path-miss"})
                self.assertFalse(lp1["reused"])
                lp2 = s2.dispatch("gx_run", {"method": "meter-telemetry-ingest@3", "inputs": [{"role": "raw_telemetry", "path": "raw_path.json"}], "ops": {"reuse": True}, "op_id": "by-path-miss"})
                self.assertEqual(lp1["job_id"], lp2["job_id"])
                self.assertEqual(lp1["outputs"], lp2["outputs"])
                (root / "work" / "raw_path.json").write_bytes(raw_b.replace(b'"sr"', b'"sr_modified"'))
                with self.assertRaises(IdempotencyConflict):
                    s2.dispatch("gx_run", {"method": "meter-telemetry-ingest@3", "inputs": [{"role": "raw_telemetry", "path": "raw_path.json"}], "ops": {"reuse": True}, "op_id": "by-path-miss"})

                # P0-1: Retracting SOLE output balance.json blocks EVEN a bare job_id-only observation (no output_name, no output_ref)!
                s1.retract_source("bal_out", ref=j_bal["outputs"]["balance.json"], reason="bad_output")
                s2.record_observation({"observation_id": "obs_bare_jid", "issue": "jid_ret", "supports": ["H_jid"], "job_id": j_bal["job_id"]})
                self.assertFalse(s2.gx_publish("Citing retracted output via bare job_id", verdict="SUPPORTED", claims=["H_jid"], require_verified=True, issue="jid_ret")["sealed"])

                # 4. P1-8: Empty GX_METHOD_SPEC argv_template rejected!
                (root / "work" / "empty_spec.py").write_text("GX_METHOD_SPEC = {'id': 'empty@1', 'argv_template': []}\n", encoding="utf-8")
                with self.assertRaises(SchemaInvalid):
                    s1.dispatch("gx_run", {"method": "./empty_spec.py"})

                # 5. P1-9: XLSX relative rels (`../worksheets/sheet1.xml`) work; unknown sheet name errors cleanly (NO silent Sheet1)!
                xp = root / "work" / "rel_test.xlsx"
                with zipfile.ZipFile(str(xp), "w") as zf:
                    zf.writestr("xl/workbook.xml", '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Activity Data 24 h" sheetId="1" r:id="rId1"/></sheets></workbook>')
                    zf.writestr("xl/_rels/workbook.xml.rels", '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Target="../xl/worksheets/sheet1.xml"/></Relationships>')
                    zf.writestr("xl/worksheets/sheet1.xml", '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>Val</t></is></c></row><row r="2"><c r="A2"><v>42</v></c></row></sheetData></worksheet>')
                px_ok = preview_material(xp)
                self.assertEqual(px_ok["rows"][1]["cells"]["A"], 42)
                px_miss = preview_material(xp, query="sheet=Activity Data 24h")
                self.assertIn("error", px_miss)
                self.assertEqual(px_miss["available_sheets"], ["Activity Data 24 h"])
                with self.assertRaises(SchemaInvalid):
                    load_rows_from_material(xp, sheet="Activity Data 24h")

                # 6. P1-11 & P1-12: UTF-8 BOM + lossless CSV IDs ('001','1','1e3','1000.0'), excludes eligible=0/retracted=1, NaN & dup headers!
                csv_p = root / "work" / "ids.csv"
                csv_p.write_text("\ufeffid,ddg,eligible,retracted,ddg\n001,-2.0,1,0,9.0\n1,-3.0,0,0,9.0\n002,-4.0,1,1,9.0\n003,nan,1,0,9.0\n1e3,-2.5,1,0,9.0\n1000.0,0.5,1,0,9.0\n", encoding="utf-8")
                rows_c = load_rows_from_material(csv_p)
                self.assertEqual([r["id"] for r in rows_c], ["001", "1", "002", "003", "1e3", "1000.0"])
                self.assertIn("ddg__2", rows_c[0])
                pf = run_post_filter(rows_c, criteria_version="v1", metric="ddg", threshold=-1.0)
                self.assertEqual(pf["passed_ids"], ["001", "1e3"])
                self.assertEqual(pf["failed_ids"], ["1000.0"])
                self.assertEqual(pf["excluded_ids"], ["1", "002"])
                self.assertEqual(pf["missing_ids"], ["003"])
                with self.assertRaises(SchemaInvalid):
                    s1.dispatch("gx_run", {"method": "post_filter@builtin", "inputs": [{"role": "table", "path": "ids.csv"}], "params": {"rows": [{"id": "x", "ddg": -5}], "metric": "ddg", "threshold": -1}})
                pf_alias = s1.dispatch("gx_run", {"method": "post_filter@builtin", "inputs": [{"role": "table", "path": "ids.csv"}], "params": {"metric": "ddg", "threshold": -1.0}})
                self.assertEqual(pf_alias["passed_ids"], ["001", "1e3"])

                # 7. P1-7: MCP restart does NOT redeliver already-acknowledged notifications!
                srv1 = GXv3MCPServer(s2, seat_id="lead")
                s2.gx_send("lead", "hello_once", seat_id="lead")  # self-send ignored
                d_sub = s2.dispatch("gx_delegate", {"question": "ping"})
                s2.gx_send("lead", "real_child_msg", seat_id=d_sub["seat_id"])
                r_n1 = srv1.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "gx_find", "arguments": {"kind": "jobs"}}})
                self.assertTrue(any("real_child_msg" in n for n in (json.loads(r_n1["result"]["content"][0]["text"]).get("_gx_notifications") or [])))
                # Simulate fresh MCP server restart on same DB -> MUST NOT redeliver!
                srv2 = GXv3MCPServer(s2, seat_id="lead")
                r_n2 = srv2.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "gx_find", "arguments": {"kind": "jobs"}}})
                self.assertNotIn("_gx_notifications", json.loads(r_n2["result"]["content"][0]["text"]))

                # 8. P1-4: Two independent Store connections (simulating two OS processes) pick DISJOINT CPU cores!
                if hasattr(os, "sched_getaffinity") and len(os.sched_getaffinity(0)) >= 4:
                    (root / "work" / "hold2.py").write_text(
                        "GX_METHOD_SPEC = {'id': 'hold2@1', 'resources': {'cpu_threads': 2, 'wall_seconds': 20, 'memory_mib': None}}\n"
                        "import json, os, time\nfrom pathlib import Path\ntime.sleep(1.5)\n"
                        "(Path(os.environ['GX_OUT_DIR'])/'c.json').write_text(json.dumps({'cores': sorted(os.sched_getaffinity(0))}))\n",
                        encoding="utf-8",
                    )
                    store_b = open_store(root / "proj.db")
                    try:
                        arts_b = ArtifactStore(store_b, root / "objects")
                        bud_b = BudgetLedger(store_b)
                        eng_b = ComputeEngine(store_b, arts_b, bud_b, root / "jobs", verifier_registry=V3VerifierRegistry())
                        sb = ResearchSession(store_b, arts_b, bud_b, eng_b, run_id=r2["run_id"], work_dir=root / "work", budget_ref="b1", load_installed_catalog=False)
                        ja = s2.dispatch("gx_run", {"method": "./hold2.py", "params": {"k": 1}, "wait": False})
                        jb = sb.dispatch("gx_run", {"method": "./hold2.py", "params": {"k": 2}, "wait": False})
                        self.assertTrue(set(ja["cpu_cores"]).isdisjoint(set(jb["cpu_cores"])), f"Cross-process overlap: {ja['cpu_cores']} vs {jb['cpu_cores']}")
                        eng.wait(ja["job_id"], timeout_seconds=15.0)
                        eng_b.wait(jb["job_id"], timeout_seconds=15.0)
                        sb.close()
                    finally:
                        store_b.close()
            finally:
                s1.close(); s2.close(); store.close()


if __name__ == "__main__":
    unittest.main()
