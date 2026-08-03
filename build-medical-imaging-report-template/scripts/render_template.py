#!/usr/bin/env python3
"""Render validated canonical YAML/JSON into human and tabular artifacts."""

from __future__ import annotations

import argparse
import csv
import html
import io
import json
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple

from _common import load_data, write_json
from validate_template import validate_template


def localized(node: Dict[str, str], language: str) -> str:
    return node.get(language) or node.get("en") or next(iter(node.values()))


def walk_fields(
    fields: List[Dict[str, Any]],
    parent_id: Optional[str] = None,
    depth: int = 0,
) -> Iterator[Tuple[Optional[str], int, Dict[str, Any]]]:
    for field in fields:
        yield parent_id, depth, field
        yield from walk_fields(field.get("components", []), field["id"], depth + 1)


def render_markdown(data: Dict[str, Any], language: str) -> str:
    metadata = data["template_metadata"]
    scenario = data["scenario"]
    lines = [
        f"# {localized(metadata['title'], language)}",
        "",
        f"> {localized(metadata['disclaimer'], language)}",
        "",
        f"- Template ID: `{metadata['template_id']}`",
        f"- Version: `{metadata['version']}`",
        f"- Modality: `{scenario['modality']}`",
        f"- Clinical intent: `{scenario['clinical_intent']}`",
        f"- Status: `{metadata['status']}`",
        "",
    ]
    for section in sorted(data["sections"], key=lambda item: item["order"]):
        lines.extend([f"## {localized(section['labels'], language)}", ""])
        if section.get("description"):
            lines.extend([localized(section["description"], language), ""])
        for _, depth, field in walk_fields(section["fields"]):
            if field["rendering"]["style"] == "hidden":
                continue
            label = localized(field["labels"], language)
            metadata_parts = [field["requiredness"], field["usage_class"], field["data_type"]]
            if field.get("unit"):
                metadata_parts.append(field["unit"])
            indent = "  " * depth
            lines.append(f"{indent}- **{label}** (`{field['id']}`): `{{{{ {field['id']} }}}}`")
            lines.append(f"{indent}  - {'; '.join(metadata_parts)}")
            if field.get("condition"):
                lines.append(f"{indent}  - Condition: `{field['condition']}`")
            if field.get("anatomy_path"):
                lines.append(f"{indent}  - Anatomy: {' > '.join(field['anatomy_path'])}")
            if field.get("measurement"):
                measurement = field["measurement"]
                parts = [measurement["quantity_kind"]]
                if measurement.get("canonical_unit"):
                    parts.append(measurement["canonical_unit"])
                if measurement.get("percentile_supported"):
                    parts.append("percentile")
                if measurement.get("reference_curve_required"):
                    parts.append("reference-curve required")
                lines.append(f"{indent}  - Measurement: {'; '.join(parts)}")
            if field.get("value_set"):
                values = ", ".join(
                    f"{item['code']}={localized(item['display'], language)}"
                    for item in field["value_set"]
                )
                lines.append(f"{indent}  - Values: {values}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def h(value: Any) -> str:
    return html.escape(str(value), quote=True)


def field_evidence_html(
    data: Dict[str, Any],
    field: Dict[str, Any],
    language: str,
) -> str:
    source_by_id = {source["source_id"]: source for source in data["sources"]}
    claim_by_id = {claim["claim_id"]: claim for claim in data.get("evidence_claims", [])}
    items: List[str] = []
    claim_ids = field.get("evidence_claim_refs", [])
    for claim_id in claim_ids:
        claim = claim_by_id[claim_id]
        source = source_by_id[claim["source_id"]]
        url = source.get("url", "")
        source_title = h(source["title"])
        source_link = (
            f'<a href="{h(url)}" target="_blank" rel="noopener noreferrer">{source_title}</a>'
            if url.startswith(("http://", "https://"))
            else f"<span>{source_title}</span>"
        )
        candidate = ".".join([
            *claim.get("candidate_path", []), claim.get("candidate_field", "")
        ]).strip(".")
        semantic_parts = [
            item for item in (
                f"candidate {candidate}" if candidate else "",
                f"type {claim.get('data_type')}" if claim.get("data_type") else "",
                f"unit {claim.get('unit')}" if claim.get("unit") else "",
                f"values {', '.join(claim.get('allowed_values', []))}" if claim.get("allowed_values") else "",
                f"threshold {claim.get('threshold')}" if claim.get("threshold") else "",
            ) if item
        ]
        semantic_html = (
            f'<div class="evidence-semantic">{h(" · ".join(semantic_parts))}</div>'
            if semantic_parts else ""
        )
        items.append(
            '<article class="evidence-card">'
            f'<div class="evidence-source">{source_link}</div>'
            f'<div>{h(source["organization"])} · Tier {h(source["authority_tier"])}'
            f'{" · " + h(source.get("version")) if source.get("version") else ""}</div>'
            f'<div class="evidence-locator">{h(claim["locator"])}</div>'
            f'<p>{h(claim["paraphrase"])}</p>'
            f'{semantic_html}'
            f'<div class="evidence-meta">Claim {h(claim_id)} · {h(claim["extraction_mode"])} · '
            f'{h(claim["review_status"])} · confidence {h(claim["confidence"])}</div>'
            '</article>'
        )
    if not claim_ids:
        for ref in field["source_refs"]:
            source = source_by_id[ref["source_id"]]
            url = source.get("url", "")
            source_title = h(source["title"])
            source_link = (
                f'<a href="{h(url)}" target="_blank" rel="noopener noreferrer">{source_title}</a>'
                if url.startswith(("http://", "https://"))
                else f"<span>{source_title}</span>"
            )
            items.append(
                '<article class="evidence-card legacy">'
                f'<div class="evidence-source">{source_link}</div>'
                f'<div>{h(source["organization"])} · Tier {h(source["authority_tier"])}</div>'
                f'<div class="evidence-locator">{h(ref.get("locator", "No atomic locator"))}</div>'
                '<p>Legacy source-level reference; no atomic claim is available.</p>'
                '</article>'
            )
    for conflict in data.get("conflicts", []):
        if field["id"] not in conflict["field_ids"]:
            continue
        conflict_claims = [
            claim_by_id[claim_id]
            for claim_id in conflict.get("claim_ids", [])
            if claim_id in claim_by_id
        ]
        source_labels = [
            f"{source_by_id[source_id]['organization']}: {source_by_id[source_id]['title']}"
            for source_id in conflict["source_refs"]
        ]
        conflict_label = "证据冲突" if language == "zh-CN" else "Evidence conflict"
        rationale_label = "裁决理由" if language == "zh-CN" else "Rationale"
        claims_label = "证据声明" if language == "zh-CN" else "Claims"
        items.append(
            '<article class="evidence-card conflict-card">'
            f'<div class="evidence-source">{h(conflict_label)} {h(conflict["conflict_id"])} · {h(conflict["resolution"])}</div>'
            f'<p>{h(conflict["issue"])}</p><p><strong>{h(rationale_label)}:</strong> {h(conflict["rationale"])}</p>'
            f'<div class="evidence-locator">{h(" | ".join(source_labels))}</div>'
            f'<div class="evidence-meta">{h(claims_label)}: {h(", ".join(claim["claim_id"] for claim in conflict_claims))}</div>'
            '</article>'
        )
    count = len(items)
    trace_label = "查看字段依据" if language == "zh-CN" else "Trace field evidence"
    return (
        '<details class="evidence-trace">'
        f'<summary>{h(trace_label)} <span class="count">{count}</span></summary>'
        + "".join(items)
        + "</details>"
    )


def render_value_control(field: Dict[str, Any], language: str) -> str:
    field_id = h(field["id"])
    select_prompt = "请选择" if language == "zh-CN" else "Select"
    data_type = field["data_type"]
    if data_type in {"object", "array"} and field.get("components"):
        return ""
    if field.get("value_set"):
        if data_type == "multichoice":
            return '<div class="choice-grid">' + "".join(
                f'<label><input type="checkbox" name="{field_id}" value="{h(item["code"])}"> '
                f'{h(localized(item["display"], language))}</label>'
                for item in field["value_set"]
            ) + "</div>"
        return (
            f'<select name="{field_id}"><option value="">{h(select_prompt)}</option>'
            + "".join(
                f'<option value="{h(item["code"])}">{h(localized(item["display"], language))}</option>'
                for item in field["value_set"]
            )
            + "</select>"
        )
    if data_type == "boolean":
        choices = [("true", "是" if language == "zh-CN" else "Yes"), ("false", "否" if language == "zh-CN" else "No")]
        return f'<select name="{field_id}"><option value="">{h(select_prompt)}</option>' + "".join(
            f'<option value="{value}">{h(label)}</option>' for value, label in choices
        ) + "</select>"
    if data_type == "text":
        return f'<textarea name="{field_id}" rows="3"></textarea>'
    input_type = {
        "integer": "number", "decimal": "number", "quantity": "number",
        "date": "date", "datetime": "datetime-local",
    }.get(data_type, "text")
    step = ' step="any"' if data_type in {"decimal", "quantity"} else ""
    unit = f'<span class="unit">{h(field["unit"])}</span>' if field.get("unit") else ""
    return f'<div class="input-with-unit"><input type="{input_type}" name="{field_id}"{step}>{unit}</div>'


def render_doctor_field(
    data: Dict[str, Any],
    field: Dict[str, Any],
    language: str,
    depth: int = 0,
) -> str:
    label = localized(field["labels"], language)
    definition = localized(field["definition"], language)
    required_label = {
        "required": "必填" if language == "zh-CN" else "Required",
        "recommended": "建议" if language == "zh-CN" else "Recommended",
        "conditional": "条件" if language == "zh-CN" else "Conditional",
        "optional": "可选" if language == "zh-CN" else "Optional",
        "prohibited": "禁用" if language == "zh-CN" else "Prohibited",
    }[field["requiredness"]]
    states_label = "记录状态" if language == "zh-CN" else "Record state"
    condition_label = "显示条件" if language == "zh-CN" else "Activation"
    state_select = (
        f'<label class="state-control"><span>{states_label}</span><select name="{h(field["id"])}.__state">'
        '<option value=""></option>'
        + "".join(f'<option value="{h(state)}">{h(state)}</option>' for state in field["allowed_states"])
        + "</select></label>"
    )
    children = "".join(render_doctor_field(data, child, language, depth + 1) for child in field.get("components", []))
    control = render_value_control(field, language)
    body = (
        f'<div class="field-head"><div><label class="field-label">{h(label)}</label>'
        f'<span class="badge {h(field["requiredness"])}">{h(required_label)}</span></div>'
        f'<p class="definition">{h(definition)}</p></div>'
        f'<div class="field-controls">{control}{state_select}</div>'
        + (f'<div class="condition"><strong>{h(condition_label)}:</strong> <code>{h(field["condition"])}</code></div>' if field.get("condition") else "")
        + field_evidence_html(data, field, language)
        + (f'<div class="children">{children}</div>' if children else "")
    )
    return f'<section class="doctor-field depth-{depth}" data-field-id="{h(field["id"])}">{body}</section>'


def render_doctor_html(data: Dict[str, Any]) -> str:
    metadata = data["template_metadata"]
    languages = data["languages"]
    views = []
    for language in languages:
        section_html = []
        for section in sorted(data["sections"], key=lambda item: item["order"]):
            fields = "".join(render_doctor_field(data, field, language) for field in section["fields"] if field["rendering"]["style"] != "hidden")
            description = f'<p class="section-description">{h(localized(section["description"], language))}</p>' if section.get("description") else ""
            section_html.append(
                f'<section class="report-section"><h2>{h(localized(section["labels"], language))}</h2>{description}{fields}</section>'
            )
        views.append(
            f'<main class="language-view" data-language="{h(language)}">'
            f'<header class="report-header"><h1>{h(localized(metadata["title"], language))}</h1>'
            f'<p>{h(localized(metadata["disclaimer"], language))}</p>'
            f'<div class="meta">{h(metadata["template_id"])} · v{h(metadata["version"])} · {h(data["scenario"]["modality"])}</div></header>'
            + "".join(section_html)
            + "</main>"
        )
    language_options = "".join(f'<option value="{h(language)}">{h(language)}</option>' for language in languages)
    return """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>""" + h(localized(metadata["title"], languages[0])) + """</title>
<style>
:root{--ink:#172033;--muted:#667085;--line:#d9e0ea;--paper:#fff;--bg:#eef3f8;--brand:#175cd3;--brand-soft:#eff8ff;--warn:#b54708}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif}
.toolbar{position:sticky;top:0;z-index:20;display:flex;justify-content:space-between;align-items:center;padding:10px max(18px,calc((100vw - 1060px)/2));background:#101828;color:#fff;box-shadow:0 2px 8px #0003}.toolbar strong{letter-spacing:.02em}.toolbar select{width:auto;min-width:110px}
.language-view{max-width:1060px;margin:24px auto;padding:0 18px 64px}.language-view[hidden]{display:none}.report-header,.report-section{background:var(--paper);border:1px solid var(--line);border-radius:14px;box-shadow:0 3px 12px #1622380a}.report-header{padding:24px 28px;border-top:5px solid var(--brand)}h1{margin:0 0 8px;font-size:25px}.report-header p{margin:6px 0;color:var(--warn)}.meta{color:var(--muted);font-size:13px}.report-section{margin-top:18px;padding:20px 24px}.report-section>h2{margin:0 -24px 16px;padding:0 24px 12px;border-bottom:1px solid var(--line);font-size:20px}.section-description,.definition{color:var(--muted)}
.doctor-field{padding:15px 0;border-top:1px solid #edf0f4}.doctor-field:first-of-type{border-top:0}.doctor-field.depth-1,.doctor-field.depth-2,.doctor-field.depth-3{margin:12px 0 0 18px;padding-left:16px;border-left:3px solid #d8e7ff}.field-head{display:flex;justify-content:space-between;gap:14px}.field-label{font-weight:650;font-size:16px}.definition{margin:4px 0 0;font-size:13px}.badge{display:inline-block;margin-left:8px;padding:2px 7px;border-radius:99px;background:#f2f4f7;color:#475467;font-size:11px}.badge.required{background:#fee4e2;color:#b42318}.badge.recommended{background:#eaf2ff;color:#175cd3}.badge.conditional{background:#fff4e5;color:#b54708}
.field-controls{display:grid;grid-template-columns:minmax(240px,1fr) minmax(150px,220px);gap:12px;margin-top:10px}input,select,textarea{width:100%;padding:9px 10px;border:1px solid #b9c4d1;border-radius:8px;background:#fff;color:var(--ink);font:inherit}textarea{resize:vertical}.state-control{display:grid;grid-template-columns:1fr;gap:3px;color:var(--muted);font-size:12px}.input-with-unit{display:flex;align-items:center;gap:8px}.unit{min-width:36px;font-weight:600}.choice-grid{display:flex;flex-wrap:wrap;gap:8px 16px}.choice-grid label{white-space:nowrap}.choice-grid input{width:auto}.condition{margin-top:8px;color:#6b4f1d;font-size:12px}.condition code{white-space:normal}
.evidence-trace{margin-top:9px;border-radius:8px;background:var(--brand-soft);font-size:12px}.evidence-trace summary{cursor:pointer;padding:8px 10px;color:#1849a9;font-weight:650}.count{display:inline-grid;place-items:center;min-width:20px;height:20px;margin-left:5px;border-radius:99px;background:#d1e9ff}.evidence-card{margin:0 10px 10px;padding:10px;border:1px solid #b2ddff;border-radius:8px;background:#fff}.evidence-card p{margin:6px 0}.evidence-source{font-weight:650}.evidence-locator,.evidence-meta{color:var(--muted)}.legacy{border-color:#fedf89;background:#fffcf5}.conflict-card{border-color:#fdb7ad;background:#fff5f3}.children{margin-top:8px}
@media(max-width:700px){.field-controls{grid-template-columns:1fr}.language-view{padding:0 10px 40px}.report-section{padding:16px}.report-section>h2{margin-left:-16px;margin-right:-16px;padding-left:16px;padding-right:16px}.field-head{display:block}}
@media print{body{background:#fff}.toolbar{display:none}.language-view{max-width:none;margin:0;padding:0}.report-header,.report-section{box-shadow:none;break-inside:avoid}.evidence-trace:not([open]){display:none}}
</style>
</head>
<body>
<div class="toolbar"><strong>Clinical template preview · research_only</strong><label>Language <select id="language-select">""" + language_options + """</select></label></div>
""" + "".join(views) + """
<script>
const selector=document.getElementById('language-select');
function showLanguage(value){document.querySelectorAll('.language-view').forEach(view=>view.hidden=view.dataset.language!==value);document.documentElement.lang=value;}
selector.addEventListener('change',()=>showLanguage(selector.value));showLanguage(selector.value);
</script>
</body>
</html>
"""


def csv_text(rows: Iterable[Dict[str, Any]], columns: List[str]) -> str:
    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=columns, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return output.getvalue()


def field_rows(data: Dict[str, Any]) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    languages = data["languages"]
    for section in sorted(data["sections"], key=lambda item: item["order"]):
        for parent_id, depth, field in walk_fields(section["fields"]):
            row: Dict[str, Any] = {
                "section_id": section["id"],
                "parent_id": parent_id or "",
                "depth": depth,
                "field_id": field["id"],
                "usage_class": field["usage_class"],
                "requiredness": field["requiredness"],
                "condition": field.get("condition", ""),
                "data_type": field["data_type"],
                "cardinality": field["cardinality"],
                "unit": field.get("unit", ""),
                "anatomy_path": " > ".join(field.get("anatomy_path", [])),
                "laterality": field.get("laterality", ""),
                "allowed_states": "|".join(field["allowed_states"]),
                "value_set_codes": "|".join(item["code"] for item in field.get("value_set", [])),
                "source_ids": "|".join(ref["source_id"] for ref in field["source_refs"]),
                "evidence_claim_ids": "|".join(field.get("evidence_claim_refs", [])),
                "localization_status": field.get("localization_status", ""),
            }
            for language in languages:
                row[f"label_{language}"] = localized(field["labels"], language)
                row[f"definition_{language}"] = localized(field["definition"], language)
            rows.append(row)
    return rows


def evidence_rows(data: Dict[str, Any]) -> List[Dict[str, Any]]:
    source_by_id = {source["source_id"]: source for source in data["sources"]}
    claim_by_id = {claim["claim_id"]: claim for claim in data.get("evidence_claims", [])}
    rows: List[Dict[str, Any]] = []
    for section in data["sections"]:
        for _, _, field in walk_fields(section["fields"]):
            claim_refs = field.get("evidence_claim_refs", [])
            for claim_id in claim_refs:
                claim = claim_by_id[claim_id]
                source = source_by_id[claim["source_id"]]
                rows.append(
                    {
                        "field_id": field["id"],
                        "usage_class": field["usage_class"],
                        "claim_id": claim_id,
                        "extraction_mode": claim["extraction_mode"],
                        "claim_type": claim["claim_type"],
                        "candidate_path": " > ".join(claim.get("candidate_path", [])),
                        "candidate_field": claim.get("candidate_field", ""),
                        "claim_data_type": claim.get("data_type", ""),
                        "claim_unit": claim.get("unit", ""),
                        "claim_allowed_values": "|".join(claim.get("allowed_values", [])),
                        "claim_threshold": claim.get("threshold", ""),
                        "source_id": source["source_id"],
                        "authority_tier": source["authority_tier"],
                        "source_type": source["source_type"],
                        "support": claim["requirement_level"],
                        "locator": claim["locator"],
                        "note": claim["paraphrase"],
                        "title": source["title"],
                        "organization": source["organization"],
                        "version": source.get("version", ""),
                        "url": source["url"],
                    }
                )
            if claim_refs:
                continue
            for ref in field["source_refs"]:
                source = source_by_id[ref["source_id"]]
                rows.append(
                    {
                        "field_id": field["id"],
                        "usage_class": field["usage_class"],
                        "claim_id": "",
                        "extraction_mode": "",
                        "claim_type": "",
                        "candidate_path": "",
                        "candidate_field": "",
                        "claim_data_type": "",
                        "claim_unit": "",
                        "claim_allowed_values": "",
                        "claim_threshold": "",
                        "source_id": source["source_id"],
                        "authority_tier": source["authority_tier"],
                        "source_type": source["source_type"],
                        "support": ref["support"],
                        "locator": ref.get("locator", ""),
                        "note": ref.get("note", ""),
                        "title": source["title"],
                        "organization": source["organization"],
                        "version": source.get("version", ""),
                        "url": source["url"],
                    }
                )
    return rows


def render_package(
    data: Dict[str, Any],
    output_dir: Path,
    base_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    validation = validate_template(data, base_dir)
    if not validation["valid"]:
        raise ValueError("Template validation failed: " + "; ".join(validation["errors"]))

    output_dir.mkdir(parents=True, exist_ok=True)
    write_json(output_dir / "template.json", data)
    write_json(output_dir / "validation-report.json", validation)
    for language in data["languages"]:
        (output_dir / f"report-template.{language}.md").write_text(
            render_markdown(data, language), encoding="utf-8"
        )
    (output_dir / "doctor-report-template.html").write_text(
        render_doctor_html(data), encoding="utf-8"
    )

    fields = field_rows(data)
    field_columns = [
        "section_id",
        "parent_id",
        "depth",
        "field_id",
        *[item for language in data["languages"] for item in (f"label_{language}", f"definition_{language}")],
        "usage_class",
        "requiredness",
        "condition",
        "data_type",
        "cardinality",
        "unit",
        "anatomy_path",
        "laterality",
        "allowed_states",
        "value_set_codes",
        "source_ids",
        "evidence_claim_ids",
        "localization_status",
    ]
    (output_dir / "field-dictionary.csv").write_text(
        csv_text(fields, field_columns), encoding="utf-8"
    )

    evidence = evidence_rows(data)
    evidence_columns = [
        "field_id",
        "usage_class",
        "claim_id",
        "extraction_mode",
        "claim_type",
        "candidate_path",
        "candidate_field",
        "claim_data_type",
        "claim_unit",
        "claim_allowed_values",
        "claim_threshold",
        "source_id",
        "authority_tier",
        "source_type",
        "support",
        "locator",
        "note",
        "title",
        "organization",
        "version",
        "url",
    ]
    (output_dir / "evidence-matrix.csv").write_text(
        csv_text(evidence, evidence_columns), encoding="utf-8"
    )
    return {
        "rendered": str(output_dir),
        "fields": len(fields),
        "evidence_links": len(evidence),
        "languages": data["languages"],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("template", type=Path)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()

    data = load_data(args.template)
    try:
        result = render_package(data, args.output_dir, args.template.resolve().parent)
    except ValueError as exc:
        print(f"ERROR: {exc}")
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
