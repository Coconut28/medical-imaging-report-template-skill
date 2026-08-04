#!/usr/bin/env python3
"""Batch-screen an auditable candidate pool while preserving recall and prior work."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Dict, Iterable, List, Sequence

from _common import load_data
from llm_runtime import LLMRuntime
from prompt_pack import get_prompt


SOURCE_TYPES = {
    "regulation", "quality_standard", "reporting_system", "society_guideline",
    "procedure_standard", "disease_guideline", "terminology_standard",
    "interoperability_standard", "peer_reviewed_study", "local_template",
    "expert_opinion",
}
AUTHORITY_TIERS = set("ABCDEFG")
CURRENT_STATUSES = {"current", "superseded", "unknown"}
DECISIONS = {"include", "exclude"}
SCREEN_FIELDS = [
    "source_type_screen", "authority_tier_screen", "current_status_screen",
    "decision", "exclusion_reason", "reviewer_notes",
]


def read_jsonl(path: Path) -> List[Dict[str, Any]]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def read_ledger(path: Path) -> tuple[List[str], List[Dict[str, str]]]:
    with path.open(encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        return list(reader.fieldnames or []), list(reader)


def write_ledger(path: Path, fieldnames: Sequence[str], rows: Sequence[Dict[str, str]]) -> None:
    temporary = path.with_name(f".{path.name}.{threading.get_ident()}.tmp")
    with temporary.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(fieldnames), extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    temporary.replace(path)


def compact_candidate(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "candidate_id": row["candidate_id"],
        "title": row.get("title", ""),
        "published_date": row.get("published_date", ""),
        "container_title": row.get("container_title", ""),
        "publication_type": row.get("publication_type", ""),
        "abstract": str(row.get("abstract", ""))[:4000],
        "doi": row.get("doi", ""),
        "pmid": row.get("pmid", ""),
        "pmcid": row.get("pmcid", ""),
        "url": row.get("url", ""),
        "matched_buckets": row.get("matched_buckets", []),
        "discovered_by": row.get("discovered_by", []),
        "screening_priority": row.get("screening_priority", 0),
        "screening_signals": row.get("screening_signals", []),
    }


def validate_decisions(rows: Any, expected_ids: set[str]) -> List[Dict[str, Any]]:
    if not isinstance(rows, list):
        raise ValueError("screening response decisions must be an array")
    decisions = [row for row in rows if isinstance(row, dict)]
    ids = [str(row.get("candidate_id", "")) for row in decisions]
    if len(ids) != len(set(ids)):
        raise ValueError("screening response contains duplicate candidate IDs")
    if set(ids) != expected_ids:
        missing = sorted(expected_ids - set(ids))
        extra = sorted(set(ids) - expected_ids)
        raise ValueError(f"screening response ID mismatch; missing={missing[:5]} extra={extra[:5]}")
    for row in decisions:
        candidate_id = str(row["candidate_id"])
        decision = str(row.get("decision", ""))
        if decision not in DECISIONS:
            raise ValueError(f"{candidate_id}: unsupported decision {decision!r}")
        if decision == "exclude" and not str(row.get("exclusion_reason", "")).strip():
            raise ValueError(f"{candidate_id}: excluded candidate requires exclusion_reason")
        if decision == "include":
            if str(row.get("source_type_screen", "")) not in SOURCE_TYPES:
                raise ValueError(f"{candidate_id}: included candidate requires canonical source_type_screen")
            if str(row.get("authority_tier_screen", "")).upper() not in AUTHORITY_TIERS:
                raise ValueError(f"{candidate_id}: included candidate requires authority tier A-G")
            if str(row.get("current_status_screen", "")) not in CURRENT_STATUSES:
                raise ValueError(f"{candidate_id}: included candidate requires current status")
    return decisions


def batch_fingerprint(runtime: LLMRuntime, plan: Dict[str, Any], batch: Sequence[Dict[str, Any]]) -> str:
    prompt = get_prompt("candidate_screening")
    route = runtime.route("candidate_screening")
    payload = {
        "cache_version": "1.0",
        "plan": plan,
        "candidates": batch,
        "prompt": prompt,
        "route": {key: route.get(key) for key in ("provider_name", "model", "protocol", "base_url")},
        "generation": runtime.config.get("generation", {}),
    }
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()


def apply_decisions(
    ledger_rows: Sequence[Dict[str, str]], decisions: Iterable[Dict[str, Any]]
) -> int:
    by_id = {str(row.get("candidate_id", "")): row for row in ledger_rows}
    applied = 0
    for decision in decisions:
        candidate_id = str(decision["candidate_id"])
        if candidate_id not in by_id:
            raise ValueError(f"decision references candidate absent from ledger: {candidate_id}")
        target = by_id[candidate_id]
        target["decision"] = str(decision["decision"])
        target["source_type_screen"] = str(decision.get("source_type_screen", ""))
        target["authority_tier_screen"] = str(decision.get("authority_tier_screen", "")).upper()
        target["current_status_screen"] = str(decision.get("current_status_screen", ""))
        target["exclusion_reason"] = str(decision.get("exclusion_reason", ""))
        target["reviewer_notes"] = str(decision.get("reviewer_notes", ""))
        applied += 1
    return applied


def imported_decisions(paths: Sequence[Path]) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for path in paths:
        for raw in read_jsonl(path):
            if isinstance(raw.get("decisions"), list):
                rows.extend(raw["decisions"])
            else:
                rows.append(raw)
    expected = {str(row.get("candidate_id", "")) for row in rows}
    return validate_decisions(rows, expected)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidates", type=Path, required=True)
    parser.add_argument("--search-plan", type=Path, required=True)
    parser.add_argument("--screening-ledger", type=Path, required=True)
    parser.add_argument("--llm-config", type=Path)
    parser.add_argument("--batch-size", type=int, default=32)
    parser.add_argument("--max-workers", type=int, default=4)
    parser.add_argument("--cache-dir", type=Path)
    parser.add_argument("--no-cache", action="store_true")
    parser.add_argument("--refresh-cache", action="store_true")
    parser.add_argument("--rescreen", action="store_true")
    parser.add_argument("--prepare-only", type=Path, help="Write agent-default batch manifests instead of calling a provider.")
    parser.add_argument("--decisions-jsonl", type=Path, action="append", default=[], help="Apply host-Agent or human decisions without a provider call.")
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    if not 1 <= args.batch_size <= 100:
        parser.error("--batch-size must be between 1 and 100")
    if not 1 <= args.max_workers <= 16:
        parser.error("--max-workers must be between 1 and 16")
    if not args.llm_config and not args.prepare_only and not args.decisions_jsonl:
        parser.error("provide --llm-config, --prepare-only, or --decisions-jsonl")

    started = time.monotonic()
    candidates = read_jsonl(args.candidates)
    candidate_by_id = {str(row["candidate_id"]): row for row in candidates}
    plan = load_data(args.search_plan)
    fieldnames, ledger_rows = read_ledger(args.screening_ledger)
    missing_fields = [field for field in SCREEN_FIELDS if field not in fieldnames]
    if missing_fields:
        raise ValueError("screening ledger is missing columns: " + ", ".join(missing_fields))
    ledger_ids = {str(row.get("candidate_id", "")) for row in ledger_rows}
    if ledger_ids != set(candidate_by_id):
        raise ValueError("candidate file and screening ledger candidate IDs do not match")

    if args.decisions_jsonl:
        decisions = imported_decisions(args.decisions_jsonl)
        applied = apply_decisions(ledger_rows, decisions)
        write_ledger(args.screening_ledger, fieldnames, ledger_rows)
        print(f"PASS: applied {applied} imported screening decisions", flush=True)

    ledger_by_id = {row["candidate_id"]: row for row in ledger_rows}
    pending_ids = [
        candidate_id for candidate_id in candidate_by_id
        if args.rescreen or ledger_by_id[candidate_id].get("decision") not in DECISIONS
    ]
    pending = sorted(
        (compact_candidate(candidate_by_id[candidate_id]) for candidate_id in pending_ids),
        key=lambda row: (-int(row.get("screening_priority", 0) or 0), row["candidate_id"]),
    )
    batches = [pending[index:index + args.batch_size] for index in range(0, len(pending), args.batch_size)]
    prompt = get_prompt("candidate_screening")
    search_context = {
        "scenario_terms": plan.get("scenario_terms", ""),
        "selection_policy": plan.get("selection_policy", {}),
        "buckets": [{
            "bucket": bucket.get("bucket"),
            "expected_role": bucket.get("expected_role"),
            "exclusion_terms": bucket.get("exclusion_terms", []),
        } for bucket in plan.get("buckets", []) if bucket.get("status") != "not_applicable"],
        "global_exclusion_terms": plan.get("llm_expansion", {}).get("global_exclusion_terms", []),
    }

    if args.prepare_only:
        args.prepare_only.parent.mkdir(parents=True, exist_ok=True)
        with args.prepare_only.open("w", encoding="utf-8") as handle:
            for index, batch in enumerate(batches, start=1):
                handle.write(json.dumps({
                    "batch_id": f"screening_batch_{index:04d}",
                    "search_context": search_context,
                    "candidates": batch,
                    "system_prompt": prompt["system"],
                    "output_contract": prompt["output_contract"],
                }, ensure_ascii=False) + "\n")
        print(f"PASS: wrote {len(batches)} agent-default screening batches to {args.prepare_only}", flush=True)
        return 0
    if not args.llm_config:
        remaining = sum(row.get("decision") not in DECISIONS for row in ledger_rows)
        print(f"PASS: {remaining} candidates remain pending", flush=True)
        return 0

    runtime = LLMRuntime(args.llm_config)
    cache_dir = args.cache_dir or args.screening_ledger.parent / ".screening-cache"

    def screen_batch(batch: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
        fingerprint = batch_fingerprint(runtime, search_context, batch)
        cache_path = cache_dir / f"{fingerprint}.json"
        if not args.no_cache and not args.refresh_cache and cache_path.is_file():
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            decisions = validate_decisions(cached.get("decisions"), {row["candidate_id"] for row in batch})
            return {"decisions": decisions, "cache_hit": True}
        user = (
            "SEARCH_CONTEXT_JSON:\n" + json.dumps(search_context, ensure_ascii=False, indent=2)
            + "\n\nCANDIDATES_JSON:\n" + json.dumps(batch, ensure_ascii=False, indent=2)
            + "\n\nOUTPUT_CONTRACT:\n" + prompt["output_contract"]
        )
        result = runtime.call_json("candidate_screening", prompt["system"], user, data_class="public")
        if not isinstance(result, dict):
            raise ValueError("candidate screening must return a JSON object")
        decisions = validate_decisions(result.get("decisions"), {row["candidate_id"] for row in batch})
        if not args.no_cache:
            cache_dir.mkdir(parents=True, exist_ok=True)
            temporary = cache_path.with_name(f".{cache_path.name}.{threading.get_ident()}.tmp")
            temporary.write_text(json.dumps({
                "cache_version": "1.0", "fingerprint": fingerprint, "decisions": decisions,
            }, ensure_ascii=False, indent=2), encoding="utf-8")
            temporary.replace(cache_path)
        return {"decisions": decisions, "cache_hit": False}

    def screen_batch_resilient(batch: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
        try:
            return screen_batch(batch)
        except ValueError:
            if len(batch) <= 1:
                raise
            midpoint = len(batch) // 2
            left = screen_batch_resilient(batch[:midpoint])
            right = screen_batch_resilient(batch[midpoint:])
            return {
                "decisions": left["decisions"] + right["decisions"],
                "cache_hit": bool(left["cache_hit"] and right["cache_hit"]),
                "split_recovery": True,
            }

    results: List[Dict[str, Any]] = []
    if batches:
        with ThreadPoolExecutor(max_workers=min(args.max_workers, len(batches))) as executor:
            futures = {executor.submit(screen_batch_resilient, batch): index for index, batch in enumerate(batches)}
            progress_interval = max(1, len(futures) // 20)
            for completed, future in enumerate(as_completed(futures), start=1):
                result = future.result()
                results.append(result)
                if completed == 1 or completed == len(futures) or completed % progress_interval == 0:
                    print(f"SCREEN progress {completed}/{len(futures)}", flush=True)
    decisions = [decision for result in results for decision in result["decisions"]]
    apply_decisions(ledger_rows, decisions)
    write_ledger(args.screening_ledger, fieldnames, ledger_rows)
    report = {
        "screening_performance_version": "1.0",
        "elapsed_seconds": round(time.monotonic() - started, 3),
        "total_candidates": len(candidates),
        "processed_candidates": len(decisions),
        "remaining_pending": sum(row.get("decision") not in DECISIONS for row in ledger_rows),
        "included": sum(row.get("decision") == "include" for row in ledger_rows),
        "excluded": sum(row.get("decision") == "exclude" for row in ledger_rows),
        "batch_size": args.batch_size,
        "batches": len(batches),
        "cache_hits": sum(bool(result["cache_hit"]) for result in results),
        "split_recoveries": sum(bool(result.get("split_recovery")) for result in results),
        "max_workers": args.max_workers,
    }
    report_path = args.report or args.screening_ledger.with_name("screening-performance.json")
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(
        f"PASS: screened {len(decisions)} candidates in {report['elapsed_seconds']}s; "
        f"{report['remaining_pending']} pending",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
