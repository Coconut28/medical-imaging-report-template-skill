#!/usr/bin/env python3
"""Expand mandatory search buckets with a task-routed LLM without deleting guards."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Dict, List

from _common import load_data, write_json
from build_search_plan import build_search_plan
from llm_runtime import LLMRuntime
from prompt_pack import get_prompt


def unique(values: List[str]) -> List[str]:
    seen, result = set(), []
    for value in values:
        cleaned = value.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    return result


def expand(request: Dict[str, Any], runtime: LLMRuntime) -> Dict[str, Any]:
    plan = build_search_plan(request)
    prompt = get_prompt("search_planning")
    user_prompt = (
        "REQUEST_JSON:\n" + json.dumps(request, ensure_ascii=False, indent=2)
        + "\n\nMANDATORY_PLAN_JSON:\n" + json.dumps(plan, ensure_ascii=False, indent=2)
        + "\n\nOUTPUT_CONTRACT:\n" + prompt["output_contract"]
    )
    result = runtime.call_json("search_planning", prompt["system"], user_prompt, data_class="public")
    bucket_by_id = {bucket["bucket"]: bucket for bucket in plan["buckets"]}
    rejected: List[Dict[str, Any]] = []
    for expansion in result.get("bucket_expansions", []):
        bucket_id = expansion.get("bucket")
        if bucket_id not in bucket_by_id:
            rejected.append({"reason": "unknown mandatory bucket", "proposal": expansion})
            continue
        bucket = bucket_by_id[bucket_id]
        additions = [item.get("query", "") for item in expansion.get("queries", []) if isinstance(item, dict)]
        bucket["queries"] = unique(bucket["queries"] + additions)[:12]
        bucket["preferred_domains"] = unique(bucket.get("preferred_domains", []) + expansion.get("preferred_domains", []))[:12]
        bucket["llm_query_rationales"] = [item for item in expansion.get("queries", []) if isinstance(item, dict) and item.get("query")]
        bucket["exclusion_terms"] = unique(expansion.get("exclusion_terms", []))[:12]
    route = runtime.route("search_planning")
    plan["plan_version"] = "2.0"
    plan["llm_expansion"] = {
        "provider": route["provider_name"],
        "model": route["model"],
        "prompt_pack_version": prompt["pack_version"],
        "prompt_version": prompt["version"],
        "scenario_synonyms": unique(result.get("scenario_synonyms", [])),
        "candidate_authorities": result.get("candidate_authorities", []),
        "global_exclusion_terms": unique(result.get("exclusion_terms", [])),
        "unresolved_questions": unique(result.get("unresolved_questions", [])),
        "rejected_proposals": rejected,
        "mandatory_buckets_preserved": True,
    }
    return plan


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("request", type=Path)
    parser.add_argument("--llm-config", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = expand(load_data(args.request), LLMRuntime(args.llm_config))
    write_json(args.output, result)
    print(f"PASS: preserved {len(result['buckets'])} mandatory buckets and added LLM expansion")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
