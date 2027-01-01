"""Minimal safety & orchestration guard rail for Modeling Studio (WorkSwarm PLUGIN_RAILS).

Keeps ONLY irreducible runtime invariants (no SQLite scraping, no LLM-to-LLM handoff policing):
1. Non-modeling sessions pay zero overhead (fast no-op).
2. Dynamically mounts each expert's declared ``modeling-*`` MCP connectors and auto-injects ``session_id``.
3. Strict blind-consumer isolation: ``model_consumer`` (or ``isolation=blind_consumer``) can ONLY invoke
   read-only ``modeling-consume`` tools and team coordination primitives.
4. Eternal read-only & workspace boundary guard: blocks file writes AND shell write/redirect commands
   targeting ``resource/``, ``published/``, ``releases/``, ``.modeling-state/``, or paths outside workspace.
5. Minimal leader delegation guard (only when live in-memory TeamBackend has specialist teammates):
   prevents leader from calling specialist tools, writing modeling artifacts, skipping phase-1 tasks,
   or publishing before verification and blind evaluation complete.
6. Compact factual status header in ``before_model_call``.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any

from openjiuwen.core.single_agent.prompts.builder import PromptSection
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext
from openjiuwen.harness.rails.base import DeepAgentRail

from jiuwenswarm.extensions.modeling_studio.backend import contracts, engine
from jiuwenswarm.extensions.modeling_studio.backend.core.workspace_guard import (
    check_bash_protected_write,
    is_workspace_writable_path,
    record_blocked_write,
)

logger = logging.getLogger("jiuwenswarm.extensions.modeling_studio.guard")

_MODELING_MCP_NAMES = frozenset({
    "modeling-admin",
    "modeling-author",
    "modeling-evidence",
    "modeling-consume",
})

_MODELING_WRITE_BASE_TOOLS = frozenset({
    "modeling_write_artifact",
    "modeling_apply_surgical_diff",
})

_GENERIC_WRITE_BASE_TOOLS = frozenset({
    "write_file",
    "edit_file",
    "delete_file",
    "apply_patch",
    "write",
    "edit",
})

_WRITE_BASE_TOOLS = _MODELING_WRITE_BASE_TOOLS | _GENERIC_WRITE_BASE_TOOLS

_SHELL_BASE_TOOLS = frozenset({
    "bash",
    "shell",
    "execute_cmd",
    "run_command",
    "terminal",
})

_LEADER_ALLOWED_MODELING_TOOLS = frozenset({
    "modeling_get_status",
    "modeling_prepare_sources",
    "modeling_map_extract_chunks",
    "modeling_submit_blueprint",
    "modeling_confirm_blueprint",
    "modeling_submit_experience",
    "modeling_commit_experience",
    "modeling_publish_version",
})

_TOOL_TO_SPECIALIST: dict[str, str] = {
    "modeling_query_snapshot": "data_explorer（数据探查员）",
    "modeling_read_chunk": "spec_reader（资料研读员）",
    "modeling_read_source_line": "spec_reader（资料研读员）或 review_auditor（质量复核员）",
    "modeling_write_artifact": "model_architect（模型架构师）",
    "modeling_batch_generate_artifacts": "model_architect（模型架构师）",
    "modeling_extract_abox_instances": "model_architect（模型架构师）",
    "modeling_batch_heal_artifacts": "model_architect（模型架构师）",
    "modeling_plan_compute_modules": "compute_engineer（计算工程师）",
    "modeling_generate_compute_unit": "compute_engineer（计算工程师）",
    "modeling_apply_surgical_diff": "compute_engineer（计算工程师）或 model_architect（模型架构师）",
    "modeling_run_evolution_flywheel": "compute_engineer（计算工程师）",
    "modeling_run_compute_unit": "compute_engineer（计算工程师）或 model_consumer（知识消费专家）",
    "modeling_run_verify": "review_auditor（质量复核员）",
    "modeling_grade_answers": "result_verifier（结果核验员）",
    "modeling_search_ontology": "model_consumer（知识消费专家）",
    "modeling_query_abox": "model_consumer（知识消费专家）",
    "modeling_get_instances": "model_consumer（知识消费专家）",
    "modeling_ask_consumer": "model_consumer（知识消费专家）",
    "modeling_batch_answer_cases": "model_consumer（知识消费专家）",
}

_CONSUMER_ALLOWED_BASE_TOOLS = frozenset({
    "modeling_get_status",
    "modeling_query_snapshot",
    "modeling_search_ontology",
    "modeling_query_abox",
    "modeling_get_instances",
    "modeling_run_compute_unit",
    "modeling_ask_consumer",
    "modeling_batch_answer_cases",
    "tool_search",
    "send_message",
    "broadcast_message",
    "claim_task",
    "complete_task",
    "member_complete_task",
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

_TEAM_AGENT_PREFIX_RE = re.compile(r"^jiuwen_team_[A-Za-z0-9]+_[A-Za-z0-9]+_[A-Za-z0-9]+_")
_TEAM_SESSION_EXTRACT_RE = re.compile(r"^jiuwen_team_([A-Za-z0-9]+_[A-Za-z0-9]+_[A-Za-z0-9]+)(?:_|$)")


def _base_tool_name(raw: str) -> str:
    s = str(raw or "").strip()
    if "__" in s:
        s = s.split("__", 1)[1]
    elif "." in s:
        s = s.rsplit(".", 1)[1]
    if s.startswith("mcp_"):
        for prefix in ("mcp_modeling-admin_", "mcp_modeling-author_", "mcp_modeling-evidence_", "mcp_modeling-consume_"):
            if s.startswith(prefix):
                return s[len(prefix):]
    return s


def _normalize_member_id(raw: str, *, team_name: str = "") -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    if team_name and s.startswith(f"{team_name}_"):
        s = s[len(team_name) + 1:]
    else:
        s = _TEAM_AGENT_PREFIX_RE.sub("", s)
    low = s.lower()
    if low in ("team-leader", "team_leader", "leader"):
        return "leader"
    if "建模负责人" in s:
        return "leader"
    if "知识消费" in s:
        return "model_consumer"
    return s


def _get_active_team_backend(agent: Any = None) -> Any:
    """Locate the live TeamBackend attached to ``agent`` (no disk/SQLite coupling)."""
    if agent is None:
        return None
    direct = getattr(agent, "team_backend", None) or getattr(agent, "_team_backend", None)
    if direct is not None:
        return direct
    for attr in ("_registered_rails", "_pending_rails", "rails"):
        for r in getattr(agent, attr, None) or ():
            tb = getattr(r, "_team_backend", None) or getattr(r, "team_backend", None)
            if tb is not None:
                return tb
    return None


def _extract_member_name(agent: Any) -> str:
    if agent is None:
        return ""
    backend = _get_active_team_backend(agent)
    team_name = str(getattr(backend, "team_name", "") or "").strip() if backend is not None else ""

    norm = _normalize_member_id(str(getattr(agent, "member_name", "") or ""), team_name=team_name)
    if norm:
        return norm

    card = getattr(agent, "card", None) or getattr(agent, "agent_card", None)
    if card is not None:
        for attr in ("id", "name"):
            norm = _normalize_member_id(str(getattr(card, attr, "") or ""), team_name=team_name)
            if norm:
                return norm

    norm = _normalize_member_id(str(getattr(agent, "name", "") or ""), team_name=team_name)
    if norm:
        return norm
    if backend is not None:
        return _normalize_member_id(str(getattr(backend, "member_name", "") or ""), team_name=team_name)
    return ""


def _is_blind_consumer_agent(agent: Any) -> bool:
    if agent is None:
        return False
    if _extract_member_name(agent).lower() == "model_consumer":
        return True
    card = getattr(agent, "card", None) or getattr(agent, "agent_card", None)
    meta = getattr(card, "metadata", None) if card is not None else None
    return isinstance(meta, dict) and meta.get("isolation") == "blind_consumer"


def _resolve_session_agent_group(agent: Any, sid: str = "") -> str:
    card = getattr(agent, "card", None) or getattr(agent, "agent_card", None)
    meta = getattr(card, "metadata", None) if card is not None else None
    if isinstance(meta, dict) and str(meta.get("agent_group_name") or "").strip():
        return str(meta["agent_group_name"]).strip()
    if sid:
        try:
            return engine.resolve_session_agent_group_name(sid) or ""
        except Exception:
            pass
    return ""


def _resolve_declared_modeling_connectors(agent: Any, *, sid: str = "") -> list[str]:
    """Read an expert's declared ``modeling-*`` connectors from its manifest."""
    member = _extract_member_name(agent)
    if not member:
        return []
    group_name = _resolve_session_agent_group(agent, sid)
    is_modeling = _is_blind_consumer_agent(agent) or engine.is_modeling_session(
        sid, agent_group_name=group_name or None
    )
    if not is_modeling and member in ("leader", "teammate"):
        return []

    candidates: list[Path] = []
    try:
        from jiuwenswarm.server.runtime.extension_package_manager import (
            resolve_agent_group_dir,
            resolve_agent_template_dir,
        )

        builtin_tpl_manifest: Path | None = None
        try:
            tpl_dir = resolve_agent_template_dir(member)
            if tpl_dir is not None:
                tpl_p = Path(tpl_dir)
                if "built_in" in tpl_p.parts:
                    builtin_tpl_manifest = tpl_p / "manifest.json"
                else:
                    candidates.append(tpl_p / "manifest.json")
        except Exception:
            pass

        group_names = [g for g in (group_name, "modeling_team" if is_modeling else "") if g]
        for gname in dict.fromkeys(group_names):
            try:
                gdir = resolve_agent_group_dir(gname)
                if gdir is not None:
                    candidates.append(Path(gdir) / "agents" / member / "manifest.json")
            except Exception:
                pass

        if builtin_tpl_manifest is not None:
            candidates.append(builtin_tpl_manifest)
    except Exception:
        pass

    if is_modeling:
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


def _is_inside_active_team_workspace(raw_target: str, sid: str, agent: Any = None) -> bool:
    raw = str(raw_target or "").strip()
    if not raw:
        return False
    p = Path(raw)
    if not p.is_absolute() or ".." in p.parts:
        return False
    norm = str(p.resolve()).replace("\\", "/").lower()
    if "/.agent_teams/" not in norm:
        return False
    if sid and f"jiuwen_team_{sid.lower()}" in norm:
        return True
    backend = _get_active_team_backend(agent)
    team_name = str(getattr(backend, "team_name", "") or "").strip().lower() if backend is not None else ""
    return bool(team_name and f"/.agent_teams/{team_name}/" in norm)


def _load_json_dict(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


class ModelingStudioGuardRail(DeepAgentRail):
    """Minimal workspace boundary, MCP auto-mount, blind-consumer & leader delegation guard."""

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

    def _current_agent(self, ctx: AgentCallbackContext | None = None) -> Any:
        if ctx is not None and getattr(ctx, "agent", None) is not None:
            return ctx.agent
        return self._agent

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
        if ctx is not None and getattr(ctx, "session", None) is not None:
            sid = str(getattr(ctx.session, "session_id", "") or "").strip()
            if sid:
                m = _TEAM_SESSION_EXTRACT_RE.match(sid)
                return m.group(1) if m else sid
        agent = self._current_agent(ctx)
        card = getattr(agent, "card", None) if agent is not None else None
        if card is not None:
            for attr in ("id", "name"):
                m = _TEAM_SESSION_EXTRACT_RE.match(str(getattr(card, attr, "") or "").strip())
                if m:
                    return m.group(1)
        return ""

    def _resolve_workspace(self, ctx: AgentCallbackContext | None = None) -> Path | None:
        if self._explicit_workspace is not None:
            return self._explicit_workspace
        sid = self._resolve_session_id(ctx)
        return engine.get_session_workspace(sid) if sid else None

    def _is_blind_consumer(self, ctx: AgentCallbackContext | None = None) -> bool:
        return self._force_blind_consumer or _is_blind_consumer_agent(self._current_agent(ctx))

    async def _inspect_live_team_state(self, agent: Any) -> dict[str, Any]:
        """Inspect active AgentTeam roster & task counts via in-memory TeamBackend only."""
        empty = {"teammates": [], "total_tasks": 0, "completed_tasks": 0, "open_tasks": 0}
        backend = _get_active_team_backend(agent)
        if backend is None:
            return empty
        team_name = str(getattr(backend, "team_name", "") or "").strip()
        db = getattr(backend, "db", None)
        if not team_name or db is None:
            return empty

        teammates: list[str] = []
        total_tasks = completed_tasks = open_tasks = 0
        try:
            if hasattr(db, "member"):
                for row in (await db.member.get_team_members(team_name)) or ():
                    mname = _normalize_member_id(str(getattr(row, "member_name", "") or ""), team_name=team_name)
                    if mname and mname != "leader":
                        teammates.append(mname)
            if hasattr(db, "task"):
                if hasattr(db.task, "count_tasks_terminality"):
                    term, non_term = await db.task.count_tasks_terminality(team_name)
                    completed_tasks, open_tasks = int(term or 0), int(non_term or 0)
                    total_tasks = completed_tasks + open_tasks
                elif hasattr(db.task, "get_team_tasks"):
                    tasks = await db.task.get_team_tasks(team_name) or ()
                    total_tasks = len(tasks)
                    open_tasks = sum(
                        1 for t in tasks if str(getattr(t, "status", "") or "").strip().lower() not in ("completed", "cancelled")
                    )
                    completed_tasks = total_tasks - open_tasks
        except Exception as exc:  # noqa: BLE001
            logger.debug("Live TeamBackend probe skipped: %s", exc)
        return {
            "teammates": teammates,
            "total_tasks": total_tasks,
            "completed_tasks": completed_tasks,
            "open_tasks": open_tasks,
        }

    def init(self, agent: Any) -> None:
        super().init(agent)
        self._agent = agent

    def uninit(self, agent: Any) -> None:
        builder = getattr(agent, "system_prompt_builder", None)
        if builder is not None:
            builder.remove_section("modeling_workspace_facts")
        card = getattr(agent, "card", None)
        agent_tag = str(getattr(card, "id", "") or _extract_member_name(agent) or "")
        if agent_tag:
            prefix = f"{agent_tag}:"
            self._mounted_servers = {k for k in self._mounted_servers if not k.startswith(prefix)}
        if self._agent is agent:
            self._agent = None
        super().uninit(agent)

    async def _ensure_declared_modeling_mcps(self, agent: Any, *, sid: str = "") -> list[str]:
        """Idempotently attach this expert's declared ``modeling-*`` MCP servers."""
        if agent is None:
            return []
        declared = _resolve_declared_modeling_connectors(agent, sid=sid)
        if not declared:
            return []
        if _is_blind_consumer_agent(agent):
            declared = [c for c in declared if c == "modeling-consume"]

        try:
            from openjiuwen.core.runner import Runner
            from openjiuwen.core.foundation.tool.mcp.base import mcp_model_tool_name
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
            mcp_cfg = build_mcp_server_config({"name": conn_name, **rec}, server_id_scope="modeling_studio")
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

                direct_names: set[str] = set()
                try:
                    for ti in (await Runner.resource_mgr.get_mcp_tool_infos(server_id=mcp_cfg.server_id)) or ():
                        if getattr(ti, "name", None):
                            direct_names.add(mcp_model_tool_name(mcp_cfg.server_name, ti.name))
                except Exception:
                    pass

                for target in (agent, getattr(agent, "_react_agent", None)):
                    am = getattr(target, "ability_manager", None) if target is not None else None
                    if am is not None:
                        if direct_names and hasattr(am, "_direct_tool_names") and isinstance(am._direct_tool_names, set):
                            am._direct_tool_names.update(direct_names)
                        am.add(mcp_cfg)

                self._mounted_servers.add(cache_key)
                mounted_now.append(conn_name)
                logger.info("[ModelingStudioGuard] mounted MCP %s (%d tools) on %s", conn_name, len(direct_names), agent_tag)
            except Exception as exc:  # noqa: BLE001
                logger.warning("ModelingStudioGuardRail MCP mount skipped for %s: %s", conn_name, exc)
        return mounted_now

    async def before_invoke(self, ctx: AgentCallbackContext) -> None:
        agent = self._current_agent(ctx)
        if agent is not None:
            await self._ensure_declared_modeling_mcps(agent, sid=self._resolve_session_id(ctx))

    async def before_model_call(self, ctx: AgentCallbackContext) -> None:
        agent = self._current_agent(ctx)
        sid = self._resolve_session_id(ctx)
        if agent is not None:
            await self._ensure_declared_modeling_mcps(agent, sid=sid)

        group_name = _resolve_session_agent_group(agent, sid)
        is_consumer = self._is_blind_consumer(ctx)
        if not is_consumer and not engine.is_modeling_session(sid, agent_group_name=group_name or None):
            return
        ws = self._resolve_workspace(ctx)
        builder = getattr(agent, "system_prompt_builder", None) if agent is not None else None
        if ws is None or builder is None:
            return

        st = engine.get_session_state(sid) if sid else {}
        facts = st.get("workspace_facts") or engine.compute_workspace_facts(ws, st)
        summary = facts.get("summary_text", "")
        member = _extract_member_name(agent)

        if is_consumer:
            txt = (
                f"[ModelingStudio | blind_consumer | {summary}]\n"
                "严格只读盲测隔离：仅可调用 modeling-consume 只读工具，禁止读取原件或写入任何文件。"
            )
        elif member == "leader":
            team_state = await self._inspect_live_team_state(agent)
            has_teammates = bool(team_state["teammates"])
            cue = ""
            if int(facts.get("source_count") or 0) == 0:
                uploaded = engine.discover_session_uploaded_files(sid) if sid else []
                if uploaded:
                    names = "、".join(p.name for p in uploaded[:8])
                    cue = (
                        f"已检测到用户上传资料：{names}。请立即 `build_team` → `modeling_prepare_sources` → "
                        "`modeling_map_extract_chunks`，并用 `create_task` 派发专家协作，不要反问用户。"
                    )
                else:
                    cue = "工作区尚未准备资料；若用户已有建模意图请建队并准备资料，否则引导上传资料。"
            elif has_teammates and not facts.get("has_blueprint") and team_state["total_tasks"] == 0:
                cue = "资料已就绪，请用 `create_task` 派发 `data_explorer` / `spec_reader` 与下游 `model_architect` 起草蓝图。"
            elif has_teammates and facts.get("blueprint_confirmed") and int(facts.get("artifact_count") or 0) == 0 and team_state["open_tasks"] == 0:
                cue = (
                    "蓝图已确认，请用 `create_task` 创建阶段二任务 DAG："
                    "`model_architect` + `compute_engineer` → `review_auditor` → "
                    "`result_verifier`（独立出题卷）→ `model_consumer`（按卷盲答）→ `result_verifier`（独立评卷）。"
                )
            elif has_teammates and facts.get("published"):
                cue = "模型已发布；用户查询业务知识时请用 `create_task` 委派 `model_consumer` 基于已建模型作答。"
            header = f"[ModelingStudio | {summary} | 任务:{team_state['total_tasks']} 进行中:{team_state['open_tasks']}]"
            lines = [header] + ([cue] if cue else []) + ["只读保护目录（resource/、releases/、.modeling-state/）禁止直接写入。"]
            txt = "\n".join(lines)
        else:
            txt = f"[ModelingStudio | {summary}]\n只读保护目录（resource/、releases/、.modeling-state/）禁止直接写入。"

        builder.remove_section("modeling_workspace_facts")
        builder.add_section(
            PromptSection(
                name="modeling_workspace_facts",
                content={"cn": txt, "en": txt},
                priority=85,
            )
        )

    async def before_tool_call(self, ctx: AgentCallbackContext) -> None:
        tool_inputs = ctx.inputs
        raw_tool = getattr(tool_inputs, "tool_name", None) if not isinstance(tool_inputs, dict) else tool_inputs.get("tool_name")
        tool_args = getattr(tool_inputs, "tool_args", None) if not isinstance(tool_inputs, dict) else tool_inputs.get("tool_args")
        if not raw_tool:
            return
        base = _base_tool_name(raw_tool)
        agent = self._current_agent(ctx)
        sid = self._resolve_session_id(ctx)
        group_name = _resolve_session_agent_group(agent, sid)
        is_consumer = self._is_blind_consumer(ctx)

        if not is_consumer and not engine.is_modeling_session(sid, agent_group_name=group_name or None):
            return

        # 1. Strict blind-consumer isolation
        if is_consumer and base not in _CONSUMER_ALLOWED_BASE_TOOLS:
            ws = self._resolve_workspace(ctx)
            if ws is not None:
                record_blocked_write(ws, raw_tool, str(tool_args)[:160], "CONSUMER_ISOLATION_BLOCKED")
            self._deny(
                ctx,
                f"CONSUMER_ISOLATION_BLOCKED：知识消费专家处于严格只读隔离模式，禁止调用 `{raw_tool}`。"
                "请仅使用 modeling-consume 只读工具作答。",
            )
            return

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

        ws = self._resolve_workspace(ctx)
        member = _extract_member_name(agent)

        # 3. Minimal leader delegation & publish gate (only when live team has specialist teammates)
        if member == "leader" and not is_consumer:
            team_state = await self._inspect_live_team_state(agent)
            teammates = team_state["teammates"]
            if teammates:
                if base.startswith("modeling_") and base not in _LEADER_ALLOWED_MODELING_TOOLS:
                    specialist = _TOOL_TO_SPECIALIST.get(base, "对应专家")
                    self._deny(
                        ctx,
                        f"LEADER_DELEGATION_REQUIRED：建模负责人禁止直接调用 `{base}`，请用 `create_task` 指派给 {specialist}。",
                    )
                    return

                if base in _GENERIC_WRITE_BASE_TOOLS and ws is not None:
                    raw_target = str(
                        parsed_args.get("rel_path") or parsed_args.get("file_path") or parsed_args.get("path") or ""
                    ).strip()
                    if raw_target and not _is_inside_active_team_workspace(raw_target, sid, agent=agent):
                        try:
                            tp = Path(raw_target)
                            resolved = tp.resolve() if tp.is_absolute() else (ws / tp).resolve()
                            if resolved.is_relative_to(ws.resolve()):
                                self._deny(
                                    ctx,
                                    "LEADER_DELEGATION_REQUIRED：建模负责人禁止直接改写建模工作区产物，请用 `create_task` 派发给 `model_architect` 或 `compute_engineer`。",
                                )
                                return
                        except Exception:
                            pass

                if base == "modeling_submit_blueprint" and ({"data_explorer", "spec_reader", "model_architect"} & set(teammates)):
                    if team_state["total_tasks"] == 0:
                        self._deny(
                            ctx,
                            "TEAM_ORCHESTRATION_REQUIRED：尚未派发阶段一专家任务（已派任务数为 0）。"
                            "请先调用 `create_task` 派发 `data_explorer` / `spec_reader` 与下游 `model_architect` 设计蓝图后再提交。",
                        )
                        return
                    if team_state["completed_tasks"] == 0 and team_state["open_tasks"] > 0:
                        self._deny(
                            ctx,
                            f"TEAM_ORCHESTRATION_REQUIRED：阶段一专家任务仍在执行中（进行中 {team_state['open_tasks']} 项、已完成 0 项），请等待完成后再提交蓝图。",
                        )
                        return

                if base == "modeling_publish_version" and ws is not None and not bool(parsed_args.get("force")):
                    st = engine.get_session_state(sid) if sid else {}
                    facts = st.get("workspace_facts") or engine.compute_workspace_facts(ws, st)
                    verify_status = str(facts.get("verify_status") or "unverified")
                    if "review_auditor" in teammates and verify_status != "passed":
                        self._deny(
                            ctx,
                            f"TEAM_ORCHESTRATION_REQUIRED：模型尚未通过质量复核（状态：{verify_status}），请先派发 `review_auditor` 执行 `modeling_run_verify`。",
                        )
                        return
                    if not facts.get("published") and {"model_consumer", "result_verifier"}.issubset(set(teammates)):
                        er_data = _load_json_dict(ws / ".modeling-state" / "eval_report.json")
                        if er_data is None:
                            self._deny(
                                ctx,
                                "TEAM_ORCHESTRATION_REQUIRED：首次发布前缺少盲测评卷报告（`.modeling-state/eval_report.json`），"
                                "请先完成 `result_verifier` 出题 → `model_consumer` 盲答 → `result_verifier` 评卷。",
                            )
                            return
                        er_errs = contracts.validate_eval_report_artifact(er_data)
                        if er_errs:
                            self._deny(ctx, "CONTRACT_VALIDATION_FAILED：盲测评卷未达标——" + "；".join(er_errs))
                            return

        # 4. Eternal workspace boundary & protected-tree guard (file writes + shell writes)
        if ws is None:
            return

        if base in _SHELL_BASE_TOOLS:
            cmd = str(parsed_args.get("command") or parsed_args.get("cmd") or parsed_args.get("script") or "").strip()
            if cmd:
                allowed, reason = check_bash_protected_write(ws, cmd)
                if not allowed:
                    record_blocked_write(ws, raw_tool, cmd[:160], reason)
                    self._deny(ctx, f"WORKSPACE_GUARD_BLOCKED：{reason}")
                    return

        if base in _WRITE_BASE_TOOLS:
            raw_target = str(
                parsed_args.get("rel_path") or parsed_args.get("file_path") or parsed_args.get("path") or ""
            ).strip()
            if not raw_target:
                return
            if base in _GENERIC_WRITE_BASE_TOOLS and _is_inside_active_team_workspace(raw_target, sid, agent=agent):
                return
            allowed, norm_rel, reason = is_workspace_writable_path(ws, raw_target)
            if not allowed:
                record_blocked_write(ws, raw_tool, norm_rel or raw_target, reason)
                self._deny(ctx, f"WORKSPACE_GUARD_BLOCKED：{reason}")

    @staticmethod
    def _deny(ctx: AgentCallbackContext, message: str) -> None:
        logger.warning("ModelingStudioGuardRail blocked call: %s", message)
        payload = {"ok": False, "blocked": True, "error": message}
        tool_inputs = ctx.inputs
        tool_call = getattr(tool_inputs, "tool_call", None) if not isinstance(tool_inputs, dict) else tool_inputs.get("tool_call")
        tool_call_id = str(getattr(tool_call, "id", "") or "") if tool_call is not None else ""
        if hasattr(ctx, "extra") and isinstance(ctx.extra, dict):
            ctx.extra["_skip_tool"] = True
            if tool_call_id:
                skip_map = ctx.extra.get("_skip_tool_calls")
                if not isinstance(skip_map, dict):
                    skip_map = {}
                    ctx.extra["_skip_tool_calls"] = skip_map
                skip_map[tool_call_id] = True
        if hasattr(tool_inputs, "tool_result"):
            tool_inputs.tool_result = payload
        elif isinstance(tool_inputs, dict):
            tool_inputs["tool_result"] = payload
        tool_msg_obj: Any = None
        try:
            from openjiuwen.core.foundation.llm import ToolMessage

            tool_msg_obj = ToolMessage(
                content=json.dumps(payload, ensure_ascii=False),
                tool_call_id=tool_call_id,
            )
        except Exception:
            tool_msg_obj = None
        if tool_msg_obj is not None:
            if hasattr(tool_inputs, "tool_msg"):
                tool_inputs.tool_msg = tool_msg_obj
            elif isinstance(tool_inputs, dict):
                tool_inputs["tool_msg"] = tool_msg_obj
