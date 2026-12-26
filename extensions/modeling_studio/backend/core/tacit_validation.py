"""Domain-agnostic anti-cheat & de-contextualization validator for tacit experience cards."""

from __future__ import annotations

import json
import re
from typing import Any

_CREDIT_CODE_RE = re.compile(r"\b[0-9A-HJ-NPQRTUWXY]{2}\d{6}[0-9A-HJ-NPQRTUWXY]{10}\b")
_CN_PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_SPECIFIC_CASE_AMOUNT_RE = re.compile(r"(?:客户|企业|单笔|案例|订单).{0,12}\d+(?:\.\d+)?\s*(?:万元|亿元|元|吨)")


def validate_card_decontextualization(
    card: dict[str, Any],
    *,
    forbidden_case_tokens: list[str] | None = None,
    allowed_object_keys: set[str] | None = None,
) -> dict[str, Any]:
    """Validate that an experience card captures reusable domain rules without case leaks."""
    violations: list[str] = []
    if not isinstance(card, dict):
        return {"passed": False, "violations": ["CARD_NOT_DICT"]}

    for req in ("card_id", "title", "scope"):
        if not str(card.get(req) or "").strip():
            violations.append(f"MISSING_CARD_FIELD:{req}")

    body = str(card.get("body") or card.get("rationale") or "").strip()
    obj_patches = card.get("object_patches") or []
    rel_patches = card.get("relation_patches") or []
    if not body and not obj_patches and not rel_patches:
        violations.append("EMPTY_CONTENT")

    inspect_blob = json.dumps(
        {
            "title": card.get("title"),
            "scope": card.get("scope"),
            "body": body,
            "object_patches": obj_patches,
            "relation_patches": rel_patches,
        },
        ensure_ascii=False,
    )

    if _CREDIT_CODE_RE.search(inspect_blob):
        violations.append("SENSITIVE_IDENTIFIER:unified_credit_code")
    if _CN_PHONE_RE.search(inspect_blob):
        violations.append("SENSITIVE_IDENTIFIER:phone_number")

    for tok in forbidden_case_tokens or []:
        t = str(tok or "").strip()
        if t and t in inspect_blob:
            violations.append(f"ANTICHEAT_CASE_LEAK:{t}")

    if allowed_object_keys:
        for p in obj_patches:
            if not isinstance(p, dict):
                violations.append("MALFORMED_OBJECT_PATCH")
                continue
            key = str(p.get("object_key") or "").strip()
            if key and key not in allowed_object_keys:
                violations.append(f"UNKNOWN_OBJECT_KEY:{key}")

    return {
        "passed": len(violations) == 0,
        "violations": violations,
    }
