"""Domain-Agnostic Compute Dependency Graph Analyzer (Tarjan SCC + Topological Layering).

Decomposes ANY multi-stage calculation graph G = (V, E) into ordered, write-isolated modules:
  1. Projects buffer/storage-mediated hops (`node -> buffer -> node`) onto active compute nodes.
  2. Runs deterministic Tarjan's Strongly Connected Components (SCC) (`O(|V| + |E|)`)
     so feedback cycles (size > 1) stay inside dedicated closed-loop solver modules.
  3. Condenses SCCs into a DAG and computes longest-path topological depths (`m1 -> m2 -> ...`).
  4. Appends a terminal sink/constraint verification layer (`m_k`).

Accepts either:
  - Explicit `(nodes, edges)` dicts/lists extracted in Stage 1, OR
  - Automatic generic SQLite discovery of directed flow/edge tables (`from_*_id` -> `to_*_id`).
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections import defaultdict
from pathlib import Path
from typing import Any

from jiuwenswarm.extensions.modeling_studio.backend.core.runtime import open_readonly_snapshot


def tarjan_scc(nodes: list[str], edges: list[tuple[str, str]]) -> list[list[str]]:
    """Deterministic Tarjan SCC returning sorted list of sorted strongly connected components."""
    adj: dict[str, list[str]] = defaultdict(list)
    for u, v in sorted(set(edges)):
        if u != v:
            adj[u].append(v)

    idx_counter = [0]
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    on_stack: set[str] = set()
    stack: list[str] = []
    sccs: list[list[str]] = []

    def strongconnect(v: str) -> None:
        indices[v] = lowlink[v] = idx_counter[0]
        idx_counter[0] += 1
        stack.append(v)
        on_stack.add(v)
        for w in adj.get(v, []):
            if w not in indices:
                strongconnect(w)
                lowlink[v] = min(lowlink[v], lowlink[w])
            elif w in on_stack:
                lowlink[v] = min(lowlink[v], indices[w])
        if lowlink[v] == indices[v]:
            comp: list[str] = []
            while True:
                w = stack.pop()
                on_stack.remove(w)
                comp.append(w)
                if w == v:
                    break
            sccs.append(sorted(comp))

    for n in sorted(nodes):
        if n not in indices:
            strongconnect(n)
    return sccs


def decompose_dependency_graph(
    *,
    nodes: dict[str, str],
    edges: list[tuple[str, str]],
    sink_layer_name: str = "约束核对与综合判定",
    sink_entities: list[str] | None = None,
) -> dict[str, Any]:
    """Condense any directed compute dependency graph into ordered execution stages via Tarjan SCC + DAG depth."""
    active_nodes = sorted(set(nodes.keys()))
    clean_edges = sorted({(u, v) for u, v in edges if u in nodes and v in nodes and u != v})

    sccs = tarjan_scc(active_nodes, clean_edges)
    node_to_scc = {n: i for i, comp in enumerate(sccs) for n in comp}

    dag_in: dict[int, set[int]] = defaultdict(set)
    for u, v in clean_edges:
        su, sv = node_to_scc[u], node_to_scc[v]
        if su != sv:
            dag_in[sv].add(su)

    depth_cache: dict[int, int] = {}

    def _depth(s: int) -> int:
        if s in depth_cache:
            return depth_cache[s]
        depth_cache[s] = 0 if not dag_in[s] else 1 + max(_depth(p) for p in dag_in[s])
        return depth_cache[s]

    for i in range(len(sccs)):
        _depth(i)

    buckets: dict[tuple[int, bool], list[int]] = defaultdict(list)
    for i, comp in enumerate(sccs):
        is_loop = len(comp) > 1
        buckets[(depth_cache[i], is_loop)].append(i)

    modules: list[dict[str, Any]] = []
    stage_idx = 1
    for (dep, is_loop), comp_ids in sorted(buckets.items(), key=lambda kv: (kv[0][0], kv[0][1])):
        if is_loop:
            for cid in sorted(comp_ids, key=lambda c: (-len(sccs[c]), sccs[c][0])):
                members = sccs[cid]
                mnames = [nodes[n] for n in members]
                modules.append({
                    "stage_id": f"m{stage_idx}",
                    "file": f"stages/m{stage_idx}_loop.py",
                    "kind": "closed_loop_scc",
                    "topological_depth": dep,
                    "title": f"第 {stage_idx} 步 · 回流联动（{len(members)} 项）",
                    "node_ids": members,
                    "node_names": mnames,
                    "internal_feedback_edges": [
                        {"from": u, "to": v}
                        for u, v in clean_edges
                        if u in members and v in members
                    ],
                })
                stage_idx += 1
        else:
            members = sorted(n for cid in comp_ids for n in sccs[cid])
            mnames = [nodes[n] for n in members]
            modules.append({
                "stage_id": f"m{stage_idx}",
                "file": f"stages/m{stage_idx}_stage.py",
                "kind": "open_loop_dag_layer",
                "topological_depth": dep,
                "title": f"第 {stage_idx} 步 · 顺序计算（{len(members)} 项）",
                "node_ids": members,
                "node_names": mnames,
                "internal_feedback_edges": [],
            })
            stage_idx += 1

    sink_names = list(sink_entities or [])
    modules.append({
        "stage_id": f"m{stage_idx}",
        "file": f"stages/m{stage_idx}_constraints.py",
        "kind": "constraint_sink_layer",
        "topological_depth": (max(depth_cache.values()) + 1) if depth_cache else 0,
        "title": f"第 {stage_idx} 步 · {sink_layer_name}",
        "name": sink_layer_name,
        "node_ids": sink_names,
        "node_names": sink_names,
        "internal_feedback_edges": [],
    })

    return {
        "active_node_count": len(active_nodes),
        "directed_edge_count": len(clean_edges),
        "scc_count": len(sccs),
        "closed_loop_scc_count": sum(1 for c in sccs if len(c) > 1),
        "modules": modules,
    }


def _discover_sqlite_flow_tables(conn: sqlite3.Connection) -> dict[str, Any] | None:
    """Heuristically discover directed edge table (`from_*` -> `to_*`) and node/buffer tables in any SQLite snapshot."""
    tables = [
        str(r[0])
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
    ]
    cols_by_table: dict[str, list[str]] = {}
    for tb in tables:
        cols_by_table[tb] = [str(r[1]) for r in conn.execute(f'PRAGMA table_info("{tb}")').fetchall()]

    edge_table: str | None = None
    from_col = ""
    to_col = ""
    extra_cols: list[str] = []
    for tb, cols in cols_by_table.items():
        low_map = {c.lower(): c for c in cols}
        f_cand = next(
            (c for cl, c in low_map.items() if re.match(r"^(from|src|source|upstream)_.+", cl) or cl in ("from_id", "src_id")),
            None,
        )
        t_cand = next(
            (c for cl, c in low_map.items() if re.match(r"^(to|dst|target|downstream)_.+", cl) or cl in ("to_id", "dst_id")),
            None,
        )
        if f_cand and t_cand:
            edge_table = tb
            from_col = f_cand
            to_col = t_cand
            extra_cols = [c for c in cols if c not in (f_cand, t_cand)]
            break

    if not edge_table:
        return None

    # Find node & optional buffer tables whose ID column overlaps with edge endpoints
    ep_rows = conn.execute(f'SELECT "{from_col}", "{to_col}" FROM "{edge_table}"').fetchall()
    endpoints = {str(r[0]) for r in ep_rows if r[0]} | {str(r[1]) for r in ep_rows if r[1]}
    if not endpoints:
        return None

    node_tables: list[tuple[str, str, str, int, bool]] = []
    for tb, cols in cols_by_table.items():
        if tb == edge_table:
            continue
        id_col = next((c for c in cols if c.lower().endswith("_id") or c.lower() == "id"), None)
        name_col = next((c for c in cols if "name" in c.lower() or "名称" in c or "title" in c.lower()), id_col)
        if not id_col:
            continue
        vals = {str(r[0]) for r in conn.execute(f'SELECT "{id_col}" FROM "{tb}"').fetchall() if r[0]}
        overlap = len(vals & endpoints)
        if overlap >= 2:
            is_buf = any(tok in tb.lower() for tok in ("tank", "buffer", "storage", "pool", "inv", "罐", "库"))
            node_tables.append((tb, id_col, name_col or id_col, overlap, is_buf))

    return {
        "edge_table": edge_table,
        "from_col": from_col,
        "to_col": to_col,
        "extra_cols": extra_cols,
        "node_tables": node_tables,
    }


def extract_graph_from_sqlite(
    snapshot_path: Path,
    *,
    primary_edges_only: bool = True,
    target_node_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Generic SQLite dependency graph extractor supporting buffer-bridged hops (`node -> buffer -> node`)."""
    conn = open_readonly_snapshot(snapshot_path)
    try:
        discovered = _discover_sqlite_flow_tables(conn)
        if discovered is None:
            return {"ok": False, "error": "数据快照中未发现显式上下游流向连线表（from_* -> to_*）。"}

        units: dict[str, str] = {}
        buffers: dict[str, str] = {}
        # Prioritize tables with an explicit human name column and higher endpoint overlap
        sorted_node_tables = sorted(
            discovered["node_tables"],
            key=lambda t: (t[2] != t[1], t[3]),
            reverse=True,
        )
        for tb, id_col, name_col, _, is_buf in sorted_node_tables:
            rows = conn.execute(f'SELECT "{id_col}", "{name_col}" FROM "{tb}"').fetchall()
            target_dict = buffers if is_buf else units
            for r in rows:
                if r[0]:
                    nid = str(r[0])
                    nname = str(r[1] or nid)
                    if nid not in target_dict or (target_dict[nid] == nid and nname != nid):
                        target_dict[nid] = nname

        edge_tb = discovered["edge_table"]
        f_col = discovered["from_col"]
        t_col = discovered["to_col"]
        extras = discovered["extra_cols"]
        sel_cols = ", ".join(f'"{c}"' for c in [f_col, t_col, *extras])
        rows = conn.execute(f'SELECT {sel_cols} FROM "{edge_tb}"').fetchall()
    finally:
        conn.close()

    # If no separate node table was discovered, treat every endpoint directly as an active node
    if not units:
        for r in rows:
            if r[0]:
                units[str(r[0])] = str(r[0])
            if r[1]:
                units[str(r[1])] = str(r[1])

    def _is_aux_stream(row: Any) -> bool:
        if not primary_edges_only or len(row) <= 2:
            return False
        s = " ".join(str(row[i] or "") for i in range(2, len(row))).lower()
        return "_aux_" in s or s.endswith("_h2") or "_h2 " in s or "_zzhq" in s or "_gq" in s

    buf_in: dict[str, set[str]] = defaultdict(set)
    buf_out: dict[str, set[str]] = defaultdict(set)
    direct_edges: set[tuple[str, str]] = set()

    for r in rows:
        u = str(r[0] or "")
        v = str(r[1] or "")
        if not u or not v or _is_aux_stream(r):
            continue
        if u in units and v in buffers:
            buf_in[v].add(u)
        elif u in buffers and v in units:
            buf_out[u].add(v)
        elif u in units and v in units and u != v:
            direct_edges.add((u, v))

    bridged_edges: set[tuple[str, str]] = set()
    for b, ins in buf_in.items():
        for u in ins:
            for v in buf_out.get(b, set()):
                if u != v:
                    bridged_edges.add((u, v))

    all_edges = direct_edges | bridged_edges
    if target_node_ids is not None:
        sub_nodes = {k: units[k] for k in target_node_ids if k in units}
        sub_edges = [(u, v) for u, v in all_edges if u in sub_nodes and v in sub_nodes]
    else:
        used = {u for u, _ in all_edges} | {v for _, v in all_edges}
        sub_nodes = {k: units[k] for k in used if k in units}
        sub_edges = list(all_edges)

    plan = decompose_dependency_graph(
        nodes=sub_nodes,
        edges=sub_edges,
        sink_layer_name="缓冲库存与约束判定" if buffers else "约束核对与综合判定",
        sink_entities=sorted(buffers.values()) if buffers else [],
    )
    plan["ok"] = True
    plan["source"] = f"sqlite:{discovered['edge_table']}"
    plan["direct_edge_count"] = len(direct_edges)
    plan["buffer_bridged_edge_count"] = len(bridged_edges)
    plan["buffer_count"] = len(buffers)
    return plan


def plan_and_save_compute_modules(
    workspace: Path,
    *,
    nodes: dict[str, str] | None = None,
    edges: list[tuple[str, str]] | None = None,
    sink_entities: list[str] | None = None,
    primary_edges_only: bool = True,
    target_node_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Build and persist `.modeling-state/compute_module_plan.json` from explicit graph or SQLite discovery."""
    ws = Path(workspace).resolve()
    if nodes and edges is not None:
        plan = decompose_dependency_graph(
            nodes=nodes,
            edges=edges,
            sink_entities=sink_entities,
        )
        plan["ok"] = True
        plan["source"] = "explicit_stage1_graph"
    else:
        snap = ws / "resource" / "snapshot.sqlite"
        if not snap.is_file():
            return {"ok": False, "error": "工作区缺少 snapshot.sqlite，且未提供显式 (nodes, edges) 计算依赖图。"}
        plan = extract_graph_from_sqlite(
            snap,
            primary_edges_only=primary_edges_only,
            target_node_ids=target_node_ids,
        )
        if not plan.get("ok"):
            return plan

    out_path = ws / ".modeling-state" / "compute_module_plan.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return plan
