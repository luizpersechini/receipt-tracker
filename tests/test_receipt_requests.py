"""Receipt requests: lines whose receipt someone else holds — the rule, the
open-line count, the written request and the requested ledger. Sends nothing:
the app only builds a link the user opens."""

from __future__ import annotations

import json
from urllib.parse import parse_qs, urlparse

import pytest

from src.config import settings
from src.db import database as db
from src.services import receipt_requests as rr

RULE = {"id": "driver", "pattern": "*CLIENTES", "label": "Motorista", "to": "office@example.com", "to_name": "Ana", "signature": "Zé"}


def _txn(desc, amount, date):
    return {"date": date, "description": desc, "amount": amount, "category": "other", "raw_data": {}}


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", tmp_path / "test.db")
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    db.init_db()
    return tmp_path


def _rules(env, *rules):
    (env / "receipt_requests.json").write_text(json.dumps({"rules": list(rules)}), encoding="utf-8")


def test_no_file_means_no_requests(env):
    db.save_statement("f.pdf", "f.pdf", [_txn("EC*CLIENTES", 200.0, "2026-11-13")])
    assert rr.rules() == [] and rr.pending() == []


def test_pattern_covers_every_spelling_of_the_descriptor(env):
    for desc in ("EC*CLIENTES", "MP*CLIENTES", "MP *CLIENTES", "MERCADOLIVRE*CLIENTES", "ec*clientes 01/02"):
        assert rr._fits(RULE, desc), desc
    for desc in ("CLIENTES BAR LTDA", "PADARIA REAL", "", None):
        assert not rr._fits(RULE, desc), desc


def test_counts_open_lines_and_writes_the_request(env):
    _rules(env, RULE, {"id": "broken", "pattern": "*X"})  # no recipient: ignored
    sid = db.save_statement(
        "f.pdf",
        "f.pdf",
        [
            _txn("EC*CLIENTES", 400.0, "2026-11-19"),
            _txn("PADARIA REAL", 31.0, "2026-11-14"),
            _txn("EC*CLIENTES", 200.0, "2026-11-13"),
            _txn("MP*CLIENTES", 1200.5, "2026-11-10"),
            _txn("EC*CLIENTES", -200.0, "2026-11-20"),  # an estorno asks for nothing
        ],
    )
    rid = db.save_receipt("r.png", "r.png", {"vendor_name": "x"})
    db.save_match(rid, sid, {}, 0.9, match_kind="auto", transaction_index=3)  # already has its receipt

    (req,) = rr.pending()
    assert [(x["index"], x["date"]) for x in req["lines"]] == [(2, "2026-11-13"), (0, "2026-11-19")]
    mail = req["email"]
    assert mail["to"] == "office@example.com" and mail["subject"] == "Recibos Motorista – 13/11 e 19/11"
    assert mail["body"] == (
        "Oi Ana,\n\nFaltam os recibos de 2 pagamentos ao Motorista no cartão:\n\n"
        "- 13/11/2026 – R$ 200,00\n- 19/11/2026 – R$ 400,00\n\nConsegue me enviar?\n\nObrigado,\nZé"
    )
    assert req["reminder"] is None
    # the link opens Outlook's compose with the same message
    u = urlparse(mail["url"])
    q = parse_qs(u.query)
    assert (u.scheme, u.netloc, u.path) == ("https", "outlook.office.com", "/mail/deeplink/compose")
    assert q["to"] == ["office@example.com"] and q["subject"] == [mail["subject"]] and q["body"] == [mail["body"]]
    assert "+" not in u.query  # spaces as %20, which mail clients read literally


def test_one_line_and_thousands_and_mailto(env):
    _rules(env, {**RULE, "via": "mailto", "to_name": ""})
    db.save_statement("f.pdf", "f.pdf", [_txn("MP*CLIENTES", 1200.5, "2026-11-10")])
    mail = rr.pending()[0]["email"]
    assert mail["subject"] == "Recibos Motorista – 10/11"
    assert "Olá,\n\nFalta o recibo de 1 pagamento ao Motorista no cartão:\n\n- 10/11/2026 – R$ 1.200,50" in mail["body"]
    assert mail["url"].startswith("mailto:office%40example.com?subject=Recibos%20Motorista")


def test_requested_lines_are_asked_once_then_only_reminded(env):
    _rules(env, RULE)
    sid = db.save_statement("f.pdf", "f.pdf", [_txn("EC*CLIENTES", 200.0, "2026-11-13"), _txn("EC*CLIENTES", 400.0, "2026-11-19")])
    assert rr.mark_requested([{"statement_id": sid, "index": 0}], when="2026-12-08") == 1
    (req,) = rr.pending()
    assert [x["requested_on"] for x in req["lines"]] == ["2026-12-08", None]
    assert req["email"]["subject"] == "Recibos Motorista – 19/11"  # only the new one
    assert req["reminder"]["subject"] == "Recibos Motorista – 13/11 e 19/11"
    rr.mark_requested([{"statement_id": sid, "index": 1}], when="2026-12-09")
    (req,) = rr.pending()
    assert req["email"] is None and req["reminder"] is not None
    # the rules survive the ledger write
    assert rr.rules() == [RULE]
    # a matched line drops out; an archived statement asks for nothing
    rid = db.save_receipt("r.png", "r.png", {"vendor_name": "x"})
    db.save_match(rid, sid, {}, 0.9, match_kind="manual", transaction_index=0)
    assert [x["index"] for x in rr.pending()[0]["lines"]] == [1]
    assert rr.pending(statement_id=sid + 1) == []


def test_dismissed_reminder_stays_hidden_until_a_new_line(env):
    _rules(env, RULE)
    sid = db.save_statement("f.pdf", "f.pdf", [_txn("EC*CLIENTES", 200.0, "2026-11-13"), _txn("EC*CLIENTES", 400.0, "2026-11-19")])
    both = [{"statement_id": sid, "index": 0}, {"statement_id": sid, "index": 1}]
    rr.mark_requested(both, when="2026-12-08")
    assert rr.pending()[0]["dismissed"] is False
    assert rr.dismiss(both, when="2026-12-09") == 2
    (req,) = rr.pending()
    assert req["dismissed"] is True and len(req["lines"]) == 2  # still open, only quiet
    assert rr.rules() == [RULE] and "requested" in json.loads((env / "receipt_requests.json").read_text())
    # next month's bill brings a new payment: the rule is back, the new line first to ask
    sid2 = db.save_statement("g.pdf", "g.pdf", [_txn("MP *CLIENTES", 200.0, "2026-12-05")])
    (req,) = rr.pending()
    assert req["dismissed"] is False and req["email"]["subject"] == "Recibos Motorista – 05/12"
    assert [x["dismissed"] for x in req["lines"]] == [True, True, False]
    assert rr.pending(statement_id=sid2)[0]["dismissed"] is False


def test_endpoints(env):
    from fastapi.testclient import TestClient

    from src.main import app

    _rules(env, RULE)
    sid = db.save_statement("f.pdf", "f.pdf", [_txn("EC*CLIENTES", 200.0, "2026-11-13")])
    with TestClient(app) as client:
        got = client.get("/api/receipt-requests").json()["requests"]
        assert got[0]["label"] == "Motorista" and len(got[0]["lines"]) == 1
        assert client.post("/api/receipt-requests/sent", json={"lines": []}).status_code == 422
        assert client.post("/api/receipt-requests/sent", json={"lines": [{"index": 0}]}).status_code == 422
        ok = client.post("/api/receipt-requests/sent", json={"lines": [{"statement_id": sid, "index": 0}]})
        assert ok.json() == {"success": True, "marked": 1}
        assert client.get(f"/api/receipt-requests?statement_id={sid}").json()["requests"][0]["email"] is None
        assert client.post("/api/receipt-requests/dismiss", json={"lines": "x"}).status_code == 422
        gone = client.post("/api/receipt-requests/dismiss", json={"lines": [{"statement_id": sid, "index": 0}]})
        assert gone.json() == {"success": True, "dismissed": 1}
        assert client.get("/api/receipt-requests").json()["requests"][0]["dismissed"] is True
