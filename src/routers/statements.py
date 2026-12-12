"""Statement upload, listing, and deletion endpoints."""

import asyncio
import logging
from datetime import datetime

from fastapi import APIRouter, Body, File, HTTPException, UploadFile
from fastapi.responses import JSONResponse

from ..config import settings
from ..db import database as db
from ..services import receipt_requests
from ..services.statement_parser import build_index_mapping, parse_statement
from ..services.uploads import safe_name, save_upload

router = APIRouter(prefix="/api", tags=["statements"])
logger = logging.getLogger(__name__)


def _group_by_cardholder(transactions: list) -> dict:
    """Group parsed transactions by their `cardholder` tag, preserving first-
    seen order. Returns {} for an empty list and a single-entry dict when
    there's one (or no) cardholder — callers split only when len > 1."""
    groups: dict = {}
    for t in transactions:
        holder = t.get("cardholder")
        groups.setdefault(holder, []).append(t)
    # A file with no cardholder headers yields {None: [...]} — one group, so
    # callers treat it as a normal single statement.
    return groups


async def _receipt_requests(statement_ids: list) -> list:
    """The just-read statements' lines whose receipt someone else holds:
    [{label, to_name, count, dates}] per rule. Empty with no rules."""
    try:
        out = []
        for sid in statement_ids:
            for req in await asyncio.to_thread(receipt_requests.pending, sid):
                out.append(
                    {
                        "statement_id": sid,
                        "label": req["label"],
                        "to_name": req["to_name"],
                        "count": len(req["lines"]),
                        "dates": [x["date"] for x in req["lines"]],
                    }
                )
        return out
    except Exception:  # noqa: BLE001 — a reminder must never fail an upload
        logger.exception("receipt request count failed")
        return []


@router.post("/upload/statement")
async def upload_statement(file: UploadFile = File(...)):
    filepath = None
    try:
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = f"statement_{timestamp}_{safe_name(file.filename)}"
        filepath = settings.statements_dir / filename
        await save_upload(file, filepath)

        # Dispatcher picks PDF vs CSV based on extension; same return shape.
        transactions = await asyncio.to_thread(parse_statement, str(filepath))

        # Corporate PDFs bundle several cardholders in one file. Each card is
        # its own fatura to reconcile/report, so split into one statement per
        # cardholder. A statement with 0 or 1 distinct cardholder stays a
        # single statement (unchanged behaviour).
        groups = _group_by_cardholder(transactions)
        if len(groups) > 1:
            created = []
            for holder, txns in groups.items():
                sub_name = f"{filename} · {holder}"
                sid = await asyncio.to_thread(db.save_statement, sub_name, str(filepath), txns)
                created.append(
                    {
                        "statement_id": sid,
                        "filename": sub_name,
                        "cardholder": holder,
                        "transaction_count": len(txns),
                    }
                )
            return JSONResponse(
                {
                    "success": True,
                    "split": True,
                    "statements": created,
                    "statement_id": created[0]["statement_id"],
                    "filename": filename,
                    "transaction_count": len(transactions),
                    "receipt_requests": await _receipt_requests(
                        [c["statement_id"] for c in created]
                    ),
                }
            )

        statement_id = await asyncio.to_thread(
            db.save_statement,
            filename,
            str(filepath),
            transactions,
        )

        payload = {
            "success": True,
            "statement_id": statement_id,
            "filename": filename,
            "transaction_count": len(transactions),
            "receipt_requests": await _receipt_requests([statement_id]),
        }
        # A 0-transaction PDF used to be indistinguishable from a good upload
        # in the UI. Diagnose why (scan vs unrecognized layout) and say so.
        if not transactions and filepath.suffix.lower() == ".pdf":
            from ..services.statement_pdf_parser import zero_parse_warning

            payload["warning"] = await asyncio.to_thread(zero_parse_warning, str(filepath))

        return JSONResponse(payload)
    except HTTPException:
        raise  # e.g. 413 from save_upload — don't flatten to 500
    except Exception as e:
        logger.exception("upload_statement failed")
        if filepath is not None:  # parse failed — don't leave the orphan file
            filepath.unlink(missing_ok=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/statements")
async def get_statements():
    statements = await asyncio.to_thread(db.get_all_statements)
    # Charges cancelled by an exact estorno (possibly on another bill) don't
    # expect a receipt — the list's "matched / expectable" chip skips them.
    from ..services import statement_cancellations

    matches = await asyncio.to_thread(db.get_all_matches)
    cancelled = statement_cancellations.find_cancellations(
        statements, statement_cancellations.locked_from_matches(matches)
    )
    for s in statements:
        s["cancelled_indices"] = sorted(i for (sid, i) in cancelled if sid == s["id"])
    return JSONResponse({"statements": statements})


@router.delete("/statements/{statement_id}")
async def remove_statement(statement_id: int):
    try:
        await asyncio.to_thread(db.delete_statement, statement_id)
        from ..services import (
            statement_categories,
            statement_contas,
            statement_costcenters,
            statement_labels,
            statement_notes,
            vendor_aliases,
        )

        await asyncio.to_thread(vendor_aliases.prune_learned)

        await asyncio.to_thread(statement_contas.clear_statement, statement_id)
        await asyncio.to_thread(statement_notes.clear_statement, statement_id)
        await asyncio.to_thread(statement_categories.clear_statement, statement_id)
        await asyncio.to_thread(statement_labels.clear_statement, statement_id)
        await asyncio.to_thread(statement_costcenters.clear_statement, statement_id)
        return JSONResponse({"success": True})
    except Exception as e:
        logger.exception("delete statement failed")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/statements/{statement_id}/archive")
async def archive_statement(statement_id: int, body: dict = Body(default={})):
    """Mark a statement complete (archived, hidden from the active list) or
    reopen it. Body: `{"archived": true|false}` (defaults to true). The
    attached receipts are left as-is — they're already 'matched' and hidden
    from the active receipts board."""
    archived = bool(body.get("archived", True)) if isinstance(body, dict) else True
    changed = await asyncio.to_thread(db.set_statement_archived, statement_id, archived)
    if not changed:
        raise HTTPException(status_code=404, detail="Statement not found")
    return JSONResponse({"success": True, "archived": archived})


@router.post("/statements/{statement_id}/reparse")
async def reparse_statement(statement_id: int):
    """Re-run the parser over the saved file and overwrite the stored
    transactions. Useful after a parser bug fix — saves the user having to
    delete + re-upload (and lose any manual matches).

    Matches and per-row overrides (notes/labels/categories/cost centers) are
    keyed by transaction index, so when the reparse changes row order/count
    they are REMAPPED by content (date+amount+description). Rows that no
    longer exist drop their matches/overrides instead of silently
    re-anchoring to a different charge; affected receipts go back to
    'pending'."""
    statement = await asyncio.to_thread(db.get_statement_by_id, statement_id)
    if not statement:
        raise HTTPException(status_code=404, detail="Statement not found")
    filepath = statement.get("filepath")
    if not filepath:
        raise HTTPException(status_code=400, detail="Statement has no saved file path")
    if statement.get("archived"):
        # A completed statement is frozen: its matches are the record.
        raise HTTPException(status_code=409, detail="Reopen the statement before reparsing")
    try:
        old_txns = statement.get("transactions") or []
        transactions = await asyncio.to_thread(parse_statement, filepath)
        # Split (per-cardholder) statements share the multi-cardholder PDF, so
        # a plain reparse returns everyone. Re-filter to this statement's own
        # cardholder(s) — derived from its currently-stored rows — so reparse
        # doesn't pull the other cardholders' charges into this fatura.
        own_holders = {t.get("cardholder") for t in old_txns if t.get("cardholder")}
        if own_holders:
            transactions = [t for t in transactions if t.get("cardholder") in own_holders]
        if not transactions:
            # An empty parse (password unset, layout change, cardholder filter
            # matching nothing) would unlink every match. Keep what's there.
            raise HTTPException(
                status_code=422, detail="No transactions found; nothing was changed"
            )

        mapping = build_index_mapping(old_txns, transactions)
        identity = len(old_txns) == len(transactions) and all(
            mapping.get(i) == i for i in range(len(old_txns))
        )
        # Rows and matches change together or not at all.
        remap_stats = await asyncio.to_thread(
            db.reparse_statement_rows,
            statement_id,
            transactions,
            None if identity else mapping,
        )
        if not identity:
            from ..services import (
                statement_categories,
                statement_contas,
                statement_costcenters,
                statement_labels,
                statement_notes,
            )

            for store in (
                receipt_requests,
                statement_notes,
                statement_labels,
                statement_categories,
                statement_costcenters,
                statement_contas,
            ):
                await asyncio.to_thread(store.remap_statement, statement_id, mapping)
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("reparse_statement failed")
        raise HTTPException(status_code=500, detail=str(e))
    return JSONResponse(
        {
            "success": True,
            "transaction_count": len(transactions),
            "reindexed": not identity,
            **remap_stats,
        }
    )
