"""Persistent per-session state store for Modeling Studio."""

from __future__ import annotations

import json
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from jiuwenswarm.common.utils import get_domain_data_dir

_SAFE_ID_RE = re.compile(r"[^a-zA-Z0-9._-]+")
_WRITE_LOCK = threading.Lock()


def _safe_session_key(session_id: str) -> str:
    cleaned = _SAFE_ID_RE.sub("_", (session_id or "draft").strip())
    return cleaned[:120] or "draft"


def get_modeling_data_root() -> Path:
    root = get_domain_data_dir() / "modeling_studio"
    root.mkdir(parents=True, exist_ok=True)
    return root


def get_session_dir(session_id: str) -> Path:
    d = get_modeling_data_root() / "sessions" / _safe_session_key(session_id)
    d.mkdir(parents=True, exist_ok=True)
    return d


def state_file_path(session_id: str) -> Path:
    return get_session_dir(session_id) / "state.json"


def load_session_state(session_id: str) -> dict[str, Any] | None:
    p = state_file_path(session_id)
    if not p.is_file():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def save_session_state(session_id: str, state: dict[str, Any]) -> dict[str, Any]:
    state["session_id"] = session_id
    state["updated_at"] = time.time()
    p = state_file_path(session_id)
    payload = json.dumps(state, ensure_ascii=False, indent=2) + "\n"
    with _WRITE_LOCK:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(f"state.{uuid.uuid4().hex}.tmp")
        tmp.write_text(payload, encoding="utf-8")
        tmp.replace(p)
    return state


def copy_draft_to_session(draft_key: str, target_session_id: str) -> dict[str, Any] | None:
    """Promote pre-turn draft source selection into a concrete session id."""
    if not target_session_id or target_session_id == draft_key:
        return load_session_state(target_session_id)
    existing = load_session_state(target_session_id)
    if existing is not None:
        return existing
    draft = load_session_state(draft_key)
    if draft is None:
        return None
    cloned = json.loads(json.dumps(draft, ensure_ascii=False))
    cloned["session_id"] = target_session_id
    return save_session_state(target_session_id, cloned)
