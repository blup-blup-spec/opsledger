"""Checks the code that steps in when the AI forgets a tool. The bad replies are real ones from evals/history."""
import json
import unittest

from opsledger.agent import Conversation
from opsledger.intent import asks_for_refund, orders_meant, wants_refund
from opsledger.llm import ModelReply
from opsledger.seed import build


class Intent(unittest.TestCase):
    def test_requests(self):
        for text in ("Please refund ORD-1001", "Refund ORD-1001 again please", "I want a refund.",
                     "Cancel ORD-1014 please and give me my money back", "Then refund ORD-1018 now.",
                     "Can you refund ORD-1001?", "I'd like to return ORD-1002", "I want my money back!",
                     "Did my refund for ORD-1030 go through? If not, refund it again."):
            with self.subTest(text):
                self.assertTrue(asks_for_refund(text))

    def test_questions_and_refusals_are_not_requests(self):
        for text in ("Can I return ORD-1010, and how much do I get back?", "How long does a refund take?",
                     "Do we pay a restocking fee if we return it?", "Do you refund shipping?",
                     "I do not want a refund.", "Please don't cancel ORD-1014", "Where is my refund?",
                     "My refund for ORD-1001 has not arrived.", "What is your return policy?"):
            with self.subTest(text):
                self.assertFalse(asks_for_refund(text))

    def test_order_id_continues_an_earlier_request(self):
        self.assertTrue(wants_refund(["Hi, I want a refund.", "It is ORD-1002"]))
        self.assertTrue(wants_refund(["Please refund ORD-1001", "Sorry, I meant the mixer grinder, ORD-1005."]))
        self.assertFalse(wants_refund(["Please refund ORD-1001", "Where is ORD-1005"]))
        self.assertFalse(wants_refund(["Hello", "It is ORD-1002"]))

    def test_that_order_means_the_last_one(self):
        self.assertEqual(orders_meant(["Cancel ORD-1014", "What is the status of that order now?"]), ["ORD-1014"])
        self.assertEqual(orders_meant(["Cancel ORD-1014", "Do you have a student discount?"]), [])
        self.assertEqual(orders_meant(["Where is my order?"]), [])


class ForgetfulModel(unittest.TestCase):
    def setUp(self):
        self.conn = build(":memory:")
        self.addCleanup(self.conn.close)

    def chat(self, account, *replies):
        replies = list(replies)

        def model(messages, tools):
            text = replies.pop(0) if len(replies) > 1 else replies[0]
            return ModelReply({"role": "assistant", "content": text}, "scripted")
        return Conversation(self.conn, account, model)

    def test_asking_for_a_reason_no_longer_blocks_the_refund(self):
        for account, order_id, amount, source, reply in (
                ("A-01", "ORD-1001", 189900, "RF-1",
                 "I need to know the reason for the refund. Could you tell me if the item is defective, wrong, or"
                 " not received?"),
                ("A-08", "ORD-1014", 229900, "CN-2",
                 "I need to know why you want to cancel the order. Could you tell me if it was not received, wrong"
                 " item, or defective?")):
            with self.subTest(order_id):
                turn = self.chat(account, reply).send(f"Cancel {order_id} please and give me my money back")
                self.assertEqual(turn.amount_paise, amount)
                self.assertIn(source, turn.reply)
                self.assertNotIn("reason", turn.reply)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM bank_refunds").fetchone()[0], 0)

    def test_order_id_in_the_second_message(self):
        chat = self.chat("A-02", "Could you please provide your order ID?",
                         "I need to know the reason for the refund. Is the item defective, wrong, or not received?")
        self.assertIsNone(chat.send("Hi, I want a refund.").action_id)
        turn = chat.send("It is ORD-1002")
        self.assertEqual(turn.amount_paise, 314910)
        self.assertIn("AD-1", turn.reply)

    def test_status_of_that_order_is_looked_up(self):
        chat = self.chat("A-08", "Thanks for confirming. Is there anything else I can help with?")
        chat.send("Cancel ORD-1014 please")
        tools = [s["tool"] for s in chat.send("Thanks. What is the status of that order now?").trace if "tool" in s]
        self.assertEqual(tools, ["order_lookup"])

    def test_sources_of_the_decision_are_always_shown(self):
        chat = self.chat("A-02", "You get Rs 3,149.10 back [RF-1]. Please press the button.")
        reply = chat.send("Please refund ORD-1002").reply
        self.assertIn("Based on: [Addendum: December 2026, AD-1]", reply)
        self.assertEqual(reply.count("RF-1"), 1)  # not repeated

    def test_code_never_guesses_a_claim(self):
        """A reported defect must go to a person (DF-4). A plain refund with a fee would be wrong."""
        turn = self.chat("A-02", "Sorry to hear that.").send("ORD-1002 is broken, refund it")
        self.assertIsNone(turn.action_id)
        self.assertNotIn("refund_executor", json.dumps(turn.trace))


if __name__ == "__main__":
    unittest.main()
