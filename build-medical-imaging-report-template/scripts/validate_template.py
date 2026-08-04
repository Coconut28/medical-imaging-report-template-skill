#!/usr/bin/env python3
"""Validate schema, provenance, localization, and safety invariants."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from _common import load_data, schema_errors, write_json
from finalize_extraction import sha256 as extraction_artifact_sha256
from finalize_extraction import validate_completion_file as validate_extraction_completion_file
from finalize_search import sha256 as search_artifact_sha256
from finalize_search import validate_completion_file


REFERENCE = r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+"
CONDITION_CLAUSE = re.compile(
    rf"^\s*(?P<reference>{REFERENCE})\s*(?:"
    r"(?P<binary>==|!=)\s*(?P<literal>'[^']*'|\"[^\"]*\"|[A-Za-z0-9_.:+/%-]+)"
    r"|(?P<unary>is present|is absent|is recorded|is true|is false)"
    r")\s*$"
)
ATOMIC_IDENTITY_CLAIM_TYPES = {
    "field_requirement", "measurement", "research_candidate",
}
LEAF_REQUIRED_CLAIM_TYPES = {
    "field_requirement", "measurement", "value_set", "conditional_rule", "research_candidate",
}
TYPE_ASSERTING_CLAIM_TYPES = LEAF_REQUIRED_CLAIM_TYPES | {"section_requirement"}
CLAIM_TYPE_COMPATIBILITY = {
    "string": {"string", "text", "code"},
    "text": {"text", "string"},
    "integer": {"integer"},
    "decimal": {"decimal"},
    "boolean": {"boolean"},
    "date": {"date"},
    "datetime": {"datetime"},
    "code": {"code", "choice"},
    "quantity": {"quantity"},
    "choice": {"choice"},
    "multichoice": {"multichoice"},
    "object": {"object"},
    "array": {"array"},
}
NARRATIVE_SUFFIXES = {
    "summary", "impression", "recommendation", "recommendations", "history",
    "indication", "clinical_question", "reason", "limitations", "comments",
    "notes", "differential_diagnosis", "quality",
}
MEASUREMENT_OR_FACET = re.compile(
    r"\b(?:measurement|diameter|width|length|thickness|circumference|size|volume|"
    r"percentile|suv(?:max|mean|peak)?|signal|morphology|density|margin|laterality|"
    r"location|composition|extent|relationship|enhancement|flow)\b|"
    r"测量|直径|径线|宽度|长度|厚度|周长|大小|体积|百分位|摄取值|信号|形态|密度|"
    r"边缘|侧别|位置|成分|范围|关系|强化|血流",
    re.IGNORECASE,
)
NUMERIC_CONSTRAINT = re.compile(
    r"(?:[<>≤≥]=?\s*\d|\d+(?:\.\d+)?\s*(?:-|–|—|to|至)\s*\d+(?:\.\d+)?\s*"
    r"(?:mm|cm|mL|ml|%|SUV|g/mL)?|\d+(?:\.\d+)?\s*(?:mm|cm|mL|ml|%|g/mL))",
    re.IGNORECASE,
)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def leaf_paths(value: Any, prefix: str) -> Set[str]:
    if not isinstance(value, dict):
        return {prefix}
    result: Set[str] = set()
    for key, child in value.items():
        result.update(leaf_paths(child, f"{prefix}.{key}"))
    return result


def parse_condition(expression: str) -> Tuple[Set[str], List[str]]:
    clauses = re.split(r"\s+(?:and|or)\s+", expression.strip())
    references: Set[str] = set()
    errors: List[str] = []
    for clause in clauses:
        match = CONDITION_CLAUSE.fullmatch(clause)
        if not match:
            errors.append(
                f"unsupported condition clause {clause!r}; use '<field-or-scenario-path> == <literal>' "
                "or 'is present/absent/recorded/true/false'"
            )
            continue
        references.add(match.group("reference"))
    return references, errors


def dependency_cycles(graph: Dict[str, Set[str]]) -> List[List[str]]:
    state: Dict[str, int] = {}
    stack: List[str] = []
    cycles: List[List[str]] = []

    def visit(node: str) -> None:
        state[node] = 1
        stack.append(node)
        for dependency in sorted(graph.get(node, set())):
            if dependency not in graph:
                continue
            if state.get(dependency, 0) == 0:
                visit(dependency)
            elif state.get(dependency) == 1:
                start = stack.index(dependency)
                cycle = stack[start:] + [dependency]
                if cycle not in cycles:
                    cycles.append(cycle)
        stack.pop()
        state[node] = 2

    for node in sorted(graph):
        if state.get(node, 0) == 0:
            visit(node)
    return cycles


def duplicates(values: Iterable[Any]) -> Set[Any]:
    seen: Set[Any] = set()
    repeated: Set[Any] = set()
    for value in values:
        if value in seen:
            repeated.add(value)
        seen.add(value)
    return repeated


def default_paths(value: Any, prefix: str = "") -> List[str]:
    found: List[str] = []
    if isinstance(value, dict):
        for key, child in value.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            if key == "default":
                found.append(path)
            found.extend(default_paths(child, path))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            found.extend(default_paths(child, f"{prefix}[{index}]"))
    return found


def walk_field(
    section_id: str,
    field: Dict[str, Any],
    parent_id: Optional[str] = None,
    depth: int = 0,
) -> List[Tuple[str, Optional[str], int, Dict[str, Any]]]:
    rows = [(section_id, parent_id, depth, field)]
    for component in field.get("components", []):
        rows.extend(walk_field(section_id, component, field["id"], depth + 1))
    return rows


def all_fields(data: Dict[str, Any]) -> List[Tuple[str, Optional[str], int, Dict[str, Any]]]:
    rows: List[Tuple[str, Optional[str], int, Dict[str, Any]]] = []
    for section in data.get("sections", []):
        for field in section.get("fields", []):
            rows.extend(walk_field(section["id"], field))
    return rows


def claim_identity(claim: Dict[str, Any]) -> Optional[str]:
    if claim.get("claim_type") not in ATOMIC_IDENTITY_CLAIM_TYPES:
        return None
    field = str(claim.get("candidate_field", "")).strip().lower()
    if not field:
        return None
    path = [str(item).strip().lower() for item in claim.get("candidate_path", []) if str(item).strip()]
    return ".".join([*path, field])


def semantic_key(value: Any) -> str:
    return "".join(character for character in str(value).casefold() if character.isalnum())


def value_item_supported(item: Dict[str, Any], allowed_values: Set[str]) -> bool:
    variants = {
        semantic_key(item.get("code", "")),
        *(semantic_key(value) for value in item.get("display", {}).values()),
    } - {""}
    allowed = {semantic_key(value) for value in allowed_values} - {""}
    return any(
        variant == source
        or (len(variant) >= 3 and variant in source)
        or (len(source) >= 3 and source in variant)
        for variant in variants
        for source in allowed
    )


def compound_leaf_reasons(field: Dict[str, Any]) -> List[str]:
    if field.get("components") or field.get("data_type") not in {"string", "text"}:
        return []
    texts = [str(value) for value in field.get("definition", {}).values()]
    text = " ".join(texts)
    suffix = field.get("id", "").split(".")[-1]
    reasons: List[str] = []
    if NUMERIC_CONSTRAINT.search(text):
        reasons.append("numeric threshold/range or unit is embedded in free text")
    facet_count = max(
        (len({match.group(0).lower() for match in MEASUREMENT_OR_FACET.finditer(part)}) for part in texts),
        default=0,
    )
    if facet_count >= 2 and suffix not in NARRATIVE_SUFFIXES:
        reasons.append("multiple independently typed measurements/facets are enumerated in free text")
    separators = max(
        max((part.count("、") for part in texts), default=0),
        max((part.count(";") for part in texts), default=0),
        max((part.count("；") for part in texts), default=0),
        max((part.count(",") for part in texts), default=0),
        max((part.count("，") for part in texts), default=0),
    )
    if separators >= 2 and suffix not in NARRATIVE_SUFFIXES:
        reasons.append("multiple reportable items are enumerated in one free-text leaf")
    return reasons


def schema_failure_granularity_diagnostics(data: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str]]:
    try:
        rows = all_fields(data)
        fields = [field for _, _, _, field in rows if isinstance(field, dict) and field.get("id")]
        leaf_fields = [field for field in fields if not field.get("components")]
        compound = [field["id"] for field in leaf_fields if compound_leaf_reasons(field)]
        metrics = {
            "schema_version": data.get("schema_version"),
            "fields": len(fields),
            "leaf_fields": len(leaf_fields),
            "max_field_depth": max((depth for _, _, depth, _ in rows), default=0),
            "open_text_leaf_fields": sum(field.get("data_type") in {"string", "text"} for field in leaf_fields),
            "compound_leaf_fields": len(compound),
            "atomic_leaf_coverage": 0.0,
        }
        warnings = [
            f"legacy granularity diagnostic: compound free-text leaf {field_id}"
            for field_id in compound[:25]
        ]
        if len(compound) > 25:
            warnings.append(f"legacy granularity diagnostic: {len(compound) - 25} additional compound leaves")
        return metrics, warnings
    except Exception as exc:
        return {}, [f"granularity diagnostics unavailable until schema errors are fixed: {exc}"]


def validate_template(
    data: Dict[str, Any],
    base_dir: Optional[Path] = None,
    *,
    release: bool = False,
    search_completion_path: Optional[Path] = None,
    extraction_completion_paths: Optional[List[Path]] = None,
) -> Dict[str, Any]:
    errors = schema_errors(data, "canonical-template.schema.json")
    warnings: List[str] = []
    metrics: Dict[str, Any] = {}

    if errors:
        metrics, diagnostic_warnings = schema_failure_granularity_diagnostics(data)
        warnings.extend(diagnostic_warnings)
        return {"valid": False, "errors": errors, "warnings": warnings, "metrics": metrics}

    languages = data["languages"]
    sources = data["sources"]
    fields_with_sections = all_fields(data)
    fields = [field for _, _, _, field in fields_with_sections]
    if not fields:
        errors.append("template requires at least one field")
    source_by_id = {source["source_id"]: source for source in sources}
    field_by_id = {field["id"]: field for field in fields}
    depth_by_id = {field["id"]: depth for _, _, depth, field in fields_with_sections}
    artifacts = data.get("source_artifacts", [])
    evidence_claims = data.get("evidence_claims", [])
    artifact_by_id = {artifact["artifact_id"]: artifact for artifact in artifacts}
    claim_by_id = {claim["claim_id"]: claim for claim in evidence_claims}
    semantic_keys = ("candidate_path", "candidate_field", "data_type")
    missing_semantics = {
        claim["claim_id"]: [key for key in semantic_keys if key not in claim]
        for claim in evidence_claims
        if any(key not in claim for key in semantic_keys)
    }
    if missing_semantics:
        preview = ", ".join(
            f"{claim_id}({'+'.join(keys)})"
            for claim_id, keys in list(sorted(missing_semantics.items()))[:10]
        )
        remainder = len(missing_semantics) - min(10, len(missing_semantics))
        errors.append(
            "atomic evidence claims require candidate_path, candidate_field, and data_type: "
            + preview
            + (f"; plus {remainder} more" if remainder else "")
        )
    container_ids = {field["id"] for field in fields if field.get("components")}
    leaf_ids = set(field_by_id) - container_ids
    scenario_paths = leaf_paths(data["scenario"], "scenario")
    dependency_graph: Dict[str, Set[str]] = {field_id: set() for field_id in field_by_id}

    if data["schema_version"] == "2.0":
        if not artifacts:
            errors.append("schema_version 2.0 requires source_artifacts")
        if not evidence_claims:
            errors.append("schema_version 2.0 requires evidence_claims")

    for path in default_paths(data):
        errors.append(f"{path}: silent defaults are prohibited")

    checks = {
        "section id": duplicates(section["id"] for section in data["sections"]),
        "section order": duplicates(section["order"] for section in data["sections"]),
        "field id": duplicates(field["id"] for field in fields),
        "source id": duplicates(source["source_id"] for source in sources),
        "artifact id": duplicates(artifact["artifact_id"] for artifact in artifacts),
        "evidence claim id": duplicates(claim["claim_id"] for claim in evidence_claims),
        "conflict id": duplicates(conflict["conflict_id"] for conflict in data["conflicts"]),
    }
    for label, repeated in checks.items():
        if repeated:
            errors.append(f"duplicate {label}: {', '.join(sorted(map(str, repeated)))}")

    localized_nodes: List[Tuple[str, Dict[str, str]]] = [
        ("template_metadata.title", data["template_metadata"]["title"]),
        ("template_metadata.disclaimer", data["template_metadata"]["disclaimer"]),
    ]
    for section in data["sections"]:
        localized_nodes.append((f"sections.{section['id']}.labels", section["labels"]))
        if section.get("description"):
            localized_nodes.append((f"sections.{section['id']}.description", section["description"]))
    for field in fields:
        localized_nodes.append((f"fields.{field['id']}.labels", field["labels"]))
        localized_nodes.append((f"fields.{field['id']}.definition", field["definition"]))
    for path, node in localized_nodes:
        missing = [language for language in languages if language not in node]
        if missing:
            errors.append(f"{path}: missing languages {', '.join(missing)}")

    active_core = 0
    sourced_core = 0
    field_referenced_claim_ids: Set[str] = set()
    multi_claim_fields = 0
    for _, _, _, field in fields_with_sections:
        field_id = field["id"]
        refs = field["source_refs"]
        claim_refs = field.get("evidence_claim_refs", [])
        field_referenced_claim_ids.update(claim_refs)
        if len(claim_refs) > 1:
            multi_claim_fields += 1
        if field["requiredness"] == "conditional" and not field.get("condition"):
            errors.append(f"fields.{field_id}: conditional field requires condition")
        if field.get("condition"):
            condition_refs, condition_errors = parse_condition(field["condition"])
            for message in condition_errors:
                errors.append(f"fields.{field_id}.condition: {message}")
            for reference in condition_refs:
                if reference in field_by_id:
                    dependency_graph[field_id].add(reference)
                elif reference not in scenario_paths:
                    errors.append(f"fields.{field_id}.condition: unknown dependency {reference}")
        if field["usage_class"] == "research_extension" and not field.get("research_context"):
            errors.append(f"fields.{field_id}: research extension requires research_context")
        if field["data_type"] in {"choice", "multichoice"} and not field.get("value_set"):
            errors.append(f"fields.{field_id}: {field['data_type']} requires an explicit evidence-backed value_set")
        if field["data_type"] == "quantity":
            measurement = field.get("measurement")
            if not measurement:
                errors.append(f"fields.{field_id}: quantity requires measurement metadata")
            elif not (field.get("unit") or measurement.get("canonical_unit")):
                errors.append(f"fields.{field_id}: quantity requires an explicit canonical unit")
        if field["data_type"] in {"object", "array"} and not field.get("components"):
            errors.append(f"fields.{field_id}: {field['data_type']} requires typed child components")
        compound_reasons = compound_leaf_reasons(field)
        for reason in compound_reasons:
            errors.append(f"fields.{field_id}: {reason}; split the supported items into typed child fields")
        if field["usage_class"] == "clinical_core":
            active_core += 1
            if not refs:
                errors.append(f"fields.{field_id}: clinical core requires source_refs")
            else:
                sourced_core += 1
            if data["schema_version"] == "2.0" and not claim_refs:
                errors.append(f"fields.{field_id}: schema 2.0 clinical core requires evidence_claim_refs")

        identities: Dict[str, List[str]] = {}
        referenced_claims: List[Dict[str, Any]] = []
        for claim_id in claim_refs:
            claim = claim_by_id.get(claim_id)
            if not claim:
                errors.append(f"fields.{field_id}: unknown evidence claim {claim_id}")
                continue
            referenced_claims.append(claim)
            if field_id not in claim["target_ids"]:
                errors.append(
                    f"fields.{field_id}: evidence claim {claim_id} does not target this field"
                )
            if field["usage_class"] == "clinical_core" and claim["extraction_mode"] != "explicit":
                errors.append(
                    f"fields.{field_id}: inferred claim {claim_id} cannot support clinical core"
                )
            if field["usage_class"] == "clinical_core" and claim["review_status"] not in {"model_checked", "human_verified"}:
                errors.append(
                    f"fields.{field_id}: claim {claim_id} must be model_checked or human_verified before supporting clinical core"
                )
            identity = claim_identity(claim)
            if identity:
                identities.setdefault(identity, []).append(claim_id)
            claim_data_type = claim.get("data_type")
            compatible = (
                CLAIM_TYPE_COMPATIBILITY.get(claim_data_type)
                if claim.get("claim_type") in TYPE_ASSERTING_CLAIM_TYPES
                else None
            )
            if compatible and field["data_type"] not in compatible:
                errors.append(
                    f"fields.{field_id}: atomic claim {claim_id} has data_type {claim_data_type} "
                    f"but target field uses {field['data_type']}"
                )

        if field_id in leaf_ids and len(identities) > 1:
            details = ", ".join(
                f"{identity} ({'/'.join(claim_ids)})"
                for identity, claim_ids in sorted(identities.items())
            )
            errors.append(
                f"fields.{field_id}: multiple atomic candidate identities were merged into one leaf: {details}"
            )
        if field["data_type"] in {"choice", "multichoice"} and field.get("value_set"):
            supported_values = {
                str(value).strip().lower()
                for claim in referenced_claims
                for value in claim.get("allowed_values", [])
                if str(value).strip()
            }
            if not supported_values:
                errors.append(
                    f"fields.{field_id}: value_set has no atomic Claim with explicit allowed_values"
                )
            else:
                unsupported = [
                    item.get("code", "") for item in field["value_set"]
                    if not value_item_supported(item, supported_values)
                ]
                if unsupported:
                    errors.append(
                        f"fields.{field_id}: value_set options lack atomic allowed_values support: "
                        + ", ".join(map(str, unsupported))
                    )
        if field["data_type"] == "quantity":
            field_unit = field.get("unit") or field.get("measurement", {}).get("canonical_unit", "")
            claim_units = {
                str(claim.get("unit", "")).strip().lower()
                for claim in referenced_claims
                if str(claim.get("unit", "")).strip()
            }
            if field_unit and str(field_unit).strip().lower() not in claim_units:
                errors.append(
                    f"fields.{field_id}: quantity unit {field_unit!r} is not supported by an atomic Claim unit"
                )
        if field["usage_class"] == "clinical_core" and field_id in leaf_ids:
            atomic_support = [
                claim for claim in referenced_claims
                if claim.get("claim_type") in LEAF_REQUIRED_CLAIM_TYPES
                and claim.get("data_type") not in {"object", "array", "unknown"}
            ]
            if not atomic_support:
                errors.append(
                    f"fields.{field_id}: clinical-core leaf requires at least one atomic report-content Claim"
                )
        if field_id in leaf_ids and field["data_type"] in {"string", "text"}:
            suffix = field_id.split(".")[-1]
            if suffix in NARRATIVE_SUFFIXES:
                narrative_support = [
                    claim for claim in referenced_claims
                    if claim.get("extraction_mode") == "explicit"
                    and str(claim.get("candidate_field", "")).casefold() in NARRATIVE_SUFFIXES
                    and "narrative" in claim.get("coverage_tags", [])
                ]
                if not narrative_support:
                    errors.append(
                        f"fields.{field_id}: narrative free text requires an explicit atomic Claim "
                        "tagged narrative; free text cannot substitute for unmodeled structures or facets"
                    )

        resolved_sources = []
        for ref in refs:
            source = source_by_id.get(ref["source_id"])
            if not source:
                errors.append(f"fields.{field_id}: unknown source {ref['source_id']}")
                continue
            resolved_sources.append(source)
            if field["usage_class"] == "clinical_core" and source["status"] == "superseded":
                errors.append(f"fields.{field_id}: clinical core uses superseded source {source['source_id']}")

        if field["usage_class"] == "clinical_core" and resolved_sources:
            if not any(source["authority_tier"] in {"A", "B", "C", "D"} for source in resolved_sources):
                errors.append(
                    f"fields.{field_id}: clinical core needs at least one tier A-D content source"
                )
        for term in field.get("terminology", []):
            if term["verification_status"] == "unverified":
                warnings.append(f"fields.{field_id}: unverified terminology mapping {term['system']}|{term['code']}")

        if field.get("components") and field["data_type"] not in {"object", "array"}:
            errors.append(f"fields.{field_id}: components require object or array data_type")
        if field.get("measurement") and field["data_type"] not in {"quantity", "decimal", "integer", "object"}:
            errors.append(f"fields.{field_id}: measurement metadata requires a numeric or object data_type")
        for rule_index, rule in enumerate(field.get("activation_rules", [])):
            rule_refs, rule_errors = parse_condition(rule["when"])
            for message in rule_errors:
                errors.append(f"fields.{field_id}.activation_rules[{rule_index}].when: {message}")
            for reference in rule_refs:
                if reference in field_by_id:
                    dependency_graph[field_id].add(reference)
                elif reference not in scenario_paths:
                    errors.append(
                        f"fields.{field_id}.activation_rules[{rule_index}].when: unknown dependency {reference}"
                    )
            for ref in rule.get("source_refs", []):
                if ref["source_id"] not in source_by_id:
                    errors.append(
                        f"fields.{field_id}.activation_rules[{rule_index}]: unknown source {ref['source_id']}"
                    )

    for cycle in dependency_cycles(dependency_graph):
        errors.append("conditional dependency cycle: " + " -> ".join(cycle))

    for artifact in artifacts:
        if artifact["source_id"] not in source_by_id:
            errors.append(
                f"source artifact {artifact['artifact_id']}: unknown source {artifact['source_id']}"
            )
        if base_dir is not None and artifact["retrieval_status"] != "unavailable":
            artifact_path = Path(artifact["local_path"])
            if not artifact_path.is_absolute():
                artifact_path = base_dir / artifact_path
            if not artifact_path.is_file():
                errors.append(
                    f"source artifact {artifact['artifact_id']}: missing local file {artifact['local_path']}"
                )
            elif artifact.get("sha256") and sha256(artifact_path) != artifact["sha256"]:
                errors.append(f"source artifact {artifact['artifact_id']}: SHA-256 mismatch")
    for claim in evidence_claims:
        if claim["source_id"] not in source_by_id:
            errors.append(f"evidence claim {claim['claim_id']}: unknown source {claim['source_id']}")
        artifact = artifact_by_id.get(claim["artifact_id"])
        if not artifact:
            errors.append(
                f"evidence claim {claim['claim_id']}: unknown artifact {claim['artifact_id']}"
            )
        elif artifact["source_id"] != claim["source_id"]:
            errors.append(
                f"evidence claim {claim['claim_id']}: artifact/source mismatch"
            )
        for target_id in claim["target_ids"]:
            if target_id not in field_by_id and target_id not in {section["id"] for section in data["sections"]}:
                errors.append(
                    f"evidence claim {claim['claim_id']}: unknown target {target_id}"
                )
        if claim.get("claim_type") in LEAF_REQUIRED_CLAIM_TYPES and claim.get("data_type") in {"string", "text"}:
            claim_texts = {
                key: str(claim[key])
                for key in ("definition", "evidence_excerpt")
                if claim.get(key)
            }
            if claim_texts:
                claim_probe = {
                    "id": "claim.atomic_candidate",
                    "data_type": claim.get("data_type"),
                    "definition": claim_texts,
                }
                for reason in compound_leaf_reasons(claim_probe):
                    errors.append(
                        f"evidence claim {claim['claim_id']}: {reason}; split the source content into atomic Claims"
                    )

    claims_by_source = {
        source_id: [claim for claim in evidence_claims if claim.get("source_id") == source_id]
        for source_id in source_by_id
    }
    conflict_claim_ids = {
        claim_id for conflict in data["conflicts"] for claim_id in conflict.get("claim_ids", [])
    }
    field_or_conflict_claim_ids = field_referenced_claim_ids | conflict_claim_ids
    field_claim_sources = {
        claim_by_id[claim_id]["source_id"]
        for claim_id in field_or_conflict_claim_ids
        if claim_id in claim_by_id
    }
    for source_id, rows in claims_by_source.items():
        if not rows:
            errors.append(f"source {source_id}: retained source has zero evidence claims")
        if source_id not in field_claim_sources:
            errors.append(f"source {source_id}: retained source is not used by any field or field conflict")

    leaf_required_claims = [
        claim for claim in evidence_claims
        if claim.get("claim_type") in LEAF_REQUIRED_CLAIM_TYPES
        and claim.get("data_type") not in {"object", "array", "unknown"}
    ]
    leaf_covered_claims = 0
    for claim in leaf_required_claims:
        leaf_targets = [target_id for target_id in claim["target_ids"] if target_id in leaf_ids]
        if leaf_targets:
            leaf_covered_claims += 1
        else:
            candidate = ".".join([*claim.get("candidate_path", []), claim.get("candidate_field", "")]).strip(".")
            errors.append(
                f"evidence claim {claim['claim_id']} ({candidate or 'unnamed candidate'}): "
                "atomic report content must resolve to at least one typed leaf field"
            )
        candidate_tokens = {
            semantic_key(token)
            for item in claim.get("candidate_path", [])
            for token in re.split(r"[._/\s-]+", str(item))
            if semantic_key(token)
        }
        if len(candidate_tokens) >= 2:
            for target_id in leaf_targets:
                target_tokens = {
                    semantic_key(token)
                    for token in re.split(r"[._/\s-]+", target_id)
                    if semantic_key(token)
                }
                if not candidate_tokens & target_tokens or depth_by_id.get(target_id, 0) == 0:
                    errors.append(
                        f"evidence claim {claim['claim_id']}: target {target_id} does not preserve "
                        f"the candidate hierarchy {claim.get('candidate_path', [])}"
                    )

    for source in sources:
        if source["status"] == "unknown":
            warnings.append(f"source {source['source_id']}: currentness is unknown")
        if source["license_status"] == "unknown":
            warnings.append(f"source {source['source_id']}: license status is unknown")

    for conflict in data["conflicts"]:
        for field_id in conflict["field_ids"]:
            if field_id not in field_by_id:
                errors.append(f"conflict {conflict['conflict_id']}: unknown field {field_id}")
        for source_id in conflict["source_refs"]:
            if source_id not in source_by_id:
                errors.append(f"conflict {conflict['conflict_id']}: unknown source {source_id}")
        for claim_id in conflict.get("claim_ids", []):
            if claim_id not in claim_by_id:
                errors.append(f"conflict {conflict['conflict_id']}: unknown evidence claim {claim_id}")

    counted_unresolved = sum(
        conflict["resolution"] == "unresolved" for conflict in data["conflicts"]
    )
    declared_unresolved = data["quality"]["unresolved_conflicts"]
    if counted_unresolved != declared_unresolved:
        errors.append(
            "quality.unresolved_conflicts: declared "
            f"{declared_unresolved}, counted {counted_unresolved}"
        )

    search_completion = data["quality"]["search_completion"]
    completion_status = search_completion["status"]
    if completion_status == "complete":
        if search_completion["screened_candidates"] != search_completion["unique_candidates"]:
            errors.append("quality.search_completion: screened candidate count must equal unique candidate count")
        if search_completion["citation_seeds_completed"] != search_completion["required_citation_seeds"]:
            errors.append("quality.search_completion: citation chasing is incomplete")
    if release and active_core:
        if completion_status != "complete":
            errors.append("release gate: templates with clinical_core fields require complete evidence search")
        elif search_completion_path is None:
            errors.append("release gate: --search-completion is required to verify the hashed search evidence")
        else:
            completion_validation = validate_completion_file(search_completion_path, require_complete=True)
            if not completion_validation["valid"]:
                errors.extend(
                    "release gate search completion: " + message
                    for message in completion_validation["errors"]
                )
            elif search_artifact_sha256(search_completion_path) != search_completion.get("completion_sha256"):
                errors.append("release gate: template search-completion hash does not match supplied artifact")
        extraction_completion = data["quality"].get("extraction_completion", {})
        if extraction_completion.get("status") != "complete":
            errors.append("release gate: verified evidence extraction completion is required")
        elif not extraction_completion_paths:
            errors.append("release gate: --extraction-completion is required to verify evidence extraction")
        else:
            completion_hashes: List[str] = []
            completed_sources: Set[str] = set()
            extracted_claim_ids: Set[str] = set()
            for path in extraction_completion_paths:
                extraction_validation = validate_extraction_completion_file(path, require_complete=True)
                if not extraction_validation["valid"]:
                    errors.extend(
                        f"release gate extraction completion {path}: {message}"
                        for message in extraction_validation["errors"]
                    )
                    continue
                completion_hashes.append(extraction_artifact_sha256(path))
                completed_sources.update(extraction_validation["data"].get("source_metrics", {}))
                claims_path = extraction_validation["artifact_paths"]["claims"]
                for line in claims_path.read_text(encoding="utf-8").splitlines():
                    if line.strip():
                        extracted_claim_ids.add(str(json.loads(line).get("claim_id", "")))
            if sorted(completion_hashes) != sorted(extraction_completion.get("completion_sha256s", [])):
                errors.append("release gate: template extraction-completion hashes do not match supplied artifacts")
            if completed_sources != set(source_by_id):
                errors.append("release gate: extraction completions do not cover every retained source")
            missing_canonical_claims = sorted(set(claim_by_id) - extracted_claim_ids)
            if missing_canonical_claims:
                errors.append(
                    "release gate: canonical claims are absent from extraction-completion artifacts: "
                    + ", ".join(missing_canonical_claims[:20])
                )

    metrics.update(
        {
            "sections": len(data["sections"]),
            "fields": len(fields),
            "leaf_fields": len(leaf_ids),
            "max_field_depth": max((depth for _, _, depth, _ in fields_with_sections), default=0),
            "clinical_core_fields": active_core,
            "clinical_core_source_coverage": (sourced_core / active_core if active_core else 1.0),
            "research_extension_fields": sum(
                field["usage_class"] == "research_extension" for field in fields
            ),
            "sources": len(sources),
            "source_artifacts": len(artifacts),
            "evidence_claims": len(evidence_claims),
            "atomic_leaf_claims": len(leaf_required_claims),
            "atomic_leaf_coverage": (
                leaf_covered_claims / len(leaf_required_claims)
                if leaf_required_claims else (1.0 if not leaf_ids else 0.0)
            ),
            "open_text_leaf_fields": sum(
                field["id"] in leaf_ids and field["data_type"] in {"string", "text"}
                for field in fields
            ),
            "structured_leaf_fields": sum(
                field["id"] in leaf_ids and field["data_type"] not in {"string", "text"}
                for field in fields
            ),
            "structured_leaf_ratio": (
                sum(
                    field["id"] in leaf_ids and field["data_type"] not in {"string", "text"}
                    for field in fields
                ) / len(leaf_ids) if leaf_ids else 1.0
            ),
            "multi_claim_fields": multi_claim_fields,
            "sources_used_by_fields": len(field_claim_sources),
            "source_field_utilization": len(field_claim_sources) / len(sources) if sources else 0.0,
            "compound_leaf_fields": sum(bool(compound_leaf_reasons(field)) for field in fields),
            "unresolved_conflicts": counted_unresolved,
            "languages": languages,
            "search_completion_status": completion_status,
            "extraction_completion_status": data["quality"].get("extraction_completion", {}).get("status", "missing"),
        }
    )
    return {"valid": not errors, "errors": errors, "warnings": warnings, "metrics": metrics}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("template", type=Path)
    parser.add_argument("--report", type=Path)
    parser.add_argument("--release", action="store_true", help="Apply package release gates, including hashed search and extraction completion.")
    parser.add_argument("--search-completion", type=Path, help="Search-completion artifact required by --release for clinical-core templates.")
    parser.add_argument("--extraction-completion", type=Path, action="append", default=[], help="Extraction-completion artifact(s) required by --release for clinical-core templates.")
    args = parser.parse_args()

    try:
        result = validate_template(
            load_data(args.template),
            args.template.resolve().parent,
            release=args.release,
            search_completion_path=args.search_completion,
            extraction_completion_paths=args.extraction_completion,
        )
    except Exception as exc:
        result = {"valid": False, "errors": [str(exc)], "warnings": [], "metrics": {}}

    if args.report:
        write_json(args.report, result)
    for message in result["errors"]:
        print(f"ERROR: {message}", file=sys.stderr)
    for message in result["warnings"]:
        print(f"WARNING: {message}", file=sys.stderr)
    print("PASS" if result["valid"] else "FAIL")
    if result["metrics"]:
        print(f"Metrics: {result['metrics']}")
    return 0 if result["valid"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
