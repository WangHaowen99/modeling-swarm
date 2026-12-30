"""Concurrent LLM operations aligned with modeling-v2-poc for Modeling Studio.

Provides four domain-agnostic, Rail-guarded concurrent operations:
  1. `route_corpus_stage05`: 4-class conservative corpus routing + concurrent Parameter Card distillation.
  2. `map_extract_chunks_concurrent`: 12-way parallel lossless Stage 1 Map extraction with line anchors.
  3. `batch_generate_artifacts_concurrent`: 12-way parallel Stage 2 artifact build with deterministic
     7-column physical table rendering, symbol-table link sanitization, line-anchor clamping, and
     instant single-file verification + repair.
  4. `batch_heal_artifacts_concurrent`: 12-way parallel Stage 3 bounded self-heal strictly inside the
     Rail write whitelist, plus `reconcile_stage1_inventory` recall reconciliation.

All operations stream atomic progress updates into `.modeling-state/progress.json`.
"""

from __future__ import annotations

import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable

from jiuwenswarm.extensions.modeling_studio.backend.core.corpus_classifier import (
    analyze_corpus_stage0,
)
from jiuwenswarm.extensions.modeling_studio.backend.core.metamodel import (
    check_single_artifact,
    resolve_table_data_source,
    sanitize_artifact_name,
)
from jiuwenswarm.extensions.modeling_studio.backend.core.workspace_guard import (
    is_workspace_writable_path,
    record_blocked_write,
)
from jiuwenswarm.extensions.modeling_studio.backend.core.session_llm import (
    SessionLLMClient,
    extract_json_payload,
    merge_run_summary,
)

_ALLOWED_ROLES = {
    "global_backbone",
    "entity_dossier_cluster",
    "inline_catalog",
    "noise_or_reference",
}

_ROLE_ADJUDICATION_SYSTEM = """你是通用资料分层路由器（不依赖任何行业硬编码）。
你将看到当前上传资料目录中每份文档的客观结构信号（跨文件目录相似度、文件内重复小节数、数据表字段命中数、实体覆盖度、公式密度与首段预览）。

请将每份文档归入以下 4 个通用类别之一：
1. `global_backbone`（核心全文资料）：包含核心业务规则、准入条件、流程、公式、数据口径，或篇幅较短（<16KB）值得 100% 全文精读的业务说明/产品手册；
2. `entity_dossier_cluster`（同构超长单点档案）：仅限多份结构高度相似且每份篇幅很长（>=16KB）、且仅聚焦单一对象/装置/主体的长篇规程 → 后续压缩为单主体《要点参数卡》；
3. `inline_catalog`（批量清单手册）：单份文档内包含 2 个及以上并列的一级/二级产品/方案/条目（如 `top_level_heading_count >= 3` 或含重复小节模板）→ 后续全量抽取业务实例入库且参与正文抽取；
4. `noise_or_reference`（辅助目录/低信息页）：仅含纯目录索引、封面或无关行政附页。

【严格保守原则】：
- 凡单文件内包含多个并列产品/主体标题的文档，绝不可归为单主体 `entity_dossier_cluster`（必须归为 `inline_catalog` 或 `global_backbone`）；
- 篇幅较短（<16KB）的文档直接归 `global_backbone` 完整精读，不要为省极少量 Token 压缩丢规则；
- 拿不准时一律归 `global_backbone`。

请仅输出严格 JSON：
{
  "decisions": [
    {"file_name": "原文件名", "role": "global_backbone|entity_dossier_cluster|inline_catalog|noise_or_reference", "entity_focus": "单主体名称或null", "reason": "简短依据"}
  ]
}"""

_PARAM_CARD_SYSTEM = """你是单主体长文档要点参数卡提炼器（保留精确原文行号）。
给你一份聚焦单一业务对象/装置/产品的长篇文档（含标题行与高信息密度行号切片），请将其提炼为 1 张结构紧凑、忠实原文数字的《要点参数卡》JSON。
要求：
1. 忠实原文数字与名称，严禁臆造；缺失项填 null 或空列表；
2. 过滤行政套话、岗位定员、纯安全口号或目录噪音；
3. 重点提取：主体标准名、规模/能力/额度指标、运行范围/弹性上下限、输入/上游来源、输出/产品去向、关键收率/比率/费率或平衡关系、特殊约束条件，以及关键事实对应的源行号 `line_refs`。

仅输出严格 JSON：
{
  "entity_name": "主体标准名称",
  "scale_or_capacity": "设计能力/规模/额度等核心量纲（无则 null）",
  "operating_range": {"min": null, "max": null, "note": "范围或弹性说明"},
  "inputs": ["主要输入/原料/前置条件"],
  "outputs": ["主要输出/产品/下游去向"],
  "key_parameters": ["关键比率/收率/费率/平衡摘要"],
  "special_constraints": ["特殊约束/限值/例外说明"],
  "line_refs": [12, 48]
}"""

_HIGH_SIGNAL_KW_RE = re.compile(
    r"(设计规模|处理能力|操作弹性|负荷|物料平衡|收率|原料|产品去向|进料|出装置|回流|储罐|"
    r"额度|期限|费率|利率|准入|条件|阈值|上限|下限|比例|公式|计算|标准|万元|万吨|t/h|t/d|%)"
)

_ANCHOR_CLAMP_RE = re.compile(r"(resource/text/[^\s\)`>\"']+)#L(\d+)(?:-L?(\d+))?")
_WIKILINK_RE = re.compile(r"\[\[([^\]|#]+)(\|[^\]]+)?\]\]")


def progress_path(workspace: Path) -> Path:
    return Path(workspace).resolve() / ".modeling-state" / "progress.json"


def load_progress(workspace: Path) -> dict[str, Any] | None:
    p = progress_path(workspace)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def update_progress(
    workspace: Path,
    *,
    phase: str,
    label: str,
    done: int,
    total: int,
    detail: str = "",
    running: bool = True,
    started_at: float | None = None,
    elapsed_s: float | None = None,
    concurrency: int = 1,
    by_kind: dict[str, dict[str, int]] | None = None,
) -> dict[str, Any]:
    """Atomically persist live concurrent progress for UI 2-second polling."""
    p = progress_path(workspace)
    p.parent.mkdir(parents=True, exist_ok=True)
    safe_total = max(0, int(total))
    safe_done = max(0, min(int(done), safe_total)) if safe_total > 0 else max(0, int(done))
    pct = round(100 * safe_done / safe_total) if safe_total > 0 else (100 if not running else 0)
    resolved_elapsed = (
        round(float(elapsed_s), 1)
        if elapsed_s is not None
        else (round(time.perf_counter() - started_at, 1) if started_at is not None else 0.0)
    )
    payload: dict[str, Any] = {
        "phase": phase,
        "label": label,
        "done": safe_done,
        "total": safe_total,
        "pct": pct,
        "detail": detail,
        "running": running,
        "elapsed_s": resolved_elapsed,
        "concurrency": concurrency,
        "by_kind": by_kind or {},
        "updated_at": time.time(),
    }
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(p)
    return payload


def finish_progress_if_running(workspace: Path, *, phase: str, label: str) -> dict[str, Any] | None:
    """Mark a persisted progress record as finished if it is still flagged running.

    Guards against a heal/generate run that was interrupted mid-way leaving the UI
    in a perpetual "running" state (which would keep the frontend polling).
    """
    data = load_progress(workspace)
    if not data or not data.get("running"):
        return data
    return update_progress(
        workspace,
        phase=phase,
        label=label,
        done=int(data.get("done") or 0),
        total=int(data.get("total") or 0),
        detail=str(data.get("detail") or ""),
        running=False,
        elapsed_s=float(data.get("elapsed_s") or 0.0),
        concurrency=int(data.get("concurrency") or 1),
        by_kind=data.get("by_kind") or {},
    )



def _safe_line_int(val: Any, default: int = 1) -> int:
    """Safely parse LLM line numbers such as 12, '12', 'L12', or 'L12-L20'."""
    if isinstance(val, int) and not isinstance(val, bool):
        return max(1, val)
    if val is None:
        return max(1, int(default))
    m = re.search(r"\d+", str(val))
    return max(1, int(m.group(0))) if m else max(1, int(default))


def _strip_code_fence(text: str) -> str:
    s = (text or "").strip()
    m = re.match(r"^```(?:markdown|md)?\s*\n([\s\S]*?)\n```\s*$", s, re.IGNORECASE)
    return m.group(1).strip() if m else s


def _sanitize_wikilinks(text: str, allowed_symbols: set[str]) -> str:
    """Ensure every [[symbol]] belongs to the frozen symbol table; unwrap unregistered links cleanly."""
    if not allowed_symbols:
        return text

    def _repl(m: re.Match[str]) -> str:
        target = m.group(1).strip()
        alias = m.group(2) or ""
        if target in allowed_symbols:
            return f"[[{target}{alias}]]"
        return target

    return _WIKILINK_RE.sub(_repl, text)


def _clamp_line_anchors(text: str, doc_line_counts: dict[str, int]) -> str:
    """Clamp any `#Lstart-Lend` line anchor to valid 1-based bounds of the actual workspace doc."""
    if not doc_line_counts:
        return text

    def _repl(m: re.Match[str]) -> str:
        fpath = m.group(1)
        s_ln = int(m.group(2))
        e_ln = int(m.group(3)) if m.group(3) else None
        max_ln = doc_line_counts.get(fpath)
        if not max_ln:
            return m.group(0)
        s_ln = max(1, min(s_ln, max_ln))
        if e_ln is None:
            return f"{fpath}#L{s_ln}"
        e_ln = max(s_ln, min(e_ln, max_ln))
        return f"{fpath}#L{s_ln}-L{e_ln}"

    return _ANCHOR_CLAMP_RE.sub(_repl, text)


def _render_numbered_chunk(lines: list[str], start_line: int, end_line: int) -> str:
    s = max(1, int(start_line))
    e = min(len(lines), int(end_line))
    return "\n".join(f"L{ln}: {lines[ln - 1]}" for ln in range(s, e + 1))


def _select_high_signal_slices(path: Path, max_chars: int = 15000) -> str:
    lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    picked: set[int] = set(range(1, min(len(lines) + 1, 181)))
    for idx, ln in enumerate(lines, start=1):
        s = ln.strip()
        if s.startswith("#"):
            picked.add(idx)
        elif _HIGH_SIGNAL_KW_RE.search(s) or (s.startswith("|") and re.search(r"\d", s)):
            for k in range(max(1, idx - 1), min(len(lines) + 1, idx + 3)):
                picked.add(k)
    out: list[str] = []
    total = 0
    for idx in sorted(picked):
        entry = f"L{idx}: {lines[idx - 1][:240]}"
        if total + len(entry) + 1 > max_chars:
            break
        out.append(entry)
        total += len(entry) + 1
    return "\n".join(out)


# ---------------------------------------------------------------------------
# Stage 0.5: 4-Class Corpus Routing & Concurrent Parameter Card Distillation
# ---------------------------------------------------------------------------


def route_corpus_stage05(
    workspace: Path,
    *,
    llm: SessionLLMClient,
    max_workers: int = 8,
) -> dict[str, Any]:
    """Run Stage 0.5 4-class LLM role routing and concurrent Parameter Card extraction."""
    t0 = time.perf_counter()
    ws = Path(workspace).resolve()
    biz_dir = ws / "resource" / "text" / "business"
    cls_path = ws / "resource" / "corpus_classification.json"
    snap_path = ws / "resource" / "snapshot.sqlite"

    if cls_path.is_file():
        stage0 = json.loads(cls_path.read_text(encoding="utf-8"))
    elif biz_dir.is_dir() and any(biz_dir.glob("*.md")):
        stage0 = analyze_corpus_stage0(biz_dir, snapshot_path=snap_path if snap_path.is_file() else None)
    else:
        stage0 = {"documents": [], "total_files": 0, "total_bytes": 0}

    docs = stage0.get("documents") or []
    if not docs:
        empty = {
            "elapsed_s": 0.0,
            "total_files": 0,
            "stratification_summary": {
                "global_backbone_count": 0,
                "entity_dossier_count": 0,
                "inline_catalog_count": 0,
                "noise_count": 0,
                "compression_ratio": 1.0,
            },
            "global_backbone_docs": [],
            "entity_dossier_docs": [],
            "inline_catalog_docs": [],
            "noise_docs": [],
            "parameter_cards": [],
            "llm_usage": llm.summary(),
        }
        return empty

    update_progress(
        ws,
        phase="stage05_route",
        label="正在识别资料类型与分工策略",
        done=0,
        total=len(docs),
        detail=f"分析 {len(docs)} 份业务文档结构特征",
        running=True,
        started_at=t0,
        concurrency=1,
    )

    compact_manifest = [
        {
            "file_name": d["file_name"],
            "bytes": d["bytes"],
            "lines": d["lines"],
            "stage0_role": d["stage0_role"],
            "signals": d.get("signals") or {},
            "formula_ratio": d.get("formula_line_ratio", 0.0),
            "top_level_heading_count": d.get("top_level_heading_count", 0),
            "top_level_headings": (d.get("top_level_headings") or [])[:15],
            "repeated_subheading_instances": d.get("repeated_subheading_instances", 0),
            "headings_top6": [h["title"] for h in (d.get("headings_sample") or [])[:6]],
            "preview": str(d.get("preview") or "")[:240],
        }
        for d in docs
    ]

    decisions_map: dict[str, dict[str, Any]] = {}
    try:
        raw_route = llm.chat(
            stage="stage05_corpus_route",
            system=_ROLE_ADJUDICATION_SYSTEM,
            user="上传资料结构清单：\n" + json.dumps(compact_manifest, ensure_ascii=False, indent=2),
            temperature=0.0,
            max_tokens=4096,
            json_mode=True,
        )
        route_obj = extract_json_payload(raw_route)
        if isinstance(route_obj, dict):
            for x in route_obj.get("decisions") or []:
                if isinstance(x, dict) and x.get("file_name"):
                    decisions_map[str(x["file_name"])] = x
    except Exception:
        decisions_map = {}

    global_docs: list[dict[str, Any]] = []
    dossier_docs: list[dict[str, Any]] = []
    catalog_docs: list[dict[str, Any]] = []
    noise_docs: list[dict[str, Any]] = []

    for d in docs:
        dec = decisions_map.get(d["file_name"]) or {}
        raw_role = str(dec.get("role") or d.get("stage0_role") or "global_backbone").strip()
        if raw_role == "noise_or_boilerplate":
            raw_role = "noise_or_reference"
        final_role = raw_role if raw_role in _ALLOWED_ROLES else "global_backbone"

        doc_path = Path(str(d.get("path") or ""))
        rel_doc = (
            doc_path.resolve().relative_to(ws).as_posix()
            if doc_path.is_file() and doc_path.resolve().is_relative_to(ws)
            else f"resource/text/business/{d['file_name']}"
        )
        entry = {
            "file_name": d["file_name"],
            "file": rel_doc,
            "path": str(doc_path),
            "bytes": int(d.get("bytes") or 0),
            "lines": int(d.get("lines") or 0),
            "stage0_role": d.get("stage0_role"),
            "final_role": final_role,
            "entity_focus": dec.get("entity_focus"),
            "route_reason": str(dec.get("reason") or d.get("stage0_reason") or ""),
        }
        if final_role == "global_backbone":
            global_docs.append(entry)
        elif final_role == "entity_dossier_cluster":
            dossier_docs.append(entry)
        elif final_role == "inline_catalog":
            catalog_docs.append(entry)
        else:
            noise_docs.append(entry)

    # Concurrent Parameter Card extraction for `entity_dossier_cluster`
    parameter_cards: list[dict[str, Any]] = []
    if dossier_docs:
        workers = max(1, min(int(max_workers), len(dossier_docs), 12))
        done_cards = 0
        lock = threading.Lock()

        def _extract_card(doc_entry: dict[str, Any]) -> dict[str, Any]:
            p = ws / doc_entry["file"]
            if not p.is_file():
                p = Path(doc_entry["path"])
            sliced = _select_high_signal_slices(p, max_chars=15000)
            raw_card = llm.chat(
                stage="stage05_param_card",
                system=_PARAM_CARD_SYSTEM,
                user=(
                    f"源文件名：{doc_entry['file_name']}（总行数={doc_entry['lines']}，"
                    f"主体线索={doc_entry.get('entity_focus')}）\n\n精选行号原文：\n{sliced}"
                ),
                temperature=0.0,
                max_tokens=1600,
                json_mode=True,
            )
            try:
                card = extract_json_payload(raw_card)
                if not isinstance(card, dict):
                    card = {"entity_name": doc_entry.get("entity_focus") or Path(doc_entry["file_name"]).stem}
            except Exception:
                card = {"entity_name": doc_entry.get("entity_focus") or Path(doc_entry["file_name"]).stem}
            card["source_doc"] = doc_entry["file_name"]
            card["source_file"] = doc_entry["file"]
            card["source_bytes"] = doc_entry["bytes"]
            card["source_lines"] = doc_entry["lines"]
            return card

        update_progress(
            ws,
            phase="stage05_cards",
            label="正在提炼资料摘要",
            done=0,
            total=len(dossier_docs),
            detail=f"共 {len(dossier_docs)} 份同类单份资料，{workers} 路并行提炼中",
            running=True,
            started_at=t0,
            concurrency=workers,
        )
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [pool.submit(_extract_card, d) for d in dossier_docs]
            for fut in as_completed(futs):
                card = fut.result()
                parameter_cards.append(card)
                with lock:
                    done_cards += 1
                    update_progress(
                        ws,
                        phase="stage05_cards",
                        label="正在提炼资料摘要",
                        done=done_cards,
                        total=len(dossier_docs),
                        detail=f"已提炼 {done_cards}/{len(dossier_docs)} 份 · 最新：{card.get('entity_name') or card.get('source_doc')}",
                        running=done_cards < len(dossier_docs),
                        started_at=t0,
                        concurrency=workers,
                    )
        parameter_cards.sort(key=lambda c: str(c.get("source_doc") or ""))

    cards_json_bytes = len(json.dumps(parameter_cards, ensure_ascii=False).encode("utf-8"))
    raw_dossier_bytes = sum(d["bytes"] for d in dossier_docs)
    usage = llm.summary()
    result = {
        "elapsed_s": round(time.perf_counter() - t0, 2),
        "total_files": len(docs),
        "total_bytes": sum(int(d.get("bytes") or 0) for d in docs),
        "stratification_summary": {
            "global_backbone_count": len(global_docs),
            "global_backbone_bytes": sum(d["bytes"] for d in global_docs),
            "entity_dossier_count": len(dossier_docs),
            "entity_dossier_raw_bytes": raw_dossier_bytes,
            "parameter_cards_bytes": cards_json_bytes,
            "compression_ratio": round(raw_dossier_bytes / max(cards_json_bytes, 1), 1) if dossier_docs else 1.0,
            "inline_catalog_count": len(catalog_docs),
            "noise_count": len(noise_docs),
        },
        "global_backbone_docs": global_docs,
        "entity_dossier_docs": dossier_docs,
        "inline_catalog_docs": catalog_docs,
        "noise_docs": noise_docs,
        "parameter_cards": parameter_cards,
        "llm_usage": usage,
    }

    state_dir = ws / ".modeling-state"
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "corpus_route.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    if parameter_cards:
        (state_dir / "parameter_cards.json").write_text(
            json.dumps(parameter_cards, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    merge_run_summary(ws, "stage05_route", usage)
    update_progress(
        ws,
        phase="stage05_done",
        label="资料分类已完成",
        done=len(docs),
        total=len(docs),
        detail=(
            f"核心全文 {len(global_docs)} 份 · 要点档案 {len(dossier_docs)} 份 · "
            f"批量清单 {len(catalog_docs)} 份 · 跳过 {len(noise_docs)} 份"
        ),
        running=False,
        started_at=t0,
        concurrency=1,
    )
    return result


# ---------------------------------------------------------------------------
# Stage 1: Concurrent Lossless Map Extraction
# ---------------------------------------------------------------------------


def map_extract_chunks_concurrent(
    workspace: Path,
    *,
    llm: SessionLLMClient,
    scope_brief: str = "",
    chunk_ids: list[str] | None = None,
    include_dossiers: bool = False,
    max_workers: int = 12,
) -> dict[str, Any]:
    """Concurrently extract domain concepts, rules, metrics & line anchors across chunks."""
    t0 = time.perf_counter()
    ws = Path(workspace).resolve()
    manifest_path = ws / "resource" / "corpus_manifest.json"
    if not manifest_path.is_file():
        return {"ok": False, "error": "尚未执行资料入库，请先运行 modeling_ingest_sources。"}

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    all_chunks: list[dict[str, Any]] = list(manifest.get("chunks") or [])

    # Respect Stage 0.5 corpus route if present
    route_path = ws / ".modeling-state" / "corpus_route.json"
    skip_files: set[str] = set()
    dossier_card_count = 0
    if route_path.is_file() and not chunk_ids:
        route = json.loads(route_path.read_text(encoding="utf-8"))
        for d in route.get("noise_docs") or []:
            skip_files.add(str(d.get("file") or ""))
            skip_files.add(str(d.get("file_name") or ""))
        if not include_dossiers and (route.get("parameter_cards") or []):
            dossier_card_count = len(route.get("parameter_cards") or [])
            for d in route.get("entity_dossier_docs") or []:
                skip_files.add(str(d.get("file") or ""))
                skip_files.add(str(d.get("file_name") or ""))

    if chunk_ids:
        wanted = set(chunk_ids)
        target_chunks = [c for c in all_chunks if c["chunk_id"] in wanted]
    else:
        target_chunks = [
            c
            for c in all_chunks
            if c["file"] not in skip_files and Path(c["file"]).name not in skip_files
        ]

    if not target_chunks:
        empty_map = {
            "ok": True,
            "elapsed_s": 0.0,
            "chunks_total": 0,
            "in_scope_chunks": 0,
            "excluded_chunks": 0,
            "dossier_cards_used": dossier_card_count,
            "items_total": 0,
            "rules_total": 0,
            "metrics_total": 0,
            "domain_groups": [],
            "chunks": [],
            "llm_usage": llm.summary(),
        }
        (ws / ".modeling-state" / "stage1_map.json").write_text(
            json.dumps(empty_map, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        return empty_map

    # Preload lines per file
    doc_lines_map: dict[str, list[str]] = {}
    for ch in target_chunks:
        f = ch["file"]
        if f not in doc_lines_map:
            p = ws / f
            doc_lines_map[f] = p.read_text(encoding="utf-8", errors="ignore").splitlines() if p.is_file() else []

    workers = max(1, min(int(max_workers), len(target_chunks), 12))
    done_count = 0
    lock = threading.Lock()

    update_progress(
        ws,
        phase="stage1_map",
        label="正在并行研读资料并摘录要点",
        done=0,
        total=len(target_chunks),
        detail=f"共 {len(target_chunks)} 个段落，{workers} 路并行研读中",
        running=True,
        started_at=t0,
        concurrency=workers,
    )

    brief = scope_brief.strip() or "全面提取本业务资料中的核心对象、产品/装置/方案、规则约束、流程步骤与评估指标。"

    def _extract_one(chunk: dict[str, Any]) -> dict[str, Any]:
        numbered = _render_numbered_chunk(
            doc_lines_map[chunk["file"]], chunk["start_line"], chunk["end_line"]
        )
        system = (
            "你是高精度业务知识抽取专家（通用领域，不限行业）。输出严格 JSON，不要多余解释。核心要求：\n"
            "1. 忠实保留原文中所有具体对象、产品/子产品、装置/环节、配套工具、接口/通道、落地步骤、"
            "准入条件、数值/比例/额度/公式/限值机制与适用场景，严禁笼统概括丢弃具体名词。\n"
            "2. 若整块内容仅为纯目录页/页码索引表（无正文说明），设 scope='excluded' 且 items=[]；否则设 scope='in_scope'。\n"
            "3. 所有 start_line / end_line 必须严格取自输入文本中真实的 `L数字:` 行号前缀；表述紧凑精炼。\n"
            "4. 若当前块为数据表结构/样例行（schema），仅抽取业务实体类型、数据表与字段口径，严禁把样例数据行中的具体测试公司名或单条记录值当成本体对象抽取。"
        )
        user = (
            f"【建模目标】\n{brief}\n\n"
            f"【文档文件】{chunk['file']}\n"
            f"【章节路径】{chunk['section_path']}\n"
            f"【行范围】L{chunk['start_line']}-L{chunk['end_line']}\n\n"
            f"【带行号原文】\n{numbered}\n\n"
            "请返回如下 JSON：\n"
            "{\n"
            '  "scope": "in_scope" | "excluded",\n'
            '  "domain_group": "该块所属的一级业务主题（简短中文名）",\n'
            '  "items": [\n'
            "    {\n"
            '      "name": "具体对象/产品/装置/方案原名",\n'
            '      "aliases": ["别称"],\n'
            '      "sub_items_and_combos": ["下属子项、配套工具、上下游联动或组合方案"],\n'
            '      "applicable_scenarios": ["适用场景、业务条件或解决的问题"],\n'
            '      "mechanisms_and_details": ["具体参数、步骤、接口、准入/约束/数值机制细节"],\n'
            '      "start_line": 10,\n'
            '      "end_line": 30\n'
            "    }\n"
            "  ],\n"
            '  "rules": [\n'
            "    {\n"
            '      "title": "规则简明标题",\n'
            '      "condition_and_constraint": "完整业务条件、约束或计算逻辑（保留原名与数值）",\n'
            '      "related_items": ["涉及的主体/概念名"],\n'
            '      "start_line": 10,\n'
            '      "end_line": 25\n'
            "    }\n"
            "  ],\n"
            '  "metrics": [\n'
            '    {"name": "指标名", "definition": "口径/公式", "unit": "单位", "start_line": 10, "end_line": 20}\n'
            "  ]\n"
            "}"
        )
        parsed: dict[str, Any] | None = None
        for attempt in range(2):
            hint = "" if attempt == 0 else "\n注意：上一轮 JSON 截断，请返回完整闭合且紧凑的 JSON。"
            raw = llm.chat(
                stage="stage1_map",
                system=system,
                user=user + hint,
                temperature=0.05,
                max_tokens=6144,
                json_mode=True,
            )
            try:
                cand = extract_json_payload(raw)
                if isinstance(cand, dict):
                    parsed = cand
                    break
            except ValueError:
                pass
        if parsed is None:
            parsed = {
                "scope": "in_scope",
                "domain_group": chunk["section_path"],
                "items": [],
                "rules": [],
                "metrics": [],
            }
        parsed["chunk_id"] = chunk["chunk_id"]
        parsed["file"] = chunk["file"]
        parsed["section_path"] = chunk["section_path"]
        parsed["chunk_start_line"] = chunk["start_line"]
        parsed["chunk_end_line"] = chunk["end_line"]
        return parsed

    results: list[dict[str, Any] | None] = [None] * len(target_chunks)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        fut_map = {pool.submit(_extract_one, ch): idx for idx, ch in enumerate(target_chunks)}
        for fut in as_completed(fut_map):
            idx = fut_map[fut]
            rec = fut.result()
            results[idx] = rec
            with lock:
                done_count += 1
                update_progress(
                    ws,
                    phase="stage1_map",
                    label="正在并行研读资料并摘录要点",
                    done=done_count,
                    total=len(target_chunks),
                    detail=f"已通读 {done_count}/{len(target_chunks)} 块 · {rec.get('domain_group') or rec.get('section_path')}",
                    running=done_count < len(target_chunks),
                    started_at=t0,
                    concurrency=workers,
                )

    final_chunks = [r for r in results if r is not None]
    in_scope = [c for c in final_chunks if c.get("scope") != "excluded"]
    excluded = [c for c in final_chunks if c.get("scope") == "excluded"]

    # Build compact domain-group summary so Reduce / Leader stays well within context budget
    groups_acc: dict[str, dict[str, Any]] = {}
    items_total = 0
    rules_total = 0
    metrics_total = 0
    for c in in_scope:
        grp = str(c.get("domain_group") or c.get("section_path") or "综合业务").strip()
        bucket = groups_acc.setdefault(
            grp,
            {
                "domain_group": grp,
                "chunk_ids": [],
                "item_names": [],
                "rule_titles": [],
                "metric_names": [],
                "sample_anchor": f"{c['file']}#L{c['chunk_start_line']}-L{c['chunk_end_line']}",
            },
        )
        bucket["chunk_ids"].append(c["chunk_id"])
        for it in c.get("items") or []:
            if isinstance(it, dict) and (it.get("name") or it.get("title")):
                items_total += 1
                nm = str(it.get("name") or it.get("title") or "").strip()
                if nm and nm not in bucket["item_names"]:
                    bucket["item_names"].append(nm)
        for rl in c.get("rules") or []:
            if isinstance(rl, dict) and (rl.get("title") or rl.get("name")):
                rules_total += 1
                rt = str(rl.get("title") or rl.get("name") or "").strip()
                if rt and rt not in bucket["rule_titles"]:
                    bucket["rule_titles"].append(rt)
        for mt in c.get("metrics") or []:
            if isinstance(mt, dict) and (mt.get("name") or mt.get("title")):
                metrics_total += 1
                mn = str(mt.get("name") or mt.get("title") or "").strip()
                if mn and mn not in bucket["metric_names"]:
                    bucket["metric_names"].append(mn)

    usage = llm.summary()
    full_payload = {
        "elapsed_s": round(time.perf_counter() - t0, 2),
        "chunks_total": len(final_chunks),
        "in_scope_chunks": len(in_scope),
        "excluded_chunks": len(excluded),
        "dossier_cards_used": dossier_card_count,
        "items_total": items_total,
        "rules_total": rules_total,
        "metrics_total": metrics_total,
        "domain_groups": list(groups_acc.values()),
        "chunks": final_chunks,
        "llm_usage": usage,
    }
    state_dir = ws / ".modeling-state"
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "stage1_map.json").write_text(
        json.dumps(full_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    merge_run_summary(ws, "stage1_map", usage)
    update_progress(
        ws,
        phase="stage1_map_done",
        label="资料通读摘录完成",
        done=len(final_chunks),
        total=len(final_chunks),
        detail=f"提取 {items_total} 个业务条目 · {rules_total} 条规则 · {metrics_total} 项指标",
        running=False,
        started_at=t0,
        concurrency=workers,
    )

    return {
        "ok": True,
        "elapsed_s": full_payload["elapsed_s"],
        "chunks_total": len(final_chunks),
        "in_scope_chunks": len(in_scope),
        "excluded_chunks": len(excluded),
        "dossier_cards_used": dossier_card_count,
        "items_total": items_total,
        "rules_total": rules_total,
        "metrics_total": metrics_total,
        "domain_groups": [
            {
                "domain_group": g["domain_group"],
                "chunk_ids": g["chunk_ids"],
                "item_count": len(g["item_names"]),
                "item_names": g["item_names"][:25],
                "rule_titles": g["rule_titles"][:15],
                "metric_names": g["metric_names"][:10],
                "sample_anchor": g["sample_anchor"],
            }
            for g in groups_acc.values()
        ],
        "llm_usage": usage,
    }


# ---------------------------------------------------------------------------
# Stage 2: Concurrent Artifact Generation (with Deterministic 7-Col Physical Table)
# ---------------------------------------------------------------------------


def _generate_physical_object(
    llm: SessionLLMClient,
    spec: dict[str, Any],
    schema_profile: dict[str, Any],
    table_to_obj: dict[str, str],
    sym_roster: dict[str, list[str]],
) -> str:
    """LLM supplies compact semantic JSON; deterministic Python renders 100% spec-compliant 7-col table."""
    tname = str(spec["data_source"])
    tmeta = schema_profile["tables"][tname]
    compact_cols = [
        {
            "name": c["name"],
            "type": c.get("onto_type", "字符串"),
            "pk": bool(c.get("is_candidate_pk")),
            "samples": (c.get("samples") or [])[:2],
        }
        for c in tmeta.get("columns") or []
    ]
    system = (
        "你是数据表业务语义标注专家。请返回严格 JSON，"
        "为每个原始字段补充简洁准确的中文名和一句话业务解释（无需输出 Markdown）。"
    )
    user = (
        f"【业务对象名】{spec['name']}（对应真实表：{tname}，共 {tmeta.get('row_count', 0)} 行，{tmeta.get('column_count', len(compact_cols))} 列）\n"
        f"【字段列表】{json.dumps(compact_cols, ensure_ascii=False)}\n\n"
        "返回 JSON：\n"
        "{\n"
        '  "description": "2-3句业务描述（说明数据表用途、记录粒度与核心信号）",\n'
        '  "aliases": ["常用别称"],\n'
        '  "query_boundary": "允许的查询筛选条件、关键关联字段及无匹配数据时的说明",\n'
        '  "columns": {\n'
        '    "<精确原始列名>": {"cn": "中文名", "desc": "简洁业务含义", "rule": "无或具体枚举/单位/约束"}\n'
        "  }\n"
        "}"
    )
    raw = llm.chat(
        stage="stage2_object_phys",
        system=system,
        user=user,
        temperature=0.05,
        max_tokens=4096,
        json_mode=True,
    )
    try:
        sem = extract_json_payload(raw)
        if not isinstance(sem, dict):
            sem = {}
    except Exception:
        sem = {}
    col_sem = sem.get("columns") if isinstance(sem.get("columns"), dict) else {}

    desc = str(sem.get("description") or spec.get("description") or f"对应数据表 {tname} 的业务实体对象。").strip()
    aliases = sem.get("aliases") or spec.get("aliases") or []
    aliases_str = "，".join(str(a).strip() for a in aliases if str(a).strip()) or "无"
    en_name = re.sub(r"[^A-Za-z0-9_]", "_", str(spec.get("en_name") or tname)).strip("_") or tname
    if en_name and en_name[0].isdigit():
        en_name = "T_" + en_name
    qboundary = str(
        sem.get("query_boundary")
        or f"按主键或关键关联字段查询 {tname}；严格基于表内真实列作答，不臆造未声明字段。"
    ).strip()

    rows = [
        "| 中文名称 | 英文名称 | 描述 | 主键 | 类型 | 属性别名 | 属性规则 |",
        "|--------|--------|-----|----|-----|--------|--------|",
    ]
    cols = tmeta.get("columns") or []
    has_pk = any(bool(c.get("is_candidate_pk")) for c in cols)
    valid_types = ("字符串", "整数", "小数", "布尔", "日期", "枚举", "对象引用")
    for idx, c in enumerate(cols):
        cname = str(c["name"])
        cs = col_sem.get(cname) if isinstance(col_sem.get(cname), dict) else {}
        cn = str(cs.get("cn") or cname).replace("|", "/").replace("\n", " ").strip()
        cdesc = str(cs.get("desc") or f"数据表 {tname} 字段 {cname}").replace("|", "/").replace("\n", " ").strip()
        crule = str(cs.get("rule") or "无").replace("|", "/").replace("\n", " ").strip() or "无"
        is_pk = "是" if (c.get("is_candidate_pk") or (not has_pk and idx == 0)) else "否"
        otype = c.get("onto_type") if c.get("onto_type") in valid_types else "字符串"
        rows.append(f"| {cn} | {cname} | {cdesc} | {is_pk} | {otype} | 无 | {crule} |")

    # Deterministically render cross-table relations from discovered semantic clusters & value joins
    rel_lines: list[str] = []
    seen_rel: set[tuple[str, str]] = set()
    for cl in schema_profile.get("semantic_key_clusters") or []:
        pat = str(cl.get("cluster_pattern") or "")
        rel_verb = (
            "按统一社会信用代码关联"
            if pat == "cn_unified_credit_code_18"
            else ("按主体名称关联" if pat == "cn_org_name" else "按键值关联")
        )
        mine = [c.split(".", 1)[1] for c in cl.get("columns") or [] if c.startswith(f"{tname}.")]
        others = [
            (c.split(".", 1)[0], c.split(".", 1)[1])
            for c in cl.get("columns") or []
            if "." in c and not c.startswith(f"{tname}.")
        ]
        if mine and others:
            for ot, oc in others:
                target_obj = table_to_obj.get(ot)
                if not target_obj or target_obj == spec["name"]:
                    continue
                key = (rel_verb, target_obj)
                if key not in seen_rel:
                    seen_rel.add(key)
                    rel_lines.append(f"- 当前对象 → {rel_verb}（{mine[0]} → {oc}） → [[{target_obj}]]")

    for j in schema_profile.get("discovered_value_joins") or []:
        lt, lc = str(j.get("left_table") or ""), str(j.get("left_column") or "")
        rt, rc = str(j.get("right_table") or ""), str(j.get("right_column") or "")
        if lt == tname and rt in table_to_obj and table_to_obj[rt] != spec["name"]:
            target_obj = table_to_obj[rt]
            key = (f"字段关联({lc}→{rc})", target_obj)
            if key not in seen_rel:
                seen_rel.add(key)
                rel_lines.append(f"- 当前对象 → 数据关联（{lc} → {rc}） → [[{target_obj}]]")
        elif rt == tname and lt in table_to_obj and table_to_obj[lt] != spec["name"]:
            target_obj = table_to_obj[lt]
            key = (f"字段关联({rc}→{lc})", target_obj)
            if key not in seen_rel:
                seen_rel.add(key)
                rel_lines.append(f"- 当前对象 → 数据关联（{rc} → {lc}） → [[{target_obj}]]")

    concept_objs = [o for o in sym_roster.get("object", []) if o not in set(table_to_obj.values())]
    for co in concept_objs[:3]:
        if ("业务关联", co) not in seen_rel:
            seen_rel.add(("业务关联", co))
            rel_lines.append(f"- 当前对象 → 业务关联 → [[{co}]]")

    rel_block = "\n".join(rel_lines) if rel_lines else "无"
    return (
        f"# 对象描述\n{desc}\n\n"
        f"# 对象别名\n{aliases_str}\n\n"
        f"# 英文名称\n{en_name}\n\n"
        f"# 数据来源\n{tname}\n> 共 {tmeta.get('row_count', 0)} 行，{tmeta.get('column_count', len(cols))} 列（已 100% 对齐原始表头）。\n\n"
        f"# 查询边界\n{qboundary}\n\n"
        f"# 对象属性清单\n" + "\n".join(rows) + "\n\n"
        f"# 关联对象\n{rel_block}"
    )


_NON_ENTITY_HEADINGS = {
    "前言",
    "目录",
    "封面",
    "附录",
    "修订记录",
    "版本历史",
    "编者按",
    "免责声明",
    "术语表",
    "缩略语",
}


def _generate_concept_object(
    llm: SessionLLMClient,
    spec: dict[str, Any],
    chunk_by_id: dict[str, dict[str, Any]],
    parameter_cards: list[dict[str, Any]],
    sym_roster: dict[str, list[str]],
    table_to_obj: dict[str, str],
) -> str:
    cids = spec.get("assigned_chunk_ids") or []
    evidence: list[dict[str, Any]] = []
    assigned_items: list[dict[str, Any]] = []
    seen_item_names: set[str] = set()
    for cid in cids:
        ch = chunk_by_id.get(cid)
        if ch:
            evidence.append(
                {
                    "file": ch["file"],
                    "section_path": ch["section_path"],
                    "items": ch.get("items") or [],
                    "rules": ch.get("rules") or [],
                }
            )
            for it in ch.get("items") or []:
                if not isinstance(it, dict):
                    continue
                nm = str(it.get("name") or it.get("title") or "").strip()
                if len(nm) >= 2 and nm not in _NON_ENTITY_HEADINGS and nm not in seen_item_names:
                    seen_item_names.add(nm)
                    assigned_items.append(
                        {
                            "name": nm,
                            "file": ch["file"],
                            "start_line": _safe_line_int(it.get("start_line"), _safe_line_int(ch.get("chunk_start_line"), 1)),
                            "end_line": _safe_line_int(it.get("end_line"), _safe_line_int(ch.get("chunk_end_line"), 1)),
                            "scenarios": list(it.get("applicable_scenarios") or [])[:3],
                            "details": list(it.get("mechanisms_and_details") or [])[:3],
                            "sub_items": list(it.get("sub_items_and_combos") or [])[:4],
                        }
                    )
    if not evidence and parameter_cards:
        # Attach relevant parameter cards by name match or top cards
        nm = str(spec.get("name") or "")
        matched = [
            c for c in parameter_cards
            if nm in str(c.get("entity_name") or "") or str(c.get("entity_name") or "") in nm
        ]
        evidence = matched[:8] if matched else parameter_cards[:8]

    checklist_block = ""
    if assigned_items:
        checklist_lines = [
            f"- {it['name']}（{it['file']}#L{it['start_line']}-L{it['end_line']}）"
            for it in assigned_items[:80]
        ]
        checklist_block = "【必须逐条保留原名的业务条目清单】\n" + "\n".join(checklist_lines) + "\n\n"

    system = (
        "你是高保真业务概念对象建模专家。严格要求：\n"
        "1. 只使用一级标题：`# 对象描述`、`# 对象别名`、`# 英文名称`、`# 数据来源`、`# 查询边界`、`# 对象属性清单`、`# 关联对象`（细项用 `##`/`###`）。\n"
        "2. `# 数据来源` 首行只写 `无`。\n"
        "3. 严禁有损压缩：在 `# 对象描述` 下完整保留下方清单与证据中的每一个具体条目原名、子项/组合、适用场景、参数/接口/步骤与约束，并附精确原文出处 `resource/text/...#Lstart-Lend`。\n"
        "4. `# 对象属性清单` 使用 7 列标准表（中文名称 | 英文名称 | 描述 | 主键 | 类型 | 属性别名 | 属性规则），列 5-10 个核心属性，类型只用 `字符串`/`整数`/`小数`/`布尔`/`日期`/`枚举`/`对象引用`，无 `{待填写}`。\n"
        "5. `# 关联对象` 只引用冻结符号表中的 `[[对象名]]`，格式 `- 当前对象 → 关系名 → [[目标对象]]`。直接输出 Markdown。"
    )
    user = (
        f"【业务概念对象】{spec['name']}（英文名：{spec.get('en_name', 'BusinessConcept')}）\n"
        f"【定位】{spec.get('description', '')}\n"
        f"【数据表对象】{list(table_to_obj.values())}\n"
        f"【冻结符号表（合法 [[引用]] 全集）】\n{json.dumps(sym_roster, ensure_ascii=False)}\n\n"
        f"{checklist_block}"
        f"【本对象承接的原文抽取证据（请完整保留条目原名与行号）】\n"
        f"{json.dumps(evidence, ensure_ascii=False)[:34000]}"
    )
    md = _strip_code_fence(
        llm.chat(stage="stage2_object_concept", system=system, user=user, temperature=0.05, max_tokens=6144)
    )

    en_name = re.sub(r"[^A-Za-z0-9_]", "_", str(spec.get("en_name") or "BusinessConcept")).strip("_") or "BusinessConcept"
    if en_name[0].isdigit():
        en_name = "C_" + en_name
    if "# 对象描述" not in md:
        md = f"# 对象描述\n{spec.get('description') or spec['name']}\n\n" + md
    if "# 对象别名" not in md:
        aliases = "，".join(str(a) for a in (spec.get("aliases") or []) if a) or "无"
        md += f"\n\n# 对象别名\n{aliases}"
    if "# 英文名称" not in md:
        md += f"\n\n# 英文名称\n{en_name}"
    if "# 数据来源" not in md:
        md += "\n\n# 数据来源\n无"
    if "# 查询边界" not in md:
        md += "\n\n# 查询边界\n业务概念对象，严格依据上传资料原文与行号锚点作答，不臆造未载明条款。"
    if "# 对象属性清单" not in md:
        md += (
            "\n\n# 对象属性清单\n"
            "| 中文名称 | 英文名称 | 描述 | 主键 | 类型 | 属性别名 | 属性规则 |\n"
            "|--------|--------|-----|----|-----|--------|--------|\n"
            "| 条目名称 | item_name | 业务概念或方案标准名称 | 是 | 字符串 | 名称 | 非库字段 |\n"
            "| 所属类别 | category | 所属业务大类或环节 | 否 | 字符串 | 类别 | 非库字段 |\n"
            "| 适用场景 | scenario | 适用条件与业务触发场景 | 否 | 字符串 | 场景 | 非库字段 |\n"
            "| 核心机制 | mechanism | 关键参数、流程或落地机制 | 否 | 字符串 | 机制 | 非库字段 |\n"
            "| 约束条件 | constraint_rule | 准入红线、限值或合规约束 | 否 | 字符串 | 约束 | 非库字段 |"
        )
    if "# 关联对象" not in md:
        phys_links = "\n".join(f"- 当前对象 → 业务关联 → [[{n}]]" for n in list(table_to_obj.values())[:4]) or "无"
        md += f"\n\n# 关联对象\n{phys_links}"

    # Deterministically backfill any assigned Stage 1 items omitted by the LLM into # 对象描述
    missing_here = [it for it in assigned_items if it["name"] not in md]
    if missing_here:
        sup_lines = ["## 补充业务条目明细（无损保留原文条目与出处）"]
        for it in missing_here:
            parts: list[str] = []
            if it["sub_items"]:
                parts.append("子项/组合：" + "、".join(str(x) for x in it["sub_items"]))
            if it["scenarios"]:
                parts.append("适用场景：" + "；".join(str(x) for x in it["scenarios"]))
            if it["details"]:
                parts.append("核心机制：" + "；".join(str(x) for x in it["details"]))
            body = " | ".join(parts) if parts else "详见原文条款"
            sup_lines.append(f"- **{it['name']}**：{body}（出处：`{it['file']}#L{it['start_line']}-L{it['end_line']}`）")
        sup_block = "\n".join(sup_lines)
        anchor_pos = md.find("\n# 对象别名")
        if anchor_pos != -1:
            md = md[:anchor_pos] + "\n\n" + sup_block + md[anchor_pos:]
        else:
            md = md + "\n\n" + sup_block
    return md


def _extract_chunk_anchor(ch: dict[str, Any], doc_line_counts: dict[str, int] | None = None) -> str:
    """Build a valid `file#Lstart-Lend` anchor from a Stage 1 chunk entry."""
    file_rel = str(ch.get("file") or "").strip()
    if not file_rel:
        return ""
    s_line = _safe_line_int(ch.get("start_line"), 0)
    e_line = _safe_line_int(ch.get("end_line"), 0)
    if s_line <= 0 or e_line <= 0:
        cid = str(ch.get("chunk_id") or "")
        m = re.search(r"::L(\d+)-L(\d+)$", cid)
        if m:
            s_line, e_line = int(m.group(1)), int(m.group(2))
    if s_line <= 0 or e_line <= 0:
        for coll_key in ("rules", "items", "metrics"):
            rows = ch.get(coll_key) or []
            if rows and isinstance(rows[0], dict):
                s_line = _safe_line_int(rows[0].get("start_line"), 1)
                e_line = _safe_line_int(rows[0].get("end_line"), s_line)
                break
    s_line = max(1, s_line or 1)
    max_l = (doc_line_counts or {}).get(file_rel)
    e_line = max(s_line, e_line or s_line)
    if max_l:
        s_line = min(s_line, max_l)
        e_line = min(max(s_line, e_line), max_l)
    return f"{file_rel}#L{s_line}-L{e_line}"


def _tokenize_for_match(text: str) -> set[str]:
    """Extract ASCII words + CJK character bigrams for deterministic semantic matching."""
    raw = str(text or "").lower()
    tokens: set[str] = set()
    for w in re.findall(r"[a-z0-9_]{2,}", raw):
        tokens.add(w)
    for seg in re.findall(r"[\u4e00-\u9fff]{2,}", raw):
        tokens.add(seg)
        for i in range(len(seg) - 1):
            tokens.add(seg[i : i + 2])
    return tokens


def _chunk_text_blob(ch: dict[str, Any]) -> str:
    parts = [
        str(ch.get("file") or ""),
        str(ch.get("domain_group") or ""),
        str(ch.get("section_path") or ""),
    ]
    for it in (ch.get("items") or [])[:20]:
        if isinstance(it, dict):
            parts.append(str(it.get("name") or ""))
            parts.extend(str(a) for a in (it.get("aliases") or [])[:4])
            parts.extend(str(s) for s in (it.get("applicable_scenarios") or [])[:3])
            parts.extend(str(d) for d in (it.get("mechanisms_and_details") or [])[:3])
    for r in (ch.get("rules") or [])[:20]:
        if isinstance(r, dict):
            parts.append(str(r.get("title") or ""))
            parts.append(str(r.get("condition_and_constraint") or ""))
            parts.extend(str(x) for x in (r.get("related_items") or [])[:4])
    for m in (ch.get("metrics") or [])[:15]:
        if isinstance(m, dict):
            parts.append(str(m.get("name") or ""))
            parts.append(str(m.get("definition_or_formula") or ""))
    return " ".join(p for p in parts if p)


def _rank_relevant_chunks(
    spec: dict[str, Any],
    chunks: list[dict[str, Any]],
    *,
    top_k: int = 5,
    prefer_business: bool = False,
) -> list[dict[str, Any]]:
    """Rank Stage 1 chunks by deterministic overlap with a blueprint artifact spec."""
    if not chunks:
        return []
    query_parts = [
        str(spec.get("name") or ""),
        str(spec.get("description") or ""),
        str(spec.get("data_source") or ""),
    ]
    for k in ("tables", "source_tables", "related_objects", "keywords"):
        val = spec.get(k)
        if isinstance(val, list):
            query_parts.extend(str(x) for x in val)
    q_tokens = _tokenize_for_match(" ".join(query_parts))
    has_business = any("/business/" in str(c.get("file") or "") for c in chunks)
    scored: list[tuple[float, int, dict[str, Any]]] = []
    for idx, ch in enumerate(chunks):
        c_tokens = _tokenize_for_match(_chunk_text_blob(ch))
        overlap = len(q_tokens & c_tokens)
        score = float(overlap)
        f_rel = str(ch.get("file") or "")
        if prefer_business and has_business:
            if "/business/" in f_rel:
                score += 2.5
            elif "/schema/" in f_rel:
                score -= 2.0
        # Slight boost when the chunk actually extracted rules or metrics
        if ch.get("rules"):
            score += 0.3
        scored.append((score, -idx, ch))
    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [c for _, _, c in scored[:top_k]]


def _generate_operation(
    llm: SessionLLMClient,
    spec: dict[str, Any],
    chunk_by_id: dict[str, dict[str, Any]],
    sym_roster: dict[str, list[str]],
    schema_profile: dict[str, Any],
) -> str:
    ev = [chunk_by_id[cid] for cid in (spec.get("assigned_chunk_ids") or []) if cid in chunk_by_id][:5]
    if not ev:
        ev = _rank_relevant_chunks(spec, list(chunk_by_id.values()), top_k=5, prefer_business=True)
    system = (
        "你是业务操作建模专家。严格按一级标题输出 Markdown："
        "`# 业务描述`、`# 与object的关联`、`# 输入`、`# 输出`、`# 逻辑描述`。\n"
        "所有 `[[...]]` 必须严格来自冻结符号表，引用真实表名/字段名，无 `{待填写}`，直接输出 Markdown。"
    )
    user = (
        f"【业务操作】{spec['name']}\n"
        f"【说明】{spec.get('description', '')}\n"
        f"【冻结符号表】{json.dumps(sym_roster, ensure_ascii=False)}\n"
        f"【可用真实表名】{sorted((schema_profile.get('tables') or {}).keys())}\n"
        f"【相关证据】{json.dumps(ev, ensure_ascii=False)[:12000]}"
    )
    md = _strip_code_fence(
        llm.chat(stage="stage2_operation", system=system, user=user, temperature=0.05, max_tokens=2048)
    )
    if "# 业务描述" not in md:
        md = f"# 业务描述\n{spec.get('description') or spec['name']}\n\n" + md
    if "# 与object的关联" not in md:
        objs = "、".join(f"[[{o}]]" for o in sym_roster.get("object", [])[:3]) or "无"
        md += f"\n\n# 与object的关联\n关联核心业务对象：{objs}"
    if "# 输入" not in md:
        md += "\n\n# 输入\n业务请求参数与相关对象标识。"
    if "# 输出" not in md:
        md += "\n\n# 输出\n执行结果与状态记录。"
    if "# 逻辑描述" not in md:
        md += f"\n\n# 逻辑描述\n依据上传业务规范执行 {spec['name']} 流程。"
    return md


def _generate_rule(
    llm: SessionLLMClient,
    spec: dict[str, Any],
    chunk_by_id: dict[str, dict[str, Any]],
    sym_roster: dict[str, list[str]],
    default_anchor: str,
) -> str:
    ev = [chunk_by_id[cid] for cid in (spec.get("assigned_chunk_ids") or []) if cid in chunk_by_id][:6]
    if not ev:
        ev = _rank_relevant_chunks(spec, list(chunk_by_id.values()), top_k=6, prefer_business=True)
    matched_anchors = [_extract_chunk_anchor(c) for c in ev if _extract_chunk_anchor(c)]
    best_anchor = matched_anchors[0] if matched_anchors else default_anchor
    system = (
        "你是业务规则建模专家。严格按一级标题输出 Markdown："
        "`# 规则描述`、`# 规则类型`、`# 适用对象`、`# 约束表达`、`# 原始资料来源`。\n"
        "要求：`# 规则描述` 用 1-2 句业务语言说明规则含义；`# 规则类型` 只能写「硬约束」「软约束」或「提示」之一（不得写引用或别名）；"
        "`# 适用对象` 列出规则约束的业务对象（用 [[对象名]] 引用冻结符号表中的对象）；"
        "`# 约束表达` 必须完整保留【相关证据】中所有精确数值阈值、比例上限、信用等级门槛、期限限制、适用/例外条件或公式，严禁用空泛概括替代具体数值；"
        "所有 `[[...]]` 必须严格来自冻结符号表；`# 原始资料来源` 必须列出【相关证据】中真实对应的精确 `resource/text/...#Lstart-Lend`（可多行列出多个真实来源），禁止张冠李戴引用无关数据表文件，无 `{待填写}`。"
    )
    user = (
        f"【业务规则】{spec['name']}\n"
        f"【说明】{spec.get('description', '')}\n"
        f"【推荐出处锚点】{', '.join(matched_anchors[:5]) or best_anchor}\n"
        f"【冻结符号表】{json.dumps(sym_roster, ensure_ascii=False)}\n"
        f"【相关证据】{json.dumps(ev, ensure_ascii=False)[:18000]}"
    )
    md = _strip_code_fence(
        llm.chat(stage="stage2_rule", system=system, user=user, temperature=0.05, max_tokens=2560)
    )
    if "# 原始资料来源" not in md and best_anchor:
        md += f"\n\n# 原始资料来源\n{best_anchor}"
    md = _fix_rule_type_section(md)
    return md


def _fix_rule_type_section(md: str) -> str:
    """Normalize `# 规则类型` to one of 硬约束/软约束/提示 (LLMs sometimes paste a wikilink there)."""
    m = re.search(r"^#\s*规则类型\s*\n(.*?)(?=^#\s|\Z)", md, re.M | re.S)
    if not m:
        return md
    section = m.group(1).strip()
    if section in ("硬约束", "软约束", "提示"):
        return md
    value = "硬约束"
    if not any(ch in section for ch in ("[[", "]]")) and section:
        value = section.splitlines()[0].strip()[:12] or "硬约束"
        if any(word in value for word in ("建议", "参考", "提示", "软")):
            value = "软约束" if "软" in value else "提示"
        elif "硬" in value:
            value = "硬约束"
        else:
            value = "硬约束"
    return md[: m.start(1)] + value + "\n\n" + md[m.end(1):]


def _generate_metric(
    llm: SessionLLMClient,
    spec: dict[str, Any],
    chunk_by_id: dict[str, dict[str, Any]],
    sym_roster: dict[str, list[str]],
    schema_profile: dict[str, Any],
) -> str:
    ev = [chunk_by_id[cid] for cid in (spec.get("assigned_chunk_ids") or []) if cid in chunk_by_id][:5]
    if not ev:
        ev = _rank_relevant_chunks(spec, list(chunk_by_id.values()), top_k=5, prefer_business=False)
    q_tokens = _tokenize_for_match(f"{spec.get('name', '')} {spec.get('description', '')}")
    all_metrics = [
        {"file": ch.get("file"), **m}
        for ch in chunk_by_id.values()
        for m in (ch.get("metrics") or [])
        if isinstance(m, dict)
    ]
    all_metrics.sort(
        key=lambda m: len(q_tokens & _tokenize_for_match(f"{m.get('name', '')} {m.get('definition_or_formula', '')}")),
        reverse=True,
    )
    system = (
        "你是评估指标建模专家。严格按一级标题输出 Markdown："
        "`# 指标描述`、`# 计算公式`、`# 数据来源`、`# 维度与粒度`、`# 单位`、`# 更新频率`。\n"
        "所有 `[[...]]` 必须严格来自冻结符号表，数据字段必须来自真实表字段（若原文为业务参数请注明来源与取值规则），保留精确公式与阈值，无 `{待填写}`，直接输出 Markdown。"
    )
    user = (
        f"【评估指标】{spec['name']}（单位：{spec.get('unit', '无')}）\n"
        f"【说明】{spec.get('description', '')}\n"
        f"【冻结符号表】{json.dumps(sym_roster, ensure_ascii=False)}\n"
        f"【可用真实表名】{sorted((schema_profile.get('tables') or {}).keys())}\n"
        f"【原文指标参考】{json.dumps(all_metrics[:12], ensure_ascii=False)}\n"
        f"【相关业务与表结构证据】{json.dumps(ev, ensure_ascii=False)[:10000]}"
    )
    return _strip_code_fence(
        llm.chat(stage="stage2_metric", system=system, user=user, temperature=0.05, max_tokens=2048)
    )


def _repair_single_file(
    llm: SessionLLMClient,
    kind: str,
    rel_path: str,
    content: str,
    errors: list[dict[str, Any]],
    sym_roster: dict[str, list[str]],
    missing_items: list[dict[str, Any]] | None = None,
) -> str:
    system = (
        "你是模型文档修复专家。请根据确定的报错清单最小化修复 Markdown，保持原业务细节完全不丢失，"
        "所有 `[[...]]` 仅允许来自冻结符号表，输出修复后的完整 Markdown。"
    )
    extra_missing = ""
    if missing_items:
        extra_missing = (
            "\n\n【需要补充召回的原文遗漏条目（请自然并入 # 对象描述 并附精确行号）】\n"
            + json.dumps(missing_items[:20], ensure_ascii=False, indent=2)
        )
    user = (
        f"【文件】{rel_path}（类型：{kind}）\n"
        f"【必须修复的校验错误】\n{json.dumps(errors, ensure_ascii=False, indent=2)}\n\n"
        f"【冻结符号表】\n{json.dumps(sym_roster, ensure_ascii=False)}"
        f"{extra_missing}\n\n"
        f"【当前全文】\n{content}"
    )
    return llm.chat(stage="stage2_repair", system=system, user=user, temperature=0.0, max_tokens=6144)


def batch_generate_artifacts_concurrent(
    workspace: Path,
    *,
    llm: SessionLLMClient,
    blueprint: dict[str, Any],
    symbol_table: dict[str, Any],
    schema_profile: dict[str, Any],
    max_workers: int = 12,
    on_progress_flush: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Concurrently generate all Stage 2 artifacts under Rail write-scope enforcement."""
    t0 = time.perf_counter()
    ws = Path(workspace).resolve()

    manifest_path = ws / "resource" / "corpus_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.is_file() else {}
    doc_line_counts = {str(d["file"]): int(d.get("line_count") or 1) for d in manifest.get("documents") or []}
    default_anchor = ""
    if manifest.get("documents"):
        biz_docs = [d for d in manifest["documents"] if "/business/" in str(d.get("file") or "")]
        d0 = biz_docs[0] if biz_docs else manifest["documents"][0]
        default_anchor = f"{d0['file']}#L1-L{min(int(d0.get('line_count') or 1), 20)}"

    stage1_path = ws / ".modeling-state" / "stage1_map.json"
    in_scope_chunks: list[dict[str, Any]] = []
    if stage1_path.is_file():
        s1 = json.loads(stage1_path.read_text(encoding="utf-8"))
        in_scope_chunks = [c for c in (s1.get("chunks") or []) if c.get("scope") != "excluded"]
    chunk_by_id = {c["chunk_id"]: c for c in in_scope_chunks if c.get("chunk_id")}

    cards_path = ws / ".modeling-state" / "parameter_cards.json"
    parameter_cards: list[dict[str, Any]] = (
        json.loads(cards_path.read_text(encoding="utf-8")) if cards_path.is_file() else []
    )

    allowed_symbols = set((symbol_table.get("symbols") or {}).keys())
    table_columns = symbol_table.get("table_columns") or {
        t: [c["name"] for c in meta.get("columns", [])]
        for t, meta in (schema_profile.get("tables") or {}).items()
    }
    sym_roster = {
        k: list((symbol_table.get("by_kind") or {}).get(k) or [])
        for k in ("object", "operation", "rule", "metric")
    }

    tables_dict = schema_profile.get("tables") or {}
    norm_objects = []
    for o in blueprint.get("objects") or []:
        item = {"name": o} if isinstance(o, str) else (dict(o) if isinstance(o, dict) else None)
        if not item:
            continue
        item["name"] = sanitize_artifact_name(str(item.get("name") or ""))
        if not item["name"]:
            continue
        # Older blueprints often omit data_source; match the object name against real tables so
        # physical-table objects always go through the deterministic 7-column renderer.
        resolved_table = resolve_table_data_source(item, tables_dict)
        if resolved_table:
            item["data_source"] = resolved_table
        norm_objects.append(item)
    for key in ("operations", "rules", "metrics"):
        cleaned = []
        for x in blueprint.get(key) or []:
            item = {"name": x} if isinstance(x, str) else (dict(x) if isinstance(x, dict) else None)
            if not item:
                continue
            item["name"] = sanitize_artifact_name(str(item.get("name") or ""))
            if item["name"]:
                cleaned.append(item)
        if key == "operations":
            norm_ops = cleaned
        elif key == "rules":
            norm_rules = cleaned
        else:
            norm_metrics = cleaned


    # Ensure 0 orphaned business in_scope chunks by assigning unassigned chunks to best-matching concept objects
    pure_objs = [o for o in norm_objects if o.get("data_source") not in tables_dict]
    has_physical_objs = any(o.get("data_source") in tables_dict for o in norm_objects)
    assigned_all: set[str] = set()
    for o in pure_objs:
        assigned_all.update(o.get("assigned_chunk_ids") or [])
    orphan_chunks = [c["chunk_id"] for c in in_scope_chunks if c["chunk_id"] not in assigned_all]
    if orphan_chunks and pure_objs:
        obj_tokens = [
            (o, _tokenize_for_match(f"{o.get('name', '')} {o.get('description', '')}"))
            for o in pure_objs
        ]
        for i, cid in enumerate(orphan_chunks):
            ch = chunk_by_id.get(cid) or {}
            # Schema chunks are already represented by physical-table objects; don't pollute unrelated business concepts
            if has_physical_objs and "/schema/" in str(ch.get("file") or ""):
                continue
            c_tokens = _tokenize_for_match(_chunk_text_blob(ch))
            scored = sorted(
                ((len(c_tokens & o_tok), -idx, o) for idx, (o, o_tok) in enumerate(obj_tokens)),
                key=lambda x: (x[0], x[1]),
                reverse=True,
            )
            target = scored[0][2] if scored and scored[0][0] > 0 else pure_objs[i % len(pure_objs)]
            target.setdefault("assigned_chunk_ids", []).append(cid)

    table_to_obj = {
        str(o["data_source"]): str(o["name"])
        for o in norm_objects
        if o.get("data_source") in tables_dict
    }

    tasks: list[tuple[str, dict[str, Any]]] = (
        [("object", o) for o in norm_objects]
        + [("operation", op) for op in norm_ops]
        + [("rule", r) for r in norm_rules]
        + [("metric", m) for m in norm_metrics]
    )
    if not tasks:
        return {"ok": False, "error": "蓝图中没有可生成的业务对象、规则、操作或指标。"}

    by_kind: dict[str, dict[str, int]] = {
        "object": {"done": 0, "total": len(norm_objects)},
        "operation": {"done": 0, "total": len(norm_ops)},
        "rule": {"done": 0, "total": len(norm_rules)},
        "metric": {"done": 0, "total": len(norm_metrics)},
    }
    workers = max(1, min(int(max_workers), len(tasks), 12))
    lock = threading.Lock()
    generated_files: list[str] = []
    instant_repaired = 0
    blocked_files: list[str] = []

    update_progress(
        ws,
        phase="stage2_generate",
        label="正在生成知识内容",
        done=0,
        total=len(tasks),
        detail=f"共 {len(tasks)} 份知识文件，{workers} 路并行生成中",
        running=True,
        started_at=t0,
        concurrency=workers,
        by_kind=by_kind,
    )

    def _worker(kind: str, spec: dict[str, Any]) -> tuple[str, str, bool, bool]:
        rel = f"ontology/{kind}/{spec['name']}.md"
        allowed, norm_rel, reason = is_workspace_writable_path(ws, rel)
        if not allowed:
            record_blocked_write(ws, "modeling_batch_generate_artifacts", norm_rel, reason)
            return kind, norm_rel, False, True

        if kind == "object" and spec.get("data_source") in tables_dict:
            md = _generate_physical_object(llm, spec, schema_profile, table_to_obj, sym_roster)
        elif kind == "object":
            md = _generate_concept_object(llm, spec, chunk_by_id, parameter_cards, sym_roster, table_to_obj)
        elif kind == "operation":
            md = _generate_operation(llm, spec, chunk_by_id, sym_roster, schema_profile)
        elif kind == "rule":
            md = _generate_rule(llm, spec, chunk_by_id, sym_roster, default_anchor)
        else:
            md = _generate_metric(llm, spec, chunk_by_id, sym_roster, schema_profile)

        md = _clamp_line_anchors(_sanitize_wikilinks(_strip_code_fence(md), allowed_symbols), doc_line_counts)
        dest = (ws / norm_rel).resolve()
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(md + "\n", encoding="utf-8")

        issues = check_single_artifact(
            ws,
            kind,
            dest,
            allowed_symbols=allowed_symbols,
            table_columns=table_columns,
            doc_line_counts=doc_line_counts,
        )
        errors = [x for x in issues if x.get("severity") == "error"]
        repaired = False
        if errors:
            fixed = _repair_single_file(llm, kind, norm_rel, md, errors, sym_roster)
            fixed = _clamp_line_anchors(
                _sanitize_wikilinks(_strip_code_fence(fixed), allowed_symbols), doc_line_counts
            )
            dest.write_text(fixed + "\n", encoding="utf-8")
            repaired = True
        return kind, norm_rel, repaired, False

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = [pool.submit(_worker, kind, spec) for kind, spec in tasks]
        for fut in as_completed(futs):
            kind, norm_rel, rep, blocked = fut.result()
            with lock:
                if blocked:
                    blocked_files.append(norm_rel)
                else:
                    generated_files.append(norm_rel)
                    by_kind[kind]["done"] += 1
                    if rep:
                        instant_repaired += 1
                done_n = len(generated_files) + len(blocked_files)
                update_progress(
                    ws,
                    phase="stage2_generate",
                    label="正在生成知识内容",
                    done=done_n,
                    total=len(tasks),
                    detail=f"已生成 {len(generated_files)}/{len(tasks)} 份 · 最新：{Path(norm_rel).stem}",
                    running=done_n < len(tasks),
                    started_at=t0,
                    concurrency=workers,
                    by_kind={k: dict(v) for k, v in by_kind.items()},
                )
                if on_progress_flush and (done_n % 4 == 0 or done_n == len(tasks)):
                    try:
                        on_progress_flush()
                    except Exception:
                        pass

    usage = llm.summary()
    merge_run_summary(ws, "stage2_generate", usage)
    update_progress(
        ws,
        phase="stage2_done",
        label="知识生成完成",
        done=len(generated_files),
        total=len(tasks),
        detail=f"共生成 {len(generated_files)} 份文件（即时修正 {instant_repaired} 份）",
        running=False,
        started_at=t0,
        concurrency=workers,
        by_kind={k: dict(v) for k, v in by_kind.items()},
    )
    return {
        "ok": len(blocked_files) == 0,
        "elapsed_s": round(time.perf_counter() - t0, 2),
        "generated_count": len(generated_files),
        "instant_repaired": instant_repaired,
        "blocked_files": blocked_files,
        "by_kind": by_kind,
        "files": sorted(generated_files),
        "llm_usage": usage,
    }


# ---------------------------------------------------------------------------
# Stage 3: Stage 1 Recall Reconciliation & Bounded Concurrent Self-Heal
# ---------------------------------------------------------------------------


def reconcile_stage1_inventory(workspace: Path) -> dict[str, Any]:
    """Check whether concrete business items extracted in Stage 1 Map appear in generated ontology/."""
    ws = Path(workspace).resolve()
    s1_path = ws / ".modeling-state" / "stage1_map.json"
    if not s1_path.is_file():
        return {"available": False, "expected_items": 0, "covered_items": 0, "coverage_rate": 1.0, "missing_items": []}

    s1 = json.loads(s1_path.read_text(encoding="utf-8"))
    in_scope = [c for c in (s1.get("chunks") or []) if c.get("scope") != "excluded"]
    onto_text = "\n".join(
        p.read_text(encoding="utf-8", errors="ignore")
        for kind in ("object", "operation", "rule", "metric")
        for p in ((ws / "ontology" / kind).glob("*.md") if (ws / "ontology" / kind).is_dir() else [])
    )

    expected: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    seen: set[str] = set()
    for ch in in_scope:
        for it in ch.get("items") or []:
            if not isinstance(it, dict):
                continue
            nm = str(it.get("name") or it.get("title") or "").strip()
            if len(nm) < 2 or nm in _NON_ENTITY_HEADINGS or nm in seen:
                continue
            seen.add(nm)
            rec = {
                "name": nm,
                "file": ch["file"],
                "lines": f"L{it.get('start_line', ch.get('chunk_start_line', 1))}-L{it.get('end_line', ch.get('chunk_end_line', 1))}",
                "chunk_id": ch.get("chunk_id", ""),
            }
            expected.append(rec)
            if nm not in onto_text:
                missing.append(rec)

    total = len(expected)
    covered = total - len(missing)
    return {
        "available": True,
        "expected_items": total,
        "covered_items": covered,
        "coverage_rate": round(covered / total, 4) if total else 1.0,
        "missing_items": missing,
    }


def batch_heal_artifacts_concurrent(
    workspace: Path,
    *,
    llm: SessionLLMClient,
    target_files: list[str],
    issues: list[dict[str, Any]],
    symbol_table: dict[str, Any],
    missing_items: list[dict[str, Any]] | None = None,
    max_workers: int = 12,
) -> dict[str, Any]:
    """Concurrently repair whitelisted failing files during Stage 3 Bounded Self-Heal."""
    t0 = time.perf_counter()
    ws = Path(workspace).resolve()

    manifest_path = ws / "resource" / "corpus_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.is_file() else {}
    doc_line_counts = {str(d["file"]): int(d.get("line_count") or 1) for d in manifest.get("documents") or []}
    allowed_symbols = set((symbol_table.get("symbols") or {}).keys())
    sym_roster = {
        k: list((symbol_table.get("by_kind") or {}).get(k) or [])
        for k in ("object", "operation", "rule", "metric")
    }

    issues_by_file: dict[str, list[dict[str, Any]]] = {}
    for iss in issues:
        f = str(iss.get("file") or "").lstrip("./")
        if f:
            issues_by_file.setdefault(f, []).append(iss)

    unique_targets = list(dict.fromkeys(str(f).lstrip("./") for f in target_files if str(f).strip()))
    if not unique_targets:
        return {"ok": True, "elapsed_s": 0.0, "healed_files": [], "diffs": [], "blocked_files": []}

    workers = max(1, min(int(max_workers), len(unique_targets), 12))
    lock = threading.Lock()
    healed_diffs: list[dict[str, str]] = []
    blocked_files: list[str] = []
    done_count = 0

    update_progress(
        ws,
        phase="stage3_heal",
        label="正在并行修复问题文件",
        done=0,
        total=len(unique_targets),
        detail=f"保护范围已锁定 {len(unique_targets)} 份问题文件，其余文件只读保护",
        running=True,
        started_at=t0,
        concurrency=workers,
    )

    def _heal_one(rel: str) -> tuple[str, str, str, bool]:
        allowed, norm_rel, reason = is_workspace_writable_path(ws, rel)
        if not allowed:
            record_blocked_write(ws, "modeling_batch_heal_artifacts", norm_rel, reason)
            return norm_rel, "", "", True
        dest = (ws / norm_rel).resolve()
        if not dest.is_file():
            return norm_rel, "", "", False
        old_text = dest.read_text(encoding="utf-8", errors="ignore")
        parts = Path(norm_rel).parts
        kind = parts[1] if len(parts) >= 3 and parts[0] == "ontology" else "object"
        file_issues = issues_by_file.get(norm_rel) or [
            {"severity": "error", "code": "HEAL", "file": norm_rel, "message": "修复格式规范与遗漏条目"}
        ]
        extra_missing = missing_items if (kind == "object" and missing_items) else None
        fixed = _repair_single_file(llm, kind, norm_rel, old_text, file_issues, sym_roster, extra_missing)
        fixed = _clamp_line_anchors(
            _sanitize_wikilinks(_strip_code_fence(fixed), allowed_symbols), doc_line_counts
        )
        new_text = fixed + "\n"
        dest.write_text(new_text, encoding="utf-8")
        return norm_rel, old_text, new_text, False

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = [pool.submit(_heal_one, rel) for rel in unique_targets]
        for fut in as_completed(futs):
            norm_rel, old_text, new_text, blocked = fut.result()
            with lock:
                done_count += 1
                if blocked:
                    blocked_files.append(norm_rel)
                elif new_text and new_text != old_text:
                    healed_diffs.append({"rel_path": norm_rel, "old_text": old_text, "new_text": new_text})
                update_progress(
                    ws,
                    phase="stage3_heal",
                    label="正在并行修复问题文件",
                    done=done_count,
                    total=len(unique_targets),
                    detail=f"已修复 {done_count}/{len(unique_targets)} 份 · {Path(norm_rel).name}",
                    running=done_count < len(unique_targets),
                    started_at=t0,
                    concurrency=workers,
                )

    usage = llm.summary()
    merge_run_summary(ws, "stage3_heal", usage)
    update_progress(
        ws,
        phase="stage3_heal_done",
        label="自动修复完成，待复查",
        done=len(unique_targets),
        total=len(unique_targets),
        detail=f"本次修改 {len(healed_diffs)} 份文件，未触碰任何已通过文件",
        running=False,
        started_at=t0,
        concurrency=workers,
    )
    return {
        "ok": len(blocked_files) == 0,
        "elapsed_s": round(time.perf_counter() - t0, 2),
        "healed_files": [d["rel_path"] for d in healed_diffs],
        "diffs": healed_diffs,
        "blocked_files": blocked_files,
        "llm_usage": usage,
    }
