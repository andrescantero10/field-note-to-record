# Architecture

How the prototype is put together, what each part is allowed to do, and where
each rule is enforced. For the problem and the full requirements, see the
Solution Design Report (submitted separately); requirement IDs below (FR-xx,
NFR-xx) refer to it.

## The whole system in one picture

```mermaid
flowchart LR
    phone["Phone page<br/>static/"]
    api["Web API<br/>api.py"]
    ext["Extraction<br/>extraction.py"]
    llm["Model adapter<br/>llm.py"]
    model[("Claude<br/>or fake model")]
    store["Candidate store<br/>candidates.py"]
    writer["Writer<br/>writer.py"]
    crm["CRM adapter<br/>crm.py"]
    zoho[("Mock CRM<br/>or Zoho test org")]
    policy{"Policy engine<br/>policy.py + policy_table.py"}
    audit[("Audit log<br/>audit.py")]
    quotes["Quote draft<br/>quotes.py"]
    pricing["Pricing engine<br/>pricing.py + catalog.py"]

    phone -->|HTTP + X-Acting-As| api
    api --> ext --> llm --> model
    api --> store
    api --> writer --> crm --> zoho
    api --> quotes
    ext -.checks.-> policy
    store -.checks.-> policy
    writer -.checks before every call.-> policy
    policy --> audit
    store --> audit
    writer --> audit
    quotes --> pricing
    quotes --> check["Independent checker<br/>validation.py"]
    quotes -.checks.-> policy
    quotes --> audit
```

Solid arrows are calls. Dotted arrows are policy checks.

## Who may talk to whom

These limits are not conventions. `tests/test_boundaries.py` reads every source
file and fails the build if a module imports something it may not.

| Module | Allowed to | Never allowed to |
|---|---|---|
| `llm.py` | Call a model (the only module with a model SDK) | Be called with a price; the request carries product ids and names only |
| `crm.py` | Talk to the CRM (the only CRM adapter, and the only module besides `llm.py` with an HTTP library) | Check policy itself; talk to any Zoho org but the allowed one, or to a production org; send a token anywhere but Zoho's own servers |
| `writer.py` | Call the CRM adapter, after a policy check for each record | Write a note that is not fully reviewed or whose customer is not picked; change a customer that was already in the CRM |
| `api.py` | Hand requests to the store, extraction and writer | Import the CRM adapter, or hold rules of its own |
| `pricing.py` | Produce every figure, from `data/catalog.csv` only | Use anything the model returned |
| `validation.py` | Read the catalog file and recalculate a quote | Import any other project module; the pricing engine may not import it either |
| `quotes.py` | Price a written note's confirmed items through `pricing.py`, store the result and have `validation.py` check it | Import the model adapter, the extraction step or the CRM adapter |
| every other module | Use the standard library and the modules above | Import a model SDK, an HTTP library or the CRM adapter |

There is no module that sends anything to a customer and no module that posts
an invoice (FR-23, FR-36). Those paths do not exist, so they cannot be switched on.

## What happens to one note

```mermaid
sequenceDiagram
    actor Rep as Salesperson (phone)
    participant API as Web API
    participant Model as Model adapter
    participant Store as Candidate store
    participant W as Writer
    participant CRM as CRM (mock)

    Rep->>API: POST /notes (typed or dictated text)
    API->>Store: save the note (never changed again)
    API->>Model: note + product ids and names (no prices)
    Model-->>API: JSON: value + exact quote for each field
    API->>API: code finds each quote in the note (span), drops anything not in it
    API->>Store: save suggestions: pending or "not stated"
    Rep->>API: confirm / reject / edit, one by one or "confirm all"
    Note over Store: promises, low-confidence and edited values<br/>are never confirmed in bulk
    Rep->>API: POST /notes/{id}/accounts/search ("Find in CRM")
    API->>W: look for the customer
    W->>W: policy check (crm.search, green)
    W->>CRM: search by name (reads only)
    Rep->>API: POST /notes/{id}/account (one of those found, or "new")
    API->>Store: save the pick (crm.choose_account, green)
    Rep->>API: POST /notes/{id}/contacts/search ("Find contact")
    API->>W: look for the contact
    W->>CRM: policy check (crm.search), then search by email and name
    Rep->>API: POST /notes/{id}/contact (one of those found, or "new")
    API->>Store: save the pick (crm.choose_contact, green)
    Rep->>API: POST /notes/{id}/address/look (an existing customer and a deal)
    API->>W: read which addresses the customer has (crm.search, green)
    Rep->>API: POST /notes/{id}/address (the missing parts, or "not yet")
    API->>Store: save what was typed (crm.enter_address, green)
    Rep->>API: POST /notes/{id}/write ("Write to CRM")
    API->>W: write this note, as this user
    W->>W: refuse if anything is pending the customer or contact is not picked,<br/>or a deal has no settled addresses
    Note over W: an existing customer only gets the empty parts of its addresses filled in;<br/>an existing contact only gets an empty email or phone filled in
    loop account, contact, deal, task
        W->>W: policy check (crm.upsert, yellow: author only)
        W->>CRM: before the first save only: which CRM user is the author?
        W->>CRM: save once, owned by that user if new; remember the CRM id
    end
    W->>Store: lock the note
```

## The policy table

Every action has a type, and the type alone decides its color. The table is a
fixed file chosen by the developer (`src/fieldnote/policy_table.py`); nothing a
model returns can change it (FR-39). An action type missing from the table is refused.

| Color | Meaning | Action types |
|---|---|---|
| Green | Runs and is logged | `note.submit`, `extraction.run`, `candidate.edit`, `candidate.reject`, `candidate.confirm`, `crm.search`, `crm.choose_account`, `crm.choose_contact`, `crm.enter_address`, `quote.draft`, `quote.validate`, `quote.request_approval`, `audit.export` |
| Yellow | The owner of the record must be the one confirming | `crm.upsert`, `quote.release` |
| Red | A different, named person must approve; self-approval is refused and logged (FR-37) | `quote.release_discounted`, `quote.decline_discounted` (approver: owner) |

On top of the table, the candidate store has one rule of its own: only the
person who wrote a note may confirm, reject or edit its suggestions, or search
for and pick its customer.

## The life of one suggestion

```mermaid
stateDiagram-v2
    [*] --> pending: the note states it
    [*] --> not_stated: the note does not say it
    not_stated --> pending: reviewer fills it in
    pending --> confirmed: confirm
    pending --> rejected: reject
    confirmed --> rejected: reject
    rejected --> confirmed: confirm
    confirmed --> pending: edit (needs a new confirm)
    rejected --> pending: edit
    confirmed --> [*]: note written to CRM, locked
    rejected --> [*]: note written to CRM, locked
```

Every suggestion is always in one of these four states (NFR-19). The AI's
original value is kept beside any edit, and the database refuses to overwrite it.

## The life of a quote

```mermaid
stateDiagram-v2
    [*] --> draft: priced and saved
    draft --> validated: every figure and product matches
    draft --> failed: anything differs
    validated --> released: no discount, released by its author
    validated --> awaiting_approval: discount, its author asks
    awaiting_approval --> released: the owner approves
    awaiting_approval --> declined: the owner declines, with a reason
    failed --> [*]
    released --> [*]
    declined --> [*]
```

"Released" is only a status; nothing is sent to anyone. Nobody decides on their
own request, the owner included: a discounted quote the owner drafts cannot be
released, because the table names no second approver.

## Where data lives

Everything is in one SQLite file (`DATABASE_PATH`, default `fieldnote.db`).

| Table | Holds | Protected by |
|---|---|---|
| `audit_events` | Every decision and outcome, with actor and time | Triggers block update and delete; SHA-256 hash chain detects edits (`verify()`) |
| `notes` | The note text, author, time | Triggers block update and delete |
| `candidates` | Each suggestion: original value, span, confidence, current value, state | Triggers block changing the original or any row of a locked note |
| `account_searches` | What the last customer search of each note found | Replaced by the next search; a pick must be one of these |
| `account_choices` | The customer picked for each note, and by whom | Triggers block any change once the note is locked |
| `contact_searches` | Who the last contact search of each note found | Replaced by the next search; a pick must be one of these |
| `contact_choices` | The contact picked for each note, and by whom | Triggers block any change once the note is locked |
| `note_locks` | Which notes are written and frozen | Triggers block removing a lock |
| `crm_links` | Which CRM record each note produced | One row per note and record kind, so nothing is written twice |
| `mock_crm_records` | The pretend CRM | One contact per email, enforced by a unique index |
| `quotes` | Each drafted quote: the priced record (PRICING_SPEC section 7), its note, author, state | Triggers block changing the record, note or author, and block deletes |
| `quote_checks` | The result of each quote's check | Triggers block changing or deleting a result; a quote can only become `validated` if its check found nothing |
| `quote_steps` | Who asked, released or declined each quote, when, and the reason for a decline | Triggers block changing or deleting a step; a discounted quote can only be released after a step by someone other than its author |

The triggers stop a mistake in the app, or a stray edit of a row, from changing
history. They cannot stop someone who controls the database file: that person
can remove the triggers first. For the audit log, the hash chain shows an edited
row afterwards.

## Where each hard rule is enforced

| Rule | Enforced in | Proven by |
|---|---|---|
| The model never sees or produces a price | `extraction.build_request` sends product ids and names only; the checker keeps only allowed keys, so a price in the answer is dropped | `test_extraction.py`, `test_injection.py` |
| No current price means a hard stop | `catalog.current_price` raises `NoCurrentPrice` | `test_catalog.py`, `test_pricing.py` |
| Every value comes from the note | Code computes the span from the model's quote; values not in the note are flagged low confidence | `test_extraction.py`, `test_injection.py` |
| Classification comes from the table only | `PolicyEngine` has no input for a color | `test_policy.py`, `test_injection.py` |
| Red self-approval is refused and logged | `PolicyEngine._decide`; `quotes.py` reads the requester from the record, never from the caller; a database trigger repeats the rule | `test_policy.py`, `test_quotes.py` |
| Text in a note is never executed | Notes are stored and shown as text; the page uses `textContent` only | `test_injection.py`, `test_page.py` |
| One module talks to the CRM, after the policy check | `writer.py` checks before each call; import rules | `test_writer.py`, `test_boundaries.py` |
| One module talks to a model, with a fake for tests | `llm.py`; `FakeProvider` | `test_llm.py`, `test_boundaries.py` |

## Planned versus built

| Part of the design | Status |
|---|---|
| Note capture (typed; browser dictation) | Built |
| Extraction with source spans and "not stated" | Built (Claude Opus 5.5, or the fake model) |
| Phone review: confirm, reject, edit, one-by-one rule | Built |
| Write to CRM, once, after a policy check, then lock | Built, against a mock CRM |
| Live Zoho client (Developer Edition org) | Built; tried live: an account, contact, deal and task written and linked |
| Pricing engine with line tax and dollar discount | Built and tested |
| Quote draft from a written deal | Built: "Draft quote" on the phone page, with a discount box |
| Independent validation of every total | Built from `docs/PRICING_SPEC.md` alone, in a separate session; runs on every quote |
| Red approval path for discounted quotes | Built in `quotes.py`; no route or screen yet |
| Audit export | Not built; `verify()` exists |
| Audio capture and timestamps, offline mode, entity matching against Zoho, SSO | Cut from the prototype (see `docs/CHANGES.md`) |
