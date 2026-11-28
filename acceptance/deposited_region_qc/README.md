# Deposited region analysis and interpretation

The optional CPU method reads the supplied region in one experimental polypeptide label chain of model 1. It reports Cα displacement parameters, listed alternate conformers and Cα distances to explicitly named atoms in that chain. The separately installable English/Chinese Skill explains how to interpret the results. Both packages use the existing GX plugin, catalog and Job owners. [Method package](../../examples/plugins/deposited-region-qc) · [Interpretation Skill](../../examples/plugins/deposited-region-interpretation/skill.json)

| Component | Version | SHA-256 |
|---|---|---|
| Method provider | `org.gx.deposited-region-qc@1.0.0` | `222a2207012f388b181696a3d79f2e21aa744f053997423425c4feed2dd8df99` |
| Portable method | `deposited-region-qc@1` | `c50595e403bd1e7ec4eb3264fbc10e24776bfe2c5ca388d2823accebaa94bfad` |
| Knowledge provider | `org.gx.deposited-region-interpretation@1.0.0` | `4b6199864ea0c66399ed84225265321e28978ffce79f25f103a4445ed3113aa4` |
| Numbering dependency | `org.gx.polymer-record-qc@1.0.0` | `9c2c30524aa079981718ff3e902b12501305870cf61197ea4d0e2218ecc6d61b` |

## Inputs and measurements

Pass one mmCIF artifact in the `structure` role. The JSON string in `parameters.selection` gives the deposition accession in `entry`, the label chain in `chain`, and the submitted region as a list of `{label_seq_id, comp_id}` objects. The optional `reference_atoms` list adds `atom_id` to each object. Either list accepts `auth_asym_id`, `auth_seq_id` and `ins_code` for an additional identity check. The optional `annotation_source` field retains a source locator supplied by the Lead. Use the archived scheme to map each deposition separately. The returned output records the full selection, canonical selection digest, deposition digest and numbering-reader digest. [Worker](../../examples/plugins/deposited-region-qc/job-scripts/region.py) · [Versioned numbering reader](../../gx-h/plugins/installed/org.gx.polymer-record-qc/1.0.0/job-scripts/records.py)

The method counts each declared region position once. Coordinates require a positive-occupancy heavy atom with finite coordinates. Cα B values in diffraction records are weighted by Cα alternate occupancy within each residue and summarized with an equal-residue median across observed residues. Unknown B values, missing Cα sites and non-diffraction experiments reduce B coverage. Counts accompany each regional and chain summary. The positional records retain observed and declared author numbering separately, named alternate IDs, Cα coordinates and atom-specific distances. [PDBx dictionary definition of the displacement parameter](https://mmcif.wwpdb.org/dictionaries/mmcif_pdbx_v50.dic/Items/_atom_site.B_iso_or_equiv.html)

A distance in Å uses a deposited Cα and an explicitly named reference atom from the same chain, with a common site or matching alternate labels. The per-reference table preserves partial observations. The nearest-reference summary for a residue requires at least one compatible pair for every submitted reference atom. Missing measurements are JSON `null`. Inter-residue alternate labels alone establish no correlated motion. Comparisons of dynamics, catalytic activity, ligand contacts or material performance require other evidence.

## Independent calibration and release checks

The 1QYS fixed-column PDB and mmCIF represent the same diffraction experiment. A separate reader recomputed the measurements using PDB atom names, coordinates and B fields. The public PDB and mmCIF file digests are pinned. The positive region had 3/3 Cα positions and 2/2 reference atoms. Its regional Cα B median was 57.73 Å², compared with 54.985 Å² for the chain. The minimum and median of the three nearest-reference distances were 4.1877528580 Å and 7.6198601693 Å. Counts were checked exactly and distances to an absolute tolerance of 1e-8 Å. [Source inventory and coordinate hashes](../science_capabilities/structure_controls/sources.json) · [Independent coordinate readback](reference.json) · [Frozen fixture controls](controls.json)

The negative region retained 1/3 Cα positions and 1/2 reference atoms. The missing CZ atom of the coordinate-observed PHE17 left 0/3 complete nearest-reference distances. Both public admission runs also submitted a nonexistent chain and a mismatched residue identity. Each produced its expected specific worker failure. Additional tests cover the A/B conformers in 1CLL, deliberately split Cα occupancies, absent B values and geometry-only readback of model 1 in the 6BEN NMR ensemble. [Scientific regressions](test_region.py) · [Preserved first failures](first-failures.json)

Each isolated site began with the interpretation Skill available and the exact future method version authorized. A controlled native Lead parked an intent. The operator used `plugin admit`, which ran the four public fixture Jobs before installation. A fresh process issued one matching capability wake. A repeated refresh issued zero. The Lead selected the method and submitted one actual CPU Job. Replaying its request kept the Job count at one. The Lead read the named numerical endpoints, cited them in its closing decision, and a separate CLI process returned CLOSED. Both sites produced the same analysis artifact SHA-256, `9ff432587729ce781d65d9e71f61cf5beff21caadddacf9003675b3d5c81a1b6`. The full runtime came from commit `2ecc5f0` and the slim runtime from `7e3ac24`. Both loaded the package listed above. The transport for these calibration Goals used scripted native callbacks and zero provider calls. [Full Job and decision receipt](full-receipt.json) · [Slim Job and decision receipt](slim-receipt.json)

From a fresh product checkout with the plugin-fixture admission command installed, run the following. The replay creates an isolated station and Goal state.

```sh
.venv/bin/python -B -m unittest -v acceptance.deposited_region_qc.test_region
.venv/bin/python -B acceptance/deposited_region_qc/replay.py --receipt /tmp/region-qc-replay.json
```

For a station-specific installation use the following ordinary operator commands.

```sh
bin/gx-p0 plugin install examples/plugins/deposited-region-interpretation \
  --sha256 4b6199864ea0c66399ed84225265321e28978ffce79f25f103a4445ed3113aa4
bin/gx-p0 plugin admit examples/plugins/deposited-region-qc \
  --sha256 222a2207012f388b181696a3d79f2e21aa744f053997423425c4feed2dd8df99 \
  --fixtures acceptance/deposited_region_qc/controls.json
bin/gx-p0 plugin verify org.gx.deposited-region-qc@1.0.0 org.gx.deposited-region-interpretation@1.0.0
```
