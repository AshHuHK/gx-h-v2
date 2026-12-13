"""Reconcile an unloaded worker's automatic Goal before a cold transport attach."""

from ..domain import ids
from ..errors import HoldActive, OutcomeUnknown, ScopeDenied
from ..persistence import store
from . import waits


def pause_disconnected(roots, row):
    # A cold resume (including a metering attach) can wake an idle automatic
    # Goal before GX receives the reply. Leave all active turns untouched.
    thread_id = row["thread_id"]
    latest = roots._last_worker_start(row)
    if not latest or not latest["disconnected"] or thread_id in roots.active_turns:
        return
    thread = roots._request("thread/read", {"threadId": thread_id})["thread"]
    if thread.get("id") != thread_id or not roots._matches(row, thread):
        raise ScopeDenied("official history returned a different worker root")
    state = thread.get("status", {}).get("type")
    if state == "active":
        return
    if state != "notLoaded":
        raise OutcomeUnknown("The disconnected worker is not confirmed unloaded")
    goal = roots._request("thread/goal/get", {"threadId": thread_id}).get("goal")
    if not goal or goal.get("status") not in ("active", "paused"):
        return
    recovering = goal["status"] == "paused"
    if recovering and not latest_event(roots, row, latest["turn_id"]):
        return  # An already-paused Goal alone never grants GX a continuation.
    if (goal.get("threadId") != thread_id or goal.get("objective") != roots._worker_objective(row["task_id"])
            or "origin" in goal and goal["origin"] != "automatic"):
        raise ScopeDenied("The disconnected worker has a different Goal")
    turn = next(roots.delivery._pages("thread/turns/list", {"threadId": thread_id,
        "sortDirection": "desc", "itemsView": "notLoaded", "limit": 1}), None)
    if (not turn or turn.get("id") != latest["turn_id"]
            or turn.get("status") not in ("interrupted", "failed", "completed")):
        raise OutcomeUnknown("The disconnected worker has no matching idle turn")
    # ThreadGoal has no goal ID or actor. Bind stable fields to GX's lease and
    # acknowledged start. A final accounting flush can advance elapsed time.
    unchanged = ("threadId", "objective", "tokenBudget", "tokensUsed", "createdAt")
    if any(type(goal.get(k)) is not int or goal[k] < 0 for k in ("tokensUsed", "timeUsedSeconds", "createdAt")):
        raise OutcomeUnknown("The disconnected Goal lacks a verifiable snapshot")
    proof = {"thread_id": thread_id, "turn_id": turn["id"], "task_id": row["task_id"],
             "turn_status": turn["status"], "wait_job_id": row["wait_job_id"],
             "time_used_seconds": goal["timeUsedSeconds"],
             "start_event_id": latest["event_id"], "gx_owner_sha256": ids.sha256_of_obj(latest["owner"]),
             "goal_sha256": ids.sha256_of_obj({k: goal.get(k) for k in unchanged})}
    # Commit before the RPC. A lost reply or crash can then be reconciled by
    # reading the identical, now-paused Goal, without sending a second set.
    if recovering:
        _record(roots, row, turn, proof, kind="p0.transport.goal_paused")
        return
    request_id = _record(roots, row, turn, proof, kind="p0.transport.goal_pause_requested")
    if request_id is None:
        # Attaching to an active automatic Goal can itself start a new turn.
        raise HoldActive("The disconnected worker was paused or parked before the Goal request")
    paused = roots._request("thread/goal/set", {"threadId": thread_id,
                          "origin": "automatic", "status": "paused"}).get("goal") or {}
    valid = (paused.get("status") == "paused" and ("origin" not in paused or paused["origin"] == "automatic")
             and type(paused.get("timeUsedSeconds")) is int and paused["timeUsedSeconds"] >= goal["timeUsedSeconds"]
             and ids.sha256_of_obj({k: paused.get(k) for k in unchanged}) == proof["goal_sha256"])
    if valid:
        proof["time_used_seconds"] = paused["timeUsedSeconds"]
    kind = "p0.transport.goal_paused" if valid else "p0.transport.goal_pause_rejected"
    _record(roots, row, turn, proof, kind=kind, request_id=request_id)
    if not valid:
        raise OutcomeUnknown("The disconnected Goal pause was not confirmed")


def _matches(saved, proof):
    elapsed = saved.get("time_used_seconds")
    return (type(elapsed) is int and 0 <= elapsed <= proof["time_used_seconds"]
            and all(saved.get(k) == v for k, v in proof.items() if k != "time_used_seconds"))


def _record(roots, row, turn, proof, *, kind, request_id=None):
    """Recheck the live owner on both sides of the RPC, never holding a writer across it."""
    from .roots import require_binding
    with store.transaction(roots.conn, transaction_owner="NativeRoot", operation="transport_pause",
                           run_id=roots.run_id):
        owner = require_binding(roots.conn, roots.run_id, row["thread_id"])
        if (owner["lease_id"], owner["task_id"]) != (row["lease_id"], row["task_id"]):
            raise ScopeDenied("The disconnected worker changed owners")
        latest = roots._last_worker_start(owner)
        if (not latest or not latest["disconnected"] or latest["turn_id"] != turn["id"]
                or latest["event_id"] != proof["start_event_id"]):
            raise OutcomeUnknown("The disconnected worker changed turns")
        if ids.sha256_of_obj(latest["owner"]) != proof["gx_owner_sha256"]:
            raise ScopeDenied("The disconnected lease changed owners")
        if row["thread_id"] in roots.active_turns:
            raise HoldActive("The disconnected worker resumed during the Goal check")
        if owner["wait_job_id"] != row["wait_job_id"]:
            return
        prior = latest_event(roots, owner, turn["id"])
        if job := owner["wait_job_id"]:
            # A durable park predating this read has its own authorized pause.
            # wake_job clears it only after the wake delivery is acknowledged.
            if (owner["goal_desired"] != "paused" or row["goal_desired"] != "paused"
                    or not waits.job_waiter(roots.conn, roots.run_id, owner["task_id"], job)):
                return
        elif owner["goal_desired"] not in (None, "active"):
            return
        reactivated = False
        if kind == "p0.transport.goal_pause_requested":
            if prior:
                if prior["kind"] == "p0.transport.goal_pause_rejected":
                    raise OutcomeUnknown("This turn's Goal pause was already rejected")
                if prior["kind"] == "p0.transport.goal_paused":
                    # An external reactivation invalidates the old handoff even
                    # if another writer later restores identical paused fields.
                    reactivated = True
                    kind = "p0.transport.goal_pause_rejected"
                    proof = {**proof, "reactivated_after": prior["event_id"]}
                elif not _matches(store.loads(prior, "payload_json", {}), proof):
                    raise OutcomeUnknown("The active Goal changed before the pause retry")
                else:
                    return prior["event_id"]
        else:
            if not prior or prior["kind"] == "p0.transport.goal_pause_rejected":
                return
            saved = store.loads(prior, "payload_json", {})
            if job and saved.get("wait_job_id") != job:
                return  # A different park's receipt cannot authorize this handoff.
            if prior["kind"] == "p0.transport.goal_paused":
                # Earlier confirmed receipts predate Goal fingerprints.
                if "goal_sha256" in saved and not _matches(saved, proof):
                    raise OutcomeUnknown("The paused Goal changed after confirmation")
                return
            if (request_id is not None and prior["event_id"] != request_id) or not _matches(saved, proof):
                raise OutcomeUnknown("The disconnected Goal does not match its pause request")
            proof = {**proof, "request_id": prior["event_id"], "recovered": request_id is None}
        event_id = store.append_event(roots.conn, run_id=roots.run_id, kind=kind, actor="gx",
                                      subject_kind="lease", subject_id=row["lease_id"], payload=proof)
    if reactivated:  # Raise after the rejection is durable.
        raise OutcomeUnknown("The Goal became active again after its confirmed pause")
    return event_id


def latest_event(roots, row, turn):
    return roots.conn.execute(
        """SELECT event_id,kind,payload_json FROM events WHERE run_id=? AND actor='gx'
        AND kind IN ('p0.transport.goal_pause_requested','p0.transport.goal_paused',
                     'p0.transport.goal_pause_rejected') AND subject_kind='lease' AND subject_id=?
        AND json_extract(payload_json,'$.thread_id')=? AND json_extract(payload_json,'$.turn_id')=?
        AND json_extract(payload_json,'$.task_id')=? ORDER BY event_id DESC LIMIT 1""",
        (roots.run_id, row["lease_id"], row["thread_id"], turn, row["task_id"])).fetchone()


def confirmed(roots, row, turn):
    if row["wait_job_id"] or row["goal_desired"] not in (None, "active"):
        return False
    event = latest_event(roots, row, turn)
    if not event or event["kind"] != "p0.transport.goal_paused":
        return False
    saved = store.loads(event, "payload_json", {})
    if "goal_sha256" not in saved:  # Legacy receipt scoped by task, lease, thread and turn.
        return True
    latest = roots._last_worker_start(row)
    # A closed worker also needs a disarmed Goal before attach. Only an
    # interrupted turn's receipt grants a transport interruption handoff.
    return bool(saved.get("turn_status") == "interrupted" and not saved.get("wait_job_id")
                and latest and latest["disconnected"] and latest["turn_id"] == turn
                and latest["event_id"] == saved.get("start_event_id")
                and ids.sha256_of_obj(latest["owner"]) == saved.get("gx_owner_sha256"))
