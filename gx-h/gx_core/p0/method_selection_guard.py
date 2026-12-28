"""Three-state node-level method selection guard (`match` / `conflict` / `uncertain`).

Governing principle:
- Lead autonomously picks cards, composes workflows, and adjusts research order.
- ZERO mandatory forms, ZERO pre-search ceremonies, ZERO extra approval turns.
- Only an explicit, verifiable product/role conflict on the affected node blocks that node
  (with clear explanation and matching alternatives from visible cards).
- Cards without fine-grained classification (`uncertain`) are NEVER blocked.
"""
from __future__ import annotations

import json
from typing import Any

from ..artifacts import ArtifactService
from ..errors import SchemaInvalid
from . import catalog_taxonomy

_CYCLIC_TERMS = (
    "cyclic peptide",
    "cyclic_peptide",
    "macrocycle",
    "cyclopeptide",
    "环肽",
    "大环肽",
    "大环",
    "首尾成环",
    "环状肽",
)

_BINDER_TERMS = (
    "binder",
    "binding",
    "anchor",
    "surface binder",
    "结合剂",
    "结合肽",
    "锚定",
    "固定化",
    "表面结合",
)

_LINEAR_CONTROL_TERMS = (
    "linear control",
    "linear peptide",
    "linear binder",
    "linear_control",
    "linear_peptide",
    "linear_binder",
    "non-cyclic",
    "noncyclic",
    "acyclic",
    "线性对照",
    "线性肽",
    "线性结合",
    "线性基线",
    "非环",
    "开环对照",
)

_SCAFFOLD_AROUND_MOTIF_TERMS = (
    "motif scaffold",
    "motif-scaffold",
    "motif_scaffold",
    "scaffold around",
    "build a scaffold around",
    "build protein scaffold",
    "protein scaffold around",
    "de novo scaffold around",
    "catalytic motif scaffold",
    "scaffold the motif",
    "模体支架",
    "基序支架",
    "催化基序",
    "围绕催化模体",
    "围绕催化基序",
    "以催化模体为中心",
    "以催化基序为中心",
    "围绕模体构建",
    "围绕基序构建",
    "围绕活性位点构建蛋白支架",
    "构建蛋白支架",
    "设计蛋白支架",
    "蛋白支架重塑",
    "酶支架从头设计",
)


def _load_target_spec(conn: Any, run_id: str, input_refs: list[str] | tuple[str, ...]) -> dict[str, Any] | None:
    if not input_refs:
        return None
    assets = ArtifactService(conn)
    for ref in input_refs:
        if not isinstance(ref, str) or not ref.startswith("gxa_"):
            continue
        try:
            meta = assets.describe(ref)
        except Exception:
            continue
        if not meta or meta.get("kind") != "gx_target_spec":
            continue
        try:
            raw = assets.read_bytes(ref)
            doc = json.loads(raw.decode("utf-8"))
            if isinstance(doc, dict):
                return doc
        except Exception:
            continue
    return None


def _suggest_alternatives(
    installed_cards: list[dict[str, Any]] | tuple[dict[str, Any], ...],
    *,
    desired_entity_type: str,
    exclude_cap: str,
    authorized_caps: set[str] | None = None,
) -> list[dict[str, Any]]:
    alts = []
    for card in installed_cards:
        cap = card.get("capability_version") or card.get("reference")
        if not cap or cap == exclude_cap:
            continue
        if authorized_caps is not None and cap not in authorized_caps:
            continue
        produces = card.get("produces")
        if not isinstance(produces, dict):
            continue
        if produces.get("entity_type") == desired_entity_type:
            alts.append({
                "capability": cap,
                "provider": card.get("provider"),
                "entity_type": produces.get("entity_type"),
                "summary": (card.get("method") or {}).get("objective") or card.get("purpose") or "",
            })
    return alts[:6]


def assess_node_selection(
    *,
    capability: str,
    card_meta: dict[str, Any] | None,
    question: str = "",
    branch_hypothesis: str = "",
    target_spec_doc: dict[str, Any] | None = None,
    input_roles: list[str] | tuple[str, ...] = (),
    installed_cards: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
    authorized_caps: set[str] | None = None,
) -> dict[str, Any]:
    """Evaluate one `add_node` selection into `match`, `conflict`, or `uncertain`.

    Rules:
    - Applicability is judged from THIS node's own input roles, bound ports, TargetSpec,
      node question, and committed product — NEVER from parent branch hypothesis keyword bleed
      (e.g., when parent branch says '比较环肽与线性对照', a valid linear control node is allowed).
    - Missing `produces`/`acts_on` -> `uncertain` (allowed without ceremony).
    - Explicit product contradiction -> `conflict`.
    """
    produces = card_meta.get("produces") if isinstance(card_meta, dict) else None
    acts_on = card_meta.get("acts_on") if isinstance(card_meta, dict) else None
    if not isinstance(produces, dict) or not produces:
        return {
            "verdict": "uncertain",
            "capability": capability,
            "reason": "Card has no fine-grained produces/acts_on classification; authorized exploration permitted.",
        }

    # Judge by THIS node's own question & bound inputs (not parent branch prose bleed!).
    q_fold = catalog_taxonomy.fold_term(question)

    ts_constraints = (target_spec_doc or {}).get("design_constraints") if isinstance(target_spec_doc, dict) else None
    ts_constraints = ts_constraints if isinstance(ts_constraints, dict) else {}
    ts_chemistry = catalog_taxonomy.fold_term(str(ts_constraints.get("chemistry") or ""))
    ts_cyclization = catalog_taxonomy.fold_term(str(ts_constraints.get("cyclization") or ts_constraints.get("cyclization_type") or ""))
    ts_forbidden = (target_spec_doc or {}).get("forbidden_residues") if isinstance(target_spec_doc, dict) else None
    has_forbidden_sites = bool(isinstance(ts_forbidden, list) and len(ts_forbidden) > 0)
    has_fixed_target = bool(
        isinstance(target_spec_doc, dict)
        and (
            any(
                isinstance(e, dict) and str(e.get("role", "")).lower() in ("target", "receptor")
                for e in (target_spec_doc.get("entities") or ())
            )
            or bool(target_spec_doc.get("target_chains"))
        )
    )

    # Structured contract predicates depend EXCLUSIVELY on explicit mutually-exclusive TargetSpec
    # contract fields — never on free-text question prose or undeclared inferences from fixed target
    # or forbidden_residues alone.
    ts_is_linear = ts_chemistry == "linear" or ts_cyclization == "linear"
    ts_wants_cyclic = (not ts_is_linear) and (
        any(k in ts_chemistry for k in ("cyclic", "macrocycle", "head_to_tail", "disulfide", "lactam", "thioether"))
        or any(k in ts_cyclization for k in ("head_to_tail", "disulfide", "lactam", "cyclic", "macrocycle", "thioether"))
    )

    # Prose-only advisory predicates (NEVER manufacture or cancel a structured_contract hard-block).
    prose_wants_scaffold = any(t in q_fold for t in _SCAFFOLD_AROUND_MOTIF_TERMS)
    prose_wants_linear = ts_is_linear or any(t in q_fold for t in _LINEAR_CONTROL_TERMS)
    prose_wants_cyclic = (not prose_wants_linear) and (not prose_wants_scaffold) and any(t in q_fold for t in _CYCLIC_TERMS)
    prose_wants_cyclic_binder = prose_wants_cyclic and (
        any(t in q_fold for t in _BINDER_TERMS) or has_fixed_target or has_forbidden_sites
    )

    entity_type = produces.get("entity_type")

    # Explicit conflict check 1: motif-scaffolding protein generator vs cyclic peptide binder contract
    if entity_type == "protein_scaffold_around_motif":
        if ts_wants_cyclic:
            alts = _suggest_alternatives(
                installed_cards,
                desired_entity_type="cyclic_peptide_binder",
                exclude_cap=capability,
                authorized_caps=authorized_caps,
            )
            return {
                "verdict": "conflict",
                "conflict_basis": "structured_contract",
                "capability": capability,
                "reason": (
                    f"{capability} produces a de novo protein scaffold around an embedded positive conditioning motif "
                    f"(produces={entity_type}) and conflicts with the explicit cyclic TargetSpec contract."
                ),
                "produces": produces,
                "acts_on": acts_on,
                "node_intent": {
                    "cyclic_peptide_binder_requested": True,
                    "fixed_receptor_present": bool(has_fixed_target),
                    "forbidden_sites_present": bool(has_forbidden_sites),
                    "motif_scaffold_requested": False,
                },
                "suggested_alternatives": alts,
            }
        if prose_wants_cyclic_binder:
            alts = _suggest_alternatives(
                installed_cards,
                desired_entity_type="cyclic_peptide_binder",
                exclude_cap=capability,
                authorized_caps=authorized_caps,
            )
            return {
                "verdict": "conflict",
                "conflict_basis": "prose_advisory",
                "capability": capability,
                "reason": (
                    f"{capability} produces a de novo protein scaffold around an embedded positive conditioning motif "
                    f"(produces={entity_type}); prose mentions cyclic peptide binder design (advisory only)."
                ),
                "produces": produces,
                "acts_on": acts_on,
                "node_intent": {
                    "cyclic_peptide_binder_requested": True,
                    "fixed_receptor_present": bool(has_fixed_target),
                    "forbidden_sites_present": bool(has_forbidden_sites),
                    "motif_scaffold_requested": False,
                },
                "suggested_alternatives": alts,
            }
        return {
            "verdict": "match",
            "capability": capability,
            "reason": "No conflict detected with motif-scaffolding product contract.",
            "produces": produces,
            "acts_on": acts_on,
        }

    # Explicit conflict check 2: linear-only de novo binder generator declaring strict_cyclic_conflict
    if produces.get("strict_cyclic_conflict") is True:
        if ts_wants_cyclic:
            alts = _suggest_alternatives(
                installed_cards,
                desired_entity_type="cyclic_peptide_binder",
                exclude_cap=capability,
                authorized_caps=authorized_caps,
            )
            return {
                "verdict": "conflict",
                "conflict_basis": "structured_contract",
                "capability": capability,
                "reason": (
                    f"{capability} explicitly produces {entity_type} and conflicts with the explicit cyclic TargetSpec contract."
                ),
                "produces": produces,
                "acts_on": acts_on,
                "suggested_alternatives": alts,
            }
        if prose_wants_cyclic:
            alts = _suggest_alternatives(
                installed_cards,
                desired_entity_type="cyclic_peptide_binder",
                exclude_cap=capability,
                authorized_caps=authorized_caps,
            )
            return {
                "verdict": "conflict",
                "conflict_basis": "prose_advisory",
                "capability": capability,
                "reason": (
                    f"{capability} explicitly produces {entity_type}; prose mentions cyclic design (advisory only)."
                ),
                "produces": produces,
                "acts_on": acts_on,
                "suggested_alternatives": alts,
            }

    return {
        "verdict": "match",
        "capability": capability,
        "reason": "Method card product and input-role contract are compatible with this node.",
        "produces": produces,
        "acts_on": acts_on,
    }


def enforce_decision_nodes(
    conn: Any,
    run_id: str,
    decision: dict[str, Any],
    *,
    previous_graph: dict[str, Any] | None = None,
    authorized_caps: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Run three-state selection check over all `add_node` ops in a prepared decision.

    Blocks ONLY nodes with explicit `verdict == "conflict"`, leaving `match` and `uncertain` untouched.
    """
    from . import catalog_index

    ops = decision.get("ops") if isinstance(decision, dict) else None
    if not isinstance(ops, list) or not ops:
        return []

    installed = catalog_index.installed_methods()
    by_cap = {row["capability_version"]: row for row in installed}
    branch_hyps: dict[str, str] = {}
    if isinstance(previous_graph, dict):
        for bid, bdoc in (previous_graph.get("branches") or {}).items():
            if isinstance(bdoc, dict):
                branch_hyps[bid] = str(bdoc.get("hypothesis") or "")
    for op in ops:
        if isinstance(op, dict) and op.get("op") == "open_branch":
            bid = op.get("branch")
            if isinstance(bid, str):
                branch_hyps[bid] = str(op.get("hypothesis") or "")

    assessments: list[dict[str, Any]] = []
    for idx, op in enumerate(ops):
        if not isinstance(op, dict) or op.get("op") != "add_node":
            continue
        cap = op.get("capability")
        if not isinstance(cap, str) or "@" not in cap:
            continue
        card_meta = by_cap.get(cap)
        raw_inputs = op.get("inputs")
        if isinstance(raw_inputs, dict):
            input_refs = [v for v in raw_inputs.values() if isinstance(v, str)]
        elif isinstance(raw_inputs, list):
            input_refs = [v for v in raw_inputs if isinstance(v, str)]
        else:
            input_refs = []
        ts_doc = _load_target_spec(conn, run_id, input_refs)
        bid = str(op.get("branch") or "")
        verdict = assess_node_selection(
            capability=cap,
            card_meta=card_meta,
            question=str(op.get("question") or ""),
            branch_hypothesis=branch_hyps.get(bid, ""),
            target_spec_doc=ts_doc,
            installed_cards=installed,
            authorized_caps=authorized_caps,
        )
        assessments.append(verdict)
        # Hard-block ONLY when backed by an explicit structured TargetSpec contract;
        # prose-only keyword heuristics remain non-blocking advisory assessments.
        if verdict["verdict"] == "conflict" and verdict.get("conflict_basis") == "structured_contract":
            raise SchemaInvalid(
                f"Node {op.get('node') or idx} method conflict: {verdict['reason']}",
                details={
                    "reason": "method_product_conflict",
                    "selection_verdict": "conflict",
                    "conflict_basis": "structured_contract",
                    "node": op.get("node"),
                    "capability": cap,
                    "produces": verdict.get("produces"),
                    "acts_on": verdict.get("acts_on"),
                    "node_intent": verdict.get("node_intent"),
                    "suggested_alternatives": verdict.get("suggested_alternatives", []),
                },
            )
    return assessments
