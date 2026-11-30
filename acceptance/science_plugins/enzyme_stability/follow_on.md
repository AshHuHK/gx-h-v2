# Same-parent evidence for combination models

## P26208 β-glucosidase

The AtBgl1A study supplies a small retrospective test of how well single substitutions predict combinations. Table 2 reports a matched wild type (WT), six singles, three doubles and one triple. All four combinations use the three singles selected for their increased melting temperature. Table 4 reports WT, these three singles and the same four combinations on each of three substrates. The two fits in Table 2 use the same CD curves. This comparison uses only the CalFitter column. [Primary study, Tables 2 and 4](https://doi.org/10.1021/acsomega.5c02381)

The table below holds all combination measurements out of the calculation. For melting temperature, the prediction is the WT value plus the sum of the component singles' measured changes. For laminaribiose catalytic efficiency, the prediction is the WT value times the product of the singles' measured WT fractions. This assumes additivity on the log activity scale. WT values were 71.56 °C and 278 × 10³ M⁻¹ s⁻¹. Table 2 used CD at pH 7.0. Table 4 measured catalysis at 60 °C and pH 5.5 over five minutes.

| Published combination | Predicted Tm (°C) | Measured Tm (°C) | Predicted efficiency (10³ M⁻¹ s⁻¹) | Measured efficiency (10³ M⁻¹ s⁻¹) |
|---|---:|---:|---:|---:|
| A17S/S39T | 76.09 | 77.97 | 71.53 | 184 |
| A17S/T105V | 75.25 | 78.14 | 53.54 | 271 |
| S39T/T105V | 73.18 | 73.93 | 71.53 | 264 |
| A17S/S39T/T105V | 76.48 | 79.69 | 31.39 | 248 |

On these four genotypes the additive Tm mean absolute error (MAE) was 2.18 °C, compared with 5.87 °C for predicting WT throughout. The rank correlation was 0.80. For catalytic efficiency, log₁₀ MAE was 0.645 with the singles-based prediction and 0.066 with WT. The measured triple had the highest Tm and about 89% of WT laminaribiose efficiency. Figure 2C measures inactivation after 70 °C exposure by assaying pNP-Glc at each enzyme's optimum. Figure 3 reports glucose from pretreated polysaccharides after 48 h with other hydrolases. Those process data cover WT, one single and four combinations. Each endpoint needs its own substrate, duration, readout and denominator. [Primary methods and figures](https://pmc.ncbi.nlm.nih.gov/articles/PMC12223823/)

WT and the three singles provide four observations for an intercept and three substitution effects. Fitting the three additional pair interactions to the three measured doubles leaves just one triple for checking higher-order prediction. The remaining three singles have no corresponding combinations. All four test combinations share selected sites and a common study. The public results were already known during this retrospective. This panel supports checking arithmetic, endpoint handling and descriptive performance. Accepting a learned combination ranker for deployment requires independently scored, sufficiently varied combinations on the intended parent and endpoint, compared with WT and singles-based predictions.

## Trehalase and future supervised integration

Q72LF2 currently has one WT–altered construct comparison with 70 °C trehalose turnover measured over up to six minutes. The accepted archive contains zero matched measurements of the target activity after 30 min at 70 °C and pH 7.0. A second database repeats the original observations. The physical construct sequences still require confirmation. The Q72LF2 single substitutions traced to the TC11 homolog have zero matched activity records at this endpoint. The registered AlphaFold DB v6 structure covers the 528-residue reference, which allows prospective single-substitution scoring. Its coordinate coverage cannot supply activity labels. P26208 is a different parent with different substrate specificity. [GX trehalase decision](../enzyme_thermal/trehalose-control/DECISION.md)

Pro-PRIME publishes a pretrained checkpoint and a supervised regression script accepting `mutated_seq` and a numerical `score` in separate training, validation and test sets. For a later GX evaluation, bind that score to an assay-defined target, assign all measurements of a genotype to the same split, reserve independent combinations and check overlap with earlier model training. DECM's published transaminase study supplies an analogous two-round experiment with activity and stability endpoints. The publisher supplement contains AcTA-specific figures and tables. Neither study supplies target labels for Q72LF2. [Pro-PRIME regression](https://github.com/ai4protein/Pro-Prime/blob/main/script/supervised_finetune.py) · [Pro-PRIME checkpoint](https://huggingface.co/AI4Protein/Prime_690M) · [DECM primary supplement](https://doi.org/10.1021/acs.jafc.6c04485.s001)
