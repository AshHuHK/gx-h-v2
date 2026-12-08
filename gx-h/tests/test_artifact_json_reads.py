"""An artifact is read as JSON from its verified bytes. Bytes the decoder cannot read as a document are refused alike."""
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from gx_core.artifacts import ArtifactService
from gx_core.errors import SchemaInvalid
from gx_core.persistence import store


class ArtifactJsonReads(unittest.TestCase):
    def test_a_document_nested_deeper_than_the_decoder_reads_is_refused_like_bytes_that_are_not_json(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        assets = ArtifactService(self.enterContext(closing(store.open_store(work / "gx.db"))))
        depth = sys.getrecursionlimit() + 100

        def read(name, data):
            ref = assets.publish_bytes(namespace="reads", rel_path=name, kind="json_report", data=data,
                                       media_type="application/json").artifact_ref
            return assets.read_json(ref)

        self.assertEqual(read("document.json", '{"values": [[1, 2]]}'), {"values": [[1, 2]]})
        for name, data in (("truncated.json", '{"values": [[1, 2]'), ("latin1.json", b'{"name": "\xe9"}'),
                           ("deep.json", '{"values": ' + "[" * depth + "]" * depth + "}")):
            with self.subTest(name):
                with self.assertRaises(SchemaInvalid) as refused:
                    read(name, data)
                self.assertIn("is not JSON", str(refused.exception))


if __name__ == "__main__":
    unittest.main()
