# Contributing

Thanks for looking at Field Note to Record. It is a small prototype with a few
firm rules, and changes are welcome as long as they keep them.

## Set up

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env      # fake AI and mock CRM: no key, no network
pytest
```

All tests must pass with the default `.env`. Tests never call a real API.

## The rules a change must keep

These are the architecture. A pull request that weakens one will not be merged.

1. The AI never produces, changes or sees a price or a total. Only the pricing
   engine produces figures, from `data/catalog.csv`.
2. No current catalog price for an item is a hard stop. No substitute, no estimate.
3. Every action has a type, and `src/fieldnote/policy_table.py` alone decides
   its color. An action type missing from the table is refused. New action
   types need a new row, and the maintainer decides its color.
4. A red action approved by the person who asked for it is refused and logged.
5. Text inside a note is data. Nothing in a note is ever executed.
6. Only `llm.py` talks to a model, and only `crm.py` talks to the CRM, called
   by `writer.py` after a policy check. `tests/test_boundaries.py` enforces this.
7. There is no way to send anything to a customer and no way to post an
   invoice. Do not add one.

## How to make a change

1. **Say what you will build first** (an issue or a short note in the pull
   request): what it does, which files, which rules it touches.
2. **Write the test first**, one that would fail if the behavior were wrong.
3. **Break it on purpose.** After the tests pass, change one line of the real
   code so the rule is broken, and check that a test fails. Undo it. If no test
   fails, a test is missing. The steps are in `docs/HANDOFF.md`, section 4.
4. **Extend the hostile tests** in `tests/test_injection.py` when you add a
   step that handles note text, model output, the CRM or a quote.
5. **Update the docs** in the same change: the README, `docs/architecture.md`
   or `docs/VALIDATION.md` if they no longer match, `docs/CHANGES.md` for a
   scope change, and `docs/AI_ASSISTANCE.md` for what an AI tool generated.

## Code style

- Python 3.11+, standard library first; add a dependency only when it is needed.
- Money is `Decimal`, never `float`.
- Records are frozen dataclasses that check their input when they are made.
- Check everything first, then write, so a refused call changes nothing.
- Every decision is written to the audit log by the module that makes it.
- Comments say why, not what. A reader who has taken one Python course should
  be able to follow every function.

## Data and secrets

The repository is public. Use invented customers, products and notes only.
Never commit real company data, credentials, API keys or `.env`. Settings come
from environment variables; document new ones in `.env.example`.

## Commits and pull requests

- One change per pull request, small enough to review in one sitting.
- Commit messages say what changed and why, in plain words.
- The pull request lists the test result, the deliberate breaks you tried, and
  any rule or doc it touches.
