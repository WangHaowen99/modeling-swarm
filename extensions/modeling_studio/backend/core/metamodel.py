"""Stage 2/3 Deterministic Metamodel Engine:
- Global Symbol Table Freeze (eliminates concurrent wiki-link naming drift)
- Generic Core Artifact & Workspace Check (headings, placeholders, wikilinks, real schema cols, line anchors, JSONL)
- Content-Hash Dependency DAG
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from pathlib import Path
from typing import Any

_WIKILINK_RE = re.compile(r"\[\[([^\]|#]+)")
_ANCHOR_RE = re.compile(r"(resource/text/[^\s\)`>\"']+#L(\d+)(?:-L?(\d+))?)")
_PLACEHOLDER_RE = re.compile(r"\{待填写[^}]*\}")

REQUIRED_HEADINGS: dict[str, list[str]] = {
    "object": ["# 对象描述", "# 数据来源", "# 对象属性清单"],
    "operation": ["# 业务描述", "# 与object的关联", "# 输入", "# 输出", "# 逻辑描述"],
    "rule": ["# 规则描述", "# 规则类型", "# 适用对象", "# 约束表达", "# 原始资料来源"],
    "metric": ["# 指标描述", "# 计算公式", "# 数据来源"],
}


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


_BAD_FILENAME_RE = re.compile(r'[\\/:*?"<>|\r\n\t]+')
_ARROW_CHARS = str.maketrans({"↔": "-", "→": "-", "：": "-", "＝": "-"})


def sanitize_artifact_name(raw: str, *, max_len: int = 48) -> str:
    """Normalize an LLM-proposed artifact name into a safe cross-platform file stem.

    Replaces characters that are invalid on Windows (\\ / : * ? " < > | and newlines)
    - a colon would silently turn the .md file into an NTFS alternate data stream and a
    slash would create nested directories - collapses whitespace, and caps the length.
    """
    s = str(raw or "").replace("\n", " ").translate(_ARROW_CHARS)
    s = _BAD_FILENAME_RE.sub("-", s)
    s = re.sub(r"\s+", " ", s).strip(" .-")
    s = re.sub(r"-{2,}", "-", s)
    if len(s) > max_len:
        s = s[:max_len].rstrip(" .-")
    return s


def resolve_table_data_source(item: dict[str, Any], tables: dict[str, Any]) -> str:
    """Return the real table name for a physical-table object spec, or '' if none matches."""
    if not tables:
        return ""
    low = {str(t).lower(): str(t) for t in tables}
    candidates: list[str] = []
    for k in ("data_source", "source_table", "table"):
        val = str(item.get(k) or "").strip()
        if val:
            candidates.append(val)
    raw_tables = item.get("tables") or item.get("source_tables")
    if isinstance(raw_tables, list):
        for t in raw_tables:
            val = str(t or "").strip()
            if val:
                candidates.append(val)
    for cand in candidates:
        if cand in tables:
            return cand
        if cand.lower() in low:
            return low[cand.lower()]
    name = str(item.get("name") or "").strip()
    if name in tables:
        return name
    if name.lower() in low:
        return low[name.lower()]
    norm = lambda v: re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", str(v).lower())
    key = norm(name)
    if key:
        for t in tables:
            if norm(t) == key:
                return str(t)
    return ""


def freeze_symbol_table(
    workspace: Path,
    blueprint: dict[str, Any],
    schema_profile: dict[str, Any],
) -> dict[str, Any]:
    """Deterministically freeze canonical artifact names & paths before parallel writers start."""
    ws = Path(workspace).resolve()
    symbols: dict[str, dict[str, Any]] = {}
    by_kind: dict[str, list[str]] = {"object": [], "operation": [], "rule": [], "metric": []}

    tables = schema_profile.get("tables") or {}
    for kind in ("object", "operation", "rule", "metric"):
        key = f"{kind}s"
        for item in blueprint.get(key) or []:
            if isinstance(item, str):
                item = {"name": item}
            if not isinstance(item, dict):
                continue
            name = sanitize_artifact_name(str(item.get("name") or ""))
            if not name or name in symbols:
                continue
            data_source = str(item.get("data_source") or "")
            if kind == "object":
                resolved = resolve_table_data_source({"name": name, "data_source": data_source}, tables)
                if resolved:
                    data_source = resolved
            rel = f"ontology/{kind}/{name}.md"
            symbols[name] = {
                "name": name,
                "kind": kind,
                "path": rel,
                "aliases": item.get("aliases") or [],
                "data_source": data_source,
                "group": str(item.get("group") or ""),
            }
            by_kind[kind].append(name)

    frozen = {
        "version": 1,
        "symbols": symbols,
        "by_kind": by_kind,
        "allowed_tables": sorted(schema_profile.get("tables", {}).keys()),
        "table_columns": {
            t: [c["name"] for c in meta.get("columns", [])]
            for t, meta in schema_profile.get("tables", {}).items()
        },
    }
    state_dir = ws / ".modeling-state"
    state_dir.mkdir(parents=True, exist_ok=True)
    out = state_dir / "symbol_table.json"
    out.write_text(json.dumps(frozen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return frozen


def check_single_artifact(
    workspace: Path,
    kind: str,
    file_path: Path,
    *,
    allowed_symbols: set[str],
    table_columns: dict[str, list[str]],
    doc_line_counts: dict[str, int],
) -> list[dict[str, Any]]:
    """Fast deterministic validation of one ontology Markdown file."""
    ws = Path(workspace).resolve()
    issues: list[dict[str, Any]] = []
    rel = file_path.relative_to(ws).as_posix()
    text = file_path.read_text(encoding="utf-8", errors="ignore")

    if _PLACEHOLDER_RE.search(text):
        issues.append(
            {"severity": "error", "code": "placeholder", "file": rel, "message": "残留 {待填写} 占位符"}
        )

    for heading in REQUIRED_HEADINGS.get(kind, []):
        if heading not in text:
            issues.append(
                {
                    "severity": "error",
                    "code": "missing_heading",
                    "file": rel,
                    "message": f"缺少一级标题 {heading}",
                }
            )

    if allowed_symbols:
        for target in _WIKILINK_RE.findall(text):
            t = target.strip()
            if t and t not in allowed_symbols:
                issues.append(
                    {
                        "severity": "error",
                        "code": "dangling_wikilink",
                        "file": rel,
                        "message": f"悬空维基链接 [[{t}]]（不在冻结符号表中）",
                    }
                )

    if kind == "object":
        m = re.search(r"#\s*数据来源\s*\n+([^\n]+)", text)
        if m:
            ds_line = m.group(1).strip().strip("`")
            if ds_line.startswith("package_instances:"):
                inst_rel = ds_line.split(":", 1)[1].strip().strip("`")
                if not (ws / inst_rel).is_file():
                    issues.append(
                        {
                            "severity": "error",
                            "code": "missing_instances_file",
                            "file": rel,
                            "message": f"声明的实例文件 `{inst_rel}` 不存在",
                        }
                    )
            elif (
                table_columns
                and ds_line
                and ds_line not in ("无", "待定", "文档抽取", "纯概念对象")
                and not ds_line.startswith(">")
                and not ds_line.startswith("resource/text/")
            ):
                if ds_line not in table_columns:
                    issues.append(
                        {
                            "severity": "warning",
                            "code": "unknown_table",
                            "file": rel,
                            "message": f"数据来源 `{ds_line}` 不在已剖析的数据表清单中",
                        }
                    )
                else:
                    real_cols = set(table_columns[ds_line])
                    for row_m in re.finditer(
                        r"^\|\s*([^|]+)\|\s*([^|]+)\|\s*([^|]+)\|\s*([^|]+)\|\s*([^|]+)\|\s*([^|]+)\|\s*([^|]+)\|",
                        text,
                        re.M,
                    ):
                        en_name = row_m.group(2).strip().strip("`")
                        attr_rule = row_m.group(7).strip()
                        if en_name in ("英文名称", "") or set(en_name) <= {"-", ":"}:
                            continue
                        if "派生" in attr_rule or "非库字段" in attr_rule:
                            continue
                        if en_name not in real_cols:
                            issues.append(
                                {
                                    "severity": "error",
                                    "code": "unknown_column",
                                    "file": rel,
                                    "message": f"属性英文名 `{en_name}` 不在表 `{ds_line}` 的真实列中",
                                }
                            )

        rel_sec = re.search(r"^#\s*关联对象\s*\n([\s\S]*?)(?=^#\s|\Z)", text, re.M)
        if rel_sec:
            for ln in rel_sec.group(1).splitlines():
                s = ln.strip().lstrip("-* ")
                if not s or s == "无" or s.startswith(">"):
                    continue
                if s.startswith("#") or s.count("→") < 2:
                    issues.append(
                        {
                            "severity": "error",
                            "code": "invalid_relation_syntax",
                            "file": rel,
                            "message": f"# 关联对象 格式须为 `源对象 → 关系名 → 目标对象`，收到：`{s[:60]}`",
                        }
                    )

    anchors = _ANCHOR_RE.findall(text)
    if kind == "rule" and doc_line_counts and not anchors:
        issues.append(
            {
                "severity": "error",
                "code": "missing_line_anchor",
                "file": rel,
                "message": "规则缺少 `resource/text/...#L行号` 精确溯源锚点",
            }
        )
    for full_ref, l1_s, l2_s in anchors:
        doc_rel = full_ref.split("#", 1)[0]
        l1 = int(l1_s)
        l2 = int(l2_s) if l2_s else l1
        max_ln = doc_line_counts.get(doc_rel)
        if max_ln is None:
            issues.append(
                {
                    "severity": "error",
                    "code": "invalid_anchor_file",
                    "file": rel,
                    "message": f"锚点指向不存在的文件 `{doc_rel}`",
                }
            )
        elif l1 < 1 or l2 > max_ln or l2 < l1:
            issues.append(
                {
                    "severity": "error",
                    "code": "invalid_anchor_range",
                    "file": rel,
                    "message": f"锚点行号越界 `{full_ref}`（文件共 {max_ln} 行）",
                }
            )

    return issues


def check_workspace(workspace: Path) -> dict[str, Any]:
    """Run full deterministic metamodel & instance check over workspace."""
    ws = Path(workspace).resolve()
    schema_path = ws / "resource" / "schema_profile.json"
    manifest_path = ws / "resource" / "corpus_manifest.json"
    schema_profile = json.loads(schema_path.read_text(encoding="utf-8")) if schema_path.is_file() else {}
    manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.is_file() else {}

    table_columns = {
        t: [c["name"] for c in meta.get("columns", [])]
        for t, meta in schema_profile.get("tables", {}).items()
    }
    doc_line_counts = {d["file"]: d["line_count"] for d in manifest.get("documents", [])}
    text_root = ws / "resource" / "text"
    if text_root.is_dir():
        for p in text_root.rglob("*.md"):
            rel = p.relative_to(ws).as_posix()
            if rel not in doc_line_counts:
                doc_line_counts[rel] = len(p.read_text(encoding="utf-8", errors="ignore").splitlines())

    allowed_symbols: set[str] = set()
    sym_path = ws / ".modeling-state" / "symbol_table.json"
    if sym_path.is_file():
        allowed_symbols.update(json.loads(sym_path.read_text(encoding="utf-8")).get("symbols", {}).keys())
    for kind in ("object", "operation", "rule", "metric"):
        d = ws / "ontology" / kind
        if d.is_dir():
            allowed_symbols.update(p.stem for p in d.glob("*.md"))

    all_issues: list[dict[str, Any]] = []
    files_checked = 0
    for kind in ("object", "operation", "rule", "metric"):
        d = ws / "ontology" / kind
        if not d.is_dir():
            continue
        for p in sorted(d.glob("*.md")):
            files_checked += 1
            all_issues.extend(
                check_single_artifact(
                    ws,
                    kind,
                    p,
                    allowed_symbols=allowed_symbols,
                    table_columns=table_columns,
                    doc_line_counts=doc_line_counts,
                )
            )

    # Check JSONL instance files
    inst_root = ws / "instances"
    if inst_root.is_dir():
        for jf in sorted(inst_root.rglob("*.jsonl")):
            files_checked += 1
            rel = jf.relative_to(ws).as_posix()
            for lineno, line in enumerate(jf.read_text(encoding="utf-8", errors="ignore").splitlines(), start=1):
                s = line.strip()
                if not s:
                    continue
                try:
                    obj = json.loads(s)
                    if not isinstance(obj, dict):
                        all_issues.append(
                            {
                                "severity": "error",
                                "code": "invalid_jsonl_row",
                                "file": rel,
                                "message": f"第 {lineno} 行不是 JSON 对象",
                            }
                        )
                except Exception as exc:
                    all_issues.append(
                        {
                            "severity": "error",
                            "code": "invalid_jsonl",
                            "file": rel,
                            "message": f"第 {lineno} 行 JSON 解析失败：{exc}",
                        }
                    )

    if files_checked == 0:
        all_issues.append(
            {
                "severity": "error",
                "code": "empty_workspace",
                "file": "ontology/",
                "message": "工作区尚未生成任何模型产物文件（ontology/{object,operation,rule,metric}/*.md）",
            }
        )

    errors = [x for x in all_issues if x["severity"] == "error"]
    warnings = [x for x in all_issues if x["severity"] != "error"]
    failing_files = sorted({x["file"] for x in errors if x.get("file") and x["file"] != "ontology/"})
    return {
        "ok": len(errors) == 0,
        "files_checked": files_checked,
        "error_count": len(errors),
        "warning_count": len(warnings),
        "failing_files": failing_files,
        "issues": all_issues,
    }


def build_dependency_dag(workspace: Path) -> dict[str, Any]:
    """Build content-hash dependency DAG mapping (source chunks, schema tables) -> ontology artifacts."""
    ws = Path(workspace).resolve()
    manifest_path = ws / "resource" / "corpus_manifest.json"
    schema_path = ws / "resource" / "schema_profile.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.is_file() else {}
    schema_profile = json.loads(schema_path.read_text(encoding="utf-8")) if schema_path.is_file() else {}
    known_tables = set(schema_profile.get("tables", {}).keys())

    chunks_by_file: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for ch in manifest.get("chunks", []):
        chunks_by_file[ch["file"]].append(ch)

    nodes: dict[str, dict[str, Any]] = {}
    name_to_rel: dict[str, str] = {}
    for kind in ("object", "operation", "rule", "metric"):
        d = ws / "ontology" / kind
        if d.is_dir():
            for p in sorted(d.glob("*.md")):
                name_to_rel[p.stem] = p.relative_to(ws).as_posix()

    for kind in ("object", "operation", "rule", "metric"):
        d = ws / "ontology" / kind
        if not d.is_dir():
            continue
        for p in sorted(d.glob("*.md")):
            rel = p.relative_to(ws).as_posix()
            txt = p.read_text(encoding="utf-8", errors="ignore")
            anchors = []
            chunk_deps: set[str] = set()
            for full_ref, l1_s, l2_s in _ANCHOR_RE.findall(txt):
                doc_rel = full_ref.split("#", 1)[0]
                l1, l2 = int(l1_s), int(l2_s) if l2_s else int(l1_s)
                anchors.append({"file": doc_rel, "start_line": l1, "end_line": l2})
                for ch in chunks_by_file.get(doc_rel, []):
                    if not (l2 < ch["start_line"] or l1 > ch["end_line"]):
                        chunk_deps.add(ch["chunk_id"])
            table_deps = sorted(t for t in known_tables if t in txt)
            wikilink_deps = sorted(
                {
                    name_to_rel[t.strip()]
                    for t in _WIKILINK_RE.findall(txt)
                    if t.strip() in name_to_rel and name_to_rel[t.strip()] != rel
                }
            )
            nodes[rel] = {
                "path": rel,
                "name": p.stem,
                "kind": kind,
                "content_hash": _sha256(txt),
                "source_chunks": sorted(chunk_deps),
                "schema_tables": table_deps,
                "depends_on_artifacts": wikilink_deps,
                "anchor_count": len(anchors),
            }

    dag = {
        "chunk_hashes": {ch["chunk_id"]: ch["content_hash"] for ch in manifest.get("chunks", [])},
        "table_hashes": {
            t: _sha256(json.dumps(meta.get("columns", []), ensure_ascii=False, sort_keys=True))
            for t, meta in schema_profile.get("tables", {}).items()
        },
        "artifacts": nodes,
    }
    out = ws / ".modeling-state" / "dependency_dag.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(dag, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return dag
