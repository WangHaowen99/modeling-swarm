"""Concurrent LLM client reusing WorkSwarm's active session model configuration.

Never hardcodes API keys, endpoints, or vendor-specific container lookups.
Resolves credentials strictly from WorkSwarm's per-session model selection and
`jiuwenswarm.common.config`, supporting both OpenAI-compatible and Anthropic
endpoints with retry/backoff, cooperative cancellation, and thread-safe usage
accounting.
"""

from __future__ import annotations

import json
import os
import random
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from jiuwenswarm.common.config import get_available_models, get_default_models
from jiuwenswarm.common.model_selection_store import get_session_model_selection


@dataclass(frozen=True)
class ResolvedModelConfig:
    api_base: str
    api_key: str
    model_name: str
    client_provider: str = "OpenAI"
    endpoint_profile: str = ""
    custom_headers: dict[str, str] = field(default_factory=dict)
    timeout: float = 180.0
    verify_ssl: bool = False
    default_temperature: float | None = None
    default_max_tokens: int | None = None


_PLACEHOLDER_MODELS = {"your-model-name", "model-name", "placeholder"}
_PLACEHOLDER_BASE_FRAGMENTS = ("example.com/compatible-mode", "example.com/v1")


def _extract_client_cfg(entry: dict[str, Any]) -> ResolvedModelConfig | None:
    if not isinstance(entry, dict):
        return None
    mcc = entry.get("model_client_config")
    if not isinstance(mcc, dict):
        mcc = entry
    api_base = str(mcc.get("api_base") or "").strip().rstrip("/")
    api_key = str(mcc.get("api_key") or "").strip()
    model_name = str(mcc.get("model_name") or "").strip()
    if not api_base or not model_name:
        return None
    if model_name.lower() in _PLACEHOLDER_MODELS or "${" in model_name or "${" in api_base:
        return None
    if any(frag in api_base.lower() for frag in _PLACEHOLDER_BASE_FRAGMENTS):
        return None
    provider = str(mcc.get("client_provider") or "OpenAI").strip() or "OpenAI"
    endpoint_profile = str(mcc.get("endpoint_profile") or "").strip()
    raw_headers = mcc.get("custom_headers")
    headers: dict[str, str] = {}
    if isinstance(raw_headers, dict):
        headers = {str(k): str(v) for k, v in raw_headers.items() if k and v is not None}
    timeout_raw = mcc.get("timeout")
    try:
        timeout = float(timeout_raw) if timeout_raw else 180.0
    except (TypeError, ValueError):
        timeout = 180.0
    timeout = max(30.0, min(timeout, 300.0))
    verify_ssl = bool(mcc.get("verify_ssl", False))
    return ResolvedModelConfig(
        api_base=api_base,
        api_key=api_key,
        model_name=model_name,
        client_provider=provider,
        endpoint_profile=endpoint_profile,
        custom_headers=headers,
        timeout=timeout,
        verify_ssl=verify_ssl,
    )


def _collect_model_candidates(session_id: str | None = None) -> list[dict[str, Any]]:
    try:
        from dotenv import load_dotenv
        from jiuwenswarm.common.utils import get_env_file

        env_path = get_env_file()
        if env_path.is_file():
            load_dotenv(env_path, override=False)
    except Exception:
        pass

    candidates: list[dict[str, Any]] = []
    try:
        candidates = list(get_available_models(session_id=session_id) or [])
    except Exception:
        try:
            candidates = list(get_default_models() or [])
        except Exception:
            candidates = []

    try:
        from jiuwenswarm.common.auth.model_catalog import (
            get_auth_service,
            list_login_model_entries,
        )

        auth = get_auth_service()
        active_auth_sid = auth.store.any_session() if hasattr(auth, "store") else None
        if active_auth_sid:
            login_entries = list_login_model_entries(active_auth_sid)
            if login_entries:
                candidates = [*candidates, *login_entries]
    except Exception:
        pass
    return candidates


def list_available_model_options(session_id: str | None = None) -> list[dict[str, Any]]:
    """Return non-secret model choices from WorkSwarm's configured model pool."""
    options: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in _collect_model_candidates(session_id=session_id):
        resolved = _extract_client_cfg(entry)
        if resolved is None:
            continue
        key = resolved.model_name
        if key in seen:
            continue
        seen.add(key)
        alias = str(entry.get("alias") or "").strip() if isinstance(entry, dict) else ""
        options.append(
            {
                "model_name": resolved.model_name,
                "alias": alias or resolved.model_name,
                "provider": resolved.client_provider,
                "is_default": bool(isinstance(entry, dict) and entry.get("is_default") is True),
            }
        )
    return options


def _lookup_expert_override(expert_id: str | None) -> dict[str, Any]:
    if not expert_id:
        return {}
    try:
        from jiuwenswarm.extensions.modeling_studio.backend import store as state_store

        overrides = state_store.load_expert_models()
        entry = overrides.get(str(expert_id).strip())
        return dict(entry) if isinstance(entry, dict) else {}
    except Exception:
        return {}


def _apply_override_params(cfg: ResolvedModelConfig, override: dict[str, Any]) -> ResolvedModelConfig:
    if not override:
        return cfg
    temp = override.get("temperature")
    mt = override.get("max_tokens")
    if temp is None and mt is None:
        return cfg
    return ResolvedModelConfig(
        api_base=cfg.api_base,
        api_key=cfg.api_key,
        model_name=cfg.model_name,
        client_provider=cfg.client_provider,
        endpoint_profile=cfg.endpoint_profile,
        custom_headers=cfg.custom_headers,
        timeout=cfg.timeout,
        verify_ssl=cfg.verify_ssl,
        default_temperature=float(temp) if temp is not None else cfg.default_temperature,
        default_max_tokens=int(mt) if mt is not None else cfg.default_max_tokens,
    )


def resolve_session_model_config(
    session_id: str | None = None,
    *,
    expert_id: str | None = None,
    api_base: str | None = None,
    api_key: str | None = None,
    model_name: str | None = None,
    client_provider: str | None = None,
) -> ResolvedModelConfig:
    """Resolve the active LLM configuration for ``session_id`` from WorkSwarm config."""
    if api_base and model_name:
        return ResolvedModelConfig(
            api_base=api_base.strip().rstrip("/"),
            api_key=(api_key or "").strip(),
            model_name=model_name.strip(),
            client_provider=(client_provider or "OpenAI").strip() or "OpenAI",
        )

    expert_override = _lookup_expert_override(expert_id)
    wanted_expert_model = str(expert_override.get("model_name") or "").strip()

    env_base = os.getenv("MODELING_LLM_API_BASE", "").strip()
    env_model = os.getenv("MODELING_LLM_MODEL", "").strip()
    if env_base and (env_model or wanted_expert_model):
        return _apply_override_params(
            ResolvedModelConfig(
                api_base=env_base.rstrip("/"),
                api_key=os.getenv("MODELING_LLM_API_KEY", "").strip(),
                model_name=wanted_expert_model or env_model,
                client_provider=os.getenv("MODELING_LLM_PROVIDER", "OpenAI").strip() or "OpenAI",
            ),
            expert_override,
        )

    candidates = _collect_model_candidates(session_id=session_id)

    # 0. Try per-expert model override from expert_models.json (matched against WorkSwarm model pool)
    if wanted_expert_model and candidates:
        for entry in candidates:
            mcc = entry.get("model_client_config") if isinstance(entry, dict) else None
            e_name = str((mcc or {}).get("model_name") or "").strip()
            e_alias = str(entry.get("alias") or "").strip()
            if wanted_expert_model in (e_name, e_alias):
                resolved = _extract_client_cfg(entry)
                if resolved is not None:
                    return _apply_override_params(resolved, expert_override)

    # 1. Try per-session selected model from metadata.json
    selection = None
    if session_id:
        try:
            selection = get_session_model_selection(session_id)
        except Exception:
            selection = None

    if selection is not None and candidates:
        sel_name = str(getattr(selection, "model_name", "") or "").strip()
        sel_alias = str(getattr(selection, "alias", "") or "").strip()
        for entry in candidates:
            mcc = entry.get("model_client_config") if isinstance(entry, dict) else None
            e_name = str((mcc or {}).get("model_name") or "").strip()
            e_alias = str(entry.get("alias") or "").strip()
            if (sel_alias and e_alias == sel_alias) or (sel_name and e_name == sel_name):
                resolved = _extract_client_cfg(entry)
                if resolved is not None:
                    return _apply_override_params(resolved, expert_override)

    # 2. Prefer explicit is_default=True entry
    for entry in candidates:
        if isinstance(entry, dict) and entry.get("is_default") is True:
            resolved = _extract_client_cfg(entry)
            if resolved is not None:
                return _apply_override_params(resolved, expert_override)

    # 3. First valid configured model entry
    for entry in candidates:
        resolved = _extract_client_cfg(entry)
        if resolved is not None:
            return _apply_override_params(resolved, expert_override)

    raise RuntimeError(
        "未检测到可用的大模型配置。请先在 WorkSwarm 设置页配置默认模型后再运行建模并发工具。"
    )


def extract_json_payload(raw: str) -> Any:
    """Robustly extract the first valid JSON object or array from model output."""
    text = (raw or "").strip()
    if not text:
        raise ValueError("Empty LLM response")

    # Strip reasoning wrappers if any provider returns inline tags
    text = re.sub(r"<think>[\s\S]*?</think>", "", text, flags=re.IGNORECASE).strip()

    # Strip fenced markdown wrappers
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", text, re.IGNORECASE)
    if fence:
        candidate = fence.group(1).strip()
        try:
            return json.loads(candidate)
        except json.JSONDecodeError:
            text = candidate

    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass

    # Balanced brace/bracket extraction
    for open_ch, close_ch in (("{", "}"), ("[", "]")):
        start = text.find(open_ch)
        if start == -1:
            continue
        depth = 0
        in_str = False
        esc = False
        for idx in range(start, len(text)):
            ch = text[idx]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == open_ch:
                depth += 1
            elif ch == close_ch:
                depth -= 1
                if depth == 0:
                    snippet = text[start : idx + 1]
                    try:
                        return json.loads(snippet)
                    except json.JSONDecodeError:
                        # Retry after stripping trailing commas before } or ]
                        cleaned = re.sub(r",\s*([}\]])", r"\1", snippet)
                        try:
                            return json.loads(cleaned)
                        except json.JSONDecodeError:
                            break
    raise ValueError(f"Could not parse JSON payload from response: {text[:240]!r}")


class SessionCancelledError(RuntimeError):
    """Raised when the user cancels an in-flight concurrent modeling run."""


class SessionLLMClient:
    """Thread-safe pooled HTTP LLM client bound to WorkSwarm's current session model."""

    def __init__(
        self,
        session_id: str | None = None,
        *,
        expert_id: str | None = None,
        config: ResolvedModelConfig | None = None,
        max_retries: int = 4,
        cancel_event: threading.Event | None = None,
    ) -> None:
        self.session_id = session_id
        self.expert_id = expert_id
        self.config = config or resolve_session_model_config(session_id, expert_id=expert_id)
        self.max_retries = max(1, int(max_retries))
        self.cancel_event = cancel_event or threading.Event()
        self._lock = threading.Lock()
        self._calls = 0
        self._input_tokens = 0
        self._output_tokens = 0
        self._by_stage: dict[str, dict[str, Any]] = {}
        self._started_at = time.perf_counter()

        limits = httpx.Limits(max_connections=32, max_keepalive_connections=16)
        self._http = httpx.Client(
            timeout=httpx.Timeout(self.config.timeout, connect=20.0),
            verify=self.config.verify_ssl,
            limits=limits,
        )

    @classmethod
    def for_expert(
        cls,
        session_id: str | None,
        expert_id: str,
        *,
        max_retries: int = 4,
        cancel_event: threading.Event | None = None,
    ) -> "SessionLLMClient":
        """Build an LLM client resolved with per-expert override (falling back to session default)."""
        return cls(
            session_id,
            expert_id=expert_id,
            max_retries=max_retries,
            cancel_event=cancel_event,
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> SessionLLMClient:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _is_anthropic(self) -> bool:
        return "anthropic" in self.config.client_provider.lower()

    def _record_usage(self, stage: str, in_tok: int, out_tok: int, elapsed: float) -> None:
        with self._lock:
            self._calls += 1
            self._input_tokens += in_tok
            self._output_tokens += out_tok
            bucket = self._by_stage.setdefault(
                stage,
                {"calls": 0, "input_tokens": 0, "output_tokens": 0, "elapsed_s": 0.0},
            )
            bucket["calls"] += 1
            bucket["input_tokens"] += in_tok
            bucket["output_tokens"] += out_tok
            bucket["elapsed_s"] = round(bucket["elapsed_s"] + elapsed, 2)

    def _call_openai(
        self,
        *,
        system: str,
        user: str,
        temperature: float,
        max_tokens: int,
        json_mode: bool,
    ) -> tuple[str, int, int]:
        base = self.config.api_base.rstrip("/")
        url = base if base.endswith("/chat/completions") else f"{base}/chat/completions"
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self.config.api_key:
            headers["Authorization"] = f"Bearer {self.config.api_key}"
        headers.update(self.config.custom_headers)

        payload: dict[str, Any] = {
            "model": self.config.model_name,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        lower_model = self.config.model_name.lower()
        if any(tok in lower_model for tok in ("glm-5", "glm-4", "doubao")):
            payload["thinking"] = {"type": "disabled"}
        elif "qwen3" in lower_model:
            payload["enable_thinking"] = False
        if json_mode:
            payload["response_format"] = {"type": "json_object"}

        resp = self._http.post(url, headers=headers, json=payload)
        # Gracefully degrade optional extension params rejected by strict gateways
        if resp.status_code == 400 and (
            "response_format" in payload or "enable_thinking" in payload or "thinking" in payload
        ):
            payload.pop("response_format", None)
            payload.pop("enable_thinking", None)
            payload.pop("thinking", None)
            resp = self._http.post(url, headers=headers, json=payload)
        resp.raise_for_status()
        data = resp.json()
        choices = data.get("choices") or []
        if not choices:
            raise ValueError(f"LLM response has no choices: {str(data)[:240]}")
        msg = choices[0].get("message") or {}
        content = msg.get("content")
        if isinstance(content, list):
            content = "".join(
                str(part.get("text") or "") for part in content if isinstance(part, dict)
            )
        text = str(content or "").strip()
        if not text and msg.get("reasoning_content"):
            text = str(msg.get("reasoning_content") or "").strip()
        usage = data.get("usage") or {}
        return text, int(usage.get("prompt_tokens") or 0), int(usage.get("completion_tokens") or 0)

    def _call_anthropic(
        self,
        *,
        system: str,
        user: str,
        temperature: float,
        max_tokens: int,
    ) -> tuple[str, int, int]:
        base = self.config.api_base.rstrip("/")
        if base.endswith("/messages"):
            url = base
        elif base.endswith("/v1"):
            url = f"{base}/messages"
        else:
            url = f"{base}/v1/messages"
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "anthropic-version": "2023-06-01",
        }
        if self.config.api_key:
            headers["x-api-key"] = self.config.api_key
        headers.update(self.config.custom_headers)
        payload: dict[str, Any] = {
            "model": self.config.model_name,
            "system": system,
            "messages": [{"role": "user", "content": user}],
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        resp = self._http.post(url, headers=headers, json=payload)
        resp.raise_for_status()
        data = resp.json()
        blocks = data.get("content") or []
        text = "".join(
            str(b.get("text") or "") for b in blocks if isinstance(b, dict) and b.get("type") == "text"
        ).strip()
        usage = data.get("usage") or {}
        return text, int(usage.get("input_tokens") or 0), int(usage.get("output_tokens") or 0)

    def chat(
        self,
        *,
        stage: str,
        system: str,
        user: str,
        temperature: float = 0.05,
        max_tokens: int = 4096,
        json_mode: bool = False,
    ) -> str:
        if self.config.default_temperature is not None:
            temperature = self.config.default_temperature
        if self.config.default_max_tokens is not None:
            max_tokens = self.config.default_max_tokens
        last_err: Exception | None = None
        for attempt in range(self.max_retries):
            if self.cancel_event.is_set():
                raise SessionCancelledError("用户已停止本次并发建模任务。")
            t0 = time.perf_counter()
            try:
                if self._is_anthropic():
                    text, in_tok, out_tok = self._call_anthropic(
                        system=system,
                        user=user,
                        temperature=temperature,
                        max_tokens=max_tokens,
                    )
                else:
                    text, in_tok, out_tok = self._call_openai(
                        system=system,
                        user=user,
                        temperature=temperature,
                        max_tokens=max_tokens,
                        json_mode=json_mode,
                    )
                self._record_usage(stage, in_tok, out_tok, time.perf_counter() - t0)
                return text
            except httpx.HTTPStatusError as exc:
                last_err = exc
                code = exc.response.status_code
                if code in (429, 500, 502, 503, 504) and attempt + 1 < self.max_retries:
                    delay = min(18.0, (1.6 ** (attempt + 1)) + random.uniform(0.2, 0.9))
                    if self.cancel_event.wait(delay):
                        raise SessionCancelledError("用户已停止本次并发建模任务。")
                    continue
                raise
            except (httpx.TimeoutException, httpx.TransportError, ValueError) as exc:
                last_err = exc
                if attempt + 1 < self.max_retries:
                    delay = min(12.0, (1.4 ** (attempt + 1)) + random.uniform(0.1, 0.6))
                    if self.cancel_event.wait(delay):
                        raise SessionCancelledError("用户已停止本次并发建模任务。")
                    continue
                raise
        raise RuntimeError(f"LLM call failed after retries: {last_err}")

    def summary(self) -> dict[str, Any]:
        with self._lock:
            return {
                "model_name": self.config.model_name,
                "provider": self.config.client_provider,
                "llm_calls": self._calls,
                "input_tokens": self._input_tokens,
                "output_tokens": self._output_tokens,
                "elapsed_s": round(time.perf_counter() - self._started_at, 2),
                "by_stage": {k: dict(v) for k, v in self._by_stage.items()},
            }


_SUMMARY_LOCK = threading.Lock()


def merge_run_summary(workspace: Path, phase_key: str, usage: dict[str, Any]) -> dict[str, Any]:
    """Persist cumulative concurrent LLM call/token/time stats under `.modeling-state/run_summary.json`."""
    path = Path(workspace).resolve() / ".modeling-state" / "run_summary.json"
    with _SUMMARY_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        current: dict[str, Any] = {
            "model_name": usage.get("model_name") or "",
            "total_calls": 0,
            "total_input_tokens": 0,
            "total_output_tokens": 0,
            "total_elapsed_s": 0.0,
            "phases": {},
            "updated_at": time.time(),
        }
        if path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    current.update(loaded)
            except Exception:
                pass

        phases = current.setdefault("phases", {})
        phases[phase_key] = {
            "model_name": usage.get("model_name") or current.get("model_name") or "",
            "llm_calls": int(usage.get("llm_calls") or 0),
            "input_tokens": int(usage.get("input_tokens") or 0),
            "output_tokens": int(usage.get("output_tokens") or 0),
            "elapsed_s": float(usage.get("elapsed_s") or 0.0),
            "updated_at": time.time(),
        }
        current["model_name"] = usage.get("model_name") or current.get("model_name") or ""
        current["total_calls"] = sum(int(p.get("llm_calls") or 0) for p in phases.values())
        current["total_input_tokens"] = sum(int(p.get("input_tokens") or 0) for p in phases.values())
        current["total_output_tokens"] = sum(int(p.get("output_tokens") or 0) for p in phases.values())
        current["total_elapsed_s"] = round(sum(float(p.get("elapsed_s") or 0.0) for p in phases.values()), 2)
        current["updated_at"] = time.time()

        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(current, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)
        return current
