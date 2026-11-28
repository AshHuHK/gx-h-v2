"""Every installed method manifest must satisfy the schema Run admission applies.

Measured gap this closes. `plugin verify` loads a plugin and reports its contributions, and
all six science plugins passed it. It does not validate the method manifest against
`contracts/bundles.json`; Run admission does, through
`capabilities.manifest.require_valid`. So a manifest can install cleanly, verify cleanly, and
then refuse the first Goal that tries to use it.

That is what happened. Five manifests carried `method_card.applicable_domain` as prose where
the schema says `object?`, and three set an output's `nature` to `observation`, which is not
in the `output_nature` enum (`observed`, `analysis`, `model_prediction`). None of it surfaced
until a Run was started, and it surfaced as `SCHEMA_INVALID` from `gx-p0 start` -- at which
point the GPU budget had already been granted and the diagnosis looked like a harness fault.

So the suite checks the same table admission checks, rather than trusting that verify covered
it.

One subtlety worth keeping. `bundle_problems` run against a manifest file as it sits on disk
reports `$.entry_script: expected ScriptRef (an object), got str`, and it reports that for
every manifest in this release including ones that have driven real Jobs. The plugin loader
builds the ScriptRef before validating, so the raw file legitimately carries a string there.
Filtering that one finding is therefore correct; filtering anything else would be hiding a
defect. The filter is narrow and named, and `test_the_filter_does_not_hide_other_findings`
plants a different defect to prove the check still fires.
"""
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "gx-h"))

from gx_core.capabilities.manifest import bundle_problems  # noqa: E402
from gx_core.p0.v621_metrics import definition_errors  # noqa: E402

INSTALLED = ROOT / "gx-h/plugins/installed"
# The loader supplies this before validating, so a string in the file is not a defect.
LOADER_SUPPLIED = "$.entry_script"


def real_problems(document: dict) -> list[str]:
    """Both layers admission applies, not just the first.

    There are two, and checking only one gives exactly the false confidence that `plugin
    verify` gave: `capabilities.manifest.bundle_problems` validates the bundle shape, and
    `p0.v621_metrics.definition_errors` validates each output's metric declarations. The
    second is what caught `metric_specs: {}` on a log output -- an ABSENT metric_specs is
    accepted, an EMPTY one is refused, because the check requires between one and 32 named
    metrics. The explicit-empty form was the only shape that failed, and the first layer
    reported nothing about it.
    """
    problems = [problem for problem in bundle_problems(document)
                if not problem.startswith(LOADER_SUPPLIED)]
    for position, output in enumerate(document.get("manifest", {}).get("outputs") or []):
        if "metric_specs" in output:
            problems += [f"outputs[{position}]: {error}"
                         for error in definition_errors(output["metric_specs"])]
    return problems


def manifests() -> list[Path]:
    return sorted(INSTALLED.glob("*/*/methods/*.json"))


class ManifestSchema(unittest.TestCase):
    def test_every_capability_bundle_satisfies_the_admission_schema(self):
        """Every document that IS a capability manifest bundle must satisfy the schema.

        The population is the documents carrying a ``manifest`` field. This release also
        installs two MCP-style method documents under org.gx.yeast-enzyme-evidence which have
        no ``manifest`` field at all and carry their own ``mcp_*`` and ``blastp`` keys; the
        validator's own first complaint about them is that the required field is missing, so
        they are not bundles and this schema does not govern them. 50 of the 52 installed
        documents are bundles and all of them are checked.

        Scoping this to "bundles" rather than "everything" is deliberate. The first version
        asserted the schema over every installed document and failed on those two, which
        would have made a true statement about this work into a false statement about someone
        else's.
        """
        found = manifests()
        self.assertTrue(found, f"no method manifests under {INSTALLED}")
        broken, bundles = {}, 0
        for path in found:
            try:
                document = json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError as bad:
                broken[path.relative_to(ROOT).as_posix()] = [f"not JSON: {bad}"]
                continue
            if not isinstance(document.get("manifest"), dict):
                continue
            bundles += 1
            problems = real_problems(document)
            if problems:
                broken[path.relative_to(ROOT).as_posix()] = problems
        self.assertGreaterEqual(bundles, 6, "the science plugins alone contribute six bundles; "
                                            "a population this small means the glob is wrong "
                                            "and the check is passing vacuously")
        self.assertEqual(broken, {},
                         "These install and verify but Run admission will refuse them with "
                         f"SCHEMA_INVALID: {json.dumps(broken, indent=2)}")

    def test_the_filter_does_not_hide_other_findings(self):
        """The other direction: a planted defect must still be reported.

        A filtered check that can no longer fail is worse than no check, because it reads as
        coverage.
        """
        sample = json.loads(manifests()[0].read_text(encoding="utf-8"))
        self.assertEqual(real_problems(sample), [], "pick a clean manifest for this fixture")

        # The exact two shapes that got past verify and died at admission.
        prose = json.loads(json.dumps(sample))
        prose["manifest"]["method_card"]["applicable_domain"] = "a sentence, not an object"
        self.assertTrue(real_problems(prose),
                        "a prose applicable_domain must still be reported")

        nature = json.loads(json.dumps(sample))
        if nature["manifest"].get("outputs"):
            nature["manifest"]["outputs"][0]["nature"] = "observation"
            self.assertTrue(real_problems(nature),
                            "an output nature outside the enum must still be reported")

        # The second layer, which the first says nothing about.
        empty = json.loads(json.dumps(sample))
        if empty["manifest"].get("outputs"):
            empty["manifest"]["outputs"][0]["metric_specs"] = {}
            self.assertTrue(real_problems(empty),
                            "an empty metric_specs must still be reported: it is accepted by "
                            "the bundle check and refused by the metric check, which is why "
                            "both layers are run")

    def test_the_filtered_finding_is_the_one_it_claims_to_be(self):
        """The exemption is tied to its population, not to a prefix that drifts.

        If the loader ever stops supplying entry_script, every manifest that declares one
        would carry a real defect this filter would swallow. So the filter is only correct
        while the finding is universal among manifests that declare a string entry_script,
        and that is asserted rather than assumed.

        The population matters and was wrong on the first attempt: this release has 50
        manifests with a string entry_script and 2 with none at all, and the earlier form of
        this test demanded the finding from all 52. Manifests that run no script legitimately
        do not produce it, so the check names the population instead of loosening.
        """
        declaring, reported = 0, 0
        for path in manifests():
            document = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(document.get("entry_script"), str):
                continue
            declaring += 1
            if any(p.startswith(LOADER_SUPPLIED)
                   for p in bundle_problems(document)):
                reported += 1
        self.assertTrue(declaring, "no manifest declares a string entry_script, so the "
                                   "exemption has no population and should be removed")
        self.assertEqual(reported, declaring,
                         f"{LOADER_SUPPLIED} is reported for {reported} of {declaring} "
                         "manifests that declare a string entry_script. It is therefore not a "
                         "uniform loader artifact any more, and filtering it would hide a real "
                         "defect in the ones that do report it")


if __name__ == "__main__":
    unittest.main()
