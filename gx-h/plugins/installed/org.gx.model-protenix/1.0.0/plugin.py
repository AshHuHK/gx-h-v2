"""Independent structure prediction with a named Protenix checkpoint.

Two capabilities, one job script. They are separate capabilities rather than one with a
model parameter because the checkpoints differ in what they may be used to judge: their
training data cutoffs are 2021-09-30 (``protenix-v2``) and 2025-06-30
(``protenix_base_20250630_v1.0.0``). A Lead that could switch instrument mid-run by
passing a parameter could compare two predictions that are not comparable, and the Run
record would not say which instrument produced which number. The model name is therefore
an argv literal in each method card, not a parameter.

Scope of this first version, stated here because it is a limitation a reader will look
for: the input is an already-prepared Protenix request JSON. Deriving that request from a
designed structure means extracting sequences and deciding each chain's polymer type,
which is precisely where an off-by-one or a mistyped chain becomes a silent wrong answer,
so it is not folded into this capability. Preparing the request belongs upstream of here.

MSA is a parameter with an off default, not a policy. The station's MSA data is being
completed, and upstream's ``--use_msa false`` also suppresses RNA MSA features, so both
switches are passed explicitly on every run and both are recorded in the output.
"""
V2 = "protenix-v2-fold@1"
V2_MSA = "protenix-v2-fold-msa@1"
BASE_20250630 = "protenix-20250630-fold@1"
ROLES = ("request", "msa_a3m")

PARAMETERS = ("seeds", "cycle", "step", "samples", "use_msa", "use_rna_msa", "use_template")

# Deliberately no upper bounds on cycle, step or samples. Upstream's own recommended values
# are cycle 10 and step 200, a bigger budget is a legitimate ask, and a ceiling invented here
# would refuse a run the station is willing to pay for. What actually bounds a run is the
# station's resource gates: wall_seconds in this capability's manifest, limits.gpu
# (max_wall_minutes, max_concurrent_gpu_jobs) and the preflight's requested_fits_free. The
# checks below only reject input that would make upstream do something other than what was
# asked.


def _parameters(parameters):
    given = dict(parameters)
    unknown = sorted(set(given) - set(PARAMETERS))
    if unknown:
        raise ValueError(f"this method takes no parameter(s) {unknown}")

    seeds = given.get("seeds")
    if not isinstance(seeds, str) or not seeds.strip():
        raise ValueError("seeds must be a non-empty comma separated string, e.g. \"101\" or "
                         "\"101,102\"; it is recorded with every prediction")
    parts = [s.strip() for s in seeds.split(",") if s.strip()]
    if not parts or any(not s.isdigit() for s in parts):
        raise ValueError("every seed must be a non-negative integer")

    for name in ("cycle", "step", "samples"):
        value = given.get(name)
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            raise ValueError(f"{name} must be a positive integer")

    # Strings, not booleans: a bool cannot be substituted into argv by
    # manifest.coerce_parameter, so the manifest's defaults are "true"/"false" and the
    # parameter keeps that shape all the way to the job script, which parses it.
    truth = {}
    for name in ("use_msa", "use_rna_msa", "use_template"):
        value = given.get(name)
        if isinstance(value, bool) or not isinstance(value, str) or \
                value.strip().lower() not in ("true", "false"):
            raise ValueError(f"{name} must be the string 'true' or 'false'")
        truth[name] = value.strip().lower() == "true"
    if truth["use_rna_msa"] and not truth["use_msa"]:
        raise ValueError("use_rna_msa requires use_msa: upstream's --use_msa false suppresses the "
                         "RNA MSA features too, so the pair would not do what it says")
    return given


def validate(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) not in (1, 2):
        raise ValueError("Supply a prepared Protenix request JSON, optionally followed by one A3M "
                         "for its protein chain. This capability does not derive a request from "
                         "coordinates; see the plugin docstring")
    given = _parameters(parameters)
    if len(inputs) == 2 and given["use_msa"].strip().lower() != "true":
        raise ValueError("an MSA was supplied as a second input but use_msa is 'false'; upstream "
                         "would read the file and drop the features, which reads afterwards as an "
                         "MSA run that used none")


def bind(ctx, capability, refs, parameters):
    _parameters(parameters)
    if len(refs) not in (1, 2):
        raise ValueError("Supply one request JSON, optionally followed by one A3M")
    bound = {"request": refs[0]}
    if len(refs) == 2:
        bound["msa_a3m"] = refs[1]
    return bound, dict(parameters)


def project(content):
    """Keep the brief readable: identity, what was switched on, and the counts that matter.

    ``entries_requested`` sits next to ``entries_predicted`` because upstream swallows a
    failed entry and still exits zero, so the pair is the only thing that distinguishes a
    complete answer from a partial one.
    """
    if not isinstance(content, dict) or content.get("schema") != "gx.protenix_fold/1":
        return content
    return {
        "schema": content["schema"],
        "model_name": content.get("model_name"),
        "training_data_cutoff": content.get("training_data_cutoff"),
        "settings": content.get("settings"),
        "msa": content.get("msa"),
        "msa_supplied": content.get("msa_supplied"),
        "n_msa_reported": content.get("n_msa_reported"),
        "denominators": content.get("denominators"),
        "best": content.get("best"),
        "predictions": [
            {k: row.get(k) for k in ("entry", "seed", "rank", "plddt", "ptm", "iptm")}
            for row in content.get("predictions", [])
        ],
        "read_full_record_with": "gx_read_artifact",
        "limitations": content.get("limitations"),
    }


def register(ctx):
    ctx.capabilities.add_manifest("methods/protenix-v2-fold.json")
    ctx.capabilities.add_manifest("methods/protenix-20250630-fold.json")
    # The two-input variant. A method card on disk is not a capability: without this line and
    # the matching entries in gx_plugin.json, gx-p0 start refuses the Run with "Selected Goal
    # plugin supplies none of the requested capabilities", naming the plugin rather than the
    # capability, so the message does not point at the file that is missing a registration.
    ctx.capabilities.add_manifest("methods/protenix-v2-fold-msa.json")
    for method in (V2, BASE_20250630, V2_MSA):
        ctx.goal_methods.register(method, validate=validate, bind=bind, project=project)
