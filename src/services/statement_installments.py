"""Installment purchases: one receipt serves every parcela.

A purchase paid in installments shows up as several statement lines, on the
same or on successive bills, each keeping the ORIGINAL purchase date and
the same descriptor with an `NN/MM` suffix:

    2026-09-09  MERCADOLIVRE*RCHSP01/03   25.62
    2026-09-09  MERCADOLIVRE*RCHSP02/03   25.62
    2026-09-09  MERCADOLIVRE*RCHSP03/03   25.62

There is one receipt for the whole purchase. Lines belong together when
they share the descriptor before the suffix, the purchase date and the
installment count (`group_key`), and their amounts agree to within the
rounding cents a bank puts on one parcela (`index`). Everywhere else a
receipt is matched to exactly one line; inside a group it may be matched
to every line.

Carry-over: once any line of a group has a receipt, the group's open lines
get the same receipt as a match of kind `installment` (`carry_over` computes
them, `apply_carry_over` saves them). Those rows are derived — Auto-match
wipes and recomputes them, and unlinking the receipt they came from removes
them too.

Computed on read from the statements' parsed transactions; no DB column.
"""

from __future__ import annotations

import re
from typing import Iterable, Optional

Key = tuple[int, int]  # (statement_id, transaction_index)
Bucket = tuple[str, str, int]  # (descriptor stem, purchase date, installments)
GroupKey = tuple[str, str, int, float]  # Bucket + the purchase's lowest parcela amount

KIND = "installment"
MAX_INSTALLMENTS = 48

_SUFFIX = re.compile(r"^(.*?)\s*(\d{1,2})\s*/\s*(\d{1,2})\s*$")
_WS = re.compile(r"\s+")


def parse(description: Optional[str]) -> Optional[tuple[str, int, int]]:
    """("MERCADOLIVRE*RCHSP", 3, 3) for "MERCADOLIVRE*RCHSP03/03"; None when
    the descriptor has no plausible `k/n` installment suffix."""
    m = _SUFFIX.match(description or "")
    if not m:
        return None
    stem = _WS.sub(" ", m.group(1)).strip().upper()
    k, n = int(m.group(2)), int(m.group(3))
    if not stem or not (1 <= k <= n and 2 <= n <= MAX_INSTALLMENTS):
        return None
    return stem, k, n


def _is_charge(txn: dict) -> bool:
    try:
        return float(txn.get("amount") or 0) > 0 and not (txn.get("raw_data") or {}).get("credit")
    except (TypeError, ValueError):
        return False


def group_key(txn: dict) -> Optional[Bucket]:
    """Descriptor, date and plan length of an installment charge; None for
    anything else (no suffix, no date, a credit). Purchases sharing these are
    told apart by amount in `index`."""
    parsed = parse(txn.get("description"))
    date = str(txn.get("date") or "")[:10]
    if not parsed or not date or not _is_charge(txn):
        return None
    return parsed[0], date, parsed[2]


def label(txn: dict) -> Optional[str]:
    """"02/03" for an installment line, else None."""
    parsed = parse(txn.get("description")) if group_key(txn) else None
    return f"{parsed[1]:02d}/{parsed[2]:02d}" if parsed else None


def index(statements: Iterable[dict]) -> dict[Key, GroupKey]:
    """(statement_id, transaction_index) → group key, for every installment line.

    Lines with one descriptor, date and plan length are one purchase when
    their amounts are within (n-1) cents of the purchase's lowest parcela:
    the remainder of an n-way split sits on one parcela. Two purchases of
    the same amount stay one group; nothing on the statement tells them
    apart."""
    lines: dict[Key, tuple[Bucket, float]] = {}
    for s in statements:
        for i, t in enumerate(s.get("transactions") or []):
            b = group_key(t)
            if b:
                lines[(s["id"], i)] = (b, round(float(t["amount"]), 2))
    base_of: dict[tuple[Bucket, float], float] = {}
    bases: dict[Bucket, list[float]] = {}
    for b, amount in sorted(set(lines.values())):
        known = bases.setdefault(b, [])
        if not known or amount - known[-1] > (b[2] - 1) * 0.01 + 0.005:
            known.append(amount)
        base_of[(b, amount)] = known[-1]
    return {k: (*b, base_of[(b, amount)]) for k, (b, amount) in lines.items()}


def same_purchase(statements: Iterable[dict], a: Key, b: Key) -> bool:
    idx = index(statements)
    return a in idx and idx.get(a) == idx.get(b)


def carry_over(
    statements: list[dict], matches: Iterable[dict], skip: Iterable[Key] = ()
) -> list[dict]:
    """Matches to add so every open line of an installment purchase shows the
    receipt(s) one of its sibling lines already has.

    The source is the sibling with the lowest installment number that holds a
    real (non-carried) match; all of its receipts are carried. Lines that
    already have any match are left alone, as are lines in `skip` (charges
    cancelled by an estorno). Returns
    [{receipt_id, statement_id, transaction_index, from_statement_id,
    from_transaction_index, installment, from_installment}].
    """
    idx = index(statements)
    if not idx:
        return []
    txn_at = {(s["id"], i): t for s in statements for i, t in enumerate(s.get("transactions") or [])}
    skip = set(skip)

    by_line: dict[Key, list[dict]] = {}
    for m in matches:
        k = (m.get("statement_id"), m.get("transaction_index"))
        if k in idx:
            by_line.setdefault(k, []).append(m)

    groups: dict[GroupKey, list[Key]] = {}
    for line, gk in idx.items():
        groups.setdefault(gk, []).append(line)

    out: list[dict] = []
    for gk, lines in groups.items():
        sources = [
            ln for ln in lines if any((m.get("match_kind") or "auto") != KIND for m in by_line.get(ln, []))
        ]
        if not sources:
            continue
        src = min(sources, key=lambda ln: (parse(txn_at[ln]["description"])[1], ln))
        receipts = sorted(
            {
                m["receipt_id"]
                for m in by_line[src]
                if (m.get("match_kind") or "auto") != KIND and m.get("receipt_id") is not None
            }
        )
        for ln in sorted(lines):
            if ln == src or ln in skip or by_line.get(ln):
                continue
            for rid in receipts:
                out.append(
                    {
                        "receipt_id": rid,
                        "statement_id": ln[0],
                        "transaction_index": ln[1],
                        "from_statement_id": src[0],
                        "from_transaction_index": src[1],
                        "installment": label(txn_at[ln]),
                        "from_installment": label(txn_at[src]),
                    }
                )
    return out


def carried_from(statements: list[dict], matches: Iterable[dict], line: Key, receipt_id) -> Optional[dict]:
    """Where a carried match's receipt really sits: the sibling line holding a
    real match for the same receipt. {statement_id, transaction_index,
    installment} or None."""
    idx = index(statements)
    gk = idx.get(line)
    if not gk:
        return None
    txn_at = {(s["id"], i): t for s in statements for i, t in enumerate(s.get("transactions") or [])}
    best = None
    for m in matches:
        k = (m.get("statement_id"), m.get("transaction_index"))
        if (
            m.get("receipt_id") == receipt_id
            and k != line
            and idx.get(k) == gk
            and (m.get("match_kind") or "auto") != KIND
        ):
            cand = (parse(txn_at[k]["description"])[1], k)
            if best is None or cand < best:
                best = cand
    if best is None:
        return None
    k = best[1]
    return {"statement_id": k[0], "transaction_index": k[1], "installment": label(txn_at[k])}


# ─── DB-touching helpers (the rest of this module is pure) ──────────────────


def _completed_lines(statements: list[dict]) -> set[Key]:
    return {
        (s["id"], i)
        for s in statements
        if s.get("archived")
        for i in range(len(s.get("transactions") or []))
    }


def apply_carry_over(skip: Iterable[Key] = ()) -> list[dict]:
    """Save the carried matches for every installment purchase. Idempotent:
    a line that already has a match is never touched, and neither is a line
    on a completed (archived) statement."""
    from ..db import database as db

    statements = db.get_all_statements()
    skip = set(skip) | _completed_lines(statements)
    proposals = carry_over(statements, db.get_all_matches(), skip)
    txn_at = {(s["id"], i): t for s in statements for i, t in enumerate(s.get("transactions") or [])}
    for p in proposals:
        db.save_match(
            p["receipt_id"],
            p["statement_id"],
            txn_at[(p["statement_id"], p["transaction_index"])],
            None,
            match_kind=KIND,
            transaction_index=p["transaction_index"],
        )
    return proposals


def clear_carried() -> int:
    """Drop the carried matches of open statements (they are recomputed by
    `apply_carry_over`); a completed statement keeps its own."""
    from ..db import database as db

    open_ids = [s["id"] for s in db.get_all_statements() if not s.get("archived")]
    return db.delete_matches_of_kind(KIND, open_ids)


def carried_copies(match: dict) -> list[int]:
    """Ids of the carried matches that derive from `match` — the same receipt
    on sibling lines of the same purchase. Empty for a carried match itself."""
    from ..db import database as db

    if (match.get("match_kind") or "auto") == KIND:
        return []
    statements = db.get_all_statements()
    idx = index(statements)
    gk = idx.get((match.get("statement_id"), match.get("transaction_index")))
    if not gk:
        return []
    return [
        m["id"]
        for m in db.get_all_matches()
        if m.get("receipt_id") == match.get("receipt_id")
        and (m.get("match_kind") or "auto") == KIND
        and idx.get((m.get("statement_id"), m.get("transaction_index"))) == gk
    ]
