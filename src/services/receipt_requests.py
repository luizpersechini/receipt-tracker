"""Receipts that someone else holds.

Some charges never produce a receipt for the cardholder: a driver paid by
card hands his receipt to the office. A rule names those lines by descriptor
pattern and says whom to ask. The app counts the open ones, writes the
request and opens it in the user's mail (Outlook on the web, or `mailto:`);
the user presses Send. Lines are then remembered as requested.

Rules and the requested ledger are user data in `data/receipt_requests.json`:

    {"rules": [{"id": "driver", "pattern": "*CLIENTES", "label": "João",
                "to": "someone@example.com", "to_name": "Ana",
                "signature": "Zé", "via": "outlook"}],
     "requested": {"22": {"8": "2026-12-08"}}}

No file, no rules: nothing happens.
"""

from __future__ import annotations

import fnmatch
import json
import logging
import re
from datetime import date
from pathlib import Path
from typing import Optional
from urllib.parse import quote, urlencode

from ..config import settings
from ..db import database as db
from . import vendor_aliases
from .json_store import locked, write_json

logger = logging.getLogger(__name__)

OUTLOOK_COMPOSE = "https://outlook.office.com/mail/deeplink/compose"
SUBJECT_MAX_DATES = 4


def _path() -> Path:
    return settings.data_dir / "receipt_requests.json"


def _read() -> dict:
    p = _path()
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError) as e:
        logger.warning("receipt_requests.json unreadable (%s)", e)
        return {}


def rules() -> list[dict]:
    """Usable rules: an id, a pattern and a recipient."""
    out = []
    for r in _read().get("rules") or []:
        if isinstance(r, dict) and r.get("id") and r.get("pattern") and r.get("to"):
            out.append(r)
    return out


def _fits(rule: dict, description: Optional[str]) -> bool:
    """Pattern and descriptor are compared with spacing and symbols removed,
    so "*CLIENTES" covers "EC*CLIENTES", "MP *CLIENTES" and
    "MERCADOLIVRE*CLIENTES" alike. `*` and `?` are wildcards."""
    pattern = re.sub(r"[^A-Z0-9*?]", "", str(rule["pattern"]).upper())
    key = vendor_aliases.key_for(description or "")
    return bool(key) and fnmatch.fnmatchcase(key, pattern)


def _amount(txn: dict) -> float:
    try:
        return float(txn.get("amount") or 0)
    except (TypeError, ValueError):
        return 0.0


def open_lines(rule: dict, statements: Optional[list] = None) -> list[dict]:
    """The rule's charges with no receipt, oldest first, each with the day it
    was requested (or None) and whether its reminder was dismissed."""
    data = _read()
    asked = data.get("requested") or {}
    hidden = data.get("dismissed") or {}
    out = []
    for st in statements if statements is not None else db.get_all_statements():
        if st.get("archived"):
            continue
        lines = [
            (i, t)
            for i, t in enumerate(st["transactions"])
            if _amount(t) > 0 and _fits(rule, t.get("description"))
        ]
        if not lines:
            continue
        matched = {m.get("transaction_index") for m in db.get_matches_for_statement(st["id"])}
        for i, t in lines:
            if i in matched:
                continue
            out.append(
                {
                    "statement_id": st["id"],
                    "index": i,
                    "date": str(t.get("date") or "")[:10],
                    "amount": _amount(t),
                    "description": t.get("description") or "",
                    "requested_on": (asked.get(str(st["id"])) or {}).get(str(i)),
                    "dismissed": bool((hidden.get(str(st["id"])) or {}).get(str(i))),
                }
            )
    out.sort(key=lambda x: (x["date"], x["statement_id"], x["index"]))
    return out


# ─── the message ────────────────────────────────────────────────────────────


def _br_date(iso: str, year: bool = True) -> str:
    try:
        d = date.fromisoformat(iso)
    except ValueError:
        return iso
    return d.strftime("%d/%m/%Y" if year else "%d/%m")


def _brl(value: float) -> str:
    s = f"{value:,.2f}".replace(",", "§").replace(".", ",").replace("§", ".")
    return f"R$ {s}"


def compose(rule: dict, lines: list[dict]) -> Optional[dict]:
    """{to, subject, body, url} asking for these lines' receipts, in
    Portuguese. `url` opens the message ready to send."""
    if not lines:
        return None
    label = rule.get("label") or "o fornecedor"
    n = len(lines)
    days = [_br_date(x["date"], year=False) for x in lines]
    if n > SUBJECT_MAX_DATES:
        when = f"{n} pagamentos"
    elif n > 1:
        when = ", ".join(days[:-1]) + " e " + days[-1]
    else:
        when = days[0]
    subject = f"Recibos {label} – {when}"
    intro = (
        f"Falta o recibo de 1 pagamento ao {label} no cartão:"
        if n == 1
        else f"Faltam os recibos de {n} pagamentos ao {label} no cartão:"
    )
    body = "\n".join(
        [
            f"Oi {rule['to_name']}," if rule.get("to_name") else "Olá,",
            "",
            intro,
            "",
            *[f"- {_br_date(x['date'])} – {_brl(x['amount'])}" for x in lines],
            "",
            "Consegue me enviar?",
            "",
            "Obrigado,",
            rule.get("signature") or "",
        ]
    ).rstrip()
    to = str(rule["to"]).strip()
    if rule.get("via") == "mailto":
        url = f"mailto:{quote(to)}?" + urlencode(
            {"subject": subject, "body": body}, quote_via=quote
        )
    else:
        url = f"{OUTLOOK_COMPOSE}?" + urlencode(
            {"to": to, "subject": subject, "body": body}, quote_via=quote
        )
    return {"to": to, "subject": subject, "body": body, "url": url}


def pending(statement_id: Optional[int] = None) -> list[dict]:
    """Per rule with open lines: the lines, the request for those not asked
    yet (`email`) and, once some were asked, a reminder for all still open
    (`reminder`). `dismissed` is true when every line was asked and its
    reminder dismissed; a new line brings the rule back. With
    `statement_id`, only that statement's lines."""
    statements = db.get_all_statements()
    out = []
    for rule in rules():
        lines = open_lines(rule, statements)
        if statement_id is not None:
            lines = [x for x in lines if x["statement_id"] == statement_id]
        if not lines:
            continue
        fresh = [x for x in lines if not x["requested_on"]]
        out.append(
            {
                "rule_id": rule["id"],
                "label": rule.get("label") or rule["id"],
                "to_name": rule.get("to_name") or rule["to"],
                "lines": lines,
                "email": compose(rule, fresh),
                "reminder": compose(rule, lines) if len(fresh) < len(lines) else None,
                "dismissed": all(x["dismissed"] for x in lines),
            }
        )
    return out


@locked(_path)
def mark_requested(lines: list[dict], when: Optional[str] = None) -> int:
    """Remember these (statement_id, index) lines as requested today."""
    when = when or date.today().isoformat()
    data = _read()
    asked = data.setdefault("requested", {})
    for x in lines:
        asked.setdefault(str(int(x["statement_id"])), {})[str(int(x["index"]))] = when
    write_json(_path(), data)
    return len(lines)


@locked(_path)
def remap_statement(statement_id: int, mapping: dict) -> None:
    """Move this statement's requested/dismissed marks with their rows after
    a reparse (old index -> new). Marks whose row is gone are dropped."""
    data = _read()
    sid = str(statement_id)
    changed = False
    for key in ("requested", "dismissed"):
        bucket = (data.get(key) or {}).get(sid)
        if not bucket:
            continue
        moved = {}
        for idx, when in bucket.items():
            try:
                old = int(idx)
            except (TypeError, ValueError):
                continue
            if old in mapping:
                moved[str(mapping[old])] = when
        if moved:
            data[key][sid] = moved
        else:
            data[key].pop(sid, None)
        changed = True
    if changed:
        write_json(_path(), data)


@locked(_path)
def dismiss(lines: list[dict], when: Optional[str] = None) -> int:
    """Stop reminding about these (statement_id, index) lines. They stay
    open; only the banner stops counting them."""
    when = when or date.today().isoformat()
    data = _read()
    hidden = data.setdefault("dismissed", {})
    for x in lines:
        hidden.setdefault(str(int(x["statement_id"])), {})[str(int(x["index"]))] = when
    write_json(_path(), data)
    return len(lines)
