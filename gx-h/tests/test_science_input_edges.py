"""An execution uses two slots. Each subscribing node retains its own two reference edges."""
from contextlib import closing
import copy
import json
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from gx_core.artifacts import ArtifactService
from gx_core.p0 import consumption_gate, manifest, v6_decisions, v6_goal, v6_jobs
from gx_core.persistence import store
from gx_core.plugins import cli as plugin_cli
from tests import test_v62_outputs as series, test_v6_named_ports as graph
from tests.test_v6_decisions import bind_native_fixture, branch, draft


class InputOccurrences(unittest.TestCase):
    def test_same_artifact_via_direct_and_named_slots_in_opposite_orders(self):
        self.exercise_binding(reverse=False)

    def test_reordered_method_serializes_slot_assignments_across_restart_and_reuse(self):
        self.exercise_binding(reverse=True)

    def test_legacy_value_only_binding_reports_every_possible_edge(self):
        self.exercise_binding(reverse=True, binder="json.loads(json.dumps(selected))", known=False)

    def test_ordinary_python_copy_can_preserve_slot_and_reference_identity(self):
        self.exercise_binding(reverse=True, binder="copy.deepcopy(selected)")

    def exercise_binding(self, *, reverse, binder="json.loads(json.dumps(ctx.bind_slots(positions)))", known=True,
                         ports=("readings", "control"), purposes=None):
        """Returns what each node recorded, the checks of its two inputs, and the uses the host resolved per port."""
        first, second = ports
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        package = shutil.copytree(series.FIXTURE, tmp / "package")
        path = package / "series.json"
        doc = json.loads(path.read_bytes())
        method = doc["manifest"]
        argv = method["entry"]["argv_template"]
        argv[argv.index("{in.readings}")] = "{in.%s}" % first
        argv.insert(-1, "{in.%s}" % second)
        method["outputs"] = [dict(name="result.json", kind="file:series_statistic", required=True,
                                  nature="analysis", source_roles=[first, second], media_type="application/json")]
        if purposes:
            method["applicable_domain"] = {"gx.science_handoff/1": {"port_purposes": dict(zip(ports, purposes))}}
        path.write_text(json.dumps(doc))
        (package / "measure.py").write_text(
            "import json, sys\nfrom pathlib import Path\n"
            "series = [x for file in sys.argv[1:3] for x in json.loads(Path(file).read_text())['readings']]\n"
            "(Path(sys.argv[3])/'result.json').write_text(json.dumps({'readings':[sum(series)/len(series)]}))\n"
        )
        if reverse:
            descriptor = package / "gx_plugin.json"
            description = json.loads(descriptor.read_bytes())
            description["extensions"].append(dict(id="positions", contract="goal_method", version="1.0"))
            descriptor.write_text(json.dumps(description))
            (package / "plugin.py").write_text(
                "import copy, json\n"
                "def bind(ctx, capability, refs, parameters):\n"
                f"    positions = {{{first!r}: 1, {second!r}: 0}}\n"
                "    selected = {role: refs[i] for role, i in positions.items()}\n"
                f"    bound = {binder}\n"
                "    assert dict(bound) == dict(selected)\n"
                "    assert len(set(bound.values())) == len(set(refs))\n"
                "    return bound, parameters\n"
                "def register(ctx):\n"
                "    ctx.capabilities.add_manifest('series.json')\n"
                "    ctx.goal_methods.register('instrument-series@1', bind=bind)\n"
            )
        self.enterContext(patch.object(series, "FIXTURE", package))
        uses, resolve = {}, consumption_gate.resolve_port_purpose

        def resolved(capability, **named):
            use = resolve(capability, **named)
            if capability == series.METHOD:
                uses.setdefault(named.get("port_role"), set()).add(use)
            return use

        self.enterContext(patch.object(consumption_gate, "resolve_port_purpose", resolved))
        control = tmp / "control.json"
        control.write_text('{"readings":[6]}')
        db = self.db = self.enterContext(closing(store.open_store(tmp / "gx.db")))
        self.run, original = series.start_series_goal(self, db, tmp, readings={"readings":[4,8]},
                                                     extra_files=[dict(role="control", path=str(control))])
        files = json.loads(db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (self.run,)).fetchone()[0])
        control_ref = next(f["artifact_ref"] for f in files["files"] if f["role"] == "control")
        def node(name, branch_ref, inputs, **kw):
            return dict(op="add_node", branch=branch_ref, node="local:"+name, inputs=inputs,
                        capability=series.METHOD, question="Compare the series.", parameters={}, **kw)
        call = bind_native_fixture(db, self.run, tmp)
        result = v6_decisions.adopt(db, **call, decision=draft(
            {**branch(), "budget_limits":{"cpu_seconds":120,"job_submissions":4}},
            node("archive","local:sample",[original, control_ref], depends_on=[])))
        parent = result["aliases"]["local:archive"]
        producer = graph.NamedOutputs.settle(self,[parent],db)[parent]
        ref = producer["result_ref"]
        v6_goal.record_observation(db,self.run,ref,source="archived readings")
        jobs = []
        recorded = []
        first_edges = None
        for named, slots in ((1, [ref, parent]), (0, [parent, ref])):
            v6_goal.ensure_task(db, self.run)
            call = bind_native_fixture(db, self.run, tmp)
            name = "compare" + str(named)
            aliases = v6_decisions.adopt(db, **call, decision=draft(node(name, result["aliases"]["local:sample"],
                slots, depends_on=[parent], input_ports=[dict(index=named, output="result.json")])))["aliases"]
            child = aliases["local:" + name]
            if not jobs:
                with patch.object(v6_jobs, "_prospective", side_effect=InterruptedError("after binding")):
                    with self.assertRaises(InterruptedError):
                        v6_jobs.advance(db, self.run)
                db.close()
                db = self.db = self.enterContext(closing(store.open_store(tmp / "gx.db")))
            with patch.object(consumption_gate, "check_artifact_consumable",
                              wraps=consumption_gate.check_artifact_consumable) as check:
                row = graph.NamedOutputs.settle(self, [child], db)[child]
            observed = {(call.kwargs.get("output_name"), call.kwargs.get("consumption_path"))
                        for call in check.call_args_list if len(call.args) >= 3 and call.args[2] == ref}
            expected = {(role, "named_port" if index == named else "direct_artifact_ref")
                        for index, role in enumerate((second, first) if reverse else (first, second))}
            if known:
                self.assertTrue(expected <= observed, observed)
            else:
                self.assertTrue({(first, "unknown"), (second, "unknown")} <= observed, observed)
            # The path each check of the two inputs was made on, and the use of the port it was made under.
            checks = sorted({(call.kwargs["output_name"], call.kwargs["consumption_path"],
                              *(call.kwargs.get("resolved_use") or ()))
                             for call in check.call_args_list if len(call.args) >= 3 and call.args[2] == ref
                             and call.kwargs.get("consumer_capability") == series.METHOD},
                            key=lambda made: (ports.index(made[0]), made[1:]))
            self.assertEqual(row["status"], "REUSED" if jobs else "SUCCEEDED")
            jobs.append(row["job_id"])
            self.assertEqual(ArtifactService(db).read_json(row["result_ref"]), {"readings": [6]})
            bindings = json.loads(db.execute("SELECT request_json FROM v6_job_attempts WHERE node_id=?",
                                             (child,)).fetchone()[0])["binding"]["input_edges"]
            self.assertEqual([(b["role"], b["source_artifact_ref"], b["artifact_ref"]) for b in bindings],
                             [(first, ref, ref), (second, ref, ref)])
            for index, binding in zip((int(reverse), int(not reverse)), bindings):
                if known:
                    self.assertEqual(binding["input_index"], index)
                    possibilities = [binding]
                else:
                    self.assertIsNone(binding.get("input_index"))
                    self.assertEqual(binding["consumption_path"], "unknown")
                    self.assertEqual(binding["candidate_input_indices"], [0, 1])
                    possibilities = binding["candidate_input_edges"]
                    self.assertEqual([edge["input_index"] for edge in possibilities], [0, 1])
                for edge in possibilities:
                    is_named = edge["input_index"] == named
                    self.assertEqual(edge["source_artifact_ref"], ref)
                    self.assertEqual(edge["consumption_path"], "named_port" if is_named else "direct_artifact_ref")
                    self.assertEqual(edge.get("upstream_node_id"), parent if is_named else None)
                    self.assertEqual(edge.get("upstream_output_name"), "result.json" if is_named else None)
            physical = manifest.read_manifest(db, row["job_id"])["admission"]
            if first_edges is None:
                first_edges = bindings
            self.assertEqual(physical["input_edges"], first_edges)
            entries = physical["inputs"]
            self.assertEqual([(r["role"], r["artifact_ref"]) for r in entries], [(first, ref), (second, ref)])
            self.assertFalse(any("consumption_path" in item for item in entries))
            recorded.append(dict(status=row["status"], edges=bindings, admitted_edges=physical["input_edges"],
                                 admitted_inputs=entries, checks=checks))
        self.assertEqual(jobs[0], jobs[1])
        return dict(artifact=ref, producer=parent, nodes=recorded, uses=[uses.get(port) for port in ports])


class PortUses(unittest.TestCase):
    """The use a port makes of its input is resolved when the input is bound, and is read from the edge afterwards."""

    def bound(self, **options):
        study = InputOccurrences()
        self.addCleanup(study.doCleanups)
        return study, study.exercise_binding(reverse=True, **options)

    def test_edge_records_the_use_of_its_port_and_each_later_check_is_made_under_that_use(self):
        for declared, uses in ((None, [("general_downstream", False), ("general_downstream", False)]),
                               (("audit_readonly", "general_downstream"),
                                [("audit_readonly", False), ("general_downstream", True)])):
            with self.subTest(declared=declared):
                study, record = self.bound(purposes=declared)
                study.doCleanups()
                # The first node was checked again after a restart, the second when it reused the first one's job.
                self.assertEqual([node["status"] for node in record["nodes"]], ["SUCCEEDED", "REUSED"])
                for node in record["nodes"]:
                    self.assertEqual([(edge["port_purpose"], edge["governed_port"]) for edge in node["edges"]], uses)
                    self.assertEqual([(edge["port_purpose"], edge["governed_port"]) for edge in node["admitted_edges"]],
                                     uses)
                    self.assertEqual({(role, *use) for role, _, *use in node["checks"]},
                                     {(edge["role"], edge["port_purpose"], edge["governed_port"])
                                      for edge in node["edges"]})

    def test_request_of_an_earlier_release_is_read_as_today_and_is_left_as_it_was_recorded(self):
        study, _ = self.bound(purposes=("audit_readonly", "general_downstream"))
        requests = [json.loads(row[0]) for row in study.db.execute(
            "SELECT request_json FROM v6_job_attempts WHERE run_id=? ORDER BY rowid", (study.run,))]
        sharing = 0
        for request in requests:
            today = request["binding"]["input_edges"]
            occurrences = sorted(({key: edge[key] for key in ("input_index", "source_artifact_ref", "consumption_path",
                                                             "upstream_node_id", "upstream_output_name") if key in edge}
                                  for edge in today), key=lambda edge: edge["input_index"])
            self.assertEqual(v6_jobs._requested_edges(study.db, request, occurrences), today)
            # The release before this one recorded each edge without the use of its port.
            earlier = copy.deepcopy(request)
            for edge in earlier["binding"]["input_edges"]:
                del edge["port_purpose"], edge["governed_port"]
            recorded = copy.deepcopy(earlier)
            self.assertEqual(v6_jobs._requested_edges(study.db, earlier, occurrences), today)
            self.assertEqual(earlier, recorded)
            # The releases before that recorded no edges. Each input is then known by its artifact alone.
            earliest = copy.deepcopy(request)
            del earliest["binding"]["input_edges"]
            read = v6_jobs._requested_edges(study.db, earliest, occurrences)
            self.assertNotIn("input_edges", earliest["binding"])
            self.assertEqual([(edge["role"], edge["artifact_ref"], edge["port_purpose"], edge["governed_port"])
                              for edge in read],
                             [(edge["role"], edge["artifact_ref"], edge["port_purpose"], edge["governed_port"])
                              for edge in today])
            if len({edge["source_artifact_ref"] for edge in today}) == 1:
                # Both inputs of the node name one artifact, so which of them fed which port is unknown.
                # Each edge lists both, and is not refused.
                sharing += 1
                for edge in read:
                    self.assertEqual((edge["consumption_path"], edge["candidate_input_indices"]), ("unknown", [0, 1]))
                    self.assertEqual(edge["candidate_input_edges"], occurrences)
            else:
                self.assertEqual([{key: edge[key] for key in occurrences[0]} for edge in read],
                                 [next(item for item in occurrences if item["input_index"] == edge["input_index"])
                                  for edge in today])
        self.assertEqual((len(requests), sharing), (3, 2))


class VerifyListing(unittest.TestCase):
    """`plugin verify` lists the ports whose method declares no purpose for them, with the purpose the host gives."""

    def test_ports_without_a_declared_purpose_are_listed_with_their_use_and_whether_their_name_decides_it(self):
        def method(capability, roles, purposes=None):
            document = {"capability_id": capability, "version": "1",
                        "entry": {"argv_template": [f"{{in.{role}}}" for role in roles]}}
            if purposes is not None:
                document["applicable_domain"] = {"gx.science_handoff/1": {"port_purposes": purposes}}
            return json.dumps({"manifest": document}).encode()

        files = {"methods/plain.json": method("plain", ["structure", "target_spec", "readings", "parent_cohort",
                                                        "reference"], {"reference": "audit_readonly"}),
                 "methods/defaulted.json": method("defaulted", ["target_spec", "readings"],
                                                  {"default": "backbone_downstream"}),
                 "methods/tabled.json": method("mpnn-sequence-design", ["structure", "readings"])}
        loaded = SimpleNamespace(read_file=files.get,
                                 contributions=SimpleNamespace(capabilities=(*files, "another-method@1.0")))
        self.assertEqual(plugin_cli._undeclared_ports(loaded), [
            {"capability": "plain@1", "port": "structure", "read_as": "general_downstream", "governed": True,
             "by_name": True},
            {"capability": "plain@1", "port": "target_spec", "read_as": "audit_readonly", "governed": False,
             "by_name": True},
            {"capability": "plain@1", "port": "readings", "read_as": "general_downstream", "governed": False},
            {"capability": "plain@1", "port": "parent_cohort", "read_as": "general_downstream", "governed": True,
             "by_name": True},
            # A declared default answers for the other ports, except for the names the host reads as read-only.
            {"capability": "defaulted@1", "port": "target_spec", "read_as": "audit_readonly", "governed": False,
             "by_name": True},
            {"capability": "defaulted@1", "port": "readings", "read_as": "backbone_downstream", "governed": True},
            # A version in the host's table of earlier releases is answered by the table, whatever the port's name.
            {"capability": "mpnn-sequence-design@1", "port": "structure", "read_as": "backbone_downstream",
             "governed": True},
            {"capability": "mpnn-sequence-design@1", "port": "readings", "read_as": "backbone_downstream",
             "governed": True}])


if __name__ == "__main__":
    unittest.main()
