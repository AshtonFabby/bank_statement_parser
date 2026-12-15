"""Description-column history exports with variable-precision balances."""

import io

import pytest
from reportlab.pdfgen import canvas

from parsers import get_parser
from conftest import load_statement


def history_pdf():
    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=(600, 800))

    def header():
        pdf.setFont("Helvetica", 7)
        pdf.drawString(25, 780, "www.standardbank.co.za Transaction History Statement")
        pdf.drawString(25, 760, "Account number: 12 345 678 9")
        pdf.drawString(25, 745, "Product name: BUSINESS CURRENT ACCOUNT")
        pdf.drawString(25, 730, "Available balance: R -1050")
        row(700, "Date", "Description", "In (R)", "Out (R)", "Bank fees (R)", "Balance (R)")

    def row(y, *cells):
        for x, value in zip((25, 95, 295, 365, 435, 505), cells):
            pdf.drawString(x, y, value)

    header()
    row(680, "01 Jun 2026", "PAYMENT REF 123 R500.00", "", "-1,000.00", "-9.3", "-2000")
    row(668, "", "a long continuation with several words", "", "", "", "")
    row(650, "01 Jun 2026", "RECEIPT", "+1,000.00", "", "-20", "-1000.0")
    pdf.drawString(25, 40, "# These fees are zero rated")
    pdf.showPage()
    header()
    row(680, "10 Nov 2026", "SEPARATELY POSTED FEE", "", "-50.00", "", "-1050.00")
    pdf.drawString(25, 40, "# These fees are zero rated")
    pdf.save()
    buffer.seek(0)
    return buffer


def test_history_columns_keep_amounts_descriptions_and_posted_fees():
    parser = get_parser(history_pdf())
    account, df = parser.parse()
    assert account.account_number == "123456789"
    assert account.account_type == "BUSINESS CURRENT ACCOUNT"
    assert df.Date.tolist() == ["01/06/2026", "01/06/2026", "10/11/2026"]
    assert df.Debit.tolist() == [1000, 0, 50]
    assert df.Credit.tolist() == [0, 1000, 0]
    assert df.Balance.tolist() == [-2000, -1000, -1050]
    assert df.Description.tolist() == [
        "PAYMENT REF 123 R500.00 a long continuation with several words",
        "RECEIPT", "SEPARATELY POSTED FEE",
    ]
    assert df.attrs["extraction_audit"] == dict(
        source_transactions=3, extracted_transactions=3, validated_transactions=3,
    )


def test_june_november_history_statement():
    parser = get_parser(load_statement("1 Jun - 10 Nov.pdf"))
    _, df = parser.parse()
    assert len(df) == 568
    assert df.Date.iloc[0] == "01/06/2026"
    assert df.Date.iloc[-1] == "10/11/2026"
    assert df.Balance.iloc[-1] == pytest.approx(-233357.55)
    assert (df.Balance.diff() - df.Credit + df.Debit).iloc[1:].abs().max() < .01


@pytest.mark.parametrize("explicit_year_band", [False, True])
def test_right_aligned_history_with_separate_year_and_space_thousands(explicit_year_band):
    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=(600, 800))

    def row(y, date, description, credit="", debit="", fee="", balance=""):
        pdf.drawString(25, y, date)
        pdf.drawString(85, y, description)
        for x, value in zip((345, 420, 485, 560), (credit, debit, fee, balance)):
            pdf.drawRightString(x, y, value)

    def header():
        pdf.setFont("Helvetica", 7)
        row(700, "Date", "Description", "In (R)", "Out (R)", "Bank fees (R)", "Balance (R)")

    header()
    pdf.drawString(25, 780, "www.standardbank.co.za Transactions")
    pdf.drawString(25, 760, "Account: Current Acc 12-345-678-9")
    pdf.drawString(25, 740, "Transaction date range: 31 December 2025 - 2 January 2026")
    row(680, "2025", "")
    long_reference = "EXAMPLE CUSTOMER - electronic banking payment reference"
    row(660, "31 Dec", long_reference, "+ 30 680.29", balance="-70 677.22")
    row(640, "31 Dec", long_reference, debit="- 1 020.00", fee="9.30", balance="-71 697.22")
    pdf.showPage()
    header()
    if explicit_year_band:
        row(680, "2026", "")
    row(660, "1 Jan", "DEPOSIT", "+ 100 000.00", balance="28 302.78")
    row(640, "2 Jan", "POSTED FEE", debit="- 9.30", balance="28 293.48")
    pdf.drawString(25, 40, "# These fees are zero rated")
    pdf.save()
    buffer.seek(0)

    account, df = get_parser(buffer).parse()
    assert account.account_number == "123456789"
    assert df.Date.tolist() == ["31/12/2025", "31/12/2025", "01/01/2026", "02/01/2026"]
    assert df.Description.tolist() == [long_reference, long_reference, "DEPOSIT", "POSTED FEE"]
    assert df.Credit.tolist() == [30680.29, 0, 100000, 0]
    assert df.Debit.tolist() == [0, 1020, 0, 9.3]
    assert df.Balance.tolist() == [-70677.22, -71697.22, 28302.78, 28293.48]
    assert (df.Balance.diff() - df.Credit + df.Debit).iloc[1:].abs().max() < .01
    assert df.attrs["extraction_audit"] == dict(
        source_transactions=4, extracted_transactions=4, validated_transactions=4,
    )


def test_trailing_footer_only_page_is_skipped():
    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=(600, 800))

    def row(y, date, description, credit="", debit="", fee="", balance=""):
        pdf.drawString(25, y, date)
        pdf.drawString(85, y, description)
        for x, value in zip((345, 420, 485, 560), (credit, debit, fee, balance)):
            pdf.drawRightString(x, y, value)

    pdf.setFont("Helvetica", 7)
    pdf.drawString(25, 780, "www.standardbank.co.za Transactions")
    pdf.drawString(25, 760, "Account: Current Acc 42-158-602-8")
    pdf.drawString(25, 740, "Transaction date range: 5 June 2026 - 2 December 2026")
    row(700, "Date", "Description", "In (R)", "Out (R)", "Bank fees (R)", "Balance (R)")
    row(680, "2026", "")
    row(660, "05 Jun", "DEPOSIT", "+ 1 000.00", balance="1 000.00")
    row(640, "02 Dec", "PAYMENT", debit="- 250.00", balance="750.00")
    pdf.drawString(25, 40, "# These fees are zero rated")
    pdf.showPage()
    pdf.setFont("Helvetica", 7)
    pdf.drawString(25, 780, "The Standard Bank of South Africa Limited (Reg. No. 1962/000738/06.")
    pdf.drawString(25, 765, "to the Code of Banking Practice of the Banking Association South Africa.")
    pdf.save()
    buffer.seek(0)

    account, df = get_parser(buffer).parse()
    assert account.account_number == "421586028"
    assert len(df) == 2
    assert (df.Balance.diff() - df.Credit + df.Debit).iloc[1:].abs().max() < .01
    assert df.attrs["extraction_audit"] == dict(
        source_transactions=2, extracted_transactions=2, validated_transactions=2,
    )


def test_missing_columns_on_non_footer_page_still_raises():
    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=(600, 800))
    pdf.setFont("Helvetica", 7)
    pdf.drawString(25, 780, "www.standardbank.co.za Transactions")
    pdf.drawString(25, 760, "Account: Current Acc 42-158-602-8")
    pdf.drawString(25, 740, "Transaction date range: 5 June 2026 - 2 December 2026")
    pdf.drawString(25, 700, "Date Description In (R) Out (R) Bank fees (R) Balance (R)")
    pdf.drawString(25, 680, "2026")
    pdf.drawString(25, 660, "05 Jun DEPOSIT + 1 000.00 1 000.00")
    pdf.showPage()
    pdf.setFont("Helvetica", 7)
    pdf.drawString(25, 700, "Unexpected transaction text without column header")
    pdf.save()
    buffer.seek(0)

    with pytest.raises(ValueError, match="Missing Standard Bank history columns"):
        get_parser(buffer).parse()


def test_sa_right_aligned_history_without_year_band_and_heavy_absa_rows():
    from parsers import detect_bank
    from services.verification import verify_and_correct

    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=(600, 800))

    def row(y, date, description, credit="", debit="", fee="", balance=""):
        pdf.drawString(25, y, date)
        pdf.drawString(90, y, description)
        for x, value in zip((360, 435, 495, 570), (credit, debit, fee, balance)):
            pdf.drawRightString(x, y, value)

    pdf.setFont("Helvetica", 7)
    pdf.drawRightString(570, 780, "Customer Care: 0860 123 000")
    pdf.drawRightString(570, 770, "Website: www.standardbank.co.za")
    pdf.drawRightString(570, 760, "14 December 2026")
    pdf.drawString(25, 745, "Transactions")
    pdf.drawString(25, 730, "Account holder: XTREME VALUE CC")
    pdf.drawString(25, 718, "Account: Current Account 0000061862967000")
    pdf.drawString(25, 706, "Transaction date range: Monday, 01 June 2026 - Monday, 14 December 2026")
    pdf.drawString(25, 694, "Available balance: R-172 876,40")

    row(670, "Date", "Description", "In (R)", "Out (R)", "Bank fees (R)", "Balance (R)")

    running = -136928.38
    expected_rows = []
    y = 652

    def fmt_sa(val: float, signed: bool = False) -> str:
        sign = "+" if (signed and val > 0) else ("-" if val < 0 else "")
        abs_v = abs(val)
        whole, dec = f"{abs_v:.2f}".split(".")
        groups = []
        while len(whole) > 3:
            groups.append(whole[-3:])
            whole = whole[:-3]
        groups.append(whole)
        return f"{sign}{' '.join(reversed(groups))},{dec}"

    # 22 ABSA CARD settlement rows on page 1 (more than 20, testing detection against absa)
    for i in range(1, 23):
        amt = 100.0 + i * 0.25 if i % 5 != 0 else 16.00
        running = round(running + amt, 2)
        desc = f"ABSA CARD 02418283 256 DD - ELECTRONIC T..."
        row(y, "15 Sept 2026", desc, credit=fmt_sa(amt, signed=True), balance=fmt_sa(running))
        expected_rows.append(("15/09/2026", desc, 0.0, amt, running))
        y -= 15

    # Debit with small decimal and description with R580,00 + trailing "..." overflowing toward In (R)
    running = round(running - 2.05, 2)
    long_fee_desc = "061862967 R580,00 15/09 - FEE NOTES DEPOSIT OVERFLOW..."
    row(y, "15 Sept 2026", long_fee_desc, debit="-2,05", balance=fmt_sa(running))
    expected_rows.append(("15/09/2026", long_fee_desc, 2.05, 0.0, running))
    y -= 15

    # Credit with NBSP thousands separator and positive balance
    running = round(running + 160000.00, 2)
    nb_credit_desc = "S18BR0C0-00460 - CASH DEPOSIT-AUTOSAFE(S) LONG REF..."
    row(y, "23 Sept 2026", nb_credit_desc, credit="+160\u00a0000,00", balance=fmt_sa(running))
    expected_rows.append(("23/09/2026", nb_credit_desc, 0.0, 160000.00, running))
    y -= 15

    # Debit with trailing digits (061862967) and @16,550%
    running = round(running - 0.80, 2)
    digit_desc = "LIMIT 1 061862967 @16,550% - INTEREST ON OVERDRAFT 061862967"
    row(y, "25 Sept 2026", digit_desc, debit="-0,80", balance=fmt_sa(running))
    expected_rows.append(("25/09/2026", digit_desc, 0.80, 0.0, running))
    y -= 15

    # Small positive balance (< 100)
    debit_to_small = round(running - 32.24, 2)
    row(y, "25 Sept 2026", "BULK DOMESTIC PAYMENT", debit=fmt_sa(-debit_to_small), balance="32,24")
    expected_rows.append(("25/09/2026", "BULK DOMESTIC PAYMENT", debit_to_small, 0.0, 32.24))

    # Page 2: single final transaction followed by footer
    pdf.showPage()
    pdf.setFont("Helvetica", 7)
    row(740, "Date", "Description", "In (R)", "Out (R)", "Bank fees (R)", "Balance (R)")
    row(720, "14 Dec 2026", "Karan Beef - IB PAYMENT TO Karan Beef", debit="-281 104,78", balance="-281 072,54")
    expected_rows.append(("14/12/2026", "Karan Beef - IB PAYMENT TO Karan Beef", 281104.78, 0.0, -281072.54))
    pdf.drawString(25, 690, "# These fees are zero rated")
    pdf.drawString(25, 678, "## These fees include VAT at the applicable prevailing rate in accordance with the VAT Act")
    pdf.drawString(25, 666, "The Standard Bank of South Africa Limited")
    pdf.save()
    buffer.seek(0)

    raw_bytes = buffer.getvalue()
    assert detect_bank(raw_bytes) == "standard_bank"

    parser = get_parser(io.BytesIO(raw_bytes))
    assert parser is not None
    account, df = parser.parse()

    assert account.bank == "Standard Bank"
    assert account.account_number == "0000061862967000"
    assert account.account_type == "Current Account"
    assert account.declared_totals is None

    assert len(df) == len(expected_rows)
    assert df.Date.tolist() == [r[0] for r in expected_rows]
    assert df.Description.tolist() == [r[1] for r in expected_rows]
    assert df.Debit.tolist() == pytest.approx([r[2] for r in expected_rows])
    assert df.Credit.tolist() == pytest.approx([r[3] for r in expected_rows])
    assert df.Balance.tolist() == pytest.approx([r[4] for r in expected_rows])
    assert df.attrs["extraction_audit"] == dict(
        source_transactions=len(expected_rows),
        extracted_transactions=len(expected_rows),
        validated_transactions=len(expected_rows),
    )

    _, result = verify_and_correct(df, "xtreme.pdf", account.bank, "standard_bank")
    assert result.accuracy_percentage == pytest.approx(100.0)
    assert result.failing_transactions == 0


def test_detect_bank_short_page_with_many_absa_rows_does_not_misroute():
    from parsers import detect_bank

    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=(600, 800))
    pdf.setFont("Helvetica", 7)
    pdf.drawRightString(570, 780, "Customer Care: 0860 123 000")
    pdf.drawRightString(570, 770, "Website: www.standardbank.co.za")
    pdf.drawString(25, 745, "Transactions")
    pdf.drawString(25, 730, "Account: Current Account 0000061862967000")
    pdf.drawString(25, 700, "Date Description In (R) Out (R) Bank fees (R) Balance (R)")
    y = 680
    # 25 rows total (well under 50+10=60 lines, so tail lines overlap head lines)
    for i in range(25):
        pdf.drawString(25, y, f"15 Sept 2026 ABSA CARD 02418283 256 DD - ELECTRONIC T... +100,00 -1 000,00")
        y -= 15
    pdf.save()
    buffer.seek(0)

    assert detect_bank(buffer.getvalue()) == "standard_bank"


def test_left_aligned_history_stays_left_aligned_when_balance_matches_header_width():
    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=(600, 800))

    def row(y, *cells):
        for x, value in zip((25, 95, 295, 365, 435, 505), cells):
            pdf.drawString(x, y, value)

    pdf.setFont("Helvetica", 7)
    pdf.drawString(25, 780, "www.standardbank.co.za Transaction History Statement")
    pdf.drawString(25, 760, "Account number: 12 345 678 9")
    pdf.drawString(25, 745, "Product name: BUSINESS CURRENT ACCOUNT")
    row(700, "Date", "Description", "In (R)", "Out (R)", "Bank fees (R)", "Balance (R)")
    # "-233,357.55" has roughly the same width as "Balance (R)", so its right edge
    # is near Balance (R)'s right edge, while In/Out and Balance left-align at x0.
    row(680, "01 Jun 2026", "PAYMENT", "", "-1,000.00", "", "-233,357.55")
    row(660, "02 Jun 2026", "RECEIPT", "+500.00", "", "", "-232,857.55")
    pdf.drawString(25, 40, "# These fees are zero rated")
    pdf.save()
    buffer.seek(0)

    _, df = get_parser(buffer).parse()
    assert df.Debit.tolist() == [1000.0, 0.0]
    assert df.Credit.tolist() == [0.0, 500.0]
    assert df.Balance.tolist() == [-233357.55, -232857.55]
