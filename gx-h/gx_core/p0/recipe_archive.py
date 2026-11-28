"""Operator handoff of immutable, previously performed procedures between workspaces."""
from contextlib import closing
import json
from pathlib import Path

from ..domain import ids
from ..errors import SchemaInvalid, VersionImmutable
from ..persistence import store


SCHEMA = "gx.portable-recipe/1"
EVENT = "research.recipe.imported"
SOURCE_EVENT = "research.recipe.source_recorded"
# Foreign provenance is data. A foreign Run is never inserted into the local research tables.
RECORDS = """(
    SELECT reference,digest,definition_json,source_run,sources_json,0 AS imported
    FROM v6_saved_recipes
    UNION ALL
    SELECT e.subject_id,json_extract(e.payload_json,'$.digest'),json_extract(e.payload_json,'$.definition'),
           json_extract(e.payload_json,'$.source_run'),json_extract(e.payload_json,'$.sources'),1 AS imported
    FROM events AS e WHERE e.subject_kind='portable_recipe' AND e.kind='research.recipe.imported'
    AND NOT EXISTS (SELECT 1 FROM v6_saved_recipes s WHERE s.reference=e.subject_id)
)"""


def record(conn, reference):
    return conn.execute(f"SELECT * FROM {RECORDS} WHERE reference=?", (reference,)).fetchone()


def last_import(conn):
    return conn.execute("SELECT event_id FROM events WHERE subject_kind='portable_recipe' AND kind=? "
                        "ORDER BY event_id DESC LIMIT 1", (EVENT,)).fetchone()


def export(conn, reference):
    from . import operator
    context = operator.local_context(conn)
    entries = {}
    def collect(ref, ancestors):
        if ref in ancestors:
            raise SchemaInvalid("Nested recipe references must be acyclic")
        if ref in entries:
            return entries[ref]["digest"]
        row = record(conn, ref)
        if not row:
            raise SchemaInvalid(f"Unknown saved recipe {ref}")
        definition = json.loads(row["definition_json"])
        if ids.sha256_of_obj(definition) != row["digest"]:
            raise SchemaInvalid(f"Saved recipe {ref} differs from its registered digest")
        for child in definition.get("children", []):
            if collect(child["recipe"], ancestors | {ref}) != child["digest"]:
                raise VersionImmutable("Nested recipe differs from the saved dependency")
        if row["imported"]:
            original = conn.execute("SELECT payload_json FROM events WHERE subject_kind='portable_recipe' "
                                    "AND subject_id=? AND kind=? ORDER BY event_id LIMIT 1", (ref, EVENT)).fetchone()
            entry = json.loads(original[0])
            operator.authorize_project(context, entry["source_project"])
        else:
            run = operator.authorized(context, row["source_run"])
            entry = {"definition":definition, "digest":row["digest"], "source_run":row["source_run"],
                     "source_project":run["project_ref"], "sources":json.loads(row["sources_json"])}
        entries[ref] = entry
        return entry["digest"]
    collect(reference, set())
    body = {"schema":SCHEMA, "reference":reference, "recipes":list(entries.values())}
    return {**body, "sha256":ids.sha256_of_obj(body)}


def _entries(manifest, expected):
    from . import v6_recipes
    if not isinstance(manifest, dict):
        raise SchemaInvalid("Supply a portable recipe manifest")
    body = {k:v for k,v in manifest.items() if k != "sha256"}
    if manifest.get("sha256") != expected or ids.sha256_of_obj(body) != expected:
        raise SchemaInvalid("Portable recipe manifest digest mismatch")
    if set(body) != {"schema","reference","recipes"} or body["schema"] != SCHEMA:
        raise SchemaInvalid("Unsupported portable recipe manifest")
    entries = body["recipes"]
    if not isinstance(entries, list) or not entries:
        raise SchemaInvalid("A portable manifest needs its performed recipe")
    sources = {}
    dependencies = {}
    try:
        for entry in entries:
            if set(entry) != {"definition","digest","source_run","source_project","sources"}:
                raise ValueError("Missing source provenance")
            doc, sha, origin = entry["definition"], entry["digest"], entry["sources"]
            ref = doc["reference"]
            name, version = ref.split("@")
            v6_recipes._name(name)
            v6_recipes._name(version)
            if (not isinstance(entry["source_run"], str) or not entry["source_run"] or
                    not isinstance(entry["source_project"], str) or not entry["source_project"] or
                    ref in sources or ids.sha256_of_obj(doc) != sha or
                    doc["schema"] not in {f"gx.research-recipe/{n}" for n in (1,2,3,4)}):
                raise ValueError("Invalid recipe or source identity")
            v6_recipes._card(ref, sha, doc)
            steps = origin["steps"] if "macro" in doc else origin
            if set(steps) != {s["slot"] for s in doc["steps"]} or any(
                    not all(s.get(k) for k in ("job_id","node_id","completion_sha256")) for s in steps.values()):
                raise ValueError("Performed Job slots differ from the saved procedure")
            if "macro" in doc:
                proof = origin["macro"]
                if (not proof["join_key"] or not proof["registered_event"] or not proof["outcome_event"] or
                        set(proof["modules"]) != {m["slot"] for m in doc["macro"]["modules"]} or
                        any(not (m["module_instance_id"] and m["report_ref"]) for m in proof["modules"].values())):
                    raise ValueError("Missing performed module or join provenance")
            for child in doc.get("children", []):
                if sources.get(child["recipe"]) != child["digest"]:
                    raise ValueError("Missing pinned nested recipe")
            sources[ref] = sha
            dependencies[ref] = {child["recipe"] for child in doc.get("children", [])}
        if not entries or entries[-1]["definition"]["reference"] != body["reference"]:
            raise ValueError("Missing root recipe")
        reached = {body["reference"]}
        for ref in reversed(dependencies):
            if ref in reached:
                reached.update(dependencies[ref])
        if reached != set(sources):
            raise ValueError("Manifest includes a procedure outside the requested dependency tree")
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise SchemaInvalid(f"Invalid portable procedure: {exc}") from exc
    return entries


def install(conn, manifest, expected):
    entries = _entries(manifest, expected)
    with store.transaction(conn, transaction_owner="GXOperator", operation="import_recipe"):
        for entry in entries:
            ref = entry["definition"]["reference"]
            saved = record(conn, ref)
            if saved and saved["digest"] != entry["digest"]:
                raise VersionImmutable(f"Recipe {ref} already identifies another definition")
            if saved and saved["source_run"] == entry["source_run"] and json.loads(saved["sources_json"]) == entry["sources"]:
                continue
            prior = conn.execute("SELECT payload_json FROM events WHERE subject_kind='portable_recipe' "
                                 "AND subject_id=? AND kind=?", (ref, SOURCE_EVENT))
            if any(json.loads(row[0]) == entry for row in prior):
                continue
            store.append_event(conn, kind=SOURCE_EVENT if saved else EVENT, actor="gx-p0-operator", subject_kind="portable_recipe",
                               subject_id=ref, payload=entry)
    return {"reference":manifest["reference"], "sha256":expected, "recipes":[
        {"reference":e["definition"]["reference"], "digest":e["digest"], "source_run":e["source_run"]}
        for e in entries]}


def add_command(commands):
    recipe = commands.add_parser("recipe", help="Transfer a performed recipe between workspaces")
    actions = recipe.add_subparsers(dest="action", required=True)
    output = actions.add_parser("export", help="Write the saved procedure and source lineage to stdout")
    output.add_argument("--state", required=True, type=Path)
    output.add_argument("--recipe", required=True)
    incoming = actions.add_parser("import", help="Publish a digest-pinned manifest in this workspace")
    incoming.add_argument("--state", required=True, type=Path)
    incoming.add_argument("--manifest", required=True, type=Path)
    incoming.add_argument("--sha256", required=True, help="Canonical manifest digest printed by export")


def command(args, directory, authorize_workspace):
    from .cli import existing_db
    with closing(existing_db(directory, readonly=args.action=="export")) as conn:
        if args.action == "export":
            return export(conn, args.recipe)
        authorize_workspace(conn)
        return install(conn, json.loads(args.manifest.read_bytes()), args.sha256)
