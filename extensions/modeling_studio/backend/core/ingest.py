"""Stage 0 Self-Contained Multi-Format Ingest & TOC Semantic Chunker (0 LLM tokens).

Converts arbitrary uploaded business documents (.md, .txt, .docx, .pdf, .html,
.json, .yaml, .sql) and structured data schemas (.xlsx, .csv, .tsv, .sqlite, .db)
into line-numbered UTF-8 Markdown under ``resource/text/{business,schema}/`` and
builds ``resource/corpus_manifest.json`` with hierarchical TOC nodes and bounded
semantic chunks preserving exact 1-based ``#Lstart-Lend`` line anchors.
"""

from __future__ import annotations

import csv
import hashlib
import html
import io
import json
import re
import sqlite3
import zipfile
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_SAFE_STEM_RE = re.compile(r"[^\w\u4e00-\u9fff.-]+")

TEXT_SUFFIXES = {
    ".md",
    ".markdown",
    ".txt",
    ".rst",
    ".log",
    ".docx",
    ".pdf",
    ".html",
    ".htm",
    ".json",
    ".yaml",
    ".yml",
    ".xml",
    ".sql",
}
STRUCTURED_SUFFIXES = {".xlsx", ".xlsm", ".csv", ".tsv", ".sqlite", ".db", ".sqlite3"}


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _safe_stem(name: str, fallback: str = "doc") -> str:
    stem = _SAFE_STEM_RE.sub("_", Path(name).stem.strip()).strip("._")
    return stem[:80] or fallback


def _unique_rel_path(ws: Path, rel_dir: str, stem: str, used: set[str]) -> str:
    candidate = f"{rel_dir}/{stem}.md"
    idx = 2
    while candidate in used or (ws / candidate).exists():
        candidate = f"{rel_dir}/{stem}_{idx}.md"
        idx += 1
    used.add(candidate)
    return candidate


def _convert_docx_to_markdown(path: Path) -> str:
    try:
        import docx  # type: ignore[import-untyped]

        document = docx.Document(str(path))
        parts: list[str] = [f"# {path.stem}", ""]
        for para in document.paragraphs:
            text = (para.text or "").strip()
            if not text:
                continue
            style_name = (getattr(para.style, "name", "") or "").lower()
            if "heading 1" in style_name or "title" in style_name:
                parts.append(f"# {text}")
            elif "heading 2" in style_name:
                parts.append(f"## {text}")
            elif "heading 3" in style_name:
                parts.append(f"### {text}")
            elif "heading" in style_name:
                parts.append(f"#### {text}")
            else:
                parts.append(text)
            parts.append("")
        for t_idx, table in enumerate(document.tables, start=1):
            rows: list[list[str]] = []
            for row in table.rows:
                vals = [cell.text.replace("\n", " ").strip() for cell in row.cells]
                if any(vals):
                    rows.append(vals)
            if not rows:
                continue
            parts.append(f"## 附表 {t_idx}")
            header = rows[0]
            parts.append("| " + " | ".join(header) + " |")
            parts.append("| " + " | ".join(["---"] * len(header)) + " |")
            for r in rows[1:]:
                padded = r + [""] * max(0, len(header) - len(r))
                parts.append("| " + " | ".join(padded[: len(header)]) + " |")
            parts.append("")
        return "\n".join(parts).strip() + "\n"
    except Exception:
        # Pure stdlib zipfile + XML fallback
        with zipfile.ZipFile(path, "r") as zf:
            xml_bytes = zf.read("word/document.xml")
        root = ET.fromstring(xml_bytes)
        lines: list[str] = [f"# {path.stem}", ""]
        for para in root.iter():
            if para.tag.endswith("}p"):
                chunks = [node.text for node in para.iter() if node.tag.endswith("}t") and node.text]
                text = "".join(chunks).strip()
                if text:
                    lines.append(text)
                    lines.append("")
        return "\n".join(lines).strip() + "\n"


def _convert_pdf_to_markdown(path: Path) -> str:
    try:
        import pypdfium2  # type: ignore[import-untyped]

        pdf = pypdfium2.PdfDocument(str(path))
        parts: list[str] = [f"# {path.stem}", ""]
        try:
            for page_idx in range(len(pdf)):
                page = pdf[page_idx]
                textpage = page.get_textpage()
                page_text = (textpage.get_text_bounded() or "").strip()
                textpage.close()
                page.close()
                if page_text:
                    parts.append(f"## 第 {page_idx + 1} 页")
                    parts.append("")
                    parts.append(page_text)
                    parts.append("")
        finally:
            pdf.close()
        return "\n".join(parts).strip() + "\n"
    except Exception as exc:
        return f"# {path.stem}\n\n> PDF 文本提取失败：{exc}\n"


def _convert_structured_preview_markdown(path: Path) -> str:
    """Create a concise Markdown schema/table overview for structured sources."""
    suffix = path.suffix.lower()
    parts: list[str] = [f"# {path.name}", ""]
    if suffix in {".xlsx", ".xlsm"}:
        import openpyxl  # type: ignore[import-untyped]

        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
        try:
            for sheet_name in wb.sheetnames:
                ws = wb[sheet_name]
                rows_iter = ws.iter_rows(values_only=True)
                header = next(rows_iter, None)
                if not header:
                    continue
                cols = [str(c).strip() for c in header if c is not None and str(c).strip()]
                sample_rows = []
                row_count = 0
                for raw in rows_iter:
                    vals = [str(c).strip() if c is not None else "" for c in raw[: len(cols)]]
                    if any(vals):
                        row_count += 1
                        if len(sample_rows) < 5:
                            sample_rows.append(vals)
                parts.append(f"## 数据表：{sheet_name}")
                parts.append(f"- 列数：{len(cols)}，行数：{row_count}")
                if cols:
                    parts.append("| " + " | ".join(cols) + " |")
                    parts.append("| " + " | ".join(["---"] * len(cols)) + " |")
                    for sr in sample_rows:
                        padded = sr + [""] * max(0, len(cols) - len(sr))
                        parts.append("| " + " | ".join(padded[: len(cols)]) + " |")
                parts.append("")
        finally:
            wb.close()
    elif suffix in {".csv", ".tsv"}:
        delim = "\t" if suffix == ".tsv" else ","
        raw_text = path.read_text(encoding="utf-8-sig", errors="replace")
        reader = csv.reader(io.StringIO(raw_text), delimiter=delim)
        header = next(reader, None) or []
        cols = [c.strip() for c in header if c.strip()]
        sample_rows = []
        row_count = 0
        for row in reader:
            if any(cell.strip() for cell in row):
                row_count += 1
                if len(sample_rows) < 5:
                    sample_rows.append([c.strip() for c in row[: len(cols)]])
        parts.append(f"## 数据表：{path.stem}")
        parts.append(f"- 列数：{len(cols)}，行数：{row_count}")
        if cols:
            parts.append("| " + " | ".join(cols) + " |")
            parts.append("| " + " | ".join(["---"] * len(cols)) + " |")
            for sr in sample_rows:
                padded = sr + [""] * max(0, len(cols) - len(sr))
                parts.append("| " + " | ".join(padded[: len(cols)]) + " |")
        parts.append("")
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
                cnt = conn.execute(f'SELECT COUNT(*) FROM "{tbl}"').fetchone()[0]
                parts.append(f"## 数据表：{tbl}")
                parts.append(f"- 列数：{len(cols)}，行数：{cnt}")
                if cols:
                    parts.append("- 字段：" + ", ".join(f"`{c}`" for c in cols))
                parts.append("")
        finally:
            conn.close()
    return "\n".join(parts).strip() + "\n"


def convert_file_to_markdown(path: Path) -> tuple[str, str]:
    """Convert any supported uploaded file to UTF-8 Markdown and classify purpose."""
    suffix = path.suffix.lower()
    if suffix in STRUCTURED_SUFFIXES:
        return _convert_structured_preview_markdown(path), "schema"
    if suffix == ".docx":
        return _convert_docx_to_markdown(path), "business"
    if suffix == ".pdf":
        return _convert_pdf_to_markdown(path), "business"
    if suffix in {".html", ".htm"}:
        raw = path.read_text(encoding="utf-8", errors="replace")
        text = html.unescape(_HTML_TAG_RE.sub("\n", raw))
        cleaned = "\n".join(ln.strip() for ln in text.splitlines() if ln.strip())
        return f"# {path.stem}\n\n{cleaned}\n", "business"
    if suffix == ".json":
        raw = path.read_text(encoding="utf-8", errors="replace")
        try:
            parsed = json.loads(raw)
            pretty = json.dumps(parsed, ensure_ascii=False, indent=2)
            return f"# {path.stem}\n\n```json\n{pretty}\n```\n", "business"
        except Exception:
            return f"# {path.stem}\n\n{raw}\n", "business"

    raw = path.read_text(encoding="utf-8-sig", errors="replace")
    if not raw.endswith("\n"):
        raw += "\n"
    return raw, "business"


def extract_toc_and_chunks(
    rel_path: str,
    lines: list[str],
    *,
    min_chunk_chars: int = 3200,
    max_chunk_chars: int = 7500,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split a line-numbered Markdown file into TOC nodes and bounded semantic chunks."""
    content_end = len(lines)
    for idx, line in enumerate(lines):
        if line.startswith("<!-- anchors"):
            content_end = idx
            break

    sections: list[dict[str, Any]] = []
    heading_stack: list[tuple[int, str]] = []
    cur_start = 1
    cur_title = Path(rel_path).stem
    cur_path = [cur_title]

    for lineno in range(1, content_end + 1):
        line = lines[lineno - 1]
        m = _HEADING_RE.match(line)
        if m:
            if lineno > cur_start:
                body = "\n".join(lines[cur_start - 1 : lineno - 1])
                if body.strip():
                    sections.append(
                        {
                            "title": cur_title,
                            "section_path": " > ".join(cur_path),
                            "start_line": cur_start,
                            "end_line": lineno - 1,
                            "char_count": len(body),
                        }
                    )
            level = len(m.group(1))
            title = m.group(2).strip()
            while heading_stack and heading_stack[-1][0] >= level:
                heading_stack.pop()
            heading_stack.append((level, title))
            cur_start = lineno
            cur_title = title
            cur_path = [Path(rel_path).stem] + [t for _, t in heading_stack]

    if cur_start <= content_end:
        body = "\n".join(lines[cur_start - 1 : content_end])
        if body.strip():
            sections.append(
                {
                    "title": cur_title,
                    "section_path": " > ".join(cur_path),
                    "start_line": cur_start,
                    "end_line": content_end,
                    "char_count": len(body),
                }
            )

    chunks: list[dict[str, Any]] = []

    def _emit_chunk(sec_paths: list[str], s_line: int, e_line: int) -> None:
        text = "\n".join(lines[s_line - 1 : e_line])
        if not text.strip():
            return
        chunks.append(
            {
                "chunk_id": f"{Path(rel_path).stem}::L{s_line}-L{e_line}",
                "file": rel_path,
                "section_path": sec_paths[0]
                if len(sec_paths) == 1
                else f"{sec_paths[0]} ... {sec_paths[-1]}",
                "sections_covered": sec_paths,
                "start_line": s_line,
                "end_line": e_line,
                "char_count": len(text),
                "content_hash": _sha256_text(text),
            }
        )

    buf_paths: list[str] = []
    buf_start: int | None = None
    buf_end: int | None = None
    buf_chars = 0

    def _flush() -> None:
        nonlocal buf_paths, buf_start, buf_end, buf_chars
        if buf_start is not None and buf_end is not None:
            _emit_chunk(buf_paths, buf_start, buf_end)
        buf_paths, buf_start, buf_end, buf_chars = [], None, None, 0

    for sec in sections:
        sc = sec["char_count"]
        if sc > max_chunk_chars:
            _flush()
            sub_start = sec["start_line"]
            acc = 0
            for ln in range(sec["start_line"], sec["end_line"] + 1):
                line_len = len(lines[ln - 1]) + 1
                is_blank = not lines[ln - 1].strip()
                if acc >= max_chunk_chars and (is_blank or acc >= int(max_chunk_chars * 1.15)):
                    _emit_chunk([sec["section_path"]], sub_start, ln)
                    sub_start = ln + 1
                    acc = 0
                else:
                    acc += line_len
            if sub_start <= sec["end_line"]:
                _emit_chunk([sec["section_path"]], sub_start, sec["end_line"])
            continue

        if buf_start is not None and (buf_chars + sc > max_chunk_chars):
            _flush()
        if buf_start is None:
            buf_start = sec["start_line"]
        buf_end = sec["end_line"]
        buf_paths.append(sec["section_path"])
        buf_chars += sc
        if buf_chars >= min_chunk_chars and buf_chars >= int(max_chunk_chars * 0.72):
            _flush()

    _flush()
    return sections, chunks


def ingest_and_index(
    workspace: Path,
    source_files: list[Path],
    *,
    min_chunk_chars: int = 3200,
    max_chunk_chars: int = 7500,
) -> dict[str, Any]:
    """Ingest arbitrary user files into workspace/resource/text and build corpus_manifest.json."""
    ws = Path(workspace).resolve()
    biz_dir = ws / "resource" / "text" / "business"
    schema_dir = ws / "resource" / "text" / "schema"
    biz_dir.mkdir(parents=True, exist_ok=True)
    schema_dir.mkdir(parents=True, exist_ok=True)

    # Clear previous converted markdown so re-ingest reflects current uploaded corpus cleanly
    for old_md in list(biz_dir.glob("*.md")) + list(schema_dir.glob("*.md")):
        old_md.unlink(missing_ok=True)

    used_rels: set[str] = set()
    ingested: list[dict[str, Any]] = []
    structured_sources: list[Path] = []

    for src in source_files:
        p = Path(src).expanduser().resolve()
        if not p.is_file():
            continue
        md_text, purpose = convert_file_to_markdown(p)
        if p.suffix.lower() in STRUCTURED_SUFFIXES:
            structured_sources.append(p)
        rel_dir = "resource/text/schema" if purpose == "schema" else "resource/text/business"
        rel_out = _unique_rel_path(ws, rel_dir, _safe_stem(p.name), used_rels)
        out_path = ws / rel_out
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(md_text, encoding="utf-8")
        ingested.append(
            {
                "source": str(p),
                "filename": p.name,
                "size_bytes": p.stat().st_size,
                "output": rel_out,
                "purpose": purpose,
            }
        )

    doc_indices: list[dict[str, Any]] = []
    all_chunks: list[dict[str, Any]] = []
    total_chars = 0
    total_lines = 0

    for item in ingested:
        p = ws / item["output"]
        text = p.read_text(encoding="utf-8", errors="ignore")
        lines = text.splitlines()
        sections, chunks = extract_toc_and_chunks(
            item["output"],
            lines,
            min_chunk_chars=min_chunk_chars,
            max_chunk_chars=max_chunk_chars,
        )
        doc_indices.append(
            {
                "file": item["output"],
                "filename": item["filename"],
                "source": item["source"],
                "purpose": item["purpose"],
                "size_bytes": item["size_bytes"],
                "line_count": len(lines),
                "char_count": len(text),
                "content_hash": _sha256_text(text),
                "section_count": len(sections),
                "chunk_count": len(chunks),
                "toc": sections,
            }
        )
        all_chunks.extend(chunks)
        total_chars += len(text)
        total_lines += len(lines)

    manifest = {
        "workspace": str(ws),
        "ingested": ingested,
        "structured_sources": [str(p) for p in structured_sources],
        "business_stats": {
            "doc_count": sum(1 for d in doc_indices if d["purpose"] == "business"),
            "schema_doc_count": sum(1 for d in doc_indices if d["purpose"] == "schema"),
            "total_files": len(doc_indices),
            "total_lines": total_lines,
            "total_chars": total_chars,
            "total_chunks": len(all_chunks),
        },
        "documents": doc_indices,
        "chunks": all_chunks,
    }
    manifest_path = ws / "resource" / "corpus_manifest.json"
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return manifest
