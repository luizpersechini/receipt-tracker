"""Conta Contábil: chart of accounts, kind → account mapping, per-line
override, and how report rows resolve their account."""

from __future__ import annotations

import json

import pytest

from src.config import settings
from src.services import expense_report_pdf as erp
from src.services import report_profile as rp
from src.services import statement_contas

CHART = [
    {"codigo": "4141602", "nome": "Combustiveis-gasolina"},
    {"codigo": "4112002", "nome": "Passagens Aéreas (Viagens)"},
    {"codigo": "4112003", "nome": "Desp de Viag Aluguel de Veiculos"},
    {"codigo": "4112005", "nome": "Traslados (Viagens)"},
    {"codigo": "4112006", "nome": "Hospedagens (Viagens)"},
    {"codigo": "4170105", "nome": "Conducao Taxis"},
    {"codigo": "4170117", "nome": "Generos alimenticios"},
]
MAP = {
    "meals": "4170117",
    "transportation": "4170105",
    "fuel": "4141602",
    "lodging": "4112006",
    "travel": "4112002",
    "car_rental": "4112003",
}


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", tmp_path / "test.db")
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    from src.db import database

    database.init_db()
    return database


def _configure():
    rp.save_profile({"conta_contabil": "4170139", "contas": CHART, "conta_por_tipo": MAP})


# ─── kind + resolution ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "category,label,expected",
    [
        ("meals", "IFD*SABOREANDO", "meals"),
        ("transportation", "UBER *TRIP", "transportation"),
        ("fuel", "POSTO SHELL", "fuel"),
        ("lodging", "HILTON", "lodging"),
        ("travel", "LATAM AIR", "travel"),
        ("office_supplies", "KALUNGA", "office_supplies"),
        # car rental is recognised from the vendor, whatever the category
        ("transportation", "LOCALIZA RENT A CAR", "car_rental"),
        ("travel", "Movida Aluguel", "car_rental"),
        ("other", "HERTZ BH", "car_rental"),
        ("other", "DAVIS BAR", "other"),  # "avis" inside a word is not Avis
        ("nonsense", "X", "other"),
        (None, None, "other"),
    ],
)
def test_account_kind(category, label, expected):
    assert rp.account_kind(category, label) == expected


def test_account_for_precedence():
    prof = {"conta_contabil": "4170139", "conta_por_tipo": {"meals": "4170117"}}
    assert rp.account_for(prof, "meals", " 4112001 ") == "4112001"  # override wins
    assert rp.account_for(prof, "meals") == "4170117"  # kind mapping
    assert rp.account_for(prof, "fuel") == "4170139"  # unmapped kind → default
    assert rp.account_for(prof, None) == "4170139"
    assert rp.account_for({}, "meals") == ""


def test_clean_chart_and_kind_map():
    chart = rp.clean_chart(
        [
            {"codigo": " 4170105 ", "nome": " Conducao Taxis "},
            {"codigo": "4170105", "nome": "duplicate"},
            {"codigo": "", "nome": "no code"},
            {"nome": "missing"},
            "garbage",
            {"codigo": 4170117},
        ]
    )
    assert chart == [{"codigo": "4170105", "nome": "Conducao Taxis"}, {"codigo": "4170117", "nome": ""}]
    assert rp.clean_chart("nope") == [] and rp.clean_chart(None) == []
    assert rp.clean_kind_map({"meals": " 4170117 ", "fuel": "", "bogus": "1", "other": None}) == {"meals": "4170117"}
    assert rp.clean_kind_map([1, 2]) == {}


# ─── profile storage + migration ────────────────────────────────────────────


def test_profile_defaults_and_roundtrip(env):
    p = rp.load_profile()
    assert p["contas"] == [] and p["conta_por_tipo"] == {} and p["conta_contabil"] == ""
    _configure()
    p = rp.load_profile()
    assert p["contas"] == CHART and p["conta_por_tipo"] == MAP
    # saving another field leaves the chart alone; a new map replaces the old
    rp.save_profile({"nome": "Luiz"})
    assert rp.load_profile()["contas"] == CHART
    rp.save_profile({"conta_por_tipo": {"meals": "4112001"}})
    assert rp.load_profile()["conta_por_tipo"] == {"meals": "4112001"}
    stored = json.loads((settings.data_dir / "report_profile.json").read_text())
    assert "conta_alimentacao" not in stored and stored["contas"] == CHART


def test_legacy_column_accounts_become_kind_accounts(env):
    path = settings.data_dir / "report_profile.json"
    path.write_text(
        json.dumps(
            {
                "conta_contabil": "4170139",
                "conta_alimentacao": "4170117",
                "conta_taxi": "4170105",  # oldest shape, fed the abastecimento column
                "conta_hospedagem": "4170139",  # same as the default → not pinned
                "conta_outros": "",
            }
        )
    )
    p = rp.load_profile()
    assert p["conta_por_tipo"] == {"meals": "4170117", "fuel": "4170105", "transportation": "4170105"}
    assert "conta_alimentacao" not in p and "conta_taxi" not in p
    # once saved in the new shape the legacy keys stop being read
    rp.save_profile({"conta_por_tipo": {}})
    assert rp.load_profile()["conta_por_tipo"] == {}


def test_unreadable_profile_falls_back(env):
    (settings.data_dir / "report_profile.json").write_text("{broken")
    p = rp.load_profile()
    assert p["contas"] == [] and p["conta_por_tipo"] == {}


def test_per_user_profiles_never_carry_the_chart(env):
    # the roster builds on DEFAULT_PROFILE; accounts are company-wide
    assert "contas" not in rp.DEFAULT_PROFILE and "conta_por_tipo" not in rp.DEFAULT_PROFILE
    assert all(isinstance(v, str) for v in rp.DEFAULT_PROFILE.values())


# ─── per-line override store ────────────────────────────────────────────────


def test_statement_contas_store(env):
    statement_contas.set_conta(7, 2, " 4112005 ")
    statement_contas.set_conta(7, 5, "4112001")
    assert statement_contas.get_contas(7) == {2: "4112005", 5: "4112001"}
    assert statement_contas.get_conta(7, 2) == "4112005" and statement_contas.get_conta(7, 9) is None
    statement_contas.set_conta(7, 2, "")  # blank clears
    assert statement_contas.get_contas(7) == {5: "4112001"}
    statement_contas.remap_statement(7, {5: 1})  # reparse moved the row
    assert statement_contas.get_contas(7) == {1: "4112001"}
    statement_contas.clear_statement(7)
    assert statement_contas.get_contas(7) == {}


# ─── report rows ────────────────────────────────────────────────────────────


def _txn(desc, amount, category, date="2026-10-20"):
    return {"date": date, "description": desc, "amount": amount, "category": category, "raw_data": {}}


def _statement(db):
    return db.save_statement(
        "fatura.pdf",
        "fatura.pdf",
        [
            _txn("IFD*RESTAURANTE", 80.0, "meals"),
            _txn("UBER *TRIP", 30.0, "transportation"),
            _txn("POSTO SHELL", 200.0, "fuel"),
            _txn("HILTON GARDEN", 900.0, "lodging"),
            _txn("LATAM AIRLINES", 1500.0, "travel"),
            _txn("LOCALIZA RENT A CAR", 400.0, "transportation"),
            _txn("KALUNGA", 50.0, "office_supplies"),
            _txn("IOF COMPRA INTERNACIONAL", 5.0, "other"),
        ],
    )


def test_report_rows_take_the_account_of_their_kind(env):
    _configure()
    sid = _statement(env)
    view = erp.report_rows_view(sid)
    by = {r["detalhe"]: r for r in view["rows"]}
    got = {r["kind"]: r["conta"] for r in view["rows"]}
    assert got["meals"] == "4170117"
    assert got["transportation"] == "4170105"
    assert got["fuel"] == "4141602"
    assert got["lodging"] == "4112006"
    assert got["travel"] == "4112002"
    assert got["car_rental"] == "4112003"
    assert got["office_supplies"] == "4170139"  # unmapped → default
    assert view["accounts"] == CHART and view["iof_conta"] == "4170139"
    assert all(r["conta_override"] == "" and r["conta"] == r["conta_auto"] for r in view["rows"])
    # taxi and fuel share a form column but not an account
    assert by["UBER"]["col"] == by["ABASTECIMENTO"]["col"] and by["UBER"]["conta"] != by["ABASTECIMENTO"]["conta"]


def test_per_line_override_wins_and_clears(env):
    _configure()
    sid = _statement(env)
    statement_contas.set_conta(sid, 1, "4112005")  # this Uber is a trip transfer
    row = next(r for r in erp.report_rows_view(sid)["rows"] if r["index"] == 1)
    assert (row["conta"], row["conta_auto"], row["conta_override"]) == ("4112005", "4170105", "4112005")
    statement_contas.set_conta(sid, 1, None)
    row = next(r for r in erp.report_rows_view(sid)["rows"] if r["index"] == 1)
    assert row["conta"] == "4170105" and row["conta_override"] == ""


def test_matched_row_uses_the_receipt_category_for_its_kind(env):
    _configure()
    sid = env.save_statement("f.pdf", "f.pdf", [_txn("PAG*LOJA", 60.0, "other")])
    rid = env.save_receipt("r.jpg", "", {"vendor_name": "Rei do Mate", "category": "meals", "total_amount": 60.0}, "x")
    env.save_match(rid, sid, _txn("PAG*LOJA", 60.0, "other"), 0.9, match_kind="manual", transaction_index=0)
    assert erp.report_rows_view(sid)["rows"][0]["conta"] == "4170117"


def test_front_page_prints_each_rows_account(env):
    _configure()
    sid = _statement(env)
    statement_contas.set_conta(sid, 0, "4112001")
    data = erp._assemble(sid)
    html = erp._front_page_html(data, erp._with_global_accounts(rp.load_profile()))
    for code in ("4112001", "4170105", "4141602", "4112006", "4112002", "4112003", "4170139"):
        assert f'<td class="ct">{code}</td>' in html
    assert '<td class="ct">4170117</td>' not in html  # the only meal row was overridden


def test_no_chart_configured_keeps_the_single_default(env):
    rp.save_profile({"conta_contabil": "4170139"})
    sid = _statement(env)
    assert {r["conta"] for r in erp.report_rows_view(sid)["rows"]} == {"4170139"}


def test_reimbursement_rows_use_the_kind_mapping(env):
    _configure()
    receipts = [
        {"filepath": "", "description": None, "metadata": json.dumps({"vendor_name": "Raylander", "category": "transportation", "total_amount": 200.0, "currency": "BRL", "date": "2026-10-16"})},
        {"filepath": "", "description": None, "metadata": json.dumps({"vendor_name": "Padaria", "category": "meals", "total_amount": 20.0, "currency": "BRL", "date": "2026-10-16"})},
    ]
    data = erp._assemble_reimbursement(receipts)
    prof = erp._with_global_accounts(rp.load_profile())
    assert [erp._row_conta(r, prof) for r in data["rows"]] == ["4170105", "4170117"]


def test_xlsx_carries_row_and_iof_accounts(env):
    from io import BytesIO

    from openpyxl import load_workbook

    from src.services import expense_report_xlsx

    _configure()
    sid = _statement(env)
    ws = load_workbook(BytesIO(expense_report_xlsx.build_statement_xlsx(sid))).active
    codes = {str(c.value) for row in ws.iter_rows(min_col=3, max_col=3) for c in row if c.value}
    assert {"4170117", "4170105", "4141602", "4112006", "4112002", "4112003"} <= codes


# ─── endpoints ──────────────────────────────────────────────────────────────


def test_endpoints(env):
    from fastapi.testclient import TestClient

    from src.main import app

    c = TestClient(app)
    r = c.put("/api/report-profile", json={"conta_contabil": "4170139", "contas": CHART + [{"codigo": ""}], "conta_por_tipo": {**MAP, "bogus": "1"}})
    assert r.status_code == 200 and r.json()["contas"] == CHART and r.json()["conta_por_tipo"] == MAP
    assert c.get("/api/report-profile").json()["conta_por_tipo"]["meals"] == "4170117"

    sid = _statement(env)
    r = c.put(f"/api/statements/{sid}/transactions/1/conta", json={"conta": " 4112005 "})
    assert r.status_code == 200 and r.json()["conta"] == "4112005"
    rows = c.get(f"/api/statements/{sid}/report-rows").json()
    assert next(x for x in rows["rows"] if x["index"] == 1)["conta"] == "4112005" and rows["accounts"] == CHART
    assert c.put(f"/api/statements/{sid}/transactions/1/conta", json={"conta": ""}).json()["conta"] == ""
    assert c.put(f"/api/statements/{sid}/transactions/99/conta", json={"conta": "1"}).status_code == 400
    assert c.put(f"/api/statements/{sid}/transactions/1/conta", json={"conta": "9" * 41}).status_code == 422

    # deleting the statement drops its account overrides too
    c.put(f"/api/statements/{sid}/transactions/1/conta", json={"conta": "4112005"})
    assert c.delete(f"/api/statements/{sid}").status_code == 200
    assert statement_contas.get_contas(sid) == {}
