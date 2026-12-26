"""Real domain-agnostic modeling tools for the Modeling Expert Team (Leader & Specialists)."""

from __future__ import annotations

import asyncio
from typing import Any, AsyncIterator

from openjiuwen.agent_teams.context import get_session_id as get_team_session_id
from openjiuwen.core.foundation.tool.base import Tool, ToolCard

from jiuwenswarm.extensions.modeling_studio.backend import engine


def _resolve_session_id(data: dict[str, Any]) -> str:
    explicit = str(data.get("session_id") or "").strip()
    if explicit:
        return explicit
    ctx_sid = (get_team_session_id() or "").strip()
    return ctx_sid or "default"


class _BaseModelingTool(Tool):
    async def stream(self, inputs: Any, **kwargs: Any) -> AsyncIterator[Any]:
        yield await self.invoke(inputs, **kwargs)


class IngestModelingSourcesTool(_BaseModelingTool):
    """Stage 0 deterministic source ingest, chunking, schema profiling & read-only SQLite snapshot."""

    def __init__(self) -> None:
        super().__init__(
            ToolCard(
                id="modeling_ingest_sources",
                name="modeling_ingest_sources",
                description=(
                    "【Stage 0 确定性预处理】解析用户在本会话上传的任意文档与表格/数据库文件，"
                    "转为带 1-based 行号的 Markdown 语料块、剖析表结构与隐式外键关联、构建只读 SQLite 快照，"
                    "并输出资料分析卡。不传 file_paths 时会自动发现当前会话上传的全部文件。"
                ),
                input_params={
                    "type": "object",
                    "properties": {
                        "file_paths": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "可选：用户上传的文件路径列表（留空自动扫描当前会话已上传资料）",
                        },
                        "task_goal": {
                            "type": "string",
                            "description": "用户本次建模目标说明",
                        },
                        "session_id": {"type": "string", "description": "可选：会话 ID（默认自动取当前会话）"},
                    },
                },
                parallel_safe=False,
            )
        )

    async def invoke(self, inputs: Any, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        data = inputs if isinstance(inputs, dict) else {}
        sid = _resolve_session_id(data)
        raw_paths = data.get("file_paths")
        file_paths = [str(p) for p in raw_paths] if isinstance(raw_paths, list) else None
        task_goal = str(data.get("task_goal") or "")
        return engine.ingest_session_sources(sid, file_paths=file_paths, task_goal=task_goal)


class GetModelingStatusTool(_BaseModelingTool):
    """Inspect current modeling stage, chunks, schema profile, frozen symbol table & verify report."""

    def __init__(self) -> None:
        super().__init__(
            ToolCard(
                id="modeling_get_status",
                name="modeling_get_status",
                description="查看当前建模会话的 Stage 状态、写范围白名单、已入库文件与切片清单、表结构摘要与验收状态。",
                input_params={
                    "type": "object",
                    "properties": {
                        "session_id": {"type": "string", "description": "可选：会话 ID（默认自动取当前会话）"},
                    },
                },
                parallel_safe=True,
            )
        )

    async def invoke(self, inputs: Any, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        data = inputs if isinstance(inputs, dict) else {}
        sid = _resolve_session_id(data)
        st = engine.get_session_state(sid)
        ws = engine.get_session_workspace(sid)
        chunks_summary: list[dict[str, Any]] = []
        manifest_path = ws / "resource" / "corpus_manifest.json"
        if manifest_path.is_file():
            import json

            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            chunks_summary = [
                {
                    "chunk_id": c["chunk_id"],
                    "file": c["file"],
                    "section_path": c["section_path"],
                    "start_line": c["start_line"],
                    "end_line": c["end_line"],
                }
                for c in manifest.get("chunks", [])
            ]
        return {
            "ok": True,
            "session_id": sid,
            "stage": st.get("stage"),
            "workspace_dir": st.get("workspace_dir"),
            "model_name": st.get("model_name"),
            "rail_state": st.get("rail_state"),
            "uploaded_files": st.get("uploaded_files"),
            "chunks": chunks_summary,
            "analysis": st.get("analysis"),
            "symbol_table": st.get("symbol_table"),
            "evaluation": st.get("evaluation"),
        }


class ReadModelingChunkTool(_BaseModelingTool):
    """Read one exact Stage 0 semantic chunk with 1-based line numbers."""

    def __init__(self) -> None:
        super().__init__(
            ToolCard(
                id="modeling_read_chunk",
                name="modeling_read_chunk",
                description="按 chunk_id 读取带精确行号（L1, L2...）的语义文档块，用于无损精读与 #Lstart-Lend 溯源锚点标注。",
                input_params={
                    "type": "object",
                    "properties": {
                        "chunk_id": {"type": "string", "description": "Stage 0 返回的切片 ID"},
                        "session_id": {"type": "string"},
                    },
                    "required": ["chunk_id"],
                },
                parallel_safe=True,
            )
        )

    async def invoke(self, inputs: Any, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        data = inputs if isinstance(inputs, dict) else {}
        return engine.read_chunk(_resolve_session_id(data), str(data.get("chunk_id") or ""))


class ReadModelingSourceLineTool(_BaseModelingTool):
    """Read source lines around a citation from the session workspace."""

    def __init__(self) -> None:
        super().__init__(
            ToolCard(
                id="modeling_read_source_line",
                name="modeling_read_source_line",
                description="按文件路径与行号读取原文档上下文，用于出处核验。",
                input_params={
                    "type": "object",
                    "properties": {
                        "file": {"type": "string", "description": "工作区相对路径，如 resource/text/business/xxx.md"},
                        "line": {"type": "integer", "description": "1-based 行号"},
                        "context": {"type": "integer", "description": "上下行数（默认 12）"},
                        "session_id": {"type": "string"},
                    },
                    "required": ["file", "line"],
                },
                parallel_safe=True,
            )
        )

    async def invoke(self, inputs: Any, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        data = inputs if isinstance(inputs, dict) else {}
        try:
            return engine.read_source_lines(
                str(data.get("file") or ""),
                int(data.get("line") or 1),
                int(data.get("context") or 12),
                _resolve_session_id(data),
            )
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}


class QueryModelingSnapshotTool(_BaseModelingTool):
    """Execute read-only SQL SELECT against the session's snapshot.sqlite."""

    def __init__(self) -> None:
        super().__init__(
            ToolCard(
                id="modeling_query_snapshot",
                name="modeling_query_snapshot",
                description="对当前会话的只读数据库快照（resource/snapshot.sqlite）执行 SELECT 查询，核查表数据分布、主外键与异常值。",
                input_params={
                    "type": "object",
                    "properties": {
                        "sql": {"type": "string", "description": "只读 SELECT SQL 语句"},
                        "limit": {"type": "integer", "description": "最大返回行数（默认 50，上限 200）"},
                        "session_id": {"type": "string"},
                    },
                    "required": ["sql"],
                },
                parallel_safe=True,
            )
        )

    async def invoke(self, inputs: Any, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        data = inputs if isinstance(inputs, dict) else {}
        return engine.query_readonly_snapshot(
            _resolve_session_id(data),
            str(data.get("sql") or ""),
            int(data.get("limit") or 50),
        )


class SubmitModelingBlueprintTool(_BaseModelingTool):
    """Stage 1 Reduce: submit expert consultation & blueprint proposal and pause for user HITL."""

    def __init__(self) -> None:
        super().__init__(
            ToolCard(
                id="modeling_submit_blueprint",
                name="modeling_submit_blueprint",
                description=(
                    "【Stage 1 Reduce】在专家团完成资料研读、表剖析、架构设计与红队评审后调用："
                    "保存真实会诊记录与建模蓝图草案，进入等待用户确认状态，并返回内嵌确认卡 markdown。"
                ),
                input_params={
                    "type": "object",
                    "properties": {
                        "model_name": {"type": "string", "description": "本次业务模型名称"},
                        "consultation_headline": {"type": "string", "description": "专家团会诊核心结论摘要"},
                        "consultation_members": {
                            "type": "array",
                            "description": "参与会诊的专家状态列表（含 id, name, role, summary, status）",
                            "items": {"type": "object"},
                        },
                        "consultation_handoffs": {
                            "type": "array",
                            "description": "专家间交接/复核打回记录（含 from, to, badge, tone, body）",
                            "items": {"type": "object"},
                        },
                        "extract_summary": {"type": "string", "description": "资料读取方式与字段抽取摘要"},
                        "extract_fields": {"type": "array", "items": {"type": "string"}},
                        "object_name": {"type": "string", "description": "核心对象/范围名称"},
                        "boundary_warning": {"type": "string", "description": "需要用户重点核对的边界风险"},
                        "boundary_hint": {"type": "string", "description": "边界建议说明"},
                        "boundary_text": {"type": "string", "description": "默认纳入与排除范围正文"},
                        "segmentation_title": {"type": "string", "description": "结构拆分策略标题"},
                        "segmentation_hint": {"type": "string", "description": "拆分策略说明"},
                        "segmentation_mode": {"type": "string", "description": "默认推荐策略 ID"},
                        "segmentation_options": {"type": "array", "items": {"type": "object"}},
                        "citation": {"type": "object", "description": "主要原文出处 {label, file, line}"},
                        "objects": {"type": "array", "description": "拟建业务对象清单 [{name, data_source, group}]", "items": {"type": "object"}},
                        "operations": {"type": "array", "description": "拟建业务操作清单 [{name}]", "items": {"type": "object"}},
                        "rules": {"type": "array", "description": "拟建业务规则清单 [{name}]", "items": {"type": "object"}},
                        "metrics": {"type": "array", "description": "拟建指标清单 [{name}]", "items": {"type": "object"}},
                        "flow_stages": {"type": "array", "description": "可选：业务阶段/流程图定义", "items": {"type": "object"}},
                        "session_id": {"type": "string"},
                    },
                    "required": ["model_name", "boundary_text", "objects"],
                },
                parallel_safe=False,
            )
        )

    async def invoke(self, inputs: Any, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        data = inputs if isinstance(inputs, dict) else {}
        return engine.submit_blueprint_proposal(_resolve_session_id(data), data)


class ConfirmModelingBlueprintTool(_BaseModelingTool):
    """Stage 1 HITL confirmed -> Deterministically freeze symbol table & unlock Stage 2 generation."""

    def __init__(self) -> None:
        super().__init__(
            ToolCard(
                id="modeling_confirm_blueprint",
                name="modeling_confirm_blueprint",
                description=(
                    "【Stage 1→2 冻结符号表】仅在用户明确确认建模方案后调用："
                    "锁定对象边界与策略，确定性生成 `.modeling-state/symbol_table.json` 并放行 Stage 2 产物写入。"
                ),
                input_params={
                    "type": "object",
                    "properties": {
                        "boundary_text": {"type": "string", "description": "用户确认后的对象纳入/排除范围"},
                        "segmentation_mode": {"type": "string", "description": "用户确认的拆分策略"},
                        "objects": {"type": "array", "items": {"type": "object"}},
                        "operations": {"type": "array", "items": {"type": "object"}},
                        "rules": {"type": "array", "items": {"type": "object"}},
                        "metrics": {"type": "array", "items": {"type": "object"}},
                        "session_id": {"type": "string"},
                    },
                },
                parallel_safe=False,
            )
        )

    async def invoke(self, inputs: Any, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        data = inputs if isinstance(inputs, dict) else {}
        return engine.confirm_and_freeze_blueprint(
            _resolve_session_id(data),
            boundary_text=data.get("boundary_text"),
            segmentation_mode=data.get("segmentation_mode"),
            objects=data.get("objects"),
            operations=data.get("operations"),
            rules=data.get("rules"),
            metrics=data.get("metrics"),
        )


class WriteModelingArtifactTool(_BaseModelingTool):
    """Stage 2 / Stage 3 Heal: write an ontology/instance/compute artifact under Rail write guard."""

    def __init__(self) -> None:
        super().__init__(
            ToolCard(
                id="modeling_write_artifact",
                name="modeling_write_artifact",
                description=(
                    "【Stage 2 构建 / Stage 3 自愈】向当前会话建模工作区写入模型产物"
                    "（如 `ontology/object/xxx.md`、`ontology/rule/xxx.md`、`ontology/operation/xxx.md`、"
                    "`ontology/metric/xxx.md`、`instances/xxx.jsonl`、`compute/xxx.py`），"
                    "受 Rail 写白名单硬约束，写入后立即执行单文件元模型快检并刷新右侧「模型视图」。"
                ),
                input_params={
                    "type": "object",
                    "properties": {
                        "rel_path": {"type": "string", "description": "相对工作区路径，如 ontology/object/客户.md"},
                        "content": {"type": "string", "description": "文件完整内容（UTF-8）"},
                        "session_id": {"type": "string"},
                    },
                    "required": ["rel_path", "content"],
                },
                parallel_safe=True,
            )
        )

    async def invoke(self, inputs: Any, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        data = inputs if isinstance(inputs, dict) else {}
        return engine.write_modeling_artifact(
            _resolve_session_id(data),
            str(data.get("rel_path") or ""),
            str(data.get("content") or ""),
        )


class RunModelingVerifyTool(_BaseModelingTool):
    """Stage 3 Independent Read-Only Verification."""

    def __init__(self) -> None:
        super().__init__(
            ToolCard(
                id="modeling_run_verify",
                name="modeling_run_verify",
                description=(
                    "【Stage 3 独立只读验收】立即锁定只读写白名单（[]），对工作区全部模型产物运行确定性元模型校验"
                    "（标题结构、占位符、冻结符号表维基链接、真实表列名对齐、原文 #L 行号越界、JSONL 实例格式），"
                    "构建依赖图并返回验收报告与完成卡片。"
                ),
                input_params={
                    "type": "object",
                    "properties": {"session_id": {"type": "string"}},
                },
                parallel_safe=False,
            )
        )

    async def invoke(self, inputs: Any, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        data = inputs if isinstance(inputs, dict) else {}
        return engine.run_stage_verify(_resolve_session_id(data))


class EnterModelingSelfHealTool(_BaseModelingTool):
    """Stage 3 Bounded Self-Heal (<=3 rounds, strictly whitelisted to failing files)."""

    def __init__(self) -> None:
        super().__init__(
            ToolCard(
                id="modeling_enter_self_heal",
                name="modeling_enter_self_heal",
                description="【Stage 3 受控自愈】当验收存在报错缺口时调用，仅放行报错文件的写白名单（最多 3 轮）。",
                input_params={
                    "type": "object",
                    "properties": {
                        "allowed_files": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "可选：指定允许修复的报错文件相对路径（默认取上次验收报错文件列表）",
                        },
                        "session_id": {"type": "string"},
                    },
                },
                parallel_safe=False,
            )
        )

    async def invoke(self, inputs: Any, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        data = inputs if isinstance(inputs, dict) else {}
        raw_files = data.get("allowed_files")
        allowed = [str(f) for f in raw_files] if isinstance(raw_files, list) else None
        try:
            return engine.enter_self_heal(_resolve_session_id(data), allowed_files=allowed)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}


class SubmitModelingExperienceTool(_BaseModelingTool):
    """Stage 5 Generic Tacit Experience Review with anti-cheat & de-contextualization gate."""

    def __init__(self) -> None:
        super().__init__(
            ToolCard(
                id="modeling_submit_experience",
                name="modeling_submit_experience",
                description="【Stage 5 经验沉淀】将提炼的通用一线业务经验提交防作弊/脱敏校验，生成人工经验签批卡等待业务专家确认。",
                input_params={
                    "type": "object",
                    "properties": {
                        "cards": {
                            "type": "array",
                            "items": {"type": "object"},
                            "description": "经验卡片列表 [{card_id, title, scope, body}]",
                        },
                        "forbidden_case_tokens": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "禁止泄露到通用规则中的个案特定词/客户名",
                        },
                        "approver": {"type": "string", "description": "默认审批人称谓"},
                        "intro": {"type": "string"},
                        "session_id": {"type": "string"},
                    },
                    "required": ["cards"],
                },
                parallel_safe=False,
            )
        )

    async def invoke(self, inputs: Any, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        data = inputs if isinstance(inputs, dict) else {}
        return engine.submit_experience_cards(
            _resolve_session_id(data),
            data.get("cards") if isinstance(data.get("cards"), list) else [],
            forbidden_case_tokens=data.get("forbidden_case_tokens")
            if isinstance(data.get("forbidden_case_tokens"), list)
            else None,
            approver=str(data.get("approver") or "业务专家"),
            intro=str(data.get("intro") or ""),
        )


class CommitModelingExperienceTool(_BaseModelingTool):
    """Commit human-approved experience cards with provenance signature & 0 TBox mutations."""

    def __init__(self) -> None:
        super().__init__(
            ToolCard(
                id="modeling_commit_experience",
                name="modeling_commit_experience",
                description="将业务专家签批通过的脱敏经验写入实例台账（instances/experiences.jsonl）并记录审批署名，不修改模型结构。",
                input_params={
                    "type": "object",
                    "properties": {
                        "approver": {"type": "string"},
                        "decisions": {"type": "object"},
                        "revisions": {"type": "object"},
                        "session_id": {"type": "string"},
                    },
                },
                parallel_safe=False,
            )
        )

    async def invoke(self, inputs: Any, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        data = inputs if isinstance(inputs, dict) else {}
        try:
            st = engine.commit_experience_decisions(
                _resolve_session_id(data),
                data.get("decisions") if isinstance(data.get("decisions"), dict) else {},
                str(data.get("approver") or "业务专家"),
                data.get("revisions") if isinstance(data.get("revisions"), dict) else None,
            )
            return {"ok": True, "stage": st["stage"], "receipt": (st.get("experience_review") or {}).get("commit_receipt")}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}


class PublishModelingVersionTool(_BaseModelingTool):
    """Publish verified workspace model version or discard draft."""

    def __init__(self) -> None:
        super().__init__(
            ToolCard(
                id="modeling_publish_version",
                name="modeling_publish_version",
                description="正式归档发布通过验收的模型版本，或放弃当前草稿。",
                input_params={
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "enum": ["publish", "discard"]},
                        "session_id": {"type": "string"},
                    },
                },
                parallel_safe=False,
            )
        )

    async def invoke(self, inputs: Any, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        data = inputs if isinstance(inputs, dict) else {}
        st = engine.publish_or_discard_model(
            _resolve_session_id(data),
            str(data.get("action") or "publish"),
        )
        return {"ok": True, "stage": st["stage"], "published": st.get("published")}


class RouteModelingCorpusTool(_BaseModelingTool):
    """Stage 0.5: 4-class conservative corpus routing + concurrent Parameter Card distillation."""

    def __init__(self) -> None:
        super().__init__(
            ToolCard(
                id="modeling_route_corpus",
                name="modeling_route_corpus",
                description=(
                    "【Stage 0.5 语料分层与要点提纯】基于 Stage 0 数学特征调用当前会话模型做 4 类保守归类"
                    "（global_backbone 全文保留 / entity_dossier_cluster 并发提纯带行号要点参数卡 / "
                    "inline_catalog 批量清单 / noise_or_reference 跳过），并刷新资料分析卡与动态专家建议。"
                ),
                input_params={
                    "type": "object",
                    "properties": {
                        "max_workers": {"type": "integer", "description": "并发线程数（默认 8，上限 12）"},
                        "session_id": {"type": "string"},
                    },
                },
                parallel_safe=False,
            )
        )

    async def invoke(self, inputs: Any, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        data = inputs if isinstance(inputs, dict) else {}
        sid = _resolve_session_id(data)
        workers = int(data.get("max_workers") or 8)
        try:
            return await asyncio.to_thread(engine.route_session_corpus, sid, max_workers=workers)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}


class MapExtractModelingChunksTool(_BaseModelingTool):
    """Stage 1 Concurrent Map: 12-way parallel lossless extraction across all corpus chunks."""

    def __init__(self) -> None:
        super().__init__(
            ToolCard(
                id="modeling_map_extract_chunks",
                name="modeling_map_extract_chunks",
                description=(
                    "【Stage 1 并发通读抽取】使用当前会话模型 12 路并发无损抽取全部业务切片中的对象、产品/装置、"
                    "规则、指标及精确 #Lstart-Lend 行号（自动跳过噪音页，已提纯参数卡的同构档案默认复用参数卡），"
                    "落盘 `.modeling-state/stage1_map.json` 并返回紧凑的业务主题汇总供专家团会诊与蓝图设计。"
                ),
                input_params={
                    "type": "object",
                    "properties": {
                        "scope_brief": {"type": "string", "description": "可选：用户建模目标与关注范围说明"},
                        "chunk_ids": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "可选：仅抽取指定 chunk_id（留空抽取全部有效切片）",
                        },
                        "include_dossiers": {
                            "type": "boolean",
                            "description": "可选：是否强制重抽已提纯要点卡的同构档案原文（默认 false）",
                        },
                        "max_workers": {"type": "integer", "description": "并发线程数（默认 12）"},
                        "session_id": {"type": "string"},
                    },
                },
                parallel_safe=False,
            )
        )

    async def invoke(self, inputs: Any, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        data = inputs if isinstance(inputs, dict) else {}
        sid = _resolve_session_id(data)
        raw_ids = data.get("chunk_ids")
        chunk_ids = [str(c) for c in raw_ids] if isinstance(raw_ids, list) else None
        try:
            return await asyncio.to_thread(
                engine.run_stage1_map_extract,
                sid,
                scope_brief=str(data.get("scope_brief") or ""),
                chunk_ids=chunk_ids,
                include_dossiers=bool(data.get("include_dossiers", False)),
                max_workers=int(data.get("max_workers") or 12),
            )
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}


class BatchGenerateModelingArtifactsTool(_BaseModelingTool):
    """Stage 2 Concurrent Build: 12-way parallel generation under frozen symbol table & Rail guard."""

    def __init__(self) -> None:
        super().__init__(
            ToolCard(
                id="modeling_batch_generate_artifacts",
                name="modeling_batch_generate_artifacts",
                description=(
                    "【Stage 2 并发批量构建】在用户确认蓝图并冻结命名表后调用：12 路并发批量生成全部物理对象"
                    "（确定性程序渲染 7 列属性表与跨表关联，保证 100% 表/列覆盖）、概念对象、业务操作、业务规则与衡量指标，"
                    "逐份执行命名表链接净化、行号防越界与单文件即时校验修复，并实时刷新右侧「模型视图」。"
                ),
                input_params={
                    "type": "object",
                    "properties": {
                        "max_workers": {"type": "integer", "description": "并发线程数（默认 12）"},
                        "session_id": {"type": "string"},
                    },
                },
                parallel_safe=False,
            )
        )

    async def invoke(self, inputs: Any, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        data = inputs if isinstance(inputs, dict) else {}
        sid = _resolve_session_id(data)
        try:
            return await asyncio.to_thread(
                engine.run_stage2_batch_generate,
                sid,
                max_workers=int(data.get("max_workers") or 12),
            )
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}


class BatchHealModelingArtifactsTool(_BaseModelingTool):
    """Stage 3 Bounded Concurrent Self-Heal strictly inside the Rail write whitelist."""

    def __init__(self) -> None:
        super().__init__(
            ToolCard(
                id="modeling_batch_heal_artifacts",
                name="modeling_batch_heal_artifacts",
                description=(
                    "【Stage 3 并发受控修复】在调用 `modeling_enter_self_heal` 解锁问题文件白名单后使用："
                    "仅对白名单内报错文件 12 路并发修复（自动记录行级修改对比供「改动审查」Tab 展示，绝不触碰合格文件）。"
                ),
                input_params={
                    "type": "object",
                    "properties": {
                        "target_files": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "可选：指定修复的白名单文件路径（默认修复全部报错白名单文件）",
                        },
                        "max_workers": {"type": "integer", "description": "并发线程数（默认 12）"},
                        "session_id": {"type": "string"},
                    },
                },
                parallel_safe=False,
            )
        )

    async def invoke(self, inputs: Any, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        data = inputs if isinstance(inputs, dict) else {}
        sid = _resolve_session_id(data)
        raw_files = data.get("target_files")
        targets = [str(f) for f in raw_files] if isinstance(raw_files, list) else None
        try:
            return await asyncio.to_thread(
                engine.run_stage3_batch_heal,
                sid,
                target_files=targets,
                max_workers=int(data.get("max_workers") or 12),
            )
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}


class ExtractABoxInstancesTool(_BaseModelingTool):
    """Stage 2 ABox concurrent extraction, 2-pass disambiguation & FTS5/RRF index builder."""

    def __init__(self) -> None:
        super().__init__(
            ToolCard(
                id="modeling_extract_abox_instances",
                name="modeling_extract_abox_instances",
                description=(
                    "【Stage 2 实例库并发抽取与消歧】面向批量产品/服务清单类资料，并发抽取结构化业务条目、适用场景及"
                    " primary/bundle/exclude 强类型关联，自动做 2 轮重复归并消歧，落盘 instances/*.jsonl 并构建只读混合检索索引。"
                ),
                input_params={
                    "type": "object",
                    "properties": {
                        "concurrency": {"type": "integer", "description": "并发线程数（默认 8）"},
                        "disambiguate_passes": {"type": "integer", "description": "消歧轮数（默认 2）"},
                        "item_type_name": {"type": "string", "description": "可选：条目对象中文名（默认自动识别）"},
                        "context_type_name": {"type": "string", "description": "可选：场景对象中文名（默认 业务场景）"},
                        "session_id": {"type": "string"},
                    },
                },
                parallel_safe=False,
            )
        )

    async def invoke(self, inputs: Any, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        data = inputs if isinstance(inputs, dict) else {}
        sid = _resolve_session_id(data)
        try:
            return await asyncio.to_thread(
                engine.run_stage2_extract_abox,
                sid,
                concurrency=int(data.get("concurrency") or 8),
                disambiguate_passes=int(data.get("disambiguate_passes") if data.get("disambiguate_passes") is not None else 2),
                item_type_name=data.get("item_type_name"),
                context_type_name=data.get("context_type_name"),
            )
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}


class QueryABoxTool(_BaseModelingTool):
    """Read-only compound ABox retrieval (contexts + primary/bundle/exclude + direct items + 1-hop bundles)."""

    def __init__(self) -> None:
        super().__init__(
            ToolCard(
                id="modeling_query_abox",
                name="modeling_query_abox",
                description=(
                    "【只读复合实例检索】一次性返回匹配的业务场景、主推/配套/排除推荐关系、直接候选条目以及 1 跳配套组合图，"
                    "严格只读且不接触原始资料。"
                ),
                input_params={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "精炼业务需求或功能检索词"},
                        "top_k": {"type": "integer", "description": "每类最多返回条数（默认 6）"},
                        "session_id": {"type": "string"},
                    },
                    "required": ["query"],
                },
                parallel_safe=True,
            )
        )

    async def invoke(self, inputs: Any, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        data = inputs if isinstance(inputs, dict) else {}
        return engine.query_abox_readonly(
            _resolve_session_id(data),
            str(data.get("query") or ""),
            top_k=int(data.get("top_k") or 6),
        )


class GetABoxInstancesTool(_BaseModelingTool):
    """Read-only batch instance detail lookup."""

    def __init__(self) -> None:
        super().__init__(
            ToolCard(
                id="modeling_get_instances",
                name="modeling_get_instances",
                description="【只读批量查详情】一次查询 1 个或多个业务条目 ID/名称的完整属性、准入条件、落地要点与排除边界。",
                input_params={
                    "type": "object",
                    "properties": {
                        "ids": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "条目 instance_id 或名称列表",
                        },
                        "session_id": {"type": "string"},
                    },
                    "required": ["ids"],
                },
                parallel_safe=True,
            )
        )

    async def invoke(self, inputs: Any, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        data = inputs if isinstance(inputs, dict) else {}
        raw = data.get("ids")
        ids = [str(x) for x in raw] if isinstance(raw, list) else ([str(raw)] if raw else [])
        return engine.get_abox_instances_readonly(_resolve_session_id(data), ids)


class SearchOntologyTool(_BaseModelingTool):
    """Read-only search strictly within ontology/{object,operation,rule,metric}/*.md."""

    def __init__(self) -> None:
        super().__init__(
            ToolCard(
                id="modeling_search_ontology",
                name="modeling_search_ontology",
                description="【只读模型检索】仅在已建好的 ontology/（业务对象/操作/规则/指标）内按关键词检索，绝不访问原始文档。",
                input_params={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string"},
                        "kind": {"type": "string", "enum": ["object", "operation", "rule", "metric"]},
                        "top_k": {"type": "integer"},
                        "session_id": {"type": "string"},
                    },
                    "required": ["query"],
                },
                parallel_safe=True,
            )
        )

    async def invoke(self, inputs: Any, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        data = inputs if isinstance(inputs, dict) else {}
        return engine.search_ontology_readonly_session(
            _resolve_session_id(data),
            str(data.get("query") or ""),
            kind=data.get("kind"),
            top_k=int(data.get("top_k") or 6),
        )


class PlanComputeModulesTool(_BaseModelingTool):
    """Deterministic Tarjan SCC + topological DAG layering for modular compute decomposition."""

    def __init__(self) -> None:
        super().__init__(
            ToolCard(
                id="modeling_plan_compute_modules",
                name="modeling_plan_compute_modules",
                description=(
                    "【Tarjan SCC 计算拆块】从只读数据快照的流向连线表（或显式提供的 nodes/edges）运行确定性 Tarjan 强连通分量"
                    "与拓扑分层算法，把回流环与顺序计算自动拆分为独立模块计划（m1→m2→...→mk）并落盘。"
                ),
                input_params={
                    "type": "object",
                    "properties": {
                        "nodes": {"type": "object", "description": "可选：显式节点字典 {node_id: node_name}"},
                        "edges": {
                            "type": "array",
                            "items": {"type": "array", "items": {"type": "string"}},
                            "description": "可选：显式有向边 [[from_id, to_id], ...]",
                        },
                        "sink_entities": {"type": "array", "items": {"type": "string"}},
                        "primary_edges_only": {"type": "boolean"},
                        "target_node_ids": {"type": "array", "items": {"type": "string"}},
                        "session_id": {"type": "string"},
                    },
                },
                parallel_safe=False,
            )
        )

    async def invoke(self, inputs: Any, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        data = inputs if isinstance(inputs, dict) else {}
        raw_edges = data.get("edges")
        edges = [(str(e[0]), str(e[1])) for e in raw_edges if isinstance(e, list) and len(e) >= 2] if isinstance(raw_edges, list) else None
        return engine.plan_session_compute_modules(
            _resolve_session_id(data),
            nodes=data.get("nodes") if isinstance(data.get("nodes"), dict) else None,
            edges=edges,
            sink_entities=data.get("sink_entities") if isinstance(data.get("sink_entities"), list) else None,
            primary_edges_only=bool(data.get("primary_edges_only", True)),
            target_node_ids=data.get("target_node_ids") if isinstance(data.get("target_node_ids"), list) else None,
        )


class GenerateComputeUnitTool(_BaseModelingTool):
    """Stage 2 modular compute unit generator verified against real snapshot.sqlite via runtime.py."""

    def __init__(self) -> None:
        super().__init__(
            ToolCard(
                id="modeling_generate_compute_unit",
                name="modeling_generate_compute_unit",
                description=(
                    "【Stage 2 模块化计算构建】严格按 Tarjan 模块计划生成 compute/<unit_name>/（compute.yaml + solve.py + stages/m1..mk.py），"
                    "立即在真实只读 snapshot.sqlite 上运行冒烟、写拦截、双跑哈希确定性与反作弊校验，失败自动定点修复。"
                ),
                input_params={
                    "type": "object",
                    "properties": {
                        "unit_name": {"type": "string", "description": "计算单元目录名（默认 primary_solver）"},
                        "smoke_params": {"type": "object", "description": "可选：冒烟验证输入参数"},
                        "extra_requirements": {"type": "string", "description": "可选：附加计算口径与输出字段约定"},
                        "max_repair_rounds": {"type": "integer", "description": "冒烟失败自动修复轮数（默认 2）"},
                        "session_id": {"type": "string"},
                    },
                },
                parallel_safe=False,
            )
        )

    async def invoke(self, inputs: Any, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        data = inputs if isinstance(inputs, dict) else {}
        try:
            return await asyncio.to_thread(
                engine.run_stage2_generate_compute_unit,
                _resolve_session_id(data),
                unit_name=str(data.get("unit_name") or "primary_solver"),
                smoke_params=data.get("smoke_params") if isinstance(data.get("smoke_params"), dict) else None,
                extra_requirements=str(data.get("extra_requirements") or ""),
                max_repair_rounds=int(data.get("max_repair_rounds") if data.get("max_repair_rounds") is not None else 2),
            )
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}


class RunComputeUnitTool(_BaseModelingTool):
    """Read-only execution of a workspace compute unit on snapshot.sqlite."""

    def __init__(self) -> None:
        super().__init__(
            ToolCard(
                id="modeling_run_compute_unit",
                name="modeling_run_compute_unit",
                description="【只读试算】在只读 snapshot.sqlite 沙箱中运行指定计算模块并返回确定性结果与数据血缘。",
                input_params={
                    "type": "object",
                    "properties": {
                        "unit_name": {"type": "string", "description": "计算单元名（仅 1 个时可留空）"},
                        "params": {"type": "object", "description": "计算输入参数"},
                        "session_id": {"type": "string"},
                    },
                },
                parallel_safe=True,
            )
        )

    async def invoke(self, inputs: Any, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        data = inputs if isinstance(inputs, dict) else {}
        return engine.run_compute_unit_session(
            _resolve_session_id(data),
            unit_name=str(data.get("unit_name") or ""),
            params=data.get("params") if isinstance(data.get("params"), dict) else {},
        )


class ApplySurgicalDiffTool(_BaseModelingTool):
    """Stage 5 single-module write-locked surgical diff with 4 hard gates & auto-rollback."""

    def __init__(self) -> None:
        super().__init__(
            ToolCard(
                id="modeling_apply_surgical_diff",
                name="modeling_apply_surgical_diff",
                description=(
                    "【Stage 5 单模块小步 Diff】仅解锁当前 1 个模块文件，使用 <<<SEARCH / === / >>>REPLACE 局部补丁修改，"
                    "在隔离副本上强制跑通 4 道门禁（单模块写锁、AST 反作弊、试算确定性与参数微扰、上游单调锁），"
                    "任一门禁不通过自动回滚并记录改动对比。"
                ),
                input_params={
                    "type": "object",
                    "properties": {
                        "rel_path": {"type": "string", "description": "目标单文件相对路径（如 compute/xxx/stages/m2_loop.py）"},
                        "patch_text": {"type": "string", "description": "<<<SEARCH\\n...\\n===\\n...\\n>>>REPLACE 补丁文本"},
                        "smoke_params": {"type": "object", "description": "可选：用于试算与 +5% 微扰验证的输入参数"},
                        "forbidden_eval_tokens": {"type": "array", "items": {"type": "string"}},
                        "session_id": {"type": "string"},
                    },
                    "required": ["rel_path", "patch_text"],
                },
                parallel_safe=False,
            )
        )

    async def invoke(self, inputs: Any, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        data = inputs if isinstance(inputs, dict) else {}
        try:
            return await asyncio.to_thread(
                engine.apply_stage5_surgical_diff,
                _resolve_session_id(data),
                str(data.get("rel_path") or ""),
                str(data.get("patch_text") or ""),
                smoke_params=data.get("smoke_params") if isinstance(data.get("smoke_params"), dict) else None,
                forbidden_eval_tokens=data.get("forbidden_eval_tokens")
                if isinstance(data.get("forbidden_eval_tokens"), list)
                else None,
            )
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "decision": "ROLLBACK", "error": str(exc)}


class AskModelConsumerTool(_BaseModelingTool):
    """Single-question isolated read-only consumer query."""

    def __init__(self) -> None:
        super().__init__(
            ToolCard(
                id="modeling_ask_consumer",
                name="modeling_ask_consumer",
                description="【单题隔离试问】使用严格只读、物理隔离原始文档的消费引擎回答 1 道业务问题并返回引用依据与工具轨迹。",
                input_params={
                    "type": "object",
                    "properties": {
                        "question": {"type": "string", "description": "业务问题"},
                        "max_steps": {"type": "integer", "description": "最大查证轮数（默认 5）"},
                        "session_id": {"type": "string"},
                    },
                    "required": ["question"],
                },
                parallel_safe=True,
            )
        )

    async def invoke(self, inputs: Any, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        data = inputs if isinstance(inputs, dict) else {}
        try:
            return await asyncio.to_thread(
                engine.run_consumer_ask,
                _resolve_session_id(data),
                str(data.get("question") or ""),
                max_steps=int(data.get("max_steps") or 5),
            )
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}


class BatchAnswerCasesTool(_BaseModelingTool):
    """`model_consumer` fast concurrent batch test-case answering tool."""

    def __init__(self) -> None:
        super().__init__(
            ToolCard(
                id="modeling_batch_answer_cases",
                name="modeling_batch_answer_cases",
                description=(
                    "【消费专家批量作答】以每题独立无记忆、原文物理隔离的方式并发作答整套测试题"
                    "（支持 qa_agent 复合检索 + Prefix Cache 并发，或 compute_direct 0-LLM 毫秒直跑），"
                    "支持按模型包哈希增量缓存与仅重跑失败题，结果落盘 .modeling-state/eval_answers.json 交由评测专家批卷。"
                ),
                input_params={
                    "type": "object",
                    "properties": {
                        "cases": {"type": "array", "items": {"type": "object"}, "description": "测试题列表"},
                        "cases_file": {"type": "string", "description": "可选：测试题 JSON 文件路径"},
                        "mode": {"type": "string", "enum": ["qa_agent", "compute_direct"]},
                        "unit_name": {"type": "string"},
                        "concurrency": {"type": "integer", "description": "并发路数（默认 6）"},
                        "max_steps": {"type": "integer", "description": "单题最大查证步数（默认 5）"},
                        "use_cache": {"type": "boolean"},
                        "only_failed_from_prev": {"type": "boolean"},
                        "session_id": {"type": "string"},
                    },
                },
                parallel_safe=False,
            )
        )

    async def invoke(self, inputs: Any, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        data = inputs if isinstance(inputs, dict) else {}
        try:
            return await asyncio.to_thread(
                engine.run_batch_answer_cases,
                _resolve_session_id(data),
                cases=data.get("cases") if isinstance(data.get("cases"), list) else None,
                cases_file=data.get("cases_file"),
                mode=str(data.get("mode") or "qa_agent"),
                unit_name=str(data.get("unit_name") or ""),
                concurrency=int(data.get("concurrency") or 6),
                max_steps=int(data.get("max_steps") or 5),
                use_cache=bool(data.get("use_cache", True)),
                only_failed_from_prev=bool(data.get("only_failed_from_prev", False)),
            )
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}


class GradeEvalAnswersTool(_BaseModelingTool):
    """`result_verifier` independent blind grading tool."""

    def __init__(self) -> None:
        super().__init__(
            ToolCard(
                id="modeling_grade_answers",
                name="modeling_grade_answers",
                description=(
                    "【评测专家独立批卷】读取消费专家落盘的 .modeling-state/eval_answers.json，"
                    "定量计算题用确定性数值裁判（0 波动）、开放规则问答用独立无状态裁判（temperature=0）批量打分，"
                    "生成基线对比报告并刷新右侧「效果验证」Tab。"
                ),
                input_params={
                    "type": "object",
                    "properties": {
                        "grader_mode": {"type": "string", "enum": ["auto", "llm_judge", "numeric_deterministic"]},
                        "concurrency": {"type": "integer"},
                        "suite_name": {"type": "string"},
                        "session_id": {"type": "string"},
                    },
                },
                parallel_safe=False,
            )
        )

    async def invoke(self, inputs: Any, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        data = inputs if isinstance(inputs, dict) else {}
        try:
            return await asyncio.to_thread(
                engine.run_grade_eval_answers,
                _resolve_session_id(data),
                grader_mode=str(data.get("grader_mode") or "auto"),
                concurrency=int(data.get("concurrency") or 6),
                suite_name=str(data.get("suite_name") or "模型自测题集"),
            )
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}


class RunEvolutionFlywheelTool(_BaseModelingTool):
    """Stage 5 autonomous evaluation-driven Evolution Flywheel (Track A Compute + Track B QA/ABox)."""

    def __init__(self) -> None:
        super().__init__(
            ToolCard(
                id="modeling_run_evolution_flywheel",
                name="modeling_run_evolution_flywheel",
                description=(
                    "【Stage 5 自动演化飞轮】基于 Dev 开发题集自动循环执行「分项误差诊断 → 单模块/单目标小步补丁 → "
                    "4 道硬门禁（单目标写锁、反作弊、试算微扰/Fail-First、上游单调防退化锁）→ PROMOTE/ROLLBACK」"
                    "直至收敛或预算上限；支持计算类（compute 拓扑逐模块）与问答实例类（qa Fail-First），Holdout 集全程隔离。"
                ),
                input_params={
                    "type": "object",
                    "properties": {
                        "cases": {"type": "array", "items": {"type": "object"}, "description": "Dev 开发题列表（可选，若已绑定则可省略）"},
                        "cases_file": {"type": "string", "description": "可选：Dev 开发题 JSON 路径"},
                        "track": {"type": "string", "enum": ["auto", "compute", "qa"], "description": "飞轮轨道（默认 auto 自动识别）"},
                        "unit_name": {"type": "string", "description": "计算类轨道的目标计算单元名"},
                        "suite_name": {"type": "string", "description": "开发题集名称"},
                        "max_passes": {"type": "integer", "description": "计算类拓扑扫描轮数（默认 2）"},
                        "attempts_per_stage": {"type": "integer", "description": "计算类单模块每轮最大尝试次数（默认 2）"},
                        "max_rounds": {"type": "integer", "description": "问答类 Fail-First 最大迭代轮数（默认 3）"},
                        "max_total_attempts": {"type": "integer", "description": "总预算尝试次数上限（默认 16）"},
                        "concurrency": {"type": "integer", "description": "问答类评测并发路数（默认 6）"},
                        "session_id": {"type": "string"},
                    },
                },
                parallel_safe=False,
            )
        )

    async def invoke(self, inputs: Any, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        data = inputs if isinstance(inputs, dict) else {}
        try:
            return await asyncio.to_thread(
                engine.run_stage5_flywheel,
                _resolve_session_id(data),
                cases=data.get("cases") if isinstance(data.get("cases"), list) else None,
                cases_file=data.get("cases_file"),
                track=str(data.get("track") or "auto"),
                unit_name=str(data.get("unit_name") or ""),
                suite_name=str(data.get("suite_name") or "开发调优题集 (Dev)"),
                max_passes=int(data.get("max_passes") or 2),
                attempts_per_stage=int(data.get("attempts_per_stage") or 2),
                max_rounds=int(data.get("max_rounds") or 3),
                max_total_attempts=int(data.get("max_total_attempts") or 16),
                concurrency=int(data.get("concurrency") or 6),
            )
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}


