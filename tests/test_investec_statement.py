"""Regression tests for Investec Business/Call-Deposit parsing."""

import pytest

from parsers.investec import InvestecParser
from services.verification import verify_and_correct

SPACED_PAGE_1 = """\
30 September 2026
PIMMS Group Johannesburg (Pty) Ltd ACCOUNT STATEMENT Page 1 of 2
Postnet Suite 257 Tax invoice number 26000057
Statement date 30 Sep 2026 Account number 1300593434580
Statement period 01 Sep - 30 Sep 2026 Account type Investec Business Account
Currency South African Rand Branch code 580105
Electronic account number 40005066164
Capital Interest
Date Description Amount Balance Rate% Days Amount Balance
1SEP2026 OPENING BALANCE 5,000.00DR
1SEP2026 INTEREST ADVISED 11.500000CR 1 10.00DR 10.00DR
28SEP2026 REVISED INTEREST 0.00 1.00DR 1.00DR
1SEP2026 EFT Transaction 1,000.00DR 6,000.00DR
FBCC2611818487
"""

SPACED_PAGE_2 = """\
30 September 2026
PIMMS Group Johannesburg (Pty) Ltd ACCOUNT STATEMENT Page 2 of 2
Postnet Suite 257 Tax invoice number 26000057
Statement date 30 Sep 2026 Account number 1300593434580
Statement period 01 Sep - 30 Sep 2026 Account type Investec Business Account
Currency South African Rand Branch code 580105
Electronic account number 40005066164
Capital Interest
Date Description Amount Balance Rate% Days Amount Balance
40005048616
Alpha Plast
30SEP2026 EFT Transaction 2,000.00CR 4,000.00DR
FBCC2611820475
30SEP2026 CLOSING BALANCE 4,000.00DR ACCRUED 150.00DR
30SEP2026 INTEREST ACCRUED 150.00DR
CLOSING BALANCE INCLUDING INTEREST 4,150.00DR
Should you disagree with the information disclosed above,please contact Lineshree Naidoo
of PWC our external auditors at lineshree.naidoo@pwc.com
Investec Bank Limited, registration number 1969/004763/06, an Authorised Financial Services Provider
Provider, and a member of the JSE. Investec is committed to the Code of Banking Practice
are available on request or visit Investec COBP. .
"""

SQUISHED_PAGE_1 = """\
31May2026
PIMMSGroupJohannesburg(Pty)Ltd ACCOUNTSTATEMENT Page1of1
Accountnumber 1300593434580
Electronicaccountnumber 40005066164
Capital Interest
Date Description Amount Balance Rate% Days Amount Balance
1MAY2026 OPENINGBALANCE 1,000.00CR
2MAY2026 EFTTransaction 500.00CR 1,500.00CR
TXI237520508
31MAY2026 CLOSINGBALANCE 1,500.00CR ACCRUED 50.00DR
31MAY2026 INTERESTACCRUED 50.00DR
CLOSINGBALANCEINCLUDINGINTEREST 1,450.00CR
"""


def _make_parser(pages):
    parser = InvestecParser.__new__(InvestecParser)
    parser._get_page_texts = lambda: pages
    parser._extract_first_page_text = lambda: pages[0]
    return parser


def test_spaced_and_squished_electronic_account_route_to_call_deposit():
    for pages in ([SPACED_PAGE_1, SPACED_PAGE_2], [SQUISHED_PAGE_1]):
        parser = _make_parser(pages)
        assert parser._detect_statement_format() == "call_deposit"


def test_repeating_headers_and_cross_page_wraps_are_clean():
    parser = _make_parser([SPACED_PAGE_1, SPACED_PAGE_2])
    df = parser.extract_transactions()
    tx = df[df["Description"] != "Opening Balance"].reset_index(drop=True)

    # Page 1 last tx absorbs wrapped reference lines from top of Page 2.
    assert tx.loc[0, "Description"] == "EFT Transaction FBCC2611818487 40005048616 Alpha Plast"
    # Page 2 first tx does NOT contain repeating statement headers or Page 1's ref.
    assert tx.loc[1, "Description"] == "EFT Transaction FBCC2611820475"
    for desc in tx["Description"]:
        assert "ACCOUNT STATEMENT" not in desc
        assert "Tax invoice" not in desc
        assert "Electronic account" not in desc
        assert "Investec Bank Limited" not in desc
        assert "Code of Banking Practice" not in desc


def test_capitalized_interest_accrued_dr_and_cr_balances_reconcile():
    parser_dr = _make_parser([SPACED_PAGE_1, SPACED_PAGE_2])
    df_dr = parser_dr.extract_transactions()
    _, vr_dr = verify_and_correct(df_dr, filename="dr.pdf", bank_name="Investec", bank_id="investec")

    assert vr_dr.accuracy_percentage == pytest.approx(100.0)
    assert df_dr.iloc[-1]["Description"] == "Interest Accrued"
    assert df_dr.iloc[-1]["Debit"] == pytest.approx(150.00)
    assert df_dr.iloc[-1]["Balance"] == pytest.approx(-4150.00)

    parser_cr = _make_parser([SQUISHED_PAGE_1])
    df_cr = parser_cr.extract_transactions()
    _, vr_cr = verify_and_correct(df_cr, filename="cr.pdf", bank_name="Investec", bank_id="investec")

    assert vr_cr.accuracy_percentage == pytest.approx(100.0)
    assert df_cr.iloc[-1]["Description"] == "Interest Accrued"
    assert df_cr.iloc[-1]["Debit"] == pytest.approx(50.00)
    assert df_cr.iloc[-1]["Balance"] == pytest.approx(1450.00)


def test_non_capitalized_interest_rows_stay_excluded():
    page_with_standalone_interest = """\
30 September 2026
Account number 1300593434580
Electronic account number 40005066164
Date Description Amount Balance Rate% Days Amount Balance
1SEP2026 OPENING BALANCE 5,000.00DR
1SEP2026 INTEREST ADVISED 11.500000CR 1 10.00DR 10.00DR
28SEP2026 REVISED INTEREST 0.00 1.00DR 1.00DR
29SEP2026 INTEREST ACCRUED 12.34DR
30SEP2026 CLOSING BALANCE 5,000.00DR
"""
    parser = _make_parser([page_with_standalone_interest])
    df = parser.extract_transactions()
    assert len(df) == 1
    assert df.iloc[0]["Description"] == "Opening Balance"
