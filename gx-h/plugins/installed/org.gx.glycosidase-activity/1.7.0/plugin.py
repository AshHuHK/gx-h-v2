"""Bind stage-aware enzyme CPU joint review (@8) reusing existing activity/stability predictors.

Supports both:
- Legacy 5-input dispatch: [activity_a, activity_b, temperature_model, stability, measurements] with parameters={}
- Extended 6- or 7-input dispatch with optional review_context and/or raw assay.json.

When optional roles are omitted, bind() resolves verified upstream assay/context artifacts from the
source Jobs (matching parent_id, panel_sha256, and assay_sha256) without mutating caller-requested
named slots or misattributing conflicting materials.
"""
import hashlib
import json

REVIEW = "glycosidase-activity-review@8"
REQUIRED_ROLES = ("activity_a", "activity_b", "temperature_model", "stability", "measurements")
ROLES = (
    "activity_a",
    "activity_b",
    "temperature_model",
    "stability",
    "measurements",
    "review_context",
    "assay",
)

SUPPORTED_FULL_KINETICS = (
    {"catapro-activity@2", "catpred-activity@2"},
    {"catapro-activity@1", "catpred-activity@1"},
)
SUPPORTED_TEMP_MODELS = {
    "dltkcat-activity@2": {"catapro-activity@2", "catpred-activity@2"},
    "dltkcat-activity@1": {"catapro-activity@1", "catpred-activity@1"},
}
CONTEXT_SCHEMAS = frozenset({
    "gx.enzyme_review_context/1",
    "gx.food_trehalase_assay_materials/1",
    "gx.food_trehalase_parent/1",
    "gx.glycosidase_activity_assay/1",
})
SENTINEL_SCHEMAS = frozenset({
    "gx.glycosidase_activity_measurements/1",
    "gx.glycosidase_activity_scores/1",
})


def roles(capability):
    if capability != REVIEW:
        raise ValueError(f"Unknown capability {capability!r}")
    return ROLES


def _check_optional_identity(doc, raw_bytes, core_doc, *, role_label):
    """Fail fast with a locatable diagnostic when supplied context/assay conflicts with core inputs."""
    schema = doc.get("schema")
    if schema == "gx.glycosidase_activity_assay/1":
        if raw_bytes is not None and core_doc is not None:
            actual_sha = hashlib.sha256(raw_bytes).hexdigest()
            expected_sha = core_doc.get("assay_sha256")
            if expected_sha and actual_sha != expected_sha:
                raise ValueError(
                    f"Assay raw bytes SHA-256 conflict at {role_label}: supplied {actual_sha} "
                    f"differs from formal assay_sha256 {expected_sha}."
                )
        if core_doc is not None:
            if doc.get("parent_id") != core_doc.get("parent_id"):
                raise ValueError(
                    f"Assay parent_id conflict at {role_label}: supplied {doc.get('parent_id')!r} "
                    f"differs from formal parent_id {core_doc.get('parent_id')!r}."
                )
            if doc.get("substrate_id") != core_doc.get("substrate_id"):
                raise ValueError(
                    f"Assay substrate_id conflict at {role_label}: supplied {doc.get('substrate_id')!r} "
                    f"differs from formal substrate_id {core_doc.get('substrate_id')!r}."
                )
        return

    if core_doc is None:
        return

    ctx_parent = doc.get("parent_id") or doc.get("accession")
    if ctx_parent is not None and ctx_parent != core_doc.get("parent_id"):
        raise ValueError(
            f"Context parent_id conflict at {role_label}: supplied {ctx_parent!r} "
            f"differs from formal parent_id {core_doc.get('parent_id')!r}."
        )
    for field in ("panel_sha256", "assay_sha256", "sequence_sha256", "substrate_id"):
        if field in doc and doc[field] is not None and core_doc.get(field) is not None:
            if doc[field] != core_doc[field]:
                raise ValueError(
                    f"Context {field} conflict at {role_label}: supplied {doc[field]!r} "
                    f"differs from formal {field} {core_doc[field]!r}."
                )


def _discover_upstream_context(ctx, core_refs, core_doc):
    """Prefer existing named, authorized, traceable upstream artifacts bound by source Job and identity."""
    conn = getattr(ctx, "_conn", None)
    run_id = getattr(ctx, "_run", None)
    assets = getattr(ctx, "_assets", None)
    if conn is None or not run_id or assets is None:
        return None, None

    expected_parent = core_doc.get("parent_id")
    expected_panel = core_doc.get("panel_sha256")
    expected_assay = core_doc.get("assay_sha256")
    expected_seq = core_doc.get("sequence_sha256")

    auto_assay_ref = None
    auto_ctx_ref = None

    def _read_verified_artifact(ref):
        try:
            row = conn.execute(
                "SELECT artifact_ref, run_id, sha256, published, media_type FROM artifacts "
                "WHERE artifact_ref=? AND run_id=? AND published=1",
                (ref, run_id),
            ).fetchone()
            if row is None:
                return None, None, None
            raw = assets.read_bytes(ref, expected_sha256=row["sha256"])
            return row, raw, json.loads(raw)
        except Exception:
            return None, None, None

    def _matches_identity(doc):
        p = doc.get("parent_id") or doc.get("accession")
        if p is not None and expected_parent is not None and p != expected_parent:
            return False
        if "panel_sha256" in doc and doc["panel_sha256"] and expected_panel and doc["panel_sha256"] != expected_panel:
            return False
        if "assay_sha256" in doc and doc["assay_sha256"] and expected_assay and doc["assay_sha256"] != expected_assay:
            return False
        if "sequence_sha256" in doc and doc["sequence_sha256"] and expected_seq and doc["sequence_sha256"] != expected_seq:
            return False
        return True

    # 1. Inspect upstream admission manifests of the 3 activity score reports for their bound assay.json
    for ref in core_refs[:3]:
        if not isinstance(ref, str) or not ref.startswith("gxa_"):
            continue
        art = conn.execute(
            "SELECT job_id FROM artifacts WHERE artifact_ref=? AND run_id=?",
            (ref, run_id),
        ).fetchone()
        if not art or not art["job_id"]:
            continue
        mrow = conn.execute(
            "SELECT admission_json FROM p0_execution_manifests WHERE job_id=?",
            (art["job_id"],),
        ).fetchone()
        if not mrow or not mrow["admission_json"]:
            continue
        try:
            adm = json.loads(mrow["admission_json"])
        except Exception:
            continue
        for inp in adm.get("inputs") or ():
            if inp.get("role") == "assay" and isinstance(inp.get("artifact_ref"), str):
                cand_ref = inp["artifact_ref"]
                row, raw, doc = _read_verified_artifact(cand_ref)
                if (
                    row is not None
                    and isinstance(doc, dict)
                    and doc.get("schema") == "gx.glycosidase_activity_assay/1"
                    and hashlib.sha256(raw).hexdigest() == expected_assay
                    and _matches_identity(doc)
                ):
                    auto_assay_ref = cand_ref
                    break
        if auto_assay_ref:
            break

    # 2. Inspect measurements producer job (e.g. trehalase-assay-materials@1) for sibling assay & report/parent
    meas_ref = core_refs[4]
    if isinstance(meas_ref, str) and meas_ref.startswith("gxa_"):
        mart = conn.execute(
            "SELECT job_id FROM artifacts WHERE artifact_ref=? AND run_id=?",
            (meas_ref, run_id),
        ).fetchone()
        if mart and mart["job_id"]:
            sibs = conn.execute(
                "SELECT artifact_ref, rel_path FROM artifacts "
                "WHERE job_id=? AND run_id=? AND published=1 ORDER BY created_at ASC",
                (mart["job_id"], run_id),
            ).fetchall()
            for sib in sibs:
                sref = sib["artifact_ref"]
                if sref == meas_ref:
                    continue
                row, raw, doc = _read_verified_artifact(sref)
                if not isinstance(doc, dict):
                    continue
                sch = doc.get("schema")
                if (
                    auto_assay_ref is None
                    and sch == "gx.glycosidase_activity_assay/1"
                    and hashlib.sha256(raw).hexdigest() == expected_assay
                    and _matches_identity(doc)
                ):
                    auto_assay_ref = sref
                elif (
                    auto_ctx_ref is None
                    and sch in ("gx.food_trehalase_assay_materials/1", "gx.enzyme_review_context/1")
                    and _matches_identity(doc)
                ):
                    auto_ctx_ref = sref
            if auto_ctx_ref is None:
                mrow = conn.execute(
                    "SELECT admission_json FROM p0_execution_manifests WHERE job_id=?",
                    (mart["job_id"],),
                ).fetchone()
                if mrow and mrow["admission_json"]:
                    try:
                        adm = json.loads(mrow["admission_json"])
                    except Exception:
                        adm = {}
                    for inp in adm.get("inputs") or ():
                        if inp.get("role") == "parent" and isinstance(inp.get("artifact_ref"), str):
                            row, _, doc = _read_verified_artifact(inp["artifact_ref"])
                            if (
                                isinstance(doc, dict)
                                and doc.get("schema") == "gx.food_trehalase_parent/1"
                                and _matches_identity(doc)
                            ):
                                auto_ctx_ref = inp["artifact_ref"]
                                break

    return auto_ctx_ref, auto_assay_ref


def validate(ctx, capability, inputs, parameters, *, producers):
    if capability != REVIEW:
        raise ValueError(f"Unknown capability {capability!r}")
    if parameters:
        raise ValueError(f"{REVIEW} requires empty parameters.")
    if len(inputs) not in (5, 6, 7):
        raise ValueError(
            "Supply 5 core attachments in order "
            "('activity_a', 'activity_b', 'temperature_model', 'stability', 'measurements'), "
            "optionally followed by 'review_context' and/or 'assay'."
        )
    core_refs = inputs[:5]
    if len(set(core_refs)) != 5:
        raise ValueError(
            "The first five attachments ('activity_a', 'activity_b', 'temperature_model', 'stability', 'measurements') "
            "must be distinct."
        )

    producers_map = producers or {}
    known = {}
    known_raw = {}
    for idx, role in enumerate(ROLES[:len(inputs)]):
        ref = inputs[idx]
        if ref not in producers_map:
            raw = ctx.read_bytes(ref)
            known_raw[role] = raw
            known[role] = json.loads(raw)

    core_schemas = {
        "activity_a": "gx.glycosidase_activity_scores/1",
        "activity_b": "gx.glycosidase_activity_scores/1",
        "temperature_model": "gx.glycosidase_activity_scores/1",
        "stability": "gx.glycosidase_stability_comparison/1",
        "measurements": "gx.glycosidase_activity_measurements/1",
    }
    for role, expected_schema in core_schemas.items():
        if role in known and known[role].get("schema") != expected_schema:
            raise ValueError(f"Expected {expected_schema} at {role}.")

    ab_methods = [known[k].get("method") for k in ("activity_a", "activity_b") if k in known]
    if len(set(ab_methods)) != len(ab_methods):
        raise ValueError("Expected one CataPro and one CatPred report (duplicate method supplied).")
    if ab_methods and not any(set(ab_methods) <= pair for pair in SUPPORTED_FULL_KINETICS):
        raise ValueError("Expected one CataPro and one CatPred report from matching model version.")

    temp_method = known["temperature_model"].get("method") if "temperature_model" in known else None
    if temp_method is not None:
        if temp_method not in SUPPORTED_TEMP_MODELS:
            raise ValueError("Expected the DLTKcat temperature-conditioned report as the third input.")
        if ab_methods and not (set(ab_methods) <= SUPPORTED_TEMP_MODELS[temp_method]):
            raise ValueError("Activity model versions must match across CataPro, CatPred, and DLTKcat.")

    core_doc = known.get("activity_a") or known.get("activity_b") or known.get("temperature_model")

    if len(inputs) >= 6 and "review_context" in known:
        rc_ref = inputs[5]
        rc_doc = known["review_context"]
        rc_schema = rc_doc.get("schema")
        # Allow middle-omitted sentinel (when caller passed named {"assay": ...} omitting review_context)
        is_middle_sentinel = (len(inputs) == 7 and rc_ref in core_refs and rc_schema in SENTINEL_SCHEMAS)
        if not is_middle_sentinel:
            if rc_schema not in CONTEXT_SCHEMAS:
                raise ValueError(
                    f"Unsupported review_context schema {rc_schema!r}; expected one of {sorted(CONTEXT_SCHEMAS)}."
                )
            _check_optional_identity(rc_doc, known_raw["review_context"], core_doc, role_label="review_context")

    if len(inputs) == 7 and "assay" in known:
        assay_ref = inputs[6]
        assay_doc = known["assay"]
        assay_schema = assay_doc.get("schema")
        is_sentinel = (assay_ref in core_refs and assay_schema in SENTINEL_SCHEMAS)
        if not is_sentinel:
            if assay_schema != "gx.glycosidase_activity_assay/1":
                raise ValueError(
                    f"Expected gx.glycosidase_activity_assay/1 at assay, got {assay_schema!r}."
                )
            _check_optional_identity(assay_doc, known_raw["assay"], core_doc, role_label="assay")


def bind(ctx, capability, refs, parameters):
    validate(ctx, capability, refs, parameters, producers={})
    a_ref, b_ref, t_ref, s_ref, m_ref = refs[:5]
    core_doc = ctx.read_json(a_ref)

    explicit_ctx = None
    explicit_assay = None
    if len(refs) >= 6:
        r6 = refs[5]
        d6 = ctx.read_json(r6)
        if not (len(refs) == 7 and r6 in refs[:5] and d6.get("schema") in SENTINEL_SCHEMAS):
            explicit_ctx = r6
    if len(refs) == 7:
        r7 = refs[6]
        d7 = ctx.read_json(r7)
        if not (r7 in refs[:5] and d7.get("schema") in SENTINEL_SCHEMAS):
            explicit_assay = r7

    auto_ctx, auto_assay = (None, None)
    if explicit_ctx is None or explicit_assay is None:
        auto_ctx, auto_assay = _discover_upstream_context(ctx, refs[:5], core_doc)

    # Preserve exact caller-requested slot bindings; fill only omitted optional slots.
    if len(refs) == 7:
        ctx_bound = refs[5] if explicit_ctx is not None else (auto_ctx or refs[5])
        assay_bound = refs[6] if explicit_assay is not None else (auto_assay or refs[6])
    elif len(refs) == 6:
        ctx_bound = refs[5]
        assay_bound = auto_assay or m_ref
    else:
        ctx_bound = auto_ctx or m_ref
        assay_bound = auto_assay or m_ref

    return {
        "activity_a": a_ref,
        "activity_b": b_ref,
        "temperature_model": t_ref,
        "stability": s_ref,
        "measurements": m_ref,
        "review_context": ctx_bound,
        "assay": assay_bound,
    }, {}


def register(ctx):
    ctx.capabilities.add_manifest("methods/review.json")
    contract = json.loads(ctx.read_file("review-claims.json"))
    ctx.goal_methods.register(REVIEW, validate=validate, bind=bind, science_contract=lambda capability: contract)
