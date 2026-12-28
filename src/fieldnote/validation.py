"""Independent quote checker: a second accountant for every quote.

check_quote() takes a stored quote, looks up each price in the catalog file
itself, redoes the math, and returns a list of problems. An empty list means
the quote is correct.

This module was written from docs/PRICING_SPEC.md alone and imports nothing
from the rest of the project. If it shared code with the pricing engine, both
could make the same mistake and nobody would notice. Section numbers in the
comments refer to that document.

Expected figures are always worked out from the catalog, never from other
figures on the quote, so one wrong figure cannot hide another. Whatever cannot
be checked is a problem: the quote does not pass.

It cannot tell whether the products, quantities and date are the ones the
salesperson confirmed, only whether the figures follow from them.
"""

import csv
import re
from dataclasses import dataclass
from datetime import date
from decimal import MAX_EMAX, MAX_PREC, MIN_EMIN, ROUND_HALF_UP, Context, Decimal, localcontext

QUOTE_FIELDS = {
    "priced_on", "lines", "total_before_tax", "total_tax", "subtotal",
    "discount", "grand_total", "has_discount",
}
LINE_FIELDS = {
    "product_id", "name", "quantity", "unit_price", "tax_rate",
    "price_effective_date", "amount", "tax", "line_total",
}
CATALOG_COLUMNS = ["id", "name", "unit_price", "tax_rate", "active", "effective_date"]

CENT = Decimal("0.01")
ONE_PERCENT = Decimal("0.01")

# Decimal normally keeps 28 digits and quietly rounds the rest. With no digit
# limit, the only rounding is the one we ask for: tax, half-up (section 1).
EXACT = Context(prec=MAX_PREC, Emax=MAX_EMAX, Emin=MIN_EMIN, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class Problem:
    """One thing wrong with a quote. `stored` is None when the field is missing."""

    field: str  # for example "grand_total" or "lines[0].tax"
    stored: object
    expected: object


@dataclass(frozen=True)
class _Row:
    """One row of the catalog file."""

    name: str
    unit_price: Decimal
    tax_rate: Decimal
    active: bool
    effective_date: date


class _BrokenCatalog(ValueError):
    """The catalog file does not follow section 2 of the spec."""


def check_quote(quote: object, catalog_path) -> list[Problem]:
    """Every problem found in a stored quote; an empty list if it is correct."""
    try:
        catalog = _read_catalog(catalog_path)
    except _BrokenCatalog as error:
        return [Problem("catalog", str(catalog_path), f"a usable catalog ({error})")]
    if not isinstance(quote, dict):
        return [Problem("quote", quote, "a quote record")]
    with localcontext(EXACT):
        return _check_quote(quote, catalog)


# --- Checking ------------------------------------------------------------------------


def _check_quote(quote: dict, catalog: dict[str, list[_Row]]) -> list[Problem]:
    problems = []
    _check_no_extra_fields(problems, quote, QUOTE_FIELDS, "")

    on_date = _parse_date(quote.get("priced_on"))
    if on_date is None:
        problems.append(Problem("priced_on", quote.get("priced_on"), "a date written YYYY-MM-DD"))

    lines = quote.get("lines")
    if not isinstance(lines, list) or not lines:
        problems.append(Problem("lines", lines, "a list with at least one line"))
        lines = []

    results = []  # (amount, tax) of each line, or None for a line we could not work out
    for number, line in enumerate(lines):
        results.append(_check_line(problems, line, f"lines[{number}]", on_date, catalog))

    discount = _parse_money(quote.get("discount"))
    if discount is None:
        problems.append(Problem(
            "discount", quote.get("discount"), "a dollar amount of at least 0.00 with two decimals"
        ))
    else:
        _compare(problems, quote, "has_discount", discount > 0)

    # Without every line there are no totals to compare with. The problem that
    # stopped us is already in the list.
    if results and None not in results:
        _check_totals(problems, quote, results, discount)
    return problems


def _check_line(problems, line, label, on_date, catalog):
    """Check one line (section 4). Returns the correct (amount, tax), or None
    if they cannot be worked out."""
    if not isinstance(line, dict):
        problems.append(Problem(label, line, "a line record"))
        return None
    prefix = label + "."
    _check_no_extra_fields(problems, line, LINE_FIELDS, prefix)

    quantity = line.get("quantity")
    # type() and not isinstance(): in Python, True counts as the whole number 1.
    quantity_is_good = type(quantity) is int and quantity >= 1
    if not quantity_is_good:
        problems.append(Problem(prefix + "quantity", quantity, "a whole number of at least 1"))

    if on_date is None:
        return None  # no date, so no way to know which price applies
    row = _find_row(problems, line.get("product_id"), prefix, on_date, catalog)
    if row is None:
        return None

    _compare(problems, line, "name", row.name, prefix)
    _compare(problems, line, "unit_price", _as_text(row.unit_price), prefix)
    _compare(problems, line, "tax_rate", _as_text(row.tax_rate), prefix)
    _compare(problems, line, "price_effective_date", row.effective_date.isoformat(), prefix)
    if not quantity_is_good:
        return None

    amount = row.unit_price * quantity
    tax = (amount * row.tax_rate * ONE_PERCENT).quantize(CENT)  # rounds half-up, see EXACT
    _compare(problems, line, "amount", _as_text(amount), prefix)
    _compare(problems, line, "tax", _as_text(tax), prefix)
    _compare(problems, line, "line_total", _as_text(amount + tax), prefix)
    return amount, tax


def _check_totals(problems, quote, results, discount) -> None:
    """Check the totals and the discount limit (sections 5 and 6)."""
    total_before_tax = sum(amount for amount, tax in results)
    total_tax = sum(tax for amount, tax in results)
    subtotal = total_before_tax + total_tax
    _compare(problems, quote, "total_before_tax", _as_text(total_before_tax))
    _compare(problems, quote, "total_tax", _as_text(total_tax))
    _compare(problems, quote, "subtotal", _as_text(subtotal))
    if discount is None:
        return
    if discount > subtotal:
        problems.append(Problem(
            "discount", quote["discount"], f"at most the subtotal, {_as_text(subtotal)}"
        ))
        return
    _compare(problems, quote, "grand_total", _as_text(subtotal - discount))


def _find_row(problems, product_id, prefix, on_date, catalog) -> _Row | None:
    """The catalog row that applies on the quote date, or None and a problem
    if the product has no current price (section 3)."""
    rows = catalog.get(product_id) if isinstance(product_id, str) else None
    if rows is None:
        expected = "a product in the catalog"
    else:
        started = [row for row in rows if row.effective_date <= on_date]
        if not started:
            expected = f"a product with a price on {on_date}"
        else:
            latest = max(started, key=lambda row: row.effective_date)
            if latest.active:
                return latest
            # Never fall back to an older active row.
            expected = f"a product that is still sold (discontinued on {latest.effective_date})"
    problems.append(Problem(prefix + "product_id", product_id, expected))
    return None


def _check_no_extra_fields(problems, record, allowed, prefix) -> None:
    for field in record:
        if field not in allowed:
            problems.append(Problem(f"{prefix}{field}", record[field], "no such field"))


def _compare(problems, record, field, expected, prefix="") -> None:
    """Add a problem unless the stored value is exactly the expected one.
    A missing field reads as None, which is never an expected value."""
    stored = record.get(field)
    # The types must match too: in Python, 1 == True.
    if type(stored) is not type(expected) or stored != expected:
        problems.append(Problem(prefix + field, stored, expected))


# --- Reading and writing values ------------------------------------------------------
# [0-9] and not \d, which also accepts digits of other alphabets.


def _as_text(value: Decimal) -> str:
    """A figure the way a stored quote writes it: 6.5 -> "6.50" (section 7)."""
    return str(value.quantize(CENT))


def _parse_money(text: object) -> Decimal | None:
    """An amount from a quote: exactly two decimals, no sign. None if malformed."""
    if isinstance(text, str) and re.fullmatch(r"[0-9]+\.[0-9]{2}", text):
        return Decimal(text)
    return None


def _parse_date(text: object) -> date | None:
    """A date written YYYY-MM-DD. None if malformed or not a real day."""
    # date.fromisoformat() alone also accepts other forms, such as 20261114.
    if not isinstance(text, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", text):
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:  # for example 2026-02-30
        return None


# --- The catalog file (section 2) ----------------------------------------------------


def _read_catalog(path) -> dict[str, list[_Row]]:
    """Every row of the catalog, grouped by product id."""
    try:
        with open(path, encoding="utf-8", newline="") as file:
            table = list(csv.reader(file, strict=True))
    except (OSError, UnicodeDecodeError, csv.Error) as error:
        raise _BrokenCatalog(f"cannot be read: {type(error).__name__}") from error
    if not table or table[0] != CATALOG_COLUMNS:
        raise _BrokenCatalog("the columns are not the expected ones")

    catalog = {}
    for number, cells in enumerate(table[1:], start=2):  # row 1 is the header
        if len(cells) != len(CATALOG_COLUMNS):
            raise _BrokenCatalog(f"row {number}: wrong number of columns")
        product_id = cells[0]
        row = _read_row(cells, number)
        rows = catalog.setdefault(product_id, [])
        if any(other.effective_date == row.effective_date for other in rows):
            raise _BrokenCatalog(f"row {number}: second row for the same product and date")
        rows.append(row)
    return catalog


def _read_row(cells: list[str], number: int) -> _Row:
    _, name, price_text, tax_text, active_text, date_text = cells
    unit_price = _parse_catalog_number(price_text)
    if unit_price is None or unit_price <= 0:
        raise _BrokenCatalog(f"row {number}: bad unit_price")
    tax_rate = _parse_catalog_number(tax_text)
    if tax_rate is None or tax_rate >= 100:
        raise _BrokenCatalog(f"row {number}: bad tax_rate")
    if active_text.lower() not in ("true", "false"):
        raise _BrokenCatalog(f"row {number}: bad active")
    effective_date = _parse_date(date_text)
    if effective_date is None:
        raise _BrokenCatalog(f"row {number}: bad effective_date")
    return _Row(name, unit_price, tax_rate, active_text.lower() == "true", effective_date)


def _parse_catalog_number(text: str) -> Decimal | None:
    """Digits, optionally a dot and 1 or 2 decimals. None if malformed."""
    if re.fullmatch(r"[0-9]+(\.[0-9]{1,2})?", text):
        return Decimal(text)
    return None
