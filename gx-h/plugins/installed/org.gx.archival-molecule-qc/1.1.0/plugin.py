"""Bind archived Fab CDR coverage declaratively from the method manifest without a hand-written role table."""
import json
import re

METHOD_MANIFEST = "methods/archival-fab-coverage.json"
CAPABILITY = "archival-fab-coverage@2"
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


def register(ctx):
    positions = _declared_slot_positions(ctx, METHOD_MANIFEST)

    def bind(mctx, capability, refs, parameters):
        if parameters:
            raise ValueError("archival-fab-coverage@2 accepts no parameters.")
        if len(refs) != len(positions):
            raise ValueError("Supply both required inputs: " + ", ".join(positions) + ".")
        bound = mctx.bind_slots(positions)
        if str(bound["structure"]) == str(bound["numbering"]):
            raise ValueError("Inputs 'structure' and 'numbering' must reference distinct artifacts.")
        return bound, {}

    ctx.capabilities.add_manifest(METHOD_MANIFEST)
    ctx.goal_methods.register(CAPABILITY, bind=bind)
