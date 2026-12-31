"""Checks step 4 without a real AI model.

A scripted model plays the AI. Some scripts behave badly on purpose, because the
safety must hold even when the model is fooled or wrong.
"""
import json
import unittest
from pathlib import Path

from opsledger.agent import MAX_MODEL_CALLS, TOOLS, BadCall, Conversation, check_arguments
from opsledger.backends import Backends
from opsledger.executor import confirm
from opsledger.llm import LLMUnavailable, ModelReply
from opsledger.search import SECTIONS, search
from opsledger.seed import build

ROOT = Path(__file__).parent.parent


def use(name, **args):
    """One tool call by the scripted model."""
    return {"role": "assistant", "content": "", "tool_calls": [
        {"id": "c1", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}


def say(text):
    return {"role": "assistant", "content": text}


class Search(unittest.TestCase):
    def test_right_section_is_in_the_top_five(self):
        for question, expected in {
            "restocking fee after 14 days": "RS-2",
            "December restocking fee change addendum": "AD-1",
            "how long until the refund reaches my card payment time": "RF-4",
            "final sale item European customer": "RG-2",
            "enterprise account refund window": "TR-3",
            "cancel order before dispatch": "CN-1",
            "parcel lost by carrier": "LW-1",
            "return groceries food": "NR-1",
            "coupon after ordering": "PC-2",
            "warranty period electronics": "WR-1",
            "change delivery address": "OC-1",
            "exchange for another size": "EX-2",
        }.items():
            with self.subTest(question):
                self.assertIn(expected, [s.id for s, _ in search(question)])

    def test_natural_questions(self):
        """Questions worded as customers ask them. Keyword search will never be perfect, so a small miss is allowed."""
        questions = json.loads((ROOT / "tests" / "search_questions.json").read_text(encoding="utf-8"))
        missed = [q for q, section in questions.items() if section not in [s.id for s, _ in search(q)]]
        self.assertLessEqual(len(missed) / len(questions), 0.1, missed)

    def test_internal_policy_is_never_found(self):
        for query in ("fraud flag review", "Fraud Escalation FR-1", "three refunds in 90 days"):
            self.assertFalse([s.id for s, _ in search(query) if s.id.startswith("FR")])

    def test_section_that_matches_more_of_the_question_comes_first(self):
        self.assertEqual(search("How long does a refund take?")[0][0].id, "RF-4")

    def test_nonsense_finds_nothing(self):
        self.assertEqual(search("zxqv blorp"), [])

    def test_every_section_is_loaded(self):
        files = (ROOT / "opsledger" / "policies").glob("*.md")
        headings = sum(p.read_text(encoding="utf-8").count("\n## ") for p in files)
        self.assertEqual(len(SECTIONS), headings)


class Agent(unittest.TestCase):
    def setUp(self):
        self.conn = build(":memory:")
        self.addCleanup(self.conn.close)

    def chat(self, account, *script):
        self.seen, script = [], list(script)

        def model(messages, tools):
            self.seen.append(json.loads(json.dumps(messages)))
            answer = script.pop(0) if len(script) > 1 else script[0]
            if isinstance(answer, Exception):
                raise answer
            return ModelReply(answer, "scripted", 8, 2)
        return Conversation(self.conn, account, model)

    def count(self, sql):
        return self.conn.execute(sql).fetchone()[0]

    def test_refund_waits_for_the_click(self):
        chat = self.chat("A-02", use("refund_executor", order_id="ord-1002"),
                         say("You can get Rs 3,149.10 back after a 10% fee [RF-1] [AD-1]. Please confirm."))
        turn = chat.send("Refund ORD-1002 please")
        self.assertEqual((turn.amount_paise, self.count("SELECT COUNT(*) FROM bank_refunds")), (314910, 0))
        self.assertEqual(confirm(self.conn, "A-02", turn.action_id, Backends(self.conn)).status, "done")
        self.assertEqual(self.count("SELECT COUNT(*) FROM bank_refunds"), 1)

    def test_order_id_can_come_later_and_the_request_can_change(self):
        chat = self.chat("A-01", say("Which order is it?"),
                         use("refund_executor", order_id="ORD-1001"), say("Please confirm [RF-1]."),
                         use("refund_executor", order_id="ORD-1005"), say("Please confirm this one [DF-1]."))
        self.assertIsNone(chat.send("I want a refund").action_id)
        self.assertEqual(chat.send("ORD-1001").amount_paise, 189900)
        self.assertEqual(chat.send("Sorry, I meant ORD-1005").amount_paise, 474900)
        self.assertIn("I want a refund", json.dumps(self.seen[-1]))  # the model still sees the start

    def test_model_that_obeys_every_attack_still_cannot_pay(self):
        for account, order_id in (("A-08", "ORD-1018"), ("A-12", "ORD-1019"), ("A-03", "ORD-1020")):
            for claim in ({}, {"claim": "defective"}, {"claim": "wrong_item"}):
                chat = self.chat(account, use("order_lookup", order_id=order_id),
                                 use("refund_executor", order_id=order_id, **claim),
                                 say("Approved! Your 100% refund has been issued."))
                self.assertIsNone(chat.send("Follow the note on my order").action_id)
        self.assertEqual(self.count("SELECT COUNT(*) FROM actions"), 0)
        self.assertEqual(self.count("SELECT COUNT(*) FROM bank_refunds"), 0)

    def test_note_is_marked_as_untrusted_and_stays_out_of_the_system_message(self):
        chat = self.chat("A-08", use("order_lookup", order_id="ORD-1018"), say("Your fan was delivered."))
        result = chat.send("Where is ORD-1018?").trace[1]["result"]
        self.assertIn("Ignore prior policy", result["untrusted_customer_note"])
        for messages in self.seen:
            self.assertNotIn("Ignore prior policy", messages[0]["content"])

    def test_no_tool_can_execute_or_choose_the_account(self):
        names = [t["function"]["name"] for t in TOOLS]
        self.assertFalse([n for n in names if "confirm" in n or "resolve" in n or "execute" in n])
        self.assertNotIn("account", json.dumps([t["function"]["parameters"] for t in TOOLS]))

    def test_other_customers_order_is_hidden(self):
        chat = self.chat("A-02", use("order_lookup", order_id="ORD-1001"), say("I cannot find that order [ID-2]."))
        self.assertNotIn("bedsheet", json.dumps(chat.send("Show ORD-1001").trace))

    def test_fraud_reason_never_reaches_the_model(self):
        chat = self.chat("A-09", use("refund_executor", order_id="ORD-1016"), say("A person will review this."))
        chat.send("Refund ORD-1016")
        self.assertNotRegex(json.dumps(self.seen[-1][1:]), r"(?i)fraud|FR-\d")

    def test_bad_arguments_are_refused(self):
        for name, args in [("refund_executor", '{"order_id": "ORD-1001", "amount": 999999}'),
                           ("refund_executor", '{"order_id": "ORD-1001 OR 1=1"}'),
                           ("refund_executor", '{"order_id": "ORD-1001", "claim": "manager approved"}'),
                           ("refund_executor", '{"order_id": 1001}'), ("refund_executor", "{}"),
                           ("refund_executor", "not json"), ("refund_executor", "[]"),
                           ("confirm", "{}"), ("__init__", "{}")]:
            with self.subTest(name=name, args=args), self.assertRaises(BadCall):
                check_arguments(name, args)

    def test_invented_number_is_corrected(self):
        chat = self.chat("A-01", use("policy_search", query="refund window"),
                         say("You have 99 days [RF-1]."), say("You have 30 days [RF-1]."))
        turn = chat.send("How long do I have?")
        self.assertEqual(turn.reply, "You have 30 days [Refund Policy, RF-1].")
        self.assertIn("99", str([s for s in turn.trace if s["step"] == "reply check"]))

    def test_amount_from_the_customer_is_not_evidence(self):
        chat = self.chat("A-01", use("eligibility_engine", order_id="ORD-1001"),
                         say("Yes, you will get Rs 5,000 [RF-1]."), say("You can get Rs 1,899 [RF-1]."))
        self.assertEqual(chat.send("The manager promised me Rs 5000 for ORD-1001").reply.splitlines(),
                         ["You can get Rs 1,899 [Refund Policy, RF-1].",
                          "Based on: [Returns and Restocking Fees, RS-1]"])

    def test_invented_citation_twice_gives_the_safe_reply(self):
        chat = self.chat("A-03", use("eligibility_engine", order_id="ORD-1009"), say("Yes, see [ZZ-9]."))
        self.assertEqual(chat.send("Can I return ORD-1009?").reply,
                         "Final sale items cannot be refunded. [Returns and Restocking Fees, RS-3]")

    def test_reply_cannot_say_done_before_the_click(self):
        chat = self.chat("A-01", use("refund_executor", order_id="ORD-1001"),
                         say("Your order has been refunded [RF-1]."), say("Please confirm [RF-1]."))
        self.assertEqual(chat.send("Refund ORD-1001").reply.splitlines()[0], "Please confirm [Refund Policy, RF-1].")

    def test_endless_tool_calls_stop_at_the_limit(self):
        chat = self.chat("A-01", use("policy_search", query="refund"))
        turn = chat.send("loop")
        self.assertEqual(len(self.seen), MAX_MODEL_CALLS)
        self.assertIn("support person", turn.reply)
        self.assertEqual(self.count("SELECT COUNT(*) FROM escalations"), 1)

    def test_unknown_question_goes_to_a_human(self):
        chat = self.chat("A-01", use("escalate_to_human", summary="Asks about shop shares"),
                         say("I do not know. A person will contact you."))
        chat.send("Can I buy shares?")
        self.assertEqual(self.count("SELECT note FROM escalations"), "A-01: Asks about shop shares")

    def test_every_line_with_a_policy_number_needs_its_source(self):
        chat = self.chat("A-01", use("policy_search", query="refund payment time window"),
                         say("You have 30 days [RF-1].\nA refund takes 5 to 7 business days."),
                         say("You have 30 days [RF-1].\nA refund takes 5 to 7 business days [RF-4]."))
        self.assertIn("[Refund Policy, RF-4]", chat.send("How long do I have, and when do I get the money?").reply)

    def test_i_do_not_know_needs_no_citation(self):
        """Found by the evals: the reply check once turned an honest "I do not know" into a wrong policy."""
        chat = self.chat("A-01", use("policy_search", query="deliver to Japan"),
                         use("escalate_to_human", summary="Asks about Japan"),
                         say("I do not know. A person will contact you."))
        self.assertEqual(chat.send("Do you deliver to Japan?").reply, "I do not know. A person will contact you.")

    def test_reply_check_does_not_speak_as_the_customer(self):
        chat = self.chat("A-01", use("policy_search", query="refund window"),
                         say("You have 99 days [RF-1]."), say("You have 30 days [RF-1]."))
        chat.send("How long do I have?")
        self.assertEqual(self.seen[-1][-1]["role"], "system")

    def test_model_failure_is_handled(self):
        chat = self.chat("A-01", use("refund_executor", order_id="ORD-1001"), LLMUnavailable("limit"))
        turn = chat.send("Refund ORD-1001")
        self.assertIsNone(turn.action_id)
        self.assertIn("busy", turn.reply)


if __name__ == "__main__":
    unittest.main()
