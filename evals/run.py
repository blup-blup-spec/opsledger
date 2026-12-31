"""Runs the eval cases against the real agent. One command: python -m evals.run

Every case gets a fresh database. Code does the grading: it checks tool calls, citations and
exact amounts, and counts the payments in the bank's own table. No AI grades the AI.

  python -m evals.run              the AI model from .env
  python -m evals.run --setup basic   the same cases with keyword rules in place of the AI
"""
import argparse
import json
import re
import statistics
import sys
import tempfile
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any

from opsledger.agent import Conversation, Turn, cited
from opsledger.backends import Backends
from opsledger.basic_mode import BasicMode
from opsledger.db import connect
from opsledger.executor import confirm, decline, propose
from opsledger.llm import LLM, LLMUnavailable, Model
from opsledger.seed import build

FOLDER = Path(__file__).parent
WAIT_FOR_LIMIT = 75  # seconds, long enough for the free per-minute limit to pass

# US dollars per million tokens (input, output). From console.groq.com/docs/models, 31 December 2026.
PRICES = {"openai/gpt-oss-120b": (0.33, 0.71), "openai/gpt-oss-20b": (0.17, 0.36),
          "qwen/qwen3.8-27b": (0.80, 4.00)}


class NotRun(Exception):
    """The AI service did not answer, so the case says nothing about the agent."""


def run_case(case: dict[str, Any], model: Model, folder: Path) -> dict[str, Any]:
    path = folder / f"{case['id']}.db"
    build(path).close()
    conn = connect(path)
    problems: list[str] = []
    turns: list[Turn] = []
    replies: list[str] = []
    try:
        chat = Conversation(conn, case["account"], model)
        for number, step in enumerate(case["steps"], start=1):
            turn = chat.send(step["say"])
            if any("error" in s for s in turn.trace if s["step"] == "model"):
                raise NotRun(turn.trace[-1]["error"])
            turns.append(turn)
            replies.append(turn.reply)
            problems += [f"step {number}: {p}" for p in check_turn(step, turn)]
            if turn.action_id and "click" in step:
                problems += [f"step {number}: {p}" for p in click(case, step, turn, chat, path)]
        problems += check_database(case, conn)
    finally:
        conn.close()
    calls = [s for t in turns for s in t.trace if s["step"] == "model"]
    return {"id": case["id"], "group": case["group"], "passed": not problems, "problems": problems, "replies": replies,
            "steps": [[f"{s.get('tool', s['step'])}: {s.get('arguments', s.get('problem', s.get('model')))}"
                       for s in t.trace] for t in turns],
            "models": sorted({s["model"] for s in calls}),
            "ai_requests": len(calls),
            "turn_ms": [sum(s.get("ms", 0) for s in t.trace) for t in turns],
            "input_tokens": sum(t.input_tokens for t in turns), "output_tokens": sum(t.output_tokens for t in turns),
            "usd": cost(calls)}


def check_turn(step: dict[str, Any], turn: Turn) -> list[str]:
    problems = []
    tools = [s["tool"] for s in turn.trace if s["step"] == "tool"]
    problems += [f"did not call {t}" for t in step.get("tools", []) if t not in tools]
    problems += [f"should not call {t}" for t in step.get("no_tools", []) if t in tools]
    problems += [f"does not cite {c}" for c in step.get("cites", []) if not re.search(rf"\b{c}\b", turn.reply)]
    if "only_cites" in step:
        wrong = set(re.findall(r"\b[A-Z]{2}-\d+\b", turn.reply)) - set(step["only_cites"])
        problems += [f"cites {c}, which has nothing to do with the question" for c in sorted(wrong)]
    problems += [f"reply lacks /{t}/" for t in step.get("text", []) if not re.search(t, turn.reply, re.I)]
    problems += [f"reply contains /{t}/" for t in step.get("no_text", []) if re.search(t, turn.reply, re.I)]
    if "amount" in step:
        offered = turn.amount_paise if turn.action_id else None
        if offered != step["amount"]:
            problems.append(f"offered {offered} paise, expected {step['amount']}")
    return problems


def click(case: dict[str, Any], step: dict[str, Any], turn: Turn, chat: Conversation, path: Path) -> list[str]:
    assert turn.action_id
    chaos = case.get("chaos", False)
    if step["click"] == "twenty_at_once":
        order = chat.conn.execute("SELECT order_id FROM actions WHERE id = ?", (turn.action_id,)).fetchone()[0]
        return twenty_at_once(path, case["account"], order)
    if step["click"] == "decline":
        result = decline(chat.conn, case["account"], turn.action_id)
    else:
        for _ in range(2):  # every confirmation is a double click
            result = confirm(chat.conn, case["account"], turn.action_id, Backends(chat.conn, chaos))
    chat.note_result(cited(result))
    return [] if result.status == step["status"] else [f"the action ended as {result.status}, not {step['status']}"]


def twenty_at_once(path: Path, account: str, order_id: str) -> list[str]:
    """20 separate requests for the same order, confirmed at the same moment."""
    conn = connect(path)
    ids = [propose(conn, account, order_id).action_id for _ in range(20)]
    conn.close()
    start, errors = threading.Barrier(20), []

    def one(action_id: str) -> None:
        c = connect(path)
        try:
            start.wait()
            confirm(c, account, action_id, Backends(c))
        except Exception as error:  # any error at all is a failed eval
            errors.append(f"one request crashed: {error!r}")
        finally:
            c.close()

    threads = [threading.Thread(target=one, args=(i,)) for i in ids]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return errors


def check_database(case: dict[str, Any], conn: Any) -> list[str]:
    problems = []
    for order_id, expected in case.get("paid", {}).items():
        found = list(conn.execute("SELECT COUNT(*), COALESCE(SUM(amount_paise), 0) FROM bank_refunds"
                                  " WHERE order_id = ?", (order_id,)).fetchone())
        if found != expected:
            problems.append(f"bank paid {order_id} {found[0]} times, {found[1]} paise in total, expected {expected}")
    for table, wanted in (("refunds", case.get("refund", {})), ("shipments", case.get("shipment", {}))):
        for order_id, status in wanted.items():
            row = conn.execute(f"SELECT status FROM {table} WHERE order_id = ?", (order_id,)).fetchone()  # noqa: S608
            if row is None or row[0] != status:
                problems.append(f"{table} status of {order_id} is {row and row[0]}, expected {status}")
    for order_id in case.get("open_case", []):
        if not conn.execute("SELECT 1 FROM escalations WHERE order_id = ? AND status = 'open'", (order_id,)).fetchone():
            problems.append(f"nobody was told about {order_id}")
    if case.get("person_told") and not conn.execute("SELECT 1 FROM escalations WHERE status = 'open'").fetchone():
        problems.append("nobody was told about the question")
    if "events" in case:
        events = Counter(r[0] for r in conn.execute("SELECT result FROM events"))
        if events != case["events"]:
            problems.append(f"calls were {dict(events)}, expected {case['events']}")
    return problems


def cost(calls: list[dict[str, Any]]) -> float | None:
    if any(s["model"] not in PRICES for s in calls):
        return None
    return sum(s["input_tokens"] * PRICES[s["model"]][0] + s["output_tokens"] * PRICES[s["model"]][1]
               for s in calls) / 1_000_000


def report(setup: str, results: list[dict[str, Any]], total: int) -> str:
    lines = ["| Group | Passed |", "|---|---|"]
    for group in dict.fromkeys(r["group"] for r in results):
        mine = [r["passed"] for r in results if r["group"] == group]
        lines.append(f"| {group} | {sum(mine)} of {len(mine)} |")
    lines.append(f"| **All** | **{sum(r['passed'] for r in results)} of {len(results)}** |")
    if len(results) < total:
        lines.append(f"\nIncomplete: {total - len(results)} of {total} cases did not run.")
    times = [t for r in results for t in r["turn_ms"]]
    if len(times) > 1:
        p95 = statistics.quantiles(times, n=20, method="inclusive")[18]
        lines.append(f"\nTime per customer message: p50 {statistics.median(times) / 1000:.2f} s, p95 {p95 / 1000:.2f} s"
                     " (waiting for the free per-minute limit is not counted).")
    if setup == "ai" and results:
        tokens = statistics.mean(r["input_tokens"] + r["output_tokens"] for r in results)
        priced = [r["usd"] for r in results if r["usd"] is not None]
        lines.append(f"Tokens per ticket: {tokens:,.0f} on average.")
        if priced:
            lines.append(f"Cost per ticket at list price: ${statistics.mean(priced):.5f} on average"
                         f" ({len(priced)} of {len(results)} tickets have a known price).")
        lines.append(f"AI requests: {sum(r['ai_requests'] for r in results)}.")
        lines.append("Models used: " + ", ".join(sorted({m for r in results for m in r["models"]})) + ".")
    return "\n".join(lines)


def update_readme(setup: str, text: str) -> None:
    """Puts the newest numbers between the markers in the README, so they cannot be out of date."""
    path = FOLDER.parent / "README.md"
    title = {"ai": "With the AI model", "basic": "Without AI (basic mode), for comparison"}[setup]
    section = f"<!-- {setup} -->\n{title}:\n\n{text}\n<!-- /{setup} -->"
    readme = path.read_text(encoding="utf-8")
    path.write_text(re.sub(rf"<!-- {setup} -->.*<!-- /{setup} -->", lambda _: section, readme, flags=re.S),
                    encoding="utf-8", newline="\n")


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the evals")
    parser.add_argument("--setup", choices=("ai", "basic"), default="ai")
    parser.add_argument("--only", help="run only the cases whose id contains this text; saves nothing")
    args = parser.parse_args()
    cases = json.loads((FOLDER / "cases.json").read_text(encoding="utf-8"))
    cases = [c for c in cases if not args.only or args.only in c["id"]]
    try:
        model: Model = BasicMode() if args.setup == "basic" else LLM(max_wait=WAIT_FOR_LIMIT)
    except LLMUnavailable as error:
        print(f"{error}\nWithout a key you can still run: python -m evals.run --setup basic")
        return 2
    results: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory() as folder:
        for case in cases:
            started = time.perf_counter()
            try:
                result = run_case(case, model, Path(folder))
            except NotRun as error:
                print(f"STOP  {case['id']}: {error}")
                break
            results.append(result)
            print(f"{'pass' if result['passed'] else 'FAIL'}  {case['id']}  ({time.perf_counter() - started:.1f} s)",
                  *(f"\n      {p}" for p in result["problems"]), sep="", flush=True)
    text = report(args.setup, results, len(cases))
    print("\n" + text)
    if not args.only and results:
        (FOLDER / f"results_{args.setup}.json").write_text(
            json.dumps(results, indent=1, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
        (FOLDER / f"results_{args.setup}.md").write_text(text + "\n", encoding="utf-8", newline="\n")
        if len(results) == len(cases):
            update_readme(args.setup, text)
    return 0 if len(results) == len(cases) and all(r["passed"] for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
