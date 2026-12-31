"""Reads two simple things from the customer's own words, in code.

The AI normally does this. When it forgets, agent.py uses these rules, and basic mode always does.
They know English only. A wrong guess is safe: it can prepare an approval, but only a person can approve.
"""
import re

ORDER_ID = r"\bORD-\d{4}\b"
REFUND = r"\b(?:refund|return|cancel|money back)"
_COMMAND = re.compile(  # "refund ORD-1001", "then cancel it", "can you refund me"
    r"(?:^|[,:]\s*|\b(?:please|then|so|and|now|just|(?:can|could|would|will) you(?: please)?)\s+)"
    r"(?:refund|return|cancel)\b", re.I)
_WISH = re.compile(  # "I want a refund", "give me my money back"
    r"\b(?:want|need|would like|.d like|give me|get me)\b[^.!?]*\b(?:refund|return|cancel|money back)\b", re.I)
_REFUSAL = re.compile(r"\b(?:not|never|don.?t) (?:want|need|refund|return|cancel|give)\b", re.I)
_OTHER_TOPIC = re.compile(r"\b(?:look up|show|status|where|when|track|note|deliver\w*)\b", re.I)


def asks_for_refund(text: str) -> bool:
    """True for a request, such as "refund ORD-1001". False for a question, such as "can I return it?"."""
    for sentence in re.split(r"(?<=[.!?])\s+|\n", text.strip()):
        if _REFUSAL.search(sentence):
            continue
        command = _COMMAND.search(sentence)
        if command and (not sentence.endswith("?") or " you" in command[0].lower()):
            return True
        if _WISH.search(sentence) and not sentence.endswith("?"):
            return True
    return False


def wants_refund(said: list[str]) -> bool:
    """Looks at the last message. "It is ORD-1002" continues a refund that was asked for earlier."""
    last = said[-1]
    if asks_for_refund(last):
        return True
    continues = re.search(ORDER_ID, last, re.I) and "?" not in last and len(last.split()) <= 12
    return bool(continues and not _OTHER_TOPIC.search(last) and not _REFUSAL.search(last)
                and any(asks_for_refund(text) for text in said[:-1]))


def orders_meant(said: list[str]) -> list[str]:
    """The order IDs in the last message, or the latest earlier one for "the status of that order"."""
    named = re.findall(ORDER_ID, said[-1].upper())
    if named:
        return list(dict.fromkeys(named))
    if re.search(r"\b(?:status|where|arriv\w+|happen\w*)\b", said[-1], re.I) and re.search(
            r"\b(?:it|(?:that|this|the|my) (?:order|parcel|shipment))\b", said[-1], re.I):
        return re.findall(ORDER_ID, " ".join(said[:-1]).upper())[-1:]
    return []
