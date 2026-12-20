"""Deterministic release-artifact sync & verification for canonical sources and manifest slot maps.

Build-time only (never imported by `gx_core/plugins/loader.py`).
- Syncs single canonical source `gx_libs/gx_meter_entity/meter_object.py` to self-contained
  release copies + pins reader SHA-256 into `reader_loader.py` and method manifests.
- Derives fixed required slot-position maps directly from `gx_core.capabilities.manifest.ordered_input_roles`
  so plugins never duplicate hand-written regex argv parsing.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import sys
from typing import Any

_HARNESS_ROOT = Path(__file__).resolve().parents[2]
if str(_HARNESS_ROOT) not in sys.path:
    sys.path.insert(0, str(_HARNESS_ROOT))

from gx_core.capabilities import contract as cap_contract, manifest as cap_manifest
from gx_core.domain import ids
from gx_core.plugins import catalog as p_catalog


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def derive_slot_positions(manifest_path: Path) -> dict[str, int]:
    """Derive deterministic `{role: position}` from `capabilities.manifest.ordered_input_roles`."""
    doc = json.loads(manifest_path.read_text(encoding="utf-8"))
    man = doc.get("manifest", doc)
    roles = list(cap_manifest.ordered_input_roles(man))
    return {role: idx for idx, role in enumerate(roles)}


def sync_slot_positions_file(manifest_path: Path, out_path: Path, *, check_only: bool = False) -> dict[str, Any]:
    positions = derive_slot_positions(manifest_path)
    expected_bytes = (ids.canonical_json(positions) + "\n").encode("utf-8")
    actual_bytes = out_path.read_bytes() if out_path.is_file() else None
    in_sync = actual_bytes == expected_bytes
    if not check_only and not in_sync:
        out_path.write_bytes(expected_bytes)
        in_sync = True
    return {"path": str(out_path), "positions": positions, "in_sync": in_sync}


def sync_meter_release(
    harness_root: Path,
    *,
    audit_version: str = "1.2.1",
    verifier_version: str = "1.1.0",
    check_only: bool = False,
    allow_update_shipped: bool = False,
) -> dict[str, Any]:
    """Deterministically sync or verify canonical `meter_object.py` -> self-contained release copies + pins."""
    wp_path = harness_root / "config/workflow_packages.json"
    wp_existing = json.loads(wp_path.read_text(encoding="utf-8"))
    if not check_only and not allow_update_shipped:
        shipped_paths = {row.get("path") for row in (wp_existing.get("plugins") or []) + (wp_existing.get("archived_plugins") or [])}
        target_paths = [
            f"org.gx.meter-energy-audit/{audit_version}",
            f"org.gx.meter-energy-verifier/{verifier_version}",
        ]
        already_shipped = [p for p in target_paths if p in shipped_paths]
        if already_shipped:
            raise ValueError(
                f"Refusing to mutate already-pinned shipped package(s) {already_shipped}; "
                "bump to an unreleased version or pass --allow-update-shipped explicitly."
            )
    canonical_src = harness_root / "gx_libs/gx_meter_entity/meter_object.py"
    audit_dir = harness_root / "plugins/installed/org.gx.meter-energy-audit" / audit_version
    verifier_dir = harness_root / "plugins/installed/org.gx.meter-energy-verifier" / verifier_version
    audit_copy = audit_dir / "scripts/meter_object.py"
    verifier_copy = verifier_dir / "meter_object.py"
    loader_py = audit_dir / "scripts/reader_loader.py"

    canonical_bytes = canonical_src.read_bytes()
    reader_sha = _sha256_bytes(canonical_bytes)
    problems: list[str] = []

    for label, target in (("audit_copy", audit_copy), ("verifier_copy", verifier_copy)):
        cur = target.read_bytes() if target.is_file() else None
        if cur != canonical_bytes:
            if check_only:
                problems.append(f"{label} differs from canonical {canonical_src.name}")
            else:
                target.write_bytes(canonical_bytes)

    if loader_py.is_file():
        ltxt = loader_py.read_text(encoding="utf-8")
        new_ltxt, n = re.subn(
            r'EXPECTED_READER_SHA256 = "[0-9a-f]{64}"',
            f'EXPECTED_READER_SHA256 = "{reader_sha}"',
            ltxt,
        )
        if n != 1:
            problems.append(f"reader_loader.py missing EXPECTED_READER_SHA256 constant (matches={n})")
        elif new_ltxt != ltxt:
            if check_only:
                problems.append("reader_loader.py EXPECTED_READER_SHA256 out of sync with canonical reader")
            else:
                loader_py.write_text(new_ltxt, encoding="utf-8")
    else:
        problems.append(f"missing {loader_py}")

    verifier_dig = p_catalog.package_digest(verifier_dir)
    v_meta = json.loads((verifier_dir / "gx_plugin.json").read_text(encoding="utf-8"))
    verifier_ext_ids = {
        ext.get("id") for ext in (v_meta.get("extensions") or [])
        if isinstance(ext, dict) and ext.get("contract") == "verifier" and ext.get("id")
    }
    for script_name, method_name in (
        ("ingest_telemetry.py", "meter-telemetry-ingest.json"),
        ("evaluate_balance.py", "meter-energy-balance.json"),
    ):
        sp = audit_dir / "scripts" / script_name
        mp = audit_dir / "methods" / method_name
        script_sha = _sha256_bytes(sp.read_bytes())
        mdoc = json.loads(mp.read_text(encoding="utf-8"))
        changed = False
        if mdoc["manifest"]["source"]["sha256"] != script_sha:
            if check_only:
                problems.append(f"{method_name} source.sha256 mismatch")
            else:
                mdoc["manifest"]["source"]["sha256"] = script_sha
                changed = True
        vdecl = cap_contract.manifest_verifier_decl(mdoc["manifest"])
        if vdecl and vdecl.get("id") in verifier_ext_ids and vdecl.get("digest") != verifier_dig:
            if check_only:
                problems.append(f"{method_name} gx.method_contract/1.verifier.digest mismatch (expected {verifier_dig})")
            else:
                mc = mdoc["manifest"]["applicable_domain"][cap_contract.METHOD_CONTRACT_KEY]
                mc["verifier"] = {"id": vdecl["id"], "digest": verifier_dig}
                changed = True
        sv = (mdoc["manifest"].get("applicable_domain") or {}).get("gx.scientific_verifier/1")
        if isinstance(sv, dict) and sv.get("expected_verifier_digest") != verifier_dig:
            if check_only:
                problems.append(f"{method_name} expected_verifier_digest mismatch")
            else:
                sv["expected_verifier_digest"] = verifier_dig
                changed = True
        if changed:
            mp.write_text(json.dumps(mdoc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    audit_dig = p_catalog.package_digest(audit_dir)
    wp_path = harness_root / "config/workflow_packages.json"
    wp = json.loads(wp_path.read_text(encoding="utf-8"))
    expected_pins = {
        f"org.gx.meter-energy-audit/{audit_version}": audit_dig,
        f"org.gx.meter-energy-verifier/{verifier_version}": verifier_dig,
    }
    wp_changed = False
    for row in wp.get("plugins", []):
        p = row.get("path")
        if p in expected_pins and row.get("sha256") != expected_pins[p]:
            if check_only:
                problems.append(f"workflow_packages.json pin mismatch for {p}")
            else:
                row["sha256"] = expected_pins[p]
                wp_changed = True
    if wp_changed:
        wp_path.write_text(json.dumps(wp, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    return {
        "ok": not problems,
        "problems": problems,
        "reader_sha256": reader_sha,
        "audit_digest": audit_dig,
        "verifier_digest": verifier_dig,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--harness-root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--check", action="store_true", help="Verify sync without modifying files")
    parser.add_argument("--audit-version", default="1.2.1")
    parser.add_argument("--verifier-version", default="1.1.0")
    parser.add_argument("--allow-update-shipped", action="store_true", help="Explicitly allow mutating already-pinned versions")
    args = parser.parse_args(argv)

    meter_res = sync_meter_release(
        args.harness_root,
        audit_version=args.audit_version,
        verifier_version=args.verifier_version,
        check_only=args.check,
        allow_update_shipped=args.allow_update_shipped,
    )
    rmb_manifest = args.harness_root / "plugins/installed/org.gx.record-method-builder/1.3.0/methods/run-record-coverage.json"
    rmb_out = args.harness_root / "plugins/installed/org.gx.record-method-builder/1.3.0/slot_positions.json"
    rmb_res = sync_slot_positions_file(rmb_manifest, rmb_out, check_only=args.check) if rmb_manifest.is_file() else None
    ok = meter_res["ok"] and (rmb_res is None or rmb_res["in_sync"])
    print(json.dumps({"ok": ok, "meter": meter_res, "record_method_builder": rmb_res}, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
