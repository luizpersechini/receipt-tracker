"""IOF on a corporate PDF split per cardholder.

Upload splits a multi-cardholder PDF into one statement per cardholder, all
pointing at the same file. Each cardholder's report must carry that card's
own "Repasse de IOF", not the first one found in the shared file.

Layout assumption: each card's "Lançamentos internacionais" block ends with
its own "Total transações inter. em R$ / Repasse de IOF em R$" pair, as in
the single-card statements the IOF regex was written for.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from src.config import settings

fitz = pytest.importorskip("fitz", reason="PyMuPDF not installed")


def _write_pdf(path: Path, lines: list[str]) -> None:
    doc = fitz.open()
    page = doc.new_page(width=400, height=12 + 14 * len(lines))
    y = 20
    for line in lines:
        page.insert_text((30, y), line, fontsize=10)
        y += 14
    doc.save(str(path))
    doc.close()


def _intl_block(merchant: str, brl: str, usd: str, iof: str) -> list[str]:
    return [
        "Lançamentos internacionais",
        "DATA",
        "ESTABELECIMENTO",
        "VALOR EM US$",
        "20/08",
        merchant,
        brl,
        "USD",
        usd,
        "Dólar de Conversão R$ 5,50",
        "Total transações inter. em R$",
        brl,
        "Repasse de IOF em R$",
        iof,
    ]


CORP_LINES = [
    "Postagem: 05/09/2026",
    "Lançamentos: compras e saques",
    "TONY LIMA (final 9218)",
    "DATA",
    "ESTABELECIMENTO",
    "VALOR EM R$",
    "26/08",
    "CURB PHL TAXI",
    "223,67",
    *_intl_block("UBER TRIP", "110,00", "20,00", "3,85"),
    "Lançamentos no cartão (final 9218)",
    "337,52",
    "LUIZ PERSECHINI (final 2928)",
    "DATA",
    "ESTABELECIMENTO",
    "VALOR EM R$",
    "13/08",
    "RIO DESIGN HOTEL",
    "1.664,80",
    *_intl_block("ANTHROPIC.COM", "550,00", "100,00", "19,25"),
    "Lançamentos no cartão (final 2928)",
    "2.234,05",
    "ANA SOUZA (final 1111)",
    "DATA",
    "ESTABELECIMENTO",
    "VALOR EM R$",
    "02/08",
    "PADARIA REAL",
    "45,00",
    "Lançamentos no cartão (final 1111)",
    "45,00",
]


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", tmp_path / "test.db")
    monkeypatch.setattr(settings, "data_dir", tmp_path / "data")
    monkeypatch.setattr(settings, "receipts_dir", tmp_path / "receipts")
    (tmp_path / "data").mkdir()
    (tmp_path / "receipts").mkdir()
    from src.db import database

    database.init_db()
    return tmp_path, database


def _split(db, pdf: Path) -> dict[str, int]:
    """Save one statement per cardholder on the shared file, as upload does."""
    rows = {
        "TONY LIMA": [
            {"date": "2026-08-26", "description": "CURB PHL TAXI", "amount": 223.67},
            {"date": "2026-08-20", "description": "UBER TRIP", "amount": 110.00},
        ],
        "LUIZ PERSECHINI": [
            {"date": "2026-08-13", "description": "RIO DESIGN HOTEL", "amount": 1664.80},
            {"date": "2026-08-20", "description": "ANTHROPIC.COM", "amount": 550.00},
        ],
        "ANA SOUZA": [
            {"date": "2026-08-02", "description": "PADARIA REAL", "amount": 45.00},
        ],
    }
    out = {}
    for holder, txns in rows.items():
        tagged = [{**t, "cardholder": holder} for t in txns]
        out[holder] = db.save_statement(f"corp.pdf · {holder}", str(pdf), tagged)
    return out


def test_each_cardholder_report_carries_its_own_iof(env):
    tmp_path, db = env
    from src.services import expense_report_pdf as erp

    pdf = tmp_path / "corp.pdf"
    _write_pdf(pdf, CORP_LINES)
    ids = _split(db, pdf)

    assert erp._assemble(ids["TONY LIMA"])["iof"] == pytest.approx(3.85)
    assert erp._assemble(ids["LUIZ PERSECHINI"])["iof"] == pytest.approx(19.25)


def test_cardholder_without_international_charges_gets_no_iof(env):
    tmp_path, db = env
    from src.services import expense_report_pdf as erp

    pdf = tmp_path / "corp.pdf"
    _write_pdf(pdf, CORP_LINES)
    ids = _split(db, pdf)

    assert erp._assemble(ids["ANA SOUZA"])["iof"] is None


def test_split_reports_never_add_up_to_more_iof_than_the_bill(env):
    tmp_path, db = env
    from src.services import expense_report_pdf as erp

    pdf = tmp_path / "corp.pdf"
    _write_pdf(pdf, CORP_LINES)
    ids = _split(db, pdf)

    total = sum(erp._assemble(sid)["iof"] or 0 for sid in ids.values())
    assert total == pytest.approx(3.85 + 19.25)


def test_single_card_statement_keeps_its_iof(env):
    """Guard: an unsplit statement (no cardholder tags) still reads the
    file's IOF as today."""
    tmp_path, db = env
    from src.services import expense_report_pdf as erp

    pdf = tmp_path / "single.pdf"
    _write_pdf(
        pdf,
        [
            "Postagem: 05/09/2026",
            "Lançamentos: compras e saques",
            "DATA",
            "ESTABELECIMENTO",
            "VALOR EM R$",
            "13/08",
            "RIO DESIGN HOTEL",
            "1.664,80",
            *_intl_block("ANTHROPIC.COM", "550,00", "100,00", "19,25"),
        ],
    )
    sid = db.save_statement(
        "single.pdf",
        str(pdf),
        [
            {"date": "2026-08-13", "description": "RIO DESIGN HOTEL", "amount": 1664.80},
            {"date": "2026-08-20", "description": "ANTHROPIC.COM", "amount": 550.00},
        ],
    )
    assert erp._assemble(sid)["iof"] == pytest.approx(19.25)
