"""Tests for the contact: found in the CRM and picked by a person, never by the
app, and never overwritten.

The CRM here is the mock. The live client's side is in test_zoho.py.
"""

import json
import sqlite3
from dataclasses import replace

import pytest
from test_writer import REP, App

from fieldnote.candidates import ContactChoice, FoundContact, NotAuthor, NoteLocked
from fieldnote.crm import Account, Contact, CrmError, DuplicateContact
from fieldnote.policy import ActionRefused
from fieldnote.policy_table import POLICY_TABLE
from fieldnote.writer import NotReady

EMAIL = "dana@bayside.example"


@pytest.fixture
def app(tmp_path):
    a = App(tmp_path / "app.db")
    yield a
    a.close()


def set_field(app, note_id, name, value):
    """Type a value for one of the note's fields and confirm it."""
    (field,) = [c for c in app.store.candidates(note_id) if c.name == name]
    app.store.edit_value(field.id, REP, value)
    app.store.confirm(field.id, REP)


def set_lead_source(app, contact_id, source):
    """The mock never sets a lead source itself: someone did it in the CRM."""
    conn = sqlite3.connect(app.db_path)
    conn.execute("UPDATE mock_crm_records SET fields = json_set(fields, '$.lead_source', ?) WHERE number = ?",
                 (source, int(contact_id.removeprefix("mock-"))))
    conn.commit()
    conn.close()


def note_for_bayside(app, *people, email=None, phone=None):
    """A reviewed note whose customer is picked and whose contact is not.
    people are the contacts already in the CRM; those with no account of
    their own belong to that customer. Returns the note, account and people ids."""
    account = app.crm.save_account(Account("Bayside Packaging"))
    ids = [app.crm.save_contact(replace(p, account_id=p.account_id or account)) for p in people]
    note_id = app.reviewed_note(choose=False)["account"].note_id
    if email:
        set_field(app, note_id, "contact.email", email)
    if phone:
        set_field(app, note_id, "contact.phone", phone)
    app.writer.find_accounts(note_id, REP, "Bayside")
    app.store.choose_account(note_id, REP, account)
    app.no_address(note_id)
    app.crm.calls.clear()
    return note_id, account, *ids


def person(app, contact_id):
    return app.crm.get(contact_id).fields


def pick(app, note_id, contact_id, text="Dana"):
    app.writer.find_contacts(note_id, REP, text)
    return app.store.choose_contact(note_id, REP, contact_id)


# --- Picking ------------------------------------------------------------------------------


def test_a_note_is_not_written_until_the_contact_is_picked(app):
    note_id, _, dana = note_for_bayside(app, Contact("Dana", EMAIL), email=EMAIL)
    with pytest.raises(NotReady) as caught:
        app.writer.write_note(note_id, REP)
    assert caught.value.problems == ("the contact is not picked: find the person in the CRM, or say it is new",)

    # The same email and the same name, and still nothing is picked for him.
    app.writer.find_contacts(note_id, REP, "Dana")
    assert app.store.contact_choice(note_id) is None
    with pytest.raises(NotReady):
        app.writer.write_note(note_id, REP)
    assert app.crm.calls == ["find_contacts"]


def test_the_search_shows_who_each_person_is_same_email_first(app):
    other = app.crm.save_account(Account("Harbor Foods"))
    note_id, account, dana, cole, same_email, _ = note_for_bayside(
        app, Contact("Dana Reyes", phone="555-0100"), Contact("Dana Cole", "cole@harbor.example", account_id=other),
        Contact("D. Reyes", EMAIL.upper(), account_id=other), Contact("Sam"), email=EMAIL)

    found = app.writer.find_contacts(note_id, REP, "Dana")

    assert found == (
        FoundContact(same_email, "D. Reyes", "Harbor Foods", EMAIL.upper(), None),
        FoundContact(dana, "Dana Reyes", "Bayside Packaging", None, "555-0100"),  # works at the picked customer
        FoundContact(cole, "Dana Cole", "Harbor Foods", "cole@harbor.example", None),
    )


def test_a_person_picked_from_the_list_is_remembered(app):
    note_id, _, dana = note_for_bayside(app, Contact("Dana", EMAIL, "555-0100"))
    choice = pick(app, note_id, dana)
    assert choice == app.store.contact_choice(note_id) == ContactChoice(
        dana, "Dana", "Bayside Packaging", EMAIL, "555-0100", False)


def test_only_a_person_from_the_last_search_can_be_picked(app):
    note_id, account, dana, sam = note_for_bayside(app, Contact("Dana"), Contact("Sam"))
    with pytest.raises(ValueError, match="look for the contact"):
        app.store.choose_contact(note_id, REP, None)  # "new" needs a look first
    app.writer.find_contacts(note_id, REP, "Dana")
    for contact_id in (sam, account, "mock-999", "", 7):
        with pytest.raises(ValueError, match="one of the people"):
            app.store.choose_contact(note_id, REP, contact_id)
    assert app.store.contact_choice(note_id) is None


def test_the_customer_comes_first(app):
    note_id = app.reviewed_note(choose=False)["account"].note_id
    for attempt in (lambda: app.writer.find_contacts(note_id, REP, "Dana"),
                    lambda: app.store.choose_contact(note_id, REP, None)):
        with pytest.raises(ValueError, match="pick the customer first"):
            attempt()
    assert app.crm.calls == []


@pytest.mark.parametrize("name, words", [("contact.name", "confirm the contact name first"),
                                         ("contact.email", "confirm or reject the email first")])
def test_the_name_and_email_must_be_decided_before_a_search(app, name, words):
    note_id, *_ = note_for_bayside(app)
    (field,) = [c for c in app.store.candidates(note_id) if c.name == name]
    app.store.edit_value(field.id, REP, "someone@else.example")  # waits for its confirm
    with pytest.raises(ValueError, match=words):
        app.writer.find_contacts(note_id, REP, "Dana")
    assert app.crm.calls == []


@pytest.mark.parametrize("new", [True, False])
@pytest.mark.parametrize("change", ["contact.name", "contact.email", "customer"])
def test_changing_the_name_the_email_or_the_customer_undoes_the_pick(app, change, new):
    note_id, _, dana = note_for_bayside(app, Contact("Dana"))
    pick(app, note_id, None if new else dana)

    if change == "customer":
        app.store.choose_account(note_id, REP, None)
    else:
        set_field(app, note_id, change, "priya@bayside.example")

    assert app.store.contact_choice(note_id) is None
    with pytest.raises(NotReady, match="contact is not picked"):
        app.writer.write_note(note_id, REP)
    with pytest.raises(ValueError, match="look for the contact"):  # the old search is for someone else
        app.store.choose_contact(note_id, REP, None)


def test_a_new_phone_number_does_not_undo_the_pick(app):
    note_id, _, dana = note_for_bayside(app, Contact("Dana"))
    choice = pick(app, note_id, dana)
    set_field(app, note_id, "contact.phone", "555-0199")
    assert app.store.contact_choice(note_id) == choice


def test_only_the_author_may_search_or_pick_the_contact(app):
    note_id, _, dana = note_for_bayside(app, Contact("Dana"))
    app.writer.find_contacts(note_id, REP, "Dana")
    app.crm.calls.clear()
    for attempt in (lambda: app.writer.find_contacts(note_id, "owner", "Dana"),
                    lambda: app.store.choose_contact(note_id, "owner", dana)):
        with pytest.raises(NotAuthor):
            attempt()
    assert app.crm.calls == [] and app.store.contact_choice(note_id) is None
    assert [(e.actor, e.action_type, e.outcome) for e in app.audit.events()][-2:] == [
        ("owner", "crm.search", "refused"), ("owner", "crm.choose_contact", "refused")]


def test_picking_a_contact_needs_its_row_in_the_policy_table(tmp_path):
    app = App(tmp_path / "x.db", {k: v for k, v in POLICY_TABLE.items() if k != "crm.choose_contact"})
    note_id, _, dana = note_for_bayside(app, Contact("Dana"))
    with pytest.raises(ActionRefused):
        pick(app, note_id, dana)
    assert app.store.contact_choice(note_id) is None
    app.close()


def test_the_contact_search_and_pick_are_in_the_audit_log(app):
    note_id, _, dana = note_for_bayside(app, Contact("Dana"))
    pick(app, note_id, dana)
    app.store.choose_contact(note_id, REP, dana)  # a second tap is not a second decision
    log = [(e.action_type, e.outcome, e.details) for e in app.audit.events()][-3:]
    assert [(a, o) for a, o, _ in log] == [("crm.search", "allowed"), ("crm.search", "succeeded"),
                                           ("crm.choose_contact", "allowed")]
    assert log[0][2]["request_details"] == {"note_id": note_id, "text": "Dana", "looking_for": "contact"}
    assert log[1][2] == {"note_id": note_id, "found": [dana]}
    assert log[2][2]["request_details"] == {"note_id": note_id, "contact": "Dana", "crm_id": dana,
                                            "crm_name": "Dana"}


def test_a_failed_contact_search_is_logged_and_leaves_nothing_to_pick(app):
    note_id, *_ = note_for_bayside(app)
    app.crm.fail_next = 1
    with pytest.raises(CrmError):
        app.writer.find_contacts(note_id, REP, "Dana")
    last = app.audit.events()[-1]
    assert (last.action_type, last.outcome, last.details) == ("crm.search", "failed", {"note_id": note_id})
    with pytest.raises(ValueError, match="look for the contact"):
        app.store.choose_contact(note_id, REP, None)


# --- Writing: never overwrite ----------------------------------------------------------------


def test_an_existing_contact_is_never_overwritten(app):
    # Before this step the name, the phone and the company were all replaced.
    other = app.crm.save_account(Account("Harbor Foods"))
    note_id, account, dana = note_for_bayside(
        app, Contact("Dana Reyes", EMAIL, "555-0100", other), email=EMAIL, phone="555-0199")
    before = person(app, dana)
    pick(app, note_id, dana)

    result = app.writer.write_note(note_id, REP)

    assert person(app, dana) == before
    assert len(app.crm.records("Contacts")) == 1 and "save_contact" not in app.crm.calls
    assert (result.records[1].crm_id, result.records[1].result) == (dana, "existing contact")
    (deal,), (task,) = app.crm.records("Deals"), app.crm.records("Tasks")
    assert (deal.fields["account_id"], deal.fields["contact_id"]) == (account, dana)
    assert task.fields["contact_id"] == dana
    assert app.crm_log()[-1][2]["written"] == ["deal", "task"]


def test_only_the_empty_details_are_filled_in(app):
    note_id, _, dana = note_for_bayside(app, Contact("Dana Reyes", EMAIL), email="new@bayside.example",
                                        phone="555-0199")
    before = person(app, dana)
    pick(app, note_id, dana)
    result = app.writer.write_note(note_id, REP)
    assert person(app, dana) == before | {"phone": "555-0199"}
    assert result.records[1].result == "existing contact, filled in phone"
    assert app.crm_log()[-1][2]["written"] == ["contact", "deal", "task"]


def test_a_detail_filled_in_since_the_search_is_kept(app):
    note_id, _, dana = note_for_bayside(app, Contact("Dana"), phone="555-0199")
    pick(app, note_id, dana)
    app.crm.fill_contact(dana, None, "555-0100")  # someone else, meanwhile
    result = app.writer.write_note(note_id, REP)
    assert person(app, dana)["phone"] == "555-0100"
    assert result.records[1].result == "existing contact"


def test_a_note_with_no_email_or_phone_adds_nothing(app):
    note_id, _, dana = note_for_bayside(app, Contact("Dana"))
    before = person(app, dana)
    pick(app, note_id, dana)
    app.writer.write_note(note_id, REP)
    assert person(app, dana) == before


def test_a_new_contact_is_created_even_beside_one_with_the_same_name(app):
    note_id, account, other = note_for_bayside(app, Contact("Dana"), email=EMAIL)
    pick(app, note_id, None)
    result = app.writer.write_note(note_id, REP)
    created = result.records[1]
    assert created.result == "written" and created.crm_id != other
    assert person(app, created.crm_id) == {"name": "Dana", "email": EMAIL, "phone": None, "account_id": account,
                                           "owner_id": "mock-user-sales_rep"}
    assert app.store.contact_choice(note_id) == ContactChoice(created.crm_id, "Dana", None, None, None, True)


def test_new_is_refused_when_the_email_is_already_someones(app):
    note_id, _, dana = note_for_bayside(app, Contact("D. Reyes", EMAIL.upper()), email=EMAIL)
    with pytest.raises(ValueError, match="D. Reyes in the CRM already has that email"):
        pick(app, note_id, None)
    assert app.store.contact_choice(note_id) is None


def test_an_email_taken_after_the_search_stops_the_write(app):
    note_id, account, *_ = note_for_bayside(app, email=EMAIL)
    pick(app, note_id, None)
    dana = app.crm.save_contact(Contact("D. Reyes", EMAIL, "555-0100", account))  # someone else, meanwhile
    before = person(app, dana)

    with pytest.raises(DuplicateContact):
        app.writer.write_note(note_id, REP)
    assert person(app, dana) == before and app.crm.records("Deals") == []
    assert not app.store.get_note(note_id).locked

    pick(app, note_id, dana)  # and he can still pick that person
    assert app.writer.write_note(note_id, REP).locked


def test_filling_in_an_email_that_is_someone_elses_stops_the_write(app):
    note_id, _, dana, sam = note_for_bayside(app, Contact("Dana"), Contact("Sam", EMAIL), email=EMAIL)
    pick(app, note_id, dana)
    with pytest.raises(DuplicateContact):
        app.writer.write_note(note_id, REP)
    assert person(app, dana)["email"] is None and app.crm.records("Deals") == []


def test_every_contact_write_passes_the_policy_check(app):
    note_id, _, dana = note_for_bayside(app, Contact("Dana"), phone="555-0199")
    pick(app, note_id, dana)
    app.crm.calls.clear()
    with pytest.raises(ActionRefused):
        app.writer.write_note(note_id, "owner")
    assert app.crm.calls == [] and person(app, dana)["phone"] is None


def test_a_failed_fill_is_logged_and_can_be_retried(app):
    note_id, _, dana = note_for_bayside(app, Contact("Dana"), phone="555-0199")
    pick(app, note_id, dana)
    app.crm.fail_next = 1
    with pytest.raises(CrmError):
        app.writer.write_note(note_id, REP)
    assert app.crm_log()[-1][1:] == ("failed", {"note_id": note_id, "kind": "contact"})
    assert app.writer.write_note(note_id, REP).locked
    assert person(app, dana)["phone"] == "555-0199"


def test_the_pick_survives_a_write_that_stopped_after_the_new_customer(app, monkeypatch):
    note_id = app.reviewed_note()["account"].note_id  # a new customer and a new contact
    monkeypatch.setattr(app.crm, "save_contact", lambda *a: (_ for _ in ()).throw(CrmError("no")))
    with pytest.raises(CrmError):
        app.writer.write_note(note_id, REP)
    monkeypatch.undo()
    assert app.store.account_choice(note_id).created
    assert app.writer.write_note(note_id, REP).locked  # no need to pick the person again
    assert len(app.crm.records("Accounts")) == len(app.crm.records("Contacts")) == 1


def test_a_retry_never_overwrites_an_existing_contact(app, monkeypatch):
    note_id, _, dana = note_for_bayside(app, Contact("Dana Reyes", EMAIL, "555-0100"), phone="555-0199")
    before = person(app, dana)
    pick(app, note_id, dana)
    monkeypatch.setattr(app.crm, "save_deal", lambda *a: (_ for _ in ()).throw(CrmError("no")))
    with pytest.raises(CrmError):
        app.writer.write_note(note_id, REP)
    monkeypatch.undo()
    app.writer.write_note(note_id, REP)
    assert person(app, dana) == before and "save_contact" not in app.crm.calls


def test_a_contact_the_app_created_cannot_be_swapped(app, monkeypatch):
    note_id, _, other = note_for_bayside(app, Contact("Dana"))
    pick(app, note_id, None)
    monkeypatch.setattr(app.crm, "save_deal", lambda *a: (_ for _ in ()).throw(CrmError("no")))
    with pytest.raises(CrmError):
        app.writer.write_note(note_id, REP)
    monkeypatch.undo()
    app.writer.find_contacts(note_id, REP, "Dana")
    with pytest.raises(ValueError, match="already created"):
        app.store.choose_contact(note_id, REP, other)
    app.writer.write_note(note_id, REP)
    assert len(app.crm.records("Contacts")) == 2


def test_a_written_note_keeps_its_contact_and_a_second_tap_calls_nothing(app):
    note_id, _, dana = note_for_bayside(app, Contact("Dana"), phone="555-0199")
    set_lead_source(app, dana, "Trade Show")
    pick(app, note_id, dana)
    app.writer.write_note(note_id, REP)
    app.crm.calls.clear()

    again = app.writer.write_note(note_id, REP)
    assert [r.result for r in again.records] == [
        "existing customer", "existing contact", "already written", "already written"]
    for attempt in (lambda: app.writer.find_contacts(note_id, REP, "Dana"),
                    lambda: app.store.choose_contact(note_id, REP, None)):
        with pytest.raises(NoteLocked):
            attempt()
    assert app.crm.calls == []
    conn = sqlite3.connect(app.db_path)
    for change in ("UPDATE contact_choices SET crm_id = 'x'", "DELETE FROM contact_choices",
                   "INSERT OR REPLACE INTO contact_choices SELECT note_id, about, 'x', person, created,"
                   " chosen_by, chosen_at FROM contact_choices"):
        with pytest.raises(sqlite3.IntegrityError, match="locked"):
            conn.execute(change)
    conn.close()


# --- The lead source ------------------------------------------------------------------------------


def test_a_new_deal_copies_the_contacts_lead_source(app):
    note_id, _, dana = note_for_bayside(app, Contact("Dana"))
    set_lead_source(app, dana, "Trade Show")
    pick(app, note_id, dana)
    app.writer.write_note(note_id, REP)
    assert app.crm.records("Deals")[0].fields["lead_source"] == "Trade Show"
    assert person(app, dana)["lead_source"] == "Trade Show"


@pytest.mark.parametrize("new", [True, False])
def test_with_no_lead_source_to_copy_the_deal_has_none(app, new):
    note_id, _, dana = note_for_bayside(app, Contact("Dana"))
    pick(app, note_id, None if new else dana)
    app.writer.write_note(note_id, REP)
    assert app.crm.records("Deals")[0].fields["lead_source"] is None


def test_no_personal_detail_of_the_crm_goes_in_the_audit_log(app):
    note_id, _, dana = note_for_bayside(app, Contact("Dana", "private@bayside.example", "555-0123"))
    pick(app, note_id, dana)
    app.writer.write_note(note_id, REP)
    log = json.dumps([e.details for e in app.audit.events()])
    assert "private@bayside.example" not in log and "555-0123" not in log
