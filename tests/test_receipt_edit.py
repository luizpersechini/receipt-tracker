"""PATCH /api/receipts/{id}: a hand-edited date must be a sane YYYY-MM-DD."""

import json
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from src.config import settings


@pytest.fixture
def client(tmp_path, monkeypatch):
    receipts = tmp_path / "receipts"
    data = tmp_path / "data"
    receipts.mkdir()
    data.mkdir()
    monkeypatch.setattr(settings, "db_path", tmp_path / "test.db")
    monkeypatch.setattr(settings, "receipts_dir", receipts)
    monkeypatch.setattr(settings, "data_dir", data)

    from src.db import database

    database.init_db()
    from src.main import app

    rid = database.save_receipt(
        "r.png", str(receipts / "r.png"), {"vendor_name": "Taxi", "date": "2016-10-26"}
    )
    return TestClient(app), database, rid


def _date(database, rid):
    row = next(r for r in database.get_all_receipts() if r["id"] == rid)
    return json.loads(row["metadata"]).get("date")


def test_valid_date_is_saved(client):
    c, database, rid = client
    assert c.patch(f"/api/receipts/{rid}", json={"date": "2026-10-16"}).status_code == 200
    assert _date(database, rid) == "2026-10-16"


@pytest.mark.parametrize(
    "bad",
    ["0026-10-26", "201620-02-06", "1999-12-31", "2026-13-01", "2026-02-30", "16/10/2026"],
)
def test_bad_date_is_rejected_and_row_untouched(client, bad):
    c, database, rid = client
    resp = c.patch(f"/api/receipts/{rid}", json={"date": bad, "vendor_name": "X"})
    assert resp.status_code == 422
    assert isinstance(resp.json()["detail"], str)
    assert _date(database, rid) == "2016-10-26"


def test_year_ceiling_is_next_year(client):
    c, database, rid = client
    nxt = datetime.now().year + 1
    assert c.patch(f"/api/receipts/{rid}", json={"date": f"{nxt}-01-05"}).status_code == 200
    assert c.patch(f"/api/receipts/{rid}", json={"date": f"{nxt + 1}-01-05"}).status_code == 422


def test_null_date_still_clears_and_other_fields_edit_without_date(client):
    c, database, rid = client
    assert c.patch(f"/api/receipts/{rid}", json={"vendor_name": "Y"}).status_code == 200
    assert _date(database, rid) == "2016-10-26"
    assert c.patch(f"/api/receipts/{rid}", json={"date": None}).status_code == 200
    assert _date(database, rid) is None
