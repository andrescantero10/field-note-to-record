"""Quote drafts: a written deal, priced by the pricing engine, stored as a
snapshot that cannot be changed.

A quote is drafted from one note, using the products and quantities the
reviewer confirmed. Rules enforced here:

- Only a note that was written to the CRM (and so is locked) can be quoted,
  so its products cannot change under the quote.
- Only the note's author may draft its quote, like reviewing it.
- quote.draft passes the policy check first.
- Every figure comes from pricing.price_quote(). This module does no
  arithmetic on money and never talks to a model.
- If a product has no current catalog price, or the discount is larger than
  the subtotal, nothing is stored and the failure is logged with its reason.
- A stored quote is never changed: the database refuses updates to its
  record, its note and its author, and refuses deletes. Its state is the one
  column that moves.
- Every quote is checked as soon as it is saved. validation.check_quote(),
  which shares no code with the pricing engine, recalculates every figure from
  the catalog file. This module then compares the products, quantities and date
  with the confirmed note, which the checker cannot see. No problems: the state
  becomes "validated". Any problem: "failed", and it stays failed. The database
  itself refuses to mark a quote validated without a clean check on record.

The stored record uses exactly the field names in section 7 of
docs/PRICING_SPEC.md, so the independent validation step can read it without
sharing any code with the pricing engine. Money is stored as text, never as a
floating-point number.

The quote date is today's date in UTC.
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from fieldnote.audit import AuditLog
from fieldnote.candidates import NOT_AUTHOR, CandidateStore, NotAuthor, NotFound
from fieldnote.catalog import Catalog, NoCurrentPrice
from fieldnote.policy import ActionRefused, ActionRequest, PolicyEngine
from fieldnote.pricing import PricedQuote, QuoteLine, price_quote
from fieldnote.validation import check_quote

ACTION = "quote.draft"
VALIDATE = "quote.validate"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS quotes (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    note_id    INTEGER NOT NULL REFERENCES notes(id),
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    state      TEXT NOT NULL,
    record     TEXT NOT NULL   -- the priced quote as JSON (PRICING_SPEC section 7)
);
CREATE TRIGGER IF NOT EXISTS quotes_fixed
BEFORE UPDATE OF note_id, created_by, created_at, record ON quotes
BEGIN SELECT RAISE(ABORT, 'a stored quote cannot be changed'); END;
CREATE TRIGGER IF NOT EXISTS quotes_no_delete BEFORE DELETE ON quotes
BEGIN SELECT RAISE(ABORT, 'a stored quote cannot be changed'); END;

-- The result of checking a quote: one row per quote, never changed.
CREATE TABLE IF NOT EXISTS quote_checks (
    quote_id   INTEGER PRIMARY KEY REFERENCES quotes(id),
    checked_by TEXT NOT NULL,
    checked_at TEXT NOT NULL,
    problems   TEXT NOT NULL   -- JSON list; '[]' means every figure matched
);
CREATE TRIGGER IF NOT EXISTS quote_checks_no_update BEFORE UPDATE ON quote_checks
BEGIN SELECT RAISE(ABORT, 'a check cannot be changed'); END;
CREATE TRIGGER IF NOT EXISTS quote_checks_no_delete BEFORE DELETE ON quote_checks
BEGIN SELECT RAISE(ABORT, 'a check cannot be changed'); END;

-- A quote starts as a draft, and its state can only follow its check.
CREATE TRIGGER IF NOT EXISTS quotes_start_as_draft BEFORE INSERT ON quotes
WHEN NEW.state != 'draft'
BEGIN SELECT RAISE(ABORT, 'a quote starts as a draft'); END;
CREATE TRIGGER IF NOT EXISTS quotes_state_follows_check BEFORE UPDATE OF state ON quotes
WHEN NOT (OLD.state = 'draft' AND (
    (NEW.state = 'validated' AND EXISTS (
        SELECT 1 FROM quote_checks WHERE quote_id = OLD.id AND problems = '[]'))
    OR (NEW.state = 'failed' AND EXISTS (
        SELECT 1 FROM quote_checks WHERE quote_id = OLD.id AND problems != '[]'))))
BEGIN SELECT RAISE(ABORT, 'the state must follow the check'); END;
"""


class NotQuotable(ValueError):
    """The note cannot be quoted yet. The message says why."""


@dataclass(frozen=True)
class StoredQuote:
    id: int
    note_id: int
    created_by: str
    created_at: str
    state: str  # "draft" (not checked), "validated" or "failed"
    record: dict[str, Any]
    checked_by: str | None = None
    checked_at: str | None = None
    # What the check found: field, stored and expected. Empty = all correct,
    # None = not checked.
    problems: tuple[dict[str, Any], ...] | None = None

    @property
    def has_discount(self) -> bool:
        return self.record["has_discount"]


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _record(priced: PricedQuote) -> dict[str, Any]:
    """The priced quote as plain data, field names as in the spec. Decimal
    values are written as text exactly as the engine produced them."""
    return {
        "priced_on": priced.priced_on.isoformat(),
        "lines": [
            {
                "product_id": line.product_id,
                "name": line.name,
                "quantity": line.quantity,
                "unit_price": str(line.unit_price),
                "tax_rate": str(line.tax_rate),
                "price_effective_date": line.price_effective_date.isoformat(),
                "amount": str(line.amount),
                "tax": str(line.tax),
                "line_total": str(line.line_total),
            }
            for line in priced.lines
        ],
        "total_before_tax": str(priced.total_before_tax),
        "total_tax": str(priced.total_tax),
        "subtotal": str(priced.subtotal),
        "discount": str(priced.discount),
        "grand_total": str(priced.grand_total),
        "has_discount": priced.has_discount,
    }


class QuoteStore:
    def __init__(
        self,
        db_path: str | os.PathLike[str],
        *,
        store: CandidateStore,
        catalog: Catalog,
        catalog_path: str | os.PathLike[str],
        policy: PolicyEngine,
        audit: AuditLog,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._store = store
        self._catalog = catalog
        # Only for the checker, which reads the file itself.
        self._catalog_path = catalog_path
        self._policy = policy
        self._audit = audit
        self._clock = clock
        self._conn = sqlite3.connect(db_path, isolation_level=None)
        self._conn.executescript(_SCHEMA)

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> QuoteStore:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def _now(self) -> datetime:
        now = self._clock()
        if now.tzinfo is None:
            raise ValueError("clock must return a timezone-aware datetime")
        return now.astimezone(timezone.utc)

    def draft(self, note_id: int, actor: str, discount: Decimal = Decimal("0")) -> StoredQuote:
        """Price the note's confirmed products, store the quote and check it.
        The returned quote is "validated" or "failed".

        discount is a dollar amount typed by a person, taken off after tax.
        Raises NotFound, NotAuthor, NotQuotable, ActionRefused, NoCurrentPrice,
        or ValueError/TypeError for a bad discount. Nothing is stored then.
        """
        note = self._store.get_note(note_id)
        if actor != note.author:
            self._audit.append(actor, ACTION, "refused",
                               {"check": "author", "reason": NOT_AUTHOR, "note_id": note.id,
                                "author": note.author})
            raise NotAuthor(NOT_AUTHOR)
        if not note.locked:
            raise NotQuotable("the note must be written to the CRM before it can be quoted")
        lines = [
            QuoteLine(c.product_id, c.quantity)
            for c in self._store.candidates(note_id)
            if c.type == "item" and c.state == "confirmed" and c.product_id is not None
        ]
        if not lines:
            raise NotQuotable("the note has no confirmed product to quote")

        decision = self._policy.check(
            ActionRequest(ACTION, requester=actor, record_owner=note.author,
                          details={"note_id": note.id})
        )
        if not decision.allowed:
            raise ActionRefused(decision)

        now = self._now()
        try:
            priced = price_quote(self._catalog, lines, now.date(), discount)
        except NoCurrentPrice as error:
            self._audit.append(actor, ACTION, "failed",
                               {"note_id": note.id, "product_id": error.product_id,
                                "reason": error.reason})
            raise
        except ValueError as error:  # a discount larger than the subtotal, or malformed
            self._audit.append(actor, ACTION, "failed", {"note_id": note.id, "reason": str(error)})
            raise

        record = _record(priced)
        cursor = self._conn.execute(
            "INSERT INTO quotes (note_id, created_by, created_at, state, record)"
            " VALUES (?, ?, ?, 'draft', ?)",
            (note.id, actor, now.isoformat(), json.dumps(record)),
        )
        self._audit.append(
            actor, ACTION, "succeeded",
            {"note_id": note.id, "quote_id": cursor.lastrowid, "lines": len(lines),
             "grand_total": record["grand_total"], "has_discount": record["has_discount"]},
        )
        return self.validate(cursor.lastrowid, actor)

    def validate(self, quote_id: int, actor: str) -> StoredQuote:
        """Check a stored quote and move it to "validated" or "failed".

        draft() calls this, so nobody has to remember to. A quote is checked
        once: checking it again changes nothing.
        """
        quote = self.get(quote_id)
        if quote.state != "draft":
            return quote
        details = {"quote_id": quote.id, "note_id": quote.note_id}
        decision = self._policy.check(
            ActionRequest(VALIDATE, requester=actor, record_owner=quote.created_by, details=details)
        )
        if not decision.allowed:
            raise ActionRefused(decision)

        problems = [
            {"field": p.field, "stored": p.stored, "expected": p.expected}
            for p in check_quote(quote.record, self._catalog_path)
        ] + self._compare_with_note(quote)
        state = "failed" if problems else "validated"

        # One transaction: the result and the state are saved together.
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            self._conn.execute(
                "INSERT INTO quote_checks (quote_id, checked_by, checked_at, problems)"
                " VALUES (?, ?, ?, ?)",
                (quote.id, actor, self._now().isoformat(), json.dumps(problems)),
            )
            self._conn.execute("UPDATE quotes SET state = ? WHERE id = ?", (state, quote.id))
            self._conn.execute("COMMIT")
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        self._audit.append(
            actor, VALIDATE, "failed" if problems else "succeeded",
            {**details, "result": state, "problems": [p["field"] for p in problems]},
        )
        return self.get(quote.id)

    def _compare_with_note(self, quote: StoredQuote) -> list[dict[str, Any]]:
        """Is this quote for what the reviewer confirmed, on the day it was
        made? Its figures can add up and still be for the wrong products.

        The confirmed items are read straight from the database, not the way
        draft() collects them, so a mistake there would show up here."""
        def as_text(pairs: list[tuple[str, int]]) -> str:
            return ", ".join(f"{quantity} x {product_id}" for product_id, quantity in pairs)

        confirmed = self._conn.execute(
            "SELECT product_id, quantity FROM candidates"
            " WHERE note_id = ? AND type = 'item' AND state = 'confirmed' ORDER BY position",
            (quote.note_id,),
        ).fetchall()
        quoted = [(line["product_id"], line["quantity"]) for line in quote.record["lines"]]
        problems = []
        if quoted != confirmed:
            problems.append({"field": "note.items", "stored": as_text(quoted),
                             "expected": as_text(confirmed)})
        made_on = quote.created_at[:10]  # the date part of 2026-11-14T15:00:00+00:00
        if quote.record["priced_on"] != made_on:
            problems.append({"field": "priced_on", "stored": quote.record["priced_on"],
                             "expected": made_on})
        return problems

    def get(self, quote_id: int) -> StoredQuote:
        row = self._conn.execute(
            "SELECT q.id, q.note_id, q.created_by, q.created_at, q.state, q.record,"
            " c.checked_by, c.checked_at, c.problems"
            " FROM quotes q LEFT JOIN quote_checks c ON c.quote_id = q.id WHERE q.id = ?",
            (quote_id,),
        ).fetchone()
        if row is None:
            raise NotFound(f"no quote with id {quote_id}")
        problems = None if row[8] is None else tuple(json.loads(row[8]))
        return StoredQuote(row[0], row[1], row[2], row[3], row[4], json.loads(row[5]),
                           row[6], row[7], problems)

    def for_note(self, note_id: int) -> tuple[StoredQuote, ...]:
        ids = self._conn.execute(
            "SELECT id FROM quotes WHERE note_id = ? ORDER BY id", (note_id,)
        ).fetchall()
        return tuple(self.get(quote_id) for (quote_id,) in ids)
