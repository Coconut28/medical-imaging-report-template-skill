# Validation rubric

## Automated gates

The validator must fail on:

- JSON Schema violations;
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
- a mismatch between declared and counted unresolved conflicts.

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
