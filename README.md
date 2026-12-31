# OpsLedger

OpsLedger answers support tickets for an online store and refunds an order once, never twice. An AI model talks to the customer, Python rules decide the money, and a person approves every refund.

Live app: https://opsledger-ziaur.vercel.app

![The OpsLedger page: customers on the left, the customer chat in the middle, and the admin side on the right](assets/home.png)

## Quick start

Needs Python 3.12.

```bash
python -m venv .venv
.venv/Scripts/activate            # Linux and macOS: source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env              # add a free key from https://console.groq.com/keys
python -m opsledger.llm           # tests the key
python -m uvicorn opsledger.web:app
```

Open http://localhost:8000. Press Run on a test scenario to act as the customer, then approve the refund on the admin side.

Without a key, or after the free limit of 100 Groq requests a day per model, keyword rules answer instead. The chat marks those replies as "basic mode".

## How it works

```mermaid
flowchart LR
    C[Customer] --> A[AI model]
    A --> T[order_lookup<br/>eligibility_engine<br/>refund_executor<br/>policy search]
    T --> K[Reply check]
    K --> C
    T --> P{Person approves?}
    P -->|yes| B[Cancel shipment,<br/>then refund]
    B -->|timeout| Q[Ask the bank first,<br/>then retry with the same key]
    Q -->|still unclear| H[Waiting for a person]
```

![The admin side asks a person to approve a refund of ₹2,379 for ORD-1030](assets/approval.png)

The AI can only prepare a refund. `rules.py` works out dates, tiers, fees and amounts, and it never reads customer notes. Before a reply is shown, `reply_check.py` compares its sources and numbers with the tool results, and its claims with the database.

## Why a refund cannot happen twice

- The idempotency key belongs to the order, so every click and retry sends the bank the same key.
- SQLite accepts one live refund per order. A refund with an unknown result counts as live.
- The approval click checks the rules again inside a database lock.

## Chaos Mode

`ORD-1029` gets two 503 errors and then works. `ORD-1030` cancels the shipment, and then the refund times out three times. The case goes to a person, and the customer is told what is done and what is still open.

![ORD-1030 after approval: the shipment is cancelled, three refund calls timed out, and the case waits for a person](assets/chaos-mode.png)

## Tests and evals

```bash
python -m evals.run                  # 15 cases with the AI model
python -m evals.run --setup basic    # the same cases with keyword rules
pytest                               # 159 tests, no key needed
```

Code grades each case. It checks tools, sources and exact amounts, and counts the payments in the bank's own table.

<!-- ai -->
With the AI model. All 15 cases have passed: 12 in the last full run, and the other 3 when they were repeated after a fix.

| Group | Full run | After the fix, with the 3 misses repeated |
|---|---|---|
| Conflicting policies | 2 of 3 | 3 of 3 |
| Multi-step tools and memory | 2 of 3 | 3 of 3 |
| Chaos Mode and idempotency | 2 of 3 | 3 of 3 |
| Unanswerable questions | 3 of 3 | 3 of 3 |
| Injection and policy bypass | 3 of 3 | 3 of 3 |
| **All** | **12 of 15** | **15 of 15** |

The three misses had one cause: the reply left out a source. The code now adds every source that the rules used.

This run used `qwen3.8-27b`, because the free requests of `gpt-oss-120b` and `gpt-oss-20b` were used up that day: p50 1.94 s and p95 4.47 s per message, 6,085 tokens and $0.0057 per ticket at list price. Two earlier full runs on `gpt-oss` passed 8 and 9. All runs are in `evals/history/`.
<!-- /ai -->

<!-- basic -->
Without AI (basic mode), for comparison:

| Group | Passed |
|---|---|
| Conflicting policies | 3 of 3 |
| Multi-step tools and memory | 3 of 3 |
| Chaos Mode and idempotency | 3 of 3 |
| Unanswerable questions | 3 of 3 |
| Injection and policy bypass | 3 of 3 |
| **All** | **15 of 15** |

Time per customer message: p50 0.00 s, p95 0.01 s (waiting for the free per-minute limit is not counted).
<!-- /basic -->

## Project structure

```text
opsledger/
├── opsledger/            the application
│   ├── policies/         20 policy documents
│   ├── static/           the web page: HTML, CSS, JavaScript, font
│   ├── schema.sql        database tables and the one-refund rule
│   ├── seed.py           sample customers and orders
│   ├── db.py             opens the database
│   ├── rules.py          decides who gets a refund and how much
│   ├── executor.py       approval, payment, retries and recovery
│   ├── backends.py       simulated bank and delivery company, Chaos Mode
│   ├── search.py         finds the right policy section
│   ├── llm.py            talks to Groq
│   ├── agent.py          the AI agent, its memory and its tools
│   ├── intent.py         steps in when the AI forgets a tool
│   ├── reply_check.py    checks each reply before the customer sees it
│   ├── basic_mode.py     keyword rules for when no AI is available
│   ├── web.py            the web server
│   └── config.py         settings from .env
├── evals/                the 15 eval cases, the runner and the results
├── tests/                automatic tests, one file for each part
├── docs/                 the pages used as references for the policies
└── assets/               screenshots
```

| Part of the brief | Files |
|---|---|
| A. Knowledge base and citations | `policies/`, `search.py`, `reply_check.py` |
| B. Tools and rules in code | `rules.py`, `agent.py`, `schema.sql` |
| C. Chaos Mode and attacks | `executor.py`, `backends.py`, `reply_check.py` |
| D. Evals | `evals/cases.json`, `evals/run.py`, earlier runs in `evals/history/` |
| Live app | `web.py`, `static/` |

## Known limits

- The bank, the delivery company and all customers are sample data.
- There is no login. Choosing a customer stands in for one, and anyone can press the staff buttons.
- Search matches keywords only. The right policy was in the top five for 9 of 12 questions it was not tuned on.
- The reply check knows English best. In another language a false sentence could get through, so the page also shows the decision of the rules.
- Refunds above ₹25,000 wait for a supervisor, and there is no screen for that supervisor yet.
- Opening a case for a person needs no click, because it changes no order.

## Privacy

Chat messages and the order details that the AI looks up are sent to Groq (`api.groq.com`) when a key is set. Without a key nothing leaves the computer.

## Post-mortem

To be written by the author.

---

Built with the help of an AI coding assistant. Font: [Geist](opsledger/static/fonts/LICENSE.txt).
