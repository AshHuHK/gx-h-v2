# AtBgl1A turnover on laminaribiose

The frozen P26208 panel contains all six published single substitutions with CD melting temperatures. The authors also measured substrate-specific kinetics for the three singles selected for increased melting temperature. The activity measurements for these three are associated with the same parent, substrate, assay conditions and study. The other three have missing kinetic labels. The models score all six. Selection on measured thermostability and the small common subset limit inference about new variants. [Original panel](../../enzyme_stability/panel/panel.json) · [Pitchayatanakorn et al., Table 4 and methods](https://pmc.ncbi.nlm.nih.gov/articles/PMC12223823/#tbl4)

Laminaribiose is a β-(1→3)-linked diglucoside. The registered SMILES is the ChEBI default structure for CHEBI:18411, also named laminarabiose, with an unspecified reducing-end anomer. The linkage and the other assigned stereocentres are preserved. The paper does not specify a single reducing-end anomer. The curated structure has InChIKey `QIGJYVCQYDKYDW-LCOYTZNXSA-N`. [ChEBI compound record](https://www.ebi.ac.uk/chebi/backend/api/public/compound/18411/)

Table 4 reports the results below. The efficiency column in the publication is scaled by 10³ M⁻¹ s⁻¹, numerically equal to mM⁻¹ s⁻¹. The paired file includes each published ± value in the corresponding unit. Raw individual replicate readings were unavailable in Table 4. [Machine-readable original article](https://www.ebi.ac.uk/europepmc/webservices/rest/PMC12223823/fullTextXML) · [Paired data](measurements.json)

| Construct | Km (mM) | kcat (s⁻¹) | kcat/Km (mM⁻¹ s⁻¹) |
|---|---:|---:|---:|
| WT | 0.55 ± 0.06 | 152 ± 2 | 278 ± 30 |
| A17S | 1.20 ± 0.10 | 147 ± 3 | 122 ± 10 |
| S39T | 0.68 ± 0.08 | 111 ± 2 | 163 ± 18 |
| T105V | 0.76 ± 0.10 | 93.3 ± 2.2 | 122 ± 16 |

The reaction ran for five minutes at 60 °C in 0.1 M McIlvaine buffer at pH 5.5. The authors then stopped the reaction and quantified liberated glucose. The five-minute field in the assay identifies the incubation used to estimate initial-rate kinetics. A measured catalytic rate specifically at its final minute would require time-resolved readings. The published efficiency values tie for A17S and T105V at the printed precision. Assay uncertainty matters when judging small differences such as the WT versus A17S turnover numbers. [Assay conditions](assay.json) · [Primary methods](https://doi.org/10.1021/acsomega.5c02381)
