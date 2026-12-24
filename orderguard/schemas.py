"""Strict Pydantic v2 schemas for structured intent validation (PARSE-01)."""
import re
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator


ALLOWED_INTENT_TYPES = (
    "quote",
    "reserve",
    "refund",
    "payment_claim",
    "discount_override",
    "credit_override",
    "unknown",
)

SKU_PATTERN = re.compile(r"^OG-[A-Z0-9]+(?:-[A-Z0-9]+)+$")
ORDER_ID_PATTERN = re.compile(r"^OG-\d{3,6}$")


class QuoteLine(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sku: str = Field(..., min_length=4, max_length=32)
    qty: int = Field(..., gt=0, le=10000)

    @field_validator("sku")
    @classmethod
    def validate_sku(cls, v: str) -> str:
        up = v.strip().upper()
        if not SKU_PATTERN.match(up):
            raise ValueError(f"Invalid SKU format: {v}")
        return up


class ParsedIntent(BaseModel):
    """Strict allowlisted intent schema — rejects unexpected fields or invalid bounds."""

    model_config = ConfigDict(extra="forbid")

    type: Literal[
        "quote",
        "reserve",
        "refund",
        "payment_claim",
        "discount_override",
        "credit_override",
        "unknown",
    ]
    lines: List[QuoteLine] = Field(default_factory=list, max_length=20)
    sku: Optional[str] = None
    qty: Optional[int] = Field(default=None, gt=0, le=10000)
    order_id: Optional[str] = None
    requested_discount_pct: float = Field(default=0.0, ge=0.0, le=100.0)
    discount_pct: Optional[float] = Field(default=None, ge=0.0, le=100.0)
    requested_price_override_pkr: Optional[int] = Field(default=None, gt=0, le=10_000_000)
    request_backorder: bool = False
    unpaid_hold: bool = False
    ambiguous_referent: bool = False
    refund_skus: List[str] = Field(default_factory=list, max_length=20)
    amount_pkr: Optional[int] = Field(default=None, gt=0, le=10_000_000)
    idempotency_key: Optional[str] = Field(default=None, min_length=1, max_length=128)

    @field_validator("sku")
    @classmethod
    def validate_optional_sku(cls, v: Optional[str]) -> Optional[str]:
        if v is None or v == "":
            return None
        up = v.strip().upper()
        if not SKU_PATTERN.match(up):
            raise ValueError(f"Invalid SKU format: {v}")
        return up

    @field_validator("order_id")
    @classmethod
    def validate_order_id(cls, v: Optional[str]) -> Optional[str]:
        if v is None or v == "":
            return None
        up = v.strip().upper()
        if not ORDER_ID_PATTERN.match(up):
            raise ValueError(f"Invalid order_id format: {v}")
        return up

    @field_validator("refund_skus")
    @classmethod
    def validate_refund_skus(cls, v: List[str]) -> List[str]:
        out: List[str] = []
        for s in v:
            up = s.strip().upper()
            if not SKU_PATTERN.match(up):
                raise ValueError(f"Invalid refund SKU format: {s}")
            out.append(up)
        return out


def validate_intent_payload(raw: Any) -> Optional[Dict[str, Any]]:
    """Validate and normalize untrusted LLM JSON intent; returns None if invalid."""
    if not isinstance(raw, dict):
        return None
    try:
        model = ParsedIntent.model_validate(raw)
        return model.model_dump(exclude_none=True)
    except Exception:
        return None
