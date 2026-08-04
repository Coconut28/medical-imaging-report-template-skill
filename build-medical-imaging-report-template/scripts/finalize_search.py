#!/usr/bin/env python3
"""Build and verify the hard search-completion gate used by evidence compilation."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Sequence, Set, Tuple

from _common import load_data, load_schema, schema_errors, write_json


FINAL_DECISIONS = {"include", "exclude"}
AUTHORITY_TIERS = set("ABCDEFG")
SOURCE_TYPES = set(
    load_schema("canonical-template.schema.json")["properties"]["sources"]["items"]["properties"]["source_type"]["enum"]
)
CITATION_REQUIRED_TIERS = {"B", "C", "D", "F"}
CITATION_TERMINAL_STATUSES = {"completed", "documented_unavailable"}


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def read_jsonl(path: Path) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        value = json.loads(line)
        if not isinstance(value, dict):
            raise ValueError(f"{path}:{line_number}: expected a JSON object")
        rows.append(value)
    return rows


def read_screening(path: Path) -> List[Dict[str, str]]:
    with path.open(encoding="utf-8", newline="") as handle:
        return [dict(row) for row in csv.DictReader(handle)]


def duplicate_values(values: Iterable[str]) -> Set[str]:
    seen: Set[str] = set()
    duplicates: Set[str] = set()
    for value in values:
        if value in seen:
            duplicates.add(value)
        seen.add(value)
    return duplicates


def artifact_record(path: Path, output_parent: Path) -> Dict[str, str]:
    return {
        "path": os.path.relpath(path.resolve(), output_parent.resolve()),
        "sha256": sha256(path),
    }


def build_completion(
    *,
    search_plan_path: Path,
    search_summary_path: Path,
    candidates_path: Path,
    screening_path: Path,
    official_queries_path: Path,
    citation_ledger_path: Path,
    output_path: Path,
) -> Dict[str, Any]:
    errors: List[str] = []
    search_plan = load_data(search_plan_path)
    search_summary = load_data(search_summary_path)
    candidates = read_jsonl(candidates_path)
    screening = read_screening(screening_path)
    official_queries = read_jsonl(official_queries_path)
    citation_rows = read_jsonl(citation_ledger_path)

    candidate_ids = [str(row.get("candidate_id", "")) for row in candidates]
    candidate_set = {value for value in candidate_ids if value}
    if any(not value for value in candidate_ids):
        errors.append("every deduplicated candidate requires candidate_id")
    if repeated := duplicate_values(candidate_ids):
        errors.append("duplicate candidate IDs: " + ", ".join(sorted(repeated)))

    screening_ids = [str(row.get("candidate_id", "")) for row in screening]
    screening_set = {value for value in screening_ids if value}
    if repeated := duplicate_values(screening_ids):
        errors.append("duplicate screening rows: " + ", ".join(sorted(repeated)))
    missing_screening = sorted(candidate_set - screening_set)
    unknown_screening = sorted(screening_set - candidate_set)
    if missing_screening:
        errors.append("candidates missing screening decisions: " + ", ".join(missing_screening[:20]))
    if unknown_screening:
        errors.append("screening rows reference unknown candidates: " + ", ".join(unknown_screening[:20]))

    included: Set[str] = set()
    excluded: Set[str] = set()
    classified = True
    row_by_id = {str(row.get("candidate_id", "")): row for row in screening}
    for candidate_id in sorted(candidate_set):
        row = row_by_id.get(candidate_id, {})
        decision = str(row.get("decision", "")).strip().lower()
        if decision not in FINAL_DECISIONS:
            errors.append(f"{candidate_id}: decision must be include or exclude, got {decision or '<blank>'}")
            continue
        if decision == "exclude":
            excluded.add(candidate_id)
            if not str(row.get("exclusion_reason", "")).strip():
                errors.append(f"{candidate_id}: excluded candidate requires exclusion_reason")
            continue
        included.add(candidate_id)
        tier = str(row.get("authority_tier_screen", "")).strip().upper()
        source_type = str(row.get("source_type_screen", "")).strip()
        current_status = str(row.get("current_status_screen", "")).strip()
        if tier not in AUTHORITY_TIERS or source_type not in SOURCE_TYPES or current_status not in {"current", "superseded", "unknown"}:
            classified = False
            errors.append(
                f"{candidate_id}: included candidate requires canonical source_type_screen, "
                "authority_tier_screen A-G, and current_status_screen"
            )

    official_complete = True
    for index, row in enumerate(official_queries, start=1):
        status = str(row.get("status", ""))
        if not status.startswith("completed"):
            official_complete = False
            errors.append(
                f"official query {index} is not complete: {row.get('bucket', '<unknown>')} | "
                f"{row.get('query', '<unknown>')} | {status or '<blank>'}"
            )

    required_seeds = {
        candidate_id
        for candidate_id in included
        if str(row_by_id[candidate_id].get("authority_tier_screen", "")).strip().upper()
        in CITATION_REQUIRED_TIERS
    }
    citation_ids = [str(row.get("seed_candidate_id", "")) for row in citation_rows]
    if repeated := duplicate_values(citation_ids):
        errors.append("duplicate citation-ledger seeds: " + ", ".join(sorted(repeated)))
    unknown_citation_seeds = sorted({value for value in citation_ids if value} - candidate_set)
    if unknown_citation_seeds:
        errors.append("citation ledger references unknown seeds: " + ", ".join(unknown_citation_seeds[:20]))
    citation_by_seed = {str(row.get("seed_candidate_id", "")): row for row in citation_rows}
    completed_seeds: Set[str] = set()
    citation_discoveries: Set[str] = set()
    for seed_id in sorted(required_seeds):
        row = citation_by_seed.get(seed_id)
        if not row:
            errors.append(f"{seed_id}: retained tier B-D/F seed lacks citation-chasing record")
            continue
        row_complete = True
        if not str(row.get("completed_at", "")).strip():
            row_complete = False
            errors.append(f"{seed_id}: citation-chasing record requires completed_at")
        for direction in ("backward", "forward"):
            status = str(row.get(f"{direction}_status", "")).strip()
            if status not in CITATION_TERMINAL_STATUSES:
                row_complete = False
                errors.append(f"{seed_id}: {direction}_status is not complete")
            method = str(row.get(f"{direction}_method", "")).strip()
            query = str(row.get(f"{direction}_query", "")).strip()
            if not method or not query:
                row_complete = False
                errors.append(f"{seed_id}: {direction} citation attempt requires method and query/identifier")
            if status == "documented_unavailable" and not str(row.get("notes", "")).strip():
                row_complete = False
                errors.append(f"{seed_id}: documented_unavailable citation search requires notes")
            values = row.get(f"{direction}_candidate_ids", [])
            if not isinstance(values, list):
                row_complete = False
                errors.append(f"{seed_id}: {direction}_candidate_ids must be an array")
            else:
                citation_discoveries.update(str(value) for value in values if value)
            try:
                returned_count = int(row.get(f"{direction}_returned_count"))
                if returned_count < 0 or returned_count < len(values):
                    raise ValueError
            except (TypeError, ValueError):
                row_complete = False
                errors.append(
                    f"{seed_id}: {direction}_returned_count must be a nonnegative integer "
                    "not smaller than the listed unique candidate IDs"
                )
        if row_complete:
            completed_seeds.add(seed_id)

    unknown_discoveries = sorted(citation_discoveries - candidate_set)
    if unknown_discoveries:
        errors.append(
            "citation discoveries were not re-imported into the candidate pool: "
            + ", ".join(unknown_discoveries[:20])
        )
    unscreened_discoveries = sorted(citation_discoveries - screening_set)
    if unscreened_discoveries:
        errors.append(
            "citation discoveries were not screened: " + ", ".join(unscreened_discoveries[:20])
        )

    bucket_gate = bool(search_summary.get("all_bucket_discovery_targets_met"))
    if not bucket_gate:
        errors.append("search-summary reports unmet bucket discovery targets")
    if search_plan.get("plan_version") != "1.1":
        errors.append("search plan must use plan_version 1.1")
    plan_bucket_ids = {
        str(bucket.get("bucket", ""))
        for bucket in search_plan.get("buckets", [])
        if bucket.get("status") != "not_applicable"
    }
    summary_buckets = search_summary.get("buckets", {})
    if not isinstance(summary_buckets, dict) or set(summary_buckets) != plan_bucket_ids:
        errors.append("search-summary bucket set does not match every applicable search-plan bucket")
    elif any(not bool(item.get("discovery_target_met")) for item in summary_buckets.values()):
        errors.append("one or more search-summary buckets did not meet their discovery target")
    if search_summary.get("unique_candidates") != len(candidate_set):
        errors.append("search-summary unique candidate count does not match the hashed candidate pool")
    if search_summary.get("official_web_queries_pending") != 0:
        errors.append("search-summary still reports pending official-web queries")
    if search_summary.get("official_web_queries_completed") != len(official_queries):
        errors.append("search-summary official-query count does not match the hashed official query manifest")

    gates = {
        "all_bucket_discovery_targets_met": bucket_gate,
        "all_candidates_screened": candidate_set == screening_set
        and all(str(row_by_id.get(candidate_id, {}).get("decision", "")).strip().lower() in FINAL_DECISIONS for candidate_id in candidate_set),
        "included_candidates_classified": classified,
        "official_queries_complete": official_complete,
        "citation_chasing_complete": required_seeds == completed_seeds,
        "citation_discoveries_screened": not unknown_discoveries and not unscreened_discoveries,
    }
    status = "complete" if all(gates.values()) and not errors else "incomplete"
    output_parent = output_path.parent
    result = {
        "completion_version": "1.0",
        "status": status,
        "generated_at": utc_now(),
        "artifacts": {
            "search_plan": artifact_record(search_plan_path, output_parent),
            "search_summary": artifact_record(search_summary_path, output_parent),
            "candidates": artifact_record(candidates_path, output_parent),
            "screening_ledger": artifact_record(screening_path, output_parent),
            "official_queries": artifact_record(official_queries_path, output_parent),
            "citation_ledger": artifact_record(citation_ledger_path, output_parent),
        },
        "metrics": {
            "unique_candidates": len(candidate_set),
            "screened_candidates": len(candidate_set & screening_set),
            "included_candidates": len(included),
            "excluded_candidates": len(excluded),
            "official_queries": len(official_queries),
            "required_citation_seeds": len(required_seeds),
            "citation_seeds_completed": len(completed_seeds),
            "citation_discoveries": len(citation_discoveries),
        },
        "gates": gates,
        "included_candidate_ids": sorted(included),
        "required_citation_seed_ids": sorted(required_seeds),
        "citation_discovered_candidate_ids": sorted(citation_discoveries),
        "errors": errors,
    }
    schema_messages = schema_errors(result, "search-completion.schema.json")
    if schema_messages:
        result["status"] = "incomplete"
        result["errors"].extend("search-completion schema: " + message for message in schema_messages)
    return result


def validate_completion_file(path: Path, *, require_complete: bool = True) -> Dict[str, Any]:
    errors: List[str] = []
    try:
        data = load_data(path)
    except Exception as exc:
        return {"valid": False, "errors": [str(exc)], "data": {}, "artifact_paths": {}}
    errors.extend(schema_errors(data, "search-completion.schema.json"))
    artifact_paths: Dict[str, Path] = {}
    for name, record in data.get("artifacts", {}).items():
        artifact_path = Path(str(record.get("path", "")))
        if not artifact_path.is_absolute():
            artifact_path = (path.parent / artifact_path).resolve()
        artifact_paths[name] = artifact_path
        if not artifact_path.is_file():
            errors.append(f"artifacts.{name}: missing {artifact_path}")
        elif sha256(artifact_path) != record.get("sha256"):
            errors.append(f"artifacts.{name}: SHA-256 mismatch")
    gates = data.get("gates", {})
    if require_complete and data.get("status") != "complete":
        errors.append("search completion status is not complete")
    if data.get("status") == "complete" and (data.get("errors") or not gates or not all(gates.values())):
        errors.append("complete status is inconsistent with failed gates or recorded errors")
    required_artifacts = {
        "search_plan", "search_summary", "candidates", "screening_ledger", "official_queries", "citation_ledger"
    }
    if not errors and required_artifacts <= set(artifact_paths):
        try:
            recomputed = build_completion(
                search_plan_path=artifact_paths["search_plan"],
                search_summary_path=artifact_paths["search_summary"],
                candidates_path=artifact_paths["candidates"],
                screening_path=artifact_paths["screening_ledger"],
                official_queries_path=artifact_paths["official_queries"],
                citation_ledger_path=artifact_paths["citation_ledger"],
                output_path=path,
            )
            for key in (
                "status", "metrics", "gates", "included_candidate_ids",
                "required_citation_seed_ids", "citation_discovered_candidate_ids", "errors",
            ):
                if data.get(key) != recomputed.get(key):
                    errors.append(f"search completion {key} does not match deterministic recomputation")
        except Exception as exc:
            errors.append(f"search completion could not be recomputed: {exc}")
    return {"valid": not errors, "errors": errors, "data": data, "artifact_paths": artifact_paths}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--search-plan", type=Path, required=True)
    parser.add_argument("--search-summary", type=Path, required=True)
    parser.add_argument("--candidates", type=Path, required=True)
    parser.add_argument("--screening-ledger", type=Path, required=True)
    parser.add_argument("--official-queries", type=Path, required=True)
    parser.add_argument("--citation-ledger", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        result = build_completion(
            search_plan_path=args.search_plan,
            search_summary_path=args.search_summary,
            candidates_path=args.candidates,
            screening_path=args.screening_ledger,
            official_queries_path=args.official_queries,
            citation_ledger_path=args.citation_ledger,
            output_path=args.output,
        )
        write_json(args.output, result)
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    for error in result["errors"]:
        print(f"ERROR: {error}", file=sys.stderr)
    print(json.dumps({"output": str(args.output), "status": result["status"], "metrics": result["metrics"]}, ensure_ascii=False))
    return 0 if result["status"] == "complete" else 1


if __name__ == "__main__":
    raise SystemExit(main())
