#!/usr/bin/env python3
"""Create, edit, and inspect task-level LLM routing without storing API keys."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Dict

import yaml

from _common import SKILL_ROOT
from llm_runtime import LLMRuntime


TASKS = ["search_planning", "candidate_screening", "evidence_extraction", "evidence_coverage_audit", "evidence_verification", "claim_consolidation", "evidence_reconciliation", "observation_extraction", "concept_normalization", "global_concept_normalization"]


def load_registry() -> Dict[str, Any]:
    return yaml.safe_load((SKILL_ROOT / "assets" / "provider-registry.yaml").read_text(encoding="utf-8"))


def save(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")


def make_config(provider: str, model: str) -> Dict[str, Any]:
    route = {"provider": provider, "model": model}
    return {
        "config_version": "1.0",
        "registry_path": "provider-registry.yaml",
        "default_route": dict(route),
        "tasks": {task: dict(route) for task in TASKS},
        "privacy": {"public_sources_remote_allowed": True, "clinical_corpus_remote_policy": "deidentified_only"},
        "logging": {"log_path": "llm-calls.jsonl", "store_prompt_text": False, "store_response_text": False},
        "generation": {"temperature": 0, "max_tokens": 8192, "timeout_seconds": 180, "max_retries": 3},
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list")
    init = sub.add_parser("init")
    init.add_argument("--output", type=Path, required=True)
    init.add_argument("--provider", required=True)
    init.add_argument("--model", required=True)
    set_task = sub.add_parser("set-task")
    set_task.add_argument("config", type=Path)
    set_task.add_argument("--task", choices=TASKS, required=True)
    set_task.add_argument("--provider", required=True)
    set_task.add_argument("--model", required=True)
    check = sub.add_parser("check")
    check.add_argument("config", type=Path)
    check.add_argument("--task", choices=TASKS)
    args = parser.parse_args()

    registry = load_registry()
    providers = registry["providers"]
    if args.command == "list":
        print(json.dumps({name: {"base_url": item["base_url"], "models": item["models"], "api_key_env": item["api_key_env"], "remote": item["remote"]} for name, item in providers.items()}, ensure_ascii=False, indent=2))
        return 0
    if args.command == "init":
        if args.provider not in providers:
            raise SystemExit(f"unknown provider: {args.provider}")
        save(args.output, make_config(args.provider, args.model))
        print(f"PASS: wrote {args.output}; export {providers[args.provider]['api_key_env']} before remote calls")
        return 0
    if args.command == "set-task":
        if args.provider not in providers:
            raise SystemExit(f"unknown provider: {args.provider}")
        data = yaml.safe_load(args.config.read_text(encoding="utf-8"))
        data.setdefault("tasks", {})[args.task] = {"provider": args.provider, "model": args.model}
        save(args.config, data)
        print(f"PASS: {args.task} -> {args.provider}/{args.model}")
        return 0
    runtime = LLMRuntime(args.config)
    tasks = [args.task] if args.task else TASKS
    print(json.dumps([runtime.check_key(task) for task in tasks], ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
