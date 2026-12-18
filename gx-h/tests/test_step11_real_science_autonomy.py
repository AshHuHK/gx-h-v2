"""Step 11 (Post-Stage 2C) Real-Science Autonomy, Fix A (archival-molecule-qc@1.1.0),
Fix B (record-method-builder@1.1.0 spec-as-data), and Pre-Frozen Budget/Invariant Gates.
"""
from __future__ import annotations

import hashlib
import subprocess
import unittest
from pathlib import Path

from gx_core import contracts
from gx_core.p0 import capability_summary

REPO = Path(__file__).resolve().parents[2]
GX_H = REPO / "gx-h"

STEP11_BASE_COMMIT = "afd922dd7b0fe0161256a8d99be416d5f131c5f6"
STEP11_GX_CORE_NET_BUDGET = 60
EXPECTED_CONTRACT_DIGEST = "10f2621dac9798d58e0b8b2e2f404d7c3543281b99fc17de1793acdad0a1c142"

ZERO_DIFF_PATHS = (
    "gx-h/contracts",
    "gx-h/gx_core/persistence",
    "gx-h/gx_core/plugins/loader.py",
    "gx-h/gx_core/plugins/catalog.py",
    "gx-h/gx_core/p0/v6_method_context.py",
    "gx-h/plugins/installed/org.gx.archival-molecule-qc/1.0.0",
    "gx-h/plugins/installed/org.gx.record-method-builder/1.0.0",
)


class TestStep11BudgetAndReleaseInvariants(unittest.TestCase):
    """Machine-gated Step 11 complexity budget & immutability invariants (landed in Phase 1 Commit 1)."""

    def test_01_step11_gx_core_budget_and_frozen_invariants(self):
        """Enforce afd922dd..HEAD gx_core net <= +60, 0 B on frozen modules & @1.0.0 packages, legacy defaults."""
        self.assertEqual(contracts.contract_digest()["__combined__"], EXPECTED_CONTRACT_DIGEST)
        self.assertEqual(capability_summary.DEFAULT_RANKING_MODE, "legacy")
        self.assertEqual(capability_summary.DEFAULT_LAYOUT_MODE, "legacy")
        self.assertEqual(list((GX_H / "plugins").rglob("*.pyc")), [])

        for rel in ZERO_DIFF_PATHS:
            res = subprocess.run(
                ["git", "diff", STEP11_BASE_COMMIT, "--", rel],
                cwd=str(REPO),
                text=True,
                capture_output=True,
                check=True,
            )
            self.assertEqual(res.stdout.strip(), "", f"Unexpected diff vs {STEP11_BASE_COMMIT[:8]} in {rel}:\n{res.stdout}")

        numstat = subprocess.run(
            ["git", "diff", "--numstat", STEP11_BASE_COMMIT, "--", "gx-h/gx_core"],
            cwd=str(REPO),
            text=True,
            capture_output=True,
            check=True,
        )
        added = deleted = 0
        for line in numstat.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
                added += int(parts[0])
                deleted += int(parts[1])
        net = added - deleted
        self.assertLessEqual(
            net,
            STEP11_GX_CORE_NET_BUDGET,
            f"Step 11 gx_core net growth +{added}/-{deleted} = {net:+d} exceeds budget <= +{STEP11_GX_CORE_NET_BUDGET}",
        )


if __name__ == "__main__":
    unittest.main()
