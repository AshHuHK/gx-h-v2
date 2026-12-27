"""A short reading of the accepted conclusion, original predictions and subsequent decisions."""
from contextlib import contextmanager
from itertools import accumulate
import json
import re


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
        statement = item["statement"]
    op = {"eq":"=", "ge":"≥", "gt":">", "le":"≤", "lt":"<"}.get(p.get("operator"), p.get("operator"))
    unit_shown = False
    if op is not None and "threshold" in p:
        unit = method.get("unit")
        unit_shown = bool(unit and unit != "1")
        rule = f"{op} {p['threshold']}" + (f" {unit}" if unit_shown else "")
        statement += f" ({rule})"
    if p.get("external_endpoint"):
        from .report_view import external_qualifiers
        qualifiers = external_qualifiers(p)
        context = [p.get("measurement_schema"), p.get("observable"), *(
            f"{k}={v}" for k, v in qualifiers.items() if k != "unit" or not unit_shown)]
        parts = list(filter(None, context))
        if parts:
            statement += " · " + " · ".join(parts)
    return statement


def _action_rank(action, metric_methods):
    jobs = any(j["job_id"] for j in action["jobs"])
    ops = {op["op"] for op in action["operations"]}
    changed = jobs or bool(action.get("claim_revisions")) or bool(ops.intersection(("stop_branch","cancel_node","open_branch")))
    enacted = "ENACTED" in action.get("report_statuses", {}).values()
    methods = {metric_methods[m] for m in action["metric_refs"] if m in metric_methods}
    return (changed, len(methods) > 1, enacted, jobs, bool(methods), action["event_id"])


def _action_text(action, limit=None):
    return "\n".join(dict.fromkeys(t for t in (action["rendered_rationale"], *action["objectives"]) if t))


def _block_thresholds(predictions, zh):
    entries = []
    endpoints = set()
    for item in sorted(predictions, key=lambda row: row["registration"]["event_id"]):
        method = item["prediction"].get("method") or {}
        p = method.get("parameters", {})
        if method.get("metric_id") not in ("missed_present", "blocks_missed_observed"):
            continue
        if all(k in p for k in ("endpoint","effect_minimum","zero_limit","minimum_evaluable")):
            endpoint = p["endpoint"]
            if endpoint not in ("angle_deg","rmsd_A"):
                continue
            unit = "°" if endpoint == "angle_deg" else " Å"
            name = ("角度" if zh else "angle") if endpoint == "angle_deg" else "RMSD"
            endpoints.add(endpoint)
            entries.append((item["registration"]["event_id"], f"{name} {p['effect_minimum']}{unit}/{p['zero_limit']}{unit} (≥{p['minimum_evaluable']})"))
    if not entries:
        return ""
    prefix = "效应/近零阈值（最少可评窗口）" if zh else "Effect/near-zero cutoffs (minimum evaluable blocks) "
    unique = list(dict.fromkeys(desc for _, desc in entries))
    if len(unique) <= len(endpoints):
        return prefix + ", ".join(unique) + "."
    return prefix + "; ".join(f"{event_id}: {desc}" for event_id, desc in entries) + "."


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
        return ", ".join(observations)
    gaps = {g["kind"] for g in assessment.get("gaps", [])}
    if "out_of_scientific_scope" in gaps:
        return "登记范围与输出不匹配" if zh else "The output did not match the registered scope"
    if "unavailable_metric" in gaps:
        return "端点缺测" if zh else "Endpoint unavailable"
    return "无合格读数" if zh else "No qualifying reading"


def report_is_chinese(result):
    language = result.get("presentation", {}).get("language")
    return language == "zh" if language else bool(re.search(r"[\u3400-\u9fff]", result["goal"]))


def complete_decision(result):
    """Display the entire rendered closing decision with the readings that decision used."""
    decision = result["final_decision"]
    rendered = decision["rendered"]
    chinese = report_is_chinese(result)
    def label(en, zh):
        return zh if chinese else en
    opening = [p for p in dict.fromkeys([rendered["reason"].strip(), rendered["rationale"].strip()]) if p]
    sealed = result.get("closure")
    title = (label("# Closing decision", "# 完整结题决定") if sealed else
             label("# Decision snapshot", "# 决定快照") + " · " + result["goal_status"])
    lines = [title, ""]
    for para in opening:
        lines.extend([para, ""])
    if decision.get("render_note"):
        lines.extend([decision["render_note"], ""])
    if rendered["unresolved"]:
        lines.extend([label("## Limitations", "## 适用范围与未决问题"), "",
                      *("- " + item for item in rendered["unresolved"]), ""])
    readings = decision.get("formal_readings", decision.get("used_endpoints", []))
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
    event = (f"{label('closed at event', '结题事件')} {sealed['closed_event']}" if sealed else
             f"{label('through event', '截至事件')} {result['report_view']['as_of_seq']}")
    filename = "result.json" if sealed else "basis.json"
    lines.extend([f"{label('Decision', '决定')} {decision['decision_ref']} · {event}", "",
                  f"[{label('Scientific record', '原始研究记录')}]({filename})"])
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
        citation = f"`{_cell(cite)}`"
        endpoint = r.get("source_endpoint")
        if isinstance(endpoint, dict) and endpoint.get("artifact_ref"):
            address = "#".join(str(v) for v in (endpoint["artifact_ref"], endpoint.get("metric_id")) if v)
            citation += f" · {'原件' if zh else 'original'} `{_cell(address)}`"
        cells.append(citation)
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


def page(report, *, regions=None, fold_handoffs=True):
    """Render Markdown and optionally record its half-open Unicode character ranges."""
    from .report_view import ReportView
    view = report if isinstance(report, ReportView) else ReportView.from_document(report)
    result = view.record
    sections = view.sections
    zh = report_is_chinese(result)
    def tr(en, cn):
        return cn if zh else en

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
    formal_audit = result.get("formal_reading_audit") or {}
    lines = [(gp or {}).get("title") or tr("# Research findings", "# 研究结论"), ""]
    if result.get("goal"):
        lines.extend([f"> {tr('Objective', '研究目标')} · {result['goal']}", ""])
    if rev := result.get("frozen_closure_revision"):
        lines.extend([f"{tr('Frozen closure assessment', '冻结闭环评估')} · {rev['assessment_revision']} · "
                      f"{tr('Lead decision', 'Lead 选样决定')} · {rev['decision_ref']}", ""])
        if missing := rev["direct_rmsd_without_frozen_cutoff"]:
            lines.extend([tr("Direct inter-model RMSD has no frozen pass cutoff", "直接跨模型 RMSD 缺冻结通过阈值")
                          + " · " + ", ".join(missing), ""])
    if note := result["final_decision"].get("render_note"):
        lines.extend([note, ""])
    for item in result["final_decision"].get("source_retraction_review", ()):
        if item["at_close"] == "UNKNOWN":
            at_close = tr("Status at close cannot be determined", "关单时状态不可判定")
        elif item["at_close"] == "RECORDED_WORKSTATION_EXEC":
            if item.get("producer_origin") == "job_output":
                at_close = tr(
                    "Plugin Job output (upstream workstation input unverified)",
                    "插件作业产物（上游含未核验工作站脚本）",
                )
            else:
                at_close = tr(
                    "Recorded workstation output (unverified script)",
                    "已记录工作站脚本产物（未经插件核验）",
                )
        else:
            at_close = tr("At close", "关单时") + " " + item["at_close"]
        current_val = (
            tr("Plugin Job output (upstream workstation input unverified)", "插件作业产物（上游含未核验工作站脚本）")
            if item["current"] == "RECORDED_WORKSTATION_EXEC" and item.get("producer_origin") == "job_output"
            else item["current"]
        )
        lines.extend([f"{item['source_ref']} · {at_close} · {tr('Current', '当前')} {current_val}", ""])
    bounds = {}

    @contextmanager
    def section(name):
        first = len(lines)
        yield
        bounds[name] = (first, len(lines))

    with section("metrics"):
        if sections.formal_summary:
            lines.extend([sections.formal_summary, ""])
        if sections.inventory_summary:
            lines.extend([sections.inventory_summary, ""])
        if sections.metrics:
            lines.extend(_formal_readings_table([item.model_dump() for item in sections.metrics], zh))
        for reading in result["final_decision"].get("withheld_readings", ()):
            inputs = ", ".join(p["artifact_ref"] for p in reading.get("inputs", ()) if p.get("reason_code") == reading["reason_code"])
            lines.append(f"- {reading['metric_id']} · {reading['status']} / {reading['reason_code']} · {reading['source_ref']} · {inputs}")
        if result["final_decision"].get("withheld_readings"):
            lines.append("")

    v2_display = result.get("export_policy") == "gx.report_export/2"
    def present_reference(r, *, event_seqs=None):
        location = json.dumps(r.range_spec, sort_keys=True, ensure_ascii=False)
        if (
            v2_display
            and r.parser_version == "gx.v623.endpoint_compact/1"
            and isinstance(r.range_spec, dict)
            and r.range_spec.get("returned_rows") == 0
            and r.quote is None
        ):
            return [
                f"- {tr('Empty compact-endpoint check', '空页端点查询')} [{r.source_ref} · {r.locator}] · "
                f"SHA-256 {r.source_sha256} · {r.status} · {r.reason_code} · {r.reader_seat} → {r.recipient_seat} · "
                f"{r.parser_version} · {location} · {tr('event', '事件')} {r.event_seq}",
            ]
        label = {"RAW_SPAN": tr("Original passage", "原件段落"), "SUMMARY": tr("Delivered summary", "已送达摘要"),
                 "DOCUMENT": tr("Document reference", "文档引用")}[r.delivery_kind]
        if r.delivery_kind == "RAW_SPAN" and r.quote is None:
            label = tr("Delivered range", "已送达原件范围")
        span = f" · bytes [{r.original_bytes[0]},{r.original_bytes[1]})" if r.original_bytes else ""
        partial = tr(" · partial passage", " · 段落节选") if r.complete_paragraph is False else ""
        seqs = list(dict.fromkeys(event_seqs or (r.event_seq,)))
        ev_label = (f"{tr('events', '事件')} {', '.join(str(s) for s in seqs)}" if len(seqs) > 1
                    else f"{tr('event', '事件')} {seqs[0]}")
        return [f"{label} [{r.source_ref} · {r.locator}]{partial}", *([r.quote] if r.quote is not None else []),
                f"SHA-256 {r.source_sha256} · {r.status} · {r.reason_code} · {r.reader_seat} → {r.recipient_seat}",
                f"{r.parser_version or ''} · {location}{span} · {ev_label}", ""]
    def _handoff_fold_key(r):
        if r.delivery_kind == "SUMMARY" and r.parser_version == "gx.handoff.message/2" and r.quote is None:
            return (r.source_ref, r.source_sha256, r.locator, r.status, r.reason_code,
                    r.reader_seat, r.recipient_seat, r.parser_version,
                    json.dumps(r.range_spec, sort_keys=True, ensure_ascii=False))
        return None
    def references(eligible):
        groups = {}
        if fold_handoffs:
            for i, source in enumerate(sections.references):
                if (source.status == "ELIGIBLE") == eligible and (key := _handoff_fold_key(source)) is not None:
                    groups.setdefault(key, []).append(i)
        done = set()
        for i, source in enumerate(sections.references):
            if (source.status == "ELIGIBLE") != eligible or i in done:
                continue
            key = _handoff_fold_key(source) if fold_handoffs else None
            grp = groups.get(key) if key is not None else None
            if grp and len(grp) > 1:
                first = len(lines)
                lines.extend(present_reference(source, event_seqs=[sections.references[j].event_seq for j in grp]))
                span = (first, len(lines))
                for j in grp:
                    bounds[f"reference.{j}"] = span
                    done.add(j)
            else:
                with section(f"reference.{i}"):
                    lines.extend(present_reference(source))

    with section("sources"):
        references(True)
    with section("claims"):
        if sections.claims:
            lines.extend([tr("## Established claims and evidence", "## 已建立的主张与出处"), ""])
        for i, link in enumerate(sections.claims):
            with section(f"claim.{i}"):
                lines.extend([link.claim, f"{link.record_ref} · {link.source_ref} · SHA-256 {link.source_sha256} · {link.locator} · {link.direction}"
                              + (f" · {link.verdict}" if link.verdict else ""), ""])
    def lead_interpretation():
        with section("lead"):
            if view.quarantined_interpretation:
                lines.extend([gp["hypotheses_heading"] + " · Lead", "",
                              tr("Lead's interpretation is presented as a hypothesis or recommendation.",
                                 "以下 Lead 解读已隔离为假设／建议。"), ""])
            elif formal_audit.get("overclaim_detected"):
                lines.extend([tr("The archived formal audit recorded missing matching experimental provenance.",
                                 "封存的正式核验记录标注无匹配实验测定出处。"), "",
                              tr("## Original closing analysis and next steps", "## 原始结题说明与后续建议") + " · Lead", ""])
            else:
                lines.extend([tr("## Analysis and rationale · Lead interpretation", "## 分析与依据 · Lead 解读"), ""])
            if v2_display and sections.interpretation.conclusion == sections.interpretation.rationale:
                lines.extend([sections.interpretation.conclusion, ""])
            else:
                lines.extend([sections.interpretation.conclusion, "", sections.interpretation.rationale, ""])
            if sections.interpretation.limitations:
                lines.extend([tr("Limitations", "限定与未决问题"), "", *sections.interpretation.limitations, ""])

    if not view.quarantined_interpretation:
        lead_interpretation()
    with section("summaries"):
        sum_groups = {}
        if fold_handoffs:
            for i, source in enumerate(sections.references):
                if source.summary and source.parser_version == "gx.handoff.message/2":
                    sum_groups.setdefault((source.reader_seat, source.summary), []).append(i)
        done_sum = set()
        for i, source in enumerate(sections.references):
            if not source.summary or i in done_sum:
                continue
            grp = sum_groups.get((source.reader_seat, source.summary)) if (fold_handoffs and source.parser_version == "gx.handoff.message/2") else None
            if grp and len(grp) > 1:
                refs = list(dict.fromkeys(sections.references[j].source_ref for j in grp))
                seqs = list(dict.fromkeys(str(sections.references[j].event_seq) for j in grp))
                first = len(lines)
                lines.extend([
                    f"{tr('Delivered summary', '已送达摘要')} · {source.reader_seat} · {', '.join(refs)} · {tr('events', '事件')} {', '.join(seqs)}",
                    source.summary, "",
                ])
                span = (first, len(lines))
                for j in grp:
                    bounds[f"summary.{j}"] = span
                    done_sum.add(j)
            else:
                with section(f"summary.{i}"):
                    lines.extend([f"{tr('Delivered summary', '已送达摘要')} · {source.reader_seat} · {source.source_ref}",
                                  source.summary, ""])
    with section("diagnostic"):
        references(False)
    with section("measurements"):
        if ev_table:
            from .evidence_audit_closeout import append_evidence_table_markdown
            append_evidence_table_markdown(lines, ev_table, zh=zh, row_section=section("measurement_rows"))
    if view.quarantined_interpretation:
        lead_interpretation()
    if enzyme_summary:
        from .enzyme_report_projection import render_markdown
        lines.extend([render_markdown(enzyme_summary, zh=zh).rstrip(), ""])
    stats = [s for job in result["jobs"] for out in job["outputs"] for s in out.get("evidence_summary", ())]
    if stats:
        from . import evidence_statistics
        lines.extend([tr("## Published evidence statistics", "## 已发布的证据统计"), ""])
        lines.extend("- " + evidence_statistics.describe(r, zh) for r in stats)
        lines.append("")
    if result.get("substantive_counterevidence"):
        lines.extend(_substantive_counterevidence_section(result["substantive_counterevidence"], zh))

    predictions = result["predictions"]
    if predictions:
        lines.extend([tr("## Original predictions", "## 原始预测"), "",
                      tr("| Prediction | Verdict | Observed |", "| 登记预测 | 原判决 | 实测 |"), "|---|---|---|"])
        # A full export has no native brief budget. Keep every registered rule.
        for p in sorted(predictions, key=lambda item: item["registration"]["event_id"]):
            assessment = p["assessments"][-1]
            verdict = titles.get(assessment.get("direction"), tr("Undetermined", "未定"))
            if p["classification"] in ("historical_replay", "contains_retrospective_evidence"):
                verdict += tr(" (includes prior evidence)", "（含登记前证据）")
            criterion = p["registration"]["event_id"]
            observation = _observations(p["prediction"], assessment, labels, materials, zh)
            if any(revision["prediction"] != p["prediction"] for revision in p.get("revisions", [])):
                verdict += tr(" · later rule revised", " · 后续判据有修订")
            lines.append(f"| {criterion} · {_cell(_target(p, zh))} | {verdict} | {_cell(observation)} |")
        if len(predictions) > 6:
            directions = [p["assessments"][-1].get("direction", "undetermined") for p in predictions]
            totals = ", ".join(f"{directions.count(k)} {name}" for k,name in titles.items() if k in directions)
            lines.extend(["", tr(f"All {len(predictions)} original predictions · {totals}.",
                                 f"共 {len(predictions)} 项原预测，{totals}。")])
        thresholds = _block_thresholds(predictions, zh)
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
                f"Closure category · {sup_cls}. See the Lead decision for the scientific conclusion.",
                f"结算类别 · {sup_cls}。科学结论见 Lead 的结题判断。",
            )
        lines.extend([tr("## Execution and closure", "## 执行与结算"), "", f"- {exec_line}", f"- {sup_line}", ""])

    if v2_display:
        layers = view.evidence_layers()
        vlayer = layers.verification
        total_jobs = len(layers.execution.jobs)
        if total_jobs or vlayer.receipts:
            lines.extend([tr("## Independent scientific verification", "## 独立科学核验"), ""])
            cov_line = tr(
                f"Recorded coverage: {vlayer.recorded_jobs_count}/{total_jobs} job(s) recorded"
                + (f", {vlayer.unrecorded_jobs_count} unrecorded/unknown" if vlayer.unrecorded_jobs_count else ""),
                f"核验覆盖：{vlayer.recorded_jobs_count}/{total_jobs} 项作业已记录"
                + (f"，{vlayer.unrecorded_jobs_count} 项未记录/未知" if vlayer.unrecorded_jobs_count else ""),
            )
            dist_line = tr(
                f"Verdicts: VERIFIED={vlayer.verified_count}, CONTRADICTED={vlayer.contradicted_count}, "
                f"UNASSESSED={vlayer.unassessed_count}, NOT_APPLICABLE={vlayer.not_applicable_count}"
                + (f", RETRACTED={vlayer.retracted_count}" if vlayer.retracted_count else ""),
                f"核验分布：VERIFIED={vlayer.verified_count}、CONTRADICTED={vlayer.contradicted_count}、"
                f"UNASSESSED={vlayer.unassessed_count}、NOT_APPLICABLE={vlayer.not_applicable_count}"
                + (f"、RETRACTED={vlayer.retracted_count}" if vlayer.retracted_count else ""),
            )
            lines.extend([f"- {cov_line}", f"- {dist_line}"])
            if vlayer.has_execution_verification_divergence:
                lines.append("- " + tr(
                    "Execution vs verification divergence: one or more succeeded jobs have a CONTRADICTED/REJECTED verification verdict.",
                    "执行与核验存在分歧：至少一项技术成功的作业在独立核验中被判 CONTRADICTED/REJECTED。",
                ))
            if vlayer.receipts:
                lines.extend([
                    "",
                    tr("| Job | Capability | Verdict | Verifier | Receipt |", "| 作业 | 方法 | 独立核验 | 核验器 | 回执 |"),
                    "|---|---|---|---|---|",
                ])
                for rec in vlayer.receipts:
                    v_txt = f"{rec.overall_verdict} (RETRACTED)" if rec.retracted else rec.overall_verdict
                    ver_lbl = rec.verifier_id or rec.operator_version or "-"
                    ref_lbl = rec.receipt_ref or "-"
                    lines.append(
                        f"| `{_cell(rec.job_id)}` | {_cell(rec.capability)} | {_cell(v_txt)} | {_cell(ver_lbl)} | `{_cell(ref_lbl)}` |"
                    )
            lines.append("")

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

    turns = [h for h in result.get("routes", {}).get("handoffs", ()) if h.get("turn_id")]
    if turns:
        from .research_routes import handoff_read_line
        lines.extend([tr("## Report handoffs by turn", "## 各轮研究报告交接"), ""])
        lines.extend(handoff_read_line(h, zh) for h in turns)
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
    if regions is not None:
        offsets = list(accumulate((len(line) + 1 for line in lines), initial=0))
        regions.clear()
        regions.update((key, (offsets[first], offsets[last])) for key, (first, last) in bounds.items())
    return "\n".join(lines) + "\n"
