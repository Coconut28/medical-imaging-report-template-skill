# Portable template-construction algorithm

This algorithm has no dependency on a particular agent or model.

## Inputs

- normalized imaging scenario;
- authoritative documents and selected nonredundant studies;
- optional representative de-identified report corpus;
- localization and output requirements.

## Pipeline

1. **Route sources by role.** Keep clinical content standards, terminology/interoperability, direct AI template induction, and predefined-template population in separate buckets.
2. **Persist artifacts.** Save originals where possible; otherwise save a dated Markdown evidence card and the failed download record. Hash originals.
3. **Atomize evidence.** For each source independently, extract one claim per requirement with locator, scope, target candidate, requiredness, type/value/measurement constraint, explicit-versus-inferred status, confidence, and review state.
4. **Normalize concepts.** Represent each candidate as `(anatomy path, entity, facet, data type, value constraint, activation condition, scope)`. Deduplicate only when all clinically meaningful parts match.
5. **Induce the corpus view when a corpus exists.** Extract atomic observation frames; normalize local batches; run one complete global consolidation pass; group by a signature that includes the globally stable `merge_group`; construct report transactions and an anatomy-anchored property graph; retain fields by description-length gain and bootstrap stability; infer conditional-module candidates from directed association statistics. Do not use embedding clustering or incremental tree insertion. Read `graph-induction-algorithm.md`.
6. **Fuse two views.** Guidelines determine clinical-core content and requiredness. Corpus candidate fields discover synonyms, real-world variation, and gaps. Guideline-only fields remain core; corpus-only fields remain candidates/research extensions until independently supported.
7. **Compile the recursive tree.** Produce a schema-validated reconciliation plan that accounts for every Claim, then use `compile_evidence_template.py` to build `section → anatomy/system → structure → assessment → measurement/abnormal facets` deterministically. Convert “if X, describe Y” into an activation rule. Decompose each measurement into value, unit, method, reference, context variable, and percentile when supported.
8. **Resolve conflicts.** Apply jurisdiction, currentness, specificity, authority, and explicitness precedence. Preserve scoped variants; never average thresholds.
9. **Validate.** Check schema, IDs, localization, atomic claim resolution, artifact/source consistency, forbidden inferred-to-core promotion, conditional rules, source currentness, and clinical-review status.
10. **Render once.** Generate JSON, bilingual Markdown, field dictionary, evidence matrix, and one clinician-facing traceable HTML template from canonical YAML only.

## Stop conditions

- all applicable source buckets are covered or have a documented gap;
- two successive eligible sources add no new core concept or rule;
- every clinical-core node resolves to an explicit atomic claim and a saved artifact;
- conflicts and expert-review status are visible.
