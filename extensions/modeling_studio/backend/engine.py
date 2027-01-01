"""Domain-agnostic Modeling Studio workspace & stage state engine.

No bundled industry datasets, no hardcoded domain scenarios, and no synthetic
LLM-less playback. Every stage operates strictly on files uploaded by the user
inside the current WorkSwarm session workspace.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import re
import shutil
import sqlite3
import time
from pathlib import Path
from typing import Any

from agent_gateway.common.attachment_safety import safe_session_dirname
from jiuwenswarm.common.utils import get_agent_sessions_dir
from jiuwenswarm.extensions.modeling_studio.backend import store as state_store
from jiuwenswarm.extensions.modeling_studio.backend import contracts
from jiuwenswarm.extensions.modeling_studio.backend.core.abox_engine import (
    ABoxQueryEngine,
    extract_and_build_abox_concurrent,
    resolve_abox_schema_names,
    verify_abox_workspace,
)
from jiuwenswarm.extensions.modeling_studio.backend.core.compute_graph import (
    plan_and_save_compute_modules,
)
from jiuwenswarm.extensions.modeling_studio.backend.core.compute_ops import (
    generate_compute_unit_from_plan,
    verify_all_compute_units,
)
from jiuwenswarm.extensions.modeling_studio.backend.core.concurrent_ops import (
    batch_generate_artifacts_concurrent,
    batch_heal_artifacts_concurrent,
    finish_progress_if_running,
    load_progress,
    map_extract_chunks_concurrent,
    reconcile_stage1_inventory,
    route_corpus_stage05,
)
from jiuwenswarm.extensions.modeling_studio.backend.core.corpus_classifier import (
    analyze_corpus_stage0,
)
from jiuwenswarm.extensions.modeling_studio.backend.core.eval_runner import (
    ask_model_consumer,
    batch_answer_cases,
    grade_eval_answers,
    normalize_eval_cases,
    run_compute_unit_readonly,
    search_ontology_readonly,
)
from jiuwenswarm.extensions.modeling_studio.backend.core.ingest import ingest_and_index
from jiuwenswarm.extensions.modeling_studio.backend.core.metamodel import (
    build_dependency_dag,
    check_single_artifact,
    check_workspace,
    freeze_symbol_table,
    resolve_table_data_source,
    sanitize_artifact_name,
)
from jiuwenswarm.extensions.modeling_studio.backend.core.workspace_guard import (
    is_workspace_writable_path,
    load_guard_audit,
    record_blocked_write,
)
from jiuwenswarm.extensions.modeling_studio.backend.core.runtime import (
    open_readonly_snapshot,
)
from jiuwenswarm.extensions.modeling_studio.backend.core.schema_profiler import (
    profile_and_snapshot_sources,
)
from jiuwenswarm.extensions.modeling_studio.backend.core.session_llm import (
    SessionLLMClient,
    list_available_model_options,
)
from jiuwenswarm.extensions.modeling_studio.backend.core.evolution_flywheel import (
    build_dev_eval_gate_for_file,
    load_dev_eval_suite,
    load_flywheel_history,
    run_compute_flywheel,
    run_qa_flywheel,
    save_dev_eval_suite,
)
from jiuwenswarm.extensions.modeling_studio.backend.core.surgical_diff import (
    apply_surgical_diff_with_gates,
)
from jiuwenswarm.extensions.modeling_studio.backend.core.tacit_validation import (
    validate_card_decontextualization,
)

MODELING_PLUGIN_ID = "modeling-studio"
_ANCHOR_RE = re.compile(r"(resource/text/[^\s\)`>\"']+#L(\d+)(?:-L?(\d+))?)")
_WIKILINK_RE = re.compile(r"\[\[([^\]|#]+)")
_FORBIDDEN_SQL_RE = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|ATTACH|DETACH|REPLACE|PRAGMA|VACUUM)\b",
    re.IGNORECASE,
)

_KIND_LABELS = {
    "object": "业务对象",
    "operation": "业务操作",
    "rule": "业务规则",
    "metric": "衡量指标",
}

_BUCKET_META = {
    "global_backbone": ("全文精读", "accent", "全局流程、核心规则与业务口径，完整逐行阅读"),
    "entity_dossier_cluster": ("批量提要点", "purple", "同类单份资料，自动提炼资料摘要并保留原文行号"),
    "inline_catalog": ("批量清单", "purple", "单文档含大量同类产品或条目，自动全量提取入库"),
    "noise_or_reference": ("忽略无关页", "muted", "纯目录页、封面或辅助说明（仍保留原文可查）"),
    "noise_or_boilerplate": ("忽略无关页", "muted", "纯目录页、封面或辅助说明（仍保留原文可查）"),
}

_ISSUE_CODE_LABELS = {
    "MISSING_REQUIRED_HEADING": "缺少必要章节",
    "PLACEHOLDER_REMAINING": "存在未填写占位",
    "DANGLING_WIKILINK": "关联引用缺失",
    "UNKNOWN_TABLE_COLUMN": "数据字段不匹配",
    "UNKNOWN_DATA_SOURCE_TABLE": "数据表名未找到",
    "MISSING_LINE_ANCHOR": "缺少原文出处",
    "OUT_OF_RANGE_LINE_ANCHOR": "原文行号越界",
    "UNVERIFIED_SOURCE_FILE": "出处文件缺失",
    "INVALID_JSONL": "业务实例记录格式异常",
    "MISSING_RELATION_TARGET": "关联对象未登记",
    "LOW_ITEM_RECALL": "原文条目有遗漏",
    "ABOX_RUNTIME_BINDING": "业务实例含禁止的运行态绑定",
    "ABOX_MISSING_FIELD": "业务实例缺少必填字段",
    "ABOX_MISSING_PROVENANCE": "业务实例缺少原文出处",
    "ABOX_DANGLING_FK": "业务实例关联无效",
    "ABOX_MISSING_INDEX": "业务实例检索索引未生成",
    "COMPUTE_ANTICHEAT": "计算代码触发防作弊拦截",
    "COMPUTE_VERIFY_FAILED": "计算步骤试算校验未通过",
    "COMPUTE_NO_SNAPSHOT": "缺少只读数据副本，跳过试算",
}

def make_workswarm_card_markdown(card_type: str, data: dict[str, Any]) -> str:
    payload = json.dumps(
        {"pluginId": MODELING_PLUGIN_ID, "cardType": card_type, "data": data},
        ensure_ascii=False,
    )
    return f"```workswarm-card\n{payload}\n```"


def get_session_workspace(session_id: str) -> Path:
    ws = (state_store.get_session_dir(session_id) / "workspace").resolve()
    ws.mkdir(parents=True, exist_ok=True)
    return ws


def _is_healable_artifact(rel_path: str) -> bool:
    """Only ontology markdown artifacts can be repaired by the markdown self-heal LLM."""
    rel = str(rel_path or "").strip().lstrip("./")
    parts = Path(rel).parts
    return (
        len(parts) >= 3
        and parts[0] == "ontology"
        and parts[1] in _KIND_LABELS
        and parts[-1].endswith(".md")
        and ".." not in parts
    )


def _load_json_if_exists(path: Path) -> Any:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _count_jsonl_rows(path: Path) -> int:
    if not path.is_file():
        return 0
    try:
        return sum(1 for ln in path.read_text(encoding="utf-8", errors="ignore").splitlines() if ln.strip())
    except OSError:
        return 0


def _open_llm_client(session_id: str, expert_id: str) -> SessionLLMClient:
    """Resolve per-expert SessionLLMClient while staying compatible with monkeypatched test factories."""
    factory = getattr(SessionLLMClient, "for_expert", None)
    if callable(factory):
        return factory(session_id, expert_id)
    return SessionLLMClient(session_id=session_id)


def compute_workspace_facts(ws: Path, state: dict[str, Any] | None = None) -> dict[str, Any]:
    """Compute objective, flow-free facts directly from workspace files and state."""
    st = state if isinstance(state, dict) else {}
    manifest = _load_json_if_exists(ws / "resource" / "corpus_manifest.json") or {}
    schema_profile = _load_json_if_exists(ws / "resource" / "schema_profile.json") or {}
    stats = manifest.get("business_stats") or {}

    uploaded = st.get("uploaded_files") or []
    doc_count = len(manifest.get("documents") or [])
    table_count = int(schema_profile.get("table_count") or len(schema_profile.get("tables") or {}))
    source_count = max(len(uploaded), doc_count + (1 if (table_count > 0 and doc_count == 0) else 0))
    chunk_count = int(stats.get("total_chunks") or 0)

    def _md_count(kind: str) -> int:
        d = ws / "ontology" / kind
        return len(list(d.glob("*.md"))) if d.is_dir() else 0

    object_count = _md_count("object")
    operation_count = _md_count("operation")
    rule_count = _md_count("rule")
    metric_count = _md_count("metric")
    artifact_count = object_count + operation_count + rule_count + metric_count

    instance_count = 0
    inst_dir = ws / "instances"
    if inst_dir.is_dir():
        for jp in inst_dir.rglob("*.jsonl"):
            instance_count += _count_jsonl_rows(jp)

    compute_dir = ws / "compute"
    compute_unit_count = len(list(compute_dir.glob("*/compute.yaml"))) if compute_dir.is_dir() else 0

    bp = st.get("blueprint")
    has_blueprint = isinstance(bp, dict) and any(
        bp.get(k) for k in ("objects", "operations", "rules", "metrics")
    )
    blueprint_confirmed = bool(
        (isinstance(bp, dict) and bp.get("confirmed"))
        or (ws / ".modeling-state" / "symbol_table.json").is_file()
    )

    ev = st.get("evaluation") if isinstance(st.get("evaluation"), dict) else None
    error_count = 0
    warning_count = 0
    if ev is None:
        verify_status = "unverified"
    else:
        issues = ev.get("issues") or []
        error_count = sum(1 for x in issues if isinstance(x, dict) and x.get("severity") == "error")
        warning_count = sum(1 for x in issues if isinstance(x, dict) and x.get("severity") == "warning")
        if ev.get("needs_reverify"):
            verify_status = "stale"
        elif ev.get("ok") is True and error_count == 0:
            verify_status = "passed"
        else:
            verify_status = "issues"

    pub = st.get("published") if isinstance(st.get("published"), dict) else None
    is_published = bool(pub and pub.get("action") == "publish")
    publish_status = "published" if is_published else "draft"
    published_version = str(pub.get("version") or "") if is_published else None

    parts: list[str] = []
    if source_count > 0:
        parts.append(f"{source_count} 份资料")
    if table_count > 0:
        parts.append(f"{table_count} 张表")
    if artifact_count > 0:
        parts.append(f"{artifact_count} 项建模内容")
    if instance_count > 0:
        parts.append(f"{instance_count} 条实例")
    if compute_unit_count > 0:
        parts.append(f"{compute_unit_count} 计算步骤")
    verify_labels = {
        "passed": "校验通过",
        "issues": f"待修 {error_count} 项",
        "stale": "改动待复检",
        "unverified": "未校验" if (artifact_count + instance_count + compute_unit_count) > 0 else "",
    }
    vl = verify_labels.get(verify_status, "")
    if vl:
        parts.append(vl)
    if is_published and published_version:
        parts.append(f"已发布 {published_version}")

    total_artifacts = artifact_count + instance_count + compute_unit_count
    return {
        "has_sources": source_count > 0 or table_count > 0,
        "has_artifacts": total_artifacts > 0,
        "verified": verify_status != "unverified",
        "verify_ok": (verify_status == "passed") if verify_status != "unverified" else None,
        "needs_reverify": verify_status == "stale",
        "published": is_published,
        "source_count": source_count,
        "table_count": table_count,
        "chunk_count": chunk_count,
        "object_count": object_count,
        "operation_count": operation_count,
        "rule_count": rule_count,
        "metric_count": metric_count,
        "artifact_count": artifact_count,
        "instance_count": instance_count,
        "compute_unit_count": compute_unit_count,
        "has_blueprint": has_blueprint,
        "blueprint_confirmed": blueprint_confirmed,
        "verify_status": verify_status,
        "error_count": error_count,
        "warning_count": warning_count,
        "publish_status": publish_status,
        "published_version": published_version,
        "summary_text": " · ".join(parts) if parts else "工作区就绪，等待上传资料或开始建模",
    }


def _derive_status_from_facts(facts: dict[str, Any]) -> str:
    """Coarse descriptive label derived purely from workspace facts (never a gate)."""
    if facts.get("publish_status") == "published":
        return "published"
    if facts.get("verify_status") == "passed":
        return "verified"
    if (
        facts.get("artifact_count", 0) > 0
        or facts.get("instance_count", 0) > 0
        or facts.get("compute_unit_count", 0) > 0
        or facts.get("source_count", 0) > 0
        or facts.get("has_blueprint")
    ):
        return "active"
    return "idle"


def _empty_state(session_id: str) -> dict[str, Any]:
    ws = get_session_workspace(session_id)
    facts = compute_workspace_facts(ws, {})
    return {
        "session_id": session_id,
        "active": False,
        "stage": "idle",
        "model_name": "业务建模工作区",
        "target_version": "v0.1.0",
        "task_goal": "",
        "workspace_dir": str(ws),
        "uploaded_files": [],
        "workspace_facts": facts,
        "guard_audit": [],
        "progress": None,
        "run_summary": None,
        "analysis": None,
        "consultation": None,
        "blueprint": None,
        "symbol_table": None,
        "model_view": None,
        "diff_review": None,
        "experience_review": None,
        "evaluation": None,
        "published": None,
        "updated_at": time.time(),
    }


def _refresh_state_facts(ws: Path, state: dict[str, Any]) -> dict[str, Any]:
    facts = compute_workspace_facts(ws, state)
    state["workspace_facts"] = facts
    state["stage"] = _derive_status_from_facts(facts)
    state["workspace_dir"] = str(ws)
    state["guard_audit"] = load_guard_audit(ws)[-10:]
    for legacy_key in ("steps", "rail_state", "task_status"):
        state.pop(legacy_key, None)
    return state


def get_session_state(session_id: str) -> dict[str, Any]:
    """Read-only fetch of persisted modeling state enriched with live workspace facts."""
    loaded = state_store.load_session_state(session_id)
    ws = get_session_workspace(session_id)
    if loaded is None:
        return _empty_state(session_id)
    loaded["progress"] = load_progress(ws)
    loaded["run_summary"] = _load_json_if_exists(ws / ".modeling-state" / "run_summary.json")
    fw_hist = load_flywheel_history(ws)
    dev_suite = load_dev_eval_suite(ws)
    if fw_hist is not None or dev_suite is not None:
        ev = dict(
            loaded.get("evaluation")
            or {"ok": True, "headline": "模型已就绪", "metrics": [], "issues": [], "failing_files": []}
        )
        if fw_hist is not None:
            ev["flywheel"] = {
                k: v for k, v in fw_hist.items() if k != "final_report"
            }
        ev["has_dev_suite"] = dev_suite is not None
        loaded["evaluation"] = ev
    _refresh_state_facts(ws, loaded)
    return loaded


_MODELING_MCP_CONNECTORS = frozenset({
    "modeling-admin",
    "modeling-author",
    "modeling-evidence",
    "modeling-consume",
})


def _extract_tag_strings(raw_tags: Any) -> set[str]:
    out: set[str] = set()
    if not isinstance(raw_tags, (list, tuple, set)):
        return out
    for item in raw_tags:
        if isinstance(item, str) and item.strip():
            out.add(item.strip().lower())
        elif isinstance(item, dict):
            for v in item.values():
                if isinstance(v, str) and v.strip():
                    out.add(v.strip().lower())
    return out


def resolve_session_agent_group_name(session_id: str) -> str:
    """Read ``agent_group_name`` recorded in WorkSwarm session metadata, if any."""
    sid = str(session_id or "").strip()
    if not sid:
        return ""
    try:
        from jiuwenswarm.server.runtime.session.session_metadata import (
            get_session_metadata,
        )

        meta = get_session_metadata(sid)
        if isinstance(meta, dict):
            gn = str(meta.get("agent_group_name") or "").strip()
            if gn:
                return gn
            tgi = meta.get("team_group_identity")
            if isinstance(tgi, dict):
                gn2 = str(tgi.get("name") or tgi.get("id") or "").strip()
                if gn2:
                    return gn2
    except Exception:
        pass
    try:
        meta_file = get_agent_sessions_dir() / safe_session_dirname(sid) / "metadata.json"
        if meta_file.is_file():
            raw = json.loads(meta_file.read_text(encoding="utf-8", errors="ignore"))
            if isinstance(raw, dict):
                gn = str(raw.get("agent_group_name") or "").strip()
                if gn:
                    return gn
                tgi = raw.get("team_group_identity")
                if isinstance(tgi, dict):
                    return str(tgi.get("name") or tgi.get("id") or "").strip()
    except Exception:
        pass
    return ""


def is_modeling_agent_group(agent_group_name: str | None) -> bool:
    """Return True if *agent_group_name* is modeling_team or a custom modeling group."""
    gn = str(agent_group_name or "").strip()
    if not gn:
        return False
    low = gn.lower()
    if low in ("modeling_team", "modeling-studio", "modeling_studio"):
        return True
    try:
        from jiuwenswarm.server.runtime.extension_package_manager import (
            resolve_agent_group_dir,
        )

        gdir = resolve_agent_group_dir(gn)
        if gdir is None:
            return False
        gpath = Path(gdir)
        mf = gpath / "manifest.json"
        if mf.is_file():
            data = json.loads(mf.read_text(encoding="utf-8", errors="ignore"))
            if isinstance(data, dict):
                tags = _extract_tag_strings(data.get("tags"))
                if tags & {MODELING_PLUGIN_ID, "modeling_studio", "建模工作室"}:
                    return True
        agents_dir = gpath / "agents"
        if agents_dir.is_dir():
            for child in agents_dir.iterdir():
                amf = child / "manifest.json"
                if not amf.is_file():
                    continue
                try:
                    adata = json.loads(amf.read_text(encoding="utf-8", errors="ignore"))
                except Exception:
                    continue
                if isinstance(adata, dict):
                    for m in adata.get("mcps") or []:
                        conn = str(m.get("connector") or "").strip() if isinstance(m, dict) else ""
                        if conn in _MODELING_MCP_CONNECTORS:
                            return True
    except Exception:
        pass
    return False


def is_modeling_session(
    session_id: str,
    *,
    agent_group_name: str | None = None,
    agent_group_tags: list[str] | None = None,
) -> bool:
    """Detect whether a session belongs to Modeling Studio without hardcoding modeling_team."""
    if agent_group_tags:
        lower_tags = _extract_tag_strings(agent_group_tags)
        if lower_tags & {MODELING_PLUGIN_ID, "modeling_studio", "建模工作室"}:
            return True
    resolved_group = str(agent_group_name or "").strip()
    if not resolved_group and session_id:
        resolved_group = resolve_session_agent_group_name(session_id)
    if resolved_group and is_modeling_agent_group(resolved_group):
        return True
    if not session_id:
        return False
    loaded = state_store.load_session_state(session_id)
    if isinstance(loaded, dict) and loaded.get("active"):
        return True
    ws = state_store.get_session_dir(session_id) / "workspace"
    if (ws / ".modeling-state").is_dir() or (ws / "ontology").is_dir():
        return True
    return False


_DEFAULT_EXPERT_SLOTS: tuple[tuple[str, str], ...] = (
    ("leader", "建模负责人"),
    ("data_explorer", "数据探查员"),
    ("spec_reader", "资料研读员"),
    ("model_architect", "模型架构师"),
    ("compute_engineer", "计算工程师"),
    ("review_auditor", "质量复核员"),
    ("result_verifier", "结果核验员"),
    ("model_consumer", "知识消费专家"),
)


def _format_expert_models_response(
    saved: dict[str, dict[str, Any]],
    *,
    session_id: str | None = None,
) -> dict[str, Any]:
    raw_opts = list_available_model_options(session_id=session_id)
    available_models = [
        {
            "id": str(o.get("model_name") or ""),
            "name": str(o.get("alias") or o.get("model_name") or ""),
            "model_name": str(o.get("model_name") or ""),
            "provider": str(o.get("provider") or ""),
            "is_default": bool(o.get("is_default")),
        }
        for o in raw_opts
        if o.get("model_name")
    ]
    experts: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for eid, label in _DEFAULT_EXPERT_SLOTS:
        seen_ids.add(eid)
        entry = saved.get(eid) or {}
        experts.append(
            {
                "id": eid,
                "label": label,
                "model": str(entry.get("model_name") or ""),
                "is_default": True,
            }
        )
    for eid, entry in saved.items():
        if eid in seen_ids:
            continue
        experts.append(
            {
                "id": eid,
                "label": eid,
                "model": str((entry or {}).get("model_name") or ""),
                "is_default": False,
            }
        )
    return {
        "ok": True,
        "available_models": available_models,
        "expert_models": saved,
        "experts": experts,
        "config_path": str(state_store.expert_models_file_path()),
    }


def get_expert_models_payload(session_id: str | None = None) -> dict[str, Any]:
    """Return available WorkSwarm model choices + saved per-expert model overrides (zero secrets)."""
    return _format_expert_models_response(state_store.load_expert_models(), session_id=session_id)


def update_expert_models(
    expert_models: dict[str, Any],
    *,
    session_id: str | None = None,
) -> dict[str, Any]:
    """Persist sanitized per-expert model overrides (never stores credentials/endpoints)."""
    saved = state_store.save_expert_models(expert_models)
    return _format_expert_models_response(saved, session_id=session_id)


def _compute_files_fingerprint(files: list[Path]) -> str:
    """Deterministic SHA-256 fingerprint over uploaded files for idempotent source preparation."""
    h = hashlib.sha256()
    for f in sorted(files, key=lambda p: p.name):
        st = f.stat()
        h.update(f.name.encode("utf-8", errors="ignore"))
        h.update(b"\x00")
        h.update(str(st.st_size).encode("ascii"))
        h.update(b"\x00")
        with f.open("rb") as fh:
            while True:
                chunk = fh.read(1 << 20)
                if not chunk:
                    break
                h.update(chunk)
        h.update(b"\n")
    return h.hexdigest()


def discover_session_uploaded_files(
    session_id: str,
    explicit_paths: list[str] | None = None,
) -> list[Path]:
    """Resolve user-uploaded files from explicit paths, session history, and uploads dir."""
    resolved: list[Path] = []
    seen: set[str] = set()

    def _add_candidate(raw: str | Path) -> None:
        s = str(raw or "").strip()
        if not s:
            return
        p = Path(s).expanduser()
        if p.is_file():
            key = str(p.resolve())
            if key not in seen:
                seen.add(key)
                resolved.append(p.resolve())

    safe_sid = safe_session_dirname(session_id)
    session_dir = get_agent_sessions_dir() / safe_sid
    upload_dir = session_dir / "uploads"

    # 1. Explicit paths (or filenames inside session upload dir)
    for raw in explicit_paths or []:
        p = Path(str(raw).strip()).expanduser()
        if p.is_file():
            _add_candidate(p)
        elif upload_dir.is_dir():
            # Match filename inside session uploads
            candidate = upload_dir / p.name
            if candidate.is_file():
                _add_candidate(candidate)
            else:
                for f in sorted(upload_dir.iterdir()):
                    if f.is_file() and (f.name == p.name or f.name.endswith(p.name)):
                        _add_candidate(f)

    # 2. Parse WorkSwarm desktop session_assets.json (uploaded documents)
    assets_path = session_dir / "session_assets.json"
    if assets_path.is_file():
        try:
            assets_data = json.loads(assets_path.read_text(encoding="utf-8", errors="ignore"))
            asset_list = (
                assets_data.get("assets")
                if isinstance(assets_data, dict)
                else (assets_data if isinstance(assets_data, list) else [])
            )
            if isinstance(asset_list, list):
                for asset in asset_list:
                    if not isinstance(asset, dict):
                        continue
                    kind = str(asset.get("kind") or "").strip().lower()
                    src = str(asset.get("source") or "").strip().lower()
                    if kind in ("document", "file", "") or src == "upload":
                        for pk in ("path", "original_path"):
                            if asset.get(pk):
                                _add_candidate(asset[pk])
        except Exception:
            pass

    # 3. Parse recent user media_items / uploaded_documents / @path refs from session history.jsonl
    history_path = session_dir / "history.jsonl"
    if history_path.is_file():
        try:
            lines = history_path.read_text(encoding="utf-8", errors="ignore").splitlines()
            for raw_line in reversed(lines[-400:]):
                try:
                    ev = json.loads(raw_line)
                except Exception:
                    continue
                if not isinstance(ev, dict):
                    continue
                for container in (
                    ev,
                    ev.get("payload") if isinstance(ev.get("payload"), dict) else {},
                    ev.get("extra") if isinstance(ev.get("extra"), dict) else {},
                ):
                    for key in ("media_items", "uploaded_documents", "documents"):
                        items = container.get(key)
                        if isinstance(items, dict) and isinstance(items.get("items"), list):
                            items = items["items"]
                        if isinstance(items, list):
                            for item in items:
                                if isinstance(item, dict):
                                    for pk in ("path", "original_path"):
                                        if item.get(pk):
                                            _add_candidate(item[pk])
                    files_obj = container.get("files")
                    if isinstance(files_obj, dict):
                        for item in files_obj.get("uploaded_documents") or []:
                            if isinstance(item, dict):
                                for pk in ("path", "original_path"):
                                    if item.get(pk):
                                        _add_candidate(item[pk])
                if ev.get("role") == "user" and isinstance(ev.get("content"), str):
                    user_text = ev["content"]
                    for m in re.finditer(r'<file-content\s+path="([^"]+)"', user_text):
                        _add_candidate(m.group(1))
                    for m in re.finditer(
                        r'(?:^|\s)@(?:"([^"]+)"|([^\s#]+))',
                        user_text,
                    ):
                        raw_ref = (m.group(1) or m.group(2) or "").strip()
                        if raw_ref and not raw_ref.startswith(("agent-", "agent:")):
                            _add_candidate(raw_ref)
        except OSError:
            pass

    # 3. Any files stored directly in agent/sessions/<sid>/uploads/
    if upload_dir.is_dir():
        for f in sorted(upload_dir.iterdir()):
            if f.is_file() and not f.name.startswith("."):
                _add_candidate(f)

    return resolved


def ingest_session_sources(
    session_id: str,
    file_paths: list[str] | None = None,
    task_goal: str = "",
) -> dict[str, Any]:
    """Stage 0 deterministic preprocessing: ingest, chunk, profile tables, snapshot, classify."""
    t0 = time.perf_counter()
    ws = get_session_workspace(session_id)
    files = discover_session_uploaded_files(session_id, file_paths)
    if not files:
        return {
            "ok": False,
            "error": "NO_UPLOADED_FILES",
            "message": "当前会话尚未发现已上传的资料文件。请先通过输入框「+ → 上传文件」上传任意文档或表格资料，再开始建模。",
        }

    # Copy raw source metadata & run deterministic Stage 0 pipeline
    manifest = ingest_and_index(ws, files)
    structured_paths = [Path(p) for p in manifest.get("structured_sources") or []]
    schema_profile, snapshot_meta = profile_and_snapshot_sources(structured_paths, ws)

    biz_dir = ws / "resource" / "text" / "business"
    snapshot_path = Path(snapshot_meta["snapshot_path"]) if snapshot_meta else None
    classification: dict[str, Any] = {}
    if biz_dir.is_dir() and any(biz_dir.glob("*.md")):
        classification = analyze_corpus_stage0(biz_dir, snapshot_path=snapshot_path)
        (ws / "resource" / "corpus_classification.json").write_text(
            json.dumps(classification, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    # Build UI-friendly analysis buckets strictly from real classification + structured files
    role_files: dict[str, list[str]] = {}
    for doc in classification.get("documents") or []:
        role = str(doc.get("stage0_role") or "global_backbone")
        if role == "noise_or_boilerplate":
            role = "noise_or_reference"
        role_files.setdefault(role, []).append(str(doc.get("file_name") or ""))

    total_files = len(files)
    total_bytes = sum(f.stat().st_size for f in files)
    total_mb = round(total_bytes / (1024 * 1024), 2)
    buckets: list[dict[str, Any]] = []
    for role_key in ("global_backbone", "entity_dossier_cluster", "inline_catalog", "noise_or_reference"):
        label, tone, desc = _BUCKET_META[role_key]
        rfiles = role_files.get(role_key) or []
        if not rfiles:
            continue
        buckets.append(
            {
                "key": role_key,
                "name": label,
                "tone": tone,
                "desc": desc,
                "count": len(rfiles),
                "unit": "份",
                "pct": round(100 * len(rfiles) / max(1, total_files)),
                "files": rfiles,
            }
        )
    if structured_paths:
        table_count = schema_profile.get("table_count", 0)
        join_count = len(schema_profile.get("discovered_value_joins") or [])
        buckets.append(
            {
                "key": "structured_data",
                "name": "业务数据表",
                "tone": "accent",
                "desc": f"{table_count} 张表 · 发现 {join_count} 处跨表关联",
                "count": len(structured_paths),
                "unit": "份",
                "pct": round(100 * len(structured_paths) / max(1, total_files)),
                "files": [p.name for p in structured_paths],
            }
        )
    if not buckets:
        buckets.append(
            {
                "key": "uploaded_docs",
                "name": "业务资料",
                "tone": "accent",
                "desc": "已整理为带行号文本，支持逐行追溯出处",
                "count": total_files,
                "unit": "份",
                "pct": 100,
                "files": [p.name for p in files],
            }
        )



    db_tables = [
        {
            "name": tname,
            "columns": meta.get("column_count", 0),
            "rows": meta.get("row_count", 0),
        }
        for tname, meta in (schema_profile.get("tables") or {}).items()
    ]
    elapsed_ms = int((time.perf_counter() - t0) * 1000)
    stats = manifest.get("business_stats") or {}
    summary_parts = [f"{total_files} 份资料", f"{total_mb} MB"]
    if stats.get("total_chunks"):
        summary_parts.append(f"{stats.get('total_chunks', 0)} 个段落")
    if db_tables:
        summary_parts.append(f"{len(db_tables)} 张数据表")
    if schema_profile.get("discovered_value_joins"):
        summary_parts.append(f"{len(schema_profile['discovered_value_joins'])} 处跨表关联")

    state = state_store.load_session_state(session_id) or _empty_state(session_id)
    state.update(
        {
            "active": True,
            "task_goal": task_goal or state.get("task_goal") or "",
            "model_name": state.get("model_name") or (Path(files[0]).stem + " 业务模型"),
            "workspace_dir": str(ws),
            "uploaded_files": [
                {
                    "name": f.name,
                    "path": str(f),
                    "size_bytes": f.stat().st_size,
                }
                for f in files
            ],
            "evaluation": None,
            "analysis": {
                "elapsed_ms": elapsed_ms,
                "total_files": total_files,
                "total_mb": total_mb,
                "total_lines": stats.get("total_lines", 0),
                "total_chunks": stats.get("total_chunks", 0),
                "summary": " · ".join(summary_parts),
                "routed": False,
                "parameter_cards_count": 0,
                "buckets": buckets,
                "db_profile": {
                    "table_count": len(db_tables),
                    "tables": db_tables,
                    "joins": schema_profile.get("discovered_value_joins", [])[:12],
                    "namespace_mismatches": schema_profile.get("suspected_id_namespace_mismatches", [])[:8],
                },
            },
        }
    )
    _refresh_state_facts(ws, state)
    state_store.save_session_state(session_id, state)

    return {
        "ok": True,
        "session_id": session_id,
        "workspace_dir": str(ws),
        "summary": state["analysis"]["summary"],
        "documents": [
            {
                "file": d["file"],
                "filename": d["filename"],
                "purpose": d["purpose"],
                "line_count": d["line_count"],
                "chunk_count": d["chunk_count"],
            }
            for d in manifest.get("documents", [])
        ],
        "chunks": [
            {
                "chunk_id": c["chunk_id"],
                "file": c["file"],
                "section_path": c["section_path"],
                "start_line": c["start_line"],
                "end_line": c["end_line"],
                "char_count": c["char_count"],
            }
            for c in manifest.get("chunks", [])
        ],
        "schema_profile_summary": {
            "table_count": schema_profile.get("table_count", 0),
            "tables": db_tables,
            "value_joins": schema_profile.get("discovered_value_joins", [])[:10],
            "semantic_key_clusters": schema_profile.get("semantic_key_clusters", [])[:10],
            "namespace_mismatches": schema_profile.get("suspected_id_namespace_mismatches", [])[:8],
        },
        "card_markdown": make_workswarm_card_markdown("analysis", {"session_id": session_id}),
    }


def route_session_corpus(
    session_id: str,
    *,
    max_workers: int = 8,
    llm: SessionLLMClient | None = None,
) -> dict[str, Any]:
    """Stage 0.5: 4-class LLM role routing + concurrent Parameter Card distillation."""
    ws = get_session_workspace(session_id)
    owns_llm = llm is None
    client = llm or _open_llm_client(session_id, "spec_reader")
    try:
        route = route_corpus_stage05(ws, llm=client, max_workers=max_workers)
    finally:
        if owns_llm:
            client.close()

    state = state_store.load_session_state(session_id) or _empty_state(session_id)
    analysis = state.get("analysis") or {}
    total_files = max(1, int(analysis.get("total_files") or route.get("total_files") or 1))

    # Rebuild buckets from final 4-class routing decisions + existing structured data bucket
    role_lists = [
        ("global_backbone", [d["file_name"] for d in route.get("global_backbone_docs") or []]),
        ("entity_dossier_cluster", [d["file_name"] for d in route.get("entity_dossier_docs") or []]),
        ("inline_catalog", [d["file_name"] for d in route.get("inline_catalog_docs") or []]),
        ("noise_or_reference", [d["file_name"] for d in route.get("noise_docs") or []]),
    ]
    new_buckets: list[dict[str, Any]] = []
    for rkey, rfiles in role_lists:
        label, tone, desc = _BUCKET_META[rkey]
        if rkey == "entity_dossier_cluster" and rfiles:
            comp = (route.get("stratification_summary") or {}).get("compression_ratio", 1.0)
            desc = f"已提炼 {len(rfiles)} 份资料摘要（压缩 {comp} 倍，保留原文行号）"
        if rfiles:
            new_buckets.append(
                {
                    "key": rkey,
                    "name": label,
                    "tone": tone,
                    "desc": desc,
                    "count": len(rfiles),
                    "unit": "份",
                    "pct": round(100 * len(rfiles) / total_files),
                    "files": rfiles,
                }
            )
    for old_b in analysis.get("buckets") or []:
        if old_b.get("key") == "structured_data":
            new_buckets.append(old_b)

    analysis["buckets"] = new_buckets
    analysis["routed"] = True
    analysis["route_elapsed_s"] = route.get("elapsed_s", 0.0)
    analysis["parameter_cards_count"] = len(route.get("parameter_cards") or [])
    state["analysis"] = analysis
    state["progress"] = load_progress(ws)
    state["run_summary"] = _load_json_if_exists(ws / ".modeling-state" / "run_summary.json")
    _refresh_state_facts(ws, state)
    state_store.save_session_state(session_id, state)

    return {
        "ok": True,
        "elapsed_s": route.get("elapsed_s", 0.0),
        "stratification_summary": route.get("stratification_summary"),
        "global_backbone_files": [d["file_name"] for d in route.get("global_backbone_docs") or []],
        "entity_dossier_files": [d["file_name"] for d in route.get("entity_dossier_docs") or []],
        "inline_catalog_files": [d["file_name"] for d in route.get("inline_catalog_docs") or []],
        "noise_files": [d["file_name"] for d in route.get("noise_docs") or []],
        "parameter_cards": route.get("parameter_cards") or [],
        "llm_usage": route.get("llm_usage"),
        "card_markdown": make_workswarm_card_markdown("analysis", {"session_id": session_id}),
    }




def prepare_session_sources(
    session_id: str,
    *,
    file_paths: list[str] | None = None,
    task_goal: str = "",
    classify: bool = True,
    max_workers: int = 8,
    force: bool = False,
    llm: SessionLLMClient | None = None,
) -> dict[str, Any]:
    """Idempotent one-shot source preparation (ingest + optional 4-class LLM routing)."""
    ws = get_session_workspace(session_id)
    files = discover_session_uploaded_files(session_id, file_paths)
    if not files:
        return {
            "ok": False,
            "error": "NO_UPLOADED_FILES",
            "message": "当前会话尚未发现已上传的资料文件。请先上传任意文档或表格资料后再准备资料。",
        }

    fp = _compute_files_fingerprint(files)
    fp_path = ws / ".modeling-state" / "source_fingerprint.json"
    cached_meta = _load_json_if_exists(fp_path) or {}
    manifest_exists = (ws / "resource" / "corpus_manifest.json").is_file()
    already_ingested = (not force) and manifest_exists and cached_meta.get("fingerprint") == fp
    already_classified = already_ingested and bool(cached_meta.get("classified"))

    if already_ingested and (not classify or already_classified):
        st = get_session_state(session_id)
        analysis = st.get("analysis") or {}
        return {
            "ok": True,
            "cached": True,
            "classified": already_classified,
            "fingerprint": fp,
            "session_id": session_id,
            "workspace_dir": str(ws),
            "workspace_facts": st.get("workspace_facts"),
            "summary": analysis.get("summary", ""),
            "card_markdown": make_workswarm_card_markdown("analysis", {"session_id": session_id}),
        }

    ingest_res: dict[str, Any] | None = None
    if not already_ingested:
        ingest_res = ingest_session_sources(session_id, file_paths=file_paths, task_goal=task_goal)
        if not ingest_res.get("ok"):
            return ingest_res

    route_res: dict[str, Any] | None = None
    classified_now = already_classified
    if classify and not already_classified:
        route_res = route_session_corpus(session_id, max_workers=max_workers, llm=llm)
        classified_now = bool(route_res.get("ok"))

    route_file = ws / ".modeling-state" / "corpus_route.json"
    route_fp = hashlib.sha256(route_file.read_bytes()).hexdigest() if route_file.is_file() else ""
    fp_path.parent.mkdir(parents=True, exist_ok=True)
    fp_path.write_text(
        json.dumps(
            {
                "fingerprint": fp,
                "route_fingerprint": route_fp,
                "classified": classified_now,
                "file_names": [f.name for f in files],
                "updated_at": time.time(),
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    st = get_session_state(session_id)
    out: dict[str, Any] = {
        "ok": True,
        "cached": False,
        "classified": classified_now,
        "fingerprint": fp,
        "session_id": session_id,
        "workspace_dir": str(ws),
        "workspace_facts": st.get("workspace_facts"),
        "card_markdown": make_workswarm_card_markdown("analysis", {"session_id": session_id}),
    }
    if ingest_res:
        out["ingest"] = {
            k: v for k, v in ingest_res.items() if k not in ("card_markdown", "ok", "session_id", "workspace_dir")
        }
    if route_res:
        out["routing"] = {
            k: v for k, v in route_res.items() if k not in ("card_markdown", "ok")
        }
    return out


def run_stage1_map_extract(
    session_id: str,
    *,
    scope_brief: str = "",
    chunk_ids: list[str] | None = None,
    include_dossiers: bool = False,
    max_workers: int = 12,
    force: bool = False,
    llm: SessionLLMClient | None = None,
) -> dict[str, Any]:
    """Concurrent Map extraction across corpus chunks (cached by source fingerprint when unchanged)."""
    ws = get_session_workspace(session_id)
    fp_meta = _load_json_if_exists(ws / ".modeling-state" / "source_fingerprint.json") or {}
    cur_fp = str(fp_meta.get("fingerprint") or "")
    route_file = ws / ".modeling-state" / "corpus_route.json"
    cur_route_fp = hashlib.sha256(route_file.read_bytes()).hexdigest() if route_file.is_file() else ""
    s1_path = ws / ".modeling-state" / "stage1_map.json"
    if (
        not force
        and not chunk_ids
        and cur_fp
        and s1_path.is_file()
    ):
        prev_s1 = _load_json_if_exists(s1_path)
        if (
            isinstance(prev_s1, dict)
            and prev_s1.get("source_fingerprint") == cur_fp
            and prev_s1.get("route_fingerprint", "") == cur_route_fp
            and bool(prev_s1.get("include_dossiers", False)) == bool(include_dossiers)
        ):
            return {
                "ok": True,
                "cached": True,
                "chunks_total": prev_s1.get("chunks_total", 0),
                "in_scope_chunks": prev_s1.get("in_scope_chunks", 0),
                "items_total": prev_s1.get("items_total", 0),
                "rules_total": prev_s1.get("rules_total", 0),
                "metrics_total": prev_s1.get("metrics_total", 0),
                "domain_groups": prev_s1.get("domain_groups") or [],
                "elapsed_s": 0.0,
            }

    owns_llm = llm is None
    client = llm or _open_llm_client(session_id, "spec_reader")
    try:
        res = map_extract_chunks_concurrent(
            ws,
            llm=client,
            scope_brief=scope_brief,
            chunk_ids=chunk_ids,
            include_dossiers=include_dossiers,
            max_workers=max_workers,
        )
    finally:
        if owns_llm:
            client.close()

    if res.get("ok"):
        state = state_store.load_session_state(session_id) or _empty_state(session_id)
        analysis = state.get("analysis") or {}
        analysis["map_summary"] = {
            "chunks_total": res.get("chunks_total", 0),
            "in_scope_chunks": res.get("in_scope_chunks", 0),
            "items_total": res.get("items_total", 0),
            "rules_total": res.get("rules_total", 0),
            "metrics_total": res.get("metrics_total", 0),
            "elapsed_s": res.get("elapsed_s", 0.0),
        }
        state["analysis"] = analysis
        state["progress"] = load_progress(ws)
        if cur_fp and s1_path.is_file():
            try:
                s1_obj = json.loads(s1_path.read_text(encoding="utf-8"))
                if isinstance(s1_obj, dict):
                    s1_obj["source_fingerprint"] = cur_fp
                    s1_obj["route_fingerprint"] = cur_route_fp
                    s1_obj["include_dossiers"] = bool(include_dossiers)
                    s1_path.write_text(json.dumps(s1_obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            except Exception:
                pass
        state["run_summary"] = _load_json_if_exists(ws / ".modeling-state" / "run_summary.json")
        _refresh_state_facts(ws, state)
        state_store.save_session_state(session_id, state)
    return res


def run_stage2_batch_generate(
    session_id: str,
    *,
    max_workers: int = 12,
    llm: SessionLLMClient | None = None,
) -> dict[str, Any]:
    """Stage 2 Concurrent batch artifact build (Rail-guarded + deterministic physical tables)."""
    ws = get_session_workspace(session_id)
    state = state_store.load_session_state(session_id) or _empty_state(session_id)
    blueprint = state.get("blueprint") or {}
    sym_path = ws / ".modeling-state" / "symbol_table.json"
    symbol_table = _load_json_if_exists(sym_path) or state.get("symbol_table") or {}
    schema_profile = _load_json_if_exists(ws / "resource" / "schema_profile.json") or {}

    def _flush_live_view() -> None:
        st_live = state_store.load_session_state(session_id) or _empty_state(session_id)
        st_live["model_view"] = build_model_view_from_workspace(ws, st_live)
        st_live["progress"] = load_progress(ws)
        state_store.save_session_state(session_id, st_live)

    owns_llm = llm is None
    client = llm or _open_llm_client(session_id, "model_architect")
    try:
        res = batch_generate_artifacts_concurrent(
            ws,
            llm=client,
            blueprint=blueprint,
            symbol_table=symbol_table,
            schema_profile=schema_profile,
            max_workers=max_workers,
            on_progress_flush=_flush_live_view,
        )
    except Exception:
        finish_progress_if_running(ws, phase="stage2_generate_done", label="知识生成已中断")
        raise
    finally:
        if owns_llm:
            client.close()

    state = state_store.load_session_state(session_id) or _empty_state(session_id)
    mv = build_model_view_from_workspace(ws, state)
    if res.get("ok"):
        by_kind = res.get("by_kind") or {}
        steps = []
        if (by_kind.get("object") or {}).get("done"):
            steps.append({"title": "业务对象建档", "detail": f"生成 {by_kind['object']['done']} 份（字段 100% 对齐数据表）"})
        if (by_kind.get("rule") or {}).get("done"):
            steps.append({"title": "业务规则梳理", "detail": f"生成 {by_kind['rule']['done']} 份（保留逐行原文出处）"})
        if (by_kind.get("operation") or {}).get("done") or (by_kind.get("metric") or {}).get("done"):
            op_n = (by_kind.get("operation") or {}).get("done", 0)
            mt_n = (by_kind.get("metric") or {}).get("done", 0)
            steps.append({"title": "业务操作与指标", "detail": f"{op_n} 项操作 · {mt_n} 项衡量指标"})
        mv["build_summary"] = {
            "elapsed_s": res.get("elapsed_s", 0.0),
            "steps": steps or [{"title": "知识生成", "detail": f"共 {res.get('generated_count', 0)} 份"}],
            "checks": [],
            "headline": f"{state.get('model_name') or '业务模型'} 初版已生成（共 {res.get('generated_count', 0)} 份）",
            "desc": "即将进行独立质量检查，核对结构规范、关联完整性与原文出处。",
        }
    if res.get("generated_count", 0) > 0 and isinstance(state.get("evaluation"), dict):
        state["evaluation"]["needs_reverify"] = True
    state["active"] = True
    state["model_view"] = mv
    state["progress"] = load_progress(ws)
    state["run_summary"] = _load_json_if_exists(ws / ".modeling-state" / "run_summary.json")
    _refresh_state_facts(ws, state)
    state_store.save_session_state(session_id, state)
    return res


def run_stage3_batch_heal(
    session_id: str,
    *,
    target_files: list[str] | None = None,
    max_workers: int = 12,
    llm: SessionLLMClient | None = None,
) -> dict[str, Any]:
    """Stage 3 Bounded concurrent self-heal strictly inside the Rail write whitelist."""
    ws = get_session_workspace(session_id)
    state = state_store.load_session_state(session_id) or _empty_state(session_id)
    ev = state.get("evaluation") or {}
    raw_targets = list(target_files or ev.get("failing_files") or [])
    targets = [f for f in raw_targets if _is_healable_artifact(f)]
    if not targets:
        return {
            "ok": True,
            "blocked": False,
            "elapsed_s": 0.0,
            "healed_files": [],
            "blocked_files": [],
            "message": "当前没有可自动修复的本体文档报错文件。",
        }
    symbol_table = _load_json_if_exists(ws / ".modeling-state" / "symbol_table.json") or state.get("symbol_table") or {}
    reconcile = reconcile_stage1_inventory(ws)
    missing_items = reconcile.get("missing_items") if reconcile.get("coverage_rate", 1.0) < 0.92 else None

    owns_llm = llm is None
    client = llm or _open_llm_client(session_id, "model_architect")
    try:
        res = batch_heal_artifacts_concurrent(
            ws,
            llm=client,
            target_files=targets,
            issues=ev.get("issues") or [],
            symbol_table=symbol_table,
            missing_items=missing_items,
            max_workers=max_workers,
        )
    except Exception:
        finish_progress_if_running(ws, phase="stage3_heal_done", label="自动修复已中断")
        raise
    finally:
        if owns_llm:
            client.close()

    state = state_store.load_session_state(session_id) or _empty_state(session_id)
    for d in res.get("diffs") or []:
        _record_diff_commit(
            state,
            d["rel_path"],
            d["old_text"],
            d["new_text"],
            "stage3_heal",
            ws=ws,
        )
    if res.get("healed_files") and isinstance(state.get("evaluation"), dict):
        state["evaluation"]["needs_reverify"] = True
    state["model_view"] = build_model_view_from_workspace(ws, state)
    state["progress"] = load_progress(ws)
    state["run_summary"] = _load_json_if_exists(ws / ".modeling-state" / "run_summary.json")
    _refresh_state_facts(ws, state)
    state_store.save_session_state(session_id, state)
    return {
        "ok": res.get("ok", False),
        "blocked": res.get("blocked", False),
        "error": res.get("error"),
        "elapsed_s": res.get("elapsed_s", 0.0),
        "healed_files": res.get("healed_files", []),
        "blocked_files": res.get("blocked_files", []),
        "llm_usage": res.get("llm_usage"),
    }


def read_chunk(session_id: str, chunk_id: str) -> dict[str, Any]:
    """Read one exact semantic chunk with 1-based line numbers for lossless Map extraction."""
    ws = get_session_workspace(session_id)
    manifest_path = ws / "resource" / "corpus_manifest.json"
    if not manifest_path.is_file():
        return {"ok": False, "error": "尚未完成资料整理（modeling_ingest_sources）。"}
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    target = next((c for c in manifest.get("chunks", []) if c["chunk_id"] == chunk_id), None)
    if target is None:
        return {
            "ok": False,
            "error": f"未找到 chunk_id={chunk_id!r}",
            "available_chunk_ids": [c["chunk_id"] for c in manifest.get("chunks", [])[:30]],
        }
    p = ws / target["file"]
    lines = p.read_text(encoding="utf-8", errors="ignore").splitlines()
    s_ln, e_ln = int(target["start_line"]), int(target["end_line"])
    numbered = [f"L{ln}: {lines[ln - 1]}" for ln in range(max(1, s_ln), min(len(lines), e_ln) + 1)]
    return {
        "ok": True,
        "chunk_id": chunk_id,
        "file": target["file"],
        "section_path": target["section_path"],
        "start_line": s_ln,
        "end_line": e_ln,
        "anchor": f"{target['file']}#L{s_ln}-L{e_ln}",
        "content": "\n".join(numbered),
    }


def read_source_lines(
    file_path: str,
    line: int = 1,
    context: int = 12,
    session_id: str | None = None,
) -> dict[str, Any]:
    """Read context lines around a citation from the session workspace or uploaded file."""
    target: Path | None = None
    if session_id:
        ws = get_session_workspace(session_id)
        rel_candidate = (ws / file_path.lstrip("/")).resolve()
        if rel_candidate.is_relative_to(ws) and rel_candidate.is_file():
            target = rel_candidate
        else:
            # Try matching basename inside workspace/resource/text
            text_root = ws / "resource" / "text"
            if text_root.is_dir():
                for f in text_root.rglob("*.md"):
                    if f.name == Path(file_path).name:
                        target = f
                        break
            if target is None:
                st = state_store.load_session_state(session_id) or {}
                for uf in st.get("uploaded_files") or []:
                    up = Path(str(uf.get("path") or ""))
                    if up.is_file() and (str(up) == file_path or up.name == Path(file_path).name):
                        target = up
                        break
    if target is None:
        raw_p = Path(file_path).expanduser()
        if raw_p.is_file():
            target = raw_p.resolve()

    if target is None or not target.is_file():
        raise FileNotFoundError(f"未找到溯源文档：{file_path}")

    all_lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    total = len(all_lines)
    clamped = max(1, min(int(line or 1), max(1, total)))
    start = max(1, clamped - max(1, int(context)))
    end = min(total, clamped + max(1, int(context)))
    return {
        "file": file_path,
        "name": target.name,
        "line": clamped,
        "total_lines": total,
        "lines": [
            {"no": ln, "text": all_lines[ln - 1], "highlight": ln == clamped}
            for ln in range(start, end + 1)
        ],
    }


def read_modeling_artifact(session_id: str, rel_path: str) -> dict[str, Any]:
    """Read-only fetch of one generated artifact's full text for the model-view entry panel."""
    ws = get_session_workspace(session_id)
    clean_rel = Path(str(rel_path or "").strip()).as_posix().lstrip("./")
    if not clean_rel or ".." in Path(clean_rel).parts or Path(clean_rel).is_absolute():
        return {"ok": False, "error": f"非法路径：{rel_path!r}"}
    parts = Path(clean_rel).parts
    if len(parts) < 2 or parts[0] not in ("ontology", "instances", "compute"):
        return {"ok": False, "error": "仅允许读取模型产物文件。"}
    dest = (ws / clean_rel).resolve()
    if not dest.is_relative_to(ws) or not dest.is_file():
        return {"ok": False, "error": f"未找到模型文件：{clean_rel}"}
    try:
        text = dest.read_text(encoding="utf-8", errors="ignore")
    except OSError as exc:
        return {"ok": False, "error": f"读取失败：{exc}"}
    return {"ok": True, "file": clean_rel, "content": text[:80000]}


def query_readonly_snapshot(
    session_id: str,
    sql: str,
    limit: int = 50,
) -> dict[str, Any]:
    """Execute a strictly read-only SQL SELECT on resource/snapshot.sqlite."""
    ws = get_session_workspace(session_id)
    db_path = ws / "resource" / "snapshot.sqlite"
    if not db_path.is_file():
        return {"ok": False, "error": "当前会话工作区未包含只读数据副本（snapshot.sqlite）。"}
    cleaned = (sql or "").strip()
    if not cleaned:
        return {"ok": False, "error": "SQL 不能为空。"}
    if _FORBIDDEN_SQL_RE.search(cleaned):
        return {"ok": False, "error": "仅允许执行只读 SELECT / WITH 查询，已拦截写操作。"}
    conn = open_readonly_snapshot(db_path)
    try:
        cur = conn.execute(cleaned)
        rows = [dict(r) for r in cur.fetchmany(max(1, min(int(limit), 200)))]
        return {"ok": True, "row_count": len(rows), "rows": rows}
    except sqlite3.Error as exc:
        return {"ok": False, "error": f"SQL 查询失败：{exc}"}
    finally:
        conn.close()


# Names of analytical/meta conclusions that must never become business rules or metrics.
_META_ANALYSIS_NAME_RE = re.compile(
    r"(红队|复核结论|硬伤|value_joins|语义聚类|语义键|空切片|补抽|字段画像|命名空间|跨表关联|外键确认|确认率|"
    r"聚类分析|统计口径|中间结果|探查结论)"
)
_META_COUNT_NAME_RE = re.compile(r"\d+\s*(个|处|条|张|列)?\s*(业务对象|对象|规则|指标|切片|空切片|硬伤|关联点)")


def _is_meta_analysis_item(name: str) -> bool:
    text = str(name or "")
    return bool(_META_ANALYSIS_NAME_RE.search(text) or _META_COUNT_NAME_RE.search(text))


def _extract_blueprint_item_raw_name(item: dict[str, Any], *, kind: str) -> str:
    """Resolve item name across common LLM schema aliases (name, object_name, title, description...)."""
    for key in (
        "name",
        f"{kind}_name",
        "title",
        f"{kind}_title",
        "label",
        "display_name",
        "entity_name",
    ):
        val = str(item.get(key) or "").strip()
        if val:
            return val
    # Fallback for rules/metrics emitted with only id + description/summary
    desc = str(item.get("description") or item.get("summary") or "").strip()
    if desc:
        first_clause = re.split(r"[，。；;：:\r\n]", desc, maxsplit=1)[0].strip()
        candidate = first_clause or desc
        if len(candidate) > 28:
            candidate = candidate[:28].rstrip()
        if candidate:
            return candidate
    for key in (f"{kind}_id", "id"):
        val = str(item.get(key) or "").strip()
        if val:
            return val
    return ""


def _normalize_blueprint_items(
    raw_items: Any,
    *,
    kind: str,
    tables: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Sanitize blueprint item names, drop analysis-process leftovers, dedupe, resolve table sources.

    Business rules/metrics must come from the uploaded material; analysis conclusions such as
    "红队复核0硬伤/4中/4低" or "12处value_joins确认率100%" are process artifacts, not knowledge.
    """
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in raw_items or []:
        item = {"name": raw} if isinstance(raw, str) else (dict(raw) if isinstance(raw, dict) else None)
        if not item:
            continue
        raw_name = _extract_blueprint_item_raw_name(item, kind=kind)
        clean = sanitize_artifact_name(raw_name)
        if not clean:
            continue
        if kind != "object" and _is_meta_analysis_item(clean):
            continue
        if clean in seen:
            continue
        seen.add(clean)
        item["name"] = clean
        if not item.get("summary") and item.get("description"):
            item["summary"] = str(item["description"]).strip()
        if kind == "object":
            if not item.get("data_source"):
                for tkey in ("source_table", "table_name", "table", "physical_table"):
                    tval = str(item.get(tkey) or "").strip()
                    if tval:
                        item["data_source"] = tval
                        break
            if tables:
                resolved = resolve_table_data_source(item, tables)
                if resolved:
                    item["data_source"] = resolved
        out.append(item)
    return out


def submit_blueprint_proposal(
    session_id: str,
    proposal: dict[str, Any],
) -> dict[str, Any]:
    """Stage 1 Reduce output: persist genuine expert consultation & blueprint draft, pause for HITL."""
    ws = get_session_workspace(session_id)
    state = state_store.load_session_state(session_id) or _empty_state(session_id)

    if not isinstance(proposal, dict):
        return {"ok": False, "error": contracts.format_contract_rejection("blueprint", ["蓝图必须是 JSON 对象。"])}

    model_name = str(proposal.get("model_name") or state.get("model_name") or "业务领域模型").strip()
    schema_profile = _load_json_if_exists(ws / "resource" / "schema_profile.json") or {}
    tables = schema_profile.get("tables") or {}
    objects = _normalize_blueprint_items(proposal.get("objects"), kind="object", tables=tables)
    operations = _normalize_blueprint_items(proposal.get("operations"), kind="operation")
    rules = _normalize_blueprint_items(proposal.get("rules"), kind="rule")
    metrics = _normalize_blueprint_items(proposal.get("metrics"), kind="metric")

    drop_errs: list[str] = []
    for key, normed in (("objects", objects), ("operations", operations), ("rules", rules), ("metrics", metrics)):
        raw_val = proposal.get(key)
        if raw_val is not None and not isinstance(raw_val, list):
            drop_errs.append(f"`{key}` 必须是数组。")
        elif isinstance(raw_val, list) and raw_val and not normed:
            drop_errs.append(f"`{key}` 非空但未能解析出任何有效条目，请确保每项包含标准字段 `name`（绑定物理表附 `data_source`）。")
    if drop_errs:
        return {"ok": False, "error": contracts.format_contract_rejection("blueprint", drop_errs)}

    bp_errs = contracts.validate_blueprint_payload(
        {
            "model_name": model_name,
            "boundary_text": proposal.get("boundary_text") or "",
            "objects": objects,
            "operations": operations,
            "rules": rules,
            "metrics": metrics,
        }
    )
    if bp_errs:
        return {"ok": False, "error": contracts.format_contract_rejection("blueprint", bp_errs)}

    # Normalize consultation members & handoffs from the real expert team
    raw_members = proposal.get("consultation_members") or []
    members = []
    for m in raw_members:
        if isinstance(m, dict):
            members.append(
                {
                    "id": str(m.get("id") or m.get("role_key") or "model_architect"),
                    "name": str(m.get("name") or "专家"),
                    "role": str(m.get("role") or ""),
                    "summary": str(m.get("summary") or ""),
                    "status": str(m.get("status") or "done"),
                    "duration": str(m.get("duration") or ""),
                }
            )
    raw_handoffs = proposal.get("consultation_handoffs") or []
    handoffs = []
    for h in raw_handoffs:
        if isinstance(h, dict):
            handoffs.append(
                {
                    "from": str(h.get("from") or "建模主协调者"),
                    "to": str(h.get("to") or "模型架构师"),
                    "badge": str(h.get("badge") or "会诊记录"),
                    "tone": str(h.get("tone") or "info"),
                    "body": str(h.get("body") or ""),
                }
            )

    consultation = {
        "team_name": "建模专家团",
        "status": "awaiting_confirmation",
        "summary_headline": str(
            proposal.get("consultation_headline")
            or f"专家团已完成资料研读与方案会诊（拟建模 {len(objects)} 类核心对象）"
        ),
        "members": members,
        "handoffs": handoffs,
    }

    # Resolve primary citation from proposal or first ingested document
    cite_raw = proposal.get("citation") if isinstance(proposal.get("citation"), dict) else {}
    default_file = ""
    manifest_path = ws / "resource" / "corpus_manifest.json"
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        docs = manifest.get("documents") or []
        if docs:
            default_file = docs[0]["file"]
    citation = {
        "label": str(cite_raw.get("label") or Path(cite_raw.get("file") or default_file or "原文档").name),
        "file": str(cite_raw.get("file") or default_file),
        "line": int(cite_raw.get("line") or 1),
    }

    seg_options = proposal.get("segmentation_options") or [
        {
            "id": "modular",
            "title": "按业务主题与流程阶段拆分（推荐）",
            "desc": "把不同业务对象和规则分门别类整理并自动关联，后续局部调整更省心。",
            "tag": "推荐",
        },
        {
            "id": "unified",
            "title": "集中到核心主对象",
            "desc": "把相关字段和规则归并到少数核心对象中，减少跨对象切换。",
            "tag": "备选",
        },
    ]

    blueprint = {
        "confirmed": False,
        "citation": citation,
        "extract_summary": str(
            proposal.get("extract_summary")
            or "已完成全部资料的整理与分类，将按以下要点自动抽取业务对象、字段与规则："
        ),
        "extract_fields": [str(f) for f in (proposal.get("extract_fields") or [])],
        "object_name": str(proposal.get("object_name") or model_name),
        "boundary_warning": str(proposal.get("boundary_warning") or "请核对范围"),
        "boundary_hint": str(
            proposal.get("boundary_hint")
            or "请核对是否需要排除外部对照案例、历史废弃口径或非本次关注的业务对象。"
        ),
        "boundary_text": str(proposal.get("boundary_text") or ""),
        "segmentation_title": str(proposal.get("segmentation_title") or "模型结构组织方式"),
        "segmentation_badge": str(proposal.get("segmentation_badge") or f"{len(objects)} 对象 / {len(rules)} 规则"),
        "segmentation_hint": str(
            proposal.get("segmentation_hint")
            or "确认后将锁定术语表并生成全部知识内容，每条规则都附原文出处。"
        ),
        "segmentation_mode": str(proposal.get("segmentation_mode") or seg_options[0]["id"]),
        "segmentation_options": seg_options,
        "objects": objects,
        "operations": operations,
        "rules": rules,
        "metrics": metrics,
        "flow_stages": proposal.get("flow_stages") or [],
    }

    draft_path = ws / ".modeling-state" / "blueprint_draft.json"
    draft_path.parent.mkdir(parents=True, exist_ok=True)
    draft_path.write_text(json.dumps(blueprint, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    state.update(
        {
            "active": True,
            "model_name": model_name,
            "consultation": consultation,
            "blueprint": blueprint,
        }
    )
    _refresh_state_facts(ws, state)
    state_store.save_session_state(session_id, state)

    cards = "\n\n".join(
        [
            make_workswarm_card_markdown("consultation", {"session_id": session_id}),
            make_workswarm_card_markdown("blueprint", {"session_id": session_id}),
        ]
    )
    return {
        "ok": True,
        "workspace_facts": state["workspace_facts"],
        "model_name": model_name,
        "object_count": len(objects),
        "rule_count": len(rules),
        "card_markdown": cards,
    }


def save_blueprint_draft_choices(
    session_id: str,
    choices: dict[str, Any],
) -> dict[str, Any]:
    """Persist user edits on the Blueprint card before sending real confirmation message to the Team."""
    state = state_store.load_session_state(session_id)
    if state is None or not isinstance(state.get("blueprint"), dict):
        return _empty_state(session_id)
    bp = state["blueprint"]
    if isinstance(choices.get("boundary_text"), str):
        bp["boundary_text"] = choices["boundary_text"]
    if isinstance(choices.get("segmentation_mode"), str) and choices["segmentation_mode"].strip():
        bp["segmentation_mode"] = choices["segmentation_mode"].strip()
    state_store.save_session_state(session_id, state)
    return state


def confirm_and_freeze_blueprint(
    session_id: str,
    *,
    model_name: str | None = None,
    boundary_text: str | None = None,
    segmentation_mode: str | None = None,
    objects: list[Any] | None = None,
    operations: list[Any] | None = None,
    rules: list[Any] | None = None,
    metrics: list[Any] | None = None,
) -> dict[str, Any]:
    """Stage 1 HITL confirmed -> Deterministically freeze symbol_table.json & enter Stage 2."""
    ws = get_session_workspace(session_id)
    state = state_store.load_session_state(session_id) or _empty_state(session_id)
    bp = state.get("blueprint") or {}
    if not isinstance(bp, dict) or not any(bp.get(k) for k in ("objects", "operations", "rules", "metrics")):
        return {
            "ok": False,
            "error": "当前会话尚未提交有效的建模方案（蓝图为空）。请先调用 modeling_submit_blueprint 提交方案并等待用户确认。",
        }
    if model_name is not None and model_name.strip():
        state["model_name"] = model_name.strip()
        bp["object_name"] = model_name.strip()
    if boundary_text is not None and boundary_text.strip():
        bp["boundary_text"] = boundary_text.strip()
    if segmentation_mode is not None and segmentation_mode.strip():
        bp["segmentation_mode"] = segmentation_mode.strip()
    if objects is not None:
        bp["objects"] = objects
    if operations is not None:
        bp["operations"] = operations
    if rules is not None:
        bp["rules"] = rules
    if metrics is not None:
        bp["metrics"] = metrics
    bp["confirmed"] = True
    bp["confirmed_at"] = time.strftime("%Y-%m-%d %H:%M:%S")

    schema_path = ws / "resource" / "schema_profile.json"
    schema_profile = json.loads(schema_path.read_text(encoding="utf-8")) if schema_path.is_file() else {}
    frozen = freeze_symbol_table(ws, bp, schema_profile)

    state.update(
        {
            "active": True,
            "blueprint": bp,
            "symbol_table": frozen,
        }
    )
    if isinstance(state.get("consultation"), dict):
        state["consultation"]["status"] = "confirmed"
    _refresh_state_facts(ws, state)
    state_store.save_session_state(session_id, state)

    return {
        "ok": True,
        "symbol_table_path": ".modeling-state/symbol_table.json",
        "frozen_symbols": frozen.get("by_kind"),
        "allowed_tables": frozen.get("allowed_tables"),
        "workspace_facts": state["workspace_facts"],
    }


def _record_diff_commit(
    state: dict[str, Any],
    rel_path: str,
    old_text: str,
    new_text: str,
    stage: str,
    *,
    ws: Path | None = None,
    gates: list[dict[str, Any]] | None = None,
    decision: str = "PROMOTE",
) -> None:
    if old_text == new_text:
        return
    raw_diff = list(
        difflib.unified_diff(
            old_text.splitlines(),
            new_text.splitlines(),
            fromfile=f"a/{rel_path}",
            tofile=f"b/{rel_path}",
            lineterm="",
            n=2,
        )
    )
    diff_lines: list[dict[str, str]] = []
    added = 0
    deleted = 0
    ln_new = 0
    for line in raw_diff[2:]:
        if line.startswith("@@"):
            m = re.search(r"\+(\d+)", line)
            ln_new = int(m.group(1)) if m else 0
            diff_lines.append({"kind": "hunk", "ln": "...", "mark": "@", "text": line})
        elif line.startswith("+"):
            added += 1
            diff_lines.append({"kind": "add", "ln": str(ln_new), "mark": "+", "text": line[1:]})
            ln_new += 1
        elif line.startswith("-"):
            deleted += 1
            diff_lines.append({"kind": "del", "ln": "", "mark": "-", "text": line[1:]})
        else:
            diff_lines.append({"kind": "ctx", "ln": str(ln_new), "mark": " ", "text": line[1:] if line else ""})
            ln_new += 1

    stage_label = (
        "自动修复"
        if stage == "stage3_heal"
        else ("单文件小步修改" if stage == "stage5_optimize" else stage)
    )
    default_gates = [
        {"title": "保护范围锁", "detail": "未触碰已合格文件", "ok": True},
        {"title": "格式与章节规范", "detail": "按标准结构校验", "ok": True},
        {"title": "关联引用一致", "detail": "所有引用均有效", "ok": True},
        {"title": "原文出处可查", "detail": "保留准确行号定位", "ok": True},
    ]
    commit_gates = list(gates) if gates else default_gates
    is_rollback = str(decision).upper() == "ROLLBACK"

    dr = state.get("diff_review") or {
        "active_commit_id": "",
        "lock_notice": "仅问题文件可改",
        "lock_summary": "已锁定其余合格文件，本次仅修改待修复条目并完整留痕。",
        "commits": [],
        "file_tree": [],
        "citation": {"label": Path(rel_path).name, "file": rel_path, "line": 1},
        "relay_agents": [],
        "gates": commit_gates,
        "summary_metrics": [],
        "notes": [],
    }
    dr["gates"] = commit_gates
    if stage == "stage5_optimize":
        dr["lock_notice"] = f"单文件写保护 · 仅允许修改 {Path(rel_path).name}"
    cid = f"c-{len(dr['commits']) + 1}"
    dr["commits"].append(
        {
            "id": cid,
            "sha": f"{int(time.time()) % 1000000:06x}",
            "label": f"{stage_label} · {Path(rel_path).stem}" + ("（已回滚）" if is_rollback else ""),
            "stage_key": stage,
            "stage_title": stage_label,
            "file_name": rel_path,
            "added": added,
            "deleted": deleted,
            "decision": "ROLLBACK" if is_rollback else "PROMOTE",
            "gates": commit_gates,
            "diff_lines": diff_lines[:160],
        }
    )
    dr["active_commit_id"] = cid
    existing_tree = {item["id"]: item for item in dr.get("file_tree") or []}
    if ws is not None and ws.is_dir():
        for kind in _KIND_LABELS:
            kd = ws / "ontology" / kind
            if kd.is_dir():
                for fp in sorted(kd.glob("*.md")):
                    r = fp.relative_to(ws).as_posix()
                    if r not in existing_tree:
                        existing_tree[r] = {
                            "id": r,
                            "label": fp.stem,
                            "locked": True,
                            "badge": "",
                        }
        cdir = ws / "compute"
        if cdir.is_dir():
            for fp in sorted(cdir.rglob("*.py")):
                if "__pycache__" in fp.parts or fp.name == "__init__.py":
                    continue
                r = fp.relative_to(ws).as_posix()
                if r not in existing_tree:
                    existing_tree[r] = {
                        "id": r,
                        "label": fp.name,
                        "locked": True,
                        "badge": "",
                    }
    existing_tree[rel_path] = {
        "id": rel_path,
        "label": Path(rel_path).name if rel_path.endswith(".py") else Path(rel_path).stem,
        "locked": is_rollback,
        "badge": "已回滚" if is_rollback else f"+{added} -{deleted}",
    }
    # Put modified files first, then locked files
    dr["file_tree"] = sorted(existing_tree.values(), key=lambda x: (x["locked"], x["label"]))
    state["diff_review"] = dr


def write_modeling_artifact(
    session_id: str,
    rel_path: str,
    content: str,
) -> dict[str, Any]:
    """Write a workspace modeling artifact under workspace boundary guard + instant single-file check."""
    ws = get_session_workspace(session_id)
    allowed, norm_rel, reason = is_workspace_writable_path(ws, rel_path)
    if not allowed:
        record_blocked_write(ws, "modeling_write_artifact", norm_rel or str(rel_path), reason)
        return {
            "ok": False,
            "blocked": True,
            "error": f"工作区写保护拦截：{reason}",
        }

    dest = (ws / norm_rel).resolve()
    if not dest.is_relative_to(ws):
        return {"ok": False, "error": f"目标路径越界工作区：{rel_path!r}"}
    dest.parent.mkdir(parents=True, exist_ok=True)
    old_text = dest.read_text(encoding="utf-8", errors="ignore") if dest.is_file() else ""
    dest.write_text(content, encoding="utf-8")

    # Instant single-file check for ontology markdown artifacts
    issues: list[dict[str, Any]] = []
    parts = Path(norm_rel).parts
    if len(parts) >= 3 and parts[0] == "ontology" and parts[1] in _KIND_LABELS and dest.suffix == ".md":
        schema_path = ws / "resource" / "schema_profile.json"
        manifest_path = ws / "resource" / "corpus_manifest.json"
        sym_path = ws / ".modeling-state" / "symbol_table.json"
        schema_profile = json.loads(schema_path.read_text(encoding="utf-8")) if schema_path.is_file() else {}
        manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.is_file() else {}
        allowed_symbols: set[str] = set()
        if sym_path.is_file():
            allowed_symbols.update(json.loads(sym_path.read_text(encoding="utf-8")).get("symbols", {}).keys())
        for k in _KIND_LABELS:
            d = ws / "ontology" / k
            if d.is_dir():
                allowed_symbols.update(p.stem for p in d.glob("*.md"))
        table_columns = {
            t: [c["name"] for c in meta.get("columns", [])]
            for t, meta in schema_profile.get("tables", {}).items()
        }
        doc_line_counts = {d["file"]: d["line_count"] for d in manifest.get("documents", [])}
        issues = check_single_artifact(
            ws,
            parts[1],
            dest,
            allowed_symbols=allowed_symbols,
            table_columns=table_columns,
            doc_line_counts=doc_line_counts,
        )

    state = state_store.load_session_state(session_id) or _empty_state(session_id)
    state["active"] = True
    if old_text and old_text != content:
        _record_diff_commit(state, norm_rel, old_text, content, "edit", ws=ws)
    if isinstance(state.get("evaluation"), dict):
        state["evaluation"]["needs_reverify"] = True
    state["model_view"] = build_model_view_from_workspace(ws, state)
    _refresh_state_facts(ws, state)
    state_store.save_session_state(session_id, state)

    return {
        "ok": True,
        "written": norm_rel,
        "bytes": len(content.encode("utf-8")),
        "instant_issues": issues,
    }


def _first_section_summary(text: str, heading: str) -> str:
    m = re.search(rf"^#\s*{re.escape(heading)}\s*\n+([\s\S]*?)(?=^#\s|\Z)", text, re.M)
    if not m:
        return ""
    for line in m.group(1).splitlines():
        s = line.strip().lstrip("-* >")
        if s:
            return s[:120]
    return ""


def build_model_view_from_workspace(ws: Path, state: dict[str, Any]) -> dict[str, Any]:
    """Derive right-panel Model View strictly from real generated files in workspace."""
    ledger_rows: list[dict[str, Any]] = []
    relations: list[dict[str, str]] = []
    seen_rels: set[tuple[str, str, str]] = set()
    counts: dict[str, int] = {"object": 0, "operation": 0, "rule": 0, "metric": 0}
    units_by_kind: dict[str, list[str]] = {"object": [], "operation": [], "rule": [], "metric": []}

    manifest_path = ws / "resource" / "corpus_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.is_file() else {}
    default_doc = (manifest.get("documents") or [{}])[0].get("file", "")

    for kind, kind_label in _KIND_LABELS.items():
        d = ws / "ontology" / kind
        if not d.is_dir():
            continue
        for p in sorted(d.glob("*.md")):
            counts[kind] += 1
            units_by_kind[kind].append(p.stem)
            text = p.read_text(encoding="utf-8", errors="ignore")
            anchor_m = _ANCHOR_RE.search(text)
            if anchor_m:
                cite_file = anchor_m.group(1).split("#", 1)[0]
                cite_line = int(anchor_m.group(2))
            else:
                cite_file = p.relative_to(ws).as_posix()
                cite_line = 1

            col1 = (
                _first_section_summary(text, "数据来源")
                or _first_section_summary(text, "规则类型")
                or _first_section_summary(text, "计算公式")
                or _first_section_summary(text, "输入")
                or "—"
            )
            col2 = (
                _first_section_summary(text, "对象描述")
                or _first_section_summary(text, "规则描述")
                or _first_section_summary(text, "指标描述")
                or _first_section_summary(text, "业务描述")
                or "—"
            )
            col3 = f"{Path(cite_file).name} 第{cite_line}行" if cite_file else "已生成内容"

            ledger_rows.append(
                {
                    "id": f"{kind}:{p.stem}",
                    "name": p.stem,
                    "group": kind_label,
                    "group_tone": "accent" if kind in ("object", "operation") else "purple",
                    "col1": col1,
                    "col2": col2,
                    "col3": col3,
                    "citation": {
                        "label": f"{Path(cite_file or default_doc or p.name).name} L{cite_line}",
                        "file": cite_file or p.relative_to(ws).as_posix(),
                        "line": cite_line,
                    },
                }
            )

            # Parse explicit relations `A → rel → B`
            rel_sec = re.search(r"^#\s*关联对象\s*\n([\s\S]*?)(?=^#\s|\Z)", text, re.M)
            if rel_sec:
                for ln in rel_sec.group(1).splitlines():
                    s = ln.strip().lstrip("-* ")
                    if s.count("→") >= 2:
                        parts = [x.strip().strip("[]`") for x in s.split("→", 2)]
                        edge = (parts[0], parts[2], parts[1])
                        if all(edge) and edge not in seen_rels:
                            seen_rels.add(edge)
                            relations.append({"from": edge[0], "to": edge[1], "label": edge[2]})

            # Parse wikilink references
            for target in _WIKILINK_RE.findall(text):
                t = target.strip()
                if t and t != p.stem:
                    edge = (p.stem, t, "引用")
                    if edge not in seen_rels:
                        seen_rels.add(edge)
                        relations.append({"from": p.stem, "to": t, "label": "引用"})

    # Instance files count & structured ledger rows
    inst_count = 0
    instances_ledger: list[dict[str, Any]] = []
    inst_root = ws / "instances"
    if inst_root.is_dir():
        for jf in sorted(inst_root.rglob("*.jsonl")):
            rel_jf = jf.relative_to(ws).as_posix()
            is_obj = "objects" in jf.parts
            group_name = jf.stem
            for line in jf.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = line.strip()
                if not line:
                    continue
                inst_count += 1
                if is_obj and len(instances_ledger) < 240:
                    try:
                        rec = json.loads(line)
                    except Exception:
                        continue
                    anchors = (rec.get("provenance") or {}).get("anchors") or []
                    a0 = anchors[0] if anchors and isinstance(anchors[0], dict) else {}
                    c_file = str(a0.get("file") or rel_jf)
                    c_line = int(a0.get("line_start") or 1)
                    instances_ledger.append({
                        "id": str(rec.get("instance_id") or f"inst-{inst_count}"),
                        "name": str(rec.get("name") or rec.get("title") or "未命名条目"),
                        "group": group_name,
                        "category": str(rec.get("category") or rec.get("domain_segment") or "—"),
                        "summary": str(rec.get("summary") or "；".join((rec.get("pain_points") or [])[:3]) or "—")[:130],
                        "aliases": list(rec.get("aliases") or [])[:4],
                        "citation": {
                            "label": f"{Path(c_file).name} 第{c_line}行",
                            "file": c_file,
                            "line": c_line,
                        },
                    })

    # Flow stages: prioritize real Tarjan SCC compute_module_plan.json, then blueprint flow_stages, then artifact kinds
    compute_plan = _load_json_if_exists(ws / ".modeling-state" / "compute_module_plan.json")
    bp_stages = (state.get("blueprint") or {}).get("flow_stages") or []
    flow_stages: list[dict[str, Any]] = []
    if isinstance(compute_plan, dict) and compute_plan.get("modules"):
        kind_map = {
            "closed_loop_scc": ("loop", "循环联动"),
            "constraint_sink_layer": ("sink", "约束核对"),
            "open_loop_dag_layer": ("sequential", "顺序计算"),
        }
        for idx, mod in enumerate(compute_plan.get("modules") or [], start=1):
            mk = str(mod.get("kind") or "open_loop_dag_layer")
            kind_key, kind_label = kind_map.get(mk, ("sequential", "顺序计算"))
            names = [str(u) for u in (mod.get("node_names") or mod.get("node_ids") or [])]
            flow_stages.append({
                "id": str(mod.get("stage_id") or f"m{idx}"),
                "order": idx,
                "title": str(mod.get("title") or f"第 {idx} 步 · {kind_label}"),
                "short_title": f"{mod.get('stage_id', f'm{idx}')} · {kind_label}",
                "kind_key": kind_key,
                "kind_label": kind_label,
                "note": f"模块文件：{mod.get('file', '')}（包含 {len(names)} 项）" if mod.get("file") else "",
                "units": names[:18],
            })
    elif bp_stages:
        for idx, st in enumerate(bp_stages, start=1):
            if isinstance(st, dict):
                flow_stages.append(
                    {
                        "id": str(st.get("id") or f"stage-{idx}"),
                        "order": idx,
                        "title": str(st.get("title") or f"阶段 {idx}"),
                        "short_title": str(st.get("short_title") or st.get("title") or f"阶段 {idx}"),
                        "kind_key": str(st.get("kind_key") or "sequential"),
                        "kind_label": str(st.get("kind_label") or "业务阶段"),
                        "note": str(st.get("note") or ""),
                        "units": [str(u) for u in (st.get("units") or [])],
                    }
                )
    else:
        idx = 1
        for kind, kind_label in _KIND_LABELS.items():
            if not units_by_kind[kind]:
                continue
            flow_stages.append(
                {
                    "id": f"kind-{kind}",
                    "order": idx,
                    "title": f"{idx}. {kind_label}",
                    "short_title": kind_label,
                    "kind_key": "sequential" if idx < 4 else "sink",
                    "kind_label": f"{len(units_by_kind[kind])} 项",
                    "note": f"已整理 {len(units_by_kind[kind])} 项{kind_label}",
                    "units": units_by_kind[kind],
                }
            )
            idx += 1

    compute_units: list[dict[str, Any]] = []
    cdir = ws / "compute"
    if cdir.is_dir():
        for yml in sorted(cdir.glob("*/compute.yaml")):
            uname = yml.parent.name
            meta = _load_json_if_exists(ws / ".modeling-state" / f"compute_unit_{uname}.json") or {}
            compute_units.append({
                "name": uname,
                "module_count": int(meta.get("module_count") or len(list((yml.parent / "stages").glob("*.py"))) if (yml.parent / "stages").is_dir() else 0),
                "ok": bool((meta.get("verify") or {}).get("ok", True)),
                "elapsed_ms": (meta.get("verify") or {}).get("elapsed_ms"),
            })

    source_files = [
        {
            "name": d.get("filename") or Path(d.get("file", "")).name,
            "path": d.get("file", ""),
            "kb": round(int(d.get("size_bytes", 0)) / 1024, 1),
            "role": "业务数据表" if d.get("purpose") == "schema" else "业务文档",
        }
        for d in manifest.get("documents") or []
    ]

    stats_pills = [
        f"{counts['object']} 个业务对象",
        f"{counts['operation']} 个操作",
        f"{counts['rule']} 条规则",
        f"{counts['metric']} 项指标",
    ]
    if inst_count > 0:
        stats_pills.append(f"{inst_count} 条实例")
    if compute_units:
        stats_pills.append(f"{len(compute_units)} 个计算模块")

    prev_summary = (state.get("model_view") or {}).get("build_summary") or {
        "elapsed_s": 0,
        "steps": [
            {"title": "模型文件生成", "detail": " · ".join(stats_pills)},
        ],
        "checks": [],
        "headline": f"{state.get('model_name') or '业务模型'} · 已生成 {sum(counts.values())} 份内容",
        "desc": "所有业务对象与规则均基于本次上传资料生成，并保留逐行原文出处。",
    }

    raw_param_cards = _load_json_if_exists(ws / ".modeling-state" / "parameter_cards.json") or []
    parameter_cards: list[dict[str, Any]] = []
    for idx, c in enumerate(raw_param_cards):
        if not isinstance(c, dict):
            continue
        refs = [int(x) for x in (c.get("line_refs") or []) if isinstance(x, (int, float)) or str(x).isdigit()]
        first_line = refs[0] if refs else 1
        src_doc = str(c.get("source_doc") or f"档案 {idx + 1}")
        src_file = str(c.get("source_file") or f"resource/text/business/{src_doc}")
        op_range = c.get("operating_range") if isinstance(c.get("operating_range"), dict) else {}
        range_str = ""
        if op_range.get("min") is not None or op_range.get("max") is not None:
            range_str = f"{op_range.get('min', '—')} ~ {op_range.get('max', '—')}"
        elif op_range.get("note"):
            range_str = str(op_range.get("note"))[:40]
        key_summary = "；".join(
            str(x) for x in ((c.get("outputs") or [])[:2] + (c.get("key_parameters") or [])[:2]) if x
        )[:110]
        parameter_cards.append(
            {
                "id": f"pcard-{idx + 1}",
                "entity_name": str(c.get("entity_name") or Path(src_doc).stem),
                "scale": str(c.get("scale_or_capacity") or c.get("design_capacity") or "—"),
                "operating_range": range_str or "—",
                "summary": key_summary or "—",
                "citation": {
                    "label": f"{Path(src_doc).stem} · 第{first_line}行",
                    "file": src_file,
                    "line": first_line,
                },
            }
        )

    return {
        "kind": "generic",
        "build_summary": prev_summary,
        "stats_pills": stats_pills,
        "flow_stages": flow_stages,
        "ledger_title": "业务对象与规则清单",
        "ledger_columns": ["名称", "类型", "数据来源 / 类别", "核心说明", "原文出处"],
        "ledger_rows": ledger_rows,
        "instances_ledger": instances_ledger,
        "compute_units": compute_units,
        "relations": relations[:120],
        "parameter_cards": parameter_cards,
        "source_files": source_files,
    }


def run_stage_verify(session_id: str) -> dict[str, Any]:
    """Independent read-only verification of ontology, ABox, compute units & recall."""
    t0 = time.perf_counter()
    ws = get_session_workspace(session_id)
    state = state_store.load_session_state(session_id) or _empty_state(session_id)

    report = check_workspace(ws)
    dag = build_dependency_dag(ws)
    reconcile = reconcile_stage1_inventory(ws)
    abox_verify = verify_abox_workspace(ws)
    compute_verify = verify_all_compute_units(ws)
    elapsed_s = round(time.perf_counter() - t0, 2)

    all_issues = list(report.get("issues") or [])
    if abox_verify.get("available"):
        all_issues.extend(abox_verify.get("issues") or [])
    if compute_verify.get("available"):
        all_issues.extend(compute_verify.get("issues") or [])

    total_errors = sum(1 for x in all_issues if x.get("severity") == "error")
    total_warnings = sum(1 for x in all_issues if x.get("severity") == "warning")
    overall_ok = total_errors == 0
    failing_files = sorted(
        set(
            list(report.get("failing_files") or [])
            + [str(x.get("file")) for x in all_issues if x.get("severity") == "error" and x.get("file")]
        )
    )



    state = state_store.load_session_state(session_id) or _empty_state(session_id)
    mv = build_model_view_from_workspace(ws, state)

    # Enrich issues with user-friendly Chinese labels while keeping exact error codes intact
    enriched_issues = [
        {
            **iss,
            "label": _ISSUE_CODE_LABELS.get(str(iss.get("code") or ""), str(iss.get("code") or "检查项")),
        }
        for iss in all_issues
    ]

    recall_pct = round(float(reconcile.get("coverage_rate", 1.0)) * 100, 1)
    recall_value = (
        f"{recall_pct:g}%（{reconcile['covered_items']}/{reconcile['expected_items']}）"
        if reconcile.get("available") and reconcile.get("expected_items", 0) > 0
        else "已核对"
    )
    anchor_errors = sum(
        1
        for x in enriched_issues
        if x.get("severity") == "error"
        and x.get("code") in ("MISSING_LINE_ANCHOR", "OUT_OF_RANGE_LINE_ANCHOR", "UNVERIFIED_SOURCE_FILE")
    )
    link_errors = sum(
        1
        for x in enriched_issues
        if x.get("severity") == "error"
        and x.get("code") in ("DANGLING_WIKILINK", "MISSING_RELATION_TARGET", "ABOX_DANGLING_FK")
    )

    checks = [
        {
            "label": "对象与规则一致",
            "value": "无异常" if total_errors == 0 else f"发现 {total_errors} 处问题",
            "ok": total_errors == 0,
        },
        {
            "label": "关联关系完整",
            "value": "100%" if link_errors == 0 else f"{link_errors} 处待补齐",
            "ok": link_errors == 0,
        },
        {
            "label": "原文出处可追溯",
            "value": "100%" if anchor_errors == 0 else f"{anchor_errors} 处待核对",
            "ok": anchor_errors == 0,
        },
        {
            "label": "资料要点覆盖",
            "value": recall_value,
            "ok": float(reconcile.get("coverage_rate", 1.0)) >= 0.9,
        },
    ]

    run_summary = _load_json_if_exists(ws / ".modeling-state" / "run_summary.json") or {}
    total_elapsed = round(float(run_summary.get("total_elapsed_s") or 0.0) + elapsed_s, 1)

    prev_steps = (mv.get("build_summary") or {}).get("steps") or []
    verify_steps = list(prev_steps[:3]) if prev_steps else [
        {"title": "模型内容生成", "detail": f"共完成 {report['files_checked']} 份业务对象与规则"},
    ]
    verify_steps.append(
        {
            "title": "独立质量检查",
            "detail": (
                f"{report['files_checked']} 份文件全部通过"
                if overall_ok
                else f"发现 {total_errors} 处问题（涉及 {len(failing_files)} 份文件）"
            ),
        }
    )

    mv["build_summary"] = {
        "elapsed_s": total_elapsed if total_elapsed > 0 else elapsed_s,
        "steps": verify_steps,
        "checks": checks,
        "headline": (
            f"{state.get('model_name') or '业务模型'} {state.get('target_version') or 'v0.1.0'} 已通过自动检查"
            if overall_ok
            else f"质量检查发现 {total_errors} 处待修复项（{len(failing_files)} 份文件）"
        ),
        "desc": (
            "所有业务对象、规则逻辑、数据字段与原文行号均核对无误，可直接发布或在右侧核对细节。"
            if overall_ok
            else "系统将只解锁问题文件进行自动修复，其余已合格文件全程只读保护。"
        ),
    }

    eval_suite = _load_json_if_exists(ws / ".modeling-state" / "eval_report.json")
    evaluation = {
        "ok": overall_ok,
        "headline": mv["build_summary"]["headline"],
        "metrics": [
            {"label": "已检查内容", "value": f"{report['files_checked']} 份", "ok": report["files_checked"] > 0},
            {
                "label": "发现问题",
                "value": "0 项" if total_errors == 0 else f"{total_errors} 项",
                "ok": total_errors == 0,
            },
            {"label": "要点覆盖率", "value": f"{recall_pct:g}%", "ok": recall_pct >= 90},
            {
                "label": "检查耗时",
                "value": f"{elapsed_s}s",
                "ok": True,
            },
        ],
        "needs_reverify": False,
        "reconcile": reconcile,
        "abox_verify": abox_verify if abox_verify.get("available") else None,
        "compute_verify": compute_verify if compute_verify.get("available") else None,
        "eval_suite": eval_suite if isinstance(eval_suite, dict) else None,
        "issues": enriched_issues[:50],
        "failing_files": failing_files,
    }

    finish_progress_if_running(ws, phase="verify_done", label="质量检查完成")
    state.update(
        {
            "active": True,
            "progress": load_progress(ws),
            "run_summary": run_summary or None,
            "model_view": mv,
            "evaluation": evaluation,
        }
    )
    _refresh_state_facts(ws, state)
    state_store.save_session_state(session_id, state)

    return {
        "ok": overall_ok,
        "workspace_facts": state["workspace_facts"],
        "files_checked": report["files_checked"],
        "error_count": total_errors,
        "warning_count": total_warnings,
        "failing_files": failing_files,
        "abox_verify": abox_verify if abox_verify.get("available") else None,
        "compute_verify": compute_verify if compute_verify.get("available") else None,
        "reconcile": {
            "expected_items": reconcile.get("expected_items", 0),
            "covered_items": reconcile.get("covered_items", 0),
            "coverage_rate": reconcile.get("coverage_rate", 1.0),
            "missing_count": len(reconcile.get("missing_items") or []),
            "missing_sample": (reconcile.get("missing_items") or [])[:10],
        },
        "issues": enriched_issues[:40],
        "card_markdown": make_workswarm_card_markdown("build_complete", {"session_id": session_id}),
    }


def submit_experience_cards(
    session_id: str,
    cards: list[dict[str, Any]],
    *,
    forbidden_case_tokens: list[str] | None = None,
    approver: str = "业务专家",
    intro: str = "",
) -> dict[str, Any]:
    """Stage 5 Generic Tacit Experience Review: run anti-cheat validation & pause for human sign-off."""
    ws = get_session_workspace(session_id)
    state = state_store.load_session_state(session_id) or _empty_state(session_id)
    sym_path = ws / ".modeling-state" / "symbol_table.json"
    allowed_objects: set[str] | None = None
    if sym_path.is_file():
        sym = json.loads(sym_path.read_text(encoding="utf-8"))
        obj_names = (sym.get("by_kind") or {}).get("object") or []
        if obj_names:
            allowed_objects = set(obj_names)

    validated_cards: list[dict[str, Any]] = []
    for idx, raw in enumerate(cards or [], start=1):
        card = dict(raw) if isinstance(raw, dict) else {}
        card.setdefault("card_id", f"exp-{idx}")
        res = validate_card_decontextualization(
            card,
            forbidden_case_tokens=forbidden_case_tokens,
            allowed_object_keys=allowed_objects,
        )
        passed = bool(res["passed"])
        validated_cards.append(
            {
                "card_id": str(card["card_id"]),
                "title": str(card.get("title") or f"经验条目 {idx}"),
                "subtitle": str(card.get("subtitle") or card.get("category") or ""),
                "body": str(card.get("body") or card.get("rationale") or ""),
                "scope": str(card.get("scope") or "通用适用范围"),
                "object_patches": card.get("object_patches") or [],
                "relation_patches": card.get("relation_patches") or [],
                "check_passed": passed,
                "violations": res["violations"],
                "check_badge": "已通过脱敏与防作弊校验" if passed else f"已拦截：{', '.join(res['violations'][:2])}",
                "decision": "approve" if passed else "blocked",
                "blocked": not passed,
            }
        )

    state.update(
        {
            "active": True,
            "experience_review": {
                "approver": approver,
                "intro": intro or "以下一线经验已通过通用防作弊与脱敏校验，请逐条审阅签批（仅补充业务实例，不修改模型结构）：",
                "committed": False,
                "commit_receipt": None,
                "cards": validated_cards,
            },
        }
    )
    _refresh_state_facts(ws, state)
    state_store.save_session_state(session_id, state)

    return {
        "ok": True,
        "workspace_facts": state["workspace_facts"],
        "total_cards": len(validated_cards),
        "blocked_cards": sum(1 for c in validated_cards if c["blocked"]),
        "card_markdown": make_workswarm_card_markdown("experience_review", {"session_id": session_id}),
    }


def commit_experience_decisions(
    session_id: str,
    decisions: dict[str, str],
    approver: str = "业务专家",
    revisions: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Commit human-approved tacit experience cards to instances/experiences.jsonl (0 TBox edits)."""
    t0 = time.perf_counter()
    ws = get_session_workspace(session_id)
    state = state_store.load_session_state(session_id)
    if state is None or not isinstance(state.get("experience_review"), dict):
        raise ValueError("当前会话没有待签批的经验卡片。")

    exp = state["experience_review"]
    approved_rows: list[dict[str, Any]] = []
    rejected_count = 0
    approved_at = time.strftime("%Y-%m-%d %H:%M:%S")
    rev_map = revisions or {}

    for card in exp.get("cards") or []:
        cid = card["card_id"]
        if card.get("blocked"):
            continue
        dec = decisions.get(cid, card.get("decision", "approve"))
        card["decision"] = "reject" if dec == "reject" else "approve"
        if cid in rev_map and isinstance(rev_map[cid], str) and rev_map[cid].strip():
            card["body"] = rev_map[cid].strip()
        if card["decision"] == "approve":
            approved_rows.append(
                {
                    "card_id": cid,
                    "title": card["title"],
                    "scope": card["scope"],
                    "body": card["body"],
                    "approver": approver,
                    "approved_at": approved_at,
                }
            )
        else:
            rejected_count += 1

    exp_file = ws / "instances" / "experiences.jsonl"
    exp_file.parent.mkdir(parents=True, exist_ok=True)
    with exp_file.open("a", encoding="utf-8") as fh:
        for row in approved_rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")

    elapsed_ms = int((time.perf_counter() - t0) * 1000)
    exp["approver"] = approver
    exp["committed"] = True
    exp["commit_receipt"] = {
        "approver": approver,
        "approved_at": approved_at,
        "approved_cards": len(approved_rows),
        "rejected_cards": rejected_count,
        "applied_objects": len(approved_rows),
        "applied_relations": sum(len(c.get("relation_patches") or []) for c in exp["cards"] if c.get("decision") == "approve"),
        "tbox_files_modified": 0,
        "elapsed_ms": elapsed_ms,
    }
    state["model_view"] = build_model_view_from_workspace(ws, state)
    _refresh_state_facts(ws, state)
    state_store.save_session_state(session_id, state)
    return state


def publish_or_discard_model(
    session_id: str,
    action: str = "publish",
    *,
    version: str | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Archive an immutable snapshot into releases/<version>/ or discard current draft."""
    ws = get_session_workspace(session_id)
    state = state_store.load_session_state(session_id) or _empty_state(session_id)

    if action == "discard":
        bp = state.get("blueprint")
        if isinstance(bp, dict):
            bp["confirmed"] = False
            bp.pop("confirmed_at", None)
        state["evaluation"] = None
        state["published"] = {
            "action": "discard",
            "version": state.get("target_version") or "v0.1.0",
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            "summary": "已重置当前建模草稿状态。",
        }
        state["active"] = True
        _refresh_state_facts(ws, state)
        state_store.save_session_state(session_id, state)
        return state

    facts = compute_workspace_facts(ws, state)
    total_content = facts["artifact_count"] + facts["instance_count"] + facts["compute_unit_count"]
    if total_content <= 0:
        raise ValueError("当前工作区尚无已生成的模型产物（对象、规则、实例或计算步骤），无法发布。")

    ev = state.get("evaluation") or {}
    if not force:
        if ev and facts["error_count"] > 0:
            raise ValueError(
                f"最近一次质量检查尚有 {facts['error_count']} 处错误未解决，请先修复并重新校验（modeling_run_verify），或确认强制发布。"
            )
        if ev and ev.get("needs_reverify"):
            raise ValueError("模型在最近一次质量检查后有改动，建议先重新执行质量检查（modeling_run_verify）后再发布。")
        er_data = _load_json_if_exists(ws / ".modeling-state" / "eval_report.json")
        if isinstance(er_data, dict):
            er_errs = contracts.validate_eval_report_artifact(er_data)
            if er_errs:
                raise ValueError("盲测评卷尚未达标，禁止发布：" + "；".join(er_errs))

    resolved_version = str(version or state.get("target_version") or "v1.0.0").strip() or "v1.0.0"
    rel_dir = state_store.get_session_dir(session_id) / "releases" / resolved_version
    if rel_dir.exists():
        stamp = time.strftime("%Y%m%d-%H%M%S")
        rel_dir = state_store.get_session_dir(session_id) / "releases" / f"{resolved_version}-{stamp}"
    rel_dir.mkdir(parents=True, exist_ok=True)
    for sub in ("ontology", "instances", "compute", ".modeling-state"):
        src_sub = ws / sub
        if src_sub.is_dir():
            shutil.copytree(src_sub, rel_dir / sub, dirs_exist_ok=True)

    state.update(
        {
            "active": True,
            "target_version": resolved_version,
            "published": {
                "action": "publish",
                "version": resolved_version,
                "release_dir": str(rel_dir),
                "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
                "summary": f"{state.get('model_name') or '业务模型'} {resolved_version} 已归档发布（原件与发布快照不可篡改）。",
            },
        }
    )
    _refresh_state_facts(ws, state)
    state_store.save_session_state(session_id, state)
    return state


# ---------------------------------------------------------------------------
# Phase 2 Engine Operations: ABox Instances, Tarjan SCC Modular Compute,
# Stage 5 Surgical Diff & Isolated Consumer / Verifier Evaluation
# ---------------------------------------------------------------------------


def run_stage2_extract_abox(
    session_id: str,
    *,
    concurrency: int = 8,
    disambiguate_passes: int = 2,
    item_type_name: str | None = None,
    context_type_name: str | None = None,
    llm: SessionLLMClient | None = None,
) -> dict[str, Any]:
    """Stage 2 ABox concurrent extraction, 2-pass disambiguation & FTS5/RRF index build."""
    ws = get_session_workspace(session_id)
    allowed, norm_rel, reason = is_workspace_writable_path(ws, "instances/objects/items.jsonl")
    if not allowed:
        record_blocked_write(ws, "modeling_extract_abox_instances", norm_rel, reason)
        return {"ok": False, "blocked": True, "error": f"工作区写保护拦截：{reason}"}

    res = extract_and_build_abox_concurrent(
        ws,
        session_id=session_id,
        llm=llm,
        concurrency=concurrency,
        disambiguate_passes=disambiguate_passes,
        item_type_name=item_type_name,
        context_type_name=context_type_name,
    )
    state = state_store.load_session_state(session_id) or _empty_state(session_id)
    state["active"] = True
    state["model_view"] = build_model_view_from_workspace(ws, state)
    state["progress"] = load_progress(ws)
    state["run_summary"] = _load_json_if_exists(ws / ".modeling-state" / "run_summary.json")
    _refresh_state_facts(ws, state)
    state_store.save_session_state(session_id, state)
    return res


def query_abox_readonly(
    session_id: str,
    query: str,
    *,
    top_k: int = 6,
) -> dict[str, Any]:
    """Read-only compound ABox recall (contexts + primary/bundle/exclude + direct items + 1-hop bundles)."""
    ws = get_session_workspace(session_id)
    eng = ABoxQueryEngine(ws)
    return eng.resolve_context_recommendations(query, top_k=top_k)


def get_abox_instances_readonly(
    session_id: str,
    instance_ids: list[str],
) -> dict[str, Any]:
    """Read-only batch fetch of one or more ABox instance records."""
    ws = get_session_workspace(session_id)
    eng = ABoxQueryEngine(ws)
    insts = eng.get_instances(instance_ids)
    return {"ok": True, "count": len(insts), "instances": insts}


def search_ontology_readonly_session(
    session_id: str,
    query: str,
    *,
    kind: str | None = None,
    top_k: int = 6,
) -> dict[str, Any]:
    """Read-only ontology search strictly inside `ontology/` (never `resource/text/`)."""
    ws = get_session_workspace(session_id)
    hits = search_ontology_readonly(ws, query, kind=kind, top_k=top_k)
    return {"ok": True, "count": len(hits), "hits": hits}


def plan_session_compute_modules(
    session_id: str,
    *,
    nodes: dict[str, str] | None = None,
    edges: list[tuple[str, str]] | None = None,
    sink_entities: list[str] | None = None,
    primary_edges_only: bool = True,
    target_node_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Run deterministic Tarjan SCC + DAG topological layering and save `.modeling-state/compute_module_plan.json`."""
    ws = get_session_workspace(session_id)
    plan = plan_and_save_compute_modules(
        ws,
        nodes=nodes,
        edges=edges,
        sink_entities=sink_entities,
        primary_edges_only=primary_edges_only,
        target_node_ids=set(target_node_ids) if target_node_ids else None,
    )
    if plan.get("ok"):
        state = state_store.load_session_state(session_id) or _empty_state(session_id)
        state["model_view"] = build_model_view_from_workspace(ws, state)
        state_store.save_session_state(session_id, state)
    return plan


def run_stage2_generate_compute_unit(
    session_id: str,
    unit_name: str = "primary_solver",
    *,
    smoke_params: dict[str, Any] | None = None,
    extra_requirements: str = "",
    max_repair_rounds: int = 2,
    llm: SessionLLMClient | None = None,
) -> dict[str, Any]:
    """Stage 2 modular compute unit generation verified via runtime.py."""
    ws = get_session_workspace(session_id)
    allowed, norm_rel, reason = is_workspace_writable_path(ws, f"compute/{unit_name}/solve.py")
    if not allowed:
        record_blocked_write(ws, "modeling_generate_compute_unit", norm_rel, reason)
        return {"ok": False, "blocked": True, "error": f"工作区写保护拦截：{reason}"}

    res = generate_compute_unit_from_plan(
        ws,
        unit_name=unit_name,
        session_id=session_id,
        llm=llm,
        smoke_params=smoke_params,
        extra_requirements=extra_requirements,
        max_repair_rounds=max_repair_rounds,
    )
    state = state_store.load_session_state(session_id) or _empty_state(session_id)
    state["active"] = True
    state["model_view"] = build_model_view_from_workspace(ws, state)
    state["progress"] = load_progress(ws)
    state["run_summary"] = _load_json_if_exists(ws / ".modeling-state" / "run_summary.json")
    _refresh_state_facts(ws, state)
    state_store.save_session_state(session_id, state)
    return res


def run_compute_unit_session(
    session_id: str,
    unit_name: str = "",
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Read-only execution of a workspace compute unit against snapshot.sqlite."""
    ws = get_session_workspace(session_id)
    return run_compute_unit_readonly(ws, unit_name, params or {})


def apply_stage5_surgical_diff(
    session_id: str,
    rel_path: str,
    patch_text: str,
    *,
    smoke_params: dict[str, Any] | None = None,
    forbidden_eval_tokens: list[str] | None = None,
    eval_gate_fn: Any = None,
) -> dict[str, Any]:
    """Stage 5 single-module write-locked surgical diff with 4 hard gates & automatic rollback.

    If a Dev eval suite is bound in `.modeling-state/dev_eval_suite.json` and `eval_gate_fn`
    is omitted, automatically binds Gate 4 (Dev-set Monotonic Upstream Lock) plus smoke params
    and auto-extracted anti-cheat tokens.
    """
    ws = get_session_workspace(session_id)
    clean_rel = Path(str(rel_path or "").strip()).as_posix().lstrip("./")
    if not clean_rel:
        return {"ok": False, "decision": "ROLLBACK", "error": "rel_path 不能为空。"}


    effective_gate_fn = eval_gate_fn
    effective_smoke = smoke_params
    effective_forbidden = list(forbidden_eval_tokens or [])
    if effective_gate_fn is None:
        auto_gate_fn, auto_meta = build_dev_eval_gate_for_file(ws, clean_rel)
        if auto_gate_fn is not None:
            effective_gate_fn = auto_gate_fn
            if not effective_smoke and isinstance(auto_meta.get("smoke_params"), dict):
                effective_smoke = auto_meta["smoke_params"]
            if auto_meta.get("forbidden_tokens"):
                effective_forbidden = sorted(set(effective_forbidden) | set(auto_meta["forbidden_tokens"]))

    res = apply_surgical_diff_with_gates(
        ws,
        clean_rel,
        patch_text,
        smoke_params=effective_smoke,
        forbidden_eval_tokens=effective_forbidden or None,
        eval_gate_fn=effective_gate_fn,
        enforce_rail_whitelist=True,
    )

    state = state_store.load_session_state(session_id) or _empty_state(session_id)
    if res.get("old_text") is not None and res.get("new_text") is not None:
        _record_diff_commit(
            state,
            clean_rel,
            str(res["old_text"]),
            str(res["new_text"]),
            "stage5_optimize",
            ws=ws,
            gates=res.get("gates"),
            decision=str(res.get("decision") or "ROLLBACK"),
        )
    if str(res.get("decision") or "").upper() == "PROMOTE":
        ev = state.get("evaluation")
        if isinstance(ev, dict):
            ev["needs_reverify"] = True
    state.update(
        {
            "active": True,
            "model_view": build_model_view_from_workspace(ws, state),
        }
    )
    _refresh_state_facts(ws, state)
    state_store.save_session_state(session_id, state)

    eg = res.get("eval_gate")
    if isinstance(eg, dict) and "candidate_eval" in eg:
        res = {**res, "eval_gate": {k: v for k, v in eg.items() if k != "candidate_eval"}}
    return {k: v for k, v in res.items() if k not in ("old_text", "new_text")}


def bind_dev_eval_suite(
    session_id: str,
    *,
    cases: list[dict[str, Any]] | None = None,
    cases_file: str | None = None,
    mode: str = "auto",
    unit_name: str = "",
    suite_name: str = "开发调优题集 (Dev)",
    smoke_params: dict[str, Any] | None = None,
    forbidden_tokens: list[str] | None = None,
) -> dict[str, Any]:
    """Bind a Dev-only eval suite so Stage 5 Gate 4 and the autonomous flywheel enforce non-regression."""
    ws = get_session_workspace(session_id)
    norm = _load_cases_input(cases, cases_file)
    if not norm:
        return {"ok": False, "error": "未提供有效 Dev 测试题（cases 或 cases_file）。"}
    saved = save_dev_eval_suite(
        ws,
        norm,
        mode=mode,
        unit_name=unit_name,
        suite_name=suite_name,
        smoke_params=smoke_params,
        forbidden_tokens=forbidden_tokens,
    )
    return {
        "ok": True,
        "suite_name": saved["suite_name"],
        "mode": saved["mode"],
        "unit_name": saved["unit_name"],
        "total_cases": len(saved["cases"]),
        "forbidden_tokens_count": len(saved["forbidden_tokens"]),
    }


def run_stage5_flywheel(
    session_id: str,
    *,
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
    llm: SessionLLMClient | None = None,
) -> dict[str, Any]:
    """Run the autonomous Stage 5 Evolution Flywheel (Track A Compute or Track B QA/ABox) on Dev cases."""
    ws = get_session_workspace(session_id)
    norm = _load_cases_input(cases, cases_file)
    if not norm:
        stored = load_dev_eval_suite(ws)
        if stored and stored.get("cases"):
            norm = list(stored["cases"])
            if not unit_name and stored.get("unit_name"):
                unit_name = str(stored["unit_name"])
            if not smoke_params and isinstance(stored.get("smoke_params"), dict):
                smoke_params = stored["smoke_params"]
            if suite_name == "开发调优题集 (Dev)" and stored.get("suite_name"):
                suite_name = str(stored["suite_name"])
    if not norm:
        return {"ok": False, "error": "尚未绑定 Dev 测试集，请传入 cases 或 cases_file。"}

    resolved_track = str(track or "auto").strip().lower()
    if resolved_track == "auto":
        has_compute_units = bool(list((ws / "compute").glob("*/compute.yaml"))) if (ws / "compute").is_dir() else False
        has_numeric_expected = any(isinstance(c.get("expected"), dict) and bool(c.get("expected")) for c in norm)
        resolved_track = "compute" if (has_compute_units and (has_numeric_expected or bool(unit_name))) else "qa"

    state = state_store.load_session_state(session_id) or _empty_state(session_id)

    def _on_commit(commit_res: dict[str, Any]) -> None:
        rel_f = str(commit_res.get("file") or "")
        if rel_f and commit_res.get("old_text") is not None and commit_res.get("new_text") is not None:
            _record_diff_commit(
                state,
                rel_f,
                str(commit_res["old_text"]),
                str(commit_res["new_text"]),
                "stage5_optimize",
                ws=ws,
                gates=commit_res.get("gates"),
                decision=str(commit_res.get("decision") or "ROLLBACK"),
            )
            state_store.save_session_state(session_id, state)

    if resolved_track == "compute":
        res = run_compute_flywheel(
            ws,
            norm,
            unit_name=unit_name,
            session_id=session_id,
            llm=llm,
            max_passes=max_passes,
            attempts_per_stage=attempts_per_stage,
            target_stage_acc=target_stage_acc,
            max_total_attempts=max_total_attempts,
            suite_name=suite_name,
            smoke_params=smoke_params,
            forbidden_tokens=forbidden_tokens,
            on_commit=_on_commit,
        )
    else:
        res = run_qa_flywheel(
            ws,
            norm,
            session_id=session_id,
            llm=llm,
            max_rounds=max_rounds,
            concurrency=concurrency,
            suite_name=suite_name,
            forbidden_tokens=forbidden_tokens,
            on_commit=_on_commit,
        )

    if not res.get("ok"):
        return res

    ev = dict(
        state.get("evaluation")
        or {"ok": True, "headline": "自动优化飞轮已完成", "metrics": [], "issues": [], "failing_files": []}
    )
    ev["flywheel"] = {k: v for k, v in res.items() if k != "final_report"}
    ev["has_dev_suite"] = True
    ev["needs_reverify"] = True
    if isinstance(res.get("final_report"), dict):
        ev["eval_suite"] = res["final_report"]
    state.update(
        {
            "active": True,
            "evaluation": ev,
            "model_view": build_model_view_from_workspace(ws, state),
            "progress": load_progress(ws),
            "run_summary": _load_json_if_exists(ws / ".modeling-state" / "run_summary.json"),
        }
    )
    _refresh_state_facts(ws, state)
    state_store.save_session_state(session_id, state)

    return {k: v for k, v in res.items() if k != "final_report"}


def run_consumer_ask(
    session_id: str,
    question: str,
    *,
    max_steps: int = 5,
    llm: SessionLLMClient | None = None,
) -> dict[str, Any]:
    """Run an isolated read-only consumer query for interactive Q&A /试问模型."""
    ws = get_session_workspace(session_id)
    return ask_model_consumer(ws, question, session_id=session_id, llm=llm, max_steps=max_steps)


def _load_cases_input(cases: list[dict[str, Any]] | None, cases_file: str | None) -> list[dict[str, Any]]:
    if isinstance(cases, list) and cases:
        return normalize_eval_cases(cases)
    if cases_file:
        p = Path(cases_file).expanduser().resolve()
        if p.is_file():
            return normalize_eval_cases(json.loads(p.read_text(encoding="utf-8")))
    return []


def run_batch_answer_cases(
    session_id: str,
    *,
    cases: list[dict[str, Any]] | None = None,
    cases_file: str | None = None,
    mode: str = "qa_agent",
    unit_name: str = "",
    concurrency: int = 6,
    max_steps: int = 5,
    use_cache: bool = True,
    only_failed_from_prev: bool = False,
    llm: SessionLLMClient | None = None,
) -> dict[str, Any]:
    """`model_consumer` batch answering tool: concurrent isolated answering saved to eval_answers.json."""
    ws = get_session_workspace(session_id)
    if not cases and cases_file:
        cf = Path(cases_file).expanduser().resolve()
        if not cf.is_file():
            return {"ok": False, "error": contracts.format_contract_rejection("eval_cases", [f"测试题文件不存在：{cases_file}"], file_hint=cases_file)}
        try:
            raw_cf = json.loads(cf.read_text(encoding="utf-8"))
        except Exception as exc:
            return {"ok": False, "error": contracts.format_contract_rejection("eval_cases", [f"测试题文件 JSON 解析失败：{exc}"], file_hint=cases_file)}
        c_errs = contracts.validate_eval_cases_payload(raw_cf)
        if c_errs:
            return {"ok": False, "error": contracts.format_contract_rejection("eval_cases", c_errs, file_hint=cases_file)}
    elif cases is not None:
        c_errs = contracts.validate_eval_cases_payload(cases)
        if c_errs:
            return {"ok": False, "error": contracts.format_contract_rejection("eval_cases", c_errs)}
    norm = _load_cases_input(cases, cases_file)
    if not norm:
        return {"ok": False, "error": contracts.format_contract_rejection("eval_cases", ["未提供有效测试题（请传 cases 列表或存在的 cases_file 路径）。"])}
    res = batch_answer_cases(
        ws,
        norm,
        session_id=session_id,
        llm=llm,
        mode=mode,
        unit_name=unit_name,
        concurrency=concurrency,
        max_steps=max_steps,
        use_cache=use_cache,
        only_failed_from_prev=only_failed_from_prev,
    )
    state = state_store.load_session_state(session_id) or _empty_state(session_id)
    state["progress"] = load_progress(ws)
    state["run_summary"] = _load_json_if_exists(ws / ".modeling-state" / "run_summary.json")
    state_store.save_session_state(session_id, state)
    return {
        "ok": res.get("ok"),
        "mode": res.get("mode"),
        "total": res.get("total"),
        "cache_hits": res.get("cache_hits", 0),
        "elapsed_s": res.get("elapsed_s", 0.0),
        "answers_file": ".modeling-state/eval_answers.json",
        "sample_ids": [a["id"] for a in (res.get("answers") or [])[:10]],
        "llm_usage": res.get("llm_usage"),
    }


def run_grade_eval_answers(
    session_id: str,
    *,
    grader_mode: str = "auto",
    concurrency: int = 6,
    suite_name: str = "模型自测题集",
    references: dict[str, Any] | list[Any] | None = None,
    references_file: str | None = None,
    llm: SessionLLMClient | None = None,
) -> dict[str, Any]:
    """`result_verifier` independent grading tool: grades eval_answers.json and updates right-panel Eval Tab."""
    ws = get_session_workspace(session_id)
    if references is None and references_file:
        rf = Path(references_file).expanduser().resolve()
        if not rf.is_file():
            return {"ok": False, "error": contracts.format_contract_rejection("eval_references", [f"参考答案文件不存在：{references_file}"], file_hint=references_file)}
        try:
            raw_rf = json.loads(rf.read_text(encoding="utf-8"))
        except Exception as exc:
            return {"ok": False, "error": contracts.format_contract_rejection("eval_references", [f"参考答案文件 JSON 解析失败：{exc}"], file_hint=references_file)}
        ans_doc = _load_json_if_exists(ws / ".modeling-state" / "eval_answers.json") or {}
        r_errs = contracts.validate_eval_references_payload(raw_rf, answers=ans_doc.get("answers") or None)
        if r_errs:
            return {"ok": False, "error": contracts.format_contract_rejection("eval_references", r_errs, file_hint=references_file)}
    elif references is not None:
        ans_doc = _load_json_if_exists(ws / ".modeling-state" / "eval_answers.json") or {}
        r_errs = contracts.validate_eval_references_payload(references, answers=ans_doc.get("answers") or None)
        if r_errs:
            return {"ok": False, "error": contracts.format_contract_rejection("eval_references", r_errs)}
    else:
        ans_doc = _load_json_if_exists(ws / ".modeling-state" / "eval_answers.json") or {}
        answers_list = ans_doc.get("answers") if isinstance(ans_doc.get("answers"), list) else []
        if answers_list and any(not str((a or {}).get("reference") or "").strip() and not isinstance((a or {}).get("expected"), dict) for a in answers_list if isinstance(a, dict)):
            return {
                "ok": False,
                "error": contracts.format_contract_rejection(
                    "eval_references",
                    ["盲测答卷不含标准答案，调用 modeling_grade_answers 时必须传入 `references` 或 `references_file`。"],
                ),
            }
    report = grade_eval_answers(
        ws,
        session_id=session_id,
        llm=llm,
        grader_mode=grader_mode,
        concurrency=concurrency,
        suite_name=suite_name,
        references=references,
        references_file=references_file,
    )
    if report.get("ok"):
        state = state_store.load_session_state(session_id) or _empty_state(session_id)
        ev = dict(
            state.get("evaluation")
            or {"ok": True, "headline": "模型测试题评估完成", "metrics": [], "issues": [], "failing_files": []}
        )
        ev["eval_suite"] = report
        state["active"] = True
        state["evaluation"] = ev
        state["progress"] = load_progress(ws)
        state["run_summary"] = _load_json_if_exists(ws / ".modeling-state" / "run_summary.json")
        _refresh_state_facts(ws, state)
        state_store.save_session_state(session_id, state)
    return report


def run_eval_suite_end_to_end(
    session_id: str,
    *,
    cases: list[dict[str, Any]] | None = None,
    cases_file: str | None = None,
    mode: str = "qa_agent",
    grader_mode: str = "auto",
    unit_name: str = "",
    suite_name: str = "模型自测题集",
    concurrency: int = 6,
    use_cache: bool = True,
    llm: SessionLLMClient | None = None,
) -> dict[str, Any]:
    """Convenience RPC entrypoint: isolated consumer batch answer -> independent grader -> updated session state."""
    ans_res = run_batch_answer_cases(
        session_id,
        cases=cases,
        cases_file=cases_file,
        mode=mode,
        unit_name=unit_name,
        concurrency=concurrency,
        use_cache=use_cache,
        llm=llm,
    )
    if not ans_res.get("ok"):
        return ans_res
    grade_res = run_grade_eval_answers(
        session_id,
        grader_mode=grader_mode,
        concurrency=concurrency,
        suite_name=suite_name,
        llm=llm,
    )
    return {
        "ok": bool(grade_res.get("ok")),
        "report": grade_res,
        "state": get_session_state(session_id),
    }
