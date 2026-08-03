#!/usr/bin/env python3
"""Create a reproducible, tool-independent evidence search matrix."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any, Dict, List

from _common import load_data, write_json
from validate_request import validate_request


def compact_terms(scenario: Dict[str, Any]) -> str:
    values: List[str] = [scenario["modality"], *scenario["anatomy"], scenario["clinical_intent"]]
    for key in ("tracer", "protocol", "disease_context", "examination_phase"):
        if scenario.get(key):
            values.append(str(scenario[key]))
    return " ".join(values)


def build_search_plan(request: Dict[str, Any]) -> Dict[str, Any]:
    validation = validate_request(request)
    if not validation["valid"]:
        raise ValueError("Request validation failed: " + "; ".join(validation["errors"]))

    scenario = request["scenario"]
    terms = compact_terms(scenario)
    disease = scenario.get("disease_context", "")
    intent = scenario["clinical_intent"]
    modality = scenario["modality"]
    overlays = request["localization"]["overlays"]

    buckets: List[Dict[str, Any]] = [
        {
            "bucket": "report_wide_requirements",
            "authority_tiers": ["A", "B"],
            "queries": [
                "diagnostic imaging report components communication practice parameter professional society",
                "structured radiology reporting official standard report content",
            ],
            "expected_role": "Common report sections, limitations, comparison, impression, and communication",
        },
        {
            "bucket": "modality_or_procedure_standard",
            "authority_tiers": ["B", "C"],
            "queries": [
                f"{terms} procedure guideline reporting professional society current version",
                f"{modality} technical standard reporting required elements",
            ],
            "expected_role": "Preparation, acquisition, materials, measurements, quality, and limitations",
        },
        {
            "bucket": "disease_or_intent_guideline",
            "authority_tiers": ["B", "D"],
            "queries": [
                f"{terms} reporting guideline consensus",
                f"{disease} {intent} imaging guideline report elements".strip(),
            ],
            "expected_role": "Scenario-specific findings and clinical questions",
        },
        {
            "bucket": "reporting_system_or_lexicon",
            "authority_tiers": ["B", "E"],
            "queries": [
                f"{terms} reporting and data system lexicon assessment categories",
                f"{disease} standardized imaging reporting system".strip(),
            ],
            "expected_role": "Standard descriptors, categories, and value sets",
        },
        {
            "bucket": "staging_response_or_management",
            "authority_tiers": ["B", "D"],
            "queries": [
                f"{terms} staging response assessment criteria current",
                f"{disease} imaging management recommendations measurement criteria".strip(),
            ],
            "expected_role": "Measurements, thresholds, staging, response, and conditional recommendations",
        },
        {
            "bucket": "terminology_interoperability",
            "authority_tiers": ["E"],
            "queries": [
                f"{terms} LOINC RadLex SNOMED CT terminology",
                f"{modality} DICOM structured reporting FHIR DiagnosticReport IHE MRRT",
            ],
            "expected_role": "Stable codes, identifiers, units, and exchange representation",
        },
        {
            "bucket": "structured_template_evidence",
            "authority_tiers": ["F"],
            "queries": [
                f"{terms} structured reporting template Delphi multicenter validation",
                f"{terms} radiology report template implementation study",
            ],
            "expected_role": "Gap filling, usability evidence, and research extensions; maximum three per gap",
        },
        {
            "bucket": "ai_template_methods",
            "authority_tiers": ["F"],
            "queries": [
                f"{terms} AI automatic report template induction schema induction free-text corpus",
                f"{terms} LLM structured report template extraction predefined template conditional decoding",
            ],
            "expected_role": "Direct template induction first; adjacent template population or restructuring clearly labeled",
        },
    ]

    if "zh-CN" in overlays:
        buckets.append(
            {
                "bucket": "jurisdictional_sources_cn",
                "authority_tiers": ["A", "B", "C", "D"],
                "queries": [
                    f"中国 {scenario.get('tracer', '')} {modality} {intent} 报告 规范 指南 共识".strip(),
                    f"国家卫生健康委 {modality} 医疗质量控制 报告要素",
                    f"中华医学会 {modality} 指南 结构化报告",
                ],
                "preferred_domains": ["nhc.gov.cn", "cma.org.cn", "chinanm.cma.org.cn"],
                "expected_role": "Chinese regulatory, quality-control, society, and localization requirements",
            }
        )

    for priority, bucket in enumerate(buckets, start=1):
        bucket["priority"] = priority
        bucket["status"] = "pending"
        bucket.setdefault("preferred_domains", [])

    return {
        "plan_version": "1.0",
        "scenario_terms": terms,
        "evidence_cutoff_date": request["policies"].get("evidence_cutoff_date"),
        "selection_policy": {
            "primary_sources_first": True,
            "max_peer_reviewed_papers_per_gap": 3,
            "max_adjacent_ai_template_papers": 3,
            "distinguish_template_induction_from_population": True,
            "require_supersession_check": True,
            "require_license_check": True,
            "stop_after_successive_sources_without_new_core_content": 2,
        },
        "buckets": buckets,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("request", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    try:
        plan = build_search_plan(load_data(args.request))
    except Exception as exc:
        print(f"ERROR: {exc}")
        return 1
    write_json(args.output, plan)
    print(f"PASS: wrote {len(plan['buckets'])} source buckets to {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
