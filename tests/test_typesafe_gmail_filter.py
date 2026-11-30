"""Jev as the "is this e-mail a receipt?" judge. The single HTTP seam
(`typesafe_categorizer._post`) is stubbed — nothing here calls the API — and
the default backend is asserted never to call out."""

import pytest

from src.config import settings
from src.services import gmail_search as gs
from src.services import typesafe_categorizer as tc
from src.services import typesafe_gmail_filter as tsf
from tests.test_gmail_search import FakeGmail, _msg


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", tmp_path / "t.db")
    monkeypatch.setattr(settings, "receipts_dir", tmp_path / "receipts")
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "typesafe_min_confidence", 0.7)
    from src.db import database

    database.init_db()


def _answers(*pairs):
    return {"answers": {f"q{i}": {"choice": c, "confidence": conf} for i, (c, conf) in enumerate(pairs)}}


MAILS = [
    # local rule says receipt (word + amount); Jev says it's a monthly summary
    _msg("summary", subject="Payment summary for September", html="<p>Total R$ 550,00</p>"),
    # local rule says not a receipt (no receipt word); Jev says it is one
    _msg("odd", subject="Obrigado pela preferência", html="<p>Você pagou R$ 60,00</p>"),
    # Jev unsure → local verdict (receipt) stands
    _msg("unsure", subject="Your receipt", atts=[("Receipt-1.pdf", "application/pdf")]),
]


def test_payload_sends_only_headers_snippet_and_attachment_names(monkeypatch):
    monkeypatch.setattr(settings, "typesafe_model", "jev-test")
    s = {"from": "a@b.com", "subject": "S", "snippet": "x" * 500, "attachments": [{"filename": "Receipt.pdf", "id": "secret"}], "id": "m1"}
    p = tsf.build_payload([s])
    assert p["model"] == "jev-test"
    assert p["state"]["emails"] == [{"from": "a@b.com", "subject": "S", "snippet": "x" * 200, "attachments": ["Receipt.pdf"]}]
    q = p["questions"]["q0"]
    assert q["type"] == "choice" and set(q["criteria"]) == {"receipt", "payment_notice", "not_receipt"}
    assert "emails[0]" in q["instructions"]


def test_judge_parses_answers_and_distrusts_unknown_choices(monkeypatch):
    monkeypatch.setattr(tc, "_post", lambda payload: _answers(("receipt", 0.9), ("banana", 0.99)))
    res = tsf.judge([{"subject": "a"}, {"subject": "b"}])["results"]
    assert res[0] == {"verdict": "receipt", "is_receipt": True, "confidence": 0.9, "probabilities": {}}
    assert res[1]["verdict"] == "not_receipt" and res[1]["confidence"] == 0.0
    assert tsf.judge([])["results"] == []
    with pytest.raises(ValueError):
        tsf.judge([{}] * (tsf.MAX_MESSAGES + 1))


def test_default_backend_never_calls_out(monkeypatch):
    assert settings.gmail_filter_backend == "local" and not tsf.is_enabled()
    monkeypatch.setattr(tc, "_post", lambda payload: pytest.fail("local backend must not call TypeSafe"))
    out = gs.search("x", 10, service=FakeGmail(MAILS))
    assert [m["id"] for m in out["messages"]] == ["summary", "unsure"]


def test_typesafe_overrules_local_rule_only_above_the_floor(monkeypatch):
    monkeypatch.setattr(settings, "gmail_filter_backend", "typesafe")
    seen = {}

    def fake_post(payload):
        seen["n"] = len(payload["questions"])
        return _answers(("payment_notice", 0.92), ("receipt", 0.88), ("not_receipt", 0.4))

    monkeypatch.setattr(tc, "_post", fake_post)
    out = gs.search("x", 10, show_all=True, service=FakeGmail(MAILS))
    by = {m["id"]: m for m in out["messages"]}
    assert seen["n"] == 3  # one request for the whole search
    assert by["summary"]["receipt_like"] is False and by["summary"]["receipt_reason"].startswith("Jev: payment_notice")
    assert by["odd"]["receipt_like"] is True
    assert by["unsure"]["receipt_like"] is True and not by["unsure"]["receipt_reason"].startswith("Jev")

    out = gs.search("x", 10, service=FakeGmail(MAILS))
    assert [m["id"] for m in out["messages"]] == ["odd", "unsure"] and out["hidden"]["not_receipt"] == 1


def test_typesafe_failure_keeps_local_verdicts(monkeypatch):
    monkeypatch.setattr(settings, "gmail_filter_backend", "typesafe")

    def boom(payload):
        raise tc.TypeSafeError("HTTP 529")

    monkeypatch.setattr(tc, "_post", boom)
    out = gs.search("x", 10, service=FakeGmail(MAILS))
    assert [m["id"] for m in out["messages"]] == ["summary", "unsure"]


def test_emails_already_in_app_are_not_sent_to_typesafe(monkeypatch):
    from src.db import database

    database.save_receipt("receipt_20260101_000000_Receipt-1111-2222-3333.pdf", "/x", {})
    monkeypatch.setattr(settings, "gmail_filter_backend", "typesafe")
    sent = {}

    def fake_post(payload):
        sent["subjects"] = [e["subject"] for e in payload["state"]["emails"]]
        return _answers(("receipt", 0.9))

    monkeypatch.setattr(tc, "_post", fake_post)
    mails = [
        _msg("dup", subject="Receipt A", atts=[("Receipt-1111-2222-3333.pdf", "application/pdf")]),
        _msg("new", subject="Receipt B", atts=[("Receipt-9.pdf", "application/pdf")]),
    ]
    gs.search("x", 10, service=FakeGmail(mails))
    assert sent["subjects"] == ["Receipt B"]
