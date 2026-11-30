# Q72LF2 trehalose hydrolysis at 70 °C

The research question is whether the HB27 enzyme can retain trehalose-hydrolysing activity after a 30-minute hold at 70 °C and pH 7.0. The parent is TTC0107 from *Thermus thermophilus* HB27, a GH13 α-glucosidase with experimentally observed hydrolysis of α,α-trehalose. Trehalose synthase (TreS) catalyses a different reaction. [HB27 primary study](https://doi.org/10.1128/JB.01794-07) · [Parent sequence](https://rest.uniprot.org/uniprotkb/Q72LF2.fasta)

## Structure and sequence

The structural input is the public AlphaFold DB v6 **predicted monomer** AF-Q72LF2-F1. Chain A residues 1–528 match the reference at all 528 positions and have coordinates for N, Cα, C and O. Cα pLDDT ranges from 72.94 upward and the reported global mean is 96.81. These values describe confidence in the backbone model. The host's SIFTS 20261030 chain and observed-segment maps contained zero rows for Q72LF2. PDBe's accession mapping and an RCSB experimental-only exact sequence search also yielded zero matches. [Model metadata](https://alphafold.ebi.ac.uk/api/prediction/Q72LF2) · [Original model coordinates](https://alphafold.ebi.ac.uk/files/AF-Q72LF2-F1-model_v6.pdb)

| Material | SHA-256 |
| --- | --- |
| UniProt Q72LF2 sequence, unwrapped amino acids | `9c2ac69a59b442aa7fadbc340445697847c19d95dd3caad6033ab3d0e78c0f5c` |
| AlphaFold DB v6 PDB, original bytes | `5a011f40df3d397f81fb776902345b0b4e687d27a543596029bb6950d5c90238` |
| TC11 AKA95141.1 sequence, unwrapped amino acids | `5162bc3b53fad0d047d519472bc3b0a1a6d48db9e5c153a1e7c9304f055d7c17` |

## Prospective panel

Zhou and colleagues characterised a GH13 α-glucosidase from *T. thermophilus* TC11 and observed trehalose hydrolysis. The protein sequence submitted with that study, GenBank AKA95141.1, matches UniProt A0A0E3N392 exactly. A global pairwise alignment to HB27 Q72LF2 mapped 528 residues on each side in one gapless block, with 512 identities (96.97%) and 16 substitutions. The alignment used match +2, mismatch −1, gap opening −10 and extension −1. [TC11 primary study](https://doi.org/10.1186/s12896-015-0197-x) · [Submitted protein](https://www.ncbi.nlm.nih.gov/protein/AKA95141.1) · [TC11 UniProt record](https://www.uniprot.org/uniprotkb/A0A0E3N392/entry)

Before scoring, the panel selected the **first three substitutions in N-to-C sequence order**. Observing each allele in the natural TC11 background supplies its provenance. The model question concerns the effect of introducing each singly into HB27.

| HB27 position | HB27 residue | TC11 residue | Requested single |
| --- | --- | --- | --- |
| 25 | G | A | G25A |
| 27 | L | V | L27V |
| 45 | L | I | L45I |

## Available experimental endpoints

The earlier GX Goal `gxr_01m8n6djfctdbrz8j5` found HB27 wild-type trehalose turnover at 70 °C and pH 7.0. The publication also characterised a construct carrying an eight-residue peptide swap. These initial-rate measurements followed glucose release for up to six minutes. Physical sequence identity of the assayed constructs remained unverified. Neither the archive nor the TC11 study supplies a matched HB27 wild-type/single-mutant result for these three variants and the specified 30-minute hold. The measurements attachment therefore has zero cohorts. Model scores may prioritise measurements. Target-condition retained catalysis and same-parent predictive accuracy remain open. [Earlier GX decision](../../enzyme_thermal/trehalose-control/DECISION.md) · [Execution receipt](../../enzyme_thermal/trehalose-control/receipt.json)
