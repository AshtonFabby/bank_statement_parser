"""Shared PDF unwrapping and password decryption helpers."""

from __future__ import annotations

import io
import os
import re
import tempfile
from pathlib import Path
from typing import Optional, Sequence

from pypdf import PdfReader, PdfWriter

_PASS_PATTERN = re.compile(r"_pass=([^_]+?)(?=_|\.[pP][dD][fF]$|$)", re.IGNORECASE)
_SA_REG_DIGITS_RE = re.compile(r"^\d{12}$")
_SA_REG_HYPHEN_RE = re.compile(r"^\d{4}-\d{6}-\d{2}$")
_SA_REG_SLASH_RE = re.compile(r"^\d{4}/\d{6}/\d{2}$")


class PdfPasswordError(Exception):
    """Raised when an encrypted PDF cannot be decrypted."""

    def __init__(self, message: str, *, missing_password: bool = False):
        super().__init__(message)
        self.missing_password = missing_password


def extract_password_from_filename(filename: str) -> tuple[Optional[str], str]:
    """Extract and strip a `_pass=<password>` segment from a filename.

    Preserves trailing conflict suffixes such as `_(1).pdf` and handles
    periods inside the password before the `.pdf` extension.
    """
    match = _PASS_PATTERN.search(filename)
    if not match:
        return None, filename

    password = match.group(1)
    clean_filename = filename[: match.start()] + filename[match.end() :]
    return password, clean_filename


def expand_password_candidates(passwords: Sequence[Optional[str]]) -> list[str]:
    """Expand and deduplicate password candidates while preserving order.

    Tries each password as-is first, then stripped whitespace, then South
    African company registration number formatting variants (`YYYYNNNNNNNN`,
    `YYYY-NNNNNN-NN`, and `YYYY/NNNNNN/NN`).
    """
    candidates: list[str] = []
    seen: set[str] = set()

    def _add(candidate: Optional[str]) -> None:
        if candidate and candidate not in seen:
            seen.add(candidate)
            candidates.append(candidate)

    for raw in passwords:
        if not raw or not isinstance(raw, str) or not raw.strip():
            continue

        _add(raw)
        stripped = raw.strip()
        if stripped != raw:
            _add(stripped)

        if _SA_REG_DIGITS_RE.fullmatch(stripped):
            _add(f"{stripped[:4]}/{stripped[4:10]}/{stripped[10:]}")
        elif _SA_REG_HYPHEN_RE.fullmatch(stripped):
            _add(stripped.replace("-", "/"))
        elif _SA_REG_SLASH_RE.fullmatch(stripped):
            _add(stripped.replace("/", ""))

    return candidates


def unwrap_java_serialized_pdf_bytes(contents: bytes) -> bytes:
    """Strip a Java-serialized byte[] header if one wraps the PDF stream."""
    if contents[:2] == b"\xac\xed":
        pdf_start = contents.find(b"%PDF")
        if pdf_start > 0:
            return contents[pdf_start:]
    return contents


def unwrap_java_serialized_pdf_file(pdf_path: str) -> None:
    """Unwrap a Java-serialized PDF file in place on disk if needed."""
    path = Path(pdf_path)
    with path.open("rb") as f:
        header = f.read(2)
    if header == b"\xac\xed":
        contents = path.read_bytes()
        unwrapped = unwrap_java_serialized_pdf_bytes(contents)
        if unwrapped is not contents:
            path.write_bytes(unwrapped)


def _try_decrypt_reader_to_bytes(
    reader: PdfReader,
    candidates: Sequence[str],
) -> Optional[bytes]:
    """Try each candidate password on an encrypted PdfReader.

    Returns decrypted PDF bytes on success, or None if no candidate unlocked it.
    """
    for candidate in candidates:
        try:
            result = reader.decrypt(candidate)
        except Exception:
            continue

        if result:
            writer = PdfWriter()
            for page in reader.pages:
                writer.add_page(page)
            out = io.BytesIO()
            writer.write(out)
            decrypted_bytes = out.getvalue()
            # Confirm pages can be read cleanly from the written output.
            verify_reader = PdfReader(io.BytesIO(decrypted_bytes))
            _ = len(verify_reader.pages)
            return decrypted_bytes

    return None


def decrypt_pdf_bytes(
    contents: bytes,
    filename: str,
    passwords: Optional[Sequence[str]] = None,
) -> tuple[bytes, str]:
    """Unwrap Java-serialized wrappers and decrypt PDF bytes if encrypted.

    Returns `(pdf_bytes, clean_filename)`. Raises `PdfPasswordError` when an
    encrypted PDF requires a missing or invalid password. Non-PDF/corrupt byte
    streams are returned unwrapped so downstream `detect_bank` reports
    `INVALID_PDF` consistently.
    """
    unwrapped = unwrap_java_serialized_pdf_bytes(contents)
    filename_password, clean_filename = extract_password_from_filename(filename)

    try:
        reader = PdfReader(io.BytesIO(unwrapped))
    except Exception:
        return unwrapped, clean_filename

    if not reader.is_encrypted:
        return unwrapped, clean_filename

    # Owner-only restrictions open with an empty user password.
    try:
        if reader.decrypt(""):
            return unwrapped, clean_filename
    except Exception:
        pass

    raw_inputs: list[Optional[str]] = list(passwords) if passwords else []
    raw_inputs.append(filename_password)
    candidates = expand_password_candidates(raw_inputs)

    if not candidates:
        raise PdfPasswordError(
            "PDF is password-protected. Please provide a password.",
            missing_password=True,
        )

    decrypted = _try_decrypt_reader_to_bytes(reader, candidates)
    if decrypted is None:
        raise PdfPasswordError(
            "Incorrect password for encrypted PDF.",
            missing_password=False,
        )

    return decrypted, clean_filename


def decrypt_pdf_file(
    pdf_path: str,
    filename: str,
    passwords: Optional[Sequence[str]] = None,
) -> str:
    """Unwrap and decrypt a PDF file in place on disk, returning clean filename.

    Raises `PdfPasswordError` if the PDF is encrypted and cannot be unlocked.
    """
    unwrap_java_serialized_pdf_file(pdf_path)
    filename_password, clean_filename = extract_password_from_filename(filename)

    path = Path(pdf_path)
    contents = path.read_bytes()

    try:
        reader = PdfReader(io.BytesIO(contents))
    except Exception:
        return clean_filename

    if not reader.is_encrypted:
        return clean_filename

    try:
        if reader.decrypt(""):
            return clean_filename
    except Exception:
        pass

    raw_inputs: list[Optional[str]] = list(passwords) if passwords else []
    raw_inputs.append(filename_password)
    candidates = expand_password_candidates(raw_inputs)

    if not candidates:
        raise PdfPasswordError(
            "PDF is password-protected. Please provide a password.",
            missing_password=True,
        )

    decrypted = _try_decrypt_reader_to_bytes(reader, candidates)
    if decrypted is None:
        raise PdfPasswordError(
            "Incorrect password for encrypted PDF.",
            missing_password=False,
        )

    # Atomic replace in the same directory avoids partial writes or Windows lock issues.
    tmp_fd, tmp_name = tempfile.mkstemp(suffix=".pdf", dir=str(path.parent))
    try:
        with os.fdopen(tmp_fd, "wb") as tmp_file:
            tmp_file.write(decrypted)
        os.replace(tmp_name, pdf_path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise

    return clean_filename
