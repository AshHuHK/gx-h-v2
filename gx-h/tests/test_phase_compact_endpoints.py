"""Optional lossless endpoint pages and signed tool deliveries, with the legacy view unchanged."""
import json
import unittest
from copy import deepcopy
from unittest.mock import patch

from gx_core.domain import ids
from gx_core.errors import GxError, SchemaInvalid
from gx_core.p0 import v623_endpoints as ep


SOURCE = 'gxa_' + 'a' * 64


def reading(i):
    return dict(schema='gx.verified_metric/1', metric_ref='metric_' + f'{i:012x}' + 'b' * 52,
                metric_id='error', raw_value='0.0999', display='0.10', unit='ppm')


def read(metrics, start=0, **kwargs):
    with patch.object(ep, 'registered', return_value=metrics):
        return ep.page(None, 'run', SOURCE, start, **kwargs)


def compact(metrics, start=0):
    return read(metrics, start, view='compact')


class TestCompactPages(unittest.TestCase):
    def test_default_legacy_bytes(self):
        metrics = [reading(i) for i in range(7)]
        self.assertEqual([ids.sha256_of_obj(read(metrics, i)) for i in (0, 3, 6, 7)], [
            '253dace4d0cdea648659fdf114d50c7e2d3e477fd6e9afa30036a935aaefb570',
            '4d6238cf5719419ee1582a60ed84b67d844b14b0e5689da7a51c5c0ef0725f15',
            'e223ddf426ab61274c4f72755e7d99cce43eac7828de8e5865f79ffe90076448',
            'e532c8e5ee064f22889a8155cd28d2696a79ff0e7c8c9281e5c77ee13497c106'])

    def test_lossless_same_names_type_sensitive_common_and_rounded_display(self):
        metrics = [dict(reading(i), scope={'sample': '海风'}, conditions={'season': '春'},
                        condition_source_pointer='/season', mixed=value, shared_null=None)
                   for i, value in enumerate([0, False, 0.0, None, 1])]
        metrics[1]['nullable'] = None
        before = ids.canonical_json(metrics)
        page = json.loads(ids.canonical_json(compact(metrics)))
        self.assertEqual(page['schema'], ep.COMPACT_PAGE)
        self.assertNotIn('verified_metrics', page)
        self.assertEqual(len(page['endpoint_rows']), 5)
        self.assertEqual(page['endpoint_rows'], ep.compact_rows(metrics, source_ref=SOURCE))
        self.assertEqual(page['endpoint_rows'][0]['value'], '0.10')
        self.assertEqual(page['metric_common']['raw_value'], '0.0999')
        self.assertIsNone(page['metric_common']['shared_null'])
        self.assertNotIn('mixed', page['metric_common'])
        self.assertNotIn('nullable', page['metric_common'])
        self.assertEqual(ids.canonical_json(ep.restore_metrics(page)), before)
        self.assertEqual(ids.canonical_json(metrics), before)
        self.assertIsNone(page['next_endpoint_offset'])

    def test_declining_common_rollback_gap_and_source_wide_aliases(self):
        metrics = [dict(reading(i), scope={'sample': label}, extra='風' * 600)
                   for i, label in enumerate(['A', 'A', 'Z', 'B'])]
        metrics[2]['extra'] = '風' * 2000
        metrics[3]['metric_ref'] = metrics[0]['metric_ref'][:19] + 'c' * 52
        expected = ep.compact_rows(metrics, source_ref=SOURCE)
        first = compact(metrics)
        self.assertEqual(first['endpoint_rows'], expected[:2])
        self.assertEqual(first['next_endpoint_offset'], 2)
        self.assertEqual(ep.restore_metrics(first), metrics[:2])
        gap = compact(metrics, 2)
        self.assertEqual((gap['schema'], gap['delivered'], gap['reason']),
                         (ep.COMPACT_GAP, False, 'endpoint_too_large'))
        self.assertEqual((gap['endpoint_offset'], gap['next_endpoint_offset']), (2, 3))
        self.assertFalse({'endpoint_rows', 'verified_metrics', 'metric_common', 'metric_parts'} & set(gap))
        self.assertIsNone(compact(metrics[:3], 2)['next_endpoint_offset'])
        last = compact(metrics, 3)
        self.assertEqual(last['endpoint_rows'], expected[3:])
        self.assertEqual(len(last['endpoint_rows'][0]['key']), 13)
        self.assertEqual(ep.restore_metrics(last), metrics[3:])
        self.assertIsNone(last['next_endpoint_offset'])
        for entry in (first, gap, last):
            self.assertLessEqual(ep.size(entry), 4096)

    def test_exact_utf8_size_one_extra_byte_never_drops_detail(self):
        metric = dict(reading(0), scope={'sample': '雨' * 200}, pad='')
        margin = 4096 - ep.size(compact([metric]))
        metric['pad'] = 'x' * margin
        page = compact([metric])
        self.assertEqual(ep.size(page), 4096)
        self.assertEqual(ep.restore_metrics(page), [metric])
        metric['pad'] += 'y'
        gap = compact([metric])
        self.assertEqual(gap['schema'], ep.COMPACT_GAP)
        self.assertNotIn('endpoint_rows', gap)
        self.assertIsNone(gap['next_endpoint_offset'])

    def test_empty_invalid_start_and_malformed_parts(self):
        self.assertEqual(ep.restore_metrics(compact([])), [])
        self.assertEqual(ep.restore_metrics(compact([reading(0)], 1)), [])
        for start in (-1, False, 1.0, 2):
            with self.assertRaises(SchemaInvalid):
                compact([reading(0)], start)
        with self.assertRaises(SchemaInvalid):
            read([], view='other')
        first = compact([reading(0), reading(1)])
        for change in (lambda p: p['metric_parts'][0].update(unit='ppm'),
                       lambda p: p['metric_parts'].pop(),
                       lambda p: p['metric_parts'].reverse(),
                       lambda p: p['metric_common'].pop('raw_value'),
                       lambda p: p['endpoint_rows'][0].update(cite='another#key'),
                       lambda p: p['endpoint_rows'][0].update(value='0.0999')):
            malformed = deepcopy(first)
            change(malformed)
            with self.assertRaises(SchemaInvalid):
                ep.restore_metrics(malformed)


class TestCompactDelivery(unittest.TestCase):
    def setUp(self):
        from acceptance.v623 import test_close_metrics
        self.fixture = test_close_metrics.EndpointClose()
        self.addCleanup(self.fixture.doCleanups)

    def check_tool(self, study, actor):
        binding = study.roots._binding(actor.thread)
        spec, = [s for s in study.roots._tools_for(binding) if s['name'] == 'gx_read_artifact']
        self.assertEqual(spec['inputSchema']['required'], ['ref'])
        self.assertEqual(spec['inputSchema']['properties']['endpoint_view']['enum'], ['compact'])
        self.assertIn('metric_common', spec['description'])
        return binding

    @staticmethod
    def receipts(study, actor, call):
        return study.conn.execute("""SELECT event_id,payload_json FROM events WHERE run_id=? AND actor=?
            AND kind='v623.endpoints.received' AND json_extract(payload_json,'$.receipt')=?""",
            (study.run_id, actor.thread, call)).fetchall()

    @staticmethod
    def confirm(study, actor, call, args, page, **changes):
        item = dict(type='dynamicToolCall', tool='gx_read_artifact', id=call, arguments=args,
                    status='completed', success=True,
                    contentItems=[dict(type='inputText', text=ids.canonical_json(page))])
        item.update(changes)
        study.roots.delivery.observe('item/completed', dict(threadId=actor.thread, turnId=actor.turn, item=item))
        return item

    def test_module_reuse_gap_and_malformed_response_do_not_grant_measurements(self):
        _, (s, _, _, _, ref, actor) = self.fixture.measured()
        self.addCleanup(s.__exit__, None, None, None)
        binding = self.check_tool(s, actor)
        args = dict(ref=ref, endpoint_offset=0, endpoint_view='compact')
        for i, bad in enumerate([{**args, 'offset': 0}, dict(ref=ref, endpoint_view='compact'),
                                 {**args, 'endpoint_view': None}, {**args, 'endpoint_view': 'typo'},
                                 {**args, 'endpoint_offset': False}, {**args, 'ref': SOURCE}]):
            with self.assertRaises(GxError):
                s.call(actor, 'gx_read_artifact', bad, f'invalid-{i}')
        with self.assertRaises(GxError):
            s.roots._read_artifact(binding, args, actor_kind='native_subagent')
        metrics = ep.registered(s.conn, s.run_id, ref)
        wide = dict(metrics[0], pad='雨' * 2000)
        with patch.object(ep, 'registered', return_value=[wide]):
            gap_args = dict(args, operation_key='gap')
            gap = s.call(actor, 'gx_read_artifact', gap_args, 'gap')
        self.assertEqual(gap['schema'], ep.COMPACT_GAP)
        self.confirm(s, actor, 'gap', gap_args, gap)
        self.assertFalse(self.receipts(s, actor, 'gap'))

        # Even a malformed host response, echoed exactly by the native reader, must not sign just its row.
        page = ep.page(s.conn, s.run_id, ref, 0, view='compact')
        bad_pages = [deepcopy(page) for _ in range(4)]
        bad_pages[0]['metric_parts'][0].update(unit=metrics[0]['unit'])
        bad_pages[1].pop('metric_parts')
        bad_pages[2]['endpoint_rows'][0]['cite'] = 'wrong#source'
        bad_pages[3]['metric_common']['pad'] = 'x' * (4097 - ep.size(page))
        for i, bad in enumerate(bad_pages):
            key = f'bad-{i}'
            req = dict(args, operation_key=key)
            with patch.object(ep, 'page', return_value=bad):
                result = s.call(actor, 'gx_read_artifact', req, key)
            self.confirm(s, actor, key, req, result)
            self.assertFalse(self.receipts(s, actor, key))
        req = dict(args, operation_key='repeat')
        lost = s.call(actor, 'gx_read_artifact', req, 'lost')
        cached = s.call(actor, 'gx_read_artifact', req, 'retried')
        self.assertEqual(lost, cached)
        with self.assertRaises(GxError):
            s.call(actor, 'gx_read_artifact', dict(ref=ref, endpoint_offset=0, operation_key='repeat'), 'changed')
        self.confirm(s, actor, 'retried', req, cached)
        self.assertFalse(self.receipts(s, actor, 'lost'))
        self.assertEqual(len(self.receipts(s, actor, 'retried')), 1)
        self.assertEqual(ep.restore_metrics(cached), metrics)

    def test_lead_exact_acknowledgement_frozen_scope_restart_and_formal_close(self):
        from acceptance.v622.test_close import CloseStudy, close_decision
        from gx_core.p0 import v623_exposure, v6_native

        directory, s, _, lead, _, ref, report = self.fixture.measured_multiple()
        binding = self.check_tool(s, lead)
        metrics = report['verified_metrics']
        rows = ep.compact_rows(metrics, source_ref=ref)
        decision = close_decision([ref])
        decision['metric_refs'] = [rows[-1]['cite']]
        pending, offset, decoded = [], 0, []
        while offset is not None:
            self.assertLess(len(pending), len(metrics))
            args = dict(ref=ref, endpoint_offset=offset, endpoint_view='compact')
            call = f'page-{offset}'
            page = s.call(lead, 'gx_read_artifact', args, call)
            self.assertEqual(page['schema'], ep.COMPACT_PAGE)
            self.assertLessEqual(ep.size(page), 4096)
            decoded.extend(ep.restore_metrics(page))
            pending.append((call, args, page))
            offset = page['next_endpoint_offset']
        self.assertEqual(ids.canonical_json(decoded), ids.canonical_json(metrics))
        self.assertIn(lead.turn, v623_exposure.pending_reads(s.conn, s.run_id, lead.thread))
        with self.assertRaises(GxError):
            s.call(lead, v6_native.DECIDE, {'decision': decision}, 'cannot-use-lost-reply')
        for call, args, page in pending:
            item = self.confirm(s, lead, call, args, page, success=False)
            item['success'] = True
            self.confirm(s, lead, call, args, page, arguments=dict(args, endpoint_offset=-1))
            self.confirm(s, lead, call, args, page, arguments=dict(args, endpoint_offset=float(args['endpoint_offset'])))
            self.confirm(s, lead, call, args, page, contentItems=[
                dict(type='inputText', text=ids.canonical_json(page) + ' ')])
            v623_exposure.read_completed(s.conn, binding, lead.turn, item, pool_id='other-pool')
            v623_exposure.read_completed(s.conn, binding, lead.turn, item, thread_id='other-reader')
            self.assertFalse(self.receipts(s, lead, call))
            self.confirm(s, lead, call, args, page)
            self.confirm(s, lead, call, args, page)
            receipt, = self.receipts(s, lead, call)
            proofs = json.loads(receipt['payload_json'])['endpoints']
            self.assertEqual([p['row'] for p in proofs if 'row' in p], page['endpoint_rows'])
            self.assertEqual([p['metric_ref'] for p in proofs if 'metric_ref' in p],
                             [m['metric_ref'] for m in ep.restore_metrics(page)])
        self.assertNotIn(lead.turn, v623_exposure.pending_reads(s.conn, s.run_id, lead.thread))
        for key in ('task_id', 'lease_id', 'thread_id', 'turn_id'):
            actor = dict(task_id=lead.task_id, lease_id=lead.lease_id, thread_id=lead.thread, turn_id=lead.turn)
            actor[key] = 'unrelated'
            self.assertFalse(v623_exposure.received(s.conn, run_id=s.run_id, **actor))
        s.__exit__(None, None, None)
        with CloseStudy(directory / 'run', reopen=True) as resumed:
            recovered = resumed.next_actor('run')
            self.assertEqual((recovered.thread, recovered.turn), (lead.thread, lead.turn))
            body = {'decision': decision}
            result = resumed.call(recovered, v6_native.DECIDE, body, 'compact-close')
            self.assertEqual(resumed.call(recovered, v6_native.DECIDE, body, 'compact-close'), result)
            context = result['close_context']
            formal, = context['formal_readings']
            self.assertEqual(context['used_metric_refs'], [metrics[-1]['metric_ref']])
            self.assertEqual(formal['cite'], rows[-1]['cite'])
            self.assertEqual(formal['delivery_event_id'], receipt['event_id'])
            self.assertEqual(formal['unit'], metrics[-1]['unit'])
