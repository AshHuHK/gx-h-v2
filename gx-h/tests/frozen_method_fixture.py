"""Reproduce the exact grants held by a historical research case."""

from gx_core.p0 import capability_views, catalog_index


def frozen_options(*references):
    installed = {row["capability_version"]: row for row in catalog_index.installed_methods()}
    return [capability_views.catalog_pin(installed[ref]) for ref in references]
