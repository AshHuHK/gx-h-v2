"""Exact dual-digest pinned legacy slot compatibility rules for already-sealed GX releases.

Lives outside gx_core/ so gx_core/capabilities/contract.py remains 100% domain-agnostic with
zero adapters.* imports and zero plugin-name branching. Injected once at trusted host startup
via contract.set_compatibility_resolver(slot_rules_for).

Every entry is pinned by exact 4-tuple:
    (capability_version, provider, portable_sha256, provider_sha256)
Missing or mismatched provider/digests NEVER receive relaxed slot rules.
"""
from __future__ import annotations

from collections.abc import Mapping

from gx_core.capabilities.contract import SlotDefaultRule

_DEFAULT_FROM_TARGET_CRIT = {
    "evaluation_criteria": SlotDefaultRule(default_from="target_spec"),
}
_DEFAULT_FROM_TARGET_CRIT_PARENT = {
    "evaluation_criteria": SlotDefaultRule(default_from="target_spec"),
    "parent_cohort": SlotDefaultRule(default_from="target_spec"),
}
_DEFAULT_FROM_TARGET_CRIT_MSA = {
    "evaluation_criteria": SlotDefaultRule(default_from="target_spec"),
    "target_msa": SlotDefaultRule(default_from="target_spec"),
}
_DEFAULT_FROM_TARGET_CRIT_MSA_PARENT = {
    "evaluation_criteria": SlotDefaultRule(default_from="target_spec"),
    "target_msa": SlotDefaultRule(default_from="target_spec"),
    "parent_cohort": SlotDefaultRule(default_from="target_spec"),
}
_DEFAULT_FROM_TARGET_CRIT_AF3_MSA = {
    "evaluation_criteria": SlotDefaultRule(default_from="target_spec"),
    "target_msa_data": SlotDefaultRule(default_from="target_spec"),
}
_DEFAULT_FROM_TARGET_PARENT = {
    "parent_cohort": SlotDefaultRule(default_from="target_spec"),
}
_DEFAULT_FROM_TARGET_COHORT = {
    "candidate_cohort": SlotDefaultRule(default_from="target_spec"),
}
_DEFAULT_FROM_TARGET_SEQ = {
    "sequence_cohort": SlotDefaultRule(default_from="target_spec"),
}
_DEFAULT_FROM_INPUT_TARGET = {
    "target_spec": SlotDefaultRule(default_from="input"),
}
_DEFAULT_FROM_INPUT_MSA = {
    "msa_a3m": SlotDefaultRule(default_from="input"),
}
_DEFAULT_FROM_FOLD_APO = {
    "apo_structure": SlotDefaultRule(default_from="fold_provenance"),
}
_DEFAULT_FROM_PARENT_MOTIF = {
    "catalytic_motif": SlotDefaultRule(default_from="parent_spec"),
}
_DEFAULT_FROM_MEAS_EPISTASIS = {
    "single_site_a": SlotDefaultRule(default_from="measurements"),
    "single_site_b": SlotDefaultRule(default_from="measurements"),
}
_AUTH_STRUCTURE = {
    "structure": SlotDefaultRule(authorized_lookup=True),
}
_AUTH_GLYCO_CTX = {
    "review_context": SlotDefaultRule(authorized_lookup=True),
    "assay": SlotDefaultRule(authorized_lookup=True),
}
_DEFAULT_FROM_AF2_CRIT = {
    "evaluation_criteria": SlotDefaultRule(default_from="af2_cohort"),
}
_DEFAULT_FROM_SEC_TERT = {
    "tertiary_cohort": SlotDefaultRule(default_from="secondary_cohort"),
}
_CONSENSUS_V2_PLUS = {
    "primary_structure": SlotDefaultRule(authorized_lookup=True),
    "secondary_structure": SlotDefaultRule(authorized_lookup=True),
    "target_spec": SlotDefaultRule(authorized_lookup=True),
    "evaluation_criteria": SlotDefaultRule(authorized_lookup=True),
}
_AUTH_TL1A_GEOMETRY = {
    "criteria": SlotDefaultRule(authorized_lookup=True),
    "selection": SlotDefaultRule(authorized_lookup=True),
}
_AUTH_TL1A_REVIEW = {
    "criteria": SlotDefaultRule(authorized_lookup=True),
    "observations": SlotDefaultRule(authorized_lookup=True),
}

# Exact (capability_version, provider, portable_sha256, provider_sha256) -> slot rules
_PINNED_SEALED_RELEASES: dict[tuple[str, str, str, str], dict[str, SlotDefaultRule]] = {
    # AF2 macrocycle cofold eval (workers accept 2/3/4 inputs; evaluation_criteria & parent_cohort default from target_spec)
    (
        "af2-macrocycle-cofold-eval@4",
        "org.gx.model-af2-macrocycle@1.0.3",
        "e93030d4bb13d92298fbbc2cf874c0668f4939eafe9c335e3eaabf8584b4e63b",
        "18b9b23042e57cb37bfef7b00118e64f3d77113e3cfc09d41e43a12d249a63fb",
    ): _DEFAULT_FROM_TARGET_CRIT_PARENT,
    (
        "af2-macrocycle-cofold-eval@3",
        "org.gx.model-af2-macrocycle@1.0.2",
        "c29b20e16d8b5ec10034872b11f6d09b868b18d910d5b712ac0b345445ea95b9",
        "993b1ea9396709cdd45099c62441fa6b905d3421e4630e0bf7cd7dc8edfcd029",
    ): _DEFAULT_FROM_TARGET_CRIT_PARENT,
    (
        "af2-macrocycle-cofold-eval@2",
        "org.gx.model-af2-macrocycle@1.0.1",
        "4fe6e77b7840ab2efd961572690948b20822187b28a74c4298d6405a536afe36",
        "47ebcc539b5b184e100be690e0ebc31c99e9bda1070acc44d83c7b683a8f3650",
    ): _DEFAULT_FROM_TARGET_CRIT_PARENT,
    (
        "af2-macrocycle-cofold-eval@1",
        "org.gx.model-af2-macrocycle@1.0.0",
        "ede6f9845d0e909562e85cecdde8cf52f096e2fbec4ad5ab93ca043cba0f35fb",
        "dc09dcec864a6c592f83f564fd556eed48586475d89b9850ff65286ba84214c8",
    ): _DEFAULT_FROM_TARGET_CRIT_PARENT,
    # AF3 macrocycle cofold eval & MSA search
    (
        "af3-macrocycle-cofold-eval@2",
        "org.gx.model-af3@1.2.0",
        "f4af8ad0713a98c7d50ee24b4b70fd6b2e8b711ffa6d35996314ef1fcce2dee3",
        "1b5ac69545fe1c1afa45187edee0b3f3bd7176b9e2595317f5e737a16586bd57",
    ): _DEFAULT_FROM_TARGET_CRIT_AF3_MSA,
    (
        "af3-macrocycle-cofold-eval@1",
        "org.gx.model-af3@1.1.0",
        "c0c14e7d7b892b5014177ece1a4c67d66b427fef25ec48d57c77d6331096ec22",
        "823dcdadd8fb053d7ba4eb76078490ec3fceadd24469c03eb996803c474bf23c",
    ): _DEFAULT_FROM_TARGET_CRIT_AF3_MSA,
    (
        "af3-msa-template-search@3",
        "org.gx.model-af3@1.2.0",
        "e4ac1671d58126846ec3f193c13990bc3bc4707d3fb6785a68d61f567ed60a71",
        "1b5ac69545fe1c1afa45187edee0b3f3bd7176b9e2595317f5e737a16586bd57",
    ): _DEFAULT_FROM_INPUT_TARGET,
    (
        "af3-msa-template-search@2",
        "org.gx.model-af3@1.1.0",
        "94cb8e4f487e428fae67f4a7ee353ae23b1c110d4ad9c3e9bd415dbbfb66e382",
        "823dcdadd8fb053d7ba4eb76078490ec3fceadd24469c03eb996803c474bf23c",
    ): _DEFAULT_FROM_INPUT_TARGET,
    # ColabDesign & ColabFold
    (
        "colabdesign-af2-design@1",
        "org.gx.model-colabdesign@1.0.0",
        "699fd3a58b3b972d0ddc65bed3482a1207bcb691be65ec269ac2ead2edfcec0e",
        "ec127ce61ff78019da605868988a494de7951cf01f79049ae8e7e1fb40bd4beb",
    ): _DEFAULT_FROM_INPUT_TARGET,
    (
        "colabdesign-protein-design@2",
        "org.gx.model-colabdesign@2.0.0",
        "eb2e400f67c7986d7e371ada3a7a5e384ec94d269710c4b9744d606d971e8874",
        "dd9b1d4afe3bf78b0ce57088d2d930dba5984ccddac1bb79872412cece3f0b1e",
    ): _DEFAULT_FROM_INPUT_TARGET,
    (
        "colabfold-af2-fold@3",
        "org.gx.model-colabfold@1.2.0",
        "e61c1a7db82b677321fe9be7ed374210feb06cce44f439eee0836c8818a8cd57",
        "0fe7b082069b0fe6ac42e325a76914783b8a54d6d079e6aa2ed19d646b58cc21",
    ): _DEFAULT_FROM_INPUT_MSA,
    (
        "colabfold-af2-fold@2",
        "org.gx.model-colabfold@1.1.0",
        "87ee26677db11faec0d69d7a8a1c489e0bb90509c0e1cfbd6071afb2accd840a",
        "73241e180a95528c24e533cba6665736a9ef867293d1cc898897ece493750f4d",
    ): _DEFAULT_FROM_INPUT_MSA,
    (
        "colabfold-af2-fold@1",
        "org.gx.model-colabfold@1.0.0",
        "19629c1ab91ee72b954f700971734c385e252eb45fbb7da7f83b902d55e55d7a",
        "599a0753c3940ad1fb1ce379bbec854e918bfbeca9b5eb1a756473470078827a",
    ): _DEFAULT_FROM_INPUT_MSA,
    (
        "colabfold-mmseqs-search@2",
        "org.gx.model-colabfold@1.0.1",
        "a2410f026198e7da437d777c79f8a7d40a87ece1caa17815e10ae8ec0b823acf",
        "3be7ab26b2ef57fc930f88c91c77098da1017cc60478f696ac16ad7c077e7ce7",
    ): _DEFAULT_FROM_INPUT_TARGET,
    (
        "colabfold-mmseqs-search@1",
        "org.gx.model-colabfold@1.0.0",
        "6fdf5f70cf953d0f6c4c517453a9352f6bf7d63c3489880d92128e3fa3f81847",
        "599a0753c3940ad1fb1ce379bbec854e918bfbeca9b5eb1a756473470078827a",
    ): _DEFAULT_FROM_INPUT_TARGET,
    # Enzyme epistasis, panel, holo & glycosidase
    (
        "enzyme-epistasis-review@5",
        "org.gx.enzyme-epistasis@1.7.0",
        "ce07e09f2e7dcce1aec25290ca671438676d3c3e34ed5b447b707d78488b5fc7",
        "9be8bbeef8494a0351e5c692c28c8cbb1e65de5fe03edb7b3bb5081621c82254",
    ): _DEFAULT_FROM_MEAS_EPISTASIS,
    (
        "enzyme-epistasis-review@4",
        "org.gx.enzyme-epistasis@1.5.0",
        "58924e22eab659480380ac99b6b614e8b95d976c3d7304f40b845b8b3bb7fa8e",
        "34bc5c1319746d4864a5d2ac56d0c19f30b082b037909b504d4f5cfd446833b4",
    ): _DEFAULT_FROM_MEAS_EPISTASIS,
    (
        "enzyme-epistasis-review@3",
        "org.gx.enzyme-epistasis@1.2.0",
        "83081064ae0fd39590352cb5d6490251e4ea397595cb710e0af09dbe7b492652",
        "daa9c63812ab61d73a8994cf3f015b93755201b381f93b00880a7dd9a68f0846",
    ): _DEFAULT_FROM_MEAS_EPISTASIS,
    (
        "enzyme-epistasis-review@2",
        "org.gx.enzyme-epistasis@1.1.0",
        "ab96d2d1b535faacdcddf10680411717e12a8a014469ea02553788f77331f72c",
        "d65102a1a17af3bc6d25a12d34ccd013e87925c9a13a8ad5b08819168b09fb70",
    ): _DEFAULT_FROM_MEAS_EPISTASIS,
    (
        "enzyme-epistasis-review@1",
        "org.gx.enzyme-epistasis@1.0.0",
        "95eba243536046118fd6ce0300ad0940bce90fe7032f78647d9c0e9c7a9f3fd9",
        "fad2863c704b8c652bd051db3f836a1ab37baf55b707220e36484775286de3f9",
    ): _DEFAULT_FROM_MEAS_EPISTASIS,
    (
        "enzyme-panel-build@1",
        "org.gx.enzyme-panel@1.0.0",
        "dc7634ff4773881439d14520f057e5f42a6b58af6df46deb31ab3fa4bf6925f5",
        "fdbf73873be711fd73db204d9e8174f88c4547df7e347f8cb04a3e1ff589ccac",
    ): _DEFAULT_FROM_PARENT_MOTIF,
    (
        "enzyme-sa-mpnn@3",
        "org.gx.enzyme-epistasis@1.4.0",
        "237be7e374d52700f2daee309dccadbce5966b23df1518b42e6b10c2aedb2ef7",
        "ab6e4d048d83e613980ce68bf7e7990fee37f1406851dce49732e4f471fbe7ea",
    ): _AUTH_STRUCTURE,
    (
        "enzyme-thermompnn@3",
        "org.gx.enzyme-epistasis@1.4.0",
        "8125ce9219c147143a370368ffa68440514882b0d36b35414ecb346fe61985ee",
        "ab6e4d048d83e613980ce68bf7e7990fee37f1406851dce49732e4f471fbe7ea",
    ): _AUTH_STRUCTURE,
    (
        "eval-enzyme-holo@3",
        "org.gx.eval-enzyme-holo@1.1.0",
        "43d9274ef05c380eb9cb22e272f3672ed4106f4033a91eb3fb0c39e9053c68b6",
        "714697dde14da4bf90c352b4d8ffb8bee9e0245702fdbd3dbd54b3a21659f6ae",
    ): _DEFAULT_FROM_FOLD_APO,
    (
        "eval-enzyme-holo@2",
        "org.gx.eval-enzyme-holo@1.0.1",
        "8187c78477543f4d4735df9aa6edb71fb6cd8dd23e436ac4c385d0d55acb9909",
        "00f798f370f347e29d5170663548936c0d739831f89e799c7e45ea41b682ba1a",
    ): _DEFAULT_FROM_FOLD_APO,
    (
        "eval-enzyme-holo@1",
        "org.gx.eval-enzyme-holo@1.0.0",
        "d85135e71078fe4f291ded1f8d8b7bc6c65b46b98b54a4b8df90b0a5ba9c6b3b",
        "094533fa06d26ae7293fc387c8a2a792accec14771db390f5fb799c22403d6fd",
    ): _DEFAULT_FROM_FOLD_APO,
    (
        "glycosidase-activity-review@8",
        "org.gx.glycosidase-activity@1.7.0",
        "bb9e8bb2cf8207c4378eb6357b9cc3186852e1c7b081be06df123fbbd252e669",
        "b545c5d029c94e16afd12f8cb836f8b32a9ae0fd4226f9011bfd16902d443b59",
    ): _AUTH_GLYCO_CTX,
    (
        "glycosidase-activity-review@7",
        "org.gx.glycosidase-activity@1.6.0",
        "de9f0b717ceab311b45aca177b0ffec36bcd639f6567954eb4f1401b2bfe9023",
        "b5476e65195a4a412148cef25affb4fa1cbd74a36c3d650b0b6e4dc2c5187bdc",
    ): _AUTH_GLYCO_CTX,
    (
        "glycosidase-activity-review@6",
        "org.gx.glycosidase-activity@1.5.0",
        "5a2422251873a9d72366c8c2018ced06fae69cbb2092a187b4bfb0043effbd2f",
        "2e5f9a1eff41a9d3db986bf982530de7dd9a0076c7e38f9a1d2a2d0df728e072",
    ): _AUTH_GLYCO_CTX,
    (
        "glycosidase-activity-review@5",
        "org.gx.glycosidase-activity@1.4.0",
        "f46b3b977fca779bbed837d29b7f2159bec08e2c471489b6c7c2da7d0d108553",
        "2a2d5d6a3f56eda9edd6cdae2b6adfa1addbbfa164805cf4c186b4d63e03722c",
    ): _AUTH_GLYCO_CTX,
    (
        "glycosidase-activity-review@4",
        "org.gx.glycosidase-activity@1.3.0",
        "8092f32927eb08bf1d417477e101d608cb07878db63f4dbad8a4315ee38ac6ae",
        "2d22db91b052e5552889325ea1e058964a71b50f6607c753bf07573e8cc1727c",
    ): _AUTH_GLYCO_CTX,
    (
        "glycosidase-activity-review@3",
        "org.gx.glycosidase-activity@1.2.0",
        "b4da4c251e013b8afa4d9e3d2e82638b418d69257b11098e8ce3fecf51b855cf",
        "e61420aadba33a72de5f52d87e4474c4a9443e63d3aacf28b9eb958134f15f96",
    ): _AUTH_GLYCO_CTX,
    # Eval cards macrocycle
    (
        "eval-macrocycle-af2-cyclic-refold@1",
        "org.gx.eval-cards.macrocycle@1.0.0",
        "e245beea27c912aa796ad1172e96d8aff32689c1d65c69cf026fd4279365ad04",
        "0994cdd3752b11e9b759211c02f9996c2378e6b9bd2571cdb720f2cecd5e7a05",
    ): _DEFAULT_FROM_AF2_CRIT,
    (
        "eval-macrocycle-orthogonal-consensus@5",
        "org.gx.eval-cards.macrocycle@1.5.1",
        "950d0d6d46cdfcd28d35c276cede6a9da814662c6204e04b9fd72361cb61b9df",
        "f563374922ad3b9484ce249684d325cb8c858596e9625a4dffc383a4d80a35bb",
    ): _CONSENSUS_V2_PLUS,
    (
        "eval-macrocycle-orthogonal-consensus@4",
        "org.gx.eval-cards.macrocycle@1.5.0",
        "6d179c3f7fa11fdea1d3bbbbd34700a5c2dcf7f45b0253fd0d4006df2fcdb08d",
        "d57c951c8f6eb563b2555bba51549e0aec574110352450067243337eb68321b0",
    ): _CONSENSUS_V2_PLUS,
    (
        "eval-macrocycle-orthogonal-consensus@3",
        "org.gx.eval-cards.macrocycle@1.2.0",
        "d075f3488b9fbd30342bf7b44f04c3ec8bf7ad296a43a94bff7600b1c9621142",
        "2350321e279eb9c99f29f5a8146c8dfb803321f14109dd19525b7d23ec78a23a",
    ): _CONSENSUS_V2_PLUS,
    (
        "eval-macrocycle-orthogonal-consensus@2",
        "org.gx.eval-cards.macrocycle@1.1.0",
        "1c3cf7e11f33c4704d1727f2437921c2669a4af144f4eb7fbf7f18077678371f",
        "d68272566a4d4b4f5a3a56379120acd11de057a19b1cbcfa5a1f3206641fa1c2",
    ): _CONSENSUS_V2_PLUS,
    (
        "eval-macrocycle-orthogonal-consensus@1",
        "org.gx.eval-cards.macrocycle@1.0.0",
        "45347ce201f38199cc0500c5477e944ec30d7c570447295966e90a12968be4f1",
        "0994cdd3752b11e9b759211c02f9996c2378e6b9bd2571cdb720f2cecd5e7a05",
    ): _DEFAULT_FROM_SEC_TERT,
    # Boltz2 macrocycle cofold eval (workers accept 2/3/4 inputs; verified by test_discovery_family_routing:249)
    (
        "macrocycle-boltz2-cofold-eval@7",
        "org.gx.macrocycle-cofold-eval@1.3.2",
        "8c53d94ba892031c3262f9f370d19f24dcb6097d07f097436ad7e18c3000d3c1",
        "9c75dbae3712b4b7470de0121316cdea4656a6f439d93c5d36611e3736f9c8fa",
    ): _DEFAULT_FROM_TARGET_CRIT_PARENT,
    (
        "macrocycle-boltz2-cofold-eval@6",
        "org.gx.macrocycle-cofold-eval@1.3.1",
        "c0d50276678c7b28d6ae596d013161397d77557efea9caae4f63bbfaf38b7f3b",
        "863e3dcba1ff76b23c5757528969f283ce3f312cf94654fd869c844cfabf3b29",
    ): _DEFAULT_FROM_TARGET_CRIT_PARENT,
    (
        "macrocycle-boltz2-cofold-eval@5",
        "org.gx.macrocycle-cofold-eval@1.3.0",
        "a9fb723f93be1efdeff94892282feab0a3d55a14331f41575f92db3e55310d95",
        "536cdbe26389cd5f4364c27d13c7f172f4ec2362481c86fc6ee7295d22996085",
    ): _DEFAULT_FROM_TARGET_CRIT_PARENT,
    (
        "macrocycle-boltz2-cofold-eval@4",
        "org.gx.macrocycle-cofold-eval@1.2.1",
        "2b5d3fa801cb2677a8ce6d2be66f485e1a8e7ed879ea232cd712cb1a6137d4dc",
        "a7025dbe5a0ee6e1ee0faed09b3639f0b209d796f57906c49a51118347d0a0f0",
    ): _DEFAULT_FROM_TARGET_CRIT_PARENT,
    (
        "macrocycle-boltz2-cofold-eval@3",
        "org.gx.macrocycle-cofold-eval@1.2.0",
        "27690c9aa8f2b62b13ec84be9238b2f2c8ca5806a6f53e13d50ad06ea65cab03",
        "f542a0af1ee7c2c0b0e22bd809dd250522a0b722ec7161735b539a891cc353a5",
    ): _DEFAULT_FROM_TARGET_CRIT_PARENT,
    (
        "macrocycle-boltz2-cofold-eval@2",
        "org.gx.macrocycle-cofold-eval@1.1.0",
        "5046b9e9109239c6d7aa43ac0adc5fb9fa68307fec8aba92074044e9cc82885b",
        "9e1e30a1d83b4740d9a6439649a8dec4bf6517861166ec20b833abddb18ee7dd",
    ): _DEFAULT_FROM_TARGET_CRIT,
    # Macrocycle stage1 filter
    (
        "macrocycle-stage1-filter@8",
        "org.gx.macrocycle-stage1-filter@1.6.0",
        "76daed907a89814856068d96b1147dd6bab070a48faac3b18874afbfdfb3c9ad",
        "9fdc83f308eb5a0a2fedf7e58479aa1cae5c94a5ef7fadc514a25e6990e28907",
    ): _DEFAULT_FROM_TARGET_PARENT,
    (
        "macrocycle-stage1-filter@7",
        "org.gx.macrocycle-stage1-filter@1.5.0",
        "6798a600d8896ae332a2d434251f411edc79482311669cc2ca3ba4355ddc6123",
        "745c9a4c92befb011c6bc7c913de91b52705de7c9109c3d9bd97cba5b2ee4a03",
    ): _DEFAULT_FROM_TARGET_PARENT,
    (
        "macrocycle-stage1-filter@6",
        "org.gx.macrocycle-stage1-filter@1.4.0",
        "5f086735f3e533c1c144cc16ec54d3fb14a45012226ed722d08136f401f59979",
        "3b32c5c79d82c77965c60ac9b8bcdff1819eb2d52785d749c2f29596e25b55ba",
    ): _DEFAULT_FROM_TARGET_PARENT,
    (
        "macrocycle-stage1-filter@5",
        "org.gx.macrocycle-stage1-filter@1.3.0",
        "3273f4f26ea0490d0bd3ca516d6efbe5086b33d1e0577334f64f4f6de98230ad",
        "cf3f5a72314bb77cae7eb8ff9246ad112d42c54540fe4c27a4203b072d831e1b",
    ): _DEFAULT_FROM_TARGET_PARENT,
    (
        "macrocycle-stage1-filter@4",
        "org.gx.macrocycle-stage1-filter@1.2.1",
        "48b37605ebec84f9a2a4e7b1e5230935fe7895ce8f01d3ddc9c949f6bf27a5a7",
        "ddd7706ecb3d147a4a91fef948c5c0463e4cf051e544869ba12abc482dc5bbc6",
    ): _DEFAULT_FROM_TARGET_PARENT,
    (
        "macrocycle-stage1-filter@3",
        "org.gx.macrocycle-stage1-filter@1.2.0",
        "5bfe3780470007c3d09a567d93dd7d9276b34fc5336fe580ba9e70d9447a834c",
        "3973dff5146a1618e031af6542053adfb8b9a6fc6f9c0a13f415b56e2e9ecc31",
    ): _DEFAULT_FROM_TARGET_PARENT,
    # Protenix macrocycle cofold eval (workers accept 2+ inputs; optional trailing roles default from target_spec)
    (
        "protenix-20250630-macrocycle-cofold-eval@5",
        "org.gx.model-protenix@1.3.4",
        "19bf282d216fb5feafde36dd084fa64c56fa7a43e6c1aaf21570e8427d055115",
        "8e414502cecb164e806516b6aca2b2fce6c637ccb8f66181a2d9f23e77c4acda",
    ): _DEFAULT_FROM_TARGET_CRIT_MSA_PARENT,
    (
        "protenix-20250630-macrocycle-cofold-eval@4",
        "org.gx.model-protenix@1.3.3",
        "ae8d776c8922e2ff8dc563d69cb7ef9659bae1a868c0a062b4c5218fb38a47b5",
        "a568fe62390ac6db657f040c9735b08b341ed39dc6263ef5b3b64df329be7be2",
    ): _DEFAULT_FROM_TARGET_CRIT_MSA_PARENT,
    (
        "protenix-20250630-macrocycle-cofold-eval@3",
        "org.gx.model-protenix@1.3.2",
        "154777d4b216ca543bae38f7431ff0e69ef963e54aaeb0491853c5fae6484b40",
        "a0678adb65a1252cf55d1f5f73df9332e2b7365fa70119dca69d8c65d7ea3447",
    ): _DEFAULT_FROM_TARGET_CRIT_MSA_PARENT,
    (
        "protenix-20250630-macrocycle-cofold-eval@2",
        "org.gx.model-protenix@1.3.1",
        "9596cbf97de50f4c788156f6c2bfeeb716b51d51de385ef4757b55a5d50ad66d",
        "714330ff1ee6a040e724eeb81d35751673d86dec8f519b7af84df47a805c6133",
    ): _DEFAULT_FROM_TARGET_CRIT_MSA_PARENT,
    (
        "protenix-20250630-macrocycle-cofold-eval@1",
        "org.gx.model-protenix@1.3.0",
        "407167e5fb68a9a95332b43f5855e51e28966656a1c90fc627515bf70c56cf22",
        "ed5fb5ab65d0f3ecb7ce57eb378918704026cc44a7060dc6442a3fe432336c65",
    ): _DEFAULT_FROM_TARGET_CRIT_MSA,
    (
        "protenix-macrocycle-cofold-eval@1",
        "org.gx.model-protenix@1.1.0",
        "a97ff4b6bc2a738e926c56dabea03fc21ce8ea2482a8b2c73005876102915748",
        "6d0cdfeebfcdb222277bf5c351daafaa4a943c628b97f5d9f9b93b6484f2cd15",
    ): _DEFAULT_FROM_TARGET_CRIT_MSA,
    # Rosetta interface filter (@2 fills candidate_cohort under default params; @3/@4 require 3 inputs
    # under default scoring_role='derived_candidate' and reject target_spec substitution) & macrocycle bridge
    (
        "rosetta-interface-filter@2",
        "org.gx.biophys-filter@1.2.0",
        "bed892e1ddcfe9c4e909e5b902dabd9afd71f47f2c9b9ad760984163a812b154",
        "20954c387377bf6c15f75308f97720fe884ac40d5d351374fba87b87bb898b87",
    ): _DEFAULT_FROM_TARGET_COHORT,
    (
        "rosetta-macrocycle-bridge@1",
        "org.gx.macrocycle-rosetta-bridge@1.0.0",
        "3e1b5d2a70221d6afa7742aad880bd73618cf0885bbc5fb68d103fcbcc80b0d0",
        "e1b697d4427a42e5f52127f4a9612fae8f1e89053dddd398470505922481f549",
    ): _DEFAULT_FROM_TARGET_SEQ,
    # Builtin TL1A protein plugin (0.2.0 & 0.1.0-v6.1)
    (
        "tl1a-geometry@1",
        "org.gx.protein@0.2.0",
        "4f9392a97a6c17cac2225e3662fc8a17471986c4e98f552ac69602c7e333be81",
        "f0a8dac2f226aea8a69e19c39e9070f0ac2c16c76507b26f9bb92848369fa5bd",
    ): _AUTH_TL1A_GEOMETRY,
    (
        "tl1a-geometry@1",
        "org.gx.protein@0.1.0-v6.1",
        "4f9392a97a6c17cac2225e3662fc8a17471986c4e98f552ac69602c7e333be81",
        "ac5b5d5cf96e942bfc57dc8492aa56b77ad9ecee0716735a3e6338463630fce9",
    ): _AUTH_TL1A_GEOMETRY,
    (
        "tl1a-review@1",
        "org.gx.protein@0.2.0",
        "0c1af12404169b7f2759675cd17f0f7bd0ef78a1f616b091219844183ccf8e46",
        "f0a8dac2f226aea8a69e19c39e9070f0ac2c16c76507b26f9bb92848369fa5bd",
    ): _AUTH_TL1A_REVIEW,
    (
        "tl1a-review@1",
        "org.gx.protein@0.1.0-v6.1",
        "0c1af12404169b7f2759675cd17f0f7bd0ef78a1f616b091219844183ccf8e46",
        "ac5b5d5cf96e942bfc57dc8492aa56b77ad9ecee0716735a3e6338463630fce9",
    ): _AUTH_TL1A_REVIEW,
}


def slot_rules_for(
    capability_version: str,
    provider: str | None = None,
    portable_sha256: str | None = None,
    provider_sha256: str | None = None,
) -> Mapping[str, SlotDefaultRule]:
    """Return slot defaults ONLY for an exact verified (capability, provider, portable_sha256, provider_sha256) pin."""
    if not (capability_version and provider and portable_sha256 and provider_sha256):
        return {}
    return _PINNED_SEALED_RELEASES.get(
        (capability_version, provider, portable_sha256, provider_sha256), {}
    )


def slot_rules_for_method(
    capability_version: str,
    method_manifest: Mapping[str, object] | None = None,
    *,
    provider: str | None = None,
    portable_sha256: str | None = None,
    provider_sha256: str | None = None,
    has_declared_science_contract: bool = False,
    allow_compat_fallback: bool = True,
) -> Mapping[str, SlotDefaultRule]:
    """Resolve exact dual-digest sealed legacy rules, plus explicit legacy compatible_contract fallback outside gx_core."""
    pinned = slot_rules_for(
        capability_version,
        provider=provider,
        portable_sha256=portable_sha256,
        provider_sha256=provider_sha256,
    )
    if pinned or not allow_compat_fallback or has_declared_science_contract or not isinstance(method_manifest, Mapping):
        return pinned
    from adapters.scientific import method_contracts
    from gx_core.capabilities import manifest as manifest_mod

    ordered = set(manifest_mod.ordered_input_roles(method_manifest))
    compat = method_contracts.compatible_contract(capability_version)
    if isinstance(compat, Mapping):
        gap = compat.get("criteria_role")
        source = compat.get("target_role")
        if (
            isinstance(gap, str)
            and gap in ordered
            and isinstance(source, str)
            and source in ordered
            and gap != source
        ):
            return {gap: SlotDefaultRule(default_from=source)}
    return {}
