# Evidence extraction and synthesis

## Atomic extraction

Extract one evidence claim at a time with:

```yaml
claim_id: claim.unique_id
source_id: source.unique_id
source_location: section, table, page, or paragraph locator
claim_type: field_requirement
scenario_scope: {}
field_candidate: procedure.radiopharmaceutical.administered_activity
requirement_level: recommended
value_constraint: quantity in MBq
paraphrase: Record administered radiopharmaceutical activity.
extraction_status: explicit
```

Schema 2.0 uses the equivalent canonical names `locator`, `target_ids`, `extraction_mode`, `confidence`, and `review_status`, and binds each claim to a saved `artifact_id`.

Use `extraction_status: inferred` only for a candidate research extension. Never promote an inferred claim directly to clinical core.

Keep the generated chunk task/response JSONL, coverage ledger, performance report, and hashed extraction-completion artifact. Claims written outside the `extract_evidence.py` provider or prepare/import path are not eligible for compilation. A retained source with zero Claims is an extraction or source-selection failure, not successful evidence coverage.

## Deduplication and canonical Claim groups

Merge candidate Claims only after all source-specific extraction artifacts are complete. Keep raw Claims immutable. Perform exact normalization and grouping in code, then use isolated semantic batches only for ambiguous same-path candidates. Consider two Claims equivalent only when they describe the same atomic clinical concept, population, protocol, data/value semantics, laterality, measurement method, requiredness, threshold, and activation condition. Similar labels alone are insufficient.

One canonical Claim group contains all compatible raw `member_claim_ids`, the union of `source_ids`, and a per-member source/artifact/locator support map. Different valid scopes or incompatible requiredness, units, value sets, thresholds, methods, or conditions remain separate groups under a shared concept/conflict relation. Never average or flatten them into one assertion. Generate canonical IDs in code from the normalized semantic identity; do not let a model renumber raw Claims.

Retain:

- one stable English canonical Claim-group identity and later field ID;
- alternate labels as localized synonyms;
- all supporting source references;
- the strongest requiredness compatible with the applicable scopes;
- distinct conditional variants when scopes differ.

## Precedence

Apply precedence in this order:

1. binding jurisdictional requirement for the selected jurisdiction;
2. current source over a superseded version from the same authority;
3. scenario-specific source over a generic source;
4. officially endorsed multi-society or specialty-society source over a single-center study;
5. explicit recommendation over model inference;
6. preserve both variants when different jurisdictions or use cases remain valid.

Do not use publication date alone to override a more authoritative still-current standard.

## Conflicts

Create a conflict record when sources disagree on requiredness, definition, unit, threshold, measurement method, classification, or recommendation. Resolve as:

- `selected`: choose one source and explain precedence;
- `conditional_variants`: activate different rules for different scopes;
- `retained_both`: retain alternatives for research comparison;
- `unresolved`: block authoritative release and request expert review.

Never average thresholds or invent a compromise.

## Granularity and tree construction

Use the smallest field that has one data type, one value constraint, and one activation rule. A single `abnormal_details` text box is not sufficient when a source enumerates size, location, morphology, signal, composition, extent, or adjacent-structure relationships.

Allow narrative free text only when the source explicitly requires a narrative indication, impression, recommendation, or open conditional detail. Tag report-level narrative Claims as `narrative`; do not use that tag or a generic comments/summary field to absorb named structures, measurements, value sets, or facets. Preserve all compatible same-identity Claims from different sources on the same field.

Compile in this order:

1. scenario and report-wide sections;
2. anatomical system and structure nodes;
3. assessment/status fields;
4. measurements as value plus contextual components;
5. conditional abnormality facets;
6. classifications and conclusions.

Keep parent nodes as `object` or `array`. Child IDs retain the full semantic path. Reuse a facet pattern only when the evidence supports the same meaning; do not erase organ-specific distinctions for convenience.

Use a small, auditable condition language: a field or `scenario.*` path followed by `==`, `!=`, or `is present/absent/recorded/true/false`; join clauses only with `and` or `or`. Every referenced field must exist, activation-rule sources must resolve, and the resulting dependency graph must be acyclic.

Do not impose a closed universal set of child keys below an organ. Perform an organ-level coverage audit against every supported noun phrase, measurement, state, value set, qualifier, and condition. Generic facet libraries are naming aids only; they must neither add unsupported keys nor suppress organ-specific keys such as ventricular content, vascular flow direction, lesion enhancement kinetics, or fetal movement.

## Two complementary induction channels

- Evidence channel: professional standards and guidelines establish clinical-core completeness, requiredness, measurements, and allowed values.
- Corpus channel: AI extracts atomic observation frames; exact canonical signatures form report transactions; MDL gain, bootstrap stability, and conditional association tests discover reusable concepts, synonyms, and gaps. See `graph-induction-algorithm.md`.

Intersect the channels for supported core fields. Route guideline-only fields to core even if rare in the corpus. Route corpus-only fields to candidates or research extensions until independently supported. Record disagreements rather than using frequency as clinical authority.

This corpus implementation is intentionally independent of ASTAR-style embedding clustering and incremental slot-tree insertion so it can serve as a method comparison. Do not import or call `astar.*`.

## Compilation

Map evidence into sections and fields in the canonical schema. For each field:

- classify usage;
- specify requiredness and condition;
- define data type, unit, allowed states, and value set;
- link source references;
- include terminology mappings only when verified;
- define language-neutral rendering style;
- add research context for every research extension.

Do not add a default normal value. Generate narrative placeholders that require explicit data.
