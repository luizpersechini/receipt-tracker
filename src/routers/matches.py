"""Match-trigger and match-listing endpoints."""

import asyncio
import json
import logging

from fastapi import APIRouter, Body, HTTPException
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel

from ..db import database as db
from ..services import (
    statement_cancellations,
    statement_categories,
    statement_contas,
    statement_costcenters,
    statement_installments,
    statement_labels,
    statement_notes,
    vendor_aliases,
    vendor_portals,
)
from ..services.expense_report_pdf import _joined_cost_centers, effective_detalhe
from ..services.matching_engine import match_receipts_to_statements

router = APIRouter(prefix="/api", tags=["matches"])
logger = logging.getLogger(__name__)


class ManualMatchRequest(BaseModel):
    receipt_id: int
    statement_id: int
    transaction_index: int


@router.post("/match")
async def run_match():
    """Match corp-card receipts against statement transactions.

    Manual matches are preserved, and a completed (archived) statement is
    left exactly as it is. We:
      1. Find every manual match across all statements, and every receipt
         matched on a completed statement.
      2. Wipe ONLY the auto-matches of open statements (manual rows and
         completed statements stay put).
      3. Exclude those receipts from the matching pool.
      4. Tell the matching engine which transaction_indices to skip per
         statement so it can't re-match a txn that's already manually
         paired to something else; only open statements are offered.
      5. Reset only receipts that are in the pool.
    """
    try:
        # Invoices a vendor keeps on its website come in first, so they take
        # part in this run. Off unless configured; never fails the match.
        portal = await asyncio.to_thread(vendor_portals.fetch_missing)

        all_receipts, statements = await asyncio.gather(
            asyncio.to_thread(db.get_all_receipts),
            asyncio.to_thread(db.get_all_statements),
        )
        receipts = [r for r in all_receipts if r.get("expense_type") != "reimbursement"]

        if not receipts:
            return JSONResponse({"success": False, "message": "No corp card receipts to match"})
        if not statements:
            return JSONResponse({"success": False, "message": "No statement uploaded yet"})
        open_statements = [s for s in statements if not s.get("archived")]
        if not open_statements:
            return JSONResponse({"success": False, "message": "No open statement to match"})

        # Collect manual locks BEFORE wiping auto-matches. A receipt matched
        # on a completed statement is held there the same way.
        manual_receipt_ids: set[int] = set()
        # statement_id → set of locked transaction_indices
        manual_locked_txns: dict[int, set[int]] = {}
        for statement in statements:
            ms = await asyncio.to_thread(db.get_matches_for_statement, statement["id"])
            for m in ms:
                if statement.get("archived") and m.get("receipt_id") is not None:
                    manual_receipt_ids.add(m["receipt_id"])
                if m.get("match_kind") == "manual":
                    manual_receipt_ids.add(m["receipt_id"])
                    if m.get("transaction_index") is not None:
                        manual_locked_txns.setdefault(statement["id"], set()).add(
                            m["transaction_index"]
                        )

        for statement in open_statements:
            await asyncio.to_thread(db.clear_auto_matches_for_statement, statement["id"])
        # Carried installment matches are derived from the real ones: drop
        # them so the engine sees those lines as open, recompute at the end.
        await asyncio.to_thread(statement_installments.clear_carried)
        # Reset match_status only for receipts NOT held by a manual match or
        # a completed statement.
        for receipt in receipts:
            if receipt["id"] not in manual_receipt_ids:
                await asyncio.to_thread(db.update_receipt_match_status, receipt["id"], "pending")

        eligible_receipts = [r for r in receipts if r["id"] not in manual_receipt_ids]
        aliases = await asyncio.to_thread(vendor_aliases.get_map)
        result = await asyncio.to_thread(
            match_receipts_to_statements,
            eligible_receipts,
            open_statements,
            manual_locked_txns,
            aliases,
        )

        for match in result["matches"]:
            # Pass `transaction_index` so the reconcile board can anchor
            # this match to a specific row in the statement (otherwise it
            # renders as if nothing is paired — see audit notes).
            await asyncio.to_thread(
                db.save_match,
                match["receipt_id"],
                match["statement_id"],
                match["transaction_data"],
                match["match_score"],
                match_kind="auto",
                transaction_index=match.get("transaction_index"),
            )
            await asyncio.to_thread(db.update_receipt_match_status, match["receipt_id"], "matched")

        for receipt in result["unmatched_receipts"]:
            await asyncio.to_thread(db.update_receipt_match_status, receipt["id"], "unmatched")

        # One receipt serves every parcela of an installment purchase: give
        # the still-open sibling lines the receipt their purchase already has.
        carried = await _carry_installments()
        # Squashed descriptors take their matched receipt's vendor as a name.
        named = await asyncio.to_thread(vendor_aliases.learn_current)

        return JSONResponse(
            {
                "success": True,
                "installments_carried": len(carried),
                "aliases_learned": len(named),
                "portal": portal,
                "matches": result["matches"],
                "unmatched_receipts": [
                    {
                        "id": r["id"],
                        "filename": r["filename"],
                        "metadata": r["metadata"],
                        "description": r["description"],
                        "created_at": r["created_at"],
                    }
                    for r in result["unmatched_receipts"]
                ],
                "unmatched_transactions": result["unmatched_transactions"],
                "total_matched": len(result["matches"]),
                "total_unmatched_receipts": len(result["unmatched_receipts"]),
                "total_unmatched_transactions": len(result["unmatched_transactions"]),
            }
        )
    except Exception as e:
        logger.exception("run_match failed")
        raise HTTPException(status_code=500, detail=str(e))


async def _carry_installments() -> list[dict]:
    """Save carried matches for every installment purchase, skipping charges
    an estorno already cancelled (they need no receipt)."""
    statements, matches = await asyncio.gather(
        asyncio.to_thread(db.get_all_statements), asyncio.to_thread(db.get_all_matches)
    )
    cancelled = statement_cancellations.find_cancellations(
        statements, statement_cancellations.locked_from_matches(matches)
    )
    return await asyncio.to_thread(statement_installments.apply_carry_over, set(cancelled))


@router.get("/matches")
async def get_matches():
    matches = await asyncio.to_thread(db.get_all_matches)
    return JSONResponse({"matches": matches})


@router.get("/stats")
async def get_stats():
    try:
        stats = await asyncio.to_thread(db.get_statistics)
        return JSONResponse(stats)
    except Exception as e:
        logger.exception("get_stats failed")
        raise HTTPException(status_code=500, detail=str(e))


# ─── Reconcile board endpoints ─────────────────────────────────────────────


def _receipt_metadata(rcpt_metadata_json: str) -> dict:
    try:
        return json.loads(rcpt_metadata_json or "{}")
    except json.JSONDecodeError:
        return {}


def _is_negative(amount) -> bool:
    try:
        return float(amount or 0) < 0
    except (TypeError, ValueError):
        return False


@router.get("/statements/{statement_id}/transactions")
async def get_statement_transactions(statement_id: int):
    """Return one statement's parsed transactions, each annotated with its
    current match (if any). Drives the reconcile board's left pane."""
    statement = await asyncio.to_thread(db.get_statement_by_id, statement_id)
    if not statement:
        raise HTTPException(status_code=404, detail="Statement not found")

    matches = await asyncio.to_thread(db.get_matches_for_statement, statement_id)
    notes = await asyncio.to_thread(statement_notes.get_notes, statement_id)
    cat_overrides = await asyncio.to_thread(statement_categories.get_categories, statement_id)
    label_overrides = await asyncio.to_thread(statement_labels.get_labels, statement_id)
    cc_overrides = await asyncio.to_thread(statement_costcenters.get_cost_centers, statement_id)
    aliases = await asyncio.to_thread(vendor_aliases.get_map)
    # Charge ↔ estorno pairs net to zero and need no receipt. A refund can
    # post on a later bill, so pair across every statement.
    all_statements = await asyncio.to_thread(db.get_all_statements)
    all_matches = await asyncio.to_thread(db.get_all_matches)
    cancelled = statement_cancellations.find_cancellations(
        all_statements, statement_cancellations.locked_from_matches(all_matches)
    )
    statements_by_id = {s["id"]: s for s in all_statements}
    # Group matches by transaction_index — N:1 is allowed now (multiple
    # receipts cumulatively pay one statement charge, e.g. hotel folio
    # split into room + restaurant + parking receipts).
    matches_by_idx: dict[int, list] = {}
    for m in matches:
        idx = m.get("transaction_index")
        if idx is None:
            continue
        matches_by_idx.setdefault(idx, []).append(m)

    txns = []
    for i, t in enumerate(statement.get("transactions") or []):
        raw = t.get("raw_data") or {}
        native_ccy = raw.get("original_currency")
        # `amount` is always the BRL bill total (that's what the statement
        # actually charges). For international rows the parser also captured
        # the native currency amount + the FX rate — surface those so the
        # UI can show both and the matcher can compare receipts in their
        # original currency.
        ms = matches_by_idx.get(i) or []
        # Stable sort by match id so older pairings render first.
        ms.sort(key=lambda m: m.get("id") or 0)
        match_list = []
        receipt_category = None
        for j, m in enumerate(ms):
            rmeta = _receipt_metadata(m.get("receipt_metadata"))
            if j == 0:
                receipt_category = rmeta.get("category")
            kind = m.get("match_kind") or "auto"
            match_list.append(
                {
                    "id": m["id"],
                    "receipt_id": m["receipt_id"],
                    "receipt_vendor": rmeta.get("vendor_name"),
                    "receipt_amount": rmeta.get("total_amount"),
                    "receipt_currency": rmeta.get("currency"),
                    "score": m.get("match_score"),
                    "kind": kind,
                    # A carried installment match: the sibling line that
                    # really holds this receipt ({statement_id,
                    # transaction_index, installment}).
                    "carried_from": statement_installments.carried_from(
                        all_statements, all_matches, (statement_id, i), m["receipt_id"]
                    )
                    if kind == statement_installments.KIND
                    else None,
                }
            )
        # Effective category precedence: matched → receipt's category wins;
        # otherwise the user override, else the parser's guess. `category_locked`
        # tells the UI when editing is pointless (the receipt drives it).
        if ms:
            category = receipt_category or t.get("category")
            category_locked = True
        else:
            category = cat_overrides.get(i) or t.get("category")
            category_locked = False
        # Effective Centro de Custo+Uneg: matched → the receipt(s)' cost
        # centers (the receipt drives it, so editing the line is locked);
        # else the per-line override. Blank → profile default on the report.
        if ms:
            cost_center = _joined_cost_centers(ms)
            cost_center_locked = True
        else:
            cost_center = cc_overrides.get(i, "")
            cost_center_locked = False
        alias = vendor_aliases.alias_for(t.get("description"), aliases)
        is_credit = bool(raw.get("credit")) or _is_negative(t.get("amount"))
        meta = {
            "index": i,
            "date": t.get("date"),
            "description": t.get("description"),
            # Readable name for a truncated descriptor (data/vendor_aliases.json),
            # shared by every line with the same descriptor. `needs_alias`
            # flags an open charge whose descriptor is cut and still unnamed.
            "alias": alias,
            "needs_alias": not alias
            and not ms
            and not is_credit
            and (statement_id, i) not in cancelled
            and vendor_aliases.looks_truncated(t.get("description")),
            "amount": t.get("amount"),
            # Estorno/refund rows: negative amount, no receipt expected. The
            # board styles them and leaves them out of the open-item counts.
            "credit": bool(raw.get("credit")) or _is_negative(t.get("amount")),
            # "02/03" when this line is one parcela of an installment
            # purchase (same descriptor, purchase date and count), else None.
            "installment": statement_installments.label(t),
            # Other side of an exact charge ↔ estorno pair (None when not
            # cancelled). `settled` = nothing to pair: a credit, or a charge
            # netted by its refund — the board counts it like a matched row.
            "cancelled_by": statement_cancellations.partner_info(
                cancelled.get((statement_id, i)), statements_by_id
            ),
            "settled": bool(raw.get("credit"))
            or _is_negative(t.get("amount"))
            or (statement_id, i) in cancelled,
            "currency": "BRL",
            "category": category,
            "category_locked": category_locked,
            "city": raw.get("city"),
            "original_amount": raw.get("original_amount"),
            "original_currency": native_ccy if native_ccy and native_ccy != "BRL" else None,
            "fx_to_brl": raw.get("fx_to_brl"),
            # Justification note for open items (no receipt). Prints on the
            # report in place of the blank "sem comprovante" line.
            "note": notes.get(i) or "",
            # Report "Detalhamento" label (override → auto label) and the
            # "Centro de Custo+Uneg" override (blank → profile default).
            "detalhe": effective_detalhe(
                label_overrides.get(i),
                category,
                t.get("description"),
                [m.get("receipt_description") for m in ms],
            ),
            "cost_center": cost_center,
            "cost_center_locked": cost_center_locked,
            # `matches` is the new shape; `match` keeps the first entry for
            # any older code paths that hadn't migrated. New consumers
            # should read `matches`.
            "matches": match_list,
            "match": match_list[0] if match_list else None,
        }
        txns.append(meta)

    return JSONResponse(
        {
            "statement": {
                "id": statement["id"],
                "filename": statement["filename"],
                "transaction_count": len(statement.get("transactions") or []),
            },
            "transactions": txns,
        }
    )


@router.put("/statements/{statement_id}/transactions/{transaction_index}/note")
async def set_transaction_note(statement_id: int, transaction_index: int, body: dict = Body(...)):
    """Save (or clear, when blank) a justification note for one statement
    transaction — used for open items with no receipt."""
    statement = await asyncio.to_thread(db.get_statement_by_id, statement_id)
    if not statement:
        raise HTTPException(status_code=404, detail="Statement not found")
    n = len(statement.get("transactions") or [])
    if transaction_index < 0 or transaction_index >= n:
        raise HTTPException(status_code=400, detail="transaction_index out of range")
    note = body.get("note") if isinstance(body, dict) else None
    await asyncio.to_thread(statement_notes.set_note, statement_id, transaction_index, note)
    return JSONResponse({"success": True, "note": (note or "").strip()})


@router.put("/statements/{statement_id}/transactions/{transaction_index}/category")
async def set_transaction_category(
    statement_id: int, transaction_index: int, body: dict = Body(...)
):
    """Override the category of one statement transaction. Has no effect on
    matched items — the receipt's category wins there (the override is kept
    but the report/board ignore it while matched). Pass an empty/invalid
    value to clear."""
    statement = await asyncio.to_thread(db.get_statement_by_id, statement_id)
    if not statement:
        raise HTTPException(status_code=404, detail="Statement not found")
    n = len(statement.get("transactions") or [])
    if transaction_index < 0 or transaction_index >= n:
        raise HTTPException(status_code=400, detail="transaction_index out of range")
    category = body.get("category") if isinstance(body, dict) else None
    await asyncio.to_thread(
        statement_categories.set_category, statement_id, transaction_index, category
    )
    return JSONResponse({"success": True, "category": (category or "").strip().lower()})


async def _require_txn_index(statement_id: int, transaction_index: int) -> None:
    """404 if the statement is gone, 400 if the index is out of range."""
    statement = await asyncio.to_thread(db.get_statement_by_id, statement_id)
    if not statement:
        raise HTTPException(status_code=404, detail="Statement not found")
    n = len(statement.get("transactions") or [])
    if transaction_index < 0 or transaction_index >= n:
        raise HTTPException(status_code=400, detail="transaction_index out of range")


@router.put("/statements/{statement_id}/transactions/{transaction_index}/detalhe")
async def set_transaction_detalhe(
    statement_id: int, transaction_index: int, body: dict = Body(...)
):
    """Override the 'Detalhamento da despesa' label for one transaction.
    Blank clears the override (the report falls back to the auto label)."""
    await _require_txn_index(statement_id, transaction_index)
    label = body.get("detalhe") if isinstance(body, dict) else None
    await asyncio.to_thread(statement_labels.set_label, statement_id, transaction_index, label)
    return JSONResponse({"success": True, "detalhe": (label or "").strip()})


@router.put("/statements/{statement_id}/transactions/{transaction_index}/cost-center")
async def set_transaction_cost_center(
    statement_id: int, transaction_index: int, body: dict = Body(...)
):
    """Override the 'Centro de Custo+Uneg' value for one transaction. Blank
    clears the override (the report falls back to the profile default)."""
    await _require_txn_index(statement_id, transaction_index)
    value = body.get("cost_center") if isinstance(body, dict) else None
    await asyncio.to_thread(
        statement_costcenters.set_cost_center, statement_id, transaction_index, value
    )
    return JSONResponse({"success": True, "cost_center": (value or "").strip()})


@router.put("/statements/{statement_id}/transactions/{transaction_index}/conta")
async def set_transaction_conta(
    statement_id: int, transaction_index: int, body: dict = Body(...)
):
    """Override the 'Conta Contábil' for one transaction. Blank clears the
    override (the report falls back to the account mapped to the expense
    kind, then the default account)."""
    await _require_txn_index(statement_id, transaction_index)
    value = body.get("conta") if isinstance(body, dict) else None
    value = None if value is None else str(value)
    if value and len(value.strip()) > 40:
        raise HTTPException(status_code=422, detail="Account code is too long")
    await asyncio.to_thread(statement_contas.set_conta, statement_id, transaction_index, value)
    return JSONResponse({"success": True, "conta": (value or "").strip()})


@router.post("/matches")
async def create_manual_match(body: ManualMatchRequest):
    """Manual drag-drop pair of one receipt to one statement transaction.
    Refuses if either side is already matched on this transaction index."""
    # Validate both ends exist.
    statement = await asyncio.to_thread(db.get_statement_by_id, body.statement_id)
    if not statement:
        raise HTTPException(status_code=404, detail="Statement not found")
    transactions = statement.get("transactions") or []
    if body.transaction_index < 0 or body.transaction_index >= len(transactions):
        raise HTTPException(status_code=400, detail="transaction_index out of range")

    receipt = await asyncio.to_thread(db.get_receipt_by_id, body.receipt_id)
    if not receipt:
        raise HTTPException(status_code=404, detail="Receipt not found")

    # A transaction CAN take multiple receipts (cumulative pairing — e.g.
    # one hotel folio charge split across room + restaurant + parking
    # receipts). But a single receipt is still 1:1 — pairing it against
    # two transactions (on ANY statement) would double-count it on reports.
    # The one exception: the parcelas of a single installment purchase share
    # its receipt, so a receipt already on a sibling line may be added here.
    all_matches = await asyncio.to_thread(db.get_all_matches)
    existing = [m for m in all_matches if m.get("receipt_id") == body.receipt_id]
    if existing:
        all_statements = await asyncio.to_thread(db.get_all_statements)
        target = (body.statement_id, body.transaction_index)
        same = all(
            statement_installments.same_purchase(
                all_statements, target, (m.get("statement_id"), m.get("transaction_index"))
            )
            for m in existing
        )
        if not same or any(
            (m.get("statement_id"), m.get("transaction_index")) == target for m in existing
        ):
            raise HTTPException(
                status_code=409,
                detail="That receipt is already matched (on this or another statement).",
            )

    txn = transactions[body.transaction_index]
    match_id = await asyncio.to_thread(
        db.save_match,
        body.receipt_id,
        body.statement_id,
        txn,
        None,  # match_score (manual pairs have no auto-score)
        match_kind="manual",
        transaction_index=body.transaction_index,
    )
    await asyncio.to_thread(db.update_receipt_match_status, body.receipt_id, "matched")
    # If this line is a parcela, its open siblings take the same receipt.
    carried = await _carry_installments()
    await asyncio.to_thread(vendor_aliases.learn_current)
    return JSONResponse(
        {"id": match_id, "kind": "manual", "score": None, "installments_carried": len(carried)}
    )


@router.delete("/matches/{match_id}", status_code=204)
async def delete_match(match_id: int):
    """Unlink a match (auto or manual). Flips the linked receipt back to
    'pending' so it shows up on the board's right pane again."""
    match = await asyncio.to_thread(db.get_match_by_id, match_id)
    if not match:
        raise HTTPException(status_code=404, detail="Match not found")
    # Carried installment copies exist only because of this match: go with it.
    for copy_id in await asyncio.to_thread(statement_installments.carried_copies, match):
        await asyncio.to_thread(db.delete_match_by_id, copy_id)
    await asyncio.to_thread(db.delete_match_by_id, match_id)
    # An alias this pairing taught goes with it; other matches on the same
    # descriptor may teach it again.
    statements = await asyncio.to_thread(db.get_all_statements)
    if await asyncio.to_thread(vendor_aliases.forget_learned, statements, match):
        await asyncio.to_thread(vendor_aliases.learn_current)
    # Flip the receipt — only if it has no other matches across statements.
    receipt_id = match["receipt_id"]
    remaining = await asyncio.to_thread(db.get_all_matches)
    if not any(m["receipt_id"] == receipt_id for m in remaining):
        await asyncio.to_thread(db.update_receipt_match_status, receipt_id, "pending")
    # 204 carries no body — JSONResponse(None) would emit "null" and trip
    # uvicorn's "Response content longer than Content-Length".
    return Response(status_code=204)
