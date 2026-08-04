#!/usr/bin/env python3
"""Audit that a local evidence pack contains real saved artifacts with valid hashes."""

from __future__ import annotations

import argparse
import hashlib
from pathlib import Path
from typing import Any, Dict, List

from _common import load_data


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def audit(index_path: Path) -> Dict[str, Any]:
    data = load_data(index_path)
    errors: List[str] = []
    warnings: List[str] = []
    checked = 0
    originals = 0
    fallbacks = 0
    base = index_path.parent

    sources = data.get("sources", [])
    artifacts = data.get("source_artifacts", [])
    source_ids = [str(source.get("source_id", "")) for source in sources]
    artifact_ids = [str(artifact.get("artifact_id", "")) for artifact in artifacts]
    if len(set(source_ids)) != len(source_ids):
        errors.append("duplicate source IDs in source index")
    if len(set(artifact_ids)) != len(artifact_ids):
        errors.append("duplicate artifact IDs in source index")
    known_sources = {value for value in source_ids if value}
    artifacts_by_source: Dict[str, List[Dict[str, Any]]] = {}
    for artifact in artifacts:
        artifacts_by_source.setdefault(str(artifact.get("source_id", "")), []).append(artifact)
    for artifact_source in sorted(set(artifacts_by_source) - known_sources):
        errors.append(f"artifact references unknown source {artifact_source}")

    selections = data.get("source_selections", [])
    selection_sources = [str(item.get("source_id", "")) for item in selections]
    if len(set(selection_sources)) != len(selection_sources):
        errors.append("duplicate source selections in source index")
    missing_selections = sorted(known_sources - set(selection_sources))
    unknown_selections = sorted(set(selection_sources) - known_sources)
    if missing_selections:
        errors.append("sources missing candidate selections: " + ", ".join(missing_selections))
    if unknown_selections:
        errors.append("source selections reference unknown sources: " + ", ".join(unknown_selections))
    for selection in selections:
        source_id = str(selection.get("source_id", "<missing>"))
        if not str(selection.get("candidate_id", "")).strip():
            errors.append(f"{source_id}: source selection requires candidate_id")
        if not str(selection.get("selection_reason", "")).strip():
            errors.append(f"{source_id}: source selection requires selection_reason")

    for source in sources:
        source_id = source.get("source_id", "<missing>")
        source_artifacts = artifacts_by_source.get(str(source_id), [])
        if not source_artifacts:
            errors.append(f"{source_id}: no local artifact; URL-only sources are prohibited")
            continue
        for artifact in source_artifacts:
            path = Path(str(artifact.get("local_path", "")))
            if not path.is_absolute():
                path = base / path
            checked += 1
            if not path.is_file():
                errors.append(f"{source_id}: missing {artifact.get('local_path', '<missing>')}")
                continue
            if artifact.get("artifact_type") == "original_pdf":
                originals += 1
                if path.read_bytes()[:4] != b"%PDF":
                    errors.append(f"{source_id}: {artifact.get('local_path')} is not a PDF")
            if artifact.get("artifact_type") == "derived_markdown":
                fallbacks += 1
                if path.suffix.lower() != ".md":
                    errors.append(f"{source_id}: derived evidence is not Markdown")
            expected_hash = artifact.get("sha256")
            if expected_hash and sha256(path) != expected_hash:
                errors.append(f"{source_id}: SHA-256 mismatch for {artifact.get('local_path', '<missing>')}")

    failure_ids = {item.get("source_id") for item in data.get("download_failures", [])}
    unknown_failure_ids = sorted(str(value) for value in failure_ids - known_sources if value)
    if unknown_failure_ids:
        errors.append("download failures reference unknown sources: " + ", ".join(unknown_failure_ids))
    for source_id in failure_ids:
        source = next((item for item in sources if item.get("source_id") == source_id), None)
        if source and not any(
            item.get("artifact_type") == "derived_markdown"
            for item in artifacts_by_source.get(str(source_id), [])
        ):
            errors.append(f"{source_id}: download failure lacks Markdown fallback")

    if originals == 0:
        warnings.append("source pack has no original PDFs")
    return {"valid": not errors, "errors": errors, "warnings": warnings, "metrics": {"sources": len(sources), "artifacts_checked": checked, "original_pdfs": originals, "markdown_evidence_cards": fallbacks, "download_failures": len(failure_ids), "source_selections": len(selections)}}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("index", type=Path)
    args = parser.parse_args()
    result = audit(args.index)
    for item in result["errors"]:
        print(f"ERROR: {item}")
    for item in result["warnings"]:
        print(f"WARNING: {item}")
    print("PASS" if result["valid"] else "FAIL")
    print(f"Metrics: {result['metrics']}")
    return 0 if result["valid"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
