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
import re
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

_HARMLESS_REDIR_RE = re.compile(
    r"(?:\b[0-2]?&?>>?\s*(?:/dev/null|nul\b)|\b[12]>&[12]\b)",
    re.IGNORECASE,
)
_SEGMENT_SPLIT_RE = re.compile(r"(?:&&|\|\||[;|\r\n]+)")
_REDIR_TARGET_RE = re.compile(r"""(?:^|[\s&0-2])>>?\s*(['"]?)([^\s'";|&]+)\1""")
_TEE_TARGET_RE = re.compile(r"""\btee\b(?:\s+-[a-zA-Z]+)*\s+(['"]?)([^\s'";|&]+)\1""", re.IGNORECASE)
_DESTRUCTIVE_CMD_RE = re.compile(
    r"^\s*(?:sudo\s+)?(?:rm|del|erase|mv|move|rmdir|mkdir|touch|truncate|dd|chmod|chown|Remove-Item|Move-Item|New-Item|Set-Content|Add-Content|Out-File)\b",
    re.IGNORECASE,
)
_INPLACE_CMD_RE = re.compile(r"^\s*(?:sed|perl)\b[^\r\n]*\s-i\b", re.IGNORECASE)
_COPY_CMD_RE = re.compile(r"^\s*(?:cp|copy|Copy-Item)\b", re.IGNORECASE)
_PY_WRITE_RE = re.compile(
    r"""(?:write_text|write_bytes|shutil\.(?:copy|move|rmtree)|os\.(?:remove|unlink|rename|replace)|open\([^)]*['"][wax+])""",
    re.IGNORECASE,
)


def _match_protected_prefix(workspace: Path, text: str) -> str | None:
    """Return the protected prefix referenced by ``text`` (case-insensitive), or None."""
    if not text:
        return None
    ws = Path(workspace).resolve()
    norm = text.replace("\\", "/").lower()
    ws_posix = ws.as_posix().lower().rstrip("/")
    sess_posix = ws.parent.as_posix().lower().rstrip("/")
    for prefix in PROTECTED_ROOT_PREFIXES:
        p_low = prefix.lower()
        patterns = (
            f"{ws_posix}/{p_low}",
            f"{sess_posix}/{p_low}" if prefix in ("releases", "published") else "",
            f"/{p_low}/",
            f'/{p_low}"',
            f"/{p_low}'",
            f" {p_low}/",
            f'"{p_low}/',
            f"'{p_low}/",
            f'"{p_low}"',
            f"'{p_low}'",
            f"./{p_low}/",
            f"./{p_low}",
        )
        if norm == p_low or norm.startswith(f"{p_low}/") or norm.endswith(f"/{p_low}"):
            return prefix
        if any(pat and pat in norm for pat in patterns):
            return prefix
    return None


def _tokenize_simple(segment: str) -> list[str]:
    """Best-effort shell tokenization preserving quoted Windows/POSIX paths."""
    import shlex

    try:
        return shlex.split(segment, posix=True)
    except ValueError:
        return [tok.strip("'\"") for tok in segment.split() if tok.strip("'\"")]


def check_bash_protected_write(workspace: Path, command: str) -> tuple[bool, str]:
    """Return ``(allowed, reason)`` blocking shell commands that mutate protected trees.

    Avoids false positives on read-only commands with ``2>/dev/null``, copying FROM a
    protected directory into a writable team workspace, or reading from a protected
    directory while redirecting output to a writable directory.
    """
    raw_cmd = str(command or "").strip()
    if not raw_cmd:
        return True, ""

    cleaned = _HARMLESS_REDIR_RE.sub(" ", raw_cmd)

    def _deny(prefix: str) -> tuple[bool, str]:
        return (
            False,
            f"禁止通过 Shell 命令修改只读保护目录 `{prefix}/`（请改用授权的 modeling_* MCP 工具或写入团队共享工作区）。",
        )

    for seg in _SEGMENT_SPLIT_RE.split(cleaned):
        seg = seg.strip()
        if not seg:
            continue

        # 1. Explicit redirection targets (`> target`, `>> target`, `tee target`)
        for m in _REDIR_TARGET_RE.finditer(seg):
            hit = _match_protected_prefix(workspace, m.group(2))
            if hit:
                return _deny(hit)
        for m in _TEE_TARGET_RE.finditer(seg):
            hit = _match_protected_prefix(workspace, m.group(2))
            if hit:
                return _deny(hit)

        # 2. Destructive / in-place mutation commands (any arg pointing into protected dir)
        if _DESTRUCTIVE_CMD_RE.search(seg) or _INPLACE_CMD_RE.search(seg):
            for tok in _tokenize_simple(seg)[1:]:
                if tok.startswith("-"):
                    continue
                hit = _match_protected_prefix(workspace, tok)
                if hit:
                    return _deny(hit)
            continue

        # 3. Copy commands: reading FROM protected dir is safe; writing TO protected dir is blocked
        if _COPY_CMD_RE.search(seg):
            tokens = _tokenize_simple(seg)[1:]
            dest_candidates: list[str] = []
            non_flags: list[str] = []
            i = 0
            while i < len(tokens):
                t = tokens[i]
                low = t.lower()
                if low in ("-t", "--target-directory", "-destination") and i + 1 < len(tokens):
                    dest_candidates.append(tokens[i + 1])
                    i += 2
                    continue
                if t.startswith("-"):
                    i += 1
                    continue
                non_flags.append(t)
                i += 1
            if not dest_candidates and len(non_flags) >= 2:
                dest_candidates.append(non_flags[-1])
            for dest in dest_candidates:
                hit = _match_protected_prefix(workspace, dest)
                if hit:
                    return _deny(hit)
            continue

        # 4. Inline script writes (Python open(..., 'w'), write_text, shutil.rmtree, os.remove, etc.)
        if _PY_WRITE_RE.search(seg):
            hit = _match_protected_prefix(workspace, seg)
            if hit:
                return _deny(hit)

    return True, ""
