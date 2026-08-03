#!/usr/bin/env python3
"""Run a resumable, one-question-at-a-time interview and compile request.yaml."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

from _common import load_data, schema_errors
from validate_request import validate_request


MODALITIES = ["XR", "CT", "MRI", "US", "PET", "SPECT", "PET_CT", "PET_MRI", "SPECT_CT", "DXA", "FLUOROSCOPY", "OTHER"]

QUESTIONS: Dict[str, Dict[str, Any]] = {
    "modality": {"question": "检查使用哪一种成像模态？", "why": "模态决定技术规范和基础章节。", "choices": MODALITIES, "example": "MRI"},
    "anatomy": {"question": "模板覆盖哪些解剖区域？", "why": "解剖范围决定基础模板的边界。", "type": "array", "example": ["whole_fetus"]},
    "template_strategy": {"question": "希望采用哪一种模板架构？", "why": "多数通用检查适合一个基础模板加条件模块；只有临床问题明显不同才应拆分。", "choices": ["single_base_with_conditional_modules", "scenario_specific", "template_family"], "recommended": "single_base_with_conditional_modules"},
    "clinical_intent": {"question": "这个场景主要回答什么临床问题？", "why": "仅在场景特异模板中用于激活不同评分、测量或结论规则。", "example": "lung_cancer_screening"},
    "profiles": {"question": "模板家族需要哪些临床配置档？", "why": "各配置共享基础字段，只保存差异模块。", "type": "array", "example": ["general_diagnostic", "screening", "staging"]},
    "age_group": {"question": "适用年龄/生理人群是什么？", "why": "胎儿、儿童和成人可能使用不同测量与参考值。", "choices": ["fetal", "neonatal", "pediatric", "adult", "mixed"]},
    "sex": {"question": "适用性别范围是什么？", "why": "只在解剖和指南内容确实受性别影响时改变模板。", "choices": ["all", "female", "male"], "recommended": "all"},
    "tracer": {"question": "使用什么示踪剂？", "why": "PET/SPECT 的技术和定量字段依赖示踪剂。", "example": "18F-FDG"},
    "protocol": {"question": "是否限定一个具体扫描协议？", "why": "若基础模板允许多个协议，可填写 general_or_multiple；具体协议才会固定技术字段。", "example": "general_or_multiple"},
    "disease_context": {"question": "是否限定具体疾病？", "why": "疾病只应在它改变分期、评分或管理规则时成为模板边界；否则填写 general。", "example": "general"},
    "localization_overlays": {"question": "需要哪些地区/机构本地化覆盖？", "why": "国际基线与本地规范分层保存。", "type": "array", "example": ["zh-CN"]},
    "output_languages": {"question": "输出哪些语言？", "why": "所有字段标签需要完整语言覆盖。", "type": "array", "example": ["en", "zh-CN"]},
    "llm_mode": {"question": "是否指定 LLM provider/模型？", "why": "不指定时由当前 Agent 的默认模型执行语义步骤；显式指定适合可复现运行和消融实验。", "choices": ["agent_default", "single_provider", "per_task"], "recommended": "agent_default"},
    "llm_provider": {"question": "使用哪个 LLM provider？", "why": "API Key 只从对应环境变量读取。", "choices": ["openai", "anthropic", "google_gemini", "deepseek", "qwen_dashscope", "ollama", "vllm"], "example": "anthropic"},
    "llm_model": {"question": "使用该 provider 的哪个模型 ID？", "why": "模型 ID 会写入运行记录以便复现。", "example": "claude-sonnet-5"},
    "llm_task_routes": {"question": "请给出按任务的 provider/model 路由 JSON。", "why": "用于检索、抽取、覆盖审计、核验和归一化的独立消融。", "type": "object", "example": {"evidence_extraction": {"provider": "anthropic", "model": "claude-sonnet-5"}}},
    "corpus_availability": {"question": "是否有可用于覆盖审计或模板归纳的历史报告语料？", "why": "没有语料时仍可由指南构建；有语料时可发现同义词和真实世界缺口。", "choices": ["none", "sample_available", "full_corpus_available", "unknown"]},
    "corpus_privacy": {"question": "报告语料的隐私状态是什么？", "why": "含身份信息的报告不得发送到未获批准的外部模型。", "choices": ["deidentified", "contains_phi", "unknown"]},
    "corpus_use": {"question": "希望如何使用报告语料？", "why": "语料频率不能直接决定临床核心字段。", "choices": ["coverage_audit", "synonym_discovery", "template_induction", "none"]},
    "include_research_extensions": {"question": "是否保留有明确科研任务的扩展字段？", "why": "科研字段与临床核心字段必须分层。", "choices": [True, False], "recommended": True},
    "management_recommendations": {"question": "模板是否包含管理或随访建议？", "why": "管理建议风险较高，默认只纳入有明确来源者。", "choices": ["exclude", "sourced_only", "all_evidence_tiers"], "recommended": "sourced_only"},
}


def now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def save_yaml(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False, width=120), encoding="utf-8")


def validate_state(state: Dict[str, Any]) -> None:
    errors = schema_errors(state, "interview-state.schema.json")
    if errors:
        raise ValueError("; ".join(errors))


def required_question_ids(state: Dict[str, Any]) -> List[str]:
    answers = state["answers"]
    ids = ["modality", "anatomy", "template_strategy"]
    strategy = answers.get("template_strategy")
    if strategy == "scenario_specific":
        ids += ["clinical_intent"]
    elif strategy == "template_family":
        ids += ["profiles"]
    ids += ["age_group", "sex"]
    if "PET" in answers.get("modality", "") or "SPECT" in answers.get("modality", ""):
        ids += ["tracer"]
    ids += ["protocol"]
    if strategy == "scenario_specific":
        ids += ["disease_context"]
    ids += ["localization_overlays", "output_languages", "llm_mode"]
    if answers.get("llm_mode") == "single_provider":
        ids += ["llm_provider", "llm_model"]
    elif answers.get("llm_mode") == "per_task":
        ids += ["llm_task_routes"]
    ids += ["corpus_availability"]
    if answers.get("corpus_availability") in {"sample_available", "full_corpus_available"}:
        ids += ["corpus_privacy", "corpus_use"]
    ids += ["include_research_extensions", "management_recommendations"]
    return ids


def next_question_id(state: Dict[str, Any]) -> Optional[str]:
    for question_id in required_question_ids(state):
        if question_id not in state["answers"]:
            return question_id
    return None


def refresh(state: Dict[str, Any]) -> Optional[str]:
    question_id = next_question_id(state)
    state["current_question"] = question_id
    if state["status"] != "confirmed":
        state["status"] = "collecting" if question_id else "ready_for_confirmation"
    state["updated_at"] = now()
    return question_id


def display_question(state: Dict[str, Any], question_id: Optional[str]) -> Dict[str, Any]:
    if question_id is None:
        return {"status": state["status"], "message": "访谈信息已齐全，请检查摘要后 confirm。", "answers": state["answers"], "assumptions": state["assumptions"]}
    return {"status": state["status"], "question_id": question_id, **QUESTIONS[question_id]}


def parse_value(raw: str) -> Any:
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw


def start(path: Path, language: str, interview_id: Optional[str]) -> Dict[str, Any]:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    state = {
        "schema_version": "1.0",
        "interview_id": interview_id or f"imaging-template-{stamp}",
        "status": "collecting",
        "language": language,
        "created_at": now(),
        "updated_at": now(),
        "answers": {},
        "assumptions": [],
        "current_question": "modality",
        "events": [{"at": now(), "action": "started"}],
    }
    validate_state(state)
    save_yaml(path, state)
    return display_question(state, "modality")


def answer(path: Path, question_id: str, value: Any) -> Dict[str, Any]:
    state = load_data(path)
    if question_id not in QUESTIONS:
        raise ValueError(f"unknown question_id: {question_id}")
    old = state["answers"].get(question_id)
    action = "revised" if question_id in state["answers"] else "answered"
    state["answers"][question_id] = value
    state["events"].append({"at": now(), "action": action, "question_id": question_id, "value": value})

    if question_id == "template_strategy":
        if old == "single_base_with_conditional_modules" and state["answers"].get("clinical_intent") == "general_assessment":
            state["answers"].pop("clinical_intent", None)
        if value == "single_base_with_conditional_modules":
            state["answers"]["clinical_intent"] = "general_assessment"
            note = "单一基础模板默认采用 general_assessment；具体指征由条件模块表示。"
            if note not in state["assumptions"]:
                state["assumptions"].append(note)
                state["events"].append({"at": now(), "action": "assumed", "question_id": "clinical_intent", "value": "general_assessment", "note": note})
    if question_id == "corpus_availability" and value == "none":
        state["answers"]["corpus_privacy"] = "unknown"
        state["answers"]["corpus_use"] = "none"

    refresh(state)
    validate_state(state)
    save_yaml(path, state)
    return display_question(state, state["current_question"])


def compile_request(state_path: Path, state: Dict[str, Any]) -> Dict[str, Any]:
    answers = state["answers"]
    strategy = answers["template_strategy"]
    profiles = answers.get("profiles", [])
    clinical_intent = answers.get("clinical_intent", "general_assessment")
    scenario: Dict[str, Any] = {
        "modality": answers["modality"],
        "anatomy": answers["anatomy"],
        "clinical_intent": clinical_intent,
        "patient_population": {"age_group": answers["age_group"], "sex": answers["sex"]},
    }
    if answers.get("protocol") not in {None, "general_or_multiple"}:
        scenario["protocol"] = answers["protocol"]
    if answers.get("tracer"):
        scenario["tracer"] = answers["tracer"]
    if answers.get("disease_context") not in {None, "general", "none"}:
        scenario["disease_context"] = answers["disease_context"]

    request = {
        "schema_version": "1.1",
        "scenario": scenario,
        "template_architecture": {
            "strategy": strategy,
            "ui_presentation": "dynamic_progressive_disclosure",
            "profiles": profiles,
            "rationale": "Prefer one modality/anatomy base template; create profiles only when clinical questions change fields, measurements, classifications, or recommendations.",
        },
        "corpus": {
            "availability": answers["corpus_availability"],
            "intended_use": answers.get("corpus_use", "none"),
            "privacy_status": answers.get("corpus_privacy", "unknown"),
        },
        "llm": {
            "mode": answers["llm_mode"],
            **({"provider": answers["llm_provider"], "model": answers["llm_model"]} if answers["llm_mode"] == "single_provider" else {}),
            **({"task_routes": answers["llm_task_routes"]} if answers["llm_mode"] == "per_task" else {}),
        },
        "interview": {"state_file": str(state_path), "confirmed": True},
        "localization": {"baseline": "international", "overlays": answers["localization_overlays"], "output_languages": answers["output_languages"]},
        "output": {"structured_formats": ["yaml", "json"], "human_formats": ["markdown", "csv"]},
        "policies": {"include_research_extensions": answers["include_research_extensions"], "management_recommendations": answers["management_recommendations"], "evidence_cutoff_date": date.today().isoformat(), "assumption_mode": "strict"},
    }
    return request


def confirm(state_path: Path, request_out: Path) -> Dict[str, Any]:
    state = load_data(state_path)
    refresh(state)
    if state["current_question"]:
        raise ValueError(f"interview incomplete; next question is {state['current_question']}")
    state["status"] = "confirmed"
    state["events"].append({"at": now(), "action": "confirmed"})
    state["updated_at"] = now()
    validate_state(state)
    request = compile_request(state_path, state)
    result = validate_request(request)
    if not result["valid"]:
        raise ValueError("compiled request invalid: " + "; ".join(result["errors"]))
    save_yaml(state_path, state)
    save_yaml(request_out, request)
    return {"status": "confirmed", "request": str(request_out), "warnings": result["warnings"]}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    p_start = sub.add_parser("start")
    p_start.add_argument("--output", type=Path, required=True)
    p_start.add_argument("--language", default="zh-CN")
    p_start.add_argument("--interview-id")
    p_next = sub.add_parser("next")
    p_next.add_argument("state", type=Path)
    p_answer = sub.add_parser("answer")
    p_answer.add_argument("state", type=Path)
    p_answer.add_argument("--question", required=True)
    p_answer.add_argument("--value", required=True)
    p_show = sub.add_parser("show")
    p_show.add_argument("state", type=Path)
    p_confirm = sub.add_parser("confirm")
    p_confirm.add_argument("state", type=Path)
    p_confirm.add_argument("--request-out", type=Path, required=True)
    args = parser.parse_args()

    try:
        if args.command == "start":
            result = start(args.output, args.language, args.interview_id)
        elif args.command == "next":
            state = load_data(args.state)
            question_id = refresh(state)
            validate_state(state)
            save_yaml(args.state, state)
            result = display_question(state, question_id)
        elif args.command == "answer":
            result = answer(args.state, args.question, parse_value(args.value))
        elif args.command == "show":
            state = load_data(args.state)
            validate_state(state)
            result = state
        else:
            result = confirm(args.state, args.request_out)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
