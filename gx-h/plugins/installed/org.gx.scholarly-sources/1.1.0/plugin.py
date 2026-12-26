"""Goal method binding for upgraded authorized WeChat / Xiaohongshu community lead intake (v2)."""
from .methods.social_v2 import social_intake

SOCIAL = "social-source-intake@2"


def validate(ctx, capability, inputs, parameters, *, producers):
    if capability != SOCIAL:
        raise ValueError(f"Unknown capability {capability}")
    if len(inputs) != 1 or parameters or inputs[0] in producers:
        raise ValueError(f"{SOCIAL} takes one PI-supplied community link or export JSON with parameters={{}}")
    social_intake(ctx.read_bytes(inputs[0]))


def bind(ctx, capability, refs, parameters):
    validate(ctx, capability, refs, parameters, producers={})
    return {"source": refs[0]}, {}


def register(ctx):
    ctx.capabilities.add_manifest("methods/social.json")
    ctx.goal_methods.register(SOCIAL, validate=validate, bind=bind)
