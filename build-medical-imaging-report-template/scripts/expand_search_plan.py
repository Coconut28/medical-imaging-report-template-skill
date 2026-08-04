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
        key = cleaned.casefold()
        if cleaned and key not in seen:
            seen.add(key)
            result.append(cleaned)
    return result


def proposed_backend_queries(expansion: Dict[str, Any], backend: str) -> List[str]:
    values: List[str] = []
    direct = expansion.get("database_queries", {})
    if isinstance(direct, dict) and isinstance(direct.get(backend), list):
        values.extend(str(value) for value in direct[backend])
    for item in expansion.get("queries", []):
        if not isinstance(item, dict):
            continue
        backend_values = item.get("backend_queries", {})
        if isinstance(backend_values, dict) and backend_values.get(backend):
            value = backend_values[backend]
            if isinstance(value, list):
                values.extend(str(part) for part in value)
            else:
                values.append(str(value))
    return values


def search_planning_user_prompt(request: Dict[str, Any], plan: Dict[str, Any], prompt: Dict[str, Any]) -> str:
    return (
        "REQUEST_JSON:\n" + json.dumps(request, ensure_ascii=False, indent=2)
        + "\n\nMANDATORY_PLAN_JSON:\n" + json.dumps(plan, ensure_ascii=False, indent=2)
        + "\n\nOUTPUT_CONTRACT:\n" + prompt["output_contract"]
    )


def apply_expansion(
    plan: Dict[str, Any],
    result: Dict[str, Any],
    *,
    provider: str,
    model: str,
    prompt: Dict[str, Any],
) -> Dict[str, Any]:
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
        for backend in ("pubmed", "europe_pmc", "crossref", "openalex"):
            current = bucket["database_queries"].get(backend, [])
            proposed = proposed_backend_queries(expansion, backend)
            # Generic additions remain useful if no backend-specific syntax was proposed.
            # Keep the three deterministic breadth guards first, then give one
            # default execution slot to scenario-specific LLM syntax before
            # falling back to the remaining portable queries.
            bucket["database_queries"][backend] = unique(current[:3] + proposed + additions + current[3:])[:16]
        bucket["llm_query_rationales"] = [item for item in expansion.get("queries", []) if isinstance(item, dict) and item.get("query")]
        bucket["exclusion_terms"] = unique(expansion.get("exclusion_terms", []))[:12]
    plan["plan_version"] = "2.1"
    plan["llm_expansion"] = {
        "provider": provider,
        "model": model,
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


def expand(request: Dict[str, Any], runtime: LLMRuntime) -> Dict[str, Any]:
    plan = build_search_plan(request)
    prompt = get_prompt("search_planning")
    result = runtime.call_json(
        "search_planning",
        prompt["system"],
        search_planning_user_prompt(request, plan, prompt),
        data_class="public",
    )
    if not isinstance(result, dict):
        raise ValueError("search planning must return a JSON object")
    route = runtime.route("search_planning")
    return apply_expansion(
        plan,
        result,
        provider=route["provider_name"],
        model=route["model"],
        prompt=prompt,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("request", type=Path)
    route = parser.add_mutually_exclusive_group(required=True)
    route.add_argument("--llm-config", type=Path)
    route.add_argument("--prepare-only", type=Path, help="Write a portable agent-default search-planning task.")
    route.add_argument("--expansion-json", type=Path, help="Apply a host-Agent search-planning response.")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    request = load_data(args.request)
    if args.llm_config:
        result = expand(request, LLMRuntime(args.llm_config))
    else:
        plan = build_search_plan(request)
        prompt = get_prompt("search_planning")
        if args.prepare_only:
            write_json(args.prepare_only, {
                "task": "search_planning",
                "request": request,
                "mandatory_plan": plan,
                "system_prompt": prompt["system"],
                "user_prompt": search_planning_user_prompt(request, plan, prompt),
                "output_contract": prompt["output_contract"],
            })
            write_json(args.output, plan)
            print(f"PASS: wrote agent-default task to {args.prepare_only} and base plan to {args.output}")
            return 0
        raw = load_data(args.expansion_json)
        expansion = raw.get("result", raw) if isinstance(raw, dict) else raw
        if not isinstance(expansion, dict):
            parser.error("--expansion-json must contain a JSON/YAML object")
        result = apply_expansion(
            plan,
            expansion,
            provider="agent_default",
            model="agent_default/unknown",
            prompt=prompt,
        )
    write_json(args.output, result)
    print(f"PASS: preserved {len(result['buckets'])} mandatory buckets and added LLM expansion")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
