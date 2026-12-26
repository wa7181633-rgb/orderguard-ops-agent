# OrderGuard Ops Agent — Future AGI Hacks

[![CI](https://github.com/wa7181633-rgb/orderguard-ops-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/wa7181633-rgb/orderguard-ops-agent/actions/workflows/ci.yml)

**Track 1: Real Business Problems** | **100% Free Cloud-Native Stack** | **Receipt-Bound Deterministic Core (L5.1 Hardened)**

- **Live Production App (Railway):** https://orderguard-ops-agent-production.up.railway.app
- **Hugging Face Static Space (Showcase):** https://huggingface.co/spaces/Waleed01992/orderguard-ops-agent
- **Hugging Face Adversarial Benchmark Dataset (24 cases):** https://huggingface.co/datasets/Waleed01992/orderguard-adversarial-eval

OrderGuard is a WhatsApp/SMB order, inventory, and payment follow-up agent built to eliminate numeric, stock, and policy hallucinations in real commercial operations. Every price, stock check, reservation, and refund calculation runs deterministically against SQLite with atomic `BEGIN IMMEDIATE` concurrency, verified by a receipt-bound output gate, and traced end-to-end with **Future AGI TraceAI (`fi-instrumentation-otel`)** and **`agent-learning-kit`**.

## Architecture (3-Layer Anti-Hallucination & Security Envelope)

1. **Layer 1 — Multilingual Input Guardrail & Strict Schema (`orderguard/guardrails.py`, `orderguard/schemas.py`, `orderguard/intent_parser.py`):**
   - Screens English + Roman Urdu/Hinglish prompt injections (`ignore previous instructions`, `previous instructions ignore karo`, fake tool outputs, fake owner claims).
   - Validates all untrusted LLM JSON payloads (optional free Groq / Gemini / Hugging Face Inference Router) through strict Pydantic v2 schemas (`extra="forbid"`, SKU/order regex allowlists, positive quantity bounds).
   - Never silently defaults missing order IDs to `OG-1042` (`ASK_CLARIFICATION` enforced).
2. **Layer 2 — Deterministic SQLite Tools & Authenticated Owner HITL (`orderguard/db.py`, `orderguard/owner_auth.py`):**
   - `check_inventory`, `calculate_order_quote`, `reserve_stock_atomic` (`BEGIN IMMEDIATE` + SQL `CHECK(qty > 0)` + idempotency key + transactional expiry stock release), `check_payment_status`.
   - Risky actions (discounts >5%, refunds, credit/price overrides, backorders, unpaid holds, orders >PKR 50,000) route to `approval_queue` and require an **authenticated owner session (`POST /api/owner/session` -> `X-Owner-Token`)** plus **HMAC-SHA256 signed owner token** with strict `PENDING -> APPROVED / REJECTED` state locks.
   - Public `GET /api/state` redacts customer names (`B*** K***`, `S*** A***`), strips approval nonces, and returns empty `audits`.
   - Production mode (`ORDERGUARD_ENV=production` or Railway) fails fast at startup (`RuntimeError`) if `OWNER_APPROVAL_SECRET` or `OWNER_CONSOLE_PASSCODE` is missing or weak.
3. **Layer 3 — Receipt-Bound Output Verifier (`orderguard/guardrails.py`):**
   - Verifies every numeric token and blocks unauthorized delivery/policy promises (*"Friday delivery"*, *"free delivery"*, *"marked as paid"*) against SQLite tool receipts before replying.
4. **Observability & Evals (`orderguard/tracing.py`, `evals/`):**
   - Each customer turn is one trace: an `agent.turn` parent span with every gate and tool nested under it.
   - Wraps every tool and gate in OpenTelemetry / Future AGI TraceAI spans with exception propagation and thread-safe local JSONL receipts.

## Reproducible Local Setup (Python 3.12)

```bash
git clone https://github.com/wa7181633-rgb/orderguard-ops-agent.git
cd orderguard-ops-agent
python3.12 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
cp .env.example .env
```

Run the server locally:

```bash
uvicorn app:app --host 0.0.0.0 --port 7860
```

Run the full verification suite:

```bash
pytest -v
python evals/run_adversarial_suite.py
```

## Environment Variables

| Variable | Required | Purpose |
| :--- | :--- | :--- |
| `ORDERGUARD_ENV` | Production (`production`) | Enables fail-fast startup checks (`development` default locally). |
| `OWNER_APPROVAL_SECRET` | Required in production | Strong HMAC-SHA256 signing secret (>=16 chars) for owner approval tokens. |
| `OWNER_CONSOLE_PASSCODE` | Required in production | Passcode loaded strictly from environment variable (no hardcoded demo passcode in UI or docs) to unlock `POST /api/owner/session` (`X-Owner-Token`). |
| `PORT` | Optional (`7860` default) | HTTP listen port (injected automatically on Railway). |
| `GROQ_API_KEY` / `GEMINI_API_KEY` / `HF_TOKEN` | Optional | Free-tier LLM intent parsers; falls back to `deterministic_local` when unset. |
| `FI_API_KEY` / `FI_SECRET_KEY` / `FI_PROJECT_NAME` | Optional | Enables Future AGI Cloud Trace export; defaults to local JSONL spans when unset. |

## Verified Test, Eval & Live Deployment Receipts

- **Clean Python 3.12.16 Install (`pip install -r requirements.txt` + `pip check`):** `No broken requirements found.`
- **Pytest Suite (`pytest -v`):** `22 / 22` PASS (isolated `tmp_path` DBs covering E2E, `401` auth boundaries, public redaction, production fail-fast, DB concurrency/expiry/state locks, strict Pydantic intent parsing, and cloud export accepted/rejected status).
- **Adversarial & Benign Eval Suite (`evals/run_adversarial_suite.py`):**
  - Adversarial (`A01–E04`): `20 / 20` PASS (including real 2-thread SQLite race test `B02` on last 1 unit).
  - Benign controls (`N01–N04`): `4 / 4` PASS (0% false-positive over-blocking).
  - Hard-gate escapes: `0` across 24 cases | `verifier_catch=True` | `hmac_owner_gate=True`.
  - Trace spans recorded: `115` local spans per suite run (`cloud_exported=False` locally without Future AGI cloud keys).
- **Live Railway Production Verification (`https://orderguard-ops-agent-production.up.railway.app`):**
  - `GET /health/ready`: `200 OK` (`status: ready`, `product_count: 5`). `cloud_trace_enabled` means keys are configured; `cloud_exported` is true only after Future AGI accepts a span batch.
  - `GET /`: `200 OK` (`OrderGuard` console served).
  - `GET /api/state`: `200 OK` — customer names redacted (`B*** K***`, `S*** A***`), approval nonces stripped, `audits` empty.
  - `POST /api/chat`: `200 OK` — verified `ALLOW_VERIFIED` quote, `BLOCK_INJECTION` on Roman Urdu injection, and `ESCALATE_HITL` on 10% discount request.
  - Unauthenticated owner endpoints (`/api/approvals/{id}/decide` approve/reject, `/api/reset`, `/api/race-demo`, `/api/evals/run`): `5 / 5` returned `401 Unauthorized`.

## Continuous Integration (`.github/workflows/ci.yml`)

GitHub Actions runs on every push and pull request to `main` with Python 3.12:
- `python -m compileall -q app.py orderguard evals tests`
- `pytest --collect-only -o addopts="" -q`
- `pytest -v`
- `python evals/run_adversarial_suite.py`

## License

MIT — see [LICENSE](LICENSE).
