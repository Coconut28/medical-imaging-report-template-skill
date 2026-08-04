# Validation rubric

## Automated gates

The validator must fail on:

- JSON Schema violations;
- any canonical version other than schema 2.0;
- empty or missing saved source artifacts or atomic evidence Claims;
- missing, incomplete, stale, or hash-mismatched extraction completion, including skipped chunks, unresolved coverage units, unreviewed Claims, or a retained source with zero Claims;
- missing, incomplete, stale, or hash-mismatched Claim consolidation, a raw Claim mapped zero or multiple times, or a canonical Claim group's source union that differs from its member Claims;
- a stale compact tree-plan fingerprint, a canonical Claim group placed zero or multiple times, an unresolved group at release, a parent cycle, or an atomic report-content group placed only on a structural node;
- incomplete or unverifiable search completion at release time;
- pending candidate screening, unfinished official queries, missing backward/forward citation chasing, or citation discoveries absent from the candidate/screening ledgers;
- a current-plan scholarly search that exceeds 25 results, one page, or four query families per backend/bucket, or whose audited per-bucket/global cap does not match the plan;
- a screening ledger that mixes run fingerprints, lacks a prompt/model/policy fingerprint, or assigns a candidate to a channel different from the unified deduplicated pool; the screening runner must persistently invalidate stale fingerprints before exporting or calling new work;
- a retained source that is not mapped to a screened-in matching candidate;
- duplicate section, field, source, or conflict IDs;
- unresolved source references;
- missing requested-language labels;
- missing evidence for clinical-core fields;
- use of unreviewed or rejected evidence for clinical-core fields;
- conditional fields without a condition;
- malformed conditions, unknown condition dependencies, or dependency cycles;
- unresolved sources in activation rules;
- missing or hash-mismatched saved source artifacts during path-aware validation;
- research extensions without a research context;
- use of a superseded source as active clinical-core evidence;
- silent default values anywhere in the template;
- a mismatch between declared and counted unresolved conflicts;
- a choice or multichoice field without an evidence-backed value set;
- a quantity without measurement metadata and an explicit unit;
- an object or array without typed child components;
- numeric constraints or multiple independently recordable items embedded in a free-text leaf;
- a data-type mismatch between an atomic Claim and its target field;
- multiple atomic candidate identities merged into one leaf;
- an atomic report-content Claim mapped only to a grouping parent rather than a typed leaf;
- a clinical-core leaf supported only by section/definition Claims;
- a retained source with no Claim used by any field or field conflict;
- a verified atomic report-content Claim discarded by reconciliation;
- compatible multi-source Claims with the same atomic identity split across disjoint leaves;
- narrative free text without an explicit source Claim tagged `narrative`;
- a purported atomic Claim that still enumerates multiple independently recordable items;
- a target leaf that discards a multi-level candidate anatomy/semantic path.

The validation report must expose `leaf_fields`, `structured_leaf_fields`, `structured_leaf_ratio`, `open_text_leaf_fields`, `compound_leaf_fields`, `multi_claim_fields`, `source_field_utilization`, `atomic_leaf_claims`, `atomic_leaf_coverage`, and search/extraction completion status. A non-empty template with zero atomic leaf Claims reports coverage `0.0`, not vacuous full coverage. Release requires `compound_leaf_fields: 0`, `atomic_leaf_coverage: 1.0`, complete search and extraction status, and supplied completion artifacts whose SHA-256 values match the template and whose underlying artifacts still validate.

Warnings should cover unknown license status, unknown source currency, unverified terminology mapping, or incomplete language definitions.

## Representational cases

Before release, verify that the schema can represent:

1. a normal examination without relying on implicit defaults;
2. one or more abnormal findings;
3. an indeterminate finding;
4. an item that was not assessed or not applicable;
5. an incomplete or technically limited examination;
6. no available comparison examination;
7. discordant international and jurisdictional rules, when applicable.

## Cross-model robustness

Run at least two independent builds or audits with the same request and source pack. Compare:

- stable field IDs;
- clinical-core field set;
- requiredness and conditions;
- source-to-field mappings;
- unresolved conflicts;
- rendered language coverage.

Investigate semantic differences rather than comparing prose wording.

## Human gates

Retain `clinical_review.status: pending` until an appropriate imaging specialist reviews the package. Research use should additionally document the intended cohort, annotation protocol, and version frozen for analysis.
