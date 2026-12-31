"""4-group least-privilege local FastMCP server for Modeling Studio.

Groups (27 distinct tools across 4 role-scoped servers; ``modeling_get_status``
is exposed on both ``modeling-admin`` and ``modeling-consume`` because no expert
mounts both servers):
- ``modeling-admin``    (8): leader-only status + one-shot source prep + HITL blueprint/experience/publish
- ``modeling-author``   (8): sole model-write authority (generate, write, heal, ABox, compute, diff, flywheel)
- ``modeling-evidence`` (4): read-only source citations + independent verify + independent grading
- ``modeling-consume``  (8): strict read-only model consumption & snapshot query (never touches raw sources)

Supports both:
- ``streamable-http``: single in-process Starlette + Uvicorn server mounting ``/mcp/{admin,author,evidence,consume}``
- ``stdio``: ``python -m mcp.server --group <admin|author|evidence|consume>``
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import socket
from typing import Any

from fastmcp import FastMCP

from jiuwenswarm.extensions.modeling_studio.backend import engine

logger = logging.getLogger(__name__)


def _sid(session_id: str | None) -> str:
    s = str(session_id or "").strip()
    if s:
        return s
    try:
        from openjiuwen.agent_teams.context import get_session_id as get_team_session_id

        ctx_sid = (get_team_session_id() or "").strip()
        if ctx_sid:
            return ctx_sid
    except Exception:
        pass
    return "default"


admin_mcp = FastMCP("modeling-admin")
author_mcp = FastMCP("modeling-author")
evidence_mcp = FastMCP("modeling-evidence")
consume_mcp = FastMCP("modeling-consume")

MCP_GROUPS: dict[str, FastMCP] = {
    "admin": admin_mcp,
    "author": author_mcp,
    "evidence": evidence_mcp,
    "consume": consume_mcp,
}

MCP_SERVER_NAMES: dict[str, str] = {
    "admin": "modeling-admin",
    "author": "modeling-author",
    "evidence": "modeling-evidence",
    "consume": "modeling-consume",
}


async def _get_status_payload(session_id: str = "") -> dict[str, Any]:
    sid = _sid(session_id)
    st = await asyncio.to_thread(engine.get_session_state, sid)
    return {
        "ok": True,
        "session_id": sid,
        "model_name": st.get("model_name"),
        "target_version": st.get("target_version"),
        "workspace_dir": st.get("workspace_dir"),
        "workspace_facts": st.get("workspace_facts"),
        "analysis": st.get("analysis"),
        "has_blueprint": bool(st.get("blueprint")),
        "has_symbol_table": bool(st.get("symbol_table")),
        "evaluation_summary": (
            {
                "ok": (st.get("evaluation") or {}).get("ok"),
                "headline": (st.get("evaluation") or {}).get("headline"),
                "failing_files": (st.get("evaluation") or {}).get("failing_files"),
                "needs_reverify": (st.get("evaluation") or {}).get("needs_reverify", False),
            }
            if st.get("evaluation")
            else None
        ),
        "published": st.get("published"),
    }


# =========================================================================
# Group 1: modeling-admin (8 tools — leader status + one-shot prep + governance)
# =========================================================================


@admin_mcp.tool(name="modeling_get_status")
async def modeling_admin_get_status(session_id: str = "") -> dict[str, Any]:
    """获取当前工作区的客观事实（资料/数据表/条目/实例/计算步骤数量、校验与发布状态）。"""
    return await _get_status_payload(session_id)


@admin_mcp.tool(name="modeling_prepare_sources")
async def modeling_prepare_sources(
    session_id: str = "",
    file_paths: list[str] | None = None,
    task_goal: str = "",
    classify: bool = True,
    max_workers: int = 8,
    force: bool = False,
) -> dict[str, Any]:
    """解析上传资料、构建只读数据副本并可选执行 4 类资料分类（按文件哈希幂等缓存，未变动直接秒返）。"""
    return await asyncio.to_thread(
        engine.prepare_session_sources,
        _sid(session_id),
        file_paths=file_paths,
        task_goal=task_goal,
        classify=classify,
        max_workers=max_workers,
        force=force,
    )


@admin_mcp.tool(name="modeling_map_extract_chunks")
async def modeling_map_extract_chunks(
    session_id: str = "",
    scope_brief: str = "",
    chunk_ids: list[str] | None = None,
    include_dossiers: bool = False,
    max_workers: int = 12,
    force: bool = False,
) -> dict[str, Any]:
    """并行逐段提取全部有效段落中的业务条目、规则、指标与原文行号（资料未变动时自动复用缓存）。"""
    return await asyncio.to_thread(
        engine.run_stage1_map_extract,
        _sid(session_id),
        scope_brief=scope_brief,
        chunk_ids=chunk_ids,
        include_dossiers=include_dossiers,
        max_workers=max_workers,
        force=force,
    )




def _coerce_dict(val: dict[str, Any] | str | None, field_name: str = "params") -> dict[str, Any] | None:
    if val is None or isinstance(val, dict):
        return val
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return {}
        import json as _json
        try:
            parsed = _json.loads(s)
        except Exception as exc:
            raise ValueError(f"{field_name} 不是合法的 JSON 对象: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ValueError(f"{field_name} 必须是 JSON 对象 (dict)，当前为 {type(parsed).__name__}")
        return parsed
    raise ValueError(f"{field_name} 必须是 dict，当前为 {type(val).__name__}")


def _coerce_list(val: list[Any] | str | None, field_name: str = "items") -> list[Any] | None:
    if val is None or isinstance(val, list):
        return val
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return []
        import json as _json
        try:
            parsed = _json.loads(s)
        except Exception as exc:
            raise ValueError(f"{field_name} 不是合法的 JSON 数组: {exc}") from exc
        if not isinstance(parsed, list):
            raise ValueError(f"{field_name} 必须是 JSON 数组 (list)，当前为 {type(parsed).__name__}")
        return parsed
    raise ValueError(f"{field_name} 必须是 list，当前为 {type(val).__name__}")


def _coerce_dict_or_list(val: dict[str, Any] | list[Any] | str | None, field_name: str = "references") -> dict[str, Any] | list[Any] | None:
    if val is None or isinstance(val, (dict, list)):
        return val
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        import json as _json
        try:
            parsed = _json.loads(s)
        except Exception as exc:
            raise ValueError(f"{field_name} 不是合法的 JSON 对象或数组: {exc}") from exc
        if not isinstance(parsed, (dict, list)):
            raise ValueError(f"{field_name} 必须是 dict 或 list，当前为 {type(parsed).__name__}")
        return parsed
    raise ValueError(f"{field_name} 必须是 dict 或 list，当前为 {type(val).__name__}")


def _load_blueprint_file_payload(blueprint_file: str) -> dict[str, Any]:
    """Load a blueprint JSON file (or ```json fenced block inside a Markdown file)."""
    import json as _json
    import re as _re
    from pathlib import Path as _Path

    raw_path = str(blueprint_file or "").strip()
    if not raw_path:
        return {}
    p = _Path(raw_path)
    if not p.is_file():
        raise FileNotFoundError(f"blueprint_file 不存在: {raw_path}")
    text = p.read_text(encoding="utf-8")
    try:
        data = _json.loads(text)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    for m in _re.finditer(r"```(?:json)?\s*([\s\S]*?)```", text, flags=_re.IGNORECASE):
        try:
            data = _json.loads(m.group(1).strip())
            if isinstance(data, dict) and any(k in data for k in ("objects", "operations", "rules", "metrics")):
                return data
        except Exception:
            continue
    raise ValueError(f"无法从 blueprint_file 解析出包含 objects/operations/rules/metrics 的 JSON 对象: {raw_path}")


@admin_mcp.tool(name="modeling_submit_blueprint")
async def modeling_submit_blueprint(
    session_id: str = "",
    model_name: str = "",
    boundary_text: str = "",
    segmentation_mode: str = "",
    segmentation_options: list[dict[str, Any]] | str | None = None,
    objects: list[dict[str, Any]] | str | None = None,
    operations: list[dict[str, Any]] | str | None = None,
    rules: list[dict[str, Any]] | str | None = None,
    metrics: list[dict[str, Any]] | str | None = None,
    consultation_summary: str = "",
    consultation_messages: list[dict[str, Any]] | str | None = None,
    flow_stages: list[dict[str, Any]] | str | None = None,
    blueprint_file: str = "",
) -> dict[str, Any]:
    """提交专家会诊记录与待确认建模方案，并输出《建模方案确认卡》等待用户确认。

    提示：为避免超大 JSON 参数被截断，每个对象只需传精简字段（name、summary、可选 tables 列表），
    或由架构师把完整蓝图 JSON 写入文件后通过 blueprint_file 路径传入。objects 不能为空。
    """
    file_data: dict[str, Any] = {}
    if str(blueprint_file or "").strip():
        try:
            file_data = _load_blueprint_file_payload(blueprint_file)
        except Exception as exc:
            return {"ok": False, "error": f"读取 blueprint_file 失败: {exc}"}

    try:
        c_seg = _coerce_list(segmentation_options, "segmentation_options")
        c_obj = _coerce_list(objects, "objects")
        c_ops = _coerce_list(operations, "operations")
        c_rules = _coerce_list(rules, "rules")
        c_metrics = _coerce_list(metrics, "metrics")
        c_msgs = _coerce_list(consultation_messages, "consultation_messages")
        c_flow = _coerce_list(flow_stages, "flow_stages")
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}

    eff_objects = c_obj or file_data.get("objects") or []
    eff_operations = c_ops or file_data.get("operations") or []
    eff_rules = c_rules or file_data.get("rules") or []
    eff_metrics = c_metrics or file_data.get("metrics") or []
    segmentation_options = c_seg
    consultation_messages = c_msgs
    flow_stages = c_flow
    if not eff_objects and not eff_operations and not eff_rules and not eff_metrics:
        return {
            "ok": False,
            "error": (
                "蓝图不能为空：请传入非空的 objects（每个对象只需 name、summary 及可选 tables 列表）"
                "以及 operations/rules/metrics，或传入包含蓝图 JSON 的 blueprint_file 文件路径。"
            ),
        }

    proposal = {
        "model_name": model_name or file_data.get("model_name") or "",
        "boundary_text": boundary_text or file_data.get("boundary_text") or "",
        "segmentation_mode": segmentation_mode or file_data.get("segmentation_mode") or "",
        "segmentation_options": segmentation_options or file_data.get("segmentation_options") or [],
        "objects": eff_objects,
        "operations": eff_operations,
        "rules": eff_rules,
        "metrics": eff_metrics,
        "consultation_summary": consultation_summary or file_data.get("consultation_summary") or "",
        "consultation_messages": consultation_messages or file_data.get("consultation_messages") or [],
        "flow_stages": flow_stages or file_data.get("flow_stages") or [],
    }
    return await asyncio.to_thread(engine.submit_blueprint_proposal, _sid(session_id), proposal)


@admin_mcp.tool(name="modeling_confirm_blueprint")
async def modeling_confirm_blueprint(
    session_id: str = "",
    model_name: str | None = None,
    boundary_text: str | None = None,
    segmentation_mode: str | None = None,
    objects: list[dict[str, Any]] | str | None = None,
    operations: list[dict[str, Any]] | str | None = None,
    rules: list[dict[str, Any]] | str | None = None,
    metrics: list[dict[str, Any]] | str | None = None,
) -> dict[str, Any]:
    """用户确认建模方案后锁定术语表（.modeling-state/symbol_table.json）。"""
    try:
        c_objects = _coerce_list(objects, "objects")
        c_operations = _coerce_list(operations, "operations")
        c_rules = _coerce_list(rules, "rules")
        c_metrics = _coerce_list(metrics, "metrics")
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    return await asyncio.to_thread(
        engine.confirm_and_freeze_blueprint,
        _sid(session_id),
        model_name=model_name,
        boundary_text=boundary_text,
        segmentation_mode=segmentation_mode,
        objects=c_objects,
        operations=c_operations,
        rules=c_rules,
        metrics=c_metrics,
    )


@admin_mcp.tool(name="modeling_submit_experience")
async def modeling_submit_experience(
    session_id: str = "",
    cards: list[dict[str, Any]] | None = None,
    forbidden_case_tokens: list[str] | None = None,
    approver: str = "业务专家",
    intro: str = "",
) -> dict[str, Any]:
    """提交一线业务经验做脱敏与防作弊校验，生成人工签批确认卡。"""
    return await asyncio.to_thread(
        engine.submit_experience_cards,
        _sid(session_id),
        cards or [],
        forbidden_case_tokens=forbidden_case_tokens,
        approver=approver,
        intro=intro,
    )


@admin_mcp.tool(name="modeling_commit_experience")
async def modeling_commit_experience(
    session_id: str = "",
    decisions: dict[str, str] | str | None = None,
    approver: str = "业务专家",
    revisions: dict[str, str] | str | None = None,
) -> dict[str, Any]:
    """将人工签批通过的脱敏经验写入 instances/experiences.jsonl。"""
    try:
        c_decisions = _coerce_dict(decisions, "decisions") or {}
        c_revisions = _coerce_dict(revisions, "revisions")
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    st = await asyncio.to_thread(
        engine.commit_experience_decisions,
        _sid(session_id),
        c_decisions,
        approver,
        c_revisions,
    )
    return {
        "ok": True,
        "commit_receipt": (st.get("experience_review") or {}).get("commit_receipt"),
        "workspace_facts": st.get("workspace_facts"),
    }


@admin_mcp.tool(name="modeling_publish_version")
async def modeling_publish_version(
    session_id: str = "",
    action: str = "publish",
    version: str | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """归档发布不可变模型快照到 releases/<version>/，或重置当前草稿状态（action="discard"）。"""
    try:
        st = await asyncio.to_thread(
            engine.publish_or_discard_model,
            _sid(session_id),
            action,
            version=version,
            force=force,
        )
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    return {
        "ok": True,
        "published": st.get("published"),
        "workspace_facts": st.get("workspace_facts"),
    }


# =========================================================================
# Group 2: modeling-author (8 tools — sole model-write authority)
# =========================================================================


@author_mcp.tool(name="modeling_write_artifact")
async def modeling_write_artifact(
    session_id: str = "",
    rel_path: str = "",
    content: str = "",
) -> dict[str, Any]:
    """写入或更新工作区模型文件，自动执行工作区边界校验、单文件快检与 diff 记录。"""
    return await asyncio.to_thread(engine.write_modeling_artifact, _sid(session_id), rel_path, content)


@author_mcp.tool(name="modeling_batch_generate_artifacts")
async def modeling_batch_generate_artifacts(
    session_id: str = "",
    max_workers: int = 12,
) -> dict[str, Any]:
    """并行批量生成全部业务对象、操作、规则与指标 Markdown 产物。"""
    return await asyncio.to_thread(
        engine.run_stage2_batch_generate, _sid(session_id), max_workers=max_workers
    )


@author_mcp.tool(name="modeling_extract_abox_instances")
async def modeling_extract_abox_instances(
    session_id: str = "",
    concurrency: int = 8,
    disambiguate_passes: int = 2,
    item_type_name: str | None = None,
    context_type_name: str | None = None,
) -> dict[str, Any]:
    """从清单类资料并行提取结构化业务实例、执行 2 轮重复归并并建立只读检索索引。"""
    return await asyncio.to_thread(
        engine.run_stage2_extract_abox,
        _sid(session_id),
        concurrency=concurrency,
        disambiguate_passes=disambiguate_passes,
        item_type_name=item_type_name,
        context_type_name=context_type_name,
    )


@author_mcp.tool(name="modeling_plan_compute_modules")
async def modeling_plan_compute_modules(
    session_id: str = "",
    nodes: dict[str, str] | str | None = None,
    edges: list[list[str]] | str | None = None,
    sink_entities: list[str] | str | None = None,
    primary_edges_only: bool = True,
    target_node_ids: list[str] | str | None = None,
) -> dict[str, Any]:
    """按依赖关系（Tarjan SCC + 拓扑分层）拆解计算步骤计划。"""
    try:
        c_nodes = _coerce_dict(nodes, "nodes")
        c_edges = _coerce_list(edges, "edges")
        c_sinks = _coerce_list(sink_entities, "sink_entities")
        c_targets = _coerce_list(target_node_ids, "target_node_ids")
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    norm_edges = (
        [(str(e[0]), str(e[1])) for e in c_edges if isinstance(e, list) and len(e) >= 2]
        if isinstance(c_edges, list)
        else None
    )
    return await asyncio.to_thread(
        engine.plan_session_compute_modules,
        _sid(session_id),
        nodes=c_nodes,
        edges=norm_edges,
        sink_entities=c_sinks,
        primary_edges_only=primary_edges_only,
        target_node_ids=c_targets,
    )


@author_mcp.tool(name="modeling_generate_compute_unit")
async def modeling_generate_compute_unit(
    session_id: str = "",
    unit_name: str = "primary_solver",
    smoke_params: dict[str, Any] | str | None = None,
    extra_requirements: str = "",
    max_repair_rounds: int = 2,
) -> dict[str, Any]:
    """按计划生成 compute/<unit_name>/ 计算步骤并基于只读数据副本完成试算验真。"""
    try:
        c_smoke = _coerce_dict(smoke_params, "smoke_params")
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    return await asyncio.to_thread(
        engine.run_stage2_generate_compute_unit,
        _sid(session_id),
        unit_name=unit_name,
        smoke_params=c_smoke,
        extra_requirements=extra_requirements,
        max_repair_rounds=max_repair_rounds,
    )


@author_mcp.tool(name="modeling_batch_heal_artifacts")
async def modeling_batch_heal_artifacts(
    session_id: str = "",
    target_files: list[str] | None = None,
    max_workers: int = 12,
) -> dict[str, Any]:
    """按最近质检报错列表（或指定文件）并行批量修复本体文档并记录 diff。"""
    return await asyncio.to_thread(
        engine.run_stage3_batch_heal,
        _sid(session_id),
        target_files=target_files,
        max_workers=max_workers,
    )


@author_mcp.tool(name="modeling_apply_surgical_diff")
async def modeling_apply_surgical_diff(
    session_id: str = "",
    rel_path: str = "",
    patch_text: str = "",
    smoke_params: dict[str, Any] | None = None,
    forbidden_eval_tokens: list[str] | None = None,
) -> dict[str, Any]:
    """对单个模型或计算文件提交 <<<SEARCH/===/>>>REPLACE 局部补丁，自带 4 道防作弊与零回退硬门禁。"""
    return await asyncio.to_thread(
        engine.apply_stage5_surgical_diff,
        _sid(session_id),
        rel_path,
        patch_text,
        smoke_params=smoke_params,
        forbidden_eval_tokens=forbidden_eval_tokens,
    )


@author_mcp.tool(name="modeling_run_evolution_flywheel")
async def modeling_run_evolution_flywheel(
    session_id: str = "",
    cases: list[dict[str, Any]] | None = None,
    cases_file: str | None = None,
    track: str = "auto",
    unit_name: str = "",
    suite_name: str = "开发调优题集 (Dev)",
    max_passes: int = 2,
    attempts_per_stage: int = 2,
    max_rounds: int = 3,
    max_total_attempts: int = 16,
    target_stage_acc: float = 0.94,
    concurrency: int = 6,
    smoke_params: dict[str, Any] | None = None,
    forbidden_tokens: list[str] | None = None,
) -> dict[str, Any]:
    """在练习测试题（Dev）上运行双轨自动优化飞轮（计算类 / 问答实例类），不通过门禁自动回滚。"""
    return await asyncio.to_thread(
        engine.run_stage5_flywheel,
        _sid(session_id),
        cases=cases,
        cases_file=cases_file,
        track=track,
        unit_name=unit_name,
        suite_name=suite_name,
        max_passes=max_passes,
        attempts_per_stage=attempts_per_stage,
        max_rounds=max_rounds,
        max_total_attempts=max_total_attempts,
        target_stage_acc=target_stage_acc,
        concurrency=concurrency,
        smoke_params=smoke_params,
        forbidden_tokens=forbidden_tokens,
    )


# =========================================================================
# Group 3: modeling-evidence (4 tools — read-only citations & independent verify/grade)
# =========================================================================


@evidence_mcp.tool(name="modeling_read_chunk")
async def modeling_read_chunk(session_id: str = "", chunk_id: str = "") -> dict[str, Any]:
    """按 chunk_id 精读单个带 1-based 行号的原始文档段落。"""
    return await asyncio.to_thread(engine.read_chunk, _sid(session_id), chunk_id)


@evidence_mcp.tool(name="modeling_read_source_line")
async def modeling_read_source_line(
    session_id: str = "",
    file: str = "",
    line: int = 1,
    context: int = 12,
) -> dict[str, Any]:
    """按原文档路径与行号读取上下文，核对出处依据。"""
    return await asyncio.to_thread(engine.read_source_lines, file, line, context, _sid(session_id))


@evidence_mcp.tool(name="modeling_run_verify")
async def modeling_run_verify(session_id: str = "") -> dict[str, Any]:
    """对当前工作区执行全量只读规范校验（结构、术语表、表列名、原文行号、业务实例、计算试算与覆盖率）。"""
    return await asyncio.to_thread(engine.run_stage_verify, _sid(session_id))


@evidence_mcp.tool(name="modeling_grade_answers")
async def modeling_grade_answers(
    session_id: str = "",
    grader_mode: str = "auto",
    concurrency: int = 6,
    suite_name: str = "模型自测题集",
    references: dict[str, Any] | list[Any] | str | None = None,
    references_file: str | None = None,
) -> dict[str, Any]:
    """对知识消费专家落盘的作答执行独立确定性或盲评评分，刷新效果验证视图。

    重要：知识消费专家盲测作答时通常不含参考答案。请结果核验员先依据原始资料整理标准答案，
    并通过 references（按题号或题干映射的字典/列表）或 references_file（JSON 文件路径）传入，
    缺参考答案的题目会标记为 ungraded 而不会自动判满分。
    """
    try:
        c_refs = _coerce_dict_or_list(references, "references")
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    return await asyncio.to_thread(
        engine.run_grade_eval_answers,
        _sid(session_id),
        grader_mode=grader_mode,
        concurrency=concurrency,
        suite_name=suite_name,
        references=c_refs,
        references_file=references_file,
    )


# =========================================================================
# Group 4: modeling-consume (8 tools — strict read-only, zero raw source access)
# =========================================================================


@consume_mcp.tool(name="modeling_get_status")
async def modeling_get_status(session_id: str = "") -> dict[str, Any]:
    """获取当前工作区的客观事实（资料/数据表/条目/实例/计算步骤数量、校验与发布状态）。"""
    return await _get_status_payload(session_id)


@consume_mcp.tool(name="modeling_query_snapshot")
async def modeling_query_snapshot(
    session_id: str = "",
    sql: str = "",
    limit: int = 50,
) -> dict[str, Any]:
    """对已上传数据表落盘的只读 snapshot.sqlite 执行 SQL SELECT 查询（不含本体/规则/ABox表；查业务实例请用 modeling_query_abox，查规则请用 modeling_search_ontology）。"""
    return await asyncio.to_thread(engine.query_readonly_snapshot, _sid(session_id), sql, limit=limit)


@consume_mcp.tool(name="modeling_search_ontology")
async def modeling_search_ontology(
    session_id: str = "",
    query: str = "",
    kind: str | None = None,
    top_k: int = 6,
) -> dict[str, Any]:
    """仅在已建好的 ontology/ 内按关键词只读检索（绝不读取原始文档）。"""
    return await asyncio.to_thread(
        engine.search_ontology_readonly_session, _sid(session_id), query, kind=kind, top_k=top_k
    )


@consume_mcp.tool(name="modeling_query_abox")
async def modeling_query_abox(
    session_id: str = "",
    query: str = "",
    top_k: int = 6,
) -> dict[str, Any]:
    """只读检索业务实例、场景及主推/配套/排除关系。"""
    return await asyncio.to_thread(engine.query_abox_readonly, _sid(session_id), query, top_k=top_k)


@consume_mcp.tool(name="modeling_get_instances")
async def modeling_get_instances(
    session_id: str = "",
    ids: list[str] | None = None,
) -> dict[str, Any]:
    """按实例 ID 或名称批量获取业务实例完整属性与适用边界。"""
    return await asyncio.to_thread(engine.get_abox_instances_readonly, _sid(session_id), ids or [])


@consume_mcp.tool(name="modeling_run_compute_unit")
async def modeling_run_compute_unit(
    session_id: str = "",
    unit_name: str = "",
    params: dict[str, Any] | str | None = None,
) -> dict[str, Any]:
    """在只读沙箱中运行指定计算步骤并返回确定性计算结果（params 传单次试算的 JSON 对象）。"""
    try:
        c_params = _coerce_dict(params, "params") or {}
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    return await asyncio.to_thread(
        engine.run_compute_unit_session, _sid(session_id), unit_name=unit_name, params=c_params
    )


@consume_mcp.tool(name="modeling_ask_consumer")
async def modeling_ask_consumer(
    session_id: str = "",
    question: str = "",
    max_steps: int = 5,
) -> dict[str, Any]:
    """隔离只读单题试问（仅用已建好模型返回答案与引用依据）。"""
    return await asyncio.to_thread(
        engine.run_consumer_ask, _sid(session_id), question, max_steps=max_steps
    )


@consume_mcp.tool(name="modeling_batch_answer_cases")
async def modeling_batch_answer_cases(
    session_id: str = "",
    cases: list[dict[str, Any]] | str | None = None,
    cases_file: str | None = None,
    mode: str = "qa_agent",
    unit_name: str = "",
    concurrency: int = 6,
    max_steps: int = 5,
    use_cache: bool = True,
    only_failed_from_prev: bool = False,
) -> dict[str, Any]:
    """隔离只读并行作答整套测试题并落盘，交由结果核验员独立评分。"""
    try:
        c_cases = _coerce_list(cases, "cases")
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    return await asyncio.to_thread(
        engine.run_batch_answer_cases,
        _sid(session_id),
        cases=c_cases,
        cases_file=cases_file,
        mode=mode,
        unit_name=unit_name,
        concurrency=concurrency,
        max_steps=max_steps,
        use_cache=use_cache,
        only_failed_from_prev=only_failed_from_prev,
    )


# =========================================================================
# Streamable-HTTP Starlette ASGI App + Lifecycle Manager
# =========================================================================


def build_combined_http_app() -> Any:
    """Mount all 4 FastMCP instances under /mcp/{admin,author,evidence,consume} on one Starlette app."""
    from contextlib import AsyncExitStack, asynccontextmanager
    from starlette.applications import Starlette
    from starlette.responses import JSONResponse
    from starlette.routing import Mount, Route

    sub_apps = {
        slug: srv.http_app(path="/", stateless_http=True)
        for slug, srv in MCP_GROUPS.items()
    }

    @asynccontextmanager
    async def lifespan(_app: Any):
        async with AsyncExitStack() as stack:
            for sub in sub_apps.values():
                if hasattr(sub, "lifespan"):
                    await stack.enter_async_context(sub.lifespan(sub))
            yield

    async def health(_request: Any) -> JSONResponse:
        return JSONResponse({"ok": True, "groups": sorted(MCP_SERVER_NAMES.values())})

    routes = [
        Route("/health", health),
        *[Mount(f"/mcp/{slug}", app=sub) for slug, sub in sub_apps.items()],
    ]
    return Starlette(routes=routes, lifespan=lifespan)


class ModelingMCPServerManager:
    """In-process lifecycle controller for the 4-group Modeling Studio streamable-HTTP server."""

    def __init__(self, host: str = "127.0.0.1", port: int = 0) -> None:
        self.host = host
        self._requested_port = int(port)
        self.port: int = 0
        self._socket: socket.socket | None = None
        self._server: Any = None
        self._task: asyncio.Task[Any] | None = None

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done() and self.port > 0

    def endpoint_urls(self) -> dict[str, str]:
        if not self.port:
            return {}
        return {
            server_name: f"http://{self.host}:{self.port}/mcp/{slug}"
            for slug, server_name in MCP_SERVER_NAMES.items()
        }

    async def start(self) -> dict[str, str]:
        if self.is_running:
            return self.endpoint_urls()

        import uvicorn

        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((self.host, self._requested_port))
        sock.listen(64)
        sock.setblocking(False)
        self._socket = sock
        self.port = int(sock.getsockname()[1])

        app = build_combined_http_app()
        config = uvicorn.Config(
            app=app,
            host=self.host,
            port=self.port,
            log_level="warning",
            access_log=False,
        )
        server = uvicorn.Server(config)
        # Prevent uvicorn from installing signal handlers inside host Gateway loop
        server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
        self._server = server
        self._task = asyncio.create_task(server.serve(sockets=[sock]), name="modeling-studio-mcp-http")

        # Wait briefly until uvicorn marks started (or task errors)
        for _ in range(100):
            if server.started:
                break
            if self._task.done():
                exc = self._task.exception()
                if exc:
                    raise exc
                break
            await asyncio.sleep(0.02)

        logger.info("Modeling Studio MCP HTTP server listening on %s:%s", self.host, self.port)
        return self.endpoint_urls()

    async def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=3.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._task.cancel()
            except Exception as exc:  # noqa: BLE001
                logger.warning("Modeling MCP HTTP shutdown warning: %s", exc)
            self._task = None
        if self._socket is not None:
            try:
                self._socket.close()
            except OSError:
                pass
            self._socket = None
        self._server = None
        self.port = 0


def list_all_group_tools() -> dict[str, list[str]]:
    """Return tool names per MCP server name (for tests & verification)."""
    out: dict[str, list[str]] = {}
    for slug, srv in MCP_GROUPS.items():
        # FastMCP 2.x exposes _tool_manager._tools or get_tools()
        tm = getattr(srv, "_tool_manager", None)
        tools_dict = getattr(tm, "_tools", None) if tm is not None else None
        if isinstance(tools_dict, dict):
            names = sorted(tools_dict.keys())
        else:
            names = []
        out[MCP_SERVER_NAMES[slug]] = names
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description="Modeling Studio local FastMCP server")
    parser.add_argument(
        "--transport",
        choices=("stdio", "streamable-http"),
        default="stdio",
    )
    parser.add_argument(
        "--group",
        choices=tuple(MCP_GROUPS.keys()),
        default="consume",
        help="MCP group when running in stdio mode",
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=int(os.getenv("MODELING_MCP_PORT", "0") or "0"))
    args = parser.parse_args()

    if args.transport == "stdio":
        MCP_GROUPS[args.group].run(transport="stdio", show_banner=False)
    else:
        import uvicorn

        app = build_combined_http_app()
        uvicorn.run(app, host=args.host, port=args.port or 18765, log_level="warning")


if __name__ == "__main__":
    main()
