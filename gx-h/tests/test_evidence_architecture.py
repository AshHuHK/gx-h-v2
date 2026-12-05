"""Keep cursor/custody decisions out of producers and formatters."""
import ast
from pathlib import Path
import unittest

BASE = Path(__file__).resolve().parents[1] / "gx_core"


def syntax(name):
    return ast.parse((BASE / (name + ".py")).read_text())


def calls(tree):
    return {node.func.attr if isinstance(node.func, ast.Attribute) else node.func.id
            for node in ast.walk(tree) if isinstance(node, ast.Call) and isinstance(node.func, (ast.Name, ast.Attribute))}


class EvidenceArchitecture(unittest.TestCase):
    def test_query_and_source_state_belong_to_the_existing_source_module(self):
        trees = {p.stem: ast.parse(p.read_text()) for p in (BASE / "p0").glob("*.py")}
        self.assertEqual([name for name, tree in trees.items() if any(isinstance(n, ast.ClassDef)
                         and n.name == "EvidenceQuery" for n in ast.walk(tree))], ["v62_sources"])
        # Reading the raw status to return an original is legitimate; testing its
        # value to decide eligibility in a second SQL query duplicates the policy.
        for name, tree in trees.items():
            if name == "v62_sources":
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    query = node.value.lower()
                    if "select " in query and ("from sources" in query or "join sources" in query):
                        self.assertNotIn("'retracted'", query, name)
        removed = {"_sourced_conclusions", "_SENTENCE", "_matching_sentences"}
        self.assertFalse(removed & {n.id for n in ast.walk(trees["research_report"]) if isinstance(n, ast.Name)})
        self.assertFalse(removed & {n.name for n in ast.walk(trees["research_report"]) if isinstance(n, ast.FunctionDef)})

    def test_markdown_and_json_renderers_cannot_query_custody(self):
        for name in ("research_page", "report_view"):
            tree = syntax("p0/" + name)
            for n in ast.walk(tree):
                if isinstance(n, ast.ImportFrom):
                    self.assertFalse(set((n.module or "").split(".")) &
                                     {"store", "v62_sources", "evidence_delivery", "research_report", "sqlite3"})
            self.assertFalse(calls(tree) & {"execute", "assess", "source_endorsement", "recipient_receipts"})
        exporter = next(n for n in syntax("p0/research_report").body if isinstance(n, ast.FunctionDef) and n.name == "export")
        self.assertTrue({"_build_view", "document", "page", "verify_export"} <= calls(exporter))

    def test_csv_readers_and_metrics_share_the_table_interpretation(self):
        for name in ("artifacts/service", "p0/v621_metrics"):
            found = calls(syntax(name))
            self.assertIn("table_view", found)
            self.assertFalse({"reader", "DictReader"} & found)
        self.assertTrue({"reader", "TextIOWrapper", "get_param", "get_content_charset"} <= calls(syntax("artifacts/tabular")))
