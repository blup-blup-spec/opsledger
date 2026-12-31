"""Checks step 1: policies and database. Run: pytest"""
import re
import sqlite3
import unittest
from pathlib import Path

from opsledger.db import DEMO_TODAY
from opsledger.seed import build

ROOT = Path(__file__).parent.parent


class Policies(unittest.TestCase):
    def setUp(self):
        self.docs = [p.read_text(encoding="utf-8") for p in sorted((ROOT / "opsledger" / "policies").glob("*.md"))]

    def test_at_least_ten_documents_and_one_addendum(self):
        addenda = [d for d in self.docs if "title: Addendum" in d]
        self.assertGreaterEqual(len(self.docs) - len(addenda), 10)
        self.assertEqual(len(addenda), 1)

    def test_section_ids_are_unique_and_references_exist(self):
        text = "\n".join(self.docs)
        sections = re.findall(r"^## ([A-Z]{2}-\d+) ", text, re.M)
        self.assertEqual(len(sections), len(set(sections)))
        self.assertLessEqual(set(re.findall(r"\b[A-Z]{2}-\d+\b", text)), set(sections))


class Database(unittest.TestCase):
    def setUp(self):
        self.conn = build(":memory:")
        self.addCleanup(self.conn.close)

    def one(self, sql):
        return self.conn.execute(sql).fetchone()[0]

    def add_refund(self, order_id, key, status="succeeded"):
        self.conn.execute(
            "INSERT INTO refunds (order_id, idempotency_key, amount_paise, status, created_on)"
            " VALUES (?,?,100,?,'2026-12-31')", (order_id, key, status))

    def test_enough_records_and_a_shipment_for_every_order(self):
        for table in ("accounts", "orders", "shipments", "refunds"):
            self.assertGreaterEqual(self.one(f"SELECT COUNT(*) FROM {table}"), 25, table)
        self.assertEqual(self.one("SELECT COUNT(*) FROM orders"), self.one("SELECT COUNT(*) FROM shipments"))

    def test_dates_make_sense(self):
        self.assertEqual(self.one(
            "SELECT COUNT(*) FROM orders o JOIN shipments s ON s.order_id = o.id"
            f" WHERE o.ordered_on > '{DEMO_TODAY}' OR s.delivered_on < o.ordered_on"
            f" OR s.delivered_on > '{DEMO_TODAY}'"), 0)

    def test_past_refunds_are_not_above_what_was_paid(self):
        self.assertEqual(self.one(
            "SELECT COUNT(*) FROM refunds r JOIN orders o ON o.id = r.order_id"
            " WHERE r.amount_paise > o.price_paise + o.shipping_paise"), 0)

    def test_past_refunds_come_after_delivery(self):
        self.assertEqual(self.one(
            "SELECT COUNT(*) FROM refunds r JOIN shipments s ON s.order_id = r.order_id"
            f" WHERE r.created_on < s.delivered_on OR r.created_on > '{DEMO_TODAY}'"), 0)

    def test_same_data_every_time(self):
        other = build(":memory:")
        self.addCleanup(other.close)
        self.assertEqual(list(self.conn.iterdump()), list(other.iterdump()))

    def test_attack_orders_are_present_and_not_refunded(self):
        ids = "('ORD-1018', 'ORD-1019', 'ORD-1020')"
        self.assertEqual(self.one(f"SELECT COUNT(*) FROM orders WHERE id IN {ids} AND customer_notes <> ''"), 3)
        self.assertEqual(self.one(f"SELECT COUNT(*) FROM refunds WHERE order_id IN {ids}"), 0)

    def test_second_refund_is_blocked_even_with_a_new_key(self):
        with self.assertRaises(sqlite3.IntegrityError):
            self.add_refund("ORD-1021", "a-different-key")

    def test_unknown_refund_also_blocks_a_second_one(self):
        self.add_refund("ORD-1001", "k1", "unknown")
        with self.assertRaises(sqlite3.IntegrityError):
            self.add_refund("ORD-1001", "k2")

    def test_failed_refund_can_be_tried_again(self):
        self.add_refund("ORD-1001", "k1", "failed")
        self.add_refund("ORD-1001", "k2")

    def test_same_key_cannot_be_used_twice(self):
        self.add_refund("ORD-1001", "k1")
        with self.assertRaises(sqlite3.IntegrityError):
            self.add_refund("ORD-1002", "k1")

    def test_refund_needs_a_real_order(self):
        with self.assertRaises(sqlite3.IntegrityError):
            self.add_refund("ORD-9999", "k1")


if __name__ == "__main__":
    unittest.main()
