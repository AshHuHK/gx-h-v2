"""A native researcher distills a read passage into a Run-scoped, portable knowledge Skill."""
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from acceptance.harness_refactor.catalog import test_open_discovery
from acceptance.harness_refactor.late_material.test_directed_delivery import route
from acceptance.v62a.interleavings_fixture import draft
from gx_core import config
from gx_core.artifacts import ArtifactService
from gx_core.errors import GxError
from gx_core.p0 import cli, v62_modules
from gx_core.plugins.catalog import package_digest

REFERENCE = "percentile-input-preservation@1"
ORIGIN = "https://github.com/numpy/numpy/blob/v1.26.4/numpy/lib/function_base.py#L3993-L4284"
QUOTE = "If True, then allow the input array `a` to be modified"
SOURCE = (Path(__file__).resolve().parents[3] /
          "gx-h/plugins/installed/org.gx.percentile-comparability/1.0.0/source.txt")


class Proposal(unittest.TestCase):
    admit = test_open_discovery.OpenDiscovery.admit

    def study(self, question="Can the input array still be used as the original gauge readings?",
              material=SOURCE):
        spec = {"research_effort":"medium", "research_modules":["ad_hoc@1"], "capabilities":[]}
        if material is not None:
            spec["input_files"] = [{"role":"reference", "path":str(material)}]
        study, lead = self.admit(question, spec)
        study.call(lead, "gx_query_catalog", {"kind":"all", "pi_method_scope":[]}, "open-catalog")
        return study, lead

    def worker(self, study, key, inputs, communication="shared"):
        args = study.open_args(key, inputs=inputs, caps=[], limits={"tokens":5000,"api_calls":2,"worker_tasks":2})
        args.update(module_id="ad_hoc", focus="Review retention of original readings.",
                    expected_delivery="A sourced procedure and its limits.", communication=communication)
        grant = study.call(study.lead, "gx_open_module", args, "open-" + key)
        return study.next_actor(grant["scope"])

    def read(self, study, actor, ref, query):
        page = study.call(actor, "gx_read_source", {"source_ref":ref,"query":query}, "find-" + ref)
        segment = page["segments"][0]["segment_id"]
        original = study.call(actor, "gx_read_source", {"source_ref":ref,"segment_id":segment}, "read-" + ref)
        self.assertIn(query, original["text"])
        return segment, original["text"]

    def args(self, ref, segment, *, quote=QUOTE):
        return {
            "reference":REFERENCE, "category":"instrument_qc", "title":"Preserve raw percentile inputs",
            "purpose":"Check whether raw gauge readings are still available after percentile reduction.",
            "inputs":["recorded percentile call", "original array provenance"], "outputs":["raw-input assessment"],
            "instructions":["Inspect overwrite_input in the documented percentile call.",
                            "When enabled, obtain the preserved original before interpreting subsequent processing."],
            "limitations":"This interpretation covers the documented NumPy call. It cannot recover overwritten data.",
            "source_ref":ref, "segment_id":segment, "origin":ORIGIN,
            "locator":"numpy.percentile, Parameters, overwrite_input in NumPy 1.26.4", "quote":quote,
        }

    def exact(self, study, actor, key):
        return study.call(actor, "gx_query_catalog", {"kind":"skill", "reference":REFERENCE}, key)

    def install_site(self):
        # Ordinary installs should only mutate this fixture's station.
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        shutil.copytree(config.HARNESS_ROOT / "plugins", root / "plugins")
        shutil.copytree(config.CONFIG_DIR, root / "config")
        for name in ("adapters", "contracts", "workflows"):
            (root / name).symlink_to(config.HARNESS_ROOT / name)
        self.enterContext(patch.object(config, "HARNESS_ROOT", root))
        self.enterContext(patch.object(config, "CONFIG_DIR", root / "config"))
        return root

    def operator(self, *args):
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.main(["plugin", *args])
        self.assertEqual(code, 0, out.getvalue())
        return json.loads(out.getvalue())

    def test_specialist_proposal_and_operator_release_to_successor(self):
        site = self.install_site()
        s, lead = self.study()
        source = s.materials[0]
        worker = self.worker(s, "document-reader", [source])
        segment, text = self.read(s, worker, source, "to save memory")
        self.assertIn(QUOTE, text)
        arguments = self.args(source, segment)
        with self.assertRaises(GxError):
            s.call(lead, "gx_propose_knowledge_skill", arguments, "borrowed-reading")
        with self.assertRaises(GxError):
            s.call(worker, "gx_propose_knowledge_skill", dict(arguments, quote="The raw values always survive."),
                   "false-quote")
        with self.assertRaises(GxError):
            self.exact(s, lead, "pre-proposal")
        result = s.call(worker, "gx_propose_knowledge_skill", arguments, "propose")
        self.assertEqual(s.call(worker, "gx_propose_knowledge_skill", arguments, "propose"), result)
        confirmed = s.call(worker, "gx_propose_knowledge_skill", arguments, "repeat")
        self.assertEqual(result["proposal_ref"], confirmed["proposal_ref"])
        stored = ArtifactService(s.conn).read_json(result["proposal_ref"])
        self.assertEqual(stored["source_ref"], source)
        self.assertEqual(stored["source_sha256"], hashlib.sha256(SOURCE.read_bytes()).hexdigest())
        self.assertEqual(stored["excerpt"], text)
        event_count, = s.conn.execute("SELECT COUNT(*) FROM events WHERE kind='research.skill.proposed' AND subject_id=?",
                                      (result["proposal_ref"],)).fetchone()
        self.assertEqual(event_count, 1)
        for actor in (lead, worker):
            detail = self.exact(s, actor, "read-proposal")
            self.assertEqual(detail["status"], "proposed")
            self.assertFalse(detail["execution_granted"])
            self.assertEqual(detail["spec"]["source"]["quote"], QUOTE)
            self.assertEqual(ArtifactService(s.conn).read_json(detail["source_ref"]), detail["spec"])
        with self.assertRaises(GxError):
            s.call(lead, "gx_select_capability", {"action":"enable","revision":0,"method":REFERENCE}, "bind-skill")
        cold, cold_lead = self.study("Which raw records support another station's analysis?", material=None)
        with self.assertRaises(GxError):
            self.exact(cold, cold_lead, "before-release")
        selector = ["--proposal", result["proposal_ref"], "--state", str(s.state)]
        digest = self.operator("digest", *selector)["sha256"]
        self.assertEqual(digest, result["sha256"])
        accepted = json.loads(Path(__file__).with_name("proposal-receipt.json").read_bytes())
        self.assertEqual(digest, accepted["installed"]["sha256"])
        installed = self.operator("install", *selector, "--sha256", digest)
        self.assertEqual(installed["sha256"], digest)
        self.assertEqual(installed, self.operator("install", *selector, "--sha256", digest))
        provider = result["provider"]
        verified = self.operator("verify", provider)["plugins"][0]
        self.assertEqual(verified["contributions"], {"knowledge_skills":[REFERENCE], "workflows":[],
                                                    "capabilities":[], "tools":[]})
        self.assertIsNone(verified["namespace"])
        package = site / "plugins/installed" / installed["path"]
        self.assertEqual(package_digest(package), digest)
        installed_card = json.loads((package / "skill.json").read_bytes())
        excerpt = (package / "source.txt").read_bytes()
        self.assertIn(QUOTE, excerpt.decode())
        self.assertEqual(hashlib.sha256(excerpt).hexdigest(), installed_card["source"]["sha256"])
        self.assertEqual(excerpt, text.encode())
        self.assertEqual(installed_card, stored["card"])
        self.assertEqual(self.exact(s, lead, "after-release")["status"], "available")
        instrument_log = site / "gauge-export.txt"
        instrument_log.write_text("The gauge report used overwrite_input=True during percentile reduction. "
                                  "The archive contains only the processed array.")
        successor, new_lead = self.study("Can the original pressure readings be reused?", material=instrument_log)
        self.assertNotEqual(s.run_id, successor.run_id)
        reviewer = self.worker(successor, "retention-reviewer", successor.materials)
        used = self.exact(successor, reviewer, "inspect-new-instrument-procedure")
        skill_ref = used["source_ref"]
        self.assertEqual(used, self.exact(successor, reviewer, "inspect-new-instrument-procedure"))
        self.assertEqual(ArtifactService(successor.conn).read_json(skill_ref), used["spec"])
        self.assertEqual(used["spec"]["digest"], digest)
        decision = dict(draft(evidence=[skill_ref]), rationale="Reanalysis requires preserved raw readings.")
        with self.assertRaises(GxError):
            successor.call(new_lead, "gx_decide_revision", {"decision":decision}, "unread-skill")
        reused = self.exact(successor, new_lead, "use-procedure")
        self.assertEqual(reused["source_ref"], skill_ref)
        self.assertEqual(reused["status"], "available")
        self.assertFalse(reused["execution_granted"])
        self.assertEqual(reused["spec"]["source"], installed_card["source"])
        self.assertEqual(reused["spec"]["instructions"], arguments["instructions"])
        self.assertEqual(used["spec"]["source"], installed_card["source"])
        chosen = successor.call(new_lead, "gx_decide_revision", {"decision":decision}, "request-original")
        self.assertEqual(chosen["task_status"], "ACCEPTED")
        original_decision = ArtifactService(successor.conn).read_json(chosen["decision_ref"])
        self.assertIn(skill_ref, original_decision["evidence_refs"])
        self.assertEqual(successor.call(new_lead, "gx_decide_revision", {"decision":decision}, "request-original"), chosen)
        own_log = successor.materials[0]
        successor.call(reviewer, "gx_read_artifact", {"ref":own_log}, "review-pressure-log")
        finding = {"text":"The recorded call permitted changes to its input. Reanalysis requires an independently "
                          "retained copy of the raw pressure readings.", "source_refs":[own_log, skill_ref]}
        report = successor.report(reviewer, own_log, findings=[finding])
        self.assertIn(own_log, report["source_refs"])
        self.assertIn(skill_ref, report["source_refs"])
        bundle = ArtifactService(successor.conn).read_json(report["report_ref"])
        cited = next(item for item in bundle["sources"] if item["artifact_ref"] == skill_ref)
        self.assertEqual(cited["receipts"][0]["tool"], "gx_query_catalog")
        self.assertEqual(cited["receipts"][0]["source_sha256"], cited["sha256"])
        self.assertGreater(report["wake_event_id"], 0)
        next_lead = successor.next_actor("run")
        delivered_refs = successor.brief(next_lead)["evidence_refs"]
        self.assertIn(report["report_ref"], delivered_refs)
        self.assertIn(skill_ref, delivered_refs)
        followup = dict(draft(evidence=[report["report_ref"], skill_ref]), rationale="The station retained only the "
                        "processed array. Defer pressure reanalysis until an independent raw export is available.")
        reviewed = successor.call(next_lead, "gx_decide_revision", {"decision":followup}, "use-retention-report")
        self.assertEqual(reviewed["task_status"], "ACCEPTED")
        adopted = ArtifactService(successor.conn).read_json(reviewed["decision_ref"])
        self.assertEqual(adopted["evidence_refs"], followup["evidence_refs"])
        counts = [study.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] for study in (s, cold, successor)]
        self.assertEqual(counts, [0, 0, 0])
        if receipt := os.getenv("GX_SKILL_PROPOSAL_RECEIPT"):
            Path(receipt).write_text(json.dumps({
                "transport":"controlled native callbacks", "author_run":s.run_id, "author_scope":worker.scope,
                "unreleased_run":cold.run_id, "successor_run":successor.run_id, "source_ref":source,
                "source_sha256":stored["source_sha256"], "segment_sha256":stored["source_text_sha256"],
                "author_source_read":stored["read_receipt"], "segment_id":segment, "quote":QUOTE,
                "proposal":result, "installed":installed, "successor_researcher_task":reviewer.task_id,
                "successor_report_ref":report["report_ref"], "lead_wake_event":report["wake_event_id"],
                "skill_source_ref":skill_ref, "lead_decision_ref":chosen["decision_ref"],
                "card_sha256":cited["sha256"], "card_read":cited["receipts"][0],
                "lead_decision_status":chosen["task_status"], "finding_source_refs":finding["source_refs"],
                "followup_decision_ref":reviewed["decision_ref"], "followup_evidence_refs":adopted["evidence_refs"],
                "followup_rationale":adopted["rationale"],
                "successor_status":reused["status"], "execution_granted":reused["execution_granted"],
                "jobs_by_run":counts}, indent=2) + "\n")

    def test_bilingual_draft_and_read_bound_to_the_researchers_decision(self):
        s, lead = self.study()
        source = s.materials[0]
        author = self.worker(s, "author", [source])
        reader = self.worker(s, "interpreter", [source])
        segment, _ = self.read(s, author, source, "to save memory")
        args = dict(self.args(source, segment), reference="percentile-input-preservation@2",
                    aliases=["raw input retention", "原始讀數保留"])
        proposal = s.call(author, "gx_propose_knowledge_skill", args, "publish-bilingual")
        for label, query in (("zh", "壓力儀器的原始讀數保留方法"), ("en", "raw input retention")):
            matches = s.call(reader, "gx_query_catalog", {"kind":"skill","query":query}, "find-" + label)
            self.assertEqual(matches["items"][0]["digest"], proposal["sha256"])
            self.assertNotIn("source_ref", matches["items"][0])
        exact = {"kind":"skill", "reference":proposal["proposal_ref"]}
        authors_card = s.call(author, "gx_query_catalog", exact, "author-read")
        ref = authors_card["source_ref"]
        decision = dict(draft(evidence=[ref]), rationale="Require the original gauge export for reanalysis.")
        with self.assertRaises(GxError):
            s.call(reader, "gx_decide_revision", {"decision":decision}, "search-only")
        detail = s.call(reader, "gx_query_catalog", exact, "interpreter-read")
        self.assertEqual(detail["source_ref"], ref)
        self.assertEqual(detail["spec"]["source"]["quote"], QUOTE)
        adopted = s.call(reader, "gx_decide_revision", {"decision":decision}, "interpret")
        self.assertEqual(adopted["task_status"], "ACCEPTED")
        original_decision = ArtifactService(s.conn).read_json(adopted["decision_ref"])
        self.assertIn(ref, original_decision["evidence_refs"])

    def test_directed_material_keeps_knowledge_in_its_granted_scope(self):
        site = self.install_site()
        s, lead = self.study()
        recipient = self.worker(s, "recipient", s.materials, communication="isolated")
        peer = self.worker(s, "other", s.materials, communication="isolated")
        note = "The west gauge log covers only the evening shift."
        ref, _ = route(s, recipient.scope, "directed-log", {"name":"gauge-log.txt", "text":note})
        v62_modules.advance(s.conn, s.run_id)
        reader = s.next_actor(recipient.scope)
        segment, _ = self.read(s, reader, ref, "evening")
        args = dict(self.args(ref, segment, quote=note), origin="West gauge log", locator="Shift note",
                    purpose="Determine the time coverage of the observation.",
                    instructions=["Check the shift covered by the record before inferring daily coverage."])
        result = s.call(reader, "gx_propose_knowledge_skill", args, "propose-private")
        private = self.exact(s, reader, "own-proposal")
        self.assertEqual(private["status"], "proposed")
        with self.assertRaisesRegex(GxError, "branch-private"):
            s.report(reader, private["source_ref"], key="cannot-release-private-skill")
        registry = site / "config/workflow_packages.json"
        before = registry.read_bytes()
        errors = io.StringIO()
        with redirect_stderr(errors), redirect_stdout(io.StringIO()):
            blocked = cli.main(["plugin", "install", "--state", str(s.state), "--proposal", result["proposal_ref"],
                                "--sha256", result["sha256"]])
        self.assertNotEqual(blocked, 0, errors.getvalue())
        self.assertEqual(registry.read_bytes(), before)
        for actor in (lead, peer):
            search = s.call(actor, "gx_query_catalog", {"kind":"skill","query":REFERENCE}, "hidden-search")
            self.assertFalse(any(card["reference"] == REFERENCE for card in search["items"]))
            with self.assertRaises(GxError):
                self.exact(s, actor, "hidden-reference")
            with self.assertRaises(GxError):
                s.call(actor, "gx_read_artifact", {"ref":result["proposal_ref"]}, "hidden-artifact")

    def test_isolated_reviewers_and_competing_source_visible_drafts(self):
        site = self.install_site()
        s, lead = self.study()
        source = s.materials[0]
        shared = self.worker(s, "shared", [source])
        isolated = self.worker(s, "blind", [source], communication="isolated")
        segment, _ = self.read(s, shared, source, "to save memory")
        args = self.args(source, segment)
        first = s.call(shared, "gx_propose_knowledge_skill", args, "first-draft")
        with self.assertRaises(GxError):
            self.exact(s, isolated, "peer-draft-hidden")
        self.read(s, isolated, source, "to save memory")
        local = s.call(isolated, "gx_propose_knowledge_skill", dict(args, title="Independent source review"), "independent")
        self.assertEqual(self.exact(s, isolated, "see-own")["spec"]["title"], "Independent source review")
        self.assertEqual(self.exact(s, lead, "no-isolated-work")["spec"]["title"], args["title"])
        revised = dict(args, title="Document a second preservation procedure")
        second = s.call(shared, "gx_propose_knowledge_skill", revised, "second-draft")
        self.assertNotEqual(first["sha256"], second["sha256"])
        with self.assertRaises(GxError) as ambiguous:
            self.exact(s, lead, "competing-versions")
        self.assertEqual({c["proposal_ref"] for c in ambiguous.exception.details["candidates"]},
                         {first["proposal_ref"], second["proposal_ref"]})
        for draft, expected in ((first, args), (second, revised)):
            card = s.call(lead, "gx_query_catalog", {"kind":"skill", "reference":draft["proposal_ref"]},
                          "read-" + draft["proposal_ref"])
            self.assertEqual(card["spec"]["title"], expected["title"])
            self.assertEqual(ArtifactService(s.conn).read_json(card["source_ref"]), card["spec"])
        with self.assertRaises(GxError):
            s.call(lead, "gx_query_catalog", {"kind":"skill", "reference":local["proposal_ref"]}, "guess-isolated")

        selection = ["--state", str(s.state)]
        with redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
            self.assertNotEqual(cli.main(["plugin", "install", *selection, "--proposal", local["proposal_ref"],
                                          "--sha256", local["sha256"]]), 0)
        installed = self.operator("install", *selection, "--proposal", first["proposal_ref"], "--sha256", first["sha256"])
        before = (site / "config/workflow_packages.json").read_bytes()
        errors = io.StringIO()
        with redirect_stderr(errors), redirect_stdout(io.StringIO()):
            blocked = cli.main(["plugin", "install", *selection, "--proposal", second["proposal_ref"],
                                "--sha256", second["sha256"]])
        self.assertNotEqual(blocked, 0, errors.getvalue())
        self.assertIn("conflicting", errors.getvalue())
        self.assertEqual(before, (site / "config/workflow_packages.json").read_bytes())
        self.assertEqual(package_digest(site / "plugins/installed" / installed["path"]), first["sha256"])
