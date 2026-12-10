"""Readable names for truncated statement descriptors.

Card statements squash and cut merchant names ("FELEMPREEND-CTTOSC",
"HILTON GARDE-CT N REBO"). An alias gives such a descriptor a readable name
once; every later line carrying the same descriptor shows it, and the
matching engine scores receipts against it as well as the raw text.

Keyed by the descriptor itself, not by statement line: installment suffix
dropped, case folded, everything but letters and digits removed, so
"FEL EMPREEND-CT TOS C" and "FELEMPREEND-CTTOSC" share one entry.

Two sources:

- ``manual``  typed by the user. Locked: learning never replaces it.
- ``receipt`` learned from the vendor name of a receipt matched to a line
  whose descriptor looks squashed (`looks_squashed`). Only those are learned:
  a generic descriptor ("MP *CLIENTES") stands for many merchants, so one
  receipt's vendor would mislabel the rest. Unlinking the match that taught
  an alias forgets it, and so does deleting its receipt or statement
  (`prune_learned`).

Clearing an alias leaves a ``cleared`` marker with no name: learning skips
that descriptor until the user types a name for it.

Stored in data/vendor_aliases.json. No file means no aliases and unchanged
behaviour everywhere.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Iterable, Optional

from ..config import settings
from . import statement_installments
from .json_store import locked, write_json

logger = logging.getLogger(__name__)

MANUAL = "manual"
LEARNED = "receipt"
CLEARED = "cleared"
MAX_ALIAS_LEN = 80

_NON_ALNUM = re.compile(r"[^0-9A-Za-zÀ-ÿ]+")
_WS = re.compile(r"\s+")
# One all-caps run with no separators: "LAMPIAOBAREPETISCAR".
_SQUASHED_TOKEN = re.compile(r"^[A-Z0-9']{12,}$")
# The issuer overlays "-CT" on the merchant name after its 12th character,
# losing what was underneath: "CHARLIE CHAP-CT DRINK'".
_CUT_MARK = "-CT"


def _path() -> Path:
    return settings.data_dir / "vendor_aliases.json"


def _read() -> dict:
    p = _path()
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError) as e:
        logger.warning("vendor_aliases.json unreadable (%s)", e)
        return {}


def _stem(description: Optional[str]) -> str:
    parsed = statement_installments.parse(description)
    return parsed[0] if parsed else _WS.sub(" ", description or "").strip()


def key_for(description: Optional[str]) -> str:
    """Identity of a descriptor: "FELEMPREENDCTTOSC" for both
    "FELEMPREEND-CTTOSC" and "FEL EMPREEND-CT TOS C 02/03"."""
    return _NON_ALNUM.sub("", _stem(description)).upper()


def looks_truncated(description: Optional[str]) -> bool:
    """True when the issuer cut the merchant name: part of it is gone, so
    the line is worth asking the user about."""
    return _CUT_MARK in _stem(description)


def looks_squashed(description: Optional[str]) -> bool:
    """True when the descriptor is cut or run together: it names one
    merchant but won't compare well with a receipt's vendor, so a matched
    receipt may teach it a name. Wider than `looks_truncated`; a
    run-together name is usually still readable and is not asked about."""
    stem = _stem(description)
    return looks_truncated(description) or bool(_SQUASHED_TOKEN.match(stem))


def _clean(alias: Optional[str]) -> str:
    return _WS.sub(" ", str(alias or "")).strip()[:MAX_ALIAS_LEN]


def get_map() -> dict[str, str]:
    """{descriptor key: alias} for every stored alias."""
    out = {}
    for k, v in _read().items():
        alias = _clean(v.get("alias")) if isinstance(v, dict) else ""
        if alias:
            out[k] = alias
    return out


def alias_for(description: Optional[str], aliases: Optional[dict] = None) -> Optional[str]:
    aliases = get_map() if aliases is None else aliases
    return aliases.get(key_for(description)) or None


def list_aliases() -> list[dict]:
    rows = []
    for k, v in _read().items():
        if not isinstance(v, dict) or not _clean(v.get("alias")):
            continue
        rows.append(
            {
                "key": k,
                "descriptor": v.get("descriptor") or k,
                "alias": _clean(v.get("alias")),
                "source": v.get("source") or MANUAL,
                "locked": (v.get("source") or MANUAL) == MANUAL,
            }
        )
    rows.sort(key=lambda r: r["alias"].lower())
    return rows


@locked(_path)
def set_alias(description: str, alias: Optional[str]) -> Optional[str]:
    """Save a user-typed alias for a descriptor (blank clears it). Returns
    the stored alias, or None when cleared. Clearing keeps a nameless
    `cleared` marker so the name isn't learned back."""
    key = key_for(description)
    if not key:
        raise ValueError("descriptor is empty")
    data = _read()
    text = _clean(alias)
    if text:
        data[key] = {"alias": text, "descriptor": _stem(description), "source": MANUAL}
    elif key not in data:
        return None
    else:
        data[key] = {"alias": "", "descriptor": _stem(description), "source": CLEARED}
    write_json(_path(), data)
    return text or None


def _vendor_of(match: dict) -> str:
    meta = match.get("receipt_metadata")
    if isinstance(meta, str):
        try:
            meta = json.loads(meta or "{}")
        except json.JSONDecodeError:
            meta = {}
    return _clean((meta or {}).get("vendor_name"))


def _line(statements_by_id: dict, match: dict) -> Optional[dict]:
    s = statements_by_id.get(match.get("statement_id"))
    idx = match.get("transaction_index")
    txns = (s or {}).get("transactions") or []
    if idx is None or not (0 <= idx < len(txns)):
        return None
    return txns[idx]


@locked(_path)
def learn_from_matches(statements: Iterable[dict], matches: Iterable[dict]) -> list[str]:
    """Give every squashed, still unnamed descriptor the vendor name of the
    receipt matched to it. Existing aliases (manual or learned) are kept.
    Returns the keys that gained an alias."""
    by_id = {s["id"]: s for s in statements}
    data = _read()
    learned: list[str] = []
    # Oldest match first so the result doesn't depend on query order.
    for m in sorted(matches, key=lambda m: m.get("id") or 0):
        if m.get("match_kind") == statement_installments.KIND:
            continue  # a carried copy of a match already seen
        txn = _line(by_id, m)
        desc = (txn or {}).get("description")
        if not txn or not looks_squashed(desc):
            continue
        key = key_for(desc)
        vendor = _vendor_of(m)
        if not key or key in data or not vendor or key_for(vendor) == key:
            continue
        data[key] = {
            "alias": vendor,
            "descriptor": _stem(desc),
            "source": LEARNED,
            "receipt_id": m.get("receipt_id"),
        }
        learned.append(key)
    if learned:
        write_json(_path(), data)
    return learned


@locked(_path)
def forget_learned(statements: Iterable[dict], match: dict) -> bool:
    """Drop the alias this match taught (a wrong pairing shouldn't keep
    naming the vendor). Manual aliases are never touched."""
    txn = _line({s["id"]: s for s in statements}, match)
    key = key_for((txn or {}).get("description"))
    data = _read()
    entry = data.get(key)
    if (
        not isinstance(entry, dict)
        or entry.get("source") != LEARNED
        or entry.get("receipt_id") != match.get("receipt_id")
    ):
        return False
    del data[key]
    write_json(_path(), data)
    return True


def learn_current() -> list[str]:
    """`learn_from_matches` over everything currently in the database."""
    from ..db import database as db

    return learn_from_matches(db.get_all_statements(), db.get_all_matches())


@locked(_path)
def _drop_unheld(statements: Iterable[dict], matches: Iterable[dict]) -> list[str]:
    """Drop learned aliases whose receipt no longer has a real match on a
    line with that descriptor. Returns the keys dropped."""
    by_id = {s["id"]: s for s in statements}
    held = set()
    for m in matches:
        if m.get("match_kind") == statement_installments.KIND:
            continue
        txn = _line(by_id, m)
        if txn:
            held.add((key_for(txn.get("description")), m.get("receipt_id")))
    data = _read()
    gone = [
        k
        for k, v in data.items()
        if isinstance(v, dict) and v.get("source") == LEARNED and (k, v.get("receipt_id")) not in held
    ]
    for k in gone:
        del data[k]
    if gone:
        write_json(_path(), data)
    return gone


def prune_learned() -> list[str]:
    """After a receipt or statement is deleted: forget the learned aliases
    it was holding up, then learn again from what is still matched (another
    receipt on the same descriptor may name it). Returns the keys dropped."""
    from ..db import database as db

    statements, matches = db.get_all_statements(), db.get_all_matches()
    gone = _drop_unheld(statements, matches)
    if gone:
        learn_from_matches(statements, matches)
    return gone
