#!/usr/bin/env python3
"""Load versioned prompts bundled with the skill."""

from __future__ import annotations

from typing import Any, Dict

import yaml

from _common import SKILL_ROOT


def get_prompt(task: str) -> Dict[str, Any]:
    path = SKILL_ROOT / "assets" / "prompt-pack.yaml"
    pack = yaml.safe_load(path.read_text(encoding="utf-8"))
    prompt = pack.get("prompts", {}).get(task)
    if not prompt:
        raise KeyError(f"prompt not found for task {task}")
    return {"pack_version": pack["prompt_pack_version"], **prompt}
