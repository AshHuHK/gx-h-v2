"""Replay the pre-atomic metric-template dialect of pinned 6.2.1–6.2.3 runs."""
import re

from ..errors import SchemaInvalid
from .scientific_units import convert_value, unit_spec
from .v621_metrics import TAG, _UNIT_AFTER_ID


_UNIT_ATOM = r"(?:[a-zA-ZµμÅ°Δ%]+)(?:(?:\*\*|\^)[+-]?\d+|[⁰¹²³⁴⁵⁶⁷⁸⁹⁻⁺]+)?"
_TAG_AND_SUFFIX = re.compile(TAG.pattern + rf"(?P<suffix>[ \t]*(?P<unit>{_UNIT_ATOM}(?:[*/·]{_UNIT_ATOM})*))?")
_SI_SYMBOL = re.compile(r"[µμmunpkMGT]?(?:V|A|g|m|s|K|Pa|Hz|L|mol|eV|M)")


def substitute(text, project_slot, checked_prose):
    single = len(TAG.findall(text)) == 1
    prose = TAG.sub("", text) if checked_prose is None else checked_prose

    def display(match, item):
        token, suffix = match["unit"], match["suffix"] or ""
        value = item["display"]
        symbol = re.match(r"[a-zA-ZµμÅ°Δ%]+", token)[0] if token else ""
        parsed = unit_spec(token)
        next_char = match.string[match.end():].lstrip()[:1]
        unit_name = parsed is not None and (not next_char.isalpha() or (token.isalpha() and str(parsed[0]) == token))
        if token == item["unit"]:
            suffix = ""
        elif unit_name or _UNIT_AFTER_ID.fullmatch(symbol) or _SI_SYMBOL.fullmatch(symbol):
            converted = convert_value(item.get("raw_value", item.get("value")), item["unit"], token)
            if converted is None:
                raise SchemaInvalid("Metric suffix uses a different unit than the named output")
            value, suffix = format(converted, "f") + " " + token, ""
        if single:
            for field, actual in item["scope"].items():
                if isinstance(actual, str):
                    declared = re.findall(r"\b" + re.escape(field) + r"\s*[:=]\s*([\w.-]+)", prose, re.I)
                    if any(v.rstrip(".") != actual for v in declared):
                        raise SchemaInvalid("Metric prose declares a different selection scope")
        return value + suffix

    return _TAG_AND_SUFFIX.sub(lambda match: project_slot(match, display), text)
