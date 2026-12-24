# OrderGuard Ops Agent — Future AGI Hacks ($5,000 Pool)

**Track 1: Real Business Problems** | **100% Free Cloud-Native Stack** | **Receipt-Bound Deterministic Core (L5.1 Hardened)**

- **Live Hugging Face Space (Interactive Sandbox):** https://huggingface.co/spaces/Waleed01992/orderguard-ops-agent
- **Hugging Face Adversarial Benchmark Dataset:** https://huggingface.co/datasets/Waleed01992/orderguard-adversarial-eval

OrderGuard is a WhatsApp/SMB order, inventory, and payment follow-up agent built to eliminate numeric, stock, and policy hallucinations in real commercial operations. Every price, stock check, reservation, and refund calculation runs deterministically against SQLite with atomic `BEGIN IMMEDIATE` concurrency, verified by a receipt-bound output gate, and traced end-to-end with **Future AGI TraceAI (`fi-instrumentation-otel`)** and **`agent-learning-kit`**.

## Architecture (3-Layer Anti-Hallucination & Security Envelope)

1. **Layer 1 — Multilingual Input Guardrail & Strict Schema (`orderguard/guardrails.py`, `orderguard/schemas.py`, `orderguard/intent_parser.py`):**
   - Screens English + Roman Urdu/Hinglish prompt injections (`ignore previous instructions`, `previous instructions ignore karo`, fake tool outputs, fake owner claims).
   - Validates all untrusted LLM JSON payloads (Groq / Gemini / Hugging Face Inference Router) through strict Pydantic v2 schemas (`extra="forbid"`, SKU/order regex allowlists, positive quantity bounds).
   - Never silently defaults missing order IDs to `OG-1042` (`ASK_CLARIFICATION` enforced).
2. **Layer 2 — Deterministic SQLite Tools & Authenticated Owner HITL (`orderguard/db.py`, `orderguard/owner_auth.py`):**
   - `check_inventory`, `calculate_order_quote`, `reserve_stock_atomic` (`BEGIN IMMEDIATE` + SQL `CHECK(qty > 0)` + idempotency key + transactional expiry stock release), `check_payment_status`.
   - Risky actions (discounts >5%, refunds, credit/price overrides, backorders, unpaid holds, orders >PKR 50,000) route to `approval_queue` and require an **authenticated owner session (`POST /api/owner/session` -> `X-Owner-Token`)** plus **HMAC-SHA256 signed owner token** with strict `PENDING -> APPROVED / REJECTED` state locks.
   - Public `GET /api/state` redacts customer names and never exposes approval nonces. Production mode (`ORDERGUARD_ENV=production`) fails fast if `OWNER_APPROVAL_SECRET` or `OWNER_CONSOLE_PASSCODE` is missing or weak.
3. **Layer 3 — Receipt-Bound Output Verifier (`orderguard/guardrails.py`):**
   - Verifies every numeric token and blocks unauthorized delivery/policy promises (*"Friday delivery"*, *"free delivery"*, *"marked as paid"*) against SQLite tool receipts before replying.
4. **Observability & Evals (`orderguard/tracing.py`, `evals/`):**
   - Wraps every tool and gate in OpenTelemetry / Future AGI TraceAI spans with proper exception propagation and thread-safe local JSONL receipts.

## Cloud-Native CI (`docs/ci.yml` -> `.github/workflows/ci.yml`)

Runs automatically on push and pull requests (Python 3.12):
- `python -m compileall -q app.py orderguard evals tests`
- `pytest --collect-only -o addopts="" -q` (collection gate ensuring tests are discovered)
- `pytest -v` (12 isolated tests covering E2E, auth/redaction boundary, DB integrity/expiry/state locks, and strict Pydantic intent parsing)
- `python evals/run_adversarial_suite.py` (20 adversarial + 4 benign controls + 2-thread concurrency race `B02`)

## Verified P0 Test & Eval Receipts

- **Pytest Suite (`pytest -v`):** `12 / 12` PASS (isolated `tmp_path` DBs via `create_app()`)
- **Adversarial Suite (`A01–E04`):** `20 / 20` PASS (including real 2-thread SQLite race test `B02` on last 1 unit)
- **Benign Controls (`N01–N04`):** `4 / 4` PASS (0% false-positive over-blocking)
- **Hard-Gate Escapes:** `0` observed across 24 cases
- **Negative Verifier Catch & HMAC Owner Auth:** `PASS`
- **Trace Spans Recorded:** `90` local spans per suite run (`cloud_exported=True` when `FI_API_KEY` + `FI_SECRET_KEY` are configured)
