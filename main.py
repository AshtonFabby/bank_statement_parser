"""Bank Statement Parser API.

A FastAPI application for parsing South African bank statements.
Supports multiple banks with auto-detection.
"""

import asyncio
import contextlib
import gc
import io
import json
import math
import os
import re
import shutil
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path
from typing import List, Optional, Sequence
from urllib.parse import unquote
from uuid import uuid4

import anyio
import certifi
import httpx
import pandas as pd
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from pypdf import PdfReader, PdfWriter

from parsers import SUPPORTED_BANKS, detect_bank, get_parser_by_id
from services import (
    calculate_activity_volume,
    calculate_coverage,
    calculate_revenue,
    calculate_summary,
    verify_and_correct,
)
from services.pdf_decryption import (
    PdfPasswordError,
    decrypt_pdf_file,
    extract_password_from_filename,
)

app = FastAPI(
    title="Bank Statement Parser API",
    description="Parse bank statements from major South African banks. Supports single or multiple file uploads or URLs.",
    version="2.2.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Resource limits — the API runs on a 1GB instance, so every ingress path is
# size-capped and heavy work is serialized through a single semaphore slot.
MAX_PDF_BYTES = int(os.getenv("MAX_PDF_BYTES", str(30 * 1024 * 1024)))
# 0 (the default) means no per-request file cap. Set a positive
# MAX_FILES_PER_REQUEST to re-impose a limit (e.g. on a small hosting instance).
MAX_FILES_PER_REQUEST = int(os.getenv("MAX_FILES_PER_REQUEST", "0"))
MAX_JSON_UPLOAD_BYTES = int(os.getenv("MAX_JSON_UPLOAD_BYTES", str(20 * 1024 * 1024)))
MAX_BODY_BYTES = int(os.getenv("MAX_BODY_BYTES", str(100 * 1024 * 1024)))

# Limits concurrent heavy requests (parse/report generation). Waiting requests
# queue on the event loop at near-zero memory cost instead of each holding
# PDFs and DataFrames simultaneously.
_HEAVY_SEMAPHORE = asyncio.Semaphore(int(os.getenv("MAX_CONCURRENT_HEAVY", "1")))


@app.middleware("http")
async def _reject_oversized_bodies(request, call_next):
    content_length = request.headers.get("content-length")
    if content_length and content_length.isdigit() and int(content_length) > MAX_BODY_BYTES:
        return JSONResponse(
            status_code=413,
            content={
                "detail": f"Request body too large (max {MAX_BODY_BYTES // (1024 * 1024)}MB)."
            },
        )
    return await call_next(request)


def _upload_size(file: UploadFile) -> Optional[int]:
    """Best-effort size of an UploadFile without reading it into memory."""
    if file.size is not None:
        return file.size
    try:
        file.file.seek(0, os.SEEK_END)
        size = file.file.tell()
        file.file.seek(0)
        return size
    except (OSError, AttributeError):
        return None


async def _read_json_upload(file: UploadFile) -> str:
    """Read a JSON upload with a size cap."""
    size = _upload_size(file)
    if size is not None and size > MAX_JSON_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"JSON upload too large (max {MAX_JSON_UPLOAD_BYTES // (1024 * 1024)}MB).",
        )
    return (await file.read()).decode()


@app.get("/")
def read_root():
    """Get API information and supported banks."""
    return {
        "message": "Bank Statement Parser API",
        "version": "2.2.0",
        "supported_banks": SUPPORTED_BANKS,
        "endpoints": {
            "/parse": "POST - Upload one or more PDFs or provide links (returns ZIP with combined Excel + PDF)",
            "/parse/json": "POST - Upload one or more PDFs or provide links (returns JSON with combined results)",
        },
    }


@app.get("/banks")
def list_banks():
    """List all supported banks."""
    return {"supported_banks": SUPPORTED_BANKS}


def _error_result(
    filename: str, error: str, status_code: int = 400, bank_name: Optional[str] = None
) -> dict:
    _, clean_filename = extract_password_from_filename(filename)
    return {
        "filename": clean_filename,
        "bank_name": bank_name,
        "summary": None,
        "df": None,
        "error": error,
        "status_code": status_code,
    }


def _normalize_pdf_file(
    pdf_path: str, filename: str, passwords: Optional[Sequence[str]] = None
) -> str:
    """Unwrap Java-serialized wrappers and decrypt password-protected PDFs
    in place on the temp file. Returns the cleaned filename.
    """
    return decrypt_pdf_file(pdf_path, filename, passwords=passwords)


def _parse_pdf_path_sync(
    pdf_path: str, filename: str, passwords: Optional[Sequence[str]] = None
) -> dict:
    """Parse a PDF from disk and return a structured result.

    Runs in a worker thread — must not raise HTTPException; errors are
    reported via the result dict's `error`/`status_code` fields.
    """
    try:
        filename = _normalize_pdf_file(pdf_path, filename, passwords=passwords)
    except PdfPasswordError as e:
        return _error_result(filename, str(e), status_code=400)
    except Exception as e:
        return _error_result(filename, f"Failed to read PDF: {str(e)}")

    bank_id = detect_bank(pdf_path)
    if bank_id == "INVALID_PDF":
        return _error_result(
            filename,
            "Could not be opened. The file may be corrupted or is not a valid PDF.",
        )
    if not bank_id:
        return _error_result(filename, "Bank not recognised.")

    with open(pdf_path, "rb") as pdf_handle:
        parser = get_parser_by_id(bank_id, pdf_handle)
        if not parser:
            return _error_result(filename, "Bank not recognised.")

        try:
            account_info, df = parser.parse()
            unreadable_descriptions = parser.unreadable_descriptions
        except Exception as e:
            return _error_result(
                filename,
                f"Failed to parse statement: {str(e)}",
                status_code=500,
                bank_name=parser.BANK_NAME,
            )
        finally:
            del parser

    if df.empty:
        return _error_result(
            filename, "No transactions detected.", bank_name=account_info.bank
        )

    summary = calculate_summary(df)

    return {
        "bank_name": account_info.bank,
        "bank_id": bank_id,
        "account_number": account_info.account_number,
        "declared_totals": account_info.declared_totals,
        "unreadable_descriptions": unreadable_descriptions,
        "summary": summary,
        "df": df,
        "filename": filename,
        "error": None,
    }


async def _parse_pdf_file(
    pdf_path: str,
    filename: str,
    raise_on_error: bool = True,
    passwords: Optional[Sequence[str]] = None,
) -> dict:
    """Run the blocking parse in a worker thread so the event loop stays free."""
    result = await anyio.to_thread.run_sync(
        _parse_pdf_path_sync, pdf_path, filename, passwords
    )
    if result["error"] and raise_on_error:
        raise HTTPException(
            status_code=result.get("status_code", 400), detail=result["error"]
        )
    return result


async def process_single_file(
    file: UploadFile,
    raise_on_error: bool = True,
    passwords: Optional[Sequence[str]] = None,
) -> dict:
    """Process a single PDF upload and return parsed data.

    The upload is copied to a temp file and parsed from disk so the PDF bytes
    never need to be held in memory.
    """
    if not file.filename.lower().endswith(".pdf"):
        error_msg = "Only PDF files are accepted."
        if raise_on_error:
            raise HTTPException(status_code=400, detail=error_msg)
        return _error_result(file.filename, error_msg)

    size = _upload_size(file)
    if size is not None and size > MAX_PDF_BYTES:
        error_msg = f"File too large (max {MAX_PDF_BYTES // (1024 * 1024)}MB)."
        if raise_on_error:
            raise HTTPException(status_code=413, detail=error_msg)
        return _error_result(file.filename, error_msg, status_code=413)

    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
            tmp_path = tmp.name
            await file.seek(0)
            await anyio.to_thread.run_sync(shutil.copyfileobj, file.file, tmp)
        return await _parse_pdf_file(
            tmp_path, file.filename, raise_on_error, passwords=passwords
        )
    finally:
        if tmp_path:
            with contextlib.suppress(OSError):
                os.unlink(tmp_path)


def _sanitize_for_json(obj):
    """Recursively replace NaN/Infinity with None so the result is JSON-safe."""
    if isinstance(obj, float) and (math.isnan(obj) or math.isinf(obj)):
        return None
    if isinstance(obj, dict):
        return {k: _sanitize_for_json(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_sanitize_for_json(v) for v in obj]
    return obj


def _standardize_dataframe(df: pd.DataFrame) -> pd.DataFrame:
    """Standardize a transaction DataFrame so Excel and PDF use identical clean data.

    Takes ownership of `df` and may mutate it — callers must pass a frame they
    no longer need (all current call sites pass freshly-built frames).

    - Coerces Debit/Credit/Balance to numeric (invalid → 0.0)
    - Parses Date with dayfirst=True, drops rows with unparseable dates
    - Re-formats Date back to DD/MM/YYYY strings for consistent downstream use
    """
    for col in ("Debit", "Credit", "Balance"):
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0.0)

    if "Date" in df.columns:
        parsed = pd.to_datetime(df["Date"], dayfirst=True, errors="coerce")
        df = df[parsed.notna()].copy()
        parsed = parsed[parsed.notna()]
        df["_parsed_date"] = parsed
        df["Date"] = parsed.dt.strftime("%d/%m/%Y")
        df = df.sort_values("_parsed_date", kind="stable").reset_index(drop=True)
        df = df.drop(columns=["_parsed_date"])

    return df


def _verify_grouped_results(
    df: pd.DataFrame,
) -> tuple[pd.DataFrame, list]:
    """Verify and correct transactions, grouping by Source column if present.

    Returns a tuple of (corrected_df, verification_results) where
    verification_results is a list of VerificationResult objects
    suitable for passing to generate_summary_pdf().
    """
    verification_results: list = []
    corrected_dfs: list[pd.DataFrame] = []

    if "Source" in df.columns and df["Source"].nunique() > 1:
        for source_name, group in df.groupby("Source", sort=False):
            corrected_df, vr = verify_and_correct(
                group.reset_index(drop=True),
                filename=str(source_name),
                bank_name=str(source_name),
                bank_id="",
                account_number=None,
            )
            verification_results.append(vr)
            corrected_df["Source"] = source_name
            corrected_dfs.append(corrected_df)
        combined = pd.concat(corrected_dfs, ignore_index=True)
    else:
        source = df["Source"].iloc[0] if "Source" in df.columns else "combined"
        corrected_df, vr = verify_and_correct(
            df.reset_index(drop=True),
            filename=str(source),
            bank_name=str(source),
            bank_id="",
            account_number=None,
        )
        verification_results.append(vr)
        combined = corrected_df

    return combined, verification_results


def _deduplicate_transactions(df: pd.DataFrame) -> pd.DataFrame:
    """Remove overlapping entries while keeping genuine repeated transactions.

    Uploads supply an internal ``_Document`` identifier in addition to their
    account ``Source``. These match on account, date, amounts and balance,
    since history exports can reword the same transaction's description.

    Legacy records without that identifier match when they share
    the same Date, Description, Debit, and Credit values (Balance is intentionally
    excluded because it can differ between document types for the same transaction).
    The first occurrence is kept so bank-statement data takes precedence over
    transaction-history data when files are ordered that way.

    Matching is by *occurrence*, not by value alone: a transaction repeated
    within one document is a repeat of a real event, not a duplicate. FNB
    statements routinely carry several identical same-day collections (e.g.
    two R1,392.57 debits on the same date, each moving the balance), and
    keying on values alone silently deletes the second one. Numbering each
    row against its own document means the Nth occurrence in one document
    only ever cancels the Nth occurrence in another.
    """
    key = ["Date", "Description", "Debit", "Credit"]
    working = df.copy()

    if "_Document" in working.columns:
        # Uploads carry separate document and account identities. The same
        # ledger entry can have a differently worded reference in a history
        # export, so match its date, amounts and balance within that account.
        # Occurrence counts preserve genuine repetitions inside a document.
        ledger_key = ["Source", "Date", "Debit", "Credit", "Balance"]
        working["_occurrence"] = working.groupby(
            ["_Document"] + ledger_key, dropna=False
        ).cumcount()
        return (
            working.drop_duplicates(subset=ledger_key + ["_occurrence"], keep="first")
            .drop(columns=["_occurrence", "_Document"])
            .reset_index(drop=True)
        )

    # Position of this row among identical rows *within its own document*.
    # Without a Source column the input is a single document, so every row
    # keeps its own count and nothing is dropped.
    group = (["Source"] if "Source" in working.columns else []) + key
    working["_occurrence"] = working.groupby(group, dropna=False).cumcount()

    return (
        working.drop_duplicates(subset=key + ["_occurrence"], keep="first")
        .drop(columns="_occurrence")
        .reset_index(drop=True)
    )


def _account_source(bank_name: str, account_number) -> str:
    """Build the per-account identity used as the ``Source`` grouping key.

    ``Source`` drives the account count (``calculate_coverage``), per-account
    balance-chain verification (``_verify_grouped_results``) and dedup
    partitioning (``_deduplicate_transactions``). Keying on the bank name alone
    collapses every account at one bank into a single "account", so distinct
    accounts must carry distinct identities. Standard Bank history exports pad
    account numbers with zeros, unlike monthly statements; a missing number
    falls back to the bank name (best effort — the bank's accounts can't be
    told apart without one).
    """
    if account_number:
        number = str(account_number).strip()
        if bank_name == "Standard Bank" and number.isdigit():
            number = number.lstrip("0") or "0"
        return f"{bank_name} ({number})"
    return bank_name


async def process_single_url(
    url: str,
    raise_on_error: bool = True,
    passwords: Optional[Sequence[str]] = None,
) -> dict:
    """Download a PDF from a URL (streamed to disk, size-capped) and parse it."""
    filename = unquote(url.split("/")[-1].split("?")[0])
    if not filename.lower().endswith(".pdf"):
        filename = filename + ".pdf"

    def _too_large(detail: str) -> dict:
        if raise_on_error:
            raise HTTPException(status_code=413, detail=detail)
        return _error_result(filename, detail, status_code=413)

    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            suffix=".pdf", delete=False
        ) as tmp:
            tmp_path = tmp.name
            async with httpx.AsyncClient(
                timeout=120.0, verify=certifi.where()
            ) as client:
                async with client.stream("GET", url) as response:
                    if response.status_code != 200:
                        error_msg = (
                            f"Failed to download file: HTTP {response.status_code}"
                        )
                        if raise_on_error:
                            raise HTTPException(status_code=400, detail=error_msg)
                        return _error_result(filename, error_msg)

                    content_length = response.headers.get("content-length")
                    if content_length and content_length.isdigit():
                        if int(content_length) > MAX_PDF_BYTES:
                            return _too_large(
                                f"File too large (max {MAX_PDF_BYTES // (1024 * 1024)}MB)."
                            )

                    received = 0
                    async for chunk in response.aiter_bytes():
                        received += len(chunk)
                        if received > MAX_PDF_BYTES:
                            return _too_large(
                                f"File too large (max {MAX_PDF_BYTES // (1024 * 1024)}MB)."
                            )
                        tmp.write(chunk)

        return await _parse_pdf_file(
            tmp_path, filename, raise_on_error, passwords=passwords
        )
    except httpx.RequestError as e:
        error_msg = f"Failed to download file: {str(e)}"
        if raise_on_error:
            raise HTTPException(status_code=400, detail=error_msg)
        return _error_result(filename, error_msg)
    finally:
        if tmp_path:
            with contextlib.suppress(OSError):
                os.unlink(tmp_path)


def _parse_links_field(links: Optional[str]) -> List[str]:
    """Parse and validate the `links` form field into a list of URLs."""
    if not links:
        return []
    try:
        url_list = json.loads(links)
    except json.JSONDecodeError:
        raise HTTPException(
            status_code=400, detail="'links' must be a valid JSON array of URLs."
        )
    if not isinstance(url_list, list):
        raise HTTPException(
            status_code=400, detail="'links' must be a valid JSON array of URLs."
        )
    return url_list


def _parse_passwords_field(
    password: Optional[str], passwords: Optional[str]
) -> tuple[list[str], dict[str, list[str]]]:
    """Parse optional `password` and `passwords` form fields.

    `passwords` may be a JSON array of password strings or a JSON object mapping
    filenames/URLs (or `"__default__"`) to a password string or array.
    """
    global_passwords: list[str] = []
    per_target: dict[str, list[str]] = {}

    if password is not None and password != "":
        global_passwords.append(password)

    if not passwords:
        return global_passwords, per_target

    try:
        parsed = json.loads(passwords)
    except json.JSONDecodeError:
        raise HTTPException(
            status_code=400,
            detail="'passwords' must be a valid JSON array of strings or object mapping filenames/URLs to passwords.",
        )

    if isinstance(parsed, list):
        if not all(isinstance(item, str) for item in parsed):
            raise HTTPException(
                status_code=400,
                detail="'passwords' array items must all be strings.",
            )
        global_passwords.extend(item for item in parsed if item)
        return global_passwords, per_target

    if isinstance(parsed, dict):
        for key, value in parsed.items():
            if not isinstance(key, str):
                raise HTTPException(
                    status_code=400,
                    detail="'passwords' object keys must be strings.",
                )
            if isinstance(value, str):
                vals = [value] if value else []
            elif isinstance(value, list) and all(isinstance(item, str) for item in value):
                vals = [item for item in value if item]
            else:
                raise HTTPException(
                    status_code=400,
                    detail="'passwords' object values must be strings or arrays of strings.",
                )
            if not vals:
                continue
            if key == "__default__":
                global_passwords.extend(vals)
            else:
                per_target.setdefault(key, []).extend(vals)
        return global_passwords, per_target

    raise HTTPException(
        status_code=400,
        detail="'passwords' must be a JSON array of strings or object mapping filenames/URLs to passwords.",
    )


def _resolve_passwords_for_target(
    keys: Sequence[Optional[str]],
    global_passwords: Sequence[str],
    per_target: dict[str, list[str]],
) -> list[str]:
    """Return ordered, deduplicated passwords for a given upload or URL."""
    resolved: list[str] = []
    seen: set[str] = set()

    def _add_all(items: Sequence[str]) -> None:
        for item in items:
            if item and item not in seen:
                seen.add(item)
                resolved.append(item)

    for key in keys:
        if key and key in per_target:
            _add_all(per_target[key])
    _add_all(global_passwords)
    return resolved


def _file_target_keys(filename: Optional[str]) -> list[str]:
    if not filename:
        return []
    _, clean = extract_password_from_filename(filename)
    return [filename, clean]


def _url_target_keys(url: str) -> list[str]:
    raw_name = unquote(url.split("/")[-1].split("?")[0])
    _, clean = extract_password_from_filename(raw_name)
    return [url, raw_name, clean]


def _check_file_count(total_count: int) -> None:
    # A non-positive limit disables the cap entirely (unlimited files).
    if MAX_FILES_PER_REQUEST > 0 and total_count > MAX_FILES_PER_REQUEST:
        raise HTTPException(
            status_code=413,
            detail=f"Too many files (max {MAX_FILES_PER_REQUEST} per request).",
        )


def _build_parse_zip_sync(results: list, errors: list, timestamp: str) -> io.BytesIO:
    """Assemble the combined Excel + summary PDF ZIP. Runs in a worker thread."""
    from services import generate_summary_pdf  # lazy: pulls in reportlab

    zip_buffer = io.BytesIO()

    with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zip_file:
        all_dfs = []
        verification_results = []
        for document_index, result in enumerate(results):
            corrected_df, vr = verify_and_correct(
                result["df"],
                filename=result["filename"],
                bank_name=result["bank_name"],
                bank_id=result.get("bank_id", ""),
                account_number=result.get("account_number"),
                declared_totals=result.get("declared_totals"),
                unreadable_descriptions=result.get("unreadable_descriptions", 0),
            )
            result["df"] = None
            verification_results.append(vr)
            corrected_df["Source"] = _account_source(
                result["bank_name"], result.get("account_number")
            )
            if result.get("account_number"):
                corrected_df["_Document"] = document_index
            all_dfs.append(corrected_df)

            v_filename = Path(result["filename"]).stem + ".verification.json"
            zip_file.writestr(
                v_filename, json.dumps(vr.to_dict(), indent=2, default=str)
            )

        combined_df = _standardize_dataframe(
            _deduplicate_transactions(pd.concat(all_dfs, ignore_index=True))
        )
        del all_dfs

        combined_excel_buffer = io.BytesIO()
        combined_df.to_excel(combined_excel_buffer, index=False, engine="xlsxwriter")
        zip_file.writestr(
            f"combined_parsed_{timestamp}.xlsx", combined_excel_buffer.getvalue()
        )
        del combined_excel_buffer

        combined_summary = calculate_summary(combined_df)
        combined_coverage = calculate_coverage(combined_df)
        combined_activity = calculate_activity_volume(combined_df)
        combined_revenue = calculate_revenue(combined_df)
        combined_pdf_buffer = generate_summary_pdf(
            combined_df,
            combined_summary,
            combined_coverage,
            combined_activity,
            combined_revenue,
            verification_results=verification_results,
        )
        zip_file.writestr(
            f"combined_summary_{timestamp}.pdf", combined_pdf_buffer.getvalue()
        )
        del combined_pdf_buffer

        if errors:
            error_report = "Files that could not be parsed:\n\n"
            for e in errors:
                error_report += f"- {e['filename']}: {e['error']}\n"
            zip_file.writestr("parsing_errors.txt", error_report)

    zip_buffer.seek(0)
    return zip_buffer


@app.post("/parse")
async def parse_statement(
    files: Optional[List[UploadFile]] = File(None),
    links: Optional[str] = Form(None),
    password: Optional[str] = Form(None),
    passwords: Optional[str] = Form(None),
):
    """Parse one or more bank statement PDFs and return combined Excel + summary PDF in a ZIP file.

    Accepts either:
    - `files`: one or more PDF file uploads (multipart form)
    - `links`: JSON array of PDF URLs (form field), e.g. `["https://...","https://..."]`
    - `password` / `passwords`: optional decryption password string or JSON list/map
    """
    if not files and not links:
        raise HTTPException(
            status_code=400, detail="Provide either 'files' or 'links'."
        )

    url_list = _parse_links_field(links)
    global_passwords, per_target_passwords = _parse_passwords_field(password, passwords)
    total_count = len(files or []) + len(url_list)
    _check_file_count(total_count)
    raise_on_error = total_count == 1

    async with _HEAVY_SEMAPHORE:
        try:
            all_results = []
            for f in (files or []):
                target_passwords = _resolve_passwords_for_target(
                    _file_target_keys(f.filename),
                    global_passwords,
                    per_target_passwords,
                )
                all_results.append(
                    await process_single_file(
                        f,
                        raise_on_error=raise_on_error,
                        passwords=target_passwords,
                    )
                )
            for u in url_list:
                target_passwords = _resolve_passwords_for_target(
                    _url_target_keys(u),
                    global_passwords,
                    per_target_passwords,
                )
                all_results.append(
                    await process_single_url(
                        u,
                        raise_on_error=raise_on_error,
                        passwords=target_passwords,
                    )
                )

            results = [r for r in all_results if not r["error"]]
            errors = [r for r in all_results if r["error"]]

            if not results:
                error_details = "; ".join(
                    [f"{e['filename']}: {e['error']}" for e in errors]
                )
                raise HTTPException(
                    status_code=400,
                    detail=f"No transactions could be extracted from any file. Errors: {error_details}",
                )

            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            zip_buffer = await anyio.to_thread.run_sync(
                _build_parse_zip_sync, results, errors, timestamp
            )
            del all_results, results
        finally:
            gc.collect()

    return StreamingResponse(
        zip_buffer,
        media_type="application/zip",
        headers={
            "Content-Disposition": f"attachment; filename=combined_statements_{timestamp}.zip"
        },
    )


@app.post("/parse/json")
async def parse_statement_json(
    files: Optional[List[UploadFile]] = File(None),
    links: Optional[str] = Form(None),
    password: Optional[str] = Form(None),
    passwords: Optional[str] = Form(None),
):
    """Parse one or more bank statement PDFs and return JSON response.

    Accepts either:
    - `files`: one or more PDF file uploads (multipart form)
    - `links`: JSON array of PDF URLs (form field), e.g. `["https://...","https://..."]`
    - `password` / `passwords`: optional decryption password string or JSON list/map
    """
    if not files and not links:
        raise HTTPException(
            status_code=400, detail="Provide either 'files' or 'links'."
        )

    url_list = _parse_links_field(links)
    global_passwords, per_target_passwords = _parse_passwords_field(password, passwords)
    total_count = len(files or []) + len(url_list)
    _check_file_count(total_count)
    raise_on_error = total_count == 1

    async with _HEAVY_SEMAPHORE:
        try:
            all_results = []
            for f in (files or []):
                target_passwords = _resolve_passwords_for_target(
                    _file_target_keys(f.filename),
                    global_passwords,
                    per_target_passwords,
                )
                all_results.append(
                    await process_single_file(
                        f,
                        raise_on_error=raise_on_error,
                        passwords=target_passwords,
                    )
                )
            for u in url_list:
                target_passwords = _resolve_passwords_for_target(
                    _url_target_keys(u),
                    global_passwords,
                    per_target_passwords,
                )
                all_results.append(
                    await process_single_url(
                        u,
                        raise_on_error=raise_on_error,
                        passwords=target_passwords,
                    )
                )

            response = await anyio.to_thread.run_sync(
                _build_parse_json_sync, all_results, total_count
            )
            del all_results
        finally:
            gc.collect()

    return JSONResponse(content=response)


def _build_parse_json_sync(all_results: list, total_count: int) -> dict:
    """Verify, combine, and serialize parse results. Runs in a worker thread."""
    all_dfs = []
    errors = []
    verification_results = []
    for document_index, result in enumerate(all_results):
        if result["error"]:
            errors.append({"filename": result["filename"], "error": result["error"]})
            verification_results.append({
                "filename": result["filename"],
                "error": result["error"],
            })
        else:
            corrected_df, vr = verify_and_correct(
                result["df"],
                filename=result["filename"],
                bank_name=result["bank_name"],
                bank_id=result.get("bank_id", ""),
                account_number=result.get("account_number"),
                declared_totals=result.get("declared_totals"),
                unreadable_descriptions=result.get("unreadable_descriptions", 0),
            )
            result["df"] = None
            verification_results.append(vr.to_dict())
            corrected_df["Source"] = _account_source(
                result["bank_name"], result.get("account_number")
            )
            if result.get("account_number"):
                corrected_df["_Document"] = document_index
            all_dfs.append(corrected_df)

    if not all_dfs:
        error_details = "; ".join([f"{e['filename']}: {e['error']}" for e in errors])
        raise HTTPException(
            status_code=400,
            detail=f"No transactions could be extracted from any file. Errors: {error_details}",
        )

    successful_files = len(all_dfs)
    parsed_df = pd.concat(all_dfs, ignore_index=True)
    deduplicated_df = _deduplicate_transactions(parsed_df)
    # Per-file verification runs before this point, so on its own it cannot
    # see rows removed here. Report the count: with one document, or several
    # that do not overlap, anything above zero means real transactions left
    # the response after they were verified.
    duplicates_removed = len(parsed_df) - len(deduplicated_df)
    del parsed_df
    combined_df = _standardize_dataframe(deduplicated_df)
    del all_dfs
    combined_summary = calculate_summary(combined_df)
    coverage = calculate_coverage(combined_df)
    activity = calculate_activity_volume(combined_df)
    revenue = calculate_revenue(combined_df)

    response = {
        "summary": combined_summary.to_dict(),
        "coverage": coverage.to_dict(),
        "activity_volume": activity.to_dict(),
        "revenue": revenue.to_dict(),
        "transactions": combined_df.to_dict(orient="records"),
        "verification": verification_results,
        "document_count": total_count,
        "successful_files": successful_files,
        "duplicates_removed": duplicates_removed,
    }

    # Older dashboards forward only `transactions`, dropping the top-level
    # verification. Carry a compact envelope through that existing contract.
    # One marker on every row identifies the statement; its full verification
    # is stored once, on the first row. Multi-file callers use /report's explicit
    # documents envelope instead.
    if total_count == 1 and successful_files == 1 and response["transactions"]:
        statement_id = uuid4().hex
        for row in response["transactions"]:
            row["_StatementId"] = statement_id
        response["transactions"][0]["_StatementVerification"] = {
            "transaction_count": len(response["transactions"]),
            "verification": verification_results[0],
        }

    if errors:
        response["parsing_errors"] = errors

    return _sanitize_for_json(response)


def _build_report_from_transactions(transactions: list) -> tuple:
    """Build combined DataFrame and analysis from pre-parsed transaction records."""
    combined_df = pd.DataFrame(transactions)
    combined_df = _standardize_dataframe(_deduplicate_transactions(combined_df))
    summary = calculate_summary(combined_df)
    coverage = calculate_coverage(combined_df)
    activity = calculate_activity_volume(combined_df)
    revenue = calculate_revenue(combined_df)
    return combined_df, summary, coverage, activity, revenue


def _decode_report_input(raw: str) -> list | dict:
    """Accept legacy transactions or single-file /parse/json results by document."""
    try:
        records = json.loads(raw)
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="Invalid transaction JSON.")
    if isinstance(records, list):
        if not records or not all(isinstance(row, dict) for row in records):
            raise HTTPException(status_code=400, detail="Provide a non-empty transaction array.")
        return records
    if isinstance(records, dict):
        documents = records.get("documents")
        if isinstance(documents, list) and documents:
            for document in documents:
                if not isinstance(document, dict):
                    break
                rows = document.get("transactions")
                verification = document.get("verification")
                if not (isinstance(rows, list) and rows
                        and all(isinstance(row, dict) for row in rows)
                        and isinstance(verification, list) and len(verification) == 1
                        and isinstance(verification[0], dict)
                        and not verification[0].get("error")
                        and "verified_transactions" in verification[0]):
                    break
            else:
                return records
    raise HTTPException(
        status_code=400,
        detail="Provide a transaction array or documents containing transactions and single-file verification results.",
    )


def _restore_statement_documents(records: list) -> dict | None:
    """Recover original checks when an older client forwards only transaction rows."""
    if not any("_StatementId" in row for row in records):
        return None
    documents = {}
    for row in records:
        statement_id = row.get("_StatementId")
        if not isinstance(statement_id, str) or not statement_id:
            raise HTTPException(status_code=400, detail="Incomplete statement metadata. Refresh the page and re-analyze all statements.")
        document = documents.setdefault(statement_id, {"transactions": [], "metadata": []})
        document["transactions"].append({k: v for k, v in row.items()
                                         if k not in ("_StatementId", "_StatementVerification")})
        if row.get("_StatementVerification") is not None:
            document["metadata"].append(row["_StatementVerification"])
    restored = []
    for document in documents.values():
        metadata = document["metadata"]
        if (len(metadata) != 1 or not isinstance(metadata[0], dict)
                or metadata[0].get("transaction_count") != len(document["transactions"])
                or not isinstance(metadata[0].get("verification"), dict)):
            raise HTTPException(status_code=400, detail="Incomplete statement metadata. Refresh the page and re-analyze all statements.")
        restored.append({"transactions": document["transactions"],
                         "verification": [metadata[0]["verification"]]})
    return _decode_report_input(json.dumps({"documents": restored}))


def _build_analysis_from_records(records: list | dict):
    """Standardize, verify, and analyze transaction records. Runs in a worker thread.

    Returns (combined_df, summary, coverage, activity, revenue, verification_results).
    """
    if isinstance(records, list):
        restored = _restore_statement_documents(records)
        if restored is not None:
            records = restored
    if isinstance(records, dict):
        # Verification belongs to the original statement order and opening
        # balance. Rechecking a sorted/overlapping account ledger creates false
        # failures and loses the statement's independent control-total checks.
        frames = []
        verification_results = []
        for index, document in enumerate(records["documents"]):
            vr = document["verification"][0]
            frame = pd.DataFrame(document["transactions"]).drop(
                columns=["_StatementId", "_StatementVerification"], errors="ignore"
            )
            frame["Source"] = _account_source(vr.get("bank_name", ""), vr.get("account_number"))
            frame["_Document"] = index if vr.get("account_number") else None
            frames.append(frame)
            verification_results.append(vr)
        combined_df = _standardize_dataframe(
            _deduplicate_transactions(pd.concat(frames, ignore_index=True))
        )
        return (
            combined_df, calculate_summary(combined_df), calculate_coverage(combined_df),
            calculate_activity_volume(combined_df), calculate_revenue(combined_df),
            verification_results,
        )

    combined_df, summary, coverage, activity, revenue = _build_report_from_transactions(
        records
    )
    corrected_df, verification_results = _verify_grouped_results(combined_df)
    if corrected_df is not None:
        combined_df = corrected_df
        summary = calculate_summary(combined_df)
        coverage = calculate_coverage(combined_df)
        activity = calculate_activity_volume(combined_df)
        revenue = calculate_revenue(combined_df)
    return combined_df, summary, coverage, activity, revenue, verification_results


def _build_report_zip_sync(records: list | dict, timestamp: str) -> io.BytesIO:
    """Assemble the /report ZIP (Excel + summary PDF). Runs in a worker thread."""
    from services import generate_summary_pdf  # lazy: pulls in reportlab

    combined_df, summary, coverage, activity, revenue, verification_results = (
        _build_analysis_from_records(records)
    )

    zip_buffer = io.BytesIO()
    with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zip_file:
        excel_buffer = io.BytesIO()
        combined_df.to_excel(excel_buffer, index=False, engine="xlsxwriter")
        zip_file.writestr(f"combined_parsed_{timestamp}.xlsx", excel_buffer.getvalue())
        del excel_buffer

        pdf_buffer = generate_summary_pdf(
            combined_df, summary, coverage, activity, revenue,
            verification_results=verification_results,
        )
        zip_file.writestr(f"combined_summary_{timestamp}.pdf", pdf_buffer.getvalue())
        del pdf_buffer

        zip_file.writestr(
            f"verification_{timestamp}.json",
            json.dumps(_sanitize_for_json([
                vr.to_dict() if hasattr(vr, "to_dict") else vr
                for vr in verification_results
            ]), indent=2),
        )

    zip_buffer.seek(0)
    return zip_buffer


@app.post("/report")
async def generate_report(
    transactions: Optional[str] = Form(None),
    transactions_file: Optional[UploadFile] = File(None),
):
    """Generate ZIP (Excel + summary PDF) from pre-parsed transaction JSON.

    Accepts:
    - `transactions`: JSON array of transaction records (legacy), or
      {"documents": [{"transactions": [...], "verification": [...]}]} containing
      one /parse/json result per document, preserving original verification.
    - `transactions_file`: Same data as a size-limited JSON file upload.
    At least one must be provided. File upload takes precedence.

    Single-file /parse/json transaction arrays also carry _StatementId and
    _StatementVerification metadata. Forward these fields unchanged to retain
    per-statement checks with older clients; they are excluded from exports.
    Incomplete metadata is rejected instead of reporting partial checks.
    """
    raw = None
    if transactions_file:
        raw = await _read_json_upload(transactions_file)
    elif transactions:
        raw = transactions

    if not raw:
        raise HTTPException(
            status_code=400, detail="'transactions' or 'transactions_file' must be provided."
        )

    records = _decode_report_input(raw)

    del raw
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")

    async with _HEAVY_SEMAPHORE:
        try:
            zip_buffer = await anyio.to_thread.run_sync(
                _build_report_zip_sync, records, timestamp
            )
        finally:
            gc.collect()

    return StreamingResponse(
        zip_buffer,
        media_type="application/zip",
        headers={
            "Content-Disposition": f"attachment; filename=combined_statements_{timestamp}.zip"
        },
    )


def _build_full_prevet_sync(
    form_data: dict, records: list | dict | None, parsed_results: Optional[list]
) -> io.BytesIO:
    """Build the merged PreVet + bank analysis PDF. Runs in a worker thread."""
    from services import generate_prevet_pdf, generate_summary_pdf  # lazy: reportlab

    # ── 1. Generate PreVet PDF locally ────────────────────────────────────
    prevet_buffer = generate_prevet_pdf(form_data)

    # ── 2. Generate Bank Analysis PDF ─────────────────────────────────────
    bank_pdf_buffer: Optional[io.BytesIO] = None

    if records:
        # Fast path: use pre-parsed transactions
        combined_df, summary, coverage, activity, revenue, verification_results = (
            _build_analysis_from_records(records)
        )
        bank_pdf_buffer = generate_summary_pdf(
            combined_df, summary, coverage, activity, revenue,
            verification_results=verification_results,
        )
        del combined_df

    elif parsed_results:
        results = [r for r in parsed_results if not r["error"]]
        if results:
            all_dfs = []
            verification_results = []
            for document_index, result in enumerate(results):
                corrected_df, vr = verify_and_correct(
                    result["df"],
                    filename=result["filename"],
                    bank_name=result["bank_name"],
                    bank_id=result.get("bank_id", ""),
                    account_number=result.get("account_number"),
                    declared_totals=result.get("declared_totals"),
                    unreadable_descriptions=result.get("unreadable_descriptions", 0),
                )
                result["df"] = None
                verification_results.append(vr)
                corrected_df["Source"] = _account_source(
                    result["bank_name"], result.get("account_number")
                )
                if result.get("account_number"):
                    corrected_df["_Document"] = document_index
                all_dfs.append(corrected_df)

            combined_df = _standardize_dataframe(
                _deduplicate_transactions(
                    pd.concat(all_dfs, ignore_index=True)
                )
            )
            del all_dfs
            combined_summary = calculate_summary(combined_df)
            combined_coverage = calculate_coverage(combined_df)
            combined_activity = calculate_activity_volume(combined_df)
            combined_revenue = calculate_revenue(combined_df)
            bank_pdf_buffer = generate_summary_pdf(
                combined_df,
                combined_summary,
                combined_coverage,
                combined_activity,
                combined_revenue,
                verification_results=verification_results,
            )
            del combined_df

    # ── 3. Merge PDFs ─────────────────────────────────────────────────────
    writer = PdfWriter()

    prevet_buffer.seek(0)
    prevet_reader = PdfReader(prevet_buffer)
    for page in prevet_reader.pages:
        writer.add_page(page)

    if bank_pdf_buffer is not None:
        bank_pdf_buffer.seek(0)
        bank_reader = PdfReader(bank_pdf_buffer)
        for page in bank_reader.pages:
            writer.add_page(page)

    output_buffer = io.BytesIO()
    writer.write(output_buffer)
    output_buffer.seek(0)
    return output_buffer


@app.post("/generate-full-prevet")
async def generate_full_prevet(
    prevet_data: Optional[str] = Form(None),
    prevet_data_file: Optional[UploadFile] = File(None),
    links: Optional[str] = Form(None),
    transactions: Optional[str] = Form(None),
    transactions_file: Optional[UploadFile] = File(None),
    password: Optional[str] = Form(None),
    passwords: Optional[str] = Form(None),
):
    """Generate a combined PDF with the PreVet form on top and bank analysis below.

    Accepts:
    - `prevet_data` / `prevet_data_file`: JSON string of prevet form fields
    - `links`: JSON array of bank statement PDF URLs (optional, slow – downloads & parses)
    - `transactions` / `transactions_file`: JSON transaction array or the same
      documents envelope accepted by /report (optional, fast).
    File upload variants bypass the 1 MB multipart field limit.
    If both `transactions` and `links` are provided, `transactions` takes precedence.
    """
    # Resolve prevet_data from file or form field
    raw_prevet = None
    if prevet_data_file:
        raw_prevet = await _read_json_upload(prevet_data_file)
    elif prevet_data:
        raw_prevet = prevet_data

    if not raw_prevet:
        raise HTTPException(
            status_code=400, detail="'prevet_data' or 'prevet_data_file' must be provided."
        )

    try:
        form_data = json.loads(raw_prevet)
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="'prevet_data' must be valid JSON.")

    # Resolve transactions from file or form field
    raw_transactions = None
    if transactions_file:
        raw_transactions = await _read_json_upload(transactions_file)
    elif transactions:
        raw_transactions = transactions

    records = None
    if raw_transactions:
        records = _decode_report_input(raw_transactions)
        del raw_transactions

    global_passwords, per_target_passwords = _parse_passwords_field(password, passwords)

    async with _HEAVY_SEMAPHORE:
        try:
            parsed_results = None
            if not records and links:
                # Slow path: download & parse PDFs (kept for backwards compatibility)
                url_list = _parse_links_field(links)
                _check_file_count(len(url_list))
                parsed_results = []
                for u in url_list:
                    target_passwords = _resolve_passwords_for_target(
                        _url_target_keys(u),
                        global_passwords,
                        per_target_passwords,
                    )
                    parsed_results.append(
                        await process_single_url(
                            u,
                            raise_on_error=False,
                            passwords=target_passwords,
                        )
                    )

            output_buffer = await anyio.to_thread.run_sync(
                _build_full_prevet_sync, form_data, records, parsed_results
            )
            del records, parsed_results
        finally:
            gc.collect()

    return StreamingResponse(
        output_buffer,
        media_type="application/pdf",
        headers={
            "Content-Disposition": 'attachment; filename="full-prevet.pdf"'
        },
    )
