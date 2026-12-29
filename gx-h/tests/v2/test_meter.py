"""Stage 0 end-to-end non-biology meter plugin execution & independent verifier (6/6 + pin check)."""
from __future__ import annotations

import dataclasses
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

from gx_core.errors import IdempotencyConflict, SchemaInvalid
from gx_core.plugins.catalog import Catalog
from gx_core.v2.artifacts import ArtifactStore, NamedInputEdge
from gx_core.v2.budgets import BudgetLedger
from gx_core.v2.compute import BoundCall, ComputeEngine
from gx_core.v2.ops_policy import compute_science_key, load_package_method, resolve_policy
from gx_core.v2.store import open_store
from gx_core.v2.verifier import ReadOnlyVerifierContext, VerifierRegistry, assess

AUDIT_PKG = ("org.gx.meter-energy-audit", "1.2.1")
WINDOW = {"start": "2026-11-01T00:00:00Z", "end": "2026-11-01T01:00:00Z"}


def _raw_telemetry(intervals: list[dict], *, reported_loss_kwh: float | None = 0.0) -> dict:
    doc = {
        "site_id": "site-alpha",
        "unit": "kWh",
        "window": WINDOW,
        "cadence_minutes": 30,
        "expected_channels": ["ch_a", "ch_b"],
        "intervals": intervals,
    }
    if reported_loss_kwh is not None:
        doc["reported_loss_kwh"] = reported_loss_kwh
    return doc


def _meter_spec(tolerance_kwh: float) -> dict:
    return {
        "site_id": "site-alpha",
        "unit": "kWh",
        "window": WINDOW,
        "tolerance_kwh": tolerance_kwh,
        "expected_channels": ["ch_a", "ch_b"],
    }


class TestStage0MeterEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.catalog = Catalog.current()
        self.ingest_pm = load_package_method(self.catalog, AUDIT_PKG, "meter-telemetry-ingest@3")
        self.balance_pm = load_package_method(self.catalog, AUDIT_PKG, "meter-energy-balance@3")
        self.store = open_store(self.root / "meter.db")
        self.arts = ArtifactStore(self.store, self.root / "arts")
        self.budgets = BudgetLedger(self.store)
        self.registry = VerifierRegistry(self.catalog)
        self.engine = ComputeEngine(
            self.store, self.arts, self.budgets, self.root / "jobs", verifier_registry=self.registry
        )
        self.run = self.store.create_run("proj-meter")
        self.budgets.init_budget("b-meter", {"job_submissions": 50, "cpu_seconds": 5000})

    def tearDown(self) -> None:
        self.store.close()
        self.tmp.cleanup()

    def _run_pipeline(self, op_prefix: str, raw_doc: dict, spec_doc: dict, *, override_verifier: dict | None = None) -> tuple[dict, dict, dict]:
        rid = self.run["run_id"]
        raw_ref = self.arts.seal_json(rid, raw_doc, object_type="meter.raw_telemetry/1", origin_ref=f"src:{op_prefix}:raw")
        spec_ref = self.arts.seal_json(rid, spec_doc, object_type="meter.spec/1", origin_ref=f"src:{op_prefix}:spec")

        # Step 1: meter-telemetry-ingest@3 (no verifier declared -> NOT_REQUIRED, never self-VERIFIED).
        res1 = resolve_policy(
            "meter-telemetry-ingest@3",
            base_resources=self.ingest_pm.manifest["resources"],
            package_id=self.ingest_pm.package.pin.id,
            package_version=self.ingest_pm.package.pin.version,
            package_sha=self.ingest_pm.package.pin.digest,
        )
        call1 = BoundCall(
            run_id=rid, op_id=f"{op_prefix}:ingest", capability_version="meter-telemetry-ingest@3",
            argv_template=self.ingest_pm.manifest["entry"]["argv_template"],
            inputs=[NamedInputEdge("raw_telemetry", raw_ref.ref, output="raw.json", seq=0)],
            resolved=res1,
            science_key=compute_science_key("meter-telemetry-ingest@3", code_closure=self.ingest_pm.package.pin.digest, inputs=[{"role": "raw_telemetry", "seq": 0, "sha256": raw_ref.sha256}]),
            budget_ref="b-meter",
            output_types={"telemetry_series.json": "meter.time_series/1"},
            entry_script=str(self.ingest_pm.entry_script_path),
            verifier=self.ingest_pm.verifier,
        )
        j1 = self.engine.submit(call1)
        self.engine.launch(j1["job_id"])
        j1_done = self.engine.wait(j1["job_id"], timeout_seconds=20.0)
        self.assertEqual(j1_done["status"], "SUCCEEDED")
        self.assertEqual(j1_done["exec"]["scientific_verdict"], "NOT_REQUIRED")
        comp1 = self.arts.read_json(j1_done["completion_ref"], run_id=rid)
        series_ref = comp1["outputs"]["telemetry_series.json"]["artifact_ref"]
        self.assertEqual(self.arts.describe(series_ref, run_id=rid).object_type, "meter.time_series/1")

        # Step 2: meter-energy-balance@3 + real org.gx.meter_energy.conservation_verifier/2.
        res2 = resolve_policy(
            "meter-energy-balance@3",
            base_resources=self.balance_pm.manifest["resources"],
            package_id=self.balance_pm.package.pin.id,
            package_version=self.balance_pm.package.pin.version,
            package_sha=self.balance_pm.package.pin.digest,
        )
        call2 = BoundCall(
            run_id=rid, op_id=f"{op_prefix}:balance", capability_version="meter-energy-balance@3",
            argv_template=self.balance_pm.manifest["entry"]["argv_template"],
            inputs=[
                NamedInputEdge("telemetry_series", series_ref, output="telemetry_series.json", seq=0, source_ref=j1_done["job_id"]),
                NamedInputEdge("meter_spec", spec_ref.ref, output="meter_spec.json", seq=1),
            ],
            resolved=res2,
            science_key=compute_science_key(
                "meter-energy-balance@3",
                code_closure=self.balance_pm.package.pin.digest,
                inputs=[
                    {"role": "telemetry_series", "seq": 0, "sha256": comp1["outputs"]["telemetry_series.json"]["sha256"]},
                    {"role": "meter_spec", "seq": 1, "sha256": spec_ref.sha256},
                ],
            ),
            budget_ref="b-meter",
            output_types={"balance.json": "meter.balance_report/1"},
            entry_script=str(self.balance_pm.entry_script_path),
            verifier=override_verifier if override_verifier is not None else self.balance_pm.verifier,
        )
        j2 = self.engine.submit(call2)
        self.engine.launch(j2["job_id"])
        j2_done = self.engine.wait(j2["job_id"], timeout_seconds=20.0)
        self.assertEqual(j2_done["status"], "SUCCEEDED")
        comp2 = self.arts.read_json(j2_done["completion_ref"], run_id=rid)
        receipt = self.arts.read_json(j2_done["exec"]["verification_receipt_ref"], run_id=rid)
        balance_doc = self.arts.read_json(comp2["outputs"]["balance.json"]["artifact_ref"], run_id=rid)
        return j2_done, balance_doc, receipt

    def test_six_meter_controls_plus_pin_mismatch_and_zero_bio_p0(self) -> None:
        # Control 1 & 2: main=100, sub=(60+36)=96, loss=0 -> gap +4, residual -4.
        # At tol=5 -> VERIFIED; at tol=1 -> CONTRADICTED.
        intervals_gap4 = [
            {"ts": "2026-11-01T00:00:00Z", "main_kwh": 50.0, "submeters": {"ch_a": 30.0, "ch_b": 18.0}},
            {"ts": "2026-11-01T00:30:00Z", "main_kwh": 50.0, "submeters": {"ch_a": 30.0, "ch_b": 18.0}},
        ]
        _, bal_ok, rec_ok = self._run_pipeline("gap4_tol5", _raw_telemetry(intervals_gap4, reported_loss_kwh=0.0), _meter_spec(5.0))
        self.assertEqual(bal_ok["conservation_residual_kwh"], -4.0)
        self.assertEqual(bal_ok["inferred_unaccounted_gap_kwh"], 4.0)
        self.assertEqual(rec_ok["overall_scientific_verdict"], "VERIFIED")

        _, bal_bad, rec_bad = self._run_pipeline("gap4_tol1", _raw_telemetry(intervals_gap4, reported_loss_kwh=0.0), _meter_spec(1.0))
        self.assertEqual(bal_bad["conservation_residual_kwh"], -4.0)
        self.assertEqual(rec_bad["overall_scientific_verdict"], "CONTRADICTED")

        # Control 3: missing key in interval 2 -> UNASSESSED (incomplete channel coverage).
        intervals_missing_key = [
            {"ts": "2026-11-01T00:00:00Z", "main_kwh": 50.0, "submeters": {"ch_a": 30.0, "ch_b": 20.0}},
            {"ts": "2026-11-01T00:30:00Z", "main_kwh": 50.0, "submeters": {"ch_a": 50.0}},
        ]
        _, _, rec_miss = self._run_pipeline("missing_key", _raw_telemetry(intervals_missing_key), _meter_spec(1.0))
        self.assertEqual(rec_miss["overall_scientific_verdict"], "UNASSESSED")
        self.assertEqual(rec_miss["consumption_eligibility"][0]["reason"], "unassessable_incomplete_channel_coverage")

        # Control 4: explicit null reading -> UNASSESSED (sensor dropout).
        intervals_null = [
            {"ts": "2026-11-01T00:00:00Z", "main_kwh": 50.0, "submeters": {"ch_a": 30.0, "ch_b": 20.0}},
            {"ts": "2026-11-01T00:30:00Z", "main_kwh": 50.0, "submeters": {"ch_a": 50.0, "ch_b": None}},
        ]
        _, _, rec_null = self._run_pipeline("explicit_null", _raw_telemetry(intervals_null), _meter_spec(1.0))
        self.assertEqual(rec_null["overall_scientific_verdict"], "UNASSESSED")
        self.assertEqual(rec_null["consumption_eligibility"][0]["reason"], "unassessable_sensor_dropout")

        # Control 5: true zero submeter reading (0.0) conserving energy -> VERIFIED.
        intervals_zero = [
            {"ts": "2026-11-01T00:00:00Z", "main_kwh": 50.0, "submeters": {"ch_a": 50.0, "ch_b": 0.0}},
            {"ts": "2026-11-01T00:30:00Z", "main_kwh": 50.0, "submeters": {"ch_a": 50.0, "ch_b": 0.0}},
        ]
        j_zero, _, rec_zero = self._run_pipeline("true_zero", _raw_telemetry(intervals_zero, reported_loss_kwh=0.0), _meter_spec(0.1))
        self.assertEqual(rec_zero["overall_scientific_verdict"], "VERIFIED")

        # Control 6: tampered residual in balance.json contradicting frozen inputs -> CONTRADICTED.
        adm = self.arts.read_json(j_zero["admission_ref"], run_id=self.run["run_id"])
        tampered = dict(bal_ok)
        tampered["conservation_residual_kwh"] = 0.0
        tampered["status"] = "conserved"
        tampered_path = self.root / "tampered_balance.json"
        tampered_path.write_text(json.dumps(tampered), encoding="utf-8")
        ro_ctx = ReadOnlyVerifierContext(self.arts, self.run["run_id"])
        rec_tamper = assess(adm, {"balance.json": (tampered_path, "0" * 64)}, ro_ctx, registry=self.registry)
        self.assertEqual(rec_tamper["overall_scientific_verdict"], "CONTRADICTED")
        self.assertEqual(rec_tamper["consumption_eligibility"][0]["reason"], "output_contradicts_frozen_inputs")

        # Bonus Control 7: wrong verifier digest -> UNASSESSED (never falls back to p0).
        _, _, rec_bad_pin = self._run_pipeline(
            "bad_pin",
            _raw_telemetry(intervals_zero, reported_loss_kwh=0.0),
            _meter_spec(0.1),
            override_verifier={"id": "org.gx.meter_energy.conservation_verifier/2", "digest": "f" * 64},
        )
        self.assertEqual(rec_bad_pin["overall_scientific_verdict"], "UNASSESSED")
        self.assertEqual(rec_bad_pin["reason"], "verifier_load_or_pin_failed")

        # Bonus Control 8: missing digest pin -> UNASSESSED; receipt binding mismatch -> UNASSESSED; RO ctx blocks DB write.
        _, _, rec_no_pin = self._run_pipeline(
            "missing_pin",
            _raw_telemetry(intervals_zero, reported_loss_kwh=0.0),
            _meter_spec(0.1),
            override_verifier={"id": "org.gx.meter_energy.conservation_verifier/2"},
        )
        self.assertEqual(rec_no_pin["overall_scientific_verdict"], "UNASSESSED")
        self.assertEqual(rec_no_pin["reason"], "missing_verifier_digest_pin")
        self.assertFalse(hasattr(ro_ctx, "_artifacts"))
        ro_conn = sqlite3.connect(ro_ctx._db_uri, uri=True)
        try:
            with self.assertRaises(sqlite3.OperationalError):
                ro_conn.execute("INSERT INTO schema_meta(key,value) VALUES ('x','y')")
        finally:
            ro_conn.close()
        # Receipt binding mismatch (verifier returning receipt for another job_id/sha) -> UNASSESSED!
        from gx_core.v2.verifier import LoadedVerifier, VerifierContribution
        class _WrongReceiptReg:
            def load(self, vid, *, expected_digest=None):
                return LoadedVerifier(vid, "p", "1", expected_digest or "a" * 64, VerifierContribution(vid, "1", lambda **_kw: dict(rec_ok)))
        rec_wrong = assess(adm, {"balance.json": (tampered_path, "0" * 64)}, ro_ctx, registry=_WrongReceiptReg())  # type: ignore[arg-type]
        self.assertEqual(rec_wrong["overall_scientific_verdict"], "UNASSESSED")
        self.assertEqual(rec_wrong["reason"], "verifier_receipt_binding_mismatch")
        # Duplicate/conflicting published_outputs row in receipt -> rejected as UNASSESSED!
        dup_rec = dict(rec_ok)
        dup_rec["job_id"] = adm["job_id"]
        dup_rec["published_outputs"] = [
            {"output_name": "balance.json", "sha256": "1" * 64},
            {"output_name": "balance.json", "sha256": "0" * 64},
        ]
        class _DupReceiptReg:
            def load(self, vid, *, expected_digest=None):
                return LoadedVerifier(vid, "p", "1", expected_digest or "a" * 64, VerifierContribution(vid, "1", lambda **_kw: dict(dup_rec)))
        rec_dup = assess(adm, {"balance.json": (tampered_path, "0" * 64)}, ro_ctx, registry=_DupReceiptReg())  # type: ignore[arg-type]
        self.assertEqual(rec_dup["overall_scientific_verdict"], "UNASSESSED")
        self.assertEqual(rec_dup["reason"], "verifier_receipt_binding_mismatch")

        # Bonus Control 9: TOCTOU tamper during/after prepare_file cannot produce false VERIFIED.
        orig_prep = self.arts.prepare_file

        def tamper_hook(src_path: Path):
            prep = orig_prep(src_path)
            if src_path.name == "balance.json":
                txt = src_path.read_text(encoding="utf-8")
                src_path.write_text(txt.replace("-4.0", "-9.0"), encoding="utf-8")
            return prep

        self.arts.prepare_file = tamper_hook  # type: ignore[method-assign]
        try:
            _, bal_toctou, rec_toctou = self._run_pipeline(
                "toctou_after_prep", _raw_telemetry(intervals_gap4, reported_loss_kwh=0.0), _meter_spec(5.0)
            )
            # Installed blob is untouched -4.0, verified directly from immutable blob (never mutated staging!).
            self.assertEqual(bal_toctou["conservation_residual_kwh"], -4.0)
            self.assertEqual(rec_toctou["overall_scientific_verdict"], "VERIFIED")
        finally:
            self.arts.prepare_file = orig_prep  # type: ignore[method-assign]

        # Bonus Control 10: upstream multi-output misbinding refused at submit (ZERO dispatch) & ambiguous multi-seq refused!
        rid = self.run["run_id"]
        res_up = resolve_policy("emit-two@1", base_resources={"cpu_threads": 1, "wall_seconds": 10, "memory_mib": 128})
        emit_code = (
            "import json,pathlib,sys; d=pathlib.Path(sys.argv[1]); "
            "d.joinpath('strict.json').write_text(json.dumps({'v':1})); "
            "d.joinpath('loose.json').write_text(json.dumps({'v':5}))"
        )
        j_up = self.engine.submit(BoundCall(
            run_id=rid, op_id="emit_two", capability_version="emit-two@1",
            argv_template=["{env.python}", "-c", emit_code, "{out.dir}"],
            inputs=[], resolved=res_up, science_key=compute_science_key("emit-two@1", code_closure="e2", inputs=[]),
            budget_ref="b-meter", expected_outputs=["strict.json", "loose.json"],
        ))
        self.engine.launch(j_up["job_id"])
        j_up_done = self.engine.wait(j_up["job_id"], timeout_seconds=15.0)
        self.assertEqual(j_up_done["status"], "SUCCEEDED")
        up_outs = self.arts.read_json(j_up_done["completion_ref"], run_id=rid)["outputs"]
        # Misbinding loose_ref under output='strict.json' MUST raise SchemaInvalid with or without source_ref!
        for src_arg in (j_up_done["job_id"], None, "gxj_nonexistent"):
            with self.assertRaises(SchemaInvalid):
                self.engine.submit(BoundCall(
                    run_id=rid, op_id=f"misbound_{src_arg}", capability_version="use@1",
                    argv_template=["{env.python}", "-c", "pass", "{in.spec}"],
                    inputs=[NamedInputEdge("spec", up_outs["loose.json"]["artifact_ref"], output="strict.json", seq=0, source_ref=src_arg)],
                    resolved=res_up, science_key="sk-bad", budget_ref="b-meter",
                ))
        # Placeholder collision (`samples` seq 0 vs literal role `samples.0` seq 1) refused in BOTH orders!
        e_a = NamedInputEdge("samples", up_outs["strict.json"]["artifact_ref"], output="strict.json", seq=0)
        e_b = NamedInputEdge("samples.0", up_outs["loose.json"]["artifact_ref"], output="loose.json", seq=1)
        for pair in ([e_a, e_b], [e_b, e_a]):
            with self.assertRaises(SchemaInvalid):
                self.engine.submit(BoundCall(
                    run_id=rid, op_id="col_test", capability_version="use@1",
                    argv_template=["{env.python}", "-c", "pass", "{in.samples}", "{in.samples.0}"],
                    inputs=pair, resolved=res_up, science_key="sk-col", budget_ref="b-meter",
                ))
        # Swapping entry_script on same op_id (attempt 1 OR attempt 2) MUST raise IdempotencyConflict!
        j_es = self.engine.submit(BoundCall(
            run_id=rid, op_id="es_idem", capability_version="use@1",
            argv_template=["{env.python}", "-c", "import pathlib,sys; pathlib.Path(sys.argv[1],'x.txt').write_text('1')", "{out.dir}"],
            inputs=[], resolved=res_up, science_key="sk-es", budget_ref="b-meter", entry_script="script_a.py",
        ))
        with self.assertRaises(IdempotencyConflict):
            self.engine.submit(BoundCall(
                run_id=rid, op_id="es_idem", capability_version="use@1",
                argv_template=["{env.python}", "-c", "import pathlib,sys; pathlib.Path(sys.argv[1],'x.txt').write_text('1')", "{out.dir}"],
                inputs=[], resolved=res_up, science_key="sk-es", budget_ref="b-meter", entry_script="script_b.py",
            ))
        self.engine.launch(j_es["job_id"])
        self.engine.wait(j_es["job_id"], timeout_seconds=15.0)
        with self.assertRaises(IdempotencyConflict):
            self.engine.submit(BoundCall(
                run_id=rid, op_id="es_idem", capability_version="use@1",
                argv_template=["{env.python}", "-c", "import pathlib,sys; pathlib.Path(sys.argv[1],'x.txt').write_text('1')", "{out.dir}"],
                inputs=[], resolved=res_up, science_key="sk-es", budget_ref="b-meter", entry_script="script_b.py",
            ), attempt_id=2)
        # Ambiguous multi-seq role `{in.s}` MUST raise SchemaInvalid, while `{in.s.0}`/`{in.s.1}` succeeds!
        with self.assertRaises(SchemaInvalid):
            self.engine.submit(BoundCall(
                run_id=rid, op_id="ambig_seq", capability_version="use@1",
                argv_template=["{env.python}", "-c", "pass", "{in.s}", "{in.s}"],
                inputs=[
                    NamedInputEdge("s", up_outs["strict.json"]["artifact_ref"], output="strict.json", seq=0, source_ref=j_up_done["job_id"]),
                    NamedInputEdge("s", up_outs["loose.json"]["artifact_ref"], output="loose.json", seq=1, source_ref=j_up_done["job_id"]),
                ],
                resolved=res_up, science_key="sk-amb", budget_ref="b-meter",
            ))
        # Re-submitting same op_id with altered verifier digest raises IdempotencyConflict, and retry altering science_key raises IdempotencyConflict!
        j_ok = self.engine.submit(BoundCall(
            run_id=rid, op_id="ver_idem", capability_version="use@1",
            argv_template=["{env.python}", "-c", "import pathlib,sys; pathlib.Path(sys.argv[1],'x.txt').write_text('1')", "{out.dir}"],
            inputs=[NamedInputEdge("s", up_outs["strict.json"]["artifact_ref"], output="strict.json", seq=0, source_ref=j_up_done["job_id"])],
            resolved=res_up, science_key="sk-ok", budget_ref="b-meter",
            verifier={"id": "org.gx.meter_energy.conservation_verifier/2", "digest": "a" * 64},
        ))
        with self.assertRaises(IdempotencyConflict):
            self.engine.submit(BoundCall(
                run_id=rid, op_id="ver_idem", capability_version="use@1",
                argv_template=["{env.python}", "-c", "import pathlib,sys; pathlib.Path(sys.argv[1],'x.txt').write_text('1')", "{out.dir}"],
                inputs=[NamedInputEdge("s", up_outs["strict.json"]["artifact_ref"], output="strict.json", seq=0, source_ref=j_up_done["job_id"])],
                resolved=res_up, science_key="sk-ok", budget_ref="b-meter",
                verifier={"id": "org.gx.meter_energy.conservation_verifier/2", "digest": "b" * 64},
            ))
        self.engine.launch(j_ok["job_id"])
        self.engine.wait(j_ok["job_id"], timeout_seconds=15.0)
        with self.assertRaises(IdempotencyConflict):
            self.engine.submit(BoundCall(
                run_id=rid, op_id="ver_idem", capability_version="use@1",
                argv_template=["{env.python}", "-c", "import pathlib,sys; pathlib.Path(sys.argv[1],'x.txt').write_text('1')", "{out.dir}"],
                inputs=[NamedInputEdge("s", up_outs["loose.json"]["artifact_ref"], output="loose.json", seq=0, source_ref=j_up_done["job_id"])],
                resolved=res_up, science_key="sk-changed", budget_ref="b-meter",
                verifier={"id": "org.gx.meter_energy.conservation_verifier/2", "digest": "a" * 64},
            ), attempt_id=2)

        # Verify ZERO p0 and ZERO bio libraries loaded in sys.modules!
        self.assertEqual([k for k in sys.modules if k.startswith("gx_core.p0")], [])
        self.assertEqual(
            [k for k in sys.modules if any(t in k.lower() for t in ("gemmi", "biopython", "rdkit", "gx_bio", "torch", "jax"))],
            [],
        )


if __name__ == "__main__":
    unittest.main()
