#!/usr/bin/env python3
"""Induce a research template from clinical reports via an anatomy-anchored property graph."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import random
import re
from collections import Counter, defaultdict
from datetime import date
from itertools import combinations
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

import yaml

from _common import load_data
from llm_runtime import LLMRuntime
from prompt_pack import get_prompt
from render_template import render_package
from validate_template import validate_template


def read_reports(path: Path, id_column: str, text_columns: Sequence[str], limit: Optional[int]) -> List[Dict[str, str]]:
    records: List[Dict[str, str]] = []
    if path.suffix.lower() == ".jsonl":
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    else:
        with path.open(encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.DictReader(handle))
    for index, row in enumerate(rows):
        report_id = str(row.get(id_column) or f"report_{index + 1}")
        parts = [str(row.get(column) or "").strip() for column in text_columns]
        text = "\n".join(part for part in parts if part)
        if text:
            records.append({"report_id": report_id, "text": text})
        if limit and len(records) >= limit:
            break
    return records


def write_jsonl(path: Path, rows: Iterable[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def read_jsonl(path: Path) -> List[Dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def slug(value: str) -> str:
    text = re.sub(r"[^a-z0-9]+", "_", value.lower()).strip("_")
    return text or "unspecified"


def extract_observations(runtime: LLMRuntime, reports: List[Dict[str, str]], data_class: str) -> List[Dict[str, Any]]:
    prompt = get_prompt("observation_extraction")
    observations: List[Dict[str, Any]] = []
    for report in reports:
        user = (
            f"REPORT_ID: {report['report_id']}\n"
            "REPORT_TEXT:\n" + report["text"]
            + "\n\nOUTPUT_CONTRACT:\n" + prompt["output_contract"]
        )
        result = runtime.call_json("observation_extraction", prompt["system"], user, data_class=data_class)
        for index, item in enumerate(result.get("observations", []), start=1):
            anatomy = [slug(str(part)) for part in item.get("anatomy_path", []) if str(part).strip()] or ["unspecified"]
            observations.append({
                "observation_id": f"{slug(report['report_id'])}.o{index:04d}",
                "report_id": report["report_id"],
                "raw_span": str(item.get("raw_span", ""))[:1000],
                "section": slug(str(item.get("section", "other"))),
                "anatomy_path": anatomy,
                "concept": slug(str(item.get("concept", "unspecified"))),
                "concept_label": str(item.get("concept_label") or item.get("concept") or "unspecified"),
                "facet": slug(str(item.get("facet", "statement"))),
                "value_type": str(item.get("value_type", "text")),
                "normalized_value": item.get("normalized_value", ""),
                "unit": str(item.get("unit", "")),
                "polarity": str(item.get("polarity", "present")),
                "uncertainty": str(item.get("uncertainty", "unknown")),
                "temporality": str(item.get("temporality", "unknown")),
                "laterality": str(item.get("laterality", "unknown")),
                "trigger_concept": slug(str(item.get("trigger_concept", ""))) if item.get("trigger_concept") else "",
                "locator": str(item.get("locator", "")),
            })
    return observations


def raw_signature(item: Dict[str, Any]) -> Tuple[Any, ...]:
    return (item["section"], tuple(item["anatomy_path"]), item["concept"], item["facet"], item["value_type"])


def normalize_observations(
    runtime: LLMRuntime,
    observations: List[Dict[str, Any]],
    data_class: str,
    batch_size: int,
    global_limit: int = 2000,
) -> List[Dict[str, Any]]:
    representatives: Dict[Tuple[Any, ...], Dict[str, Any]] = {}
    for item in observations:
        representatives.setdefault(raw_signature(item), item)
    candidates = []
    signature_by_id: Dict[str, Tuple[Any, ...]] = {}
    for index, (signature, item) in enumerate(sorted(representatives.items(), key=lambda pair: str(pair[0])), start=1):
        candidate_id = f"candidate_{index:06d}"
        signature_by_id[candidate_id] = signature
        candidates.append({"candidate_id": candidate_id, "section": item["section"], "anatomy_path": item["anatomy_path"], "concept": item["concept"], "concept_label": item["concept_label"], "facet": item["facet"], "value_type": item["value_type"]})

    prompt = get_prompt("concept_normalization")
    mapping_by_signature: Dict[Tuple[Any, ...], Dict[str, Any]] = {}
    for start in range(0, len(candidates), batch_size):
        batch = candidates[start:start + batch_size]
        user = "CANDIDATES_JSON:\n" + json.dumps(batch, ensure_ascii=False) + "\n\nOUTPUT_CONTRACT:\n" + prompt["output_contract"]
        result = runtime.call_json("concept_normalization", prompt["system"], user, data_class=data_class)
        by_id = {item.get("candidate_id"): item for item in result.get("mappings", [])}
        for candidate in batch:
            mapped = by_id.get(candidate["candidate_id"], {})
            signature = signature_by_id[candidate["candidate_id"]]
            mapping_by_signature[signature] = {
                "canonical_anatomy_path": [slug(str(part)) for part in mapped.get("canonical_anatomy_path", candidate["anatomy_path"])],
                "canonical_concept": slug(str(mapped.get("canonical_concept", candidate["concept"]))),
                "canonical_concept_label": str(mapped.get("canonical_concept_label", candidate["concept_label"])),
                "canonical_facet": slug(str(mapped.get("canonical_facet", candidate["facet"]))),
                "merge_group": slug(str(mapped.get("merge_group", candidate["candidate_id"]))),
                "normalization_reason": str(mapped.get("reason", "identity fallback")),
            }
    locally_normalized = []
    for item in observations:
        mapped = mapping_by_signature[raw_signature(item)]
        locally_normalized.append({**item, **mapped})

    # Local batches cannot see aliases assigned in other batches. Perform one
    # fail-closed consolidation pass over every distinct local result so the
    # final merge_group is globally comparable rather than batch-local.
    local_groups: Dict[Tuple[Any, ...], Dict[str, Any]] = {}
    for item in locally_normalized:
        key = (
            item["section"],
            tuple(item["canonical_anatomy_path"]),
            item["canonical_concept"],
            item["canonical_facet"],
            item["value_type"],
            item["merge_group"],
        )
        local_groups.setdefault(key, item)
    if len(local_groups) > global_limit:
        raise ValueError(
            f"global normalization requires {len(local_groups)} candidates, exceeding limit {global_limit}; "
            "increase --global-normalization-limit only when the selected model can inspect all candidates in one pass"
        )
    global_candidates = []
    local_key_by_id: Dict[str, Tuple[Any, ...]] = {}
    for index, (key, item) in enumerate(sorted(local_groups.items(), key=lambda pair: str(pair[0])), start=1):
        candidate_id = f"global_candidate_{index:06d}"
        local_key_by_id[candidate_id] = key
        global_candidates.append({
            "candidate_id": candidate_id,
            "section": item["section"],
            "anatomy_path": item["canonical_anatomy_path"],
            "concept": item["canonical_concept"],
            "concept_label": item["canonical_concept_label"],
            "facet": item["canonical_facet"],
            "value_type": item["value_type"],
            "local_merge_group": item["merge_group"],
        })
    prompt = get_prompt("global_concept_normalization")
    user = (
        "CANDIDATES_JSON:\n" + json.dumps(global_candidates, ensure_ascii=False)
        + "\n\nOUTPUT_CONTRACT:\n" + prompt["output_contract"]
    )
    result = runtime.call_json("global_concept_normalization", prompt["system"], user, data_class=data_class)
    mappings = result.get("mappings", []) if isinstance(result, dict) else []
    if not isinstance(mappings, list):
        raise ValueError("global concept normalizer must return a mappings array")
    ids = [str(item.get("candidate_id", "")) for item in mappings if isinstance(item, dict)]
    if len(ids) != len(set(ids)):
        raise ValueError("global concept normalizer returned duplicate candidate mappings")
    unknown = sorted(set(ids) - set(local_key_by_id))
    missing = sorted(set(local_key_by_id) - set(ids))
    if unknown or missing:
        raise ValueError(
            "global concept normalization must map every candidate exactly once; "
            f"unknown={unknown}, missing={missing}"
        )
    global_by_local_key: Dict[Tuple[Any, ...], Dict[str, Any]] = {}
    for raw in mappings:
        candidate_id = raw["candidate_id"]
        candidate = global_candidates[int(candidate_id.rsplit("_", 1)[-1]) - 1]
        global_by_local_key[local_key_by_id[candidate_id]] = {
            "canonical_anatomy_path": [slug(str(part)) for part in raw.get("canonical_anatomy_path", candidate["anatomy_path"])],
            "canonical_concept": slug(str(raw.get("canonical_concept", candidate["concept"]))),
            "canonical_concept_label": str(raw.get("canonical_concept_label", candidate["concept_label"])),
            "canonical_facet": slug(str(raw.get("canonical_facet", candidate["facet"]))),
            "merge_group": slug(str(raw.get("merge_group", candidate["local_merge_group"]))),
            "global_normalization_reason": str(raw.get("reason", "global identity mapping")),
        }
    normalized = []
    for item in locally_normalized:
        key = (
            item["section"], tuple(item["canonical_anatomy_path"]), item["canonical_concept"],
            item["canonical_facet"], item["value_type"], item["merge_group"],
        )
        normalized.append({**item, **global_by_local_key[key]})

    consistency: Dict[str, Set[Tuple[Any, ...]]] = defaultdict(set)
    for item in normalized:
        consistency[item["merge_group"]].add((
            item["section"], tuple(item["canonical_anatomy_path"]), item["canonical_concept"],
            item["canonical_facet"], item["value_type"],
        ))
    inconsistent = {key: values for key, values in consistency.items() if len(values) > 1}
    if inconsistent:
        raise ValueError(f"global merge groups contain inconsistent concepts/facets: {inconsistent}")
    return normalized


def canonical_signature(item: Dict[str, Any]) -> Tuple[Any, ...]:
    return (item["section"], tuple(item["canonical_anatomy_path"]), item["merge_group"], item["value_type"])


def entropy(values: Sequence[str]) -> float:
    if not values:
        return 0.0
    counts = Counter(values)
    total = sum(counts.values())
    return -sum((count / total) * math.log2(count / total) for count in counts.values())


def binary_entropy(probability: float) -> float:
    if probability <= 0 or probability >= 1:
        return 0.0
    return -probability * math.log2(probability) - (1 - probability) * math.log2(1 - probability)


def bootstrap_stability(report_ids: Set[str], all_reports: List[str], min_reports: int, min_support: float, iterations: int, seed: int) -> float:
    if not all_reports or iterations <= 0:
        return 1.0
    rng = random.Random(seed)
    successes = 0
    for _ in range(iterations):
        sample = [rng.choice(all_reports) for _ in all_reports]
        present = sum(report_id in report_ids for report_id in sample)
        if present >= min_reports and present / len(sample) >= min_support:
            successes += 1
    return successes / iterations


def build_field_stats(observations: List[Dict[str, Any]], all_reports: List[str], args: argparse.Namespace) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    groups: Dict[Tuple[Any, ...], List[Dict[str, Any]]] = defaultdict(list)
    for item in observations:
        groups[canonical_signature(item)].append(item)
    retained, excluded = [], []
    for index, (signature, members) in enumerate(sorted(groups.items(), key=lambda pair: str(pair[0])), start=1):
        section, anatomy, merge_group, value_type = signature
        concept = members[0]["canonical_concept"]
        facet = members[0]["canonical_facet"]
        report_ids = {item["report_id"] for item in members}
        values = [str(item.get("normalized_value", "")) for item in members]
        aliases = sorted({item["concept_label"] for item in members if item.get("concept_label")})
        literal_bits = sum(max(32, len(item.get("raw_span", "")) * 4) for item in members)
        header_text = ".".join((section, *anatomy, concept, facet, value_type))
        header_bits = 128 + len(header_text) * 8
        probability = len(report_ids) / max(1, len(all_reports))
        presence_bits = len(all_reports) * binary_entropy(probability)
        value_bits = len(members) * max(1.0, entropy(values))
        alias_bits = sum(len(alias) * 2 for alias in aliases[1:])
        template_bits = header_bits + presence_bits + value_bits + alias_bits
        mdl_gain = literal_bits - template_bits
        stability = bootstrap_stability(report_ids, all_reports, args.min_reports, args.min_support, args.bootstrap_iterations, args.seed + index)
        record = {
            "candidate_id": f"field_{index:06d}",
            "section": section,
            "anatomy_path": list(anatomy),
            "concept": concept,
            "concept_label": members[0]["canonical_concept_label"],
            "facet": facet,
            "merge_group": merge_group,
            "value_type": value_type,
            "report_count": len(report_ids),
            "observation_count": len(members),
            "support": probability,
            "bootstrap_stability": stability,
            "mdl_literal_bits": round(literal_bits, 3),
            "mdl_template_bits": round(template_bits, 3),
            "mdl_gain": round(mdl_gain, 3),
            "aliases": aliases,
            "units": dict(Counter(item.get("unit", "") for item in members if item.get("unit"))),
            "values": dict(Counter(values).most_common(args.max_values)),
            "report_ids": sorted(report_ids),
        }
        reasons = []
        if len(report_ids) < args.min_reports:
            reasons.append("min_reports")
        if probability < args.min_support:
            reasons.append("min_support")
        if mdl_gain <= args.min_mdl_gain:
            reasons.append("mdl_gain")
        if stability < args.min_stability:
            reasons.append("bootstrap_stability")
        if reasons:
            record["exclusion_reasons"] = reasons
            excluded.append(record)
        else:
            retained.append(record)
    return retained, excluded


def compatible_for_condition(a: Dict[str, Any], b: Dict[str, Any]) -> bool:
    if a["section"] != b["section"]:
        return False
    a_path, b_path = a["anatomy_path"], b["anatomy_path"]
    shared = min(len(a_path), len(b_path))
    return shared > 0 and a_path[:shared] == b_path[:shared]


def conditional_edges(fields: List[Dict[str, Any]], reports: List[str], args: argparse.Namespace) -> List[Dict[str, Any]]:
    by_id = {field["candidate_id"]: field for field in fields}
    report_fields: Dict[str, Set[str]] = defaultdict(set)
    for field in fields:
        for report_id in field["report_ids"]:
            report_fields[report_id].add(field["candidate_id"])
    joint: Counter[Tuple[str, str]] = Counter()
    for present in report_fields.values():
        for a, b in combinations(sorted(present), 2):
            joint[(a, b)] += 1
    edges = []
    total = max(1, len(reports))
    for (left, right), count in joint.items():
        if count < args.min_joint_reports:
            continue
        for trigger, target in ((left, right), (right, left)):
            a, b = by_id[trigger], by_id[target]
            # Require strictly broader trigger support. Equal-support pairs have no
            # defensible direction and can otherwise produce A -> B and B -> A.
            if a["report_count"] <= b["report_count"] or not compatible_for_condition(a, b):
                continue
            confidence = count / a["report_count"]
            target_support = b["report_count"] / total
            lift = confidence / target_support if target_support else 0
            if confidence >= args.min_conditional_confidence and lift >= args.min_conditional_lift:
                edges.append({"trigger_candidate_id": trigger, "target_candidate_id": target, "joint_reports": count, "confidence": round(confidence, 4), "lift": round(lift, 4), "status": "inferred_association", "clinical_causality": False})
    return sorted(edges, key=lambda item: (-item["lift"], -item["confidence"], item["target_candidate_id"]))


def localized(label: str, languages: List[str]) -> Dict[str, str]:
    return {language: label for language in languages}


def compile_template(request: Dict[str, Any], corpus_path: Path, fields: List[Dict[str, Any]], edges: List[Dict[str, Any]]) -> Dict[str, Any]:
    languages = request["localization"]["output_languages"]
    file_hash = hashlib.sha256(corpus_path.read_bytes()).hexdigest()
    source_id, artifact_id = "corpus.local", "corpus.local.file"
    claims: List[Dict[str, Any]] = []
    target_to_trigger: Dict[str, Dict[str, Any]] = {}
    for edge in edges:
        # Edges are sorted strongest first; keep one deterministic activation hypothesis.
        target_to_trigger.setdefault(edge["target_candidate_id"], edge)
    field_by_candidate = {field["candidate_id"]: field for field in fields}
    scenario_scope = {
        key: value
        for key, value in request["scenario"].items()
        if isinstance(value, (str, int, float, bool, list))
    }

    def new_claim(
        field_id: str,
        candidate: Dict[str, Any],
        claim_type: str = "research_candidate",
        data_type: str = "unknown",
    ) -> str:
        claim_id = f"corpus.claim.{len(claims) + 1:06d}"
        units = [unit for unit in candidate.get("units", []) if unit]
        claims.append({"claim_id": claim_id, "source_id": source_id, "artifact_id": artifact_id, "locator": f"corpus support: {candidate['report_count']} reports", "claim_type": claim_type, "scenario_scope": scenario_scope, "target_ids": [field_id], "requirement_level": "descriptive", "extraction_mode": "inferred", "paraphrase": f"Corpus candidate retained with support {candidate['support']:.3f}, stability {candidate['bootstrap_stability']:.3f}, and MDL gain {candidate['mdl_gain']:.1f} bits.", "confidence": candidate["bootstrap_stability"], "review_status": "unreviewed", "candidate_path": candidate.get("anatomy_path", field_id.split(".")[:-1]), "candidate_field": candidate.get("merge_group", field_id.split(".")[-1]), "data_type": data_type, "cardinality": "0..1", "laterality": "unknown", "unit": units[0] if len(units) == 1 else "", "allowed_values": [str(value) for value in candidate.get("values", [])], "measurement_method": "", "reference_standard": "", "threshold": "", "activation_condition": "", "dependencies": [], "exclusions": [], "coverage_tags": ["field"]})
        return claim_id

    def make_leaf(candidate: Dict[str, Any]) -> Dict[str, Any]:
        parts = ["corpus", candidate["section"], *candidate["anatomy_path"], candidate["concept"], candidate["facet"], candidate["value_type"]]
        field_id = ".".join(slug(part) for part in parts)
        units = [unit for unit in candidate["units"] if unit]
        values = candidate["values"]
        data_type_map = {"boolean": "boolean", "date": "date", "code": "code", "text": "text"}
        data_type = data_type_map.get(candidate["value_type"], "text")
        if candidate["value_type"] == "quantity":
            data_type = "quantity" if len(units) == 1 else "decimal"
        elif candidate["value_type"] == "categorical":
            data_type = "choice" if 1 < len(values) <= 20 else "text"
        condition = None
        edge = target_to_trigger.get(candidate["candidate_id"])
        if edge:
            trigger = field_by_candidate[edge["trigger_candidate_id"]]
            trigger_id = ".".join(slug(part) for part in ["corpus", trigger["section"], *trigger["anatomy_path"], trigger["concept"], trigger["facet"], trigger["value_type"]])
            condition = f"{trigger_id} is present"
        claim_id = new_claim(field_id, candidate, data_type=data_type)
        node: Dict[str, Any] = {"id": field_id, "labels": localized(f"{candidate['concept_label']} — {candidate['facet']}", languages), "definition": localized("Corpus-induced candidate field; requires evidence and expert review.", languages), "data_type": data_type, "usage_class": "research_extension", "requiredness": "conditional" if condition else "optional", "cardinality": "0..1", "allowed_states": ["present", "absent", "indeterminate", "not_assessed", "not_applicable", "unknown", "measured", "reported"], "anatomy_path": candidate["anatomy_path"], "laterality": "instance_specific", "source_refs": [{"source_id": source_id, "support": "research", "locator": f"{candidate['report_count']} reports"}], "evidence_claim_refs": [claim_id], "localization_status": "unverified", "research_context": {"task": "property-graph corpus template induction", "maturity": "exploratory", "cohort": f"{candidate['report_count']} supporting reports"}, "rendering": {"style": "line"}, "notes": localized(f"support={candidate['support']:.3f}; stability={candidate['bootstrap_stability']:.3f}; mdl_gain={candidate['mdl_gain']:.1f}", languages)}
        if data_type == "quantity" and len(units) == 1:
            node["unit"] = units[0]
            node["measurement"] = {"quantity_kind": candidate["facet"], "canonical_unit": units[0]}
        if data_type == "choice":
            node["value_set"] = [{"code": slug(value), "display": localized(value, languages)} for value in values]
        if condition:
            node["condition"] = condition
            node["activation_rules"] = [{"when": condition, "effect": "include", "rationale": f"Corpus association hypothesis (confidence={edge['confidence']}, lift={edge['lift']}); not a clinical rule.", "source_refs": [{"source_id": source_id, "support": "research", "locator": f"joint reports {edge['joint_reports']}"}]}]
        return node

    leaves = [make_leaf(field) for field in fields]
    tree: Dict[str, Any] = {}
    for leaf, candidate in zip(leaves, fields):
        path = [candidate["section"], *candidate["anatomy_path"], candidate["concept"]]
        cursor = tree
        for part in path:
            cursor = cursor.setdefault(slug(part), {"_children": {}, "_leaves": []})["_children"]
        parent = tree
        for part in path:
            entry = parent[slug(part)]
            parent = entry["_children"]
        entry["_leaves"].append(leaf)

    synthetic = {"report_count": len({report_id for field in fields for report_id in field["report_ids"]}), "support": 1.0, "bootstrap_stability": 1.0, "mdl_gain": 0.0}

    def build_groups(node_map: Dict[str, Any], prefix: List[str]) -> List[Dict[str, Any]]:
        result = []
        for name, entry in sorted(node_map.items()):
            field_id = ".".join(["corpus", *prefix, name])
            candidate = dict(synthetic)
            claim_id = new_claim(field_id, candidate, "section_requirement", "object")
            components = build_groups(entry["_children"], [*prefix, name]) + entry["_leaves"]
            result.append({"id": field_id, "labels": localized(name.replace("_", " ").title(), languages), "definition": localized("Corpus-induced grouping node.", languages), "data_type": "object", "usage_class": "research_extension", "requiredness": "optional", "cardinality": "0..1", "allowed_states": ["reported", "not_assessed", "not_applicable", "unknown"], "source_refs": [{"source_id": source_id, "support": "research", "locator": "derived grouping"}], "evidence_claim_refs": [claim_id], "components": components, "laterality": "none", "localization_status": "unverified", "research_context": {"task": "property-graph corpus template induction", "maturity": "exploratory"}, "rendering": {"style": "table"}})
        return result

    sections = []
    for order, (section_name, entry) in enumerate(sorted(tree.items()), start=1):
        sections.append({"id": slug(section_name), "order": order, "labels": localized(section_name.replace("_", " ").title(), languages), "fields": build_groups(entry["_children"], [slug(section_name)]) + entry["_leaves"]})
    if not sections:
        sections = [{"id": "findings", "order": 1, "labels": localized("Findings", languages), "fields": []}]
    return {"schema_version": "2.0", "template_metadata": {"template_id": f"corpus-induced-{file_hash[:12]}", "title": localized("Corpus-induced candidate imaging report template", languages), "version": "0.1.0", "status": "draft", "purpose": "research_only", "created_at": date.today().isoformat(), "disclaimer": localized("Corpus-induced research candidates only; not clinical core and not for autonomous use.", languages), "license": "Local research artifact"}, "scenario": request["scenario"], "languages": languages, "sections": sections, "sources": [{"source_id": source_id, "title": "User-provided clinical report corpus", "organization": "Local institution", "source_type": "local_template", "authority_tier": "G", "jurisdiction": "local", "publication_date": date.today().isoformat(), "url": f"urn:sha256:{file_hash}", "access_date": date.today().isoformat(), "status": "current", "license_status": "unknown", "language": "mixed", "notes": "Corpus observations are not clinical authority."}], "source_artifacts": [{"artifact_id": artifact_id, "source_id": source_id, "artifact_type": "clinical_corpus", "local_path": str(corpus_path.resolve()), "retrieval_status": "provided", "captured_at": date.today().isoformat(), "sha256": file_hash, "license_note": "Local privacy and data-use approval required."}], "evidence_claims": claims, "conflicts": [], "quality": {"source_bucket_coverage": {"corpus_induction": "covered", "authoritative_content": "gap_documented"}, "search_completion": {"status": "not_applicable", "reason": "Corpus-only research-extension induction does not establish clinical evidence coverage."}, "unresolved_conflicts": 0, "validation_status": "draft", "clinical_review": {"required": True, "status": "pending"}, "notes": ["All induced nodes are research_extension.", "Conditional edges are association hypotheses, not clinical causal rules."]}}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("corpus", type=Path)
    parser.add_argument("--request", type=Path, required=True)
    parser.add_argument("--llm-config", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--id-column", default="report_id")
    parser.add_argument("--text-columns", nargs="+", default=["text"])
    parser.add_argument("--privacy", choices=["deidentified", "contains_phi"], required=True)
    parser.add_argument("--max-reports", type=int)
    parser.add_argument("--normalization-batch-size", type=int, default=80)
    parser.add_argument("--global-normalization-limit", type=int, default=2000)
    parser.add_argument("--min-reports", type=int, default=3)
    parser.add_argument("--min-support", type=float, default=0.02)
    parser.add_argument("--min-mdl-gain", type=float, default=0.0)
    parser.add_argument("--bootstrap-iterations", type=int, default=100)
    parser.add_argument("--min-stability", type=float, default=0.70)
    parser.add_argument("--min-joint-reports", type=int, default=3)
    parser.add_argument("--min-conditional-confidence", type=float, default=0.80)
    parser.add_argument("--min-conditional-lift", type=float, default=1.20)
    parser.add_argument("--max-values", type=int, default=20)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    args.output_dir.mkdir(parents=True, exist_ok=True)
    reports = read_reports(args.corpus, args.id_column, args.text_columns, args.max_reports)
    if not reports:
        raise SystemExit("no usable reports")
    runtime = LLMRuntime(args.llm_config)
    data_class = "clinical_deidentified" if args.privacy == "deidentified" else "clinical_phi"
    raw_path = args.output_dir / "observations.raw.jsonl"
    normalized_path = args.output_dir / "observations.normalized.jsonl"
    if args.resume and raw_path.is_file():
        raw = read_jsonl(raw_path)
    else:
        raw = extract_observations(runtime, reports, data_class)
        write_jsonl(raw_path, raw)
    if args.resume and normalized_path.is_file():
        normalized = read_jsonl(normalized_path)
    else:
        normalized = normalize_observations(
            runtime,
            raw,
            data_class,
            args.normalization_batch_size,
            args.global_normalization_limit,
        )
        write_jsonl(normalized_path, normalized)
    report_ids = [report["report_id"] for report in reports]
    retained, excluded = build_field_stats(normalized, report_ids, args)
    edges = conditional_edges(retained, report_ids, args)
    graph = {"algorithm": "evidence_anchored_property_graph_v2", "global_normalization": True, "merge_group_in_signature": True, "not_astar": True, "corpus_sha256": hashlib.sha256(args.corpus.read_bytes()).hexdigest(), "report_count": len(reports), "observation_count": len(normalized), "retained_fields": retained, "excluded_fields": excluded, "conditional_edges": edges, "parameters": {key: value for key, value in vars(args).items() if isinstance(value, (str, int, float, bool, type(None)))}}
    (args.output_dir / "property-graph.json").write_text(json.dumps(graph, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    request = load_data(args.request)
    template = compile_template(request, args.corpus, retained, edges)
    validation = validate_template(template)
    (args.output_dir / "template.yaml").write_text(yaml.safe_dump(template, allow_unicode=True, sort_keys=False, width=120), encoding="utf-8")
    if not validation["valid"]:
        (args.output_dir / "validation-errors.json").write_text(json.dumps(validation, ensure_ascii=False, indent=2), encoding="utf-8")
        raise SystemExit("compiled template failed validation: " + "; ".join(validation["errors"]))
    render_package(template, args.output_dir / "rendered")
    print(json.dumps({"reports": len(reports), "observations": len(normalized), "retained_fields": len(retained), "excluded_fields": len(excluded), "conditional_edges": len(edges), "template_valid": True}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
