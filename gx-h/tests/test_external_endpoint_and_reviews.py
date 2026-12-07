"""Bound external endpoints and delivered literature judgments retain their event-time basis."""
import json
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from acceptance.v622.test_close import close_decision
from acceptance.v621 import test_claim_publication as published
from acceptance.v623 import test_chronology as timeline, test_chronology_supplied as supply
from gx_core.p0 import research_report, v6_decisions, v6_goal, v6_jobs, v62_outputs, v62_sources
from gx_core.p0 import enzyme_report_projection, v623_chronology, v623_endpoint_use
from gx_core.p0 import conversation_science
from gx_core.persistence import store
from tests import test_v62_outputs as series, test_v6_named_ports as ports
from tests.test_endpoints_enzyme_and_sources import withdraw
from tests.test_enzyme_pipeline_v3 import lead, native_state
from tests import test_science_first_endpoint_sources as previous
from tests.test_v62_modules_publication import draft
from tests.test_v6_decisions import branch, bind_native_fixture, draft as revision


class ExternalReading(unittest.TestCase):
    def test_registered_external_id_resolves_to_the_delivered_reading_at_its_cursor(self):
        supply.SuppliedAvailability.setUp(self)
        f = self.f
        ref = timeline.observe(f, "measurement", published.SCOPE, supply.READING)
        actor, _, _ = f.delivered_claim()
        conn, run = f.gx.conn, f.gx.run_id
        with store.transaction(conn):
            f.gx.roots.delivery._ack(actor.turn, actor.turn)
        event, encoded = conn.execute("""SELECT e.event_id,json_extract(i.value,'$.external_endpoint')
            FROM events e JOIN json_each(e.payload_json,'$.endpoints') i
            WHERE e.run_id=? AND e.kind='v623.endpoints.received' AND json_extract(i.value,'$.source_ref')=?
            AND json_type(i.value,'$.external_endpoint')='object' ORDER BY event_id LIMIT 1""", (run, ref)).fetchone()
        reading = json.loads(encoded)
        pin = {"artifact_ref":ref, "sha256":reading["sha256"]}
        activity = v62_outputs.classify(conn, run, ref, through_event=event)
        query = v62_sources.EvidenceQuery.current(conn, run, "LEAD")
        self.assertEqual(query.endpoint_reading(ref, reading["metric_ref"], event), reading)
        def resolve(locators, at):
            return v623_chronology.bound_external_readings(conn, run, pin, locators, activity, at)
        self.assertEqual(resolve([reading["metric_ref"]], event - 1), [])
        self.assertEqual(resolve([reading["observable"], reading["metric_ref"]], event), [reading])
        self.assertEqual(resolve(["/some_other_endpoint", reading["metric_ref"]], event), [])

    def test_original_csv_cell_is_observed_and_doubled_value_remains_derived(self):
        self.exercise_original(scale=None, csv_original=True)

    def test_original_without_declared_scale_keeps_its_observed_status(self):
        self.exercise_original(scale=None)

    def test_current_report_excludes_damaged_original_preserves_independent_work(self):
        self.exercise_original(scale="1", damage="after")

    def test_run_closes_with_damaged_operand_and_independent_results(self):
        self.exercise_original(scale="1", damage="before")

    def test_primary_endpoint_and_derived_value_in_closed_report(self):
        self.exercise_original(scale="1")

    def exercise_original(self, *, scale, damage=False, csv_original=False):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(native_state(folder))
        db = self.enterContext(closing(store.open_store(folder / "gx.db")))
        package = shutil.copytree(series.FIXTURE, folder / "relay")
        metadata = json.loads((package / "gx_plugin.json").read_bytes())
        metadata["extensions"].append({"id": "dependencies", "contract": "goal_method", "version": "1.0"})
        (package / "gx_plugin.json").write_text(json.dumps(metadata))
        contract = {"version": "sensor/1", "claim_dependencies": {"mean.json": {
            "reading": {"metrics": ["quoted", "twice"], "required_roles": ["readings"],
                        "input_endpoints": {"readings": "/count"}}}}}
        (package / "plugin.py").write_text("def contract(capability):\n    return " + repr(contract)
            + '\ndef register(ctx):\n    ctx.capabilities.add_manifest("series.json")\n'
              '    ctx.goal_methods.register("instrument-series@1", science_contract=contract)\n')
        manifest = json.loads((package / "series.json").read_bytes())
        manifest["manifest"]["outputs"] = [{
            "name": "mean.json", "kind": "file:series_statistic", "required": True, "nature": "analysis",
            "source_roles": ["readings"], "metric_specs": {
                k: {"reader": "json/1", "op": "decimal/1", "unit": "1", "places": 0, "pointer": f"/{k}/value"}
                for k in ("quoted", "twice")}}]
        (package / "series.json").write_text(json.dumps(manifest))
        expression = ("int(next(csv.DictReader(io.StringIO(src.read_text())))['count'])" if csv_original else
                      "json.loads(src.read_bytes())['count']")
        (package / "measure.py").write_text(
            "import csv, io, json, sys\nfrom pathlib import Path\nsrc, out = map(Path, sys.argv[1:])\n"
            f"n = {expression}\n"
            "quote = dict(value=n, source_type='experimental_measurement', source_endpoint='/count')\n"
            "twice = dict(value=n*2, operands=dict(multiplicand=n, factor=2))\n"
            "(out/'mean.json').write_text(json.dumps(dict(quoted=quote, twice=twice)))\n")
        self.enterContext(patch.object(series, "FIXTURE", package))
        (folder / "release").mkdir()
        (folder / "release/contracts").symlink_to(Path(series.__file__).resolve().parents[1] / "contracts")
        sensor = {"schema": "instrument/1", "count": 4, **({"unit":scale} if scale else {})}
        other = folder / "independent.json"
        other.write_text(json.dumps(dict(sensor, count=7)))
        files = [{"role":"independent", "path":str(other)}] if damage else []
        if csv_original:
            original = folder / "sensor.csv"
            original.write_text("count,other\n4,9\n")
            files.append({"role":"instrument", "path":str(original), "media_type":"text/csv; header=present"})
        from gx_core.p0 import harness_policy
        run, raw = series.start_series_goal(self, db, folder, readings=sensor, extra_files=files,
            extra_spec={"harness_policy":harness_policy.VERSION} if damage else {})
        if csv_original:
            inputs, = db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run,)).fetchone()
            raw = next(item["artifact_ref"] for item in json.loads(inputs)["files"] if item["role"] == "instrument")
        self.run = run
        before = v62_sources.head_seq(db)
        metadata = folder / "acquisition.json"
        metadata.write_text(json.dumps(series.acquired("sample")))
        digest, = db.execute("SELECT sha256 FROM artifacts WHERE artifact_ref=?", (raw,)).fetchone()
        v62_outputs.ingest_measurement(db, run, source="external", scope="run", path=None, metadata_path=metadata,
                                      actor="operator", artifact_ref=raw, expected_sha256=digest)
        self.assertEqual(v62_outputs.classify(db, run, raw)["nature"], "observed")
        node = {"op": "add_node", "node": "local:a", "branch": "local:b", "capability": series.METHOD,
                "inputs": [raw], "parameters": {}, "depends_on": [], "question": "Quote and double the count."}
        study = {**branch("b"), "budget_limits": {"cpu_seconds": 100, "job_submissions": 1}}
        ops = [study, node]
        if damage:
            metadata.write_text(json.dumps(series.acquired("independent")))
            other_ref, other_sha = db.execute("SELECT artifact_ref,sha256 FROM artifacts WHERE run_id=? "
                "AND rel_path LIKE '%independent.json'", (run,)).fetchone()
            recorded = v62_outputs.ingest_measurement(db, run, source="independent", scope="run", path=None,
                artifact_ref=other_ref, expected_sha256=other_sha, metadata_path=metadata, actor="operator")
            ops.extend((dict(study, branch="local:y"),
                        dict(node, node="local:z", branch="local:y", inputs=[recorded["artifact_ref"]])))
        aliases = v6_decisions.adopt(db, **bind_native_fixture(db, run, folder), decision=revision(*ops))["aliases"]
        nodes = [aliases[n] for n in ("local:a", "local:z") if n in aliases]
        jobs = ports.NamedOutputs.settle(self, nodes, db)
        self.assertTrue(all(job["status"] == "SUCCEEDED" for job in jobs.values()))
        job = jobs[nodes[0]]
        independent = None
        if damage:
            independent, = db.execute("SELECT artifact_ref FROM artifacts WHERE job_id=? AND kind='series_statistic'",
                                     (jobs[nodes[1]]["job_id"],)).fetchone()
        ref, = db.execute("SELECT artifact_ref FROM artifacts WHERE job_id=? AND kind='series_statistic'",
                          (job["job_id"],)).fetchone()
        v6_goal.ensure_task(db,run)
        call = lead(db,run,folder)
        rows = call("gx_read_artifact", {"ref": ref, "endpoint_offset": 0})["endpoint_rows"]
        close = close_decision([ref])
        close["metric_refs"] = [f"{ref}#{r['key']}" for r in rows]
        if independent:
            more = call("gx_read_artifact", {"ref":independent, "endpoint_offset":0})
            close=close_decision([ref, independent])
            close["metric_refs"] = ([f"{ref}#{r['key']}" for r in rows] +
                                    [f"{independent}#{r['key']}" for r in more["endpoint_rows"]])
        def damage_original():
            from gx_core.artifacts import ArtifactService
            assets = ArtifactService(db)
            info = assets.describe(raw)
            path = assets.resolve_path(info["namespace"], info["rel_path"])
            path.write_bytes(path.read_bytes().replace(b"4", b"9"))
        if damage == "before":
            damage_original()
        if damage:
            from gx_core.artifacts import ArtifactService
            from gx_core.p0.v62_sources import permits_evidence_io
            actual_read = ArtifactService.read_bytes
            def observe_io(assets, ref_id, **options):
                if ref_id in (raw, other_ref):
                    self.assertTrue(permits_evidence_io(db), "bound original reopened under a write lock")
                return actual_read(assets, ref_id, **options)
            self.enterContext(patch.object(ArtifactService, "read_bytes", observe_io))
            actual_verify = ArtifactService.verify
            def observe_digest(assets, ref_id):
                if ref_id in (raw, other_ref):
                    self.assertTrue(permits_evidence_io(db), "bound digest verified under a write lock")
                return actual_verify(assets, ref_id)
            self.enterContext(patch.object(ArtifactService, "verify", observe_digest))
            args = {"conclusion": "Report the delivered counts and keep the raw values auditable.",
                    "unresolved": ["Check the disputed original."], "evidence_refs": [ref, independent],
                    "metric_refs": close["metric_refs"]}
            if damage == "before":
                append = store.append_event
                def fail_write(*args, **kwargs):
                    if kwargs.get("kind") == "v6.run.close_requested":
                        raise sqlite3.OperationalError("injected close write failure")
                    return append(*args, **kwargs)
                with patch.object(store, "append_event", fail_write):
                    with self.assertRaisesRegex(sqlite3.OperationalError, "injected close write failure"):
                        call("gx_close_run", args)
                self.assertEqual(db.execute("SELECT status FROM v6_goals WHERE run_id=?", (run,)).fetchone()[0],
                                 "OPEN")
            call("gx_close_run", args)
        else:
            call("gx_decide_revision", {"decision": close})
        v6_jobs.advance(db,run)
        closed = v62_sources.head_seq(db)

        def report(cursor=None):
            files = research_report.export(db,run,folder,{},as_of_seq=cursor)
            result = json.loads(Path(files["result"]).read_bytes())
            self.assertEqual(result["goal_status"], "CLOSED")
            public = conversation_science.project(db, run, before_event=cursor)
            self.assertEqual(public["through_event"], result["report_view"]["as_of_seq"])
            detail = conversation_science.project(
                db, run, decision_ref=public["stop_decision_ref"], before_event=cursor)
            decision, = detail["lead_decisions"]
            self.assertEqual({r["reading"]["metric_id"]: r["reading"]["value"] for r in decision["used_readings"] if r["source_ref"]==ref},
                             {"quoted": 4, "twice": 8})
            if result["formal_readings"]:
                self.assertIn(f"{raw}#/count", Path(files["report"]).read_text())
            return {r["metric_id"]:r for r in result["formal_readings"] if r["source_ref"] == ref}

        if damage != "before":
            facts = report(closed)
            quote, twice = facts["quoted"], facts["twice"]
            self.assertEqual((quote["value"], quote["source_type"]), (4, "experimental_measurement"))
            self.assertEqual((quote["source_endpoint"]["artifact_ref"], quote["source_endpoint"]["metric_id"]), (raw, "/count"))
            self.assertEqual((twice["value"], twice["source_type"], twice["operands"]),
                             (8, "derived_analysis", {"multiplicand": 4, "factor": 2}))
            self.assertEqual(quote["source_endpoint"]["unit"], scale)
        if damage:
            if damage == "after":
                damage_original()
            files = research_report.export(db,run,folder / 'recheck',{},as_of_seq=closed)
            result = json.loads(Path(files["result"]).read_bytes())
            self.assertEqual({(r["source_ref"],r["value"]) for r in result["formal_readings"]},
                             {(independent,7),(independent,14)})
            withheld = result["final_decision"]["withheld_readings"]
            self.assertEqual({(r["source_ref"],r["reason_code"]) for r in withheld}, {(ref, "ARTIFACT_HASH_MISMATCH")})
            self.assertTrue(all(r["inputs"][0]["artifact_ref"] == raw for r in withheld))
            md = Path(files["report"]).read_text()
            self.assertTrue(any("ARTIFACT_HASH_MISMATCH" in line and raw in line for line in md.splitlines()))
            self.assertEqual(result["goal_status"], "CLOSED")
            return
        withdraw(db, run, raw, "text" if csv_original else "json")
        self.assertEqual(report(), {})
        self.assertEqual(report(v62_sources.head_seq(db)), {})
        self.assertEqual(report(closed), facts)
        # Reinterpret a registered external row at two distinct fact cursors. Its
        # eventual acquisition cannot classify the original at an earlier cursor.
        original = {"artifact_ref":raw, "metric_ref":"original", "observable":"/count","value":4,"unit":"1"}
        for cursor, expected in ((before,"unclassified"),(closed,"experimental_measurement")):
            with self.subTest(cursor=cursor):
                rendered = v623_endpoint_use.build_formal_readings(db,run,{"original":{"source_ref":raw}},
                    {"original":original}, ({raw:{"original"}},{}), as_of_seq=cursor)
                self.assertEqual(rendered[0]["source_type"], expected)


class LiteratureReviews(unittest.TestCase):
    setUp = previous.LiteratureAtCursor.setUp
    extract = previous.LiteratureAtCursor.extract
    edition = previous.LiteratureAtCursor.edition

    def test_subsequent_positive_review_and_withdrawn_extraction(self):
        self.exercise_reviews(withdraw_while_open=True)

    def test_positive_review_already_present_when_negative_review_withdrawn(self):
        self.exercise_reviews(withdraw_while_open=False)

    def exercise_reviews(self, *, withdraw_while_open):
        s = self.study
        extraction = self.extract(s.lead)
        s.call(s.lead, "gx_decide_revision", {"decision": draft(evidence=[extraction])}, "publish-original")

        def judge(verdict, tag):
            v6_goal.record_observation(s.conn, s.run_id, self.ref, source=tag)
            actor = s.next_actor("run")
            read = s.call(actor, "gx_read_source", self.segment, "read-"+tag)
            review = s.call(actor, "gx_review_evidence", dict(evidence_ref=extraction, receipt_id=read["receipt_id"],
                            quote_sha256_seen=read["text_sha256"], verdict=verdict, note="Check the original."),
                            "judge-"+tag)["review_ref"]
            return actor, review

        def current():
            cursor = v62_sources.head_seq(s.conn)
            return enzyme_report_projection.build_projection(s.conn, s.run_id, through_event=cursor)

        first, negative = judge("OVERSTATED", "negative")
        s.call(first, "gx_decide_revision", {"decision":draft(evidence=[negative])}, "publish-negative")
        self.assertTrue(all(r["disputed"] for r in current()["literature_attributions"]))
        if withdraw_while_open:
            withdraw(s.conn, s.run_id, negative, "json")
            after_withdrawal = current()
            remaining, = after_withdrawal["literature_attributions"]
            self.assertEqual((remaining["evidence_ref"], remaining["supports_attribution"]), (extraction, False))
            self.assertEqual(after_withdrawal["delivered_literature_reviews"], {extraction: [negative]})
        second, positive = judge("SUPPORTED", "positive")
        s.call(second, "gx_decide_revision", {"decision":close_decision([self.ref, positive])}, "close")
        s.advance()
        if not withdraw_while_open:
            published = {r["evidence_ref"]: r for r in self.edition()}
            self.assertEqual(set(published), {extraction, negative, positive})
            self.assertTrue(published[extraction]["disputed"])
            withdraw(s.conn, s.run_id, negative, "json")
        cursor = v62_sources.head_seq(s.conn)
        positive_edition = self.edition(cursor)
        self.assertEqual({r["evidence_ref"] for r in positive_edition if r["supports_attribution"]},
                         {positive,extraction})
        self.assertEqual(current()["delivered_literature_reviews"], {extraction:[negative, positive]})
        withdraw(s.conn, s.run_id, extraction, "json")
        self.assertEqual(self.edition(), [])
        self.assertEqual(current()["delivered_literature_reviews"], {extraction:[negative, positive]})
        self.assertEqual(self.edition(cursor), positive_edition)
        withdraw(s.conn, s.run_id, positive, "json")
        withdraw(s.conn, s.run_id, self.ref, "text")
        self.assertEqual(self.edition(), [])
        files = research_report.export(s.conn, s.run_id, s.state, {}, as_of_seq=v62_sources.head_seq(s.conn))
        summary = json.loads(Path(files["result"]).read_bytes())["enzyme_formal_summary"]
        history = summary["literature_review_history"]
        self.assertEqual({r["review_ref"]["ref"] for r in history}, {positive, negative})
        self.assertTrue(all(r[k]["reason_code"] == "SOURCE_RETRACTED" for r in history
                            for k in ("review_ref", "source_ref", "evidence_ref")))
        self.assertTrue(all("SOURCE_RETRACTED" in line for line in Path(files["report"]).read_text().splitlines()
                            if line.startswith("- `") and " → " in line))
        self.assertEqual(self.edition(cursor), positive_edition)
