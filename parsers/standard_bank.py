"""Standard Bank statement parser."""

import re

import pandas as pd

from .base import AccountInfo, BaseBankParser, DeclaredTotals
from .utils import MONTH_MAP, create_transaction_row, normalize_amount_string


class StandardBankParser(BaseBankParser):
    """Parser for Standard Bank statements."""

    BANK_NAME = "Standard Bank"
    BANK_ID = "standard_bank"
    DETECTION_KEYWORDS = [
        ("standard bank", 2),
        ("standardbank", 3),
        ("standard bank of south africa", 10),
        ("www.standardbank.co.za", 25),
        ("0860 123 000", 25),
    ]

    # Date format: "17 Nov 22" (DD MMM YY) or "17 Jul 25"
    DATE_PATTERN = re.compile(
        r"^(\d{1,2})\s+(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sept?|Oct|Nov|Dec)\s+(\d{2})\b",
        re.IGNORECASE,
    )
    # Date format for transactional history: "09 Feb 2026" (DD MMM YYYY)
    DATE_PATTERN_4Y = re.compile(
        r"^(\d{1,2})\s+(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sept?|Oct|Nov|Dec)\s+(\d{4})(?:\s|$)",
        re.IGNORECASE,
    )
    # Date format for transactional history without year on date line: "22 Oct"
    DATE_PATTERN_NO_YEAR = re.compile(
        r"^(\d{1,2})\s+(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sept?|Oct|Nov|Dec)\b",
        re.IGNORECASE,
    )
    # Standalone year line (e.g. "2025" on its own line in transactional history)
    YEAR_LINE_PATTERN = re.compile(r"^\d{4}$")
    # Date format for current account statements: YYYYMMDD (e.g. 20250804)
    DATE_PATTERN_8D = re.compile(r"\b(20\d{2})(\d{2})(\d{2})\b")
    # Date format ISO: YYYY-MM-DD
    DATE_PATTERN_ISO = re.compile(r"^(\d{4})-(\d{2})-(\d{2})\b")
    # Amount pattern - handles comma-separated amounts and negative values
    AMOUNT_PATTERN = re.compile(r"-?\s*R?\s*-?[\d,]+\.\d{2}(?=\s|$)")
    # SA format amounts: comma decimal, space thousands (e.g. -432 785,10 or +41 635,00)
    SA_AMOUNT_PATTERN = re.compile(r"(?<!\w)[+-]?\d{1,3}(?: \d{3})*,\d{2}(?=\s|$)")
    # SA format amounts: period decimal, space thousands (e.g. -7 936 635.59 or + 40 440.00)
    SA_AMOUNT_PATTERN_PERIOD = re.compile(r"(?<!\w)[+-]?\s?\d{1,3}(?: \d{3})*\.\d{2}(?=\s|$)")

    def extract_account_info(self) -> AccountInfo:
        """Extract account info from Standard Bank statement."""
        first_page = self._extract_first_page_text()
        statement_format = self._detect_format()
        if statement_format == "regular_trailing_fees" or (
            statement_format == "regular" and "6 month statement" in first_page
        ):
            # The address occupies the right half of the same header lines.
            import pdfplumber

            with pdfplumber.open(self.pdf_file) as pdf:
                page = pdf.pages[0]
                first_page = page.crop((0, 0, page.width / 2, page.height)).extract_text() or ""
            self._reset_file()
        account_number = None
        account_type = None

        # Look for "Account number: 10 13 368 746 3" pattern (with spaces)
        acc_match = re.search(
            r"Account\s*number[:\s]*([\d\s]{10,20})",
            first_page,
            re.IGNORECASE,
        )
        if acc_match:
            account_number = acc_match.group(1).strip().replace(" ", "")

        # Also try without spaces
        if not account_number:
            acc_match = re.search(
                r"Account\s*number[:\s]*(\d{10,})",
                first_page,
                re.IGNORECASE,
            )
            if acc_match:
                account_number = acc_match.group(1)

        # Transactional history format: "Account: Current Account 0000282855556000"
        if not account_number:
            acc_match = re.search(
                r"Account:\s*(.+?)\s+(\d{10,})",
                first_page,
                re.IGNORECASE,
            )
            if acc_match:
                account_type = acc_match.group(1).strip()
                account_number = acc_match.group(2).strip()

        # Transactional history format with dashes: "Account: Current Acc 41-059-012-6"
        if not account_number:
            acc_match = re.search(
                r"Account:\s*(.+?)\s+([\d][\d\-]{8,})",
                first_page,
                re.IGNORECASE,
            )
            if acc_match:
                account_type = acc_match.group(1).strip()
                account_number = acc_match.group(2).strip().replace("-", "")

        # Business statement format: "BUSINESS CURRENT ACCOUNT Account Number 02 058 050 9"
        # Read the product even when the generic number pattern already matched.
        acc_match = re.search(
            r"((?:BUSINESS|MYMOBIZ)\s+\w+\s+ACCOUNT)\s+Account\s+Number[ \t]+(\d[\d \t]*)",
            first_page,
            re.IGNORECASE,
        )
        if acc_match:
            account_type = " ".join(acc_match.group(1).split())
            account_number = re.sub(r"\s", "", acc_match.group(2))

        # Current account statement format: "Account 0000220835705 NAME"
        if not account_number:
            acc_match = re.search(
                r"^Account\s+(\d{10,})\s+",
                first_page,
                re.IGNORECASE | re.MULTILINE,
            )
            if acc_match:
                account_number = acc_match.group(1)

        # Look for "Product name: BUS CURRENT" or "CURRENT ACC" pattern
        if not account_type:
            product_match = re.search(
                r"Product\s*name[:\s]*([A-Z\s]+?)(?:\n|$)",
                first_page,
                re.IGNORECASE,
            )
            if product_match:
                account_type = product_match.group(1).strip()

        # Current account statement: "CURRENT ACCOUNT - STATEMENT DETAILS"
        if not account_type:
            type_match = re.search(
                r"(CURRENT ACCOUNT|SAVINGS ACCOUNT|CHEQUE ACCOUNT)",
                first_page,
                re.IGNORECASE,
            )
            if type_match:
                account_type = type_match.group(1).title()

        return AccountInfo(
            bank=self.BANK_NAME,
            account_number=account_number,
            account_type=account_type,
            declared_totals=(
                self._extract_business_declared_totals()
                if statement_format == "business_statement_int"
                else self._extract_regular_declared_totals()
                if statement_format == "regular" else None
            ),
        )

    def _extract_regular_declared_totals(self) -> DeclaredTotals | None:
        """Read the six-month export's independent payment/deposit summary."""
        text = self._extract_full_text()
        summary = re.search(r"Statement Summary(.*)", text, re.DOTALL | re.IGNORECASE)
        if not summary:
            return None
        payments = re.search(r"^Payments\s+-?\s*R\s*([\d,]+\.\d{2})\s*$",
                             summary.group(1), re.MULTILINE | re.IGNORECASE)
        deposits = re.search(r"^Deposits\s+R\s*([\d,]+\.\d{2})\s*$",
                             summary.group(1), re.MULTILINE | re.IGNORECASE)
        if not payments or not deposits:
            return None
        return DeclaredTotals(
            debit_total=self._clean_amount(payments.group(1)),
            credit_total=self._clean_amount(deposits.group(1)),
        )

    def _extract_business_declared_totals(self) -> DeclaredTotals | None:
        """Read the statement-date balance from the business account summary.

        The first-page Month-end Balance can fall inside the statement period,
        so it is not the closing balance. The final Account Summary instead
        labels the closing balance as available or outstanding (overdrawn).
        """
        match = re.search(
            r"^Balance (?:(?:available|outstanding) )?at date of statement[ \t]+"
            r"(-?[\d,]+\.\d{2}-?)[ \t]*$",
            self._extract_full_text(),
            re.IGNORECASE | re.MULTILINE,
        )
        if match:
            return DeclaredTotals(closing_balance=self._clean_amount(match.group(1)))
        return None

    def _clean_amount(self, amt: str) -> float:
        """Clean Standard Bank amount string to float."""
        return normalize_amount_string(amt)

    # Business statement amounts: period thousands, comma decimal (e.g. 295.981,28-)
    BIZ_AMOUNT_PATTERN = re.compile(r"\d{1,3}(?:\.\d{3})*,\d{2}-?")
    # Business statement line ending: MM DD Balance
    BIZ_END_PATTERN = re.compile(
        r"(\d{2})\s+(\d{2})\s+(\d{1,3}(?:\.\d{3})*,\d{2}-?)\s*$"
    )
    # Business statement (international format): comma thousands, period decimal (e.g. 4,140.00-)
    BIZ_INT_AMOUNT_PATTERN = re.compile(r"-?[\d,]+\.\d{2}-?")
    # Business statement (international) line ending: MM DD Balance
    BIZ_INT_END_PATTERN = re.compile(
        r"(\d{2})\s+(\d{2})\s+(-?[\d,]+\.\d{2}-?)\s*$"
    )
    BIZ_FOOTER_PATTERN = re.compile(
        r"^(?:#+\s*)?(?:These fees include VAT|Please verify all transactions|"
        r"Please visit our website|The Standard Bank of South Africa|"
        r"VAT Summary|Account Summary)",
        re.IGNORECASE,
    )

    def _detect_format(self) -> str:
        """Detect which Standard Bank statement format this is."""
        first_page = self._extract_first_page_text()

        if re.search(r"Date\s+Description\s+In\s+\(R\)\s+Out\s+\(R\)", first_page):
            return "history_description_columns"

        if re.search(r"Payments\s+Deposits\s+Bank fees\s+Balance", first_page, re.IGNORECASE):
            return "regular_trailing_fees"

        # Regular statement with Fees column
        if re.search(r"Fees.*Payments.*Deposits.*Balance", first_page, re.DOTALL | re.IGNORECASE):
            return "regular_with_fees"

        # Regular statement has "Payments" and "Deposits" column headers
        if re.search(r"Payments.*Deposits.*Balance", first_page, re.DOTALL | re.IGNORECASE):
            return "regular"

        # Check for transactional history format (In/Out columns, space-thousands)
        if re.search(r"In \(R\)|Out \(R\)|Bank fees \(R\)", first_page):
            return "transactional_history"

        # Current account statement format: columns are Page/Details/Service Fee/Debit/Credit/Date/Balance
        # with YYYYMMDD dates and comma-thousands amounts
        if re.search(r"Details.*Service.*Fee.*Debit.*Credit.*Date.*Balance", first_page,
                      re.DOTALL | re.IGNORECASE):
            return "current_account"

        # Check for business statement format (Details/Service/Credits/Date/Balance columns)
        # Also handles split headers where "Details Service Date Balance" is on one line
        # and "Debits Credits" on the next (Credits appears after Date in text).
        if re.search(
            r"Details.*Service.*Credits.*Date.*Balance|Details\s+Service\s+Date\s+Balance",
            first_page, re.DOTALL | re.IGNORECASE
        ):
            # Distinguish number format: period-thousands/comma-decimal (e.g. 1.234,56)
            # vs comma-thousands/period-decimal (e.g. 1,234.56)
            if re.search(r"\d{1,3}(?:\.\d{3})+,\d{2}", first_page):
                return "business_statement"
            return "business_statement_int"

        # Transactional history fallback: SA space-thousands amounts (e.g. "+41 635,00")
        # Must come after business format checks to avoid false positives on amounts
        # like "09 04 101,055.54-" where "4 101,05" superficially matches the pattern.
        SA_SPACE_THOUSANDS = re.compile(r"[+-]?\d{1,3}(?: \d{3})+,\d{2}")
        if (re.search(r"standardbank\.co\.za", first_page, re.IGNORECASE)
                and SA_SPACE_THOUSANDS.search(first_page)):
            return "transactional_history"

        return "regular"

    def _parse_sa_amount(self, amt_str: str) -> float:
        """Parse SA-format amount (comma decimal, space thousands) to float."""
        s = amt_str.strip()
        neg = s.startswith("-") or s.startswith("\u2212")
        s = s.lstrip("+-\u2212").strip()
        s = re.sub(r"\s+", "", s).replace(",", ".")
        val = float(s)
        return -val if neg else val

    def _parse_sa_amount_period(self, amt_str: str) -> float:
        """Parse SA-format amount with period decimal and space thousands (e.g. + 40 440.00 or -7 936 635.59)."""
        s = amt_str.strip()
        neg = s.startswith("-")
        s = s.lstrip("+-").strip()
        s = s.replace(" ", "")
        val = float(s)
        return -val if neg else val

    def _extract_year_from_date_range(self) -> str | None:
        """Extract the start year from the 'Transaction date range' header."""
        first_page = self._extract_first_page_text()
        m = re.search(
            r"Transaction\s+date\s+range[:\s]*\d{1,2}\s+\w+\s+(\d{4})",
            first_page, re.IGNORECASE,
        )
        if m:
            return m.group(1)
        m = re.search(
            r"Transaction\s+date\s+range[:\s]*.*?(\d{4})",
            first_page, re.IGNORECASE,
        )
        if m:
            return m.group(1)
        return None

    MONTH_ORDER = {
        "jan": 1, "feb": 2, "mar": 3, "apr": 4,
        "may": 5, "jun": 6, "jul": 7, "aug": 8,
        "sep": 9, "sept": 9, "oct": 10, "nov": 11, "dec": 12,
    }

    def _statement_year_resolver(self, first_page: str, default_year: str):
        """Map a transaction month (1-12) to its year for MM-DD business formats.

        Business statements print only MM DD per row, so the year comes from the
        'Statement from <d> <Month> <YYYY> to <d> <Month> <YYYY>' header. When the
        period crosses a year boundary (Dec -> Jan) a single year is wrong for half
        the rows, so resolve per month: months on/after the start month keep the
        start year, earlier months take the end year.
        """
        m = re.search(
            r"Statement\s+from\s+\d{1,2}\s+([A-Za-z]+)\s+(\d{4})"
            r"\s+to\s+\d{1,2}\s+([A-Za-z]+)\s+(\d{4})",
            first_page, re.IGNORECASE,
        )
        if not m:
            return lambda month_num: default_year
        # The header spells months out in full ("December"); MONTH_ORDER is
        # keyed by 3-letter abbreviations, so slice before looking up.
        start_mn = self.MONTH_ORDER.get(m.group(1).lower()[:3], 0)
        start_yr = m.group(2)
        end_yr = m.group(4)
        if start_mn == 0:
            return lambda month_num: default_year
        if start_yr == end_yr:
            return lambda month_num: start_yr
        return lambda month_num: start_yr if month_num >= start_mn else end_yr

    def _extract_transactions_history(self) -> pd.DataFrame:
        """Extract transactions from Standard Bank transactional history format.

        Format uses SA number conventions:
        - Comma as decimal separator, space as thousands (e.g. +41 635,00)
        - OR period as decimal separator, space as thousands (e.g. + 40 440.00)
        - +/- prefix for credits/debits
        - Columns: In (R), Out (R), Bank fees (R), Balance (R)

        Supports two date layouts:
        1. DD MMM YYYY on each line (e.g. "09 Feb 2026")
        2. Standalone year line (e.g. "2025") followed by DD MMM lines (e.g. "22 Oct")
        """
        rows = []
        current_year = self._extract_year_from_date_range()
        prev_month_num = 0

        # Detect whether amounts use comma or period as decimal separator
        # by scanning the first page for the respective patterns
        first_page = self._extract_first_page_text()
        reference_layout = bool(re.search(r"Reference\s+In \(R\)", first_page))
        if self.SA_AMOUNT_PATTERN.search(first_page):
            amt_pattern = self.SA_AMOUNT_PATTERN
            amt_parser = self._parse_sa_amount
        else:
            amt_pattern = self.SA_AMOUNT_PATTERN_PERIOD
            amt_parser = self._parse_sa_amount_period

        for page_text in self._iterate_pages():
            lines = page_text.split("\n")
            prev_desc = ""
            pending_suffix = False

            for line in lines:
                line = line.strip()
                if not line:
                    continue

                if reference_layout and (
                    line.startswith("#") or self.BIZ_FOOTER_PATTERN.match(line)
                ):
                    break

                # Skip header lines
                if "Date" in line and "Reference" in line:
                    continue
                if "In (R)" in line or "Out (R)" in line:
                    continue
                if "Available balance" in line:
                    continue
                if "Account holder" in line or "Account:" in line:
                    continue
                if "Transaction date" in line:
                    continue
                if "Customer Care" in line or "Website:" in line:
                    continue

                # Check for standalone year line (e.g. "2025" on its own line)
                if self.YEAR_LINE_PATTERN.match(line):
                    current_year = line.strip()
                    prev_month_num = 0
                    pending_suffix = False
                    continue

                # Try matching date at start of line (DD MMM YYYY)
                date_match = self.DATE_PATTERN_4Y.match(line)
                if date_match:
                    day = date_match.group(1)
                    month = MONTH_MAP.get(date_match.group(2).lower(), "01")
                    year = date_match.group(3)
                    date_str = f"{day.zfill(2)}/{month}/{year}"
                    current_year = year
                    prev_month_num = self.MONTH_ORDER.get(date_match.group(2).lower(), 0)
                else:
                    # Try matching date without year (DD MMM)
                    date_match = self.DATE_PATTERN_NO_YEAR.match(line)
                    if date_match:
                        day = date_match.group(1)
                        month_str = date_match.group(2).lower()
                        month = MONTH_MAP.get(month_str, "01")
                        month_num = self.MONTH_ORDER.get(month_str, 0)
                        if current_year:
                            # Year rollover: Dec -> Jan means increment year
                            if prev_month_num == 12 and month_num == 1:
                                try:
                                    current_year = str(int(current_year) + 1)
                                except ValueError:
                                    pass
                            date_str = f"{day.zfill(2)}/{month}/{current_year}"
                            prev_month_num = month_num
                        else:
                            if pending_suffix and rows:
                                pending_suffix = False
                                words = line.split()
                                is_suffix = len(words) <= 3 and ":" not in line and " - " not in line
                                if is_suffix:
                                    rows[-1]["Description"] = (rows[-1]["Description"] + " " + line).strip()
                                else:
                                    prev_desc = line
                            else:
                                prev_desc = line
                            continue
                    else:
                        if pending_suffix and rows:
                            words = line.split()
                            is_suffix = (reference_layout or len(words) <= 3) and ":" not in line and " - " not in line
                            if is_suffix:
                                rows[-1]["Description"] = (rows[-1]["Description"] + " " + line).strip()
                            else:
                                prev_desc = line
                            pending_suffix = reference_layout and is_suffix
                        else:
                            prev_desc = line
                        continue

                rest = line[date_match.end():].strip()

                # Find all amounts using the detected format
                amt_matches = list(amt_pattern.finditer(rest))
                if len(amt_matches) < 2:
                    prev_desc = line
                    continue

                # Description is text before the first amount
                description = rest[:amt_matches[0].start()].strip()

                # If no inline description, use the previous non-date line
                if prev_desc and (not description or (reference_layout and " - " in prev_desc)):
                    description = (prev_desc + " " + description).strip()

                # Parse all amounts
                parsed = [amt_parser(m.group()) for m in amt_matches]
                balance = parsed[-1]

                # Transaction amounts: first non-balance amount is In(R)/Out(R) by sign.
                # Any additional non-balance amounts represent the Bank fees(R) column,
                # which is a sub-component breakdown of Out(R) — not an additional charge.
                # Do not add fees to the debit; the Out(R) amount already includes them.
                debit = 0.0
                credit = 0.0
                non_balance = parsed[:-1]
                if non_balance:
                    first = non_balance[0]
                    if first < 0:
                        debit = abs(first)
                    elif first > 0:
                        credit = first

                rows.append(create_transaction_row(date_str, description, debit, credit, balance))
                prev_desc = ""
                pending_suffix = True

        return pd.DataFrame(rows)

    def _parse_biz_amount(self, amt_str: str) -> float:
        """Parse business format amount (period thousands, comma decimal, trailing minus)."""
        s = amt_str.strip()
        neg = s.endswith("-")
        s = s.rstrip("-")
        s = s.replace(".", "").replace(",", ".")
        val = float(s)
        return -val if neg else val

    def _extract_transactions_business(self) -> pd.DataFrame:
        """Extract transactions from Standard Bank business statement format.

        Format uses period-thousands, comma-decimal (e.g. 1.234,56).
        Columns: Details | Service Fee | Credits/Debits | Date (MM DD) | Balance
        Trailing minus indicates negative amounts.
        """
        rows = []

        # Extract year from statement period
        first_page = self._extract_first_page_text()
        year = "2024"
        period_match = re.search(
            r"Statement\s+from\s+.*?(\d{4})\s+to\s+.*?(\d{4})",
            first_page, re.IGNORECASE,
        )
        if period_match:
            year = period_match.group(2)  # Use the "to" year

        year_of = self._statement_year_resolver(first_page, default_year=year)

        for page_text in self._iterate_pages():
            lines = page_text.split("\n")
            in_header = True

            for line in lines:
                line = line.strip()
                if not line:
                    continue

                # Detect end of header block (column headers end with "Fee Debits")
                if in_header:
                    if "Fee" in line and "Debits" in line:
                        in_header = False
                    continue

                # Detect footer
                if self.BIZ_FOOTER_PATTERN.match(line):
                    break

                # Try to match transaction line (has MM DD Balance at end)
                end_match = self.BIZ_END_PATTERN.search(line)
                if not end_match:
                    # Handle BALANCE BROUGHT FORWARD without date (continuation pages)
                    if "BALANCE BROUGHT FORWARD" in line.upper():
                        continue

                    # Continuation description line - append to last transaction
                    if rows and line:
                        rows[-1]["Description"] += " " + line
                    continue

                month = end_match.group(1)
                day = end_match.group(2)
                balance = self._parse_biz_amount(end_match.group(3))
                date_str = f"{day}/{month}/{year_of(int(month))}"

                # Get text before the date+balance
                before_end = line[:end_match.start()].strip()

                # Handle BALANCE BROUGHT FORWARD
                if "BALANCE BROUGHT FORWARD" in before_end.upper():
                    rows.append(create_transaction_row(
                        date_str, "Balance Brought Forward", 0.0, 0.0, balance
                    ))
                    continue

                # Find amounts in the text before date
                amts = list(self.BIZ_AMOUNT_PATTERN.finditer(before_end))

                if not amts:
                    continue

                # Last amount before date is the transaction amount
                txn_amt = self._parse_biz_amount(amts[-1].group())

                # Description is text before the first amount
                description = before_end[:amts[0].start()].strip()

                # Determine debit/credit (trailing minus = debit)
                debit = 0.0
                credit = 0.0
                if txn_amt < 0:
                    debit = abs(txn_amt)
                else:
                    credit = txn_amt

                rows.append(create_transaction_row(
                    date_str, description, debit, credit, balance
                ))

        return pd.DataFrame(rows)

    def _extract_transactions_business_int(self) -> pd.DataFrame:
        """Extract transactions from Standard Bank business statement (international number format).

        Same column layout as business_statement but uses comma-thousands, period-decimal
        (e.g. 4,140.00-) instead of period-thousands, comma-decimal.
        Columns: Details | Service Fee | Credits/Debits | Date (MM DD) | Balance
        Trailing minus indicates debit amounts.
        """
        rows = []

        # Extract year from statement period
        first_page = self._extract_first_page_text()
        year = "2025"
        period_match = re.search(
            r"Statement\s+from\s+.*?(\d{4})\s+to\s+.*?(\d{4})",
            first_page, re.IGNORECASE,
        )
        if period_match:
            year = period_match.group(2)

        year_of = self._statement_year_resolver(first_page, default_year=year)

        for page_text in self._iterate_pages():
            lines = page_text.split("\n")
            in_header = True

            for line in lines:
                line = line.strip()
                if not line:
                    continue

                # Detect end of header block. Some formats have "Fee Debits" on one line;
                # others split across lines with "Fee" alone as the last header row.
                if in_header:
                    if ("Fee" in line and ("Debits" in line or "Debit" in line)) or line.strip() == "Fee":
                        in_header = False
                    continue

                # Detect footer
                if self.BIZ_FOOTER_PATTERN.match(line):
                    break

                # Try to match transaction line (has MM DD Balance at end)
                end_match = self.BIZ_INT_END_PATTERN.search(line)
                if not end_match:
                    # Handle BALANCE BROUGHT FORWARD without date (continuation pages)
                    if "BALANCE BROUGHT FORWARD" in line.upper():
                        continue

                    # Continuation description line - append to last transaction
                    if rows and line:
                        rows[-1]["Description"] += " " + line
                    continue

                month = end_match.group(1)
                day = end_match.group(2)
                balance = self._clean_amount(end_match.group(3))
                date_str = f"{day}/{month}/{year_of(int(month))}"

                # Get text before the date+balance
                before_end = line[:end_match.start()].strip()

                # Handle BALANCE BROUGHT FORWARD
                if "BALANCE BROUGHT FORWARD" in before_end.upper():
                    rows.append(create_transaction_row(
                        date_str, "Balance Brought Forward", 0.0, 0.0, balance
                    ))
                    continue

                # Find amounts in the text before date
                amts = list(self.BIZ_INT_AMOUNT_PATTERN.finditer(before_end))

                if not amts:
                    continue

                # Last amount before date is the transaction amount
                amt_str = amts[-1].group()
                is_debit = amt_str.endswith("-")
                txn_amt = self._clean_amount(amt_str)

                # Description is text before the first amount
                description = before_end[:amts[0].start()].strip()

                debit = 0.0
                credit = 0.0
                if is_debit or txn_amt < 0:
                    debit = abs(txn_amt)
                else:
                    credit = txn_amt

                rows.append(create_transaction_row(
                    date_str, description, debit, credit, balance
                ))

        return pd.DataFrame(rows)

    def _extract_transactions_current_account(self) -> pd.DataFrame:
        """Extract transactions from Standard Bank current account statement.

        Format: Page# | Description | Service Fee | Debit | Credit | Date(YYYYMMDD) | Balance
        - Transaction lines start with a page number digit
        - Reference/narration lines follow without a page number prefix
        - Amounts use comma-thousands, period-decimal (e.g. -480,569.42)
        - Dates are 8-digit YYYYMMDD
        """
        rows = []

        for page_text in self._iterate_pages():
            lines = page_text.split("\n")

            for line in lines:
                line = line.strip()
                if not line:
                    continue

                # Skip page headers/footers
                if re.match(r"^Standard Bank", line, re.IGNORECASE):
                    continue
                if re.search(r"The Standard Bank of South Africa", line, re.IGNORECASE):
                    continue
                if re.search(r"Computer Generated Copy", line, re.IGNORECASE):
                    continue
                if re.search(r"CURRENT ACCOUNT - STATEMENT DETAILS", line, re.IGNORECASE):
                    continue
                if "Page" in line and "Details" in line and "Balance" in line:
                    continue
                if re.match(r"^\*\*\s*END OF REPORT\s*\*\*$", line, re.IGNORECASE):
                    continue
                if re.match(r"^DATE\s+\d{8}", line):
                    continue

                # Transaction lines start with a page number (digit(s) then space)
                page_num_match = re.match(r"^(\d+)\s+", line)
                if not page_num_match:
                    # Skip footer lines that appear as non-transaction lines
                    if re.search(r"\*\*\s*END OF REPORT\s*\*\*", line, re.IGNORECASE):
                        continue
                    if re.match(r"^DATE\s+\d{8}", line):
                        continue
                    # Reference/narration line - append to last transaction description
                    if rows and line:
                        rows[-1]["Description"] = (rows[-1]["Description"] + " " + line).strip()
                    continue

                # Strip leading page number
                body = line[page_num_match.end():]

                # Find date (YYYYMMDD)
                date_match = self.DATE_PATTERN_8D.search(body)
                if not date_match:
                    continue

                year = date_match.group(1)
                month = date_match.group(2)
                day = date_match.group(3)
                date_str = f"{day}/{month}/{year}"

                # Find all amounts
                amounts_raw = self.AMOUNT_PATTERN.findall(body)
                if len(amounts_raw) < 2:
                    continue

                cleaned = [self._clean_amount(a) for a in amounts_raw]
                balance = cleaned[-1]

                # Description is text before the first amount
                first_amt_match = self.AMOUNT_PATTERN.search(body)
                description = body[:first_amt_match.start()].strip()

                # BALANCE BROUGHT FORWARD carries the opening balance. Emit the
                # first one as the anchor: without it verification adopts the
                # first real transaction as its baseline and never checks it.
                # Later occurrences are per-page continuation markers repeating
                # the running balance, so they are skipped.
                if "BALANCE BROUGHT FORWARD" in description.upper():
                    if not rows:
                        rows.append(create_transaction_row(
                            "", "Opening Balance", 0.0, 0.0, balance
                        ))
                    continue

                # Column layout: Service Fee | Debit | Credit | (date) | Balance
                # With 4 amounts: [service_fee, debit, credit, balance]
                debit = 0.0
                credit = 0.0
                if len(cleaned) >= 4:
                    debit_val = cleaned[-3]
                    credit_val = cleaned[-2]
                    if debit_val < 0:
                        debit = abs(debit_val)
                    if credit_val > 0:
                        credit = credit_val
                elif len(cleaned) == 3:
                    # Missing one column — use sign to determine debit vs credit
                    txn_val = cleaned[-2]
                    if txn_val < 0:
                        debit = abs(txn_val)
                    else:
                        credit = txn_val
                elif len(cleaned) == 2 and rows:
                    # Only balance present; derive from change
                    diff = balance - rows[-1]["Balance"]
                    if diff < 0:
                        debit = abs(diff)
                    else:
                        credit = diff

                rows.append(create_transaction_row(date_str, description, debit, credit, balance))

        return pd.DataFrame(rows)

    def extract_transactions(self) -> pd.DataFrame:
        """Extract transactions from Standard Bank statement.

        Supports four formats:
        1. Regular statement: Payments | Deposits | Balance (period decimal)
        2. Transactional history: In (R) | Out (R) | Bank fees (R) | Balance (R) (comma decimal, space thousands)
        3. Business statement: Details | Service Fee | Credits/Debits | Date | Balance (period thousands, comma decimal)
        4. Current account statement: Page | Details | Service Fee | Debit | Credit | Date(YYYYMMDD) | Balance
        """
        fmt = self._detect_format()
        if fmt == "history_description_columns":
            df = self._extract_history_description_columns()
        elif fmt == "transactional_history":
            df = self._extract_transactions_history()
        elif fmt == "business_statement":
            df = self._extract_transactions_business()
        elif fmt == "business_statement_int":
            df = self._extract_transactions_business_int()
        elif fmt == "current_account":
            df = self._extract_transactions_current_account()
        elif fmt == "regular_with_fees":
            df = self._extract_transactions_regular_with_fees()
        elif fmt == "regular_trailing_fees":
            df = self._extract_transactions_trailing_fees()
        else:
            df = self._extract_transactions_regular()
        return self._normalise_chronological_order(df)

    @staticmethod
    def _norm_history_char(ch: str) -> str:
        """Normalize non-breaking spaces and Unicode minus in history cells."""
        if ch in ("\u00a0", "\u202f"):
            return " "
        if ch == "\u2212":
            return "-"
        return ch

    def _parse_history_amount(self, value: str) -> float:
        """Parse an amount from history_description_columns (SA comma or period decimal)."""
        if re.search(r",\d{1,2}$", value):
            return self._parse_sa_amount(value)
        return self._clean_amount(value)

    def _is_history_page_right_aligned(
        self,
        lines: list[dict],
        header: dict,
        headings: dict[str, dict],
        currency_ends: list[float],
        *,
        separate_year: bool,
        default: bool,
    ) -> bool:
        """Detect whether numeric columns right-align to '(R)' or left-align to column starts."""
        if separate_year:
            return True
        if len(currency_ends) != 4:
            return False

        desc_left = headings["Description"]["x0"] - 2
        left_edges = [headings[name]["x0"] for name in ("In", "Out", "Bank", "Balance")]
        right_hits = 0
        left_hits = 0

        for line in lines:
            if line["top"] <= header["bottom"]:
                continue
            stripped = line["text"].strip()
            if stripped.startswith("#") or self.BIZ_FOOTER_PATTERN.match(stripped):
                break
            date_text = "".join(
                self._norm_history_char(c["text"])
                for c in line["chars"]
                if c["x0"] < desc_left
            ).strip()
            if not (
                self.DATE_PATTERN_4Y.fullmatch(date_text)
                or self.DATE_PATTERN_NO_YEAR.fullmatch(date_text)
            ):
                continue

            body_chars = [
                c for c in line["chars"]
                if c["x0"] >= desc_left and not c["text"].isspace()
            ]
            runs: list[list[dict]] = []
            for c in body_chars:
                if not runs:
                    runs.append([c])
                    continue
                prev = runs[-1][-1]
                avg_char_width = max(1.0, prev["x1"] - prev["x0"])
                if c["x0"] - prev["x1"] > max(6.0, avg_char_width * 2.0):
                    runs.append([c])
                else:
                    runs[-1].append(c)

            for run in runs[-2:]:
                run_x0 = run[0]["x0"]
                run_x1 = run[-1]["x1"]
                if min(abs(run_x1 - edge) for edge in currency_ends) <= 3.0:
                    right_hits += 1
                if min(abs(run_x0 - edge) for edge in left_edges) <= 3.0:
                    left_hits += 1

        if right_hits != left_hits:
            return right_hits > left_hits
        return default

    def _extract_history_description_columns(self) -> pd.DataFrame:
        """Read the Description/In/Out history export by column position.

        Amounts can omit decimal places or use SA comma decimals, and references
        can contain numbers. Bank fees are annotations; posted fees have their
        own Out rows.
        """
        import pdfplumber

        rows = []
        source_count = 0
        current_year = self._extract_year_from_date_range()
        previous_month = 0
        separate_year = bool(re.search(r"^20\d{2}$", self._extract_first_page_text(), re.MULTILINE))
        money = re.compile(
            r"[+-]?\s*(?:"
            r"(?:\d{1,3}(?: \d{3})+|\d+),\d{1,2}"
            r"|(?:\d{1,3}(?:[ ,]\d{3})+|\d+)(?:\.\d{1,2})?"
            r")"
        )
        signed_money_suffix = re.compile(
            r"([+-]\s*(?:"
            r"(?:\d{1,3}(?: \d{3})+|\d+),\d{1,2}"
            r"|(?:\d{1,3}(?:[ ,]\d{3})+|\d+)(?:\.\d{1,2})?"
            r"))$"
        )
        saw_header = False
        prev_right_aligned = False
        with pdfplumber.open(self.pdf_file) as pdf:
            for page in pdf.pages:
                lines = page.extract_text_lines(keep_blank_chars=True)
                header = next((line for line in lines if re.search(
                    r"Date\s+Description\s+In\s+\(R\)\s+Out\s+\(R\)\s+Bank\s+fees\s+\(R\)\s+Balance\s+\(R\)",
                    line["text"],
                )), None)
                if header is None:
                    first_nonempty = next(
                        (line["text"].strip() for line in lines if line["text"].strip()),
                        "",
                    )
                    if saw_header and (
                        not first_nonempty
                        or first_nonempty.startswith("#")
                        or self.BIZ_FOOTER_PATTERN.match(first_nonempty)
                    ):
                        page.flush_cache()
                        continue
                    raise ValueError("Missing Standard Bank history columns")
                saw_header = True
                header_words = [
                    word for word in page.extract_words()
                    if abs(word["top"] - header["top"]) < 3
                ]
                headings = {word["text"]: word for word in header_words}
                currency_ends = sorted(
                    word["x1"] for word in header_words if word["text"].endswith("(R)")
                )
                right_aligned = self._is_history_page_right_aligned(
                    lines, header, headings, currency_ends,
                    separate_year=separate_year, default=prev_right_aligned,
                )
                prev_right_aligned = right_aligned
                if right_aligned and len(currency_ends) == 4:
                    # Right-aligned exports align numbers with the '(R)' end
                    # of each heading.
                    credit_end, debit_end, fee_end, _ = currency_ends
                    boundaries = [headings["Description"]["x0"] - 2,
                                  credit_end - (debit_end - credit_end) + 2,
                                  credit_end + 2, debit_end + 2, fee_end + 2]
                else:
                    credit_end = None
                    boundaries = [headings[name]["x0"] - 2
                                  for name in ("Description", "In", "Out", "Bank", "Balance")]
                current = None
                for line in lines:
                    if line["top"] <= header["bottom"]:
                        continue
                    stripped_line = line["text"].lstrip()
                    if stripped_line.startswith("#") or self.BIZ_FOOTER_PATTERN.match(stripped_line):
                        break
                    raw_cells = [[] for _ in range(6)]
                    for char in line["chars"]:
                        raw_cells[sum(char["x0"] >= edge for edge in boundaries)].append(char)
                    description_and_credit = "".join(
                        self._norm_history_char(char["text"])
                        for char in raw_cells[1] + raw_cells[2]
                    ).strip()
                    cells = [
                        "".join(self._norm_history_char(char["text"]) for char in cell).strip()
                        for cell in raw_cells
                    ]
                    if right_aligned and credit_end is not None and cells[2]:
                        # Long descriptions can extend into the unused part
                        # of the In column. Preserve that text, separating a
                        # credit only when the rightmost chars align to credit_end
                        # and carry a signed money suffix.
                        credit_chars = [c for c in raw_cells[2] if not c["text"].isspace()]
                        if not credit_chars or abs(credit_chars[-1]["x1"] - credit_end) > 5.0:
                            cells[1] = description_and_credit
                            cells[2] = ""
                        elif not money.fullmatch(cells[2]):
                            credit = signed_money_suffix.search(cells[2])
                            if credit:
                                credit_str = credit.group(1)
                                cells[1] = description_and_credit[:-len(credit_str)].strip()
                                cells[2] = credit_str.strip()
                            else:
                                cells[1] = description_and_credit
                                cells[2] = ""
                    if self.YEAR_LINE_PATTERN.fullmatch(cells[0]) and not any(cells[1:]):
                        current_year = cells[0]
                        previous_month = 0
                        current = None
                        continue
                    match = self.DATE_PATTERN_4Y.fullmatch(cells[0])
                    if not match:
                        match = self.DATE_PATTERN_NO_YEAR.fullmatch(cells[0])
                    if match:
                        source_count += 1
                        amounts = [cells[2], cells[3], cells[5]]
                        if not cells[5] or not any(cells[2:4]) or any(
                            value and not money.fullmatch(value) for value in amounts
                        ):
                            raise ValueError("Invalid amount in Standard Bank history row")
                        day, month = match.group(1, 2)
                        month_number = self.MONTH_ORDER[month.lower()]
                        if len(match.groups()) == 3:
                            current_year = match.group(3)
                        elif previous_month == 12 and month_number == 1 and current_year:
                            current_year = str(int(current_year) + 1)
                        if current_year is None:
                            raise ValueError("Missing year in Standard Bank history row")
                        previous_month = month_number
                        current = create_transaction_row(
                            f"{day.zfill(2)}/{MONTH_MAP[month.lower()]}/{current_year}", cells[1],
                            abs(self._parse_history_amount(cells[3])) if cells[3] else 0.0,
                            abs(self._parse_history_amount(cells[2])) if cells[2] else 0.0,
                            self._parse_history_amount(cells[5]),
                        )
                        rows.append(current)
                    elif current is not None and cells[1] and not cells[0] and not any(cells[2:]):
                        current["Description"] += " " + cells[1]
                page.flush_cache()
        self._reset_file()
        frame = pd.DataFrame(rows)
        frame.attrs["extraction_audit"] = dict(
            source_transactions=source_count, extracted_transactions=len(rows),
            validated_transactions=sum(
                bool(row["Description"].strip()) and not pd.isna(pd.to_datetime(
                    row["Date"], format="%d/%m/%Y", errors="coerce")) for row in rows
            ),
        )
        return frame

    def _extract_transactions_trailing_fees(self, *, has_fees: bool = True) -> pd.DataFrame:
        """Read Payments/Deposits/Bank fees by position, excluding fee annotations.

        The fee column does not change the row's balance; actual fee debits
        appear separately. Description references can contain currency amounts,
        so counting numeric tokens in flattened text cannot identify columns.
        """
        import pdfplumber

        rows = []
        source_count = 0
        valid_amount_count = 0
        boundaries = None
        with pdfplumber.open(self.pdf_file) as pdf:
            for page in pdf.pages:
                lines = page.extract_text_lines(keep_blank_chars=True)
                header_pattern = (
                    r"Date\s+Description\s+Payments\s+Deposits\s+Bank fees\s+Balance"
                    if has_fees else r"Date\s+Description\s+Payments\s+Deposits\s+Balance"
                )
                header = next((line for line in lines if re.search(
                    header_pattern, line["text"], re.IGNORECASE,
                )), None)
                if header is not None:
                    words = page.extract_words()
                    headings = {w["text"]: w for w in words
                                if abs(w["top"] - header["top"]) < 3}
                    payment_edge = headings["Payments"]["x1"]
                    deposit_edge = headings["Deposits"]["x1"]
                    boundaries = [headings["Description"]["x0"] - 5,
                                  payment_edge - (deposit_edge - payment_edge) + 2,
                                  payment_edge + 2, deposit_edge + 2]
                    if has_fees:
                        boundaries.append(headings["fees"]["x1"] + 2)
                elif boundaries is None or has_fees:
                    raise ValueError("Missing Standard Bank transaction columns")
                # Six-month exports omit table headings on continuation pages.
                # Reuse the column positions, but ignore the repeated letterhead.
                current = None
                for line in lines:
                    if header is not None and line["top"] <= header["bottom"]:
                        continue
                    text = line["text"]
                    if text.startswith(("The Standard Bank", "We subscribe", "Please verify", "Statement Summary")):
                        break
                    cells = [[] for _ in range(len(boundaries) + 1)]
                    for char in line["chars"]:
                        column = sum(char["x0"] >= edge for edge in boundaries)
                        cells[column].append(char)
                    cells = ["".join(char["text"] for char in cell).strip() if cell else ""
                             for cell in cells]
                    if "STATEMENT OPENING BALANCE" in cells[1].upper():
                        rows.append(create_transaction_row(
                            "", "Statement Opening Balance", 0.0, 0.0,
                            self._clean_amount(cells[-1]),
                        ))
                        continue
                    match = self.DATE_PATTERN.match(cells[0])
                    # Count source transaction dates even if an amount is missing.
                    # A bare date in the letterhead is not a transaction row.
                    if match and (cells[1] or any(cells[2:])):
                        source_count += 1
                    if match and cells[-1]:
                        money = r"-?\s*R?\s*-?(?:\d{1,3}(?:,\d{3})+|\d+)\.\d{2}"
                        amount_cells = [cells[2], cells[3], cells[-1]]
                        if (any(cells[2:4]) and all(
                            not value or re.fullmatch(money, value) for value in amount_cells
                        )):
                            valid_amount_count += 1
                        day, month, year = match.groups()
                        current = create_transaction_row(
                            f"{day.zfill(2)}/{MONTH_MAP[month.lower()]}/20{year}",
                            cells[1], abs(self._clean_amount(cells[2])) if cells[2] else 0.0,
                            abs(self._clean_amount(cells[3])) if cells[3] else 0.0,
                            self._clean_amount(cells[-1]),
                        )
                        rows.append(current)
                    elif current is not None and cells[1] and not cells[0] and not any(cells[2:]):
                        current["Description"] += " " + cells[1]
                page.flush_cache()
        self._reset_file()
        frame = pd.DataFrame(rows)
        transactions = [row for row in rows if row["Date"]]
        valid_count = sum(
            bool(row["Description"].strip())
            and not pd.isna(pd.to_datetime(row["Date"], format="%d/%m/%Y", errors="coerce"))
            for row in transactions
        )
        frame.attrs["extraction_audit"] = {
            "source_transactions": source_count,
            "extracted_transactions": len(transactions),
            "validated_transactions": min(valid_count, valid_amount_count),
        }
        return frame

    @staticmethod
    def _normalise_chronological_order(df: pd.DataFrame) -> pd.DataFrame:
        """Return transactions oldest-first, reversing newest-first exports.

        Standard Bank emits the same export in both directions depending on
        how it was generated: of eight otherwise-identical files, four run
        newest-first. The amounts are extracted correctly either way, but the
        running balance only reconciles forwards in time, so a newest-first
        document scores near 0% and every downstream balance check is wrong.

        Reversing (not sorting) is deliberate. Within a single day the source
        lists transactions in reverse too, so a plain reverse restores the true
        sequence, whereas sorting by date would shuffle same-day rows into an
        arbitrary order and break the chain it was meant to fix.
        """
        if df is None or df.empty or "Date" not in df.columns:
            return df

        dates = pd.to_datetime(df["Date"], format="%d/%m/%Y", errors="coerce")
        known = dates.dropna()
        if len(known) < 2:
            return df

        # Compare adjacent pairs rather than just first vs last, so a single
        # out-of-order row cannot flip an otherwise ascending document.
        deltas = known.diff().dropna()
        descending = int((deltas < pd.Timedelta(0)).sum())
        ascending = int((deltas > pd.Timedelta(0)).sum())
        if descending <= ascending:
            return df

        reversed_df = df.iloc[::-1].reset_index(drop=True)

        # An Opening Balance anchor belongs at the top; reversing would strand
        # it at the bottom where verification cannot use it as the baseline.
        is_opening = (
            reversed_df["Description"].astype(str).str.strip().str.lower()
            .isin(["opening balance", "statement opening balance", "balance brought forward"])
        )
        if is_opening.any():
            reversed_df = pd.concat(
                [reversed_df[is_opening], reversed_df[~is_opening]]
            ).reset_index(drop=True)

        return reversed_df

    def _extract_transactions_regular(self) -> pd.DataFrame:
        """Extract transactions from regular Standard Bank statement format.

        Format: Date | Description | Payments | Deposits | Balance
        - Payments are negative (debits)
        - Deposits are positive (credits)
        - Balance is the running balance
        """
        if "6 month statement" in self._extract_first_page_text():
            return self._extract_transactions_trailing_fees(has_fees=False)

        rows = []

        for page_text in self._iterate_pages():
            for line in page_text.split("\n"):
                line = line.strip()

                # Skip header rows
                if not line:
                    continue
                if "Date" in line and "Description" in line:
                    continue
                if "Payments" in line and "Deposits" in line:
                    continue

                # Handle STATEMENT OPENING BALANCE
                if "STATEMENT OPENING BALANCE" in line.upper():
                    amounts = self.AMOUNT_PATTERN.findall(line)
                    if amounts:
                        balance = self._clean_amount(amounts[-1])
                        rows.append(create_transaction_row(
                            "", "Statement Opening Balance", 0.0, 0.0, balance
                        ))
                    continue

                # Match date at start of line
                date_match = self.DATE_PATTERN.match(line)
                if not date_match:
                    # Description rollover
                    if rows and not self.AMOUNT_PATTERN.search(line):
                        line_lower = line.lower()
                        ignore_keywords = [
                            "page", "statement", "balance", "customer care",
                            "bank", "fees", "deposits", "payments", "address:",
                            "post date", "account number", "netbank", "absa",
                            "standard bank", "fnb", "richards bay"
                        ]
                        if not any(k in line_lower for k in ignore_keywords):
                            rows[-1]["Description"] = (rows[-1]["Description"] + " " + line).strip()
                    continue

                # Parse date - convert 2-digit year to 4-digit
                day = date_match.group(1).zfill(2)
                month = MONTH_MAP.get(date_match.group(2).lower(), "01")
                year = f"20{date_match.group(3)}"
                date_str = f"{day}/{month}/{year}"

                # Find all amounts
                amounts = self.AMOUNT_PATTERN.findall(line)
                if len(amounts) < 1:
                    continue

                # Clean amounts and track if negative
                cleaned_amounts = []
                is_negative = []
                for amt in amounts:
                    val = self._clean_amount(amt)
                    cleaned_amounts.append(abs(val))
                    is_negative.append(val < 0 or amt.strip().startswith("-"))

                # Get description
                rest_of_line = line[date_match.end():].strip()
                first_amount_match = self.AMOUNT_PATTERN.search(rest_of_line)
                if first_amount_match:
                    description = rest_of_line[:first_amount_match.start()].strip()
                else:
                    description = rest_of_line

                # Parse amounts - Standard Bank has Payments, Deposits, Balance columns
                # Use the actual signed value for balance (preserves negative for overdraft)
                # but cleaned_amounts stores abs values for debit/credit magnitudes.
                debit = 0.0
                credit = 0.0
                balance = self._clean_amount(amounts[-1]) if amounts else 0.0

                # If 3 amounts: Payments, Deposits, Balance
                if len(cleaned_amounts) == 3:
                    payment = cleaned_amounts[0]
                    deposit = cleaned_amounts[1]

                    # Payments are shown as negative (debits)
                    if is_negative[0] or payment > 0:
                        debit = payment

                    # Deposits are positive (credits)
                    if deposit > 0 and not is_negative[1]:
                        credit = deposit

                # If 2 amounts: could be Payment+Balance or Deposit+Balance
                elif len(cleaned_amounts) == 2:
                    first_amount = cleaned_amounts[0]
                    first_neg = is_negative[0]

                    # Negative = payment (debit), Positive = deposit (credit)
                    if first_neg:
                        debit = first_amount
                    else:
                        # Determine from balance change
                        if rows:
                            prev_balance = rows[-1]["Balance"]
                            diff = balance - prev_balance
                            if diff < 0:
                                debit = first_amount
                            else:
                                credit = first_amount
                        else:
                            # First transaction - check description for hints
                            desc_lower = description.lower()
                            if any(w in desc_lower for w in ["deposit", "credit", "received"]):
                                credit = first_amount
                            else:
                                debit = first_amount

                elif len(cleaned_amounts) == 1 and rows:
                    # Only balance - calculate from balance change
                    prev_balance = rows[-1]["Balance"]
                    diff = balance - prev_balance
                    if diff < 0:
                        debit = abs(diff)
                    else:
                        credit = diff

                rows.append(create_transaction_row(date_str, description, debit, credit, balance))

        return pd.DataFrame(rows)

    def _extract_transactions_regular_with_fees(self) -> pd.DataFrame:
        """Extract transactions from regular Standard Bank statements with a Fees column.

        Format: Date | Description | Fees | Payments | Deposits | Balance
        """
        rows = []

        for page_text in self._iterate_pages():
            for line in page_text.split("\n"):
                line = line.strip()

                # Skip header rows
                if not line:
                    continue
                if "Date" in line and "Description" in line:
                    continue
                if "Payments" in line and "Deposits" in line:
                    continue

                # Handle STATEMENT OPENING BALANCE
                if "STATEMENT OPENING BALANCE" in line.upper():
                    amounts = self.AMOUNT_PATTERN.findall(line)
                    if amounts:
                        balance = self._clean_amount(amounts[-1])
                        rows.append(create_transaction_row(
                            "", "Statement Opening Balance", 0.0, 0.0, balance
                        ))
                    continue

                # Match ISO date or regular date at start of line
                date_match = self.DATE_PATTERN_ISO.match(line)
                is_iso = True
                if not date_match:
                    date_match = self.DATE_PATTERN.match(line)
                    is_iso = False

                if not date_match:
                    # Description rollover
                    if rows and not self.AMOUNT_PATTERN.search(line):
                        line_lower = line.lower()
                        ignore_keywords = [
                            "page", "statement", "balance", "customer care",
                            "bank", "fees", "deposits", "payments", "address:",
                            "post date", "account number", "netbank", "absa",
                            "standard bank", "fnb", "richards bay"
                        ]
                        if not any(k in line_lower for k in ignore_keywords):
                            rows[-1]["Description"] = (rows[-1]["Description"] + " " + line).strip()
                    continue

                # Parse date
                if is_iso:
                    year = date_match.group(1)
                    month = date_match.group(2)
                    day = date_match.group(3)
                else:
                    day = date_match.group(1).zfill(2)
                    month = MONTH_MAP.get(date_match.group(2).lower(), "01")
                    year = f"20{date_match.group(3)}"
                
                date_str = f"{day}/{month}/{year}"

                # Find all amounts
                amounts = self.AMOUNT_PATTERN.findall(line)
                if len(amounts) < 1:
                    continue

                # Clean amounts and track if negative
                cleaned_amounts = []
                is_negative = []
                for amt in amounts:
                    val = self._clean_amount(amt)
                    cleaned_amounts.append(abs(val))
                    is_negative.append(val < 0 or amt.strip().startswith("-"))

                # Get description
                rest_of_line = line[date_match.end():].strip()
                first_amount_match = self.AMOUNT_PATTERN.search(rest_of_line)
                if first_amount_match:
                    description = rest_of_line[:first_amount_match.start()].strip()
                else:
                    description = rest_of_line

                debit = 0.0
                credit = 0.0
                balance = self._clean_amount(amounts[-1]) if amounts else 0.0

                if len(cleaned_amounts) == 4:
                    payment = cleaned_amounts[1]
                    deposit = cleaned_amounts[2]
                    debit = payment
                    credit = deposit
                elif len(cleaned_amounts) == 3:
                    amt_val = cleaned_amounts[1]
                    if is_negative[1]:
                        debit = amt_val
                    else:
                        credit = amt_val
                elif len(cleaned_amounts) == 2:
                    amt_val = cleaned_amounts[0]
                    if is_negative[0]:
                        debit = amt_val
                    else:
                        credit = amt_val
                elif len(cleaned_amounts) == 1 and rows:
                    prev_balance = rows[-1]["Balance"]
                    diff = balance - prev_balance
                    if diff < 0:
                        debit = abs(diff)
                    else:
                        credit = diff

                rows.append(create_transaction_row(date_str, description, debit, credit, balance))

        return pd.DataFrame(rows)
