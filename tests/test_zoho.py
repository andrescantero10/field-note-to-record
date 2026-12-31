"""Tests for the live Zoho client, against a fake Zoho server.

httpx2.MockTransport answers every request in memory, the way Zoho's API v8
documentation says Zoho answers. Nothing here touches the network.
"""

import importlib.util
import json
import re
from datetime import date

import httpx2
import pytest

from fieldnote.audit import AuditLog
from fieldnote.candidates import CandidateStore
from fieldnote.crm import (
    NAMES_PATH,
    Account,
    AccountMatch,
    Contact,
    ContactMatch,
    CrmError,
    CrmSetupError,
    Deal,
    DuplicateContact,
    FilledAccount,
    FilledContact,
    ZohoUser,
    Task,
    ZohoCrm,
    describe_org,
    exchange_code,
    get_crm,
    list_users,
    load_zoho_names,
)
from fieldnote.extraction import check_model_output
from fieldnote.policy import PolicyEngine
from fieldnote.policy_table import POLICY_TABLE
from fieldnote.writer import Writer

ACCOUNTS = "https://accounts.zoho.com"
API = "https://www.zohoapis.com"
ORG_ID = "60012345678"
PIPELINES = {"Sales": ("New Deal", "Won", "Lost"), "Rentals": ("New Rental", "Returned")}
SECRETS = ("client-secret-XYZ", "refresh-token-ABC", "access-token-1", "access-token-2")


SETTINGS = "/crm/v8/settings/"


def field(api_name, required=False, **extra):
    return {"api_name": api_name, "required": required, "system_mandatory": False, **extra}


def layout(layout_id, *fields, name="Standard", status="active"):
    return {"id": layout_id, "name": name, "status": status,
            "sections": [{"type": "used", "fields": list(fields)}]}


ADDRESS = [f"{kind}_{part}" for kind in ("Billing", "Shipping")
           for part in ("Street", "City", "State", "Code", "Country")]


def standard_layouts():
    """Zoho's setup as the app expects it, with a few fields the app does not use."""
    return {
        "Accounts": [layout("71", field("Account_Name", True), field("Website"), field("Owner", True),
                            *map(field, ADDRESS))],
        "Contacts": [layout("72", field("First_Name"), field("Last_Name", True), field("Email"),
                            field("Phone"), field("Account_Name"), field("Lead_Source"))],
        "Deals": [layout("73", field("Deal_Name", True), field("Pipeline", True), field("Stage", True),
                         field("Account_Name"), field("Contact_Name"), field("Amount"), field("Lead_Source"))],
        "Tasks": [layout("74", field("Subject", True), field("Due_Date"), field("What_Id"),
                         field("Who_Id"))],
    }


def pipeline(name, *stages):
    # What Zoho shows on screen can differ from what it stores.
    return {"display_value": f"{name} (label)", "actual_value": name,
            "maps": [{"display_value": f"{stage} (label)", "actual_value": stage} for stage in stages]}


class FakeZoho:
    """Answers like Zoho. Records every request so tests can inspect it."""

    def __init__(self, org_type="developer", org_id=ORG_ID, api_domain=API):
        self.org_type, self.org_id, self.api_domain = org_type, org_id, api_domain
        self.requests = []
        self.tokens_issued = 0
        self.expire_next = 0       # answer 401 to the next N record calls
        self.refuse_next = None    # a Zoho error code for the next record call
        self.next_id = 1000
        self.down = False
        self.layouts = standard_layouts()
        self.pipelines = {"73": [pipeline(name, *stages) for name, stages in PIPELINES.items()]}
        self.accounts = []      # what a search can find
        self.contacts = []
        self.users = [zoho_user(901, "Rita Rep"), zoho_user(902, "Omar Owner")]
        self.users_per_page = 200
        self.refuse_users = None     # (HTTP status, Zoho error code) for the list of users
        self.refuse_search = None    # (HTTP status, Zoho error code) for a search
        self.refuse_settings = None  # (HTTP status, Zoho error code) for the setup questions

    def __call__(self, request):
        self.requests.append(request)
        if self.down:
            raise httpx2.ConnectError("connection refused for client-secret-XYZ", request=request)
        url = str(request.url)
        if url == f"{ACCOUNTS}/oauth/v2/token":
            return self.token(request)
        assert request.headers["Authorization"].startswith("Zoho-oauthtoken access-token-")
        if url == f"{API}/crm/v8/org":
            return httpx2.Response(200, json={"org": [{"id": self.org_id, "company_name": "Test Org",
                                                       "type": self.org_type}]})
        if request.url.path.startswith(SETTINGS):
            return self.settings(request)
        if request.url.path == "/crm/v8/users":
            return self.list_users(request)
        if request.url.path.endswith("/search"):
            return self.search(request)
        if self.expire_next:
            self.expire_next -= 1
            return httpx2.Response(401, json={"code": "INVALID_TOKEN", "status": "error"})
        if self.refuse_next:
            code, self.refuse_next = self.refuse_next, None
            return httpx2.Response(400, json={"data": [{"code": code, "status": "error",
                                                        "message": "bad", "details": {}}]})
        if request.method == "GET":
            module, record_id = request.url.path.removeprefix("/crm/v8/").split("/")
            records = {"Contacts": self.contacts, "Accounts": self.accounts}[module]
            found = [r for r in records if r["id"] == record_id]
            return httpx2.Response(200, json={"data": found}) if found else httpx2.Response(204)
        if request.url.path.startswith("/crm/v8/Contacts"):
            (sent,) = json.loads(request.content)["data"]
            if sent.get("Email") in [c["Email"] for c in self.contacts if c["Email"]]:
                return httpx2.Response(400, json={"data": [{
                    "code": "DUPLICATE_DATA", "status": "error", "message": "duplicate data",
                    "details": {"api_name": "Email", "id": "5559999"}}]})
        if request.url.path.startswith("/crm/v8/Deals"):
            refused = self.check_deal(request)
            if refused:
                return httpx2.Response(400, json={"data": [{"code": refused, "status": "error",
                                                            "message": "bad", "details": {}}]})
        self.next_id += 1
        action = "update" if request.method == "PUT" else "insert"
        return httpx2.Response(201 if request.method == "POST" else 200, json={"data": [{
            "code": "SUCCESS", "status": "success", "action": action, "message": "record added",
            "details": {"id": str(self.next_id), "Created_Time": "2026-12-05T10:00:00-05:00"},
        }]})

    def list_users(self, request):
        assert request.method == "GET"
        if self.refuse_users:
            status, code = self.refuse_users
            return httpx2.Response(status, json={"code": code, "status": "error"})
        query = dict(request.url.params)
        assert query["type"] == "ActiveConfirmedUsers"
        start = (int(query["page"]) - 1) * self.users_per_page
        page = self.users[start:start + self.users_per_page]
        more = len(self.users) > start + self.users_per_page
        return httpx2.Response(200, json={"users": page, "info": {"more_records": more}})

    def search(self, request):
        assert request.method == "GET"
        if self.refuse_search:
            status, code = self.refuse_search
            return httpx2.Response(status, json={"code": code, "status": "error"})
        query = dict(request.url.params)
        if request.url.path == "/crm/v8/Contacts/search":
            assert query["fields"] == "First_Name,Last_Name,Email,Phone,Account_Name"
            if "email" in query:
                assert "criteria" not in query  # Zoho would then ignore the email
                found = [c for c in self.contacts if (c["Email"] or "").lower() == query["email"].lower()]
            else:
                part, word = re.fullmatch(r"\((First_Name|Last_Name):equals:([^\W_]+)\)",
                                          query["criteria"]).groups()
                found = [c for c in self.contacts if word.lower() in (c[part] or "").lower()]
            return httpx2.Response(200, json={"data": found}) if found else httpx2.Response(204)
        assert request.url.path == "/crm/v8/Accounts/search"
        # Zoho: "When using the equals operator in the Search API, it behaves like contains".
        word = re.fullmatch(r"\(Account_Name:equals:([^\W_]+)\)", query["criteria"]).group(1)
        assert query["fields"] == "Account_Name,Shipping_City,Billing_City"
        found = [a for a in self.accounts if word.lower() in a["Account_Name"].lower()]
        return httpx2.Response(200, json={"data": found, "info": {}}) if found else httpx2.Response(204)

    def settings(self, request):
        assert request.method == "GET"  # the app only ever reads the setup
        if self.refuse_settings:
            status, code = self.refuse_settings
            return httpx2.Response(status, json={"code": code, "status": "error"})
        what, query = request.url.path.removeprefix(SETTINGS), dict(request.url.params)
        if what == "layouts":
            return httpx2.Response(200, json={"layouts": self.layouts[query["module"]]})
        assert what == "pipeline"
        found = self.pipelines.get(query["layout_id"])
        return httpx2.Response(200, json={"pipeline": found}) if found else httpx2.Response(204)

    @staticmethod
    def check_deal(request):
        """A new deal needs a pipeline, and a stage that belongs to it."""
        (deal,) = json.loads(request.content)["data"]
        if request.method == "POST" and not (deal.get("Pipeline") and deal.get("Stage")):
            return "MANDATORY_NOT_FOUND"
        if "Stage" in deal and deal["Stage"] not in PIPELINES.get(deal.get("Pipeline"), ()):
            return "INVALID_DATA"
        return None

    def token(self, request):
        form = dict(httpx2.QueryParams(request.content.decode()))
        if form.get("client_secret") != "client-secret-XYZ":
            return httpx2.Response(400, json={"error": "invalid_client"})
        if form["grant_type"] == "authorization_code":
            if form.get("code") != "1000.goodcode":
                return httpx2.Response(400, json={"error": "invalid_code"})
            return httpx2.Response(200, json={"access_token": "access-token-1",
                                              "refresh_token": "refresh-token-ABC",
                                              "api_domain": self.api_domain, "token_type": "Bearer",
                                              "expires_in": 3600})
        assert form["grant_type"] == "refresh_token" and form["refresh_token"] == "refresh-token-ABC"
        self.tokens_issued += 1
        return httpx2.Response(200, json={"access_token": f"access-token-{self.tokens_issued}",
                                          "api_domain": self.api_domain, "token_type": "Bearer",
                                          "expires_in": 3600})

    def record_calls(self):
        """(method, path, body) of every call that writes a record."""
        return [(r.method, r.url.path, json.loads(r.content)) for r in self.requests
                if r.method != "GET" and r.url.path.startswith("/crm/v8/") and r.url.path != "/crm/v8/org"
                and not r.url.path.startswith(SETTINGS) and not r.url.path.endswith("/search")]


def zoho_user(number, name, status="active"):
    return {"id": str(number), "full_name": name, "email": f"u{number}@test.example", "status": status,
            "confirm": True, "role": {"name": "Rep", "id": "1"}}


def make_client(zoho, allowed_org_id=ORG_ID, names=None, users=None):
    return ZohoCrm(client_id="client-id-1", client_secret="client-secret-XYZ",
                   refresh_token="refresh-token-ABC", allowed_org_id=allowed_org_id, names=names,
                   users={"sales_rep": "901", "owner": "902"} if users is None else users,
                   http=httpx2.Client(transport=httpx2.MockTransport(zoho)))


@pytest.fixture
def zoho():
    return FakeZoho()


@pytest.fixture
def crm(zoho):
    client = make_client(zoho)
    client.connect()
    yield client
    client.close()


# --- Connecting, and the org check -------------------------------------------------------------


def test_connect_checks_the_org_before_anything_else(zoho):
    client = make_client(zoho)

    org = client.connect()

    assert org == {"id": ORG_ID, "company_name": "Test Org", "type": "developer"}
    assert [str(r.url) for r in zoho.requests][:2] == [f"{ACCOUNTS}/oauth/v2/token", f"{API}/crm/v8/org"]
    assert all(r.url.path.startswith(SETTINGS) for r in zoho.requests[2:])
    assert zoho.record_calls() == []


def test_a_production_org_is_refused_even_if_its_id_is_allowed():
    zoho = FakeZoho(org_type="production")
    client = make_client(zoho)

    with pytest.raises(CrmError, match="production"):
        client.connect()
    with pytest.raises(CrmError, match="not connected"):
        client.save_account(Account("Bayside Packaging"))
    assert zoho.record_calls() == []


def test_a_different_org_is_refused():
    zoho = FakeZoho(org_id="60099999999")
    client = make_client(zoho)

    with pytest.raises(CrmError, match="60099999999"):
        client.connect()
    with pytest.raises(CrmError):
        client.save_account(Account("Bayside Packaging"))
    assert zoho.record_calls() == []


def test_nothing_is_sent_before_connect(zoho):
    client = make_client(zoho)
    with pytest.raises(CrmError, match="not connected"):
        client.create_task(Task("Call"))
    assert zoho.requests == []


@pytest.mark.parametrize("api_domain", [
    "http://www.zohoapis.com",            # not https
    "https://evil.example.com",           # not Zoho
    "https://www.zohoapis.com.evil.io",   # Zoho's name inside someone else's domain
    "https://zohoapis.com.attacker.net",
    "https://www.zohoapis.com/steal",     # a path
    "https://www.zohoapis.com:8443",      # another port
    "",
])
def test_a_token_is_never_sent_to_an_address_that_is_not_zoho(api_domain):
    zoho = FakeZoho(api_domain=api_domain)
    client = make_client(zoho)

    with pytest.raises(CrmError, match="Zoho's own servers"):
        client.connect()
    assert [str(r.url) for r in zoho.requests] == [f"{ACCOUNTS}/oauth/v2/token"]


def test_a_wrong_secret_is_reported_with_zohos_code_only():
    zoho = FakeZoho()
    client = ZohoCrm(client_id="client-id-1", client_secret="wrong-secret-999",
                     refresh_token="refresh-token-ABC", allowed_org_id=ORG_ID,
                     http=httpx2.Client(transport=httpx2.MockTransport(zoho)))
    with pytest.raises(CrmError) as caught:
        client.connect()
    assert "invalid_client" in str(caught.value)
    assert "wrong-secret-999" not in str(caught.value)


def test_secrets_never_appear_in_errors_or_in_the_client_itself(zoho):
    client = make_client(zoho)
    client.connect()
    zoho.down = True  # the error Zoho's library raises even mentions the secret
    with pytest.raises(CrmError) as caught:
        client.save_account(Account("Bayside Packaging"))

    shown = str(caught.value) + repr(caught.value) + repr(client)
    assert caught.value.__cause__ is None and caught.value.__suppress_context__
    for secret in SECRETS:
        assert secret not in shown


# --- The four actions --------------------------------------------------------------------------


def test_save_an_account(crm, zoho):
    account_id = crm.save_account(Account("Bayside Packaging"))

    assert account_id == "1001"
    (call,) = zoho.record_calls()
    assert call == ("POST", "/crm/v8/Accounts", {"data": [{"Account_Name": "Bayside Packaging"}]})
    assert zoho.requests[-1].headers["Authorization"] == "Zoho-oauthtoken access-token-1"


def test_update_a_record_by_its_id(crm, zoho):
    assert crm.save_account(Account("Bayside Packaging LLC"), existing_id="5551234") == "1001"
    assert zoho.record_calls() == [
        ("PUT", "/crm/v8/Accounts/5551234", {"data": [{"Account_Name": "Bayside Packaging LLC"}]})]


@pytest.mark.parametrize("bad_id", ["mock-12", "12; DROP", "", "../org"])
def test_an_id_that_is_not_a_zoho_id_is_refused(crm, zoho, bad_id):
    with pytest.raises(CrmError):
        crm.save_account(Account("Bayside Packaging"), existing_id=bad_id)
    assert zoho.record_calls() == []


def test_a_new_contact_is_created_never_upserted(crm, zoho):
    crm.save_contact(Contact("Priya Shah", email="priya@northgatefoods.example", phone="555-0142",
                             account_id="1001"))

    assert zoho.record_calls() == [("POST", "/crm/v8/Contacts", {
        "data": [{"First_Name": "Priya", "Last_Name": "Shah", "Email": "priya@northgatefoods.example",
                  "Phone": "555-0142", "Account_Name": {"id": "1001"}}],
    })]


def test_a_contact_without_an_email_is_inserted_and_one_word_is_the_last_name(crm, zoho):
    crm.save_contact(Contact("Dana"))
    assert zoho.record_calls() == [("POST", "/crm/v8/Contacts", {"data": [{"Last_Name": "Dana"}]})]


def test_save_a_deal(crm, zoho):
    crm.save_deal(Deal("Bayside Packaging - 2026-11-16", account_id="1001", contact_id="1002"))
    assert zoho.record_calls() == [("POST", "/crm/v8/Deals", {"data": [{
        "Deal_Name": "Bayside Packaging - 2026-11-16", "Pipeline": "Sales", "Stage": "New Deal",
        "Account_Name": {"id": "1001"}, "Contact_Name": {"id": "1002"}}]})]


def test_updating_a_deal_never_touches_its_pipeline_or_stage(crm, zoho):
    # A salesperson may have moved the deal on since the app created it.
    crm.save_deal(Deal("Bayside Packaging - 2026-11-16", account_id="1001", contact_id="1002"),
                  existing_id="5551234")
    assert zoho.record_calls() == [("PUT", "/crm/v8/Deals/5551234", {"data": [{
        "Deal_Name": "Bayside Packaging - 2026-11-16",
        "Account_Name": {"id": "1001"}, "Contact_Name": {"id": "1002"}}]})]


def test_create_a_task_linked_to_its_deal_and_contact(crm, zoho):
    crm.create_task(Task("Call her", due_date=date(2026, 11, 20), deal_id="1003", contact_id="1002"))
    assert zoho.record_calls() == [("POST", "/crm/v8/Tasks", {"data": [{
        "Subject": "Call her", "Due_Date": "2026-11-20", "What_Id": {"id": "1003"},
        "$se_module": "Deals", "Who_Id": {"id": "1002"}}]})]


def test_each_action_takes_only_its_own_kind_of_record(crm, zoho):
    for call in (lambda: crm.save_account(Contact("x")), lambda: crm.save_contact(Account("x")),
                 lambda: crm.save_deal({"name": "x"}), lambda: crm.create_task(Deal("x"))):
        with pytest.raises(TypeError):
            call()
    assert zoho.record_calls() == []


def test_the_app_writes_these_fields_and_no_others(crm, zoho):
    # Every record as full as it can be, new and updated. Zoho works out
    # amounts, costs, commissions and regions itself; the app must not.
    for existing_id in (None, "5551234"):
        crm.save_account(Account("A", "901", FULL), existing_id)
        crm.save_contact(Contact("Priya Shah", "p@x.example", "555-0142", "1001", "901"), existing_id)
        crm.save_deal(Deal("D", "1001", "1002", "Trade Show", "901"), existing_id)
    crm.create_task(Task("T", date(2026, 11, 20), "1003", "1002", "901"))

    sent = {}
    for _, path, body in zoho.record_calls():
        sent.setdefault(path.split("/")[3], set()).update(body["data"][0])
        assert "trigger" not in body  # left out, so Zoho runs its own rules as for any save
    assert sent == {
        "Accounts": {"Account_Name", "Owner", *ADDRESS},
        "Contacts": {"First_Name", "Last_Name", "Email", "Phone", "Account_Name", "Owner"},
        "Deals": {"Deal_Name", "Pipeline", "Stage", "Account_Name", "Contact_Name", "Lead_Source", "Owner"},
        "Tasks": {"Owner", "Subject", "Due_Date", "What_Id", "$se_module", "Who_Id"},
    }


# --- The file of Zoho names --------------------------------------------------------------------


def shipped_names():
    return json.loads(NAMES_PATH.read_text(encoding="utf-8"))


def write_names(tmp_path, names):
    path = tmp_path / "names.json"
    path.write_text(names if isinstance(names, str) else json.dumps(names), encoding="utf-8")
    return path


def test_a_new_name_in_the_file_is_the_name_sent(zoho, tmp_path):
    # Every name is changed, so one still written in the code would show here.
    renamed = shipped_names()
    renamed["new_deal"] = {"pipeline": "Rentals", "stage": "New Rental"}
    for module, fields in renamed["fields"].items():
        renamed["fields"][module] = {ours: f"X_{theirs}" for ours, theirs in fields.items()}
    # The fake Zoho reads these two by their usual names.
    renamed["fields"]["Deals"] |= {"pipeline": "Pipeline", "stage": "Stage"}
    ids = {"Accounts": "71", "Contacts": "72", "Deals": "73", "Tasks": "74"}
    zoho.layouts = {module: [layout(ids[module], *map(field, fields.values()))]
                    for module, fields in renamed["fields"].items()}
    zoho.layouts["Contacts"][0]["sections"][0]["fields"] += [field("Lead_Source")]
    client = make_client(zoho, names=load_zoho_names(write_names(tmp_path, renamed)))
    client.connect()

    client.save_account(Account("A", address={"shipping_code": "33431"}))
    client.save_contact(Contact("Priya Shah", "p@x.example", "555-0142", "1001"))
    client.save_deal(Deal("D", "1001", "1002", "Trade Show"))
    client.create_task(Task("T", date(2026, 11, 20), "1003", "1002"))

    account, contact, deal, task = [body for _, _, body in zoho.record_calls()]
    assert account["data"] == [{"X_Account_Name": "A", "X_Shipping_Code": "33431"}]
    assert contact == {"data": [{"X_First_Name": "Priya", "X_Last_Name": "Shah", "X_Email": "p@x.example",
                                 "X_Phone": "555-0142", "X_Account_Name": {"id": "1001"}}]}
    assert deal["data"] == [{"X_Deal_Name": "D", "Pipeline": "Rentals", "Stage": "New Rental",
                             "X_Account_Name": {"id": "1001"}, "X_Contact_Name": {"id": "1002"},
                             "X_Lead_Source": "Trade Show"}]
    assert task["data"] == [{"X_Subject": "T", "X_Due_Date": "2026-11-20", "X_What_Id": {"id": "1003"},
                             "$se_module": "Deals", "X_Who_Id": {"id": "1002"}}]


def test_two_spaces_inside_a_stage_name_are_kept(tmp_path):
    # Zoho compares the stored text exactly, so the app must not tidy it.
    names = shipped_names()
    names["new_deal"]["stage"] = "Ready  to Ship"
    assert load_zoho_names(write_names(tmp_path, names)).stage == "Ready  to Ship"


@pytest.mark.parametrize("field", [
    "Amount", "Unit_Price", "Grand_Total", "Discount", "Line_Tax", "Item_Cost", "Sales_Commission",
    "Net_Profit", "Dealer_Rebate", "GROSS", "Sales_Region",
])
def test_a_money_or_calculated_field_in_the_file_is_refused(tmp_path, field):
    names = shipped_names()
    names["fields"]["Deals"]["name"] = field
    with pytest.raises(ValueError, match=field):
        load_zoho_names(write_names(tmp_path, names))


def _without(section, key):
    def change(names):
        del (names[section] if section != "Deals" else names["fields"]["Deals"])[key]
    return change


def _with(value, *path):
    def change(names):
        for step in path[:-1]:
            names = names[step]
        names[path[-1]] = value
    return change


@pytest.mark.parametrize("change", [
    _without("new_deal", "pipeline"),
    _without("new_deal", "stage"),
    _without("fields", "Tasks"),
    _without("Deals", "account"),
    _with("Note", "fields", "Deals", "note"),       # a field the app does not know
    _with({"name": "Name"}, "fields", "Quotes"),    # a module the app does not write
    _with({}, "extra"),
    _with("", "new_deal", "stage"),
    _with("  ", "new_deal", "pipeline"),
    _with(" New Deal", "new_deal", "stage"),
    _with(None, "fields", "Deals", "name"),
    _with(["Deal_Name"], "fields", "Deals", "name"),
    _with("Stage", "fields", "Deals", "name"),      # two of our values in one Zoho field
    _with("Deal Name", "fields", "Deals", "name"),  # a label, not the name Zoho's API uses
    _with("Sales", "new_deal"),
    _with({}, "read_only"),
    _with({"Accounts": {"shipping_city": "Shipping_City"}, "Contacts": {"lead_source": "Lead_Source"}}, "read_only"),
    _with("Total_Cost", "fields", "Accounts", "billing_city"),
    _with({"name": "Account_Name"}, "fields", "Accounts"),  # no address
    _with({}, "read_only", "Contacts"),
    _with([], "fields"),
])
def test_a_names_file_with_a_mistake_is_refused(tmp_path, change):
    names = shipped_names()
    change(names)
    with pytest.raises(ValueError, match="names.json"):
        load_zoho_names(write_names(tmp_path, names))


@pytest.mark.parametrize("text", ["", "{", "[]", "null"])
def test_a_names_file_that_cannot_be_read_is_refused(tmp_path, text):
    with pytest.raises(ValueError, match="names.json"):
        load_zoho_names(write_names(tmp_path, text))
    with pytest.raises(ValueError, match="missing.json"):
        load_zoho_names(tmp_path / "missing.json")


# --- The check of Zoho's setup, before every write ----------------------------------------------


def refused_setup(zoho, names=None):
    """Connect to a Zoho whose setup changed. Returns the message."""
    client = make_client(zoho, names=names)
    with pytest.raises(CrmSetupError) as caught:
        client.connect()
    with pytest.raises(CrmError, match="not connected"):  # and nothing can be sent afterwards
        client.save_account(Account("Bayside Packaging"))
    assert zoho.record_calls() == []
    for secret in SECRETS:
        assert secret not in str(caught.value)
    return str(caught.value)


def drop_field(zoho, module, name):
    section = zoho.layouts[module][0]["sections"][0]
    section["fields"] = [f for f in section["fields"] if f["api_name"] != name]


def add_field(zoho, module, new):
    zoho.layouts[module][0]["sections"][0]["fields"].append(new)


def test_a_setup_that_matches_is_accepted_and_only_read(zoho):
    make_client(zoho).connect()
    asked = [(r.method, r.url.path.removeprefix(SETTINGS), dict(r.url.params)) for r in zoho.requests[2:]]
    assert asked == [("GET", "layouts", {"module": m}) for m in ("Accounts", "Contacts", "Deals", "Tasks")] + [
        ("GET", "pipeline", {"layout_id": "73"})]


def test_a_renamed_stage_stops_the_write(zoho):
    zoho.pipelines["73"][0] = pipeline("Sales", "Brand New Deal", "Won")
    assert refused_setup(zoho) == "Zoho no longer has the stage 'New Deal' in the pipeline 'Sales'"


def test_a_stage_that_is_only_in_another_pipeline_stops_the_write(zoho):
    zoho.pipelines["73"] = [pipeline("Sales", "Won"), pipeline("Rentals", "New Deal")]
    assert "no longer has the stage 'New Deal' in the pipeline 'Sales'" in refused_setup(zoho)


@pytest.mark.parametrize("pipelines", [[pipeline("Sales 2027", "New Deal")], []])
def test_a_missing_pipeline_stops_the_write(zoho, pipelines):
    zoho.pipelines["73"] = pipelines
    assert refused_setup(zoho) == "Zoho no longer has the pipeline 'Sales'"


def test_the_stored_name_counts_not_the_label_on_screen(zoho):
    zoho.pipelines["73"] = [{"display_value": "Sales", "actual_value": "Sales Old",
                             "maps": [{"display_value": "New Deal", "actual_value": "New Deal"}]}]
    assert "pipeline 'Sales'" in refused_setup(zoho)
    zoho.pipelines["73"] = [{"display_value": "x", "actual_value": "Sales",
                             "maps": [{"display_value": "New Deal", "actual_value": "Old Deal"}]}]
    assert "stage 'New Deal'" in refused_setup(zoho)


@pytest.mark.parametrize("module, name", [(module, name) for module, fields in
                                          json.loads(NAMES_PATH.read_text())["fields"].items()
                                          for name in fields.values()])
def test_any_missing_field_stops_the_write(zoho, module, name):
    drop_field(zoho, module, name)
    assert refused_setup(zoho) == f"Zoho no longer has the field {name} on {module}"


@pytest.mark.parametrize("name", ADDRESS)
def test_a_missing_address_field_stops_the_write_too(zoho, name):
    drop_field(zoho, "Accounts", name)
    assert refused_setup(zoho) == f"Zoho no longer has the field {name} on Accounts"


def test_an_address_field_may_not_be_required(zoho):  # he may not have the address yet
    drop_field(zoho, "Accounts", "Billing_City")
    add_field(zoho, "Accounts", field("Billing_City", True))
    assert "requires Billing_City on Accounts" in refused_setup(zoho)


def test_a_field_moved_to_the_unused_section_counts_as_missing(zoho):
    drop_field(zoho, "Contacts", "Phone")
    zoho.layouts["Contacts"][0]["sections"].append({"type": "unused", "fields": [field("Phone")]})
    assert "Phone on Contacts" in refused_setup(zoho)


@pytest.mark.parametrize("new", [field("Lead_Source", True),
                                 field("Lead_Source", False) | {"system_mandatory": True}])
def test_a_new_required_field_stops_the_write(zoho, new):
    add_field(zoho, "Deals", new)
    assert refused_setup(zoho) == "Zoho now requires Lead_Source on Deals, which the app does not always fill in"


@pytest.mark.parametrize("module, name", [("Contacts", "Email"), ("Contacts", "Phone"),
                                          ("Contacts", "First_Name"), ("Tasks", "Due_Date"),
                                          ("Tasks", "What_Id")])
def test_a_field_some_notes_leave_blank_may_not_be_required(zoho, module, name):
    # Otherwise Zoho would refuse that record after the first ones were saved.
    drop_field(zoho, module, name)
    add_field(zoho, module, field(name, True))
    assert f"requires {name} on {module}" in refused_setup(zoho)


@pytest.mark.parametrize("module, name", [("Contacts", "Account_Name"), ("Deals", "Account_Name"),
                                          ("Deals", "Contact_Name"), ("Tasks", "Who_Id")])
def test_a_field_the_app_always_fills_in_may_be_required(zoho, module, name):
    drop_field(zoho, module, name)
    add_field(zoho, module, field(name, True))
    make_client(zoho).connect()


def test_a_required_field_that_only_zoho_can_fill_in_is_no_problem(zoho):
    add_field(zoho, "Deals", field("Deal_Number", True, operation_type={"api_create": False}))
    make_client(zoho).connect()
    add_field(zoho, "Deals", field("Reason", True, operation_type={"api_create": True}))
    assert "requires Reason on Deals" in refused_setup(zoho)


def test_every_active_layout_is_checked_and_named(zoho):
    # Zoho's documentation does not say which layout a record from the app gets.
    zoho.layouts["Deals"].append(layout("99", field("Deal_Name"), field("Pipeline"), field("Stage"),
                                        field("Account_Name"), name="Leasing"))
    zoho.pipelines["99"] = [pipeline("Sales", "Start")]
    message = refused_setup(zoho)
    assert "the field Contact_Name on Deals (layout 'Leasing')" in message
    assert "the stage 'New Deal' in the pipeline 'Sales' (layout 'Leasing')" in message
    assert "Standard" not in message

    zoho.layouts["Deals"][1]["status"] = "inactive"
    make_client(zoho).connect()


def test_every_problem_is_listed_at_once(zoho):
    drop_field(zoho, "Tasks", "Who_Id")
    drop_field(zoho, "Contacts", "Email")
    zoho.pipelines["73"] = [pipeline("Sales", "Won")]
    assert refused_setup(zoho).count("; ") == 2


@pytest.mark.parametrize("status, code", [(401, "OAUTH_SCOPE_MISMATCH"), (403, "NO_PERMISSION")])
def test_a_token_that_may_not_read_the_setup_says_what_to_do(zoho, status, code):
    zoho.refuse_settings = (status, code)
    message = refused_setup(zoho)
    assert "scripts/zoho_connect.py" in message and code in message


def setup_script():
    path = NAMES_PATH.parents[2] / "scripts" / "zoho_connect.py"
    spec = importlib.util.spec_from_file_location("zoho_connect", path)
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    return script


def test_the_setup_script_asks_for_what_the_check_needs():
    scopes = setup_script().SCOPES.split(",")
    assert {"ZohoCRM.settings.layouts.READ", "ZohoCRM.settings.pipeline.READ",
            "ZohoSearch.securesearch.READ", "ZohoCRM.users.READ"} <= set(scopes)
    # Outside the four kinds of record it writes, the app may only read.
    assert all(s.endswith(".READ") for s in scopes if not s.startswith("ZohoCRM.modules."))
    assert not any("DELETE" in s or s.endswith(".ALL") for s in scopes)


@pytest.mark.parametrize("answer", [
    httpx2.Response(500, text="<html>oops</html>"), httpx2.Response(200, json=[]),
    httpx2.Response(200, json={"layouts": []}), httpx2.Response(200, json={"layouts": [{"id": "1"}]}),
    httpx2.Response(200, json={"layouts": "x"}), httpx2.Response(204),
])
def test_a_setup_that_cannot_be_read_stops_the_write(zoho, answer):
    def odd(request):
        return answer if SETTINGS in str(request.url) else zoho(request)
    client = ZohoCrm(client_id="c", client_secret="client-secret-XYZ", refresh_token="refresh-token-ABC",
                     allowed_org_id=ORG_ID, http=httpx2.Client(transport=httpx2.MockTransport(odd)))
    with pytest.raises(CrmSetupError, match="could not read"):
        client.connect()
    with pytest.raises(CrmError, match="not connected"):
        client.save_account(Account("x"))


def test_an_error_from_zoho_during_the_check_is_never_taken_as_an_answer(zoho):
    def failing(request):  # an error status, though the body looks right
        answer = zoho(request)
        return httpx2.Response(500, json=answer.json()) if SETTINGS in str(request.url) else answer
    client = ZohoCrm(client_id="c", client_secret="client-secret-XYZ", refresh_token="refresh-token-ABC",
                     allowed_org_id=ORG_ID, http=httpx2.Client(transport=httpx2.MockTransport(failing)))
    with pytest.raises(CrmSetupError, match="HTTP 500"):
        client.connect()


def test_an_unreachable_zoho_during_the_check_is_an_error_without_secrets(zoho):
    def drops(request):
        if SETTINGS in str(request.url):
            raise httpx2.ConnectError("refused for access-token-1", request=request)
        return zoho(request)
    client = ZohoCrm(client_id="c", client_secret="client-secret-XYZ", refresh_token="refresh-token-ABC",
                     allowed_org_id=ORG_ID, http=httpx2.Client(transport=httpx2.MockTransport(drops)))
    with pytest.raises(CrmError) as caught:
        client.connect()
    assert "access-token-1" not in str(caught.value) and caught.value.__suppress_context__


# --- Finding an account -------------------------------------------------------------------------


def zoho_account(number, name, shipping=None, billing=None):
    return {"id": str(number), "Account_Name": name, "Shipping_City": shipping, "Billing_City": billing}


def test_find_accounts_shows_name_and_city_closest_first(crm, zoho):
    zoho.accounts = [
        zoho_account(501, "Harbor Packaging", "Tampa"),
        zoho_account(502, "Bayside Packaging", "Boca Raton", "Miami"),   # the site, not the head office
        zoho_account(503, "Bayside Packaging", None, "Jupiter"),
        zoho_account(504, "Northgate Foods"),
    ]
    assert crm.find_accounts("Bayside Packaging LLC") == (
        AccountMatch("502", "Bayside Packaging", "Boca Raton"),
        AccountMatch("503", "Bayside Packaging", "Jupiter"),
        AccountMatch("501", "Harbor Packaging", "Tampa"),
    )
    assert zoho.record_calls() == []  # a search saves nothing


def test_nothing_found_is_an_empty_answer(crm):
    assert crm.find_accounts("Bayside") == ()


def test_a_name_cannot_change_the_search_itself(crm, zoho):
    # The fake refuses any search that is not one plain word.
    zoho.accounts = [zoho_account(501, "Bayside Packaging")]
    assert len(crm.find_accounts("Bayside)or(Account_Name:not_equal:x")) == 1
    asked = [dict(r.url.params)["criteria"] for r in zoho.requests if r.url.path.endswith("/search")]
    assert asked[0] == "(Account_Name:equals:bayside)" and len(asked) <= 4


def test_a_search_before_connect_asks_nothing(zoho):
    with pytest.raises(CrmError, match="not connected"):
        make_client(zoho).find_accounts("Bayside")
    assert zoho.requests == []


@pytest.mark.parametrize("status, code", [(401, "OAUTH_SCOPE_MISMATCH"), (403, "NO_PERMISSION")])
def test_a_token_that_may_not_search_says_what_to_do(crm, zoho, status, code):
    zoho.refuse_search = (status, code)
    with pytest.raises(CrmSetupError, match="scripts/zoho_connect.py") as caught:
        crm.find_accounts("Bayside")
    assert code in str(caught.value)


@pytest.mark.parametrize("status", [400, 500])
def test_a_failed_search_is_never_taken_as_nothing_found(crm, zoho, status):
    # "Nothing found" would lead straight to a duplicate customer.
    zoho.refuse_search = (status, "INTERNAL_ERROR")
    with pytest.raises(CrmError, match=f"HTTP {status}"):
        crm.find_accounts("Bayside")


@pytest.mark.parametrize("account", [{}, {"id": 501, "Account_Name": "Bayside"},
                                     {"id": "x1", "Account_Name": "Bayside"},
                                     {"id": "501", "Account_Name": None}])
def test_an_unreadable_search_answer_is_an_error(zoho, account):
    def odd(request):
        if str(request.url.path).endswith("/search"):
            return httpx2.Response(200, json={"data": [account]})
        return zoho(request)
    client = ZohoCrm(client_id="c", client_secret="client-secret-XYZ", refresh_token="refresh-token-ABC",
                     allowed_org_id=ORG_ID, http=httpx2.Client(transport=httpx2.MockTransport(odd)))
    client.connect()
    with pytest.raises(CrmError, match="unreadable"):
        client.find_accounts("Bayside")


# --- Finding a contact, and never overwriting one ------------------------------------------------


def zoho_contact(number, first, last, email=None, phone=None, company=None, lead_source=None):
    return {"id": str(number), "First_Name": first, "Last_Name": last, "Email": email, "Phone": phone,
            "Account_Name": company and {"id": str(company[0]), "name": company[1]},
            "Lead_Source": lead_source}


def test_find_contacts_same_email_first_then_people_at_the_customer(crm, zoho):
    zoho.contacts = [
        zoho_contact(601, "Dana", "Abbott", company=(502, "Harbor Foods")),
        zoho_contact(602, "Dana", "Reyes", None, "555-0100", (501, "Bayside Packaging")),
        zoho_contact(603, None, "Ito", "DANA@bayside.example", company=(502, "Harbor Foods")),
        zoho_contact(604, "Sam", "Lee"),
    ]
    assert crm.find_contacts("Dana", "dana@bayside.example", "501") == (
        ContactMatch("603", "Ito", "Harbor Foods", "502", "DANA@bayside.example", None),
        ContactMatch("602", "Dana Reyes", "Bayside Packaging", "501", None, "555-0100"),
        ContactMatch("601", "Dana Abbott", "Harbor Foods", "502", None, None),
    )
    assert zoho.record_calls() == []  # a search saves nothing


def test_contacts_are_found_by_last_name_too(crm, zoho):
    zoho.contacts = [zoho_contact(601, "Dana", "Reyes"), zoho_contact(602, None, "Ito")]
    assert [p.id for p in crm.find_contacts("Mr. Ito", None, None)] == ["602"]
    assert [p.id for p in crm.find_contacts("reyes", None, None)] == ["601"]


@pytest.mark.parametrize("email", [None, "not an email", "a@b c", "@", "x@y&criteria=(Email:equals:z) "])
def test_text_that_is_not_an_email_is_not_searched_as_one(crm, zoho, email):
    zoho.contacts = [zoho_contact(601, "Dana", "Reyes")]
    assert [p.id for p in crm.find_contacts("Dana)or(x", email, None)] == ["601"]
    assert not any("email" in dict(r.url.params) for r in zoho.requests if r.url.path.endswith("/search"))


@pytest.mark.parametrize("status", [400, 500])
def test_a_failed_contact_search_is_never_taken_as_nobody_found(crm, zoho, status):
    zoho.refuse_search = (status, "INTERNAL_ERROR")
    with pytest.raises(CrmError, match=f"HTTP {status}"):
        crm.find_contacts("Dana", None, None)


def test_an_unreadable_contact_in_a_search_is_an_error(crm, zoho):
    for change in ({"id": "x"}, {"Last_Name": None}, {"Last_Name": " "}, {"Account_Name": "Bayside"}):
        zoho.contacts = [zoho_contact(601, "Dana", "Reyes") | change]
        with pytest.raises(CrmError, match="unreadable"):
            crm.find_contacts("Dana", None, None)


def test_fill_contact_sends_only_what_zoho_has_empty(crm, zoho):
    zoho.contacts = [zoho_contact(601, "Dana", "Reyes", "dana@bayside.example", "  ", lead_source="Trade Show")]
    assert crm.fill_contact("601", "other@bayside.example", "555-0199") == FilledContact(("phone",), "Trade Show")
    assert zoho.record_calls() == [("PUT", "/crm/v8/Contacts/601", {"data": [{"Phone": "555-0199"}]})]


def test_fill_contact_with_nothing_to_add_sends_nothing(crm, zoho):
    zoho.contacts = [zoho_contact(601, "Dana", "Reyes", "dana@bayside.example", "555-0100")]
    assert crm.fill_contact("601", "other@bayside.example", "555-0199") == FilledContact((), None)
    assert crm.fill_contact("601", None, None) == FilledContact((), None)
    assert zoho.record_calls() == []


@pytest.mark.parametrize("hidden", ["Email", "Phone", "Lead_Source"])
def test_a_field_zoho_does_not_show_is_never_taken_as_empty(crm, zoho, hidden):
    contact = zoho_contact(601, "Dana", "Reyes")
    del contact[hidden]
    zoho.contacts = [contact]
    with pytest.raises(CrmError, match="unreadable"):
        crm.fill_contact("601", "dana@bayside.example", "555-0199")
    assert zoho.record_calls() == []


def test_an_answer_about_someone_else_is_not_used(crm, zoho, monkeypatch):
    monkeypatch.setattr(crm, "_read", lambda *a: {"data": [zoho_contact(602, "Sam", "Lee")]})
    with pytest.raises(CrmError, match="unreadable"):
        crm.fill_contact("601", None, "555-0199")
    assert zoho.record_calls() == []


@pytest.mark.parametrize("contact_id", ["601", "mock-1", "", "../org", None])
def test_filling_in_a_contact_that_is_not_there_is_an_error(crm, zoho, contact_id):
    with pytest.raises(CrmError) as caught:
        crm.fill_contact(contact_id, None, "555-0199")
    assert zoho.record_calls() == [] and not isinstance(caught.value, CrmSetupError)


def test_a_contact_that_cannot_be_read_does_not_claim_nothing_was_saved(crm, zoho, monkeypatch):
    # The page adds "Nothing was saved" to a setup error, but by now the
    # account may be saved.
    monkeypatch.setattr(crm, "_read", lambda *a: (_ for _ in ()).throw(CrmSetupError("may not read")))
    with pytest.raises(CrmError) as caught:
        crm.fill_contact("601", None, "555-0199")
    assert not isinstance(caught.value, CrmSetupError)


def test_filling_in_someone_elses_email_is_refused(crm, zoho):
    zoho.contacts = [zoho_contact(601, "Dana", "Reyes"), zoho_contact(602, "Sam", "Lee", "sam@bayside.example")]
    with pytest.raises(DuplicateContact):
        crm.fill_contact("601", "sam@bayside.example", None)


def test_contacts_before_connect_ask_nothing(zoho):
    for call in (lambda c: c.find_contacts("Dana", None, None), lambda c: c.fill_contact("601", None, "5")):
        with pytest.raises(CrmError, match="not connected"):
            call(make_client(zoho))
    assert zoho.requests == []


def test_only_a_new_deal_gets_a_lead_source(crm, zoho):
    crm.save_deal(Deal("D", lead_source="Trade Show"))
    crm.save_deal(Deal("D", lead_source="Trade Show"), existing_id="5551234")
    crm.save_deal(Deal("D"))
    assert ["Lead_Source" in body["data"][0] for _, _, body in zoho.record_calls()] == [True, False, False]


# --- The addresses -------------------------------------------------------------------------------


FULL = {name.lower(): f"some {name}" for name in ADDRESS}


def zoho_address(number, **has):
    return {"id": str(number), "Account_Name": "Bayside", **dict.fromkeys(ADDRESS), **has}


def test_an_address_is_sent_only_when_an_account_is_created(crm, zoho):
    crm.save_account(Account("A", address=FULL))
    crm.save_account(Account("A", address=FULL), "5551234")
    created, updated = [body["data"][0] for _, _, body in zoho.record_calls()]
    assert created == {"Account_Name": "A"} | {name: f"some {name}" for name in ADDRESS}
    assert updated == {"Account_Name": "A"}


def test_read_address_changes_nothing(crm, zoho):
    zoho.accounts = [zoho_address(501, Billing_City="Tampa", Shipping_Street="")]
    assert crm.read_address("501") == dict.fromkeys(FULL) | {"billing_city": "Tampa"}
    assert zoho.record_calls() == []


def test_fill_account_sends_only_the_empty_parts(crm, zoho):
    zoho.accounts = [zoho_address(501, Billing_City="Tampa", Billing_State="FL", Billing_Code=" ")]
    done = crm.fill_account("501", {"billing_city": "Miami", "billing_state": "FL", "billing_code": "33602"})
    assert done == FilledAccount(filled=("billing_code",), kept=("billing_city",))
    assert zoho.record_calls() == [("PUT", "/crm/v8/Accounts/501", {"data": [{"Billing_Code": "33602"}]})]


def test_fill_account_with_nothing_empty_sends_nothing(crm, zoho):
    zoho.accounts = [zoho_address(501, Billing_City="Tampa")]
    assert crm.fill_account("501", {"billing_city": "Tampa"}) == FilledAccount((), ())
    assert zoho.record_calls() == []


def test_a_hidden_or_odd_address_is_never_taken_as_empty(crm, zoho):
    hidden = zoho_address(501)
    del hidden["Shipping_State"]
    for answer in (hidden, zoho_address(501, Billing_City=5), zoho_address(502) | {"id": 501}):
        zoho.accounts = [answer]
        with pytest.raises(CrmError):
            crm.read_address("501")
        with pytest.raises(CrmError):
            crm.fill_account("501", FULL)
    assert zoho.record_calls() == []


def test_an_answer_about_another_customer_is_refused(zoho):
    def mixed_up(request):
        if request.method == "GET" and request.url.path == "/crm/v8/Accounts/501":
            return httpx2.Response(200, json={"data": [zoho_address(502, Billing_City="Tampa")]})
        return zoho(request)
    client = make_client(mixed_up)
    client.connect()
    with pytest.raises(CrmError, match="unreadable"):
        client.read_address("501")


@pytest.mark.parametrize("account_id", ["mock-1", "", None, "501/../502", 501])
def test_an_address_needs_a_real_account_id(crm, zoho, account_id):
    before = len(zoho.requests)
    with pytest.raises(CrmError, match="not a Zoho record id"):
        crm.read_address(account_id)
    with pytest.raises(CrmError, match="not a Zoho record id"):
        crm.fill_account(account_id, FULL)
    assert len(zoho.requests) == before


def test_addresses_need_a_connection(zoho):
    for attempt in (lambda c: c.read_address("501"), lambda c: c.fill_account("501", FULL)):
        with pytest.raises(CrmError, match="not connected"):
            attempt(make_client(zoho))
    assert zoho.requests == []


# --- The owner of what the app creates -----------------------------------------------------------


def test_each_app_user_is_matched_to_a_zoho_user(crm):
    assert (crm.find_owner("sales_rep"), crm.find_owner("owner")) == ("901", "902")


@pytest.mark.parametrize("users", [{}, {"owner": "902"}, {"sales_rep": ""}])
def test_an_app_user_with_no_match_is_a_setup_problem(zoho, users):
    client = make_client(zoho, users=users)
    client.connect()
    with pytest.raises(CrmSetupError, match="no Zoho user is set for sales_rep.*zoho_connect.py"):
        client.find_owner("sales_rep")


@pytest.mark.parametrize("left", [[], [zoho_user(902, "Omar Owner")], [zoho_user(901, "Rita Rep", "inactive")]])
def test_a_zoho_user_who_is_not_active_is_a_setup_problem(crm, zoho, left):
    zoho.users = left
    with pytest.raises(CrmSetupError, match="the Zoho user set for sales_rep is not active") as caught:
        crm.find_owner("sales_rep")
    assert "901" not in str(caught.value) and "Rita" not in str(caught.value)


def test_a_user_on_a_later_page_is_found(crm, zoho):
    zoho.users = [zoho_user(n, "Someone") for n in range(100, 105)] + zoho.users
    zoho.users_per_page = 2
    assert crm.find_owner("owner") == "902"


@pytest.mark.parametrize("status, code", [(401, "OAUTH_SCOPE_MISMATCH"), (403, "NO_PERMISSION")])
def test_a_missing_permission_to_read_users_says_what_to_do(crm, zoho, status, code):
    zoho.refuse_users = (status, code)
    with pytest.raises(CrmSetupError, match="scripts/zoho_connect.py"):
        crm.find_owner("sales_rep")


def test_an_unreadable_list_of_users_is_an_error(crm, zoho):
    for bad in ({"full_name": "No id"}, zoho_user("x", "Rita"), "Rita"):
        zoho.users = [bad]
        with pytest.raises(CrmError, match="unreadable"):
            crm.find_owner("sales_rep")


def test_the_owner_is_sent_only_when_a_record_is_created(crm, zoho):
    for existing_id in (None, "5551234"):
        crm.save_account(Account("A", "901"), existing_id)
        crm.save_contact(Contact("Dana", owner_id="901"), existing_id)
        crm.save_deal(Deal("D", owner_id="901"), existing_id)
    crm.create_task(Task("T", owner_id="901"))
    calls = zoho.record_calls()
    assert [body["data"][0].get("Owner") for method, _, body in calls if method == "POST"] == [{"id": "901"}] * 4
    assert not any("Owner" in body["data"][0] for method, _, body in calls if method == "PUT")


def test_finding_the_owner_needs_a_connection(zoho):
    with pytest.raises(CrmError, match="not connected"):
        make_client(zoho).find_owner("sales_rep")
    assert zoho.requests == []


def test_list_users_for_the_setup_script(zoho):
    zoho.users.append(zoho_user(903, "Gone", "inactive"))
    http = httpx2.Client(transport=httpx2.MockTransport(zoho))
    assert list_users(API, "access-token-1", http) == (
        ZohoUser("901", "Rita Rep", "u901@test.example"), ZohoUser("902", "Omar Owner", "u902@test.example"))
    with pytest.raises(CrmError, match="Zoho's own servers"):
        list_users("https://evil.example.com", "access-token-1", http)


def test_the_setup_script_asks_who_each_app_user_is(capsys):
    script = setup_script()
    users = (ZohoUser("901", "Rita Rep", "r@test.example"), ZohoUser("902", "Omar Owner", "o@test.example"))
    answers = iter(["0", "3", "x", "2", ""])  # three answers that are not on the list, then Omar, then nobody
    chosen = script.choose_users(users, ask=lambda prompt: next(answers))
    # Nobody is saved as blank, so a match from an earlier run does not stay.
    assert chosen == {"ZOHO_USER_SALES_REP": "902", "ZOHO_USER_OWNER": ""}
    assert "Rita Rep" in capsys.readouterr().out


def test_the_settings_say_who_each_app_user_is(monkeypatch, tmp_path, zoho):
    real_client = httpx2.Client
    monkeypatch.setattr(httpx2, "Client", lambda **kw: real_client(transport=httpx2.MockTransport(zoho)))
    env = {"ZOHO_MODE": "live", "ZOHO_CLIENT_ID": "c", "ZOHO_CLIENT_SECRET": "client-secret-XYZ",
           "ZOHO_REFRESH_TOKEN": "refresh-token-ABC", "ZOHO_ALLOWED_ORG_ID": ORG_ID,
           "ZOHO_USER_SALES_REP": "902", "ZOHO_USER_OWNER": ""}
    with get_crm(env, tmp_path / "x.db") as client:
        assert client.find_owner("sales_rep") == "902"
        with pytest.raises(CrmSetupError, match="no Zoho user is set for owner"):
            client.find_owner("owner")


# --- When Zoho says no -------------------------------------------------------------------------


def test_an_expired_token_is_refreshed_once(crm, zoho):
    zoho.expire_next = 1
    assert crm.save_account(Account("Bayside Packaging")) == "1001"
    assert zoho.tokens_issued == 2
    assert zoho.requests[-1].headers["Authorization"] == "Zoho-oauthtoken access-token-2"


def test_a_token_that_stays_refused_is_an_error(crm, zoho):
    zoho.expire_next = 2
    with pytest.raises(CrmError, match="INVALID_TOKEN"):
        crm.save_account(Account("Bayside Packaging"))


def test_a_refused_record_is_an_error_with_zohos_code(crm, zoho):
    zoho.refuse_next = "MANDATORY_NOT_FOUND"
    with pytest.raises(CrmError, match="MANDATORY_NOT_FOUND"):
        crm.save_deal(Deal("Deal"))


def test_an_unreadable_answer_is_an_error(zoho):
    def broken(request):
        if "oauth" in str(request.url) or str(request.url).endswith("/org") or SETTINGS in str(request.url):
            return zoho(request)
        return httpx2.Response(500, text="<html>oops</html>")
    client = ZohoCrm(client_id="c", client_secret="client-secret-XYZ", refresh_token="refresh-token-ABC",
                     allowed_org_id=ORG_ID, http=httpx2.Client(transport=httpx2.MockTransport(broken)))
    client.connect()
    with pytest.raises(CrmError, match="unreadable"):
        client.save_account(Account("x"))


# --- The one-time setup helpers ----------------------------------------------------------------


def test_exchange_code_returns_the_tokens_and_the_api_address(zoho):
    http = httpx2.Client(transport=httpx2.MockTransport(zoho))
    tokens = exchange_code("1000.goodcode", client_id="client-id-1", client_secret="client-secret-XYZ",
                           http=http)
    assert tokens == {"refresh_token": "refresh-token-ABC", "access_token": "access-token-1",
                      "api_domain": API}
    form = dict(httpx2.QueryParams(zoho.requests[0].content.decode()))
    assert form["grant_type"] == "authorization_code" and form["code"] == "1000.goodcode"


def test_an_expired_code_is_reported(zoho):
    http = httpx2.Client(transport=httpx2.MockTransport(zoho))
    with pytest.raises(CrmError, match="invalid_code"):
        exchange_code("1000.oldcode", client_id="c", client_secret="client-secret-XYZ", http=http)


def test_describe_org(zoho):
    http = httpx2.Client(transport=httpx2.MockTransport(zoho))
    assert describe_org(API, "access-token-1", http) == {
        "id": ORG_ID, "company_name": "Test Org", "type": "developer"}


def test_get_crm_in_live_mode_connects_and_checks_the_org(monkeypatch, tmp_path):
    zoho = FakeZoho(org_id="60099999999")
    real_client = httpx2.Client
    monkeypatch.setattr(httpx2, "Client", lambda **kw: real_client(transport=httpx2.MockTransport(zoho)))
    env = {"ZOHO_MODE": "live", "ZOHO_CLIENT_ID": "c", "ZOHO_CLIENT_SECRET": "client-secret-XYZ",
           "ZOHO_REFRESH_TOKEN": "refresh-token-ABC", "ZOHO_ALLOWED_ORG_ID": ORG_ID}

    with pytest.raises(CrmError, match="not the org named"):
        get_crm(env, tmp_path / "x.db")

    zoho.org_id = ORG_ID
    client = get_crm(env, tmp_path / "x.db")
    assert isinstance(client, ZohoCrm) and client.org["id"] == ORG_ID
    client.close()


# --- The writer, end to end, against the fake Zoho ---------------------------------------------


def test_the_writer_sends_a_reviewed_note_to_zoho_once(crm, zoho, tmp_path):
    products = {"ARM-6KG": "Collaborative arm 6-axis 6 kg payload"}
    note_text = "Met Priya Shah at Northgate Foods. They want 2 ARM-6KG. Call her Friday."
    answer = json.dumps({
        "account": {"name": {"value": "Northgate Foods", "quote": "Northgate Foods", "kind": "observed"}},
        "contact": {"name": {"value": "Priya Shah", "quote": "Priya Shah", "kind": "observed"},
                    "email": None, "phone": None},
        "items": [{"product_id": "ARM-6KG", "quantity": 2, "quote": "2 ARM-6KG", "kind": "customer_stated"}],
        "commitments": [],
        "task": {"subject": {"value": "Call her Friday", "quote": "Call her Friday", "kind": "observed"},
                 "due": None},
    })
    db = tmp_path / "app.db"
    with AuditLog(db) as audit:
        policy = PolicyEngine(audit, POLICY_TABLE)
        with CandidateStore(db, policy=policy, audit=audit, product_names=products) as store, \
                Writer(db, store=store, crm=crm, policy=policy, audit=audit) as writer:
            note = store.submit_note(note_text, "sales_rep")
            store.save_extraction(note.id, check_model_output(note_text, answer, products))
            store.confirm_all(note.id, "sales_rep")
            for c in store.candidates(note.id):
                if c.state == "pending":
                    store.confirm(c.id, "sales_rep")
            zoho.accounts = [zoho_account(777, "Northgate Foods", "Tampa")]
            assert [m.crm_id for m in writer.find_accounts(note.id, "sales_rep", "Northgate")] == ["777"]
            store.choose_account(note.id, "sales_rep", None)  # another site: a new customer

            zoho.contacts = [zoho_contact(888, "Priya", "Shah", lead_source="Trade Show")]
            assert [p.crm_id for p in writer.find_contacts(note.id, "sales_rep", "Priya Shah")] == ["888"]
            store.choose_contact(note.id, "sales_rep", None)  # another person: a new contact
            store.enter_address(note.id, "sales_rep", {"shipping_city": "Tampa"}, skip=True)

            first = writer.write_note(note.id, "sales_rep")
            again = writer.write_note(note.id, "sales_rep")

    assert [m for m, _, _ in zoho.record_calls()] == ["POST", "POST", "POST", "POST"]
    assert [p for _, p, _ in zoho.record_calls()] == [
        "/crm/v8/Accounts", "/crm/v8/Contacts", "/crm/v8/Deals", "/crm/v8/Tasks"]
    assert all(body["data"][0]["Owner"] == {"id": "901"} for _, _, body in zoho.record_calls())
    assert zoho.record_calls()[0][2]["data"] == [
        {"Account_Name": "Northgate Foods", "Shipping_City": "Tampa", "Owner": {"id": "901"}}]
    account_id, contact_id, deal_id, _ = [r.crm_id for r in first.records]
    assert zoho.record_calls()[2][2]["data"][0]["Account_Name"] == {"id": account_id}
    assert zoho.record_calls()[3][2]["data"][0]["What_Id"] == {"id": deal_id}
    assert [r.result for r in again.records] == ["already written"] * 4  # Zoho was not called again
    assert len(zoho.record_calls()) == 4


@pytest.mark.parametrize("accounts_url", [
    "https://accounts.zoho.com.evil.io", "http://accounts.zoho.com", "https://evil.com",
    "https://accounts.zoho.com/oauth",
])
def test_secrets_are_never_sent_to_an_accounts_address_that_is_not_zoho(accounts_url):
    zoho = FakeZoho()
    client = ZohoCrm(client_id="c", client_secret="client-secret-XYZ", refresh_token="refresh-token-ABC",
                     allowed_org_id=ORG_ID, accounts_url=accounts_url,
                     http=httpx2.Client(transport=httpx2.MockTransport(zoho)))
    with pytest.raises(CrmError, match="Zoho's own servers"):
        client.connect()
    assert zoho.requests == []  # nothing was sent at all


@pytest.mark.parametrize("api_domain", ["https://www.zohoapis.eu", "https://developer.zohoapis.com",
                                        "https://sandbox.zohoapis.com.au"])
def test_zohos_real_data_center_addresses_are_accepted(api_domain):
    from fieldnote.crm import _check_zoho_url
    assert _check_zoho_url(api_domain, "api", "x") == api_domain


def test_the_app_will_not_start_pointed_at_the_wrong_org(monkeypatch, tmp_path):
    from fieldnote import main
    zoho = FakeZoho(org_type="production")
    real_client = httpx2.Client
    monkeypatch.setattr(httpx2, "Client", lambda **kw: real_client(transport=httpx2.MockTransport(zoho)))
    settings = {"LLM_PROVIDER": "fake", "DATABASE_PATH": str(tmp_path / "x.db"), "ZOHO_MODE": "live",
                "ZOHO_CLIENT_ID": "c", "ZOHO_CLIENT_SECRET": "client-secret-XYZ",
                "ZOHO_REFRESH_TOKEN": "refresh-token-ABC", "ZOHO_ALLOWED_ORG_ID": ORG_ID}

    with pytest.raises(CrmError, match="production"):
        main.build_app(settings, main.ROOT)

    zoho.org_type = "developer"
    assert main.build_app(settings, main.ROOT) is not None


def test_a_refusal_that_names_an_existing_record_is_still_a_refusal(zoho):
    # Zoho's DUPLICATE_DATA error carries the id of the record it clashed
    # with. That id must not be taken as the id of a record we saved.
    def duplicate(request):
        if "oauth" in str(request.url) or str(request.url).endswith("/org") or SETTINGS in str(request.url):
            return zoho(request)
        return httpx2.Response(400, json={"data": [{"code": "DUPLICATE_DATA", "status": "error",
                                                    "message": "duplicate data",
                                                    "details": {"api_name": "Email", "id": "5559999"}}]})
    client = ZohoCrm(client_id="c", client_secret="client-secret-XYZ", refresh_token="refresh-token-ABC",
                     allowed_org_id=ORG_ID, http=httpx2.Client(transport=httpx2.MockTransport(duplicate)))
    client.connect()
    with pytest.raises(DuplicateContact):
        client.save_contact(Contact("Dana", email="dana@bayside.example"))


def test_developer_api_domain():
    from fieldnote.crm import developer_api_domain
    assert developer_api_domain("https://www.zohoapis.com") == "https://developer.zohoapis.com"
    assert developer_api_domain("https://www.zohoapis.eu") == "https://developer.zohoapis.eu"
    with pytest.raises(CrmError):
        developer_api_domain("https://evil.example.com")


def test_an_api_domain_setting_overrides_the_token_answer():
    zoho = FakeZoho(api_domain="https://www.zohoapis.com")
    seen = []

    def at_developer_address(request):
        seen.append(str(request.url))
        if request.url.host == "developer.zohoapis.com":
            # Zoho's developer server answers like the regular one in the fake.
            request = httpx2.Request(request.method, str(request.url).replace("developer.", "www."),
                                     headers=request.headers, content=request.content)
        elif request.url.host == "www.zohoapis.com":
            return httpx2.Response(401, json={"code": "INVALID_TOKEN"})
        return zoho(request)

    client = ZohoCrm(client_id="c", client_secret="client-secret-XYZ", refresh_token="refresh-token-ABC",
                     allowed_org_id=ORG_ID, api_domain="https://developer.zohoapis.com",
                     http=httpx2.Client(transport=httpx2.MockTransport(at_developer_address)))
    client.connect()
    assert client.save_account(Account("Bayside Packaging"))
    assert all("www.zohoapis.com" not in url for url in seen)


def test_an_api_domain_setting_that_is_not_zoho_is_refused():
    with pytest.raises(CrmError, match="Zoho's own servers"):
        ZohoCrm(client_id="c", client_secret="s", refresh_token="r", allowed_org_id=ORG_ID,
                api_domain="https://evil.example.com")


def test_a_failed_org_read_says_why_without_secrets(zoho):
    def refuses_org(request):
        if str(request.url).endswith("/org"):
            return httpx2.Response(401, json={"code": "OAUTH_SCOPE_MISMATCH", "status": "error"})
        return zoho(request)
    http = httpx2.Client(transport=httpx2.MockTransport(refuses_org))
    with pytest.raises(CrmError) as caught:
        describe_org(API, "access-token-1", http)
    assert "HTTP 401" in str(caught.value) and "OAUTH_SCOPE_MISMATCH" in str(caught.value)
    assert "access-token-1" not in str(caught.value)
