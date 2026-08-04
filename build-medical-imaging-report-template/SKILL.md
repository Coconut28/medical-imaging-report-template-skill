---
name: build-medical-imaging-report-template
description: Build, audit, or update evidence-traceable standardized structured medical imaging report template packages for research. Use for radiography, CT, MRI, ultrasound, PET, SPECT, hybrid imaging, or other imaging scenarios when the user needs authoritative-source discovery, field extraction, international baseline plus jurisdictional localization, bilingual human-readable reports, machine-readable YAML/JSON, evidence matrices, or validation of an existing reporting schema.
---

# Build Medical Imaging Report Template

Build a research-grade template package from current authoritative evidence. Treat the unit of work as a clinical imaging scenario, not a modality name alone. Produce one canonical machine-readable template and derive all human-readable artifacts from it.

## Operating rules

- Label every output `research_only`; never present it as ready for autonomous diagnosis or clinical deployment.
- Do not infer that a missing value is normal. Represent `absent`, `not_assessed`, `not_applicable`, `indeterminate`, and `unknown` explicitly where relevant.
- Do not silently combine incompatible indications or systems, such as screening and incidental-finding rules.
- Trace every `clinical_core` field and every threshold, score, staging rule, or management statement to a source.
- Separate `clinical_core`, `research_extension`, and `workflow_metadata` fields.
- Prefer current primary and official sources. Do not reproduce restricted source text; paraphrase requirements and record license status.
- Keep stable English field IDs across languages and localizations.
- Use the canonical YAML as the single source of truth. Render JSON, Markdown, and CSV from it.
- Save the evidence pack locally. A URL-only bibliography is not a completed source pack.
- New builds and release validation use canonical schema 2.0 only. Never draft a schema 1.0 template or use it as a fallback when extraction, reconciliation, or compilation is incomplete.
- Never hide independently recordable structures, measurements, facets, thresholds, or categorical choices inside a field definition or free-text control.
- Distinguish `template_induction` (AI discovers fields/tree) from `template_population` (AI fills a predefined template), `report_restructuring`, and image-to-report generation.
- Keep the corpus algorithm independent of ASTAR: do not import or call `astar.*`, embedding clustering, or incremental slot-tree insertion.

Run the examples below from this skill directory.

## Workflow

### 0. Preflight the environment

Run the read-only preflight before interviewing the user or processing evidence:

```bash
python3 scripts/preflight.py --output environment-report.json
```

The preflight checks Python, required packages, `pdftotext`, the active environment, and available Conda/Mamba/venv-style managers. It lists discoverable Conda-compatible environments but does not assume their dependencies are suitable. It never installs packages or changes an environment. Use `--no-require-pdf` only when the complete run will use Markdown or plain text and no PDF. When `--output` is supplied, its parent is used only as the proposed parent for a new project-local venv; override it with `--environment-parent` when needed.

If `ready` is false:

1. Tell the user which requirements are missing and which existing environments or managers were detected.
2. If existing Conda-compatible environments are listed, ask which one to test; rerun the preflight through that environment before proposing installation. Otherwise ask whether to create the recommended isolated environment, use another option, or stop. Treat the exact target environment as part of the authorization.
3. Do not run `conda`, `mamba`, `pip`, `uv`, `brew`, `apt`, or any other installation command until the user explicitly approves that option.
4. Never modify a system/base Python environment by inference. Prefer an isolated Conda/Mamba environment, then a project-local `venv`.
5. After an authorized installation, rerun the preflight with the selected environment's Python and continue only when it passes. If installation is declined or unavailable, record the environment blocker and do not claim a completed build.

Keep `environment-report.json` with the output package for reproducibility. The commands emitted under `install_options` are proposals for the Agent to show the user, not authorization to execute them.

### 1. Normalize the scenario

Read `references/input-contract.md`. Resolve at least modality, anatomy, clinical intent, and population. Also resolve tracer, protocol, disease context, examination phase, jurisdiction, and language when they can change report content.

For a new or underspecified request, create a resumable interview state and ask one scope-changing question at a time:

```bash
python scripts/interview.py start --output interview.yaml
python scripts/interview.py next interview.yaml
python scripts/interview.py answer interview.yaml --question modality --value MRI
python scripts/interview.py confirm interview.yaml --request-out request.yaml
```

Pass arrays and booleans as JSON values, for example `--value '["whole_fetus"]'` and `--value true`. Prefer `single_base_with_conditional_modules`; use a scenario-specific template or template family only when the clinical question changes fields, measurements, classifications, or recommendations.

If the request is underspecified:

1. List materially different candidate scenarios.
2. Ask for the smallest decision that changes the template, or proceed with an explicitly recorded assumption when the user permits assumptions.
3. Do not use a generic template to conceal incompatible use cases.
4. Preserve answers, assumptions, revisions, and confirmation in `interview.yaml` so another agent or model can resume the same interview.

Validate a saved request with:

```bash
python scripts/validate_request.py request.yaml
```

### 2. Select LLM routes

Explicitly ask whether the user wants to select LLM providers/models. Record one of:

- `agent_default` (recommended when the user has no preference): use the current Codex, Claude Code, or other host Agent for semantic steps by applying the bundled prompt contracts directly;
- `single_provider`: use one configured provider/model for every semantic task;
- `per_task`: route individual tasks to different models for ablation.

Do not silently claim that a Python CLI inherited the host Agent model. `agent_default` means the host Agent performs the prompt step and saves contract-compatible JSON itself; provider-backed CLIs require `llm-config.yaml`. Record the host model identifier when exposed, otherwise record `agent_default/unknown` and note reduced reproducibility.

For `agent_default`, use up to four isolated host workers/subagents when the host supports them, but only for independent read-only search batches or nonoverlapping source/chunk extraction. Give each worker the request, its assigned raw artifact/chunks, and the relevant bundled prompt contract; do not give it an intended answer. Each worker writes a distinct batch result. The primary Agent validates and combines those artifacts, owns the canonical ledgers, performs reconciliation/compilation, and falls back to serial execution when workers are unavailable. Correctness must not depend on a proprietary worker feature.

The workflow uses an LLM for semantic query expansion, atomic evidence/observation extraction, coverage audit, verification, and concept normalization. Deterministic planning, privacy gates, graph statistics, compilation, validation, and rendering do not depend on one provider.

Show supported providers, endpoints, current example models, and required environment-variable names:

```bash
python scripts/configure_llm.py list
```

Create a configuration without storing a key, then export only the provider's key:

```bash
python scripts/configure_llm.py init --output llm-config.yaml --provider anthropic --model claude-sonnet-5
export ANTHROPIC_API_KEY='...'
python scripts/configure_llm.py check llm-config.yaml
```

For an ablation, route individual tasks to different models:

```bash
python scripts/configure_llm.py set-task llm-config.yaml --task search_planning --provider openai --model gpt-5-mini
python scripts/configure_llm.py set-task llm-config.yaml --task evidence_extraction --provider google_gemini --model gemini-3.6-flash
```

Available task routes are `search_planning`, `candidate_screening`, `evidence_extraction`, `evidence_coverage_audit`, `evidence_verification`, `claim_consolidation`, `evidence_reconciliation`, `observation_extraction`, `concept_normalization`, and `global_concept_normalization`. Provider/model/prompt versions and hashes are logged; prompt and response text are not logged by default. A remote provider may receive public sources and, by default, only de-identified clinical text. Identifiable clinical text is blocked unless policy is deliberately changed; prefer Ollama or vLLM for local PHI.

Read `assets/provider-registry.yaml`, `assets/llm-config.example.yaml`, and `assets/prompt-pack.yaml` when adding a provider or changing an extraction contract.

### 3. Build and execute a source plan

Read `references/source-hierarchy.md` and `references/search-execution.md`, then search every applicable source bucket. Start with official international and jurisdictional sources, then use selected peer-reviewed studies only to fill gaps or define research extensions. Keep broad candidate discovery separate from the small set of sources retained for evidence extraction.

The deterministic planner supplies mandatory coverage guards. The selected LLM then adds scenario synonyms, authority leads, targeted domains, exclusions, and nonredundant query variants, but cannot delete or rename a mandatory bucket:

```bash
python scripts/build_search_plan.py request.yaml --output search-plan.base.json
python scripts/expand_search_plan.py request.yaml --llm-config llm-config.yaml --output search-plan.json
python scripts/search_sources.py search-plan.json \
  --output-dir sources/<scenario>/search/discovery \
  --email researcher@example.org --max-workers 6
```

For `agent_default`, export the exact search-planning task and deterministic base plan, have the host Agent return only the contracted JSON, then apply it deterministically:

```bash
python scripts/expand_search_plan.py request.yaml \
  --prepare-only work/search-planning-task.json --output search-plan.base.json
python scripts/expand_search_plan.py request.yaml \
  --expansion-json work/search-planning-response.json --output search-plan.json
```

The executor searches PubMed, Europe PMC, and Crossref by default and enforces at most four query families per bucket, the top 25 results, and one page per backend-query for current plans. It records native ranks/counts/failures and deduplicates candidates by DOI, PMID, PMCID, and normalized title/year. Before screening, PubMed EFetch enriches ESummary records with abstracts. Reciprocal-rank fusion preserves five candidates per query family, then caps ordinary buckets at 60, template/method buckets at 80, and initial scholarly API candidates at 600 globally. Official-web, user-seed, institutional-library, and citation-chasing discoveries remain outside the scholarly cap. Audit both the pre-cap and capped pools; never silently truncate a user seed. The executor runs unique backend-query jobs concurrently while preserving per-backend rate limits, caches only successful jobs under `.query-cache`, and reuses identical queries shared by multiple buckets. Use `--refresh-cache` only when currentness requires a fresh database call, and use `--import-only` when importing official-web or citation results without touching scholarly APIs. OpenAlex is optional and requires `OPENALEX_API_KEY`; `NCBI_API_KEY` is optional. Use `SEARCH_CONTACT_EMAIL` instead of `--email` when preferred. Never save API keys in configuration or output files.

The executor also writes `official-web-queries.jsonl`. Its coverage matrix searches every preferred domain and every nonredundant query family at least once without creating a domain-by-query Cartesian product. The host Agent must execute those queries with its available web/search connectors because professional-society sites, regulator portals, guideline libraries, and subscription databases do not expose one portable public API. Verify each candidate on its primary issuing page. Export those results, citation-chasing results, or institutional-library results as the JSONL contract in `references/search-execution.md` and import them with `--external-results` so they enter the same deduplication and audit trail. Import one outcome for every official query with `--official-query-log`, including completed zero-result searches and failures; never fabricate a candidate to close the discovery gate.

Batch independent official-web queries up to the connector's supported request limit and run nonoverlapping batches concurrently when available. Still record one auditable outcome per manifest row; batching must not collapse queries or hide zero-result searches.

Search `structured_template_evidence` first and process its candidates before every other bucket. Two buckets explicitly answer “search for existing templates or similar work”:

- `structured_template_evidence`: existing professional, consensus, Delphi, multicenter, or implementation templates;
- `ai_template_methods`: direct AI/LLM schema or template induction, separately labeled from template population, restructuring, and image-to-report generation.

Do not treat LLM-proposed authority names as facts. Verify candidates on official or primary pages, record title/abstract/full-text screening decisions, and enforce the plan's paper limits. Do not assess saturation until the per-bucket candidate floor, three-backend attempt, official-domain pass, and backward/forward citation chasing requirements have been met or their shortfalls have been explicitly documented.

Before evidence extraction, perform exactly one high-recall title/abstract screening pass and resolve every capped row in `screening-ledger.csv` to `include` or `exclude`. Here `include` means retrieve the original source; `exclude` is allowed only for a clear mismatch visible in the supplied title/abstract. Missing or ambiguous abstracts default to `include` when relevance remains plausible. An excluded row requires a structured reason code and explanation; an included row requires preliminary canonical source type, authority tier, and currency status. The provider-backed runner makes one stateless request per batch containing only the fixed prompt, screening context, one channel, and at most 32 candidates. It never mixes official Web candidates with scholarly candidates in one batch and runs up to four independent requests concurrently:

```bash
python scripts/screen_candidates.py \
  --candidates sources/<scenario>/search/discovery/candidates.deduplicated.jsonl \
  --search-plan search-plan.json \
  --screening-ledger sources/<scenario>/search/discovery/screening-ledger.csv \
  --llm-config llm-config.yaml --batch-size 32 --max-workers 4
```

For `agent_default`, replace `--llm-config` with `--prepare-only work/screening-batches.jsonl --agent-model-id <exact-host-model-id>`. Give each manifest to a fresh isolated worker with no parent conversation history; its input is only the manifest's system prompt, search context, channel, candidates, run fingerprint, and output contract. Save each batch response as one JSONL object containing the echoed `screening_run_fingerprint` and `decisions`, then import it with `--decisions-jsonl ... --agent-model-id <same-id>`; a missing or stale fingerprint is rejected. The bundled prompt contains an explicit JSON output example. Do not send hundreds of candidates in one request or let a worker impose a batch quota. Both paths cache completed batches and store one run fingerprint over the prompt, exact model route, generation settings, and screening policy; a change to any of them automatically resets prior terminal decisions for rescreening.

Complete `source-index.yaml` after original-source verification. Record backward and forward citation attempts for every retained tier B-D source and every retained tier F source in that index; screening `include` alone never creates a citation seed. Re-import every citation discovery into the candidate pool and screen only the newly pending rows under the same ledger. Then create the hashed hard gate:

```bash
python scripts/finalize_search.py \
  --search-plan search-plan.json \
  --search-summary sources/<scenario>/search/discovery/search-summary.json \
  --candidates sources/<scenario>/search/discovery/candidates.deduplicated.jsonl \
  --screening-ledger sources/<scenario>/search/discovery/screening-ledger.csv \
  --official-queries sources/<scenario>/search/discovery/official-web-queries.jsonl \
  --source-index sources/<scenario>/source-index.yaml \
  --citation-ledger sources/<scenario>/search/citation-chasing-ledger.jsonl \
  --output sources/<scenario>/search/search-completion.json
```

Do not continue to compilation unless this command exits zero with `status: complete`. Never hand-author or edit `search-completion.json`; it binds the underlying artifacts by SHA-256.

Record title, issuing organization, publication date, version, jurisdiction, URL or DOI, access date, current/superseded status, source type, authority tier, language, and license status. Verify that a source has not been superseded.

Create a local source pack during discovery:

```text
sources/<scenario>/
├── source-index.yaml
├── primary/        # downloaded or user-provided originals
├── derived/        # page-located paraphrased evidence cards
└── search/         # query log, raw/deduplicated candidates, screening ledger, and download failures
```

Use only this canonical source index for both compilation and source-pack audit. Keep artifacts in top-level `source_artifacts`; never add `local_artifacts` to a source. Map every retained source to one screened-in candidate under top-level `source_selections`.

Download accessible originals. If an original cannot be downloaded, save a Markdown evidence card containing the exact query, bibliographic metadata, accessible abstract/full-text facts, URL, access date, download failure, and limitations. Never label an HTML error response as a PDF. Record SHA-256 hashes for saved originals.

Do not call a search exhaustive merely because many articles were found. Stop when the required source buckets are covered, high-authority field coverage stabilizes, and unresolved conflicts are recorded. Limit redundant papers as specified in `references/source-hierarchy.md`.

### 4. Extract evidence before synthesis

Read `references/evidence-workflow.md` and `references/algorithm.md`. Extract atomic evidence records independently from each source. Capture:

- section or field requirement;
- definition and data type;
- requiredness and activation condition;
- unit, allowed values, and measurement method;
- classification, staging, response, or recommendation rule;
- population, protocol, indication, and exclusions;
- source location and concise paraphrased rationale.

Do not merge sources during extraction. Distinguish explicit requirements from model inference. Store inferred items only as candidate or research-extension content. In schema 2.0, save every atomic record under `evidence_claims` and link fields with `evidence_claim_refs`; a broad source link alone is insufficient.

For complex anatomy, compile a recursive tree: anatomical system → structure → assessment → source-specific measurements or abnormality facets. Child keys are not limited to a universal list: include size, shape, content, signal, extent, composition, relationship, function, flow, enhancement, or any more specific key only when evidence or corpus observations support it. If a source says only “if abnormal, describe,” create an open conditional detail field rather than inventing facets. Convert supported conditions into executable `activation_rules`. Split measurements into value, unit, method, reference curve, context variable, and percentile only where the evidence supports each component.

The exact versioned prompts are in `assets/prompt-pack.yaml`; they are not hidden in a model. Convert a saved PDF/Markdown/text artifact into located chunks, then extract, audit source-unit coverage, and independently verify Claims:

```bash
python scripts/prepare_document.py sources/scenario/primary/source.pdf \
  --source-id source_id --artifact-id artifact_id --output work/source.chunks.jsonl
python scripts/extract_evidence.py work/source.chunks.jsonl --request request.yaml \
  --llm-config llm-config.yaml --coverage-audit --verify \
  --max-workers 4 --output work/source.claims.jsonl \
  --completion work/source.extraction-completion.json
```

The extractor sees one located chunk plus the scenario, two boundary-focused few-shot examples, and a JSON contract. It cannot use outside knowledge, must emit one claim per independently verifiable requirement, and marks every claim `explicit` or `inferred`. A second coverage pass inventories headings, rows, checkbox groups, units, laterality, qualifiers, conditions, footnotes, and exclusions; it writes a `*.coverage.jsonl` ledger and proposes only uncovered claims. The verifier then sees the original chunk again and can accept, revise, split, or reject. Each chunk retains this extraction -> coverage -> verification order, while independent chunks run concurrently. Successful chunk results are content-, prompt-, route-, and configuration-addressed under `.evidence-cache`; reruns resume completed chunks and write `*.performance.json`. Use `--refresh-cache` after changing source interpretation deliberately. These atomic claims are inputs to reconciliation, not automatic clinical truth.

For `agent_default`, never hand-write Claims directly. Export one isolated, fingerprinted task per located chunk, give each manifest to a fresh host worker with no conversation history, save one response object per task in JSONL, then import it through the same normalization, coverage, verification, and completion gates:

```bash
python scripts/extract_evidence.py work/source.chunks.jsonl --request request.yaml \
  --prepare-only work/source.extraction-tasks.jsonl \
  --agent-model-id <exact-host-model-id> --coverage-audit --verify \
  --output work/source.claims.jsonl
python scripts/extract_evidence.py work/source.chunks.jsonl --request request.yaml \
  --responses-jsonl work/source.extraction-responses.jsonl \
  --agent-model-id <same-host-model-id> --coverage-audit --verify \
  --output work/source.claims.jsonl \
  --completion work/source.extraction-completion.json
```

Each exported task contains the exact prompts, contracts, source chunk, isolation policy, fingerprints, and a concrete JSON response example. Import rejects missing chunks, stale prompt/model/chunk fingerprints, malformed claims, incomplete coverage, unreviewed claims, and any retained source that produced zero Claims. Keep the generated `*.coverage.jsonl`, `*.performance.json`, and `*.extraction-completion.json`; compilation and release validation require them. If a fully audited retained source has no reportable content, remove it from `source-index.yaml` and rerun `finalize_search.py` rather than fabricating a Claim.

After every retained source has a complete extraction artifact, consolidate synonymous cross-source Claims before tree planning. Raw Claims remain immutable. The consolidator performs safe exact grouping in code, then sends only ambiguous path/field-related semantic blocks to isolated LLM batches. A canonical Claim group may unite sources only when the atomic concept, data type, requiredness, scope, laterality, unit/value semantics, method, threshold, and activation condition are compatible. Conflicting or scope-dependent assertions remain separate groups linked by a conflict/variant record:

```bash
python scripts/consolidate_claims.py \
  --claims work/source-a.claims.jsonl work/source-b.claims.jsonl \
  --request request.yaml --llm-config llm-config.yaml \
  --batch-size 32 --max-workers 4 \
  --output work/canonical-claim-groups.jsonl
```

For `agent_default`, export isolated batches, give each manifest to a fresh worker with no conversation history, save one response object per batch, and import the fingerprinted responses:

```bash
python scripts/consolidate_claims.py \
  --claims work/source-a.claims.jsonl work/source-b.claims.jsonl \
  --request request.yaml --prepare-only work/claim-consolidation-tasks.jsonl \
  --agent-model-id <exact-host-model-id> \
  --output work/canonical-claim-groups.jsonl
python scripts/consolidate_claims.py \
  --claims work/source-a.claims.jsonl work/source-b.claims.jsonl \
  --request request.yaml --responses-jsonl work/claim-consolidation-responses.jsonl \
  --agent-model-id <same-host-model-id> \
  --output work/canonical-claim-groups.jsonl
```

Keep `canonical-claim-groups.claim-map.jsonl`, `canonical-claim-groups.conflicts.jsonl`, and `canonical-claim-groups.completion.json`. The completion artifact binds every raw Claim file, the semantic prompt/model fingerprint, the source-union groups, conflicts, and the one-to-one raw-Claim mapping. Never delete or overwrite the source-specific Claim files after consolidation.

### 5. Induce candidates from a local report corpus when available

User-provided hospital reports may be used after governance approval. De-identify before a remote LLM call, keep report IDs pseudonymous, and state `--privacy deidentified`; `--privacy contains_phi` is rejected by remote providers under the default policy.

Read `references/graph-induction-algorithm.md`, then run:

```bash
python scripts/induce_corpus_graph.py reports.jsonl --request request.yaml \
  --llm-config llm-config.yaml --output-dir corpus-induction --privacy deidentified
```

CSV and JSONL are supported. The default columns are `report_id` and `text`; pass `--text-columns findings impression` for split report columns. The output includes raw and normalized observation frames, `property-graph.json`, a validated candidate `template.yaml`, and rendered artifacts.

This is a deliberately independent comparison method: atomic observation frames → local normalization batches → one complete global consolidation pass → merge-group canonical signatures → report transaction/property graph → MDL field gain → bootstrap stability → conditional confidence/lift → deterministic section/anatomy/concept/facet tree. The global pass must map every candidate exactly once; `merge_group` participates in the final statistical signature. It does not call ASTAR. Every corpus-only field is `research_extension`; frequency never creates clinical authority.

### 6. Reconcile and compile

Read `references/compiler-contract.md`, apply the precedence and conflict rules in `references/evidence-workflow.md`, and preserve jurisdiction-dependent variants instead of forcing a false consensus. Do not draft canonical YAML directly from free-form reasoning. First create a bounded reconciliation plan, then compile it deterministically:

```bash
python scripts/compile_evidence_template.py \
  --request request.yaml \
  --source-index sources/scenario/source-index.yaml \
  --search-completion sources/scenario/search/search-completion.json \
  --claims work/source-a.claims.jsonl work/source-b.claims.jsonl \
  --extraction-completion work/source-a.extraction-completion.json work/source-b.extraction-completion.json \
  --claim-groups work/canonical-claim-groups.jsonl \
  --claim-conflicts work/canonical-claim-groups.conflicts.jsonl \
  --claim-consolidation-completion work/canonical-claim-groups.completion.json \
  --llm-config llm-config.yaml \
  --tree-plan-out tree-plan.json \
  --plan-out reconciliation-plan.json \
  --output template.yaml
```

The reconciliation model receives only a compact manifest of canonical Claim-group IDs, types, path hints, short definitions, scope/condition keys, and conflict links. It returns a flat `tree-plan.json` containing sections, structural nodes, parent IDs, and exactly one primary placement for every canonical Claim group. It does not repeat source metadata, excerpts, units, value sets, thresholds, or measurement methods. Code then retrieves full group/raw-Claim information by ID, expands every group back to all source-specific Claim IDs, hydrates the existing reconciliation plan, and compiles the canonical template.

For `agent_default`, first export one isolated tree-planning task, have a fresh host worker return only the supplied tree-plan contract, then import it with the same model ID:

```bash
python scripts/compile_evidence_template.py <same evidence inputs as above, without --llm-config> \
  --prepare-only work/tree-planning-task.json \
  --agent-model-id <exact-host-model-id> --output template.yaml
python scripts/compile_evidence_template.py <same evidence inputs> \
  --tree-plan tree-plan.json --agent-model-id <same-host-model-id> \
  --plan-out reconciliation-plan.json --output template.yaml
```

The tree-plan fingerprint changes with the prompt, exact model identity, request, canonical Claim groups, or conflict ledger. The compiler rejects stale plans. The legacy reviewed `--plan reconciliation-plan.json` route remains available for compatibility, but new builds use the consolidated Claim-group/tree-plan route. The compiler still accounts for every raw Claim and constructs the final provenance links, activation rules, conflicts, evidence ledger, and quality counts in code.

Compilation is incomplete if verified search and extraction completion artifacts, canonical `source_artifacts`, `source_selections`, atomic Claim semantics, `reconciliation-plan.json`, or `compilation-report.json` are absent. The compiler rejects incomplete or hash-mismatched search/extraction evidence, retained sources with zero extracted Claims or no field/field-conflict contribution, dropped atomic report-content Claims, and compatible multi-source Claims that do not share a leaf. Do not replace a failed compiler run with model-authored YAML. The release validator rejects schema 1.0, untyped containers, choices without value sets, quantities without measurement metadata/units, compound or unsupported narrative free-text leaves, atomic Claims mapped only to grouping parents, and multiple atomic candidate identities merged into one leaf.

Use these required usage classes:

- `clinical_core`: supported by authoritative reporting or procedure evidence;
- `research_extension`: useful for a defined research task but not established as routine reporting content;
- `workflow_metadata`: acquisition, provenance, communication, or research workflow data.

For Chinese output, read `references/localization-policy.md`. Use international content as the baseline and model Chinese guidance as an overlay. Do not treat literal translation as localization.

### 7. Validate and render

Run:

```bash
python scripts/validate_template.py template.yaml --report validation-report.json
python scripts/render_template.py template.yaml --output-dir rendered \
  --search-completion sources/<scenario>/search/search-completion.json
python scripts/audit_source_pack.py sources/<scenario>/source-index.yaml
python scripts/validate_template.py template.yaml --release \
  --search-completion sources/<scenario>/search/search-completion.json \
  --extraction-completion work/source.extraction-completion.json \
  --report release-validation-report.json
python scripts/self_test.py
```

Fix all validation errors. Warnings may remain only when documented in the template quality block or conflict log.

The renderer must produce:

- normalized `template.json`;
- one report template Markdown file per language;
- `field-dictionary.csv`;
- `evidence-matrix.csv`.
- `doctor-report-template.html`, a print-first A4 clinician report preview with a language selector, realistic form controls, explicit record-state selectors, and a clickable information/source panel on every field;
- `search-results.html`, a filterable audit view of candidate literature, screening decisions, retained sources, bucket coverage, official-Web queries, and citation chasing, rendered only from the verified search-completion artifacts.

For schema 2.0 it also renders nested depth, parent ID, anatomy path, laterality, and atomic claim IDs into the field dictionary/evidence matrix.

### 8. Apply release gates

Read `references/validation-rubric.md`. Do not call the package complete unless:

- schema and semantic validation pass;
- hashed search completion is `complete`, every candidate has a final screening decision, official queries are complete, and every required seed has backward/forward citation chasing;
- schema version is exactly 2.0 and both saved source artifacts and atomic evidence Claims are non-empty;
- every retained source has a complete hashed extraction ledger, at least one reviewed Claim, and at least one Claim used by a field or its conflict record;
- every raw Claim is mapped exactly once by a complete Claim-consolidation ledger, and every canonical Claim group is placed exactly once in the reviewed tree plan;
- every verified atomic report-content Claim is compiled to a typed leaf; none is discarded to reduce field count;
- `atomic_leaf_coverage` is 1.0 and `compound_leaf_fields` is 0;
- all clinical-core source references resolve;
- bilingual labels cover all fields when bilingual output is requested;
- unresolved conflicts are counted and visible;
- normal, abnormal, indeterminate, and incomplete-study cases can be represented;
- currentness and license status are recorded;
- clinical expert review remains explicitly pending or is documented as completed.

## Output package

Use this layout:

```text
<scenario>-template/
├── environment-report.json
├── request.yaml
├── search/search-completion.json
├── search/discovery/academic-cap-report.json
├── search/discovery/candidates.deduplicated.pre-cap.jsonl
├── search/discovery/screening-performance.json
├── source-index.yaml
├── work/source.claims.jsonl
├── work/source.coverage.jsonl
├── work/source.extraction-completion.json
├── work/canonical-claim-groups.jsonl
├── work/canonical-claim-groups.claim-map.jsonl
├── work/canonical-claim-groups.conflicts.jsonl
├── work/canonical-claim-groups.completion.json
├── tree-plan.json
├── reconciliation-plan.json
├── compilation-report.json
├── template.yaml
├── validation-report.json
├── rendered/
│   ├── template.json
│   ├── report-template.en.md
│   ├── report-template.zh-CN.md
│   ├── field-dictionary.csv
│   ├── evidence-matrix.csv
│   ├── doctor-report-template.html
│   └── search-results.html
└── work/*.performance.json plus source files, source index, and evidence cards
```

## Portability

Keep the core workflow, request contract, canonical schema, prompts, graph algorithm, and validators vendor-neutral. Treat `SKILL.md` and `agents/openai.yaml` as the Codex adapter. Claude Code or another agent can invoke the same Python CLIs and YAML/JSON contracts directly. Never make correctness depend on a hidden model-specific prompt or proprietary tool name.
