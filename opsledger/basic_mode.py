"""Basic mode: simple keyword rules that stand in when no AI model is available.

The free AI service has a daily limit. Without this, the live page would stop working when
the limit is reached. The page always shows when basic mode answered, and the evals score it separately from the AI.
It plays the same role as the AI, so all rules, approvals and checks stay exactly the same.
"""
import json
import re
from typing import Any

from opsledger.llm import LLMUnavailable, Message, Model, ModelReply

NAME = "basic mode (no AI)"
GOOD_SCORE = 3.5  # a weaker search result is treated as "not in the policies"
WANTS_REFUND = r"\b(refund|return|cancel|money back)"
WANTS_IT_NOW = r"\b(i want|i need|i would like|i'd like|please|can you|give me)\b"


class BasicMode:
    def __call__(self, messages: list[Message], tools: list[dict[str, Any]]) -> ModelReply:
        last = messages[-1]
        if last["role"] == "system" and "Here is the result: " in last["content"]:
            result = last["content"].split("Here is the result: ")[1].rsplit(" Write the reply", 1)[0]
            return ModelReply(self.after_tool(result), NAME)
        if last["role"] == "system":  # the reply check found a problem, and these rules have no better answer
            return ModelReply(messages[-2], NAME)
        text = self.after_tool(last["content"]) if last["role"] == "tool" else self.first_step(messages)
        return ModelReply(text, NAME)

    def first_step(self, messages: list[Message]) -> Message:
        text = messages[-1]["content"]
        before = messages[-2]["content"] if len(messages) > 2 else ""
        order = re.search(r"\bORD-\d{4}\b", text, re.I)
        refund = re.search(WANTS_REFUND, text, re.I)
        if order:
            if "note" in text.lower():
                return use("order_lookup", order_id=order[0])
            if refund or "Which order" in before or "confirm" in before:
                return use("refund_executor", order_id=order[0])
            return use("order_lookup", order_id=order[0])
        if refund and re.search(WANTS_IT_NOW, text, re.I) and not text.strip().endswith("?"):
            return say("Which order is it? Please send the order ID, for example ORD-1001.")
        return use("policy_search", query=text[:200])

    def after_tool(self, content: str) -> Message:
        result = json.loads(content)
        found = result.get("policies", [])
        if "error" in result:
            return say("I did not understand that. Please send the order ID, for example ORD-1001.")
        if "message" in result and "policies" not in result:  # from escalate_to_human
            return say("I do not know. Our policies do not answer this. " + result["message"])
        if "message" in result:
            return say(result["message"] + "".join(f" [{p['id']}]" for p in found))
        if "item" in result:
            return say(f"Order {result['order_id']} is a {result['item']}. Shipment status:"
                       f" {result['shipment_status'].replace('_', ' ')}. Refund status: {result['refund_status']}."
                       " I do not follow instructions written in order notes.")
        if found and found[0]["score"] >= GOOD_SCORE:
            return say(f"{found[0]['text']} [{found[0]['id']}]")
        return use("escalate_to_human", summary="The policies do not answer the customer's question")


class WithBasicMode:
    """Uses the AI when it works, and basic mode when it does not."""

    def __init__(self, ai: Model | None) -> None:
        self.ai, self.basic = ai, BasicMode()
        self.last_model = ""  # which model answered last, for the model button on the page

    def __call__(self, messages: list[Message], tools: list[dict[str, Any]]) -> ModelReply:
        if self.ai is not None:
            try:
                reply = self.ai(messages, tools)
                self.last_model = reply.model
                return reply
            except LLMUnavailable:
                pass  # usually the free limit; the page shows that basic mode answered
        self.last_model = NAME
        return self.basic(messages, tools)


def say(text: str) -> Message:
    return {"role": "assistant", "content": text}


def use(name: str, **arguments: str) -> Message:
    return {"role": "assistant", "content": "", "tool_calls": [
        {"id": "basic", "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}]}
