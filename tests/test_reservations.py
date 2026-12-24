"""Database Integrity, Expiry Release & State-Transition Tests (DB-01, DB-02, DB-03)."""
import sqlite3
import time

import pytest

from orderguard.db import OrderGuardDB


def test_negative_and_zero_quantity_rejected_in_code_and_sql(tmp_path):
    db = OrderGuardDB(str(tmp_path / "db1.db"), owner_secret="strong-test-secret-db1-12345")
    db.seed_demo_data()

    before = db.check_inventory(sku="OG-BLK-M")["stock_qty"]
    res_neg = db.reserve_stock_atomic("OG-BLK-M", -5, "sess-neg", "idem-neg-1")
    res_zero = db.reserve_stock_atomic("OG-BLK-M", 0, "sess-zero", "idem-zero-1")
    assert res_neg["ok"] is False and res_neg["error"] == "INVALID_QUANTITY"
    assert res_zero["ok"] is False and res_zero["error"] == "INVALID_QUANTITY"
    assert db.check_inventory(sku="OG-BLK-M")["stock_qty"] == before

    quote_neg = db.calculate_order_quote([{"sku": "OG-BLK-M", "qty": -2}])
    assert quote_neg["ok"] is False and quote_neg["error"] == "INVALID_QUANTITY"

    with pytest.raises(sqlite3.IntegrityError):
        with db.atomic_write() as conn:
            conn.execute(
                "INSERT INTO reservations (reservation_id, idempotency_key, sku, qty, session_id, expires_at, status) "
                "VALUES ('RES-BAD', 'idem-sql', 'OG-BLK-M', -3, 'sess', ?, 'ACTIVE');",
                (time.time() + 60,),
            )


def test_expired_reservation_releases_stock_exactly_once(tmp_path):
    db = OrderGuardDB(str(tmp_path / "db2.db"), owner_secret="strong-test-secret-db2-12345")
    db.seed_demo_data()

    start_stock = db.check_inventory(sku="OG-BLK-M")["stock_qty"]
    res = db.reserve_stock_atomic("OG-BLK-M", 2, "sess-exp", "idem-exp-1", ttl_seconds=1)
    assert res["ok"] is True
    assert db.check_inventory(sku="OG-BLK-M")["stock_qty"] == start_stock - 2

    future_ts = time.time() + 10
    released1 = db.cleanup_expired_reservations(now=future_ts)
    released2 = db.cleanup_expired_reservations(now=future_ts)
    assert released1 == 1
    assert released2 == 0
    assert db.check_inventory(sku="OG-BLK-M")["stock_qty"] == start_stock

    replay = db.reserve_stock_atomic("OG-BLK-M", 2, "sess-exp", "idem-exp-1", ttl_seconds=60)
    assert replay["ok"] is False and replay["error"] == "RESERVATION_EXPIRED"


def test_approval_strict_pending_state_transitions(tmp_path):
    db = OrderGuardDB(str(tmp_path / "db3.db"), owner_secret="strong-test-secret-db3-12345")
    db.seed_demo_data()

    apr = db.create_approval_request("DISCOUNT_OVERRIDE", "sess-st", {"pct": 25}, "TEST_LOCK")
    sig = db.sign_owner_token(apr["approval_id"], apr["nonce"], "owner_1")

    ok1 = db.approve_with_owner_token(apr["approval_id"], "owner_1", sig)
    assert ok1["ok"] is True and ok1["status"] == "APPROVED"

    ok2 = db.approve_with_owner_token(apr["approval_id"], "owner_1", sig)
    assert ok2["ok"] is False and "INVALID_STATE_TRANSITION" in ok2["error"]

    rej = db.reject_approval(apr["approval_id"], "owner_1")
    assert rej["ok"] is False and "INVALID_STATE_TRANSITION" in rej["error"]


def test_non_destructive_startup_seed_preserves_existing_data(tmp_path):
    db = OrderGuardDB(str(tmp_path / "db4.db"), owner_secret="strong-test-secret-db4-12345")
    assert db.seed_demo_data_if_empty() is True
    res = db.reserve_stock_atomic("OG-BLK-M", 1, "sess-keep", "idem-keep-1")
    assert res["ok"] is True
    assert db.seed_demo_data_if_empty() is False
    assert db.check_inventory(sku="OG-BLK-M")["stock_qty"] == 4
