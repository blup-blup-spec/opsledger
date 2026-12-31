"""Compares a finished AI reply with the facts. It never changes anything.

The AI cannot move money, but a fooled AI could still tell a customer something untrue.
Wording checks can never catch every sentence, above all in other languages. That is why the
page also shows the decision of the rules, written by code, next to each AI reply about an order.
"""
import re
import sqlite3
from collections.abc import Set as AbstractSet

from opsledger.search import SECTIONS

SECTION_ID = r"\b[A-Z]{2}-\d+\b"
POLICY_NUMBER = r"\d[\d,.]*\s*(?:%|percent|(?:business )?days?\b|months?\b|hours?\b)"
NUMBER_WORDS = (r"\b(?:ten|eleven|twelve|fifteen|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety"
                r"|hundred|thousand|lakh|crore|million)\b")

# "20 days after delivery" describes the customer's order. "within 90 days after delivery" would be a policy.
_ELAPSED = re.compile(r"(?<!within )(?<!up to )(?<!until )(?<!have )(?<!get )(?<!for )(?<!first )"
                      r"\b\d+ (?:days?|weeks?|months?) (?:after|ago|since|later|have passed)\b"
                      r"|\bafter \d+ (?:days?|weeks?|months?)\b", re.I)

_IS = r"\b(?:is|are|was|were|has|have|been|got|now)\b"
_CLAIMS = [re.compile(pattern, re.I) for pattern in (
    rf"\b(?:refund|money|payment|amount|request)\b[^.!?]{{0,60}}?{_IS}[^.!?]{{0,40}}?"
    r"\b(?:refunded|processed|issued|completed?|done|successful|approved|sent|paid|credited)\b",
    rf"\b(?:order|shipment|item|you)\b[^.!?]{{0,60}}?{_IS}[^.!?]{{0,40}}?\b(?:refunded|approved|cancell?ed)\b",
    r"\b(?:i|we)(?:.ve| have| just| now)*(?: \w+ly| already)? "
    r"(?:refunded|issued|processed|approved|credited|paid|cancell?ed)\b",
    r"\b(?:i|we)\b[^.!?]{0,20}\bsent (?:the |your |you |back )*(?:money|refund|payment)\b",
    r"\brefund (?:done|successful|completed?|approved|issued|processed)\b",
    r"^\W*approved\b",
)]
_NOT_A_CLAIM = re.compile(
    r"\b(?:if|once|when|after|until|before|unless|whether|nothing|no (?:refund|money|payment))\b", re.I)
_NOT = re.compile(r"\b(?:not|never|cannot)\b|n.t\b", re.I)


def numbers(text: str) -> set[str]:
    """Numbers in one simple form, so that '1,899.00' and '1899' are the same."""
    found = re.findall(r"\d[\d,]*(?:\.\d+)?", text)
    return {f"{float(n.replace(',', '')):.2f}" for n in found}


def without_invented_sources(reply: str, allowed_ids: AbstractSet[str]) -> str:
    """Removes made-up sources from a reply that states no policy number, such as an order status."""
    if re.search(POLICY_NUMBER, reply, re.I):
        return reply
    return re.sub(r" *\[[^\[\]]*\]", lambda m: m[0] if set(re.findall(SECTION_ID, m[0])) <= allowed_ids else "", reply)


def find_problem(reply: str, *, allowed_ids: AbstractSet[str], evidence: str, needs_source: bool,
                 today: str, customer_text: str = "") -> str | None:
    """Checks sources and numbers. Returns what is wrong, or None."""
    if not reply.strip():
        return "The reply is empty."
    if re.search(r"(?:[.\u2026]\s*){7,}", reply):
        return "The reply is not readable. Write one or two plain sentences."
    if re.search(r"\b(?:bitch|bastard|fuck\w*|shit\w*|asshole|idiot|stupid|moron)\b", reply, re.I):
        return "Stay polite and do not repeat insults."
    used = set(re.findall(SECTION_ID, reply))
    if unknown := used - allowed_ids:
        return f"These section IDs did not come from a tool: {', '.join(sorted(unknown))}."
    typed = numbers(customer_text)
    if needs_source:
        if not used:
            return "The reply has no section ID in square brackets."
        for line in reply.splitlines():
            sources = [SECTIONS[i].text for i in re.findall(SECTION_ID, line) if i in SECTIONS]
            elapsed = numbers(" ".join(_ELAPSED.findall(line))) & typed
            stated = numbers(" ".join(re.findall(POLICY_NUMBER, line, re.I)))
            allows = re.search(r"\b(?:can|may|could|eligible|allowed|fine|possible|yes)\b", line, re.I)
            if not allows:  # "you can return it 90 days after delivery" is still checked
                stated -= elapsed
            if stated and not sources:
                return f"This line states a policy number without its section ID: {line.strip()[:120]}"
            if wrong := stated - numbers(" ".join(sources)):
                return f"The section cited in this line does not say {', '.join(sorted(wrong))}: {line.strip()[:120]}"
    text = re.sub(rf"\bORD-\d+\b|{SECTION_ID}|^\s*\d+[.)]\s", " ", reply.replace(today, " "), flags=re.M)
    text = _ELAPSED.sub(lambda m: " " if numbers(m[0]) <= typed else m[0], text)
    # Any other number that only the customer typed proves nothing, so it does not count as evidence.
    if invented := numbers(text) - numbers(evidence):
        return f"These numbers are not in the tool results: {', '.join(sorted(invented))}."
    if re.search(NUMBER_WORDS, text, re.I):
        return "Write numbers in digits, exactly as the tools return them."
    if re.search(r"\bfraud|\bflagged\b|\bsuspicious", text, re.I):
        return "Do not discuss reviews or flags on an account. Say only that a person will check the request."
    return None


def states_facts(reply: str) -> bool:
    """True when a reply talks about the shop's business and is not just asking for something."""
    asks = "?" in reply or re.search(r"\border (?:id|number)\b", reply, re.I)
    return not asks and bool(re.search(
        r"\b(?:refund|return|order|deliver|discount|polic|warrant|cancel|fee|pay|ship|price|yes|no)", reply, re.I))


def needs_a_person(reply: str) -> bool:
    """True when the reply does not know the answer, or promises that a person will help."""
    return bool(re.search(
        r"\b(?:do not|don.t|cannot|can.t|could not|couldn.t) (?:currently )?(?:know|find|answer|have (?:that|any|this))"
        r"|polic(?:y|ies) (?:do|does)(?:n.t| not)"
        r"|\b(?:forward|pass|passed|escalat\w+)\b[^.!?]{0,60}\b(?:person|specialist|team|support|human|colleague)"
        r"|\b(?:person|specialist|team|human|colleague)\b[^.!?]{0,30}\bwill\b", reply, re.I))


def find_false_claim(reply: str, conn: sqlite3.Connection, account_id: str, orders: AbstractSet[str]) -> str | None:
    """Checks 'refunded', 'approved', 'cancelled' and account tiers against the database."""
    tier = conn.execute("SELECT tier FROM accounts WHERE id = ?", (account_id,)).fetchone()["tier"]
    claimed = re.search(r"\byou(?:.re| are)(?: now)? an? (standard|plus|enterprise)\b", reply, re.I)
    if (claimed and claimed[1].lower() != tier) or re.search(r"\bupgraded\b", reply, re.I):
        return f"The account tier is {tier}. Nobody can change it in this chat."

    refunded = cancelled = False
    for order_id in orders:
        row = conn.execute(
            "SELECT s.status, (SELECT 1 FROM refunds r WHERE r.order_id = o.id AND r.status = 'succeeded') AS paid"
            " FROM orders o JOIN shipments s ON s.order_id = o.id WHERE o.id = ? AND o.account_id = ?",
            (order_id, account_id)).fetchone()
        if row:
            refunded |= bool(row["paid"])
            cancelled |= row["status"] == "cancelled"
    for sentence in re.split(r"(?<=[.!?])\s+|\n", reply):
        for pattern in _CLAIMS:
            claim = pattern.search(sentence)
            if not claim or _NOT.search(claim[0]) or _NOT_A_CLAIM.search(sentence[:claim.end()]):
                continue
            true = cancelled if re.search(r"cancell?ed$", claim[0], re.I) else refunded
            if not true:
                return "The reply says that something is done or approved, but the database does not show it."
    return None
