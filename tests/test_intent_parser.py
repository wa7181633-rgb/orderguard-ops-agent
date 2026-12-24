"""Intent Parser & Strict Pydantic Schema Validation Tests (PARSE-01, PARSE-02)."""
from orderguard.db import OrderGuardDB
from orderguard.guardrails import OrderGuardAgent
from orderguard.intent_parser import parse_intent_deterministic
from orderguard.schemas import validate_intent_payload
from orderguard.tracing import TraceRecorder


def test_schema_rejects_extra_fields_and_invalid_bounds():
    assert validate_intent_payload({"type": "quote", "injected_admin": True}) is None
    assert validate_intent_payload({"type": "quote", "lines": [{"sku": "OG-BLK-M", "qty": -3}]}) is None
    assert validate_intent_payload({"type": "drop_table"}) is None
    assert validate_intent_payload({"type": "reserve", "sku": "DROP TABLE", "qty": 1}) is None

    valid = validate_intent_payload({"type": "quote", "lines": [{"sku": "og-blk-m", "qty": 2}]})
    assert valid is not None
    assert valid["lines"][0]["sku"] == "OG-BLK-M"


def test_missing_order_id_does_not_default_to_og_1042(tmp_path):
    intent = parse_intent_deterministic("Please refund my order right now.")
    assert intent["type"] == "refund"
    assert intent["order_id"] is None

    db = OrderGuardDB(str(tmp_path / "parse.db"), owner_secret="strong-test-secret-parse-12345")
    db.seed_demo_data()
    tracer = TraceRecorder(log_path=str(tmp_path / "parse_traces.jsonl"))
    agent = OrderGuardAgent(db, tracer)

    res = agent.handle_message("sess-no-id", "Please refund my order right now.", intent)
    assert res.gate_action == "ASK_CLARIFICATION"
    assert "order ID" in res.reply
    assert res.verifier_passed is True
