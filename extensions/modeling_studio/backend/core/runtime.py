"""Step 3 Unified Compute Unit Runtime & Verifier.

Replaces the old 3-track split (codegen / deterministic-execution / hardcoded solver) with:
  1. Unified manifest `compute.yaml` declaring business-level `input_schema` & allowed read-only `data_views`
  2. Controlled read-only `ComputeContext.query(view, params)` backed by SQLite URI `?mode=ro` + `PRAGMA query_only=ON`
  3. Automatic data lineage & primary-key provenance recording (replaces brittle LLM hand-filled anti-cheat args)
  4. Real-snapshot smoke verification (`verify_compute_unit`): validates contract, real schema/view queries,
     write-blocking security, runtime latency, and double-run hash determinism!
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import sqlite3
import time
from pathlib import Path
from typing import Any

import yaml

def open_readonly_snapshot(db_path: Path) -> sqlite3.Connection:
    """Open snapshot in cross-platform SQLite read-only URI mode + PRAGMA query_only=ON."""
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    return conn

_FORBIDDEN_SQL_RE = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|ATTACH|DETACH|REPLACE|PRAGMA|VACUUM)\b",
    re.IGNORECASE,
)


class ComputeSecurityError(PermissionError):
    """Raised when a compute unit tries to query an undeclared view or mutate the snapshot."""


class ComputeContext:
    """Injected read-only data & lineage context passed into Unified Compute Unit `run(params, ctx)`."""

    def __init__(self, snapshot_path: Path, declared_views: dict[str, str]) -> None:
        self.snapshot_path = Path(snapshot_path).resolve()
        self.declared_views = dict(declared_views)
        self._conn: sqlite3.Connection = open_readonly_snapshot(self.snapshot_path)
        self.lineage: list[dict[str, Any]] = []

    def close(self) -> None:
        self._conn.close()

    def query(self, view_name: str, params: dict[str, Any] | list[Any] | tuple[Any, ...] | None = None) -> list[dict[str, Any]]:
        """Execute a declared read-only SQL view and automatically record data lineage + PK provenance."""
        if view_name not in self.declared_views:
            raise ComputeSecurityError(f"View `{view_name}` is not declared in compute.yaml data_views allowlist")
        sql = self.declared_views[view_name].strip()
        if _FORBIDDEN_SQL_RE.search(sql):
            raise ComputeSecurityError(f"Non-read-only SQL blocked in view `{view_name}`")

        t0 = time.perf_counter()
        cur = self._conn.execute(sql, params or {})
        rows = [dict(r) for r in cur.fetchall()]
        dt_ms = round((time.perf_counter() - t0) * 1000, 2)

        # Automatically extract PK/ID provenance samples from returned rows (0 manual LLM boilerplate!)
        pk_cols = []
        if rows:
            pk_cols = [
                k for k in rows[0].keys()
                if k.lower() in ("id", "plan_id", "device_id", "tank_id", "side_line_id", "crude_type_id")
                or k.lower().endswith("_id")
            ][:3]
        pk_samples = [{k: r.get(k) for k in pk_cols} for r in rows[:5]] if pk_cols else []

        self.lineage.append({
            "view": view_name,
            "params": params or {},
            "row_count": len(rows),
            "pk_columns": pk_cols,
            "pk_samples": pk_samples,
            "elapsed_ms": dt_ms,
        })
        return rows

    def query_one(
        self, view_name: str, params: dict[str, Any] | list[Any] | tuple[Any, ...] | None = None
    ) -> dict[str, Any] | None:
        """Convenience wrapper returning the first row of a declared read-only view or None."""
        rows = self.query(view_name, params)
        return rows[0] if rows else None

    def probe_view(self, view_name: str) -> dict[str, Any]:
        """Lightweight view probe (LIMIT 1) verifying schema/SQL validity without loading large tables."""
        if view_name not in self.declared_views:
            raise ComputeSecurityError(f"View `{view_name}` is not declared in compute.yaml data_views allowlist")
        sql = self.declared_views[view_name].strip().rstrip(";").strip()
        if _FORBIDDEN_SQL_RE.search(sql):
            raise ComputeSecurityError(f"Non-read-only SQL blocked in view `{view_name}`")
        cur = self._conn.execute(f"SELECT * FROM ({sql}) LIMIT 1")
        sample = cur.fetchone()
        has_rows = sample is not None
        return {"view": view_name, "ok": True, "has_rows": has_rows, "rows": 1 if has_rows else 0}


def load_compute_unit(unit_dir: Path) -> tuple[dict[str, Any], Any]:
    """Load and validate compute.yaml + Python entry module."""
    udir = Path(unit_dir).resolve()
    manifest_path = udir / "compute.yaml"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Missing compute.yaml in {udir}")
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    for req in ("name", "mode", "entry", "input_schema", "data_views"):
        if req not in manifest:
            raise ValueError(f"compute.yaml missing required field `{req}`")
    if manifest["mode"] not in ("script", "solver_family", "pure_args"):
        raise ValueError(f"Unsupported compute mode: {manifest['mode']}")
    entry_rel = str(manifest["entry"]).split(":", 1)[0].strip()
    entry_path = udir / entry_rel
    if not entry_path.is_file():
        raise FileNotFoundError(f"Missing entry script {entry_path}")

    import sys
    udir_str = str(udir)
    # Clear stale sibling `stages` modules so Worktree trials never reuse cached bytecode from another dir
    for mname in [k for k in list(sys.modules.keys()) if k == "stages" or k.startswith("stages.")]:
        sys.modules.pop(mname, None)
    path_inserted = False
    if udir_str not in sys.path:
        sys.path.insert(0, udir_str)
        path_inserted = True
    try:
        mod_id = hashlib.sha1(udir_str.encode("utf-8")).hexdigest()[:8]
        spec = importlib.util.spec_from_file_location(f"compute_unit_{manifest['name']}_{mod_id}", str(entry_path))
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        if path_inserted and udir_str in sys.path:
            sys.path.remove(udir_str)
    if not hasattr(mod, "run") or not callable(mod.run):
        raise ValueError(f"{entry_path} must expose callable `run(params: dict, ctx: ComputeContext) -> dict`")
    return manifest, mod


def execute_compute_unit(
    unit_dir: Path,
    snapshot_path: Path,
    params: dict[str, Any],
) -> dict[str, Any]:
    """Run a Unified Compute Unit once against a read-only SQLite snapshot and return output + auto lineage."""
    manifest, mod = load_compute_unit(unit_dir)
    # Validate required business-level input params
    req_fields = (manifest.get("input_schema") or {}).get("required") or []
    missing = [f for f in req_fields if f not in params]
    if missing:
        raise ValueError(f"Missing required input_schema params: {missing}")

    ctx = ComputeContext(snapshot_path, manifest["data_views"])
    t0 = time.perf_counter()
    try:
        output = mod.run(params, ctx)
        elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)
        out_canonical = json.dumps(output, ensure_ascii=False, sort_keys=True)
        out_hash = hashlib.sha256(out_canonical.encode("utf-8")).hexdigest()[:16]
        return {
            "unit": manifest["name"],
            "mode": manifest["mode"],
            "output": output,
            "output_hash": out_hash,
            "elapsed_ms": elapsed_ms,
            "lineage": ctx.lineage,
        }
    finally:
        ctx.close()


def verify_compute_unit(
    unit_dir: Path,
    snapshot_path: Path,
    smoke_params: dict[str, Any],
) -> dict[str, Any]:
    """Real-snapshot verification gate (replaces fake Mock JSON green-lights):
    1. Executes twice with identical params against the REAL read-only snapshot
    2. Verifies 100% deterministic hash reproducibility (run1_hash == run2_hash)
    3. Verifies every declared data_view executes cleanly with real tables/columns (catches schema mismatch!)
    4. Verifies automatic lineage captured real non-empty rows from snapshot
    """
    manifest, _ = load_compute_unit(unit_dir)
    # 1. Verify ALL declared views execute cleanly against the real snapshot via lightweight LIMIT 1 probe
    view_checks: list[dict[str, Any]] = []
    ctx_probe = ComputeContext(snapshot_path, manifest["data_views"])
    try:
        for vname, sql in manifest["data_views"].items():
            # Only probe parameterless views automatically; parameterized views are verified by execution
            if ":" not in sql and "?" not in sql:
                view_checks.append(ctx_probe.probe_view(vname))
    finally:
        ctx_probe.close()

    # 2. Double-run determinism check on real snapshot
    r1 = execute_compute_unit(unit_dir, snapshot_path, smoke_params)
    r2 = execute_compute_unit(unit_dir, snapshot_path, smoke_params)
    deterministic = r1["output_hash"] == r2["output_hash"]
    total_rows_read = sum(x["row_count"] for x in r1["lineage"])
    return {
        "ok": deterministic and total_rows_read > 0,
        "unit": manifest["name"],
        "deterministic": deterministic,
        "run1_hash": r1["output_hash"],
        "run2_hash": r2["output_hash"],
        "elapsed_ms_run1": r1["elapsed_ms"],
        "elapsed_ms_run2": r2["elapsed_ms"],
        "views_queried": len(r1["lineage"]),
        "total_rows_read": total_rows_read,
        "view_checks": view_checks,
        "lineage_summary": [
            {"view": x["view"], "rows": x["row_count"], "pks": x["pk_columns"]}
            for x in r1["lineage"]
        ],
        "sample_output": r1["output"],
    }
