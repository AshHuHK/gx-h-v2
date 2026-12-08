"""What the unit written in a method's metric declaration stands for: the unit to compute with and the quantity kind.

Signed data, version 1 (2026-12-08). It reads declarations only. A unit that a result document states for itself
is taken as written, unless it is the very string the method declared for that metric. A published version is not
edited: a changed reading is added to VERSIONS as the next one. A new plugin version declares `unit` and
`quantity_kind` itself and needs no entry here.
"""

# Strings that mean the same in every declaration -> (unit, quantity kind).
# A counted noun stays in the declaration, where it says what is counted; the kind is `count` for all of them.
WORDS = {
    **dict.fromkeys(("variants", "proteins", "blocks", "residues", "sequences", "mutations", "atoms", "assays",
                     "pairs", "reactions", "records"), ("1", "count")),
    "angstrom": ("angstrom", "length"), "Å": ("angstrom", "length"),
    "angstrom2": ("angstrom**2", "area"), "Å²": ("angstrom**2", "area"),
}

_COFOLD = {"binder_mean_plddt": ("1", "1", "plddt_100"), "iptm": ("1", "1", "fraction"),
           "hotspot_coverage_fraction": ("1", "1", "fraction")}
_QUADS = {"n_epistasis_quads": ("quads", "1", "count")}
# Signed plugin versions whose own declaration cannot say it, because what the string means depends on the
# plugin's script: (plugin, versions, {metric: (declared string, unit, quantity kind)}).
_SIGNED = (
    ("org.gx.eval-enzyme-holo", ("1.0.0", "1.0.1"), {
        "motif_heavy_atom_rmsd_angstrom": ("A", "angstrom", "length"), "mean_plddt": ("pLDDT", "1", "plddt_100")}),
    ("org.gx.published-kinetics", ("1.0.0",), {
        "paired_wt_median_absolute_log10_error": ("log10", "1", "log10_ratio_error")}),
    ("org.gx.enzyme-epistasis", ("1.0.0",), {**_QUADS, "n_epistasis_quads_scored": ("quads", "1", "count")}),
    ("org.gx.enzyme-epistasis", ("1.1.0", "1.2.0", "1.5.0"), _QUADS),
    ("org.gx.enzyme-panel", ("1.0.0",), _QUADS),
    ("org.gx.macrocycle-cofold-eval", ("1.0.0", "1.1.0", "1.2.0", "1.2.1", "1.3.0", "1.3.1", "1.3.2"), _COFOLD),
    ("org.gx.model-af2-macrocycle", ("1.0.0", "1.0.1", "1.0.2", "1.0.3"), _COFOLD),
    ("org.gx.model-af3", ("1.1.0", "1.2.0"), _COFOLD),
    ("org.gx.model-protenix", ("1.1.0", "1.3.0", "1.3.1", "1.3.2", "1.3.3", "1.3.4"), _COFOLD),
    ("org.gx.model-colabdesign", ("2.0.0",), {k: _COFOLD[k] for k in ("binder_mean_plddt", "iptm")}),
)
SIGNED_METRICS = {(plugin, version, metric): reading for plugin, versions, metrics in _SIGNED
                  for version in versions for metric, reading in metrics.items()}

VERSIONS = {1: (WORDS, SIGNED_METRICS)}
VERSION = 1


def declared_scale(text, *, plugin=None, metric=None, version=VERSION):
    """(unit, quantity kind) of the unit a method declares for a metric; `plugin` is its (id, version)."""
    words, signed_metrics = VERSIONS[version]
    signed = signed_metrics.get((*plugin, metric)) if plugin else None
    if signed and signed[0] == text:
        return signed[1:]
    return words.get(text.strip(), (text, None))
