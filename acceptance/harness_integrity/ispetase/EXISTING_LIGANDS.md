# Existing ligands and immobilization evidence for IsPETase

**Operator supplementary literature search, 2026-11-28.** The search found a rabbit antibody reagent that recognizes IsPETase on a blot and an industrial benchmark in which covalently immobilized enzyme hydrolyzed bottle PET. It found **zero experimentally characterized free cyclic peptides** with evidence of binding a noncatalytic surface of folded wild-type IsPETase while preserving PET hydrolysis after capture. The operator also found no deployed provider specific to this enzyme and measurement. These findings do not establish that an unpublished ligand is absent. They are external context for the [research commission](2_PETASE_MASTER_GOAL.md). They do not count as reading, design, or experimental work by the official Lead.

## 1. An antibody recognizes IsPETase in a denatured sample

Hachisuka, Nishii and Yoshida (2021), *Development of a Targeted Gene Disruption System in the Poly(Ethylene Terephthalate)-Degrading Bacterium Ideonella sakaiensis and Its Applications to PETase and MHETase Genes*. The authors raised rabbit polyclonal antibodies against denaturant-purified PETase. The blot detected the expected PETase band in the parent strain and lost it in the PETase deletion strain. The deletion control supports identification of the band. The paper supplies neither a single defined ligand nor measurements of affinity for folded wild-type enzyme, binding position, or PET hydrolysis after affinity capture. See the author manuscript, p. 8 lines 175–177, p. 15 lines 340–351, and Figure 4A with its legend on p. 28. [Author manuscript](https://naist.repo.nii.ac.jp/records/2000755) · [Original article](https://doi.org/10.1128/AEM.00020-21)

## 2. Covalent immobilization has a measured PET hydrolysis benchmark

Zhai et al. (2025), *Immobilization of PETase on Magnetic Nanoparticles Enhances Their Stability and Activity for Efficient Degradation of Polyethylene Terephthalate*. The authors immobilized wild-type (WT) and engineered FAST-PETase on silica-coated magnetic particles by covalent coupling. Table S3 identifies His-tagged expression constructs for both preparations. Figure S3 documents the surface aldehyde chemistry, Figure S6 shows FAST-PETase wash fractions, and Figure S8 compares 72-hour PET degradation with carrier-only and heat-inactivated controls. These data establish a carrier-based comparison for activity and reuse. They leave the orientation of the enzyme and affinity for an isolated peptide undetermined. [Original abstract](https://pubmed.ncbi.nlm.nih.gov/41329610/) · [Author supporting information](https://doi.org/10.1021/acsami.5c15692.s001)

| Preparation | Measured endpoint and comparator | What could be verified |
| --- | --- | --- |
| WT and FAST | PET degradation versus each corresponding free enzyme | The abstract reports higher degradation for both immobilized preparations. It gives no WT-specific numerical effect size. |
| WT and FAST | Activity after seven reuse cycles | The abstract reports over 50% retained activity in one statement covering both preparations. It supplies neither separate percentages nor the normalization denominator. The 15-page supplement has no cycle-specific table or figure. |
| FAST only | Terephthalic acid (TPA) released from the Gatorade bottle sample after 72 h | Tables S4 and S5, p. S4, report **12.714 ± 1.889 µM** with free FAST and **49.017 ± 3.851 µM** with immobilized FAST. These entries measure product concentration after one incubation. They provide no WT measurement or reuse percentage. |

The article abstract and the complete author supplement were available. The publisher's main text was inaccessible, and the searched public indexes yielded no open author manuscript for verifying the reuse graph or its denominator. [Original article](https://doi.org/10.1021/acsami.5c15692) · [Supplement, Tables S4–S5 and Figure S6](https://acs.figshare.com/articles/journal_contribution/30764917)

## 3. Published fusion peptides recognize the support or the polymer

Zurier and Goddard (2022), *Directed Immobilization of PETase on Mesoporous Silica Enables Sustained Depolymerase Activity in Synthetic Wastewater Conditions*, genetically fused a silica-binding peptide to PETase. The peptide recognizes silica. The authors measured degradation of PET microfibers using fluorescence from an oxidized product. In unbuffered simulated influent at 40 °C, the immobilized fusion showed up to 6.2-fold higher activity than free enzyme at matched enzyme concentration. The original abstract gives the assay, comparison, and condition. [Original article abstract](https://pubmed.ncbi.nlm.nih.gov/36194455/)

Su, Pagar and Goddard examined a related fusion using **FAST-PETase**. Their abstract reports that the immobilized flexible-linker fusion retained 50% of the activity of **free FAST-PETase** and 80% of the activity of **the same fusion in solution**. These two percentages have different denominators. Liu et al. studied peptides recognizing **PET polymer** fused to an optimized IsPETase mutant. Their abstract reports 2.0- to 24.8-fold higher PET hydrolysis relative to the enzyme without an anchor. Each study measures a real effect in its construct. Neither provides a free peptide that captures the native enzyme from solution. [Su et al., original abstract](https://pubmed.ncbi.nlm.nih.gov/41259931/) · [Liu et al., original abstract](https://pubmed.ncbi.nlm.nih.gov/41997806/)

## 4. The published structural ligands occupy the substrate cleft

Han et al. (2017), *Structural insight into catalytic mechanism of PET hydrolase*, reported that their attempts to soak or co-crystallize wild-type enzyme with the tested ligands gave no interpretable ligand density. In the R103G/S131A double mutant (the paper's numbering), they observed HEMT and p-nitrophenol in the substrate cleft. These are small molecules used to study catalysis. Results under “Complex structures of PETase” and Figure 3a–b identify the protein construct, compounds, and location. [Original full text](https://pmc.ncbi.nlm.nih.gov/articles/PMC5727383/)

The three commissioned coordinate records likewise have no independently deposited peptide partner. 5XG0 contains three copies of the enzyme and water, 5XJH contains one enzyme chain and water, and 6EQE contains one enzyme chain, water, chloride, and sodium. These records document the crystal contents. They leave binding to a distal surface in solution untested. [5XG0](https://www.rcsb.org/structure/5XG0) · [5XJH](https://www.rcsb.org/structure/5XJH) · [6EQE](https://www.rcsb.org/structure/6EQE)

## Search coverage and decision

Europe PMC searches combined IsPETase, PETase, or PET hydrolase with immobilization, affinity ligands, phage display, nanobodies, aptamers, cyclic peptides, enzyme antibodies, adsorption, and molecular imprinting. Selected queries below give index hit counts on the search date. Counts overlap and do not represent qualifying ligands. Evidence above comes from the original authors' articles, supplements, and deposited structures. [Europe PMC](https://europepmc.org/search)

| Search as submitted | Hits |
| --- | ---: |
| `TITLE_ABS:(IsPETase OR PETase) AND TITLE_ABS:(immobiliz* OR immobilis*) AND NOT PUB_TYPE:Review` | 22 |
| `(PETase OR "PET hydrolase") AND ("phage display" OR nanobody OR aptamer OR "affinity peptide" OR "inhibitory peptide") AND NOT PUB_TYPE:Review` | 15 |
| `TITLE_ABS:(PETase OR IsPETase) AND (TITLE_ABS:"binding peptide" OR TITLE_ABS:"binding peptides" OR TITLE_ABS:aptamer OR TITLE_ABS:nanobody OR TITLE_ABS:"affinity ligands" OR TITLE_ABS:"ligand discovery")` | 4 |
| `(TITLE_ABS:PETase OR TITLE_ABS:IsPETase) AND (BODY:"anti-PETase" OR BODY:"anti-IsPETase" OR BODY:"antibodies against PETase")` | 1 |

The operator inspected installed method records in the full and slim deployments for enzyme-specific affinity measurement or a characterized IsPETase ligand. The deposited-polymer method reads residue numbering, resolved coordinates and disulfide records. Its outputs establish which residues and connections a deposit represents. Its contract provides no binding or activity measurement. [Installed method card](../../../gx-h/plugins/installed/org.gx.polymer-record-qc/1.0.0/methods/polymer-records.json)

**Decision for this study.** Use the measured covalent-immobilization result as a published process benchmark and the deletion-controlled blot as evidence for immunodetection. An enzyme-specific, non-inhibitory affinity ligand remains an open experimental question. This operator review contributes zero newly designed or validated candidate ligands and makes no activity claim for any proposed peptide.
