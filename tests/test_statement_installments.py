"""Installment purchases: grouping, carry-over of the purchase's receipt to
every parcela, and the places that honour it (auto-match, manual match,
unlink, reports)."""

from __future__ import annotations

import pytest

from src.config import settings
from src.services import expense_report_pdf as erp
from src.services import matching_engine
from src.services import statement_installments as si


def _t(desc, amount, date="2026-09-09", **raw):
    return {"date": date, "description": desc, "amount": amount, "category": "other", "raw_data": raw}


def _s(sid, rows):
    return {"id": sid, "filename": f"fatura_{sid}.pdf", "transactions": rows}


def _m(rid, sid, idx, kind="manual", mid=None):
    return {"id": mid, "receipt_id": rid, "statement_id": sid, "transaction_index": idx, "match_kind": kind}


# ─── parsing + grouping (pure) ──────────────────────────────────────────────


@pytest.mark.parametrize(
    "desc,expected",
    [
        ("MERCADOLIVRE*RCHSP03/03", ("MERCADOLIVRE*RCHSP", 3, 3)),
        ("LOCALIZAFAST3DS 01/03", ("LOCALIZAFAST3DS", 1, 3)),
        ("loja  x   2/12", ("LOJA X", 2, 12)),
        ("UBER *TRIP", None),
        ("X 03/02", None),  # k > n
        ("X 01/01", None),  # a single payment is not an installment plan
        ("X 01/60", None),  # beyond any real plan
        ("02/03", None),  # no descriptor
        (None, None),
    ],
)
def test_parse(desc, expected):
    assert si.parse(desc) == expected


def test_group_key_needs_suffix_date_and_a_charge():
    assert si.group_key(_t("ML*X02/03", 25.62)) == ("ML*X", "2026-09-09", 3)
    assert si.group_key(_t("ML*X", 25.62)) is None
    assert si.group_key(_t("ML*X02/03", 25.62, date=None)) is None
    assert si.group_key(_t("ML*X02/03", -25.62)) is None  # refund of a parcela
    assert si.group_key(_t("ML*X02/03", 25.62, credit=True)) is None
    assert si.label(_t("ML*X02/03", 25.62)) == "02/03" and si.label(_t("ML*X", 1.0)) is None


def test_same_purchase_requires_same_stem_date_and_count():
    sts = [
        _s(1, [_t("ML*X01/03", 25.62), _t("ML*X02/03", 25.62), _t("ML*Y02/03", 25.62)]),
        _s(2, [_t("ML*X03/03", 25.62), _t("ML*X03/03", 25.62, date="2026-10-09"), _t("ML*X03/04", 25.62)]),
    ]
    assert si.same_purchase(sts, (1, 0), (1, 1)) and si.same_purchase(sts, (1, 0), (2, 0))
    assert not si.same_purchase(sts, (1, 0), (1, 2))  # other descriptor
    assert not si.same_purchase(sts, (1, 0), (2, 1))  # other purchase date
    assert not si.same_purchase(sts, (1, 0), (2, 2))  # other plan length


def test_carry_over_fills_open_siblings_from_the_lowest_matched_parcela():
    sts = [
        _s(1, [_t("ML*X01/03", 25.62), _t("ML*X02/03", 25.62), _t("OTHER", 9.0)]),
        _s(2, [_t("ML*X03/03", 25.62), _t("LOC 01/03", 493.83, date="2026-11-06")]),
    ]
    out = si.carry_over(sts, [_m(7, 1, 1)])  # receipt sits on 02/03
    assert [(p["receipt_id"], p["statement_id"], p["transaction_index"], p["installment"], p["from_installment"]) for p in out] == [
        (7, 1, 0, "01/03", "02/03"),
        (7, 2, 0, "03/03", "02/03"),
    ]
    # nothing to carry when no parcela has a receipt, or all already have one
    assert si.carry_over(sts, []) == []
    assert si.carry_over(sts, [_m(7, 1, 0), _m(8, 1, 1), _m(9, 2, 0)]) == []


def test_carry_over_never_overwrites_skips_cancelled_and_carries_all_receipts():
    sts = [_s(1, [_t("ML*X01/03", 25.62), _t("ML*X02/03", 25.62), _t("ML*X03/03", 25.62)])]
    # 01/03 has two receipts (N:1); 02/03 has its own; 03/03 is open
    out = si.carry_over(sts, [_m(7, 1, 0), _m(8, 1, 0), _m(9, 1, 1)])
    assert [(p["receipt_id"], p["transaction_index"]) for p in out] == [(7, 2), (8, 2)]
    assert si.carry_over(sts, [_m(7, 1, 0)], skip={(1, 1)}) == [
        {"receipt_id": 7, "statement_id": 1, "transaction_index": 2, "from_statement_id": 1,
         "from_transaction_index": 0, "installment": "03/03", "from_installment": "01/03"}
    ]


def test_carried_matches_are_not_a_source():
    sts = [_s(1, [_t("ML*X01/03", 25.62), _t("ML*X02/03", 25.62), _t("ML*X03/03", 25.62)])]
    # only a carried copy exists (its source was unlinked) → nothing spreads
    assert si.carry_over(sts, [_m(7, 1, 1, kind="installment")]) == []
    ms = [_m(7, 1, 0), _m(7, 1, 1, kind="installment")]
    assert si.carried_from(sts, ms, (1, 1), 7) == {"statement_id": 1, "transaction_index": 0, "installment": "01/03"}
    assert si.carried_from(sts, ms, (1, 0), 7) is None


# ─── matching engine: the receipt is for the whole purchase ─────────────────


def test_engine_accepts_receipt_total_equal_to_installment_times_count():
    meta = {"vendor_name": "Localiza", "total_amount": 1481.49, "currency": "BRL", "date": "2026-11-06"}
    amount, date, _ = matching_engine._score_parts(meta, _t("LOCALIZAFAST3DS 01/03", 493.83, date="2026-11-06"))
    assert amount == 1.0 and date == 1.0
    # the per-installment reading still works, and a plain line is unchanged
    assert matching_engine._score_parts({**meta, "total_amount": 493.83}, _t("LOCALIZAFAST3DS 01/03", 493.83, date="2026-11-06"))[0] == 1.0
    assert matching_engine._score_parts(meta, _t("LOCALIZA", 493.83, date="2026-11-06"))[0] == 0.0


# ─── with a database ────────────────────────────────────────────────────────


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", tmp_path / "test.db")
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    from src.db import database

    database.init_db()
    return database


def _seed(db):
    s1 = db.save_statement("set.pdf", "set.pdf", [_t("ML*X01/03", 25.62), _t("ML*X02/03", 25.62), _t("PADARIA", 9.0)])
    s2 = db.save_statement("out.pdf", "out.pdf", [_t("ML*X03/03", 25.62)])
    rid = db.save_receipt("nf.pdf", "", {"vendor_name": "RCH Sports", "total_amount": 76.86, "currency": "BRL", "date": "2026-09-09", "category": "office_supplies"}, None)
    return s1, s2, rid


def _lines(db):
    return sorted((m["statement_id"], m["transaction_index"], m["receipt_id"], m["match_kind"]) for m in db.get_all_matches())


def test_apply_carry_over_is_idempotent(env):
    s1, s2, rid = _seed(env)
    env.save_match(rid, s1, {}, None, match_kind="manual", transaction_index=0)
    assert len(si.apply_carry_over()) == 2 and si.apply_carry_over() == []
    assert _lines(env) == [(s1, 0, rid, "manual"), (s1, 1, rid, "installment"), (s2, 0, rid, "installment")]
    assert si.clear_carried() == 2 and _lines(env) == [(s1, 0, rid, "manual")]


def test_manual_match_carries_and_unlink_takes_the_copies_with_it(env):
    from fastapi.testclient import TestClient

    from src.main import app

    s1, s2, rid = _seed(env)
    other = env.save_receipt("pao.jpg", "", {"vendor_name": "Padaria", "total_amount": 9.0}, None)
    c = TestClient(app)
    r = c.post("/api/matches", json={"receipt_id": rid, "statement_id": s1, "transaction_index": 0})
    assert r.status_code == 200 and r.json()["installments_carried"] == 2
    assert _lines(env) == [(s1, 0, rid, "manual"), (s1, 1, rid, "installment"), (s2, 0, rid, "installment")]

    # the board's view: parcela label on each line, and where a copy came from
    txns = c.get(f"/api/statements/{s2}/transactions").json()["transactions"]
    assert txns[0]["installment"] == "03/03"
    assert txns[0]["matches"][0]["kind"] == "installment"
    assert txns[0]["matches"][0]["carried_from"] == {"statement_id": s1, "transaction_index": 0, "installment": "01/03"}
    assert c.get(f"/api/statements/{s1}/transactions").json()["transactions"][2]["installment"] is None

    # the 1:1 rule still holds outside the purchase
    assert c.post("/api/matches", json={"receipt_id": rid, "statement_id": s1, "transaction_index": 2}).status_code == 409
    assert c.post("/api/matches", json={"receipt_id": rid, "statement_id": s1, "transaction_index": 0}).status_code == 409
    assert c.post("/api/matches", json={"receipt_id": other, "statement_id": s1, "transaction_index": 2}).status_code == 200

    # unlinking one carried copy removes only that copy
    copy_id = next(m["id"] for m in env.get_all_matches() if m["statement_id"] == s2)
    assert c.delete(f"/api/matches/{copy_id}").status_code == 204
    assert (s2, 0, rid, "installment") not in _lines(env) and env.get_receipt_by_id(rid)["match_status"] == "matched"

    # unlinking the real match removes what was carried from it
    real_id = next(m["id"] for m in env.get_all_matches() if m["match_kind"] == "manual" and m["receipt_id"] == rid)
    assert c.delete(f"/api/matches/{real_id}").status_code == 204
    assert [x for x in _lines(env) if x[2] == rid] == []
    assert env.get_receipt_by_id(rid)["match_status"] == "pending"


def test_a_receipt_can_be_dragged_onto_a_sibling_parcela(env):
    from fastapi.testclient import TestClient

    from src.main import app

    s1, s2, rid = _seed(env)
    c = TestClient(app)
    c.post("/api/matches", json={"receipt_id": rid, "statement_id": s1, "transaction_index": 0})
    copy_id = next(m["id"] for m in env.get_all_matches() if m["statement_id"] == s2)
    c.delete(f"/api/matches/{copy_id}")
    # same purchase → allowed even though the receipt is matched elsewhere
    assert c.post("/api/matches", json={"receipt_id": rid, "statement_id": s2, "transaction_index": 0}).status_code == 200
    assert (s2, 0, rid, "manual") in _lines(env)


def test_auto_match_recomputes_carried_matches(env):
    from fastapi.testclient import TestClient

    from src.main import app

    s1, s2, rid = _seed(env)
    c = TestClient(app)
    # the engine pairs the receipt (76.86 = 3 × 25.62) with one parcela…
    r = c.post("/api/match").json()
    assert r["success"] and r["total_matched"] == 1 and r["installments_carried"] == 2
    kinds = sorted(m["match_kind"] for m in env.get_all_matches())
    assert kinds == ["auto", "installment", "installment"]
    # …and running it again neither duplicates nor loses the copies
    r = c.post("/api/match").json()
    assert r["installments_carried"] == 2 and len(env.get_all_matches()) == 3
    assert env.get_receipt_by_id(rid)["match_status"] == "matched"


def test_report_marks_the_parcela_and_shows_the_receipt_on_each_bill(env):
    s1, s2, rid = _seed(env)
    env.save_match(rid, s1, {}, None, match_kind="manual", transaction_index=0)
    si.apply_carry_over()
    later = erp._assemble(s2)
    row = later["rows"][0]
    assert row["matched"] is True and row["receipt_ids"] == [rid]
    assert row["detalhe"].endswith("(parcela 03/03)")
    assert len(later["receipts"]) == 1  # the purchase's receipt, as proof on this bill too
    assert "(parcela 01/03)" in erp._assemble(s1)["rows"][0]["detalhe"]


def test_parcela_suffix_is_not_repeated():
    assert erp._with_installment("MATERIAL", "02/03") == "MATERIAL (parcela 02/03)"
    assert erp._with_installment("MERCADOLIVRE*RCHSP02/03", "02/03") == "MERCADOLIVRE*RCHSP02/03"
    assert erp._with_installment("TENIS (parcela 2/3)", "02/03") == "TENIS (parcela 2/3)"
    assert erp._with_installment("UBER", None) == "UBER"
    assert erp._with_installment("ITEM 12/03", "02/03") == "ITEM 12/03 (parcela 02/03)"  # 12/03 is not 2/3


# ─── two purchases sharing stem, date and plan length ───────────────────────


@pytest.mark.xfail(strict=True, reason="group key has no amount: same-day purchases at one store merge")
def test_same_day_purchases_at_one_store_are_separate_groups():
    # Two 3x purchases at one store on one day: 25,62 and 40,00 a month.
    sts = [
        _s(1, [_t("ML*X01/03", 25.62), _t("ML*X01/03", 40.00)]),
        _s(2, [_t("ML*X02/03", 25.62), _t("ML*X02/03", 40.00)]),
    ]
    assert si.same_purchase(sts, (1, 0), (2, 0))
    assert not si.same_purchase(sts, (1, 0), (1, 1))
    assert not si.same_purchase(sts, (1, 0), (2, 1))
    # The 25,62 purchase's receipt is carried to its own parcela only.
    out = si.carry_over(sts, [_m(7, 1, 0)])
    assert [(p["receipt_id"], p["statement_id"], p["transaction_index"]) for p in out] == [(7, 2, 0)]


def test_rounding_cents_on_the_first_parcela_keep_one_group():
    # 100,00 in 3x: the bank puts the extra cent on the first parcela.
    sts = [_s(1, [_t("ML*X01/03", 33.34), _t("ML*X02/03", 33.33), _t("ML*X03/03", 33.33)])]
    assert si.same_purchase(sts, (1, 0), (1, 1)) and si.same_purchase(sts, (1, 0), (1, 2))
