#!/usr/bin/env python3
"""Convert PDF, Markdown, or text into page/line-located JSONL chunks."""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
from pathlib import Path
from typing import List, Tuple


def split_text(text: str, limit: int) -> List[Tuple[int, int, str]]:
    lines = text.splitlines()
    result, buffer, start = [], [], 1
    size = 0
    for line_number, line in enumerate(lines, start=1):
        extra = len(line) + 1
        if buffer and size + extra > limit:
            result.append((start, line_number - 1, "\n".join(buffer).strip()))
            buffer, start, size = [], line_number, 0
        buffer.append(line)
        size += extra
    if buffer:
        result.append((start, len(lines), "\n".join(buffer).strip()))
    return [item for item in result if item[2]]


def chunks(path: Path, source_id: str, artifact_id: str, max_chars: int) -> List[dict]:
    records = []
    if path.suffix.lower() == ".pdf":
        process = subprocess.run(["pdftotext", "-layout", str(path), "-"], check=True, capture_output=True, text=True)
        pages = process.stdout.split("\f")
        for page_number, page in enumerate(pages, start=1):
            for part, (start, end, content) in enumerate(split_text(page, max_chars), start=1):
                records.append({"chunk_id": f"{source_id}.p{page_number:04d}.{part:02d}", "source_id": source_id, "artifact_id": artifact_id, "locator": f"PDF page {page_number}, lines {start}-{end}", "content_type": "pdf_layout_text", "content": content})
    else:
        text = path.read_text(encoding="utf-8")
        for part, (start, end, content) in enumerate(split_text(text, max_chars), start=1):
            records.append({"chunk_id": f"{source_id}.text.{part:04d}", "source_id": source_id, "artifact_id": artifact_id, "locator": f"lines {start}-{end}", "content_type": "text", "content": content})
    file_hash = hashlib.sha256(path.read_bytes()).hexdigest()
    for record in records:
        record["document_sha256"] = file_hash
    return records


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("document", type=Path)
    parser.add_argument("--source-id", required=True)
    parser.add_argument("--artifact-id", required=True)
    parser.add_argument("--max-chars", type=int, default=12000)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    records = chunks(args.document, args.source_id, args.artifact_id, args.max_chars)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    print(f"PASS: wrote {len(records)} located chunks to {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
