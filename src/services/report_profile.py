"""Saved profile for the corporate-card expense report front page.

The Atlantic Nickel "Prestação de Contas" form has a bunch of fields that
aren't in the receipt/statement data — employee name, cost centre, bank
details, the form's document code, etc. They change rarely (per employee /
per company), so we persist them once in data/report_profile.json and reuse
them for every generated report.

Editable via GET/PUT /api/report-profile (a small settings modal on the
frontend), or by hand-editing the JSON.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any, Optional

from ..config import settings
from .json_store import locked, write_json

logger = logging.getLogger(__name__)


# Field set mirrors the front-page form. Values are plain strings; empty
# strings render as blank lines to be hand-filled after printing.
DEFAULT_PROFILE: dict[str, Any] = {
    # Header band
    "codigo": "MMB-F-REG-0101-001-00",  # the form's document code
    "company_name": "ATLANTIC NICKEL MINERACAO LTDA",
    "report_title": "Prestação de Contas - Cartão Corporativo",
    # Employee band
    "nome": "",
    "cost_center": "",  # C/C
    "centro_custo": "",  # "Centro de Custo+Uneg" default for each row (e.g. 20101/AA1)
    "num_cartao": "",  # Nº Cartão
    "motivo": "Despesas",  # Motivo do Gasto
    "local": "",
    "moeda": "R$",
    "conta_contabil": "",  # default GL account (rows whose kind has no account)
    "expense_kind": "cartao",  # "cartao" (Cartão Crédito) or "reembolso"
    # Bank / signature footer
    "favorecido": "",
    "banco": "",
    "agencia": "",
    "conta_corrente": "",
    "cpf_rg": "",
    "projeto": "",  # optional default for the Projeto column
}


# ─── Chart of accounts ("Conta Contábil") ───────────────────────────────────
#
# Two more profile keys, kept out of DEFAULT_PROFILE because they aren't
# strings and aren't per-cardholder:
#
#   contas          the company's chart: [{"codigo": "4170105", "nome": "Conducao Taxis"}]
#   conta_por_tipo  which account each kind of expense books to: {"meals": "4170117"}
#
# A report row's account is: its per-line override → the account mapped to
# its kind → `conta_contabil`. Kinds are the expense categories plus
# "car_rental", which is recognised from the vendor name.
ACCOUNT_KINDS: dict[str, str] = {
    "meals": "Alimentação",
    "transportation": "Táxi / Uber / transporte",
    "fuel": "Combustível",
    "lodging": "Hospedagem",
    "travel": "Passagens aéreas / viagem",
    "car_rental": "Aluguel de veículos",
    "office_supplies": "Material / software",
    "other": "Outros",
}

_CAR_RENTAL_RE = re.compile(
    r"\b(?:localiza|movida|unidas|hertz|avis|europcar|sixt|locadora)\b"
    r"|rent[\s-]?a[\s-]?car|aluguel de (?:ve[ií]culo|carro)",
    re.IGNORECASE,
)

# Legacy one-account-per-form-column keys → the kinds that column held.
_LEGACY_COLUMN_KINDS = {
    "conta_alimentacao": ("meals",),
    "conta_abastecimento": ("fuel", "transportation"),
    "conta_hospedagem": ("lodging",),
    "conta_outros": ("travel", "office_supplies", "other"),
}


def account_kind(category: Optional[str], label: Optional[str] = None) -> str:
    """The accounting kind of an expense: car rental when the vendor says so,
    else its category, else "other"."""
    if label and _CAR_RENTAL_RE.search(label):
        return "car_rental"
    cat = (category or "").strip().lower()
    return cat if cat in ACCOUNT_KINDS else "other"


def account_for(profile: dict, kind: Optional[str], override: Optional[str] = None) -> str:
    """Effective Conta Contábil: override → the kind's account → the default."""
    return (
        (override or "").strip()
        or (profile.get("conta_por_tipo") or {}).get(kind or "other")
        or profile.get("conta_contabil")
        or ""
    )


def clean_chart(value: Any) -> list[dict[str, str]]:
    """[{codigo, nome}] with blanks dropped and duplicate codes collapsed
    (first wins). Anything that isn't a list of objects becomes []."""
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in value if isinstance(value, list) else []:
        if not isinstance(item, dict):
            continue
        code = str(item.get("codigo") or "").strip()
        if not code or code in seen:
            continue
        seen.add(code)
        out.append({"codigo": code, "nome": str(item.get("nome") or "").strip()})
    return out


def clean_kind_map(value: Any) -> dict[str, str]:
    """{kind: codigo} limited to known kinds, blanks dropped."""
    out: dict[str, str] = {}
    for kind, code in (value if isinstance(value, dict) else {}).items():
        code = str(code or "").strip()
        if kind in ACCOUNT_KINDS and code:
            out[kind] = code
    return out


def _profile_path() -> Path:
    return settings.data_dir / "report_profile.json"


def load_profile() -> dict[str, Any]:
    """Return the saved profile merged over the defaults (so new fields
    added to DEFAULT_PROFILE always have a value)."""
    path = _profile_path()
    data: dict[str, Any] = {}
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as e:
            logger.warning("report_profile.json unreadable (%s) — using defaults", e)
            data = {}
    raw = data if isinstance(data, dict) else {}
    merged = {**DEFAULT_PROFILE, **{k: v for k, v in raw.items() if k in DEFAULT_PROFILE}}
    merged["contas"] = clean_chart(raw.get("contas"))
    merged["conta_por_tipo"] = (
        clean_kind_map(raw["conta_por_tipo"])
        if "conta_por_tipo" in raw
        else _kind_map_from_legacy(raw, merged.get("conta_contabil") or "")
    )
    return merged


def _kind_map_from_legacy(raw: dict[str, Any], default: str) -> dict[str, str]:
    """Carry over accounts saved under the old one-per-form-column keys.

    conta_alimentacao / conta_abastecimento / conta_hospedagem / conta_outros
    (and, older still, conta_combustivel / conta_taxi, which fed the
    abastecimento column) become the accounts of the kinds that column held.
    A column that just repeated the default is skipped, so it keeps following
    the default instead of being pinned to today's value. Runs only until the
    profile is saved once in the new shape."""
    legacy = {k: str(raw.get(k) or "").strip() for k in _LEGACY_COLUMN_KINDS}
    legacy["conta_abastecimento"] = (
        legacy["conta_abastecimento"]
        or str(raw.get("conta_combustivel") or "").strip()
        or str(raw.get("conta_taxi") or "").strip()
    )
    out: dict[str, str] = {}
    for key, kinds in _LEGACY_COLUMN_KINDS.items():
        code = legacy[key]
        if code and code != default:
            for kind in kinds:
                out[kind] = code
    return out


@locked(_profile_path)
def save_profile(patch: dict[str, Any]) -> dict[str, Any]:
    """Merge `patch` into the saved profile and persist. Unknown keys are
    ignored so a stray field from the client can't bloat the file."""
    current = load_profile()
    for k, v in (patch or {}).items():
        if k == "contas":
            current[k] = clean_chart(v)
        elif k == "conta_por_tipo":
            current[k] = clean_kind_map(v)
        elif k in DEFAULT_PROFILE:
            current[k] = "" if v is None else str(v)
    write_json(_profile_path(), current)
    return current
