"""Search MSA and templates with AlphaFold 3's pipeline, and fold what the search produced.

Two capabilities, one plugin, deliberately split along the device boundary. The search is
CPU: HMMER against 306 GB of protein databases, measured at about 18 minutes for one chain
at eight threads, and it must not touch the GPU. The fold is GPU. Splitting them also makes
the searched features an artefact in their own right, which is what lets the same MSA feed
both AlphaFold 3 and Protenix instead of each model searching again.

The exchange format is upstream's own augmented input, ``<name>_data.json``: per chain,
``unpairedMsa`` and ``pairedMsa`` are A3M text and ``templates`` is a list. AlphaFold 3 reads
that file directly. Protenix reads an A3M path, so the search also writes one file per chain.

What this plugin will not do is judge an MSA by its depth. A de novo sequence has no natural
homologues: measured on this host, the station's Top7 control returns 2 sequences from a 17 GB
database while the natural control GABARAP returns 516 from the same one. A depth floor
written into the capability would therefore be wrong for every designed sequence the station
produces. The depth is recorded per chain and the judgement belongs to whoever asked.
"""
SEARCH = "af3-msa-template-search@1"
FOLD = "af3-fold@1"

SEARCH_PARAMETERS = ("max_template_date", "threads", "templates")
FOLD_PARAMETERS = ("seed", "diffusion_samples", "recycles", "buckets")


def _search_parameters(parameters):
    given = dict(parameters)
    unknown = sorted(set(given) - set(SEARCH_PARAMETERS))
    if unknown:
        raise ValueError(f"{SEARCH} takes no parameter(s) {unknown}")
    date = given.get("max_template_date")
    if not isinstance(date, str) or len(date) != 10 or date[4] != "-" or date[7] != "-":
        raise ValueError("max_template_date must be YYYY-MM-DD. It is not cosmetic: templates "
                         "released after it are excluded, which is how a prediction of a known "
                         "structure avoids being handed that structure as its own template")
    threads = given.get("threads")
    if not isinstance(threads, int) or isinstance(threads, bool) or threads < 1:
        raise ValueError("threads must be a positive integer")
    templates = given.get("templates")
    if isinstance(templates, bool) or not isinstance(templates, str) or \
            templates.strip().lower() not in ("true", "false"):
        raise ValueError("templates must be the string 'true' or 'false'; a bool cannot be "
                         "substituted into argv")
    return given


def _fold_parameters(parameters):
    given = dict(parameters)
    unknown = sorted(set(given) - set(FOLD_PARAMETERS))
    if unknown:
        raise ValueError(f"{FOLD} takes no parameter(s) {unknown}")
    for name in ("seed", "diffusion_samples", "recycles"):
        value = given.get(name)
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            raise ValueError(f"{name} must be a positive integer")
    buckets = given.get("buckets")
    if not isinstance(buckets, str) or not buckets.strip():
        raise ValueError("buckets must be a comma separated string of token bucket sizes")
    for piece in buckets.split(","):
        if not piece.strip().isdigit():
            raise ValueError(f"bucket {piece!r} is not a positive integer")
    return given


def validate_search(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) != 1:
        raise ValueError("Supply exactly one AlphaFold 3 input JSON naming the sequences to "
                         "search for. The MSA fields may be absent or empty; this fills them")
    _search_parameters(parameters)


def bind_search(ctx, capability, refs, parameters):
    _search_parameters(parameters)
    if len(refs) != 1:
        raise ValueError("Supply exactly one AlphaFold 3 input JSON")
    return {"request": refs[0]}, dict(parameters)


def validate_fold(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) != 1:
        raise ValueError("Supply exactly one AlphaFold 3 input JSON, normally the data.json an "
                         "af3-msa-template-search produced. This capability does not search: it "
                         "folds the features the request carries")
    _fold_parameters(parameters)


def bind_fold(ctx, capability, refs, parameters):
    _fold_parameters(parameters)
    if len(refs) != 1:
        raise ValueError("Supply exactly one AlphaFold 3 input JSON")
    return {"request": refs[0]}, dict(parameters)


def project_search(content):
    """Depth and template counts per chain: the two numbers a reader needs, and the device
    reading, because a search that declares no GPU and then holds one is the failure that
    looks like success."""
    if not isinstance(content, dict) or content.get("schema") != "gx.af3_search/1":
        return content
    return {
        "schema": content["schema"],
        "name": content.get("name"),
        "settings": content.get("settings"),
        "denominators": content.get("denominators"),
        "device": content.get("device"),
        "elapsed_seconds": content.get("elapsed_seconds"),
        "chains": [{k: row.get(k) for k in
                    ("id", "kind", "sequence_length", "unpaired_msa_depth", "template_count")}
                   for row in content.get("chains", [])],
        "read_full_record_with": "gx_read_artifact",
        "limitations": content.get("limitations"),
    }


def project_fold(content):
    if not isinstance(content, dict) or content.get("schema") != "gx.af3_fold/1":
        return content
    return {
        "schema": content["schema"],
        "name": content.get("name"),
        "settings": content.get("settings"),
        # The acceptance signal: a fold claiming to have consumed a searched MSA must not
        # report "empty" here.
        "msa": content.get("msa"),
        "denominators": content.get("denominators"),
        "model_confidences": content.get("model_confidences"),
        "output_terms": content.get("output_terms"),
        "read_full_record_with": "gx_read_artifact",
        "limitations": content.get("limitations"),
    }


def register(ctx):
    ctx.capabilities.add_manifest("methods/af3-msa-template-search.json")
    ctx.capabilities.add_manifest("methods/af3-fold.json")
    ctx.goal_methods.register(SEARCH, validate=validate_search, bind=bind_search,
                              project=project_search)
    ctx.goal_methods.register(FOLD, validate=validate_fold, bind=bind_fold, project=project_fold)
