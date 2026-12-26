"""Run-scoped operations available to Goal method binders and Lead tool callbacks."""
from __future__ import annotations

from dataclasses import dataclass
import json
import os

from .. import schema
from ..artifacts import ArtifactService
from ..capabilities import environments, manifest as capabilities, registry
from ..domain import ids
from ..errors import CapabilityNotApproved, EnvNotReady, SchemaInvalid, ScopeDenied
from ..persistence import store
from ..plugins import goal
from . import manifest, science, v6_claims


@dataclass(frozen=True)
class Evaluation:
    value: dict
    sources: tuple[str, ...]
    folder: str
    kind: str


class InputReference(str):
    """An ordinary artifact reference with its position during in-process method selection."""

    def __new__(cls, ref, index):
        value = super().__new__(cls, ref)
        value.input_index = index
        return value

    def __getnewargs__(self):
        return str(self), self.input_index


class MethodContext:
    def __init__(self, conn, run_id, refs, *, writable=False, tool_capability=None, authority=None, visible_refs=(),
                 method_reference=None):
        self._conn = conn
        self._run = run_id
        self._writable = writable
        self._tool_capability = tool_capability
        self._method_reference = method_reference or tool_capability
        self._authority = authority
        self._verified_outputs = set()
        self._read_refs = set()
        self.inputs = tuple(InputReference(ref, index) for index, ref in enumerate(refs))
        self.selected_slots = {}
        self._refs = set(refs)
        self._visible_refs = visible_refs
        self.matched_refs = set()
        self.sibling_lookups: dict[str, dict] = {}
        self.sibling_lookups_by_role: dict[str, dict] = {}
        self.published_refs = set()
        self.condition_inputs = {}
        self._assets = ArtifactService(conn)

    def bind_slots(self, positions):
        """Select by input position before a method serializes its role-to-reference map."""
        selected = {role: self.inputs[index] for role, index in positions.items()}
        self.selected_slots.update(selected)
        return selected

    def describe(self, ref):
        if ref not in self._refs:
            raise ScopeDenied("The method may read only its assigned inputs and their recorded sources")
        row = self._assets.describe(ref)
        if row["run_id"] != self._run:
            raise SchemaInvalid("Method input belongs to a different Run")
        return row

    def matching_materials(self, digests):
        """Offer original material identities only inside the decision's frozen visibility."""
        values = sorted({v for v in digests if isinstance(v, str) and len(v) == 64})
        if callable(self._visible_refs):
            self._visible_refs = self._visible_refs()
        if not self._visible_refs or not values:
            return []
        placeholders = ",".join("?" for _ in values)
        rows = self._conn.execute(
            f"SELECT artifact_ref FROM artifacts WHERE run_id=? AND published=1 AND sha256 IN ({placeholders}) "
            "ORDER BY artifact_ref", (self._run, *values))
        matches = [ref for (ref,) in rows if ref in self._visible_refs and self._assets.verify(ref)["ok"]]
        self.matched_refs.update(matches)
        return matches

    def binding_error(self, field, message, options):
        allowed = [ref for ref in options if ref in self.matched_refs and ref in self._visible_refs]
        raise SchemaInvalid(message, details={"field": field, "options": allowed})

    def parameter_error(self, name, *, options=None):
        """Declare a bad method parameter without importing host exceptions or echoing its value."""
        details = {"reason": "invalid_parameter", "parameter": name}
        if options is not None:
            details["options"] = list(options)
        raise SchemaInvalid("Choose a supported method parameter and value.", details=details)

    def read_bytes(self, ref, *, expected_sha256=None):
        info = self.describe(ref)
        raw = self._assets.read_bytes(ref, expected_sha256=expected_sha256 or info["sha256"])
        self._read_refs.add(ref)
        return raw

    def read_json(self, ref):
        return json.loads(self.read_bytes(ref))

    def contract_schema(self, name: str = "science_io") -> dict[str, str]:
        """Return authoritative frozen contract schema path and current SHA-256 (read-only host metadata)."""
        import re
        from .. import contracts
        if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9_]+", name):
            raise SchemaInvalid(f"Invalid contract schema name {name!r}")
        contracts_root = contracts.CONTRACTS_DIR.resolve()
        path = (contracts_root / f"{name}.schema.json").resolve()
        if path.parent != contracts_root or not path.is_file():
            raise SchemaInvalid(f"Unknown contract schema {name!r}")
        return {"path": str(path), "sha256": ids.sha256_of_file(path)}

    def pkg_digest_helper(self) -> dict[str, str]:
        """Return single-source pure-stdlib package digest module path, spec, and SHA-256."""
        from pathlib import Path
        from ..capabilities import pkg_digest
        path = Path(pkg_digest.__file__).resolve()
        return {
            "digest_spec": pkg_digest.DIGEST_SPEC,
            "module_path": str(path),
            "sha256": ids.sha256_of_file(path),
        }

    def condition_input(self, ref, fields):
        """Bind a consumer-declared set of fields from a versioned condition document."""
        from .design_charter import declared_conditions
        fields = (fields,) if isinstance(fields, str) else tuple(fields)
        source = self.describe(ref)
        doc = self.read_json(ref)
        if not isinstance(doc, dict) or doc.get("schema") != "gx.research_conditions/1":
            raise ValueError("Expected gx.research_conditions/1 for a field subscription")
        available = declared_conditions(doc)
        selected = {k: available[k] for k in sorted(set(fields)) if k in available}
        if not self._writable:
            return ref  # Preview the assigned port without publishing.
        body = {"schema": doc["schema"], "conditions": selected}
        adapter = "gx.research_conditions/1"
        receipt = {"source_ref": ref, "source_sha256": source["sha256"], "adapter": adapter,
                   "fields": sorted(set(fields)), "slice_sha256": ids.sha256_of_obj(body)}
        view = self._assets.publish_bytes(namespace=f"{self._run}/research_conditions/{ref}",
            rel_path=ids.sha256_of_obj(receipt) + ".json", run_id=self._run,
            kind="research_condition_input", media_type="application/json", schema_ref=doc["schema"], data=ids.canonical_json(body),
            evidence_origin={"kind": "DERIVED_SAME_SOURCE", "parents": [ref]}, provenance=receipt)
        self._refs.add(view.artifact_ref)
        self.condition_inputs[view.artifact_ref] = {**receipt, "artifact_ref": view.artifact_ref,
                                                     "sha256": view.sha256}
        return view.artifact_ref

    def job_output(self, ref, capability, output_name):
        row = self.describe(ref)
        if row["origin"] != "JOB_OUTPUT" or not row["job_id"]:
            raise SchemaInvalid("Expected an original Job output")
        receipt = manifest.read_manifest(self._conn, row["job_id"])
        admitted, completed = receipt["admission"], receipt["completion"]
        pin = admitted["capability"]
        if (admitted["run_id"] != self._run or f"{pin['id']}@{pin['version']}" != capability
                or not completed or completed["status"] != "SUCCEEDED"):
            raise SchemaInvalid(f"Expected a successful {capability} Job in the current run")
        if not any(item["artifact_ref"] == ref and item["output_name"] == output_name
                   and item["sha256"] == row["sha256"] and item.get("runner_sha256", item["sha256"]) == row["sha256"]
                   for item in completed["outputs"]):
            raise SchemaInvalid("Artifact does not match the immutable Job outcome")
        frozen = {item["role"]: item for item in admitted["inputs"]}
        self._refs.update(item["artifact_ref"] for item in frozen.values())
        self._verified_outputs.add((ref, capability))
        return row, frozen

    def producer_declares_output_type(self, capability_version: str, expected_object_type: str) -> bool:
        """Return True iff the registered capability manifest declares an output slot matching `expected_object_type`."""
        from ..capabilities import contract as capability_contract, registry as cap_registry

        expected = capability_contract.validate_object_type(expected_object_type, where="expected_object_type")
        if not isinstance(capability_version, str) or "@" not in capability_version:
            return False
        try:
            view = cap_registry.candidate(self._conn, capability_version)
        except Exception:
            return False
        out_types = capability_contract.manifest_output_object_types(view.get("manifest") or {})
        return any(capability_contract.object_types_compatible(ot, expected) is True for ot in out_types.values())

    def verified_object(self, ref: str, expected_object_type: str) -> tuple[dict[str, Any], dict[str, Any]]:
        """Verify any portable typed artifact from either a current-run SUCCEEDED Job or a
        verified successor transferred output (rejecting producer whitelisting and ambiguous transfers).

        Verifies content integrity, GX execution receipt (or verified parent Job transfer chain),
        non-derived origin, and exact major-version `object_types_compatible` match.
        """
        from ..artifacts import service as artifact_service
        from ..capabilities import contract as capability_contract
        from . import successor, v62_sources

        expected = capability_contract.validate_object_type(expected_object_type, where="expected_object_type")
        row = self.describe(ref)
        checked = self._assets.verify(ref)
        if not checked.get("ok") or checked.get("observed_sha256") != row["sha256"]:
            raise SchemaInvalid("Artifact digest failed content integrity verification")
        has_sources = bool(
            self._conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sources'").fetchone()
        )
        eq_run = v62_sources.EvidenceQuery.current(self._conn, self._run, "run") if has_sources else None
        if eq_run is not None and eq_run.source(ref).reason_code == "SOURCE_RETRACTED":
            raise ScopeDenied(
                f"Artifact {ref} is retracted or derived from a retracted source",
                details={"reason": "source_retracted", "artifact_ref": ref},
            )

        # Path 1: same-run SUCCEEDED Job output with verified manifest & declared output slot object_type.
        if row["origin"] == "JOB_OUTPUT" and row["job_id"]:
            receipt = manifest.read_manifest(self._conn, row["job_id"])
            admitted, completed = receipt.get("admission"), receipt.get("completion")
            if not admitted or admitted.get("run_id") != self._run or not completed or completed.get("status") != "SUCCEEDED":
                raise SchemaInvalid("Expected a completed SUCCEEDED Job in the current Run")
            if eq_run is not None:
                for inp in admitted.get("inputs") or ():
                    inp_ref = inp.get("artifact_ref") if isinstance(inp, dict) else None
                    if isinstance(inp_ref, str) and inp_ref and eq_run.source(inp_ref).reason_code == "SOURCE_RETRACTED":
                        raise ScopeDenied(
                            f"Job input {inp_ref} for artifact {ref} has been retracted",
                            details={"reason": "source_retracted", "artifact_ref": ref, "input_artifact_ref": inp_ref},
                        )
            matched_out = next(
                (
                    item
                    for item in completed.get("outputs") or ()
                    if item.get("artifact_ref") == ref
                    and item.get("sha256") == row["sha256"]
                    and item.get("runner_sha256", item.get("sha256")) == row["sha256"]
                ),
                None,
            )
            if matched_out is None:
                raise SchemaInvalid("Artifact does not match the immutable Job completion receipt")
            attested = artifact_service.authorized_object_type_records(
                self._conn, self._run, [ref], include_derived=False,
            ).get(ref)
            actual_ot = attested["object_type"] if attested else None
            if not attested or attested["type_source"] != "method_contract" or not capability_contract.object_types_compatible(actual_ot, expected):
                raise SchemaInvalid(
                    f"Job output {ref} does not satisfy verified contract object_type {expected!r}",
                    details={"reason": "input_contract_mismatch", "expected_object_type": expected, "actual_object_type": actual_ot},
                )
            pin = admitted["capability"]
            cap_ver = f"{pin['id']}@{pin['version']}"
            self._verified_outputs.add((ref, cap_ver))
            return row, {
                "source_kind": "job_output",
                "run_id": self._run,
                "job_id": row["job_id"],
                "capability_version": cap_ver,
                "output_name": matched_out.get("output_name"),
                "object_type": actual_ot,
                "sha256": row["sha256"],
            }

        # Path 2: verified successor transferred output from a sealed parent Run (rejecting ambiguous transfers).
        if row["origin"] == "INGEST":
            cursor = v62_sources.head_seq(self._conn, self._run)
            transferred = successor.transferred_output(self._conn, self._run, ref, cursor)
            if isinstance(transferred, dict):
                if transferred.get("record_kind") == "ambiguous_transfer":
                    raise SchemaInvalid(
                        "Transferred artifact has ambiguous successor provenance",
                        details={"reason": "ambiguous_transfer", "artifact_ref": ref},
                    )
                if transferred.get("sha256") != row["sha256"]:
                    raise SchemaInvalid("Transferred artifact digest disagrees with successor transfer receipt")
                parent_rid = transferred.get("run_id")
                parent_job = transferred.get("job_id")
                parent_ref = transferred.get("artifact_ref")
                parent_out_name = transferred.get("output_name")
                if not all(isinstance(v, str) and v for v in (parent_rid, parent_job, parent_ref, parent_out_name)):
                    raise SchemaInvalid("Incomplete successor transfer provenance for typed object")
                eq_parent = v62_sources.EvidenceQuery.current(self._conn, parent_rid, "run") if has_sources else None
                if eq_parent is not None and eq_parent.source(parent_ref).reason_code == "SOURCE_RETRACTED":
                    raise ScopeDenied(
                        f"Transferred parent artifact {parent_ref} has been retracted",
                        details={"reason": "source_retracted", "artifact_ref": ref, "parent_artifact_ref": parent_ref},
                    )
                parent_receipt = manifest.read_manifest(self._conn, parent_job)
                p_adm, p_comp = parent_receipt.get("admission"), parent_receipt.get("completion")
                if not p_adm or p_adm.get("run_id") != parent_rid or not p_comp or p_comp.get("status") != "SUCCEEDED":
                    raise SchemaInvalid("Parent transferred Job is not a verified SUCCEEDED Job")
                if eq_parent is not None:
                    for inp in p_adm.get("inputs") or ():
                        inp_ref = inp.get("artifact_ref") if isinstance(inp, dict) else None
                        if isinstance(inp_ref, str) and inp_ref and eq_parent.source(inp_ref).reason_code == "SOURCE_RETRACTED":
                            raise ScopeDenied(
                                f"Transferred parent Job input {inp_ref} for {ref} has been retracted",
                                details={
                                    "reason": "source_retracted",
                                    "artifact_ref": ref,
                                    "parent_artifact_ref": parent_ref,
                                    "input_artifact_ref": inp_ref,
                                },
                            )
                if not any(
                    item.get("artifact_ref") == parent_ref
                    and item.get("output_name") == parent_out_name
                    and item.get("sha256") == row["sha256"]
                    and item.get("runner_sha256", item.get("sha256")) == row["sha256"]
                    for item in p_comp.get("outputs") or ()
                ):
                    raise SchemaInvalid("Transferred artifact does not match sealed parent Job output")
                parent_rec = artifact_service.authorized_object_type_records(
                    self._conn, parent_rid, [parent_ref], include_derived=False,
                ).get(parent_ref)
                local_ot = artifact_service.object_types_for_refs(
                    self._conn, self._run, [ref], exclude_derived=True,
                ).get(ref)
                parent_ot = parent_rec["object_type"] if parent_rec else None
                if (
                    not parent_rec
                    or parent_rec["type_source"] != "method_contract"
                    or not capability_contract.object_types_compatible(parent_ot, expected)
                    or (local_ot is not None and not capability_contract.object_types_compatible(local_ot, expected))
                ):
                    raise SchemaInvalid(
                        f"Transferred object {ref} does not satisfy verified contract object_type {expected!r}",
                        details={"reason": "input_contract_mismatch", "expected_object_type": expected, "actual_object_type": parent_ot},
                    )
                pin = p_adm["capability"]
                cap_ver = f"{pin['id']}@{pin['version']}"
                return row, {
                    "source_kind": "transferred_output",
                    "run_id": parent_rid,
                    "job_id": parent_job,
                    "capability_version": cap_ver,
                    "output_name": parent_out_name,
                    "object_type": parent_ot,
                    "sha256": row["sha256"],
                }

        raise SchemaInvalid(
            f"Expected a verified {expected} output from a SUCCEEDED Job or sealed successor transfer",
            details={"reason": "input_contract_mismatch", "expected_object_type": expected},
        )

    def sibling_job_output(self, anchor_ref: str, output_name: str, *, role: str | None = None) -> str:
        """Sanctioned read-only lookup of one exact named sibling output from the same SUCCEEDED Job.

        Verifies:
          1. `anchor_ref` is assigned to this invocation (`self._refs`) and visible in this decision.
          2. `anchor_ref` belongs to a single immutable `SUCCEEDED` Job in the current run whose
             published record and runner digest match `anchor_ref`.
          3. `output_name` resolves uniquely on that same Job with matching runner/published digests.
          4. The target artifact itself is visible to this caller and passes content integrity check.

        Never enumerates sibling outputs on failure; raises a structured missing-role SchemaInvalid
        so the caller supplies the missing role explicitly.
        """
        from . import v62_outputs
        missing_role = role or output_name
        if not isinstance(anchor_ref, str) or not anchor_ref.strip() or not isinstance(output_name, str) or not output_name.strip():
            raise SchemaInvalid(
                f"Supply explicit artifact for role {missing_role!r}",
                details={"reason": "missing_sibling_output", "missing_role": missing_role, "output_name": output_name},
            )
        anchor_row = self.describe(anchor_ref)
        if callable(self._visible_refs):
            self._visible_refs = self._visible_refs()
        visible = set(self._visible_refs or ())
        if anchor_ref not in visible:
            raise SchemaInvalid(
                f"Anchor artifact is outside caller visibility; supply explicit artifact for role {missing_role!r}",
                details={"reason": "anchor_not_visible", "missing_role": missing_role, "anchor_ref": anchor_ref},
            )
        if anchor_row["origin"] != "JOB_OUTPUT" or not anchor_row["job_id"]:
            raise SchemaInvalid(
                f"Anchor artifact is not a Job output; supply explicit artifact for role {missing_role!r}",
                details={"reason": "anchor_not_job_output", "missing_role": missing_role, "anchor_ref": anchor_ref},
            )
        job_id = anchor_row["job_id"]
        receipt = manifest.read_manifest(self._conn, job_id)
        admitted, completed = receipt.get("admission"), receipt.get("completion")
        if not admitted or admitted.get("run_id") != self._run or not completed or completed.get("status") != "SUCCEEDED":
            raise SchemaInvalid(
                f"Anchor Job is not a completed successful Job in this run; supply explicit artifact for role {missing_role!r}",
                details={"reason": "anchor_job_not_succeeded", "missing_role": missing_role, "anchor_ref": anchor_ref},
            )
        recorded, _ = v62_outputs.recorded_outputs(
            self._conn, self._run, job_id, record=receipt, check_publications=True,
        )
        anchor_ok = any(
            item.get("artifact_ref") == anchor_ref
            and item.get("sha256") == anchor_row["sha256"]
            and item.get("runner_sha256", item.get("sha256")) == anchor_row["sha256"]
            for item in recorded
        )
        if not anchor_ok:
            raise SchemaInvalid(
                f"Anchor artifact does not match the immutable Job completion record; supply explicit artifact for role {missing_role!r}",
                details={"reason": "anchor_digest_mismatch", "missing_role": missing_role, "anchor_ref": anchor_ref},
            )
        # Check output-name uniqueness FIRST, then verify runner/published digest on that unique record.
        matches = [item for item in recorded if item.get("output_name") == output_name]
        if len(matches) != 1:
            raise SchemaInvalid(
                f"Required sibling output {output_name!r} is missing or ambiguous; supply explicit artifact for role {missing_role!r}",
                details={
                    "reason": "missing_or_ambiguous_sibling_output",
                    "missing_role": missing_role,
                    "output_name": output_name,
                    "anchor_ref": anchor_ref,
                },
            )
        target = matches[0]
        if target.get("runner_sha256", target.get("sha256")) != target.get("sha256"):
            raise SchemaInvalid(
                f"Required sibling output {output_name!r} failed runner digest integrity check; supply explicit artifact for role {missing_role!r}",
                details={
                    "reason": "sibling_output_integrity_mismatch",
                    "missing_role": missing_role,
                    "output_name": output_name,
                    "anchor_ref": anchor_ref,
                },
            )
        target_ref = target["artifact_ref"]
        if target_ref not in visible:
            raise SchemaInvalid(
                f"Required sibling output {output_name!r} is not visible in this scope; supply explicit artifact for role {missing_role!r}",
                details={
                    "reason": "sibling_output_not_visible",
                    "missing_role": missing_role,
                    "output_name": output_name,
                    "anchor_ref": anchor_ref,
                },
            )
        target_row = self._assets.describe(target_ref)
        if (
            target_row["run_id"] != self._run
            or target_row["sha256"] != target["sha256"]
            or not self._assets.verify(target_ref)["ok"]
        ):
            raise SchemaInvalid(
                f"Required sibling output {output_name!r} failed publication integrity check; supply explicit artifact for role {missing_role!r}",
                details={
                    "reason": "sibling_output_integrity_mismatch",
                    "missing_role": missing_role,
                    "output_name": output_name,
                    "anchor_ref": anchor_ref,
                },
            )
        self._refs.add(target_ref)
        self.matched_refs.add(target_ref)
        rec = {
            "role": missing_role,
            "anchor_ref": anchor_ref,
            "job_id": job_id,
            "output_name": output_name,
            "target_ref": target_ref,
            "target_sha256": target["sha256"],
            "resolution_source": "sibling_job_output",
        }
        self.sibling_lookups_by_role[missing_role] = rec
        self.sibling_lookups.setdefault(target_ref, rec)
        return target_ref

    def publish_json(self, folder, kind, value, *, source_refs=None, source_role="method_input"):
        if not self._writable:
            raise ScopeDenied("This method is validating inputs", details={"reason": "binding_needs_materialization"})
        from ..artifacts import document_origin
        parents = sorted(self._read_refs) if source_refs is None else list(source_refs)
        identity = [self._method_reference, kind, ids.sha256_of_obj(value), parents]
        origin = document_origin(parents, activity_id="method:" + ids.sha256_of_obj(identity))
        origin.update(source_role=source_role, method=self._method_reference)
        ref = science._publish(self._conn, self._run, folder, kind, value, evidence_origin=origin)
        self._refs.add(ref)
        self.published_refs.add(ref)
        return ref

    def install_analysis_template(self, *, build_ref, capability, scripts, documents, expected_revision):
        """Use only a successful builder Job in this Run and the builder's pinned Python templates."""
        from ..plugins import development
        if not self._writable or (build_ref, self._tool_capability) not in self._verified_outputs:
            raise ScopeDenied("A granted method author tool is required")
        row = next(row for row in goal.catalog(self._conn, self._run)
                   if row["capability_version"] == self._tool_capability)
        return development.install(self._conn, self._run, goal._provider(row), build_ref=build_ref,
                                   capability=capability, scripts=scripts, documents=documents,
                                   expected_revision=expected_revision, authority=self._authority)

    def evaluation(self, value, source_refs, *, folder="evaluations", kind="goal_evaluation"):
        return Evaluation(value, tuple(source_refs), folder, kind)


def invoke(callback, *args, _gx_stage=None, **kwargs):
    """Preserve the callback boundary without assigning meaning to free text."""
    try:
        return callback(*args, **kwargs)
    except SchemaInvalid as exc:
        if _gx_stage:
            exc.details["validation_stage"] = _gx_stage
        raise
    except (ValueError, TypeError, OverflowError) as exc:
        details = {"validation_stage": _gx_stage, "unclassified_callback": True} if _gx_stage else {}
        raise SchemaInvalid(str(exc), details=details) from exc


def annotate_parameters(error, method, parameters):
    """Use only explicit callback fields or an authoritative manifest rejection."""
    details = error.details
    reason = details.get("reason")
    field = details.get("field")
    if isinstance(field, str) and field.startswith("parameters."):
        details.setdefault("parameter", field.removeprefix("parameters."))
    if reason not in ("invalid_parameter", "parameter_invalid") and (reason or "parameter" not in details):
        return
    details["reason"] = "invalid_parameter"
    names = capabilities.parameter_names(method)
    if names or details.get("validation_stage") == "manifest":
        details.setdefault("allowed_parameters", names)
    allowed = details.get("allowed_parameters")
    if "parameter_defaults" in method:
        details.setdefault("parameter_defaults", dict(method["parameter_defaults"] or {}))
    if "parameter" not in details and isinstance(allowed, list):
        # Multiple differences cannot identify one offending field.
        mismatch = set(parameters).symmetric_difference(allowed)
        if len(mismatch) == 1:
            details["parameter"] = mismatch.pop()


def dependencies(conn, run, capability, executable, *, module_binding=None, manifest=None):
    from ..capabilities.contract import is_host_reserved_dependency_key, manifest_runtime_dependencies_decl
    method = goal.method(conn, run, capability, module_binding=module_binding)
    m_doc = manifest
    if m_doc is None:
        try:
            m_doc = registry.candidate(conn, capability)["manifest"]
        except CapabilityNotApproved as exc:
            if (exc.details or {}).get("reason") != "not_registered":
                raise
            m_doc = None
    contract_deps = manifest_runtime_dependencies_decl(m_doc) if isinstance(m_doc, dict) else None
    if not contract_deps and (not method or not method.dependencies):
        return {}

    host_probed_digests: dict[str, str] = {}
    host_probed_reqs: dict[str, str] = {}
    # abspath, never realpath: match environments.py so symlinked venv interpreters stay distinct!
    job_exe_norm = os.path.abspath(str(executable)) if executable else None

    def probe(interpreter, requirements, *, source_digest_key=None, content_digest_packages=()):
        if source_digest_key and is_host_reserved_dependency_key(source_digest_key):
            raise SchemaInvalid(
                f"Dependency key {source_digest_key!r} is reserved for host dependency digests",
                details={"source_digest_key": source_digest_key},
            )
        digest_pkgs = sorted(requirements) if content_digest_packages is True else sorted(content_digest_packages or ())
        if (requirements or digest_pkgs) and not interpreter:
            raise SchemaInvalid(
                "Method declares Python runtime_dependencies but its environment has no python_executable",
                details={"capability": capability},
            )
        is_job_interpreter = bool(job_exe_norm and interpreter and os.path.abspath(str(interpreter)) == job_exe_norm)
        values: dict[str, str] = {}
        if requirements or digest_pkgs:
            result = environments.probe(
                {"env_id": "goal-method", "kind": "SYSTEM_BINARY",
                 "python_executable": interpreter, "requirements": requirements},
                content_digest_packages=digest_pkgs,
            )
            if result["status"] != "HEALTHY":
                raise EnvNotReady("The Job interpreter does not meet the method's release requirements",
                                  details={"python_executable": interpreter, "reasons": result["reasons"]})
            values.update({key: value["installed"] for key, value in result["requirements"].items()})
            pkg_digests = result.get("package_content_sha256") or {}
            for pkg, digest in sorted(pkg_digests.items()):
                if not digest:
                    raise EnvNotReady(
                        f"Cannot compute file content digest for installed package {pkg!r}",
                        details={"python_executable": interpreter, "package": pkg},
                    )
                dkey = f"package_content_sha256:{pkg}"
                if is_job_interpreter:
                    if dkey in host_probed_digests and host_probed_digests[dkey] != digest:
                        raise SchemaInvalid(
                            f"Conflicting host-probed digest for {dkey!r}",
                            details={"key": dkey, "first": host_probed_digests[dkey], "second": digest},
                        )
                    host_probed_digests[dkey] = digest
                values[dkey] = digest
        if source_digest_key:
            source = registry.candidate(conn, capability)["manifest"]["source"]
            actual = ids.sha256_of_file(capabilities.resolve_path(source["path"]))
            if actual != source["sha256"]:
                raise SchemaInvalid("Installed method source differs from its registered manifest")
            values[source_digest_key] = actual
        return values

    merged: dict = {}
    if contract_deps:
        reqs = contract_deps.get("requirements") or {}
        cdigs = contract_deps.get("content_digest_packages") or ()
        src_key = contract_deps.get("source_digest_key")
        if reqs or cdigs or src_key:
            probed_contract = probe(executable, dict(reqs), source_digest_key=src_key, content_digest_packages=cdigs)
            req_names = set(reqs)
            for k, v in probed_contract.items():
                if k in req_names:
                    pkey = f"python_pkg:{k}"
                    host_probed_reqs[pkey] = v
                    merged[pkey] = v
                else:
                    merged[k] = v
    if method and method.dependencies:
        cb_vals = invoke(method.dependencies, capability, executable, probe=probe, _gx_stage="dependencies")
        if isinstance(cb_vals, dict):
            for k, v in cb_vals.items():
                if k == "package_content_digest_spec":
                    raise SchemaInvalid(
                        "Dependency key 'package_content_digest_spec' is reserved for the GX host",
                        details={"capability": capability, "key": k},
                    )
                if isinstance(k, str) and k.startswith("package_content_sha256:"):
                    if k not in host_probed_digests or host_probed_digests[k] != v:
                        raise SchemaInvalid(
                            f"Host owns dependency digest key {k!r}; callback cannot fabricate, empty, or override probed values",
                            details={"capability": capability, "key": k},
                        )
                if isinstance(k, str) and k.startswith("python_pkg:"):
                    if k not in host_probed_reqs or host_probed_reqs[k] != v:
                        raise SchemaInvalid(
                            f"Host owns requirement version key {k!r}; callback cannot fabricate, empty, or override probed values",
                            details={"capability": capability, "key": k},
                        )
                if isinstance(k, str) and f"python_pkg:{k}" in merged:
                    if merged[f"python_pkg:{k}"] != v:
                        raise SchemaInvalid(
                            f"Conflicting dependency value for {k!r} between signed contract and callback",
                            details={"capability": capability, "key": k, "declared": merged[f"python_pkg:{k}"], "callback": v},
                        )
                    continue
                if k in merged:
                    if merged[k] != v:
                        raise SchemaInvalid(
                            f"Conflicting dependency value for {k!r} between signed contract and callback",
                            details={"capability": capability, "key": k, "declared": merged[k], "callback": v},
                        )
                    continue
                merged[k] = v
    return merged


def call_tool(conn, name, arguments, *, run_id, task_id, lease_id, context_ref, thread_id, turn_id, call_id,
              writable=True, actor_thread_id=None, actor_turn_id=None):
    tool = goal.tools(conn, run_id).get(name)
    if not tool:
        raise ScopeDenied(f"Goal has no granted provider for {name}")
    actor = actor_thread_id or thread_id
    identity = dict(run_id=run_id, task_id=task_id, lease_id=lease_id, context_ref=context_ref,
                    thread_id=thread_id, turn_id=turn_id, call_id=call_id,
                    **({"actor_thread_id": actor_thread_id, "actor_turn_id": actor_turn_id} if actor_thread_id else {}))
    key = "v6-goal-tool:" + ids.sha256_of_obj([actor, call_id])
    request = {**identity, "tool": name, "arguments": arguments}
    replay = v6_claims.lookup_replay(conn, key, request)
    if replay is not None:
        return replay

    def authority():
        manifest.check_capability(conn, run_id, tool.capability)
        task = v6_claims.active_context(conn, run_id, task_id, lease_id, context_ref, thread_id, turn_id)
        return set(json.loads(task["visible_refs_json"]))

    visible = authority()
    problems = schema.validate(arguments, tool.as_spec()["inputSchema"])
    if problems:
        raise SchemaInvalid(f"Invalid arguments to {name}: " + ", ".join(problems))
    ctx = MethodContext(conn, run_id, visible, writable=writable, tool_capability=tool.capability, authority=authority)
    result = invoke(tool.handler, ctx, arguments, _gx_stage="tool")
    if isinstance(result, Evaluation):
        if not writable:
            raise ScopeDenied(f"Read-only subagent tool {name} cannot publish Evaluation artifacts")
        if not result.sources or not set(result.sources) <= visible:
            raise ScopeDenied("A retrospective evaluation requires evidence visible in the frozen decision")
        ref = ctx.publish_json(result.folder, result.kind, result.value, source_refs=result.sources,
                               source_role="derived_evaluation")
        answer = {"evaluation_ref": ref, "evaluation": result.value}
    else:
        answer = result
    with store.transaction(conn, transaction_owner="GoalTools", operation="record_result", run_id=run_id):
        idem = store.begin_idempotent(conn, key, "v6.goal_tool", request)
        if idem.replay:
            return idem.response
        authority()
        if isinstance(result, Evaluation):
            store.append_event(conn, run_id=run_id, kind="v6.evaluation.recorded", actor=actor,
                               subject_kind="task", subject_id=task_id, evidence_level="EXECUTION_OBSERVED",
                               payload={**identity, "tool": name, "evaluation_ref": ref,
                                        "source_refs": list(result.sources)})
        store.complete_idempotent(conn, key, answer)
    return answer
