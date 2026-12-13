"""Historical claim replay on synthetic meter files, with no installed worker or domain execution."""
from contextlib import closing
import json
import sqlite3
import unittest
from unittest.mock import call, patch

from adapters.scientific import enzyme_claims
from gx_core.domain import ids
from gx_core.errors import GxError
from gx_core.p0 import manifest, v6_jobs, v62_sources
from gx_core.p0.v62_outputs import bind_claim_dependencies


FILL = "gx.glycosidase.review-claims/1"
OVERRIDE = "gx.epistasis.review-claims/1"
OLD = {"score": {"required_roles": ["sensor"], "metrics": ["score"]}}
NEW = {"score": {"required_roles": ["reference"], "metrics": ["score"]},
       "drift": {"required_roles": ["sensor", "reference"], "metrics": ["drift"]}}


def declaration(version, claims):
    return {"version": version, "claim_dependencies": {"meter.csv": claims}}


class LegacyAdmission(unittest.TestCase):
    def test_static_lookup_can_use_a_partial_manifest_without_opening_inputs(self):
        method = {"manifest": {"entry": {"argv_template": ["meter"]}, "method_card": {}}}
        for static in (True, False):
            if not static:
                method["manifest"]["outputs"] = []
            with self.subTest(static=static), \
                 patch.object(v6_jobs.goal_plugins, "method", return_value=None), \
                 patch.object(enzyme_claims, "science_contract", return_value={"version": "v1"} if static else {}), \
                 patch.object(enzyme_claims, "bound_epistasis_contract", return_value={}) as bound, \
                 patch.object(v6_jobs.input_domain, "InputFacts") as facts:
                contract = {}
                v6_jobs.bind_inputs(None, "r", "meter@7", method, [], {}, writable=True, science_contract=contract)
                self.assertEqual(contract.get("version"), "v1" if static else None)
                self.assertEqual(bound.call_count, 0 if static else 1)
                facts.assert_not_called()


class HistoricalClaims(unittest.TestCase):
    def replay(self, contract, *, incompatible=False, static=None, payload=b'{"upgrade":true}',
               role=True, capability=True):
        db = self.enterContext(closing(sqlite3.connect(":memory:")))
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE artifacts(artifact_ref, run_id, published, job_id);
            INSERT INTO artifacts VALUES('result', 'r', 1, 'j');
            CREATE TABLE p0_execution_manifests(job_id, admission_json, admission_sha256,
                                               completion_json, completion_sha256);
        """)
        pins = [{"role": "sensor", "artifact_ref": "s", "sha256": "1"*64}]
        if role:
            pins.append({"role": "reference", "artifact_ref": "r2", "sha256": "2"*64})
        admission = dict(job_id="j", capability={"id": "meter", "version": "7"}, inputs=pins,
                         output_declarations=[dict(name="meter.csv", metric_specs={"score": {}, "drift": {}})])
        if not capability:
            del admission["capability"]
        if contract is not None:
            admission["science_contract"] = contract
        pinned = bind_claim_dependencies(OLD, pins)
        if incompatible:
            pinned["score"]["inputs"][0]["artifact_ref"] = "unrelated"
        output = dict(output_name="meter.csv", artifact_ref="result", sha256="3"*64, claim_dependencies=pinned)
        completion = dict(job_id="j", status="SUCCEEDED", outputs=[output], admission_sha256=ids.sha256_of_obj(admission))
        db.execute("INSERT INTO p0_execution_manifests VALUES(?,?,?,?,?)", (
            "j", json.dumps(admission), completion["admission_sha256"], json.dumps(completion),
            ids.sha256_of_obj(completion)))
        db.execute("PRAGMA query_only=ON")
        original_read = manifest.read_manifest
        sealed = original_read(db, "j")
        delivered = []

        def read_manifest(*args, **kwargs):
            delivered.append(original_read(*args, **kwargs))
            return delivered[-1]

        def upgrade(outputs, roles, read_input):
            if "reference" not in roles or outputs[0]["name"] != "meter.csv":
                return {}
            return declaration("meter/2", NEW) if read_input("reference") == {"upgrade": True} else {}

        with patch.object(enzyme_claims, "science_contract", return_value=static or {}) as lookup, \
             patch.object(enzyme_claims, "bound_epistasis_contract", side_effect=upgrade) as bound, \
             patch.object(manifest, "read_manifest", side_effect=read_manifest), \
             patch.object(v62_sources, "ArtifactService") as assets:
            read = assets.return_value.read_bytes
            if isinstance(payload, Exception):
                read.side_effect = payload
            else:
                read.return_value = payload
            for attempt in (1, 2):
                query = v62_sources.EvidenceQuery(db, "r", 3, "current", "LEAD")
                query._nodes["result"] = {"blob_sha": output["sha256"]}
                claims = query._output_claims("result")
                self.assertEqual(query._output_claims("result"), claims)
                if attempt == 1:
                    counts = lookup.call_count, bound.call_count, read.call_count
                    first = claims
                self.assertEqual(claims, first)
                self.assertEqual((lookup.call_count, bound.call_count, read.call_count),
                                 tuple(attempt*n for n in counts))
                self.assertEqual(lookup.call_args_list, [call("meter@7")] * lookup.call_count)
                self.assertEqual(read.call_args_list, [call("r2", expected_sha256="2"*64)] * read.call_count)
                self.assertEqual("result" in query._endpoint_dependencies, not incompatible)
                self.assertEqual(delivered, [sealed] * attempt)
        return claims, counts, pins

    def test_fill_adds_only_missing_keys(self):
        claims, counts, pins = self.replay(declaration(FILL, OLD), static=declaration("meter/2", NEW))
        self.assertEqual(claims, bind_claim_dependencies({**NEW, **OLD}, pins))
        self.assertEqual(counts, (1, 0, 0))

    def test_fallback_to_static_declaration_does_not_look_it_up_twice(self):
        claims, counts, pins = self.replay(None, static=declaration(FILL, OLD))
        self.assertEqual(claims, bind_claim_dependencies(OLD, pins))
        self.assertEqual(counts, (1, 0, 0))

    def test_override_follows_original_compatibility_check(self):
        claims, counts, pins = self.replay(declaration(OVERRIDE, OLD))
        self.assertEqual(claims, bind_claim_dependencies(NEW, pins))
        self.assertEqual(counts, (0, 1, 1))

    def test_incompatible_sealed_claims_stop_all_supplements(self):
        for version in (FILL, OVERRIDE):
            with self.subTest(version=version):
                claims, counts, _ = self.replay(declaration(version, OLD), incompatible=True)
                self.assertEqual((claims, counts), ({}, (0, 0, 0)))

    def test_explicit_empty_and_unknown_version_do_not_probe(self):
        for contract in ({}, declaration("meter/9", OLD)):
            with self.subTest(contract=contract):
                claims, counts, pins = self.replay(contract)
                self.assertEqual(claims, bind_claim_dependencies(OLD, pins) if contract else {})
                self.assertEqual(counts, (0, 0, 0))

    def test_sealed_inputs_do_not_need_a_capability_until_a_static_lookup(self):
        for contract, incompatible in (({}, False), (declaration("meter/9", OLD), False),
                                       (declaration(FILL, OLD), True), (declaration(OVERRIDE, OLD), False)):
            with self.subTest(contract=contract, incompatible=incompatible):
                claims, counts, pins = self.replay(contract, incompatible=incompatible, capability=False)
                upgrade = contract.get("version") == OVERRIDE
                expected = NEW if upgrade else (OLD if contract and not incompatible else {})
                self.assertEqual(claims, bind_claim_dependencies(expected, pins))
                self.assertEqual(counts, (0, 1, 1) if upgrade else (0, 0, 0))

    def test_absent_uses_pinned_capability_then_lazy_input(self):
        claims, counts, pins = self.replay(None)
        self.assertEqual(claims, bind_claim_dependencies(NEW, pins))
        self.assertEqual(counts, (1, 1, 1))
        claims, counts, pins = self.replay(None, static=declaration("meter/2", OLD))
        self.assertEqual(claims, bind_claim_dependencies(OLD, pins))
        self.assertEqual(counts, (1, 0, 0))
        claims, counts, _ = self.replay(None, role=False)
        self.assertEqual((claims, counts), ({}, (1, 1, 0)))

    def test_unreadable_supplement_keeps_original_bindings(self):
        for payload in (OSError("missing"), GxError("unreadable"), b"not json"):
            with self.subTest(payload=payload):
                claims, counts, pins = self.replay(declaration(OVERRIDE, OLD), payload=payload)
                self.assertEqual(claims, bind_claim_dependencies(OLD, pins))
                self.assertEqual(counts, (0, 1, 1))
