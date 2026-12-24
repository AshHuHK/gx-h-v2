"""Historical handoffs. New consumers declare port purposes in their signed manifests."""
from gx_core.capabilities.input_domain import (
    PURPOSE_AUDIT_READONLY, PURPOSE_BACKBONE, PURPOSE_GENERAL, PURPOSE_RAW_COVALENT,
)

# These producer classifications use base names independently of consumer ports.
NON_STRUCTURAL_PRODUCERS = frozenset({
    "arxiv-search", "arxiv-fetch", "pubmed-search", "pubmed-fetch",
    "europepmc-search", "europepmc-fetch", "literature-search", "literature-fetch",
    "literature-archive", "social-workflow-search", "text-archive", "document-archive",
})

SEQUENCE_ONLY_PRODUCERS = frozenset({"mpnn-sequence-design", "ligandmpnn-design"})

# Versioned binding metadata for immutable legacy & published plugins whose manifests
# do not declare an explicit `port_purposes` block. Keyed by exact capability@version
# (never by capability-name substring guessing).
VERSIONED_PORT_METADATA = {
    # Read-only / audit / target-prep utilities
    "eval-macrocycle-profile-freeze@2": {"default_purpose": PURPOSE_AUDIT_READONLY, "governed_structural": False},
    "eval-macrocycle-profile-freeze@1": {"default_purpose": PURPOSE_AUDIT_READONLY, "governed_structural": False},
    "macrocycle-target-prep@1": {"default_purpose": PURPOSE_AUDIT_READONLY, "governed_structural": False},
    "macrocycle-target-prep@2": {"default_purpose": PURPOSE_AUDIT_READONLY, "governed_structural": False},
    "macrocycle-target-prep@3": {"default_purpose": PURPOSE_AUDIT_READONLY, "governed_structural": False},
    "macrocycle-target-prep@4": {"default_purpose": PURPOSE_AUDIT_READONLY, "governed_structural": False},
    "macrocycle-target-prep@5": {"default_purpose": PURPOSE_AUDIT_READONLY, "governed_structural": False},
    "arxiv-search@1": {"default_purpose": PURPOSE_AUDIT_READONLY, "governed_structural": False},
    "arxiv-search@2": {"default_purpose": PURPOSE_AUDIT_READONLY, "governed_structural": False},
    "arxiv-fetch@1": {"default_purpose": PURPOSE_AUDIT_READONLY, "governed_structural": False},
    "arxiv-fetch@2": {"default_purpose": PURPOSE_AUDIT_READONLY, "governed_structural": False},
    "social-workflow-search@1": {"default_purpose": PURPOSE_AUDIT_READONLY, "governed_structural": False},
    "social-workflow-search@2": {"default_purpose": PURPOSE_AUDIT_READONLY, "governed_structural": False},
    # Backbone-compatible sequence design / bridge / stage1 capabilities
    "mpnn-sequence-design@1": {"default_purpose": PURPOSE_BACKBONE, "governed_structural": True},
    "mpnn-sequence-design@2": {"default_purpose": PURPOSE_BACKBONE, "governed_structural": True},
    "mpnn-sequence-design@3": {"default_purpose": PURPOSE_BACKBONE, "governed_structural": True},
    "rosetta-macrocycle-bridge@1": {"default_purpose": PURPOSE_BACKBONE, "governed_structural": True},
    "macrocycle-stage1-filter@4": {"default_purpose": PURPOSE_BACKBONE, "governed_structural": True},
    "macrocycle-stage1-filter@5": {"default_purpose": PURPOSE_BACKBONE, "governed_structural": True},
    "macrocycle-stage1-filter@6": {"default_purpose": PURPOSE_BACKBONE, "governed_structural": True},
    "macrocycle-stage1-filter@7": {"default_purpose": PURPOSE_BACKBONE, "governed_structural": True},
    "eval-macrocycle-topology-chem@1": {"default_purpose": PURPOSE_RAW_COVALENT, "governed_structural": True},
    # Formal all-atom / refolding / scoring / consensus consumers
    "af2-macrocycle-cofold-eval@1": {"default_purpose": PURPOSE_GENERAL, "governed_structural": True},
    "af2-macrocycle-cofold-eval@2": {"default_purpose": PURPOSE_GENERAL, "governed_structural": True},
    "af3-macrocycle-cofold-eval@1": {"default_purpose": PURPOSE_GENERAL, "governed_structural": True},
    "af3-macrocycle-cofold-eval@2": {"default_purpose": PURPOSE_GENERAL, "governed_structural": True},
    "macrocycle-boltz2-cofold-eval@5": {"default_purpose": PURPOSE_GENERAL, "governed_structural": True},
    "macrocycle-boltz2-cofold-eval@6": {"default_purpose": PURPOSE_GENERAL, "governed_structural": True},
    "protenix-macrocycle-cofold-eval@1": {"default_purpose": PURPOSE_GENERAL, "governed_structural": True},
    "protenix-20250630-macrocycle-cofold-eval@2": {"default_purpose": PURPOSE_GENERAL, "governed_structural": True},
    "protenix-20250630-macrocycle-cofold-eval@3": {"default_purpose": PURPOSE_GENERAL, "governed_structural": True},
    "rosetta-interface-filter@1": {"default_purpose": PURPOSE_GENERAL, "governed_structural": True},
    "rosetta-interface-filter@2": {"default_purpose": PURPOSE_GENERAL, "governed_structural": True},
    "rosetta-interface-filter@3": {"default_purpose": PURPOSE_GENERAL, "governed_structural": True},
    "rosetta-interface-filter@4": {"default_purpose": PURPOSE_GENERAL, "governed_structural": True},
    "eval-macrocycle-orthogonal-consensus@1": {"default_purpose": PURPOSE_GENERAL, "governed_structural": True},
    "eval-macrocycle-orthogonal-consensus@2": {"default_purpose": PURPOSE_GENERAL, "governed_structural": True},
    "eval-macrocycle-orthogonal-consensus@3": {"default_purpose": PURPOSE_GENERAL, "governed_structural": True},
    "eval-macrocycle-interface-developability@1": {"default_purpose": PURPOSE_RAW_COVALENT, "governed_structural": True},
    "eval-macrocycle-interface-developability@2": {"default_purpose": PURPOSE_RAW_COVALENT, "governed_structural": True},
    "eval-macrocycle-interface-developability@3": {"default_purpose": PURPOSE_RAW_COVALENT, "governed_structural": True},
    "eval-macrocycle-interface-developability@4": {"default_purpose": PURPOSE_RAW_COVALENT, "governed_structural": True},
    "eval-macrocycle-interface-developability@5": {"default_purpose": PURPOSE_RAW_COVALENT, "governed_structural": True},
    "eval-protein-binder-standard@1": {"default_purpose": PURPOSE_GENERAL, "governed_structural": True},
    "eval-protein-binder-standard@2": {"default_purpose": PURPOSE_GENERAL, "governed_structural": True},
    "eval-protein-binder-standard@3": {"default_purpose": PURPOSE_GENERAL, "governed_structural": True},
    "eval-protein-binder-standard@4": {"default_purpose": PURPOSE_GENERAL, "governed_structural": True},
    "apnovo-motif-scaffold@1": {"default_purpose": PURPOSE_GENERAL, "governed_structural": True},
    "apnovo-motif-scaffold@2": {"default_purpose": PURPOSE_GENERAL, "governed_structural": True},
    "apnovo-motif-scaffold@3": {"default_purpose": PURPOSE_GENERAL, "governed_structural": True},
    "apnovo-motif-scaffold@4": {"default_purpose": PURPOSE_GENERAL, "governed_structural": True},
}
