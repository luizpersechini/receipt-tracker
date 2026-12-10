"""Vendor portals: invoices downloaded from a vendor's website. The network
is a fake session behind the single `_session` seam; nothing here leaves the
machine, and with no credentials the seam must never be touched."""

from __future__ import annotations

import json

import pytest

from src.config import settings
from src.db import database as db
from src.services import gmail_search
from src.services import vendor_portals as vp

LOGIN = '<form action="/login" method="post"><input type="hidden" name="authenticity_token" value="tok123"></form>'


def _invoice_page(rows):
    trs = "".join(
        f'<tr><th scope="row">{d}</th><td><span>{status}</span></td><td><a href="{url}">Download</a></td></tr>'
        for d, status, url in rows
    )
    return f"<table><tbody>{trs}</tbody></table><a href='/dashboard/billing'>Billing</a>"


class Resp:
    def __init__(self, url, text="", status=200, content=b"", headers=None):
        self.url, self.text, self.status_code = url, text, status
        self._content, self.headers = content, headers or {}

    def iter_content(self, size):
        for i in range(0, len(self._content), size):
            yield self._content[i : i + size]


class FakeSite:
    """metalpriceapi.com + the Stripe PDF host, with a call log."""

    def __init__(self, invoices, *, password="right", pdfs=None):
        self.invoices, self.password = invoices, password
        self.pdfs = pdfs or {}
        self.calls, self.posted, self.signed_in = [], None, False
        self.file_url = "https://stripe-upload-api.s3.us-west-1.amazonaws.com/file-api/prod/abc"

    def get(self, url, timeout=None, stream=False):
        self.calls.append(("GET", url))
        if url == f"{vp.BASE}/login":
            return Resp(url, LOGIN)
        if url == f"{vp.BASE}/dashboard/invoices":
            if not self.signed_in:
                return Resp(f"{vp.BASE}/login", LOGIN)
            return Resp(url, _invoice_page(self.invoices))
        if url in self.pdfs:
            name, data = self.pdfs[url]
            # as the real link does, it ends on Stripe's file store
            return Resp(self.file_url, content=data, headers={"Content-Disposition": f'attachment; filename="{name}"; filename*=UTF-8\'\'{name}'})
        return Resp(url, status=404)

    def post(self, url, data=None, timeout=None):
        self.calls.append(("POST", url))
        self.posted = data
        self.signed_in = data["user[password]"] == self.password
        return Resp(f"{vp.BASE}/dashboard" if self.signed_in else f"{vp.BASE}/login", LOGIN)


def _txn(desc, amount, date):
    return {"date": date, "description": desc, "amount": amount, "category": "other", "raw_data": {}}


PDF_NOV = "https://pay.stripe.com/invoice/acct_1/tok_nov/pdf?s=ap"
PDF_OCT = "https://pay.stripe.com/invoice/acct_1/tok_oct/pdf?s=ap"
INVOICES = [("Nov 17, 2026", "Paid", PDF_NOV), ("Oct 17, 2026", "Paid", PDF_OCT)]


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", tmp_path / "test.db")
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "receipts_dir", tmp_path / "receipts")
    monkeypatch.setattr(settings, "metalpriceapi_email", "me@example.com")
    monkeypatch.setattr(settings, "metalpriceapi_password", "right")
    db.init_db()
    # OCR stand-in: the invoice reads as the vendor's usual USD charge.
    monkeypatch.setattr(
        gmail_search,
        "_ocr",
        lambda path: [
            {
                "metadata": {"vendor_name": "Stripe", "total_amount": 11.99, "currency": "USD", "date": path.name.split("_")[3]},
                "crop": None,
            }
        ],
    )
    return tmp_path


def _site(monkeypatch, **kw):
    site = FakeSite(INVOICES, pdfs={PDF_NOV: ("Invoice-ABC-0016.pdf", b"%PDF-1.4 nov"), PDF_OCT: ("Invoice-ABC-0015.pdf", b"%PDF-1.4 oct")}, **kw)
    monkeypatch.setattr(vp, "_session", lambda: site)
    return site


def test_off_without_credentials_never_touches_the_network(env, monkeypatch):
    monkeypatch.setattr(settings, "metalpriceapi_password", None)
    monkeypatch.setattr(vp, "_session", lambda: pytest.fail("network used with no credentials"))
    db.save_statement("f.pdf", "f.pdf", [_txn("METALPRICEAPI.COM", 73.26, "2026-11-17")])
    out = vp.fetch_missing()
    assert out["configured"] is False and out["fetched"] == [] and out["error"] is None


def test_no_open_line_means_no_request(env, monkeypatch):
    monkeypatch.setattr(vp, "_session", lambda: pytest.fail("network used with nothing waiting"))
    db.save_statement("f.pdf", "f.pdf", [_txn("PADARIA REAL", 31.0, "2026-11-17")])
    assert vp.fetch_missing()["fetched"] == []


def test_downloads_only_the_invoice_an_open_line_waits_for(env, monkeypatch):
    site = _site(monkeypatch)
    # posted two days after the invoice date; October's line is absent
    db.save_statement("f.pdf", "f.pdf", [_txn("METALPRICEAPI.COM", 73.26, "2026-11-19"), _txn("UBER", 20.0, "2026-10-17")])
    out = vp.fetch_missing()
    assert out["error"] is None and [f["date"] for f in out["fetched"]] == ["2026-11-17"]
    assert site.posted["authenticity_token"] == "tok123" and site.posted["user[email]"] == "me@example.com"
    assert ("GET", PDF_OCT) not in site.calls
    (row,) = db.get_all_receipts()
    meta = row["metadata"] if isinstance(row["metadata"], dict) else json.loads(row["metadata"])
    # the vendor name is the portal's, not whatever OCR read off the PDF
    assert meta["vendor_name"] == "MetalpriceAPI" and meta["portal"] == "metalpriceapi"
    assert (env / "receipts" / out["fetched"][0]["file"]).read_bytes() == b"%PDF-1.4 nov"
    assert "Invoice-ABC-0016" in out["fetched"][0]["file"]


def test_second_run_downloads_nothing(env, monkeypatch):
    site = _site(monkeypatch)
    db.save_statement("f.pdf", "f.pdf", [_txn("METALPRICEAPI.COM", 73.26, "2026-11-17")])
    assert len(vp.fetch_missing()["fetched"]) == 1
    site.calls.clear()
    out = vp.fetch_missing()  # the line is still open (Auto-match has not run)
    assert out["fetched"] == [] and out["skipped"] == 1
    assert ("GET", PDF_NOV) not in site.calls and len(db.get_all_receipts()) == 1


def test_wrong_password_reports_and_changes_nothing(env, monkeypatch):
    _site(monkeypatch, password="other")
    db.save_statement("f.pdf", "f.pdf", [_txn("METALPRICEAPI.COM", 73.26, "2026-11-17")])
    out = vp.fetch_missing()
    assert "refused the sign-in" in out["error"] and out["fetched"] == []
    assert db.get_all_receipts() == [] and "right" not in out["error"]


def test_refuses_what_is_not_a_pdf_from_the_invoice_host(env, monkeypatch):
    site = _site(monkeypatch)
    site.pdfs[PDF_NOV] = ("Invoice.pdf", b"<html>sign in</html>")
    db.save_statement("f.pdf", "f.pdf", [_txn("METALPRICEAPI.COM", 73.26, "2026-11-17")])
    out = vp.fetch_missing()
    assert "not a PDF" in out["error"] and db.get_all_receipts() == []
    # a link that redirects away from Stripe is refused, PDF or not
    site.pdfs[PDF_NOV] = ("Invoice.pdf", b"%PDF-1.4 nov")
    site.file_url = "https://files.example.com/invoice.pdf"
    out = vp.fetch_missing()
    assert "did not open" in out["error"] and db.get_all_receipts() == []
    # a link to any other host is not an invoice link at all
    site.invoices = [("Nov 17, 2026", "Paid", "https://evil.example/invoice.pdf")]
    assert vp.fetch_missing()["fetched"] == [] and ("GET", "https://evil.example/invoice.pdf") not in site.calls


def test_site_failure_never_raises(env, monkeypatch):
    def boom():
        raise OSError("network down")

    monkeypatch.setattr(vp, "_session", boom)
    db.save_statement("f.pdf", "f.pdf", [_txn("METALPRICEAPI.COM", 73.26, "2026-11-17")])
    assert "network down" in vp.fetch_missing()["error"]


def test_auto_match_reports_the_portal_and_stays_off_by_default(env, monkeypatch):
    from fastapi.testclient import TestClient

    from src.main import app

    monkeypatch.setattr(settings, "metalpriceapi_email", None)
    monkeypatch.setattr(vp, "_session", lambda: pytest.fail("network used with no credentials"))
    db.save_statement("f.pdf", "f.pdf", [_txn("METALPRICEAPI.COM", 73.26, "2026-11-17")])
    db.save_receipt("r.png", "r.png", {"vendor_name": "Padaria", "total_amount": 5.0, "currency": "BRL", "date": "2026-11-01"})
    with TestClient(app) as client:
        res = client.post("/api/match").json()
    assert res["success"] and res["portal"] == {"vendor": "MetalpriceAPI", "configured": False, "fetched": [], "skipped": 0, "error": None}
