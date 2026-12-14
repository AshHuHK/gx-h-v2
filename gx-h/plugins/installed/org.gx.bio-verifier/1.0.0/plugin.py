"""Pluggable structural-biology OutputVerifier registered via ctx.verifiers.

Strict GX in-process sandbox compliance: imports ONLY Python standard library and delegates
coordinate parsing & reconciliation to isolated `python -I -B -m gx_bio_entity.verify_cli`
so Gemmi 0.7.5 + NumPy run cleanly out-of-process with zero edits to `gx_core/`.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any, Mapping

VERIFIER_ID = "org.gx.bio.structure_verifier/1"
OPERATOR_VERSION = "org.gx.bio-verifier/1.0.0+gx.bio_entity/1.0.0"


def _read_optional_target_spec(ctx: Any, admission: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if ctx is None or not isinstance(admission, Mapping):
        return None
    for inp in admission.get("inputs") or ():
        if not isinstance(inp, Mapping):
            continue
        role = str(inp.get("role") or "").lower()
        ref = inp.get("artifact_ref")
        if ref and ("target_spec" in role or role == "spec"):
            try:
                doc = ctx.read_json(ref)
                if isinstance(doc, dict) and str(doc.get("schema") or "").startswith("gx.target_spec/"):
                    return doc
            except Exception:
                continue
    return None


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
    payload = {
        "job_id": job_id,
        "run_id": run_id,
        "capability": capability,
        "staged_files": {
            str(k): [str(Path(v[0])), str(v[1])]
            for k, v in staged_files.items()
        },
        "target_spec": _read_optional_target_spec(ctx, admission),
    }
    proc = subprocess.run(
        [sys.executable, "-I", "-B", "-m", "gx_bio_entity.verify_cli"],
        input=json.dumps(payload, ensure_ascii=False),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"gx_bio_entity.verify_cli failed (rc={proc.returncode}): {proc.stderr.strip()[:400]}")
    return json.loads(proc.stdout)


def register(ctx) -> None:
    ctx.verifiers.register(
        VERIFIER_ID,
        operator_version=OPERATOR_VERSION,
        evaluate=_evaluate,
    )
