"""Derive the small, relocatable host pin from a verified release lock, offline."""
import argparse
import json
import sys
from release_assets import ROOT, LOCK, checked, verify_schema

TARGET = ROOT / "gx-h/gx_core/hostobs/codex_pin.py"


def _verify_error_info_partition(folder):
    if str(ROOT / "gx-h") not in sys.path:
        sys.path.insert(0, str(ROOT / "gx-h"))
    from gx_core.p0 import activity
    info = json.loads((folder / "v2/ErrorNotification.json").read_bytes())["definitions"]["CodexErrorInfo"]
    schema_strings = set()
    for branch in info.get("anyOf", ()):
        if branch.get("type") == "string" and isinstance(branch.get("enum"), list):
            schema_strings.update(branch["enum"])
    buckets = (activity.PROVIDER_QUOTA_ERRORS, activity.PROVIDER_CAPACITY_ERRORS, activity.NON_CAPACITY_ERRORS)
    if sum(len(b) for b in buckets) != len(set().union(*buckets)):
        raise ValueError("activity.py CodexErrorInfo classification buckets overlap")
    classified = set().union(*buckets)
    unclassified = sorted(schema_strings - classified)
    stale = sorted(classified - schema_strings)
    if unclassified or stale:
        raise ValueError(f"CodexErrorInfo partition drift: unclassified={unclassified}, stale={stale}")
    return len(schema_strings)


def verify_protocol(schema):
    """Check the fields GX relies on. Passing this does not prove wire behavior."""
    folder = ROOT / "generated/codex-schema"
    verify_schema(folder)
    def load(name):
        return json.loads((folder / (name + ".json")).read_bytes())
    def require(name, needed, present):
        missing = set(needed) - set(present)
        if missing:
            raise ValueError(f"Missing {name} entries: {sorted(missing)}")
    methods = {
        "ClientRequest": ("initialize", "account/read", "config/read", "model/list", "thread/start",
                          "thread/resume", "thread/settings/update", "thread/read", "thread/turns/list",
                          "thread/items/list", "turn/start", "turn/interrupt"),
        "ServerNotification": ("turn/started", "turn/completed", "thread/tokenUsage/updated",
                               "thread/started", "item/completed"),
        "ServerRequest": ("item/tool/call",),
    }
    for name, required in methods.items():
        require(name, required, (variant["properties"]["method"]["enum"][0]
                                for variant in load(name)["oneOf"]))
    common = {"modelProvider", "model", "config", "cwd", "approvalPolicy", "sandbox", "developerInstructions"}
    require("start", common | {"environments", "dynamicTools", "experimentalRawEvents"},
            load("v2/ThreadStartParams")["properties"])
    resume = load("v2/ThreadResumeParams")["properties"]
    require("resume", common | {"threadId", "excludeTurns"}, resume)
    require("settings", {"threadId", "environments"}, load("v2/ThreadSettingsUpdateParams")["properties"])
    require("tool callback", {"threadId", "turnId", "callId", "tool", "arguments", "namespace"},
            load("ServerRequest")["definitions"]["DynamicToolCallParams"]["properties"])
    for name in ("ThreadStartResponse", "ThreadResumeResponse"):
        require(name, {"modelProvider", "model", "thread", "approvalPolicy", "sandbox", "reasoningEffort"},
                load("v2/" + name)["properties"])
    error_variants = _verify_error_info_partition(folder)
    print(json.dumps({"version": LOCK["codex_version"], "files": schema["files"],
                      "resume_fields": sorted(set(resume) & {"environments", "dynamicTools", "excludeTurns"}),
                      "codex_error_info_variants": error_variants,
                      "required_shape": "ok"}))



def render():
    v = LOCK["codex_version"]
    tag = LOCK["source"]["tag"]
    if tag != "rust-v" + v:
        raise ValueError("Codex source and version disagree")
    native, schema = LOCK["linux_x64"], LOCK["experimental_schema"]
    checked(ROOT / schema["manifest"], schema["manifest_sha256"])
    verify_protocol(schema)
    facts = {"VERSION": v, "TAG": tag, "BINARY_SHA256": native["binary_sha256"],
             "SCHEMA_SHA256": schema["manifest_sha256"], "BINARY_MEMBER": native["binary"]}
    return ('"""Generated from release-assets/lock.json by scripts/render_codex_pin.py."""\n'
            + "".join(f"{k} = {json.dumps(x)}\n" for k, x in facts.items()))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    output = render()
    if args.check:
        if TARGET.read_text() != output:
            raise SystemExit("Bundled Codex pin is out of sync")
    else:
        TARGET.write_text(output)
