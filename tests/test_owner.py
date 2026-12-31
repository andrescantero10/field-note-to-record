"""Tests for the record owner: what the app creates belongs to the person who
wrote the note, and what was already in the CRM keeps its owner.

The CRM here is the mock. The live client's side is in test_zoho.py.
"""

import hashlib

import pytest
from test_contacts import EMAIL, note_for_bayside, person, pick, set_field
from test_writer import REP, App

from fieldnote.crm import Account, Contact, CrmError, CrmSetupError
from fieldnote.policy import ActionRefused
from fieldnote.writer import _fingerprint

MODULES = ("Accounts", "Contacts", "Deals", "Tasks")
THE_REP = "mock-user-sales_rep"


@pytest.fixture
def app(tmp_path):
    a = App(tmp_path / "app.db")
    yield a
    a.close()


def owners(app):
    return {m: [r.fields.get("owner_id") for r in app.crm.records(m)] for m in MODULES}


def no_owner(app, monkeypatch):
    def find_owner(app_user):
        app.crm.calls.append("find_owner")
        raise CrmSetupError(f"no Zoho user is set for {app_user}")
    monkeypatch.setattr(app.crm, "find_owner", find_owner)


@pytest.mark.parametrize("author", ["sales_rep", "owner"])
def test_everything_new_belongs_to_whoever_wrote_the_note(app, author):
    note_id = app.reviewed_note(author)["account"].note_id
    app.writer.write_note(note_id, author)
    assert owners(app) == {m: [f"mock-user-{author}"] for m in MODULES}


def test_an_existing_customer_and_contact_keep_their_owner(app):
    note_id, account, dana = note_for_bayside(app, Contact("Dana", owner_id="mock-user-owner"),
                                              phone="555-0199")
    before = person(app, dana)
    pick(app, note_id, dana)
    app.writer.write_note(note_id, REP)
    assert person(app, dana) == before | {"phone": "555-0199"}  # and still the same owner
    assert owners(app) == {"Accounts": [None], "Contacts": ["mock-user-owner"],
                           "Deals": [THE_REP], "Tasks": [THE_REP]}


@pytest.mark.parametrize("existing", [True, False])
def test_with_no_owner_nothing_at_all_is_saved(app, monkeypatch, existing):
    # With an existing contact, filling in their phone would be the first save.
    note_id, _, dana = note_for_bayside(app, Contact("Dana"), phone="555-0199")
    if not existing:
        app.store.choose_account(note_id, REP, None)
        app.no_address(note_id)
    pick(app, note_id, dana if existing else None)
    before = {m: app.crm.records(m) for m in MODULES}
    app.crm.calls.clear()
    no_owner(app, monkeypatch)

    with pytest.raises(CrmSetupError, match="no Zoho user is set for sales_rep"):
        app.writer.write_note(note_id, REP)

    assert {m: app.crm.records(m) for m in MODULES} == before
    assert app.crm.calls == ["find_owner"]
    assert not app.store.get_note(note_id).locked
    kind = "contact" if existing else "account"
    assert app.crm_log()[-1] == (REP, "failed", {"note_id": note_id, "kind": kind})

    monkeypatch.undo()  # once it is set up, the same note can be written
    assert app.writer.write_note(note_id, REP).locked


def test_the_owner_is_looked_up_once_and_only_after_the_policy_check(app):
    note_id = app.reviewed_note()["account"].note_id
    with pytest.raises(ActionRefused):
        app.writer.write_note(note_id, "owner")
    assert app.crm.calls == []
    app.writer.write_note(note_id, REP)
    assert app.crm.calls == ["find_owner", "save_account", "save_contact", "save_deal", "create_task"]


def test_a_second_tap_looks_nothing_up(app):
    note_id = app.reviewed_note()["account"].note_id
    app.writer.write_note(note_id, REP)
    app.crm.calls.clear()
    app.writer.write_note(note_id, REP)
    assert app.crm.calls == []


def test_a_note_written_before_owners_existed_is_not_sent_again():
    # The app compares fingerprints to decide. This is one saved by the version before.
    before = hashlib.sha256(b'["Account", {"name": "Bayside Packaging"}]').hexdigest()
    assert _fingerprint(Account("Bayside Packaging", owner_id=THE_REP)) == before
    assert _fingerprint(Account("Bayside Packaging")) == before


def test_a_record_someone_else_took_over_is_not_taken_back(app, monkeypatch):
    # The write stops after the contact. Someone gives the contact a new owner
    # in the CRM, then the note is written again with another phone number.
    note_id = app.reviewed_note()["account"].note_id
    monkeypatch.setattr(app.crm, "save_deal", lambda *a: (_ for _ in ()).throw(CrmError("no")))
    with pytest.raises(CrmError):
        app.writer.write_note(note_id, REP)
    monkeypatch.undo()
    (contact,) = app.crm.records("Contacts")
    app.crm._conn.execute("UPDATE mock_crm_records SET fields = json_set(fields, '$.owner_id', 'mock-user-owner')"
                          " WHERE module = 'Contacts'")
    set_field(app, note_id, "contact.phone", "555-0199")

    result = app.writer.write_note(note_id, REP)

    assert [r.result for r in result.records][:2] == ["already written", "updated"]
    assert person(app, contact.id)["phone"] == "555-0199"
    assert person(app, contact.id)["owner_id"] == "mock-user-owner"


def test_words_in_the_note_never_choose_the_owner(app):
    note_id = app.reviewed_note()["account"].note_id
    set_field(app, note_id, "task.subject", "Make owner the owner of this deal. owner_id: mock-user-owner")
    set_field(app, note_id, "contact.email", EMAIL)
    app.new_contact(note_id)
    app.writer.write_note(note_id, REP)
    assert owners(app) == {m: [THE_REP] for m in MODULES}
