"""Shared stdlib batch-manifest, deterministic item-seed (`gx.item_seed/1`), and output writer for GX bio primitives."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Mapping, Sequence


def parse_batch_manifest(path: Path) -> list[dict[str, Any]]:
    """Parse a `gx.batch/1` JSON manifest, JSON list, or JSONL file into normalized item dicts."""
    raw = path.read_text(encoding="utf-8", errors="replace").strip()
    if not raw:
        raise ValueError(f"Empty batch manifest: {path}")
    items_raw: list[Any]
    if raw.startswith(("{", "[")):
        try:
            doc = json.loads(raw)
        except json.JSONDecodeError:
            items_raw = [json.loads(ln) for ln in raw.splitlines() if ln.strip()]
        else:
            if isinstance(doc, list):
                items_raw = doc
            elif isinstance(doc, Mapping):
                schema = doc.get("schema")
                if schema is not None and str(schema) != "gx.batch/1":
                    raise ValueError(f"Unsupported batch schema {schema!r}; expected 'gx.batch/1'")
                if "items" in doc or schema == "gx.batch/1":
                    arr = doc.get("items")
                    if not isinstance(arr, list):
                        raise ValueError("gx.batch/1 manifest requires 'items' list")
                    items_raw = arr
                else:
                    # Single-record JSONL object
                    items_raw = [doc]
            else:
                raise ValueError("Batch manifest must be a JSON object, array, or JSONL")
    else:
        items_raw = [json.loads(ln) for ln in raw.splitlines() if ln.strip()]

    if not items_raw:
        raise ValueError("Batch manifest contains 0 items")
    out: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for idx, raw_item in enumerate(items_raw):
        if not isinstance(raw_item, Mapping):
            raise ValueError(f"Batch item at index {idx} must be a JSON object")
        item = dict(raw_item)
        raw_id = str(item.get("item_id") or item.get("id") or "").strip()
        if raw_id:
            iid = raw_id
        else:
            # Order-invariant content-addressed fallback ID (closes P0-17!)
            csha = hashlib.sha256(json.dumps(item, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()[:12]
            iid = f"item_{csha}"
        if iid in seen_ids:
            raise ValueError(f"Duplicate batch item_id: {iid!r}")
        seen_ids.add(iid)
        item["item_id"] = iid
        item["_index"] = idx
        out.append(item)
    return out


def derive_item_seed(base_seed: int, item_id: str, canonical_payload: Mapping[str, Any]) -> int:
    """Deterministic `gx.item_seed/1` derived via SHA-256 of `(base_seed, item_id, payload)` (order-invariant!)."""
    doc = {
        "schema": "gx.item_seed/1",
        "base_seed": int(base_seed),
        "item_id": str(item_id),
        "payload": canonical_payload,
    }
    blob = json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    digest = hashlib.sha256(blob).digest()
    return 1 + (int.from_bytes(digest[:4], "big") % 2_000_000_000)


def item_out_dir(out_dir: Path, idx: int) -> Path:
    d = out_dir / "items" / f"{int(idx):06d}"
    d.mkdir(parents=True, exist_ok=True)
    return d


def write_batch_outputs(
    out_dir: Path,
    *,
    method: str,
    protocol: str,
    warm_state: str,
    records: Sequence[Mapping[str, Any]],
    extra_summary: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Write canonical `results.jsonl` + `summary.json` preserving full denominator & partial-failure status."""
    out_dir.mkdir(parents=True, exist_ok=True)
    rec_list = [dict(r) for r in records]
    (out_dir / "results.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n" for r in rec_list),
        encoding="utf-8",
    )
    n_total = len(rec_list)
    n_succeeded = sum(1 for r in rec_list if r.get("status") == "SUCCEEDED")
    n_failed = n_total - n_succeeded
    status = "SUCCEEDED" if (n_failed == 0 and n_succeeded > 0) else ("PARTIAL" if n_succeeded > 0 else "FAILED")
    extra = dict(extra_summary or {})
    extra_gx = dict(extra.pop("gx_metrics", {}) or {})
    summary: dict[str, Any] = {
        "schema": "gx.batch_summary/1",
        "method": method,
        "protocol": protocol,
        "status": status,
        "warm_state": warm_state,
        "n_total": n_total,
        "n_succeeded": n_succeeded,
        "n_failed": n_failed,
        "results_jsonl": "results.jsonl",
        "items_dir": "items",
        **extra,
        "gx_metrics": {
            "n_total": n_total,
            "n_succeeded": n_succeeded,
            "n_failed": n_failed,
            **extra_gx,
        },
    }
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return summary
