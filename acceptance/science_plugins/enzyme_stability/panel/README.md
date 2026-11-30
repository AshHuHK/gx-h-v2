# AtBgl1A single-substitution comparison

Both model Jobs take `panel.json` and the original chain-A structure from PDB 9UPT. Only the comparison Job takes `measurements.json`. The panel includes every single substitution with a melting-temperature measurement in Table 2 of Pitchayatanakorn et al. (2025). Use the reported CalFitter fits throughout. The R fits in the same table reuse the same CD curves. Three double mutants and one triple mutant belong to a separate combination experiment. [Original article, Table 2](https://pmc.ncbi.nlm.nih.gov/articles/PMC12223823/#tbl2)

The authors selected substitutions using structural, evolutionary and prior experimental information. Sampling for detailed kinetics and process yield depended on earlier results. These data support a retrospective comparison on one β-glucosidase. Model-training overlap is unknown. Zhang et al. used the same 9UPT structure in their subsequent SA-MPNN study. Their design scores and unfolding curves are separate from the measured labels used here. [SA-MPNN score supplement](https://doi.org/10.1021/acs.jcim.6c01644.s002) · [SA-MPNN experimental supplement](https://doi.org/10.1021/acs.jcim.6c01644.s003)

## Coordinate mapping

AtBgl1A is the GH1 β-glucosidase P26208 from *Acetivibrio thermocellus* ATCC 27405. The 448-residue UniProt sequence hashes to `211afd2fc823534049b9a74f06ee2fcd1c2238d520f5e801d11f5e865dd2bca7` (uppercase letters without whitespace). PDB DBREF maps author residues 1–448 to the same UniProt positions. The expression tag and Met1 lack coordinates. Chain A has backbone coordinates at positions 2–448, including the four backbone atoms at all six panel sites. For a zero-based array of observed backbone residues, position 17 maps to index 15. The model adapter verifies the complete provided structure and its mapping. [UniProt P26208](https://www.uniprot.org/uniprotkb/P26208/entry) · [RCSB 9UPT](https://www.rcsb.org/structure/9UPT)

## Matched measurements

| Endpoint | Single mutants paired to WT | What the source measured |
| --- | ---: | --- |
| Melting temperature, °C | 6 | CD at 222 nm, 20–95 °C, 1 °C/min at pH 7.0. Same WT of 71.56 °C for all six. [Table 2](https://pmc.ncbi.nlm.nih.gov/articles/PMC12223823/#tbl2) |
| Laminaribiose catalytic efficiency, 10³ M⁻¹ s⁻¹ | 3 | Initial-rate assay at 60 °C, pH 5.5, for 5 min. Two mutant efficiency values tie at the paper's precision. [Table 4](https://pmc.ncbi.nlm.nih.gov/articles/PMC12223823/#tbl4) |
| Enzyme activity half-life after preincubation at 70 °C, min | 3 | Residual pNP-Glc activity was read at each enzyme's optimal temperature. [Figure 2C](https://pmc.ncbi.nlm.nih.gov/articles/PMC12223823/#fig2) |
| Cellulose process glucose yield at 70 °C, mM | 1 | Glucose in a pretreated cellulose mixture after 48 h with the companion cellulase present. WT 2.58 and A17S 4.50. [Figure 3A](https://pmc.ncbi.nlm.nih.gov/articles/PMC12223823/#fig3) |
| Laminaran process glucose yield at 70 °C, mM | 1 | Glucose in a pretreated laminaran mixture after 48 h with the companion endoglucanase present. WT 0.13 and A17S 0.26. [Figure 3B](https://pmc.ncbi.nlm.nih.gov/articles/PMC12223823/#fig3) |

Each delta is the published mutant value minus the matched WT value. Unmeasured mutant values are null. The two 48-hour endpoints each describe a single WT–mutant comparison. The terminal product concentration integrates the course of the reaction. A time-resolved measurement is needed to estimate residual catalytic rate at 48 h.

## Reproducible source files

Original source files for this run reside in `gx-h/var/science-assets/glycosidase-stability/assay-sources/`. A fresh installation needs only `9UPT.pdb` there to score the panel. Download the original PDB bytes through the configured proxy and verify the digest below. The remaining files support review of the reference and measurements.

| File | SHA-256 of downloaded bytes | Source |
| --- | --- | --- |
| 9UPT.pdb | `53e66c8a3728a9a0a0d5d78cdedc8abd00ae3f09fbd88817953ec665f907961b` | [RCSB coordinate file](https://files.rcsb.org/download/9UPT.pdb) |
| P26208.fasta | `700df605e241d48ce1e7e96f61696e33b6959b041fa934a9d368a67671ce0854` | [UniProt FASTA](https://rest.uniprot.org/uniprotkb/P26208.fasta) |
| 9UPT-entity1.json | `c6731211d8edc343482c943c5a13b9cca11dcc27633620a0ae883e1bdefa17b5` | [RCSB entity mapping](https://data.rcsb.org/rest/v1/core/polymer_entity/9UPT/1) |
| PMC12223823.xml | `ecfda5ce26f92407e0c0531258d49eb303025c3af5e60e1a42729a5f77dd3f69` | [Tables and methods](https://www.ebi.ac.uk/europepmc/webservices/rest/PMC12223823/fullTextXML) |
| ao5c02381_0002.jpg | `03c53fab643769ebf6ae7226772bd89be4bfe0979ade7946f5b4d200ee80f9d7` | [Published Figure 2](https://pmc-oa-opendata.s3.amazonaws.com/PMC12223823.1/ao5c02381_0002.jpg) |
| ao5c02381_0003.jpg | `560f74369384781c54cc93e306fdc54d4025c1b3da68f281bd7c9db0dff62d21` | [Published Figure 3](https://pmc-oa-opendata.s3.amazonaws.com/PMC12223823.1/ao5c02381_0003.jpg) |
