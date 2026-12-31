"""Gateway ApplicationPluginExtension entry for Modeling Studio.

Native WorkSwarm integration lifecycle:
- ``initialize()``:
  1. Starts the 4-group local FastMCP streamable-HTTP server (admin / author / evidence / consume)
     and upserts 4 connected (``enabled=False``) records into ``<workspace>/mcp/state.json``.
  2. Idempotently installs the editable ``skills/modeling-approach/`` skill, the 8 standalone
     ``agents/agent_templates/``, the default ``agents/agent_groups/modeling_team/``, and the
     global ``rails/modeling_studio_guard/`` safety rail via WorkSwarm's ``RailManager``.
- ``shutdown()``:
  Gracefully stops the local MCP HTTP server and marks the 4 records ``disconnected``.
- ``bind_web_channel()``:
  Registers Modeling Studio's UI RPC methods (workspace state, blueprint draft, experience commit,
  publish, source/artifact read, consumer ask/eval, flywheel, source prep, and per-expert model config).
"""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import os
import shutil
from pathlib import Path
from typing import Any

from agent_gateway.extensions.sdk import (
    ApplicationPluginExtension,
    ApplicationPluginServices,
    FrontendContribution,
)

from jiuwenswarm.extensions.modeling_studio.backend import engine

logger = logging.getLogger(__name__)

MODELING_TEAM_GROUP_ID = "modeling_team"
MODELING_GUARD_RAIL_NAME = "modeling_studio_guard"
MODELING_APPROACH_SKILL_NAME = "modeling-approach"
MODELING_MCP_SERVER_NAMES: tuple[str, ...] = (
    "modeling-admin",
    "modeling-author",
    "modeling-evidence",
    "modeling-consume",
)


def _find_resource_root() -> Path:
    """Locate the root holding ``agents/``, ``skills/``, ``mcp/``, ``rails/``."""
    here = Path(__file__).resolve()
    for parent in (here.parent, *here.parents):
        if (parent / "mcp" / "server.py").is_file():
            return parent
        res_candidate = parent / "resources" / "modeling_studio"
        if (res_candidate / "mcp" / "server.py").is_file():
            return res_candidate
    return here.parent


def load_mcp_server_module() -> Any | None:
    """Load ``mcp/server.py`` without shadowing PyPI's top-level ``mcp`` package."""
    root = _find_resource_root()
    server_path = root / "mcp" / "server.py"
    if not server_path.is_file():
        logger.warning("Modeling Studio mcp/server.py not found under %s", root)
        return None
    spec = importlib.util.spec_from_file_location("modeling_studio_mcp_server", server_path)
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _installed_tree_stale(source: Path, installed: Path) -> bool:
    if not source.is_dir():
        return False
    for path in source.rglob("*"):
        if not path.is_file() or "__pycache__" in path.parts or path.suffix == ".pyc":
            continue
        copy = installed / path.relative_to(source)
        try:
            if not copy.is_file() or copy.read_bytes() != path.read_bytes():
                return True
        except OSError:
            return True
    return False


def ensure_modeling_skill_installed() -> Path | None:
    """Install ``skills/modeling-approach/`` into agent skills dir if absent (preserves user edits)."""
    root = _find_resource_root()
    src = root / "skills" / MODELING_APPROACH_SKILL_NAME
    if not src.is_dir():
        return None
    try:
        from jiuwenswarm.common.utils import get_agent_skills_dir

        skills_root = Path(get_agent_skills_dir())
    except Exception:
        return None
    dest = skills_root / MODELING_APPROACH_SKILL_NAME
    if dest.exists():
        # Never overwrite user-edited skill in place
        return dest
    try:
        skills_root.mkdir(parents=True, exist_ok=True)
        shutil.copytree(src, dest)
        logger.info("Installed Modeling Studio skill: %s", dest)
        return dest
    except Exception as exc:  # noqa: BLE001
        logger.warning("modeling-approach skill install skipped: %s", exc)
        return None


def ensure_modeling_guard_rail_installed() -> bool:
    """Install/refresh global ``modeling_studio_guard`` rail via WorkSwarm's RailManager."""
    root = _find_resource_root()
    src_dir = root / "rails" / MODELING_GUARD_RAIL_NAME
    if not (src_dir / "rail.py").is_file():
        return False
    try:
        from jiuwenswarm.agents.harness.common.plugins.rail_manager import get_rail_manager

        rm = get_rail_manager()
        existing = {ext.get("name") for ext in rm.list_extensions() if isinstance(ext, dict)}
        if MODELING_GUARD_RAIL_NAME not in existing:
            rm.import_extension(str(src_dir))
        else:
            dest_dir = Path(getattr(rm, "_extensions_dir", "")) / MODELING_GUARD_RAIL_NAME
            if dest_dir.is_dir() and _installed_tree_stale(src_dir, dest_dir):
                shutil.copy2(src_dir / "rail.py", dest_dir / "rail.py")
        rm.toggle_extension(MODELING_GUARD_RAIL_NAME, True)
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("modeling_studio_guard rail install skipped: %s", exc)
        return False


def ensure_modeling_agents_installed() -> None:
    """Idempotently install 8 standalone agent_templates + default modeling_team agent_group."""
    root = _find_resource_root()
    tpl_src_root = root / "agents" / "agent_templates"
    grp_src_dir = root / "agents" / "agent_groups" / MODELING_TEAM_GROUP_ID

    try:
        from jiuwenswarm.server.runtime.extension_package_manager import (
            get_equipment_resources_agent_groups_dir,
            import_agent_group,
            import_agent_template,
            install_agent_group,
            install_agent_template,
            resolve_agent_group_dir,
            resolve_agent_template_dir,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("WorkSwarm extension_package_manager unavailable: %s", exc)
        return

    # 1. Install standalone templates (built-in shelf first, local import fallback)
    if tpl_src_root.is_dir():
        for child in sorted(tpl_src_root.iterdir()):
            if not child.is_dir() or not (child / "manifest.json").is_file():
                continue
            try:
                installed_tpl = resolve_agent_template_dir(child.name)
                if (
                    installed_tpl is not None
                    and "built_in" in Path(installed_tpl).parts
                    and _installed_tree_stale(child, Path(installed_tpl))
                ):
                    shutil.rmtree(installed_tpl, ignore_errors=True)
                    install_agent_template({"id": child.name})
                continue
            except Exception:
                pass
            try:
                install_agent_template({"id": child.name})
            except Exception:
                try:
                    res = import_agent_template({"path": str(child)})
                    install_agent_template({"id": res.get("id", child.name)})
                except Exception as exc:  # noqa: BLE001
                    logger.warning("agent_template %s auto-install skipped: %s", child.name, exc)

    # 2. Install or refresh bundled modeling_team AgentGroup
    try:
        installed = resolve_agent_group_dir(MODELING_TEAM_GROUP_ID)
    except Exception:
        installed = None

    if installed is not None:
        try:
            resources_root = get_equipment_resources_agent_groups_dir()
            source = (resources_root / MODELING_TEAM_GROUP_ID) if (resources_root and (resources_root / MODELING_TEAM_GROUP_ID).is_dir()) else grp_src_dir
            if (
                source is not None
                and source.is_dir()
                and "built_in" in str(installed)
                and _installed_tree_stale(source, installed)
            ):
                shutil.rmtree(installed, ignore_errors=True)
                install_agent_group({"id": MODELING_TEAM_GROUP_ID})
        except Exception as exc:  # noqa: BLE001
            logger.warning("modeling_team refresh skipped: %s", exc)
        return

    try:
        install_agent_group({"id": MODELING_TEAM_GROUP_ID})
    except Exception:
        if grp_src_dir.is_dir():
            try:
                import_agent_group({"path": str(grp_src_dir)})
                return
            except Exception as exc:  # noqa: BLE001
                logger.warning("modeling_team local import skipped: %s", exc)
        else:
            logger.warning("modeling_team auto-install skipped: source dir missing")


def ensure_modeling_team_agent_group_installed() -> None:
    """Backwards-compatible alias that installs skills, guard rail, templates & default group."""
    ensure_modeling_skill_installed()
    ensure_modeling_guard_rail_installed()
    ensure_modeling_agents_installed()


def register_modeling_mcp_records(endpoint_urls: dict[str, str]) -> list[str]:
    """Upsert all 4 Modeling Studio MCP servers into ``<workspace>/mcp/state.json``."""
    registered: list[str] = []
    if not endpoint_urls:
        return registered
    try:
        from jiuwenswarm.server.runtime.mcp.state_store import upsert_mcp_record
    except Exception as exc:  # noqa: BLE001
        logger.warning("MCP state_store unavailable: %s", exc)
        return registered

    for server_name, url in endpoint_urls.items():
        try:
            upsert_mcp_record(
                server_name,
                {
                    "transport": "streamable-http",
                    "url": url,
                    "timeout_s": 600,
                },
                state="connected",
                integration_type="remote-mcp",
                enabled=False,
            )
            registered.append(server_name)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to upsert MCP record %s: %s", server_name, exc)
    return registered


def disconnect_modeling_mcp_records() -> None:
    """Mark Modeling Studio MCP records disconnected on clean plugin shutdown."""
    try:
        from jiuwenswarm.server.runtime.mcp.state_store import get_mcp_record, set_mcp_state
    except Exception:
        return
    for server_name in MODELING_MCP_SERVER_NAMES:
        try:
            if get_mcp_record(server_name) is not None:
                set_mcp_state(server_name, state="disconnected")
        except Exception:
            pass


class ModelingStudioApplicationPlugin(ApplicationPluginExtension):
    """Native WorkSwarm ApplicationPlugin for Modeling Studio (4 MCPs + Guard Rail + Studio UI)."""

    plugin_id = "modeling-studio"

    def __init__(self) -> None:
        self._mcp_manager: Any = None

    def is_enabled(self) -> bool:
        return True

    async def initialize(self, config: Any) -> None:
        del config
        # 1. Start local 4-group FastMCP HTTP server & register in <workspace>/mcp/state.json
        try:
            mcp_mod = load_mcp_server_module()
            if mcp_mod is not None:
                port = int(os.getenv("MODELING_MCP_PORT", "0") or "0")
                manager = mcp_mod.ModelingMCPServerManager(host="127.0.0.1", port=port)
                urls = await manager.start()
                self._mcp_manager = manager
                await asyncio.to_thread(register_modeling_mcp_records, urls)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Modeling Studio MCP startup skipped: %s", exc)

        # 2. Idempotently install editable skill, global guard rail, standalone templates & default group
        await asyncio.to_thread(ensure_modeling_team_agent_group_installed)

    async def shutdown(self) -> None:
        if self._mcp_manager is not None:
            try:
                await self._mcp_manager.stop()
            except Exception as exc:  # noqa: BLE001
                logger.warning("Modeling Studio MCP stop warning: %s", exc)
            self._mcp_manager = None
        await asyncio.to_thread(disconnect_modeling_mcp_records)

    def bind_web_channel(
        self,
        channel: Any,
        services: ApplicationPluginServices,
    ) -> None:
        del services

        async def _reply(ws: Any, req_id: str, payload: dict[str, Any]) -> None:
            await channel.send_response(ws, req_id, ok=True, payload=payload)

        async def _fail(ws: Any, req_id: str, message: str, code: str = "BAD_REQUEST") -> None:
            await channel.send_response(ws, req_id, ok=False, error=message, code=code)

        def _sid(params: Any, session_id: str | None) -> str:
            if isinstance(params, dict):
                raw = params.get("session_id")
                if isinstance(raw, str) and raw.strip():
                    return raw.strip()
            return (session_id or "new").strip() or "new"

        async def state_get(ws, req_id, params, session_id):  # noqa: ANN001
            sid = _sid(params, session_id)
            payload = await asyncio.to_thread(engine.get_session_state, sid)
            await _reply(ws, req_id, {"state": payload})

        async def sources_prepare(ws, req_id, params, session_id):  # noqa: ANN001
            sid = _sid(params, session_id)
            p = params if isinstance(params, dict) else {}
            try:
                result = await asyncio.to_thread(
                    engine.prepare_session_sources,
                    sid,
                    file_paths=p.get("file_paths") if isinstance(p.get("file_paths"), list) else None,
                    task_goal=str(p.get("task_goal") or ""),
                    classify=bool(p.get("classify", False)),
                    force=bool(p.get("force", False)),
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception("modeling.studio.sources.prepare failed")
                await _fail(ws, req_id, str(exc), code="PREPARE_ERROR")
                return
            state = await asyncio.to_thread(engine.get_session_state, sid)
            await _reply(ws, req_id, {"result": result, "state": state})

        async def blueprint_draft(ws, req_id, params, session_id):  # noqa: ANN001
            sid = _sid(params, session_id)
            choices = params.get("choices") if isinstance(params, dict) and isinstance(params.get("choices"), dict) else {}
            payload = await asyncio.to_thread(engine.save_blueprint_draft_choices, sid, choices)
            await _reply(ws, req_id, {"state": payload})

        async def experience_commit(ws, req_id, params, session_id):  # noqa: ANN001
            sid = _sid(params, session_id)
            if not isinstance(params, dict):
                await _fail(ws, req_id, "params must be an object")
                return
            decisions = params.get("decisions") if isinstance(params.get("decisions"), dict) else {}
            revisions = params.get("revisions") if isinstance(params.get("revisions"), dict) else {}
            approver = str(params.get("approver") or "业务专家")
            try:
                payload = await asyncio.to_thread(
                    engine.commit_experience_decisions, sid, decisions, approver, revisions
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception("modeling.studio.experience.commit failed")
                await _fail(ws, req_id, str(exc), code="ENGINE_ERROR")
                return
            await _reply(ws, req_id, {"state": payload})

        async def model_publish(ws, req_id, params, session_id):  # noqa: ANN001
            sid = _sid(params, session_id)
            p = params if isinstance(params, dict) else {}
            action = str(p.get("action") or "publish")
            version = str(p.get("version") or "").strip() or None
            force = bool(p.get("force", False))
            try:
                payload = await asyncio.to_thread(
                    engine.publish_or_discard_model, sid, action, version=version, force=force
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception("modeling.studio.publish failed")
                await _fail(ws, req_id, str(exc), code="ENGINE_ERROR")
                return
            await _reply(ws, req_id, {"state": payload})

        async def source_read(ws, req_id, params, session_id):  # noqa: ANN001
            sid = _sid(params, session_id)
            if not isinstance(params, dict) or not params.get("file"):
                await _fail(ws, req_id, "file is required")
                return
            file_path = str(params["file"])
            line = int(params.get("line") or 1)
            context = int(params.get("context") or 12)
            try:
                payload = await asyncio.to_thread(engine.read_source_lines, file_path, line, context, sid)
            except Exception as exc:  # noqa: BLE001
                await _fail(ws, req_id, str(exc), code="SOURCE_READ_ERROR")
                return
            await _reply(ws, req_id, payload)

        async def artifact_read(ws, req_id, params, session_id):  # noqa: ANN001
            sid = _sid(params, session_id)
            if not isinstance(params, dict) or not params.get("file"):
                await _fail(ws, req_id, "file is required")
                return
            try:
                payload = await asyncio.to_thread(
                    engine.read_modeling_artifact, sid, str(params["file"])
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception("modeling.studio.artifact.read failed")
                await _fail(ws, req_id, str(exc), code="ARTIFACT_READ_ERROR")
                return
            await _reply(ws, req_id, payload)

        async def eval_ask(ws, req_id, params, session_id):  # noqa: ANN001
            sid = _sid(params, session_id)
            if not isinstance(params, dict) or not str(params.get("question") or "").strip():
                await _fail(ws, req_id, "question is required")
                return
            try:
                payload = await asyncio.to_thread(
                    engine.run_consumer_ask,
                    sid,
                    str(params["question"]).strip(),
                    max_steps=int(params.get("max_steps") or 5),
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception("modeling.studio.eval.ask failed")
                await _fail(ws, req_id, str(exc), code="EVAL_ASK_ERROR")
                return
            await _reply(ws, req_id, payload)

        async def eval_run(ws, req_id, params, session_id):  # noqa: ANN001
            sid = _sid(params, session_id)
            if not isinstance(params, dict):
                await _fail(ws, req_id, "params must be an object")
                return
            try:
                payload = await asyncio.to_thread(
                    engine.run_eval_suite_end_to_end,
                    sid,
                    cases=params.get("cases") if isinstance(params.get("cases"), list) else None,
                    cases_file=params.get("cases_file"),
                    mode=str(params.get("mode") or "qa_agent"),
                    grader_mode=str(params.get("grader_mode") or "auto"),
                    unit_name=str(params.get("unit_name") or ""),
                    suite_name=str(params.get("suite_name") or "模型自测题集"),
                    concurrency=int(params.get("concurrency") or 6),
                    use_cache=bool(params.get("use_cache", True)),
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception("modeling.studio.eval.run failed")
                await _fail(ws, req_id, str(exc), code="EVAL_RUN_ERROR")
                return
            await _reply(ws, req_id, payload)

        async def flywheel_run(ws, req_id, params, session_id):  # noqa: ANN001
            sid = _sid(params, session_id)
            p = params if isinstance(params, dict) else {}
            try:
                payload = await asyncio.to_thread(
                    engine.run_stage5_flywheel,
                    sid,
                    cases=p.get("cases") if isinstance(p.get("cases"), list) else None,
                    cases_file=p.get("cases_file"),
                    track=str(p.get("track") or "auto"),
                    unit_name=str(p.get("unit_name") or ""),
                    suite_name=str(p.get("suite_name") or "开发调优题集 (Dev)"),
                    max_passes=int(p.get("max_passes") or 2),
                    attempts_per_stage=int(p.get("attempts_per_stage") or 2),
                    max_rounds=int(p.get("max_rounds") or 3),
                    max_total_attempts=int(p.get("max_total_attempts") or 16),
                    concurrency=int(p.get("concurrency") or 6),
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception("modeling.studio.flywheel.run failed")
                await _fail(ws, req_id, str(exc), code="FLYWHEEL_RUN_ERROR")
                return
            await _reply(ws, req_id, {"flywheel": payload, "state": await asyncio.to_thread(engine.get_session_state, sid)})

        async def models_get(ws, req_id, params, session_id):  # noqa: ANN001
            sid = _sid(params, session_id)
            payload = await asyncio.to_thread(engine.get_expert_models_payload, sid)
            await _reply(ws, req_id, payload)

        async def models_set(ws, req_id, params, session_id):  # noqa: ANN001
            sid = _sid(params, session_id)
            p = params if isinstance(params, dict) else {}
            mapping = p.get("expert_models")
            if not isinstance(mapping, dict):
                await _fail(ws, req_id, "expert_models must be an object")
                return
            try:
                payload = await asyncio.to_thread(engine.update_expert_models, mapping, session_id=sid)
            except Exception as exc:  # noqa: BLE001
                logger.exception("modeling.studio.models.set failed")
                await _fail(ws, req_id, str(exc), code="MODELS_SET_ERROR")
                return
            await _reply(ws, req_id, payload)

        channel.register_method("modeling.studio.state.get", state_get, local_only=True, available_when_disabled=True)
        channel.register_method("modeling.studio.sources.prepare", sources_prepare, local_only=True, available_when_disabled=True)
        channel.register_method("modeling.studio.blueprint.draft", blueprint_draft, local_only=True, available_when_disabled=True)
        channel.register_method("modeling.studio.experience.commit", experience_commit, local_only=True, available_when_disabled=True)
        channel.register_method("modeling.studio.publish", model_publish, local_only=True, available_when_disabled=True)
        channel.register_method("modeling.studio.source.read", source_read, local_only=True, available_when_disabled=True)
        channel.register_method("modeling.studio.artifact.read", artifact_read, local_only=True, available_when_disabled=True)
        channel.register_method("modeling.studio.eval.ask", eval_ask, local_only=True, available_when_disabled=True)
        channel.register_method("modeling.studio.eval.run", eval_run, local_only=True, available_when_disabled=True)
        channel.register_method("modeling.studio.flywheel.run", flywheel_run, local_only=True, available_when_disabled=True)
        channel.register_method("modeling.studio.models.get", models_get, local_only=True, available_when_disabled=True)
        channel.register_method("modeling.studio.models.set", models_set, local_only=True, available_when_disabled=True)

    def frontend_contributions(self) -> tuple[FrontendContribution, ...]:
        return (
            FrontendContribution(
                id="modeling-studio-task-host",
                nav_key="app:modeling-studio",
                title="Modeling Studio",
                # Stays 100% inside the native Task Page; never creates a separate left-nav app page.
                render_mode="none",
                component="modeling-studio",
                position=76,
            ),
        )


async def register_extensions(registry: Any) -> list[ModelingStudioApplicationPlugin]:
    extension = ModelingStudioApplicationPlugin()
    registry.register_application_plugin(extension)
    return [extension]
