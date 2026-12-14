"""Deterministic verification of CJK capability tag indexing, Trad/Simp normalization, and Top-15 ranking."""
import gzip
import hashlib
import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from acceptance.v622.test_close import CloseStudy
from gx_core import config
from gx_core.p0 import catalog_index, cli, version_routing


class CatalogCjkDiscoveryTests(unittest.TestCase):
    def _use_wave2_catalog(self):
        """Replay the inventory and ranking cards published with these exact Wave 2 pins."""
        release = Path(__file__).parent / "fixtures" / "catalog-a4e4e8c"
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        hashes = {
            "workflow_packages.json": "5525e614f8cd35ec0bcec5bf23d45bb01c1ccf97baeff501f874d730e8549c92",
            "method_card_taxonomy.json": "4c45643b4665378c187e29e3ff86c294516b8e32eeb5e9065a288c3e4f3692b2",
        }
        import json
        for path in config.CONFIG_DIR.iterdir():
            dest = directory / path.name
            if path.name in hashes:
                content = gzip.decompress((release / (path.name + ".gz")).read_bytes())
                self.assertEqual(hashlib.sha256(content).hexdigest(), hashes[path.name])
                dest.write_bytes(content)
            elif path.name == "science_site_access.json":
                wp_fixture = json.loads(gzip.decompress((release / "workflow_packages.json.gz").read_bytes()))
                wave2_cols = list(dict.fromkeys([
                    "public_sources", "public_databases", "archived_structure", "cpu_analysis",
                    *list((wp_fixture.get("research_method_collections") or {}).keys()),
                ]))
                dest.write_text(json.dumps({
                    "schema": "gx.site_access/2",
                    "default_collections": wave2_cols,
                    "extra_grants": {},
                    "deny": {},
                }), encoding="utf-8")
            else:
                dest.symlink_to(path)
        self.enterContext(patch.object(config, "CONFIG_DIR", directory))

    def _open_default_goal(self, goal_text="環肽設計與正交復折疊驗證"):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        args = [
            "research",
            "--state", str(tmp / "state"),
            "--run-key", "cjk-discovery-unit",
            "--goal", goal_text,
        ]
        with patch.object(cli, "run_until_stopped", side_effect=lambda db, _, rid, timeout: cli.snapshot(db, rid)), \
             redirect_stdout(io.StringIO()):
            rc = cli.main(args)
        self.assertEqual(rc, 0)
        study = self.enterContext(CloseStudy(tmp, reopen=True))
        lead = study.next_actor("run")
        return study, lead

    def test_installed_methods_and_skills_index_capability_tags(self):
        snap = catalog_index._snapshot(include_archived=True)
        by_ref = {row["capability_version"]: row for row in snap.methods}
        self.assertIn("环肽设计", by_ref["macrocycle-boltzgen-generate@4"]["gx_capability_tags_zh"])
        self.assertIn("macrocycle_design", by_ref["macrocycle-boltzgen-generate@4"]["gx_capability_tags"])
        self.assertIn("序列设计", by_ref["mpnn-sequence-design@1"]["gx_capability_tags_zh"])
        self.assertIn("MSA搜索", by_ref["af3-msa-template-search@1"]["gx_capability_tags_zh"])
        self.assertIn("共折叠", by_ref["protenix-v2-fold@1"]["gx_capability_tags_zh"])
        skills_by_ref = {row["reference"]: row for row in snap.skills}
        self.assertIn("环肽设计", skills_by_ref["macrocycle-design-playbook@1.2.1"]["gx_capability_tags_zh"])

    def test_trad_simp_bidirectional_folding_and_top15_recall(self):
        self._use_wave2_catalog()
        study, lead = self._open_default_goal()
        seq = 0

        def top15(query_text):
            nonlocal seq
            seq += 1
            payload = {"kind": "all", "query": query_text, "limit": 15}
            if seq == 1:
                payload["pi_method_scope"] = []
            resp = study.call(lead, "gx_query_catalog", payload, f"q-{seq}")
            self.assertLessEqual(len(resp["items"]), 15)
            return [item["reference"] for item in resp["items"]]

        # 1. Macrocycle design (Trad == Simp, plus unsegmented natural phrase)
        macro_trad = top15("環肽設計")
        macro_simp = top15("环肽设计")
        macro_phrase = top15("環肽靶點的設計")
        self.assertEqual(macro_trad, macro_simp)
        macro_suite_v4 = {
            "macrocycle-target-prep@4",
            "macrocycle-boltzgen-generate@4",
            "macrocycle-stage1-filter@4",
            "macrocycle-boltz2-cofold-eval@5",
            "macrocycle-design-playbook@1.2.1",
            "mpnn-sequence-design@2",
            "rosetta-macrocycle-bridge@1",
            "rfd4-macrocycle-design@1",
        }
        for label, refs in (("trad", macro_trad), ("simp", macro_simp), ("phrase", macro_phrase)):
            with self.subTest(macro_query=label):
                self.assertTrue(macro_suite_v4.issubset(set(refs)), f"Missing {macro_suite_v4 - set(refs)} in {refs}")

        # 2. Exact model / method name queries rank exact model first
        rfd4_refs = top15("RFD4")
        self.assertIn(rfd4_refs[0], ("rfd4-macrocycle-design@1", "rfd4-binder-design@2"))
        self.assertIn("rfd4-binder-design@2", rfd4_refs[:3])
        self.assertIn(top15("MPNN")[0], ("mpnn-sequence-design@2", "mpnn-sequence-design@1"))
        self.assertIn(top15("Rosetta")[0], ("rosetta-macrocycle-bridge@1", "rosetta-interface-filter@2", "rosetta-interface-filter@1"))
        self.assertIn(top15("Boltz2")[0], ("macrocycle-boltz2-cofold-eval@5", "macrocycle-boltz2-cofold-eval@4"))
        protenix_refs = top15("Protenix")
        self.assertTrue({"protenix-v2-fold@1", "protenix-v2-fold-msa@1", "protenix-20250630-fold@1"}.issubset(set(protenix_refs[:5])))
        af3_refs = top15("AF3")
        self.assertTrue({"af3-fold@1", "af3-msa-template-search@2"}.issubset(set(af3_refs[:5])))

        # 3. Sequence design (Trad == Simp)
        seq_trad = top15("序列設計")
        seq_simp = top15("序列设计")
        self.assertEqual(seq_trad, seq_simp)
        self.assertIn(seq_trad[0], ("mpnn-sequence-design@2", "mpnn-sequence-design@1"))

        # 4. Orthogonal refolding (Trad == Simp)
        refold_trad = top15("復折疊")
        refold_simp = top15("复折叠")
        self.assertEqual(refold_trad, refold_simp)
        expected_refold = {
            "macrocycle-boltz2-cofold-eval@5",
            "protenix-v2-fold@1",
            "protenix-v2-fold-msa@1",
            "af3-fold@1",
        }
        self.assertTrue(expected_refold.issubset(set(refold_trad[:10])), f"Missing {expected_refold - set(refold_trad[:10])} in {refold_trad}")

        # 5. Multiple sequence alignment (Trad == Simp)
        msa_trad = top15("多序列比對")
        msa_simp = top15("多序列比对")
        self.assertEqual(msa_trad, msa_simp)
        self.assertIn(msa_trad[0], ("af3-msa-template-search@2", "af3-msa-template-search@1"))
        self.assertIn("protenix-v2-fold-msa@1", msa_trad[:3])

        # 6. Exact alias regression: "環肽" keeps deposited-macrocycle-qc@1 in Top-5
        self.assertIn("deposited-macrocycle-qc@1", top15("環肽")[:5])

    def test_current_release_cjk_ranking_and_pinned_method_lookup(self):
        study, lead = self._open_default_goal()
        snap = catalog_index._snapshot()
        installed = [row["capability_version"] for row in snap.methods]
        installed.extend(row["reference"] for row in snap.skills)
        routes = version_routing.routing_config()["families"]

        def current(family):
            verified_default = routes.get(family, {}).get("verified_default_version")
            if verified_default:
                self.assertIn(verified_default, installed)
                return verified_default
            versions = [ref for ref in installed if ref.partition("@")[0] == family]
            return max(versions, key=lambda ref: tuple(map(int, ref.split("@")[1].split("."))))

        def top15(text):
            response = study.call(lead, "gx_query_catalog", {
                "kind": "all", "query": text, "limit": 15,
            }, "query-" + text)
            return [item["reference"] for item in response["items"]]

        study.call(lead, "gx_query_catalog", {"kind": "all", "pi_method_scope": []}, "scope")
        for trad, simp in (("環肽設計", "环肽设计"), ("序列設計", "序列设计"),
                           ("復折疊", "复折叠"), ("多序列比對", "多序列比对")):
            with self.subTest(trad=trad):
                self.assertEqual(top15(trad), top15(simp))

        phrase = top15("環肽靶點的設計")
        target = current("macrocycle-target-prep")
        self.assertEqual([ref for ref in phrase if ref.startswith("macrocycle-target-prep@")], [target])
        suite = {current(family) for family in (
            "macrocycle-target-prep", "macrocycle-design-playbook", "rfd4-macrocycle-design",
            "macrocycle-boltzgen-generate", "macrocycle-stage1-filter", "mpnn-sequence-design",
            "rosetta-macrocycle-bridge", "macrocycle-boltz2-cofold-eval",
        )}
        for query in ("環肽設計", "环肽设计", "環肽靶點的設計"):
            with self.subTest(design_query=query):
                self.assertLessEqual(suite, set(top15(query)))
        for query in ("MPNN", "序列设计"):
            self.assertEqual(top15(query)[0], current("mpnn-sequence-design"))
        self.assertEqual(top15("mpnn-sequence-design@2")[0], "mpnn-sequence-design@2")
        self.assertEqual(top15("多序列比对")[0], current("colabfold-mmseqs-search"))
        self.assertIn(current("protenix-v2-fold-msa"), top15("多序列比对")[:3])
        orthogonal = top15("正交復折疊 環肽")
        for family in ("af2-macrocycle-cofold-eval", "macrocycle-boltz2-cofold-eval",
                       "af3-macrocycle-cofold-eval", "protenix-20250630-macrocycle-cofold-eval"):
            with self.subTest(cofold=family):
                self.assertIn(current(family), orthogonal)


if __name__ == "__main__":
    unittest.main()
