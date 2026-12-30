# Literature Novelty & Precedent Check

Optional know-how card for claim-level precedent verification and contradiction hunting (inspired by FutureHouse Owl, Crow, Falcon, and PaperQA2). Completely optional; zero mandatory invocation.

## When to Pull This Card
- Before claiming a candidate variant, mechanism, or assay finding is novel.
- When resolving why published datasets or models disagree across papers.

## Core Practices
1. **Hunt for closest prior art, not just confirming abstracts.**
   - Search primary papers, patents, and supplementary tables for the exact mutation positions, homologous enzyme numbering offsets, substrate analogs, and assay conditions (temperature, pH, time point, buffer).
   - Fetch full text and supplementary files directly with `gx_fetch("doi:...")` or `gx_fetch("arxiv:...")`, then inspect page slices or Excel sheets via `gx_find(ref=..., query="pages=1-5")` / `query="sheet=...;rows=1-40"`.
2. **Quantify overlap explicitly with full denominator.**
   - Report exact overlap counts (e.g. `overlap=10` out of `screen=64` candidates already tested in prior work) and distinguish *exact match* vs *same site, different substitution* vs *different assay endpoint*.
3. **Never equate "no precedent found" with "world first".**
   - State the exact queries, databases, and cutoffs checked. Absence of a hit in a bounded search is "no prior report identified in checked sources", never proof of global novelty.
4. **Separate background context from hypothesis endorsement.**
   - Log literature overlap or background benchmarks with `gx_send(to="board", text="Prior literature overlap check (10/64 variants previously tested)", hypothesis_id="H4", relation="context", observation={"overlap": 10, "screen": 64})` so neutral precedent notes stay cleanly classified as neutral context rather than supporting evidence.
5. **Preserve raw source lineage for retractability.**
   - When parsing fetched supplementary ZIP/XLSX/PDF files with a custom script, pass `gx_exec(..., inputs={"*.csv": ["raw/supp.zip"]})` so derived tables automatically inherit provenance if a source is later corrected or retracted.
