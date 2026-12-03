"""Regression tests for ABSA Transaction History parsing."""

import pytest

from main import _build_parse_json_sync
from parsers.absa import ABSAParser
from services.verification import verify_and_correct

PAGE_1 = """\
Transaction History (2026-05-31 18:45:37)
PIMMS GROUP (PTY) LTD ABSA
POSTNET SUITE 257, PRIVATE BAG X18 4051858858
NORTH RIDING PIMMS GROUP
2162
Current balance R 155,503.02
Available Balance as at R 155,353.02
Uncleared Cheques R 0.00
Statement for Period 2026-04-01 - 2026-05-31
Date: Transaction Description Amount Balance
Balance Brought Forward 195,372.86
2026-04-01 MONTHLY ACC FEE -115.00 195,257.86
2026-04-01 DIGITAL PAYMENT DT -20,000.00 175,257.86
( 10,00 ) ABSA BANK
VERONIQUE TOP UP CC
2026-04-01 PROOF OF PMT EMAIL 0.00 175,257.86
( 1,25 )
2026-04-01 ACB DEBIT:EXTERNAL -1,000.00 174,257.86
( 19,75 ) GLACIER
09880865687555606433
2026-04-30 DIGITAL TRANSF CR 40-9676-5222 200,000.00 374,257.86
2026-05-07 DIGITAL TRANSF CR 40-8556-7043 400,000.00 774,257.86
2026-05-30 PayShap Ext Credit Ik Pay 355891 229.56 774,487.42
2026-05-31 06:45:37 Page 1 of 2
"""

PAGE_2 = """\
Date: Transaction Description Amount Balance
2026-05-31 ACB DEBIT:INTERNAL (EFFEC -13,976.01 760,511.41
30052026) PIMMS GROUABSA FLEET
2026-05-31 CARD FEE -R4 482.32 756,029.09
2026-05-31 REBATE R5 300.00 761,329.09
Balance Carried Forward 761,329.09
2026-05-31 06:45:37 Page 2 of 2
"""


def _make_parser(pages):
    parser = ABSAParser.__new__(ABSAParser)
    parser._extract_first_page_text = lambda: pages[0]
    parser._iterate_pages = lambda: iter(pages)
    return parser


def test_account_number_extracted_from_two_column_header():
    parser = _make_parser([PAGE_1, PAGE_2])
    info = parser.extract_account_info()
    assert info.account_number == "4051858858"
    assert info.account_type == "Current Account"


def test_trailing_digits_and_space_separated_r_amounts():
    parser = _make_parser([PAGE_1, PAGE_2])
    df = parser._extract_transactions_th()
    _, vr = verify_and_correct(df, filename="th.pdf", bank_name="ABSA", bank_id="absa")

    assert vr.accuracy_percentage == pytest.approx(100.0)
    assert vr.failing_transactions == 0

    by_date = df[df["Date"] != ""].reset_index(drop=True)
    # Trailing digits before credit amounts must stay in Description, not Credit.
    assert by_date.loc[4, "Description"] == "DIGITAL TRANSF CR 40-9676-5222"
    assert by_date.loc[4, "Credit"] == pytest.approx(200000.00)
    assert by_date.loc[5, "Description"] == "DIGITAL TRANSF CR 40-8556-7043"
    assert by_date.loc[5, "Credit"] == pytest.approx(400000.00)
    assert by_date.loc[6, "Description"] == "PayShap Ext Credit Ik Pay 355891"
    assert by_date.loc[6, "Credit"] == pytest.approx(229.56)
    # R-prefixed space-thousands amounts still parse cleanly.
    assert by_date.loc[8, "Debit"] == pytest.approx(4482.32)
    assert by_date.loc[9, "Credit"] == pytest.approx(5300.00)


def test_multiline_continuations_and_footer_filtering():
    parser = _make_parser([PAGE_1, PAGE_2])
    df = parser._extract_transactions_th()
    tx = df[df["Date"] != ""].reset_index(drop=True)

    assert tx.loc[1, "Description"] == "DIGITAL PAYMENT DT ABSA BANK VERONIQUE TOP UP CC"
    assert tx.loc[2, "Description"] == "PROOF OF PMT EMAIL"
    assert tx.loc[3, "Description"] == "ACB DEBIT:EXTERNAL GLACIER 09880865687555606433"
    assert tx.loc[7, "Description"] == "ACB DEBIT:INTERNAL (EFFEC 30052026) PIMMS GROUABSA FLEET"
    assert not any("Page " in d or "Balance Carried" in d for d in tx["Description"])


def test_overlapping_absa_th_months_deduplicate_with_account_number():
    p1 = _make_parser([
        """\
Transaction History (2026-07-01 06:45:01)
PIMMS GROUP (PTY) LTD ABSA
POSTNET SUITE 257, PRIVATE BAG X18 4051858858
Statement for Period 2026-06-01 - 2026-07-01
Date: Transaction Description Amount Balance
Balance Brought Forward 1000.00
2026-06-30 PAYMENT -100.00 900.00
2026-07-01 MONTHLY ACC FEE -115.00 785.00
Balance Carried Forward 785.00
"""
    ])
    p2 = _make_parser([
        """\
Transaction History (2026-08-01 12:36:36)
PIMMS GROUP (PTY) LTD ABSA
POSTNET SUITE 257, PRIVATE BAG X18 4051858858
Statement for Period 2026-07-01 - 2026-08-01
Date: Transaction Description Amount Balance
Balance Brought Forward 900.00
2026-07-01 MONTHLY ACC FEE -115.00 785.00
2026-07-02 PAYMENT 2 -50.00 735.00
Balance Carried Forward 735.00
"""
    ])
    info1 = p1.extract_account_info()
    df1 = p1._extract_transactions_th()
    info2 = p2.extract_account_info()
    df2 = p2._extract_transactions_th()

    results = [
        {
            "filename": "5_Jun.pdf", "error": None,
            "bank_name": info1.bank, "bank_id": "absa",
            "account_number": info1.account_number, "df": df1,
        },
        {
            "filename": "6_Jul.pdf", "error": None,
            "bank_name": info2.bank, "bank_id": "absa",
            "account_number": info2.account_number, "df": df2,
        },
    ]
    response = _build_parse_json_sync(results, 2)
    assert response["duplicates_removed"] == 1
    assert len(response["transactions"]) == 3
