#!/usr/bin/env python3
"""Validate and semantically lint an imaging-template build request."""

from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path
from typing import Any, Dict, List

from _common import load_data, schema_errors, write_json


def validate_request(data: Dict[str, Any]) -> Dict[str, Any]:
    errors = schema_errors(data, "request.schema.json")
    warnings: List[str] = []

    if not errors:
        scenario = data["scenario"]
        localization = data["localization"]
        policies = data["policies"]

        if data["schema_version"] == "1.1":
            for key in ("template_architecture", "corpus", "interview"):
                if key not in data:
                    errors.append(f"{key}: required for request schema 1.1")

        architecture = data.get("template_architecture", {})
        if architecture.get("strategy") == "template_family" and not architecture.get("profiles"):
            errors.append("template_architecture.profiles: template_family requires at least one profile")
        if architecture.get("strategy") == "scenario_specific" and scenario["clinical_intent"] == "general_assessment":
            errors.append("scenario.clinical_intent: scenario_specific cannot use general_assessment")
        if architecture.get("strategy") == "single_base_with_conditional_modules" and scenario.get("disease_context"):
            warnings.append("single base template has disease_context; consider representing it as a conditional profile")

        if "PET" in scenario["modality"] and not scenario.get("tracer"):
            errors.append("scenario.tracer: required when modality contains PET")
        if "SPECT" in scenario["modality"] and not scenario.get("tracer"):
            errors.append("scenario.tracer: required when modality contains SPECT")
        if "zh-CN" in localization["overlays"] and "zh-CN" not in localization["output_languages"]:
            errors.append("localization.output_languages: zh-CN overlay requires zh-CN output")
        cutoff = policies.get("evidence_cutoff_date")
        if cutoff and date.fromisoformat(cutoff) > date.today():
            warnings.append("policies.evidence_cutoff_date is in the future")
        if not scenario.get("disease_context") and scenario["clinical_intent"] in {
            "staging",
            "restaging",
            "treatment_response",
        }:
            warnings.append(
                "scenario.disease_context is absent; disease-specific staging or response rules may differ"
            )
        corpus = data.get("corpus", {})
        if corpus.get("availability") in {"sample_available", "full_corpus_available"}:
            if corpus.get("privacy_status") == "contains_phi":
                warnings.append("corpus contains PHI; use only an approved local or protected processing environment")
            if corpus.get("privacy_status") == "unknown":
                warnings.append("corpus privacy status is unknown; do not send reports to an external model")

    return {"valid": not errors, "errors": errors, "warnings": warnings}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("request", type=Path)
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()

    try:
        result = validate_request(load_data(args.request))
    except Exception as exc:
        result = {"valid": False, "errors": [str(exc)], "warnings": []}

    if args.report:
        write_json(args.report, result)
    for message in result["errors"]:
        print(f"ERROR: {message}", file=sys.stderr)
    for message in result["warnings"]:
        print(f"WARNING: {message}", file=sys.stderr)
    print("PASS" if result["valid"] else "FAIL")
    return 0 if result["valid"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
