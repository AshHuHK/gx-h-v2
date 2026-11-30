# S288C Nth1 on α,α-trehalose

The design parent is the 751-residue neutral trehalase Nth1 from *Saccharomyces cerevisiae* S288C, UniProt P32356, taxon 559292. Its canonical sequence has SHA-256 `2a7c15974d2c490d8e7f2b6c8f03c389a6ab330535f65de5fd1c85336b4a3c9b` (uppercase amino acids only). UniProt cites experiments for α,α-trehalose + H₂O → α-D-glucose + β-D-glucose, EC 3.2.1.28. Rhea master 32675 identifies the reaction and 32676 selects hydrolysis. The activity models receive stereospecified α,α-trehalose, ChEBI 16551. The earlier two-model S288C screen prioritized this accession. The target here is catalysis at 60 °C, pH 7, through minute 30. The cited evidence establishes the parent reaction. Activity under the complete target conditions remains unmeasured for the proposed variants. [UniProt](https://www.uniprot.org/uniprotkb/P32356/entry) · [Rhea](https://www.rhea-db.org/rhea/32676) · [ChEBI](https://www.ebi.ac.uk/chebi/searchId.do?chebiId=CHEBI:16551) · [GX mining decision](../enzyme_mining/live/DECISION.md)

For a measured WT reference, UniProt records kcat of 71 s⁻¹ and Km of 8.0 mM on trehalose with Bmh1 at 30 °C and pH 7.5. With 5 mM calcium alone the corresponding values were 6.2 s⁻¹ and 6.0 mM. With both Bmh1 and calcium they were 42 s⁻¹ and 3.6 mM. Turnover at minute 30 under the 60 °C, pH 7 target remains unknown. [Primary study](https://doi.org/10.1042/BJ20111615) · [Curated kinetic records](https://www.uniprot.org/uniprotkb/P32356/entry#function)

## Structural references

| Source | Chain and coverage in canonical numbering | Use |
|---|---|---|
| AlphaFold DB model v6, P32356-F1 | A, 1–751. All 751 residues match the canonical sequence and have N, Cα, C and O. Mean Cα pLDDT is 90.02. | Full-length monomer backbone for model input. [AFDB](https://alphafold.ebi.ac.uk/entry/P32356) |
| 5M4A, 2.90 Å | A, 548 complete canonical backbones across 180–612, 621–684 and 701–751 | Trehalose-binding reference. The two α-D-glucose units occupy chain B residues 1 and 2 with the inter-residue C1–O1 link. [PDB 5M4A](https://www.rcsb.org/structure/5M4A) |
| 5N6N, 2.29 Å | C, 695 complete unmodified canonical backbones across 27–37, 54–59, 61–82, 84–353, 355–436 and 448–751 | Bound Bmh1 occupies chains A and B. Ca²⁺ and phosphorylated Ser60 and Ser83 are visible in chain C. The linked GLC–FRU molecules in this structure are sucrose. [PDB 5N6N](https://www.rcsb.org/structure/5N6N) |

PKA phosphorylation, 14-3-3 binding and calcium regulate yeast Nth1 activity. UniProt annotates D478 and E674 as catalytic, positions 302, 309–310, 346, 355–357, 424, 473 and 476 for substrate binding, and 114, 116, 118, 120 and 125 for calcium coordination. The monomer-based predictors omit these regulatory states. A prediction for the WT amino-acid sequence alone therefore leaves the activation state unresolved. [Activation experiments](https://pubmed.ncbi.nlm.nih.gov/22320399/) · [Complex structure and mutagenesis](https://pubmed.ncbi.nlm.nih.gov/29087344/) · [UniProt features](https://www.uniprot.org/uniprotkb/P32356/entry#function)

From the release root, `python acceptance/science_plugins/enzyme_stability/restore_assets.py --include-nth1` verifies or restores the three coordinate files under `gx-h/var/science-assets/glycosidase-stability/assay-sources`. The registered AFDB input has SHA-256 `cb55430378a4ec529d2006965cd53e8afea6f3b4242abfeacb341290ce31fb00`. The stability adapter's normalized 751-residue backbone has SHA-256 `e1ee227128f48dab70c4493b21913b08459b88b9ed822d161fd23a450e8aba7c`. [Pinned files and checksums](../enzyme_stability/restore_assets.py)

## Training overlap for WT

Checked every row of seven published tables against the complete P32356 sequence and accession. All seven had zero exact WT matches. The counts below are data rows, with file hashes verified against the linked source audits. This check leaves designed variants, homologous sequences, study reuse and pretraining exposure unaudited.

| Model | Released tables and row counts |
|---|---|
| CataPro | Km 42,018, kcat 27,658, kcat/Km 25,831. [Dataset hashes](../enzyme_activity/catapro_training_overlap.md) |
| CatPred | Production kcat 23,151 and Km 41,174. [Capsule, filenames and hashes](../enzyme_activity/catpred_training_overlap.json) |
| DLTKcat | Training 19,479 and test 2,164. [Split hashes](../enzyme_activity/condition_models.md) |
