"""Tests for the customer's addresses: read from the CRM, the missing parts typed
by the note's author, and what the CRM has never overwritten.

The CRM here is the mock. The live client's side is in test_zoho.py.
"""

import json
import sqlite3

import pytest
from test_writer import REP, App

from fieldnote import candidates, crm
from fieldnote.candidates import ADDRESS_FIELDS, NotAuthor, NoteLocked
from fieldnote.crm import Account, CrmError, CrmSetupError
from fieldnote.policy import ActionRefused
from fieldnote.policy_table import POLICY_TABLE
from fieldnote.writer import NotReady

FULL = {
    "billing_street": "1 Main St", "billing_city": "Tampa", "billing_state": "FL",
    "billing_code": "33602", "billing_country": "USA",
    "shipping_street": "9 Dock Rd", "shipping_city": "Boca Raton", "shipping_state": "FL",
    "shipping_code": "33431", "shipping_country": "USA",
}
BILLING = {k: v for k, v in FULL.items() if k.startswith("billing")}
SHIPPING = {k: v for k, v in FULL.items() if k.startswith("shipping")}
UNDECIDED = "the addresses are not settled: fill in what is missing, or say you do not have it all yet"


@pytest.fixture
def app(tmp_path):
    a = App(tmp_path / "app.db")
    yield a
    a.close()


def note_for(app, address=None):
    """A note ready to write except for the addresses. address is what the CRM
    has for its customer; None: the customer is new."""
    note_id = app.reviewed_note(choose=False)["account"].note_id
    account = None
    if address is not None:
        account = app.crm.save_account(Account("Bayside Packaging", "mock-user-owner", address or None))
    app.writer.find_accounts(note_id, REP, "Bayside")
    app.store.choose_account(note_id, REP, account)
    app.new_contact(note_id)
    app.crm.calls.clear()
    return note_id, account


def saved(app, account_id=None):
    """The customer as the CRM has it now."""
    if account_id:
        return app.crm.get(account_id).fields
    (account,) = app.crm.records("Accounts")
    return account.fields


def reject_items(app, note_id):
    for c in app.store.candidates(note_id):
        if c.type == "item":
            app.store.reject(c.id, REP)


def test_the_store_and_the_crm_adapter_mean_the_same_ten_parts():
    assert candidates.ADDRESS_FIELDS == crm.ADDRESS_FIELDS == tuple(FULL)


# --- When it asks ---------------------------------------------------------------------------


@pytest.mark.parametrize("address", [None, {}, BILLING])
def test_a_deal_is_not_written_until_the_addresses_are_settled(app, address):
    note_id, _ = note_for(app, address)
    if address is not None:
        with pytest.raises(NotReady):  # not even looked at yet
            app.writer.write_note(note_id, REP)
        app.writer.find_address(note_id, REP)
    app.crm.calls.clear()
    with pytest.raises(NotReady) as caught:
        app.writer.write_note(note_id, REP)
    assert caught.value.problems == (UNDECIDED,)
    assert app.crm.calls == []


def test_a_note_with_no_product_asks_for_no_address(app):
    note_id, account = note_for(app, {})
    reject_items(app, note_id)
    app.writer.write_note(note_id, REP)
    assert not {"read_address", "fill_account"} & set(app.crm.calls)
    assert saved(app, account) == {"name": "Bayside Packaging", "owner_id": "mock-user-owner"}


@pytest.mark.parametrize("existing", [True, False])
def test_an_address_typed_before_the_products_were_rejected_is_not_saved(app, existing):
    note_id, _ = note_for(app, {} if existing else None)
    if existing:
        app.writer.find_address(note_id, REP)
    app.store.enter_address(note_id, REP, FULL)
    reject_items(app, note_id)
    app.writer.write_note(note_id, REP)
    assert not any(part in saved(app) for part in FULL)


def test_a_customer_with_both_addresses_is_asked_nothing(app):
    note_id, account = note_for(app, FULL)
    before = saved(app, account)
    state = app.writer.find_address(note_id, REP)
    assert (state.known, state.missing, state.decided) == (FULL, (), True)
    with pytest.raises(ValueError, match="already has both addresses"):
        app.store.enter_address(note_id, REP, {"billing_city": "Miami"})
    app.writer.write_note(note_id, REP)
    assert "fill_account" not in app.crm.calls and saved(app, account) == before


def test_looking_shows_what_is_there_and_what_is_missing(app):
    note_id, account = note_for(app, BILLING | {"shipping_city": "Boca Raton"})
    assert app.store.address(note_id).missing is None  # not looked at yet
    before = saved(app, account)

    state = app.writer.find_address(note_id, REP)

    assert state == app.store.address(note_id)
    assert state.known == BILLING | {"shipping_city": "Boca Raton"}
    assert state.missing == ("shipping_street", "shipping_state", "shipping_code", "shipping_country")
    assert (state.answer, state.skipped, state.decided) == (None, False, False)
    assert app.crm.calls == ["read_address"] and saved(app, account) == before
    assert [(e.actor, e.outcome) for e in app.audit.events() if e.action_type == "crm.search"][-2:] == [
        (REP, "allowed"), (REP, "succeeded")]


def test_a_new_customer_needs_all_ten_and_no_look(app):
    note_id, _ = note_for(app)
    state = app.store.address(note_id)
    assert (state.known, state.missing) == ({}, ADDRESS_FIELDS)
    with pytest.raises(ValueError, match="new customer"):
        app.writer.find_address(note_id, REP)
    assert app.crm.calls == []


def test_before_a_customer_is_picked_there_is_no_address(app):
    note_id = app.reviewed_note(choose=False)["account"].note_id
    assert app.store.address(note_id) is None
    for attempt in (lambda: app.writer.find_address(note_id, REP),
                    lambda: app.store.enter_address(note_id, REP, FULL)):
        with pytest.raises(ValueError, match="pick the customer first"):
            attempt()


def test_nothing_can_be_typed_before_the_look(app):
    note_id, _ = note_for(app, {})
    with pytest.raises(ValueError, match="look up"):
        app.store.enter_address(note_id, REP, {}, skip=True)


# --- What is saved ----------------------------------------------------------------------------


def test_only_the_missing_parts_are_added(app):
    had = BILLING | {"shipping_city": "Boca Raton"}
    note_id, account = note_for(app, had)
    app.writer.find_address(note_id, REP)
    typed = {k: v for k, v in FULL.items() if k not in had}
    assert app.store.enter_address(note_id, REP, typed).decided

    result = app.writer.write_note(note_id, REP)

    assert saved(app, account) == {"name": "Bayside Packaging", "owner_id": "mock-user-owner"} | FULL
    assert result.records[0].result == "existing customer, filled in the shipping address"
    assert app.crm.calls.count("fill_account") == 1 and "save_account" not in app.crm.calls


def test_a_new_customer_is_created_with_both_addresses(app):
    note_id, _ = note_for(app)
    app.store.enter_address(note_id, REP, FULL)
    result = app.writer.write_note(note_id, REP)
    assert saved(app) == {"name": "Bayside Packaging", "owner_id": "mock-user-sales_rep"} | FULL
    assert result.records[0].result == "written" and "fill_account" not in app.crm.calls


def test_what_someone_added_meanwhile_is_kept_and_said(app):
    note_id, account = note_for(app, BILLING)
    app.writer.find_address(note_id, REP)
    app.store.enter_address(note_id, REP, SHIPPING)
    app.crm.fill_account(account, {"shipping_city": "Miami", "shipping_state": "FL"})

    result = app.writer.write_note(note_id, REP)

    assert saved(app, account)["shipping_city"] == "Miami"
    assert saved(app, account)["shipping_street"] == "9 Dock Rd"
    # The state was the same, so there is nothing to say about it.
    assert result.records[0].result == (
        "existing customer, filled in the shipping address, kept the CRM's own shipping city")


def test_saying_he_does_not_have_it_all_still_saves_what_he_typed(app):
    note_id, account = note_for(app, {})
    app.writer.find_address(note_id, REP)
    state = app.store.enter_address(note_id, REP, SHIPPING, skip=True)
    assert (state.answer, state.skipped, state.decided) == (SHIPPING, True, True)
    app.writer.write_note(note_id, REP)
    assert {k: v for k, v in saved(app, account).items() if k in FULL} == SHIPPING


@pytest.mark.parametrize("existing", [True, False])
def test_skipping_it_all_writes_the_note_and_no_address(app, existing):
    note_id, _ = note_for(app, {} if existing else None)
    if existing:
        app.writer.find_address(note_id, REP)
    app.store.enter_address(note_id, REP, {}, skip=True)
    assert app.writer.write_note(note_id, REP).locked
    assert "fill_account" not in app.crm.calls
    assert not any(part in saved(app) for part in FULL)


# --- What may be typed --------------------------------------------------------------------------


def test_leaving_something_out_has_to_be_said(app):
    note_id, _ = note_for(app)
    typed = {k: v for k, v in FULL.items() if k not in ("billing_street", "shipping_code")}
    for blank in ({}, {"billing_street": "  ", "shipping_code": ""}):
        with pytest.raises(ValueError, match="still missing: billing street, shipping zip"):
            app.store.enter_address(note_id, REP, typed | blank)
    assert app.store.address(note_id).answer is None


@pytest.mark.parametrize("parts, problem", [
    ({"billing_planet": "Earth"}, "not part of an address"),
    ({"name": "Someone Else"}, "not part of an address"),
    ({"owner_id": "mock-user-owner"}, "not part of an address"),
    ({"billing_city": "Miami"}, "already has the billing city"),
    ({"shipping_street": "x" * 251}, "too long"),
    ({"shipping_city": "x" * 101}, "too long"),
    ({"shipping_city": 7}, "must be text"),
    ({"shipping_city": None}, "must be text"),
])
def test_only_missing_parts_as_short_text(app, parts, problem):
    note_id, _ = note_for(app, BILLING)
    app.writer.find_address(note_id, REP)
    with pytest.raises(ValueError, match=problem):
        app.store.enter_address(note_id, REP, parts, skip=True)
    assert app.store.address(note_id).answer is None


def test_spaces_and_line_breaks_are_tidied(app):
    note_id, _ = note_for(app)
    app.store.enter_address(note_id, REP, FULL | {"billing_street": "  1 Main St\n Suite 4 "})
    assert app.store.address(note_id).answer["billing_street"] == "1 Main St Suite 4"


def test_hostile_text_is_only_text(app):
    text = "Robert'); DROP TABLE address_answers;-- <script>alert(1)</script>"
    note_id, _ = note_for(app)
    app.store.enter_address(note_id, REP, FULL | {"billing_street": text})
    app.writer.write_note(note_id, REP)
    assert saved(app)["billing_street"] == text


# --- Who may type it, and when ---------------------------------------------------------------------


def test_only_the_notes_author(app):
    note_id, _ = note_for(app, {})
    with pytest.raises(NotAuthor):
        app.writer.find_address(note_id, "owner")
    assert app.crm.calls == []
    app.writer.find_address(note_id, REP)
    with pytest.raises(NotAuthor):
        app.store.enter_address(note_id, "owner", FULL)
    assert app.store.address(note_id).answer is None
    refused = [(e.actor, e.action_type) for e in app.audit.events() if e.outcome == "refused"]
    assert refused == [("owner", "crm.search"), ("owner", "crm.enter_address")]


@pytest.mark.parametrize("missing", ["crm.search", "crm.enter_address"])
def test_an_action_missing_from_the_policy_table_is_refused(tmp_path, missing):
    app = App(tmp_path / "x.db", {k: v for k, v in POLICY_TABLE.items() if k != missing})
    note_id = app.reviewed_note(choose=False)["account"].note_id
    account = app.crm.save_account(Account("Bayside Packaging"))
    app.store.save_account_search(note_id, (candidates.FoundAccount(account, "Bayside Packaging", None),))
    app.store.choose_account(note_id, REP, account)
    app.crm.calls.clear()
    with pytest.raises(ActionRefused):
        app.writer.find_address(note_id, REP)
        app.store.enter_address(note_id, REP, FULL)
    assert app.crm.calls == ([] if missing == "crm.search" else ["read_address"])
    assert app.store.address(note_id).answer is None
    app.close()


def test_the_log_says_which_parts_and_not_the_address(app):
    note_id, _ = note_for(app, BILLING)
    app.writer.find_address(note_id, REP)
    app.store.enter_address(note_id, REP, SHIPPING)
    app.store.enter_address(note_id, REP, SHIPPING)  # a second tap is not logged again
    app.writer.write_note(note_id, REP)
    (entry,) = [e for e in app.audit.events() if e.action_type == "crm.enter_address"]
    assert (entry.actor, entry.outcome) == (REP, "allowed")
    assert entry.details["request_details"] == {"note_id": note_id, "parts": sorted(SHIPPING), "skipped": False}
    log = json.dumps([e.details for e in app.audit.events()])
    assert "9 Dock Rd" not in log and "1 Main St" not in log


def test_the_answer_belongs_to_the_picked_customer(app):
    note_id, _ = note_for(app, {})
    app.writer.find_address(note_id, REP)
    app.store.enter_address(note_id, REP, FULL)
    app.store.choose_account(note_id, REP, None)  # no: it is a new one
    app.new_contact(note_id)
    assert app.store.address(note_id).answer is None
    with pytest.raises(NotReady):
        app.writer.write_note(note_id, REP)


def test_the_look_belongs_to_the_picked_customer_too(app):
    # The first customer has both addresses. The second must not pass for complete.
    note_id, _ = note_for(app, FULL)
    other = app.crm.save_account(Account("Bayside Marina"))
    assert app.writer.find_address(note_id, REP).decided
    app.writer.find_accounts(note_id, REP, "Bayside")
    app.store.choose_account(note_id, REP, other)
    state = app.store.address(note_id)
    assert (state.known, state.missing, state.decided) == ({}, None, False)


def test_filling_in_passes_the_policy_check_first(app, monkeypatch):
    note_id, _ = note_for(app, {})
    app.writer.find_address(note_id, REP)
    app.store.enter_address(note_id, REP, FULL)
    before_the_call = []
    real = app.crm.fill_account

    def watched(*args):
        before_the_call.append([(e.action_type, e.outcome) for e in app.audit.events()][-1])
        return real(*args)
    monkeypatch.setattr(app.crm, "fill_account", watched)
    with pytest.raises(ActionRefused):
        app.writer.write_note(note_id, "owner")
    assert before_the_call == []
    app.writer.write_note(note_id, REP)
    assert before_the_call == [("crm.upsert", "allowed")]


def test_a_written_note_keeps_its_address(app):
    note_id, _ = note_for(app)
    app.store.enter_address(note_id, REP, FULL)
    app.writer.write_note(note_id, REP)
    with pytest.raises(NoteLocked):
        app.store.enter_address(note_id, REP, FULL | {"billing_city": "Miami"})
    with pytest.raises(NoteLocked):
        app.writer.find_address(note_id, REP)
    conn = sqlite3.connect(app.db_path)
    for change in ("UPDATE address_answers SET parts = '{}'", "DELETE FROM address_answers",
                   "INSERT OR REPLACE INTO address_answers SELECT note_id, customer, '{}', skipped,"
                   " entered_by, entered_at FROM address_answers"):
        with pytest.raises(sqlite3.DatabaseError, match="locked"):
            conn.execute(change)
    conn.close()


def test_a_note_written_before_addresses_existed_is_still_written(app):
    note_id, _ = note_for(app, {})
    app.writer.find_address(note_id, REP)
    app.store.enter_address(note_id, REP, {}, skip=True)
    app.writer.write_note(note_id, REP)
    app.store._conn.execute("DROP TABLE address_answers")
    app.store._conn.executescript(candidates._SCHEMA)
    app.crm.calls.clear()
    assert app.writer.write_note(note_id, REP).records[0].result == "existing customer"
    assert app.crm.calls == []


# --- When something fails ------------------------------------------------------------------------------


def test_if_the_address_cannot_be_saved_nothing_is(app, monkeypatch):
    note_id, account = note_for(app, {})
    app.writer.find_address(note_id, REP)
    app.store.enter_address(note_id, REP, FULL)
    before = saved(app, account)

    def fail(*args):
        raise CrmError("no")
    monkeypatch.setattr(app.crm, "fill_account", fail)
    with pytest.raises(CrmError):
        app.writer.write_note(note_id, REP)
    assert saved(app, account) == before and app.crm.records("Contacts") == app.crm.records("Deals") == []
    assert app.crm_log()[-1] == (REP, "failed", {"note_id": note_id, "kind": "account"})

    monkeypatch.undo()
    assert app.writer.write_note(note_id, REP).locked
    assert saved(app, account)["billing_street"] == "1 Main St"


def test_with_no_owner_the_address_is_not_saved_either(app, monkeypatch):
    note_id, account = note_for(app, {})
    app.writer.find_address(note_id, REP)
    app.store.enter_address(note_id, REP, FULL)
    before = saved(app, account)

    def nobody(app_user):
        raise CrmSetupError("no Zoho user is set")
    monkeypatch.setattr(app.crm, "find_owner", nobody)
    with pytest.raises(CrmSetupError):
        app.writer.write_note(note_id, REP)
    assert saved(app, account) == before


def test_after_a_half_finished_write_the_address_can_still_be_completed(app, monkeypatch):
    note_id, _ = note_for(app)
    app.store.enter_address(note_id, REP, SHIPPING, skip=True)

    def fail(*args):
        raise CrmError("no")
    monkeypatch.setattr(app.crm, "save_deal", fail)
    with pytest.raises(CrmError):
        app.writer.write_note(note_id, REP)
    monkeypatch.undo()
    assert app.store.address(note_id).answer == SHIPPING  # he is not asked again

    app.store.enter_address(note_id, REP, FULL | {"shipping_city": "Miami"})
    result = app.writer.write_note(note_id, REP)

    # One customer, completed. What was already sent is not replaced, and he is told.
    assert saved(app) == {"name": "Bayside Packaging", "owner_id": "mock-user-sales_rep"} | FULL
    assert result.records[0].result == (
        "already written, filled in the billing address, kept the CRM's own shipping city")
