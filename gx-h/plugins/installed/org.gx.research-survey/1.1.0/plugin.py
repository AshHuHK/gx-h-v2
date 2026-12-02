"""WorkflowBlueprint/1 survey capability and v2 workflow survey module."""

METHOD = "workflow-blueprint-read@1"


def validate(ctx, capability, inputs, parameters, *, producers):
    if capability != METHOD:
        raise ValueError(f"Unknown capability {capability}")
    if inputs:
        raise ValueError(f"{METHOD} takes inputs=[] and parameters={{}}")
    if parameters:
        raise ValueError(f"{METHOD} takes no parameters, got {sorted(parameters)}")


def bind(ctx, capability, refs, parameters):
    validate(ctx, capability, refs, parameters, producers={})
    return {}, {}


def register(ctx):
    ctx.capabilities.add_manifest("methods/workflow-blueprint-read.json")
    ctx.goal_methods.register(METHOD, validate=validate, bind=bind)
    ctx.research_modules.register(
        module_id="method_workflow_survey",
        version="2",
        purpose="Shortlist applicable models, open repositories, and WorkflowBlueprint/1 macrocycle design specifications.",
        output="module_report_bundle",
        cost_class="local_read",
        efforts=["medium", "deep"],
        focuses=["model", "workflow", "evaluation", "macrocycle"],
        input_roles=["model_card", "workflow_spec", "evaluation_spec", "method_spec"],
        instructions=ctx.read_file("survey_v2.md").decode("utf-8").strip(),
        catalog_access="public_methods",
        capabilities=[METHOD],
        tools=["gx_task_context", "gx_read_artifact", "gx_query_catalog", "gx_decide_revision", "gx_submit_module_report"],
    )
