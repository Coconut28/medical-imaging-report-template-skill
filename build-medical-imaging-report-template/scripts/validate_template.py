#!/usr/bin/env python3
"""Validate schema, provenance, localization, and safety invariants."""

from __future__ import annotations

import argparse
import hashlib
import re
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from _common import load_data, schema_errors, write_json


REFERENCE = r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+"
CONDITION_CLAUSE = re.compile(
    rf"^\s*(?P<reference>{REFERENCE})\s*(?:"
    r"(?P<binary>==|!=)\s*(?P<literal>'[^']*'|\"[^\"]*\"|[A-Za-z0-9_.:+/%-]+)"
    r"|(?P<unary>is present|is absent|is recorded|is true|is false)"
    r")\s*$"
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


def validate_template(data: Dict[str, Any], base_dir: Optional[Path] = None) -> Dict[str, Any]:
    errors = schema_errors(data, "canonical-template.schema.json")
    warnings: List[str] = []
    metrics: Dict[str, Any] = {}

    if errors:
        return {"valid": False, "errors": errors, "warnings": warnings, "metrics": metrics}

    languages = data["languages"]
    sources = data["sources"]
    fields_with_sections = all_fields(data)
    fields = [field for _, _, _, field in fields_with_sections]
    source_by_id = {source["source_id"]: source for source in sources}
    field_by_id = {field["id"]: field for field in fields}
    artifacts = data.get("source_artifacts", [])
    evidence_claims = data.get("evidence_claims", [])
    artifact_by_id = {artifact["artifact_id"]: artifact for artifact in artifacts}
    claim_by_id = {claim["claim_id"]: claim for claim in evidence_claims}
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
    for _, _, _, field in fields_with_sections:
        field_id = field["id"]
        refs = field["source_refs"]
        claim_refs = field.get("evidence_claim_refs", [])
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
        if field["usage_class"] == "clinical_core":
            active_core += 1
            if not refs:
                errors.append(f"fields.{field_id}: clinical core requires source_refs")
            else:
                sourced_core += 1
            if data["schema_version"] == "2.0" and not claim_refs:
                errors.append(f"fields.{field_id}: schema 2.0 clinical core requires evidence_claim_refs")

        for claim_id in claim_refs:
            claim = claim_by_id.get(claim_id)
            if not claim:
                errors.append(f"fields.{field_id}: unknown evidence claim {claim_id}")
                continue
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

    metrics.update(
        {
            "sections": len(data["sections"]),
            "fields": len(fields),
            "max_field_depth": max((depth for _, _, depth, _ in fields_with_sections), default=0),
            "clinical_core_fields": active_core,
            "clinical_core_source_coverage": (sourced_core / active_core if active_core else 1.0),
            "research_extension_fields": sum(
                field["usage_class"] == "research_extension" for field in fields
            ),
            "sources": len(sources),
            "source_artifacts": len(artifacts),
            "evidence_claims": len(evidence_claims),
            "unresolved_conflicts": counted_unresolved,
            "languages": languages,
        }
    )
    return {"valid": not errors, "errors": errors, "warnings": warnings, "metrics": metrics}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("template", type=Path)
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()

    try:
        result = validate_template(load_data(args.template), args.template.resolve().parent)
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
