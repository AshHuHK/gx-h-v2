"""Fail-closed plural-chain structural-biology OutputVerifier (`org.gx.bio.structure_verifier/4`).

Strict GX in-process sandbox compliance:
  - Imports ONLY Python standard library.
  - Reads ONLY exact declared admission input slots (`target_spec`, `evaluation_criteria`/`criteria`,
    `request`, `reference_structure`/structure) via read-only `MethodContext(writable=False)`.
  - Positively verifies host library compatibility (`gx-bio-entity >= 1.2.0` AND `verifier_mode == "v4"`)
    independent of worker GPU runtime admission; fails closed to `UNASSESSED` with
    `host_verifier_library_incompatible` and ZERO eligible members on any mismatch!
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Mapping

VERIFIER_ID = "org.gx.bio.structure_verifier/4"
OPERATOR_VERSION = "org.gx.bio-verifier/3.1.0"
MIN_GX_BIO_ENTITY_VERSION = (1, 2, 0)

_TARGET_SPEC_SLOTS = frozenset({"target_spec"})
_CRITERIA_SLOTS = frozenset({"evaluation_criteria", "criteria"})
_REQUEST_SLOTS = frozenset({"request"})
_REF_STRUCTURE_SLOTS = frozenset({
    "reference_structure",
    "input_structure",
    "target_structure",
    "parent_structure",
    "candidate_structure",
    "structure",
})


def _parse_version_tuple(raw: Any) -> tuple[int, int, int] | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    m = re.match(r"^\s*(\d+)\.(\d+)(?:\.(\d+))?", raw.strip())
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0))


def _fail_closed_host_receipt(
    *,
    job_id: str,
    run_id: str,
    capability: str,
    staged_files: Mapping[str, tuple[Path, str]],
    reason: str,
    observed_version: str | None = None,
) -> dict[str, Any]:
    published = [
        {"output_name": str(name), "sha256": str(sha)}
        for name, (_, sha) in sorted(staged_files.items())
    ]
    return {
        "schema": "gx.sci_verification_receipt/1",
        "job_id": job_id,
        "run_id": run_id,
        "capability": capability,
        "operator_version": OPERATOR_VERSION,
        "overall_scientific_verdict": "UNASSESSED",
        "published_outputs": published,
        "layer1_frozen_intent": {
            "verifier": VERIFIER_ID,
            "verifier_mode": "v4",
            "verifier_library": "gx-bio-entity",
            "required_min_version": "1.2.0",
            "observed_host_version": observed_version,
            "host_compatibility_error": reason,
        },
        "layer2_model_actual_read": {},
        "layer3_coordinate_recomputation": {
            "reason": "host_verifier_library_incompatible",
            "detail": reason,
        },
        "schema_validation": {
            "valid": False,
            "checked": False,
            "checked_count": 0,
            "errors": [f"host_verifier_library_incompatible:{reason}"],
        },
        "consumption_eligibility": [],
    }


def _declared_slot_names(manifest_doc: Mapping[str, Any] | None) -> set[str] | None:
    if not isinstance(manifest_doc, Mapping):
        return None
    raw = manifest_doc.get("inputs")
    if isinstance(raw, list):
        names = {
            str(item.get("role") or item.get("name") or "").strip()
            for item in raw
            if isinstance(item, Mapping)
        }
        names.discard("")
        return names or None
    if isinstance(raw, Mapping):
        names = {str(k).strip() for k in raw.keys() if str(k).strip()}
        return names or None
    return None


def _exact_admission_input(
    admission: Mapping[str, Any] | None,
    allowed_roles: frozenset[str],
    declared_slots: set[str] | None,
) -> Mapping[str, Any] | None:
    if not isinstance(admission, Mapping):
        return None
    for inp in admission.get("inputs") or ():
        if not isinstance(inp, Mapping):
            continue
        role = str(inp.get("role") or "").strip()
        if not role or role not in allowed_roles:
            continue
        if declared_slots is not None and role not in declared_slots:
            continue
        if inp.get("artifact_ref"):
            return inp
    return None


def _suffix_for_structure(info: Mapping[str, Any]) -> str:
    rel = str(info.get("rel_path") or "").lower()
    for ext in (".cif.gz", ".mmcif.gz", ".cif", ".mmcif", ".pdb.gz", ".pdb"):
        if rel.endswith(ext):
            return ext
    mt = str(info.get("media_type") or "").lower()
    if "cif" in mt:
        return ".cif"
    return ".pdb"


def _evaluate(
    *,
    job_id: str,
    run_id: str,
    capability: str,
    staged_files: Mapping[str, tuple[Path, str]],
    admission: Mapping[str, Any] | None = None,
    manifest_doc: Mapping[str, Any] | None = None,
    ctx: Any = None,
    **kwargs: Any,
) -> dict[str, Any]:
    declared_slots = _declared_slot_names(manifest_doc)
    target_spec_doc: dict[str, Any] | None = None
    criteria_doc: dict[str, Any] | None = None
    request_doc: Any = None
    criteria_sha256 = ""
    contract_schemas: dict[str, Any] | None = None
    pkg_digest_helper: dict[str, Any] | None = None
    host_python = str(kwargs.get("host_python") or sys.executable)

    with tempfile.TemporaryDirectory(prefix="gx-bio-verifier-v4-") as tmpdir:
        ref_struct_path: str | None = None
        if ctx is not None:
            if hasattr(ctx, "contract_schema"):
                contract_schemas = {"science_io": dict(ctx.contract_schema("science_io"))}
            if hasattr(ctx, "pkg_digest_helper"):
                pkg_digest_helper = dict(ctx.pkg_digest_helper())

            ts_inp = _exact_admission_input(admission, _TARGET_SPEC_SLOTS, declared_slots)
            if ts_inp is not None:
                doc = ctx.read_json(ts_inp["artifact_ref"])
                if isinstance(doc, dict):
                    target_spec_doc = doc

            cr_inp = _exact_admission_input(admission, _CRITERIA_SLOTS, declared_slots)
            if cr_inp is not None:
                doc = ctx.read_json(cr_inp["artifact_ref"])
                if isinstance(doc, dict):
                    criteria_doc = doc
                    criteria_sha256 = str(cr_inp.get("sha256") or "")

            req_inp = _exact_admission_input(admission, _REQUEST_SLOTS, declared_slots)
            if req_inp is not None:
                doc = ctx.read_json(req_inp["artifact_ref"])
                if isinstance(doc, (dict, list)):
                    request_doc = doc

            rs_inp = _exact_admission_input(admission, _REF_STRUCTURE_SLOTS, declared_slots)
            if rs_inp is not None:
                ref = rs_inp["artifact_ref"]
                info = ctx.describe(ref)
                raw = ctx.read_bytes(ref, expected_sha256=rs_inp.get("sha256") or info.get("sha256"))
                dst = Path(tmpdir) / ("reference" + _suffix_for_structure(info))
                dst.write_bytes(raw)
                ref_struct_path = str(dst)

        # Positive host-library version & mode handshake BEFORE accepting any verification result.
        probe = subprocess.run(
            [
                host_python,
                "-I",
                "-B",
                "-c",
                "import json, gx_bio_entity as g, gx_bio_entity.verify_cli as c; "
                "print(json.dumps({'version': getattr(g, 'VERSION', None), "
                "'modes': sorted(getattr(c, 'SUPPORTED_VERIFIER_MODES', ()))}))",
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if probe.returncode != 0:
            return _fail_closed_host_receipt(
                job_id=job_id,
                run_id=run_id,
                capability=capability,
                staged_files=staged_files,
                reason=f"host_probe_failed:{(probe.stderr or probe.stdout).strip()[:200]}",
            )
        try:
            probe_info = json.loads(probe.stdout)
        except Exception as exc:
            return _fail_closed_host_receipt(
                job_id=job_id,
                run_id=run_id,
                capability=capability,
                staged_files=staged_files,
                reason=f"host_probe_invalid_json:{exc}",
            )
        obs_ver_str = probe_info.get("version")
        obs_ver = _parse_version_tuple(obs_ver_str)
        obs_modes = set(probe_info.get("modes") or ())
        if obs_ver is None or obs_ver < MIN_GX_BIO_ENTITY_VERSION or "v4" not in obs_modes:
            return _fail_closed_host_receipt(
                job_id=job_id,
                run_id=run_id,
                capability=capability,
                staged_files=staged_files,
                reason=f"requires gx-bio-entity>=1.2.0 with mode 'v4'; observed version={obs_ver_str!r}, modes={sorted(obs_modes)}",
                observed_version=str(obs_ver_str) if obs_ver_str is not None else None,
            )

        admitted_params = (
            admission.get("parameters") or admission.get("params") or {}
            if isinstance(admission, Mapping)
            else {}
        )
        selected_target_chain = (
            str(admitted_params.get("antigen_chain") or "").strip() or None
            if isinstance(admitted_params, Mapping)
            else None
        )
        payload = {
            "verifier_mode": "v4",
            "verifier_id": VERIFIER_ID,
            "operator_version": OPERATOR_VERSION,
            "job_id": job_id,
            "run_id": run_id,
            "capability": capability,
            "staged_files": {
                str(k): [str(Path(v[0])), str(v[1])]
                for k, v in staged_files.items()
            },
            "target_spec": target_spec_doc,
            "evaluation_criteria": criteria_doc,
            "criteria_sha256": criteria_sha256,
            "reference_structure_path": ref_struct_path,
            "request_doc": request_doc,
            "selected_target_chain": selected_target_chain,
            "contract_schemas": contract_schemas,
            "pkg_digest_helper": pkg_digest_helper,
        }
        proc = subprocess.run(
            [host_python, "-I", "-B", "-m", "gx_bio_entity.verify_cli"],
            input=json.dumps(payload, ensure_ascii=False),
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"gx_bio_entity.verify_cli v4 exited {proc.returncode}: {(proc.stderr or proc.stdout).strip()[:400]}"
            )
        receipt = json.loads(proc.stdout)
        # Double-check receipt affirmatively confirms v4 execution (defense in depth against silent downgrade).
        l1 = receipt.get("layer1_frozen_intent") if isinstance(receipt, dict) else None
        if not isinstance(l1, dict) or l1.get("verifier_mode") != "v4":
            return _fail_closed_host_receipt(
                job_id=job_id,
                run_id=run_id,
                capability=capability,
                staged_files=staged_files,
                reason="verify_cli did not affirmatively confirm verifier_mode='v4'",
                observed_version=str(obs_ver_str),
            )
        return receipt


def register(ctx: Any) -> None:
    ctx.verifiers.register(VERIFIER_ID, operator_version=OPERATOR_VERSION, evaluate=_evaluate)
