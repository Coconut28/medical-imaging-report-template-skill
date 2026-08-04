#!/usr/bin/env python3
"""Reconcile atomic evidence claims and deterministically compile canonical template YAML."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import unicodedata
from collections import defaultdict
from datetime import date
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

import yaml

from _common import load_data, schema_errors, write_json
from finalize_search import read_screening, sha256, validate_completion_file
from llm_runtime import LLMRuntime
from prompt_pack import get_prompt
from validate_request import validate_request
from validate_template import validate_template


FIELD_COPY_KEYS = {
    "id", "labels", "definition", "data_type", "usage_class", "requiredness",
    "condition", "cardinality", "unit", "anatomy_path", "laterality",
    "allowed_states", "value_set", "measurement", "localization_status",
    "research_context", "rendering", "notes",
}
CONTENT_TIERS = {"A", "B", "C", "D"}
SUPPORT_BY_CLAIM_TYPE = {
    "definition": "definition",
    "value_set": "value_set",
    "measurement": "measurement",
    "localization": "localization",
    "research_candidate": "research",
}
CLAIM_SEMANTIC_KEYS = {
    "candidate_path", "candidate_field", "definition", "data_type", "cardinality",
    "laterality", "unit", "allowed_values", "measurement_method",
    "reference_standard", "threshold", "activation_condition", "dependencies",
    "exclusions", "coverage_tags",
}
REQUIRED_CLAIM_SEMANTIC_KEYS = {"candidate_path", "candidate_field", "data_type"}


def read_jsonl(paths: Sequence[Path]) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for path in paths:
        for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            if not line.strip():
                continue
            value = json.loads(line)
            if not isinstance(value, dict):
                raise ValueError(f"{path}:{line_number}: claim must be a JSON object")
            rows.append(value)
    return rows


def duplicates(values: Iterable[str]) -> Set[str]:
    seen: Set[str] = set()
    repeated: Set[str] = set()
    for value in values:
        if value in seen:
            repeated.add(value)
        seen.add(value)
    return repeated


def scenario_slug(request: Dict[str, Any]) -> str:
    scenario = request["scenario"]
    text = "-".join([scenario["modality"], *scenario["anatomy"], scenario["clinical_intent"]])
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:80] or "imaging-template"


def support_for_claim(claim: Dict[str, Any]) -> str:
    if claim.get("claim_type") in SUPPORT_BY_CLAIM_TYPE:
        return SUPPORT_BY_CLAIM_TYPE[claim["claim_type"]]
    level = claim.get("requirement_level")
    if level in {"required", "recommended"}:
        return level
    if claim.get("claim_type") in {"conditional_rule", "recommendation"}:
        return "workflow"
    return "definition"


def canonical_claim(raw: Dict[str, Any], target_ids: List[str]) -> Dict[str, Any]:
    result: Dict[str, Any] = {
        "claim_id": raw["claim_id"],
        "source_id": raw["source_id"],
        "artifact_id": raw["artifact_id"],
        "locator": raw["locator"],
        "claim_type": raw["claim_type"],
        "scenario_scope": raw.get("scenario_scope", {}),
        "target_ids": sorted(set(target_ids)),
        "requirement_level": raw.get("requirement_level", "descriptive"),
        "extraction_mode": raw.get("extraction_mode", "inferred"),
        "paraphrase": raw.get("paraphrase") or raw.get("definition") or raw["claim_id"],
        "confidence": max(0.0, min(1.0, float(raw.get("confidence", 0.5)))),
        "review_status": raw.get("review_status", "unreviewed"),
    }
    excerpt = raw.get("evidence_excerpt") or raw.get("supporting_excerpt")
    if excerpt:
        result["evidence_excerpt"] = str(excerpt)[:500]
    for key in CLAIM_SEMANTIC_KEYS:
        value = raw.get(key)
        if key in raw and (key in REQUIRED_CLAIM_SEMANTIC_KEYS or value not in (None, "", [])):
            result[key] = value
    note_parts = []
    if raw.get("verification_note"):
        note_parts.append(str(raw["verification_note"]))
    candidate = ".".join([*raw.get("candidate_path", []), raw.get("candidate_field", "")]).strip(".")
    if candidate:
        note_parts.append(f"extracted candidate: {candidate}")
    if note_parts:
        result["notes"] = "; ".join(note_parts)
    return result


def source_refs_for_claims(claims: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    refs: List[Dict[str, Any]] = []
    seen: Set[Tuple[str, str, str]] = set()
    for claim in claims:
        support = support_for_claim(claim)
        key = (claim["source_id"], support, claim["locator"])
        if key in seen:
            continue
        seen.add(key)
        refs.append({"source_id": claim["source_id"], "support": support, "locator": claim["locator"]})
    return refs


def load_source_index(path: Path, output_parent: Path) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, str], List[Dict[str, str]]]:
    data = load_data(path)
    sources = data.get("sources")
    artifacts = data.get("source_artifacts")
    selections = data.get("source_selections")
    if not isinstance(sources, list) or not sources:
        raise ValueError("source index requires a non-empty sources array in canonical source format")
    if not isinstance(artifacts, list) or not artifacts:
        raise ValueError("source index requires a non-empty source_artifacts array")
    if not isinstance(selections, list) or not selections:
        raise ValueError("source index requires a non-empty source_selections array")
    normalized_artifacts = []
    for artifact in artifacts:
        item = dict(artifact)
        local_path = Path(item["local_path"])
        if not local_path.is_absolute():
            resolved = (path.parent / local_path).resolve()
            item["local_path"] = os.path.relpath(resolved, output_parent.resolve())
        normalized_artifacts.append(item)
    coverage = data.get("source_bucket_coverage") or {"evidence_compilation": "covered"}
    if not isinstance(coverage, dict) or not coverage:
        raise ValueError("source_bucket_coverage must be a non-empty object when supplied")
    return sources, normalized_artifacts, coverage, selections


def normalized_title(value: Any) -> str:
    text = unicodedata.normalize("NFKC", str(value or "")).casefold()
    return " ".join("".join(character if character.isalnum() else " " for character in text).split())


def normalized_doi(value: Any) -> str:
    text = str(value or "").strip().casefold()
    text = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", text)
    return re.sub(r"^doi:\s*", "", text).rstrip(" .")


def validate_source_selections(
    sources: Sequence[Dict[str, Any]],
    selections: Sequence[Dict[str, Any]],
    completion: Dict[str, Any],
    candidates: Sequence[Dict[str, Any]],
    screening_rows: Sequence[Dict[str, Any]],
) -> None:
    if completion.get("status") != "complete":
        raise ValueError("evidence compilation requires complete search completion")
    source_ids = {str(source.get("source_id", "")) for source in sources}
    selection_ids = [str(item.get("source_id", "")) for item in selections]
    if repeated := duplicates(selection_ids):
        raise ValueError("duplicate source selections: " + ", ".join(sorted(repeated)))
    if set(selection_ids) != source_ids:
        missing = sorted(source_ids - set(selection_ids))
        unknown = sorted(set(selection_ids) - source_ids)
        details = []
        if missing:
            details.append("missing=" + ",".join(missing))
        if unknown:
            details.append("unknown=" + ",".join(unknown))
        raise ValueError("source selections must map every source exactly once: " + "; ".join(details))
    included = set(completion.get("included_candidate_ids", []))
    candidate_by_id = {str(item.get("candidate_id", "")): item for item in candidates}
    screening_by_id = {str(item.get("candidate_id", "")): item for item in screening_rows}
    source_by_id = {str(source["source_id"]): source for source in sources}
    for selection in selections:
        source_id = str(selection.get("source_id", ""))
        candidate_id = str(selection.get("candidate_id", ""))
        if not str(selection.get("selection_reason", "")).strip():
            raise ValueError(f"source selection {source_id}: selection_reason is required")
        if candidate_id not in included:
            raise ValueError(f"source selection {source_id}: candidate {candidate_id} was not included by screening")
        candidate = candidate_by_id.get(candidate_id)
        if not candidate:
            raise ValueError(f"source selection {source_id}: candidate {candidate_id} is absent from the hashed candidate pool")
        source = source_by_id[source_id]
        screening = screening_by_id.get(candidate_id)
        if not screening or str(screening.get("decision", "")).strip().lower() != "include":
            raise ValueError(f"source selection {source_id}: candidate {candidate_id} lacks a hashed include decision")
        for source_key, screening_key in (
            ("source_type", "source_type_screen"),
            ("authority_tier", "authority_tier_screen"),
            ("status", "current_status_screen"),
        ):
            if str(source.get(source_key, "")).strip().casefold() != str(screening.get(screening_key, "")).strip().casefold():
                raise ValueError(
                    f"source selection {source_id}: {source_key} does not match hashed screening classification"
                )
        source_doi, candidate_doi = normalized_doi(source.get("doi")), normalized_doi(candidate.get("doi"))
        if source_doi and candidate_doi:
            matches = source_doi == candidate_doi
        else:
            source_title = normalized_title(source.get("title"))
            candidate_title = normalized_title(candidate.get("title"))
            matches = bool(source_title) and source_title == candidate_title
        if not matches:
            raise ValueError(f"source selection {source_id}: source metadata does not match candidate {candidate_id}")


def validate_plan(plan: Dict[str, Any]) -> None:
    errors = schema_errors(plan, "reconciliation-plan.schema.json")
    if errors:
        raise ValueError("invalid reconciliation plan: " + "; ".join(errors))


def build_field_tree(plan_fields: List[Dict[str, Any]], compiled: Dict[str, Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    by_id = {field["id"]: field for field in plan_fields}
    children: Dict[Optional[str], List[str]] = defaultdict(list)
    for field in plan_fields:
        parent_id = field.get("parent_id")
        if parent_id:
            parent = by_id.get(parent_id)
            if not parent:
                raise ValueError(f"field {field['id']}: unknown parent_id {parent_id}")
            if parent["section_id"] != field["section_id"]:
                raise ValueError(f"field {field['id']}: parent must be in the same section")
            if parent["data_type"] not in {"object", "array"}:
                raise ValueError(f"field {field['id']}: parent {parent_id} must use object or array data_type")
        children[parent_id].append(field["id"])

    visiting: Set[str] = set()
    built: Set[str] = set()

    def attach(field_id: str) -> Dict[str, Any]:
        if field_id in visiting:
            raise ValueError(f"field parent cycle involving {field_id}")
        visiting.add(field_id)
        node = dict(compiled[field_id])
        child_nodes = [attach(child_id) for child_id in children.get(field_id, [])]
        if child_nodes:
            node["components"] = child_nodes
        visiting.remove(field_id)
        built.add(field_id)
        return node

    roots_by_section: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for field in plan_fields:
        if not field.get("parent_id"):
            roots_by_section[field["section_id"]].append(attach(field["id"]))
    if built != set(by_id):
        missing = sorted(set(by_id) - built)
        raise ValueError("unreachable fields in parent tree: " + ", ".join(missing))
    return roots_by_section


def compile_template(
    request: Dict[str, Any],
    sources: List[Dict[str, Any]],
    artifacts: List[Dict[str, Any]],
    source_bucket_coverage: Dict[str, str],
    claims: List[Dict[str, Any]],
    plan: Dict[str, Any],
    *,
    source_selections: Sequence[Dict[str, Any]],
    search_completion: Dict[str, Any],
    search_candidates: Sequence[Dict[str, Any]],
    search_screening: Sequence[Dict[str, Any]],
    search_completion_sha256: str,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    validate_plan(plan)
    validate_source_selections(
        sources,
        source_selections,
        search_completion,
        search_candidates,
        search_screening,
    )
    repeated = duplicates(str(claim.get("claim_id", "")) for claim in claims)
    if repeated:
        raise ValueError("duplicate input claim IDs: " + ", ".join(sorted(repeated)))
    claim_by_id = {claim["claim_id"]: claim for claim in claims}
    repeated_sources = duplicates(source["source_id"] for source in sources)
    repeated_artifacts = duplicates(artifact["artifact_id"] for artifact in artifacts)
    if repeated_sources:
        raise ValueError("duplicate source IDs: " + ", ".join(sorted(repeated_sources)))
    if repeated_artifacts:
        raise ValueError("duplicate artifact IDs: " + ", ".join(sorted(repeated_artifacts)))
    source_by_id = {source["source_id"]: source for source in sources}
    artifact_by_id = {artifact["artifact_id"]: artifact for artifact in artifacts}

    section_ids = {section["id"] for section in plan["sections"]}
    if len(section_ids) != len(plan["sections"]):
        raise ValueError("reconciliation plan contains duplicate section IDs")
    field_ids = {field["id"] for field in plan["fields"]}
    if len(field_ids) != len(plan["fields"]):
        raise ValueError("reconciliation plan contains duplicate field IDs")
    for field in plan["fields"]:
        if field["section_id"] not in section_ids:
            raise ValueError(f"field {field['id']}: unknown section {field['section_id']}")

    used_claims: Set[str] = set()
    targets_by_claim: Dict[str, List[str]] = defaultdict(list)
    compiled_fields: Dict[str, Dict[str, Any]] = {}
    for planned in plan["fields"]:
        field_claims = []
        for claim_id in planned["claim_ids"]:
            claim = claim_by_id.get(claim_id)
            if not claim:
                raise ValueError(f"field {planned['id']}: unknown claim {claim_id}")
            if claim.get("review_status") == "rejected":
                raise ValueError(f"field {planned['id']}: rejected claim {claim_id} cannot be compiled")
            if claim.get("source_id") not in source_by_id:
                raise ValueError(f"claim {claim_id}: unknown source {claim.get('source_id')}")
            artifact = artifact_by_id.get(claim.get("artifact_id"))
            if not artifact:
                raise ValueError(f"claim {claim_id}: unknown artifact {claim.get('artifact_id')}")
            if artifact["source_id"] != claim["source_id"]:
                raise ValueError(f"claim {claim_id}: artifact/source mismatch")
            field_claims.append(claim)
            used_claims.add(claim_id)
            targets_by_claim[claim_id].append(planned["id"])

        if planned["usage_class"] == "clinical_core":
            if any(claim.get("extraction_mode") != "explicit" for claim in field_claims):
                raise ValueError(f"field {planned['id']}: inferred claims cannot support clinical_core")
            if any(claim.get("review_status") not in {"model_checked", "human_verified"} for claim in field_claims):
                raise ValueError(f"field {planned['id']}: clinical_core claims must be reviewed")
            if not any(source_by_id[claim["source_id"]]["authority_tier"] in CONTENT_TIERS for claim in field_claims):
                raise ValueError(f"field {planned['id']}: clinical_core requires at least one tier A-D source")

        node = {key: planned[key] for key in FIELD_COPY_KEYS if key in planned}
        node["source_refs"] = source_refs_for_claims(field_claims)
        node["evidence_claim_refs"] = list(planned["claim_ids"])
        if planned.get("condition"):
            conditional_claims = [claim for claim in field_claims if claim.get("claim_type") == "conditional_rule"] or field_claims
            node["activation_rules"] = [{
                "when": planned["condition"],
                "effect": "include",
                "rationale": "Compiled from reconciled atomic evidence claims.",
                "source_refs": source_refs_for_claims(conditional_claims),
            }]
        compiled_fields[planned["id"]] = node

    conflict_claims: Set[str] = set()
    canonical_conflicts = []
    for conflict in plan["conflicts"]:
        for field_id in conflict["field_ids"]:
            if field_id not in field_ids:
                raise ValueError(f"conflict {conflict['conflict_id']}: unknown field {field_id}")
        rows = []
        for claim_id in conflict["claim_ids"]:
            claim = claim_by_id.get(claim_id)
            if not claim:
                raise ValueError(f"conflict {conflict['conflict_id']}: unknown claim {claim_id}")
            rows.append(claim)
            conflict_claims.add(claim_id)
            for field_id in conflict["field_ids"]:
                targets_by_claim[claim_id].append(field_id)
        source_ids = sorted({claim["source_id"] for claim in rows})
        if len(source_ids) < 2:
            raise ValueError(f"conflict {conflict['conflict_id']}: must involve at least two distinct sources")
        canonical_conflicts.append({
            "conflict_id": conflict["conflict_id"],
            "field_ids": conflict["field_ids"],
            "claim_ids": conflict["claim_ids"],
            "source_refs": source_ids,
            "issue": conflict["issue"],
            "resolution": conflict["resolution"],
            "rationale": conflict["rationale"],
        })

    dropped_ids = [item["claim_id"] for item in plan["dropped_claims"]]
    if repeated_dropped := duplicates(dropped_ids):
        raise ValueError("duplicate dropped claim IDs: " + ", ".join(sorted(repeated_dropped)))
    unknown_dropped = sorted(set(dropped_ids) - set(claim_by_id))
    if unknown_dropped:
        raise ValueError("dropped_claims contains unknown claims: " + ", ".join(unknown_dropped))
    overlap = used_claims & set(dropped_ids)
    if overlap:
        raise ValueError("claims cannot be both compiled and dropped: " + ", ".join(sorted(overlap)))
    handled = used_claims | conflict_claims | set(dropped_ids)
    unhandled = sorted(set(claim_by_id) - handled)
    if unhandled:
        raise ValueError("reconciliation plan silently omitted claims: " + ", ".join(unhandled))

    roots_by_section = build_field_tree(plan["fields"], compiled_fields)
    sections = []
    for section in sorted(plan["sections"], key=lambda item: item["order"]):
        item = dict(section)
        item["fields"] = roots_by_section.get(section["id"], [])
        sections.append(item)

    included_claim_ids = used_claims | conflict_claims
    evidence_claims = [
        canonical_claim(claim_by_id[claim_id], targets_by_claim[claim_id])
        for claim_id in sorted(included_claim_ids)
    ]
    metadata = plan["template_metadata"]
    template_id = metadata.get("template_id") or f"{scenario_slug(request)}-evidence-template"
    unresolved = sum(conflict["resolution"] == "unresolved" for conflict in canonical_conflicts)
    notes = [
        f"Deterministically compiled from {len(claims)} atomic claims using reconciliation plan 1.0.",
        f"Compiled claims: {len(used_claims)}; conflict-only claims: {len(conflict_claims - used_claims)}; dropped claims: {len(dropped_ids)}.",
        *metadata.get("notes", []),
    ]
    languages = request["localization"]["output_languages"]
    disclaimer = {
        language: (
            "仅供研究及专家审核，不得用于自主诊断或未经审核的临床部署。"
            if language == "zh-CN"
            else "Research and expert review only; not for autonomous diagnosis or unreviewed clinical deployment."
        )
        for language in languages
    }
    template = {
        "schema_version": "2.0",
        "template_metadata": {
            "template_id": template_id,
            "title": metadata["title"],
            "version": metadata.get("version", "0.1.0"),
            "status": "draft",
            "purpose": "research_only",
            "created_at": date.today().isoformat(),
            "disclaimer": disclaimer,
            "license": metadata["license"],
        },
        "scenario": request["scenario"],
        "languages": languages,
        "sections": sections,
        "sources": sources,
        "source_artifacts": artifacts,
        "evidence_claims": evidence_claims,
        "conflicts": canonical_conflicts,
        "quality": {
            "source_bucket_coverage": source_bucket_coverage,
            "search_completion": {
                "status": "complete",
                "completion_version": search_completion["completion_version"],
                "generated_at": search_completion["generated_at"],
                "completion_sha256": search_completion_sha256,
                "unique_candidates": search_completion["metrics"]["unique_candidates"],
                "screened_candidates": search_completion["metrics"]["screened_candidates"],
                "included_candidates": search_completion["metrics"]["included_candidates"],
                "required_citation_seeds": search_completion["metrics"]["required_citation_seeds"],
                "citation_seeds_completed": search_completion["metrics"]["citation_seeds_completed"],
            },
            "unresolved_conflicts": unresolved,
            "validation_status": "draft",
            "clinical_review": {"required": True, "status": "pending"},
            "notes": notes,
        },
    }
    report = {
        "compiler": "evidence-template-compiler-v1",
        "input_claims": len(claims),
        "compiled_claims": len(used_claims),
        "conflict_only_claims": len(conflict_claims - used_claims),
        "dropped_claims": len(dropped_ids),
        "fields": len(plan["fields"]),
        "sections": len(sections),
        "conflicts": len(canonical_conflicts),
        "unresolved_conflicts": unresolved,
        "all_claims_accounted_for": True,
        "dropped_claim_details": plan["dropped_claims"],
        "search_completion_sha256": search_completion_sha256,
        "selected_sources": len(source_selections),
    }
    return template, report


def generate_plan(
    request: Dict[str, Any],
    sources: List[Dict[str, Any]],
    claims: List[Dict[str, Any]],
    runtime: LLMRuntime,
    max_claims: int,
) -> Dict[str, Any]:
    if len(claims) > max_claims:
        raise ValueError(
            f"{len(claims)} claims exceed the single-pass reconciliation limit {max_claims}; "
            "split the scenario or provide a reviewed reconciliation plan explicitly"
        )
    prompt = get_prompt("evidence_reconciliation")
    compact_sources = [{key: source.get(key) for key in ("source_id", "title", "organization", "source_type", "authority_tier", "jurisdiction", "publication_date", "version", "status")} for source in sources]
    user = (
        "REQUEST_JSON:\n" + json.dumps(request, ensure_ascii=False, indent=2)
        + "\n\nSOURCES_JSON:\n" + json.dumps(compact_sources, ensure_ascii=False, indent=2)
        + "\n\nATOMIC_CLAIMS_JSON:\n" + json.dumps(claims, ensure_ascii=False, indent=2)
        + "\n\nOUTPUT_SCHEMA_JSON:\n" + json.dumps(load_data(Path(__file__).resolve().parent.parent / "references" / "reconciliation-plan.schema.json"), ensure_ascii=False)
    )
    result = runtime.call_json("evidence_reconciliation", prompt["system"], user, data_class="public")
    if not isinstance(result, dict):
        raise ValueError("evidence reconciler must return a JSON object")
    validate_plan(result)
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--request", type=Path, required=True)
    parser.add_argument("--source-index", type=Path, required=True)
    parser.add_argument("--search-completion", type=Path, required=True)
    parser.add_argument("--claims", type=Path, nargs="+", required=True)
    route = parser.add_mutually_exclusive_group(required=True)
    route.add_argument("--plan", type=Path)
    route.add_argument("--llm-config", type=Path)
    parser.add_argument("--plan-out", type=Path)
    parser.add_argument("--max-claims", type=int, default=500)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()

    try:
        request = load_data(args.request)
        request_validation = validate_request(request)
        if not request_validation["valid"]:
            raise ValueError("request validation failed: " + "; ".join(request_validation["errors"]))
        claims = read_jsonl(args.claims)
        completion_validation = validate_completion_file(args.search_completion, require_complete=True)
        if not completion_validation["valid"]:
            raise ValueError("invalid search completion: " + "; ".join(completion_validation["errors"]))
        completion = completion_validation["data"]
        retained_source_index = completion_validation["artifact_paths"].get("source_index")
        if not retained_source_index or sha256(args.source_index) != sha256(retained_source_index):
            raise ValueError("source index does not match the retained sources used for citation chasing")
        candidates_path = completion_validation["artifact_paths"]["candidates"]
        screening_path = completion_validation["artifact_paths"]["screening_ledger"]
        search_candidates = read_jsonl([candidates_path])
        search_screening = read_screening(screening_path)
        sources, artifacts, coverage, source_selections = load_source_index(args.source_index, args.output.parent)
        if args.plan:
            plan = load_data(args.plan)
        else:
            plan = generate_plan(request, sources, claims, LLMRuntime(args.llm_config), args.max_claims)
            plan_path = args.plan_out or args.output.with_name("reconciliation-plan.json")
            write_json(plan_path, plan)
        template, compilation_report = compile_template(
            request,
            sources,
            artifacts,
            coverage,
            claims,
            plan,
            source_selections=source_selections,
            search_completion=completion,
            search_candidates=search_candidates,
            search_screening=search_screening,
            search_completion_sha256=sha256(args.search_completion),
        )
        validation = validate_template(template, args.output.resolve().parent)
        if not validation["valid"]:
            raise ValueError("compiled canonical template failed validation: " + "; ".join(validation["errors"]))
        compilation_report["granularity_audit"] = {
            key: validation["metrics"].get(key)
            for key in (
                "leaf_fields", "max_field_depth", "atomic_leaf_claims",
                "atomic_leaf_coverage", "open_text_leaf_fields", "compound_leaf_fields",
            )
        }
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(yaml.safe_dump(template, allow_unicode=True, sort_keys=False, width=120), encoding="utf-8")
        report_path = args.report or args.output.with_name("compilation-report.json")
        write_json(report_path, {**compilation_report, "canonical_validation": validation})
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"output": str(args.output), **compilation_report}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
