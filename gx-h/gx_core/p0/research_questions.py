"""Resolve a visible scientific question using the identities of its existing Goal, route or Join."""
import re

from ..domain import ids
from ..errors import SchemaInvalid


def _key(brief, kind, value):
    return "q_" + ids.sha256_of_obj([brief["run_id"], brief["goal_version"], kind, value])[:32]


def goal_question_id(rid, version):
    return _key({"run_id": rid, "goal_version": version}, "goal", "goal")


def join_question_id(rid, version, key):
    return _key({"run_id": rid, "goal_version": version}, "join", key)


def _route_labels(brief):
    root = goal_question_id(brief["run_id"], brief["goal_version"])
    labels = {root: brief["goal"]}
    for route in brief.get("research_intents", ()):
        labels[route["intent"]] = route["question"]
    if module := brief.get("module"):
        labels[module.get("route_intent") or module["module_instance_id"]] = module["focus"]
    for report in brief.get("module_report_index", ()):
        if report.get("goal_version") != brief["goal_version"]:
            continue
        commission = report.get("gx_facts", {}).get("commission", {})
        if commission.get("question_id") and commission.get("question"):
            labels.setdefault(commission["question_id"], commission["question"])
    return root, labels


def resolve_join_question_binding(brief, *, key, label, match_unique_title=None):
    """Resolve one Join's stable question identity once at registration against its authorized snapshot.

    Uses the full visible ``Questions(brief)`` table (goal, active intents, module focuses, and
    existing visible Joins) for exact ID lookup. For ordinary same-run Joins (``match_unique_title=True``),
    matches goal prose and unique route titles; for instantiated recipe Joins (``key`` prefixed with
    ``recipe-`` or ``match_unique_title=False``), ported display prose never silently hijacks a target-run
    intent by title coincidence — only an explicit target-run ID binds to an existing question, otherwise
    a deterministic local ``join_question_id(run_id, goal_version, key)`` is minted.
    """
    q = Questions(brief)
    _, routes = _route_labels(brief)
    text = str(label or "").strip()
    allow_title = (not str(key or "").startswith("recipe-")) if match_unique_title is None else bool(match_unique_title)
    if text == "goal" or (allow_title and text == str(brief.get("goal") or "").strip()):
        return {"question_id": q.root, "question": brief["goal"], "binding_mode": "goal"}
    if text in q.labels:
        return {"question_id": text, "question": q.labels[text], "binding_mode": "explicit_id"}
    if allow_title:
        matches = [oid for oid, title in routes.items() if str(title or "").strip() == text]
        if len(matches) == 1:
            return {"question_id": matches[0], "question": routes[matches[0]], "binding_mode": "unique_title"}
    return {
        "question_id": join_question_id(brief["run_id"], brief["goal_version"], key),
        "question": str(label or ""),
        "binding_mode": "join_key",
    }


class Questions:
    def __init__(self, brief):
        self.brief = brief
        self.root, self.labels = _route_labels(brief)
        self.joins = {}
        # Joins are individually named by a stable key. Two independent Joins
        # asking the same question must not merge merely because their wording matches.
        routes = dict(self.labels)
        for join in brief.get("research_joins", ()):
            pinned_qid = join.get("question_id")
            if isinstance(pinned_qid, str) and pinned_qid:
                qid = pinned_qid
                self.joins[join["key"]] = qid
                # If qid is an active route/intent in this snapshot, keep its live wording
                # (immune to renames); otherwise preserve the pinned display text.
                self.labels.setdefault(qid, join.get("question_display") or join["question"])
                continue
            label = join["question"]
            matches = [oid for oid, title in routes.items() if title == label]
            if label in ("goal", brief["goal"]):
                qid = self.root
            elif label in routes:
                qid = label
            elif len(matches) == 1:
                qid = matches[0]
            else:
                qid = join_question_id(brief["run_id"], brief["goal_version"], join["key"])
            self.joins[join["key"]] = qid
            self.labels.setdefault(qid, label)

    def lookup(self, label, *, create_for=None):
        label = label.strip()
        if label in ("goal", self.brief["goal"].strip()):
            return self.root
        if label in self.labels:
            return label
        matches = [qid for qid, title in self.labels.items() if title.strip() == label]
        if len(matches) == 1:
            return matches[0]
        if not matches and create_for is not None and not re.fullmatch(r"(?:q|module|intent)_[a-f0-9]{32}", label):
            qid = _key(self.brief, create_for, label)
            self.labels[qid] = label
            return qid
        reason = "ambiguous_core_question" if matches else "unknown_core_question"
        options = matches or list(self.labels)
        raise SchemaInvalid("Choose a question_id from the visible questions, or use goal for the PI question.",
                            details={"reason":reason, "options":[
                                {"question_id":qid, "question":self.labels[qid]} for qid in options]})

    def designate(self, item):
        label = item.get("question", "goal")
        if qid := item.get("question_id"):
            self.labels.setdefault(qid, label)
        else:
            # Legacy free-text nominations predate route IDs. Preserve them as
            # distinct authority-scoped links when no unique owner can be inferred.
            try:
                qid = self.lookup(label, create_for=item["linked_by"])
            except SchemaInvalid:
                qid = _key(self.brief, item["linked_by"], label)
                self.labels[qid] = label
        return {**item, "question_id":qid, "goal_version":self.brief["goal_version"]}
