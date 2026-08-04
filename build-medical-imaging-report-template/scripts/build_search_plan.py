#!/usr/bin/env python3
"""Create a reproducible, backend-aware evidence search matrix."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any, Dict, List

from _common import load_data, write_json
from validate_request import validate_request


def readable(value: Any) -> str:
    return " ".join(str(value).replace("_", " ").split())


def compact_terms(scenario: Dict[str, Any]) -> str:
    values: List[str] = [scenario["modality"], *scenario["anatomy"], scenario["clinical_intent"]]
    for key in ("tracer", "protocol", "disease_context", "examination_phase"):
        if scenario.get(key):
            values.append(str(scenario[key]))
    result: List[str] = []
    seen = set()
    for value in values:
        cleaned = readable(value)
        key = cleaned.casefold()
        if cleaned and key not in seen:
            seen.add(key)
            result.append(cleaned)
    return " ".join(result)


MODALITY_ALIASES = {
    "ct": ["CT", "computed tomography"],
    "pet ct": ["PET/CT", "positron emission tomography computed tomography"],
    "pet": ["PET", "positron emission tomography"],
    "mri": ["MRI", "magnetic resonance imaging"],
    "mr": ["MRI", "magnetic resonance imaging"],
    "x ray": ["radiography", "X-ray"],
    "xray": ["radiography", "X-ray"],
    "ultrasound": ["ultrasound", "ultrasonography"],
    "spect": ["SPECT", "single photon emission computed tomography"],
}

ROLE_TERMS = {
    "report_wide_requirements": ["radiology report", "communication guideline", "report content"],
    "modality_or_procedure_standard": ["procedure guideline", "practice parameter", "technical standard"],
    "disease_or_intent_guideline": ["imaging guideline", "clinical practice guideline", "consensus"],
    "reporting_system_or_lexicon": ["structured reporting", "reporting system", "report template", "data elements"],
    "staging_response_or_management": ["staging", "response assessment", "management recommendation", "measurement criteria"],
    "terminology_interoperability": ["terminology", "common data elements", "DICOM", "FHIR", "RadLex"],
    "structured_template_evidence": ["structured reporting", "report template", "checklist", "data elements"],
    "ai_template_methods": ["schema induction", "template induction", "field discovery", "report structuring"],
    "jurisdictional_sources_cn": ["结构化报告", "报告模板", "指南", "共识"],
}


def scenario_concepts(scenario: Dict[str, Any]) -> List[List[str]]:
    modality = readable(scenario["modality"]).casefold()
    modality_values = MODALITY_ALIASES.get(modality, [readable(scenario["modality"])])
    anatomy_values = [readable(value) for value in scenario.get("anatomy", []) if readable(value)]
    context = readable(scenario.get("disease_context") or scenario.get("clinical_intent", ""))
    concepts = [modality_values]
    if anatomy_values:
        concepts.append(anatomy_values)
    if context:
        concepts.append([context])
    return concepts[:3]


def boolean_group(values: List[str], field: str = "") -> str:
    suffix = f"[{field}]" if field else ""
    return "(" + " OR ".join(f'"{value}"{suffix}' for value in values) + ")"


def backend_query_sets(scenario: Dict[str, Any], bucket_id: str, portable: List[str]) -> Dict[str, List[str]]:
    concepts = scenario_concepts(scenario)
    roles = ROLE_TERMS.get(bucket_id, ["reporting guideline", "report template"])
    pubmed_concepts = [boolean_group(values, "Title/Abstract") for values in concepts]
    pubmed_roles = boolean_group(roles, "Title/Abstract")
    pubmed = [" AND ".join(pubmed_concepts + [pubmed_roles])]
    if len(pubmed_concepts) >= 2:
        pubmed.append(" AND ".join(pubmed_concepts[:2] + [pubmed_roles]))
    if len(pubmed_concepts) >= 3:
        pubmed.append(" AND ".join(pubmed_concepts[1:] + [pubmed_roles]))

    plain_concepts = [boolean_group(values) for values in concepts]
    plain_roles = boolean_group(roles)
    europe_pmc = [" AND ".join(plain_concepts + [plain_roles])]
    if len(plain_concepts) >= 2:
        europe_pmc.append(" AND ".join(plain_concepts[:2] + [plain_roles]))
    if len(plain_concepts) >= 3:
        europe_pmc.append(" AND ".join(plain_concepts[1:] + [plain_roles]))

    representative = [values[0] for values in concepts]
    crossref = unique_queries([
        " ".join(representative + roles[:2]),
        " ".join(representative[-2:] + roles[1:3]),
        " ".join(representative[:2] + roles[-2:]),
    ] + portable)
    return {
        "pubmed": unique_queries(pubmed + portable),
        "europe_pmc": unique_queries(europe_pmc + portable),
        "crossref": crossref,
        "openalex": crossref,
    }


def unique_queries(values: List[str]) -> List[str]:
    result: List[str] = []
    seen = set()
    for value in values:
        cleaned = " ".join(value.split())
        key = cleaned.casefold()
        if cleaned and key not in seen:
            seen.add(key)
            result.append(cleaned)
    return result


def attach_discovery_guards(bucket: Dict[str, Any], scenario: Dict[str, Any]) -> None:
    """Add a deterministic recall floor without deciding which sources are eligible."""

    scholarly = bucket["bucket"] in {"structured_template_evidence", "ai_template_methods"}
    queries = list(bucket["queries"])
    bucket["search_channels"] = ["official_web", "scholarly_databases"]
    bucket["database_queries"] = backend_query_sets(scenario, bucket["bucket"], queries)
    bucket["discovery_targets"] = {
        "minimum_query_families": min(3, len(queries)),
        "minimum_scholarly_backends_attempted": 3,
        "target_unique_candidates": 50 if scholarly else 30,
        "minimum_unique_candidates_before_gap_or_saturation": 20 if scholarly else 12,
        "maximum_unique_candidates": 80 if scholarly else 60,
    }


def build_search_plan(request: Dict[str, Any]) -> Dict[str, Any]:
    validation = validate_request(request)
    if not validation["valid"]:
        raise ValueError("Request validation failed: " + "; ".join(validation["errors"]))

    scenario = request["scenario"]
    terms = compact_terms(scenario)
    disease = readable(scenario.get("disease_context", ""))
    intent = readable(scenario["clinical_intent"])
    modality = readable(scenario["modality"])
    overlays = request["localization"]["overlays"]

    buckets: List[Dict[str, Any]] = [
        {
            "bucket": "report_wide_requirements",
            "authority_tiers": ["A", "B"],
            "queries": [
                "diagnostic imaging report components communication practice parameter professional society",
                "structured radiology reporting official standard report content",
                "radiology report minimum data elements communication critical findings guideline",
            ],
            "preferred_domains": ["acr.org", "rsna.org", "rcr.ac.uk", "myesr.org"],
            "expected_role": "Common report sections, limitations, comparison, impression, and communication",
        },
        {
            "bucket": "modality_or_procedure_standard",
            "authority_tiers": ["B", "C"],
            "queries": [
                f"{terms} procedure guideline reporting professional society current version",
                f"{modality} technical standard reporting required elements",
                f"{terms} practice parameter protocol quality assurance",
            ],
            "preferred_domains": ["acr.org", "iaea.org", "rsna.org", "myesr.org"],
            "expected_role": "Preparation, acquisition, materials, measurements, quality, and limitations",
        },
        {
            "bucket": "disease_or_intent_guideline",
            "authority_tiers": ["B", "D"],
            "queries": [
                f"{terms} reporting guideline consensus",
                f"{disease} {intent} imaging guideline report elements".strip(),
                f"{terms} clinical practice guideline assessment recommendation",
            ],
            "preferred_domains": ["who.int", "nice.org.uk", "acr.org", "myesr.org"],
            "expected_role": "Scenario-specific findings and clinical questions",
        },
        {
            "bucket": "reporting_system_or_lexicon",
            "authority_tiers": ["B", "E"],
            "queries": [
                f"{terms} reporting and data system lexicon assessment categories",
                f"{disease} standardized imaging reporting system".strip(),
                f"{terms} structured report lexicon data elements template",
            ],
            "preferred_domains": ["acr.org", "rsna.org", "radreport.org"],
            "expected_role": "Standard descriptors, categories, and value sets",
        },
        {
            "bucket": "staging_response_or_management",
            "authority_tiers": ["B", "D"],
            "queries": [
                f"{terms} staging response assessment criteria current",
                f"{disease} imaging management recommendations measurement criteria".strip(),
                f"{terms} follow-up management threshold consensus",
            ],
            "preferred_domains": ["who.int", "nice.org.uk", "acr.org"],
            "expected_role": "Measurements, thresholds, staging, response, and conditional recommendations",
        },
        {
            "bucket": "terminology_interoperability",
            "authority_tiers": ["E"],
            "queries": [
                f"{terms} LOINC RadLex SNOMED CT terminology",
                f"{modality} DICOM structured reporting FHIR DiagnosticReport IHE MRRT",
                f"{terms} common data elements ontology value set",
            ],
            "preferred_domains": ["dicomstandard.org", "hl7.org", "loinc.org", "radlex.org", "ihe.net"],
            "expected_role": "Stable codes, identifiers, units, and exchange representation",
        },
        {
            "bucket": "structured_template_evidence",
            "authority_tiers": ["F"],
            "queries": [
                f"{terms} structured reporting template Delphi multicenter validation",
                f"{terms} radiology report template implementation study",
                f"{terms} consensus reporting template data elements",
                f"{terms} structured reporting checklist validation",
            ],
            "preferred_domains": ["rsna.org", "radreport.org", "acr.org", "myesr.org"],
            "expected_role": "Gap filling, usability evidence, and research extensions; maximum three per gap",
        },
        {
            "bucket": "ai_template_methods",
            "authority_tiers": ["F"],
            "queries": [
                f"{terms} AI automatic report template induction schema induction free-text corpus",
                f"{terms} LLM structured report template extraction predefined template conditional decoding",
                f"{terms} radiology schema induction ontology induction report corpus",
                f"{terms} automatic structured reporting field discovery natural language processing",
            ],
            "preferred_domains": ["pubmed.ncbi.nlm.nih.gov", "pmc.ncbi.nlm.nih.gov", "arxiv.org"],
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

    # Existing structured templates are the most direct evidence for report
    # shape, so search them before broader standards and adjacent methods.
    buckets.sort(key=lambda bucket: bucket["bucket"] != "structured_template_evidence")
    for priority, bucket in enumerate(buckets, start=1):
        bucket["priority"] = priority
        bucket["status"] = "pending"
        bucket.setdefault("preferred_domains", [])
        attach_discovery_guards(bucket, scenario)

    return {
        "plan_version": "1.2",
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
        "retrieval_policy": {
            "candidate_discovery_is_not_source_retention": True,
            "default_backends": ["pubmed", "europe_pmc", "crossref"],
            "optional_backends": ["openalex"],
            "default_results_per_query": 25,
            "default_max_pages_per_query": 1,
            "default_max_queries_per_bucket": 4,
            "academic_candidate_limits": {
                "ordinary_bucket": 60,
                "template_method_bucket": 80,
                "global_unique": 600,
                "reserve_per_query_family": 5,
            },
            "require_query_level_counts_and_errors": True,
            "require_official_domain_pass": True,
            "require_backward_and_forward_citation_chasing": True,
            "deduplicate_on": ["doi", "pmid", "pmcid", "normalized_title_and_year"],
            "saturation_may_start_only_after_discovery_targets": True,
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
