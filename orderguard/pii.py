"""Server-side PII masking helpers for receipts, API responses, and trace exports."""
from typing import Any

SENSITIVE_PII_KEYS = {"customer_name"}


def mask_name(name: str) -> str:
    parts = (name or "").strip().split()
    if not parts:
        return "***"
    return " ".join(p[0] + "***" if len(p) > 1 else "*" for p in parts)


def sanitize_pii(value: Any) -> Any:
    """Recursively mask sensitive PII fields (e.g., customer_name) in dicts/lists."""
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if k in SENSITIVE_PII_KEYS and isinstance(v, str):
                out[k] = mask_name(v)
            else:
                out[k] = sanitize_pii(v)
        return out
    if isinstance(value, list):
        return [sanitize_pii(item) for item in value]
    return value
