"""Read a source-grounded procedure from a data-only versioned GX package."""
import hashlib
import json
import re


def read_skill(files):
    required = {"gx_plugin.json", "skill.json", "source.txt"}
    if not required <= files.keys() or files.keys() - required - {"LICENSE.txt"}:
        raise ValueError("Knowledge packages contain gx_plugin.json, skill.json, source.txt and optional LICENSE.txt")
    if len(files["skill.json"]) > 16384 or len(files["source.txt"]) > 1048576:
        raise ValueError("Provide a skill card of at most 16 KiB and a source excerpt of at most 1 MiB")
    card = json.loads(files["skill.json"])
    fields = {"schema", "reference", "category", "title", "purpose", "inputs", "outputs", "instructions",
              "limitations", "source"}
    if not isinstance(card, dict) or not fields <= card.keys() or card.keys() - fields - {"aliases"}:
        raise ValueError("Incomplete or unknown knowledge skill fields")
    if card["schema"] != "gx.knowledge-skill/1" or not isinstance(card["reference"], str) or not re.fullmatch(
            r"[a-z][a-z0-9_.-]*@[0-9][a-zA-Z0-9.-]*", card["reference"]):
        raise ValueError("Expected a versioned gx.knowledge-skill/1 card")
    for key in ("title", "category", "purpose", "limitations"):
        if not isinstance(card[key], str) or not card[key].strip():
            raise ValueError(f"Expected nonempty skill {key}")
    for key in ("inputs", "outputs", "instructions", "aliases"):
        values = card.get(key, [])
        if not isinstance(values, list) or (key != "aliases" and not values) or not all(
                isinstance(v, str) and v.strip() for v in values):
            raise ValueError(f"Expected a list of skill {key}")
    source = card["source"]
    provenance = {"origin", "locator", "sha256", "quote"}
    if (not isinstance(source, dict) or not provenance <= source.keys() or source.keys() - provenance - {"char_start"}
            or not all(isinstance(source[key], str) and source[key].strip() for key in provenance)):
        raise ValueError("Identify the source origin, locator, sha256 and verbatim quote")
    original = files["source.txt"]
    if hashlib.sha256(original).hexdigest() != source["sha256"]:
        raise ValueError("Skill source digest differs from source.txt")
    passage = original.decode("utf-8")
    if "char_start" in source:
        start = source["char_start"]
        if type(start) is not int or start < 0 or not passage.startswith(source["quote"], start):
            raise ValueError("Skill source quote differs at char_start in source.txt")
    elif passage.count(source["quote"]) != 1:
        raise ValueError("Skill source quote must identify one passage in source.txt")
    return card
