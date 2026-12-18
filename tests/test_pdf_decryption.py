"""Tests for PDF decryption, filename passwords, SA reg variants, and multi-account API batches."""

import io
import json
import zipfile

import pymupdf
import pytest
from fastapi.testclient import TestClient
from pypdf import PdfReader, PdfWriter

import main
from services import pdf_generator
from services.pdf_decryption import (
    PdfPasswordError,
    decrypt_pdf_bytes,
    expand_password_candidates,
    extract_password_from_filename,
)


def _make_african_bank_legacy_pdf(account_number: str, opening: float = 1000.0) -> bytes:
    """Create a small, valid African Bank statement PDF in memory."""
    closing = opening + 500.0 - 50.0
    lines = [
        "African Bank",
        f"Account Number {account_number}",
        "Account Type Savings Pocket",
        "TRANSACTION DATE TRANSACTION DETAILS BANK CHARGES AMOUNT BALANCE",
        f"Opening Balance {opening:.2f}",
        f"2026/07/02 Deposit 500.00 {opening + 500.0:.2f}",
        f"2026/07/03 Debit Order -50.00 {closing:.2f}",
    ]
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_text((50, 60), "\n".join(lines), fontsize=10)
        return doc.tobytes()


def _encrypt_pdf(pdf_bytes: bytes, user_password: str, owner_password: str = "owner-secret") -> bytes:
    reader = PdfReader(io.BytesIO(pdf_bytes))
    writer = PdfWriter()
    for page in reader.pages:
        writer.add_page(page)
    writer.encrypt(user_password=user_password, owner_password=owner_password)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def test_extract_password_from_filename_preserves_suffixes_and_periods():
    assert extract_password_from_filename("2. Jul_Pass=201422178907.pdf") == (
        "201422178907",
        "2. Jul.pdf",
    )
    assert extract_password_from_filename("stmt_pass=abc123_(1).pdf") == (
        "abc123",
        "stmt_(1).pdf",
    )
    assert extract_password_from_filename("stmt_Pass=secret.2026.pdf") == (
        "secret.2026",
        "stmt.pdf",
    )
    assert extract_password_from_filename("plain_statement.pdf") == (
        None,
        "plain_statement.pdf",
    )


def test_expand_password_candidates_adds_sa_reg_variants_in_order():
    assert expand_password_candidates(["201422178907"]) == [
        "201422178907",
        "2014/221789/07",
    ]
    assert expand_password_candidates(["2014-221789-07"]) == [
        "2014-221789-07",
        "2014/221789/07",
    ]
    assert expand_password_candidates(["2014/221789/07"]) == [
        "2014/221789/07",
        "201422178907",
    ]
    assert expand_password_candidates([None, "", "  ", "pw1", "pw1", " pw2 "]) == [
        "pw1",
        " pw2 ",
        "pw2",
    ]


@pytest.mark.parametrize(
    "filename,pdf_password,ui_passwords,expected_name",
    [
        ("2. Jul_Pass=201422178907.pdf", "2014/221789/07", None, "2. Jul.pdf"),
        ("stmt_pass=2014-221789-07_(1).pdf", "2014/221789/07", None, "stmt_(1).pdf"),
        ("stmt.pdf", "201422178907", ["2014/221789/07"], "stmt.pdf"),
        ("stmt_pass=wrong.pdf", "actual-pw", ["actual-pw"], "stmt.pdf"),
        ("stmt_Pass=actual-pw.pdf", "actual-pw", ["wrong-ui"], "stmt.pdf"),
    ],
)
def test_decrypt_pdf_bytes_variants_and_fallback(
    filename, pdf_password, ui_passwords, expected_name
):
    plain = _make_african_bank_legacy_pdf("20008855885")
    encrypted = _encrypt_pdf(plain, user_password=pdf_password)
    decrypted, clean_name = decrypt_pdf_bytes(encrypted, filename, passwords=ui_passwords)
    assert clean_name == expected_name
    assert PdfReader(io.BytesIO(decrypted)).is_encrypted is False


def test_ui_passwords_take_priority_over_filename_password(monkeypatch):
    from services import pdf_decryption

    plain = _make_african_bank_legacy_pdf("20008855885")
    encrypted = _encrypt_pdf(plain, user_password="box-pw")

    tried: list[str] = []
    orig_try = pdf_decryption._try_decrypt_reader_to_bytes

    def spy_try(reader, candidates):
        tried.extend(candidates)
        return orig_try(reader, candidates)

    monkeypatch.setattr(pdf_decryption, "_try_decrypt_reader_to_bytes", spy_try)

    decrypted, clean_name = decrypt_pdf_bytes(
        encrypted,
        "stmt_Pass=name-pw.pdf",
        passwords=["box-pw"],
    )
    assert clean_name == "stmt.pdf"
    assert PdfReader(io.BytesIO(decrypted)).is_encrypted is False
    assert tried == ["box-pw", "name-pw"]


def test_owner_only_encrypted_pdf_opens_without_password():
    plain = _make_african_bank_legacy_pdf("20008855885")
    owner_only = _encrypt_pdf(plain, user_password="", owner_password="owner-only")
    decrypted, clean_name = decrypt_pdf_bytes(owner_only, "owner_only.pdf")
    assert clean_name == "owner_only.pdf"
    assert len(PdfReader(io.BytesIO(decrypted)).pages) == 1


def test_missing_vs_incorrect_password_errors_do_not_leak_secrets():
    plain = _make_african_bank_legacy_pdf("20008855885")
    encrypted = _encrypt_pdf(plain, user_password="SuperSecretValue")

    with pytest.raises(PdfPasswordError) as missing_exc:
        decrypt_pdf_bytes(encrypted, "statement.pdf")
    assert missing_exc.value.missing_password is True
    assert "password-protected" in str(missing_exc.value).lower()
    assert "SuperSecretValue" not in str(missing_exc.value)

    with pytest.raises(PdfPasswordError) as wrong_exc:
        decrypt_pdf_bytes(encrypted, "statement.pdf", passwords=["WrongGuess999"])
    assert wrong_exc.value.missing_password is False
    assert "incorrect password" in str(wrong_exc.value).lower()
    assert "WrongGuess999" not in str(wrong_exc.value)
    assert "SuperSecretValue" not in str(wrong_exc.value)


def test_parse_json_multi_account_mixed_passwords_and_plain(monkeypatch):
    monkeypatch.setattr(pdf_generator, "_logo_flowable", lambda **_: None)
    pdf_a = _encrypt_pdf(_make_african_bank_legacy_pdf("11111111111", 1000.0), "alpha-pw")
    pdf_b = _encrypt_pdf(_make_african_bank_legacy_pdf("22222222222", 2000.0), "2014/221789/07")
    pdf_c = _make_african_bank_legacy_pdf("33333333333", 3000.0)
    pdf_d = _encrypt_pdf(_make_african_bank_legacy_pdf("44444444444", 4000.0), "inline-pw")

    files = [
        ("files", ("acct_a.pdf", pdf_a, "application/pdf")),
        ("files", ("acct_b.pdf", pdf_b, "application/pdf")),
        ("files", ("acct_c.pdf", pdf_c, "application/pdf")),
        ("files", ("acct_d_Pass=inline-pw.pdf", pdf_d, "application/pdf")),
    ]

    with TestClient(main.app) as client:
        resp = client.post(
            "/parse/json",
            files=files,
            data={"passwords": json.dumps(["alpha-pw", "201422178907"])},
        )

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["successful_files"] == 4
    assert payload["coverage"]["accounts_detected"] == 4
    filenames = [v["filename"] for v in payload["verification"]]
    assert filenames == ["acct_a.pdf", "acct_b.pdf", "acct_c.pdf", "acct_d.pdf"]
    dumped = json.dumps(payload)
    assert "alpha-pw" not in dumped
    assert "inline-pw" not in dumped
    assert "201422178907" not in dumped


def test_parse_zip_supports_multi_passwords(monkeypatch):
    monkeypatch.setattr(pdf_generator, "_logo_flowable", lambda **_: None)
    pdf_a = _encrypt_pdf(_make_african_bank_legacy_pdf("11111111111", 1000.0), "pw-one")
    pdf_b = _encrypt_pdf(_make_african_bank_legacy_pdf("22222222222", 2000.0), "pw-two")

    with TestClient(main.app) as client:
        resp = client.post(
            "/parse",
            files=[
                ("files", ("one.pdf", pdf_a, "application/pdf")),
                ("files", ("two.pdf", pdf_b, "application/pdf")),
            ],
            data={"passwords": json.dumps(["pw-one", "pw-two"])},
        )

    assert resp.status_code == 200
    with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
        names = zf.namelist()
        assert "one.verification.json" in names
        assert "two.verification.json" in names
        assert any(n.endswith(".xlsx") for n in names)
        assert any(n.endswith(".pdf") for n in names)


def test_parse_json_single_encrypted_file_returns_400_without_leaking_password():
    pdf_a = _encrypt_pdf(_make_african_bank_legacy_pdf("11111111111"), "correct-pw")
    with TestClient(main.app) as client:
        missing = client.post(
            "/parse/json",
            files=[("files", ("locked.pdf", pdf_a, "application/pdf"))],
        )
        wrong = client.post(
            "/parse/json",
            files=[("files", ("locked_Pass=bad-guess.pdf", pdf_a, "application/pdf"))],
            data={"passwords": json.dumps(["also-wrong"])},
        )

    assert missing.status_code == 400
    assert "password-protected" in missing.json()["detail"].lower()

    assert wrong.status_code == 400
    assert "incorrect password" in wrong.json()["detail"].lower()
    assert "bad-guess" not in wrong.text
    assert "also-wrong" not in wrong.text
    assert "correct-pw" not in wrong.text
