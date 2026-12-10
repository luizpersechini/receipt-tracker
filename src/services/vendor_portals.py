"""Invoices a vendor only offers on its website.

MetalpriceAPI bills a card every month and e-mails nothing: the invoice is a
PDF behind the account's billing page. When an open statement line is waiting
for one, sign in, read the invoice list and bring in the invoices dated like
those lines, through the same OCR path as a Gmail attachment.

Opt-in: nothing is requested unless both `METALPRICEAPI_EMAIL` and
`METALPRICEAPI_PASSWORD` are set, and then only while a line is open. Every
failure leaves the app as it was and comes back as `error`.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import date, datetime
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

from ..config import settings
from ..db import database as db
from . import vendor_aliases
from .json_store import locked, write_json
from .uploads import safe_name

logger = logging.getLogger(__name__)

VENDOR = "MetalpriceAPI"
BASE = "https://metalpriceapi.com"
DESCRIPTOR = "METALPRICEAPI"  # in the descriptor with spacing and symbols removed
# An invoice is dated the day the card is charged; the statement may post it
# a day or two later.
DATE_SLACK_DAYS = 3
PDF_HOSTS = ("pay.stripe.com",)
# The invoice link redirects to where Stripe keeps the file.
FILE_HOSTS = re.compile(r"^(pay|files)\.stripe\.com$|^stripe-upload-api\.s3\.[a-z0-9-]+\.amazonaws\.com$")
MAX_PDF_BYTES = 5 * 1024 * 1024
TIMEOUT = 20


class PortalError(Exception):
    """The site refused, changed, or sent something that is not an invoice."""


def is_configured() -> bool:
    return bool(settings.metalpriceapi_email and settings.metalpriceapi_password)


def _session():
    """The one seam to the network; tests replace it."""
    import requests

    s = requests.Session()
    s.headers["User-Agent"] = "Mozilla/5.0 (receipt-tracker)"
    return s


# ─── ledger: which invoice (by date) became which receipt ───────────────────


def _path() -> Path:
    return settings.data_dir / "vendor_portals.json"


def _read() -> dict:
    p = _path()
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError) as e:
        logger.warning("vendor_portals.json unreadable (%s)", e)
        return {}


@locked(_path)
def _record(invoice_date: str, receipt_ids: list[int], filename: str) -> None:
    data = _read()
    data.setdefault("metalpriceapi", {})[invoice_date] = {
        "receipt_ids": receipt_ids,
        "file": filename,
        "fetched_at": datetime.now().isoformat(timespec="seconds"),
    }
    write_json(_path(), data)


# ─── what is waiting ────────────────────────────────────────────────────────


def _is_vendor_line(txn: dict) -> bool:
    try:
        amount = float(txn.get("amount") or 0)
    except (TypeError, ValueError):
        return False
    return amount > 0 and DESCRIPTOR in vendor_aliases.key_for(txn.get("description") or "")


def open_line_dates() -> list[date]:
    """Dates of the vendor's charges that have no receipt yet."""
    out = []
    for st in db.get_all_statements():
        if st.get("archived"):
            continue
        lines = [(i, t) for i, t in enumerate(st["transactions"]) if _is_vendor_line(t)]
        if not lines:
            continue
        matched = {m.get("transaction_index") for m in db.get_matches_for_statement(st["id"])}
        for i, t in lines:
            d = _iso(t.get("date"))
            if i not in matched and d:
                out.append(d)
    return out


def _iso(value) -> Optional[date]:
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


# ─── the site ───────────────────────────────────────────────────────────────


def _on_login_page(resp) -> bool:
    return urlparse(resp.url).path.rstrip("/").endswith("/login")


def _login(session) -> None:
    from bs4 import BeautifulSoup

    page = session.get(f"{BASE}/login", timeout=TIMEOUT)
    field = BeautifulSoup(page.text, "html.parser").find("input", {"name": "authenticity_token"})
    if page.status_code != 200 or field is None or not field.get("value"):
        raise PortalError(f"{VENDOR}: the sign-in page has changed")
    resp = session.post(
        f"{BASE}/login",
        data={
            "authenticity_token": field["value"],
            "user[email]": settings.metalpriceapi_email,
            "user[password]": settings.metalpriceapi_password,
            "user[remember_me]": "0",
            "commit": "Log in",
        },
        timeout=TIMEOUT,
    )
    # A wrong password lands back on the form.
    if resp.status_code >= 400 or _on_login_page(resp):
        raise PortalError(f"{VENDOR} refused the sign-in (check the e-mail and password in .env)")


def _invoices(session) -> list[dict]:
    """[{date, status, url}] from the account's invoice table."""
    from bs4 import BeautifulSoup

    resp = session.get(f"{BASE}/dashboard/invoices", timeout=TIMEOUT)
    if resp.status_code != 200 or _on_login_page(resp):
        raise PortalError(f"{VENDOR}: could not open the invoice list")
    out = []
    for a in BeautifulSoup(resp.text, "html.parser").find_all("a", href=True):
        if not _is_pdf_url(a["href"]):
            continue
        row = a.find_parent("tr")
        cells = [c.get_text(" ", strip=True) for c in row.find_all(["th", "td"])] if row else []
        try:
            when = datetime.strptime(cells[0], "%b %d, %Y").date()
        except (IndexError, ValueError):
            continue
        out.append({"date": when, "status": cells[1] if len(cells) > 1 else "", "url": a["href"]})
    return out


def _is_pdf_url(url: str) -> bool:
    u = urlparse(url)
    return u.scheme == "https" and u.hostname in PDF_HOSTS


def _download(session, url: str) -> tuple[str, bytes]:
    """(file name, bytes) of one invoice PDF, refused unless it is a PDF of a
    sane size served by Stripe (the link itself, or its file store after
    the redirect)."""
    resp = session.get(url, timeout=TIMEOUT, stream=True)
    end = urlparse(resp.url)
    if resp.status_code != 200 or end.scheme != "https" or not FILE_HOSTS.match(end.hostname or ""):
        raise PortalError(f"{VENDOR}: an invoice link did not open")
    data = b""
    for chunk in resp.iter_content(64 * 1024):
        data += chunk
        if len(data) > MAX_PDF_BYTES:
            raise PortalError(f"{VENDOR}: an invoice is larger than expected")
    if not data.startswith(b"%PDF"):
        raise PortalError(f"{VENDOR}: an invoice link returned something that is not a PDF")
    found = re.search(r'filename="?([^";]+)', resp.headers.get("Content-Disposition") or "")
    name = safe_name(found.group(1)) if found else ""
    return (name if name.lower().endswith(".pdf") else "invoice.pdf"), data


# ─── fetch ──────────────────────────────────────────────────────────────────


def _still_there(entry: dict) -> bool:
    ids = set(entry.get("receipt_ids") or [])
    return bool(ids) and any(r["id"] in ids for r in db.get_all_receipts())


def fetch_missing() -> dict:
    """Bring in the invoices open statement lines are waiting for.

    Returns {configured, fetched: [{date, file, receipt_ids}], skipped, error}.
    `skipped` counts invoices already in the app. Never raises.
    """
    out = {
        "vendor": VENDOR,
        "configured": is_configured(),
        "fetched": [],
        "skipped": 0,
        "error": None,
    }
    if not out["configured"]:
        return out
    try:
        waiting = open_line_dates()
        if not waiting:
            return out
        from . import gmail_dedupe, gmail_search

        session = _session()
        _login(session)
        ledger = _read().get("metalpriceapi", {})
        wanted = [
            inv
            for inv in _invoices(session)
            if inv["status"].lower() == "paid"
            and any(abs((inv["date"] - d).days) <= DATE_SLACK_DAYS for d in waiting)
        ]
        settings.receipts_dir.mkdir(parents=True, exist_ok=True)
        for inv in wanted:
            day = inv["date"].isoformat()
            if day in ledger and _still_there(ledger[day]):
                out["skipped"] += 1
                continue
            name, data = _download(session, inv["url"])
            filename = f"portal_{datetime.now():%Y%m%d_%H%M%S}_{day}_{name}"
            path = settings.receipts_dir / filename
            path.write_bytes(data)
            rows, dups = gmail_search._ingest_file(
                filename,
                path,
                f"{VENDOR} invoice {day} (downloaded from the vendor's site)",
                {"portal": "metalpriceapi", "portal_invoice_date": day},
                gmail_dedupe.ReceiptIndex.load(),
                {"name": VENDOR, "name_locked": True},
            )
            if not rows:
                out["skipped"] += 1 if dups else 0
                continue
            ids = [r["receipt_id"] for r in rows]
            _record(day, ids, filename)
            out["fetched"].append({"date": day, "file": filename, "receipt_ids": ids})
    except PortalError as e:
        out["error"] = str(e)
    except Exception as e:  # noqa: BLE001 — a vendor site must never break Auto-match
        logger.exception("vendor portal fetch failed")
        out["error"] = f"{VENDOR}: {type(e).__name__}: {e}"[:200]
    return out
