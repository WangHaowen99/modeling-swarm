"""Native openjiuwen ModelingFlowGuardRail for the Modeling Expert Team.

Implements:
1. Per-session persisted stage state machine (`.modeling-state/rail_state.json`)
2. `before_model_call`: refreshes compact active-stage skill PromptSection
3. `before_tool_call`: hard write-scope enforcement using openjiuwen's native
   `ctx.extra["_skip_tool"] = True` + `tool_result` protocol
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from openjiuwen.agent_teams.context import get_session_id as get_team_session_id
from openjiuwen.core.single_agent.prompts.builder import PromptSection
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext
from openjiuwen.harness.rails.base import DeepAgentRail

from jiuwenswarm.extensions.modeling_studio.backend import engine
from jiuwenswarm.extensions.modeling_studio.backend.core.rail_state import (
    STAGE_SKILLS,
    is_write_path_allowed,
    load_rail_state,
    record_blocked_write,
)

logger = logging.getLogger(__name__)

_WRITE_TOOLS = {
    "write_file",
    "edit_file",
    "delete_file",
    "apply_patch",
    "write",
    "edit",
    "modeling_write_artifact",
    "modeling_batch_generate_artifacts",
    "modeling_batch_heal_artifacts",
    "modeling_extract_abox_instances",
    "modeling_generate_compute_unit",
    "modeling_apply_surgical_diff",
    "modeling_run_evolution_flywheel",
    "bash",
    "execute_shell",
}

_CONSUMER_ALLOWED_TOOLS = frozenset({
    # Strictly read-only model consumption tools
    "modeling_query_abox",
    "modeling_get_instances",
    "modeling_search_ontology",
    "modeling_query_snapshot",
    "modeling_run_compute_unit",
    "modeling_batch_answer_cases",
    "modeling_ask_consumer",
    "modeling_get_status",
    # Team coordination / task lifecycle primitives (no file/shell/web/raw-doc access)
    "send_message",
    "broadcast_message",
    "claim_task",
    "complete_task",
    "update_task",
    "list_tasks",
    "get_task",
    "view_task",
    "query_tasks",
    "get_messages",
    "read_messages",
    "report_progress",
    "finish_task",
})


class ModelingFlowGuardRail(DeepAgentRail):
    """Hard stage state-machine & write-scope guard rail shared by Modeling Expert Team agents."""

    priority: int = 85

    def __init__(self, *, session_id: str | None = None, workspace_dir: str | None = None) -> None:
        super().__init__()
        self._explicit_session_id = session_id
        self._explicit_workspace = Path(workspace_dir).resolve() if workspace_dir else None

    def _resolve_workspace(self, ctx: AgentCallbackContext | None = None) -> Path | None:
        if self._explicit_workspace is not None:
            return self._explicit_workspace
        sid = self._explicit_session_id or (get_team_session_id() or "").strip()
        if not sid and ctx is not None:
            sess = getattr(ctx, "session", None)
            if sess is not None:
                sid = str(getattr(sess, "session_id", "") or "").strip()
        if not sid:
            return None
        return engine.get_session_workspace(sid)

    def _render_stage_prompt(self, ws: Path | None) -> str:
        if ws is None:
            st = "stage0_pending"
            wl: list[str] = []
        else:
            state = load_rail_state(ws)
            st = str(state.get("stage") or "stage0_pending")
            wl = list(state.get("allowed_write_paths") or [])
        skill = STAGE_SKILLS.get(st, STAGE_SKILLS["stage0_pending"])
        return f"[ModelingFlowRail | stage={st} | allowed_write_paths={wl}]\n{skill}"

    def init(self, agent: Any) -> None:
        super().init(agent)
        builder = getattr(agent, "system_prompt_builder", None)
        if builder is not None:
            txt = self._render_stage_prompt(self._resolve_workspace())
            builder.add_section(
                PromptSection(name="modeling_flow_rail", content={"cn": txt, "en": txt})
            )

    def uninit(self, agent: Any) -> None:
        builder = getattr(agent, "system_prompt_builder", None)
        if builder is not None:
            builder.remove_section("modeling_flow_rail")
        super().uninit(agent)

    async def before_model_call(self, ctx: AgentCallbackContext) -> None:
        ws = self._resolve_workspace(ctx)
        txt = self._render_stage_prompt(ws)
        agent = getattr(ctx, "agent", None)
        builder = getattr(agent, "system_prompt_builder", None) if agent is not None else None
        if builder is not None:
            builder.remove_section("modeling_flow_rail")
            builder.add_section(
                PromptSection(name="modeling_flow_rail", content={"cn": txt, "en": txt})
            )
        if ws is not None and hasattr(ctx, "extra") and isinstance(ctx.extra, dict):
            ctx.extra["modeling_flow_stage"] = load_rail_state(ws).get("stage")

    async def before_tool_call(self, ctx: AgentCallbackContext) -> None:
        ws = self._resolve_workspace(ctx)
        if ws is None:
            return
        state = load_rail_state(ws)
        tool_inputs = ctx.inputs
        if isinstance(tool_inputs, dict):
            tool_name = str(tool_inputs.get("tool_name") or "")
            tool_args = tool_inputs.get("tool_args") or {}
        else:
            tool_name = str(getattr(tool_inputs, "tool_name", "") or "")
            tool_args = getattr(tool_inputs, "tool_args", None) or {}

        if isinstance(tool_args, str):
            try:
                tool_args = json.loads(tool_args)
            except Exception:
                tool_args = {}
        if not isinstance(tool_args, dict):
            tool_args = {}

        if tool_name not in _WRITE_TOOLS or not state.get("write_scope_enabled", True):
            return

        # Shell tools are blocked during strict read-only verification / awaiting HITL
        if tool_name in {"bash", "execute_shell"}:
            stage = str(state.get("stage") or "")
            if stage in {"stage1_awaiting_blueprint", "stage3_verify", "published"}:
                self._deny(ctx, ws, tool_name, "<shell>", state)
            return

        if tool_name == "modeling_batch_generate_artifacts":
            if str(state.get("stage") or "") != "stage2_generate":
                self._deny(ctx, ws, tool_name, "ontology/**", state)
            return

        if tool_name == "modeling_extract_abox_instances":
            if str(state.get("stage") or "") != "stage2_generate":
                self._deny(ctx, ws, tool_name, "instances/**", state)
            return

        if tool_name == "modeling_generate_compute_unit":
            if str(state.get("stage") or "") != "stage2_generate":
                self._deny(ctx, ws, tool_name, "compute/**", state)
            return

        if tool_name in {"modeling_apply_surgical_diff", "modeling_run_evolution_flywheel"}:
            stage = str(state.get("stage") or "")
            raw_t = str(tool_args.get("rel_path") or tool_args.get("target_rel") or "").strip()
            if stage not in {"stage5_optimize", "stage3_verify", "stage3_heal"}:
                self._deny(ctx, ws, tool_name, raw_t or "stage5_flywheel", state)
            return

        if tool_name == "modeling_batch_heal_artifacts":
            if str(state.get("stage") or "") != "stage3_heal" or not (state.get("allowed_write_paths") or []):
                self._deny(ctx, ws, tool_name, "<heal_whitelist>", state)
            return

        raw_target = str(
            tool_args.get("rel_path")
            or tool_args.get("file_path")
            or tool_args.get("path")
            or ""
        ).strip()
        if not raw_target:
            if not (state.get("allowed_write_paths") or []):
                self._deny(ctx, ws, tool_name, "<unspecified>", state)
            return

        allowed, norm_rel = is_write_path_allowed(ws, raw_target, state)
        if allowed:
            return

        self._deny(ctx, ws, tool_name, norm_rel, state)

    def _deny(
        self,
        ctx: AgentCallbackContext,
        ws: Path,
        tool_name: str,
        target_rel: str,
        state: dict[str, Any],
    ) -> None:
        record_blocked_write(ws, tool_name, target_rel)
        stage = str(state.get("stage") or "")
        allowed = state.get("allowed_write_paths") or []
        denial_msg = (
            f"WRITE_SCOPE_BLOCKED（ModelingFlowGuardRail）：当前阶段 `{stage}` "
            f"不允许 `{tool_name}` 修改 `{target_rel}`（允许白名单：{allowed}）。"
        )
        logger.warning("ModelingFlowGuardRail blocked write: %s", denial_msg)
        if hasattr(ctx, "extra") and isinstance(ctx.extra, dict):
            ctx.extra["_skip_tool"] = True
        tool_inputs = ctx.inputs
        result_payload = {"ok": False, "blocked": True, "stage": stage, "error": denial_msg}
        if hasattr(tool_inputs, "tool_result"):
            tool_inputs.tool_result = result_payload
        elif isinstance(tool_inputs, dict):
            tool_inputs["tool_result"] = result_payload


class ConsumerIsolationRail(DeepAgentRail):
    """Strict highest-priority allowlist rail for `model_consumer`.

    Physically blocks ALL inherited file/shell/search/web/memory/raw-source tools
    so `model_consumer` can ONLY consume the built model package (ontology, instances,
    compute units, read-only SQLite snapshot) and never peek at `resource/text/` or mutate files.
    """

    priority: int = 120

    def __init__(self, *, session_id: str | None = None, workspace_dir: str | None = None) -> None:
        super().__init__()
        self._explicit_session_id = session_id
        self._explicit_workspace = Path(workspace_dir).resolve() if workspace_dir else None

    def _resolve_workspace(self, ctx: AgentCallbackContext | None = None) -> Path | None:
        if self._explicit_workspace is not None:
            return self._explicit_workspace
        sid = self._explicit_session_id or (get_team_session_id() or "").strip()
        if not sid and ctx is not None:
            sess = getattr(ctx, "session", None)
            if sess is not None:
                sid = str(getattr(sess, "session_id", "") or "").strip()
        if not sid:
            return None
        return engine.get_session_workspace(sid)

    @staticmethod
    def _prompt_text() -> str:
        return (
            "[ConsumerIsolationRail | strictly read-only model-only view]\n"
            "你是完全隔离的只读模型消费专家：严禁读取原始文档（resource/text/）、严禁联网搜索、严禁修改任何文件。\n"
            "你只能调用只读模型消费工具（modeling_query_abox / modeling_get_instances / "
            "modeling_search_ontology / modeling_query_snapshot / modeling_run_compute_unit / "
            "modeling_batch_answer_cases）基于已建好的模型作答。"
        )

    def init(self, agent: Any) -> None:
        super().init(agent)
        builder = getattr(agent, "system_prompt_builder", None)
        if builder is not None:
            txt = self._prompt_text()
            builder.add_section(
                PromptSection(name="consumer_isolation_rail", content={"cn": txt, "en": txt})
            )

    def uninit(self, agent: Any) -> None:
        builder = getattr(agent, "system_prompt_builder", None)
        if builder is not None:
            builder.remove_section("consumer_isolation_rail")
        super().uninit(agent)

    async def before_model_call(self, ctx: AgentCallbackContext) -> None:
        agent = getattr(ctx, "agent", None)
        builder = getattr(agent, "system_prompt_builder", None) if agent is not None else None
        if builder is not None:
            txt = self._prompt_text()
            builder.remove_section("consumer_isolation_rail")
            builder.add_section(
                PromptSection(name="consumer_isolation_rail", content={"cn": txt, "en": txt})
            )

    async def before_tool_call(self, ctx: AgentCallbackContext) -> None:
        tool_inputs = ctx.inputs
        if isinstance(tool_inputs, dict):
            tool_name = str(tool_inputs.get("tool_name") or "")
        else:
            tool_name = str(getattr(tool_inputs, "tool_name", "") or "")

        if tool_name in _CONSUMER_ALLOWED_TOOLS:
            return

        ws = self._resolve_workspace(ctx)
        if ws is not None:
            record_blocked_write(ws, f"consumer_blocked:{tool_name}", "<isolated_consumer>")

        denial_msg = (
            f"CONSUMER_ISOLATION_BLOCKED：模型消费专家严格只读且物理隔离原始资料与外部工具，"
            f"禁止调用 `{tool_name}`。请仅使用已授权的只读模型消费工具。"
        )
        logger.warning("ConsumerIsolationRail blocked tool: %s", tool_name)
        if hasattr(ctx, "extra") and isinstance(ctx.extra, dict):
            ctx.extra["_skip_tool"] = True
        result_payload = {"ok": False, "blocked": True, "error": denial_msg}
        if hasattr(tool_inputs, "tool_result"):
            tool_inputs.tool_result = result_payload
        elif isinstance(tool_inputs, dict):
            tool_inputs["tool_result"] = result_payload
