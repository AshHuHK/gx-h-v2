"""Source-grounded, data-only Skill proposals and explicit station release."""
import hashlib
import json

from .. import contracts, schema
from ..artifacts import ArtifactService, document_origin
from ..domain import ids
from ..errors import SchemaInvalid, ScopeDenied
from ..persistence import store
from ..plugins import knowledge
from ..plugins.catalog import digest_files
from ..plugins.manifest import check_identity
from . import operator, pi_materials, v62_sources

NAME = "gx_propose_knowledge_skill"
KIND = "research_knowledge_skill_proposal"
EVENT = "research.skill.proposed"


def tool_spec():
    return contracts.native_goal_tool_spec(NAME)


def _package(card, excerpt):
    name, version = card["reference"].split("@")
    core, separator, suffix = version.partition("-")
    version = ".".join([*core.split("."), *["0"] * max(0, 2 - core.count("."))]) + separator + suffix
    plugin_id = "org.gx.knowledge." + name
    check_identity(plugin_id, version)
    manifest = {"id": plugin_id, "version": version, "api_version": "1.0", "kind": "knowledge",
                "gx_compat": ">=3.0,<4.0", "dependencies": [], "extensions": []}
    return {"gx_plugin.json": (ids.canonical_json(manifest) + "\n").encode(),
            "skill.json": (ids.canonical_json(card) + "\n").encode(), "source.txt": excerpt.encode()}


def _card(args, source, segment):
    quote = args["quote"]
    offset = args.get("char_start", segment["text"].find(quote))
    if (not quote.strip() or type(offset) is not int or offset < 0 or not segment["text"].startswith(quote, offset)
            or "char_start" not in args and segment["text"].count(quote) != 1):
        raise SchemaInvalid("Identify one exact quoted span from the delivered segment, using char_start if repeated")
    location = f"{segment['segment_id']}, {segment['label']}; original SHA-256 {source['blob_sha256']}"
    if args.get("locator"):
        location = args["locator"] + ", " + location
    text = segment["text"]
    fields = ("reference", "category", "title", "purpose", "inputs", "outputs", "instructions", "limitations", "aliases")
    card = {**{k: args[k] for k in fields if k in args}, "schema": "gx.knowledge-skill/1", "source": {
        "origin": args["origin"], "locator": location, "quote": quote, "char_start": offset,
        "sha256": hashlib.sha256(text.encode()).hexdigest()}}
    try:
        files = _package(card, text)
        knowledge.read_skill(files)
    except (ValueError, TypeError, UnicodeError) as exc:
        raise SchemaInvalid(str(exc)) from exc
    return card, text, files


def propose(roots, row, packet, args, identity):
    """The native owner has checked the actual task, turn and source/catalog grants."""
    conn, run_id = roots.conn, row["run_id"]
    errors = schema.validate(args, tool_spec()["inputSchema"])
    if errors:
        raise SchemaInvalid(", ".join(errors[:4]))
    task = conn.execute("""SELECT d.visible_refs_json, c.event_cursor FROM v6_decision_tasks d
        JOIN research_contexts c USING(context_ref) WHERE d.run_id=? AND d.task_id=?""",
        (run_id, row["task_id"])).fetchone()
    visible = set(json.loads(task["visible_refs_json"]))
    ref = args["source_ref"]
    if ref not in visible:
        raise ScopeDenied("The original is outside this assignment")
    # The scoped reader already checked the original and delivered that exact version
    # on this task and lease. Reuse its receipt without asking the author to copy IDs.
    read = conn.execute("""SELECT r.receipt_id FROM source_reads r JOIN sources s USING(source_id)
        WHERE r.task_id=? AND r.lease_id=? AND r.principal=? AND s.namespace=? AND s.blob_artifact_ref=?
          AND r.segment_id=? ORDER BY r.rowid DESC LIMIT 1""",
        (row["task_id"], row["lease_id"], identity["threadId"], run_id, ref, args["segment_id"])).fetchone()
    if not read:
        raise ScopeDenied("Read this original segment with gx_read_source in the current assignment")
    source = v62_sources._source(conn, run_id, ref, cursor=task["event_cursor"])
    signed = {"run_id": run_id, "scope": packet["scope"], "task_id": row["task_id"], "lease_id": row["lease_id"],
              "thread_id": identity["threadId"]}
    segment = v62_sources._receipt(conn, source, args["segment_id"], read[0], signed)
    if source["text_coverage"] == "ABSTRACT_ONLY" or segment["kind"] == "abstract":
        raise SchemaInvalid("A reusable procedure needs the original method or project documentation")
    card, excerpt, files = _card(args, source, segment)
    manifest = json.loads(files["gx_plugin.json"])
    provider = manifest["id"] + "@" + manifest["version"]
    package_sha = digest_files(files)
    restricted = sorted(visible & pi_materials.private_originals(conn, run_id))
    visibility_refs = sorted({ref, *restricted})
    body = {"card": card, "excerpt": excerpt, "read_receipt": read[0], "source_ref": ref,
            "source_sha256": source["blob_sha256"], "segment_id": segment["segment_id"],
            "source_text_sha256": segment["text_sha256"], "provider": provider, "package_sha256": package_sha,
            "visibility_refs": visibility_refs}
    sha = ids.sha256_of_obj(body)
    service = ArtifactService(conn)
    result = service.publish_bytes(run_id=run_id, task_id=row["task_id"], namespace=run_id + "/skill-proposals",
        rel_path=sha + ".json", data=ids.canonical_json(body), expected_sha256=sha, kind=KIND,
        origin="BACKEND", actor=identity["threadId"], media_type="application/json",
        evidence_origin=document_origin([ref]))
    service.discard_on_rollback(result)
    receipt = {"proposal_ref": result.artifact_ref, "reference": card["reference"], "provider": provider,
               "sha256": package_sha, "visibility": "source_scoped", "execution_granted": False}
    if not conn.execute("SELECT 1 FROM events WHERE run_id=? AND kind=? AND subject_id=?",
                        (run_id, EVENT, result.artifact_ref)).fetchone():
        store.append_event(conn, run_id=run_id, kind=EVENT, actor=identity["threadId"], subject_kind="artifact",
            subject_id=result.artifact_ref, payload={**receipt, "scope": packet["scope"], "task_id": row["task_id"],
                "visibility_refs": visibility_refs, "private_source_refs": restricted,
                "isolated": packet.get("module", {}).get("communication") == "isolated"})
    return receipt


def _owned(conn, ref):
    return conn.execute("""SELECT a.run_id, e.payload_json FROM artifacts a JOIN events e ON e.run_id=a.run_id
        AND e.subject_id=a.artifact_ref WHERE a.artifact_ref=? AND a.kind=? AND a.origin='BACKEND'
        AND a.published=1 AND e.kind=? AND e.subject_kind='artifact' ORDER BY e.event_id LIMIT 1""",
        (ref, KIND, EVENT)).fetchone()


def package_for_operator(conn, ref):
    row = _owned(conn, ref)
    if not row:
        raise ScopeDenied("Unknown knowledge Skill proposal")
    operator.authorized(operator.local_context(conn), row["run_id"])
    provenance = json.loads(row["payload_json"])
    if provenance["private_source_refs"] or pi_materials.private_originals(conn, row["run_id"]).intersection(
            provenance["visibility_refs"]):
        raise ScopeDenied("A proposal grounded in branch-private material cannot be released to the station")
    if provenance.get("isolated") and conn.execute(
            "SELECT 1 FROM v62_modules WHERE run_id=? AND scope=? AND status='OPEN'",
            (row["run_id"], provenance["scope"])).fetchone():
        raise ScopeDenied("Releasing this draft would disclose the researcher's active isolated assessment")
    doc = ArtifactService(conn).read_json(ref)
    files = _package(doc["card"], doc["excerpt"])
    if digest_files(files) != provenance["sha256"]:
        raise SchemaInvalid("The proposal package differs from its recorded digest")
    return files


def scoped_cards(conn, run_id, brief, installed, *, reference=None):
    """A proposal is discoverable only wherever all its source material is visible."""
    rows = conn.execute("""SELECT subject_id,payload_json FROM events WHERE run_id=? AND kind=?
        AND subject_kind='artifact' ORDER BY event_id""", (run_id, EVENT))
    seen = {(i["reference"], i["provider"], i["digest"]) for i in installed}
    visible = {m["artifact_ref"] for m in brief.get("materials", ()) if isinstance(m, dict) and m.get("artifact_ref")}
    visible.update(i["artifact_ref"] for i in brief.get("catalog_discovery", {}).get("available_inputs", ())
                   if i.get("artifact_ref"))
    visible.update(brief.get("evidence_refs", ()))
    isolated_reader = brief.get("module", {}).get("communication") == "isolated"
    for row in rows:
        provenance = json.loads(row["payload_json"])
        same_scope = provenance["scope"] == brief["scope"]
        if not same_scope and (isolated_reader or provenance.get("isolated") or provenance["private_source_refs"]):
            continue
        key = provenance["reference"], provenance["provider"], provenance["sha256"]
        if (key in seen and reference != row["subject_id"]) or not set(provenance["visibility_refs"]) <= visible:
            continue
        seen.add(key)
        doc = ArtifactService(conn).read_json(row["subject_id"])
        yield {**doc["card"], "digest": key[2], "provider": key[1], "kind": "skill", "status": "proposed",
               "use": "knowledge_only", "execution_granted": False, "proposal_ref": row["subject_id"],
               **({"private_source_refs": provenance["private_source_refs"]} if provenance["private_source_refs"] else {})}
