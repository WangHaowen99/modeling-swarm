"""Flow-free workspace write-boundary guard for Modeling Studio.

Enforces only eternal safety invariants (never fixed stage state machines):
1. Target paths must resolve strictly inside the session workspace (no traversal).
2. Read-only protected trees cannot be overwritten by modeling agents:
   - ``resource/`` (uploaded originals, extracted text, read-only ``snapshot.sqlite``)
   - ``published/`` and ``releases/`` (immutable release archives)
   - ``.modeling-state/`` (internal engine metadata)
3. Filenames must not contain cross-platform illegal characters.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

PROTECTED_ROOT_PREFIXES: tuple[str, ...] = (
    "resource",
    "published",
    "releases",
    ".modeling-state",
)

_ILLEGAL_CHARS = set(":*?\"<>|")
_MAX_AUDIT_ENTRIES = 100


def guard_audit_path(workspace: Path) -> Path:
    return Path(workspace).resolve() / ".modeling-state" / "guard_audit.json"


def normalize_workspace_relpath(workspace: Path, raw_target: str) -> tuple[bool, str, str]:
    """Normalize ``raw_target`` to a workspace-relative POSIX path and check traversal."""
    ws = Path(workspace).resolve()
    raw = str(raw_target or "").strip()
    if not raw:
        return False, "", "目标路径不能为空。"

    p = Path(raw)
    if p.is_absolute():
        try:
            rel_path = p.resolve().relative_to(ws)
        except ValueError:
            return False, p.as_posix(), f"路径越界工作区：{raw!r}"
        rel = rel_path.as_posix()
    else:
        rel = p.as_posix()
        while rel.startswith("./"):
            rel = rel[2:]
        if not rel or ".." in Path(rel).parts:
            return False, rel, f"非法相对路径（不允许越界或空路径）：{raw!r}"
        if any(ch in rel for ch in _ILLEGAL_CHARS):
            return False, rel, f"路径包含非法字符：{raw!r}"
        resolved = (ws / rel).resolve()
        if not resolved.is_relative_to(ws):
            return False, rel, f"解析后路径越界工作区：{raw!r}"

    if any(ch in rel for ch in _ILLEGAL_CHARS):
        return False, rel, f"路径包含非法字符：{raw!r}"

    return True, rel, ""


def is_workspace_writable_path(workspace: Path, raw_target: str) -> tuple[bool, str, str]:
    """Return ``(allowed, normalized_relpath, reason)`` for a modeling write target."""
    ok, rel, err = normalize_workspace_relpath(workspace, raw_target)
    if not ok:
        return False, rel, err

    parts = Path(rel).parts
    if not parts:
        return False, rel, "不允许直接覆盖工作区根目录。"

    top = parts[0]
    if top in PROTECTED_ROOT_PREFIXES:
        return (
            False,
            rel,
            f"受保护只读目录 `{top}/` 禁止写入（仅允许修改模型产物目录，不可篡改原件或已发布快照）。",
        )

    return True, rel, ""


def is_protected_source_read(workspace: Path, raw_target: str) -> bool:
    """Return True if ``raw_target`` points into uploaded originals (`resource/`)."""
    ok, rel, _ = normalize_workspace_relpath(workspace, raw_target)
    if not ok:
        # Outside workspace reads from consumer are also blocked if pointing to uploads
        lower = str(raw_target or "").replace("\\", "/").lower()
        return "/resource/" in lower or "/uploads/" in lower
    parts = Path(rel).parts
    return bool(parts) and parts[0] == "resource"


def load_guard_audit(workspace: Path) -> list[dict[str, Any]]:
    path = guard_audit_path(workspace)
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return data
    except Exception:
        pass
    return []


def record_blocked_write(
    workspace: Path,
    tool_name: str,
    target_rel: str,
    reason: str = "",
) -> list[dict[str, Any]]:
    entries = load_guard_audit(workspace)
    entries.append(
        {
            "tool": tool_name,
            "target": target_rel,
            "reason": reason,
            "ts": time.time(),
        }
    )
    if len(entries) > _MAX_AUDIT_ENTRIES:
        entries = entries[-_MAX_AUDIT_ENTRIES:]
    path = guard_audit_path(workspace)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(entries, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return entries
