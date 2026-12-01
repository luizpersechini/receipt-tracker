"""Report generation endpoints."""

import asyncio
import logging
from urllib.parse import quote

from fastapi import APIRouter, Body, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse, Response

from ..db import database as db
from ..schemas.reports import ExpenseReportRequest
from ..services import (
    expense_report_pdf,
    expense_report_xlsx,
    report_history,
    report_profile,
    report_users,
)
from ..services.fx_fetcher import fetch_rates, get_unique_currencies
from ..services.report_generator import generate_excel_report, generate_expense_report

router = APIRouter(prefix="/api", tags=["reports"])
logger = logging.getLogger(__name__)

XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


# ─── Report profile (saved header/footer fields for the PDF report) ─────────


@router.get("/report-profile")
async def get_report_profile():
    profile = await asyncio.to_thread(report_profile.load_profile)
    # `account_kinds` is read-only reference data for the accounts modal
    # (kind → label); it is not stored and is ignored on PUT.
    return JSONResponse({**profile, "account_kinds": report_profile.ACCOUNT_KINDS})


@router.put("/report-profile")
async def put_report_profile(patch: dict = Body(...)):
    try:
        saved = await asyncio.to_thread(report_profile.save_profile, patch)
        return JSONResponse(saved)
    except Exception as e:
        logger.exception("put_report_profile failed")
        raise HTTPException(status_code=500, detail=str(e))


# ─── Report users (roster of cardholders) ───────────────────────────────────


@router.get("/report-users")
async def list_report_users():
    users = await asyncio.to_thread(report_users.list_users)
    return JSONResponse({"users": users})


@router.post("/report-users")
async def create_report_user(data: dict = Body(...)):
    try:
        user = await asyncio.to_thread(report_users.create_user, data)
        return JSONResponse(user)
    except Exception as e:
        logger.exception("create_report_user failed")
        raise HTTPException(status_code=500, detail=str(e))


@router.put("/report-users/{user_id}")
async def update_report_user(user_id: int, patch: dict = Body(...)):
    user = await asyncio.to_thread(report_users.update_user, user_id, patch)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    return JSONResponse(user)


@router.delete("/report-users/{user_id}", status_code=204)
async def delete_report_user(user_id: int):
    ok = await asyncio.to_thread(report_users.delete_user, user_id)
    if not ok:
        raise HTTPException(status_code=404, detail="User not found")
    return Response(status_code=204)


@router.get("/statements/{statement_id}/guess-user")
async def guess_statement_user(statement_id: int):
    """Best-guess roster user for a statement, by cardholder name. Returns
    {user_id, nome} or {user_id: null} when nothing matches."""
    statement = await asyncio.to_thread(db.get_statement_by_id, statement_id)
    if not statement:
        raise HTTPException(status_code=404, detail="Statement not found")
    guessed = await asyncio.to_thread(report_users.guess_user_for_statement, statement)
    if not guessed:
        return JSONResponse({"user_id": None})
    return JSONResponse({"user_id": guessed.get("id"), "nome": guessed.get("nome")})


# ─── Combined expense-report PDF, built from a reconciled statement ─────────


@router.get("/statements/{statement_id}/report")
async def statement_report_pdf(
    statement_id: int,
    user_id: int | None = Query(None),
    vencimento: str | None = Query(None),
):
    """Build the combined 'Prestação de Contas' PDF (front-page summary +
    receipt-image grid) for one reconciled statement. `user_id` picks a
    roster user's profile; omitted → guess by cardholder name → global
    default. `vencimento` is the statement due date printed in the header."""
    try:
        pdf_bytes = await asyncio.to_thread(
            expense_report_pdf.build_statement_report, statement_id, user_id, vencimento
        )
        statement = await asyncio.to_thread(db.get_statement_by_id, statement_id)
        nome = await asyncio.to_thread(expense_report_pdf.cardholder_name, user_id, statement)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        logger.exception("statement_report_pdf failed")
        raise HTTPException(status_code=500, detail=str(e))

    fname = f"prestacao_contas_statement_{statement_id}.pdf"
    stmt_name = (statement or {}).get("filename") or f"statement {statement_id}"
    await asyncio.to_thread(
        report_history.record,
        pdf_bytes,
        kind="statement",
        title=f"Statement · {nome or stmt_name}",
        cardholder=nome,
        period=stmt_name,
        download_name=fname,
    )
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(fname)}"},
    )


@router.get("/statements/{statement_id}/report.xlsx")
async def statement_report_xlsx(
    statement_id: int,
    user_id: int | None = Query(None),
    vencimento: str | None = Query(None),
):
    """Build + stream the front-page expense table as an **editable .xlsx**
    (no receipt images). Same cardholder/profile/cost-center resolution as the
    PDF, so the spreadsheet matches it."""
    try:
        xlsx = await asyncio.to_thread(
            expense_report_xlsx.build_statement_xlsx, statement_id, user_id, vencimento
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        logger.exception("statement_report_xlsx failed")
        raise HTTPException(status_code=500, detail=str(e))
    fname = f"prestacao_contas_statement_{statement_id}.xlsx"
    return Response(
        content=xlsx,
        media_type=XLSX_MEDIA_TYPE,
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(fname)}"},
    )


@router.get("/statements/{statement_id}/report-rows")
async def statement_report_rows(
    statement_id: int,
    user_id: int | None = Query(None),
    vencimento: str | None = Query(None),
):
    """JSON view of the front-page expense table for the editable pre-export
    modal. Same resolution as the PDF (cardholder profile, GL accounts,
    cost-center default), so what you edit here is what the PDF prints."""
    try:
        view = await asyncio.to_thread(
            expense_report_pdf.report_rows_view, statement_id, user_id, vencimento
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        logger.exception("statement_report_rows failed")
        raise HTTPException(status_code=500, detail=str(e))
    return JSONResponse(view)


@router.get("/reports/reimbursement")
async def reimbursement_report_pdf(
    user_id: int | None = Query(None),
    date_from: str | None = Query(None),
    date_to: str | None = Query(None),
    currency: str | None = Query(None),
):
    """Build a reimbursement-only PDF (front-page form + receipt grid) from
    `reimbursement`-type receipts — no statement, no matching. Scope with
    optional date range + currency."""
    try:
        pdf_bytes = await asyncio.to_thread(
            expense_report_pdf.build_reimbursement_report,
            user_id,
            date_from,
            date_to,
            currency,
        )
        nome = await asyncio.to_thread(expense_report_pdf.cardholder_name, user_id, None)
        receipt_ids = await asyncio.to_thread(
            expense_report_pdf.reimbursement_receipt_ids, date_from, date_to, currency
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        logger.exception("reimbursement_report_pdf failed")
        raise HTTPException(status_code=500, detail=str(e))

    period = " to ".join([p for p in (date_from, date_to) if p]) or "all dates"
    await asyncio.to_thread(
        report_history.record,
        pdf_bytes,
        kind="reimbursement",
        title=f"Reimbursement · {nome or '—'}" + (f" · {currency}" if currency else ""),
        cardholder=nome,
        currency=currency or "",
        period=period,
        download_name="reembolso_despesas.pdf",
        receipt_ids=receipt_ids,
        user_id=user_id,
    )
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": "attachment; filename*=UTF-8''" + quote("reembolso_despesas.pdf")
        },
    )


# ─── Report history ─────────────────────────────────────────────────────────


@router.get("/report-history")
async def get_report_history():
    records = await asyncio.to_thread(report_history.list_history)
    return JSONResponse({"reports": records})


@router.get("/report-history/{report_id}/download")
async def download_report_history(report_id: int):
    rec = await asyncio.to_thread(report_history.get_record, report_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Report not found")
    pdf_bytes = await asyncio.to_thread(report_history.read_pdf, report_id)
    if pdf_bytes is None:
        raise HTTPException(status_code=404, detail="Report file missing")
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": "attachment; filename*=UTF-8''"
            + quote(rec.get("download_name") or f"report_{report_id}.pdf")
        },
    )


@router.delete("/report-history/{report_id}", status_code=204)
async def delete_report_history(report_id: int):
    rec = await asyncio.to_thread(report_history.get_record, report_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Report not found")
    ok = await asyncio.to_thread(report_history.delete_record, report_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Report not found")
    # Deleting a *completed* report would otherwise orphan its receipts as
    # `reimbursed` with no report behind them — revert them to `pending`.
    if rec.get("completed") and rec.get("receipt_ids"):
        await asyncio.to_thread(db.update_receipts_match_status, rec.get("receipt_ids"), "pending")
    return Response(status_code=204)


@router.post("/report-history/{report_id}/complete")
async def complete_report_history(report_id: int, body: dict = Body(default={})):
    """Mark a reimbursement report completed (or reopen it) and flip its
    receipts' status accordingly: `reimbursed` when completing, back to
    `pending` when reopening. Body: `{"completed": true|false}` (default true).
    """
    completed = bool(body.get("completed", True)) if isinstance(body, dict) else True
    rec = await asyncio.to_thread(report_history.set_completed, report_id, completed)
    if rec is None:
        raise HTTPException(status_code=404, detail="Report not found")
    status = "reimbursed" if completed else "pending"
    changed = await asyncio.to_thread(
        db.update_receipts_match_status, rec.get("receipt_ids") or [], status
    )
    return JSONResponse(
        {"success": True, "completed": completed, "status": status, "receipts_changed": changed}
    )


# ─── Reimbursement report membership editing ────────────────────────────────
# Add/remove reimbursement receipts on an issued report and re-issue the PDF.
# Invariant: a receipt is `reimbursed` iff it is a member of a *completed*
# report, and belongs to at most one report.


def _receipt_brief(r: dict | None) -> dict | None:
    """Compact receipt view for the report-detail UI (member rows + add pool)."""
    if not r:
        return None
    meta = expense_report_pdf._receipt_meta(r)
    return {
        "id": r.get("id"),
        "date": meta.get("date"),
        "vendor": meta.get("vendor_name") or r.get("description") or "Receipt",
        "amount": meta.get("total_amount"),
        "currency": (meta.get("currency") or "BRL"),
        "match_status": r.get("match_status"),
        "filename": r.get("filename"),  # for the thumbnail (/receipts/<filename>)
    }


def _ids_on_reports(exclude_id: int | None = None) -> set[int]:
    """Receipt ids that are a member of some report (single-membership guard).
    `exclude_id` skips one report (the one being edited)."""
    on: set[int] = set()
    for rec in report_history.list_history():
        if exclude_id is not None and int(rec.get("id", -1)) == int(exclude_id):
            continue
        for i in rec.get("receipt_ids") or []:
            on.add(int(i))
    return on


def _addable_pool() -> list[dict]:
    """Reimbursement-type receipts on no report — the 'add' picker's options."""
    on = _ids_on_reports()
    return [
        _receipt_brief(r)
        for r in db.get_receipts_by_type("reimbursement")
        if int(r.get("id")) not in on
    ]


@router.get("/report-history/{report_id}")
async def get_report_history_detail(report_id: int):
    """The report record + its member receipts + the addable pool (reimbursement
    receipts on no report), to drive the report-detail view."""
    rec = await asyncio.to_thread(report_history.get_record, report_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Report not found")

    def _detail():
        members = [
            _receipt_brief(db.get_receipt_by_id(int(i))) for i in rec.get("receipt_ids") or []
        ]
        return [m for m in members if m], _addable_pool()

    members, addable = await asyncio.to_thread(_detail)
    return JSONResponse({"report": rec, "receipts": members, "addable": addable})


@router.post("/report-history/{report_id}/receipts")
async def edit_report_membership(report_id: int, body: dict = Body(default={})):
    """Edit a reimbursement report's membership set: body `{add: [ids],
    remove: [ids]}`. Applies the status flips ONLY when the report is completed
    (add → `reimbursed`, remove → `pending`), sets `pdf_stale`. Returns the
    updated record + a `rejected` list (with reasons) + the refreshed view."""
    rec = await asyncio.to_thread(report_history.get_record, report_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Report not found")
    if rec.get("kind") != "reimbursement":
        raise HTTPException(status_code=400, detail="Only reimbursement reports support editing")
    add = [int(i) for i in (body.get("add") or [])]
    remove = [int(i) for i in (body.get("remove") or [])]

    def _apply():
        on_other = _ids_on_reports(exclude_id=report_id)
        current = {int(i) for i in rec.get("receipt_ids") or []}
        valid_add: list[int] = []
        rejected: list[dict] = []
        for i in add:
            if i in current:
                continue  # already a member — no-op
            r = db.get_receipt_by_id(i)
            if not r:
                rejected.append({"id": i, "reason": "receipt not found"})
            elif (r.get("expense_type") or "") != "reimbursement":
                rejected.append({"id": i, "reason": "not a reimbursement receipt"})
            elif i in on_other:
                rejected.append({"id": i, "reason": "already on another report"})
            else:
                valid_add.append(i)
        valid_remove = [i for i in remove if i in current]

        updated = report_history.update_membership(report_id, valid_add, valid_remove)
        # Status flips apply only on a *completed* report (truth-table).
        if updated.get("completed"):
            if valid_add:
                db.update_receipts_match_status(valid_add, "reimbursed")
            if valid_remove:
                db.update_receipts_match_status(valid_remove, "pending")

        members = [
            _receipt_brief(db.get_receipt_by_id(int(i))) for i in updated.get("receipt_ids") or []
        ]
        return updated, rejected, [m for m in members if m], _addable_pool()

    updated, rejected, members, addable = await asyncio.to_thread(_apply)
    return JSONResponse(
        {"report": updated, "rejected": rejected, "receipts": members, "addable": addable}
    )


@router.post("/report-history/{report_id}/reissue")
async def reissue_report(report_id: int):
    """Regenerate the PDF from the report's current `receipt_ids`, bump
    `version`, clear `pdf_stale`. 400 if the membership set is empty."""
    rec = await asyncio.to_thread(report_history.get_record, report_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Report not found")
    ids = rec.get("receipt_ids") or []
    if not ids:
        raise HTTPException(status_code=400, detail="Cannot re-issue an empty report")
    # Preserve the report's cardholder on re-issue. Newer records store user_id;
    # older ones only stored the cardholder name, so recover the roster user by
    # name — otherwise re-issue renders with the global-default profile instead
    # of the original cardholder.
    uid = rec.get("user_id")
    if uid is None and rec.get("cardholder"):
        name = rec["cardholder"].strip().lower()
        uid = next(
            (
                u["id"]
                for u in report_users.list_users()
                if (u.get("nome") or "").strip().lower() == name
            ),
            None,
        )
    try:
        pdf_bytes = await asyncio.to_thread(
            expense_report_pdf.build_reimbursement_report_from_ids, ids, uid
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.exception("reissue_report failed")
        raise HTTPException(status_code=500, detail=str(e))
    updated = await asyncio.to_thread(report_history.reissue, report_id, pdf_bytes)
    return JSONResponse({"report": updated})


@router.get("/report")
async def generate_report(currency: str = Query("BRL")):
    """Full reconciliation report with FX conversion."""
    try:
        receipts, statements = await asyncio.gather(
            asyncio.to_thread(db.get_all_receipts),
            asyncio.to_thread(db.get_all_statements),
        )
        target = currency.upper()
        currencies = get_unique_currencies(receipts)
        fx_rates = await asyncio.to_thread(fetch_rates, currencies, target) if currencies else {}
        report_path = await asyncio.to_thread(
            generate_excel_report,
            receipts,
            statements,
            target,
            fx_rates,
        )
        return FileResponse(
            report_path,
            media_type=XLSX_MEDIA_TYPE,
            filename=f"receipt_report_{target}.xlsx",
        )
    except Exception as e:
        logger.exception("generate_report failed")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/reports/expense")
async def create_expense_report(body: ExpenseReportRequest):
    """Generate a typed expense report."""
    try:
        report_type = body.report_type
        target = body.target_currency.upper()
        period_start = body.period_start
        period_end = body.period_end

        expense_type_filter = None if report_type == "all" else report_type
        receipts = await asyncio.to_thread(
            db.get_receipts_by_period,
            period_start,
            period_end,
            expense_type_filter,
        )

        currencies = get_unique_currencies(receipts)
        fx_rates = await asyncio.to_thread(fetch_rates, currencies, target) if currencies else {}

        matches_raw = await asyncio.to_thread(db.get_all_matches)
        matches = [
            {
                "receipt_id": m["receipt_id"],
                "transaction_date": m.get("transaction_data", {}).get("date"),
                "transaction_description": m.get("transaction_data", {}).get("description"),
                "transaction_amount": m.get("transaction_data", {}).get("amount"),
                "match_score": m.get("match_score") or 0,
            }
            for m in matches_raw
        ]

        report_path = await asyncio.to_thread(
            generate_expense_report,
            receipts,
            report_type,
            target,
            fx_rates,
            matches,
        )

        label = report_type.replace("_", " ").title()
        period_label = ""
        if period_start or period_end:
            period_label = f" {period_start or '...'} to {period_end or '...'}"
        await asyncio.to_thread(
            db.save_expense_report,
            f"{label} Report{period_label}",
            report_type,
            target,
            period_start,
            period_end,
        )

        return FileResponse(
            report_path,
            media_type=XLSX_MEDIA_TYPE,
            filename=f"expense_report_{report_type}_{target}.xlsx",
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("create_expense_report failed")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/reports/expense")
async def list_expense_reports():
    reports = await asyncio.to_thread(db.get_expense_reports)
    return JSONResponse({"reports": reports})
