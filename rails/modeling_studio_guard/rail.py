"""Global flow-free safety & team-orchestration rail for Modeling Studio (installed via WorkSwarm PLUGIN_RAILS).

Enforces invariants across ALL modeling experts — including newly created user
experts in AgentEditor:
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
6. Leader delegation & team orchestration: in ``modeling_team`` sessions with active
   specialists on roster, ``leader`` only runs ``modeling-admin`` governance/status
   tools and must orchestrate specialists via ``create_task`` instead of bypassing
   discovery, authoring, verification, or blind evaluation.
7. Injects compact objective workspace & team-orchestration facts in ``before_model_call``.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from pathlib import Path
from typing import Any

from openjiuwen.core.single_agent.prompts.builder import PromptSection
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext
from openjiuwen.harness.rails.base import DeepAgentRail

from jiuwenswarm.extensions.modeling_studio.backend import contracts, engine
from jiuwenswarm.extensions.modeling_studio.backend.core.workspace_guard import (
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
    # modeling-consume (8 strict read-only tools)
    "modeling_get_status",
    "modeling_query_snapshot",
    "modeling_search_ontology",
    "modeling_query_abox",
    "modeling_get_instances",
    "modeling_run_compute_unit",
    "modeling_ask_consumer",
    "modeling_batch_answer_cases",
    # Progressive tool discovery (only searches tools already in this agent's ability_manager)
    "tool_search",
    # Team coordination primitives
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

_TEAM_AGENT_PREFIX_RE = re.compile(
    r"^jiuwen_team_[A-Za-z0-9]+_[A-Za-z0-9]+_[A-Za-z0-9]+_"
)
_TEAM_SESSION_EXTRACT_RE = re.compile(
    r"^jiuwen_team_([A-Za-z0-9]+_[A-Za-z0-9]+_[A-Za-z0-9]+)(?:_|$)"
)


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


def _normalize_member_id(raw: str, *, team_name: str = "") -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    if ":" in s:
        s = s.rsplit(":", 1)[-1]
    if team_name and s.startswith(f"{team_name}_"):
        s = s[len(team_name) + 1 :]
    s = _TEAM_AGENT_PREFIX_RE.sub("", s)
    low = s.lower()
    if low in ("team-leader", "team_leader", "leader") or low.endswith(
        ("_team-leader", "_team_leader", "_leader")
    ):
        return "leader"
    for known in (
        "data_explorer",
        "spec_reader",
        "model_architect",
        "compute_engineer",
        "review_auditor",
        "model_consumer",
        "result_verifier",
    ):
        if low == known or low.endswith(f"_{known}") or low.endswith(f"-{known}"):
            return known
    return s


def _get_active_team_backend(agent: Any = None) -> Any:
    """Locate the live TeamBackend attached to ``agent`` (via TeamToolRail/TeamPolicyRail)."""
    if agent is not None:
        direct = getattr(agent, "team_backend", None) or getattr(agent, "_team_backend", None)
        if direct is not None:
            return direct
        for attr in ("_registered_rails", "_pending_rails", "rails"):
            rails = getattr(agent, attr, None)
            if not rails:
                continue
            for r in rails:
                tb = getattr(r, "_team_backend", None) or getattr(r, "team_backend", None)
                if tb is not None:
                    return tb
    return None


def _read_team_state_from_db(sid: str, ws: Path | None = None) -> dict[str, Any]:
    """Read-only SQLite fallback to inspect active team roster & tasks when backend handle is absent."""
    empty = {
        "has_team": False,
        "teammates": [],
        "unstarted": [],
        "total_tasks": 0,
        "completed_tasks": 0,
        "open_tasks": 0,
    }
    if not sid:
        return empty
    candidates: list[Path] = []
    if ws is not None:
        for parent in ws.parents:
            if parent.name == "domain":
                candidates.append(parent / ".agent_teams" / "team.db")
                break
    try:
        from jiuwenswarm.common.utils import get_domain_data_dir

        candidates.append(Path(get_domain_data_dir()) / ".agent_teams" / "team.db")
    except Exception:
        pass

    db_path = next((p for p in candidates if p.is_file()), None)
    if db_path is None:
        return empty

    team_name = f"jiuwen_team_{sid}"
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=0.5)
        cur = conn.cursor()
        row = cur.execute(
            "SELECT 1 FROM team_info WHERE team_name = ? LIMIT 1",
            (team_name,),
        ).fetchone()
        if row is None:
            return empty

        teammates: list[str] = []
        unstarted: list[str] = []
        for mname_raw, status_raw in cur.execute(
            "SELECT member_name, status FROM team_member WHERE team_name = ?",
            (team_name,),
        ).fetchall():
            mname = _normalize_member_id(str(mname_raw or ""), team_name=team_name)
            if not mname or mname == "leader":
                continue
            teammates.append(mname)
            if str(status_raw or "").strip().lower() == "unstarted":
                unstarted.append(mname)

        total_tasks = 0
        completed_tasks = 0
        open_tasks = 0
        task_tables = [
            r[0]
            for r in cur.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'team_task_%'"
            ).fetchall()
            if re.fullmatch(r"team_task_[A-Za-z0-9_]+", str(r[0] or ""))
            and not str(r[0]).startswith("team_task_dependency_")
        ]
        for tbl in task_tables:
            for (st_raw,) in cur.execute(
                f"SELECT status FROM {tbl} WHERE team_name = ?",
                (team_name,),
            ).fetchall():
                total_tasks += 1
                if str(st_raw or "").strip().lower() in ("completed", "cancelled"):
                    completed_tasks += 1
                else:
                    open_tasks += 1

        return {
            "has_team": True,
            "teammates": teammates,
            "unstarted": unstarted,
            "total_tasks": total_tasks,
            "completed_tasks": completed_tasks,
            "open_tasks": open_tasks,
        }
    except Exception:
        return empty
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _extract_member_name(agent: Any) -> str:
    if agent is None:
        return ""
    backend = _get_active_team_backend(agent)
    team_name = str(getattr(backend, "team_name", "") or "").strip() if backend is not None else ""

    # 1. Explicit member_name on agent
    val = str(getattr(agent, "member_name", "") or "").strip()
    if val:
        norm = _normalize_member_id(val, team_name=team_name)
        if norm:
            return norm

    # 2. card.id BEFORE card.name (in WorkSwarm Team mode card.name is localized Chinese display name
    #    like "建模负责人", whereas card.id is "jiuwen_team_web_<sid>_team-leader" / "..._data_explorer")
    card = getattr(agent, "card", None) or getattr(agent, "agent_card", None)
    if card is not None:
        for attr in ("id", "name"):
            val = str(getattr(card, attr, "") or "").strip()
            if val:
                norm = _normalize_member_id(val, team_name=team_name)
                if norm:
                    return norm

    # 3. Fallback to agent.name or active team backend member_name
    val = str(getattr(agent, "name", "") or "").strip()
    if val:
        norm = _normalize_member_id(val, team_name=team_name)
        if norm:
            return norm
    if backend is not None:
        bmem = str(getattr(backend, "member_name", "") or "").strip()
        if bmem:
            return _normalize_member_id(bmem, team_name=team_name)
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


def _resolve_session_agent_group(agent: Any, sid: str = "") -> str:
    """Resolve active AgentGroup name from agent metadata or WorkSwarm session metadata."""
    card = getattr(agent, "card", None) or getattr(agent, "agent_card", None)
    meta = getattr(card, "metadata", None) if card is not None else None
    if isinstance(meta, dict):
        gn = str(meta.get("agent_group_name") or "").strip()
        if gn:
            return gn
    if sid:
        try:
            gn = engine.resolve_session_agent_group_name(sid)
            if gn:
                return gn
        except Exception:
            pass
    return ""


def _resolve_declared_modeling_connectors(agent: Any, *, sid: str = "") -> list[str]:
    """Read an expert's declared ``modeling-*`` connectors from its installed manifest.

    Avoids polluting unrelated non-modeling sessions (e.g. generic ``leader`` in
    a plain coding team) by only falling back to ``modeling_team`` when the
    session is actually a Modeling Studio session or the member is a standalone
    custom modeling template / blind consumer.
    """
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

        # 1. User-created local standalone template override takes precedence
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

        # 2. Installed agent_group member manifest (prefer active session group)
        group_names: list[str] = []
        if group_name:
            group_names.append(group_name)
        if is_modeling and "modeling_team" not in group_names:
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

        # 3. Installed built_in standalone template fallback
        if builtin_tpl_manifest is not None:
            candidates.append(builtin_tpl_manifest)
    except Exception:
        pass

    # 3. Companion resource root fallback (repo / bundled layout, modeling sessions only)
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
    """Allow teammates and leader to write intermediate handoff notes inside their own AgentTeam workspace."""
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
    if team_name and f"/.agent_teams/{team_name}/" in norm:
        return True
    return False


_TASK_COMPLETE_BASE_TOOLS = frozenset({
    "claim_task",
    "member_complete_task",
    "complete_task",
    "finish_task",
})


def _get_team_workspace_dirs(sid: str, agent: Any = None, ws: Path | None = None) -> list[Path]:
    """Return candidate team-workspace directories for the active modeling team session."""
    dirs: list[Path] = []
    seen: set[str] = set()

    def _add(p: Path | None) -> None:
        if p is None:
            return
        try:
            rp = p.resolve()
        except Exception:
            return
        key = str(rp).lower()
        if key not in seen and rp.is_dir():
            seen.add(key)
            dirs.append(rp)

    team_names: list[str] = []
    if agent is not None:
        cfg = getattr(agent, "_agent_config", None) or getattr(agent, "config", None)
        for aw in (
            getattr(cfg, "workspace", None) if cfg is not None else None,
            getattr(agent, "workspace", None),
            getattr(agent, "_workspace", None),
        ):
            aw_root = getattr(aw, "root_path", None) if aw is not None else None
            if aw_root:
                p = Path(str(aw_root))
                _add(p)
                if p.name != "team-workspace" and (p / "team-workspace").is_dir():
                    _add(p / "team-workspace")
        backend = _get_active_team_backend(agent)
        tn = str(getattr(backend, "team_name", "") or "").strip() if backend is not None else ""
        if tn:
            team_names.append(tn)

    if sid and f"jiuwen_team_{sid}" not in team_names:
        team_names.append(f"jiuwen_team_{sid}")

    if ws is not None and team_names:
        for parent in ws.parents:
            if parent.name == "domain":
                for tn in team_names:
                    _add(parent / ".agent_teams" / tn / "team-workspace")
                break

    if team_names:
        try:
            from jiuwenswarm.common.utils import get_domain_data_dir

            dom = Path(get_domain_data_dir())
            for tn in team_names:
                _add(dom / ".agent_teams" / tn / "team-workspace")
        except Exception:
            pass
    return dirs


def _load_workspace_schema_context(ws: Path | None) -> tuple[list[str], bool]:
    """Return (known_table_names, has_text_documents) from prepared workspace metadata."""
    known_tables: list[str] = []
    has_documents = False
    if ws is None:
        return known_tables, has_documents
    sp_path = ws / "resource" / "schema_profile.json"
    if sp_path.is_file():
        try:
            sp = json.loads(sp_path.read_text(encoding="utf-8"))
            tables = sp.get("tables") or {}
            if isinstance(tables, dict):
                known_tables = [str(k).strip() for k in tables.keys() if str(k).strip()]
        except Exception:
            pass
    cm_path = ws / "resource" / "corpus_manifest.json"
    if cm_path.is_file():
        try:
            cm = json.loads(cm_path.read_text(encoding="utf-8"))
            docs = cm.get("documents") or []
            has_documents = bool(docs)
        except Exception:
            pass
    return known_tables, has_documents


def _load_json_dict(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _coerce_json_arg(val: Any) -> Any:
    if isinstance(val, str):
        s = val.strip()
        if s.startswith(("{", "[")):
            try:
                return json.loads(s)
            except Exception:
                return val
    return val


def _validate_contract_json_payload(
    kind: str,
    payload: Any,
    *,
    ws: Path | None = None,
) -> list[str]:
    known_tables, has_documents = _load_workspace_schema_context(ws)
    if kind == "data_exploration_report":
        return contracts.validate_data_exploration_report(payload, expected_tables=known_tables)
    if kind == "spec_reading_report":
        return contracts.validate_spec_reading_report(payload, has_documents=has_documents)
    if kind == "blueprint":
        return contracts.validate_blueprint_payload(
            payload,
            known_tables=known_tables,
            has_documents=has_documents,
            strict=True,
        )
    if kind == "compute_report":
        return contracts.validate_compute_report(payload)
    if kind == "review_report":
        vr = _load_json_dict(ws / ".modeling-state" / "verify_report.json") if ws else None
        return contracts.validate_review_report(payload, verify_report=vr)
    if kind == "eval_references":
        ans_payload = _load_json_dict(ws / ".modeling-state" / "eval_answers.json") if ws else None
        answers = list(ans_payload.get("answers") or []) if ans_payload else None
        return contracts.validate_eval_references_payload(payload, answers=answers)
    return []


def _validate_specialist_completion(
    member: str,
    *,
    sid: str,
    ws: Path | None,
    agent: Any,
    summary_text: str = "",
) -> str | None:
    """Enforce inter-expert output contract before allowing a specialist to mark its task completed."""
    if ws is None:
        return None
    st = engine.get_session_state(sid) if sid else {}
    facts = st.get("workspace_facts") or engine.compute_workspace_facts(ws, st)
    tw_dirs = _get_team_workspace_dirs(sid, agent=agent, ws=ws)
    search_dirs = [*tw_dirs, ws]

    def _require_json_handoff(kind: str) -> str | None:
        canonical = contracts.CANONICAL_FILES[kind]
        fp = contracts.find_latest_handoff_json(search_dirs, kind, summary_text=summary_text)
        if fp is None:
            return contracts.format_contract_rejection(
                kind,
                [f"尚未在团队共享输出目录中找到合规交接文件 `{canonical}`。请先落盘该文件后再标记任务完成。"],
            )
        try:
            data = json.loads(fp.read_text(encoding="utf-8"))
        except Exception as exc:
            return contracts.format_contract_rejection(
                kind,
                [f"交接文件 JSON 语法无效：{exc}"],
                file_hint=str(fp),
            )
        errs = _validate_contract_json_payload(kind, data, ws=ws)
        if errs:
            return contracts.format_contract_rejection(kind, errs, file_hint=str(fp))
        return None

    if member == "data_explorer":
        return _require_json_handoff("data_exploration_report")

    if member == "spec_reader":
        return _require_json_handoff("spec_reading_report")

    if member == "model_architect":
        if not bool(facts.get("blueprint_confirmed")):
            return _require_json_handoff("blueprint")
        if int(facts.get("artifact_count") or 0) <= 0:
            return (
                "CONTRACT_VALIDATION_FAILED：阶段二本体构建尚未落盘任何模型文档（`artifact_count == 0`）。"
                "请先调用 `modeling_batch_generate_artifacts`（或 `modeling_write_artifact`）生成本体模型文档并按需抽取 ABox 实例后，再标记任务完成。"
            )
        return None

    if member == "compute_engineer":
        unit_count = int(facts.get("compute_unit_count") or 0)
        fp = contracts.find_latest_handoff_json(search_dirs, "compute_report", summary_text=summary_text)
        if fp is not None:
            try:
                data = json.loads(fp.read_text(encoding="utf-8"))
            except Exception as exc:
                return contracts.format_contract_rejection(
                    "compute_report", [f"交接文件 JSON 语法无效：{exc}"], file_hint=str(fp)
                )
            errs = contracts.validate_compute_report(data)
            if errs:
                return contracts.format_contract_rejection("compute_report", errs, file_hint=str(fp))
            if str(data.get("status") or "").lower() == "completed" and unit_count <= 0:
                return contracts.format_contract_rejection(
                    "compute_report",
                    ['`compute_report.json` 声明 `status="completed"`，但工作区中尚未生成任何计算单元（`.modeling-state/compute_unit_*.json` 为 0）。请先调用 `modeling_generate_compute_unit` 生成并试算，或改为 `status="not_applicable"`。'],
                    file_hint=str(fp),
                )
            return None
        if unit_count >= 1:
            return None
        return contracts.format_contract_rejection(
            "compute_report",
            [
                "工作区尚未生成任何计算单元，也未找到 `compute_report.json`。"
                '请调用 `modeling_plan_compute_modules` + `modeling_generate_compute_unit` 生成试算，或若确无定量计算需求请落盘 `compute_report.json`（`status="not_applicable"`）后再完成任务。'
            ],
        )

    if member == "review_auditor":
        vr_path = ws / ".modeling-state" / "verify_report.json"
        if not vr_path.is_file():
            return (
                "CONTRACT_VALIDATION_FAILED：质量复核员尚未执行 `modeling_run_verify`（缺少 `.modeling-state/verify_report.json`）。"
                "请先调用 `modeling_run_verify` 完成全量规范校验并落盘 `review_report.json` 后，再标记任务完成。"
            )
        if bool(facts.get("needs_reverify")):
            return (
                "CONTRACT_VALIDATION_FAILED：模型文档在最近一次校验后已发生变更（`needs_reverify=true`）。"
                "请重新调用 `modeling_run_verify` 并更新 `review_report.json` 后，再标记任务完成。"
            )
        return _require_json_handoff("review_report")

    if member == "model_consumer":
        published = bool(facts.get("published"))
        if not published:
            ans_path = ws / ".modeling-state" / "eval_answers.json"
            if not ans_path.is_file():
                return (
                    "CONTRACT_VALIDATION_FAILED：阶段二盲测尚未生成答卷（缺少 `.modeling-state/eval_answers.json`）。"
                    '请调用 `modeling_batch_answer_cases(cases=[{"id":"q1","question":"..."}, ...])` 完成盲测作答后再标记任务完成。'
                )
            try:
                ans_data = json.loads(ans_path.read_text(encoding="utf-8"))
            except Exception as exc:
                return f"CONTRACT_VALIDATION_FAILED：`.modeling-state/eval_answers.json` 无法解析：{exc}，请重新调用 `modeling_batch_answer_cases`。"
            errs = contracts.validate_eval_answers_artifact(ans_data)
            if errs:
                return "CONTRACT_VALIDATION_FAILED：" + "；".join(errs)
            return None
        # Post-publication business Q&A: require substantive answer in summary
        if len(str(summary_text or "").strip()) < 15:
            return (
                "CONTRACT_VALIDATION_FAILED：业务知识问答完成摘要过短或为空。"
                "请基于已检索的模型内容在 `summary` 中给出完整、准确的业务解答后再标记任务完成。"
            )
        return None

    if member == "result_verifier":
        er_path = ws / ".modeling-state" / "eval_report.json"
        if not er_path.is_file():
            return (
                "CONTRACT_VALIDATION_FAILED：结果核验员尚未产出独立评卷报告（缺少 `.modeling-state/eval_report.json`）。"
                "请先查阅原始资料构造全部题目的标准 `references`，调用 `modeling_grade_answers(references=...)` 完成独立评卷后再标记任务完成。"
            )
        try:
            er_data = json.loads(er_path.read_text(encoding="utf-8"))
        except Exception as exc:
            return f"CONTRACT_VALIDATION_FAILED：`.modeling-state/eval_report.json` 无法解析：{exc}，请重新调用 `modeling_grade_answers`。"
        errs = contracts.validate_eval_report_artifact(er_data)
        if errs:
            return "CONTRACT_VALIDATION_FAILED：" + "；".join(errs)
        return None

    return None


class ModelingStudioGuardRail(DeepAgentRail):
    """Global workspace boundary, MCP connector mounting, session_id injection, leader delegation & blind-consumer guard."""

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
        """Always prefer ``ctx.agent`` so even a shared rail instance never leaks identity across members."""
        if ctx is not None:
            ctx_agent = getattr(ctx, "agent", None)
            if ctx_agent is not None:
                return ctx_agent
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
        if ctx is not None:
            sess = getattr(ctx, "session", None)
            if sess is not None:
                sid = str(getattr(sess, "session_id", "") or "").strip()
                if sid:
                    m = _TEAM_SESSION_EXTRACT_RE.match(sid)
                    return m.group(1) if m else sid
        agent = self._current_agent(ctx)
        card = getattr(agent, "card", None) if agent is not None else None
        if card is not None:
            for attr in ("id", "name"):
                val = str(getattr(card, attr, "") or "").strip()
                m = _TEAM_SESSION_EXTRACT_RE.match(val)
                if m:
                    return m.group(1)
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
        return _is_blind_consumer_agent(self._current_agent(ctx))

    async def _inspect_team_orchestration_state(
        self,
        agent: Any,
        sid: str,
        ws: Path | None = None,
    ) -> dict[str, Any]:
        """Inspect active AgentTeam roster & task counts without hard-failing when absent."""
        backend = _get_active_team_backend(agent)
        if backend is not None:
            team_name = str(getattr(backend, "team_name", "") or "").strip()
            if team_name:
                teammates: list[str] = []
                unstarted: list[str] = []
                total_tasks = 0
                completed_tasks = 0
                open_tasks = 0
                try:
                    db = getattr(backend, "db", None)
                    if db is not None and hasattr(db, "member"):
                        rows = await db.member.get_team_members(team_name)
                        for row in rows or ():
                            mname = _normalize_member_id(
                                str(getattr(row, "member_name", "") or ""),
                                team_name=team_name,
                            )
                            if not mname or mname == "leader":
                                continue
                            teammates.append(mname)
                            if str(getattr(row, "status", "") or "").strip().lower() == "unstarted":
                                unstarted.append(mname)
                    if db is not None and hasattr(db, "task"):
                        if hasattr(db.task, "count_tasks_terminality"):
                            term, non_term = await db.task.count_tasks_terminality(team_name)
                            completed_tasks = int(term or 0)
                            open_tasks = int(non_term or 0)
                            total_tasks = completed_tasks + open_tasks
                        elif hasattr(db.task, "get_team_tasks"):
                            tasks = await db.task.get_team_tasks(team_name)
                            total_tasks = len(tasks or ())
                            open_tasks = sum(
                                1
                                for t in (tasks or ())
                                if str(getattr(t, "status", "") or "").strip().lower()
                                not in ("completed", "cancelled")
                            )
                            completed_tasks = total_tasks - open_tasks
                    return {
                        "has_team": bool(teammates),
                        "teammates": teammates,
                        "unstarted": unstarted,
                        "total_tasks": total_tasks,
                        "completed_tasks": completed_tasks,
                        "open_tasks": open_tasks,
                    }
                except Exception as exc:  # noqa: BLE001
                    logger.debug("Live TeamBackend probe fallback to sqlite: %s", exc)
        return _read_team_state_from_db(sid, ws=ws)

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
        member = _extract_member_name(agent)
        declared = _resolve_declared_modeling_connectors(agent, sid=sid)
        if not declared:
            logger.debug(
                "[ModelingStudioGuard] no declared modeling MCPs for member=%r (card=%r)",
                member,
                getattr(getattr(agent, "card", None), "id", None),
            )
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

                # Mark this expert's declared modeling-* MCP tools as DIRECT exposure so
                # progressive-tool agents see their core modeling tools immediately without
                # extra tool_search round-trips.
                direct_names: set[str] = set()
                try:
                    tool_infos = await Runner.resource_mgr.get_mcp_tool_infos(server_id=mcp_cfg.server_id)
                    for ti in tool_infos or ():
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
                logger.info(
                    "[ModelingStudioGuard] mounted MCP %s (%d tools) on %s",
                    conn_name,
                    len(direct_names),
                    agent_tag,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("ModelingStudioGuardRail MCP mount skipped for %s: %s", conn_name, exc)

        return mounted_now

    async def before_invoke(self, ctx: AgentCallbackContext) -> None:
        agent = self._current_agent(ctx)
        sid = self._resolve_session_id(ctx)
        if agent is not None:
            await self._ensure_declared_modeling_mcps(agent, sid=sid)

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
        if ws is None:
            return
        builder = getattr(agent, "system_prompt_builder", None) if agent is not None else None
        if builder is None:
            return
        st = engine.get_session_state(sid) if sid else {}
        facts = st.get("workspace_facts") or engine.compute_workspace_facts(ws, st)
        member = _extract_member_name(agent)
        if is_consumer:
            txt = (
                f"[ModelingStudioGuard | blind_consumer | {facts.get('summary_text', '')}]\n"
                "你是严格只读、与原始文档物理隔离的知识消费专家，仅可调用 modeling-consume 只读工具作答。"
            )
        elif member == "leader":
            team_state = await self._inspect_team_orchestration_state(agent, sid, ws=ws)
            teammates = team_state.get("teammates") or []
            unstarted = team_state.get("unstarted") or []
            total_tasks = int(team_state.get("total_tasks") or 0)
            open_tasks = int(team_state.get("open_tasks") or 0)
            has_teammates = bool(teammates)
            source_count = int(facts.get("source_count") or 0)
            artifact_count = int(facts.get("artifact_count") or 0)
            has_blueprint = bool(facts.get("has_blueprint"))
            blueprint_confirmed = bool(facts.get("blueprint_confirmed"))
            verify_status = str(facts.get("verify_status") or "unverified")
            published = bool(facts.get("published"))
            has_eval_report = (ws / ".modeling-state" / "eval_report.json").is_file()
            group_label = group_name or "modeling_team"

            if source_count == 0:
                uploaded = engine.discover_session_uploaded_files(sid) if sid else []
                if uploaded:
                    names = "、".join(p.name for p in uploaded[:12])
                    if len(uploaded) > 12:
                        names += f" 等共 {len(uploaded)} 份"
                    txt = (
                        f"[ModelingStudioGuard | {group_label} | 待初始化 | 已检测到用户上传资料：{names}]\n"
                        "用户已选中建模专家团并上传上述资料。若尚未拉起团队，请第一步立即调用 `build_team` 拉起建模专家团；"
                        "随后调用 `modeling_prepare_sources` 和 `modeling_map_extract_chunks` 完成资料解析与初抽，"
                        "并立即调用 `create_task` 派发 `data_explorer`、`spec_reader` 与下游 `model_architect` 协作设计蓝图；不要反问用户想对文件做什么。\n"
                        "工作区原稿目录（resource/）与已发布快照（releases/）为只读保护区域，禁止覆盖。"
                    )
                else:
                    txt = (
                        f"[ModelingStudioGuard | {group_label} | 工作区尚未准备资料]\n"
                        "用户已选中建模专家团进入本会话。若用户表达了开始/建模意图且已给出资料路径，"
                        "请立即调用 `build_team` 拉起建模专家团并调用 `modeling_prepare_sources` 准备资料，随后用 `create_task` 编排专家协作；"
                        "若尚未上传任何资料，请以建模负责人身份引导用户上传业务文档或数据表。\n"
                        "工作区原稿目录（resource/）与已发布快照（releases/）为只读保护区域，禁止覆盖。"
                    )
            elif has_teammates and not has_blueprint and total_tasks == 0:
                unstarted_txt = "、".join(unstarted) if unstarted else "无"
                txt = (
                    f"[ModelingStudioGuard | {facts.get('summary_text', '')} | 已派任务数：0 | 待启动专家：{unstarted_txt}]\n"
                    "资料已就绪且专家团尚未派发任务。作为编排负责人，请先调用 `create_task` 批量创建阶段一任务 DAG"
                    "（有数据表时指派 `data_explorer`、有业务文档时并行指派 `spec_reader`，并设下游依赖任务交 `model_architect` "
                    "将结构化蓝图 JSON 写入团队共享工作区），等待专家完成并收到看板回报后再调用 `modeling_submit_blueprint(blueprint_file=...)` 提交确认卡。"
                    "禁止跳过专家直接凭空提交蓝图。\n"
                    "工作区原稿目录（resource/）与已发布快照（releases/）为只读保护区域，禁止覆盖。"
                )
            elif has_teammates and blueprint_confirmed and artifact_count == 0 and open_tasks == 0:
                txt = (
                    f"[ModelingStudioGuard | {facts.get('summary_text', '')} | 术语表已锁定 | 进行中任务：0]\n"
                    "请在同一轮立即调用 `create_task` 批量创建阶段二完整任务 DAG："
                    "指派 `model_architect`（批量生成本体文档与抽取 ABox 实例）、"
                    "并行指派 `compute_engineer`（若资料存在公式/额度/限额/比例/指标计算逻辑则开发试算计算单元），"
                    "下游依次依赖指派 `review_auditor`（只读规范质检 `modeling_run_verify`）、"
                    "`model_consumer`（盲测问答 `modeling_batch_answer_cases`）与 `result_verifier`（查原文传标准参考答案调用 `modeling_grade_answers` 独立评卷），"
                    "全部验收通过后再由你调用 `modeling_publish_version` 发布。\n"
                    "工作区原稿目录（resource/）与已发布快照（releases/）为只读保护区域，禁止覆盖。"
                )
            elif has_teammates and artifact_count > 0 and not published:
                if open_tasks > 0:
                    cue = f"当前仍有 {open_tasks} 项专家任务执行中，请等待看板完成通知并审阅专家产出后再推进下一步。"
                elif "review_auditor" in teammates and verify_status != "passed":
                    cue = (
                        f"当前模型尚未通过质量复核（状态：{verify_status}）。请通过 `create_task` 指派 `review_auditor` "
                        "执行只读规范校验 `modeling_run_verify`（若有报错先派 `model_architect`/`compute_engineer` 修复再复检）。"
                    )
                elif {"model_consumer", "result_verifier"}.issubset(set(teammates)) and not has_eval_report:
                    cue = (
                        "规范校验已通过。首次发布前请通过 `create_task` 串接 `model_consumer`（盲测作答 `modeling_batch_answer_cases`）"
                        "与下游 `result_verifier`（查原文构造标准 `references` 调用 `modeling_grade_answers` 独立评卷），验收完成后再调用 `modeling_publish_version`。"
                    )
                else:
                    cue = "规范校验与盲测核验均已就绪，可调用 `modeling_publish_version` 归档发布不可变快照并向用户交付成果。"
                txt = (
                    f"[ModelingStudioGuard | {facts.get('summary_text', '')} | 已派任务：{total_tasks}（进行中 {open_tasks}）]\n"
                    f"{cue}\n"
                    "工作区原稿目录（resource/）与已发布快照（releases/）为只读保护区域，禁止覆盖。"
                )
            elif has_teammates and published:
                txt = (
                    f"[ModelingStudioGuard | {facts.get('summary_text', '')} | 已发布]\n"
                    "模型已发布。当用户发起业务知识查询或具体业务提问时，请通过 `create_task` 指派给严格盲测隔离的 `model_consumer` "
                    "基于已建模型作答（如需独立核验可串联 `result_verifier`）；切勿自己凭对话记忆直接作答。\n"
                    "工作区原稿目录（resource/）与已发布快照（releases/）为只读保护区域，禁止覆盖。"
                )
            else:
                txt = (
                    f"[ModelingStudioGuard | {facts.get('summary_text', '')}]\n"
                    "工作区原稿目录（resource/）与已发布快照（releases/）为只读保护区域，禁止覆盖。"
                )
        else:
            contract_cue = contracts.SPECIALIST_CONTRACT_REMINDERS.get(member, "")
            cue_line = f"\n{contract_cue}" if contract_cue else ""
            txt = (
                f"[ModelingStudioGuard | {facts.get('summary_text', '')}]{cue_line}\n"
                "工作区原稿目录（resource/）与已发布快照（releases/）为只读保护区域，禁止覆盖。"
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
        agent = self._current_agent(ctx)
        is_consumer = self._is_blind_consumer(ctx)

        # Fast-path no-op for non-modeling sessions
        group_name = _resolve_session_agent_group(agent, sid)
        if not is_consumer and not base.startswith("modeling_") and not engine.is_modeling_session(sid, agent_group_name=group_name or None):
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

        # 3. Leader delegation & orchestration enforcement (ONLY when active team has specialist teammates)
        member = _extract_member_name(agent)
        if member == "leader" and not is_consumer:
            ws = self._resolve_workspace(ctx)
            team_state = await self._inspect_team_orchestration_state(agent, sid, ws=ws)
            teammates = team_state.get("teammates") or []
            if teammates:
                # 3a. Leader must not directly call specialist-only modeling_* tools
                if base.startswith("modeling_") and base not in _LEADER_ALLOWED_MODELING_TOOLS:
                    specialist = _TOOL_TO_SPECIALIST.get(base, "对应专业专家")
                    self._deny(
                        ctx,
                        f"LEADER_DELEGATION_REQUIRED：建模负责人仅负责编排调度与审批发布，禁止直接调用 `{base}`。"
                        f"请使用 `create_task` 将该项工作指派给 {specialist} 执行。",
                    )
                    return

                # 3b. Leader must not write modeling artifacts directly via generic file write tools
                if base in _GENERIC_WRITE_BASE_TOOLS and ws is not None:
                    raw_target = str(
                        parsed_args.get("rel_path")
                        or parsed_args.get("file_path")
                        or parsed_args.get("path")
                        or ""
                    ).strip()
                    if raw_target and not _is_inside_active_team_workspace(raw_target, sid, agent=agent):
                        try:
                            target_p = Path(raw_target)
                            resolved = target_p.resolve() if target_p.is_absolute() else (ws / target_p).resolve()
                            if resolved.is_relative_to(ws.resolve()):
                                self._deny(
                                    ctx,
                                    "LEADER_DELEGATION_REQUIRED：建模负责人禁止直接编写或修改建模工作区产物；"
                                    "请使用 `create_task` 派发给 `model_architect` 或 `compute_engineer` 执行（临时协作交接文件可写入团队共享目录 `.agent_teams/.../team-workspace/`）。",
                                )
                                return
                        except Exception:
                            pass

                # 3c. Phase-1 orchestration gate: do not submit blueprint before dispatching experts
                if base == "modeling_submit_blueprint" and (
                    {"data_explorer", "spec_reader", "model_architect"} & set(teammates)
                ):
                    total_tasks = int(team_state.get("total_tasks") or 0)
                    completed_tasks = int(team_state.get("completed_tasks") or 0)
                    open_tasks = int(team_state.get("open_tasks") or 0)
                    if total_tasks == 0:
                        self._deny(
                            ctx,
                            "TEAM_ORCHESTRATION_REQUIRED：当前建模专家团尚未派发任何探查/研读/蓝图设计任务（已派任务数为 0）。"
                            "请先调用 `create_task` 创建阶段一任务 DAG（并行指派 `data_explorer` 探查数据表、`spec_reader` 研读文档，"
                            "并建下游依赖任务指派 `model_architect` 撰写结构化蓝图 JSON 文件到共享工作区），等待专家完成后再调用 `modeling_submit_blueprint`。",
                        )
                        return
                    if completed_tasks == 0 and open_tasks > 0:
                        self._deny(
                            ctx,
                            f"TEAM_ORCHESTRATION_REQUIRED：阶段一探查与蓝图起草任务仍在执行中（进行中 {open_tasks} 项、已完成 0 项）。"
                            "请先结束本轮等待专家任务完成并收到看板完成通知后，再调用 `modeling_submit_blueprint` 提交确认卡。",
                        )
                        return

                # 3d. Phase-2 quality & blind-eval gate before publishing
                if base == "modeling_publish_version" and ws is not None:
                    st = engine.get_session_state(sid) if sid else {}
                    facts = st.get("workspace_facts") or engine.compute_workspace_facts(ws, st)
                    verify_status = str(facts.get("verify_status") or "unverified")
                    if "review_auditor" in teammates and verify_status != "passed":
                        self._deny(
                            ctx,
                            f"TEAM_ORCHESTRATION_REQUIRED：当前模型尚未通过质量复核（状态：{verify_status}）。"
                            "发布前请先调用 `create_task` 指派 `review_auditor` 执行只读规范校验（`modeling_run_verify`）直至 0 错误通过，"
                            "再完成盲测验收后发布。",
                        )
                        return
                    if not facts.get("published") and {"model_consumer", "result_verifier"}.issubset(set(teammates)):
                        er_path = ws / ".modeling-state" / "eval_report.json"
                        if not er_path.is_file():
                            self._deny(
                                ctx,
                                "TEAM_ORCHESTRATION_REQUIRED：首次发布前尚未完成专家团独立盲测验收（缺少 `.modeling-state/eval_report.json`）。"
                                "请先调用 `create_task` 派发 `model_consumer` 执行盲测问答（`modeling_batch_answer_cases`），"
                                "并建下游依赖任务派发 `result_verifier` 查原文传入标准 `references` 调用 `modeling_grade_answers` 独立评卷，完成后再发布。",
                            )
                            return
                        er_data = _load_json_dict(er_path)
                        er_errs = contracts.validate_eval_report_artifact(er_data)
                        if er_errs:
                            self._deny(
                                ctx,
                                "CONTRACT_VALIDATION_FAILED：盲测评卷报告未达标，禁止发布——" + "；".join(er_errs),
                            )
                            return

        # 3.5. Inter-expert I/O contract validation (write-time, MCP-time, and task-completion gate)
        ws_contract = self._resolve_workspace(ctx)

        # 3.5a. Write-time JSON contract validation (blocks malformed handoff JSON before it lands)
        if base in ("write_file", "write"):
            raw_target = str(
                parsed_args.get("rel_path")
                or parsed_args.get("file_path")
                or parsed_args.get("path")
                or ""
            ).strip()
            raw_content = parsed_args.get("content")
            if raw_content is None:
                raw_content = parsed_args.get("text")
            kind = contracts.detect_handoff_contract_kind(raw_target, member=member)
            if kind and isinstance(raw_content, str) and raw_content.strip():
                try:
                    payload = json.loads(raw_content)
                except Exception as exc:
                    if ws_contract is not None:
                        record_blocked_write(ws_contract, f"contract_write_rejected:{kind}", raw_target, "invalid_json")
                    self._deny(
                        ctx,
                        contracts.format_contract_rejection(
                            kind, [f"JSON 语法解析失败：{exc}"], file_hint=raw_target
                        ),
                    )
                    return
                errs = _validate_contract_json_payload(kind, payload, ws=ws_contract)
                if errs:
                    if ws_contract is not None:
                        record_blocked_write(ws_contract, f"contract_write_rejected:{kind}", raw_target, errs[0])
                    self._deny(
                        ctx,
                        contracts.format_contract_rejection(kind, errs, file_hint=raw_target),
                    )
                    return

        # 3.5b. MCP contract validation for critical cross-stage tools
        if base == "modeling_submit_blueprint":
            bp_file = str(parsed_args.get("blueprint_file") or "").strip()
            bp_payload: Any = None
            bp_hint = bp_file
            if bp_file:
                p_bp = Path(bp_file)
                if not p_bp.is_file() and ws_contract is not None:
                    alt = (ws_contract / bp_file).resolve()
                    if alt.is_file():
                        p_bp = alt
                if not p_bp.is_file():
                    self._deny(
                        ctx,
                        contracts.format_contract_rejection(
                            "blueprint", [f"指定的蓝图文件不存在：{bp_file}"], file_hint=bp_file
                        ),
                    )
                    return
                try:
                    bp_payload = json.loads(p_bp.read_text(encoding="utf-8"))
                except Exception as exc:
                    self._deny(
                        ctx,
                        contracts.format_contract_rejection(
                            "blueprint", [f"蓝图文件 JSON 语法解析失败：{exc}"], file_hint=bp_file
                        ),
                    )
                    return
            else:
                bp_payload = {
                    "model_name": parsed_args.get("model_name") or "",
                    "boundary_text": parsed_args.get("boundary_text") or "",
                    "objects": _coerce_json_arg(parsed_args.get("objects")),
                    "operations": _coerce_json_arg(parsed_args.get("operations")) or [],
                    "rules": _coerce_json_arg(parsed_args.get("rules")) or [],
                    "metrics": _coerce_json_arg(parsed_args.get("metrics")) or [],
                }
            bp_errs = _validate_contract_json_payload("blueprint", bp_payload, ws=ws_contract)
            if bp_errs:
                if ws_contract is not None:
                    record_blocked_write(ws_contract, "contract_mcp_rejected:blueprint", bp_hint or "<inline>", bp_errs[0])
                self._deny(
                    ctx,
                    contracts.format_contract_rejection("blueprint", bp_errs, file_hint=bp_hint),
                )
                return

        if base == "modeling_batch_answer_cases":
            cases_arg = _coerce_json_arg(parsed_args.get("cases"))
            cases_file = str(parsed_args.get("cases_file") or "").strip()
            if cases_arg is None and cases_file:
                p_cf = Path(cases_file)
                if p_cf.is_file():
                    try:
                        loaded = json.loads(p_cf.read_text(encoding="utf-8"))
                        cases_arg = loaded.get("cases") if isinstance(loaded, dict) else loaded
                    except Exception as exc:
                        self._deny(ctx, f"CONTRACT_VALIDATION_FAILED：测试题文件 JSON 解析失败：{exc}")
                        return
                else:
                    self._deny(ctx, f"CONTRACT_VALIDATION_FAILED：指定的测试题文件不存在：{cases_file}")
                    return
            c_errs = contracts.validate_eval_cases_payload(cases_arg)
            if c_errs:
                self._deny(ctx, "CONTRACT_VALIDATION_FAILED：盲测测试题参数格式不合契约——" + "；".join(c_errs))
                return

        if base == "modeling_grade_answers" and ws_contract is not None:
            ans_payload = _load_json_dict(ws_contract / ".modeling-state" / "eval_answers.json")
            answers_list = list(ans_payload.get("answers") or []) if ans_payload else []
            needs_external_refs = any(
                isinstance(a, dict)
                and not (isinstance(a.get("reference"), str) and a.get("reference").strip())
                and not (isinstance(a.get("expected"), dict) and a.get("expected"))
                for a in answers_list
            )
            refs_arg = _coerce_json_arg(parsed_args.get("references"))
            refs_file = str(parsed_args.get("references_file") or "").strip()
            if refs_arg is None and refs_file:
                p_rf = Path(refs_file)
                if not p_rf.is_file():
                    self._deny(
                        ctx,
                        contracts.format_contract_rejection(
                            "eval_references", [f"指定的参考答案文件不存在：{refs_file}"], file_hint=refs_file
                        ),
                    )
                    return
                try:
                    refs_arg = json.loads(p_rf.read_text(encoding="utf-8"))
                except Exception as exc:
                    self._deny(
                        ctx,
                        contracts.format_contract_rejection(
                            "eval_references", [f"参考答案文件 JSON 解析失败：{exc}"], file_hint=refs_file
                        ),
                    )
                    return
            if needs_external_refs or refs_arg is not None:
                r_errs = contracts.validate_eval_references_payload(refs_arg, answers=answers_list or None)
                if r_errs:
                    record_blocked_write(ws_contract, "contract_mcp_rejected:eval_references", refs_file or "<inline>", r_errs[0])
                    self._deny(
                        ctx,
                        contracts.format_contract_rejection("eval_references", r_errs, file_hint=refs_file),
                    )
                    return

        # 3.5c. Specialist task-completion gate (validates disk handoff & state before allowing task completion)
        is_completing_task = (
            (base == "claim_task" and str(parsed_args.get("status") or "").strip().lower() == "completed")
            or base in ("member_complete_task", "complete_task", "finish_task")
        )
        if is_completing_task and member in contracts.SPECIALIST_CONTRACT_REMINDERS and ws_contract is not None:
            summary_txt = f"{parsed_args.get('summary') or ''}\n{parsed_args.get('note') or ''}".strip()
            comp_err = _validate_specialist_completion(
                member,
                sid=sid,
                ws=ws_contract,
                agent=agent,
                summary_text=summary_txt,
            )
            if comp_err:
                record_blocked_write(ws_contract, f"contract_complete_rejected:{member}", base, comp_err[:200])
                self._deny(ctx, comp_err)
                return

        # 4. Eternal workspace boundary & protected-tree write guard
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
        # Populate ToolMessage so openjiuwen AbilityManager feeds the exact rejection reason back to the LLM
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
