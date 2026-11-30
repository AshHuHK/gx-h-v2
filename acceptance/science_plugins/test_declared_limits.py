"""Every installed method's GPU declaration must be admissible against the station's limits.

Measured gap this closes. On 2026-11-30 `af3-fold` declared `wall_seconds` 1800 while
`gpu.max_wall_minutes` was 20, and `jobs/tools.py:275` compares
`resources["wall_seconds"] > int(limits["max_wall_minutes"]) * 60` with a strict `>`. The
method was therefore never admissible. Nothing said so. `plugin verify` was green, the
manifest schema was green, `gx-p0 start` returned a run id, and the node sat at `PENDING`
with `job_id` null for thirty-five minutes until the acceptance test hit its own deadline.
The diagnosis cost most of an hour and the first two hypotheses blamed another tenant's job
on the shared card.

The defect is drift between two files that no single layer reads together: a method manifest
under `plugins/installed/`, and `config/limits.json`. This gate reads both and reports every
method whose declaration the station's own ceilings would refuse.

WHAT THIS GATE CANNOT DO. It compares declarations against the limits file. It cannot catch a
defect in the admission rules themselves -- if the comparison at `jobs/tools.py:275` or
`jobs/runner.py:316` were wrong, or a third site appeared with a different rule, every test
here would still pass. It also says nothing about whether a declaration describes the process:
a capability that declares 16384 MiB and takes 62 GiB is invisible here, and was in fact
invisible to every layer until someone measured it (see `gpu.max_self_memory_mib_note`). The
only defence against both is a real Job receipt read against the whole declaration.

It also deliberately does NOT require a minimum margin. It prints the margins instead. A
zero-margin declaration is a real fact the operator should see -- 1800 s against a 1800 s
ceiling is admissible only because the comparison is strict -- but inventing a required
headroom would mean inventing a number, which is the same error as the declaration that
caused the stall, pointed the other way.
"""
import copy
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "gx-h"))

from gx_core import config  # noqa: E402

INSTALLED = ROOT / "gx-h/plugins/installed"
SWITCH = "gpu_jobs"


def installed_methods():
    """Every method manifest on disk, as (relative path, document) pairs."""
    rows = []
    for path in sorted(INSTALLED.glob("*/*/methods/*.json")):
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as bad:
            raise AssertionError(f"{path.relative_to(ROOT)} is not readable JSON: {bad}")
        if isinstance(document.get("manifest"), dict):
            rows.append((path.relative_to(ROOT), document["manifest"]))
    return rows


def gpu_findings(resources, *, limits, scope_declared):
    """The refusals the station's GPU ceilings produce for one method's resources.

    The ceilings come from `config.gpu_limits()` and the scope question is answered by
    `config.scope_permitted`, which exists precisely because that rule is asked at five gates
    and a rule copied five times drifts. The two numeric comparisons are restated here, with
    the same strict `>` as `jobs/tools.py:275` and `jobs/runner.py:316`; see the module
    docstring for what that restatement cannot protect against.
    """
    gpu = resources.get("gpu")
    if not isinstance(gpu, dict):
        return [], {}
    wall_ceiling = int(limits["max_wall_minutes"]) * 60
    memory_ceiling = int(limits["max_self_memory_mib"])
    wall = resources.get("wall_seconds")
    need = gpu.get("memory_mib")
    findings = []
    if isinstance(need, int) and need > memory_ceiling:
        findings.append(f"declares {need} MiB, above gpu.max_self_memory_mib {memory_ceiling}")
    if isinstance(wall, int) and wall > wall_ceiling:
        findings.append(f"declares wall_seconds {wall}, above gpu.max_wall_minutes "
                        f"{limits['max_wall_minutes']} ({wall_ceiling} s)")
    if not config.scope_permitted(scope_declared, gpu.get("scope")):
        findings.append(f"declares scope {gpu.get('scope')!r}, which switch {SWITCH} does not "
                        f"permit (it allows {config.scope_text(scope_declared)})")
    margins = {
        "wall_margin_seconds": None if not isinstance(wall, int) else wall_ceiling - wall,
        "memory_margin_mib": None if not isinstance(need, int) else memory_ceiling - need,
    }
    return findings, margins


class DeclaredLimits(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.limits = config.gpu_limits()
        self.scope_declared = config.switch_scope(SWITCH)

    def test_no_installed_method_declares_past_the_station_gpu_limits(self):
        """The drift check, and the margin table the operator should be able to read."""
        rows, refused = [], {}
        for path, manifest in installed_methods():
            resources = manifest.get("resources") or {}
            if not isinstance(resources.get("gpu"), dict):
                continue
            findings, margins = gpu_findings(resources, limits=self.limits,
                                             scope_declared=self.scope_declared)
            # Two installed versions of one plugin legitimately offer the same capability_id,
            # so the provider is carried here: otherwise the table shows two identical rows
            # and a reader cannot tell which manifest a refusal belongs to.
            provider = "/".join(path.parts[-4:-2])
            rows.append((manifest.get("capability_id", "?"), provider, resources, margins,
                         findings, path))
            if findings:
                refused[str(path)] = findings

        self.assertTrue(rows, f"no GPU method manifests were found under {INSTALLED}; this gate "
                              f"would pass vacuously, which is worse than failing")
        ceiling = int(self.limits["max_wall_minutes"]) * 60
        print(f"\n  gpu.max_wall_minutes {self.limits['max_wall_minutes']} ({ceiling} s), "
              f"gpu.max_self_memory_mib {self.limits['max_self_memory_mib']}, "
              f"switch {SWITCH} scope {config.scope_text(self.scope_declared)}")
        print(f"  {'capability':34s} {'provider':42s} {'wall':>6s} {'margin':>8s} "
              f"{'gpu MiB':>8s} {'margin':>9s}  scope")
        for capability, provider, resources, margins, findings, _path in sorted(rows):
            flag = "  <-- REFUSED" if findings else ("  <-- zero margin" if
                                                    margins["wall_margin_seconds"] == 0 else "")
            print(f"  {capability:34s} {provider:42s} {resources.get('wall_seconds'):>6} "
                  f"{margins['wall_margin_seconds']:>8} {resources['gpu'].get('memory_mib'):>8} "
                  f"{margins['memory_margin_mib']:>9}  {resources['gpu'].get('scope')}{flag}")

        self.assertEqual(refused, {},
                         "these installed methods declare resources the station's own GPU "
                         "ceilings refuse, so their nodes will sit at PENDING with job_id null "
                         "rather than being told the rule they broke")

    def test_a_wall_one_second_over_the_ceiling_is_reported(self):
        """The negative control. A gate that cannot fail protects nothing."""
        ceiling = int(self.limits["max_wall_minutes"]) * 60
        planted = {"cpu_threads": 2, "wall_seconds": ceiling + 1,
                   "memory_mib": 32768, "gpu": {"scope": "fold_orthogonal", "memory_mib": 16384}}
        findings, margins = gpu_findings(planted, limits=self.limits,
                                         scope_declared=self.scope_declared)
        self.assertTrue(any("max_wall_minutes" in text for text in findings),
                        f"a wall of {ceiling + 1} s against a {ceiling} s ceiling was not "
                        f"reported: {findings}")
        self.assertEqual(margins["wall_margin_seconds"], -1, margins)

    def test_a_wall_exactly_at_the_ceiling_is_admissible(self):
        """The other direction, and the boundary this station actually sits on.

        Both enforcement sites use a strict `>`, so a declaration equal to the ceiling is
        admitted. Two installed methods rely on that today. If this test ever fails, the
        comparison became `>=` somewhere and those two methods have silently stopped being
        admissible -- which is the stall this whole file exists for.
        """
        ceiling = int(self.limits["max_wall_minutes"]) * 60
        planted = {"cpu_threads": 2, "wall_seconds": ceiling,
                   "memory_mib": 32768, "gpu": {"scope": "fold_orthogonal", "memory_mib": 16384}}
        findings, margins = gpu_findings(planted, limits=self.limits,
                                         scope_declared=self.scope_declared)
        self.assertEqual(findings, [], f"a wall exactly at the {ceiling} s ceiling must stay "
                                       f"admissible under a strict comparison: {findings}")
        self.assertEqual(margins["wall_margin_seconds"], 0, margins)

    def test_a_memory_declaration_over_max_self_is_reported(self):
        """The same control on the other numeric ceiling."""
        ceiling = int(self.limits["max_self_memory_mib"])
        planted = {"cpu_threads": 2, "wall_seconds": 600, "memory_mib": 32768,
                   "gpu": {"scope": "fold_orthogonal", "memory_mib": ceiling + 1}}
        findings, _margins = gpu_findings(planted, limits=self.limits,
                                          scope_declared=self.scope_declared)
        self.assertTrue(any("max_self_memory_mib" in text for text in findings),
                        f"{ceiling + 1} MiB against a {ceiling} MiB ceiling was not reported: "
                        f"{findings}")

    def test_a_scope_outside_the_switch_is_reported(self):
        """The scope rule, asked through the station's own helper rather than restated.

        The declared scope is supplied here rather than read from the switch, because this
        station's switch declares no limit (`None` permits everything) and a control that
        cannot fire proves nothing. What is being checked is that this gate routes the
        question through `config.scope_permitted` and reports its answer.
        """
        planted = {"cpu_threads": 2, "wall_seconds": 600, "memory_mib": 32768,
                   "gpu": {"scope": "generative_protein_design", "memory_mib": 16384}}
        findings, _margins = gpu_findings(planted, limits=self.limits,
                                          scope_declared=["fold_orthogonal"])
        self.assertTrue(any("does not \npermit" in text or "does not permit" in text
                            for text in findings),
                        f"a scope outside the switch's declared list was not reported: "
                        f"{findings}")
        # And the permitted direction, so the control is not one-sided.
        allowed = copy.deepcopy(planted)
        allowed["gpu"]["scope"] = "fold_orthogonal"
        findings, _margins = gpu_findings(allowed, limits=self.limits,
                                          scope_declared=["fold_orthogonal"])
        self.assertEqual(findings, [], f"a permitted scope must not be reported: {findings}")


if __name__ == "__main__":
    unittest.main()
