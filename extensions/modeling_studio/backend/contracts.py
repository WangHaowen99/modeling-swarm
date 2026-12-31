"""Unified inter-expert I/O contracts and deterministic validators for Modeling Studio.

Single source of truth consumed by:
- ``ModelingStudioGuardRail`` (write-time validation + task-completion gating)
- ``engine.py`` / MCP server (consistent schema expectations)
- Regression tests

Design principles:
- Strict on required fields and canonical key names so producer/consumer schemas
  never drift silently (e.g. ``object_name`` vs ``name``, ``source_table`` vs
  ``data_source``).
- Open on optional extra metadata fields so experts can include rich evidence
  without false rejections.
- Actionable Chinese error messages with exact canonical JSON skeletons so an
  expert immediately regenerates valid output in the same turn.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

# Canonical handoff filenames inside team-workspace outputs/artifacts
CANONICAL_FILES: dict[str, str] = {
    "data_exploration_report": "data_exploration_report.json",
    "spec_reading_report": "spec_reading_report.json",
    "blueprint": "blueprint.json",
    "compute_report": "compute_report.json",
    "review_report": "review_report.json",
    "eval_references": "eval_references.json",
}

CONTRACT_TEMPLATES: dict[str, str] = {
    "data_exploration_report": (
        '{\n'
        '  "summary": "10张数据表探查总结",\n'
        '  "tables": [\n'
        '    {"table_name": "真实表名", "row_count": 100, "columns": ["col1", "col2"], "primary_key": "col1", "notes": "口径说明"}\n'
        '  ],\n'
        '  "relationships": [\n'
        '    {"left_table": "表A", "right_table": "表B", "join_keys": ["key_col"], "desc": "关联说明"}\n'
        '  ],\n'
        '  "issues": ["发现的字段口径冲突或空表说明"]\n'
        '}'
    ),
    "spec_reading_report": (
        '{\n'
        '  "summary": "业务文档研读总结",\n'
        '  "documents": ["手册文件名.md"],\n'
        '  "rules": [\n'
        '    {"name": "核心规则名称", "summary": "规则内容与数值门槛", "source_lines": ["L10-L25"]}\n'
        '  ],\n'
        '  "ambiguities": ["原文未明确或存在冲突的待确认项"]\n'
        '}'
    ),
    "blueprint": (
        '{\n'
        '  "model_name": "领域业务模型名称",\n'
        '  "boundary_text": "建模范围与边界说明",\n'
        '  "objects": [\n'
        '    {"name": "核心业务对象或数据表名", "summary": "职责与业务含义", "data_source": "真实物理表名(可选)"}\n'
        '  ],\n'
        '  "operations": [{"name": "核心业务操作", "summary": "操作说明"}],\n'
        '  "rules": [{"name": "归并后的主题业务规则", "summary": "核心约束与数值门槛"}],\n'
        '  "metrics": [{"name": "核心衡量指标", "summary": "指标定义与口径"}]\n'
        '}'
    ),
    "compute_report": (
        '{\n'
        '  "status": "completed | not_applicable",\n'
        '  "summary": "计算单元开发试算总结（或无需计算的原因）",\n'
        '  "units": [{"unit_name": "计算单元名", "verified": true, "summary": "试算结论"}],\n'
        '  "reason": "当 status=not_applicable 时必填"\n'
        '}'
    ),
    "review_report": (
        '{\n'
        '  "verdict": "pass | fail",\n'
        '  "verify_ok": true,\n'
        '  "error_count": 0,\n'
        '  "warning_count": 0,\n'
        '  "summary": "规范校验与原文/代码口径核对总结",\n'
        '  "issues": [{"file": "可选文件路径", "severity": "error|warning|info", "detail": "问题描述"}]\n'
        '}'
    ),
    "eval_references": (
        '[\n'
        '  {"id": "q1", "question": "题干", "reference": "依据原始资料整理的准确标准答案"}\n'
        ']'
    ),
}

SPECIALIST_CONTRACT_REMINDERS: dict[str, str] = {
    "data_explorer": (
        "【输入输出契约（强制）】输入：`modeling_query_snapshot` 只读 SQL 查 `snapshot.sqlite` 与 `modeling_get_status`；"
        "输出：必须将标准 JSON 写入团队共享工作区 `artifacts/data_exploration_report.json`（或 `outputs/data_exploration_report.json`），"
        "字段：`summary`（字符串）、`tables`（数组，每项必须用 `table_name`、`row_count`、`column_count`、`columns`[仅列 <=10 个主键/外键/核心业务列]、`primary_key`、`notes`[<=60字]）、"
        "`relationships`（数组，仅列 <=15 条核心跨表关联，含 `left_table`/`right_table`/`join_keys`/`desc`，切勿枚举笛卡尔两两组合）、`issues`（字符串数组）。"
        "**务必控制 JSON 体积 < 6KB（紧凑 JSON），避免单次 write_file 参数超长截断！** Guard Rail 会在写入和完结任务时实时校验，不合格将直接拦截并要求重新生成。"
    ),
    "spec_reader": (
        "【输入输出契约】输入：resource/ 文档切片与原文行号；"
        "输出：在团队共享输出目录落盘 `spec_reading_report.json`，必须包含标准键 "
        "`summary`、`documents`、`rules`（每项含 `name`、`summary`、`source_lines`）、`ambiguities`。"
        "Guard Rail 会在写入与完成任务时强校验，格式不符将被拦截并要求重写。"
    ),
    "model_architect": (
        "【输入输出契约】阶段一输入：`data_exploration_report.json` + `spec_reading_report.json` → "
        "输出：`blueprint.json`（严格使用 `model_name`、`boundary_text`、`objects`/`operations`/`rules`/`metrics`，"
        "每项必须用标准键 `name`、`summary`，绑定物理表用 `data_source`，严禁使用 `object_name`/`source_table` 等非标键）；"
        "阶段二输入：已锁定蓝图 → 输出：通过 MCP 批量生成 `ontology/` 文档并抽取 ABox 实例。"
    ),
    "compute_engineer": (
        "【输入输出契约】输入：已锁定蓝图与 snapshot.sqlite；"
        "输出：通过 MCP 生成并试算至少 1 个计算单元（`.modeling-state/compute_unit_*.json`），"
        "或确无定量计算需求时落盘 `compute_report.json`（`status=\"not_applicable\"`、`reason`、`summary`）。"
    ),
    "review_auditor": (
        "【输入输出契约】输入：ontology/、compute/、instances/ 与原始资料；"
        "输出：① 必须执行 `modeling_run_verify`；② 落盘 `review_report.json`（含 `verdict`、`verify_ok`、`error_count`、`warning_count`、`issues`、`summary`，且与实测校验结果一致）。"
    ),
    "model_consumer": (
        "【输入输出契约】严格盲测隔离（只读模型）。阶段二盲测任务：调用 `modeling_batch_answer_cases(cases=[{\"id\",\"question\"}...])` "
        "生成有效 `.modeling-state/eval_answers.json`；阶段三业务问答：基于只读检索工具在任务完成摘要中给出完整准确作答。"
    ),
    "result_verifier": (
        "【输入输出契约】输入：`.modeling-state/eval_answers.json` 与原始资料；"
        "输出：查原文构造完整标准 `references`（逐题含 `id` 与非空 `reference`），调用 `modeling_grade_answers(references=...)` "
        "使 `.modeling-state/eval_report.json` 中 `ungraded == 0`。"
    ),
}

_NON_STANDARD_NAME_ALIASES = (
    "object_name",
    "rule_name",
    "operation_name",
    "metric_name",
    "entity_name",
    "title",
    "label",
    "display_name",
)
_NON_STANDARD_TABLE_ALIASES = ("source_table", "table_name", "table", "physical_table")
_JSON_PATH_RE = re.compile(r"([A-Za-z]:[\\/][^\s\"'<>|]+?\.json|(?:\.?\.?[\\/])?[\w./\\-]+?\.json)")


def _non_empty_str(val: Any) -> bool:
    return isinstance(val, str) and bool(val.strip())


def detect_handoff_contract_kind(raw_path: str, *, member: str = "") -> str | None:
    """Identify which inter-expert handoff contract a JSON file path corresponds to."""
    name = Path(str(raw_path or "").replace("\\", "/")).name.lower()
    if not name.endswith(".json"):
        return None
    if name in ("metadata.json", "state.json", "manifest.json", "session_assets.json", "progress.json"):
        return None
    if "blueprint" in name:
        return "blueprint"
    if "data_explor" in name or "data-explor" in name or "data_explore" in name:
        return "data_exploration_report"
    if "spec_read" in name or "spec-read" in name or "spec_report" in name:
        return "spec_reading_report"
    if "compute_report" in name or "compute-report" in name:
        return "compute_report"
    if "review_report" in name or "review-report" in name or "audit_report" in name or "audit-report" in name:
        return "review_report"
    if ("reference" in name or "eval_ref" in name) and member in ("result_verifier", ""):
        return "eval_references"
    return None


def validate_data_exploration_report(
    payload: Any,
    *,
    expected_tables: set[str] | list[str] | None = None,
) -> list[str]:
    errors: list[str] = []
    if not isinstance(payload, dict):
        return ["顶层必须是 JSON 对象（dict）。"]
    if not _non_empty_str(payload.get("summary")):
        errors.append("缺少非空字符串字段 `summary`（探查总结）。")
    tables = payload.get("tables")
    if not isinstance(tables, list):
        errors.append("缺少列表字段 `tables`。")
    else:
        exp = {str(t).strip() for t in (expected_tables or []) if str(t).strip()}
        if exp and not tables:
            errors.append(f"当前工作区共有 {len(exp)} 张数据表，但 `tables` 为空；请逐表核查后填写。")
        seen_names: set[str] = set()
        for idx, item in enumerate(tables):
            if not isinstance(item, dict):
                errors.append(f"tables[{idx}] 必须是对象（dict）。")
                continue
            tname = str(item.get("table_name") or "").strip()
            if not tname:
                alias = next((k for k in ("name", "table", "physical_table") if _non_empty_str(item.get(k))), None)
                if alias:
                    errors.append(f"tables[{idx}] 使用了非标准字段 `{alias}`，请改为标准字段 `table_name`。")
                else:
                    errors.append(f"tables[{idx}] 缺少非空字段 `table_name`。")
            else:
                seen_names.add(tname)
            cols = item.get("columns")
            col_cnt = item.get("column_count")
            if not isinstance(cols, list) and not isinstance(col_cnt, int):
                errors.append(f"tables[{idx}] 必须提供 `columns`（列名列表）或 `column_count`（整数）。")
            if "row_count" not in item or not isinstance(item.get("row_count"), int):
                errors.append(f"tables[{idx}] 缺少整数类型字段 `row_count`。")
        if exp and seen_names:
            exp_lower = {e.lower() for e in exp}
            matched = sum(1 for n in seen_names if n.lower() in exp_lower)
            if matched == 0:
                errors.append(
                    f"tables 中的 table_name 与工作区真实表名（{', '.join(sorted(exp)[:5])}...）无一匹配，请核实真实表名。"
                )
    if "relationships" not in payload or not isinstance(payload.get("relationships"), list):
        errors.append("缺少列表字段 `relationships`（无跨表关联时填 `[]`）。")
    if "issues" not in payload or not isinstance(payload.get("issues"), list):
        errors.append("缺少列表字段 `issues`（无异常时填 `[]`）。")
    return errors


def validate_spec_reading_report(
    payload: Any,
    *,
    has_documents: bool = True,
) -> list[str]:
    errors: list[str] = []
    if not isinstance(payload, dict):
        return ["顶层必须是 JSON 对象（dict）。"]
    if not _non_empty_str(payload.get("summary")):
        errors.append("缺少非空字符串字段 `summary`（研读总结）。")
    docs = payload.get("documents")
    if not isinstance(docs, list) or (has_documents and not docs):
        errors.append("缺少非空列表字段 `documents`（已研读的文档文件名列表）。")
    rules = payload.get("rules")
    if not isinstance(rules, list):
        errors.append("缺少列表字段 `rules`。")
    else:
        if has_documents and not rules:
            errors.append("当前工作区存在业务文档，但 `rules` 为空；请提炼核心业务规则与数值门槛。")
        for idx, item in enumerate(rules):
            if not isinstance(item, dict):
                errors.append(f"rules[{idx}] 必须是对象（dict）。")
                continue
            if not _non_empty_str(item.get("name")):
                alias = next((k for k in ("rule_name", "title", "rule_title", "rule_id") if _non_empty_str(item.get(k))), None)
                if alias:
                    errors.append(f"rules[{idx}] 使用了非标准字段 `{alias}`，请改为标准字段 `name`。")
                else:
                    errors.append(f"rules[{idx}] 缺少非空字段 `name`。")
            if not _non_empty_str(item.get("summary")):
                alias = next((k for k in ("description", "rule_desc", "desc", "content") if _non_empty_str(item.get(k))), None)
                if alias:
                    errors.append(f"rules[{idx}] 使用了非标准字段 `{alias}`，请改为标准字段 `summary`。")
                else:
                    errors.append(f"rules[{idx}] 缺少非空字段 `summary`。")
            sl = item.get("source_lines")
            if not (isinstance(sl, list) and sl) and not _non_empty_str(sl):
                errors.append(f'rules[{idx}] 缺少原文行号引用字段 `source_lines`（如 `["L10-L25"]`）。')
    if "ambiguities" not in payload or not isinstance(payload.get("ambiguities"), list):
        errors.append("缺少列表字段 `ambiguities`（无歧义时填 `[]`）。")
    return errors


def validate_blueprint_payload(
    payload: Any,
    *,
    known_tables: set[str] | list[str] | None = None,
    has_documents: bool = False,
    strict: bool = True,
) -> list[str]:
    """Validate blueprint.json / modeling_submit_blueprint payload strictly."""
    errors: list[str] = []
    if not isinstance(payload, dict):
        return ["蓝图顶层必须是 JSON 对象（dict）。"]
    if not _non_empty_str(payload.get("model_name")):
        errors.append("缺少非空字符串字段 `model_name`。")
    if not _non_empty_str(payload.get("boundary_text")):
        errors.append("缺少非空字符串字段 `boundary_text`（建模范围与边界说明）。")

    known_lower = {str(t).strip().lower(): str(t).strip() for t in (known_tables or []) if str(t).strip()}

    objs = payload.get("objects")
    if not isinstance(objs, list) or not objs:
        errors.append("`objects` 必须是非空列表，列出核心业务对象与物理表对象。")

    for section in ("objects", "operations", "rules", "metrics"):
        items = payload.get(section)
        if items is None:
            if section == "objects":
                continue
            errors.append(f"缺少列表字段 `{section}`（无此类别时填 `[]`）。")
            continue
        if not isinstance(items, list):
            errors.append(f"`{section}` 必须是列表（list）。")
            continue
        if section == "rules" and has_documents and not items:
            errors.append("当前资料包含业务文档，但 `rules` 为空；请提炼归并后的核心主题规则。")
        for idx, it in enumerate(items):
            if not isinstance(it, dict):
                errors.append(f"{section}[{idx}] 必须是对象（dict），包含 `name` 和 `summary`。")
                continue
            if not _non_empty_str(it.get("name")):
                bad_k = next((k for k in _NON_STANDARD_NAME_ALIASES if _non_empty_str(it.get(k))), None)
                if bad_k:
                    errors.append(f"{section}[{idx}] 使用了非标准字段 `{bad_k}`，请改为标准字段 `name`。")
                else:
                    errors.append(f"{section}[{idx}] 缺少非空标准字段 `name`。")
            if strict and not _non_empty_str(it.get("summary")):
                bad_d = next((k for k in ("description", "desc", "detail") if _non_empty_str(it.get(k))), None)
                if bad_d:
                    errors.append(f"{section}[{idx}] 使用了非标准字段 `{bad_d}`，请改为标准字段 `summary`。")
                else:
                    errors.append(f"{section}[{idx}] 缺少非空标准字段 `summary`。")
            if section == "objects":
                ds = str(it.get("data_source") or "").strip()
                if strict and not ds:
                    bad_t = next((k for k in _NON_STANDARD_TABLE_ALIASES if _non_empty_str(it.get(k))), None)
                    if bad_t:
                        errors.append(f"objects[{idx}] 使用了非标准字段 `{bad_t}`，请改为标准字段 `data_source`。")
                if ds and known_lower:
                    parts = [p.strip().split(".", 1)[0].strip() for p in re.split(r"[+,，、]", ds) if p.strip()]
                    if parts and not any(p.lower() in known_lower for p in parts):
                        if re.fullmatch(r"[A-Za-z0-9_.\-+, ]+", ds):
                            errors.append(
                                f"objects[{idx}].data_source=`{ds}` 未匹配到 snapshot.sqlite 中的真实物理表名。"
                            )
            if len(errors) >= 12:
                errors.append("（其余同类格式错误已省略，请按标准模板整体重写）")
                return errors
    return errors


def validate_compute_report(payload: Any) -> list[str]:
    errors: list[str] = []
    if not isinstance(payload, dict):
        return ["顶层必须是 JSON 对象（dict）。"]
    status = str(payload.get("status") or "").strip().lower()
    if status not in ("completed", "not_applicable"):
        errors.append('`status` 必须是 `"completed"` 或 `"not_applicable"`。')
    if not _non_empty_str(payload.get("summary")):
        errors.append("缺少非空字符串字段 `summary`。")
    if status == "completed":
        units = payload.get("units")
        if not isinstance(units, list) or not units:
            errors.append('当 `status="completed"` 时，`units` 必须是非空列表。')
        else:
            for idx, u in enumerate(units):
                if not isinstance(u, dict) or not _non_empty_str(u.get("unit_name") or u.get("name")):
                    errors.append(f"units[{idx}] 必须包含非空 `unit_name`。")
    elif status == "not_applicable":
        if not _non_empty_str(payload.get("reason") or payload.get("summary")):
            errors.append('当 `status="not_applicable"` 时，必须提供非空 `reason` 说明为何无定量计算需求。')
    return errors


def validate_review_report(
    payload: Any,
    *,
    verify_report: dict[str, Any] | None = None,
) -> list[str]:
    errors: list[str] = []
    if not isinstance(payload, dict):
        return ["顶层必须是 JSON 对象（dict）。"]
    verdict = str(payload.get("verdict") or "").strip().lower()
    if verdict not in ("pass", "fail"):
        errors.append('`verdict` 必须是 `"pass"` 或 `"fail"`。')
    if not isinstance(payload.get("verify_ok"), bool):
        errors.append("缺少布尔字段 `verify_ok`（true / false）。")
    if not isinstance(payload.get("error_count"), int):
        errors.append("缺少整数字段 `error_count`。")
    if not isinstance(payload.get("warning_count"), int):
        errors.append("缺少整数字段 `warning_count`。")
    if not _non_empty_str(payload.get("summary")):
        errors.append("缺少非空字符串字段 `summary`。")
    if "issues" not in payload or not isinstance(payload.get("issues"), list):
        errors.append("缺少列表字段 `issues`（无问题时填 `[]`）。")
    if isinstance(verify_report, dict):
        actual_ok = bool(verify_report.get("ok"))
        actual_err = int(verify_report.get("error_count") or 0)
        if (not actual_ok or actual_err > 0) and (verdict == "pass" or payload.get("verify_ok") is True):
            errors.append(
                f"实际 `modeling_run_verify` 结果为未通过（ok={actual_ok}, error_count={actual_err}），"
                '严禁在 `review_report.json` 中汇报 `verdict="pass"` 或 `verify_ok=true`！'
            )
    return errors


def validate_eval_cases_payload(cases: Any) -> list[str]:
    if not isinstance(cases, list) or not cases:
        return ["`cases` 必须是非空列表，每项至少包含 `id` 和非空 `question`。"]
    errors: list[str] = []
    for idx, c in enumerate(cases):
        if isinstance(c, str) and c.strip():
            continue
        if not isinstance(c, dict):
            errors.append(f"cases[{idx}] 必须是包含 `id` 与 `question` 的对象。")
            continue
        if not _non_empty_str(c.get("question") or c.get("prompt") or c.get("query")):
            errors.append(f"cases[{idx}] 缺少非空 `question` 字段。")
    return errors


def validate_eval_answers_artifact(payload: Any) -> list[str]:
    if not isinstance(payload, dict):
        return ["`.modeling-state/eval_answers.json` 格式异常（顶层不是 JSON 对象）。"]
    answers = payload.get("answers")
    if not isinstance(answers, list) or not answers:
        return ["`.modeling-state/eval_answers.json` 中 `answers` 为空，请先调用 `modeling_batch_answer_cases` 完成盲测作答。"]
    empty_ids = [
        str(a.get("id") or f"#{i}")
        for i, a in enumerate(answers)
        if not isinstance(a, dict) or (not _non_empty_str(a.get("answer")) and a.get("output") is None)
    ]
    if empty_ids:
        return [f"盲测答卷存在空答案题目：{', '.join(empty_ids[:5])}，请重新执行 `modeling_batch_answer_cases`。"]
    return []


def validate_eval_references_payload(
    references: Any,
    *,
    answers: list[dict[str, Any]] | None = None,
) -> list[str]:
    """Validate references passed to modeling_grade_answers or written to eval_references.json."""
    parsed_map: dict[str, str] = {}
    errors: list[str] = []
    if isinstance(references, dict):
        if "references" in references and isinstance(references["references"], (dict, list)):
            return validate_eval_references_payload(references["references"], answers=answers)
        for k, v in references.items():
            ref_txt = v.get("reference") if isinstance(v, dict) else v
            if _non_empty_str(ref_txt) or (isinstance(v, dict) and isinstance(v.get("expected"), dict) and v.get("expected")):
                parsed_map[str(k).strip()] = str(ref_txt or "<expected>").strip()
            else:
                errors.append(f"references[{k!r}] 缺少非空参考答案文本。")
    elif isinstance(references, list):
        if not references:
            errors.append("`references` 列表不能为空。")
        for idx, item in enumerate(references):
            if not isinstance(item, dict):
                errors.append(f"references[{idx}] 必须是对象（含 `id`/`question` 与 `reference`）。")
                continue
            key = str(item.get("id") or item.get("case_id") or item.get("question") or "").strip()
            ref_txt = item.get("reference") or item.get("expected_answer") or item.get("gold")
            has_expected = isinstance(item.get("expected"), dict) and bool(item.get("expected"))
            if not key:
                errors.append(f"references[{idx}] 缺少 `id` 或 `question` 匹配键。")
            if not _non_empty_str(ref_txt) and not has_expected:
                errors.append(f"references[{idx}]（{key or idx}）缺少非空标准参考答案 `reference`。")
            elif key:
                parsed_map[key] = str(ref_txt or "<expected>").strip()
    else:
        errors.append("`references` 必须是非空字典或对象列表（每项含 `id` 与 `reference`）。")

    if not errors and answers:
        missing: list[str] = []
        for a in answers:
            if not isinstance(a, dict):
                continue
            if _non_empty_str(a.get("reference")) or (isinstance(a.get("expected"), dict) and a.get("expected")):
                continue
            aid = str(a.get("id") or "").strip()
            aq = str(a.get("question") or "").strip()
            if aid not in parsed_map and aq not in parsed_map:
                missing.append(aid or aq[:20] or "?")
        if missing:
            errors.append(
                f"以下盲测题尚未提供标准参考答案（将导致 ungraded）：{', '.join(missing[:8])}。"
                "请先查阅原始资料补全所有题目的 `reference` 后再评分。"
            )
    return errors


def validate_eval_report_artifact(payload: Any) -> list[str]:
    if not isinstance(payload, dict):
        return ["`.modeling-state/eval_report.json` 格式异常（顶层不是 JSON 对象）。"]
    cases = payload.get("cases")
    total = int(payload.get("total") or (len(cases) if isinstance(cases, list) else 0))
    if total <= 0:
        return ["`.modeling-state/eval_report.json` 中评测题目数为 0，尚未完成独立评卷。"]
    ungraded = int(payload.get("ungraded") or 0)
    if ungraded == 0 and isinstance(cases, list):
        ungraded = sum(1 for c in cases if isinstance(c, dict) and str(c.get("verdict") or "") == "ungraded")
    if ungraded > 0:
        return [
            f"`.modeling-state/eval_report.json` 存在 {ungraded}/{total} 道 `ungraded`（缺参考答案未评分）题目。"
            "请查阅原始资料构造全部题目的标准 `references`，重新调用 `modeling_grade_answers(references=...)` 完成真评分！"
        ]
    return []


def find_latest_handoff_json(
    search_dirs: list[Path],
    kind: str,
    *,
    summary_text: str = "",
) -> Path | None:
    """Locate the most recent handoff JSON file for a contract kind."""
    if summary_text:
        for m in _JSON_PATH_RE.findall(summary_text):
            cand = Path(m.strip().strip("`'\"()[]"))
            if cand.is_file():
                detected = detect_handoff_contract_kind(str(cand))
                if detected == kind or cand.name.lower() == CANONICAL_FILES.get(kind, "").lower():
                    return cand
            for base in search_dirs:
                rel_cand = (base / m.strip().strip("`'\"()[]")).resolve()
                if rel_cand.is_file():
                    detected = detect_handoff_contract_kind(str(rel_cand))
                    if detected == kind or rel_cand.name.lower() == CANONICAL_FILES.get(kind, "").lower():
                        return rel_cand

    canonical_name = CANONICAL_FILES.get(kind, "").lower()
    exact_hits: list[Path] = []
    fuzzy_hits: list[Path] = []
    for root in search_dirs:
        if not root or not root.is_dir():
            continue
        try:
            for p in root.rglob("*.json"):
                if not p.is_file():
                    continue
                low = p.name.lower()
                if canonical_name and low == canonical_name:
                    exact_hits.append(p)
                elif detect_handoff_contract_kind(str(p)) == kind:
                    fuzzy_hits.append(p)
        except Exception:
            continue
    pool = exact_hits or fuzzy_hits
    if not pool:
        return None
    pool.sort(key=lambda x: x.stat().st_mtime, reverse=True)
    return pool[0]


def format_contract_rejection(
    contract_kind: str,
    errors: list[str],
    *,
    file_hint: str = "",
) -> str:
    """Format an actionable Chinese rejection message that makes the expert regenerate cleanly."""
    canonical = CANONICAL_FILES.get(contract_kind, contract_kind)
    head = f"CONTRACT_VALIDATION_FAILED：契约 `{canonical}` 格式校验未通过（共 {len(errors)} 处问题）"
    if file_hint:
        head += f" [文件：{file_hint}]"
    bullets = "\n".join(f"  {i}. {e}" for i, e in enumerate(errors, 1))
    tpl = CONTRACT_TEMPLATES.get(contract_kind, "")
    tail = (
        f"\n请严格按以下标准 JSON 契约重新生成 `{canonical}` 后再提交/完成任务：\n```json\n{tpl}\n```"
        if tpl
        else "\n请修正上述问题后重新提交/完成任务。"
    )
    return f"{head}：\n{bullets}{tail}"
