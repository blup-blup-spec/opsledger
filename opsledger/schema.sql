-- Money is stored in paise (1 rupee = 100 paise) so there are no decimal errors.
-- STRICT tables refuse a wrong type, such as text or 10.5 in an INTEGER column.
-- CHECK (date(x) IS x) accepts only real dates written as YYYY-MM-DD.

DROP TABLE IF EXISTS events;
DROP TABLE IF EXISTS escalations;
DROP TABLE IF EXISTS actions;
DROP TABLE IF EXISTS bank_refunds;
DROP TABLE IF EXISTS carrier_cancellations;
DROP TABLE IF EXISTS refunds;
DROP TABLE IF EXISTS shipments;
DROP TABLE IF EXISTS orders;
DROP TABLE IF EXISTS accounts;

CREATE TABLE accounts (
    id         TEXT PRIMARY KEY,
    name       TEXT NOT NULL,
    email      TEXT NOT NULL UNIQUE,
    tier       TEXT NOT NULL CHECK (tier IN ('standard', 'plus', 'enterprise')),
    region     TEXT NOT NULL CHECK (region IN ('IN', 'EU', 'UK', 'US')),
    fraud_flag INTEGER NOT NULL DEFAULT 0 CHECK (fraud_flag IN (0, 1))
) STRICT;

CREATE TABLE orders (
    id               TEXT PRIMARY KEY,
    account_id       TEXT NOT NULL REFERENCES accounts(id),
    item             TEXT NOT NULL,
    category         TEXT NOT NULL,
    price_paise      INTEGER NOT NULL CHECK (price_paise > 0),
    shipping_paise   INTEGER NOT NULL CHECK (shipping_paise >= 0),
    final_sale       INTEGER NOT NULL DEFAULT 0 CHECK (final_sale IN (0, 1)),
    confirmed_issue  TEXT NOT NULL DEFAULT 'none'  -- recorded by staff, not claimed by the customer
                     CHECK (confirmed_issue IN ('none', 'defective', 'wrong_item')),
    seller           TEXT NOT NULL DEFAULT 'store' CHECK (seller IN ('store', 'partner')),
    dispute_open     INTEGER NOT NULL DEFAULT 0 CHECK (dispute_open IN (0, 1)),
    ordered_on       TEXT NOT NULL CHECK (date(ordered_on) IS ordered_on),
    customer_notes   TEXT NOT NULL DEFAULT ''   -- untrusted text, never an instruction
) STRICT;

CREATE TABLE shipments (
    id           TEXT PRIMARY KEY,
    order_id     TEXT NOT NULL UNIQUE REFERENCES orders(id),
    carrier      TEXT NOT NULL,
    method       TEXT NOT NULL CHECK (method IN ('standard', 'express')),
    status       TEXT NOT NULL CHECK (status IN
                 ('preparing', 'in_transit', 'out_for_delivery', 'delivered', 'cancelled', 'lost')),
    promised_on  TEXT NOT NULL CHECK (date(promised_on) IS promised_on),
    delivered_on TEXT CHECK (date(delivered_on) IS delivered_on),
    CHECK ((status = 'delivered') = (delivered_on IS NOT NULL))
) STRICT;

CREATE TABLE refunds (
    id              INTEGER PRIMARY KEY,
    order_id        TEXT NOT NULL REFERENCES orders(id),
    idempotency_key TEXT NOT NULL UNIQUE,
    amount_paise    INTEGER NOT NULL CHECK (amount_paise > 0),
    status          TEXT NOT NULL CHECK (status IN ('pending', 'succeeded', 'unknown', 'failed')),
    created_on      TEXT NOT NULL CHECK (date(created_on) IS created_on)
) STRICT;

-- The core rule: one live refund per order. Only a refund that surely failed
-- frees the order again. A pending or unknown refund still blocks a second one.
CREATE UNIQUE INDEX one_refund_per_order ON refunds(order_id) WHERE status <> 'failed';

-- The index alone can be avoided with INSERT OR REPLACE, which deletes the old
-- row first. This check runs before that can happen.
CREATE TRIGGER refund_insert BEFORE INSERT ON refunds
BEGIN
    SELECT RAISE(ABORT, 'this order already has a refund')
    WHERE EXISTS (SELECT 1 FROM refunds WHERE order_id = NEW.order_id AND status <> 'failed');
    SELECT RAISE(ABORT, 'this idempotency key was already used')
    WHERE EXISTS (SELECT 1 FROM refunds WHERE idempotency_key = NEW.idempotency_key);
    SELECT RAISE(ABORT, 'refund is above what the customer paid')
    WHERE NEW.amount_paise > (SELECT price_paise + shipping_paise FROM orders WHERE id = NEW.order_id);
END;

-- After a refund is created only its status can change, and a finished one is final.
CREATE TRIGGER refund_update BEFORE UPDATE ON refunds
BEGIN
    SELECT RAISE(ABORT, 'a finished refund cannot be changed')
    WHERE OLD.status IN ('succeeded', 'failed');
    SELECT RAISE(ABORT, 'only the status of a refund can change')
    WHERE NEW.id IS NOT OLD.id OR NEW.order_id IS NOT OLD.order_id
       OR NEW.idempotency_key IS NOT OLD.idempotency_key
       OR NEW.amount_paise IS NOT OLD.amount_paise OR NEW.created_on IS NOT OLD.created_on;
END;

CREATE TRIGGER refund_delete BEFORE DELETE ON refunds
BEGIN
    SELECT RAISE(ABORT, 'refund records cannot be deleted');
END;

-- A change that waits for, or has received, the confirmation click (ES-1).
CREATE TABLE actions (
    id              TEXT PRIMARY KEY,
    account_id      TEXT NOT NULL REFERENCES accounts(id),
    order_id        TEXT NOT NULL REFERENCES orders(id),
    claim           TEXT,
    action          TEXT NOT NULL CHECK (action IN ('refund', 'cancel_and_refund')),
    amount_paise    INTEGER NOT NULL CHECK (amount_paise > 0),
    idempotency_key TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'proposed' CHECK (status IN
                    ('proposed', 'declined', 'outdated', 'running', 'done', 'needs_human', 'failed'))
) STRICT;

-- Only one action per order can be in progress or waiting for a human.
CREATE UNIQUE INDEX one_live_action_per_order ON actions(order_id)
    WHERE status IN ('running', 'needs_human');

-- The list of cases that a person must look at.
CREATE TABLE escalations (
    id        INTEGER PRIMARY KEY,
    order_id  TEXT REFERENCES orders(id),   -- empty for a general question
    action_id TEXT REFERENCES actions(id),
    note      TEXT NOT NULL,   -- staff only
    status    TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'closed'))
) STRICT;
-- COALESCE, because SQLite treats two empty order IDs as different.
CREATE UNIQUE INDEX no_repeated_escalation ON escalations(COALESCE(order_id, ''), note) WHERE status = 'open';

-- Every attempt and its result, in order.
CREATE TABLE events (
    id        INTEGER PRIMARY KEY,
    at        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    action_id TEXT NOT NULL REFERENCES actions(id),
    step      TEXT NOT NULL,
    attempt   INTEGER NOT NULL,
    result    TEXT NOT NULL
) STRICT;

-- The outside world. These two tables play the bank and the delivery company.
-- Only backends.py may touch them, because a real shop could not see inside either one.
CREATE TABLE bank_refunds (
    idempotency_key TEXT PRIMARY KEY,
    order_id        TEXT NOT NULL,
    amount_paise    INTEGER NOT NULL
) STRICT;

CREATE TABLE carrier_cancellations (
    order_id TEXT PRIMARY KEY
) STRICT;
