"""Ad-hoc Gmail search + import: find receipt emails for any vendor and pull
them into the receipts table through the normal OCR pipeline.

Sits next to the Uber ingest (`gmail_ingest`) and reuses its OAuth client,
MIME helpers and processed label. Searches are read-only; an import writes
the attachment (or a PDF rendered from the email body) under
`settings.receipts_dir`, runs OCR like an upload would, and labels the
message `settings.gmail_processed_label` so it is hidden from later searches
unless the caller asks for imported messages too.
"""

from __future__ import annotations

import base64
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from ..config import settings
from ..db import database as db
from . import gmail_dedupe, gmail_ingest, gmail_vendors
from .uploads import safe_name

logger = logging.getLogger(__name__)

# Default scope: skip marketing and social mail (user's choice).
EXCLUDE_CATEGORIES = "-category:promotions -category:social"

# Attachment types the OCR pipeline can open.
IMPORTABLE_MIME = {
    "application/pdf": ".pdf",
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/heic": ".heic",
    "image/webp": ".webp",
}
MAX_RESULTS = 100
# Searches look this far back unless the query sets its own date operator.
DEFAULT_WINDOW_DAYS = 60
_DATE_OP = re.compile(r"\b(?:after|before|newer_than|older_than|newer|older):", re.I)


# ─── Query ───────────────────────────────────────────────────────────────────


def build_query(
    q: str,
    *,
    include_imported: bool = False,
    exclude_categories: bool = True,
    days: Optional[int] = None,
) -> str:
    parts = [q.strip()]
    if days and not _DATE_OP.search(q):
        parts.append(f"newer_than:{int(days)}d")
    if exclude_categories:
        parts.append(EXCLUDE_CATEGORIES)
    if not include_imported and settings.gmail_processed_label:
        parts.append(f"-label:{settings.gmail_processed_label}")
    return " ".join(p for p in parts if p)


_DROP_TOKENS = re.compile(r"[^A-Za-zÀ-ÿ]+")


def query_for_charge(description: str, date_iso: Optional[str]) -> str:
    """Gmail query for one statement line: the alphabetic words of the
    descriptor (≥3 chars, max 3), OR-ed because card descriptors carry
    noise tokens ("SUB", "COM") that rarely appear in the email, plus a
    date window around the charge that keeps the OR from matching too much."""
    words = [w for w in _DROP_TOKENS.split(description or "") if len(w) >= 3][:3]
    if len(words) > 1:
        q = "(" + " OR ".join(words) + ")"
    else:
        q = words[0] if words else (description or "").strip()
    if date_iso:
        try:
            d = datetime.fromisoformat(date_iso[:10]).date()
            from datetime import timedelta

            a = (d - timedelta(days=4)).strftime("%Y/%m/%d")
            b = (d + timedelta(days=7)).strftime("%Y/%m/%d")
            q = f"{q} after:{a} before:{b}"
        except ValueError:
            pass
    return q


# ─── Search ──────────────────────────────────────────────────────────────────


def _find_label_id(service, name: str) -> Optional[str]:
    """Label id by display name, without creating it."""
    try:
        labels = service.users().labels().list(userId="me").execute().get("labels", [])
    except Exception as e:  # noqa: BLE001
        logger.warning("gmail labels list failed: %s", e)
        return None
    for lbl in labels:
        if lbl.get("name") == name:
            return lbl.get("id")
    return None


def _attachments(message: dict) -> list[dict]:
    out: list[dict] = []

    def walk(part):
        body = part.get("body") or {}
        mime = (part.get("mimeType") or "").lower()
        fname = part.get("filename") or ""
        if body.get("attachmentId") and (mime in IMPORTABLE_MIME or _ext_ok(fname)):
            out.append(
                {
                    "id": body["attachmentId"],
                    "filename": fname or f"attachment{IMPORTABLE_MIME.get(mime, '')}",
                    "mime": mime,
                    "size": int(body.get("size") or 0),
                }
            )
        for sub in part.get("parts", []) or []:
            walk(sub)

    walk(message.get("payload") or {})
    return out


def _ext_ok(filename: str) -> bool:
    return Path(filename).suffix.lower() in set(IMPORTABLE_MIME.values())


def _message_date(message: dict) -> Optional[str]:
    ms = message.get("internalDate")
    try:
        return datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc).date().isoformat()
    except (TypeError, ValueError):
        return None


def summarize(message: dict, processed_label_id: Optional[str]) -> dict:
    return {
        "id": message.get("id"),
        "thread_id": message.get("threadId"),
        "date": _message_date(message),
        "from": gmail_ingest.header(message, "From"),
        "subject": gmail_ingest.header(message, "Subject"),
        "snippet": message.get("snippet"),
        "attachments": _attachments(message),
        "has_html": gmail_ingest.extract_html_body(message) is not None,
        "imported": bool(
            processed_label_id and processed_label_id in (message.get("labelIds") or [])
        ),
    }


# ─── Screening: already in the app? a receipt at all? ───────────────────────

_RECEIPT_WORDS = re.compile(
    r"receipt|recibo|invoice|fatura|comprovante|nota fiscal|nf-?e\b|payment|pagamento"
    r"|pedido|order\b|compra|purchase|cobran[cç]a|boleto",
    re.I,
)


def looks_like_receipt(summary: dict, amounts=()) -> tuple[bool, str]:
    """Local rule: a receipt-named attachment, or a receipt word in the
    subject together with an attachment or an amount somewhere in the mail."""
    atts = summary.get("attachments") or []
    if any(_PREFERRED_NAME.search(a.get("filename") or "") for a in atts):
        return True, "receipt-named attachment"
    if _RECEIPT_WORDS.search(summary.get("subject") or ""):
        if atts:
            return True, "receipt word in subject + attachment"
        if amounts:
            return True, "receipt word in subject + amount"
    return False, "no receipt word, attachment or amount"


def _amounts(summary: dict, body: str) -> list[float]:
    return _numbers_in(f"{summary.get('subject') or ''} {summary.get('snippet') or ''} {body}")


def _collect(service, query: str, n: int, label_id: Optional[str]) -> list[tuple[dict, str]]:
    """(summary, body text) for the first `n` messages matching `query`."""
    out = []
    for mid in gmail_ingest.list_message_ids(service, query, n):
        msg = gmail_ingest.fetch_message(service, mid)
        out.append((summarize(msg, label_id), _body_text(msg)))
    return out


def _judge_with_typesafe(summaries: list[dict]) -> None:
    """In place: let Jev overrule the local receipt verdict where it is
    confident. Any failure leaves the local verdicts untouched."""
    from . import typesafe_gmail_filter as tsf

    if not summaries or not tsf.is_enabled():
        return
    floor = float(settings.typesafe_min_confidence or 0.0)
    try:
        for i in range(0, len(summaries), tsf.MAX_MESSAGES):
            chunk = summaries[i : i + tsf.MAX_MESSAGES]
            for s, res in zip(chunk, tsf.judge(chunk)["results"]):
                if res["confidence"] >= floor:
                    s["receipt_like"] = res["is_receipt"]
                    s["receipt_reason"] = f"Jev: {res['verdict']} ({res['confidence']:.2f})"
    except Exception as e:  # noqa: BLE001 — TypeSafeError, bad payload, …
        logger.warning("typesafe gmail filter failed, keeping the local rule: %s", e)


def _screen(
    rows: list[tuple[dict, str]], *, include_imported: bool, show_all: bool
) -> tuple[list[dict], dict]:
    """Annotate each summary with `existing_receipt` and `receipt_like`, then
    drop what the caller didn't ask to see. Returns (summaries, hidden counts)."""
    index = gmail_dedupe.ReceiptIndex.load()
    hidden = {"in_app": 0, "not_receipt": 0}
    kept: list[dict] = []
    for summary, body in rows:
        amounts = _amounts(summary, body)
        summary["existing_receipt"] = index.find_for_email(summary, amounts)
        if summary["existing_receipt"] and not include_imported:
            hidden["in_app"] += 1
            continue
        summary["receipt_like"], summary["receipt_reason"] = looks_like_receipt(summary, amounts)
        kept.append(summary)
    _judge_with_typesafe(kept)
    if not show_all:
        hidden["not_receipt"] = sum(1 for s in kept if not s["receipt_like"])
        kept = [s for s in kept if s["receipt_like"]]
    return kept, hidden


def _labelled_ids(service, q: str, days: Optional[int]) -> list:
    """Ids of the e-mails matching `q` that this app already imported (they
    carry the processed label). The default search excludes them inside the
    Gmail query, so they never reach `_screen`; this is how they still get
    counted as "already in the app". Ids only — no message is fetched."""
    label = settings.gmail_processed_label
    if not label:
        return []
    query = f"{build_query(q, include_imported=True, days=days)} label:{label}"
    try:
        return gmail_ingest.list_message_ids(service, query, MAX_RESULTS)
    except Exception as e:  # noqa: BLE001 — a count must never fail the search
        logger.warning("gmail imported-count failed: %s", e)
        return []


def search(
    q: str,
    max_results: int = 25,
    *,
    include_imported: bool = False,
    days: Optional[int] = DEFAULT_WINDOW_DAYS,
    show_all: bool = False,
    service=None,
) -> dict:
    """Receipt e-mails matching `q`. By default: the last
    `DEFAULT_WINDOW_DAYS` days (unless `q` carries its own date operator),
    nothing already in the app, nothing that doesn't look like a receipt.
    `hidden` says how many results each filter removed."""
    service = service or gmail_ingest.get_service()
    if service is None:
        raise RuntimeError("Gmail isn't connected")
    query = build_query(q, include_imported=include_imported, days=days)
    n = max(1, min(int(max_results), MAX_RESULTS))
    label_id = _find_label_id(service, settings.gmail_processed_label)
    # Over-fetch: the filters below remove rows after the Gmail query ran.
    rows = _collect(service, query, min(MAX_RESULTS, n * 2), label_id)
    messages, hidden = _screen(rows, include_imported=include_imported, show_all=show_all)
    if not include_imported:
        hidden["in_app"] += len(_labelled_ids(service, q, days))
    return {"query": query, "messages": messages[:n], "hidden": hidden}


def check_vendors(
    *,
    days: Optional[int] = DEFAULT_WINDOW_DAYS,
    include_imported: bool = False,
    show_all: bool = False,
    per_vendor: int = 10,
    service=None,
) -> dict:
    """Run every saved vendor's query and return the new receipts, newest
    first, each tagged with the vendor it came from."""
    service = service or gmail_ingest.get_service()
    if service is None:
        raise RuntimeError("Gmail isn't connected")
    vendors = gmail_vendors.list_vendors()
    label_id = _find_label_id(service, settings.gmail_processed_label)
    rows: list[tuple[dict, str]] = []
    seen: set[str] = set()
    labelled: set[str] = set()
    errors: list[str] = []
    for v in vendors:
        query = build_query(v.get("query") or "", include_imported=include_imported, days=days)
        try:
            found = _collect(service, query, per_vendor, label_id)
            if not include_imported:
                labelled.update(_labelled_ids(service, v.get("query") or "", days))
        except Exception as e:  # noqa: BLE001 — one bad saved query mustn't sink the sweep
            logger.warning("gmail vendor check failed for %r: %s", v.get("name"), e)
            errors.append(f"{v.get('name')}: {e}")
            continue
        for summary, body in found:
            if summary["id"] in seen:
                continue
            seen.add(summary["id"])
            summary["vendor"] = v.get("name")
            rows.append((summary, body))
    messages, hidden = _screen(rows, include_imported=include_imported, show_all=show_all)
    hidden["in_app"] += len(labelled)
    messages.sort(key=lambda m: m.get("date") or "", reverse=True)
    return {"vendors": len(vendors), "messages": messages, "hidden": hidden, "errors": errors}


def learn_vendors_from_mailbox(max_messages: int = 100, *, service=None) -> dict:
    """Seed the saved-vendor list from e-mails already imported (the ones
    carrying the processed label), skipping the Uber sync's own senders."""
    service = service or gmail_ingest.get_service()
    if service is None:
        raise RuntimeError("Gmail isn't connected")
    if not settings.gmail_processed_label:
        return {"scanned": 0, "vendors": gmail_vendors.list_vendors()}
    query = f"label:{settings.gmail_processed_label} -from:uber.com"
    ids = gmail_ingest.list_message_ids(service, query, max(1, min(int(max_messages), 500)))
    for mid in ids:
        gmail_vendors.record_import(
            gmail_ingest.header(gmail_ingest.fetch_message(service, mid), "From"), count=False
        )
    return {"scanned": len(ids), "vendors": gmail_vendors.list_vendors()}


# ─── Import ──────────────────────────────────────────────────────────────────


_PREFERRED_NAME = re.compile(r"receipt|recibo|comprovante|nota|nf-?e|fatura|invoice", re.I)


def preferred_attachment(atts: list[dict]) -> Optional[dict]:
    """One email, one receipt: when a message carries several importable
    files (Anthropic sends invoice + receipt PDFs for the same charge), pick
    the one whose name says "receipt" (then invoice-ish names), else the
    first. Callers that want more pass explicit attachment ids."""
    if not atts:
        return None
    for pat in (r"receipt|recibo|comprovante", r"nota|nf-?e|fatura|invoice"):
        for a in atts:
            if re.search(pat, a.get("filename") or "", re.I):
                return a
    return atts[0]


def fetch_attachment(service, msg_id: str, att_id: str) -> bytes:
    res = (
        service.users()
        .messages()
        .attachments()
        .get(userId="me", messageId=msg_id, id=att_id)
        .execute()
    )
    return base64.urlsafe_b64decode(res.get("data") or "")


def _save_rows(
    filename: str,
    filepath: Path,
    items: list[dict],
    description: str,
    extra: Optional[dict] = None,
) -> list[dict]:
    """Persist OCR output like the upload endpoint: one row per detected
    receipt, crops saved as their own PNGs. `extra` is merged into every
    row's metadata (the Gmail message id and sender, for later dedupe)."""
    if not items:
        items = [
            {
                "metadata": {"vendor_name": "Unknown", "category": "other", "error": "no receipt"},
                "crop": None,
            }
        ]
    stem = Path(filename).stem
    saved = []
    for i, item in enumerate(items):
        meta = item["metadata"]
        if extra:
            meta.update(extra)
        crop = item.get("crop")
        if crop is not None:
            row_filename = f"{stem}_seg{i + 1}.png"
            row_path = settings.receipts_dir / row_filename
            crop.save(str(row_path), "PNG", optimize=True)
        else:
            row_filename, row_path = filename, filepath
        rid = db.save_receipt(row_filename, str(row_path), meta, description)
        saved.append({"receipt_id": rid, "filename": row_filename, "metadata": meta})
    return saved


def _ocr(filepath: Path) -> list[dict]:
    from .llm_processor import process_with_segments
    from .pdf_render import is_pdf

    # An e-mailed PDF is one receipt per page (page 1 is rasterised by the
    # pipeline); photos go through the segmenter like any upload.
    return process_with_segments(str(filepath), skip_segmentation=is_pdf(str(filepath)))


def _is_blank_vendor(name) -> bool:
    return not str(name or "").strip() or str(name).strip().lower() == "unknown"


def _ingest_file(
    filename: str,
    path: Path,
    description: str,
    extra: dict,
    index: Optional[gmail_dedupe.ReceiptIndex],
    vendor: Optional[dict],
) -> tuple[list[dict], list[dict]]:
    """OCR one saved file → (rows saved, duplicates skipped). When every
    receipt on it is already in the app the file is removed again."""
    items = _ocr(path)
    dups: list[dict] = []
    if index is not None and items:
        fresh = []
        for item in items:
            hit = index.find_for_receipt(item.get("metadata") or {})
            if hit:
                dups.append(hit)
            else:
                fresh.append(item)
        if dups and not fresh:
            path.unlink(missing_ok=True)
            return [], dups
        items = fresh
    if vendor:
        for item in items:
            meta = item.get("metadata") or {}
            if not meta.get("error") and (
                vendor.get("name_locked") or _is_blank_vendor(meta.get("vendor_name"))
            ):
                meta["vendor_name"] = vendor["name"]
    return _save_rows(filename, path, items, description, extra), dups


def import_message(
    msg_id: str,
    attachment_ids: Optional[list[str]] = None,
    *,
    service=None,
    force: bool = False,
) -> dict:
    """Import one email as receipt row(s).

    With attachments (the given ids, or the preferred one when None): each
    file is saved and OCR'd. Without any: the HTML body is rendered to a PDF
    and OCR'd. The message is then labelled as processed.

    Duplicate guard (skipped with `force`): an e-mail whose receipt is
    already in the app is not imported — before OCR when the e-mail itself
    gives it away, after OCR when vendor, total and date match a stored row.
    The result then carries `duplicate_of` and no new rows; the e-mail is
    still labelled so it stops showing up.
    """
    service = service or gmail_ingest.get_service()
    if service is None:
        raise RuntimeError("Gmail isn't connected")
    message = gmail_ingest.fetch_message(service, msg_id)
    sender = gmail_ingest.header(message, "From") or ""
    index = None if force else gmail_dedupe.ReceiptIndex.load()
    if index is not None:
        summary = summarize(message, None)
        existing = index.find_for_email(summary, _amounts(summary, _body_text(message)))
        if existing:
            _mark_processed(service, msg_id)
            return {
                "message_id": msg_id,
                "files": [],
                "receipts": [],
                "duplicate_of": existing,
                "duplicates": [existing],
            }
    vendor = gmail_vendors.match_sender(sender)
    extra = {"gmail_message_id": msg_id, "gmail_from": sender}
    subject = gmail_ingest.header(message, "Subject") or ""
    description = f"Gmail: {subject}"[:200] if subject else "Gmail"
    settings.receipts_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")

    atts = _attachments(message)
    if attachment_ids is not None:
        wanted = set(attachment_ids)
        atts = [a for a in atts if a["id"] in wanted]
    else:
        # Default = one receipt per email, not every file it carries.
        pick = preferred_attachment(atts)
        atts = [pick] if pick else []

    saved: list[dict] = []
    files: list[str] = []
    dups: list[dict] = []
    if atts:
        for k, a in enumerate(atts, 1):
            data = fetch_attachment(service, msg_id, a["id"])
            if not data:
                continue
            name = safe_name(a["filename"]) or f"attachment{k}"
            if not Path(name).suffix:
                name += IMPORTABLE_MIME.get(a["mime"], ".bin")
            filename = f"gmail_{ts}_{k}_{name}"
            path = settings.receipts_dir / filename
            path.write_bytes(data)
            rows, skipped = _ingest_file(filename, path, description, extra, index, vendor)
            dups.extend(skipped)
            if rows:
                files.append(filename)
                saved.extend(rows)
    else:
        html = gmail_ingest.extract_html_body(message)
        if not html:
            raise ValueError("Email has no importable attachment and no HTML body")
        from . import receipt_pdf

        if not receipt_pdf.is_available():
            raise RuntimeError(
                "PDF rendering (WeasyPrint) is unavailable — cannot import a body-only email"
            )
        pdf = receipt_pdf.render_html_to_pdf(html)
        filename = f"gmail_{ts}_{safe_name(subject)[:60] or 'email'}.pdf"
        path = settings.receipts_dir / filename
        path.write_bytes(pdf)
        rows, skipped = _ingest_file(filename, path, description, extra, index, vendor)
        dups.extend(skipped)
        if rows:
            files.append(filename)
            saved.extend(rows)

    if saved or dups:
        _mark_processed(service, msg_id)
    usable = [r for r in saved if not (r.get("metadata") or {}).get("error")]
    if usable:
        try:
            gmail_vendors.record_import(sender, usable[0]["metadata"].get("vendor_name") or "")
        except Exception as e:  # noqa: BLE001 — bookkeeping must never fail an import
            logger.warning("could not record gmail vendor for %s: %s", msg_id, e)
    return {
        "message_id": msg_id,
        "files": files,
        "receipts": saved,
        "duplicate_of": dups[0] if dups and not saved else None,
        "duplicates": dups,
    }


def _mark_processed(service, msg_id: str) -> None:
    try:
        label_id = gmail_ingest._get_or_create_label_id(service, settings.gmail_processed_label)
        service.users().messages().modify(
            userId="me", id=msg_id, body={"addLabelIds": [label_id]}
        ).execute()
    except Exception as e:  # noqa: BLE001
        logger.warning("could not label %s as processed: %s", msg_id, e)


# ─── Per-transaction receipt finder ──────────────────────────────────────────
#
# "Find receipts in Gmail" on the reconcile board: for each open statement
# line run the charge query, score every email by amount / date / vendor /
# attachment evidence, and hand back ranked candidates. Import + match is a
# separate, explicit step (`import_and_match`).

_NUM_RE = re.compile(r"(?<![\w.,])\d{1,3}(?:[.,]\d{3})*(?:[.,]\d{2})(?![\w])|(?<![\w.,])\d+[.,]\d{2}(?![\w])")
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
AMOUNT_TOLERANCE = 0.07  # IOF + FX spread between the email and the card line
DATE_WINDOW_BEFORE = 4
DATE_WINDOW_AFTER = 7


def _body_text(message: dict) -> str:
    text = gmail_ingest.extract_plain_body(message)
    if not text:
        html_ = gmail_ingest.extract_html_body(message) or ""
        import html as _html

        text = _html.unescape(_TAG_RE.sub(" ", html_))
    return _WS_RE.sub(" ", text or "")


def _numbers_in(text: str) -> list[float]:
    from .money import parse_money

    out = []
    for m in _NUM_RE.finditer(text or ""):
        v = parse_money(m.group(0))
        if v is not None and v > 0:
            out.append(float(v))
    return out


def _targets(txn: dict) -> list[float]:
    raw = txn.get("raw_data") or {}
    vals = []
    for v in (txn.get("amount"), raw.get("original_amount")):
        try:
            f = abs(float(v))
            if f > 0:
                vals.append(f)
        except (TypeError, ValueError):
            pass
    return vals


def score_candidate(txn: dict, summary: dict, body: str) -> tuple[float, list[str]]:
    """Evidence score in [0, 1] with human-readable reasons."""
    score = 0.0
    reasons: list[str] = []
    nums = _numbers_in(f"{summary.get('subject') or ''} {summary.get('snippet') or ''} {body}")
    best = None
    for t in _targets(txn):
        for n in nums:
            if abs(n - t) < 0.005:
                best = ("exact", t)
                break
            if abs(n - t) / t <= AMOUNT_TOLERANCE and (best is None or best[0] != "exact"):
                best = ("near", n)
        if best and best[0] == "exact":
            break
    if best and best[0] == "exact":
        score += 0.5
        reasons.append(f"amount {best[1]:.2f} found")
    elif best:
        score += 0.3
        reasons.append(f"amount {best[1]:.2f} within {int(AMOUNT_TOLERANCE * 100)}%")

    try:
        from datetime import date

        gap = abs((date.fromisoformat((summary.get("date") or "")[:10]) - date.fromisoformat((txn.get("date") or "")[:10])).days)
        if gap <= 2:
            score += 0.2
            reasons.append(f"{gap} day(s) apart")
        elif gap <= DATE_WINDOW_AFTER:
            score += 0.1
            reasons.append(f"{gap} days apart")
    except ValueError:
        pass

    words = [w.lower() for w in _DROP_TOKENS.split(txn.get("description") or "") if len(w) >= 3]
    hay = f"{summary.get('from') or ''} {summary.get('subject') or ''}".lower()
    hit = next((w for w in words if w in hay), None)
    if hit:
        score += 0.2
        reasons.append(f'"{hit}" in sender/subject')

    if summary.get("attachments"):
        score += 0.1
        reasons.append("has attachment")
    return min(1.0, round(score, 2)), reasons


def find_for_transactions(
    statement: dict,
    indices: list[int],
    *,
    max_per_txn: int = 3,
    max_messages: int = 15,
    service=None,
) -> list[dict]:
    """[{index, query, candidates:[summary + score + reasons]}] per line.
    Messages are fetched once per run and shared between lines."""
    service = service or gmail_ingest.get_service()
    if service is None:
        raise RuntimeError("Gmail isn't connected")
    txns = statement.get("transactions") or []
    label_id = _find_label_id(service, settings.gmail_processed_label)
    index = gmail_dedupe.ReceiptIndex.load()
    cache: dict[str, tuple[dict, str]] = {}
    out = []
    for i in indices:
        if i < 0 or i >= len(txns):
            continue
        t = txns[i]
        q = build_query(query_for_charge(t.get("description") or "", t.get("date")))
        try:
            ids = gmail_ingest.list_message_ids(service, q, max_messages)
        except Exception as e:  # noqa: BLE001
            logger.warning("gmail find failed for line %s: %s", i, e)
            out.append({"index": i, "query": q, "candidates": [], "error": str(e)})
            continue
        cands = []
        for mid in ids:
            if mid not in cache:
                msg = gmail_ingest.fetch_message(service, mid)
                summary, body = summarize(msg, label_id), _body_text(msg)
                summary["existing_receipt"] = index.find_for_email(summary, _amounts(summary, body))
                cache[mid] = (summary, body)
            summary, body = cache[mid]
            score, reasons = score_candidate(t, summary, body)
            cands.append({**summary, "score": score, "reasons": reasons})
        cands.sort(key=lambda c: (-c["score"], c.get("date") or ""))
        out.append({"index": i, "query": q, "candidates": cands[:max_per_txn]})
    return out


def import_and_match(
    statement_id: int,
    transaction_index: int,
    message_id: str,
    attachment_ids: Optional[list[str]] = None,
    *,
    service=None,
    force: bool = False,
) -> dict:
    """Import the email, then pair its first usable receipt row with the
    statement line as a manual match. Extra rows (multi-receipt pages)
    stay unmatched on the board.

    When the receipt is already in the app nothing is imported: the existing
    row is matched to the line instead, provided it is still unmatched."""
    statement = db.get_statement_by_id(statement_id)
    if not statement:
        raise LookupError("Statement not found")
    txns = statement.get("transactions") or []
    if transaction_index < 0 or transaction_index >= len(txns):
        raise LookupError("transaction_index out of range")
    result = import_message(message_id, attachment_ids, service=service, force=force)
    rows = result.get("receipts") or []
    usable = [r for r in rows if not (r.get("metadata") or {}).get("error")]
    match_id = None
    warning = None
    matched_existing = False
    dup = result.get("duplicate_of")
    if dup and not rows:
        existing = db.get_receipt_by_id(dup["receipt_id"])
        status = (existing or {}).get("match_status") or "pending"
        if existing and status in ("pending", "unmatched"):
            usable = [{"receipt_id": existing["id"]}]
            matched_existing = True
        else:
            warning = (
                f"already in the app as receipt #{dup['receipt_id']} ({status}) — "
                "not imported or matched again"
            )
    if not usable and rows:
        # OCR failed on every row: keep the rows (re-run OCR from the table)
        # but don't pin a broken receipt to the line.
        warning = f"imported but not matched — OCR error: {rows[0]['metadata'].get('error')}"
    if usable:
        rid = usable[0]["receipt_id"]
        match_id = db.save_match(
            rid,
            statement_id,
            txns[transaction_index],
            None,
            match_kind="manual",
            transaction_index=transaction_index,
        )
        db.update_receipt_match_status(rid, "matched")
        # A parcela's receipt also covers the purchase's other open parcelas.
        from . import statement_installments, vendor_aliases

        statement_installments.apply_carry_over()
        # A squashed descriptor takes the receipt's vendor as its name.
        vendor_aliases.learn_current()
    return {
        **result,
        "statement_id": statement_id,
        "transaction_index": transaction_index,
        "match_id": match_id,
        "matched_existing": matched_existing,
        "warning": warning,
    }
