"""Domain-Agnostic ABox Instance Layer: Concurrent Extraction, 2-Pass Disambiguation,
Provenance & FK Verification, and Read-Only SQLite Chinese-Bigram FTS5 (+ Optional Dense Vector RRF) Index.

Adheres strictly to the canonical metamodel:
  - TBox definitions stay clean in `ontology/{object,operation,rule,metric}/*.md`
  - Document-extracted instances live declaratively in `instances/{objects,relations}/*.jsonl`
  - Unified binding manifest in `mappings/object-data-mappings.json` (`external_table` | `package_instances`)
  - Zero hardcoded industry names & zero runtime-binding fields (`endpoint`/`token`/`secret`/`platform`)
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable, Mapping

import httpx

from jiuwenswarm.extensions.modeling_studio.backend.core.concurrent_ops import (
    _render_numbered_chunk,
    update_progress,
)
from jiuwenswarm.extensions.modeling_studio.backend.core.session_llm import (
    SessionLLMClient,
    extract_json_payload,
    merge_run_summary,
)

_FORBIDDEN_RUNTIME_BINDING_PARTS = frozenset({"endpoint", "token", "secret", "platform"})

_GENERIC_ITEM_SUFFIXES = (
    "业务",
    "服务",
    "平台",
    "系统",
    "产品",
    "方案",
    "模块",
    "功能",
    "工具",
    "项目",
)

ABOX_EXTRACT_SYSTEM = """你是知识建模 Stage 2 的结构化实例与关系抽取器。
根据给定的业务手册/清单文档片段，严格按固定字段格式抽取其中的具体业务条目（如产品/服务/项目/方案等）与适用业务场景，并建立两者之间的强类型关联关系。

严格规则：
1. 必须忠实于原文，严禁编造原文未提及的条目、数据、准入条件或条款。
2. `items`：抽取本片段中**实际介绍功能、适用场景、特点、准入条件或办理要点**的具体业务条目（忽略纯目录行和章节标题）。保留完整规范名称（原文有简称或别称时记入 `aliases`），`applicable_contexts` 与 `core_features` 尽量保留原文核心业务词以便检索。
3. `contexts`：抽取本片段明确对应的具体业务场景或客户痛点（保持具体可检索，避免空泛大词）。
4. `context_item_relations`：建立 `业务场景 -> 业务条目` 的强类型关系边：
   - `tier="primary"`：该场景下最核心、最直接解决痛点的首选条目（每个场景控制在 1-2 个真正主角，切忌泛滥）；
   - `tier="bundle"`：辅助配套、延伸联动或通道类条目；
   - `tier="exclude"`：若原文明确指出某条目不适用于该场景或仅限特定边界，标为 `exclude` 并写清 `rationale`。
5. `item_bundle_relations`：若原文明确提到两个条目搭配/联动使用，抽出组合边。
6. 若本片段是纯目录页、封面页或无实质条目信息，返回四个空数组。

只输出合法 JSON 对象：
{
  "items": [
    {
      "name": "规范条目名",
      "aliases": ["简称或别称"],
      "category": "所属条线或分类",
      "summary": "80-220字精炼说明定位与核心价值",
      "target_audience": ["适用客群或对象"],
      "applicable_contexts": ["具体适用场景1", "具体适用场景2"],
      "core_features": ["核心功能或亮点1", "核心功能或亮点2"],
      "entry_requirements": ["准入条件或门槛"],
      "implementation_notes": ["办理流程或落地要点"],
      "exclusions": ["不适用情形或排除边界"]
    }
  ],
  "contexts": [
    {
      "name": "具体业务场景名",
      "aliases": ["同义或口语表达"],
      "domain_segment": "所属细分领域或通用",
      "pain_points": ["核心痛点1", "核心痛点2"],
      "keywords": ["检索关键词1", "检索关键词2"]
    }
  ],
  "context_item_relations": [
    {
      "context": "必须对应 contexts 或明确业务场景名",
      "item": "必须对应 items 中的条目名",
      "tier": "primary|bundle|exclude",
      "rationale": "一句精准理由或边界说明"
    }
  ],
  "item_bundle_relations": [
    {
      "from_item": "主条目名",
      "to_item": "配套条目名",
      "condition": "什么情况下搭配使用"
    }
  ]
}"""

ITEM_ADJUDICATE_SYSTEM = """你是知识建模 Reduce 阶段的【条目实体消歧裁决器】。
输入是一组名称或词根相似的候选业务条目。你的职责是精准判断哪些属于重复/碎片、哪些是必须保留的独立条目。

严格裁决规则：
1. `merge_groups`（必须合并的 2 类情况）：
   - **纯同义/格式/后缀重复**：例如带引号与不带引号、多出“业务/服务/平台/系统”后缀的同一条目。选择最规范完整的一个作为 `canonical_id`，其余放进 `merge_ids`。
   - **从属功能碎片吸收**：若某条只是同一主条目下的单个子功能碎片（无独立定位），将其并入主条目。
2. `umbrella_dissolves`（总称拆解去重）：
   - 若某条只是一个高度笼统的通用大类词，且同簇中已经完整存在其全部具体细分条目，且该大类词本身无独立不可替代的功能，填入 `umbrella_dissolves`（指明 `umbrella_id` 与承接溯源的 `child_ids`）。
3. **严禁误并的独立兄弟条目（放入 `keep_distinct`）**：
   - 不同适用场景、行业、主体、期限、渠道或不同机构/竞品的独立条目**绝不可合并**！
   - 拿不准时宁可保留独立，严防误并。

只输出合法 JSON：
{
  "merge_groups": [
    {"canonical_id": "ITEM_...", "canonical_name": "最规范名称", "merge_ids": ["ITEM_..."], "reason": "一句话原因"}
  ],
  "umbrella_dissolves": [
    {"umbrella_id": "ITEM_...", "child_ids": ["ITEM_...", "ITEM_..."], "reason": "一句话原因"}
  ],
  "keep_distinct": [
    {"ids": ["ITEM_...", "ITEM_..."], "reason": "为何不能合并"}
  ]
}"""

CONTEXT_ADJUDICATE_SYSTEM = """你是知识建模 Reduce 阶段的【业务场景消歧裁决器】。
输入是一组名称或词根相似的候选业务场景。

严格裁决规则：
1. `merge_groups`：仅当两条场景表达的是**同一个业务痛点或同一类需求**（只是措辞略有差异）时合并，选表意最准确的一条为 `canonical_id`。
2. `keep_distinct`：若两条场景方向相反、适用对象不同或业务边界明显不同，**严禁合并**，记入 `keep_distinct`。

只输出合法 JSON：
{
  "merge_groups": [
    {"canonical_id": "CTX_...", "merge_ids": ["CTX_..."], "reason": "一句话原因"}
  ],
  "keep_distinct": [
    {"ids": ["CTX_...", "CTX_..."], "reason": "为何不能合并"}
  ]
}"""



def _safe_line_int(val: Any, default: int = 1) -> int:
    """Safely parse LLM line numbers such as 12, '12', 'L12', or 'L12-L20'."""
    if isinstance(val, int) and not isinstance(val, bool):
        return max(1, val)
    if val is None:
        return max(1, int(default))
    m = re.search(r"\d+", str(val))
    return max(1, int(m.group(0))) if m else max(1, int(default))


def validate_no_runtime_binding_data(value: Any) -> None:
    """Reject runtime-binding keys inside declarative package instances or mappings."""
    if isinstance(value, Mapping):
        for raw_key, item in value.items():
            key = str(raw_key or "").strip()
            separated = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", key)
            normalized = re.sub(r"[^a-z0-9]+", "_", separated.lower()).strip("_")
            parts = frozenset(p for p in normalized.split("_") if p)
            if normalized == "runtime_binding" or parts.intersection(_FORBIDDEN_RUNTIME_BINDING_PARTS):
                raise ValueError(f"Forbidden runtime binding field in model package: {key or '<empty>'}")
            validate_no_runtime_binding_data(item)
    elif isinstance(value, list):
        for item in value:
            validate_no_runtime_binding_data(item)


def _norm_key(name: str) -> str:
    s = re.sub(r"[\s\"'“”‘’《》【】\[\]()（）\-_/·、,，。:：;；]+", "", str(name or "").strip().lower())
    return s


def _strip_suffix_key(name: str) -> str:
    s = _norm_key(name)
    for suf in _GENERIC_ITEM_SUFFIXES:
        if len(s) > len(suf) + 1 and s.endswith(suf):
            s = s[: -len(suf)]
            break
    return s


def _make_stable_id(prefix: str, canonical_name: str) -> str:
    digest = hashlib.sha1(_norm_key(canonical_name).encode("utf-8")).hexdigest()[:8].upper()
    return f"{prefix}_{digest}"


def _dedup_str_list(values: list[Any], limit: int = 24) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for v in values or []:
        s = str(v or "").strip()
        if not s:
            continue
        k = _norm_key(s)
        if not k or k in seen:
            continue
        seen.add(k)
        out.append(s)
        if len(out) >= limit:
            break
    return out


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                rows.append(obj)
        except Exception:
            continue
    return rows


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    validate_no_runtime_binding_data(rows)
    text = "\n".join(json.dumps(r, ensure_ascii=False, sort_keys=False) for r in rows)
    path.write_text((text + "\n") if text else "", encoding="utf-8")


load_jsonl = _read_jsonl
save_jsonl = _write_jsonl


def tokenize_zh_bigram(text: str) -> str:
    """Deterministic Chinese-bigram + alphanumeric tokenizer for SQLite FTS5."""
    s = str(text or "").lower()
    tokens: list[str] = []
    for eng in re.findall(r"[a-z0-9][a-z0-9._#\-]*", s):
        if len(eng) >= 1:
            tokens.append(eng)
    for run in re.findall(r"[\u4e00-\u9fff]+", s):
        if len(run) == 1:
            tokens.append(run)
        else:
            for i in range(len(run) - 1):
                tokens.append(run[i : i + 2])
            if 2 <= len(run) <= 8:
                tokens.append(run)
    return " ".join(tokens)


def resolve_abox_schema_names(
    workspace: Path,
    *,
    item_type_name: str | None = None,
    context_type_name: str | None = None,
) -> dict[str, str]:
    """Resolve display names for ABox object/relation types from persisted schema or workspace signals."""
    schema_file = workspace / ".modeling-state" / "abox_schema.json"
    if schema_file.is_file() and not item_type_name and not context_type_name:
        try:
            saved = json.loads(schema_file.read_text(encoding="utf-8"))
            if isinstance(saved, dict) and saved.get("item_type") and saved.get("context_type"):
                return {
                    "item_type": str(saved["item_type"]),
                    "context_type": str(saved["context_type"]),
                    "context_item_rel": str(saved.get("context_item_rel") or "场景适用条目"),
                    "item_bundle_rel": str(saved.get("item_bundle_rel") or "条目配套组合"),
                }
        except Exception:
            pass

    inferred_item = (item_type_name or "").strip()
    inferred_ctx = (context_type_name or "").strip()

    if not inferred_item:
        corpus_route_file = workspace / ".modeling-state" / "corpus_route.json"
        catalog_titles = ""
        if corpus_route_file.is_file():
            try:
                cr = json.loads(corpus_route_file.read_text(encoding="utf-8"))
                docs = cr.get("documents") or []
                catalog_titles = " ".join(
                    str(d.get("file_name") or "")
                    for d in docs
                    if d.get("role") == "inline_catalog"
                )
            except Exception:
                catalog_titles = ""
        if "产品" in catalog_titles or "营销" in catalog_titles:
            inferred_item = "业务产品"
        elif "服务" in catalog_titles:
            inferred_item = "业务服务"
        elif "目录" in catalog_titles or "清单" in catalog_titles:
            inferred_item = "业务条目"
        else:
            inferred_item = "业务条目"

    if not inferred_ctx:
        inferred_ctx = "业务场景"

    schema = {
        "item_type": inferred_item,
        "context_type": inferred_ctx,
        "context_item_rel": f"{inferred_ctx}适用{inferred_item}",
        "item_bundle_rel": f"{inferred_item}配套组合",
    }
    schema_file.parent.mkdir(parents=True, exist_ok=True)
    schema_file.write_text(json.dumps(schema, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return schema


def _select_catalog_chunks(workspace: Path, *, include_all_if_none: bool = True) -> list[dict[str, Any]]:
    """Select corpus chunks belonging to `inline_catalog` docs (falling back to non-noise docs if requested)."""
    manifest_path = workspace / "resource" / "corpus_manifest.json"
    if not manifest_path.is_file():
        return []
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    all_chunks = list(manifest.get("chunks") or [])
    if not all_chunks:
        return []

    route_path = workspace / ".modeling-state" / "corpus_route.json"
    catalog_docs: set[str] = set()
    backbone_docs: set[str] = set()
    skip_docs: set[str] = set()

    def _collect_doc_names(entry: Any) -> set[str]:
        if isinstance(entry, str):
            val = entry.strip()
            return {val, Path(val).name} if val else set()
        if isinstance(entry, dict):
            out: set[str] = set()
            for k in ("file", "file_name", "text_file", "source_file"):
                val = str(entry.get(k) or "").strip()
                if val:
                    out.add(val)
                    out.add(Path(val).name)
            return out
        return set()

    if route_path.is_file():
        try:
            cr = json.loads(route_path.read_text(encoding="utf-8"))
            for d in cr.get("inline_catalog_docs") or []:
                catalog_docs.update(_collect_doc_names(d))
            for d in cr.get("global_backbone_docs") or []:
                backbone_docs.update(_collect_doc_names(d))
            for key in ("noise_docs", "entity_dossier_docs"):
                for d in cr.get(key) or []:
                    skip_docs.update(_collect_doc_names(d))
            for d in cr.get("documents") or []:
                if not isinstance(d, dict):
                    continue
                role = str(d.get("role") or "")
                names = _collect_doc_names(d)
                if role == "inline_catalog":
                    catalog_docs.update(names)
                elif role == "global_backbone":
                    backbone_docs.update(names)
                elif role in ("noise_or_reference", "entity_dossier_cluster"):
                    skip_docs.update(names)
        except Exception:
            pass

    def _chunk_matches(ch: dict[str, Any], target_set: set[str]) -> bool:
        f = str(ch.get("file") or "")
        src = str(ch.get("source_file") or "")
        return bool({f, Path(f).name, src, Path(src).name} & target_set)

    # Prefer business docs over raw DB schema docs for ABox business instance extraction
    non_schema_chunks = [ch for ch in all_chunks if "/schema/" not in str(ch.get("file") or "")]
    pool = non_schema_chunks if non_schema_chunks else all_chunks

    if catalog_docs:
        selected = [ch for ch in pool if _chunk_matches(ch, catalog_docs)]
        # Also include non-schema global_backbone product docs when total pool is compact (<= 25 chunks)
        if backbone_docs and len(pool) <= 25:
            seen_ids = {ch.get("chunk_id") for ch in selected}
            for ch in pool:
                if ch.get("chunk_id") not in seen_ids and _chunk_matches(ch, backbone_docs) and not _chunk_matches(ch, skip_docs):
                    selected.append(ch)
                    seen_ids.add(ch.get("chunk_id"))
        if selected:
            return selected

    if not include_all_if_none:
        return []
    return [ch for ch in pool if not _chunk_matches(ch, skip_docs)]


def _merge_provenance(existing: dict[str, Any] | None, new_anchor: dict[str, Any]) -> dict[str, Any]:
    anchors = list((existing or {}).get("anchors") or [])
    key = (
        str(new_anchor.get("file") or ""),
        _safe_line_int(new_anchor.get("line_start"), 1),
        _safe_line_int(new_anchor.get("line_end"), 1),
    )
    seen = {
        (str(a.get("file") or ""), _safe_line_int(a.get("line_start"), 1), _safe_line_int(a.get("line_end"), 1))
        for a in anchors
        if isinstance(a, dict)
    }
    if key[0] and key not in seen:
        anchors.append({"file": key[0], "line_start": key[1], "line_end": key[2]})
    return {"anchors": anchors[:30]}


def _reduce_raw_extractions(
    raw_results: list[tuple[dict[str, Any], dict[str, Any]]],
    schema: dict[str, str],
) -> dict[str, Any]:
    """Deterministic Stage 2 Reduce: merge duplicates by normalized name, assign stable IDs, wire FK edges."""
    item_by_key: dict[str, dict[str, Any]] = {}
    alias_to_item_key: dict[str, str] = {}
    ctx_by_key: dict[str, dict[str, Any]] = {}
    alias_to_ctx_key: dict[str, str] = {}

    raw_ctx_item_rels: list[tuple[dict[str, Any], dict[str, Any]]] = []
    raw_bundle_rels: list[tuple[dict[str, Any], dict[str, Any]]] = []

    for ch, payload in raw_results:
        anchor = {
            "file": str(ch.get("file") or ""),
            "line_start": _safe_line_int(ch.get("start_line") or ch.get("line_start"), 1),
            "line_end": _safe_line_int(ch.get("end_line") or ch.get("line_end") or ch.get("start_line"), 1),
        }
        for it in payload.get("items") or []:
            if not isinstance(it, dict):
                continue
            name = str(it.get("name") or "").strip()
            nk = _norm_key(name)
            if not nk or len(name) < 2:
                continue
            target_key = nk
            if target_key not in item_by_key:
                for al in it.get("aliases") or []:
                    ak = _norm_key(str(al))
                    if ak and ak in alias_to_item_key:
                        target_key = alias_to_item_key[ak]
                        break
            if target_key not in item_by_key:
                iid = _make_stable_id("ITM", name)
                item_by_key[target_key] = {
                    "instance_id": iid,
                    "name": name,
                    "aliases": _dedup_str_list(it.get("aliases") or []),
                    "category": str(it.get("category") or "").strip(),
                    "summary": str(it.get("summary") or "").strip(),
                    "target_audience": _dedup_str_list(it.get("target_audience") or []),
                    "applicable_contexts": _dedup_str_list(it.get("applicable_contexts") or []),
                    "core_features": _dedup_str_list(it.get("core_features") or []),
                    "entry_requirements": _dedup_str_list(it.get("entry_requirements") or []),
                    "implementation_notes": _dedup_str_list(it.get("implementation_notes") or []),
                    "exclusions": _dedup_str_list(it.get("exclusions") or []),
                    "provenance": _merge_provenance(None, anchor),
                }
            else:
                rec = item_by_key[target_key]
                if len(name) > len(rec["name"]) and _strip_suffix_key(name) == _strip_suffix_key(rec["name"]):
                    rec["aliases"] = _dedup_str_list([rec["name"], *rec["aliases"]])
                    rec["name"] = name
                elif name != rec["name"]:
                    rec["aliases"] = _dedup_str_list([*rec["aliases"], name])
                rec["aliases"] = _dedup_str_list([*rec["aliases"], *(it.get("aliases") or [])])
                if len(str(it.get("summary") or "")) > len(rec["summary"]):
                    rec["summary"] = str(it.get("summary") or "").strip()
                if not rec["category"] and it.get("category"):
                    rec["category"] = str(it.get("category") or "").strip()
                for lf in (
                    "target_audience",
                    "applicable_contexts",
                    "core_features",
                    "entry_requirements",
                    "implementation_notes",
                    "exclusions",
                ):
                    rec[lf] = _dedup_str_list([*rec[lf], *(it.get(lf) or [])])
                rec["provenance"] = _merge_provenance(rec.get("provenance"), anchor)
            alias_to_item_key[nk] = target_key
            for al in item_by_key[target_key]["aliases"]:
                ak = _norm_key(al)
                if ak:
                    alias_to_item_key.setdefault(ak, target_key)

        for cx in payload.get("contexts") or []:
            if not isinstance(cx, dict):
                continue
            cname = str(cx.get("name") or "").strip()
            ck = _norm_key(cname)
            if not ck or len(cname) < 2:
                continue
            if ck not in ctx_by_key:
                cid = _make_stable_id("CTX", cname)
                ctx_by_key[ck] = {
                    "instance_id": cid,
                    "name": cname,
                    "aliases": _dedup_str_list(cx.get("aliases") or []),
                    "domain_segment": str(cx.get("domain_segment") or "").strip(),
                    "pain_points": _dedup_str_list(cx.get("pain_points") or []),
                    "keywords": _dedup_str_list(cx.get("keywords") or []),
                    "provenance": _merge_provenance(None, anchor),
                }
            else:
                rec = ctx_by_key[ck]
                rec["aliases"] = _dedup_str_list([*rec["aliases"], *(cx.get("aliases") or [])])
                rec["pain_points"] = _dedup_str_list([*rec["pain_points"], *(cx.get("pain_points") or [])])
                rec["keywords"] = _dedup_str_list([*rec["keywords"], *(cx.get("keywords") or [])])
                rec["provenance"] = _merge_provenance(rec.get("provenance"), anchor)
            alias_to_ctx_key[ck] = ck
            for al in ctx_by_key[ck]["aliases"]:
                ak = _norm_key(al)
                if ak:
                    alias_to_ctx_key.setdefault(ak, ck)

        for rel in payload.get("context_item_relations") or []:
            if isinstance(rel, dict):
                raw_ctx_item_rels.append((rel, anchor))
        for brel in payload.get("item_bundle_relations") or []:
            if isinstance(brel, dict):
                raw_bundle_rels.append((brel, anchor))

    def _resolve_item_id(raw_name: str) -> str | None:
        k = _norm_key(raw_name)
        if not k:
            return None
        if k in alias_to_item_key:
            return item_by_key[alias_to_item_key[k]]["instance_id"]
        sk = _strip_suffix_key(raw_name)
        for ik, rec in item_by_key.items():
            if _strip_suffix_key(rec["name"]) == sk:
                return rec["instance_id"]
        return None

    def _resolve_or_create_ctx_id(raw_name: str, anchor: dict[str, Any]) -> str | None:
        cname = str(raw_name or "").strip()
        k = _norm_key(cname)
        if not k or len(cname) < 2:
            return None
        if k in alias_to_ctx_key:
            return ctx_by_key[alias_to_ctx_key[k]]["instance_id"]
        cid = _make_stable_id("CTX", cname)
        ctx_by_key[k] = {
            "instance_id": cid,
            "name": cname,
            "aliases": [],
            "domain_segment": "",
            "pain_points": [cname],
            "keywords": [cname],
            "provenance": _merge_provenance(None, anchor),
        }
        alias_to_ctx_key[k] = k
        return cid

    # Wire context -> item relations with deduplication & primary cardinality cap (<=3)
    tier_rank = {"primary": 3, "bundle": 2, "exclude": 1}
    ci_edge_map: dict[tuple[str, str], dict[str, Any]] = {}
    for rel, anchor in raw_ctx_item_rels:
        to_id = _resolve_item_id(str(rel.get("item") or rel.get("product") or ""))
        if not to_id:
            continue
        from_id = _resolve_or_create_ctx_id(str(rel.get("context") or rel.get("scenario") or ""), anchor)
        if not from_id:
            continue
        tier = str(rel.get("tier") or "bundle").strip().lower()
        if tier not in tier_rank:
            tier = "bundle"
        rationale = str(rel.get("rationale") or "").strip()
        ek = (from_id, to_id)
        if ek not in ci_edge_map:
            ci_edge_map[ek] = {
                "from_id": from_id,
                "to_id": to_id,
                "tier": tier,
                "rationale": rationale,
                "provenance": _merge_provenance(None, anchor),
            }
        else:
            existing = ci_edge_map[ek]
            if tier == "exclude" or tier_rank[tier] > tier_rank[existing["tier"]]:
                existing["tier"] = tier
            if len(rationale) > len(existing["rationale"]):
                existing["rationale"] = rationale
            existing["provenance"] = _merge_provenance(existing.get("provenance"), anchor)

    # Enforce <= 3 primary items per context
    by_ctx: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for edge in ci_edge_map.values():
        if edge["tier"] == "primary":
            by_ctx[edge["from_id"]].append(edge)
    for edges in by_ctx.values():
        if len(edges) > 3:
            edges.sort(key=lambda e: (-len((e.get("provenance") or {}).get("anchors") or []), e["to_id"]))
            for extra in edges[3:]:
                extra["tier"] = "bundle"

    # Wire item <-> item bundle relations
    bundle_map: dict[tuple[str, str], dict[str, Any]] = {}
    for brel, anchor in raw_bundle_rels:
        fid = _resolve_item_id(str(brel.get("from_item") or brel.get("from_product") or ""))
        tid = _resolve_item_id(str(brel.get("to_item") or brel.get("to_product") or ""))
        if not fid or not tid or fid == tid:
            continue
        cond = str(brel.get("condition") or "").strip()
        bk = (fid, tid)
        if bk not in bundle_map:
            bundle_map[bk] = {
                "from_id": fid,
                "to_id": tid,
                "condition": cond,
                "provenance": _merge_provenance(None, anchor),
            }
        else:
            existing = bundle_map[bk]
            if len(cond) > len(existing["condition"]):
                existing["condition"] = cond
            existing["provenance"] = _merge_provenance(existing.get("provenance"), anchor)

    items = sorted(item_by_key.values(), key=lambda r: (r.get("category") or "", r["name"]))
    contexts = sorted(ctx_by_key.values(), key=lambda r: r["name"])
    ci_rels = sorted(ci_edge_map.values(), key=lambda r: (r["from_id"], r["tier"], r["to_id"]))
    b_rels = sorted(bundle_map.values(), key=lambda r: (r["from_id"], r["to_id"]))

    return {
        "schema": schema,
        "items": items,
        "contexts": contexts,
        "context_item_relations": ci_rels,
        "item_bundle_relations": b_rels,
    }


def _bigrams(text: str) -> set[str]:
    s = _strip_suffix_key(text)
    if len(s) < 2:
        return {s} if s else set()
    return {s[i : i + 2] for i in range(len(s) - 1)}


def build_disambiguation_clusters(
    records: list[dict[str, Any]],
    *,
    max_cluster_size: int = 16,
    jaccard_threshold: float = 0.34,
) -> list[list[dict[str, Any]]]:
    """Deterministic blocking: group potentially duplicate entities using substring/root & bigram Jaccard."""
    n = len(records)
    if n < 2:
        return []
    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    keys = [_strip_suffix_key(r.get("name", "")) for r in records]
    bgs = [_bigrams(r.get("name", "")) for r in records]
    inv: dict[str, list[int]] = defaultdict(list)
    for idx, bg in enumerate(bgs):
        for g in bg:
            inv[g].append(idx)

    checked_pairs: set[tuple[int, int]] = set()
    for bucket in inv.values():
        if len(bucket) > 60:
            continue
        for i_pos in range(len(bucket)):
            i = bucket[i_pos]
            for j_pos in range(i_pos + 1, len(bucket)):
                j = bucket[j_pos]
                pair = (i, j) if i < j else (j, i)
                if pair in checked_pairs:
                    continue
                checked_pairs.add(pair)
                ki, kj = keys[i], keys[j]
                if not ki or not kj:
                    continue
                shorter, longer = (ki, kj) if len(ki) <= len(kj) else (kj, ki)
                if len(shorter) >= 2 and shorter in longer:
                    union(i, j)
                    continue
                bi, bj = bgs[i], bgs[j]
                inter = len(bi & bj)
                if inter == 0:
                    continue
                jacc = inter / max(len(bi | bj), 1)
                if jacc >= jaccard_threshold:
                    union(i, j)

    groups: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for idx, rec in enumerate(records):
        groups[find(idx)].append(rec)

    clusters: list[list[dict[str, Any]]] = []
    for members in groups.values():
        if len(members) < 2:
            continue
        members.sort(key=lambda r: r.get("name", ""))
        for start in range(0, len(members), max_cluster_size):
            chunk = members[start : start + max_cluster_size]
            if len(chunk) >= 2:
                clusters.append(chunk)
    return clusters


def apply_disambiguation_decisions(
    *,
    items: list[dict[str, Any]],
    contexts: list[dict[str, Any]],
    ci_rels: list[dict[str, Any]],
    b_rels: list[dict[str, Any]],
    item_decisions: list[dict[str, Any]],
    context_decisions: list[dict[str, Any]],
) -> dict[str, Any]:
    """Losslessly apply LLM merge/umbrella decisions and rewire all relation edges & provenance."""
    item_map = {r["instance_id"]: dict(r) for r in items}
    ctx_map = {r["instance_id"]: dict(r) for r in contexts}
    item_redirect: dict[str, list[str]] = {}
    ctx_redirect: dict[str, str] = {}

    merged_items = 0
    dissolved_umbrellas = 0
    merged_contexts = 0

    for dec in item_decisions:
        for mg in dec.get("merge_groups") or []:
            cid = str(mg.get("canonical_id") or "")
            if cid not in item_map:
                continue
            canon = item_map[cid]
            cname = str(mg.get("canonical_name") or "").strip()
            if cname and cname != canon["name"]:
                canon["aliases"] = _dedup_str_list([canon["name"], *canon.get("aliases", [])])
                canon["name"] = cname
            for mid in mg.get("merge_ids") or []:
                mid = str(mid)
                if mid == cid or mid not in item_map:
                    continue
                src = item_map.pop(mid)
                item_redirect[mid] = [cid]
                merged_items += 1
                canon["aliases"] = _dedup_str_list([*canon.get("aliases", []), src["name"], *src.get("aliases", [])])
                if len(str(src.get("summary") or "")) > len(str(canon.get("summary") or "")):
                    canon["summary"] = src["summary"]
                for lf in (
                    "target_audience",
                    "applicable_contexts",
                    "core_features",
                    "entry_requirements",
                    "implementation_notes",
                    "exclusions",
                ):
                    canon[lf] = _dedup_str_list([*(canon.get(lf) or []), *(src.get(lf) or [])])
                for a in (src.get("provenance") or {}).get("anchors") or []:
                    canon["provenance"] = _merge_provenance(canon.get("provenance"), a)

        for umb in dec.get("umbrella_dissolves") or []:
            uid = str(umb.get("umbrella_id") or "")
            cids = [str(x) for x in (umb.get("child_ids") or []) if str(x) in item_map and str(x) != uid]
            if uid in item_map and cids:
                src = item_map.pop(uid)
                item_redirect[uid] = cids
                dissolved_umbrellas += 1
                for tid in cids:
                    for a in (src.get("provenance") or {}).get("anchors") or []:
                        item_map[tid]["provenance"] = _merge_provenance(item_map[tid].get("provenance"), a)

    for dec in context_decisions:
        for mg in dec.get("merge_groups") or []:
            cid = str(mg.get("canonical_id") or "")
            if cid not in ctx_map:
                continue
            canon = ctx_map[cid]
            for mid in mg.get("merge_ids") or []:
                mid = str(mid)
                if mid == cid or mid not in ctx_map:
                    continue
                src = ctx_map.pop(mid)
                ctx_redirect[mid] = cid
                merged_contexts += 1
                canon["aliases"] = _dedup_str_list([*canon.get("aliases", []), src["name"], *src.get("aliases", [])])
                canon["pain_points"] = _dedup_str_list([*canon.get("pain_points", []), *src.get("pain_points", [])])
                canon["keywords"] = _dedup_str_list([*canon.get("keywords", []), *src.get("keywords", [])])
                for a in (src.get("provenance") or {}).get("anchors") or []:
                    canon["provenance"] = _merge_provenance(canon.get("provenance"), a)

    def _resolve_item_targets(iid: str) -> list[str]:
        seen: set[str] = set()
        queue = [iid]
        out: list[str] = []
        while queue:
            cur = queue.pop(0)
            if cur in seen:
                continue
            seen.add(cur)
            if cur in item_map:
                out.append(cur)
            elif cur in item_redirect:
                queue.extend(item_redirect[cur])
        return out

    def _resolve_ctx_target(cid: str) -> str | None:
        seen: set[str] = set()
        cur = cid
        while cur in ctx_redirect and cur not in seen:
            seen.add(cur)
            cur = ctx_redirect[cur]
        return cur if cur in ctx_map else None

    tier_rank = {"primary": 3, "bundle": 2, "exclude": 1}
    new_ci: dict[tuple[str, str], dict[str, Any]] = {}
    for rel in ci_rels:
        nf = _resolve_ctx_target(str(rel.get("from_id") or ""))
        if not nf:
            continue
        for nt in _resolve_item_targets(str(rel.get("to_id") or "")):
            ek = (nf, nt)
            tier = str(rel.get("tier") or "bundle")
            if ek not in new_ci:
                new_ci[ek] = {
                    "from_id": nf,
                    "to_id": nt,
                    "tier": tier,
                    "rationale": str(rel.get("rationale") or ""),
                    "provenance": dict(rel.get("provenance") or {"anchors": []}),
                }
            else:
                ex = new_ci[ek]
                if tier == "exclude" or tier_rank.get(tier, 0) > tier_rank.get(ex["tier"], 0):
                    ex["tier"] = tier
                if len(str(rel.get("rationale") or "")) > len(ex["rationale"]):
                    ex["rationale"] = str(rel.get("rationale") or "")
                for a in (rel.get("provenance") or {}).get("anchors") or []:
                    ex["provenance"] = _merge_provenance(ex.get("provenance"), a)

    new_b: dict[tuple[str, str], dict[str, Any]] = {}
    for rel in b_rels:
        for nf in _resolve_item_targets(str(rel.get("from_id") or "")):
            for nt in _resolve_item_targets(str(rel.get("to_id") or "")):
                if nf == nt:
                    continue
                bk = (nf, nt)
                if bk not in new_b:
                    new_b[bk] = {
                        "from_id": nf,
                        "to_id": nt,
                        "condition": str(rel.get("condition") or ""),
                        "provenance": dict(rel.get("provenance") or {"anchors": []}),
                    }
                else:
                    for a in (rel.get("provenance") or {}).get("anchors") or []:
                        new_b[bk]["provenance"] = _merge_provenance(new_b[bk].get("provenance"), a)

    return {
        "items": sorted(item_map.values(), key=lambda r: (r.get("category") or "", r["name"])),
        "contexts": sorted(ctx_map.values(), key=lambda r: r["name"]),
        "context_item_relations": sorted(new_ci.values(), key=lambda r: (r["from_id"], r["tier"], r["to_id"])),
        "item_bundle_relations": sorted(new_b.values(), key=lambda r: (r["from_id"], r["to_id"])),
        "stats": {
            "merged_items": merged_items,
            "dissolved_umbrellas": dissolved_umbrellas,
            "merged_contexts": merged_contexts,
        },
    }


_EMBED_PROBE_CACHE: dict[tuple[str, str], bool] = {}
_EMBED_PROBE_LOCK = threading.Lock()


def _resolve_embedder_config(session_id: str | None = None) -> tuple[str, str, str] | None:
    """Resolve OpenAI-compatible embedding config from explicit env or active session OpenAI endpoint.

    Returns None gracefully (falling back to 3-column FTS5) when disabled, unconfigured, or unsupported.
    """
    model = (
        os.environ.get("EMBED_MODEL_NAME")
        or os.environ.get("EMBED_MODEL")
        or os.environ.get("MODELING_EMBED_MODEL")
        or "text-embedding-v3"
    ).strip()

    api_key = (os.environ.get("EMBED_API_KEY") or os.environ.get("MODELING_EMBED_API_KEY") or "").strip()
    api_base = (os.environ.get("EMBED_API_BASE") or os.environ.get("MODELING_EMBED_API_BASE") or "").strip()
    if api_key and api_base:
        if api_key.startswith("${") or api_key.lower() in {"your-api-key", "changeme", "sk-placeholder"}:
            return None
        return api_base.rstrip("/"), api_key, model

    if os.environ.get("MODELING_DISABLE_AUTO_EMBED", "").strip().lower() in {"1", "true", "yes"}:
        return None

    try:
        from .session_llm import resolve_session_model_config

        cfg = resolve_session_model_config(session_id)
        if (
            cfg.api_base
            and cfg.api_key
            and cfg.client_provider.lower() != "anthropic"
            and "/anthropic" not in cfg.api_base.lower()
        ):
            cache_key = (cfg.api_base.rstrip("/"), model)
            with _EMBED_PROBE_LOCK:
                probed = _EMBED_PROBE_CACHE.get(cache_key)
            if probed is False:
                return None
            if probed is None:
                try:
                    vecs = _embed_texts_batch(
                        ["probe"],
                        api_base=cfg.api_base.rstrip("/"),
                        api_key=cfg.api_key,
                        model=model,
                        timeout_s=12.0,
                        retries=0,
                    )
                    ok = bool(vecs and len(vecs[0]) >= 32)
                except Exception:
                    ok = False
                with _EMBED_PROBE_LOCK:
                    _EMBED_PROBE_CACHE[cache_key] = ok
                if not ok:
                    return None
            return cfg.api_base.rstrip("/"), cfg.api_key, model
    except Exception:
        return None
    return None


def _embed_texts_batch(
    texts: list[str],
    *,
    api_base: str,
    api_key: str,
    model: str,
    timeout_s: float = 30.0,
    retries: int = 3,
) -> list[list[float]]:
    url = api_base if api_base.endswith("/embeddings") else f"{api_base}/embeddings"
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    out: list[list[float]] = []
    batch_size = 10
    with httpx.Client(timeout=timeout_s, trust_env=False) as client:
        for i in range(0, len(texts), batch_size):
            batch = [(t[:2000] if t and t.strip() else " ") for t in texts[i : i + batch_size]]
            last_err: Exception | None = None
            for attempt in range(retries + 1):
                try:
                    resp = client.post(url, headers=headers, json={"model": model, "input": batch})
                    if resp.status_code in (429, 500, 502, 503, 504):
                        raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:160]}")
                    resp.raise_for_status()
                    data = resp.json()
                    items = sorted(data.get("data") or [], key=lambda x: int(x.get("index", 0)))
                    if len(items) != len(batch):
                        raise RuntimeError(f"Embedding count mismatch: {len(items)} != {len(batch)}")
                    out.extend([list(map(float, item["embedding"])) for item in items])
                    last_err = None
                    break
                except Exception as exc:
                    last_err = exc
                    if attempt < retries:
                        time.sleep(min(1.5 * (2**attempt), 10.0))
            if last_err is not None:
                raise last_err
    return out


def _cosine_sim(a: list[float], b: list[float]) -> float:
    if not a or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na <= 1e-12 or nb <= 1e-12:
        return 0.0
    return dot / (na * nb)


def materialize_abox_index(
    workspace: Path,
    schema: dict[str, str] | None = None,
    *,
    session_id: str | None = None,
) -> dict[str, Any]:
    """Build read-only SQLite + Chinese-Bigram FTS5 (+ optional dense vector cache) index from instances/*.jsonl."""
    t0 = time.perf_counter()
    ws = Path(workspace).resolve()
    sch = schema or resolve_abox_schema_names(ws)
    item_type = sch["item_type"]
    ctx_type = sch["context_type"]
    ci_rel_type = sch["context_item_rel"]
    b_rel_type = sch["item_bundle_rel"]

    obj_dir = ws / "instances" / "objects"
    rel_dir = ws / "instances" / "relations"
    items = _read_jsonl(obj_dir / f"{item_type}.jsonl")
    contexts = _read_jsonl(obj_dir / f"{ctx_type}.jsonl")
    ci_rels = _read_jsonl(rel_dir / f"{ci_rel_type}.jsonl")
    b_rels = _read_jsonl(rel_dir / f"{b_rel_type}.jsonl")

    index_path = ws / ".modeling-state" / "abox_index.sqlite"
    index_path.parent.mkdir(parents=True, exist_ok=True)

    # Preserve existing cached embeddings across rebuilds (0 extra embed API calls for unchanged texts)
    cached_vectors: dict[str, tuple[str, str]] = {}
    if index_path.is_file():
        try:
            old_conn = sqlite3.connect(str(index_path))
            for row in old_conn.execute("SELECT instance_id, text_hash, vec_json FROM object_vectors").fetchall():
                cached_vectors[str(row[0])] = (str(row[1]), str(row[2]))
            old_conn.close()
        except Exception:
            cached_vectors = {}

    tmp_path = index_path.with_suffix(".sqlite.tmp")
    if tmp_path.exists():
        tmp_path.unlink()

    conn = sqlite3.connect(str(tmp_path))
    try:
        conn.executescript(
            """
            CREATE TABLE abox_meta (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE objects (
                object_type TEXT NOT NULL,
                instance_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                aliases_json TEXT NOT NULL,
                body_json TEXT NOT NULL,
                search_text TEXT NOT NULL
            );
            CREATE TABLE relations (
                relation_type TEXT NOT NULL,
                from_id TEXT NOT NULL,
                to_id TEXT NOT NULL,
                tier TEXT NOT NULL DEFAULT '',
                detail TEXT NOT NULL DEFAULT '',
                body_json TEXT NOT NULL
            );
            CREATE INDEX idx_rel_from ON relations(relation_type, from_id);
            CREATE INDEX idx_rel_to ON relations(relation_type, to_id);
            CREATE VIRTUAL TABLE objects_fts USING fts5(
                instance_id UNINDEXED,
                object_type UNINDEXED,
                name_tokens,
                meta_tokens,
                body_tokens
            );
            CREATE TABLE object_vectors (
                instance_id TEXT PRIMARY KEY,
                object_type TEXT NOT NULL,
                text_hash TEXT NOT NULL,
                vec_json TEXT NOT NULL
            );
            """
        )
        for k, v in sch.items():
            conn.execute("INSERT INTO abox_meta(key, value) VALUES (?, ?)", (k, str(v)))

        to_embed: list[tuple[str, str, str, str]] = []
        for rec in items:
            iid = str(rec["instance_id"])
            name = str(rec.get("name") or "")
            aliases = list(rec.get("aliases") or [])
            meta_text = " ".join(
                p
                for p in [
                    str(rec.get("category") or ""),
                    " ".join(rec.get("target_audience") or []),
                    " ".join(rec.get("applicable_contexts") or []),
                ]
                if p
            )
            body_text = " ".join(
                p
                for p in [
                    str(rec.get("summary") or ""),
                    " ".join(rec.get("core_features") or []),
                    " ".join(rec.get("entry_requirements") or []),
                    " ".join(rec.get("implementation_notes") or []),
                    " ".join(rec.get("exclusions") or []),
                ]
                if p
            )
            search_text = " ".join(p for p in [name, " ".join(aliases), meta_text, body_text] if p)
            conn.execute(
                "INSERT OR REPLACE INTO objects VALUES (?, ?, ?, ?, ?, ?)",
                (
                    item_type,
                    iid,
                    name,
                    json.dumps(aliases, ensure_ascii=False),
                    json.dumps(rec, ensure_ascii=False),
                    search_text,
                ),
            )
            conn.execute(
                "INSERT INTO objects_fts(instance_id, object_type, name_tokens, meta_tokens, body_tokens) VALUES (?, ?, ?, ?, ?)",
                (
                    iid,
                    item_type,
                    tokenize_zh_bigram(f"{name} {' '.join(aliases)}"),
                    tokenize_zh_bigram(meta_text),
                    tokenize_zh_bigram(body_text),
                ),
            )
            th = hashlib.sha1(search_text.encode("utf-8")).hexdigest()[:16]
            to_embed.append((iid, item_type, th, search_text))

        for rec in contexts:
            cid = str(rec["instance_id"])
            name = str(rec.get("name") or "")
            aliases = list(rec.get("aliases") or [])
            meta_text = " ".join(
                p
                for p in [
                    str(rec.get("domain_segment") or ""),
                    " ".join(rec.get("keywords") or []),
                ]
                if p
            )
            body_text = " ".join(rec.get("pain_points") or [])
            search_text = " ".join(p for p in [name, " ".join(aliases), meta_text, body_text] if p)
            conn.execute(
                "INSERT OR REPLACE INTO objects VALUES (?, ?, ?, ?, ?, ?)",
                (
                    ctx_type,
                    cid,
                    name,
                    json.dumps(aliases, ensure_ascii=False),
                    json.dumps(rec, ensure_ascii=False),
                    search_text,
                ),
            )
            conn.execute(
                "INSERT INTO objects_fts(instance_id, object_type, name_tokens, meta_tokens, body_tokens) VALUES (?, ?, ?, ?, ?)",
                (
                    cid,
                    ctx_type,
                    tokenize_zh_bigram(f"{name} {' '.join(aliases)}"),
                    tokenize_zh_bigram(meta_text),
                    tokenize_zh_bigram(body_text),
                ),
            )
            th = hashlib.sha1(search_text.encode("utf-8")).hexdigest()[:16]
            to_embed.append((cid, ctx_type, th, search_text))

        for rel in ci_rels:
            conn.execute(
                "INSERT INTO relations VALUES (?, ?, ?, ?, ?, ?)",
                (
                    ci_rel_type,
                    str(rel["from_id"]),
                    str(rel["to_id"]),
                    str(rel.get("tier") or "bundle"),
                    str(rel.get("rationale") or ""),
                    json.dumps(rel, ensure_ascii=False),
                ),
            )
        for rel in b_rels:
            conn.execute(
                "INSERT INTO relations VALUES (?, ?, ?, ?, ?, ?)",
                (
                    b_rel_type,
                    str(rel["from_id"]),
                    str(rel["to_id"]),
                    "bundle",
                    str(rel.get("condition") or ""),
                    json.dumps(rel, ensure_ascii=False),
                ),
            )

        embed_cfg = _resolve_embedder_config(session_id)
        embed_calls = 0
        vector_count = 0
        if embed_cfg is not None and to_embed:
            api_base, api_key, embed_model = embed_cfg
            missing: list[tuple[str, str, str, str]] = []
            for iid, otype, th, stext in to_embed:
                cached = cached_vectors.get(iid)
                if cached and cached[0] == th:
                    conn.execute("INSERT OR REPLACE INTO object_vectors VALUES (?, ?, ?, ?)", (iid, otype, th, cached[1]))
                    vector_count += 1
                else:
                    missing.append((iid, otype, th, stext))
            if missing:
                try:
                    vecs = _embed_texts_batch(
                        [m[3] for m in missing],
                        api_base=api_base,
                        api_key=api_key,
                        model=embed_model,
                    )
                    embed_calls = (len(missing) + 9) // 10
                    for (iid, otype, th, _), vec in zip(missing, vecs):
                        conn.execute(
                            "INSERT OR REPLACE INTO object_vectors VALUES (?, ?, ?, ?)",
                            (iid, otype, th, json.dumps(vec)),
                        )
                        vector_count += 1
                except Exception:
                    # Gracefully degrade to pure FTS5 if embedder is unreachable
                    pass

        conn.commit()
    finally:
        conn.close()

    tmp_path.replace(index_path)
    return {
        "ok": True,
        "index_path": str(index_path),
        "items_count": len(items),
        "contexts_count": len(contexts),
        "context_item_relations_count": len(ci_rels),
        "item_bundle_relations_count": len(b_rels),
        "vector_count": vector_count,
        "embed_calls": embed_calls,
        "hybrid_mode": "fts5+dense_rrf" if vector_count > 0 else "fts5_bigram",
        "elapsed_s": round(time.perf_counter() - t0, 3),
    }


def verify_abox_workspace(workspace: Path) -> dict[str, Any]:
    """Read-only verification of declarative ABox instances, FK integrity, provenance & zero runtime-binding."""
    ws = Path(workspace).resolve()
    sch = resolve_abox_schema_names(ws)
    obj_dir = ws / "instances" / "objects"
    rel_dir = ws / "instances" / "relations"
    items_path = obj_dir / f"{sch['item_type']}.jsonl"
    ctx_path = obj_dir / f"{sch['context_type']}.jsonl"
    ci_path = rel_dir / f"{sch['context_item_rel']}.jsonl"
    b_path = rel_dir / f"{sch['item_bundle_rel']}.jsonl"

    if not items_path.is_file() and not ctx_path.is_file():
        return {"available": False, "ok": True, "issues": [], "counts": {}}

    items = _read_jsonl(items_path)
    contexts = _read_jsonl(ctx_path)
    ci_rels = _read_jsonl(ci_path)
    b_rels = _read_jsonl(b_path)

    issues: list[dict[str, str]] = []
    for label, rows in ((sch["item_type"], items), (sch["context_type"], contexts), (sch["context_item_rel"], ci_rels), (sch["item_bundle_rel"], b_rels)):
        try:
            validate_no_runtime_binding_data(rows)
        except ValueError as exc:
            issues.append({"severity": "error", "code": "ABOX_RUNTIME_BINDING", "file": f"instances/{label}", "message": str(exc)})

    item_ids = {str(r.get("instance_id") or "") for r in items if r.get("instance_id")}
    ctx_ids = {str(r.get("instance_id") or "") for r in contexts if r.get("instance_id")}

    for r in items:
        if not r.get("instance_id") or not r.get("name"):
            issues.append({"severity": "error", "code": "ABOX_MISSING_FIELD", "file": items_path.relative_to(ws).as_posix(), "message": "实例缺少 instance_id 或 name"})
        anchors = (r.get("provenance") or {}).get("anchors") or []
        if not anchors:
            issues.append({"severity": "warning", "code": "ABOX_MISSING_PROVENANCE", "file": items_path.relative_to(ws).as_posix(), "message": f"实例「{r.get('name')}」缺少原文行号出处"})

    dangling_fk = 0
    for rel in ci_rels:
        if str(rel.get("from_id") or "") not in ctx_ids or str(rel.get("to_id") or "") not in item_ids:
            dangling_fk += 1
    for rel in b_rels:
        if str(rel.get("from_id") or "") not in item_ids or str(rel.get("to_id") or "") not in item_ids:
            dangling_fk += 1
    if dangling_fk > 0:
        issues.append({
            "severity": "error",
            "code": "ABOX_DANGLING_FK",
            "file": rel_dir.relative_to(ws).as_posix(),
            "message": f"发现 {dangling_fk} 条实例关系指向不存在的对象 ID",
        })

    index_ok = (ws / ".modeling-state" / "abox_index.sqlite").is_file()
    if not index_ok:
        issues.append({
            "severity": "error",
            "code": "ABOX_MISSING_INDEX",
            "file": ".modeling-state/abox_index.sqlite",
            "message": "实例检索索引未生成",
        })

    err_count = sum(1 for i in issues if i["severity"] == "error")
    return {
        "available": True,
        "ok": err_count == 0,
        "error_count": err_count,
        "issues": issues,
        "counts": {
            "items": len(items),
            "contexts": len(contexts),
            "context_item_relations": len(ci_rels),
            "item_bundle_relations": len(b_rels),
        },
        "schema": sch,
    }


def extract_and_build_abox_concurrent(
    workspace: Path,
    *,
    session_id: str | None = None,
    llm: SessionLLMClient | None = None,
    concurrency: int = 8,
    disambiguate_passes: int = 2,
    item_type_name: str | None = None,
    context_type_name: str | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Full Stage 2 ABox pipeline: concurrent chunk extraction -> Reduce -> 2-pass disambiguation -> FTS5/RRF index."""
    t0 = time.perf_counter()
    ws = Path(workspace).resolve()
    schema = resolve_abox_schema_names(ws, item_type_name=item_type_name, context_type_name=context_type_name)
    chunks = _select_catalog_chunks(ws, include_all_if_none=True)
    if not chunks:
        return {"ok": False, "error": "工作区中未找到可用于抽取业务实例的文档切片。"}

    owns_llm = llm is None
    client = llm or SessionLLMClient.for_expert(session_id, 'model_architect', cancel_event=cancel_event)

    try:
        # 1. Concurrent chunk extraction
        done_count = 0
        done_lock = threading.Lock()
        update_progress(
            ws,
            phase="stage2_abox_extract",
            label="正在并行提取业务实例与场景关系",
            done=0,
            total=len(chunks),
            detail=f"共 {len(chunks)} 段正文（{concurrency} 路并行）",
            running=True,
            elapsed_s=0.0,
            concurrency=concurrency,
        )

        # Pre-load source text files once in memory for fast thread-safe slicing
        file_lines_cache: dict[str, list[str]] = {}
        for ch in chunks:
            rel_f = str(ch.get("file") or "")
            if rel_f and rel_f not in file_lines_cache:
                p = ws / rel_f
                file_lines_cache[rel_f] = p.read_text(encoding="utf-8", errors="ignore").splitlines() if p.is_file() else []

        failed_chunks = 0

        def _extract_range(rel_f: str, ls: int, le: int, depth: int = 0) -> list[tuple[dict[str, Any], dict[str, Any]]]:
            nonlocal failed_chunks
            sub_ch = {"file": rel_f, "start_line": ls, "end_line": le}
            body = _render_numbered_chunk(file_lines_cache.get(rel_f, []), ls, le)[:14000]
            prompt = (
                f"文档：{Path(rel_f).name}（第 {ls}-{le} 行）\n"
                f"请抽取本片段中的「{schema['item_type']}」与「{schema['context_type']}」实例及关联关系：\n\n{body}"
            )
            parsed: dict[str, Any] | None = None
            try:
                raw = client.chat(
                    stage="stage2_abox_extract",
                    system=ABOX_EXTRACT_SYSTEM,
                    user=prompt,
                    temperature=0.0,
                    max_tokens=8192,
                    json_mode=True,
                )
                candidate = extract_json_payload(raw)
                if isinstance(candidate, dict):
                    parsed = candidate
            except Exception:
                parsed = None

            if parsed is not None:
                return [(sub_ch, parsed)]

            # Adaptive split retry: if a dense chunk exceeded output budget or returned malformed JSON, split in half
            if depth < 2 and (le - ls) >= 24:
                mid = (ls + le) // 2
                return _extract_range(rel_f, ls, mid, depth + 1) + _extract_range(rel_f, mid + 1, le, depth + 1)

            with done_lock:
                failed_chunks += 1
            return [(sub_ch, {})]

        def _extract_chunk(ch: dict[str, Any]) -> list[tuple[dict[str, Any], dict[str, Any]]]:
            nonlocal done_count
            rel_f = str(ch.get("file") or "")
            ls = _safe_line_int(ch.get("start_line") or ch.get("line_start"), 1)
            le = _safe_line_int(ch.get("end_line") or ch.get("line_end"), ls)
            sub_results = _extract_range(rel_f, ls, le, depth=0)
            with done_lock:
                done_count += 1
                update_progress(
                    ws,
                    phase="stage2_abox_extract",
                    label="正在并行提取业务实例与场景关系",
                    done=done_count,
                    total=len(chunks),
                    detail=f"已完成 {done_count}/{len(chunks)} 段",
                    running=True,
                    elapsed_s=round(time.perf_counter() - t0, 1),
                    concurrency=concurrency,
                )
            return sub_results

        raw_results: list[tuple[dict[str, Any], dict[str, Any]]] = []
        workers = max(1, min(int(concurrency), len(chunks), 12))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [pool.submit(_extract_chunk, ch) for ch in chunks]
            for fut in as_completed(futs):
                raw_results.extend(fut.result())

        reduced = _reduce_raw_extractions(raw_results, schema)
        items = reduced["items"]
        contexts = reduced["contexts"]
        ci_rels = reduced["context_item_relations"]
        b_rels = reduced["item_bundle_relations"]

        # 2. Bounded multi-pass scoped entity disambiguation
        disambig_audit: list[dict[str, Any]] = []
        for pass_idx in range(1, max(0, int(disambiguate_passes)) + 1):
            item_clusters = build_disambiguation_clusters(items, max_cluster_size=14)
            ctx_clusters = build_disambiguation_clusters(contexts, max_cluster_size=14)
            if not item_clusters and not ctx_clusters:
                break

            update_progress(
                ws,
                phase="stage2_abox_disambiguate",
                label=f"正在对重复条目做语义归并（第 {pass_idx} 轮）",
                done=0,
                total=len(item_clusters) + len(ctx_clusters),
                detail=f"{len(item_clusters)} 个条目簇 · {len(ctx_clusters)} 个场景簇",
                running=True,
                elapsed_s=round(time.perf_counter() - t0, 1),
                concurrency=min(workers, 6),
            )

            def _adj_items(cluster: list[dict[str, Any]]) -> dict[str, Any]:
                brief = [
                    {
                        "id": r["instance_id"],
                        "name": r["name"],
                        "aliases": (r.get("aliases") or [])[:5],
                        "category": r.get("category") or "",
                        "summary": str(r.get("summary") or "")[:180],
                        "contexts": (r.get("applicable_contexts") or [])[:4],
                    }
                    for r in cluster
                ]
                try:
                    raw = client.chat(
                        stage="stage2_abox_disambiguate_item",
                        system=ITEM_ADJUDICATE_SYSTEM,
                        user="候选条目簇：\n" + json.dumps(brief, ensure_ascii=False, indent=2),
                        temperature=0.0,
                        max_tokens=2048,
                        json_mode=True,
                    )
                    parsed = extract_json_payload(raw)
                    return parsed if isinstance(parsed, dict) else {}
                except Exception:
                    return {}

            def _adj_contexts(cluster: list[dict[str, Any]]) -> dict[str, Any]:
                brief = [
                    {
                        "id": r["instance_id"],
                        "name": r["name"],
                        "aliases": (r.get("aliases") or [])[:5],
                        "pain_points": (r.get("pain_points") or [])[:4],
                    }
                    for r in cluster
                ]
                try:
                    raw = client.chat(
                        stage="stage2_abox_disambiguate_context",
                        system=CONTEXT_ADJUDICATE_SYSTEM,
                        user="候选场景簇：\n" + json.dumps(brief, ensure_ascii=False, indent=2),
                        temperature=0.0,
                        max_tokens=1600,
                        json_mode=True,
                    )
                    parsed = extract_json_payload(raw)
                    return parsed if isinstance(parsed, dict) else {}
                except Exception:
                    return {}

            item_decs: list[dict[str, Any]] = []
            ctx_decs: list[dict[str, Any]] = []
            with ThreadPoolExecutor(max_workers=max(1, min(workers, 6))) as pool:
                it_futs = [pool.submit(_adj_items, c) for c in item_clusters]
                cx_futs = [pool.submit(_adj_contexts, c) for c in ctx_clusters]
                for f in as_completed(it_futs):
                    item_decs.append(f.result())
                for f in as_completed(cx_futs):
                    ctx_decs.append(f.result())

            applied = apply_disambiguation_decisions(
                items=items,
                contexts=contexts,
                ci_rels=ci_rels,
                b_rels=b_rels,
                item_decisions=item_decs,
                context_decisions=ctx_decs,
            )
            items = applied["items"]
            contexts = applied["contexts"]
            ci_rels = applied["context_item_relations"]
            b_rels = applied["item_bundle_relations"]
            disambig_audit.append({"pass": pass_idx, **applied["stats"]})
            if sum(applied["stats"].values()) == 0:
                break

        # 3. Persist declarative JSONL + unified object-data-mappings.json
        obj_dir = ws / "instances" / "objects"
        rel_dir = ws / "instances" / "relations"
        _write_jsonl(obj_dir / f"{schema['item_type']}.jsonl", items)
        _write_jsonl(obj_dir / f"{schema['context_type']}.jsonl", contexts)
        _write_jsonl(rel_dir / f"{schema['context_item_rel']}.jsonl", ci_rels)
        _write_jsonl(rel_dir / f"{schema['item_bundle_rel']}.jsonl", b_rels)

        mappings_path = ws / "mappings" / "object-data-mappings.json"
        mappings_path.parent.mkdir(parents=True, exist_ok=True)
        existing_mappings: dict[str, Any] = {}
        if mappings_path.is_file():
            try:
                existing_mappings = json.loads(mappings_path.read_text(encoding="utf-8"))
            except Exception:
                existing_mappings = {}
        bindings = dict(existing_mappings.get("bindings") or {})
        bindings[schema["item_type"]] = {
            "backing_store": "package_instances",
            "path": f"instances/objects/{schema['item_type']}.jsonl",
            "primary_key": "instance_id",
        }
        bindings[schema["context_type"]] = {
            "backing_store": "package_instances",
            "path": f"instances/objects/{schema['context_type']}.jsonl",
            "primary_key": "instance_id",
        }
        schema_profile_path = ws / "resource" / "schema_profile.json"
        if schema_profile_path.is_file():
            try:
                sp = json.loads(schema_profile_path.read_text(encoding="utf-8"))
                for tb in sp.get("tables") or []:
                    tname = str(tb.get("name") or "")
                    if tname and tname not in bindings:
                        bindings[tname] = {"backing_store": "external_table", "table": tname}
            except Exception:
                pass
        mapping_doc = {"version": "1.0", "bindings": bindings}
        validate_no_runtime_binding_data(mapping_doc)
        mappings_path.write_text(json.dumps(mapping_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        # 4. Materialize SQLite FTS5 (+ optional vector RRF) index & verify
        idx_info = materialize_abox_index(ws, schema=schema, session_id=session_id)
        verify_info = verify_abox_workspace(ws)

        elapsed_s = round(time.perf_counter() - t0, 2)
        summary = {
            "ok": verify_info["ok"],
            "schema": schema,
            "chunks_processed": len(chunks),
            "failed_chunks": failed_chunks,
            "items_count": len(items),
            "contexts_count": len(contexts),
            "context_item_relations_count": len(ci_rels),
            "item_bundle_relations_count": len(b_rels),
            "disambiguation": disambig_audit,
            "index": idx_info,
            "verification": verify_info,
            "elapsed_s": elapsed_s,
            "llm_usage": client.summary(),
        }
        (ws / ".modeling-state" / "abox_summary.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        merge_run_summary(ws, "stage2_abox", client.summary())
        update_progress(
            ws,
            phase="stage2_abox_done",
            label="业务实例与场景关系整理完成",
            done=len(chunks),
            total=len(chunks),
            detail=f"{len(items)} 条{schema['item_type']} · {len(contexts)} 个{schema['context_type']} · {len(ci_rels)} 条关联",
            running=False,
            elapsed_s=elapsed_s,
            concurrency=workers,
        )
        return summary
    finally:
        if owns_llm:
            client.close()


class ABoxQueryEngine:
    """Thread-safe Read-Only Hybrid Recall Engine (SQLite 3-col Chinese-Bigram FTS5 + Optional Dense Vector RRF + 1-Hop Graph)."""

    def __init__(self, workspace: Path, *, session_id: str | None = None) -> None:
        self.workspace = Path(workspace).resolve()
        self.index_path = self.workspace / ".modeling-state" / "abox_index.sqlite"
        self.schema = resolve_abox_schema_names(self.workspace)
        self._embed_cfg = _resolve_embedder_config(session_id)
        self._vec_lock = threading.Lock()
        self._vec_cache: dict[str, list[tuple[str, list[float]]]] | None = None
        self._qvec_cache: dict[str, list[float]] = {}

    def available(self) -> bool:
        return self.index_path.is_file()

    def _connect_ro(self) -> sqlite3.Connection:
        uri = self.index_path.resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        return conn

    def _load_vec_cache(self, conn: sqlite3.Connection) -> dict[str, list[tuple[str, list[float]]]]:
        with self._vec_lock:
            if self._vec_cache is not None:
                return self._vec_cache
            cache: dict[str, list[tuple[str, list[float]]]] = defaultdict(list)
            try:
                rows = conn.execute("SELECT instance_id, object_type, vec_json FROM object_vectors").fetchall()
                for vr in rows:
                    vec = json.loads(vr["vec_json"])
                    cache[str(vr["object_type"])].append((str(vr["instance_id"]), vec))
                    cache["__all__"].append((str(vr["instance_id"]), vec))
            except Exception:
                pass
            self._vec_cache = dict(cache)
            return self._vec_cache

    def _embed_query_cached(self, query: str) -> list[float] | None:
        if self._embed_cfg is None:
            return None
        key = query.strip()
        if not key:
            return None
        with self._vec_lock:
            hit = self._qvec_cache.get(key)
        if hit is not None:
            return hit
        api_base, api_key, embed_model = self._embed_cfg
        try:
            qvec = _embed_texts_batch([key], api_base=api_base, api_key=api_key, model=embed_model, retries=2)[0]
        except Exception:
            return None
        with self._vec_lock:
            self._qvec_cache[key] = qvec
        return qvec

    def _fts_query(self, query: str) -> str:
        toks = [t for t in tokenize_zh_bigram(query).split() if t and len(t) >= 2]
        if not toks:
            toks = [t for t in tokenize_zh_bigram(query).split() if t]
        dedup: list[str] = []
        seen: set[str] = set()
        for t in toks:
            if t not in seen:
                seen.add(t)
                dedup.append(f'"{t.replace(chr(34), "")}"')
            if len(dedup) >= 40:
                break
        return " OR ".join(dedup)

    def search_instances(
        self,
        object_type: str | None,
        query: str,
        *,
        top_k: int = 8,
    ) -> list[dict[str, Any]]:
        if not self.available():
            return []
        fts_q = self._fts_query(query)
        conn = self._connect_ro()
        try:
            fts_ranks: dict[str, int] = {}
            if fts_q:
                # Detect 3-column vs legacy 2-column FTS schema gracefully
                try:
                    fts_cols = [r[1] for r in conn.execute("PRAGMA table_info(objects_fts)").fetchall()]
                    bm25_expr = "bm25(objects_fts, 6.0, 3.0, 1.0)" if "meta_tokens" in fts_cols else "bm25(objects_fts, 4.0, 1.0)"
                except Exception:
                    bm25_expr = "bm25(objects_fts, 6.0, 3.0, 1.0)"
                sql = (
                    f"SELECT instance_id, object_type, {bm25_expr} AS score "
                    "FROM objects_fts WHERE objects_fts MATCH ? "
                    + ("AND object_type = ? " if object_type else "")
                    + "ORDER BY score ASC LIMIT ?"
                )
                params: list[Any] = [fts_q]
                if object_type:
                    params.append(object_type)
                params.append(max(top_k * 4, 24))
                try:
                    rows = conn.execute(sql, params).fetchall()
                    for rank, r in enumerate(rows, 1):
                        fts_ranks[str(r["instance_id"])] = rank
                except sqlite3.OperationalError:
                    pass

            # Optional dense vector RRF fusion if vectors are cached & embedder configured
            dense_ranks: dict[str, int] = {}
            if self._embed_cfg is not None:
                vcache = self._load_vec_cache(conn)
                vlist = vcache.get(object_type or "__all__") or []
                if vlist:
                    qvec = self._embed_query_cached(query)
                    if qvec:
                        scored = [(_cosine_sim(qvec, vec), iid) for iid, vec in vlist]
                        scored.sort(key=lambda x: -x[0])
                        for rank, (_, iid) in enumerate(scored[: max(top_k * 4, 24)], 1):
                            dense_ranks[iid] = rank

            # Exact / substring name-alias boost
            exact_boost: set[str] = set()
            q_norm = _norm_key(query)
            if len(q_norm) >= 2:
                try:
                    n_rows = conn.execute(
                        "SELECT instance_id, name, aliases_json FROM objects"
                        + (" WHERE object_type = ?" if object_type else ""),
                        ([object_type] if object_type else []),
                    ).fetchall()
                    for nr in n_rows:
                        nkey = _norm_key(str(nr["name"] or ""))
                        if len(nkey) >= 2 and (nkey in q_norm or q_norm in nkey):
                            exact_boost.add(str(nr["instance_id"]))
                            continue
                        for al in json.loads(nr["aliases_json"] or "[]"):
                            akey = _norm_key(str(al or ""))
                            if len(akey) >= 2 and (akey in q_norm or q_norm in akey):
                                exact_boost.add(str(nr["instance_id"]))
                                break
                except Exception:
                    pass

            cand_ids = set(fts_ranks.keys()) | set(dense_ranks.keys()) | exact_boost
            if not cand_ids:
                like_q = f"%{query.strip()}%"
                fb = conn.execute(
                    "SELECT instance_id FROM objects WHERE (name LIKE ? OR search_text LIKE ?) "
                    + ("AND object_type = ? " if object_type else "")
                    + "LIMIT ?",
                    ([like_q, like_q, object_type, top_k] if object_type else [like_q, like_q, top_k]),
                ).fetchall()
                for rank, r in enumerate(fb, 1):
                    fts_ranks[str(r["instance_id"])] = rank
                    cand_ids.add(str(r["instance_id"]))

            rrf_k = 60.0
            fused: list[tuple[float, str]] = []
            for iid in cand_ids:
                score = 0.0
                if iid in fts_ranks:
                    score += 1.0 / (rrf_k + fts_ranks[iid])
                if iid in dense_ranks:
                    score += 1.25 / (rrf_k + dense_ranks[iid])
                if iid in exact_boost:
                    score += 0.025
                fused.append((score, iid))
            fused.sort(key=lambda x: -x[0])

            out: list[dict[str, Any]] = []
            for score, iid in fused[:top_k]:
                row = conn.execute(
                    "SELECT object_type, instance_id, name, body_json FROM objects WHERE instance_id = ?",
                    (iid,),
                ).fetchone()
                if not row:
                    continue
                body = json.loads(row["body_json"])
                out.append({
                    "instance_id": str(row["instance_id"]),
                    "object_type": str(row["object_type"]),
                    "name": str(row["name"]),
                    "score": round(score, 5),
                    "summary": str(body.get("summary") or "")[:220],
                    "category": str(body.get("category") or body.get("domain_segment") or ""),
                    "aliases": list(body.get("aliases") or [])[:5],
                    "applicable_contexts": list(body.get("applicable_contexts") or body.get("pain_points") or [])[:5],
                    "exclusions": list(body.get("exclusions") or [])[:3],
                })
            return out
        finally:
            conn.close()

    def get_instances(self, instance_ids: list[str]) -> list[dict[str, Any]]:
        """Batch fetch full attributes for one or multiple instance IDs (or names) in 1 round-trip."""
        if not self.available() or not instance_ids:
            return []
        conn = self._connect_ro()
        try:
            results: list[dict[str, Any]] = []
            seen: set[str] = set()
            for raw_id in instance_ids[:12]:
                key = str(raw_id or "").strip()
                if not key:
                    continue
                row = conn.execute(
                    "SELECT object_type, instance_id, body_json FROM objects WHERE instance_id = ? OR name = ? LIMIT 1",
                    (key, key),
                ).fetchone()
                if not row:
                    hits = self.search_instances(None, key, top_k=1)
                    if hits:
                        row = conn.execute(
                            "SELECT object_type, instance_id, body_json FROM objects WHERE instance_id = ?",
                            (hits[0]["instance_id"],),
                        ).fetchone()
                if row and str(row["instance_id"]) not in seen:
                    seen.add(str(row["instance_id"]))
                    body = json.loads(row["body_json"])
                    body["object_type"] = str(row["object_type"])
                    results.append(body)
            return results
        finally:
            conn.close()

    def traverse_bundles_bidirectional(self, instance_id: str) -> list[dict[str, Any]]:
        if not self.available() or not instance_id:
            return []
        conn = self._connect_ro()
        try:
            b_type = self.schema["item_bundle_rel"]
            rows = conn.execute(
                "SELECT from_id, to_id, detail FROM relations WHERE relation_type = ? AND (from_id = ? OR to_id = ?)",
                (b_type, instance_id, instance_id),
            ).fetchall()
            out: list[dict[str, Any]] = []
            seen: set[tuple[str, str]] = set()
            for r in rows:
                other_id = str(r["to_id"]) if str(r["from_id"]) == instance_id else str(r["from_id"])
                direction = "outbound" if str(r["from_id"]) == instance_id else "inbound"
                if (other_id, direction) in seen:
                    continue
                seen.add((other_id, direction))
                orow = conn.execute("SELECT name, body_json FROM objects WHERE instance_id = ?", (other_id,)).fetchone()
                if not orow:
                    continue
                obody = json.loads(orow["body_json"])
                out.append({
                    "peer_id": other_id,
                    "peer_name": str(orow["name"]),
                    "direction": direction,
                    "condition": str(r["detail"] or ""),
                    "summary": str(obody.get("summary") or "")[:140],
                })
            return out
        finally:
            conn.close()

    def resolve_context_recommendations(self, query: str, *, top_k: int = 6) -> dict[str, Any]:
        """Compound 1-call recall: matching contexts + primary/bundle/exclude edges + direct items + 1-hop bundles."""
        if not self.available():
            return {"ok": False, "available": False, "query": query, "matched_contexts": [], "relation_recommendations": {}, "direct_item_candidates": [], "bundle_graph_1hop": []}

        item_type = self.schema["item_type"]
        ctx_type = self.schema["context_type"]
        ci_type = self.schema["context_item_rel"]

        matched_ctxs = self.search_instances(ctx_type, query, top_k=top_k)
        direct_items = self.search_instances(item_type, query, top_k=top_k + 2)

        conn = self._connect_ro()
        try:
            recs: dict[str, list[dict[str, Any]]] = {"primary": [], "bundle": [], "exclude": []}
            seen_item_tier: dict[str, set[str]] = {"primary": set(), "bundle": set(), "exclude": set()}
            seed_item_ids: list[str] = []

            for ctx in matched_ctxs:
                edges = conn.execute(
                    "SELECT to_id, tier, detail FROM relations WHERE relation_type = ? AND from_id = ?",
                    (ci_type, ctx["instance_id"]),
                ).fetchall()
                for e in edges:
                    tid = str(e["to_id"])
                    tier = str(e["tier"] or "bundle")
                    if tier not in recs or tid in seen_item_tier[tier]:
                        continue
                    seen_item_tier[tier].add(tid)
                    irow = conn.execute("SELECT name, body_json FROM objects WHERE instance_id = ?", (tid,)).fetchone()
                    if not irow:
                        continue
                    ibody = json.loads(irow["body_json"])
                    recs[tier].append({
                        "instance_id": tid,
                        "name": str(irow["name"]),
                        "category": str(ibody.get("category") or ""),
                        "summary": str(ibody.get("summary") or "")[:180],
                        "via_context": ctx["name"],
                        "rationale": str(e["detail"] or ""),
                        "exclusions": list(ibody.get("exclusions") or [])[:3],
                    })
                    if tier in ("primary", "bundle") and tid not in seed_item_ids:
                        seed_item_ids.append(tid)

            for di in direct_items[:4]:
                if di["instance_id"] not in seed_item_ids:
                    seed_item_ids.append(di["instance_id"])

            # 1-hop bidirectional bundle expansion around top candidates
            bundle_1hop: list[dict[str, Any]] = []
            seen_bundle_peers: set[tuple[str, str]] = set()
            for sid in seed_item_ids[:6]:
                srow = conn.execute("SELECT name FROM objects WHERE instance_id = ?", (sid,)).fetchone()
                sname = str(srow["name"]) if srow else sid
                for peer in self.traverse_bundles_bidirectional(sid)[:4]:
                    key = (sid, peer["peer_id"])
                    if key in seen_bundle_peers:
                        continue
                    seen_bundle_peers.add(key)
                    bundle_1hop.append({
                        "from_id": sid,
                        "from_name": sname,
                        "to_id": peer["peer_id"],
                        "to_name": peer["peer_name"],
                        "direction": peer["direction"],
                        "condition": peer["condition"],
                    })

            return {
                "ok": True,
                "available": True,
                "query": query,
                "item_type": item_type,
                "context_type": ctx_type,
                "matched_contexts": matched_ctxs,
                "relation_recommendations": recs,
                "direct_item_candidates": direct_items,
                "bundle_graph_1hop": bundle_1hop[:16],
            }
        finally:
            conn.close()
