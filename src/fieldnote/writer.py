"""Writer: turns a reviewed note into CRM records.

This is the one module that calls the CRM adapter. find_accounts() looks for the
note's customer and find_contacts() for its contact; the note's author then picks
one, or says it is new (the candidate store keeps the pick). find_address() reads
which addresses that customer already has. For one note write_note() writes, in this order:

    account   a new customer is created; an existing one is linked, and only gets
              the parts of its addresses it does not have yet
    contact   a new one is created, linked to the account; an existing one only
              gets an email or a phone it does not have yet
    deal      only if at least one product was confirmed
    task      only if a follow-up was confirmed

Rules enforced here:

- A note is written only when it is ready: nothing is still waiting for
  review, the account name and the contact name are confirmed, and the customer
  and the contact are picked.
- A deal also needs the customer's addresses to be settled: the CRM has them,
  the note's author typed what is missing, or he said he does not have it yet.
- Every CRM call is preceded by its own policy check. Writing is yellow in the
  policy table: the person who taps "write" must be the owner of the record,
  which is the note's author. Anyone else is refused, and the refusal is logged.
- Nothing is written twice. The CRM id of each record is remembered in the
  crm_links table. A repeat finds the link and either does nothing (same
  content) or updates that same record (changed content).
- What is created belongs to the note's author. Their CRM user is looked up
  before the first save, so if there is none, nothing is saved.
- After everything is written, the note is locked.

What is not sent: prices, promises, and the deal's products. They stay in the app.

CrmError, CrmSetupError and DuplicateContact come from the CRM adapter, and callers
that may not import the adapter themselves (the web API) take them from here.

Known limit: the link is saved right after the CRM answers. If the app stopped
between those two steps, a retry could create a duplicate.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, timezone
from functools import cache
from typing import Any

from fieldnote.audit import AuditLog
from fieldnote.candidates import (
    AddressState,
    Candidate,
    CandidateStore,
    ContactChoice,
    FoundAccount,
    FoundContact,
    Note,
    spoken,
)
from fieldnote.crm import (
    Account,
    Contact,
    CrmClient,
    CrmError,
    CrmSetupError,
    Deal,
    DuplicateContact,
    Task,
)
from fieldnote.policy import ActionRefused, ActionRequest, PolicyEngine

ACTION = "crm.upsert"
SEARCH = "crm.search"

WRITTEN = "written"                # sent to the CRM for the first time
UPDATED = "updated"                # sent again because its content changed
ALREADY_WRITTEN = "already written"  # nothing sent: the CRM already has it
EXISTING = "existing customer"     # linked to an account that was there before
EXISTING_CONTACT = "existing contact"  # the same for a contact

_SCHEMA = """
CREATE TABLE IF NOT EXISTS crm_links (
    note_id      INTEGER NOT NULL REFERENCES notes(id),
    kind         TEXT NOT NULL,    -- account, contact, deal or task
    crm_id       TEXT NOT NULL,    -- the record's id in the CRM
    payload_hash TEXT NOT NULL,    -- fingerprint of what was sent
    written_at   TEXT NOT NULL,
    PRIMARY KEY (note_id, kind)
);
"""

_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


class NotReady(ValueError):
    """The note cannot be written yet. problems says why, one line each."""

    def __init__(self, problems: tuple[str, ...]) -> None:
        super().__init__("the note is not ready to write: " + "; ".join(problems))
        self.problems = problems


@dataclass(frozen=True)
class WrittenRecord:
    kind: str    # "account", "contact", "deal" or "task"
    crm_id: str
    result: str  # one of the words above, which may be followed by what was filled in


@dataclass(frozen=True)
class WriteResult:
    records: tuple[WrittenRecord, ...]
    locked: bool


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _fingerprint(record: object) -> str:
    """A short, fixed-length summary of a record's content. Two records have
    the same fingerprint only if their content is the same."""
    fields = asdict(record)
    # Sent only when a record is created, so never a reason to update it.
    for name in ("lead_source", "owner_id", "address"):
        fields.pop(name, None)
    if isinstance(fields.get("due_date"), date):
        fields["due_date"] = fields["due_date"].isoformat()
    text = json.dumps([type(record).__name__, fields], sort_keys=True)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _as_date(text: str) -> date | None:
    """The date, if text is exactly a date like 2026-11-20. Otherwise None."""
    if not _ISO_DATE.fullmatch(text):
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:  # looks like a date but is not one, such as 2026-13-45
        return None


@dataclass(frozen=True)
class _Reviewed:
    """What the reviewer confirmed, picked out of a note's candidates."""

    account_name: str
    contact_name: str
    email: str | None
    phone: str | None
    has_products: bool
    task_subject: str | None
    task_due: str | None


def _read_review(candidates: tuple[Candidate, ...], customer_known: bool,
                 contact_known: bool, address_known: bool) -> _Reviewed:
    """Check that the note is ready and collect its confirmed values."""
    confirmed = {c.name: c.value for c in candidates if c.type == "field" and c.state == "confirmed"}
    pending = sum(1 for c in candidates if c.state == "pending")
    has_products = any(c.type == "item" and c.state == "confirmed" for c in candidates)

    problems = []
    if pending:
        problems.append(f"{pending} suggestion{'s are' if pending != 1 else ' is'} still to review")
    if "account.name" not in confirmed:
        problems.append("the account name is not confirmed")
    elif not customer_known:
        problems.append("the customer is not picked: find it in the CRM, or say it is new")
    if "contact.name" not in confirmed:
        problems.append("the contact name is not confirmed")
    elif customer_known and not contact_known:  # the customer is picked first
        problems.append("the contact is not picked: find the person in the CRM, or say it is new")
    if "account.name" in confirmed and customer_known and has_products and not address_known:
        problems.append("the addresses are not settled: fill in what is missing, "
                        "or say you do not have it all yet")
    if problems:
        raise NotReady(tuple(problems))

    return _Reviewed(
        account_name=confirmed["account.name"],
        contact_name=confirmed["contact.name"],
        email=confirmed.get("contact.email"),
        phone=confirmed.get("contact.phone"),
        has_products=has_products,
        task_subject=confirmed.get("task.subject"),
        task_due=confirmed.get("task.due"),
    )


def _task(review: _Reviewed, deal_id: str | None, contact_id: str) -> Task:
    """The follow-up task. The due field becomes a real due date only when the
    reviewer typed it as a date. Otherwise its words are added to the subject,
    unless they are already there."""
    subject = review.task_subject
    due_date = None
    if review.task_due is not None:
        words = review.task_due.strip()
        due_date = _as_date(words)
        if due_date is None and words.lower() not in subject.lower():
            subject = f"{subject} (due: {words})"
    return Task(subject, due_date=due_date, deal_id=deal_id, contact_id=contact_id)


class Writer:
    def __init__(
        self,
        db_path: str | os.PathLike[str],
        *,
        store: CandidateStore,
        crm: CrmClient,
        policy: PolicyEngine,
        audit: AuditLog,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._store = store
        self._crm = crm
        self._policy = policy
        self._audit = audit
        self._clock = clock
        self._conn = sqlite3.connect(db_path, isolation_level=None)
        self._conn.executescript(_SCHEMA)

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> Writer:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def find_accounts(self, note_id: int, actor: str, text: str) -> tuple[FoundAccount, ...]:
        """Look in the CRM for the note's customer. Reads only. text is what to
        look for: the account name, or other words if the name was misheard."""
        note = self._store.note_to_search(note_id, actor)
        matches = self._search(note, actor, {"text": text}, lambda: self._crm.find_accounts(text))
        found = tuple(FoundAccount(m.id, m.name, m.city) for m in matches)
        self._store.save_account_search(note_id, found)
        self._search_done(note, actor, found)
        return found

    def find_contacts(self, note_id: int, actor: str, text: str) -> tuple[FoundContact, ...]:
        """Look in the CRM for the note's contact, by the words in text and by
        the note's confirmed email. Reads only."""
        note, email, account_id = self._store.contact_to_search(note_id, actor)
        matches = self._search(note, actor, {"text": text, "looking_for": "contact"},
                               lambda: self._crm.find_contacts(text, email, account_id))
        found = tuple(FoundContact(m.id, m.name, m.company, m.email, m.phone) for m in matches)
        self._store.save_contact_search(note_id, found)
        self._search_done(note, actor, found)
        return found

    def find_address(self, note_id: int, actor: str) -> AddressState:
        """Read which addresses the note's customer already has. Reads only."""
        note, account_id = self._store.address_to_look_up(note_id, actor)
        in_crm = self._search(note, actor, {"looking_for": "address"},
                              lambda: self._crm.read_address(account_id))
        state = self._store.save_address_look(
            note_id, {name: value for name, value in in_crm.items() if value is not None})
        self._audit.append(actor, SEARCH, "succeeded", {"note_id": note.id, "found": [account_id]})
        return state

    def _search(self, note: Note, actor: str, details: dict, look: Callable[[], Any]) -> Any:
        """Policy check, then the search itself."""
        decision = self._policy.check(
            ActionRequest(SEARCH, requester=actor, record_owner=note.author,
                          details={"note_id": note.id, **details})
        )
        if not decision.allowed:
            raise ActionRefused(decision)
        try:
            return look()
        except (CrmError, ValueError):  # ValueError: nothing in the text to search for
            self._audit.append(actor, SEARCH, "failed", {"note_id": note.id})
            raise

    def _search_done(self, note: Note, actor: str, found: tuple) -> None:
        self._audit.append(actor, SEARCH, "succeeded",
                           {"note_id": note.id, "found": [f.crm_id for f in found]})

    def write_note(self, note_id: int, actor: str) -> WriteResult:
        """Write the note's confirmed records to the CRM and lock the note.

        Raises NotReady if the review is not finished, ActionRefused if the
        policy says no, and CrmError if the CRM fails. After a CrmError, what
        was already written is remembered, so calling again is safe.
        """
        note = self._store.get_note(note_id)
        choice = self._store.account_choice(note_id)
        created_before = self._link(note_id, "account") is not None
        contact_choice = self._store.contact_choice(note_id)
        address = self._store.address(note_id)
        review = _read_review(
            self._store.candidates(note_id), choice is not None or created_before,
            contact_choice is not None or self._link(note_id, "contact") is not None,
            note.locked or (address is not None and address.decided))
        # Only a deal needs an address, and only a note not written yet can add one.
        typed = address.answer if review.has_products and address is not None and not note.locked else None

        @cache  # asked once for the whole note, right before the first save
        def owner() -> str:
            return self._crm.find_owner(note.author)

        written = []
        if created_before or choice.crm_id is None:
            account = self._write_one(note, actor, "account",
                                      Account(review.account_name, address=typed), owner)
            if not note.locked:
                self._store.account_was_created(note_id, account.crm_id, actor)
        else:
            account = WrittenRecord("account", choice.crm_id, EXISTING)
        if typed and account.result != WRITTEN:  # a new one was just created with it
            account = self._fill_address(note, actor, account, typed, owner)
        written.append(account)
        contact, lead_source = self._write_contact(note, actor, review, contact_choice, account.crm_id,
                                                   owner)
        written.append(contact)

        deal_id = None
        if review.has_products:
            # Named after the account and the day the note was written.
            name = f"{review.account_name} - {note.created_at[:10]}"
            deal = self._write_one(
                note, actor, "deal",
                Deal(name, account_id=account.crm_id, contact_id=contact.crm_id, lead_source=lead_source),
                owner,
            )
            written.append(deal)
            deal_id = deal.crm_id

        if review.task_subject is not None:
            written.append(
                self._write_one(note, actor, "task", _task(review, deal_id, contact.crm_id), owner)
            )

        self._store.lock_note(note_id, actor)
        self._audit.append(
            actor, ACTION, "succeeded",
            {"note_id": note_id, "written": [w.kind for w in written if w.result not in (EXISTING, EXISTING_CONTACT)],
             "note_locked": True},
        )
        return WriteResult(tuple(written), locked=True)

    def _link(self, note_id: int, kind: str) -> tuple[str, str] | None:
        """The id and fingerprint of a record this app wrote for the note."""
        return self._conn.execute(
            "SELECT crm_id, payload_hash FROM crm_links WHERE note_id = ? AND kind = ?", (note_id, kind)
        ).fetchone()

    def _fill_address(self, note: Note, actor: str, account: WrittenRecord, typed: dict[str, str],
                      owner: Callable[[], str]) -> WrittenRecord:
        """Add the typed parts the CRM still lacks, and say what was done."""
        self._require_allowed(note, actor, "account")
        try:
            owner()  # the deal will need it: find out before saving anything
            done = self._crm.fill_account(account.crm_id, typed)
        except CrmError:
            self._audit.append(actor, ACTION, "failed", {"note_id": note.id, "kind": "account"})
            raise
        result = account.result
        if done.filled:
            kinds = dict.fromkeys(name.split("_")[0] for name in done.filled)
            result += f", filled in the {' and '.join(kinds)} address"
        if done.kept:
            kept = " and ".join(spoken(name) for name in done.kept)
            result += f", kept the CRM's own {kept}"
        return self._done(note, actor, "account", account.crm_id, result)

    def _write_contact(self, note: Note, actor: str, review: _Reviewed, choice: ContactChoice | None,
                       account_id: str, owner: Callable[[], str]) -> tuple[WrittenRecord, str | None]:
        """The contact's record, and the lead source its new deal should copy."""
        if self._link(note.id, "contact") is not None or choice.crm_id is None:
            contact = Contact(review.contact_name, email=review.email, phone=review.phone, account_id=account_id)
            record = self._write_one(note, actor, "contact", contact, owner)
            if not note.locked:
                self._store.contact_was_created(note.id, review.contact_name, record.crm_id, actor)
            return record, None

        self._require_allowed(note, actor, "contact")
        if note.locked:  # already done; nothing to read or fill in again
            return WrittenRecord("contact", choice.crm_id, EXISTING_CONTACT), None
        try:
            owner()  # the deal and the task will need it: find out before saving anything
            done = self._crm.fill_contact(choice.crm_id, review.email, review.phone)
        except CrmError:
            self._audit.append(actor, ACTION, "failed", {"note_id": note.id, "kind": "contact"})
            raise
        result = EXISTING_CONTACT
        if done.filled:
            result += ", filled in " + " and ".join(done.filled)
        return self._done(note, actor, "contact", choice.crm_id, result), done.lead_source

    def _require_allowed(self, note: Note, actor: str, kind: str) -> None:
        """The policy check before one record is written."""
        # The tap on "write" is the confirmation, so approved_by is the actor.
        # The policy allows it only if the actor is the record owner.
        decision = self._policy.check(
            ActionRequest(ACTION, requester=actor, record_owner=note.author, approved_by=actor,
                          details={"note_id": note.id, "kind": kind})
        )
        if not decision.allowed:
            raise ActionRefused(decision)

    def _write_one(self, note: Note, actor: str, kind: str, record: object,
                   owner: Callable[[], str]) -> WrittenRecord:
        """Policy check, then at most one CRM call, then remember the link."""
        self._require_allowed(note, actor, kind)

        fingerprint = _fingerprint(record)
        link = self._link(note.id, kind)

        # A task cannot be updated in the CRM, so one that exists is never sent again.
        if link is not None and (link[1] == fingerprint or kind == "task"):
            return self._done(note, actor, kind, link[0], ALREADY_WRITTEN)

        existing_id = None if link is None else link[0]
        try:
            record = replace(record, owner_id=owner())
            if kind == "account":
                crm_id = self._crm.save_account(record, existing_id)
            elif kind == "contact":
                crm_id = self._crm.save_contact(record, existing_id)
            elif kind == "deal":
                crm_id = self._crm.save_deal(record, existing_id)
            else:
                crm_id = self._crm.create_task(record)
        except CrmError:
            # A fixed entry: the CRM's own message could contain a token or a URL.
            self._audit.append(actor, ACTION, "failed", {"note_id": note.id, "kind": kind})
            raise

        self._conn.execute(
            "INSERT OR REPLACE INTO crm_links (note_id, kind, crm_id, payload_hash, written_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (note.id, kind, crm_id, fingerprint, self._now()),
        )
        return self._done(note, actor, kind, crm_id, WRITTEN if link is None else UPDATED)

    def _done(self, note: Note, actor: str, kind: str, crm_id: str, result: str) -> WrittenRecord:
        self._audit.append(
            actor, ACTION, "succeeded",
            {"note_id": note.id, "kind": kind, "crm_id": crm_id, "result": result},
        )
        return WrittenRecord(kind, crm_id, result)

    def _now(self) -> str:
        now = self._clock()
        if now.tzinfo is None:
            raise ValueError("clock must return a timezone-aware datetime")
        return now.astimezone(timezone.utc).isoformat()
