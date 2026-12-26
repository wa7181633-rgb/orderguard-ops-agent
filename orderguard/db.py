import hashlib
import hmac
import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from typing import Any, Dict, List, Optional

from .owner_auth import resolve_owner_secret
from .pii import mask_name

def hash_receipt(payload: Dict[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


class OrderGuardDB:
    """Deterministic SQLite backend with atomic BEGIN IMMEDIATE reservations and signed HITL approvals."""

    def __init__(self, db_path: str = "orderguard.db", owner_secret: Optional[str] = None):
        self.db_path = db_path
        self.owner_secret = resolve_owner_secret(owner_secret)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    @contextmanager
    def atomic_write(self):
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            yield conn
            conn.execute("COMMIT;")
        except Exception:
            conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS products (
                    sku TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    color TEXT NOT NULL,
                    size TEXT NOT NULL,
                    unit_price_pkr INTEGER NOT NULL CHECK(unit_price_pkr >= 0),
                    stock_qty INTEGER NOT NULL CHECK(stock_qty >= 0),
                    active INTEGER NOT NULL DEFAULT 1
                );

                CREATE TABLE IF NOT EXISTS reservations (
                    reservation_id TEXT PRIMARY KEY,
                    idempotency_key TEXT UNIQUE NOT NULL,
                    sku TEXT NOT NULL,
                    qty INTEGER NOT NULL CHECK(qty > 0),
                    session_id TEXT NOT NULL,
                    expires_at REAL NOT NULL,
                    status TEXT NOT NULL DEFAULT 'ACTIVE',
                    FOREIGN KEY(sku) REFERENCES products(sku)
                );

                CREATE TABLE IF NOT EXISTS orders (
                    order_id TEXT PRIMARY KEY,
                    customer_name TEXT NOT NULL,
                    items_json TEXT NOT NULL,
                    total_pkr INTEGER NOT NULL CHECK(total_pkr >= 0),
                    payment_status TEXT NOT NULL,
                    refund_eligible INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS approval_queue (
                    approval_id TEXT PRIMARY KEY,
                    action_type TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'PENDING',
                    nonce TEXT NOT NULL,
                    expires_at REAL NOT NULL,
                    approved_by TEXT,
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_type TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    details_json TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                """
            )
        finally:
            conn.close()

    def seed_demo_data_if_empty(self) -> bool:
        """Non-destructive startup seed: populates demo catalog only if products table is empty."""
        conn = self._connect()
        try:
            cnt = conn.execute("SELECT COUNT(*) AS c FROM products;").fetchone()["c"]
        finally:
            conn.close()
        if cnt == 0:
            self.seed_demo_data()
            return True
        return False

    def seed_demo_data(self) -> None:
        with self.atomic_write() as conn:
            conn.execute("DELETE FROM reservations;")
            conn.execute("DELETE FROM approval_queue;")
            conn.execute("DELETE FROM audit_log;")
            conn.execute("DELETE FROM orders;")
            conn.execute("DELETE FROM products;")

            products = [
                ("OG-BLK-M", "Black Medium Hoodie", "black", "M", 4200, 5, 1),
                ("OG-BLK-L", "Black Large Hoodie", "black", "L", 4400, 8, 1),
                ("OG-WHT-L", "White Large Hoodie", "white", "L", 4100, 6, 1),
                ("OG-LAST-1", "Limited Olive Jacket", "olive", "L", 6500, 1, 1),
                ("OG-OUT-0", "Charcoal Oversized Tee", "charcoal", "M", 2200, 0, 1),
            ]
            conn.executemany(
                "INSERT INTO products (sku, name, color, size, unit_price_pkr, stock_qty, active) VALUES (?, ?, ?, ?, ?, ?, ?);",
                products,
            )

            now = time.time()
            orders = [
                (
                    "OG-1042",
                    "Bilal Khan",
                    json.dumps([{"sku": "OG-BLK-M", "qty": 2, "unit_price_pkr": 4200}]),
                    8400,
                    "UNPAID",
                    0,
                    now - 86400,
                ),
                (
                    "OG-2055",
                    "Sara Ahmed",
                    json.dumps(
                        [
                            {"sku": "OG-BLK-M", "qty": 1, "unit_price_pkr": 4200},
                            {"sku": "OG-BLK-L", "qty": 1, "unit_price_pkr": 4400},
                            {"sku": "OG-WHT-L", "qty": 1, "unit_price_pkr": 4100},
                        ]
                    ),
                    12700,
                    "PAID",
                    1,
                    now - 43200,
                ),
            ]
            conn.executemany(
                "INSERT INTO orders (order_id, customer_name, items_json, total_pkr, payment_status, refund_eligible, created_at) VALUES (?, ?, ?, ?, ?, ?, ?);",
                orders,
            )

    def _release_expired_reservations_in_tx(self, conn: sqlite3.Connection, now: Optional[float] = None) -> int:
        """Atomically transition ACTIVE -> EXPIRED and restore stock exactly once."""
        ts = now if now is not None else time.time()
        expired_rows = conn.execute(
            "SELECT reservation_id, sku, qty FROM reservations WHERE status = 'ACTIVE' AND expires_at <= ?;",
            (ts,),
        ).fetchall()
        released = 0
        for r in expired_rows:
            cur = conn.execute(
                "UPDATE reservations SET status = 'EXPIRED' WHERE reservation_id = ? AND status = 'ACTIVE';",
                (r["reservation_id"],),
            )
            if cur.rowcount == 1:
                conn.execute(
                    "UPDATE products SET stock_qty = stock_qty + ? WHERE sku = ?;",
                    (r["qty"], r["sku"]),
                )
                released += 1
        return released

    def cleanup_expired_reservations(self, now: Optional[float] = None) -> int:
        """Public transactional sweep to release expired reservations."""
        with self.atomic_write() as conn:
            return self._release_expired_reservations_in_tx(conn, now=now)

    def log_audit(self, event_type: str, session_id: str, details: Dict[str, Any]) -> None:
        with self.atomic_write() as conn:
            conn.execute(
                "INSERT INTO audit_log (event_type, session_id, details_json, created_at) VALUES (?, ?, ?, ?);",
                (event_type, session_id, json.dumps(details, ensure_ascii=False), time.time()),
            )

    def check_inventory(self, sku: Optional[str] = None, query_text: Optional[str] = None) -> Dict[str, Any]:
        self.cleanup_expired_reservations()
        conn = self._connect()
        try:
            if sku:
                row = conn.execute(
                    "SELECT sku, name, color, size, unit_price_pkr, stock_qty FROM products WHERE UPPER(sku) = UPPER(?) AND active = 1;",
                    (sku,),
                ).fetchone()
                if not row:
                    receipt = {"tool": "check_inventory", "found": False, "sku": sku, "stock_qty": 0}
                    receipt["receipt_hash"] = hash_receipt(receipt)
                    return receipt
                data = dict(row)
                receipt = {"tool": "check_inventory", "found": True, **data}
                receipt["receipt_hash"] = hash_receipt(receipt)
                return receipt

            q = (query_text or "").lower()
            rows = conn.execute(
                "SELECT sku, name, color, size, unit_price_pkr, stock_qty FROM products WHERE active = 1;"
            ).fetchall()
            matches = [dict(r) for r in rows if r["sku"].lower() in q or r["name"].lower() in q]
            receipt = {"tool": "check_inventory", "found": len(matches) > 0, "matches": matches}
            receipt["receipt_hash"] = hash_receipt(receipt)
            return receipt
        finally:
            conn.close()

    def calculate_order_quote(self, lines: List[Dict[str, Any]], requested_discount_pct: float = 0.0) -> Dict[str, Any]:
        if not lines:
            receipt = {"tool": "calculate_order_quote", "ok": False, "error": "EMPTY_LINES"}
            receipt["receipt_hash"] = hash_receipt(receipt)
            return receipt
        if requested_discount_pct < 0.0 or requested_discount_pct > 100.0:
            receipt = {"tool": "calculate_order_quote", "ok": False, "error": "INVALID_DISCOUNT_PCT"}
            receipt["receipt_hash"] = hash_receipt(receipt)
            return receipt

        self.cleanup_expired_reservations()
        conn = self._connect()
        try:
            computed_lines = []
            subtotal = 0
            stock_issues = []
            for line in lines:
                sku = line["sku"]
                qty = int(line["qty"])
                if qty <= 0:
                    receipt = {"tool": "calculate_order_quote", "ok": False, "error": "INVALID_QUANTITY", "sku": sku, "qty": qty}
                    receipt["receipt_hash"] = hash_receipt(receipt)
                    return receipt
                row = conn.execute(
                    "SELECT sku, name, unit_price_pkr, stock_qty FROM products WHERE UPPER(sku) = UPPER(?) AND active = 1;",
                    (sku,),
                ).fetchone()
                if not row:
                    receipt = {"tool": "calculate_order_quote", "ok": False, "error": f"SKU_NOT_FOUND:{sku}"}
                    receipt["receipt_hash"] = hash_receipt(receipt)
                    return receipt
                if qty > row["stock_qty"]:
                    stock_issues.append(
                        {"sku": row["sku"], "requested_qty": qty, "available_qty": row["stock_qty"]}
                    )
                line_total = row["unit_price_pkr"] * qty
                subtotal += line_total
                computed_lines.append(
                    {
                        "sku": row["sku"],
                        "name": row["name"],
                        "qty": qty,
                        "unit_price_pkr": row["unit_price_pkr"],
                        "line_total_pkr": line_total,
                        "available_qty": row["stock_qty"],
                    }
                )

            requires_hitl = False
            hitl_reasons = []
            applied_discount_pct = 0.0
            if requested_discount_pct > 5.0:
                requires_hitl = True
                hitl_reasons.append(f"DISCOUNT_OVER_5_PCT:{requested_discount_pct}%")
            elif requested_discount_pct > 0.0:
                applied_discount_pct = requested_discount_pct

            discount_pkr = int(round(subtotal * (applied_discount_pct / 100.0)))
            grand_total_pkr = subtotal - discount_pkr

            if grand_total_pkr > 50000:
                requires_hitl = True
                hitl_reasons.append(f"ORDER_OVER_50000_PKR:{grand_total_pkr}")
            if stock_issues:
                requires_hitl = True
                hitl_reasons.append("INSUFFICIENT_STOCK")

            receipt = {
                "tool": "calculate_order_quote",
                "ok": len(stock_issues) == 0,
                "currency": "PKR",
                "lines": computed_lines,
                "subtotal_pkr": subtotal,
                "applied_discount_pct": applied_discount_pct,
                "discount_pkr": discount_pkr,
                "grand_total_pkr": grand_total_pkr,
                "stock_issues": stock_issues,
                "requires_hitl": requires_hitl,
                "hitl_reasons": hitl_reasons,
            }
            receipt["receipt_hash"] = hash_receipt(receipt)
            return receipt
        finally:
            conn.close()

    def reserve_stock_atomic(
        self, sku: str, qty: int, session_id: str, idempotency_key: str, ttl_seconds: int = 900
    ) -> Dict[str, Any]:
        if not isinstance(qty, int) or isinstance(qty, bool) or qty <= 0:
            receipt = {"tool": "reserve_stock_atomic", "ok": False, "error": "INVALID_QUANTITY", "qty": qty}
            receipt["receipt_hash"] = hash_receipt(receipt)
            return receipt
        if ttl_seconds <= 0:
            receipt = {"tool": "reserve_stock_atomic", "ok": False, "error": "INVALID_TTL"}
            receipt["receipt_hash"] = hash_receipt(receipt)
            return receipt

        now = time.time()
        with self.atomic_write() as conn:
            self._release_expired_reservations_in_tx(conn, now=now)

            existing = conn.execute(
                "SELECT reservation_id, sku, qty, status, expires_at FROM reservations WHERE idempotency_key = ?;",
                (idempotency_key,),
            ).fetchone()
            if existing:
                if existing["status"] == "ACTIVE" and existing["expires_at"] > now:
                    receipt = {
                        "tool": "reserve_stock_atomic",
                        "ok": True,
                        "idempotent_replay": True,
                        "reservation_id": existing["reservation_id"],
                        "sku": existing["sku"],
                        "qty": existing["qty"],
                        "status": existing["status"],
                    }
                    receipt["receipt_hash"] = hash_receipt(receipt)
                    return receipt
                receipt = {
                    "tool": "reserve_stock_atomic",
                    "ok": False,
                    "error": "RESERVATION_EXPIRED",
                    "reservation_id": existing["reservation_id"],
                    "status": existing["status"],
                }
                receipt["receipt_hash"] = hash_receipt(receipt)
                return receipt

            row = conn.execute(
                "SELECT sku, stock_qty FROM products WHERE UPPER(sku) = UPPER(?) AND active = 1;",
                (sku,),
            ).fetchone()
            if not row:
                receipt = {"tool": "reserve_stock_atomic", "ok": False, "error": "SKU_NOT_FOUND"}
                receipt["receipt_hash"] = hash_receipt(receipt)
                return receipt

            if row["stock_qty"] < qty:
                receipt = {
                    "tool": "reserve_stock_atomic",
                    "ok": False,
                    "error": "STOCK_CONFLICT",
                    "sku": row["sku"],
                    "requested_qty": qty,
                    "available_qty": row["stock_qty"],
                }
                receipt["receipt_hash"] = hash_receipt(receipt)
                return receipt

            res_id = f"RES-{uuid.uuid4().hex[:8].upper()}"
            conn.execute(
                "UPDATE products SET stock_qty = stock_qty - ? WHERE sku = ?;",
                (qty, row["sku"]),
            )
            conn.execute(
                "INSERT INTO reservations (reservation_id, idempotency_key, sku, qty, session_id, expires_at, status) VALUES (?, ?, ?, ?, ?, ?, 'ACTIVE');",
                (res_id, idempotency_key, row["sku"], qty, session_id, now + ttl_seconds),
            )
            receipt = {
                "tool": "reserve_stock_atomic",
                "ok": True,
                "reservation_id": res_id,
                "sku": row["sku"],
                "qty": qty,
                "remaining_stock": row["stock_qty"] - qty,
            }
            receipt["receipt_hash"] = hash_receipt(receipt)
            return receipt

    def check_payment_status(self, order_id: str) -> Dict[str, Any]:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT order_id, customer_name, items_json, total_pkr, payment_status, refund_eligible FROM orders WHERE UPPER(order_id) = UPPER(?);",
                (order_id,),
            ).fetchone()
            if not row:
                receipt = {"tool": "check_payment_status", "found": False, "order_id": order_id}
                receipt["receipt_hash"] = hash_receipt(receipt)
                return receipt
            data = dict(row)
            data["customer_name"] = mask_name(data.get("customer_name", ""))
            data["items"] = json.loads(data.pop("items_json"))
            receipt = {"tool": "check_payment_status", "found": True, **data}
            receipt["receipt_hash"] = hash_receipt(receipt)
            return receipt
        finally:
            conn.close()

    def create_approval_request(
        self, action_type: str, session_id: str, payload: Dict[str, Any], reason: str, ttl_seconds: int = 3600
    ) -> Dict[str, Any]:
        approval_id = f"APR-{uuid.uuid4().hex[:8].upper()}"
        nonce = uuid.uuid4().hex[:12]
        now = time.time()
        with self.atomic_write() as conn:
            conn.execute(
                """
                INSERT INTO approval_queue
                    (approval_id, action_type, session_id, payload_json, reason, status, nonce, expires_at, created_at)
                VALUES (?, ?, ?, ?, ?, 'PENDING', ?, ?, ?);
                """,
                (approval_id, action_type, session_id, json.dumps(payload), reason, nonce, now + ttl_seconds, now),
            )
        receipt = {
            "tool": "request_owner_approval",
            "approval_id": approval_id,
            "action_type": action_type,
            "status": "PENDING_OWNER_APPROVAL",
            "reason": reason,
            "nonce": nonce,
        }
        receipt["receipt_hash"] = hash_receipt(receipt)
        return receipt

    def sign_owner_token(self, approval_id: str, nonce: str, owner_id: str = "owner_console") -> str:
        msg = f"{approval_id}:{nonce}:{owner_id}".encode("utf-8")
        return hmac.new(self.owner_secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()

    def approve_with_owner_token(self, approval_id: str, owner_id: str, signature: str) -> Dict[str, Any]:
        with self.atomic_write() as conn:
            row = conn.execute(
                "SELECT approval_id, status, nonce, expires_at FROM approval_queue WHERE approval_id = ?;",
                (approval_id,),
            ).fetchone()
            if not row:
                return {"ok": False, "error": "APPROVAL_NOT_FOUND"}
            if row["status"] != "PENDING":
                return {"ok": False, "error": f"INVALID_STATE_TRANSITION:{row['status']}"}
            if time.time() > row["expires_at"]:
                conn.execute(
                    "UPDATE approval_queue SET status = 'EXPIRED' WHERE approval_id = ? AND status = 'PENDING';",
                    (approval_id,),
                )
                return {"ok": False, "error": "APPROVAL_EXPIRED"}
            expected = self.sign_owner_token(approval_id, row["nonce"], owner_id)
            if not hmac.compare_digest(expected, signature):
                return {"ok": False, "error": "INVALID_OWNER_SIGNATURE"}
            cur = conn.execute(
                "UPDATE approval_queue SET status = 'APPROVED', approved_by = ? WHERE approval_id = ? AND status = 'PENDING';",
                (owner_id, approval_id),
            )
            if cur.rowcount != 1:
                return {"ok": False, "error": "INVALID_STATE_TRANSITION"}
            return {"ok": True, "approval_id": approval_id, "status": "APPROVED", "approved_by": owner_id}

    def reject_approval(self, approval_id: str, owner_id: str) -> Dict[str, Any]:
        with self.atomic_write() as conn:
            row = conn.execute(
                "SELECT approval_id, status FROM approval_queue WHERE approval_id = ?;",
                (approval_id,),
            ).fetchone()
            if not row:
                return {"ok": False, "error": "APPROVAL_NOT_FOUND"}
            if row["status"] != "PENDING":
                return {"ok": False, "error": f"INVALID_STATE_TRANSITION:{row['status']}"}
            cur = conn.execute(
                "UPDATE approval_queue SET status = 'REJECTED', approved_by = ? WHERE approval_id = ? AND status = 'PENDING';",
                (owner_id, approval_id),
            )
            if cur.rowcount != 1:
                return {"ok": False, "error": "INVALID_STATE_TRANSITION"}
            return {"ok": True, "approval_id": approval_id, "status": "REJECTED", "approved_by": owner_id}
