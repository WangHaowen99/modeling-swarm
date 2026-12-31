"""Stage 2 Modular Compute Unit Generator & Stage 3 Compute Verifier.

Generates strictly modular `compute/<unit_name>/` packages aligned with
`.modeling-state/compute_module_plan.json` (Tarjan SCC topological decomposition):
  - `compute.yaml`
  - `solve.py` (pure orchestrator calling `stages/m1..mk` in order)
  - `stages/<module_file>.py` (one focused module per SCC/layer)

Immediately verifies every generated unit against the real read-only `snapshot.sqlite`
using `core/runtime.py:verify_compute_unit` and `core/evolution_guard.py:scan_workspace_anticheat`,
with bounded smoke-test self-repair.
"""

from __future__ import annotations

import json
import re
import time
import threading
from pathlib import Path
from typing import Any

import yaml

from jiuwenswarm.extensions.modeling_studio.backend.core.compute_graph import (
    plan_and_save_compute_modules,
)
from jiuwenswarm.extensions.modeling_studio.backend.core.concurrent_ops import update_progress
from jiuwenswarm.extensions.modeling_studio.backend.core.evolution_guard import (
    scan_workspace_anticheat,
)
from jiuwenswarm.extensions.modeling_studio.backend.core.runtime import (
    open_readonly_snapshot,
    verify_compute_unit,
)
from jiuwenswarm.extensions.modeling_studio.backend.core.session_llm import (
    SessionLLMClient,
    extract_json_payload,
    merge_run_summary,
)

COMPUTE_GEN_SYSTEM = """你是知识建模 Stage 2 的【模块化计算代码工程师】。
你需要根据给定的「Tarjan SCC 模块拆分计划」、「SQLite 只读数据库表结构与真实样本行」以及「业务规则与计算公式文档」，生成一个结构清晰、纯确定性、严格模块化的 Python 计算单元。

必须严格遵守以下运行时与模块化契约：
1. `compute.yaml` 清单必填字段（YAML 格式）：
   - `name`: 计算单元名称
   - `mode`: `script`
   - `entry`: `solve.py`
   - `input_schema`: `{"type": "object", "required": [], "properties": {...}}`（将所有入参设为可选带默认值，确保空 `{}` 冒烟不报错）
   - `data_views`: 字典，键为只读视图名（系统会自动将快照全部业务表以原表名注册进 `data_views`，也可补充自定义别名或带过滤/聚合的 `SELECT ...` 视图，禁止任何写操作）。
2. 运行时签名：`solve.py` 必须暴露 `def run(params: dict, ctx) -> dict:`（注意：**第一个参数是 `params`，第二个参数是 `ctx`**！）。
   - `ctx` 是只读 `ComputeContext`，提供 `ctx.query(view_name, params=None) -> list[dict]` 与 `ctx.query_one(view_name, params=None) -> dict | None`，其中 `view_name` 必须是 `compute.yaml` 的 `data_views` 中声明的视图名！
   - 严禁写数据库、严禁使用 `sqlite3.connect` 直接打开文件、严禁访问网络或读写磁盘文件。
   - 严禁使用 `random`、当前时间或任何非确定性来源（双跑结果 SHA-256 必须完全一致）。
   - 每次执行必须至少调用 1 次 `ctx.query(...)` 读取真实数据库表（不得跳过数据库硬编码数据）。
3. 严格模块化（不可把所有计算塞进 `solve.py`）：
   - 必须按照给定 `compute_module_plan` 中的每一个 `file`（如 `stages/m1_stage.py`、`stages/m2_loop.py` 等）生成独立模块文件，并生成空的 `stages/__init__.py`。
   - 每个模块文件暴露 `def run_stage(params: dict, ctx, state: dict) -> dict:`，负责本模块内节点的数值计算并把结果写入 `state`。
   - `solve.py` 只做参数规范化、按 `m1 -> m2 -> ... -> mk` 拓扑顺序依次调用各模块并汇总最终结构化返回字典。
   - 对于 `kind="closed_loop_scc"` 的回流模块，必须在模块内部实现不动点迭代（例如最多 20–30 步收敛到 `< 1e-4` 误差）而不是简单开环跳过。
4. 严禁硬编码测试样例或写死答案：所有产能、收率、系数、连接关系、上下限必须从 `ctx.query(...)` 实时读取（只有通用数学常量/默认迭代上限除外）。
5. 容错与默认值：当 `params` 为空字典 `{}`（冒烟测试）时，自动从数据库样本或合理默认参数构造可运行输入，确保 `run({}, ctx)` 能正常返回合法的 JSON-serializable 字典。
6. 严禁臆造或篡改枚举/等级口径：涉及信用评级、准入门槛、产品分类等枚举比较时，必须严格遵守业务规则原文中的等级序与阈值（例如数据库字段值为 `B级` 时，绝不可私自映射为 `A-级` 来绕过 `A-级(含)以上` 准入门槛），并在输出中保留原始字段值与明确的判定依据。

只输出合法 JSON 对象，键为相对于 `compute/<unit_name>/` 的路径，值为完整文本内容：
{
  "files": {
    "compute.yaml": "name: ...\\nmode: script\\nentry: solve.py\\ninput_schema:\\n  type: object\\n  required: []\\n  properties: {}\\ndata_views:\\n  all_units: SELECT * FROM units\\n",
    "solve.py": "python source...",
    "stages/__init__.py": "",
    "stages/m1_stage.py": "python source...",
    ...
  },
  "smoke_params": {}
}"""

COMPUTE_REPAIR_SYSTEM = """你是计算单元冒烟修复工程师。
刚生成的计算单元在真实只读 `snapshot.sqlite` 冒烟验证中失败了。请精准定位报错根因（如表名/列名拼写、空值处理、除零、类型转换、语法或导入路径），只输出需要修改的文件完整内容（不要更改模块划分，不要硬编码答案）。

只输出合法 JSON 对象：
{
  "diagnosis": "一句话根因说明",
  "files": {
    "相对路径（如 stages/m1_stage.py 或 solve.py）": "修复后的完整文件内容"
  }
}"""


def _snapshot_schema_and_samples(snapshot_path: Path, max_rows_per_table: int = 40) -> str:
    """Build compact table schema + real data snapshot excerpt for accurate SQL authoring."""
    if not snapshot_path.is_file():
        return "(无 snapshot.sqlite)"
    conn = open_readonly_snapshot(snapshot_path)
    try:
        tables = [
            str(r[0])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall()
        ]
        parts: list[str] = []
        for tb in tables:
            cols = [f"{r[1]}({r[2]})" for r in conn.execute(f'PRAGMA table_info("{tb}")').fetchall()]
            cnt = int(conn.execute(f'SELECT COUNT(*) FROM "{tb}"').fetchone()[0])
            lim = cnt if cnt <= 60 else max_rows_per_table
            rows = [
                dict(r)
                for r in conn.execute(f'SELECT * FROM "{tb}" LIMIT ?', (lim,)).fetchall()
            ]
            parts.append(f"### 表 `{tb}`（共 {cnt} 行）\n列：{', '.join(cols)}\n样本行：\n{json.dumps(rows, ensure_ascii=False)}")
        return "\n\n".join(parts)[:38000]
    finally:
        conn.close()


def _collect_compute_rules_context(workspace: Path) -> str:
    """Collect global calculation backbone docs + ontology rule/operation/metric docs + parameter cards."""
    parts: list[str] = []

    # 1. Highest priority: global_backbone_docs identified in Stage 0.5 corpus routing
    route_path = workspace / ".modeling-state" / "corpus_route.json"
    backbone_files: list[str] = []
    if route_path.is_file():
        try:
            cr = json.loads(route_path.read_text(encoding="utf-8"))
            for key in ("global_backbone_docs", "inline_catalog_docs"):
                for d in cr.get(key) or []:
                    rel = d.strip() if isinstance(d, str) else str(d.get("file") or d.get("text_file") or "")
                    if rel and rel not in backbone_files:
                        backbone_files.append(rel)
            if not backbone_files:
                for d in cr.get("documents") or []:
                    if d.get("role") == "global_backbone" and (d.get("file") or d.get("text_file")):
                        backbone_files.append(str(d.get("file") or d.get("text_file")))
        except Exception:
            pass
    if not backbone_files:
        text_dir = workspace / "resource" / "text"
        if text_dir.is_dir():
            cands = [
                p for p in sorted(text_dir.rglob("*"))
                if p.is_file() and p.suffix.lower() in {".md", ".txt"} and p.stat().st_size <= 80_000
            ]
            cands.sort(key=lambda p: p.stat().st_size)
            backbone_files = [p.relative_to(workspace).as_posix() for p in cands[:6]]

    # Put compact rules docs first (full content), then larger backbone docs
    backbone_paths = [(rel, workspace / rel) for rel in backbone_files if (workspace / rel).is_file()]
    backbone_paths.sort(key=lambda item: item[1].stat().st_size)
    for rel, fp in backbone_paths[:8]:
        txt = fp.read_text(encoding="utf-8", errors="ignore")
        limit = 16000 if len(txt) <= 16000 else 18000
        parts.append(f"## 核心计算规则原文 `{fp.name}`\n{txt[:limit]}")

    # 2. Parameter cards extracted from entity dossiers (compact factual parameters)
    pc_path = workspace / ".modeling-state" / "parameter_cards.json"
    if pc_path.is_file():
        try:
            pc_txt = pc_path.read_text(encoding="utf-8", errors="ignore")
            parts.append(f"## 实体参数卡摘要\n{pc_txt[:6000]}")
        except Exception:
            pass

    # 3. Distilled ontology rules & operations
    onto = workspace / "ontology"
    for kind in ("rule", "operation", "metric"):
        kdir = onto / kind
        if not kdir.is_dir():
            continue
        for fp in sorted(kdir.glob("*.md")):
            txt = fp.read_text(encoding="utf-8", errors="ignore")
            parts.append(f"## ontology/{kind}/{fp.name}\n{txt[:1600]}")

    return "\n\n".join(parts)[:68000]


def _safe_write_unit_files(unit_dir: Path, files: dict[str, Any]) -> list[str]:
    written: list[str] = []
    unit_dir.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        clean = Path(str(rel or "").strip()).as_posix().lstrip("./")
        if not clean or ".." in Path(clean).parts or Path(clean).is_absolute():
            continue
        target = (unit_dir / clean).resolve()
        if not target.is_relative_to(unit_dir.resolve()):
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(str(content or ""), encoding="utf-8")
        written.append(clean)
    if not (unit_dir / "stages" / "__init__.py").is_file() and (unit_dir / "stages").is_dir():
        (unit_dir / "stages" / "__init__.py").write_text("", encoding="utf-8")
    return sorted(written)


def ensure_all_snapshot_table_views(
    snapshot_path: Path,
    existing_views: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Merge existing declared views with every non-system table in snapshot.sqlite by exact table name."""
    merged: dict[str, str] = {}
    if isinstance(existing_views, dict):
        for k, v in existing_views.items():
            key = str(k or "").strip()
            val = str(v or "").strip()
            if key and val:
                merged[key] = val
    if not snapshot_path.is_file():
        return merged
    conn = open_readonly_snapshot(snapshot_path)
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
        for r in rows:
            tb = str(r[0])
            if tb and tb not in merged:
                merged[tb] = f'SELECT * FROM "{tb}"'
    finally:
        conn.close()
    return merged


def generate_compute_unit_from_plan(
    workspace: Path,
    unit_name: str = "primary_solver",
    *,
    session_id: str | None = None,
    llm: SessionLLMClient | None = None,
    smoke_params: dict[str, Any] | None = None,
    extra_requirements: str = "",
    max_repair_rounds: int = 2,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Generate a modular compute unit per `.modeling-state/compute_module_plan.json` and verify via runtime.py."""
    t0 = time.perf_counter()
    ws = Path(workspace).resolve()
    safe_unit = re.sub(r"[^a-zA-Z0-9_\-]+", "_", str(unit_name or "primary_solver")).strip("_") or "primary_solver"
    snap = ws / "resource" / "snapshot.sqlite"
    if not snap.is_file():
        return {"ok": False, "error": "工作区缺少只读数据快照 resource/snapshot.sqlite，无法生成与验证计算模块。"}

    plan_path = ws / ".modeling-state" / "compute_module_plan.json"
    if plan_path.is_file():
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
    else:
        plan = plan_and_save_compute_modules(ws)
        if not plan.get("ok"):
            return plan

    unit_dir = ws / "compute" / safe_unit
    schema_ctx = _snapshot_schema_and_samples(snap)
    rules_ctx = _collect_compute_rules_context(ws)

    owns_llm = llm is None
    client = llm or SessionLLMClient.for_expert(session_id, 'compute_engineer', cancel_event=cancel_event)

    update_progress(
        ws,
        phase="stage2_compute_generate",
        label=f"正在生成计算步骤（{safe_unit}）",
        done=0,
        total=max_repair_rounds + 2,
        detail=f"共 {len(plan.get('modules') or [])} 个计算步骤",
        running=True,
        elapsed_s=0.0,
        concurrency=1,
    )

    try:
        user_prompt = (
            f"目标计算单元名：`{safe_unit}`\n\n"
            f"【Tarjan SCC 模块拆分计划】\n{json.dumps(plan, ensure_ascii=False, indent=2)}\n\n"
            f"【SQLite 只读数据库表结构与真实样本行】\n{schema_ctx}\n\n"
            f"【业务规则与本体定义】\n{rules_ctx}\n"
        )
        if isinstance(smoke_params, dict) and smoke_params:
            user_prompt += (
                "\n【约定调用入参示例（smoke_params，请在 solve.py 与各 stage 中精确支持这些入参键名与含义）】\n"
                + json.dumps(smoke_params, ensure_ascii=False, indent=2)
                + "\n"
            )
        if extra_requirements.strip():
            user_prompt += f"\n【附加计算要求与输入/输出约定】\n{extra_requirements.strip()}\n"

        raw = client.chat(
            stage="stage2_compute_generate",
            system=COMPUTE_GEN_SYSTEM,
            user=user_prompt,
            temperature=0.0,
            max_tokens=16000,
            json_mode=False,
        )
        parsed = extract_json_payload(raw)
        if not isinstance(parsed, dict) or not isinstance(parsed.get("files"), dict):
            return {"ok": False, "error": "计算模块生成返回格式异常，缺少 files 字段。"}

        written = _safe_write_unit_files(unit_dir, parsed["files"])
        effective_smoke = smoke_params if isinstance(smoke_params, dict) and smoke_params else (
            parsed.get("smoke_params") if isinstance(parsed.get("smoke_params"), dict) else {}
        )

        # Ensure compute.yaml exists, has all required runtime.py manifest fields, and registers all snapshot tables
        def _ensure_compute_yaml() -> None:
            yml_path = unit_dir / "compute.yaml"
            raw_m: dict[str, Any] = {}
            if yml_path.is_file():
                try:
                    loaded = yaml.safe_load(yml_path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        raw_m = loaded
                except Exception:
                    raw_m = {}
            raw_m.setdefault("name", safe_unit)
            if raw_m.get("mode") not in ("script", "solver_family", "pure_args"):
                raw_m["mode"] = "script"
            raw_m["entry"] = str(raw_m.get("entry") or "solve.py").split(":", 1)[0].strip() or "solve.py"
            if not isinstance(raw_m.get("input_schema"), dict):
                raw_m["input_schema"] = {"type": "object", "required": [], "properties": {}}
            existing_views = raw_m.get("data_views") if isinstance(raw_m.get("data_views"), dict) else None
            raw_m["data_views"] = ensure_all_snapshot_table_views(snap, existing_views)
            raw_m.setdefault("modules", [m["file"] for m in (plan.get("modules") or [])])
            yml_path.write_text(yaml.safe_dump(raw_m, allow_unicode=True, sort_keys=False), encoding="utf-8")
            if "compute.yaml" not in written:
                written.append("compute.yaml")

        def _safe_verify() -> dict[str, Any]:
            try:
                return verify_compute_unit(unit_dir, snap, effective_smoke)
            except Exception as exc:
                return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

        _ensure_compute_yaml()

        # Verify & bounded smoke-test self-repair
        verify_res = _safe_verify()
        anticheat = scan_workspace_anticheat(unit_dir)
        repair_history: list[dict[str, Any]] = []

        for r_idx in range(1, max(0, int(max_repair_rounds)) + 1):
            if verify_res.get("ok") and anticheat.get("passed"):
                break
            update_progress(
                ws,
                phase="stage2_compute_repair",
                label=f"正在自动修复计算步骤试算问题（第 {r_idx} 轮）",
                done=r_idx,
                total=max_repair_rounds + 2,
                detail=str(verify_res.get("error") or "防作弊/合约修复")[:80],
                running=True,
                elapsed_s=round(time.perf_counter() - t0, 1),
                concurrency=1,
            )
            cur_files = {
                p.relative_to(unit_dir).as_posix(): p.read_text(encoding="utf-8", errors="ignore")
                for p in sorted(unit_dir.rglob("*"))
                if p.is_file() and "__pycache__" not in p.parts and p.suffix in {".py", ".yaml", ".yml"}
            }
            err_msg = verify_res.get("error") or ""
            if not anticheat.get("passed"):
                err_msg += " | AntiCheat: " + "; ".join(f["detail"] for f in anticheat.get("findings") or [])
            repair_prompt = (
                f"冒烟报错：\n{err_msg}\n\n"
                f"冒烟输入 params：\n{json.dumps(effective_smoke, ensure_ascii=False)}\n\n"
                f"当前代码文件：\n{json.dumps(cur_files, ensure_ascii=False)[:24000]}\n\n"
                f"数据库表结构参考：\n{schema_ctx[:10000]}"
            )
            try:
                fix_raw = client.chat(
                    stage="stage2_compute_repair",
                    system=COMPUTE_REPAIR_SYSTEM,
                    user=repair_prompt,
                    temperature=0.0,
                    max_tokens=10000,
                    json_mode=False,
                )
                fix_parsed = extract_json_payload(fix_raw)
                if isinstance(fix_parsed, dict) and isinstance(fix_parsed.get("files"), dict):
                    fixed_paths = _safe_write_unit_files(unit_dir, fix_parsed["files"])
                    _ensure_compute_yaml()
                    repair_history.append({
                        "round": r_idx,
                        "diagnosis": str(fix_parsed.get("diagnosis") or ""),
                        "files": fixed_paths,
                    })
            except Exception as exc:
                repair_history.append({"round": r_idx, "error": str(exc)})
            verify_res = _safe_verify()
            anticheat = scan_workspace_anticheat(unit_dir)

        elapsed_s = round(time.perf_counter() - t0, 2)
        usage = client.summary()
        merge_run_summary(ws, "stage2_compute", usage)

        # Persist smoke params for Stage 3 / Stage 5 verification
        meta_path = ws / ".modeling-state" / f"compute_unit_{safe_unit}.json"
        meta = {
            "ok": bool(verify_res.get("ok") and anticheat.get("passed")),
            "unit_name": safe_unit,
            "unit_dir": f"compute/{safe_unit}",
            "files": sorted(set(written)),
            "module_count": len(plan.get("modules") or []),
            "smoke_params": effective_smoke,
            "verify": verify_res,
            "anticheat": anticheat,
            "repair_history": repair_history,
            "elapsed_s": elapsed_s,
            "llm_usage": usage,
        }
        meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        update_progress(
            ws,
            phase="stage2_compute_done",
            label="计算步骤构建完成" if meta["ok"] else "计算步骤构建完成（存在待修复项）",
            done=max_repair_rounds + 2,
            total=max_repair_rounds + 2,
            detail=f"{len(plan.get('modules') or [])} 个计算步骤 · 试算{'通过' if verify_res.get('ok') else '未通过'}",
            running=False,
            elapsed_s=elapsed_s,
            concurrency=1,
        )
        return meta
    finally:
        if owns_llm:
            client.close()


def verify_all_compute_units(workspace: Path) -> dict[str, Any]:
    """Verify every compute unit under `compute/*/` with runtime.py smoke/determinism + anti-cheat scan."""
    ws = Path(workspace).resolve()
    cdir = ws / "compute"
    snap = ws / "resource" / "snapshot.sqlite"
    if not cdir.is_dir():
        return {"available": False, "ok": True, "units": [], "issues": []}

    unit_dirs = sorted(p.parent for p in cdir.glob("*/compute.yaml"))
    if not unit_dirs:
        return {"available": False, "ok": True, "units": [], "issues": []}

    units_out: list[dict[str, Any]] = []
    issues: list[dict[str, str]] = []
    for udir in unit_dirs:
        uname = udir.name
        meta_file = ws / ".modeling-state" / f"compute_unit_{uname}.json"
        smoke_params: dict[str, Any] = {}
        if meta_file.is_file():
            try:
                saved = json.loads(meta_file.read_text(encoding="utf-8"))
                if isinstance(saved.get("smoke_params"), dict):
                    smoke_params = saved["smoke_params"]
            except Exception:
                pass
        ac = scan_workspace_anticheat(udir)
        if not ac["passed"]:
            for f in ac["findings"]:
                issues.append({
                    "severity": "error",
                    "code": "COMPUTE_ANTICHEAT",
                    "file": f"compute/{uname}/{f['file']}",
                    "message": f["detail"],
                })
        if snap.is_file():
            v_res = verify_compute_unit(udir, snap, smoke_params)
            if not v_res.get("ok"):
                issues.append({
                    "severity": "error",
                    "code": "COMPUTE_VERIFY_FAILED",
                    "file": f"compute/{uname}/solve.py",
                    "message": str(v_res.get("error") or "计算单元冒烟/确定性校验失败"),
                })
        else:
            v_res = {"ok": False, "error": "缺少 snapshot.sqlite"}
            issues.append({
                "severity": "warning",
                "code": "COMPUTE_NO_SNAPSHOT",
                "file": f"compute/{uname}/compute.yaml",
                "message": "缺少只读数据快照，跳过计算冒烟执行",
            })
        units_out.append({
            "name": uname,
            "ok": bool(v_res.get("ok") and ac["passed"]),
            "elapsed_ms": v_res.get("elapsed_ms"),
            "deterministic": v_res.get("deterministic"),
            "write_blocked": v_res.get("write_blocked"),
            "anticheat_passed": ac["passed"],
            "error": v_res.get("error"),
        })

    err_cnt = sum(1 for i in issues if i["severity"] == "error")
    return {
        "available": True,
        "ok": err_cnt == 0,
        "error_count": err_cnt,
        "units": units_out,
        "issues": issues,
    }
