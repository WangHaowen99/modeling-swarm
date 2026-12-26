"""Persistent Modeling Stage State Machine & Write-Scope Contract (.modeling-state/rail_state.json)."""

from __future__ import annotations

import fnmatch
import json
import time
from pathlib import Path
from typing import Any

STAGE_SKILLS: dict[str, str] = {
    "stage0_pending": (
        "当前处于 Stage 0（资料入库预处理）：先调用 `modeling_ingest_sources` 对用户上传的真实资料"
        "执行确定性格式转换、语义分块、Schema 剖析与只读快照构建。若用户未上传任何资料，请先提示用户上传资料。"
    ),
    "stage1_map_reduce": (
        "当前处于 Stage 0.5 / Stage 1（语料分层、并发 Map 研读与多专家 Reduce 会诊）：禁止提前生成最终模型产物。"
        "1. 建议先由 `spec_reader`（或团长）调用 `modeling_route_corpus` 完成 4 类语料分层并并发提炼同构档案要点卡；"
        "2. 调用 `modeling_map_extract_chunks` 一次性 12 路并发抽取全部切片的业务对象、规则、指标与精确行号（无需逐块手读）；"
        "3. 根据资料特征动态编排专家协作：`data_explorer`（有数据表时）探查跨表关联、`model_architect` 汇总设计蓝图、"
        "`review_auditor` 只读红队复核边界漏洞；"
        "4. 汇总后调用 `modeling_submit_blueprint` 提交真实会诊记录与待确认蓝图并输出方案确认卡，等待用户拍板。"
    ),
    "stage1_awaiting_blueprint": (
        "当前处于 Stage 1 HITL 等待确认：已向用户提交《建模方案确认卡》，当前写范围已锁定。"
        "收到用户明确确认后，调用 `modeling_confirm_blueprint` 冻结全局符号表并进入 Stage 2；"
        "若用户提出修改意见，请修订蓝图后重新提交确认。"
    ),
    "stage2_generate": (
        "当前处于 Stage 2（符号表已冻结，并发构建）："
        "1. 先调用 `modeling_batch_generate_artifacts` 一次性 12 路并发生成全部业务对象、操作、规则与指标；"
        "2. 若 Stage 0.5 检出批量清单（inline_catalog），调用 `modeling_extract_abox_instances` 并发抽取结构化业务条目/场景实例并完成消歧与只读检索索引构建；"
        "3. 若存在上下游流向/定量计算需求，先由 `compute_engineer` 调用 `modeling_plan_compute_modules` 做 Tarjan SCC 拓扑拆块，再调用 `modeling_generate_compute_unit` 生成模块化计算代码并跑通真快照冒烟验证；"
        "全部生成完成后立即调用 `modeling_run_verify` 进入独立只读验收。"
    ),
    "stage3_verify": (
        "当前处于 Stage 3（独立只读验收与评测）：本阶段严禁修改任何产物文件（写白名单为空，所有写入会被 Rail 硬拦截）。"
        "1. 基于 `modeling_run_verify` 的确定性校验、实例核验、计算单元冒烟与召回对账报告向用户汇报；"
        "2. 若存在报错缺口，调用 `modeling_enter_self_heal` 进入受控自愈；"
        "3. 若用户提供业务测试题或发起试问，派隔离只读的 `model_consumer` 仅基于模型包作答（批量题调用 `modeling_batch_answer_cases`），再派 `result_verifier` 调用 `modeling_grade_answers` 独立批卷。"
    ),
    "stage3_heal": (
        "当前处于 Stage 3（有界受控自愈）：仅允许修改白名单内报错的产物文件，越界写操作会被 Rail 硬拦截。"
        "优先调用 `modeling_batch_heal_artifacts` 并发修复全部白名单内的报错文件，修复后立即重新调用 `modeling_run_verify` 复验（最多 3 轮）。"
    ),
    "stage5_optimize": (
        "当前处于 Stage 5（自动演化飞轮 / 单模块小步优化 / 经验沉淀）：模型结构默认锁定。"
        "1. 拥有 Dev 测试集时，优先调用 `modeling_run_evolution_flywheel` 按拓扑序或 Fail-First 自动执行「诊断 → 小步局部补丁 → 4 道硬门禁 → 采纳/回滚」闭环（Holdout 盲测题严禁传入飞轮）；"
        "2. 如需手工精准微调单个文件，调用 `modeling_apply_surgical_diff` 以单模块写锁提交 `<<<SEARCH/===/>>>REPLACE` 补丁（自动绑定已保存的 Dev 防退化门禁）；"
        "3. 若用户补充一线业务经验，调用 `modeling_submit_experience` 经脱敏校验后等待人工签批。"
    ),
    "published": "当前模型版本已正式发布（只读归档状态）。若需开启新一轮迭代，请明确说明新改动范围。",
}


def rail_state_path(workspace: Path) -> Path:
    return Path(workspace).resolve() / ".modeling-state" / "rail_state.json"


def load_rail_state(workspace: Path) -> dict[str, Any]:
    path = rail_state_path(workspace)
    if path.is_file():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    state: dict[str, Any] = {
        "stage": "stage0_pending",
        "history": [],
        "heal_round": 0,
        "max_heal_rounds": 3,
        "write_scope_enabled": True,
        "allowed_write_paths": [],
        "blocked_writes": [],
        "updated_at": time.time(),
    }
    save_rail_state(workspace, state)
    return state


def save_rail_state(workspace: Path, state: dict[str, Any]) -> dict[str, Any]:
    state["updated_at"] = time.time()
    path = rail_state_path(workspace)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return state


def transition_rail_stage(
    workspace: Path,
    next_stage: str,
    *,
    allowed_write_paths: list[str] | None = None,
    write_scope_enabled: bool = True,
    increment_heal_round: bool = False,
) -> dict[str, Any]:
    state = load_rail_state(workspace)
    prev = state.get("stage", "stage0_pending")
    if increment_heal_round:
        next_round = int(state.get("heal_round", 0)) + 1
        max_rounds = int(state.get("max_heal_rounds", 3))
        if next_round > max_rounds:
            raise ValueError(f"已达到受控自愈最大轮次上限（{max_rounds} 轮），请人工介入处理。")
        state["heal_round"] = next_round
    elif next_stage in ("stage0_pending", "stage2_generate"):
        state["heal_round"] = 0

    state["stage"] = next_stage
    history = state.setdefault("history", [])
    history.append({"from": prev, "to": next_stage, "ts": time.time()})
    state["write_scope_enabled"] = write_scope_enabled
    state["allowed_write_paths"] = sorted(set(allowed_write_paths or []))
    return save_rail_state(workspace, state)


def is_write_path_allowed(workspace: Path, raw_target: str, state: dict[str, Any]) -> tuple[bool, str]:
    """Check whether writing to ``raw_target`` is allowed under current rail_state."""
    ws = Path(workspace).resolve()
    p = Path(raw_target)
    if p.is_absolute():
        try:
            rel = p.resolve().relative_to(ws).as_posix()
        except ValueError:
            rel = p.as_posix()
    else:
        rel = p.as_posix().lstrip("./")

    if not state.get("write_scope_enabled", True):
        return True, rel

    allowed = state.get("allowed_write_paths") or []
    for pattern in allowed:
        pat = str(pattern).lstrip("./")
        if rel == pat or fnmatch.fnmatch(rel, pat):
            return True, rel
        if pat.endswith("/**") and rel.startswith(pat[:-3].rstrip("/") + "/"):
            return True, rel
    return False, rel


def record_blocked_write(workspace: Path, tool_name: str, target_rel: str) -> dict[str, Any]:
    state = load_rail_state(workspace)
    state.setdefault("blocked_writes", []).append(
        {
            "stage": state.get("stage", "unknown"),
            "tool": tool_name,
            "target": target_rel,
            "ts": time.time(),
        }
    )
    return save_rail_state(workspace, state)
