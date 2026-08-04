# Search execution and audit contract

The discovery stage builds a deliberately broad candidate pool. A candidate is not an eligible source and is never promoted to `clinical_core` merely because several databases return it.

## Search channels

Use both channels for every applicable bucket:

1. **Official-web discovery** for regulations, professional-society standards, reporting systems, lexicons, and current versions. Execute every pending row in `official-web-queries.jsonl` with the Agent's web/search connector or an institutionally approved search service. Verify the result on the issuing organization's page.
2. **Scholarly-database discovery** for peer-reviewed template work, implementation studies, validation studies, and citations that lead back to authoritative sources.

The official-web manifest uses a coverage matrix rather than a Cartesian product: every preferred domain and every retained query family appears at least once. This reduces redundant connector calls while preserving both coverage dimensions.

The built-in no-key backends are PubMed, Europe PMC, and Crossref. OpenAlex is optional because its current API requires a free `OPENALEX_API_KEY`. `NCBI_API_KEY` is optional and raises the supported NCBI request rate; `SEARCH_CONTACT_EMAIL` enables NCBI/Crossref polite usage. Never store keys in the plan or output files.

API behavior follows the official documentation:

- NCBI E-utilities: <https://www.ncbi.nlm.nih.gov/books/NBK25501/>
- Crossref REST API: <https://www.crossref.org/documentation/retrieve-metadata/rest-api/>
- Europe PMC REST API: <https://europepmc.org/RestfulWebService>
- OpenAlex API: <https://developers.openalex.org/>

## Candidate-pool command

For `agent_default`, `expand_search_plan.py --prepare-only ... --output search-plan.base.json` exports the complete prompt task and `--expansion-json ... --output search-plan.json` applies the host response without a provider configuration. This keeps query expansion portable and prevents a CLI from pretending it inherited the host model.

```bash
python scripts/search_sources.py search-plan.json \
  --output-dir sources/<scenario>/search/discovery \
  --email researcher@example.org --max-workers 6
```

The default runs three backends, up to four query families per bucket, 25 results per page, and two pages. Unique backend-query jobs run concurrently while the shared client enforces each backend's request interval. Identical queries reused by multiple buckets execute once and retain every bucket/query-family provenance link. Successful jobs are cached under `OUTPUT_DIR/.query-cache`; transient failures are not cached. A rerun reuses cached jobs and preserves terminal screening decisions only while their candidate screening fingerprints remain unchanged. New title/abstract metadata resets that candidate to `pending`. Use `--refresh-cache` for a deliberate currentness refresh, `--import-only` to merge official/citation results without scholarly API calls, and `--no-cache` only for diagnostics.

Use `--page-size`, `--max-pages`, or `--max-queries-per-bucket` to increase recall deliberately. Use `--buckets` for a targeted rerun. Add `--backends openalex` only when `OPENALEX_API_KEY` is available; normally list it together with the three defaults rather than replacing them.

The command writes:

- `candidates.raw.jsonl`: every returned record with query/bucket/backend provenance;
- `candidates.deduplicated.jsonl`: DOI/PMID/PMCID/title-year deduplicated candidates;
- `query-log.jsonl`: query, backend, page, returned count, total hit count, timestamp, and error;
- `official-web-queries.jsonl`: mandatory official-domain searches awaiting Agent/connector execution;
- `screening-ledger.csv`: title/abstract/full-text screening scaffold with explicit exclusion reasons;
- `search-summary.json`: per-bucket recall-floor status. It never asserts clinical eligibility.

Each candidate also receives a non-exclusionary `screening_priority` and auditable signals so likely authority/template records are reviewed first. Priority never removes a candidate or closes a recall gate.

## Importing Agent or library results

Save connector, society-site, guideline-library, subscription-database, backward-citation, or forward-citation results as JSONL and rerun with `--external-results path.jsonl`. Each row requires `title`; supported optional keys are:

```json
{
  "title": "...",
  "authors": ["..."],
  "published_date": "2025-01-01",
  "doi": "10...",
  "pmid": "...",
  "pmcid": "...",
  "url": "https://...",
  "abstract": "...",
  "publication_type": "guideline",
  "bucket": "modality_or_procedure_standard",
  "backend": "official_web",
  "query": "site:example.org ...",
  "rank": 1
}
```

For an official-domain row to change from `pending_agent_or_search_connector` to `completed_imported`, set `backend` to `official_web` and copy the exact `bucket` and `query` from `official-web-queries.jsonl`.

Also save one audit row per executed official query and import it with `--official-query-log official-query-log.jsonl`. This is required for zero-result searches and failures; never fabricate a candidate merely to close the gate:

```json
{"bucket":"reporting_system_or_lexicon","query":"site:example.org ...","status":"completed","returned_count":0,"completed_at":"2026-08-03T12:00:00Z","error":null}
```

Allowed statuses are `completed` and `failed`. Copy the exact bucket and query from the generated manifest. A completed zero-result row closes execution of that query but may still require a documented bucket gap; a failed row remains an unresolved discovery shortfall.

NCBI-derived records remain subject to the [NCBI Disclaimer and Copyright Notice](https://www.ncbi.nlm.nih.gov/home/about/policies/). Abstracts and other source metadata may have additional rights; use them for local screening and do not assume they are freely redistributable.

Do not put copied proprietary template content into this file. Store metadata and a short paraphrased screening note only.

## Recall floor and stopping

Do not evaluate field saturation until all of the following are true for an applicable bucket:

- at least three nonredundant query families were executed;
- PubMed, Europe PMC, and Crossref were attempted, or a failure is recorded;
- the official-domain pass is completed for authority-bearing buckets;
- the bucket's `minimum_unique_candidates_before_gap_or_saturation` is reached, or the shortfall is explicitly documented after query broadening;
- backward and forward citation chasing was performed for every retained tier B-D seed and every uniquely useful tier F template-development study;
- deduplication and title/abstract screening are recorded.

The numeric floor is a search-quality guard, not a retention quota. Retain only nonredundant eligible sources under `source-hierarchy.md`; a bucket can have 100 candidates and only two retained authoritative sources.

## Screening and citation-chasing completion

Resolve every deduplicated candidate in `screening-ledger.csv`. Final `decision` values are only `include` or `exclude`; do not leave `pending` or `uncertain`. An excluded candidate requires `exclusion_reason`. An included candidate requires canonical `source_type_screen`, `authority_tier_screen` A-G, and `current_status_screen` (`current`, `superseded`, or `unknown`).

For provider-backed batch screening, run:

```bash
python scripts/screen_candidates.py \
  --candidates discovery/candidates.deduplicated.jsonl \
  --search-plan search-plan.json \
  --screening-ledger discovery/screening-ledger.csv \
  --llm-config llm-config.yaml --batch-size 32 --max-workers 4
```

The screening prompt is deliberately recall-preserving: unclear but plausible candidates are included for primary-page/full-text verification, while clear scope mismatches receive explicit exclusions. Inclusion is not retention and does not establish authority. The script processes only pending rows by default, stores completed batches in `.screening-cache`, writes `screening-performance.json`, and updates the ledger atomically.

For `agent_default`, export portable work batches:

```bash
python scripts/screen_candidates.py \
  --candidates discovery/candidates.deduplicated.jsonl \
  --search-plan search-plan.json \
  --screening-ledger discovery/screening-ledger.csv \
  --prepare-only screening-batches.jsonl
```

Apply the included system prompt and output contract with the host Agent, save one decision per candidate as JSONL, and import it with `--decisions-jsonl decisions.jsonl`. Do not collapse title/abstract screening, primary-page verification, and final source retention into one decision.

Record one JSONL row for every included tier B-D or tier F seed in `citation-chasing-ledger.jsonl`:

```json
{
  "seed_candidate_id": "candidate_0123456789abcdef",
  "backward_status": "completed",
  "forward_status": "completed",
  "backward_method": "publisher_reference_list",
  "forward_method": "europe_pmc_citations",
  "backward_query": "doi:10.xxxx/example references",
  "forward_query": "doi:10.xxxx/example citations",
  "backward_returned_count": 1,
  "forward_returned_count": 0,
  "backward_candidate_ids": ["candidate_1111111111111111"],
  "forward_candidate_ids": [],
  "completed_at": "2026-08-04T12:00:00Z",
  "notes": "References and citing records checked."
}
```

Allowed terminal statuses are `completed` and `documented_unavailable`; the latter requires a note explaining the inaccessible service or missing citation graph. Each direction also requires the method/service, exact query or seed identifier, returned count, candidate IDs, and completion time. Import every discovered record through `--external-results` with `backend` set to `backward_citation` or `forward_citation`, rerun deduplication, and screen the resulting candidate ID. A citation-discovered ID absent from the hashed candidate pool or screening ledger blocks completion.

Finalize only after rerunning search execution with all official-query outcomes and citation discoveries imported:

```bash
python scripts/finalize_search.py \
  --search-plan search-plan.json \
  --search-summary discovery/search-summary.json \
  --candidates discovery/candidates.deduplicated.jsonl \
  --screening-ledger discovery/screening-ledger.csv \
  --official-queries discovery/official-web-queries.jsonl \
  --citation-ledger citation-chasing-ledger.jsonl \
  --output search-completion.json
```

`search-completion.json` hashes all six inputs. It is `complete` only when bucket targets, candidate screening, included-source classification, official queries, required citation chasing, and screening of citation discoveries all pass. Never edit it manually; regenerate it when any underlying artifact changes.

## Query broadening ladder

When a bucket is below its floor, broaden one dimension at a time and log the change:

1. remove version/year terms;
2. replace a named reporting system with generic report/template/data-element terms;
3. add spelling variants, acronyms, controlled vocabulary, and translated terms;
4. separate modality, anatomy, disease, and intent into OR synonym groups;
5. search candidate authority names and their official domains;
6. search titles and references of known seed sources;
7. search a second language or jurisdiction when within scope.

Do not broaden away the scenario boundary. Screening/diagnostic, adult/pediatric, incidental/screening, tracer, protocol, and jurisdiction distinctions must remain auditable.
