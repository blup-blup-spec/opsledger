"""The refund executor. Carries out an approved action once, and recovers when a step fails.

propose()  asks the rules engine and prepares an action. No order, shipment or refund changes.
confirm()  is the approval click. Only this starts the work. The AI must never get this function.
resolve()  lets staff continue a stuck case safely.
recover_interrupted()  runs at startup and finds work that a crash left half done.

Try it: python -m opsledger.executor ORD-1029 --chaos
"""
import argparse
import logging
import random
import secrets
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from typing import Literal

from opsledger.backends import Backends, Rejected, ServiceBusy, ServiceTimeout
from opsledger.db import DEMO_TODAY, connect
from opsledger.rules import Claim, decide

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 3
FIRST_WAIT_SECONDS = 0.5


Sleep = Callable[[float], object]
Answer = Literal["ok", "rejected", "unknown"]


@dataclass(frozen=True)
class Result:
    status: str                    # same words as actions.status, or not_eligible, human, not_found
    message: str                   # safe to show to the customer
    rules: tuple[str, ...] = ()
    action_id: str | None = None
    amount_paise: int = 0


def propose(conn: sqlite3.Connection, account_id: str, order_id: str, claim: Claim | None = None,
            today: date = DEMO_TODAY) -> Result:
    live = conn.execute("SELECT * FROM actions WHERE order_id = ? AND account_id = ?"
                        " AND status IN ('running', 'needs_human')", (order_id, account_id)).fetchone()
    if live:
        return describe(conn, live["id"])

    d = decide(conn, account_id, order_id, claim, today)
    if d.outcome == "human":
        with conn:
            escalate(conn, order_id, None, d.internal_note or f"{', '.join(d.rules)}: {d.reason}")
        return Result("human", d.reason, d.rules)
    if d.outcome != "eligible":
        return Result(d.outcome, d.reason, d.rules)

    # The key belongs to the order, not to the click. Every proposal, retry and crash
    # recovery for this refund sends the same key. It changes only after a clear rejection.
    rejected = conn.execute("SELECT COUNT(*) FROM refunds WHERE order_id = ? AND status = 'failed'",
                            (order_id,)).fetchone()[0]
    action_id = secrets.token_hex(8)
    with conn:
        conn.execute("INSERT INTO actions (id, account_id, order_id, claim, action, amount_paise, idempotency_key)"
                     " VALUES (?,?,?,?,?,?,?)",
                     (action_id, account_id, order_id, claim, d.action, d.amount_paise,
                      f"refund:{order_id}:{rejected + 1}"))
    what = "Cancel the order and refund" if d.action == "cancel_and_refund" else "Refund"
    return Result("proposed", f"{d.reason} {what} {rupees(d.amount_paise)}? Please confirm.",
                  d.rules + ("ES-1",), action_id, d.amount_paise)


def decline(conn: sqlite3.Connection, account_id: str, action_id: str) -> Result:
    with conn:
        conn.execute("UPDATE actions SET status = 'declined' WHERE id = ? AND account_id = ? AND status = 'proposed'",
                     (action_id, account_id))
    return describe(conn, action_id, account_id)


def confirm(conn: sqlite3.Connection, account_id: str, action_id: str, backends: Backends,
            today: date = DEMO_TODAY, sleep: Sleep = time.sleep) -> Result:
    action = conn.execute("SELECT * FROM actions WHERE id = ? AND account_id = ?",
                          (action_id, account_id)).fetchone()
    if action is None or action["status"] != "proposed":
        return describe(conn, action_id, account_id)  # a second click only sees the current state

    try:
        with conn:
            # Lock first. Otherwise another request could finish between the check and the claim.
            conn.execute("BEGIN IMMEDIATE")
            # The order may have changed since the proposal, so the rules are checked again.
            d = decide(conn, account_id, action["order_id"], action["claim"], today)
            still_valid = ((d.outcome, d.action, d.amount_paise)
                           == ("eligible", action["action"], action["amount_paise"])
                           # The bank already refused this key. A new request gets a new key.
                           and not conn.execute("SELECT 1 FROM refunds WHERE idempotency_key = ?",
                                                (action["idempotency_key"],)).fetchone())
            # Only one click can change 'proposed', so only one click gets past this line.
            claimed = conn.execute("UPDATE actions SET status = ? WHERE id = ? AND status = 'proposed'",
                                   ("running" if still_valid else "outdated", action_id)).rowcount
    except sqlite3.IntegrityError:  # another action for this order is already live
        with conn:
            conn.execute("UPDATE actions SET status = 'outdated' WHERE id = ? AND status = 'proposed'", (action_id,))
        claimed = 0
    if claimed and still_valid:
        run(conn, action, backends, today, sleep)
    return describe(conn, action_id, account_id)


def resolve(conn: sqlite3.Connection, action_id: str, backends: Backends, today: date = DEMO_TODAY,
            sleep: Sleep = time.sleep) -> Result:
    """Staff only. Continues with the same key, so it is safe even if the money was already sent."""
    with conn:
        claimed = conn.execute("UPDATE actions SET status = 'running' WHERE id = ? AND status = 'needs_human'",
                               (action_id,)).rowcount
    if claimed:
        run(conn, conn.execute("SELECT * FROM actions WHERE id = ?", (action_id,)).fetchone(),
            backends, today, sleep)
    return describe(conn, action_id)


def recover_interrupted(conn: sqlite3.Connection) -> int:
    """Run once at startup, before any new work. Returns how many cases it found."""
    stuck = conn.execute("SELECT * FROM actions WHERE status = 'running'").fetchall()
    for action in stuck:
        stop(conn, action, "The program stopped in the middle of this action")
    return len(stuck)


def run(conn: sqlite3.Connection, action: sqlite3.Row, backends: Backends, today: date, sleep: Sleep) -> None:
    """Does the steps in order. Finished steps are skipped or repeated harmlessly on a second run."""
    try:
        run_steps(conn, action, backends, today, sleep)
    except Exception as error:  # a bug must not leave a case that nobody knows about
        stop(conn, action, f"Unexpected error: {type(error).__name__}")
        raise


def run_steps(conn: sqlite3.Connection, action: sqlite3.Row, backends: Backends, today: date,
              sleep: Sleep) -> None:
    order_id, key, amount = action["order_id"], action["idempotency_key"], action["amount_paise"]

    if action["action"] == "cancel_and_refund":
        answer = call(conn, action, "cancel_shipment", sleep,
                      lambda: backends.cancel_shipment(order_id),
                      lambda: backends.shipment_is_cancelled(order_id))
        if answer != "ok":
            stop(conn, action, f"Shipment cancellation is {answer}. No refund was started")
            return
        with conn:
            conn.execute("UPDATE shipments SET status = 'cancelled' WHERE order_id = ?", (order_id,))

    # Write the refund down before asking the bank. After a crash we then know that we may have asked.
    with conn:
        if not conn.execute("SELECT 1 FROM refunds WHERE idempotency_key = ?", (key,)).fetchone():
            conn.execute("INSERT INTO refunds (order_id, idempotency_key, amount_paise, status, created_on)"
                         " VALUES (?,?,?,'pending',?)", (order_id, key, amount, today.isoformat()))

    answer = call(conn, action, "refund", sleep,
                  lambda: backends.refund(key, order_id, amount),
                  lambda: backends.refund_exists(key))
    if answer == "unknown":
        stop(conn, action, "Refund result is unknown. Check with the bank, then resolve this action")
        return
    with conn:
        conn.execute("UPDATE refunds SET status = ? WHERE idempotency_key = ?",
                     ("succeeded" if answer == "ok" else "failed", key))
        conn.execute("UPDATE actions SET status = ? WHERE id = ?",
                     ("done" if answer == "ok" else "failed", action["id"]))
        conn.execute("UPDATE escalations SET status = 'closed' WHERE action_id = ?", (action["id"],))
        if answer != "ok":
            escalate(conn, order_id, action["id"], "The bank rejected the refund")


def call(conn: sqlite3.Connection, action: sqlite3.Row, step: str, sleep: Sleep,
         do: Callable[[], None], already_done: Callable[[], bool]) -> Answer:
    """Calls an outside service at most MAX_ATTEMPTS times. Returns ok, rejected or unknown."""
    def log(attempt: int, result: str) -> None:
        logger.info("action=%s step=%s attempt=%d result=%s", action["id"], step, attempt, result)
        with conn:
            conn.execute("INSERT INTO events (action_id, step, attempt, result) VALUES (?,?,?,?)",
                         (action["id"], step, attempt, result))

    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            do()
            log(attempt, "ok")
            return "ok"
        except Rejected:
            log(attempt, "rejected")
            return "rejected"
        except ServiceBusy:
            log(attempt, "503 busy")
        except ServiceTimeout:
            # Silence is not failure. Ask whether the work was done before trying again.
            if already_done():
                log(attempt, "timeout, but the check shows it was done")
                return "ok"
            log(attempt, "timeout, the check found nothing")
        if attempt < MAX_ATTEMPTS:
            # Wait longer each time. The random part stops many clients retrying at the same moment.
            sleep(FIRST_WAIT_SECONDS * 2 ** (attempt - 1) * random.uniform(0.5, 1))
    return "unknown"


def stop(conn: sqlite3.Connection, action: sqlite3.Row, note: str) -> None:
    """Parks an unfinished action for a human (ES-4). An unknown refund still blocks a second one."""
    logger.warning("action=%s order=%s needs a human: %s", action["id"], action["order_id"], note)
    with conn:
        conn.execute("UPDATE refunds SET status = 'unknown' WHERE idempotency_key = ? AND status = 'pending'",
                     (action["idempotency_key"],))
        conn.execute("UPDATE actions SET status = 'needs_human' WHERE id = ?", (action["id"],))
        escalate(conn, action["order_id"], action["id"], note)


def escalate(conn: sqlite3.Connection, order_id: str | None, action_id: str | None, note: str) -> None:
    conn.execute("INSERT OR IGNORE INTO escalations (order_id, action_id, note) VALUES (?,?,?)",
                 (order_id, action_id, note))


def describe(conn: sqlite3.Connection, action_id: str, account_id: str | None = None) -> Result:
    """Builds the customer message from what the database says, so the two cannot disagree."""
    a = conn.execute("SELECT a.*, s.status AS shipment, r.status AS refund FROM actions a"
                     " JOIN shipments s ON s.order_id = a.order_id"
                     " LEFT JOIN refunds r ON r.idempotency_key = a.idempotency_key"
                     " WHERE a.id = ? AND (? IS NULL OR a.account_id = ?)",
                     (action_id, account_id, account_id)).fetchone()
    if a is None:
        return Result("not_found", "This request was not found on this account.", ("ID-2",))
    money = rupees(a["amount_paise"])
    cancelled = "The shipment is cancelled. " if a["shipment"] == "cancelled" else ""
    messages: dict[str, tuple[str, tuple[str, ...]]] = {
        "proposed": (f"A refund of {money} is waiting for confirmation.", ("ES-1",)),
        "declined": ("The request was not confirmed. Nothing was changed.", ("ES-1",)),
        "outdated": ("The order changed after this request was made, so it was not carried out."
                     " Please ask again.", ()),
        "running": ("This request is being processed.", ("RF-3",)),
        "done": (f"{cancelled}The refund of {money} is complete. It reaches the original payment method"
                 " in 5 to 7 business days.", ("RF-4",)),
        "failed": (f"{cancelled}The bank refused the refund of {money}. No money was sent."
                   " A person will contact you.", ("ES-4",)),
        "needs_human": (
            f"{cancelled}The refund of {money} is not confirmed yet. A person is checking it."
            " You do not need to ask again." if a["refund"] else
            f"We could not confirm the cancellation, so the refund of {money} has not started."
            " A person is checking it.", ("ES-4",)),
    }
    message, rules = messages[a["status"]]
    return Result(a["status"], message, rules, a["id"], a["amount_paise"])


def rupees(paise: int) -> str:
    return f"Rs {paise // 100:,}.{paise % 100:02d}"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Refund one order from the command line")
    parser.add_argument("order_id")
    parser.add_argument("--chaos", action="store_true", help="turn Chaos Mode on")
    parser.add_argument("--resolve", action="store_true", help="staff: continue a stuck case")
    args = parser.parse_args()
    conn = connect()
    recover_interrupted(conn)
    backends = Backends(conn, chaos=args.chaos)
    owner = conn.execute("SELECT account_id FROM orders WHERE id = ?", (args.order_id,)).fetchone()
    account = owner["account_id"] if owner else ""

    result = propose(conn, account, args.order_id)
    print(f"[{result.status}] {result.message}")
    first_event = conn.execute("SELECT COALESCE(MAX(id), 0) FROM events").fetchone()[0]
    if args.resolve and result.status == "needs_human" and result.action_id:
        result = resolve(conn, result.action_id, backends)
    elif result.status == "proposed" and result.action_id:
        yes = input("Type yes to confirm: ").strip().lower() == "yes"
        result = confirm(conn, account, result.action_id, backends) if yes else \
            decline(conn, account, result.action_id)
    else:
        raise SystemExit
    for e in conn.execute("SELECT * FROM events WHERE id > ? ORDER BY id", (first_event,)):
        print(f"   {e['step']}, try {e['attempt']}: {e['result']}")
    print(f"[{result.status}] {result.message}")
    conn.close()
