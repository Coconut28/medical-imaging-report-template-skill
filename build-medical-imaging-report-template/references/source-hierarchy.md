# Source hierarchy and selection

Search by evidence role. Do not let a terminology or exchange standard decide clinical content, and do not let a single-center template establish a medical threshold.

## Authority tiers

| Tier | Source class | Use |
|---|---|---|
| A | Law, regulation, national quality or accreditation requirement | Mandatory local content and communication obligations |
| B | Current official reporting system, professional-society template, endorsed consensus | Report organization, terminology, assessment categories |
| C | Modality, examination, or procedure standard | Technique, preparation, materials, quality, limitations |
| D | Disease, staging, response, and management guideline | Measurements, classifications, conditional recommendations |
| E | Terminology and interoperability standard | Codes, identifiers, units, data exchange |
| F | Peer-reviewed structured-reporting or template-development study | Research extensions, usability, gap filling |
| G | Local template or documented expert opinion | Local workflow; never sole authority for thresholds |

## Required source buckets

For each scenario, search the applicable buckets:

1. report-wide communication and content requirements;
2. modality or procedure standard;
3. anatomy, disease, or clinical-intent guideline;
4. applicable reporting/data system or lexicon;
5. staging, response, or management criteria;
6. terminology and interoperability standards;
7. jurisdictional sources;
8. structured-report template evidence when authoritative sources leave a gap.
9. AI template-method evidence, separated into direct template induction and adjacent template population/restructuring.

Mark a bucket `not_applicable` with a reason rather than omitting it silently.

## Selection rules

Prefer sources with all of the following:

- official issuing body or transparent expert-consensus method;
- direct specificity to the scenario;
- current version and explicit publication date;
- extractable requirements or data elements;
- stable URL, DOI, or archived document;
- known reuse or quotation terms.

Use peer-reviewed papers sparingly:

- retain at most three papers for one unresolved content gap;
- prefer multicenter, Delphi, formal consensus, or validated implementation studies;
- exclude narrative commentary without extractable fields;
- exclude redundant single-center templates after field saturation;
- classify novel variables as `research_extension` unless an authoritative source supports routine use.
- for AI methods, retain one or two direct induction papers if available and at most three nonredundant adjacent papers that add a distinct mechanism (conditional decoding, cross-language extraction, or evaluation); do not count report generation papers as template induction.

## Stop rule

Call discovery coverage-complete, not exhaustive, when:

1. the discovery floor in `search-execution.md` has been met, or every shortfall is documented after query broadening;
2. every applicable required bucket has a current source or a documented gap;
3. two successive eligible sources add no new clinical-core field or rule;
4. every candidate clinical-core field has provenance;
5. supersession and license checks are recorded;
6. remaining disagreements are represented in the conflict log.

Do not apply the two-source saturation rule to the first few hand-selected sources. Candidate discovery, deduplication, title/abstract screening, official-domain searching, and citation chasing must occur first. Candidate counts are recall metrics; they are not retention quotas and do not weaken the paper limits below.

## Source hygiene

- Record the accessed version, not only a landing page.
- Check whether a repository mixes reviewed and user-contributed templates.
- Keep a superseded source only when needed to explain a version transition.
- Paraphrase source requirements. Never copy a proprietary template wholesale.
- Mark paywalled or inaccessible full text; do not infer unseen details from an abstract.
