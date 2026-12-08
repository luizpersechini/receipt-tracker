"""Vendor aliases: readable names for truncated statement descriptors."""

import asyncio

from fastapi import APIRouter, Body, HTTPException, Query
from fastapi.responses import JSONResponse

from ..services import vendor_aliases

router = APIRouter(prefix="/api/vendor-aliases", tags=["vendor-aliases"])


@router.get("")
async def list_vendor_aliases():
    rows = await asyncio.to_thread(vendor_aliases.list_aliases)
    return JSONResponse({"aliases": rows})


@router.put("")
async def set_vendor_alias(body: dict = Body(...)):
    """Name a descriptor (`{descriptor, alias}`). The alias applies to every
    statement line with that descriptor and is never replaced by a learned
    one. A blank alias clears it."""
    descriptor = body.get("descriptor") if isinstance(body, dict) else None
    alias = body.get("alias") if isinstance(body, dict) else None
    if not isinstance(descriptor, str) or not vendor_aliases.key_for(descriptor):
        raise HTTPException(status_code=422, detail="descriptor is required")
    if alias is not None and not isinstance(alias, str):
        raise HTTPException(status_code=422, detail="alias must be text")
    if alias and len(alias.strip()) > vendor_aliases.MAX_ALIAS_LEN:
        raise HTTPException(status_code=422, detail="Alias is too long")
    saved = await asyncio.to_thread(vendor_aliases.set_alias, descriptor, alias)
    return JSONResponse(
        {"success": True, "key": vendor_aliases.key_for(descriptor), "alias": saved}
    )


@router.delete("", status_code=200)
async def delete_vendor_alias(descriptor: str = Query(...)):
    if not vendor_aliases.key_for(descriptor):
        raise HTTPException(status_code=422, detail="descriptor is required")
    await asyncio.to_thread(vendor_aliases.set_alias, descriptor, None)
    return JSONResponse({"success": True})
