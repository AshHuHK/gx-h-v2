"""Release-gate wrapper executing Wave 2.5+ autonomy, 83-plugin slot audit, and on-demand fault triage tests."""
from __future__ import annotations

from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
for p in (ROOT, ROOT / "gx-h", ROOT / "gx-h" / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from test_wave2_brain_autonomy import Wave25BrainAutonomyTests as _BaseTests  # noqa: E402


class Wave25FusionReleaseGateTests(_BaseTests):
    """All 18 Wave 2.5+ autonomy, 83-plugin multi-input slot, and fault-triage tests."""


if __name__ == "__main__":
    unittest.main()
