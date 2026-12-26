"""Bind the depositional record inventory to one selected original via declarative manifest contract."""


def register(ctx):
    ctx.capabilities.add_manifest("methods/polymer-records.json")
