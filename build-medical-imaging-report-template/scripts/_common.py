#!/usr/bin/env python3
"""Shared loading and JSON Schema validation helpers."""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List

import yaml
from jsonschema import Draft202012Validator, FormatChecker


SKILL_ROOT = Path(__file__).resolve().parent.parent
REFERENCES = SKILL_ROOT / "references"


def normalize_yaml_scalars(value: Any) -> Any:
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, dict):
        return {key: normalize_yaml_scalars(child) for key, child in value.items()}
    if isinstance(value, list):
        return [normalize_yaml_scalars(child) for child in value]
    return value


def load_data(path: Path) -> Dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".json":
        data = json.loads(text)
    else:
        data = normalize_yaml_scalars(yaml.safe_load(text))
    if not isinstance(data, dict):
        raise ValueError(f"Expected an object at document root: {path}")
    return data


def load_schema(name: str) -> Dict[str, Any]:
    return json.loads((REFERENCES / name).read_text(encoding="utf-8"))


def schema_errors(data: Dict[str, Any], schema_name: str) -> List[str]:
    validator = Draft202012Validator(load_schema(schema_name), format_checker=FormatChecker())
    messages: List[str] = []
    for error in sorted(validator.iter_errors(data), key=lambda item: list(item.absolute_path)):
        location = ".".join(str(part) for part in error.absolute_path) or "<root>"
        messages.append(f"{location}: {error.message}")
    return messages


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
