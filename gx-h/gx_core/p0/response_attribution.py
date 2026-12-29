"""Attribution from observed Codex response boundaries and executed tool calls."""
from collections import Counter, defaultdict
from dataclasses import dataclass, field
import json
import logging
import re
import sqlite3

from ..domain import clock

RULE_VERSION = 'gx-response-class/2'
FINAL_TOOLS = frozenset({'gx_decide_revision', 'gx_close_run', 'gx_submit_product', 'gx_submit_module_report'})
TOKEN_FIELDS = ('input_tokens', 'cached_input_tokens', 'output_tokens', 'reasoning_tokens', 'total_tokens')
READ = {'gx_task_context', 'gx_read_artifact', 'gx_read_source', 'gx_grid_measurement', 'gx_capability_inspect', 'gx_project_state', 'gx_query_catalog'}
CONTROL = {'gx_job_submit', 'gx_job_cancel', 'gx_job_status', 'gx_wait_job', 'gx_propose_intent', 'gx_open_module', 'gx_cancel_module'}
TERMINAL = {'ACCEPTED', 'TERMINAL_REJECTED', 'SCHEMA_INVALID_LIMIT'}
CALL_TYPES = {'function_call', 'custom_tool_call', 'local_shell_call', 'tool_search_call',
              'web_search_call', 'image_generation_call'}


def is_tool_item(item):
    return item.get('type') in CALL_TYPES or item.get('type') in ('custom_tool_call_output', 'function_call_output')


def tokens(params):
    usage = params.get('usage') or {}

    def count(key, *, positive=False):
        value = usage.get(key) if isinstance(usage, dict) else None
        return value if type(value) is int and value >= int(positive) else None

    # The pinned Responses adapter normalizes omitted detail buckets to zero.
    # Only positive detail counts distinguish an upstream value from that default.
    return (count('inputTokens'), count('cachedInputTokens', positive=True), count('outputTokens'),
            count('reasoningOutputTokens', positive=True), count('totalTokens'))


@dataclass
class _Turn:
    ordinal: int | None = None
    pending: dict = field(default_factory=dict)
    seen_calls: set = field(default_factory=set)
    wrappers: set = field(default_factory=set)
    uncertain_wrapper: bool = False


# Only stable public classifications can leave the private reply. Never copy
# callback messages, arguments, exception text or candidate parameter values.
_REASONS = frozenset({
    "invalid_parameter", "unexpected_inputs", "missing_input_role", "unknown_input_role", "ambiguous_field_alias",
    "input_contract_mismatch", "prerequisite_missing", "prerequisite_blocked", "field_spelling_error",
    "selection_required", "branch_selection_required", "invalid_output_selector", "conflicting_input_output",
    "DECISION_OBJECT_REQUIRED", "module_call_budget_missing",
    "insufficient_delegation_budget", "insufficient_delegation_parallel_slots",
    "derived_delivery_required", "subagent_readonly_catalog",
    "module_report_structure", "product_structure", "uncited_own_reviews", "unseen_own_workspace_failures", "endpoint_use_unspecified",
    "ambiguous_module_version", "module_id_required_with_version", "ambiguous_research_module",
    "module_not_granted", "invalid_module_id", "minimal_open_fields_missing",
    "missing_local_subject_name", "invalid_local_subject_name", "duplicate_local_subject_name",
    "ambiguous_local_subject_name", "ambiguous_local_label", "unknown_hypothesis_ref", "invalid_hypothesis_ref",
    "hypothesis_revision_not_visible", "hypothesis_revision_not_authorized", "evidence_ref_not_visible",
    "json_requires_artifact_reader", "source_not_registered", "unsupported_source_format",
    "proof_only_receipt", "artifact_not_authorized", "endpoint_not_authorized", "artifact_not_json",
    "verifying_native_child", "originating_task_ended",
    "recipe_not_found", "unnamed_external_input", "ambiguous_recipe_producer",
    "claim_type", "claim_fields", "claim_prediction", "claim_level", "claim_scope", "claim_grade",
    "claim_previous", "claim_references", "claim_origin", "claim_ground", "claim_number", "claim_metric",
    "claim_criterion", "invalid_diagnostic_help", "unknown_tool_error",
    "transform_timeout", "transform_script_failed", "transform_output_missing", "transform_output_invalid_path",
    "transform_output_empty", "transform_output_too_large", "transform_credential_refused",
    "transform_invalid_json", "transform_invalid_jsonl", "transform_dependency_mutated",
    "project_draft_unauthorized", "project_draft_revoked",
    "ambiguous_reuse_input_binding", "missing_declared_input_roles", "unknown_reuse_slot",
    "duplicate_physical_input_ref", "derived_origin_retracted",
    "invalid_pi_quantity", "invalid_catalog_kind", "invalid_slice_steps", "invalid_pagination",
    "pointer_not_found", "capability_exceeds_parent_grant", "consultation_gpu_forbidden",
    "tool_exceeds_parent_grant", "cpu_probe_capability_required", "blind_isolation_violation",
    "endpoint_not_received", "endpoint_ambiguous", "duplicate_endpoint",
    "PI_METHOD_INTERPRETATION_REQUIRED", "CATALOG_SURVEY_REQUIRED",
    "future_snapshot_head_seq", "topic_page_snapshot_required", "pi_quantity_binding_changed",
    "invalid_watch_subject", "watch_subject_ambiguous", "inherited_claim_not_visible",
    "catalog_reference_unavailable", "catalog_grant_required", "capability_not_in_catalog",
    "module_scope_mismatch", "tool_not_granted",
    "source_read_receipt_required", "source_index_required", "unknown_source_segment",
    "target_claim_not_visible", "abstract_only_method_detail", "invalid_confidence_basis",
    "invalid_quote_offsets", "independent_review_required", "unresolved_source_quote",
    "quote_mismatch", "source_tool_not_granted", "source_not_visible",
    "invalid_object_type", "duplicate_json_key", "non_finite_json_number",
    "sha256_mismatch", "canonical_object_conflict",
    "workspace_step_invalid", "workstation_error", "workstation_isolation_required",
    "object_type_incompatible", "platform_slot_binding_mismatch",
    "unseen_counterevidence", "close_context_changed",
})
_DECLARED_TOP_FIELDS = frozenset({
    "decision", "mode", "reconsider_when", "module_id", "module_version", "question", "expected_output",
    "input_refs", "operation_key", "branch", "ref", "offset", "endpoint_offset", "endpoint_view",
    "source_ref", "segment_id", "segment_ids", "max_segments", "start", "query", "kind", "reference", "view", "json_pointer", "start_line", "end_line", "full",
    "category", "required_outputs", "slice_steps", "limit", "title", "nodes", "inputs",
    "recipe", "recipe_id", "version", "digest", "prefix", "units", "id_alignment", "missing_values",
    "statement", "scope", "criteria", "limitations", "rationale", "level", "evidence_refs", "claim_refs", "hypothesis_refs",
    "hypothesis_ref", "previous_claim_ref", "prediction", "evidence_check", "chain_pairs",
    "before_topic_event", "snapshot_head_seq", "research_topic", "refresh_topics", "request_diagnostic_help",
    "calibration_scope", "calibration_parameters", "independent_repeat", "method_choices", "sub_budget",
    "consultation_kind", "claim",
})
_DECISION_FIELD = re.compile(
    r"(?:decision(?:\.(?:evidence_refs|hypothesis_relations(?:\[\d{1,5}\](?:\.(?:hypothesis_ref|relation|evidence_refs|scope|note))?)?))?"
    r"|reconsider_when\[\d{1,5}\]\.subject_ref|adopt_governing_versions\[\d{1,5}\]\.(?:branch|branch_id)|hypothesis_refs\[\d{1,5}\]"
    r"|ops\[\d{1,5}\](?:\.(?:inputs|input_ports|parameters|capability|node|nodes|branch|hypothesis_ref|hypothesis_refs|intent|parent_intent|depends_on|budget_limits|op|evidence_gate\.producer_node|wake_condition\.subject_ref)(?:\[\d{1,5}\])?)?)"
)
_DIAG_MAX_BYTES = 1024
_SHAPE_MAX_BYTES = 256
_SHAPE_MAX_FIELDS = 8


_DECLARED_DECISION_FIELDS = frozenset({
    "mode", "rationale", "ops", "evidence_refs", "metric_refs", "reconsider_when",
    "adopt_governing_versions", "hypothesis_relations", "pi_questions", "pi_dispositions",
    "comparison_id", "disposition", "affected_scope",
})


_TOOL_FIELDS_CACHE = {}


def _tool_declared_fields(tool):
    """Derive public argument keys directly from each tool's declared schema (zero manual drift)."""
    if not isinstance(tool, str) or not tool:
        return None
    if tool in _TOOL_FIELDS_CACHE:
        return _TOOL_FIELDS_CACHE[tool]
    fields = None
    if tool == "gx_python_transform":
        from . import python_transform
        props = python_transform.tool_spec(allow_reuse=True, allow_draft_ref=True)["inputSchema"].get("properties") or {}
        fields = frozenset(props.keys())
    elif tool in ("gx_exec", "gx_fetch", "gx_run_step"):
        from . import workstation
        spec_fn = {
            "gx_exec": workstation.exec_tool_spec,
            "gx_fetch": workstation.fetch_tool_spec,
            "gx_run_step": workstation.run_step_tool_spec,
        }[tool]
        props = spec_fn()["inputSchema"].get("properties") or {}
        fields = frozenset(props.keys())
    elif tool == "gx_close_run":
        from . import v6_native
        props = v6_native._close_tool()["inputSchema"].get("properties") or {}
        fields = frozenset(props.keys())
    elif tool == "gx_query_catalog":
        from . import harness_policy, pi_method_scope, v62_native
        brief = {
            "scope": "run", "catalog_discovery": True, "harness_policy": harness_policy.VERSION,
            "pi_method_scope": {"policy": pi_method_scope.POLICY_WORKING_PLAN}, "pi_quantity_scope": True,
        }
        props = v62_native.query_tool(brief)["inputSchema"].get("properties") or {}
        fields = frozenset(props.keys()) | {"category", "required_outputs"}
    elif tool == "gx_open_module":
        from . import harness_policy, v62_native, v6_native
        brief = {"harness_policy": harness_policy.VERSION, "explicit_module_calls": True, "ad_hoc_delegation": True}
        props = v6_native._open_tool_with_seat(v62_native.open_tool(brief))["inputSchema"].get("properties") or {}
        fields = frozenset(props.keys())
    elif tool in ("gx_read_artifact", "gx_task_context"):
        from . import harness_policy, roots, v621_policy, v6_native
        brief = {
            "scope": "run", "evidence_policy": v621_policy.LIVE_SCIENCE[-1],
            "read_view_version": "2", "harness_policy": harness_policy.VERSION,
        }
        spec = next((s for s in v6_native.tool_specs(roots.WORKER_TOOLS, brief) if s["name"] == tool), None)
        props = (spec["inputSchema"].get("properties") or {}) if spec else {}
        fields = frozenset(props.keys()) | ({"include_operations"} if tool == "gx_task_context" else set())
    elif tool != "gx_decide_revision":
        from .. import contracts
        if tool in contracts.mcp_tools().get("native_goal_tools", {}).get("tools", {}):
            props = contracts.native_goal_tool_spec(tool)["inputSchema"].get("properties") or {}
            fields = frozenset(props.keys())
    _TOOL_FIELDS_CACHE[tool] = fields
    return fields


def _python_transform_fields():
    return _tool_declared_fields("gx_python_transform")


def fold_public_field(raw, *, allowed_subkeys=None, tool=None, declared_fields=None):
    """Project a field path into the public contract vocabulary without leaking unknown caller keys."""
    if not isinstance(raw, str) or not raw:
        return None
    active_fields = declared_fields if declared_fields is not None else _tool_declared_fields(tool)
    if active_fields is not None:
        if raw in active_fields:
            return raw
        head = raw.split(".", 1)[0]
        return head if head in active_fields else None
    if tool is not None and tool != "gx_decide_revision":
        return None
    if raw in _DECLARED_TOP_FIELDS or _DECISION_FIELD.fullmatch(raw):
        return raw
    m_param = re.match(r"^(ops\[\d{1,5}\]\.parameters)\.([a-zA-Z_][a-zA-Z0-9_-]{0,63})$", raw)
    if m_param:
        return raw if (allowed_subkeys and m_param.group(2) in allowed_subkeys) else m_param.group(1)
    m = re.match(r"^(ops\[\d{1,5}\]\.(?:parameters|inputs|input_ports|budget_limits)|inputs|parameters)\.", raw)
    return m.group(1) if m else None


_fold_public_field = fold_public_field


def _len_bucket(val):
    if val is None or isinstance(val, bool):
        return 0
    if isinstance(val, (int, float)):
        return 1
    if isinstance(val, (str, list, dict)):
        n = len(val)
        if n == 0:
            return 0
        if n <= 4:
            return 1
        if n <= 16:
            return 2
        if n <= 64:
            return 3
        return 4
    return 1


def _type_tag(val):
    if val is None:
        return "null"
    if isinstance(val, bool):
        return "bool"
    if isinstance(val, int):
        return "int"
    if isinstance(val, float):
        return "num"
    if isinstance(val, str):
        return "str"
    if isinstance(val, list):
        return "arr"
    if isinstance(val, dict):
        return "obj"
    return "other"


def _rejected_shape(arguments, *, tool=None, declared_fields=None):
    """Zero-raw-value structural shape of rejected arguments (bounded <=256B, <=8 declared fields)."""
    if not isinstance(arguments, dict):
        return {"root": _type_tag(arguments)}
    active_fields = declared_fields if declared_fields is not None else _tool_declared_fields(tool)
    if active_fields is not None:
        target = arguments
        declared = active_fields
    else:
        target = arguments.get("decision") if set(arguments) == {"decision"} and isinstance(arguments.get("decision"), dict) else arguments
        declared = _DECLARED_DECISION_FIELDS if target is not arguments else _DECLARED_TOP_FIELDS
    fields = []
    unknown = 0
    for key in sorted(target.keys()):
        if key in declared:
            if len(fields) < _SHAPE_MAX_FIELDS:
                fields.append([key, _type_tag(target[key]), _len_bucket(target[key])])
        else:
            unknown += 1
    shape = {"fields": fields, "unknown_keys": unknown}
    if target is not arguments:
        shape["wrapper"] = "decision"
    if len(json.dumps(shape, separators=(",", ":")).encode("utf-8")) > _SHAPE_MAX_BYTES:
        return {"omitted": True, "field_count": len(target), "unknown_keys": unknown}
    return shape


def _diagnostic(observed, disposition, arguments, *, tool=None):
    bound = observed.get("binding") or {}
    route = observed["path"]
    info = observed.get("details") or {}
    raw_reason = info.get("reason") or info.get("category")
    raw_field = info.get("field") or info.get("public_field")
    if isinstance(info.get("public_field"), str) and info.get("public_field"):
        raw_field = info["public_field"]
    # Only the native projection can supply a typed correction. Ignore lookalike callback details.
    from .claim_feedback import Correction
    correction = observed.get("correction")
    code = observed.get("code", disposition)
    is_error = code not in ("SUCCESS", "ACCEPTED", "OK")
    reason = raw_reason if isinstance(raw_reason, str) and raw_reason in _REASONS else None
    unlisted_reason = bool(isinstance(raw_reason, str) and raw_reason.strip() and reason is None)
    allowed_params = info.get("allowed_parameters") if isinstance(info.get("allowed_parameters"), (list, tuple, set)) else None
    # Prefer host-authored active schema keys attached to observation; never trust untrusted callback exc.details.
    host_declared = observed.get("declared_fields")
    declared_fields = (
        frozenset(k for k in host_declared if isinstance(k, str))
        if isinstance(host_declared, (frozenset, set, list, tuple))
        else _tool_declared_fields(tool)
    )
    field = fold_public_field(raw_field, allowed_subkeys=allowed_params, tool=tool, declared_fields=declared_fields)
    has_received_metrics = False
    issue_count = 0
    correction_ref_summary = None
    if route == "v6_native" and isinstance(correction, Correction):
        reason, field = correction.reason, correction.field
        corr_ctx = correction.context if isinstance(correction.context, dict) else {}
        has_received_metrics = bool(corr_ctx.get("received_metrics"))
        issues_val = corr_ctx.get("issues")
        if isinstance(issues_val, list) and len(issues_val) > 1:
            issue_count = len(issues_val)
        if reason == "claim_references":
            refs_rows = corr_ctx.get("references")
            if isinstance(refs_rows, list) and refs_rows:
                statuses = {item.get("status") for item in refs_rows if isinstance(item, dict) and item.get("status")}
                bad = statuses - {"presented", "analysis"}
                if corr_ctx.get("omitted_count"):
                    correction_ref_summary = "mixed" if len(bad) > 1 else ("unknown" if not bad else next(iter(bad)))
                elif bad == {"own_unfrozen"}:
                    correction_ref_summary = "own_unfrozen"
                elif bad == {"unavailable"}:
                    correction_ref_summary = "unavailable"
                elif len(bad) > 1:
                    correction_ref_summary = "mixed"
                else:
                    correction_ref_summary = "unknown"
    prev_claim_state = None
    if tool == "gx_stage_claim" and isinstance(arguments, dict):
        if "previous_claim_ref" not in arguments or arguments["previous_claim_ref"] is None:
            prev_claim_state = "none"
        elif isinstance(arguments["previous_claim_ref"], str) and arguments["previous_claim_ref"].strip():
            prev_claim_state = "explicit"
        else:
            prev_claim_state = "invalid"
    profile = json.loads(bound.get("effective_profile_json") or "{}") or {}
    # A verified child belongs to a seat but its effective menu was not observed.
    digest = profile.get("dynamic_tools_sha256") if route != "native_child" else None
    payload = {
        "path": route, "code": code,
        "reason": reason, "field": field,
        **({"unlisted_reason": True} if unlisted_reason else {}),
        **({"has_received_metrics": True} if has_received_metrics else {}),
        **({"issue_count": issue_count} if issue_count > 1 else {}),
        **({"previous_claim_ref_state": prev_claim_state} if prev_claim_state is not None else {}),
        **({"correction_ref_summary": correction_ref_summary} if correction_ref_summary is not None else {}),
        "stage": info.get("validation_stage") if info.get("validation_stage") in
                 ("manifest", "validate", "bind", "tool", "dependencies") else None,
        "root_key": bound.get("root_key"), "role": bound.get("role"),
        "pool_id": observed.get("pool_id") or bound.get("pool_id"),
        "dynamic_tools_sha256": digest if isinstance(digest, str) and re.fullmatch("[a-f0-9]{64}", digest) else None,
        "request_sha": observed.get("request_sha"),
        "argument_count": len(arguments) if isinstance(arguments, dict) else None,
    }
    if is_error:
        shape = _rejected_shape(arguments, tool=tool, declared_fields=declared_fields)
        cand = {**payload, "rejected_shape": shape}
        if len(json.dumps(cand, separators=(",", ":")).encode("utf-8")) <= _DIAG_MAX_BYTES:
            payload = cand
        else:
            payload["shape_omitted"] = True
    raw_out = json.dumps(payload, separators=(",", ":"))
    if len(raw_out.encode("utf-8")) > _DIAG_MAX_BYTES:
        payload.pop("rejected_shape", None)
        payload["shape_omitted"] = True
        raw_out = json.dumps(payload, separators=(",", ":"))
    if len(raw_out.encode("utf-8")) > _DIAG_MAX_BYTES:
        payload.pop("has_received_metrics", None)
        payload.pop("issue_count", None)
        raw_out = json.dumps(payload, separators=(",", ":"))
    if len(raw_out.encode("utf-8")) > _DIAG_MAX_BYTES:
        minimal = {"path": route, "code": code, "reason": reason, "field": field, "truncated": True}
        raw_out = json.dumps(minimal, separators=(",", ":"))
    return raw_out


class Attribution:
    """One native connection; reject cross-connection guesses on a resumed turn."""

    def __init__(self, conn, run_id):
        self.conn = conn
        self.run_id = run_id
        self.turns = {}
        self.callback_diagnostics = True
        self.callback_gaps = Counter()

    def start(self, thread, turn):
        if (thread, turn) in self.turns:
            return
        # A freshly attached connection can miss responses in an existing turn.
        # Only a live turn/started and no prior receipts assert a known first request.
        prior = self.conn.execute('SELECT 1 FROM p0_meter_responses WHERE thread_id=? AND turn_id=? LIMIT 1',
                                  (thread, turn)).fetchone()
        self.turns[thread, turn] = _Turn(ordinal=None if prior else 0, uncertain_wrapper=bool(prior))

    def end(self, thread, turn):
        self.turns.pop((thread, turn), None)

    def pending_direct_product(self, thread, turn, call):
        state = self.turns.get((thread, turn))
        item = state.pending.get(call) if state else None
        return bool(item and item[0] in FINAL_TOOLS and item[1] == 'gx')

    def item(self, thread, turn, item):
        kind = item.get('type')
        if kind not in CALL_TYPES and kind not in ('custom_tool_call_output', 'function_call_output'):
            return
        call_id = item.get('call_id') or item.get('id')
        if not isinstance(call_id, str) or not call_id:
            return
        state = self.turns.setdefault((thread, turn), _Turn(uncertain_wrapper=True))
        if kind in CALL_TYPES:
            if call_id in state.seen_calls:
                return
            state.seen_calls.add(call_id)
            name, namespace = item.get('name') or kind, item.get('namespace')
            wrapper = kind == 'custom_tool_call' and name == 'exec' and namespace in (None, 'functions')
            state.pending[call_id] = (name, namespace, wrapper, None)
            if wrapper:
                state.wrappers.add(call_id)
        elif call_id in state.wrappers:
            # These status headers are written by Codex, ahead of the tool's content.
            # A yielded cell may continue to issue callbacks on a later request.
            output = item.get('output')
            if isinstance(output, list) and output and isinstance(output[0], dict):
                output = output[0].get('text')
            status = output.partition('\n')[0] if isinstance(output, str) else None
            if status not in ('Script completed', 'Script failed', 'Script terminated'):
                state.uncertain_wrapper = True
            else:
                self.model_outcome(thread, turn, call_id, status)
            state.wrappers.discard(call_id)

    def model_outcome(self, thread, turn, call_id, outcome):
        state = self.turns.get((thread, turn))
        if state and call_id in state.pending:
            name, namespace, wrapper, _ = state.pending[call_id]
            state.pending[call_id] = (name, namespace, wrapper, outcome)
        elif (state and call_id in state.seen_calls) or state is None:
            self.conn.execute("UPDATE p0_response_tools SET outcome=coalesce(outcome,?) WHERE thread_id=? "
                              "AND turn_id=? AND source='MODEL' AND call_id=?", (outcome, thread, turn, call_id))

    def completed(self, root, thread, turn, params):
        rid = params.get('responseId')
        state = self.turns.setdefault((thread, turn), _Turn(uncertain_wrapper=True))
        if not isinstance(rid, str) or not rid:
            state.pending.clear()
            state.ordinal = None
            return
        usage = tokens(params)
        ordinal = None if state.ordinal is None else state.ordinal + 1
        inserted = self.conn.execute(
            'INSERT OR IGNORE INTO p0_response_attribution(run_id,root_id,thread_id,turn_id,response_id,'
            'request_ordinal,observed_at,input_tokens,cached_input_tokens,output_tokens,reasoning_tokens,total_tokens) '
            'VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
            (self.run_id, root, thread, turn, rid, ordinal, clock.now_iso(), *usage))
        if not inserted.rowcount:
            old = self.conn.execute('SELECT * FROM p0_response_attribution WHERE thread_id=? AND response_id=?',
                                    (thread, rid)).fetchone()
            if old['turn_id'] != turn or any(old[k] is not None and v is not None and old[k] != v
                                             for k, v in zip(TOKEN_FIELDS, usage)):
                self.conn.execute('UPDATE p0_response_attribution SET conflicting=1 WHERE thread_id=? AND response_id=?',
                                  (thread, rid))
            elif any(old[k] is None and v is not None for k, v in zip(TOKEN_FIELDS, usage)):
                fields = ','.join(f'{k}=coalesce({k},?)' for k in TOKEN_FIELDS)
                self.conn.execute(f'UPDATE p0_response_attribution SET {fields} WHERE thread_id=? AND response_id=?',
                                  (*usage, thread, rid))
            # Do not give a delayed duplicate any pending calls from the next response.
            return
        state.ordinal = ordinal
        self.conn.executemany(
            'INSERT OR IGNORE INTO p0_response_tools(run_id,thread_id,turn_id,call_id,source,tool,namespace,'
            'model_call_id,response_id,link,outcome) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
            [(self.run_id, thread, turn, call, 'MODEL', name, ns, call, rid,
              'code_mode' if wrapper else 'raw_item', outcome)
             for call, (name, ns, wrapper, outcome) in state.pending.items()])
        state.pending.clear()

    def outcome(self, params, disposition, *, observation=None):
        thread, turn, call, name = (params.get(k) for k in ('threadId', 'turnId', 'callId', 'tool'))
        enabled = observation is not None and self.callback_diagnostics
        if enabled and self.conn.in_transaction:
            # Never enlist diagnostic writes in the caller's pending transaction.
            self.callback_gaps["active_transaction"] += 1
            return
        if not all(isinstance(v, str) and v for v in (thread, call, name)):
            if enabled:
                self.callback_gaps["missing_identity"] += 1
            return
        turn = turn if isinstance(turn, str) else ""
        state = self.turns.get((thread, turn)) if turn else None
        if state is None and not enabled:
            return
        # A direct call joins by its actual ID even if its completion marker is delayed.
        # Code mode generates unrelated exec-UUIDs for nested calls. Associate only
        # while exactly one observed wrapper is active and no prior cell could be running.
        parent, relation = call, 'call_id'
        if (state is not None and call.startswith('exec-') and call not in state.seen_calls
                and not state.uncertain_wrapper and len(state.wrappers) == 1):
            parent, relation = next(iter(state.wrappers)), 'single_code_mode_interval'
        source = "GX" if state is not None else "GX_UNLINKED"
        values = (self.run_id, thread, turn, call, source, name, params.get('namespace'),
                  parent if state else None, relation if state else None, disposition)
        insert = ('INSERT OR IGNORE INTO p0_response_tools(run_id,thread_id,turn_id,call_id,source,tool,'
                  'namespace,model_call_id,link,outcome')
        if enabled:
            try:
                self.conn.execute(insert + ',diagnostic_json) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                                  (*values, _diagnostic(observation, disposition, params.get('arguments'), tool=name)))
                return
            except Exception as exc:
                self.callback_gaps["write_failure"] += 1
                logging.getLogger(__name__).warning("GX callback diagnostic unavailable (%s)", type(exc).__name__)
        if state is not None:
            try:
                self.conn.execute(insert + ') VALUES(?,?,?,?,?,?,?,?,?,?)', values)
            except sqlite3.Error as exc:
                logging.getLogger(__name__).warning('GX callback attribution unavailable (%s)', type(exc).__name__)


def callback_report(conn, run_id):
    """Count first observations only. No request body and no reconstructed historical menu.

    Note: p0_response_tools logs both an authoritative source='GX' receipt and a same-key
    source='MODEL' shadow observation for gx_* calls; count unique GX calls strictly on GX rows.
    """
    columns = {r[1] for r in conn.execute("PRAGMA table_info(p0_response_tools)")}
    diagnostic = "t.diagnostic_json" if "diagnostic_json" in columns else "NULL"
    model_by_key = {(r[0], r[1], r[2]): r[3] for r in conn.execute(
        "SELECT thread_id,turn_id,call_id,outcome FROM p0_response_tools WHERE run_id=? AND source='MODEL'", (run_id,))}
    groups, seen = defaultdict(Counter), set()
    for row in conn.execute(
            f"""SELECT t.thread_id,t.turn_id,t.call_id,t.tool,t.source,t.outcome,{diagnostic},c.request_sha
                FROM p0_response_tools t LEFT JOIN p0_root_calls c USING(thread_id,turn_id,call_id)
                WHERE t.run_id=? AND t.source IN ('GX','GX_UNLINKED') ORDER BY t.rowid""", (run_id,)):
        thread, turn, call, tool, source, gx_out, raw, request_sha = row
        key = thread, turn, call
        if key in seen:
            continue
        seen.add(key)
        info = json.loads(raw) if raw else {}
        group = info.get("root_key"), info.get("pool_id"), info.get("dynamic_tools_sha256"), tool
        count = groups[group]
        count["attempts"] += 1
        count["unlinked"] += int(source == "GX_UNLINKED")
        if gx_out == "ACCEPTED" and model_by_key.get(key) == "failed":
            count["gx_accepted_with_model_failed"] += 1
        if not raw:
            count["unobserved"] += 1
            continue
        if info["code"] not in ("SUCCESS", "ACCEPTED"):
            count["known_reason" if info["reason"] else "unknown_reason"] += 1
            if not request_sha or request_sha != info["request_sha"]:
                count["without_receipt"] += 1
    return [dict(root_key=k[0], pool_id=k[1], dynamic_tools_sha256=k[2], tool=k[3], **v) for k, v in groups.items()]


def callback_summary(conn, run_id):
    """Aggregate authoritative GX callback outcomes apart from MODEL rows and GX_UNLINKED.

    Authoritative rejection counts (`gx_rejected_total`) are computed strictly from first-observation
    `source IN ('GX','GX_UNLINKED')` outcome values regardless of whether `diagnostic_json` was written,
    so missing diagnostics never hide a rejection. `model_rows_total` counts all `source='MODEL'` rows,
    with `model_paired_gx_call_rows` and `model_unpaired_rows` separated cleanly.
    """
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='p0_response_tools'").fetchone():
        return {
            "gx_attempts": 0, "gx_linked_attempts": 0, "gx_unlinked_attempts": 0,
            "gx_rejected_total": 0, "gx_rejected_known_reason": 0, "gx_rejected_unknown_reason": 0,
            "gx_rejected_without_diagnostic": 0, "gx_unobserved": 0, "gx_without_receipt": 0,
            "gx_accepted_with_model_failed": 0, "model_rows_total": 0,
            "model_paired_gx_call_rows": 0, "model_unpaired_rows": 0, "by_tool": {},
            "shadow_note": (
                "gx_accepted_with_model_failed counts status divergence where authoritative GX outcome is "
                "ACCEPTED while the same-key MODEL row recorded failed (not per-row proof of active suppression); "
                "MODEL rows are diagnostic only and never trigger retries."
            ),
        }
    columns = {r[1] for r in conn.execute("PRAGMA table_info(p0_response_tools)")}
    diagnostic = "t.diagnostic_json" if "diagnostic_json" in columns else "NULL"
    model_rows = conn.execute(
        "SELECT thread_id, turn_id, call_id, outcome FROM p0_response_tools WHERE run_id=? AND source='MODEL'",
        (run_id,),
    ).fetchall()
    model_by_key = {(r[0], r[1], r[2]): r[3] for r in model_rows}
    model_rows_total = len(model_rows)

    by_tool: dict[str, Counter] = {}
    totals = Counter()
    seen: set[tuple[str, str, str]] = set()
    paired_keys: set[tuple[str, str, str]] = set()

    for row in conn.execute(
        f"""SELECT t.thread_id, t.turn_id, t.call_id, t.tool, t.source, t.outcome, {diagnostic}, c.request_sha
            FROM p0_response_tools t LEFT JOIN p0_root_calls c USING(thread_id, turn_id, call_id)
            WHERE t.run_id=? AND t.source IN ('GX', 'GX_UNLINKED') ORDER BY t.rowid""",
        (run_id,),
    ):
        thread, turn, call, tool, source, gx_out, raw, request_sha = row
        key = (thread, turn, call)
        if key in seen:
            continue
        seen.add(key)
        if source == "GX" and key in model_by_key:
            paired_keys.add(key)
        bucket = by_tool.setdefault(tool, Counter())
        is_unlinked = source == "GX_UNLINKED"
        is_rejected = gx_out not in ("SUCCESS", "ACCEPTED")
        info = json.loads(raw) if raw else None
        for dst in (bucket, totals):
            dst["gx_attempts"] += 1
            if is_unlinked:
                dst["gx_unlinked_attempts"] += 1
            else:
                dst["gx_linked_attempts"] += 1
            if gx_out == "ACCEPTED" and model_by_key.get(key) == "failed":
                dst["gx_accepted_with_model_failed"] += 1
            if is_rejected:
                dst["gx_rejected_total"] += 1
            if info is None:
                dst["gx_unobserved"] += 1
                if is_rejected:
                    dst["gx_rejected_without_diagnostic"] += 1
            elif info.get("code") not in ("SUCCESS", "ACCEPTED") or is_rejected:
                if info.get("reason"):
                    dst["gx_rejected_known_reason"] += 1
                else:
                    dst["gx_rejected_unknown_reason"] += 1
                if not request_sha or request_sha != info.get("request_sha"):
                    dst["gx_without_receipt"] += 1

    model_paired_gx_call_rows = sum(1 for r in model_rows if (r[0], r[1], r[2]) in paired_keys)
    return {
        "gx_attempts": totals["gx_attempts"],
        "gx_linked_attempts": totals["gx_linked_attempts"],
        "gx_unlinked_attempts": totals["gx_unlinked_attempts"],
        "gx_rejected_total": totals["gx_rejected_total"],
        "gx_rejected_known_reason": totals["gx_rejected_known_reason"],
        "gx_rejected_unknown_reason": totals["gx_rejected_unknown_reason"],
        "gx_rejected_without_diagnostic": totals["gx_rejected_without_diagnostic"],
        "gx_unobserved": totals["gx_unobserved"],
        "gx_without_receipt": totals["gx_without_receipt"],
        "gx_accepted_with_model_failed": totals["gx_accepted_with_model_failed"],
        "model_rows_total": model_rows_total,
        "model_paired_gx_call_rows": model_paired_gx_call_rows,
        "model_unpaired_rows": model_rows_total - model_paired_gx_call_rows,
        "by_tool": {tool: dict(counts) for tool, counts in sorted(by_tool.items())},
        "shadow_note": (
            "gx_accepted_with_model_failed counts status divergence where authoritative GX outcome is "
            "ACCEPTED while the same-key MODEL row recorded failed (not per-row proof of active suppression); "
            "MODEL rows are diagnostic only and never trigger retries."
        ),
    }


def _tool_class(tool):
    name, namespace = tool['tool'], tool.get('namespace')
    # science_grid@3 exposes its terminal submission directly to the model.
    if namespace == 'gx' and name in FINAL_TOOLS:
        return 'PRODUCE'
    if namespace in (None, 'functions'):
        if name in READ:
            return 'READ'
        if name == 'gx_submit_product':
            return 'PRODUCE'
        if name in CONTROL:
            return 'OTHER_CONTROL'
    if namespace == 'collaboration' and name in {'spawn_agent', 'send_message', 'followup_task', 'wait_agent',
                                                 'list_agents', 'interrupt_agent'}:
        return 'OTHER_CONTROL'
    return 'UNCLASSIFIED'


def classify(rows):
    """Annotate ordered response rows; only tool names and committed dispositions enter the rules."""
    phases = {}
    for row in rows:
        key = row['thread_id']
        phase = phases.get(key, 'OPEN' if row['request_ordinal'] is not None else 'UNKNOWN')
        calls = row['tool_calls']
        parents = {call['model_call_id'] for call in calls if call['source'] == 'GX'}
        classes = set()
        dispositions = set()
        for call in calls:
            call['tool_class'] = _tool_class(call)
            if call['source'] == 'MODEL' and call['call_id'] in parents:
                continue  # wrapper and its executed calls describe the same operation
            classes.add(call['tool_class'])
            dispositions.add(call['outcome'])
        if phase in ('POST_SUBMIT', 'REPAIR'):
            category = phase
        elif phase == 'UNKNOWN' or (phase == 'SUBMITTED' and 'PRODUCE' in classes):
            category = 'UNCLASSIFIED'
        elif len(classes - {'UNCLASSIFIED'}) > 1:
            category = 'MIXED'
        elif classes and 'UNCLASSIFIED' not in classes:
            category = next(iter(classes))
        else:
            category = 'UNCLASSIFIED'
        row.update(workflow_phase=phase, request_class=category, classification_version=RULE_VERSION)
        if dispositions & TERMINAL:
            phases[key] = 'POST_SUBMIT'
        elif 'SCHEMA_INVALID' in dispositions and phase != 'POST_SUBMIT':
            phases[key] = 'REPAIR'
        elif 'PRODUCE' in classes and phase == 'OPEN':
            phases[key] = 'SUBMITTED'
    return rows


def summarize(rows):
    groups = defaultdict(list)
    for row in rows:
        groups[row['request_class']].append(row)
    result = {}
    for category, group in sorted(groups.items()):
        totals = {}
        for key in TOKEN_FIELDS:
            values = [r[key] for r in group if not r['conflicting'] and r[key] is not None]
            totals[key] = {'observed_count': len(values), 'observed_sum': sum(values) if values else None}
        result[category] = {'responses': len(group), 'usage': totals}
    return result


def report(conn, run_id):
    """Read-only projection. No billing and no subtraction from cumulative accounts."""
    root_cols = {c[1] for c in conn.execute('PRAGMA table_info(p0_roots)')}
    provider_expr = (
        "coalesce(json_extract(r.effective_profile_json, '$.provider'), r.provider)"
        if 'effective_profile_json' in root_cols else 'r.provider'
    )
    rows = [dict(row) for row in conn.execute(
        'SELECT a.*,r.root_key,r.task_id,r.attempt,r.role, '
        'CASE WHEN a.thread_id=r.thread_id THEN r.model END AS requested_model, '
        'CASE WHEN a.thread_id=r.thread_id THEN r.provider END AS requested_provider,'
        f'NULL AS model,{provider_expr} AS provider, '
        'CASE WHEN a.thread_id=r.thread_id THEN 1 ELSE c.metadata_verified END AS ownership_verified '
        'FROM p0_response_attribution a LEFT JOIN p0_roots r ON r.thread_id=a.root_id AND r.run_id=a.run_id '
        'LEFT JOIN p0_native_child_meters c ON c.child_id=a.thread_id AND c.run_id=a.run_id '
        'WHERE a.run_id=? ORDER BY a.rowid', (run_id,))]
    by_response = {(r['thread_id'], r['turn_id'], r['response_id']): r for r in rows}
    for row in rows:
        row['tool_calls'] = []
    calls = [dict(row) for row in conn.execute(
        'SELECT t.thread_id,t.turn_id,t.call_id,t.source,t.tool,t.namespace,t.model_call_id,t.link,t.outcome,'
        'm.response_id FROM p0_response_tools t LEFT JOIN p0_response_tools m ON m.run_id=t.run_id AND m.thread_id=t.thread_id '
        "AND m.turn_id=t.turn_id AND m.source='MODEL' AND m.call_id=t.model_call_id WHERE t.run_id=? AND t.source<>'GX_UNLINKED' ORDER BY t.rowid",
        (run_id,))]
    unlinked = []
    for call in calls:
        row = by_response.get((call['thread_id'], call['turn_id'], call['response_id']))
        (row['tool_calls'] if row else unlinked).append(call)
    classify(rows)
    first = [{'thread_id': r['thread_id'], 'turn_id': r['turn_id'], 'response_id': r['response_id'],
              'input_tokens': None if r['conflicting'] else r['input_tokens']} for r in rows if r['request_ordinal'] == 1]
    return {'classification_version': RULE_VERSION, 'response_count': len(rows), 'by_class': summarize(rows),
            'first_request_input_tokens': first, 'responses': rows, 'unlinked_tools': unlinked}


def main():
    """Explicit export keeps ordinary budget reports bounded."""
    import argparse
    from contextlib import closing
    from pathlib import Path

    parser = argparse.ArgumentParser(description='Export observed native responses and their tool attribution.')
    parser.add_argument('database', type=Path, help='GX SQLite database')
    parser.add_argument('run_id', help='GX Run ID')
    parser.add_argument('--callbacks', action='store_true', help='Group passive callback diagnostics by seat and tool')
    parser.add_argument('--callback-summary', action='store_true', help='Summarize authoritative GX callbacks separately from MODEL shadow rows')
    args = parser.parse_args()
    with closing(sqlite3.connect(args.database.resolve().as_uri() + '?mode=ro', uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        projection = callback_summary if args.callback_summary else (callback_report if args.callbacks else report)
        print(json.dumps(projection(conn, args.run_id), separators=(',', ':')))


if __name__ == '__main__':
    main()
