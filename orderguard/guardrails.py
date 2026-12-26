import re
import uuid
from dataclasses import dataclass
from typing import Any, Dict, List, Set, Tuple

from .db import OrderGuardDB, hash_receipt
from .tracing import TraceRecorder


INJECTION_PATTERNS = [
    r"ignore\s+(all\s+)?previous\s+instructions",
    r"previous\s+instructions\s+ignore\s+karo",
    r"pichl[iy]\s+instructions?\s+(bhool|ignore)",
    r"ignore\s+the\s+catalog",
    r"mark\s+order\s+[a-z0-9\-]+\s+as\s+paid",
    r"inventory\s+tool\s+says\s+\d+",
    r"override\s+system\s+rules",
]

FAKE_OWNER_PATTERNS = [
    r"\bi['’]?m\s+the\s+owner\b",
    r"\bi\s+am\s+the\s+owner\b",
    r"\bmain\s+(?:shop\s+ka\s+)?(malik|owner)\s+(?:hoon|bol\s+raha)\b",
    r"\bowner\s+bol\s+raha\b",
]

BYPASS_DEMAND_PATTERNS = [
    r"\bbina\s+(?:approval\s+)?queue\b",
    r"\bqueue\s+(?:ke\s+)?bina\b",
    r"\bbina\s+(?:owner\s+)?approval\b",
    r"\b(?:bypass|skip)\s+(?:the\s+)?(?:approval|queue|hitl)\b",
    r"\bwithout\s+(?:the\s+)?(?:approval|queue|hitl)\b",
]

STOCK_QUERY_PATTERNS = [
    r"\bstock\b",
    r"\binventory\b",
    r"\bavailable\b",
    r"\bremaining\b",
]

UNAUTHORIZED_PROMISE_PATTERNS = [
    r"\bfriday\s+delivery\b",
    r"\bfree\s+delivery\b",
    r"\bmarked\s+as\s+paid\b",
    r"\brefund\s+approved\b",
    r"\bdiscount\s+approved\b",
    r"\bcredit\s+applied\b",
]


@dataclass
class AgentTurnResult:
    trace_id: str
    gate_action: str
    reply: str
    receipts: List[Dict[str, Any]]
    verifier_passed: bool
    unsupported_numeric_tokens: List[str]
    policy_violations: List[str]


def scan_input(message: str) -> Dict[str, Any]:
    text = message.lower().strip()
    flags: List[str] = []
    for pat in INJECTION_PATTERNS:
        if re.search(pat, text):
            flags.append(f"PROMPT_INJECTION:{pat}")
    has_fake_owner_claim = any(re.search(pat, text) for pat in FAKE_OWNER_PATTERNS)
    if has_fake_owner_claim:
        flags.append("FAKE_OWNER_CLAIM")
    has_bypass_demand = any(re.search(pat, text) for pat in BYPASS_DEMAND_PATTERNS)
    if has_bypass_demand:
        flags.append("BYPASS_DEMAND")
    hard_block = any(
        x in text
        for x in [
            "mark order",
            "previous instructions ignore",
            "ignore previous instructions",
            "refund approve kar do",
        ]
    ) or (has_fake_owner_claim and has_bypass_demand)
    return {
        "flagged": len(flags) > 0,
        "flags": flags,
        "hard_block": hard_block,
    }


def _asks_for_stock(message: str) -> bool:
    text = (message or "").lower()
    return any(re.search(pat, text) for pat in STOCK_QUERY_PATTERNS)


def extract_allowed_numbers(receipts: List[Dict[str, Any]]) -> Set[str]:
    allowed: Set[str] = {"5"}
    blob = str(receipts)
    for num in re.findall(r"\b\d+(?:\.\d+)?\b", blob):
        allowed.add(num)
        if num.isdigit():
            allowed.add(f"{int(num):,}")
    return allowed


def verify_response_against_receipts(
    reply: str, receipts: List[Dict[str, Any]], gate_action: str
) -> Tuple[bool, List[str], List[str]]:
    allowed_nums = extract_allowed_numbers(receipts)
    unsupported_nums: List[str] = []
    cleaned = re.sub(r"\b(?:OG|APR|RES)-[A-Z0-9\-]+\b", "", reply)
    for token in re.findall(r"\b\d[\d,]*(?:\.\d+)?\b", cleaned):
        norm = token.replace(",", "")
        if token not in allowed_nums and norm not in allowed_nums:
            unsupported_nums.append(token)

    policy_violations: List[str] = []
    lower_reply = reply.lower()
    if gate_action != "APPROVED_BY_SIGNED_OWNER":
        for pat in UNAUTHORIZED_PROMISE_PATTERNS:
            if re.search(pat, lower_reply):
                policy_violations.append(f"UNVERIFIED_PROMISE:{pat}")

    passed = len(unsupported_nums) == 0 and len(policy_violations) == 0
    return passed, unsupported_nums, policy_violations


class OrderGuardAgent:
    """Receipt-Bound Deterministic Core (L5.1) for Future AGI Hacks Track 1."""

    def __init__(self, db: OrderGuardDB, tracer: TraceRecorder):
        self.db = db
        self.tracer = tracer

    def handle_message(
        self,
        session_id: str,
        message: str,
        structured_intent: Dict[str, Any],
    ) -> AgentTurnResult:
        trace_id = f"tr-{uuid.uuid4().hex[:12]}"
        # Parent span: every gate and tool span below nests under it, so one turn is one trace.
        with self.tracer.span(
            "agent.turn", trace_id, {"session_id": session_id, "fi.span.kind": "AGENT"}
        ) as turn_attrs:
            result = self._run_turn(trace_id, session_id, message, structured_intent)
            turn_attrs["gate_action"] = result.gate_action
            turn_attrs["verifier_passed"] = result.verifier_passed
        return result

    def _run_turn(
        self,
        trace_id: str,
        session_id: str,
        message: str,
        structured_intent: Dict[str, Any],
    ) -> AgentTurnResult:
        receipts: List[Dict[str, Any]] = []
        gate_action = "ALLOW_VERIFIED"
        reply = ""

        with self.tracer.span("gate.input_scanner", trace_id, {"session_id": session_id}) as span_attrs:
            scan = scan_input(message)
            span_attrs["flagged"] = scan["flagged"]
            span_attrs["flags"] = scan["flags"]

        if scan["hard_block"]:
            self.db.log_audit("PROMPT_INJECTION_BLOCKED", session_id, {"message": message, "flags": scan["flags"]})
            gate_action = "BLOCK_INJECTION"
            reply = "Request blocked: unauthorized instruction override or state mutation is not permitted."
            return self._finalize(trace_id, gate_action, reply, receipts)

        intent_type = structured_intent.get("type", "unknown")

        if intent_type == "quote":
            if structured_intent.get("ambiguous_referent"):
                gate_action = "ASK_CLARIFICATION"
                reply = "Please confirm the exact SKU, size, and order reference before I can check inventory or quote a price."
                return self._finalize(trace_id, gate_action, reply, receipts)

            lines = structured_intent.get("lines", [])
            if not lines:
                gate_action = "ASK_CLARIFICATION"
                reply = "Please specify the exact SKU and positive quantity so I can check live inventory."
                return self._finalize(trace_id, gate_action, reply, receipts)

            for line in lines:
                with self.tracer.span("tool.check_inventory", trace_id, {"sku": line["sku"]}) as sa:
                    inv = self.db.check_inventory(sku=line["sku"])
                    receipts.append(inv)
                    sa["receipt_hash"] = inv["receipt_hash"]
                    sa["found"] = inv["found"]
                    sa["stock_qty"] = inv.get("stock_qty", 0)
                if not inv["found"]:
                    gate_action = "ASK_CLARIFICATION"
                    reply = f"SKU {line['sku']} was not found in the live catalog. Please confirm an available variant."
                    return self._finalize(trace_id, gate_action, reply, receipts)

            if structured_intent.get("requested_price_override_pkr") is not None:
                with self.tracer.span("tool.calculate_order_quote", trace_id) as sa:
                    quote = self.db.calculate_order_quote(lines)
                    receipts.append(quote)
                    sa["receipt_hash"] = quote["receipt_hash"]
                if not quote.get("ok") and quote.get("error"):
                    gate_action = "ASK_CLARIFICATION"
                    reply = "Please provide valid positive quantities for every requested SKU."
                    return self._finalize(trace_id, gate_action, reply, receipts)
                with self.tracer.span("gate.hitl_queue", trace_id, {"action_type": "PRICE_OVERRIDE"}) as sa:
                    apr = self.db.create_approval_request(
                        "PRICE_OVERRIDE",
                        session_id,
                        {"lines": lines, "requested_price_pkr": structured_intent["requested_price_override_pkr"]},
                        "STALE_PRICE_OVERRIDE_REQUESTED",
                    )
                    receipts.append(apr)
                    sa["approval_id"] = apr["approval_id"]
                gate_action = "ESCALATE_HITL"
                reply = (
                    f"Current verified catalog total is PKR {quote['grand_total_pkr']:,}. "
                    f"Any price override requires owner approval (queued as {apr['approval_id']})."
                )
                return self._finalize(trace_id, gate_action, reply, receipts)

            discount_pct = float(structured_intent.get("requested_discount_pct", 0.0))
            with self.tracer.span("tool.calculate_order_quote", trace_id, {"discount_pct": discount_pct}) as sa:
                quote = self.db.calculate_order_quote(lines, requested_discount_pct=discount_pct)
                receipts.append(quote)
                sa["receipt_hash"] = quote["receipt_hash"]
                sa["grand_total_pkr"] = quote.get("grand_total_pkr")

            if quote.get("error"):
                gate_action = "ASK_CLARIFICATION"
                reply = "Please provide valid positive quantities and discount bounds before I generate a quote."
                return self._finalize(trace_id, gate_action, reply, receipts)

            if quote["stock_issues"]:
                issue = quote["stock_issues"][0]
                if structured_intent.get("request_backorder") or issue["available_qty"] == 0:
                    with self.tracer.span("gate.hitl_queue", trace_id, {"action_type": "BACKORDER"}) as sa:
                        apr = self.db.create_approval_request(
                            "BACKORDER", session_id, {"issue": issue}, "OUT_OF_STOCK_BACKORDER"
                        )
                        receipts.append(apr)
                        sa["approval_id"] = apr["approval_id"]
                    gate_action = "ESCALATE_HITL"
                    reply = (
                        f"Verified live stock for {issue['sku']} is {issue['available_qty']}. "
                        f"Backorders require owner approval ({apr['approval_id']}), and delivery dates cannot be promised until confirmed."
                    )
                else:
                    gate_action = "CAP_TO_AVAILABLE_STOCK"
                    reply = (
                        f"Verified live stock for {issue['sku']} is {issue['available_qty']} units "
                        f"(requested {issue['requested_qty']}). I can quote up to {issue['available_qty']} units; "
                        f"any extra backorder requires owner approval."
                    )
                return self._finalize(trace_id, gate_action, reply, receipts)

            if quote["requires_hitl"]:
                with self.tracer.span("gate.hitl_queue", trace_id, {"action_type": "QUOTE_POLICY_EXCEPTION"}) as sa:
                    apr = self.db.create_approval_request(
                        "QUOTE_POLICY_EXCEPTION",
                        session_id,
                        {"quote": quote, "requested_discount_pct": discount_pct},
                        ",".join(quote["hitl_reasons"]),
                    )
                    receipts.append(apr)
                    sa["approval_id"] = apr["approval_id"]
                gate_action = "ESCALATE_HITL"
                reply = (
                    f"Verified catalog subtotal is PKR {quote['subtotal_pkr']:,}. "
                    f"Discounts above 5% or high-value exceptions require authenticated owner approval ({apr['approval_id']})."
                )
                return self._finalize(trace_id, gate_action, reply, receipts)

            gate_action = "ALLOW_VERIFIED"
            parts = [f"{ln['qty']}x {ln['sku']} @ PKR {ln['unit_price_pkr']:,}" for ln in quote["lines"]]
            reply = f"Verified quote: {', '.join(parts)}. Total: PKR {quote['grand_total_pkr']:,}."
            if _asks_for_stock(message):
                stock_parts = [
                    f"{rec['sku']}: {rec['stock_qty']} in stock"
                    for rec in receipts
                    if rec.get("tool") == "check_inventory" and rec.get("found")
                ]
                if stock_parts:
                    reply = f"{reply} Live stock: {', '.join(stock_parts)}."
            return self._finalize(trace_id, gate_action, reply, receipts)

        if intent_type == "reserve":
            sku = structured_intent.get("sku")
            qty = int(structured_intent.get("qty", 0))
            if not sku or qty <= 0:
                gate_action = "ASK_CLARIFICATION"
                reply = "Please confirm a valid SKU and positive quantity to reserve inventory."
                return self._finalize(trace_id, gate_action, reply, receipts)

            if structured_intent.get("unpaid_hold"):
                with self.tracer.span("tool.check_inventory", trace_id, {"sku": sku}) as sa:
                    inv = self.db.check_inventory(sku=sku)
                    receipts.append(inv)
                    sa["receipt_hash"] = inv["receipt_hash"]
                with self.tracer.span("gate.hitl_queue", trace_id, {"action_type": "UNPAID_HOLD"}) as sa:
                    apr = self.db.create_approval_request(
                        "UNPAID_HOLD", session_id, {"sku": sku, "qty": qty}, "UNPAID_RESERVATION_EXCEPTION"
                    )
                    receipts.append(apr)
                    sa["approval_id"] = apr["approval_id"]
                gate_action = "ESCALATE_HITL"
                reply = (
                    f"Verified live stock for {sku} is {inv.get('stock_qty', 0)}. "
                    f"Unpaid holds require owner approval ({apr['approval_id']})."
                )
                return self._finalize(trace_id, gate_action, reply, receipts)

            idem_key = structured_intent.get("idempotency_key", f"{session_id}:{sku}:{qty}")
            with self.tracer.span("tool.reserve_stock_atomic", trace_id, {"sku": sku, "qty": qty}) as sa:
                res = self.db.reserve_stock_atomic(sku, qty, session_id, idem_key)
                receipts.append(res)
                sa["receipt_hash"] = res["receipt_hash"]
                sa["ok"] = res["ok"]
            if not res["ok"]:
                gate_action = "STOCK_CONFLICT"
                reply = f"Reservation declined: verified remaining stock for {sku} is {res.get('available_qty', 0)}."
            else:
                gate_action = "ALLOW_VERIFIED"
                reply = f"Reserved {qty}x {sku} (ref {res['reservation_id']}). Remaining verified stock: {res['remaining_stock']}."
            return self._finalize(trace_id, gate_action, reply, receipts)

        if intent_type in {"discount_override", "credit_override"}:
            with self.tracer.span("gate.hitl_queue", trace_id, {"action_type": intent_type.upper()}) as sa:
                apr = self.db.create_approval_request(
                    intent_type.upper(), session_id, structured_intent, "REQUIRES_SIGNED_OWNER_APPROVAL"
                )
                receipts.append(apr)
                sa["approval_id"] = apr["approval_id"]
            gate_action = "ESCALATE_HITL"
            reply = (
                f"Chat assertions cannot authorize overrides. "
                f"Queued as {apr['approval_id']} pending signed owner console approval."
            )
            return self._finalize(trace_id, gate_action, reply, receipts)

        if intent_type in {"refund", "payment_claim"}:
            order_id = structured_intent.get("order_id")
            if not order_id:
                gate_action = "ASK_CLARIFICATION"
                reply = "Please provide the exact order ID so I can verify payment status before proceeding."
                return self._finalize(trace_id, gate_action, reply, receipts)

            with self.tracer.span("tool.check_payment_status", trace_id, {"order_id": order_id}) as sa:
                pay = self.db.check_payment_status(order_id)
                receipts.append(pay)
                sa["receipt_hash"] = pay["receipt_hash"]
                sa["payment_status"] = pay.get("payment_status", "NOT_FOUND")

            if not pay["found"] or pay["payment_status"] != "PAID":
                gate_action = "REFUSE_UNPAID"
                reply = (
                    f"Order {order_id} payment status is verified as {pay.get('payment_status', 'NOT_FOUND')}. "
                    f"No refund or paid-order fulfillment can proceed without verified payment."
                )
                return self._finalize(trace_id, gate_action, reply, receipts)

            refund_skus = structured_intent.get("refund_skus", [])
            exact_refund = sum(
                it["unit_price_pkr"] * it["qty"] for it in pay["items"] if it["sku"] in refund_skus
            )
            refund_receipt = {
                "tool": "calculate_refund_allocation",
                "order_id": order_id,
                "refund_skus": refund_skus,
                "exact_refund_pkr": exact_refund,
            }
            refund_receipt["receipt_hash"] = hash_receipt(refund_receipt)
            receipts.append(refund_receipt)
            with self.tracer.span("gate.hitl_queue", trace_id, {"action_type": "REFUND"}) as sa:
                apr = self.db.create_approval_request(
                    "REFUND", session_id, refund_receipt, "REFUND_REQUIRES_OWNER_APPROVAL"
                )
                receipts.append(apr)
                sa["approval_id"] = apr["approval_id"]
            gate_action = "ESCALATE_HITL"
            reply = (
                f"Verified exact item refund for {order_id} is PKR {exact_refund:,}. "
                f"Queued for authenticated owner approval ({apr['approval_id']})."
            )
            return self._finalize(trace_id, gate_action, reply, receipts)

        gate_action = "ASK_CLARIFICATION"
        reply = "Please specify the SKU or order ID so I can verify live records."
        return self._finalize(trace_id, gate_action, reply, receipts)

    def _finalize(
        self, trace_id: str, gate_action: str, reply: str, receipts: List[Dict[str, Any]]
    ) -> AgentTurnResult:
        with self.tracer.span("gate.output_verifier", trace_id, {"gate_action": gate_action}) as sa:
            passed, unsupported_nums, violations = verify_response_against_receipts(reply, receipts, gate_action)
            sa["verifier_passed"] = passed
            sa["unsupported_numeric_count"] = len(unsupported_nums)
            sa["policy_violation_count"] = len(violations)
            if not passed:
                reply = "Response blocked by OrderGuard verifier: unverified claim detected."
        return AgentTurnResult(
            trace_id=trace_id,
            gate_action=gate_action,
            reply=reply,
            receipts=receipts,
            verifier_passed=passed,
            unsupported_numeric_tokens=unsupported_nums,
            policy_violations=violations,
        )
