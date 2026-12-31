"""Connect the app to your Zoho CRM test org. Run it once, in a terminal:

    .venv/bin/python scripts/zoho_connect.py

Before running it, in https://api-console.zoho.com (signed in to the Zoho
account of your TEST org, never the company's):
  1. Create a "Self Client". Keep its Client ID and Client Secret at hand.
  2. Under "Generate Code", paste the scopes this script prints, pick a time
     duration, and choose your Developer (test) org when Zoho asks.
  3. Copy the code Zoho shows. It expires in a few minutes, so run this
     script right away.

What it does:
  - asks for the Client ID, the Client Secret and the code (the secret and
    the code are not shown while you type)
  - trades the code for a refresh token at Zoho
  - shows you which org that token belongs to, and refuses a production org
  - lists the active users of that org and asks which one each user of the app
    is, so what they create belongs to them
  - after you confirm, saves the settings into .env (only you can read it)

It never prints a secret or a token.
"""

import getpass
import sys
from collections.abc import Callable
from pathlib import Path

from fieldnote.api import USERS
from fieldnote.config import update_env_file
from fieldnote.crm import (
    DEFAULT_ACCOUNTS_URL,
    FORBIDDEN_ORG_TYPE,
    USER_SETTING,
    CrmError,
    ZohoUser,
    describe_org,
    developer_api_domain,
    exchange_code,
    list_users,
)

ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = ROOT / ".env"

# Create, read and update records in the four modules the app writes. Read the
# org, and read how Zoho is set up (layouts with their fields, and pipelines),
# to check both before a write. Search, to find a customer before creating
# one. Read the users, to give a record its owner. No delete permission, and nothing else.
SCOPES = ",".join(
    [f"ZohoCRM.modules.{m}.{op}" for m in ("accounts", "contacts", "deals", "tasks")
     for op in ("CREATE", "READ", "UPDATE")]
    + ["ZohoCRM.org.READ", "ZohoCRM.settings.layouts.READ", "ZohoCRM.settings.pipeline.READ",
       "ZohoSearch.securesearch.READ", "ZohoCRM.users.READ"]
)


def choose_users(users: tuple[ZohoUser, ...], ask: Callable[[str], str] = input) -> dict[str, str]:
    """Ask which Zoho user each app user is. Returns the settings to save. An
    app user left out is saved as blank, and cannot write to Zoho."""
    print("What someone creates with the app will belong to their Zoho user. The active users:\n")
    for number, user in enumerate(users, start=1):
        print(f"  {number}. {user.name} ({user.email})")
    print()
    chosen = {}
    for app_user in USERS:
        while True:
            answer = ask(f"Number of the Zoho user for {app_user!r} (press Enter for none): ").strip()
            if not answer or (answer.isdecimal() and 1 <= int(answer) <= len(users)):
                break
            print("That number is not on the list.")
        chosen[USER_SETTING + app_user.upper()] = users[int(answer) - 1].id if answer else ""
    return chosen


def main() -> int:
    print("Scopes to paste into Zoho's 'Generate Code' box:\n")
    print(SCOPES + "\n")

    client_id = input("Client ID: ").strip()
    client_secret = getpass.getpass("Client Secret (hidden): ").strip()
    if not (client_id and client_secret):
        print("Both are needed. Nothing was saved.")
        return 1

    # A code works once and only for a few minutes. On a bad code, ask for a
    # new one here instead of starting over.
    while True:
        print("\nNow generate a NEW code in Zoho (Generate Code tab) and paste it within a minute.")
        code = getpass.getpass("Code (hidden, press Enter with nothing to stop): ").strip()
        if not code:
            print("Stopped. Nothing was saved.")
            return 1
        try:
            tokens = exchange_code(code, client_id=client_id, client_secret=client_secret)
            break
        except CrmError as error:
            print(f"Zoho said no: {error}.")
            if "invalid_client" in str(error):
                print("The Client ID or Secret is wrong. Run this again and paste them with Zoho's copy icon.")
                return 1
            print("That code is used up or expired. Make another one and paste it below.")

    # Ask Zoho which org the token belongs to: first at the address the token
    # answer gave, then at Zoho's Developer Edition address.
    org = api_domain = None
    for candidate in dict.fromkeys([tokens["api_domain"], developer_api_domain(tokens["api_domain"])]):
        try:
            org = describe_org(candidate, tokens["access_token"])
            api_domain = candidate
            break
        except CrmError as error:
            print(f"  {error}")
    if org is None:
        print("Could not read the org at either address. Nothing was saved.")
        return 1

    print(f"\nThis token belongs to:\n  org name: {org['company_name']}\n"
          f"  org id:   {org['id']}\n  org type: {org['type']}\n  address:  {api_domain}\n")
    if org["type"] == FORBIDDEN_ORG_TYPE:
        print("That is a PRODUCTION org. The app only works with a test org. Nothing was saved.")
        return 1
    if input("Is this your Zoho TEST org? Type yes to save: ").strip().lower() != "yes":
        print("Nothing was saved.")
        return 1

    try:
        app_users = choose_users(list_users(api_domain, tokens["access_token"]))
    except CrmError as error:
        print(f"{error}. Nothing was saved.")
        return 1

    settings = {
        "ZOHO_CLIENT_ID": client_id,
        "ZOHO_CLIENT_SECRET": client_secret,
        "ZOHO_REFRESH_TOKEN": tokens["refresh_token"],
        "ZOHO_ALLOWED_ORG_ID": org["id"],
        "ZOHO_ACCOUNTS_URL": DEFAULT_ACCOUNTS_URL,
        "ZOHO_API_DOMAIN": api_domain,
        **app_users,
    }
    if input("Switch the app to the live Zoho org now (ZOHO_MODE=live)? Type yes: ").strip().lower() == "yes":
        settings["ZOHO_MODE"] = "live"
    update_env_file(ENV_FILE, settings)
    print(f"\nSaved to {ENV_FILE.name}. The app will only ever talk to org {org['id']}.")
    if settings.get("ZOHO_MODE") != "live":
        print("The app still uses the mock CRM. Set ZOHO_MODE=live in .env when you want Zoho.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
