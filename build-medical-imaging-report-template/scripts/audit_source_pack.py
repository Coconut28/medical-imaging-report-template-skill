#!/usr/bin/env python3
"""Audit that a local evidence pack contains real saved artifacts with valid hashes."""

from __future__ import annotations

import argparse
import hashlib
from pathlib import Path
from typing import Any, Dict, List

import yaml


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def audit(index_path: Path) -> Dict[str, Any]:
    data = yaml.safe_load(index_path.read_text(encoding="utf-8"))
    errors: List[str] = []
    warnings: List[str] = []
    checked = 0
    originals = 0
    fallbacks = 0
    base = index_path.parent

    for source in data.get("sources", []):
        source_id = source.get("source_id", "<missing>")
        artifacts = source.get("local_artifacts", [])
        if not artifacts:
            errors.append(f"{source_id}: no local artifact; URL-only sources are prohibited")
            continue
        for artifact in artifacts:
            path = base / artifact["path"]
            checked += 1
            if not path.is_file():
                errors.append(f"{source_id}: missing {artifact['path']}")
                continue
            if artifact.get("type") == "original_pdf":
                originals += 1
                if path.read_bytes()[:4] != b"%PDF":
                    errors.append(f"{source_id}: {artifact['path']} is not a PDF")
            if artifact.get("type") == "derived_markdown":
                fallbacks += 1
                if path.suffix.lower() != ".md":
                    errors.append(f"{source_id}: derived evidence is not Markdown")
            expected_hash = artifact.get("sha256")
            if expected_hash and sha256(path) != expected_hash:
                errors.append(f"{source_id}: SHA-256 mismatch for {artifact['path']}")

    failure_ids = {item.get("source_id") for item in data.get("download_failures", [])}
    for source_id in failure_ids:
        source = next((item for item in data.get("sources", []) if item.get("source_id") == source_id), None)
        if source and not any(item.get("type") == "derived_markdown" for item in source.get("local_artifacts", [])):
            errors.append(f"{source_id}: download failure lacks Markdown fallback")

    if originals == 0:
        warnings.append("source pack has no original PDFs")
    return {"valid": not errors, "errors": errors, "warnings": warnings, "metrics": {"sources": len(data.get("sources", [])), "artifacts_checked": checked, "original_pdfs": originals, "markdown_evidence_cards": fallbacks, "download_failures": len(failure_ids)}}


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
