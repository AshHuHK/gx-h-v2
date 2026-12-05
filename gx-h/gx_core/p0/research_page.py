"""A short reading of the accepted conclusion, original predictions and subsequent decisions."""
import re


def _excerpt(text, limit):
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    part = text[:limit]
    sentences = list(re.finditer(r"[。！？]|[.!?](?=\s|$)", part))
    if sentences:
        return part[:sentences[-1].end()] + " …"
    # Avoid hacking a single long sentence mid-clause or mid-number: finish within a bounded lookahead
    # or fall back to a clean clause/whitespace boundary.
    ext = text[:limit + 60]
    next_sent = re.search(r"[。！？]|[.!?](?=\s|$)", ext[limit:])
    if next_sent:
        end_pos = limit + next_sent.end()
        return text[:end_pos] + (" …" if end_pos < len(text) else "")
    clauses = list(re.finditer(r"[；;，,、]|\s+", part))
    if clauses and clauses[-1].start() >= limit // 2:
        return part[:clauses[-1].start()].rstrip("；;，,、 ") + "…"
    return part.rstrip() + "…"


_SENTENCE = re.compile(r"(?<=[。！？])|(?<=[.!?])\s+")
_RECOMMEND = re.compile(r"须|应当|应单列|应分|优先|分别报告|建议|recommend|should|report separately", re.I)
_CONTRAST = re.compile(r"反例|反驳|推翻|衰减|仅在|无法|反向|contradict|counterexample|only when|opposite", re.I)
_MEASURE = re.compile(r"\d+\.\d+|\d+/\d+|\d+\s*(?:Å|°|deg|%)")
_NARROWED = re.compile(r"依预登记收窄|撤回|推翻|counterexample|we (?:narrowed|withdrew|rejected)", re.I)
_ACTION = re.compile(r"因此|故在|据此|这使|重新安排|另行登记|补读|追加|改用|转而|停止|收窄|委派|"
                     r"therefore|we (?:will|chose|selected|stopped|narrowed)|follow.up", re.I)


def _finding(text, limit):
    """Keep a contiguous passage from one paragraph of the Lead's conclusion."""
    if len(text) <= limit:
        return text.strip()
    passages = []
    for paragraph in re.split(r"\n\s*\n", text):
        sentences = [s.strip() for s in _SENTENCE.split(paragraph) if s.strip()]
        for i, sentence in enumerate(sentences):
            start = i
            while start > max(0, i-2) and len(" ".join(sentences[start-1:i+1])) <= limit:
                start -= 1
            passage = re.sub(r"(?<=[。！？]) +", "", " ".join(sentences[start:i+1]))
            advice = bool(_RECOMMEND.search(sentence))
            measured = bool(_MEASURE.search(passage))
            revised = bool(_NARROWED.search(sentence)) and start < i
            passages.append(((revised, advice and measured, advice, bool(_CONTRAST.search(sentence)) and measured, measured), passage))
    return _excerpt(max(passages, key=lambda p:p[0])[1], limit) if passages else ""


def _target(item, zh):
    p = item["prediction"]
    method = p.get("method") or p.get("external_endpoint") or {}
    metric = method.get("metric_id")
    parameters = method.get("parameters", {})
    if metric in ("missed_present", "blocks_missed_observed") and p.get("operator") == "eq" and parameters.get("endpoint"):
        mask = {"common_ca":"Cα", "common_backbone":("共同主链" if zh else "common backbone")}
        endpoint = {"rmsd_A":"RMSD", "angle_deg":("拟合角" if zh else "fit angle")}
        target = p["threshold"]
        if metric == "missed_present" and target in (0, 1):
            rule = (("有遗漏" if target else "无遗漏") if zh else ("a miss" if target else "no misses"))
        else:
            rule = f"{target} " + ("段遗漏" if zh else "blocks missed")
        atom_selection = parameters.get("mask", "")
        return " ".join(filter(None, [mask.get(atom_selection, atom_selection), endpoint.get(parameters["endpoint"], parameters["endpoint"]), rule]))
    statement = item["statement"]
    if metric in ("pair_delta_A", "median_delta_A", "pair_delta_deg", "median_delta_deg", "n_contact_residue_pairs") and "block_index" in parameters:
        interval = re.search(r"[A-Z][a-z]{2}\d+[–—-][A-Z][a-z]{2}\d+", statement)
        window = interval[0] if interval else ("窗索引 " if zh else "block index ") + str(parameters["block_index"])
        if metric.startswith("median_"):
            pair = ""
        else:
            labels = set(re.findall(r"(?<![A-Za-z0-9])([A-Z0-9]/[A-Z0-9])(?![A-Za-z0-9])", statement))
            pair = next(iter(labels)) if len(labels) == 1 else ("链对 " if zh else "pair ") + str(parameters.get("pair", ""))
        if metric == "n_contact_residue_pairs":
            quantity = "接触残基对数" if zh else "contacting residue pairs"
        else:
            mask = {"common_ca":"Cα","common_backbone":("共同主链" if zh else "common backbone")}.get(parameters.get("mask"), "")
            endpoint = ("角度" if zh else "angle") if metric.endswith("_deg") else "RMSD"
            if metric.startswith("median_"):
                endpoint = (f"(链对 {endpoint} 中位数)" if zh else f"(median pair {endpoint})")
            quantity = f"{mask} Δ{endpoint}".strip()
        statement = f"{window} · " + " ".join(filter(None, (pair, quantity)))
    else:
        statement = _excerpt(statement, 50 if zh else 105)
    op = {"eq":"=", "ge":"≥", "gt":">", "le":"≤", "lt":"<"}.get(p.get("operator"), p.get("operator"))
    if op is not None and "threshold" in p:
        unit = method.get("unit")
        rule = f"{op} {p['threshold']}" + (f" {unit}" if unit and unit != "1" else "")
        statement += f" ({rule})"
    return statement


def _action_rank(action, metric_methods):
    jobs = any(j["job_id"] for j in action["jobs"])
    ops = {op["op"] for op in action["operations"]}
    changed = jobs or bool(action.get("claim_revisions")) or bool(ops.intersection(("stop_branch","cancel_node","open_branch")))
    enacted = "ENACTED" in action.get("report_statuses", {}).values()
    methods = {metric_methods[m] for m in action["metric_refs"] if m in metric_methods}
    return (changed, len(methods) > 1, enacted, jobs, bool(methods), action["event_id"])


def _action_text(action, limit):
    sentences = [s.strip() for s in _SENTENCE.split(action["rendered_rationale"]) if s.strip()]
    if action["objectives"] and any(j["job_id"] for j in action["jobs"]):
        commissioned = re.compile(r"另行登记|补读|各测一次|we commissioned", re.I)
        choice = next((s for s in sentences if commissioned.search(s) and len(s) <= limit and
                       not re.search(r"若|如果|\bif\b", s, re.I)), None)
        if choice:
            return choice
        question = _SENTENCE.split(action["objectives"][0])[0].strip()
        if len(question) > limit and "是否" in question and "，" in question:
            head, ask = question.split("是否", 1)
            clause = ask.split("，", 1)[0]
            if clause and len(head + clause) + 3 <= limit:
                return head + "是否" + clause.rstrip("？?") + "？"
        return _excerpt(question, limit)
    choice = next((s for s in reversed(sentences) if _ACTION.search(s) and len(s) <= limit), None)
    return choice or _excerpt(next(iter(action["objectives"]), action["rendered_rationale"]), limit)


def _block_thresholds(predictions, zh):
    rules = []
    for item in predictions:
        method = item["prediction"].get("method") or {}
        p = method.get("parameters", {})
        if method.get("metric_id") not in ("missed_present", "blocks_missed_observed"):
            continue
        if all(k in p for k in ("endpoint","effect_minimum","zero_limit","minimum_evaluable")):
            rules.append((p["endpoint"],p["effect_minimum"],p["zero_limit"],p["minimum_evaluable"]))
    parts = []
    for endpoint,e,z,k in dict.fromkeys(rules):
        if endpoint not in ("angle_deg","rmsd_A"):
            continue
        unit = "°" if endpoint == "angle_deg" else " Å"
        name = ("角度" if zh else "angle") if endpoint == "angle_deg" else "RMSD"
        parts.append(f"{name} {e}{unit}/{z}{unit} (≥{k})")
    if not parts or len(parts) > 2:
        return ""
    prefix = "效应/近零阈值（最少可评窗口）" if zh else "Effect/near-zero cutoffs (minimum evaluable blocks) "
    return prefix + ", ".join(parts) + "."


def _cell(text):
    return " ".join(str(text).split()).replace("|", r"\|")


def _observations(prediction, assessment, output_labels, materials, zh):
    observations = []
    metric = (prediction.get("method") or prediction.get("external_endpoint") or {}).get("metric_id")
    for item in assessment.get("results", []):
        label = output_labels.get(item["artifact_ref"]) or ", ".join(
            materials[sha] for sha in item.get("matched_data_sha256", []) if sha in materials)
        value = str(item["value"])
        if isinstance(item["value"], float):
            short = format(item["value"], ".6g")
            if float(short) != prediction.get("threshold") or item["value"] == prediction.get("threshold"):
                value = short
            if metric in ("pair_delta_A", "median_delta_A", "pair_delta_deg", "median_delta_deg") and item["value"] > 0:
                value = "+" + value
        if item.get("unit") and item["unit"] != "1":
            value += " " + item["unit"]
        counts = item.get("denominators") or {}
        if "blocks_missed_observed" in counts and "blocks_evaluable" in counts:
            n, d = counts["blocks_missed_observed"], counts["blocks_evaluable"]
            fraction = f"{n}/{d} " + ("段遗漏" if zh else "evaluable blocks missed")
            if metric == "blocks_missed_observed":
                value = fraction
            elif metric == "missed_present" and item["value"] in (0, 1):
                value = ("有遗漏" if item["value"] else "无遗漏") if zh else ("Present" if item["value"] else "Absent")
                value += f" ({fraction})"
            else:
                value += f" ({fraction})"
        elif "denominator" in counts:
            num = counts.get("numerator")
            den = counts["denominator"]
            value += f" ({num}/{den})" if num is not None else (f" (分母 {den})" if zh else f" (denominator {den})")
        observations.append(f"{label} {value}" if label else value)
    if observations:
        return _excerpt(", ".join(observations), 220)
    gaps = {g["kind"] for g in assessment.get("gaps", [])}
    if "out_of_scientific_scope" in gaps:
        return "登记范围与输出不匹配" if zh else "The output did not match the registered scope"
    if "unavailable_metric" in gaps:
        return "端点缺测" if zh else "Endpoint unavailable"
    return "无合格读数" if zh else "No qualifying reading"


def complete_decision(result):
    """Display the entire rendered closing decision with the readings that decision used."""
    decision = result["final_decision"]
    rendered = decision["rendered"]
    language = result.get("presentation", {}).get("language")
    chinese = language == "zh" if language else bool(re.search(r"[\u3400-\u9fff]", result["goal"]))
    def label(en, zh):
        return zh if chinese else en
    opening = [p for p in dict.fromkeys([rendered["reason"].strip(), rendered["rationale"].strip()]) if p]
    lines = [label("# Closing decision", "# 完整结题决定"), ""]
    for para in opening:
        lines.extend([para, ""])
    if rendered["unresolved"]:
        lines.extend([label("## Limitations", "## 适用范围与未决问题"), "",
                      *("- " + item for item in rendered["unresolved"]), ""])
    readings = decision.get("formal_readings") or decision.get("used_endpoints", [])
    if readings:
        lines.extend([label("## Cited readings", "## 决定引用的读数"), ""])
        for item in readings:
            if "reading" in item:
                reading = item["reading"]
                metric = reading.get("metric_id") or reading["observable"]
                value = reading.get("display")
                if value is None:
                    value = " ".join(str(x) for x in (reading["value"], reading.get("unit")) if x is not None)
                src_label = reading.get("output_name") or item["source_ref"]
                ev_id = item["event_id"]
                obj_prefix = ""
            else:
                metric = item.get("metric_id") or "metric"
                value = item.get("display")
                if value is None:
                    unit = item.get("unit")
                    value = " ".join(str(x) for x in (item.get("value"), unit) if x is not None and x != "1")
                src_label = item.get("cite") or item.get("output_name") or item.get("source_ref")
                ev_id = item.get("delivery_event_id")
                obj_prefix = f"{item['object']} · " if item.get("object") else ""
            st_suffix = f" · [{_source_type_label(item.get('source_type'), chinese)}]" if item.get("source_type") else ""
            lines.append(f"- {obj_prefix}{metric} · {value}{st_suffix} · "
                         f"{src_label} · "
                         f"{label('delivery event', '送达事件')} {ev_id}")
        lines.append("")
    if decision.get("evidence_refs"):
        lines.extend([label("## Evidence", "## 依据"), "",
                      *("- " + ref for ref in decision["evidence_refs"]), ""])
    lines.extend([f"{label('Decision', '决定')} {decision['decision_ref']} · "
                  f"{label('closed at event', '结题事件')} {result['closure']['closed_event']}",
                  "", label("[Scientific record](result.json)", "[原始研究记录](result.json)")])
    return "\n".join(lines) + "\n"


_SOURCE_TYPE_LABELS = {
    "model_prediction": ("Model prediction", "模型预测"),
    "experimental_measurement": ("Experimental measurement", "实验测定"),
    "derived_analysis": ("Derived analysis", "派生分析"),
    "literature_extraction": ("Literature extraction", "文献提取"),
    "unclassified": ("Unclassified", "未分类"),
}


def _source_type_label(source_type, zh):
    pair = _SOURCE_TYPE_LABELS.get(str(source_type or "unclassified"), ("Unclassified", "未分类"))
    return pair[1] if zh else pair[0]


def _format_scale(scale):
    if not isinstance(scale, dict) or not scale:
        return ""
    bits = []
    if scale.get("label"):
        bits.append(str(scale["label"]))
    if scale.get("source_unit"):
        factor = scale.get("scale_factor")
        if factor is not None:
            bits.append(f"{scale['source_unit']}×{factor}→{scale.get('unit', '')}")
        else:
            bits.append(f"{scale['source_unit']}→{scale.get('unit', '')}")
    if scale.get("op") in ("ratio/1", "difference/1"):
        bits.append(str(scale["op"]))
    return "; ".join(bits)


def _format_conditions(conditions):
    if not isinstance(conditions, dict) or not conditions:
        return ""
    return ", ".join(f"{k}={v}" for k, v in conditions.items() if v is not None and v != "")


def _format_operands(operands):
    if not isinstance(operands, dict) or not operands:
        return ""
    items = operands.get("items")
    if isinstance(items, list) and items:
        def _fmt_item(it):
            parts = []
            if it.get("object"):
                parts.append(str(it["object"]))
            cond_s = _format_conditions(it.get("conditions"))
            if cond_s:
                parts.append(f"({cond_s})")
            val_s = str(it.get("value"))
            if it.get("unit") and str(it["unit"]) != "1":
                val_s = f"{val_s} {it['unit']}"
            head = " ".join(parts)
            return f"{head}={val_s}" if head else val_s
        op = operands.get("op")
        if op == "difference/1" and len(items) == 2:
            return f"{_fmt_item(items[0])} − {_fmt_item(items[1])}"
        if op == "ratio/1" and len(items) == 2:
            return f"{_fmt_item(items[0])} / {_fmt_item(items[1])}"
        return "; ".join(f"{it.get('role', '')}:{_fmt_item(it)}" for it in items)
    if "numerator" in operands and "denominator" in operands:
        return f"{operands['numerator']}/{operands['denominator']}"
    if "left" in operands and "right" in operands:
        return f"{operands['left']} − {operands['right']}"
    if {"wt", "a", "b", "ab"} <= set(operands.keys()):
        return ", ".join(f"{k}={operands[k]}" for k in ("wt", "a", "b", "ab") if k in operands)
    non_sel = {k: v for k, v in operands.items() if k not in ("selectors", "op")}
    if non_sel:
        return ", ".join(f"{k}={v}" for k, v in non_sel.items())
    return ""


def _has_experimental_provenance(result):
    """Strictly check structured experimental provenance without keyword scanning of free analysis text."""
    for r in result.get("formal_readings") or ():
        if isinstance(r, dict) and r.get("source_type") == "experimental_measurement":
            return True
    enz = result.get("enzyme_formal_summary")
    if isinstance(enz, dict):
        for rev in enz.get("reviews") or ():
            if isinstance(rev, dict) and (
                int(rev.get("n_observed_variants") or 0) > 0
                or int(rev.get("n_target_observed_variants") or 0) > 0
            ):
                return True
        for erev in enz.get("epistasis_reviews") or ():
            if isinstance(erev, dict):
                if int(erev.get("n_target_observed_variants") or 0) > 0:
                    return True
                for q in erev.get("quads") or ():
                    if isinstance(q, dict) and (q.get("experimental_measurements") or ()):
                        return True
    ev_table = result.get("evidence_table")
    if isinstance(ev_table, dict):
        for row in ev_table.get("rows") or ():
            if (
                isinstance(row, dict)
                and row.get("dimension") == "experimental_binding_kd"
                and row.get("status") not in (None, "UNASSESSED")
            ):
                return True
    return False


def _formal_readings_table(readings, zh):
    if not readings:
        return []
    has_obj = any(r.get("object") or r.get("objects") for r in readings)
    has_source_type = any(r.get("source_type") for r in readings)
    has_scale = any(_format_scale(r.get("scale")) for r in readings)
    has_cond = any(_format_conditions(r.get("conditions")) for r in readings)
    has_ops = any(_format_operands(r.get("operands")) for r in readings)

    headers = []
    if has_obj:
        headers.append("对象" if zh else "Object")
    headers.extend(["指标", "数值", "单位"] if zh else ["Metric", "Value", "Unit"])
    if has_source_type:
        headers.append("来源类型" if zh else "Source Type")
    if has_scale:
        headers.append("尺度" if zh else "Scale")
    if has_cond:
        headers.append("条件" if zh else "Conditions")
    if has_ops:
        headers.append("操作数" if zh else "Operands")
    headers.append("来源引用" if zh else "Citation")

    lines = [
        "## 正式读数" if zh else "## Formal readings",
        "",
        "| " + " | ".join(headers) + " |",
        "|" + "|".join(["---"] * len(headers)) + "|",
    ]
    for r in readings:
        cells = []
        if has_obj:
            obj_disp = r.get("object") or (" / ".join(str(x) for x in (r.get("objects") or ())) or "—")
            cells.append(_cell(obj_disp))
        metric = _cell(r.get("metric_id") or "metric")
        val = r.get("display") if r.get("display") is not None else r.get("value")
        unit = r.get("unit") or ""
        cite = r.get("cite") or r.get("source_ref") or ""
        cells.extend([metric, _cell(val), _cell(unit)])
        if has_source_type:
            st_lbl = _source_type_label(r.get("source_type"), zh)
            if r.get("capability"):
                st_lbl = f"{st_lbl} ({r['capability']})"
            cells.append(_cell(st_lbl))
        if has_scale:
            cells.append(_cell(_format_scale(r.get("scale")) or "—"))
        if has_cond:
            cells.append(_cell(_format_conditions(r.get("conditions")) or "—"))
        if has_ops:
            cells.append(_cell(_format_operands(r.get("operands")) or "—"))
        cells.append(f"`{_cell(cite)}`")
        lines.append("| " + " | ".join(cells) + " |")
    lines.append("")
    return lines


def _substantive_counterevidence_section(items, zh):
    if not items:
        return []
    from .v62_reports import review_provenance_counts
    counts = review_provenance_counts(items)
    reviewers = counts["reviewer_count"] if counts["reviewer_count"] is not None else ("未知" if zh else "unknown")
    originals = counts["original_document_count"] if counts["original_document_count"] is not None else ("未知" if zh else "unknown")
    lines = ["## 实质反证记录" if zh else "## Substantive Counterevidence", "",
             f"{reviewers} 名核验者、{originals} 份原件。独立实验数未知。" if zh else
             f"{reviewers} reviewer(s), {originals} source document(s). Independent experiment count unknown.", ""]
    for item in items:
        summary = str(item.get("summary") or "").strip()
        if not summary:
            continue
        refs = ", ".join(f"`{r}`" for r in (item.get("source_refs") or ()))
        obj = f"[{item['affected_object']}] " if item.get("affected_object") else ""
        actors = ", ".join(dict.fromkeys(str(entry["actor_id"]) for entry in item.get("independent_sources", ())
                                         if entry.get("actor_id")))
        details = " · ".join(value for value in (actors, refs) if value)
        lines.append(f"- {obj}{summary}" + (f" ({details})" if details else ""))
    lines.append("")
    return lines


def page(result):
    language = result.get("presentation", {}).get("language")
    zh = language == "zh" if language else bool(re.search(r"[\u3400-\u9fff]", result["goal"]))
    def tr(en, cn):
        return cn if zh else en

    final = result["final_decision"]["rendered"]
    close = result["closure"]
    labels = {o["artifact_ref"]:o.get("summary", {}).get("entry") for j in result["jobs"] for o in j["outputs"]}
    materials = {}
    for i, item in enumerate(result["materials"], 1):
        source = next((p["source"] for p in item.get("provenance", []) if p.get("source")), None)
        materials[item.get("sha256")] = source or item.get("name") or tr(f"Material {i}", f"材料 {i}")
    titles = {"supported":tr("Supported", "支持"), "opposed":tr("Contradicted", "反对"),
              "mixed":tr("Mixed evidence", "证据不一致"), "undetermined":tr("Undetermined", "未定")}
    gp = result.get("grounded_presentation")
    ev_table = result.get("evidence_table")
    enzyme_summary = result.get("enzyme_formal_summary")
    formal_readings = result.get("formal_readings") or []
    formal_audit = result.get("formal_reading_audit") or {}
    formal_summary = result["final_decision"].get("formal_summary", formal_audit.get("formal_summary"))
    goal_text = " ".join(str(result.get("goal") or "").split())
    goal_header = (
        [f"> {tr('Objective', '研究目标')}{tr(': ', '：')}{_excerpt(goal_text, 180 if zh else 260)}", ""]
        if goal_text
        else []
    )
    for item in result["final_decision"].get("source_retraction_review", ()):
        at_close = (tr("Status at close cannot be determined", "关单时状态不可判定") if item["at_close"] == "UNKNOWN"
                    else tr("At close", "关单时") + " " + item["at_close"])
        goal_header.extend([f"{item['source_ref']} · {at_close} · {tr('Current', '当前')} {item['current']}", ""])
    homepage = result["final_decision"].get("homepage_summary", formal_summary)
    domain_projection = (gp or {}).get("grounded_from_evidence_table")
    if domain_projection or enzyme_summary:
        for section in (result["final_decision"].get("qualitative_summary"), result.get("source_inventory_summary")):
            if section:
                goal_header.extend([section, ""])
    if isinstance(enzyme_summary, dict) and not domain_projection:
        from . import enzyme_report_projection
        lines = [tr("# Research findings", "# 研究结论"), "", *goal_header]
        general_overclaim = bool(
            (isinstance(gp, dict) and gp.get("overclaim_detected"))
            or (isinstance(formal_audit, dict) and formal_audit.get("overclaim_detected"))
        )
        formal_exp_unbacked = bool(
            (isinstance(gp, dict) and gp.get("experimental_confirmation_claimed"))
            and not _has_experimental_provenance(result)
        )
        if enzyme_summary.get("overclaim_detected") or general_overclaim or formal_exp_unbacked:
            summary_bits = [enzyme_summary.get("grounded_summary") or ""]
            if isinstance(formal_audit, dict) and formal_audit.get("overclaim_detected") and formal_audit.get("formal_summary"):
                if formal_audit["formal_summary"] not in summary_bits:
                    summary_bits.append(formal_audit["formal_summary"])
            if not _has_experimental_provenance(result):
                summary_bits.append(
                    tr(
                        "Formal conclusion provenance check: no matching experimental measurement exists in this run; only programmatic formal facts are endorsed above.",
                        "正式结论出处核验：本局无匹配实验测定出处，正式结论区仅背书程序化正式事实表。",
                    )
                )
            grounded_text = " ".join(b.strip() for b in summary_bits if b and b.strip())
            lines.extend([grounded_text, ""])
            lines.extend([enzyme_report_projection.render_markdown(enzyme_summary, zh=zh).rstrip("\n"), ""])
            if formal_readings:
                lines.extend(_formal_readings_table(formal_readings, zh))
            orig_bits = [p for p in dict.fromkeys([final["reason"].strip(), final["rationale"].strip()]) if p]
            if orig_bits:
                lines.extend([
                    tr("## Original Closing Narrative & Next-Step Recommendations", "## 原始结题说明与后续建议"),
                    "",
                    *orig_bits,
                    "",
                ])
            finding = grounded_text
        else:
            finding = enzyme_summary.get("grounded_summary") or ""
            lines.extend([finding, "", enzyme_report_projection.render_markdown(enzyme_summary, zh=zh).rstrip("\n"), ""])
            if formal_readings:
                lines.extend(_formal_readings_table(formal_readings, zh))
            lines.extend([tr("## Analysis and rationale", "## 分析与依据"), "",
                          *dict.fromkeys(t for t in (final["reason"].strip(), final["rationale"].strip()) if t), ""])
    elif isinstance(gp, dict) and isinstance(ev_table, dict):
        from . import evidence_audit_closeout
        lines = [gp.get("title") or tr("# Research findings", "# 研究结论"), "", *goal_header]
        if formal_readings and formal_audit.get("formal_summary") and not gp.get("grounded_from_evidence_table"):
            lines.extend([homepage or "", ""])
            lines.extend(_formal_readings_table(formal_readings, zh))
            orig_bits = [p for p in dict.fromkeys([final["reason"].strip(), final["rationale"].strip()]) if p]
            if orig_bits:
                lines.extend([
                    (tr("## Original Lead Narrative (Unendorsed for Unbacked Objects)", "## 原始结题叙述（未获正式读数背书部分已隔离）")
                     if formal_audit.get("overclaim_detected") else tr("## Analysis and rationale", "## 分析与依据")),
                    "",
                    *orig_bits,
                    "",
                ])
            finding = formal_audit.get("formal_summary") or ""
        else:
            summaries = [gp.get("summary"), gp.get("core_conclusion")]
            if ev_table.get("structure_inventory") and not (
                ev_table.get("summary_facts") or {}
            ).get("has_molecular_promotion_criteria"):
                summaries = [
                    enzyme_summary.get("grounded_summary") if isinstance(enzyme_summary, dict) else None,
                    formal_audit.get("formal_summary") if formal_readings else None,
                    *summaries,
                ]
            for text in dict.fromkeys(summaries):
                if text:
                    lines.extend([text, ""])
            if formal_readings:
                lines.extend(_formal_readings_table(formal_readings, zh))
            table_md = evidence_audit_closeout.render_evidence_table_markdown(ev_table, zh=zh)
            if table_md:
                lines.extend([table_md.rstrip("\n"), ""])
            if isinstance(enzyme_summary, dict):
                from . import enzyme_report_projection
                lines.extend([enzyme_report_projection.render_markdown(enzyme_summary, zh=zh).rstrip("\n"), ""])
            hyp_text = (gp.get("hypotheses_and_next_steps") or "").strip()
            if hyp_text:
                lines.extend([
                    gp.get("hypotheses_heading") or tr("## Hypotheses & Next-Step Recommendations", "## 假设与下一步建议"),
                    "",
                    hyp_text,
                    "",
                ])
            finding = gp.get("core_conclusion") or ""
    elif "formal_summary" in result["final_decision"] or (formal_readings and formal_summary):
        finding = homepage or (gp or {}).get("core_conclusion", "")
        lines = [tr("# Research findings", "# 研究结论"), "", *goal_header]
        if finding:
            lines.extend([finding, ""])
        if formal_readings:
            lines.extend(_formal_readings_table(formal_readings, zh))
        orig_bits = [p for p in dict.fromkeys([final["reason"].strip(), final["rationale"].strip()]) if p]
        if orig_bits:
            lines.extend([
                (tr("## Original Lead Narrative (Unendorsed for Unbacked Objects)", "## 原始结题叙述（未获正式读数背书部分已隔离）")
                     if formal_audit.get("overclaim_detected") else tr("## Analysis and rationale", "## 分析与依据")),
                "",
                *orig_bits,
                "",
            ])
    else:
        lines = [tr("# Research findings", "# 研究结论"), "", *goal_header]
        reason = _excerpt(final["reason"], 133 if zh else 230)
        finding = _finding(final["rationale"], 185 if zh else 350)
        for text in dict.fromkeys([reason, finding]):
            if text:
                lines.extend([text, ""])
        if formal_readings:
            lines.extend(_formal_readings_table(formal_readings, zh))
    stats = [s for job in result["jobs"] for out in job["outputs"] for s in out.get("evidence_summary", ())]
    if stats:
        from . import evidence_statistics
        # Domain summaries retain their own first paragraph. Other reports can lead with a published aggregate.
        aggregate = next((r for r in stats if r.get("denominator") is not None), None)
        if aggregate and not enzyme_summary and not (ev_table or {}).get("summary_facts", {}).get("has_molecular_promotion_criteria"):
            lines[2+len(goal_header):2+len(goal_header)] = [evidence_statistics.describe(aggregate, zh), ""]
        lines.extend([tr("## Published evidence statistics", "## 已发布的证据统计"), ""])
        lines.extend("- " + evidence_statistics.describe(r, zh) for r in stats)
        lines.append("")
    if result.get("substantive_counterevidence"):
        lines.extend(_substantive_counterevidence_section(result["substantive_counterevidence"], zh))

    predictions = result["predictions"]
    if predictions:
        lines.extend([tr("## Original predictions", "## 原始预测"), "",
                      tr("| Prediction | Verdict | Observed |", "| 登记预测 | 原判决 | 实测 |"), "|---|---|---|"])
        # When many hypotheses compete for space, keep counterexamples and unresolved predictions visible.
        priority = {"opposed":0, "mixed":1, "undetermined":2, "supported":3}
        def metric(p):
            return (p["prediction"].get("method") or p["prediction"].get("external_endpoint") or {}).get("metric_id")
        opposed = {metric(p) for p in predictions if p["assessments"][-1].get("direction") == "opposed"}
        # Include a directly comparable positive outcome alongside counterexamples when space permits.
        selected = sorted(predictions, key=lambda p: (
            priority.get(p["assessments"][-1].get("direction"), 2),
            p["assessments"][-1].get("direction") == "supported" and metric(p) not in opposed))[:6]
        for p in sorted(selected, key=lambda item: item["registration"]["event_id"]):
            assessment = p["assessments"][-1]
            verdict = titles.get(assessment.get("direction"), tr("Undetermined", "未定"))
            if p["classification"] in ("historical_replay", "contains_retrospective_evidence"):
                verdict += tr(" (includes prior evidence)", "（含登记前证据）")
            criterion = p["registration"]["event_id"]
            observation = _observations(p["prediction"], assessment, labels, materials, zh)
            if any(revision["prediction"] != p["prediction"] for revision in p.get("revisions", [])):
                verdict += tr(" · later rule revised", " · 后续判据有修订")
            lines.append(f"| {criterion} · {_cell(_target(p, zh))} | {verdict} | {_cell(observation)} |")
        if len(predictions) > len(selected):
            directions = [p["assessments"][-1].get("direction", "undetermined") for p in predictions]
            totals = ", ".join(f"{directions.count(k)} {name}" for k,name in titles.items() if k in directions)
            lines.extend(["", tr(f"All {len(predictions)} original predictions: {totals}. See the full record.",
                                 f"全部 {len(predictions)} 项原预测中，{totals}。其余见完整记录。")])
        thresholds = _block_thresholds(selected, zh)
        if thresholds:
            lines.extend(["", thresholds])
        revisions = sum(len(p.get("revisions", [])) for p in predictions)
        if revisions:
            lines.extend(["", tr(f"Later registration versions and their assessments are retained ({revisions}).",
                                 f"完整记录保留 {revisions} 个后续登记版本及逐次评估。")])
        lines.append("")
    else:
        lines.extend([tr("No prospective scientific prediction was registered.", "本题未预先登记科学预测。"), ""])

    exec_sum = result.get("execution_summary")
    ev_sup = result.get("evidence_support")
    if isinstance(exec_sum, dict) and isinstance(ev_sup, dict):
        ex_n = int(exec_sum.get("executed_jobs_count", 0))
        ok_n = int(exec_sum.get("succeeded_jobs_count", 0))
        tf_n = int(exec_sum.get("technical_failure_jobs_count", 0))
        ex_st = str(exec_sum.get("execution_status") or "")
        sup_cls = str(ev_sup.get("support_class") or "")
        if ex_st == "all_jobs_failed_technically":
            exec_line = tr(
                f"Executed: {ex_n} job(s) ran and all {tf_n} failed due to technical/runtime faults (0 succeeded).",
                f"执行情况：共运行 {ex_n} 项作业，其中 {tf_n} 项因技术故障失败（成功 0 项）。",
            )
            sup_line = tr(
                "Evidence support: technical failure leaves the scientific hypothesis UNASSESSED (not established as scientific negative).",
                "证据支持：技术故障未确立科学阴性结论（相关计算维度未评估）。",
            )
        elif ex_st == "no_jobs_executed" and ev_sup.get("has_qualitative_or_literature_evidence"):
            cited_n = int(ev_sup.get("cited_evidence_refs_count", 0))
            exec_line = tr(
                "Executed: 0 compute jobs executed.",
                "执行情况：未执行计算作业（0 项作业）。",
            )
            if "formal_summary" in result["final_decision"]:
                sup_line = tr(
                    f"The closing record classified this run as {sup_cls} and listed {cited_n} evidence reference(s).",
                    f"关单记录将本局归入 {sup_cls} 类，列有 {cited_n} 项证据引用。",
                )
            else:
                sup_line = tr(
                    f"Evidence support: supported by qualitative/literature evidence ({cited_n} cited reference(s); class={sup_cls}).",
                    f"证据支持：由定性/文献证据支持（引用证据 {cited_n} 项；类别={sup_cls}）。",
                )
        else:
            exec_line = tr(
                f"Executed: {ex_n} job(s) ({ok_n} succeeded, {tf_n} technical failure(s); status={ex_st}).",
                f"执行情况：共执行 {ex_n} 项作业（成功 {ok_n} 项，技术失败 {tf_n} 项；状态={ex_st}）。",
            )
            sup_line = tr(
                f"Evidence support: {sup_cls}.",
                f"证据支持：{sup_cls}。",
            )
        lines.extend([tr("## Execution and Evidence Support", "## 执行情况与证据支持"), "", f"- {exec_line}", f"- {sup_line}", ""])

    evaluations = [job for job in result["jobs"] if job.get("recipe_evaluation")]
    if evaluations:
        lines.extend([tr("## Held-out evaluations", "## 留出评估"), ""])
        for job in evaluations:
            grade = job["recipe_evaluation"]
            label = (tr("exploratory", "探索性") if grade["classification"] == "exploratory"
                     else tr("confirmatory", "验证性"))
            reasons = ", ".join(grade["reasons"])
            lines.append(f"- {grade['step']} · {job['job_id']} · {label}" + (f" ({reasons})" if reasons else ""))
        lines.append("")

    actions = result["post_read_actions"]
    if actions:
        lines.extend([tr("## Decisions after reading results", "## 读到结果后的决定"), ""])
        metric_methods = {m["metric_ref"]:j["method"]["id"] for j in result["jobs"] for o in j["outputs"]
                          for m in o.get("metrics", []) if m.get("metric_ref")}
        ranked = sorted(actions, key=lambda a:_action_rank(a, metric_methods), reverse=True)
        chosen = ranked[:2]
        if not any("ENACTED" in a.get("report_statuses", {}).values() for a in chosen):
            enacted = next((a for a in ranked if "ENACTED" in a.get("report_statuses", {}).values()), None)
            if enacted:
                chosen = [ranked[0], enacted]
        for action in sorted(chosen, key=lambda a:a["event_id"]):
            reports = ", ".join(map(str, action["report_events"]))
            sources = tr(f"cited reports {reports}", f"引用报告 {reports}") if reports else tr("used readings", "引用量测")
            used_methods = sorted({metric_methods[m] for m in action["metric_refs"] if m in metric_methods})
            if len(used_methods) > 1:
                sources += tr(" · read ", " · 已读 ") + " + ".join(used_methods[:2])
            effect = _action_text(action, 92 if zh else 160)
            n = sum(bool(j["job_id"]) for j in action["jobs"])
            commissioned = tr(f", {n} Jobs launched", f"，启动 {n} 项作业") if n else ""
            lines.append(f"- {action['event_id']} ({sources}{commissioned}) · {effect}")
        lines.append("")

    if final["unresolved"]:
        lines.extend([tr("## Scope and open questions", "## 适用范围与未决问题"), ""])
        coverage = next((s.strip() for s in _SENTENCE.split(final["rationale"])
                         if re.search(r"\d+/\d+", s) and re.search(r"限于|缺少|不足|缺测|too few|insufficient|unavailable", s, re.I)), "")
        if coverage and coverage not in final["unresolved"] and coverage not in finding:
            lines.append("- " + _excerpt(coverage, 110 if zh else 170))
        gaps = list(dict.fromkeys(final["unresolved"]))
        visible = gaps if len(gaps) <= 3 else [*gaps[:2], gaps[-1]]
        for item in visible:
            lines.append("- " + _excerpt(item, 75 if zh else 155))
        if len(visible) < len(gaps):
            lines.extend(["", tr(f"Plus {len(gaps)-len(visible)} open questions in the full record.",
                                 f"另有 {len(gaps)-len(visible)} 项未决问题，见完整记录。")])
        lines.append("")

    if signature := result.get("pi_signoff"):
        signed = signature["status"] == "SIGNED"
        lines.extend([tr("## PI signoff", "## PI 签署"), "",
                      tr("Signed by ", "签署人 ") + signature["signer"] if signed else tr("Awaiting PI signature", "待 PI 签署"),
                      signature["agreement"], ""])
    rejected = result["rejected_decisions"]
    event, closed = close["committed_event"], close["closed_event"]
    if rejected:
        lines.append(tr(f"The full record lists the reasons for {len(rejected)} rejected drafts.",
                        f"完整记录列明 {len(rejected)} 份草稿的拒绝原因。"))
    lines.append(tr(f"Decision {event} closed this study at event {closed}.", f"结题决定 {event} 已在事件 {closed} 生效。")
                 + " " + tr("[Full measurements, decision history and sources](result.json)",
                            "[完整量测、修订历史与来源](result.json)"))
    if result.get("structure_scope_corrections"):
        lines.extend(["", tr("## Structural evidence corrections", "## 结构证据适用范围更正"), ""])
        for item in result["structure_scope_corrections"]:
            basis = item["basis"]
            if basis == "old_closure_check_applied_to_linear_target":
                basis = tr("The original closure check was applied to the linear target.",
                           "原闭环检查套用于线性靶点。")
            elif basis == "geometry_use_does_not_require_original_connection_table":
                basis = tr("The geometry assessment requires a measured distance.",
                           "该用途以实测距离评价几何。")
            lines.append(f'- {item["member_id"]} ({item["downstream_purpose"]}): {basis} '
                         f'{item["effective_status"]}. {item["prior_receipt_ref"]} → {item["review_receipt_ref"]}')
    fallback = tr("Unresolved question (reference in result.json)", "未能还原的问题（索引见 result.json）")
    return re.sub(r"gap:[0-9a-f]{64}", lambda m:result["final_decision"].get("gap_questions", {}).get(m[0], fallback),
                  "\n".join(lines)) + "\n"
