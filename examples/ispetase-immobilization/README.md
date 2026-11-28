# IsPETase public structure study

This deep Goal examines what deposited IsPETase structures, a reference sequence and primary experiments establish about the enzyme and its activity after immobilization. The research team chooses its methods, controls and division of work. [Question](question.md) · [Materials and resource limits](goal.json)

## Start and resume

From the deployed release, point `study_dir` at the persistent directory for this study. The stock launcher uses the configured official ChatGPT subscription through Clash and executes the release’s own `bin/gx-p0 research`.

```bash
site=$(pwd -P)
study_dir=/absolute/path/to/ispetase-archive-master-field-20261128
host_binary="$site/vendor/codex-runtime/package/vendor/x86_64-unknown-linux-musl/bin/codex"
launcher="$site/acceptance/science_assets/deployment/start_native.py"
example="$site/examples/ispetase-immobilization"

"$site/.venv/bin/python" -B "$launcher" "$site" "$host_binary" "$study_dir" \
  research --state "$study_dir/state" --run-key ispetase-industrial-immobilization-01 \
  --goal-file "$example/question.md" --goal-config "$example/goal.json" \
  --research-effort deep --timeout 1800
```

After interruption, repeat the command against the same directory or use `research --state "$study_dir/state" --run-id "$run_id" --timeout 1800` through the same launcher. GX exports the Lead’s report and machine-readable decision in `state/research/<run_id>/` after closure.

The configuration exposes public literature, database and archived-coordinate methods. It also grants the versioned deposited-region method for discovery once its verified provider is installed. Inference and local CPU Jobs have separate ceilings. The 40-million-token ceiling accommodates multiple research roles, cited reading, measurement and follow-up. A prior ordinary literature field recorded 23 turns, 20 Jobs and about 17.0 million measured tokens. The archived-coordinate field recorded 19 turns, two Jobs and about 5.6 million measured tokens. The current run exports its own usage and work.

## Public originals

Each material has its original bytes, source identifier, retrieval URL and SHA-256. The source descriptors are registered at admission. The references below give the authors and terms for the accompanying material.

- The wwPDB coordinate files are from depositions 5XG0 (revision 1.4), 5XJH (1.3), 6EQE (1.4), 5XFZ (1.1) and 5XH3 (1.1). The two additional mmCIF records use a final `.txt` extension so the source reader and coordinate Jobs can access the same unchanged bytes. The archive releases its coordinate files under CC0. [5XG0](https://www.rcsb.org/structure/5XG0) · [5XJH](https://www.rcsb.org/structure/5XJH) · [6EQE](https://www.rcsb.org/structure/6EQE) · [5XFZ](https://www.rcsb.org/structure/5XFZ) · [5XH3](https://www.rcsb.org/structure/5XH3) · [wwPDB usage terms](https://www.wwpdb.org/about/usage-policies)
- The UniProt Consortium supplied the unmodified Swiss-Prot flat file A0A0K8P6T7, release 2026_04, under CC BY 4.0. [UniProt record](https://rest.uniprot.org/uniprotkb/A0A0K8P6T7.txt)
- Xu Han and colleagues, *Structural insight into catalytic mechanism of PET hydrolase*, and Seongjoon Joo and colleagues, *Structural insight into molecular mechanism of poly(ethylene terephthalate) degradation*, are supplied in unmodified Europe PMC JATS form under CC BY 4.0. [Han et al.](https://doi.org/10.1038/s41467-017-02255-z) · [Joo et al.](https://doi.org/10.1038/s41467-018-02881-1) · [License](https://creativecommons.org/licenses/by/4.0/)
- Harry P. Austin and colleagues, *Characterization and engineering of a plastic-degrading aromatic polyesterase*, is supplied as the unmodified Europe PMC article for noncommercial research under its CC BY-NC-ND 4.0 terms. [Austin et al.](https://doi.org/10.1073/pnas.1718804115) · [License](https://creativecommons.org/licenses/by-nc-nd/4.0/)
