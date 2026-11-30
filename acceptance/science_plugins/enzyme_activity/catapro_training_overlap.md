# CataPro training overlap for the two GX glycosidases

The Q72LF2 wild-type trehalose assay occurs in the authors' released kinetics tables. Treat that WT datum as training overlap. The P26208 panel had zero exact accession or protein-sequence matches in all three tables. Its comparison remains retrospective. Homologous proteins, related publications and pretraining exposure remain possible. [CataPro dataset release at cc89b2c](https://github.com/zchwang/CataPro/tree/cc89b2c81768665cf6fd76dfda607ce88691f601/datasets)

## Exact-match audit

We compared every row's `UniProtID` and complete `Sequence` to the two registered parent accessions and to the eleven sequences supplied to CataPro (two wild types, six single substitutions of P26208 and three of Q72LF2). We used unmodified reference sequences and substituted exactly the position in each registered panel. Reading the CSV header and every following record produced these counts. The Q72LF2 WT matches in each file are the same three named substrates, α,α-trehalose, isomaltose and maltose. All nine GX mutant sequences had zero exact hits.

| Author CSV | Data rows | P26208 matches | Q72LF2 matches | SHA-256 |
|---|---:|---:|---:|---|
| Km-data_0.4simi-10fold.csv | 42,018 | 0 | 3 WT | `32ebd89c3f07c9ea492151cd3d64159defc0865b32283694ae137baee2ccd91e` |
| kcat-data_0.4simi-10fold.csv | 27,658 | 0 | 3 WT | `4410d997110322b69524dedc9d236c20c448cf15657ab9d3888592c9ebfa97a5` |
| kcat-over-Km-data_0.4simi-10fold.csv | 25,831 | 0 | 3 WT | `0ad3261a3745ce8ac009a532652ef3bbb6b5816049310d26cf8bd5f3ddc81c52` |

The authors' rows `Km_28154`, `kcat_19352` and `id_18005` name α,α-trehalose and give WT kcat 343 s⁻¹ and/or Km 0.0049 M. The reported kcat matches the archive's accession-linked WT measurement. The Stereochemistry section of the InChIKey differs because the authors used stereochemically unspecified SMILES (`HDTRYLNUVZCQOY-UHFFFAOYSA-N`) while GX scores the stereochemically specified ChEBI compound (`HDTRYLNUVZCQOY-LIZSDCNHSA-N`). Both keys have identical connectivity. Checking the sequence, substrate name and kinetic values alongside the isomeric representation identifies the overlap. The training records provide no paired label for the three variants at the target duration. [ChEBI α,α-trehalose](https://www.ebi.ac.uk/chebi/searchId.do?chebiId=CHEBI:16551) · [Earlier GX assay evidence](../enzyme_thermal/trehalose-control/DECISION.md)
