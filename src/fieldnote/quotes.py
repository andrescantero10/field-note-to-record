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
  column a later step may move (draft, then validated, then released).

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

ACTION = "quote.draft"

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
"""


class NotQuotable(ValueError):
    """The note cannot be quoted yet. The message says why."""


@dataclass(frozen=True)
class StoredQuote:
    id: int
    note_id: int
    created_by: str
    created_at: str
    state: str  # "draft" for now
    record: dict[str, Any]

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
        policy: PolicyEngine,
        audit: AuditLog,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._store = store
        self._catalog = catalog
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
        """Price the note's confirmed products and store the quote.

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
        return self.get(cursor.lastrowid)

    def get(self, quote_id: int) -> StoredQuote:
        row = self._conn.execute(
            "SELECT id, note_id, created_by, created_at, state, record FROM quotes WHERE id = ?",
            (quote_id,),
        ).fetchone()
        if row is None:
            raise NotFound(f"no quote with id {quote_id}")
        return StoredQuote(row[0], row[1], row[2], row[3], row[4], json.loads(row[5]))

    def for_note(self, note_id: int) -> tuple[StoredQuote, ...]:
        ids = self._conn.execute(
            "SELECT id FROM quotes WHERE note_id = ? ORDER BY id", (note_id,)
        ).fetchall()
        return tuple(self.get(quote_id) for (quote_id,) in ids)
