#!/usr/bin/env python3
"""Task-routed, provider-neutral LLM runtime with privacy gates and audit logs."""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

import requests
import yaml

from _common import SKILL_ROOT, load_schema
from jsonschema import Draft202012Validator


DATA_CLASSES = {"public", "clinical_deidentified", "clinical_phi"}


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _load_yaml(path: Path) -> Dict[str, Any]:
    value = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"expected YAML object: {path}")
    return value


def extract_json(text: str) -> Any:
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    match = re.search(r"```(?:json)?\s*(.*?)\s*```", text, re.DOTALL)
    if match:
        try:
            return json.loads(match.group(1))
        except json.JSONDecodeError:
            pass
    starts = [(text.find("{"), "{", "}"), (text.find("["), "[", "]")]
    starts = [item for item in starts if item[0] >= 0]
    for start, opener, closer in sorted(starts):
        depth, in_string, escaped = 0, False, False
        for index in range(start, len(text)):
            char = text[index]
            if escaped:
                escaped = False
                continue
            if char == "\\":
                escaped = True
                continue
            if char == '"':
                in_string = not in_string
                continue
            if in_string:
                continue
            if char == opener:
                depth += 1
            elif char == closer:
                depth -= 1
                if depth == 0:
                    return json.loads(text[start:index + 1])
    raise ValueError("LLM response does not contain valid JSON")


class LLMRuntime:
    def __init__(self, config_path: Path):
        self.config_path = config_path.resolve()
        self.config = _load_yaml(self.config_path)
        errors = sorted(
            Draft202012Validator(load_schema("llm-config.schema.json")).iter_errors(self.config),
            key=lambda item: list(item.absolute_path),
        )
        if errors:
            raise ValueError("invalid LLM config: " + "; ".join(error.message for error in errors))
        registry_value = Path(self.config["registry_path"])
        candidates = [self.config_path.parent / registry_value, SKILL_ROOT / "assets" / registry_value]
        registry_path = next((path for path in candidates if path.is_file()), None)
        if not registry_path:
            raise FileNotFoundError(f"provider registry not found: {registry_value}")
        self.registry_path = registry_path
        self.registry = _load_yaml(registry_path)
        self._log_lock = threading.Lock()

    def route(self, task: str) -> Dict[str, Any]:
        route = dict(self.config["default_route"])
        route.update(self.config.get("tasks", {}).get(task, {}))
        provider_name = route["provider"]
        provider = self.registry.get("providers", {}).get(provider_name)
        if not provider:
            raise ValueError(f"unknown provider {provider_name}")
        merged = dict(provider)
        merged.update(route)
        merged["provider_name"] = provider_name
        return merged

    def check_key(self, task: str) -> Dict[str, Any]:
        route = self.route(task)
        env_name = route["api_key_env"]
        available = bool(os.getenv(env_name)) or bool(route.get("api_key_optional"))
        return {
            "task": task,
            "provider": route["provider_name"],
            "model": route["model"],
            "base_url": route["base_url"],
            "api_key_env": env_name,
            "api_key_available": available,
            "remote": route["remote"],
        }

    def _privacy_gate(self, route: Dict[str, Any], data_class: str) -> None:
        if data_class not in DATA_CLASSES:
            raise ValueError(f"unknown data_class: {data_class}")
        if not route["remote"]:
            return
        policy = self.config["privacy"]
        if data_class == "public" and not policy["public_sources_remote_allowed"]:
            raise PermissionError("remote LLM use for public sources is disabled")
        corpus_policy = policy["clinical_corpus_remote_policy"]
        if data_class == "clinical_phi" and corpus_policy != "allow":
            raise PermissionError("clinical PHI cannot be sent to this remote provider")
        if data_class == "clinical_deidentified" and corpus_policy == "deny":
            raise PermissionError("remote LLM use for clinical corpus is disabled")

    def _api_key(self, route: Dict[str, Any]) -> str:
        value = os.getenv(route["api_key_env"], "")
        if value:
            return value
        if route.get("api_key_optional"):
            return route.get("api_key_default", "local")
        raise EnvironmentError(
            f"missing {route['api_key_env']}; export it before using {route['provider_name']}"
        )

    def _log(self, record: Dict[str, Any]) -> None:
        log_path = Path(self.config["logging"]["log_path"])
        if not log_path.is_absolute():
            log_path = self.config_path.parent / log_path
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with self._log_lock:
            with log_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")

    def _mock(self, task: str, user_prompt: str) -> Any:
        fixture_dir = os.getenv("MED_TEMPLATE_MOCK_FIXTURES")
        if fixture_dir:
            fixture = Path(fixture_dir) / f"{task}.json"
            if fixture.is_file():
                return json.loads(fixture.read_text(encoding="utf-8"))
        if task == "search_planning":
            return {
                "scenario_synonyms": [],
                "candidate_authorities": [],
                "bucket_expansions": [],
                "exclusion_terms": ["image-only report generation"],
                "unresolved_questions": [],
            }
        if task == "candidate_screening":
            marker = "CANDIDATES_JSON:\n"
            payload = user_prompt.split(marker, 1)[-1]
            payload = payload.split("\n\nOUTPUT_CONTRACT:", 1)[0]
            candidates = json.loads(payload)
            fingerprint = ""
            marker = "SCREENING_RUN_FINGERPRINT:\n"
            if marker in user_prompt:
                fingerprint = user_prompt.split(marker, 1)[1].splitlines()[0].strip()
            return {"screening_run_fingerprint": fingerprint, "decisions": [{
                "candidate_id": item["candidate_id"],
                "decision": "include",
                "reason_code": "plausibly_relevant",
                "source_type_screen": "peer_reviewed_study",
                "authority_tier_screen": "F",
                "current_status_screen": "unknown",
                "exclusion_reason": "",
                "reviewer_notes": "deterministic mock inclusion for workflow testing",
                "confidence": 0.5,
            } for item in candidates]}
        if task == "observation_extraction":
            marker = "REPORT_TEXT:\n"
            report_text = user_prompt.split(marker, 1)[-1]
            report_text = report_text.split("\n\nOUTPUT_CONTRACT:", 1)[0]
            observations = []
            for index, sentence in enumerate(re.split(r"[\n。.!?]+", report_text)):
                sentence = sentence.strip()
                if not sentence:
                    continue
                match = re.match(r"([^:：]{1,40})[:：]\s*(.+)", sentence)
                concept_text = match.group(1).strip() if match else sentence.split()[0]
                value = match.group(2).strip() if match else sentence
                key = re.sub(r"[^a-z0-9]+", "_", concept_text.lower()).strip("_") or f"concept_{index}"
                observations.append({
                    "raw_span": sentence,
                    "section": "findings",
                    "anatomy_path": ["unspecified"],
                    "concept": key,
                    "concept_label": concept_text,
                    "facet": "statement",
                    "value_type": "quantity" if re.search(r"\d", value) else "text",
                    "normalized_value": value,
                    "unit": "",
                    "polarity": "present",
                    "uncertainty": "certain",
                    "temporality": "current",
                    "laterality": "none",
                    "trigger_concept": "",
                    "locator": f"sentence:{index + 1}",
                })
            return {"observations": observations}
        if task in {"concept_normalization", "global_concept_normalization"}:
            marker = "CANDIDATES_JSON:\n"
            payload = user_prompt.split(marker, 1)[-1]
            payload = payload.split("\n\nOUTPUT_CONTRACT:", 1)[0]
            candidates = json.loads(payload)
            return {"mappings": [{
                "candidate_id": item["candidate_id"],
                "canonical_anatomy_path": item["anatomy_path"],
                "canonical_concept": item["concept"],
                "canonical_concept_label": item.get("concept_label", item["concept"]),
                "canonical_facet": item["facet"],
                "merge_group": "__".join([
                    *item.get("anatomy_path", item.get("canonical_anatomy_path", [])),
                    item.get("concept", item.get("canonical_concept", "unspecified")),
                    item.get("facet", item.get("canonical_facet", "statement")),
                    item.get("value_type", "text"),
                ]),
                "reason": "deterministic mock identity mapping",
            } for item in candidates]}
        if task == "evidence_extraction":
            marker = "CHUNK_METADATA_JSON:\n"
            metadata = json.loads(
                user_prompt.split(marker, 1)[1].split("\n\nSOURCE_CHUNK:", 1)[0]
            )
            local_id = re.sub(r"[^a-z0-9]+", "_", metadata["chunk_id"].lower()).strip("_")
            return {"claims": [{
                "local_claim_id": f"{local_id}_statement",
                "claim_type": "field_requirement",
                "candidate_path": ["synthetic", "source_content"],
                "candidate_field": f"{local_id}_statement",
                "definition": "Synthetic reportable source statement.",
                "requirement_level": "recommended",
                "data_type": "text",
                "cardinality": "0..1",
                "laterality": "none",
                "unit": "",
                "allowed_values": [],
                "measurement_method": "",
                "reference_standard": "",
                "threshold": "",
                "activation_condition": "",
                "dependencies": [],
                "scenario_scope": {},
                "exclusions": [],
                "paraphrase": "Record the synthetic source statement.",
                "supporting_excerpt": "Synthetic source chunk",
                "extraction_mode": "explicit",
                "confidence": 1.0,
                "coverage_tags": ["field"],
            }]}
        if task == "evidence_coverage_audit":
            marker = "EXISTING_CLAIMS_JSON:\n"
            claims = json.loads(
                user_prompt.split(marker, 1)[1].split("\n\nMISSING_CLAIM_CONTRACT:", 1)[0]
            )
            return {
                "coverage_units": [{
                    "unit_id": f"mock_unit_{index}",
                    "supporting_excerpt": claim.get("evidence_excerpt", "synthetic source chunk"),
                    "semantic_role": "field",
                    "covered_by": [claim["claim_id"]],
                    "decision": "covered",
                    "reason": "Deterministic mock coverage.",
                } for index, claim in enumerate(claims, start=1)],
                "missing_claims": [], "coverage_complete": True, "unresolved_ambiguities": [],
            }
        if task == "evidence_verification":
            marker = "CANDIDATE_CLAIMS_JSON:\n"
            claims = json.loads(
                user_prompt.split(marker, 1)[1].split("\n\nOUTPUT_CONTRACT:", 1)[0]
            )
            return {"decisions": [{
                "local_claim_id": claim["claim_id"].split(".")[-1],
                "decision": "accept",
                "reason": "Deterministic mock verification.",
                "revised_claim": {},
                "split_claims": [],
            } for claim in claims]}
        if task == "claim_consolidation":
            fingerprint = user_prompt.split("CLAIM_CONSOLIDATION_RUN_FINGERPRINT:\n", 1)[1].splitlines()[0].strip()
            blocks = json.loads(
                user_prompt.split("CLAIM_BLOCKS_JSON:\n", 1)[1].split("\n\nOUTPUT_CONTRACT:", 1)[0]
            )
            mappings = []
            for block in blocks:
                for row in block["representatives"]:
                    field = str(row.get("candidate_field") or "unspecified")
                    mappings.append({
                        "block_id": block["block_id"],
                        "representative_id": row["representative_id"],
                        "canonical_path": row.get("candidate_path") or ["unspecified"],
                        "canonical_field": field,
                        "canonical_definition": row.get("definition") or field,
                        "merge_group": field,
                        "concept_group": field,
                        "relationship": "equivalent",
                        "conflict_dimensions": [],
                        "reason": "Deterministic mock identity consolidation.",
                    })
            return {"claim_consolidation_run_fingerprint": fingerprint, "mappings": mappings}
        if task == "evidence_reconciliation":
            fingerprint = user_prompt.split("TREE_PLAN_RUN_FINGERPRINT:\n", 1)[1].splitlines()[0].strip()
            request = json.loads(user_prompt.split("REQUEST_JSON:\n", 1)[1].split("\n\nCOMPACT_CANONICAL_CLAIM_GROUPS_JSON:", 1)[0])
            groups = json.loads(
                user_prompt.split("COMPACT_CANONICAL_CLAIM_GROUPS_JSON:\n", 1)[1].split("\n\nCLAIM_CONFLICTS_JSON:", 1)[0]
            )
            languages = request.get("localization", {}).get("output_languages", ["en"])
            section_labels = {language: ("影像所见" if language == "zh-CN" else "Findings") for language in languages}
            nodes = []
            for index, group in enumerate(groups, start=1):
                field = re.sub(r"[^a-z0-9_]+", "_", str(group.get("candidate_field") or f"field_{index}").lower()).strip("_")
                node_id = f"findings.synthetic.{field}_{index}"
                nodes.append({
                    "node_id": node_id, "section_id": "findings", "parent_id": None,
                    "node_kind": "leaf", "labels": {language: field.replace("_", " ") for language in languages},
                    "claim_group_ids": [group["canonical_claim_id"]],
                })
            return {
                "tree_plan_run_fingerprint": fingerprint, "tree_version": "1.0",
                "template_title": {language: "Synthetic structured report" for language in languages},
                "sections": [{"id": "findings", "order": 1, "labels": section_labels}],
                "nodes": nodes, "conflict_placements": [], "unplaced_claim_group_ids": [],
            }
        return {}

    def call_json(
        self,
        task: str,
        system_prompt: str,
        user_prompt: str,
        *,
        data_class: str = "public",
    ) -> Any:
        route = self.route(task)
        self._privacy_gate(route, data_class)
        started = time.time()
        generation = self.config["generation"]
        response_text = ""
        status = "error"
        error_text: Optional[str] = None
        try:
            if route["protocol"] == "mock":
                result = self._mock(task, user_prompt)
                response_text = json.dumps(result, ensure_ascii=False)
                status = "ok"
                return result
            api_key = self._api_key(route)
            url = route["base_url"].rstrip("/") + "/" + route["chat_path"].lstrip("/")
            if route["protocol"] == "openai_chat_completions":
                headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
                payload = {
                    "model": route["model"],
                    "messages": [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}],
                    "temperature": generation["temperature"],
                }
                payload[route.get("token_parameter", "max_tokens")] = generation["max_tokens"]
            elif route["protocol"] == "anthropic_messages":
                headers = {"x-api-key": api_key, "anthropic-version": route.get("anthropic_version", "2023-06-01"), "Content-Type": "application/json"}
                payload = {
                    "model": route["model"],
                    "system": system_prompt,
                    "messages": [{"role": "user", "content": user_prompt}],
                    "temperature": generation["temperature"],
                    "max_tokens": generation["max_tokens"],
                }
            else:
                raise ValueError(f"unsupported protocol {route['protocol']}")
            last_error: Optional[Exception] = None
            for attempt in range(1, generation["max_retries"] + 1):
                try:
                    response = requests.post(url, headers=headers, json=payload, timeout=generation["timeout_seconds"])
                    response.raise_for_status()
                    body = response.json()
                    if route["protocol"] == "anthropic_messages":
                        response_text = "".join(block.get("text", "") for block in body.get("content", []) if block.get("type") == "text")
                    else:
                        response_text = body["choices"][0]["message"]["content"]
                    result = extract_json(response_text)
                    status = "ok"
                    return result
                except Exception as exc:
                    last_error = exc
                    if attempt < generation["max_retries"]:
                        time.sleep(min(2 ** (attempt - 1), 8))
            raise RuntimeError(str(last_error))
        except Exception as exc:
            error_text = str(exc)
            raise
        finally:
            record: Dict[str, Any] = {
                "at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
                "task": task,
                "provider": route["provider_name"],
                "model": route["model"],
                "data_class": data_class,
                "prompt_sha256": _hash(system_prompt + "\n" + user_prompt),
                "response_sha256": _hash(response_text) if response_text else None,
                "status": status,
                "error": error_text,
                "elapsed_seconds": round(time.time() - started, 3),
            }
            if self.config["logging"]["store_prompt_text"]:
                record["system_prompt"] = system_prompt
                record["user_prompt"] = user_prompt
            if self.config["logging"]["store_response_text"]:
                record["response_text"] = response_text
            self._log(record)
