# Input contract

Define a reporting target as a modality/anatomy base template plus optional conditional profiles. A modality name alone is insufficient when it does not identify the anatomy, but do not force a separate template for every indication or disease.

## Template boundary principle

Prefer one base template for a stable examination family and reveal conditional modules progressively. Create a distinct profile or template only when the use case changes at least one of:

- required anatomical coverage;
- acquisition/procedure fields;
- measurement method or reference range;
- classification, staging, or response system;
- conclusion structure or sourced management recommendation;
- applicable population or jurisdictional rule.

A clinical indication that only changes which existing fields are emphasized does not justify a new template. A machine-readable schema may contain hundreds of conditional nodes while the clinical user interface shows only the relevant subset.

## Required properties

- `schema_version`: request-schema version.
- `scenario.modality`: one modality or hybrid modality, such as `CT`, `XR`, `MRI`, `US`, `PET`, `SPECT`, or `PET_CT`.
- `scenario.anatomy`: one or more examined regions.
- `scenario.clinical_intent`: use `general_assessment` for a base template; otherwise specify the question the profile must answer, such as screening, staging, treatment response, surveillance, or procedural guidance.
- `scenario.patient_population.age_group`: adult, pediatric, fetal, neonatal, or mixed.
- `localization.baseline`: normally `international`.
- `localization.output_languages`: BCP-47-like language tags.

Validate requests against `request.schema.json`.

For schema 1.1, record `template_architecture`, optional corpus availability/privacy, and the confirmed interview-state path.

Record `llm.mode` during the interview. Use `agent_default` when the user declines to choose; use `single_provider` or `per_task` only with explicit provider/model selections. The host Agent can execute bundled prompts directly, but standalone LLM scripts require an `llm-config.yaml` and never implicitly inherit the host model.

## Scope-changing properties

Resolve these when applicable:

- `tracer` for nuclear medicine and hybrid imaging;
- `protocol` and contrast use;
- `disease_context` when staging or scoring systems differ;
- `examination_phase`, such as baseline, interim response, end-of-treatment, or follow-up;
- sex- or pregnancy-dependent population constraints;
- jurisdictional overlays;
- whether recommendations are excluded, included only when sourced, or included from all evidence tiers.

## Underspecified input

Treat input as underspecified when two reasonable interpretations would activate different fields, value sets, thresholds, or management rules. Return candidate scenarios rather than silently blending them.

Example: `chest CT` may mean routine diagnostic CT, lung-cancer screening LDCT, pulmonary angiography, pulmonary-nodule surveillance, or ILD HRCT.

## Research defaults

Unless the user says otherwise:

- set purpose to research;
- include clinical-core fields;
- include research extensions only when their research context is defined;
- include management recommendations only when explicitly sourced;
- use international baseline plus the requested jurisdictional overlay;
- produce canonical YAML/JSON and Markdown renderings.
