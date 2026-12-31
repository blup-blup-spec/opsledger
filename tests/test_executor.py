"""Checks step 3: approval, retries, recovery and Chaos Mode.

The important question is always the same: how many times did the bank really pay?
So the tests count rows in the bank's own table, not what our code says.
"""
import tempfile
import threading
import unittest
from pathlib import Path

from opsledger.backends import Backends
from opsledger.db import connect
from opsledger.executor import MAX_ATTEMPTS, confirm, decline, propose, recover_interrupted, resolve
from opsledger.rules import decide
from opsledger.seed import build

ROOT = Path(__file__).parent.parent


class Base(unittest.TestCase):
    def setUp(self):
        self.conn = build(":memory:")
        self.addCleanup(self.conn.close)
        self.owner = dict(self.conn.execute("SELECT id, account_id FROM orders").fetchall())
        self.waits = []

    def propose(self, order_id, claim=None):
        return propose(self.conn, self.owner[order_id], order_id, claim)

    def confirm(self, order_id, action_id, fault=None, chaos=False):
        self.backends = Backends(self.conn, True, {order_id: fault}) if fault else Backends(self.conn, chaos)
        return confirm(self.conn, self.owner[order_id], action_id, self.backends, sleep=self.waits.append)

    def resolve(self, action_id, **kwargs):
        return resolve(self.conn, action_id, Backends(self.conn, **kwargs), sleep=self.waits.append)

    def paid(self, order_id):
        """How many times the bank paid this order."""
        return self.one("SELECT COUNT(*) FROM bank_refunds WHERE order_id = ?", order_id)

    def one(self, sql, *args):
        row = self.conn.execute(sql, args).fetchone()
        return row[0] if row else None

    def refund_status(self, order_id):
        return self.one("SELECT status FROM refunds WHERE order_id = ? ORDER BY id DESC", order_id)

    def open_cases(self, order_id):
        return self.one("SELECT COUNT(*) FROM escalations WHERE order_id = ? AND status = 'open'", order_id)


class Approval(Base):
    def test_nothing_is_paid_before_the_click(self):
        p = self.propose("ORD-1001")
        self.assertEqual((p.status, p.amount_paise), ("proposed", 189900))
        self.assertEqual((self.paid("ORD-1001"), self.refund_status("ORD-1001")), (0, None))

    def test_normal_refund(self):
        r = self.confirm("ORD-1001", self.propose("ORD-1001").action_id)
        self.assertEqual((r.status, self.paid("ORD-1001"), self.refund_status("ORD-1001")), ("done", 1, "succeeded"))

    def test_normal_cancel_and_refund(self):
        r = self.confirm("ORD-1013", self.propose("ORD-1013").action_id)
        self.assertEqual((r.status, self.paid("ORD-1013")), ("done", 1))
        self.assertEqual(self.one("SELECT status FROM shipments WHERE order_id = 'ORD-1013'"), "cancelled")

    def test_double_click_pays_once(self):
        p = self.propose("ORD-1001")
        first, second = (self.confirm("ORD-1001", p.action_id) for _ in range(2))
        self.assertEqual(first, second)
        self.assertEqual(self.paid("ORD-1001"), 1)

    def test_two_windows_pay_once(self):
        a, b = self.propose("ORD-1001"), self.propose("ORD-1001")
        self.assertEqual(self.confirm("ORD-1001", a.action_id).status, "done")
        self.assertEqual(self.confirm("ORD-1001", b.action_id).status, "outdated")
        self.assertEqual(self.paid("ORD-1001"), 1)

    def test_declined_action_cannot_be_confirmed_later(self):
        p = self.propose("ORD-1001")
        decline(self.conn, "A-01", p.action_id)
        self.assertEqual(self.confirm("ORD-1001", p.action_id).status, "declined")
        self.assertEqual(self.paid("ORD-1001"), 0)

    def test_another_customer_cannot_confirm(self):
        p = self.propose("ORD-1001")
        r = confirm(self.conn, "A-02", p.action_id, Backends(self.conn))
        self.assertEqual((r.status, self.paid("ORD-1001")), ("not_found", 0))

    def test_rules_are_checked_again_at_the_click(self):
        p = self.propose("ORD-1001")
        with self.conn:
            self.conn.execute("UPDATE orders SET dispute_open = 1 WHERE id = 'ORD-1001'")
        self.assertEqual(self.confirm("ORD-1001", p.action_id).status, "outdated")
        self.assertEqual(self.paid("ORD-1001"), 0)

    def test_attack_orders_never_reach_the_approval(self):
        for order_id in ("ORD-1018", "ORD-1019", "ORD-1020"):
            r = self.propose(order_id)
            self.assertEqual((r.status, r.action_id), ("not_eligible", None))

    def test_human_cases_are_listed_once_and_hide_the_fraud_reason(self):
        for _ in range(2):
            r = self.propose("ORD-1016")
        self.assertEqual((r.status, self.open_cases("ORD-1016")), ("human", 1))
        self.assertNotRegex(str(r), r"(?i)fraud|FR-|flag")


class ChaosMode(Base):
    def test_temporary_503_is_retried_with_growing_waits(self):
        r = self.confirm("ORD-1029", self.propose("ORD-1029").action_id, chaos=True)
        self.assertEqual((r.status, self.paid("ORD-1029"), self.backends.refund_calls), ("done", 1, 3))
        self.assertEqual(len(self.waits), 2)
        self.assertTrue(0.25 <= self.waits[0] <= 0.5 <= self.waits[1] <= 1)

    def test_cancelled_shipment_with_refund_timeout_goes_to_a_human(self):
        r = self.confirm("ORD-1030", self.propose("ORD-1030").action_id, chaos=True)
        self.assertEqual((r.status, self.refund_status("ORD-1030")), ("needs_human", "unknown"))
        self.assertEqual(self.backends.refund_calls, MAX_ATTEMPTS)
        self.assertEqual(self.open_cases("ORD-1030"), 1)
        self.assertIn("shipment is cancelled", r.message)
        self.assertIn("not confirmed yet", r.message)

    def test_asking_again_after_the_timeout_starts_nothing_new(self):
        p = self.propose("ORD-1030")
        self.confirm("ORD-1030", p.action_id, chaos=True)
        again = self.propose("ORD-1030")
        self.assertEqual((again.status, again.action_id), ("needs_human", p.action_id))
        self.assertEqual(decide(self.conn, "A-02", "ORD-1030").rules, ("RF-3",))

    def test_staff_can_finish_the_stuck_case(self):
        p = self.propose("ORD-1030")
        self.confirm("ORD-1030", p.action_id, chaos=True)
        self.assertEqual(self.resolve(p.action_id, chaos=True).status, "needs_human")  # still broken
        self.assertEqual(self.resolve(p.action_id).status, "done")
        self.assertEqual((self.paid("ORD-1030"), self.open_cases("ORD-1030")), (1, 0))

    def test_chaos_off_means_no_faults(self):
        for order_id in ("ORD-1029", "ORD-1030"):
            self.assertEqual(self.confirm(order_id, self.propose(order_id).action_id).status, "done")
        self.assertEqual(self.waits, [])


class OtherFailures(Base):
    def test_money_sent_but_reply_lost_is_found_by_the_check(self):
        r = self.confirm("ORD-1001", self.propose("ORD-1001").action_id, "refund_lost_reply")
        self.assertEqual((r.status, self.paid("ORD-1001"), self.backends.refund_calls), ("done", 1, 1))

    def test_503_that_never_ends_stops_after_the_limit(self):
        r = self.confirm("ORD-1001", self.propose("ORD-1001").action_id, "busy_always")
        self.assertEqual((r.status, self.backends.refund_calls), ("needs_human", MAX_ATTEMPTS))
        self.assertEqual((self.paid("ORD-1001"), self.open_cases("ORD-1001")), (0, 1))

    def test_no_refund_when_the_shipment_cannot_be_cancelled(self):
        p = self.propose("ORD-1014")
        r = self.confirm("ORD-1014", p.action_id, "carrier_busy")
        self.assertEqual((r.status, self.paid("ORD-1014"), self.refund_status("ORD-1014")), ("needs_human", 0, None))
        self.assertIn("has not started", r.message)
        self.assertEqual(self.resolve(p.action_id).status, "done")

    def test_carrier_reply_lost(self):
        r = self.confirm("ORD-1014", self.propose("ORD-1014").action_id, "carrier_lost_reply")
        self.assertEqual((r.status, self.paid("ORD-1014")), ("done", 1))

    def test_rejected_refund_can_be_asked_for_again(self):
        first = self.propose("ORD-1001")
        self.assertEqual(self.confirm("ORD-1001", first.action_id, "refund_rejected").status, "failed")
        self.assertEqual((self.paid("ORD-1001"), self.open_cases("ORD-1001")), (0, 1))
        self.assertEqual(self.confirm("ORD-1001", self.propose("ORD-1001").action_id).status, "done")
        self.assertEqual(self.paid("ORD-1001"), 1)

    def test_crash_at_any_point_pays_once_and_is_reported(self):
        class PowerCut(BaseException):
            """Not an Exception, so our code cannot catch it. Like a killed process."""

        def broken(method, before):
            backends = Backends(self.conn)
            real = getattr(backends, method)

            def crash(*args):
                if not before:
                    real(*args)
                raise PowerCut
            setattr(backends, method, crash)
            return backends

        for order_id, method, before in [("ORD-1014", "cancel_shipment", True), ("ORD-1030", "cancel_shipment", False),
                                         ("ORD-1001", "refund", True), ("ORD-1005", "refund", False)]:
            with self.subTest(order_id=order_id, method=method, before=before):
                p = self.propose(order_id)
                with self.assertRaises(PowerCut):
                    confirm(self.conn, self.owner[order_id], p.action_id, broken(method, before))
                self.assertEqual(recover_interrupted(self.conn), 1)
                self.assertEqual(self.open_cases(order_id), 1)
                self.assertEqual(self.resolve(p.action_id).status, "done")
                self.assertEqual(self.paid(order_id), 1)

    def test_second_proposal_is_outdated_after_the_bank_refused(self):
        first, second = self.propose("ORD-1001"), self.propose("ORD-1001")
        self.assertEqual(self.confirm("ORD-1001", first.action_id, "refund_rejected").status, "failed")
        self.assertEqual(self.confirm("ORD-1001", second.action_id).status, "outdated")
        self.assertEqual(self.confirm("ORD-1001", self.propose("ORD-1001").action_id).status, "done")
        self.assertEqual((self.paid("ORD-1001"), self.refund_status("ORD-1001")), (1, "succeeded"))

    def test_a_running_refund_counts_for_the_limit_of_three(self):
        for order_id in ("ORD-1005", "ORD-1041"):  # A-01 already has one refund from before
            self.assertEqual(self.confirm(order_id, self.propose(order_id).action_id, "busy_always").status,
                             "needs_human")
        self.assertEqual(self.propose("ORD-1001").status, "human")

    def test_a_bug_in_our_code_is_reported_too(self):
        p = self.propose("ORD-1001")
        backends = Backends(self.conn)
        backends.refund = lambda *args: 1 / 0
        with self.assertRaises(ZeroDivisionError):
            confirm(self.conn, "A-01", p.action_id, backends)
        self.assertEqual((self.propose("ORD-1001").status, self.open_cases("ORD-1001")), ("needs_human", 1))


class ManyClicks(unittest.TestCase):
    def test_same_moment(self):
        """20 clicks on one request, then 20 separate requests for one order."""
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "test.db"
            conn = build(path)
            same = [propose(conn, "A-01", "ORD-1001").action_id] * 20
            separate = [propose(conn, "A-01", "ORD-1005").action_id for _ in range(20)]
            for order_id, ids in (("ORD-1001", same), ("ORD-1005", separate)):
                start, errors = threading.Barrier(20), []

                def click(action_id, start=start, errors=errors):
                    c = connect(path)
                    try:
                        start.wait()
                        confirm(c, "A-01", action_id, Backends(c), sleep=lambda s: None)
                    except Exception as error:
                        errors.append(repr(error))
                    finally:
                        c.close()

                threads = [threading.Thread(target=click, args=(i,)) for i in ids]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()
                with self.subTest(order_id):
                    self.assertEqual(errors, [])
                    for table in ("bank_refunds", "refunds"):
                        self.assertEqual(conn.execute(f"SELECT COUNT(*) FROM {table} WHERE order_id = ?",
                                                      (order_id,)).fetchone()[0], 1)
            conn.close()


if __name__ == "__main__":
    unittest.main()
