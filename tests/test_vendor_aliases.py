"""Vendor aliases: readable names for truncated statement descriptors — the
store, learning from matched receipts, the manual lock, and the matching
engine's use of an alias. Nothing here touches the network."""

from __future__ import annotations

import pytest

from src.config import settings
from src.services import matching_engine
from src.services import vendor_aliases as va


def _t(desc, amount, date="2026-11-10", **raw):
    return {"date": date, "description": desc, "amount": amount, "category": "other", "raw_data": raw}


def _s(sid, rows):
    return {"id": sid, "filename": f"fatura_{sid}.pdf", "transactions": rows}


def _m(mid, rid, sid, idx, vendor, kind="auto"):
    return {
        "id": mid,
        "receipt_id": rid,
        "statement_id": sid,
        "transaction_index": idx,
        "match_kind": kind,
        "receipt_metadata": {"vendor_name": vendor},
    }


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    return tmp_path / "vendor_aliases.json"


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", tmp_path / "test.db")
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    from src.db import database as db

    db.init_db()
    return db


# ─── keys + the "needs a name" rule (pure) ──────────────────────────────────


@pytest.mark.parametrize(
    "a,b",
    [
        ("FELEMPREEND-CTTOSC", "FEL EMPREEND-CT TOS C"),  # spacing differs between bills
        ("LOCALIZAFAST3DS 01/03", "LOCALIZAFAST3DS 02/03"),  # parcelas of one purchase
        ("DL          *UberRides", "dl*uberrides"),
    ],
)
def test_same_descriptor_shares_one_key(a, b):
    assert va.key_for(a) and va.key_for(a) == va.key_for(b)


def test_different_descriptors_keep_separate_keys():
    assert va.key_for("HILTON GARDE-CT N REBO") != va.key_for("HILTON COPAC-CT A")
    assert va.key_for("") == "" and va.key_for(None) == ""


@pytest.mark.parametrize(
    "desc,squashed",
    [
        ("FELEMPREEND-CTTOSC", True),  # cut mark
        ("HILTON GARDE-CT N REBO", True),
        ("LAMPIAOBAREPETISCAR", True),  # run together
        ("LOCALIZAFAST3DS 01/03", True),
        ("UBER *TRIP", False),
        ("MP *CLIENTES", False),
        ("ANTHROPIC", False),  # short, readable
        ("ConradLondonStJames", False),  # mixed case reads fine
        ("METALPRICEAPI.COM", False),
        ("", False),
    ],
)
def test_looks_squashed(desc, squashed):
    assert va.looks_squashed(desc) is squashed


def test_only_cut_names_are_asked_about():
    assert va.looks_truncated("FELEMPREEND-CTTOSC") and va.looks_truncated("REI DO MATE -CT 01/02")
    # run together but complete: learnable, not worth a question
    assert va.looks_squashed("TAXADEEMBARQUE") and not va.looks_truncated("TAXADEEMBARQUE")
    assert not va.looks_truncated("TST-Ciclo Espresso - C") and not va.looks_truncated(None)


# ─── the store ──────────────────────────────────────────────────────────────


def test_no_file_means_no_aliases(store):
    assert va.get_map() == {} and va.list_aliases() == []
    assert va.alias_for("FELEMPREEND-CTTOSC") is None
    assert not store.exists()  # reading never creates the file


def test_manual_alias_applies_to_every_spelling_and_parcela(store):
    assert va.set_alias("FELEMPREEND-CTTOSC", "  FEL  Empreendimentos ") == "FEL Empreendimentos"
    assert va.alias_for("FEL EMPREEND-CT TOS C") == "FEL Empreendimentos"
    assert va.alias_for("FELEMPREEND-CTTOSC 02/03") == "FEL Empreendimentos"
    assert va.alias_for("OUTRA LOJA") is None
    (row,) = va.list_aliases()
    assert row["source"] == "manual" and row["locked"] and row["descriptor"] == "FELEMPREEND-CTTOSC"


def test_blank_alias_clears_and_unreadable_file_is_tolerated(store):
    va.set_alias("FELEMPREEND-CTTOSC", "FEL")
    assert va.set_alias("FELEMPREEND-CTTOSC", "  ") is None
    assert va.get_map() == {}
    assert va.set_alias("NEVER NAMED", "") is None  # clearing nothing is fine
    store.write_text("{broken")
    assert va.get_map() == {}
    with pytest.raises(ValueError):
        va.set_alias("***", "x")


# ─── learning from matched receipts ─────────────────────────────────────────


def test_learns_only_squashed_unnamed_descriptors(store):
    statements = [
        _s(1, [_t("FELEMPREEND-CTTOSC", 80.0), _t("MP *CLIENTES", 30.0), _t("LAMPIAOBAREPETISCAR", 55.0)])
    ]
    matches = [
        _m(1, 10, 1, 0, "FEL Empreendimentos Ltda"),
        _m(2, 11, 1, 1, "Padaria do Zé"),  # generic descriptor: many merchants
        _m(3, 12, 1, 2, "LAMPIAO BAR E PETISCAR"),  # same name, just spaced: nothing to learn
        _m(4, 13, 1, 0, "Outro Recibo"),  # a later receipt on a named line
    ]
    assert va.learn_from_matches(statements, matches) == ["FELEMPREENDCTTOSC"]
    assert va.get_map() == {"FELEMPREENDCTTOSC": "FEL Empreendimentos Ltda"}
    assert va.list_aliases()[0]["source"] == "receipt" and not va.list_aliases()[0]["locked"]
    assert va.learn_from_matches(statements, matches) == []  # idempotent


def test_manual_alias_survives_learning(store):
    va.set_alias("FELEMPREEND-CTTOSC", "FEL (portaria)")
    statements = [_s(1, [_t("FELEMPREEND-CTTOSC", 80.0)])]
    assert va.learn_from_matches(statements, [_m(1, 10, 1, 0, "FEL Empreendimentos Ltda")]) == []
    assert va.alias_for("FELEMPREEND-CTTOSC") == "FEL (portaria)"


def test_carried_copies_missing_lines_and_blank_vendors_teach_nothing(store):
    statements = [_s(1, [_t("FELEMPREEND-CTTOSC", 80.0)])]
    matches = [
        _m(1, 10, 1, 0, "X", kind="installment"),
        _m(2, 10, 1, 7, "X"),  # index out of range
        _m(3, 10, 9, 0, "X"),  # statement gone
        _m(4, 10, 1, 0, "  "),
        {**_m(5, 10, 1, 0, ""), "receipt_metadata": "{not json"},
    ]
    assert va.learn_from_matches(statements, matches) == []
    assert not store.exists()


def test_unlinking_forgets_only_what_that_match_taught(store):
    statements = [_s(1, [_t("FELEMPREEND-CTTOSC", 80.0), _t("HILTON GARDE-CT N REBO", 900.0)])]
    taught = _m(1, 10, 1, 0, "FEL Empreendimentos")
    va.learn_from_matches(statements, [taught])
    assert va.forget_learned(statements, _m(9, 99, 1, 0, "Other")) is False  # another receipt
    assert va.forget_learned(statements, taught) is True
    assert va.get_map() == {}
    va.set_alias("HILTON GARDE-CT N REBO", "Hilton Garden Inn")
    assert va.forget_learned(statements, _m(2, 11, 1, 1, "Hilton")) is False  # manual stays
    assert va.alias_for("HILTON GARDE-CT N REBO") == "Hilton Garden Inn"


# ─── matching engine ────────────────────────────────────────────────────────


def test_alias_lifts_the_vendor_score_and_absence_changes_nothing():
    meta = {"vendor_name": "FEL Empreendimentos", "total_amount": 80.0, "date": "2026-11-10"}
    txn = _t("FELEMPREEND-CTTOSC", 80.0)
    plain = matching_engine._score_parts(meta, txn)
    assert plain[2] < 0.5
    assert matching_engine._score_parts(meta, {**txn, "_alias": None}) == plain
    named = matching_engine._score_parts(meta, {**txn, "_alias": "FEL Empreendimentos"})
    assert named[2] == 1.0 and named[:2] == plain[:2]
    # without amount support the alias stays silent: same vendor and day
    # alone must not pair a receipt with a line of another value
    off = matching_engine._score_parts({**meta, "total_amount": 12.0}, {**txn, "_alias": "FEL Empreendimentos"})
    assert off[0] == 0.0 and off[2] == plain[2]
    # an alias never lowers a descriptor that already fits
    assert matching_engine._score_parts({**meta, "vendor_name": "felempreend-cttosc"}, {**txn, "_alias": "zzz"})[2] == 1.0


def test_alias_decides_between_two_same_amount_lines():
    """No usable date on the receipt, two candidate lines with the same
    amount: only the aliased descriptor says which vendor it is."""
    receipts = [{"id": 1, "filename": "r.jpg", "metadata": {"vendor_name": "FEL Empreendimentos", "total_amount": 80.0}}]
    statements = [_s(1, [_t("OUTRALOJAQUALQUER", 80.0), _t("FELEMPREEND-CTTOSC", 80.0)])]
    without = matching_engine.match_receipts_to_statements(receipts, statements)
    assert without["matches"] == []  # amount alone never pairs
    assert without == matching_engine.match_receipts_to_statements(receipts, statements, None, {})
    named = matching_engine.match_receipts_to_statements(
        receipts, statements, None, {va.key_for("FELEMPREEND-CTTOSC"): "FEL Empreendimentos"}
    )
    (m,) = named["matches"]
    assert m["transaction_index"] == 1 and "_alias" not in m["transaction_data"]
    assert all("_alias" not in u["transaction"] for u in named["unmatched_transactions"])


# ─── endpoints ──────────────────────────────────────────────────────────────


def test_board_shows_alias_and_flags_open_squashed_lines(env):
    from fastapi.testclient import TestClient

    from src.main import app

    sid = env.save_statement(
        "f.pdf",
        "",
        [
            _t("FELEMPREEND-CTTOSC", 80.0),
            _t("FEL EMPREEND-CT TOS C", 45.0, date="2026-11-12"),
            _t("UBER *TRIP", 20.0),
            _t("FELEMPREEND-CTTOSC", -80.0, date="2026-11-20", credit=True),
            _t("TAXADEEMBARQUE", 60.0),
        ],
    )
    c = TestClient(app)
    txns = c.get(f"/api/statements/{sid}/transactions").json()["transactions"]
    # line 0 is refunded; the last one is run together but not cut
    assert [t["needs_alias"] for t in txns] == [False, True, False, False, False]
    assert all(t["alias"] is None for t in txns)

    r = c.put("/api/vendor-aliases", json={"descriptor": "FEL EMPREEND-CT TOS C", "alias": "FEL Empreendimentos"})
    assert r.status_code == 200 and r.json()["alias"] == "FEL Empreendimentos"
    txns = c.get(f"/api/statements/{sid}/transactions").json()["transactions"]
    assert [t["alias"] for t in txns] == ["FEL Empreendimentos", "FEL Empreendimentos", None, "FEL Empreendimentos", None]
    assert not any(t["needs_alias"] for t in txns)
    assert c.get("/api/vendor-aliases").json()["aliases"][0]["locked"] is True

    assert c.put("/api/vendor-aliases", json={"descriptor": "  ", "alias": "x"}).status_code == 422
    assert c.put("/api/vendor-aliases", json={"descriptor": "ABC", "alias": "x" * 81}).status_code == 422
    assert c.delete("/api/vendor-aliases", params={"descriptor": "FELEMPREEND-CTTOSC"}).status_code == 200
    assert c.get("/api/vendor-aliases").json()["aliases"] == []


def test_matching_teaches_the_alias_and_unlinking_forgets_it(env):
    from fastapi.testclient import TestClient

    from src.main import app

    sid = env.save_statement("f.pdf", "", [_t("FELEMPREEND-CTTOSC", 80.0), _t("FELEMPREEND-CTTOSC", 45.0, date="2026-11-12")])
    rid = env.save_receipt("r.jpg", "", {"vendor_name": "FEL Empreendimentos", "total_amount": 80.0, "date": "2026-11-10"}, None)
    c = TestClient(app)
    assert c.post("/api/match").json()["aliases_learned"] == 1
    txns = c.get(f"/api/statements/{sid}/transactions").json()["transactions"]
    assert [t["alias"] for t in txns] == ["FEL Empreendimentos"] * 2  # the open line is named too
    assert not any(t["needs_alias"] for t in txns)

    match_id = env.get_all_matches()[0]["id"]
    assert c.delete(f"/api/matches/{match_id}").status_code == 204
    assert va.get_map() == {}

    # a manual pairing teaches it again; a typed name then wins and stays
    c.post("/api/matches", json={"receipt_id": rid, "statement_id": sid, "transaction_index": 0})
    assert va.alias_for("FELEMPREEND-CTTOSC") == "FEL Empreendimentos"
    c.put("/api/vendor-aliases", json={"descriptor": "FELEMPREEND-CTTOSC", "alias": "FEL (obra)"})
    c.delete(f"/api/matches/{env.get_all_matches()[0]['id']}")
    assert va.alias_for("FELEMPREEND-CTTOSC") == "FEL (obra)"


# ─── learned aliases: clearing sticks, deleting the source forgets ─────────


@pytest.mark.xfail(strict=True, reason="clearing a learned alias is undone by the next learning pass")
def test_cleared_learned_alias_is_not_learned_again(store):
    statements = [_s(1, [_t("FELEMPREEND-CTTOSC", 80.0)])]
    matches = [_m(1, 10, 1, 0, "FEL Empreendimentos")]
    assert va.learn_from_matches(statements, matches) == ["FELEMPREENDCTTOSC"]
    va.set_alias("FELEMPREEND-CTTOSC", "")
    assert va.learn_from_matches(statements, matches) == []
    assert va.alias_for("FELEMPREEND-CTTOSC") is None


def _taught(env):
    from fastapi.testclient import TestClient

    from src.main import app

    sid = env.save_statement("f.pdf", "", [_t("FELEMPREEND-CTTOSC", 80.0)])
    rid = env.save_receipt("r.jpg", "", {"vendor_name": "FEL Empreendimentos", "total_amount": 80.0, "date": "2026-11-10"}, None)
    c = TestClient(app)
    assert c.post("/api/match").json()["aliases_learned"] == 1
    return c, sid, rid


@pytest.mark.xfail(strict=True, reason="deleting the receipt that taught an alias leaves the alias behind")
def test_deleting_the_teaching_receipt_forgets_its_alias(env):
    c, _, rid = _taught(env)
    assert c.delete(f"/api/receipts/{rid}").status_code == 200
    assert va.get_map() == {}


@pytest.mark.xfail(strict=True, reason="deleting the statement a match taught from leaves the alias behind")
def test_deleting_the_statement_forgets_the_aliases_its_matches_taught(env):
    c, sid, _ = _taught(env)
    assert c.delete(f"/api/statements/{sid}").status_code == 200
    assert va.get_map() == {}

