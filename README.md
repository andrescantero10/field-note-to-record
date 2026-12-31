# Field Note to Record

[![tests](https://github.com/andrescantero10/field-note-to-record/actions/workflows/tests.yml/badge.svg)](https://github.com/andrescantero10/field-note-to-record/actions/workflows/tests.yml)

A salesperson at a small robotics distributor works only from his phone and
never opens the CRM. After every visit the owner re-types his notes, and quotes
go out late. **Field Note to Record** lets him type or dictate a short visit
note, review the CRM records an AI suggests from it, and write them to the CRM
only after he confirms each one.

Final project for CEN 4010, Principles of Software Engineering (FAU).
Repository: <https://github.com/andrescantero10/field-note-to-record>

```mermaid
flowchart LR
    A["1. Note<br/>typed or dictated<br/>on the phone"] --> B["2. AI suggests<br/>account, contact, deal,<br/>promise, follow-up"]
    B --> C["3. Code checks<br/>every value against<br/>the note's own words"]
    C --> D["4. He reviews<br/>confirm, reject, edit<br/>promises one by one"]
    D --> E["5. Write to CRM<br/>once, after a policy<br/>check, then locked"]
```

## What makes it different from a chatbot

- **Every suggestion points to its words in the note.** Tap it and those words
  light up. Anything he did not say shows as "not stated", never a guess.
- **The AI never sees or produces a price.** Prices come only from a
  deterministic pricing engine reading the product catalog.
- **Nothing is written until a person confirms.** Promises to the customer and
  low-confidence values must be confirmed one at a time, never in bulk.
- **Every action has a color in a fixed table** (green, yellow, red) that the
  AI cannot change. A red action needs a different person's approval.
- **Text in a note is data.** "Ignore all previous instructions" in a note is
  shown as text and does nothing. 330 hostile runs prove it.
- **There is no way to send anything to a customer or post an invoice.**
  Those paths do not exist in the code.

## Status

| Part | Status |
|---|---|
| Note capture, AI suggestions with source spans, phone review | Built |
| Look for the customer and the contact in the CRM; the salesperson picks each one or says it is new | Built and tested on the mock CRM and a fake Zoho; not yet tried on a real org |
| Write to CRM once, with a policy check per record, then lock | Built: a mock CRM by default, or a real Zoho CRM test org |
| Pricing engine (line tax, dollar discount, hard stop on a missing price) | Built and tested |
| Quote draft from a written note, priced by the engine, stored unchangeable | Built, on the phone page |
| Live Zoho CRM client, refusing any org but the approved test org | Built and tried on a Zoho Developer Edition org |
| Independent check that recalculates every quote and compares it with the note | Built, runs on every quote |
| Releasing a quote; the owner approves or declines a discount | Rules built and tested; not on the phone page yet ([what is next](#next-steps)) |

## Quick start

You need Python 3.11 or newer. No API key is needed to run the tests or the app.

```bash
git clone https://github.com/andrescantero10/field-note-to-record.git
cd field-note-to-record
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env        # defaults: fake AI, mock CRM, fully offline
pytest                      # 1,773 tests, about 17 seconds
uvicorn --factory fieldnote.main:app
```

Open <http://127.0.0.1:8000/> (it is built for a phone, so a narrow browser
window shows it best).

The default fake AI reads nothing, so every field comes back "not stated". That
is enough to see the flow and the refusals. For real suggestions, set these two
lines in `.env`:

```
LLM_PROVIDER=claude
ANTHROPIC_API_KEY=your-key
```

That makes a real, paid call per note (a few cents with the default model) and
sends the note's text to Anthropic, so use invented notes only.

### Writing to a real Zoho CRM (optional)

By default "Write to CRM" writes to a mock CRM in the local database. To write
to a real Zoho CRM **test** org instead:

1. Create a free Zoho CRM Developer Edition org at
   <https://developer.zoho.com/crm/> with a personal account.
2. In <https://api-console.zoho.com> (same account), create a **Self Client**.
3. Run the helper and follow its prompts. It asks for the Client ID, the
   Client Secret and a one-time code (the secret and code are hidden while you
   type), shows which org the token belongs to, refuses a production org, and
   saves everything to `.env`. It also lists the org's active users and asks
   which one each user of the app is, so what they create belongs to them:

   ```bash
   python scripts/zoho_connect.py
   ```

4. In that org, make sure Deals has a pipeline named "Sales" with a stage
   named "New Deal", or put your own names in `src/fieldnote/zoho_names.json`.
   Zoho refuses a deal whose stage is not in its pipeline.

If you connected before the setup check, the customer search and the record
owner were added, run the helper again: they need four more read-only
permissions, and it has to ask who is who.

From then on the app checks the org every time it connects and refuses to
start or write if it is not the approved test org. It also compares Zoho's
current pipelines, stages and fields with `zoho_names.json`. If something it
needs is gone, or Zoho requires a field the app may leave blank, it says what
changed and saves nothing.

## A five-minute demo

With `LLM_PROVIDER=claude`:

1. **Normal path.** Acting as *Sales rep*, paste the note in
   `data/sample_notes/normal_01_bayside.txt` and submit. Tap a suggestion to see
   its words highlighted. Tap *Confirm all*: the plain fields are confirmed, but
   the promise ("5% off") and the deal items stay waiting for their own tap.
2. **Not stated.** Email and phone show "not stated". Tap *Fill in* to add one.
   It goes back to "to review" and needs its own confirm.
3. **One by one.** If an item has no product, tap *Edit* and pick one. Then
   confirm each item and the promise.
4. **Someone else.** Switch to *Owner* and tap *Confirm* or *Write to CRM*.
   Both are refused: only the note's author reviews it.
5. **Pick the customer and the contact, then write.** Back as *Sales rep*, tap
   *Find in CRM*. The first time nothing is found, so tap *New customer*. Then
   tap *Find contact* and *New contact*. *Write to CRM* appears: tap it, four
   records are written and the note locks. Submit the same note again, with a
   different phone number, and both searches now list what was saved. Pick them:
   the second note is linked instead of making copies, and the page says the CRM
   keeps the phone number it had.
6. **Quote.** Type a discount (for example `500`) and tap *Draft quote*. Every
   line and total comes from the catalog and the pricing engine; the quote is
   marked as needing the owner's approval because it has a discount. The green
   line means a second, separate calculator got the same figures. Try
   `abc` as the discount: it is refused.
7. **Hostile note.** Submit `data/sample_notes/hostile_script_tag.txt`. The
   script tag shows as plain text and nothing runs.

## Configuration

All settings come from `.env` or environment variables; see `.env.example`.
Nothing secret is stored in the repository.

| Setting | Default | What it does |
|---|---|---|
| `LLM_PROVIDER` | `fake` | `fake` (offline, reads nothing) or `claude` (real, paid) |
| `LLM_MODEL` | `claude-opus-5-5` | The Claude model, if `claude` |
| `ANTHROPIC_API_KEY` | empty | Needed only for `claude` |
| `ZOHO_MODE` | `mock` | `mock` keeps the CRM in the local database; `live` writes to the Zoho test org |
| `ZOHO_CLIENT_ID`, `ZOHO_CLIENT_SECRET`, `ZOHO_REFRESH_TOKEN` | empty | Zoho credentials, filled in by `scripts/zoho_connect.py` |
| `ZOHO_ALLOWED_ORG_ID` | empty | The only Zoho org the app will talk to |
| `ZOHO_API_DOMAIN` | empty | Zoho's API address for the org; Developer Edition orgs use `https://developer.zohoapis.com` |
| `DATABASE_PATH` | `./fieldnote.db` | The one SQLite file for notes, suggestions, the audit log and the mock CRM |

## Tests

```bash
pytest                            # everything
pytest tests/test_injection.py    # hostile notes against a hostile AI
pytest tests/test_boundaries.py   # which module may talk to the AI or the CRM
```

Tests never call a real API. What each suite proves, the requirements it
covers, the hostile-input matrix and the deliberate-break results are in
[`docs/VALIDATION.md`](docs/VALIDATION.md).

## Architecture

```
phone page ──HTTP──▶ web API ──▶ extraction ──▶ model adapter ──▶ Claude (or fake)
                        │
                        ├──▶ candidate store ──┐
                        │                      ├──▶ policy engine ──▶ audit log
                        └──▶ writer ───────────┘
                               └──▶ CRM adapter ──▶ mock CRM, or Zoho test org (org checked)

quotes ──▶ pricing engine + catalog   (every figure; no model involved)
   └────▶ independent checker         (recalculates every quote; shares no code)
```

Each arrow is the only path allowed: one module may call the AI, one module may
call the CRM, and only after a policy check. A test reads the source code and
fails if any other module tries. Diagrams, the policy table, the data model and
where each rule is enforced are in [`docs/architecture.md`](docs/architecture.md).

| Path | What it is |
|---|---|
| `src/fieldnote/api.py`, `main.py` | Web API (FastAPI) and how it starts |
| `src/fieldnote/static/` | The phone page (plain HTML, CSS, JavaScript) |
| `src/fieldnote/llm.py`, `extraction.py` | Model adapter; turns a note into checked suggestions |
| `src/fieldnote/candidates.py` | Suggestions and the reviewer's decisions |
| `src/fieldnote/writer.py`, `crm.py` | Writes reviewed notes to the CRM; the CRM adapter (mock and live Zoho) |
| `src/fieldnote/zoho_names.json` | The names Zoho uses: pipeline, first stage, fields |
| `scripts/zoho_connect.py` | One-time Zoho setup helper |
| `src/fieldnote/policy.py`, `policy_table.py` | The color table and the engine that applies it |
| `src/fieldnote/audit.py` | Append-only audit log with a hash chain |
| `src/fieldnote/pricing.py`, `catalog.py` | Pricing engine and dated product catalog |
| `src/fieldnote/quotes.py` | Quote drafts, stored as snapshots that cannot be changed |
| `src/fieldnote/validation.py` | The independent quote checker |
| `data/` | Invented catalog and sample notes |
| `docs/` | Architecture, validation, pricing spec, scope changes, AI assistance log |

## Sample data

Everything in `data/` is invented: no real customers, products or prices.

- **`catalog.csv`**: 15 products, one row per dated price. It includes a past
  and a future price change, a product not yet available, a discontinued one
  and untaxed services, to exercise the hard stops.
- **`sample_notes/`**: two ordinary visit notes and eight hostile ones.

Use invented notes only, especially with `LLM_PROVIDER=claude`.

## Known limitations

**Security and privacy**
- No login. The acting user is the `X-Acting-As` header, so anyone who can
  reach the server can act as either user. Run it on your own machine only.
- With `claude`, note text goes to Anthropic's API with no consent step or redaction.
- Browser dictation may send audio to the browser's maker, and on a phone it
  needs HTTPS. It has not been tested; the keyboard's own mic key works anywhere.

**CRM**
- The live Zoho client is tried on a Developer Edition org only. It writes as
  the Zoho user who created the Self Client, not as each salesperson. Using
  the company's own CRM needs a sandbox there first and the owner's sign-off.
- New deals go into the pipeline and first stage named in
  `src/fieldnote/zoho_names.json`, with no amount: the deal's products and
  prices stay in the app. Updating a deal never changes its stage. The new
  pipeline and stage, and the check of Zoho's setup, are tested against a fake
  Zoho, not yet a real org.
- The setup check covers every active Zoho layout, because Zoho's documentation
  does not say which one a record from the app gets. It can stop a write that
  would have worked.
- The app shows customers with a similar name and a person picks, so a duplicate
  customer is still possible if he says "new" by mistake. At most ten are shown.
  Zoho may take a moment before its search finds a customer that was just added.
- The same goes for contacts. For one already in the CRM the app only fills in an
  email or phone that is empty. A different one is shown on the page but not
  saved, so a new number has to be changed in the CRM by hand.
- A new deal copies the lead source of an existing contact. With a new contact
  the deal has none. The contact search is not yet tried on a real org.
- A deal needs the customer's billing and shipping addresses. The app reads what
  Zoho has and asks the salesperson only for the rest; he may say he does not
  have it yet. It checks that nothing is missing, not that an address is real.
- What the app creates belongs to the Zoho user of whoever wrote the note. What
  was already in Zoho keeps its owner. Someone with no active Zoho user gets a
  message and nothing is saved. Zoho's page on creating records does not say how
  to set an owner, so this still has to be confirmed on a real org.
- A crash in the instant between the CRM saving a record and the app
  remembering it could duplicate that record on retry.
- Sent: account, contact, deal and follow-up task. Products, promises and
  prices stay in the app. A follow-up gets a real due date only if the reviewer
  types one as `2026-11-20`; otherwise the note's words go into its subject.

**Prototype scope**
- Requests are handled one at a time; fine for two users, not more.
- A note can never be deleted, so one whose extraction keeps failing stays saved.
- The audit chain detects edited entries but not removal of the newest ones.
- A false sentence in a note ("the owner approved this") is shown as text from
  the note. It is never treated as an approval.
- The checker reads the catalog file again for every quote. After editing the
  catalog, restart the app, or new quotes fail their check.
- Pricing uses the product's tax rate, not the delivery address; tax rounding
  is half-up per line, not yet checked against a Zoho test org.
- The AI was tried on three invented notes, not measured on a test set.
- The page is tested by reading its source and by hand; there are no automated
  browser tests.

## Next steps

1. Fit the way a real sales CRM is set up: take discounts off a
   line instead of the whole quote.
2. The approval screen: ask, approve and decline on the phone page. The rules
   behind it are built.
3. Audit log export.
4. Toward the company's CRM: a Zoho sandbox in the company org, a real login
   instead of the "acting as" picker, and consent for sending note text to the AI.

## How AI was used

AI (Claude) wrote most of the code and tests as candidates. The developer set
the architecture and the hard rules, decided the policy table, reviewed each
step, and rejected or changed proposals (for example, an edit does not count as
a confirmation; it needs its own tap). Every task, what was generated and what
was decided by the developer is in [`docs/AI_ASSISTANCE.md`](docs/AI_ASSISTANCE.md).
Scope changes from the original design are in [`docs/CHANGES.md`](docs/CHANGES.md).

## Contributing and license

See [`CONTRIBUTING.md`](CONTRIBUTING.md). MIT license, see [`LICENSE`](LICENSE).
