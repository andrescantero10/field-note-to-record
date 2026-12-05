"""Tests for the quote draft: a written deal priced by the pricing engine and
stored as a snapshot that cannot be changed.

The notes go through the real flow (extraction, review, write to the mock CRM),
so a quote is only ever made from what a person confirmed.
"""

import json
import sqlite3
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from fieldnote.audit import AuditLog
from fieldnote.candidates import CandidateStore, NotAuthor, NotFound
from fieldnote.catalog import Catalog, NoCurrentPrice
from fieldnote.crm import MockCrm
from fieldnote.extraction import check_model_output
from fieldnote.policy import ActionRefused, PolicyEngine
from fieldnote.policy_table import POLICY_TABLE
from fieldnote.pricing import QuoteLine, price_quote
from fieldnote.quotes import NotQuotable, QuoteStore
from fieldnote.writer import Writer

ROOT = Path(__file__).resolve().parent.parent
CATALOG = Catalog.from_csv(ROOT / "data" / "catalog.csv")
QUOTE_DAY = date(2026, 11, 14)  # the date the spec's worked examples use
CLOCK = lambda: datetime(2026, 11, 14, 15, 0, tzinfo=timezone.utc)
REP = "sales_rep"

# Worked example A from docs/PRICING_SPEC.md, as a visit note.
NOTE = "Met Dana at Bayside Packaging. They want 2 ARM-6KG, 1 WAR-ARM-2Y and 1 SVC-SHIP."


def _field(text):
    return {"value": text, "quote": text, "kind": "observed"}


def _item(product_id, quantity, quote):
    return {"product_id": product_id, "quantity": quantity, "quote": quote, "kind": "customer_stated"}


def answer(items):
    return json.dumps({
        "account": {"name": _field("Bayside Packaging")},
        "contact": {"name": _field("Dana"), "email": None, "phone": None},
        "items": items,
        "commitments": [],
        "task": {"subject": None, "due": None},
    })


EXAMPLE_A_ITEMS = [
    _item("ARM-6KG", 2, "2 ARM-6KG"),
    _item("WAR-ARM-2Y", 1, "1 WAR-ARM-2Y"),
    _item("SVC-SHIP", 1, "1 SVC-SHIP"),
]

RECORD_FIELDS = {"priced_on", "lines", "total_before_tax", "total_tax", "subtotal",
                 "discount", "grand_total", "has_discount"}
LINE_FIELDS = {"product_id", "name", "quantity", "unit_price", "tax_rate",
               "price_effective_date", "amount", "tax", "line_total"}


class App:
    """The real modules on one temporary database."""

    def __init__(self, db_path, table=POLICY_TABLE):
        self.db_path = db_path
        self.audit = AuditLog(db_path, clock=CLOCK)
        self.policy = PolicyEngine(self.audit, table)
        self.store = CandidateStore(db_path, policy=self.policy, audit=self.audit,
                                    product_names=CATALOG.product_names(), clock=CLOCK)
        self.crm = MockCrm(db_path)
        self.writer = Writer(db_path, store=self.store, crm=self.crm, policy=self.policy,
                             audit=self.audit, clock=CLOCK)
        self.quotes = QuoteStore(db_path, store=self.store, catalog=CATALOG, policy=self.policy,
                                 audit=self.audit, clock=CLOCK)

    def note(self, items=EXAMPLE_A_ITEMS, text=NOTE, author=REP, write=True):
        """Submit a note, confirm every suggestion, and (by default) write it to the CRM."""
        note = self.store.submit_note(text, author)
        self.store.save_extraction(note.id, check_model_output(text, answer(items), CATALOG.product_names()))
        for c in self.store.candidates(note.id):
            if c.state == "pending" and not (c.type == "item" and c.product_id is None):
                self.store.confirm(c.id, author)
        if write:
            self.writer.write_note(note.id, author)
        return note.id

    def log(self, action_type="quote.draft"):
        return [(e.actor, e.outcome, e.details) for e in self.audit.events()
                if e.action_type == action_type]

    def stored_quotes(self):
        conn = sqlite3.connect(self.db_path)
        try:
            return conn.execute("SELECT COUNT(*) FROM quotes").fetchone()[0]
        finally:
            conn.close()

    def close(self):
        self.quotes.close()
        self.writer.close()
        self.crm.close()
        self.store.close()
        self.audit.close()


@pytest.fixture
def app(tmp_path):
    a = App(tmp_path / "app.db")
    yield a
    a.close()


# --- The normal case ------------------------------------------------------------------------


def test_a_written_note_is_priced_like_worked_example_a(app):
    note_id = app.note()

    quote = app.quotes.draft(note_id, REP, discount=Decimal("2000"))

    record = quote.record
    assert set(record) == RECORD_FIELDS
    assert record["priced_on"] == "2026-11-14"
    assert [(l["product_id"], l["quantity"], l["unit_price"], l["tax_rate"], l["amount"],
             l["tax"], l["line_total"]) for l in record["lines"]] == [
        ("ARM-6KG", 2, "18450.00", "6.50", "36900.00", "2398.50", "39298.50"),
        ("WAR-ARM-2Y", 1, "3600.00", "6.50", "3600.00", "234.00", "3834.00"),
        ("SVC-SHIP", 1, "2450.00", "0.00", "2450.00", "0.00", "2450.00"),
    ]
    assert all(set(line) == LINE_FIELDS for line in record["lines"])
    assert (record["total_before_tax"], record["total_tax"], record["subtotal"],
            record["discount"], record["grand_total"]) == (
        "42950.00", "2632.50", "45582.50", "2000.00", "43582.50")
    assert record["has_discount"] is True
    assert (quote.note_id, quote.created_by, quote.state) == (note_id, REP, "draft")
    assert quote.created_at == "2026-11-14T15:00:00+00:00"


def test_the_record_matches_the_pricing_engine_exactly(app):
    note_id = app.note()
    quote = app.quotes.draft(note_id, REP)

    engine = price_quote(CATALOG, [QuoteLine("ARM-6KG", 2), QuoteLine("WAR-ARM-2Y", 1),
                                   QuoteLine("SVC-SHIP", 1)], QUOTE_DAY)

    assert quote.record["grand_total"] == str(engine.grand_total)
    assert quote.record["discount"] == "0.00" and quote.record["has_discount"] is False
    for stored, line in zip(quote.record["lines"], engine.lines, strict=True):
        assert stored["name"] == line.name
        assert stored["price_effective_date"] == line.price_effective_date.isoformat()


def test_a_quote_is_stored_and_read_back_unchanged(app):
    note_id = app.note()
    quote = app.quotes.draft(note_id, REP, discount=Decimal("500.00"))

    assert app.quotes.get(quote.id) == quote
    assert app.quotes.for_note(note_id) == (quote,)
    second = app.quotes.draft(note_id, REP)  # a new draft is a new snapshot
    assert app.quotes.for_note(note_id) == (quote, second)
    assert second.id != quote.id


def test_drafting_is_checked_by_the_policy_and_logged(app):
    note_id = app.note()
    quote = app.quotes.draft(note_id, REP)

    log = app.log()
    assert [(actor, outcome) for actor, outcome, _ in log] == [(REP, "allowed"), (REP, "succeeded")]
    check, done = log[0][2], log[1][2]
    assert check["tier"] == "green" and check["request_details"] == {"note_id": note_id}
    assert done == {"note_id": note_id, "quote_id": quote.id, "lines": 3,
                    "grand_total": "45582.50", "has_discount": False}
    assert app.audit.verify().ok


def test_only_confirmed_items_with_a_product_are_quoted(app):
    note_id = app.note(items=EXAMPLE_A_ITEMS + [_item(None, 1, "Met Dana")], write=False)
    items = {c.original_product_id: c for c in app.store.candidates(note_id) if c.type == "item"}
    app.store.reject(items["SVC-SHIP"].id, REP)   # confirmed, then rejected
    app.store.reject(items[None].id, REP)         # the item with no product
    candidates = items
    app.store.edit_item(candidates["WAR-ARM-2Y"].id, REP, quantity=3)
    app.store.confirm(candidates["WAR-ARM-2Y"].id, REP)
    app.writer.write_note(note_id, REP)

    quote = app.quotes.draft(note_id, REP)

    assert [(l["product_id"], l["quantity"]) for l in quote.record["lines"]] == [
        ("ARM-6KG", 2), ("WAR-ARM-2Y", 3)]


# --- Refusals ---------------------------------------------------------------------------------


def test_a_note_not_yet_written_to_the_crm_cannot_be_quoted(app):
    note_id = app.note(write=False)

    with pytest.raises(NotQuotable, match="written to the CRM"):
        app.quotes.draft(note_id, REP)

    assert app.stored_quotes() == 0 and app.log() == []


def test_someone_else_cannot_draft_the_quote(app):
    note_id = app.note()

    with pytest.raises(NotAuthor):
        app.quotes.draft(note_id, "owner")

    assert app.stored_quotes() == 0
    (entry,) = app.log()
    assert entry[0:2] == ("owner", "refused")
    assert entry[2] == {"check": "author", "reason": "only the note's author may review it",
                        "note_id": note_id, "author": REP}


def test_a_note_with_no_confirmed_product_cannot_be_quoted(app):
    note_id = app.note(write=False)
    for c in app.store.candidates(note_id):
        if c.type == "item":
            app.store.reject(c.id, REP)
    app.writer.write_note(note_id, REP)

    with pytest.raises(NotQuotable, match="no confirmed product"):
        app.quotes.draft(note_id, REP)
    assert app.stored_quotes() == 0


def test_an_unknown_note_is_not_found(app):
    with pytest.raises(NotFound):
        app.quotes.draft(999, REP)
    with pytest.raises(NotFound):
        app.quotes.get(999)


@pytest.mark.parametrize("product_id, reason", [
    ("VIS-3D", "not yet effective"),   # available from 2027-02-01
    ("GRIP-2F-50", "inactive"),        # discontinued on 2026-09-01
])
def test_a_product_with_no_current_price_stops_the_quote(app, product_id, reason):
    text = f"Met Dana at Bayside Packaging. They want 2 ARM-6KG and 1 {product_id}."
    note_id = app.note(items=[_item("ARM-6KG", 2, "2 ARM-6KG"), _item(product_id, 1, f"1 {product_id}")],
                       text=text)

    with pytest.raises(NoCurrentPrice) as caught:
        app.quotes.draft(note_id, REP)

    assert caught.value.product_id == product_id and reason in caught.value.reason
    assert app.stored_quotes() == 0  # no partial quote, no estimate
    actor, outcome, details = app.log()[-1]
    assert (actor, outcome) == (REP, "failed")
    assert details["note_id"] == note_id and details["product_id"] == product_id
    assert reason in details["reason"]


def test_a_discount_larger_than_the_subtotal_is_refused(app):
    note_id = app.note()

    with pytest.raises(ValueError, match="larger than the subtotal"):
        app.quotes.draft(note_id, REP, discount=Decimal("45582.51"))

    assert app.stored_quotes() == 0
    assert app.log()[-1][1] == "failed"
    assert app.quotes.draft(note_id, REP, discount=Decimal("45582.50")).record["grand_total"] == "0.00"


@pytest.mark.parametrize("discount, error", [
    (100.0, TypeError), (100, TypeError), ("100", TypeError),
    (Decimal("-1"), ValueError), (Decimal("1.005"), ValueError), (Decimal("NaN"), ValueError),
])
def test_a_discount_in_the_wrong_form_is_refused(app, discount, error):
    note_id = app.note()
    with pytest.raises(error):
        app.quotes.draft(note_id, REP, discount=discount)
    assert app.stored_quotes() == 0


def test_a_policy_refusal_stops_the_quote(tmp_path):
    table = {k: v for k, v in POLICY_TABLE.items() if k != "quote.draft"}
    app = App(tmp_path / "app.db", table)
    try:
        note_id = app.note()
        with pytest.raises(ActionRefused):
            app.quotes.draft(note_id, REP)
        assert app.stored_quotes() == 0
        assert [outcome for _, outcome, _ in app.log()] == ["refused"]
    finally:
        app.close()


# --- A stored quote cannot be changed ----------------------------------------------------------


@pytest.mark.parametrize("sql", [
    "UPDATE quotes SET record = '{}'",
    "UPDATE quotes SET note_id = 99",
    "UPDATE quotes SET created_by = 'owner'",
    "DELETE FROM quotes",
])
def test_a_stored_quote_cannot_be_changed_even_with_raw_sql(app, sql):
    note_id = app.note()
    quote = app.quotes.draft(note_id, REP)

    conn = sqlite3.connect(app.db_path)
    with pytest.raises(sqlite3.IntegrityError, match="cannot be changed"):
        conn.execute(sql)
    conn.close()

    assert app.quotes.get(quote.id) == quote


# --- Any set of priced products is stored exactly as the engine priced it --------------------

PRICED_TODAY = sorted(
    pid for pid in CATALOG.product_names()
    if not pid.startswith(("VIS-3D", "GRIP-2F-50"))
)


@settings(max_examples=25, deadline=None)
@given(st.lists(st.tuples(st.sampled_from(PRICED_TODAY), st.integers(1, 20)), min_size=1, max_size=5,
                unique_by=lambda pick: pick[0]))
def test_any_quote_is_stored_exactly_as_the_engine_priced_it(tmp_path_factory, picks):
    app = App(tmp_path_factory.mktemp("q") / "app.db")
    try:
        text = "Met Dana at Bayside Packaging. They want " + ", ".join(
            f"{q} {pid}" for pid, q in picks) + "."
        items = [_item(pid, q, f"{q} {pid}") for pid, q in picks]
        note_id = app.note(items=items, text=text)

        quote = app.quotes.draft(note_id, REP)

        engine = price_quote(CATALOG, [QuoteLine(pid, q) for pid, q in picks], QUOTE_DAY)
        assert quote.record["subtotal"] == str(engine.subtotal)
        assert quote.record["grand_total"] == str(engine.grand_total)
        assert sum(Decimal(l["line_total"]) for l in quote.record["lines"]) == Decimal(quote.record["subtotal"])
    finally:
        app.close()
