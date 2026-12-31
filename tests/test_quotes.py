"""Tests for the quote draft: a written deal priced by the pricing engine and
stored as a snapshot that cannot be changed.

The notes go through the real flow (extraction, review, write to the mock CRM),
so a quote is only ever made from what a person confirmed.
"""

import dataclasses
import json
import sqlite3
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from fieldnote.audit import AuditLog
from fieldnote.candidates import CandidateStore, NotAuthor, NotFound
from fieldnote import quotes as quotes_module
from fieldnote.catalog import Catalog, NoCurrentPrice
from fieldnote.crm import MockCrm
from fieldnote.extraction import check_model_output
from fieldnote.policy import ActionRefused, PolicyEngine
from fieldnote.policy_table import POLICY_TABLE
from fieldnote.pricing import QuoteLine, price_quote
from fieldnote.quotes import NotQuotable, NotReleasable, QuoteStore, Step
from fieldnote.validation import check_quote
from fieldnote.writer import Writer

ROOT = Path(__file__).resolve().parent.parent
CATALOG_PATH = ROOT / "data" / "catalog.csv"
CATALOG = Catalog.from_csv(CATALOG_PATH)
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

    def __init__(self, db_path, table=POLICY_TABLE, catalog_path=CATALOG_PATH):
        self.db_path = db_path
        self.audit = AuditLog(db_path, clock=CLOCK)
        self.policy = PolicyEngine(self.audit, table)
        self.store = CandidateStore(db_path, policy=self.policy, audit=self.audit,
                                    product_names=CATALOG.product_names(), clock=CLOCK)
        self.crm = MockCrm(db_path)
        self.writer = Writer(db_path, store=self.store, crm=self.crm, policy=self.policy,
                             audit=self.audit, clock=CLOCK)
        self.quotes = QuoteStore(db_path, store=self.store, catalog=CATALOG,
                                 catalog_path=catalog_path, policy=self.policy,
                                 audit=self.audit, clock=CLOCK)

    def note(self, items=EXAMPLE_A_ITEMS, text=NOTE, author=REP, write=True):
        """Submit a note, confirm every suggestion, and (by default) write it to the CRM."""
        note = self.store.submit_note(text, author)
        self.store.save_extraction(note.id, check_model_output(text, answer(items), CATALOG.product_names()))
        for c in self.store.candidates(note.id):
            if c.state == "pending" and not (c.type == "item" and c.product_id is None):
                self.store.confirm(c.id, author)
        self.store.save_account_search(note.id, ())
        self.store.choose_account(note.id, author, None)  # a new customer
        self.store.save_contact_search(note.id, ())
        self.store.choose_contact(note.id, author, None)  # and a new contact
        self.store.enter_address(note.id, author, {}, skip=True)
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
    assert (quote.note_id, quote.created_by, quote.state) == (note_id, REP, "validated")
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


# --- Every quote is recalculated by the independent checker -------------------------------------
#
# To show that a wrong quote is caught, these tests replace the pricing engine
# with one that makes a mistake.

A_CENT = Decimal("0.01")


def wrong_total(catalog, lines, on_date, discount):
    priced = price_quote(catalog, lines, on_date, discount)
    return dataclasses.replace(priced, grand_total=priced.grand_total + A_CENT)


def drops_a_product(catalog, lines, on_date, discount):
    return price_quote(catalog, lines[:-1], on_date, discount)


def changes_a_quantity(catalog, lines, on_date, discount):
    changed = [QuoteLine(lines[0].product_id, lines[0].quantity + 1), *lines[1:]]
    return price_quote(catalog, changed, on_date, discount)


def swaps_two_products(catalog, lines, on_date, discount):
    return price_quote(catalog, [lines[1], lines[0], *lines[2:]], on_date, discount)


def uses_yesterdays_date(catalog, lines, on_date, discount):
    return price_quote(catalog, lines, on_date - timedelta(days=1), discount)


def test_a_correct_quote_is_validated_and_logged(app):
    note_id = app.note()

    quote = app.quotes.draft(note_id, REP)

    assert (quote.state, quote.problems) == ("validated", ())
    assert (quote.checked_by, quote.checked_at) == (REP, "2026-11-14T15:00:00+00:00")
    assert app.quotes.get(quote.id) == quote
    log = app.log("quote.validate")
    assert [(actor, outcome) for actor, outcome, _ in log] == [(REP, "allowed"), (REP, "succeeded")]
    assert log[0][2]["tier"] == "green"
    assert log[1][2] == {"quote_id": quote.id, "note_id": note_id, "result": "validated", "problems": []}


@pytest.mark.parametrize("broken_engine, field", [
    (wrong_total, "grand_total"),
    # The figures of the next four add up, so only comparing the quote with
    # the confirmed note can catch them.
    (drops_a_product, "note.items"),
    (changes_a_quantity, "note.items"),
    (swaps_two_products, "note.items"),
    (uses_yesterdays_date, "priced_on"),
])
def test_a_wrong_quote_fails_its_check(app, monkeypatch, broken_engine, field):
    note_id = app.note()
    monkeypatch.setattr(quotes_module, "price_quote", broken_engine)

    quote = app.quotes.draft(note_id, REP)

    assert quote.state == "failed"
    assert [p["field"] for p in quote.problems] == [field]
    assert app.quotes.get(quote.id) == quote  # kept as a record, with its problems
    actor, outcome, details = app.log("quote.validate")[-1]
    assert (actor, outcome) == (REP, "failed")
    assert details == {"quote_id": quote.id, "note_id": note_id, "result": "failed", "problems": [field]}


def test_a_problem_says_what_was_stored_and_what_was_expected(app, monkeypatch):
    note_id = app.note()
    monkeypatch.setattr(quotes_module, "price_quote", wrong_total)
    assert app.quotes.draft(note_id, REP).problems == (
        {"field": "grand_total", "stored": "45582.51", "expected": "45582.50"},)

    monkeypatch.setattr(quotes_module, "price_quote", changes_a_quantity)
    assert app.quotes.draft(note_id, REP).problems == (
        {"field": "note.items", "stored": "3 x ARM-6KG, 1 x WAR-ARM-2Y, 1 x SVC-SHIP",
         "expected": "2 x ARM-6KG, 1 x WAR-ARM-2Y, 1 x SVC-SHIP"},)


def test_the_checker_reads_the_catalog_file_itself(tmp_path):
    # The engine priced from the catalog loaded at startup. If the file says
    # something else by now, the two disagree and the quote fails.
    changed = tmp_path / "catalog.csv"
    changed.write_text(CATALOG_PATH.read_text(encoding="utf-8").replace("18450.00", "18000.00"),
                       encoding="utf-8")
    app = App(tmp_path / "app.db", catalog_path=changed)
    try:
        quote = app.quotes.draft(app.note(), REP)
        assert quote.state == "failed"
        assert {"field": "lines[0].unit_price", "stored": "18450.00", "expected": "18000.00"} in quote.problems
    finally:
        app.close()


def test_a_missing_catalog_file_fails_the_quote_instead_of_passing_it(tmp_path):
    app = App(tmp_path / "app.db", catalog_path=tmp_path / "nowhere.csv")
    try:
        quote = app.quotes.draft(app.note(), REP)
        assert quote.state == "failed" and quote.problems[0]["field"] == "catalog"
    finally:
        app.close()


def test_a_failed_quote_does_not_stop_a_new_one(app, monkeypatch):
    note_id = app.note()
    with monkeypatch.context() as m:
        m.setattr(quotes_module, "price_quote", wrong_total)
        failed = app.quotes.draft(note_id, REP)
    good = app.quotes.draft(note_id, REP)
    assert [(q.id, q.state) for q in app.quotes.for_note(note_id)] == [
        (failed.id, "failed"), (good.id, "validated")]


def test_checking_again_changes_nothing(app):
    quote = app.quotes.draft(app.note(), REP)
    before = len(app.audit.events())
    assert app.quotes.validate(quote.id, REP) == quote
    assert len(app.audit.events()) == before
    with pytest.raises(NotFound):
        app.quotes.validate(999, REP)


def test_a_policy_refusal_leaves_the_quote_unchecked(tmp_path):
    table = {k: v for k, v in POLICY_TABLE.items() if k != "quote.validate"}
    app = App(tmp_path / "app.db", table)
    try:
        note_id = app.note()
        with pytest.raises(ActionRefused):
            app.quotes.draft(note_id, REP)
        (quote,) = app.quotes.for_note(note_id)
        assert (quote.state, quote.checked_by, quote.problems) == ("draft", None, None)
        assert [outcome for _, outcome, _ in app.log("quote.validate")] == ["refused"]
    finally:
        app.close()


def unchecked_quote(app, checked=None):
    """A quote saved but not checked, written straight into the database."""
    checked = checked or app.quotes.draft(app.note(), REP)
    conn = sqlite3.connect(app.db_path)
    with conn:
        new_id = conn.execute(
            "INSERT INTO quotes (note_id, created_by, created_at, state, record)"
            " SELECT note_id, created_by, created_at, 'draft', record FROM quotes WHERE id = ?",
            (checked.id,)).lastrowid
    conn.close()
    return new_id


def refused_by_database(app, sql, *values):
    conn = sqlite3.connect(app.db_path)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            with conn:
                conn.execute(sql, values)
    finally:
        conn.close()


def test_the_database_refuses_to_mark_an_unchecked_quote_validated(app):
    quote_id = unchecked_quote(app)
    refused_by_database(app, "UPDATE quotes SET state = 'validated' WHERE id = ?", quote_id)
    refused_by_database(app, "INSERT INTO quotes (note_id, created_by, created_at, state, record)"
                             " SELECT note_id, created_by, created_at, 'validated', record"
                             " FROM quotes WHERE id = ?", quote_id)
    assert app.quotes.get(quote_id).state == "draft"
    assert app.quotes.validate(quote_id, REP).state == "validated"  # the real check still works


def test_the_database_never_lets_a_failed_quote_become_validated(app, monkeypatch):
    note_id = app.note()
    monkeypatch.setattr(quotes_module, "price_quote", wrong_total)
    quote = app.quotes.draft(note_id, REP)

    for state in ("validated", "draft"):
        refused_by_database(app, "UPDATE quotes SET state = ? WHERE id = ?", state, quote.id)
    refused_by_database(app, "UPDATE quote_checks SET problems = '[]' WHERE quote_id = ?", quote.id)
    refused_by_database(app, "DELETE FROM quote_checks WHERE quote_id = ?", quote.id)
    # "Insert or replace" swaps a whole row without counting as an update or a delete.
    refused_by_database(app, "INSERT OR REPLACE INTO quote_checks"
                             " SELECT quote_id, checked_by, checked_at, '[]' FROM quote_checks")
    refused_by_database(app, "INSERT OR REPLACE INTO quotes"
                             " SELECT id, note_id, created_by, created_at, 'draft', record FROM quotes")
    assert app.quotes.get(quote.id) == quote


@settings(max_examples=200, deadline=None)
@given(
    st.lists(st.tuples(st.sampled_from(sorted(CATALOG.product_names())), st.integers(1, 40)),
             min_size=1, max_size=5),
    st.dates(date(2026, 1, 1), date(2027, 12, 31)),
    st.sampled_from(["0", "0.01", "12.34", "500"]),
    st.sampled_from(["total_before_tax", "total_tax", "subtotal", "grand_total"]),
)
# 6 x 1,875.50 is taxed 731.445: an exact half cent, where a wrong rounding rule
# shows. Random picks rarely land on one, so this case always runs.
@example([("GRIP-VAC-4", 6)], date(2026, 11, 14), "0", "total_tax")
def test_the_engine_and_the_checker_agree_and_a_cent_is_always_noticed(picks, day, discount, field):
    try:
        priced = price_quote(CATALOG, [QuoteLine(*pick) for pick in picks], day, Decimal(discount))
    except (NoCurrentPrice, ValueError):
        return  # no quote was made, so there is nothing to check
    record = quotes_module._record(priced)
    assert check_quote(record, CATALOG_PATH) == []
    record[field] = str(Decimal(record[field]) + A_CENT)
    assert [p.field for p in check_quote(record, CATALOG_PATH)] == [field]


# --- Releasing a quote, and the owner's approval of a discount -----------------------------------
#
# "Released" is only a status. Nothing is sent to anyone.

OWNER = "owner"
NOW = "2026-11-14T15:00:00+00:00"
TOO_MUCH = "too much for a first order"


def plain(app, author=REP):
    return app.quotes.draft(app.note(author=author), author)


def discounted(app, author=REP):
    return app.quotes.draft(app.note(author=author), author, Decimal("500"))


def waiting(app, author=REP):
    return app.quotes.request_approval(discounted(app, author).id, author)


def test_the_salesperson_releases_a_quote_without_a_discount(app):
    quote = plain(app)

    released = app.quotes.release(quote.id, REP)

    assert released.state == "released"
    assert released.steps == (Step("released", REP, NOW),)
    assert released.record == quote.record
    assert app.quotes.get(quote.id) == released
    log = app.log("quote.release")
    assert [(actor, outcome) for actor, outcome, _ in log] == [(REP, "allowed"), (REP, "succeeded")]
    assert log[0][2]["tier"] == "yellow"
    assert log[1][2] == {"quote_id": quote.id, "note_id": quote.note_id, "result": "released"}


def test_nobody_else_releases_the_salespersons_quote(app):
    quote = plain(app)
    with pytest.raises(ActionRefused, match="other than the record owner"):
        app.quotes.release(quote.id, OWNER)
    assert app.quotes.get(quote.id) == quote
    assert [(actor, outcome) for actor, outcome, _ in app.log("quote.release")] == [(OWNER, "refused")]


@pytest.mark.parametrize("actor", [REP, OWNER])
def test_a_discounted_quote_cannot_skip_the_approval(app, actor):
    quote = discounted(app)
    with pytest.raises(ActionRefused, match="needs approval by owner"):
        app.quotes.release(quote.id, actor)
    assert app.quotes.get(quote.id) == quote
    assert app.log("quote.release") == []  # never treated as an ordinary release
    ((who, outcome, details),) = app.log("quote.release_discounted")
    assert (who, outcome, details["tier"]) == (actor, "refused", "red")


def test_the_owner_approves_a_discount(app):
    quote = discounted(app)

    asked = app.quotes.request_approval(quote.id, REP)
    assert (asked.state, asked.steps) == ("awaiting_approval", (Step("requested", REP, NOW),))

    approved = app.quotes.approve(quote.id, OWNER)
    assert approved.state == "released"
    assert approved.steps == (Step("requested", REP, NOW), Step("released", OWNER, NOW))
    assert approved.record == quote.record

    assert [(actor, outcome) for actor, outcome, _ in app.log("quote.request_approval")] == [
        (REP, "allowed"), (REP, "succeeded")]
    decision, result = app.log("quote.release_discounted")
    assert decision[:2] == (REP, "allowed")  # the requester's action, approved by the owner
    assert (decision[2]["tier"], decision[2]["approved_by"]) == ("red", OWNER)
    assert result == (OWNER, "succeeded",
                      {"quote_id": quote.id, "note_id": quote.note_id, "result": "released"})


def test_the_owner_declines_a_discount_with_a_reason(app):
    quote = waiting(app)

    declined = app.quotes.decline(quote.id, OWNER, f"  {TOO_MUCH} ")

    assert declined.state == "declined"
    assert declined.steps[-1] == Step("declined", OWNER, NOW, TOO_MUCH)
    decision, result = app.log("quote.decline_discounted")
    assert (decision[1], decision[2]["tier"], decision[2]["approved_by"]) == ("allowed", "red", OWNER)
    assert result == (OWNER, "succeeded", {"quote_id": quote.id, "note_id": quote.note_id,
                                           "result": "declined", "reason": TOO_MUCH})
    # The way forward is a new quote for the same note.
    assert app.quotes.draft(quote.note_id, REP, Decimal("100")).state == "validated"


@pytest.mark.parametrize("reason", ["", "   ", "x" * 501, None])
def test_declining_needs_a_short_reason(app, reason):
    quote = waiting(app)
    with pytest.raises(ValueError, match="reason"):
        app.quotes.decline(quote.id, OWNER, reason)
    assert app.quotes.get(quote.id) == quote


@pytest.mark.parametrize("author", [REP, OWNER])
def test_nobody_decides_on_their_own_discount(app, author):
    # The owner too: the approver must always be someone else.
    quote = waiting(app, author)
    with pytest.raises(ActionRefused, match="self-approval is not allowed"):
        app.quotes.approve(quote.id, author)
    with pytest.raises(ActionRefused, match="self-approval is not allowed"):
        app.quotes.decline(quote.id, author, TOO_MUCH)
    assert app.quotes.get(quote.id) == quote
    for action in ("quote.release_discounted", "quote.decline_discounted"):
        ((who, outcome, details),) = app.log(action)
        assert (who, outcome, details["approved_by"]) == (author, "refused", author)


def test_only_the_named_approver_decides(app):
    quote = waiting(app, OWNER)
    with pytest.raises(ActionRefused, match="someone other than owner"):
        app.quotes.approve(quote.id, REP)
    with pytest.raises(ActionRefused, match="someone other than owner"):
        app.quotes.decline(quote.id, REP, TOO_MUCH)
    assert app.quotes.get(quote.id) == quote
    assert app.log("quote.release_discounted")[0][2]["request_details"]["decided_by"] == REP


def test_only_the_person_who_drafted_it_asks_for_approval(app):
    quote = discounted(app)
    with pytest.raises(NotAuthor):
        app.quotes.request_approval(quote.id, OWNER)
    assert app.quotes.get(quote.id) == quote
    assert [(actor, outcome) for actor, outcome, _ in app.log("quote.request_approval")] == [
        (OWNER, "refused")]


def test_a_quote_without_a_discount_needs_no_approval(app):
    quote = plain(app)
    with pytest.raises(NotReleasable, match="no discount"):
        app.quotes.request_approval(quote.id, REP)
    assert app.quotes.get(quote.id) == quote


STEPS = {
    "release": lambda app, q: app.quotes.release(q.id, REP),
    "request": lambda app, q: app.quotes.request_approval(q.id, REP),
    "approve": lambda app, q: app.quotes.approve(q.id, OWNER),
    "decline": lambda app, q: app.quotes.decline(q.id, OWNER, TOO_MUCH),
}


def failed(app, monkeypatch, discount):
    with monkeypatch.context() as m:
        m.setattr(quotes_module, "price_quote", wrong_total)
        return app.quotes.draft(app.note(), REP, Decimal(discount))


def unchecked(app, monkeypatch, discount):
    checked = app.quotes.draft(app.note(), REP, Decimal(discount))
    return app.quotes.get(unchecked_quote(app, checked))


def released(app, monkeypatch, discount):
    if discount == "0":
        return app.quotes.release(plain(app).id, REP)
    return app.quotes.approve(waiting(app).id, OWNER)


def declined(app, monkeypatch, discount):
    return app.quotes.decline(waiting(app).id, OWNER, TOO_MUCH)


@pytest.mark.parametrize("step", STEPS)
@pytest.mark.parametrize("make, discount, why", [
    (failed, "0", "failed its check"), (failed, "500", "failed its check"),
    (unchecked, "0", "not been checked"), (unchecked, "500", "not been checked"),
    (released, "0", "already released"), (released, "500", "already released"),
    (declined, "500", "declined"),
])
def test_these_quotes_never_move(app, monkeypatch, make, discount, why, step):
    quote = make(app, monkeypatch, discount)
    before = len(app.audit.events())
    with pytest.raises(NotReleasable, match=why):
        STEPS[step](app, quote)
    assert app.quotes.get(quote.id) == quote
    (event,) = app.audit.events()[before:]  # the attempt is on record
    assert (event.outcome, event.details["quote_id"]) == ("refused", quote.id)


@pytest.mark.parametrize("step", ["approve", "decline"])
def test_the_owner_cannot_decide_before_being_asked(app, step):
    quote = discounted(app)
    with pytest.raises(NotReleasable, match="nobody has asked"):
        STEPS[step](app, quote)
    assert app.quotes.get(quote.id) == quote


@pytest.mark.parametrize("step", ["release", "request"])
def test_a_waiting_quote_waits_for_the_owner(app, step):
    quote = waiting(app)
    with pytest.raises(NotReleasable, match="waiting for approval"):
        STEPS[step](app, quote)
    assert app.quotes.get(quote.id) == quote


@pytest.mark.parametrize("step", STEPS)
def test_an_unknown_quote_is_not_found(app, step):
    with pytest.raises(NotFound):
        STEPS[step](app, dataclasses.replace(plain(app), id=999))


@pytest.mark.parametrize("action, make, step", [
    ("quote.release", plain, "release"),
    ("quote.request_approval", discounted, "request"),
    ("quote.release_discounted", waiting, "approve"),
    ("quote.decline_discounted", waiting, "decline"),
])
def test_a_step_missing_from_the_policy_table_is_refused(tmp_path, action, make, step):
    app = App(tmp_path / "app.db", {k: v for k, v in POLICY_TABLE.items() if k != action})
    try:
        quote = make(app)
        with pytest.raises(ActionRefused, match="not in policy table"):
            STEPS[step](app, quote)
        assert app.quotes.get(quote.id) == quote
    finally:
        app.close()


def add_step(app, quote_id, step, actor, reason=None):
    conn = sqlite3.connect(app.db_path)
    with conn:
        conn.execute("INSERT INTO quote_steps VALUES (?, ?, ?, ?, ?)",
                     (quote_id, step, actor, NOW, reason))
    conn.close()


def set_state(app, quote_id, state):
    refused_by_database(app, "UPDATE quotes SET state = ? WHERE id = ?", state, quote_id)


def test_the_database_refuses_a_release_nobody_made(app):
    for quote in (plain(app), discounted(app), waiting(app)):
        for state in ("released", "declined"):
            set_state(app, quote.id, state)
        assert app.quotes.get(quote.id) == quote


def test_the_database_refuses_a_discount_released_without_a_second_person(app):
    alone = discounted(app)
    add_step(app, alone.id, "released", REP)
    set_state(app, alone.id, "released")  # never asked

    own = waiting(app)
    add_step(app, own.id, "released", REP)
    set_state(app, own.id, "released")  # approved by the person who asked

    also_own = waiting(app)
    add_step(app, also_own.id, "declined", REP, TOO_MUCH)
    set_state(app, also_own.id, "declined")


def test_the_database_refuses_someone_elses_release_or_request(app):
    quote = plain(app)
    add_step(app, quote.id, "released", OWNER)
    set_state(app, quote.id, "released")

    quote = discounted(app)
    add_step(app, quote.id, "requested", OWNER)
    set_state(app, quote.id, "awaiting_approval")

    quote = plain(app)  # nothing to approve on a quote without a discount
    add_step(app, quote.id, "requested", REP)
    set_state(app, quote.id, "awaiting_approval")


def test_the_database_keeps_every_step_and_final_state(app):
    approved = app.quotes.approve(waiting(app).id, OWNER)
    refused = app.quotes.decline(waiting(app).id, OWNER, TOO_MUCH)

    refused_by_database(app, "UPDATE quote_steps SET actor = 'sales_rep'")
    refused_by_database(app, "DELETE FROM quote_steps")
    refused_by_database(app, "INSERT OR REPLACE INTO quote_steps"
                             " SELECT quote_id, step, 'someone', at, reason FROM quote_steps")
    for quote in (approved, refused):
        for state in ("draft", "validated", "failed", "awaiting_approval", "released", "declined"):
            if state != quote.state:
                set_state(app, quote.id, state)
        assert app.quotes.get(quote.id) == quote


def test_a_database_made_before_approvals_can_release_quotes(tmp_path):
    # An older database holds a rule under this name that allows no release.
    app = App(tmp_path / "app.db")
    quote = plain(app)
    app.close()
    conn = sqlite3.connect(tmp_path / "app.db")
    conn.execute("CREATE TRIGGER quotes_state_follows_check BEFORE UPDATE OF state ON quotes"
                 " WHEN OLD.state != 'draft' BEGIN SELECT RAISE(ABORT, 'the state must follow the check'); END")
    conn.close()

    app = App(tmp_path / "app.db")
    try:
        assert app.quotes.release(quote.id, REP).state == "released"
    finally:
        app.close()
