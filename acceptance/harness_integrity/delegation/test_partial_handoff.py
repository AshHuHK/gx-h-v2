"""A funded local researcher returns its completed source read and grid Job when its seat ends."""
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from acceptance.harness_integrity.wait import local_responses
from gx_core.artifacts import ArtifactService
from gx_core.p0 import v6_native

ROOT = Path(__file__).resolve().parents[3]
DELIVERY = 'Report the calibration note and the score at two from the supplied grid.'


def native_turn(body):
    items = body['input']
    for i in reversed(range(len(items))):
        if items[i].get('role') not in ('user', 'developer'):
            continue
        content = items[i]['content']
        texts = [content] if isinstance(content, str) else [part.get('text', '') for part in content]
        for text in texts:
            if v6_native.PREFIX in text:
                brief = json.JSONDecoder().raw_decode(text.split(v6_native.PREFIX, 1)[1].lstrip())[0]
                calls = {v['call_id']: v for v in items[i+1:] if v.get('type') == 'function_call'}
                done = {}
                reads = {}
                for value in items[i+1:]:
                    if value.get('type') != 'function_call_output' or value['call_id'] not in calls:
                        continue
                    call = calls[value['call_id']]
                    raw = value['output']
                    done[call['name']] = raw
                    if call['name'] == 'gx_read_artifact':
                        reads[json.loads(call['arguments'])['ref']] = reply(raw)
                return brief, done, reads
    raise ValueError('No research brief in this native request')


def reply(raw):
    return json.loads(raw if isinstance(raw, str) else ''.join(part['text'] for part in raw if 'text' in part))


def respond(body, ident):
    brief, done, reads = native_turn(body)
    module = brief.get('module', {})
    reports = brief.get('module_reports', [])
    status = {r['status']: r for r in reports}
    description = {'scope': brief['scope'], 'prior_reports': list(status)}
    refs = {item['role']:item['artifact_ref'] for item in brief.get('materials', [])}

    def call(name, args):
        return local_responses.tool_call(body, name, args, ident), {**description, 'tool':name}

    if 'gx_decide_revision' in done or 'gx_submit_module_report' in done:
        return {'type':'message', 'id':ident, 'role':'assistant', 'content':[
            {'type':'output_text', 'text':'Submitted the scoped product.'}]}, description
    if not module:
        if 'COMPLETE' in status or ('PARTIAL' in status and not status['PARTIAL'].get('partial_handoff')):
            return call('gx_decide_revision', {'decision':{'rationale':'Record the available instrument reports.',
                'evidence_refs':[r['report_ref'] for r in reports],
                'ops':[{'op':'close_run', 'claim_refs':[], 'unresolved':['Limits of instrument calibration.']}]}})
        if 'gx_open_module' in done:
            return call('gx_decide_revision', {'decision':{'rationale':'Await the commissioned gauge report.', 'ops':[]}})
        if 'gx_query_catalog' not in done:
            return call('gx_query_catalog', {'kind':'all', 'pi_method_scope':[], 'limit':1})
        first = 'PARTIAL' not in status
        if not first:
            follow = status['PARTIAL']
            description['lead_partial'] = follow['partial_handoff']
        return call('gx_open_module', {'module_id':'ad_hoc','module_version':'1','operation_key':'initial' if first else 'finish',
            'round':1 if first else 2, 'focus':'Check the gauge note and the printed grid score.', 'expected_delivery':DELIVERY,
            'input_refs':list(refs.values()) if first else [follow['report_ref']], 'capabilities':['fixture-grid@1'] if first else [],
            'sub_budget': {'api_calls':1 if first else 2, 'tokens':8000, 'worker_tasks':2,
                           **({'job_submissions':1, 'cpu_seconds':100} if first else {})}})
    description['round'] = module['round']
    note = refs['literature']
    if module['round'] == 1:
        if 'gx_read_source' not in done:
            return call('gx_read_source', {'source_ref':note, 'segment_id':'p2'})
        if 'gx_send_research_hint' not in done:
            return call('gx_send_research_hint', {'action':'publish','topic':'gauge','question':'Can the second paragraph explain the calibration?',
                                                   'source_refs':[note],'operation_key':'calibration-hint'})
        return call('gx_decide_revision', {'decision':{'rationale':'Score the supplied instrument grid once.', 'ops':[
            {'op':'add_node','node':'local:score','branch':module['branch_id'],'capability':'fixture-grid@1',
             'inputs':[refs['material']], 'parameters':{'operation':'score'}, 'question':'What score was measured at two?'}]}})
    saved_report = next(row for row in brief['materials'] if row['role']=='module_report')
    report_ref = saved_report['artifact_ref']
    if report_ref not in reads:
        return call('gx_read_artifact', {'ref':report_ref, 'operation_key':'read-partial'})
    progress = saved_report['partial_progress']
    description['successor_progress'] = progress
    source = progress['last_source_read']
    if 'gx_read_source' not in done:
        return call('gx_read_source', {key:source[key] for key in ('source_ref','segment_id')})
    output_ref = progress['completed_output']['artifact_ref']
    if output_ref not in reads:
        return call('gx_read_artifact', {'ref':output_ref,'operation_key':'read-completed-grid'})
    score, = reads[output_ref]['observations']
    description['reused_score'] = score
    return call('gx_submit_module_report', {'operation_key':'complete-calibration', 'status':'COMPLETE',
        'findings':[{'text':reply(done['gx_read_source'])['text'], 'source_refs':[note]},
                    {'text':'The saved grid output contains the score for the requested calibration point.', 'source_refs':[output_ref]}],
        'artifact_refs':[], 'gaps':[], 'next_steps':[]})


class PartialHandoff(unittest.TestCase):
    def test_originals_and_finished_job_reach_the_lead_and_a_bounded_successor(self):
        if target := os.environ.get('GX_PARTIAL_WORK'):
            work = Path(target).resolve()
            work.mkdir(exist_ok=False)
        else:
            work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        state = work / 'state'
        peer = self.enterContext(local_responses.responses(respond))
        binary = os.environ.get('GX_P0_CODEX') or shutil.which('codex')
        env = local_responses.environment(work, peer, binary)
        grid, note = work/'grid.json', work/'manual.txt'
        grid.write_text(json.dumps({'synthetic':True,'fixture_version':'1','method_id':'fixture-grid','method_version':'1',
                                    'candidates':[{'candidate_id':'two','x':2}]}))
        note.write_text('Gauge instructions.\n\nThe archived gauge uses a two-unit calibration step.\n')
        config = work/'config.json'
        config.write_text(json.dumps({'research_effort':'medium', 'research_modules':['ad_hoc@1'],
            'capabilities':['fixture-grid@1'], 'input_files':[{'role':'literature','path':str(note)},
                                                           {'role':'material','path':str(grid)}]}))
        cli = [sys.executable, '-B', str(ROOT/'bin/gx-p0'), 'research', '--state', str(state)]
        opened = subprocess.run([*cli, '--goal', 'Review the bench gauge calibration note and score its grid.',
            '--run-key','gauge-seat','--goal-config',str(config),'--timeout','0.000001'],env=env,capture_output=True,text=True,timeout=25)
        self.assertEqual(opened.returncode,75,opened.stderr)
        rid = json.loads(opened.stdout)['run_id']
        note.unlink()
        grid.unlink()
        command = [*cli, '--run-id', rid, '--timeout', '60']
        result = subprocess.run(command,env=env,capture_output=True,text=True,timeout=75)
        if dest := os.environ.get('GX_PARTIAL_TRACE'):
            Path(dest).write_text(json.dumps({'peer':peer.rows, 'returncode':result.returncode, 'stderr':result.stderr[-500:],
                'stdout':result.stdout[-750:]},indent=2)+'\n')
        self.assertFalse([row for row in peer.rows if 'error' in row], peer.rows)
        with closing(sqlite3.connect((state/'gx.db').as_uri()+'?mode=ro',uri=True)) as db:
            db.row_factory = sqlite3.Row
            receipts = [json.loads(row[0]) for row in db.execute('SELECT receipt_json FROM v62_module_reports ORDER BY rowid')]
            self.assertTrue(receipts, str(peer.rows)[-1500:] + result.stdout[-500:])
            bundle = ArtifactService(db).read_json(receipts[0]['report_ref'])
            self.assertEqual((bundle['status'],bundle['author']['kind'],bundle['findings']),('PARTIAL','GX',[]))
            self.assertIn('partial_handoff',bundle, 'The exhausted handback lost the registered source locator and work still due')
            general = bundle['partial_handoff']
            self.assertEqual(set(general), {'budget','reason'})
            handoff = next(r['lead_partial'] for r in peer.rows if 'lead_partial' in r)
            self.assertEqual(handoff['last_source_read']['segment_id'],'p2')
            self.assertIn(handoff['last_source_read']['source_ref'], receipts[0]['source_refs'])
            self.assertIn('api_calls',handoff['reason'])
            self.assertGreater(handoff['budget']['charged']['tokens'],0)
            self.assertEqual(handoff['budget']['charged']['api_calls'],1)
            self.assertTrue(bundle['next_steps'])
            self.assertNotIn(DELIVERY, json.dumps(bundle))
            self.assertEqual(handoff['shared_hint']['topic'], 'gauge')
            self.assertEqual(len(receipts),2,peer.rows)
            self.assertEqual(receipts[1]['status'],'COMPLETE')
            successor = ArtifactService(db).read_json(receipts[1]['report_ref'])
            self.assertEqual(successor['researcher_statement']['findings'][0]['source_refs'], [handoff['last_source_read']['source_ref']])
            self.assertEqual(successor['researcher_statement']['findings'][1]['source_refs'], [handoff['completed_output']['artifact_ref']])
            reused = next(r['reused_score'] for r in peer.rows if 'reused_score' in r)
            self.assertEqual(reused, {'candidate_id':'two','x':2,'score':0})
            locators = db.execute('SELECT receipt_id,text_sha256 FROM source_reads WHERE segment_id=?',('p2',)).fetchall()
            self.assertEqual(len({row['receipt_id'] for row in locators}), 2)
            self.assertEqual(len({row['text_sha256'] for row in locators}), 1)
            delivered = next(r['lead_partial'] for r in peer.rows if 'lead_partial' in r)
            self.assertEqual(delivered['expected_delivery'],DELIVERY)
            granted = next(r['successor_progress'] for r in peer.rows if 'successor_progress' in r)
            self.assertEqual(granted['last_source_read'],handoff['last_source_read'])
            self.assertEqual(granted['completed_output'],handoff['completed_output'])
            self.assertNotIn('shared_hint', granted)
            jobs = [dict(r) for r in db.execute('SELECT job_id,status FROM jobs')]
            self.assertEqual(jobs,[{'job_id':handoff['completed_output']['job_id'],'status':'SUCCEEDED'}])
            self.assertEqual(result.returncode,0,result.stderr + result.stdout[-350:])
            before = [dict(report) for report in receipts]
            n = len(peer.rows)
            reopen = subprocess.run(command,env=env,capture_output=True,text=True,timeout=12)
            self.assertEqual(reopen.returncode,0,reopen.stderr)
            self.assertEqual(len(peer.rows),n)
            self.assertEqual([json.loads(row[0]) for row in db.execute('SELECT receipt_json FROM v62_module_reports ORDER BY rowid')],before)
            self.assertEqual(db.execute('SELECT count(*) FROM jobs').fetchone()[0],1)
            if dest := os.environ.get('GX_PARTIAL_RECEIPT'):
                Path(dest).write_text(json.dumps({'run':rid,'reports':receipts,'handoff':general,'lead':delivered,'successor_progress':granted,
                    'jobs':jobs,'cold_added':{'jobs':0,'requests':0},'transport':'official App Server, localhost scripted Responses'},indent=2)+'\n')

    def test_researcher_authored_partial_preserves_its_own_findings_gaps_and_next_steps(self):
        from acceptance.harness_refactor.closing.test_closeout import Study
        with tempfile.TemporaryDirectory() as folder:
            work = Path(folder)
            manual = work/'manual.txt'
            manual.write_text('The gauge is calibrated daily.\n')
            with Study(work/'run', spec_updates={'research_modules':['ad_hoc@1'], 'capabilities':[],
                        'input_files':[{'role':'literature','path':str(manual)}]}) as s:
                opening = s.open_args('calibration', inputs=s.materials, caps=[])
                opening.update(module_id='ad_hoc', focus='Check the gauge manual.', expected_delivery=DELIVERY)
                seat = s.call(s.lead, 'gx_open_module', opening, 'open')
                worker = s.next_actor(seat['scope'])
                note = s.materials[0]
                read = s.call(worker, 'gx_read_source', {'source_ref':note, 'segment_id':'p1'}, 'read')
                report = {'operation_key':'signed-partial', 'status':'PARTIAL', 'artifact_refs':[],
                          'findings':[{'text':read['text'],'source_refs':[note]}],
                          'gaps':['The calibration measurements were unavailable.'],
                          'next_steps':['Find the operating log for this gauge.']}
                saved = s.call(worker, 'gx_submit_module_report', report, 'publish')
                body = ArtifactService(s.conn).read_json(saved['report_ref'])
                self.assertEqual((body['status'], body['author']['kind']), ('PARTIAL', 'MODULE'))
                self.assertNotIn('partial_handoff', body)
                for key in ('findings','gaps','next_steps'):
                    self.assertEqual(body['researcher_statement'][key], report[key])
                self.assertEqual(len(s.rows('SELECT 1 FROM v62_modules')), 1)
                self.assertEqual(s.rows('SELECT 1 FROM jobs'), [])

    def test_branch_private_read_and_hint_stay_out_of_an_exhausted_report(self):
        from acceptance.harness_refactor.closing.test_closeout import Study
        from acceptance.harness_refactor.late_material.test_directed_delivery import route
        from gx_core.p0 import metering, v62_modules
        from gx_core.persistence import store
        with tempfile.TemporaryDirectory() as folder:
            work = Path(folder)
            manual = work/'manual.txt'
            manual.write_text('Ordinary station manual.\n')
            with Study(work/'run', spec_updates={'research_modules':['ad_hoc@1'], 'capabilities':[],
                        'input_files':[{'role':'literature','path':str(manual)}]}) as s:
                opening = s.open_args('limited', inputs=s.materials, caps=[], limits={'api_calls':1})
                opening.update(module_id='ad_hoc', focus='Check authorized notes.', expected_delivery='Report available gauge evidence.')
                seat = s.call(s.lead,'gx_open_module',opening,'open')
                private, _ = route(s,seat['scope'],'sealed',{'name':'sealed.txt', 'text':'Station-specific confidential offset.'})
                v62_modules.advance(s.conn,s.run_id)
                worker = s.next_actor(seat['scope'])
                read = s.call(worker,'gx_read_source',{'source_ref':private,'segment_id':'p1'},'read-private')
                sent = s.call(worker,'gx_send_research_hint', {'action':'publish','topic':'sealed-calibration',
                    'source_refs':[private], 'question':'Check the confidential station offset.', 'operation_key':'sealed-topic'},'hint-private')
                turn, = s.rows('SELECT reservation_ref FROM p0_root_deliveries WHERE thread_id=? AND turn_id=?',worker.thread,worker.turn)
                s.roots.delivery.observe('turn/completed',{'threadId':worker.thread,'turn':{'id':worker.turn,'status':'completed'}})
                with store.transaction(s.conn):
                    metering.confirm(s.conn,turn['reservation_ref'],8)
                v62_modules.advance(s.conn,s.run_id)
                published, = s.rows('SELECT report_ref FROM v62_module_reports')
                report = ArtifactService(s.conn).read_json(published['report_ref'])
                self.assertEqual(report['findings'],[])
                self.assertEqual(report['status'],'PARTIAL')
                for value in (private,read['receipt_id'],'sealed-calibration',sent['hint_id']):
                    self.assertNotIn(value,json.dumps(report))
                self.assertNotIn('last_source_read',report['partial_handoff'])
                self.assertNotIn('shared_hint',report['partial_handoff'])

    def test_report_only_role_receives_no_source_locator_or_topic(self):
        from acceptance.harness_refactor.modules.research_study import ResearchStudy
        from acceptance.v62a.interleavings_fixture import draft
        from gx_core.errors import ScopeDenied
        from gx_core.p0 import metering, v62_modules
        from gx_core.persistence import store
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        manual = work / "aperture.txt"
        manual.write_text("The sealed test instrument reads 63.8 units.\n")
        spec = {"research_effort": "deep", "research_modules":["ad_hoc@1", "hypothesis_space@1"], "capabilities":[],
                "input_files":[{"role":"literature","path":str(manual)}]}
        with ResearchStudy(work / "study", spec_updates=spec) as s:
            raw_ref = s.materials[0]
            def open_seat(slot, name, focus, refs, lim):
                args = s.open_args(slot, inputs=refs, caps=[], limits=lim)
                args.update(module_id=name, focus=focus, expected_delivery="Review the station evidence.")
                member = s.call(s.lead,"gx_open_module",args,"open-"+slot)
                return member, s.next_actor(member["scope"])
            member, author = open_seat("read","ad_hoc","Review the gauge", [raw_ref], {"api_calls":1})
            read = s.call(author,"gx_read_source",{"source_ref":raw_ref,"segment_id":"p1"},"read")
            canary = "Station reading 63.8 units"
            sent = s.call(author,"gx_send_research_hint",{"action":"publish","topic":canary,
                "question":"Does that meter confirm 63.8?", "source_refs":[raw_ref],"operation_key":"post"},"post")
            s.call(s.lead,"gx_decide_revision",{"decision":draft()},"wait")
            s.call(author,"gx_decide_revision",{"decision":draft()},"next")
            hold = s.rows("SELECT reservation_ref FROM p0_root_deliveries WHERE thread_id=? AND turn_id=?",author.thread,author.turn)[0]["reservation_ref"]
            s.roots.delivery.observe("turn/completed",{"threadId":author.thread,"turn":{"id":author.turn,"status":"completed"}})
            with store.transaction(s.conn):
                metering.confirm(s.conn,hold,10)
            v62_modules.advance(s.conn,s.run_id)
            receipt, = s.rows("SELECT report_ref FROM v62_module_reports WHERE module_instance_id=?",member["module_instance_id"])
            ref = receipt["report_ref"]
            s.next_actor("run")
            nxt, reader = open_seat("decide","hypothesis_space","hypothesis",[ref],{"worker_tasks":2,"api_calls":2})
            refs = nxt["effective_grant"]["input_refs"]
            ctx = s.call(reader,"gx_task_context",{},"ctx")
            assert canary not in json.dumps(ctx)
            blocked = {}
            for name, tool, body in (("raw","gx_read_artifact",{"ref":raw_ref}),("history","gx_send_research_hint",
                {"action":"history","topic":canary,"parent_hint_ids":[sent["hint_id"]],"operation_key":"guess"})):
                try:
                    s.call(reader, tool, body,"probe-"+name)
                except ScopeDenied as e:
                    blocked[name] = e.code
                else:
                    raise AssertionError((tool,body))
            bundle = s.call(reader,"gx_read_artifact",{"ref":ref},"report")

            self.assertEqual(refs, [ref])
            self.assertEqual(blocked, {'raw':'SCOPE_DENIED','history':'SCOPE_DENIED'})
            for section in (bundle, ctx):
                for restricted in (canary, sent['hint_id'], read['receipt_id'], read['text']):
                    self.assertNotIn(restricted, json.dumps(section))
            self.assertNotIn('partial_progress', next(item for item in ctx['materials'] if item['artifact_ref'] == ref))
