"""Published consumer defaults and independently replayable prior releases."""
import unittest

from gx_core.p0 import version_routing


# Latest patched providers and the versions already used by archived runs.
RELEASES = (
    ("macrocycle-boltz2-cofold-eval", "org.gx.macrocycle-cofold-eval", 8, "1.4.0", 7, "1.3.2"),
    ("protenix-20250630-macrocycle-cofold-eval", "org.gx.model-protenix", 6, "1.4.0", 5, "1.3.4"),
    ("af2-macrocycle-cofold-eval", "org.gx.model-af2-macrocycle", 5, "1.1.0", 4, "1.0.3"),
    ("macrocycle-stage1-filter", "org.gx.macrocycle-stage1-filter", 9, "1.7.0", 8, "1.6.0"),
)


def resolve_release(requested, family, current, historical):
    scope = {"enabled": {f"{family}@{v}" for v in (current, historical)}, "selectable": set(),
             "disabled": set(), "is_banned": lambda _: False}
    selected, _, _, receipt = version_routing.resolve_with_receipt(requested, scope)
    return selected, receipt


class ConsumerReleaseRouting(unittest.TestCase):
    def test_current_defaults_and_explicit_historical_replays(self):
        for family, _, current, _, historical, _ in RELEASES:
            for requested, version in ((family, current), (f"{family}@{historical}", historical)):
                with self.subTest(requested=requested):
                    selected, _ = resolve_release(requested, family, current, historical)
                    self.assertEqual(selected, f"{family}@{version}")
