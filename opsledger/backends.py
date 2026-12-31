"""A fake bank and a fake delivery company, with Chaos Mode to make them fail.

They behave like real services: a reply can be lost even though the work was done,
and the same idempotency key never pays twice.
"""
import sqlite3
from collections.abc import Mapping


class ServiceBusy(Exception):
    """HTTP 503. Try again later."""


class ServiceTimeout(Exception):
    """No reply came. The work may or may not have been done."""


class Rejected(Exception):
    """A clear no. Trying again will not help."""


# Chaos Mode has two fixed test orders.
FAULTS = {
    "ORD-1029": "busy_twice",       # the bank answers 503 two times, then works
    "ORD-1030": "refund_timeout",   # the shipment is cancelled, then every refund call times out
}


class Backends:
    """Create a new one for each run, because it counts the calls of that run."""

    def __init__(self, conn: sqlite3.Connection, chaos: bool = False, faults: Mapping[str, str] = FAULTS) -> None:
        self.conn = conn
        self.faults: Mapping[str, str] = faults if chaos else {}
        self.refund_calls = 0

    def cancel_shipment(self, order_id: str) -> None:
        fault = self.faults.get(order_id)
        if fault == "carrier_busy":
            raise ServiceBusy
        with self.conn:
            self.conn.execute("INSERT OR IGNORE INTO carrier_cancellations VALUES (?)", (order_id,))
        if fault == "carrier_lost_reply":
            raise ServiceTimeout

    def shipment_is_cancelled(self, order_id: str) -> bool:
        return self.conn.execute("SELECT 1 FROM carrier_cancellations WHERE order_id = ?",
                                 (order_id,)).fetchone() is not None

    def refund(self, key: str, order_id: str, amount_paise: int) -> None:
        self.refund_calls += 1
        fault = self.faults.get(order_id)
        if fault == "busy_always" or (fault == "busy_twice" and self.refund_calls <= 2):
            raise ServiceBusy
        if fault == "refund_timeout":
            raise ServiceTimeout
        if fault == "refund_rejected":
            raise Rejected
        with self.conn:
            self.conn.execute("INSERT OR IGNORE INTO bank_refunds VALUES (?,?,?)", (key, order_id, amount_paise))
        paid = self.conn.execute("SELECT order_id, amount_paise FROM bank_refunds WHERE idempotency_key = ?",
                                 (key,)).fetchone()
        if tuple(paid) != (order_id, amount_paise):
            raise Rejected  # same key with different details, as Stripe and Razorpay do
        if fault == "refund_lost_reply":
            raise ServiceTimeout  # the money was sent, but nobody told us

    def refund_exists(self, key: str) -> bool:
        return self.conn.execute("SELECT 1 FROM bank_refunds WHERE idempotency_key = ?",
                                 (key,)).fetchone() is not None
