"""Saved Gmail vendors: local store, learned on import, used by the sweep.
The Gmail client is the fake from test_gmail_search — no network."""

import json

import pytest

from src.config import settings
from src.services import gmail_search as gs
from src.services import gmail_vendors as gv
from tests.test_gmail_search import FakeGmail, _msg

ANTHROPIC = '"Anthropic, PBC" <invoice+statements@stripe.com>'


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", tmp_path / "t.db")
    monkeypatch.setattr(settings, "receipts_dir", tmp_path / "receipts")
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    from src.db import database

    database.init_db()
    return database


def test_parse_sender_and_query():
    assert gv.parse_sender(ANTHROPIC) == ("Anthropic, PBC", "invoice+statements@stripe.com")
    assert gv.parse_sender("billing@x.com") == ("", "billing@x.com")
    assert gv.parse_sender('"service@paypal.com" <service@paypal.com>') == ("", "service@paypal.com")
    assert gv.query_for_sender("a@b.com", "Anthropic, PBC") == 'from:a@b.com from:"Anthropic, PBC"'
    assert gv.query_for_sender("a@b.com") == "from:a@b.com"


def test_record_import_creates_once_then_counts():
    v = gv.record_import(ANTHROPIC, "ocr name")
    assert v["name"] == "Anthropic, PBC" and v["imports"] == 1 and v["name_locked"] is False
    assert v["query"] == 'from:invoice+statements@stripe.com from:"Anthropic, PBC"'
    gv.record_import(ANTHROPIC)
    # same address, other merchant on the same billing platform → its own entry
    gv.record_import('"Ollama" <invoice+statements@stripe.com>')
    names = {x["name"]: x["imports"] for x in gv.list_vendors()}
    assert names == {"Anthropic, PBC": 2, "Ollama": 1}
    # nameless sender falls back to the OCR vendor, then the domain
    assert gv.record_import("billing@x.com", "X Corp")["name"] == "X Corp"
    assert gv.record_import("pay@y.io")["name"] == "y.io"
    assert gv.record_import("") is None


def test_add_update_delete_and_validation():
    v = gv.add("Hotel", "from:reservas@hotel.com fatura")
    assert v["name_locked"] is True and gv.match_sender("reservas@hotel.com") is None  # query-only entry
    assert gv.update(v["id"], name="Hotel BH")["name"] == "Hotel BH"
    assert gv.update(v["id"], query="from:x")["query"] == "from:x"
    assert gv.update(999, name="x") is None
    with pytest.raises(ValueError):
        gv.add("", "q")
    with pytest.raises(ValueError):
        gv.update(v["id"], name="  ")
    assert gv.delete(v["id"]) is True and gv.delete(v["id"]) is False and gv.list_vendors() == []


def test_corrupt_store_starts_empty():
    (settings.data_dir / "gmail_vendors.json").write_text("{not json")
    assert gv.list_vendors() == []
    assert gv.record_import(ANTHROPIC)["id"] == 1


def test_import_learns_vendor_and_applies_name_only_when_locked_or_blank(env, monkeypatch):
    svc = FakeGmail(
        [
            _msg("m1", sender=ANTHROPIC, atts=[("Receipt-1111-1111-1111.pdf", "application/pdf")]),
            _msg("m2", sender=ANTHROPIC, atts=[("Receipt-2222-2222-2222.pdf", "application/pdf")]),
            _msg("m3", sender=ANTHROPIC, atts=[("Receipt-3333-3333-3333.pdf", "application/pdf")]),
        ],
        attachments={("m1", "att0"): b"1", ("m2", "att0"): b"2", ("m3", "att0"): b"3"},
    )
    ocr = {"vendor_name": "Anthropic Ireland", "total_amount": 1.0, "date": "2026-09-01"}
    monkeypatch.setattr(gs, "_ocr", lambda p: [{"metadata": dict(ocr), "crop": None}])
    out = gs.import_message("m1", service=svc)
    assert out["receipts"][0]["metadata"]["vendor_name"] == "Anthropic Ireland"  # OCR name kept
    (v,) = gv.list_vendors()
    assert v["name"] == "Anthropic, PBC" and v["imports"] == 1

    # OCR found no vendor → the saved name fills the gap
    ocr.update(vendor_name="Unknown", total_amount=2.0)
    assert gs.import_message("m2", service=svc)["receipts"][0]["metadata"]["vendor_name"] == "Anthropic, PBC"

    # once the user renames it, the saved name wins
    gv.update(v["id"], name="Anthropic")
    ocr.update(vendor_name="Anthropic Ireland", total_amount=3.0)
    assert gs.import_message("m3", service=svc)["receipts"][0]["metadata"]["vendor_name"] == "Anthropic"
    assert gv.list_vendors()[0]["imports"] == 3


def test_failed_ocr_does_not_learn_a_vendor(env, monkeypatch):
    svc = FakeGmail([_msg("m1", sender=ANTHROPIC, atts=[("Receipt-1.pdf", "application/pdf")])], attachments={("m1", "att0"): b"1"})
    monkeypatch.setattr(gs, "_ocr", lambda p: [{"metadata": {"vendor_name": "Unknown", "error": "boom"}, "crop": None}])
    gs.import_message("m1", service=svc)
    assert gv.list_vendors() == []


def test_check_vendors_runs_each_query_dedupes_and_tags(env):
    gv.add("Anthropic", 'from:"Anthropic, PBC"')
    gv.add("Google", "from:payments-noreply@google.com")
    svc = FakeGmail(
        [
            _msg("a", subject="Your receipt #1111-2222-3333", atts=[("Receipt-1111-2222-3333.pdf", "application/pdf")]),
            _msg("n", subject="Product news", html="<p>hi</p>"),
        ]
    )
    out = gs.check_vendors(days=30, service=svc)
    # per vendor: the search itself, then a count of what is already imported
    searches = [q for q in svc.queries if "-label:" in q]
    assert out["vendors"] == 2 and len(searches) == 2 and len(svc.queries) == 4
    assert all("newer_than:30d" in q for q in svc.queries)
    assert 'from:"Anthropic, PBC"' in searches[0]
    # the fake returns every message for every query: each appears once,
    # tagged with the first vendor that found it; the newsletter is hidden
    assert [(m["id"], m["vendor"]) for m in out["messages"]] == [("a", "Anthropic")]
    assert out["hidden"] == {"in_app": 0, "not_receipt": 1} and out["errors"] == []


def test_learn_from_mailbox_seeds_without_counting(env):
    svc = FakeGmail(
        [
            _msg("a", sender=ANTHROPIC, labels=["L1"]),
            _msg("b", sender=ANTHROPIC, labels=["L1"]),
            _msg("c", sender="Mercado Livre <info@mercadolivre.com>", labels=["L1"]),
            _msg("d", sender="Never Imported <x@y.com>"),  # no label → not learned
        ],
        labels=[{"id": "L1", "name": settings.gmail_processed_label}],
    )
    out = gs.learn_vendors_from_mailbox(service=svc)
    assert out["scanned"] == 3
    assert f"label:{settings.gmail_processed_label} -from:uber.com" in svc.queries[0]
    assert {v["name"]: v["imports"] for v in out["vendors"]} == {"Anthropic, PBC": 0, "Mercado Livre": 0}


def test_vendor_endpoints(env, monkeypatch):
    from fastapi.testclient import TestClient

    from src.main import app
    from src.services import gmail_ingest

    c = TestClient(app)
    r = c.post("/api/gmail/vendors", json={"name": "Hotel", "query": "from:hotel.com"})
    assert r.status_code == 200
    vid = r.json()["id"]
    assert [v["name"] for v in c.get("/api/gmail/vendors").json()["vendors"]] == ["Hotel"]
    assert c.put(f"/api/gmail/vendors/{vid}", json={"name": "Hotel BH"}).json()["name"] == "Hotel BH"
    assert c.put("/api/gmail/vendors/999", json={"name": "x"}).status_code == 404
    assert c.post("/api/gmail/vendors", json={"name": "", "query": "q"}).status_code == 422

    monkeypatch.setattr(gmail_ingest, "is_configured", lambda: False)
    assert c.get("/api/gmail/vendors/check").status_code == 400
    monkeypatch.setattr(gmail_ingest, "is_configured", lambda: True)
    monkeypatch.setattr(
        gs, "check_vendors",
        lambda days=None, include_imported=False, show_all=False: {"days": days, "inc": include_imported, "all": show_all},
    )
    assert c.get("/api/gmail/vendors/check", params={"days": 0, "show_all": "true"}).json() == {"days": None, "inc": False, "all": True}
    assert c.delete(f"/api/gmail/vendors/{vid}").status_code == 200
    assert c.delete(f"/api/gmail/vendors/{vid}").status_code == 404
    assert json.loads((settings.data_dir / "gmail_vendors.json").read_text()) == []


def test_check_vendors_counts_imported_once_across_vendors(env):
    gv.add("Anthropic", 'from:"Anthropic, PBC"')
    gv.add("Anthropic again", "from:invoice+statements@mail.anthropic.com")
    lbl = {"id": "L1", "name": settings.gmail_processed_label}
    svc = FakeGmail(
        [
            _msg("i1", subject="Your receipt #1", atts=[("Receipt-1.pdf", "application/pdf")], labels=["L1"]),
            _msg("i2", subject="Your receipt #2", atts=[("Receipt-2.pdf", "application/pdf")], labels=["L1"]),
        ],
        labels=[lbl],
    )
    out = gs.check_vendors(service=svc)
    # both saved queries match the same two imported e-mails: counted once each
    assert out["messages"] == [] and out["hidden"] == {"in_app": 2, "not_receipt": 0}
