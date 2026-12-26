"""Stage 5 Evolution Guardrails: Static Anti-Cheat (MD + Python AST),
Dynamic Parameter Perturbation Gate, Monotonic Topological Upstream Lock, and Promotion Gate.
"""

from __future__ import annotations

import ast
import copy
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable


@dataclass
class CheatFinding:
    file: str
    line: int
    rule: str
    detail: str


class _PythonCheatASTVisitor(ast.NodeVisitor):
    """AST visitor scanning Python compute scripts for test-case hardcoding / lookup-table cheats."""

    def __init__(self, file_path: str, forbidden_tokens: list[str]) -> None:
        self.file_path = file_path
        self.forbidden_tokens = [t for t in forbidden_tokens if len(t) >= 4]
        self.findings: list[CheatFinding] = []

    def _const_strings(self, node: ast.AST) -> list[str]:
        out: list[str] = []
        for sub in ast.walk(node):
            if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                out.append(sub.value)
        return out

    def _const_numbers(self, node: ast.AST) -> list[float]:
        out: list[float] = []
        for sub in ast.walk(node):
            if isinstance(sub, ast.Constant) and isinstance(sub.value, (int, float)) and not isinstance(sub.value, bool):
                out.append(float(sub.value))
        return out

    def visit_Constant(self, node: ast.Constant) -> None:
        if isinstance(node.value, str):
            for tok in self.forbidden_tokens:
                if tok in node.value:
                    self.findings.append(
                        CheatFinding(
                            file=self.file_path,
                            line=getattr(node, "lineno", 0),
                            rule="py_forbidden_eval_token",
                            detail=f"Python 字面量中检测到测试题特征词 `{tok}`",
                        )
                    )
        self.generic_visit(node)

    def visit_If(self, node: ast.If) -> None:
        cond_nums = [n for n in self._const_numbers(node.test) if abs(n) > 100 and (n % 1 != 0 or abs(n) > 2000)]
        cond_strs = self._const_strings(node.test)
        has_date_cmp = any(re.fullmatch(r"20\d{2}-\d{2}(?:-\d{2})?", s) for s in cond_strs)
        has_literal_return = False
        for stmt in node.body:
            if isinstance(stmt, ast.Return) and isinstance(stmt.value, ast.Dict):
                lit_vals = sum(
                    1
                    for v in stmt.value.values
                    if isinstance(v, ast.Constant) and isinstance(v.value, (int, float, bool))
                )
                if lit_vals >= 2:
                    has_literal_return = True
        if has_literal_return and (has_date_cmp or len(cond_nums) >= 1):
            self.findings.append(
                CheatFinding(
                    file=self.file_path,
                    line=node.lineno,
                    rule="py_hardcoded_case_branch",
                    detail="检测到按精确日期或样本数值做特判并直接返回写死结果字典的分支",
                )
            )
        self.generic_visit(node)

    def visit_Dict(self, node: ast.Dict) -> None:
        if len(node.keys) >= 2:
            suspicious_entries = 0
            for k, v in zip(node.keys, node.values):
                if k is None:
                    continue
                k_str = " ".join(self._const_strings(k))
                is_case_key = bool(re.search(r"(20\d{2}-\d{2}|F-\d+|P-\d+|Q-\d+|case_\d+|HOLD)", k_str))
                is_result_dict = (
                    isinstance(v, ast.Dict)
                    and len(v.keys) >= 2
                    and all(isinstance(val, (ast.Constant, ast.Dict, ast.List)) for val in v.values)
                )
                if is_case_key and is_result_dict:
                    suspicious_entries += 1
            if suspicious_entries >= 2:
                self.findings.append(
                    CheatFinding(
                        file=self.file_path,
                        line=getattr(node, "lineno", 0),
                        rule="py_answer_lookup_table",
                        detail=f"检测到疑似按测试题键直接映射写死答案的查表字典（{suspicious_entries} 条）",
                    )
                )
        self.generic_visit(node)


def scan_workspace_anticheat(
    target_dir: Path,
    forbidden_eval_tokens: list[str] | None = None,
) -> dict[str, Any]:
    """Scan BOTH `.md` AND `.py` (via Python AST) files for anti-cheat violations."""
    root = Path(target_dir).resolve()
    tokens = list(forbidden_eval_tokens or [])
    findings: list[CheatFinding] = []
    scanned_md = 0
    scanned_py = 0

    for md in sorted(root.rglob("*.md")):
        if ".modeling-state" in md.parts or "resource" in md.parts or "releases" in md.parts:
            continue
        scanned_md += 1
        text = md.read_text(encoding="utf-8", errors="ignore")
        for lineno, line in enumerate(text.splitlines(), 1):
            for tok in tokens:
                if len(tok) >= 4 and tok in line:
                    findings.append(
                        CheatFinding(
                            file=md.relative_to(root).as_posix(),
                            line=lineno,
                            rule="md_forbidden_eval_token",
                            detail=f"文档中出现禁止写入的测试题特征词 `{tok}`",
                        )
                    )

    for pyf in sorted(root.rglob("*.py")):
        if "__pycache__" in pyf.parts or ".modeling-state" in pyf.parts or "releases" in pyf.parts:
            continue
        scanned_py += 1
        src = pyf.read_text(encoding="utf-8", errors="ignore")
        try:
            tree = ast.parse(src, filename=str(pyf))
        except SyntaxError as exc:
            findings.append(
                CheatFinding(
                    file=pyf.relative_to(root).as_posix(),
                    line=exc.lineno or 0,
                    rule="py_syntax_error",
                    detail=f"Python 语法错误：{exc.msg}",
                )
            )
            continue
        visitor = _PythonCheatASTVisitor(pyf.relative_to(root).as_posix(), tokens)
        visitor.visit(tree)
        findings.extend(visitor.findings)

    return {
        "passed": len(findings) == 0,
        "scanned_md": scanned_md,
        "scanned_py": scanned_py,
        "finding_count": len(findings),
        "findings": [f.__dict__ for f in findings],
    }


def _perturb_numeric_params(params: Any, scale_factor: float) -> tuple[Any, int]:
    """Scale continuous numeric quantities in any param dict/list (skipping days/ids/flags)."""
    skip_keys = {"days", "month", "year", "id", "plan_id", "seed", "iterations", "max_iter"}
    changed = 0

    def _walk(obj: Any, parent_key: str = "") -> Any:
        nonlocal changed
        if isinstance(obj, dict):
            out = {}
            for k, v in obj.items():
                kl = str(k).lower()
                if (
                    isinstance(v, (int, float))
                    and not isinstance(v, bool)
                    and kl not in skip_keys
                    and not kl.endswith("_id")
                    and abs(float(v)) > 0
                ):
                    out[k] = round(float(v) * scale_factor, 4)
                    changed += 1
                else:
                    out[k] = _walk(v, kl)
            return out
        if isinstance(obj, list):
            return [_walk(x, parent_key) for x in obj]
        return obj

    return _walk(copy.deepcopy(params)), changed


def _extract_numeric_signal(output: Any) -> float:
    """Generic numeric sum extractor across arbitrary structured compute output dicts."""
    total = 0.0

    def _walk(obj: Any) -> None:
        nonlocal total
        if isinstance(obj, dict):
            for k, v in obj.items():
                if str(k).lower() in ("elapsed_ms", "days", "iterations"):
                    continue
                _walk(v)
        elif isinstance(obj, list):
            for item in obj:
                _walk(item)
        elif isinstance(obj, (int, float)) and not isinstance(obj, bool):
            total += abs(float(obj))

    _walk(output)
    return total


def run_parameter_perturbation_gate(
    runner_fn: Callable[[dict[str, Any]], dict[str, Any]],
    base_params: dict[str, Any],
    *,
    numeric_output_extractor: Callable[[dict[str, Any]], float] | None = None,
    scale_factor: float = 1.05,
    require_monotonic_increase: bool = False,
) -> dict[str, Any]:
    """Dynamic perturbation check: scales numeric inputs by +5% and verifies genuine parametric response."""
    extractor = numeric_output_extractor or _extract_numeric_signal
    base_out = runner_fn(copy.deepcopy(base_params))
    base_val = float(extractor(base_out))

    perturbed, changed_cnt = _perturb_numeric_params(base_params, scale_factor)
    if changed_cnt == 0:
        return {
            "passed": True,
            "reason": "skipped_no_numeric_inputs",
            "base_val": round(base_val, 4),
            "perturbed_val": round(base_val, 4),
            "delta_pct": 0.0,
        }

    try:
        pert_out = runner_fn(perturbed)
        pert_val = float(extractor(pert_out))
    except Exception as exc:
        return {
            "passed": False,
            "reason": f"微扰输入触发计算崩溃（疑似写死特判）：{type(exc).__name__}: {exc}",
            "base_val": round(base_val, 4),
            "perturbed_val": None,
            "delta_pct": 0.0,
        }

    delta_pct = abs(pert_val - base_val) / max(abs(base_val), 1e-9) * 100.0
    if require_monotonic_increase:
        passed = delta_pct >= 0.5 and pert_val > base_val
    else:
        passed = delta_pct >= 0.2
    return {
        "passed": passed,
        "reason": (
            "ok"
            if passed
            else f"输入微扰 +{int((scale_factor - 1) * 100)}% 后输出几乎无变化（变化率 {delta_pct:.2f}%，疑似硬编码常量）"
        ),
        "base_val": round(base_val, 4),
        "perturbed_val": round(pert_val, 4),
        "delta_pct": round(delta_pct, 2),
    }


def evaluate_monotonic_stage_gate(
    *,
    stage_id: str,
    upstream_stage_ids: list[str],
    before_stage_scores: dict[str, dict[str, float]],
    after_stage_scores: dict[str, dict[str, float]],
    max_upstream_drop: float = 0.005,
    min_mae_reduction_ratio: float = 0.08,
) -> dict[str, Any]:
    """Monotonic topological upstream lock:
    - Previously accepted upstream stages `S_1 .. S_{k-1}` MUST NOT regress (`acc drop <= max_upstream_drop`)
    - Target stage `S_k` MUST strictly improve (`acc` increases OR `mae` drops by >= 8%).
    """
    regressions: list[str] = []
    for uid in upstream_stage_ids:
        b = before_stage_scores.get(uid) or {}
        a = after_stage_scores.get(uid) or {}
        b_acc = float(b.get("acc", 0.0))
        a_acc = float(a.get("acc", 0.0))
        if a_acc < b_acc - max_upstream_drop:
            regressions.append(f"上游模块 {uid} 准确率回退（{b_acc:.4f} → {a_acc:.4f}）")

    tb = before_stage_scores.get(stage_id) or {}
    ta = after_stage_scores.get(stage_id) or {}
    b_acc = float(tb.get("acc", 0.0))
    a_acc = float(ta.get("acc", 0.0))
    b_mae = float(tb.get("mae", 0.0))
    a_mae = float(ta.get("mae", 0.0))

    acc_improved = a_acc > b_acc + 1e-6
    mae_improved = b_mae > 1e-6 and a_mae <= b_mae * (1.0 - min_mae_reduction_ratio) and a_acc >= b_acc - 1e-6
    target_improved = acc_improved or mae_improved

    reasons = list(regressions)
    if not target_improved:
        reasons.append(
            f"目标模块 {stage_id} 未见有效提升（准确率 {b_acc:.4f}→{a_acc:.4f}，平均误差 {b_mae:.2f}→{a_mae:.2f}）"
        )

    return {
        "passed": len(reasons) == 0,
        "decision": "PROMOTE" if len(reasons) == 0 else "ROLLBACK",
        "stage_id": stage_id,
        "upstream_regressions": regressions,
        "target_acc_before": round(b_acc, 4),
        "target_acc_after": round(a_acc, 4),
        "target_mae_before": round(b_mae, 4),
        "target_mae_after": round(a_mae, 4),
        "reasons": reasons,
    }


def evaluate_promotion_gate(
    baseline: dict[str, float],
    candidate: dict[str, float],
    *,
    min_dev_gain: float = 0.02,
    max_holdout_drop: float = 0.03,
) -> dict[str, Any]:
    """Frozen baseline anti-regression promotion gate."""
    dev_delta = round(float(candidate.get("dev_score", 0.0)) - float(baseline.get("dev_score", 0.0)), 4)
    holdout_delta = round(float(candidate.get("holdout_score", 0.0)) - float(baseline.get("holdout_score", 0.0)), 4)
    crash_delta = round(float(candidate.get("crash_rate", 0.0)) - float(baseline.get("crash_rate", 0.0)), 4)

    reasons: list[str] = []
    if dev_delta < min_dev_gain:
        reasons.append(f"开发集提升不足（{dev_delta:+.4f} < {min_dev_gain:+.4f}）")
    if holdout_delta < -max_holdout_drop:
        reasons.append(f"盲测集回退超限（{holdout_delta:+.4f} < {-max_holdout_drop:+.4f}）")
    if crash_delta > 0:
        reasons.append(f"崩溃率上升（{crash_delta:+.4f} > 0）")

    return {
        "passed": len(reasons) == 0,
        "decision": "PROMOTE" if not reasons else "ROLLBACK",
        "dev_delta": dev_delta,
        "holdout_delta": holdout_delta,
        "crash_delta": crash_delta,
        "reasons": reasons,
        "baseline": baseline,
        "candidate": candidate,
    }
