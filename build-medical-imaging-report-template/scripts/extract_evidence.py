#!/usr/bin/env python3
"""Extract, coverage-audit, verify, and hash atomic evidence from located chunks."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from _common import load_data
from finalize_extraction import build_completion as build_extraction_completion
from finalize_extraction import expected_run_fingerprint
from llm_runtime import LLMRuntime
from prompt_pack import get_prompt


CLAIM_ENUMS = {
    "claim_type": {
        "section_requirement", "field_requirement", "definition", "value_set",
        "measurement", "conditional_rule", "recommendation", "localization",
        "research_candidate",
    },
    "requirement_level": {"required", "recommended", "conditional", "optional", "descriptive"},
    "data_type": {
        "string", "text", "integer", "decimal", "boolean", "date", "datetime",
        "code", "quantity", "choice", "multichoice", "object", "array", "unknown",
    },
    "laterality": {"left", "right", "bilateral", "left_right", "midline", "none", "unknown"},
    "extraction_mode": {"explicit", "inferred"},
    "review_status": {"unreviewed", "model_checked", "human_verified", "rejected"},
}
LIST_FIELDS = {"candidate_path", "allowed_values", "dependencies", "exclusions", "coverage_tags"}
PROTECTED_REVISION_FIELDS = {
    "claim_id", "source_id", "artifact_id", "chunk_id", "locator", "review_status",
}


def read_jsonl(path: Path) -> List[Dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def safe_id(value: str) -> str:
    return re.sub(r"[^a-z0-9._-]+", "_", value.lower()).strip("_")


def validate_claim(claim: Dict[str, Any]) -> None:
    errors = []
    if not claim.get("claim_id"):
        errors.append("claim_id is empty")
    if not claim.get("candidate_field"):
        errors.append("candidate_field is empty")
    for field, allowed in CLAIM_ENUMS.items():
        if claim.get(field) not in allowed:
            errors.append(f"{field} has unsupported value {claim.get(field)!r}")
    for field in LIST_FIELDS:
        if not isinstance(claim.get(field), list):
            errors.append(f"{field} must be an array")
    if not isinstance(claim.get("scenario_scope"), dict):
        errors.append("scenario_scope must be an object")
    if not isinstance(claim.get("confidence"), (int, float)):
        errors.append("confidence must be numeric")
    if errors:
        raise ValueError(f"invalid extracted claim {claim.get('claim_id', '<unknown>')}: " + "; ".join(errors))


def normalize_claim(chunk: Dict[str, Any], raw: Dict[str, Any], index: int) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("each extracted claim must be a JSON object")
    local = safe_id(str(raw.get("local_claim_id") or f"c{index:03d}"))
    claim = {
        "claim_id": f"{chunk['chunk_id']}.{local}",
        "source_id": chunk["source_id"],
        "artifact_id": chunk["artifact_id"],
        "chunk_id": chunk["chunk_id"],
        "locator": chunk["locator"],
        "claim_type": raw.get("claim_type", "research_candidate"),
        "candidate_path": raw.get("candidate_path", []),
        "candidate_field": safe_id(str(raw.get("candidate_field", "unnamed_field"))),
        "definition": raw.get("definition", ""),
        "requirement_level": raw.get("requirement_level", "descriptive"),
        "data_type": raw.get("data_type", "unknown"),
        "cardinality": raw.get("cardinality", ""),
        "laterality": raw.get("laterality", "unknown"),
        "unit": raw.get("unit", ""),
        "allowed_values": raw.get("allowed_values", []),
        "measurement_method": raw.get("measurement_method", ""),
        "reference_standard": raw.get("reference_standard", ""),
        "threshold": raw.get("threshold", ""),
        "activation_condition": raw.get("activation_condition", ""),
        "dependencies": raw.get("dependencies", []),
        "scenario_scope": raw.get("scenario_scope", {}),
        "exclusions": raw.get("exclusions", []),
        "paraphrase": raw.get("paraphrase", ""),
        "evidence_excerpt": str(raw.get("supporting_excerpt", ""))[:500],
        "extraction_mode": raw.get("extraction_mode", "inferred"),
        "confidence": max(0.0, min(1.0, float(raw.get("confidence", 0.5)))),
        "coverage_tags": raw.get("coverage_tags", []),
        "review_status": "unreviewed",
    }
    validate_claim(claim)
    return claim


def normalize_claims(chunk: Dict[str, Any], rows: Any) -> List[Dict[str, Any]]:
    if not isinstance(rows, list):
        raise ValueError("LLM claims output must be an array")
    claims = [normalize_claim(chunk, raw, index) for index, raw in enumerate(rows, start=1)]
    repeated = {claim_id for claim_id, count in Counter(claim["claim_id"] for claim in claims).items() if count > 1}
    if repeated:
        raise ValueError("duplicate extracted claim IDs: " + ", ".join(sorted(repeated)))
    return claims


def extract_chunk(runtime: LLMRuntime, request: Dict[str, Any], chunk: Dict[str, Any]) -> List[Dict[str, Any]]:
    prompt = get_prompt("evidence_extraction")
    user = (
        "SCENARIO_JSON:\n" + json.dumps(request.get("scenario", {}), ensure_ascii=False)
        + "\n\nFEW_SHOT_EXAMPLES_FOR_FORMAT_AND_BOUNDARIES_ONLY:\n" + prompt.get("few_shot_examples", "")
        + "\n\nCHUNK_METADATA_JSON:\n" + json.dumps({key: chunk[key] for key in ("chunk_id", "source_id", "artifact_id", "locator", "content_type")}, ensure_ascii=False)
        + "\n\nSOURCE_CHUNK:\n" + chunk["content"]
        + "\n\nOUTPUT_CONTRACT:\n" + prompt["output_contract"]
    )
    result = runtime.call_json("evidence_extraction", prompt["system"], user, data_class="public")
    if not isinstance(result, dict):
        raise ValueError("evidence extractor must return a JSON object")
    return normalize_claims(chunk, result.get("claims", []))


def claim_key(claim: Dict[str, Any]) -> tuple:
    return (
        tuple(claim.get("candidate_path", [])),
        claim.get("candidate_field", ""),
        claim.get("claim_type", ""),
        claim.get("data_type", ""),
        claim.get("activation_condition", ""),
    )


def apply_coverage_result(
    chunk: Dict[str, Any], claims: List[Dict[str, Any]], result: Any
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    if not isinstance(result, dict):
        raise ValueError("coverage auditor must return a JSON object")
    known = {claim_key(claim) for claim in claims}
    augmented = list(claims)
    for raw in result.get("missing_claims", []):
        candidate = normalize_claim(chunk, raw, len(augmented) + 1)
        key = claim_key(candidate)
        if key not in known:
            candidate["verification_note"] = "added by source-unit coverage audit"
            augmented.append(candidate)
            known.add(key)
    units = result.get("coverage_units", [])
    if not isinstance(units, list) or (str(chunk.get("content", "")).strip() and not units):
        raise ValueError(f"{chunk['chunk_id']}: coverage audit must inventory at least one source unit")
    known_claim_ids = {
        identifier
        for claim in augmented
        for identifier in (claim["claim_id"], claim["claim_id"].split(".")[-1])
    }
    unit_ids = []
    for unit in units:
        if not isinstance(unit, dict) or not str(unit.get("unit_id", "")).strip():
            raise ValueError(f"{chunk['chunk_id']}: every coverage unit requires unit_id")
        unit_ids.append(str(unit["unit_id"]))
        decision = str(unit.get("decision", ""))
        if decision not in {"covered", "missing_claim", "non_report_content"}:
            raise ValueError(f"{chunk['chunk_id']}: unsupported coverage decision {decision!r}")
        covered_by = unit.get("covered_by", [])
        if decision in {"covered", "missing_claim"}:
            if not isinstance(covered_by, list) or not covered_by:
                raise ValueError(f"{chunk['chunk_id']}: reportable coverage unit requires covered_by")
            unknown = sorted(str(value) for value in covered_by if str(value) not in known_claim_ids)
            if unknown:
                raise ValueError(f"{chunk['chunk_id']}: coverage unit references unknown Claims {unknown}")
        elif not str(unit.get("reason", "")).strip():
            raise ValueError(f"{chunk['chunk_id']}: non-report content coverage unit requires reason")
    repeated_units = {value for value, count in Counter(unit_ids).items() if count > 1}
    if repeated_units:
        raise ValueError(f"{chunk['chunk_id']}: duplicate coverage unit IDs: {sorted(repeated_units)}")
    ledger = {
        "chunk_id": chunk["chunk_id"],
        "locator": chunk["locator"],
        "coverage_units": units,
        "coverage_complete": bool(result.get("coverage_complete", False)),
        "unresolved_ambiguities": result.get("unresolved_ambiguities", []),
        "claims_before": len(claims),
        "claims_after": len(augmented),
    }
    return augmented, ledger


def audit_chunk_coverage(runtime: LLMRuntime, chunk: Dict[str, Any], claims: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    prompt = get_prompt("evidence_coverage_audit")
    claim_contract = get_prompt("evidence_extraction")["output_contract"]
    user = (
        "CHUNK_METADATA_JSON:\n" + json.dumps({key: chunk[key] for key in ("chunk_id", "locator", "content_type")}, ensure_ascii=False)
        + "\n\nSOURCE_CHUNK:\n" + chunk["content"]
        + "\n\nEXISTING_CLAIMS_JSON:\n" + json.dumps(claims, ensure_ascii=False, indent=2)
        + "\n\nMISSING_CLAIM_CONTRACT:\n" + claim_contract
        + "\n\nOUTPUT_CONTRACT:\n" + prompt["output_contract"]
    )
    result = runtime.call_json("evidence_coverage_audit", prompt["system"], user, data_class="public")
    return apply_coverage_result(chunk, claims, result)


def revise_claim(claim: Dict[str, Any], patch: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str]]:
    revised = dict(claim)
    ignored = []
    for key, value in patch.items():
        canonical_key = "evidence_excerpt" if key == "supporting_excerpt" else key
        if canonical_key in PROTECTED_REVISION_FIELDS or canonical_key not in revised:
            ignored.append(key)
            continue
        if canonical_key == "candidate_field":
            value = safe_id(str(value))
        if canonical_key == "confidence":
            value = max(0.0, min(1.0, float(value)))
        if canonical_key == "evidence_excerpt":
            value = str(value)[:500]
        revised[canonical_key] = value
    validate_claim(revised)
    return revised, ignored


def apply_verification_result(
    chunk: Dict[str, Any], claims: List[Dict[str, Any]], result: Any
) -> List[Dict[str, Any]]:
    if not claims:
        return []
    if not isinstance(result, dict) or not isinstance(result.get("decisions", []), list):
        raise ValueError("evidence verifier must return an object containing a decisions array")
    decision_rows = [item for item in result.get("decisions", []) if isinstance(item, dict)]
    decision_ids = [str(item.get("local_claim_id", "")) for item in decision_rows]
    duplicate_decisions = {key for key, count in Counter(decision_ids).items() if key and count > 1}
    decisions = {str(item.get("local_claim_id", "")): item for item in decision_rows}
    verified = []
    for claim in claims:
        local_id = claim["claim_id"].split(".")[-1]
        decision = decisions.get(local_id) or decisions.get(claim["claim_id"])
        if not decision or local_id in duplicate_decisions or claim["claim_id"] in duplicate_decisions:
            claim["review_status"] = "unreviewed"
            claim["verification_note"] = (
                "verifier returned duplicate item decisions"
                if local_id in duplicate_decisions or claim["claim_id"] in duplicate_decisions
                else "verifier returned no item-specific decision"
            )
            verified.append(claim)
            continue
        action = decision.get("decision", "reject")
        if action == "reject":
            continue
        if action == "split":
            split_rows = decision.get("split_claims")
            if not isinstance(split_rows, list) or len(split_rows) < 2:
                claim["review_status"] = "unreviewed"
                claim["verification_note"] = "verifier requested split without at least two split_claims"
                verified.append(claim)
                continue
            split_claims = []
            for split_index, raw in enumerate(split_rows, start=1):
                if not isinstance(raw, dict):
                    raise ValueError(f"split claim {local_id}.{split_index} must be an object")
                split_raw = dict(raw)
                proposed = safe_id(str(split_raw.get("local_claim_id") or f"s{split_index:02d}"))
                split_raw["local_claim_id"] = f"{local_id}_{proposed}"
                split_claim = normalize_claim(chunk, split_raw, split_index)
                split_claim["review_status"] = "model_checked"
                split_claim["verification_note"] = decision.get("reason", "split by verifier")
                split_claims.append(split_claim)
            if len({item["claim_id"] for item in split_claims}) != len(split_claims):
                raise ValueError(f"verifier returned duplicate split claim IDs for {claim['claim_id']}")
            verified.extend(split_claims)
            continue
        if action == "revise":
            if not isinstance(decision.get("revised_claim"), dict):
                claim["review_status"] = "unreviewed"
                claim["verification_note"] = "verifier requested revision without revised_claim"
                verified.append(claim)
                continue
            claim, ignored = revise_claim(claim, decision["revised_claim"])
            suffix = f"; ignored protected/unknown keys: {', '.join(sorted(ignored))}" if ignored else ""
            claim["verification_note"] = decision.get("reason", "") + suffix
        elif action == "accept":
            claim["verification_note"] = decision.get("reason", "")
        else:
            claim["review_status"] = "unreviewed"
            claim["verification_note"] = f"verifier returned unsupported decision {action!r}"
            verified.append(claim)
            continue
        claim["review_status"] = "model_checked"
        verified.append(claim)
    return verified


def verify_chunk(runtime: LLMRuntime, chunk: Dict[str, Any], claims: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    if not claims:
        return []
    prompt = get_prompt("evidence_verification")
    user = (
        "CHUNK_METADATA_JSON:\n" + json.dumps({key: chunk[key] for key in ("chunk_id", "locator")}, ensure_ascii=False)
        + "\n\nSOURCE_CHUNK:\n" + chunk["content"]
        + "\n\nCANDIDATE_CLAIMS_JSON:\n" + json.dumps(claims, ensure_ascii=False, indent=2)
        + "\n\nOUTPUT_CONTRACT:\n" + prompt["output_contract"]
    )
    result = runtime.call_json("evidence_verification", prompt["system"], user, data_class="public")
    return apply_verification_result(chunk, claims, result)


def write_jsonl(path: Path, rows: Iterable[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def cache_fingerprint(
    runtime: LLMRuntime,
    request: Dict[str, Any],
    chunk: Dict[str, Any],
    *,
    coverage_audit: bool,
    verify: bool,
) -> str:
    tasks = ["evidence_extraction"]
    if coverage_audit:
        tasks.append("evidence_coverage_audit")
    if verify:
        tasks.append("evidence_verification")
    routes = {}
    prompts = {}
    for task in tasks:
        route = runtime.route(task)
        routes[task] = {
            key: route.get(key)
            for key in ("provider_name", "model", "protocol", "base_url")
        }
        prompt = get_prompt(task)
        prompts[task] = {
            "pack_version": prompt.get("pack_version"),
            "version": prompt.get("version"),
            "system": prompt.get("system"),
            "output_contract": prompt.get("output_contract"),
        }
    payload = {
        "cache_version": "1.0",
        "request": request,
        "chunk": chunk,
        "coverage_audit": coverage_audit,
        "verify": verify,
        "routes": routes,
        "generation": runtime.config.get("generation", {}),
        "prompts": prompts,
    }
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()


def write_cache(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{threading.get_ident()}.tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def model_identity(runtime: Optional[LLMRuntime], agent_model_id: str = "") -> Dict[str, Any]:
    if runtime:
        routes = {}
        for task in ("evidence_extraction", "evidence_coverage_audit", "evidence_verification"):
            route = runtime.route(task)
            routes[task] = {
                key: route.get(key)
                for key in ("provider_name", "model", "protocol", "base_url")
            }
        return {"provider": "configured", "routes": routes, "generation": runtime.config.get("generation", {})}
    return {"provider": "agent_default", "model": agent_model_id}


def extraction_run_fingerprint(
    request: Dict[str, Any], identity: Dict[str, Any], *, coverage_audit: bool, verify: bool
) -> str:
    return expected_run_fingerprint(
        request, identity, coverage_audit=coverage_audit, verification=verify
    )


def extraction_task_fingerprint(run_fingerprint: str, chunk: Dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(
            {"extraction_run_fingerprint": run_fingerprint, "chunk": chunk},
            ensure_ascii=False,
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()


def write_agent_tasks(
    path: Path,
    chunks: List[Dict[str, Any]],
    request: Dict[str, Any],
    identity: Dict[str, Any],
    run_fingerprint: str,
    *,
    coverage_audit: bool,
    verify: bool,
) -> None:
    extraction_prompt = get_prompt("evidence_extraction")
    coverage_prompt = get_prompt("evidence_coverage_audit") if coverage_audit else None
    verification_prompt = get_prompt("evidence_verification") if verify else None
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for index, chunk in enumerate(chunks, start=1):
            task_fingerprint = extraction_task_fingerprint(run_fingerprint, chunk)
            example = {
                "extraction_run_fingerprint": run_fingerprint,
                "task_fingerprint": task_fingerprint,
                "chunk_id": chunk["chunk_id"],
                "extraction": {"claims": [
                    {
                        "local_claim_id": "example_field",
                        "claim_type": "field_requirement",
                        "candidate_path": ["anatomy", "structure"],
                        "candidate_field": "assessment_status",
                        "definition": "Assessment status for the named structure.",
                        "requirement_level": "recommended",
                        "data_type": "choice",
                        "cardinality": "0..1",
                        "laterality": "none",
                        "unit": "",
                        "allowed_values": ["normal", "abnormal"],
                        "measurement_method": "",
                        "reference_standard": "",
                        "threshold": "",
                        "activation_condition": "",
                        "dependencies": [],
                        "scenario_scope": {},
                        "exclusions": [],
                        "paraphrase": "Record the assessment status.",
                        "supporting_excerpt": "Normal / Abnormal",
                        "extraction_mode": "explicit",
                        "confidence": 0.95,
                        "coverage_tags": ["field", "value_set"]
                    }
                ]},
                "coverage_audit": {
                    "coverage_units": [{
                        "unit_id": "u1", "supporting_excerpt": "Normal / Abnormal",
                        "semantic_role": "field", "covered_by": ["example_field"],
                        "decision": "covered", "reason": "Directly represented by example_field."
                    }],
                    "missing_claims": [],
                    "coverage_complete": True,
                    "unresolved_ambiguities": []
                } if coverage_audit else None,
                "verification": {
                    "decisions": [{"local_claim_id": "example_field", "decision": "accept", "reason": "Directly supported by the supplied chunk.", "revised_claim": {}, "split_claims": []}]
                } if verify else None,
            }
            task = {
                "task_id": f"evidence_chunk_{index:05d}",
                "chunk_id": chunk["chunk_id"],
                "extraction_run_fingerprint": run_fingerprint,
                "task_fingerprint": task_fingerprint,
                "model_identity": identity,
                "scenario": request.get("scenario", {}),
                "chunk": chunk,
                "workflow": {
                    "order": [
                        "evidence_extraction",
                        *( ["evidence_coverage_audit"] if coverage_audit else [] ),
                        *( ["evidence_verification"] if verify else [] ),
                    ],
                    "evidence_extraction": extraction_prompt,
                    "evidence_coverage_audit": coverage_prompt,
                    "evidence_verification": verification_prompt,
                    "instruction": (
                        "Use only this source chunk. Execute the listed stages in order. The coverage audit must inventory every independently reportable source unit, and verification must decide every initial or audit-added claim. Return one JSON object only."
                    ),
                },
                "response_example": example,
                "isolation": {
                    "conversation_history_allowed": False,
                    "fresh_context_required": True,
                    "input_scope": "this manifest only",
                },
            }
            handle.write(json.dumps(task, ensure_ascii=False) + "\n")


def read_agent_responses(
    paths: List[Path], chunks: List[Dict[str, Any]], run_fingerprint: str
) -> Dict[str, Dict[str, Any]]:
    responses: Dict[str, Dict[str, Any]] = {}
    chunk_by_id = {str(chunk["chunk_id"]): chunk for chunk in chunks}
    for path in paths:
        for response in read_jsonl(path):
            chunk_id = str(response.get("chunk_id", ""))
            if chunk_id in responses:
                raise ValueError(f"duplicate agent response for chunk {chunk_id}")
            chunk = chunk_by_id.get(chunk_id)
            if not chunk:
                raise ValueError(f"agent response references unknown chunk {chunk_id}")
            if str(response.get("extraction_run_fingerprint", "")) != run_fingerprint:
                raise ValueError(f"{chunk_id}: extraction_run_fingerprint is stale")
            expected_task = extraction_task_fingerprint(run_fingerprint, chunk)
            if str(response.get("task_fingerprint", "")) != expected_task:
                raise ValueError(f"{chunk_id}: task_fingerprint does not match the current chunk/prompt/model")
            responses[chunk_id] = response
    missing = sorted(set(chunk_by_id) - set(responses))
    if missing:
        raise ValueError("agent responses missing chunks: " + ", ".join(missing[:20]))
    return responses


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("chunks", type=Path)
    parser.add_argument("--request", type=Path, required=True)
    route = parser.add_mutually_exclusive_group(required=True)
    route.add_argument("--llm-config", type=Path)
    route.add_argument("--prepare-only", type=Path, help="Write isolated agent-default extraction manifests without calling a provider.")
    route.add_argument("--responses-jsonl", type=Path, action="append", help="Import isolated agent-default responses; may be repeated.")
    parser.add_argument(
        "--agent-model-id", default=os.getenv("AGENT_MODEL_ID", ""),
        help="Required for agent-default prepare/import so prompt or model changes invalidate stale responses.",
    )
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--verify", action="store_true")
    parser.add_argument("--coverage-audit", action="store_true")
    parser.add_argument("--coverage-ledger", type=Path)
    parser.add_argument("--completion", type=Path, help="Extraction-completion gate; defaults beside OUTPUT.")
    parser.add_argument("--max-workers", type=int, default=4, help="Concurrent chunks; each chunk retains extraction -> audit -> verification order.")
    parser.add_argument("--cache-dir", type=Path, help="Persistent per-chunk cache; default is OUTPUT_PARENT/.evidence-cache.")
    parser.add_argument("--no-cache", action="store_true")
    parser.add_argument("--refresh-cache", action="store_true")
    parser.add_argument("--performance-report", type=Path)
    args = parser.parse_args()
    if not 1 <= args.max_workers <= 32:
        parser.error("--max-workers must be between 1 and 32")
    if not args.coverage_audit or not args.verify:
        parser.error("--coverage-audit and --verify are required for a compilable extraction artifact")
    if (args.prepare_only or args.responses_jsonl) and not str(args.agent_model_id).strip():
        parser.error("--agent-model-id (or AGENT_MODEL_ID) is required for agent-default extraction")
    started = time.monotonic()
    chunks = read_jsonl(args.chunks)
    request = load_data(args.request)
    runtime = LLMRuntime(args.llm_config) if args.llm_config else None
    identity = model_identity(runtime, str(args.agent_model_id).strip())
    run_fingerprint = extraction_run_fingerprint(
        request, identity, coverage_audit=args.coverage_audit, verify=args.verify
    )
    if args.prepare_only:
        write_agent_tasks(
            args.prepare_only, chunks, request, identity, run_fingerprint,
            coverage_audit=args.coverage_audit, verify=args.verify,
        )
        print(
            f"PASS: wrote {len(chunks)} isolated evidence-extraction tasks to {args.prepare_only}",
            flush=True,
        )
        return 0

    cache_dir = args.cache_dir or args.output.parent / ".evidence-cache"

    def process_chunk(index: int, chunk: Dict[str, Any]) -> Dict[str, Any]:
        if runtime is None:
            raise ValueError("provider extraction requires --llm-config")
        chunk_started = time.monotonic()
        fingerprint = cache_fingerprint(
            runtime, request, chunk,
            coverage_audit=args.coverage_audit,
            verify=args.verify,
        )
        cache_path = cache_dir / f"{fingerprint}.json"
        if not args.no_cache and not args.refresh_cache and cache_path.is_file():
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            if cached.get("fingerprint") == fingerprint:
                return {
                    "index": index,
                    "chunk_id": chunk["chunk_id"],
                    "claims": cached.get("claims", []),
                    "coverage_ledger": cached.get("coverage_ledger"),
                    "cache_hit": True,
                    "elapsed_seconds": round(time.monotonic() - chunk_started, 3),
                }
        claims = extract_chunk(runtime, request, chunk)
        ledger = None
        if args.coverage_audit:
            claims, ledger = audit_chunk_coverage(runtime, chunk, claims)
        claims = verify_chunk(runtime, chunk, claims) if args.verify else claims
        if not args.no_cache:
            write_cache(cache_path, {
                "cache_version": "1.0",
                "fingerprint": fingerprint,
                "chunk_id": chunk["chunk_id"],
                "claims": claims,
                "coverage_ledger": ledger,
            })
        return {
            "index": index,
            "chunk_id": chunk["chunk_id"],
            "claims": claims,
            "coverage_ledger": ledger,
            "cache_hit": False,
            "elapsed_seconds": round(time.monotonic() - chunk_started, 3),
        }

    results: List[Dict[str, Any]] = []
    if args.responses_jsonl:
        imported = read_agent_responses(args.responses_jsonl, chunks, run_fingerprint)
        for index, chunk in enumerate(chunks):
            response = imported[chunk["chunk_id"]]
            extraction = response.get("extraction")
            if not isinstance(extraction, dict):
                raise ValueError(f"{chunk['chunk_id']}: response requires extraction object")
            claims = normalize_claims(chunk, extraction.get("claims", []))
            ledger = None
            if args.coverage_audit:
                claims, ledger = apply_coverage_result(chunk, claims, response.get("coverage_audit"))
            if args.verify:
                claims = apply_verification_result(chunk, claims, response.get("verification"))
            results.append({
                "index": index,
                "chunk_id": chunk["chunk_id"],
                "claims": claims,
                "coverage_ledger": ledger,
                "cache_hit": False,
                "elapsed_seconds": 0.0,
            })
    elif chunks:
        with ThreadPoolExecutor(max_workers=min(args.max_workers, len(chunks))) as executor:
            futures = {
                executor.submit(process_chunk, index, chunk): chunk["chunk_id"]
                for index, chunk in enumerate(chunks)
            }
            progress_interval = max(1, len(futures) // 20)
            for completed, future in enumerate(as_completed(futures), start=1):
                result = future.result()
                results.append(result)
                if completed == 1 or completed == len(futures) or completed % progress_interval == 0:
                    cache_label = "cache" if result["cache_hit"] else "model"
                    print(
                        f"EVIDENCE progress {completed}/{len(futures)} {result['chunk_id']} [{cache_label}]",
                        flush=True,
                    )
    results.sort(key=lambda item: item["index"])
    all_claims = [claim for result in results for claim in result["claims"]]
    coverage_ledgers = [
        result["coverage_ledger"]
        for result in results
        if result.get("coverage_ledger") is not None
    ]
    write_jsonl(args.output, all_claims)
    ledger_path = args.coverage_ledger or args.output.with_name(args.output.stem + ".coverage.jsonl")
    write_jsonl(ledger_path, coverage_ledgers)
    performance_path = args.performance_report or args.output.with_name(args.output.stem + ".performance.json")
    performance = {
        "performance_version": "1.0",
        "elapsed_seconds": round(time.monotonic() - started, 3),
        "chunks": len(chunks),
        "claims": len(all_claims),
        "cache_hits": sum(bool(result["cache_hit"]) for result in results),
        "model_processed_chunks": sum(not bool(result["cache_hit"]) for result in results),
        "max_workers": args.max_workers,
        "coverage_audit": args.coverage_audit,
        "verification": args.verify,
        "extraction_run_fingerprint": run_fingerprint,
        "model_identity": identity,
        "execution_mode": "agent_default_import" if args.responses_jsonl else "provider",
        "chunk_elapsed_seconds": {
            result["chunk_id"]: result["elapsed_seconds"] for result in results
        },
    }
    performance_path.parent.mkdir(parents=True, exist_ok=True)
    performance_path.write_text(json.dumps(performance, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    completion_path = args.completion or args.output.with_name(args.output.stem + ".extraction-completion.json")
    completion = build_extraction_completion(
        chunks_path=args.chunks,
        request_path=args.request,
        claims_path=args.output,
        coverage_path=ledger_path,
        performance_path=performance_path,
        output_path=completion_path,
    )
    completion_path.parent.mkdir(parents=True, exist_ok=True)
    completion_path.write_text(json.dumps(completion, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    status_label = "PASS" if completion["status"] == "complete" else "FAIL"
    print(
        f"{status_label}: wrote {len(all_claims)} atomic claims from {len(chunks)} chunks "
        f"in {performance['elapsed_seconds']}s ({performance['cache_hits']} cache hits); "
        f"extraction completion is {completion['status']}",
        flush=True,
    )
    for error in completion["errors"]:
        print(f"ERROR: {error}", flush=True)
    return 0 if completion["status"] == "complete" else 1


if __name__ == "__main__":
    raise SystemExit(main())
