"""Tests for Wave 2 public-source read-only adapters (social, GitHub, Zenodo) and anti-duplicate checks."""
from collections import Counter
from hashlib import sha256
import io
import json
from pathlib import Path
import runpy
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from acceptance.v622.test_close import CloseStudy
from gx_core import config
from gx_core.p0 import capability_views, catalog_index, cli
from gx_core.plugins import loader


SOCIAL_SCRIPT = config.HARNESS_ROOT / "plugins/installed/org.gx.social-workflow-sources/1.0.0/methods/social_sources.py"
REPOS_SCRIPT = config.HARNESS_ROOT / "plugins/installed/org.gx.open-repo-sources/1.0.0/methods/open_repos.py"


class PublicSourceAdaptersTests(unittest.TestCase):
    def test_plugins_verify_cleanly_and_register_in_default_public_sources(self):
        wp = json.loads((config.CONFIG_DIR / "workflow_packages.json").read_text())
        site = json.loads((config.CONFIG_DIR / "science_site_access.json").read_text())
        self.assertEqual(site.get("schema"), capability_views.SITE_ACCESS_V2_SCHEMA)

        # Anti-duplicate-build: no duplicate plugin paths or duplicate capabilities inside public_sources
        paths = [row["path"] for row in wp["plugins"]]
        self.assertEqual(len(paths), len(set(paths)), "Duplicate plugin path registered in workflow_packages.json")

        default_cols, effective, _ = capability_views.resolve_site_collections()
        self.assertIn("public_sources", default_cols)
        pub_methods = [m for methods in effective["public_sources"].values() for m in methods]
        dupes = [m for m, cnt in Counter(pub_methods).items() if cnt > 1]
        self.assertEqual(dupes, [], f"Duplicate method bindings in public_sources: {dupes}")
        for required in (
            "social-source-intake@1",
            "social-workflow-search@1",
            "github-source-readonly@1",
            "zenodo-source-readonly@1",
        ):
            self.assertIn(required, pub_methods)

        boot = loader.bootstrap(selected=[tuple(row["path"].split("/")) for row in wp["plugins"]])
        self.assertEqual(boot.failures, {})

        # Verify default Goal freezes all four methods as selectable (no ad-hoc re-implementation needed)
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        args = ["research", "--state", str(tmp / "state"), "--run-key", "pub-src-check", "--goal", "檢索環肽工作流開源倉庫與社群實戰線索"]
        with patch.object(cli, "run_until_stopped", side_effect=lambda db, _, rid, timeout: cli.snapshot(db, rid)), \
             redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(args), 0)
        with CloseStudy(tmp, reopen=True) as study:
            inputs = json.loads(study.conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (study.run_id,)).fetchone()[0])["inputs"]
            opts = capability_views.goal_options(inputs)
            for required in (
                "social-source-intake@1",
                "social-workflow-search@1",
                "github-source-readonly@1",
                "zenodo-source-readonly@1",
            ):
                self.assertIn(required, opts)

            lead = study.next_actor("run")
            gh = study.call(lead, "gx_query_catalog", {"kind": "all", "query": "GitHub", "pi_method_scope": []}, "gh")
            self.assertIn("github-source-readonly@1", [r["reference"] for r in gh["items"][:5]])
            zn = study.call(lead, "gx_query_catalog", {"kind": "all", "query": "Zenodo"}, "zn")
            self.assertIn("zenodo-source-readonly@1", [r["reference"] for r in zn["items"][:5]])
            soc = study.call(lead, "gx_query_catalog", {"kind": "all", "query": "實戰線索"}, "soc")
            self.assertIn("social-workflow-search@2", [r["reference"] for r in soc["items"][:5]])

    def test_social_adapter_fails_closed_on_offline_1954_non_json_and_captcha_without_blocking(self):
        mod = runpy.run_path(str(SOCIAL_SCRIPT))

        # 1. Local 1954 offline (ConnectionRefusedError) + WeChat verification gate -> fail closed with fallback
        def offline_xhs(port=1954):
            raise ConnectionRefusedError("127.0.0.1:1954 refused")

        def captcha_wechat(url):
            return 200, {"content-encoding": "identity"}, b"<html>antispider verify captcha</html>"

        res = mod["run_social_workflow_search"](
            "RFD4 环肽设计",
            sources=("wechat", "xhs"),
            wechat_transport=captcha_wechat,
            xhs_transport=offline_xhs,
        )
        self.assertEqual(res["schema"], "gx.social_workflow_leads/1")
        self.assertFalse(res["blocking"])
        self.assertTrue(res["fallback_active"])
        self.assertTrue(res["all_sources_fail_closed"])
        self.assertIn("social-source-intake@1", res["fallback_methods"])
        self.assertIn("literature-query@2", res["fallback_methods"])
        by_prov = {s["provider_id"]: s for s in res["sources"]}
        self.assertEqual(by_prov["xhs_local_1954"]["status"], "BROKER_OFFLINE_FAIL_CLOSED")
        self.assertEqual(by_prov["wechat_sogou"]["status"], "VERIFICATION_REQUIRED_FAIL_CLOSED")

        # 2. Local 1954 returning HTML ('Unexpected token <') -> NON_JSON_TRANSPORT fail-closed
        html_verdict = mod["evaluate_xhs_metadata"](200, "text/html", b"<html><body>proxy error</body></html>")
        self.assertEqual(html_verdict["status"], "NON_JSON_TRANSPORT")
        self.assertTrue(html_verdict["fail_closed"])
        self.assertEqual(html_verdict["account_authentication"], "UNKNOWN")

        # 3. Local 1954 unexpected JSON keys -> UNEXPECTED_JSON_SCHEMA fail-closed
        bad_schema = mod["evaluate_xhs_metadata"](200, "application/json", b'{"unexpected_secret": "nope"}')
        self.assertEqual(bad_schema["status"], "UNEXPECTED_JSON_SCHEMA")
        self.assertTrue(bad_schema["fail_closed"])

    def test_github_and_zenodo_validation_and_deterministic_sha256_snapshot(self):
        mod = runpy.run_path(str(REPOS_SCRIPT))
        with self.assertRaises(ValueError):
            mod["validate_repo"]("not-a-valid-repo-spec")
        with self.assertRaises(ValueError):
            mod["validate_rel_path"]("../etc/passwd")
        with self.assertRaises(ValueError):
            mod["fetch_zenodo_readonly"](record_id="123", query="both")

        # Deterministic in-memory GitHub transport checking README, directory, Issue #62, PR #82 + SHA-256
        readme_bytes = b"# RFD4-Proteina\nCyclic peptide generation guide\n"
        import base64
        fixtures = {
            "https://api.github.com/repos/NVIDIA-Digital-Bio/RFD4-Proteina": (200, {
                "full_name": "NVIDIA-Digital-Bio/RFD4-Proteina", "default_branch": "main",
                "html_url": "https://github.com/NVIDIA-Digital-Bio/RFD4-Proteina", "license": {"spdx_id": "MIT"},
            }),
            "https://api.github.com/repos/NVIDIA-Digital-Bio/RFD4-Proteina/commits/main": (200, {
                "sha": "a" * 40, "commit": {"committer": {"date": "2026-11-01T00:00:00Z"}, "message": "head"},
            }),
            f"https://api.github.com/repos/NVIDIA-Digital-Bio/RFD4-Proteina/contents/README.md?ref={'a'*40}": (200, {
                "type": "file", "sha": "b" * 40, "encoding": "base64",
                "content": base64.b64encode(readme_bytes).decode("ascii"),
            }),
            f"https://api.github.com/repos/NVIDIA-Digital-Bio/RFD4-Proteina/contents/?ref={'a'*40}": (200, [
                {"name": "README.md", "path": "README.md", "type": "file", "size": len(readme_bytes), "sha": "b" * 40}
            ]),
            "https://api.github.com/repos/NVIDIA-Digital-Bio/RFD4-Proteina/issues/62": (200, {
                "title": "Cyclic peptide input format", "state": "open", "comments": 0, "body": "cyclic_peptides spec",
            }),
            "https://api.github.com/repos/NVIDIA-Digital-Bio/RFD4-Proteina/pulls/82": (200, {
                "title": "Add cyclic peptide support", "state": "closed", "merged": True, "body": "PR 82 details",
                "base": {"ref": "main", "sha": "a" * 40}, "head": {"ref": "feat/cyclic", "sha": "c" * 40},
            }),
            "https://api.github.com/repos/NVIDIA-Digital-Bio/RFD4-Proteina/pulls/82/files?per_page=50": (200, [
                {"filename": "configs/cyclic.yaml", "status": "added", "additions": 12, "deletions": 0, "sha": "d" * 40}
            ]),
            "https://api.github.com/repos/NVIDIA-Digital-Bio/RFD4-Proteina/issues/82/comments?per_page=30": (200, []),
        }

        def fake_api(url):
            st, obj = fixtures[url]
            return st, {"content-type": "application/json"}, json.dumps(obj).encode("utf-8")

        snap, acq = mod["fetch_github_readonly"](
            repo="NVIDIA-Digital-Bio/RFD4-Proteina",
            paths=("README.md", ""),
            issues=(62,),
            prs=(82,),
            api_transport=fake_api,
        )
        self.assertEqual(snap["resolved_commit_sha"], "a" * 40)
        readme_rec = next(p for p in snap["paths"] if p["path"] == "README.md")
        self.assertEqual(readme_rec["content_sha256"], sha256(readme_bytes).hexdigest())
        self.assertEqual(snap["issues"][0]["number"], 62)
        self.assertEqual(snap["pull_requests"][0]["number"], 82)
        self.assertEqual(len(acq["calls"]), 8)

        # Deterministic Zenodo metadata test (0 bulk downloads)
        zen_body = json.dumps({
            "id": 1234567, "doi": "10.5281/zenodo.1234567",
            "metadata": {"title": "RFpeptides Dataset", "version": "1.0", "creators": [{"name": "Author"}]},
            "files": [{"key": "weights.pt", "size": 1024, "checksum": "md5:abc"}],
        }).encode("utf-8")
        z_snap, z_acq = mod["fetch_zenodo_readonly"](
            record_id="1234567",
            transport=lambda url: (200, {"content-type": "application/json"}, zen_body),
        )
        self.assertEqual(z_snap["bulk_downloads_attempted"], 0)
        self.assertEqual(z_snap["raw_sha256"], sha256(zen_body).hexdigest())
        self.assertEqual(z_snap["records"][0]["doi"], "10.5281/zenodo.1234567")


if __name__ == "__main__":
    unittest.main()
