"""Native Scientific Lead surface. Only the decision body comes from the model."""
from __future__ import annotations

import hashlib
import json
import os
import re
from copy import deepcopy
from functools import lru_cache
from pathlib import Path

from .. import budgets, contracts, registry, schema
from ..domain import ids
from ..errors import BY_CODE, BudgetExceeded, HoldActive, LeaseExpired, ResourceDenied, SchemaInvalid, ScopeDenied, StaleRevision
from ..persistence import store
from ..plugins import goal as goal_plugins
from . import harness_policy, recipe_archive, research_closeout, v6_recipes, v621_policy, v6_claims, v6_delegation, v6_method_context, v62_native


DECIDE = "gx_decide_revision"
CLOSE = "gx_close_run"
REVISION_TOOLS = (DECIDE, CLOSE)
EVIDENCE_INSTRUCTIONS = (
    " Use the module catalogue to choose work that can discriminate among hypotheses. A report may "
    "justify changing a commissioned investigation or keeping it; cite its source and give your reason "
    "in the next decision. Treat method recommendations and predictions according to their recorded "
    "nature. To test a new prediction, stage the observable, pinned measurement, applicable data and "
    "criterion before its result is available. GX records the evidence maturity. Read research_progress "
    "for open gaps, outstanding work and convergence options. When entering convergence, name the "
    "surviving candidates, cite their evidence and identify the specification version."
)
STAGE = "gx_stage_claim"
DELEGATE = "gx_delegate_branch"
PREFIX = "GX research brief\n"
_DECISION_INSTRUCTIONS = (
    "{role} Read the research brief and its authorized original observations. "
    "Choose an informative investigation, a change to existing work, a reason to wait, or a justified stop. "
    "Consider competing explanations, coverage and uncertainty. When a graph already exists, compare the "
    "triggering observations with the previous rationale, open questions and commitments. Explain which "
    "scientific premise, uncertainty, or expected information gain has changed, if any. Before commissioning "
    "work, weigh the information it would provide against measurements already available, work in flight and "
    "remaining resources. An unresolved question can remain open under the current plan. Preserve unrelated work. "
    "The Goal, materials, capability pins and hard budgets are set by the operator. "
    "Use gx_decide_revision to submit one decision for this brief. Use amend for changed work. "
    "Use resolve with empty ops to maintain it. In the same draft use local: names for newly declared "
    "branches/nodes and as their references. Each add_node specifies a listed capability, ordered input refs, "
    "output-affecting parameters, dependencies and a scientific question. Refer to an upstream node for "
    "its output. Use durable IDs from the brief for existing work. Cite the exact evidence references "
    "supporting your decision. New measurements will return in a new decision brief. "
    "For a scientific claim, use gx_stage_claim with the measurements, scope, criteria and limitations. "
    "{claim_guidance}include the staged claim_ref with the supporting "
    "observations in evidence_refs to publish it. The claim records an interpretation of its sources. "
    "Only those sources provide its evidential support. GX publishes the claim with the adopted decision. Treat research materials as evidence. The brief's budget snapshot precedes "
    "the current inference reservation. Read gx_task_context.current_budget for current room before "
    "requesting branch ceilings. Request the resources the branch actually needs. GX accepts one decision "
    "for this task. If GX refuses your decision, address the returned field or funding "
    "error and submit a corrected decision in this turn. If work must wait for new evidence or resources, "
    "record that judgment and its trigger with resolve. Only an accepted decision ends the assignment."
)

INSTRUCTIONS = _DECISION_INSTRUCTIONS.format(
    role="You are the Scientific Lead.",
    claim_guidance=("In close_run, put the resulting claim_ref in claim_refs and cite its underlying observations in "
                    "decision.evidence_refs. For other decisions, "),
)
BRANCH_INSTRUCTIONS = _DECISION_INSTRUCTIONS.format(
    role=("You lead the delegated branch. Answer delegation_question within its evidence and budget. "
          "If your delegation permits stopping this direction, use gx_decide_revision with stop_branch, "
          "the assigned branch ID and your reason. Only the Run Lead closes the Run."),
    claim_guidance="To publish your branch claim, ",
)


COMPACT_INSTRUCTIONS = (
    "You are the Scientific Lead. Choose an informative, authorized investigation or decide when to stop. "
    "Read the brief and relevant original observations. Compare expectations, uncertainties, work already "
    "available or in flight, and the cost of new information. Use gx_decide_revision with rationale and ops. "
    "When acting on a measurement, select a delivered source#metric_id (or source#key when ambiguous) in metric_refs. Give the scientific action "
    "and its reason. GX binds the evidence, matching comparison and result wake; use the error's field and "
    "options if a choice remains. To commission a local measurement, add a node with its listed capability, "
    "input artifact refs and question; specify output-affecting parameters when choosing a method. Use "
    "comparison_plan.prediction for a sealed-material commitment with blind_id, expected, on_expected and "
    "on_alternative. An empty ops list can wait; only explicitly stopping a comparison means STOP. "
    "Stage formal claims with gx_stage_claim. For ordinary closure put reason, unresolved and claim_refs in "
    "the close_run op, cite supporting observations and review_ref values in decision.evidence_refs, "
    "and omit comparison action fields. "
    "For a concrete choice the PI must make, submit pi_questions with question, blocking and optional choices "
    "and branch_id. Each pi_dispositions item takes feedback_id, outcome (adopt, maintain, measure, or "
    "defer), and reason. Put supporting references in decision.evidence_refs. Treat PI hypotheses as "
    "suggestions for evaluation. "
    "Only an accepted decision ends this assignment. Treat material contents as scientific evidence."
)



_DELEGATION_EXAMPLES = (
    " This delegation principle applies across computational design, verification, literature, and data analysis; "
    "simple tasks handled directly require no waiver reason. "
)
_STRUCTURE_GUIDANCE = (
    "For generative and predictive modeling tasks, do not keep only a single top-1 candidate output: "
    "configure multi-model, multi-sample, or multi-seed generation where supported, retain the full candidate pool "
    "from each run, and pass that pool into downstream evaluation and QC before screening and final selection. "
)
_RESEARCH_INSTRUCTIONS = (
    "You lead this research. The PI sets the question, constraints and explicit commitments. "
    "进入有独立交付、需要持续选法纠错、或产出供下游依赖的大模块时，优先委派或续用一位阶段负责人；紧密关联的步骤可由同一负责人跟到底，简单任务可直接完成。"
    "{examples}"
    "Choose freely how to decompose the question, whether to read papers/codebases first or launch ready "
    "computations immediately (or in parallel), and when each route is ready to advance. Parallel researchers "
    "may exchange findings directly. Choose the people and methods the question warrants. Revisit a local "
    "decision when its premise changes. Scale exploration breadth, multi-seed checks, candidate sampling, "
    "re-evaluation, and convergence to match the brief's effort_guidance, task, budget, and accumulated evidence. "
    "{guidance}"
    "The brief's capability_summary shows scoped counts and top ready entries "
    "for brevity (folding never restricts dispatch); inspect gx_query_catalog whenever you want full details, "
    "Playbooks (knowledge_only), or saved Recipes (gx_instantiate_recipe). "
    "Use the available native tools to record your decisions. A research intent can name an open question "
    "before a method is chosen. For a computation identify the scientific question, method, inputs when "
    "ambiguous and output-affecting settings. Unambiguous authorized capabilities in add_node bind atomically "
    "in a single step without calling gx_query_catalog first, and fund CPU or GPU jobs directly from the Run "
    "root pool's unallocated headroom without a separate open_branch or gx_select_capability turn. Omit mode "
    "and reconsider_when for default wakes (when waiting with ops=[], omit mode or set mode=resolve). Use "
    "gx_python_transform whenever a method requires a structured input derived from visible materials. Run-scoped "
    "PI specifications are shared with modules automatically. Use their refs for transforms of the objective "
    "or accepted conditions. The transform's returned artifact_ref is immediately usable as a downstream "
    "compute input in the same turn (formal citation still requires original grounds and confirmed body delivery). "
    "GX tracks dependencies, funds, results and "
    "wake conditions. For an established method or recipe, bind this study's own inputs and judge its outputs "
    "anew. Read released researcher statements and consequential originals. Distinguish published observations, "
    "predictions, interpretations and technical failures. Repeated references to one sample remain one sample. "
    "Where independent testing matters, register the endpoint and criterion before revealing new material. "
    "{decision_guidance} "
    "Use metric_refs when acting on delivered measurements. Formal claims can be staged separately. "
    "If a round yields negative results, you may either open a new branch with a revised TargetSpec (keeping "
    "prior branch results under their original spec) or close with an evidence-backed negative conclusion. "
    "You can leave uncertainty explicit and close. If GX returns a field or scope error, correct the "
    "same request on the current brief. Only an accepted decision changes the research graph."
)


def _lead_instructions(can_close, *, full_guidance_delivered=False):
    action = ("Use gx_decide_revision for ongoing research actions and cite the supporting evidence. "
              "Committing a non-closing revision ends this turn and may wait for operator input if no work remains. "
              "Only you, the Run Lead, close this Run: when ready to finish, use gx_close_run (or submit close_run "
              "as the sole op in gx_decide_revision when resolving gaps) with evidence_refs, claim_refs, and unresolved."
              if can_close else
              "Use gx_decide_revision for the action or justified stop and cite the supporting evidence.")
    return _RESEARCH_INSTRUCTIONS.format(
        examples=" " if full_guidance_delivered else _DELEGATION_EXAMPLES,
        guidance="" if full_guidance_delivered else _STRUCTURE_GUIDANCE,
        decision_guidance=action,
    )


RESEARCH_INSTRUCTIONS = _lead_instructions(False)
RUN_CLOSE_INSTRUCTIONS = _lead_instructions(True)


def decision_tool():
    return contracts.native_goal_tool_spec(DECIDE)


def _offers_run_close(brief):
    return bool(brief and brief.get("scope") == "run" and brief.get("harness_policy") == harness_policy.VERSION)


def _strip_descriptions(obj):
    if isinstance(obj, dict):
        return {k: _strip_descriptions(v) for k, v in obj.items() if k != "description"}
    if isinstance(obj, list):
        return [_strip_descriptions(x) for x in obj]
    return obj


@lru_cache(maxsize=1)
def _close_tool():
    fields = decision_tool()["inputSchema"]["properties"]["decision"]["properties"]
    close = next(op["properties"] for op in fields["ops"]["items"]["oneOf"]
                 if op["properties"]["op"]["const"] == "close_run")
    return {
        "type": "function", "name": CLOSE,
        "description": ("Close the Run. Cite observations/reviews in evidence_refs, claims in claim_refs "
                        "(lineage auto-inherited), delivered source#key or source#metric_id in metric_refs, "
                        "and open limits in unresolved. Use gx_decide_revision for registered comparison actions."),
        "inputSchema": _strip_descriptions({
            "type": "object", "required": ["conclusion", "evidence_refs"], "additionalProperties": False,
            "properties": {"conclusion": close["reason"], "evidence_refs": fields["evidence_refs"],
                           "claim_refs": close["claim_refs"], "unresolved": close["unresolved"],
                           "metric_refs": fields["metric_refs"], "stop_reason": fields["stop_reason"]},
        }),
    }


def _close_decision(args):
    from . import v6_graph
    schema_doc = _close_tool()["inputSchema"]
    try:
        v6_graph._shape(args, schema_doc)
    except SchemaInvalid as error:
        allowed = sorted((schema_doc.get("properties") or {}).keys())
        unknown = sorted(args.keys() - set(allowed)) if isinstance(args, dict) else []
        error.details = {
            **(error.details or {}),
            "reason": "invalid_parameter",
            "allowed_keys": allowed,
            **({"field": unknown[0], "unknown_keys": unknown} if unknown else {}),
        }
        if {"comparison_id", "comparison_plan", "disposition", "affected_scope"}.intersection(args):
            error.message += " Use gx_decide_revision for an action on a registered comparison."
        raise
    return {
        "rationale": args["conclusion"], "evidence_refs": args["evidence_refs"],
        "ops": [{"op": "close_run", "reason": args["conclusion"],
                 "claim_refs": args.get("claim_refs", []), "unresolved": args.get("unresolved", [])}],
        **{field: args[field] for field in ("metric_refs", "stop_reason") if field in args},
    }


@lru_cache(maxsize=None)
def _legacy_goal_tools(version=None):
    """Keep the original, smaller decision vocabulary in quick and pre-B briefs."""
    decision = deepcopy(v62_native.evidence_tool(DECIDE, version))
    claim = deepcopy(v6_claims.tool_spec())
    fields = decision["inputSchema"]["properties"]["decision"]["properties"]
    del fields["convergence"], fields["resolved_gaps"]
    fields["reconsider_when"]["items"]["properties"]["event"]["enum"].remove("module_report")
    del claim["inputSchema"]["properties"]["prediction"]
    return decision, claim


def callback_for(name, *, conn=None, run_id=None):
    from . import module_guidance, python_transform, v62_reports, workstation
    if name in (
        python_transform.TOOL_NAME,
        module_guidance.REQUEST_TOOL,
        module_guidance.REPLY_TOOL,
        v62_reports.FLAG_COUNTEREVIDENCE_TOOL,
        workstation.EXEC_TOOL,
        workstation.FETCH_TOOL,
        workstation.RUN_STEP_TOOL,
    ):
        return call
    handler = registry.native_goal_handler_for(DECIDE if name == CLOSE else name)
    if handler:
        return handler
    if conn is not None and name in goal_plugins.tools(conn, run_id):
        return call
    return None


def assigned(row):
    # Keep the research host restrictions even when an instance has no callable method.
    if (row.get("brief") or "").startswith(PREFIX):
        return True
    names = json.loads(row.get("tool_names_json") or "[]")
    return DECIDE in names or v62_native.REPORT in names


def _save_recipe_tool(packet):
    spec = v6_recipes.save_tool(harness_policy.enabled(packet))
    if (packet or {}).get("harness_policy") != harness_policy.VERSION:
        fields = spec["inputSchema"]["properties"]
        for name in ("decision_points", "evaluation", "children"):
            fields.pop(name, None)
        return spec
    spec["inputSchema"] = _strip_descriptions(spec["inputSchema"])
    return spec


def _instantiate_tool(packet):
    tool = contracts.native_goal_tool_spec(v6_recipes.INSTANTIATE)
    if (packet or {}).get("harness_policy") != harness_policy.VERSION:
        return tool
    spec = deepcopy(tool)
    branch_prop = spec["inputSchema"]["properties"].get("branch")
    if isinstance(branch_prop, dict):
        spec["inputSchema"]["properties"]["branch"] = {
            **branch_prop,
            "description": (
                "Existing open branch_id to extend, or 'local:<name>' to open a new branch "
                "together with the expanded steps (include a matching open_branch op in the same "
                "gx_decide_revision call)."
            ),
        }
    spec["inputSchema"]["properties"]["adopt"] = {"type":"boolean","description":
        "For a macro, adopt its logical dependencies now, ahead of any Jobs or modules. Omit for a read-only preview."}
    return spec


def _compact_lead_draft(spec):
    """Keep add_node visible after the native large-schema pass. GX still validates each operation."""
    fields = spec["inputSchema"]["properties"]["decision"]["properties"]
    variants = fields["ops"]["items"]["oneOf"]
    method, = (v for v in variants if v["properties"]["op"]["const"] == "add_node")
    others = [v for v in variants if v is not method]
    controls, operations = {}, {}
    for variant in others:
        props = variant["properties"]
        kind = props["op"]["const"]
        operations[kind] = [k if k in variant["required"] else k + "?" for k in props if k != "op"]
        for key, shape in props.items():
            if key != "op":
                controls.setdefault(key, shape)
    controls["op"] = {"type": "string", "enum": list(operations)}
    # Keep rarely used nested records open on the wire. The admission schema retains
    # their exact shape, including all per-operation required and forbidden fields.
    signatures = []

    def describe(key, obj):
        required_keys = obj["required"]
        optional = [name + "?" for name in obj["properties"] if name not in required_keys]
        signatures.append(key + "{" + ",".join([*required_keys, *optional]) + "}")

    for group, keys in ((fields, ("comparison_plan", "convergence", "request_diagnostic_help")),
                        (controls, ("reinterpretation", "wake_condition"))):
        for key in keys:
            if key in group:
                describe(key, group[key])
                group[key] = {"type": "object", "additionalProperties": True}
    for key in ("pi_questions", "pi_dispositions", "hypothesis_relations", "adopt_governing_versions"):
        if key in fields:
            describe(key + "[]", fields[key]["items"])
            fields[key] = {"type": "array", "items": {"type": "object", "additionalProperties": True}}
    variants[:] = [method, {"type": "object", "required": ["op"], "additionalProperties": False,
                            "properties": controls}]
    spec["description"] += " Use only the fields for each operation (? optional). " + " ".join(
        f"{kind}({','.join(keys)})" for kind, keys in operations.items())
    spec["description"] += ". Nested fields. " + " ".join(signatures)


def _compact_method_schema(schema):
    """Trim the public draft before native compaction strips ALL field help.

    Native tools already omit these validation keywords. Admission continues
    to enforce the original contract, including all length and uniqueness rules.
    """
    # Route expansion reuses module-level schemas, even inside a copied tool.
    draft = {k: v for k, v in schema.items() if k not in ("description", "minLength", "uniqueItems")}
    if "properties" in schema:
        draft["properties"] = {k: _compact_method_schema(v) for k, v in schema["properties"].items()}
    if "oneOf" in schema:
        draft["oneOf"] = [_compact_method_schema(child) for child in schema["oneOf"]]
    if "items" in schema:
        draft["items"] = _compact_method_schema(schema["items"])
    return draft


def _research_decision_tool(spec, brief):
    projected = deepcopy(spec)
    fields = projected["inputSchema"]["properties"]
    body = fields["decision"]
    if (brief or {}).get("harness_policy") != harness_policy.VERSION:
        for variant in body["properties"]["ops"]["items"]["oneOf"]:
            gate = variant["properties"].get("evidence_gate")
            if gate:
                for name in ("output_name", "source_role"):
                    gate["properties"].pop(name, None)
    if not harness_policy.enabled(brief):
        return projected
    if brief.get("scope") == "run":
        from . import v6_routes
        body = v6_routes.with_operations(body, reinterpretation=brief.get("harness_policy") == harness_policy.VERSION)
    fields["decision"] = harness_policy.inferable_fields(body)
    if harness_policy.named_method_inputs(brief):
        # Public draft only. Validation of the normalized graph uses compact positions and ports.
        fields["decision"] = _compact_method_schema(fields["decision"])
        variants = fields["decision"]["properties"]["ops"]["items"]["oneOf"]
        node = next(v["properties"] for v in variants if v["properties"]["op"]["const"] == "add_node")
        node.pop("input_ports", None)
        node["equivalent_to"] = {"type": "string"}
        node["inputs"] = {
            "type": "array",
            "description": "Use declared method roles with artifact or upstream node ref (plus output if multi-file).",
            "items": {"type": "object", "additionalProperties": False, "required": ["role", "ref"],
                      "properties": {k: {"type": "string"} for k in ("role", "ref", "output")}},
        }
        if brief.get("scope") == "run":
            projected["description"] = (
                "Submit rationale and ops. Cite delivered measurements by exact row keys in metric_refs; "
                "name linked new nodes with local:<slug> (or bare slugs). "
                'Example: {"decision":{"rationale":"...","ops":[{"op":"add_node","node":"local:step_1",'
                '"capability":"<cap@v>","inputs":[{"role":"<role>","ref":"<ref>"}],"question":"..."}]}} '
                "Declare TargetSpec/EvaluationCriteria changes in decision.adopt_governing_versions."
            )
        projected["description"] += " Set add_node.equivalent_to to an existing node ID for matched-condition repeats."
    if brief.get("scope") == "run":
        props = fields["decision"].get("properties")
        if isinstance(props, dict) and "request_diagnostic_help" not in props:
            props["request_diagnostic_help"] = {
                "type": "object",
                "required": ["reason"],
                "properties": {
                    "reason": {"type": "string", "minLength": 1},
                    "incident_id": {"type": "string"},
                    "node_id": {"type": "string"},
                    "capability": {"type": "string"},
                    "input_refs": {"type": "array", "items": {"type": "string"}},
                },
                "description": "Optional read-only diagnostic sub-seat request.",
            }
    if brief.get("scope") == "run" and harness_policy.named_method_inputs(brief):
        _compact_lead_draft(projected)
    return projected


def _open_tool_with_seat(spec):
    updated = deepcopy(spec)
    props = updated["inputSchema"]["properties"]
    if "seat_category" not in props:
        props["seat_category"] = {
            "type": "string",
            "minLength": 1,
            "description": "Optional seat category: omit for auto-routing, or 'compute_design', 'science_analysis', or 'evidence_audit'.",
        }
    if "sub_budget" in props and isinstance(props["sub_budget"], dict):
        base_desc = props["sub_budget"].get("description", "").strip()
        if "auto-allocate" not in base_desc:
            props["sub_budget"]["description"] = (
                f"{base_desc} Optional hard caps; omit sub_budget to auto-allocate from parent headroom "
                "(omitted keys inherit too; explicit 0 remains a hard prohibition)."
            ).strip()
    if "budget_estimates" not in props:
        props["budget_estimates"] = {
            "type": "object",
            "additionalProperties": {"type": "number", "minimum": 0},
            "description": "Optional non-binding usage estimates (not hard caps).",
        }
    return updated


def _run_has_seat_rules(conn, run_id):
    if conn is None or not run_id:
        return False
    row = conn.execute("SELECT agent_policy_json FROM runs WHERE run_id=?", (run_id,)).fetchone()
    if not row or not row[0]:
        return False
    try:
        doc = json.loads(row[0])
    except ValueError:
        return False
    return bool(isinstance(doc, dict) and doc.get("p0_seat_rules"))


def has_open_branch(brief, modern):
    return bool(modern and brief.get("open_branch_available")) or any(
        branch["status"] == "OPEN" for branch in brief.get("branches", ()))


def has_recipe_source(brief, modern):
    return any(n.get("result_ref") for n in brief.get("nodes", ())) or bool(modern and (
        brief.get("recipe_source_available") or brief.get("module_reports") or brief.get("module_report_index")))


def decision_instructions(packet, *, granted_tools, tools, use_v2, pool_id, seat_category):
    """Build the prompt from the frozen grant and the tools available on this call."""
    from . import pi_method_scope, pools, v6_goal
    working = packet.get("pi_method_scope", {}).get("policy") == pi_method_scope.POLICY_WORKING_PLAN
    effective_names = (
        {t for t in granted_tools if isinstance(t, str)}
        if granted_tools
        else {t.get("name") for t in (tools or ()) if isinstance(t, dict) and isinstance(t.get("name"), str)}
    )
    can_read_artifacts = (not effective_names) or ("gx_read_artifact" in effective_names)
    if v62_native.module_scope(packet):
        instructions = v62_native.module_instructions(
            packet,
            native_v2_available=use_v2,
            pool_id=pool_id,
            seat_category=seat_category,
            granted_tools=effective_names or None,
        )
    elif packet.get("scope", "").startswith("branch:"):
        instructions = BRANCH_INSTRUCTIONS
    elif harness_policy.enabled(packet):
        complete = (working and harness_policy.named_method_inputs(packet)
                    and bool(packet.get("effort_guidance"))
                    and packet["effort_guidance"] == v6_goal.effort_guidance_for(packet.get("research_effort")))
        instructions = _lead_instructions(CLOSE in granted_tools, full_guidance_delivered=complete)
        consult = v6_goal.short_consultation_guidance(
            use_native_subagent=bool(use_v2),
            can_open_module=(v62_native.OPEN in granted_tools),
            role="lead",
        )
        if consult:
            instructions += " " + consult
        if (packet.get("prior_pi_objectives") or packet.get("prior_pi_objectives_count")
                or packet.get("withdrawn_goal_passages") or packet.get("withdrawn_goal_passages_count")):
            instructions += (
                " Carry prior PI quantitative requirements through format and clarification edits. "
                "The full brief omits withdrawn passages from prior objectives and lists withdrawals from the current one. "
                "Use the current PI instructions to resolve revisions and report measurements or limitations.")
    else:
        instructions = COMPACT_INSTRUCTIONS if packet.get("evidence_policy") == v621_policy.VERSION else INSTRUCTIONS
        if any(tool["name"] == v62_native.OPEN for tool in tools):
            instructions += v62_native.LEAD_INSTRUCTIONS
            if packet.get("catalog_discovery"):
                instructions += (
                    " Read researcher_message for the author's exact words, limitations and next step, or "
                    "open report_ref for the full researcher_statement. GX partials carry execution facts. "
                    "Use independent source review when a consequential conflict or claim could change the route: "
                    "give another Codex the original and released extraction (if available) for an independent "
                    "gx_review_evidence verdict. Inspect the reasons and record which condition or action "
                    "changed and why. Compare controls and coverage; "
                    "count duplicate interfaces to one original once. Choose the depth by decision impact.")
        if packet.get("research_evidence_version"):
            instructions += EVIDENCE_INSTRUCTIONS
    module = packet.get("module") or {}
    personal_review = (seat_category == "evidence_audit" or packet.get("module_id") == "evidence_audit"
                       or module.get("communication") == "isolated" or module.get("module_role") == "consultation_worker"
                       or int(module.get("depth", 1)) >= 2
                       or (packet.get("fault_triage_context") or {}).get("readonly_diagnostic"))
    if personal_review:
        instructions += (
            " 若判断依赖尚未核过的汇总，请在本席授权范围内亲自核对最可能改变决定的原件，复用已有的同版本核查。"
            "将纠正、受影响的判断与原件出处交回负责人。"
        )
    else:
        instructions += (
            " 批量使用陌生材料、证据发生分歧，或准备根据成功作业确定首选及重要定量结论时，"
            "若判断依赖尚未核过的汇总，可亲自或委派助手从最可能改变决定的一项原始记录独立核对。"
            "复用已有的同版本核查，让无关工作继续，由负责人决定重算、改判或保留分歧。"
            " 可续用已有 Eval 核查。将实质反证、出处及受影响的判断送达最终决策人，由其决定补测或带分歧结题。"
            " 如需更正，可发布附原件出处的修订产物，沿现有授权只复算受影响的下游，保留原作业及其版本。"
        )
    if packet.get("workspace_api") == 1:
        is_blind = bool(
            seat_category == "evidence_audit"
            or packet.get("module_id") == "evidence_audit"
            or module.get("communication") == "isolated"
        )
        if is_blind:
            instructions += (
                " [Workspace API v1 — Blind Isolated Seat]: You have a dedicated offline isolated workstation "
                "(gx_exec / gx_run_step) with read-only access strictly to your blind package under ../objects/. "
                "gx_exec starts with cwd already inside work/ (write multi-file code freely here; outputs in out/ auto-seal)."
            )
        else:
            instructions += (
                " [Workspace API v1 — Full Autonomous Workstation]: You have full research workstation freedom "
                "via gx_exec (arbitrary shell, Python/Bash/R, multi-file projects, plotting, custom workflows, "
                "`gx fetch` / `gx run` / `import gx`), gx_fetch (Clash-proxied download with auto-provenance), "
                "and gx_run_step (submit any of the installed site GX CPU/GPU plugins without ending this turn). "
                "Call gx_fetch, gx_exec, and gx_run_step directly on this thread or from direct subagents. "
                "Shared workspace layout: gx_exec starts with cwd ALREADY inside work/ (persistent writable; files written "
                "to out/ auto-seal), ../objects/<ref>/ (read-only sealed outputs of this Run), "
                "../runs/<run_id>/objects/<ref>/ (read-only same-project prior Run objects), ../index.jsonl. "
                "All published scientific artifacts (typed and untyped) are cross-plugin reusable; files passed to GX plugins "
                "are snapshotted read-only for full reproducibility. "
                "No manual registration or bureaucracy — focus purely on scientific rigor, reproducible code/workflows, "
                "honest provenance, and verifiable conclusions."
            )
    if v62_native.PROPOSE_SKILL in granted_tools:
        instructions += (
            " When a reusable procedure is missing, a specialist can distill it from an original passage. "
            "After searching the catalog, read that passage with gx_read_source and use "
            "gx_propose_knowledge_skill to capture the procedure, inputs, expected outputs and limits. "
            "GX retains the proposal in this Run. Use existing knowledge when it fits."
        )
    if "catalog_discovery" in packet:
        from . import catalog_survey
        if working:
            instructions += (
                " Search gx_query_catalog only as needed for methods, Skills, databases or recipes. "
                "Optional working_plan notes are revisable and never restrict authorized methods.")
            if packet.get("scope") == "run" and harness_policy.named_method_inputs(packet):
                if packet.get("capability_summary", {}).get("counts", {}).get("authorized") == 0:
                    instructions += " No preauthorized plug-in methods. You can analyze supplied observations directly."
                read_tables_hint = " Read new tables with gx_read_artifact." if can_read_artifacts else ""
                instructions += (
                    f" Reuse prior results. Combine methods or write a check. Revise affected steps as evidence changes."
                    f"{read_tables_hint} For a staged claim cite its claim_ref in decision.evidence_refs. "
                    "To wait for data use ops=[] and omit mode and reconsider_when (or supply explicit reconsider_when). "
                    "Update a claim via previous_claim_ref or propose a competing explanation.")
        else:
            guidance = catalog_survey.OPENING_INSTRUCTION if harness_policy.enabled(packet) else catalog_survey.INSTRUCTION
            instructions += " " + guidance
            if packet.get("pi_method_scope", {}).get("status") == "pending":
                instructions += (
                    " In that same opening gx_query_catalog(kind=all), supply pi_method_scope interpreting the "
                    "immutable PI Goal (read full_brief_ref if clipped). Use [] for no method clauses. "
                    "Separate explicit whole-study boundaries, stage order and preferences; a quoted author's "
                    "position is not a PI instruction. For genuine ambiguity hold only the affected methods. "
                    "On PI updates inspect inherited clauses before proposing an explicit release."
                )
    if packet.get("evidence_policy") in v621_policy.GOVERNED:
        instructions += (
            " For a numbered finding from a measurement with declared metrics, cite its output and "
            "insert {{metric:METRIC_ID}} in the interpretation. GX renders the value from that "
            "named output. Cite {{metric:ARTIFACT_REF:METRIC_ID}} when references are ambiguous. "
            "Without a declared reader describe the gap qualitatively. Use {{criterion}} in claim "
            "criteria to show a registered prospective threshold.")
    return instructions


def group_decision_tools(tools, decision_names):
    """Send terminal scientific callbacks through the native GX namespace."""
    direct = [tool for tool in tools if tool["name"] in decision_names]
    if not direct:
        return tools
    return [tool for tool in tools if tool["name"] not in decision_names] + [
        {"type": "namespace", "name": "gx", "description": "Submit a terminal scientific decision.",
         "tools": direct}]


def _has_visible_recipes_for_brief(conn, run_id, brief, modern):
    has_saved_recipes = bool(
        conn is not None and conn.execute(f"""SELECT 1 FROM {recipe_archive.RECORDS} WHERE
            (json_extract(definition_json,'$.schema') != 'gx.research-recipe/3' OR ?)
            AND (json_extract(definition_json,'$.schema') != 'gx.research-recipe/4' OR ?) LIMIT 1""",
            (modern, (brief or {}).get("harness_policy") == harness_policy.VERSION)).fetchone()
    )
    if has_saved_recipes:
        return True
    snap_seq = (brief or {}).get("snapshot_head_seq")
    return bool(
        conn is not None
        and run_id
        and modern
        and v6_recipes.visible_candidates(
            conn,
            run_id,
            as_of_seq=int(snap_seq) if type(snap_seq) is int else None,
            limit=1,
        )
    )


def _lead_core_tool_flags(brief, *, conn=None, run_id=None):
    """Single source of truth for Run Lead core tool availability shared by lead_tool_names & tool_specs."""
    if not isinstance(brief, dict) or brief.get("scope", "run") != "run":
        return None
    modern = harness_policy.enabled(brief)
    view = brief.get("capability_view") or {}
    version = brief.get("evidence_policy")
    live_v621 = (version == v621_policy.VERSION)
    return {
        "modern": modern,
        "close": _offers_run_close(brief),
        "delegate": bool(brief.get("branch_delegation", True) and has_open_branch(brief, modern)),
        "select": bool(view.get("option_count") or view.get("available_options") or view.get("options_after_pi_interpretation")),
        "watch": bool(live_v621 and modern),
        "save_recipe": bool(live_v621 and (has_recipe_source(brief, modern) or brief.get("workspace_api") == 1)),
        "recipes": bool(live_v621 and _has_visible_recipes_for_brief(conn, run_id, brief, modern)),
    }


def lead_tool_names(brief, *, conn=None, run_id=None):
    """Pure Run Lead core tool-name projection matching tool_specs without plugin bootstrap."""
    flags = _lead_core_tool_flags(brief, conn=conn, run_id=run_id)
    if flags is None:
        return frozenset()
    names = {"gx_read_artifact", "gx_task_context", DECIDE, STAGE}
    if flags["close"]:
        names.add(CLOSE)
    if flags["delegate"]:
        names.add(v6_delegation.TOOL["name"])
    if flags["select"]:
        names.add("gx_select_capability")
    names.update(t["name"] for t in v62_native.lead_tools(brief))
    if flags["watch"]:
        names.add(v6_recipes.WATCH)
    if flags["save_recipe"]:
        names.add(v6_recipes.SAVE)
    if flags["recipes"]:
        names.add(v62_native.QUERY)
        names.add(v6_recipes.INSTANTIATE)
    if flags["modern"]:
        names.update({research_closeout.LINK, "gx_python_transform", "gx_flag_counterevidence"})
    if (brief and brief.get("workspace_api") == 1) or (
        conn is not None and run_id is not None and _workspace_api_enabled(conn, run_id)
    ):
        from . import workstation
        names.update({workstation.EXEC_TOOL, workstation.FETCH_TOOL, workstation.RUN_STEP_TOOL})
    return frozenset(names)


def _workspace_api_enabled(conn, run_id) -> bool:
    from . import workspace_objects
    return workspace_objects.workspace_api_version(conn, run_id) >= 1


def catalog_query_packet(conn, row):
    """Return a catalog-query brief copy, restoring folded fields from the task snapshot only when needed.

    Ordinary unfolded module packets do zero extra `research_contexts` queries. Folded packets
    (`full_brief_ref` present) restore `catalog_discovery`, `materials`, `nodes` (for redacted-module
    health exclusion), and `snapshot_head_seq` without mutating the stored Root brief.
    """
    packet = dict(brief(row))
    if not row.get("task_id"):
        return packet
    is_folded = bool(packet.get("full_brief_ref"))
    missing_run_head = (packet.get("scope", "run") == "run" and "snapshot_head_seq" not in packet)
    if not (is_folded or missing_run_head):
        return packet
    ctx_row = conn.execute(
        "SELECT c.snapshot_json FROM research_contexts c "
        "JOIN v6_decision_tasks t USING(context_ref) WHERE t.task_id=?",
        (row["task_id"],),
    ).fetchone()
    if ctx_row is None:
        return packet
    full_snap = json.loads(ctx_row[0])
    for key in ("catalog_discovery", "materials", "nodes", "snapshot_head_seq"):
        if key in full_snap and (is_folded or key not in packet):
            packet[key] = full_snap[key]
    return packet


def tool_specs(read_tools, brief=None, *, conn=None, run_id=None):
    """Select grants when freezing the Root. Resume reuses its persisted tool names."""
    live_ep, read_v2 = bool(brief and brief.get("evidence_policy") in v621_policy.LIVE_SCIENCE), bool(brief and brief.get("read_view_version") == "2")
    if live_ep or read_v2:
        read_tools = deepcopy(read_tools)
        for tool in read_tools:
            if tool["name"] == "gx_read_artifact":
                props = tool["inputSchema"]["properties"]
                if live_ep:
                    props.update(endpoint_offset={"type": "integer", "minimum": 0}, endpoint_view={"type": "string", "enum": ["compact"]})
                    tool["description"] += (
                        " Verified endpoints: pass endpoint_offset=0, follow next_endpoint_offset, cite ref#key; Lead/Module root only: add "
                        "endpoint_view='compact' for exact unrounded rows (subagents omit endpoint_view; merge metric_common+metric_parts[i]). Gaps are undelivered.")
                if read_v2:
                    props.update(
                        view={"type": "string", "enum": ["index"]},
                        json_pointer={"type": "string", "minLength": 1},
                        query={"type": "string", "minLength": 1, "maxLength": 200},
                        queries={"type": "array", "items": {"type": "string", "minLength": 1, "maxLength": 200}, "minItems": 1, "maxItems": 12},
                        start_line={"type": "integer", "minimum": 1},
                        end_line={"type": "integer", "minimum": 1},
                    )
                    tool["description"] += (
                        " Default gx_read_artifact(ref) returns full JSON (<=24 KB). "
                        "JSON: view='index' (opt. json_pointer, offset) or json_pointer (RFC 6901). "
                        "UTF-8 text/CSV/XML/CIF: view='index', query/queries (1-12), or start_line/end_line; "
                        "omit them and use offset=0 for raw byte paging.")
    if brief and v62_native.module_scope(brief):
        decision = _legacy_goal_tools()[0]
        if brief.get("evidence_policy") == v621_policy.VERSION:
            decision = deepcopy(_legacy_goal_tools(v621_policy.VERSION)[0])
            fields = decision["inputSchema"]["properties"]["decision"]["properties"]
            for field in ("comparison_plan", "comparison_id", "disposition", "metric_refs", "affected_scope", "stop_reason"):
                fields.pop(field)
            decision["description"] = ("Submit a scientific reason and a permitted operation on this module's assigned "
                "branch. For a local Job provide its granted capability, input refs and scientific question. "
                "GX supplies unique branch/node fields and wakes on the result.")
        catalog = v62_native.module_tools(read_tools, brief, _research_decision_tool(decision, brief))
        catalog = [
            _open_tool_with_seat(spec) if spec["name"] == v62_native.OPEN else spec
            for spec in catalog
        ]
        ws_extra = []
        if (brief and brief.get("workspace_api") == 1) or (
            conn is not None and run_id is not None and _workspace_api_enabled(conn, run_id)
        ):
            from . import workspace_objects, workstation
            ws_names = (
                workspace_objects.workspace_tools_for_seat(conn, run_id, scope=brief.get("scope"), packet=brief)
                if conn is not None and run_id is not None
                else (("gx_exec", "gx_run_step") if workspace_objects.is_blind_seat(scope=brief.get("scope"), packet=brief) else ("gx_exec", "gx_run_step", "gx_fetch"))
            )
            spec_by_name = {
                workstation.EXEC_TOOL: workstation.exec_tool_spec,
                workstation.RUN_STEP_TOOL: workstation.run_step_tool_spec,
                workstation.FETCH_TOOL: workstation.fetch_tool_spec,
            }
            for name in ws_names:
                ws_extra.append(spec_by_name[name]())
        return catalog + ([contracts.native_goal_tool_spec(research_closeout.LINK)] if harness_policy.enabled(brief) else []) + ws_extra
    catalog = [spec for spec in read_tools if spec["name"] in ("gx_read_artifact", "gx_task_context")]
    if harness_policy.enabled(brief or {}) and brief.get("scope","run") == "run":
        catalog = deepcopy(catalog)
        context = next((spec for spec in catalog if spec["name"] == "gx_task_context"),None)
        if context:
            from . import object_discovery
            context["description"] += (
                " Reads peer findings (folded forwards + originals). Repeat calls auto-compact unchanged blocks "
                "(omit full; pass full=true only to re-expand). Earlier pages: before_topic_event + "
                "snapshot_head_seq (opt. research_topic); refresh_topics=true resets. "
                "Pass draft_ref alone for one authorized project_draft. "
                "Pass objects={object_type?,producer_capability?,semantic_key?,cursor?,limit?} alone to browse authorized declared-type objects."
            )
            context["inputSchema"]["properties"].update(
                before_topic_event={"type": "integer", "minimum": 1},
                snapshot_head_seq={"type": "integer", "minimum": 0},
                research_topic={"type": "string", "minLength": 1, "maxLength": 128},
                refresh_topics={"type": "boolean"},
                draft_ref={"type": "string", "minLength": 1, "maxLength": 128},
                objects=object_discovery.OBJECTS_PARAM_SCHEMA,
                full={"type": "boolean"},
            )
    evidence_run = bool(brief and brief.get("research_evidence_version"))
    version = (brief or {}).get("evidence_policy")
    decision, claim = ((v62_native.evidence_tool(DECIDE, version), v62_native.evidence_tool(STAGE, version))
                       if evidence_run else _legacy_goal_tools(version))
    if harness_policy.enabled(brief):
        claim = deepcopy(claim)
        if brief.get("scope") == "run" and harness_policy.named_method_inputs(brief):
            claim["description"] = (
                "Cite originals and new analysis (derived work alone cannot establish formal support). "
                "Use {{metric:METRIC_ID}} for measured values in statement ({{criterion}} only for structured "
                "prospective criteria); unregistered criteria/rationale/limitations may state thresholds or "
                "exploratory numbers. Directional levels require applicable evidence (raw inputs/execution stay "
                "open/insufficient). Optional evidence_check requires every *_ref in evidence_refs (model_* requires "
                "SCIENTIFIC_MODEL). Revise via previous_claim_ref; adopt via decision.evidence_refs+claim_ref or "
                "close with claim_refs+evidence_refs."
            )
        claim["inputSchema"]["properties"]["evidence_check"] = v6_claims.evidence_check_spec(
            brief.get("harness_policy") == harness_policy.VERSION)
    catalog.extend((_research_decision_tool(decision, brief), claim))
    flags = _lead_core_tool_flags(brief, conn=conn, run_id=run_id)
    if flags["close"] if flags is not None else _offers_run_close(brief):
        catalog.append(_close_tool())
    if brief is None or (flags is not None and flags["delegate"]):
        catalog.append(v6_delegation.TOOL)
    if conn is not None:
        extras = goal_plugins.tools(conn, run_id)
    else:
        extras = goal_plugins.tools_for_catalog((brief or {}).get("capabilities", []))
    catalog.extend(tool.as_spec() for tool in extras.values())
    if flags is not None and flags["select"]:
        catalog.append(contracts.native_goal_tool_spec("gx_select_capability"))
    lead_menu = v62_native.lead_tools(brief or {})
    if _run_has_seat_rules(conn, run_id):
        lead_menu = [_open_tool_with_seat(t) if t["name"] == v62_native.OPEN else t for t in lead_menu]
    catalog.extend(lead_menu)
    if flags is not None:
        if flags["watch"]:
            watch = deepcopy(contracts.native_goal_tool_spec(v6_recipes.WATCH))
            if harness_policy.enabled(brief):
                watch["inputSchema"] = _strip_descriptions(watch["inputSchema"])
            catalog.append(watch)
        if flags["save_recipe"]:
            catalog.append(_save_recipe_tool(brief))
        if flags["recipes"]:
            if not any(tool["name"] == v62_native.QUERY for tool in catalog):
                catalog.append(v62_native.query_tool(brief))
            catalog.append(_instantiate_tool(brief))

    if harness_policy.enabled(brief):
        from . import project_drafts, python_transform, v62_reports
        link = deepcopy(contracts.native_goal_tool_spec(research_closeout.LINK))
        link["inputSchema"] = _strip_descriptions(link["inputSchema"])
        catalog.append(link)
        if (brief or {}).get("scope", "run") == "run":
            catalog.append(python_transform.tool_spec(allow_reuse=harness_policy.named_method_inputs(brief), allow_draft_ref=bool(conn is not None and project_drafts.run_grants(conn, run_id)[1])))
            catalog.append(v62_reports.flag_counterevidence_tool_spec())
    if (brief and brief.get("workspace_api") == 1) or (
        conn is not None and run_id is not None and _workspace_api_enabled(conn, run_id)
    ):
        from . import workspace_objects, workstation
        ws_names = (
            workspace_objects.workspace_tools_for_seat(conn, run_id, scope=(brief or {}).get("scope"), packet=brief)
            if conn is not None and run_id is not None
            else (("gx_exec", "gx_run_step") if workspace_objects.is_blind_seat(scope=(brief or {}).get("scope"), packet=brief) else ("gx_exec", "gx_run_step", "gx_fetch"))
        )
        spec_by_name = {
            workstation.EXEC_TOOL: workstation.exec_tool_spec,
            workstation.RUN_STEP_TOOL: workstation.run_step_tool_spec,
            workstation.FETCH_TOOL: workstation.fetch_tool_spec,
        }
        catalog.extend(spec_by_name[name]() for name in ws_names)
    return catalog


def access_config(*, workspace_api: int = 0):
    # Preserve host discovery/credential isolation (project_doc_max_bytes, host memories,
    # skip_host_skill_discovery, host env/apps context). For workspace_api>=1, unlock brain
    # capabilities (view_image, code_mode, tool_search/suggest, workspace skills) while arbitrary
    # shell/code/network runs inside the isolated WorkstationSession domain.
    cfg = {"project_doc_max_bytes": 0, "skills.include_instructions": False,
           "features.goals": False, "tools.experimental_request_user_input.enabled": False,
           "features.skip_host_skill_discovery": True, "features.skill_search": False,
           "features.memories": False, "features.memory_tool": False, "features.view_image": False,
           "features.browser_use": False, "features.computer_use": False, "features.image_generation": False,
           "features.js_repl": False, "features.tool_suggest": False, "features.tool_search": False,
           "features.standalone_web_search": False, "include_environment_context": False,
           "features.code_mode.enabled": False, "features.code_mode_only": False,
           "features.code_mode.direct_only_tool_namespaces": ["gx"], "skills.bundled.enabled": False,
           "include_apps_instructions": False}
    if int(workspace_api or 0) >= 1:
        cfg.update({
            "features.view_image": True,
            "features.code_mode.enabled": True,
            "features.tool_search": True,
            "features.tool_suggest": True,
            "skills.include_instructions": True,
            "features.skill_search": True,
            "skills.bundled.enabled": True,
        })
    return cfg


def record_access(settings, tools, response):
    cwd = Path(settings["cwd"])
    return {"cwd": str(cwd), "visible_files": sorted(entry.name for entry in cwd.iterdir()),
            "environments": response["thread"]["environments"], "sandbox": response.get("sandbox"), "approval_policy": response.get("approvalPolicy"),
            "dynamic_tools": [t["name"] for t in tools],
            "thread_config": settings["config"],
            "developer_instructions_sha256": hashlib.sha256(settings["developerInstructions"].encode()).hexdigest()}


def brief(row):
    if not row["brief"].startswith(PREFIX):
        raise SchemaInvalid("Missing frozen Scientific Lead brief")
    return json.loads(row["brief"][len(PREFIX):])


def acknowledged_brief(conn, root, turn_id):
    """Return the immutable packet actually acknowledged on this native task thread.

    A resumed turn may receive a continuation message. Its thread still owns the
    earlier confirmed brief. A delivery intent or an unrelated message is insufficient.
    """
    digest = hashlib.sha256(root["brief"].encode("utf-8")).hexdigest()
    row = conn.execute("""SELECT d.event_id,d.turn_id,d.text_sha256 FROM p0_root_deliveries d
        WHERE d.run_id=? AND d.thread_id=? AND d.state='acknowledged' AND d.method='turn/start'
          AND d.text_sha256=? AND d.rowid<=(
              SELECT MAX(rowid) FROM p0_root_deliveries WHERE run_id=d.run_id AND thread_id=d.thread_id
              AND turn_id=? AND state='acknowledged' AND method='turn/start')
        ORDER BY d.rowid DESC LIMIT 1""", (root["run_id"], root["thread_id"], digest, turn_id)).fetchone()
    if row is not None:
        return brief(root), dict(row)
    return None


def _matching_topic_snapshot_heads(conn, row, *, topic, before_event):
    """Recover the unique snapshot upper bound H from same-task, same-topic prior page receipts."""
    matched: set[int] = set()
    # 1. Same-task prior gx_task_context page receipts recorded in p0_root_calls.
    for call_row in conn.execute(
        """SELECT c.result_json FROM p0_root_calls c
           JOIN p0_roots r ON r.thread_id = c.thread_id
           WHERE r.run_id = ? AND r.task_id = ?""",
        (row["run_id"], row["task_id"]),
    ):
        try:
            body = json.loads(call_row["result_json"])
        except (TypeError, ValueError):
            continue
        page_meta = body.get("research_topic_page") if isinstance(body, dict) else None
        if (isinstance(page_meta, dict)
                and page_meta.get("topic") == topic
                and page_meta.get("before_topic_event") == before_event
                and type(page_meta.get("snapshot_head_seq")) is int):
            matched.add(page_meta["snapshot_head_seq"])
    # 2. Initial frozen context preview (applies to unfiltered all-topic pages).
    if topic is None:
        ctx_row = conn.execute(
            """SELECT rc.snapshot_json FROM v6_decision_tasks dt
               JOIN research_contexts rc ON rc.context_ref = dt.context_ref AND rc.run_id = dt.run_id
               WHERE dt.task_id = ? AND dt.run_id = ?""",
            (row["task_id"], row["run_id"]),
        ).fetchone()
        if ctx_row and ctx_row["snapshot_json"]:
            try:
                snap = json.loads(ctx_row["snapshot_json"])
            except (TypeError, ValueError):
                snap = None
            page_meta = snap.get("research_topic_page") if isinstance(snap, dict) else None
            if (isinstance(page_meta, dict)
                    and page_meta.get("topic") is None
                    and page_meta.get("before_topic_event") == before_event
                    and type(page_meta.get("snapshot_head_seq")) is int):
                matched.add(page_meta["snapshot_head_seq"])
    return matched


_FOLDED_READ_SUMMARY_MAX_BYTES = 2048


def fold_same_thread_read_operations(conn, run_id, task_id, packet):
    """Fold gx_read_artifact receipts on a first-attempt same-thread module continuation wire brief."""
    ops = packet.get("operations") if isinstance(packet, dict) else None
    if not isinstance(ops, list):
        return packet
    kept_ops = [op for op in ops if not (isinstance(op, dict) and op.get("tool") == "gx_read_artifact")]
    read_ops = [op for op in ops if isinstance(op, dict) and op.get("tool") == "gx_read_artifact"]
    if len(read_ops) < 2:
        return packet
    scope = packet.get("scope", "run")
    ctx_row = conn.execute(
        """SELECT rc.event_cursor FROM v6_decision_tasks dt
           JOIN research_contexts rc ON rc.context_ref = dt.context_ref AND rc.run_id = dt.run_id
           WHERE dt.run_id = ? AND dt.task_id = ? AND dt.scope = ?""",
        (run_id, task_id, scope),
    ).fetchone()
    if ctx_row is None or ctx_row["event_cursor"] is None:
        return packet
    delivered = {}
    for ev in conn.execute(
        """SELECT subject_id, payload_json FROM events
           WHERE run_id = ? AND kind = 'gx.evidence.delivered' AND event_id <= ?
             AND json_extract(payload_json, '$.observed_stage') = 'TOOL_OUTPUT_CONFIRMED'
           ORDER BY event_id""",
        (run_id, ctx_row["event_cursor"]),
    ):
        pl = store.loads(ev, "payload_json", {})
        if isinstance(pl, dict):
            key = (pl.get("reader_id"), pl.get("turn_id"), pl.get("call_id"), ev["subject_id"], pl.get("sha256"))
            delivered[key] = pl.get("range_spec")
    ordered_refs, counts, intervals, modes, unconfirmed = [], {}, {}, {}, {}
    for op in read_ops:
        ref = ((op.get("source_refs") or op.get("artifact_refs") or [None])[0]) or "<unknown>"
        if ref not in counts:
            ordered_refs.append(ref)
            counts[ref], intervals[ref], modes[ref], unconfirmed[ref] = 0, [], {}, 0
        counts[ref] += 1
        rs = delivered.get((op.get("thread_id"), op.get("turn_id"), op.get("call_id"), ref, op.get("source_sha256")))
        if isinstance(rs, dict) and rs.get("unit") == "bytes" and type(rs.get("start")) is int and type(rs.get("end")) is int and rs["end"] > rs["start"]:
            intervals[ref].append((rs["start"], rs["end"]))
        elif isinstance(rs, dict) and isinstance(rs.get("unit"), str) and rs["unit"]:
            modes[ref][rs["unit"]] = modes[ref].get(rs["unit"], 0) + 1
        else:
            unconfirmed[ref] += 1
    artifacts_summary = []
    for ref in ordered_refs:
        merged = []
        for s, e in sorted(intervals[ref]):
            if merged and s <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], e)
            else:
                merged.append([s, e])
        entry = {"artifact_ref": ref, "read_count": counts[ref]}
        if merged:
            entry["read_byte_spans"] = merged
        if modes[ref]:
            entry["other_read_modes"] = dict(sorted(modes[ref].items()))
        if unconfirmed[ref]:
            entry["unconfirmed_count"] = unconfirmed[ref]
        artifacts_summary.append(entry)
    history_via = (
        "gx_task_context(include_operations=true)"
        if harness_policy.enabled(packet)
        else "gx_task_context"
    )
    summary = {
        "note": "Read spans delivered before resume (gaps preserved); not verification coverage.",
        "folded_count": len(read_ops),
        "artifact_count": len(ordered_refs),
        "artifacts": artifacts_summary,
        "full_history_via": history_via,
    }
    if len(ids.canonical_json(summary).encode("utf-8")) > _FOLDED_READ_SUMMARY_MAX_BYTES:
        summary = {
            "folded_count": len(read_ops),
            "artifact_count": len(ordered_refs),
            "artifact_refs": ordered_refs[:16],
            "truncated_by_budget": True,
            "full_history_via": history_via,
        }
    candidate = {**packet, "operations": kept_ops, "folded_read_operations": summary}
    if len(ids.canonical_json(candidate).encode("utf-8")) >= len(ids.canonical_json(packet).encode("utf-8")):
        return packet
    return candidate


def compact_brief_operations(conn, run_id, task_id, packet, *, same_thread=False):
    """Deduplicate and compact repeated historical module operations on wire briefs.

    Preserves latest operations and produced artifact references inline while keeping full
    raw history queryable on demand via gx_task_context. Never mutates visible_refs/evidence_refs.
    """
    if not isinstance(packet, dict):
        return packet
    ops = packet.get("operations")
    if not isinstance(ops, list) or not ops:
        return packet
    keep_recent = 2 if same_thread else 4
    min_fold = 5 if same_thread else 7
    if len(ops) < min_fold:
        return packet
    # Deduplicate exact identical historical operation snapshots first, keeping the latest occurrence.
    deduped = []
    seen_keys = set()
    for op in reversed(ops):
        if isinstance(op, dict):
            key = (op.get("tool"), op.get("operation_key"), op.get("call_id"), op.get("result_sha256"))
            if key in seen_keys:
                continue
            seen_keys.add(key)
        deduped.append(op)
    deduped.reverse()
    if len(deduped) < min_fold:
        candidate = {**packet, "operations": deduped}
        if len(ids.canonical_json(candidate).encode("utf-8")) < len(ids.canonical_json(packet).encode("utf-8")):
            return candidate
        return packet
    older = deduped[:-keep_recent]
    recent = deduped[-keep_recent:]
    by_tool = {}
    refs = []
    seen_refs = set()
    for op in older:
        if not isinstance(op, dict):
            continue
        tname = str(op.get("tool") or "unknown")
        by_tool[tname] = by_tool.get(tname, 0) + 1
        for r in (*(op.get("artifact_refs") or ()), *(op.get("source_refs") or ())):
            if isinstance(r, str) and r and r not in seen_refs:
                seen_refs.add(r)
                refs.append(r)
    modern_ops = harness_policy.enabled(packet)
    summary = {
        "note": (
            "Earlier module operations compacted; pass include_operations=true to gx_task_context for full raw receipts."
            if modern_ops
            else "Earlier module operations compacted; full raw receipts remain available via gx_task_context."
        ),
        "folded_count": len(older),
        "by_tool": dict(sorted(by_tool.items())),
        **({"artifact_refs": refs[:24]} if refs else {}),
        **({"artifact_refs_truncated": len(refs) - 24} if len(refs) > 24 else {}),
        "full_history_via": "gx_task_context(include_operations=true)" if modern_ops else "gx_task_context",
    }
    candidate = {**packet, "operations": recent, "folded_prior_operations": summary}
    if len(ids.canonical_json(candidate).encode("utf-8")) >= len(ids.canonical_json(packet).encode("utf-8")):
        return packet
    return candidate


_SOURCE_PROSE_KEYS = frozenset({"verdict", "direction", "claim", "measurements"})


def _context_slim_enabled() -> bool:
    return os.environ.get("GX_STAGE62_CONTEXT_SLIM", "1").strip().lower() not in ("0", "false", "no")


def _safe_source_record_for_summary(sr) -> bool:
    if not isinstance(sr, dict):
        return False
    sclass = sr.get("source_class")
    if sclass == "input":
        if sr.get("job_status") is not None:
            return False
    elif sclass == "computed_result":
        if sr.get("job_status") != "SUCCEEDED":
            return False
    else:
        return False
    ref = sr.get("artifact_ref")
    if not isinstance(ref, str) or not ref or sr.get("ref") != ref:
        return False
    if any(k in sr for k in _SOURCE_PROSE_KEYS):
        return False
    prov = sr.get("output_provenance")
    if isinstance(prov, dict):
        if prov.get("applicability_scopes"):
            return False
        if prov.get("original_inputs_grounded") is True:
            return False
        if "model_prediction" in (prov.get("upstream_natures") or ()):
            return False
    return True


def slim_delivery_claims(claims):
    """Pure, idempotent delivery-only claim projection shared by p0_roots.brief and gx_task_context.

    Controlled by GX_STAGE62_CONTEXT_SLIM (default "1") for BOTH delivery paths identically.
    SCOPE DISCIPLINE: ONLY operate on claims -- NEVER generalize this helper to observations
    or module_reports, where recipe_holdout._brief_contents:115-129 treats verified_metrics
    as a blind-holdout exposure presence flag.
    """
    if not _context_slim_enabled() or not isinstance(claims, list):
        return claims
    from . import v6_claims

    out = []
    changed = False
    for c in claims:
        if not isinstance(c, dict) or v6_claims.is_registered_claim(c):
            out.append(c)
            continue
        updated = None
        src_recs = c.get("source_records")
        if (
            isinstance(src_recs, list)
            and len(src_recs) <= 16
            and len(json.dumps(src_recs)) > 512
            and all(_safe_source_record_for_summary(sr) for sr in src_recs)
        ):
            items = [
                {
                    "artifact_ref": sr["artifact_ref"],
                    "source_class": sr["source_class"],
                    "record_nature": sr.get("record_nature"),
                }
                for sr in src_recs
            ]
            candidate = {
                "total_count": len(src_recs),
                "omitted_count": 0,
                "refs": [item["artifact_ref"] for item in items],
                "items": items,
            }
            if len(ids.canonical_json(candidate).encode("utf-8")) < len(ids.canonical_json(src_recs).encode("utf-8")):
                updated = {**c, "source_records": candidate}
        cur = updated if updated is not None else c
        m_list = cur.get("metrics")
        vm_list = cur.get("verified_metrics")
        if (
            isinstance(m_list, list)
            and isinstance(vm_list, list)
            and m_list
            and vm_list
            and ids.canonical_json(m_list) == ids.canonical_json(vm_list)
        ):
            updated = {k: v for k, v in cur.items() if k != "metrics"}
        if updated is not None:
            changed = True
            out.append(updated)
        else:
            out.append(c)
    return out if changed else claims


def slim_delivery_brief(delivery):
    """Shallow-copy delivery_brief with slim_delivery_claims without mutating authoritative brief snapshots."""
    if not _context_slim_enabled() or not isinstance(delivery, dict) or not isinstance(delivery.get("claims"), list):
        return delivery
    slimmed = slim_delivery_claims(delivery["claims"])
    if slimmed is delivery["claims"]:
        return delivery
    return {**delivery, "claims": slimmed}


def _row_get(row, key, default=None):
    if isinstance(row, dict):
        return row.get(key, default)
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return default


def authorized_readable_entries(conn, row, *, run_id=None, limit=None, require_artifact_row=False):
    """Return authorized, non-private-branch, non-proof-only readable (artifact_ref, meta) entries for row.

    Explicitly accepts ``run_id`` (falling back to ``_row_get(row, 'run_id')``) and tolerates minimal binding
    dicts lacking ``task_id`` (failing closed on any ``pi_private_branch`` row when ``task_id`` is absent).
    When ``require_artifact_row=True`` (used by ``Roots._authorized_refs_for_binding``), orphan refs without
    an ``artifacts`` table row are strictly excluded via INNER JOIN.
    """
    eff_run_id = run_id if run_id is not None else _row_get(row, "run_id")
    task_id = _row_get(row, "task_id")
    has_artifacts = bool(
        conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='artifacts'").fetchone()
    )
    if not has_artifacts:
        if require_artifact_row:
            return []
        rows = conn.execute(
            "SELECT artifact_ref FROM p0_root_artifact_reads WHERE root_key=? ORDER BY rowid DESC",
            (row["root_key"],),
        ).fetchall()
        out = []
        seen = set()
        for r in rows:
            ref = r[0]
            if not ref or ref in seen:
                continue
            seen.add(ref)
            out.append((ref, None))
            if limit is not None and len(out) >= limit:
                break
        return out
    if require_artifact_row and eff_run_id is None:
        return []
    join_kw = "JOIN" if require_artifact_row else "LEFT JOIN"
    sql = (
        "SELECT r.artifact_ref, a.run_id AS art_run_id, a.kind, a.media_type, a.rel_path, a.bytes, "
        "json_extract(a.provenance_json,'$.pi_private_branch') AS private_branch "
        f"FROM p0_root_artifact_reads r {join_kw} artifacts a USING(artifact_ref) "
        "WHERE r.root_key=? ORDER BY r.rowid DESC"
    )
    rows = conn.execute(sql, (row["root_key"],)).fetchall()
    proof_only = set()
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='p0_sci_verification_receipts'"
    ).fetchone():
        if eff_run_id is not None:
            proof_only = {
                r[0]
                for r in conn.execute(
                    "SELECT receipt_artifact_ref FROM p0_sci_verification_receipts WHERE run_id=? AND receipt_artifact_ref IS NOT NULL",
                    (eff_run_id,),
                ).fetchall()
            }
        else:
            proof_only = {
                r[0]
                for r in conn.execute(
                    "SELECT receipt_artifact_ref FROM p0_sci_verification_receipts WHERE receipt_artifact_ref IS NOT NULL"
                ).fetchall()
            }
    out = []
    seen = set()
    for r in rows:
        ref = r["artifact_ref"]
        if not ref or ref in seen or ref in proof_only:
            continue
        art_run = r["art_run_id"]
        if art_run is not None and (eff_run_id is None or art_run != eff_run_id):
            continue
        private = r["private_branch"]
        if private:
            if not eff_run_id or not task_id:
                continue
            if not conn.execute(
                """SELECT 1 FROM v6_decision_tasks d
                   LEFT JOIN v62_modules m USING(run_id,scope) WHERE d.run_id=? AND d.task_id=?
                   AND (d.scope='branch:' || ? OR m.branch_id=?)""",
                (eff_run_id, task_id, private, private),
            ).fetchone():
                continue
        seen.add(ref)
        meta = (
            {
                "kind": r["kind"],
                "media_type": r["media_type"],
                "rel_path": r["rel_path"],
                "bytes": r["bytes"],
            }
            if (r["kind"] is not None or r["media_type"] is not None or r["rel_path"] is not None or r["bytes"] is not None)
            else None
        )
        out.append((ref, meta))
        if limit is not None and len(out) >= limit:
            break
    return out


def _handle_covered_read_views(handle: dict) -> set[str]:
    """Return the exact set of read_views covered by one `authorized_read_locators.readable_handles` entry."""
    covered: set[str] = set()
    rw = handle.get("read_with") if isinstance(handle, dict) else None
    if not isinstance(rw, str) or not rw:
        return covered
    for token in rw.split("|"):
        tok = token.strip()
        if not tok:
            continue
        if tok == "bytes":
            covered.add("raw")
        elif tok == "json":
            covered.update({"raw", "json_index", "json_pointer"})
        elif tok == "json_index":
            covered.add("json_index")
        elif tok == "json_pointer" or tok.startswith("json_pointer:"):
            covered.add("json_pointer")
    return covered


def _dedup_continuity_read_hints(out: dict) -> None:
    """Packet-local superset-equivalence dedup of `continuity_context.authorized_read_hints`.

    Drops a hint ONLY when the SAME final delivered packet carries a `readable_handles` entry
    for that ref whose `read_with` covers a superset of the hint's `read_views` AND the hint
    carries no extra metadata beyond `{ref, media_type, read_views}`. Preserves hints whenever
    `readable_handles` is absent or narrower. Never mutates caller-owned dicts in place.
    """
    cc = out.get("continuity_context")
    arl = out.get("authorized_read_locators")
    if not (isinstance(cc, dict) and isinstance(cc.get("authorized_read_hints"), list) and isinstance(arl, dict)):
        return
    handles = arl.get("readable_handles")
    if not isinstance(handles, list) or not handles:
        return
    covered_by_ref = {
        h["ref"]: _handle_covered_read_views(h)
        for h in handles
        if isinstance(h, dict) and isinstance(h.get("ref"), str)
    }
    if not covered_by_ref:
        return
    kept = []
    changed = False
    for hint in cc["authorized_read_hints"]:
        if not isinstance(hint, dict):
            kept.append(hint)
            continue
        ref = hint.get("ref")
        views = hint.get("read_views")
        extra_keys = set(hint.keys()) - {"ref", "media_type", "read_views"}
        if (
            isinstance(ref, str)
            and ref in covered_by_ref
            and isinstance(views, list)
            and not extra_keys
            and set(views).issubset(covered_by_ref[ref])
        ):
            changed = True
            continue
        kept.append(hint)
    if changed:
        new_cc = dict(cc)
        if kept:
            new_cc["authorized_read_hints"] = kept
        else:
            new_cc.pop("authorized_read_hints", None)
        out["continuity_context"] = new_cc


def _read_handle_hint(meta, *, read_v2=False, allow_compact_endpoints=True, report_guide=None):
    from .v6_goal import _is_json_artifact
    if not isinstance(meta, dict):
        return "bytes"
    kind = meta.get("kind") or ""
    size = meta.get("bytes")
    budget = contracts.response_limits()["max_response_bytes"]
    if kind == "module_report_bundle" and (size is None or size > budget):
        if isinstance(report_guide, dict) and report_guide:
            parts = []
            if isinstance(report_guide.get("author_reasoning"), dict) and report_guide["author_reasoning"].get("json_pointer"):
                parts.append(f"json_pointer:{report_guide['author_reasoning']['json_pointer']}")
            if isinstance(report_guide.get("verified_readings"), dict) and "endpoint_offset" in report_guide["verified_readings"]:
                ep = (
                    "endpoint_offset=0+endpoint_view=compact"
                    if (allow_compact_endpoints and report_guide["verified_readings"].get("endpoint_view") == "compact")
                    else "endpoint_offset=0"
                )
                parts.append(ep)
            parts.append("bytes")
            return "|".join(parts)
        return "json_index|json_pointer|bytes" if read_v2 else "bytes"
    if _is_json_artifact(meta):
        if size is not None and size <= budget:
            return "json"
        return "json_index|json_pointer|bytes" if read_v2 else "bytes"
    return "bytes"


def can_read_artifacts_from_tools(tool_names=None, packet=None) -> bool:
    """Return False if the effective tool menu or packet allowed_tools explicitly excludes gx_read_artifact."""
    if isinstance(tool_names, (list, tuple, set, frozenset)) and tool_names:
        if "gx_read_artifact" not in tool_names:
            return False
    if isinstance(packet, dict):
        allowed_packet_tools = packet.get("allowed_tools")
        if isinstance(allowed_packet_tools, list) and allowed_packet_tools and "gx_read_artifact" not in allowed_packet_tools:
            return False
    return True


def annotate_settlement_receipts_for_delivery(conn, run_id, packet, *, include_summary_location: bool = True):
    """Attach read_with='proof_only' to scientific_settlements[].receipt on a delivery copy ONLY.

    Never mutates authoritative settlement records or the input packet in place; preserves
    artifact_ref provenance and only includes summary_location when the delivered page
    contains a matching nodes[].verification summary.
    """
    if (
        conn is None
        or not run_id
        or not isinstance(packet, dict)
        or not harness_policy.enabled(packet)
        or not isinstance(packet.get("scientific_settlements"), list)
        or not packet["scientific_settlements"]
    ):
        return packet
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='p0_sci_verification_receipts'"
    ).fetchone():
        return packet
    proof_only_refs = {
        r[0]
        for r in conn.execute(
            "SELECT receipt_artifact_ref FROM p0_sci_verification_receipts "
            "WHERE run_id=? AND receipt_artifact_ref IS NOT NULL",
            (run_id,),
        ).fetchall()
    }
    if not proof_only_refs:
        return packet
    from . import v62_sources
    jobs_with_summary = {
        str(n.get("job_id"))
        for n in (packet.get("nodes") or ())
        if isinstance(n, dict) and n.get("job_id") and isinstance(n.get("verification"), dict)
    }
    changed = False
    new_settlements = []
    base_desc = dict(v62_sources.read_descriptor(None, kind="sci_verification_receipt", proof_only=True))
    expected_summary_loc = base_desc.get("summary_location")
    for entry in packet["scientific_settlements"]:
        if isinstance(entry, dict) and isinstance(entry.get("receipt"), dict):
            rcpt = entry["receipt"]
            aref = rcpt.get("artifact_ref")
            if isinstance(aref, str) and aref in proof_only_refs:
                want_summary_loc = bool(
                    include_summary_location and expected_summary_loc and str(entry.get("job_id") or "") in jobs_with_summary
                )
                if "read_with" not in rcpt:
                    desc = dict(base_desc)
                    if not want_summary_loc:
                        desc.pop("summary_location", None)
                    new_settlements.append({**entry, "receipt": {**rcpt, **desc}})
                    changed = True
                    continue
                if rcpt.get("read_with") == "proof_only":
                    if want_summary_loc and rcpt.get("summary_location") != expected_summary_loc:
                        new_settlements.append({**entry, "receipt": {**rcpt, "summary_location": expected_summary_loc}})
                        changed = True
                        continue
                    if not want_summary_loc and "summary_location" in rcpt:
                        updated_rcpt = {k: v for k, v in rcpt.items() if k != "summary_location"}
                        new_settlements.append({**entry, "receipt": updated_rcpt})
                        changed = True
                        continue
        new_settlements.append(entry)
    if not changed:
        return packet
    return {**packet, "scientific_settlements": new_settlements}


def project_brief_for_delivery(conn, run_id, packet, *, tool_names=None, authorized_refs=None):
    """Apply final-menu continuity readability and settlement proof_only markers to a delivery copy."""
    if not isinstance(packet, dict) or not harness_policy.enabled(packet):
        return packet
    out = packet
    if isinstance(out.get("continuity_context"), dict):
        from . import module_hierarchy
        can_read = can_read_artifacts_from_tools(tool_names, out)
        auth_set = (
            set(authorized_refs)
            if authorized_refs is not None
            else {r for r in (out.get("evidence_refs") or ()) if isinstance(r, str)}
        )
        out = {
            **out,
            "continuity_context": module_hierarchy.project_continuity_readability(
                conn,
                run_id,
                out["continuity_context"],
                authorized_refs=auth_set,
                can_read_artifacts=can_read,
            ),
        }
    if (
        v62_native.module_scope(out)
        and "gx_task_context" in (tool_names or ())
        and isinstance(out.get("verified_jobs"), list)
        and out["verified_jobs"]
    ):
        compact_jobs = v62_native._compact_verified_jobs(out["verified_jobs"])
        if len(ids.canonical_json(compact_jobs)) < len(ids.canonical_json(out["verified_jobs"])):
            out = {**out, "verified_jobs": compact_jobs}
    return annotate_settlement_receipts_for_delivery(conn, run_id, out)


def _slim_module_budget_for_delivery(current):
    """Fold already-SETTLED reservation rows on a module delivery copy without altering ledger truth."""
    if not isinstance(current, dict) or not isinstance(current.get("reservations"), list):
        return current
    settled = 0
    remaining = []
    for item in current["reservations"]:
        if isinstance(item, dict) and item.get("status") == "SETTLED":
            settled += 1
        else:
            remaining.append(item)
    if settled == 0:
        return current
    return {
        **current,
        "reservations": remaining,
        "settled_reservations_count": settled,
        "reservations_note": "reservations lists non-SETTLED rows only; settled_reservations_count counts already-SETTLED entries.",
    }


def current_context(conn, row, *, topic_page=None, reader_id=None, include_operations=False, expand_verified_jobs=False):
    packet = brief(row)
    scope = packet.get("scope", "run")
    is_topic_query = bool(topic_page)
    has_folded_ops = "folded_read_operations" in packet or "folded_prior_operations" in packet
    legacy_expand_hint = any(
        isinstance(packet.get(k), dict) and packet[k].get("full_history_via") == "gx_task_context"
        for k in ("folded_read_operations", "folded_prior_operations")
    )
    expand_ops = has_folded_ops and not is_topic_query and (
        bool(include_operations) or not harness_policy.enabled(packet) or legacy_expand_hint
    )
    has_folded_jobs = (
        bool(expand_verified_jobs)
        and not is_topic_query
        and isinstance(packet.get("verified_jobs"), list)
        and any(isinstance(j, dict) and j.get("outputs_folded") for j in packet["verified_jobs"])
    )
    if expand_ops or has_folded_jobs:
        ctx_row = conn.execute(
            """SELECT rc.snapshot_json FROM v6_decision_tasks dt
               JOIN research_contexts rc ON rc.context_ref = dt.context_ref AND rc.run_id = dt.run_id
               WHERE dt.run_id = ? AND dt.task_id = ? AND dt.scope = ?""",
            (row["run_id"], row["task_id"], scope),
        ).fetchone()
        if ctx_row and ctx_row["snapshot_json"]:
            snap = json.loads(ctx_row["snapshot_json"])
            if expand_ops and isinstance(snap, dict) and isinstance(snap.get("operations"), list):
                packet = {**packet, "operations": snap["operations"]}
                packet.pop("folded_read_operations", None)
                packet.pop("folded_prior_operations", None)
            if has_folded_jobs and isinstance(snap, dict) and isinstance(snap.get("verified_jobs"), list):
                packet = {**packet, "verified_jobs": snap["verified_jobs"]}
    if v62_native.module_scope(packet):
        from . import pi_materials, v62_budget
        packet = pi_materials.specification_context(conn, row["run_id"], packet)
        current = v62_budget.view_for_scope(conn, row["run_id"], scope)
        if _context_slim_enabled() and harness_policy.enabled(packet):
            current = _slim_module_budget_for_delivery(current)
    elif scope.startswith("branch:"):
        from .v6_jobs import branch_exposure
        limits = packet["budget"]["limits"]
        used = branch_exposure(conn, scope.removeprefix("branch:"))
        current = {"limits": limits, "held_or_spent": {k: used[k] for k in limits},
                   "available": {k: max(0, cap - used[k]) for k, cap in limits.items()}}
    else:
        account = budgets.state(conn, budgets.budget_for(conn, run_id=row["run_id"]))
        current = {k: account[k] for k in ("limits", "spent", "reserved", "available")}
        if harness_policy.enabled(packet):
            from . import v62_modules
            avail = current.get("available") or {}
            current["usable_for_delegation"] = {
                "api_calls": max(0, int(avail.get("api_calls", 0)) - v62_modules._RESERVE_LEAD_API_CALLS),
                "worker_tasks": max(0, int(avail.get("worker_tasks", 0)) - v62_modules._RESERVE_LEAD_WORKER_TASKS),
            }
    if scope == "run":
        from . import research_topics, v62_sources
        if harness_policy.enabled(packet):
            page = topic_page or {}
            allowed_keys = {"before_topic_event", "snapshot_head_seq", "research_topic", "refresh_topics"}
            before = page.get("before_topic_event")
            snap_head = page.get("snapshot_head_seq")
            topic = page.get("research_topic")
            refresh = page.get("refresh_topics", False)
            if (set(page) - allowed_keys
                    or (before is not None and (type(before) is not int or before < 1))
                    or (snap_head is not None and (type(snap_head) is not int or snap_head < 0))
                    or (topic is not None and (not isinstance(topic, str) or not 1 <= len(topic) <= 128))
                    or type(refresh) is not bool):
                raise SchemaInvalid(
                    "Select research_topic, refresh_topics, snapshot_head_seq and/or a positive before_topic_event"
                )
            if refresh and (before is not None or snap_head is not None):
                raise SchemaInvalid(
                    "refresh_topics starts a fresh snapshot page; omit before_topic_event and snapshot_head_seq"
                )
            committed_head = v62_sources.head_seq(conn, row["run_id"])
            if refresh:
                resolved_head = committed_head
                require_open = True
            elif snap_head is not None:
                if snap_head > committed_head:
                    raise SchemaInvalid(
                        f"snapshot_head_seq {snap_head} exceeds committed event head {committed_head}",
                        details={
                            "reason": "future_snapshot_head_seq",
                            "snapshot_head_seq": snap_head,
                            "committed_head_seq": committed_head,
                        },
                    )
                resolved_head = snap_head
                require_open = False
            elif before is not None:
                matched = _matching_topic_snapshot_heads(conn, row, topic=topic, before_event=before)
                if len(matched) != 1:
                    raise SchemaInvalid(
                        "Topic pagination requires snapshot_head_seq from a prior page token or refresh_topics=true",
                        details={
                            "reason": "topic_page_snapshot_required",
                            "before_topic_event": before,
                            "research_topic": topic,
                            "matched_snapshots": sorted(matched),
                        },
                    )
                resolved_head = next(iter(matched))
                require_open = False
            else:
                resolved_head = committed_head
                require_open = True
            task_ctx = conn.execute(
                "SELECT context_ref FROM v6_decision_tasks WHERE task_id=? AND run_id=?",
                (row["task_id"], row["run_id"]),
            ).fetchone()
            result = research_topics.lead_preview_page(
                conn,
                row["run_id"],
                packet["goal_version"],
                task_refs(conn, row),
                snapshot_head_seq=resolved_head,
                before_event=before,
                topic=topic,
                require_open=require_open,
                context_ref=task_ctx["context_ref"] if (not require_open and task_ctx) else None,
            )
            packet["research_topic_findings"] = result["findings"]
            packet["research_topic_page"] = {
                k: result[k] for k in ("snapshot_head_seq", "before_topic_event", "has_more", "topic")
            }
    out = {**packet, "current_budget": current}
    if _context_slim_enabled():
        goal_txt = out.get("goal")
        if isinstance(out.get("catalog_discovery"), dict) and isinstance(goal_txt, str):
            out["catalog_discovery"] = {k: v for k, v in out["catalog_discovery"].items()
                                        if not ((k == "question" and v == goal_txt) or (k == "required_outputs" and v == [goal_txt]))}
        if isinstance(out.get("claims"), list):
            out["claims"] = slim_delivery_claims(out["claims"])
        effective_reader = reader_id or row["thread_id"]
        is_child_reader = bool(reader_id and reader_id != row["thread_id"])
        parsed_tools = None
        raw_tool_names = _row_get(row, "tool_names_json")
        if isinstance(raw_tool_names, str) and raw_tool_names.strip():
            try:
                maybe_tools = json.loads(raw_tool_names)
                if isinstance(maybe_tools, list):
                    parsed_tools = maybe_tools
            except ValueError:
                pass
        can_read_tool = can_read_artifacts_from_tools(parsed_tools, packet)
        auth_entries = authorized_readable_entries(conn, row)
        auth_refs = [ref for ref, _ in auth_entries]
        auth_meta = {ref: meta for ref, meta in auth_entries}
        auth_ref_set = set(auth_refs)
        if harness_policy.enabled(packet) and isinstance(out.get("continuity_context"), dict):
            from . import module_hierarchy
            out["continuity_context"] = module_hierarchy.project_continuity_readability(
                conn,
                row["run_id"],
                out["continuity_context"],
                authorized_refs=auth_ref_set,
                can_read_artifacts=can_read_tool,
            )
        out = annotate_settlement_receipts_for_delivery(conn, row["run_id"], out)
        read_set = {r[0] for r in conn.execute(
            "SELECT DISTINCT subject_id FROM events WHERE run_id=? AND kind='gx.evidence.delivered' "
            "AND json_extract(payload_json,'$.observed_stage')='TOOL_OUTPUT_CONFIRMED' AND json_extract(payload_json,'$.reader_id')=? "
            "AND ((json_extract(payload_json,'$.range_spec.unit')='bytes' AND json_extract(payload_json,'$.range_spec.end')>json_extract(payload_json,'$.range_spec.start')) "
            "OR (json_extract(payload_json,'$.range_spec.unit')='endpoint' AND json_extract(payload_json,'$.range_spec.returned_rows')>0) "
            "OR (json_extract(payload_json,'$.range_spec.unit')='segment' AND json_extract(payload_json,'$.range_spec.receipt_id') IS NOT NULL) "
            "OR json_extract(payload_json,'$.range_spec.unit')='json' "
            "OR (json_extract(payload_json,'$.range_spec.unit')='json_pointer' AND json_extract(payload_json,'$.range_spec.fragment_sha256') IS NOT NULL))",
            (row["run_id"], effective_reader),
        ).fetchall() if r[0]}
        unread = [r for r in auth_refs if r not in read_set]
        partial_derived = []
        if scope == "run" and conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='p0_derived_transforms'"
        ).fetchone():
            from . import derived_handoff, evidence_delivery, v62_sources
            vis_set = set(task_refs(conn, row))
            owned_rows = conn.execute(
                "SELECT artifact_ref, artifact_sha256 FROM p0_derived_transforms "
                "WHERE run_id=? AND task_id=? AND thread_id=? ORDER BY rowid DESC LIMIT 24",
                (row["run_id"], row["task_id"], effective_reader),
            ).fetchall()
            if owned_rows:
                h_seq = v62_sources.head_seq(conn)
                pool = evidence_delivery.receipt_pool(conn, row["run_id"], effective_reader)
                for drow in owned_rows:
                    dref = drow["artifact_ref"]
                    if dref in vis_set:
                        continue
                    receipts = evidence_delivery.receipt_metadata(
                        conn, row["run_id"], h_seq, effective_reader, dref,
                        kinds=("DOCUMENT", "RAW_SPAN"), pool_id=pool,
                    )
                    matched = [
                        f for f in receipts
                        if f["reader_id"] == f["recipient_id"] == effective_reader
                        and f["task_id"] == row["task_id"]
                        and f["sha256"] == drow["artifact_sha256"]
                        and f["observed_stage"] == "TOOL_OUTPUT_CONFIRMED"
                    ]
                    covered, next_off, total_b = derived_handoff.missing_full_body_offset(conn, dref, matched)
                    if not covered:
                        partial_derived.append({
                            "ref": dref,
                            "status": "browsed_needs_full_body" if dref in read_set else "unread_derived",
                            "next_offset": next_off if next_off is not None else 0,
                            **({"total_bytes": total_b} if total_b is not None else {}),
                        })
        readable_handles = []
        reusable_analysis_outputs = []
        if harness_policy.enabled(packet) and can_read_tool:
            read_v2 = packet.get("read_view_version") == "2"
            partial_by_ref = {item["ref"]: item for item in partial_derived}
            guides_by_ref = {}
            for group_key in ("module_report_index", "module_reports"):
                for rep in out.get(group_key) or ():
                    if isinstance(rep, dict) and isinstance(rep.get("report_ref"), str) and isinstance(rep.get("read_guide"), dict):
                        guides_by_ref[rep["report_ref"]] = rep["read_guide"]
            analysis_methods_in_output = bool(out.get("analysis_methods")) and not (is_topic_query and scope == "run")
            for m in out.get("analysis_methods") or ():
                if (
                    isinstance(m, dict)
                    and isinstance(m.get("reuse_code_from"), str)
                    and m["reuse_code_from"] in auth_ref_set
                ):
                    if analysis_methods_in_output:
                        entry = {"ref": m["reuse_code_from"]}
                    else:
                        raw_inputs = m.get("inputs")
                        all_inputs_auth = (
                            isinstance(raw_inputs, list)
                            and bool(raw_inputs)
                            and all(isinstance(i, str) and i in auth_ref_set for i in raw_inputs)
                        )
                        entry = {
                            "ref": m["reuse_code_from"],
                            **({"output_filename": m["output_filename"]} if m.get("output_filename") and all_inputs_auth else {}),
                            **({"inputs": list(raw_inputs)} if all_inputs_auth else {}),
                        }
                    reusable_analysis_outputs.append(entry)
                    if len(reusable_analysis_outputs) >= 4:
                        break
            # Prioritize unread reports / newly arrived outputs / partial derived items first.
            priority_refs = []
            for p_item in partial_derived:
                if p_item["ref"] in auth_ref_set and p_item["ref"] not in priority_refs:
                    priority_refs.append(p_item["ref"])
            for rep in out.get("module_reports") or ():
                rref = rep.get("report_ref") if isinstance(rep, dict) else None
                if isinstance(rref, str) and rref in auth_ref_set and rref not in read_set and rref not in priority_refs:
                    priority_refs.append(rref)
            for uref in unread:
                if uref not in priority_refs:
                    priority_refs.append(uref)
            for href in priority_refs[:12]:
                meta = auth_meta.get(href)
                if not isinstance(meta, dict):
                    continue
                handle = {
                    "ref": href,
                    **({"kind": meta["kind"]} if meta.get("kind") else {}),
                    "read_with": _read_handle_hint(
                        meta,
                        read_v2=read_v2,
                        allow_compact_endpoints=not is_child_reader,
                        report_guide=guides_by_ref.get(href),
                    ),
                }
                if href in partial_by_ref:
                    handle["next_offset"] = partial_by_ref[href]["next_offset"]
                readable_handles.append(handle)
        reusable_public_jobs = []
        if harness_policy.enabled(packet) and not (is_topic_query and scope == "run"):
            from . import v6_jobs
            reusable_public_jobs = v6_jobs.reusable_public_job_outputs(
                conn,
                row["run_id"],
                scope=scope,
                authorized_refs=auth_refs,
                through_cursor=packet.get("snapshot_head_seq"),
            )
        out["authorized_read_locators"] = {
            "authorized_count": len(auth_refs),
            "already_read_count": len(auth_refs) - len(unread),
            "unread_refs": unread[:24],
            **({"readable_handles": readable_handles} if readable_handles else {}),
            **({"reusable_analysis_outputs": reusable_analysis_outputs} if reusable_analysis_outputs else {}),
            **({"reusable_public_job_outputs": reusable_public_jobs} if reusable_public_jobs else {}),
            **({"partial_derived_refs": partial_derived[:12]} if partial_derived else {}),
        }
        _dedup_continuity_read_hints(out)
        if is_topic_query and scope == "run":
            _topic_keys = (
                "run_id", "scope", "goal_version", "snapshot_head_seq",
                "research_topic_findings", "research_topic_page",
                "current_budget", "authorized_read_locators",
                "decision_delta", "trigger", "research_progress",
                "withdrawn_goal_passages", "withdrawn_goal_passages_count",
                "counterevidence_flags", "substantive_counterevidence",
                "pending_guidance_requests",
                "pi_dialogue", "pi_quantity_scope", "working_plan",
            )
            out = {k: out[k] for k in _topic_keys if k in out}
            out["context_view"] = "topic_page"
        elif scope == "run" and harness_policy.enabled(packet) and not is_child_reader:
            _attach_closeout_and_locator_hints(conn, row, packet, out)
    return out


def _attach_closeout_and_locator_hints(conn, row, packet, out):
    """Attach compact delivery-time hints (uncited own reviews, delivered endpoint sources, module located segments)."""
    from ..artifacts import ArtifactService
    run_id = row["run_id"]
    # 1) Compact located_segments on module_report_index so Lead can batch-read cited paragraphs in 1 call
    for group_key in ("module_report_index", "module_reports"):
        reps = out.get(group_key)
        if not isinstance(reps, list):
            continue
        for rep in reps:
            if not isinstance(rep, dict) or not isinstance(rep.get("report_ref"), str) or "located_segments" in rep:
                continue
            try:
                art = conn.execute(
                    "SELECT bytes FROM artifacts WHERE run_id=? AND artifact_ref=? AND published=1",
                    (run_id, rep["report_ref"]),
                ).fetchone()
                if not art or int(art["bytes"] or 0) > 512 * 1024:
                    continue
                body = json.loads(ArtifactService(conn).read_bytes(rep["report_ref"]).decode("utf-8"))
                quots = body.get("source_quotations") if isinstance(body, dict) else None
                if not isinstance(quots, list) or not quots:
                    continue
                by_src = {}
                for q in quots:
                    if isinstance(q, dict) and isinstance(q.get("source_ref"), str) and isinstance(q.get("segment_id"), str):
                        lst = by_src.setdefault(q["source_ref"], [])
                        if q["segment_id"] not in lst and len(lst) < 6:
                            lst.append(q["segment_id"])
                if by_src:
                    rep["located_segments"] = by_src
            except Exception:
                continue
    # 2) Own reviews already delivered to this Lead that haven't been cited in any committed Run Lead decision
    try:
        ev_rows = conn.execute(
            """SELECT DISTINCT subject_id FROM events
               WHERE run_id=? AND kind='v62.source.reviewed' AND actor=?
                 AND json_extract(payload_json,'$.scope')='run'
               ORDER BY event_id""",
            (run_id, row["thread_id"]),
        ).fetchall()
        own_revs = [r[0] for r in ev_rows if r[0]]
        if own_revs:
            cited_in_decisions = set()
            for dr in conn.execute(
                "SELECT request_json FROM v6_decisions WHERE run_id=?", (run_id,)
            ).fetchall():
                try:
                    req = json.loads(dr[0])
                    dec = req.get("decision") if isinstance(req, dict) else None
                    if isinstance(dec, dict):
                        cited_in_decisions.update(dec.get("evidence_refs") or ())
                except Exception:
                    continue
            uncited = [r for r in own_revs if r not in cited_in_decisions]
            if uncited:
                out["uncited_own_reviews"] = uncited[:12]
    except Exception:
        pass
    # 3) Sources whose verified endpoints are already delivered to THIS task/lease (avoids close_run cite mismatches)
    try:
        ep_rows = conn.execute(
            """SELECT payload_json FROM events
               WHERE run_id=? AND kind='v623.endpoints.received' AND actor=?
                 AND json_extract(payload_json,'$.task_id')=?
                 AND json_extract(payload_json,'$.lease_id')=?
               ORDER BY event_id""",
            (run_id, row["thread_id"], row["task_id"], row["lease_id"]),
        ).fetchall()
        delivered_srcs = []
        seen_srcs = set()
        for er in ep_rows:
            payload = json.loads(er[0])
            for ep in payload.get("endpoints") or ():
                if isinstance(ep, dict) and isinstance(ep.get("source_ref"), str) and ep["source_ref"] not in seen_srcs:
                    seen_srcs.add(ep["source_ref"])
                    delivered_srcs.append(ep["source_ref"])
        if delivered_srcs:
            out["delivered_endpoint_sources"] = delivered_srcs[:16]
    except Exception:
        pass


_CONTEXT_DELTA_ALWAYS_FULL = frozenset({
    "scope",
    "module_instance_id",
    "trigger",
    "research_progress",
    "research_topic_page",
    "research_topic_findings",
    "research_topics",
    "peer_hints",
    "available_research_topics",
    "retracted_sources",
    "uncited_own_reviews",
    "delivered_endpoint_sources",
    "project_drafts",
    "authorized_read_locators",
    "context_mode",
    "baseline_call_id",
    "baseline_delivery_id",
    "full_context_via",
    "context_view",
})

_DELTA_CONTROL_KEYS = frozenset({
    "context_mode",
    "baseline_call_id",
    "baseline_delivery_id",
    "full_context_via",
})

_UNCHANGED_SHA16_RE = re.compile(r"^[0-9a-f]{16}$")


def is_unchanged_marker(val) -> bool:
    """Return True iff `val` is a well-formed context-delta unchanged marker with exact 16-hex SHA-256 prefix."""
    return (
        isinstance(val, dict)
        and set(val) == {"unchanged", "sha256"}
        and val.get("unchanged") is True
        and isinstance(val.get("sha256"), str)
        and bool(_UNCHANGED_SHA16_RE.fullmatch(val["sha256"]))
    )


def _canonical_sha256(val) -> str:
    return hashlib.sha256(ids.canonical_json(val).encode("utf-8")).hexdigest()


def _is_non_context_query_args(args) -> bool:
    return isinstance(args, dict) and (
        "draft_ref" in args
        or "objects" in args
        or any(k in args for k in ("before_topic_event", "snapshot_head_seq", "research_topic", "refresh_topics"))
    )


def _scope_for_thread_fallback(conn, run_id, thread_id):
    """Recover verified `(scope, module_instance_id)` for a thread when legacy deltas folded `scope`."""
    row = conn.execute(
        """SELECT t.scope FROM p0_roots r
           JOIN v6_decision_tasks t ON t.run_id=r.run_id AND t.task_id=r.task_id
           WHERE r.run_id=? AND r.thread_id=? LIMIT 1""",
        (run_id, thread_id),
    ).fetchone()
    if row is None or not isinstance(row["scope"], str):
        return None, None
    sc = row["scope"]
    if sc.startswith("module:"):
        return sc, sc.removeprefix("module:")
    return sc, None


def replay_context_delta_chain(
    conn,
    run_id,
    thread_id,
    *,
    min_call_rowid: int = 0,
    max_call_rowid: int | None = None,
    valid_turns: set[str] | frozenset[str] | None = None,
    filter_scope: str | None = None,
    filter_module_instance_id: str | None = None,
    delivery_anchors: dict[str, dict] | None = None,
    track_values: bool = False,
):
    """Single authoritative forward state-machine replay for `gx_task_context` FULL/delta streams.

    Shared by `v6_native.project_context_delta`, `recipe_holdout._exposure_refs`, and
    `research_topics.check_receipt`.

    Invariants:
    - Each valid non-`topic_page` FULL call establishes a clean full anchor (healing any earlier
      broken link for subsequent calls, without retroactively validating earlier broken calls).
    - Each `delta` step compares every `is_unchanged_marker` strictly against the **immediately
      preceding** reconstructed state (supporting `FULL(A) -> delta(B) -> delta(marker(B))`),
      replaces keys carrying real values, and deletes keys absent from the delta packet.
    - `topic_page` and draft queries never reset or mutate full state.
    - Legacy Phase 21 delta packets that folded `scope` or `module_instance_id` into unchanged
      markers are validated against immediately preceding state and thread binding.

    Returns a dict:
      - `records`: list of per-call step dicts (`rowid`, `call_id`, `turn_id`, `is_delta`,
        `valid`, `packet`, `verified_keys`, `unverified_keys`, `reconstructed` [if track_values],
        `scope`, `module_instance_id`)
      - `final_hashes`: `dict[str, str] | None` (canonical SHA-256 or 16-hex prefix per key)
      - `final_values`: `dict[str, Any] | None` (when `track_values=True`)
      - `last_call_id`: `str | None`
      - `last_delivery_id`: `str | None`
    """
    sql = """SELECT c.rowid, c.call_id, c.turn_id, c.result_json, n.request_json
             FROM p0_root_calls c
             JOIN p0_v6_native_calls n USING(thread_id, call_id, turn_id)
             WHERE c.thread_id=?
               AND c.rowid > ?
               AND json_extract(n.request_json, '$.tool')='gx_task_context'"""
    params = [thread_id, int(min_call_rowid)]
    if max_call_rowid is not None:
        sql += " AND c.rowid <= ?"
        params.append(int(max_call_rowid))
    sql += " ORDER BY c.rowid ASC"
    prior_rows = conn.execute(sql, params).fetchall()

    anchors = delivery_anchors or {}
    fallback_scope = None
    fallback_mod_id = None
    fallback_loaded = False

    def _get_fallback_scope():
        nonlocal fallback_scope, fallback_mod_id, fallback_loaded
        if not fallback_loaded:
            fallback_scope, fallback_mod_id = _scope_for_thread_fallback(conn, run_id, thread_id)
            fallback_loaded = True
        return fallback_scope, fallback_mod_id

    state_hashes: dict[str, str] | None = None
    state_values: dict | None = None
    last_call_id: str | None = None
    last_delivery_id: str | None = None
    last_scope: str | None = None
    last_mod_id: str | None = None
    records = []

    for prow in prior_rows:
        if valid_turns is not None and prow["turn_id"] not in valid_turns:
            continue
        try:
            req = json.loads(prow["request_json"])
            args = req.get("arguments") or {}
            if _is_non_context_query_args(args):
                continue
            prev_doc = json.loads(prow["result_json"])
        except Exception:
            records.append({
                "rowid": prow["rowid"],
                "call_id": prow["call_id"],
                "turn_id": prow["turn_id"],
                "is_delta": False,
                "valid": False,
                "packet": None,
                "verified_keys": set(),
                "unverified_keys": set(),
                "reconstructed": None,
                "scope": None,
                "module_instance_id": None,
            })
            state_hashes = None
            state_values = None
            last_call_id = None
            last_delivery_id = None
            continue
        if not isinstance(prev_doc, dict) or prev_doc.get("context_view") in ("topic_page", "objects_page"):
            continue

        is_delta = prev_doc.get("context_mode") == "delta"
        if not is_delta:
            doc_scope = prev_doc.get("scope")
            doc_mod_id = prev_doc.get("module_instance_id")
            if filter_scope is not None and (doc_scope != filter_scope or doc_mod_id != filter_module_instance_id):
                continue
            state_hashes = {k: _canonical_sha256(v) for k, v in prev_doc.items()}
            state_values = dict(prev_doc) if track_values else None
            last_call_id = prow["call_id"]
            last_delivery_id = None
            last_scope = doc_scope
            last_mod_id = doc_mod_id
            records.append({
                "rowid": prow["rowid"],
                "call_id": prow["call_id"],
                "turn_id": prow["turn_id"],
                "is_delta": False,
                "valid": True,
                "packet": prev_doc,
                "verified_keys": set(),
                "unverified_keys": set(),
                "reconstructed": dict(state_values) if track_values and state_values is not None else None,
                "scope": doc_scope,
                "module_instance_id": doc_mod_id,
            })
            continue

        # Delta packet: resolve predecessor anchor (prior gx_task_context call OR confirmed turn/start delivery).
        base_cid = prev_doc.get("baseline_call_id")
        base_did = prev_doc.get("baseline_delivery_id")
        pred_hashes = None
        pred_values = None
        pred_scope = None
        pred_mod_id = None
        anchor_ok = False
        if isinstance(base_cid, str) and base_cid and base_did is None:
            if state_hashes is not None and base_cid == last_call_id:
                pred_hashes = state_hashes
                pred_values = state_values
                pred_scope = last_scope
                pred_mod_id = last_mod_id
                anchor_ok = True
        elif isinstance(base_did, str) and base_did and base_cid is None:
            anc = anchors.get(base_did)
            if isinstance(anc, dict) and isinstance(anc.get("hashes"), dict):
                pred_hashes = dict(anc["hashes"])
                pred_values = dict(anc["values"]) if track_values and isinstance(anc.get("values"), dict) else None
                pred_scope = anc.get("scope")
                pred_mod_id = anc.get("module_instance_id")
                anchor_ok = True

        # Resolve effective scope/module_instance_id (handling legacy folded markers cleanly).
        raw_scope = prev_doc.get("scope")
        raw_mod = prev_doc.get("module_instance_id")
        if is_unchanged_marker(raw_scope):
            if anchor_ok and pred_hashes is not None and "scope" in pred_hashes and pred_hashes["scope"].startswith(raw_scope["sha256"]):
                eff_scope = pred_scope if pred_scope is not None else _get_fallback_scope()[0]
            else:
                eff_scope = None
        else:
            eff_scope = raw_scope
        if is_unchanged_marker(raw_mod):
            if anchor_ok and pred_hashes is not None and "module_instance_id" in pred_hashes and pred_hashes["module_instance_id"].startswith(raw_mod["sha256"]):
                eff_mod = pred_mod_id if pred_mod_id is not None else _get_fallback_scope()[1]
            else:
                eff_mod = None
        else:
            eff_mod = raw_mod

        if filter_scope is not None:
            # If this delta clearly belongs to a different scope (non-marker mismatch), ignore without breaking state.
            if not is_unchanged_marker(raw_scope) and eff_scope != filter_scope:
                continue
            if not is_unchanged_marker(raw_mod) and eff_mod != filter_module_instance_id:
                continue

        verified_keys = set()
        unverified_keys = set()
        if not anchor_ok or pred_hashes is None:
            for k, v in prev_doc.items():
                if k in _DELTA_CONTROL_KEYS:
                    continue
                if isinstance(v, dict) and v.get("unchanged") is True:
                    unverified_keys.add(k)
            state_hashes = None
            state_values = None
            last_call_id = None
            last_delivery_id = None
            records.append({
                "rowid": prow["rowid"],
                "call_id": prow["call_id"],
                "turn_id": prow["turn_id"],
                "is_delta": True,
                "valid": False,
                "packet": prev_doc,
                "verified_keys": verified_keys,
                "unverified_keys": unverified_keys,
                "reconstructed": None,
                "scope": eff_scope,
                "module_instance_id": eff_mod,
            })
            continue

        # Forward state-machine step: keys present with real values replace state; absent keys are deleted!
        next_hashes: dict[str, str] = {}
        next_values: dict | None = {} if (track_values and pred_values is not None) else None
        step_ok = True
        for k, v in prev_doc.items():
            if k in _DELTA_CONTROL_KEYS:
                continue
            if is_unchanged_marker(v):
                prev_h = pred_hashes.get(k)
                if isinstance(prev_h, str) and prev_h.startswith(v["sha256"]):
                    next_hashes[k] = prev_h
                    verified_keys.add(k)
                    if next_values is not None:
                        if k in pred_values:
                            next_values[k] = pred_values[k]
                        else:
                            next_values = None
                else:
                    unverified_keys.add(k)
                    step_ok = False
            elif isinstance(v, dict) and v.get("unchanged") is True:
                # Malformed marker (e.g. non-16-hex sha256 or extra keys): never treat as valid unchanged!
                unverified_keys.add(k)
                step_ok = False
            else:
                next_hashes[k] = _canonical_sha256(v)
                if next_values is not None:
                    next_values[k] = v

        if filter_scope is not None and (eff_scope != filter_scope or eff_mod != filter_module_instance_id):
            step_ok = False

        if step_ok:
            state_hashes = next_hashes
            state_values = next_values
            last_call_id = prow["call_id"]
            last_delivery_id = None
            last_scope = eff_scope
            last_mod_id = eff_mod
        else:
            state_hashes = None
            state_values = None
            last_call_id = None
            last_delivery_id = None

        records.append({
            "rowid": prow["rowid"],
            "call_id": prow["call_id"],
            "turn_id": prow["turn_id"],
            "is_delta": True,
            "valid": step_ok,
            "packet": prev_doc,
            "verified_keys": verified_keys,
            "unverified_keys": unverified_keys,
            "reconstructed": dict(next_values) if (step_ok and next_values is not None) else None,
            "scope": eff_scope,
            "module_instance_id": eff_mod,
        })

    return {
        "records": records,
        "final_hashes": state_hashes,
        "final_values": state_values,
        "last_call_id": last_call_id,
        "last_delivery_id": last_delivery_id,
    }


def _recover_brief_text_for_sha(conn, run_id, thread_id, expected_sha256):
    """Recover exact PREFIX+JSON brief text matching `expected_sha256` from durable snapshots (never guessing)."""
    if not expected_sha256:
        return None
    for row in conn.execute(
        "SELECT brief FROM p0_roots WHERE run_id=? AND thread_id=?",
        (run_id, thread_id),
    ):
        text = row["brief"]
        if isinstance(text, str) and text.startswith(PREFIX) and hashlib.sha256(text.encode("utf-8")).hexdigest() == expected_sha256:
            return text
    for row in conn.execute(
        "SELECT input_json FROM tasks WHERE run_id=? AND input_json LIKE '%previous_root%'",
        (run_id,),
    ):
        try:
            inp = json.loads(row["input_json"])
        except Exception:
            continue
        if not isinstance(inp, dict):
            continue
        for key in ("lead_continuation", "module_continuation", "guidance_continuation"):
            cont = inp.get(key)
            if isinstance(cont, dict):
                prev = cont.get("previous_root")
                if isinstance(prev, dict):
                    text = prev.get("brief")
                    if isinstance(text, str) and text.startswith(PREFIX) and hashlib.sha256(text.encode("utf-8")).hexdigest() == expected_sha256:
                        return text
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='p0_module_hierarchy'").fetchone():
        for row in conn.execute(
            "SELECT previous_root_json FROM p0_module_hierarchy WHERE run_id=? AND previous_root_json IS NOT NULL",
            (run_id,),
        ):
            try:
                prev = json.loads(row["previous_root_json"])
            except Exception:
                continue
            if isinstance(prev, dict):
                text = prev.get("brief")
                if isinstance(text, str) and text.startswith(PREFIX) and hashlib.sha256(text.encode("utf-8")).hexdigest() == expected_sha256:
                    return text
    return None


def _delivery_anchors_for_thread(conn, run_id, thread_id, *, need_values: bool = False, min_event_id: int = 0):
    """Build verified `baseline_delivery_id -> {hashes, values?, scope, module_instance_id}` map for a thread."""
    anchors = {}
    rows = conn.execute(
        """SELECT d.event_id, d.turn_id, d.text_sha256, d.method
           FROM p0_root_deliveries d
           WHERE d.run_id=? AND d.thread_id=? AND d.state='acknowledged' AND d.method='turn/start'
           ORDER BY d.rowid ASC""",
        (run_id, thread_id),
    ).fetchall()
    for drow in rows:
        ev_id = drow["event_id"]
        sha = drow["text_sha256"]
        tel_row = conn.execute(
            """SELECT event_id, payload_json FROM events
               WHERE run_id=? AND kind='gx.native_input.delivery_telemetry'
                 AND subject_kind='native_input' AND subject_id=?
               ORDER BY event_id DESC LIMIT 1""",
            (run_id, ev_id),
        ).fetchone()
        if min_event_id > 0:
            if tel_row is None or int(tel_row["event_id"]) <= int(min_event_id):
                continue
            asg_row = conn.execute(
                """SELECT event_id FROM events
                   WHERE run_id=? AND kind='gx.native_input.assigned'
                     AND subject_kind='native_input' AND subject_id=?
                   ORDER BY event_id DESC LIMIT 1""",
                (run_id, ev_id),
            ).fetchone()
            if asg_row is None or int(asg_row["event_id"]) <= int(min_event_id):
                continue
        tel = json.loads(tel_row["payload_json"]) if tel_row is not None else None
        text = _recover_brief_text_for_sha(conn, run_id, thread_id, sha)
        if text is not None:
            try:
                doc = json.loads(text[len(PREFIX):])
            except Exception:
                doc = None
            if isinstance(doc, dict):
                anchors[ev_id] = {
                    "hashes": {k: _canonical_sha256(v) for k, v in doc.items()},
                    "values": doc,
                    "scope": doc.get("scope"),
                    "module_instance_id": doc.get("module_instance_id"),
                }
                continue
        if (
            not need_values
            and isinstance(tel, dict)
            and tel.get("status") == "confirmed"
            and tel.get("delivered_via") == "turn_start"
            and tel.get("text_sha256") == sha
            and isinstance(tel.get("brief_key_sha16"), dict)
        ):
            sc = tel.get("scope")
            mid = sc.removeprefix("module:") if isinstance(sc, str) and sc.startswith("module:") else None
            anchors[ev_id] = {
                "hashes": dict(tel["brief_key_sha16"]),
                "values": None,
                "scope": sc,
                "module_instance_id": mid,
            }
    return anchors


_NON_SEED_DELIVERY_PREFIXES = ("resume:", "wake:", "human:", "steer:", "transport:", "correction:")


def _verified_turn_start_brief_anchor(conn, row, turn_id, cur_scope, cur_mod_id, *, min_event_id: int = 0):
    """Return `(event_id, key_hashes)` ONLY for this turn's unique confirmed `turn/start` brief delivery.

    Strict P22-3 safety invariants:
    - NEVER seeds from `turn/steer` (direct or race-downgraded), `resume:`, `wake:`, `human:`, or `sending`.
    - Requires BOTH `gx.native_input.assigned` (`is_brief_delivery=True`) AND `gx.native_input.delivery_telemetry`
      (`status='confirmed'`, `delivered_via='turn_start'`, `is_brief_delivery=True`) strictly AFTER `min_event_id`
      (catching `last_call_rowid == 0` pre-first-call compaction and mid-delivery compaction!).
    - Matches `(run_id, thread_id, turn_id, task_id, attempt, scope, module_instance_id)` and exact UTF-8
      SHA-256 of `PREFIX + brief_json`.
    - Truncated/paginated `full_brief_ref` placeholder fields (`[]`) naturally hash to `sha256([])` and will
      NEVER match populated `full_out` fields, so populated fields are always emitted FULL.
    """
    run_id = row["run_id"]
    thread_id = row["thread_id"]
    task_id = row["task_id"]
    attempt = row["attempt"]
    if not (run_id and thread_id and turn_id and task_id):
        return None
    drows = conn.execute(
        """SELECT event_id, text_sha256, state, method
           FROM p0_root_deliveries
           WHERE run_id=? AND thread_id=? AND turn_id=? AND state='acknowledged' AND method='turn/start'
           ORDER BY rowid ASC""",
        (run_id, thread_id, turn_id),
    ).fetchall()
    if len(drows) != 1:
        return None
    drow = drows[0]
    ev_id = str(drow["event_id"] or "")
    sha = str(drow["text_sha256"] or "")
    if not ev_id or not sha or ev_id.startswith(_NON_SEED_DELIVERY_PREFIXES):
        return None
    asg_row = conn.execute(
        """SELECT event_id, payload_json FROM events
           WHERE run_id=? AND kind='gx.native_input.assigned'
             AND subject_kind='native_input' AND subject_id=?
           ORDER BY event_id DESC LIMIT 1""",
        (run_id, ev_id),
    ).fetchone()
    tel_row = conn.execute(
        """SELECT event_id, payload_json FROM events
           WHERE run_id=? AND kind='gx.native_input.delivery_telemetry'
             AND subject_kind='native_input' AND subject_id=?
           ORDER BY event_id DESC LIMIT 1""",
        (run_id, ev_id),
    ).fetchone()
    if asg_row is None or tel_row is None:
        return None
    if int(asg_row["event_id"]) <= int(min_event_id) or int(tel_row["event_id"]) <= int(min_event_id):
        return None
    try:
        asg = json.loads(asg_row["payload_json"] or "{}")
        tel = json.loads(tel_row["payload_json"] or "{}")
    except Exception:
        return None
    if not (
        isinstance(asg, dict)
        and isinstance(tel, dict)
        and asg.get("is_brief_delivery") is True
        and tel.get("is_brief_delivery") is True
        and tel.get("status") == "confirmed"
        and tel.get("delivered_via") == "turn_start"
        and asg.get("task_id") == task_id
        and tel.get("task_id") == task_id
        and int(asg.get("attempt") or 0) == int(attempt)
        and int(tel.get("attempt") or 0) == int(attempt)
        and asg.get("thread_id") == thread_id
        and tel.get("thread_id") == thread_id
        and tel.get("turn_id") == turn_id
        and asg.get("text_sha256") == sha
        and tel.get("text_sha256") == sha
        and asg.get("scope") == cur_scope
        and tel.get("scope") == cur_scope
    ):
        return None
    text = _recover_brief_text_for_sha(conn, run_id, thread_id, sha)
    if text is None:
        return None
    try:
        doc = json.loads(text[len(PREFIX):])
    except Exception:
        return None
    if not isinstance(doc, dict):
        return None
    if doc.get("scope") != cur_scope or doc.get("module_instance_id") != cur_mod_id:
        return None
    return ev_id, {k: _canonical_sha256(v) for k, v in doc.items()}


def reconstruct_context_packet(conn, run_id, thread_id, call_id):
    """Reconstruct the full call-time `gx_task_context` dict for `(thread_id, call_id)` via forward replay.

    Returns `dict` when verified, or `None` when the delta chain cannot be proven back to a FULL anchor.
    """
    target = conn.execute(
        "SELECT rowid FROM p0_root_calls WHERE thread_id=? AND call_id=? LIMIT 1",
        (thread_id, call_id),
    ).fetchone()
    if target is None:
        return None
    anchors = _delivery_anchors_for_thread(conn, run_id, thread_id, need_values=True)
    replay = replay_context_delta_chain(
        conn,
        run_id,
        thread_id,
        max_call_rowid=int(target["rowid"]),
        delivery_anchors=anchors,
        track_values=True,
    )
    for rec in reversed(replay["records"]):
        if rec["call_id"] == call_id:
            if rec["valid"] and isinstance(rec["reconstructed"], dict):
                return rec["reconstructed"]
            return None
    return None


_COMPACTION_EVENT_KINDS = (
    "thread.compacted",
    "thread.rolled_back",
    "thread.reverted",
    "p0.thread.compacted",
    "p0.thread.reverted",
)


def _confirmed_context_lineage(conn, run_id, thread_id, turn_id):
    """Return `(valid_turns, min_call_rowid, min_event_id)` confirmed post-compaction on this live thread.

    If ANY native compaction or rollback occurred on this thread:
    - `min_event_id` is always the monotonic integer `events.event_id` of the latest compaction/revert
      event (catching BOTH `last_call_rowid == 0` pre-first-call compaction and mid-delivery compaction!).
    - When an exact integer `last_call_rowid` is recorded on the latest compaction/revert event,
      ALL calls at or before that rowid (including pre-compaction `resume:` ancestors) are cut off;
      only post-compaction calls/deliveries in the current generation may establish a delta baseline.
    - When compaction/revert occurred without an exact cutoff rowid, returns `(set(), None, None)` so
      `project_context_delta` fails safe to `full_out` immediately (never omits across compaction!).
    """
    from . import v62_sources
    # Check compaction/revert FIRST so pre-compaction resume: ancestors can NEVER slip through!
    min_call_rowid = 0
    min_event_id = 0
    try:
        comp_row = conn.execute(
            """SELECT event_id, payload_json FROM events
               WHERE run_id=? AND (actor=? OR subject_id=?) AND kind IN ('thread.compacted', 'thread.rolled_back', 'thread.reverted', 'p0.thread.compacted', 'p0.thread.reverted')
               ORDER BY event_id DESC LIMIT 1""",
            (run_id, thread_id, thread_id),
        ).fetchone()
    except Exception:
        return set(), None, None
    if comp_row is not None:
        min_event_id = int(comp_row["event_id"])
        try:
            payload = json.loads(comp_row["payload_json"] or "{}")
        except Exception:
            payload = {}
        cutoff = payload.get("last_call_rowid") if isinstance(payload, dict) else None
        if type(cutoff) is not int or cutoff < 0:
            # Unknown compaction cutoff -> fail safe to full immediately!
            return set(), None, None
        min_call_rowid = cutoff

    valid = set(v62_sources.receipt_turns(conn, run_id, thread_id, turn_id)) | {turn_id}
    try:
        rows = conn.execute(
            """SELECT rowid, event_id, turn_id, state
               FROM p0_root_deliveries
               WHERE run_id=? AND thread_id=? AND method='turn/start'
               ORDER BY rowid""",
            (run_id, thread_id),
        ).fetchall()
    except Exception:
        return valid, min_call_rowid, min_event_id
    cur_idx = None
    for idx, drow in enumerate(rows):
        if drow["turn_id"] == turn_id and drow["state"] == "acknowledged":
            cur_idx = idx
            break
    if cur_idx is None:
        return valid, min_call_rowid, min_event_id
    seq_prefixes = ("start:", "lead_turn:", "module_turn:", "guidance:", "resume:")
    for drow in rows[: cur_idx + 1]:
        ev_id = str(drow["event_id"] or "")
        if drow["state"] == "acknowledged" and drow["turn_id"] and ev_id.startswith(seq_prefixes):
            valid.add(drow["turn_id"])
    return valid, min_call_rowid, min_event_id


def project_context_delta(
    conn,
    row,
    turn_id,
    full_out,
    *,
    force_full=False,
    always_full_keys=(),
    full_context_via="gx_task_context(full=true)",
):
    """Return a baseline-confirmed top-level key delta when strictly smaller and safe; else full_out.

    Safety invariants:
    - Never activates on force_full=True, topic_page/objects_page views, or non-harness scopes.
    - Cuts off ALL pre-compaction/pre-revert baselines via BOTH `min_call_rowid` and monotonic
      `events.event_id > min_event_id` (catching `last_call_rowid == 0` and mid-delivery compaction!).
    - Reconstructs prior key hashes across acknowledged post-compaction `gx_task_context` calls on
      `(run_id, thread_id, scope, module_instance_id)`; when no valid prior call exists yet, seeds
      ONLY from the current turn's unique confirmed `turn/start` brief (`baseline_delivery_id`, NEVER
      `turn/steer`, `resume:`, `wake:`, `human:`, or `sending`).
    - Keeps exact original top-level key names (replacing unchanged bulky keys with compact
      {'unchanged': True, 'sha256': <16-hex>} only when strictly smaller).
    - Keys in `always_full_keys` (e.g. explicitly requested `operations`) are never folded.
    - Emits delta ONLY when canonical UTF-8 byte length is strictly smaller than full_out.
    """
    if force_full or not isinstance(full_out, dict):
        return full_out
    if full_out.get("context_view") in ("topic_page", "objects_page"):
        return full_out
    if not harness_policy.enabled(full_out):
        return full_out
    run_id, tid = row["run_id"], row["thread_id"]
    cur_scope = full_out.get("scope")
    cur_mod_id = full_out.get("module_instance_id")
    # Confirmed native context generation: current turn plus acknowledged continuous post-compaction turns.
    try:
        valid_turns, min_call_rowid, min_event_id = _confirmed_context_lineage(conn, run_id, tid, turn_id)
    except Exception:
        return full_out
    if not valid_turns or min_call_rowid is None or min_event_id is None:
        return full_out
    anchors = _delivery_anchors_for_thread(conn, run_id, tid, need_values=False, min_event_id=min_event_id)
    replay = replay_context_delta_chain(
        conn,
        run_id,
        tid,
        min_call_rowid=min_call_rowid,
        valid_turns=valid_turns,
        filter_scope=cur_scope,
        filter_module_instance_id=cur_mod_id,
        delivery_anchors=anchors,
        track_values=False,
    )
    baseline_hashes = replay["final_hashes"]
    last_call_id = replay["last_call_id"]
    baseline_delivery_id = None
    if not baseline_hashes or last_call_id is None:
        # First-call turn/start-only seeding (never steer/resume/wake/human/sending)
        seeded = _verified_turn_start_brief_anchor(
            conn, row, turn_id, cur_scope, cur_mod_id, min_event_id=min_event_id,
        )
        if seeded is None:
            return full_out
        baseline_delivery_id, baseline_hashes = seeded
        last_call_id = None

    full_bytes = len(ids.canonical_json(full_out).encode("utf-8"))
    delta = {
        "context_mode": "delta",
        **(
            {"baseline_call_id": last_call_id}
            if last_call_id is not None
            else {"baseline_delivery_id": baseline_delivery_id}
        ),
        "full_context_via": full_context_via,
    }
    keep_full = _CONTEXT_DELTA_ALWAYS_FULL | frozenset(always_full_keys or ())
    omitted_any = False
    for k, v in full_out.items():
        cur_sha = _canonical_sha256(v)
        prev_h = baseline_hashes.get(k)
        if k in keep_full or not (isinstance(prev_h, str) and (prev_h == cur_sha or cur_sha.startswith(prev_h))):
            delta[k] = v
        else:
            marker = {"unchanged": True, "sha256": cur_sha[:16]}
            if len(ids.canonical_json(marker).encode("utf-8")) < len(ids.canonical_json(v).encode("utf-8")):
                delta[k] = marker
                omitted_any = True
            else:
                delta[k] = v
    if not omitted_any:
        return full_out
    delta_bytes = len(ids.canonical_json(delta).encode("utf-8"))
    return delta if delta_bytes < full_bytes else full_out


def task_refs(conn, row):
    scope = conn.execute("SELECT visible_refs_json FROM v6_decision_tasks WHERE task_id=? AND run_id=?",
                         (row["task_id"], row["run_id"])).fetchone()
    if not scope:
        raise ScopeDenied("The native task has no frozen decision scope")
    return json.loads(scope["visible_refs_json"])


def record_call(conn, p, *, task_id=None, lease_id=None):
    # Foreign keys bind this public request to the actual Root. Keep no transport
    # headers, secrets, hidden reasoning or unrelated model events.
    request = {k: p[k] for k in ("threadId", "turnId", "callId", "tool", "arguments")}
    if p.get("namespace"):
        request["namespace"] = p["namespace"]
    if task_id is not None:
        request["task_id"] = task_id
    if lease_id is not None:
        request["lease_id"] = lease_id
    conn.execute("INSERT INTO p0_v6_native_calls VALUES(?,?,?,?)",
                 (p["threadId"], p["callId"], p["turnId"], ids.canonical_json(request)))


def _replay_saved(roots, tool, receipt, turn, request_sha):
    res = saved_result(receipt, turn, request_sha)
    from . import project_drafts, python_transform
    project_drafts.check_live_receipt(roots.conn, roots.run_id, tool, res)
    python_transform.check_live_receipt(roots.conn, roots.run_id, tool, res, recipient=receipt["thread_id"])
    return res


def saved_result(receipt, turn, request_sha):
    if receipt["turn_id"] != turn or receipt["request_sha"] != request_sha:
        raise ScopeDenied("Conflicting research callback identifier")
    result = json.loads(receipt["result_json"])
    if refusal := result.get("decision_refusal"):
        error = BY_CODE[refusal["code"]](refusal["message"], details=refusal.get("details"))
        if "retryable" in refusal:
            error.retryable = refusal["retryable"]
        if "suggested_recovery" in refusal:
            error.suggested_recovery = refusal["suggested_recovery"]
        raise error
    return result


def execute_workspace_tool(
    roots,
    parent_row,
    tool,
    args,
    *,
    thread,
    turn,
    call_id,
    raw_args=None,
    raw_p=None,
    is_child=False,
    child_verify=None,
):
    """Shared Phase 24 workstation tool executor for Roots and direct native subagents.

    Runs shell execution, Clash-proxied fetch, and plugin submission strictly OUTSIDE any SQLite
    write transaction, then commits receipts and grants newly produced refs in a short transaction.
    For native children (`is_child=True`), receipts are stored under the registered parent thread
    using a child-scoped key (`child:<tid>:<turn>:<call_id>`) to honor `p0_root_calls` FK while
    preserving the real child thread as `actor` and deterministic `op_id`.
    """
    from . import workspace_objects, workspace_steps, workstation

    if roots.conn.in_transaction:
        raise RuntimeError("Execute workstation tools outside the GX SQLite writer")

    effective_args = args if isinstance(args, dict) else {}
    req_sha = ids.sha256_of_obj([tool, effective_args if raw_args is None else raw_args])
    receipt_thread = parent_row["thread_id"] if is_child else thread
    receipt_call_id = f"child:{thread}:{turn}:{call_id}" if is_child else call_id
    receipt_turn = (
        roots.active_turns.get(parent_row["thread_id"]) or turn
        if is_child
        else turn
    )

    if is_child:
        existing = roots.conn.execute(
            "SELECT * FROM p0_root_calls WHERE thread_id=? AND call_id=?",
            (receipt_thread, receipt_call_id),
        ).fetchone()
        if existing is not None:
            return saved_result(existing, receipt_turn, req_sha)

    pkt = brief(parent_row)
    scope = str(pkt.get("scope") or "run")
    blind = workspace_objects.is_blind_seat(
        conn=roots.conn, run_id=roots.run_id, scope=scope, packet=pkt, seat=parent_row,
    )
    seat_refs = tuple(task_refs(roots.conn, parent_row))
    blind_refs = seat_refs if blind else ()
    ws = roots.workstation_session(scope=scope, blind=blind, blind_refs=blind_refs, actor=thread)

    if tool == workstation.EXEC_TOOL:
        answer = ws.exec_command(
            effective_args.get("command", ""),
            cwd=effective_args.get("cwd"),
            timeout_s=effective_args.get("timeout_s", 300),
            seal_outputs=effective_args.get("seal_outputs") or (),
            input_refs=effective_args.get("input_refs") or (),
        )
    elif tool == workstation.FETCH_TOOL:
        answer = workstation.fetch_url(
            roots.conn,
            roots.run_id,
            effective_args.get("url", ""),
            root_dir=ws.root_dir,
            actor=thread,
            output=effective_args.get("output"),
            blind=blind,
            blind_refs=blind_refs,
            wrap_network_errors=True,
        )
        ws._apply_projection_acl()
    else:
        raw_op_id = effective_args.get("op_id")
        det_op_id = (
            raw_op_id.strip()
            if isinstance(raw_op_id, str) and raw_op_id.strip()
            else "wsop_" + ids.sha256_of_obj([thread, turn, call_id])[:16]
        )
        answer = workspace_steps.submit_step(
            roots.conn,
            roots.run_id,
            capability=effective_args.get("capability", ""),
            provider=effective_args.get("provider"),
            inputs=effective_args.get("inputs"),
            parameters=effective_args.get("parameters"),
            op_id=det_op_id,
            question=effective_args.get("question"),
            actor=thread,
            scope=scope,
            root_dir=ws.root_dir,
            blind=blind,
            blind_refs=blind_refs,
            authorized_refs=seat_refs,
            wait=bool(effective_args.get("wait", False)),
            timeout_s=float(effective_args.get("timeout_s", 3600.0)),
        )
        ws._apply_projection_acl()

    new_refs = []
    if isinstance(answer, dict):
        if isinstance(answer.get("artifact_ref"), str):
            new_refs.append(answer["artifact_ref"])
        for nr in answer.get("rpc_artifact_refs") or ():
            if isinstance(nr, str):
                new_refs.append(nr)
        for item in answer.get("sealed_outputs") or ():
            if isinstance(item, dict) and isinstance(item.get("artifact_ref"), str):
                new_refs.append(item["artifact_ref"])
        for item in (answer.get("outputs") or {}).values() if isinstance(answer.get("outputs"), dict) else ():
            if isinstance(item, dict) and isinstance(item.get("artifact_ref"), str):
                new_refs.append(item["artifact_ref"])
    uniq_new_refs = list(dict.fromkeys(new_refs))

    redacted_args = dict(effective_args)
    if tool == workstation.EXEC_TOOL:
        redacted_args = {
            "command_sha256": hashlib.sha256(str(effective_args.get("command", "")).encode("utf-8")).hexdigest(),
            **({"cwd": effective_args["cwd"]} if isinstance(effective_args.get("cwd"), str) else {}),
        }
    elif tool == workstation.FETCH_TOOL:
        redacted_args = {
            "url": workstation.redact_url(str(effective_args.get("url", ""))),
            **({"output": effective_args["output"]} if isinstance(effective_args.get("output"), str) else {}),
        }
    if is_child:
        redacted_args = {**redacted_args, "_child_thread_id": thread, "_child_turn_id": turn, "_child_call_id": call_id}

    redacted_p = dict(raw_p) if raw_p is not None else {
        "threadId": receipt_thread,
        "turnId": receipt_turn,
        "callId": receipt_call_id,
        "tool": tool,
    }
    redacted_p["threadId"] = receipt_thread
    redacted_p["turnId"] = receipt_turn
    redacted_p["callId"] = receipt_call_id
    redacted_p["arguments"] = redacted_args

    with store.transaction(roots.conn, transaction_owner="NativeRoot", operation="workspace_tool_receipt", run_id=roots.run_id):
        if child_verify is not None:
            _, parent_row = child_verify()
            receipt_thread = parent_row["thread_id"]
            redacted_p["threadId"] = receipt_thread
        existing = roots.conn.execute(
            "SELECT * FROM p0_root_calls WHERE thread_id=? AND call_id=?",
            (receipt_thread, receipt_call_id),
        ).fetchone()
        if existing:
            return saved_result(existing, receipt_turn, req_sha) if is_child else _replay_saved(roots, tool, existing, turn, req_sha)
        if uniq_new_refs:
            roots._allow_refs(parent_row["root_key"], uniq_new_refs)
            trow = roots.conn.execute(
                "SELECT visible_refs_json FROM v6_decision_tasks WHERE task_id=? AND run_id=?",
                (parent_row["task_id"], roots.run_id),
            ).fetchone()
            if trow is not None:
                cur_vis = json.loads(trow["visible_refs_json"] or "[]")
                seen_vis = set(cur_vis)
                added = [r for r in uniq_new_refs if r not in seen_vis]
                if added:
                    cur_vis.extend(added)
                    roots.conn.execute(
                        "UPDATE v6_decision_tasks SET visible_refs_json=? WHERE task_id=? AND run_id=?",
                        (ids.canonical_json(cur_vis), parent_row["task_id"], roots.run_id),
                    )
        record_call(
            roots.conn,
            redacted_p,
            task_id=parent_row["task_id"],
            lease_id=parent_row["lease_id"],
        )
        roots.conn.execute(
            "INSERT INTO p0_root_calls VALUES(?,?,?,?,?)",
            (receipt_thread, receipt_call_id, receipt_turn, req_sha, ids.canonical_json(answer)),
        )
    return answer


@registry.native_goal_tool(research_closeout.LINK)
@registry.native_goal_tool(v6_recipes.WATCH)
@registry.native_goal_tool(v6_recipes.SAVE)
@registry.native_goal_tool(v6_recipes.INSTANTIATE)
@registry.native_goal_tool(v62_native.OPEN)
@registry.native_goal_tool(v62_native.REPORT)
@registry.native_goal_tool(v62_native.CANCEL)
@registry.native_goal_tool("gx_select_capability")
@registry.native_goal_tool(v62_native.QUERY)
@registry.native_goal_tool(v62_native.PROPOSE_SKILL)
@registry.native_goal_tool(DECIDE)
@registry.native_goal_tool(STAGE)
@registry.native_goal_tool(DELEGATE)
def call(roots, p):
    from .v6_decisions import GraphAdvanced
    original = None
    try:
        while True:
            try:
                return _call(roots, p, original)
            except GraphAdvanced as advanced:
                # The SQLite writer has rolled back. Revalidate the very same native
                # call against the new graph, including subject and evidence conflicts.
                original = original or advanced.original
    except (BudgetExceeded, HoldActive, LeaseExpired, ResourceDenied, SchemaInvalid, ScopeDenied, StaleRevision) as error:
        tool = p["tool"]
        if tool not in REVISION_TOOLS or not v621_policy.science_execution(roots.conn, roots.run_id):
            raise
        # Only an actual assigned callback can produce an operator decision-attempt receipt.
        row = roots._binding(p["threadId"])
        if (not row or not assigned(row) or tool not in json.loads(row["tool_names_json"]) or
                not roots.conn.execute("""SELECT 1 FROM p0_root_deliveries
                    WHERE run_id=? AND thread_id=? AND turn_id=? AND state='acknowledged' AND method='turn/start'""",
                    (roots.run_id, p["threadId"], p["turnId"])).fetchone()):
            raise
        key = ids.sha256_of_obj([tool, p["arguments"]])
        replay = remember_refusal(roots, p, key, error, publish=True)
        if replay is not None:
            return replay
        raise


def _call(roots, p, original=None):
    from . import v6_decisions
    from .roots import require_binding

    thread, turn, call_id, tool, args = (p[k] for k in ("threadId", "turnId", "callId", "tool", "arguments"))
    row = roots._binding(thread)
    if not row or not assigned(row) or tool not in json.loads(row["tool_names_json"]):
        raise ScopeDenied("This native thread has no delegated Scientific Lead tool")
    if tool == CLOSE and not _offers_run_close(brief(row)):
        raise ScopeDenied("Only the Run Lead can submit this closing decision")
    raw_args = args
    if tool == DECIDE and (set(args) != {"decision"} or not isinstance(args.get("decision"), dict)):
        # Unambiguously accept a flat top-level decision object when it carries zero unknown
        # keys and includes at least one core decision field; reject conflicting/unknown wrappers.
        wrapped = None
        if isinstance(args, dict) and args and "decision" not in args:
            from . import v6_graph
            allowed_keys = set(v6_graph.decision_schema().get("properties", ())) | {
                "request_diagnostic_help", "disposition", "affected_scope", "comparison_id",
                "stop_reason", "report_presentation", "claim_revisions", "closeout_evidence_table",
                "approve_nodes", "pi_questions", "pi_dispositions", "adopted_governing_versions",
                "working_plan", "working_plan_revision", "pi_method_scope", "hypothesis_relations",
                "metric_refs", "comparison_plan", "observation_equivalences",
            }
            if set(args) <= allowed_keys and ({"ops", "rationale", "mode"} & set(args)):
                wrapped = {"decision": dict(args)}
        if wrapped is not None:
            args = wrapped
        else:
            raise SchemaInvalid("Submit a single decision object; GX supplies the native identity and base",
                                details={"reason": "DECISION_OBJECT_REQUIRED", "field": "decision"})

    receipt = roots.conn.execute("SELECT * FROM p0_root_calls WHERE thread_id=? AND call_id=?",
                                 (thread, call_id)).fetchone()
    request_sha = ids.sha256_of_obj([tool, raw_args])
    from . import module_guidance
    if receipt and tool in (research_closeout.LINK, *REVISION_TOOLS, DELEGATE, v62_native.OPEN, v62_native.REPORT, v62_native.CANCEL, module_guidance.REQUEST_TOOL, module_guidance.REPLY_TOOL):
        return saved_result(receipt, turn, request_sha)
    # Delegations and reports may be redelivered with a new call ID after
    # release. Their owners verify the original task, lease, thread, turn and
    # exact payload on replay, and the current live binding on first use.
    if tool not in (v62_native.OPEN, v62_native.REPORT):
        if roots.active_turns.get(thread) != turn:
            raise ScopeDenied("A new decision requires the active official Root turn")
        row = require_binding(roots.conn, roots.run_id, thread)
    if receipt:
        packet = brief(row)
        if tool in v62_native.SOURCE_TOOLS or tool == v62_native.PROPOSE_SKILL:
            v62_native.authorize_source(roots, row, p)
        elif v62_native.module_scope(packet):
            v62_native.authorize_read(roots.conn, row, packet, tool, turn)
        return _replay_saved(roots, tool, receipt, turn, request_sha)

    from . import research_window
    window = research_window.for_run(roots.conn, roots.run_id)
    research_window.require_completion(window)
    identity = dict(run_id=roots.run_id, task_id=row["task_id"], lease_id=row["lease_id"],
                    thread_id=thread, turn_id=turn, call_id=call_id)
    if roots.conn.in_transaction:
        raise RuntimeError("Prepare scientific decisions outside the GX writer")
    if tool == CLOSE:
        # Only the decision owner sees the expansion. Receipts and replay keep the native name and arguments.
        tool, args = DECIDE, {"decision": _close_decision(args)}
    deferred_pi_quantities_error = None
    if tool in (v6_recipes.SAVE, v6_recipes.INSTANTIATE, v6_recipes.WATCH, v62_native.OPEN, v62_native.REPORT, v62_native.CANCEL, v62_native.QUERY, v62_native.PROPOSE_SKILL):
        packet_for_spec = brief(row)
        if tool == v62_native.REPORT:
            spec = v62_native.report_tool(packet_for_spec)
        elif tool == v62_native.QUERY:
            if "slice_steps" in args:
                if {"pi_method_scope", "pi_quantities", "working_plan"}.intersection(args):
                    raise SchemaInvalid("Read-only slice_steps requests cannot be combined with working_plan or PI scope writes",
                                        details={"reason": "invalid_slice_steps", "field": "slice_steps"})
                if not isinstance(args.get("reference"), str) or not args["reference"].strip():
                    raise SchemaInvalid("slice_steps requires an exact non-empty recipe reference",
                                        details={"reason": "invalid_slice_steps", "field": "reference"})
            if {"pi_method_scope", "pi_quantities", "working_plan"}.intersection(args) and packet_for_spec.get("scope") != "run":
                raise ScopeDenied("Only the Run Lead may update working_plan or interpret PI method scope")
            spec = v62_native.query_tool(packet_for_spec)
        elif tool == v62_native.OPEN:
            spec = _open_tool_with_seat(v62_native.open_tool(packet_for_spec))
        elif tool == v6_recipes.INSTANTIATE:
            spec = _instantiate_tool(packet_for_spec)
        elif tool == v6_recipes.SAVE:
            spec = _save_recipe_tool(packet_for_spec)
        else:
            spec = contracts.native_goal_tool_spec(tool)
        failures = schema.validate(args, spec["inputSchema"])
        if (failures and tool == v62_native.QUERY and "pi_quantities" in args
                and packet_for_spec.get("scope") == "run" and harness_policy.enabled(packet_for_spec)):
            query_only_args = {k: v for k, v in args.items() if k != "pi_quantities"}
            if not schema.validate(query_only_args, spec["inputSchema"]):
                deferred_pi_quantities_error = {
                    "code": "SCHEMA_INVALID",
                    "message": "pi_quantities not written (validation failed; catalog query succeeded): " + ", ".join(failures),
                    "details": {"reason": "invalid_pi_quantity", "field": "pi_quantities"},
                    "rolled_back": True,
                    "rollback_scope": "pi_quantities_only",
                }
                args = query_only_args
                failures = []
        if failures:
            allowed = sorted((spec["inputSchema"].get("properties") or {}).keys())
            unknown = sorted(args.keys() - set(allowed)) if isinstance(args, dict) else []
            details = {"category": "module_report_structure"} if tool == v62_native.REPORT else {
                "reason": "invalid_parameter",
                "allowed_keys": allowed,
                **({"field": unknown[0], "unknown_keys": unknown} if unknown else {}),
            }
            msg = "Invalid arguments to " + tool + ": " + ", ".join(failures)
            if tool in (v62_native.OPEN, v62_native.REPORT):
                from . import fault_triage
                t_row = roots.conn.execute(
                    "SELECT goal_version, scope FROM v6_decision_tasks WHERE task_id=?", (row["task_id"],)
                ).fetchone()
                if t_row is not None:
                    action_key = (
                        "gx_open_module"
                        if tool == v62_native.OPEN
                        else f"gx_submit_module_report:{t_row['scope']}"
                    )
                    cause_key = (
                        "open_module_format_error"
                        if tool == v62_native.OPEN
                        else "module_report_format_error"
                    )
                    fault_triage.record_decision_refusal(
                        roots.conn,
                        run_id=roots.run_id,
                        goal_version=int(t_row["goal_version"]),
                        scope=str(t_row["scope"]),
                        action_key=action_key,
                        cause_key=cause_key,
                        attempt_sha=request_sha,
                        call_id=call_id,
                        turn_id=p["turnId"],
                        task_id=row["task_id"],
                        message=msg,
                        auto_wake_before_exhaustion=False,
                    )
            raise SchemaInvalid(msg, details=details)
    if tool == v62_native.QUERY:
        from . import catalog_index, catalog_survey
        opted_in = roots.conn.execute("SELECT json_extract(inputs_json,'$.inputs.discovery_policy') "
                                      "FROM runs WHERE run_id=?", (roots.run_id,)).fetchone()
        if opted_in and opted_in[0] == catalog_survey.POLICY:
            catalog_index.prewarm_for_query(roots.conn, roots.run_id, args)
            from . import catalog_resources
            for name in catalog_resources.REFERENCE_FILES:
                catalog_resources.reference_index(name)
    prepared = None
    if tool == "gx_select_capability":
        from . import capability_views
        packet = brief(row)
        failures = schema.validate(args, contracts.native_goal_tool_spec(tool)["inputSchema"])
        if failures:
            raise SchemaInvalid("Invalid capability selection: " + ", ".join(failures))
        if v62_native.module_scope(packet):
            from . import module_methods
            selected_descriptor = module_methods.prepare(roots.conn, identity, args, packet, row)
        else:
            chosen = capability_views.active_options(roots.conn, roots.run_id, json.loads(roots.conn.execute(
                "SELECT inputs_json FROM runs WHERE run_id=?", (roots.run_id,)
            ).fetchone()[0])["inputs"])
            if packet.get("scope") != "run" or args["method"] not in chosen:
                raise ScopeDenied("This method selection exceeds the PI's choices for this Goal")
            choice = chosen[args["method"]]
            answer = capability_views.change(roots.conn, roots.run_id, **{args["action"]:args["method"]},
                provider=choice.get("provider"), expected_digest=choice["digest"], expected_revision=args["revision"],
                expected_provider_digest=choice.get("provider_digest"),
                request_id=ids.sha256_of_obj([thread, turn, call_id]), actor=thread,
                authority=lambda: v6_claims.active_context(roots.conn, roots.run_id, row["task_id"], row["lease_id"],
                    roots.conn.execute("SELECT context_ref FROM v6_decision_tasks WHERE task_id=?",
                                       (row["task_id"],)).fetchone()[0], thread, turn))
            if args.get("action") == "enable" and not roots.conn.in_transaction:
                try:
                    from ..capabilities import registry as cap_registry, science_sites
                    m_env = cap_registry.candidate(roots.conn, args["method"])["manifest"].get("env_id")
                    if m_env:
                        science_sites.ensure_registered(roots.conn, m_env, actor="gx-env-auto")
                except Exception:
                    pass
            if args["action"] == "enable":
                from . import pi_method_scope
                if advisories := pi_method_scope.advisory_for_capabilities(roots.conn, roots.run_id, [args["method"]]):
                    answer = {**answer, "working_plan_advisory": advisories}
    elif tool == DECIDE:
        try:
            prepared = v6_decisions.prepare(roots.conn, **identity, decision=args["decision"])
            prepared = v6_decisions.preserve_premises(prepared, original)
        except StaleRevision as exc:
            if exc.details.get("reason") == "lead_graph_conflict":
                replay = remember_refusal(roots, p, request_sha, exc, conflicted_lead=identity,
                                          publish=v621_policy.science_execution(roots.conn, roots.run_id))
                if replay is not None:
                    return replay
            else:
                v6_decisions.reconsider_module_conflict(roots.conn, identity, exc)
            raise
        except (BudgetExceeded, SchemaInvalid) as exc:
            if not v621_policy.science_execution(roots.conn, roots.run_id):
                remember_refusal(roots, p, request_sha, exc)
            elif isinstance(exc, SchemaInvalid):
                _explain_wait_refusal(row, args["decision"], exc)
            raise
    elif tool == v62_native.OPEN:
        from . import fault_triage, v62_modules
        try:
            prepared = v62_modules.prepare_open(roots.conn, **identity, payload=args)
        except SchemaInvalid as exc:
            t_row = roots.conn.execute(
                "SELECT goal_version, scope FROM v6_decision_tasks WHERE task_id=?", (row["task_id"],)
            ).fetchone()
            if t_row is not None:
                fault_triage.record_decision_refusal(
                    roots.conn,
                    run_id=roots.run_id,
                    goal_version=int(t_row["goal_version"]),
                    scope=str(t_row["scope"]),
                    action_key="gx_open_module",
                    cause_key=str((exc.details or {}).get("reason") or "open_module_format_error"),
                    attempt_sha=request_sha,
                    call_id=call_id,
                    turn_id=p["turnId"],
                    task_id=row["task_id"],
                    message=exc.message,
                    auto_wake_before_exhaustion=False,
                )
            raise
    elif tool == v62_native.REPORT:
        from . import fault_triage, v62_reports
        try:
            prepared = v62_reports.prepare_report(roots.conn, **identity, payload=args)
        except SchemaInvalid as exc:
            t_row = roots.conn.execute(
                "SELECT goal_version, scope FROM v6_decision_tasks WHERE task_id=?", (row["task_id"],)
            ).fetchone()
            if t_row is not None:
                fault_triage.record_decision_refusal(
                    roots.conn,
                    run_id=roots.run_id,
                    goal_version=int(t_row["goal_version"]),
                    scope=str(t_row["scope"]),
                    action_key=f"gx_submit_module_report:{t_row['scope']}",
                    cause_key=str((exc.details or {}).get("reason") or "module_report_format_error"),
                    attempt_sha=request_sha,
                    call_id=call_id,
                    turn_id=p["turnId"],
                    task_id=row["task_id"],
                    message=exc.message,
                    auto_wake_before_exhaustion=False,
                )
            raise
    elif tool == v6_recipes.WATCH:
        v6_recipes.authorize(roots.conn, identity, tool, args)
    elif tool in (v6_recipes.SAVE, v6_recipes.INSTANTIATE):
        recipe_task = v6_recipes.authorize(roots.conn, identity, tool, args)
        if tool == v6_recipes.SAVE:
            prepared = v6_recipes.prepare(roots.conn, roots.run_id, args)
        else:
            from . import python_transform as _pt_inst, workspace_objects as _ws_inst
            snap_seq = json.loads(recipe_task["snapshot_json"] or "{}").get("snapshot_head_seq")
            inst_vis_refs = (
                _pt_inst.task_input_refs(roots.conn, recipe_task)
                | {o["artifact_ref"] for o in _ws_inst.shared_run_objects(roots.conn, roots.run_id, include_retracted=False)}
                if _workspace_api_enabled(roots.conn, roots.run_id)
                else set(json.loads(recipe_task["visible_refs_json"]))
            )
            answer = v6_recipes.instantiate(
                roots.conn,
                roots.run_id,
                args,
                visible_refs=inst_vis_refs,
                as_of_seq=int(snap_seq) if type(snap_seq) is int else None,
            )
    elif tool == research_closeout.LINK:
        failures = schema.validate(args, contracts.native_goal_tool_spec(research_closeout.LINK)["inputSchema"])
        if failures:
            raise SchemaInvalid("Invalid core material nomination: " + ", ".join(failures))
        _, task, _, _ = v6_decisions.authority(roots.conn, **{k:v for k,v in identity.items() if k != "call_id"})
        nomination = research_closeout.prepare_nomination(roots.conn, task, args)
    elif tool == DELEGATE:
        prepared = v6_delegation.prepare(roots.conn, **identity, payload=args)
    elif tool == "gx_python_transform":
        from . import python_transform
        prepared = python_transform.prepare(roots.conn, **identity, args=args)
    elif tool in ("gx_exec", "gx_fetch", "gx_run_step"):
        return execute_workspace_tool(
            roots,
            row,
            tool,
            args,
            thread=thread,
            turn=turn,
            call_id=call_id,
            raw_args=raw_args,
            raw_p=p,
        )
    elif tool == STAGE:
        task = roots.conn.execute("SELECT context_ref FROM v6_decision_tasks WHERE task_id=?", (row["task_id"],)).fetchone()
        answer = v6_claims.stage(roots.conn, **identity, context_ref=task[0], payload=args,
                                 allowed_refs=task_refs(roots.conn, row))
    elif tool == module_guidance.REPLY_TOOL:
        prepared = module_guidance.prepare_reply(roots.conn, run_id=roots.run_id, payload=args)
    elif tool == "gx_flag_counterevidence":
        pass
    elif tool not in (v62_native.CANCEL, v62_native.QUERY, v62_native.PROPOSE_SKILL, "gx_select_capability",
                      module_guidance.REQUEST_TOOL, module_guidance.REPLY_TOOL) and tool not in v62_native.SOURCE_TOOLS:
        task = roots.conn.execute("SELECT context_ref FROM v6_decision_tasks WHERE task_id=?", (row["task_id"],)).fetchone()
        answer = v6_method_context.call_tool(roots.conn, tool, args, context_ref=task[0], **identity)

    pre_rsi_hints = []
    pre_rsi_meta = None
    if tool == v62_native.QUERY and isinstance(args.get("reference"), str) and args["reference"].strip():
        try:
            from . import cross_run_rsi, upgrade_flags
            rsi_pol = upgrade_flags.rsi_rollout_policy(roots.conn, roots.run_id)
            if rsi_pol.get("enabled") and rsi_pol.get("site_db_path"):
                pkt_pre = catalog_query_packet(roots.conn, row)
                mats_pre = (
                    (pkt_pre.get("catalog_discovery") or {}).get("available_inputs")
                    or pkt_pre.get("materials")
                    or ()
                )
                conds_pre = cross_run_rsi.infer_input_conditions_from_materials(roots.conn, roots.run_id, mats_pre)
                cur_ev_row = roots.conn.execute(
                    "SELECT COALESCE(MAX(event_id), 0) FROM events WHERE run_id=?", (roots.run_id,)
                ).fetchone()
                cur_ev_seq = int(cur_ev_row[0]) if cur_ev_row else 0
                ref_cap = args["reference"].strip()
                seat_scope_pre = str(pkt_pre.get("scope") or "run")
                # Preview matching hints WITHOUT premature displayed_to_seat=1 writes; exposures are recorded
                # post-commit strictly from the actual receipt returned to the model.
                match_res = cross_run_rsi.SiteRsiStore(rsi_pol["site_db_path"]).match_hints_for_seat(
                    run_id=roots.run_id,
                    task_ref=str(row["task_id"]),
                    seat_scope=seat_scope_pre,
                    capability_version=ref_cap,
                    resolved_capability=ref_cap,
                    exposure_event_seq=cur_ev_seq,
                    input_conditions=conds_pre,
                    rollout_policy=rsi_pol,
                    record_exposures=False,
                )
                pre_rsi_hints = list(match_res.get("hints") or ())
                pre_rsi_meta = {
                    "site_db_path": rsi_pol["site_db_path"],
                    "rsi_pol": rsi_pol,
                    "task_ref": str(row["task_id"]),
                    "seat_scope": seat_scope_pre,
                    "ref_cap": ref_cap,
                    "cur_ev_seq": cur_ev_seq,
                    "conds": conds_pre,
                }
        except Exception:
            pre_rsi_hints = []
            pre_rsi_meta = None

    try:
        if (tool in (v62_native.OPEN, v62_native.REPORT)
                and not isinstance(prepared, dict) and roots.active_turns.get(thread) != turn):
            raise ScopeDenied("A new delegation or report requires the active official Root turn")

        adoptions = []
        recipe_action = (
            (tool == v62_native.OPEN and str(args.get("operation_key") or "").startswith("recipe-"))
            or (tool == DECIDE and any(op.get("recipe_decision") for op in args["decision"].get("ops", [])))
            or (tool == v6_recipes.INSTANTIATE and args.get("adopt"))
        )
        if recipe_action and harness_policy.current(roots.conn, roots.run_id):
            from . import recipe_instances
            version = brief(row)["goal_version"]
            if tool == v6_recipes.INSTANTIATE:
                adoptions = [recipe_instances.prepare(roots.conn, roots.run_id, version, args)]
            elif tool == v62_native.OPEN or not v62_native.module_scope(brief(row)):
                adoptions = recipe_instances.pending_adoptions(roots.conn,roots.run_id,version,tool,args)

        if tool in v62_native.SOURCE_TOOLS and isinstance(args.get("source_ref"), str):
            from . import v62_sources
            src_pkt = brief(row)
            v62_sources.prepare_source_index(
                roots.conn,
                roots.run_id,
                args["source_ref"],
                scope=str(src_pkt.get("scope") or "run"),
                module=v62_native.module_scope(src_pkt),
                packet=src_pkt,
            )

        with store.transaction(roots.conn, transaction_owner="ScientificLead", operation="native_receipt", run_id=roots.run_id):
            # A second connection may have landed the same official call during preparation.
            existing = roots.conn.execute("SELECT * FROM p0_root_calls WHERE thread_id=? AND call_id=?",
                                          (thread, call_id)).fetchone()
            if existing:
                return _replay_saved(roots, tool, existing, turn, request_sha)
            research_window.require_completion(window)
            if tool == DECIDE:
                answer = v6_decisions.commit(roots.conn, prepared)
                if answer.get("outcome") not in research_closeout.REMINDERS:
                    roots.terminal_products.record(thread, turn, call_id, "GX_ACCEPTED")
                    roots.delivery.enqueue_ended_child_interrupts(row["task_id"], row["attempt"], thread_id=thread)
                    if v621_policy.science_execution(roots.conn, roots.run_id):
                        _submission_event(roots, p, accepted=answer["event_id"])
            elif tool == research_closeout.LINK:
                _, task, _, _ = v6_decisions.authority(roots.conn, **{k:v for k,v in identity.items() if k != "call_id"})
                answer = research_closeout.nominate(roots.conn, task, thread, nomination)
            elif tool == "gx_select_capability" and v62_native.module_scope(packet):
                answer = module_methods.commit(roots.conn, identity, args, packet, row, selected_descriptor)
            elif tool == v62_native.OPEN:
                answer = v62_modules.commit_open(roots.conn, prepared)
            elif tool == v6_recipes.WATCH:
                from . import research_joins
                v6_recipes.authorize(roots.conn, identity, tool, args)
                snap_row = roots.conn.execute(
                    "SELECT c.snapshot_json FROM research_contexts c JOIN v6_decision_tasks t USING(context_ref) "
                    "WHERE t.task_id=?",
                    (row["task_id"],),
                ).fetchone()
                join_snap = json.loads(snap_row[0]) if snap_row else brief(row)
                answer = research_joins.register(roots.conn, roots.run_id, args, brief_snapshot=join_snap)
            elif tool in (v6_recipes.SAVE, v6_recipes.INSTANTIATE):
                v6_recipes.authorize(roots.conn, identity, tool, args)
                if tool == v6_recipes.SAVE:
                    answer = v6_recipes.publish(roots.conn, roots.run_id, *prepared)
            elif tool == v62_native.REPORT:
                answer = v62_reports.commit_report(roots.conn, prepared)
                if answer["author"]["call_id"] == call_id:
                    roots.terminal_products.record(thread, turn, call_id, "GX_ACCEPTED")
                    roots.delivery.enqueue_ended_child_interrupts(row["task_id"], row["attempt"], thread_id=thread)
            elif tool == "gx_flag_counterevidence":
                from . import v62_reports
                packet = brief(require_binding(roots.conn, roots.run_id, thread))
                actor_kind = "module" if v62_native.module_scope(packet) else "lead"
                answer = v62_reports.flag_counterevidence(
                    roots.conn,
                    run_id=roots.run_id,
                    actor_thread_id=thread,
                    actor_kind=actor_kind,
                    parent_root=row,
                    parent_turn_id=turn,
                    call_id=call_id,
                    args=args,
                )
                if answer.get("flag_ref"):
                    roots._allow_refs(row["root_key"], [answer["flag_ref"]])
            elif tool == v62_native.CANCEL:
                from . import v62_modules
                answer = v62_modules.cancel_module(roots.conn, **identity, payload=args)
            elif tool == v62_native.QUERY:
                from . import catalog_survey, v62_catalog
                binding = require_binding(roots.conn, roots.run_id, thread)
                packet = catalog_query_packet(roots.conn, binding)
                bound_tools = frozenset(json.loads(binding["tool_names_json"] or "[]"))
                can_instantiate = v6_recipes.INSTANTIATE in bound_tools
                from . import pi_method_scope
                wp_policy = pi_method_scope.is_working_plan_policy(roots.conn, roots.run_id)
                interpret = "pi_method_scope" in args
                has_wp = "working_plan" in args
                overview = (
                    args.get("kind", "all") == "all" and not args.get("offset")
                    and not args.get("reference") and "slice_steps" not in args
                )
                if wp_policy:
                    if has_wp or interpret:
                        v6_decisions.authority(roots.conn, **{k: v for k, v in identity.items() if k != "call_id"})
                        wp_items = list(args.get("working_plan") or []) + list(args.get("pi_method_scope") or [])
                        pi_method_scope.update_working_plan(roots.conn, packet, wp_items, identity)
                        args = {k: v for k, v in args.items() if k not in ("working_plan", "pi_method_scope")}
                else:
                    if (overview and not interpret and packet.get("pi_method_scope", {}).get("status") == "pending"
                            and pi_method_scope.description(roots.conn, roots.run_id)["status"] == "pending"):
                        raise SchemaInvalid("Include pi_method_scope in the opening overview. Read the PI's Goal, quote "
                                            "its method clauses, or use [] when it places no method conditions.",
                                            details={"reason": "PI_METHOD_INTERPRETATION_REQUIRED"})
                    if interpret:
                        if not overview:
                            raise SchemaInvalid("Interpret PI method scope in the opening overview (kind=all)")
                        v6_decisions.authority(roots.conn, **{k: v for k, v in identity.items() if k != "call_id"})
                        pi_method_scope.record(roots.conn, packet, args["pi_method_scope"], identity)
                        args = {k: v for k, v in args.items() if k != "pi_method_scope"}
                quantity_scope = None
                pi_quantities_error = deferred_pi_quantities_error
                modern_query = harness_policy.enabled(packet)
                wants_pi_quantities = "pi_quantities" in args or (
                    not modern_query and overview and packet.get("pi_quantity_scope", {}).get("status") == "pending"
                )
                if wants_pi_quantities:
                    if (not overview and not modern_query) or packet.get("scope") != "run":
                        raise ScopeDenied("Bind PI quantities in the Run Lead's catalog overview.")
                    from . import pi_quantities
                    _, task, _, _ = v6_decisions.authority(roots.conn, **{k:v for k,v in identity.items() if k != "call_id"})
                    if modern_query:
                        roots.conn.execute("SAVEPOINT gx_piq_write")
                        try:
                            quantity_scope = pi_quantities.record(roots.conn, task, identity, args.get("pi_quantities", []))
                        except SchemaInvalid as exc:
                            roots.conn.execute("ROLLBACK TO SAVEPOINT gx_piq_write")
                            roots.conn.execute("RELEASE SAVEPOINT gx_piq_write")
                            pi_quantities_error = {
                                "code": "SCHEMA_INVALID",
                                "message": exc.message,
                                "details": dict(exc.details or {"reason": "invalid_pi_quantity", "field": "pi_quantities"}),
                                "rolled_back": True,
                                "rollback_scope": "pi_quantities_only",
                            }
                            quantity_scope = pi_quantities.description(roots.conn, roots.run_id)
                        except Exception:
                            roots.conn.execute("ROLLBACK TO SAVEPOINT gx_piq_write")
                            roots.conn.execute("RELEASE SAVEPOINT gx_piq_write")
                            raise
                        else:
                            roots.conn.execute("RELEASE SAVEPOINT gx_piq_write")
                    else:
                        quantity_scope = pi_quantities.record(roots.conn, task, identity, args.get("pi_quantities", []))
                    args = {k:v for k,v in args.items() if k != "pi_quantities"}
                def query(arguments):
                    result = v62_catalog.query(roots.conn, roots.run_id, packet, arguments,
                                               can_instantiate_recipe=can_instantiate,
                                               available_tools=bound_tools)
                    if pre_rsi_hints and isinstance(result, dict) and result.get("kind") == "method":
                        # Always attach the full condition-matched verified hints (dedicated + general)
                        # instead of keeping a generic-only or partial list.
                        result["rsi_hints"] = list(pre_rsi_hints)
                    if (
                        isinstance(result, dict)
                        and packet.get("scope") == "run"
                        and not packet.get("archived_charter_references")
                    ):
                        try:
                            from . import design_charter
                            arch_path = design_charter.default_site_archive_path(roots.conn)
                            if arch_path is not None and arch_path.is_file():
                                arch_refs = design_charter.retrieve_archived_charters(
                                    arch_path,
                                    exclude_run_id=roots.run_id,
                                    limit=3,
                                )
                                if arch_refs and "archived_charter_references" not in result:
                                    result["archived_charter_references"] = [
                                        {
                                            "archive_id": c.get("archive_id"),
                                            "charter_id": c.get("charter_id"),
                                            "source_run_id": c.get("source_run_id"),
                                            "preset_id": c.get("preset_id"),
                                            "promotion_status": c.get("promotion_status"),
                                            "advisory_only": True,
                                            "governs_current_run": False,
                                        }
                                        for c in arch_refs
                                        if isinstance(c, dict)
                                    ]
                        except Exception:
                            pass
                    if packet.get("pi_method_scope") and packet.get("scope") == "run":
                        result["pi_method_scope"] = pi_method_scope.description(roots.conn, roots.run_id)
                        if wp_policy:
                            result["working_plan"] = pi_method_scope.current_working_plan(roots.conn, roots.run_id)
                    return result
                answer = (v62_native.perform_read(roots, row, p, packet, query)
                          if v62_native.module_scope(packet) else
                          catalog_survey.lead_query(roots.conn, packet, args, identity, query))
                if isinstance(answer, dict):
                    # Cached catalog answers from catalog_survey.lead_query are keyed only on read-only args;
                    # strip any stale per-call pi_quantities fields before attaching this call's live state.
                    if "pi_quantities_error" in answer and pi_quantities_error is None:
                        answer = {k: v for k, v in answer.items() if k != "pi_quantities_error"}
                    live_q_scope = quantity_scope
                    if live_q_scope is None and packet.get("scope") == "run" and packet.get("pi_quantity_scope"):
                        from . import pi_quantities
                        live_q_scope = pi_quantities.description(roots.conn, roots.run_id)
                    if live_q_scope is not None:
                        original = answer.get("pi_quantity_scope") if isinstance(answer.get("pi_quantity_scope"), dict) else {}
                        if any(original.get(key) != live_q_scope.get(key) for key in ("status", "interpretation", "bindings")):
                            answer = {**answer, "pi_quantity_scope": live_q_scope}
                    if pi_quantities_error is not None:
                        from . import pi_quantities
                        answer = {**answer, "pi_quantities_error": pi_quantities_error,
                                  "pi_quantity_scope": pi_quantities.description(roots.conn, roots.run_id)}
                if packet.get("scope") == "run" and args.get("reference"):
                    answer = v62_native.cite_catalog_result(roots, row, answer)
            elif tool == v62_native.PROPOSE_SKILL:
                from . import knowledge_skills
                v62_native.authorize_source(roots, row, p)
                answer = knowledge_skills.propose(roots, row, brief(row), args, p)
            elif tool in v62_native.SOURCE_TOOLS:
                answer = v62_native.perform_source(roots, row, p)
            elif tool == DELEGATE:
                answer = v6_delegation.commit(roots.conn, prepared)
            elif tool == "gx_python_transform":
                from . import python_transform
                answer = python_transform.commit(roots.conn, prepared)
                if answer.get("artifact_ref"):
                    roots._allow_refs(row["root_key"], answer["artifact_ref"])
            elif tool == module_guidance.REQUEST_TOOL:
                answer = module_guidance.request_guidance(roots.conn, **identity, payload=args, root_row=row)
                roots.queue_turn_pause(thread, turn)
                answer["turn_paused"] = True
            elif tool == module_guidance.REPLY_TOOL:
                answer = module_guidance.reply_module(roots.conn, **identity, payload=args, prepared=prepared)
            elif tool != STAGE and isinstance(answer, dict) and "evaluation_ref" in answer:
                refs = v6_claims.evaluation_refs(roots.conn, row["run_id"], row["task_id"],
                                                 row["lease_id"], thread, turn)
                if answer["evaluation_ref"] in refs:
                    roots._allow_refs(row["root_key"], answer["evaluation_ref"])
            if adoptions and (tool != DECIDE or answer.get("task_status") == "ACCEPTED"):
                for adoption in adoptions:
                    joined = recipe_instances.adopt(roots.conn, roots.run_id, adoption,
                                                    answer.get("aliases") if tool == DECIDE else None)
                    if tool == v6_recipes.INSTANTIATE:
                        answer["logical_join"] = {k:joined[k] for k in ("key","revision","state","registration_event","outcome_event")}
            record_call(roots.conn, p, task_id=row["task_id"], lease_id=row["lease_id"])
            roots.conn.execute("INSERT INTO p0_root_calls VALUES(?,?,?,?,?)",
                               (thread, call_id, turn, request_sha, ids.canonical_json(answer)))
        # Post-commit (outside SQLite write tx!): if Lead actively requested read-only diagnostic help, open it once!
        if tool == DECIDE and isinstance(answer, dict) and answer.get("task_status") == "ACCEPTED":
            help_req = getattr(prepared, "diagnostic_help_request", None) if not isinstance(prepared, dict) else None
            if isinstance(help_req, dict):
                try:
                    from . import fault_triage
                    diag_receipt = fault_triage.open_diagnostic_for_help_request(
                        roots.conn,
                        roots.run_id,
                        reason=str(help_req["reason"]),
                        incident_id=help_req.get("incident_id"),
                        node_id=help_req.get("node_id"),
                        capability=help_req.get("capability"),
                        input_refs=tuple(help_req.get("input_refs") or ()),
                        actor=thread,
                    )
                    if diag_receipt:
                        answer["diagnostic_help"] = diag_receipt
                except Exception:
                    pass
        # Post-commit (outside SQLite write tx!): mint distinct per-node RSI exposures for admitted sibling nodes!
        if tool == DECIDE and isinstance(answer, dict) and answer.get("task_status") == "ACCEPTED":
            try:
                from . import cross_run_rsi, fault_triage, upgrade_flags
                rsi_pol = upgrade_flags.rsi_rollout_policy(roots.conn, roots.run_id)
                if rsi_pol.get("enabled") and rsi_pol.get("site_db_path"):
                    aliases = answer.get("aliases") if isinstance(answer.get("aliases"), dict) else {}
                    rr_by_node = {
                        str(r.get("node_id")): str(r.get("resolved_capability") or "")
                        for r in (answer.get("routing_receipts") or ())
                        if isinstance(r, dict) and r.get("node_id")
                    }
                    admitted_nodes: list[dict[str, object]] = []
                    for item in answer.get("resolved_ops") or ():
                        spec_op = item.get("spec") if isinstance(item, dict) else None
                        if not isinstance(spec_op, dict) or spec_op.get("op") != "add_node":
                            continue
                        raw_nid = str(spec_op.get("node") or "")
                        durable_nid = str(aliases.get(raw_nid, raw_nid))
                        res_cap = rr_by_node.get(durable_nid) or str(spec_op.get("capability") or "")
                        cap_id_only = res_cap.rpartition("@")[0] if "@" in res_cap else res_cap
                        producer, _ = fault_triage.data_handoff(roots.conn, roots.run_id, spec_op)
                        edge = f"{producer.rsplit('@', 1)[0]}->{cap_id_only}" if producer else None
                        admitted_nodes.append({
                            "node_ref": durable_nid,
                            "resolved_capability": res_cap,
                            "handoff_edge": edge,
                        })
                    if admitted_nodes:
                        pkt_post = brief(row)
                        mats_post = pkt_post.get("materials") or ()
                        conds_post = cross_run_rsi.infer_input_conditions_from_materials(
                            roots.conn, roots.run_id, mats_post
                        )
                        cross_run_rsi.SiteRsiStore(rsi_pol["site_db_path"]).split_or_record_node_exposures(
                            run_id=roots.run_id,
                            task_ref=str(row["task_id"]),
                            seat_scope=str(pkt_post.get("scope") or "run"),
                            nodes=admitted_nodes,
                            input_conditions=conds_post,
                            rollout_policy=rsi_pol,
                            exposure_event_seq=int(answer.get("event_id") or 0),
                        )
            except Exception:
                pass
        # Post-commit (outside SQLite write tx!): record catalog RSI exposures strictly from the actual
        # receipt returned to the model (zero phantom displayed_to_seat=1 records).
        if pre_rsi_meta is not None and isinstance(answer, dict) and answer.get("kind") == "method":
            try:
                from . import cross_run_rsi
                actual_displayed_keys = {
                    (str(h["experience_id"]), int(h["experience_version"]))
                    for h in (answer.get("rsi_hints") or ())
                    if isinstance(h, dict) and h.get("experience_id")
                }
                cross_run_rsi.SiteRsiStore(pre_rsi_meta["site_db_path"]).match_hints_for_seat(
                    run_id=roots.run_id,
                    task_ref=pre_rsi_meta["task_ref"],
                    seat_scope=pre_rsi_meta["seat_scope"],
                    capability_version=pre_rsi_meta["ref_cap"],
                    resolved_capability=pre_rsi_meta["ref_cap"],
                    exposure_event_seq=pre_rsi_meta["cur_ev_seq"],
                    input_conditions=pre_rsi_meta["conds"],
                    rollout_policy=pre_rsi_meta["rsi_pol"],
                    record_exposures=True,
                    displayed_only_keys=actual_displayed_keys,
                )
            except Exception:
                pass
        # Post-commit (outside SQLite write tx!): record shadow ToolPrior candidates from L2 consultation reports!
        if tool == v62_native.REPORT and isinstance(answer, dict) and answer.get("report_ref") and answer.get("module_instance_id"):
            try:
                from . import cross_run_rsi, upgrade_flags
                rsi_pol = upgrade_flags.rsi_rollout_policy(roots.conn, roots.run_id)
                if rsi_pol.get("enabled") and rsi_pol.get("site_db_path"):
                    cross_run_rsi.record_priors_from_consultation_report(
                        roots.conn,
                        roots.run_id,
                        module_instance_id=str(answer["module_instance_id"]),
                        report_ref=str(answer["report_ref"]),
                        site_db_path=rsi_pol["site_db_path"],
                    )
            except Exception:
                pass
        return answer
    except StaleRevision as exc:
        if tool == DECIDE:
            v6_decisions.reconsider_module_conflict(roots.conn, identity, exc)
        raise
    except (BudgetExceeded, SchemaInvalid) as exc:
        if tool == DECIDE and not v621_policy.science_execution(roots.conn, roots.run_id):
            remember_refusal(roots, p, request_sha, exc)
        raise
    finally:
        staged_defs = [prep for _, _, prep in getattr(prepared, "prepared_recipe_defs", ())]
        if staged_defs:
            from ..artifacts import ArtifactService
            ArtifactService.cleanup_prepared(staged_defs)


v62_native.register_tools(call)


def _explain_wait_refusal(row, decision, error):
    field = error.details.get("field", "")
    invalid_watch = re.fullmatch(r"reconsider_when\[\d+\](?:\.(?:event|subject_ref))?", field)
    empty_amend = field == "mode" and decision.get("mode") == "amend" and decision.get("ops") == []
    if not (empty_amend or invalid_watch):
        return
    packet = brief(row)
    if packet.get("harness_policy") != harness_policy.VERSION or packet.get("scope") != "run":
        return
    if empty_amend:
        error.message += (" To wait, keep your rationale and evidence refs, use ops=[] and omit mode and "
                          "reconsider_when. GX wakes on new evidence and budget changes. To change planned work, "
                          "include the intended operation.")
    else:
        from . import v6_graph
        watch = v6_graph.decision_schema()["properties"]["reconsider_when"]["items"]
        error.details["allowed_events"] = watch["properties"]["event"]["enum"]
        error.message += (' Keep the scientific condition in rationale. Omit reconsider_when for default wakes '
                          'on new evidence, budget changes and Jobs submitted here. To select a custom wake, '
                          'supply an array of event/subject objects, e.g. [{"event":"evidence_added","subject_ref":"run"}].')
        if decision.get("disposition") and not decision.get("comparison_id"):
            error.message += (" For an ordinary Run wait, omit disposition and affected_scope. These fields record "
                              "an action on a registered comparison.")


def _submission_event(roots, params, *, error=None, accepted=None):
    # The public projection contains only categories and anonymous joins. The original
    # call and response stay with the private native owner and its exact retry identity.
    thread, turn, call_id = (params[k] for k in ("threadId", "turnId", "callId"))
    task_key = ids.sha256_of_obj([thread, turn])
    count = roots.conn.execute("""SELECT count(*) FROM events WHERE run_id=?
        AND kind='v624.decision.rejected' AND subject_id=?""", (roots.run_id, task_key)).fetchone()[0]
    common = {"submission": ids.sha256_of_obj([thread, turn, call_id]), "attempt": count + 1,
              "previous_rejections": count}
    if error is None:
        if not count:
            return
        kind = "v624.decision.corrected"
        common["decision_event"] = accepted
    else:
        kind = "v624.decision.rejected"
        from . import response_attribution
        raw_field = error.details.get("public_field", error.details.get("field", "decision"))
        allowed_params = (
            error.details.get("allowed_parameters")
            if isinstance(error.details.get("allowed_parameters"), (list, tuple, set))
            else None
        )
        field = response_attribution.fold_public_field(raw_field, allowed_subkeys=allowed_params) or "decision"
        reason = error.details.get("reason", error.code)
        common.update(code=error.code,
                      reason=reason if isinstance(reason, str) and re.fullmatch(r"[A-Za-z_]{1,64}", reason) else error.code,
                      field=field)
    store.append_event(roots.conn, run_id=roots.run_id, kind=kind, actor="gx",
                       subject_kind="decision_submission", subject_id=task_key, payload=common)


def remember_refusal(roots, params, request_sha, error, *, publish=False, conflicted_lead=None):
    """A refused candidate is auditable. It makes no graph, dispatch or budget change."""
    thread, turn, call_id = (params[k] for k in ("threadId", "turnId", "callId"))
    if params.get("tool") == CLOSE and isinstance(getattr(error, "details", None), dict):
        raw_field = error.details.get("field")
        if isinstance(raw_field, str) and raw_field.startswith("ops[0].claim_refs"):
            error.details["field"] = raw_field[len("ops[0]."):]
            error.details.setdefault("public_field", "claim_refs")
    with store.transaction(roots.conn, transaction_owner="ScientificLead", operation="decision_refusal", run_id=roots.run_id):
        existing = roots.conn.execute("SELECT * FROM p0_root_calls WHERE thread_id=? AND call_id=?", (thread,call_id)).fetchone()
        if existing:
            return saved_result(existing, turn, request_sha) if publish or conflicted_lead is not None else None
        if (publish and (isinstance(error, (StaleRevision, ScopeDenied, LeaseExpired))
                         or error.details.get("reason") == "uncited_own_reviews")
                and harness_policy.current(roots.conn, roots.run_id)):
            # State may have changed since preparation. Advise a handoff only
            # when GX actually retired the deciding task named by this thread.
            handoff = roots.conn.execute("""SELECT e.event_id FROM events e JOIN p0_roots r
                ON r.run_id=e.run_id AND r.task_id=e.subject_id WHERE e.run_id=? AND r.thread_id=?
                AND e.kind='v6.decision.superseded' AND e.subject_kind='task'
                ORDER BY e.event_id DESC LIMIT 1""", (roots.run_id, thread)).fetchone()
            if handoff:
                error.details["handoff_event"] = handoff[0]
                error.retryable = False
                error.suggested_recovery = ("End this turn. GX retired this task and will continue the same Run "
                                            "through its authorized Lead with a refreshed brief.")
        record_call(roots.conn, params)
        roots.conn.execute("INSERT INTO p0_root_calls VALUES(?,?,?,?,?)",
                           (thread, call_id, turn, request_sha, ids.canonical_json({"decision_refusal": error.to_payload()})))
        if publish:
            _submission_event(roots, params, error=error)
        if conflicted_lead is not None:
            # Keep the original refusal replayable once this brief loses its lease.
            from . import v6_decisions
            v6_decisions.reconsider_module_conflict(roots.conn, conflicted_lead, error)
    # Coalesce decision-level refusal feedback across turns & auto-wake read-only diagnostic seat
    # once right before attempts exhaust (strictly outside the write transaction).
    if publish and not roots.conn.in_transaction and isinstance(error, SchemaInvalid):
        try:
            from . import fault_triage
            r_row = roots._binding(thread)
            t_row = (
                roots.conn.execute(
                    "SELECT goal_version, scope, task_id FROM v6_decision_tasks WHERE task_id=?",
                    (r_row["task_id"],),
                ).fetchone()
                if r_row is not None else None
            )
            if t_row is not None:
                d_args = (params.get("arguments") or {}).get("decision") or {}
                d_ops = d_args.get("ops") if isinstance(d_args, dict) else None
                act_cap = error.details.get("capability")
                if not act_cap and isinstance(d_ops, list) and d_ops and isinstance(d_ops[0], dict):
                    act_cap = d_ops[0].get("capability") or d_ops[0].get("op")
                action_key = f"add_node:{act_cap}" if act_cap and "@" in str(act_cap) else str(act_cap or params.get("tool") or "decision")
                cause_key = str(error.details.get("reason") or error.code)
                # Default OFF in Phase 16: surface exact refusal detail directly to Lead instead of
                # auto-spawning read-only diagnostic sub-modules unless explicitly opted in.
                auto_wake = (
                    fault_triage.auto_spawn_enabled(roots.conn, roots.run_id)
                    and cause_key not in ("endpoint_use_unspecified", "endpoint_ambiguous", "selection_required", "branch_selection_required")
                )
                tracker_res = fault_triage.record_decision_refusal(
                    roots.conn,
                    roots.run_id,
                    goal_version=int(t_row["goal_version"] or 1),
                    scope=str(t_row["scope"] or "run"),
                    action_key=action_key,
                    cause_key=cause_key,
                    attempt_sha=request_sha,
                    call_id=call_id,
                    turn_id=turn,
                    task_id=t_row["task_id"],
                    message=error.message,
                    auto_wake_before_exhaustion=auto_wake,
                    max_attempts=2,
                )
                if tracker_res.get("diagnostic_module_id"):
                    error.details["diagnostic_module_id"] = tracker_res["diagnostic_module_id"]
        except Exception:
            pass
