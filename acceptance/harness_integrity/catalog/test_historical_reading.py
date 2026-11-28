"""Discover historical reading guidance through the ordinary research Goal."""
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from acceptance.harness_refactor.catalog import test_open_discovery
from gx_core import config
from gx_core.errors import ScopeDenied


CASES = (
    ("article-claim-verification@legacy", "article claim verification", "核对二手报道", "核對二手報導"),
    ("figure-evidence-extraction@legacy", "figure evidence extraction", "图表证据提取", "圖表證據提取"),
    ("cross-study-evidence@legacy", "cross-study corroboration", "跨研究印证", "跨研究印證"),
    ("brenda-kinetic-record-interpretation@legacy", "archived kinetics interpretation", "酶动力学记录判读", "酶動力學記錄判讀"),
)


class HistoricalReading(unittest.TestCase):
    admit = test_open_discovery.OpenDiscovery.admit

    def test_bilingual_discovery_and_exact_reference_status(self):
        study, lead = self.admit("How much evidence do the published measurements provide?")
        study.call(lead, "gx_query_catalog", {"kind": "all", "pi_method_scope": [], "limit": 1}, "opening")
        listed = set()
        offset = 0
        while offset is not None:
            page = study.call(lead, "gx_query_catalog", {"kind": "skill", "offset": offset, "limit": 10}, f"page-{offset}")
            listed.update(row["reference"] for row in page["items"])
            offset = page["next_offset"]
        facts = {"reference_only": True, "installed": False, "dependency_ready": None, "executed_in_run": False}
        for ref, *aliases in CASES:
            with self.subTest(reference=ref):
                self.assertIn(ref, listed)
                for term in aliases:
                    page = study.call(lead, "gx_query_catalog", {"kind": "all", "query": term, "limit": 1}, term)
                    hit, = page["items"]
                    self.assertEqual((hit["reference"], hit["kind"]), (ref, "skill"))
                    self.assertEqual(hit["capability_facts"], facts)
                    self.assertFalse(hit["execution_granted"])
                exact = study.call(lead, "gx_query_catalog", {"kind": "skill", "reference": ref}, ref)
                self.assertEqual(exact["status"], "reference_only")
                self.assertEqual(exact["capability_facts"], facts)
                self.assertIsNone(exact["provider"])
                self.assertFalse(exact["execution_granted"])
                card = exact["spec"]
                self.assertEqual(set(card["names"]), {"en", "zh-Hans", "zh-Hant"})
                self.assertTrue(card["reading_guide"])
                self.assertTrue(card["limitations"])
                self.assertTrue(card["source"]["locator"])
                self.assertTrue(card["source"]["quote"])
                self.assertRegex(card["source"]["sha256"], "^[a-f0-9]{64}$")
                with self.assertRaises(ScopeDenied):
                    study.call(lead, "gx_query_catalog", {"kind": "method", "reference": ref}, "method-" + ref)
                with self.assertRaises(ScopeDenied):
                    study.call(lead, "gx_select_capability", {"method": ref, "action": "enable", "revision": 0},
                               "select-" + ref)
        installed = study.call(lead, "gx_query_catalog", {"kind": "skill", "reference": "percentile-comparability@1"},
                               "installed-knowledge")
        self.assertEqual((installed["status"], installed["spec"]["use"]), ("available", "knowledge_only"))
        self.assertFalse(installed["execution_granted"])
        self.assertEqual(study.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 0)

    def test_existing_goal_sees_added_cards_and_keeps_original_search(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        site = shutil.copytree(config.CONFIG_DIR, directory / "config")
        self.enterContext(patch.object(config, "CONFIG_DIR", site))
        path = site / "research_asset_cards.json"
        current = path.read_bytes()
        added = {ref for ref, *_ in CASES}
        previous = json.loads(current)
        previous["cards"] = [card for card in previous["cards"] if card["reference"] not in added]
        path.write_text(json.dumps(previous, ensure_ascii=False))
        study, lead = self.admit("Which reading methods fit the available public documents?")
        study.call(lead, "gx_query_catalog", {"kind": "all", "pi_method_scope": []}, "opening")
        listing = {"kind": "skill", "limit": 40}
        first = study.call(lead, "gx_query_catalog", listing, "skill-list")
        self.assertIsNone(first["next_offset"])
        original_refs = {row["reference"] for row in first["items"]}
        self.assertTrue(added.isdisjoint(original_refs))

        path.write_bytes(current)
        self.assertEqual(study.call(lead, "gx_query_catalog", listing, "skill-list"), first)
        fresh = study.call(lead, "gx_query_catalog", listing, "updated-list")
        self.assertIsNone(fresh["next_offset"])
        self.assertEqual({row["reference"] for row in fresh["items"]} - original_refs, added)
        self.assertEqual([row for row in fresh["items"] if row["reference"] not in added], first["items"])
