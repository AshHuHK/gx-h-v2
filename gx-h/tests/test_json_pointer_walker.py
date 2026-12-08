"""One JSON Pointer walker answers every reader: the value named, the path to it, and the record around it."""
import unittest

from gx_core.errors import SchemaInvalid
from gx_core.p0 import v62_maturity
from gx_core.p0.v62_evidence import _fact, _path, _record_at


class OnePointerWalker(unittest.TestCase):
    DOCUMENT = {"samples": [{"id": "S1", "score": {"value": 2.5}}, {"id": "S2"}], "a/b": {"m~n": [10, 11]}, "": {"": 7}}

    def test_path_starts_at_the_document_and_ends_at_the_value_named(self):
        path = list(_path(self.DOCUMENT, "/samples/0/score/value"))
        self.assertIs(path[0], self.DOCUMENT)
        self.assertEqual(path[1:], [self.DOCUMENT["samples"], self.DOCUMENT["samples"][0], {"value": 2.5}, 2.5])
        self.assertEqual(_fact(self.DOCUMENT, "/samples/0/score/value"), 2.5)
        self.assertEqual(_fact(self.DOCUMENT, "/a~1b/m~0n/1"), 11)
        self.assertEqual(_fact(self.DOCUMENT, "//"), 7)

    def test_array_index_is_exact_and_a_missing_member_is_an_error(self):
        for pointer in ("/samples/01/id", "/samples/-1/id", "/samples/１/id", "/samples/ 0/id", "/samples/id",
                        "/samples/0/missing", "/samples/0/id/deeper"):
            with self.assertRaises(KeyError, msg=pointer):
                _fact(self.DOCUMENT, pointer)
        with self.assertRaises(IndexError):
            _fact(self.DOCUMENT, "/samples/2/id")
        with self.assertRaises(SchemaInvalid):
            _fact(self.DOCUMENT, "samples/0/id")

    def test_record_is_the_innermost_object_around_the_field_as_far_as_the_path_exists(self):
        first = self.DOCUMENT["samples"][0]
        self.assertIs(_record_at(self.DOCUMENT, "/samples/0/id"), first)
        self.assertIs(_record_at(self.DOCUMENT, "/samples/0/score/value"), first["score"])
        self.assertIs(_record_at(self.DOCUMENT, "/samples/0/missing/value"), first)
        self.assertIs(_record_at(self.DOCUMENT, "/samples/9/id"), self.DOCUMENT)
        self.assertIs(_record_at(self.DOCUMENT, "/samples"), self.DOCUMENT)
        self.assertIs(_record_at(self.DOCUMENT, "/"), self.DOCUMENT)
        self.assertIsNone(_record_at([1, 2], "/0"))
        self.assertEqual(_record_at([{"x": 1}], "/0/x"), {"x": 1})
        self.assertIsNone(_record_at("text", "/a/b"))

    def test_maturity_reads_a_finite_scalar_or_nothing(self):
        document = {"schema": "lab.assay/1", "result": {"kd": 3.5, "label": "tight", "series": [1, 2]}}
        self.assertEqual(v62_maturity._scalar_at(document, "/result/kd"), (3.5, "lab.assay/1"))
        self.assertEqual(v62_maturity._scalar_at(document, "/result/series/1"), (2, "lab.assay/1"))
        for pointer in ("/result/label", "/result/missing", "/result/series/2", "/result/series/01",
                        "/result/series/" + "9" * 5000, "/result/kd/deeper", "result/kd"):
            self.assertEqual(v62_maturity._scalar_at(document, pointer), (None, "lab.assay/1"), pointer[:40])
        self.assertEqual(v62_maturity._scalar_at([4.0], "/0"), (4.0, None))


if __name__ == "__main__":
    unittest.main()
