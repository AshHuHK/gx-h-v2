"""Frozen candidate pages may point to one exact, authorized full-text acquisition."""
from contextlib import ExitStack, nullcontext
import json
import sqlite3
import unittest
from unittest.mock import Mock, patch

from gx_core.domain import ids
from gx_core.errors import SchemaInvalid
from gx_core.p0 import v6_jobs, v62_reports, v62_sources


class PublicationReceipts(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE v6_decisions(run_id,task_id,decision_ref);
            CREATE TABLE v6_decision_tasks(run_id,task_id,scope,visible_refs_json);
            CREATE TABLE v6_nodes(run_id,node_id,branch_id,decision_ref,job_id,result_ref,status,spec_json);
            CREATE TABLE v6_job_attempts(run_id,node_id PRIMARY KEY,request_json,identity_json,reused_from);
            CREATE TABLE sources(namespace,source_id,kind,blob_artifact_ref,blob_sha256,version,provenance_json,
                                 origin,status,retraction_status);
            INSERT INTO v6_decisions VALUES('run','before','d1'),('run','now','d2');
            INSERT INTO v6_decision_tasks VALUES('run','before','module:first','[]'),('run','now','module:first','[]');
        """)
        self.node = dict(run_id="run", branch_id="branch", decision_ref="d2")
        self.identity = dict(capability="literature-original@1", parameters={"pmcid":"PMC42"},
                             roles=[["candidates","new-page-hash"]])
        self.content = {}
        self.assets = Mock()
        self.assets.read_json.side_effect = self.content.__getitem__
        self.assets.read_input_manifest.return_value = {"entries":[{"role":"candidates","artifact_ref":"prior-page"}]}
        self.assets.verify.return_value = {"ok":True}
        replacement = patch.object(v6_jobs.storage, "artifact_service", return_value=self.assets)
        replacement.start()
        self.addCleanup(replacement.stop)
        self.page_hit = dict(fetchable_pmcids=["PMC42"], records=[dict(provider="europepmc", rank=1,
                             open_jats_candidate=True, identifiers={"pmcid":"PMC42","doi":"10.1/article"})])
        self.content["prior-page"] = dict(schema="gx.scholarly-candidates/1", candidates=[self.page_hit])
        self.content["new-page"] = dict(schema="gx.scholarly-candidates/1", query="another query",
            candidates=[dict(fetchable_pmcids=[]), {**self.page_hit,"records":[{**self.page_hit["records"][0],"rank":2}]}])
        self.add_receipt("a")

    def add_receipt(self, key):
        digest = key * 64
        article, descriptor = "gxa_article_" + key, "gxa_descriptor_" + key
        url = "https://www.ebi.ac.uk/europepmc/webservices/rest/PMC42/fullTextXML"
        external = dict(accession="PMC42", kind="article", version="sha256:"+digest, url=url,
                        retrieved_at="2026-01-01T00:00:00Z")
        self.content[descriptor] = dict(external_source=external, sha256=digest, data=url+"#sha256="+digest,
                                        source="EuropePMC:PMC42")
        provenance = dict(external_source=external, job_id=key, descriptor_ref=descriptor,
                          source_identity_status="matched_accession")
        self.db.execute("INSERT INTO sources VALUES('run',?,'jats',?,?,?,?, 'JOB_OUTPUT','PARSED',NULL)",
                        ("source-"+key,article,digest,digest,json.dumps(provenance)))
        self.db.execute("INSERT INTO v6_nodes VALUES('run',?,'branch','d1',?,?,'SUCCEEDED',?)",
                        (key,key,article,json.dumps({"capability":"literature-original@1"})))
        original = {**self.identity,"roles":[["candidates","prior-page-hash"]]}
        self.db.execute("INSERT INTO v6_job_attempts VALUES('run',?,?,?,NULL)",
                        (key,json.dumps({"input_manifest_ref":"old-manifest"}),json.dumps(original)))

    def select(self):
        return v6_jobs._original_receipt(self.db,self.node,"new-page",self.identity)

    def test_distinct_search_lists_select_the_original_physical_receipt(self):
        receipt = self.select()
        self.assertEqual((receipt["article_ref"],receipt["candidates_ref"],receipt["requested_candidates_ref"]),
                         ("gxa_article_a","prior-page","new-page"))
        self.assertEqual(receipt["input_manifest_ref"],"old-manifest")
        self.assertNotEqual(receipt["identity"]["roles"],self.identity["roles"])
        self.content["new-page"]["candidates"][1]["records"][0]["identifiers"] = {"pmcid":"PMC42","doi":"10.1/other"}
        self.assertIsNone(self.select())

    def test_ordinary_node_compiles_the_original_job_identity_for_a_second_candidate_page(self):
        from gx_core.p0 import fault_triage
        self.db.executescript("""
            ALTER TABLE v6_nodes ADD COLUMN exec_key;
            ALTER TABLE v6_job_attempts ADD COLUMN exec_key;
            ALTER TABLE v6_job_attempts ADD COLUMN plan_key;
            ALTER TABLE v6_job_attempts ADD COLUMN operation_key;
            ALTER TABLE v6_job_attempts ADD COLUMN request_sha256;
        """)
        self.identity["version"] = 2
        prior = {**self.identity, "roles":[["candidates","old-hash"]], "independent_node":"a"}
        self.db.execute("UPDATE v6_job_attempts SET identity_json=? WHERE node_id='a'",(json.dumps(prior),))
        spec = dict(capability="literature-original@1", parameters={"pmcid":"PMC42"},inputs=["new-page"])
        node = dict(self.node, node_id="second", status="PENDING", branch_status="OPEN",goal_status="OPEN",
                    operation_key="second",version=2,spec_json=json.dumps(spec))
        self.db.execute("INSERT INTO v6_nodes(run_id,node_id,branch_id,decision_ref,status,spec_json)"
                        " VALUES('run','second','branch','d2','PENDING',?)",(json.dumps(spec),))
        self.assets.make_input_manifest.return_value.artifact_ref = "new-manifest"
        self.assets.read_input_manifest.side_effect = lambda ref: {"entries":[{"role":"candidates",
            "artifact_ref":"prior-page" if ref == "old-manifest" else "new-page",
            "sha256":"old-hash" if ref == "old-manifest" else "new-page-hash"}]}
        with ExitStack() as mocks:
            for owner,name,result in ((v6_jobs.registry,"candidate",{}),(v6_jobs.module_methods,"for_spec",None),
                    (v6_jobs,"bind_inputs",({"candidates":"new-page"}, spec["parameters"])),
                    (v6_jobs,"method_identity",dict(self.identity)),(v6_jobs,"_reuse_scope",{"independent_node":"second"}),
                    (v6_jobs,"_node",node),(v6_jobs,"_tx",nullcontext(self.db)),
                    (fault_triage,"requested_slots_for_node",{}),(fault_triage,"reconcile_and_record",({},[]))):
                mocks.enter_context(patch.object(owner,name,return_value=result))
            v6_jobs._compile(self.db, node, ["new-page"])
        admitted = self.db.execute("SELECT * FROM v6_job_attempts WHERE node_id='second'").fetchone()
        request = json.loads(admitted["request_json"])
        self.assertEqual(request["input_manifest_ref"], "old-manifest")
        self.assertEqual(admitted["exec_key"], ids.sha256_of_obj(prior))
        self.assertEqual(request["binding"]["publication_receipt"]["requested_candidates_ref"],"new-page")

    def test_isolated_seat_requires_original_receipt_and_both_source_materials(self):
        self.db.execute("UPDATE v6_decision_tasks SET scope='module:blind' WHERE task_id='now'")
        self.assertIsNone(self.select())
        grants = ["gxa_article_a","gxa_descriptor_a","prior-page"]
        self.db.execute("UPDATE v6_decision_tasks SET visible_refs_json=? WHERE task_id='now'", (json.dumps(grants),))
        self.assertEqual(self.select()["article_ref"], "gxa_article_a")

    def test_conflicting_versions_source_or_digest_cannot_be_silently_reused(self):
        self.add_receipt("b")
        with self.assertRaisesRegex(SchemaInvalid,"Multiple authorized versions"):
            self.select()
        self.content["gxa_descriptor_b"]["sha256"] = "bad"
        self.content["gxa_descriptor_a"]["source"] = "another publisher"
        self.assertIsNone(self.select())

    def test_only_unambiguous_visible_publication_citations_are_completed(self):
        row = dict(text="See PMC42",kind="observation")
        payload = dict(artifact_refs=["EuropePMC:PMC42"], findings=[row])
        self.add_receipt("b")
        clean = v62_reports._publication_citations(self.db,"run",payload,{"gxa_article_a":[]})
        self.assertEqual(clean["findings"][0]["source_refs"],["gxa_article_a"])
        self.assertEqual(clean["artifact_refs"],["gxa_article_a"])
        self.assertEqual(v62_sources.publication_citation(self.db,"run","PMC42",set()),"PMC42")
        with self.assertRaisesRegex(SchemaInvalid,"multiple authorized originals"):
            v62_reports._publication_citations(self.db,"run",payload,{"gxa_article_a":[],"gxa_article_b":[]})
