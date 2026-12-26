"""Gateway ApplicationPluginExtension entry for Modeling Studio."""

from __future__ import annotations

import asyncio
import logging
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


def ensure_modeling_team_agent_group_installed() -> None:
    """Install or refresh the bundled modeling_team AgentGroup (idempotent)."""
    from jiuwenswarm.server.runtime.extension_package_manager import (
        get_equipment_resources_agent_groups_dir,
        install_agent_group,
        resolve_agent_group_dir,
    )

    try:
        installed = resolve_agent_group_dir(MODELING_TEAM_GROUP_ID)
    except Exception:
        installed = None

    if installed is not None:
        try:
            resources_root = get_equipment_resources_agent_groups_dir()
            source = (resources_root / MODELING_TEAM_GROUP_ID) if resources_root else None
            if (
                source is not None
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
    except Exception as exc:  # noqa: BLE001
        logger.warning("modeling_team auto-install skipped: %s", exc)


class ModelingStudioApplicationPlugin(ApplicationPluginExtension):
    """Task-Page-embedded modeling workbench plugin driven by the real modeling_team AgentGroup."""

    plugin_id = "modeling-studio"

    def is_enabled(self) -> bool:
        return True

    async def initialize(self, config: Any) -> None:
        del config
        await asyncio.to_thread(ensure_modeling_team_agent_group_installed)

    async def shutdown(self) -> None:
        return None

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
            action = str(params.get("action") or "publish") if isinstance(params, dict) else "publish"
            try:
                payload = await asyncio.to_thread(engine.publish_or_discard_model, sid, action)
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

        channel.register_method("modeling.studio.state.get", state_get, local_only=True, available_when_disabled=True)
        channel.register_method("modeling.studio.blueprint.draft", blueprint_draft, local_only=True, available_when_disabled=True)
        channel.register_method("modeling.studio.experience.commit", experience_commit, local_only=True, available_when_disabled=True)
        channel.register_method("modeling.studio.publish", model_publish, local_only=True, available_when_disabled=True)
        channel.register_method("modeling.studio.source.read", source_read, local_only=True, available_when_disabled=True)
        channel.register_method("modeling.studio.eval.ask", eval_ask, local_only=True, available_when_disabled=True)
        channel.register_method("modeling.studio.eval.run", eval_run, local_only=True, available_when_disabled=True)
        channel.register_method("modeling.studio.flywheel.run", flywheel_run, local_only=True, available_when_disabled=True)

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
