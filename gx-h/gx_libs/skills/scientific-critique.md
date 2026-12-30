# Scientific Critique & Competing Hypotheses

Optional know-how card for stress-testing hypotheses, checking denominators, and designing discriminating tests (inspired by Google AI Co-Scientist and FutureHouse Finch—without tournament theater).

## When to Pull This Card
- When computational models disagree, a favorite hypothesis looks suspiciously clean, or a selection gate yields very few hits.
- Before sealing a major milestone or committing wet-lab budget to top-ranked candidates.

## High-Leverage Critique Checks
1. **Consider rival explanations alongside the leading hypothesis.**
   - When results could have multiple causes, it often helps to record a concrete mechanistic alternative (e.g. activity–stability trade-off, assay-endpoint mismatch, batch/date confounding, or numbering/alignment artifact) on the board (`gx_send(to="board", text="Alternative mechanism: batch confounding", hypothesis_id="H_alt", relation="propose")`).
2. **Check denominators, selection bias, and post-hoc threshold drift.**
   - Reporting the full starting panel (`total_count`), missing/excluded rows, and whether cutoffs changed after inspecting results (`gx_run(method="post_filter", ...)` logs post-hoc shifts automatically) helps prevent survivorship bias.
   - Checking historical pass-rate calibration (e.g., whether prior variants passing the same numeric gate actually improved the target endpoint) grounds extrapolation.
3. **Separate proxy endpoints and replicate units.**
   - Do not equate biophysical melting (`ΔTm`) with kinetic/functional thermal retention (`ΔT50`), or cumulative product yield with initial catalytic rate.
   - Do not count technical replicate wells (e.g. 226 wells across 52 variants) as independent biological replicates.
4. **Pick the cheapest discriminating experiment.**
   - Prefer an observation that would *refute* your leading hypothesis over one that merely adds redundant confirmation.
5. **Optional independent blind review (never mandatory, never an approval gate).**
   - When you want an unbiased sanity check on raw tables/code without confirmation bias, spawn a physically isolated blind reviewer:
     `gx_delegate(question="...", refs=[raw_data_ref, script_ref], blind=True, background=True)`.
   - Keep both agreements and refutations visible in `gx_publish`.
