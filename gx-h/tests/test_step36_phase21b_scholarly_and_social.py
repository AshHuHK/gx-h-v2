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

    def test_10_preprint_version_isolation_and_batch_segments_read_report(self):
        """Codex #1 & Architect #1 regressions:
        - Same-DOI v1 and v2 preprint editions MUST NEVER share edition identity: delivering ONLY v1
          gives v1=1/1, v2=0/0, unique_publications.count=1, distinct_editions=2 in BOTH page orders;
          single v2-only page gives 0/0.
        - publication_coverage.report() reads native segments_read via v62_sources.source_read_segments:
          directory preview -> 0 receipts, single read -> 1 receipt, batch read of 2 valid segments -> 2 receipts.
        """
        doi = "10.64898/2026.07.01.700009"
        p_v1 = {
            "provider": "biorxiv",
            "record_key": f"biorxiv:{doi}@v1",
            "version": "v1",
            "article_type": "preprint",
            "work_cluster_id": "cluster_v1v2",
            "canonical_ids": {"doi": doi, "biorxiv_doi": doi},
            "identifiers": {"doi": doi},
            "fulltext_availability": "open_jats",
            "abstract_returned": True,
            "records": [{"provider": "biorxiv", "marked_open_access": True, "abstract_returned": True, "identifiers": {"source": "PPR", "id": "PPR700009"}}],
        }
        p_v2 = {
            "provider": "biorxiv",
            "record_key": f"biorxiv:{doi}@v2",
            "version": "v2",
            "article_type": "preprint",
            "work_cluster_id": "cluster_v1v2",
            "canonical_ids": {"doi": doi, "biorxiv_doi": doi},
            "identifiers": {"doi": doi},
            "fulltext_availability": "open_jats",
            "abstract_returned": True,
            "records": [{"provider": "biorxiv", "marked_open_access": True, "abstract_returned": True, "identifiers": {"source": "PPR", "id": "PPR700009"}}],
        }
        page_v1 = {
            "job_id": "j_page_v1",
            "artifact_ref": "gxa_page_v1",
            "query": "v1",
            "source_mode": "snapshot_replay",
            "sources": [{"provider": "biorxiv", "status": "hits"}],
            "candidates": [p_v1],
        }
        page_v2 = {
            "job_id": "j_page_v2",
            "artifact_ref": "gxa_page_v2",
            "query": "v2",
            "source_mode": "snapshot_replay",
            "sources": [{"provider": "biorxiv", "status": "hits"}],
            "candidates": [p_v2],
        }
        orig_v1 = {
            "accession": doi,
            "preprint_version": "v1",
            "sha256": "1" * 64,
            "job_id": "j_orig_v1",
            "artifact_ref": "gxa_orig_v1",
            "input_candidates": ["gxa_page_v1"],
            "read_receipts": 1,
            "distinct_locations": 1,
            "segment_ids": ["p1"],
            "text_coverage": "FULL_TEXT",
            "source_identity_status": "matched_accession",
        }

        # Both page orders MUST isolate v1 (1/1) from v2 (0/0) while clustering into 1 study / 2 editions!
        for pages_ordered in ([page_v1, page_v2], [page_v2, page_v1]):
            cov = publication_coverage.summarize(pages_ordered, [orig_v1])
            by_ref = {w["candidates_ref"]: w["sources"][0]["scientific_access"] for w in cov["windows"]}
            self.assertEqual(by_ref["gxa_page_v1"]["verified_full_text"], 1)
            self.assertEqual(by_ref["gxa_page_v1"]["located_full_text"], 1)
            self.assertEqual(by_ref["gxa_page_v2"]["verified_full_text"], 0)
            self.assertEqual(by_ref["gxa_page_v2"]["located_full_text"], 0)
            self.assertEqual(cov["unique_publications"]["count"], 1)
            self.assertEqual(cov["unique_publications"]["distinct_editions"], 2)

        # Single v2-only page with v1 original -> strictly 0/0!
        cov_v2_only = publication_coverage.summarize([page_v2], [orig_v1])
        acc_v2 = cov_v2_only["windows"][0]["sources"][0]["scientific_access"]
        self.assertEqual(acc_v2["verified_full_text"], 0)
        self.assertEqual(acc_v2["located_full_text"], 0)

        # Real SQLite publication_coverage.report() check: directory preview (0) vs single read (1) vs batch segments_read (2)
        import hashlib
        from gx_core.artifacts.service import ArtifactService
        from gx_core.persistence import store

        def _run_report_scenario(read_payloads: list[dict]) -> dict:
            with tempfile.TemporaryDirectory(prefix="gx_pubcov_") as tmp:
                db_path = Path(tmp) / "state" / "gx.db"
                db_path.parent.mkdir(parents=True, exist_ok=True)
                conn = store.open_store(db_path)
                try:
                    conn.execute("PRAGMA foreign_keys=OFF")
                    run_id = "gxr_cov_batch"
                    arts = ArtifactService(conn)
                    cand_bytes = json.dumps({
                        "schema": "gx.scholarly-candidates/2",
                        "query": "test",
                        "source_mode": "live_search",
                        "sources": [{"provider": "biorxiv", "status": "hits"}],
                        "candidates": [p_v1],
                    }).encode("utf-8")
                    cand_sha = hashlib.sha256(cand_bytes).hexdigest()
                    xml_bytes = b"<article><body><p>Seg 1</p><p>Seg 2</p></body></article>"
                    xml_sha = hashlib.sha256(xml_bytes).hexdigest()
                    desc_bytes = json.dumps({"acquisition": ["preprint_version:v1", "fulltext_status:FULL_TEXT_JATS"]}).encode("utf-8")
                    desc_sha = hashlib.sha256(desc_bytes).hexdigest()
                    with store.transaction(conn):
                        conn.execute(
                            "INSERT INTO runs(run_id, project_ref, objective, status, inputs_json, created_at, updated_at) "
                            "VALUES(?,?,?,?,?,?,?)",
                            (run_id, "proj", "obj", "RUNNING", "{}", "2026-12-24T00:00:00Z", "2026-12-24T00:00:00Z"),
                        )
                        conn.execute(
                            "INSERT INTO jobs(job_id, run_id, task_id, capability_id, capability_version, status, "
                            "idempotency_key, submit_intent_json, input_manifest_ref, outcome_json, created_at) "
                            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                            ("j_q", run_id, "t1", "literature-query", "5", "SUCCEEDED", "ik_q", "{}", "im_q", "{}", "2026-12-24T00:00:00Z"),
                        )
                        pub_c = arts.publish_bytes(
                            namespace=run_id, rel_path="candidates.json", kind="scholarly_candidates",
                            data=cand_bytes, expected_sha256=cand_sha, media_type="application/json",
                            run_id=run_id, job_id="j_q", actor="w", origin="JOB_OUTPUT",
                        )
                        pub_x = arts.publish_bytes(
                            namespace=run_id, rel_path="article.xml", kind="scholarly_original",
                            data=xml_bytes, expected_sha256=xml_sha, media_type="application/xml",
                            run_id=run_id, job_id="j_o", actor="w", origin="JOB_OUTPUT",
                        )
                        pub_d = arts.publish_bytes(
                            namespace=run_id, rel_path="acquisition.json", kind="acquisition_descriptor",
                            data=desc_bytes, expected_sha256=desc_sha, media_type="application/json",
                            run_id=run_id, job_id="j_o", actor="w", origin="JOB_OUTPUT",
                        )
                        from gx_core.domain import ids as gx_ids
                        adm_obj = {"job_id": "j_o", "run_id": run_id, "inputs": [{"artifact_ref": pub_c.artifact_ref}]}
                        adm_sha = gx_ids.sha256_of_obj(adm_obj)
                        comp_obj = {"job_id": "j_o", "admission_sha256": adm_sha, "status": "SUCCEEDED"}
                        comp_sha = gx_ids.sha256_of_obj(comp_obj)
                        conn.execute(
                            "INSERT INTO p0_execution_manifests(job_id, admission_json, admission_sha256, completion_json, completion_sha256) "
                            "VALUES(?,?,?,?,?)",
                            ("j_o", gx_ids.canonical_json(adm_obj), adm_sha, gx_ids.canonical_json(comp_obj), comp_sha),
                        )
                        conn.execute(
                            "INSERT INTO jobs(job_id, run_id, task_id, capability_id, capability_version, status, "
                            "idempotency_key, submit_intent_json, input_manifest_ref, outcome_json, created_at) "
                            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                            ("j_o", run_id, "t1", "literature-original", "5", "SUCCEEDED", "ik_o", "{}", "im_o", "{}", "2026-12-24T00:00:00Z"),
                        )
                        prov = {
                            "source_kind": "job_acquired",
                            "job_id": "j_o",
                            "completion_sha256": comp_sha,
                            "descriptor_ref": pub_d.artifact_ref,
                            "source_identity_status": "matched_accession",
                            "external_source": {"kind": "article", "accession": doi},
                        }
                        conn.execute(
                            "INSERT INTO sources(source_id, namespace, status, kind, tier, title, identifiers_json, "
                            "blob_artifact_ref, blob_sha256, bytes, media_type, parser, parser_version, text_coverage, "
                            "segments_count, sha256, origin, provenance_json, created_at, updated_at) "
                            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (
                                "src_1", run_id, "READY", "article", "PRIMARY", "Preprint v1", json.dumps({"doi": doi}),
                                pub_x.artifact_ref, xml_sha, len(xml_bytes), "application/xml", "jats", "v1", "FULL_TEXT",
                                2, xml_sha, "JOB_OUTPUT", json.dumps(prov), "2026-12-24T00:00:00Z", "2026-12-24T00:00:00Z",
                            ),
                        )
                        conn.execute(
                            "INSERT INTO p0_roots(root_key, run_id, thread_id, cwd, role, model, effort, brief, state) "
                            "VALUES(?,?,?,?,?,?,?,?,?)",
                            ("lead", run_id, "th_1", tmp, "lead", "gpt-5.4", "medium", "brief", "active"),
                        )
                        for idx, (seg_id, rid, tsha) in enumerate((
                            ("p1", "rcpt_1", "a" * 64),
                            ("p2", "rcpt_2", "b" * 64),
                        )):
                            conn.execute(
                                "INSERT INTO source_reads(receipt_id, source_id, segment_id, text_sha256, rendered, task_id, lease_id, principal, delivered_at) "
                                "VALUES(?,?,?,?,?,?,?,?,?)",
                                (rid, "src_1", seg_id, tsha, "text", "t1", "l1", "th_1", "2026-12-24T00:00:00Z"),
                            )
                        for cidx, res_obj in enumerate(read_payloads):
                            cid = f"call_{cidx}"
                            rendered = json.dumps({
                                k: (pub_x.artifact_ref if v == "__SRC__" else v)
                                for k, v in res_obj.items()
                            })
                            rendered = rendered.replace("__SRC__", pub_x.artifact_ref)
                            conn.execute(
                                "INSERT INTO p0_v6_native_calls(thread_id, turn_id, call_id, request_json) VALUES(?,?,?,?)",
                                ("th_1", "turn_1", cid, json.dumps({"tool": "gx_read_source", "arguments": {"source_ref": pub_x.artifact_ref}})),
                            )
                            conn.execute(
                                "INSERT INTO p0_root_calls(thread_id, call_id, turn_id, request_sha, result_json) VALUES(?,?,?,?,?)",
                                ("th_1", cid, "turn_1", "d" * 64, rendered),
                            )
                    return publication_coverage.report(conn, run_id)
                finally:
                    conn.close()

        # 1) Directory preview (no receipt_id) -> 0 receipts!
        rep_preview = _run_report_scenario([{"source_ref": "__SRC__", "segments": [{"segment_id": "p1", "label": "Intro"}]}])
        self.assertEqual(rep_preview["originals"][0]["read_receipts"], 0)
        self.assertEqual(rep_preview["windows"][0]["sources"][0]["scientific_access"]["located_full_text"], 0)

        # 2) Two single-segment reads -> 2 receipts, 2 distinct locations
        rep_single2 = _run_report_scenario([
            {"source_ref": "__SRC__", "segment_id": "p1", "receipt_id": "rcpt_1", "text_sha256": "a" * 64},
            {"source_ref": "__SRC__", "segment_id": "p2", "receipt_id": "rcpt_2", "text_sha256": "b" * 64},
        ])
        self.assertEqual(rep_single2["originals"][0]["read_receipts"], 2)
        self.assertEqual(rep_single2["originals"][0]["distinct_locations"], 2)
        self.assertEqual(rep_single2["windows"][0]["sources"][0]["scientific_access"]["located_full_text"], 1)

        # 3) Single batch gx_read_source returning segments_read with 2 valid receipts -> exact parity (2 receipts, 2 locations)!
        rep_batch = _run_report_scenario([{
            "source_ref": "__SRC__",
            "segments_read": [
                {"source_ref": "__SRC__", "segment_id": "p1", "receipt_id": "rcpt_1", "text_sha256": "a" * 64},
                {"source_ref": "__SRC__", "segment_id": "p2", "receipt_id": "rcpt_2", "text_sha256": "b" * 64},
            ],
        }])
        self.assertEqual(rep_batch["originals"][0]["read_receipts"], 2)
        self.assertEqual(rep_batch["originals"][0]["distinct_locations"], 2)
        self.assertEqual(rep_batch["originals"][0]["segment_ids"], ["p1", "p2"])
        self.assertEqual(
            rep_batch["windows"][0]["sources"][0]["scientific_access"],
            rep_single2["windows"][0]["sources"][0]["scientific_access"],
        )

    def test_11_pinned_preprint_epmc_no_hijack_jats_url_ver_and_biorxiv_doi_mismatch(self):
        """Codex #2 regressions:
        1) Frozen v1 bioRxiv candidate MUST NOT be hijacked by Europe PMC returning a newer v2 PMCID
           (both when pmcid is absent and when pmcid is pre-attached on the candidate).
        2) _extract_jats_url_version parses digit-preceded '...700009v2.source.xml' as '2' and rejects mismatch.
        3) api.biorxiv.org returning article B's DOI/abstract for article A MUST raise ValueError (never hand B to A).
        """
        doi_a = "10.64898/2026.07.01.700009"
        doi_b = "10.64898/2026.07.01.999999"

        # 2) Digit-preceded JATS URL version extraction & conflict rejection
        self.assertEqual(
            us._extract_jats_url_version(f"https://www.biorxiv.org/content/{doi_a}v2.source.xml"),
            "2",
        )
        self.assertEqual(
            us._extract_jats_url_version(f"https://www.biorxiv.org/content/{doi_a}v1.source.xml"),
            "1",
        )
        bad_url_detail = json.dumps({
            "collection": [{
                "doi": doi_a,
                "version": "1",
                "title": "Preprint A v1",
                "server": "biorxiv",
                "jatsxml": f"https://www.biorxiv.org/content/{doi_a}v2.source.xml",
            }]
        }).encode("utf-8")
        with self.assertRaises(ValueError):
            us._parse_biorxiv_detail(bad_url_detail, requested_version="1")

        # 1a) Frozen v1 candidate (no pmcid) + mock EPMC returning newer v2 PMCID -> MUST fetch exact v1, NEVER v2!
        jats_v1 = (
            f"<article><front><article-meta>"
            f"<article-id pub-id-type='doi'>{doi_a}</article-id>"
            f"<article-version>1</article-version>"
            f"</article-meta></front><body><p>Exact V1 body</p></body></article>"
        ).encode("utf-8")
        jats_v2_pmc = (
            f"<article><front><article-meta>"
            f"<article-id pub-id-type='pmc'>PMC999888</article-id>"
            f"<article-id pub-id-type='doi'>{doi_a}</article-id>"
            f"<article-version>2</article-version>"
            f"</article-meta></front><body><p>Wrong V2 body from EPMC</p></body></article>"
        ).encode("utf-8")
        cand_v1_no_pmc = {
            "schema": "gx.scholarly-candidates/2",
            "candidates": [{
                "provider": "biorxiv",
                "record_key": f"biorxiv:{doi_a}@v1",
                "version": "v1",
                "article_type": "preprint",
                "peer_review_status": "preprint_unreviewed",
                "canonical_ids": {"doi": doi_a, "biorxiv_doi": doi_a},
                "records": [{"provider": "biorxiv", "biorxiv_jatsxml_url": f"https://www.biorxiv.org/content/{doi_a}v1.source.xml"}],
            }],
        }
        cand_v1_with_pmc = {
            "schema": "gx.scholarly-candidates/2",
            "candidates": [{
                "provider": "biorxiv",
                "record_key": f"biorxiv:{doi_a}@v1",
                "version": "v1",
                "article_type": "preprint",
                "peer_review_status": "preprint_unreviewed",
                "canonical_ids": {"doi": doi_a, "biorxiv_doi": doi_a, "pmcid": "PMC999888"},
                "records": [{"provider": "biorxiv", "biorxiv_jatsxml_url": f"https://www.biorxiv.org/content/{doi_a}v1.source.xml"}],
            }],
        }
        bx_v1_v2 = json.dumps({
            "collection": [
                {"doi": doi_a, "version": "1", "title": "A v1", "server": "biorxiv", "jatsxml": f"https://www.biorxiv.org/content/{doi_a}v1.source.xml"},
                {"doi": doi_a, "version": "2", "title": "A v2", "server": "biorxiv", "jatsxml": f"https://www.biorxiv.org/content/{doi_a}v2.source.xml"},
            ]
        }).encode("utf-8")

        def _mock_epmc_hijack(url, **kw):
            if "europepmc.org" in url and "/search?" in url:
                return json.dumps({
                    "resultList": {"result": [{"doi": doi_a, "pmcid": "PMC999888", "isOpenAccess": "Y", "inEPMC": "Y"}]}
                }).encode("utf-8")
            if "PMC999888/fullTextXML" in url:
                return jats_v2_pmc
            if "api.biorxiv.org" in url:
                return bx_v1_v2
            if "v1.source.xml" in url:
                return jats_v1
            raise AssertionError(f"Unexpected URL: {url}")

        # Without PMCID on candidate: EPMC is skipped; exact v1 JATS returned!
        fname1, body1, desc1 = us.acquire_original(
            candidates_doc=cand_v1_no_pmc, record_key=f"biorxiv:{doi_a}@v1", download=_mock_epmc_hijack
        )
        self.assertEqual(fname1, "article.xml")
        self.assertIn(b"Exact V1 body", body1)
        self.assertNotIn(b"Wrong V2 body", body1)
        self.assertIn("preprint_version:v1", desc1["acquisition"])

        # With PMCID pre-attached on candidate: PMC JATS declaring v2 is REJECTED, falls through to exact bioRxiv v1!
        fname2, body2, desc2 = us.acquire_original(
            candidates_doc=cand_v1_with_pmc, record_key=f"biorxiv:{doi_a}@v1", download=_mock_epmc_hijack
        )
        self.assertEqual(fname2, "article.xml")
        self.assertIn(b"Exact V1 body", body2)
        self.assertNotIn(b"Wrong V2 body", body2)
        self.assertIn("preprint_version:v1", desc2["acquisition"])

        # If ONLY PMC JATS exists (no bioRxiv fallback) and declares v2 against pinned v1 -> fails closed!
        cand_pmc_only_v1 = {
            "schema": "gx.scholarly-candidates/2",
            "candidates": [{
                "provider": "europepmc",
                "record_key": "europepmc:PMC999888@v1",
                "version": "v1",
                "article_type": "preprint",
                "peer_review_status": "preprint_unreviewed",
                "canonical_ids": {"pmcid": "PMC999888"},
                "records": [{"provider": "europepmc"}],
            }],
        }
        with self.assertRaises(ValueError):
            us.acquire_original(
                candidates_doc=cand_pmc_only_v1, record_key="europepmc:PMC999888@v1", download=_mock_epmc_hijack
            )

        # 3) bioRxiv detail returning article B's DOI/abstract when asked for article A -> MUST raise ValueError!
        wrong_doi_payload = json.dumps({
            "collection": [{
                "doi": doi_b,
                "version": "1",
                "title": "Article B unrelated",
                "abstract": "Article B secret abstract that must never be handed to A",
                "server": "biorxiv",
            }]
        }).encode("utf-8")
        with self.assertRaises(ValueError) as ctx_doi:
            us.acquire_original(
                identifier=doi_a,
                download=lambda url, **kw: wrong_doi_payload if "api.biorxiv.org" in url else (_ for _ in ()).throw(AssertionError(f"Unexpected {url}")),
            )
        self.assertIn("DOI mismatch", str(ctx_doi.exception))

    def test_12_discover_replay_acquire_consistent_version_and_doi_isolation(self):
        """Codex R03 #1 end-to-end regressions (discover -> snapshot replay -> acquire_original):
        1) When Europe PMC has unversioned v1 summary and bioRxiv detail has [v1, v2] with distinct
           abstracts (and also when v2 lacks an abstract), discover and offline snapshot replay MUST
           project A@v2 consistently from v2 (never stamping EPMC v1 summary as v2's verified abstract),
           including when bioRxiv detail subsequently returns empty collection during acquire_original.
        2) When Europe PMC returns A without abstract and bioRxiv detail erroneously returns ONLY B
           (with B's abstract and B's published_doi), discover and replay MUST reject B so A inherits
           zero fields from B, and acquire_original fails closed on DOI mismatch.
        """
        doi_a = "10.64898/2026.08.15.710001"
        doi_b = "10.64898/2026.08.15.719999"
        pub_b = "10.1038/s41586-026-99999-9"

        # Case 1A: EPMC gives old v1 abstract; detail gives both v1 and v2 with distinct abstracts
        epmc_a_v1 = json.dumps({
            "hitCount": 1,
            "resultList": {"result": [{
                "source": "PPR", "id": "PPR710001", "doi": doi_a,
                "title": "Preprint A title v1", "journalTitle": "bioRxiv",
                "firstPublicationDate": "2026-08-15", "abstractText": "SUMMARY_V1_OLD_UNVERSIONED",
            }]},
        }).encode("utf-8")
        detail_a_v1_v2 = json.dumps({
            "collection": [
                {
                    "doi": doi_a, "version": "1", "title": "Preprint A title v1",
                    "date": "2026-08-15", "server": "biorxiv", "abstract": "SUMMARY_V1_DETAIL",
                },
                {
                    "doi": doi_a, "version": "2", "title": "Preprint A title v2 revised",
                    "date": "2026-08-25", "server": "biorxiv", "abstract": "SUMMARY_V2_REVISED",
                },
            ]
        }).encode("utf-8")

        def _dl_case1a(url, **kw):
            if "europepmc" in url:
                return epmc_a_v1
            if "api.biorxiv.org" in url:
                return detail_a_v1_v2
            raise AssertionError(f"Unexpected URL: {url}")

        cands_live, snap_1a = us.discover(query="testA", providers=("biorxiv",), download=_dl_case1a)
        cands_replay, _ = us.discover(
            query="", action="replay", snapshot=snap_1a,
            download=lambda url, **kw: (_ for _ in ()).throw(AssertionError(f"Replay must not hit network: {url}")),
        )
        for doc in (cands_live, cands_replay):
            self.assertEqual(len(doc["candidates"]), 1)
            c = doc["candidates"][0]
            self.assertEqual(c["record_key"], f"biorxiv:{doi_a}@v2")
            self.assertEqual(c["version"], "v2")
            self.assertEqual(c["title"], "Preprint A title v2 revised")
            self.assertEqual(c["abstract"], "SUMMARY_V2_REVISED")
            self.assertTrue(c["abstract_version_verified"])
            self.assertNotIn("SUMMARY_V1", c["abstract"])

        # Subsequent acquire_original when detail API returns empty collection: degrades to article-record.md
        # carrying SUMMARY_V2_REVISED + preprint_version:v2 (NEVER SUMMARY_V1!).
        empty_detail = json.dumps({"collection": []}).encode("utf-8")
        fn_1a, md_1a, desc_1a = us.acquire_original(
            candidates_doc=cands_replay,
            record_key=f"biorxiv:{doi_a}@v2",
            download=lambda url, **kw: empty_detail if "api.biorxiv.org" in url else (_ for _ in ()).throw(AssertionError(url)),
        )
        self.assertEqual(fn_1a, "article-record.md")
        self.assertIn(b"SUMMARY_V2_REVISED", md_1a)
        self.assertNotIn(b"SUMMARY_V1", md_1a)
        self.assertIn("preprint_version:v2", desc_1a["acquisition"])
        self.assertIn("fulltext_status:ABSTRACT_ONLY", desc_1a["acquisition"])

        # Case 1B: EPMC gives unversioned v1 abstract, bioRxiv v2 detail has NO abstract ->
        # search_snippet keeps exploratory text, verified abstract is None, and fallback acquire_original
        # produces honest METADATA_ONLY (NEVER stamps unversioned v1 text as v2 abstract!).
        detail_a_v2_no_abs = json.dumps({
            "collection": [{
                "doi": doi_a, "version": "2", "title": "Preprint A title v2 no-abs",
                "date": "2026-08-25", "server": "biorxiv", "abstract": "",
            }]
        }).encode("utf-8")
        cands_1b, snap_1b = us.discover(
            query="testA", providers=("biorxiv",),
            download=lambda url, **kw: epmc_a_v1 if "europepmc" in url else detail_a_v2_no_abs,
        )
        cands_1b_rep, _ = us.discover(query="", action="replay", snapshot=snap_1b, download=lambda *a, **k: (_ for _ in ()).throw(AssertionError()))
        for doc in (cands_1b, cands_1b_rep):
            c = doc["candidates"][0]
            self.assertEqual(c["version"], "v2")
            self.assertIsNone(c["abstract"])
            self.assertFalse(c["abstract_version_verified"])
            self.assertEqual(c.get("search_snippet"), "SUMMARY_V1_OLD_UNVERSIONED")
        fn_1b, md_1b, desc_1b = us.acquire_original(
            candidates_doc=cands_1b_rep,
            record_key=f"biorxiv:{doi_a}@v2",
            download=lambda url, **kw: empty_detail if "api.biorxiv.org" in url else (_ for _ in ()).throw(AssertionError(url)),
        )
        self.assertEqual(fn_1b, "article-record.md")
        self.assertNotIn(b"SUMMARY_V1_OLD_UNVERSIONED", md_1b)
        self.assertIn("fulltext_status:METADATA_ONLY", desc_1b["acquisition"])
        self.assertIn("preprint_version:v2", desc_1b["acquisition"])

        # Case 2: EPMC returns A with NO abstract; bioRxiv detail returns ONLY B (with B's abstract & published_doi) ->
        # A MUST inherit ZERO fields from B in both discover and replay, and acquire_original rejects B with DOI mismatch!
        epmc_a_no_abs = json.dumps({
            "hitCount": 1,
            "resultList": {"result": [{
                "source": "PPR", "id": "PPR710001", "doi": doi_a,
                "title": "Preprint A clean title", "journalTitle": "bioRxiv",
                "firstPublicationDate": "2026-08-15",
            }]},
        }).encode("utf-8")
        detail_only_b = json.dumps({
            "collection": [{
                "doi": doi_b, "version": "3", "title": "Wrong Article B",
                "date": "2026-08-28", "server": "biorxiv",
                "abstract": "SECRET_ABSTRACT_OF_B", "published": pub_b,
            }]
        }).encode("utf-8")
        cands_2, snap_2 = us.discover(
            query="testA", providers=("biorxiv",),
            download=lambda url, **kw: epmc_a_no_abs if "europepmc" in url else detail_only_b,
        )
        cands_2_rep, _ = us.discover(query="", action="replay", snapshot=snap_2, download=lambda *a, **k: (_ for _ in ()).throw(AssertionError()))
        for doc in (cands_2, cands_2_rep):
            self.assertEqual(len(doc["candidates"]), 1)
            c = doc["candidates"][0]
            self.assertEqual(c["canonical_ids"]["doi"], doi_a)
            self.assertIsNone(c["version"])
            self.assertIsNone(c["abstract"])
            self.assertNotIn("published_doi", c["canonical_ids"])
            self.assertEqual(c["title"], "Preprint A clean title")
        with self.assertRaises(ValueError) as ctx_b:
            us.acquire_original(
                candidates_doc=cands_2_rep,
                record_key=cands_2_rep["candidates"][0]["record_key"],
                download=lambda url, **kw: detail_only_b if "api.biorxiv.org" in url else (_ for _ in ()).throw(AssertionError(url)),
            )
        self.assertIn("DOI mismatch", str(ctx_b.exception))

    def test_13_crossref_has_preprint_never_hijacks_journal_edition_and_legacy_unverified_preprint(self):
        """Codex R04 #1 regressions:
        1) Bidirectional cluster (EPMC journal B + Crossref journal B with has-preprint->A + bioRxiv A v2):
           - Both editions cluster into ONE work_cluster_id.
           - Journal B keeps standalone_identifier=B, has NO own biorxiv_doi, selects B on identifier=B,
             and acquires ONLY journal B's JOURNAL_ABSTRACT (NEVER requests bioRxiv A or stamps DRAFT_ABSTRACT
             with Nature/peer_reviewed_journal!).
           - Preprint A keeps standalone_identifier=A, selects ONLY A on identifier=A, and acquires ONLY A's
             DRAFT_ABSTRACT with preprint_version:v2 / preprint_unreviewed.
           - Crossref-only journal B with has-preprint->A likewise NEVER requests bioRxiv A!
        2) Compatibility guard: a legacy /2 versioned preprint candidate missing abstract_version_verified
           fails closed to METADATA_ONLY (never stamps unverified OLD_V1 as v2) when detail is empty.
        """
        doi_a = "10.64898/2026.08.15.710001"
        doi_b = "10.1038/s41586-026-99999-9"

        epmc_journal_b = json.dumps({
            "hitCount": 1,
            "resultList": {"result": [{
                "source": "MED", "id": "40099999", "pmid": "40099999", "doi": doi_b,
                "title": "JOURNAL_TITLE_B", "journalTitle": "Nature",
                "journalIssn": "0028-0836", "firstPublicationDate": "2026-09-10",
                "isOpenAccess": "N", "inEPMC": "N",
                "pubTypeList": {"pubType": ["Journal Article"]},
                "abstractText": "JOURNAL_ABSTRACT_B",
            }]},
        }).encode("utf-8")
        crossref_journal_b = json.dumps({
            "message": {
                "total-results": 1,
                "items": [{
                    "DOI": doi_b,
                    "type": "journal-article",
                    "ISSN": ["0028-0836"],
                    "title": ["JOURNAL_TITLE_B"],
                    "container-title": ["Nature"],
                    "issued": {"date-parts": [[2026, 9, 10]]},
                    "relation": {"has-preprint": [{"id-type": "doi", "id": doi_a}]},
                }],
            }
        }).encode("utf-8")
        epmc_biorxiv_a = json.dumps({
            "hitCount": 1,
            "resultList": {"result": [{
                "source": "PPR", "id": "PPR710001", "doi": doi_a,
                "title": "DRAFT_TITLE_A", "journalTitle": "bioRxiv",
                "firstPublicationDate": "2026-08-15",
            }]},
        }).encode("utf-8")
        detail_biorxiv_a = json.dumps({
            "collection": [{
                "doi": doi_a, "version": "2", "title": "DRAFT_TITLE_A",
                "date": "2026-08-20", "server": "biorxiv",
                "abstract": "DRAFT_ABSTRACT_A", "published": doi_b,
            }]
        }).encode("utf-8")

        def _dl_disc(url, **kw):
            if "api.crossref.org" in url:
                return crossref_journal_b
            if "api.biorxiv.org" in url:
                return detail_biorxiv_a
            if "europepmc" in url and "SRC%3APPR" in url:
                return epmc_biorxiv_a
            if "europepmc" in url:
                return epmc_journal_b
            raise AssertionError(f"Unexpected URL: {url}")

        cands_live, snap = us.discover(query="biCluster", providers=("europepmc", "crossref", "biorxiv"), download=_dl_disc)
        cands_rep, _ = us.discover(
            query="", action="replay", snapshot=snap,
            download=lambda *a, **k: (_ for _ in ()).throw(AssertionError("Replay must not call network")),
        )

        for doc in (cands_live, cands_rep):
            self.assertEqual(len(doc["candidates"]), 2)
            by_type = {c["article_type"]: c for c in doc["candidates"]}
            cand_j = by_type["primary_research"]
            cand_p = by_type["preprint"]
            # Same study cluster, strictly isolated edition identities & standalone_identifiers!
            self.assertEqual(cand_j["work_cluster_id"], cand_p["work_cluster_id"])
            self.assertEqual(cand_j["next_action"]["standalone_identifier"], doi_b)
            self.assertEqual(cand_p["next_action"]["standalone_identifier"], doi_a)
            self.assertNotIn("biorxiv_doi", cand_j["canonical_ids"])
            self.assertEqual(cand_j["canonical_ids"].get("related_preprint_doi"), doi_a)
            self.assertEqual(cand_p["canonical_ids"].get("published_doi"), doi_b)

            # Selecting by identifier hits strictly the matching edition (never ambiguous!)
            sel_j = us.resolve_original_target(candidates_doc=doc, identifier=doi_b)
            sel_p = us.resolve_original_target(candidates_doc=doc, identifier=doi_a)
            self.assertEqual(sel_j["candidate"]["record_key"], cand_j["record_key"])
            self.assertEqual(sel_p["candidate"]["record_key"], cand_p["record_key"])
            self.assertIsNone(sel_j["biorxiv_doi"])

        # Acquire journal B -> MUST NEVER call api.biorxiv.org or return DRAFT_ABSTRACT_A!
        cand_j_rk = next(c["record_key"] for c in cands_rep["candidates"] if c["article_type"] == "primary_research")
        cand_p_rk = next(c["record_key"] for c in cands_rep["candidates"] if c["article_type"] == "preprint")
        called_j = []
        def _dl_acq_j(url, **kw):
            called_j.append(url)
            if "api.biorxiv.org" in url:
                raise AssertionError(f"Journal acquisition MUST NEVER touch bioRxiv: {url}")
            if "europepmc" in url:
                return epmc_journal_b
            raise AssertionError(f"Unexpected URL: {url}")

        fn_j, md_j, desc_j = us.acquire_original(candidates_doc=cands_rep, record_key=cand_j_rk, download=_dl_acq_j)
        self.assertEqual(fn_j, "article-record.md")
        self.assertIn(b"JOURNAL_TITLE_B", md_j)
        self.assertIn(b"JOURNAL_ABSTRACT_B", md_j)
        self.assertNotIn(b"DRAFT_TITLE_A", md_j)
        self.assertNotIn(b"DRAFT_ABSTRACT_A", md_j)
        self.assertEqual(desc_j["external_source"]["accession"], doi_b)
        self.assertIn("peer_review_status:peer_reviewed_journal", desc_j["acquisition"])

        # Acquire preprint A -> fetches ONLY bioRxiv A with DRAFT_ABSTRACT_A & preprint_version:v2!
        fn_p, md_p, desc_p = us.acquire_original(
            candidates_doc=cands_rep,
            record_key=cand_p_rk,
            download=lambda url, **kw: detail_biorxiv_a if "api.biorxiv.org" in url else (_ for _ in ()).throw(AssertionError(url)),
        )
        self.assertEqual(fn_p, "article-record.md")
        self.assertIn(b"DRAFT_TITLE_A", md_p)
        self.assertIn(b"DRAFT_ABSTRACT_A", md_p)
        self.assertNotIn(b"JOURNAL_ABSTRACT_B", md_p)
        self.assertEqual(desc_p["external_source"]["accession"], doi_a)
        self.assertIn("preprint_version:v2", desc_p["acquisition"])
        self.assertIn("peer_review_status:preprint_unreviewed", desc_p["acquisition"])

        # Crossref-only journal B (has-preprint->A) MUST ALSO never touch bioRxiv A!
        cands_cr, _ = us.discover(query="crOnly", providers=("crossref",), download=lambda url, **kw: crossref_journal_b)
        self.assertEqual(len(cands_cr["candidates"]), 1)
        cr_rk = cands_cr["candidates"][0]["record_key"]
        self.assertEqual(cands_cr["candidates"][0]["next_action"]["standalone_identifier"], doi_b)
        fn_cr, md_cr, desc_cr = us.acquire_original(
            candidates_doc=cands_cr,
            record_key=cr_rk,
            download=lambda url, **kw: (
                (_ for _ in ()).throw(AssertionError(f"Crossref journal MUST NOT hit bioRxiv: {url}"))
                if "api.biorxiv.org" in url
                else (json.dumps({"resultList": {"result": []}}).encode("utf-8") if "europepmc" in url else json.dumps({"message": {"DOI": doi_b, "title": ["JOURNAL_TITLE_B"], "ISSN": ["0028-0836"], "type": "journal-article"}}).encode("utf-8"))
            ),
        )
        self.assertEqual(fn_cr, "article-record.md")
        self.assertEqual(desc_cr["external_source"]["accession"], doi_b)
        self.assertNotIn(b"DRAFT_ABSTRACT_A", md_cr)

        # 2) Legacy /2 versioned preprint candidate missing abstract_version_verified -> fails closed to METADATA_ONLY!
        legacy_unverified_doc = {
            "schema": "gx.scholarly-candidates/2",
            "candidates": [{
                "provider": "biorxiv",
                "record_key": f"biorxiv:{doi_a}@v2",
                "title": "Legacy A v2",
                "journal": "bioRxiv",
                "version": "v2",
                "article_type": "preprint",
                "peer_review_status": "preprint_unreviewed",
                "canonical_ids": {"doi": doi_a, "biorxiv_doi": doi_a},
                "abstract": "OLD_V1_UNVERIFIED_LEGACY",
                "records": [{"provider": "biorxiv"}],
            }],
        }
        fn_leg, md_leg, desc_leg = us.acquire_original(
            candidates_doc=legacy_unverified_doc,
            record_key=f"biorxiv:{doi_a}@v2",
            download=lambda url, **kw: json.dumps({"collection": []}).encode("utf-8"),
        )
        self.assertEqual(fn_leg, "article-record.md")
        self.assertNotIn(b"OLD_V1_UNVERIFIED_LEGACY", md_leg)
        self.assertIn("fulltext_status:METADATA_ONLY", desc_leg["acquisition"])
        self.assertIn("preprint_version:v2", desc_leg["acquisition"])

    def test_14_unidirectional_work_relations_cross_page_and_multi_source_dedup(self):
        """Codex R05 #1 regressions:
        1) One-sided B declares has-preprint -> A (and multiple has-preprint links preserved!), A has NO published_doi:
           - Single page (3 providers), split into 2 pages ([B_page, A_page] and [A_page, B_page]), and offline replay
             ALL yield unique_publications.count == 1 and distinct_editions == 2!
           - Reading ONLY A NEVER credits verified_full_text or located_full_text to journal B!
        2) One-sided Crossref posted-content A declares is-preprint-of -> B while bioRxiv A v2 detail omits published_doi:
           - Combined with EPMC B in BOTH provider orders (and split across 2 pages & replay) ALL yield
             unique_publications.count == 1, distinct_editions == 2, distinct_work_clusters == 1!
           - Reading ONLY A STILL never credits journal B!
        3) Negative control: removing ALL explicit relation links keeps unique_publications.count == 2!
        """
        doi_a1 = "10.64898/2026.08.15.710001"
        doi_a2 = "10.64898/2026.08.15.710002"
        doi_b = "10.1038/s41586-026-99999-9"

        epmc_b = json.dumps({
            "hitCount": 1,
            "resultList": {"result": [{
                "source": "MED", "id": "40099999", "pmid": "40099999", "doi": doi_b,
                "title": "JOURNAL_B", "journalTitle": "Nature", "journalIssn": "0028-0836",
                "firstPublicationDate": "2026-09-10", "isOpenAccess": "N", "inEPMC": "N",
                "pubTypeList": {"pubType": ["Journal Article"]}, "abstractText": "JOURNAL_ABS_B",
            }]},
        }).encode("utf-8")
        epmc_a1 = json.dumps({
            "hitCount": 1,
            "resultList": {"result": [{
                "source": "PPR", "id": "PPR710001", "doi": doi_a1,
                "title": "DRAFT_A1", "journalTitle": "bioRxiv", "firstPublicationDate": "2026-08-15",
            }]},
        }).encode("utf-8")
        detail_a1_no_pub = json.dumps({
            "collection": [{
                "doi": doi_a1, "version": "2", "title": "DRAFT_A1_V2",
                "date": "2026-08-20", "server": "biorxiv", "abstract": "DRAFT_ABS_A1_V2",
                "published": "NA",
            }]
        }).encode("utf-8")

        # 1) ONLY B declares has-preprint (including multiple has-preprint DOIs: [doi_a1, doi_a2] so first is not overwritten!)
        cr_b_has_pre = json.dumps({
            "message": {
                "total-results": 1,
                "items": [{
                    "DOI": doi_b, "type": "journal-article", "ISSN": ["0028-0836"],
                    "title": ["JOURNAL_B"], "container-title": ["Nature"],
                    "issued": {"date-parts": [[2026, 9, 10]]},
                    "relation": {"has-preprint": [
                        {"id-type": "doi", "id": doi_a1},
                        {"id-type": "doi", "id": doi_a2},
                    ]},
                }],
            }
        }).encode("utf-8")

        def _dl_case1(url, **kw):
            if "api.crossref.org" in url:
                return cr_b_has_pre
            if "api.biorxiv.org" in url:
                return detail_a1_no_pub
            if "europepmc" in url and "SRC%3APPR" in url:
                return epmc_a1
            return epmc_b

        def _page(doc, jid, ref):
            return {**doc, "job_id": jid, "artifact_ref": ref}

        orig_a1_read = {
            "accession": doi_a1,
            "preprint_version": "v2",
            "sha256": "a" * 64,
            "job_id": "j_orig_a1",
            "artifact_ref": "gxa_orig_a1",
            "input_candidates": ["gxa_p_a"],
            "read_receipts": 1,
            "distinct_locations": 1,
            "segment_ids": ["p1"],
            "text_coverage": "FULL_TEXT",
            "source_identity_status": "matched_accession",
        }

        # Single-page + replay
        c1_all, s1_all = us.discover(query="q1", providers=("europepmc", "crossref", "biorxiv"), download=_dl_case1)
        c1_all_rep, _ = us.discover(query="", action="replay", snapshot=s1_all, download=lambda *a, **k: (_ for _ in ()).throw(AssertionError()))
        for doc in (c1_all, c1_all_rep):
            self.assertEqual(doc["distinct_work_clusters"], 1)
            # Multiple has-preprint DOIs BOTH preserved in related_work_dois!
            jb = next(c for c in doc["candidates"] if c["article_type"] == "primary_research")
            self.assertIn(doi_a1, jb["canonical_ids"].get("related_work_dois", ()))
            self.assertIn(doi_a2, jb["canonical_ids"].get("related_work_dois", ()))
            cov = publication_coverage.summarize([_page(doc, "j1", "gxa_all")], [orig_a1_read])
            self.assertEqual(cov["unique_publications"]["count"], 1)
            self.assertEqual(cov["unique_publications"]["distinct_editions"], 2)
            by_src = {w["provider"]: w["scientific_access"] for w in cov["windows"][0]["sources"]}
            self.assertEqual(by_src["biorxiv"]["verified_full_text"], 1)
            self.assertEqual(by_src["biorxiv"]["located_full_text"], 1)
            self.assertEqual(by_src["europepmc"]["verified_full_text"], 0)
            self.assertEqual(by_src["europepmc"]["located_full_text"], 0)

        # Split into 2 separate pages (B page vs A page) in BOTH orders + offline replay!
        c1_b, s1_b = us.discover(query="qb", providers=("europepmc", "crossref"), download=_dl_case1)
        c1_a, s1_a = us.discover(query="qa", providers=("biorxiv",), download=_dl_case1)
        c1_b_rep, _ = us.discover(query="", action="replay", snapshot=s1_b, download=lambda *a, **k: (_ for _ in ()).throw(AssertionError()))
        c1_a_rep, _ = us.discover(query="", action="replay", snapshot=s1_a, download=lambda *a, **k: (_ for _ in ()).throw(AssertionError()))
        for pb, pa in ((c1_b, c1_a), (c1_b_rep, c1_a_rep)):
            for ordered in ([_page(pb, "jb", "gxa_p_b"), _page(pa, "ja", "gxa_p_a")], [_page(pa, "ja", "gxa_p_a"), _page(pb, "jb", "gxa_p_b")]):
                cov = publication_coverage.summarize(ordered, [orig_a1_read])
                self.assertEqual(cov["unique_publications"]["count"], 1)
                self.assertEqual(cov["unique_publications"]["distinct_editions"], 2)
                b_win = next(w for w in cov["windows"] if w["candidates_ref"] == "gxa_p_b")
                a_win = next(w for w in cov["windows"] if w["candidates_ref"] == "gxa_p_a")
                self.assertEqual(b_win["sources"][0]["scientific_access"]["verified_full_text"], 0)
                self.assertEqual(b_win["sources"][0]["scientific_access"]["located_full_text"], 0)
                self.assertEqual(a_win["sources"][0]["scientific_access"]["verified_full_text"], 1)
                self.assertEqual(a_win["sources"][0]["scientific_access"]["located_full_text"], 1)

        # 2) ONLY Crossref posted-content A declares is-preprint-of -> B while bioRxiv A v2 omits published_doi!
        cr_a_is_pre = json.dumps({
            "message": {
                "total-results": 1,
                "items": [{
                    "DOI": doi_a1, "type": "posted-content",
                    "title": ["DRAFT_A1"], "container-title": ["bioRxiv"],
                    "issued": {"date-parts": [[2026, 8, 15]]},
                    "relation": {"is-preprint-of": [{"id-type": "doi", "id": doi_b}]},
                }],
            }
        }).encode("utf-8")

        def _dl_case2(url, **kw):
            if "api.crossref.org" in url:
                return cr_a_is_pre
            if "api.biorxiv.org" in url:
                return detail_a1_no_pub
            if "europepmc" in url and "SRC%3APPR" in url:
                return epmc_a1
            return epmc_b

        # Both provider orders + replay + split pages
        for provs in (("europepmc", "crossref", "biorxiv"), ("biorxiv", "crossref", "europepmc")):
            c2, s2 = us.discover(query="q2", providers=provs, download=_dl_case2)
            c2_rep, _ = us.discover(query="", action="replay", snapshot=s2, download=lambda *a, **k: (_ for _ in ()).throw(AssertionError()))
            for doc in (c2, c2_rep):
                self.assertEqual(doc["distinct_work_clusters"], 1)
                cov = publication_coverage.summarize([_page(doc, "j2", "gxa_p_a")], [orig_a1_read])
                self.assertEqual(cov["unique_publications"]["count"], 1)
                self.assertEqual(cov["unique_publications"]["distinct_editions"], 2)
                by_src = {w["provider"]: w["scientific_access"] for w in cov["windows"][0]["sources"]}
                self.assertEqual(by_src["biorxiv"]["verified_full_text"], 1)
                self.assertEqual(by_src["europepmc"]["verified_full_text"], 0)
                self.assertEqual(by_src["europepmc"]["located_full_text"], 0)

        c2_b, _ = us.discover(query="qb2", providers=("europepmc",), download=_dl_case2)
        c2_a, _ = us.discover(query="qa2", providers=("crossref", "biorxiv"), download=_dl_case2)
        for ordered in ([_page(c2_b, "jb2", "gxa_p_b"), _page(c2_a, "ja2", "gxa_p_a")], [_page(c2_a, "ja2", "gxa_p_a"), _page(c2_b, "jb2", "gxa_p_b")]):
            cov = publication_coverage.summarize(ordered, [orig_a1_read])
            self.assertEqual(cov["unique_publications"]["count"], 1)
            self.assertEqual(cov["unique_publications"]["distinct_editions"], 2)

        # 3) Negative control: removing ALL explicit relation links MUST keep 2 independent studies!
        cr_b_no_rel = json.dumps({
            "message": {
                "total-results": 1,
                "items": [{
                    "DOI": doi_b, "type": "journal-article", "ISSN": ["0028-0836"],
                    "title": ["JOURNAL_B"], "container-title": ["Nature"],
                    "issued": {"date-parts": [[2026, 9, 10]]},
                }],
            }
        }).encode("utf-8")
        c_neg, _ = us.discover(
            query="qneg", providers=("europepmc", "crossref", "biorxiv"),
            download=lambda url, **kw: cr_b_no_rel if "api.crossref.org" in url else (detail_a1_no_pub if "api.biorxiv.org" in url else (epmc_a1 if "SRC%3APPR" in url else epmc_b)),
        )
        self.assertEqual(c_neg["distinct_work_clusters"], 2)
        cov_neg = publication_coverage.summarize([_page(c_neg, "jneg", "gxa_neg")], [])
        self.assertEqual(cov_neg["unique_publications"]["count"], 2)
        self.assertEqual(cov_neg["unique_publications"]["distinct_editions"], 2)


if __name__ == "__main__":
    unittest.main()
