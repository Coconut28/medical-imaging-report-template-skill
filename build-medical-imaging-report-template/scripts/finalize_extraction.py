#!/usr/bin/env python3
"""Build and verify the hard evidence-extraction completion gate."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List

from _common import load_data, schema_errors, write_json
from prompt_pack import get_prompt


REVIEWED = {"model_checked", "human_verified"}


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


def duplicates(values: Iterable[str]) -> List[str]:
    counts = Counter(values)
    return sorted(value for value, count in counts.items() if count > 1)


def artifact_record(path: Path, output_parent: Path) -> Dict[str, str]:
    return {"path": os.path.relpath(path.resolve(), output_parent.resolve()), "sha256": sha256(path)}


def expected_run_fingerprint(
    request: Dict[str, Any], model_identity: Dict[str, Any], *, coverage_audit: bool, verification: bool
) -> str:
    tasks = ["evidence_extraction"]
    if coverage_audit:
        tasks.append("evidence_coverage_audit")
    if verification:
        tasks.append("evidence_verification")
    payload = {
        "fingerprint_version": "1.0",
        "request": request,
        "model_identity": model_identity,
        "coverage_audit": coverage_audit,
        "verification": verification,
        "prompts": {task: get_prompt(task) for task in tasks},
    }
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()


def build_completion(
    *,
    chunks_path: Path,
    request_path: Path,
    claims_path: Path,
    coverage_path: Path,
    performance_path: Path,
    output_path: Path,
) -> Dict[str, Any]:
    errors: List[str] = []
    chunks = read_jsonl(chunks_path)
    claims = read_jsonl(claims_path)
    coverage = read_jsonl(coverage_path)
    performance = load_data(performance_path)
    request = load_data(request_path)

    chunk_ids = [str(row.get("chunk_id", "")) for row in chunks]
    if repeated := duplicates(chunk_ids):
        errors.append("duplicate chunk IDs: " + ", ".join(repeated))
    if any(not value for value in chunk_ids):
        errors.append("every chunk requires chunk_id")
    chunk_by_id = {str(row.get("chunk_id", "")): row for row in chunks}
    malformed_chunks = [
        str(row.get("chunk_id", "<unknown>"))
        for row in chunks
        if not str(row.get("source_id", "")).strip() or not str(row.get("artifact_id", "")).strip()
    ]
    if malformed_chunks:
        errors.append("chunks require source_id and artifact_id: " + ", ".join(malformed_chunks[:20]))

    claim_ids = [str(row.get("claim_id", "")) for row in claims]
    if repeated := duplicates(claim_ids):
        errors.append("duplicate claim IDs: " + ", ".join(repeated))
    if any(not value for value in claim_ids):
        errors.append("every claim requires claim_id")

    coverage_ids = [str(row.get("chunk_id", "")) for row in coverage]
    if repeated := duplicates(coverage_ids):
        errors.append("duplicate coverage-ledger chunk IDs: " + ", ".join(repeated))
    coverage_by_id = {str(row.get("chunk_id", "")): row for row in coverage}

    provenance_valid = not malformed_chunks
    for claim in claims:
        claim_id = str(claim.get("claim_id", "<unknown>"))
        chunk = chunk_by_id.get(str(claim.get("chunk_id", "")))
        if not chunk:
            errors.append(f"claim {claim_id}: unknown chunk_id")
            provenance_valid = False
            continue
        for key in ("source_id", "artifact_id"):
            if str(claim.get(key, "")) != str(chunk.get(key, "")):
                errors.append(f"claim {claim_id}: {key} does not match its chunk")
                provenance_valid = False

    source_ids = sorted({str(row.get("source_id", "")) for row in chunks if row.get("source_id")})
    claims_by_source = Counter(str(row.get("source_id", "")) for row in claims)
    reviewed_by_source = Counter(
        str(row.get("source_id", "")) for row in claims if row.get("review_status") in REVIEWED
    )
    source_metrics = {
        source_id: {
            "chunks": sum(str(row.get("source_id", "")) == source_id for row in chunks),
            "artifacts": len({str(row.get("artifact_id", "")) for row in chunks if str(row.get("source_id", "")) == source_id}),
            "claims": claims_by_source[source_id],
            "reviewed_claims": reviewed_by_source[source_id],
        }
        for source_id in source_ids
    }
    unresolved = sum(len(row.get("unresolved_ambiguities", [])) for row in coverage)
    coverage_contract_valid = True
    claim_ids_by_chunk: Dict[str, set[str]] = {}
    for claim in claims:
        identifiers = claim_ids_by_chunk.setdefault(str(claim.get("chunk_id", "")), set())
        identifiers.update({str(claim.get("claim_id", "")), str(claim.get("claim_id", "")).split(".")[-1]})
    for chunk_id, chunk in chunk_by_id.items():
        row = coverage_by_id.get(chunk_id, {})
        units = row.get("coverage_units", [])
        if not isinstance(units, list) or (str(chunk.get("content", "")).strip() and not units):
            coverage_contract_valid = False
            errors.append(f"{chunk_id}: coverage ledger has no source-unit inventory")
            continue
        unit_ids = [str(unit.get("unit_id", "")) for unit in units if isinstance(unit, dict)]
        if len(unit_ids) != len(units) or any(not value for value in unit_ids) or duplicates(unit_ids):
            coverage_contract_valid = False
            errors.append(f"{chunk_id}: coverage units require unique non-empty unit_id values")
        for unit in units:
            if not isinstance(unit, dict):
                continue
            decision = str(unit.get("decision", ""))
            if decision in {"covered", "missing_claim"}:
                covered_by = unit.get("covered_by", [])
                retained_ids = claim_ids_by_chunk.get(chunk_id, set())
                def resolves(value: Any) -> bool:
                    reference = str(value)
                    return reference in retained_ids or any(
                        identifier.startswith(reference + "_") for identifier in retained_ids
                    )
                if not isinstance(covered_by, list) or not covered_by or any(
                    not resolves(value) for value in covered_by
                ):
                    coverage_contract_valid = False
                    errors.append(f"{chunk_id}: reportable coverage unit is not bound to retained Claims")
            elif decision == "non_report_content":
                if not str(unit.get("reason", "")).strip():
                    coverage_contract_valid = False
                    errors.append(f"{chunk_id}: non-report coverage unit requires reason")
            else:
                coverage_contract_valid = False
                errors.append(f"{chunk_id}: invalid coverage decision {decision!r}")
    coverage_complete = (
        set(coverage_by_id) == set(chunk_by_id)
        and all(bool(coverage_by_id[chunk_id].get("coverage_complete")) for chunk_id in chunk_by_id)
        and unresolved == 0
        and coverage_contract_valid
    )
    verification_complete = bool(claims) and all(row.get("review_status") in REVIEWED for row in claims)
    every_source_has_claims = bool(source_ids) and all(claims_by_source[source_id] > 0 for source_id in source_ids)
    current_fingerprint = expected_run_fingerprint(
        request,
        performance.get("model_identity", {}),
        coverage_audit=bool(performance.get("coverage_audit")),
        verification=bool(performance.get("verification")),
    )
    run_fingerprint_current = str(performance.get("extraction_run_fingerprint", "")) == current_fingerprint
    gates = {
        "chunks_present": bool(chunks),
        "claims_present": bool(claims),
        "every_source_has_claims": every_source_has_claims,
        "coverage_audit_complete": bool(performance.get("coverage_audit")) and coverage_complete,
        "verification_complete": bool(performance.get("verification")) and verification_complete,
        "claim_provenance_valid": provenance_valid,
        "run_fingerprint_current": run_fingerprint_current,
    }
    if not gates["chunks_present"]:
        errors.append("no located source chunks were supplied")
    if not gates["claims_present"]:
        errors.append("evidence extraction produced zero claims")
    if not every_source_has_claims:
        missing = [source_id for source_id in source_ids if claims_by_source[source_id] == 0]
        errors.append("retained sources with zero extracted claims: " + ", ".join(missing))
    if not gates["coverage_audit_complete"]:
        missing = sorted(set(chunk_by_id) - set(coverage_by_id))
        errors.append("coverage audit is incomplete" + (": missing " + ", ".join(missing[:20]) if missing else ""))
    if not gates["verification_complete"]:
        errors.append("every retained claim must be model_checked or human_verified")
    if not run_fingerprint_current:
        errors.append("extraction prompt/model/request fingerprint is stale or invalid")

    output_parent = output_path.parent
    result = {
        "completion_version": "1.0",
        "status": "complete" if all(gates.values()) and not errors else "incomplete",
        "generated_at": utc_now(),
        "artifacts": {
            "chunks": artifact_record(chunks_path, output_parent),
            "request": artifact_record(request_path, output_parent),
            "claims": artifact_record(claims_path, output_parent),
            "coverage_ledger": artifact_record(coverage_path, output_parent),
            "performance": artifact_record(performance_path, output_parent),
        },
        "run": {
            "extraction_run_fingerprint": str(performance.get("extraction_run_fingerprint", "")),
            "model_identity": performance.get("model_identity", {}),
            "execution_mode": performance.get("execution_mode", ""),
            "coverage_audit": bool(performance.get("coverage_audit")),
            "verification": bool(performance.get("verification")),
        },
        "metrics": {
            "chunks": len(chunks),
            "claims": len(claims),
            "reviewed_claims": sum(row.get("review_status") in REVIEWED for row in claims),
            "sources": len(source_ids),
            "sources_with_claims": sum(claims_by_source[source_id] > 0 for source_id in source_ids),
            "coverage_chunks": len(coverage),
            "coverage_complete_chunks": sum(bool(row.get("coverage_complete")) for row in coverage),
            "unresolved_ambiguities": unresolved,
        },
        "source_metrics": source_metrics,
        "gates": gates,
        "errors": errors,
    }
    schema_messages = schema_errors(result, "extraction-completion.schema.json")
    if schema_messages:
        result["status"] = "incomplete"
        result["errors"].extend("extraction-completion schema: " + message for message in schema_messages)
    return result


def validate_completion_file(path: Path, *, require_complete: bool = True) -> Dict[str, Any]:
    errors: List[str] = []
    try:
        data = load_data(path)
    except Exception as exc:
        return {"valid": False, "errors": [str(exc)], "data": {}, "artifact_paths": {}}
    errors.extend(schema_errors(data, "extraction-completion.schema.json"))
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
    if require_complete and data.get("status") != "complete":
        errors.append("extraction completion status is not complete")
    if data.get("status") == "complete" and (data.get("errors") or not data.get("gates") or not all(data["gates"].values())):
        errors.append("complete status is inconsistent with failed gates or recorded errors")
    required = {"chunks", "request", "claims", "coverage_ledger", "performance"}
    if not errors and required <= set(artifact_paths):
        try:
            recomputed = build_completion(
                chunks_path=artifact_paths["chunks"],
                request_path=artifact_paths["request"],
                claims_path=artifact_paths["claims"],
                coverage_path=artifact_paths["coverage_ledger"],
                performance_path=artifact_paths["performance"],
                output_path=path,
            )
            for key in ("status", "run", "metrics", "source_metrics", "gates", "errors"):
                if data.get(key) != recomputed.get(key):
                    errors.append(f"extraction completion {key} does not match deterministic recomputation")
        except Exception as exc:
            errors.append(f"extraction completion could not be recomputed: {exc}")
    return {"valid": not errors, "errors": errors, "data": data, "artifact_paths": artifact_paths}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chunks", type=Path, required=True)
    parser.add_argument("--request", type=Path, required=True)
    parser.add_argument("--claims", type=Path, required=True)
    parser.add_argument("--coverage-ledger", type=Path, required=True)
    parser.add_argument("--performance-report", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        result = build_completion(
            chunks_path=args.chunks,
            request_path=args.request,
            claims_path=args.claims,
            coverage_path=args.coverage_ledger,
            performance_path=args.performance_report,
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
