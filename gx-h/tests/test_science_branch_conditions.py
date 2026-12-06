"""Immutable branch conditions from normal decisions, job admission, settlement and brief."""
import json
import tempfile
import unittest
from pathlib import Path

from gx_core.artifacts import ArtifactService
from gx_core.p0 import design_charter, manifest, v6_decisions, v6_goal
from gx_core.persistence import store
from tests.test_v6_decisions import bind_native_fixture, branch, draft
from tests import test_v6_named_ports as named_ports


class BranchConditions(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.db = store.open_store(self.work / 'gx.db')
        self.addCleanup(self.db.close)
        self.versions = []
        for name, ph, note in [('low', 5.5, ''), ('neutral', 7.0, ''), ('annotated', 5.5, 'Reviewed.')]:
            doc = {'schema': 'gx.research_conditions/1', 'conditions': {
                'parent': {'role': 'fixed', 'required_value': 'WT'},
                'substrate': {'role': 'fixed', 'required_value': 'same sugar'},
                'ph': {'role': 'factor', 'required_value': ph, 'unit': 'pH'}}, 'notes': note}
            path = self.work / (name + '.json')
            path.write_text(json.dumps(doc))
            self.versions.append({'role': name, 'path': str(path), 'media_type': 'application/json'})
        path = Path(__file__).resolve().parents[2] / 'examples/v62a-data-inventory/grant.json'
        cfg = json.loads(path.read_bytes())
        for f in cfg['input_files']:
            f['path'] = str(path.parent / f['path'])
        cfg['input_files'].extend(self.versions)
        cfg.update(mode='goal', objective='Compare the experimental conditions.')
        self.run = v6_goal.start(self.db, cfg, run_key='science-conditions', current=None)['run_id']
        inputs = json.loads(self.db.execute('SELECT inputs_json FROM runs WHERE run_id=?',(self.run,)).fetchone()[0])['files']
        self.refs = {f['role']: f['artifact_ref'] for f in inputs}
        self.structure = inputs[0]['artifact_ref']

    def test_generic_and_explicit_charter(self):
        make = design_charter.create_pointer_charter
        cfg = make(self.db, self.run)['slots']['chemistry_and_scope']
        self.assertEqual((cfg['chemistry'],cfg['fixed_receptor'],cfg['applicable_scope']), ('general',None,'general_research'))
        self.assertEqual(make(self.db, self.run, preset_id='macrocycle_head_to_tail_fixed_receptor')['slots']['chemistry_and_scope']['chemistry'], 'head_to_tail_amide')
        # A single sealed document can supply both roles. Source identity alone
        # cannot choose between them; the consumer's bound port does.
        roles = ("target_spec", "evaluation_criteria")
        pin = {"artifact_ref": self.refs["low"], "sha256": ArtifactService(self.db).describe(self.refs["low"])["sha256"]}
        sub = design_charter.condition_slice(self.db, "branch", dict.fromkeys(roles, pin),
            [dict(pin, role=r) for r in roles], {}, {})
        self.assertEqual({p: v["source_role"] for p, v in sub["bound_ports"].items()}, {r: r for r in roles})

    def test_branch_conditions_at_adoption_and_dispatch(self):
        cap = 'tl1a-coordinate-quality@1'
        def node(name):
            return dict(op='add_node',node='local:job_'+name,branch='local:'+name,
                        capability=cap,inputs=[self.structure],parameters={},depends_on=[],question='Count coordinates.')
        names = ['low','neutral','annotated']
        body = draft(*[{**branch(n), 'budget_limits': {'job_submissions': 1, 'cpu_seconds': 60}} for n in names],
                     *[node(n) for n in names])
        body['adopt_governing_versions'] = [dict(role='research_conditions', branch='local:'+n, artifact_ref=self.refs[n]) for n in names]
        lead = bind_native_fixture(self.db,self.run,self.work)
        receipt = v6_decisions.adopt(self.db, **lead, decision=body)
        nids = [receipt['aliases']['local:job_'+n] for n in names]
        # Change the branch after commissioning and before the old job even starts.
        v6_goal.record_observation(self.db, self.run, self.refs['neutral'], source='compare')
        task = v6_goal.ensure_task(self.db, self.run)
        amended = draft(branch('documentation'))
        amended['adopt_governing_versions'] = [dict(role='research_conditions',
            branch=receipt['aliases']['local:low'], artifact_ref=self.refs['neutral'])]
        v6_decisions.adopt(self.db, **bind_native_fixture(self.db, self.run, self.work, task_id=task), decision=amended)
        settled = named_ports.NamedOutputs.settle(self,nids,self.db)
        subscriptions = []
        for n, nid in zip(names,nids):
            row = settled[nid]
            self.assertIn(row['status'], ('SUCCEEDED','REUSED'), dict(row))
            req = json.loads(self.db.execute('SELECT request_json FROM v6_job_attempts WHERE node_id=?',(nid,)).fetchone()[0])
            sub = req['binding']['research_condition_slice']
            expected = 7.0 if n == 'neutral' else 5.5
            self.assertEqual(sub['conditions']['ph']['required_value'],expected)
            self.assertEqual(sub['conditions']['ph']['role'],'factor')
            self.assertEqual(sub['versions']['research_conditions']['artifact_ref'],self.refs[n])
            self.assertNotIn('ph',sub['subscribed'])
            subscriptions.append(sub)
            physical = manifest.read_manifest(self.db,row['job_id'])
            self.assertEqual(physical['admission']['research_condition_slice']['slice_sha256'],sub['slice_sha256'])
            terminal = self.db.execute("SELECT event_id FROM events WHERE subject_id=? AND kind='job.transition' AND new_state='SUCCEEDED'",(row['job_id'],)).fetchone()[0]
            before = design_charter.settlement_view(self.db,self.run,terminal-1,job_ids=[row['job_id']])
            at = design_charter.settlement_view(self.db,self.run,terminal,job_ids=[row['job_id']])
            self.assertEqual(before,[])
            self.assertEqual(at[0]['job_id'],row['job_id'])
            self.assertIsNone(at[0]['conditions']['ph']['model_input'])
            self.assertIsNone(at[0]['conditions']['ph']['observed'])
        self.assertEqual(len({s['slice_sha256'] for s in subscriptions}),1)
        # This deterministic reader uses only the original coordinates.
        self.assertEqual(len({settled[n]['job_id'] for n in nids}), 1)
        self.assertIn('REUSED', {settled[n]['status'] for n in nids})
        current = self.db.execute("SELECT artifact_ref FROM p0_branch_adopted_versions WHERE branch_id=?",
                                  (receipt['aliases']['local:low'],)).fetchone()[0]
        self.assertEqual(current, self.refs['neutral'])
        self.assertEqual(subscriptions[0]['versions']['research_conditions']['artifact_ref'], self.refs['low'])
        # The Lead sees three branch uses and one physical settlement. An unchanged
        # computation lends no new measurement to either requested pH condition.
        from gx_core.p0 import v62_lead
        v6_goal.record_observation(self.db, self.run, self.refs["annotated"], source="comparison")
        followup = v6_goal.ensure_task(self.db, self.run)
        brief = json.loads(self.db.execute("SELECT input_json FROM tasks WHERE task_id=?", (followup,)).fetchone()[0])["brief"]
        job, = {settled[n]["job_id"] for n in nids}
        self.assertEqual([m["job_id"] for m in brief["scientific_settlements"]], [job])
        uses = {u["node_id"]: u for u in brief["condition_uses"]}
        self.assertEqual(set(uses), set(nids))
        for name, nid in zip(names, nids):
            self.assertEqual(uses[nid]["condition_version"]["artifact_ref"], self.refs[name])
            self.assertEqual(uses[nid]["conditions"]["ph"], {**subscriptions[names.index(name)]["conditions"]["ph"],
                                                              "model_scope": "UNKNOWN", "observation_scope": "UNASSESSED"})
            self.assertEqual(uses[nid]["source_settlement_event_id"], terminal)
        last = max(uses.values(), key=lambda u: u["node_settled_event_id"])
        earlier = design_charter.settled_condition_uses(self.db, self.run, last["node_settled_event_id"]-1,
                                                         [last["node_id"]], brief["scientific_settlements"])
        self.assertEqual(earlier, [])
        only_one = design_charter.settled_condition_uses(self.db, self.run, brief["trigger"]["through_cursor"],
                                                         [nids[0]], brief["scientific_settlements"])
        self.assertEqual([u["node_id"] for u in only_one], [nids[0]])
        # Force normal packet pagination with a smaller delivery budget.
        _, packet = v62_lead.deliver(self.db, brief, 16384)
        self.assertIn("full_brief_ref", packet)
        self.assertEqual({(u["branch_id"],u["job_id"]) for u in packet["condition_uses"]},
                         {(u["branch_id"],u["job_id"]) for u in uses.values()})



class ConditionSettlement(unittest.TestCase):
    def test_model_actual_independent_observation_withdrawal_and_evaluator_failure(self):
        from shutil import copytree
        from unittest.mock import patch
        from gx_core.p0 import sci_verification, v62_sources
        from tests import test_v62_outputs as series

        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        db = store.open_store(work / "gx.db")
        self.addCleanup(db.close)
        package = copytree(series.FIXTURE, work / "package")
        descriptor = package / "series.json"
        method = json.loads(descriptor.read_bytes())
        for output in method["manifest"]["outputs"]:
            output["media_type"] = "application/json"
        descriptor.write_text(json.dumps(method))
        # Independent CPU process emits a model input attestation and a separate
        # observed instrument reading. The deliberately wrong analysis field is ignored.
        (package / "measure.py").write_text(
            'import json, sys\nfrom pathlib import Path\n'
            'source = json.loads(Path(sys.argv[1]).read_bytes())\nout = Path(sys.argv[2])\n'
            '(out / "next.json").write_text(json.dumps({"conditioned_on":["ph"],"ph": source["model_ph"]}))\n'
            '(out / "optional.json").write_text(json.dumps({"measured_conditions":{"ph":source["meter_ph"]}}))\n'
            '(out / "mean.json").write_text(json.dumps({"measured_conditions":{"ph":999}}))\n')
        self.enterContext(patch.object(series, "FIXTURE", package))
        charter = work / "requirements.json"
        charter.write_text(json.dumps({"schema": "gx.research_conditions/1", "conditions":
                                       {"ph": {"role": "fixed", "required_value": 5.5, "unit": "pH"}}}))
        self.run, raw = series.start_series_goal(self, db, work, effort="medium", module_policy={"brief_bytes":8000}, readings={
            "schema":"instrument/1", "readings":[1,2], "model_ph":7, "meter_ph":5.5},
            extra_files=[{"role":"conditions","path":str(charter),"media_type":"application/json"}])
        inputs = json.loads(db.execute("SELECT inputs_json FROM runs WHERE run_id=?",(self.run,)).fetchone()[0])
        version = inputs["files"][1]["artifact_ref"]
        asset = ArtifactService(db)
        data = asset.read_bytes(raw)
        with store.transaction(db):
            sid = v62_sources.persist_index(db, self.run, raw, asset.describe(raw)["sha256"], "readings.json", "json",
                                            len(data), {}, v62_sources.document_index(data, "json"))
        node = dict(op="add_node",node="local:reader",branch="local:sample",capability=series.METHOD,
                    inputs=[raw],parameters={},depends_on=[],question="Compare observed and predicted input conditions.")
        decision = draft({**branch(),"budget_limits":{"cpu_seconds":60,"job_submissions":1}},node)
        decision["adopt_governing_versions"] = [dict(role="research_conditions",artifact_ref=version,branch="local:sample")]
        receipt = v6_decisions.adopt(db, **bind_native_fixture(db,self.run,work), decision=decision)
        nid = receipt["aliases"]["local:reader"]
        def fault(**_):
            # The evidence changes between reading the output and committing the
            # evaluator. The original result must still settle in its frozen scope.
            with store.transaction(db):
                store.transition(db, machine="source", subject_id=sid, to_state="RETRACTED", actor="test")
            raise ValueError("injected scientific evaluator failure")
        with patch.object(sci_verification,"should_run_scientific_verification",return_value=True), \
             patch.object(sci_verification,"verify_staged_job_outputs",side_effect=fault):
            row = named_ports.NamedOutputs.settle(self,[nid],db)[nid]
        self.assertEqual(row["status"],"SUCCEEDED")
        job = row["job_id"]
        terminal = db.execute("SELECT event_id FROM events WHERE subject_id=? AND kind='job.transition' AND new_state='SUCCEEDED'", (job,)).fetchone()[0]
        view = design_charter.settlement_view(db,self.run,terminal,job_ids=[job])
        result, = view
        ph = result["conditions"]["ph"]
        self.assertEqual((ph["required_value"],ph["model_input"],ph["observed"]), (5.5,7,5.5))
        self.assertEqual((ph["model_scope"],ph["observation_scope"]), ("MISMATCH","MATCH"))
        self.assertEqual({asset.describe(e["artifact_ref"])["sha256"] for e in result["condition_evidence"]},
                         {e["sha256"] for e in result["condition_evidence"]})
        self.assertEqual(result["receipt"]["overall_scientific_verdict"],"UNASSESSED")
        self.assertFalse(result["receipt"]["schema_valid"])
        self.assertEqual(result["current_evidence"]["status"], "UNASSESSED")
        self.assertEqual(result["evaluation_error"]["message"], "injected scientific evaluator failure")
        self.assertEqual(result["current_evidence"]["unavailable_dependencies"][raw]["reason_code"],"SOURCE_RETRACTED")
        self.assertEqual(design_charter.settlement_view(db,self.run,terminal-1,job_ids=[job]),[])
        self.assertEqual(design_charter.settlement_view(db,self.run,terminal,job_ids=[job]),view)
        # The actual next decision receives the same scoped facts.
        v6_goal.record_observation(db, self.run, version, source="scope-reviewed")
        task = v6_goal.ensure_task(db,self.run)
        brief = json.loads(db.execute("SELECT input_json FROM tasks WHERE task_id=?",(task,)).fetchone()[0])["brief"]
        from gx_core.p0 import v62_lead, v6_native
        packet = brief
        self.assertLessEqual(len(v6_native.PREFIX.encode()) + v62_lead._size(packet), 8000)
        card, = packet["condition_uses"]
        self.assertEqual(card["conditions"]["ph"]["observation_scope"], "MATCH")
        self.assertEqual(card["current_evidence"]["status"], "UNASSESSED")
        self.assertEqual(card["current_evidence"]["unavailable_dependencies"][raw]["reason_code"], "SOURCE_RETRACTED")
        summary = packet["condition_support_summary"]
        self.assertGreaterEqual(summary["reasons"]["SOURCE_RETRACTED"], 1)
        self.assertGreaterEqual(summary["recorded_observation_scopes"]["MATCH"], 1)
        detail = asset.read_json(packet["full_brief_ref"])
        self.assertEqual(detail["trigger"]["through_cursor"], packet["trigger"]["through_cursor"])
        self.assertEqual(detail["scientific_settlements"][0], result)
        self.assertEqual(detail["condition_uses"][0]["node_id"], card["node_id"])

    def test_bound_governing_document_reuses_only_its_subscribed_fields(self):
        from shutil import copytree
        from unittest.mock import patch
        from tests import test_v62_outputs as series

        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        db = store.open_store(work / "gx.db")
        self.addCleanup(db.close)
        package = copytree(series.FIXTURE, work / "package")
        package_file = package / "gx_plugin.json"
        release = json.loads(package_file.read_bytes())
        release["extensions"].append({"id":"instrument-series-research", "contract":"goal_method", "version":"1.0"})
        package_file.write_text(json.dumps(release))
        (package / "plugin.py").write_text(
            'def bind(ctx, cap, refs, parameters):\n'
            '    return {"readings":ctx.condition_input(refs[0], ("ph",))}, parameters\n'
            'def register(ctx):\n'
            '    ctx.capabilities.add_manifest("series.json")\n'
            '    ctx.goal_methods.register("instrument-series@1", bind=bind)\n')
        (package / "measure.py").write_text(
            'import json, sys\nfrom pathlib import Path\n'
            'doc = json.loads(Path(sys.argv[1]).read_bytes())\nout = Path(sys.argv[2])\n'
            'assert set(doc) == {"schema", "conditions"} and set(doc["conditions"]) == {"ph"}\n'
            '(out / "mean.json").write_text(json.dumps(doc))\n'
            '(out / "next.json").write_text(json.dumps({"ph":doc["conditions"]["ph"]["required_value"],'
            '"conditioned_on":["ph"]}))\n')
        method_file = package / "series.json"
        method = json.loads(method_file.read_bytes())
        method["manifest"]["method_card"]["applicable_domain"] = {"randomness":{"mode":"deterministic"}}
        for output in method["manifest"]["outputs"]:
            output["media_type"] = "application/json"
        method_file.write_text(json.dumps(method))
        self.enterContext(patch.object(series, "FIXTURE", package))
        documents = []
        for ph, note in [(5.5,"original"),(5.5,"different background"),(7.0,"different requirement")]:
            documents.append({"schema":"gx.research_conditions/1","notes":note,"conditions":{
                "ph":{"role":"factor","unit":"pH","required_value":ph},
                "parent":{"role":"fixed","required_value":"WT"}}})
        extra = []
        for i, doc in enumerate(documents[1:],1):
            path = work / f"v{i}.json"
            path.write_text(json.dumps(doc))
            extra.append({"role":f"v{i}", "path":str(path),"media_type":"application/json"})
        self.run, _ = series.start_series_goal(self,db,work,readings=documents[0],extra_files=extra)
        refs = [f["artifact_ref"] for f in json.loads(db.execute("SELECT inputs_json FROM runs WHERE run_id=?",
                         (self.run,)).fetchone()[0])["files"]]
        nodes = [dict(op="add_node", node=f"local:n{i}", branch=f"local:b{i}", capability=series.METHOD,
                      inputs=[ref], parameters={},depends_on=[],question="Inspect the subscribed pH.") for i,ref in enumerate(refs)]
        body = draft(*[{**branch(f"b{i}"), "budget_limits":{"cpu_seconds":60,"job_submissions":1}} for i in range(3)], *nodes)
        body["adopt_governing_versions"] = [dict(role="research_conditions", branch=f"local:b{i}", artifact_ref=ref)
                                            for i,ref in enumerate(refs)]
        receipt = v6_decisions.adopt(db,**bind_native_fixture(db,self.run,work),decision=body)
        nids = [receipt["aliases"][n["node"]] for n in nodes]
        states = named_ports.NamedOutputs.settle(self,nids,db)
        physical = [states[n]["job_id"] for n in nids]
        self.assertEqual(physical[0], physical[1], [dict(states[n]) for n in nids])
        self.assertNotEqual(physical[0], physical[2])
        assets = ArtifactService(db)
        for i, nid in enumerate(nids):
            self.assertIn(states[nid]["status"], ("SUCCEEDED", "REUSED"))
            req = json.loads(db.execute("SELECT request_json FROM v6_job_attempts WHERE node_id=?",(nid,)).fetchone()[0])
            sub = req["binding"]["research_condition_slice"]
            view = sub["projected_inputs"]["readings"]
            self.assertEqual(view["source_ref"],refs[i])
            self.assertEqual(view["source_sha256"],assets.describe(refs[i])["sha256"])
            original = manifest.read_manifest(db, physical[i])
            actual = assets.read_json(original["admission"]["inputs"][0]["artifact_ref"])
            self.assertEqual(actual,{"schema":"gx.research_conditions/1","conditions":{"ph":documents[i]["conditions"]["ph"]}})
            self.assertEqual(original["admission"]["inputs"][0]["sha256"],view["sha256"])
