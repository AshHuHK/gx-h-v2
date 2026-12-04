"""Bind a Lead decision's stated use of concrete endpoints to what reached that actor."""
import json
import re

from ..artifacts.service import ArtifactService
from ..errors import SchemaInvalid, ScopeDenied


FIELDS = ("comparison_plan", "comparison_id", "disposition", "metric_refs", "affected_scope", "stop_reason")
INCOMPLETE_STOPS = {"UNREAD_EVIDENCE", "INSUFFICIENT_DATA", "BUDGET", "TIME_LIMIT", "OPERATOR"}
MAX_MISSING_FIELDS = 16

_SUBJECT_SCOPE_KEYS = (
    "sample",
    "sample_id",
    "object",
    "object_id",
    "subject",
    "sequence",
    "binder_sequence",
    "candidate",
    "candidate_id",
    "member_id",
    "specimen",
    "variant",
    "design_id",
    "pdb_id",
    "accession",
    "input_id",
    "structure_id",
    "entry",
    "record_id",
    "compound",
    "compound_id",
    "material",
    "name",
    "label",
)
_CONTAINER_LIST_KEYS = (
    "candidates",
    "entries",
    "members",
    "samples",
    "specimens",
    "objects",
    "items",
    "records",
    "rows",
    "subjects",
    "variants",
)
_GENERIC_SUBJECT_TOKENS = frozenset({
    "TARGET", "COHORT", "DESIGN", "MODEL", "DEFAULT", "CANDIDATE", "NONE", "NULL",
    "TRUE", "FALSE", "UNKNOWN", "RUN", "JOB", "OUTPUT", "RESULT", "SUMMARY",
    "SAMPLE", "OBJECT", "SUBJECT", "SPECIMEN", "RECORD", "ENTRY", "ROW", "ITEM",
    "ALL", "BOTH", "EACH", "TOTAL", "MEAN", "MEDIAN", "MIN", "MAX",
    "VALUE", "SCORE", "METRIC", "RATE", "YIELD", "RMSD", "PLDDT", "IPTM", "PAE",
    "结果", "汇总", "总结", "未知", "无", "全部", "均", "都", "样本", "样品", "候选", "对象",
    "实测", "测得", "数值", "读数", "得分", "评分", "指标", "偏差", "距离", "键长", "覆盖",
    "比例", "总计", "合计", "均值", "中位", "当前", "本轮", "下轮", "其中", "分别",
})
_METRIC_PLACEHOLDER_RE = re.compile(r"\{\{metric:([^:}]+):([^}]+)\}\}")
_ROW_CITATION_RE = re.compile(r"\b(gxa_[A-Za-z0-9_-]+)#([A-Za-z0-9_.-]+)\b")
_CLAUSE_SPLIT_RE = re.compile(r"(?:[。！？!?\n;；,，]+|(?<!\d)\.(?!\d))")
_QUANT_VALUE_RE = re.compile(
    r"(?:"
    r"\b\d+\.\d+\s*(?:Å|angstrom|nm|kcal|kJ|%|eV|ms|μM|uM|nM|mM|pM|au|AU|mg|mL|L|K|°C|deg|°)?\b"
    r"|\d+(?:\.\d+)?\s*(?:Å|埃|%|°|nm|μM|uM|nM|mM|kcal|kJ)"
    r"|\b\d+/\d+\b"
    r"|(?:RMSD|pLDDT|ipTM|pTM|PAE|gPDE|ddG|ΔΔG|IC50|Kd|Ki|Tm|coverage|clash|closure|bond|score|value|rate|yield|conc|实测|测得|距离|偏差|键长|覆盖|得分|评分|数值|读数|接触数)\s*[:=：为是约\s]{0,6}\d+(?:\.\d+)?"
    r")",
    re.IGNORECASE,
)
_PROSPECTIVE_OR_EXPLORATORY_RE = re.compile(
    r"(?:"
    r"下轮|下一轮|后续|未来|计划|拟定?|拟于|假设|猜想|建议|探索|待测|待验|待复核|期望|有望|预计|希望|准备"
    r"|\b(?:next\s+round|next\s+step|plan(?:ned|ning)?|hypothes\w*|recommend\w*|explorat\w*|follow[- ]?up|propos\w*|should|would|could|will\s+(?:aim|test|target|reach|evaluate|measure|try))\b"
    r")",
    re.IGNORECASE,
)
_GOAL_SETTING_PREDICATE_RE = re.compile(
    r"(?:"
    r"(?:下轮|下一轮|后续|未来)?(?:目标|期望值|预期值|设定目标|目标值)\s*(?:为|是|定为|设为|[:=：])"
    r"|\b(?:target|goal|aim)(?:\s+(?:value|score))?(?:\s+for\s+[\w-]+)?\s*(?:is|are|set\s+to|[:=])\s*"
    r")",
    re.IGNORECASE,
)
_CONDITIONAL_PROSPECTIVE_RE = re.compile(
    r"(?:"
    r"(?:^|[，,；;\s])(?:如果|若|倘若|假如|一旦).{0,24}(?:下轮|下一轮|后续|未来|将|能|可|再)"
    r"|\b(?:if|assuming|suppose)\b.{0,32}\b(?:next\s+round|will|would|could|can)\b"
    r")",
    re.IGNORECASE,
)
_ACTUALIZED_CLAIM_RE = re.compile(
    r"(?:"
    r"实测|测得|测出|已测|已达|达到|达标|达成|满足|符合|实现|取得|获得|超过"
    r"|(?:均|都|同|皆)(?:已)?(?:为|是|达|达到|达成|满足|符合|超过|测得|实测为?|实现|获得|取得|等于|=)"
    r"|\b(?:measured|achieved|reached|attained|obtained|scored|yielded|met|exceeded|passed|satisfied)\b"
    r"|\b(?:both|all|each)\b.{0,24}\b(?:are|is|were|was|measured|achieved|scored|reached|met|exceeded|satisfied|attained|obtained|equal|equals|have|show|yielded)\b"
    r")",
    re.IGNORECASE,
)
_COMPARISON_OP_RE = re.compile(
    r"(?:优于|高于|低于|胜过|差于|不如|超过|弱于|强于|相比|对比|对照|较|"
    r"\b(?:outperform\w*|better\s+than|worse\s+than|higher\s+than|lower\s+than|above|below|exceed\w*|compared\s+(?:to|with)|versus|vs\.?)\b)",
    re.IGNORECASE,
)
_JOINT_EQUATING_ZH_RE = re.compile(
    r"(?:均|都|同|皆)(?:已)?(?:为|是|达|达到|达成|满足|符合|超过|测得|实测为?|实现|获得|取得|等于|=)"
)
_JOINT_EQUATING_EN_RE = re.compile(
    r"\b(?:both|all|each)\b.{0,24}\b(?:are|is|were|was|measured|achieved|scored|reached|met|exceeded|satisfied|attained|obtained|equal|equals|have|show|yielded)\b",
    re.IGNORECASE,
)
_CJK_RE = re.compile(r"[\u3400-\u9fff]")
_DIRECT_MEASURED_NUM_RE = re.compile(
    r"(?:"
    r"(?:实测|测得|测出|均为|都为|都是|同为|皆为|为|是|等于|=|:|：|\b(?:is|are|was|were|measured|achieved|scored|reached|met|exceeded|attained|obtained|equals?)\b)\s*[-]?\d+(?:\.\d+)?"
    r"|(?:已?达到|已?达成|已?满足|已?符合|已?超过|已?实现|已?取得|已?获得|实测|测得)\s*(?:了)?(?:目标值?|阈值|标准|参考值|预期值?)?\s*[-]?\d+(?:\.\d+)?"
    r"|\b(?:measured|achieved|reached|met|exceeded|attained|obtained|scored)\s+(?:the\s+)?(?:target(?:\s+value)?|threshold|goal|cutoff)?\s*(?:of\s+)?[-]?\d+(?:\.\d+)?"
    r")",
    re.IGNORECASE,
)


def prepare(conn, task, *, metric_details=None):
    """Read immutable published outputs outside the writer, within the frozen task's scope."""
    from . import v623_endpoints

    rid, visible = task["run_id"], task["visible_refs_json"]
    rows = conn.execute("""
        WITH visible(ref) AS (SELECT value FROM json_each(?))
        SELECT m.report_ref AS ref FROM visible
          JOIN v62_module_reports m ON m.report_ref=visible.ref
          JOIN v62_modules owner USING(module_instance_id)
          WHERE m.run_id=? AND owner.goal_version=?
        UNION ALL
        SELECT a.artifact_ref FROM visible JOIN artifacts a ON a.artifact_ref=visible.ref
          WHERE a.run_id=? AND a.origin='JOB_OUTPUT' AND a.published=1
        ORDER BY ref""", (visible, rid, task["goal_version"], rid)).fetchall()
    by_source, aliases = {}, {}
    for row in rows:
        source = row["ref"]
        metrics = v623_endpoints.registered(conn, rid, source)
        if not metrics:
            continue
        by_source[source] = {metric["metric_ref"] for metric in metrics}
        if metric_details is not None:
            metric_details.update((m["metric_ref"], m) for m in metrics)
        compact = v623_endpoints.compact_rows(metrics, source_ref=source)
        for metric, short in zip(metrics, compact, strict=True):
            aliases[source + "#" + short["key"]] = metric["metric_ref"]
    return by_source, aliases


def resolve_delivered(conn, task, root, turn, decision, inventory, *, received_metrics=None, metric_details=None):
    """Resolve each selected wire key or unique delivered source#metric_id against its delivered source."""
    from . import v623_endpoints, v623_exposure

    by_source, aliases = inventory
    proofs = v623_exposure.received(conn, run_id=root["run_id"], task_id=task["task_id"],
                                    lease_id=root["lease_id"], thread_id=root["thread_id"], turn_id=turn,
                                    aliases=aliases, by_source=True)
    delivered = {key: proof for key, proof in proofs.items() if key[1] in by_source.get(key[0], ())}
    if received_metrics is not None:
        received_metrics.update((ref, proof) for (_, ref), proof in delivered.items())

    # Lazily resolve metric_id ONLY for sources that already have delivered rows.
    source_metric_ids = {}

    def _metric_id_for(source, ref):
        if metric_details and ref in metric_details:
            return metric_details[ref].get("metric_id")
        if source not in source_metric_ids:
            registered = v623_endpoints.registered(conn, root["run_id"], source)
            source_metric_ids[source] = {m["metric_ref"]: m.get("metric_id") for m in registered}
        return source_metric_ids[source].get(ref)

    sources = set(decision.get("evidence_refs", ()))
    selected = {}
    for citation in decision.get("metric_refs", ()):
        matches = [(source, ref) for source, ref in delivered
                   if citation == ref or aliases.get(source + "#" + citation) == ref or
                   (citation.startswith(source + "#") and aliases.get(citation) == ref)]
        if len(matches) > 1 and sources:
            scoped = [key for key in matches if key[0] in sources]
            if scoped:
                matches = scoped
        # Auto-bind unique human-readable source#<metric_id> strictly within that source's delivered rows.
        if not matches and isinstance(citation, str) and "#" in citation:
            src_part, suffix = citation.rsplit("#", 1)
            if src_part and suffix:
                id_matches = [
                    (source, ref) for source, ref in delivered
                    if source == src_part and _metric_id_for(source, ref) == suffix
                ]
                if len(id_matches) == 1:
                    matches = id_matches
                elif len(id_matches) > 1:
                    choices = {
                        alias for alias, ref in aliases.items()
                        if (alias.rsplit("#", 1)[0], ref) in id_matches
                    }
                    raise SchemaInvalid(
                        "Multiple delivered rows on this source share that metric name; choose a delivered cite (source#key)",
                        details={"reason": "endpoint_ambiguous", "field": "metric_refs",
                                 "options": sorted(choices)},
                    )
        if not matches:
            raise ScopeDenied("Select a row delivered to this Lead, or read the source's endpoint page first",
                              details={"reason": "endpoint_not_received", "field": "metric_refs",
                                       "citation": citation})
        if len(matches) > 1:
            choices = {key for key, ref in aliases.items() if (key.rsplit("#", 1)[0], ref) in matches}
            raise SchemaInvalid("Choose the intended delivered source and row",
                                details={"reason": "endpoint_ambiguous", "field": "metric_refs",
                                         "options": sorted(choices)})
        key, = matches
        source, ref = key
        if ref in selected:
            raise SchemaInvalid("Select each concrete endpoint once",
                                details={"reason": "duplicate_endpoint", "field": "metric_refs"})
        selected[ref] = delivered[key]
    if "metric_refs" in decision:
        decision["metric_refs"] = list(selected)
        decision["evidence_refs"] = list(dict.fromkeys([*decision["evidence_refs"],
                                                       *(p["source_ref"] for p in selected.values())]))
    return selected


def _normalize_subject_token(value, *, allow_single_ascii=False):
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    tok = raw.upper()
    if tok.isdigit() or tok in _GENERIC_SUBJECT_TOKENS or raw in _GENERIC_SUBJECT_TOKENS:
        return None
    if _CJK_RE.search(raw):
        return raw
    if len(tok) >= 2:
        return tok
    if allow_single_ascii and len(tok) == 1 and tok.isalpha():
        return tok
    return None


def _entry_tokens(entry):
    """Extract ordered (canonical_token, display_label) pairs from one candidate/sample dict."""
    pairs = []
    seen = set()
    for key in (
        "sequence", "binder_sequence",
        "sample", "sample_id", "object", "object_id", "subject",
        "candidate_id", "design_id", "member_id", "specimen",
        "record_id", "entry", "compound_id", "compound", "material",
        "id", "name", "label", "variant", "variant_id",
    ):
        raw = entry.get(key)
        if not isinstance(raw, str) or not raw.strip():
            continue
        allow_single = key in ("sample", "sample_id", "object", "object_id", "subject",
                               "candidate", "candidate_id", "specimen", "name", "label", "id",
                               "variant", "variant_id")
        tok = _normalize_subject_token(raw, allow_single_ascii=allow_single)
        if tok and tok not in seen:
            seen.add(tok)
            pairs.append((tok, raw.strip()))
    return pairs


def _resolve_json_pointer_ancestors(doc, pointer):
    """Walk an RFC 6901 JSON Pointer inside `doc`, returning ancestor nodes from nearest container outward.

    Strictly follows the pointer's own path (e.g. `/samples/0/score` -> `[doc['samples'][0], doc['samples'], doc]`),
    so object attribution binds to `samples[0]` and NEVER crosses over to sibling arrays such as `candidates`.
    """
    if not isinstance(doc, (dict, list)) or not isinstance(pointer, str) or not pointer.startswith("/"):
        return None
    tokens = [
        part.replace("~1", "/").replace("~0", "~")
        for part in pointer.lstrip("/").split("/")
    ]
    if not tokens:
        return None
    chain = [doc]
    cur = doc
    for tok in tokens:
        if isinstance(cur, dict) and tok in cur:
            cur = cur[tok]
            chain.append(cur)
        elif isinstance(cur, list) and tok.isdigit():
            idx = int(tok)
            if 0 <= idx < len(cur):
                cur = cur[idx]
                chain.append(cur)
            else:
                return None
        else:
            return None
    return list(reversed(chain))


def _extract_subject_index(conn, run_id, metric_details, by_source, *, extra_artifact_refs=()):
    """Map visible metrics and sources to their unambiguous candidate/sample/specimen identities."""
    assets = ArtifactService(conn)
    artifact_docs = {}

    def _load_doc(art_ref):
        if art_ref in artifact_docs:
            return artifact_docs[art_ref]
        doc = None
        try:
            meta = assets.describe(art_ref)
            if meta.get("run_id") == run_id and int(meta.get("bytes") or 0) <= 2 * 1024 * 1024:
                raw = assets.read_bytes(art_ref)
                parsed = json.loads(raw.decode("utf-8"))
                if isinstance(parsed, dict):
                    doc = parsed
        except Exception:
            doc = None
        artifact_docs[art_ref] = doc
        return doc

    metric_to_objs = {}
    metric_obj_label = {}
    obj_tokens = {}  # obj_key -> set of raw tokens
    obj_labels = {}  # obj_key -> preferred display label

    def _register_obj(primary, label, all_toks):
        obj_tokens.setdefault(primary, set()).update(all_toks)
        obj_labels.setdefault(primary, label)

    def _register_doc_containers(doc):
        """Register ALL candidate/sample lists present in a container doc into the run object universe."""
        if not isinstance(doc, dict):
            return {}
        found_lists = {}
        for key in _CONTAINER_LIST_KEYS:
            val = doc.get(key)
            if isinstance(val, list) and val and all(isinstance(x, dict) for x in val):
                found_lists[key] = val
                for item in val:
                    pairs = _entry_tokens(item)
                    if pairs:
                        primary, label = pairs[0]
                        _register_obj(primary, label, [p[0] for p in pairs])
        return found_lists

    for metric_ref, metric in (metric_details or {}).items():
        if not isinstance(metric, dict):
            continue
        objs_for_metric = set()
        first_label = None
        art_ref = metric.get("artifact_ref")
        doc = _load_doc(art_ref) if art_ref else None
        container_lists = _register_doc_containers(doc) if isinstance(doc, dict) else {}

        # 1) Exact JSON Pointer parent container in selectors/metric (strictly binds to pointer's own path,
        #    NEVER falling back across sibling arrays such as `samples` -> `candidates[0]`).
        selectors = metric.get("selectors") or {}
        has_explicit_pointer = False
        pointer_candidates = []
        if isinstance(selectors, dict):
            for pkey in ("json_pointer", "pointer", "path"):
                pval = selectors.get(pkey)
                if isinstance(pval, str) and pval.startswith("/"):
                    pointer_candidates.append(pval)
            for pval in selectors.values():
                if isinstance(pval, str) and pval.startswith("/") and pval not in pointer_candidates:
                    pointer_candidates.append(pval)
        for pkey in ("json_pointer", "pointer"):
            pval = metric.get(pkey)
            if isinstance(pval, str) and pval.startswith("/") and pval not in pointer_candidates:
                pointer_candidates.append(pval)

        if pointer_candidates:
            has_explicit_pointer = True
            if isinstance(doc, dict):
                multi_ptr = len(pointer_candidates) > 1
                for ptr in pointer_candidates:
                    ancestors = _resolve_json_pointer_ancestors(doc, ptr)
                    if not ancestors:
                        continue
                    # Walk from nearest container outward, checking non-root dict ancestors first.
                    non_root = ancestors[:-1]
                    matched_pairs = None
                    for node in non_root:
                        if isinstance(node, dict):
                            pairs = _entry_tokens(node)
                            if pairs:
                                matched_pairs = pairs
                                break
                    # Only inspect root doc itself if it does NOT contain multiple sibling container lists.
                    if not matched_pairs and len(container_lists) <= 1 and isinstance(doc, dict):
                        root_pairs = _entry_tokens(doc)
                        if root_pairs:
                            matched_pairs = root_pairs
                    if matched_pairs:
                        primary, label = matched_pairs[0]
                        objs_for_metric.add(primary)
                        first_label = first_label or label
                        _register_obj(primary, label, [p[0] for p in matched_pairs])
                        if not multi_ptr:
                            break

        # Legacy bare integer index selector ONLY when the document has exactly one unambiguous container list.
        if not objs_for_metric and not has_explicit_pointer and len(container_lists) == 1 and isinstance(selectors, dict):
            only_list = next(iter(container_lists.values()))
            for sel_val in selectors.values():
                if isinstance(sel_val, int) and not isinstance(sel_val, bool):
                    if 0 <= sel_val < len(only_list):
                        pairs = _entry_tokens(only_list[sel_val])
                        if pairs:
                            primary, label = pairs[0]
                            objs_for_metric.add(primary)
                            first_label = first_label or label
                            _register_obj(primary, label, [p[0] for p in pairs])
                            break

        # 2) Explicit per-row scope/selector object identity (e.g. scope={"sample": "甲"}).
        if not objs_for_metric:
            for container in (metric.get("scope"), selectors):
                if not isinstance(container, dict):
                    continue
                raw_pairs = []
                for key in _SUBJECT_SCOPE_KEYS:
                    raw_val = container.get(key)
                    if not isinstance(raw_val, str) or not raw_val.strip():
                        continue
                    allow_single = key in ("sample", "sample_id", "object", "object_id", "subject",
                                           "candidate", "candidate_id", "specimen", "name", "label",
                                           "variant", "variant_id")
                    tok = _normalize_subject_token(raw_val, allow_single_ascii=allow_single)
                    if tok:
                        raw_pairs.append((tok, raw_val.strip()))
                if raw_pairs:
                    primary, label = raw_pairs[0]
                    objs_for_metric.add(primary)
                    first_label = first_label or label
                    _register_obj(primary, label, [p[0] for p in raw_pairs])
                    break

        # 3) Top-level object/sample field on the metric record itself.
        if not objs_for_metric:
            for key in ("object", "subject", "sample", "candidate", "label"):
                raw_val = metric.get(key)
                tok = _normalize_subject_token(raw_val, allow_single_ascii=True)
                if tok:
                    objs_for_metric.add(tok)
                    first_label = first_label or raw_val.strip()
                    _register_obj(tok, raw_val.strip(), [tok])
                    break

        # 4) Container doc fallback ONLY when metric carried NO explicit JSON Pointer AND the doc has
        #    exactly one container list (never crossing over sibling arrays such as candidates vs samples).
        if not objs_for_metric and not has_explicit_pointer and len(container_lists) == 1:
            for cand in next(iter(container_lists.values())):
                pairs = _entry_tokens(cand)
                if pairs:
                    primary, label = pairs[0]
                    objs_for_metric.add(primary)
                    first_label = first_label or label
                    _register_obj(primary, label, [p[0] for p in pairs])

        if objs_for_metric:
            metric_to_objs[metric_ref] = frozenset(objs_for_metric)
            if len(objs_for_metric) == 1 and first_label:
                metric_obj_label[metric_ref] = first_label

    # Also register any sample/candidate objects present in run materials or extra visible artifacts
    # so unmeasured companion samples (e.g. Sample B when only Sample A was measured) are known.
    scan_refs = list(extra_artifact_refs or ())
    if conn is not None and run_id:
        try:
            g_row = conn.execute("SELECT materials_json FROM v6_goals WHERE run_id=?", (run_id,)).fetchone()
            if g_row and g_row[0]:
                mats = json.loads(g_row[0])
                if isinstance(mats, list):
                    for item in mats:
                        if isinstance(item, str):
                            scan_refs.append(item)
                        elif isinstance(item, dict) and isinstance(item.get("artifact_ref"), str):
                            scan_refs.append(item["artifact_ref"])
        except Exception:
            pass
    for ref in dict.fromkeys(scan_refs):
        if ref and ref not in artifact_docs:
            doc = _load_doc(ref)
            if isinstance(doc, dict):
                _register_doc_containers(doc)
                for key in ("sample", "sample_id", "object", "candidate", "candidate_id"):
                    raw_val = doc.get(key)
                    tok = _normalize_subject_token(raw_val, allow_single_ascii=True)
                    if tok:
                        _register_obj(tok, raw_val.strip(), [tok])

    # Retain only tokens that unambiguously identify a single candidate/sample object in this Run.
    token_owners = {}
    for obj_key, toks in obj_tokens.items():
        for tok in toks:
            token_owners.setdefault(tok, set()).add(obj_key)
    token_to_obj = {tok: next(iter(owners)) for tok, owners in token_owners.items() if len(owners) == 1}

    source_to_objs = {}
    for source, mrefs in (by_source or {}).items():
        objs = set()
        for mref in mrefs:
            objs.update(metric_to_objs.get(mref, ()))
        if objs:
            source_to_objs[source] = frozenset(objs)
    return metric_to_objs, source_to_objs, token_to_obj, set(obj_tokens), obj_labels, metric_obj_label


def _mentioned_objects(text, token_to_obj):
    if not text or not token_to_obj:
        return set()
    found = set()
    for tok, obj in token_to_obj.items():
        if _CJK_RE.search(tok):
            if tok in text:
                found.add(obj)
        elif len(tok) == 1:
            # Single ASCII letter (e.g., "A", "B"): case-sensitive boundary match, avoiding English article "A <lower>".
            for m in re.finditer(rf"(?<![A-Za-z0-9_]){re.escape(tok)}(?![A-Za-z0-9_])", text):
                after = text[m.end():m.end() + 3]
                if tok == "A" and re.match(r"\s+[a-z]", after):
                    continue
                found.add(obj)
                break
        else:
            if re.search(rf"(?<![A-Za-z0-9_]){re.escape(tok)}(?![A-Za-z0-9_])", text, re.IGNORECASE):
                found.add(obj)
    return found


def _clause_has_quantitative_claim(clause, selected_displays):
    if not clause:
        return False
    if _METRIC_PLACEHOLDER_RE.search(clause) or _ROW_CITATION_RE.search(clause):
        return True
    if _QUANT_VALUE_RE.search(clause) or _DIRECT_MEASURED_NUM_RE.search(clause):
        return True
    for disp in selected_displays:
        if disp and len(disp) >= 3 and disp in clause:
            return True
    return False


def _has_actualized_claim(clause):
    """True when a clause asserts an already-achieved/measured value (never exempted by '目标'/'target')."""
    if not clause:
        return False
    if _CONDITIONAL_PROSPECTIVE_RE.search(clause):
        return False
    return bool(_ACTUALIZED_CLAIM_RE.search(clause))


def _is_prospective_clause(clause):
    """True ONLY for genuine forward plans/hypotheses/goal-setting predicates — NEVER skips actualized claims."""
    if not clause:
        return False
    if _CONDITIONAL_PROSPECTIVE_RE.search(clause):
        return True
    if _has_actualized_claim(clause):
        return False
    return bool(_PROSPECTIVE_OR_EXPLORATORY_RE.search(clause) or _GOAL_SETTING_PREDICATE_RE.search(clause))


def _selected_display_tokens(selected, metric_details):
    selected_displays = set()
    for ref in selected or ():
        detail = (metric_details or {}).get(ref) or {}
        disp = detail.get("display")
        if isinstance(disp, str) and disp.strip():
            selected_displays.add(disp.strip())
            num_head = disp.strip().split()[0]
            if len(num_head) >= 3 and any(ch.isdigit() for ch in num_head):
                selected_displays.add(num_head)
        val = detail.get("value")
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            sval = format(val, "g") if isinstance(val, float) else str(val)
            if len(sval) >= 3:
                selected_displays.add(sval)
    return selected_displays


_OBJECT_SCOPE_KEYS = frozenset({
    "sample", "sample_id", "object", "object_id", "subject",
    "candidate", "candidate_id", "sequence", "binder_sequence",
    "specimen", "member_id", "variant", "variant_id", "design_id",
    "entry", "record_id", "compound", "compound_id", "material",
    "name", "label",
})

_CONDITION_KEYS = (
    "stage", "measurement_stage", "target_stage",
    "substrate_id", "substrate", "substrate_name",
    "temperature_c", "temperature", "ph",
    "duration_minutes", "timepoint_minutes", "timepoint",
    "condition_key", "assay", "endpoint", "target_endpoint",
    "buffer", "concentration", "mask", "chain", "block_index",
    "model_preset", "msa_mode", "num_recycles", "seed",
)

_MODEL_CAPABILITY_PREFIXES = (
    "enzyme-dltkcat", "enzyme-catapro", "enzyme-catpred",
    "enzyme-mpnn-epistasis", "enzyme-thermompnn", "enzyme-sa-mpnn",
    "dltkcat", "catapro", "catpred", "thermompnn",
    "boltz", "protenix", "rfpeptides", "rfdiffusion", "alphafold",
    "esmfold", "chai", "ligandmpnn", "proteinmpnn", "openfold",
)


def _normalize_source_type(raw):
    if not isinstance(raw, str) or not raw.strip():
        return None
    low = raw.strip().lower()
    if low in ("model_prediction", "prediction", "predicted", "model", "in_silico"):
        return "model_prediction"
    if low in ("experimental_measurement", "observed", "experimental", "experimental_observation", "wet_lab", "measured", "instrument_measurement"):
        return "experimental_measurement"
    if low in ("derived_analysis", "analysis", "derived_transform"):
        return "derived_analysis"
    if low in ("literature_extraction", "literature"):
        return "literature_extraction"
    if low == "unclassified":
        return "unclassified"
    return None


def _resolve_pointer_container(doc, pointer):
    """Return the enclosing dict/row referenced by a JSON pointer (read-only, no recomputation)."""
    if not isinstance(doc, (dict, list)) or not isinstance(pointer, str) or not pointer.startswith("/"):
        return None
    parts = [p.replace("~1", "/").replace("~0", "~") for p in pointer.lstrip("/").split("/") if p != ""]
    if not parts:
        return doc if isinstance(doc, dict) else None
    cur = doc
    last_dict = doc if isinstance(doc, dict) else None
    for part in parts[:-1]:
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        elif isinstance(cur, list) and part.isdigit() and 0 <= int(part) < len(cur):
            cur = cur[int(part)]
        else:
            break
        if isinstance(cur, dict):
            last_dict = cur
    return last_dict


_PIPELINE_SUMMARY_STAT_IDS = frozenset({
    "n_variants", "n_observed_variants", "n_target_observed_variants",
    "n_epistasis_quads", "n_jobs", "n_candidates", "n_passing", "n_failed",
    "n_rows", "n_samples", "n_records", "n_models", "n_cohorts",
    "total_variants", "observed_variants_count", "target_observed_variants_count",
    "concordant_favorable", "n_concordant_favorable", "n_target_paired_variants",
})

_PIPELINE_SUMMARY_UNITS = frozenset({
    "variants", "quads", "jobs", "candidates", "records", "rows", "models", "cohorts",
})


def _extract_doc_conditions(doc):
    conds = {}
    if not isinstance(doc, dict):
        return conds
    for k in _CONDITION_KEYS:
        if k in doc and doc[k] is not None and doc[k] != "":
            conds[k] = doc[k]
    if isinstance(doc.get("conditions"), dict):
        for k, v in doc["conditions"].items():
            if v is not None and v != "":
                conds.setdefault(str(k), v)
    return conds


def _extract_operand_provenance(art_doc, ptr, value, *, role, default_unit=None, source_ref=None):
    """Extract per-operand object, conditions, unit, and source from an operand JSON pointer."""
    op_doc = _resolve_pointer_container(art_doc, ptr) if (art_doc is not None and isinstance(ptr, str) and ptr.startswith("/")) else None
    obj_label = None
    if isinstance(op_doc, dict):
        pairs = _entry_tokens(op_doc)
        if pairs:
            obj_label = pairs[0][1]
    conds = _extract_doc_conditions(op_doc)
    unit = None
    if isinstance(op_doc, dict):
        raw_u = op_doc.get("unit") or op_doc.get("units")
        if isinstance(raw_u, str) and raw_u.strip():
            unit = raw_u.strip()
    if unit is None and isinstance(default_unit, str) and default_unit.strip():
        unit = default_unit.strip()
    op_src = (op_doc.get("source_ref") if isinstance(op_doc, dict) else None) or source_ref
    return {
        "role": role,
        "value": value,
        **({"pointer": ptr} if ptr else {}),
        **({"object": obj_label} if obj_label else {}),
        **({"conditions": conds} if conds else {}),
        **({"unit": unit} if unit else {}),
        **({"source_ref": op_src} if op_src else {}),
    }


def _resolve_reading_provenance(conn, run_id, detail, src, *, manifest_cache, artifact_cache, doc_cache):
    """Derive multidimensional provenance (source_type, scale, conditions, operands, capability) read-only."""
    from ..artifacts import ArtifactService
    from . import manifest as p0_manifest

    art_ref = detail.get("artifact_ref") or src or ""
    job_id = detail.get("job_id")
    output_name = detail.get("output_name")
    metric_id = detail.get("metric_id") or detail.get("observable") or ""

    if art_ref and art_ref not in artifact_cache:
        row = conn.execute(
            "SELECT artifact_ref, origin, kind, job_id, media_type, provenance_json FROM artifacts WHERE artifact_ref=? AND (run_id=? OR run_id IS NULL)",
            (art_ref, run_id),
        ).fetchone()
        artifact_cache[art_ref] = dict(row) if row else {}
    art_meta = artifact_cache.get(art_ref) or {}
    if not job_id and art_meta.get("job_id"):
        job_id = art_meta["job_id"]

    job_record = None
    if job_id:
        if job_id not in manifest_cache:
            manifest_cache[job_id] = p0_manifest.read_manifest(conn, job_id, missing_ok=True)
        job_record = manifest_cache[job_id]

    art_doc = None
    if art_ref:
        if art_ref not in doc_cache:
            loaded = None
            try:
                if (art_meta.get("media_type") or "").startswith("application/json") or (art_meta.get("kind") or "").endswith("json") or art_meta:
                    loaded = ArtifactService(conn).read_json(art_ref)
            except Exception:
                loaded = None
            doc_cache[art_ref] = loaded if isinstance(loaded, dict) else None
        art_doc = doc_cache[art_ref]

    selectors = detail.get("selectors") if isinstance(detail.get("selectors"), dict) else {}
    operand_roles = ()
    if "left" in detail and "right" in detail:
        operand_roles = ("left", "right")
    elif "numerator" in detail and "denominator" in detail:
        operand_roles = ("numerator", "denominator")
    is_multi_operand = bool(operand_roles) or sum(
        1 for v in selectors.values() if isinstance(v, str) and v.startswith("/")
    ) > 1
    primary_ptr = (
        selectors.get("pointer")
        or selectors.get("json_pointer")
        or (None if is_multi_operand else next((v for v in selectors.values() if isinstance(v, str) and v.startswith("/")), None))
    )
    row_doc = _resolve_pointer_container(art_doc, primary_ptr) if (art_doc is not None and primary_ptr) else None

    decl = {}
    metric_spec = {}
    capability = None
    adm = (job_record or {}).get("admission") if isinstance(job_record, dict) else None
    if isinstance(adm, dict):
        cap_obj = adm.get("capability")
        if isinstance(cap_obj, dict) and cap_obj.get("id"):
            capability = f"{cap_obj['id']}@{cap_obj.get('version', '')}".rstrip("@")
        for d in adm.get("output_declarations") or ():
            if isinstance(d, dict) and (d.get("name") == output_name or (not output_name and len(adm.get("output_declarations") or ()) == 1)):
                decl = d
                break
        mspecs = decl.get("metric_specs")
        if isinstance(mspecs, dict) and metric_id in mspecs and isinstance(mspecs[metric_id], dict):
            metric_spec = mspecs[metric_id]
    if not capability and isinstance(detail.get("method"), dict) and detail["method"].get("id"):
        m_obj = detail["method"]
        capability = f"{m_obj['id']}@{m_obj.get('version', '')}".rstrip("@")

    # 1) Authoritative source_type: strictly separates model_prediction vs experimental_measurement vs derived_analysis.
    source_type = (
        _normalize_source_type(detail.get("source_type"))
        or _normalize_source_type(detail.get("nature"))
        or (_normalize_source_type(detail.get("scope", {}).get("source_type")) if isinstance(detail.get("scope"), dict) else None)
        or (_normalize_source_type(row_doc.get("source_type")) if isinstance(row_doc, dict) else None)
    )
    if source_type is None:
        decl_nature = decl.get("nature")
        if decl_nature == "model_prediction":
            source_type = "model_prediction"
        elif decl_nature == "observed":
            source_type = "experimental_measurement"
        elif decl_nature == "analysis":
            ptr_low = str(primary_ptr or "").lower()
            mid_low = str(metric_id or "").lower()
            unit_low = str(detail.get("unit") or metric_spec.get("unit") or "").strip().lower()
            op_low = str(detail.get("op") or metric_spec.get("op") or "").strip().lower()
            is_pipeline_stat = (
                mid_low in _PIPELINE_SUMMARY_STAT_IDS
                or (op_low == "integer/1" and unit_low in _PIPELINE_SUMMARY_UNITS)
            )
            if is_pipeline_stat:
                source_type = "derived_analysis"
            elif any(tok in ptr_low for tok in ("/activity_models", "/coupled_stability", "/formal_model", "/model_pred")) or mid_low.startswith(("predicted_", "model_")):
                source_type = "model_prediction"
            elif any(tok in ptr_low for tok in ("/experimental_epistasis", "/experimental_measurements", "/experimental/", "/measurements/")) or mid_low.startswith(("measured_", "experimental_")):
                source_type = "experimental_measurement"
            else:
                source_type = "derived_analysis"
    if source_type is None:
        origin = art_meta.get("origin")
        kind = str(art_meta.get("kind") or "").lower()
        if kind in ("v62_source_extraction", "v62_evidence_review"):
            source_type = "literature_extraction"
        elif kind in ("instrument_measurement", "experimental_observation", "experimental_data", "assay_result", "wet_lab_measurement"):
            source_type = "experimental_measurement"
        elif origin == "INGEST" and art_ref:
            obs_row = conn.execute(
                "SELECT payload_json FROM events WHERE run_id=? AND kind='v6.observation.added' "
                "AND json_extract(payload_json,'$.artifact_ref')=? ORDER BY event_id DESC LIMIT 1",
                (run_id, art_ref),
            ).fetchone()
            if obs_row:
                obs_payload = json.loads(obs_row["payload_json"] or "{}")
                acq = obs_payload.get("acquisition") if isinstance(obs_payload.get("acquisition"), dict) else {}
                source_type = "derived_analysis" if acq.get("derived_from") else "experimental_measurement"
        if source_type is None and kind in ("enzyme_activity_scores", "enzyme_stability_scores", "enzyme_mpnn_epistasis", "model_prediction"):
            source_type = "model_prediction"
        if source_type is None and kind == "derived_transform":
            source_type = "derived_analysis"
        if source_type is None and isinstance(art_doc, dict):
            source_type = _normalize_source_type(art_doc.get("source_type") or art_doc.get("nature"))
        if source_type is None and capability:
            cap_base = capability.split("@", 1)[0].lower()
            if cap_base.startswith(_MODEL_CAPABILITY_PREFIXES):
                source_type = "model_prediction"
        if source_type is None:
            source_type = "unclassified"

    # 2) Dimensional scale & display precision (no recomputation).
    scale = {}
    unit = detail.get("unit")
    if unit is not None:
        scale["unit"] = unit
    src_unit = detail.get("source_unit") or metric_spec.get("source_unit")
    if src_unit:
        scale["source_unit"] = src_unit
    scale_factor = detail.get("scale") if "scale" in detail and not isinstance(detail.get("scale"), dict) else metric_spec.get("scale")
    if scale_factor is not None:
        scale["scale_factor"] = scale_factor
    places = detail.get("places") if detail.get("places") is not None else metric_spec.get("places")
    if places is not None:
        scale["places"] = places
    op_name = detail.get("op") or metric_spec.get("op")
    if op_name:
        scale["op"] = op_name
    scale_label = None
    if isinstance(detail.get("scale"), dict) and detail["scale"].get("label"):
        scale_label = detail["scale"]["label"]
    elif isinstance(detail.get("scale_label"), str) and detail["scale_label"].strip():
        scale_label = detail["scale_label"].strip()
    elif isinstance(row_doc, dict) and isinstance(row_doc.get("scale"), str) and row_doc["scale"].strip():
        scale_label = row_doc["scale"].strip()
    if scale_label:
        scale["label"] = scale_label

    # 3) Build per-operand provenance FIRST so multi-operand readings preserve each operand's own
    #    object, conditions, unit, and source without conflating operand A's conditions onto the whole result.
    operand_items = []
    default_op_unit = src_unit or (unit if op_name != "ratio/1" else None)
    if operand_roles:
        for role in operand_roles:
            ptr = selectors.get(role) if isinstance(selectors, dict) else None
            operand_items.append(
                _extract_operand_provenance(
                    art_doc,
                    ptr,
                    detail[role],
                    role=role,
                    default_unit=default_op_unit,
                    source_ref=art_ref or src or None,
                )
            )
    elif is_multi_operand and isinstance(selectors, dict):
        for role, ptr in selectors.items():
            if isinstance(ptr, str) and ptr.startswith("/"):
                operand_items.append(
                    _extract_operand_provenance(
                        art_doc,
                        ptr,
                        detail.get(role),
                        role=str(role),
                        default_unit=default_op_unit,
                        source_ref=art_ref or src or None,
                    )
                )

    # 4) Experimental / run conditions (only shared recorded metadata; never assign operand A's unique
    #    condition as the top-level condition of an A - B cross-condition reading).
    conditions = {}
    if isinstance(detail.get("conditions"), dict):
        for k, v in detail["conditions"].items():
            if v is not None and v != "":
                conditions[str(k)] = v
    if isinstance(detail.get("scope"), dict):
        for k, v in detail["scope"].items():
            if k in _OBJECT_SCOPE_KEYS or k == "source_type" or v is None or v == "":
                continue
            conditions.setdefault(str(k), v)
    if operand_items:
        # Lift ONLY conditions shared identically across every operand into top-level `conditions`.
        all_op_conds = [item.get("conditions") or {} for item in operand_items]
        if all_op_conds and all(all_op_conds):
            common_keys = set(all_op_conds[0].keys())
            for c in all_op_conds[1:]:
                common_keys &= set(c.keys())
            for k in sorted(common_keys):
                vals = [c[k] for c in all_op_conds]
                if all(v == vals[0] for v in vals[1:]):
                    conditions.setdefault(k, vals[0])
        conflicting_keys = {
            k
            for k in set().union(*(c.keys() for c in all_op_conds))
            if len({json.dumps(c[k], sort_keys=True) for c in all_op_conds if k in c}) > 1
        }
    else:
        conflicting_keys = set()
        if isinstance(row_doc, dict):
            for k, v in _extract_doc_conditions(row_doc).items():
                conditions.setdefault(k, v)
    if isinstance(art_doc, dict):
        for k, v in _extract_doc_conditions(art_doc).items():
            if k not in conflicting_keys:
                conditions.setdefault(k, v)
    if isinstance(adm, dict) and isinstance(adm.get("parameters"), dict):
        for k in _CONDITION_KEYS:
            v = adm["parameters"].get(k)
            if v is not None and v != "" and isinstance(v, (str, int, float, bool)) and k not in conflicting_keys:
                conditions.setdefault(k, v)

    # 5) Operands (reuse plugin-derived operands & selectors; never fabricate multi-operands or recompute).
    operands = None
    if "numerator" in detail and "denominator" in detail:
        operands = {
            "op": op_name or "ratio/1",
            "numerator": detail["numerator"],
            "denominator": detail["denominator"],
            **({"selectors": dict(selectors)} if selectors else {}),
            **({"items": operand_items} if operand_items else {}),
        }
        for item in operand_items:
            operands[f"{item['role']}_detail"] = item
    elif "left" in detail and "right" in detail:
        operands = {
            "op": op_name or "difference/1",
            "left": detail["left"],
            "right": detail["right"],
            **({"selectors": dict(selectors)} if selectors else {}),
            **({"items": operand_items} if operand_items else {}),
        }
        for item in operand_items:
            operands[f"{item['role']}_detail"] = item
    elif isinstance(detail.get("operands"), dict) and detail["operands"]:
        operands = dict(detail["operands"])
    elif isinstance(detail.get("denominators"), dict) and detail["denominators"]:
        operands = dict(detail["denominators"])
    elif isinstance(row_doc, dict) and isinstance(row_doc.get("operands"), dict) and row_doc["operands"]:
        operands = dict(row_doc["operands"])
    elif isinstance(row_doc, dict) and {"wt", "a", "b", "ab"} <= set(row_doc.keys()):
        operands = {k: row_doc[k] for k in ("wt", "a", "b", "ab", "delta_a", "delta_b", "delta_ab", "epsilon") if k in row_doc}
    elif operand_items:
        operands = {
            **({"op": op_name} if op_name else {}),
            "selectors": dict(selectors),
            "items": operand_items,
        }
    elif selectors:
        operands = {"selectors": dict(selectors), **({"op": op_name} if op_name else {})}

    return {
        "source_type": source_type,
        "scale": scale,
        "conditions": conditions,
        "operands": operands,
        "capability": capability,
    }


def build_formal_readings(conn, run_id, selected, metric_details, inventory):
    """Build structured formal readings strictly from concrete selected, delivered metric rows.

    Preserves multidimensional provenance (`source_type`, `scale`, `conditions`, `operands`, `capability`)
    directly from verified metric metadata and sealed outputs without recomputing or fabricating operands.
    """
    if not selected:
        return []
    by_source, aliases = inventory
    rev_aliases = {}
    for alias, mref in (aliases or {}).items():
        src = alias.rsplit("#", 1)[0]
        rev_aliases.setdefault((src, mref), alias)
    metric_to_objs, _, _, _, obj_labels, metric_obj_label = _extract_subject_index(
        conn, run_id, metric_details, by_source
    )
    manifest_cache, artifact_cache, doc_cache = {}, {}, {}
    readings = []
    for mref, proof in selected.items():
        detail = (metric_details or {}).get(mref) or {}
        src = proof.get("source_ref") or detail.get("artifact_ref") or ""
        cite = rev_aliases.get((src, mref))
        if not cite and src and isinstance(mref, str):
            cite = f"{src}#{mref.removeprefix('metric_')[:12]}"
        objs = metric_to_objs.get(mref, frozenset())
        prov = _resolve_reading_provenance(
            conn,
            run_id,
            detail,
            src,
            manifest_cache=manifest_cache,
            artifact_cache=artifact_cache,
            doc_cache=doc_cache,
        )
        op_items = (prov.get("operands") or {}).get("items") if isinstance(prov.get("operands"), dict) else None
        op_objs = list(dict.fromkeys(item["object"] for item in (op_items or ()) if item.get("object")))
        if len(op_objs) > 1 or len(objs) > 1:
            obj_key = None
            obj_label = None
            multi_objects = op_objs if op_objs else sorted(obj_labels.get(o, o) for o in objs)
        else:
            obj_key = next(iter(objs)) if len(objs) == 1 else None
            obj_label = metric_obj_label.get(mref) or (obj_labels.get(obj_key) if obj_key else (op_objs[0] if len(op_objs) == 1 else None))
            multi_objects = None
        readings.append({
            "metric_ref": mref,
            "source_ref": src,
            "cite": cite,
            "object": obj_label,
            "object_key": obj_key,
            **({"objects": multi_objects} if multi_objects else {}),
            "metric_id": detail.get("metric_id") or detail.get("observable"),
            "value": detail.get("value"),
            "display": detail.get("display"),
            "unit": detail.get("unit"),
            "source_type": prov["source_type"],
            "scale": prov["scale"],
            "conditions": prov["conditions"],
            "operands": prov["operands"],
            **({"capability": prov["capability"]} if prov["capability"] else {}),
            "output_name": detail.get("output_name"),
            "delivery_event_id": proof.get("event_id"),
        })
    return readings


def build_formal_readings_from_used_endpoints(conn, run_id, used_endpoints):
    """Rebuild structured formal readings from exported research_report used_endpoints."""
    from . import v623_endpoints
    if not used_endpoints:
        return []
    metric_details = {}
    by_source = {}
    selected = {}
    aliases = {}
    by_src_list = {}
    for item in used_endpoints:
        mref = item["metric_ref"]
        src = item["source_ref"]
        reading = item.get("reading") or {}
        metric_details[mref] = reading
        by_source.setdefault(src, set()).add(mref)
        by_src_list.setdefault(src, []).append(reading)
        selected[mref] = {"source_ref": src, "event_id": item.get("event_id")}
    for src, metrics in by_src_list.items():
        registered = v623_endpoints.registered(conn, run_id, src)
        src_metrics = registered if registered else metrics
        for m, row in zip(src_metrics, v623_endpoints.compact_rows(src_metrics, source_ref=src), strict=True):
            aliases[f"{src}#{row['key']}"] = m["metric_ref"]
            if m["metric_ref"] not in metric_details:
                metric_details[m["metric_ref"]] = m
            by_source.setdefault(src, set()).add(m["metric_ref"])
    return build_formal_readings(conn, run_id, selected, metric_details, (by_source, aliases))


def _resolve_citation_row_objs(src, key_or_id, aliases, by_source, metric_details, metric_to_objs, source_to_objs):
    """Resolve an explicit source#key or source#metric_id citation to its exact row object(s) & metadata."""
    full = f"{src}#{key_or_id}"
    mref = (aliases or {}).get(full)
    if mref:
        return set(metric_to_objs.get(mref, ())), mref, (metric_details or {}).get(mref) or {}
    # Try unique metric_id match on this source
    matched_refs = [
        ref for ref in by_source.get(src, ())
        if ((metric_details or {}).get(ref) or {}).get("metric_id") == key_or_id
    ]
    if len(matched_refs) == 1:
        ref = matched_refs[0]
        return set(metric_to_objs.get(ref, ())), ref, (metric_details or {}).get(ref) or {}
    if matched_refs:
        objs = set().union(*(metric_to_objs.get(r, ()) for r in matched_refs))
        return objs, matched_refs[0], (metric_details or {}).get(matched_refs[0]) or {}
    return set(source_to_objs.get(src, ())), None, {}


def _extract_joint_unbacked_cosubjects(clause, selected_objs, obj_labels):
    """Catch prose like '甲乙均为 1.36' or 'SampleA and SampleB both measured 1.36' even if B has no metric yet."""
    if not clause or not selected_objs:
        return []
    found = []
    sel_labels = {obj_labels.get(o, o) for o in selected_objs} | set(selected_objs)
    if _JOINT_EQUATING_ZH_RE.search(clause):
        for lbl in sorted(sel_labels, key=len, reverse=True):
            if not lbl or lbl not in clause:
                continue
            esc = re.escape(lbl)
            # Pattern 1: "<A>[、和与及,]?<B>(?:实测|测得|得分|评分|结果)?(?:均|都|同|皆)(?:已)?(?:为|是|达|达到|达成|满足|...)"
            m1 = re.search(
                rf"{esc}[、和与及,\s]{{0,2}}([\u3400-\u9fff]{{1,4}}|[A-Za-z][A-Za-z0-9_-]{{0,18}}?)"
                rf"(?:实测|测得|得分|评分|结果|读数|数值)?(?:均|都|同|皆)(?:已)?(?:为|是|达|达到|达成|满足|符合|超过|测得|实测为?|实现|获得|取得|等于|=)",
                clause,
            )
            if m1:
                other = m1.group(1).strip()
                if other and other not in sel_labels and other.upper() not in _GENERIC_SUBJECT_TOKENS and other not in _GENERIC_SUBJECT_TOKENS:
                    found.append(other)
            # Pattern 2: "<B>[、和与及,]?<A>(?:实测|...)?(?:均|都|同|皆)(?:已)?..."
            m2 = re.search(
                rf"(?:^|[，,；;\s])([\u3400-\u9fff]{{1,4}}|[A-Za-z][A-Za-z0-9_-]{{0,18}}?)[、和与及,\s]{{0,2}}{esc}"
                rf"(?:实测|测得|得分|评分|结果|读数|数值)?(?:均|都|同|皆)(?:已)?(?:为|是|达|达到|达成|满足|符合|超过|测得|实测为?|实现|获得|取得|等于|=)",
                clause,
            )
            if m2:
                other = m2.group(1).strip()
                if other and other not in sel_labels and other.upper() not in _GENERIC_SUBJECT_TOKENS and other not in _GENERIC_SUBJECT_TOKENS:
                    found.append(other)
    if _JOINT_EQUATING_EN_RE.search(clause):
        for lbl in sorted(sel_labels, key=len, reverse=True):
            if not lbl:
                continue
            esc = re.escape(lbl)
            for pat in (
                rf"\b(?:both\s+)?{esc}\s+and\s+([A-Za-z][A-Za-z0-9_-]{{0,24}})\b",
                rf"\b(?:both\s+)?([A-Za-z][A-Za-z0-9_-]{{0,24}})\s+and\s+{esc}\b",
            ):
                for m in re.finditer(pat, clause, re.IGNORECASE):
                    other = m.group(1).strip()
                    if other and other.upper() not in {s.upper() for s in sel_labels} and other.upper() not in _GENERIC_SUBJECT_TOKENS:
                        found.append(other)
    return list(dict.fromkeys(found))


def _extract_explicit_clause_subject(prefix_text):
    """Extract an explicitly named subject (e.g. '样本乙的实测结果', '乙实测', 'Sample B measured')
    immediately preceding an explicit metric citation when the subject isn't already in token_to_obj."""
    if not isinstance(prefix_text, str) or not prefix_text.strip():
        return None
    patterns = (
        # Chinese noun + identifier: "样本乙的实测结果为...", "候选B的读数为..."
        r"(?:样本|样品|候选|对象|材料|分子|设计|变体)\s*([^\W\d_的]{1,3}?|[A-Za-z0-9][A-Za-z0-9_-]{0,19})\s*(?:的)?(?:实测|测得|结果|读数|数值|得分|评分|指标|为|是|等于|[:=：])",
        # Direct short Chinese/ASCII subject before measurement verb: "乙实测...", "乙的实测结果为..."
        r"^\s*([^\W\d_的]{1,3}?|[A-Za-z][A-Za-z0-9_-]{1,20})\s*(?:的)?(?:实测|测得)(?:结果|读数|数值|得分|评分)?",
        # Direct 1-2 char subject or ASCII ID immediately before copula: "乙为...", "SampleB: ..."
        r"^\s*([^\W\d_的]{1,2}?|[A-Za-z][A-Za-z0-9_-]{1,20})\s*(?:为|是|[:=：])",
        # English noun + identifier: "Sample B measured...", "Candidate X scored..."
        r"\b(?:sample|candidate|specimen|object|variant|compound|material)\s+([A-Za-z0-9_-]{1,20})\b",
        # English identifier + verb: "SampleB measured..."
        r"^\s*([A-Za-z][A-Za-z0-9_-]{1,20})\s+(?:measured|scored|yielded|achieved|equals?|=|:)",
    )
    for pat in patterns:
        m = re.search(pat, prefix_text, re.IGNORECASE)
        if not m:
            continue
        raw = m.group(1).strip()
        if not raw or raw in _GENERIC_SUBJECT_TOKENS or raw.upper() in _GENERIC_SUBJECT_TOKENS:
            continue
        tok = _normalize_subject_token(raw, allow_single_ascii=True)
        if tok and tok not in _GENERIC_SUBJECT_TOKENS and tok.upper() not in _GENERIC_SUBJECT_TOKENS:
            return tok
    return None


def verify_cross_candidate_attribution(conn, run_id, decision, selected, metric_details, inventory):
    """Validate optional explicit structured `formal_bindings` / `metric_bindings` without intercepting free text.

    Track 2.1: Closeout NEVER runs clause-splitting or keyword heuristics over free-text `rationale` / `reason`.
    Leads may freely write hypotheses, disagreements, comparisons, and next-round quantitative targets at closeout;
    formal quantitative tables are derived strictly from concrete selected, delivered metric rows.
    """
    if not selected or decision.get("stop_reason") in INCOMPLETE_STOPS:
        return
    if not any(op.get("op") == "close_run" for op in decision.get("ops", ())):
        return
    has_structured = any(isinstance(decision.get(f), list) and decision.get(f) for f in ("formal_bindings", "metric_bindings"))
    if not has_structured:
        return
    by_source, aliases = inventory
    metric_to_objs, source_to_objs, token_to_obj, _, obj_labels, _ = _extract_subject_index(
        conn, run_id, metric_details, by_source, extra_artifact_refs=decision.get("evidence_refs", ())
    )
    selected_objs = set().union(*(metric_to_objs.get(ref, ()) for ref in selected))
    if not selected_objs:
        return

    def _row_summary(mref, citation=None):
        det = (metric_details or {}).get(mref) or {}
        objs = sorted(obj_labels.get(o, o) for o in metric_to_objs.get(mref, ()))
        return {
            "citation": citation or mref,
            "metric_ref": mref,
            "metric_id": det.get("metric_id") or det.get("observable"),
            "value": det.get("display") or det.get("value"),
            "unit": det.get("unit"),
            "row_objects": objs,
        }

    def _reject(mismatches, *, claimed_objs=()):
        sel_names = sorted(obj_labels.get(o, o) for o in selected_objs)
        claim_names = sorted(obj_labels.get(o, o) for o in claimed_objs)
        first = mismatches[0] if mismatches else None
        if first and first.get("row_objects") and first.get("claimed_objects"):
            detail_msg = (
                f"Metric row {first.get('citation')} ({first.get('metric_id')}={first.get('value')}) "
                f"belongs to {first['row_objects']} and cannot be bound to {first['claimed_objects']}."
            )
        else:
            detail_msg = (
                f"Selected delivered metric(s) belong to {sel_names}, not {claim_names or ['unspecified']}."
            )
        raise SchemaInvalid(
            "A structured formal binding must reference a delivered metric row belonging to that same object. "
            f"{detail_msg}",
            details={
                "reason": "cross_candidate_metric_mismatch",
                "field": "metric_refs",
                "selected_objects": sel_names,
                "claimed_objects": claim_names,
                "mismatches": mismatches,
            },
        )

    # Optional explicit structured formal_bindings / metric_bindings if supplied on the decision.
    for binding_field in ("formal_bindings", "metric_bindings"):
        bindings = decision.get(binding_field)
        if not isinstance(bindings, list):
            continue
        for entry in bindings:
            if not isinstance(entry, dict):
                continue
            target_raw = entry.get("object") or entry.get("sample") or entry.get("candidate") or entry.get("subject")
            cit = entry.get("metric_ref") or entry.get("cite")
            if not isinstance(target_raw, str) or not isinstance(cit, str):
                continue
            target_tok = _normalize_subject_token(target_raw, allow_single_ascii=True)
            target_obj = token_to_obj.get(target_tok, target_tok) if target_tok else target_raw.strip()
            resolved_ref = aliases.get(cit, cit)
            if "#" in cit and resolved_ref == cit:
                src_p, key_p = cit.rsplit("#", 1)
                row_objs, resolved_ref, _ = _resolve_citation_row_objs(
                    src_p, key_p, aliases, by_source, metric_details, metric_to_objs, source_to_objs
                )
            else:
                row_objs = set(metric_to_objs.get(resolved_ref, ()))
            if row_objs and target_obj and target_obj not in row_objs:
                info = _row_summary(resolved_ref or cit, citation=cit)
                info["claimed_objects"] = [target_raw.strip()]
                _reject([info], claimed_objs=[target_obj])


def audit_formal_reading_endorsement(
    conn,
    run_id,
    *,
    texts,
    formal_readings,
    metric_details=None,
    by_source=None,
    extra_artifact_refs=(),
    zh=True,
):
    """Audit whether closing prose asserts measured values for objects absent from concrete formal_readings.

    Free prose plans/targets/hypotheses/comparisons (e.g. '甲实测 1.36，乙下轮目标是 3') pass without overclaim.
    Unbacked measured claims (e.g. '甲乙均为 1.36' when only 甲 has a selected reading) keep 乙 out of
    formal_readings and flag overclaim_detected=True with a grounded formal_summary mentioning only backed rows.
    """
    formal_readings = list(formal_readings or ())
    selected_objs = {r["object_key"] for r in formal_readings if r.get("object_key")}
    endorsed_labels = list(dict.fromkeys(r["object"] for r in formal_readings if r.get("object")))

    metric_to_objs, _, token_to_obj, _, obj_labels, _ = _extract_subject_index(
        conn, run_id, metric_details or {}, by_source or {}, extra_artifact_refs=extra_artifact_refs
    )
    for r in formal_readings:
        if r.get("object_key") and r.get("object"):
            obj_labels.setdefault(r["object_key"], r["object"])
            tok = _normalize_subject_token(r["object"], allow_single_ascii=True)
            if tok and tok not in token_to_obj:
                token_to_obj[tok] = r["object_key"]

    selected_displays = set()
    for r in formal_readings:
        for raw in (r.get("display"), r.get("value")):
            if isinstance(raw, str) and len(raw.strip()) >= 3:
                selected_displays.add(raw.strip())
                head = raw.strip().split()[0]
                if len(head) >= 3 and any(c.isdigit() for c in head):
                    selected_displays.add(head)
            elif isinstance(raw, (int, float)) and not isinstance(raw, bool):
                s = format(raw, "g") if isinstance(raw, float) else str(raw)
                if len(s) >= 3:
                    selected_displays.add(s)

    unendorsed = []
    if selected_objs:
        for text in texts or ():
            if not isinstance(text, str) or not text.strip():
                continue
            for clause in _CLAUSE_SPLIT_RE.split(text):
                clause = clause.strip()
                if not clause or _is_prospective_clause(clause):
                    continue
                if not _clause_has_quantitative_claim(clause, selected_displays):
                    continue
                clause_objs = _mentioned_objects(clause, token_to_obj)
                unbacked_in_clause = clause_objs - selected_objs
                joint_equating = bool(_JOINT_EQUATING_ZH_RE.search(clause) or _JOINT_EQUATING_EN_RE.search(clause))
                if joint_equating:
                    for o in sorted(unbacked_in_clause):
                        unendorsed.append(obj_labels.get(o, o))
                    for extra_co in _extract_joint_unbacked_cosubjects(clause, selected_objs, obj_labels):
                        unendorsed.append(extra_co)
                elif unbacked_in_clause:
                    if not (clause_objs & selected_objs):
                        # Clause asserts a measured number solely for unbacked object(s)
                        for o in sorted(unbacked_in_clause):
                            unendorsed.append(obj_labels.get(o, o))
                    elif not _COMPARISON_OP_RE.search(clause):
                        # Non-comparison clause naming both backed and unbacked objects with a measured value
                        # Check if unbacked object itself is directly paired with a measured number
                        for o in sorted(unbacked_in_clause):
                            lbl = obj_labels.get(o, o)
                            if re.search(
                                rf"{re.escape(lbl)}\s*(?:也|亦)?(?:已?达到|已?达成|已?满足|已?符合|已?实现|已?超过|实测|测得|为|是|=|:|：|\b(?:measured|achieved|reached|met|scored|attained|is|are|was|were)\b)\s*(?:了)?(?:目标值?|阈值|标准|参考值|(?:the\s+)?(?:target(?:\s+value)?|threshold))?\s*(?:of\s+)?[-]?\d",
                                clause,
                                re.IGNORECASE,
                            ):
                                unendorsed.append(lbl)

    unendorsed = list(dict.fromkeys(unendorsed))
    overclaim = bool(unendorsed)

    # Generate concise formal summary strictly from concrete formal_readings.
    parts = []
    for r in formal_readings:
        val_txt = r.get("display")
        if val_txt is None:
            unit = r.get("unit")
            val_txt = f"{r.get('value')} {unit}".strip() if unit and unit != "1" else str(r.get("value"))
        metric_name = r.get("metric_id") or "metric"
        cite = r.get("cite") or r.get("source_ref") or ""
        if r.get("object"):
            parts.append(f"{r['object']} {metric_name}={val_txt} ({cite})" if cite else f"{r['object']} {metric_name}={val_txt}")
        else:
            parts.append(f"{metric_name}={val_txt} ({cite})" if cite else f"{metric_name}={val_txt}")

    if zh:
        base = "正式读数仅来自已选已送达指标行：" + "；".join(parts) + "。" if parts else "本次结题未绑定正式定量指标行。"
        if overclaim:
            base += f"自由叙述中涉及但缺少已选实测读数背书的对象（{'、'.join(unendorsed)}）未纳入正式结果。"
    else:
        base = ("Formal readings derived strictly from selected delivered metric rows: " + "; ".join(parts) + ".") if parts else "No formal quantitative metric rows were bound at closeout."
        if overclaim:
            base += f" Objects mentioned in narrative without selected delivered readings ({', '.join(unendorsed)}) are excluded from formal results."

    return {
        "endorsed_objects": endorsed_labels,
        "unendorsed_narrative_objects": unendorsed,
        "overclaim_detected": overclaim,
        "formal_summary": base,
    }


def lead_read_sources(conn, task, root):
    """Return sources previously delivered or read by a Run Lead under the same Goal version."""
    from . import v623_exposure

    run_id = root["run_id"] if hasattr(root, "keys") and "run_id" in root.keys() else None
    goal_version = task["goal_version"] if hasattr(task, "keys") and "goal_version" in task.keys() else None
    if not run_id:
        return set()
    read_refs = set()
    # 1) Any endpoint delivery event on a Run-scope Lead task of the same Goal version with acknowledged turn.
    if goal_version is not None:
        rows = conn.execute(
            """SELECT e.payload_json FROM events e
               JOIN v6_decision_tasks t ON t.run_id=e.run_id
                 AND t.task_id=json_extract(e.payload_json,'$.task_id')
               WHERE e.run_id=? AND e.kind=? AND t.scope='run' AND t.goal_version=?
                 AND EXISTS (SELECT 1 FROM p0_root_deliveries d
                             WHERE d.run_id=e.run_id AND d.thread_id=e.actor
                               AND d.turn_id=json_extract(e.payload_json,'$.turn_id')
                               AND d.method='turn/start' AND d.state='acknowledged')""",
            (run_id, v623_exposure.EVENT, goal_version),
        ).fetchall()
        for row in rows:
            try:
                payload = json.loads(row[0])
            except Exception:
                continue
            for ep in payload.get("endpoints") or ():
                src = ep.get("source_ref")
                if isinstance(src, str) and src:
                    read_refs.add(src)
        # 2) Any completed gx_read_artifact call by a Run-scope Lead under the same Goal version.
        call_rows = conn.execute(
            """SELECT json_extract(n.request_json,'$.arguments.ref') AS ref, c.result_json
               FROM p0_v6_native_calls n
               JOIN p0_root_calls c USING(thread_id,turn_id,call_id)
               JOIN p0_roots r ON r.thread_id=n.thread_id AND r.run_id=?
               JOIN v6_decision_tasks t ON t.task_id=r.task_id AND t.run_id=r.run_id
               WHERE t.scope='run' AND t.goal_version=?
                 AND json_extract(n.request_json,'$.tool')='gx_read_artifact'
                 AND json_extract(n.request_json,'$.arguments.ref') IS NOT NULL""",
            (run_id, goal_version),
        ).fetchall()
        for row in call_rows:
            ref = row[0]
            if not isinstance(ref, str) or not ref:
                continue
            try:
                body = json.loads(row[1]) if row[1] else None
            except Exception:
                body = None
            if isinstance(body, dict) and not body.get("error") and not body.get("decision_refusal"):
                read_refs.add(ref)
    return read_refs


def _has_direct_quantitative_assertion(decision, source_ref):
    """True when the closing text makes a direct quantitative reference to source_ref."""
    texts = [
        decision.get("rationale") or "",
        *(op.get("reason") or "" for op in decision.get("ops", ()) if op.get("op") == "close_run"),
    ]
    combined = "\n".join(t for t in texts if isinstance(t, str))
    if not combined:
        return False
    if f"{{{{metric:{source_ref}:" in combined or f"{source_ref}#" in combined:
        return True
    if source_ref in combined:
        for clause in _CLAUSE_SPLIT_RE.split(combined):
            if source_ref in clause and _QUANT_VALUE_RE.search(clause):
                return True
    return False


def verify(conn, task, root, turn, decision, inventory, *, closing, selected=None,
           claim_covered_refs=None, read_process_refs=None):
    """Fence actor receipts and resolve explicit citations inside the adoption transaction."""
    from . import v623_exposure

    by_source, aliases = inventory
    all_refs = set().union(*by_source.values())
    deliveries = v623_exposure.received(conn, run_id=root["run_id"], task_id=task["task_id"],
                                        lease_id=root["lease_id"], thread_id=root["thread_id"], turn_id=turn,
                                        aliases=aliases, by_source=selected is not None)
    if selected is None:
        exposures = deliveries
    else:
        exposures = {ref: proof for (source, ref), proof in deliveries.items() if ref in by_source.get(source, ())}
        # Keep the exact source/official delivery selected in prepare. A second delivery
        # of the same immutable endpoint via another report cannot substitute for it.
        for ref, proof in selected.items():
            current = deliveries.get((proof["source_ref"], ref))
            if current is None or current["event_id"] < proof["event_id"]:
                raise ScopeDenied("The selected endpoint delivery is no longer in the deciding Lead's scope",
                                  details={"reason": "endpoint_not_received", "field": "metric_refs"})
        exposures.update(selected)
    received = {ref for ref, proof in exposures.items() if ref in by_source.get(proof["source_ref"], ())}
    used = set()
    for citation in decision.get("metric_refs", []):
        ref = aliases.get(citation, citation)
        if ref not in all_refs:
            raise ScopeDenied("The decision cites an endpoint outside this Goal's frozen Lead scope")
        if ref not in received:
            raise ScopeDenied("The cited endpoint must reach this Lead in a brief or successful endpoint read",
                              details={"metric_ref": ref, "reason": "endpoint_not_received"})
        if ref in used:
            raise SchemaInvalid("Multiple citations resolve to the same concrete endpoint")
        used.add(ref)
    stop_reason = decision.get("stop_reason")
    if stop_reason is not None and not closing:
        raise SchemaInvalid("A stop reason belongs to a decision that closes the Run")
    unread = all_refs - received
    cited_sources = by_source.keys() & set(decision["evidence_refs"])
    missing = {ref for ref in cited_sources if not used.intersection(by_source[ref])}
    inherited_process_refs = set()
    if closing and missing and stop_reason not in INCOMPLETE_STOPS:
        covered = set(claim_covered_refs or ())
        known_read = set(read_process_refs or ())
        for ref in list(missing):
            was_read = bool(received.intersection(by_source[ref])) or (ref in known_read)
            if not was_read or _has_direct_quantitative_assertion(decision, ref):
                continue
            # Process materials reuse existing read receipts without row-by-row re-typing:
            # either covered by adopted claim lineage, or already read by the Lead when the
            # closing decision selects concrete quantitative metric_refs from primary outputs.
            if ref in covered or (bool(used) and ref in known_read):
                missing.remove(ref)
                inherited_process_refs.add(ref)
    if closing and missing and stop_reason not in INCOMPLETE_STOPS:
        positions = [i for i, ref in enumerate(decision["evidence_refs"]) if ref in missing]
        fields = [f"evidence_refs[{i}]" for i in positions[:MAX_MISSING_FIELDS]]
        details = {"reason": "endpoint_use_unspecified", "source_refs": sorted(missing),
                   "field": fields[0], "missing_fields": fields}
        if len(positions) > len(fields):
            details["more_missing_fields"] = len(positions) - len(fields)
        raise SchemaInvalid("For each listed source you used, keep it in evidence_refs and add a received "
                            "endpoint (source#row) from it to metric_refs. Drop unused sources from evidence_refs. "
                            "For an incomplete close, give the applicable stop_reason.", details=details)
    if closing and stop_reason == "UNREAD_EVIDENCE" and not unread:
        raise SchemaInvalid("An unread-evidence stop requires a published endpoint this Lead has not received")
    result = {"received_metric_refs": sorted(received), "used_metric_refs": sorted(used),
              "unread_metric_refs": sorted(unread),
              "receipts": {ref: exposures[ref] for ref in sorted(received)},
              **({"stop_reason": stop_reason} if stop_reason else {})}
    if inherited_process_refs:
        result["inherited_process_refs"] = sorted(inherited_process_refs)
    return result
