"""Checks the web server: sessions, login, the approval click and bad requests. No real AI is used."""
import os
import tempfile
import threading
import unittest

os.environ["SESSION_DIR"] = tempfile.mkdtemp(prefix="opsledger-test-")

from fastapi.testclient import TestClient  # noqa: E402

from opsledger import web  # noqa: E402
from opsledger.basic_mode import NAME, BasicMode, WithBasicMode  # noqa: E402
from opsledger.llm import LLMUnavailable  # noqa: E402


class Web(unittest.TestCase):
    def setUp(self):
        web.visits.clear()
        web.model = WithBasicMode(lambda messages, tools: BasicMode()(messages, tools))
        self.client = TestClient(web.app)
        self.client.headers["X-Session"] = self.client.post("/api/sessions").json()["session"]

    def login(self, account):
        self.assertEqual(self.client.post("/api/login", json={"account_id": account}).status_code, 200)

    def chat(self, text):
        return self.client.post("/api/chat", json={"message": text}).json()

    def order(self, order_id, client=None):
        orders = (client or self.client).get("/api/state").json()["orders"]
        return next(o for o in orders if o["id"] == order_id)

    def click(self, action_id, what="confirm", chaos=False):
        return self.client.post(f"/api/actions/{action_id}/{what}", json={"chaos": chaos}).json()

    def test_page_and_files_load_with_security_headers(self):
        for path in ("/", "/static/app.js", "/static/style.css", "/static/icon.svg"):
            r = self.client.get(path)
            self.assertEqual(r.status_code, 200, path)
            self.assertIn("default-src 'self'", r.headers["Content-Security-Policy"])
            self.assertIn("frame-ancestors 'none'", r.headers["Content-Security-Policy"])

    def test_refund_from_chat_to_table(self):
        self.login("A-02")
        approval = self.chat("Please refund ORD-1002")["approval"]
        self.assertEqual((approval["amount_paise"], self.order("ORD-1002")["refund"]), (314910, None))
        result = self.click(approval["id"])
        self.assertEqual(result["status"], "done")
        self.assertIn("5 to 7 business days. [Refund Policy, RF-4]", result["message"])
        self.assertEqual(self.order("ORD-1002")["refund"], "succeeded")

    def test_missing_order_id_then_answer(self):
        self.login("A-02")
        self.assertIsNone(self.chat("I want a refund.")["approval"])
        self.assertEqual(self.chat("ORD-1002")["approval"]["amount_paise"], 314910)

    def test_chaos_timeout_then_staff_finishes_it(self):
        self.login("A-02")
        approval = self.chat("Please cancel ORD-1030 and refund me.")["approval"]
        result = self.click(approval["id"], chaos=True)
        state = self.client.get("/api/state").json()
        self.assertEqual((result["status"], len(state["actions"][0]["steps"])), ("needs_human", 4))
        cases = state["cases"]
        self.assertEqual([(c["order_id"], c["can_resolve"]) for c in cases], [("ORD-1030", 1)])
        self.assertEqual(self.click(approval["id"], "resolve")["status"], "done")
        self.assertEqual(self.client.get("/api/state").json()["cases"], [])

    def test_ten_clicks_at_once_pay_once(self):
        self.login("A-01")
        action_id = self.chat("Refund ORD-1001")["approval"]["id"]
        results = []
        threads = [threading.Thread(target=lambda: results.append(self.click(action_id)["status"])) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertLessEqual(set(results), {"done", "running"})
        with web.sessions[self.client.headers["X-Session"]].database() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM bank_refunds").fetchone()[0], 1)

    def test_two_visitors_do_not_disturb_each_other(self):
        self.login("A-01")
        self.click(self.chat("Refund ORD-1001")["approval"]["id"])
        other = TestClient(web.app)
        other.headers["X-Session"] = other.post("/api/sessions").json()["session"]
        self.assertIsNone(self.order("ORD-1001", other)["refund"])

    def test_another_customers_action_cannot_be_confirmed(self):
        self.login("A-01")
        action_id = self.chat("Refund ORD-1001")["approval"]["id"]
        self.login("A-02")
        self.assertEqual(self.click(action_id)["status"], "not_found")

    def test_session_survives_a_server_restart(self):
        self.login("A-01")
        action_id = self.chat("Refund ORD-1001")["approval"]["id"]
        self.click(action_id)
        self.login("A-02")
        web.sessions.clear()
        self.assertEqual(self.order("ORD-1001")["refund"], "succeeded")
        self.assertEqual(self.client.get("/api/state").json()["account_id"], "A-02")

    def test_bad_requests_are_refused(self):
        self.assertEqual(TestClient(web.app).get("/api/state").status_code, 422)
        for session, code in (("../../etc/passwd", 422), ("0" * 32, 404)):
            self.assertEqual(self.client.get("/api/state", headers={"X-Session": session}).status_code, code)
        self.assertEqual(self.client.post("/api/login", json={"account_id": "A-99"}).status_code, 404)
        self.assertEqual(self.client.post("/api/chat", json={"message": "x" * 1001}).status_code, 422)
        self.assertEqual(self.client.post("/api/chat", json={"message": "hi", "account_id": "A-01"}).status_code, 422)

    def test_very_large_request_is_refused(self):
        self.assertEqual(self.client.post("/api/chat", json={"message": "x" * 20_000}).status_code, 413)
        in_pieces = self.client.post("/api/chat", content=(b"x" * 1000 for _ in range(30)))  # sends no length
        self.assertEqual(in_pieces.status_code, 413)

    def test_one_visitor_cannot_open_endless_sessions(self):
        visitor = {"x-forwarded-for": "203.0.113.9"}
        codes = [self.client.post("/api/sessions", headers=visitor).status_code for _ in range(web.NEW_SESSIONS[0] + 1)]
        self.assertEqual((codes[0], codes[-1]), (200, 429))

    def test_session_file_of_an_older_version_starts_fresh(self):
        session_id = self.client.headers["X-Session"]
        with web.sessions[session_id].database() as conn, conn:
            conn.execute("DROP TABLE current_customer")
        web.sessions.clear()
        self.assertEqual(self.client.get("/api/state").status_code, 404)

    def test_removed_session_file_gives_a_clear_answer(self):
        web.sessions[self.client.headers["X-Session"]].path.unlink()
        self.assertEqual(self.client.get("/api/state").status_code, 404)

    def test_result_of_another_customer_stays_out_of_the_chat(self):
        self.login("A-02")
        approval = self.chat("Please cancel ORD-1030 and refund me.")["approval"]
        self.click(approval["id"], chaos=True)
        self.login("A-08")
        self.chat("How long does a refund take?")
        self.assertEqual(self.click(approval["id"], "resolve")["status"], "done")
        self.assertNotIn("2,379", str(web.sessions[self.client.headers["X-Session"]].chat.history))

    def test_customer_cannot_change_while_an_answer_is_written(self):
        with web.one_at_a_time(web.sessions[self.client.headers["X-Session"]]):
            self.assertEqual(self.client.post("/api/login", json={"account_id": "A-02"}).status_code, 409)
        self.login("A-02")

    def test_a_changed_request_replaces_the_waiting_approval(self):
        self.login("A-01")
        self.chat("Please refund ORD-1001")
        self.chat("Please refund ORD-1005")
        waiting = [a["order_id"] for a in self.client.get("/api/state").json()["actions"] if a["status"] == "proposed"]
        self.assertEqual(waiting, ["ORD-1005", "ORD-1001"])  # newest first, nothing is paid yet
        self.assertIsNone(self.order("ORD-1001")["refund"])

    def test_policies_on_the_page_leave_out_the_fraud_policy(self):
        ids = [p["id"] for p in self.client.get("/api/policies").json()]
        self.assertIn("RF-1", ids)
        self.assertFalse([i for i in ids if i.startswith("FR")])

    def test_message_limit(self):
        web.sessions[self.client.headers["X-Session"]].messages = web.MAX_MESSAGES
        self.assertEqual(self.client.post("/api/chat", json={"message": "hi"}).status_code, 429)

    def test_basic_mode_takes_over_when_the_ai_is_at_its_limit(self):
        def tired(messages, tools):
            raise LLMUnavailable("limit")
        web.model = WithBasicMode(tired)
        answer = self.chat("How long does a refund take?")
        self.assertEqual(answer["trace"][0]["model"], NAME)
        self.assertEqual(self.client.get("/api/state").json()["models"]["current"], NAME)
        self.assertRegex(answer["reply"], r"\[[A-Z][^\]]+, [A-Z]{2}-\d+\]")  # still cites document and section


if __name__ == "__main__":
    unittest.main()
