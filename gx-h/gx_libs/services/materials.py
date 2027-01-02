"""Zero-ceremony multimodal & scientific material previews (peripheral service in gx_libs/services/)."""
from __future__ import annotations

import base64
import csv
import importlib
import io
import json
import math
import os
from pathlib import Path
import posixpath
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any, Mapping
import xml.etree.ElementTree as ET
import zipfile

from gx_core.errors import SchemaInvalid
from gx_core.v2.store import strict_json_loads

_REF_MENTION_RE = re.compile(
    r"\b(?:Fig(?:ure)?\.?|Table|Supplementary\s+(?:Fig(?:ure)?\.?|Table|Data))\s+S?\d+[A-Za-z]?(?:\.\d+)?\b",
    re.IGNORECASE,
)


def sniff_image_mime(raw: bytes) -> str | None:
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if raw[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return "image/webp" if (len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP") else None


def _is_pdf(path: Path, head: bytes, media_type: str) -> bool:
    return head[:16].lstrip().startswith(b"%PDF-") or path.suffix.lower() == ".pdf" or "pdf" in (media_type or "").lower()


def _is_xlsx(path: Path, head: bytes, media_type: str) -> bool:
    if path.suffix.lower() in (".xlsx", ".xlsm") or "spreadsheetml" in (media_type or "").lower():
        return True
    if head[:4] == b"PK\x03\x04":
        try:
            with zipfile.ZipFile(path, "r") as zf:
                return "xl/workbook.xml" in zf.namelist()
        except Exception:
            return False
    return False


def _parse_query(query: str | None) -> dict[str, str]:
    q = str(query or "").strip()
    if not q:
        return {}
    parts = [p.strip() for p in re.split(r"[;&]+", q) if p.strip()]
    if len(parts) == 1 and "=" in parts[0] and " " in parts[0] and not parts[0].lower().startswith("sheet="):
        parts = [p.strip() for p in parts[0].split() if p.strip()]
    return {k.strip().lower(): v.strip() for p in parts if "=" in p for k, v in (p.split("=", 1),)}


def _parse_range(raw: str | None, default_start: int, default_end: int, *, max_span: int) -> tuple[int, int]:
    s = (raw or "").strip()
    if not s:
        return default_start, default_end
    if m := re.fullmatch(r"(\d+)\s*[-:]\s*(\d+)", s):
        a, b = sorted((max(1, int(m.group(1))), max(1, int(m.group(2)))))
        return a, min(b, a + max_span - 1)
    return (max(1, int(s)), max(1, int(s))) if s.isdigit() else (default_start, default_end)


def _col_letter(idx_1based: int) -> str:
    out, n = [], idx_1based
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out.append(chr(ord("A") + rem))
    return "".join(reversed(out))


def _col_index(letters: str) -> int:
    n = 0
    for ch in letters.upper():
        if "A" <= ch <= "Z":
            n = n * 26 + (ord(ch) - ord("A") + 1)
    return n


def _xml_local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _clean_cell(val: Any) -> Any:
    return val if (val is None or isinstance(val, (bool, int, str)) or (isinstance(val, float) and math.isfinite(val))) else str(val)


def _read_xlsx_workbook_meta(zf: zipfile.ZipFile) -> tuple[list[dict[str, str]], list[str]]:
    """Pure-stdlib OOXML parser for workbook sheets, states, targets, and shared strings."""
    names = set(zf.namelist())
    rels: dict[str, str] = {}
    if "xl/_rels/workbook.xml.rels" in names:
        for el in ET.fromstring(zf.read("xl/_rels/workbook.xml.rels")):
            if _xml_local(el.tag) == "Relationship" and el.attrib.get("Id") and el.attrib.get("Target"):
                tgt = el.attrib["Target"]
                norm = posixpath.normpath(tgt.lstrip("/")) if tgt.startswith("/") else posixpath.normpath(posixpath.join("xl", tgt))
                if norm not in names and not norm.startswith("xl/") and f"xl/{norm}" in names:
                    norm = f"xl/{norm}"
                rels[el.attrib["Id"]] = norm
    sheets: list[dict[str, str]] = []
    if "xl/workbook.xml" in names:
        for el in ET.fromstring(zf.read("xl/workbook.xml")).iter():
            if _xml_local(el.tag) == "sheet":
                rid = next((v for k, v in el.attrib.items() if k.endswith("}id") or k == "r:id"), "")
                idx = len(sheets) + 1
                sheets.append({
                    "name": el.attrib.get("name") or f"Sheet{idx}",
                    "state": el.attrib.get("state") or "visible",
                    "target": rels.get(rid) or f"xl/worksheets/sheet{idx}.xml",
                })
    shared = (
        ["".join(t.text or "" for t in si.iter() if _xml_local(t.tag) == "t") for si in ET.fromstring(zf.read("xl/sharedStrings.xml")) if _xml_local(si.tag) == "si"]
        if "xl/sharedStrings.xml" in names else []
    )
    return sheets, shared


def _parse_xlsx_sheet_rows(zf: zipfile.ZipFile, target: str, shared: list[str], *, start_row: int = 1, end_row: int | None = None, include_all_formulas: bool = False) -> tuple[list[dict[str, Any]], int, int]:
    if target not in zf.namelist():
        return [], 0, 0
    root, max_row, max_col, rows_out, seq_r = ET.fromstring(zf.read(target)), 0, 0, [], 0
    for el in root:
        if _xml_local(el.tag) == "dimension" and (m := re.search(r":([A-Z]+)(\d+)$", el.attrib.get("ref") or "")):
            max_col, max_row = max(max_col, _col_index(m.group(1))), max(max_row, int(m.group(2)))
    for row_el in root.iter():
        if _xml_local(row_el.tag) != "row":
            continue
        r_attr = row_el.attrib.get("r")
        seq_r = int(r_attr) if (r_attr and r_attr.isdigit()) else (seq_r + 1)
        max_row = max(max_row, seq_r)
        if seq_r < start_row or (end_row is not None and seq_r > end_row):
            continue
        cells, formulas, seq_c = {}, {}, 0
        for c_el in row_el:
            if _xml_local(c_el.tag) != "c":
                continue
            cm = re.match(r"^([A-Z]+)", c_el.attrib.get("r") or "")
            col, seq_c = (cm.group(1), _col_index(cm.group(1))) if cm else (_col_letter(seq_c + 1), seq_c + 1)
            max_col, ctype, v_txt, f_txt, is_txt = max(max_col, seq_c), (c_el.attrib.get("t") or ""), None, None, None
            for ch in c_el:
                lt = _xml_local(ch.tag)
                if lt == "v":
                    v_txt = ch.text
                elif lt == "f":
                    f_txt = ch.text
                elif lt == "is":
                    is_txt = "".join(t.text or "" for t in ch.iter() if _xml_local(t.tag) == "t")
            val = (shared[int(v_txt)] if 0 <= int(v_txt) < len(shared) else v_txt) if (ctype == "s" and v_txt is not None and v_txt.isdigit()) else ((is_txt or "") if ctype == "inlineStr" else ((v_txt == "1") if (ctype == "b" and v_txt is not None) else (v_txt if ctype in ("str", "e") else (_coerce_scalar(v_txt) if v_txt else None))))
            if val is not None:
                cells[col] = _clean_cell(val)
            if f_txt and (include_all_formulas or col not in cells):
                formulas[col] = f_txt if f_txt.startswith("=") else f"={f_txt}"
        rows_out.append({"row": seq_r, "cells": cells, **({"formulas": formulas} if formulas else {})})
    return rows_out, max_row, max_col


def _select_xlsx_sheet(raw_sheets: list[dict[str, str]], req_sheet: str | None) -> dict[str, str] | None:
    if not req_sheet:
        return raw_sheets[0]
    low = req_sheet.lower()
    return next((sm for sm in raw_sheets if sm["name"] == req_sheet or sm["name"].lower() == low), None)


def preview_xlsx(path: Path, *, query: str | None = None) -> dict[str, Any]:
    q = _parse_query(query)
    start_row, end_row = _parse_range(q.get("rows") or q.get("row"), 1, 12, max_span=80)
    need_formulas, req_sheet = q.get("formulas", "").lower() in ("1", "true", "yes"), q.get("sheet")
    with zipfile.ZipFile(str(path), "r") as zf:
        raw_sheets, shared = _read_xlsx_workbook_meta(zf)
        if not raw_sheets:
            return {"format": "xlsx", "sheets": [], "preview": "<empty workbook>"}
        if (target := _select_xlsx_sheet(raw_sheets, req_sheet)) is None:
            avail = [sm["name"] for sm in raw_sheets]
            return {"format": "xlsx", "error": f"sheet {req_sheet!r} not found; available sheets: {avail}", "available_sheets": avail, "sheets": [{"name": sm["name"], "state": sm["state"]} for sm in raw_sheets], "preview": f"Sheet {req_sheet!r} not found (available: {avail})."}
        sheets_info, selected_rows = [], []
        for sm in raw_sheets:
            rows_out, mrow, mcol = _parse_xlsx_sheet_rows(zf, sm["target"], shared, start_row=(start_row if sm is target else 1), end_row=(end_row if sm is target else 0), include_all_formulas=need_formulas)
            if sm is target:
                selected_rows = rows_out
            sheets_info.append({"name": sm["name"], "state": sm["state"], "max_row": mrow, "max_column": mcol})
        return {"format": "xlsx", "sheets": sheets_info, "selected_sheet": target["name"], "row_range": [start_row, end_row], "rows": selected_rows, "preview": f"XLSX workbook ({len(sheets_info)} sheets); showing {target['name']!r} rows {start_row}-{end_row}.", "usage_hint": "Pass query='sheet=<name>;rows=1-40' (or ';formulas=true') to inspect any sheet or row slice."}


def _flatten_pdf_outline(reader: Any, items: Any, *, depth: int = 0, out: list[dict[str, Any]] | None = None, limit: int = 60) -> list[dict[str, Any]]:
    acc = out if out is not None else []
    for item in (items or ()):
        if len(acc) >= limit:
            break
        if isinstance(item, list):
            _flatten_pdf_outline(reader, item, depth=depth + 1, out=acc, limit=limit)
            continue
        if not (title := str(getattr(item, "title", "") or "").strip()):
            continue
        try:
            page_num: int | None = int(reader.get_destination_page_number(item)) + 1
        except Exception:
            page_num = None
        acc.append({"title": title[:160], "depth": depth, "page": page_num})
    return acc


def _extract_pdf_page_images(page: Any) -> list[tuple[str, bytes, str | None]]:
    try:
        return [(str(getattr(im, "name", f"img_{i}")), bytes(im.data), sniff_image_mime(im.data)) for i, im in enumerate(list(getattr(page, "images", ())))]
    except Exception:
        return []


def _load_domain_previewers() -> dict[str, str]:
    out, ddir = {}, Path(__file__).resolve().parents[2] / "gx_libs" / "domains"
    if not ddir.is_dir():
        return out
    for p in sorted(ddir.glob("*.json")):
        try:
            doc = strict_json_loads(p.read_bytes(), require_object=True)
        except Exception:
            continue
        for ext, target in (doc.get("previewers") or {}).items():
            if isinstance(target, str) and ":" in target:
                k = str(ext).strip().lower()
                out[k if k.startswith(".") else f".{k}"] = target.strip()
    return out


def _run_domain_previewer(path: Path, *, query: str | None, max_image_bytes: int) -> dict[str, Any] | None:
    if not (target := _load_domain_previewers().get(path.suffix.lower())):
        return None
    mod_name, fn_name = target.split(":", 1)
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", mod_name) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", fn_name):
        return None
    try:
        res = getattr(importlib.import_module(mod_name), fn_name)(path, query=query, max_image_bytes=max_image_bytes)
        return dict(res) if isinstance(res, Mapping) else None
    except Exception:
        return None


def _render_pdf_page_png(path: Path, page_num: int, *, dpi: int = 150, max_dim: int = 2200) -> tuple[bytes | None, dict[str, Any]]:
    eff_dpi, pidx = max(72, min(240, int(dpi))), page_num - 1
    try:
        import fitz  # type: ignore
        with fitz.open(str(path)) as doc:
            pg = doc[pidx]
            z = min(eff_dpi / 72.0, max_dim / max(float(pg.rect.width), float(pg.rect.height), 1.0))
            pix = pg.get_pixmap(matrix=fitz.Matrix(z, z), alpha=False)
            return pix.tobytes("png"), {"renderer": "pymupdf", "width": int(pix.width), "height": int(pix.height), "dpi": eff_dpi}
    except ImportError:
        pass
    except Exception as exc:
        return None, {"error": f"pymupdf render error: {exc}"}
    try:
        import pypdfium2 as pdfium  # type: ignore
        pdf = pdfium.PdfDocument(str(path))
        try:
            pg = pdf[pidx]
            w_pt, h_pt = pg.get_size()
            sc = min(eff_dpi / 72.0, max_dim / max(float(w_pt), float(h_pt), 1.0))
            img = pg.render(scale=sc).to_pil()
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            return buf.getvalue(), {"renderer": "pypdfium2", "width": img.width, "height": img.height, "dpi": eff_dpi}
        finally:
            pdf.close()
    except ImportError:
        pass
    except Exception as exc:
        return None, {"error": f"pypdfium2 render error: {exc}"}
    if pdftoppm := shutil.which("pdftoppm"):
        try:
            with tempfile.TemporaryDirectory(prefix="gx_pdf_render_") as td:
                pref = str(Path(td) / "page")
                proc = subprocess.run([pdftoppm, "-png", "-r", str(eff_dpi), "-scale-to", str(max_dim), "-f", str(page_num), "-l", str(page_num), "-singlefile", str(path), pref], capture_output=True, timeout=20)
                if proc.returncode == 0 and Path(f"{pref}.png").is_file():
                    return Path(f"{pref}.png").read_bytes(), {"renderer": "pdftoppm", "dpi": eff_dpi}
        except Exception:
            pass
    if not os.environ.get("_GX_PDF_SUB"):
        cur_exe, pkg_root = os.path.abspath(sys.executable), str(Path(__file__).resolve().parents[2])
        sub_code = "import sys\nfrom pathlib import Path\nfrom gx_libs.services.materials import _render_pdf_page_png\npng, _ = _render_pdf_page_png(Path(sys.argv[1]), int(sys.argv[2]), dpi=int(sys.argv[3]), max_dim=int(sys.argv[4]))\nif png:\n    sys.stdout.buffer.write(png)\n"
        sub_env = {**os.environ, "_GX_PDF_SUB": "1", "PYTHONPATH": pkg_root + (os.pathsep + os.environ["PYTHONPATH"] if os.environ.get("PYTHONPATH") else "")}
        for c in dict.fromkeys(x for x in ("/opt/conda/bin/python3", shutil.which("python3")) if x and os.path.isfile(x) and os.access(x, os.X_OK)):
            if os.path.abspath(c) != cur_exe:
                try:
                    proc = subprocess.run([c, "-B", "-c", sub_code, str(path), str(page_num), str(eff_dpi), str(max_dim)], env=sub_env, capture_output=True, timeout=20)
                    if proc.returncode == 0 and proc.stdout.startswith(b"\x89PNG\r\n\x1a\n"):
                        return proc.stdout, {"renderer": f"subprocess:{Path(c).name}", "dpi": eff_dpi}
                except Exception:
                    continue
    return None, {"error": "no PDF page renderer (pymupdf/pypdfium2/pdftoppm) available"}


def preview_pdf(path: Path, *, query: str | None = None, max_image_bytes: int = 8 * 1024 * 1024) -> dict[str, Any]:
    """Progressive PDF inspection supporting BOTH `pypdf` and `fitz` (PyMuPDF)."""
    q = _parse_query(query)
    reader = fitz_doc = None
    try:
        from pypdf import PdfReader
        reader = PdfReader(str(path))
        num_pages = len(reader.pages)
    except ImportError:
        import fitz  # type: ignore
        fitz_doc = fitz.open(str(path))
        num_pages = len(fitz_doc)

    def _page_text(idx: int) -> tuple[str, int]:
        if reader is not None:
            pg = reader.pages[idx]
            try:
                ic = len(pg.images)
            except Exception:
                ic = 0
            return (pg.extract_text() or "").strip(), ic
        pg = fitz_doc[idx]
        return (pg.get_text("text") or "").strip(), len(pg.get_images())

    try:
        if "render" in q or "image" in q:
            is_render = "render" in q
            raw_spec = (q.get("render") if is_render else q.get("image")) or ""
            m = re.fullmatch(r"(?:page:)?(\d+)(?::(\d+))?", raw_spec.strip(), re.IGNORECASE)
            if not m:
                return {"format": "pdf", "pages": num_pages, "error": f"invalid visual query {raw_spec!r}; expected 'render=page:<N>', 'image=page:<N>', or 'image=page:<N>:<idx>'"}
            pno, idx_g = int(m.group(1)), m.group(2)
            if pno < 1 or pno > num_pages:
                return {"format": "pdf", "pages": num_pages, "error": f"page {pno} out of range 1..{num_pages}"}
            if is_render or idx_g is None:
                try:
                    req_dpi = int(q.get("dpi") or 150)
                except ValueError:
                    req_dpi = 150
                png_b, rmeta = _render_pdf_page_png(path, pno, dpi=req_dpi)
                if png_b is not None:
                    out_r: dict[str, Any] = {"format": "pdf_page_render", "pages": num_pages, "page": pno, "bytes": len(png_b), "mime_type": "image/png", **rmeta, "preview": f"Rendered full PDF page {pno}/{num_pages} as PNG ({len(png_b)} bytes, {rmeta.get('renderer')})."}
                    if len(png_b) <= max_image_bytes:
                        out_r["_mcp_image"] = {"data": base64.b64encode(png_b).decode("ascii"), "mimeType": "image/png"}
                    return out_r
                if is_render:
                    return {"format": "pdf", "pages": num_pages, "page": pno, "error": rmeta.get("error") or "page render failed"}
            img_idx = int(idx_g or "0")
            imgs = _extract_pdf_page_images(reader.pages[pno - 1]) if reader is not None else [
                (f"img_{i}.{d.get('ext', 'bin')}", d["image"], sniff_image_mime(d["image"]))
                for i, info in enumerate(fitz_doc[pno - 1].get_images(full=True))
                for d in (fitz_doc.extract_image(info[0]),)
            ]
            img_list = [{"index": i, "name": nm, "bytes": len(rb), "mime": mm} for i, (nm, rb, mm) in enumerate(imgs)]
            if not imgs or img_idx >= len(imgs):
                return {"format": "pdf", "pages": num_pages, "page": pno, "images": img_list, "preview": f"Page {pno} has {len(imgs)} extractable embedded images."}
            nm, raw, mime = imgs[img_idx]
            out: dict[str, Any] = {"format": "pdf_image", "pages": num_pages, "page": pno, "image_index": img_idx, "name": nm, "bytes": len(raw), "mime_type": mime, "images_on_page": img_list, "preview": f"Extracted PDF image page {pno} index {img_idx} ({mime or 'raw'}, {len(raw)} bytes)."}
            if mime and len(raw) <= max_image_bytes:
                out["_mcp_image"] = {"data": base64.b64encode(raw).decode("ascii"), "mimeType": mime}
            return out

        if "page" in q or "pages" in q:
            sp, ep = _parse_range(q.get("pages") or q.get("page"), 1, min(3, max(1, num_pages)), max_span=10)
            ep, slices, budget = min(ep, num_pages), [], 24_000
            for pno in range(sp, ep + 1):
                txt, ic = _page_text(pno - 1)
                if len(txt) > budget:
                    txt = txt[:budget] + "\n...[truncated]"
                budget = max(0, budget - len(txt))
                slices.append({"page": pno, "words": len(txt.split()), "images": ic, "refs_mentioned": list(dict.fromkeys(m.group(0) for m in _REF_MENTION_RE.finditer(txt)))[:10], "text": txt})
            return {"format": "pdf_pages", "total_pages": num_pages, "page_range": [sp, ep], "pages": slices, "preview": f"PDF pages {sp}-{ep} of {num_pages}."}

        meta_raw = (reader.metadata if reader is not None else fitz_doc.metadata) or {}
        meta = {k.lstrip("/").lower(): str(v) for k, v in meta_raw.items() if v} if isinstance(meta_raw, Mapping) else {}
        try:
            outline = _flatten_pdf_outline(reader, getattr(reader, "outline", None)) if reader is not None else [
                {"title": str(t)[:160], "depth": max(0, int(lvl) - 1), "page": int(pg)} for lvl, t, pg in (fitz_doc.get_toc() or ())[:60]
            ]
        except Exception:
            outline = []
        p_indices = list(range(num_pages)) if num_pages <= 60 else (list(range(40)) + list(range(num_pages - 20, num_pages)))
        page_index, p1_excerpt = [], ""
        for idx in p_indices:
            txt, ic = _page_text(idx)
            if idx == 0:
                p1_excerpt = txt[:1500]
            words = len(txt.split())
            lead = next((ln.strip()[:120] for ln in txt.splitlines() if ln.strip()), "")
            refs = list(dict.fromkeys(m.group(0) for m in _REF_MENTION_RE.finditer(txt)))[:6]
            page_index.append({"page": idx + 1, "words": words, "images": ic, "lead": lead, **({"refs": refs} if refs else {}), **({"image_only": True} if words < 15 and ic > 0 else {})})
        return {
            "format": "pdf", "total_pages": num_pages,
            "metadata": {k: meta[k] for k in ("title", "author", "subject", "creator") if k in meta},
            "outline": outline, "page_index": page_index, "page_1_excerpt": p1_excerpt,
            "preview": f"PDF document ({num_pages} pages, {len(outline)} outline entries).",
            "usage_hint": "Pass query='pages=2-4' for page text, query='render=page:3' (or 'image=page:3') to visually render a full page, or query='image=page:3:0' for a raw embedded figure.",
        }
    finally:
        if fitz_doc is not None:
            fitz_doc.close()


def preview_csv_tsv(path: Path, *, delimiter: str, query: str | None = None) -> dict[str, Any]:
    q = _parse_query(query)
    start_r, end_r = _parse_range(q.get("rows") or q.get("row"), 1, 15, max_span=100)
    rows_out, header, total = [], [], 0
    with path.open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
        for r_idx, row in enumerate(csv.reader(fh, delimiter=delimiter), start=1):
            total = r_idx
            if r_idx == 1:
                header = list(row)
            if start_r <= r_idx <= end_r:
                rows_out.append({"row": r_idx, "cells": {_col_letter(ci): v for ci, v in enumerate(row, start=1) if v != ""}})
    fmt = "tsv" if delimiter == "\t" else "csv"
    return {
        "format": fmt, "total_rows": total, "columns": {_col_letter(ci): h for ci, h in enumerate(header, start=1)},
        "row_range": [start_r, min(end_r, total)], "rows": rows_out,
        "preview": f"{fmt.upper()} table ({total} rows, {len(header)} cols); showing rows {start_r}-{min(end_r, total)}.",
    }


def preview_material(path: Path, *, media_type: str = "", query: str | None = None, max_image_bytes: int = 8 * 1024 * 1024) -> dict[str, Any]:
    p = Path(path)
    size = p.stat().st_size
    with p.open("rb") as fh:
        head = fh.read(64)
    if (img_mime := sniff_image_mime(head)) is not None:
        base_img: dict[str, Any] = {"format": "image", "mime_type": img_mime, "bytes": size}
        if size <= max_image_bytes:
            return {**base_img, "preview": f"<image {img_mime} {size} bytes>", "_mcp_image": {"data": base64.b64encode(p.read_bytes()).decode("ascii"), "mimeType": img_mime}}
        return {**base_img, "preview": f"<image {img_mime} {size} bytes exceeds {max_image_bytes}-byte inline limit>"}
    for pred, fn, fmt in ((_is_pdf, lambda: preview_pdf(p, query=query, max_image_bytes=max_image_bytes), "pdf"), (_is_xlsx, lambda: preview_xlsx(p, query=query), "xlsx")):
        if pred(p, head, media_type):
            try:
                return fn()
            except Exception as exc:
                return {"format": fmt, "bytes": size, "preview": f"<{fmt} parse error: {type(exc).__name__}: {exc}>"}
    sfx, mt = p.suffix.lower(), (media_type or "").lower()
    if sfx == ".tsv" or "tab-separated" in mt:
        return preview_csv_tsv(p, delimiter="\t", query=query)
    if sfx == ".csv" or "text/csv" in mt:
        return preview_csv_tsv(p, delimiter=",", query=query)
    if dom_prev := _run_domain_previewer(p, query=query, max_image_bytes=max_image_bytes):
        return dom_prev
    q = _parse_query(query)
    if "lines" in q or "line" in q:
        s_ln, e_ln = _parse_range(q.get("lines") or q.get("line"), 1, 80, max_span=200)
        lines, total_lines = [], 0
        with p.open("r", encoding="utf-8", errors="replace") as fh:
            for idx, ln in enumerate(fh, start=1):
                total_lines = idx
                if s_ln <= idx <= e_ln:
                    lines.append(ln.rstrip("\r\n"))
        return {"format": "text", "total_lines": total_lines, "line_range": [s_ln, min(e_ln, total_lines)], "preview": "\n".join(lines)[:16_000]}
    if "offset" in q or "chars" in q:
        try:
            off, n_ch = max(0, int(q.get("offset") or 0)), max(1, min(24_000, int(q.get("chars") or 8000)))
        except ValueError:
            off, n_ch = 0, 8000
        with p.open("rb") as fh:
            fh.seek(off)
            chunk = fh.read(n_ch)
        return {"format": "text", "bytes": size, "offset": off, "returned_bytes": len(chunk), "has_more": (off + len(chunk)) < size, "preview": chunk.decode("utf-8", errors="replace")}
    if size <= 65_536:
        raw = p.read_bytes()
        try:
            return {"format": "json", "preview": strict_json_loads(raw)}
        except Exception:
            try:
                return {"format": "text", "preview": raw.decode("utf-8")[:6000]}
            except UnicodeDecodeError:
                return {"format": "binary", "preview": f"<binary {size} bytes>"}
    with p.open("rb") as fh:
        sample = fh.read(8192)
    if b"\x00" not in sample:
        return {"format": "text", "truncated": True, "bytes": size, "preview": sample.decode("utf-8", errors="ignore")[:4000], "usage_hint": "Pass query='lines=1-80' to inspect specific lines."}
    return {"format": "binary", "bytes": size, "preview": f"<large artifact {size} bytes; blob={p}>"}


def _coerce_scalar(val: str) -> Any:
    s = val.strip()
    if not s:
        return None
    if s.lower() in ("true", "false"):
        return s.lower() == "true"
    if re.fullmatch(r"-?0\d+", s):
        return val
    try:
        return int(s)
    except ValueError:
        pass
    try:
        fv = float(s)
        return fv if math.isfinite(fv) else val
    except ValueError:
        return val
