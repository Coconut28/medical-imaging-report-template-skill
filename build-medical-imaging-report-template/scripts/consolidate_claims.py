#!/usr/bin/env python3
"""Consolidate verified raw Claims into auditable canonical Claim groups."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Dict, Iterable, List, Sequence, Set, Tuple

from _common import load_data, write_json
from llm_runtime import LLMRuntime
from prompt_pack import get_prompt


CONFLICT_DIMENSIONS = {
    "requiredness", "definition", "data_type", "laterality", "unit", "value_set",
    "threshold", "measurement_method", "scope", "activation_condition",
}
RELATIONSHIPS = {"equivalent", "scope_variant", "conflict", "distinct"}
GENERIC_PATH_PARTS = {"report", "template", "findings", "finding", "anatomy"}


def read_jsonl(paths: Sequence[Path]) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for path in paths:
        for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            if not line.strip():
                continue
            value = json.loads(line)
            if not isinstance(value, dict):
                raise ValueError(f"{path}:{line_number}: Claim must be a JSON object")
            rows.append(value)
    return rows


def write_jsonl(path: Path, rows: Iterable[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def normalized_token(value: Any) -> str:
    text = str(value or "").strip().casefold()
    return re.sub(r"[^a-z0-9]+", "_", text).strip("_") or "unspecified"


def normalized_path(value: Any) -> List[str]:
    if not isinstance(value, list):
        return []
    return [normalized_token(part) for part in value if str(part).strip()]


def normalized_object(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): normalized_object(value[key]) for key in sorted(value)}
    if isinstance(value, list):
        return sorted((normalized_object(item) for item in value), key=lambda item: json.dumps(item, sort_keys=True))
    if isinstance(value, str):
        return " ".join(value.strip().casefold().split())
    return value


def exact_signature(claim: Dict[str, Any]) -> str:
    payload = {
        "candidate_path": normalized_path(claim.get("candidate_path", [])),
        "candidate_field": normalized_token(claim.get("candidate_field")),
        "claim_type": claim.get("claim_type", ""),
        "requirement_level": claim.get("requirement_level", "descriptive"),
        "data_type": claim.get("data_type", "unknown"),
        "cardinality": claim.get("cardinality", ""),
        "laterality": claim.get("laterality", "unknown"),
        "unit": normalized_object(claim.get("unit", "")),
        "allowed_values": normalized_object(claim.get("allowed_values", [])),
        "measurement_method": normalized_object(claim.get("measurement_method", "")),
        "reference_standard": normalized_object(claim.get("reference_standard", "")),
        "threshold": normalized_object(claim.get("threshold", "")),
        "activation_condition": normalized_object(claim.get("activation_condition", "")),
        "dependencies": normalized_object(claim.get("dependencies", [])),
        "scenario_scope": normalized_object(claim.get("scenario_scope", {})),
        "exclusions": normalized_object(claim.get("exclusions", [])),
    }
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def hard_compatibility_signature(representative: Dict[str, Any]) -> str:
    payload = {
        key: normalized_object(representative.get(key))
        for key in (
            "claim_type", "requirement_level", "data_type", "cardinality", "laterality", "unit",
            "allowed_values", "measurement_method", "reference_standard", "threshold",
            "activation_condition", "dependencies", "scenario_scope", "exclusions",
        )
    }
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def assign_semantic_blocks(representatives: Sequence[Dict[str, Any]]) -> None:
    parents = list(range(len(representatives)))

    def find(index: int) -> int:
        while parents[index] != index:
            parents[index] = parents[parents[index]]
            index = parents[index]
        return index

    def union(left: int, right: int) -> None:
        left_root, right_root = find(left), find(right)
        if left_root != right_root:
            parents[right_root] = left_root

    def data_family(value: Any) -> str:
        value = str(value or "unknown")
        return "textual" if value in {"string", "text", "code"} else value

    def parts(row: Dict[str, Any]) -> Tuple[Set[str], Set[str]]:
        path_parts = {
            token for part in normalized_path(row.get("candidate_path", []))
            for token in part.split("_") if token and token not in GENERIC_PATH_PARTS
        }
        field_parts = {
            token for token in normalized_token(row.get("candidate_field")).split("_")
            if token and token not in {"field", "value", "measurement", "assessment"}
        }
        return path_parts, field_parts

    token_sets = [parts(row) for row in representatives]
    for left in range(len(representatives)):
        for right in range(left + 1, len(representatives)):
            a, b = representatives[left], representatives[right]
            if a.get("claim_type") != b.get("claim_type") or data_family(a.get("data_type")) != data_family(b.get("data_type")):
                continue
            a_path, a_field = token_sets[left]
            b_path, b_field = token_sets[right]
            if a_path & b_path or a_field & b_field:
                union(left, right)
    components: Dict[int, List[int]] = defaultdict(list)
    for index in range(len(representatives)):
        components[find(index)].append(index)
    for indices in components.values():
        representative_ids = sorted(representatives[index]["representative_id"] for index in indices)
        claim_type = normalized_token(representatives[indices[0]].get("claim_type"))
        block_id = f"blk.{claim_type}.{sha256_text('|'.join(representative_ids))[:12]}"
        for index in indices:
            representatives[index]["block_id"] = block_id


def make_representatives(claims: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    by_signature: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for claim in claims:
        by_signature[exact_signature(claim)].append(claim)
    representatives = []
    for signature, members in sorted(by_signature.items()):
        members = sorted(members, key=lambda row: str(row["claim_id"]))
        exemplar = members[0]
        representative_id = "rep_" + sha256_text(signature)[:16]
        representatives.append({
            "representative_id": representative_id,
            "member_claim_ids": [str(row["claim_id"]) for row in members],
            "source_ids": sorted({str(row["source_id"]) for row in members}),
            "candidate_path": normalized_path(exemplar.get("candidate_path", [])),
            "candidate_field": normalized_token(exemplar.get("candidate_field")),
            "claim_type": exemplar.get("claim_type", "research_candidate"),
            "definition": exemplar.get("definition") or exemplar.get("paraphrase") or representative_id,
            "requirement_level": exemplar.get("requirement_level", "descriptive"),
            "data_type": exemplar.get("data_type", "unknown"),
            "cardinality": exemplar.get("cardinality", ""),
            "laterality": exemplar.get("laterality", "unknown"),
            "unit": exemplar.get("unit", ""),
            "allowed_values": exemplar.get("allowed_values", []),
            "measurement_method": exemplar.get("measurement_method", ""),
            "reference_standard": exemplar.get("reference_standard", ""),
            "threshold": exemplar.get("threshold", ""),
            "activation_condition": exemplar.get("activation_condition", ""),
            "dependencies": exemplar.get("dependencies", []),
            "scenario_scope": exemplar.get("scenario_scope", {}),
            "exclusions": exemplar.get("exclusions", []),
        })
    assign_semantic_blocks(representatives)
    return representatives


def compact_representative(row: Dict[str, Any]) -> Dict[str, Any]:
    return {key: row[key] for key in (
        "block_id", "representative_id", "member_claim_ids", "source_ids", "candidate_path",
        "candidate_field", "claim_type", "definition", "requirement_level", "data_type",
        "cardinality", "laterality", "unit", "allowed_values", "measurement_method",
        "reference_standard", "threshold", "activation_condition", "dependencies",
        "scenario_scope", "exclusions",
    )}


def default_mapping(row: Dict[str, Any]) -> Dict[str, Any]:
    local = normalized_token(row["candidate_field"])
    return {
        "block_id": row["block_id"],
        "representative_id": row["representative_id"],
        "canonical_path": normalized_path(row["candidate_path"]),
        "canonical_field": local,
        "canonical_definition": str(row.get("definition") or local),
        "merge_group": local,
        "concept_group": local,
        "relationship": "equivalent",
        "conflict_dimensions": [],
        "reason": "Only one exact representative remained in this semantic block.",
    }


def validate_mappings(rows: Any, expected: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
    if not isinstance(rows, list):
        raise ValueError("Claim consolidation response mappings must be an array")
    mappings = [row for row in rows if isinstance(row, dict)]
    ids = [str(row.get("representative_id", "")) for row in mappings]
    if len(ids) != len(set(ids)) or set(ids) != set(expected):
        raise ValueError("Claim consolidation response must map every representative exactly once")
    for row in mappings:
        representative_id = str(row["representative_id"])
        expected_row = expected[representative_id]
        if str(row.get("block_id", "")) != expected_row["block_id"]:
            raise ValueError(f"{representative_id}: block_id changed")
        if row.get("relationship") not in RELATIONSHIPS:
            raise ValueError(f"{representative_id}: unsupported relationship")
        dimensions = row.get("conflict_dimensions", [])
        if not isinstance(dimensions, list) or not set(dimensions) <= CONFLICT_DIMENSIONS:
            raise ValueError(f"{representative_id}: unsupported conflict_dimensions")
        canonical_path = row.get("canonical_path")
        if not isinstance(canonical_path, list) or not canonical_path:
            raise ValueError(f"{representative_id}: canonical_path must be non-empty")
        for key in ("canonical_field", "canonical_definition", "merge_group", "concept_group", "reason"):
            if not str(row.get(key, "")).strip():
                raise ValueError(f"{representative_id}: {key} is required")

    merge_members: Dict[Tuple[str, str], List[str]] = defaultdict(list)
    for row in mappings:
        merge_members[(str(row["block_id"]), normalized_token(row["merge_group"]))].append(str(row["representative_id"]))
    for key, representative_ids in merge_members.items():
        signatures = {hard_compatibility_signature(expected[value]) for value in representative_ids}
        if len(signatures) > 1:
            raise ValueError(
                f"merge_group {key[0]}::{key[1]} contains incompatible constraints; preserve variants/conflict"
            )
        members = [next(row for row in mappings if str(row["representative_id"]) == value) for value in representative_ids]
        identities = {
            (
                tuple(normalized_path(row["canonical_path"])),
                normalized_token(row["canonical_field"]),
                normalized_token(row["concept_group"]),
                " ".join(str(row["canonical_definition"]).split()).casefold(),
            )
            for row in members
        }
        if len(identities) > 1:
            raise ValueError(f"merge_group {key[0]}::{key[1]} has inconsistent canonical identity")
        if len(members) > 1 and any(row["relationship"] != "equivalent" for row in members):
            raise ValueError(f"merge_group {key[0]}::{key[1]} may contain only equivalent representatives")

    concept_members: Dict[Tuple[str, str], List[Dict[str, Any]]] = defaultdict(list)
    for row in mappings:
        concept_members[(str(row["block_id"]), normalized_token(row["concept_group"]))].append(row)
    for row in mappings:
        relationship = row["relationship"]
        dimensions = row.get("conflict_dimensions", [])
        if relationship in {"equivalent", "distinct"} and dimensions:
            raise ValueError(f"{row['representative_id']}: {relationship} mapping cannot declare conflict dimensions")
        if relationship in {"scope_variant", "conflict"}:
            peers = concept_members[(str(row["block_id"]), normalized_token(row["concept_group"]))]
            if len(peers) < 2:
                raise ValueError(f"{row['representative_id']}: {relationship} mapping requires a same-concept peer")
            if not dimensions:
                raise ValueError(f"{row['representative_id']}: {relationship} mapping requires conflict dimensions")
    return mappings


def model_identity(runtime: LLMRuntime | None, agent_model_id: str) -> Dict[str, Any]:
    if runtime:
        route = runtime.route("claim_consolidation")
        return {
            "provider": route["provider_name"], "model": route["model"],
            "protocol": route.get("protocol"), "base_url": route.get("base_url"),
            "generation": runtime.config.get("generation", {}),
        }
    return {"provider": "agent_default", "model": agent_model_id}


def run_fingerprint(
    prompt: Dict[str, Any], request: Dict[str, Any], representatives: Sequence[Dict[str, Any]], model: Dict[str, Any]
) -> str:
    payload = {
        "version": "claim-consolidation-run-v1", "prompt": prompt,
        "scenario": request.get("scenario", {}), "representatives": representatives, "model": model,
    }
    return sha256_text(json.dumps(payload, ensure_ascii=False, sort_keys=True))


def build_batches(representatives: Sequence[Dict[str, Any]], batch_size: int) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    by_block: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for row in representatives:
        by_block[row["block_id"]].append(row)
    bounded_blocks: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for block_id, rows in by_block.items():
        if len(rows) <= batch_size:
            bounded_blocks[block_id].extend(rows)
            continue
        # Keep all constraint variants of one extracted field together. This
        # bounds output size without arbitrarily splitting one candidate field.
        by_field: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for row in rows:
            by_field[normalized_token(row.get("candidate_field"))].append(row)
        for field, field_rows in sorted(by_field.items()):
            sub_block_id = f"{block_id}.{normalized_token(field)}"
            for row in field_rows:
                row["block_id"] = sub_block_id
            bounded_blocks[sub_block_id].extend(field_rows)
    by_block = bounded_blocks
    defaults: List[Dict[str, Any]] = []
    semantic_blocks = []
    for block_id in sorted(by_block):
        rows = sorted(by_block[block_id], key=lambda item: item["representative_id"])
        if len(rows) == 1:
            defaults.append(default_mapping(rows[0]))
        else:
            semantic_blocks.append((block_id, rows))
    batches: List[Dict[str, Any]] = []
    current: List[Dict[str, Any]] = []
    count = 0
    for block_id, rows in semantic_blocks:
        if current and count + len(rows) > batch_size:
            batches.append({"blocks": current})
            current, count = [], 0
        current.append({"block_id": block_id, "representatives": [compact_representative(row) for row in rows]})
        count += len(rows)
    if current:
        batches.append({"blocks": current})
    return batches, defaults


def flatten_batch(batch: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {
        row["representative_id"]: row
        for block in batch["blocks"] for row in block["representatives"]
    }


def imported_responses(paths: Sequence[Path], fingerprint: str, batches: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    by_batch: Dict[str, Dict[str, Any]] = {}
    for path in paths:
        for row in read_jsonl([path]):
            batch_id = str(row.get("batch_id", ""))
            if not batch_id or batch_id in by_batch:
                raise ValueError(f"{path}: duplicate or missing batch_id")
            if str(row.get("claim_consolidation_run_fingerprint", "")) != fingerprint:
                raise ValueError(f"{path}: stale Claim consolidation fingerprint")
            by_batch[batch_id] = row
    expected_batch_ids = {f"claim_consolidation_batch_{index:04d}" for index in range(1, len(batches) + 1)}
    if set(by_batch) != expected_batch_ids:
        raise ValueError("Imported Claim consolidation responses do not cover every batch")
    mappings = []
    for index, batch in enumerate(batches, start=1):
        response = by_batch[f"claim_consolidation_batch_{index:04d}"]
        mappings.extend(validate_mappings(response.get("mappings"), flatten_batch(batch)))
    return mappings


def build_outputs(
    claims: Sequence[Dict[str, Any]], representatives: Sequence[Dict[str, Any]], mappings: Sequence[Dict[str, Any]]
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    claim_by_id = {str(row["claim_id"]): row for row in claims}
    representative_by_id = {row["representative_id"]: row for row in representatives}
    mapping_by_id = {str(row["representative_id"]): row for row in mappings}
    merge_sets: Dict[Tuple[str, str], List[str]] = defaultdict(list)
    for representative_id, mapping in mapping_by_id.items():
        merge_sets[(str(mapping["block_id"]), normalized_token(mapping["merge_group"]))].append(representative_id)

    groups: List[Dict[str, Any]] = []
    representative_to_group: Dict[str, str] = {}
    group_relation: Dict[str, Dict[str, Any]] = {}
    for (block_id, merge_name), representative_ids in sorted(merge_sets.items()):
        reps = [representative_by_id[value] for value in sorted(representative_ids)]
        maps = [mapping_by_id[value] for value in sorted(representative_ids)]
        member_ids = sorted({claim_id for rep in reps for claim_id in rep["member_claim_ids"]})
        member_claims = [claim_by_id[value] for value in member_ids]
        canonical_path = normalized_path(maps[0]["canonical_path"])
        canonical_field = normalized_token(maps[0]["canonical_field"])
        identity_payload = {
            "path": canonical_path, "field": canonical_field,
            "constraints": json.loads(hard_compatibility_signature(reps[0])),
        }
        group_id = f"cg.{canonical_field}.{sha256_text(json.dumps(identity_payload, sort_keys=True, ensure_ascii=False))[:12]}"
        if group_id in {row["canonical_claim_id"] for row in groups}:
            group_id += "." + sha256_text(block_id + merge_name)[:6]
        exemplar = member_claims[0]
        coverage_tags = sorted({str(tag) for claim in member_claims for tag in claim.get("coverage_tags", [])})
        review_values = {claim.get("review_status", "unreviewed") for claim in member_claims}
        review_status = "human_verified" if review_values == {"human_verified"} else (
            "model_checked" if review_values <= {"model_checked", "human_verified"} else "unreviewed"
        )
        extraction_mode = "explicit" if all(claim.get("extraction_mode") == "explicit" for claim in member_claims) else "inferred"
        concept_name = normalized_token(maps[0]["concept_group"])
        if all(mapping.get("relationship") == "distinct" for mapping in maps):
            concept_name += "_" + sha256_text(group_id)[:6]
        concept_id = f"concept.{concept_name}.{sha256_text(block_id + concept_name)[:8]}"
        group = {
            "canonical_claim_id": group_id,
            "concept_id": concept_id,
            "member_claim_ids": member_ids,
            "source_ids": sorted({str(claim["source_id"]) for claim in member_claims}),
            "source_support": [{
                "source_id": claim["source_id"], "claim_id": claim["claim_id"],
                "artifact_id": claim["artifact_id"], "locator": claim["locator"],
            } for claim in member_claims],
            "candidate_path": canonical_path,
            "candidate_field": canonical_field,
            "claim_type": exemplar.get("claim_type", "research_candidate"),
            "definition": str(maps[0]["canonical_definition"]),
            "requirement_level": exemplar.get("requirement_level", "descriptive"),
            "data_type": exemplar.get("data_type", "unknown"),
            "cardinality": exemplar.get("cardinality", ""),
            "laterality": exemplar.get("laterality", "unknown"),
            "unit": exemplar.get("unit", ""),
            "allowed_values": exemplar.get("allowed_values", []),
            "measurement_method": exemplar.get("measurement_method", ""),
            "reference_standard": exemplar.get("reference_standard", ""),
            "threshold": exemplar.get("threshold", ""),
            "activation_condition": exemplar.get("activation_condition", ""),
            "dependencies": exemplar.get("dependencies", []),
            "scenario_scope": exemplar.get("scenario_scope", {}),
            "exclusions": exemplar.get("exclusions", []),
            "extraction_mode": extraction_mode,
            "review_status": review_status,
            "coverage_tags": coverage_tags,
            "merge_status": "equivalent",
            "conflict_refs": [],
        }
        groups.append(group)
        group_relation[group_id] = {
            "concept_id": concept_id,
            "relationships": {str(mapping["relationship"]) for mapping in maps},
            "dimensions": {str(value) for mapping in maps for value in mapping.get("conflict_dimensions", [])},
        }
        for representative_id in representative_ids:
            representative_to_group[representative_id] = group_id

    by_concept: Dict[str, List[str]] = defaultdict(list)
    for group_id, relation in group_relation.items():
        by_concept[relation["concept_id"]].append(group_id)
    conflicts: List[Dict[str, Any]] = []
    group_by_id = {row["canonical_claim_id"]: row for row in groups}
    for concept_id, group_ids in sorted(by_concept.items()):
        if len(group_ids) < 2:
            continue
        relationships = {value for group_id in group_ids for value in group_relation[group_id]["relationships"]}
        dimensions = sorted({value for group_id in group_ids for value in group_relation[group_id]["dimensions"]})
        if not (relationships & {"scope_variant", "conflict"}):
            continue
        conflict_id = "ccf." + sha256_text(concept_id + "|" + "|".join(sorted(group_ids)))[:16]
        resolution_hint = "conditional_variants" if "scope_variant" in relationships and "conflict" not in relationships else "unresolved"
        conflict = {
            "conflict_id": conflict_id,
            "concept_id": concept_id,
            "canonical_claim_ids": sorted(group_ids),
            "member_claim_ids": sorted({claim_id for group_id in group_ids for claim_id in group_by_id[group_id]["member_claim_ids"]}),
            "source_ids": sorted({source_id for group_id in group_ids for source_id in group_by_id[group_id]["source_ids"]}),
            "dimensions": dimensions or ["definition"],
            "resolution_hint": resolution_hint,
        }
        conflicts.append(conflict)
        for group_id in group_ids:
            group_by_id[group_id]["conflict_refs"].append(conflict_id)

    claim_map = []
    for representative in representatives:
        group_id = representative_to_group[representative["representative_id"]]
        for claim_id in representative["member_claim_ids"]:
            claim_map.append({
                "claim_id": claim_id,
                "representative_id": representative["representative_id"],
                "canonical_claim_id": group_id,
            })
    if {row["claim_id"] for row in claim_map} != set(claim_by_id):
        raise ValueError("Claim consolidation did not map every raw Claim exactly once")
    return sorted(groups, key=lambda row: row["canonical_claim_id"]), sorted(claim_map, key=lambda row: row["claim_id"]), conflicts


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--claims", type=Path, nargs="+", required=True)
    parser.add_argument("--request", type=Path, required=True)
    route = parser.add_mutually_exclusive_group()
    route.add_argument("--llm-config", type=Path)
    route.add_argument("--prepare-only", type=Path)
    route.add_argument("--responses-jsonl", type=Path, action="append", default=[])
    parser.add_argument("--agent-model-id", default=os.getenv("AGENT_MODEL_ID", ""))
    parser.add_argument("--batch-size", type=int, default=32)
    parser.add_argument("--max-workers", type=int, default=4)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--mapping-out", type=Path)
    parser.add_argument("--conflicts-out", type=Path)
    parser.add_argument("--completion", type=Path)
    args = parser.parse_args()
    if args.batch_size < 1:
        parser.error("--batch-size must be positive")
    if not 1 <= args.max_workers <= 4:
        parser.error("--max-workers must be between 1 and 4")

    started = time.monotonic()
    claims = read_jsonl(args.claims)
    claim_ids = [str(row.get("claim_id", "")) for row in claims]
    if not claims or not all(claim_ids) or len(claim_ids) != len(set(claim_ids)):
        raise ValueError("Input Claims must be non-empty with unique claim_id values")
    request = load_data(args.request)
    representatives = make_representatives(claims)
    batches, mappings = build_batches(representatives, args.batch_size)
    if batches and not (args.llm_config or args.prepare_only or args.responses_jsonl):
        parser.error("semantic Claim blocks require --llm-config, --prepare-only, or --responses-jsonl")
    if not args.llm_config and (args.prepare_only or args.responses_jsonl) and not str(args.agent_model_id).strip():
        parser.error("--agent-model-id is required for agent-default Claim consolidation")

    runtime = LLMRuntime(args.llm_config) if args.llm_config else None
    prompt = get_prompt("claim_consolidation")
    identity = model_identity(runtime, str(args.agent_model_id).strip())
    fingerprint = run_fingerprint(prompt, request, representatives, identity)

    if args.prepare_only:
        args.prepare_only.parent.mkdir(parents=True, exist_ok=True)
        with args.prepare_only.open("w", encoding="utf-8") as handle:
            for index, batch in enumerate(batches, start=1):
                handle.write(json.dumps({
                    "batch_id": f"claim_consolidation_batch_{index:04d}",
                    "claim_consolidation_run_fingerprint": fingerprint,
                    "scenario": request.get("scenario", {}),
                    "blocks": batch["blocks"],
                    "system_prompt": prompt["system"],
                    "output_contract": prompt["output_contract"],
                    "model_identity": identity,
                    "isolation": {
                        "conversation_history_allowed": False,
                        "fresh_context_required": True,
                        "input_scope": "system_prompt + scenario + supplied blocks + output_contract only",
                    },
                }, ensure_ascii=False) + "\n")
        print(f"PASS: wrote {len(batches)} isolated Claim consolidation batches to {args.prepare_only}")
        return 0

    if args.responses_jsonl:
        mappings.extend(imported_responses(args.responses_jsonl, fingerprint, batches))
    elif runtime:
        def process(index: int, batch: Dict[str, Any]) -> List[Dict[str, Any]]:
            user = (
                "CLAIM_CONSOLIDATION_RUN_FINGERPRINT:\n" + fingerprint
                + "\n\nSCENARIO_JSON:\n" + json.dumps(request.get("scenario", {}), ensure_ascii=False)
                + "\n\nCLAIM_BLOCKS_JSON:\n" + json.dumps(batch["blocks"], ensure_ascii=False, separators=(",", ":"))
                + "\n\nOUTPUT_CONTRACT:\n" + prompt["output_contract"]
            )
            result = runtime.call_json("claim_consolidation", prompt["system"], user, data_class="public")
            if not isinstance(result, dict) or str(result.get("claim_consolidation_run_fingerprint", "")) != fingerprint:
                raise ValueError(f"Claim consolidation batch {index} did not echo the current fingerprint")
            return validate_mappings(result.get("mappings"), flatten_batch(batch))

        results: List[Tuple[int, List[Dict[str, Any]]]] = []
        if batches:
            with ThreadPoolExecutor(max_workers=min(args.max_workers, len(batches))) as executor:
                futures = {executor.submit(process, index, batch): index for index, batch in enumerate(batches, start=1)}
                for completed, future in enumerate(as_completed(futures), start=1):
                    index = futures[future]
                    results.append((index, future.result()))
                    print(f"CLAIM CONSOLIDATION progress {completed}/{len(futures)}", flush=True)
        for _, rows in sorted(results):
            mappings.extend(rows)

    expected_representatives = {row["representative_id"] for row in representatives}
    if {str(row["representative_id"]) for row in mappings} != expected_representatives:
        raise ValueError("Claim consolidation mappings do not cover every representative")
    groups, claim_map, conflicts = build_outputs(claims, representatives, mappings)
    mapping_path = args.mapping_out or args.output.with_name(args.output.stem + ".claim-map.jsonl")
    conflicts_path = args.conflicts_out or args.output.with_name(args.output.stem + ".conflicts.jsonl")
    completion_path = args.completion or args.output.with_name(args.output.stem + ".completion.json")
    write_jsonl(args.output, groups)
    write_jsonl(mapping_path, claim_map)
    write_jsonl(conflicts_path, conflicts)
    completion = {
        "completion_version": "claim-consolidation-completion-v1",
        "status": "complete",
        "claim_consolidation_run_fingerprint": fingerprint,
        "model_identity": identity,
        "artifacts": {
            "claims": [{"path": str(path.resolve()), "sha256": sha256_file(path)} for path in args.claims],
            "canonical_claim_groups": {"path": str(args.output.resolve()), "sha256": sha256_file(args.output)},
            "claim_map": {"path": str(mapping_path.resolve()), "sha256": sha256_file(mapping_path)},
            "conflicts": {"path": str(conflicts_path.resolve()), "sha256": sha256_file(conflicts_path)},
        },
        "metrics": {
            "raw_claims": len(claims), "exact_representatives": len(representatives),
            "canonical_claim_groups": len(groups), "semantic_batches": len(batches),
            "conflicts": len(conflicts), "source_union_groups": sum(len(row["source_ids"]) > 1 for row in groups),
            "elapsed_seconds": round(time.monotonic() - started, 3),
        },
    }
    write_json(completion_path, completion)
    print(
        f"PASS: consolidated {len(claims)} raw Claims into {len(groups)} canonical groups "
        f"with {len(conflicts)} conflict/variant records",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
