"""One customer turn is one trace, and refund receipts carry a hash."""
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from orderguard.db import OrderGuardDB, hash_receipt
from orderguard.guardrails import OrderGuardAgent
from orderguard.tracing import TraceRecorder


def _agent(tmp_path):
    db = OrderGuardDB(str(tmp_path / "turn.db"))
    db.seed_demo_data()
    tracer = TraceRecorder(log_path=str(tmp_path / "turn.jsonl"))
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer.otel_tracer = provider.get_tracer("test")
    return OrderGuardAgent(db, tracer), exporter


def test_each_turn_is_one_trace_with_nested_steps(tmp_path):
    agent, exporter = _agent(tmp_path)
    intent = {"type": "quote", "lines": [{"sku": "OG-BLK-M", "qty": 5}], "requested_discount_pct": 10}
    first = agent.handle_message("s1", "5x OG-BLK-M, 10% discount", intent)
    assert first.gate_action == "ESCALATE_HITL"

    spans = {s.name: s for s in exporter.get_finished_spans()}
    root = spans.pop("agent.turn")
    assert root.parent is None
    assert root.attributes["gate_action"] == "ESCALATE_HITL"
    assert set(spans) == {
        "gate.input_scanner",
        "tool.check_inventory",
        "tool.calculate_order_quote",
        "gate.hitl_queue",
        "gate.output_verifier",
    }
    for s in spans.values():
        assert s.parent.span_id == root.context.span_id
        assert s.context.trace_id == root.context.trace_id

    agent.handle_message("s1", "hello", {"type": "unknown"})
    roots = [s for s in exporter.get_finished_spans() if s.name == "agent.turn"]
    assert len({s.context.trace_id for s in roots}) == 2


def test_refund_allocation_receipt_has_hash(tmp_path):
    agent, _ = _agent(tmp_path)
    intent = {"type": "refund", "order_id": "OG-2055", "refund_skus": ["OG-BLK-M"]}
    res = agent.handle_message("s2", "Refund OG-2055", intent)
    assert res.gate_action == "ESCALATE_HITL"
    receipt = next(r for r in res.receipts if r["tool"] == "calculate_refund_allocation")
    body = {k: v for k, v in receipt.items() if k != "receipt_hash"}
    assert receipt["receipt_hash"] == hash_receipt(body)
