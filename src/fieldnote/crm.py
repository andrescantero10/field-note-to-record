"""CRM adapter: the only module that will talk to Zoho CRM.

It offers four actions and no others:

    save_account    save_contact    save_deal    create_task

There is deliberately no action for quotes or invoices, none that sends
anything to a customer, and none that deletes a record.

This module does not check the policy. The module that calls it must do that
first, and tests/test_boundaries.py limits which modules may import this one.

Two clients share the same four actions:

    MockCrm   a pretend CRM kept in the local database. The default.
    ZohoCrm   the real Zoho CRM REST API (v8), for a Zoho test org.

ZohoCrm refuses to work with any org but the one named in ZOHO_ALLOWED_ORG_ID,
and never with an org Zoho reports as "production". It checks this every time
it connects, before any record is sent. Tokens are sent only to Zoho's own
servers and never appear in an error message or a log.

The mock copies the real CRM where it matters for our code:
- A contact's email is unique. Saving a contact whose email already exists
  updates that contact instead of making a second one.
- Accounts and deals have no unique field. Saving the same one twice without
  an id makes two records. Preventing that is the caller's job: it must
  remember the id it got back and pass it as existing_id the next time.
- A link to another record (a contact's account, a deal's contact) must point
  at a real record of the right kind.
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import date, datetime
from typing import Any, Protocol, runtime_checkable

import httpx2

ACCOUNTS, CONTACTS, DEALS, TASKS = "Accounts", "Contacts", "Deals", "Tasks"
MODULES = (ACCOUNTS, CONTACTS, DEALS, TASKS)

MODE_SETTING = "ZOHO_MODE"
DEFAULT_MODE = "mock"
KNOWN_MODES = ("live", "mock")


class CrmError(Exception):
    """The CRM refused or failed. Nothing was saved by the call that raised it."""


# --- The records we send ---------------------------------------------------------------
# Plain data, checked when it is made. None of them has a money field.


def _text(name: str, value: object) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be non-blank text")


def _optional_text(name: str, value: object) -> None:
    if value is not None:
        _text(name, value)


@dataclass(frozen=True)
class Account:
    name: str

    def __post_init__(self) -> None:
        _text("name", self.name)


@dataclass(frozen=True)
class Contact:
    name: str
    email: str | None = None
    phone: str | None = None
    account_id: str | None = None

    def __post_init__(self) -> None:
        _text("name", self.name)
        _optional_text("email", self.email)
        _optional_text("phone", self.phone)
        _optional_text("account_id", self.account_id)


@dataclass(frozen=True)
class Deal:
    name: str
    account_id: str | None = None
    contact_id: str | None = None

    def __post_init__(self) -> None:
        _text("name", self.name)
        _optional_text("account_id", self.account_id)
        _optional_text("contact_id", self.contact_id)


@dataclass(frozen=True)
class Task:
    subject: str
    due_date: date | None = None
    deal_id: str | None = None
    contact_id: str | None = None

    def __post_init__(self) -> None:
        _text("subject", self.subject)
        # A datetime is also a date in Python, so it is ruled out by name.
        if self.due_date is not None and (
            not isinstance(self.due_date, date) or isinstance(self.due_date, datetime)
        ):
            raise ValueError("due_date must be a date")
        _optional_text("deal_id", self.deal_id)
        _optional_text("contact_id", self.contact_id)


# --- The four actions ----------------------------------------------------------------------


@runtime_checkable
class CrmClient(Protocol):
    """What every CRM client offers. Each action returns the record's id.

    existing_id says "update this record". Without it a new record is made,
    except for a contact whose email is already in the CRM.
    """

    def save_account(self, account: Account, existing_id: str | None = None) -> str: ...

    def save_contact(self, contact: Contact, existing_id: str | None = None) -> str: ...

    def save_deal(self, deal: Deal, existing_id: str | None = None) -> str: ...

    def create_task(self, task: Task) -> str: ...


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
        text = json.dumps(fields)
        if existing_id is not None:
            self._require(existing_id, module)
            self._conn.execute(
                "UPDATE mock_crm_records SET fields = ?, email_key = ? WHERE number = ?",
                (text, email_key, _number(existing_id)),
            )
            return existing_id
        cursor = self._conn.execute(
            "INSERT INTO mock_crm_records (module, email_key, fields) VALUES (?, ?, ?)",
            (module, email_key, text),
        )
        return f"{_ID_PREFIX}{cursor.lastrowid}"

    # --- The four actions ---

    def save_account(self, account: Account, existing_id: str | None = None) -> str:
        self._begin("save_account", account, Account)
        return self._save(ACCOUNTS, account, existing_id)

    def save_contact(self, contact: Contact, existing_id: str | None = None) -> str:
        self._begin("save_contact", contact, Contact)
        self._require(contact.account_id, ACCOUNTS)
        self._require(existing_id, CONTACTS)

        email_key = contact.email.lower() if contact.email else None
        if email_key is not None:
            row = self._conn.execute(
                "SELECT number FROM mock_crm_records WHERE module = ? AND email_key = ?",
                (CONTACTS, email_key),
            ).fetchone()
            owner = None if row is None else f"{_ID_PREFIX}{row[0]}"
            if existing_id is None:
                existing_id = owner  # the same email is the same contact
            elif owner is not None and owner != existing_id:
                raise CrmError("another contact already has that email")
        return self._save(CONTACTS, contact, existing_id, email_key)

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
DEAL_STAGE = "Qualification"  # the first stage of Zoho's default sales pipeline
TIMEOUT_SECONDS = 20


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


def _split_name(name: str) -> dict[str, str]:
    """Zoho requires a contact's last name. "Priya Shah" becomes first name
    Priya and last name Shah; a single word becomes the last name."""
    words = name.split()
    if len(words) == 1:
        return {"Last_Name": words[0]}
    return {"First_Name": " ".join(words[:-1]), "Last_Name": words[-1]}


class ZohoCrm:
    """The real Zoho CRM. connect() must succeed before any record is sent;
    get_crm() calls it."""

    def __init__(self, *, client_id: str, client_secret: str, refresh_token: str,
                 allowed_org_id: str, accounts_url: str = DEFAULT_ACCOUNTS_URL,
                 api_domain: str | None = None,
                 http: httpx2.Client | None = None) -> None:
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
        but the allowed one, before anything is written."""
        self._refresh()
        org = describe_org(self._api, self._access_token, self._http)
        if org["type"] == FORBIDDEN_ORG_TYPE:
            raise CrmError("this Zoho token belongs to a production org; "
                           "the app only works with a test org")
        if org["id"] != self._allowed_org_id:
            raise CrmError(f"this Zoho token belongs to org {org['id']}, "
                           "not the org named in ZOHO_ALLOWED_ORG_ID")
        self.org = org
        self._connected = True
        return org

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
        record_id = (item.get("details") or {}).get("id")
        if item.get("status") != "success" or not isinstance(record_id, str) or not record_id:
            raise CrmError(f"Zoho refused the {module} record ({item.get('code')})")
        return record_id

    @staticmethod
    def _check(record: object, expected: type, action: str) -> None:
        if not isinstance(record, expected):
            raise TypeError(f"{action} needs a {expected.__name__}")

    def _save(self, module: str, fields: dict[str, Any], existing_id: str | None,
              upsert_on: str | None = None) -> str:
        if existing_id is not None:
            if not isinstance(existing_id, str) or not existing_id.isdigit():
                raise CrmError(f"{existing_id!r} is not a Zoho record id")
            return self._call("PUT", f"{module}/{existing_id}", {"data": [fields]})
        if upsert_on is not None:
            return self._call("POST", f"{module}/upsert",
                              {"data": [fields], "duplicate_check_fields": [upsert_on]})
        return self._call("POST", module, {"data": [fields]})

    def save_account(self, account: Account, existing_id: str | None = None) -> str:
        self._check(account, Account, "save_account")
        return self._save(ACCOUNTS, {"Account_Name": account.name}, existing_id)

    def save_contact(self, contact: Contact, existing_id: str | None = None) -> str:
        self._check(contact, Contact, "save_contact")
        fields: dict[str, Any] = _split_name(contact.name)
        if contact.email:
            fields["Email"] = contact.email
        if contact.phone:
            fields["Phone"] = contact.phone
        if contact.account_id:
            fields["Account_Name"] = {"id": contact.account_id}
        # Email is unique in Zoho: the same email updates the same contact.
        return self._save(CONTACTS, fields, existing_id,
                          upsert_on="Email" if contact.email else None)

    def save_deal(self, deal: Deal, existing_id: str | None = None) -> str:
        self._check(deal, Deal, "save_deal")
        fields: dict[str, Any] = {"Deal_Name": deal.name, "Stage": DEAL_STAGE}
        if deal.account_id:
            fields["Account_Name"] = {"id": deal.account_id}
        if deal.contact_id:
            fields["Contact_Name"] = {"id": deal.contact_id}
        return self._save(DEALS, fields, existing_id)

    def create_task(self, task: Task) -> str:
        self._check(task, Task, "create_task")
        fields: dict[str, Any] = {"Subject": task.subject}
        if task.due_date is not None:
            fields["Due_Date"] = task.due_date.isoformat()
        if task.deal_id:
            fields["What_Id"] = {"id": task.deal_id}
            fields["$se_module"] = DEALS
        if task.contact_id:
            fields["Who_Id"] = {"id": task.contact_id}
        return self._save(TASKS, fields, None)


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
    )
    try:
        client.connect()  # the org check, before any record can be sent
    except BaseException:
        client.close()
        raise
    return client
