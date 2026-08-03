# Evidence-to-template compiler contract

Use the compiler after all selected source chunks have been extracted and, for clinical-core use, independently verified.

## Inputs

1. `request.yaml` validated against `request.schema.json`.
2. One or more atomic-claim JSONL files produced by `extract_evidence.py`.
3. `source-index.yaml` containing canonical `sources`, canonical `source_artifacts`, and optional `source_bucket_coverage`.
4. A reconciliation plan validated against `reconciliation-plan.schema.json`, or an LLM configuration that can create the plan.

Minimal source-index shape:

```yaml
sources:
  - source_id: society_guideline_2025
    title: Example guideline
    organization: Example Society
    source_type: society_guideline
    authority_tier: B
    jurisdiction: international
    publication_date: "2025-01-01"
    url: https://example.org/guideline
    access_date: "2026-08-03"
    status: current
    license_status: citation_only
    language: en
source_artifacts:
  - artifact_id: society_guideline_2025_pdf
    source_id: society_guideline_2025
    artifact_type: original_pdf
    local_path: primary/guideline.pdf
    retrieval_status: downloaded
    captured_at: "2026-08-03"
    sha256: 64-lowercase-hex-characters
source_bucket_coverage:
  modality_or_procedure_standard: covered
```

Every Claim `source_id` and `artifact_id` must resolve through this index.

## Reconciliation plan

The plan is a bounded semantic decision artifact. It defines sections, a flat field list with `parent_id`, Claim membership, conflicts, and explicitly dropped Claims. It must account for every input Claim:

```text
input claims = compiled claims ∪ conflict claims ∪ dropped claims
```

A Claim may support multiple fields. A Claim selected for a field cannot also be dropped. Conflict-only Claims remain in the canonical evidence ledger and target the affected field IDs.

Each Claim retains its extracted semantic identity (`candidate_path` plus `candidate_field`), asserted data type, unit, allowed values, threshold, and activation condition in the canonical evidence ledger. Multiple sources may support one leaf only when their atomic candidate identity is the same. Different named measurements, structures, or facets must compile to different leaves even when they share a parent, unit, or prose sentence.

## Deterministic compiler gates

- reject unknown or duplicate Claims, sources, artifacts, sections, and fields;
- reject missing parent fields and parent cycles;
- reject silent Claim omission;
- reject schema 1.0 and missing Claim semantic identities;
- reject atomic report-content Claims that resolve only to an object/array grouping parent;
- require every clinical-core leaf to have a field/measurement/value-set/conditional atomic Claim; section-only or definition-only Claims cannot support a leaf;
- reject a compound Claim that itself hides multiple independently recordable items;
- reject candidate anatomy/semantic paths discarded by a flat or unrelated target field;
- reject multiple atomic candidate identities merged into one leaf;
- reject a Claim-to-field data-type mismatch;
- reject compound free-text leaves that retain enumerated reportable items or numeric constraints in their definitions;
- require an evidence-backed `value_set` for choices, measurement metadata plus a unit for quantities, and typed children for objects/arrays;
- reject inferred, rejected, or unreviewed evidence promoted to `clinical_core`;
- require at least one tier A-D source for each `clinical_core` field;
- construct field `source_refs`, `evidence_claim_refs`, activation rules, nested components, conflict records, and quality counts in code;
- validate the completed template against the canonical schema before writing it.

Run with a reviewed plan:

```bash
python scripts/compile_evidence_template.py \
  --request request.yaml \
  --source-index sources/scenario/source-index.yaml \
  --claims work/source-a.claims.jsonl work/source-b.claims.jsonl \
  --plan reconciliation-plan.json \
  --output template.yaml
```

Or ask a configured model to produce the bounded plan:

```bash
python scripts/compile_evidence_template.py \
  --request request.yaml \
  --source-index sources/scenario/source-index.yaml \
  --claims work/all.claims.jsonl \
  --llm-config llm-config.yaml \
  --plan-out reconciliation-plan.json \
  --output template.yaml
```

Review `reconciliation-plan.json`, `compilation-report.json`, unresolved conflicts, and dropped Claim reasons before release.
