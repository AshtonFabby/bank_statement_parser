"""Regression tests for African Bank Business Transactional and legacy statements."""

import io

import pymupdf

from parsers import detect_bank, get_parser_by_id
from services.verification import verify_and_correct


def _make_business_statement_pdf() -> bytes:
    """Build a synthetic African Bank Business Transactional Account PDF."""
    with pymupdf.open() as doc:
        p1 = doc.new_page(width=595, height=842)
        # Top banner (must be ignored by transaction table parser)
        p1.insert_text((48.8, 42), "African Bank", fontsize=8)
        p1.insert_text((48.8, 52), "01/08/2026", fontsize=8)
        p1.insert_text((48.8, 62), "Branch Code", fontsize=8)
        p1.insert_text((48.8, 72), "584000", fontsize=8)

        # Product info block
        p1.insert_text((48.8, 220), "STATEMENT FOR THE PERIOD:", fontsize=9)
        p1.insert_text((48.8, 232), "2026/07/01 to 2026/07/31", fontsize=9)
        p1.insert_text((48.8, 250), "Account Number:", fontsize=9)
        p1.insert_text((48.8, 262), "84000002573", fontsize=9)
        p1.insert_text((48.8, 276), "Account Type:", fontsize=9)
        p1.insert_text((48.8, 288), "Business", fontsize=9)
        p1.insert_text((48.8, 298), "Transactional", fontsize=9)
        p1.insert_text((48.8, 308), "Account", fontsize=9)
        p1.insert_text((48.8, 322), "ACCOUNT SUMMARY:", fontsize=9)
        p1.insert_text((48.8, 334), "Current Balance", fontsize=9)
        p1.insert_text((530.0, 334), "305,00", fontsize=9)

        # Column headers matching Business Transactional x-coordinates
        p1.insert_text((42.0, 514), "TRANSACTION", fontsize=8)
        p1.insert_text((61.0, 524), "DATE", fontsize=8)
        p1.insert_text((119.0, 519), "TRANSACTION DETAILS", fontsize=8)
        p1.insert_text((349.0, 519), "FEES", fontsize=8)
        p1.insert_text((419.0, 519), "AMOUNT", fontsize=8)
        p1.insert_text((489.0, 519), "BALANCE", fontsize=8)

        # Page 1 rows
        p1.insert_text((56.8, 544), "01/07/2026", fontsize=8)
        p1.insert_text((119.0, 544), "BALANCE BROUGHT FORWARD", fontsize=8)
        p1.insert_text((536.0, 544), "5 193,00", fontsize=8)

        p1.insert_text((56.8, 558), "01/07/2026", fontsize=8)
        p1.insert_text((119.0, 558), "MONTHLY ACCOUNT FEE", fontsize=8)
        p1.insert_text((388.0, 558), "-49,00", fontsize=8)
        p1.insert_text((536.0, 558), "5 144,00", fontsize=8)

        p1.insert_text((56.8, 572), "01/07/2026", fontsize=8)
        p1.insert_text((119.0, 572), "IMMEDIATE FUNDS TRANSFER REF 1521 DEEP", fontsize=8)
        p1.insert_text((446.0, 572), "-5 000,00", fontsize=8)
        p1.insert_text((545.0, 572), "144,00", fontsize=8)
        # Wrapped description continuation line
        p1.insert_text((119.0, 583), "CLEANING", fontsize=8)

        p1.insert_text((56.8, 597), "03/07/2026", fontsize=8)
        p1.insert_text((119.0, 597), "REAL TIME PAYMENT [01] INSTALMENT", fontsize=8)
        p1.insert_text((448.0, 597), "83 550,00", fontsize=8)
        p1.insert_text((532.0, 597), "83 694,00", fontsize=8)

        # Page 1 footer
        p1.insert_text((48.8, 790), "* All fees are inclusive of VAT", fontsize=7)
        p1.insert_text((48.8, 800), "African Bank Limited - Registration Number 2014/176899/06", fontsize=7)

        # Page 2 without repeated column header
        p2 = doc.new_page(width=595, height=842)
        p2.insert_text((48.8, 42), "African Bank", fontsize=8)
        p2.insert_text((48.8, 52), "01/08/2026", fontsize=8)
        p2.insert_text((48.8, 62), "Branch Code", fontsize=8)
        p2.insert_text((48.8, 72), "584000", fontsize=8)

        p2.insert_text((56.8, 124), "03/07/2026", fontsize=8)
        p2.insert_text((119.0, 124), "NON-RECURRING INTER ACCOUNT TRANSFER FEE", fontsize=8)
        p2.insert_text((388.0, 124), "-5,00", fontsize=8)
        p2.insert_text((532.0, 124), "83 689,00", fontsize=8)

        p2.insert_text((56.8, 138), "31/07/2026", fontsize=8)
        p2.insert_text((119.0, 138), "INTEREST RATE CHANGE", fontsize=8)
        p2.insert_text((532.0, 138), "83 689,00", fontsize=8)

        p2.insert_text((56.8, 152), "31/07/2026", fontsize=8)
        p2.insert_text((119.0, 152), "BALANCE AS AT 31 JUL 2026", fontsize=8)
        p2.insert_text((532.0, 152), "83 689,00", fontsize=8)

        p2.insert_text((48.8, 790), "* All fees are inclusive of VAT", fontsize=7)
        p2.insert_text((48.8, 800), "African Bank Limited - Registration Number 2014/176899/06", fontsize=7)

        return doc.tobytes()


def _make_legacy_statement_pdf() -> bytes:
    """Build a synthetic legacy YYYY/MM/DD African Bank statement PDF."""
    lines = [
        "African Bank",
        "Account Number 20008855885",
        "Account Type Savings Pocket",
        "TRANSACTION DATE TRANSACTION DETAILS BANK CHARGES AMOUNT BALANCE",
        "Opening Balance 0.00",
        "2025/04/01 Credit Interest 35.76 35.76",
        "2025/04/02 Cash Withdrawal -0.60 -20.00 15.16",
    ]
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_text((50, 60), "\n".join(lines), fontsize=10)
        return doc.tobytes()


def test_business_transactional_account_parses_and_verifies():
    pdf_bytes = _make_business_statement_pdf()
    assert detect_bank(pdf_bytes) == "african_bank"

    parser = get_parser_by_id("african_bank", io.BytesIO(pdf_bytes))
    assert parser is not None
    account, df = parser.parse()

    assert account.bank == "African Bank"
    assert account.account_number == "84000002573"
    assert account.account_type == "Business Transactional Account"
    assert account.declared_totals is not None
    assert account.declared_totals.opening_balance == 5193.00
    assert account.declared_totals.closing_balance == 83689.00

    assert len(df) == 5
    assert list(df["Description"]) == [
        "Opening Balance",
        "MONTHLY ACCOUNT FEE",
        "IMMEDIATE FUNDS TRANSFER REF 1521 DEEP CLEANING",
        "REAL TIME PAYMENT [01] INSTALMENT",
        "NON-RECURRING INTER ACCOUNT TRANSFER FEE",
    ]
    assert list(df["Debit"]) == [0.0, 49.0, 5000.0, 0.0, 5.0]
    assert list(df["Credit"]) == [0.0, 0.0, 0.0, 83550.0, 0.0]

    _, vr = verify_and_correct(
        df,
        filename="jul.pdf",
        bank_name=account.bank,
        bank_id="african_bank",
        account_number=account.account_number,
        declared_totals=account.declared_totals,
    )
    assert vr.accuracy_percentage == 100.0
    assert vr.failing_transactions == 0
    assert vr.declared_totals_match is True


def test_legacy_savings_pocket_format_remains_supported():
    pdf_bytes = _make_legacy_statement_pdf()
    assert detect_bank(pdf_bytes) == "african_bank"

    parser = get_parser_by_id("african_bank", io.BytesIO(pdf_bytes))
    assert parser is not None
    account, df = parser.parse()

    assert account.account_number == "20008855885"
    assert account.account_type == "Savings Pocket"
    assert len(df) == 3
    assert df.iloc[1]["Credit"] == 35.76
    assert df.iloc[2]["Debit"] == 20.60

    _, vr = verify_and_correct(
        df,
        filename="legacy.pdf",
        bank_name=account.bank,
        bank_id="african_bank",
        account_number=account.account_number,
    )
    assert vr.accuracy_percentage == 100.0
    assert vr.failing_transactions == 0
