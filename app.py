"""OrderGuard Ops Agent — Hardened FastAPI Web App & Ops Command Center (P0)."""
import json
import os
import subprocess
import sys
import threading
import uuid
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")

from orderguard.db import OrderGuardDB
from orderguard.guardrails import OrderGuardAgent
from orderguard.intent_parser import parse_intent
from orderguard.owner_auth import OwnerAuthManager
from orderguard.tracing import TraceRecorder


class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=2000)
    session_id: Optional[str] = Field(default=None, max_length=64)


class OwnerLoginRequest(BaseModel):
    owner_id: str = Field(default="owner_console", min_length=1, max_length=64)
    passcode: str = Field(..., min_length=1, max_length=128)


class ApprovalDecisionRequest(BaseModel):
    decision: Literal["approve", "reject"]
    simulate_forged: bool = False


def _mask_name(name: str) -> str:
    parts = (name or "").strip().split()
    if not parts:
        return "***"
    return " ".join(p[0] + "***" if len(p) > 1 else "*" for p in parts)


def _detect_llm_provider() -> str:
    if os.getenv("GROQ_API_KEY", "").strip() and not os.getenv("GROQ_API_KEY", "").startswith("your_"):
        return "live_groq"
    if os.getenv("GEMINI_API_KEY", "").strip() and not os.getenv("GEMINI_API_KEY", "").startswith("your_"):
        return "live_gemini"
    if os.getenv("HF_TOKEN", "").strip() and not os.getenv("HF_TOKEN", "").startswith("your_"):
        return "live_hf_inference"
    return "deterministic_local"


def create_app(
    db_path: Optional[str] = None,
    trace_path: Optional[str] = None,
    owner_secret: Optional[str] = None,
    owner_passcode: Optional[str] = None,
    seed_if_empty: bool = True,
) -> FastAPI:
    """Factory creating an isolated, P0-hardened OrderGuard FastAPI application."""
    artifacts_dir = ROOT / "artifacts"
    artifacts_dir.mkdir(exist_ok=True)
    resolved_db_path = db_path or str(artifacts_dir / "orderguard_live.db")
    resolved_trace_path = trace_path or str(artifacts_dir / "live_traces.jsonl")

    auth_mgr = OwnerAuthManager(signing_secret=owner_secret, owner_passcode=owner_passcode)
    db = OrderGuardDB(resolved_db_path, owner_secret=auth_mgr.signing_secret)
    if seed_if_empty:
        db.seed_demo_data_if_empty()

    tracer = TraceRecorder(
        project_name=os.getenv("FI_PROJECT_NAME", "orderguard-ops-agent"),
        log_path=resolved_trace_path,
    )
    agent = OrderGuardAgent(db, tracer)

    application = FastAPI(title="OrderGuard Ops Agent", version="1.1.0")
    application.state.db = db
    application.state.tracer = tracer
    application.state.agent = agent
    application.state.auth_mgr = auth_mgr

    def require_owner(x_owner_token: Optional[str] = Header(default=None)) -> str:
        owner_id = auth_mgr.verify_session_token(x_owner_token)
        if not owner_id:
            raise HTTPException(status_code=401, detail="Owner authentication required")
        return owner_id

    def _read_db_snapshot(include_sensitive: bool = False) -> Dict[str, Any]:
        conn = db._connect()
        try:
            products = [dict(r) for r in conn.execute("SELECT * FROM products ORDER BY sku;").fetchall()]
            raw_orders = [dict(r) for r in conn.execute("SELECT * FROM orders ORDER BY order_id;").fetchall()]
            orders = []
            for o in raw_orders:
                orders.append(
                    {
                        "order_id": o["order_id"],
                        "customer_name": o["customer_name"] if include_sensitive else _mask_name(o["customer_name"]),
                        "total_pkr": o["total_pkr"],
                        "payment_status": o["payment_status"],
                        "refund_eligible": o["refund_eligible"],
                    }
                )
            reservations = [
                {
                    "reservation_id": r["reservation_id"],
                    "sku": r["sku"],
                    "qty": r["qty"],
                    "status": r["status"],
                    "expires_at": r["expires_at"],
                }
                for r in conn.execute("SELECT * FROM reservations ORDER BY expires_at DESC LIMIT 20;").fetchall()
            ]
            approvals = [
                {
                    "approval_id": a["approval_id"],
                    "action_type": a["action_type"],
                    "reason": a["reason"],
                    "status": a["status"],
                    "approved_by": a["approved_by"],
                    "created_at": a["created_at"],
                }
                for a in conn.execute("SELECT * FROM approval_queue ORDER BY created_at DESC LIMIT 20;").fetchall()
            ]
            audits = (
                [dict(r) for r in conn.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT 20;").fetchall()]
                if include_sensitive
                else []
            )
        finally:
            conn.close()

        traces: List[Dict[str, Any]] = []
        tp = Path(resolved_trace_path)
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
            "cloud_exported": tracer.cloud_exported,
            "llm_provider": _detect_llm_provider(),
        }

    @application.get("/health")
    @application.get("/health/live")
    def health_live():
        return {
            "status": "ok",
            "service": "orderguard-ops-agent",
            "cloud_trace_enabled": tracer.cloud_enabled,
            "cloud_exported": tracer.cloud_exported,
            "project_name": tracer.project_name,
        }

    @application.get("/health/ready")
    def health_ready():
        conn = db._connect()
        try:
            product_count = conn.execute("SELECT COUNT(*) AS c FROM products;").fetchone()["c"]
        finally:
            conn.close()
        return {
            "status": "ready" if product_count > 0 else "degraded",
            "product_count": product_count,
            "cloud_trace_enabled": tracer.cloud_enabled,
            "cloud_exported": tracer.cloud_exported,
            "last_trace_id": tracer.last_trace_id,
        }

    @application.get("/")
    def index():
        return FileResponse(ROOT / "static" / "index.html")

    @application.post("/api/owner/session")
    def owner_login(req: OwnerLoginRequest):
        sess = auth_mgr.authenticate_owner(req.owner_id, req.passcode)
        if not sess:
            db.log_audit("OWNER_LOGIN_FAILED", req.owner_id, {"reason": "INVALID_PASSCODE"})
            raise HTTPException(status_code=401, detail="Invalid owner credentials")
        db.log_audit("OWNER_LOGIN_SUCCESS", req.owner_id, {})
        return {"ok": True, **sess}

    @application.get("/api/state")
    def get_state(x_owner_token: Optional[str] = Header(default=None)):
        is_owner = auth_mgr.verify_session_token(x_owner_token) is not None
        return _read_db_snapshot(include_sensitive=is_owner)

    @application.post("/api/chat")
    def chat(req: ChatRequest):
        session_id = req.session_id or f"wa-{uuid.uuid4().hex[:6]}"
        intent, parser_mode = parse_intent(req.message)
        res = agent.handle_message(session_id, req.message, intent)
        safe_receipts = [{k: v for k, v in rec.items() if k != "nonce"} for rec in res.receipts]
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
            "receipts": safe_receipts,
            "cloud_exported": tracer.cloud_exported,
            "state": _read_db_snapshot(include_sensitive=False),
        }

    @application.post("/api/race-demo")
    def race_demo(owner_id: str = Depends(require_owner)):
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
        db.log_audit("RACE_DEMO_EXECUTED", owner_id, {"run_tag": run_tag, "actions": actions})
        return {
            "sku": "OG-LAST-1",
            "race_prevented": actions == ["ALLOW_VERIFIED", "STOCK_CONFLICT"],
            "outcomes": results,
            "state": _read_db_snapshot(include_sensitive=True),
        }

    @application.post("/api/approvals/{approval_id}/decide")
    def decide_approval(
        approval_id: str,
        req: ApprovalDecisionRequest,
        owner_id: str = Depends(require_owner),
    ):
        conn = db._connect()
        try:
            row = conn.execute(
                "SELECT approval_id, nonce, status FROM approval_queue WHERE approval_id = ?;",
                (approval_id,),
            ).fetchone()
        finally:
            conn.close()
        if not row:
            raise HTTPException(status_code=404, detail="Approval request not found")

        if req.decision == "reject":
            out = db.reject_approval(approval_id, owner_id)
            db.log_audit("OWNER_REJECTED", owner_id, {"approval_id": approval_id, "result": out})
            return {**out, "state": _read_db_snapshot(include_sensitive=True)}

        sig = (
            "forged_bad_signature_000"
            if req.simulate_forged
            else auth_mgr.sign_approval(approval_id, row["nonce"], owner_id)
        )
        out = db.approve_with_owner_token(approval_id, owner_id, sig)
        db.log_audit(
            "OWNER_HMAC_APPROVED" if out.get("ok") else "OWNER_HMAC_REJECTED",
            owner_id,
            {"approval_id": approval_id, "simulate_forged": req.simulate_forged, "result": out},
        )
        return {**out, "state": _read_db_snapshot(include_sensitive=True)}

    @application.post("/api/evals/run")
    def run_evals(owner_id: str = Depends(require_owner)):
        proc = subprocess.run(
            [sys.executable, str(ROOT / "evals" / "run_adversarial_suite.py")],
            capture_output=True,
            text=True,
            cwd=str(ROOT),
            timeout=30,
        )
        report_path = ROOT / "artifacts" / "gate0_eval_report.json"
        if proc.returncode != 0 or not report_path.exists():
            return JSONResponse(status_code=500, content={"ok": False, "stderr": proc.stderr, "stdout": proc.stdout})
        report = json.loads(report_path.read_text(encoding="utf-8"))
        db.log_audit("ADVERSARIAL_EVALS_RUN", owner_id, {"total_passed": report.get("total_passed")})
        return {"ok": True, "stdout": proc.stdout.strip(), "report": report}

    @application.post("/api/reset")
    def reset_demo(owner_id: str = Depends(require_owner)):
        db.seed_demo_data()
        tp = Path(resolved_trace_path)
        if tp.exists():
            tp.unlink()
        db.log_audit("DEMO_DB_RESET", owner_id, {})
        return {"ok": True, "state": _read_db_snapshot(include_sensitive=True)}

    return application


app = create_app()
