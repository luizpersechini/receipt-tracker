"""A reimbursement receipt must be claimed at most once.

Building a reimbursement report only skips receipts already `reimbursed`
(members of a *completed* report). A receipt on an issued but not yet
completed report, or a card receipt already matched to a statement line
and then switched to Reimburse, must not land on another claim.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from src.config import settings


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", tmp_path / "test.db")
    monkeypatch.setattr(settings, "receipts_dir", tmp_path / "receipts")
    monkeypatch.setattr(settings, "data_dir", tmp_path / "data")
    monkeypatch.setattr(settings, "reports_dir", tmp_path / "reports")
    (tmp_path / "receipts").mkdir()
    (tmp_path / "data").mkdir()

    from src.db import database
    from src.services import expense_report_pdf, report_history

    database.init_db()
    # Rendering is not under test: the endpoint records which receipt ids
    # the report claims, and that comes from reimbursement_receipt_ids.
    monkeypatch.setattr(expense_report_pdf, "build_reimbursement_report", lambda *a, **k: b"%PDF")
    from src.main import app

    return TestClient(app), database, report_history


def _reimb(db, vendor, date, total="70,00") -> int:
    rid = db.save_receipt(
        f"{vendor}.png",
        f"/x/{vendor}.png",
        {"vendor_name": vendor, "total_amount": total, "currency": "BRL", "date": date},
        description=vendor,
    )
    db.update_receipt_expense_type(rid, "reimbursement")
    return rid


def test_receipt_on_an_issued_report_is_not_selected_again(client):
    _, db, rh = client
    from src.services import expense_report_pdf

    jan = _reimb(db, "Padaria", "2026-01-10")
    feb = _reimb(db, "Taxi", "2026-02-10")
    rh.record(b"%PDF", kind="reimbursement", title="Jan", receipt_ids=[jan])  # not completed

    assert expense_report_pdf.reimbursement_receipt_ids() == [feb]


def test_two_reports_never_share_a_receipt(client):
    c, db, rh = client
    jan = _reimb(db, "Padaria", "2026-01-10")
    feb = _reimb(db, "Taxi", "2026-02-10")
    undated = _reimb(db, "Cafe", None)

    # A January report, then an all-dates report, both issued before either
    # is completed.
    assert (
        c.get(
            "/api/reports/reimbursement",
            params={"date_from": "2026-01-01", "date_to": "2026-01-31"},
        ).status_code
        == 200
    )
    assert c.get("/api/reports/reimbursement").status_code == 200

    second, first = rh.list_history()[:2]  # newest first
    assert jan in first["receipt_ids"]
    assert jan not in second["receipt_ids"]
    assert feb in second["receipt_ids"]
    # An undated receipt passes every date filter; it may sit on one report,
    # never on both.
    assert not (undated in first["receipt_ids"] and undated in second["receipt_ids"])
    assert not set(first["receipt_ids"]) & set(second["receipt_ids"])


def test_matched_card_receipt_switched_to_reimburse_is_not_claimed(client):
    c, db, _ = client
    from src.services import expense_report_pdf

    rid = db.save_receipt(
        "hotel.png",
        "/x/hotel.png",
        {"vendor_name": "Hotel", "total_amount": "500,00", "currency": "BRL", "date": "2026-03-02"},
        description="Hotel",
    )
    txn = {"date": "2026-03-02", "description": "HOTEL RIO", "amount": 500.0}
    sid = db.save_statement("mar.pdf", "/x/mar.pdf", [txn])
    db.save_match(rid, sid, txn, 1.0, match_kind="manual", transaction_index=0)
    db.update_receipt_match_status(rid, "matched")

    # One click on the Receipts tab toggle. The card report already carries
    # this receipt on its statement line.
    c.patch(f"/api/receipts/{rid}/expense-type", json={"expense_type": "reimbursement"})

    assert rid not in expense_report_pdf.reimbursement_receipt_ids()
