"""Thread configuration is a projection of the frozen seat and the current native tool surface."""
import unittest

from gx_core.p0 import harness_policy, pools, profiles, v6_native, v62_native


class NativeSettings(unittest.TestCase):
    def config(self, *, main=False, delegate=None, pool=pools.OAUTH_POOL, access=None, product=None):
        return profiles.thread_config(main=main, effort="high", delegate=delegate, pool_id=pool, disabled_mcp={},
                                      access=access or {}, product=product or {})

    def test_omitted_delegation_is_distinct_from_disabled(self):
        main, active = self.config(main=True)
        self.assertFalse(active)
        self.assertNotIn("agents.enabled", main)
        self.assertNotIn("features.multi_agent_v2.enabled", main)
        worker, active = self.config()
        self.assertTrue(active)
        self.assertNotIn("agents.enabled", worker)
        self.assertTrue(worker["features.multi_agent_v2_dynamic_tools"])
        denied, active = self.config(delegate=False, access={"features.multi_agent": True})
        self.assertFalse(active)
        self.assertFalse(denied["agents.enabled"])
        self.assertFalse(denied["features.multi_agent"])

    def test_pool_support_and_product_override_are_separate(self):
        for pool, enabled in ((pools.OAUTH_POOL, True), (pools.KIMI_POOL, False)):
            with self.subTest(pool=pool):
                config, active = self.config(pool=pool, delegate=True, product={"features.multi_agent": False})
                self.assertEqual(active, enabled)
                self.assertEqual(config["features.multi_agent_v2.enabled"], enabled)
                self.assertTrue(config["agents.enabled"])
                self.assertFalse(config["features.multi_agent"])

    def test_legacy_uses_current_tools_but_current_lead_uses_persisted_grants(self):
        def prompt(packet, tools):
            return v6_native.decision_instructions(
                packet, granted_tools=[v62_native.OPEN], tools=tools,
                use_v2=False, pool_id=pools.KIMI_POOL, seat_category="lead")
        self.assertNotIn(v62_native.LEAD_INSTRUCTIONS, prompt({}, []))
        self.assertIn(v62_native.LEAD_INSTRUCTIONS, prompt({}, [{"name": v62_native.OPEN}]))
        self.assertIn("consultation_kind='consultation'", prompt({"harness_policy": harness_policy.VERSION}, []))
