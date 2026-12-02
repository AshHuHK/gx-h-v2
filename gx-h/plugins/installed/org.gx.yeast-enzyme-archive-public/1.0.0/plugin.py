"""Public-20261202 S288C archive lookup and comparison bound to GX Goals."""
LOOKUP = "yeast-archive-lookup@3"
COMPARE = "yeast-archive-compare@2"
SUBSTRATES = ("maltose", "isomaltose", "trehalose", "lactose")
ROLES = ("query", "prior_records")


def validate(ctx, method, inputs, parameters, *, producers):
    if method == LOOKUP:
        if inputs or set(parameters) != {"taxid", "substrate"}:
            raise ValueError("Use inputs=[] and parameters taxid (integer) and substrate (one archived sugar).")
        if type(parameters["taxid"]) is not int or parameters["taxid"] != 559292:
            raise ValueError("This archive covers S. cerevisiae S288C, NCBI taxid 559292.")
        if parameters["substrate"] not in SUBSTRATES:
            raise ValueError("Supported archive substrates: " + ", ".join(SUBSTRATES))
        return
    if method == COMPARE:
        if parameters or len(inputs) != 2 or inputs[0] == inputs[1]:
            raise ValueError("Supply distinct query and prior_records attachments and empty parameters.")
        return
    raise ValueError(f"Unsupported method {method}")


def bind(ctx, method, refs, parameters):
    validate(ctx, method, refs, parameters, producers={})
    if method == LOOKUP:
        return {}, parameters
    return {"query": refs[0], "prior_records": refs[1]}, {}


def register(ctx):
    ctx.capabilities.add_manifest("methods/lookup.json")
    ctx.goal_methods.register(LOOKUP, validate=validate, bind=bind)
    ctx.capabilities.add_manifest("methods/compare.json")
    ctx.goal_methods.register(COMPARE, validate=validate, bind=bind)
