#!/usr/bin/env python3
"""Exercise safety-critical paths with generated synthetic fixtures and no network."""

from __future__ import annotations

import copy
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

from _common import SKILL_ROOT, load_data
from build_search_plan import build_search_plan
from compile_evidence_template import compile_template
from configure_llm import make_config
from expand_search_plan import expand as expand_search_plan
from extract_evidence import audit_chunk_coverage, verify_chunk
from induce_corpus_graph import canonical_signature, conditional_edges, normalize_observations
from interview import answer as answer_interview
from interview import confirm as confirm_interview
from interview import start as start_interview
from llm_runtime import LLMRuntime
import preflight as preflight_module
from prompt_pack import get_prompt
from render_template import render_package
import search_sources as search_sources_module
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
            "coverage_tags": ["field"],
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
            "unresolved_conflicts": 0,
            "validation_status": "draft",
            "clinical_review": {"required": True, "status": "pending"},
            "notes": ["Synthetic software test only."],
        },
    }
    return request, template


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
        require(search_plan["plan_version"] == "1.1", "backend-aware search plan version was not emitted")
        for bucket in search_plan["buckets"]:
            require(len(bucket["queries"]) >= 3, f"{bucket['bucket']} has too few deterministic query families")
            require(set(search_plan["retrieval_policy"]["default_backends"]) <= set(bucket["database_queries"]), f"{bucket['bucket']} lost database-specific queries")
            require(bucket["discovery_targets"]["minimum_unique_candidates_before_gap_or_saturation"] >= 12, f"{bucket['bucket']} has no recall floor")

        duplicate_a = search_candidate(title="Synthetic structured radiology reporting study", published_date="2025", doi="10.1234/SYNTHETIC", pmid="123")
        duplicate_b = search_candidate(title="Synthetic structured radiology reporting study.", published_date="2025-02-01", doi="https://doi.org/10.1234/synthetic")
        duplicate_a["provenance"] = [{"backend": "pubmed", "bucket": "structured_template_evidence", "query": "synthetic"}]
        duplicate_b["provenance"] = [{"backend": "crossref", "bucket": "structured_template_evidence", "query": "synthetic template"}]
        deduplicated = deduplicate_candidates([duplicate_a, duplicate_b])
        require(len(deduplicated) == 1, "cross-database DOI deduplication failed")
        require(deduplicated[0]["discovered_by"] == ["crossref", "pubmed"], "deduplication lost backend provenance")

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
        first_official = json.loads((search_output / "official-web-queries.jsonl").read_text(encoding="utf-8").splitlines()[0])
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
        render_result = render_package(template, rendered_dir)
        expected = {"template.json", "validation-report.json", "report-template.en.md", "report-template.zh-CN.md", "field-dictionary.csv", "evidence-matrix.csv", "doctor-report-template.html"}
        require(expected == {path.name for path in rendered_dir.iterdir()}, "rendered files differ")
        require(render_result["fields"] == len(template["evidence_claims"]), "rendered field count differs")
        doctor_html = (rendered_dir / "doctor-report-template.html").read_text(encoding="utf-8")
        require("evidence-trace" in doctor_html, "doctor HTML lost evidence trace")
        require("language-select" in doctor_html, "doctor HTML lost language selector")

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
            template["evidence_claims"],
            reconciliation_plan,
        )
        require(compilation_report["all_claims_accounted_for"], "compiler lost Claim accounting")
        require(compilation_report["compiled_claims"] == len(template["evidence_claims"]), "compiler lost Claims")
        require(validate_template(compiled_template, output_dir)["valid"], "compiled template was invalid")

        omitted_plan = copy.deepcopy(reconciliation_plan)
        omitted_plan["fields"] = omitted_plan["fields"][:-1]
        try:
            compile_template(request, template["sources"], template["source_artifacts"], template["quality"]["source_bucket_coverage"], template["evidence_claims"], omitted_plan)
        except ValueError as exc:
            require("silently omitted claims" in str(exc), "compiler failed for the wrong omission reason")
        else:
            raise AssertionError("compiler accepted a silently omitted Claim")

        source_index_path = output_dir / "source-index.yaml"
        claims_path = output_dir / "claims.jsonl"
        plan_path = output_dir / "reconciliation-plan.json"
        compiled_output = output_dir / "compiled-template.yaml"
        source_index_path.write_text(yaml.safe_dump({"sources": template["sources"], "source_artifacts": template["source_artifacts"], "source_bucket_coverage": template["quality"]["source_bucket_coverage"]}, allow_unicode=True, sort_keys=False), encoding="utf-8")
        claims_path.write_text("".join(json.dumps(claim, ensure_ascii=False) + "\n" for claim in template["evidence_claims"]), encoding="utf-8")
        plan_path.write_text(json.dumps(reconciliation_plan, ensure_ascii=False, indent=2), encoding="utf-8")
        compiler_run = subprocess.run([
            sys.executable,
            str(SKILL_ROOT / "scripts" / "compile_evidence_template.py"),
            "--request", str(request_path),
            "--source-index", str(source_index_path),
            "--claims", str(claims_path),
            "--plan", str(plan_path),
            "--output", str(compiled_output),
        ], check=False, capture_output=True, text=True)
        require(compiler_run.returncode == 0, "compiler CLI failed: " + compiler_run.stderr)
        require(validate_template(load_data(compiled_output), output_dir)["valid"], "compiler CLI output was invalid")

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
        extraction_prompt = get_prompt("evidence_extraction")
        require(get_prompt("search_planning")["version"] == "search-planning-v2", "old database-aware search prompt loaded")
        require(extraction_prompt["version"] == "evidence-extraction-v3", "old evidence prompt loaded")
        require(get_prompt("evidence_coverage_audit")["version"] == "evidence-coverage-audit-v2", "old coverage prompt loaded")
        require(get_prompt("evidence_reconciliation")["version"] == "evidence-reconciliation-v2", "old reconciliation prompt loaded")
        require("EXAMPLE 2" in extraction_prompt.get("few_shot_examples", ""), "evidence few-shot missing")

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
        _, coverage_ledger = audit_chunk_coverage(runtime, {"chunk_id": "test.chunk.1", "source_id": "test.source", "artifact_id": "test.artifact", "locator": "test page 1", "content_type": "text", "content": "Synthetic field: normal or abnormal."}, [])
        require(coverage_ledger["coverage_complete"], "coverage audit mock failed")

        expanded_plan = expand_search_plan(request, runtime)
        require(len(expanded_plan["buckets"]) == 9 and expanded_plan["llm_expansion"]["mandatory_buckets_preserved"], "LLM expansion deleted a bucket")
        require(expanded_plan["plan_version"] == "2.1", "expanded search plan version was not updated")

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
        "PASS: generated synthetic request/schema/rendering, 9 guarded search buckets, multi-backend discovery/deduplication, interview, "
        "source/condition/cycle/artifact gates, evidence verification and coverage, deterministic compiler "
        "Claim accounting, schema-2-only atomic granularity/type/value/unit/hierarchy gates, "
        "traceable doctor HTML, permission-gated preflight, PHI privacy gate, and "
        "globally normalized merge-group corpus induction"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
