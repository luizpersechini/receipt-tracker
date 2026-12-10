"""Receipt requests: charges whose receipt someone else holds."""

import asyncio
from typing import Optional

from fastapi import APIRouter, Body, HTTPException, Query
from fastapi.responses import JSONResponse

from ..services import receipt_requests

router = APIRouter(prefix="/api/receipt-requests", tags=["receipt-requests"])


@router.get("")
async def list_receipt_requests(statement_id: Optional[int] = Query(None)):
    """Per rule: its open lines and the ready-to-send request."""
    rows = await asyncio.to_thread(receipt_requests.pending, statement_id)
    return JSONResponse({"requests": rows})


def _lines(body) -> list[dict]:
    lines = body.get("lines") if isinstance(body, dict) else None
    if not isinstance(lines, list) or not lines:
        raise HTTPException(status_code=422, detail="lines is required")
    try:
        return [{"statement_id": int(x["statement_id"]), "index": int(x["index"])} for x in lines]
    except (KeyError, TypeError, ValueError):
        raise HTTPException(status_code=422, detail="each line needs statement_id and index")


@router.post("/sent")
async def mark_receipt_request_sent(body: dict = Body(...)):
    """Remember `{lines: [{statement_id, index}]}` as requested today. Called
    when the user opens the request in their mail."""
    count = await asyncio.to_thread(receipt_requests.mark_requested, _lines(body))
    return JSONResponse({"success": True, "marked": count})


@router.post("/dismiss")
async def dismiss_receipt_request(body: dict = Body(...)):
    """Hide the reminder for `{lines: [{statement_id, index}]}`."""
    count = await asyncio.to_thread(receipt_requests.dismiss, _lines(body))
    return JSONResponse({"success": True, "dismissed": count})
