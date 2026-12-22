"""Ad-hoc Gmail search/import. The Gmail client is a fake — nothing here
touches the network, and the default Uber sync is untouched."""

import base64
import json
import re

import pytest
from PIL import Image

from src.config import settings
from src.services import gmail_search as gs


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode()


def _msg(mid, *, subject="Your receipt", atts=(), html=None, labels=(), sender="invoice@x.com", snippet="snip", internal_date="1788831858000"):
    parts = []
    for i, (fname, mime) in enumerate(atts):
        parts.append({"mimeType": mime, "filename": fname, "body": {"attachmentId": f"att{i}", "size": 123}})
    if html:
        parts.append({"mimeType": "text/html", "body": {"data": _b64(html.encode())}})
    return {
        "id": mid,
        "threadId": f"t{mid}",
        "internalDate": internal_date,  # default 2026-09-08T01:44 UTC
        "snippet": snippet,
        "labelIds": list(labels),
        "payload": {
            "mimeType": "multipart/mixed",
            "headers": [{"name": "From", "value": sender}, {"name": "Subject", "value": subject}],
            "parts": parts,
        },
    }


class FakeGmail:
    """Just enough of googleapiclient's chained API."""

    def __init__(self, messages, labels=None, attachments=None):
        self.msgs = {m["id"]: m for m in messages}
        self.labels_ = labels or []
        self.atts = attachments or {}
        self.queries = []
        self.modified = []

    def users(self):
        return self

    # labels
    def labels(self):
        return self

    def list(self, userId=None, q=None, maxResults=None, pageToken=None):
        if q is None:
            return _Exec({"labels": self.labels_})
        self.queries.append(q)
        # Honour `label:NAME` / `-label:NAME` like Gmail does; every other
        # part of the query is ignored (all messages match).
        ids = list(self.msgs)
        for neg, name in re.findall(r"(-?)label:(\S+)", q):
            lid = next((x["id"] for x in self.labels_ if x["name"] == name), None)
            has = lambda i: lid is not None and lid in (self.msgs[i].get("labelIds") or [])  # noqa: E731
            ids = [i for i in ids if has(i) != bool(neg)]
        return _Exec({"messages": [{"id": i} for i in ids][:maxResults]})

    def create(self, userId=None, body=None):
        lbl = {"id": "Label_new", "name": body["name"]}
        self.labels_.append(lbl)
        return _Exec(lbl)

    # messages
    def messages(self):
        return self

    def get(self, userId=None, id=None, format=None, messageId=None):
        if messageId is not None:  # attachments().get
            return _Exec({"data": _b64(self.atts[(messageId, id)])})
        return _Exec(self.msgs[id])

    def attachments(self):
        return self

    def modify(self, userId=None, id=None, body=None):
        self.modified.append((id, body))
        return _Exec({})


class _Exec:
    def __init__(self, v):
        self.v = v

    def execute(self):
        return self.v


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", tmp_path / "t.db")
    monkeypatch.setattr(settings, "receipts_dir", tmp_path / "receipts")
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    from src.db import database

    database.init_db()
    return database


def test_build_query_excludes_categories_and_imported():
    q = gs.build_query("anthropic receipt")
    assert q.startswith("anthropic receipt")
    assert "-category:promotions" in q and "-category:social" in q
    assert f"-label:{settings.gmail_processed_label}" in q
    assert "-label:" not in gs.build_query("x", include_imported=True)


def test_query_for_charge_words_and_window():
    # noise ("SUB") is dropped; the window is 4 days before to 10 after, and
    # `before:` is exclusive so it sits one day past the last day wanted
    q = gs.query_for_charge("ANTHROPIC* CLAUDE SUB", "2026-09-08")
    assert q == "(ANTHROPIC OR CLAUDE) after:2026/09/04 before:2026/09/19"
    assert gs.query_for_charge("OLLAMA", "2026-09-06") == "OLLAMA after:2026/09/02 before:2026/09/17"
    assert gs.query_for_charge("OLLAMA", "not a date") == "OLLAMA"


def test_query_for_charge_handles_squashed_and_noisy_descriptors():
    # a run-together word is also searched by its leading parts: Gmail only
    # matches whole words, and no email says "LOCALIZAFAST"
    q = gs.query_for_charge("LOCALIZAFAST3DS 01/03", None)
    assert q == "(LOCALIZAFAST OR LOCALIZAFAS OR LOCALIZAFA OR LOCALIZAF OR LOCALIZA OR LOCALIZ OR LOCALI)"
    # "COM" matched every .com sender
    assert " COM" not in gs.query_for_charge("METALPRICEAPI.COM", None) and "OR COM" not in gs.query_for_charge("X.COM STORE", None)
    assert gs.query_for_charge("MERCADOLIVRE*RCHSP01/03", None).startswith("(MERCADOLIVRE OR RCHSP OR MERCADOLIVR")
    assert gs.query_for_charge("DL*UberRides", None) == "(Uber OR Rides)"
    assert gs.query_for_charge("IFD*iFood", None) == "iFood"
    # the cut mark is not a word; a saved alias leads
    assert gs.query_for_charge("FELEMPREEND-CTTOSC", None, "FEL Empreendimentos").startswith("(FEL OR Empreendimentos OR FELEMPREEND OR TOSC")
    assert "CT" not in gs.charge_words("HILTON GARDE-CT N REBO")
    # nothing names a merchant: no word search at all
    assert gs.query_for_charge("EC*CLIENTES", "2026-09-08") is None
    assert gs.query_for_charge("", None) is None


def test_amount_query_spellings_native_amount_and_parcela_total():
    q = gs.amount_query_for_charge(_txn("LOCALIZAFAST3DS 01/03", 493.83, "2026-11-06"))
    assert q == '("493,83" OR "493.83" OR "1481,49" OR "1481.49" OR "1.481,49" OR "1,481.49") after:2026/11/02 before:2026/11/17'
    q = gs.amount_query_for_charge(_txn("METALPRICEAPI.COM", 73.26, None, original_amount=11.99))
    assert q == '("73,26" OR "73.26" OR "11,99" OR "11.99")'
    assert gs.amount_query_for_charge(_txn("X", 0)) is None and gs.amount_query_for_charge(_txn("X", None)) is None


def test_search_lists_attachments_and_imported_flag(env, monkeypatch):
    svc = FakeGmail(
        [
            _msg("a", atts=[("Receipt.pdf", "application/pdf"), ("logo.gif", "image/gif")], labels=["L1"]),
            _msg("b", html="<p>hi</p>"),
        ],
        labels=[{"id": "L1", "name": settings.gmail_processed_label}],
    )
    out = gs.search("receipt", 10, show_all=True, include_imported=True, service=svc)
    assert "-category:promotions" in svc.queries[0]
    assert "newer_than:60d" in svc.queries[0]
    a, b = out["messages"]
    assert a["imported"] is True and b["imported"] is False
    assert [x["filename"] for x in a["attachments"]] == ["Receipt.pdf"]  # gif dropped
    assert a["date"] == "2026-09-08" and a["from"] == "invoice@x.com"
    assert b["attachments"] == [] and b["has_html"] is True


def test_search_requires_connection(monkeypatch):
    monkeypatch.setattr(gs.gmail_ingest, "get_service", lambda: None)
    with pytest.raises(RuntimeError):
        gs.search("x")


def test_preferred_attachment_one_receipt_per_email():
    atts = [{"id": "1", "filename": "Invoice-NNU4NMUN-0020.pdf"}, {"id": "2", "filename": "Receipt-2105-7013-0745.pdf"}]
    assert gs.preferred_attachment(atts)["id"] == "2"
    assert gs.preferred_attachment([atts[0], {"id": "3", "filename": "logo.png"}])["id"] == "1"
    assert gs.preferred_attachment([{"id": "9", "filename": "scan.jpg"}])["id"] == "9"
    assert gs.preferred_attachment([]) is None


def test_import_default_takes_only_the_preferred_attachment(env, monkeypatch):
    svc = FakeGmail(
        [_msg("m7", atts=[("Invoice-1.pdf", "application/pdf"), ("Receipt-1.pdf", "application/pdf")])],
        attachments={("m7", "att0"): b"I", ("m7", "att1"): b"R"},
    )
    monkeypatch.setattr(gs, "_ocr", lambda p: [{"metadata": {"vendor_name": "A"}, "crop": None}])
    out = gs.import_message("m7", service=svc)
    assert len(out["files"]) == 1 and out["files"][0].endswith("_Receipt-1.pdf")
    # the same e-mail again is a duplicate, not a second set of rows…
    again = gs.import_message("m7", ["att0", "att1"], service=svc)
    assert again["files"] == [] and again["duplicate_of"]["reason"] == "same e-mail"
    # …unless forced; explicit ids then import both files
    out2 = gs.import_message("m7", ["att0", "att1"], service=svc, force=True)
    assert len(out2["files"]) == 2


def test_import_attachment_runs_ocr_and_labels(env, monkeypatch):
    db = env
    pdf = b"%PDF-1.4 fake"
    svc = FakeGmail([_msg("m1", subject="Anthropic receipt", atts=[("Receipt-1.pdf", "application/pdf")])], attachments={("m1", "att0"): pdf})
    seen = {}

    def fake_ocr(path):
        seen["path"] = path
        return [{"metadata": {"vendor_name": "Anthropic", "total_amount": 550.0}, "crop": None}]

    monkeypatch.setattr(gs, "_ocr", fake_ocr)
    out = gs.import_message("m1", service=svc)
    assert out["files"] and out["files"][0].endswith("_Receipt-1.pdf")
    assert seen["path"].read_bytes() == pdf
    row = db.get_receipt_by_id(out["receipts"][0]["receipt_id"])
    assert json.loads(row["metadata"])["vendor_name"] == "Anthropic"
    assert row["description"] == "Gmail: Anthropic receipt"
    assert svc.modified == [("m1", {"addLabelIds": ["Label_new"]})]


def test_import_selected_attachments_only_and_crops(env, monkeypatch):
    svc = FakeGmail(
        [_msg("m2", atts=[("a.png", "image/png"), ("b.png", "image/png")])],
        attachments={("m2", "att0"): b"A", ("m2", "att1"): b"B"},
    )
    crop = Image.new("RGB", (4, 4), "white")
    monkeypatch.setattr(gs, "_ocr", lambda p: [{"metadata": {"vendor_name": "1"}, "crop": crop}, {"metadata": {"vendor_name": "2"}, "crop": crop}])
    out = gs.import_message("m2", ["att1"], service=svc)
    assert len(out["files"]) == 1 and out["files"][0].endswith("_b.png")
    assert [r["filename"] for r in out["receipts"]] == [out["files"][0][:-4] + "_seg1.png", out["files"][0][:-4] + "_seg2.png"]
    assert all((settings.receipts_dir / r["filename"]).exists() for r in out["receipts"])


def test_import_body_only_renders_pdf(env, monkeypatch):
    svc = FakeGmail([_msg("m3", subject="Payment received", html="<b>R$13,67</b>")])
    from src.services import receipt_pdf

    monkeypatch.setattr(receipt_pdf, "is_available", lambda: True)
    monkeypatch.setattr(receipt_pdf, "render_html_to_pdf", lambda html, **k: b"%PDF rendered " + html.encode())
    monkeypatch.setattr(gs, "_ocr", lambda p: [{"metadata": {"vendor_name": "Google"}, "crop": None}])
    out = gs.import_message("m3", service=svc)
    assert out["files"][0].endswith(".pdf")
    assert (settings.receipts_dir / out["files"][0]).read_bytes().startswith(b"%PDF rendered")


def test_import_body_only_without_html_fails(env):
    svc = FakeGmail([_msg("m4")])
    with pytest.raises(ValueError):
        gs.import_message("m4", service=svc)
    assert svc.modified == []


def test_import_empty_attachment_list_falls_back_to_body(env, monkeypatch):
    svc = FakeGmail([_msg("m5", atts=[("x.pdf", "application/pdf")], html="<p>x</p>")])
    from src.services import receipt_pdf

    monkeypatch.setattr(receipt_pdf, "is_available", lambda: True)
    monkeypatch.setattr(receipt_pdf, "render_html_to_pdf", lambda html, **k: b"%PDF")
    monkeypatch.setattr(gs, "_ocr", lambda p: [])
    out = gs.import_message("m5", [], service=svc)
    assert out["files"][0].endswith(".pdf") and out["receipts"][0]["metadata"]["error"] == "no receipt"


# ─── router ──────────────────────────────────────────────────────────────────


def test_router_search_and_import(env, monkeypatch):
    from fastapi.testclient import TestClient

    from src.main import app
    from src.services import gmail_ingest

    c = TestClient(app)
    monkeypatch.setattr(gmail_ingest, "is_configured", lambda: False)
    assert c.get("/api/gmail/search", params={"q": "abc"}).status_code == 400

    monkeypatch.setattr(gmail_ingest, "is_configured", lambda: True)
    monkeypatch.setattr(
        gs,
        "search",
        lambda q, n, include_imported=False, days=None, show_all=False: {
            "query": q, "messages": [], "n": n, "inc": include_imported, "days": days, "all": show_all,
        },
    )
    r = c.get("/api/gmail/search", params={"q": "ollama", "max_results": 5, "include_imported": "true"})
    assert r.status_code == 200
    assert r.json() == {"query": "ollama", "messages": [], "n": 5, "inc": True, "days": 60, "all": False}
    # days=0 means "no limit"; show_all travels
    r = c.get("/api/gmail/search", params={"q": "ollama", "days": 0, "show_all": "true"})
    assert r.json()["days"] is None and r.json()["all"] is True

    monkeypatch.setattr(
        gs,
        "import_message",
        lambda mid, ids, force=False: {"message_id": mid, "files": [], "receipts": [], "ids": ids, "force": force},
    )
    r = c.post("/api/gmail/import", json={"message_id": "m1", "attachment_ids": ["a"]})
    assert r.status_code == 200 and r.json()["ids"] == ["a"] and r.json()["force"] is False
    r = c.post("/api/gmail/import", json={"message_id": "m1", "force": True})
    assert r.json()["force"] is True
    assert c.post("/api/gmail/import", json={}).status_code == 422


# ─── per-transaction finder ──────────────────────────────────────────────────


def _txn(desc, amount, date="2026-09-08", **raw):
    return {"date": date, "description": desc, "amount": amount, "raw_data": raw}


def test_score_exact_amount_date_vendor_attachment():
    s = {"date": "2026-09-08", "from": "invoice@mail.anthropic.com", "subject": "Your receipt from Anthropic", "snippet": "Total R$580.44", "attachments": [{"id": "a"}]}
    score, reasons = gs.score_candidate(_txn("ANTHROPIC* CLAUDE SUB", 580.44), s, "")
    assert score == 1.0
    assert any("580.44 found" in r for r in reasons) and any("anthropic" in r for r in reasons)


def test_score_amount_within_iof_tolerance():
    s = {"date": "2026-09-07", "from": "x@y", "subject": "Receipt", "snippet": "", "attachments": []}
    score, reasons = gs.score_candidate(_txn("ANTHROPIC* CLAUDE SUB", 580.44), s, "Amount paid R$550.00")
    assert score == 0.5  # 0.3 near + 0.2 date
    assert any("within 7%" in r for r in reasons)


def test_score_native_amount_and_wrong_amount():
    s = {"date": "2026-09-20", "from": "billing@metalpriceapi.com", "subject": "Invoice", "snippet": "USD 11.99", "attachments": []}
    score, _ = gs.score_candidate(_txn("METALPRICEAPI.COM", 65.59, "2026-09-17", original_amount=11.99), s, "")
    assert score == 0.8  # exact native + 3 days + vendor
    s2 = {**s, "snippet": "USD 99.00", "from": "a@b", "subject": "hi"}
    assert gs.score_candidate(_txn("METALPRICEAPI.COM", 65.59, "2026-09-17"), s2, "")[0] == 0.1


def test_find_for_transactions_shares_fetches_and_ranks(monkeypatch):
    m1 = _msg("m1", subject="Ollama receipt", html="<p>Total R$ 113,33</p>")
    m2 = _msg("m2", subject="Ollama usage", html="<p>nothing</p>")
    svc = FakeGmail([m1, m2])
    fetches = []
    orig = gs.gmail_ingest.fetch_message
    monkeypatch.setattr(gs.gmail_ingest, "fetch_message", lambda s, mid: (fetches.append(mid), orig(s, mid))[1])
    st = {"id": 1, "transactions": [_txn("OLLAMA", 113.33, "2026-09-06"), _txn("OLLAMA", 512.08, "2026-09-10"), _txn("X", 1.0)]}
    out = gs.find_for_transactions(st, [0, 1, 99], max_per_txn=1, service=svc)
    assert [r["index"] for r in out] == [0, 1]
    assert out[0]["candidates"][0]["id"] == "m1" and out[0]["candidates"][0]["score"] >= 0.7
    assert "after:2026/09/02" in out[0]["query"] and "-category:promotions" in out[0]["query"]
    assert sorted(fetches) == ["m1", "m2"]  # fetched once, reused for line 1


def test_com_is_not_vendor_evidence_but_a_leading_part_is():
    localiza = {"date": "2026-11-21", "from": "<meiosdepagamento@localiza.com>", "subject": "Comprovante de Pagamento", "snippet": "", "attachments": []}
    # the reported bug: Localiza offered for MetalpriceAPI through "com"
    ev = gs._evidence(_txn("METALPRICEAPI.COM", 73.26, "2026-11-17", original_amount=11.99), localiza, "Valor R$ 537,05")
    assert not ev["vendor"] and not ev["amount"] and not any('"com"' in r for r in ev["reasons"])
    # …and the same sender is evidence for a run-together Localiza line
    ev = gs._evidence(_txn("LOCALIZACOBRANCA3DS", 537.05, "2026-11-21"), localiza, "Valor R$ 537,05")
    assert ev["vendor"] and ev["amount"] and ev["score"] == 0.9
    assert any('"localiza" in sender/subject' == r for r in ev["reasons"])
    # the mailbox name is not the merchant
    s = {"date": "2026-11-21", "from": "Billing <billing@pay.example.com>", "subject": "Seu recibo", "snippet": "", "attachments": []}
    assert not gs._evidence(_txn("BILLINGSERVICESLTDA", 10.0, "2026-11-21"), s, "")["vendor"]
    # short words must match whole, not inside another word
    s = {"date": "2026-11-21", "from": "a@b.io", "subject": "Subterraneo", "snippet": "", "attachments": []}
    assert not gs._evidence(_txn("TER LOJA", 10.0, "2026-11-21"), s, "")["vendor"]


def test_amount_without_vendor_stays_below_the_pretick_score():
    s = {"date": "2026-09-08", "from": "a@b.io", "subject": "Olá", "snippet": "Total R$ 200,00", "attachments": [{"id": "a"}]}
    ev = gs._evidence(_txn("EC*CLIENTES", 200.0), s, "")
    assert ev["amount"] and not ev["vendor"] and ev["score"] == gs.NO_VENDOR_CAP < 0.7


def test_parcela_matches_the_purchase_total():
    s = {"date": "2026-09-08", "from": "Localiza <no-reply@e.localiza.com>", "subject": "Seu contrato", "snippet": "", "attachments": []}
    ev = gs._evidence(_txn("LOCALIZAFAST3DS 01/03", 493.83), s, "Total da locação R$ 1.481,49")
    assert ev["amount"] and "amount 1481.49 found" in ev["reasons"]
    assert not gs._evidence(_txn("LOCALIZAFAST3DS", 493.83), s, "Total R$ 1.481,49")["amount"]  # not a parcela


def _by_query(monkeypatch, words=(), amount=()):
    """Gmail fake for the finder: the word search and the amount search
    return different message ids; every query is recorded."""
    seen = []

    def fake(service, query, max_results):
        seen.append(query)
        return list(amount if query.startswith('("') else words)

    monkeypatch.setattr(gs.gmail_ingest, "list_message_ids", fake)
    return seen


def test_find_drops_date_only_hits_and_searches_by_amount(monkeypatch):
    noise = _msg("n1", subject="Comunicado do contador", sender="eContador <econtador@sistemas.example.com.br>", html="<p>novas obrigações</p>", atts=[("Comunicado.pdf", "application/pdf")])
    hit = _msg("h1", subject="Recibo", sender="Loja <vendas@lojinha.example>", html="<p>Total R$ 200,00</p>")
    svc = FakeGmail([noise, hit])
    seen = _by_query(monkeypatch, words=["n1"], amount=["n1", "h1"])
    st = {"id": 1, "transactions": [_txn("EC*CLIENTES", 200.0), _txn("PADARIA REAL", 31.0)]}
    out = gs.find_for_transactions(st, [0, 1], service=svc)
    # no merchant words: only the amount search ran for line 0
    assert out[0]["query"] is None and out[0]["amount_query"].startswith('("200,00" OR "200.00")')
    assert [c["id"] for c in out[0]["candidates"]] == ["h1"] and out[0]["skipped"] == 1
    assert out[0]["candidates"][0]["score"] < 0.7
    # line 1: found near the date, but neither amount nor vendor → nothing listed
    assert out[1]["candidates"] == [] and out[1]["skipped"] == 2
    assert out[1]["query"].startswith("(PADARIA OR REAL)")
    assert len(seen) == 3 and sum(q.startswith('("') for q in seen) == 2


def test_find_reads_the_pdf_when_the_body_states_no_amount(monkeypatch):
    opening = _msg("c1", subject="Aqui está o documento referente ao seu contrato", sender="Localiza <no-reply@e.localiza.com>", html="<p>Seu contrato foi aberto.</p>", atts=[("Localiza_Contrato.pdf", "application/pdf")])
    promo = _msg("c2", subject="Seu aluguel rendeu pontos", sender="Localiza <no-reply@e.localiza.com>", html="<p>pontos</p>", atts=[("regras.pdf", "application/pdf")])
    code = _msg("c3", subject="Localiza Assinatura: Código de verificação", sender="<noreply@localiza.com>", html="<p>123456</p>")
    svc = FakeGmail([opening, promo, code], attachments={("c1", "att0"): _tiny_pdf("Total previsto R$ 1.481,49"), ("c2", "att0"): _tiny_pdf("Regulamento")})
    fetched = []
    orig = gs.fetch_attachment
    monkeypatch.setattr(gs, "fetch_attachment", lambda s, mid, aid: (fetched.append(mid), orig(s, mid, aid))[1])
    _by_query(monkeypatch, words=["c1", "c2", "c3"])
    st = {"id": 1, "transactions": [_txn("LOCALIZAFAST3DS 01/03", 493.83), _txn("LOCALIZAFAST3DS 02/03", 493.83)]}
    out = gs.find_for_transactions(st, [0, 1], service=svc)
    for line in out:
        top, second = line["candidates"]
        assert top["id"] == "c1" and "amount 1481.49 found in the PDF" in top["reasons"]
        assert top["score"] == 1.0 and second["id"] == "c2" and second["score"] == 0.5
        # from the merchant, but no attachment and no receipt word: not listed
        assert line["skipped"] == 1
    assert sorted(fetched) == ["c1", "c2"]  # each PDF read once, shared by both parcelas


def test_find_survives_unreadable_pdfs_and_caps_the_reads(monkeypatch):
    msgs = [_msg(f"m{i}", subject="Localiza: aviso", sender="x@localiza.com", html="<p>oi</p>", atts=[("doc.pdf", "application/pdf")]) for i in range(5)]
    svc = FakeGmail(msgs, attachments={(f"m{i}", "att0"): b"not a pdf" for i in range(5)})
    fetched = []
    orig = gs.fetch_attachment
    monkeypatch.setattr(gs, "fetch_attachment", lambda s, mid, aid: (fetched.append(mid), orig(s, mid, aid))[1])
    _by_query(monkeypatch, words=[m["id"] for m in msgs])
    out = gs.find_for_transactions({"id": 1, "transactions": [_txn("LOCALIZARACLOTE", 136.67)]}, [0], max_per_txn=5, service=svc)
    assert len(out[0]["candidates"]) == 5 and all(c["score"] == 0.5 for c in out[0]["candidates"])
    assert len(fetched) == gs.MAX_PDF_PEEKS


def test_find_reports_a_failed_search_only_when_nothing_was_found(monkeypatch):
    def boom(service, query, max_results):
        raise RuntimeError("quota")

    monkeypatch.setattr(gs.gmail_ingest, "list_message_ids", boom)
    out = gs.find_for_transactions({"id": 1, "transactions": [_txn("OLLAMA", 10.0)]}, [0], service=FakeGmail([]))
    assert out[0]["candidates"] == [] and out[0]["error"] == "quota"


# ─── charge kinds: a descriptor that names what was charged, not by whom ────


def test_boarding_fee_searches_airline_senders_not_its_own_words():
    q = gs.query_for_charge("TAXADEEMBARQUE", "2026-11-28")
    assert q.startswith("from:(latam OR gol OR voegol OR azul ") and q.endswith("after:2026/11/24 before:2026/12/09")
    assert "TAXADEEMBARQUE" not in q and "TAXADE" not in q
    # spaced, with a parcela suffix, and with an alias: the alias leads
    q = gs.query_for_charge("TAXA DE EMBARQUE 01/02", None, "GOL Smiles")
    assert q.startswith("(GOL OR Smiles OR from:(latam OR gol ")
    # any other descriptor is untouched by the hints
    assert gs.charge_kind("LOCALIZAFAST3DS") is None and gs.charge_kind(None) is None
    assert "from:" not in gs.query_for_charge("EMBARQUE BAR", None)


def test_airline_sender_is_evidence_for_a_boarding_fee_only():
    fee = _txn("TAXADEEMBARQUE", 190.22, "2026-11-28")
    gol = {"date": "2026-11-27", "from": "GOL Linhas Aéreas <comunicacaovoegol@acomodacao.voegol.com.br>", "subject": "Aviso GOL: seu voo foi alterado", "snippet": "", "attachments": []}
    ev = gs._evidence(fee, gol, "")
    assert ev["vendor"] and ev["kind"].label == "airline" and ev["score"] == 0.4
    assert 'airline "gol" in sender' in ev["reasons"]
    # the amount still decides: stated in the email, it ranks as any receipt
    assert gs._evidence(fee, gol, "Taxa de embarque R$ 190,22")["score"] == 0.9
    # a bank writing about boarding is not an airline
    bank = {**gol, "from": "<conta@brasil.santander.example>", "subject": "Seu próximo embarque VIP está disponível!"}
    assert not gs._evidence(fee, bank, "")["vendor"]
    # and an airline is no evidence for an ordinary line
    ev = gs._evidence(_txn("PADARIA REAL", 31.0, "2026-11-28"), gol, "")
    assert not ev["vendor"] and ev["kind"] is None


def test_find_lists_airline_bookings_as_leads_for_a_boarding_fee(monkeypatch):
    change = _msg("g1", subject="Aviso GOL: seu voo foi alterado", sender="GOL Linhas Aéreas <x@acomodacao.voegol.com.br>", html="<p>novo horário</p>")
    login = _msg("l1", subject="Novo login na LATAM Airlines", sender="<info@info.latam.com>", html="<p>login</p>")
    promo = _msg("s1", subject="Seu cupom para comprar milhas chegou!", sender="<smiles@info.smiles.com.br>", html="<p>cupom</p>")
    svc = FakeGmail([change, login, promo])
    seen = _by_query(monkeypatch, words=["g1", "l1", "s1"])
    out = gs.find_for_transactions({"id": 1, "transactions": [_txn("TAXADEEMBARQUE", 190.22)]}, [0], service=svc)
    assert seen[0].startswith("from:(latam OR gol ")
    # only the email about a flight is a lead; it is never pre-ticked (< 70%)
    assert [c["id"] for c in out[0]["candidates"]] == ["g1"] and out[0]["skipped"] == 2
    assert out[0]["candidates"][0]["score"] == 0.4


def test_booking_code_reads_airline_and_locator():
    assert gs.booking_code("AZULEW1PUD        01/04") == ("Azul", "EW1PUD")
    assert gs.booking_code("AZUL EW1PUD") == ("Azul", "EW1PUD")
    assert gs.booking_code("azulew1pud") == ("Azul", "EW1PUD")
    # no code, a code of the wrong length, another merchant, nothing
    for d in ("AZUL", "AZULEW1PU", "AZULEW1PUDX", "AZUL VIAGENS", "LOCALIZAFAST3DS 01/03", "", None):
        assert gs.booking_code(d) is None, d


def test_booking_line_searches_its_code_and_the_airline():
    q = gs.query_for_charge("AZULEW1PUD        01/04", "2026-11-28")
    assert q == "(EW1PUD OR from:(azul OR voeazul OR tudoazul)) after:2026/11/24 before:2026/12/09"
    assert "AZULEW" not in q and "OR PUD" not in q
    # an alias still leads
    assert gs.query_for_charge("AZULEW1PUD", None, "Azul trip").startswith("(Azul OR trip OR EW1PUD OR from:(azul ")


def test_booking_code_in_email_is_evidence_without_the_amount():
    # a domestic line: the booking total (fees included) is no amount match
    line = _txn("AZULEW1PUD        01/04", 815.29, "2026-11-28", section="domestic", original_currency="BRL")
    booking = {"date": "2026-12-02", "from": "Azul <noreply@voeazul-news.com.br>", "subject": "Reserva EW1PUD realizada com sucesso", "snippet": "", "attachments": []}
    ev = gs._evidence(line, booking, "Total da compra R$ 3.451,32")
    assert ev["booking"] and ev["vendor"] and not ev["amount"]
    assert "booking code EW1PUD in email" in ev["reasons"] and '"azul" in sender/subject' in ev["reasons"]
    assert ev["score"] == 0.8
    # another booking from the same airline carries no code evidence
    other = {**booking, "subject": "Reserva SRBG8K realizada com sucesso"}
    ev = gs._evidence(line, other, "")
    assert not ev["booking"] and ev["vendor"] and ev["score"] < 0.5


def test_find_lists_the_booking_email_for_an_airline_parcela(monkeypatch):
    booking = _msg("b1", subject="Reserva EW1PUD realizada com sucesso", sender="Azul <noreply@voeazul-news.com.br>", html="<p>Total da compra R$ 3.451,32</p>")
    change = _msg("c1", subject="Temos uma informação importante sobre o seu voo", sender="Azul <noreply@voeazul-news.com.br>", html="<p>alteração</p>")
    svc = FakeGmail([booking, change])
    seen = _by_query(monkeypatch, words=["b1", "c1"])
    out = gs.find_for_transactions({"id": 1, "transactions": [_txn("AZULEW1PUD        01/04", 815.29, "2026-11-28")]}, [0], service=svc)
    assert seen[0].startswith("(EW1PUD OR from:(azul ")
    assert [c["id"] for c in out[0]["candidates"]] == ["b1"] and out[0]["skipped"] == 1


def _tiny_pdf(text="Receipt R$ 550,00") -> bytes:
    import fitz

    doc = fitz.open()
    page = doc.new_page(width=300, height=200)
    page.insert_text((20, 60), text, fontsize=14)
    return doc.tobytes()


def test_open_as_rgb_rasterises_pdf(tmp_path):
    from src.services.receipt_segmenter import _open_as_rgb

    f = tmp_path / "r.pdf"
    f.write_bytes(_tiny_pdf())
    img = _open_as_rgb(str(f))
    assert img.mode == "RGB" and img.width > 300  # rendered above 72 dpi


def test_import_pdf_attachment_goes_through_pipeline_without_segmentation(env, monkeypatch):
    svc = FakeGmail([_msg("m9", atts=[("r.pdf", "application/pdf")])], attachments={("m9", "att0"): _tiny_pdf()})
    seen = {}
    from src.services import llm_processor

    def fake_pws(path, *, skip_segmentation=False, overrides=None):
        seen.update(path=path, skip=skip_segmentation)
        return [{"metadata": {"vendor_name": "PDF"}, "crop": None}]

    monkeypatch.setattr(llm_processor, "process_with_segments", fake_pws)
    out = gs.import_message("m9", service=svc)
    assert seen["skip"] is True and seen["path"].endswith("_r.pdf")
    assert out["receipts"][0]["metadata"]["vendor_name"] == "PDF"


def test_import_and_match_skips_match_when_every_row_errored(env, monkeypatch):
    db = env
    sid = db.save_statement("s.pdf", "s.pdf", [_txn("X", 1.0)])
    svc = FakeGmail([_msg("m8", atts=[("r.pdf", "application/pdf")])], attachments={("m8", "att0"): b"%PDF"})
    monkeypatch.setattr(gs, "_ocr", lambda p: [{"metadata": {"vendor_name": "Unknown", "error": "cannot identify image file"}, "crop": None}])
    out = gs.import_and_match(sid, 0, "m8", service=svc)
    assert out["match_id"] is None and "OCR error" in out["warning"]
    assert db.get_matches_for_statement(sid) == []
    assert out["receipts"]  # row kept for a manual re-OCR


def test_import_and_match_creates_manual_match(env, monkeypatch):
    db = env
    sid = db.save_statement("s.pdf", "s.pdf", [_txn("ANTHROPIC* CLAUDE SUB", 580.44)])
    svc = FakeGmail([_msg("m1", subject="Anthropic", atts=[("r.pdf", "application/pdf")])], attachments={("m1", "att0"): b"%PDF"})
    monkeypatch.setattr(gs, "_ocr", lambda p: [{"metadata": {"vendor_name": "Anthropic", "total_amount": 550.0}, "crop": None}])
    out = gs.import_and_match(sid, 0, "m1", service=svc)
    assert out["match_id"]
    ms = db.get_matches_for_statement(sid)
    assert len(ms) == 1 and ms[0]["transaction_index"] == 0 and ms[0]["match_kind"] == "manual"
    assert db.get_receipt_by_id(out["receipts"][0]["receipt_id"])["match_status"] == "matched"
    with pytest.raises(LookupError):
        gs.import_and_match(sid, 5, "m1", service=svc)


def test_router_find_receipts_skips_matched_credit_and_cancelled(env, monkeypatch):
    from fastapi.testclient import TestClient

    from src.main import app
    from src.services import gmail_ingest

    db = env
    sid = db.save_statement(
        "s.pdf",
        "s.pdf",
        [
            _txn("A", 10.0),
            _txn("B", 20.0),
            _txn("B", -20.0, credit=True),
            _txn("C", 30.0),
        ],
    )
    rid = db.save_receipt("r.png", "r.png", {})
    db.save_match(rid, sid, {}, None, match_kind="manual", transaction_index=3)
    monkeypatch.setattr(gmail_ingest, "is_configured", lambda: True)
    seen = {}
    monkeypatch.setattr(gs, "find_for_transactions", lambda st, idx, max_per_txn=3: (seen.update(idx=idx), [])[1])
    c = TestClient(app)
    r = c.post("/api/gmail/find-receipts", json={"statement_id": sid})
    assert r.status_code == 200 and seen["idx"] == [0]  # B cancelled by its estorno, C matched
    r = c.post("/api/gmail/find-receipts", json={"statement_id": sid, "indices": [1, 3]})
    assert seen["idx"] == []
    assert c.post("/api/gmail/find-receipts", json={"statement_id": 999}).status_code == 404

    monkeypatch.setattr(gs, "import_and_match", lambda s, i, m, a, force=False: {"match_id": 7, "receipts": []})
    r = c.post("/api/gmail/import-and-match", json={"statement_id": sid, "transaction_index": 0, "message_id": "m"})
    assert r.status_code == 200 and r.json()["match_id"] == 7


# ─── date window ─────────────────────────────────────────────────────────────


def test_build_query_adds_window_unless_query_has_its_own_date():
    assert "newer_than:60d" in gs.build_query("anthropic", days=60)
    for q in ("anthropic after:2026/09/04", "x newer_than:7d", "x before:2026/01/01", "x OLDER_THAN:1y"):
        assert "newer_than:60d" not in gs.build_query(q, days=60)
    assert "newer_than" not in gs.build_query("anthropic", days=None)
    assert "newer_than" not in gs.build_query("anthropic", days=0)


# ─── already in the app ──────────────────────────────────────────────────────


def _index(*rows):
    from src.services.gmail_dedupe import ReceiptIndex

    return ReceiptIndex(
        [
            {"id": i + 1, "filename": f, "description": d, "metadata": json.dumps(m), "match_status": "unmatched"}
            for i, (f, d, m) in enumerate(rows)
        ]
    )


def _summary(**kw):
    base = {"id": "mX", "date": "2026-09-08", "from": "Anthropic <billing@x.com>", "subject": "hello", "attachments": []}
    return {**base, **kw}


def test_existing_by_message_id_file_name_and_reference():
    idx = _index(
        ("gmail_20261102_200336_1_Receipt-2395-1174-8664.pdf", "Gmail: x", {"gmail_message_id": "m1"}),
        ("receipt_20260820_171043_Receipt-2926-2866-7032_p1.png", None, {}),
        ("receipt_20260601_145614_scan.png", "imported from folder scan", {"ocr_text": "Invoice number NNU4NMUN 0012\nTotal"}),
    )
    assert idx.find_for_email(_summary(id="m1"))["reason"] == "same e-mail"
    hit = idx.find_for_email(_summary(attachments=[{"filename": "Receipt-2926-2866-7032.pdf"}]))
    assert hit["receipt_id"] == 2 and hit["reason"] == "same file name"
    hit = idx.find_for_email(_summary(subject="Your invoice NNU4NMUN-0012 is ready"))
    assert hit["receipt_id"] == 3 and hit["reason"] == "same reference number"


def test_existing_ignores_generic_names_dates_and_upload_timestamps():
    idx = _index(
        ("receipt_20260701_101010_invoice.pdf", "note 2026-07-01", {"ocr_text": "paid 2026-07-01 ref 123"}),
    )
    # generic attachment name, a date in the subject, and digits that only
    # exist in the app's own filename timestamp must not count as evidence
    assert idx.find_for_email(_summary(attachments=[{"filename": "invoice.pdf"}])) is None
    assert idx.find_for_email(_summary(subject="Login link 2026-07-01 18:00")) is None
    assert idx.find_for_email(_summary(subject="Ticket 20260701101010")) is None


def test_existing_by_amount_date_and_vendor():
    idx = _index(("receipt_1_a.png", None, {"vendor_name": "Anthropic, PBC", "date": "2026-09-07", "total_amount": 550.0}))
    s = _summary(subject="Your receipt from Anthropic")
    assert idx.find_for_email(s, [10.0, 550.0])["reason"] == "same amount, date and vendor"
    assert idx.find_for_email(s, [549.0]) is None  # other amount
    assert idx.find_for_email({**s, "date": "2026-10-08"}, [550.0]) is None  # next month's charge
    assert idx.find_for_email({**s, "from": "x@y.com", "subject": "Your receipt"}, [550.0]) is None  # other vendor


def test_find_for_receipt_matches_vendor_total_date():
    idx = _index(("a.png", None, {"vendor_name": "Anthropic, PBC", "date": "2026-09-07", "total_amount": 550.0, "currency": "USD"}))
    assert idx.find_for_receipt({"vendor_name": "Anthropic", "date": "2026-09-08", "total_amount": 550.0})["receipt_id"] == 1
    assert idx.find_for_receipt({"vendor_name": "Anthropic", "date": "2026-09-08", "total_amount": 550.0, "currency": "BRL"}) is None
    assert idx.find_for_receipt({"vendor_name": "Ollama", "date": "2026-09-07", "total_amount": 550.0}) is None
    assert idx.find_for_receipt({"vendor_name": "Anthropic", "date": "2026-09-12", "total_amount": 550.0}) is None
    assert idx.find_for_receipt({"vendor_name": "Unknown", "error": "x"}) is None


def test_search_hides_in_app_and_non_receipts_and_counts_them(env):
    env.save_receipt("receipt_20260820_171043_Receipt-1111-2222-3333.pdf", "/x", {"vendor_name": "A"})
    svc = FakeGmail(
        [
            _msg("dup", subject="Your receipt #1111-2222-3333", atts=[("Receipt-1111-2222-3333.pdf", "application/pdf")]),
            _msg("new", subject="Your receipt #9999-8888-7777", atts=[("Receipt-9999-8888-7777.pdf", "application/pdf")]),
            _msg("news", subject="Your cache hit rate is low", html="<p>tips</p>"),
            _msg("body", subject="Pagamento confirmado", html="<p>Total R$ 13,67</p>"),
        ]
    )
    out = gs.search("x", 10, service=svc)
    assert [m["id"] for m in out["messages"]] == ["new", "body"]
    assert out["hidden"] == {"in_app": 1, "not_receipt": 1}
    assert all(m["receipt_like"] and m["existing_receipt"] is None for m in out["messages"])

    out = gs.search("x", 10, include_imported=True, show_all=True, service=svc)
    by = {m["id"]: m for m in out["messages"]}
    assert set(by) == {"dup", "new", "news", "body"} and out["hidden"] == {"in_app": 0, "not_receipt": 0}
    assert by["dup"]["existing_receipt"]["reason"] == "same file name"
    assert by["news"]["receipt_like"] is False and by["body"]["receipt_like"] is True


def test_looks_like_receipt_rule():
    yes = lambda s, a=(): gs.looks_like_receipt(s, a)[0]  # noqa: E731
    assert yes({"subject": "hi", "attachments": [{"filename": "Receipt-1.pdf"}]})
    assert yes({"subject": "Your invoice", "attachments": [{"filename": "doc.pdf"}]})
    assert yes({"subject": "Seu pedido foi confirmado", "attachments": []}, [169.9])
    assert not yes({"subject": "Seu pedido foi confirmado", "attachments": []})  # no amount
    assert not yes({"subject": "September transaction summary", "attachments": []}, [550.0])
    assert not yes({"subject": "Weekly digest", "attachments": [{"filename": "photo.png"}]})


# ─── duplicate guard at import ───────────────────────────────────────────────


def test_import_skips_email_already_in_app_before_ocr(env, monkeypatch):
    env.save_receipt("receipt_20260820_171043_Receipt-1111-2222-3333.pdf", "/x", {"vendor_name": "A"})
    svc = FakeGmail(
        [_msg("m1", atts=[("Receipt-1111-2222-3333.pdf", "application/pdf")])],
        attachments={("m1", "att0"): b"%PDF"},
    )
    monkeypatch.setattr(gs, "_ocr", lambda p: pytest.fail("OCR must not run for a known duplicate"))
    out = gs.import_message("m1", service=svc)
    assert out["receipts"] == [] and out["files"] == []
    assert out["duplicate_of"]["receipt_id"] == 1
    assert svc.modified and svc.modified[0][0] == "m1"  # labelled, so it stops showing up
    assert len(env.get_all_receipts()) == 1 and not list(settings.receipts_dir.glob("gmail_*"))


def test_import_drops_duplicate_found_after_ocr_and_force_overrides(env, monkeypatch):
    env.save_receipt("photo.heic", "/x", {"vendor_name": "Rei do Mate", "date": "2026-09-05", "total_amount": 60.0, "currency": "BRL"})
    svc = FakeGmail([_msg("m2", subject="Comprovante", atts=[("doc.pdf", "application/pdf")])], attachments={("m2", "att0"): b"%PDF"})
    meta = {"vendor_name": "REI DO MATE", "date": "2026-09-05", "total_amount": 60.0, "currency": "BRL"}
    monkeypatch.setattr(gs, "_ocr", lambda p: [{"metadata": dict(meta), "crop": None}])
    out = gs.import_message("m2", service=svc)
    assert out["receipts"] == [] and out["duplicate_of"]["reason"] == "same vendor, total and date"
    assert not list(settings.receipts_dir.glob("gmail_*"))  # the downloaded copy is removed
    assert svc.modified == []  # a guess: not labelled, so the e-mail can still be found

    forced = gs.import_message("m2", service=svc, force=True)
    assert len(forced["receipts"]) == 1 and forced["duplicate_of"] is None
    saved = json.loads(env.get_receipt_by_id(forced["receipts"][0]["receipt_id"])["metadata"])
    assert saved["gmail_message_id"] == "m2" and saved["gmail_from"] == "invoice@x.com"


def test_import_and_match_reuses_unmatched_existing_receipt(env, monkeypatch):
    rid = env.save_receipt("receipt_20260820_171043_Receipt-1111-2222-3333.pdf", "/x", {"vendor_name": "A"})
    sid = env.save_statement("s.pdf", "/s", [{"date": "2026-09-08", "description": "A", "amount": 5.0}])
    svc = FakeGmail([_msg("m1", atts=[("Receipt-1111-2222-3333.pdf", "application/pdf")])], attachments={("m1", "att0"): b"x"})
    monkeypatch.setattr(gs, "_ocr", lambda p: pytest.fail("no OCR"))
    out = gs.import_and_match(sid, 0, "m1", service=svc)
    assert out["matched_existing"] is True and out["match_id"] and out["warning"] is None
    assert env.get_receipt_by_id(rid)["match_status"] == "matched"
    # second time the receipt is taken: report it, don't match again
    out = gs.import_and_match(sid, 0, "m1", service=svc)
    assert out["match_id"] is None and "already in the app as receipt #" in out["warning"]


def test_finder_flags_candidates_already_in_app(env):
    env.save_receipt("receipt_20260820_171043_Receipt-1111-2222-3333.pdf", "/x", {"vendor_name": "A"})
    svc = FakeGmail([_msg("m1", subject="Your receipt from Anthropic", atts=[("Receipt-1111-2222-3333.pdf", "application/pdf")])])
    res = gs.find_for_transactions({"transactions": [_txn("ANTHROPIC", 550.0)]}, [0], service=svc)
    assert res[0]["candidates"][0]["existing_receipt"]["receipt_id"] == 1


def test_hidden_count_includes_emails_this_app_already_imported(env):
    # Labelled e-mails are excluded inside the Gmail query, so the content
    # check never sees them — they must still be counted as "in the app",
    # or a vendor whose receipts are all imported reads as a bare "0".
    lbl = {"id": "L1", "name": settings.gmail_processed_label}
    mails = [
        _msg("i1", subject="Your receipt #1", atts=[("Receipt-1.pdf", "application/pdf")], labels=["L1"]),
        _msg("i2", subject="Your receipt #2", atts=[("Receipt-2.pdf", "application/pdf")], labels=["L1"]),
    ]
    svc = FakeGmail(mails, labels=[lbl])
    out = gs.search("anthropic", 10, service=svc)
    assert out["messages"] == [] and out["hidden"] == {"in_app": 2, "not_receipt": 0}
    assert any(q.endswith(f"label:{settings.gmail_processed_label}") and "-label:" not in q for q in svc.queries)
    # asking to see them lists them and hides nothing
    out = gs.search("anthropic", 10, include_imported=True, service=FakeGmail(mails, labels=[lbl]))
    assert [m["id"] for m in out["messages"]] == ["i1", "i2"] and out["hidden"]["in_app"] == 0

    # one new + one imported → 1 shown, 1 hidden
    mixed = mails[:1] + [_msg("n1", subject="Your receipt #9", atts=[("Receipt-9.pdf", "application/pdf")])]
    out = gs.search("anthropic", 10, service=FakeGmail(mixed, labels=[lbl]))
    assert [m["id"] for m in out["messages"]] == ["n1"] and out["hidden"]["in_app"] == 1


def test_imported_count_failure_does_not_break_the_search(env, monkeypatch):
    svc = FakeGmail([_msg("n1", atts=[("Receipt-9.pdf", "application/pdf")])])
    real = gs.gmail_ingest.list_message_ids

    def flaky(service, query, n):
        if " label:" in query:
            raise RuntimeError("quota")
        return real(service, query, n)

    monkeypatch.setattr(gs.gmail_ingest, "list_message_ids", flaky)
    out = gs.search("x", 10, service=svc)
    assert [m["id"] for m in out["messages"]] == ["n1"] and out["hidden"]["in_app"] == 0


# ─── a "duplicate" that is a second, distinct purchase ───────────────────────
#
# Same vendor + amount within a few days is a guess, not proof: it must not
# hide the e-mail, and it must not block a second purchase from being imported.


def _estapar(mid, internal_date):
    return _msg(
        mid,
        subject="Recibo Estapar",
        sender="recibo@estapar.com.br",
        html="<p>Estacionamento. Total R$ 20,00</p>",
        internal_date=internal_date,
    )


def test_import_and_match_two_same_amount_purchases_get_two_receipts(env, monkeypatch):
    """Parking at R$20,00 on two consecutive days: two lines, two e-mails,
    two receipts. The second must not be refused as a duplicate of the first."""
    from src.services import receipt_pdf

    db = env
    sid = db.save_statement(
        "s.pdf",
        "s.pdf",
        [_txn("ESTAPAR", 20.0, date="2026-09-08"), _txn("ESTAPAR", 20.0, date="2026-09-09")],
    )
    svc = FakeGmail([_estapar("m1", "1788831858000"), _estapar("m2", "1788918258000")])  # a day apart
    monkeypatch.setattr(receipt_pdf, "is_available", lambda: True)
    monkeypatch.setattr(receipt_pdf, "render_html_to_pdf", lambda html, **k: b"%PDF")
    days = iter(["2026-09-08", "2026-09-09"])
    monkeypatch.setattr(
        gs,
        "_ocr",
        lambda p: [{"metadata": {"vendor_name": "Estapar", "total_amount": 20.0, "currency": "BRL", "date": next(days)}, "crop": None}],
    )

    first = gs.import_and_match(sid, 0, "m1", service=svc)
    assert first["match_id"] and first["warning"] is None  # sanity: the first purchase imports

    second = gs.import_and_match(sid, 1, "m2", service=svc)
    assert second["warning"] is None and second["match_id"]
    assert len(db.get_all_receipts()) == 2
    assert sorted(m["transaction_index"] for m in db.get_matches_for_statement(sid)) == [0, 1]


def test_heuristic_duplicate_is_not_labelled_processed(env, monkeypatch):
    """A duplicate judged only by vendor + amount + date is a guess. Labelling
    the e-mail hides it from the finder for good, so the guess can't be undone."""
    env.save_receipt("photo.heic", "/x", {"vendor_name": "Estapar", "date": "2026-09-08", "total_amount": 20.0, "currency": "BRL"})
    svc = FakeGmail([_estapar("m2", "1788918258000")])
    monkeypatch.setattr(gs, "_ocr", lambda p: pytest.fail("OCR must not run for a duplicate found before OCR"))
    out = gs.import_message("m2", service=svc)
    assert out["duplicate_of"]["reason"] == "same amount, date and vendor"  # sanity: the heuristic rule fired
    assert svc.modified == []


def test_guessed_duplicate_on_a_sibling_parcela_is_not_imported_again(env, monkeypatch):
    """The receipt already proves parcela 01/02; the same e-mail offered for
    02/02 is the same purchase, so nothing new is imported."""
    db = env
    txns = [_txn("ESTAPAR 01/02", 20.0), _txn("ESTAPAR 02/02", 20.0)]
    sid = db.save_statement("s.pdf", "s.pdf", txns)
    rid = db.save_receipt("photo.heic", "/x", {"vendor_name": "Estapar", "date": "2026-09-08", "total_amount": 20.0, "currency": "BRL"})
    db.save_match(rid, sid, txns[0], None, match_kind="manual", transaction_index=0)
    db.update_receipt_match_status(rid, "matched")
    svc = FakeGmail([_estapar("m2", "1788918258000")])
    monkeypatch.setattr(gs, "_ocr", lambda p: pytest.fail("the same purchase must not be imported again"))
    out = gs.import_and_match(sid, 1, "m2", service=svc)
    assert out["match_id"] is None and "already in the app as receipt #" in out["warning"]
    assert len(db.get_all_receipts()) == 1


# ─── amount tolerance: IOF/FX slack is for international lines ──────────────

_DOMESTIC = {"section": "domestic", "original_currency": "BRL"}


def test_domestic_line_needs_the_exact_amount():
    # Two Uber rides on one day: the e-mail for the 95,00 ride is not amount
    # evidence for the 100,00 line, and must stay below the pre-tick score.
    uber = {"date": "2026-09-08", "from": "Uber Receipts <noreply@uber.com>", "subject": "Your trip with Uber", "snippet": "", "attachments": [{"id": "a"}]}
    ev = gs._evidence(_txn("UBER *TRIP", 100.0, **_DOMESTIC), uber, "Total R$ 95,00")
    assert not ev["amount"]
    assert ev["score"] < 0.7
    assert gs._evidence(_txn("UBER *TRIP", 100.0, **_DOMESTIC), uber, "Total R$ 100,00")["amount"]


def test_international_line_keeps_the_iof_tolerance():
    s = {"date": "2026-09-07", "from": "x@y", "subject": "Receipt", "snippet": "", "attachments": []}
    txn = _txn("ANTHROPIC* CLAUDE SUB", 580.44, section="international", original_currency="USD", original_amount=104.0)
    assert gs._evidence(txn, s, "Amount paid R$550.00")["amount"]


def test_near_amount_reports_the_closest_number():
    s = {"date": "2026-09-07", "from": "x@y", "subject": "Receipt", "snippet": "", "attachments": []}
    ev = gs._evidence(_txn("ANTHROPIC* CLAUDE SUB", 580.44), s, "Subtotal R$550.00 Total R$575.00")
    assert "amount 575.00 within 7%" in ev["reasons"]


@pytest.mark.parametrize("parcela", [33.33, 33.34])
def test_parcela_total_allows_the_rounding_cents(parcela):
    s = {"date": "2026-09-08", "from": "Loja X <vendas@lojax.com.br>", "subject": "Seu pedido", "snippet": "", "attachments": []}
    ev = gs._evidence(_txn("LOJAX 01/03", parcela, **_DOMESTIC), s, "Total do pedido R$ 100,00")
    assert "amount 100.00 found" in ev["reasons"]


# ─── inline images: a logo in the layout is not the receipt ─────────────────


def _html_with_image(mid, *, disposition="inline", size=2_048, filename="logo.png"):
    """An HTML e-mail whose body states the receipt and carries one image
    part, referenced from the HTML by Content-ID."""
    html = '<img src="cid:img1"><p>Pedido 123 Total R$ 45,90</p>'
    return {
        "id": mid,
        "threadId": f"t{mid}",
        "internalDate": "1788831858000",
        "snippet": "Total R$ 45,90",
        "labelIds": [],
        "payload": {
            "mimeType": "multipart/related",
            "headers": [{"name": "From", "value": "loja@x.com"}, {"name": "Subject", "value": "Seu pedido"}],
            "parts": [
                {"mimeType": "text/html", "body": {"data": _b64(html.encode())}},
                {
                    "mimeType": "image/png",
                    "filename": filename,
                    "headers": [
                        {"name": "Content-ID", "value": "<img1>"},
                        {"name": "Content-Disposition", "value": f'{disposition}; filename="{filename}"'},
                    ],
                    "body": {"attachmentId": "att-img", "size": size},
                },
            ],
        },
    }


def test_inline_logo_is_not_an_attachment():
    assert gs.summarize(_html_with_image("m1"), None)["attachments"] == []


def test_import_renders_the_body_when_the_only_image_is_a_logo(env, monkeypatch):
    svc = FakeGmail([_html_with_image("m1")], attachments={("m1", "att-img"): b"PNG"})
    from src.services import receipt_pdf

    monkeypatch.setattr(receipt_pdf, "is_available", lambda: True)
    monkeypatch.setattr(receipt_pdf, "render_html_to_pdf", lambda html, **k: b"%PDF rendered")
    monkeypatch.setattr(gs, "_ocr", lambda p: [{"metadata": {"vendor_name": "Loja"}, "crop": None}])
    out = gs.import_message("m1", service=svc)
    assert out["files"][0].endswith(".pdf")
    assert (settings.receipts_dir / out["files"][0]).read_bytes() == b"%PDF rendered"


@pytest.mark.parametrize(
    "disposition,size,filename",
    [
        ("attachment", 2_048, "recibo.png"),  # attached on purpose
        ("inline", 2_500_000, "IMG_4512.png"),  # a phone photo sent inline
    ],
)
def test_attached_and_photo_images_stay_attachments(disposition, size, filename):
    atts = gs.summarize(_html_with_image("m1", disposition=disposition, size=size, filename=filename), None)["attachments"]
    assert [a["filename"] for a in atts] == [filename]

