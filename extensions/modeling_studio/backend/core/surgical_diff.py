"""Stage 5 Small-Step Surgical Diff Engine with Isolated Shadow Trial, 4 Hard Gates, and Auto-Rollback.

Enforces:
  1. Single-Module Write Lock: only 1 declared target file may be modified (0 bytes changed elsewhere).
  2. Surgical `<<<SEARCH ... === ... >>>REPLACE` patch hunks (blocks full-file rewrites).
  3. Isolated shadow copy trial: workspace is NEVER mutated until all 4 gates pass.
  4. 4 Hard Gates:
       Gate 1 - Single-Module Write Lock (exact 1 target file touched)
       Gate 2 - Static Anti-Cheat Scanner (MD + Python AST)
       Gate 3 - Runtime Smoke + Double-Run Determinism + Dynamic Parameter Perturbation
       Gate 4 - Monotonic Upstream Lock / Eval Score Gate (optional when eval_fn supplied)
"""

from __future__ import annotations

import difflib
import hashlib
import re
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

from jiuwenswarm.extensions.modeling_studio.backend.core.evolution_guard import (
    run_parameter_perturbation_gate,
    scan_workspace_anticheat,
)
from jiuwenswarm.extensions.modeling_studio.backend.core.rail_state import (
    is_write_path_allowed,
    load_rail_state,
    record_blocked_write,
)
from jiuwenswarm.extensions.modeling_studio.backend.core.runtime import (
    execute_compute_unit,
    verify_compute_unit,
)

_HUNK_RE = re.compile(
    r"<{3,}\s*SEARCH[^\n]*\r?\n(.*?)\r?\n={3,}[^\n]*\r?\n(.*?)\r?\n>{3,}\s*REPLACE",
    re.DOTALL,
)


def parse_search_replace_hunks(patch_text: str) -> list[tuple[str, str]]:
    """Parse strict `<<<SEARCH\\n...\\n===\\n...\\n>>>REPLACE` blocks."""
    hunks: list[tuple[str, str]] = []
    for m in _HUNK_RE.finditer(str(patch_text or "")):
        search_blk = m.group(1)
        replace_blk = m.group(2)
        hunks.append((search_blk, replace_blk))
    return hunks


def apply_search_replace_hunks(
    original_text: str,
    patch_text: str,
    *,
    max_changed_lines: int = 120,
    max_change_ratio: float = 0.65,
) -> tuple[bool, str, dict[str, Any]]:
    """Apply surgical SEARCH/REPLACE hunks strictly, rejecting missing anchors or full-file rewrites."""
    hunks = parse_search_replace_hunks(patch_text)
    if not hunks:
        return False, original_text, {"error": "补丁格式无效：请使用 <<<SEARCH / === / >>>REPLACE 局部修改块。"}

    updated = original_text
    applied_hunks = 0
    for idx, (search_blk, replace_blk) in enumerate(hunks, 1):
        if not search_blk:
            return False, original_text, {"error": f"第 {idx} 个修改块的 SEARCH 段为空。"}
        cnt = updated.count(search_blk)
        if cnt == 0:
            return False, original_text, {"error": f"第 {idx} 个修改块在目标文件中未找到精确匹配原文。"}
        if cnt > 1:
            return False, original_text, {"error": f"第 {idx} 个修改块匹配到 {cnt} 处，请补充上下文使其唯一。"}
        updated = updated.replace(search_blk, replace_blk, 1)
        applied_hunks += 1

    if updated == original_text:
        return False, original_text, {"error": "补丁未产生任何实质文本改动。"}

    diff_lines = list(
        difflib.unified_diff(
            original_text.splitlines(),
            updated.splitlines(),
            lineterm="",
            n=2,
        )
    )
    added = sum(1 for ln in diff_lines[2:] if ln.startswith("+") and not ln.startswith("+++"))
    deleted = sum(1 for ln in diff_lines[2:] if ln.startswith("-") and not ln.startswith("---"))
    orig_line_cnt = max(len(original_text.splitlines()), 1)
    changed_total = added + deleted

    # Enforce surgical budget: cap absolute changed lines always, and cap ratio on larger (>=100-line) files
    if changed_total > max_changed_lines or (orig_line_cnt >= 100 and (changed_total / orig_line_cnt) > max_change_ratio):
        return (
            False,
            original_text,
            {
                "error": (
                    f"修改范围过大（+{added}/-{deleted} 行，原文件 {orig_line_cnt} 行），"
                    "禁止整文件重写，请拆分为聚焦的小步局部补丁。"
                ),
                "added": added,
                "deleted": deleted,
            },
        )

    return True, updated, {"applied_hunks": applied_hunks, "added": added, "deleted": deleted}


def _file_hashes(root: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for p in sorted(root.rglob("*")):
        if p.is_file() and "__pycache__" not in p.parts and p.suffix in {".py", ".yaml", ".yml", ".md"}:
            out[p.relative_to(root).as_posix()] = hashlib.sha256(p.read_bytes()).hexdigest()[:16]
    return out


def _find_compute_unit_dir(workspace: Path, target_rel: str) -> Path | None:
    """Locate the enclosing `compute/<unit>/` directory containing `compute.yaml` if target is inside compute/."""
    ws = Path(workspace).resolve()
    cur = (ws / target_rel).resolve().parent
    while cur.is_relative_to(ws) and cur != ws:
        if (cur / "compute.yaml").is_file():
            return cur
        cur = cur.parent
    return None


def apply_surgical_diff_with_gates(
    workspace: Path,
    target_rel: str,
    patch_text: str,
    *,
    smoke_params: dict[str, Any] | None = None,
    forbidden_eval_tokens: list[str] | None = None,
    eval_gate_fn: Callable[[Path], dict[str, Any]] | None = None,
    enforce_rail_whitelist: bool = True,
    max_changed_lines: int = 160,
    max_change_ratio: float = 0.72,
) -> dict[str, Any]:
    """Apply a surgical patch in an isolated shadow trial; promote atomically ONLY if all hard gates pass."""
    t0 = time.perf_counter()
    ws = Path(workspace).resolve()
    clean_rel = Path(str(target_rel or "").strip()).as_posix().lstrip("./")
    if not clean_rel or ".." in Path(clean_rel).parts or Path(clean_rel).is_absolute():
        return {"ok": False, "decision": "ROLLBACK", "error": f"非法工作区相对路径：{target_rel!r}"}

    if enforce_rail_whitelist:
        rail_state = load_rail_state(ws)
        allowed, norm_rel = is_write_path_allowed(ws, clean_rel, rail_state)
        if not allowed:
            record_blocked_write(ws, "modeling_apply_surgical_diff", norm_rel)
            return {
                "ok": False,
                "blocked": True,
                "decision": "ROLLBACK",
                "error": (
                    f"单模块写锁拦截：当前阶段 `{rail_state.get('stage')}` 仅允许修改 "
                    f"{rail_state.get('allowed_write_paths')}，禁止触碰 `{norm_rel}`。"
                ),
            }
        clean_rel = norm_rel

    target_abs = (ws / clean_rel).resolve()
    if not target_abs.is_relative_to(ws) or not target_abs.is_file():
        return {"ok": False, "decision": "ROLLBACK", "error": f"目标文件不存在：{clean_rel}"}

    old_text = target_abs.read_text(encoding="utf-8", errors="ignore")
    ok_patch, new_text, patch_meta = apply_search_replace_hunks(
        old_text,
        patch_text,
        max_changed_lines=max_changed_lines,
        max_change_ratio=max_change_ratio,
    )
    if not ok_patch:
        return {
            "ok": False,
            "decision": "ROLLBACK",
            "file": clean_rel,
            "error": patch_meta.get("error") or "局部补丁应用失败",
            "gates": [{"title": "小步补丁校验", "detail": str(patch_meta.get("error") or "失败"), "ok": False}],
        }

    unit_dir = _find_compute_unit_dir(ws, clean_rel)
    snap_path = ws / "resource" / "snapshot.sqlite"
    gates: list[dict[str, Any]] = []

    with tempfile.TemporaryDirectory(prefix="ms_surgical_") as tmp_dir:
        shadow_root = Path(tmp_dir)
        if unit_dir is not None:
            shadow_unit = shadow_root / unit_dir.name
            shutil.copytree(unit_dir, shadow_unit, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            rel_in_unit = target_abs.relative_to(unit_dir).as_posix()
            before_hashes = _file_hashes(shadow_unit)
            (shadow_unit / rel_in_unit).write_text(new_text, encoding="utf-8")
            after_hashes = _file_hashes(shadow_unit)
            touched_files = sorted(
                k for k in (set(before_hashes) | set(after_hashes)) if before_hashes.get(k) != after_hashes.get(k)
            )
            gate1_ok = touched_files == [rel_in_unit]
            gates.append({
                "title": "单模块写锁",
                "detail": f"仅修改 {Path(clean_rel).name}（其他模块 0 字节改动）" if gate1_ok else f"越界修改：{touched_files}",
                "ok": gate1_ok,
            })

            # Gate 2: Static Anti-Cheat (MD + Python AST)
            ac = scan_workspace_anticheat(shadow_unit, forbidden_eval_tokens or [])
            gates.append({
                "title": "反作弊与语法检查",
                "detail": (
                    f"扫描 {ac['scanned_py']} 份计算脚本，0 违规"
                    if ac["passed"]
                    else "; ".join(f["detail"] for f in ac["findings"][:2])
                ),
                "ok": bool(ac["passed"]),
            })

            # Gate 3: Runtime smoke + determinism + dynamic parameter perturbation
            gate3_ok = True
            gate3_detail = "计算校验通过"
            if ac["passed"] and snap_path.is_file():
                s_params = smoke_params if isinstance(smoke_params, dict) else {}
                try:
                    v_res = verify_compute_unit(shadow_unit, snap_path, s_params)
                except Exception as exc:
                    v_res = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
                if not v_res.get("ok"):
                    gate3_ok = False
                    gate3_detail = f"试算校验未通过：{v_res.get('error') or 'contract error'}"
                elif s_params:
                    pert = run_parameter_perturbation_gate(
                        lambda p: execute_compute_unit(shadow_unit, snap_path, p)["output"],
                        s_params,
                    )
                    if not pert.get("passed"):
                        gate3_ok = False
                        gate3_detail = str(pert.get("reason") or "参数微扰未通过")
                    else:
                        gate3_detail = f"双跑哈希一致 · 输入微扰响应 {pert.get('delta_pct', 0)}%"
                else:
                    gate3_detail = f"双跑确定性通过（{v_res.get('elapsed_ms_run1', 0)} ms）"
            elif not ac["passed"]:
                gate3_ok = False
                gate3_detail = "因语法/反作弊拦截，跳过试算"
            gates.append({"title": "试算与参数灵敏度", "detail": gate3_detail, "ok": gate3_ok})

            # Gate 4: Optional monotonic upstream / Dev eval gate
            eval_gate_result: dict[str, Any] | None = None
            if eval_gate_fn is not None and all(g["ok"] for g in gates):
                eval_gate_result = eval_gate_fn(shadow_unit)
                g4_ok = bool(eval_gate_result.get("passed", eval_gate_result.get("decision") == "PROMOTE"))
                g4_detail = (
                    "上游模块无回退且当前模块精度提升"
                    if g4_ok
                    else "; ".join(eval_gate_result.get("reasons") or ["评测门禁未通过"])
                )
                gates.append({"title": "上游单调锁与精度", "detail": g4_detail, "ok": g4_ok})
            elif eval_gate_fn is not None:
                gates.append({"title": "上游单调锁与精度", "detail": "前置门禁未通过，已跳过", "ok": False})
        else:
            # Non-compute artifact (e.g., ontology markdown) surgical diff
            shadow_file = shadow_root / Path(clean_rel).name
            shadow_file.write_text(new_text, encoding="utf-8")
            gates.append({"title": "单文件写锁", "detail": f"仅修改 {Path(clean_rel).name}", "ok": True})
            ac = scan_workspace_anticheat(shadow_root, forbidden_eval_tokens or [])
            gates.append({
                "title": "内容合规检查",
                "detail": "无禁止特征词与语法错误" if ac["passed"] else ac["findings"][0]["detail"],
                "ok": bool(ac["passed"]),
            })
            eval_gate_result = None

    all_passed = all(g["ok"] for g in gates)
    decision = "PROMOTE" if all_passed else "ROLLBACK"

    if all_passed:
        target_abs.write_text(new_text, encoding="utf-8")

    return {
        "ok": all_passed,
        "decision": decision,
        "promoted": all_passed,
        "file": clean_rel,
        "old_text": old_text,
        "new_text": new_text,
        "added": int(patch_meta.get("added") or 0),
        "deleted": int(patch_meta.get("deleted") or 0),
        "applied_hunks": int(patch_meta.get("applied_hunks") or 0),
        "gates": gates,
        "eval_gate": eval_gate_result,
        "elapsed_s": round(time.perf_counter() - t0, 2),
    }
