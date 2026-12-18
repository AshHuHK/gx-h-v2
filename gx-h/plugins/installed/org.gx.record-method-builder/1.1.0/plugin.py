"""Calibrate inert record-coverage specs and execute them via a fixed operator-admitted CPU method (zero site writes)."""
import hashlib
import json
import re

from .template.coverage import FIELDS, validate_fields, validate_spec

BUILDER_MANIFEST = "methods/builder.json"
RUNNER_MANIFEST = "methods/run-record-coverage.json"
BUILDER = "derive-record-coverage@2"
RUNNER = "run-record-coverage@1"
_IN_PLACEHOLDER = re.compile(r"\{in\.([A-Za-z_][A-Za-z0-9_]*)\??\}")


def _declared_slot_positions(ctx, manifest_path):
    doc = json.loads(ctx.read_file(manifest_path))
    argv = doc["manifest"]["entry"]["argv_template"]
    roles = []
    for token in argv:
        if isinstance(token, str):
            for role in _IN_PLACEHOLDER.findall(token):
                if role not in roles:
                    roles.append(role)
    return {role: idx for idx, role in enumerate(roles)}


def validate_derive(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) != 1:
        raise ValueError("Provide one UTF-8 method source artifact")
    if set(parameters) != {*FIELDS, "source_quote"}:
        raise ValueError("Supply the record field mapping and a unique exact source_quote")
    validate_fields({key: parameters[key] for key in FIELDS})
    quote = parameters["source_quote"]
    if not isinstance(quote, str) or not 12 <= len(quote.strip()) <= 240:
        raise ValueError("source_quote requires 12–240 characters from the cited text")


def register(ctx):
    run_positions = _declared_slot_positions(ctx, RUNNER_MANIFEST)
    engine_sha256 = hashlib.sha256(ctx.read_file("template/coverage.py")).hexdigest()

    def bind_run(mctx, capability, refs, parameters):
        if parameters:
            raise ValueError("run-record-coverage@1 accepts no parameters.")
        if len(refs) != len(run_positions):
            raise ValueError("Supply all required inputs: " + ", ".join(run_positions) + ".")
        bound = mctx.bind_slots(run_positions)
        _, frozen_inputs = mctx.job_output(bound["spec"], BUILDER, "method-spec.json")
        spec = mctx.read_json(bound["spec"])
        validate_spec(spec)
        if spec.get("engine_sha256") != engine_sha256:
            raise ValueError("Spec engine_sha256 does not match the admitted run-record-coverage@1 engine")
        frozen_source = frozen_inputs.get("source") if isinstance(frozen_inputs, dict) else None
        if not isinstance(frozen_source, dict) or spec["source"].get("sha256") != frozen_source.get("sha256"):
            raise ValueError("Spec source.sha256 does not match the frozen derive-record-coverage@2 source input")
        return bound, {}

    ctx.capabilities.add_manifest(BUILDER_MANIFEST)
    ctx.capabilities.add_manifest(RUNNER_MANIFEST)
    ctx.goal_methods.register(BUILDER, validate=validate_derive)
    ctx.goal_methods.register(RUNNER, bind=bind_run)
