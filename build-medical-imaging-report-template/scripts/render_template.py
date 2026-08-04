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
from finalize_search import read_screening, validate_completion_file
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
    trace_label = "字段信息与来源" if language == "zh-CN" else "Field information and sources"
    information_label = "字段信息" if language == "zh-CN" else "Field information"
    info_rows = [
        ("Field ID", field["id"]),
        ("Data type", field["data_type"]),
        ("Requiredness", field["requiredness"]),
        ("Usage class", field["usage_class"]),
        ("Cardinality", field["cardinality"]),
        ("Anatomy", " > ".join(field.get("anatomy_path", []))),
        ("Laterality", field.get("laterality", "")),
        ("Unit", field.get("unit", "")),
        ("Condition", field.get("condition", "")),
        ("Allowed states", ", ".join(field.get("allowed_states", []))),
        ("Values", ", ".join(
            f"{item['code']}={localized(item['display'], language)}"
            for item in field.get("value_set", [])
        )),
    ]
    information = "".join(
        f'<div><dt>{h(label)}</dt><dd>{h(value)}</dd></div>'
        for label, value in info_rows if value not in (None, "", [])
    )
    return (
        f'<details class="evidence-trace" id="field-detail-{h(field["id"])}">'
        f'<summary>{h(trace_label)} <span class="count">{count}</span></summary>'
        f'<section class="field-information"><h4>{h(information_label)}</h4><dl>{information}</dl></section>'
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
        f'<div class="field-head field-detail-trigger" role="button" tabindex="0" '
        f'aria-controls="field-detail-{h(field["id"])}" aria-expanded="false">'
        f'<div><label class="field-label">{h(label)}</label>'
        f'<span class="badge {h(field["requiredness"])}">{h(required_label)}</span></div>'
        f'<p class="definition">{h(definition)}</p><span class="field-detail-cue">ⓘ</span></div>'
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
:root{--ink:#1a1a1a;--muted:#626b76;--line:#59616b;--paper:#fff;--bg:#edf1f5;--brand:#2b5797;--brand-soft:#eef3fa;--warn:#8a3d17}
@page{size:A4;margin:18mm 16mm}*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:12.5px/1.75 "Songti SC","STSong","SimSun","Noto Serif CJK SC",serif}
.toolbar{position:sticky;top:0;z-index:20;display:flex;justify-content:space-between;align-items:center;padding:8px max(18px,calc((100vw - 186mm)/2));background:#fff;border-bottom:1px solid #c9d0d8;color:#24364d;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC",sans-serif}.toolbar strong{letter-spacing:.02em}.toolbar select{width:auto;min-width:110px;padding:5px 8px;border:1px solid #8793a1;border-radius:3px;background:#fff}
.language-view{max-width:186mm;min-height:260mm;margin:18px auto;padding:15mm 14mm 18mm;background:var(--paper);box-shadow:0 3px 16px #1720331c}.language-view[hidden]{display:none}.report-header{text-align:center;border-bottom:2px solid #222;padding:0 0 8px;margin-bottom:10px}.report-header h1{margin:0;font-size:19px;letter-spacing:.16em}.report-header p{margin:4px 0 0;color:var(--warn);font-size:11px}.meta{margin-top:5px;color:var(--muted);font:11px/1.4 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC",sans-serif}.report-section{margin-top:13px}.report-section>h2{margin:0 0 6px;padding:3px 8px;border-left:4px solid var(--brand);background:var(--brand-soft);font-size:14px;line-height:1.55}.section-description{margin:4px 4px 6px;color:var(--muted);font-size:11.5px}
.doctor-field{padding:3px 4px;border-bottom:1px dotted #d6d9dd}.doctor-field.depth-1{margin-left:12px}.doctor-field.depth-2{margin-left:24px}.doctor-field.depth-3,.doctor-field.depth-4{margin-left:36px}.field-head{position:relative;display:grid;grid-template-columns:minmax(150px,.9fr) minmax(220px,1.6fr) 18px;align-items:start;gap:8px;padding:2px 3px;cursor:pointer;border-radius:2px}.field-head:hover,.field-head:focus{outline:none;background:#f4f7fb}.field-head[aria-expanded=true]{background:var(--brand-soft)}.field-label{font-weight:700;font-size:12.8px}.definition{margin:0;color:var(--muted);font-size:11.5px}.field-detail-cue{color:var(--brand);font:13px/1.4 sans-serif}.badge{display:inline-block;margin-left:5px;padding:0 4px;border:1px solid #b8c0ca;border-radius:2px;color:#59616b;font:10px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}.badge.required{border-color:#c96b63;color:#9c3028}.badge.recommended{border-color:#7ea1d4;color:#2b5797}.badge.conditional{border-color:#c69b55;color:#8a5d16}
.field-controls{display:grid;grid-template-columns:minmax(220px,1fr) minmax(140px,190px);align-items:end;gap:12px;margin:2px 3px 4px 20%}.doctor-field input,.doctor-field select,.doctor-field textarea{width:100%;padding:2px 4px;border:0;border-bottom:1px solid #333;border-radius:0;background:#fff;color:var(--ink);font:inherit}.doctor-field textarea{min-height:40px;border:1px solid #777;resize:vertical}.state-control{display:grid;grid-template-columns:auto 1fr;align-items:end;gap:5px;color:var(--muted);font-size:10.5px}.input-with-unit{display:flex;align-items:end;gap:6px}.unit{min-width:28px;font-weight:700}.choice-grid{display:flex;flex-wrap:wrap;gap:2px 13px}.choice-grid label{white-space:nowrap}.choice-grid input{width:auto}.condition{margin:2px 3px 3px 20%;color:#75531e;font-size:10.5px}.condition code{white-space:normal}
.evidence-trace{margin:4px 3px 6px 20%;border-left:3px solid var(--brand);background:#f7f9fc;font:11px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC",sans-serif}.evidence-trace>summary{cursor:pointer;padding:5px 8px;color:#244f88;font-weight:700}.count{display:inline-grid;place-items:center;min-width:17px;height:17px;margin-left:4px;border-radius:50%;background:#dce8f7}.field-information{margin:0 8px 7px;padding:7px 8px;border:1px solid #ccd8e7;background:#fff}.field-information h4{margin:0 0 5px;color:#2b5797}.field-information dl{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:3px 12px;margin:0}.field-information dl>div{display:grid;grid-template-columns:auto 1fr;gap:5px}.field-information dt{font-weight:700}.field-information dd{margin:0;overflow-wrap:anywhere}.evidence-card{margin:0 8px 7px;padding:7px 8px;border:1px solid #b8c8dc;background:#fff}.evidence-card p{margin:4px 0}.evidence-source{font-weight:700}.evidence-locator,.evidence-meta{color:var(--muted)}.legacy{border-color:#d5b97d;background:#fffdf7}.conflict-card{border-color:#d49b93;background:#fff8f6}.children{margin-top:2px}
@media(max-width:760px){body{background:#fff}.toolbar{padding:8px 10px}.language-view{max-width:none;min-height:0;margin:0;padding:16px 10px;box-shadow:none}.field-head{grid-template-columns:1fr 18px}.field-head .definition{grid-column:1/-1}.field-controls{grid-template-columns:1fr;margin-left:8px}.condition,.evidence-trace{margin-left:8px}.field-information dl{grid-template-columns:1fr}}
@media print{body{background:#fff}.toolbar{display:none}.language-view{max-width:none;min-height:0;margin:0;padding:0;box-shadow:none}.report-header{break-after:avoid}.report-section>h2{break-after:avoid}.doctor-field{break-inside:avoid}.field-head:hover{background:transparent}.evidence-trace:not([open]){display:none}}
</style>
</head>
<body>
<div class="toolbar"><strong>Clinical template preview · research_only</strong><label>Language <select id="language-select">""" + language_options + """</select></label></div>
""" + "".join(views) + """
<script>
const selector=document.getElementById('language-select');
function showLanguage(value){document.querySelectorAll('.language-view').forEach(view=>view.hidden=view.dataset.language!==value);document.documentElement.lang=value;}
selector.addEventListener('change',()=>showLanguage(selector.value));showLanguage(selector.value);
function toggleField(trigger){const field=trigger.closest('.doctor-field');const detail=field&&field.querySelector(':scope > .evidence-trace');if(!detail)return;detail.open=!detail.open;trigger.setAttribute('aria-expanded',String(detail.open));}
document.querySelectorAll('.field-detail-trigger').forEach(trigger=>{trigger.addEventListener('click',event=>{if(event.target.closest('a,input,select,textarea,button,summary'))return;toggleField(trigger);});trigger.addEventListener('keydown',event=>{if(event.key==='Enter'||event.key===' '){event.preventDefault();toggleField(trigger);}});});
document.querySelectorAll('.evidence-trace').forEach(detail=>detail.addEventListener('toggle',()=>{const trigger=detail.parentElement.querySelector(':scope > .field-detail-trigger');if(trigger)trigger.setAttribute('aria-expanded',String(detail.open));}));
</script>
</body>
</html>
"""


def read_jsonl(path: Path) -> List[Dict[str, Any]]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def render_search_results_html(completion_path: Path) -> str:
    validation = validate_completion_file(completion_path, require_complete=False)
    if not validation["valid"]:
        raise ValueError("Search completion validation failed: " + "; ".join(validation["errors"]))
    completion = validation["data"]
    artifacts = validation["artifact_paths"]
    plan = load_data(artifacts["search_plan"])
    summary = load_data(artifacts["search_summary"])
    candidates = read_jsonl(artifacts["candidates"])
    screening = {row["candidate_id"]: row for row in read_screening(artifacts["screening_ledger"])}
    official_queries = read_jsonl(artifacts["official_queries"])
    citation_rows = read_jsonl(artifacts["citation_ledger"])
    source_index = load_data(artifacts["source_index"])
    source_by_id = {str(row.get("source_id", "")): row for row in source_index.get("sources", [])}
    retained_by_candidate = {
        str(selection.get("candidate_id", "")): source_by_id.get(str(selection.get("source_id", "")), {})
        for selection in source_index.get("source_selections", [])
    }
    required_seeds = set(completion.get("required_citation_seed_ids", []))
    citation_discoveries = set(completion.get("citation_discovered_candidate_ids", []))
    bucket_order = [
        str(row.get("bucket", "")) for row in plan.get("buckets", [])
        if row.get("status") != "not_applicable"
    ]
    bucket_options = "".join(f'<option value="{h(bucket)}">{h(bucket)}</option>' for bucket in bucket_order)

    metric_cards = "".join(
        f'<div class="metric"><strong>{h(value)}</strong><span>{h(label)}</span></div>'
        for label, value in (
            ("Unique candidates", completion["metrics"]["unique_candidates"]),
            ("Included", completion["metrics"]["included_candidates"]),
            ("Excluded", completion["metrics"]["excluded_candidates"]),
            ("Retained sources", len(retained_by_candidate)),
            ("Citation seeds", completion["metrics"]["required_citation_seeds"]),
            ("Citation discoveries", completion["metrics"]["citation_discoveries"]),
        )
    )

    result_cards = []
    for candidate in candidates:
        candidate_id = str(candidate.get("candidate_id", ""))
        screen = screening.get(candidate_id, {})
        retained = retained_by_candidate.get(candidate_id, {})
        title = str(candidate.get("title", "Untitled"))
        url = str(candidate.get("url", ""))
        title_html = (
            f'<a href="{h(url)}" target="_blank" rel="noopener noreferrer">{h(title)}</a>'
            if url.startswith(("http://", "https://")) else h(title)
        )
        buckets = candidate.get("matched_buckets", [])
        backends = candidate.get("discovered_by", [])
        decision = str(screen.get("decision", "pending"))
        badges = [
            f'<span class="tag decision-{h(decision)}">{h(decision)}</span>',
            *[f'<span class="tag">{h(bucket)}</span>' for bucket in buckets],
        ]
        if retained:
            badges.append(f'<span class="tag retained">retained · Tier {h(retained.get("authority_tier", ""))}</span>')
        if candidate_id in required_seeds:
            badges.append('<span class="tag citation">citation seed</span>')
        if candidate_id in citation_discoveries:
            badges.append('<span class="tag citation">citation discovery</span>')
        identifiers = [
            value for value in (
                f'Year {candidate.get("year")}' if candidate.get("year") else "",
                f'DOI {candidate.get("doi")}' if candidate.get("doi") else "",
                f'PMID {candidate.get("pmid")}' if candidate.get("pmid") else "",
                f'PMCID {candidate.get("pmcid")}' if candidate.get("pmcid") else "",
            ) if value
        ]
        provenance = "".join(
            '<tr>'
            f'<td>{h(row.get("backend", ""))}</td><td>{h(row.get("bucket", ""))}</td>'
            f'<td>{h(row.get("rank", ""))}</td><td>{h(row.get("query", ""))}</td>'
            '</tr>'
            for row in candidate.get("provenance", [])
        )
        searchable = " ".join([
            title, candidate_id, " ".join(buckets), " ".join(backends),
            str(candidate.get("abstract", "")), str(screen.get("reviewer_notes", "")),
        ]).casefold()
        result_cards.append(
            f'<article class="result" data-search="{h(searchable)}" data-decision="{h(decision)}" '
            f'data-buckets="{h("|".join(buckets))}" data-retained="{str(bool(retained)).lower()}">'
            f'<header><div><h3>{title_html}</h3><div class="tags">{"".join(badges)}</div></div>'
            f'<code>{h(candidate_id)}</code></header>'
            f'<div class="result-meta">{h(" · ".join(identifiers))} · discovered by {h(", ".join(backends))}</div>'
            '<details><summary>Metadata, abstract, screening decision, and discovery provenance</summary>'
            f'<dl class="result-info"><div><dt>Publication type</dt><dd>{h(candidate.get("publication_type", ""))}</dd></div>'
            f'<div><dt>Screening</dt><dd>{h(decision)} · {h(screen.get("reason_code", ""))} · confidence {h(screen.get("screening_confidence", ""))}</dd></div>'
            f'<div><dt>Preliminary classification</dt><dd>{h(screen.get("source_type_screen", ""))} · Tier {h(screen.get("authority_tier_screen", ""))} · {h(screen.get("current_status_screen", ""))}</dd></div>'
            f'<div><dt>Notes</dt><dd>{h(screen.get("reviewer_notes", "") or screen.get("exclusion_reason", ""))}</dd></div></dl>'
            f'<p class="abstract">{h(candidate.get("abstract", "No abstract available."))}</p>'
            '<table><thead><tr><th>Backend</th><th>Bucket</th><th>Rank</th><th>Query</th></tr></thead>'
            f'<tbody>{provenance}</tbody></table></details></article>'
        )

    bucket_rows = "".join(
        '<tr>'
        f'<td>{h(bucket)}</td><td>{h(summary.get("buckets", {}).get(bucket, {}).get("unique_candidates", 0))}</td>'
        f'<td>{h(", ".join(summary.get("buckets", {}).get(bucket, {}).get("successful_scholarly_backends", [])))}</td>'
        f'<td>{h(summary.get("buckets", {}).get(bucket, {}).get("official_web_queries_completed", 0))}</td>'
        f'<td>{h(summary.get("buckets", {}).get(bucket, {}).get("discovery_target_met", False))}</td>'
        '</tr>' for bucket in bucket_order
    )
    official_rows = "".join(
        f'<tr><td>{h(row.get("bucket", ""))}</td><td>{h(row.get("status", ""))}</td><td>{h(row.get("domain", ""))}</td><td>{h(row.get("query", ""))}</td></tr>'
        for row in official_queries
    )
    citation_table = "".join(
        f'<tr><td>{h(row.get("seed_candidate_id", ""))}</td><td>{h(row.get("backward_status", ""))}</td><td>{h(row.get("forward_status", ""))}</td><td>{h(row.get("completed_at", ""))}</td></tr>'
        for row in citation_rows
    )
    status = str(completion.get("status", "unknown"))
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Evidence search results</title><style>
:root{{--ink:#1a1a1a;--muted:#667085;--line:#cfd6df;--brand:#2b5797;--soft:#eef3fa;--paper:#fff}}*{{box-sizing:border-box}}body{{margin:0;background:#edf1f5;color:var(--ink);font:14px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC",sans-serif}}.page{{max-width:1180px;margin:20px auto;padding:24px;background:var(--paper)}}h1{{margin:0}}.subtitle{{color:var(--muted)}}.status{{display:inline-block;margin-left:8px;padding:2px 7px;background:var(--soft);color:var(--brand)}}.metrics{{display:grid;grid-template-columns:repeat(6,1fr);gap:8px;margin:18px 0}}.metric{{padding:10px;border:1px solid var(--line);border-top:3px solid var(--brand)}}.metric strong,.metric span{{display:block}}.metric strong{{font-size:20px}}.metric span{{color:var(--muted);font-size:11px}}.filters{{position:sticky;top:0;z-index:3;display:grid;grid-template-columns:2fr 1fr 1.4fr 1fr;gap:8px;padding:10px 0;background:#fff}}input,select{{width:100%;padding:8px;border:1px solid #8c98a6;background:#fff}}.summary-section{{margin:16px 0;border-left:4px solid var(--brand);padding-left:10px}}table{{width:100%;border-collapse:collapse;font-size:12px}}th,td{{padding:5px 7px;border:1px solid var(--line);text-align:left;vertical-align:top}}th{{background:var(--soft)}}.result{{margin:9px 0;padding:11px 12px;border:1px solid var(--line);border-left:4px solid var(--brand)}}.result[hidden]{{display:none}}.result header{{display:flex;justify-content:space-between;gap:12px}}.result h3{{margin:0 0 4px;font-size:15px}}.result code{{color:var(--muted);font-size:10px}}.tags{{display:flex;flex-wrap:wrap;gap:4px}}.tag{{padding:1px 5px;border:1px solid #b7c0cb;background:#f7f8fa;font-size:10px}}.decision-include,.retained{{border-color:#72a98b;background:#f0faf4;color:#23603d}}.decision-exclude{{border-color:#d0a19b;background:#fff6f4;color:#8b3027}}.citation{{border-color:#8aa9d3;background:var(--soft);color:var(--brand)}}.result-meta{{margin-top:5px;color:var(--muted);font-size:11px}}details{{margin-top:7px}}summary{{cursor:pointer;color:var(--brand);font-weight:650}}.result-info{{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:5px 12px}}.result-info div{{display:grid;grid-template-columns:145px 1fr}}dt{{font-weight:700}}dd{{margin:0}}.abstract{{padding:8px;background:#f8f9fb}}@media(max-width:800px){{.page{{margin:0;padding:12px}}.metrics{{grid-template-columns:repeat(2,1fr)}}.filters{{grid-template-columns:1fr}}.result header{{display:block}}.result-info{{grid-template-columns:1fr}}}}@media print{{body{{background:#fff}}.page{{max-width:none;margin:0;padding:0}}.filters{{display:none}}.result{{break-inside:avoid}}}}
</style></head><body><main class="page"><header><h1>Evidence search results <span class="status">{h(status)}</span></h1><p class="subtitle">Generated {h(completion.get("generated_at", ""))} · research_only · auditable candidate discovery and screening</p></header>
<section class="metrics">{metric_cards}</section>
<section class="summary-section"><h2>Coverage by source bucket</h2><table><thead><tr><th>Bucket</th><th>Unique candidates</th><th>Successful scholarly backends</th><th>Official queries completed</th><th>Target met</th></tr></thead><tbody>{bucket_rows}</tbody></table></section>
<section class="summary-section"><h2>Candidate results</h2><div class="filters"><input id="result-query" type="search" placeholder="Search title, abstract, ID, bucket, or notes"><select id="decision-filter"><option value="">All decisions</option><option>include</option><option>exclude</option><option>pending</option></select><select id="bucket-filter"><option value="">All buckets</option>{bucket_options}</select><select id="retained-filter"><option value="">All candidates</option><option value="true">Retained sources</option><option value="false">Not retained</option></select></div><div id="result-count"></div>{''.join(result_cards)}</section>
<details class="summary-section"><summary>Official Web query results ({len(official_queries)})</summary><table><thead><tr><th>Bucket</th><th>Status</th><th>Domain</th><th>Query</th></tr></thead><tbody>{official_rows}</tbody></table></details>
<details class="summary-section"><summary>Citation chasing ({len(citation_rows)} seeds)</summary><table><thead><tr><th>Seed candidate</th><th>Backward</th><th>Forward</th><th>Completed</th></tr></thead><tbody>{citation_table}</tbody></table></details>
</main><script>
const cards=[...document.querySelectorAll('.result')],q=document.getElementById('result-query'),d=document.getElementById('decision-filter'),b=document.getElementById('bucket-filter'),r=document.getElementById('retained-filter'),count=document.getElementById('result-count');function filter(){{const query=q.value.trim().toLowerCase();let visible=0;cards.forEach(card=>{{const show=(!query||card.dataset.search.includes(query))&&(!d.value||card.dataset.decision===d.value)&&(!b.value||card.dataset.buckets.split('|').includes(b.value))&&(!r.value||card.dataset.retained===r.value);card.hidden=!show;if(show)visible++;}});count.textContent=`${{visible}} / ${{cards.length}} candidates`;}}[q,d,b,r].forEach(control=>control.addEventListener('input',filter));filter();
</script></body></html>"""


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
    search_completion: Optional[Path] = None,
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
    if search_completion:
        (output_dir / "search-results.html").write_text(
            render_search_results_html(search_completion), encoding="utf-8"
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
        "search_results": bool(search_completion),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("template", type=Path)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--search-completion", type=Path)
    args = parser.parse_args()

    data = load_data(args.template)
    try:
        result = render_package(
            data, args.output_dir, args.template.resolve().parent,
            search_completion=args.search_completion,
        )
    except ValueError as exc:
        print(f"ERROR: {exc}")
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
