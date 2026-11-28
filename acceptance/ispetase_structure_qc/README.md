# Deposited polypeptide records

Three experimental IsPETase entries use different numbering schemes. In model 1 of 5XG0, the observed atom-site author number is the label number minus 7. In 5XJH it is the label number plus 12. The two numbers agree in 6EQE. Across the 81 unobserved chain positions the sequence scheme retains an unknown author number even when it supplies a numeric PDB sequence number. The crosswalk therefore applies only to the resolved positions identified below. [Named outputs, input hashes and numerical row references](cpu-jobs.json) · [Chain-level crosswalk and connection endpoints](observed-numbering.json)

| Entry and label chains | Declared | Observed | Observed label sequence numbers | Positions with named alternates | Recorded disulfides |
|---|---:|---:|---|---:|---:|
| 5XG0 A, B, C | 804 | 793 | A 6–268, B 7–268, C 1–268 | 0 | 6 |
| 5XJH A | 300 | 263 | 18–280 | 0 | 2 |
| 6EQE A | 298 | 265 | 29–293 | 25 | 2 |

5XG0 contains two deposited disulfides in each of its three asymmetric-unit chains. Their author-number pairs are 174–210 and 244–260. In both 5XJH and 6EQE the author-number pairs are 203–239 and 273–289. The reported sulfur atom is coordinate-resolved at all 20 endpoints. In 6EQE, 21 positions have alternatives A/B and four have A/B/C. Alternative identifiers describe deposited coordinates and provide no direct measure of motion or enzyme activity. The deposited and modeled counts match the separately retrieved RCSB metadata in all three entries. [5XG0 entry](https://www.rcsb.org/structure/5XG0) · [5XJH entry](https://www.rcsb.org/structure/5XJH) · [6EQE entry](https://www.rcsb.org/structure/6EQE)

## Method and scope

The `deposited-backbone-qc@1` reader already inspects a single label chain. Its archived implementation rejects named alternate sites on the 1CLL control and supplies no crosswalk on 1UBQ. The existing `archival-peptide-coverage@1` method records alternate coordinates for one short chain and accepts 2–64 polymer positions. `deposited-polymer-record-qc@1` reuses their strict zipped mmCIF columns and positive-occupancy heavy-atom definition. It joins every deposited polypeptide chain to its entity sequence and sequence scheme. Each observed position retains its atom-site author identifiers separately from the scheme's author and PDB numbers and insertion codes. All positive-occupancy named alternates contribute to presence once per chain/position. The output also retains deposited disulfide row identifiers, endpoint labels, symmetry, alternate identifiers and the model-1 atom observations. [Previous method measurement](previous-method.json) · [New reader](../../gx-h/plugins/installed/org.gx.polymer-record-qc/1.0.0/job-scripts/records.py)

The local reader uses the Biopython 1.88 `Bio.PDB.MMCIF2Dict` implementation. The installed parser file had SHA-256 `0b418606f5fea90a4841f54b9415ebd7351677f0a670c55e9c4ec4aaf72a3d8a`. The two GX method sources at `333c75b` had SHA-256 `e71474d65591c4b50cda7d1092d3305da0ed8be5fdd6ae273ae410854dbabbc7` (backbone) and `8f8c2516c95038bcdb1ffe5ddd39380abbb2cc6185ff0326ba489374c0c31d12` (short peptide). The input must be one experimental mmCIF file with the polymer sequence, chain numbering scheme and model-1 atom-site columns. Duplicate or microheterogeneous entity positions are unsupported. The method counts declared disulfide rows and preserves symmetry. A missing link annotation leaves physical bond status unknown. [Biopython parser source](https://github.com/biopython/biopython/blob/biopython-188/Bio/PDB/MMCIF2Dict.py) · [PDBx/mmCIF dictionary](https://mmcif.wwpdb.org/dictionaries/mmcif_pdbx_v50.dic/Index/)

## Calibration and Job evidence

Calibration preceded application to the IsPETase files. Crambin 1CRN supplied 46 declared and observed positions and three deposited disulfide records at 3–40, 4–32 and 16–26. In 1CLL, the reader distinguished 28 metal coordination records from disulfides and recovered residue 118 with alternates A/B. It reported 144 observed positions out of 148 and zero disulfide rows. Ubiquitin 1UBQ supplied 76 observed positions out of 76 with no named alternates or disulfide records. Changing a disulfide partner to a nonexistent alternate correctly removed its model-1 atom match. A derived 1UBQ file missing its label sequence column failed the detached Job and published no result. The preserved 1CRN original was copied byte-for-byte from the local wwPDB mirror, SHA-256 `96e83e886d35b4a6e1843668e1166d8fcf221a84be43e1c742d9e4c0589392ba`. [Crambin deposition](https://www.rcsb.org/structure/1CRN) · [Calibration tests](test_records.py) · [Calibration log](calibration.log)

The second cold installation ran seven actual CPU Jobs in 15.989 seconds. Six valid inputs returned four Lead-readable numerical references each. The malformed-input control produced the expected failed Job. Local scripted native callbacks drove both acceptance runs. The provider-call count was zero. The six successful artifacts and the failure log are bound to their admission and completion hashes. [GX Job receipts](cpu-jobs.json)

| Versioned component | SHA-256 |
|---|---|
| Package `org.gx.polymer-record-qc@1.0.0` | `9c2c30524aa079981718ff3e902b12501305870cf61197ea4d0e2218ecc6d61b` |
| Portable method `deposited-polymer-record-qc@1` | `5029962d456fd4ffaf654e096d25f1766535f741907fbef66fd3a72f7a4d3c38` |
| Worker source | `9fa60adb5d3f690d84e3b712e2deaad355d66fc4aa8b1ca1d27365ee8d0944bf` |

The public test supports a fresh isolated deployment. Set `GX_POLYMER_QC_SOURCES` to the directory with the downloaded study originals to include all three IsPETase inputs. Set `GX_POLYMER_QC_WORK` to an empty directory to preserve the database and artifacts and `GX_POLYMER_QC_RECEIPT` to the desired output JSON file. [Normal installation and Job runner](test_job_path.py)

```sh
python -B -m unittest -v acceptance.ispetase_structure_qc.test_records acceptance.ispetase_structure_qc.test_job_path
```
