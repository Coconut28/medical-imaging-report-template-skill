#!/usr/bin/env python3
"""Exercise safety-critical paths with generated synthetic fixtures and no network."""

from __future__ import annotations

import copy
import csv
import hashlib
import json
import subprocess
import sys
import tempfile
from argparse import Namespace
from pathlib import Path
from typing import Optional
from unittest import mock

import yaml

from _common import SKILL_ROOT, load_data, write_json
from audit_source_pack import audit as audit_source_pack
from build_search_plan import build_search_plan
from compile_evidence_template import (
    compile_template, expand_tree_plan, tree_run_fingerprint, validate_tree_plan,
)
from consolidate_claims import build_outputs as build_claim_groups
from consolidate_claims import default_mapping as default_claim_mapping
from consolidate_claims import make_representatives as make_claim_representatives
from configure_llm import make_config
from expand_search_plan import expand as expand_search_plan
from extract_evidence import audit_chunk_coverage, verify_chunk
from finalize_extraction import build_completion as build_extraction_completion
from finalize_extraction import expected_run_fingerprint as extraction_run_fingerprint
from finalize_extraction import validate_completion_file as validate_extraction_completion_file
from finalize_search import build_completion, read_screening, sha256 as file_sha256, validate_completion_file
from induce_corpus_graph import canonical_signature, conditional_edges, normalize_observations
from interview import answer as answer_interview
from interview import confirm as confirm_interview
from interview import start as start_interview
from llm_runtime import LLMRuntime
import preflight as preflight_module
from prompt_pack import get_prompt
from render_template import render_package
import search_sources as search_sources_module
import screen_candidates as screen_candidates_module
from search_sources import candidate as search_candidate
from search_sources import deduplicate_candidates
from validate_request import validate_request
from validate_template import validate_template


def require(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def localized(english: str, chinese: str) -> dict:
    return {"en": english, "zh-CN": chinese}


def make_request() -> dict:
    return {
        "schema_version": "1.1",
        "scenario": {
            "modality": "PET_CT",
            "anatomy": ["whole_body"],
            "clinical_intent": "oncologic_staging",
            "tracer": "18F-FDG",
            "protocol": "standard_whole_body",
            "disease_context": "synthetic_test_condition",
            "patient_population": {"age_group": "adult", "sex": "all"},
        },
        "template_architecture": {
            "strategy": "single_base_with_conditional_modules",
            "ui_presentation": "dynamic_progressive_disclosure",
            "profiles": ["staging"],
        },
        "corpus": {
            "availability": "none",
            "intended_use": "none",
            "privacy_status": "unknown",
        },
        "llm": {"mode": "agent_default"},
        "interview": {"state_file": "synthetic-interview.yaml", "confirmed": True},
        "localization": {
            "baseline": "international",
            "overlays": ["zh-CN"],
            "output_languages": ["en", "zh-CN"],
        },
        "output": {
            "structured_formats": ["yaml", "json"],
            "human_formats": ["markdown", "csv"],
        },
        "policies": {
            "include_research_extensions": True,
            "management_recommendations": "sourced_only",
            "assumption_mode": "strict",
        },
    }


def make_field(
    field_id: str,
    label: str,
    data_type: str,
    *,
    usage_class: str = "clinical_core",
    requiredness: str = "recommended",
    condition: Optional[str] = None,
    components: Optional[list] = None,
    value_set: Optional[list] = None,
    measurement: Optional[dict] = None,
) -> dict:
    claim_id = "claim." + field_id
    support = "research" if usage_class == "research_extension" else "recommended"
    item = {
        "id": field_id,
        "labels": localized(label, f"测试{label}"),
        "definition": localized(f"Synthetic definition for {label}.", f"{label}的合成测试定义。"),
        "data_type": data_type,
        "usage_class": usage_class,
        "requiredness": requiredness,
        "cardinality": "0..1",
        "allowed_states": ["present", "absent", "indeterminate", "not_assessed", "not_applicable", "unknown", "measured", "reported"],
        "source_refs": [{"source_id": "synthetic.standard", "support": support, "locator": "synthetic unit"}],
        "evidence_claim_refs": [claim_id],
        "localization_status": "unverified",
        "rendering": {"style": "table" if data_type in {"object", "array"} else "line"},
    }
    if condition:
        item["condition"] = condition
        item["activation_rules"] = [{
            "when": condition,
            "effect": "include",
            "rationale": "Synthetic conditional test rule.",
            "source_refs": [{"source_id": "synthetic.standard", "support": "workflow", "locator": "synthetic condition"}],
        }]
    if components:
        item["components"] = components
    if value_set:
        item["value_set"] = value_set
    if measurement:
        item["measurement"] = measurement
    if usage_class == "research_extension":
        item["research_context"] = {"task": "synthetic self-test", "maturity": "exploratory"}
    return item


def flatten_fields(fields: list) -> list:
    result = []
    for field in fields:
        result.append(field)
        result.extend(flatten_fields(field.get("components", [])))
    return result


def field_by_id(template: dict, field_id: str) -> dict:
    for section in template["sections"]:
        for field in flatten_fields(section["fields"]):
            if field["id"] == field_id:
                return field
    raise KeyError(field_id)


def make_fixture(base_dir: Path) -> tuple[dict, dict]:
    request = make_request()
    source_card = base_dir / "synthetic-source-card.md"
    source_card.write_text(
        "# Synthetic self-test source\n\nGenerated facts for offline software validation only.\n",
        encoding="utf-8",
    )
    artifact_hash = hashlib.sha256(source_card.read_bytes()).hexdigest()
    status_values = [
        {"code": "normal", "display": localized("Normal", "正常")},
        {"code": "abnormal", "display": localized("Abnormal", "异常")},
        {"code": "indeterminate", "display": localized("Indeterminate", "不确定")},
    ]
    value = make_field(
        "anatomy.brain.biometry.value",
        "Measurement value",
        "quantity",
        measurement={"quantity_kind": "length", "canonical_unit": "mm", "percentile_supported": True},
    )
    value["unit"] = "mm"
    percentile = make_field(
        "anatomy.brain.biometry.percentile",
        "Measurement percentile",
        "decimal",
        requiredness="conditional",
        condition="anatomy.brain.biometry.value is recorded",
    )
    percentile["unit"] = "%"
    status = make_field("anatomy.brain.assessment.status", "Assessment status", "choice", value_set=status_values)
    details = make_field(
        "anatomy.brain.assessment.abnormal_details",
        "Abnormal details",
        "text",
        requiredness="conditional",
        condition="anatomy.brain.assessment.status == abnormal",
    )
    brain = make_field(
        "anatomy.brain",
        "Brain",
        "object",
        components=[
            make_field("anatomy.brain.biometry", "Biometry", "object", components=[value, percentile]),
            make_field("anatomy.brain.assessment", "Assessment", "object", components=[status, details]),
        ],
    )
    sections = [
        {
            "id": "procedure",
            "order": 1,
            "labels": localized("Procedure", "检查信息"),
            "fields": [make_field("procedure.indication", "Indication", "text")],
        },
        {
            "id": "anatomy",
            "order": 2,
            "labels": localized("Anatomy", "解剖结构"),
            "fields": [brain],
        },
        {
            "id": "impression",
            "order": 3,
            "labels": localized("Impression", "诊断意见"),
            "fields": [make_field("impression.summary", "Summary", "text")],
        },
        {
            "id": "technique",
            "order": 4,
            "labels": localized("Technique", "检查技术"),
            "fields": [make_field("technique.quality", "Technical quality", "choice", value_set=status_values)],
        },
        {
            "id": "comparison",
            "order": 5,
            "labels": localized("Comparison", "对比检查"),
            "fields": [make_field("comparison.availability", "Comparison availability", "choice", value_set=status_values)],
        },
        {
            "id": "research",
            "order": 6,
            "labels": localized("Research", "研究字段"),
            "fields": [make_field("research.experimental_marker", "Experimental marker", "text", usage_class="research_extension", requiredness="optional")],
        },
    ]
    fields = [field for section in sections for field in flatten_fields(section["fields"])]
    claims = []
    for field in fields:
        research = field["usage_class"] == "research_extension"
        conditional = field.get("requiredness") == "conditional"
        field_parts = field["id"].split(".")
        claims.append({
            "claim_id": field["evidence_claim_refs"][0],
            "source_id": "synthetic.standard",
            "artifact_id": "synthetic.standard.card",
            "locator": "synthetic unit",
            "claim_type": "research_candidate" if research else "conditional_rule" if conditional else "field_requirement",
            "scenario_scope": {},
            "target_ids": [field["id"]],
            "requirement_level": field["requiredness"] if field["requiredness"] in {"required", "recommended", "conditional", "optional"} else "descriptive",
            "extraction_mode": "inferred" if research else "explicit",
            "paraphrase": f"Synthetic requirement for {field['id']}.",
            "confidence": 1.0,
            "review_status": "model_checked",
            "candidate_path": field_parts[:-1],
            "candidate_field": field_parts[-1],
            "data_type": field["data_type"],
            "cardinality": field["cardinality"],
            "laterality": field.get("laterality", "none"),
            "unit": field.get("unit", ""),
            "allowed_values": [item["code"] for item in field.get("value_set", [])],
            "measurement_method": field.get("measurement", {}).get("method", ""),
            "reference_standard": "",
            "threshold": "",
            "activation_condition": field.get("condition", ""),
            "dependencies": [],
            "exclusions": [],
            "coverage_tags": [
                "field",
                *(["narrative"] if field_parts[-1] in {"indication", "summary"} else []),
            ],
        })
    template = {
        "schema_version": "2.0",
        "template_metadata": {
            "template_id": "synthetic-self-test-template",
            "title": localized("Synthetic imaging report template", "合成影像报告模板"),
            "version": "0.1.0",
            "status": "draft",
            "purpose": "research_only",
            "created_at": "2026-01-01",
            "disclaimer": localized("Synthetic test fixture; not for clinical use.", "合成测试夹具，不得用于临床。"),
            "license": "Synthetic fixture generated by the project.",
        },
        "scenario": request["scenario"],
        "languages": request["localization"]["output_languages"],
        "sections": sections,
        "sources": [{
            "source_id": "synthetic.standard",
            "title": "Synthetic self-test standard",
            "organization": "Synthetic Test Society",
            "source_type": "society_guideline",
            "authority_tier": "B",
            "jurisdiction": "synthetic",
            "publication_date": "2026-01-01",
            "version": "1.0",
            "url": "https://example.org/synthetic-standard",
            "access_date": "2026-01-01",
            "status": "current",
            "license_status": "permitted",
            "language": "en",
            "notes": "Generated software-test metadata; not a real clinical authority.",
        }],
        "source_artifacts": [{
            "artifact_id": "synthetic.standard.card",
            "source_id": "synthetic.standard",
            "artifact_type": "derived_markdown",
            "local_path": source_card.name,
            "retrieval_status": "derived",
            "captured_at": "2026-01-01",
            "sha256": artifact_hash,
            "license_note": "Project-generated synthetic content.",
        }],
        "evidence_claims": claims,
        "conflicts": [],
        "quality": {
            "source_bucket_coverage": {"synthetic_self_test": "covered"},
            "search_completion": {
                "status": "not_applicable",
                "reason": "Synthetic canonical-schema fixture before evidence compilation.",
            },
            "unresolved_conflicts": 0,
            "validation_status": "draft",
            "clinical_review": {"required": True, "status": "pending"},
            "notes": ["Synthetic software test only."],
        },
    }
    return request, template


def make_search_gate_fixture(base_dir: Path, search_plan: dict, template: dict) -> tuple[Path, dict, list, list]:
    search_dir = base_dir / "completed-search"
    search_dir.mkdir(parents=True, exist_ok=True)
    source = template["sources"][0]
    row = search_candidate(
        title=source["title"],
        published_date=source["publication_date"],
        url=source["url"],
        backend_id="pubmed:synthetic-standard",
    )
    row["provenance"] = [{
        "backend": "pubmed",
        "bucket": "modality_or_procedure_standard",
        "query": "synthetic standard",
        "query_family": 1,
        "rank": 1,
    }]
    candidates = deduplicate_candidates([row])
    candidate_id = candidates[0]["candidate_id"]

    plan_path = search_dir / "search-plan.json"
    summary_path = search_dir / "search-summary.json"
    candidates_path = search_dir / "candidates.deduplicated.jsonl"
    screening_path = search_dir / "screening-ledger.csv"
    official_path = search_dir / "official-web-queries.jsonl"
    source_index_path = search_dir / "source-index.yaml"
    citation_path = search_dir / "citation-chasing-ledger.jsonl"
    completion_path = search_dir / "search-completion.json"
    write_json(plan_path, search_plan)
    official_rows = [
        {
            "bucket": bucket["bucket"],
            "query": f"site:example.org synthetic standard {bucket['bucket']}",
            "status": "completed_no_results",
        }
        for bucket in search_plan["buckets"]
        if bucket.get("status") != "not_applicable"
    ]
    write_json(summary_path, {
        "all_bucket_discovery_targets_met": True,
        "unique_candidates": 1,
        "unique_candidates_before_academic_cap": 1,
        "performance": {
            "selected_backends": ["pubmed", "europe_pmc", "crossref"],
            "results_per_query": 25,
            "max_pages_per_query": 1,
            "max_queries_per_bucket": 4,
        },
        "academic_candidate_cap": {
            "policy": search_plan["retrieval_policy"]["academic_candidate_limits"],
            "academic_candidates_before_cap": 1,
            "academic_candidates_after_cap": 1,
            "candidates_preserved_outside_academic_cap": 0,
            "total_candidates_after_cap": 1,
            "dropped_by_academic_cap": 0,
            "per_bucket": {
                bucket["bucket"]: {
                    "before_cap": 1 if bucket["bucket"] == "modality_or_procedure_standard" else 0,
                    "after_cap": 1 if bucket["bucket"] == "modality_or_procedure_standard" else 0,
                    "limit": 80 if bucket["bucket"] in {"structured_template_evidence", "ai_template_methods"} else 60,
                    "query_family_reserves": 1 if bucket["bucket"] == "modality_or_procedure_standard" else 0,
                }
                for bucket in search_plan["buckets"]
                if bucket.get("status") != "not_applicable"
            },
        },
        "official_web_queries_pending": 0,
        "official_web_queries_completed": len(official_rows),
        "buckets": {
            bucket["bucket"]: {"discovery_target_met": True}
            for bucket in search_plan["buckets"]
            if bucket.get("status") != "not_applicable"
        },
    })
    candidates_path.write_text(json.dumps(candidates[0], ensure_ascii=False) + "\n", encoding="utf-8")
    columns = [
        "candidate_id", "title", "year", "doi", "pmid", "pmcid", "url", "matched_buckets", "discovered_by",
        "screening_channel", "screening_run_fingerprint", "source_type_screen", "authority_tier_screen",
        "current_status_screen", "decision", "reason_code", "screening_confidence", "exclusion_reason", "reviewer_notes",
    ]
    with screening_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns)
        writer.writeheader()
        writer.writerow({
            "candidate_id": candidate_id,
            "title": source["title"],
            "year": "2026",
            "url": source["url"],
            "matched_buckets": "modality_or_procedure_standard",
            "discovered_by": "pubmed",
            "screening_channel": "scholarly",
            "screening_run_fingerprint": "a" * 64,
            "source_type_screen": source["source_type"],
            "authority_tier_screen": source["authority_tier"],
            "current_status_screen": source["status"],
            "decision": "include",
            "reason_code": "directly_relevant",
            "screening_confidence": "1.0",
            "exclusion_reason": "",
            "reviewer_notes": "Synthetic retained seed.",
        })
    official_path.write_text(
        "".join(json.dumps(item) + "\n" for item in official_rows),
        encoding="utf-8",
    )
    selections = [{
        "source_id": source["source_id"],
        "candidate_id": candidate_id,
        "selection_reason": "Synthetic current tier-B standard retained after screening.",
    }]
    source_index_path.write_text(yaml.safe_dump({
        "sources": template["sources"],
        "source_artifacts": template["source_artifacts"],
        "source_selections": selections,
        "source_bucket_coverage": template["quality"]["source_bucket_coverage"],
    }, allow_unicode=True, sort_keys=False), encoding="utf-8")
    citation_path.write_text(json.dumps({
        "seed_candidate_id": candidate_id,
        "backward_status": "completed",
        "forward_status": "completed",
        "backward_method": "synthetic_reference_index",
        "forward_method": "synthetic_citation_index",
        "backward_query": "references for synthetic standard",
        "forward_query": "citing works for synthetic standard",
        "backward_returned_count": 0,
        "forward_returned_count": 0,
        "backward_candidate_ids": [],
        "forward_candidate_ids": [],
        "completed_at": "2026-01-01T00:00:00+00:00",
        "notes": "Synthetic citation-chain completion.",
    }) + "\n", encoding="utf-8")
    completion = build_completion(
        search_plan_path=plan_path,
        search_summary_path=summary_path,
        candidates_path=candidates_path,
        screening_path=screening_path,
        official_queries_path=official_path,
        source_index_path=source_index_path,
        citation_ledger_path=citation_path,
        output_path=completion_path,
    )
    write_json(completion_path, completion)
    return completion_path, completion, candidates, selections


def make_extraction_gate_fixture(
    base_dir: Path, request_path: Path, claims: list
) -> tuple[Path, dict, list]:
    chunk_id = "synthetic.standard.text.0001"
    compiler_claims = []
    for claim in claims:
        row = copy.deepcopy(claim)
        row["chunk_id"] = chunk_id
        compiler_claims.append(row)
    chunks_path = base_dir / "synthetic-extraction.chunks.jsonl"
    claims_path = base_dir / "synthetic-extraction.claims.jsonl"
    coverage_path = base_dir / "synthetic-extraction.coverage.jsonl"
    performance_path = base_dir / "synthetic-extraction.performance.json"
    completion_path = base_dir / "synthetic-extraction.extraction-completion.json"
    chunks_path.write_text(json.dumps({
        "chunk_id": chunk_id,
        "source_id": "synthetic.standard",
        "artifact_id": "synthetic.standard.card",
        "locator": "synthetic unit",
        "content_type": "text",
        "content": "Synthetic source content for deterministic extraction-gate validation.",
    }) + "\n", encoding="utf-8")
    claims_path.write_text(
        "".join(json.dumps(claim, ensure_ascii=False) + "\n" for claim in compiler_claims),
        encoding="utf-8",
    )
    coverage_path.write_text(json.dumps({
        "chunk_id": chunk_id,
        "locator": "synthetic unit",
        "coverage_units": [{
            "unit_id": f"synthetic_unit_{index}",
            "supporting_excerpt": "Synthetic source content",
            "semantic_role": "field",
            "covered_by": [claim["claim_id"]],
            "decision": "covered",
            "reason": "Synthetic deterministic coverage.",
        } for index, claim in enumerate(compiler_claims, start=1)],
        "coverage_complete": True,
        "unresolved_ambiguities": [],
        "claims_before": len(compiler_claims),
        "claims_after": len(compiler_claims),
    }) + "\n", encoding="utf-8")
    extraction_identity = {"provider": "synthetic", "model": "deterministic"}
    write_json(performance_path, {
        "performance_version": "1.0",
        "coverage_audit": True,
        "verification": True,
        "extraction_run_fingerprint": extraction_run_fingerprint(
            load_data(request_path), extraction_identity, coverage_audit=True, verification=True
        ),
        "model_identity": extraction_identity,
        "execution_mode": "provider",
    })
    completion = build_extraction_completion(
        chunks_path=chunks_path,
        request_path=request_path,
        claims_path=claims_path,
        coverage_path=coverage_path,
        performance_path=performance_path,
        output_path=completion_path,
    )
    write_json(completion_path, completion)
    summary = {
        "status": "complete",
        "completion_sha256s": [file_sha256(completion_path)],
        "completion_files": 1,
        "sources": 1,
        "sources_with_claims": 1,
        "claims": len(compiler_claims),
        "reviewed_claims": len(compiler_claims),
    }
    return completion_path, summary, compiler_claims


def raw_claim(local_claim_id: str, candidate_field: str) -> dict:
    return {
        "local_claim_id": local_claim_id,
        "claim_type": "field_requirement",
        "candidate_path": ["brain"],
        "candidate_field": candidate_field,
        "definition": candidate_field,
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
        "paraphrase": f"Record {candidate_field}.",
        "supporting_excerpt": candidate_field,
        "extraction_mode": "explicit",
        "confidence": 0.9,
        "coverage_tags": ["field"],
    }


def plan_fields(section_id: str, fields: list, parent_id: Optional[str] = None) -> list:
    rows = []
    for field in fields:
        row = {
            key: copy.deepcopy(value)
            for key, value in field.items()
            if key not in {"source_refs", "evidence_claim_refs", "activation_rules", "components"}
        }
        row["section_id"] = section_id
        row["claim_ids"] = list(field.get("evidence_claim_refs", []))
        if parent_id:
            row["parent_id"] = parent_id
        rows.append(row)
        rows.extend(plan_fields(section_id, field.get("components", []), field["id"]))
    return rows


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="imaging-template-self-test-") as directory:
        output_dir = Path(directory)
        request, template = make_fixture(output_dir)
        request_path = output_dir / "request.yaml"
        request_path.write_text(yaml.safe_dump(request, allow_unicode=True, sort_keys=False), encoding="utf-8")

        require(validate_request(request)["valid"], "valid synthetic request was rejected")
        template_result = validate_template(template, output_dir)
        require(template_result["valid"], "valid synthetic template was rejected: " + str(template_result["errors"]))
        require(template_result["metrics"]["max_field_depth"] >= 2, "recursive synthetic fixture was flattened")
        require(template_result["metrics"]["evidence_claims"] == len(template["evidence_claims"]), "synthetic fixture lost atomic claims")
        search_plan = build_search_plan(request)
        require(len(search_plan["buckets"]) == 9, "unexpected search bucket count")
        require(search_plan["buckets"][0]["bucket"] == "structured_template_evidence", "existing structured templates are not searched first")
        require(search_plan["plan_version"] == "1.2", "capped backend-aware search plan version was not emitted")
        require(search_plan["retrieval_policy"]["default_results_per_query"] == 25, "per-query academic result limit changed")
        require(search_plan["retrieval_policy"]["default_max_pages_per_query"] == 1, "academic search exceeded one default result page")
        require(search_plan["retrieval_policy"]["default_max_queries_per_bucket"] == 4, "academic search exceeded four query families per bucket")
        require(search_plan["retrieval_policy"]["academic_candidate_limits"] == {
            "ordinary_bucket": 60,
            "template_method_bucket": 80,
            "global_unique": 600,
            "reserve_per_query_family": 5,
        }, "academic candidate limits changed")
        for bucket in search_plan["buckets"]:
            require(len(bucket["queries"]) >= 3, f"{bucket['bucket']} has too few deterministic query families")
            require(set(search_plan["retrieval_policy"]["default_backends"]) <= set(bucket["database_queries"]), f"{bucket['bucket']} lost database-specific queries")
            require(bucket["discovery_targets"]["minimum_unique_candidates_before_gap_or_saturation"] >= 12, f"{bucket['bucket']} has no recall floor")
        official_matrix = search_sources_module.official_web_queries(search_plan, 4)
        for bucket in search_plan["buckets"]:
            bucket_rows = [row for row in official_matrix if row["bucket"] == bucket["bucket"]]
            require(
                set(bucket.get("preferred_domains", [])) <= {row.get("domain") for row in bucket_rows},
                f"{bucket['bucket']} official matrix omitted a preferred domain",
            )
            require(
                set(range(1, min(4, len(bucket["queries"])) + 1)) <= {row.get("query_family") for row in bucket_rows},
                f"{bucket['bucket']} official matrix omitted a query family",
            )
        completion_path, search_completion, search_candidates, source_selections = make_search_gate_fixture(output_dir, search_plan, template)
        extraction_completion_path, extraction_completion_summary, compiler_claims = make_extraction_gate_fixture(
            output_dir, request_path, template["evidence_claims"]
        )
        require(
            validate_extraction_completion_file(extraction_completion_path)["valid"],
            "valid extraction-completion fixture was rejected",
        )
        completion_validation = validate_completion_file(completion_path)
        require(completion_validation["valid"], "valid search-completion fixture was rejected: " + str(completion_validation["errors"]))
        require(search_completion["status"] == "complete", "search-completion fixture did not close every gate")
        completion_artifacts = completion_validation["artifact_paths"]
        cli_completion_path = completion_path.with_name("cli-search-completion.json")
        finalizer_run = subprocess.run([
            sys.executable,
            str(SKILL_ROOT / "scripts" / "finalize_search.py"),
            "--search-plan", str(completion_artifacts["search_plan"]),
            "--search-summary", str(completion_artifacts["search_summary"]),
            "--candidates", str(completion_artifacts["candidates"]),
            "--screening-ledger", str(completion_artifacts["screening_ledger"]),
            "--official-queries", str(completion_artifacts["official_queries"]),
            "--source-index", str(completion_artifacts["source_index"]),
            "--citation-ledger", str(completion_artifacts["citation_ledger"]),
            "--output", str(cli_completion_path),
        ], check=False, capture_output=True, text=True)
        require(finalizer_run.returncode == 0, "search finalizer CLI failed: " + finalizer_run.stderr)
        require(validate_completion_file(cli_completion_path)["valid"], "search finalizer CLI wrote an invalid completion artifact")
        forged_completion = copy.deepcopy(search_completion)
        forged_completion["metrics"]["screened_candidates"] += 1
        forged_completion_path = completion_path.with_name("forged-search-completion.json")
        write_json(forged_completion_path, forged_completion)
        require(
            not validate_completion_file(forged_completion_path)["valid"],
            "hand-authored complete metrics bypassed deterministic search-gate recomputation",
        )
        pending_screening_path = output_dir / "pending-screening.csv"
        with completion_artifacts["screening_ledger"].open(encoding="utf-8", newline="") as handle:
            screening_rows = list(csv.DictReader(handle))
        screening_rows[0]["decision"] = "pending"
        with pending_screening_path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(screening_rows[0]))
            writer.writeheader()
            writer.writerows(screening_rows)
        pending_completion = build_completion(
            search_plan_path=completion_artifacts["search_plan"],
            search_summary_path=completion_artifacts["search_summary"],
            candidates_path=completion_artifacts["candidates"],
            screening_path=pending_screening_path,
            official_queries_path=completion_artifacts["official_queries"],
            source_index_path=completion_artifacts["source_index"],
            citation_ledger_path=completion_artifacts["citation_ledger"],
            output_path=output_dir / "pending-search-completion.json",
        )
        require(pending_completion["status"] == "incomplete", "pending screening decisions closed the search gate")
        require(not pending_completion["gates"]["all_candidates_screened"], "pending screening was not exposed by gate metrics")
        excessive_summary = load_data(completion_artifacts["search_summary"])
        excessive_summary["performance"]["results_per_query"] = 26
        excessive_summary_path = output_dir / "excessive-search-summary.json"
        write_json(excessive_summary_path, excessive_summary)
        excessive_completion = build_completion(
            search_plan_path=completion_artifacts["search_plan"],
            search_summary_path=excessive_summary_path,
            candidates_path=completion_artifacts["candidates"],
            screening_path=completion_artifacts["screening_ledger"],
            official_queries_path=completion_artifacts["official_queries"],
            source_index_path=completion_artifacts["source_index"],
            citation_ledger_path=completion_artifacts["citation_ledger"],
            output_path=output_dir / "excessive-search-completion.json",
        )
        require(excessive_completion["status"] == "incomplete", "search execution above the plan cap closed the search gate")
        empty_citation_path = output_dir / "empty-citation-ledger.jsonl"
        empty_citation_path.write_text("", encoding="utf-8")
        missing_citation_completion = build_completion(
            search_plan_path=completion_artifacts["search_plan"],
            search_summary_path=completion_artifacts["search_summary"],
            candidates_path=completion_artifacts["candidates"],
            screening_path=completion_artifacts["screening_ledger"],
            official_queries_path=completion_artifacts["official_queries"],
            source_index_path=completion_artifacts["source_index"],
            citation_ledger_path=empty_citation_path,
            output_path=output_dir / "missing-citation-search-completion.json",
        )
        require(missing_citation_completion["status"] == "incomplete", "missing citation chasing closed the search gate")
        require(not missing_citation_completion["gates"]["citation_chasing_complete"], "missing citation chasing was not exposed by gate metrics")

        nonretained = search_candidate(
            title="Synthetic relevant but non-retained template study",
            published_date="2025",
            doi="10.1234/nonretained-template",
        )
        nonretained["provenance"] = [{
            "backend": "pubmed", "bucket": "structured_template_evidence",
            "query": "synthetic retained seed test", "query_family": 1, "rank": 2,
        }]
        nonretained = deduplicate_candidates([nonretained])[0]
        candidates_with_nonretained = search_candidates + [nonretained]
        candidates_with_nonretained_path = output_dir / "candidates-with-nonretained.jsonl"
        search_sources_module.write_jsonl(candidates_with_nonretained_path, candidates_with_nonretained)
        screening_with_nonretained_path = output_dir / "screening-with-nonretained.csv"
        with completion_artifacts["screening_ledger"].open(encoding="utf-8", newline="") as handle:
            retained_screening_rows = list(csv.DictReader(handle))
        nonretained_screening = dict(retained_screening_rows[0])
        nonretained_screening.update({
            "candidate_id": nonretained["candidate_id"],
            "title": nonretained["title"],
            "doi": nonretained["doi"],
            "matched_buckets": "structured_template_evidence",
            "source_type_screen": "peer_reviewed_study",
            "authority_tier_screen": "F",
            "current_status_screen": "unknown",
            "decision": "include",
            "reason_code": "directly_relevant",
            "reviewer_notes": "Relevant at screening but not retained after full-text review.",
        })
        with screening_with_nonretained_path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(retained_screening_rows[0]))
            writer.writeheader()
            writer.writerows(retained_screening_rows + [nonretained_screening])
        nonretained_summary = load_data(completion_artifacts["search_summary"])
        nonretained_summary["unique_candidates"] = 2
        nonretained_summary["unique_candidates_before_academic_cap"] = 2
        nonretained_summary["academic_candidate_cap"]["academic_candidates_before_cap"] = 2
        nonretained_summary["academic_candidate_cap"]["academic_candidates_after_cap"] = 2
        nonretained_summary["academic_candidate_cap"]["total_candidates_after_cap"] = 2
        nonretained_summary["academic_candidate_cap"]["per_bucket"]["structured_template_evidence"].update({"before_cap": 1, "after_cap": 1})
        nonretained_summary_path = output_dir / "summary-with-nonretained.json"
        write_json(nonretained_summary_path, nonretained_summary)
        retained_seed_completion = build_completion(
            search_plan_path=completion_artifacts["search_plan"],
            search_summary_path=nonretained_summary_path,
            candidates_path=candidates_with_nonretained_path,
            screening_path=screening_with_nonretained_path,
            official_queries_path=completion_artifacts["official_queries"],
            source_index_path=completion_artifacts["source_index"],
            citation_ledger_path=completion_artifacts["citation_ledger"],
            output_path=output_dir / "retained-seed-search-completion.json",
        )
        require(retained_seed_completion["status"] == "complete", "a non-retained screening include incorrectly required citation chasing")
        require(nonretained["candidate_id"] not in retained_seed_completion["required_citation_seed_ids"], "screening include still created a citation seed")

        duplicate_a = search_candidate(title="Synthetic structured radiology reporting study", published_date="2025", doi="10.1234/SYNTHETIC", pmid="123")
        duplicate_b = search_candidate(title="Synthetic structured radiology reporting study.", published_date="2025-02-01", doi="https://doi.org/10.1234/synthetic")
        duplicate_a["provenance"] = [{"backend": "pubmed", "bucket": "structured_template_evidence", "query": "synthetic"}]
        duplicate_b["provenance"] = [{"backend": "crossref", "bucket": "structured_template_evidence", "query": "synthetic template"}]
        deduplicated = deduplicate_candidates([duplicate_a, duplicate_b])
        require(len(deduplicated) == 1, "cross-database DOI deduplication failed")
        require(deduplicated[0]["discovered_by"] == ["crossref", "pubmed"], "deduplication lost backend provenance")

        capped_rows = []
        for bucket, count in (("modality_or_procedure_standard", 75), ("structured_template_evidence", 95)):
            for index in range(1, count + 1):
                row = search_candidate(
                    title=f"{'Template' if bucket == 'structured_template_evidence' else 'Modality'} item {index}",
                    published_date="2025",
                    doi=f"10.1234/{bucket}.{index}",
                    backend_id=f"pubmed:{bucket}:{index}",
                )
                row["provenance"] = [{
                    "backend": "pubmed", "bucket": bucket,
                    "query": f"synthetic {bucket}", "query_family": (index % 4) + 1,
                    "rank": index,
                }]
                capped_rows.append(row)
        official_candidate = search_candidate(
            title="Synthetic official web standard", published_date="2026",
            url="https://example.org/official", backend_id="official:1",
        )
        official_candidate["provenance"] = [{
            "backend": "official_web", "bucket": "modality_or_procedure_standard",
            "query": "site:example.org synthetic", "query_family": 1, "rank": 1,
        }]
        capped_rows.append(official_candidate)
        deduplicated_cap_input = deduplicate_candidates(capped_rows)
        capped, cap_report = search_sources_module.cap_academic_candidates(deduplicated_cap_input, search_plan)
        require(cap_report["per_bucket"]["modality_or_procedure_standard"]["after_cap"] == 60, "ordinary bucket academic cap failed")
        require(cap_report["per_bucket"]["structured_template_evidence"]["after_cap"] == 80, "template bucket academic cap failed")
        require(cap_report["academic_candidates_after_cap"] <= 600, "global academic cap failed")
        require(any(row["title"] == "Synthetic official web standard" for row in capped), "web candidate was incorrectly consumed by academic cap")
        require(any(row["screening_channel"] == "web" for row in capped), "web screening channel was not retained after unified deduplication")

        class SyntheticPubMedClient:
            def get_text(self, *args, **kwargs):
                return """<PubmedArticleSet><PubmedArticle><MedlineCitation><PMID>12345</PMID><Article><Abstract><AbstractText Label=\"OBJECTIVE\">Build a structured report template.</AbstractText><AbstractText Label=\"RESULTS\">The template contains atomic fields.</AbstractText></Abstract></Article></MedlineCitation></PubmedArticle></PubmedArticleSet>"""

        pubmed_abstract_map = search_sources_module.pubmed_abstracts(
            SyntheticPubMedClient(), ["12345"], {}, 0.0,
        )
        require("structured report template" in pubmed_abstract_map["12345"], "PubMed EFetch abstract enrichment failed")

        class FailingAbstractPubMedClient:
            def get_json(self, url, *args, **kwargs):
                if "esearch.fcgi" in url:
                    return {"esearchresult": {"idlist": ["12345"], "count": "1"}}
                return {"result": {"12345": {
                    "title": "Relevant structured imaging report",
                    "authors": [], "articleids": [], "pubtype": ["Journal Article"],
                    "pubdate": "2026",
                }}}

            def get_text(self, *args, **kwargs):
                raise RuntimeError("synthetic EFetch outage")

        title_only_rows, _, _ = search_sources_module.pubmed_page(
            FailingAbstractPubMedClient(), "structured imaging report", 0, 25, "",
        )
        require(len(title_only_rows) == 1, "EFetch-only failure dropped a PubMed title candidate")
        require(title_only_rows[0]["abstract_enrichment_status"] == "failed", "EFetch failure was not audited")

        def fake_query_backend(client, backend, query, page_size, max_pages, email):
            item = search_candidate(
                title="Synthetic multi-backend candidate",
                published_date="2025",
                doi="10.1234/multi-backend",
                backend_id=f"{backend}:synthetic",
            )
            return [item], [{
                "backend": backend, "query": query, "page": 1, "requested": page_size,
                "returned": 1, "total_available": 1, "status": "success", "error": None,
                "started_at": "2026-01-01T00:00:00+00:00", "completed_at": "2026-01-01T00:00:01+00:00",
            }]

        search_output = output_dir / "search-execution"
        with mock.patch.object(search_sources_module, "query_backend", side_effect=fake_query_backend):
            search_summary = search_sources_module.execute(
                search_plan,
                search_output,
                backends=["pubmed", "europe_pmc", "crossref"],
                page_size=5,
                max_pages=1,
                max_queries_per_bucket=1,
                email="",
                selected_buckets=["structured_template_evidence"],
            )
        require(search_summary["raw_candidates"] == 3, "multi-backend executor did not call every default backend")
        require(search_summary["unique_candidates"] == 1, "multi-backend executor did not merge duplicate discoveries")
        require((search_output / "query-log.jsonl").exists(), "search executor did not write query audit log")
        require((search_output / "screening-ledger.csv").exists(), "search executor did not write screening ledger")
        require((search_output / "official-web-queries.jsonl").exists(), "search executor did not preserve official-site search work")
        initial_official_rows = [json.loads(line) for line in (search_output / "official-web-queries.jsonl").read_text(encoding="utf-8").splitlines()]
        require(
            len(initial_official_rows) == len(next(bucket for bucket in search_plan["buckets"] if bucket["bucket"] == "structured_template_evidence")["preferred_domains"]),
            "official search matrix regressed to a domains x queries Cartesian product",
        )
        first_official = initial_official_rows[0]
        with (search_output / "screening-ledger.csv").open(encoding="utf-8", newline="") as handle:
            preserved_rows = list(csv.DictReader(handle))
        preserved_rows[0].update({
            "source_type_screen": "peer_reviewed_study", "authority_tier_screen": "F",
            "current_status_screen": "unknown", "decision": "include",
            "reviewer_notes": "preserve this completed decision",
        })
        with (search_output / "screening-ledger.csv").open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(preserved_rows[0]))
            writer.writeheader()
            writer.writerows(preserved_rows)
        with mock.patch.object(search_sources_module, "query_backend", side_effect=AssertionError("cache miss")):
            cached_summary = search_sources_module.execute(
                search_plan,
                search_output,
                backends=["pubmed", "europe_pmc", "crossref"],
                page_size=5,
                max_pages=1,
                max_queries_per_bucket=1,
                email="",
                selected_buckets=["structured_template_evidence"],
            )
        require(cached_summary["performance"]["cache_hits"] == 3, "search query cache did not resume all backend jobs")
        with (search_output / "screening-ledger.csv").open(encoding="utf-8", newline="") as handle:
            preserved_after_rerun = list(csv.DictReader(handle))
        require(preserved_after_rerun[0]["decision"] == "include", "search rerun erased a completed screening decision")
        changed_candidates = [json.loads(line) for line in (search_output / "candidates.deduplicated.jsonl").read_text(encoding="utf-8").splitlines()]
        changed_candidates[0]["abstract"] = "Newly available abstract requiring a fresh screening decision."
        search_sources_module.write_screening_ledger(search_output / "screening-ledger.csv", changed_candidates)
        with (search_output / "screening-ledger.csv").open(encoding="utf-8", newline="") as handle:
            changed_screening_rows = list(csv.DictReader(handle))
        require(changed_screening_rows[0]["decision"] == "pending", "changed candidate metadata reused a stale screening decision")
        official_log = output_dir / "official-query-log.jsonl"
        official_log.write_text(json.dumps({
            "bucket": first_official["bucket"], "query": first_official["query"],
            "status": "completed", "returned_count": 0,
        }) + "\n", encoding="utf-8")
        official_output = output_dir / "official-query-audit"
        search_sources_module.execute(
            search_plan,
            official_output,
            backends=[], page_size=5, max_pages=1, max_queries_per_bucket=1, email="",
            selected_buckets=[first_official["bucket"]], official_query_logs=[official_log],
        )
        official_rows = [json.loads(line) for line in (official_output / "official-web-queries.jsonl").read_text(encoding="utf-8").splitlines()]
        require(official_rows[0]["status"] == "completed_no_results", "zero-result official query could not be audited without a fake candidate")

        missing_tracer = copy.deepcopy(request)
        del missing_tracer["scenario"]["tracer"]
        require(not validate_request(missing_tracer)["valid"], "PET request without tracer passed")

        missing_evidence = copy.deepcopy(template)
        field_by_id(missing_evidence, "procedure.indication")["source_refs"] = []
        require(not validate_template(missing_evidence)["valid"], "unsourced clinical core passed")

        missing_condition = copy.deepcopy(template)
        del field_by_id(missing_condition, "anatomy.brain.assessment.abnormal_details")["condition"]
        require(not validate_template(missing_condition)["valid"], "conditional field without condition passed")

        missing_research_context = copy.deepcopy(template)
        del field_by_id(missing_research_context, "research.experimental_marker")["research_context"]
        require(not validate_template(missing_research_context)["valid"], "research extension without context passed")

        silent_default = copy.deepcopy(template)
        field_by_id(silent_default, "anatomy.brain.assessment.status")["default"] = "normal"
        require(not validate_template(silent_default)["valid"], "silent normal default passed")

        superseded = copy.deepcopy(template)
        superseded["sources"][0]["status"] = "superseded"
        require(not validate_template(superseded)["valid"], "superseded core evidence passed")

        missing_atomic_claim = copy.deepcopy(template)
        field_by_id(missing_atomic_claim, "procedure.indication")["evidence_claim_refs"] = []
        require(not validate_template(missing_atomic_claim)["valid"], "clinical field without atomic claim passed")

        inferred_core = copy.deepcopy(template)
        inferred_core["evidence_claims"][0]["extraction_mode"] = "inferred"
        require(not validate_template(inferred_core)["valid"], "inferred evidence supported clinical core")

        unreviewed_core = copy.deepcopy(template)
        unreviewed_core["evidence_claims"][0]["review_status"] = "unreviewed"
        require(not validate_template(unreviewed_core, output_dir)["valid"], "unreviewed evidence supported clinical core")

        unknown_condition = copy.deepcopy(template)
        detail = field_by_id(unknown_condition, "anatomy.brain.assessment.abnormal_details")
        detail["condition"] = "anatomy.brain.unknown_field is present"
        detail["activation_rules"][0]["when"] = detail["condition"]
        require(not validate_template(unknown_condition, output_dir)["valid"], "unknown condition dependency passed")

        unknown_activation_source = copy.deepcopy(template)
        field_by_id(unknown_activation_source, "anatomy.brain.assessment.abnormal_details")["activation_rules"][0]["source_refs"][0]["source_id"] = "missing.source"
        require(not validate_template(unknown_activation_source, output_dir)["valid"], "unknown activation source passed")

        cyclic_conditions = copy.deepcopy(template)
        value = field_by_id(cyclic_conditions, "anatomy.brain.biometry.value")
        value["requiredness"] = "conditional"
        value["condition"] = "anatomy.brain.biometry.percentile is recorded"
        value["activation_rules"] = [{"when": value["condition"], "effect": "include", "source_refs": value["source_refs"]}]
        require(not validate_template(cyclic_conditions, output_dir)["valid"], "conditional dependency cycle passed")

        missing_artifact = copy.deepcopy(template)
        missing_artifact["source_artifacts"][0]["local_path"] = "missing-source-card.md"
        require(not validate_template(missing_artifact, output_dir)["valid"], "missing artifact passed validation")

        legacy_template = copy.deepcopy(template)
        legacy_template["schema_version"] = "1.0"
        require(not validate_template(legacy_template, output_dir)["valid"], "legacy schema 1.0 passed the release validator")

        missing_claim_semantics = copy.deepcopy(template)
        del missing_claim_semantics["evidence_claims"][0]["candidate_field"]
        require(not validate_template(missing_claim_semantics, output_dir)["valid"], "claim without atomic semantic identity passed")

        choice_without_values = copy.deepcopy(template)
        del field_by_id(choice_without_values, "anatomy.brain.assessment.status")["value_set"]
        require(not validate_template(choice_without_values, output_dir)["valid"], "choice without value_set passed")

        unsupported_choice_values = copy.deepcopy(template)
        unsupported_status = field_by_id(unsupported_choice_values, "anatomy.brain.assessment.status")
        unsupported_status_claim = next(
            claim for claim in unsupported_choice_values["evidence_claims"]
            if claim["claim_id"] == unsupported_status["evidence_claim_refs"][0]
        )
        unsupported_status_claim["allowed_values"] = []
        require(not validate_template(unsupported_choice_values, output_dir)["valid"], "choice options without atomic allowed_values passed")

        quantity_without_metadata = copy.deepcopy(template)
        del field_by_id(quantity_without_metadata, "anatomy.brain.biometry.value")["measurement"]
        require(not validate_template(quantity_without_metadata, output_dir)["valid"], "quantity without measurement metadata passed")

        unsupported_quantity_unit = copy.deepcopy(template)
        unsupported_value = field_by_id(unsupported_quantity_unit, "anatomy.brain.biometry.value")
        unsupported_value_claim = next(
            claim for claim in unsupported_quantity_unit["evidence_claims"]
            if claim["claim_id"] == unsupported_value["evidence_claim_refs"][0]
        )
        unsupported_value_claim["unit"] = "cm"
        require(not validate_template(unsupported_quantity_unit, output_dir)["valid"], "quantity unit without atomic support passed")

        empty_container = copy.deepcopy(template)
        del field_by_id(empty_container, "anatomy.brain.biometry")["components"]
        require(not validate_template(empty_container, output_dir)["valid"], "object without typed children passed")

        compound_text = copy.deepcopy(template)
        field_by_id(compound_text, "anatomy.brain.assessment.abnormal_details")["definition"] = localized(
            "Record size, morphology, signal, and adjacent-structure relationship.",
            "记录大小、形态、信号及邻近结构关系。",
        )
        require(not validate_template(compound_text, output_dir)["valid"], "compound free-text leaf passed granularity lint")

        compound_claim = copy.deepcopy(template)
        procedure_claim = next(
            claim for claim in compound_claim["evidence_claims"]
            if claim["candidate_field"] == "indication"
        )
        procedure_claim["definition"] = "Record size, morphology, signal, and relationship as one narrative value."
        require(not validate_template(compound_claim, output_dir)["valid"], "compound source content passed as one atomic Claim")

        section_claim_bypass = copy.deepcopy(template)
        for claim in section_claim_bypass["evidence_claims"]:
            claim["claim_type"] = "section_requirement"
            claim["data_type"] = "unknown"
        section_bypass_result = validate_template(section_claim_bypass, output_dir)
        require(not section_bypass_result["valid"], "section-only Claims supported clinical leaves")
        require(section_bypass_result["metrics"]["atomic_leaf_coverage"] == 0.0, "empty atomic-leaf denominator reported full coverage")

        misaligned_hierarchy = copy.deepcopy(template)
        hierarchy_claim = next(
            claim for claim in misaligned_hierarchy["evidence_claims"]
            if claim["candidate_field"] == "value"
        )
        hierarchy_claim["candidate_path"] = ["wrong_system", "wrong_structure"]
        require(not validate_template(misaligned_hierarchy, output_dir)["valid"], "candidate hierarchy was discarded by target field")

        merged_identities = copy.deepcopy(template)
        status_field = field_by_id(merged_identities, "anatomy.brain.assessment.status")
        original_claim = next(
            claim for claim in merged_identities["evidence_claims"]
            if claim["claim_id"] == status_field["evidence_claim_refs"][0]
        )
        second_claim = copy.deepcopy(original_claim)
        second_claim["claim_id"] = "claim.anatomy.brain.assessment.second_status"
        second_claim["candidate_field"] = "second_independent_status"
        merged_identities["evidence_claims"].append(second_claim)
        status_field["evidence_claim_refs"].append(second_claim["claim_id"])
        require(not validate_template(merged_identities, output_dir)["valid"], "multiple atomic identities merged into one leaf")

        multi_claim_field = copy.deepcopy(template)
        summary_field = field_by_id(multi_claim_field, "impression.summary")
        summary_claim = next(
            claim for claim in multi_claim_field["evidence_claims"]
            if claim["claim_id"] == summary_field["evidence_claim_refs"][0]
        )
        corroborating_claim = copy.deepcopy(summary_claim)
        corroborating_claim["claim_id"] = "claim.impression.summary.corroborating"
        multi_claim_field["evidence_claims"].append(corroborating_claim)
        summary_field["evidence_claim_refs"].append(corroborating_claim["claim_id"])
        multi_claim_result = validate_template(multi_claim_field, output_dir)
        require(multi_claim_result["valid"], "one field could not retain multiple compatible Claims")
        require(multi_claim_result["metrics"]["multi_claim_fields"] >= 1, "multi-Claim fields were not exposed in metrics")

        narrative_escape = copy.deepcopy(template)
        narrative_field = field_by_id(narrative_escape, "impression.summary")
        narrative_claim = next(
            claim for claim in narrative_escape["evidence_claims"]
            if claim["claim_id"] == narrative_field["evidence_claim_refs"][0]
        )
        narrative_claim["coverage_tags"] = ["field"]
        require(not validate_template(narrative_escape, output_dir)["valid"], "untagged narrative free text bypassed granularity gates")

        zero_claim_source = copy.deepcopy(template)
        unused_source = copy.deepcopy(zero_claim_source["sources"][0])
        unused_source["source_id"] = "synthetic.unused"
        unused_source["title"] = "Synthetic unused retained source"
        zero_claim_source["sources"].append(unused_source)
        unused_artifact = copy.deepcopy(zero_claim_source["source_artifacts"][0])
        unused_artifact["artifact_id"] = "synthetic.unused.card"
        unused_artifact["source_id"] = "synthetic.unused"
        zero_claim_source["source_artifacts"].append(unused_artifact)
        zero_claim_result = validate_template(zero_claim_source, output_dir)
        require(
            not zero_claim_result["valid"]
            and any("zero evidence claims" in message for message in zero_claim_result["errors"]),
            "retained source with zero Claims passed validation",
        )

        parent_only_atomic_claim = copy.deepcopy(template)
        brain_field = field_by_id(parent_only_atomic_claim, "anatomy.brain")
        value_claim = next(
            claim for claim in parent_only_atomic_claim["evidence_claims"]
            if claim["candidate_field"] == "value"
        )
        orphaned_claim = copy.deepcopy(value_claim)
        orphaned_claim["claim_id"] = "claim.anatomy.brain.parent_only_measurement"
        orphaned_claim["target_ids"] = [brain_field["id"]]
        parent_only_atomic_claim["evidence_claims"].append(orphaned_claim)
        brain_field["evidence_claim_refs"].append(orphaned_claim["claim_id"])
        require(not validate_template(parent_only_atomic_claim, output_dir)["valid"], "atomic claim resolved only to a grouping parent")

        equal_support_fields = [
            {"candidate_id": "a", "section": "findings", "anatomy_path": ["brain"], "report_ids": ["r1", "r2", "r3"], "report_count": 3},
            {"candidate_id": "b", "section": "findings", "anatomy_path": ["brain"], "report_ids": ["r1", "r2", "r3"], "report_count": 3},
        ]
        condition_args = Namespace(min_joint_reports=2, min_conditional_confidence=0.8, min_conditional_lift=0.9)
        require(not conditional_edges(equal_support_fields, ["r1", "r2", "r3", "r4"], condition_args), "equal-support fields produced arbitrary conditions")

        rendered_dir = output_dir / "rendered"
        render_result = render_package(template, rendered_dir, search_completion=completion_path)
        expected = {"template.json", "validation-report.json", "report-template.en.md", "report-template.zh-CN.md", "field-dictionary.csv", "evidence-matrix.csv", "doctor-report-template.html", "search-results.html"}
        require(expected == {path.name for path in rendered_dir.iterdir()}, "rendered files differ")
        require(render_result["fields"] == len(template["evidence_claims"]), "rendered field count differs")
        doctor_html = (rendered_dir / "doctor-report-template.html").read_text(encoding="utf-8")
        require("evidence-trace" in doctor_html, "doctor HTML lost evidence trace")
        require("language-select" in doctor_html, "doctor HTML lost language selector")
        require("field-detail-trigger" in doctor_html and "field-information" in doctor_html, "doctor HTML fields are not clickable information/source controls")
        require("@page{size:A4" in doctor_html and "Songti SC" in doctor_html, "doctor HTML lost print-first report styling")
        search_html = (rendered_dir / "search-results.html").read_text(encoding="utf-8")
        require("Evidence search results" in search_html and "result-query" in search_html, "search results HTML lost summary or filtering")
        require(search_candidates[0]["candidate_id"] in search_html, "search results HTML omitted a candidate")

        reconciliation_plan = {
            "plan_version": "1.0",
            "template_metadata": {
                "template_id": "compiled-synthetic-fixture",
                "title": template["template_metadata"]["title"],
                "version": "0.1.0",
                "license": template["template_metadata"]["license"],
            },
            "sections": [{key: copy.deepcopy(value) for key, value in section.items() if key != "fields"} for section in template["sections"]],
            "fields": [row for section in template["sections"] for row in plan_fields(section["id"], section["fields"])],
            "conflicts": [],
            "dropped_claims": [],
        }
        compiled_template, compilation_report = compile_template(
            request,
            template["sources"],
            template["source_artifacts"],
            template["quality"]["source_bucket_coverage"],
            compiler_claims,
            reconciliation_plan,
            source_selections=source_selections,
            search_completion=search_completion,
            search_candidates=search_candidates,
            search_screening=read_screening(completion_artifacts["screening_ledger"]),
            search_completion_sha256=file_sha256(completion_path),
            extraction_completion=extraction_completion_summary,
        )
        require(compilation_report["all_claims_accounted_for"], "compiler lost Claim accounting")
        require(compilation_report["compiled_claims"] == len(template["evidence_claims"]), "compiler lost Claims")
        require(validate_template(compiled_template, output_dir)["valid"], "compiled template was invalid")
        require(
            validate_template(
                compiled_template, output_dir, release=True,
                search_completion_path=completion_path,
                extraction_completion_paths=[extraction_completion_path],
            )["valid"],
            "compiled template failed release search gate",
        )
        require(
            not validate_template(template, output_dir, release=True)["valid"],
            "fixture without complete search evidence passed release gate",
        )
        escalated_sources = copy.deepcopy(template["sources"])
        escalated_sources[0]["authority_tier"] = "A"
        try:
            compile_template(
                request,
                escalated_sources,
                template["source_artifacts"],
                template["quality"]["source_bucket_coverage"],
                compiler_claims,
                reconciliation_plan,
                source_selections=source_selections,
                search_completion=search_completion,
                search_candidates=search_candidates,
                search_screening=read_screening(completion_artifacts["screening_ledger"]),
                search_completion_sha256=file_sha256(completion_path),
                extraction_completion=extraction_completion_summary,
            )
        except ValueError as exc:
            require("hashed screening classification" in str(exc), "source authority escalation failed for the wrong reason")
        else:
            raise AssertionError("source authority tier was escalated after hashed screening")

        omitted_plan = copy.deepcopy(reconciliation_plan)
        omitted_plan["fields"] = omitted_plan["fields"][:-1]
        try:
            compile_template(
                request,
                template["sources"],
                template["source_artifacts"],
                template["quality"]["source_bucket_coverage"],
                compiler_claims,
                omitted_plan,
                source_selections=source_selections,
                search_completion=search_completion,
                search_candidates=search_candidates,
                search_screening=read_screening(completion_artifacts["screening_ledger"]),
                search_completion_sha256=file_sha256(completion_path),
                extraction_completion=extraction_completion_summary,
            )
        except ValueError as exc:
            require("silently omitted claims" in str(exc), "compiler failed for the wrong omission reason")
        else:
            raise AssertionError("compiler accepted a silently omitted Claim")

        dropped_atomic_plan = copy.deepcopy(reconciliation_plan)
        dropped_field = dropped_atomic_plan["fields"].pop()
        dropped_atomic_plan["dropped_claims"] = [
            {"claim_id": claim_id, "reason": "Synthetic attempt to suppress report content."}
            for claim_id in dropped_field["claim_ids"]
        ]
        try:
            compile_template(
                request,
                template["sources"],
                template["source_artifacts"],
                template["quality"]["source_bucket_coverage"],
                compiler_claims,
                dropped_atomic_plan,
                source_selections=source_selections,
                search_completion=search_completion,
                search_candidates=search_candidates,
                search_screening=read_screening(completion_artifacts["screening_ledger"]),
                search_completion_sha256=file_sha256(completion_path),
                extraction_completion=extraction_completion_summary,
            )
        except ValueError as exc:
            require("atomic report-content claims cannot be dropped" in str(exc), "atomic drop failed for the wrong reason")
        else:
            raise AssertionError("compiler allowed an atomic report-content Claim to be dropped")

        source_index_path = output_dir / "source-index.yaml"
        claims_path = validate_extraction_completion_file(extraction_completion_path)["artifact_paths"]["claims"]
        plan_path = output_dir / "reconciliation-plan.json"
        compiled_output = output_dir / "compiled-template.yaml"
        source_index_path.write_text(yaml.safe_dump({"sources": template["sources"], "source_artifacts": template["source_artifacts"], "source_selections": source_selections, "source_bucket_coverage": template["quality"]["source_bucket_coverage"]}, allow_unicode=True, sort_keys=False), encoding="utf-8")
        source_pack_audit = audit_source_pack(source_index_path)
        require(source_pack_audit["valid"], "canonical source index failed source-pack audit: " + str(source_pack_audit["errors"]))
        bad_source_index = load_data(source_index_path)
        bad_source_index["source_artifacts"][0]["sha256"] = "0" * 64
        bad_source_index_path = output_dir / "bad-source-index.yaml"
        bad_source_index_path.write_text(yaml.safe_dump(bad_source_index, allow_unicode=True, sort_keys=False), encoding="utf-8")
        bad_source_pack_audit = audit_source_pack(bad_source_index_path)
        require(
            not bad_source_pack_audit["valid"]
            and any("SHA-256 mismatch" in message for message in bad_source_pack_audit["errors"]),
            "canonical source-index audit did not reject an artifact hash mismatch",
        )
        plan_path.write_text(json.dumps(reconciliation_plan, ensure_ascii=False, indent=2), encoding="utf-8")
        compiler_run = subprocess.run([
            sys.executable,
            str(SKILL_ROOT / "scripts" / "compile_evidence_template.py"),
            "--request", str(request_path),
            "--source-index", str(source_index_path),
            "--search-completion", str(completion_path),
            "--claims", str(claims_path),
            "--extraction-completion", str(extraction_completion_path),
            "--plan", str(plan_path),
            "--output", str(compiled_output),
        ], check=False, capture_output=True, text=True)
        require(compiler_run.returncode == 0, "compiler CLI failed: " + compiler_run.stderr)
        require(validate_template(load_data(compiled_output), output_dir)["valid"], "compiler CLI output was invalid")

        incomplete_completion = copy.deepcopy(search_completion)
        incomplete_completion["status"] = "incomplete"
        incomplete_completion["gates"]["citation_chasing_complete"] = False
        incomplete_completion["errors"] = ["synthetic missing citation chasing"]
        incomplete_path = output_dir / "incomplete-search-completion.json"
        write_json(incomplete_path, incomplete_completion)
        blocked_compiler = subprocess.run([
            sys.executable,
            str(SKILL_ROOT / "scripts" / "compile_evidence_template.py"),
            "--request", str(request_path),
            "--source-index", str(source_index_path),
            "--search-completion", str(incomplete_path),
            "--claims", str(claims_path),
            "--extraction-completion", str(extraction_completion_path),
            "--plan", str(plan_path),
            "--output", str(output_dir / "blocked-template.yaml"),
        ], check=False, capture_output=True, text=True)
        require(blocked_compiler.returncode != 0, "compiler accepted incomplete search completion")

        class CrossBatchNormalizationRuntime:
            def call_json(self, task, system_prompt, user_prompt, **kwargs):
                marker = "CANDIDATES_JSON:\n"
                candidates = json.loads(user_prompt.split(marker, 1)[1].split("\n\nOUTPUT_CONTRACT:", 1)[0])
                if task == "concept_normalization":
                    return {"mappings": [{"candidate_id": item["candidate_id"], "canonical_anatomy_path": item["anatomy_path"], "canonical_concept": item["concept"], "canonical_concept_label": item["concept_label"], "canonical_facet": item["facet"], "merge_group": item["candidate_id"], "reason": "batch-local identity"} for item in candidates]}
                require(task == "global_concept_normalization", "unexpected normalization task")
                return {"mappings": [{"candidate_id": item["candidate_id"], "canonical_anatomy_path": ["abdomen", "urinary_system"], "canonical_concept": "renal_pelvis", "canonical_concept_label": "Renal pelvis", "canonical_facet": "ap_diameter", "merge_group": "renal_pelvis_ap_diameter_quantity", "reason": "cross-batch aliases consolidated"} for item in candidates]}

        alias_observations = [
            {"observation_id": "r1.o1", "report_id": "r1", "raw_span": "renal pelvis 8 mm", "section": "findings", "anatomy_path": ["abdomen"], "concept": "renal_pelvis", "concept_label": "Renal pelvis", "facet": "ap_diameter", "value_type": "quantity", "normalized_value": 8, "unit": "mm", "polarity": "present", "uncertainty": "certain", "temporality": "current", "laterality": "left", "trigger_concept": "", "locator": "sentence:1"},
            {"observation_id": "r2.o1", "report_id": "r2", "raw_span": "pelvis renalis 9 mm", "section": "findings", "anatomy_path": ["urinary"], "concept": "pelvis_renalis", "concept_label": "Pelvis renalis", "facet": "anteroposterior_size", "value_type": "quantity", "normalized_value": 9, "unit": "mm", "polarity": "present", "uncertainty": "certain", "temporality": "current", "laterality": "right", "trigger_concept": "", "locator": "sentence:1"},
        ]
        globally_normalized = normalize_observations(CrossBatchNormalizationRuntime(), alias_observations, "clinical_deidentified", batch_size=1)
        require(canonical_signature(globally_normalized[0]) == canonical_signature(globally_normalized[1]), "global merge_group did not control signature")

        interview_state = output_dir / "interview.yaml"
        interview_request_path = output_dir / "interview-request.yaml"
        start_interview(interview_state, "zh-CN", "self-test-interview")
        responses = [
            ("modality", "MRI"), ("anatomy", ["whole_fetus"]),
            ("template_strategy", "single_base_with_conditional_modules"),
            ("age_group", "fetal"), ("sex", "all"), ("protocol", "general_or_multiple"),
            ("localization_overlays", ["zh-CN"]), ("output_languages", ["en", "zh-CN"]),
            ("llm_mode", "agent_default"), ("corpus_availability", "none"),
            ("include_research_extensions", True), ("management_recommendations", "sourced_only"),
        ]
        for question_id, value in responses:
            answer_interview(interview_state, question_id, value)
        confirm_interview(interview_state, interview_request_path)
        interview_request = load_data(interview_request_path)
        require(validate_request(interview_request)["valid"], "interview compiled invalid request")
        require(interview_request["llm"]["mode"] == "agent_default", "interview lost LLM mode")

        mock_config = make_config("mock", "deterministic-test")
        mock_config["logging"]["log_path"] = str(output_dir / "mock-llm-calls.jsonl")
        mock_config_path = output_dir / "llm-config.yaml"
        mock_config_path.write_text(yaml.safe_dump(mock_config, allow_unicode=True, sort_keys=False), encoding="utf-8")
        runtime = LLMRuntime(mock_config_path)

        scalar_claim = copy.deepcopy(next(
            claim for claim in compiler_claims
            if claim.get("data_type") not in {"object", "array", "unknown", "choice", "multichoice", "quantity"}
        ))
        duplicate_claim = copy.deepcopy(scalar_claim)
        duplicate_claim.update({
            "claim_id": scalar_claim["claim_id"] + ".corroborating",
            "source_id": "synthetic.corroborating",
            "artifact_id": "synthetic.corroborating.card",
            "locator": "synthetic corroborating unit",
        })
        duplicate_representatives = make_claim_representatives([scalar_claim, duplicate_claim])
        duplicate_mappings = [default_claim_mapping(row) for row in duplicate_representatives]
        duplicate_groups, duplicate_map, duplicate_conflicts = build_claim_groups(
            [scalar_claim, duplicate_claim], duplicate_representatives, duplicate_mappings,
        )
        require(len(duplicate_groups) == 1, "strictly equivalent cross-source Claims were not consolidated")
        require(duplicate_groups[0]["source_ids"] == ["synthetic.corroborating", "synthetic.standard"], "Claim consolidation lost source union")
        require(len(duplicate_map) == 2 and not duplicate_conflicts, "Claim consolidation lost raw Claim mapping")

        tree_representatives = make_claim_representatives([scalar_claim])
        tree_mappings = [default_claim_mapping(row) for row in tree_representatives]
        tree_groups, _, tree_conflicts = build_claim_groups([scalar_claim], tree_representatives, tree_mappings)
        tree_identity = {"provider": "mock", "model": "tree-v1"}
        tree_fingerprint = tree_run_fingerprint(request, tree_groups, tree_conflicts, tree_identity)
        scalar_group_id = tree_groups[0]["canonical_claim_id"]
        synthetic_tree_plan = {
            "tree_plan_run_fingerprint": tree_fingerprint,
            "tree_version": "1.0",
            "template_title": localized("Synthetic compact tree", "合成紧凑树"),
            "sections": [{"id": "findings", "order": 1, "labels": localized("Findings", "影像所见")}],
            "nodes": [
                {
                    "node_id": "findings.synthetic", "section_id": "findings", "parent_id": None,
                    "node_kind": "object", "labels": localized("Synthetic", "合成"), "claim_group_ids": [],
                },
                {
                    "node_id": "findings.synthetic.atomic_field", "section_id": "findings",
                    "parent_id": "findings.synthetic", "node_kind": "leaf",
                    "labels": localized("Atomic field", "原子字段"), "claim_group_ids": [scalar_group_id],
                },
            ],
            "conflict_placements": [], "unplaced_claim_group_ids": [],
        }
        validate_tree_plan(synthetic_tree_plan, tree_groups, tree_conflicts, request, tree_fingerprint)
        expanded_tree_plan = expand_tree_plan(
            synthetic_tree_plan, tree_groups, tree_conflicts, [scalar_claim], template["sources"], request,
        )
        require(expanded_tree_plan["fields"][0]["claim_ids"] == [], "evidence-free structural node was not preserved")
        require(expanded_tree_plan["fields"][1]["claim_ids"] == [scalar_claim["claim_id"]], "tree expansion lost raw Claim provenance")

        consolidated_groups_path = output_dir / "canonical-claim-groups.jsonl"
        raw_claims_path = validate_extraction_completion_file(extraction_completion_path)["artifact_paths"]["claims"]
        consolidate_run = subprocess.run([
            sys.executable, str(SKILL_ROOT / "scripts" / "consolidate_claims.py"),
            "--claims", str(raw_claims_path), "--request", str(request_path),
            "--llm-config", str(mock_config_path), "--output", str(consolidated_groups_path),
        ], check=False, capture_output=True, text=True)
        require(consolidate_run.returncode == 0, "Claim consolidation CLI failed: " + consolidate_run.stdout + consolidate_run.stderr)
        consolidated_completion_path = output_dir / "canonical-claim-groups.completion.json"
        consolidated_conflicts_path = output_dir / "canonical-claim-groups.conflicts.jsonl"
        require(consolidated_groups_path.exists() and consolidated_completion_path.exists(), "Claim consolidation artifacts were not written")
        tree_task_path = output_dir / "tree-planning-task.json"
        prepare_tree_run = subprocess.run([
            sys.executable, str(SKILL_ROOT / "scripts" / "compile_evidence_template.py"),
            "--request", str(request_path), "--source-index", str(completion_artifacts["source_index"]),
            "--search-completion", str(completion_path), "--claims", str(raw_claims_path),
            "--extraction-completion", str(extraction_completion_path),
            "--claim-groups", str(consolidated_groups_path),
            "--claim-conflicts", str(consolidated_conflicts_path),
            "--claim-consolidation-completion", str(consolidated_completion_path),
            "--prepare-only", str(tree_task_path), "--agent-model-id", "synthetic-tree-agent-v1",
            "--output", str(output_dir / "unused-tree-template.yaml"),
        ], check=False, capture_output=True, text=True)
        require(prepare_tree_run.returncode == 0 and tree_task_path.exists(), "isolated tree-planning task export failed: " + prepare_tree_run.stdout + prepare_tree_run.stderr)
        tree_task = load_data(tree_task_path)
        require(tree_task["isolation"]["fresh_context_required"], "tree-planning task was not isolated")
        require("COMPACT_CANONICAL_CLAIM_GROUPS_JSON" in tree_task["user_prompt"], "tree-planning task did not use compact Claim groups")
        agent_search_task = output_dir / "agent-search-planning-task.json"
        agent_base_plan = output_dir / "agent-search-plan.base.json"
        agent_prepare = subprocess.run([
            sys.executable, str(SKILL_ROOT / "scripts" / "expand_search_plan.py"), str(request_path),
            "--prepare-only", str(agent_search_task), "--output", str(agent_base_plan),
        ], check=False, capture_output=True, text=True)
        require(agent_prepare.returncode == 0 and agent_search_task.exists(), "agent-default search planning task export failed")
        agent_response_path = output_dir / "agent-search-planning-response.json"
        write_json(agent_response_path, {
            "scenario_synonyms": [], "candidate_authorities": [], "bucket_expansions": [],
            "exclusion_terms": [], "unresolved_questions": [],
        })
        agent_plan_path = output_dir / "agent-search-plan.json"
        agent_apply = subprocess.run([
            sys.executable, str(SKILL_ROOT / "scripts" / "expand_search_plan.py"), str(request_path),
            "--expansion-json", str(agent_response_path), "--output", str(agent_plan_path),
        ], check=False, capture_output=True, text=True)
        require(agent_apply.returncode == 0, "agent-default search planning response import failed")
        agent_plan = load_data(agent_plan_path)
        require(agent_plan["plan_version"] == "2.2" and agent_plan["llm_expansion"]["provider"] == "agent_default", "agent-default search expansion lost provenance")
        extraction_prompt = get_prompt("evidence_extraction")
        require(get_prompt("search_planning")["version"] == "search-planning-v2", "old database-aware search prompt loaded")
        require(extraction_prompt["version"] == "evidence-extraction-v4", "old evidence prompt loaded")
        require(get_prompt("evidence_coverage_audit")["version"] == "evidence-coverage-audit-v3", "old coverage prompt loaded")
        require(get_prompt("claim_consolidation")["version"] == "claim-consolidation-v1", "Claim consolidation prompt missing")
        require(get_prompt("evidence_reconciliation")["version"] == "evidence-reconciliation-v4", "compact tree reconciliation prompt missing")
        require("EXAMPLE 2" in extraction_prompt.get("few_shot_examples", ""), "evidence few-shot missing")
        screening_prompt = get_prompt("candidate_screening")
        require(screening_prompt["version"] == "candidate-screening-v2", "single-pass candidate screening prompt missing")
        require("Example output:" in screening_prompt["system"] and "candidate_0123456789abcdef" in screening_prompt["system"], "candidate screening JSON example missing")
        screening_context = screen_candidates_module.screening_context(search_plan)
        screening_identity = {"provider": "mock", "model": "screen-v1"}
        screening_fingerprint = screen_candidates_module.run_fingerprint(screening_prompt, screening_context, screening_identity)
        changed_prompt = copy.deepcopy(screening_prompt)
        changed_prompt["version"] = "candidate-screening-v2-test-change"
        changed_policy_context = copy.deepcopy(screening_context)
        changed_policy_context["academic_candidate_limits"]["global_unique"] = 599
        require(screening_fingerprint != screen_candidates_module.run_fingerprint(changed_prompt, screening_context, screening_identity), "prompt change did not invalidate screening fingerprint")
        require(screening_fingerprint != screen_candidates_module.run_fingerprint(screening_prompt, changed_policy_context, screening_identity), "policy change did not invalidate screening fingerprint")
        require(screening_fingerprint != screen_candidates_module.run_fingerprint(screening_prompt, screening_context, {"provider": "mock", "model": "screen-v2"}), "model change did not invalidate screening fingerprint")
        screening_plan_path = output_dir / "screening-plan.json"
        write_json(screening_plan_path, search_plan)

        channel_candidates = []
        for backend, title, bucket in (
            ("pubmed", "Synthetic scholarly template title", "structured_template_evidence"),
            ("official_web", "Synthetic official web template title", "structured_template_evidence"),
            ("crossref", "Synthetic broader guideline title", "modality_or_procedure_standard"),
        ):
            row = search_candidate(title=title, published_date="2026", url=f"https://example.org/{backend}", backend_id=f"{backend}:channel")
            row["provenance"] = [{
                "backend": backend, "bucket": bucket,
                "query": "synthetic channel separation", "query_family": 1, "rank": 1,
            }]
            channel_candidates.append(row)
        channel_candidates = deduplicate_candidates(channel_candidates)
        search_sources_module.annotate_screening_priority(channel_candidates)
        channel_candidates_path = output_dir / "channel-candidates.jsonl"
        search_sources_module.write_jsonl(channel_candidates_path, channel_candidates)
        channel_ledger_path = output_dir / "channel-screening-ledger.csv"
        search_sources_module.write_screening_ledger(channel_ledger_path, channel_candidates)
        channel_batches_path = output_dir / "channel-screening-batches.jsonl"
        channel_prepare = subprocess.run([
            sys.executable, str(SKILL_ROOT / "scripts" / "screen_candidates.py"),
            "--candidates", str(channel_candidates_path),
            "--search-plan", str(screening_plan_path),
            "--screening-ledger", str(channel_ledger_path),
            "--prepare-only", str(channel_batches_path),
            "--agent-model-id", "synthetic-agent-model", "--batch-size", "32",
        ], check=False, capture_output=True, text=True)
        require(channel_prepare.returncode == 0, "agent-default isolated screening manifests failed")
        channel_batches = [json.loads(line) for line in channel_batches_path.read_text(encoding="utf-8").splitlines()]
        require({batch["screening_channel"] for batch in channel_batches} == {"scholarly", "web"}, "web and scholarly candidates were mixed into one screening channel")
        require(all(len({item["screening_channel"] for item in batch["candidates"]}) == 1 for batch in channel_batches), "a screening batch mixed web and scholarly candidates")
        scholarly_batch = next(batch for batch in channel_batches if batch["screening_channel"] == "scholarly")
        require("structured_template_evidence" in scholarly_batch["candidates"][0]["matched_buckets"], "existing template candidate was not screened before broader literature")
        require(all(batch["isolation"]["fresh_context_required"] and not batch["isolation"]["conversation_history_allowed"] for batch in channel_batches), "agent-default screening manifest did not require isolation")
        manifest_fingerprint = channel_batches[0]["screening_run_fingerprint"]
        imported_response_path = output_dir / "screening-import-response.jsonl"
        search_sources_module.write_jsonl(imported_response_path, [{
            "screening_run_fingerprint": manifest_fingerprint,
            "decisions": [{
                "candidate_id": row["candidate_id"], "decision": "include",
                "reason_code": "plausibly_relevant", "source_type_screen": "peer_reviewed_study",
                "authority_tier_screen": "F", "current_status_screen": "unknown",
                "exclusion_reason": "", "reviewer_notes": "Synthetic isolated response.",
                "confidence": 0.9,
            } for row in channel_candidates],
        }])
        require(
            len(screen_candidates_module.imported_decisions([imported_response_path], manifest_fingerprint)) == 3,
            "current agent-default screening decisions were not importable",
        )
        channel_import = subprocess.run([
            sys.executable, str(SKILL_ROOT / "scripts" / "screen_candidates.py"),
            "--candidates", str(channel_candidates_path),
            "--search-plan", str(screening_plan_path),
            "--screening-ledger", str(channel_ledger_path),
            "--decisions-jsonl", str(imported_response_path),
            "--agent-model-id", "synthetic-agent-model",
        ], check=False, capture_output=True, text=True)
        require(channel_import.returncode == 0, "current isolated decisions failed CLI import")
        stale_import_rejected = False
        try:
            screen_candidates_module.imported_decisions([imported_response_path], "f" * 64)
        except ValueError:
            stale_import_rejected = True
        require(stale_import_rejected, "stale agent-default decisions bypassed the run fingerprint")
        changed_agent_prepare = subprocess.run([
            sys.executable, str(SKILL_ROOT / "scripts" / "screen_candidates.py"),
            "--candidates", str(channel_candidates_path),
            "--search-plan", str(screening_plan_path),
            "--screening-ledger", str(channel_ledger_path),
            "--prepare-only", str(output_dir / "changed-agent-screening-batches.jsonl"),
            "--agent-model-id", "synthetic-agent-model-v2",
        ], check=False, capture_output=True, text=True)
        require(changed_agent_prepare.returncode == 0, "changed agent model failed to prepare replacement screening")
        with channel_ledger_path.open(encoding="utf-8", newline="") as handle:
            invalidated_rows = list(csv.DictReader(handle))
        require(
            all(row["decision"] not in {"include", "exclude"} for row in invalidated_rows),
            "agent model change did not persistently invalidate old decisions before new work",
        )

        import_only_output = output_dir / "import-only-search"
        import_only_run = subprocess.run([
            sys.executable, str(SKILL_ROOT / "scripts" / "search_sources.py"),
            str(screening_plan_path), "--output-dir", str(import_only_output),
            "--import-only", "--buckets", "structured_template_evidence",
        ], check=False, capture_output=True, text=True)
        require(import_only_run.returncode == 0, "search import-only CLI attempted a required backend call")
        import_only_summary = load_data(import_only_output / "search-summary.json")
        require(import_only_summary["performance"]["network_query_jobs"] == 0, "import-only search reported network jobs")
        excessive_search = subprocess.run([
            sys.executable, str(SKILL_ROOT / "scripts" / "search_sources.py"),
            str(screening_plan_path), "--output-dir", str(output_dir / "excessive-search"),
            "--import-only", "--page-size", "26",
        ], check=False, capture_output=True, text=True)
        require(excessive_search.returncode != 0, "current plan allowed an override beyond the academic search cap")
        screening_run = subprocess.run([
            sys.executable, str(SKILL_ROOT / "scripts" / "screen_candidates.py"),
            "--candidates", str(search_output / "candidates.deduplicated.jsonl"),
            "--search-plan", str(screening_plan_path),
            "--screening-ledger", str(search_output / "screening-ledger.csv"),
            "--llm-config", str(mock_config_path), "--rescreen", "--batch-size", "1",
            "--max-workers", "2",
        ], check=False, capture_output=True, text=True)
        require(screening_run.returncode == 0, "batched screening CLI failed: " + screening_run.stdout + screening_run.stderr)
        with (search_output / "screening-ledger.csv").open(encoding="utf-8", newline="") as handle:
            screened_rows = list(csv.DictReader(handle))
        require(all(row["decision"] == "include" for row in screened_rows), "batched screening left a candidate unresolved")
        screening_cached = subprocess.run([
            sys.executable, str(SKILL_ROOT / "scripts" / "screen_candidates.py"),
            "--candidates", str(search_output / "candidates.deduplicated.jsonl"),
            "--search-plan", str(screening_plan_path),
            "--screening-ledger", str(search_output / "screening-ledger.csv"),
            "--llm-config", str(mock_config_path), "--rescreen", "--batch-size", "1",
        ], check=False, capture_output=True, text=True)
        require(screening_cached.returncode == 0, "cached screening rerun failed")
        screening_performance = json.loads((search_output / "screening-performance.json").read_text(encoding="utf-8"))
        require(screening_performance["cache_hits"] == 1, "candidate screening cache did not resume completed work")
        first_screening_fingerprint = screening_performance["screening_run_fingerprint"]
        changed_model_config = copy.deepcopy(mock_config)
        changed_model_config["default_route"]["model"] = "deterministic-test-v2"
        changed_model_config["tasks"]["candidate_screening"]["model"] = "deterministic-test-v2"
        changed_model_config_path = output_dir / "llm-config-screening-model-v2.yaml"
        changed_model_config_path.write_text(
            yaml.safe_dump(changed_model_config, allow_unicode=True, sort_keys=False), encoding="utf-8"
        )
        changed_model_screening = subprocess.run([
            sys.executable, str(SKILL_ROOT / "scripts" / "screen_candidates.py"),
            "--candidates", str(search_output / "candidates.deduplicated.jsonl"),
            "--search-plan", str(screening_plan_path),
            "--screening-ledger", str(search_output / "screening-ledger.csv"),
            "--llm-config", str(changed_model_config_path), "--batch-size", "1",
        ], check=False, capture_output=True, text=True)
        require(changed_model_screening.returncode == 0, "screening model change did not trigger an automatic rerun")
        changed_model_performance = json.loads((search_output / "screening-performance.json").read_text(encoding="utf-8"))
        require(changed_model_performance["automatic_policy_invalidations"] == 1, "screening model change reused a stale terminal decision")
        require(changed_model_performance["screening_run_fingerprint"] != first_screening_fingerprint, "screening model was absent from the run fingerprint")

        extraction_chunks_path = output_dir / "parallel-extraction.chunks.jsonl"
        extraction_chunks_path.write_text("".join(json.dumps({
            "chunk_id": f"parallel.chunk.{index}", "source_id": "parallel.source",
            "artifact_id": "parallel.artifact", "locator": f"page {index}",
            "content_type": "text", "content": f"Synthetic source chunk {index}.",
        }) + "\n" for index in range(1, 3)), encoding="utf-8")
        extraction_output = output_dir / "parallel.claims.jsonl"
        extraction_command = [
            sys.executable, str(SKILL_ROOT / "scripts" / "extract_evidence.py"),
            str(extraction_chunks_path), "--request", str(request_path),
            "--llm-config", str(mock_config_path), "--coverage-audit", "--verify",
            "--max-workers", "2", "--output", str(extraction_output),
        ]
        extraction_first = subprocess.run(extraction_command, check=False, capture_output=True, text=True)
        require(extraction_first.returncode == 0, "parallel evidence extraction failed: " + extraction_first.stdout + extraction_first.stderr)
        extraction_second = subprocess.run(extraction_command, check=False, capture_output=True, text=True)
        require(extraction_second.returncode == 0, "cached evidence extraction failed")
        extraction_performance = json.loads((output_dir / "parallel.claims.performance.json").read_text(encoding="utf-8"))
        require(extraction_performance["cache_hits"] == 2, "evidence extraction cache did not resume every chunk")
        require(
            validate_extraction_completion_file(output_dir / "parallel.claims.extraction-completion.json")["valid"],
            "provider extraction did not create a valid hashed completion artifact",
        )

        agent_extraction_tasks = output_dir / "agent-extraction-tasks.jsonl"
        agent_extraction_output = output_dir / "agent.claims.jsonl"
        agent_prepare_extraction = subprocess.run([
            sys.executable, str(SKILL_ROOT / "scripts" / "extract_evidence.py"),
            str(extraction_chunks_path), "--request", str(request_path),
            "--prepare-only", str(agent_extraction_tasks),
            "--agent-model-id", "synthetic-agent-extractor-v1",
            "--coverage-audit", "--verify", "--output", str(agent_extraction_output),
        ], check=False, capture_output=True, text=True)
        require(agent_prepare_extraction.returncode == 0, "agent-default evidence task export failed")
        extraction_tasks = [json.loads(line) for line in agent_extraction_tasks.read_text(encoding="utf-8").splitlines()]
        require(len(extraction_tasks) == 2, "agent-default extraction did not emit one task per chunk")
        require(all(task["isolation"]["fresh_context_required"] for task in extraction_tasks), "agent extraction tasks were not isolated")
        require(all("response_example" in task for task in extraction_tasks), "agent extraction task lacks JSON output example")
        agent_extraction_responses = output_dir / "agent-extraction-responses.jsonl"
        response_rows = []
        for index, task in enumerate(extraction_tasks, start=1):
            local_id = f"agent_field_{index}"
            response_rows.append({
                "extraction_run_fingerprint": task["extraction_run_fingerprint"],
                "task_fingerprint": task["task_fingerprint"],
                "chunk_id": task["chunk_id"],
                "extraction": {"claims": [raw_claim(local_id, local_id)]},
                "coverage_audit": {
                    "coverage_units": [{"unit_id": f"unit_{index}", "decision": "covered", "covered_by": [local_id]}],
                    "missing_claims": [], "coverage_complete": True, "unresolved_ambiguities": [],
                },
                "verification": {"decisions": [{
                    "local_claim_id": local_id, "decision": "accept",
                    "reason": "Synthetic host-Agent verification.", "revised_claim": {}, "split_claims": [],
                }]},
            })
        agent_extraction_responses.write_text(
            "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in response_rows), encoding="utf-8"
        )
        agent_import_extraction = subprocess.run([
            sys.executable, str(SKILL_ROOT / "scripts" / "extract_evidence.py"),
            str(extraction_chunks_path), "--request", str(request_path),
            "--responses-jsonl", str(agent_extraction_responses),
            "--agent-model-id", "synthetic-agent-extractor-v1",
            "--coverage-audit", "--verify", "--output", str(agent_extraction_output),
        ], check=False, capture_output=True, text=True)
        require(agent_import_extraction.returncode == 0, "agent-default evidence response import failed: " + agent_import_extraction.stdout + agent_import_extraction.stderr)
        require(
            validate_extraction_completion_file(output_dir / "agent.claims.extraction-completion.json")["valid"],
            "agent-default extraction did not create a valid hashed completion artifact",
        )
        stale_agent_import = subprocess.run([
            sys.executable, str(SKILL_ROOT / "scripts" / "extract_evidence.py"),
            str(extraction_chunks_path), "--request", str(request_path),
            "--responses-jsonl", str(agent_extraction_responses),
            "--agent-model-id", "synthetic-agent-extractor-v2",
            "--coverage-audit", "--verify", "--output", str(output_dir / "stale-agent.claims.jsonl"),
        ], check=False, capture_output=True, text=True)
        require(stale_agent_import.returncode != 0, "stale agent extraction responses bypassed the prompt/model fingerprint")

        claim_chunk = {"chunk_id": "test.chunk.1", "source_id": "test.source", "artifact_id": "test.artifact", "locator": "test page 1", "content_type": "text", "content": "Synthetic field one and field two."}
        base_claim = {"claim_id": "test.chunk.1.original", "source_id": "test.source", "artifact_id": "test.artifact", "chunk_id": "test.chunk.1", "locator": "test page 1", **{key: value for key, value in raw_claim("original", "combined_field").items() if key not in {"local_claim_id", "supporting_excerpt"}}, "evidence_excerpt": "combined field", "review_status": "unreviewed"}

        class MissingDecisionRuntime:
            def call_json(self, *args, **kwargs):
                return {"decisions": []}

        require(verify_chunk(MissingDecisionRuntime(), claim_chunk, [copy.deepcopy(base_claim)])[0]["review_status"] == "unreviewed", "missing verifier decision was marked checked")

        class SplitDecisionRuntime:
            def call_json(self, *args, **kwargs):
                return {"decisions": [{"local_claim_id": "original", "decision": "split", "reason": "two fields", "split_claims": [raw_claim("one", "field_one"), raw_claim("two", "field_two")]}]}

        split_claims = verify_chunk(SplitDecisionRuntime(), claim_chunk, [copy.deepcopy(base_claim)])
        require(len(split_claims) == 2 and len({item["claim_id"] for item in split_claims}) == 2, "verifier split failed")

        class ProtectedRevisionRuntime:
            def call_json(self, *args, **kwargs):
                return {"decisions": [{"local_claim_id": "original", "decision": "revise", "reason": "rename", "revised_claim": {"claim_id": "forged.claim", "source_id": "forged.source", "locator": "forged", "candidate_field": "revised_field"}}]}

        revised = verify_chunk(ProtectedRevisionRuntime(), claim_chunk, [copy.deepcopy(base_claim)])[0]
        require(revised["claim_id"] == base_claim["claim_id"] and revised["source_id"] == base_claim["source_id"] and revised["locator"] == base_claim["locator"], "verifier overwrote provenance")
        _, coverage_ledger = audit_chunk_coverage(runtime, {"chunk_id": "test.chunk.1", "source_id": "test.source", "artifact_id": "test.artifact", "locator": "test page 1", "content_type": "text", "content": "Synthetic field: normal or abnormal."}, [copy.deepcopy(base_claim)])
        require(coverage_ledger["coverage_complete"], "coverage audit mock failed")

        expanded_plan = expand_search_plan(request, runtime)
        require(len(expanded_plan["buckets"]) == 9 and expanded_plan["llm_expansion"]["mandatory_buckets_preserved"], "LLM expansion deleted a bucket")
        require(expanded_plan["plan_version"] == "2.2", "expanded search plan version was not updated")

        remote_config = make_config("openai", "gpt-5-mini")
        remote_config_path = output_dir / "remote-llm-config.yaml"
        remote_config_path.write_text(yaml.safe_dump(remote_config, allow_unicode=True, sort_keys=False), encoding="utf-8")
        remote_runtime = LLMRuntime(remote_config_path)
        try:
            remote_runtime._privacy_gate(remote_runtime.route("observation_extraction"), "clinical_phi")
        except PermissionError:
            pass
        else:
            raise AssertionError("clinical PHI passed remote-provider privacy gate")

        corpus_path = output_dir / "synthetic-reports.jsonl"
        corpus_rows = [
            {"report_id": "r1", "text": "Liver: normal. Kidney: normal. Pleural effusion: absent."},
            {"report_id": "r2", "text": "Liver: normal. Kidney: normal. Pleural effusion: absent."},
            {"report_id": "r3", "text": "Liver: heterogeneous. Kidney: normal. Pleural effusion: present."},
            {"report_id": "r4", "text": "Liver: normal. Kidney: hydronephrosis. Pleural effusion: absent."},
            {"report_id": "r5", "text": "Liver: normal. Kidney: normal. Pleural effusion: absent."},
            {"report_id": "r6", "text": "Liver: heterogeneous. Kidney: normal. Pleural effusion: present."},
        ]
        corpus_path.write_text("".join(json.dumps(row) + "\n" for row in corpus_rows), encoding="utf-8")
        corpus_output = output_dir / "corpus-output"
        completed = subprocess.run([
            sys.executable, str(SKILL_ROOT / "scripts" / "induce_corpus_graph.py"), str(corpus_path),
            "--request", str(request_path), "--llm-config", str(mock_config_path),
            "--output-dir", str(corpus_output), "--privacy", "deidentified",
            "--min-reports", "2", "--min-support", "0.2", "--min-mdl-gain", "-10000",
            "--bootstrap-iterations", "20", "--min-stability", "0.5",
        ], check=False, capture_output=True, text=True)
        require(completed.returncode == 0, "corpus graph pipeline failed: " + completed.stderr)
        graph = json.loads((corpus_output / "property-graph.json").read_text(encoding="utf-8"))
        require(graph["algorithm"] == "evidence_anchored_property_graph_v2", "wrong corpus algorithm")
        require(graph["global_normalization"] and graph["merge_group_in_signature"] and graph["not_astar"], "corpus safeguards missing")
        require(graph["observation_count"] == 18, "unexpected observation count")
        require(validate_template(load_data(corpus_output / "template.yaml"))["valid"], "corpus template invalid")

        preflight_report_path = output_dir / "environment-report.json"
        preflight = subprocess.run([sys.executable, str(SKILL_ROOT / "scripts" / "preflight.py"), "--no-require-pdf", "--output", str(preflight_report_path)], check=False, capture_output=True, text=True)
        require(preflight.returncode == 0, "environment preflight failed: " + preflight.stdout + preflight.stderr)
        preflight_report = json.loads(preflight_report_path.read_text(encoding="utf-8"))
        require(preflight_report["ready"] and not preflight_report["installation_performed"], "preflight ready path failed")
        require(preflight_report["authorization_required_before_install"], "preflight lost authorization gate")
        require(all(preflight_report["search_backends"][name]["available"] for name in ("pubmed", "europe_pmc", "crossref")), "default search backends were not reported")

        ready_package = {"import_name": "synthetic", "distribution": "Synthetic", "requirement": ">=1,<2", "installed": True, "import_ok": True, "version": "1.0", "version_compatible": True, "ready": True, "error": None, "warning": None}
        with mock.patch.object(preflight_module, "package_status", return_value=ready_package), mock.patch.object(preflight_module, "executable", return_value=None):
            blocked = preflight_module.assess(require_pdf=True, environment_parent=output_dir)
        require(not blocked["ready"] and any(item["item"] == "pdftotext" for item in blocked["blockers"]), "missing pdftotext did not block")
        require(blocked["install_options"] and not blocked["installation_performed"], "blocked preflight did not preserve authorization")

    print(
        "PASS: generated synthetic request/schema/rendering, 9 guarded search buckets, capped rank-fused multi-backend discovery, PubMed abstract enrichment, interview, "
        "source/condition/cycle/artifact gates, isolated channel-separated single-pass screening with automatic policy invalidation, hashed search completion and citation chasing, "
        "canonical source selection, isolated provider/host evidence extraction with hashed completion, deterministic compiler "
        "cross-source Claim consolidation with source-union/conflict preservation, compact all-group tree planning with deterministic hydration, "
        "Claim/source utilization accounting, no-drop atomic content, multi-Claim fields, schema-2-only atomic granularity/type/value/unit/hierarchy gates, "
        "traceable doctor HTML, permission-gated preflight, PHI privacy gate, and "
        "globally normalized merge-group corpus induction"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
