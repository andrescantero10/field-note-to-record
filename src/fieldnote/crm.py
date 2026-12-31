"""CRM adapter: the only module that will talk to Zoho CRM.

It offers six actions that write, and four that only look:

    save_account    fill_account    save_contact    fill_contact
    save_deal       create_task
    find_accounts   find_contacts   find_owner      read_address

There is deliberately no action for quotes or invoices, none that sends
anything to a customer, and none that deletes a record.

This module does not check the policy. The module that calls it must do that
first, and tests/test_boundaries.py limits which modules may import this one.

Two clients share the same actions:

    MockCrm   a pretend CRM kept in the local database. The default.
    ZohoCrm   the real Zoho CRM REST API (v8), for a Zoho test org.

ZohoCrm refuses to work with any org but the one named in ZOHO_ALLOWED_ORG_ID,
and never with an org Zoho reports as "production". It checks this every time
it connects, before any record is sent. Tokens are sent only to Zoho's own
servers and never appear in an error message or a log.

The names Zoho uses (the pipeline, the first stage, the fields) are not in this
code. They are in zoho_names.json, so a renamed stage is a one-line edit there.
Every time it connects, ZohoCrm also asks Zoho how it is set up now. If a name
in that file is gone, or Zoho requires a field the app may leave blank, it stops
before any record is sent. It only reads the setup and never changes it.

A new record belongs to the CRM user in its owner_id. The caller gets that id
from find_owner, for the person using the app. An update never sends an owner:
someone may have given the record to another person since.

The same goes for an account's addresses: they are sent when the account is
created. After that only fill_account touches them, and it only adds a part that
is empty.

The mock copies the real CRM where it matters for our code:
- A contact's email is unique. Creating a contact whose email someone already
  has is refused, so nobody is overwritten by accident. fill_contact is the only
  way to change a contact the app did not create, and it only fills in an email
  or a phone that is empty.
- Accounts and deals have no unique field. Saving the same one twice without
  an id makes two records. Preventing that is the caller's job: it must look
  for the account first, remember the id it got back, and pass it as
  existing_id the next time.
- A link to another record (a contact's account, a deal's contact) must point
  at a real record of the right kind.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

import httpx2

ACCOUNTS, CONTACTS, DEALS, TASKS = "Accounts", "Contacts", "Deals", "Tasks"
MODULES = (ACCOUNTS, CONTACTS, DEALS, TASKS)

MODE_SETTING = "ZOHO_MODE"
DEFAULT_MODE = "mock"
KNOWN_MODES = ("live", "mock")


class CrmError(Exception):
    """The CRM refused or failed. Nothing was saved by the call that raised it."""


class CrmSetupError(CrmError):
    """Zoho is not set up the way the app expects. Raised before any record is
    sent. Its message is safe to show: only names of fields, layouts, stages
    and pipelines, never a token or an address."""


class DuplicateContact(CrmError):
    """Someone in the CRM already has that email. Nobody was changed."""

    def __init__(self) -> None:
        super().__init__("someone in the CRM already has that email")


# --- The records we send ---------------------------------------------------------------
# Plain data, checked when it is made. None of them has a money field.


def _text(name: str, value: object) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be non-blank text")


def _optional_text(name: str, value: object) -> None:
    if value is not None:
        _text(name, value)


# The parts of an account's two addresses, by our own names. An address is a
# dictionary with some of these as its keys.
ADDRESS_FIELDS = tuple(f"{kind}_{part}" for kind in ("billing", "shipping")
                       for part in ("street", "city", "state", "code", "country"))


def _check_address(address: object) -> None:
    if not isinstance(address, Mapping):
        raise ValueError("an address must be a dictionary")
    for name, value in address.items():
        if name not in ADDRESS_FIELDS:
            raise ValueError(f"{name!r} is not part of an address")
        _text(name, value)


@dataclass(frozen=True)
class Account:
    name: str
    owner_id: str | None = None  # here and below: used only when the record is created
    address: Mapping[str, str] | None = None  # the same

    def __post_init__(self) -> None:
        _text("name", self.name)
        _optional_text("owner_id", self.owner_id)
        if self.address is not None:
            _check_address(self.address)


@dataclass(frozen=True)
class Contact:
    name: str
    email: str | None = None
    phone: str | None = None
    account_id: str | None = None
    owner_id: str | None = None

    def __post_init__(self) -> None:
        _text("name", self.name)
        _optional_text("owner_id", self.owner_id)
        _optional_text("email", self.email)
        _optional_text("phone", self.phone)
        _optional_text("account_id", self.account_id)


@dataclass(frozen=True)
class Deal:
    name: str
    account_id: str | None = None
    contact_id: str | None = None
    lead_source: str | None = None  # copied from the contact, only when the deal is created
    owner_id: str | None = None

    def __post_init__(self) -> None:
        _text("name", self.name)
        _optional_text("owner_id", self.owner_id)
        _optional_text("account_id", self.account_id)
        _optional_text("contact_id", self.contact_id)
        _optional_text("lead_source", self.lead_source)


@dataclass(frozen=True)
class Task:
    subject: str
    due_date: date | None = None
    deal_id: str | None = None
    contact_id: str | None = None
    owner_id: str | None = None

    def __post_init__(self) -> None:
        _text("subject", self.subject)
        _optional_text("owner_id", self.owner_id)
        # A datetime is also a date in Python, so it is ruled out by name.
        if self.due_date is not None and (
            not isinstance(self.due_date, date) or isinstance(self.due_date, datetime)
        ):
            raise ValueError("due_date must be a date")
        _optional_text("deal_id", self.deal_id)
        _optional_text("contact_id", self.contact_id)


# --- Finding an account or a contact -----------------------------------------------------

MAX_MATCHES = 10
MAX_SEARCH_WORDS = 4

# Words that say nothing about which company it is.
_COMMON_WORDS = {"the", "and", "of", "inc", "llc", "ltd", "co", "corp", "company",
                 "corporation", "incorporated", "limited"}


@dataclass(frozen=True)
class AccountMatch:
    """An account already in the CRM. The city tells two sites of one company apart."""

    id: str
    name: str
    city: str | None


def _search_words(text: str) -> list[str]:
    """The words worth searching for. Letters and digits only, so nothing in
    the text can change the search itself."""
    words = [w for w in re.findall(r"[^\W_]+", text.lower()) if len(w) >= 2]
    telling = [w for w in words if w not in _COMMON_WORDS]
    chosen = list(dict.fromkeys(telling or words))[:MAX_SEARCH_WORDS]
    if not chosen:
        raise ValueError("type at least two letters of the name to look for")
    return chosen


def _closest(words: list[str], accounts: list[AccountMatch]) -> tuple[AccountMatch, ...]:
    """The accounts whose name holds one of the words, those with the most first."""
    def shared(account: AccountMatch) -> int:
        return sum(word in account.name.lower() for word in words)

    unique = {account.id: account for account in accounts if shared(account)}
    ranked = sorted(unique.values(), key=lambda a: (-shared(a), a.name.lower(), a.id))
    return tuple(ranked[:MAX_MATCHES])


@dataclass(frozen=True)
class ContactMatch:
    """A person already in the CRM."""

    id: str
    name: str
    company: str | None
    company_id: str | None
    email: str | None
    phone: str | None


@dataclass(frozen=True)
class FilledContact:
    """What fill_contact did, and the contact's lead source."""

    filled: tuple[str, ...]  # "email", "phone", both or neither
    lead_source: str | None


@dataclass(frozen=True)
class FilledAccount:
    """What fill_account did, as names from ADDRESS_FIELDS."""

    filled: tuple[str, ...]
    kept: tuple[str, ...]  # the CRM already had something else there, and still does


def _compare_address(typed: Mapping[str, str], in_crm: Mapping[str, str | None]) -> FilledAccount:
    """Which typed parts are missing in the CRM, and which are different there."""
    return FilledAccount(
        tuple(n for n in ADDRESS_FIELDS if n in typed and _is_empty(in_crm[n])),
        tuple(n for n in ADDRESS_FIELDS if n in typed and not _is_empty(in_crm[n])
              and in_crm[n].strip().lower() != typed[n].strip().lower()))


def _same_email(a: str | None, b: str | None) -> bool:
    return a is not None and b is not None and a.strip().lower() == b.strip().lower()


def _closest_people(words: list[str], email: str | None, account_id: str | None,
                    people: list[ContactMatch]) -> tuple[ContactMatch, ...]:
    """First whoever has the note's email, then people at the note's customer,
    then those whose name holds the most words."""
    def rank(p: ContactMatch) -> tuple[Any, ...]:
        shared = sum(word in p.name.lower() for word in words)
        at_customer = account_id is not None and p.company_id == account_id
        return (not _same_email(p.email, email), not at_customer, -shared, p.name.lower(), p.id)

    unique = {p.id: p for p in people}
    return tuple(sorted(unique.values(), key=rank)[:MAX_MATCHES])


def _is_empty(value: str | None) -> bool:
    return value is None or not value.strip()


# --- The actions ----------------------------------------------------------------------------


@runtime_checkable
class CrmClient(Protocol):
    """What every CRM client offers. Each action returns the record's id.

    existing_id says "update this record". Without it a new record is made,
    except for a contact whose email is already in the CRM.
    """

    def save_account(self, account: Account, existing_id: str | None = None) -> str: ...

    def fill_account(self, account_id: str, address: Mapping[str, str]) -> FilledAccount:
        """Add the parts of the address the account does not have. What is
        already there, and everything else about the account, stays."""
        ...

    def save_contact(self, contact: Contact, existing_id: str | None = None) -> str:
        """existing_id: only for a contact this app created itself."""
        ...

    def fill_contact(self, contact_id: str, email: str | None, phone: str | None) -> FilledContact:
        """Add the email and the phone where the contact has none. What is
        already there, and everything else about the contact, stays."""
        ...

    def save_deal(self, deal: Deal, existing_id: str | None = None) -> str: ...

    def create_task(self, task: Task) -> str: ...

    def find_accounts(self, text: str) -> tuple[AccountMatch, ...]:
        """Accounts with a similar name, closest first. Changes nothing."""
        ...

    def find_contacts(self, text: str, email: str | None,
                      account_id: str | None) -> tuple[ContactMatch, ...]:
        """People with that email or a similar name, closest first. Changes nothing."""
        ...

    def read_address(self, account_id: str) -> dict[str, str | None]:
        """Every part of the account's two addresses; None where it is empty."""
        ...

    def find_owner(self, app_user: str) -> str:
        """The CRM id of the person app_user is. CrmSetupError if there is none."""
        ...


# --- The mock --------------------------------------------------------------------------------

_SCHEMA = """
CREATE TABLE IF NOT EXISTS mock_crm_records (
    number    INTEGER PRIMARY KEY AUTOINCREMENT,  -- never reused
    module    TEXT NOT NULL,
    email_key TEXT,                               -- contacts: the email in lower case
    fields    TEXT NOT NULL                       -- the record, as JSON
);
CREATE UNIQUE INDEX IF NOT EXISTS mock_crm_one_contact_per_email
    ON mock_crm_records (email_key) WHERE module = 'Contacts' AND email_key IS NOT NULL;
"""

_ID_PREFIX = "mock-"  # so a mock id can never be mistaken for a real Zoho id


@dataclass(frozen=True)
class CrmRecord:
    """A record as the mock holds it. For tests and for looking at the mock."""

    id: str
    module: str
    fields: dict[str, Any]


def _number(record_id: object) -> int | None:
    """The row number inside a mock id, or None if it is not a mock id."""
    if not isinstance(record_id, str) or not record_id.startswith(_ID_PREFIX):
        return None
    digits = record_id[len(_ID_PREFIX):]
    return int(digits) if digits.isascii() and digits.isdigit() and len(digits) <= 15 else None


class MockCrm:
    """A pretend CRM in a SQLite file.

    For tests: set fail_next = N to make the next N actions raise CrmError
    without saving anything. calls lists every action attempted, in order.
    """

    def __init__(self, db_path: str | os.PathLike[str]) -> None:
        self._conn = sqlite3.connect(db_path, isolation_level=None)
        self._conn.executescript(_SCHEMA)
        self.fail_next = 0
        self.calls: list[str] = []

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> MockCrm:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # --- Looking at what the mock holds ---

    def get(self, record_id: str) -> CrmRecord:
        row = self._conn.execute(
            "SELECT module, fields FROM mock_crm_records WHERE number = ?", (_number(record_id),)
        ).fetchone()
        if row is None:
            raise CrmError(f"no record with id {record_id!r}")
        return CrmRecord(record_id, row[0], json.loads(row[1]))

    def records(self, module: str) -> list[CrmRecord]:
        if module not in MODULES:
            raise ValueError(f"unknown module {module!r}; known modules: {list(MODULES)}")
        rows = self._conn.execute(
            "SELECT number, fields FROM mock_crm_records WHERE module = ? ORDER BY number",
            (module,),
        ).fetchall()
        return [CrmRecord(f"{_ID_PREFIX}{number}", module, json.loads(fields)) for number, fields in rows]

    # --- Helpers ---

    def _begin(self, action: str, record: object, expected: type) -> None:
        """Every action starts here: check the record's type, remember the
        call, and fail if a test asked for a failure."""
        if not isinstance(record, expected):
            raise TypeError(f"{action} needs a {expected.__name__}")
        self._remember(action)

    def _remember(self, action: str) -> None:
        self.calls.append(action)
        if self.fail_next > 0:
            self.fail_next -= 1
            raise CrmError("the mock CRM was told to fail")

    def _require(self, record_id: str | None, module: str) -> None:
        """An id we were given must be a real record of this module."""
        if record_id is None:
            return
        row = self._conn.execute(
            "SELECT module FROM mock_crm_records WHERE number = ?", (_number(record_id),)
        ).fetchone()
        if row is None or row[0] != module:
            raise CrmError(f"no {module} record with id {record_id!r}")

    def _save(self, module: str, record: object, existing_id: str | None,
              email_key: str | None = None) -> str:
        fields = asdict(record)
        if isinstance(fields.get("due_date"), date):
            fields["due_date"] = fields["due_date"].isoformat()
        once = dict(fields.pop("address", None) or {})  # sent only with a new record
        owner_id = fields.pop("owner_id")
        if owner_id is not None:
            once["owner_id"] = owner_id
        if existing_id is not None:
            self._require(existing_id, module)
            # Like Zoho, which is not sent these again: it keeps what it has.
            before = self.get(existing_id).fields
            once = {name: before[name] for name in (*ADDRESS_FIELDS, "owner_id") if name in before}
        fields |= once
        if existing_id is not None:
            self._conn.execute(
                "UPDATE mock_crm_records SET fields = ?, email_key = ? WHERE number = ?",
                (json.dumps(fields), email_key, _number(existing_id)),
            )
            return existing_id
        cursor = self._conn.execute(
            "INSERT INTO mock_crm_records (module, email_key, fields) VALUES (?, ?, ?)",
            (module, email_key, json.dumps(fields)),
        )
        return f"{_ID_PREFIX}{cursor.lastrowid}"

    # --- The actions ---

    def find_accounts(self, text: str) -> tuple[AccountMatch, ...]:
        words = _search_words(text)
        self._remember("find_accounts")
        return _closest(words, [
            AccountMatch(r.id, r.fields["name"], r.fields.get("shipping_city") or r.fields.get("billing_city"))
            for r in self.records(ACCOUNTS)])

    def find_contacts(self, text: str, email: str | None,
                      account_id: str | None) -> tuple[ContactMatch, ...]:
        words = _search_words(text)
        self._remember("find_contacts")
        companies = {r.id: r.fields["name"] for r in self.records(ACCOUNTS)}
        people = [ContactMatch(r.id, r.fields["name"], companies.get(r.fields["account_id"]),
                               r.fields["account_id"], r.fields["email"], r.fields["phone"])
                  for r in self.records(CONTACTS)]
        found = [p for p in people if _same_email(p.email, email) or any(w in p.name.lower() for w in words)]
        return _closest_people(words, email, account_id, found)

    def _address(self, account_id: str) -> dict[str, str | None]:
        if account_id is None:
            raise CrmError("no account was named")
        self._require(account_id, ACCOUNTS)
        fields = self.get(account_id).fields
        return {name: fields.get(name) for name in ADDRESS_FIELDS}

    def read_address(self, account_id: str) -> dict[str, str | None]:
        self._remember("read_address")
        return self._address(account_id)

    def fill_account(self, account_id: str, address: Mapping[str, str]) -> FilledAccount:
        _check_address(address)
        self._remember("fill_account")
        done = _compare_address(address, self._address(account_id))
        fields = self.get(account_id).fields | {name: address[name] for name in done.filled}
        self._conn.execute("UPDATE mock_crm_records SET fields = ? WHERE number = ?",
                           (json.dumps(fields), _number(account_id)))
        return done

    def fill_contact(self, contact_id: str, email: str | None, phone: str | None) -> FilledContact:
        self._remember("fill_contact")
        if contact_id is None:
            raise CrmError("no contact was named")
        self._require(contact_id, CONTACTS)
        fields = self.get(contact_id).fields
        new = {name: value for name, value in (("email", email), ("phone", phone))
               if value is not None and _is_empty(fields[name])}
        if "email" in new:
            self._require_free_email(new["email"], contact_id)
        if new:
            fields = fields | new
            self._conn.execute(
                "UPDATE mock_crm_records SET fields = ?, email_key = ? WHERE number = ?",
                (json.dumps(fields), fields["email"].lower() if fields["email"] else None,
                 _number(contact_id)))
        return FilledContact(tuple(new), fields.get("lead_source"))

    def find_owner(self, app_user: str) -> str:
        self._remember("find_owner")
        return f"mock-user-{app_user}"

    def _require_free_email(self, email: str, contact_id: str | None) -> None:
        """Refuse an email that belongs to someone other than contact_id."""
        row = self._conn.execute(
            "SELECT number FROM mock_crm_records WHERE module = ? AND email_key = ?",
            (CONTACTS, email.lower())).fetchone()
        if row is not None and f"{_ID_PREFIX}{row[0]}" != contact_id:
            raise DuplicateContact()

    def save_account(self, account: Account, existing_id: str | None = None) -> str:
        self._begin("save_account", account, Account)
        return self._save(ACCOUNTS, account, existing_id)

    def save_contact(self, contact: Contact, existing_id: str | None = None) -> str:
        self._begin("save_contact", contact, Contact)
        self._require(contact.account_id, ACCOUNTS)
        self._require(existing_id, CONTACTS)

        if contact.email:
            self._require_free_email(contact.email, existing_id)
        return self._save(CONTACTS, contact, existing_id, contact.email.lower() if contact.email else None)

    def save_deal(self, deal: Deal, existing_id: str | None = None) -> str:
        self._begin("save_deal", deal, Deal)
        self._require(deal.account_id, ACCOUNTS)
        self._require(deal.contact_id, CONTACTS)
        return self._save(DEALS, deal, existing_id)

    def create_task(self, task: Task) -> str:
        self._begin("create_task", task, Task)
        self._require(task.deal_id, DEALS)
        self._require(task.contact_id, CONTACTS)
        return self._save(TASKS, task, None)


# --- Choosing the client ------------------------------------------------------------------------


# --- The live Zoho client ---------------------------------------------------------------
# Request shapes follow Zoho's CRM API v8 documentation (read on 2026-12-05):
# token exchange and refresh at {accounts}/oauth/v2/token; records at
# {api_domain}/crm/v8/{Module}; the org at {api_domain}/crm/v8/org.

API_VERSION = "v8"
DEFAULT_ACCOUNTS_URL = "https://accounts.zoho.com"
LIVE_SETTINGS = ("ZOHO_CLIENT_ID", "ZOHO_CLIENT_SECRET", "ZOHO_REFRESH_TOKEN", "ZOHO_ALLOWED_ORG_ID")
FORBIDDEN_ORG_TYPE = "production"

# Which Zoho user each app user is: ZOHO_USER_SALES_REP=<Zoho user id>.
USER_SETTING = "ZOHO_USER_"

# Zoho's own name for the owner of any record. Not in the names file, because
# nobody can rename or remove it.
OWNER = "Owner"
TIMEOUT_SECONDS = 20
MAX_USER_PAGES = 10  # of 200 users each


# --- The names Zoho uses ---

NAMES_PATH = Path(__file__).with_name("zoho_names.json")

# What the names file must hold: the fields the app fills in, and no others.
FIELDS_WE_WRITE = {
    ACCOUNTS: {"name", *ADDRESS_FIELDS},
    CONTACTS: {"first_name", "last_name", "email", "phone", "account"},
    DEALS: {"name", "pipeline", "stage", "account", "contact", "lead_source"},
    TASKS: {"subject", "due_date", "deal", "contact"},
}

# Fields the app looks at but never writes.
FIELDS_WE_READ = {CONTACTS: {"lead_source"}}

# Of those we write, the ones a note can leave blank. Zoho must not require them, or it
# would refuse a record after the first ones were already saved.
SOMETIMES_BLANK = {
    ACCOUNTS: set(ADDRESS_FIELDS),
    CONTACTS: {"first_name", "email", "phone"},
    DEALS: {"lead_source"},
    TASKS: {"due_date", "deal"},
}

# Zoho works these out itself. A field with one of these words in its name can
# never be put in the names file, so the app can never write it.
NEVER_WRITTEN = ("amount", "price", "total", "discount", "tax", "cost", "commission",
                 "profit", "rebate", "gross", "region")


@dataclass(frozen=True)
class ZohoNames:
    pipeline: str  # where a new deal goes
    stage: str     # and its first stage
    fields: dict[str, dict[str, str]]  # module -> our name for a field -> Zoho's name
    read_only: dict[str, dict[str, str]]  # the same, for fields the app only reads


def load_zoho_names(path: str | os.PathLike[str] = NAMES_PATH) -> ZohoNames:
    """Read the names file. Any mistake in it is a ValueError, so the app
    does not start with a file it would only trip over at the first write."""
    path = Path(path)

    def need(ok: bool, problem: str) -> None:
        if not ok:
            raise ValueError(f"{path.name}: {problem}")

    def need_keys(value: object, keys: set[str], where: str) -> None:
        need(isinstance(value, dict) and set(value) == keys,
             f"{where} must have exactly these entries: {sorted(keys)}")

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise ValueError(f"{path.name}: cannot be read as JSON") from None
    need_keys(raw, {"new_deal", "fields", "read_only"}, "the file")
    need_keys(raw["new_deal"], {"pipeline", "stage"}, "new_deal")
    for key, value in raw["new_deal"].items():
        # Only the ends are checked: Zoho may store two spaces inside a name.
        need(isinstance(value, str) and value != "" and value == value.strip(),
             f"new_deal {key} must be text with no space at either end")
    for part, expected in (("fields", FIELDS_WE_WRITE), ("read_only", FIELDS_WE_READ)):
        need_keys(raw[part], set(expected), part)
        for module, ours in expected.items():
            names = raw[part][module]
            need_keys(names, ours, f"{part} {module}")
            for name in names.values():
                need(isinstance(name, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", name) is not None,
                     f"{module}: {name!r} is not a Zoho field name")
                need(not any(word in name.lower() for word in NEVER_WRITTEN),
                     f"{module}: the app must never touch {name}")
            need(len(set(names.values())) == len(names), f"{module}: a Zoho field is named twice")
    return ZohoNames(raw["new_deal"]["pipeline"], raw["new_deal"]["stage"], raw["fields"], raw["read_only"])


# Zoho's data centers. A host must end with one of these exactly, so a
# look-alike such as www.zohoapis.com.evil.io is refused.
ZOHO_DATA_CENTERS = ("com", "eu", "in", "com.au", "jp", "ca", "sa", "uk", "com.cn")
ACCOUNTS_HOSTS = tuple(f"accounts.zoho.{dc}" for dc in ZOHO_DATA_CENTERS) + ("accounts.zohocloud.ca",)
API_SUFFIXES = tuple(f".zohoapis.{dc}" for dc in ZOHO_DATA_CENTERS)


def _check_zoho_url(url: str, kind: str, what: str) -> str:
    """Refuse anything but a plain https address on Zoho's own servers, so a
    token can never be sent anywhere else. kind is "accounts" or "api".
    Returns "https://host"."""
    try:
        parsed = httpx2.URL(url)
    except Exception:
        raise CrmError(f"{what} is not a valid address") from None
    host = (parsed.host or "").lower()
    on_zoho = host in ACCOUNTS_HOSTS if kind == "accounts" else host.endswith(API_SUFFIXES)
    if parsed.scheme != "https" or not on_zoho or parsed.path not in ("", "/") or parsed.port:
        raise CrmError(f"{what} must be an https address on Zoho's own servers")
    return f"https://{host}"


def _post_token(http: httpx2.Client, accounts_url: str, form: dict[str, str]) -> dict[str, Any]:
    """Call Zoho's token endpoint. Raises CrmError with Zoho's error code
    only, never the form, which holds secrets."""
    url = _check_zoho_url(accounts_url, "accounts", "the Zoho accounts address")
    try:
        body = http.post(f"{url}/oauth/v2/token", data=form).json()
    except (httpx2.HTTPError, ValueError):
        raise CrmError("could not get a token from Zoho") from None
    if not isinstance(body, dict) or not body.get("access_token"):
        code = body.get("error") if isinstance(body, dict) else None
        raise CrmError(f"Zoho refused the token request ({code or 'no reason given'})")
    return body


def exchange_code(code: str, *, client_id: str, client_secret: str,
                  accounts_url: str = DEFAULT_ACCOUNTS_URL,
                  http: httpx2.Client | None = None) -> dict[str, str]:
    """Trade the one-time code from Zoho's API console for tokens. Used once,
    by scripts/zoho_connect.py. Returns refresh_token, access_token and
    api_domain."""
    http = http or httpx2.Client(timeout=TIMEOUT_SECONDS)
    body = _post_token(http, accounts_url, {
        "grant_type": "authorization_code", "client_id": client_id,
        "client_secret": client_secret, "code": code,
    })
    if not body.get("refresh_token"):
        raise CrmError("Zoho gave no refresh token; generate a new code and try again")
    return {
        "refresh_token": body["refresh_token"],
        "access_token": body["access_token"],
        "api_domain": _check_zoho_url(body.get("api_domain", ""), "api", "Zoho's API address"),
    }


def describe_org(api_domain: str, access_token: str,
                 http: httpx2.Client | None = None) -> dict[str, str]:
    """The org a token belongs to: its id, company name and type
    (production, sandbox, developer, ...)."""
    http = http or httpx2.Client(timeout=TIMEOUT_SECONDS)
    api = _check_zoho_url(api_domain, "api", "Zoho's API address")
    try:
        response = http.get(f"{api}/crm/{API_VERSION}/org",
                            headers={"Authorization": f"Zoho-oauthtoken {access_token}"})
    except httpx2.HTTPError:
        raise CrmError(f"could not reach {api} to read the org") from None
    try:
        body = response.json()
    except ValueError:
        body = None
    try:
        org = body["org"][0]
        return {"id": str(org["id"]), "company_name": str(org.get("company_name", "")),
                "type": str(org.get("type", ""))}
    except (KeyError, IndexError, TypeError):
        # Zoho's status and error code say why; neither holds a secret.
        code = body.get("code") if isinstance(body, dict) else None
        raise CrmError(f"could not read the org from {api} "
                       f"(HTTP {response.status_code}, {code or 'no code'})") from None


def developer_api_domain(api_domain: str) -> str:
    """Zoho serves Developer Edition orgs from developer.zohoapis.<dc>.
    "https://www.zohoapis.com" -> "https://developer.zohoapis.com"."""
    host = _check_zoho_url(api_domain, "api", "Zoho's API address").removeprefix("https://")
    return "https://developer." + host.split(".", 1)[1]


def _ask(http: httpx2.Client, api: str, access_token: str, path: str, query: dict[str, str],
         purpose: str) -> Any:
    """One read-only question to Zoho. None: it has nothing to show."""
    try:
        response = http.get(f"{api}/crm/{API_VERSION}/{path}", params=query,
                            headers={"Authorization": f"Zoho-oauthtoken {access_token}"})
    except httpx2.HTTPError:
        raise CrmError(f"could not reach Zoho to {purpose}") from None
    if response.status_code == 204:
        return None
    try:
        body = response.json()
    except ValueError:
        body = None
    if response.status_code in (401, 403):
        code = body.get("code") if isinstance(body, dict) else None
        raise CrmSetupError(f"the app may not {purpose} ({code or 'no code'}); "
                            "run scripts/zoho_connect.py again to give it that permission")
    if response.status_code != 200:
        raise CrmSetupError(f"could not {purpose} (HTTP {response.status_code})")
    return body


@dataclass(frozen=True)
class ZohoUser:
    id: str
    name: str
    email: str


def list_users(api_domain: str, access_token: str,
               http: httpx2.Client | None = None) -> tuple[ZohoUser, ...]:
    """The active users of the org a token belongs to."""
    http = http or httpx2.Client(timeout=TIMEOUT_SECONDS)
    api = _check_zoho_url(api_domain, "api", "Zoho's API address")
    users = []
    for page in range(1, MAX_USER_PAGES + 1):
        answer = _ask(http, api, access_token, "users",
                      {"type": "ActiveConfirmedUsers", "page": str(page), "per_page": "200"},
                      "read the users in Zoho")
        if answer is None:
            break
        try:
            for user in answer["users"]:
                if not user["id"].isdigit():
                    raise ValueError
                if user["status"] == "active":
                    users.append(ZohoUser(user["id"], str(user["full_name"]), str(user.get("email") or "")))
            more = answer["info"]["more_records"]
        except (KeyError, TypeError, AttributeError, ValueError):
            raise CrmError("Zoho's list of users was unreadable") from None
        if not more:
            break
    return tuple(users)


def _setup_problems(names: ZohoNames, layouts: dict[str, list[dict[str, Any]]],
                    pipelines: dict[str, list[dict[str, Any]]]) -> list[str]:
    """Compare the names file with Zoho's setup, in plain words. Empty: it matches.

    layouts: module -> its active layouts. pipelines: Deals layout id -> its
    pipelines. Zoho does not say which layout a record from the app gets, so
    every active one must fit. Stored names are compared, not on-screen labels.
    """
    problems = []
    for module, ours in names.fields.items():
        always_sent = {zoho for our, zoho in ours.items() if our not in SOMETIMES_BLANK[module]}
        for layout in layouts[module]:
            where = f" (layout {layout['name']!r})" if len(layouts[module]) > 1 else ""
            fields = {f["api_name"]: f for section in layout["sections"]
                      if section.get("type") != "unused" for f in section["fields"]}
            for name in [*ours.values(), *names.read_only.get(module, {}).values()]:
                if name not in fields:
                    problems.append(f"Zoho no longer has the field {name} on {module}{where}")
            for name, field in fields.items():
                required = field.get("required") or field.get("system_mandatory")
                # Zoho fills in the owner, and any field the API may not set.
                zoho_fills = name == OWNER or (field.get("operation_type") or {}).get("api_create") is False
                if required and not zoho_fills and name not in always_sent:
                    problems.append(f"Zoho now requires {name} on {module}{where}, "
                                    "which the app does not always fill in")
            if module != DEALS:
                continue
            stages = {p["actual_value"]: {s["actual_value"] for s in p["maps"]}
                      for p in pipelines[layout["id"]]}
            if names.pipeline not in stages:
                problems.append(f"Zoho no longer has the pipeline {names.pipeline!r}{where}")
            elif names.stage not in stages[names.pipeline]:
                problems.append(f"Zoho no longer has the stage {names.stage!r} "
                                f"in the pipeline {names.pipeline!r}{where}")
    return problems


def _split_name(name: str) -> tuple[str, str]:
    """First and last name. Zoho requires a contact's last name, so "Priya
    Shah" becomes ("Priya", "Shah") and a single word is the last name."""
    words = name.split()
    return " ".join(words[:-1]), words[-1]


class ZohoCrm:
    """The real Zoho CRM. connect() must succeed before any record is sent;
    get_crm() calls it."""

    def __init__(self, *, client_id: str, client_secret: str, refresh_token: str,
                 allowed_org_id: str, accounts_url: str = DEFAULT_ACCOUNTS_URL,
                 api_domain: str | None = None,
                 http: httpx2.Client | None = None,
                 names: ZohoNames | None = None,
                 users: Mapping[str, str] | None = None) -> None:
        self._names = names or load_zoho_names()
        self._users = dict(users or {})  # app user -> Zoho user id
        # api_domain overrides the address Zoho's token answer gives. Needed
        # for Developer Edition orgs, which Zoho serves from developer.zohoapis.
        self._api_override = (_check_zoho_url(api_domain, "api", "ZOHO_API_DOMAIN")
                              if api_domain else None)
        self._client_id = client_id
        self._client_secret = client_secret
        self._refresh_token = refresh_token
        self._allowed_org_id = allowed_org_id
        self._accounts_url = accounts_url
        self._http = http or httpx2.Client(timeout=TIMEOUT_SECONDS)
        self._access_token: str | None = None
        self._api: str | None = None
        self._connected = False
        self.org: dict[str, str] | None = None

    def __repr__(self) -> str:  # never show the secrets
        return f"ZohoCrm(allowed_org_id={self._allowed_org_id!r}, connected={self._connected})"

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> ZohoCrm:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def _refresh(self) -> None:
        body = _post_token(self._http, self._accounts_url, {
            "grant_type": "refresh_token", "client_id": self._client_id,
            "client_secret": self._client_secret, "refresh_token": self._refresh_token,
        })
        self._access_token = body["access_token"]
        self._api = self._api_override or _check_zoho_url(
            body.get("api_domain", ""), "api", "Zoho's API address")

    def connect(self) -> dict[str, str]:
        """Get a token and check the org: refuse a production org, and any org
        but the allowed one, before anything is written. Then check that Zoho
        is still set up the way zoho_names.json says."""
        self._refresh()
        org = describe_org(self._api, self._access_token, self._http)
        if org["type"] == FORBIDDEN_ORG_TYPE:
            raise CrmError("this Zoho token belongs to a production org; "
                           "the app only works with a test org")
        if org["id"] != self._allowed_org_id:
            raise CrmError(f"this Zoho token belongs to org {org['id']}, "
                           "not the org named in ZOHO_ALLOWED_ORG_ID")
        self._check_setup()
        self.org = org
        self._connected = True
        return org

    def _check_setup(self) -> None:
        try:
            layouts = {}
            for module in MODULES:
                found = self._read_setting("layouts", {"module": module})["layouts"]
                layouts[module] = [layout for layout in found if layout["status"] == "active"]
                if not layouts[module]:
                    raise KeyError(module)
            pipelines = {}
            for layout in layouts[DEALS]:
                answer = self._read_setting("pipeline", {"layout_id": layout["id"]})
                pipelines[layout["id"]] = answer["pipeline"] if answer else []
            problems = _setup_problems(self._names, layouts, pipelines)
        except (KeyError, TypeError, AttributeError):
            raise CrmSetupError("could not read how Zoho is set up") from None
        if problems:
            raise CrmSetupError("; ".join(problems))

    def _read_setting(self, what: str, query: dict[str, str]) -> Any:
        return self._read(f"settings/{what}", query, "read how Zoho is set up")

    def _read(self, path: str, query: dict[str, str], purpose: str) -> Any:
        return _ask(self._http, self._api, self._access_token, path, query, purpose)

    def find_owner(self, app_user: str) -> str:
        if not self._connected:
            raise CrmError("not connected to Zoho; connect() must succeed first")
        user_id = self._users.get(app_user)
        if not user_id:
            raise CrmSetupError(f"no Zoho user is set for {app_user}; run scripts/zoho_connect.py again")
        # Asked every time: someone who left the company must not get new records.
        if user_id not in {u.id for u in list_users(self._api, self._access_token, self._http)}:
            raise CrmSetupError(f"the Zoho user set for {app_user} is not active; "
                                "run scripts/zoho_connect.py again")
        return user_id

    def find_accounts(self, text: str) -> tuple[AccountMatch, ...]:
        words = _search_words(text)
        if not self._connected:
            raise CrmError("not connected to Zoho; connect() must succeed first")
        zoho = self._names.fields[ACCOUNTS]
        name = zoho["name"]
        fields = [name, zoho["shipping_city"], zoho["billing_city"]]
        found = []
        for word in words:
            # In Zoho's search, "equals" on a text field means "contains".
            answer = self._read(f"{ACCOUNTS}/search",
                                {"criteria": f"({name}:equals:{word})", "fields": ",".join(fields)},
                                "search the customers in Zoho")
            try:
                for record in answer["data"] if answer else []:
                    # The shipping city is where the site is.
                    match = AccountMatch(record["id"], record[name],
                                         record.get(fields[1]) or record.get(fields[2]))
                    if not (match.id.isdigit() and match.name.strip()):
                        raise ValueError
                    found.append(match)
            except (KeyError, TypeError, AttributeError, ValueError):
                raise CrmError("Zoho's answer to the search was unreadable") from None
        return _closest(words, found)

    def find_contacts(self, text: str, email: str | None,
                      account_id: str | None) -> tuple[ContactMatch, ...]:
        words = _search_words(text)
        if not self._connected:
            raise CrmError("not connected to Zoho; connect() must succeed first")
        zoho = self._names.fields[CONTACTS]
        # Zoho does not document how to ask for "first or last name" in one
        # search, so each is asked on its own.
        searches = [{"criteria": f"({zoho[part]}:equals:{word})"}
                    for word in words for part in ("first_name", "last_name")]
        if email is not None and re.fullmatch(r"[\w.+'-]+@[\w.-]+", email.strip()):
            searches.append({"email": email.strip()})
        wanted = ",".join(zoho[part] for part in ("first_name", "last_name", "email", "phone", "account"))
        found = []
        for search in searches:
            answer = self._read(f"{CONTACTS}/search", {**search, "fields": wanted},
                                "search the contacts in Zoho")
            try:
                for record in answer["data"] if answer else []:
                    company = record[zoho["account"]] or {}
                    match = ContactMatch(
                        record["id"], f"{record[zoho['first_name']] or ''} {record[zoho['last_name']]}".strip(),
                        company.get("name"), company.get("id"), record[zoho["email"]], record[zoho["phone"]])
                    if not (match.id.isdigit() and record[zoho["last_name"]].strip()):
                        raise ValueError
                    found.append(match)
            except (KeyError, TypeError, AttributeError, ValueError):
                raise CrmError("Zoho's answer to the search was unreadable") from None
        return _closest_people(words, email, account_id, found)

    def read_address(self, account_id: str) -> dict[str, str | None]:
        if not self._connected:
            raise CrmError("not connected to Zoho; connect() must succeed first")
        if not isinstance(account_id, str) or not account_id.isdigit():
            raise CrmError(f"{account_id!r} is not a Zoho record id")
        answer = self._read(f"{ACCOUNTS}/{account_id}", {}, "read the customer in Zoho")
        zoho = self._names.fields[ACCOUNTS]
        try:
            (record,) = answer["data"]
            if record["id"] != account_id:
                raise ValueError
            # A part missing from the answer is an error, never "empty": Zoho
            # may be hiding it from this user.
            return {name: None if _is_empty(record[zoho[name]]) else record[zoho[name]]
                    for name in ADDRESS_FIELDS}
        except (KeyError, TypeError, AttributeError, ValueError):
            raise CrmError("Zoho's answer about the customer was unreadable") from None

    def fill_account(self, account_id: str, address: Mapping[str, str]) -> FilledAccount:
        """Reads the account again first, in case someone filled it in meanwhile."""
        _check_address(address)
        try:
            in_zoho = self.read_address(account_id)
        except CrmSetupError as error:
            # Not a setup error here: the account may have been saved a moment ago.
            raise CrmError(str(error)) from None
        done = _compare_address(address, in_zoho)
        if done.filled:
            zoho = self._names.fields[ACCOUNTS]
            self._save(ACCOUNTS, {zoho[name]: address[name] for name in done.filled}, account_id)
        return done

    def fill_contact(self, contact_id: str, email: str | None, phone: str | None) -> FilledContact:
        """Reads the contact again first, in case someone filled it in meanwhile."""
        if not self._connected:
            raise CrmError("not connected to Zoho; connect() must succeed first")
        if not isinstance(contact_id, str) or not contact_id.isdigit():
            raise CrmError(f"{contact_id!r} is not a Zoho record id")
        zoho = self._names.fields[CONTACTS]
        try:
            answer = self._read(f"{CONTACTS}/{contact_id}", {}, "read the contact in Zoho")
        except CrmSetupError as error:
            # Not a setup error here: the account may already be saved.
            raise CrmError(str(error)) from None
        try:
            (record,) = answer["data"]
            if record["id"] != contact_id:
                raise ValueError
            # A field missing from the answer is an error, never "empty":
            # Zoho may be hiding a value from this user.
            new = {name: value for name, value in (("email", email), ("phone", phone))
                   if _is_empty(record[zoho[name]]) and value is not None}
            lead_source = record[self._names.read_only[CONTACTS]["lead_source"]]
            if not (lead_source is None or isinstance(lead_source, str)):
                raise ValueError
        except (KeyError, TypeError, AttributeError, ValueError):
            raise CrmError("Zoho's answer about the contact was unreadable") from None
        if new:
            self._save(CONTACTS, {zoho[name]: value for name, value in new.items()}, contact_id)
        return FilledContact(tuple(new), None if _is_empty(lead_source) else lead_source)

    def _call(self, method: str, path: str, body: dict[str, Any]) -> str:
        """Send one record and return its Zoho id. An expired token is
        refreshed once."""
        if not self._connected:
            raise CrmError("not connected to Zoho; connect() must succeed first")
        module = path.split("/")[0]
        for attempt in (1, 2):
            try:
                response = self._http.request(
                    method, f"{self._api}/crm/{API_VERSION}/{path}", json=body,
                    headers={"Authorization": f"Zoho-oauthtoken {self._access_token}"},
                )
            except httpx2.HTTPError:
                raise CrmError(f"could not reach Zoho to save the {module} record") from None
            if response.status_code == 401 and attempt == 1:
                self._refresh()
                continue
            break
        try:
            answer = response.json()
        except ValueError:
            raise CrmError(f"Zoho's answer for the {module} record was unreadable "
                           f"(HTTP {response.status_code})") from None
        data = answer.get("data") if isinstance(answer, dict) else None
        if not (isinstance(data, list) and len(data) == 1 and isinstance(data[0], dict)):
            code = answer.get("code") if isinstance(answer, dict) else None
            raise CrmError(f"Zoho refused the {module} record (HTTP {response.status_code}, {code})")
        item = data[0]
        if item.get("code") == "DUPLICATE_DATA" and module == CONTACTS:
            raise DuplicateContact()
        record_id = (item.get("details") or {}).get("id")
        if item.get("status") != "success" or not isinstance(record_id, str) or not record_id:
            raise CrmError(f"Zoho refused the {module} record ({item.get('code')})")
        return record_id

    @staticmethod
    def _check(record: object, expected: type, action: str) -> None:
        if not isinstance(record, expected):
            raise TypeError(f"{action} needs a {expected.__name__}")

    def _save(self, module: str, fields: dict[str, Any], existing_id: str | None,
              owner_id: str | None = None) -> str:
        if existing_id is not None:
            if not isinstance(existing_id, str) or not existing_id.isdigit():
                raise CrmError(f"{existing_id!r} is not a Zoho record id")
            return self._call("PUT", f"{module}/{existing_id}", {"data": [fields]})
        if owner_id is not None:  # without one, Zoho uses the login the app is connected with
            fields = {**fields, OWNER: {"id": owner_id}}
        return self._call("POST", module, {"data": [fields]})

    def save_account(self, account: Account, existing_id: str | None = None) -> str:
        self._check(account, Account, "save_account")
        zoho = self._names.fields[ACCOUNTS]
        fields = {zoho["name"]: account.name}
        if existing_id is None:
            fields |= {zoho[name]: value for name, value in (account.address or {}).items()}
        return self._save(ACCOUNTS, fields, existing_id, account.owner_id)

    def save_contact(self, contact: Contact, existing_id: str | None = None) -> str:
        self._check(contact, Contact, "save_contact")
        zoho = self._names.fields[CONTACTS]
        first_name, last_name = _split_name(contact.name)
        fields: dict[str, Any] = {zoho["last_name"]: last_name}
        if first_name:
            fields[zoho["first_name"]] = first_name
        if contact.email:
            fields[zoho["email"]] = contact.email
        if contact.phone:
            fields[zoho["phone"]] = contact.phone
        if contact.account_id:
            fields[zoho["account"]] = {"id": contact.account_id}
        # A plain create, never Zoho's "upsert": that would overwrite whoever
        # already has the email. Zoho refuses the duplicate instead.
        return self._save(CONTACTS, fields, existing_id, contact.owner_id)

    def save_deal(self, deal: Deal, existing_id: str | None = None) -> str:
        self._check(deal, Deal, "save_deal")
        zoho = self._names.fields[DEALS]
        fields: dict[str, Any] = {zoho["name"]: deal.name}
        if existing_id is None:
            # Only a new deal gets a stage. A salesperson may have moved an
            # existing one on, and sending it again would move it back.
            fields[zoho["pipeline"]] = self._names.pipeline
            fields[zoho["stage"]] = self._names.stage
            if deal.lead_source:
                fields[zoho["lead_source"]] = deal.lead_source
        if deal.account_id:
            fields[zoho["account"]] = {"id": deal.account_id}
        if deal.contact_id:
            fields[zoho["contact"]] = {"id": deal.contact_id}
        return self._save(DEALS, fields, existing_id, deal.owner_id)

    def create_task(self, task: Task) -> str:
        self._check(task, Task, "create_task")
        zoho = self._names.fields[TASKS]
        fields: dict[str, Any] = {zoho["subject"]: task.subject}
        if task.due_date is not None:
            fields[zoho["due_date"]] = task.due_date.isoformat()
        if task.deal_id:
            fields[zoho["deal"]] = {"id": task.deal_id}
            fields["$se_module"] = DEALS  # Zoho's own marker: the link is to a deal
        if task.contact_id:
            fields[zoho["contact"]] = {"id": task.contact_id}
        return self._save(TASKS, fields, None, task.owner_id)


def crm_mode(env: Mapping[str, str]) -> str:
    """The mode named by ZOHO_MODE in env. A missing setting means the mock.

    Any other value must match a known mode exactly. There is no fallback, so
    a typo cannot silently turn a live setup into the mock or the other way.
    """
    mode = env.get(MODE_SETTING, DEFAULT_MODE)
    if mode not in KNOWN_MODES:
        # Name only the setting that is wrong. Never echo env: it holds secrets.
        raise ValueError(f"unknown {MODE_SETTING} {mode!r}; known modes: {list(KNOWN_MODES)}")
    if mode == "live":
        missing = [name for name in LIVE_SETTINGS if not env.get(name)]
        if missing:
            # Names only, never values.
            raise ValueError(f"{MODE_SETTING}=live needs these settings: {', '.join(missing)}")
    return mode


def get_crm(env: Mapping[str, str], db_path: str | os.PathLike[str]) -> CrmClient:
    """The CRM client for the mode in env (pass the settings from
    fieldnote.config.load_settings())."""
    if crm_mode(env) == "mock":  # raises unless the mode is one we can run
        return MockCrm(db_path)
    client = ZohoCrm(
        client_id=env["ZOHO_CLIENT_ID"], client_secret=env["ZOHO_CLIENT_SECRET"],
        refresh_token=env["ZOHO_REFRESH_TOKEN"], allowed_org_id=env["ZOHO_ALLOWED_ORG_ID"],
        accounts_url=env.get("ZOHO_ACCOUNTS_URL") or DEFAULT_ACCOUNTS_URL,
        api_domain=env.get("ZOHO_API_DOMAIN") or None,
        users={key.removeprefix(USER_SETTING).lower(): user_id for key, user_id in env.items()
               if key.startswith(USER_SETTING)},
    )
    try:
        client.connect()  # the org check, before any record can be sent
    except BaseException:
        client.close()
        raise
    return client
