"""Read an indexed instrument observation from the site's binary gauge archive."""
import json
from pathlib import Path
import sys

query, archive, output = map(Path, sys.argv[1:])
offset = json.loads(query.read_bytes())["offset"]
with archive.open("rb") as handle:
    handle.seek(offset)
    reading = int.from_bytes(handle.read(2), "big")
(output / "mean.json").write_text(json.dumps({"reading": reading}))
(output / "next.json").write_text(json.dumps({"offset": offset}))
