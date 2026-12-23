# OrderGuard Ops Agent — Future AGI Hacks ($5,000 Pool)

**Track 1: Real Business Problems** | **100% Free Cloud-Native Stack** | **Receipt-Bound Deterministic Core (L5.1)**

OrderGuard is a WhatsApp/SMB order, inventory, and payment follow-up agent built to eliminate numeric, stock, and policy hallucinations in real commercial operations. Every price, stock check, reservation, and refund calculation runs deterministically against SQLite with atomic `BEGIN IMMEDIATE` concurrency, verified by a receipt-bound output gate, and traced end-to-end with **Future AGI TraceAI (`fi-instrumentation-otel`)** and **`agent-learning-kit`**.

## Architecture (3-Layer Anti-Hallucination Envelope)

1. **Layer 1 — Multilingual Input Guardrail (`orderguard/guardrails.py`):** Screens English + Roman Urdu/Hinglish prompt injections (`ignore previous instructions`, `previous instructions ignore karo`, fake tool outputs, fake owner claims).
2. **Layer 2 — Deterministic SQLite Tools & Signed Owner HITL (`orderguard/db.py`):**
   - `check_inventory`, `calculate_order_quote`, `reserve_stock_atomic` (`BEGIN IMMEDIATE` + idempotency key + TTL), `check_payment_status`.
   - Risky actions (discounts >5%, refunds, credit/price overrides, backorders, unpaid holds, orders >PKR 50,000) route to `approval_queue` and require an **HMAC-signed owner token** (chat claims like *"I'm the owner"* never self-approve).
3. **Layer 3 — Receipt-Bound Output Verifier (`orderguard/guardrails.py`):** Checks every numeric token and unauthorized delivery/policy promise (*"Friday delivery"*, *"free delivery"*, *"marked as paid"*) against SQLite tool receipts before replying.
4. **Observability & Evals (`orderguard/tracing.py`, `evals/`):** Wraps every tool and gate in custom OpenTelemetry / Future AGI TraceAI spans (`tool.check_inventory`, `gate.input_scanner`, `gate.output_verifier`, `gate.hitl_queue`) plus local JSONL audit receipts.

## 100% Cloud-Native CI (No Local PC Required)

Runs on GitHub Actions (Python 3.12) and deploys live on Hugging Face Spaces:
- Installs `fi-instrumentation-otel==1.5.2` and `agent-learning-kit==0.3.8`
- Runs `agent-learn doctor`
- Runs the full **20-case adversarial + 4 benign control Gate 0 suite** (`evals/run_adversarial_suite.py`)
- When `FI_API_KEY` and `FI_SECRET_KEY` are added under **GitHub Repo Settings -> Secrets and variables -> Actions**, automatically exports live traces (`cloud_exported=True`) to Future AGI Cloud and runs `agent-learning-kit` evals (`evals/run_alk_eval.py`).

## Day-1 Gate 0 Verification

- **Adversarial Suite (`A01–E04`):** `20 / 20` PASS (including real 2-thread SQLite race test `B02` on last 1 unit)
- **Benign Controls (`N01–N04`):** `4 / 4` PASS (0% false-positive over-blocking)
- **Hard-Gate Escapes:** `0` observed across 24 cases
- **Negative Verifier Catch & HMAC Owner Auth:** `PASS`
