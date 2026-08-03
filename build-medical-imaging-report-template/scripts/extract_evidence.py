#!/usr/bin/env python3
"""Extract and optionally verify atomic evidence claims from located document chunks."""

from __future__ import annotations

import argparse
import json
import re
from collections import Counter
from pathlib import Path
from typing import Any, Dict, Iterable, List, Tuple

from _common import load_data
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
    ledger = {
        "chunk_id": chunk["chunk_id"],
        "locator": chunk["locator"],
        "coverage_units": result.get("coverage_units", []),
        "coverage_complete": bool(result.get("coverage_complete", False)),
        "unresolved_ambiguities": result.get("unresolved_ambiguities", []),
        "claims_before": len(claims),
        "claims_after": len(augmented),
    }
    return augmented, ledger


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


def write_jsonl(path: Path, rows: Iterable[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("chunks", type=Path)
    parser.add_argument("--request", type=Path, required=True)
    parser.add_argument("--llm-config", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--verify", action="store_true")
    parser.add_argument("--coverage-audit", action="store_true")
    parser.add_argument("--coverage-ledger", type=Path)
    args = parser.parse_args()
    chunks = read_jsonl(args.chunks)
    request = load_data(args.request)
    runtime = LLMRuntime(args.llm_config)
    all_claims = []
    coverage_ledgers = []
    for chunk in chunks:
        claims = extract_chunk(runtime, request, chunk)
        if args.coverage_audit:
            claims, ledger = audit_chunk_coverage(runtime, chunk, claims)
            coverage_ledgers.append(ledger)
        all_claims.extend(verify_chunk(runtime, chunk, claims) if args.verify else claims)
    write_jsonl(args.output, all_claims)
    if args.coverage_audit:
        ledger_path = args.coverage_ledger or args.output.with_name(args.output.stem + ".coverage.jsonl")
        write_jsonl(ledger_path, coverage_ledgers)
    print(f"PASS: wrote {len(all_claims)} atomic claims from {len(chunks)} chunks")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
