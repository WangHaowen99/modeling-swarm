"""Global flow-free safety rail for Modeling Studio (installed via WorkSwarm PLUGIN_RAILS).

Enforces eternal invariants across ALL modeling experts — including newly
created user experts in AgentEditor:
1. Non-modeling sessions pay zero overhead (fast no-op).
2. Dynamically mounts each expert's declared ``modeling-*`` MCP connectors from
   ``<workspace>/mcp/state.json`` on first invoke (works in both single-agent
   and Team mode without polluting non-modeling teams).
3. Auto-injects the active ``session_id`` into ``modeling_*`` MCP tool calls.
4. Workspace write boundary: blocks writes outside workspace or into protected
   read-only trees (``resource/``, ``published/``, ``releases/``, ``.modeling-state/``).
5. Blind-consumer isolation: ``model_consumer`` (or any template marked with
   ``isolation=blind_consumer``) can ONLY invoke read-only ``modeling-consume``
   tools and team coordination primitives — never raw source reads, shell, web, or writes.
6. Injects compact objective workspace facts in ``before_model_call`` (never a rigid workflow).
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from openjiuwen.core.single_agent.prompts.builder import PromptSection
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext
from openjiuwen.harness.rails.base import DeepAgentRail

from jiuwenswarm.extensions.modeling_studio.backend import engine
from jiuwenswarm.extensions.modeling_studio.backend.core.workspace_guard import (
    is_workspace_writable_path,
    record_blocked_write,
)

logger = logging.getLogger(__name__)

_MODELING_MCP_NAMES = frozenset({
    "modeling-admin",
    "modeling-author",
    "modeling-evidence",
    "modeling-consume",
})

_WRITE_BASE_TOOLS = frozenset({
    "write_file",
    "edit_file",
    "delete_file",
    "apply_patch",
    "write",
    "edit",
    "modeling_write_artifact",
    "modeling_apply_surgical_diff",
})

_CONSUMER_ALLOWED_BASE_TOOLS = frozenset({
    # modeling-consume (8 strict read-only tools)
    "modeling_get_status",
    "modeling_query_snapshot",
    "modeling_search_ontology",
    "modeling_query_abox",
    "modeling_get_instances",
    "modeling_run_compute_unit",
    "modeling_ask_consumer",
    "modeling_batch_answer_cases",
    # Team coordination primitives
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


def _base_tool_name(raw: str) -> str:
    s = str(raw or "").strip()
    if "__" in s:
        s = s.split("__", 1)[1]
    elif "." in s:
        s = s.rsplit(".", 1)[-1]
    for srv in _MODELING_MCP_NAMES:
        for prefix in (f"mcp_{srv}_", f"{srv}_", f"mcp_{srv.replace('-', '_')}_"):
            if s.startswith(prefix):
                return s[len(prefix):]
    return s


def _extract_member_name(agent: Any) -> str:
    if agent is None:
        return ""
    for attr in ("member_name", "name"):
        val = str(getattr(agent, attr, "") or "").strip()
        if val:
            return val.rsplit(":", 1)[-1]
    card = getattr(agent, "card", None) or getattr(agent, "agent_card", None)
    if card is not None:
        for attr in ("name", "id"):
            val = str(getattr(card, attr, "") or "").strip()
            if val:
                return val.rsplit(":", 1)[-1]
    return ""


def _is_blind_consumer_agent(agent: Any) -> bool:
    if agent is None:
        return False
    if _extract_member_name(agent).lower() == "model_consumer":
        return True
    card = getattr(agent, "card", None) or getattr(agent, "agent_card", None)
    if card is not None:
        meta = getattr(card, "metadata", None)
        if isinstance(meta, dict) and meta.get("isolation") == "blind_consumer":
            return True
    return False


def _resolve_declared_modeling_connectors(agent: Any) -> list[str]:
    """Read an expert's declared ``modeling-*`` connectors from its installed manifest."""
    member = _extract_member_name(agent)
    if not member:
        return []
    candidates: list[Path] = []
    try:
        from jiuwenswarm.server.runtime.extension_package_manager import (
            resolve_agent_group_dir,
            resolve_agent_template_dir,
        )

        # 1. User-created or customized standalone template takes precedence
        try:
            tpl_dir = resolve_agent_template_dir(member)
            if tpl_dir is not None:
                candidates.append(Path(tpl_dir) / "manifest.json")
        except Exception:
            pass

        # 2. Installed agent_group member manifest (custom group or default modeling_team)
        group_names: list[str] = []
        meta = getattr(getattr(agent, "card", None), "metadata", None)
        if isinstance(meta, dict) and isinstance(meta.get("agent_group_name"), str):
            group_names.append(meta["agent_group_name"].strip())
        if "modeling_team" not in group_names:
            group_names.append("modeling_team")
        for gname in group_names:
            if not gname:
                continue
            try:
                gdir = resolve_agent_group_dir(gname)
                if gdir is not None:
                    candidates.append(Path(gdir) / "agents" / member / "manifest.json")
            except Exception:
                pass
    except Exception:
        pass

    # 3. Companion resource root fallback (repo / bundled layout)
    try:
        from jiuwenswarm.extensions.modeling_studio.extension import _find_resource_root

        res_root = _find_resource_root()
        candidates.append(res_root / "agents" / "agent_templates" / member / "manifest.json")
        candidates.append(res_root / "agents" / "agent_groups" / "modeling_team" / "agents" / member / "manifest.json")
    except Exception:
        pass

    try:
        from openjiuwen.harness.resources.template_card import load_agent_template_card
    except Exception:
        return []

    for manifest in candidates:
        if not manifest.is_file():
            continue
        try:
            card = load_agent_template_card(manifest)
            matched = [c for c in (card.connectors or ()) if c in _MODELING_MCP_NAMES]
            if matched:
                return matched
        except Exception:
            continue
    return []


class ModelingStudioGuardRail(DeepAgentRail):
    """Global workspace boundary, MCP connector mounting, session_id injection & blind-consumer guard."""

    priority: int = 85

    def __init__(
        self,
        *,
        session_id: str | None = None,
        workspace_dir: str | None = None,
        force_blind_consumer: bool = False,
    ) -> None:
        super().__init__()
        self._explicit_session_id = session_id
        self._explicit_workspace = Path(workspace_dir).resolve() if workspace_dir else None
        self._force_blind_consumer = force_blind_consumer
        self._agent: Any = None
        self._mounted_servers: set[str] = set()

    def _resolve_session_id(self, ctx: AgentCallbackContext | None = None) -> str:
        if self._explicit_session_id:
            return self._explicit_session_id
        try:
            from openjiuwen.agent_teams.context import get_session_id as get_team_session_id

            tid = (get_team_session_id() or "").strip()
            if tid:
                return tid
        except Exception:
            pass
        if ctx is not None:
            sess = getattr(ctx, "session", None)
            if sess is not None:
                sid = str(getattr(sess, "session_id", "") or "").strip()
                if sid:
                    return sid
        return ""

    def _resolve_workspace(self, ctx: AgentCallbackContext | None = None) -> Path | None:
        if self._explicit_workspace is not None:
            return self._explicit_workspace
        sid = self._resolve_session_id(ctx)
        if not sid:
            return None
        return engine.get_session_workspace(sid)

    def _is_blind_consumer(self, ctx: AgentCallbackContext | None = None) -> bool:
        if self._force_blind_consumer:
            return True
        agent = getattr(ctx, "agent", None) if ctx is not None else self._agent
        return _is_blind_consumer_agent(agent) or _is_blind_consumer_agent(self._agent)

    def init(self, agent: Any) -> None:
        super().init(agent)
        self._agent = agent

    def uninit(self, agent: Any) -> None:
        builder = getattr(agent, "system_prompt_builder", None)
        if builder is not None:
            builder.remove_section("modeling_workspace_facts")
        self._mounted_servers.clear()
        self._agent = None
        super().uninit(agent)

    async def _ensure_declared_modeling_mcps(self, agent: Any) -> list[str]:
        """Idempotently attach this expert's declared ``modeling-*`` MCP servers."""
        if agent is None:
            return []
        declared = _resolve_declared_modeling_connectors(agent)
        if not declared:
            return []
        if _is_blind_consumer_agent(agent):
            declared = [c for c in declared if c == "modeling-consume"]

        try:
            from openjiuwen.core.runner import Runner
            from jiuwenswarm.common.mcp_config import build_mcp_server_config
            from jiuwenswarm.server.runtime.mcp.state_store import get_mcp_record
        except Exception:
            return []

        card = getattr(agent, "card", None)
        agent_tag = str(getattr(card, "id", "") or _extract_member_name(agent) or "modeling_agent")
        mounted_now: list[str] = []

        for conn_name in declared:
            rec = get_mcp_record(conn_name)
            if not isinstance(rec, dict) or rec.get("state") != "connected":
                continue
            entry = {"name": conn_name, **rec}
            mcp_cfg = build_mcp_server_config(entry, server_id_scope="modeling_studio")
            if mcp_cfg is None:
                continue
            cache_key = f"{agent_tag}:{mcp_cfg.server_id}:{rec.get('url', '')}"
            if cache_key in self._mounted_servers:
                continue

            try:
                existing = Runner.resource_mgr.get_mcp_server_config(mcp_cfg.server_id)
                if existing is not None and existing.model_dump() != mcp_cfg.model_dump():
                    try:
                        await Runner.resource_mgr.remove_mcp_server(mcp_cfg.server_id)
                    except Exception:
                        pass
                    existing = None

                if existing is None:
                    res = await Runner.resource_mgr.add_mcp_server(mcp_cfg, tag=agent_tag)
                    if hasattr(res, "is_err") and res.is_err():
                        logger.warning("Failed to add MCP %s: %s", conn_name, res.msg())
                        continue
                else:
                    Runner.resource_mgr.add_resource_tag(mcp_cfg.server_id, agent_tag)
                    for tid in Runner.resource_mgr.get_mcp_tool_ids(mcp_cfg.server_id):
                        Runner.resource_mgr.add_resource_tag(tid, agent_tag)

                for target in (agent, getattr(agent, "_react_agent", None)):
                    am = getattr(target, "ability_manager", None) if target is not None else None
                    if am is not None:
                        am.add(mcp_cfg)

                self._mounted_servers.add(cache_key)
                mounted_now.append(conn_name)
            except Exception as exc:  # noqa: BLE001
                logger.warning("ModelingStudioGuardRail MCP mount skipped for %s: %s", conn_name, exc)

        return mounted_now

    async def before_invoke(self, ctx: AgentCallbackContext) -> None:
        agent = getattr(ctx, "agent", None) or self._agent
        if agent is not None:
            await self._ensure_declared_modeling_mcps(agent)

    async def before_model_call(self, ctx: AgentCallbackContext) -> None:
        agent = getattr(ctx, "agent", None) or self._agent
        if agent is not None:
            await self._ensure_declared_modeling_mcps(agent)

        sid = self._resolve_session_id(ctx)
        is_consumer = self._is_blind_consumer(ctx)
        if not is_consumer and not engine.is_modeling_session(sid):
            return
        ws = self._resolve_workspace(ctx)
        if ws is None:
            return
        builder = getattr(agent, "system_prompt_builder", None) if agent is not None else None
        if builder is None:
            return
        st = engine.get_session_state(sid) if sid else {}
        facts = st.get("workspace_facts") or engine.compute_workspace_facts(ws, st)
        if is_consumer:
            txt = (
                f"[ModelingStudioGuard | blind_consumer | {facts.get('summary_text', '')}]\n"
                "你是严格只读、与原始文档物理隔离的知识消费专家，仅可调用 modeling-consume 只读工具作答。"
            )
        else:
            txt = (
                f"[ModelingStudioGuard | {facts.get('summary_text', '')}]\n"
                "工作区原件目录（resource/）与已发布快照（releases/）为只读保护区域，禁止覆盖。"
            )
        builder.remove_section("modeling_workspace_facts")
        builder.add_section(PromptSection(name="modeling_workspace_facts", content={"cn": txt, "en": txt}))

    async def before_tool_call(self, ctx: AgentCallbackContext) -> None:
        tool_inputs = ctx.inputs
        if isinstance(tool_inputs, dict):
            raw_tool = str(tool_inputs.get("tool_name") or "")
            tool_args = tool_inputs.get("tool_args")
        else:
            raw_tool = str(getattr(tool_inputs, "tool_name", "") or "")
            tool_args = getattr(tool_inputs, "tool_args", None)

        base = _base_tool_name(raw_tool)
        sid = self._resolve_session_id(ctx)
        is_consumer = self._is_blind_consumer(ctx)

        # Fast-path no-op for non-modeling sessions
        if not is_consumer and not base.startswith("modeling_") and not engine.is_modeling_session(sid):
            return

        # 1. Strict blind-consumer isolation
        if is_consumer and base not in _CONSUMER_ALLOWED_BASE_TOOLS:
            ws = self._resolve_workspace(ctx)
            if ws is not None:
                record_blocked_write(ws, f"consumer_blocked:{raw_tool}", "<isolated_consumer>", "blind_consumer_isolation")
            self._deny(
                ctx,
                f"CONSUMER_ISOLATION_BLOCKED：知识消费专家严格只读且与原始资料物理隔离，禁止调用 `{raw_tool}`。",
            )
            return

        # Parse mutable dict args
        parsed_args = tool_args
        if isinstance(parsed_args, str):
            try:
                parsed_args = json.loads(parsed_args)
            except Exception:
                parsed_args = {}
        if not isinstance(parsed_args, dict):
            parsed_args = {}

        # 2. Auto-inject active session_id for modeling_* MCP calls
        if base.startswith("modeling_") and sid and not str(parsed_args.get("session_id") or "").strip():
            parsed_args["session_id"] = sid
            if isinstance(tool_inputs, dict):
                tool_inputs["tool_args"] = parsed_args
            elif hasattr(tool_inputs, "tool_args"):
                tool_inputs.tool_args = parsed_args

        # 3. Eternal workspace boundary & protected-tree write guard
        if base in _WRITE_BASE_TOOLS:
            ws = self._resolve_workspace(ctx)
            if ws is None:
                return
            raw_target = str(
                parsed_args.get("rel_path")
                or parsed_args.get("file_path")
                or parsed_args.get("path")
                or ""
            ).strip()
            if not raw_target:
                return
            allowed, norm_rel, reason = is_workspace_writable_path(ws, raw_target)
            if not allowed:
                record_blocked_write(ws, raw_tool, norm_rel or raw_target, reason)
                self._deny(ctx, f"WORKSPACE_GUARD_BLOCKED：{reason}")

    @staticmethod
    def _deny(ctx: AgentCallbackContext, message: str) -> None:
        logger.warning("ModelingStudioGuardRail blocked call: %s", message)
        if hasattr(ctx, "extra") and isinstance(ctx.extra, dict):
            ctx.extra["_skip_tool"] = True
        payload = {"ok": False, "blocked": True, "error": message}
        tool_inputs = ctx.inputs
        if hasattr(tool_inputs, "tool_result"):
            tool_inputs.tool_result = payload
        elif isinstance(tool_inputs, dict):
            tool_inputs["tool_result"] = payload
