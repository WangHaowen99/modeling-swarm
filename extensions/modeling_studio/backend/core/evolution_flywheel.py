"""Domain-Agnostic Stage 5 Evolution Flywheel (Track A: Modular Compute + Track B: QA/ABox).

Closes the gap between single-step surgical diff primitives and an autonomous,
monotonically-improving evolution loop:

1. Persistent Dev Eval Suite (`.modeling-state/dev_eval_suite.json`) + automatic
   Gate 4 builder so ANY call to `modeling_apply_surgical_diff` automatically
   enforces Dev-set non-regression / monotonic upstream lock.
2. Track A (`run_compute_flywheel`):
   - Dynamically reads `.modeling-state/compute_module_plan.json` (Tarjan SCC stages `m1..mk`).
   - Dynamically attributes Dev `expected` fields to owning stages via node names/IDs
     and stage source inspection (zero industry hardcoding).
   - Sweeps stages in topological order across bounded passes (`Pass 1`, `Pass 2`),
     feeding aggregate error diagnostics + untruncated global backbone docs +
     read-only DB reference tables + prior rollback feedback to generate surgical
     `<<<SEARCH/===/>>>REPLACE` patches.
   - Enforces all 4 hard gates via `apply_surgical_diff_with_gates`:
       Gate 1: Single-Module Write Lock
       Gate 2: Static Anti-Cheat (MD + Python AST + auto-extracted Dev tokens)
       Gate 3: Runtime Smoke + Double-Run Determinism + Dynamic +5% Perturbation
       Gate 4: Monotonic Topological Upstream Lock (Dev set ONLY; Holdout stays sealed)
3. Track B (`run_qa_flywheel`):
   - Domain-agnostic Fail-First flywheel for open-QA / ABox models.
   - Diagnoses failing/partial Dev cases against real `resource/text/` excerpts,
     proposes ONE grounded single-target edit (either a surgical `ontology/rule/*.md`
     patch OR source-cited ABox alias/item/relation enrichment), trials it in an
     isolated shadow workspace with anti-cheat + Fail-First re-eval + full Dev
     non-regression ratchet, and promotes atomically (rebuilding the ABox index)
     only when accuracy strictly improves with zero pass regressions.
"""

from __future__ import annotations

import difflib
import json
import re
import shutil
import statistics
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable

import yaml

from jiuwenswarm.extensions.modeling_studio.backend.core.abox_engine import (
    ABoxQueryEngine,
    load_jsonl,
    materialize_abox_index,
    save_jsonl,
)
from jiuwenswarm.extensions.modeling_studio.backend.core.concurrent_ops import update_progress
from jiuwenswarm.extensions.modeling_studio.backend.core.eval_runner import (
    batch_answer_cases,
    grade_eval_answers,
    normalize_eval_cases,
)
from jiuwenswarm.extensions.modeling_studio.backend.core.evolution_guard import (
    evaluate_monotonic_stage_gate,
    scan_workspace_anticheat,
)
from jiuwenswarm.extensions.modeling_studio.backend.core.runtime import (
    execute_compute_unit,
    open_readonly_snapshot,
)
from jiuwenswarm.extensions.modeling_studio.backend.core.session_llm import (
    SessionLLMClient,
    extract_json_payload,
    merge_run_summary,
)
from jiuwenswarm.extensions.modeling_studio.backend.core.surgical_diff import (
    apply_search_replace_hunks,
    apply_surgical_diff_with_gates,
    parse_search_replace_hunks,
)

DEV_SUITE_FILE = "dev_eval_suite.json"
FLYWHEEL_HISTORY_FILE = "flywheel_history.json"


# ---------------------------------------------------------------------------
# Persistent Dev Eval Suite & Auto-Extracted Anti-Cheat Tokens
# ---------------------------------------------------------------------------



def _safe_line_int(val: Any, default: int = 1) -> int:
    """Safely parse LLM line numbers such as 12, '12', 'L12', or 'L12-L20'."""
    if isinstance(val, int) and not isinstance(val, bool):
        return max(1, val)
    if val is None:
        return max(1, int(default))
    m = re.search(r"\d+", str(val))
    return max(1, int(m.group(0))) if m else max(1, int(default))


def save_dev_eval_suite(
    workspace: Path,
    cases: list[dict[str, Any]],
    *,
    mode: str = "auto",
    unit_name: str = "",
    suite_name: str = "开发调优题集 (Dev)",
    smoke_params: dict[str, Any] | None = None,
    forbidden_tokens: list[str] | None = None,
) -> dict[str, Any]:
    """Persist normalized Dev-only cases so Gate 4 and the flywheel share a single source of truth."""
    ws = Path(workspace).resolve()
    norm_cases = normalize_eval_cases(cases)
    resolved_mode = mode
    if resolved_mode == "auto":
        has_compute_expected = any(
            isinstance(c.get("expected"), dict) and bool(c.get("expected")) for c in norm_cases
        )
        resolved_mode = "compute_direct" if (has_compute_expected or bool(unit_name)) else "qa_agent"

    auto_tokens = extract_forbidden_eval_tokens(norm_cases)
    merged_tokens = sorted(set(auto_tokens) | {str(t).strip() for t in (forbidden_tokens or []) if len(str(t).strip()) >= 4})

    payload = {
        "suite_name": suite_name,
        "mode": resolved_mode,
        "unit_name": unit_name,
        "smoke_params": smoke_params or {},
        "forbidden_tokens": merged_tokens[:80],
        "cases": norm_cases,
        "saved_at": time.time(),
    }
    st_dir = ws / ".modeling-state"
    st_dir.mkdir(parents=True, exist_ok=True)
    (st_dir / DEV_SUITE_FILE).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload


def load_dev_eval_suite(workspace: Path) -> dict[str, Any] | None:
    p = Path(workspace).resolve() / ".modeling-state" / DEV_SUITE_FILE
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) and data.get("cases") else None
    except Exception:
        return None


def load_flywheel_history(workspace: Path) -> dict[str, Any] | None:
    p = Path(workspace).resolve() / ".modeling-state" / FLYWHEEL_HISTORY_FILE
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _save_flywheel_history(workspace: Path, history: dict[str, Any]) -> None:
    st_dir = Path(workspace).resolve() / ".modeling-state"
    st_dir.mkdir(parents=True, exist_ok=True)
    (st_dir / FLYWHEEL_HISTORY_FILE).write_text(
        json.dumps(history, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def extract_forbidden_eval_tokens(cases: list[dict[str, Any]]) -> list[str]:
    """Auto-extract case-specific high-entropy tokens (numeric targets, case IDs, dates) for anti-cheat."""
    tokens: set[str] = set()
    for c in cases:
        cid = str(c.get("id") or "").strip()
        if len(cid) >= 4 and re.search(r"\d", cid):
            tokens.add(cid)
        expected = c.get("expected")
        if isinstance(expected, dict):
            for v in expected.values():
                val = v.get("value") if isinstance(v, dict) and "value" in v else v
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    fv = float(val)
                    # High-precision decimals or large exact integers (skip generic constants like 0, 1, 100)
                    if abs(fv) >= 1000 and abs(fv) not in (1000.0, 10000.0, 100000.0):
                        tokens.add(str(int(round(fv))))
                    elif abs(fv) > 10 and (fv % 1 != 0):
                        s2 = f"{fv:.2f}"
                        if not s2.endswith(".00") and not s2.endswith(".50"):
                            tokens.add(s2)
        q = str(c.get("question") or "")
        # Extract distinctive full dates, high-precision decimals, 5+ digit numbers, or org codes from questions
        for m in re.findall(r"\b\d{4}-\d{2}-\d{2}\b|\b\d+\.\d{3,}\b|\b\d{5,}\b", q):
            tokens.add(m)
        for m in re.findall(r"[A-Z]{3,6}(?:集团|公司|中心)", q):
            tokens.add(m)
    return sorted(tokens)[:60]


# ---------------------------------------------------------------------------
# Generic Compute Stage Discovery, Field Attribution & Deterministic Scorer
# ---------------------------------------------------------------------------


def _normalize_entity_token(name: str) -> str:
    """Strip common numbering prefixes like `1#` / `2#` and whitespace for fuzzy entity matching."""
    s = str(name or "").strip().lower()
    s = re.sub(r"^\d+\s*[#＃号\-_]", "", s).strip()
    return s


def discover_compute_stages(workspace: Path, unit_dir: Path) -> list[dict[str, Any]]:
    """Discover ordered compute stages from `.modeling-state/compute_module_plan.json` or `stages/*.py`."""
    ws = Path(workspace).resolve()
    plan_path = ws / ".modeling-state" / "compute_module_plan.json"
    modules: list[dict[str, Any]] = []
    if plan_path.is_file():
        try:
            plan = json.loads(plan_path.read_text(encoding="utf-8"))
            for m in plan.get("modules") or []:
                rel_f = str(m.get("file") or "").strip()
                if rel_f and (unit_dir / rel_f).is_file():
                    modules.append({
                        "stage_id": str(m.get("stage_id") or Path(rel_f).stem),
                        "file": rel_f,
                        "kind": str(m.get("kind") or "open_loop_dag_layer"),
                        "title": str(m.get("title") or Path(rel_f).stem),
                        "node_ids": [str(x) for x in (m.get("node_ids") or [])],
                        "node_names": [str(x) for x in (m.get("node_names") or [])],
                    })
        except Exception:
            modules = []

    if not modules:
        sdir = unit_dir / "stages"
        if sdir.is_dir():
            py_files = sorted(p for p in sdir.glob("*.py") if p.name != "__init__.py")
            for idx, fp in enumerate(py_files, 1):
                is_last = idx == len(py_files)
                modules.append({
                    "stage_id": f"m{idx}",
                    "file": f"stages/{fp.name}",
                    "kind": "constraint_sink" if is_last else "open_loop_dag_layer",
                    "title": f"模块 {idx} · {fp.stem}",
                    "node_ids": [],
                    "node_names": [],
                })
    return modules


def attribute_expected_fields_to_stages(
    unit_dir: Path,
    stages: list[dict[str, Any]],
    expected_keys: list[str],
) -> dict[str, list[str]]:
    """Domain-agnostically attribute each Dev `expected` dot-path key to its owning Tarjan stage.

    Priority:
      1. Exact match against stage `node_names` or `node_ids`
      2. Prefix-normalized match (`2#常减压` -> `常减压`) against `node_names`
      3. Occurrence of the key leaf token inside non-sink stage Python source code
      4. Fallback to terminal `constraint_sink` (or last) stage
    """
    if not stages:
        return {}
    by_stage: dict[str, list[str]] = {s["stage_id"]: [] for s in stages}
    sink_id = next(
        (s["stage_id"] for s in stages if str(s.get("kind") or "").startswith("constraint_sink")),
        stages[-1]["stage_id"],
    )
    non_sink = [s for s in stages if s["stage_id"] != sink_id]

    stage_sources: dict[str, str] = {}
    for s in non_sink:
        fp = unit_dir / s["file"]
        stage_sources[s["stage_id"]] = fp.read_text(encoding="utf-8", errors="ignore").lower() if fp.is_file() else ""

    # Build reverse alias map from sink / solve.py literal mappings (`"node_id": "display_label"`)
    # so human-readable output labels map accurately back to the Tarjan stage owning `node_id`.
    node_id_to_stage: dict[str, str] = {}
    for s in non_sink:
        for nid in s["node_ids"]:
            if nid:
                node_id_to_stage[str(nid).strip().lower()] = s["stage_id"]
    label_to_stage: dict[str, str] = {}
    if node_id_to_stage:
        sink_files = [unit_dir / s["file"] for s in stages if s["stage_id"] == sink_id] + [unit_dir / "solve.py"]
        pair_pat = re.compile(r"['\"]([^'\"\n]{2,48})['\"]\s*:\s*['\"]([^'\"\n]{1,48})['\"]")
        for sf in sink_files:
            if not sf.is_file():
                continue
            txt = sf.read_text(encoding="utf-8", errors="ignore")
            for k_raw, v_raw in pair_pat.findall(txt):
                kl, vl = k_raw.strip().lower(), v_raw.strip().lower()
                if kl in node_id_to_stage and vl:
                    label_to_stage.setdefault(vl, node_id_to_stage[kl])
                elif vl in node_id_to_stage and kl:
                    label_to_stage.setdefault(kl, node_id_to_stage[vl])

    for key in sorted(set(expected_keys)):
        leaf = key.split(".")[-1].strip()
        leaf_low = leaf.lower()
        leaf_norm = _normalize_entity_token(leaf)
        owner: str | None = None

        # 1. Exact match on node_names / node_ids
        for s in non_sink:
            exact_pool = {n.strip().lower() for n in (s["node_names"] + s["node_ids"]) if n}
            if leaf_low in exact_pool:
                owner = s["stage_id"]
                break

        # 1b. Exact match via sink display-label -> node_id mapping
        if owner is None and leaf_low in label_to_stage:
            owner = label_to_stage[leaf_low]

        # 2. Normalized prefix-stripped or substring match on node_names
        if owner is None and len(leaf_norm) >= 2:
            for s in non_sink:
                norm_pool = [_normalize_entity_token(n) for n in s["node_names"] if n]
                if any(leaf_norm == nn or (len(nn) >= 2 and (leaf_norm in nn or nn in leaf_norm)) for nn in norm_pool):
                    owner = s["stage_id"]
                    break

        # 3. Source-code ownership check across non-sink stages (prefer explicit assignment/write producer!)
        if owner is None and len(leaf_low) >= 1:
            write_pat = re.compile(
                rf"['\"]{re.escape(leaf_low)}['\"]\s*(?:\]\s*[+\-*/]?=|\s*:)",
            )
            writers = [s["stage_id"] for s in non_sink if write_pat.search(stage_sources[s["stage_id"]])]
            if writers:
                owner = writers[0]
            elif len(leaf_low) >= 2:
                matched_stages = [
                    s["stage_id"]
                    for s in non_sink
                    if f'"{leaf_low}"' in stage_sources[s["stage_id"]]
                    or f"'{leaf_low}'" in stage_sources[s["stage_id"]]
                    or (len(leaf_norm) >= 2 and leaf_norm in stage_sources[s["stage_id"]])
                ]
                if matched_stages:
                    owner = matched_stages[0]

        # 4. Terminal sink / global constraint stage
        if owner is None:
            owner = sink_id
        by_stage[owner].append(key)

    return by_stage


def _lookup_output_field(output: Any, key: str) -> Any:
    """Resolve dot-path keys (including case-insensitive / normalized leaf fallback) from compute output."""
    if not isinstance(output, dict):
        return None
    if key in output:
        return output[key]
    cur: Any = output
    parts = key.split(".")
    for idx, part in enumerate(parts):
        if not isinstance(cur, dict):
            return None
        if part in cur:
            cur = cur[part]
            continue
        # Case-insensitive or prefix-stripped fallback on final leaf
        part_low = part.lower()
        found = None
        for k, v in cur.items():
            if str(k).lower() == part_low:
                found = v
                break
        if found is None and idx == len(parts) - 1:
            part_norm = _normalize_entity_token(part)
            for k, v in cur.items():
                if _normalize_entity_token(str(k)) == part_norm:
                    found = v
                    break
        if found is None:
            return None
        cur = found
    return cur


def _compare_expected_value(actual: Any, exp_spec: Any) -> dict[str, Any]:
    """Compare one actual compute value against an expected specification."""
    if isinstance(exp_spec, dict) and "value" in exp_spec:
        target = exp_spec["value"]
        tol_abs = float(exp_spec.get("tol_abs", 0.5))
        tol_rel = float(exp_spec.get("tol_rel", 0.02))
    else:
        target = exp_spec
        tol_abs = 0.5
        tol_rel = 0.02

    if actual is None:
        return {"ok": False, "expected": target, "actual": None, "err": None, "abs_err": 100.0}

    if isinstance(target, bool):
        ok = bool(actual) is target
        return {"ok": ok, "expected": target, "actual": bool(actual), "err": 0.0 if ok else 1.0, "abs_err": 0.0 if ok else 100.0}

    if isinstance(target, (int, float)) and isinstance(actual, (int, float)) and not isinstance(actual, bool):
        fv = float(actual)
        tv = float(target)
        signed = fv - tv
        diff = abs(signed)
        rel = diff / max(abs(tv), 1e-9)
        ok = diff <= tol_abs or rel <= tol_rel
        # Express normalized magnitude error so MAE is comparable across percentage & large-scale quantities
        norm_err = diff if abs(tv) <= 200.0 else rel * 100.0
        return {
            "ok": ok,
            "expected": tv,
            "actual": round(fv, 4),
            "err": round(signed, 3),
            "abs_err": round(norm_err, 3),
            "rel_pct": round(rel * 100.0, 2),
        }

    act_s = str(actual).strip()
    tgt_s = str(target).strip()
    ok = act_s.lower() == tgt_s.lower() or (
        len(_normalize_entity_token(tgt_s)) >= 2
        and (
            _normalize_entity_token(tgt_s) in _normalize_entity_token(act_s)
            or _normalize_entity_token(act_s) in _normalize_entity_token(tgt_s)
        )
    )
    return {"ok": ok, "expected": tgt_s, "actual": act_s, "err": None, "abs_err": 0.0 if ok else 100.0}


def evaluate_compute_unit_on_dev_cases(
    unit_dir: Path,
    snapshot_path: Path,
    dev_cases: list[dict[str, Any]],
    stages: list[dict[str, Any]],
    *,
    stage_field_map: dict[str, list[str]] | None = None,
) -> dict[str, Any]:
    """Deterministically evaluate a modular compute unit across all Dev cases with per-stage breakdowns."""
    norm_cases = normalize_eval_cases(dev_cases)
    all_expected_keys: list[str] = []
    for c in norm_cases:
        if isinstance(c.get("expected"), dict):
            all_expected_keys.extend(c["expected"].keys())

    fmap = stage_field_map or attribute_expected_fields_to_stages(unit_dir, stages, all_expected_keys)
    key_to_stage: dict[str, str] = {}
    for sid, keys in fmap.items():
        for k in keys:
            key_to_stage[k] = sid

    crashes = 0
    case_results: list[dict[str, Any]] = []
    stage_field_records: dict[str, dict[str, list[dict[str, Any]]]] = {
        s["stage_id"]: {} for s in stages
    }
    overall_hits = 0
    overall_total = 0
    overall_abs_errs: list[float] = []

    for c in norm_cases:
        params = c.get("params") if isinstance(c.get("params"), dict) else {}
        expected = c.get("expected") if isinstance(c.get("expected"), dict) else {}
        try:
            res = execute_compute_unit(unit_dir, snapshot_path, params)
            output = res.get("output") if isinstance(res, dict) else None
            crashed = not isinstance(output, dict)
            err_msg = "" if not crashed else "输出不是结构化字典"
        except Exception as exc:
            output = None
            crashed = True
            err_msg = f"{type(exc).__name__}: {exc}"

        if crashed:
            crashes += 1
            case_results.append({
                "id": c["id"],
                "crashed": True,
                "error": err_msg,
                "score": 0.0,
                "hits": 0,
                "total": len(expected),
            })
            for k in expected:
                overall_total += 1
                overall_abs_errs.append(100.0)
                sid = key_to_stage.get(k, stages[-1]["stage_id"] if stages else "m1")
                stage_field_records.setdefault(sid, {}).setdefault(k, []).append({
                    "ok": False, "expected": None, "actual": None, "err": None, "abs_err": 100.0,
                })
            continue

        c_hits = 0
        c_total = 0
        checks: list[dict[str, Any]] = []
        for k, exp_spec in expected.items():
            actual = _lookup_output_field(output, k)
            cmp = _compare_expected_value(actual, exp_spec)
            c_total += 1
            overall_total += 1
            if cmp["ok"]:
                c_hits += 1
                overall_hits += 1
            overall_abs_errs.append(float(cmp["abs_err"]))
            sid = key_to_stage.get(k, stages[-1]["stage_id"] if stages else "m1")
            stage_field_records.setdefault(sid, {}).setdefault(k, []).append(cmp)
            checks.append({"field": k, **cmp})

        case_results.append({
            "id": c["id"],
            "crashed": False,
            "score": round(c_hits / max(c_total, 1), 4),
            "hits": c_hits,
            "total": c_total,
            "checks": checks,
        })

    stage_scores: dict[str, dict[str, Any]] = {}
    sink_id = next(
        (s["stage_id"] for s in stages if str(s.get("kind") or "").startswith("constraint_sink")),
        stages[-1]["stage_id"] if stages else "m1",
    )

    for s in stages:
        sid = s["stage_id"]
        f_recs = stage_field_records.get(sid) or {}
        s_hits = 0
        s_total = 0
        s_abs_errs: list[float] = []
        breakdown: dict[str, dict[str, Any]] = {}

        for field_key, recs in sorted(f_recs.items()):
            fh = sum(1 for r in recs if r["ok"])
            ft = len(recs)
            s_hits += fh
            s_total += ft
            abs_list = [float(r["abs_err"]) for r in recs]
            s_abs_errs.extend(abs_list)
            signed_list = [float(r["err"]) for r in recs if isinstance(r.get("err"), (int, float))]
            mismatches = [
                f"expected={r['expected']} vs actual={r['actual']}"
                for r in recs
                if not r["ok"] and r.get("err") is None
            ]
            item_stat: dict[str, Any] = {
                "hits": fh,
                "total": ft,
                "acc": round(fh / max(ft, 1), 4),
                "mae": round(statistics.mean(abs_list), 2) if abs_list else 0.0,
            }
            if signed_list:
                item_stat["avg_signed_err"] = round(statistics.mean(signed_list), 2)
                item_stat["min_err"] = round(min(signed_list), 2)
                item_stat["max_err"] = round(max(signed_list), 2)
                act_nums = [float(r["actual"]) for r in recs if isinstance(r.get("actual"), (int, float)) and not isinstance(r.get("actual"), bool)]
                exp_nums = [float(r["expected"]) for r in recs if isinstance(r.get("expected"), (int, float)) and not isinstance(r.get("expected"), bool)]
                if act_nums and exp_nums:
                    m_act = statistics.mean(act_nums)
                    m_exp = statistics.mean(exp_nums)
                    item_stat["mean_actual"] = round(m_act, 2)
                    item_stat["mean_expected"] = round(m_exp, 2)
                    if abs(m_exp) > 1e-9:
                        item_stat["actual_to_expected_ratio"] = round(m_act / m_exp, 4)
            if mismatches:
                item_stat["mismatches_sample"] = mismatches[:5]
            breakdown[field_key] = item_stat

        # Terminal constraint/normalization sink stage also incorporates overall composite accuracy
        # so fixing shared normalization denominators visibly scores as improvement on the sink stage.
        if sid == sink_id and overall_total > s_total:
            global_acc = overall_hits / max(overall_total, 1)
            global_mae = statistics.mean(overall_abs_errs) if overall_abs_errs else 0.0
            own_acc = s_hits / max(s_total, 1) if s_total > 0 else global_acc
            blended_acc = 0.55 * own_acc + 0.45 * global_acc
            blended_mae = (0.55 * (statistics.mean(s_abs_errs) if s_abs_errs else global_mae)) + (0.45 * global_mae)
            breakdown["_global_all_fields"] = {
                "hits": overall_hits,
                "total": overall_total,
                "acc": round(global_acc, 4),
                "mae": round(global_mae, 2),
            }
            stage_scores[sid] = {
                "stage_id": sid,
                "acc": round(blended_acc, 4),
                "hits": s_hits,
                "total": s_total,
                "mae": round(blended_mae, 2),
                "breakdown": breakdown,
            }
        else:
            stage_scores[sid] = {
                "stage_id": sid,
                "acc": round(s_hits / max(s_total, 1), 4) if s_total > 0 else 1.0,
                "hits": s_hits,
                "total": s_total,
                "mae": round(statistics.mean(s_abs_errs), 2) if s_abs_errs else 0.0,
                "breakdown": breakdown,
            }

    composite = round(overall_hits / max(overall_total, 1), 4) if overall_total > 0 else (
        round(sum(1 for c in case_results if not c["crashed"]) / max(len(case_results), 1), 4)
    )
    return {
        "composite_score": composite,
        "overall_hits": overall_hits,
        "overall_total": overall_total,
        "overall_mae": round(statistics.mean(overall_abs_errs), 2) if overall_abs_errs else 0.0,
        "crash_rate": round(crashes / max(len(norm_cases), 1), 4),
        "crashes": crashes,
        "total_cases": len(norm_cases),
        "stage_scores": stage_scores,
        "stage_field_map": fmap,
        "case_results": case_results,
    }


def _find_unit_dir_for_rel_path(workspace: Path, rel_path: str) -> Path | None:
    ws = Path(workspace).resolve()
    cur = (ws / rel_path).resolve().parent
    while cur.is_relative_to(ws) and cur != ws:
        if (cur / "compute.yaml").is_file():
            return cur
        cur = cur.parent
    return None


def build_dev_eval_gate_for_file(
    workspace: Path,
    target_rel: str,
    *,
    dev_suite: dict[str, Any] | None = None,
    locked_upstream_scores: dict[str, dict[str, float]] | None = None,
    baseline_eval: dict[str, Any] | None = None,
    stage_field_map: dict[str, list[str]] | None = None,
) -> tuple[Callable[[Path], dict[str, Any]] | None, dict[str, Any]]:
    """Auto-build Gate 4 (Dev-set Monotonic Upstream Lock) for `modeling_apply_surgical_diff`."""
    ws = Path(workspace).resolve()
    suite = dev_suite or load_dev_eval_suite(ws)
    if not suite or suite.get("mode") != "compute_direct" or not suite.get("cases"):
        return None, {}

    unit_dir = _find_unit_dir_for_rel_path(ws, target_rel)
    snap_path = ws / "resource" / "snapshot.sqlite"
    if unit_dir is None or not snap_path.is_file():
        return None, {}

    stages = discover_compute_stages(ws, unit_dir)
    if not stages:
        return None, {}

    rel_in_unit = (ws / target_rel).resolve().relative_to(unit_dir).as_posix()
    stage_idx = next((i for i, s in enumerate(stages) if s["file"] == rel_in_unit), -1)
    if stage_idx < 0:
        stage_id = stages[-1]["stage_id"]
        upstream_ids = [s["stage_id"] for s in stages[:-1]]
    else:
        stage_id = stages[stage_idx]["stage_id"]
        upstream_ids = [s["stage_id"] for s in stages[:stage_idx]]

    base_ev = baseline_eval or evaluate_compute_unit_on_dev_cases(
        unit_dir, snap_path, suite["cases"], stages, stage_field_map=stage_field_map,
    )
    fmap = base_ev.get("stage_field_map") or stage_field_map

    # Only lock upstream stages that have a meaningful baseline (>= 0.30) or explicit lock
    effective_before = dict(base_ev["stage_scores"])
    if locked_upstream_scores:
        for uid, sc in locked_upstream_scores.items():
            effective_before[uid] = sc
        locked_ids = [uid for uid in upstream_ids if uid in locked_upstream_scores]
    else:
        locked_ids = [
            uid for uid in upstream_ids
            if float((effective_before.get(uid) or {}).get("acc", 0.0)) >= 0.30
        ]

    sink_id = next(
        (s["stage_id"] for s in stages if str(s.get("kind") or "").startswith("constraint_sink")),
        stages[-1]["stage_id"],
    )

    def _gate_fn(shadow_unit_dir: Path) -> dict[str, Any]:
        cand_ev = evaluate_compute_unit_on_dev_cases(
            shadow_unit_dir, snap_path, suite["cases"], stages, stage_field_map=fmap,
        )
        if cand_ev["crash_rate"] > base_ev["crash_rate"] + 1e-6:
            return {
                "passed": False,
                "decision": "ROLLBACK",
                "reasons": [f"Dev 集崩溃率上升（{base_ev['crash_rate']:.1%} → {cand_ev['crash_rate']:.1%}）"],
                "candidate_eval": cand_ev,
            }
        gate = evaluate_monotonic_stage_gate(
            stage_id=stage_id,
            upstream_stage_ids=locked_ids,
            before_stage_scores=effective_before,
            after_stage_scores=cand_ev["stage_scores"],
        )
        # Allow terminal constraint/normalization sink stage to promote when global composite score
        # improves meaningfully (> +0.01) with zero upstream regressions.
        if (
            not gate["passed"]
            and stage_id == sink_id
            and not gate["upstream_regressions"]
            and cand_ev["composite_score"] > base_ev["composite_score"] + 0.01
        ):
            gate["passed"] = True
            gate["decision"] = "PROMOTE"
            gate["reasons"] = []

        gate["baseline_composite"] = base_ev["composite_score"]
        gate["candidate_composite"] = cand_ev["composite_score"]
        gate["candidate_eval"] = cand_ev
        return gate

    meta = {
        "stage_id": stage_id,
        "upstream_ids": locked_ids,
        "baseline_eval": base_ev,
        "smoke_params": suite.get("smoke_params") or (
            suite["cases"][0].get("params") if suite["cases"] and isinstance(suite["cases"][0].get("params"), dict) else {}
        ),
        "forbidden_tokens": list(suite.get("forbidden_tokens") or []),
    }
    return _gate_fn, meta


# ---------------------------------------------------------------------------
# Context Builders for Track A Compute Flywheel (100% Domain-Agnostic)
# ---------------------------------------------------------------------------


def _build_db_reference_context(
    snapshot_path: Path,
    *,
    stage: dict[str, Any] | None = None,
    unit_dir: Path | None = None,
    max_chars: int = 36000,
) -> str:
    """Dump stage-focused reference rows from read-only snapshot.sqlite annotated with exact `ctx.query("<view>")` names."""
    if not snapshot_path.is_file():
        return "(无只读数据快照)"

    # Map every declared data_view in compute.yaml -> underlying SQLite table
    table_to_views: dict[str, list[str]] = {}
    view_tables: list[str] = []
    if unit_dir is not None and (unit_dir / "compute.yaml").is_file():
        try:
            cfg = yaml.safe_load((unit_dir / "compute.yaml").read_text(encoding="utf-8")) or {}
            dviews = cfg.get("data_views") or {}
            if isinstance(dviews, dict):
                for vname, sql in dviews.items():
                    for m in re.findall(r"\bFROM\s+[\"`]?([A-Za-z0-9_]+)[\"`]?", str(sql), re.I):
                        table_to_views.setdefault(m, []).append(str(vname))
                        if m not in view_tables:
                            view_tables.append(m)
        except Exception:
            pass

    stage_tokens: list[str] = []
    if stage:
        for tok in list(stage.get("node_ids") or []) + list(stage.get("node_names") or []):
            t = str(tok or "").strip().lower()
            if len(t) >= 2 and t not in stage_tokens:
                stage_tokens.append(t)
            nt = _normalize_entity_token(t)
            if len(nt) >= 2 and nt not in stage_tokens:
                stage_tokens.append(nt)

    conn = open_readonly_snapshot(snapshot_path)
    try:
        all_tables = [
            str(r[0])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall()
        ]
        # When compute.yaml declares data_views, ONLY expose accessible tables so the LLM never queries undeclared tables
        ordered_tables = (
            [t for t in view_tables if t in all_tables]
            if view_tables
            else all_tables
        )
        blocks: list[str] = []
        used_chars = 0
        for tb in ordered_tables:
            cnt = int(conn.execute(f'SELECT COUNT(*) FROM "{tb}"').fetchone()[0])
            cols = [str(r[1]) for r in conn.execute(f'PRAGMA table_info("{tb}")').fetchall()]
            if cnt <= 60:
                rows = [dict(r) for r in conn.execute(f'SELECT * FROM "{tb}"').fetchall()]
                note = f"all {cnt} rows"
            else:
                all_rows = [dict(r) for r in conn.execute(f'SELECT * FROM "{tb}"').fetchall()]
                if stage_tokens:
                    matched = [
                        row for row in all_rows
                        if any(tok in json.dumps(row, ensure_ascii=False).lower() for tok in stage_tokens)
                    ]
                    if matched:
                        rows = matched[:110]
                        note = f"stage-matched {len(rows)}/{cnt} rows"
                    else:
                        rows = all_rows[:30]
                        note = f"sample {len(rows)}/{cnt} rows"
                else:
                    rows = all_rows[:45]
                    note = f"sample {len(rows)}/{cnt} rows"
            vnames = table_to_views.get(tb) or []
            access_tag = (
                " / ".join(f'ctx.query("{vn}")' for vn in vnames)
                if vnames
                else f"table `{tb}`"
            )
            blk = f"### {access_tag} → table `{tb}` ({note}, cols={cols})\n{json.dumps(rows, ensure_ascii=False)}"
            if used_chars + len(blk) > max_chars and blocks:
                if len(blk) > 3500:
                    blk = blk[:3500] + "... (truncated)"
                if used_chars + len(blk) > max_chars:
                    continue
            blocks.append(blk)
            used_chars += len(blk) + 2
        return "\n\n".join(blocks)[:max_chars]
    finally:
        conn.close()


def _collect_stage_docs_and_cards(
    workspace: Path,
    stage: dict[str, Any],
    max_doc_chars: int = 96000,
) -> tuple[str, str]:
    """Collect untruncated global backbone docs (smallest dense rule docs first) + stage-relevant parameter cards."""
    ws = Path(workspace).resolve()
    route_path = ws / ".modeling-state" / "corpus_route.json"
    backbone_items: list[tuple[int, str, str]] = []
    cards: list[dict[str, Any]] = []

    if route_path.is_file():
        try:
            cr = json.loads(route_path.read_text(encoding="utf-8"))
            seen_rel: set[str] = set()
            raw_list = list(cr.get("global_backbone_docs") or [])
            if not raw_list:
                raw_list = [d for d in (cr.get("documents") or []) if d.get("role") == "global_backbone"]
            for d in raw_list:
                rel = str(d.get("file") or d.get("text_file") or "")
                if not rel or rel in seen_rel:
                    continue
                fp = ws / rel
                if fp.is_file():
                    seen_rel.add(rel)
                    txt = fp.read_text(encoding="utf-8", errors="ignore")
                    backbone_items.append((len(txt), fp.name, txt))
            cards = list(cr.get("parameter_cards") or [])
        except Exception:
            pass

    if not cards:
        pc_path = ws / ".modeling-state" / "parameter_cards.json"
        if pc_path.is_file():
            try:
                loaded_pc = json.loads(pc_path.read_text(encoding="utf-8"))
                if isinstance(loaded_pc, list):
                    cards = loaded_pc
                elif isinstance(loaded_pc, dict) and isinstance(loaded_pc.get("cards"), list):
                    cards = loaded_pc["cards"]
            except Exception:
                pass

    # Smallest high-density rule/dictionary/strategy docs FIRST so they are never pushed out by one giant doc
    backbone_items.sort(key=lambda item: item[0])
    backbone_texts = [f"=== {name} (UNTRUNCATED) ===\n{txt}" for _, name, txt in backbone_items]

    if not backbone_texts:
        for sub in ("rule", "operation", "metric"):
            sdir = ws / "ontology" / sub
            if sdir.is_dir():
                for md in sorted(sdir.glob("*.md"))[:12]:
                    backbone_texts.append(f"=== {md.name} ===\n{md.read_text(encoding='utf-8', errors='ignore')[:4000]}")

    node_tokens = [
        _normalize_entity_token(n) for n in (stage.get("node_names") or []) if len(_normalize_entity_token(n)) >= 2
    ] + [str(n).strip().lower() for n in (stage.get("node_ids") or []) if len(str(n).strip()) >= 2]
    if cards and node_tokens:
        matched_cards = [
            c for c in cards
            if any(
                tok in (str(c.get("entity_name", "")) + " " + str(c.get("source_doc", "")) + " " + json.dumps(c, ensure_ascii=False)).lower()
                for tok in node_tokens
            )
        ]
        selected_cards = matched_cards if matched_cards else cards[:20]
    else:
        selected_cards = cards[:20]

    docs_str = "\n\n".join(backbone_texts)[:max_doc_chars]
    cards_str = json.dumps(selected_cards, ensure_ascii=False, indent=2)[:14000] if selected_cards else "[]"
    return docs_str, cards_str


CASE_COMPILER_SYSTEM = """你是领域无关的【结构化计算测试用例编译器】。
根据给定计算模块的 `input_schema`、`allowed_expected_keys`（由 `solve.py` 实时输出提取的严格白名单键名与样例类型）以及数据库基础枚举值，
将单条自然语言测试题 `(question, groundTruth)` 严格解析为 JSON：
{
  "params": { ...严格对齐 input_schema 字段名与类型... },
  "expected": { "<必须严格取自 allowed_expected_keys>": 数值或布尔或字符串 }
}
铁律：
1. `params` 必须严格对齐 `input_schema` 与 `solve.py` 里的默认样例结构；不要凭空发明 schema 里没有的顶层字段。
2. `expected` 里的每一个键名**必须逐字精确取自给定的 `allowed_expected_keys` 白名单**！严禁自创其他前缀或中文/英文别名（任何不在白名单内的键都会被丢弃）。
3. 数值量纲必须与 `allowed_expected_keys` 对应的样例值保持一致（若样例为 0~100 百分数如 96.77，就填 94.82 而非 0.9482；去除千分位逗号如 100,208 → 100208）；若样例为 bool（true/false），可行/不可行就填 true/false；字符串枚举与样例风格一致。
4. 只提取 groundTruth 中明确给出且在 `allowed_expected_keys` 中的字段；只输出合法 JSON 对象。"""


def _extract_allowed_output_keys(sample_output: Any) -> dict[str, Any]:
    """Flatten live `solve.py` output into `{dot.path.key: sample_scalar_value}` skipping debug traces."""
    allowed: dict[str, Any] = {}

    def _walk(prefix: str, obj: Any, depth: int) -> None:
        if depth > 4:
            return
        if isinstance(obj, dict):
            for k, v in obj.items():
                ks = str(k)
                if depth == 0 and ks in ("stage_trace", "debug", "trace", "_meta"):
                    continue
                nxt = f"{prefix}.{ks}" if prefix else ks
                if isinstance(v, (bool, int, float, str)) or v is None:
                    allowed[nxt] = v
                elif isinstance(v, dict):
                    _walk(nxt, v, depth + 1)

    if isinstance(sample_output, dict):
        _walk("", sample_output, 0)
    return allowed


def compile_text_cases_for_compute(
    workspace: Path,
    unit_dir: Path,
    snap_path: Path,
    cases: list[dict[str, Any]],
    *,
    llm: SessionLLMClient,
    concurrency: int = 6,
) -> list[dict[str, Any]]:
    """Compile raw `{question, groundTruth}` text cases into `{params, expected}` strictly aligned to live output keys."""
    needs_compile = [
        i for i, c in enumerate(cases)
        if not (isinstance(c.get("params"), dict) and c.get("params") and isinstance(c.get("expected"), dict) and c.get("expected"))
        and bool(str(c.get("question") or "").strip())
        and bool(str(c.get("reference") or c.get("groundTruth") or "").strip())
    ]
    if not needs_compile:
        return cases

    cfg_text = (unit_dir / "compute.yaml").read_text(encoding="utf-8", errors="ignore") if (unit_dir / "compute.yaml").is_file() else ""
    solve_head = (unit_dir / "solve.py").read_text(encoding="utf-8", errors="ignore")[:2500] if (unit_dir / "solve.py").is_file() else ""
    try:
        sample_run = execute_compute_unit(unit_dir, snap_path, {})
    except Exception:
        sample_run = {}
    sample_output = (
        sample_run.get("output")
        if isinstance(sample_run, dict) and isinstance(sample_run.get("output"), dict)
        else {}
    )
    allowed_keys_map = _extract_allowed_output_keys(sample_output)
    allowed_leaf_to_key: dict[str, str] = {}
    for ak in allowed_keys_map:
        leaf = ak.split(".")[-1].strip().lower()
        allowed_leaf_to_key.setdefault(leaf, ak)
        allowed_leaf_to_key.setdefault(_normalize_entity_token(leaf), ak)

    allowed_spec_json = json.dumps(allowed_keys_map, ensure_ascii=False, indent=2)
    lookup_ctx = _build_db_reference_context(snap_path, unit_dir=unit_dir, max_chars=7000)

    out_cases = [dict(c) for c in cases]

    def _compile_one(idx: int) -> tuple[int, dict[str, Any]]:
        c = out_cases[idx]
        prompt = (
            f"【compute.yaml】\n```yaml\n{cfg_text[:2500]}\n```\n\n"
            f"【solve.py 入口参考（注意 params 默认字段格式）】\n```python\n{solve_head}\n```\n\n"
            f"【allowed_expected_keys 白名单及样例值（expected 只能使用下列精确键名！）】\n```json\n{allowed_spec_json}\n```\n\n"
            f"【数据库基础枚举参考】\n{lookup_ctx[:4500]}\n\n"
            f"【待解析测试题 {c['id']}】\n"
            f"Question:\n{c.get('question', '')}\n\n"
            f"GroundTruth:\n{c.get('reference') or c.get('groundTruth') or ''}\n\n"
            f"请输出包含 `params` 和 `expected`（仅限白名单键名）的严格 JSON。"
        )
        raw = llm.chat(
            stage="flywheel_case_compile",
            system=CASE_COMPILER_SYSTEM,
            user=prompt,
            temperature=0.0,
            max_tokens=2800,
            json_mode=True,
        )
        parsed = extract_json_payload(raw)
        if not isinstance(parsed, dict):
            return idx, c
        params = parsed.get("params")
        expected = parsed.get("expected")
        updated = dict(c)
        if isinstance(params, dict) and params:
            updated["params"] = params
        if isinstance(expected, dict) and expected:
            flat_exp: dict[str, Any] = {}

            def _flatten(prefix: str, obj: Any) -> None:
                if isinstance(obj, dict) and "value" not in obj:
                    for k, v in obj.items():
                        _flatten(f"{prefix}.{k}" if prefix else str(k), v)
                elif prefix:
                    flat_exp[prefix] = obj

            _flatten("", expected)
            # Strictly canonicalize keys against allowed_keys_map when available
            if allowed_keys_map:
                canon_exp: dict[str, Any] = {}
                for k, v in flat_exp.items():
                    if v is None:
                        continue
                    if k in allowed_keys_map:
                        canon_exp[k] = v
                    else:
                        leaf = k.split(".")[-1].strip().lower()
                        mapped = allowed_leaf_to_key.get(leaf) or allowed_leaf_to_key.get(_normalize_entity_token(leaf))
                        if mapped:
                            canon_exp.setdefault(mapped, v)
                if canon_exp:
                    updated["expected"] = canon_exp
            elif flat_exp:
                updated["expected"] = flat_exp
        return idx, updated

    with ThreadPoolExecutor(max_workers=max(1, min(concurrency, len(needs_compile)))) as pool:
        futs = [pool.submit(_compile_one, idx) for idx in needs_compile]
        for fut in as_completed(futs):
            try:
                idx, upd = fut.result()
                out_cases[idx] = upd
            except Exception:
                pass
    return out_cases


COMPUTE_FLYWHEEL_SYSTEM = """你是 Stage 5【模块化计算演化飞轮 · 小步精准 Diff 修复工程师】。
严格遵守以下物理隔离与反作弊铁律：
1. 本次你只能修改【指定的这 1 个阶段文件】（`solve.py`、`compute.yaml` 及其他阶段文件被单模块写锁物理锁定，严禁改动）。
2. 严禁硬编码测试样例日期、题号、输入数值或查表答案（AST 静态反作弊 + 动态 +5% 参数微扰门禁会立即回滚）。所有参数、收率、系数、上下限与路由关系必须从只读数据库视图 `ctx.query(...)` 和通用机理公式计算。
3. 仔细对照【当前模块 Dev 集分项误差统计（平均有符号误差 / MAE / 错配摘要）】、【真实只读数据库表数据】与【未截断业务机理文档】，找出真正的计算公式、路由分流、回流迭代、系数位置或分母归一化偏差。
4. 保持与 `solve.py` 和上下游阶段文件的 `state` 共享数据结构 100% 兼容，不得破坏已锁定的上游模块。
5. 输出格式：严格输出 1~5 个局部手术刀 Diff 块（`SEARCH` 段必须与当前文件原文逐字精确匹配）：
<<<SEARCH
当前文件中的精确旧代码片段
===
修复后的新代码片段
>>>REPLACE"""


def _extract_or_wrap_stage_patch(orig_code: str, raw_llm: str) -> str:
    """Prefer explicit SEARCH/REPLACE hunks; if LLM returned a single `run_stage` Python block, wrap cleanly."""
    if parse_search_replace_hunks(raw_llm):
        return raw_llm
    blocks = re.findall(r"```python[^\n]*\n(.*?)```", str(raw_llm or ""), re.DOTALL | re.IGNORECASE)
    for blk in blocks:
        cand = blk.strip() + "\n"
        if "def run_stage" in cand and orig_code.strip():
            # Convert full module replacement into minimal contiguous SEARCH/REPLACE hunk
            old_lines = orig_code.splitlines()
            new_lines = cand.splitlines()
            sm = difflib.SequenceMatcher(None, old_lines, new_lines)
            opcodes = [op for op in sm.get_opcodes() if op[0] != "equal"]
            if not opcodes:
                return ""
            i1 = max(0, opcodes[0][1] - 1)
            i2 = min(len(old_lines), opcodes[-1][2] + 1)
            j1 = max(0, opcodes[0][3] - 1)
            j2 = min(len(new_lines), opcodes[-1][4] + 1)
            search_seg = "\n".join(old_lines[i1:i2])
            replace_seg = "\n".join(new_lines[j1:j2])
            if search_seg and orig_code.count(search_seg) == 1:
                return f"<<<SEARCH\n{search_seg}\n===\n{replace_seg}\n>>>REPLACE"
    return raw_llm


# ---------------------------------------------------------------------------
# Track A: Autonomous Compute Evolution Flywheel
# ---------------------------------------------------------------------------


def run_compute_flywheel(
    workspace: Path,
    dev_cases: list[dict[str, Any]],
    *,
    unit_name: str = "",
    session_id: str | None = None,
    llm: SessionLLMClient | None = None,
    max_passes: int = 2,
    attempts_per_stage: int = 2,
    target_stage_acc: float = 0.94,
    max_total_attempts: int = 16,
    suite_name: str = "开发调优题集 (Dev)",
    smoke_params: dict[str, Any] | None = None,
    forbidden_tokens: list[str] | None = None,
    on_commit: Callable[[dict[str, Any]], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Autonomous topological Stage 5 flywheel over `compute/<unit>/stages/m1..mk.py`."""
    t0 = time.perf_counter()
    ws = Path(workspace).resolve()
    snap_path = ws / "resource" / "snapshot.sqlite"
    if not snap_path.is_file():
        return {"ok": False, "error": "工作区缺少只读数据快照 resource/snapshot.sqlite。"}

    cdir = ws / "compute"
    ymls = sorted(cdir.glob("*/compute.yaml")) if cdir.is_dir() else []
    if not ymls:
        return {"ok": False, "error": "工作区尚未生成可执行计算单元。"}
    unit_dir = (cdir / unit_name) if unit_name and (cdir / unit_name / "compute.yaml").is_file() else ymls[0].parent
    resolved_unit = unit_dir.name

    stages = discover_compute_stages(ws, unit_dir)
    if not stages:
        return {"ok": False, "error": f"计算单元 `{resolved_unit}` 下未找到 stages/*.py 模块文件。"}

    norm_cases = normalize_eval_cases(dev_cases)
    if not norm_cases:
        return {"ok": False, "error": "Dev 测试题列表为空。"}

    owns_llm = llm is None
    client = llm or SessionLLMClient.for_expert(session_id, 'compute_engineer', cancel_event=cancel_event)

    # Auto-compile raw text `{question, groundTruth}` cases into structured `{params, expected}` once
    norm_cases = compile_text_cases_for_compute(
        ws, unit_dir, snap_path, norm_cases, llm=client,
    )

    inferred_smoke = smoke_params
    if not inferred_smoke:
        meta_p = ws / ".modeling-state" / f"compute_unit_{resolved_unit}.json"
        if meta_p.is_file():
            try:
                inferred_smoke = json.loads(meta_p.read_text(encoding="utf-8")).get("smoke_params")
            except Exception:
                inferred_smoke = None
    if not inferred_smoke:
        first_p = norm_cases[0].get("params")
        inferred_smoke = first_p if isinstance(first_p, dict) else {}

    suite_payload = save_dev_eval_suite(
        ws,
        norm_cases,
        mode="compute_direct",
        unit_name=resolved_unit,
        suite_name=suite_name,
        smoke_params=inferred_smoke,
        forbidden_tokens=forbidden_tokens,
    )
    all_forbidden = list(suite_payload["forbidden_tokens"])

    base_eval = evaluate_compute_unit_on_dev_cases(unit_dir, snap_path, norm_cases, stages)
    if base_eval["overall_total"] == 0:
        return {
            "ok": False,
            "error": "Dev 测试题未能解析出结构化预期字段（expected），无法启动计算飞轮。",
            "track": "compute",
            "unit_name": resolved_unit,
        }
    cur_eval = base_eval
    fmap = base_eval["stage_field_map"]
    locked_upstream: dict[str, dict[str, float]] = {}

    def _snapshot_stage_files() -> dict[str, str]:
        return {
            st["file"]: (unit_dir / st["file"]).read_text(encoding="utf-8", errors="ignore")
            for st in stages
            if (unit_dir / st["file"]).is_file()
        }

    best_eval = base_eval
    best_snapshot = _snapshot_stage_files()

    rounds: list[dict[str, Any]] = []
    promoted_count = 0
    rolled_back_count = 0
    total_attempts = 0
    planned_budget = min(max_total_attempts, max_passes * len(stages) * attempts_per_stage)

    update_progress(
        ws,
        phase="stage5_flywheel",
        label="自动优化飞轮运行中",
        done=0,
        total=max(planned_budget, 1),
        detail=f"基线开发集综合分 {base_eval['composite_score']:.1%}（共 {len(stages)} 个模块）",
        running=True,
        elapsed_s=0.0,
        concurrency=1,
    )

    try:
        for pass_num in range(1, max(1, int(max_passes)) + 1):
            if total_attempts >= max_total_attempts:
                break
            if cancel_event is not None and cancel_event.is_set():
                break

            pass_threshold = target_stage_acc if pass_num == 1 else max(0.88, target_stage_acc - 0.04)

            for s_idx, st in enumerate(stages):
                if total_attempts >= max_total_attempts:
                    break
                if cancel_event is not None and cancel_event.is_set():
                    break

                sid = st["stage_id"]
                rel_in_unit = st["file"]
                rel_from_ws = f"compute/{resolved_unit}/{rel_in_unit}"
                cur_sm = cur_eval["stage_scores"].get(sid) or {"acc": 0.0, "mae": 0.0, "hits": 0, "total": 0}

                if float(cur_sm.get("acc", 0.0)) >= pass_threshold:
                    locked_upstream[sid] = {"acc": float(cur_sm["acc"]), "mae": float(cur_sm.get("mae", 0.0))}
                    rounds.append({
                        "round": len(rounds) + 1,
                        "pass": pass_num,
                        "stage_id": sid,
                        "file": rel_from_ws,
                        "decision": "LOCKED",
                        "before_composite": cur_eval["composite_score"],
                        "after_composite": cur_eval["composite_score"],
                        "before_stage_acc": cur_sm["acc"],
                        "after_stage_acc": cur_sm["acc"],
                        "note": f"已达标（{cur_sm['acc']:.1%} >= {pass_threshold:.0%}），锁定上游",
                    })
                    continue

                stage_docs, stage_cards = _collect_stage_docs_and_cards(ws, st)
                db_ref_text = _build_db_reference_context(snap_path, stage=st, unit_dir=unit_dir)
                solve_code = (unit_dir / "solve.py").read_text(encoding="utf-8", errors="ignore")
                compute_yaml_text = (unit_dir / "compute.yaml").read_text(encoding="utf-8", errors="ignore")[:2500]
                prev_attempt_note = "无（本阶段首次尝试）"

                for att in range(1, max(1, int(attempts_per_stage)) + 1):
                    if total_attempts >= max_total_attempts:
                        break
                    if cancel_event is not None and cancel_event.is_set():
                        break

                    total_attempts += 1
                    cur_sm = cur_eval["stage_scores"].get(sid) or {"acc": 0.0, "mae": 0.0}
                    orig_code = (unit_dir / rel_in_unit).read_text(encoding="utf-8", errors="ignore")
                    sibling_code = "\n\n".join(
                        f"=== READ-ONLY SIBLING `{other['file']}` ({other['title']}) ===\n"
                        + (unit_dir / other["file"]).read_text(encoding="utf-8", errors="ignore")[:5000]
                        for other in stages
                        if other["file"] != rel_in_unit
                    )

                    user_prompt = (
                        f"【当前唯一可写模块】：`{rel_in_unit}`（{st['title']} · 第 {pass_num} 轮扫描 · 尝试 {att}/{attempts_per_stage}）\n"
                        f"【负责节点】：{json.dumps(st.get('node_names') or [], ensure_ascii=False)}\n"
                        f"【当前模块 Dev 集汇总误差诊断（严禁按单题特判）】：\n"
                        f"{json.dumps(cur_sm, ensure_ascii=False, indent=2)}\n"
                        f"【当前 Dev 集全链路总览】：composite={cur_eval['composite_score']:.4f}, "
                        f"hits={cur_eval['overall_hits']}/{cur_eval['overall_total']}, mae={cur_eval['overall_mae']}\n"
                        f"【上一轮反馈】：{prev_attempt_note}\n\n"
                        f"【当前可写文件 `{rel_in_unit}` 完整源码】：\n```python\n{orig_code}\n```\n\n"
                        f"【只读 `compute.yaml`（严格只能通过下列 `data_views` 白名单名调用 `ctx.query(...)`！）】：\n```yaml\n{compute_yaml_text}\n```\n\n"
                        f"【只读编排器 `solve.py`】：\n```python\n{solve_code}\n```\n\n"
                        f"【只读其余阶段源码（保持 state 键名兼容，严禁修改）】：\n{sibling_code}\n\n"
                        f"【相关参数卡】：\n{stage_cards}\n\n"
                        f"【只读数据库真实参考表】：\n{db_ref_text}\n\n"
                        f"【未截断核心业务机理文档】：\n{stage_docs}\n\n"
                        f"请精准修复 `{rel_in_unit}` 中的计算公式/系数/路由/迭代偏差，输出 `<<<SEARCH / === / >>>REPLACE` 补丁。"
                    )

                    try:
                        raw_llm = client.chat(
                            stage=f"flywheel_p{pass_num}_{sid}_a{att}",
                            system=COMPUTE_FLYWHEEL_SYSTEM,
                            user=user_prompt,
                            temperature=0.08,
                            max_tokens=8000,
                            json_mode=False,
                        )
                        patch_text = _extract_or_wrap_stage_patch(orig_code, raw_llm)
                    except Exception as exc:
                        patch_text = ""
                        prev_attempt_note = f"模型调用异常：{exc}"
                        rolled_back_count += 1
                        rounds.append({
                            "round": len(rounds) + 1,
                            "pass": pass_num,
                            "attempt": att,
                            "stage_id": sid,
                            "file": rel_from_ws,
                            "decision": "ROLLBACK",
                            "before_composite": cur_eval["composite_score"],
                            "after_composite": cur_eval["composite_score"],
                            "before_stage_acc": cur_sm.get("acc", 0.0),
                            "after_stage_acc": cur_sm.get("acc", 0.0),
                            "note": prev_attempt_note,
                        })
                        continue

                    gate_fn, _ = build_dev_eval_gate_for_file(
                        ws,
                        rel_from_ws,
                        dev_suite=suite_payload,
                        locked_upstream_scores=locked_upstream,
                        baseline_eval=cur_eval,
                        stage_field_map=fmap,
                    )

                    before_comp = cur_eval["composite_score"]
                    before_acc = float(cur_sm.get("acc", 0.0))

                    res = apply_surgical_diff_with_gates(
                        ws,
                        rel_from_ws,
                        patch_text,
                        smoke_params=inferred_smoke,
                        forbidden_eval_tokens=all_forbidden,
                        eval_gate_fn=gate_fn,
                        enforce_rail_whitelist=False,  # Flywheel explicitly scopes target file per step
                        max_changed_lines=220,
                        max_change_ratio=0.88,
                    )

                    if on_commit is not None:
                        try:
                            on_commit(res)
                        except Exception:
                            pass

                    eg = res.get("eval_gate") or {}
                    cand_ev = eg.get("candidate_eval") if isinstance(eg, dict) else None

                    if res.get("promoted") and isinstance(cand_ev, dict):
                        promoted_count += 1
                        cur_eval = cand_ev
                        if (
                            cur_eval["composite_score"] > best_eval["composite_score"] + 1e-6
                            or (
                                cur_eval["composite_score"] >= best_eval["composite_score"] - 1e-6
                                and cur_eval["overall_mae"] < best_eval["overall_mae"] - 1e-3
                            )
                        ):
                            best_eval = cur_eval
                            best_snapshot = _snapshot_stage_files()
                        new_sm = cur_eval["stage_scores"].get(sid) or cur_sm
                        if float(new_sm.get("acc", 0.0)) >= 0.45:
                            locked_upstream[sid] = {
                                "acc": float(new_sm["acc"]),
                                "mae": float(new_sm.get("mae", 0.0)),
                            }
                        note = (
                            f"已采纳（+{res.get('added', 0)}/-{res.get('deleted', 0)} 行）："
                            f"{sid} 精度 {before_acc:.1%} → {new_sm['acc']:.1%}，"
                            f"Dev 综合分 {before_comp:.1%} → {cur_eval['composite_score']:.1%}"
                        )
                        prev_attempt_note = f"上一轮补丁已采纳，当前 {sid} 精度 {new_sm['acc']:.1%}，请继续消除剩余误差。"
                        rounds.append({
                            "round": len(rounds) + 1,
                            "pass": pass_num,
                            "attempt": att,
                            "stage_id": sid,
                            "file": rel_from_ws,
                            "decision": "PROMOTE",
                            "added": res.get("added", 0),
                            "deleted": res.get("deleted", 0),
                            "before_composite": before_comp,
                            "after_composite": cur_eval["composite_score"],
                            "before_stage_acc": before_acc,
                            "after_stage_acc": new_sm["acc"],
                            "gates": res.get("gates") or [],
                            "note": note,
                        })
                        if float(new_sm.get("acc", 0.0)) >= pass_threshold:
                            break
                    else:
                        rolled_back_count += 1
                        failed_gates = [
                            f"{g['title']}: {g['detail']}"
                            for g in (res.get("gates") or [])
                            if not g.get("ok")
                        ]
                        err_summary = res.get("error") or "; ".join(failed_gates) or "未满足提升门禁"
                        cand_acc = (
                            float(((cand_ev.get("stage_scores") or {}).get(sid) or {}).get("acc", before_acc))
                            if isinstance(cand_ev, dict)
                            else before_acc
                        )
                        cand_comp = float(cand_ev.get("composite_score", before_comp)) if isinstance(cand_ev, dict) else before_comp
                        prev_attempt_note = (
                            f"上一轮补丁被回滚：{err_summary}（候选 {sid} 精度={cand_acc:.1%}，综合分={cand_comp:.1%}）。"
                            "请核对报错与未截断文档公式，避免重复同类错误，并确保 SEARCH 原文逐字匹配。"
                        )
                        rounds.append({
                            "round": len(rounds) + 1,
                            "pass": pass_num,
                            "attempt": att,
                            "stage_id": sid,
                            "file": rel_from_ws,
                            "decision": "ROLLBACK",
                            "added": res.get("added", 0),
                            "deleted": res.get("deleted", 0),
                            "before_composite": before_comp,
                            "after_composite": before_comp,
                            "candidate_composite": cand_comp,
                            "before_stage_acc": before_acc,
                            "after_stage_acc": before_acc,
                            "candidate_stage_acc": cand_acc,
                            "gates": res.get("gates") or [],
                            "note": err_summary[:240],
                        })

                    update_progress(
                        ws,
                        phase="stage5_flywheel",
                        label="自动优化飞轮运行中",
                        done=total_attempts,
                        total=max(planned_budget, total_attempts),
                        detail=(
                            f"Pass {pass_num} · {sid} · 采纳 {promoted_count} / 回滚 {rolled_back_count} · "
                            f"Dev 分 {base_eval['composite_score']:.1%} → {cur_eval['composite_score']:.1%}"
                        ),
                        running=True,
                        elapsed_s=round(time.perf_counter() - t0, 1),
                        concurrency=1,
                    )

        # Strictly guarantee monotonic non-regression at exit: restore peak verified checkpoint
        # if budget ended mid-pass before downstream stages re-stabilized.
        if (
            cur_eval["composite_score"] < best_eval["composite_score"] - 1e-6
            or (
                cur_eval["composite_score"] <= best_eval["composite_score"] + 1e-6
                and cur_eval["overall_mae"] > best_eval["overall_mae"] + 1e-3
            )
        ):
            for rel_f, content in best_snapshot.items():
                (unit_dir / rel_f).write_text(content, encoding="utf-8")
            cur_eval = best_eval
            rounds.append({
                "round": len(rounds) + 1,
                "pass": max_passes,
                "stage_id": "checkpoint",
                "file": f"compute/{resolved_unit}/stages",
                "decision": "RESTORE_BEST",
                "before_composite": cur_eval["composite_score"],
                "after_composite": best_eval["composite_score"],
                "note": (
                    f"预算耗尽前自动锁定历史最佳检查点（Dev 综合分 {best_eval['composite_score']:.1%}，"
                    f"平均误差 {best_eval['overall_mae']:.2f}），确保单调不退化。"
                ),
            })

        usage = client.summary()
        merge_run_summary(ws, "stage5_flywheel_compute", usage)
    finally:
        if owns_llm:
            client.close()

    elapsed_s = round(time.perf_counter() - t0, 2)
    update_progress(
        ws,
        phase="stage5_flywheel",
        label="自动优化飞轮已完成",
        done=total_attempts,
        total=max(total_attempts, 1),
        detail=(
            f"Dev 分 {base_eval['composite_score']:.1%} → {cur_eval['composite_score']:.1%} "
            f"（采纳 {promoted_count} 轮，回滚 {rolled_back_count} 轮）"
        ),
        running=False,
        elapsed_s=elapsed_s,
        concurrency=1,
    )

    history = {
        "ok": True,
        "track": "compute",
        "suite_name": suite_name,
        "unit_name": resolved_unit,
        "baseline_score": base_eval["composite_score"],
        "final_score": cur_eval["composite_score"],
        "score_delta": round(cur_eval["composite_score"] - base_eval["composite_score"], 4),
        "baseline_mae": base_eval["overall_mae"],
        "final_mae": cur_eval["overall_mae"],
        "mae_delta": round(cur_eval["overall_mae"] - base_eval["overall_mae"], 2),
        "baseline_crash_rate": base_eval["crash_rate"],
        "final_crash_rate": cur_eval["crash_rate"],
        "promoted": promoted_count,
        "rolled_back": rolled_back_count,
        "total_attempts": total_attempts,
        "elapsed_s": elapsed_s,
        "stage_summary_before": {
            k: {"acc": v["acc"], "mae": v["mae"]} for k, v in base_eval["stage_scores"].items()
        },
        "stage_summary_after": {
            k: {"acc": v["acc"], "mae": v["mae"]} for k, v in cur_eval["stage_scores"].items()
        },
        "rounds": rounds,
        "updated_at": time.time(),
    }
    _save_flywheel_history(ws, history)
    return history


# ---------------------------------------------------------------------------
# Track B: Autonomous Fail-First Knowledge / ABox QA Evolution Flywheel
# ---------------------------------------------------------------------------

QA_FLYWHEEL_SYSTEM = """你是 Stage 5【知识模型与实例库演化飞轮 · 精准根因修补专家】。
你看到的是一批 Dev 业务自测题的失分诊断（孤立只读消费端漏检或错推原因）以及从原始业务资料 `resource/text/` 检索到的真实原文片段。

严格遵守以下反作弊与质量铁律：
1. **绝对禁止应试作弊**：绝不能把测试题里的具体客户名称、公司故事、数字或题干原句写进业务规则或实例库！所有补充都必须是**通用的业务规则、通用功能场景描述、或原始资料里真实存在但漏抽/缺别名的条目与场景关系**。
2. **必须有原文依据**：每一条新增/补全的实例别名、核心特点、或场景-条目推荐关系，必须引用下面【原始资料真实片段】中的 `source_file` 和起止行号 `line_start / line_end`。
3. **每次只改 1 个聚焦目标**，在下面两种补丁中二选一（只输出一个严格 JSON 对象）：

模式 A — 补全实例库（当消费端漏召回真实条目、缺少口语功能别名、或缺少场景→条目推荐/组合边时优先使用）：
{
  "kind": "abox_enrichment",
  "diagnosis": "一句话通用根因说明",
  "alias_updates": [
    {"item_name": "已存在或真实存在的标准条目名", "add_aliases": ["通用业务功能词1", "通用简称2"], "append_summary": "可选：补充原文核心功能要点"}
  ],
  "add_items": [
    {
      "name": "原文真实条目名",
      "category": "分类",
      "summary": "基于原文的核心功能与适用场景描述",
      "aliases": ["通用简称或功能关键词"],
      "key_features": ["核心特点1"],
      "source_file": "resource/text/...",
      "line_start": 1,
      "line_end": 20
    }
  ],
  "add_contexts": [
    {
      "name": "通用业务痛点/场景名（不含客户专名）",
      "summary": "场景痛点与核心功能诉求描述",
      "keywords": ["功能关键词1", "功能关键词2"],
      "source_file": "resource/text/...",
      "line_start": 1,
      "line_end": 20
    }
  ],
  "add_relations": [
    {
      "context_name": "通用业务场景名",
      "item_name": "标准条目名",
      "relation_type": "primary",
      "rationale": "基于原文的通用适配依据",
      "source_file": "resource/text/...",
      "line_start": 1,
      "line_end": 20
    }
  ]
}

模式 B — 局部修补单份业务规则文件（当消费端在多候选间选型判断失误或缺少明确排除边界时使用）：
{
  "kind": "rule_patch",
  "diagnosis": "一句话通用根因说明",
  "rel_path": "ontology/rule/某规则.md",
  "patch_text": "<<<SEARCH\\n文件中精确旧段落\\n===\\n补充通用判别/边界规则后的新段落\\n>>>REPLACE"
}"""


def _search_raw_text_for_concepts(workspace: Path, terms: list[str], *, max_snippets: int = 10) -> list[dict[str, Any]]:
    """Search `resource/text/` for grounded evidence snippets matching missing concepts (builder-side only)."""
    ws = Path(workspace).resolve()
    tdir = ws / "resource" / "text"
    if not tdir.is_dir():
        return []
    clean_terms = []
    seen = set()
    for t in terms:
        s = str(t or "").strip()
        if len(s) >= 2 and s.lower() not in seen:
            seen.add(s.lower())
            clean_terms.append(s)
    if not clean_terms:
        return []

    hits: list[tuple[int, dict[str, Any]]] = []
    for fp in sorted(tdir.rglob("*")):
        if not fp.is_file() or fp.suffix.lower() not in {".txt", ".md"}:
            continue
        lines = fp.read_text(encoding="utf-8", errors="ignore").splitlines()
        rel = fp.relative_to(ws).as_posix()
        for idx, line in enumerate(lines):
            low = line.lower()
            score = sum(3 if t.lower() in low else 0 for t in clean_terms)
            if score > 0:
                s0 = max(0, idx - 3)
                s1 = min(len(lines), idx + 12)
                excerpt = "\n".join(f"L{j + 1}: {lines[j]}" for j in range(s0, s1))
                hits.append((
                    score,
                    {
                        "source_file": rel,
                        "line_start": s0 + 1,
                        "line_end": s1,
                        "excerpt": excerpt[:1200],
                    },
                ))
    hits.sort(key=lambda x: -x[0])
    # Deduplicate overlapping windows
    picked: list[dict[str, Any]] = []
    for _, h in hits:
        if any(
            p["source_file"] == h["source_file"]
            and abs(p["line_start"] - h["line_start"]) < 10
            for p in picked
        ):
            continue
        picked.append(h)
        if len(picked) >= max_snippets:
            break
    return picked


def _extract_missing_concepts_from_report(report: dict[str, Any]) -> list[str]:
    """Extract generic missing concept terms from Judge feedback on failing/partial cases."""
    terms: list[str] = []
    for c in report.get("cases") or []:
        if c.get("verdict") == "pass":
            continue
        for mp in c.get("missing_points") or []:
            # Extract quoted or concise Chinese/English product/concept phrases
            for seg in re.findall(r"[「『“\"']([^「『”\"'」』]{2,20})[」』”\"']", str(mp)):
                terms.append(seg.strip())
            for seg in re.split(r"[,，、。;；:：\s()（）]+", str(mp)):
                seg = seg.strip()
                if 2 <= len(seg) <= 14:
                    terms.append(seg)
        reason = str(c.get("reason") or "")
        for seg in re.findall(r"[「『“\"']([^「『”\"'」』]{2,20})[」』”\"']", reason):
            terms.append(seg.strip())
    # Deduplicate preserving order
    out: list[str] = []
    seen: set[str] = set()
    for t in terms:
        if t.lower() not in seen and t not in {"未推荐", "漏掉", "缺少", "方案", "产品", "建议", "问题", "场景"}:
            seen.add(t.lower())
            out.append(t)
    return out[:24]


def _apply_abox_enrichment_in_workspace(
    ws: Path,
    plan: dict[str, Any],
    *,
    session_id: str | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Apply grounded ABox alias/item/context/relation additions and rebuild read-only index."""
    abox = ABoxQueryEngine(ws)
    schema = abox.schema
    item_file = ws / "instances" / "objects" / f"{schema['item_type']}.jsonl"
    ctx_file = ws / "instances" / "objects" / f"{schema['context_type']}.jsonl"
    rel_file = ws / "instances" / "relations" / f"{schema['context_item_rel']}.jsonl"

    if not item_file.is_file():
        return False, {"error": f"实例库文件不存在：{item_file.name}"}

    items = load_jsonl(item_file)
    ctxs = load_jsonl(ctx_file) if ctx_file.is_file() else []
    rels = load_jsonl(rel_file) if rel_file.is_file() else []

    item_by_name = {str(it.get("name") or "").strip().lower(): it for it in items if it.get("name")}
    ctx_by_name = {str(ct.get("name") or "").strip().lower(): ct for ct in ctxs if ct.get("name")}

    changes = 0
    summary_parts: list[str] = []

    for upd in plan.get("alias_updates") or []:
        if not isinstance(upd, dict):
            continue
        nm = str(upd.get("item_name") or "").strip()
        target = item_by_name.get(nm.lower())
        if target is None:
            continue
        aliases = list(target.get("aliases") or [])
        added_al = []
        for al in upd.get("add_aliases") or []:
            s = str(al or "").strip()
            if s and s not in aliases and s.lower() != nm.lower():
                aliases.append(s)
                added_al.append(s)
        if added_al:
            target["aliases"] = aliases[:16]
            changes += len(added_al)
            summary_parts.append(f"+别名 {nm}:{added_al}")
        extra_sum = str(upd.get("append_summary") or "").strip()
        if extra_sum and extra_sum not in str(target.get("summary") or ""):
            target["summary"] = (str(target.get("summary") or "").rstrip("。") + "。" + extra_sum)[:600]
            changes += 1

    for ni in plan.get("add_items") or []:
        if not isinstance(ni, dict):
            continue
        nm = str(ni.get("name") or "").strip()
        src = str(ni.get("source_file") or "").strip()
        if not nm or nm.lower() in item_by_name or not src:
            continue
        new_id = f"item_evo_{len(items) + 1:04d}"
        feats = ni.get("core_features") or ni.get("key_features") or []
        rec = {
            "instance_id": new_id,
            "name": nm,
            "object_type": schema["item_type"],
            "category": str(ni.get("category") or "通用条目"),
            "summary": str(ni.get("summary") or "")[:600],
            "aliases": [str(a).strip() for a in (ni.get("aliases") or []) if str(a).strip()][:12],
            "core_features": [str(f).strip() for f in feats if str(f).strip()][:8],
            "applicable_contexts": [str(c).strip() for c in (ni.get("applicable_contexts") or []) if str(c).strip()][:8],
            "source_file": src,
            "line_start": _safe_line_int(ni.get("line_start"), 1),
            "line_end": _safe_line_int(ni.get("line_end"), 1),
        }
        items.append(rec)
        item_by_name[nm.lower()] = rec
        changes += 1
        summary_parts.append(f"+条目 {nm}")

    for nc in plan.get("add_contexts") or []:
        if not isinstance(nc, dict):
            continue
        nm = str(nc.get("name") or "").strip()
        if not nm or nm.lower() in ctx_by_name:
            continue
        new_id = f"ctx_evo_{len(ctxs) + 1:04d}"
        rec = {
            "instance_id": new_id,
            "name": nm,
            "object_type": schema["context_type"],
            "aliases": [str(a).strip() for a in (nc.get("aliases") or []) if str(a).strip()][:8],
            "domain_segment": str(nc.get("domain_segment") or ""),
            "keywords": [str(k).strip() for k in (nc.get("keywords") or []) if str(k).strip()][:10],
            "pain_points": [str(nc.get("summary") or nm)[:300]],
            "source_file": str(nc.get("source_file") or ""),
            "line_start": _safe_line_int(nc.get("line_start"), 1),
            "line_end": _safe_line_int(nc.get("line_end"), 1),
        }
        ctxs.append(rec)
        ctx_by_name[nm.lower()] = rec
        changes += 1
        summary_parts.append(f"+场景 {nm}")

    existing_rel_keys = {
        (str(r.get("from_id") or ""), str(r.get("to_id") or ""), str(r.get("tier") or r.get("relation_type") or ""))
        for r in rels
    }
    for nr in plan.get("add_relations") or []:
        if not isinstance(nr, dict):
            continue
        cnm = str(nr.get("context_name") or "").strip()
        inm = str(nr.get("item_name") or "").strip()
        tier = str(nr.get("tier") or nr.get("relation_type") or "primary").strip().lower()
        if tier not in ("primary", "bundle", "exclude"):
            tier = "primary"
        it = item_by_name.get(inm.lower())
        if it is None:
            continue
        it_id = str(it.get("instance_id") or it.get("id") or "")
        if not it_id:
            continue
        ct = ctx_by_name.get(cnm.lower())
        if ct is None and cnm:
            new_cid = f"ctx_evo_{len(ctxs) + 1:04d}"
            ct = {
                "instance_id": new_cid,
                "name": cnm,
                "object_type": schema["context_type"],
                "aliases": [],
                "domain_segment": "",
                "keywords": [cnm],
                "pain_points": [str(nr.get("rationale") or cnm)[:300]],
                "source_file": str(nr.get("source_file") or ""),
                "line_start": _safe_line_int(nr.get("line_start"), 1),
                "line_end": _safe_line_int(nr.get("line_end"), 1),
            }
            ctxs.append(ct)
            ctx_by_name[cnm.lower()] = ct
        if ct is None:
            continue
        ct_id = str(ct.get("instance_id") or ct.get("id") or "")
        rk = (ct_id, it_id, tier)
        if rk in existing_rel_keys:
            continue
        rels.append({
            "relation_id": f"rel_evo_{len(rels) + 1:04d}",
            "from_id": ct_id,
            "from_name": ct["name"],
            "to_id": it_id,
            "to_name": it["name"],
            "tier": tier,
            "rationale": str(nr.get("rationale") or "")[:300],
            "source_file": str(nr.get("source_file") or it.get("source_file") or ""),
            "line_start": _safe_line_int(nr.get("line_start") or it.get("line_start"), 1),
            "line_end": _safe_line_int(nr.get("line_end") or it.get("line_end"), 1),
        })
        existing_rel_keys.add(rk)
        changes += 1
        summary_parts.append(f"+关系 {ct['name']}->{it['name']}({tier})")

    if changes == 0:
        return False, {"error": "补丁未产生任何有效实例库增量。"}

    save_jsonl(item_file, items)
    if ctxs:
        save_jsonl(ctx_file, ctxs)
    if rels:
        save_jsonl(rel_file, rels)

    materialize_abox_index(ws, session_id=session_id)
    return True, {
        "changes": changes,
        "summary": "；".join(summary_parts[:6]),
        "touched_files": [
            item_file.relative_to(ws).as_posix(),
            ctx_file.relative_to(ws).as_posix(),
            rel_file.relative_to(ws).as_posix(),
        ],
    }


def _copy_workspace_for_qa_shadow(live_ws: Path, shadow_ws: Path) -> None:
    """Copy ONLY consumer-visible model directories (`ontology/`, `instances/`, `mappings/`, `.modeling-state/`).
    Never copies `resource/text/` into the consumer trial shadow!
    """
    for sub in ("ontology", "instances", "mappings", ".modeling-state"):
        src = live_ws / sub
        if src.is_dir():
            shutil.copytree(src, shadow_ws / sub, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    snap = live_ws / "resource" / "snapshot.sqlite"
    if snap.is_file():
        (shadow_ws / "resource").mkdir(parents=True, exist_ok=True)
        shutil.copy2(snap, shadow_ws / "resource" / "snapshot.sqlite")


def run_qa_flywheel(
    workspace: Path,
    dev_cases: list[dict[str, Any]],
    *,
    session_id: str | None = None,
    llm: SessionLLMClient | None = None,
    max_rounds: int = 3,
    concurrency: int = 6,
    suite_name: str = "开发问答调优题集 (Dev)",
    forbidden_tokens: list[str] | None = None,
    on_commit: Callable[[dict[str, Any]], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Autonomous Fail-First Stage 5 flywheel for Open-QA / ABox workspaces."""
    t0 = time.perf_counter()
    ws = Path(workspace).resolve()
    norm_cases = normalize_eval_cases(dev_cases)
    if not norm_cases:
        return {"ok": False, "error": "Dev 测试题列表为空。"}

    suite_payload = save_dev_eval_suite(
        ws,
        norm_cases,
        mode="qa_agent",
        suite_name=suite_name,
        forbidden_tokens=forbidden_tokens,
    )
    all_forbidden = list(suite_payload["forbidden_tokens"])
    case_by_id = {c["id"]: c for c in norm_cases}

    owns_llm = llm is None
    client = llm or SessionLLMClient.for_expert(session_id, 'model_architect', cancel_event=cancel_event)

    def _eval_subset(target_ws: Path, subset: list[dict[str, Any]], *, use_cache: bool) -> dict[str, Any]:
        ans = batch_answer_cases(
            target_ws,
            subset,
            mode="qa_agent",
            session_id=session_id,
            llm=client,
            concurrency=concurrency,
            use_cache=use_cache,
            cancel_event=cancel_event,
        )
        return grade_eval_answers(
            target_ws,
            answers_payload=ans,
            session_id=session_id,
            llm=client,
            grader_mode="llm_judge",
            concurrency=concurrency,
            suite_name=suite_name,
            cancel_event=cancel_event,
        )

    update_progress(
        ws,
        phase="stage5_flywheel",
        label="问答飞轮 · 基线摸底",
        done=0,
        total=max(1, int(max_rounds)),
        detail=f"正在对 {len(norm_cases)} 道开发题建立基线",
        running=True,
        elapsed_s=0.0,
        concurrency=concurrency,
    )

    rounds: list[dict[str, Any]] = []
    promoted_count = 0
    rolled_back_count = 0

    try:
        base_report = _eval_subset(ws, norm_cases, use_cache=True)
        cur_report = base_report
        prev_attempt_note = "无（首轮诊断）"

        for rnd in range(1, max(1, int(max_rounds)) + 1):
            if cancel_event is not None and cancel_event.is_set():
                break

            failing_entries = [c for c in (cur_report.get("cases") or []) if c.get("verdict") != "pass"]
            passing_entries = [c for c in (cur_report.get("cases") or []) if c.get("verdict") == "pass"]
            if not failing_entries:
                rounds.append({
                    "round": rnd,
                    "decision": "CONVERGED",
                    "before_score": cur_report["weighted_score"],
                    "after_score": cur_report["weighted_score"],
                    "note": "全部开发题已通过，飞轮提前收敛。",
                })
                break

            failing_cases = [case_by_id[c["id"]] for c in failing_entries if c["id"] in case_by_id]
            passing_cases = [case_by_id[c["id"]] for c in passing_entries if c["id"] in case_by_id]
            fail_base_avg = sum(float(c.get("score", 0.0)) for c in failing_entries) / max(len(failing_entries), 1)

            # Build grounded raw-text evidence snippets from missing concepts
            missing_concepts = _extract_missing_concepts_from_report(cur_report)
            raw_snippets = _search_raw_text_for_concepts(ws, missing_concepts, max_snippets=10)

            rule_dir = ws / "ontology" / "rule"
            rule_files_ctx: list[str] = []
            if rule_dir.is_dir():
                for rf in sorted(rule_dir.glob("*.md"))[:8]:
                    rel_r = rf.relative_to(ws).as_posix()
                    rule_files_ctx.append(
                        f"### `{rel_r}`\n{rf.read_text(encoding='utf-8', errors='ignore')[:2200]}"
                    )

            abox = ABoxQueryEngine(ws)
            has_abox = abox.available()
            existing_items_sample: list[str] = []
            if has_abox:
                item_f = ws / "instances" / "objects" / f"{abox.schema['item_type']}.jsonl"
                if item_f.is_file():
                    existing_items_sample = [str(it.get("name") or "") for it in load_jsonl(item_f) if it.get("name")][:120]

            diag_items = [
                {
                    "id": c["id"],
                    "verdict": c["verdict"],
                    "recommended_items": c.get("recommended_items") or [],
                    "missing_points": c.get("missing_points") or [],
                    "wrong_points": c.get("wrong_points") or [],
                    "reason": c.get("reason") or "",
                }
                for c in failing_entries[:6]
            ]

            user_prompt = (
                f"【第 {rnd}/{max_rounds} 轮 · Dev 失分诊断（共 {len(failing_entries)}/{len(norm_cases)} 题未完全通过）】\n"
                f"{json.dumps(diag_items, ensure_ascii=False, indent=2)}\n\n"
                f"【上一轮反馈】：{prev_attempt_note}\n"
                f"【工作区是否含实例库】：{'是（可优先使用 abox_enrichment 补全真实漏抽条目、功能别名与场景关系）' if has_abox else '否（请使用 rule_patch 修补业务规则）'}\n"
                f"【已有标准条目名称示例（前 120 项）】：{', '.join(existing_items_sample)}\n\n"
                f"【现有业务规则文件】：\n" + ("\n\n".join(rule_files_ctx) or "无") + "\n\n"
                f"【原始业务资料真实证据片段（每条新增内容必须基于此处真实依据，严禁编造或写入测试题客户名）】：\n"
                f"{json.dumps(raw_snippets, ensure_ascii=False, indent=2)}\n\n"
                "请输出 1 个严格 JSON 修补方案（`abox_enrichment` 或 `rule_patch`）。"
            )

            try:
                raw_plan = client.chat(
                    stage=f"flywheel_qa_r{rnd}",
                    system=QA_FLYWHEEL_SYSTEM,
                    user=user_prompt,
                    temperature=0.1,
                    max_tokens=4500,
                    json_mode=True,
                )
                plan = extract_json_payload(raw_plan)
            except Exception as exc:
                plan = None
                prev_attempt_note = f"修补规划调用失败：{exc}"

            if not isinstance(plan, dict) or plan.get("kind") not in ("abox_enrichment", "rule_patch"):
                rolled_back_count += 1
                rounds.append({
                    "round": rnd,
                    "decision": "ROLLBACK",
                    "before_score": cur_report["weighted_score"],
                    "after_score": cur_report["weighted_score"],
                    "note": "未产出合法 JSON 修补方案",
                })
                continue

            kind = str(plan["kind"])
            before_score = float(cur_report["weighted_score"])
            gates: list[dict[str, Any]] = []
            commit_rel = ""
            commit_old = ""
            commit_new = ""

            with tempfile.TemporaryDirectory(prefix="ms_qa_flywheel_") as tmp_dir:
                shadow_ws = Path(tmp_dir)
                _copy_workspace_for_qa_shadow(ws, shadow_ws)

                # Apply proposed patch ONLY inside isolated shadow workspace
                patch_ok = False
                patch_err = ""
                if kind == "rule_patch":
                    target_rel = Path(str(plan.get("rel_path") or "").strip()).as_posix().lstrip("./")
                    if not target_rel.startswith("ontology/rule/") or not (shadow_ws / target_rel).is_file():
                        patch_err = f"规则路径不合法或不存在：{target_rel}"
                    else:
                        commit_rel = target_rel
                        commit_old = (shadow_ws / target_rel).read_text(encoding="utf-8", errors="ignore")
                        ok_p, new_txt, pmeta = apply_search_replace_hunks(
                            commit_old,
                            str(plan.get("patch_text") or ""),
                            max_changed_lines=100,
                        )
                        if ok_p:
                            (shadow_ws / target_rel).write_text(new_txt, encoding="utf-8")
                            commit_new = new_txt
                            patch_ok = True
                        else:
                            patch_err = str(pmeta.get("error") or "规则补丁应用失败")
                else:
                    schema = ABoxQueryEngine(shadow_ws).schema
                    item_rel = f"instances/objects/{schema['item_type']}.jsonl"
                    commit_rel = item_rel
                    commit_old = (shadow_ws / item_rel).read_text(encoding="utf-8", errors="ignore") if (shadow_ws / item_rel).is_file() else ""
                    ok_a, ameta = _apply_abox_enrichment_in_workspace(shadow_ws, plan, session_id=session_id)
                    if ok_a:
                        commit_new = (shadow_ws / item_rel).read_text(encoding="utf-8", errors="ignore") if (shadow_ws / item_rel).is_file() else ""
                        patch_ok = True
                    else:
                        patch_err = str(ameta.get("error") or "实例库补丁无效")

                gates.append({
                    "title": "单目标局部补丁",
                    "detail": (plan.get("diagnosis") or "补丁已应用")[:90] if patch_ok else patch_err,
                    "ok": patch_ok,
                })

                # Gate 2: Anti-cheat scan on shadow ontology & instances
                ac_ok = False
                if patch_ok:
                    ac = scan_workspace_anticheat(shadow_ws, all_forbidden)
                    # Also scan instances/*.jsonl for forbidden case tokens
                    inst_cheat: list[str] = []
                    for jf in (shadow_ws / "instances").rglob("*.jsonl") if (shadow_ws / "instances").is_dir() else []:
                        txt = jf.read_text(encoding="utf-8", errors="ignore")
                        for tok in all_forbidden:
                            if len(tok) >= 4 and tok in txt:
                                inst_cheat.append(tok)
                    ac_ok = bool(ac["passed"]) and not inst_cheat
                    gates.append({
                        "title": "反作弊合规检查",
                        "detail": "0 测试题特征词泄漏" if ac_ok else f"检测到禁止词：{inst_cheat[:3] or ac['findings'][:1]}",
                        "ok": ac_ok,
                    })
                else:
                    gates.append({"title": "反作弊合规检查", "detail": "前置未通过，跳过", "ok": False})

                # Gate 3: Fail-First isolated consumer + blind judge re-eval
                ff_ok = False
                ff_report: dict[str, Any] | None = None
                if patch_ok and ac_ok:
                    ff_report = _eval_subset(shadow_ws, failing_cases, use_cache=False)
                    ff_after_avg = float(ff_report.get("weighted_score") or 0.0)
                    ff_ok = ff_after_avg > fail_base_avg + 1e-6
                    gates.append({
                        "title": "失分题 Fail-First 验证",
                        "detail": f"失分题均分 {fail_base_avg:.1%} → {ff_after_avg:.1%}",
                        "ok": ff_ok,
                    })
                else:
                    gates.append({"title": "失分题 Fail-First 验证", "detail": "前置未通过，跳过", "ok": False})

                # Gate 4: Full Dev monotonic non-regression check on previously passing cases
                reg_ok = False
                merged_cases_map: dict[str, dict[str, Any]] = {}
                after_weighted = before_score
                if ff_ok and ff_report is not None:
                    for c in ff_report.get("cases") or []:
                        merged_cases_map[c["id"]] = c
                    pass_regressions = 0
                    if passing_cases:
                        pass_report = _eval_subset(shadow_ws, passing_cases, use_cache=False)
                        for c in pass_report.get("cases") or []:
                            merged_cases_map[c["id"]] = c
                            if c.get("verdict") != "pass":
                                pass_regressions += 1
                    ordered_merged = [merged_cases_map[c["id"]] for c in norm_cases if c["id"] in merged_cases_map]
                    after_weighted = round(
                        sum(float(c.get("score", 0.0)) for c in ordered_merged) / max(len(ordered_merged), 1),
                        4,
                    )
                    reg_ok = pass_regressions == 0 and after_weighted > before_score + 1e-6
                    gates.append({
                        "title": "全量开发集防退化锁",
                        "detail": (
                            f"已通过题 0 回退 · 总分 {before_score:.1%} → {after_weighted:.1%}"
                            if reg_ok
                            else f"已通过题回退 {pass_regressions} 道（总分 {before_score:.1%} → {after_weighted:.1%}）"
                        ),
                        "ok": reg_ok,
                    })
                else:
                    gates.append({"title": "全量开发集防退化锁", "detail": "失分题未提升，已提前止损", "ok": False})

                promoted = all(g["ok"] for g in gates)
                if promoted:
                    # Atomically promote patched artifacts back to live workspace
                    if kind == "rule_patch":
                        (ws / commit_rel).write_text(commit_new, encoding="utf-8")
                    else:
                        if (shadow_ws / "instances").is_dir():
                            shutil.copytree(shadow_ws / "instances", ws / "instances", dirs_exist_ok=True)
                        shadow_idx = shadow_ws / ".modeling-state" / "abox_index.sqlite"
                        if shadow_idx.is_file():
                            (ws / ".modeling-state").mkdir(parents=True, exist_ok=True)
                            shutil.copy2(shadow_idx, ws / ".modeling-state" / "abox_index.sqlite")
                        else:
                            materialize_abox_index(ws, session_id=session_id)

                    promoted_count += 1
                    ordered_merged = [merged_cases_map[c["id"]] for c in norm_cases if c["id"] in merged_cases_map]
                    cur_report = {
                        **cur_report,
                        "weighted_score": after_weighted,
                        "pass": sum(1 for c in ordered_merged if c.get("verdict") == "pass"),
                        "partial": sum(1 for c in ordered_merged if c.get("verdict") == "partial"),
                        "fail": sum(1 for c in ordered_merged if c.get("verdict") == "fail"),
                        "cases": ordered_merged,
                    }
                    try:
                        (ws / ".modeling-state" / "eval_report.json").write_text(
                            json.dumps(cur_report, ensure_ascii=False, indent=2),
                            encoding="utf-8",
                        )
                    except Exception:
                        pass
                    prev_attempt_note = f"第 {rnd} 轮补丁已采纳（总分 {before_score:.1%} → {after_weighted:.1%}）。"
                else:
                    rolled_back_count += 1
                    fail_reasons = [f"{g['title']}: {g['detail']}" for g in gates if not g["ok"]]
                    prev_attempt_note = f"第 {rnd} 轮补丁已回滚（{'; '.join(fail_reasons)}）。请换一种更精准的通用修补策略。"

                if on_commit is not None and commit_rel and commit_old != commit_new:
                    try:
                        on_commit({
                            "file": commit_rel,
                            "old_text": commit_old,
                            "new_text": commit_new,
                            "gates": gates,
                            "decision": "PROMOTE" if promoted else "ROLLBACK",
                        })
                    except Exception:
                        pass

                rounds.append({
                    "round": rnd,
                    "kind": kind,
                    "file": commit_rel,
                    "decision": "PROMOTE" if promoted else "ROLLBACK",
                    "before_score": before_score,
                    "after_score": after_weighted if promoted else before_score,
                    "gates": gates,
                    "note": str(plan.get("diagnosis") or prev_attempt_note)[:220],
                })

            update_progress(
                ws,
                phase="stage5_flywheel",
                label="问答飞轮运行中",
                done=rnd,
                total=max(1, int(max_rounds)),
                detail=(
                    f"第 {rnd}/{max_rounds} 轮 · 采纳 {promoted_count} / 回滚 {rolled_back_count} · "
                    f"Dev 分 {base_report['weighted_score']:.1%} → {cur_report['weighted_score']:.1%}"
                ),
                running=True,
                elapsed_s=round(time.perf_counter() - t0, 1),
                concurrency=concurrency,
            )

        usage = client.summary()
        merge_run_summary(ws, "stage5_flywheel_qa", usage)
    finally:
        if owns_llm:
            client.close()

    elapsed_s = round(time.perf_counter() - t0, 2)
    update_progress(
        ws,
        phase="stage5_flywheel",
        label="问答飞轮已完成",
        done=len(rounds),
        total=max(len(rounds), 1),
        detail=(
            f"Dev 分 {base_report['weighted_score']:.1%} → {cur_report['weighted_score']:.1%} "
            f"（采纳 {promoted_count} 轮，回滚 {rolled_back_count} 轮）"
        ),
        running=False,
        elapsed_s=elapsed_s,
        concurrency=concurrency,
    )

    history = {
        "ok": True,
        "track": "qa",
        "suite_name": suite_name,
        "baseline_score": float(base_report["weighted_score"]),
        "final_score": float(cur_report["weighted_score"]),
        "score_delta": round(float(cur_report["weighted_score"]) - float(base_report["weighted_score"]), 4),
        "promoted": promoted_count,
        "rolled_back": rolled_back_count,
        "total_attempts": len(rounds),
        "elapsed_s": elapsed_s,
        "rounds": rounds,
        "final_report": cur_report,
        "updated_at": time.time(),
    }
    _save_flywheel_history(ws, history)
    return history
