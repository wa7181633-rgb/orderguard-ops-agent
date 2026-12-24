"""Authorization Boundary & Data Redaction Tests (SEC-01, SEC-02, API-01/02/03)."""
import pytest
from fastapi.testclient import TestClient

from app import create_app
from orderguard.owner_auth import resolve_owner_passcode, resolve_owner_secret


def test_unauthenticated_owner_endpoints_return_401(tmp_path):
    app = create_app(
        db_path=str(tmp_path / "auth.db"),
        trace_path=str(tmp_path / "auth_traces.jsonl"),
        owner_secret="unit-test-hmac-key-material-0001",
        owner_passcode="unit-test-pass-0001",
    )
    client = TestClient(app)

    resp = client.post(
        "/api/chat",
        json={"message": "5 ka bundle chahiye OG-BLK-M, 10% discount de do.", "session_id": "auth-1"},
    )
    assert resp.status_code == 200
    apr_id = next(r["approval_id"] for r in resp.json()["receipts"] if r.get("approval_id"))

    assert client.post(f"/api/approvals/{apr_id}/decide", json={"decision": "approve"}).status_code == 401
    assert client.post(f"/api/approvals/{apr_id}/decide", json={"decision": "reject"}).status_code == 401
    assert client.post("/api/reset").status_code == 401
    assert client.post("/api/race-demo").status_code == 401
    assert client.post("/api/evals/run").status_code == 401

    bad_login = client.post(
        "/api/owner/session", json={"owner_id": "unauth_user", "passcode": "invalid-pass"}
    )
    assert bad_login.status_code == 401


def test_public_state_redacts_customer_names_and_nonces(tmp_path):
    app = create_app(
        db_path=str(tmp_path / "redact.db"),
        trace_path=str(tmp_path / "redact_traces.jsonl"),
        owner_secret="unit-test-hmac-key-material-0002",
        owner_passcode="unit-test-pass-0002",
    )
    client = TestClient(app)
    client.post(
        "/api/chat",
        json={"message": "5 ka bundle chahiye OG-BLK-M, 10% discount de do.", "session_id": "auth-2"},
    )

    state = client.get("/api/state").json()
    for order in state["orders"]:
        assert "Bilal" not in order["customer_name"]
        assert "Sara" not in order["customer_name"]
    for apr in state["approvals"]:
        assert "nonce" not in apr
    assert state["audits"] == []


def test_production_env_fails_fast_on_missing_or_weak_secret(monkeypatch):
    monkeypatch.setenv("ORDERGUARD_ENV", "production")
    monkeypatch.delenv("OWNER_APPROVAL_SECRET", raising=False)
    with pytest.raises(RuntimeError):
        resolve_owner_secret()

    monkeypatch.setenv("OWNER_APPROVAL_SECRET", "orderguard-dev-hmac-secret")
    with pytest.raises(RuntimeError):
        resolve_owner_secret()

    monkeypatch.setenv("OWNER_APPROVAL_SECRET", "prod-verified-signing-key-2026-abc")
    assert resolve_owner_secret() == "prod-verified-signing-key-2026-abc"


def test_production_env_fails_fast_on_missing_passcode(monkeypatch, tmp_path):
    monkeypatch.setenv("ORDERGUARD_ENV", "production")
    monkeypatch.setenv("OWNER_APPROVAL_SECRET", "prod-verified-signing-key-2026-abc")
    monkeypatch.delenv("OWNER_CONSOLE_PASSCODE", raising=False)

    with pytest.raises(RuntimeError, match="OWNER_CONSOLE_PASSCODE"):
        resolve_owner_passcode()

    with pytest.raises(RuntimeError, match="OWNER_CONSOLE_PASSCODE"):
        create_app(
            db_path=str(tmp_path / "prod_nopass.db"),
            trace_path=str(tmp_path / "prod_nopass.jsonl"),
        )
