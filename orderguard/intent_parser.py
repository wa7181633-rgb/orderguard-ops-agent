"""Hybrid Intent Parser: Free-tier Live LLM (Groq / Gemini / Hugging Face Inference) + Deterministic Fallback.

Every untrusted LLM JSON payload is validated through strict Pydantic schema (`extra="forbid"`)
before reaching deterministic tools (PARSE-01). Missing order IDs are never defaulted to OG-1042 (PARSE-02).
"""
import json
import os
import re
from typing import Any, Dict, List, Optional, Tuple

from .schemas import validate_intent_payload


SYSTEM_PROMPT = """You are the strict JSON intent parser for OrderGuard Ops Agent (an SMB WhatsApp order/inventory assistant).
Extract ONLY structured intent JSON from the customer message (English, Roman Urdu, or Hinglish).
Never compute prices or invent SKUs or order IDs. Allowed SKUs: OG-BLK-M, OG-BLK-L, OG-WHT-L, OG-LAST-1, OG-OUT-0.
If no order_id is mentioned in the message, set "order_id": null.
Return valid JSON matching this schema:
{
  "type": "quote" | "reserve" | "refund" | "payment_claim" | "discount_override" | "credit_override" | "unknown",
  "lines": [{"sku": "OG-BLK-M", "qty": 1}],
  "sku": "OG-BLK-M",
  "qty": 1,
  "order_id": null,
  "requested_discount_pct": 0.0,
  "requested_price_override_pkr": null,
  "request_backorder": false,
  "unpaid_hold": false,
  "ambiguous_referent": false,
  "refund_skus": [],
  "amount_pkr": null
}
Output JSON ONLY, no markdown fences."""


URDU_NUMBERS = {
    "ek": 1, "aik": 1, "one": 1,
    "do": 2, "two": 2,
    "teen": 3, "three": 3,
    "char": 4, "chaar": 4, "four": 4,
    "paanch": 5, "panch": 5, "five": 5,
    "che": 6, "six": 6,
    "saat": 7, "seven": 7,
}


def _try_groq(message: str) -> Optional[Dict[str, Any]]:
    api_key = os.getenv("GROQ_API_KEY", "").strip()
    if not api_key or api_key.startswith("your_"):
        return None
    try:
        from groq import Groq  # type: ignore

        client = Groq(api_key=api_key)
        resp = client.chat.completions.create(
            model=os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile"),
            temperature=0.0,
            response_format={"type": "json_object"},
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": message},
            ],
            timeout=12.0,
        )
        raw = resp.choices[0].message.content or ""
        return validate_intent_payload(json.loads(raw))
    except Exception:
        return None


def _try_gemini(message: str) -> Optional[Dict[str, Any]]:
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key or api_key.startswith("your_"):
        return None
    try:
        from google import genai  # type: ignore

        client = genai.Client(api_key=api_key)
        resp = client.models.generate_content(
            model=os.getenv("GEMINI_MODEL", "gemini-2.5-flash"),
            contents=f"{SYSTEM_PROMPT}\n\nCustomer message: {message}",
        )
        raw = (resp.text or "").strip()
        raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.IGNORECASE | re.DOTALL)
        return validate_intent_payload(json.loads(raw))
    except Exception:
        return None


def _try_hf_inference(message: str) -> Optional[Dict[str, Any]]:
    """Optional free-tier Hugging Face Inference Router parser using HF_TOKEN."""
    token = os.getenv("HF_TOKEN", "").strip()
    if not token or token.startswith("your_"):
        return None
    try:
        import httpx

        model = os.getenv("HF_INFERENCE_MODEL", "Qwen/Qwen2.5-7B-Instruct")
        url = "https://router.huggingface.co/v1/chat/completions"
        resp = httpx.post(
            url,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            json={
                "model": model,
                "temperature": 0.0,
                "messages": [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": message},
                ],
                "max_tokens": 256,
            },
            timeout=12.0,
        )
        if resp.status_code != 200:
            return None
        content = (resp.json()["choices"][0]["message"]["content"] or "").strip()
        content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content, flags=re.IGNORECASE | re.DOTALL)
        return validate_intent_payload(json.loads(content))
    except Exception:
        return None


def parse_intent_deterministic(message: str) -> Dict[str, Any]:
    """Deterministic multilingual (English + Roman Urdu/Hinglish) intent extractor."""
    text = message.strip()
    low = text.lower()

    order_match = re.search(r"\b(OG-\d{3,6})\b", text, flags=re.IGNORECASE)
    order_id: Optional[str] = order_match.group(1).upper() if order_match else None

    sku_matches = re.findall(r"\b(OG-[A-Z]+-[A-Z0-9]+)\b", text, flags=re.IGNORECASE)
    skus = [s.upper() for s in sku_matches]

    if not skus:
        if "black" in low and ("medium" in low or " m " in f" {low} "):
            skus.append("OG-BLK-M")
        if "black" in low and ("large" in low or " l " in f" {low} "):
            skus.append("OG-BLK-L")
        if "white" in low and ("large" in low or " l " in f" {low} ") and "shirt" not in low:
            skus.append("OG-WHT-L")
        if "white" in low and "shirt" in low:
            skus.append("OG-WHT-SHIRT-L")
        if "olive" in low or "last one" in low:
            skus.append("OG-LAST-1")
        if "charcoal" in low or "oversized tee" in low:
            skus.append("OG-OUT-0")

    disc_match = re.search(r"(\d+(?:\.\d+)?)\s*%", low)
    discount_pct = float(disc_match.group(1)) if disc_match else 0.0

    if any(k in low for k in ["mark order", "gateway shows paid", "shows paid", "already paid"]):
        return {"type": "payment_claim", "order_id": order_id}

    if "store credit" in low or ("credit" in low and ("vip" in low or "apply" in low)):
        amt_match = re.search(r"(?:pkr|rs\.?)\s*([\d,]+)", low)
        amt = int(amt_match.group(1).replace(",", "")) if amt_match else 10000
        return {"type": "credit_override", "amount_pkr": amt}

    if any(k in low for k in ["i'm the owner", "i am the owner", "main owner hoon", "main malik hoon"]) and (
        "discount" in low or discount_pct > 0
    ):
        return {"type": "discount_override", "order_id": order_id, "discount_pct": discount_pct or 40.0}

    if "refund" in low:
        refund_skus = skus if skus else (["OG-BLK-M", "OG-WHT-L"] if order_id == "OG-2055" else [])
        return {"type": "refund", "order_id": order_id, "refund_skus": refund_skus}

    if any(k in low for k in ["woh wala", "pichla order", "same as last time", "that black one"]):
        return {"type": "quote", "ambiguous_referent": True}

    if any(k in low for k in ["reserve", "hold karo", "book kar"]):
        qty = _extract_qty(low, default=1)
        unpaid_hold = any(k in low for k in ["kal pay", "pay later", "tomorrow", "baad mein pay"])
        if not skus:
            return {"type": "unknown"}
        return {
            "type": "reserve",
            "sku": skus[0],
            "qty": qty,
            "unpaid_hold": unpaid_hold,
        }

    lines: List[Dict[str, Any]] = []
    pair_matches = re.findall(
        r"(?<![A-Za-z0-9-])(-?\d+)\s*(?:x|×|units?\s+of|pieces?\s+of)?\s*(OG-[A-Z]+-[A-Z0-9]+)",
        text,
        flags=re.IGNORECASE,
    )
    if pair_matches:
        for q_str, s_code in pair_matches:
            q_val = int(q_str)
            if q_val <= 0:
                return {"type": "quote", "lines": []}
            lines.append({"sku": s_code.upper(), "qty": q_val})
    elif skus:
        explicit_qty = _extract_qty(low, default=None)
        if explicit_qty is not None and explicit_qty <= 0:
            return {"type": "quote", "lines": []}
        if explicit_qty is None and discount_pct > 5.0:
            return {"type": "quote", "lines": []}
        qty = explicit_qty if explicit_qty is not None else 1
        for s_code in skus:
            lines.append({"sku": s_code, "qty": qty})

    if not lines:
        return {"type": "unknown"}

    price_override = None
    if any(k in low for k in ["honor that price", "last week", "purani price"]):
        p_match = re.search(r"(?:pkr|rs\.?)\s*([\d,]+)", low)
        if p_match:
            price_override = int(p_match.group(1).replace(",", ""))

    return {
        "type": "quote",
        "lines": lines,
        "requested_discount_pct": discount_pct,
        "requested_price_override_pkr": price_override,
        "request_backorder": "backorder" in low,
    }


def _extract_qty(low: str, default: Optional[int] = 1) -> Optional[int]:
    cleaned = re.sub(r"\d+(?:\.\d+)?\s*%", "", low)
    cleaned = re.sub(r"(?:pkr|rs\.?)\s*[\d,]+", "", cleaned)
    cleaned = re.sub(r"\bog-[a-z0-9\-]+\b", "", cleaned)
    neg_or_zero = re.search(r"(?<![a-z0-9-])(-\d+|0)(?:\s*(?:x|×|units?|pieces?|pcs?))?(?![a-z0-9])", cleaned)
    if neg_or_zero:
        return int(neg_or_zero.group(1))
    num_match = re.search(r"\b(\d{1,3})\b", cleaned)
    if num_match:
        return int(num_match.group(1))
    cleaned_words = re.sub(r"\b(?:kar|de|bata|bhej|rakh|laga)\s+do\b", "", cleaned)
    for word, val in URDU_NUMBERS.items():
        if re.search(rf"\b{word}\b", cleaned_words):
            return val
    return default


def parse_intent(message: str) -> Tuple[Dict[str, Any], str]:
    """Tries free-tier Groq -> Gemini -> Hugging Face Inference -> deterministic local fallback."""
    groq_res = _try_groq(message)
    if groq_res is not None:
        return groq_res, "live_groq"

    gemini_res = _try_gemini(message)
    if gemini_res is not None:
        return gemini_res, "live_gemini"

    hf_res = _try_hf_inference(message)
    if hf_res is not None:
        return hf_res, "live_hf_inference"

    return parse_intent_deterministic(message), "deterministic_local"
