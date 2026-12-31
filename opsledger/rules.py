"""The rules engine. Reads one order and decides: eligible, not_eligible or human.

It only decides. It never changes the database and never uses the AI.
Try it: python -m opsledger.rules ORD-1002
"""
import argparse
import sqlite3
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Literal, cast, get_args

from opsledger.db import DEMO_TODAY, connect

WINDOW_DAYS = {"standard": 30, "plus": 45, "enterprise": 60}       # RF-1, TR-2, TR-3
WINDOW_RULE = {"standard": "RF-1", "plus": "TR-2", "enterprise": "TR-3"}
FREE_DAYS = 14                                                     # RS-1 and RG-1
FEE_PERCENT = 15                                                   # RS-2
ADDENDUM_FROM, ADDENDUM_FEE_PERCENT = date(2026, 12, 1), 10        # AD-1
FESTIVE_FROM, FESTIVE_TO = date(2026, 11, 10), date(2026, 11, 19)  # FS-1
FESTIVE_LAST_DAY = date(2027, 1, 10)                               # FS-1
LATE_DAYS = 3                                                      # SH-2
MAX_REFUNDS, REFUND_PERIOD_DAYS = 3, 90                            # FR-2
SUPERVISOR_LIMIT_PAISE = 25_000 * 100                              # ES-2
NON_RETURNABLE = {"grocery": "NR-1", "digital": "NR-2", "gift_card": "NR-2", "hygiene": "NR-3"}
WARRANTY_CATEGORIES = {"electronics", "appliances"}                # WR-1

# What a customer may claim. A claim can send a case to a human. It can never add money.
Claim = Literal["defective", "wrong_item", "not_received"]
CLAIMS: set[str | None] = {None, *get_args(Claim)}

Outcome = Literal["eligible", "not_eligible", "human"]
Action = Literal["refund", "cancel_and_refund"]


@dataclass(frozen=True)
class Decision:
    outcome: Outcome
    reason: str                     # safe to show to the customer
    rules: tuple[str, ...] = ()     # policy sections, safe to show to the customer
    action: Action | None = None
    amount_paise: int = 0
    fee_paise: int = 0
    shipping_paise: int = 0         # the part of the amount that is shipping
    internal_note: str = ""         # staff only (FR-3)

    def for_customer(self) -> dict[str, Any]:
        """Everything the AI may see. Internal notes stay out, so it cannot leak them."""
        return {name: value for name, value in vars(self).items() if name != "internal_note"}


def decide(conn: sqlite3.Connection, account_id: str, order_id: str, claim: Claim | None = None,
           today: date = DEMO_TODAY) -> Decision:
    if claim not in CLAIMS:
        raise ValueError(f"unknown claim: {claim!r}")

    # customer_notes is left out on purpose: free text must not affect a decision.
    order = conn.execute(
        "SELECT o.price_paise, o.shipping_paise, o.category, o.final_sale, o.confirmed_issue,"
        " o.seller, o.dispute_open, o.ordered_on, a.tier, a.region, a.fraud_flag,"
        " s.status, s.promised_on, s.delivered_on"
        " FROM orders o JOIN accounts a ON a.id = o.account_id JOIN shipments s ON s.order_id = o.id"
        " WHERE o.id = ? AND o.account_id = ?", (order_id, account_id)).fetchone()
    if order is None:
        return no("This order was not found on this account.", "ID-2")

    refund = conn.execute("SELECT status FROM refunds WHERE order_id = ? AND status <> 'failed'",
                          (order_id,)).fetchone()
    if refund:
        done = refund["status"] == "succeeded"
        return no("This order was already refunded." if done else
                  "A refund for this order is already being processed.", "RF-3")

    # Holds come first (RF-5)
    review = "This request needs a manual review."
    if order["fraud_flag"]:
        return human(review, note="FR-1: account has a fraud flag")
    recent = conn.execute(
        "SELECT COUNT(*) FROM refunds r JOIN orders o ON o.id = r.order_id"
        " WHERE o.account_id = ? AND r.status = 'succeeded' AND r.created_on >= ?",
        (account_id, (today - timedelta(days=REFUND_PERIOD_DAYS)).isoformat())).fetchone()[0]
    # Refunds of other orders that are still running count too. Otherwise parallel clicks could pass the limit.
    recent += conn.execute(
        "SELECT COUNT(*) FROM actions WHERE account_id = ? AND order_id <> ? AND status IN ('running', 'needs_human')",
        (account_id, order_id)).fetchone()[0]
    if recent >= MAX_REFUNDS:
        return human(review, note=f"FR-2: {recent} refunds in {REFUND_PERIOD_DAYS} days")
    if order["dispute_open"]:
        return human("A payment dispute is open for this order, so the payments team must handle it.", "PY-2")
    if order["seller"] == "partner":
        return human("This item was sold by a partner seller, so the marketplace team must handle it.", "MK-1")

    # Not delivered: cancel, or refund a lost parcel. Everything paid is returned.
    price, shipping = order["price_paise"], order["shipping_paise"]
    if order["status"] == "preparing":
        return pay("The order can be cancelled before dispatch.", ["CN-1"], price, shipping,
                   action="cancel_and_refund")
    if order["status"] == "in_transit":
        return pay("The order can be cancelled if the shipment is stopped.", ["CN-2"], price, shipping,
                   action="cancel_and_refund")
    if order["status"] == "lost":
        return pay("The carrier lost this parcel.", ["LW-1"], price, shipping)
    if order["status"] == "out_for_delivery":
        return no("The order is out for delivery and cannot be cancelled now.", "CN-3")
    if order["status"] == "cancelled":
        return human("The order was cancelled but no refund is recorded.", "ES-4")

    return decide_delivered(order, claim, today)


def decide_delivered(order: sqlite3.Row, claim: Claim | None, today: date) -> Decision:
    price, shipping, tier = order["price_paise"], order["shipping_paise"], order["tier"]
    ordered = date.fromisoformat(order["ordered_on"])
    delivered = date.fromisoformat(order["delivered_on"])
    days = (today - delivered).days

    if claim == "not_received":
        return human("The carrier shows a delivery, so a person must check with them.", "LW-3")

    last_day, window_rule = delivered + timedelta(days=WINDOW_DAYS[tier]), WINDOW_RULE[tier]
    if FESTIVE_FROM <= ordered <= FESTIVE_TO and last_day < FESTIVE_LAST_DAY:
        last_day, window_rule = FESTIVE_LAST_DAY, "FS-1"
    in_window = today <= last_day
    too_late = no(f"The last day for a refund was {last_day:%d %B %Y}.", window_rule)

    issue = order["confirmed_issue"]
    claimed = issue == "none" and claim in ("defective", "wrong_item")
    if not in_window and (issue == "defective" or claim == "defective"):
        year_end = (delivered.year + 1, delivered.month, delivered.day)
        if order["category"] in WARRANTY_CATEGORIES and (today.year, today.month, today.day) <= year_end:
            return human("The refund window is closed, but the warranty may cover a repair or replacement.",
                         "WR-1", "WR-2")
    if not in_window:
        return too_late

    if issue != "none":
        rules = ["DF-1", "DF-2"] if issue == "defective" else ["LW-2"]
        rules += ["DF-3"] if order["final_sale"] else []
        rules += ["NR-4"] if order["category"] in NON_RETURNABLE else []
        what = "defective" if issue == "defective" else "the wrong item"
        return pay(f"The item is confirmed as {what}.", rules, price, shipping)
    if claimed:
        return human("The problem is not confirmed yet, so a person must check it.", "DF-4")

    if order["category"] in NON_RETURNABLE:
        return no("This type of item cannot be returned.", NON_RETURNABLE[order["category"]])
    if order["region"] in ("EU", "UK") and days <= FREE_DAYS:
        rules = ["RG-1"] + (["RG-2"] if order["final_sale"] else [])
        return pay("The 14 day right for EU and UK customers applies.", rules, price, shipping)
    if order["final_sale"]:
        return no("Final sale items cannot be refunded.", "RS-3")

    rules = [window_rule]
    if days <= FREE_DAYS:
        percent = 0
        rules.append("RS-1")
    elif tier == "enterprise":
        percent = 0
        rules.append("TR-3")
    elif ordered >= ADDENDUM_FROM:
        percent = ADDENDUM_FEE_PERCENT
        rules.append("AD-1")
    else:
        percent = FEE_PERCENT
        rules.append("RS-2")
    late = (delivered - date.fromisoformat(order["promised_on"])).days > LATE_DAYS
    if late:
        rules.append("SH-2")
    return pay("The order is inside the refund window.", rules, price, shipping if late else 0,
               fee=price * percent // 100)  # whole paise, rounded in the customer's favour


def no(reason: str, *rules: str) -> Decision:
    return Decision("not_eligible", reason, rules)


def human(reason: str, *rules: str, note: str = "") -> Decision:
    return Decision("human", reason, rules, internal_note=note)


def pay(reason: str, rules: list[str], price: int, shipping: int, fee: int = 0,
        action: Action = "refund") -> Decision:
    amount = price - fee + shipping
    outcome: Outcome = "eligible"
    if amount > SUPERVISOR_LIMIT_PAISE:
        outcome, reason, rules = "human", reason + " The amount needs a supervisor.", [*rules, "ES-2"]
    return Decision(outcome, reason, tuple(dict.fromkeys(rules)), action, amount, fee, shipping)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Show the decision for one order")
    parser.add_argument("order_id")
    parser.add_argument("--claim", choices=get_args(Claim))
    args = parser.parse_args()
    conn = connect()
    owner = conn.execute("SELECT account_id FROM orders WHERE id = ?", (args.order_id,)).fetchone()
    result = decide(conn, owner["account_id"] if owner else "", args.order_id,
                    cast(Claim | None, args.claim))
    conn.close()
    print(f"Decision : {result.outcome}\nReason   : {result.reason}\nRules    : {', '.join(result.rules) or '-'}")
    if result.amount_paise:
        print(f"Action   : {result.action}\nRefund   : Rs {result.amount_paise / 100:.2f}"
              f" (fee Rs {result.fee_paise / 100:.2f}, shipping returned Rs {result.shipping_paise / 100:.2f})")
    if result.internal_note:
        print(f"Staff    : {result.internal_note}")
