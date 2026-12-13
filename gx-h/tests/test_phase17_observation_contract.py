"""C3 observation identity from an installed method's declaration, independent of graph ownership."""
from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from gx_core.capabilities import manifest, registry
from gx_core.domain import ids
from gx_core.errors import SchemaInvalid
from gx_core.p0 import capability_views, observation_contract, observation_equivalence, scientific_readings, unit_vocabulary
from gx_core.persistence import store
from tests import test_v62_outputs as fixtures
from tests.test_v62_outputs import FIXTURE


def series(**updates):
    doc = json.loads((FIXTURE / "series.json").read_bytes())
    method = doc["manifest"]
    method["entry"]["argv_template"].extend(["{param.win}", "{param.solver}"])
    method["parameter_defaults"] = {"win": 3600, "solver": "sum"}
    method["outputs"][0]["metric_specs"] = {"average": dict(
        op="decimal/1", reader="json/1", pointer="/value", places=3, unit="K",
        quantity_kind="temperature", observable="series.temperature.mean@1",
        conditions={"window_s": {"param": "win"}}, scope={"window_s": "/window_s"}) | updates}
    doc["entry_script"] = dict(path=method["source"]["path"].removeprefix("{harness}/"),
                               sha256=ids.sha256_of_file(FIXTURE / "measure.py"), artifact_ref="gxa_fixture")
    return doc


def metric(method):
    return method["outputs"][0]["metric_specs"]["average"]


class ManifestContract(unittest.TestCase):
    def test_install_and_reopen_reads_the_registered_manifest_after_source_removal(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = tmp / "gx.db"
        with tempfile.TemporaryDirectory(dir=tmp) as source:
            package = Path(source) / "instrument-series"
            shutil.copytree(FIXTURE, package)
            declaration = package / "series.json"
            doc = json.loads(declaration.read_bytes())
            doc["manifest"]["outputs"][0]["metric_specs"] = {
                "value": dict(op="decimal/1", pointer="/value", reader="json/1", places=3,
                              unit="1", quantity_kind="scalar", observable="series.mean@1", conditions={})}
            declaration.write_text(json.dumps(doc))
            with closing(store.open_store(path)) as conn, patch.object(fixtures, "FIXTURE", package):
                fixtures.start_series_goal(self, conn, tmp)
        with closing(store.open_store(path)) as conn:
            registered = registry.candidate(conn, fixtures.METHOD)
        descriptor = observation_contract.describe(registered["manifest"], {})
        self.assertEqual(descriptor["observable"], "series.mean@1")
        self.assertEqual(descriptor["conditions"], {})

    def test_manifest_admission_preserves_definition_in_content_digest(self):
        bundle = series()
        admitted = manifest.require_valid(bundle)
        self.assertEqual(metric(admitted["manifest"]), metric(bundle["manifest"]))
        for change in ({"observable": "series.temperature.max@1"}, {"conditions": {}}):
            self.assertNotEqual(manifest.content_sha256(bundle), manifest.content_sha256(series(**change)))

    def test_bad_observable_or_condition_bindings_fail_at_manifest_admission(self):
        for bad in ("series.mean", "@1", " ", "series.mean@", "series. mean@1", 1, None):
            with self.subTest(observable=bad), self.assertRaisesRegex(SchemaInvalid, "observable"):
                manifest.require_valid(series(observable=bad))
        for bad in (None, [], {"": {"const": 1}}, {"win": {}}, {"win": {"param": []}},
                    {"win": {"param": "not_in_argv"}}, {"win": {"param": "win", "const": 2}},
                    {"win": {"constant": 1}}, {"win": {"const": None}}, {"win": {"const": [1, None]}},
                    {"win": {"const": float("nan")}}):
            with self.subTest(conditions=bad), self.assertRaisesRegex(SchemaInvalid, "conditions"):
                manifest.require_valid(series(conditions=bad))

    def test_legacy_and_partial_declarations_do_not_force_equivalence(self):
        for drop in (("observable", "conditions"), ("conditions",)):
            bundle = series()
            for key in drop:
                metric(bundle["manifest"]).pop(key)
            self.assertEqual(manifest.bundle_problems(bundle), [])


class SignedScale(unittest.TestCase):
    def setUp(self):
        self.pin = ("org.gx.instrument-series", "7.2.0")
        self.grant = dict(capability_version=fixtures.METHOD, plugin=dict(id=self.pin[0], version=self.pin[1]))
        self.wrong = dict(self.grant, plugin=dict(id=self.pin[0], version="7.2.1"))
        self.spec = dict(capability=fixtures.METHOD)
        self.method = series(unit="sensor_ticks")["manifest"]
        metric(self.method).pop("quantity_kind")
        self.enterContext(patch.dict(unit_vocabulary.SIGNED_METRICS,
                                     {(*self.pin, "average"): ("sensor_ticks", "K", "temperature")}))
        self.latest = self.enterContext(patch.object(capability_views, "latest"))
        self.latest.return_value = {"catalog": [dict(self.wrong, capability_version="other@1"), self.grant]}

    def test_goal_and_module_resolve_the_same_scale_as_publication_and_dispatch(self):
        for local in (None, {"descriptor": self.grant}):
            with self.subTest(local=bool(local)):
                if local:
                    self.latest.return_value = {"catalog": [self.wrong]}
                provider = observation_equivalence._provider(None, "run", self.spec, local)
                self.assertEqual(provider, self.pin)
                admission = {"module_capability" if local else "goal_capability": self.grant}
                published = scientific_readings.published_scales(
                    self.method["outputs"][0], scientific_readings.provider(admission))["metrics"]["average"]
                definition = observation_contract.describe(self.method, {}, plugin=provider)
                self.assertEqual((definition["unit"], definition["kind"]), ("K", "temperature"))
                self.assertEqual((published["comparison_unit"], published["quantity_kind"]), ("K", "temperature"))
                proof = dict(definition=definition, sources={"readings": "source"}, manifest_sha256="pinned")
                view = dict(manifest=self.method, manifest_sha256="pinned")
                observation_equivalence.check_dispatch(None, "run", dict(self.spec, observation_match=proof),
                                                        view, proof["sources"], {}, local)

    def test_missing_or_different_grant_never_inherits_a_signed_scale(self):
        for revision, local in ((None, None), ({"catalog": [self.wrong]}, None),
                                ({"catalog": [dict(self.grant, capability_version="other@1")]}, None),
                                ({"catalog": [self.grant]}, {"descriptor": self.wrong}),
                                ({"catalog": [self.grant]}, {"descriptor": {"capability_version": fixtures.METHOD}})):
            with self.subTest(revision=revision, local=local):
                self.latest.return_value = revision
                provider = observation_equivalence._provider(None, "run", self.spec, local)
                self.assertIsNone(observation_contract.describe(self.method, {}, plugin=provider))

    def test_sealed_grant_drift_rejects_before_reading_a_result(self):
        proof = dict(definition=observation_contract.describe(self.method, {}, plugin=self.pin),
                     sources={"readings": "source"}, manifest_sha256="pinned")
        admission = dict(run_id="run", capability={"sha256": "pinned"}, parameters={"win": 3600},
                         inputs=[dict(role="readings", artifact_ref="source")],
                         output_declarations=self.method["outputs"])
        for grant, expected in ((self.grant, None), (self.wrong, "observation_scale_changed"),
                                (None, "observation_scale_changed")):
            sealed = dict(admission=dict(admission, goal_capability=grant), completion=None)
            with self.subTest(grant=grant), patch.object(observation_equivalence.execution, "read_manifest",
                                                       return_value=sealed):
                self.assertEqual(observation_equivalence._check_job(None, "run", proof, "job", reference=True),
                                 expected)


class ConditionResolution(unittest.TestCase):
    def setUp(self):
        self.describe = observation_contract.describe
        self.compare = observation_contract.compare
        self.base = series()["manifest"]

    def test_default_matches_constant_unrelated_solver_and_local_names_are_ignored(self):
        other = series(conditions={"window_s": {"const": 3600}})["manifest"]
        other["outputs"][0].update(name="other.json", metric_specs={"other_metric": metric(other)})
        before = deepcopy(self.base)
        left = self.describe(self.base, {"solver": "fft"})
        right = self.describe(other, {"win": 86400})
        self.assertEqual(left, dict(output_name="mean.json", metric_id="average",
                                    observable="series.temperature.mean@1", unit="K", kind="temperature",
                                    conditions={"window_s": 3600}, scope={"window_s": "/window_s"},
                                    source_roles=["readings"]))
        self.assertEqual(self.compare(left, right), ("equivalent", None))
        self.assertEqual(self.compare(self.describe(self.base, {"win": 86400}), right),
                         ("incompatible", "conditions"))
        self.assertEqual(self.base, before)
        self.assertEqual(json.loads(json.dumps(left, allow_nan=False)), left)

    def test_explicit_empty_conditions_and_typed_values(self):
        def read(value):
            return self.describe(series(conditions=value)["manifest"], {})
        empty = read({})
        self.assertEqual(self.compare(empty, empty), ("equivalent", None))
        for left, right in ((True, 1), ("1", 1), ([True], [1])):
            a, b = (read({"k": {"const": v}}) for v in (left, right))
            self.assertEqual(self.compare(a, b), ("incompatible", "conditions"))
            self.assertEqual(self.compare(empty, a), ("incompatible", "conditions"))

    def test_same_unit_different_statistic_or_version_and_different_scale(self):
        base = self.describe(self.base, {})
        for changes, reason in (({"observable": "series.temperature.max@1"}, "observable"),
                                ({"observable": "series.temperature.mean@2"}, "observable"),
                                ({"quantity_kind": "temperature_difference"}, "kind")):
            self.assertEqual(self.compare(base, self.describe(series(**changes)["manifest"], {})),
                             ("incompatible", reason))
        angles = [self.describe(series(unit=u, quantity_kind="angle")["manifest"], {}) for u in ("deg", "rad")]
        self.assertEqual(self.compare(*angles), ("incompatible", "unit"))

    def test_missing_definitions_ambiguous_metrics_and_unresolved_conditions_are_unknown(self):
        for key in ("observable", "conditions", "quantity_kind", "unit"):
            method = deepcopy(self.base)
            metric(method).pop(key)
            self.assertIsNone(self.describe(method, {}))
        for key in ("source_roles", "name"):
            method = deepcopy(self.base)
            method["outputs"][0].pop(key)
            self.assertIsNone(self.describe(method, {}))
        for alternate in (0, 1):
            method = deepcopy(self.base)
            method["outputs"][alternate].setdefault("metric_specs", {})["extra"] = dict(metric(method))
            self.assertIsNone(self.describe(method, {}))
        self.assertIsNone(self.describe(series(unit="not_a_unit_123")["manifest"], {}))
        self.base["parameter_defaults"].pop("win")
        for value in ({}, {"win": None}, {"win": float("inf")}):
            self.assertIsNone(self.describe(self.base, value))
        self.assertEqual(self.compare(None, None), ("unknown", "contract"))

    def test_scale_resolves_vocabulary_but_two_unknown_fields_never_match(self):
        method = series(unit="records")["manifest"]
        metric(method).pop("quantity_kind")
        descriptor = self.describe(method, {})
        self.assertEqual((descriptor["unit"], descriptor["kind"]), ("1", "count"))
        for key in ("observable", "unit", "kind", "conditions"):
            for invalid in (None, ""):
                incomplete = descriptor | {key: invalid}
                self.assertEqual(self.compare(incomplete, incomplete), ("unknown", key))

    def test_duplicate_output_name_cannot_bind_a_unique_artifact(self):
        self.base["outputs"][1]["name"] = self.base["outputs"][0]["name"]
        self.assertIsNone(self.describe(self.base, {}))

    def test_description_does_not_share_mutable_condition_values_or_scope(self):
        method = series(conditions={"indices": {"const": [1, 3]}})["manifest"]
        before = deepcopy(method)
        descriptor = self.describe(method, {})
        descriptor["conditions"]["indices"].append(5)
        descriptor["scope"].clear()
        descriptor["source_roles"].clear()
        self.assertEqual(method, before)
