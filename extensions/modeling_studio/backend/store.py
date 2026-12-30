"""Persistent per-session state & per-expert model overrides store for Modeling Studio."""

from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from jiuwenswarm.common.utils import get_domain_data_dir

_SAFE_ID_RE = re.compile(r"[^a-zA-Z0-9._-]+")
_WRITE_LOCK = threading.Lock()
_FORBIDDEN_MODEL_KEYS = {
    "api_key",
    "api_base",
    "base_url",
    "token",
    "secret",
    "password",
    "headers",
    "custom_headers",
    "authorization",
}


def _safe_session_key(session_id: str) -> str:
    cleaned = _SAFE_ID_RE.sub("_", (session_id or "draft").strip())
    return cleaned[:120] or "draft"


def get_modeling_data_root() -> Path:
    override = (os.getenv("JIUWENSWARM_DATA_DIR") or "").strip()
    base = Path(override).expanduser() if override else get_domain_data_dir()
    root = base / "modeling_studio"
    root.mkdir(parents=True, exist_ok=True)
    return root


def get_session_dir(session_id: str) -> Path:
    d = get_modeling_data_root() / "sessions" / _safe_session_key(session_id)
    d.mkdir(parents=True, exist_ok=True)
    return d


def state_file_path(session_id: str) -> Path:
    return get_session_dir(session_id) / "state.json"


def expert_models_file_path() -> Path:
    return get_modeling_data_root() / "expert_models.json"


def _atomic_write_json(path: Path, data: Any) -> None:
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    with _WRITE_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.stem}.{uuid.uuid4().hex}.tmp")
        tmp.write_text(payload, encoding="utf-8")
        tmp.replace(path)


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
    _atomic_write_json(state_file_path(session_id), state)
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


def sanitize_expert_models(raw: Any) -> dict[str, dict[str, Any]]:
    """Sanitize per-expert model overrides; strictly strips any credential/endpoint keys."""
    if not isinstance(raw, dict):
        return {}
    cleaned: dict[str, dict[str, Any]] = {}
    for raw_key, cfg in raw.items():
        expert_id = str(raw_key or "").strip()
        if (
            not expert_id
            or len(expert_id) > 120
            or ".." in expert_id
            or not re.fullmatch(r"[A-Za-z0-9._-]+", expert_id)
        ):
            continue
        if isinstance(cfg, str):
            model_name = cfg.strip()
            if model_name:
                cleaned[expert_id] = {"model_name": model_name}
            continue
        if not isinstance(cfg, dict):
            continue
        entry: dict[str, Any] = {}
        for k, v in cfg.items():
            kl = str(k or "").strip().lower()
            if kl in _FORBIDDEN_MODEL_KEYS:
                continue
            if kl == "model_name":
                name = str(v or "").strip()
                if name:
                    entry["model_name"] = name
            elif kl == "temperature" and v is not None and v != "":
                try:
                    t = float(v)
                    entry["temperature"] = round(max(0.0, min(t, 2.0)), 3)
                except (TypeError, ValueError):
                    pass
            elif kl == "max_tokens" and v is not None and v != "":
                try:
                    mt = int(v)
                    if mt >= 256:
                        entry["max_tokens"] = min(mt, 131072)
                except (TypeError, ValueError):
                    pass
        if entry:
            cleaned[expert_id] = entry
    return cleaned


def load_expert_models() -> dict[str, dict[str, Any]]:
    p = expert_models_file_path()
    if not p.is_file():
        return {}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get("experts"), dict):
            return sanitize_expert_models(raw["experts"])
        return sanitize_expert_models(raw)
    except Exception:
        return {}


def save_expert_models(mapping: dict[str, Any]) -> dict[str, dict[str, Any]]:
    sanitized = sanitize_expert_models(mapping)
    payload = {
        "version": 1,
        "updated_at": time.time(),
        "experts": sanitized,
    }
    _atomic_write_json(expert_models_file_path(), payload)
    return sanitized
