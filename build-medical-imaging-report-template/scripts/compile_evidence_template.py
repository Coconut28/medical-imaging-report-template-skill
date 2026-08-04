#!/usr/bin/env python3
"""Reconcile atomic evidence claims and deterministically compile canonical template YAML."""

from __future__ import annotations

import argparse
import hashlib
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
from finalize_extraction import sha256 as extraction_sha256
from finalize_extraction import validate_completion_file as validate_extraction_completion_file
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
REPORT_CONTENT_CLAIM_TYPES = {
    "field_requirement", "measurement", "value_set", "conditional_rule", "research_candidate",
}
ATOMIC_IDENTITY_CLAIM_TYPES = {"field_requirement", "measurement", "research_candidate"}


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
    original_path = raw.get("_extracted_candidate_path", raw.get("candidate_path", []))
    original_field = raw.get("_extracted_candidate_field", raw.get("candidate_field", ""))
    candidate = ".".join([*original_path, original_field]).strip(".")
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


def atomic_identity(claim: Dict[str, Any]) -> Optional[str]:
    if claim.get("claim_type") not in ATOMIC_IDENTITY_CLAIM_TYPES:
        return None
    field = str(claim.get("candidate_field", "")).strip().casefold()
    if not field:
        return None
    path = [str(item).strip().casefold() for item in claim.get("candidate_path", []) if str(item).strip()]
    return ".".join([*path, field])


def validate_extraction_completions(
    completion_paths: Sequence[Path],
    claim_paths: Sequence[Path],
    request_path: Path,
    source_ids: Set[str],
) -> Dict[str, Any]:
    validations = []
    bound_claim_paths: Set[Path] = set()
    covered_sources: Set[str] = set()
    completion_hashes: List[str] = []
    total_claims = 0
    total_reviewed = 0
    for path in completion_paths:
        validation = validate_extraction_completion_file(path, require_complete=True)
        if not validation["valid"]:
            raise ValueError(
                f"invalid extraction completion {path}: " + "; ".join(validation["errors"])
            )
        artifact_paths = validation["artifact_paths"]
        if extraction_sha256(artifact_paths["request"]) != extraction_sha256(request_path):
            raise ValueError(f"extraction completion {path}: request does not match compilation request")
        bound_claim_paths.add(artifact_paths["claims"].resolve())
        data = validation["data"]
        covered_sources.update(data.get("source_metrics", {}))
        total_claims += int(data["metrics"]["claims"])
        total_reviewed += int(data["metrics"]["reviewed_claims"])
        completion_hashes.append(extraction_sha256(path))
        validations.append(validation)
    supplied_claim_paths = {path.resolve() for path in claim_paths}
    if bound_claim_paths != supplied_claim_paths:
        missing = sorted(str(path) for path in supplied_claim_paths - bound_claim_paths)
        extra = sorted(str(path) for path in bound_claim_paths - supplied_claim_paths)
        raise ValueError(
            "--claims must match the claim artifacts bound by --extraction-completion; "
            f"missing={missing} extra={extra}"
        )
    if covered_sources != source_ids:
        missing = sorted(source_ids - covered_sources)
        unknown = sorted(covered_sources - source_ids)
        raise ValueError(
            "extraction completions must cover every retained source exactly; "
            f"missing={missing} unknown={unknown}"
        )
    return {
        "status": "complete",
        "completion_sha256s": sorted(completion_hashes),
        "completion_files": len(validations),
        "sources": len(covered_sources),
        "sources_with_claims": len(covered_sources),
        "claims": total_claims,
        "reviewed_claims": total_reviewed,
    }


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
    extraction_completion: Optional[Dict[str, Any]] = None,
    claim_identity_overrides: Optional[Dict[str, Tuple[List[str], str]]] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    validate_plan(plan)
    validate_source_selections(
        sources,
        source_selections,
        search_completion,
        search_candidates,
        search_screening,
    )
    if claim_identity_overrides:
        effective_claims = []
        for original in claims:
            claim = dict(original)
            override = claim_identity_overrides.get(str(claim.get("claim_id", "")))
            if override:
                claim["_extracted_candidate_path"] = list(claim.get("candidate_path", []))
                claim["_extracted_candidate_field"] = claim.get("candidate_field", "")
                claim["candidate_path"], claim["candidate_field"] = list(override[0]), override[1]
                note = str(claim.get("verification_note", "")).strip()
                claim["verification_note"] = (note + "; " if note else "") + "canonical identity approved by Claim consolidation"
            effective_claims.append(claim)
        claims = effective_claims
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
        if planned["data_type"] not in {"object", "array"} and not planned["claim_ids"]:
            raise ValueError(f"field {planned['id']}: typed leaf requires at least one Claim")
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

    atomic_report_claims = {
        claim_id for claim_id, claim in claim_by_id.items()
        if claim.get("claim_type") in REPORT_CONTENT_CLAIM_TYPES
        and claim.get("data_type") not in {"object", "array", "unknown"}
        and claim.get("review_status") != "rejected"
    }
    illegally_dropped = sorted(atomic_report_claims & set(dropped_ids))
    if illegally_dropped:
        raise ValueError(
            "atomic report-content claims cannot be dropped; map them to typed leaf fields: "
            + ", ".join(illegally_dropped)
        )
    field_supported_sources = {
        claim_by_id[claim_id]["source_id"] for claim_id in used_claims | conflict_claims
    }
    unused_sources = sorted(set(source_by_id) - field_supported_sources)
    if unused_sources:
        raise ValueError(
            "every retained source must support at least one compiled field or field conflict; remove non-contributing "
            "sources from source-index and regenerate search completion, or reconcile their claims: "
            + ", ".join(unused_sources)
        )

    identity_groups: Dict[str, List[str]] = defaultdict(list)
    for claim_id in used_claims:
        identity = atomic_identity(claim_by_id[claim_id])
        if identity:
            identity_groups[identity].append(claim_id)
    planned_by_id = {field["id"]: field for field in plan["fields"]}
    for identity, claim_ids in sorted(identity_groups.items()):
        if len({claim_by_id[claim_id]["source_id"] for claim_id in claim_ids}) < 2:
            continue
        common_targets = set(targets_by_claim[claim_ids[0]])
        for claim_id in claim_ids[1:]:
            common_targets &= set(targets_by_claim[claim_id])
        common_leaf_targets = {
            field_id for field_id in common_targets
            if planned_by_id.get(field_id, {}).get("data_type") not in {"object", "array"}
        }
        if not common_leaf_targets:
            raise ValueError(
                f"compatible multi-source claims for {identity} must share one typed leaf field: "
                + ", ".join(sorted(claim_ids))
            )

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
            "extraction_completion": extraction_completion or {
                "status": "incomplete",
                "reason": "No verified extraction-completion artifacts were supplied to the compiler function.",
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
        "field_supported_sources": len(field_supported_sources),
        "source_field_utilization": len(field_supported_sources) / len(sources),
        "multi_claim_fields": sum(len(field["claim_ids"]) > 1 for field in plan["fields"]),
        "atomic_report_claims": len(atomic_report_claims),
        "atomic_report_claims_compiled": len(atomic_report_claims & used_claims),
    }
    return template, report


def compact_claim_group(group: Dict[str, Any]) -> Dict[str, Any]:
    return {
        key: group.get(key)
        for key in (
            "canonical_claim_id", "concept_id", "claim_type", "candidate_path",
            "candidate_field", "definition", "data_type", "laterality", "scenario_scope",
            "activation_condition", "dependencies", "conflict_refs",
        )
    }


def compact_tree_request(request: Dict[str, Any]) -> Dict[str, Any]:
    return {
        key: request[key]
        for key in ("scenario", "template_architecture", "localization", "policies")
        if key in request
    }


def compact_claim_conflict(conflict: Dict[str, Any]) -> Dict[str, Any]:
    return {
        key: conflict.get(key)
        for key in (
            "conflict_id", "concept_id", "canonical_claim_ids", "dimensions", "resolution_hint",
        )
    }


def tree_model_identity(runtime: Optional[LLMRuntime], agent_model_id: str) -> Dict[str, Any]:
    if runtime:
        route = runtime.route("evidence_reconciliation")
        return {
            "provider": route["provider_name"], "model": route["model"],
            "protocol": route.get("protocol"), "base_url": route.get("base_url"),
            "generation": runtime.config.get("generation", {}),
        }
    return {"provider": "agent_default", "model": agent_model_id}


def tree_run_fingerprint(
    request: Dict[str, Any], groups: Sequence[Dict[str, Any]], conflicts: Sequence[Dict[str, Any]], model: Dict[str, Any]
) -> str:
    payload = {
        "version": "tree-plan-run-v1", "prompt": get_prompt("evidence_reconciliation"),
        "request": request, "groups": [compact_claim_group(group) for group in groups],
        "conflicts": [compact_claim_conflict(conflict) for conflict in conflicts], "model": model,
    }
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()


def validate_claim_group_artifacts(
    groups_path: Path,
    conflicts_path: Path,
    completion_path: Path,
    claim_paths: Sequence[Path],
    claims: Sequence[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    completion = load_data(completion_path)
    if completion.get("status") != "complete" or completion.get("completion_version") != "claim-consolidation-completion-v1":
        raise ValueError("Claim consolidation completion is not complete or uses an unsupported version")
    artifacts = completion.get("artifacts", {})
    supplied_claims = {path.resolve(): extraction_sha256(path) for path in claim_paths}
    bound_claims = {
        Path(item["path"]).resolve(): str(item["sha256"])
        for item in artifacts.get("claims", []) if isinstance(item, dict)
    }
    if supplied_claims != bound_claims:
        raise ValueError("Claim consolidation completion does not bind the supplied raw Claim files")
    for key, path in (("canonical_claim_groups", groups_path), ("conflicts", conflicts_path)):
        record = artifacts.get(key, {})
        if Path(str(record.get("path", ""))).resolve() != path.resolve() or str(record.get("sha256", "")) != extraction_sha256(path):
            raise ValueError(f"Claim consolidation completion does not bind {key}")
    claim_map_record = artifacts.get("claim_map", {})
    claim_map_path = Path(str(claim_map_record.get("path", "")))
    if not claim_map_path.is_file() or str(claim_map_record.get("sha256", "")) != extraction_sha256(claim_map_path):
        raise ValueError("Claim consolidation completion does not bind an intact Claim map")
    groups = read_jsonl([groups_path])
    conflicts = read_jsonl([conflicts_path])
    claim_map = read_jsonl([claim_map_path])
    group_ids = [str(group.get("canonical_claim_id", "")) for group in groups]
    if not groups or not all(group_ids) or len(group_ids) != len(set(group_ids)):
        raise ValueError("Canonical Claim groups must be non-empty with unique IDs")
    raw_claim_ids = {str(claim["claim_id"]) for claim in claims}
    member_ids = [str(claim_id) for group in groups for claim_id in group.get("member_claim_ids", [])]
    if len(member_ids) != len(set(member_ids)) or set(member_ids) != raw_claim_ids:
        raise ValueError("Canonical Claim groups must partition every raw Claim exactly once")
    mapped_ids = [str(row.get("claim_id", "")) for row in claim_map]
    if len(mapped_ids) != len(set(mapped_ids)) or set(mapped_ids) != raw_claim_ids:
        raise ValueError("Claim map must map every raw Claim exactly once")
    claim_by_id = {str(claim["claim_id"]): claim for claim in claims}
    expected_group_by_claim = {
        str(claim_id): str(group["canonical_claim_id"])
        for group in groups for claim_id in group["member_claim_ids"]
    }
    if any(str(row.get("canonical_claim_id", "")) != expected_group_by_claim[str(row["claim_id"])] for row in claim_map):
        raise ValueError("Claim map disagrees with canonical Claim-group membership")
    for group in groups:
        expected_sources = sorted({str(claim_by_id[value]["source_id"]) for value in group["member_claim_ids"]})
        if sorted(map(str, group.get("source_ids", []))) != expected_sources:
            raise ValueError(f"Claim group {group['canonical_claim_id']}: source union does not match members")
    conflict_ids = [str(row.get("conflict_id", "")) for row in conflicts]
    if len(conflict_ids) != len(set(conflict_ids)):
        raise ValueError("Canonical Claim conflicts contain duplicate IDs")
    group_by_id = {str(group["canonical_claim_id"]): group for group in groups}
    for conflict in conflicts:
        conflict_group_ids = list(map(str, conflict.get("canonical_claim_ids", [])))
        if len(conflict_group_ids) < 2 or not set(conflict_group_ids) <= set(group_by_id):
            raise ValueError(f"Claim conflict {conflict.get('conflict_id')}: invalid canonical Claim groups")
        expected_members = sorted({
            str(claim_id) for group_id in conflict_group_ids
            for claim_id in group_by_id[group_id]["member_claim_ids"]
        })
        expected_sources = sorted({
            str(source_id) for group_id in conflict_group_ids
            for source_id in group_by_id[group_id]["source_ids"]
        })
        if sorted(map(str, conflict.get("member_claim_ids", []))) != expected_members:
            raise ValueError(f"Claim conflict {conflict['conflict_id']}: member union does not match groups")
        if sorted(map(str, conflict.get("source_ids", []))) != expected_sources:
            raise ValueError(f"Claim conflict {conflict['conflict_id']}: source union does not match groups")
        for group_id in conflict_group_ids:
            if conflict["conflict_id"] not in group_by_id[group_id].get("conflict_refs", []):
                raise ValueError(f"Claim conflict {conflict['conflict_id']}: missing group back-reference")
    return groups, conflicts


def validate_tree_plan(
    plan: Dict[str, Any],
    groups: Sequence[Dict[str, Any]],
    conflicts: Sequence[Dict[str, Any]],
    request: Dict[str, Any],
    expected_fingerprint: str,
    *,
    require_placed: bool = True,
) -> None:
    errors = schema_errors(plan, "tree-plan.schema.json")
    if errors:
        raise ValueError("invalid tree plan: " + "; ".join(errors))
    if plan["tree_plan_run_fingerprint"] != expected_fingerprint:
        raise ValueError("tree plan fingerprint does not match the current prompt/model/input")
    group_ids = {str(group["canonical_claim_id"]) for group in groups}
    placed = [str(value) for node in plan["nodes"] for value in node["claim_group_ids"]]
    unplaced = [str(value) for value in plan["unplaced_claim_group_ids"]]
    if len(placed) != len(set(placed)):
        raise ValueError("every canonical Claim group may have only one primary tree placement")
    if set(placed) & set(unplaced) or set(placed) | set(unplaced) != group_ids:
        raise ValueError("tree plan must account for every canonical Claim group exactly once")
    if require_placed and unplaced:
        raise ValueError("tree plan has unresolved Claim-group placements: " + ", ".join(sorted(unplaced)))
    node_ids = [str(node["node_id"]) for node in plan["nodes"]]
    if len(node_ids) != len(set(node_ids)):
        raise ValueError("tree plan contains duplicate node IDs")
    node_by_id = {str(node["node_id"]): node for node in plan["nodes"]}
    group_by_id = {str(group["canonical_claim_id"]): group for group in groups}
    section_ids = {str(section["id"]) for section in plan["sections"]}
    languages = set(request["localization"]["output_languages"])
    for section in plan["sections"]:
        if not languages <= set(section["labels"]):
            raise ValueError(f"section {section['id']}: missing requested language labels")
    for node in plan["nodes"]:
        if node["section_id"] not in section_ids:
            raise ValueError(f"node {node['node_id']}: unknown section")
        parent_id = node.get("parent_id")
        if parent_id:
            parent = node_by_id.get(parent_id)
            if not parent or parent["section_id"] != node["section_id"] or parent["node_kind"] not in {"object", "array"}:
                raise ValueError(f"node {node['node_id']}: invalid parent")
        if node["node_kind"] == "leaf" and not node["claim_group_ids"]:
            raise ValueError(f"node {node['node_id']}: leaf requires canonical Claim groups")
        if node["node_kind"] != "leaf":
            for group_id in node["claim_group_ids"]:
                group = group_by_id[group_id]
                if group.get("claim_type") in REPORT_CONTENT_CLAIM_TYPES and group.get("data_type") not in {"object", "array", "unknown"}:
                    raise ValueError(f"node {node['node_id']}: atomic report-content group {group_id} requires a leaf")
        if not languages <= set(node["labels"]):
            raise ValueError(f"node {node['node_id']}: missing requested language labels")
    for node_id in node_by_id:
        seen: Set[str] = set()
        cursor = node_id
        while cursor:
            if cursor in seen:
                raise ValueError(f"tree plan parent cycle involving {node_id}")
            seen.add(cursor)
            cursor = node_by_id[cursor].get("parent_id") if cursor in node_by_id else None
    expected_conflicts = {str(row["conflict_id"]) for row in conflicts}
    placed_conflict_ids = [str(row["conflict_id"]) for row in plan["conflict_placements"]]
    if len(placed_conflict_ids) != len(set(placed_conflict_ids)) or set(placed_conflict_ids) != expected_conflicts:
        raise ValueError("tree plan must place every supplied Claim conflict exactly once")
    for row in plan["conflict_placements"]:
        unknown = set(map(str, row["node_ids"])) - set(node_by_id)
        if unknown:
            raise ValueError(f"conflict {row['conflict_id']}: unknown nodes {sorted(unknown)}")


def tree_prompt_user(
    request: Dict[str, Any], groups: Sequence[Dict[str, Any]], conflicts: Sequence[Dict[str, Any]], fingerprint: str
) -> str:
    return (
        "TREE_PLAN_RUN_FINGERPRINT:\n" + fingerprint
        + "\n\nREQUEST_JSON:\n" + json.dumps(compact_tree_request(request), ensure_ascii=False, separators=(",", ":"))
        + "\n\nCOMPACT_CANONICAL_CLAIM_GROUPS_JSON:\n"
        + json.dumps([compact_claim_group(group) for group in groups], ensure_ascii=False, separators=(",", ":"))
        + "\n\nCLAIM_CONFLICTS_JSON:\n"
        + json.dumps([compact_claim_conflict(conflict) for conflict in conflicts], ensure_ascii=False, separators=(",", ":"))
        + "\n\nOUTPUT_SCHEMA_JSON:\n"
        + json.dumps(load_data(Path(__file__).resolve().parent.parent / "references" / "tree-plan.schema.json"), ensure_ascii=False, separators=(",", ":"))
    )


def generate_tree_plan(
    request: Dict[str, Any], groups: Sequence[Dict[str, Any]], conflicts: Sequence[Dict[str, Any]],
    runtime: LLMRuntime, max_groups: int, fingerprint: str,
) -> Dict[str, Any]:
    if len(groups) > max_groups:
        raise ValueError(
            f"{len(groups)} canonical Claim groups exceed the single-pass tree-planning limit {max_groups}; "
            "split the scenario or provide a reviewed tree plan explicitly"
        )
    prompt = get_prompt("evidence_reconciliation")
    result = runtime.call_json(
        "evidence_reconciliation", prompt["system"],
        tree_prompt_user(request, groups, conflicts, fingerprint), data_class="public",
    )
    if not isinstance(result, dict):
        raise ValueError("tree planner must return a JSON object")
    validate_tree_plan(result, groups, conflicts, request, fingerprint)
    return result


def safe_cardinality(values: Set[str], *, repeated: bool) -> str:
    normalized = {value for value in values if re.match(r"^(0|1)\.\.(1|\*)$", value)}
    if len(normalized) == 1:
        return next(iter(normalized))
    return "0..*" if repeated else "0..1"


def field_data_type(groups: Sequence[Dict[str, Any]]) -> str:
    asserted = {str(group.get("data_type", "unknown")) for group in groups if group.get("data_type") not in {None, "", "unknown", "object", "array"}}
    if len(asserted) != 1:
        raise ValueError("leaf Claim groups must resolve to exactly one asserted data type")
    return next(iter(asserted))


def resolve_condition(value: str, dependencies: Sequence[str], node_ids: Sequence[str]) -> str:
    result = str(value or "").strip()
    if not result:
        return ""
    for dependency in dependencies:
        dependency = str(dependency).strip()
        if not dependency:
            continue
        matches = [node_id for node_id in node_ids if node_id == dependency or node_id.endswith("." + dependency)]
        if len(matches) == 1:
            result = re.sub(rf"(?<![a-zA-Z0-9_.]){re.escape(dependency)}(?![a-zA-Z0-9_.])", matches[0], result)
    return result


def expand_tree_plan(
    tree_plan: Dict[str, Any], groups: Sequence[Dict[str, Any]], conflicts: Sequence[Dict[str, Any]],
    claims: Sequence[Dict[str, Any]], sources: Sequence[Dict[str, Any]], request: Dict[str, Any],
) -> Dict[str, Any]:
    group_by_id = {str(group["canonical_claim_id"]): group for group in groups}
    claim_by_id = {str(claim["claim_id"]): claim for claim in claims}
    source_by_id = {str(source["source_id"]): source for source in sources}
    languages = request["localization"]["output_languages"]
    node_ids = [str(node["node_id"]) for node in tree_plan["nodes"]]
    fields: List[Dict[str, Any]] = []
    for node in tree_plan["nodes"]:
        selected_groups = [group_by_id[value] for value in node["claim_group_ids"]]
        raw_claim_ids = sorted({claim_id for group in selected_groups for claim_id in group["member_claim_ids"]})
        raw_claims = [claim_by_id[value] for value in raw_claim_ids]
        if node["node_kind"] in {"object", "array"}:
            data_type = node["node_kind"]
        else:
            data_type = field_data_type(selected_groups)
        inferred = any(claim.get("extraction_mode") != "explicit" or claim.get("claim_type") == "research_candidate" for claim in raw_claims)
        authoritative = any(source_by_id[claim["source_id"]].get("authority_tier") in CONTENT_TIERS for claim in raw_claims)
        usage_class = "research_extension" if inferred or (raw_claims and not authoritative) else "clinical_core"
        if not raw_claims:
            usage_class = "workflow_metadata"
        levels = {str(claim.get("requirement_level", "descriptive")) for claim in raw_claims}
        requiredness = next((value for value in ("required", "recommended", "conditional", "optional") if value in levels), "optional")
        conditions = {str(claim.get("activation_condition", "")).strip() for claim in raw_claims if str(claim.get("activation_condition", "")).strip()}
        if len(conditions) > 1:
            raise ValueError(f"node {node['node_id']}: incompatible activation conditions require separate leaves")
        dependencies = sorted({str(dep) for claim in raw_claims for dep in claim.get("dependencies", [])})
        condition = resolve_condition(next(iter(conditions), ""), dependencies, node_ids)
        if condition:
            requiredness = "conditional"
        laterality_values = {str(claim.get("laterality", "unknown")) for claim in raw_claims}
        laterality = "left_right" if "left_right" in laterality_values or {"left", "right"} <= laterality_values else (
            "bilateral" if "bilateral" in laterality_values else "none"
        )
        repeated = node["node_kind"] == "array" or laterality == "left_right" or any(str(claim.get("cardinality", "")).endswith("*") for claim in raw_claims)
        definitions = {}
        base_definition = next((str(group.get("definition", "")) for group in selected_groups if str(group.get("definition", "")).strip()), "")
        for language in languages:
            definitions[language] = base_definition if language == "en" and base_definition else node["labels"][language]
        planned: Dict[str, Any] = {
            "id": node["node_id"], "section_id": node["section_id"],
            "claim_ids": raw_claim_ids, "labels": node["labels"], "definition": definitions,
            "data_type": data_type, "usage_class": usage_class, "requiredness": requiredness,
            "cardinality": safe_cardinality({str(claim.get("cardinality", "")) for claim in raw_claims}, repeated=repeated),
            "allowed_states": ["reported"] if data_type in {"object", "array", "string", "text", "code", "date", "datetime", "integer", "decimal", "choice", "multichoice"} else (
                ["measured", "not_assessed", "not_applicable", "unknown"] if data_type == "quantity"
                else ["present", "absent", "indeterminate", "not_assessed", "not_applicable", "unknown"]
            ),
            "rendering": {"style": "table" if data_type == "array" else ("paragraph" if data_type == "text" else "line")},
        }
        if node.get("parent_id"):
            planned["parent_id"] = node["parent_id"]
        anatomy_path = node.get("anatomy_path") or [part for part in node["node_id"].split(".")[1:] if part]
        if anatomy_path:
            planned["anatomy_path"] = anatomy_path
        if laterality != "none":
            planned["laterality"] = laterality
        if condition:
            planned["condition"] = condition
        if usage_class == "research_extension":
            planned["research_context"] = {"task": "evidence-supported template extension", "maturity": "exploratory"}
        if data_type in {"choice", "multichoice"}:
            values = []
            seen_values: Set[str] = set()
            for claim in raw_claims:
                for value in claim.get("allowed_values", []):
                    code = str(value).strip()
                    if code and code.casefold() not in seen_values:
                        seen_values.add(code.casefold())
                        values.append({"code": code, "display": {language: code for language in languages}})
            if not values:
                raise ValueError(f"node {node['node_id']}: choice requires evidence-backed allowed values")
            planned["value_set"] = values
        if data_type == "quantity":
            units = {str(claim.get("unit", "")).strip() for claim in raw_claims if str(claim.get("unit", "")).strip()}
            if len(units) != 1:
                raise ValueError(f"node {node['node_id']}: quantity requires one compatible evidence-backed unit")
            unit = next(iter(units))
            methods = {str(claim.get("measurement_method", "")).strip() for claim in raw_claims if str(claim.get("measurement_method", "")).strip()}
            if len(methods) > 1:
                raise ValueError(f"node {node['node_id']}: measurement-method variants require separate leaves")
            planned["unit"] = unit
            planned["measurement"] = {
                "quantity_kind": str(selected_groups[0].get("candidate_field") or node["node_id"].split(".")[-1]),
                "canonical_unit": unit,
                "reference_curve_required": any(bool(claim.get("reference_standard")) for claim in raw_claims),
                "gestational_age_dependent": any("gestational" in json.dumps(claim.get("scenario_scope", {})).casefold() for claim in raw_claims),
                "percentile_supported": any("percentile" in str(claim.get("candidate_field", "")).casefold() for claim in raw_claims),
                "repeatability": "left_right" if laterality == "left_right" else ("multi_instance" if repeated else "single"),
            }
            if methods:
                planned["measurement"]["method"] = next(iter(methods))
        fields.append(planned)

    conflict_by_id = {str(row["conflict_id"]): row for row in conflicts}
    canonical_conflicts = []
    for placement in tree_plan["conflict_placements"]:
        conflict = conflict_by_id[placement["conflict_id"]]
        claim_ids = sorted({claim_id for group_id in conflict["canonical_claim_ids"] for claim_id in group_by_id[group_id]["member_claim_ids"]})
        canonical_conflicts.append({
            "conflict_id": conflict["conflict_id"], "field_ids": placement["node_ids"],
            "claim_ids": claim_ids,
            "issue": "Conflicting canonical Claim variants: " + ", ".join(conflict.get("dimensions", [])),
            "resolution": placement["resolution"], "rationale": placement["rationale"],
        })
    plan = {
        "plan_version": "1.0",
        "template_metadata": {
            "template_id": f"{scenario_slug(request)}-evidence-template",
            "title": tree_plan["template_title"], "version": "0.1.0",
            "license": "Research-only derived template; source licenses and citation restrictions apply.",
            "notes": ["Hierarchy planned from compact canonical Claim groups and deterministically hydrated from raw Claims."],
        },
        "sections": tree_plan["sections"], "fields": fields,
        "conflicts": canonical_conflicts, "dropped_claims": [],
    }
    validate_plan(plan)
    return plan


def claim_identity_overrides_from_groups(
    groups: Sequence[Dict[str, Any]],
) -> Dict[str, Tuple[List[str], str]]:
    by_concept: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for group in groups:
        by_concept[str(group.get("concept_id", group["canonical_claim_id"]))].append(group)
    overrides: Dict[str, Tuple[List[str], str]] = {}
    for concept_groups in by_concept.values():
        has_variants = len(concept_groups) > 1
        for group in concept_groups:
            field = str(group["candidate_field"])
            if has_variants:
                field += "__variant_" + hashlib.sha256(
                    str(group["canonical_claim_id"]).encode("utf-8")
                ).hexdigest()[:6]
            identity = (list(group["candidate_path"]), field)
            for claim_id in group["member_claim_ids"]:
                overrides[str(claim_id)] = identity
    return overrides


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--request", type=Path, required=True)
    parser.add_argument("--source-index", type=Path, required=True)
    parser.add_argument("--search-completion", type=Path, required=True)
    parser.add_argument("--claims", type=Path, nargs="+", required=True)
    parser.add_argument("--extraction-completion", type=Path, nargs="+", required=True)
    parser.add_argument("--claim-groups", type=Path)
    parser.add_argument("--claim-conflicts", type=Path)
    parser.add_argument("--claim-consolidation-completion", type=Path)
    route = parser.add_mutually_exclusive_group(required=True)
    route.add_argument("--plan", type=Path)
    route.add_argument("--tree-plan", type=Path)
    route.add_argument("--llm-config", type=Path)
    route.add_argument("--prepare-only", type=Path, help="Write one isolated agent-default tree-planning task and stop.")
    parser.add_argument("--agent-model-id", default=os.getenv("AGENT_MODEL_ID", ""))
    parser.add_argument("--plan-out", type=Path)
    parser.add_argument("--tree-plan-out", type=Path)
    parser.add_argument("--max-groups", type=int, default=500)
    parser.add_argument("--max-claims", type=int, dest="max_groups", default=500, help=argparse.SUPPRESS)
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
        extraction_completion = validate_extraction_completions(
            args.extraction_completion,
            args.claims,
            args.request,
            {str(source["source_id"]) for source in sources},
        )
        identity_overrides = None
        claim_consolidation_record = None
        if args.plan:
            plan = load_data(args.plan)
        else:
            if not args.claim_groups or not args.claim_conflicts or not args.claim_consolidation_completion:
                raise ValueError(
                    "tree reconciliation requires --claim-groups, --claim-conflicts, and "
                    "--claim-consolidation-completion"
                )
            groups, claim_conflicts = validate_claim_group_artifacts(
                args.claim_groups, args.claim_conflicts, args.claim_consolidation_completion,
                args.claims, claims,
            )
            claim_consolidation_data = load_data(args.claim_consolidation_completion)
            claim_consolidation_record = {
                "status": "complete",
                "completion_sha256": extraction_sha256(args.claim_consolidation_completion),
                "canonical_claim_groups": len(groups),
                "conflicts": len(claim_conflicts),
                "metrics": claim_consolidation_data.get("metrics", {}),
            }
            runtime = LLMRuntime(args.llm_config) if args.llm_config else None
            if not runtime and not str(args.agent_model_id).strip():
                raise ValueError("--agent-model-id is required for agent-default tree reconciliation")
            identity = tree_model_identity(runtime, str(args.agent_model_id).strip())
            fingerprint = tree_run_fingerprint(request, groups, claim_conflicts, identity)
            if args.prepare_only:
                prompt = get_prompt("evidence_reconciliation")
                write_json(args.prepare_only, {
                    "task_id": "evidence_reconciliation_tree_0001",
                    "tree_plan_run_fingerprint": fingerprint,
                    "system_prompt": prompt["system"],
                    "user_prompt": tree_prompt_user(request, groups, claim_conflicts, fingerprint),
                    "output_contract": prompt["output_contract"],
                    "model_identity": identity,
                    "isolation": {
                        "conversation_history_allowed": False,
                        "fresh_context_required": True,
                        "input_scope": "system_prompt + request + compact Claim groups + conflicts + output schema only",
                    },
                })
                print(f"PASS: wrote isolated tree-planning task to {args.prepare_only}")
                return 0
            if args.tree_plan:
                tree_plan = load_data(args.tree_plan)
                validate_tree_plan(tree_plan, groups, claim_conflicts, request, fingerprint)
            else:
                tree_plan = generate_tree_plan(
                    request, groups, claim_conflicts, runtime, args.max_groups, fingerprint
                )
            tree_plan_path = args.tree_plan_out or args.output.with_name("tree-plan.json")
            write_json(tree_plan_path, tree_plan)
            plan = expand_tree_plan(tree_plan, groups, claim_conflicts, claims, sources, request)
            identity_overrides = claim_identity_overrides_from_groups(groups)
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
            extraction_completion=extraction_completion,
            claim_identity_overrides=identity_overrides,
        )
        if claim_consolidation_record:
            compilation_report["claim_consolidation"] = claim_consolidation_record
            template["quality"].setdefault("notes", []).append(
                "Raw Claims were mapped through a hash-bound canonical Claim-consolidation ledger before compact tree planning."
            )
        validation = validate_template(template, args.output.resolve().parent)
        if not validation["valid"]:
            raise ValueError("compiled canonical template failed validation: " + "; ".join(validation["errors"]))
        compilation_report["granularity_audit"] = {
            key: validation["metrics"].get(key)
            for key in (
                "leaf_fields", "max_field_depth", "atomic_leaf_claims",
                "atomic_leaf_coverage", "open_text_leaf_fields", "compound_leaf_fields",
                "structured_leaf_fields", "structured_leaf_ratio", "source_field_utilization",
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
