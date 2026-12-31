"""Zero-ceremony multimodal & scientific material previews for GX v3 (zero host p0/bio imports)."""
from __future__ import annotations

import base64, csv, importlib, io, json, math, os, posixpath, re, shutil, struct, subprocess, sys, tempfile, zipfile, zlib
from pathlib import Path
from typing import Any, Mapping
import xml.etree.ElementTree as ET

from ..errors import SchemaInvalid
from ..v2.store import strict_json_loads

_REF_MENTION_RE = re.compile(
    r"\b(?:Fig(?:ure)?\.?|Table|Supplementary\s+(?:Fig(?:ure)?\.?|Table|Data))\s+S?\d+[A-Za-z]?(?:\.\d+)?\b",
    re.IGNORECASE,
)


def sniff_image_mime(raw: bytes) -> str | None:
    if raw[:8] == b"\x89PNG\r\n\x1a\n": return "image/png"
    if raw[:3] == b"\xff\xd8\xff": return "image/jpeg"
    if raw[:6] in (b"GIF87a", b"GIF89a"): return "image/gif"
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
    m = re.fullmatch(r"(\d+)\s*[-:]\s*(\d+)", s)
    if m:
        a, b = sorted((max(1, int(m.group(1))), max(1, int(m.group(2)))))
        return a, min(b, a + max_span - 1)
    return (max(1, int(s)), max(1, int(s))) if s.isdigit() else (default_start, default_end)


def _col_letter(idx_1based: int) -> str:
    out: list[str] = []
    n = idx_1based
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
    if val is None or isinstance(val, (bool, int, str)):
        return val
    return val if (isinstance(val, float) and math.isfinite(val)) else str(val)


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


def _parse_xlsx_sheet_rows(
    zf: zipfile.ZipFile, target: str, shared: list[str], *, start_row: int = 1, end_row: int | None = None, include_all_formulas: bool = False
) -> tuple[list[dict[str, Any]], int, int]:
    if target not in zf.namelist():
        return [], 0, 0
    root = ET.fromstring(zf.read(target))
    max_row, max_col = 0, 0
    for el in root:
        if _xml_local(el.tag) == "dimension":
            m = re.search(r":([A-Z]+)(\d+)$", el.attrib.get("ref") or "")
            if m:
                max_col, max_row = max(max_col, _col_index(m.group(1))), max(max_row, int(m.group(2)))
    rows_out: list[dict[str, Any]] = []
    seq_r = 0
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
            max_col = max(max_col, seq_c)
            ctype = c_el.attrib.get("t") or ""
            v_txt = f_txt = is_txt = None
            for ch in c_el:
                lt = _xml_local(ch.tag)
                if lt == "v":
                    v_txt = ch.text
                elif lt == "f":
                    f_txt = ch.text
                elif lt == "is":
                    is_txt = "".join(t.text or "" for t in ch.iter() if _xml_local(t.tag) == "t")
            val: Any = None
            if ctype == "s" and v_txt is not None and v_txt.isdigit():
                val = shared[int(v_txt)] if 0 <= int(v_txt) < len(shared) else v_txt
            elif ctype == "inlineStr":
                val = is_txt or ""
            elif ctype == "b" and v_txt is not None:
                val = v_txt == "1"
            elif ctype in ("str", "e"):
                val = v_txt
            elif v_txt:
                val = _coerce_scalar(v_txt)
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
    need_formulas = q.get("formulas", "").lower() in ("1", "true", "yes")
    req_sheet = q.get("sheet")
    try:
        import openpyxl  # type: ignore

        wb_val = openpyxl.load_workbook(str(path), read_only=True, data_only=True)
        wb_frm = openpyxl.load_workbook(str(path), read_only=True, data_only=False) if need_formulas else None
        try:
            names = list(wb_val.sheetnames)
            if not names:
                return {"format": "xlsx", "sheets": [], "preview": "<empty workbook>"}
            target_name = next((nm for nm in names if nm == req_sheet or (req_sheet and nm.lower() == req_sheet.lower())), None) if req_sheet else names[0]
            if target_name is None:
                return {
                    "format": "xlsx",
                    "error": f"sheet {req_sheet!r} not found; available sheets: {names}",
                    "available_sheets": names,
                    "sheets": [{"name": nm, "state": str(wb_val[nm].sheet_state or "visible")} for nm in names],
                    "preview": f"Sheet {req_sheet!r} not found (available: {names}).",
                }
            sheets_info = [
                {
                    "name": nm,
                    "state": str(wb_val[nm].sheet_state or "visible"),
                    "max_row": int(wb_val[nm].max_row or 0),
                    "max_column": int(wb_val[nm].max_column or 0),
                }
                for nm in names
            ]
            ws_val = wb_val[target_name]
            ws_frm = wb_frm[target_name] if wb_frm is not None else None
            selected_rows: list[dict[str, Any]] = []
            val_iter = ws_val.iter_rows(min_row=start_row, max_row=end_row, values_only=True)
            frm_iter = ws_frm.iter_rows(min_row=start_row, max_row=end_row, values_only=False) if ws_frm is not None else None
            for r_offset, v_row in enumerate(val_iter):
                r_num = start_row + r_offset
                f_row = next(frm_iter, ()) if frm_iter is not None else ()
                cells: dict[str, Any] = {}
                formulas: dict[str, str] = {}
                for c_idx, v in enumerate(v_row, start=1):
                    col = _col_letter(c_idx)
                    if v is not None:
                        cells[col] = _clean_cell(v)
                    if c_idx <= len(f_row):
                        f_cell = f_row[c_idx - 1]
                        if getattr(f_cell, "data_type", None) == "f" and isinstance(getattr(f_cell, "value", None), str):
                            formulas[col] = f_cell.value if f_cell.value.startswith("=") else f"={f_cell.value}"
                if cells or formulas:
                    selected_rows.append({"row": r_num, "cells": cells, **({"formulas": formulas} if formulas else {})})
            return {
                "format": "xlsx",
                "sheets": sheets_info,
                "selected_sheet": target_name,
                "row_range": [start_row, end_row],
                "rows": selected_rows,
                "preview": f"XLSX workbook ({len(sheets_info)} sheets); showing {target_name!r} rows {start_row}-{end_row}.",
                "usage_hint": "Pass query='sheet=<name>;rows=1-40' (or ';formulas=true') to inspect any sheet or row slice.",
            }
        finally:
            wb_val.close()
            if wb_frm is not None:
                wb_frm.close()
    except ImportError:
        pass
    with zipfile.ZipFile(str(path), "r") as zf:
        raw_sheets, shared = _read_xlsx_workbook_meta(zf)
        if not raw_sheets:
            return {"format": "xlsx", "sheets": [], "preview": "<empty workbook>"}
        target = _select_xlsx_sheet(raw_sheets, req_sheet)
        if target is None:
            avail = [sm["name"] for sm in raw_sheets]
            return {"format": "xlsx", "error": f"sheet {req_sheet!r} not found; available sheets: {avail}", "available_sheets": avail, "sheets": [{"name": sm["name"], "state": sm["state"]} for sm in raw_sheets], "preview": f"Sheet {req_sheet!r} not found (available: {avail})."}
        sheets_info, selected_rows = [], []
        for sm in raw_sheets:
            rows_out, mrow, mcol = _parse_xlsx_sheet_rows(zf, sm["target"], shared, start_row=(start_row if sm is target else 1), end_row=(end_row if sm is target else 0), include_all_formulas=need_formulas)
            if sm is target:
                selected_rows = rows_out
            sheets_info.append({"name": sm["name"], "state": sm["state"], "max_row": mrow, "max_column": mcol})
        return {
            "format": "xlsx", "sheets": sheets_info, "selected_sheet": target["name"],
            "row_range": [start_row, end_row], "rows": selected_rows,
            "preview": f"XLSX workbook ({len(sheets_info)} sheets); showing {target['name']!r} rows {start_row}-{end_row}.",
            "usage_hint": "Pass query='sheet=<name>;rows=1-40' (or ';formulas=true') to inspect any sheet or row slice.",
        }


def _flatten_pdf_outline(reader: Any, items: Any, *, depth: int = 0, out: list[dict[str, Any]] | None = None, limit: int = 60) -> list[dict[str, Any]]:
    acc = out if out is not None else []
    for item in (items or ()):
        if len(acc) >= limit:
            break
        if isinstance(item, list):
            _flatten_pdf_outline(reader, item, depth=depth + 1, out=acc, limit=limit)
            continue
        title = str(getattr(item, "title", "") or "").strip()
        if not title:
            continue
        try:
            page_num: int | None = int(reader.get_destination_page_number(item)) + 1
        except Exception:
            page_num = None
        acc.append({"title": title[:160], "depth": depth, "page": page_num})
    return acc


def _encode_png_pure(width: int, height: int, pixels: bytes, channels: int) -> bytes | None:
    ctype = {1: 0, 3: 2, 4: 6}.get(channels)
    if ctype is None or width <= 0 or height <= 0 or len(pixels) < width * height * channels:
        return None
    mode = {1: "L", 3: "RGB", 4: "RGBA"}.get(channels)
    if mode is not None:
        try:
            from PIL import Image  # type: ignore

            buf = io.BytesIO()
            Image.frombytes(mode, (width, height), pixels[: width * height * channels]).save(buf, format="PNG")
            return buf.getvalue()
        except ImportError:
            pass
    stride = width * channels
    chunk = lambda tag, d: struct.pack(">I", len(d)) + tag + d + struct.pack(">I", zlib.crc32(tag + d) & 0xFFFFFFFF)
    rows = b"".join(b"\x00" + pixels[y * stride : (y + 1) * stride] for y in range(height))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, ctype, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(rows, 6)) + chunk(b"IEND", b"")


def _extract_pdf_page_images(page: Any) -> list[tuple[str, bytes, str | None]]:
    try:
        return [(str(getattr(im, "name", f"img_{i}")), bytes(im.data), sniff_image_mime(im.data)) for i, im in enumerate(list(getattr(page, "images", ())))]
    except ImportError:
        pass
    out: list[tuple[str, bytes, str | None]] = []

    def _walk(res_obj: Any, depth: int = 0) -> None:
        if depth > 4 or not res_obj:
            return
        res_obj = res_obj.get_object() if hasattr(res_obj, "get_object") else res_obj
        xobjs = res_obj.get("/XObject") if hasattr(res_obj, "get") else None
        xobjs = xobjs.get_object() if hasattr(xobjs, "get_object") else xobjs
        if not xobjs:
            return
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
                raw_s = bytes(getattr(o, "_data", b"") or b"")
                if "/DCTDecode" in flts and raw_s.startswith(b"\xff\xd8\xff"):
                    out.append((f"{name}.jpg", raw_s, "image/jpeg"))
                    continue
                bpc, w, h = int(o.get("/BitsPerComponent") or 8), int(o.get("/Width") or 0), int(o.get("/Height") or 0)
                cs = o.get("/ColorSpace")
                cs = cs.get_object() if hasattr(cs, "get_object") else cs
                cs_lbl = str(cs[0] if isinstance(cs, list) and cs else (cs or ""))
                ch = 3 if cs_lbl == "/DeviceRGB" else (1 if cs_lbl == "/DeviceGray" else None)
                if ch is None and isinstance(cs, list) and cs_lbl == "/ICCBased" and len(cs) >= 2:
                    icc = cs[1].get_object() if hasattr(cs[1], "get_object") else cs[1]
                    n_ch = int(icc.get("/N") or 0) if hasattr(icc, "get") else 0
                    ch = n_ch if n_ch in (1, 3) else None
                if bpc == 8 and w > 0 and h > 0 and ch in (1, 3):
                    pix = bytes(o.get_data())
                    png = _encode_png_pure(w, h, pix, ch) if len(pix) == w * h * ch else None
                    if png:
                        out.append((f"{name}.png", png, "image/png"))
                else:
                    out.append((f"{name}[unsupported:{cs_lbl}]", b"", None))
            except Exception:
                continue

    _walk(page.get("/Resources") if hasattr(page, "get") else None)
    return out


def _load_domain_previewers() -> dict[str, str]:
    out: dict[str, str] = {}
    ddir = Path(__file__).resolve().parents[2] / "gx_libs" / "domains"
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
    target = _load_domain_previewers().get(path.suffix.lower())
    if not target:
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
    cur_exe = os.path.abspath(sys.executable)
    helper = (
        "import io,sys; p,i,d,m=sys.argv[1],int(sys.argv[2]),int(sys.argv[3]),int(sys.argv[4])\n"
        "try:\n import fitz\n with fitz.open(p) as doc:\n  g=doc[i]; z=min(d/72.0,m/max(float(g.rect.width),float(g.rect.height),1.0)); sys.stdout.buffer.write(g.get_pixmap(matrix=fitz.Matrix(z,z),alpha=False).tobytes('png'))\n"
        "except ImportError:\n import pypdfium2 as pf; pdf=pf.PdfDocument(p)\n try:\n  g=pdf[i]; w,h=g.get_size(); s=min(d/72.0,m/max(float(w),float(h),1.0)); b=io.BytesIO(); g.render(scale=s).to_pil().save(b,format='PNG'); sys.stdout.buffer.write(b.getvalue())\n finally: pdf.close()\n"
    )
    for c in dict.fromkeys(x for x in ("/opt/conda/bin/python3", shutil.which("python3")) if x and os.path.isfile(x) and os.access(x, os.X_OK)):
        if os.path.abspath(c) != cur_exe:
            try:
                proc = subprocess.run([c, "-B", "-c", helper, str(path), str(pidx), str(eff_dpi), str(max_dim)], capture_output=True, timeout=20)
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
            ent: dict[str, Any] = {"page": idx + 1, "words": words, "images": ic, "lead": lead}
            if refs:
                ent["refs"] = refs
            if words < 15 and ic > 0:
                ent["image_only"] = True
            page_index.append(ent)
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
    """Unified lossless preview for images, PDFs, XLSX, CSV/TSV, declarative domain previewers, JSON, and UTF-8 text."""
    p = Path(path)
    size = p.stat().st_size
    with p.open("rb") as fh:
        head = fh.read(64)
    img_mime = sniff_image_mime(head)
    if img_mime is not None:
        if size <= max_image_bytes:
            return {"format": "image", "mime_type": img_mime, "bytes": size, "preview": f"<image {img_mime} {size} bytes>", "_mcp_image": {"data": base64.b64encode(p.read_bytes()).decode("ascii"), "mimeType": img_mime}}
        return {"format": "image", "mime_type": img_mime, "bytes": size, "preview": f"<image {img_mime} {size} bytes exceeds {max_image_bytes}-byte inline limit>"}
    if _is_pdf(p, head, media_type):
        try:
            return preview_pdf(p, query=query, max_image_bytes=max_image_bytes)
        except Exception as exc:
            return {"format": "pdf", "bytes": size, "preview": f"<pdf parse error: {type(exc).__name__}: {exc}>"}
    if _is_xlsx(p, head, media_type):
        try:
            return preview_xlsx(p, query=query)
        except Exception as exc:
            return {"format": "xlsx", "bytes": size, "preview": f"<xlsx parse error: {type(exc).__name__}: {exc}>"}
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


def _unique_headers(raw_headers: list[str]) -> list[str]:
    """Guarantee globally unique headers even when preexisting `__N` suffixes are present (closes F3)."""
    used: set[str] = set()
    out: list[str] = []
    for h in raw_headers:
        cand = h
        if cand in used:
            n = 2
            while f"{h}__{n}" in used:
                n += 1
            cand = f"{h}__{n}"
        used.add(cand)
        out.append(cand)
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
            target = _select_xlsx_sheet(raw_sheets, sheet)
            if target is None:
                raise SchemaInvalid(f"sheet {sheet!r} not found; available: {[s['name'] for s in raw_sheets]}")
            parsed_rows, _, _ = _parse_xlsx_sheet_rows(zf, target["target"], shared, start_row=1, end_row=None)
        if not parsed_rows:
            return []
        hdr_cells = parsed_rows[0]["cells"]
        all_cols = sorted({col for r in parsed_rows for col in r["cells"]}, key=_col_index)
        col_to_name = dict(zip(all_cols, _unique_headers([str(hdr_cells[c]).strip() if c in hdr_cells and str(hdr_cells[c]).strip() else c for c in all_cols])))
        return [{col_to_name[c]: r["cells"].get(c) for c in all_cols} for r in parsed_rows[1:] if r["cells"]]

    raw_text = p.read_text(encoding="utf-8")
    if raw_text.lstrip().startswith(("[", "{")):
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
                if ln.strip():
                    obj = json.loads(ln)
                    if not isinstance(obj, Mapping):
                        raise SchemaInvalid("JSONL row table contains non-object row")
                    rows_jl.append(dict(obj))
            if rows_jl:
                return rows_jl

    sfx, mt = p.suffix.lower(), (media_type or "").lower()
    first_line = raw_text.splitlines()[0] if raw_text.splitlines() else ""
    delim = "\t" if (sfx == ".tsv" or "tab-separated" in mt or ("\t" in first_line and "," not in first_line)) else ","
    with p.open("r", encoding="utf-8-sig", newline="") as fh:
        rdr = csv.reader(fh, delimiter=delim)
        raw_hdr = next(rdr, None)
        if not raw_hdr:
            return []
        headers = _unique_headers([str(h).strip() or _col_letter(i) for i, h in enumerate(raw_hdr, start=1)])
        return [
            {headers[i]: (row[i].strip() if i < len(row) and row[i].strip() != "" else None) for i in range(len(headers))}
            for row in rdr if any(cell.strip() for cell in row)
        ]
