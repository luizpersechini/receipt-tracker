"""Matching engine for receipts and statement transactions."""

import json
from datetime import datetime
from difflib import SequenceMatcher

from . import statement_cancellations, statement_installments, vendor_aliases

# Bookkeeping keys added to a transaction while matching; never persisted.
_PRIVATE = ("_statement_id", "_txn_index", "_alias")


def match_receipts_to_statements(
    receipts: list,
    statements: list,
    locked_txns: dict | None = None,
    aliases: dict | None = None,
) -> dict:
    """
    Match receipts to statement transactions using fuzzy logic.

    `locked_txns` maps statement_id → set of transaction_index values that
    are already manually matched and must not be re-paired here. The
    matching engine skips them so a manual pairing never gets clobbered by
    a subsequent auto-match run.

    `aliases` maps a descriptor key (`vendor_aliases.key_for`) to a readable
    vendor name. A line with an alias is scored on whichever of descriptor
    and alias is closer to the receipt's vendor, provided the amount fits
    as well. None/empty changes nothing.

    Returns:
      {
        matches: [...],
        unmatched_receipts: [...],
        unmatched_transactions: [...],
      }
    """
    locked_txns = locked_txns or {}
    aliases = aliases or {}
    # Charges netted by an exact estorno need no receipt — leave them out
    # of the pool so a same-vendor receipt isn't offered for a cancelled row.
    cancelled = statement_cancellations.find_cancellations(
        statements,
        {(sid, i) for sid, idxs in locked_txns.items() for i in idxs},
    )
    all_transactions = []
    for statement in statements:
        # Preserve the txn's position inside its parent statement so the
        # match row can persist `transaction_index`. Without it, the
        # reconcile board can't anchor a match to a specific row.
        locked = locked_txns.get(statement["id"], set())
        for txn_index, txn in enumerate(statement.get("transactions", [])):
            if txn_index in locked:
                continue  # already paired manually — don't offer it
            if (statement["id"], txn_index) in cancelled:
                continue  # charge cancelled by its estorno — no receipt expected
            try:
                if float(txn.get("amount") or 0) < 0:
                    # Credit/estorno — money coming back, no receipt expected.
                    # Receipts are positive, so the amount can never support a
                    # match, but exact date + identical vendor alone reaches
                    # the 0.5 gate and would pair the refund with the original
                    # purchase's receipt.
                    continue
            except (TypeError, ValueError):
                pass
            all_transactions.append(
                {
                    **txn,
                    "_statement_id": statement["id"],
                    "_txn_index": txn_index,
                    "_alias": aliases.get(vendor_aliases.key_for(txn.get("description")))
                    if aliases
                    else None,
                }
            )

    metas: list = []
    for receipt in receipts:
        meta = receipt.get("metadata")
        if isinstance(meta, str):
            meta = json.loads(meta or "{}")
        elif meta is None:
            meta = {}
        metas.append(meta)

    # Score every (receipt, txn) pair, then assign best-first GLOBALLY.
    # Per-receipt greedy assignment let an early receipt steal a transaction
    # from a later receipt that matched it far better.
    pairs: list = []
    for r_i, receipt in enumerate(receipts):
        meta = metas[r_i]
        for t_i, txn in enumerate(all_transactions):
            amount_s, date_s, vendor_s, conflict = _score_detail(meta, txn)
            if conflict:
                # Both amounts are known, in one currency, and nowhere near
                # each other. Exact date + vendor alone reaches the 0.5 gate
                # and used to pin a receipt to another purchase at the same
                # merchant that day (two rides, two lunches).
                continue
            total = amount_s * 0.50 + date_s * 0.30 + vendor_s * 0.20
            # Gate: an exact amount alone scores 0.5 (plus fuzzy-vendor
            # noise) and used to clear the threshold — round amounts are
            # common enough that unrelated receipts months apart paired up.
            # Require date support, or a genuinely similar vendor for
            # receipts with no usable date.
            if total >= 0.5 and (date_s > 0 or vendor_s >= 0.5):
                pairs.append((total, r_i, t_i))
    pairs.sort(key=lambda p: (-p[0], p[1], p[2]))

    matched_receipt_ids: set = set()
    matched_txn_indices: set = set()
    used_receipts: set = set()
    matches: list = []

    for total, r_i, t_i in pairs:
        if r_i in used_receipts or t_i in matched_txn_indices:
            continue
        receipt = receipts[r_i]
        meta = metas[r_i]
        txn = all_transactions[t_i]
        used_receipts.add(r_i)
        matched_receipt_ids.add(receipt["id"])
        matched_txn_indices.add(t_i)
        matches.append(
            {
                "receipt_id": receipt["id"],
                "receipt_filename": receipt["filename"],
                "receipt_date": meta.get("date"),
                "receipt_vendor": meta.get("vendor_name", ""),
                "receipt_amount": meta.get("total_amount"),
                "statement_id": txn["_statement_id"],
                "transaction_index": txn["_txn_index"],
                "transaction_date": txn.get("date"),
                "transaction_description": txn.get("description", ""),
                "transaction_amount": txn.get("amount"),
                "match_score": round(total, 3),
                "transaction_data": {
                    k: v for k, v in txn.items() if k not in _PRIVATE
                },
            }
        )
    # Keep statement order stable for consumers that render the match list.
    matches.sort(key=lambda m: (m["statement_id"], m["transaction_index"]))

    unmatched_receipts = [r for r in receipts if r["id"] not in matched_receipt_ids]
    unmatched_transactions = [
        {
            "transaction": {
                k: v for k, v in txn.items() if k not in _PRIVATE
            },
            "statement_id": txn["_statement_id"],
        }
        for idx, txn in enumerate(all_transactions)
        if idx not in matched_txn_indices
    ]

    return {
        "matches": matches,
        "unmatched_receipts": unmatched_receipts,
        "unmatched_transactions": unmatched_transactions,
    }


def _score(meta: dict, txn: dict) -> float:
    """Weighted total — kept for tests/back-compat; see _score_parts."""
    amount_s, date_s, vendor_s = _score_parts(meta, txn)
    return amount_s * 0.50 + date_s * 0.30 + vendor_s * 0.20


def _score_parts(meta: dict, txn: dict) -> tuple:
    """Component scores (amount, date, vendor), weighted 50/30/20 by _score."""
    return _score_detail(meta, txn)[:3]


def _score_detail(meta: dict, txn: dict) -> tuple:
    """(amount, date, vendor, amount_conflict). The first three are the
    component scores; `amount_conflict` is True when both sides carry an
    amount in the same currency and the amount score is still 0 — the pair
    is then ruled out whatever the date and vendor say.

    Currency-aware amount comparison: an international transaction on the
    statement carries both the BRL bill amount AND the native amount (CAD,
    USD, etc) in `raw_data`. Receipts are always recorded in their original
    currency. If the receipt's currency matches the txn's native currency,
    compare native-to-native — otherwise the BRL bill total wildly differs
    from the receipt amount and the match never fires.
    """
    receipt_amount = meta.get("total_amount")
    receipt_currency = (meta.get("currency") or "").upper() or None
    txn_amount = txn.get("amount")
    txn_currency = "BRL"

    raw = txn.get("raw_data") or {}
    native_ccy = (raw.get("original_currency") or "").upper() or None
    native_amount = raw.get("original_amount")

    # Prefer native-vs-native comparison when both ends agree on the
    # currency (e.g. CAD receipt + CAD original_amount on the statement).
    if (
        receipt_currency
        and native_ccy
        and native_amount is not None
        and receipt_currency == native_ccy
    ):
        txn_amount = native_amount
        txn_currency = native_ccy

    def _amount_fit(expected: float) -> float:
        diff = abs(float(receipt_amount) - expected)
        tolerance = max(0.02, abs(expected) * 0.01)
        return max(0.0, 1.0 - diff / tolerance) if diff <= tolerance * 5 else 0.0

    if receipt_amount and txn_amount:
        amount_score = _amount_fit(float(txn_amount))
        # An installment line bills 1/n of the purchase; the receipt is for
        # the whole purchase. Accept either reading, whichever fits better.
        inst = statement_installments.parse(txn.get("description"))
        if inst:
            amount_score = max(amount_score, _amount_fit(float(txn_amount) * inst[2]))
    else:
        amount_score = 0.0
    comparable = bool(receipt_amount and txn_amount)
    # Currency-mismatch penalty: if both sides declare a currency and they
    # disagree, we can't trust the amount score even if the numbers happen
    # to land close (rare but real — 31 BRL vs 31 CAD shouldn't pair).
    if receipt_currency and txn_currency and receipt_currency != txn_currency:
        amount_score *= 0.3
        comparable = False  # different currencies: the numbers say nothing

    receipt_date = meta.get("date")
    txn_date = txn.get("date")

    if receipt_date and txn_date:
        try:
            rd = datetime.strptime(receipt_date, "%Y-%m-%d")
            td = datetime.strptime(txn_date, "%Y-%m-%d")
            diff_days = abs((rd - td).days)
            # Corporate card transactions may post up to 5 days after purchase
            if diff_days == 0:
                date_score = 1.0
            elif diff_days <= 5:
                date_score = 1.0 - diff_days / 6.0
            else:
                date_score = 0.0
        except ValueError:
            date_score = 0.0
    else:
        date_score = 0.0

    vendor = (meta.get("vendor_name") or "").lower().strip()
    vendor_score = _vendor_fit(vendor, (txn.get("description") or "").lower().strip())
    # The alias only speaks when the amount agrees too: a learned name can be
    # generic ("SERVIÇO DE TAXI", a card processor), and vendor + date alone
    # reaches the pairing gate.
    alias = (txn.get("_alias") or "").lower().strip()
    if alias and amount_score > 0:
        vendor_score = max(vendor_score, _vendor_fit(vendor, alias))

    return amount_score, date_score, vendor_score, comparable and amount_score == 0


def _vendor_fit(vendor: str, desc: str) -> float:
    """How well a receipt's vendor name fits one name of the statement line
    (its descriptor or its alias); both already lowercased."""
    if not vendor or not desc:
        return 0.0
    if vendor in desc or desc in vendor:
        return 1.0
    vendor_tokens = set(vendor.split())
    desc_tokens = set(desc.split())
    overlap = vendor_tokens & desc_tokens
    if overlap:
        return len(overlap) / max(len(vendor_tokens), len(desc_tokens))
    return SequenceMatcher(None, vendor, desc).ratio() * 0.5
