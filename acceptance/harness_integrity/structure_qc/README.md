# Deposited structure controls

The frozen GX plugin reproduced the registered topology and coordinate coverage of two known wwPDB structures. Each case used a separate Goal, one detached CPU Job, the named output read by the scripted native Lead, and a signed closing decision. A fresh CLI process returned CLOSED for both Goals. [Job, metric, decision and independent coordinate records](receipt.json) · [Original files, archive revisions and source URLs](../../science_capabilities/structure_controls/sources.json)

| Experimental deposit | Deposited terminal C–N linkage | Coordinate result |
| --- | --- | --- |
| 6BEN, chain A, solution NMR | One head-to-tail declaration, mmCIF `covale2`, joins GLN8 C to DAR1 N. The legacy PDB contains the corresponding LINK. | All 20 conformers contain all 8 Cα positions and all 4 terminal geometry atoms. Model 1 has a C–N distance of 1.335140 Å. The range across the ensemble is 1.328375–1.341118 Å. |
| 1QYS, Top7 chain A, X-ray diffraction | The deposit has two explicit LINK records spanning consecutive residues around MSE37. Neither links the declared termini. | The single experimental model contains 92/106 complete backbones and Cα atoms, at A3–94. Neither terminal N at position 1 nor terminal C at position 106 is resolved. A whole-construct terminal distance is unavailable. |

There is one experimental deposition per case. The 20 conformers of 6BEN and 160 observed residue–conformer positions belong to that single ensemble. For the positive control, the independent reader obtained model-1 DAR1 N at (24.180, 38.040, 24.800) Å and GLN8 C at (24.290, 38.000, 26.130) Å. Its Euclidean distances agreed with the CPU Job across all conformers. The archive also retains a control in which removing only the closure declaration gives the same coordinates, distances and angles. [Declaration-deletion control](../../science_capabilities/structure_controls/verification.json)

The historical H800 Top7 prediction already supplied a model for the resolved 92-position segment. CPU-only rescoring gave a Cα RMSD of 1.011876 Å by proper-rotation SVD and quaternion superposition. The fits agreed to 1.25 × 10⁻¹⁴ Å. This measures the archived prediction on 86.79% of this particular experimental construct. Both new runs used zero GPU Jobs and zero model calls. [Original inference receipt](../../science_capabilities/structure_controls/native_prediction/run.json)

## Reproduction

From the repository root with the release Python environment:

```sh
.venv/bin/python -B acceptance/harness_integrity/structure_qc/replay.py --receipt /tmp/structure-qc.json
```

The transport supplies scripted native calls after ordinary `gx-p0 research` admission. `deposited-macrocycle-qc@1` measures the 6BEN polymer and its end geometry. `deposited-backbone-qc@1` measures 1QYS completeness. The independent reader checks acquired PDB and mmCIF digests, uses fixed-column PDB LINK, SEQRES and coordinate records, and checks the experimental termini independently of the plugin. A repeated run returned identical named output bytes for both inputs. [Replay](replay.py) · [Independent calculation](oracle.py) · [Repeat receipts](repeat.json)

An initial acceptance-script attempt read a nonexistent SQLite column after the first Job settled. The final script checks the public CLI status fields. The original plugin and its calculation ran unchanged throughout.
