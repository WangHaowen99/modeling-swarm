"""Stage 0 Unified Structured Schema Profiler & Read-Only SQLite Snapshot Builder (0 LLM).

Supports arbitrary uploaded structured sources (.xlsx, .xlsm, .csv, .tsv, .sqlite, .db).
Materializes all tables into ``resource/snapshot.sqlite`` for safe read-only SQL querying
and performs 3-signal cross-table implicit join discovery -> ``resource/schema_profile.json``.
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import json
import re
import sqlite3
from collections import defaultdict
from pathlib import Path
from typing import Any

_CREDIT_CODE_RE = re.compile(r"^[0-9A-Za-z]{18}$")
_CN_COMPANY_RE = re.compile(r"(有限公司|有限责任公司|股份有限公司|集团|银行|工厂|研究院|中心|学院|医院|局|委|所|公司)$")
_DATE_RE = re.compile(r"^\d{4}[-/]\d{1,2}[-/]\d{1,2}(?:[ T]\d{2}:\d{2}:\d{2})?$")
_COMPACT_DATE_RE = re.compile(r"^(?:19|20)\d{6}$")
_INT_RE = re.compile(r"^-?\d+$")
_FLOAT_RE = re.compile(r"^-?\d+\.\d+$")
_CODE_PATTERN_RE = re.compile(r"^([a-zA-Z]+)_([a-zA-Z0-9]+)_(\d+)$")
_TOKEN_SPLIT_RE = re.compile(r"[^a-zA-Z0-9]+")


def _norm_val(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    if isinstance(v, dt.datetime):
        return v.date().isoformat() if v.time() == dt.time(0) else v.isoformat(sep=" ", timespec="seconds")
    if isinstance(v, (dt.date, dt.time)):
        return v.isoformat()
    return str(v).strip()


def _to_sql_val(v: Any) -> Any:
    if v is None:
        return None
    if isinstance(v, bool):
        return 1 if v else 0
    if isinstance(v, (int, float)):
        return v
    if isinstance(v, dt.datetime):
        return v.date().isoformat() if v.time() == dt.time(0) else v.isoformat(sep=" ", timespec="seconds")
    if isinstance(v, (dt.date, dt.time)):
        return v.isoformat()
    s = str(v).strip()
    return s if s != "" else None


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _detect_value_pattern(col_name: str, values: list[str]) -> str:
    if not values:
        return "empty"
    sample = values[:500]
    n = len(sample)
    if (
        sum(
            1
            for v in sample
            if _CREDIT_CODE_RE.match(v) and any(c.isdigit() for c in v) and any(c.isalpha() for c in v)
        )
        / n
        >= 0.7
    ):
        return "unified_code_18"
    if sum(1 for v in sample if _CN_COMPANY_RE.search(v) and len(v) >= 4) / n >= 0.55:
        return "org_name"
    if sum(1 for v in sample if _DATE_RE.match(v)) / n >= 0.8:
        return "iso_date"
    if sum(1 for v in sample if _COMPACT_DATE_RE.match(v)) / n >= 0.8 and any(
        k in col_name.lower() for k in ("dt", "date", "rq", "time", "day")
    ):
        return "compact_date_yyyymmdd"
    slug_hits = [m for v in sample if (m := _CODE_PATTERN_RE.match(v))]
    if len(slug_hits) / n >= 0.5:
        mids = {m.group(2).lower() for m in slug_hits}
        return f"entity_slug:{sorted(mids)[0]}" if len(mids) <= 3 else "entity_slug:generic"
    if sum(1 for v in sample if re.match(r"^[a-zA-Z][a-zA-Z0-9_-]{1,31}$", v) and "_" in v) / n >= 0.65:
        return "snake_identifier"
    return "free_text"


def _infer_onto_type(col_name: str, values: list[str], distinct_count: int) -> str:
    low = col_name.lower()
    if not values:
        return "字符串"
    sample = values[:1000]
    n = len(sample)
    has_leading_zero = any(len(v) > 1 and v.startswith("0") and v.isdigit() for v in sample)
    is_id_name = any(
        low.endswith(suf) or suf in low.split("_")
        for suf in ("id", "cd", "code", "no", "num", "key", "phone", "tel", "mobile")
    )
    if sum(1 for v in sample if _DATE_RE.match(v)) / n >= 0.85:
        return "日期"
    if sum(1 for v in sample if _COMPACT_DATE_RE.match(v)) / n >= 0.85 and any(k in low for k in ("dt", "date")):
        return "日期"
    if all(v.lower() in ("true", "false", "t", "f", "y", "n") for v in sample):
        return "布尔"
    if all(_INT_RE.match(v) for v in sample):
        max_len = max(len(v.lstrip("-")) for v in sample)
        if has_leading_zero or max_len > 15 or is_id_name:
            return "字符串"
        return "整数"
    if all(_INT_RE.match(v) or _FLOAT_RE.match(v) for v in sample):
        if has_leading_zero or is_id_name:
            return "字符串"
        return "小数"
    if distinct_count <= 12 and n >= 10 and max(len(v) for v in sample) <= 24 and not is_id_name:
        return "枚举"
    return "字符串"


def _name_tokens(col_name: str) -> set[str]:
    toks = {t.lower() for t in _TOKEN_SPLIT_RE.split(col_name) if t}
    norm_map = {
        "uified": "unified",
        "crdt": "credit",
        "soci": "social",
        "cd": "code",
        "corp": "company",
        "cust": "customer",
        "org": "company",
        "nm": "name",
        "dev": "device",
    }
    return {norm_map.get(t, t) for t in toks}


def _dedupe_headers(headers: list[str]) -> list[str]:
    seen: dict[str, int] = {}
    uniq: list[str] = []
    for h in headers:
        if h in seen:
            seen[h] += 1
            uniq.append(f"{h}_{seen[h]}")
        else:
            seen[h] = 0
            uniq.append(h)
    return uniq


def _is_numeric_like(val: Any) -> bool:
    if isinstance(val, (int, float)):
        return True
    if isinstance(val, str):
        s = val.strip()
        return bool(s and (_INT_RE.match(s) or _FLOAT_RE.match(s)))
    return False


def _strip_bilingual_row(
    headers: list[str], rows: list[tuple[Any, ...]]
) -> tuple[list[tuple[Any, ...]], dict[str, str]]:
    if len(rows) < 2:
        return rows, {}
    r0, r1 = rows[0], rows[1]
    r0_non_empty = [x for x in r0 if x is not None and str(x).strip() != ""]
    if not r0_non_empty:
        return rows, {}
    if any(_is_numeric_like(x) for x in r0_non_empty):
        return rows, {}
    if any(isinstance(x, str) and "_" in x and x.isascii() for x in r0_non_empty):
        return rows, {}
    cn_cells = sum(
        1 for x in r0_non_empty if isinstance(x, str) and any("\u4e00" <= ch <= "\u9fff" for ch in x)
    )
    if cn_cells / len(r0_non_empty) < 0.8:
        return rows, {}
    r1_has_data_signal = any(_is_numeric_like(x) for x in r1) or any(
        isinstance(x, str) and x.isascii() and any(ch.isdigit() for ch in x) for x in r1
    )
    if r1_has_data_signal:
        comments = {h: str(v) for h, v in zip(headers, r0, strict=True) if v is not None}
        return rows[1:], comments
    return rows, {}


def _extract_tables_from_file(path: Path) -> list[tuple[str, list[str], list[tuple[Any, ...]]]]:
    suffix = path.suffix.lower()
    extracted: list[tuple[str, list[str], list[tuple[Any, ...]]]] = []
    if suffix in {".xlsx", ".xlsm"}:
        import openpyxl  # type: ignore[import-untyped]

        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
        try:
            for sheet_name in wb.sheetnames:
                ws = wb[sheet_name]
                rows_iter = ws.iter_rows(values_only=True)
                header_row = next(rows_iter, None)
                if not header_row:
                    continue
                raw_headers = [_norm_val(c) for c in header_row]
                valid_idx = [i for i, h in enumerate(raw_headers) if h]
                if not valid_idx:
                    continue
                headers = _dedupe_headers([raw_headers[i] for i in valid_idx])
                rows: list[tuple[Any, ...]] = []
                for raw_r in rows_iter:
                    vals = tuple(_to_sql_val(raw_r[i]) if i < len(raw_r) else None for i in valid_idx)
                    if any(x is not None for x in vals):
                        rows.append(vals)
                extracted.append((sheet_name, headers, rows))
        finally:
            wb.close()
    elif suffix in {".csv", ".tsv"}:
        delim = "\t" if suffix == ".tsv" else ","
        raw_text = path.read_text(encoding="utf-8-sig", errors="replace")
        reader = csv.reader(io.StringIO(raw_text), delimiter=delim)
        header_row = next(reader, None)
        if header_row:
            raw_headers = [c.strip() for c in header_row]
            valid_idx = [i for i, h in enumerate(raw_headers) if h]
            if valid_idx:
                headers = _dedupe_headers([raw_headers[i] for i in valid_idx])
                rows = []
                for raw_r in reader:
                    vals = tuple(
                        _to_sql_val(raw_r[i]) if i < len(raw_r) else None for i in valid_idx
                    )
                    if any(x is not None for x in vals):
                        rows.append(vals)
                extracted.append((path.stem, headers, rows))
    elif suffix in {".sqlite", ".db", ".sqlite3"}:
        uri = path.resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        try:
            tables = [
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
            ]
            for tbl in tables:
                cols = [r[1] for r in conn.execute(f'PRAGMA table_info("{tbl}")').fetchall()]
                if not cols:
                    continue
                rows = [tuple(r) for r in conn.execute(f'SELECT * FROM "{tbl}"').fetchall()]
                extracted.append((tbl, _dedupe_headers(cols), rows))
        finally:
            conn.close()
    return extracted


def profile_and_snapshot_sources(
    structured_files: list[Path],
    workspace: Path,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Materialize read-only SQLite snapshot and build full schema profile + implicit join graph."""
    ws = Path(workspace).resolve()
    db_path = ws / "resource" / "snapshot.sqlite"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()

    tables: dict[str, dict[str, Any]] = {}
    table_stats: dict[str, dict[str, Any]] = {}
    col_value_sets: dict[tuple[str, str], set[str]] = {}
    col_meta: dict[tuple[str, str], dict[str, Any]] = {}

    used_table_names: set[str] = set()
    conn = sqlite3.connect(str(db_path)) if structured_files else None

    try:
        cur = conn.cursor() if conn is not None else None
        for src_path in structured_files:
            p = Path(src_path).expanduser().resolve()
            if not p.is_file():
                continue
            for raw_tname, headers, raw_rows in _extract_tables_from_file(p):
                tname = raw_tname
                suffix_n = 2
                while tname in used_table_names:
                    tname = f"{raw_tname}_{suffix_n}"
                    suffix_n += 1
                used_table_names.add(tname)

                rows, col_comments = _strip_bilingual_row(headers, raw_rows)
                row_count = len(rows)

                # Write into SQLite snapshot
                if cur is not None:
                    col_defs = []
                    for col_i, h in enumerate(headers):
                        low = h.lower()
                        is_id = any(k in low for k in ("id", "code", "cd", "crdt", "phone", "tel"))
                        col_vals = [r[col_i] for r in rows if r[col_i] is not None]
                        if is_id or not col_vals:
                            sql_type = "TEXT"
                        elif all(isinstance(v, int) for v in col_vals):
                            sql_type = "INTEGER"
                        elif all(isinstance(v, (int, float)) for v in col_vals):
                            sql_type = "REAL"
                        else:
                            sql_type = "TEXT"
                        col_defs.append(f"{_quote_ident(h)} {sql_type}")
                    cur.execute(f"CREATE TABLE {_quote_ident(tname)} ({', '.join(col_defs)})")
                    if rows:
                        placeholders = ", ".join(["?"] * len(headers))
                        text_mask = [d.endswith(" TEXT") for d in col_defs]
                        clean_rows = [
                            tuple(
                                (str(int(v)) if isinstance(v, float) and v.is_integer() else str(v))
                                if (is_txt and v is not None)
                                else v
                                for v, is_txt in zip(r, text_mask, strict=True)
                            )
                            for r in rows
                        ]
                        cur.executemany(
                            f"INSERT INTO {_quote_ident(tname)} VALUES ({placeholders})",
                            clean_rows,
                        )

                # Profile columns
                cols_info: list[dict[str, Any]] = []
                for col_i, h in enumerate(headers):
                    vals = [_norm_val(r[col_i]) for r in rows if r[col_i] is not None and _norm_val(r[col_i]) != ""]
                    distinct = set(vals)
                    non_null = len(vals)
                    uniq_ratio = round(len(distinct) / non_null, 4) if non_null else 0.0
                    pattern = _detect_value_pattern(h, vals)
                    onto_type = _infer_onto_type(h, vals, len(distinct))
                    info = {
                        "name": h,
                        "comment": col_comments.get(h, ""),
                        "onto_type": onto_type,
                        "non_null_count": non_null,
                        "distinct_count": len(distinct),
                        "uniqueness_ratio": uniq_ratio,
                        "is_candidate_pk": bool(
                            non_null > 0 and len(distinct) == row_count and onto_type in ("字符串", "整数")
                        ),
                        "value_pattern": pattern,
                        "samples": sorted(distinct)[:5],
                    }
                    cols_info.append(info)
                    if onto_type in ("字符串", "枚举") and 1 <= len(distinct) <= 50000:
                        col_value_sets[(tname, h)] = distinct
                    col_meta[(tname, h)] = info

                tables[tname] = {
                    "table_name": tname,
                    "source_file": p.name,
                    "row_count": row_count,
                    "column_count": len(cols_info),
                    "columns": cols_info,
                }
                table_stats[tname] = {
                    "rows": row_count,
                    "columns": len(headers),
                    "source_file": p.name,
                    "column_comments": col_comments,
                }
        if conn is not None:
            conn.commit()
    finally:
        if conn is not None:
            conn.close()

    # Signal 1: Exact value containment / overlap joins across distinct tables
    value_joins: list[dict[str, Any]] = []
    keys = sorted(col_value_sets.keys())
    for i in range(len(keys)):
        t1, c1 = keys[i]
        v1 = col_value_sets[(t1, c1)]
        if len(v1) < 2 or col_meta[(t1, c1)]["value_pattern"] in ("iso_date", "compact_date_yyyymmdd"):
            continue
        if max(len(x) for x in v1) <= 2 and len(v1) <= 5:
            continue
        for j in range(i + 1, len(keys)):
            t2, c2 = keys[j]
            if t1 == t2:
                continue
            v2 = col_value_sets[(t2, c2)]
            if len(v2) < 2 or col_meta[(t2, c2)]["value_pattern"] in ("iso_date", "compact_date_yyyymmdd"):
                continue
            if max(len(x) for x in v2) <= 2 and len(v2) <= 5:
                continue
            inter = v1 & v2
            if not inter:
                continue
            min_sz = min(len(v1), len(v2))
            containment = len(inter) / min_sz
            jaccard = len(inter) / len(v1 | v2)
            tok1, tok2 = _name_tokens(c1), _name_tokens(c2)
            p1, p2 = col_meta[(t1, c1)]["value_pattern"], col_meta[(t2, c2)]["value_pattern"]
            same_id_hint = bool((tok1 & tok2) - {"name", "type"}) or c1 == c2 or (p1 == p2 != "free_text")
            if containment >= 0.45 and (len(inter) >= 2 or (same_id_hint and len(inter) >= 1)):
                value_joins.append(
                    {
                        "left": f"{t1}.{c1}",
                        "right": f"{t2}.{c2}",
                        "overlap_count": len(inter),
                        "left_distinct": len(v1),
                        "right_distinct": len(v2),
                        "containment": round(containment, 4),
                        "jaccard": round(jaccard, 4),
                        "same_column_name": c1 == c2,
                        "sample_overlap": sorted(inter)[:5],
                        "left_only_samples": sorted(v1 - v2)[:8],
                        "right_only_samples": sorted(v2 - v1)[:8],
                        "mismatch_warning": bool(
                            0.35 <= containment < 1.0 and jaccard < 0.95 and (len(v1 - v2) > 0 or len(v2 - v1) > 0)
                        ),
                    }
                )
    value_joins.sort(key=lambda x: (-x["containment"], -x["overlap_count"], x["left"], x["right"]))

    # Signal 2: Semantic key clusters
    pattern_groups: dict[str, list[str]] = defaultdict(list)
    for (t, c), meta in sorted(col_meta.items()):
        pat = meta["value_pattern"]
        if pat in ("unified_code_18", "org_name") or pat.startswith("entity_slug:"):
            pattern_groups[pat].append(f"{t}.{c}")
    semantic_key_clusters: list[dict[str, Any]] = []
    for pat, members in sorted(pattern_groups.items()):
        tables_spanned = sorted({m.split(".", 1)[0] for m in members})
        if len(tables_spanned) >= 2:
            semantic_key_clusters.append(
                {
                    "cluster_pattern": pat,
                    "tables_spanned": len(tables_spanned),
                    "columns": sorted(set(members)),
                }
            )

    # Signal 3: Namespace mismatch warnings
    orphan_summaries: list[dict[str, Any]] = []
    for j in value_joins:
        if not j["mismatch_warning"]:
            continue
        t1, c1 = j["left"].split(".", 1)
        t2, c2 = j["right"].split(".", 1)
        only1 = sorted(col_value_sets.get((t1, c1), set()) - col_value_sets.get((t2, c2), set()))
        only2 = sorted(col_value_sets.get((t2, c2), set()) - col_value_sets.get((t1, c1), set()))
        if only1 and only2:
            orphan_summaries.append(
                {
                    "left": j["left"],
                    "right": j["right"],
                    "overlap_count": j["overlap_count"],
                    "left_only_count": len(only1),
                    "right_only_count": len(only2),
                    "left_only_values": only1[:10],
                    "right_only_values": only2[:10],
                }
            )

    profile = {
        "sources": [str(Path(s).resolve()) for s in structured_files],
        "table_count": len(tables),
        "total_columns": sum(t["column_count"] for t in tables.values()),
        "tables": tables,
        "discovered_value_joins": value_joins,
        "semantic_key_clusters": semantic_key_clusters,
        "suspected_id_namespace_mismatches": orphan_summaries,
    }
    profile_path = ws / "resource" / "schema_profile.json"
    profile_path.write_text(json.dumps(profile, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    snapshot_meta: dict[str, Any] | None = None
    if structured_files and db_path.is_file():
        snapshot_meta = {
            "snapshot_path": str(db_path),
            "tables": table_stats,
        }
        (ws / "resource" / "snapshot_meta.json").write_text(
            json.dumps(snapshot_meta, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    return profile, snapshot_meta
