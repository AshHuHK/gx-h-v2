"""Domain-neutral discriminating experiment and model comparison research module."""
import json


def register(ctx):
    declaration = json.loads(ctx.read_file("module_declaration.json").decode("utf-8"))
    ctx.research_modules.register(**declaration)
