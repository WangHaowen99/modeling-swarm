"""Isolated Read-Only Model Consumer, Fast Batch Eval Runner, and Independent Grader.

Design invariants:
  1. Strict Isolation: consumer ONLY reads `ontology/`, `instances/`, `compute/`, `mappings/`,
     `.modeling-state/abox_index.sqlite`, and `resource/snapshot.sqlite` (read-only). It NEVER reads
     `resource/text/` raw source files or `.modeling-state/stage1_map.json`, and holds ZERO write tools.
  2. Speed & Cost Efficiency:
     - Byte-identical static system prompt prefix across all cases (maximizes KV Prefix Cache hit rate).
     - Compound read-only tools (`resolve_context` + batch `get_instances`) & parallel tool calls per turn.
     - 0-LLM `compute_direct` mode for quantitative compute benchmarks (runs 16 cases in tens of ms).
     - Adaptive concurrency + streaming progress updates + `(model_digest, case_hash)` result caching
       + fail-first incremental re-runs.
  3. Independent Grading: deterministic numeric grader for quantitative cases, stateless temperature=0
     blind Judge for open QA/rule cases (never sees raw corpus or modeling conversation).
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable

from jiuwenswarm.extensions.modeling_studio.backend.core.abox_engine import ABoxQueryEngine
from jiuwenswarm.extensions.modeling_studio.backend.core.concurrent_ops import update_progress
from jiuwenswarm.extensions.modeling_studio.backend.core.runtime import (
    execute_compute_unit,
    open_readonly_snapshot,
)
from jiuwenswarm.extensions.modeling_studio.backend.core.session_llm import (
    SessionLLMClient,
    extract_json_payload,
    merge_run_summary,
)

_FORBIDDEN_SQL_RE = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|ATTACH|DETACH|REPLACE|PRAGMA|VACUUM)\b",
    re.IGNORECASE,
)

BLIND_JUDGE_SYSTEM = """你是严格、客观的独立业务评测裁判。
你将看到一道业务测试题、标准参考答案，以及被测模型消费端给出的答卷。

评分标准（只看事实与核心结论覆盖，不看文风华丽程度）：
- `pass`（1.0 分）：准确命中参考答案的核心结论/主推项/关键规则或关键数值，无明显原则性错误、无误导或虚构（如无推荐错竞品/违背准入边界）。
- `partial`（0.5 分）：命中了部分核心结论或方向基本正确，但遗漏重要配套项/关键约束/关键数值，或夹杂了过多无关冗余项导致重点发散。
- `fail`（0.0 分）：核心结论错误、完全未命中关键项、出现严重事实幻觉或原则性违背约束。

只输出合法 JSON 对象：
{
  "verdict": "pass|partial|fail",
  "reason": "不超过120字的客观判定依据",
  "missing_points": ["遗漏的关键点（无则空数组）"],
  "wrong_points": ["错误或幻觉项（无则空数组）"]
}"""



def _safe_line_int(val: Any, default: int = 1) -> int:
    """Safely parse LLM line numbers such as 12, '12', 'L12', or 'L12-L20'."""
    if isinstance(val, int) and not isinstance(val, bool):
        return max(1, val)
    if val is None:
        return max(1, int(default))
    m = re.search(r"\d+", str(val))
    return max(1, int(m.group(0))) if m else max(1, int(default))


def compute_model_digest(workspace: Path) -> str:
    """Deterministic SHA-256 over published/generated model artifacts only (excludes raw source text)."""
    ws = Path(workspace).resolve()
    h = hashlib.sha256()
    for rel_root in ("ontology", "instances", "compute", "mappings"):
        root = ws / rel_root
        if not root.is_dir():
            continue
        for fp in sorted(root.rglob("*")):
            if not fp.is_file() or "__pycache__" in fp.parts or fp.suffix == ".pyc":
                continue
            rel = fp.relative_to(ws).as_posix()
            h.update(rel.encode("utf-8"))
            h.update(b"\0")
            h.update(fp.read_bytes())
            h.update(b"\0")
    return h.hexdigest()[:16]


def _case_hash(case: dict[str, Any]) -> str:
    raw = json.dumps(
        {
            "id": str(case.get("id") or ""),
            "question": str(case.get("question") or ""),
            "params": case.get("params") or case.get("input") or {},
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def _list_snapshot_tables(workspace: Path) -> list[str]:
    db_path = Path(workspace).resolve() / "resource" / "snapshot.sqlite"
    if not db_path.is_file():
        return []
    conn = open_readonly_snapshot(db_path)
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
        return [str(r[0]) for r in rows]
    finally:
        conn.close()


def _list_compute_units(workspace: Path) -> list[dict[str, Any]]:
    ws = Path(workspace).resolve()
    cdir = ws / "compute"
    if not cdir.is_dir():
        return []
    units: list[dict[str, Any]] = []
    for yml in sorted(cdir.glob("*/compute.yaml")):
        uname = yml.parent.name
        input_schema: dict[str, Any] = {}
        try:
            import yaml

            doc = yaml.safe_load(yml.read_text(encoding="utf-8"))
            if isinstance(doc, dict) and isinstance(doc.get("input_schema"), dict):
                input_schema = doc["input_schema"]
        except Exception:
            input_schema = {}
        smoke_example: dict[str, Any] = {}
        meta_p = ws / ".modeling-state" / f"compute_unit_{uname}.json"
        if meta_p.is_file():
            try:
                meta = json.loads(meta_p.read_text(encoding="utf-8"))
                if isinstance(meta.get("smoke_params"), dict):
                    smoke_example = meta["smoke_params"]
            except Exception:
                pass
        units.append({
            "name": uname,
            "dir": str(yml.parent),
            "input_schema": input_schema,
            "smoke_params": smoke_example,
        })
    return units


def search_ontology_readonly(
    workspace: Path,
    query: str,
    *,
    kind: str | None = None,
    top_k: int = 6,
) -> list[dict[str, Any]]:
    """Read-only search strictly inside `ontology/{object,operation,rule,metric}/*.md` (never `resource/text/`)."""
    ws = Path(workspace).resolve()
    onto_root = ws / "ontology"
    if not onto_root.is_dir():
        return []
    kinds = [kind] if kind in ("object", "operation", "rule", "metric") else ["rule", "object", "operation", "metric"]
    terms = [t for t in re.split(r"[\s,，、。;；:：()（）/\-]+", str(query or "").lower()) if len(t) >= 2]
    if not terms and str(query or "").strip():
        terms = [str(query).strip().lower()]

    scored: list[tuple[float, dict[str, Any]]] = []
    for k in kinds:
        kdir = onto_root / k
        if not kdir.is_dir():
            continue
        for fp in sorted(kdir.glob("*.md")):
            text = fp.read_text(encoding="utf-8", errors="ignore")
            low = text.lower()
            name_low = fp.stem.lower()
            score = 0.0
            for t in terms:
                if t in name_low:
                    score += 5.0
                cnt = low.count(t)
                if cnt > 0:
                    score += min(cnt, 5) * 1.0
            # Also check 2-char Chinese sub-tokens when direct word match is sparse
            if score == 0.0:
                zh_bigrams = {
                    chunk[i : i + 2]
                    for chunk in re.findall(r"[\u4e00-\u9fff]{2,}", str(query or ""))
                    for i in range(len(chunk) - 1)
                }
                for bg in zh_bigrams:
                    if bg in name_low:
                        score += 1.8
                    elif bg in low:
                        score += 0.4
            if score > 0:
                scored.append(
                    (
                        score,
                        {
                            "kind": k,
                            "name": fp.stem,
                            "rel_path": fp.relative_to(ws).as_posix(),
                            "score": round(score, 2),
                            "excerpt": text[:1600],
                        },
                    )
                )
    scored.sort(key=lambda x: (-x[0], x[1]["name"]))
    return [item for _, item in scored[:top_k]]


def query_snapshot_readonly(workspace: Path, sql: str, *, limit: int = 40) -> dict[str, Any]:
    """Execute strict read-only SELECT on workspace snapshot.sqlite."""
    db_path = Path(workspace).resolve() / "resource" / "snapshot.sqlite"
    if not db_path.is_file():
        return {"ok": False, "error": "工作区没有只读数据快照。"}
    clean_sql = str(sql or "").strip().rstrip(";")
    if not clean_sql or not re.match(r"^(SELECT|WITH)\b", clean_sql, re.IGNORECASE):
        return {"ok": False, "error": "只允许执行只读 SELECT / WITH 查询。"}
    if _FORBIDDEN_SQL_RE.search(clean_sql):
        return {"ok": False, "error": "拦截非法写操作 SQL。"}
    conn = open_readonly_snapshot(db_path)
    try:
        cur = conn.execute(clean_sql)
        rows = [dict(r) for r in cur.fetchmany(max(1, min(limit, 100)))]
        return {"ok": True, "row_count": len(rows), "rows": rows}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    finally:
        conn.close()


def run_compute_unit_readonly(
    workspace: Path,
    unit_name: str,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run a declared compute unit under `compute/<unit_name>/` against read-only snapshot.sqlite."""
    ws = Path(workspace).resolve()
    cdir = ws / "compute"
    if not cdir.is_dir():
        return {"ok": False, "error": "当前模型未包含可执行计算模块。"}
    target = (cdir / unit_name).resolve() if unit_name else None
    if target is None or not target.is_dir() or not target.is_relative_to(cdir):
        available = [p.parent for p in sorted(cdir.glob("*/compute.yaml"))]
        if len(available) == 1:
            target = available[0]
        else:
            return {"ok": False, "error": f"未找到计算模块 `{unit_name}`，可用：{[p.name for p in available]}"}
    snap = ws / "resource" / "snapshot.sqlite"
    if not snap.is_file():
        return {"ok": False, "error": "缺少只读数据快照 snapshot.sqlite。"}
    try:
        res = execute_compute_unit(target, snap, params or {})
        return {"ok": True, "unit": target.name, **res}
    except Exception as exc:
        return {"ok": False, "unit": target.name, "error": f"{type(exc).__name__}: {exc}"}


def build_consumer_static_system_prompt(workspace: Path) -> str:
    """Build a deterministic, byte-identical static system prompt prefix for KV Prefix Cache sharing."""
    ws = Path(workspace).resolve()
    onto_root = ws / "ontology"
    catalog: dict[str, list[str]] = {}
    for kind in ("object", "operation", "rule", "metric"):
        kdir = onto_root / kind
        catalog[kind] = sorted(p.stem for p in kdir.glob("*.md")) if kdir.is_dir() else []

    tables = _list_snapshot_tables(ws)
    compute_units = _list_compute_units(ws)
    abox = ABoxQueryEngine(ws)
    has_abox = abox.available()

    tool_lines: list[str] = []
    if has_abox:
        tool_lines.extend([
            "- `resolve_context(query)`: 复合实例检索——一次返回匹配业务场景、primary/bundle/exclude 推荐与排除边界、直接候选条目以及 1 跳配套组合（优先使用，提炼精炼业务功能词查询）。",
            "- `get_instances(ids)`: 批量获取 1 个或多个条目 ID/名称的完整属性（核心特点、准入条件、落地要点、排除边界与原文出处）。",
        ])
    if compute_units:
        tool_lines.append(
            "- `run_compute_unit(unit_name, params)`: **定量计算核心工具**——调用已验证的沙箱计算模块在只读数据快照上执行精确数值计算并返回结构化结果。"
        )
    tool_lines.extend([
        "- `search_ontology(query, kind?)`: 在已建好的对象/规则/操作/指标文档中按关键词检索（kind 可选 object|rule|operation|metric）。",
        "- `query_snapshot_sql(sql)`: 对只读业务数据快照执行 SELECT 查询核实数据。",
    ])

    compute_specs: list[str] = []
    for u in compute_units:
        spec_line = f"  * `{u['name']}`"
        if u.get("smoke_params"):
            spec_line += f" | 参数示例：{json.dumps(u['smoke_params'], ensure_ascii=False)[:420]}"
        elif u.get("input_schema"):
            spec_line += f" | input_schema：{json.dumps(u['input_schema'], ensure_ascii=False)[:420]}"
        compute_specs.append(spec_line)

    guide_lines: list[str] = []
    if compute_units:
        guide_lines.append(
            "1. 遇到定量测算、排产、负荷、可行性、产量或约束核对类问题时，**第 1 轮必须先将题干参数解析为结构化 JSON 并直接调用 `run_compute_unit(unit_name, params)`**（严格参照上方参数示例格式），基于其精确计算结果作答，严禁跳过计算模块凭空估算或只查历史月份表。"
        )
    if has_abox:
        step_n = len(guide_lines) + 1
        guide_lines.extend([
            f"{step_n}. 遇到业务方案/条目推荐类问题时，第 1 轮提炼题干里的核心业务功能诉求（忽略冗长背景修饰词，按主诉求与子诉求拆成 2-4 个精炼功能词），通过 `calls` 数组**并行发起 `resolve_context` 查询**；同时通览 `relation_recommendations`、`direct_item_candidates` 与 `bundle_graph_1hop`（1跳双向配套组合），区分「单行业重型综合平台」与「直接解决具体功能痛点的轻量化通用条目」。",
            f"{step_n + 1}. 第 2 轮务必调用 `get_instances` 核对 2-4 个最核心候选条目的完整特点、适用条件、办理要点与排除边界；必要时可并行调用 `search_ontology` 补充业务规则细节。",
            f"{step_n + 2}. 严格聚焦核心方案：`recommended_items` 只保留最直接命中诉求的 1-3 个核心主推与必要配套条目，严禁堆砌无关条目冲淡重点，也严禁推荐排除边界外条目或外部竞品。",
        ])
    if not compute_units and not has_abox:
        guide_lines.append(
            "1. 第 1 轮并行调用 `search_ontology` 检索相关业务规则与对象定义，必要时调用 `query_snapshot_sql` 核对真实数据。"
        )
    guide_lines.append(
        f"{len(guide_lines) + 1}. 给出结构清晰、主次分明、直击实施要点的中文结论（避免冗长套话）。"
    )

    lines = [
        "你是严格只读的「模型消费专家（Model Consumer）」。",
        "你只能基于当前已建好的模型内容（对象、规则、操作、指标、实例库、只读数据表与计算模块）回答业务问题；严禁凭空编造未查证的产品名、规则或数值。",
        "",
        "当前模型目录：",
        f"- 业务对象 ({len(catalog['object'])})：{', '.join(catalog['object'][:40]) or '无'}",
        f"- 业务规则 ({len(catalog['rule'])})：{', '.join(catalog['rule'][:40]) or '无'}",
        f"- 业务操作 ({len(catalog['operation'])})：{', '.join(catalog['operation'][:30]) or '无'}",
        f"- 评估指标 ({len(catalog['metric'])})：{', '.join(catalog['metric'][:30]) or '无'}",
        f"- 只读数据表 ({len(tables)})：{', '.join(tables[:30]) or '无'}",
        f"- 实例检索库：{'已就绪（' + abox.schema['item_type'] + ' / ' + abox.schema['context_type'] + '）' if has_abox else '无'}",
        f"- 可执行计算模块：{', '.join(u['name'] for u in compute_units) or '无'}",
        *compute_specs,
        "",
        "可用只读工具：",
        *tool_lines,
        "",
        "作答与提速规范：",
        *guide_lines,
        "",
        "每轮必须只输出一个严格 JSON 对象（字符串内部请用中文引号「」代替英文双引号，避免破坏 JSON 格式）：",
        '- 发起工具调用（支持并行多个）：`{"action": "tools", "calls": [{"tool": "工具名", "args": {...}}]}`',
        '- 给出最终答案：`{"action": "final", "recommended_items": ["核心条目1"], "answer": "完整清晰的中文结论"}`',
    ]
    return "\n".join(lines)


def _execute_consumer_tool(
    workspace: Path,
    abox: ABoxQueryEngine,
    tool_name: str,
    args: dict[str, Any],
) -> tuple[str, list[dict[str, Any]]]:
    """Execute one read-only consumer tool and return `(observation_json, extracted_citations)`."""
    citations: list[dict[str, Any]] = []
    if tool_name in ("resolve_context", "resolve_scenario"):
        q = str(args.get("query") or "")
        if abox.available():
            res = abox.resolve_context_recommendations(q, top_k=int(args.get("top_k") or 6))
        else:
            res = {"available": False, "fallback_ontology": search_ontology_readonly(workspace, q, top_k=6)}
        return json.dumps(res, ensure_ascii=False)[:11000], citations

    if tool_name in ("get_instances", "get_product_instance"):
        raw_ids = args.get("ids")
        if raw_ids is None:
            single = args.get("id") or args.get("instance_id") or args.get("product_id") or args.get("name")
            raw_ids = [single] if single else []
        elif isinstance(raw_ids, str):
            raw_ids = [raw_ids]
        norm_ids: list[str] = []
        for x in raw_ids if isinstance(raw_ids, list) else []:
            norm_ids.extend(p.strip() for p in re.split(r"[,，;]+", str(x)) if p.strip())
        insts = abox.get_instances(norm_ids)
        for inst in insts:
            anchors = (inst.get("provenance") or {}).get("anchors") or []
            if anchors and isinstance(anchors[0], dict):
                a = anchors[0]
                citations.append({
                    "label": f"{inst.get('name')} · 第{a.get('line_start', 1)}行",
                    "file": str(a.get("file") or ""),
                    "line": _safe_line_int(a.get("line_start"), 1),
                })
        return json.dumps({"count": len(insts), "instances": insts}, ensure_ascii=False)[:9000], citations

    if tool_name in ("search_ontology", "search_rules"):
        q = str(args.get("query") or "")
        kind = args.get("kind")
        if tool_name == "search_rules" and not kind:
            kind = "rule"
        hits = search_ontology_readonly(workspace, q, kind=kind, top_k=int(args.get("top_k") or 5))
        for h in hits[:3]:
            citations.append({
                "label": f"{h['name']}",
                "file": h["rel_path"],
                "line": 1,
            })
        return json.dumps({"count": len(hits), "hits": hits}, ensure_ascii=False)[:9000], citations

    if tool_name in ("query_snapshot_sql", "query_sql"):
        res = query_snapshot_readonly(workspace, str(args.get("sql") or ""))
        return json.dumps(res, ensure_ascii=False)[:6000], citations

    if tool_name == "run_compute_unit":
        res = run_compute_unit_readonly(
            workspace,
            str(args.get("unit_name") or ""),
            args.get("params") if isinstance(args.get("params"), dict) else {},
        )
        return json.dumps(res, ensure_ascii=False)[:10000], citations

    return json.dumps({"error": f"不支持的只读工具：{tool_name}"}, ensure_ascii=False), citations


def answer_single_case_isolated(
    workspace: Path,
    question: str,
    *,
    llm: SessionLLMClient,
    abox: ABoxQueryEngine | None = None,
    static_system_prompt: str | None = None,
    max_steps: int = 5,
) -> dict[str, Any]:
    """Run one clean, stateless, strictly read-only consumer session for a single question."""
    t0 = time.perf_counter()
    ws = Path(workspace).resolve()
    abox_engine = abox or ABoxQueryEngine(ws)
    sys_prompt = static_system_prompt or build_consumer_static_system_prompt(ws)

    history: list[str] = [f"用户问题：{question}"]
    tool_trace: list[dict[str, Any]] = []
    citations: list[dict[str, Any]] = []
    final_answer = ""
    recommended_items: list[str] = []

    for step in range(max_steps + 1):
        force_final = step == max_steps
        user_msg = "\n\n".join(history)
        if force_final:
            user_msg += '\n\n【系统提示】工具轮次已达上限，请立即输出 `{"action": "final", "recommended_items": [...], "answer": "..."}`。'
        raw = llm.chat(
            stage="eval_consumer",
            system=sys_prompt,
            user=user_msg,
            temperature=0.05,
            max_tokens=4500,
            json_mode=False,
        )
        try:
            parsed = extract_json_payload(raw)
        except Exception:
            # Resilient recovery if model emitted near-valid final JSON with an unescaped inner quote
            m_ans = re.search(r'"answer"\s*:\s*"(.*)', raw, re.S)
            if m_ans:
                body = re.sub(r'"\s*\}\s*$', "", m_ans.group(1).strip())
                final_answer = body.replace('\\n', '\n').replace('\\"', '"')
                m_recs = re.search(r'"recommended_(?:items|products)"\s*:\s*\[([^\]]*)\]', raw)
                if m_recs:
                    recommended_items = [
                        s.strip().strip('"').strip("'")
                        for s in m_recs.group(1).split(",")
                        if s.strip().strip('"').strip("'")
                    ]
            else:
                final_answer = raw
            break

        if not isinstance(parsed, dict) or parsed.get("action") == "final" or force_final:
            if isinstance(parsed, dict):
                final_answer = str(parsed.get("answer") or raw)
                rec_raw = parsed.get("recommended_items") or parsed.get("recommended_products") or []
                if isinstance(rec_raw, list):
                    recommended_items = [str(x).strip() for x in rec_raw if str(x).strip()]
            else:
                final_answer = raw
            break

        # Support both parallel `calls: [...]` and single `tool + args`
        calls: list[dict[str, Any]] = []
        if isinstance(parsed.get("calls"), list) and parsed["calls"]:
            calls = [c for c in parsed["calls"][:4] if isinstance(c, dict)]
        elif parsed.get("tool"):
            calls = [{"tool": parsed.get("tool"), "args": parsed.get("args") or {}}]

        if not calls:
            final_answer = str(parsed.get("answer") or raw)
            break

        step_obs_parts: list[str] = []
        for c in calls:
            tname = str(c.get("tool") or "")
            targs = c.get("args") if isinstance(c.get("args"), dict) else {}
            obs, cits = _execute_consumer_tool(ws, abox_engine, tname, targs)
            citations.extend(cits)
            tool_trace.append({"step": step + 1, "tool": tname, "args": targs, "obs_chars": len(obs)})
            step_obs_parts.append(f"调用 `{tname}({json.dumps(targs, ensure_ascii=False)})` 返回：\n{obs}")
        history.append(f"第 {step + 1} 轮查证结果：\n" + "\n\n".join(step_obs_parts))

    # Deduplicate citations
    dedup_cits: list[dict[str, Any]] = []
    seen_cit: set[tuple[str, int]] = set()
    for c in citations:
        k = (str(c.get("file") or ""), _safe_line_int(c.get("line"), 1))
        if k[0] and k not in seen_cit:
            seen_cit.add(k)
            dedup_cits.append(c)

    return {
        "ok": bool(final_answer.strip()),
        "question": question,
        "answer": final_answer.strip(),
        "recommended_items": recommended_items,
        "tool_trace": tool_trace,
        "citations": dedup_cits[:8],
        "steps": len({t["step"] for t in tool_trace}),
        "elapsed_s": round(time.perf_counter() - t0, 2),
    }


def ask_model_consumer(
    workspace: Path,
    question: str,
    *,
    session_id: str | None = None,
    llm: SessionLLMClient | None = None,
    max_steps: int = 5,
) -> dict[str, Any]:
    """Interactive single-question ask backed by the exact same isolated read-only consumer."""
    owns_llm = llm is None
    client = llm or SessionLLMClient.for_expert(session_id, 'model_consumer')
    try:
        res = answer_single_case_isolated(workspace, question, llm=client, max_steps=max_steps)
        res["llm_usage"] = client.summary()
        return res
    finally:
        if owns_llm:
            client.close()


def _load_eval_cache(workspace: Path) -> dict[str, Any]:
    p = Path(workspace).resolve() / ".modeling-state" / "eval_cache.json"
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_eval_cache(workspace: Path, cache: dict[str, Any]) -> None:
    p = Path(workspace).resolve() / ".modeling-state" / "eval_cache.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(cache, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def normalize_eval_cases(raw: Any) -> list[dict[str, Any]]:
    """Normalize arbitrary JSON list / `{cases: [...]}` / `{questions: [...]}` eval suite into canonical records."""
    items = raw
    if isinstance(raw, dict):
        items = raw.get("cases") or raw.get("questions") or raw.get("items") or []
    if not isinstance(items, list):
        return []
    out: list[dict[str, Any]] = []
    for idx, c in enumerate(items, 1):
        if isinstance(c, str):
            out.append({"id": f"Q-{idx:02d}", "question": c, "reference": ""})
        elif isinstance(c, dict):
            cid = str(c.get("id") or c.get("case_id") or c.get("question_id") or f"Q-{idx:02d}")
            q = str(c.get("question") or c.get("prompt") or c.get("query") or "").strip()
            raw_ref = (
                c.get("reference")
                or c.get("reference_answer")
                or c.get("ground_truth")
                or c.get("groundTruth")
                or c.get("expected_answer")
                or (c.get("expected") if isinstance(c.get("expected"), str) else "")
                or ""
            )
            ref = str(raw_ref).strip()
            entry: dict[str, Any] = {
                "id": cid,
                "question": q,
                "reference": ref,
            }
            if isinstance(c.get("params"), dict):
                entry["params"] = c["params"]
            elif isinstance(c.get("input"), dict):
                entry["params"] = c["input"]
            if isinstance(c.get("expected"), dict):
                entry["expected"] = c["expected"]
            if c.get("unit_name"):
                entry["unit_name"] = str(c["unit_name"])
            out.append(entry)
    return out


def batch_answer_cases(
    workspace: Path,
    cases: list[dict[str, Any]],
    *,
    session_id: str | None = None,
    llm: SessionLLMClient | None = None,
    mode: str = "qa_agent",
    unit_name: str = "",
    concurrency: int = 6,
    max_steps: int = 5,
    use_cache: bool = True,
    only_failed_from_prev: bool = False,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Run batch test cases via isolated read-only consumer (`qa_agent`) or 0-LLM `compute_direct`."""
    t0 = time.perf_counter()
    ws = Path(workspace).resolve()
    norm_cases = normalize_eval_cases(cases)
    if not norm_cases:
        return {"ok": False, "error": "测试题集为空。"}

    digest = compute_model_digest(ws)
    cache = _load_eval_cache(ws)

    # Optional fail-first filtering from previous eval report
    prev_failed_ids: set[str] = set()
    if only_failed_from_prev:
        prev_rep_path = ws / ".modeling-state" / "eval_report.json"
        if prev_rep_path.is_file():
            try:
                prev_rep = json.loads(prev_rep_path.read_text(encoding="utf-8"))
                for pc in prev_rep.get("cases") or []:
                    if str(pc.get("verdict") or "") != "pass":
                        prev_failed_ids.add(str(pc.get("id") or ""))
            except Exception:
                pass

    target_cases = [c for c in norm_cases if not prev_failed_ids or c["id"] in prev_failed_ids]
    if not target_cases:
        target_cases = norm_cases

    answers_by_id: dict[str, dict[str, Any]] = {}
    cache_hits = 0

    if mode == "compute_direct":
        # 0-LLM fast quantitative path: runs all cases directly through sandboxed runtime.py
        for idx, c in enumerate(target_cases, 1):
            c_unit = str(c.get("unit_name") or unit_name or "")
            params = c.get("params") if isinstance(c.get("params"), dict) else {}
            res = run_compute_unit_readonly(ws, c_unit, params)
            answers_by_id[c["id"]] = {
                "id": c["id"],
                "question": c["question"],
                "reference": c.get("reference") or "",
                "expected": c.get("expected") or {},
                "mode": "compute_direct",
                "ok": bool(res.get("ok")),
                "crashed": not bool(res.get("ok")),
                "output": res.get("output") if res.get("ok") else None,
                "answer": json.dumps(res.get("output"), ensure_ascii=False) if res.get("ok") else "",
                "error": res.get("error") or "",
                "elapsed_ms": float(res.get("elapsed_ms") or 0.0),
                "tool_trace": [{"step": 1, "tool": "run_compute_unit", "unit": res.get("unit", c_unit)}],
                "citations": [],
                "cached": False,
            }
        ordered = [answers_by_id[c["id"]] for c in target_cases]
        payload = {
            "ok": True,
            "mode": "compute_direct",
            "model_digest": digest,
            "total": len(ordered),
            "cache_hits": 0,
            "elapsed_s": round(time.perf_counter() - t0, 3),
            "answers": ordered,
        }
        (ws / ".modeling-state" / "eval_answers.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return payload

    # Isolated Read-Only Consumer Agent path with shared KV Prefix Cache & adaptive concurrency
    owns_llm = llm is None
    client = llm or SessionLLMClient.for_expert(session_id, 'model_consumer', cancel_event=cancel_event)
    abox = ABoxQueryEngine(ws)
    sys_prompt = build_consumer_static_system_prompt(ws)

    done_count = 0
    done_lock = threading.Lock()
    update_progress(
        ws,
        phase="eval_answering",
        label="消费专家正在独立作答测试题",
        done=0,
        total=len(target_cases),
        detail=f"共 {len(target_cases)} 题（{min(concurrency, len(target_cases))} 路并行 · 与原文隔离）",
        running=True,
        elapsed_s=0.0,
        concurrency=min(concurrency, len(target_cases)),
    )

    try:
        def _run_one(c: dict[str, Any]) -> dict[str, Any]:
            nonlocal done_count, cache_hits
            ckey = f"{digest}:{_case_hash(c)}"
            if use_cache and ckey in cache:
                cached_ans = dict(cache[ckey])
                cached_ans["id"] = c["id"]
                cached_ans["reference"] = c.get("reference") or ""
                cached_ans["cached"] = True
                with done_lock:
                    cache_hits += 1
                    done_count += 1
                    update_progress(
                        ws,
                        phase="eval_answering",
                        label="消费专家正在独立作答测试题",
                        done=done_count,
                        total=len(target_cases),
                        detail=f"已完成 {done_count}/{len(target_cases)} 题（缓存命中 {cache_hits}）",
                        running=True,
                        elapsed_s=round(time.perf_counter() - t0, 1),
                        concurrency=min(concurrency, len(target_cases)),
                    )
                return cached_ans

            res = answer_single_case_isolated(
                ws,
                c["question"],
                llm=client,
                abox=abox,
                static_system_prompt=sys_prompt,
                max_steps=max_steps,
            )
            record = {
                "id": c["id"],
                "question": c["question"],
                "reference": c.get("reference") or "",
                "expected": c.get("expected") or {},
                "mode": "qa_agent",
                "ok": res["ok"],
                "crashed": not res["ok"],
                "answer": res["answer"],
                "recommended_items": res["recommended_items"],
                "tool_trace": res["tool_trace"],
                "citations": res["citations"],
                "steps": res["steps"],
                "elapsed_s": res["elapsed_s"],
                "cached": False,
            }
            with done_lock:
                if record["ok"]:
                    cache[ckey] = {k: v for k, v in record.items() if k not in ("reference", "cached")}
                done_count += 1
                update_progress(
                    ws,
                    phase="eval_answering",
                    label="消费专家正在独立作答测试题",
                    done=done_count,
                    total=len(target_cases),
                    detail=f"已完成 {done_count}/{len(target_cases)} 题",
                    running=True,
                    elapsed_s=round(time.perf_counter() - t0, 1),
                    concurrency=min(concurrency, len(target_cases)),
                )
            return record

        workers = max(1, min(int(concurrency), len(target_cases), 10))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [pool.submit(_run_one, c) for c in target_cases]
            for fut in as_completed(futs):
                rec = fut.result()
                answers_by_id[rec["id"]] = rec

        _save_eval_cache(ws, cache)

        ordered = [answers_by_id[c["id"]] for c in target_cases if c["id"] in answers_by_id]
        elapsed_s = round(time.perf_counter() - t0, 2)
        usage = client.summary()
        merge_run_summary(ws, "eval_consumer", usage)
        payload = {
            "ok": True,
            "mode": "qa_agent",
            "model_digest": digest,
            "total": len(ordered),
            "cache_hits": cache_hits,
            "elapsed_s": elapsed_s,
            "llm_usage": usage,
            "answers": ordered,
        }
        (ws / ".modeling-state" / "eval_answers.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return payload
    finally:
        if owns_llm:
            client.close()


def _grade_numeric_case(ans: dict[str, Any]) -> dict[str, Any]:
    """Deterministic zero-LLM numeric & structured grader."""
    if ans.get("crashed") or not ans.get("ok"):
        return {
            "id": ans["id"],
            "question": ans.get("question") or "",
            "verdict": "fail",
            "score": 0.0,
            "reason": f"计算执行异常：{ans.get('error') or '无输出'}",
            "checks": [],
        }

    output = ans.get("output")
    if output is None and ans.get("answer"):
        try:
            output = json.loads(ans["answer"])
        except Exception:
            output = {}
    expected = ans.get("expected") if isinstance(ans.get("expected"), dict) else {}
    if not expected:
        return {
            "id": ans["id"],
            "question": ans.get("question") or "",
            "verdict": "pass" if isinstance(output, dict) and bool(output) else "fail",
            "score": 1.0 if isinstance(output, dict) and bool(output) else 0.0,
            "reason": "执行成功并产出结构化结果（未提供数值标准答案）",
            "checks": [],
        }

    checks: list[dict[str, Any]] = []
    hits = 0
    total = 0

    def _lookup(d: Any, key: str) -> Any:
        if not isinstance(d, dict):
            return None
        if key in d:
            return d[key]
        for part in key.split("."):
            if isinstance(d, dict) and part in d:
                d = d[part]
            else:
                return None
        return d

    for k, exp_spec in expected.items():
        total += 1
        actual = _lookup(output, k)
        if isinstance(exp_spec, dict) and "value" in exp_spec:
            target = exp_spec["value"]
            tol_abs = float(exp_spec.get("tol_abs", 0.5))
            tol_rel = float(exp_spec.get("tol_rel", 0.01))
        else:
            target = exp_spec
            tol_abs = 0.5
            tol_rel = 0.01

        passed = False
        if isinstance(target, bool):
            passed = bool(actual) is target
        elif isinstance(target, (int, float)) and isinstance(actual, (int, float)):
            diff = abs(float(actual) - float(target))
            rel = diff / max(abs(float(target)), 1e-9)
            passed = diff <= tol_abs or rel <= tol_rel
        else:
            passed = str(actual).strip().lower() == str(target).strip().lower()

        if passed:
            hits += 1
        checks.append({"field": k, "expected": target, "actual": actual, "ok": passed})

    ratio = hits / max(total, 1)
    verdict = "pass" if ratio >= 0.999 else ("partial" if ratio >= 0.5 else "fail")
    return {
        "id": ans["id"],
        "question": ans.get("question") or "",
        "verdict": verdict,
        "score": round(ratio, 4),
        "reason": f"数值与规则核对命中 {hits}/{total} 项",
        "checks": checks,
    }



def _extract_reference_text(val: Any) -> str:
    if isinstance(val, str):
        return val.strip()
    if isinstance(val, dict):
        for k in ("reference", "reference_answer", "ground_truth", "expected", "answer"):
            v = val.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()
    return ""


def _merge_eval_references(
    answers: list[dict[str, Any]],
    references: dict[str, Any] | list[Any] | None = None,
    references_file: str | None = None,
) -> list[dict[str, Any]]:
    """Attach ground-truth reference answers provided by result_verifier to blind consumer answers."""
    merged = [dict(a) for a in answers]
    ref_payload: Any = references
    if ref_payload is None and str(references_file or "").strip():
        rf = Path(str(references_file).strip())
        if not rf.is_file():
            raise FileNotFoundError(f"references_file 不存在: {references_file}")
        raw = json.loads(rf.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and ("references" in raw or "cases" in raw):
            ref_payload = raw.get("references") if "references" in raw else raw.get("cases")
        else:
            ref_payload = raw
    if not ref_payload:
        return merged

    by_id: dict[str, str] = {}
    by_q: dict[str, str] = {}
    positional: list[str] = []

    if isinstance(ref_payload, dict):
        for k, v in ref_payload.items():
            txt = _extract_reference_text(v)
            if txt:
                ks = str(k).strip()
                by_id[ks] = txt
                by_q[ks] = txt
    elif isinstance(ref_payload, list):
        for item in ref_payload:
            if isinstance(item, str):
                positional.append(item.strip())
            elif isinstance(item, dict):
                txt = _extract_reference_text(item)
                if not txt:
                    continue
                cid = str(item.get("id") or item.get("case_id") or "").strip()
                q = str(item.get("question") or "").strip()
                if cid:
                    by_id[cid] = txt
                if q:
                    by_q[q] = txt
                positional.append(txt)

    for idx, a in enumerate(merged):
        if str(a.get("reference") or "").strip():
            continue
        cid = str(a.get("id") or "").strip()
        q = str(a.get("question") or "").strip()
        ref_txt = by_id.get(cid) or by_q.get(q) or ""
        if not ref_txt and len(positional) == len(merged):
            ref_txt = positional[idx]
        if ref_txt:
            a["reference"] = ref_txt
    return merged


def grade_eval_answers(
    workspace: Path,
    *,
    answers_payload: dict[str, Any] | None = None,
    session_id: str | None = None,
    llm: SessionLLMClient | None = None,
    grader_mode: str = "auto",
    concurrency: int = 6,
    suite_name: str = "模型自测题集",
    references: dict[str, Any] | list[Any] | None = None,
    references_file: str | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Independently grade `.modeling-state/eval_answers.json` without exposing raw source documents."""
    t0 = time.perf_counter()
    ws = Path(workspace).resolve()
    ans_path = ws / ".modeling-state" / "eval_answers.json"
    if answers_payload is None:
        if not ans_path.is_file():
            return {"ok": False, "error": "尚未找到消费专家生成的答卷（eval_answers.json）。"}
        answers_payload = json.loads(ans_path.read_text(encoding="utf-8"))

    answers = list(answers_payload.get("answers") or [])
    if not answers:
        return {"ok": False, "error": "答卷列表为空。"}
    try:
        answers = _merge_eval_references(answers, references=references, references_file=references_file)
    except Exception as exc:
        return {"ok": False, "error": f"加载参考答案失败：{exc}"}

    effective_mode = grader_mode
    if effective_mode == "auto":
        effective_mode = (
            "numeric_deterministic"
            if answers_payload.get("mode") == "compute_direct"
            or all(isinstance(a.get("expected"), dict) and bool(a.get("expected")) for a in answers)
            else "llm_judge"
        )

    graded_by_id: dict[str, dict[str, Any]] = {}
    judge_usage: dict[str, Any] = {}

    if effective_mode in ("numeric", "numeric_deterministic"):
        for a in answers:
            graded_by_id[a["id"]] = _grade_numeric_case(a)
    else:
        owns_llm = llm is None
        client = llm or SessionLLMClient.for_expert(session_id, 'result_verifier', cancel_event=cancel_event)
        done_count = 0
        done_lock = threading.Lock()
        update_progress(
            ws,
            phase="eval_grading",
            label="结果核验员正在独立评分",
            done=0,
            total=len(answers),
            detail=f"共 {len(answers)} 份答卷",
            running=True,
            elapsed_s=0.0,
            concurrency=min(concurrency, len(answers)),
        )
        try:
            def _judge_one(a: dict[str, Any]) -> dict[str, Any]:
                nonlocal done_count
                if not a.get("answer"):
                    res = {
                        "id": a["id"],
                        "question": a.get("question") or "",
                        "verdict": "fail",
                        "score": 0.0,
                        "reason": "消费专家未产出有效答案。",
                        "missing_points": [],
                        "wrong_points": [],
                    }
                elif not str(a.get("reference") or "").strip():
                    res = {
                        "id": a["id"],
                        "question": a.get("question") or "",
                        "verdict": "ungraded",
                        "score": 0.0,
                        "reason": "未提供标准参考答案，无法执行独立裁判评分（请由结果核验员通过 references 或 references_file 传入依据原始资料整理的标准答案后重新评分）。",
                        "missing_points": [],
                        "wrong_points": [],
                    }
                else:
                    prompt = (
                        f"【测试题目】\n{a.get('question')}\n\n"
                        f"【标准参考答案】\n{a.get('reference')}\n\n"
                        f"【被测消费端答卷】\n{a.get('answer')}"
                    )
                    try:
                        raw = client.chat(
                            stage="eval_blind_judge",
                            system=BLIND_JUDGE_SYSTEM,
                            user=prompt,
                            temperature=0.0,
                            max_tokens=900,
                            json_mode=True,
                        )
                        parsed = extract_json_payload(raw)
                        if not isinstance(parsed, dict):
                            parsed = {}
                    except Exception as exc:
                        parsed = {"verdict": "fail", "reason": f"裁判异常：{exc}"}
                    verdict = str(parsed.get("verdict") or "fail").strip().lower()
                    if verdict not in ("pass", "partial", "fail"):
                        verdict = "partial"
                    score = 1.0 if verdict == "pass" else (0.5 if verdict == "partial" else 0.0)
                    res = {
                        "id": a["id"],
                        "question": a.get("question") or "",
                        "verdict": verdict,
                        "score": score,
                        "reason": str(parsed.get("reason") or "")[:300],
                        "missing_points": list(parsed.get("missing_points") or [])[:6],
                        "wrong_points": list(parsed.get("wrong_points") or [])[:6],
                    }

                res["recommended_items"] = list(a.get("recommended_items") or [])
                res["steps"] = int(a.get("steps") or len(a.get("tool_trace") or []))
                res["elapsed_s"] = float(a.get("elapsed_s") or 0.0)
                res["answer_preview"] = str(a.get("answer") or "")[:240]
                res["citations"] = list(a.get("citations") or [])[:4]
                with done_lock:
                    done_count += 1
                    update_progress(
                        ws,
                        phase="eval_grading",
                        label="结果核验员正在独立评分",
                        done=done_count,
                        total=len(answers),
                        detail=f"已批阅 {done_count}/{len(answers)} 题",
                        running=True,
                        elapsed_s=round(time.perf_counter() - t0, 1),
                        concurrency=min(concurrency, len(answers)),
                    )
                return res

            workers = max(1, min(int(concurrency), len(answers), 10))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futs = [pool.submit(_judge_one, a) for a in answers]
                for fut in as_completed(futs):
                    r = fut.result()
                    graded_by_id[r["id"]] = r
            judge_usage = client.summary()
            merge_run_summary(ws, "eval_judge", judge_usage)
        finally:
            if owns_llm:
                client.close()

    ordered_cases = [graded_by_id[a["id"]] for a in answers if a["id"] in graded_by_id]
    n = len(ordered_cases)
    pass_cnt = sum(1 for c in ordered_cases if c["verdict"] == "pass")
    partial_cnt = sum(1 for c in ordered_cases if c["verdict"] == "partial")
    fail_cnt = sum(1 for c in ordered_cases if c["verdict"] == "fail")
    ungraded_cnt = sum(1 for c in ordered_cases if c["verdict"] == "ungraded")
    graded_cases = [c for c in ordered_cases if c["verdict"] != "ungraded"]
    graded_n = len(graded_cases)
    avg_score = round(sum(float(c["score"]) for c in graded_cases) / graded_n, 4) if graded_n > 0 else 0.0
    strict_pass_rate = round(pass_cnt / graded_n, 4) if graded_n > 0 else 0.0

    # Preserve baseline score from the first evaluation run for delta comparison
    rep_path = ws / ".modeling-state" / "eval_report.json"
    baseline_score = avg_score
    run_number = 1
    if rep_path.is_file():
        try:
            prev = json.loads(rep_path.read_text(encoding="utf-8"))
            if isinstance(prev, dict) and prev.get("suite_name") == suite_name and prev.get("baseline_score") is not None:
                baseline_score = float(prev["baseline_score"])
                run_number = int(prev.get("run_number") or 1) + 1
        except Exception:
            pass

    elapsed_s = round(time.perf_counter() - t0, 2)
    total_eval_s = round(float(answers_payload.get("elapsed_s") or 0.0) + elapsed_s, 2)

    report = {
        "ok": True,
        "suite_name": suite_name,
        "grader_mode": effective_mode,
        "run_number": run_number,
        "model_digest": answers_payload.get("model_digest") or compute_model_digest(ws),
        "total": n,
        "graded": graded_n,
        "ungraded": ungraded_cnt,
        "pass": pass_cnt,
        "partial": partial_cnt,
        "fail": fail_cnt,
        "strict_pass_rate": strict_pass_rate,
        "weighted_score": avg_score,
        "baseline_score": baseline_score,
        "score_delta": round(avg_score - baseline_score, 4),
        "answer_elapsed_s": float(answers_payload.get("elapsed_s") or 0.0),
        "grade_elapsed_s": elapsed_s,
        "total_elapsed_s": total_eval_s,
        "cache_hits": int(answers_payload.get("cache_hits") or 0),
        "judge_usage": judge_usage,
        "cases": ordered_cases,
        "updated_at": time.time(),
    }
    if ungraded_cnt > 0:
        report["warning"] = (
            f"有 {ungraded_cnt}/{n} 题缺少参考答案未参与独立裁判评分（不会自动判满分）。"
            "请结果核验员依据原始资料通过 references 或 references_file 传入标准答案后重新调用 modeling_grade_answers。"
        )
    rep_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    update_progress(
        ws,
        phase="eval_done",
        label="测试题评测完成",
        done=n,
        total=n,
        detail=(
            f"通过 {pass_cnt} · 部分通过 {partial_cnt} · 未通过 {fail_cnt}"
            + (f" · 待补参考答案 {ungraded_cnt}" if ungraded_cnt else "")
            + f"（综合分 {round(avg_score * 100, 1)}）"
        ),
        running=False,
        elapsed_s=total_eval_s,
        concurrency=concurrency,
    )
    return report
