"""Machine-boundary I/O contracts for Modeling Studio.

Only validates data parsed directly by backend code (3 boundaries):
1. ``blueprint``: structured blueprint submitted to ``modeling_submit_blueprint``.
2. ``eval_cases`` / ``eval_answers``: blind-test question sheets & answer artifacts.
3. ``eval_references`` / ``eval_report``: independent grading references & eval reports.

LLM-to-LLM handoff notes (data exploration, spec reading, compute/review summaries)
intentionally stay lightweight so experts are not blocked on arbitrary JSON keys.
"""

from __future__ import annotations

import json
from typing import Any

CONTRACT_TEMPLATES: dict[str, str] = {
    "blueprint": json.dumps(
        {
            "model_name": "模型名称",
            "boundary_text": "建模范围与边界说明",
            "objects": [{"name": "业务对象或核心表名", "summary": "职责说明", "data_source": "真实物理表名(可选)"}],
            "operations": [{"name": "核心操作", "summary": "操作说明"}],
            "rules": [{"name": "主题业务规则", "summary": "规则条件与阈值"}],
            "metrics": [{"name": "核心指标", "summary": "定义与口径"}],
        },
        ensure_ascii=False,
        indent=2,
    ),
    "eval_cases": json.dumps(
        [{"id": "q1", "question": "基于原始资料拟定的具体业务/计算问题（不含标准答案）"}],
        ensure_ascii=False,
        indent=2,
    ),
    "eval_references": json.dumps(
        [{"id": "q1", "question": "题干（可选）", "reference": "依据原始资料整理的标准参考答案"}],
        ensure_ascii=False,
        indent=2,
    ),
}


def _non_empty_str(val: Any) -> bool:
    return isinstance(val, str) and bool(val.strip())


def format_contract_rejection(kind: str, errors: list[str], *, file_hint: str = "") -> str:
    """Format a concise actionable error with the minimal expected JSON shape."""
    loc = f"（{file_hint}）" if file_hint else ""
    bullets = "\n".join(f"- {e}" for e in errors[:6])
    tpl = CONTRACT_TEMPLATES.get(kind, "")
    parts = [f"CONTRACT_VALIDATION_FAILED：`{kind}` 格式不符合要求{loc}：", bullets]
    if tpl:
        parts.append(f"标准格式示例：\n```json\n{tpl}\n```")
    return "\n".join(parts)


def validate_blueprint_payload(
    payload: Any,
    *,
    known_tables: list[str] | None = None,
) -> list[str]:
    """Validate blueprint structure before normalization/submission."""
    errs: list[str] = []
    if not isinstance(payload, dict):
        return ["蓝图顶层必须是 JSON 对象（dict）。"]

    known_set = {str(t).strip().lower() for t in (known_tables or []) if str(t).strip()}
    total_items = 0
    for section in ("objects", "operations", "rules", "metrics"):
        items = payload.get(section)
        if items is None:
            continue
        if not isinstance(items, list):
            errs.append(f"`{section}` 必须是列表。")
            continue
        total_items += len(items)
        for idx, item in enumerate(items, 1):
            if isinstance(item, str):
                if not item.strip():
                    errs.append(f"`{section}[{idx}]` 名称不能为空。")
                continue
            if not isinstance(item, dict):
                errs.append(f"`{section}[{idx}]` 必须是对象或非空字符串。")
                continue
            raw_name = (
                item.get("name")
                or item.get("object_name")
                or item.get("rule_name")
                or item.get("metric_name")
                or item.get("operation_name")
                or item.get("title")
                or item.get("label")
                or item.get("description")
            )
            if not _non_empty_str(raw_name):
                errs.append(f"`{section}[{idx}]` 缺少有效 `name` 字段。")
            if section == "objects" and known_set:
                ds = str(item.get("data_source") or item.get("source_table") or item.get("table_name") or "").strip()
                if ds and ds.lower() not in known_set:
                    errs.append(f"`objects[{idx}].data_source` 引用了不存在的数据表 `{ds}`。")

    if total_items == 0:
        errs.append("蓝图不能为空：请至少提供非空的 `objects` 列表。")
    return errs


def validate_eval_cases_payload(cases: Any) -> list[str]:
    """Validate blind-test cases list passed to ``modeling_batch_answer_cases``."""
    if isinstance(cases, dict):
        cases = cases.get("cases") or cases.get("questions") or cases.get("items")
    if not isinstance(cases, list) or not cases:
        return ["测试题 `cases` 必须是非空列表，每项至少包含非空 `question`。"]
    errs: list[str] = []
    for idx, item in enumerate(cases, 1):
        if isinstance(item, str):
            if not item.strip():
                errs.append(f"`cases[{idx}]` 题干不能为空。")
            continue
        if not isinstance(item, dict):
            errs.append(f"`cases[{idx}]` 必须是对象或非空字符串。")
            continue
        q = item.get("question") or item.get("prompt") or item.get("query")
        if not _non_empty_str(q):
            errs.append(f"`cases[{idx}]` 缺少非空 `question` 题干。")
    return errs


def validate_eval_answers_artifact(payload: Any) -> list[str]:
    """Validate `.modeling-state/eval_answers.json` produced by `model_consumer`."""
    if not isinstance(payload, dict):
        return ["`.modeling-state/eval_answers.json` 必须是 JSON 对象。"]
    answers = payload.get("answers")
    if not isinstance(answers, list) or not answers:
        return ["盲测答卷 `answers` 为空，请先调用 `modeling_batch_answer_cases` 完成作答。"]
    non_empty = sum(1 for a in answers if isinstance(a, dict) and _non_empty_str(a.get("answer")))
    if non_empty == 0:
        return ["盲测答卷中所有作答均为空。"]
    return []


def validate_eval_references_payload(
    references: Any,
    *,
    answers: list[dict[str, Any]] | None = None,
) -> list[str]:
    """Validate independent reference answers passed to ``modeling_grade_answers``."""
    if references is None:
        return ["独立评卷缺少标准参考答案 `references` / `references_file`。"]
    ref_map: dict[str, str] = {}
    if isinstance(references, dict):
        inner = references.get("references") or references.get("cases") or references.get("items")
        if isinstance(inner, (list, dict)):
            return validate_eval_references_payload(inner, answers=answers)
        for k, v in references.items():
            txt = ""
            if isinstance(v, str):
                txt = v.strip()
            elif isinstance(v, dict):
                txt = str(
                    v.get("reference")
                    or v.get("reference_answer")
                    or v.get("ground_truth")
                    or v.get("expected_answer")
                    or v.get("expected")
                    or ""
                ).strip()
            if txt:
                ref_map[str(k).strip()] = txt
    elif isinstance(references, list):
        for item in references:
            if not isinstance(item, dict):
                continue
            cid = str(item.get("id") or item.get("case_id") or item.get("question_id") or "").strip()
            q = str(item.get("question") or item.get("prompt") or "").strip()
            txt = str(
                item.get("reference")
                or item.get("reference_answer")
                or item.get("ground_truth")
                or item.get("expected_answer")
                or item.get("expected")
                or ""
            ).strip()
            if txt:
                if cid:
                    ref_map[cid] = txt
                if q:
                    ref_map[q] = txt
    else:
        return ["`references` 必须是按题号映射的 JSON 对象或含 `{id, reference}` 的列表。"]

    if not ref_map:
        return ["`references` 中没有任何非空标准参考答案。"]

    if answers:
        missing: list[str] = []
        for a in answers:
            if not isinstance(a, dict):
                continue
            if _non_empty_str(a.get("reference")) or isinstance(a.get("expected"), dict):
                continue
            cid = str(a.get("id") or "").strip()
            q = str(a.get("question") or "").strip()
            if cid not in ref_map and q not in ref_map:
                missing.append(cid or q[:20])
        if missing:
            sample = "、".join(missing[:6])
            return [f"`references` 缺少 {len(missing)} 道题的标准参考答案（如 {sample}）。"]
    return []


def validate_eval_report_artifact(payload: Any) -> list[str]:
    """Validate `.modeling-state/eval_report.json` before publishing."""
    if not isinstance(payload, dict):
        return ["`.modeling-state/eval_report.json` 必须是 JSON 对象。"]
    total = int(payload.get("total") or 0)
    ungraded = int(payload.get("ungraded") or 0)
    graded = int(payload["graded"]) if payload.get("graded") is not None else max(0, total - ungraded)
    if total <= 0:
        return ["盲测评卷报告题目数为 0，请先完成盲测作答与独立评分。"]
    if ungraded > 0 or graded < total:
        return [
            f"盲测评卷尚有 {max(ungraded, total - graded)}/{total} 道题未评（`ungraded`），"
            "请结果核验员补齐标准 `references` 后重跑 `modeling_grade_answers`。"
        ]
    return []
