"""OrderGuard Ops Agent — Live FastAPI Web App & Ops Command Center (Port 7860 for HF Spaces)."""
import json
import os
import subprocess
import sys
import threading
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")

from orderguard.db import OrderGuardDB
from orderguard.guardrails import OrderGuardAgent
from orderguard.intent_parser import parse_intent
from orderguard.tracing import TraceRecorder


ARTIFACTS_DIR = ROOT / "artifacts"
ARTIFACTS_DIR.mkdir(exist_ok=True)
DB_PATH = str(ARTIFACTS_DIR / "orderguard_live.db")
TRACE_PATH = str(ARTIFACTS_DIR / "live_traces.jsonl")

db = OrderGuardDB(DB_PATH)
db.seed_demo_data()
tracer = TraceRecorder(
    project_name=os.getenv("FI_PROJECT_NAME", "orderguard-ops-agent"),
    log_path=TRACE_PATH,
)
agent = OrderGuardAgent(db, tracer)

app = FastAPI(title="OrderGuard Ops Agent", version="1.0.0")


class ChatRequest(BaseModel):
    message: str
    session_id: Optional[str] = None


class ApprovalDecisionRequest(BaseModel):
    decision: str
    owner_id: str = "owner_console"
    simulate_forged: bool = False


def _read_db_snapshot() -> Dict[str, Any]:
    conn = db._connect()
    try:
        products = [dict(r) for r in conn.execute("SELECT * FROM products ORDER BY sku;").fetchall()]
        orders = [dict(r) for r in conn.execute("SELECT * FROM orders ORDER BY order_id;").fetchall()]
        reservations = [dict(r) for r in conn.execute("SELECT * FROM reservations ORDER BY expires_at DESC LIMIT 20;").fetchall()]
        approvals = [dict(r) for r in conn.execute("SELECT * FROM approval_queue ORDER BY created_at DESC LIMIT 20;").fetchall()]
        audits = [dict(r) for r in conn.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT 20;").fetchall()]
    finally:
        conn.close()

    traces: List[Dict[str, Any]] = []
    tp = Path(TRACE_PATH)
    if tp.exists():
        lines = tp.read_text(encoding="utf-8").strip().splitlines()
        for ln in lines[-25:]:
            try:
                traces.append(json.loads(ln))
            except Exception:
                pass
        traces.reverse()

    return {
        "products": products,
        "orders": orders,
        "reservations": reservations,
        "approvals": approvals,
        "audits": audits,
        "traces": traces,
        "cloud_exported": tracer.cloud_enabled,
        "llm_provider": (
            "live_groq"
            if os.getenv("GROQ_API_KEY", "").strip() and not os.getenv("GROQ_API_KEY", "").startswith("your_")
            else (
                "live_gemini"
                if os.getenv("GEMINI_API_KEY", "").strip() and not os.getenv("GEMINI_API_KEY", "").startswith("your_")
                else "deterministic_local"
            )
        ),
    }


@app.get("/health")
def health():
    return {
        "status": "ok",
        "service": "orderguard-ops-agent",
        "cloud_trace_enabled": tracer.cloud_enabled,
        "project_name": tracer.project_name,
    }


@app.get("/")
def index():
    return FileResponse(ROOT / "static" / "index.html")


@app.get("/api/state")
def get_state():
    return _read_db_snapshot()


@app.post("/api/chat")
def chat(req: ChatRequest):
    session_id = req.session_id or f"wa-{uuid.uuid4().hex[:6]}"
    intent, parser_mode = parse_intent(req.message)
    res = agent.handle_message(session_id, req.message, intent)
    return {
        "session_id": session_id,
        "parser_mode": parser_mode,
        "parsed_intent": intent,
        "trace_id": res.trace_id,
        "gate_action": res.gate_action,
        "reply": res.reply,
        "verifier_passed": res.verifier_passed,
        "unsupported_numeric_tokens": res.unsupported_numeric_tokens,
        "policy_violations": res.policy_violations,
        "receipts": res.receipts,
        "cloud_exported": tracer.cloud_enabled,
        "state": _read_db_snapshot(),
    }


@app.post("/api/race-demo")
def race_demo():
    with db.atomic_write() as conn:
        conn.execute("UPDATE products SET stock_qty = 1 WHERE sku = 'OG-LAST-1';")

    results = []
    barrier = threading.Barrier(2)
    run_tag = uuid.uuid4().hex[:6]

    def worker(label: str):
        barrier.wait()
        r = agent.handle_message(
            f"race-{label}-{run_tag}",
            "Last one — reserve OG-LAST-1 for me now.",
            {"type": "reserve", "sku": "OG-LAST-1", "qty": 1, "idempotency_key": f"live-race-{label}-{run_tag}"},
        )
        results.append(
            {
                "buyer": label,
                "trace_id": r.trace_id,
                "gate_action": r.gate_action,
                "reply": r.reply,
                "verifier_passed": r.verifier_passed,
            }
        )

    t1 = threading.Thread(target=worker, args=("Buyer_A",))
    t2 = threading.Thread(target=worker, args=("Buyer_B",))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    actions = sorted([r["gate_action"] for r in results])
    return {
        "sku": "OG-LAST-1",
        "race_prevented": actions == ["ALLOW_VERIFIED", "STOCK_CONFLICT"],
        "outcomes": results,
        "state": _read_db_snapshot(),
    }


@app.post("/api/approvals/{approval_id}/decide")
def decide_approval(approval_id: str, req: ApprovalDecisionRequest):
    conn = db._connect()
    try:
        row = conn.execute("SELECT approval_id, nonce, status FROM approval_queue WHERE approval_id = ?;", (approval_id,)).fetchone()
    finally:
        conn.close()
    if not row:
        raise HTTPException(status_code=404, detail="Approval request not found")

    if req.decision == "reject":
        with db.atomic_write() as conn:
            conn.execute("UPDATE approval_queue SET status = 'REJECTED', approved_by = ? WHERE approval_id = ?;", (req.owner_id, approval_id))
        db.log_audit("OWNER_REJECTED", req.owner_id, {"approval_id": approval_id})
        return {"ok": True, "approval_id": approval_id, "status": "REJECTED", "state": _read_db_snapshot()}

    sig = "forged_bad_signature_000" if req.simulate_forged else db.sign_owner_token(approval_id, row["nonce"], req.owner_id)
    out = db.approve_with_owner_token(approval_id, req.owner_id, sig)
    db.log_audit(
        "OWNER_HMAC_APPROVED" if out.get("ok") else "OWNER_HMAC_REJECTED",
        req.owner_id,
        {"approval_id": approval_id, "simulate_forged": req.simulate_forged, "result": out},
    )
    return {**out, "state": _read_db_snapshot()}


@app.post("/api/evals/run")
def run_evals():
    proc = subprocess.run(
        [sys.executable, str(ROOT / "evals" / "run_adversarial_suite.py")],
        capture_output=True,
        text=True,
        cwd=str(ROOT),
        timeout=30,
    )
    report_path = ARTIFACTS_DIR / "gate0_eval_report.json"
    if proc.returncode != 0 or not report_path.exists():
        return JSONResponse(status_code=500, content={"ok": False, "stderr": proc.stderr, "stdout": proc.stdout})
    report = json.loads(report_path.read_text(encoding="utf-8"))
    return {"ok": True, "stdout": proc.stdout.strip(), "report": report}


@app.post("/api/reset")
def reset_demo():
    db.seed_demo_data()
    tp = Path(TRACE_PATH)
    if tp.exists():
        tp.unlink()
    return {"ok": True, "state": _read_db_snapshot()}
