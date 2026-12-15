"""Bind a portable macro's logical producers to the current study at its first accepted use."""
import json

from ..domain import clock, ids
from ..errors import SchemaInvalid, ScopeDenied
from . import harness_policy, recipe_archive, research_joins, v6_macro_recipes


def _branches(conn, rid, branch):
    if not branch.startswith("local:"):
        return {branch}
    return {row[0] for row in conn.execute("""SELECT b.branch_id FROM v6_branches b
        JOIN v6_decisions d USING(run_id,decision_ref)
        JOIN json_each(d.receipt_json,'$.aliases') alias ON alias.value=b.branch_id
        WHERE b.run_id=? AND alias.key=?""", (rid, branch))}


def _same_branch(conn, rid, previous, branch, target):
    if previous.get("branch_id"):
        return previous["branch_id"] in target
    return branch == previous["branch"] or bool(target and _branches(conn, rid, previous["branch"]) == target)


def identity(conn, rid, reference, digest, version, prefix, inputs, branch):
    parts = [reference, digest, version, prefix, inputs]
    if not harness_policy.current(conn, rid):
        return ids.sha256_of_obj(parts)[:24]
    target = _branches(conn, rid, branch)
    if len(target) > 1:
        raise SchemaInvalid("This branch alias has multiple bindings. Select a durable branch ID.")
    # A draft can name a local branch before the first graph commit assigns its ID.
    # Recover the original instance if this is its durable spelling.
    for row in conn.execute("""SELECT payload_json FROM events WHERE run_id=? AND
            subject_kind='research_join' AND kind=? AND json_extract(payload_json,'$.goal_version')=? AND
            json_extract(payload_json,'$.instance.recipe')=? AND json_extract(payload_json,'$.instance.prefix')=?""",
            (rid, research_joins.REGISTERED, version, reference, prefix)):
        accepted = json.loads(row[0])
        instance = accepted["instance"]
        if instance["digest"] != digest or instance["inputs"] != inputs:
            continue
        if _same_branch(conn, rid, instance, branch, target):
            return accepted["key"].removeprefix("recipe-")
    return ids.sha256_of_obj(parts + [next(iter(target), branch)])[:24]


def _proposals(conn, rid, version, *, key=None, refs=None):
    if key is not None:
        clause, parameter = "json_extract(c.result_json,'$.instance_key')=?", key
    else:
        clause, parameter = "json_extract(c.result_json,'$.recipe') IN (SELECT value FROM json_each(?))", ids.canonical_json(refs)
    return conn.execute(f"""SELECT c.rowid AS issued_at,n.request_json,c.result_json
        FROM p0_roots r JOIN v6_decision_tasks t USING(task_id,run_id)
        JOIN p0_v6_native_calls n USING(thread_id)
        JOIN p0_root_calls c USING(thread_id,turn_id,call_id)
        WHERE r.run_id=? AND t.goal_version=? AND t.scope='run'
          AND json_extract(n.request_json,'$.tool')='gx_instantiate_recipe' AND {clause}
        ORDER BY c.rowid DESC""", (rid,version,parameter))


def _commission(args):
    """The Lead chooses funding and round. Scientific inputs, audience and slot identity must match."""
    return {k: v for k, v in args.items() if k not in ("sub_budget", "round")}


def _resumed_round(evidence, available):
    """Pairs are (this slot's proposal, sibling's proven opening) from one preview."""
    direct = {proposed for proposed, opened in evidence if proposed == opened}
    choices = direct & available
    if not choices:
        # A prior wave can seal between preview and opening its newly ready sibling.
        # Only advance from a proven, now sealed wave. Never chain inferred matches.
        choices = {opened for proposed, opened in evidence
                   if proposed in direct and proposed < opened and opened in available}
    return next(iter(choices)) if len(choices) == 1 else None


def resume_rounds(conn, rid, version, join, aliases, calls):
    """Only a proposal issued before a sibling's original admission proves they could run together."""
    from . import v62_rounds

    pending = {c["slot"]: c["arguments"] for c in calls if not c["opened"]}
    opened = {c["module_instance_id"]: c["slot"] for c in calls if c["opened"]}
    if not pending or not opened:
        return
    key = join["key"]
    original = join if join["revision"] == 1 else research_joins.lookup(conn, rid, key, 1)
    instance = (original or {}).get("instance")
    if not isinstance(instance, dict) or original.get("goal_version") != version or instance.get("modules") != aliases:
        return

    # Later retries also have native receipts. Only the immutable commissioning call gives
    # the correct order across Lead turns, including after a cold restart.
    anchors = {}
    for row in conn.execute("""
            SELECT m.module_instance_id,m.round,m.open_key,m.grant_json,c.rowid AS opened_at,n.request_json
            FROM v62_modules m JOIN v6_decision_tasks t ON t.run_id=m.run_id AND t.task_id=m.parent_task_id
            JOIN p0_root_calls c ON c.thread_id=json_extract(m.receipt_json,'$.thread_id')
              AND c.turn_id=json_extract(m.receipt_json,'$.turn_id') AND c.call_id=json_extract(m.receipt_json,'$.call_id')
            JOIN p0_v6_native_calls n USING(thread_id,turn_id,call_id)
            WHERE m.run_id=? AND m.goal_version=? AND t.goal_version=m.goal_version AND t.scope='run'
              AND m.module_instance_id IN (SELECT value FROM json_each(?))
              AND json_extract(n.request_json,'$.tool')='gx_open_module'""",
            (rid, version, ids.canonical_json(list(opened)))):
        slot = opened[row["module_instance_id"]]
        args = json.loads(row["request_json"])["arguments"]
        if (row["open_key"] == key + "-" + slot == args.get("operation_key")
                and row["round"] == args.get("round") and v62_rounds._formal_member(json.loads(row["grant_json"]))):
            anchors[slot] = (row["opened_at"], row["round"], _commission(args))
    if not anchors:
        return

    evidence = {slot: set() for slot in pending}
    for row in _proposals(conn, rid, version, key=key):
        issued = {c["slot"]: c["arguments"] for c in json.loads(row["result_json"])["module_calls"]
                  if c.get("arguments") and not c.get("opened") and aliases.get(c["slot"]) == c["module_instance_id"]}
        proven = {number for slot, (position, number, binding) in anchors.items()
                  if row["issued_at"] < position and slot in issued and issued[slot]["round"] == number
                  and _commission(issued[slot]) == binding}
        if not proven:
            continue
        for slot in pending.keys() & issued.keys():
            if _commission(issued[slot]) == _commission(pending[slot]):
                evidence[slot].update((issued[slot]["round"], n) for n in proven)

    numbers = {opened for pairs in evidence.values() for _, opened in pairs}
    available = {n for n in numbers if not v62_rounds._sealed(conn, rid, version, n)}
    for slot, pairs in evidence.items():
        number = _resumed_round(pairs, available)
        if number is not None:
            pending[slot]["round"] = number


def pending_adoptions(conn, rid, version, tool, args):
    """Select only exact, issued proposals, outside the decision writer."""
    if tool == "gx_open_module":
        key = args.get("operation_key", "")
        if not key.startswith("recipe-"):
            return []
        proposals = _proposals(conn, rid, version, key="recipe-" + key.split("-", 2)[1])
    else:
        nodes = [op for op in args["decision"].get("ops", []) if op.get("recipe_decision")]
        if not nodes:
            return []
        refs = sorted({op["recipe_decision"]["recipe"] for op in nodes})
        proposals = _proposals(conn, rid, version, refs=refs)
    selected = {}
    matches = {}
    issued_commission = False
    proposed_nodes = set()
    for row in proposals:
        proposal = json.loads(row["result_json"])
        key = proposal.get("instance_key")
        if not key:
            continue
        if tool == "gx_open_module":
            matched = []
            for item in proposal["module_calls"]:
                issued = item.get("arguments")
                if issued is None or issued["operation_key"] != args["operation_key"]:
                    continue
                issued_commission = True
                if _commission(args) == _commission(issued):
                    matched.append(args["operation_key"])
        else:
            matched = []
            by_node = {candidate["node"]: candidate for candidate in proposal["ops"]}
            for op in nodes:
                name = op["node"]
                candidate = by_node.get(name)
                if (not candidate or op["branch"] != candidate["branch"]
                        or op["recipe_decision"] != candidate["recipe_decision"]):
                    continue
                proposed_nodes.add(name)
                # The present Lead chooses its question; input ports and executable
                # settings identify the same step that will satisfy the Join.
                if dict(candidate, question=op.get("question")) == dict(op, question=op.get("question")):
                    matched.append(name)
        for name in matched:
            matches.setdefault(name, set()).add(key)
            selected.setdefault(key, json.loads(row["request_json"])["arguments"])
    if issued_commission and not matches:
        raise SchemaInvalid("The recipe's commission has different scientific or audience bindings. Use a new operation key for independent work.")
    if proposed_nodes - matches.keys():
        raise SchemaInvalid("This node differs from the proposed recipe stage. Rebind the recipe or commission an independent node without its recipe marker.")
    adopted_keys = set()
    for keys in matches.values():
        if len(keys) > 1:
            keys = {key for key in keys if research_joins.lookup(conn, rid, key)}
            if len(keys) != 1:
                raise SchemaInvalid("Several previewed instances match this work. Use a distinct prefix or adopt one explicitly.")
        adopted_keys.update(keys)
    return [prepare(conn, rid, version, selected[key], module_inputs=args["input_refs"] if tool == "gx_open_module" else ())
            for key in sorted(adopted_keys)]


def prepare(conn, rid, version, args, *, module_inputs=()):
    row = conn.execute(f"SELECT definition_json FROM {recipe_archive.RECORDS} WHERE reference=? AND digest=?",
                       (args["recipe"],args["digest"])).fetchone()
    if not row:
        raise SchemaInvalid("The recipe release does not match this instance")
    definition = json.loads(row[0])
    if evaluation := definition.get("evaluation"):
        from . import recipe_holdout, recipe_stages
        recipe_holdout.check_ports(definition, evaluation)
        material = recipe_stages.check_holdout(conn, evaluation, args["inputs"])
        material.require_development(module_inputs)
    macro = definition.get("macro")
    if not macro:
        raise SchemaInvalid("Explicit logical Join adoption requires a macro recipe")
    key = "recipe-" + identity(conn, rid, args["recipe"], args["digest"], version, args["prefix"], args["inputs"], args["branch"])
    modules = {m["slot"]:m for m in macro["modules"]}
    steps = {s["slot"]:s for s in definition["steps"]}
    dependencies = {}
    for slot, producer in {**steps,**modules}.items():
        ports = [
            {"slot": p.get("module", p.get("step")), "output_name": p["output"]}
            for p in producer["inputs"]
            if isinstance(p, dict) and ("module" in p or "step" in p)
        ]
        named = {p["slot"] for p in ports}
        dependencies[slot] = ports + [{"slot":dep} for dep in producer.get("depends_on",[]) if dep not in named]
    ports = []
    for port in macro["join"]["ports"]:
        alternatives = []
        for alt in port["alternatives"]:
            slot = alt.get("module",alt.get("step"))
            if modules.get(slot,{}).get("communication") == "isolated":
                raise ScopeDenied("An isolated researcher cannot be a Join source")
            alternatives.append({"recipe_slot":slot,"output_name":alt["output_name"]})
        ports.append(dict(slot=port["slot"],required=port.get("required",False),alternatives=alternatives))
    spec = {k:v for k,v in macro["join"].items() if k != "ports"}
    spec.update(key=key,ports=ports,question=macro["decision_point"]["question"])
    from . import research_questions
    goal = conn.execute("SELECT goal_version,status,goal FROM v6_goals WHERE run_id=?", (rid,)).fetchone()
    target_snap = research_joins._registration_snapshot(
        conn, rid, goal or {"goal_version": version, "goal": ""}, None
    )
    qb = research_questions.resolve_join_question_binding(
        target_snap, key=key, label=macro["decision_point"]["question"], match_unique_title=False,
    )
    instance = {key:args[key] for key in ("recipe","digest","prefix","branch","inputs")}
    instance.update(dependencies=dependencies,modules={
        slot:"module_"+ids.sha256_of_obj([rid,key+"-"+slot])[:32] for slot in modules})
    return dict(scope="run",key=key,goal_version=version,revision=1,spec=spec,question_binding=qb,instance=instance)


def adopt(conn, rid, plan, aliases=None):
    """The native callback commits this registration with the first accepted commission."""
    latest = research_joins.lookup(conn,rid,plan["key"])
    if latest:
        original = research_joins.lookup(conn,rid,plan["key"],1)
        if original and original.get("instance"):
            previous = original["instance"]
            instance = plan["instance"]
            branch = instance["branch"]
            if (all(previous[field] == instance[field] for field in ("recipe", "digest", "inputs", "prefix"))
                    and _same_branch(conn, rid, previous, branch, _branches(conn, rid, branch))):
                return latest
        raise SchemaInvalid("The recipe's Join key is already used by another watch; choose another instance prefix")
    instance = plan["instance"]
    branch = instance["branch"]
    bound = (aliases or {}).get(branch) or next(iter(_branches(conn, rid, branch)), None)
    if bound:
        instance["branch_id"] = bound
    delay = plan["spec"].get("timeout_seconds")
    deadline = clock.now().timestamp()+delay if delay else None
    event = research_joins._emit(conn,rid,research_joins.REGISTERED,dict(plan,deadline=deadline))
    return dict(plan,registration_event=event,state="WAITING",outcome=None,outcome_event=None,deadline=deadline)


class Producers:
    """Observe physical bindings when present. An unborn producer inherits its prerequisites' reachability."""
    def __init__(self, conn, rid, row):
        self.conn, self.rid = conn,rid
        instance = self.instance = row["instance"]
        pinned = conn.execute(f"SELECT definition_json FROM {recipe_archive.RECORDS} WHERE reference=? AND digest=?",
                              (instance["recipe"],instance["digest"])).fetchone()
        if not pinned:
            raise SchemaInvalid("The adopted recipe definition is unavailable")
        definition = json.loads(pinned[0])
        steps = {s["slot"]:s for s in definition["steps"]}
        self.nodes = v6_macro_recipes._bound_nodes(conn,rid,instance["recipe"],instance["digest"],instance["prefix"],
                                                  instance.get("branch_id", instance["branch"]),steps,instance["inputs"])
        self.cache = {}

    def location(self, slot):
        if slot in self.nodes:
            return {"node_id": self.nodes[slot]}
        mid = self.instance["modules"].get(slot)
        if mid and research_joins._module(self.conn,self.rid,mid):
            return {"module_instance_id":mid}
        return None

    def observe(self, slot, output):
        key = slot,output
        if key not in self.cache:
            self.cache[key] = self._observe(slot,output)
        return self.cache[key]

    def _observe(self, slot, output):
        where = self.location(slot)
        if where and output is None and "module_instance_id" in where:
            output = "report"
        if where and output is None:
            node = research_joins._node(self.conn,self.rid,where["node_id"])
            status = node["status"]
            if status in ("SUCCEEDED","REUSED"):
                return dict(where,state="AVAILABLE",status=status,evidence=[])
            if status == "SKIPPED_UPSTREAM_EMPTY":
                return dict(where,state="SKIPPED_UPSTREAM_EMPTY",status=status,reason="upstream_zero_eligible",empty_set_settled=True)
            if status in ("BLOCKED","FAILED","CANCELLED"):
                return dict(where,state="MISSING",reason=status)
            return dict(where,state="PENDING",status=status,job_id=node["job_id"])
        if where:
            result = research_joins._source_result(self.conn,self.rid,dict(where,output_name=output))
            return {**where,**result}
        waiting = []
        for dependency in self.instance["dependencies"][slot]:
            observation = self.observe(dependency["slot"],dependency.get("output_name"))
            # A named prerequisite cannot deliver a corrupt artifact to the next module.
            if observation.get("evidence"):
                from ..artifacts import ArtifactService
                observation = dict(observation)
                research_joins._check_deliveries(ArtifactService(self.conn),observation,{})
            if observation["state"] != "AVAILABLE":
                waiting.append({**dependency,**{k:v for k,v in observation.items() if k!="evidence"}})
        if waiting and all(item["state"] == "SKIPPED_UPSTREAM_EMPTY" for item in waiting):
            return dict(recipe_slot=slot,planned_module=slot in self.instance["modules"],state="SKIPPED_UPSTREAM_EMPTY",waiting_on=waiting,
                        reason="upstream_zero_eligible",empty_set_settled=True)
        missing = any(item["state"] != "PENDING" for item in waiting)
        return dict(recipe_slot=slot,planned_module=slot in self.instance["modules"],state="MISSING" if missing else "PENDING",waiting_on=waiting,
                    reason="prerequisite_unreachable" if missing else "awaiting_commission")

    def physical_spec(self, spec):
        ports = []
        for port in spec["ports"]:
            alternatives = []
            for alt in port["alternatives"]:
                location = self.location(alt["recipe_slot"])
                if not location:
                    return None
                alternatives.append(dict(location,output_name=alt["output_name"]))
            ports.append(dict(port,alternatives=alternatives))
        return dict(spec,ports=ports)
