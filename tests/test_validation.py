"""Tests for the independent quote checker.

Every expected figure here is typed by hand from docs/PRICING_SPEC.md, or
worked out in whole cents by a small helper in this file. Nothing comes from
the pricing engine: if the engine and the checker shared a mistake, tests
built from the engine would not notice it.
"""

import json
from datetime import date
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from fieldnote.validation import Problem, check_quote

REAL_CATALOG = Path(__file__).resolve().parent.parent / "data" / "catalog.csv"

HEADER = "id,name,unit_price,tax_rate,active,effective_date\n"

# A small catalog for testing the rules, so changing the real one breaks nothing here.
SMALL_CATALOG = HEADER + """\
HALF,Half cent part,5.00,6.50,true,2026-01-01
ODD,Odd price part,0.07,7.25,true,2026-01-01
FREE-TAX,Untaxed service,10,0,true,2026-01-01
MOVES,Old name,100.0,5,true,2026-01-01
MOVES,New name,110.00,6.00,true,2026-06-01
GONE,Discontinued part,50.00,6.50,true,2026-01-01
GONE,Discontinued part,50.00,6.50,false,2026-06-01
BACK,Returned part,50.00,6.50,FALSE,2026-01-01
BACK,Returned part,55.00,6.50,True,2026-06-01
LATER,Future part,70.00,6.50,true,2027-01-01
"""


@pytest.fixture(scope="module")
def small_catalog(tmp_path_factory):
    path = tmp_path_factory.mktemp("catalog") / "catalog.csv"
    path.write_text(SMALL_CATALOG, encoding="utf-8")
    return path


def line(product_id, name, quantity, unit_price, tax_rate, since, amount, tax, line_total):
    return {
        "product_id": product_id,
        "name": name,
        "quantity": quantity,
        "unit_price": unit_price,
        "tax_rate": tax_rate,
        "price_effective_date": since,
        "amount": amount,
        "tax": tax,
        "line_total": line_total,
    }


def example_a():
    """Example A of the spec, as a stored quote. A new copy each time."""
    return {
        "priced_on": "2026-11-14",
        "lines": [
            line("ARM-6KG", "Collaborative arm 6-axis 6 kg payload", 2, "18450.00", "6.50",
                 "2026-01-01", "36900.00", "2398.50", "39298.50"),
            line("WAR-ARM-2Y", "2-year extended warranty for collaborative arm", 1, "3600.00",
                 "6.50", "2026-01-01", "3600.00", "234.00", "3834.00"),
            line("SVC-SHIP", "Shipping and deployment per robot", 1, "2450.00", "0.00",
                 "2026-01-01", "2450.00", "0.00", "2450.00"),
        ],
        "total_before_tax": "42950.00",
        "total_tax": "2632.50",
        "subtotal": "45582.50",
        "discount": "2000.00",
        "grand_total": "43582.50",
        "has_discount": True,
    }


def one_line_quote(priced_on, quote_line):
    """A quote with one line and no discount: the line's figures are the totals."""
    return {
        "priced_on": priced_on,
        "lines": [quote_line],
        "total_before_tax": quote_line["amount"],
        "total_tax": quote_line["tax"],
        "subtotal": quote_line["line_total"],
        "discount": "0.00",
        "grand_total": quote_line["line_total"],
        "has_discount": False,
    }


def half_cent_quote():
    return one_line_quote(
        "2026-11-14",
        line("HALF", "Half cent part", 1, "5.00", "6.50", "2026-01-01", "5.00", "0.33", "5.33"),
    )


def fields_of(problems):
    return [problem.field for problem in problems]


# --- The worked examples in section 8 of the spec ----------------------------------


def test_example_a_is_correct():
    assert check_quote(example_a(), REAL_CATALOG) == []


def test_a_quote_read_back_from_json_is_correct():
    assert check_quote(json.loads(json.dumps(example_a())), REAL_CATALOG) == []


def test_example_b_tax_is_rounded_to_the_cent():
    quote = one_line_quote(
        "2026-11-14",
        line("GRIP-VAC-4", "Vacuum gripper with 4 suction cups", 1, "1875.50", "6.50",
             "2026-03-15", "1875.50", "121.91", "1997.41"),
    )
    assert check_quote(quote, REAL_CATALOG) == []


def test_example_c_half_a_cent_goes_up(small_catalog):
    assert check_quote(half_cent_quote(), small_catalog) == []


def test_example_c_bankers_rounding_is_caught(small_catalog):
    quote = one_line_quote(
        "2026-11-14",
        line("HALF", "Half cent part", 1, "5.00", "6.50", "2026-01-01", "5.00", "0.32", "5.32"),
    )
    assert check_quote(quote, small_catalog) == [
        Problem("lines[0].tax", "0.32", "0.33"),
        Problem("lines[0].line_total", "5.32", "5.33"),
        Problem("total_tax", "0.32", "0.33"),
        Problem("subtotal", "5.32", "5.33"),
        Problem("grand_total", "5.32", "5.33"),
    ]


ARM_NAME = "Collaborative arm 6-axis 6 kg payload"
ARM_2026 = line("ARM-6KG", ARM_NAME, 1, "18450.00", "6.50", "2026-01-01",
                "18450.00", "1199.25", "19649.25")
ARM_2027 = line("ARM-6KG", ARM_NAME, 1, "19200.00", "6.50", "2027-01-01",
                "19200.00", "1248.00", "20448.00")


@pytest.mark.parametrize("priced_on, right, wrong", [
    ("2026-12-31", ARM_2026, ARM_2027),
    ("2027-01-01", ARM_2027, ARM_2026),
])
def test_example_d_the_date_picks_the_row(priced_on, right, wrong):
    assert check_quote(one_line_quote(priced_on, right), REAL_CATALOG) == []
    problems = check_quote(one_line_quote(priced_on, wrong), REAL_CATALOG)
    assert Problem("lines[0].unit_price", wrong["unit_price"], right["unit_price"]) in problems
    assert Problem(
        "lines[0].price_effective_date",
        wrong["price_effective_date"],
        right["price_effective_date"],
    ) in problems


@pytest.mark.parametrize("priced_on, quote_line", [
    # Not available until 2027-02-01.
    ("2026-11-14", line("VIS-3D", "3D vision camera kit", 1, "5480.00", "6.50", "2027-02-01",
                        "5480.00", "356.20", "5836.20")),
    # Discontinued on 2026-09-01; the older active row must not be used.
    ("2026-10-01", line("GRIP-2F-50", "Two-finger electric gripper 50 mm stroke", 1, "2480.00",
                        "6.50", "2026-01-01", "2480.00", "161.20", "2641.20")),
])
def test_example_e_a_product_with_no_current_price_is_a_problem(priced_on, quote_line):
    problems = check_quote(one_line_quote(priced_on, quote_line), REAL_CATALOG)
    assert fields_of(problems) == ["lines[0].product_id"]
    assert problems[0].stored == quote_line["product_id"]


def test_example_e_a_discount_above_the_subtotal_is_a_problem():
    quote = one_line_quote(
        "2026-11-14",
        line("MNT-PED", "Steel robot pedestal mount", 1, "620.00", "6.50", "2026-01-01",
             "620.00", "40.30", "660.30"),
    )
    assert check_quote(quote, REAL_CATALOG) == []
    quote.update(discount="700.00", grand_total="-39.70", has_discount=True)
    assert check_quote(quote, REAL_CATALOG) == [
        Problem("discount", "700.00", "at most the subtotal, 660.30")
    ]


# --- Tampering: one thing changed at a time ----------------------------------------

LINE_CHANGES = {
    "name": "Another name",
    "unit_price": "18450.01",
    "tax_rate": "6.51",
    "price_effective_date": "2026-01-02",
    "amount": "36900.01",
    "tax": "2398.51",
    "line_total": "39298.49",
}


@pytest.mark.parametrize("number", [0, 1, 2])
@pytest.mark.parametrize("field, changed", LINE_CHANGES.items())
def test_one_changed_figure_on_a_line_is_reported_alone(number, field, changed):
    quote = example_a()
    correct = quote["lines"][number][field]
    quote["lines"][number][field] = changed
    assert check_quote(quote, REAL_CATALOG) == [
        Problem(f"lines[{number}].{field}", changed, correct)
    ]


@pytest.mark.parametrize("field, changed", [
    ("total_before_tax", "42950.01"),
    ("total_tax", "2632.49"),
    ("subtotal", "45582.51"),
    ("grand_total", "43582.49"),
    ("has_discount", False),
])
def test_one_changed_total_is_reported_alone(field, changed):
    quote = example_a()
    correct = quote[field]
    quote[field] = changed
    assert check_quote(quote, REAL_CATALOG) == [Problem(field, changed, correct)]


def test_a_changed_quantity_is_caught():
    quote = example_a()
    quote["lines"][1]["quantity"] = 2
    assert check_quote(quote, REAL_CATALOG) == [
        Problem("lines[1].amount", "3600.00", "7200.00"),
        Problem("lines[1].tax", "234.00", "468.00"),
        Problem("lines[1].line_total", "3834.00", "7668.00"),
        Problem("total_before_tax", "42950.00", "46550.00"),
        Problem("total_tax", "2632.50", "2866.50"),
        Problem("subtotal", "45582.50", "49416.50"),
        Problem("grand_total", "43582.50", "47416.50"),
    ]


def test_a_changed_discount_is_caught():
    quote = example_a()
    quote["discount"] = "2000.01"
    assert check_quote(quote, REAL_CATALOG) == [Problem("grand_total", "43582.50", "43582.49")]


@pytest.mark.parametrize("discount, grand_total, has_discount", [
    ("0.00", "45582.50", False),
    ("0.01", "45582.49", True),
    ("45582.50", "0.00", True),  # the whole subtotal is the largest discount allowed
])
def test_has_discount_must_say_whether_there_is_a_discount(discount, grand_total, has_discount):
    # has_discount decides whether the quote needs approval (section 6).
    quote = example_a()
    quote.update(discount=discount, grand_total=grand_total, has_discount=has_discount)
    assert check_quote(quote, REAL_CATALOG) == []
    quote["has_discount"] = not has_discount
    assert check_quote(quote, REAL_CATALOG) == [
        Problem("has_discount", not has_discount, has_discount)
    ]


def test_removing_a_line_is_caught():
    quote = example_a()
    del quote["lines"][2]
    assert fields_of(check_quote(quote, REAL_CATALOG)) == [
        "total_before_tax", "subtotal", "grand_total",
    ]


# --- Which catalog row applies -------------------------------------------------------


def test_the_price_name_and_tax_all_come_from_the_row_that_applies(small_catalog):
    before = line("MOVES", "Old name", 1, "100.00", "5.00", "2026-01-01",
                  "100.00", "5.00", "105.00")
    after = line("MOVES", "New name", 1, "110.00", "6.00", "2026-06-01",
                 "110.00", "6.60", "116.60")
    assert check_quote(one_line_quote("2026-05-31", before), small_catalog) == []
    assert check_quote(one_line_quote("2026-06-01", after), small_catalog) == []
    assert "lines[0].name" in fields_of(
        check_quote(one_line_quote("2026-06-01", before), small_catalog)
    )


def test_a_product_can_be_quoted_before_it_is_discontinued_but_not_after(small_catalog):
    gone = line("GONE", "Discontinued part", 1, "50.00", "6.50", "2026-01-01",
                "50.00", "3.25", "53.25")
    assert check_quote(one_line_quote("2026-05-31", gone), small_catalog) == []
    assert check_quote(one_line_quote("2026-06-01", gone), small_catalog) == [
        Problem("lines[0].product_id", "GONE",
                "a product that is still sold (discontinued on 2026-06-01)")
    ]


def test_a_product_can_come_back(small_catalog):
    back = line("BACK", "Returned part", 1, "55.00", "6.50", "2026-06-01",
                "55.00", "3.58", "58.58")
    assert check_quote(one_line_quote("2026-06-01", back), small_catalog) == []
    assert fields_of(check_quote(one_line_quote("2026-05-31", back), small_catalog)) == [
        "lines[0].product_id"
    ]


@pytest.mark.parametrize("product_id", ["NOPE", "half", "HALF ", " HALF", "", None, 5, ["HALF"]])
def test_a_product_id_must_match_the_catalog_exactly(small_catalog, product_id):
    quote = half_cent_quote()
    quote["lines"][0]["product_id"] = product_id
    problems = check_quote(quote, small_catalog)
    assert fields_of(problems) == ["lines[0].product_id"]
    assert problems[0].stored == product_id


def test_a_line_with_no_price_does_not_hide_a_problem_on_another_line():
    quote = example_a()
    quote["lines"][0]["product_id"] = "NOPE"
    quote["lines"][2]["tax"] = "0.01"
    assert fields_of(check_quote(quote, REAL_CATALOG)) == ["lines[0].product_id", "lines[2].tax"]


def test_the_same_product_may_be_on_two_lines(small_catalog):
    # Each line is rounded on its own: 0.33 + 0.33, not the tax on 10.00 (0.65).
    quote = half_cent_quote()
    quote["lines"].append(dict(quote["lines"][0]))
    quote.update(total_before_tax="10.00", total_tax="0.66", subtotal="10.66",
                 grand_total="10.66")
    assert check_quote(quote, small_catalog) == []


def test_a_very_large_quantity_is_still_exact(small_catalog):
    # Python's Decimal quietly rounds after 28 digits unless told otherwise.
    quantity = 10**40 + 1
    quote = one_line_quote(
        "2026-11-14",
        line("FREE-TAX", "Untaxed service", quantity, "10.00", "0.00", "2026-01-01",
             f"{quantity * 10}.00", "0.00", f"{quantity * 10}.00"),
    )
    assert check_quote(quote, small_catalog) == []
    quote["lines"][0]["amount"] = f"{quantity * 10 + 1}.00"
    assert fields_of(check_quote(quote, small_catalog)) == ["lines[0].amount"]


# --- Malformed and missing data is a problem, never a crash --------------------------


@pytest.mark.parametrize("quote", [None, [], "text", 5, True])
def test_something_that_is_not_a_quote_is_a_problem(quote):
    assert fields_of(check_quote(quote, REAL_CATALOG)) == ["quote"]


@pytest.mark.parametrize("field", list(example_a()))
def test_a_missing_quote_field_is_a_problem(field):
    quote = example_a()
    del quote[field]
    problems = check_quote(quote, REAL_CATALOG)
    assert problems[0].field == field
    assert problems[0].stored is None


@pytest.mark.parametrize("field", list(ARM_2026))
def test_a_missing_line_field_is_a_problem(field):
    quote = example_a()
    del quote["lines"][1][field]
    problems = check_quote(quote, REAL_CATALOG)
    assert fields_of(problems) == [f"lines[1].{field}"]
    assert problems[0].stored is None


def test_extra_fields_are_problems():
    quote = example_a()
    quote["note"] = "call me"
    quote["lines"][0]["discount"] = "5.00"
    assert check_quote(quote, REAL_CATALOG) == [
        Problem("note", "call me", "no such field"),
        Problem("lines[0].discount", "5.00", "no such field"),
    ]


@pytest.mark.parametrize("lines", [None, [], {}, "ARM-6KG", 3])
def test_a_quote_needs_a_list_of_lines(lines):
    quote = example_a()
    quote["lines"] = lines
    assert fields_of(check_quote(quote, REAL_CATALOG)) == ["lines"]


@pytest.mark.parametrize("bad_line", [None, "ARM-6KG", 3, ["ARM-6KG", 2]])
def test_a_line_that_is_not_a_record_is_a_problem(bad_line):
    quote = example_a()
    quote["lines"][1] = bad_line
    assert fields_of(check_quote(quote, REAL_CATALOG)) == ["lines[1]"]


@pytest.mark.parametrize("quantity", [0, -1, 2.0, 1.5, "2", True, None, [2]])
def test_a_quantity_must_be_a_whole_number_of_at_least_one(quantity):
    quote = example_a()
    quote["lines"][0]["quantity"] = quantity
    assert check_quote(quote, REAL_CATALOG) == [
        Problem("lines[0].quantity", quantity, "a whole number of at least 1")
    ]


def test_true_is_not_a_quantity_of_one():
    # In Python, True == 1. Line 2 of Example A has a quantity of 1.
    quote = example_a()
    quote["lines"][1]["quantity"] = True
    assert fields_of(check_quote(quote, REAL_CATALOG)) == ["lines[1].quantity"]


@pytest.mark.parametrize("priced_on", [
    None, "", "2026-02-30", "20261114", "2026-W46-6", "14/11/2026", "2026-11-14T00:00:00",
    "2026-11-14\n", " 2026-11-14", 20261114, date(2026, 11, 14), "\u0662\u0660\u0662\u0666-11-14",
])
def test_a_bad_quote_date_is_a_problem(priced_on):
    quote = example_a()
    quote["priced_on"] = priced_on
    assert check_quote(quote, REAL_CATALOG) == [
        Problem("priced_on", priced_on, "a date written YYYY-MM-DD")
    ]


@pytest.mark.parametrize("written", [
    "36900", "36900.0", "36900.000", "36,900.00", "$36900.00", "36900.00 ", "3.69E+4",
    36900.0, 36900, None, ["36900.00"],
])
def test_a_figure_must_be_text_with_two_decimals(written):
    quote = example_a()
    quote["lines"][0]["amount"] = written
    assert check_quote(quote, REAL_CATALOG) == [Problem("lines[0].amount", written, "36900.00")]


@pytest.mark.parametrize("discount", [
    None, "", "abc", "NaN", "Infinity", "-1.00", "+1.00", "2000", "2000.0", "2000.000", "2,000.00",
    "2000.00\n", "2E3", 2000, 2000.0, True, ["2000.00"], "\u0662.\u0660\u0660",
])
def test_a_badly_written_discount_is_a_problem(discount):
    quote = example_a()
    quote["discount"] = discount
    assert check_quote(quote, REAL_CATALOG) == [
        Problem("discount", discount, "a dollar amount of at least 0.00 with two decimals")
    ]


@pytest.mark.parametrize("value", [1, "true", "True", None])
def test_has_discount_must_be_true_or_false(value):
    quote = example_a()
    quote["has_discount"] = value
    assert check_quote(quote, REAL_CATALOG) == [Problem("has_discount", value, True)]


# --- A broken catalog: nothing can be checked, so the quote does not pass --------------

GOOD_ROW = "HALF,Half cent part,5.00,6.50,true,2026-01-01\n"


def check_with_catalog(tmp_path, content):
    path = tmp_path / "catalog.csv"
    path.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))
    return check_quote(half_cent_quote(), path)


def test_the_good_row_used_below_really_is_good(tmp_path):
    assert check_with_catalog(tmp_path, HEADER + GOOD_ROW) == []


def test_a_missing_catalog_file_is_a_problem(tmp_path):
    assert fields_of(check_quote(half_cent_quote(), tmp_path / "none.csv")) == ["catalog"]


@pytest.mark.parametrize("content", [
    "",
    GOOD_ROW,  # no header
    HEADER.replace("tax_rate", "tax") + GOOD_ROW,
    b"\xff\xfe" + (HEADER + GOOD_ROW).encode(),  # not UTF-8
    HEADER + GOOD_ROW + 'X,"never closed,5.00,6.50,true,2026-01-01\n',
    HEADER + GOOD_ROW + 'X,"Part" two,5.00,6.50,true,2026-01-01\n',
], ids=["empty", "no header", "wrong column", "not utf-8", "open quote", "text after a quote"])
def test_an_unreadable_catalog_is_a_problem(tmp_path, content):
    assert fields_of(check_with_catalog(tmp_path, content)) == ["catalog"]


@pytest.mark.parametrize("bad_row", [
    "X,Part,5.00,6.50,true",                 # a column is missing
    "X,Part,5.00,6.50,true,2026-01-01,more",  # one too many
    "X,Part,0.00,6.50,true,2026-01-01",      # the price must be above 0
    "X,Part,-5.00,6.50,true,2026-01-01",
    "X,Part,5.001,6.50,true,2026-01-01",
    "X,Part,5.,6.50,true,2026-01-01",
    "X,Part,NaN,6.50,true,2026-01-01",
    "X,Part,,6.50,true,2026-01-01",
    "X,Part,5.00,100,true,2026-01-01",       # the tax must be below 100
    "X,Part,5.00,-1,true,2026-01-01",
    "X,Part,5.00,6.505,true,2026-01-01",
    "X,Part,5.00,6.50%,true,2026-01-01",
    "X,Part,5.00,6.50,yes,2026-01-01",
    "X,Part,5.00,6.50,,2026-01-01",
    "X,Part,5.00,6.50,true,2026-02-30",
    "X,Part,5.00,6.50,true,20260101",
    "HALF,Half cent part,6.00,6.50,true,2026-01-01",  # two rows on one date
])
def test_a_broken_catalog_row_is_a_problem(tmp_path, bad_row):
    problems = check_with_catalog(tmp_path, HEADER + GOOD_ROW + bad_row + "\n")
    assert fields_of(problems) == ["catalog"]
    assert "row 3" in problems[0].expected


# --- Random quotes ---------------------------------------------------------------------

# id, name, price in cents, tax in hundredths of a percent, date: rows of SMALL_CATALOG
PRODUCTS = [
    ("HALF", "Half cent part", 500, 650, "2026-01-01"),
    ("ODD", "Odd price part", 7, 725, "2026-01-01"),
    ("FREE-TAX", "Untaxed service", 1000, 0, "2026-01-01"),
    ("MOVES", "New name", 11000, 600, "2026-06-01"),
]


def text(cents):
    return f"{cents // 100}.{cents % 100:02d}"


def build_quote(items, discount_part, priced_on):
    """A correct quote, worked out in whole cents. discount_part is 0 to 100,
    the share of the subtotal taken off."""
    lines, before_tax, total_tax = [], 0, 0
    for (product_id, name, price, rate, since), quantity in items:
        amount = price * quantity
        tax = (amount * rate + 5000) // 10000  # adding half a cent, then cutting, is half-up
        lines.append(line(product_id, name, quantity, text(price), text(rate), since,
                          text(amount), text(tax), text(amount + tax)))
        before_tax += amount
        total_tax += tax
    subtotal = before_tax + total_tax
    discount = subtotal * discount_part // 100
    return {
        "priced_on": priced_on.isoformat(),
        "lines": lines,
        "total_before_tax": text(before_tax),
        "total_tax": text(total_tax),
        "subtotal": text(subtotal),
        "discount": text(discount),
        "grand_total": text(subtotal - discount),
        "has_discount": discount > 0,
    }


quotes = st.builds(
    build_quote,
    st.lists(st.tuples(st.sampled_from(PRODUCTS), st.integers(1, 5000)), min_size=1, max_size=6),
    st.integers(0, 100),
    st.dates(date(2026, 6, 1), date(2030, 1, 1)),
)


@given(quotes)
def test_every_correct_quote_passes(small_catalog, quote):
    assert check_quote(quote, small_catalog) == []


@given(quotes, st.data())
def test_one_cent_off_anywhere_is_caught(small_catalog, quote, data):
    number = data.draw(st.integers(0, len(quote["lines"]) - 1))
    places = [(quote, field, field) for field in
              ("total_before_tax", "total_tax", "subtotal", "grand_total")]
    places += [(quote["lines"][number], field, f"lines[{number}].{field}") for field in
               ("unit_price", "tax_rate", "amount", "tax", "line_total")]
    record, field, label = data.draw(st.sampled_from(places))
    correct = record[field]
    record[field] = text(int(correct.replace(".", "")) + 1)
    assert check_quote(quote, small_catalog) == [Problem(label, record[field], correct)]


json_values = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats() | st.text(),
    lambda inner: st.lists(inner) | st.dictionaries(st.text(), inner),
    max_leaves=5,
)


@given(quotes, json_values, st.data())
def test_no_value_anywhere_can_crash_the_checker(small_catalog, quote, value, data):
    record = data.draw(st.sampled_from([quote, quote["lines"][0]]))
    record[data.draw(st.sampled_from(sorted(record)))] = value
    assert isinstance(check_quote(quote, small_catalog), list)
