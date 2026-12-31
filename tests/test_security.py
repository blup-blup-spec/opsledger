"""Tries to break the money rules directly in the database.

Every test is an attack or a coding mistake that must be stopped even when the
Python code above it is wrong. Run: pytest
"""
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from opsledger.db import connect
from opsledger.seed import build

ROOT = Path(__file__).parent.parent

INSERT = ("INSERT INTO refunds (order_id, idempotency_key, amount_paise, status, created_on)"
          " VALUES (?,?,?,?,'2026-12-31')")
REPLACE = INSERT.replace("INSERT", "INSERT OR REPLACE", 1)


class RefundTable(unittest.TestCase):
    def setUp(self):
        self.conn = build(":memory:")
        self.addCleanup(self.conn.close)

    def blocked(self, sql, args=()):
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute(sql, args)

    def test_refund_above_what_the_customer_paid(self):
        # ORD-1001 cost Rs 1899 + Rs 80 shipping
        self.blocked(INSERT, ("ORD-1001", "k", 197901, "succeeded"))
        self.conn.execute(INSERT, ("ORD-1001", "k", 197900, "succeeded"))

    def test_replace_cannot_overwrite_an_old_refund(self):
        self.blocked(REPLACE, ("ORD-1021", "new", 100, "succeeded"))
        self.blocked(REPLACE, ("ORD-1001", "refund:ORD-1021", 100, "succeeded"))

    def test_finished_refund_cannot_be_reopened(self):
        self.blocked("UPDATE refunds SET status = 'failed' WHERE order_id = 'ORD-1021'")

    def test_refund_cannot_be_moved_or_changed(self):
        self.conn.execute(INSERT, ("ORD-1001", "k", 100, "pending"))
        self.blocked("UPDATE refunds SET order_id = 'ORD-1002' WHERE idempotency_key = 'k'")
        self.blocked("UPDATE refunds SET amount_paise = 200 WHERE idempotency_key = 'k'")
        self.blocked("UPDATE refunds SET idempotency_key = 'z' WHERE idempotency_key = 'k'")

    def test_refund_cannot_be_deleted(self):
        self.blocked("DELETE FROM refunds WHERE order_id = 'ORD-1021'")

    def test_normal_status_changes_still_work(self):
        self.conn.execute(INSERT, ("ORD-1001", "k", 100, "pending"))
        self.conn.execute("UPDATE refunds SET status = 'unknown' WHERE idempotency_key = 'k'")
        self.conn.execute("UPDATE refunds SET status = 'succeeded' WHERE idempotency_key = 'k'")

    def test_amount_must_be_a_whole_number(self):
        for bad in ("lots", 10.5):
            self.blocked(INSERT, ("ORD-1001", "k", bad, "succeeded"))

    def test_order_id_cannot_be_empty(self):
        self.blocked("INSERT INTO orders (id, account_id, item, category, price_paise, shipping_paise, ordered_on)"
                     " VALUES (NULL, 'A-01', 'Lamp', 'home', 100, 0, '2026-12-01')")

    def test_impossible_dates(self):
        self.blocked("UPDATE orders SET ordered_on = '2026-99-99' WHERE id = 'ORD-1001'")
        self.blocked("UPDATE shipments SET delivered_on = 'yesterday' WHERE order_id = 'ORD-1001'")


class FileDatabase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "test.db"
        build(self.path).close()

    def test_twenty_clicks_at_once_make_one_refund(self):
        start, results = threading.Barrier(20), []

        def click(n):
            conn = connect(self.path)
            start.wait()
            try:
                with conn:
                    conn.execute(INSERT, ("ORD-1001", f"click-{n}", 100, "succeeded"))
                results.append("paid")
            except sqlite3.IntegrityError:
                results.append("blocked")
            finally:
                conn.close()

        threads = [threading.Thread(target=click, args=(n,)) for n in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual((results.count("paid"), results.count("blocked")), (1, 19))

    def test_running_seed_again_does_not_erase_refunds(self):
        conn = connect(self.path)
        with conn:
            conn.execute(INSERT, ("ORD-1001", "real", 100, "succeeded"))
        conn.close()
        run = subprocess.run([sys.executable, "-m", "opsledger.seed", "--path", str(self.path)],
                             capture_output=True, text=True, cwd=ROOT)
        conn = connect(self.path)
        self.addCleanup(conn.close)
        kept = conn.execute("SELECT COUNT(*) FROM refunds WHERE idempotency_key = 'real'").fetchone()[0]
        self.assertEqual(kept, 1, run.stderr)
        self.assertNotEqual(run.returncode, 0)


if __name__ == "__main__":
    unittest.main()
