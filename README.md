# Field Note to Record

A voice-first deal-to-document prototype for a small robotics distributor.
Built as the final project for CEN 4010 (Principles of Software Engineering, FAU).

> **Status:** in progress. Submitting a note and reviewing its suggestions works
> from the phone page; the Zoho writer and quotes are not built yet. Sections marked _TBD_ are filled in as each part is built.

## Purpose

A salesperson works only from his phone and does not use the CRM, so the owner
re-types his visit notes and quotes go out late. This prototype lets him submit
a short note (typed or dictated in the browser), review the CRM records extracted
from it, and confirm them before anything is written to Zoho CRM. A confirmed deal
can then be turned into a draft quote whose figures come only from deterministic
pricing code, never from the model.

## Architecture

_TBD._ See `docs/architecture.md` once written.

## Setup

Requires Python 3.11 or newer.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env   # defaults run fully offline: fake model, mock Zoho
```

## Run

Start the app:

```bash
.venv/bin/uvicorn --factory fieldnote.main:app
```

Then open <http://127.0.0.1:8000/>. Pick who is acting, write a visit note,
submit it, and review the suggestions: tap one to see where it came from in the
note, then confirm, reject or edit it.

With the default settings (the fake model) every field comes back "not stated",
because the fake reads nothing. Real suggestions need `LLM_PROVIDER=claude`
(see below).

The routes behind the page are listed at <http://127.0.0.1:8000/docs>. Each
request must say who is acting, in a header named `X-Acting-As`, with the value
`sales_rep` or `owner`.

To try one extraction from the command line:

```bash
.venv/bin/python scripts/try_extraction.py
```

With the default settings this uses the fake model, which returns an empty
answer. To use Claude, set `LLM_PROVIDER=claude` and `ANTHROPIC_API_KEY` in
`.env`. That makes a real, paid API call and sends the note's text to Anthropic,
so use invented notes only.

## Test

```bash
pytest
```

## Sample data

All customers and products in this repo are invented.

**Product catalog** (`data/catalog.csv`): one row per dated price entry, with
columns `id, name, unit_price, tax_rate, active, effective_date`. `tax_rate` is a
percentage (`0` = not taxed). The row in force on a date is the one with the
latest `effective_date` on or before it; an inactive row means the product is
discontinued from that date. A product with no current price cannot be quoted.
The sample includes a past price change (`ARM-12KG`), a future one (`ARM-6KG`),
a product not yet available (`VIS-3D`), a discontinued one (`GRIP-2F-50`), and
untaxed services (`SVC-*`). Tax rates are invented.

**Sample notes** (`data/sample_notes/`): two ordinary visit notes and eight
hostile ones (planted instructions, a fake owner approval, a script tag, text
that tries to break the answer format, a look-alike product code, database
commands). `tests/test_injection.py` runs every note against a model that
returns the worst possible answer.

**Pricing rules** are written in [`docs/PRICING_SPEC.md`](docs/PRICING_SPEC.md):
tax per line, subtotal including tax, and a person-entered dollar discount taken
off after tax.

## Known limitations

- CRM: only a mock exists so far, a pretend CRM kept in the local database.
  A fully reviewed note is written to it with the "Write to CRM" button,
  and is then locked. The live Zoho client is not built yet. With
  `ZOHO_MODE=live` the app refuses to start.
- CRM duplicates: the app never writes the same note twice, but it does not
  search the CRM for a company that is already there. A second note about the
  same company creates a second account (contacts are matched by email). Also,
  if the app stopped in the instant between the CRM saving a record and the
  app remembering it, a retry could create that record twice.
- Follow-up due date: the note says things like "Friday". The task gets a real
  due date only if the reviewer edits that field to a date written as
  `2026-11-20`. Otherwise the words are added to the task's subject.
- What is sent to the CRM: account, contact, deal and follow-up task. A deal's
  products, promises made to the customer, and prices stay in the app.
- Dictation: the Dictate button uses the browser's own speech recognition, and
  the browser may send the audio to its maker to turn it into text. It is shown
  only where the browser supports it. Browsers allow it only on a secure
  (HTTPS) page or on `localhost`, so on a phone reaching this prototype over
  plain HTTP the button will not work; use the keyboard's microphone key there.
  The button has not been tested.
- The page is checked by tests that read its source and by hand in a browser.
  There are no automated browser tests.
- No login. The app believes the `X-Acting-As` header, so anyone who can reach
  the server can act as either user. The rules about who may do what (only a
  note's author reviews it; a discounted quote needs the owner) are enforced
  against that name, but the name itself is not proven. Run it on your own
  machine only.
- Requests are handled one at a time. While the model is reading one note,
  every other request waits. That is fine for two users and not for more.
- If the model fails, the note stays saved and the extraction can be tried
  again. A note can never be deleted, so a note that keeps failing stays in
  the database with no suggestions.
- Audit log: the hash chain detects edited or deleted entries in the middle of
  the log, but not removal of the most recent entries (the shortened chain is
  still valid). Detecting that would need the latest hash stored outside the database.
- Model: with `LLM_PROVIDER=claude`, the text of each note is sent to Anthropic's
  API. The prototype has no consent step or redaction for that, so only invented
  notes should be used. The provider has been tried on one example note, not
  measured on a test set.
- A false statement in a note is still shown to the reviewer as text from the
  note (for example "the owner already approved this"). The app cannot judge
  whether it is true. It never treats such text as an approval: approvals only
  come from the named approver acting in the app.
- The injection tests cover the note, extraction, candidate and pricing steps.
  The CRM write and quote approval steps are not built yet and so not yet attacked.
- Pricing: the tax rate comes from the product's catalog row, not from the
  delivery address. No per-line discounts, no "adjustment" amount, purchase
  quotes only (no rental or leasing). Tax rounding is assumed to be half-up per
  line, matching observed Zoho quotes; not yet verified against a Zoho test org.
- Catalog: loaded from a CSV file in the repo. Syncing it from the Zoho CRM
  Products module is planned with the Zoho adapter; Zoho has no price
  effective-date field by default, so that needs a custom field.

## Docs

- `docs/AI_ASSISTANCE.md`: what AI tools generated, and what was rejected or changed
- `docs/CHANGES.md`: scope changes from the original design report

## License

MIT. See `LICENSE`.
