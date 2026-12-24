"""Step 36 Phase 21B verification: unified scholarly discovery (Nature Portfolio, bioRxiv/medRxiv,
arXiv, Europe PMC, Crossref), deterministic offline replay, multi-format original acquisition,
audited WeChat/Xiaohongshu community intake/search, anti-laundering guard, and catalog budget."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

HARNESS_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = HARNESS_ROOT.parent
for p in (str(HARNESS_ROOT), str(REPO_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from acceptance.harness_refactor.modules.research_study import ResearchStudy
from adapters.scientific import publication_coverage
from gx_core.p0 import (
    capability_summary,
    catalog_index,
    v62_maturity,
    v62_outputs,
    v62_rounds,
    v62_sources,
    v6_jobs,
)

# Import the v5/v2 plugin modules directly for deterministic unit & negative controls
PUB_V5_DIR = HARNESS_ROOT / "plugins/installed/org.gx.publication-discovery/1.4.0/methods"
ARXIV_V2_DIR = HARNESS_ROOT / "plugins/installed/org.gx.arxiv-sources/1.1.0/methods"
SOCIAL_IN_V2_DIR = HARNESS_ROOT / "plugins/installed/org.gx.scholarly-sources/1.1.0/methods"
SOCIAL_SRCH_V2_DIR = HARNESS_ROOT / "plugins/installed/org.gx.social-workflow-sources/1.1.0/methods"
for d in (PUB_V5_DIR, ARXIV_V2_DIR, SOCIAL_IN_V2_DIR, SOCIAL_SRCH_V2_DIR):
    if str(d) not in sys.path:
        sys.path.insert(0, str(d))

import arxiv_v2
import social_sources_v2
import social_v2
import unified_scholarly as us


SAMPLE_JATS_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<article>
  <front>
    <article-meta>
      <article-id pub-id-type="pmc">PMC9988776</article-id>
      <article-id pub-id-type="doi">10.1038/s41586-026-00001-x</article-id>
      <title-group><article-title>De novo cyclic peptide binder design</article-title></title-group>
      <abstract><p>Abstract summary of cyclic peptide binding.</p></abstract>
    </article-meta>
  </front>
  <body>
    <sec id="sec1">
      <title>Methods</title>
      <p>We measured binding affinity Kd = 4.2 nM by SPR at 25 C.</p>
    </sec>
  </body>
</article>
"""

SAMPLE_ARXIV_ATOM = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/" xmlns:arxiv="http://arxiv.org/schemas/atom">
  <opensearch:totalResults>2</opensearch:totalResults>
  <entry>
    <id>http://arxiv.org/abs/2501.01234v2</id>
    <updated>2025-02-01T00:00:00Z</updated>
    <published>2025-01-05T00:00:00Z</published>
    <title>Equivariant diffusion for macrocycle design</title>
    <summary>Preprint introducing equivariant diffusion models for macrocycles.</summary>
    <author><name>A. Researcher</name></author>
    <arxiv:doi>10.1038/s41587-025-00099-1</arxiv:doi>
    <link href="http://arxiv.org/abs/2501.01234v2" rel="alternate" type="text/html"/>
    <link title="pdf" href="http://arxiv.org/pdf/2501.01234v2" rel="related" type="application/pdf"/>
    <category term="q-bio.BM"/>
  </entry>
</feed>
"""


class Phase21BScholarlyAndSocialTests(unittest.TestCase):
    def test_01_nature_portfolio_strict_issn_and_article_type_separation(self):
        # True Nature Portfolio ISSNs pass
        ok, issn, jname = us.is_nature_portfolio(["0028-0836"])
        self.assertTrue(ok)
        self.assertEqual(issn, "0028-0836")
        self.assertEqual(jname, "Nature")
        ok_nb, _, jname_nb = us.is_nature_portfolio(["1087-0156"])
        self.assertTrue(ok_nb)
        self.assertEqual(jname_nb, "Nature Biotechnology")

        # Negative control: non-Nature-Portfolio 10.1038/ journals (Scientific Reports 2045-2322, BDJ 0007-0610)
        self.assertFalse(us.is_nature_portfolio(["2045-2322"])[0])
        self.assertFalse(us.is_nature_portfolio(["0007-0610"])[0])
        self.assertFalse(us.is_nature_portfolio([])[0])

        # Verify nature_portfolio provider drops non-allowlisted 10.1038/ items & separates News from primary_research
        epmc_payload = json.dumps({
            "hitCount": 3,
            "nextCursorMark": "AoE_next",
            "resultList": {
                "result": [
                    {
                        "id": "1001", "source": "MED", "pmid": "1001", "pmcid": "PMC9988776",
                        "doi": "10.1038/s41586-026-00001-x",
                        "title": "De novo cyclic peptide binder design",
                        "journalInfo": {"journal": {"title": "Nature", "issn": "0028-0836"}},
                        "pubTypeList": {"pubType": ["Journal Article", "Research-Article"]},
                        "isOpenAccess": "Y", "inEPMC": "Y", "abstractText": "Measured Kd=4.2 nM.",
                    },
                    {
                        "id": "1002", "source": "MED", "pmid": "1002",
                        "doi": "10.1038/d41586-026-00002-y",
                        "title": "News & Views: Peptide binders come of age",
                        "journalInfo": {"journal": {"title": "Nature", "issn": "0028-0836"}},
                        "pubTypeList": {"pubType": ["News", "Comment"]},
                        "isOpenAccess": "N", "inEPMC": "N",
                    },
                    {
                        "id": "1003", "source": "MED", "pmid": "1003",
                        "doi": "10.1038/s41598-026-99999-z",
                        "title": "Non-Nature-Portfolio Scientific Reports article",
                        "journalInfo": {"journal": {"title": "Scientific Reports", "issn": "2045-2322"}},
                        "pubTypeList": {"pubType": ["Journal Article"]},
                        "isOpenAccess": "Y", "inEPMC": "Y",
                    },
                ]
            },
        }).encode("utf-8")

        cands, _ = us.discover(
            query="cyclic peptide",
            providers=("nature_portfolio",),
            download=lambda url, **kw: epmc_payload,
        )
        self.assertEqual(cands["schema"], "gx.scholarly-candidates/2")
        dois = [c["canonical_ids"].get("doi") for c in cands["candidates"]]
        # Scientific Reports (10.1038/s41598) MUST be excluded despite 10.1038/ prefix!
        self.assertNotIn("10.1038/s41598-026-99999-z", dois)
        self.assertEqual(len(cands["candidates"]), 2)
        by_doi = {c["canonical_ids"]["doi"]: c for c in cands["candidates"]}
        self.assertEqual(by_doi["10.1038/s41586-026-00001-x"]["article_type"], "primary_research")
        self.assertEqual(by_doi["10.1038/s41586-026-00001-x"]["peer_review_status"], "peer_reviewed_journal")
        self.assertTrue(by_doi["10.1038/s41586-026-00001-x"]["nature_portfolio"]["member"])
        self.assertEqual(by_doi["10.1038/d41586-026-00002-y"]["article_type"], "news_commentary")
        self.assertEqual(by_doi["10.1038/d41586-026-00002-y"]["peer_review_status"], "editorial_or_news")

    def test_02_preprint_and_published_work_cluster_anti_double_counting(self):
        # bioRxiv 2026 prefix 10.64898/... linked to Nature published DOI 10.1038/s41586-026-00001-x
        epmc_nature = json.dumps({
            "hitCount": 1,
            "resultList": {"result": [{
                "id": "1001", "source": "MED", "pmcid": "PMC9988776",
                "doi": "10.1038/s41586-026-00001-x",
                "title": "De novo cyclic peptide binder design",
                "journalInfo": {"journal": {"title": "Nature", "issn": "0028-0836"}},
                "pubTypeList": {"pubType": ["Journal Article"]},
                "isOpenAccess": "Y", "inEPMC": "Y", "abstractText": "Published abstract.",
            }]},
        }).encode("utf-8")
        epmc_biorxiv = json.dumps({
            "hitCount": 1,
            "resultList": {"result": [{
                "id": "PPR999", "source": "PPR",
                "doi": "10.64898/2026.01.15.699999",
                "title": "De novo cyclic peptide binder design (preprint)",
                "bookOrReportDetails": {"publisher": "bioRxiv"},
                "pubTypeList": {"pubType": ["Preprint"]},
                "abstractText": "Preprint abstract.",
            }]},
        }).encode("utf-8")
        biorxiv_detail = json.dumps({
            "collection": [{
                "doi": "10.64898/2026.01.15.699999",
                "title": "De novo cyclic peptide binder design (preprint)",
                "version": "2",
                "date": "2026-01-20",
                "published": "10.1038/s41586-026-00001-x",
                "jatsxml": "https://www.biorxiv.org/content/early/2026/01/20/699999.source.xml",
                "server": "biorxiv",
            }]
        }).encode("utf-8")

        def fake_dl(url, **kw):
            if "api.biorxiv.org" in url:
                return biorxiv_detail
            if "PUBLISHER%3A%22bioRxiv%22" in url or "bioRxiv" in url:
                return epmc_biorxiv
            return epmc_nature

        cands, snap = us.discover(
            query="cyclic peptide",
            providers=("nature_portfolio", "biorxiv"),
            download=fake_dl,
        )
        # Distinct records preserved (preprint vs published), yet ONE work_cluster_id!
        self.assertEqual(cands["unique_count"], 2)
        self.assertEqual(cands["distinct_work_clusters"], 1)
        clusters = {c["work_cluster_id"] for c in cands["candidates"]}
        self.assertEqual(len(clusters), 1)
        types = {c["article_type"] for c in cands["candidates"]}
        self.assertEqual(types, {"primary_research", "preprint"})
        bx = next(c for c in cands["candidates"] if c["article_type"] == "preprint")
        self.assertEqual(bx["peer_review_status"], "preprint_unreviewed")
        self.assertEqual(bx["canonical_ids"]["biorxiv_doi"], "10.64898/2026.01.15.699999")
        self.assertEqual(bx["canonical_ids"]["published_doi"], "10.1038/s41586-026-00001-x")
        self.assertEqual(bx["version"], "v2")
        self.assertEqual(bx["cluster_size"], 2)

        # publication_coverage.summarize must also count 1 distinct work (no double-counting!)
        cov = publication_coverage.summarize(
            [{**cands, "job_id": "job_1", "artifact_ref": "gxa_cand_1"}],
            originals=[],
        )
        self.assertEqual(cov["unique_publications"]["count"], 1)

        # Offline deterministic replay with network completely forbidden!
        def forbid_net(url, **kw):
            raise AssertionError(f"Replay MUST NOT hit network: {url}")

        replayed, _ = us.discover(query="", action="replay", snapshot=snap, download=forbid_net)
        self.assertEqual(replayed["source_mode"], "snapshot_replay")
        self.assertEqual(replayed["candidates"], cands["candidates"])
        self.assertEqual(replayed["work_clusters"], cands["work_clusters"])

    def test_03_proxy_fail_closed_zero_direct_fallback(self):
        # Missing or wrong HTTPS_PROXY MUST immediately raise ProxyUnavailable (never direct connect)
        with patch.dict(os.environ, {"HTTPS_PROXY": "", "https_proxy": ""}, clear=False):
            with self.assertRaises(us.ProxyUnavailable):
                us.retrieve("https://www.ebi.ac.uk/europepmc/webservices/rest/search?query=test&format=json")
            with self.assertRaises(arxiv_v2.ProxyUnavailable):
                arxiv_v2.retrieve("https://export.arxiv.org/api/query?search_query=all:test&max_results=1")
            rep = social_sources_v2.probe_wechat_sogou("cyclic peptide")
            self.assertEqual(rep["status"], "PROXY_UNAVAILABLE_FAIL_CLOSED")
            self.assertTrue(rep["fail_closed"])

        with patch.dict(os.environ, {"HTTPS_PROXY": "http://127.0.0.1:9999", "https_proxy": "http://127.0.0.1:9999"}, clear=False):
            with self.assertRaises(us.ProxyUnavailable):
                us.retrieve("https://api.biorxiv.org/details/biorxiv/10.64898/2026.01.01.000001/na/json")

    def test_04_multi_source_acquisition_and_no_cross_node_reuse_in_gx_runtime(self):
        # 1) Unit check all three acquisition formats: JATS XML, arXiv PDF, and paywalled ABSTRACT_ONLY
        fname_xml, raw_xml, desc_xml = us.acquire_original(
            identifier="PMC9988776",
            download=lambda url, **kw: SAMPLE_JATS_XML,
        )
        self.assertEqual(fname_xml, "article.xml")
        self.assertIn("fulltext_status:FULL_TEXT_JATS", desc_xml["acquisition"])

        fname_pdf, raw_pdf, desc_pdf = us.acquire_original(
            identifier="arXiv:2501.01234v2",
            download=lambda url, **kw: b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n",
        )
        self.assertEqual(fname_pdf, "article.pdf")
        self.assertIn("fulltext_status:FULL_TEXT_PDF", desc_pdf["acquisition"])
        self.assertIn("peer_review_status:preprint_unreviewed", desc_pdf["acquisition"])

        def paywalled_dl(url, **kw):
            if "europepmc" in url:
                return json.dumps({
                    "hitCount": 1,
                    "resultList": {"result": [{
                        "doi": "10.1038/s41586-026-88888-x",
                        "title": "Paywalled Nature Article",
                        "journalInfo": {"journal": {"title": "Nature", "issn": "0028-0836"}},
                        "pubTypeList": {"pubType": ["Journal Article"]},
                        "isOpenAccess": "N", "inEPMC": "N",
                        "abstractText": "Only the public abstract is available without subscription.",
                    }]},
                }).encode("utf-8")
            raise us.UpstreamUnavailable("HTTP 403")

        fname_md, raw_md, desc_md = us.acquire_original(
            identifier="10.1038/s41586-026-88888-x",
            download=paywalled_dl,
        )
        self.assertEqual(fname_md, "article-record.md")
        self.assertIn("fulltext_status:ABSTRACT_ONLY", desc_md["acquisition"])
        self.assertIn("paywall_or_access_limit:true", desc_md["acquisition"])
        self.assertIn(b"# Abstract", raw_md)

        # 2) Verify disable_cross_node_reuse=True and valid multi-format acquired_material manifest
        from gx_core.capabilities import contract as cap_contract, manifest as cap_manifest
        orig_bundle = json.loads(
            (HARNESS_ROOT / "plugins/installed/org.gx.publication-discovery/1.4.0/methods/literature-original.json").read_text()
        )
        self.assertEqual(cap_manifest._outputs_problems(orig_bundle["manifest"]), [])
        self.assertTrue(cap_contract.manifest_disable_cross_node_reuse(orig_bundle["manifest"]))

        # Verify all 7 new Batch 21B capabilities register in default public_sources & social-source-intake@2 runs end-to-end
        with tempfile.TemporaryDirectory(prefix="gx_21b_orig_") as tmp:
            td = Path(tmp)
            wx_json = td / "wechat_export.json"
            wx_json.write_text(
                json.dumps({
                    "url": "https://mp.weixin.qq.com/s/TestPhase21BLead",
                    "title": "公众号线索：最新环肽论文解读",
                    "text": "原文见 DOI 10.1038/s41586-026-00001-x 与预印本 10.64898/2026.01.15.699999，开放全文 PMC9988776。",
                }, ensure_ascii=False),
                encoding="utf-8",
            )
            with ResearchStudy(
                td / "ws",
                spec_updates={
                    "project": "p21b-runtime-check",
                    "research_effort": "deep",
                    "input_files": [{"path": str(wx_json), "role": "community_lead"}],
                },
            ) as s:
                lead = s.lead
                brief = s.brief(lead)
                lead_ref = brief["materials"][0]["artifact_ref"]
                opts = set(brief.get("selectable_capabilities") or ()) | {
                    item["reference"]
                    for item in s.call(lead, "gx_query_catalog", {"kind": "all", "query": "literature", "limit": 20}, "q-lit").get("items", ())
                }
                self.assertIn("literature-query@5", opts)
                self.assertIn("literature-page@5", opts)
                self.assertIn("literature-original@5", opts)

                # Execute real social-source-intake@2 Job inside GX runtime & verify anti-laundering!
                dec = s.call(lead, "gx_decide_revision", {
                    "decision": {
                        "rationale": "Ingest authorized WeChat export as community lead",
                        "evidence_refs": [lead_ref],
                        "ops": [
                            {
                                "op": "open_branch",
                                "branch": "local:social",
                                "hypothesis": "Extract primary DOIs from WeChat export",
                                "alternative": "Discard if no primary identifiers",
                                "method_family": "social-source-intake",
                                "discriminating_observation": "Extracted primary_source_candidates",
                                "stop_condition": "Intake completes",
                                "budget_limits": {"job_submissions": 2, "cpu_seconds": 60},
                            },
                            {
                                "op": "add_node",
                                "node": "local:intake",
                                "branch": "local:social",
                                "capability": "social-source-intake@2",
                                "inputs": [lead_ref],
                                "parameters": {},
                                "question": "Parse authorized WeChat export.",
                            },
                        ],
                    }
                }, "run-social-v2")
                intake_node = dec["aliases"]["local:intake"]
                settled = s.settle(intake_node)
                self.assertEqual(settled["status"], "SUCCEEDED")
                out_ref = settled["result_ref"]
                # Verify real artifact output from social-source-intake@2
                from gx_core.artifacts.service import ArtifactService
                out_doc = ArtifactService(s.conn).read_json(out_ref)
                self.assertEqual(out_doc["schema"], "gx.community-lead/2")
                self.assertEqual(out_doc["evidence_kind"], "community_lead")
                self.assertEqual(out_doc["disposition"], "requires_primary_source_followup")
                self.assertIn("PMC9988776", {p["identifier"] for p in out_doc["primary_source_candidates"]})
                # Verify host v62_outputs.classify forces nature='community_lead' (cannot become formal evidence!)
                cls_info = v62_outputs.classify(s.conn, s.run_id, out_ref)
                self.assertEqual(cls_info["nature"], "community_lead")
                self.assertFalse(v62_maturity.qualified_ground(cls_info, {"nature": "observed"}))

    def test_05_community_lead_intake_honest_search_and_anti_laundering(self):
        # WeChat authorized export containing Nature DOI, 2026 bioRxiv 10.64898 DOI, PMCID, PMID, and versioned arXiv
        wx_export = json.dumps({
            "url": "https://mp.weixin.qq.com/s/AbCdEf123456_wx",
            "title": "深度解读 Nature 最新环肽设计论文 (arXiv:2501.01234v2)",
            "author": "AI4ScienceLab",
            "captured_at": "2026-06-10T10:00:00Z",
            "text": (
                "原文见 https://www.biorxiv.org/content/10.64898/2026.01.15.699999v2 与正式版 DOI: 10.1038/s41586-026-00001-x。\n\n"
                "另有开放全文 PMC9988776，参考 PMID: 38123456 以及 https://arxiv.org/abs/2409.54321v1。"
            ),
        }).encode("utf-8")
        wx_doc = social_v2.social_intake(wx_export)
        self.assertEqual(wx_doc["provider"], "wechat")
        self.assertEqual(wx_doc["evidence_kind"], "community_lead")
        self.assertEqual(wx_doc["disposition"], "requires_primary_source_followup")
        extracted_ids = {p["identifier"] for p in wx_doc["primary_source_candidates"]}
        self.assertIn("arXiv:2501.01234v2", extracted_ids)
        self.assertIn("arXiv:2409.54321v1", extracted_ids)
        self.assertIn("doi:10.64898/2026.01.15.699999", extracted_ids)
        self.assertIn("doi:10.1038/s41586-026-00001-x", extracted_ids)
        self.assertIn("PMC9988776", extracted_ids)
        self.assertIn("PMID:38123456", extracted_ids)
        for p in wx_doc["primary_source_candidates"]:
            self.assertEqual(p["followup_action"]["capability"], "literature-original@5")

        # Xiaohongshu authorized export
        xhs_export = json.dumps({
            "url": "https://www.xiaohongshu.com/explore/665544332211aabbccddeeff",
            "title": "小红书科研笔记：bioRxiv 新方法复现踩坑",
            "text": "推荐看 https://www.biorxiv.org/content/10.1101/2024.05.01.592001v1",
        }).encode("utf-8")
        xhs_doc = social_v2.social_intake(xhs_export)
        self.assertEqual(xhs_doc["provider"], "xiaohongshu")
        self.assertEqual(xhs_doc["evidence_kind"], "community_lead")
        self.assertEqual(xhs_doc["primary_source_candidates"][0]["identifier"], "doi:10.1101/2024.05.01.592001")

        # social-workflow-search@2 honest status machine:
        # 1) XHS status-only online+authed MUST NOT fake READY_READONLY empty results!
        xhs_status_only = social_sources_v2.probe_xhs_local_1954(
            "macrocycle",
            transport=lambda port=1954: (200, "application/json", json.dumps({"browser_online": True, "browser_authenticated": True}).encode()),
        )
        self.assertEqual(xhs_status_only["status"], "CHANNEL_NOT_CONNECTED")
        self.assertFalse(xhs_status_only["live_search_executed"])
        self.assertTrue(xhs_status_only["fail_closed"])

        # 2) WeChat CAPTCHA fails closed
        wx_captcha = social_sources_v2.probe_wechat_sogou(
            "macrocycle",
            transport=lambda url: (200, {}, "<html>请输入验证码 antispider</html>".encode("utf-8")),
        )
        self.assertEqual(wx_captcha["status"], "VERIFICATION_OR_LOGIN_WALL_FAIL_CLOSED")
        self.assertTrue(wx_captcha["fail_closed"])

        # 3) WeChat genuine zero hits
        wx_zero = social_sources_v2.probe_wechat_sogou(
            "zzznonexistentquery999",
            transport=lambda url: (200, {}, "<html>没有找到相关的微信公众号文章</html>".encode("utf-8")),
        )
        self.assertEqual(wx_zero["status"], "LIVE_SEARCH_ZERO_HITS")
        self.assertTrue(wx_zero["live_search_executed"])
        self.assertFalse(wx_zero["fail_closed"])

        # 4) WeChat valid snippets tagged community_lead + extract primary DOIs
        wx_ok = social_sources_v2.probe_wechat_sogou(
            "cyclic peptide",
            transport=lambda url: (200, {}, (
                '<div class="txt-box"><h3><a href="https://mp.weixin.qq.com/s/abc">环肽设计 10.64898/2026.02.01.700001</a></h3>'
                '<p class="txt-info">详见 PMC9988776</p><a class="account">生物计算</a></div>'
            ).encode("utf-8")),
        )
        self.assertEqual(wx_ok["status"], "OK_COMMUNITY_LEADS")
        self.assertFalse(wx_ok["fail_closed"])
        self.assertEqual(wx_ok["results"][0]["evidence_kind"], "community_lead")
        self.assertEqual({p["identifier"] for p in wx_ok["results"][0]["primary_source_candidates"]}, {"10.64898/2026.02.01.700001", "PMC9988776"})

        # 5) Anti-laundering guard: even if marked reviewed=True, community_lead NEVER becomes formal_evidence!
        src_stub = {"provenance_json": json.dumps({"role": "community_lead", "source_kind": "pi_material"})}
        self.assertEqual(v62_sources._nature(src_stub, reviewed=False), "community_lead")
        self.assertEqual(v62_sources._nature(src_stub, reviewed=True), "community_lead")
        self.assertTrue(v62_sources.is_community_lead_metadata(capability_id="social-source-intake"))
        self.assertTrue(v62_sources.is_community_lead_metadata(capability_id="social-workflow-search"))

    def test_06_catalog_discovery_aliases_and_first_screen_budget_guard(self):
        with tempfile.TemporaryDirectory(prefix="gx_21b_cat_") as tmp:
            td = Path(tmp)
            with ResearchStudy(
                td / "ws",
                spec_updates={
                    "project": "p21b-catalog-discovery",
                    "research_effort": "medium",
                },
            ) as s:
                lead = s.lead
                # 1) First-screen planner capability_summary strictly <= 1,536 B!
                brief = s.brief(lead)
                cap_sum = brief.get("capability_summary")
                self.assertIsNotNone(cap_sum)
                summary_bytes = len(json.dumps(cap_sum, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
                self.assertLessEqual(
                    summary_bytes,
                    1536,
                    f"First-screen planner capability_summary exceeded 1536 B: {summary_bytes} B",
                )

                # 2) Alias recall across Nature, bioRxiv, arXiv, 预印本, 微信公众号, 小红书
                for idx, (q, expected_ref) in enumerate((
                    ("Nature", "literature-query@5"),
                    ("bioRxiv", "literature-query@5"),
                    ("arXiv", "literature-query@5"),
                    ("预印本", "literature-query@5"),
                    ("微信公众号", "social-source-intake@2"),
                    ("小红书", "social-workflow-search@2"),
                )):
                    res = s.call(lead, "gx_query_catalog", {"kind": "all", "query": q, "limit": 10}, f"q-alias-{idx}")
                    refs = [item["reference"] for item in res.get("items", ())]
                    self.assertIn(expected_ref, refs, f"Query {q!r} did not recall {expected_ref}; got {refs}")

    def test_07_identity_mutual_exclusion_version_lock_and_order_independence(self):
        """Codex #1 & Architect #1 regressions:
        - Mixed record_key + identifier MUST fail closed BEFORE any download.
        - Old preprint candidate encountering newer upstream version MUST either fetch the exact pinned
          version or fail closed (NEVER stamp v1 body as v2).
        - Candidate page with both bioRxiv preprint (carrying published_doi) and published journal edition
          MUST select the journal edition in BOTH list orders when queried by journal DOI.
        """
        import importlib.util as _ilu
        plug_path = HARNESS_ROOT / "plugins/installed/org.gx.publication-discovery/1.4.0/plugin.py"
        # Load plugin.py with relative-import package context bound to our imported us
        plug_src = plug_path.read_text(encoding="utf-8").replace(
            "from .methods import unified_scholarly as us", "pass"
        )
        plug_ns = {"us": us}
        exec(compile(plug_src, str(plug_path), "exec"), plug_ns)
        _norm_params = plug_ns["_normalize_original_params"]

        arxiv_cand = {
            "provider": "arxiv",
            "providers": ["arxiv"],
            "record_key": "arxiv:2603.26378v2",
            "title": "Preprint A",
            "journal": "arXiv",
            "version": "v2",
            "article_type": "preprint",
            "peer_review_status": "preprint_unreviewed",
            "work_cluster_id": "cluster_A",
            "canonical_ids": {"arxiv_id": "2603.26378v2"},
            "fulltext_availability": "open_pdf",
            "records": [{"provider": "arxiv", "rank": 1, "identifiers": {"arxiv_id": "2603.26378v2"}}],
        }
        bx_v1_cand = {
            "provider": "biorxiv",
            "providers": ["biorxiv"],
            "record_key": "biorxiv:10.64898/2026.05.01.700001@v1",
            "title": "Preprint B v1",
            "journal": "bioRxiv",
            "version": "v1",
            "article_type": "preprint",
            "peer_review_status": "preprint_unreviewed",
            "work_cluster_id": "cluster_B",
            "canonical_ids": {
                "doi": "10.64898/2026.05.01.700001",
                "biorxiv_doi": "10.64898/2026.05.01.700001",
                "published_doi": "10.1038/s41586-026-00099-1",
            },
            "fulltext_availability": "open_jats",
            "records": [{
                "provider": "biorxiv",
                "rank": 1,
                "biorxiv_jatsxml_url": "https://www.biorxiv.org/content/10.64898/2026.05.01.700001v1.source.xml",
                "identifiers": {"doi": "10.64898/2026.05.01.700001"},
            }],
        }
        nature_cand = {
            "provider": "nature_portfolio",
            "providers": ["nature_portfolio"],
            "record_key": "nature_portfolio:PMC9900001",
            "title": "Published Journal Edition B",
            "journal": "Nature",
            "version": "published",
            "article_type": "primary_research",
            "peer_review_status": "peer_reviewed_journal",
            "work_cluster_id": "cluster_B",
            "canonical_ids": {
                "doi": "10.1038/s41586-026-00099-1",
                "pmcid": "PMC9900001",
            },
            "fulltext_availability": "open_jats",
            "records": [{
                "provider": "nature_portfolio",
                "rank": 1,
                "open_jats_candidate": True,
                "identifiers": {"doi": "10.1038/s41586-026-00099-1", "pmcid": "PMC9900001"},
            }],
        }
        doc_preprint_first = {
            "schema": "gx.scholarly-candidates/2",
            "candidates": [arxiv_cand, bx_v1_cand, nature_cand],
        }
        doc_journal_first = {
            "schema": "gx.scholarly-candidates/2",
            "candidates": [nature_cand, bx_v1_cand, arxiv_cand],
        }

        # 1) Mixed record_key + identifier MUST fail closed BEFORE any download!
        calls = []
        def _must_not_download(url, **kw):
            calls.append(url)
            raise AssertionError(f"Download should never be attempted on mixed params: {url}")

        with self.assertRaises(ValueError):
            _norm_params({"record_key": "arxiv:2603.26378v2", "identifier": "PMC12345678"})
        with self.assertRaises(ValueError):
            us.acquire_original(
                candidates_doc=doc_preprint_first,
                record_key="arxiv:2603.26378v2",
                identifier="PMC12345678",
                download=_must_not_download,
            )
        with self.assertRaises(ValueError):
            us.acquire_original(
                candidates_doc=None,
                record_key="arxiv:2603.26378v2",
                identifier=None,
                download=_must_not_download,
            )
        self.assertEqual(calls, [])

        # 2) Order-independence: journal DOI selects Nature journal edition in BOTH candidate orders!
        t1 = us.resolve_original_target(candidates_doc=doc_preprint_first, identifier="10.1038/s41586-026-00099-1")
        t2 = us.resolve_original_target(candidates_doc=doc_journal_first, identifier="10.1038/s41586-026-00099-1")
        self.assertEqual(t1["candidate"]["record_key"], "nature_portfolio:PMC9900001")
        self.assertEqual(t2["candidate"]["record_key"], "nature_portfolio:PMC9900001")
        self.assertEqual(t1["article_type"], "primary_research")
        self.assertEqual(t2["article_type"], "primary_research")
        # Preprint DOI selects bioRxiv preprint in BOTH orders
        tp1 = us.resolve_original_target(candidates_doc=doc_preprint_first, identifier="10.64898/2026.05.01.700001")
        tp2 = us.resolve_original_target(candidates_doc=doc_journal_first, identifier="10.64898/2026.05.01.700001")
        self.assertEqual(tp1["candidate"]["record_key"], "biorxiv:10.64898/2026.05.01.700001@v1")
        self.assertEqual(tp2["candidate"]["record_key"], "biorxiv:10.64898/2026.05.01.700001@v1")

        # 3) Version coherence: v1 candidate encountering upstream [v1, v2] fetches EXACT v1 (never stamps v1 body as v2!)
        jats_v1 = (
            b"<article><front><article-meta>"
            b"<article-id pub-id-type='doi'>10.64898/2026.05.01.700001</article-id>"
            b"<title-group><article-title>Preprint B v1</article-title></title-group>"
            b"</article-meta></front><body><p>Body version 1 text</p></body></article>"
        )
        both_versions_json = json.dumps({
            "collection": [
                {
                    "doi": "10.64898/2026.05.01.700001",
                    "version": "1",
                    "title": "Preprint B v1",
                    "date": "2026-05-01",
                    "server": "biorxiv",
                    "jatsxml": "https://www.biorxiv.org/content/10.64898/2026.05.01.700001v1.source.xml",
                },
                {
                    "doi": "10.64898/2026.05.01.700001",
                    "version": "2",
                    "title": "Preprint B v2 revised",
                    "date": "2026-05-20",
                    "server": "biorxiv",
                    "jatsxml": "https://www.biorxiv.org/content/10.64898/2026.05.01.700001v2.source.xml",
                },
            ]
        }).encode("utf-8")

        def _dl_v1_v2(url, **kw):
            if "api.biorxiv.org" in url:
                return both_versions_json
            if "v1.source.xml" in url:
                return jats_v1
            if "europepmc" in url:
                return json.dumps({"resultList": {"result": []}}).encode("utf-8")
            raise AssertionError(f"Unexpected URL fetched: {url}")

        fname, body, desc = us.acquire_original(
            candidates_doc=doc_preprint_first,
            record_key="biorxiv:10.64898/2026.05.01.700001@v1",
            download=_dl_v1_v2,
        )
        self.assertEqual(fname, "article.xml")
        self.assertIn(b"Body version 1 text", body)
        self.assertIn("preprint_version:v1", desc["acquisition"])
        self.assertNotIn("preprint_version:v2", desc["acquisition"])
        self.assertEqual(desc["external_source"]["accession"], "10.64898/2026.05.01.700001")
        self.assertTrue(desc["source"].endswith("@v1"))
        self.assertIn("v1.source.xml", desc["external_source"]["url"])

        # 4) If upstream ONLY lists v2 when candidate pinned v1 -> MUST fail closed (never stamp v1 XML as v2!)
        only_v2_json = json.dumps({
            "collection": [{
                "doi": "10.64898/2026.05.01.700001",
                "version": "2",
                "title": "Preprint B v2 revised",
                "date": "2026-05-20",
                "server": "biorxiv",
                "jatsxml": "https://www.biorxiv.org/content/10.64898/2026.05.01.700001v2.source.xml",
            }]
        }).encode("utf-8")
        with self.assertRaises(ValueError):
            us.acquire_original(
                candidates_doc=doc_preprint_first,
                record_key="biorxiv:10.64898/2026.05.01.700001@v1",
                download=lambda url, **kw: only_v2_json if "api.biorxiv.org" in url else json.dumps({"resultList": {"result": []}}).encode("utf-8"),
            )

    def test_08_proxy_zero_hit_parse_error_vs_genuine_paywalled_metadata(self):
        """Codex #2 regressions:
        - Negative 1: ProxyUnavailable propagates immediately (never masquerades as verified metadata).
        - Negative 2: Genuine zero-hit fails closed (never fabricates METADATA_ONLY verified record).
        - Negative 3: Malformed JSON / parse failure raises ValueError (never swallowed).
        - Positive: Genuine matched paywalled journal metadata degrades honestly to ABSTRACT_ONLY/METADATA_ONLY.
        """

        # Negative 1: ProxyUnavailable on PMID / DOI MUST propagate!
        def _proxy_down(url, **kw):
            raise us.ProxyUnavailable("Clash proxy unreachable")

        with self.assertRaises(us.ProxyUnavailable):
            us.acquire_original(identifier="PMID:12345678", download=_proxy_down)
        with self.assertRaises(us.ProxyUnavailable):
            us.acquire_original(identifier="10.1038/s41586-025-00001-1", download=_proxy_down)

        # Negative 2: Zero hits MUST fail closed (no fake verified public metadata!)
        def _zero_hits(url, **kw):
            if "europepmc" in url:
                return json.dumps({"resultList": {"result": []}}).encode("utf-8")
            raise us.UpstreamUnavailable("404 Not Found")

        with self.assertRaises(ValueError):
            us.acquire_original(identifier="PMID:99999999", download=_zero_hits)

        # Negative 3: Malformed JSON parse error MUST fail closed!
        def _bad_json(url, **kw):
            return b"<html>not json gateway error</html>"

        with self.assertRaises(ValueError):
            us.acquire_original(identifier="PMID:12345678", download=_bad_json)

        # Positive: Genuine matched paywalled Nature article with metadata & abstract -> honest ABSTRACT_ONLY
        def _paywalled_matched(url, **kw):
            if "europepmc" in url:
                return json.dumps({
                    "resultList": {
                        "result": [{
                            "doi": "10.1038/s41586-025-09999-x",
                            "title": "Paywalled Nature Study",
                            "journalTitle": "Nature",
                            "journalIssn": "0028-0836",
                            "firstPublicationDate": "2025-11-01",
                            "isOpenAccess": "N",
                            "inEPMC": "N",
                            "abstractText": "Verified public abstract of a paywalled Nature primary research paper.",
                            "pubTypeList": {"pubType": ["Journal Article"]},
                        }]
                    }
                }).encode("utf-8")
            raise AssertionError(f"Unexpected URL: {url}")

        fname, md_bytes, desc = us.acquire_original(
            identifier="10.1038/s41586-025-09999-x",
            download=_paywalled_matched,
        )
        self.assertEqual(fname, "article-record.md")
        self.assertIn(b"Verified public abstract", md_bytes)
        self.assertIn("fulltext_status:ABSTRACT_ONLY", desc["acquisition"])
        self.assertIn("paywall_or_access_limit:true", desc["acquisition"])

    def test_09_publication_coverage_per_edition_isolation_and_coverage_types(self):
        """Architect #1 regression:
        - Reading ONLY bioRxiv preprint MUST NOT credit verified_full_text or located_full_text to journal edition.
        - Reading BOTH preprint and journal edition credits both edition windows while counting 1 unique study.
        - Distinguishes snapshot_only, PARTIAL, ABSTRACT_ONLY, and verified FULL_TEXT cleanly.
        """
        bx_paper = {
            "provider": "biorxiv",
            "record_key": "biorxiv:10.64898/2026.07.01.700009@v2",
            "version": "v2",
            "article_type": "preprint",
            "work_cluster_id": "cluster_same_study",
            "canonical_ids": {
                "doi": "10.64898/2026.07.01.700009",
                "biorxiv_doi": "10.64898/2026.07.01.700009",
                "published_doi": "10.1038/s41586-026-00009-9",
            },
            "fulltext_availability": "open_jats",
            "abstract_returned": True,
            "records": [{"provider": "biorxiv", "marked_open_access": True, "abstract_returned": True}],
        }
        nat_paper = {
            "provider": "nature_portfolio",
            "record_key": "nature_portfolio:PMC9900009",
            "version": "published",
            "article_type": "primary_research",
            "work_cluster_id": "cluster_same_study",
            "canonical_ids": {
                "doi": "10.1038/s41586-026-00009-9",
                "pmcid": "PMC9900009",
            },
            "fulltext_availability": "open_jats",
            "abstract_returned": True,
            "records": [{"provider": "nature_portfolio", "marked_open_access": True, "abstract_returned": True}],
        }
        page = {
            "job_id": "j_search",
            "artifact_ref": "gxa_cands",
            "query": "binder",
            "source_mode": "live_search",
            "sources": [
                {"provider": "biorxiv", "status": "hits"},
                {"provider": "nature_portfolio", "status": "hits"},
            ],
            "candidates": [bx_paper, nat_paper],
        }
        preprint_orig = {
            "accession": "10.64898/2026.07.01.700009@v2",
            "sha256": "a" * 64,
            "job_id": "j_bx",
            "artifact_ref": "gxa_bx",
            "input_candidates": ["gxa_cands"],
            "read_receipts": 1,
            "distinct_locations": 1,
            "segment_ids": ["p1"],
            "text_coverage": "FULL_TEXT",
            "source_identity_status": "matched_accession",
        }
        # Case A: ONLY preprint acquired and read -> journal window MUST stay 0 / 0!
        cov_a = publication_coverage.summarize([page], [preprint_orig])
        by_src_a = {w["provider"]: w["scientific_access"] for w in cov_a["windows"][0]["sources"]}
        self.assertEqual(by_src_a["biorxiv"]["verified_full_text"], 1)
        self.assertEqual(by_src_a["biorxiv"]["located_full_text"], 1)
        self.assertEqual(by_src_a["nature_portfolio"]["verified_full_text"], 0)
        self.assertEqual(by_src_a["nature_portfolio"]["located_full_text"], 0)
        self.assertEqual(cov_a["unique_publications"]["count"], 1)
        self.assertEqual(cov_a["unique_publications"]["verified_full_text"], 1)

        # Case B: BOTH preprint AND journal edition acquired and read -> both edition windows 1/1, unique_publications STILL 1!
        journal_orig = {
            "accession": "PMC9900009",
            "sha256": "b" * 64,
            "job_id": "j_nat",
            "artifact_ref": "gxa_nat",
            "input_candidates": ["gxa_cands"],
            "read_receipts": 2,
            "distinct_locations": 2,
            "segment_ids": ["p1", "p2"],
            "text_coverage": "FULL_TEXT",
            "source_identity_status": "matched_accession",
        }
        cov_b = publication_coverage.summarize([page], [preprint_orig, journal_orig])
        by_src_b = {w["provider"]: w["scientific_access"] for w in cov_b["windows"][0]["sources"]}
        self.assertEqual(by_src_b["biorxiv"]["verified_full_text"], 1)
        self.assertEqual(by_src_b["nature_portfolio"]["verified_full_text"], 1)
        self.assertEqual(cov_b["unique_publications"]["count"], 1)
        self.assertEqual(cov_b["unique_publications"]["verified_full_text"], 1)
        self.assertEqual(cov_b["unique_publications"]["located_full_text"], 1)
        self.assertEqual(cov_b["unique_publications"]["distinct_editions"], 2)

        # Case C: snapshot_only and PARTIAL MUST NOT count as verified_full_text!
        snap_orig = {**preprint_orig, "source_identity_status": "snapshot_only"}
        partial_orig = {**journal_orig, "text_coverage": "PARTIAL"}
        cov_c = publication_coverage.summarize([page], [snap_orig, partial_orig])
        by_src_c = {w["provider"]: w["scientific_access"] for w in cov_c["windows"][0]["sources"]}
        self.assertEqual(by_src_c["biorxiv"]["verified_full_text"], 0)
        self.assertEqual(by_src_c["biorxiv"]["snapshot_only"], 1)
        self.assertEqual(by_src_c["nature_portfolio"]["verified_full_text"], 0)
        self.assertEqual(by_src_c["nature_portfolio"]["partial_text"], 1)
        self.assertEqual(cov_c["unique_publications"]["verified_full_text"], 0)


if __name__ == "__main__":
    unittest.main()
