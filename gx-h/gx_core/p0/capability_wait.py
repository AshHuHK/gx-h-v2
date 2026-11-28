"""Wake a Lead once when an exact method becomes usable for its parked route."""
import json

from ..capabilities.manifest import parse_capability_version
from ..errors import SchemaInvalid
from ..persistence import store
from ..plugins import goal
from . import capability_views, catalog_index, pi_method_scope, v62_catalog

READY = "research.capability.ready"
WAITING = "WAITING_CAPABILITY"


def open_intents(conn, rid):
    row = conn.execute("""SELECT json_extract(v.graph_json,'$.intents'),g.goal_version
        FROM v6_graph_versions v JOIN v6_goals g USING(run_id)
        WHERE v.run_id=? AND g.status='OPEN' ORDER BY v.version DESC LIMIT 1""", (rid,)).fetchone()
    if not row or not row[0]:
        return []
    return [r for r in json.loads(row[0]).values() if r["goal_version"] == row[1] and r["phase"] == "OPEN"]


def all_parked(conn, rid):
    routes = open_intents(conn, rid)
    return bool(routes) and all(r.get("binding_state") == WAITING for r in routes)


def receipt(conn, rid, route, *, through=None):
    row = conn.execute("""SELECT event_id,payload_json FROM events WHERE subject_kind='capability_wait'
        AND subject_id=? AND run_id=? AND kind=? AND json_extract(payload_json,'$.revision')=?
        AND json_extract(payload_json,'$.goal_version')=? AND (? IS NULL OR event_id<=?) LIMIT 1""",
        (route["intent"], rid, READY, route["revision"], route["goal_version"], through, through)).fetchone()
    if row:
        return dict(json.loads(row["payload_json"]), event_id=row["event_id"])


def pending(conn, rid):
    return [dict(intent=r["intent"], revision=r["revision"], goal_version=r["goal_version"], **r["capability_wait"])
            for r in open_intents(conn, rid) if r.get("binding_state") == WAITING and not receipt(conn, rid, r)]


def _choices(conn, rid):
    inputs = v62_catalog._inputs(conn, rid)
    ceiling = pi_method_scope.ceiling(conn, rid)
    rows = catalog_index._method_rows(conn, rid, {"scope":"run"}, inputs, goal.catalog(conn, rid))
    return [dict(capability=r["reference"], digest=r["digest"], provider=r["provider"],
                 provider_digest=r["_bound_provider_digest"], status=r["status"]) for r in rows
            if r["status"] in ("available", "selectable") and (ceiling is None or r["reference"] in ceiling)]


def prepare(conn, rid, spec):
    ref = spec["capability"]
    parse_capability_version(ref)
    if not spec["reason"].strip():
        raise SchemaInvalid("Give the reason this route needs the missing capability")
    if any(r["capability"] == ref for r in _choices(conn, rid)):
        raise SchemaInvalid("This exact method is already available or selectable; consult its catalog card")
    options = capability_views.bound_options(conn, rid, v62_catalog._inputs(conn, rid))
    pin = {k:v for k,v in options.get(ref, {}).items() if k != "method"}
    for entry in goal.catalog(conn, rid):
        if entry["capability_version"] == ref:
            plugin = entry.get("plugin")
            pin = {"digest": entry["portable_sha256"], "provider": None, "provider_digest": None}
            if plugin:
                pin.update(provider=plugin["id"] + "@" + plugin["version"], provider_digest=plugin["sha256"])
            break
    return {"capability": ref, "reason": spec["reason"], "pin": pin}


def refresh(conn, rid):
    # Hash/load deployment packages before taking the SQLite writer. The existing catalog
    # supplies authority and pin checks. A refresh creates no binding or execution grant.
    if not pending(conn, rid):
        return {"run_id": rid, "woken": []}
    catalog_index.installed_methods()
    woken = []
    with store.transaction(conn, transaction_owner="GoalCapabilities", operation="refresh_waits", run_id=rid):
        waits = pending(conn, rid)
        available = _choices(conn, rid)
        for wait in waits:
            matches = [r for r in available if r["capability"] == wait["capability"]
                       and all(r[key] == value for key, value in wait["pin"].items())]
            if len(matches) == 1:
                match, = matches
                payload = {**wait, **match}
                eid = store.append_event(conn, run_id=rid, actor="GX", kind=READY, subject_kind="capability_wait",
                                         subject_id=wait["intent"], payload=payload)
                woken.append(dict(payload, event_id=eid))
    return {"run_id": rid, "woken": woken}
