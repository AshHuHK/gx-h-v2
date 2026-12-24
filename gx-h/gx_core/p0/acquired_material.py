"""Register a Job's verified archive bytes as original material on the scientific graph."""
import json
from pathlib import Path
import re

from adapters.scientific import published_documents

from ..artifacts.tabular import parsed_content_type
from ..artifacts import ArtifactService
from ..errors import SchemaInvalid
from ..persistence import store
from . import manifest, v621_assignment, v622_sources, v62_catalog, v62_outputs, v62_sources


def declared_all(record):
    return [d for d in record["admission"].get("output_declarations", ())
            if d.get("acquired_material")]


def declared(record, *, produced_names=None):
    decls = declared_all(record)
    if not decls:
        return None
    if len(decls) == 1:
        return decls[0]
    if produced_names is None:
        produced_names = {o["output_name"] for o in (record.get("completion") or {}).get("outputs", ())}
    matched = [d for d in decls if d["name"] in produced_names]
    return matched[0] if len(matched) == 1 else None


def prepare(conn, node, job_id):
    # Ordinary measurement Jobs do not require a second manifest or any file reads.
    if not manifest.acquires_material(conn, job_id):
        return None
    record = manifest.read_manifest(conn, job_id)
    decls = declared_all(record)
    if not decls:
        return None
    rid = node["run_id"]
    outputs, _ = v62_outputs.recorded_outputs(conn, rid, job_id, record=record, check_publications=True)
    by_name = {o["output_name"]: o for o in outputs}
    matched = [d for d in decls if d["name"] in by_name]
    if len(matched) != 1:
        raise SchemaInvalid("An acquisition Job must produce exactly one declared original artifact")
    decl = matched[0]
    rules = decl["acquired_material"]
    raw, descriptor = by_name[decl["name"]], by_name[rules["metadata_output"]]
    if raw["nature"] != "observed" or record["admission"]["reproducibility"]["level"] == "deterministic_synthetic_cpu":
        raise SchemaInvalid("An acquired original requires an observed archive transfer")
    assets = ArtifactService(conn)
    meta = json.loads(assets.read_bytes(descriptor["artifact_ref"], expected_sha256=descriptor["sha256"]))
    if not isinstance(meta, dict) or meta.get("sha256") != raw["sha256"] or not isinstance(meta.get("source"), str):
        raise SchemaInvalid("The acquired original must match the named source descriptor and SHA-256")
    source = meta["source"]
    pub = assets.describe(raw["artifact_ref"])
    index = None
    if "external_source" in meta:
        name = decl["name"]
        fmt = v62_sources.FORMATS.get(Path(name).suffix.lower())
        media = parsed_content_type(pub["media_type"]).get_content_type()
        if fmt is None or (media != v62_sources.MEDIA[fmt] and not (fmt == "jats" and media == "text/xml")):
            raise SchemaInvalid("The original filename and registered document media type disagree")
        if meta.get("derived_from") or meta.get("transformation"):
            raise SchemaInvalid("A normalized derivative cannot be registered as the fetched original")
        content = assets.read_bytes(raw["artifact_ref"], expected_sha256=raw["sha256"])
        identity = published_documents.identity(meta.pop("external_source"), content, fmt, raw["sha256"])
        index = v62_sources.document_index(content, fmt)
        label = re.sub(r"[^-A-Za-z0-9_.]+", "_", identity["external_source"]["accession"]).strip("._")
        name = (label[:120] or "source") + Path(name).suffix
    else:
        identity = v622_sources.prepare(conn, rid, source, meta, raw["sha256"], pub["media_type"], ref=raw["artifact_ref"])
        if (not identity or identity.get("status") != "matched_accession" or
                (identity.get("revision") or {}).get("status") != "verified"):
            raise SchemaInvalid("An acquired coordinate source must match its archive accession and revision")
        name = identity["entry_id"] + ".cif"
    material = dict(artifact_ref=raw["artifact_ref"], sha256=raw["sha256"], name=name,
                    role=rules["role"], source=source, job_id=job_id,
                    descriptor_ref=descriptor["artifact_ref"], completion_sha256=record["manifest_hash"])
    if index is not None:
        material.update(index=index, length=len(content), format=fmt, external_source=identity["external_source"],
                        source_identity_status=identity["status"])
    material["receipt"] = v62_outputs.acquisition_receipt(conn, rid, raw["artifact_ref"], meta,
        source_id=source, prepared_identity=identity, acquired_job=material)
    return material


def attach(conn, node, material):
    """In the node settlement writer, reuse the same published artifact in every subsequent grant."""
    from . import v6_goal
    rid, ref = node["run_id"], material["artifact_ref"]
    version = conn.execute("SELECT goal_version FROM v6_goals WHERE run_id=?", (rid,)).fetchone()[0]
    detail = {key: material[key] for key in ("artifact_ref", "sha256", "name", "role", "source", "job_id",
                                             "descriptor_ref", "completion_sha256")}
    detail.update(goal_version=version, node_id=node["node_id"], decision_ref=node["decision_ref"])
    assigned = conn.execute("""SELECT event_id FROM events WHERE run_id=? AND kind=? AND subject_id=?
        AND json_extract(payload_json,'$.goal_version')=? ORDER BY event_id LIMIT 1""",
        (rid, v621_assignment.ASSIGNED, ref, version)).fetchone()
    if assigned:
        event = assigned[0]
    else:
        if "index" in material:
            provenance = {k: material[k] for k in ("role", "job_id", "descriptor_ref", "completion_sha256",
                                                   "external_source", "source_identity_status")}
            provenance["source_kind"] = "job_acquired"
            v62_sources.persist_index(conn, rid, ref, material["sha256"], material["name"], material["format"],
                                      material["length"], provenance, material["index"])
        observation = v6_goal.record_observation(conn, rid, ref, source=material["source"] + "#" + ref,
                                                  acquired_receipt=material["receipt"])
        detail["acquisition_event_id"] = observation["event_id"]
        event = store.append_event(conn, run_id=rid, kind=v621_assignment.ASSIGNED, actor="gx:job",
                                   subject_kind="artifact", subject_id=ref, payload=detail)
    module = conn.execute("SELECT module_instance_id,scope,module_id,module_version FROM v62_modules "
                          "WHERE run_id=? AND branch_id=? AND status='OPEN'",
                          (rid, node["branch_id"])).fetchone()
    if not module:
        return
    contract = v62_catalog.resolve(conn, rid, module["module_id"], module["module_version"])
    if contract.get("published_inputs_only") or not {"*", material["role"]}.intersection(contract["input_roles"]):
        return
    if not conn.execute("""SELECT 1 FROM events WHERE run_id=? AND kind=? AND subject_id=?
            AND json_extract(payload_json,'$.artifact_ref')=?""", (rid, v621_assignment.GRANTED, module[0], ref)).fetchone():
        store.append_event(conn, run_id=rid, kind=v621_assignment.GRANTED, actor="gx:job",
            subject_kind="module", subject_id=module[0], payload=dict(detail, module_instance_id=module[0],
                scope=module[1], assignment_event_id=event))
