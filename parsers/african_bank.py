"""African Bank statement parser."""

import re

from typing import Optional

import pandas as pd

from .base import AccountInfo, BaseBankParser, DeclaredTotals
from .utils import create_transaction_row, normalize_amount_string, parse_date_yyyy_mm_dd


class AfricanBankParser(BaseBankParser):
    """Parser for African Bank statements."""

    BANK_NAME = "African Bank"
    BANK_ID = "african_bank"
    DETECTION_KEYWORDS = [("african bank", 5), ("africanbank", 5)]

    # Date format: YYYY/MM/DD (legacy) and DD/MM/YYYY (Business Transactional)
    DATE_PATTERN = re.compile(r"^(\d{4}/\d{2}/\d{2})")
    BUSINESS_DATE_PATTERN = re.compile(r"^\d{2}/\d{2}/\d{4}$")
    # Amount pattern - handles negative amounts and various formats
    AMOUNT_PATTERN = re.compile(r"-?[\d,\s]+\.\d{2}")
    BUSINESS_AMOUNT_PATTERN = re.compile(
        r"^-?(?:\d{1,3}(?:[\s\u00a0]\d{3})*|\d+),\d{2}$"
    )

    # Default column x-boundaries for Business Transactional Account PDFs.
    _DEFAULT_COL_BOUNDS = (110.0, 339.0, 417.0, 487.0)

    def __init__(self, pdf_file):
        super().__init__(pdf_file)
        self._business_cache: Optional[
            tuple[Optional[str], list[dict], Optional[DeclaredTotals]]
        ] = None

    @staticmethod
    def _is_business_statement(first_page_text: str) -> bool:
        upper = first_page_text.upper()
        if "BALANCE BROUGHT FORWARD" in upper:
            return True
        return (
            "TRANSACTION DETAILS" in upper
            and "FEES" in upper
            and "AMOUNT" in upper
            and "BALANCE" in upper
        )

    @staticmethod
    def _parse_sa_comma_amount(value: str) -> float:
        cleaned = value.replace("\u00a0", "").replace(" ", "").replace(",", ".")
        return float(cleaned)

    @staticmethod
    def _group_words_into_lines(words: list) -> list[tuple[float, list[tuple[float, float, str]]]]:
        vlines: list[list] = []
        for x0, y0, x1, _y1, txt, _blk, _ln, _wn in sorted(
            words, key=lambda t: (round(t[1] / 2) * 2, t[0])
        ):
            if vlines and abs(vlines[-1][0] - y0) <= 3.0:
                vlines[-1][1].append((x0, x1, txt))
            else:
                vlines.append([y0, [(x0, x1, txt)]])
        result = []
        for y0, items in vlines:
            items.sort(key=lambda t: t[0])
            result.append((y0, items))
        return result

    def _get_business_data(
        self,
    ) -> tuple[Optional[str], list[dict], Optional[DeclaredTotals]]:
        """Extract account type, transactions, and balances for Business PDFs."""
        if self._business_cache is not None:
            return self._business_cache

        import pymupdf

        self._reset_file()
        pdf_bytes = self.pdf_file.read()
        self._reset_file()

        account_type: Optional[str] = None
        rows: list[dict] = []
        opening_balance: Optional[float] = None
        closing_balance: Optional[float] = None
        col_bounds = self._DEFAULT_COL_BOUNDS

        with pymupdf.open(stream=pdf_bytes, filetype="pdf") as doc:
            if len(doc) > 0:
                p1_text = doc[0].get_text() or ""
                type_match = re.search(
                    r"Account\s*Type\s*:\s*(.+?)(?=\n\s*(?:ACCOUNT\s+SUMMARY|Account\s+(?:Holder|Number|Type)|Pay@)|\Z)",
                    p1_text,
                    re.IGNORECASE | re.DOTALL,
                )
                if type_match:
                    account_type = " ".join(type_match.group(1).split())

            for page in doc:
                words = page.get_text("words")
                vlines = self._group_words_into_lines(words)

                footer_y = 9999.0
                min_y = 100.0
                for y0, items in vlines:
                    joined = " ".join(t for _, _, t in items)
                    if "All fees are inclusive" in joined or "African Bank Limited" in joined:
                        footer_y = min(footer_y, y0 - 2.0)
                    if (
                        "TRANSACTION" in joined
                        and "DETAILS" in joined
                        and "BALANCE" in joined
                    ):
                        min_y = max(min_y, y0 + 10.0)
                        token_x0 = {t.upper(): x0 for x0, _x1, t in items}
                        tx_x0 = next(
                            (x0 for x0, _x1, t in items if t.upper() == "TRANSACTION" and x0 > 100.0),
                            token_x0.get("DETAILS"),
                        )
                        fees_x0 = token_x0.get("FEES")
                        amt_x0 = token_x0.get("AMOUNT")
                        bal_x0 = token_x0.get("BALANCE")
                        if tx_x0 and fees_x0 and amt_x0 and bal_x0:
                            col_bounds = (
                                tx_x0 - 8.0,
                                fees_x0 - 10.0,
                                amt_x0 - 2.0,
                                bal_x0 - 2.0,
                            )

                date_max, details_max, fees_max, amount_max = col_bounds
                for y0, items in vlines:
                    if y0 < min_y or y0 >= footer_y:
                        continue

                    date_toks = [t for x0, _x1, t in items if x0 < date_max]
                    desc_toks = [t for x0, _x1, t in items if date_max <= x0 < details_max]
                    fees_toks = [t for x0, _x1, t in items if details_max <= x0 < fees_max]
                    amt_toks = [t for x0, _x1, t in items if fees_max <= x0 < amount_max]
                    bal_toks = [t for x0, _x1, t in items if x0 >= amount_max]

                    if date_toks and self.BUSINESS_DATE_PATTERN.match(date_toks[0]):
                        date_str = date_toks[0]
                        desc = " ".join(desc_toks).strip()
                        fees_str = " ".join(fees_toks).strip()
                        amt_str = " ".join(amt_toks).strip()
                        bal_str = " ".join(bal_toks).strip()

                        if not bal_str or not self.BUSINESS_AMOUNT_PATTERN.match(bal_str):
                            continue

                        balance = self._parse_sa_comma_amount(bal_str)
                        debit = 0.0
                        credit = 0.0

                        if fees_str and self.BUSINESS_AMOUNT_PATTERN.match(fees_str):
                            fval = self._parse_sa_comma_amount(fees_str)
                            if fval < 0:
                                debit += abs(fval)
                            else:
                                credit += fval

                        if amt_str and self.BUSINESS_AMOUNT_PATTERN.match(amt_str):
                            aval = self._parse_sa_comma_amount(amt_str)
                            if aval < 0:
                                debit += abs(aval)
                            else:
                                credit += aval

                        desc_upper = desc.upper()
                        if "BALANCE AS AT" in desc_upper:
                            closing_balance = balance
                            continue
                        if "BALANCE BROUGHT FORWARD" in desc_upper:
                            opening_balance = balance
                            rows.append(
                                create_transaction_row(
                                    date_str, "Opening Balance", 0.0, 0.0, balance
                                )
                            )
                            continue
                        if "INTEREST RATE CHANGE" in desc_upper and debit == 0.0 and credit == 0.0:
                            continue

                        rows.append(
                            create_transaction_row(date_str, desc, debit, credit, balance)
                        )
                    elif (
                        desc_toks
                        and not date_toks
                        and not fees_toks
                        and not amt_toks
                        and not bal_toks
                        and rows
                    ):
                        cont = " ".join(desc_toks).strip()
                        if cont and not cont.startswith(("Branch Code", "African Bank")):
                            rows[-1]["Description"] = (
                                f"{rows[-1]['Description']} {cont}"
                            ).strip()

        declared = (
            DeclaredTotals(
                opening_balance=opening_balance,
                closing_balance=closing_balance,
            )
            if opening_balance is not None or closing_balance is not None
            else None
        )
        self._business_cache = (account_type, rows, declared)
        return self._business_cache

    def extract_account_info(self) -> AccountInfo:
        """Extract account info from African Bank statement."""
        first_page = self._extract_first_page_text()
        account_number = None
        account_type = None
        declared_totals = None

        # Look for "Account Number 20008855885" or "Account Number: 84000002573"
        acc_match = re.search(
            r"Account\s*Number\s*:?\s*(\d{10,12})", first_page, re.IGNORECASE
        )
        if acc_match:
            account_number = acc_match.group(1)

        if self._is_business_statement(first_page):
            account_type, _rows, declared_totals = self._get_business_data()
        else:
            # Look for "Account Type Savings Pocket"
            type_match = re.search(
                r"Account\s*Type\s+([A-Za-z\s]+?)(?:\n|Account)",
                first_page,
                re.IGNORECASE,
            )
            if type_match:
                account_type = type_match.group(1).strip()

            # Also try "Account Name" pattern
            if not account_type:
                name_match = re.search(
                    r"Account\s*Name\s+([A-Za-z\s]+?)(?:\n|$)",
                    first_page,
                    re.IGNORECASE,
                )
                if name_match:
                    account_type = name_match.group(1).strip()

        return AccountInfo(
            bank=self.BANK_NAME,
            account_number=account_number,
            account_type=account_type,
            declared_totals=declared_totals,
        )

    def _clean_amount(self, amt: str) -> float:
        """Clean African Bank amount string to float."""
        return normalize_amount_string(amt)

    def _extract_legacy_transactions(self) -> pd.DataFrame:
        """Extract transactions from legacy YYYY/MM/DD African Bank statements."""
        rows = []

        for page_text in self._iterate_pages():
            for line in page_text.split("\n"):
                line = line.strip()

                # Skip header rows
                if not line:
                    continue
                if "TRANSACTION DATE" in line or "TRANSACTION DETAILS" in line:
                    continue
                if "BANK CHARGES" in line and "AMOUNT" in line and "BALANCE" in line:
                    continue

                # Handle Opening Balance line
                if "Opening Balance" in line and "TRANSACTION" not in line:
                    amounts = self.AMOUNT_PATTERN.findall(line)
                    if amounts:
                        balance = self._clean_amount(amounts[-1])
                        rows.append(create_transaction_row(
                            "", "Opening Balance", 0.0, 0.0, balance
                        ))
                    continue

                # Match date at start of line
                date_match = self.DATE_PATTERN.match(line)
                if not date_match:
                    continue

                date_str = parse_date_yyyy_mm_dd(date_match.group(1))

                # Find all amounts in the line
                amounts = self.AMOUNT_PATTERN.findall(line)
                if len(amounts) < 1:
                    continue

                # Clean amounts and determine if negative
                cleaned_amounts = []
                is_negative = []
                for amt in amounts:
                    val = self._clean_amount(amt)
                    cleaned_amounts.append(abs(val))
                    is_negative.append(val < 0 or amt.strip().startswith("-"))

                # Get rest of line after date
                rest_of_line = line[date_match.end():].strip()

                # Extract description (text before first amount)
                first_amt_match = self.AMOUNT_PATTERN.search(rest_of_line)
                if first_amt_match:
                    description = rest_of_line[:first_amt_match.start()].strip()
                else:
                    description = rest_of_line

                # African Bank format: Description [BANK_CHARGES] AMOUNT BALANCE
                # BANK_CHARGES is optional (can be blank or negative like -0.60)
                # AMOUNT is positive for credits, negative for debits
                # BALANCE is the running balance

                balance = cleaned_amounts[-1] if cleaned_amounts else 0.0

                debit = 0.0
                credit = 0.0

                # If we have at least 2 amounts, second to last is the transaction amount
                if len(cleaned_amounts) >= 2:
                    amt = cleaned_amounts[-2]
                    amt_is_neg = is_negative[-2]

                    if amt_is_neg:
                        debit = amt
                    else:
                        credit = amt

                    # If we have 3+ amounts, handle bank charges
                    if len(cleaned_amounts) >= 3:
                        charges = cleaned_amounts[-3]
                        charges_neg = is_negative[-3]
                        if charges > 0:
                            debit += charges

                # If only 1 amount (balance), calculate from balance change
                elif len(cleaned_amounts) == 1 and rows:
                    prev_balance = rows[-1]["Balance"]
                    diff = balance - prev_balance
                    if diff < 0:
                        debit = abs(diff)
                    else:
                        credit = diff

                rows.append(create_transaction_row(date_str, description, debit, credit, balance))

        return pd.DataFrame(rows)

    def extract_transactions(self) -> pd.DataFrame:
        """Extract transactions from African Bank statement."""
        first_page = self._extract_first_page_text()
        if self._is_business_statement(first_page):
            _account_type, rows, _declared = self._get_business_data()
            return pd.DataFrame(rows)
        return self._extract_legacy_transactions()
