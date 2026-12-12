"""Reparse must not wipe the user's matches by accident.

Today the endpoint saves the new rows first, then remaps matches by content.
An empty or bad parse therefore unlinks every match, completed statements
included; a failure halfway leaves matches pointing at the wrong rows; and
the receipt-request marks (keyed by row index) are never remapped.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from src.config import settings

A = {"date": "2026-08-02", "description": "PADARIA REAL", "amount": 45.0}
B = {"date": "2026-08-13", "description": "RIO DESIGN HOTEL", "amount": 1664.8}
C = {"date": "2026-08-26", "description": "CURB PHL TAXI", "amount": 223.67}


@pytest.fixture
def env(tmp_path, monkeypatch):
    statements = tmp_path / "statements"
    statements.mkdir()
    (tmp_path / "receipts").mkdir()
    monkeypatch.setattr(settings, "db_path", tmp_path / "test.db")
    monkeypatch.setattr(settings, "statements_dir", statements)
    monkeypatch.setattr(settings, "receipts_dir", tmp_path / "receipts")
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    from src.db import database

    database.init_db()
    from src.main import app

    sid = database.save_statement("aug.pdf", str(statements / "aug.pdf"), [A, B, C])
    rid = database.save_receipt(
        "hotel.png",
        "/x/hotel.png",
        {"vendor_name": "Rio Design", "total_amount": "1.664,80", "date": "2026-08-13"},
        description="Hotel",
    )
    database.save_match(rid, sid, B, 1.0, match_kind="manual", transaction_index=1)
    database.update_receipt_match_status(rid, "matched")
    return TestClient(app), database, sid, rid


def _parse_returns(monkeypatch, rows):
    from src.routers import statements as router

    monkeypatch.setattr(router, "parse_statement", lambda _path: [dict(r) for r in rows])


def _rows(db, sid):
    return [
        (t["date"], t["description"], t["amount"])
        for t in db.get_statement_by_id(sid)["transactions"]
    ]


def _match_indices(db, sid):
    return [m.get("transaction_index") for m in db.get_matches_for_statement(sid)]


ORIGINAL = [(t["date"], t["description"], t["amount"]) for t in (A, B, C)]


def test_empty_parse_keeps_rows_and_matches(env, monkeypatch):
    c, db, sid, rid = env
    _parse_returns(monkeypatch, [])  # password unset, layout regression, ...

    resp = c.post(f"/api/statements/{sid}/reparse")

    assert resp.status_code >= 400  # the user is told, nothing is saved
    assert _rows(db, sid) == ORIGINAL
    assert _match_indices(db, sid) == [1]
    assert db.get_receipt_by_id(rid)["match_status"] == "matched"


def test_completed_statement_is_not_reparsed(env, monkeypatch):
    c, db, sid, rid = env
    db.set_statement_archived(sid, True)
    _parse_returns(monkeypatch, [A, C])  # B gone: its match would be dropped

    resp = c.post(f"/api/statements/{sid}/reparse")

    assert resp.status_code == 409
    assert _rows(db, sid) == ORIGINAL
    assert _match_indices(db, sid) == [1]
    assert db.get_receipt_by_id(rid)["match_status"] == "matched"


def test_failed_remap_leaves_the_statement_as_it_was(env, monkeypatch):
    c, db, sid, rid = env
    _parse_returns(monkeypatch, [C, A, B])  # reordered: B moves 1 -> 2

    def boom(*_a, **_k):
        raise RuntimeError("disk full")

    monkeypatch.setattr(db, "remap_matches_for_statement", boom)

    resp = c.post(f"/api/statements/{sid}/reparse")

    assert resp.status_code == 500
    # Rows and matches must still agree: either both moved or neither did.
    assert _rows(db, sid) == ORIGINAL
    assert _match_indices(db, sid) == [1]


def test_receipt_request_marks_follow_their_rows(env, monkeypatch):
    c, db, sid, _ = env
    from src.services import receipt_requests

    receipt_requests.mark_requested([{"statement_id": sid, "index": 2}])  # C asked
    receipt_requests.dismiss([{"statement_id": sid, "index": 0}])  # A dismissed
    _parse_returns(monkeypatch, [C, A, B])  # C -> 0, A -> 1, B -> 2

    assert c.post(f"/api/statements/{sid}/reparse").status_code == 200

    data = receipt_requests._read()
    assert set(data["requested"][str(sid)]) == {"0"}
    assert set(data["dismissed"][str(sid)]) == {"1"}
    assert _match_indices(db, sid) == [2]  # matches already follow (guard)
