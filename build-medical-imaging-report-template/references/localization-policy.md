# International baseline and Chinese localization

Keep clinical concepts and field IDs independent of display language. Build the international baseline first, then apply the `zh-CN` overlay.

## International baseline

- Use stable English IDs in `lower_snake_case` with dot-separated namespaces.
- Prefer international multi-society guidance and recognized terminology standards.
- Store measurements in a canonical unit and document accepted display conversions.
- Record the exact version of classifications and coding systems.

## Chinese overlay

Search sources in this order:

1. Chinese laws, National Health Commission requirements, and national quality-control indicators;
2. Chinese Medical Association and relevant specialty branches;
3. national or sector standards and formally issued expert consensus;
4. provincial standards when the selected jurisdiction matches;
5. peer-reviewed Chinese template or implementation studies.

For every field:

- provide a professional Chinese label, not a literal word-for-word translation;
- preserve the same field ID and data semantics;
- store common Chinese synonyms separately when useful for NLP;
- flag differences in requiredness, measurement, or recommendations as localization variants;
- cite Chinese evidence for China-specific changes.

Use `localization_status` conceptually as:

- `aligned`: translation only; semantics match the baseline;
- `extended`: China overlay adds a field or constraint;
- `divergent`: valid local and international rules differ;
- `unverified`: translation or local applicability still requires expert review.

Do not translate proprietary standardized phrases unless reuse is permitted. Paraphrase or link when permission is unclear.
