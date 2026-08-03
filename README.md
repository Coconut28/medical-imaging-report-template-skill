# Medical Imaging Report Template Skill

An evidence-first, provider-neutral Agent Skill for building research-grade standardized structured medical imaging report template packages. It supports radiography, CT, MRI, ultrasound, PET, SPECT, and hybrid imaging scenarios.

The Skill produces one canonical YAML template and derives JSON, bilingual Markdown, field dictionaries, evidence matrices, validation reports, and a clinician-facing HTML preview with field-level provenance.

## Safety boundary

This project is for research and expert review only. It is not a medical device, does not perform autonomous diagnosis, and must not be used for unreviewed clinical deployment. Every generated package keeps clinical expert review explicitly pending unless a qualified reviewer documents completion.

The repository does not redistribute source guidelines, proprietary templates, patient reports, or example evidence packs. Users are responsible for lawful access to source material and for complying with its licence terms.

## Install in Codex

Ask Codex to install the Skill from this repository:

```text
Install the Skill from Coconut28/medical-imaging-report-template-skill at path build-medical-imaging-report-template.
```

Or run the bundled Codex installer directly:

```bash
python3 ~/.codex/skills/.system/skill-installer/scripts/install-skill-from-github.py \
  --repo Coconut28/medical-imaging-report-template-skill \
  --path build-medical-imaging-report-template
```

The installer refuses to overwrite an existing Skill directory. Remove or rename an older installation only after preserving any local modifications.

## Environment preflight

The preflight is read-only and never installs software:

```bash
cd build-medical-imaging-report-template
python3 scripts/preflight.py --output environment-report.json
```

It checks Python, package versions, PDF text extraction, active environments, and available Conda/Mamba/venv-style managers. When dependencies are missing, the Agent must show the proposed target environment and obtain explicit user authorization before installing anything.

Core Python requirements are listed in `build-medical-imaging-report-template/requirements.txt`. PDF ingestion additionally requires `pdftotext` from Poppler.

## Use

After installation, start a new Codex turn with a concrete imaging scenario:

```text
Use $build-medical-imaging-report-template to build an evidence-traceable bilingual structured report template for adult low-dose CT lung cancer screening.
```

The workflow first resolves modality, anatomy, clinical intent, population, protocol, jurisdiction, language, and model-routing choices. It then plans and executes evidence discovery, extracts atomic Claims, reconciles them through a bounded plan, compiles the canonical template deterministically, validates it, and renders the final package.

Release validation is schema-2.0-only. It rejects legacy source-only templates, compound free-text fields that hide enumerated anatomy or measurements, choices without value sets, quantities without units/measurement metadata, and atomic evidence that does not resolve to typed leaf fields.

Candidate discovery can run directly across PubMed, Europe PMC, and Crossref, with optional keyed OpenAlex access. It paginates results, records query-level counts and failures, deduplicates DOI/PMID/PMCID/title matches, creates a screening ledger, and emits a separate official-site query manifest for the host Agent or an institutional search connector. Broad discovery does not weaken the authority hierarchy or the small final retention limits.

## Validate

The offline self-test generates only temporary synthetic fixtures; it does not require bundled examples or network access:

```bash
cd build-medical-imaging-report-template
python3 scripts/self_test.py
python3 ~/.codex/skills/.system/skill-creator/scripts/quick_validate.py .
```

## Licence

Project-authored code and documentation are licensed under Apache-2.0. Medical standards, guidelines, terminology systems, templates, and other evidence retrieved by users remain subject to their original terms.
