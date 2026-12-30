"""Zero-ceremony multimodal & scientific material previews for GX v3.1 (zero host p0/bio imports).

Supports:
  - Magic-byte image sniffing (PNG/JPEG/WebP/GIF) -> native MCP image content blocks (`_mcp_image`).
  - Paper2Agent / Paper2Skill-style progressive PDF reading via lazy `pypdf` (structural inventory,
    outline/headings, per-page word/image counts, figure/table mentions, page-range text slices,
    and embedded PDF figure extraction via Pillow when present or pure-stdlib JPEG/RGB/Gray PNG).
  - Pure-stdlib lossless OOXML `.xlsx` inspection (`zipfile` + `xml.etree.ElementTree`),
    preserving ALL sheet names/states (including hidden), exact Excel column letters (`A..Z, AA..`),
    raw cached values, and formulas (zero third-party dependencies).
  - Lossless CSV/TSV preview and structured row loading for `post_filter`.
"""
from __future__ import annotations

import base64
import csv
import io
import json
import math
import os
from pathlib import Path
import posixpath
import re
import shutil
import struct
import subprocess
import sys
import tempfile
from typing import Any, Mapping
import xml.etree.ElementTree as ET
import zipfile
import zlib

from ..errors import SchemaInvalid
from ..v2.store import strict_json_loads

_REF_MENTION_RE = re.compile(
    r"\b(?:Fig(?:ure)?\.?|Table|Supplementary\s+(?:Fig(?:ure)?\.?|Table|Data))\s+S?\d+[A-Za-z]?(?:\.\d+)?\b",
    re.IGNORECASE,
)


def sniff_image_mime(raw: bytes) -> str | None:
    """Detect PNG/JPEG/GIF/WebP strictly from magic bytes (works even for application/octet-stream blobs)."""
    if len(raw) >= 8 and raw[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if len(raw) >= 3 and raw[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if len(raw) >= 6 and raw[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    return None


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
    if not query or not str(query).strip():
        return {}
    out: dict[str, str] = {}
    q = str(query).strip()
    parts = [p.strip() for p in re.split(r"[;&]+", q) if p.strip()]
    if len(parts) == 1 and "=" in parts[0] and " " in parts[0] and not parts[0].lower().startswith("sheet="):
        parts = [p.strip() for p in parts[0].split() if p.strip()]
    for part in parts:
        if "=" in part:
            k, v = part.split("=", 1)
            out[k.strip().lower()] = v.strip()
    return out


def _parse_range(raw: str | None, default_start: int, default_end: int, *, max_span: int) -> tuple[int, int]:
    if not raw:
        return default_start, default_end
    s = raw.strip()
    m = re.fullmatch(r"(\d+)\s*[-:]\s*(\d+)", s)
    if m:
        a, b = max(1, int(m.group(1))), max(1, int(m.group(2)))
        if b < a:
            a, b = b, a
        return a, min(b, a + max_span - 1)
    if s.isdigit():
        n = max(1, int(s))
        return n, n
    return default_start, default_end


def _col_letter(idx_1based: int) -> str:
    out: list[str] = []
    n = idx_1based
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out.append(chr(ord("A") + rem))
    return "".join(reversed(out))


def _clean_cell(val: Any) -> Any:
    if val is None or isinstance(val, (bool, int, str)):
        return val
    if isinstance(val, float):
        return val if math.isfinite(val) else str(val)
    return str(val)


def _col_index(letters: str) -> int:
    n = 0
    for ch in letters.upper():
        if "A" <= ch <= "Z":
            n = n * 26 + (ord(ch) - ord("A") + 1)
    return n


def _xml_local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _read_xlsx_workbook_meta(zf: zipfile.ZipFile) -> tuple[list[dict[str, Any]], list[str]]:
    """Pure-stdlib OOXML parser for workbook sheets, states, targets, and shared strings."""
    names = set(zf.namelist())
    rels: dict[str, str] = {}
    if "xl/_rels/workbook.xml.rels" in names:
        root_r = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
        for el in root_r:
            if _xml_local(el.tag) == "Relationship":
                rid = el.attrib.get("Id")
                tgt = el.attrib.get("Target") or ""
                if rid and tgt:
                    if tgt.startswith("/"):
                        norm_tgt = posixpath.normpath(tgt.lstrip("/"))
                    else:
                        norm_tgt = posixpath.normpath(posixpath.join("xl", tgt))
                    if norm_tgt not in names and not norm_tgt.startswith("xl/") and f"xl/{norm_tgt}" in names:
                        norm_tgt = f"xl/{norm_tgt}"
                    rels[rid] = norm_tgt
    sheets: list[dict[str, Any]] = []
    if "xl/workbook.xml" in names:
        root_wb = ET.fromstring(zf.read("xl/workbook.xml"))
        for idx, el in enumerate(root_wb.iter(), start=0):
            if _xml_local(el.tag) == "sheet":
                sname = el.attrib.get("name") or f"Sheet{len(sheets) + 1}"
                state = el.attrib.get("state") or "visible"
                rid = next((v for k, v in el.attrib.items() if k.endswith("}id") or k == "r:id"), None)
                tgt = rels.get(rid or "") or f"xl/worksheets/sheet{len(sheets) + 1}.xml"
                sheets.append({"name": sname, "state": state, "target": tgt})
    shared: list[str] = []
    if "xl/sharedStrings.xml" in names:
        root_ss = ET.fromstring(zf.read("xl/sharedStrings.xml"))
        for si in root_ss:
            if _xml_local(si.tag) == "si":
                parts = [t.text or "" for t in si.iter() if _xml_local(t.tag) == "t"]
                shared.append("".join(parts))
    return sheets, shared


def _parse_xlsx_sheet_rows(
    zf: zipfile.ZipFile,
    target: str,
    shared: list[str],
    *,
    start_row: int = 1,
    end_row: int | None = None,
    include_all_formulas: bool = False,
) -> tuple[list[dict[str, Any]], int, int]:
    """Parse one OOXML worksheet into lossless column-letter rows + (max_row, max_col)."""
    if target not in zf.namelist():
        return [], 0, 0
    root = ET.fromstring(zf.read(target))
    max_row, max_col = 0, 0
    for el in root:
        if _xml_local(el.tag) == "dimension":
            ref = el.attrib.get("ref") or ""
            m = re.search(r":([A-Z]+)(\d+)$", ref)
            if m:
                max_col = max(max_col, _col_index(m.group(1)))
                max_row = max(max_row, int(m.group(2)))
    rows_out: list[dict[str, Any]] = []
    seq_r = 0
    for row_el in root.iter():
        if _xml_local(row_el.tag) != "row":
            continue
        r_attr = row_el.attrib.get("r")
        r_idx = int(r_attr) if (r_attr and r_attr.isdigit()) else (seq_r + 1)
        seq_r = r_idx
        if r_idx > max_row:
            max_row = r_idx
        if r_idx < start_row or (end_row is not None and r_idx > end_row):
            continue
        cells: dict[str, Any] = {}
        formulas: dict[str, str] = {}
        seq_c = 0
        for c_el in row_el:
            if _xml_local(c_el.tag) != "c":
                continue
            cref = c_el.attrib.get("r") or ""
            cm = re.match(r"^([A-Z]+)", cref)
            if cm:
                col = cm.group(1)
                c_idx = _col_index(col)
                seq_c = c_idx
            else:
                seq_c += 1
                c_idx = seq_c
                col = _col_letter(c_idx)
            if c_idx > max_col:
                max_col = c_idx
            ctype = c_el.attrib.get("t") or ""
            v_txt: str | None = None
            f_txt: str | None = None
            is_txt: str | None = None
            for child in c_el:
                lt = _xml_local(child.tag)
                if lt == "v":
                    v_txt = child.text
                elif lt == "f":
                    f_txt = child.text
                elif lt == "is":
                    is_txt = "".join(t.text or "" for t in child.iter() if _xml_local(t.tag) == "t")
            val: Any = None
            if ctype == "s" and v_txt is not None and v_txt.isdigit():
                si = int(v_txt)
                val = shared[si] if 0 <= si < len(shared) else v_txt
            elif ctype == "inlineStr":
                val = is_txt or ""
            elif ctype == "b" and v_txt is not None:
                val = v_txt == "1"
            elif ctype in ("str", "e"):
                val = v_txt
            elif v_txt is not None and v_txt != "":
                val = _coerce_scalar(v_txt)
            if val is not None:
                cells[col] = _clean_cell(val)
            if f_txt:
                f_str = f_txt if f_txt.startswith("=") else f"={f_txt}"
                if include_all_formulas or col not in cells:
                    formulas[col] = f_str
        entry: dict[str, Any] = {"row": r_idx, "cells": cells}
        if formulas:
            entry["formulas"] = formulas
        rows_out.append(entry)
    return rows_out, max_row, max_col


def _select_xlsx_sheet(raw_sheets: list[dict[str, str]], req_sheet: str | None) -> dict[str, str] | None:
    if not req_sheet:
        return raw_sheets[0]
    for sm in raw_sheets:
        if sm["name"] == req_sheet or sm["name"].lower() == req_sheet.lower():
            return sm
    return None


def preview_xlsx(path: Path, *, query: str | None = None) -> dict[str, Any]:
    """Lossless pure-stdlib OOXML workbook preview preserving sheet states, column letters, values & formulas."""
    q = _parse_query(query)
    start_row, end_row = _parse_range(q.get("rows") or q.get("row"), 1, 12, max_span=80)
    need_formulas = q.get("formulas", "").lower() in ("1", "true", "yes")
    with zipfile.ZipFile(str(path), "r") as zf:
        raw_sheets, shared = _read_xlsx_workbook_meta(zf)
        if not raw_sheets:
            return {"format": "xlsx", "sheets": [], "preview": "<empty workbook>"}
        req_sheet = q.get("sheet")
        target_meta = _select_xlsx_sheet(raw_sheets, req_sheet)
        if target_meta is None:
            avail = [sm["name"] for sm in raw_sheets]
            return {
                "format": "xlsx",
                "error": f"sheet {req_sheet!r} not found; available sheets: {avail}",
                "available_sheets": avail,
                "sheets": [{"name": sm["name"], "state": sm["state"]} for sm in raw_sheets],
                "preview": f"Sheet {req_sheet!r} not found (available: {avail}).",
            }
        sheets_info: list[dict[str, Any]] = []
        selected_rows: list[dict[str, Any]] = []
        for sm in raw_sheets:
            if sm is target_meta:
                rows_out, mrow, mcol = _parse_xlsx_sheet_rows(
                    zf, sm["target"], shared, start_row=start_row, end_row=end_row, include_all_formulas=need_formulas
                )
                selected_rows = rows_out
            else:
                _, mrow, mcol = _parse_xlsx_sheet_rows(zf, sm["target"], shared, start_row=1, end_row=0)
            sheets_info.append({"name": sm["name"], "state": sm["state"], "max_row": mrow, "max_column": mcol})
        return {
            "format": "xlsx",
            "sheets": sheets_info,
            "selected_sheet": target_meta["name"],
            "row_range": [start_row, end_row],
            "rows": selected_rows,
            "preview": f"XLSX workbook ({len(sheets_info)} sheets); showing {target_meta['name']!r} rows {start_row}-{end_row}.",
            "usage_hint": "Pass query='sheet=<name>;rows=1-40' (or ';formulas=true') to inspect any sheet or row slice.",
        }


def _flatten_pdf_outline(reader: Any, items: Any, *, depth: int = 0, out: list[dict[str, Any]] | None = None, limit: int = 60) -> list[dict[str, Any]]:
    acc = out if out is not None else []
    if not items or len(acc) >= limit:
        return acc
    for item in items:
        if len(acc) >= limit:
            break
        if isinstance(item, list):
            _flatten_pdf_outline(reader, item, depth=depth + 1, out=acc, limit=limit)
        else:
            title = str(getattr(item, "title", "") or "").strip()
            if not title:
                continue
            page_num: int | None = None
            try:
                page_num = int(reader.get_destination_page_number(item)) + 1
            except Exception:
                page_num = None
            acc.append({"title": title[:160], "depth": depth, "page": page_num})
    return acc


def _encode_png_pure(width: int, height: int, pixels: bytes, channels: int) -> bytes | None:
    color_type = {1: 0, 3: 2, 4: 6}.get(channels)
    if color_type is None or width <= 0 or height <= 0:
        return None
    stride = width * channels
    if len(pixels) < stride * height:
        return None

    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    raw_rows = b"".join(b"\x00" + pixels[y * stride:(y + 1) * stride] for y in range(height))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(raw_rows, 6)) + _chunk(b"IEND", b"")


def _extract_pdf_page_images(page: Any) -> list[tuple[str, bytes, str | None]]:
    """Extract embedded images from a pypdf page (uses Pillow via page.images if present, else pure-stdlib JPEG/Flate PNG)."""
    try:
        imgs = list(getattr(page, "images", ()))
        return [(str(getattr(im, "name", f"img_{i}")), bytes(im.data), sniff_image_mime(im.data)) for i, im in enumerate(imgs)]
    except ImportError:
        pass
    out: list[tuple[str, bytes, str | None]] = []

    def _walk(res_obj: Any, depth: int = 0) -> None:
        if depth > 4 or not res_obj:
            return
        if hasattr(res_obj, "get_object"):
            res_obj = res_obj.get_object()
        xobjs = res_obj.get("/XObject") if hasattr(res_obj, "get") else None
        if not xobjs:
            return
        if hasattr(xobjs, "get_object"):
            xobjs = xobjs.get_object()
        for k, v in xobjs.items():
            try:
                o = v.get_object() if hasattr(v, "get_object") else v
                sub = str(o.get("/Subtype") or "")
                if sub == "/Form":
                    _walk(o.get("/Resources"), depth + 1)
                    continue
                if sub != "/Image":
                    continue
                name = str(k).lstrip("/") or f"img_{len(out)}"
                flt = o.get("/Filter")
                flts = [str(x) for x in flt] if isinstance(flt, list) else ([str(flt)] if flt else [])
                raw_stream = bytes(getattr(o, "_data", b"") or b"")
                if "/DCTDecode" in flts and raw_stream.startswith(b"\xff\xd8\xff"):
                    out.append((f"{name}.jpg", raw_stream, "image/jpeg"))
                    continue
                bpc = int(o.get("/BitsPerComponent") or 8)
                w, h = int(o.get("/Width") or 0), int(o.get("/Height") or 0)
                cs_raw = o.get("/ColorSpace")
                if hasattr(cs_raw, "get_object"):
                    cs_raw = cs_raw.get_object()
                cs_channels: int | None = None
                cs_label = str(cs_raw or "")
                if cs_label == "/DeviceRGB":
                    cs_channels = 3
                elif cs_label == "/DeviceGray":
                    cs_channels = 1
                elif isinstance(cs_raw, list) and cs_raw:
                    cs_kind = str(cs_raw[0])
                    cs_label = cs_kind
                    if cs_kind == "/ICCBased" and len(cs_raw) >= 2:
                        icc = cs_raw[1].get_object() if hasattr(cs_raw[1], "get_object") else cs_raw[1]
                        n_ch = int(icc.get("/N") or 0) if hasattr(icc, "get") else 0
                        if n_ch in (1, 3):
                            cs_channels = n_ch
                if bpc == 8 and w > 0 and h > 0 and cs_channels in (1, 3):
                    pix = bytes(o.get_data())
                    if len(pix) == w * h * cs_channels:
                        png = _encode_png_pure(w, h, pix, cs_channels)
                        if png:
                            out.append((f"{name}.png", png, "image/png"))
                else:
                    # Report unsupported color space (e.g. CMYK / Indexed without Pillow) instead of emitting wrong colors!
                    out.append((f"{name}[unsupported:{cs_label}]", b"", None))
            except Exception:
                continue

    _walk(page.get("/Resources") if hasattr(page, "get") else None)
    return out


def _render_pdf_page_png(
    path: Path,
    page_num: int,
    *,
    dpi: int = 150,
    max_dim: int = 2200,
) -> tuple[bytes | None, dict[str, Any]]:
    """Full-page PDF rasterization via PyMuPDF / pypdfium2 / pdftoppm / system Python fallback."""
    eff_dpi = max(72, min(240, int(dpi)))
    pidx = page_num - 1

    # 1. In-process PyMuPDF (fitz)
    try:
        import fitz  # type: ignore
        with fitz.open(str(path)) as doc:
            pg = doc[pidx]
            zoom = eff_dpi / 72.0
            rect = pg.rect
            max_side = max(float(rect.width), float(rect.height), 1.0)
            if max_side * zoom > max_dim:
                zoom = max_dim / max_side
            pix = pg.get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False)
            return pix.tobytes("png"), {"renderer": "pymupdf", "width": int(pix.width), "height": int(pix.height), "dpi": eff_dpi}
    except ImportError:
        pass
    except Exception as exc:
        return None, {"error": f"pymupdf render error: {exc}"}

    # 2. In-process pypdfium2 + Pillow
    try:
        import pypdfium2 as pdfium  # type: ignore
        pdf = pdfium.PdfDocument(str(path))
        try:
            pg = pdf[pidx]
            w_pt, h_pt = pg.get_size()
            scale = eff_dpi / 72.0
            if max(float(w_pt), float(h_pt), 1.0) * scale > max_dim:
                scale = max_dim / max(float(w_pt), float(h_pt), 1.0)
            pil_img = pg.render(scale=scale).to_pil()
            buf = io.BytesIO()
            pil_img.save(buf, format="PNG")
            return buf.getvalue(), {"renderer": "pypdfium2", "width": pil_img.width, "height": pil_img.height, "dpi": eff_dpi}
        finally:
            pdf.close()
    except ImportError:
        pass
    except Exception as exc:
        return None, {"error": f"pypdfium2 render error: {exc}"}

    # 3. pdftoppm CLI
    pdftoppm_bin = shutil.which("pdftoppm")
    if pdftoppm_bin:
        try:
            with tempfile.TemporaryDirectory(prefix="gx_pdf_render_") as td:
                prefix = str(Path(td) / "page")
                proc = subprocess.run(
                    [pdftoppm_bin, "-png", "-r", str(eff_dpi), "-scale-to", str(max_dim), "-f", str(page_num), "-l", str(page_num), "-singlefile", str(path), prefix],
                    capture_output=True, timeout=20,
                )
                out_png = Path(f"{prefix}.png")
                if proc.returncode == 0 and out_png.is_file():
                    return out_png.read_bytes(), {"renderer": "pdftoppm", "dpi": eff_dpi}
        except Exception:
            pass

    # 4. Bounded subprocess via system Python (e.g. /opt/conda/bin/python3 with PyMuPDF/pypdfium2)
    cur_exe = os.path.abspath(sys.executable)
    helper_code = (
        "import io, sys\n"
        "path, pidx, dpi, max_dim = sys.argv[1], int(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4])\n"
        "try:\n"
        "    import fitz\n"
        "    with fitz.open(path) as doc:\n"
        "        pg = doc[pidx]\n"
        "        z = dpi / 72.0\n"
        "        ms = max(float(pg.rect.width), float(pg.rect.height), 1.0)\n"
        "        if ms * z > max_dim: z = max_dim / ms\n"
        "        sys.stdout.buffer.write(pg.get_pixmap(matrix=fitz.Matrix(z, z), alpha=False).tobytes('png'))\n"
        "except ImportError:\n"
        "    import pypdfium2 as pdfium\n"
        "    pdf = pdfium.PdfDocument(path)\n"
        "    try:\n"
        "        pg = pdf[pidx]; w, h = pg.get_size(); s = dpi / 72.0\n"
        "        if max(float(w), float(h), 1.0) * s > max_dim: s = max_dim / max(float(w), float(h), 1.0)\n"
        "        buf = io.BytesIO(); pg.render(scale=s).to_pil().save(buf, format='PNG')\n"
        "        sys.stdout.buffer.write(buf.getvalue())\n"
        "    finally:\n"
        "        pdf.close()\n"
    )
    py_cands: list[str] = []
    for c in ("/opt/conda/bin/python3", shutil.which("python3")):
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            ac = os.path.abspath(c)
            if ac != cur_exe and ac not in py_cands:
                py_cands.append(ac)
    for py_bin in py_cands:
        try:
            proc = subprocess.run(
                [py_bin, "-B", "-c", helper_code, str(path), str(pidx), str(eff_dpi), str(max_dim)],
                capture_output=True, timeout=20,
            )
            if proc.returncode == 0 and proc.stdout.startswith(b"\x89PNG\r\n\x1a\n"):
                return proc.stdout, {"renderer": f"subprocess:{Path(py_bin).name}", "dpi": eff_dpi}
        except Exception:
            continue
    return None, {"error": "no PDF page renderer (pymupdf/pypdfium2/pdftoppm) available"}


def preview_pdf(path: Path, *, query: str | None = None, max_image_bytes: int = 8 * 1024 * 1024) -> dict[str, Any]:
    """Paper2Agent / Paper2Skill-style progressive PDF inspection (inventory, page slices, full-page render & embedded figures)."""
    from pypdf import PdfReader  # lazy import

    q = _parse_query(query)
    reader = PdfReader(str(path))
    num_pages = len(reader.pages)

    # 1. Visual page render (`render=page:3` or `image=page:3`) and raw embedded extraction (`image=page:3:0`)
    if "render" in q or "image" in q:
        is_explicit_render = "render" in q
        raw_spec = (q.get("render") if is_explicit_render else q.get("image")) or ""
        m = re.fullmatch(r"(?:page:)?(\d+)(?::(\d+))?", raw_spec.strip(), re.IGNORECASE)
        if not m:
            return {"format": "pdf", "pages": num_pages, "error": f"invalid visual query {raw_spec!r}; expected 'render=page:<N>', 'image=page:<N>', or 'image=page:<N>:<idx>'"}
        pno = int(m.group(1))
        idx_group = m.group(2)
        if pno < 1 or pno > num_pages:
            return {"format": "pdf", "pages": num_pages, "error": f"page {pno} out of range 1..{num_pages}"}
        if is_explicit_render or idx_group is None:
            try:
                req_dpi = int(q.get("dpi") or 150)
            except ValueError:
                req_dpi = 150
            png_bytes, rmeta = _render_pdf_page_png(path, pno, dpi=req_dpi)
            if png_bytes is not None:
                out_r: dict[str, Any] = {
                    "format": "pdf_page_render", "pages": num_pages, "page": pno,
                    "bytes": len(png_bytes), "mime_type": "image/png", **rmeta,
                    "preview": f"Rendered full PDF page {pno}/{num_pages} as PNG ({len(png_bytes)} bytes, {rmeta.get('renderer')}).",
                }
                if len(png_bytes) <= max_image_bytes:
                    out_r["_mcp_image"] = {"data": base64.b64encode(png_bytes).decode("ascii"), "mimeType": "image/png"}
                return out_r
            if is_explicit_render:
                return {"format": "pdf", "pages": num_pages, "page": pno, "error": rmeta.get("error") or "page render failed"}
        img_idx = int(idx_group or "0")
        page = reader.pages[pno - 1]
        imgs = _extract_pdf_page_images(page)
        img_list = [{"index": i, "name": nm, "bytes": len(raw_b), "mime": mm} for i, (nm, raw_b, mm) in enumerate(imgs)]
        if not imgs or img_idx >= len(imgs):
            return {"format": "pdf", "pages": num_pages, "page": pno, "images": img_list, "preview": f"Page {pno} has {len(imgs)} extractable embedded images."}
        nm, raw, mime = imgs[img_idx]
        out: dict[str, Any] = {
            "format": "pdf_image", "pages": num_pages, "page": pno, "image_index": img_idx,
            "name": nm, "bytes": len(raw), "mime_type": mime, "images_on_page": img_list,
            "preview": f"Extracted PDF image page {pno} index {img_idx} ({mime or 'raw'}, {len(raw)} bytes).",
        }
        if mime and len(raw) <= max_image_bytes:
            out["_mcp_image"] = {"data": base64.b64encode(raw).decode("ascii"), "mimeType": mime}
        return out

    # 2. Page-range text slice: query="page=3" or "pages=2-4"
    if "page" in q or "pages" in q:
        start_p, end_p = _parse_range(q.get("pages") or q.get("page"), 1, min(3, max(1, num_pages)), max_span=10)
        end_p = min(end_p, num_pages)
        slices: list[dict[str, Any]] = []
        budget = 24_000
        for pno in range(start_p, end_p + 1):
            pg = reader.pages[pno - 1]
            txt = (pg.extract_text() or "").strip()
            if len(txt) > budget:
                txt = txt[:budget] + "\n...[truncated]"
            budget = max(0, budget - len(txt))
            try:
                img_cnt = len(pg.images)
            except Exception:
                img_cnt = 0
            refs = list(dict.fromkeys(m.group(0) for m in _REF_MENTION_RE.finditer(txt)))[:10]
            slices.append({"page": pno, "words": len(txt.split()), "images": img_cnt, "refs_mentioned": refs, "text": txt})
        return {
            "format": "pdf_pages",
            "total_pages": num_pages,
            "page_range": [start_p, end_p],
            "pages": slices,
            "preview": f"PDF pages {start_p}-{end_p} of {num_pages}.",
        }

    # 3. Default Paper2Skill-style structural inventory
    meta_raw = reader.metadata or {}
    meta = {k.lstrip("/").lower(): str(v) for k, v in meta_raw.items() if v} if isinstance(meta_raw, Mapping) else {}
    try:
        outline = _flatten_pdf_outline(reader, getattr(reader, "outline", None))
    except Exception:
        outline = []
    page_indices = list(range(num_pages)) if num_pages <= 60 else (list(range(40)) + list(range(num_pages - 20, num_pages)))
    page_index: list[dict[str, Any]] = []
    p1_excerpt = ""
    for idx in page_indices:
        pg = reader.pages[idx]
        txt = (pg.extract_text() or "").strip()
        if idx == 0:
            p1_excerpt = txt[:1500]
        words = len(txt.split())
        try:
            img_cnt = len(pg.images)
        except Exception:
            img_cnt = 0
        lines = [ln.strip() for ln in txt.splitlines() if ln.strip()]
        lead = lines[0][:120] if lines else ""
        refs = list(dict.fromkeys(m.group(0) for m in _REF_MENTION_RE.finditer(txt)))[:6]
        entry: dict[str, Any] = {"page": idx + 1, "words": words, "images": img_cnt, "lead": lead}
        if refs:
            entry["refs"] = refs
        if words < 15 and img_cnt > 0:
            entry["image_only"] = True
        page_index.append(entry)

    return {
        "format": "pdf",
        "total_pages": num_pages,
        "metadata": {k: meta[k] for k in ("title", "author", "subject", "creator") if k in meta},
        "outline": outline,
        "page_index": page_index,
        "page_1_excerpt": p1_excerpt,
        "preview": f"PDF document ({num_pages} pages, {len(outline)} outline entries).",
        "usage_hint": "Pass query='pages=2-4' for page text, query='render=page:3' (or 'image=page:3') to visually render a full page, or query='image=page:3:0' for a raw embedded figure.",
    }


def preview_csv_tsv(path: Path, *, delimiter: str, query: str | None = None) -> dict[str, Any]:
    q = _parse_query(query)
    start_r, end_r = _parse_range(q.get("rows") or q.get("row"), 1, 15, max_span=100)
    rows_out: list[dict[str, Any]] = []
    header: list[str] = []
    total = 0
    with path.open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
        rdr = csv.reader(fh, delimiter=delimiter)
        for r_idx, row in enumerate(rdr, start=1):
            total = r_idx
            if r_idx == 1:
                header = list(row)
            if start_r <= r_idx <= end_r:
                rows_out.append({"row": r_idx, "cells": {_col_letter(ci): v for ci, v in enumerate(row, start=1) if v != ""}})
    fmt = "tsv" if delimiter == "\t" else "csv"
    return {
        "format": fmt,
        "total_rows": total,
        "columns": {_col_letter(ci): h for ci, h in enumerate(header, start=1)},
        "row_range": [start_r, min(end_r, total)],
        "rows": rows_out,
        "preview": f"{fmt.upper()} table ({total} rows, {len(header)} cols); showing rows {start_r}-{min(end_r, total)}.",
    }


def preview_material(
    path: Path,
    *,
    media_type: str = "",
    query: str | None = None,
    max_image_bytes: int = 8 * 1024 * 1024,
) -> dict[str, Any]:
    """Unified lossless preview for images, PDFs, XLSX, CSV/TSV, JSON, and UTF-8 text."""
    p = Path(path)
    size = p.stat().st_size
    with p.open("rb") as fh:
        head = fh.read(64)

    # 1. Image (magic-byte sniffed: works on octet-stream blobs AND local work/ files!)
    img_mime = sniff_image_mime(head)
    if img_mime is not None:
        if size <= max_image_bytes:
            raw = p.read_bytes()
            return {
                "format": "image",
                "mime_type": img_mime,
                "bytes": size,
                "preview": f"<image {img_mime} {size} bytes>",
                "_mcp_image": {"data": base64.b64encode(raw).decode("ascii"), "mimeType": img_mime},
            }
        return {
            "format": "image",
            "mime_type": img_mime,
            "bytes": size,
            "preview": f"<image {img_mime} {size} bytes exceeds {max_image_bytes}-byte inline limit>",
        }

    # 2. PDF (Paper2Agent / Paper2Skill progressive inspection)
    if _is_pdf(p, head, media_type):
        try:
            return preview_pdf(p, query=query, max_image_bytes=max_image_bytes)
        except Exception as exc:
            return {"format": "pdf", "bytes": size, "preview": f"<pdf parse error: {type(exc).__name__}: {exc}>"}

    # 3. XLSX (lossless workbook sheets + column letters + formulas)
    if _is_xlsx(p, head, media_type):
        try:
            return preview_xlsx(p, query=query)
        except Exception as exc:
            return {"format": "xlsx", "bytes": size, "preview": f"<xlsx parse error: {type(exc).__name__}: {exc}>"}

    # 4. CSV / TSV
    sfx = p.suffix.lower()
    mt = (media_type or "").lower()
    if sfx == ".tsv" or "tab-separated" in mt:
        return preview_csv_tsv(p, delimiter="\t", query=query)
    if sfx == ".csv" or "text/csv" in mt:
        return preview_csv_tsv(p, delimiter=",", query=query)

    # 5. JSON / text (with optional line slicing `lines=1-80` or character slicing `offset=0;chars=8000`)
    q = _parse_query(query)
    if "lines" in q or "line" in q:
        s_ln, e_ln = _parse_range(q.get("lines") or q.get("line"), 1, 80, max_span=200)
        lines: list[str] = []
        total_lines = 0
        with p.open("r", encoding="utf-8", errors="replace") as fh:
            for idx, ln in enumerate(fh, start=1):
                total_lines = idx
                if s_ln <= idx <= e_ln:
                    lines.append(ln.rstrip("\r\n"))
        return {"format": "text", "total_lines": total_lines, "line_range": [s_ln, min(e_ln, total_lines)], "preview": "\n".join(lines)[:16_000]}
    if "offset" in q or "chars" in q:
        try:
            off = max(0, int(q.get("offset") or 0))
            n_ch = max(1, min(24_000, int(q.get("chars") or 8000)))
        except ValueError:
            off, n_ch = 0, 8000
        with p.open("rb") as fh:
            fh.seek(off)
            chunk = fh.read(n_ch)
        txt_c = chunk.decode("utf-8", errors="replace")
        return {
            "format": "text", "bytes": size, "offset": off, "returned_bytes": len(chunk),
            "has_more": (off + len(chunk)) < size, "preview": txt_c,
        }

    if size <= 65_536:
        raw = p.read_bytes()
        try:
            return {"format": "json", "preview": strict_json_loads(raw)}
        except Exception:
            try:
                return {"format": "text", "preview": raw.decode("utf-8")[:6000]}
            except UnicodeDecodeError:
                return {"format": "binary", "preview": f"<binary {size} bytes>"}

    # Large non-media file: return safe UTF-8 head excerpt if text, else binary summary
    with p.open("rb") as fh:
        sample = fh.read(8192)
    if b"\x00" not in sample:
        try:
            txt = sample.decode("utf-8", errors="ignore")[:4000]
            return {"format": "text", "truncated": True, "bytes": size, "preview": txt, "usage_hint": "Pass query='lines=1-80' to inspect specific lines."}
        except Exception:
            pass
    return {"format": "binary", "bytes": size, "preview": f"<large artifact {size} bytes; blob={p}>"}


def _coerce_scalar(val: str) -> Any:
    s = val.strip()
    if s == "":
        return None
    low = s.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    # Preserve leading-zero identifiers like '001' so CSV/TSV IDs never collapse into '1'!
    if re.fullmatch(r"-?0\d+", s):
        return val
    try:
        iv = int(s)
        return iv
    except ValueError:
        pass
    try:
        fv = float(s)
        if math.isfinite(fv):
            return fv
    except ValueError:
        pass
    return val


def _unique_headers(raw_headers: list[str]) -> list[str]:
    seen: dict[str, int] = {}
    out: list[str] = []
    for h in raw_headers:
        cnt = seen.get(h, 0) + 1
        seen[h] = cnt
        out.append(h if cnt == 1 else f"{h}__{cnt}")
    return out


def load_rows_from_material(path: Path, *, sheet: str | None = None, media_type: str = "") -> list[dict[str, Any]]:
    """Load tabular rows from JSON, JSONL, CSV, TSV, or XLSX for deterministic `post_filter`."""
    p = Path(path)
    with p.open("rb") as fh:
        head = fh.read(64)

    if _is_xlsx(p, head, media_type):
        with zipfile.ZipFile(str(p), "r") as zf:
            raw_sheets, shared = _read_xlsx_workbook_meta(zf)
            if not raw_sheets:
                return []
            target_meta = _select_xlsx_sheet(raw_sheets, sheet)
            if target_meta is None:
                raise SchemaInvalid(f"sheet {sheet!r} not found; available: {[s['name'] for s in raw_sheets]}")
            parsed_rows, _, _ = _parse_xlsx_sheet_rows(zf, target_meta["target"], shared, start_row=1, end_row=None)
        if not parsed_rows:
            return []
        hdr_cells = parsed_rows[0]["cells"]
        all_cols = sorted({col for r in parsed_rows for col in r["cells"]}, key=_col_index)
        raw_names = [str(hdr_cells[col]).strip() if col in hdr_cells and str(hdr_cells[col]).strip() else col for col in all_cols]
        uniq_names = _unique_headers(raw_names)
        col_to_name = dict(zip(all_cols, uniq_names))
        out: list[dict[str, Any]] = []
        for r in parsed_rows[1:]:
            if not r["cells"]:
                continue
            out.append({col_to_name[col]: r["cells"].get(col) for col in all_cols})
        return out

    raw_text = p.read_text(encoding="utf-8")
    stripped = raw_text.lstrip()
    if stripped.startswith(("[", "{")):
        try:
            doc = json.loads(raw_text)
            if isinstance(doc, list):
                if any(not isinstance(r, Mapping) for r in doc):
                    raise SchemaInvalid("JSON row table contains non-object row(s)")
                return [dict(r) for r in doc]
            if isinstance(doc, Mapping):
                for key in ("rows", "records", "items", "candidates", "data"):
                    if isinstance(doc.get(key), list):
                        if any(not isinstance(r, Mapping) for r in doc[key]):
                            raise SchemaInvalid(f"JSON table {key!r} contains non-object row(s)")
                        return [dict(r) for r in doc[key]]
                return [dict(doc)]
        except SchemaInvalid:
            raise
        except ValueError:
            rows_jl = []
            for ln in raw_text.splitlines():
                ln = ln.strip()
                if not ln:
                    continue
                obj = json.loads(ln)
                if not isinstance(obj, Mapping):
                    raise SchemaInvalid("JSONL row table contains non-object row")
                rows_jl.append(dict(obj))
            if rows_jl:
                return rows_jl

    # CSV or TSV (strip UTF-8 BOM, preserve unique headers AND exact string identities like '001', '1', '1e3', '1000.0'!)
    sfx = p.suffix.lower()
    mt = (media_type or "").lower()
    first_line = raw_text.splitlines()[0] if raw_text.splitlines() else ""
    delim = "\t" if (sfx == ".tsv" or "tab-separated" in mt or ("\t" in first_line and "," not in first_line)) else ","
    with p.open("r", encoding="utf-8-sig", newline="") as fh:
        rdr = csv.reader(fh, delimiter=delim)
        raw_hdr = next(rdr, None)
        if not raw_hdr:
            return []
        headers = _unique_headers([str(h).strip() or _col_letter(i) for i, h in enumerate(raw_hdr, start=1)])
        rows_csv: list[dict[str, Any]] = []
        for row in rdr:
            if not any(cell.strip() for cell in row):
                continue
            rows_csv.append({headers[i]: (row[i].strip() if i < len(row) and row[i].strip() != "" else None) for i in range(len(headers))})
        return rows_csv
