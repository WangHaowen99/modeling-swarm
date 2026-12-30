"""Stage 0 Domain-Agnostic Corpus Structural Classifier (0 Token, 0 Domain Words, 0 Filename Regexes).

Classifies heterogeneous raw business documents strictly by information geometry along 4 signals:
  1. Cross-file TOC skeleton similarity (Jaccard over normalized H1/H2 heading token bags)
     -> surfaces structurally isomorphic multi-file dossiers (`entity_dossier_cluster`)
  2. Intra-file repeating-section density
     -> surfaces single-file entity catalogs (`inline_catalog`)
  3. Database Entity Breadth & Concentration (HHI) + Schema (table/column) reference count
     -> separates cross-entity `global_backbone` from single-entity dossiers
  4. Formula/rule density & noise ratio (TOC-only / boilerplate / low-overlap sections)

Follows the conservative rule: when structural evidence is ambiguous, defaults to `global_backbone`
(never silently compresses or drops uncertain global rules).
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_NUM_PREFIX_RE = re.compile(r"^[\d一二三四五六七八九十百]+[、.\s\d]*")
_FORMULA_RE = re.compile(r"([=×÷→⇒]|<=|>=|\*/|\bSELECT\b|\bIF\b|公式|计算|系数|比例|收敛|迭代)", re.IGNORECASE)
_TOC_DOT_RE = re.compile(r"\.{4,}\s*\d+\s*$")


def _heading_tokens(title: str) -> set[str]:
    clean = _NUM_PREFIX_RE.sub("", title.strip())
    clean = re.sub(r"[^\w\u4e00-\u9fff]+", "", clean).lower()
    if len(clean) < 2:
        return set()
    toks = {clean[i : i + 2] for i in range(len(clean) - 1)}
    toks.add(clean)
    return toks


def _extract_doc_structure(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8", errors="ignore")
    lines = text.splitlines()
    headings: list[dict[str, Any]] = []
    h12_tokens: set[str] = set()
    h_level_counts: Counter[int] = Counter()
    h_norm_counts: Counter[str] = Counter()
    toc_like_lines = 0
    formula_lines = 0
    table_lines = 0

    for lineno, line in enumerate(lines, start=1):
        s = line.strip()
        if not s:
            continue
        if _TOC_DOT_RE.search(s):
            toc_like_lines += 1
        if s.startswith("|") and s.endswith("|"):
            table_lines += 1
        if _FORMULA_RE.search(s):
            formula_lines += 1
        m = _HEADING_RE.match(s)
        if m:
            lvl = len(m.group(1))
            title = m.group(2).strip()
            headings.append({"line": lineno, "level": lvl, "title": title})
            h_level_counts[lvl] += 1
            norm = _NUM_PREFIX_RE.sub("", title).strip()
            norm = re.sub(r"[^\u4e00-\u9fffa-zA-Z]+", "", norm)[:12]
            if norm:
                h_norm_counts[norm] += 1
            if lvl <= 2:
                h12_tokens |= _heading_tokens(title)

    # Intra-file repeated sub-heading templates (e.g. "产品简介 / 适用场景 / 准入条件" repeating 50+ times)
    repeated_templates = sum(cnt for _, cnt in h_norm_counts.items() if cnt >= 5)
    max_single_level_headings = max(h_level_counts.values()) if h_level_counts else 0
    non_empty = max(1, sum(1 for ln in lines if ln.strip()))

    # Shallowest heading level titles (reveals multi-product/multi-entity structure without H3 noise)
    min_lvl = min((h["level"] for h in headings), default=0)
    top_level_titles = [h["title"] for h in headings if h["level"] == min_lvl] if min_lvl else []

    # Extract concise preview (first 500 non-empty chars)
    preview = "\n".join(ln.strip() for ln in lines if ln.strip())[:500]
    return {
        "file_name": path.name,
        "path": str(path),
        "bytes": len(text.encode("utf-8")),
        "chars": len(text),
        "lines": len(lines),
        "non_empty_lines": non_empty,
        "heading_count": len(headings),
        "top_level_heading_count": len(top_level_titles),
        "top_level_headings": top_level_titles[:20],
        "headings_sample": headings[:18],
        "h12_tokens": h12_tokens,
        "h_level_counts": dict(h_level_counts),
        "repeated_subheading_instances": repeated_templates,
        "max_single_level_headings": max_single_level_headings,
        "formula_line_ratio": round(formula_lines / non_empty, 4),
        "table_line_ratio": round(table_lines / non_empty, 4),
        "toc_dot_line_ratio": round(toc_like_lines / non_empty, 4),
        "preview": preview,
        "_text": text,
    }


def _extract_db_vocabulary(snapshot_path: Path | None) -> tuple[set[str], set[str], list[str]]:
    """Extract table names, column names, and candidate entity labels from any SQLite snapshot (0 domain words)."""
    if snapshot_path is None or not snapshot_path.is_file():
        return set(), set(), []
    table_names: set[str] = set()
    col_names: set[str] = set()
    entity_labels: set[str] = set()
    conn = sqlite3.connect(f"file:{snapshot_path.as_posix()}?mode=ro", uri=True)
    try:
        tables = [
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall()
        ]
        for t in tables:
            table_names.add(t)
            cols = [r[1] for r in conn.execute(f'PRAGMA table_info("{t}")').fetchall()]
            for c in cols:
                if len(c) >= 4:
                    col_names.add(c)
            # Sample candidate entity names from any column containing 'name' on compact entity tables (<=200 rows)
            cnt = conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
            if 2 <= cnt <= 200:
                for c in cols:
                    if "name" in c.lower():
                        for (val,) in conn.execute(f'SELECT DISTINCT "{c}" FROM "{t}" WHERE "{c}" IS NOT NULL LIMIT 100'):
                            s = str(val).strip()
                            if 2 <= len(s) <= 24 and not s.isdigit():
                                entity_labels.add(s)
    finally:
        conn.close()
    return table_names, col_names, sorted(entity_labels, key=len, reverse=True)


def analyze_corpus_stage0(
    raw_dir: Path,
    *,
    snapshot_path: Path | None = None,
    toc_jaccard_threshold: float = 0.25,
) -> dict[str, Any]:
    """Compute domain-agnostic 4-dimension structural signals and initial Stage 0 role hints for all text/md files."""
    files = sorted(
        p for p in Path(raw_dir).iterdir()
        if p.is_file() and p.suffix.lower() in {".md", ".txt"} and not p.name.startswith(".")
    )
    docs = [_extract_doc_structure(p) for p in files]
    n = len(docs)
    table_names, col_names, entity_labels = _extract_db_vocabulary(snapshot_path)

    # Signal 1: Pairwise Cross-File TOC Skeleton Jaccard Similarity + Connected Components
    sim_matrix: dict[tuple[int, int], float] = {}
    parent = list(range(n))

    def _find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def _union(a: int, b: int) -> None:
        ra, rb = _find(a), _find(b)
        if ra != rb:
            parent[rb] = ra

    max_sim = [0.0] * n
    for i in range(n):
        ti = docs[i]["h12_tokens"]
        if len(ti) < 6:
            continue
        for j in range(i + 1, n):
            tj = docs[j]["h12_tokens"]
            if len(tj) < 6:
                continue
            inter = len(ti & tj)
            union = len(ti | tj)
            sim = inter / union if union else 0.0
            sim_matrix[(i, j)] = sim
            if sim > max_sim[i]:
                max_sim[i] = sim
            if sim > max_sim[j]:
                max_sim[j] = sim
            if sim >= toc_jaccard_threshold:
                _union(i, j)

    clusters: dict[int, list[int]] = defaultdict(list)
    for i in range(n):
        clusters[_find(i)].append(i)

    # Assign stable cluster IDs only to multi-file clusters (size >= 3)
    cluster_id_map: dict[int, str | None] = {}
    cluster_size_map: dict[int, int] = {}
    cid_seq = 1
    for root, members in sorted(clusters.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        if len(members) >= 3:
            cid = f"toc_cluster_{cid_seq:02d}"
            cid_seq += 1
        else:
            cid = None
        for m in members:
            cluster_id_map[m] = cid
            cluster_size_map[m] = len(members)

    # Signals 2, 3, 4 per doc + conservative domain-agnostic role hint
    manifest_docs: list[dict[str, Any]] = []
    for i, d in enumerate(docs):
        text = d.pop("_text")
        d.pop("h12_tokens")

        # Signal 3: DB schema references & Entity Breadth + HHI concentration
        tbl_hits = sum(1 for t in table_names if t in text)
        col_hits = sum(1 for c in col_names if c in text)
        ent_counts: dict[str, int] = {}
        for ent in entity_labels:
            c = text.count(ent)
            if c > 0:
                ent_counts[ent] = c
        total_ent_mentions = sum(ent_counts.values())
        ent_breadth = len(ent_counts)
        if total_ent_mentions > 0:
            hhi = sum((c / total_ent_mentions) ** 2 for c in ent_counts.values())
            top_entities = sorted(ent_counts.items(), key=lambda kv: -kv[1])[:5]
        else:
            hhi = 0.0
            top_entities = []

        cid = cluster_id_map[i]
        csize = cluster_size_map[i]

        # Domain-agnostic geometry classification (conservative: uncertain -> global_backbone!)
        if d["toc_dot_line_ratio"] >= 0.45 or d["chars"] < 120:
            role = "noise_or_reference"
            reason = f"high_toc_or_tiny (toc_ratio={d['toc_dot_line_ratio']}, chars={d['chars']})"
        elif (
            d["repeated_subheading_instances"] >= 15
            or d["max_single_level_headings"] >= 45
            or (d.get("top_level_heading_count", 0) >= 3 and d["repeated_subheading_instances"] >= 6)
        ):
            # Multi-entity repeating catalog inside a single file must be detected BEFORE cross-file TOC clustering
            role = "inline_catalog"
            reason = (
                f"intra_file_repeating_sections (top_headings={d.get('top_level_heading_count', 0)}, "
                f"repeated_templates={d['repeated_subheading_instances']}, "
                f"max_level_headings={d['max_single_level_headings']})"
            )
        elif (
            cid is not None
            and csize >= 3
            and tbl_hits == 0
            and d.get("top_level_heading_count", 0) <= 2
            and d["bytes"] >= 16000
        ):
            # Long single-entity dossier in an isomorphic cluster (>=16KB each; short specs stay global_backbone)
            role = "entity_dossier_cluster"
            reason = (
                f"isomorphic_toc_cluster={cid} (size={csize}, max_toc_sim={max_sim[i]:.2f}, bytes={d['bytes']}), "
                f"schema_tbl_hits={tbl_hits}, ent_hhi={hhi:.2f}"
            )
        else:
            role = "global_backbone"
            reason = (
                f"unique_structure (cluster_size={csize}, schema_tbl_hits={tbl_hits}, col_hits={col_hits}, "
                f"ent_breadth={ent_breadth}, formula_ratio={d['formula_line_ratio']})"
            )

        manifest_docs.append({
            **d,
            "signals": {
                "toc_cluster_id": cid,
                "toc_cluster_size": csize,
                "max_toc_similarity": round(max_sim[i], 4),
                "schema_table_hits": tbl_hits,
                "schema_column_hits": col_hits,
                "entity_breadth": ent_breadth,
                "entity_concentration_hhi": round(hhi, 4),
                "top_entities": top_entities,
            },
            "stage0_role": role,
            "stage0_reason": reason,
        })

    role_counts = Counter(d["stage0_role"] for d in manifest_docs)
    return {
        "raw_dir": str(raw_dir),
        "snapshot_used": str(snapshot_path) if snapshot_path else None,
        "total_files": n,
        "total_bytes": sum(d["bytes"] for d in manifest_docs),
        "role_counts": dict(role_counts),
        "documents": manifest_docs,
    }
