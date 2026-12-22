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
_CAMEL = re.compile(r"(?<=[a-zà-ÿ]{2})(?=[A-ZÀ-Þ])")  # UberRides, not iFood
# Tokens that say nothing about who the merchant is: TLDs and URL parts,
# company suffixes, card-processor prefixes and filler. "COM" alone used to match
# every .com sender.
_NOISE = frozenset(
    """com www http https net org gov edu ltda eireli epp mei inc llc
    cliente clientes pending help sub the and for que por para
    ifd pag tst ebn""".split()
)
# Sender parts that are not the merchant either.
_SENDER_NOISE = _NOISE | frozenset(
    """mail email mailer news info noreply reply naoresponder nao responder
    contato atendimento suporte support billing invoice invoices receipts
    payments pagamentos team hello notifications notification""".split()
)
# A run-together descriptor ("LOCALIZAFAST3DS") is searched by its leading
# parts too, since Gmail only matches whole words.
SQUASHED_MIN = 10
PREFIX_MIN = 6
PREFIX_MAX_TERMS = 7
QUERY_MAX_WORDS = 4
# Emails this many days before / after the charge date are searched.
DATE_WINDOW_BEFORE = 4
DATE_WINDOW_AFTER = 10


class ChargeKind:
    """A descriptor that names a kind of charge, not a merchant
    ("TAXADEEMBARQUE"). Its receipt comes from whoever issues that kind, so
    the finder searches those senders instead of the descriptor's words."""

    def __init__(self, label: str, descriptor: str, senders: str, subject: str):
        self.label = label
        self.descriptor = re.compile(descriptor, re.I)
        # Words of a From header (display name or domain) that mark such a sender.
        self.senders = tuple(senders.split())
        # Subject words that make such a sender's email worth listing even
        # with no attachment; a promotion or a login notice has none.
        self.subject = re.compile(subject, re.I)


# One entry per kind. A boarding fee is charged apart from the fare (award
# tickets especially), by the airline or its mileage programme.
CHARGE_KINDS = (
    ChargeKind(
        "airline",
        r"TAXA\s*DE\s*EMBARQUE",
        """latam gol voegol azul voeazul smiles tudoazul tap flytap avianca
        copaair aircanada airfrance klm iberia lufthansa emirates
        airlines airways aereas aéreas""",
        r"reserva|\bv[oô]o|passage[mn]|bilhete|e-?ticket|itiner[áa]rio|confirma[çc][ãa]o"
        r"|recibo|comprovante|flight|booking|receipt",
    ),
)


def charge_kind(description: Optional[str]) -> Optional[ChargeKind]:
    return next((k for k in CHARGE_KINDS if k.descriptor.search(description or "")), None)


# An airline that writes its booking code into the card descriptor
# ("AZULEW1PUD" = Azul + reservation EW1PUD): the booking email states the
# code, but often not the parcela (it shows the whole booking, fees included).
# Airline → sender words of its emails.
BOOKING_AIRLINES = {"AZUL": ("Azul", ("azul", "voeazul", "tudoazul"))}
_BOOKING_RE = re.compile(r"^(" + "|".join(BOOKING_AIRLINES) + r")\s*([A-Z0-9]{6})$", re.I)


def booking_code(description: Optional[str]) -> Optional[tuple[str, str]]:
    """(airline, booking code) when the descriptor is an airline's name
    followed by a 6-character reservation code, else None."""
    from . import statement_installments

    parsed = statement_installments.parse(description)
    stem = (parsed[0] if parsed else description or "").strip()
    m = _BOOKING_RE.match(stem)
    if not m:
        return None
    return BOOKING_AIRLINES[m.group(1).upper()][0], m.group(2).upper()


def _booking_senders(description: Optional[str]) -> tuple[str, ...]:
    """Sender words of the airline in a booking-code descriptor, else ()."""
    booking = booking_code(description)
    if not booking:
        return ()
    return next(senders for name, senders in BOOKING_AIRLINES.values() if name == booking[0])


def _tokens(text: Optional[str]) -> list[str]:
    """Alphabetic words of a descriptor or name, camelCase split, noise and
    1–2 letter fragments dropped, order kept, case-insensitively unique."""
    out: list[str] = []
    seen: set[str] = set()
    for run in _DROP_TOKENS.split(text or ""):
        for w in _CAMEL.split(run):
            lw = w.lower()
            if len(w) >= 3 and lw not in _NOISE and lw not in seen:
                seen.add(lw)
                out.append(w)
    return out


def _is_squashed(word: str) -> bool:
    return len(word) >= SQUASHED_MIN and (word.isupper() or word.islower())


def _prefixes(word: str) -> list[str]:
    """Leading parts of a run-together word, longest first:
    LOCALIZAFAST → LOCALIZAFAS … LOCALIZA … LOCALI."""
    top = min(len(word) - 1, PREFIX_MIN + PREFIX_MAX_TERMS - 1)
    return [word[:n] for n in range(top, PREFIX_MIN - 1, -1)]


def charge_words(description: Optional[str], alias: Optional[str] = None) -> list[str]:
    """Words that identify the merchant of a statement line: the alias (a
    readable name, when the user or a receipt gave one) first, then the
    descriptor's own words."""
    from . import statement_installments

    parsed = statement_installments.parse(description)
    stem = parsed[0] if parsed else (description or "")
    stem = stem.replace("-CT", " ")  # the issuer's cut mark, not a word
    booking = booking_code(description)
    if booking:
        stem = booking[0]  # "AZULEW1PUD" names Azul; the rest is a code
    out: list[str] = []
    seen: set[str] = set()
    for w in _tokens(alias) + _tokens(stem):
        if w.lower() not in seen:
            seen.add(w.lower())
            out.append(w)
    return out


def _window(date_iso: Optional[str]) -> str:
    """` after:… before:…` around the charge date; Gmail's `before:` is
    exclusive, so it is set one day past the last day wanted."""
    if not date_iso:
        return ""
    try:
        d = datetime.fromisoformat(date_iso[:10]).date()
    except ValueError:
        return ""
    from datetime import timedelta

    a = (d - timedelta(days=DATE_WINDOW_BEFORE)).strftime("%Y/%m/%d")
    b = (d + timedelta(days=DATE_WINDOW_AFTER + 1)).strftime("%Y/%m/%d")
    return f" after:{a} before:{b}"


def query_for_charge(
    description: str, date_iso: Optional[str], alias: Optional[str] = None
) -> Optional[str]:
    """Gmail query for one statement line by merchant words, OR-ed (a card
    descriptor rarely appears whole in the email), with the leading parts
    of run-together words added and a date window around the charge. A
    descriptor naming a kind of charge searches that kind's senders
    instead (`CHARGE_KINDS`). None when the descriptor names no merchant
    ("EC*CLIENTES")."""
    kind = charge_kind(description)
    booking = booking_code(description)
    if kind:
        # The descriptor's own words say what was charged, not by whom.
        terms = _tokens(alias)[:QUERY_MAX_WORDS]
        terms.append("from:(" + " OR ".join(kind.senders) + ")")
    elif booking:
        # Airline + booking code: the code finds the booking email; the
        # airline's senders catch one whose indexed text leaves it out.
        terms = _tokens(alias)[:QUERY_MAX_WORDS]
        terms.append(booking[1])
        terms.append("from:(" + " OR ".join(_booking_senders(description)) + ")")
    else:
        words = charge_words(description, alias)[:QUERY_MAX_WORDS]
        terms = list(words)
        for w in words:
            if _is_squashed(w):
                terms.extend(_prefixes(w))
    if not terms:
        return None
    q = "(" + " OR ".join(terms) + ")" if len(terms) > 1 else terms[0]
    return q + _window(date_iso)


def _amount_spellings(value: float) -> list[str]:
    """136.67 → "136,67", "136.67"; 1481.49 also with thousands marks."""
    whole, cents = f"{value:.2f}".split(".")
    out = [f"{whole},{cents}", f"{whole}.{cents}"]
    if len(whole) > 3:
        grouped = f"{int(whole):,}"
        out += [f"{grouped.replace(',', '.')},{cents}", f"{grouped}.{cents}"]
    return out


def amount_query_for_charge(txn: dict) -> Optional[str]:
    """Gmail query for one statement line by its value: any email in the
    window that states the amount (the bill amount, the native-currency
    amount, or a parcela's purchase total), whoever sent it."""
    spellings: list[str] = []
    for value in _targets(txn):
        for sp in _amount_spellings(value):
            if sp not in spellings:
                spellings.append(sp)
    if not spellings:
        return None
    return "(" + " OR ".join(f'"{sp}"' for sp in spellings) + ")" + _window(txn.get("date"))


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


# An image the HTML body shows by Content-ID and this small is part of the
# e-mail's layout (a logo, an icon), not the receipt. A photo sent inline
# from a phone is far larger, and a part marked as an attachment was
# attached on purpose: both stay attachments.
LAYOUT_IMAGE_MAX_BYTES = 150 * 1024


def _part_header(part: dict, name: str) -> str:
    for h in part.get("headers") or []:
        if (h.get("name") or "").lower() == name:
            return (h.get("value") or "").strip()
    return ""


def _is_layout_image(part: dict, mime: str, size: int, html: str) -> bool:
    if not mime.startswith("image/") or size >= LAYOUT_IMAGE_MAX_BYTES:
        return False
    if _part_header(part, "content-disposition").lower().startswith("attachment"):
        return False
    cid = _part_header(part, "content-id").strip("<>").lower()
    return bool(cid) and f"cid:{cid}" in html


def _attachments(message: dict) -> list[dict]:
    out: list[dict] = []
    html = (gmail_ingest.extract_html_body(message) or "").lower()

    def walk(part):
        body = part.get("body") or {}
        mime = (part.get("mimeType") or "").lower()
        fname = part.get("filename") or ""
        size = int(body.get("size") or 0)
        if (
            body.get("attachmentId")
            and (mime in IMPORTABLE_MIME or _ext_ok(fname))
            and not _is_layout_image(part, mime, size, html)
        ):
            out.append(
                {
                    "id": body["attachmentId"],
                    "filename": fname or f"attachment{IMPORTABLE_MIME.get(mime, '')}",
                    "mime": mime,
                    "size": size,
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
    The result then carries `duplicate_of` and no new rows. The e-mail is
    labelled only when the duplicate is certain (same e-mail, file name or
    reference number); a vendor + amount + date hit is a guess, and labelling
    would hide a second, separate purchase from the finder for good.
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
            if existing.get("certain"):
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

    if saved or any(d.get("certain") for d in dups):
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
# IOF + FX spread between the email and an international card line. A
# domestic line is billed in the e-mail's own currency: the amount must agree.
AMOUNT_TOLERANCE = 0.07
# Without a merchant word in the sender or subject, an amount found in some
# email is a lead, not a match: keep it under the pre-tick threshold.
NO_VENDOR_CAP = 0.65
MAX_PDF_PEEKS = 3  # per statement line
MAX_PDF_BYTES = 5 * 1024 * 1024
MAX_PDF_PAGES = 6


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


def _targets_with_slack(txn: dict) -> list[tuple[float, float]]:
    """Values an email may state for this line, each with how far the email
    may be off and still state it: the bill amount and the native-currency
    amount to the cent; for a parcela, the whole purchase give or take the
    rounding cents of the split (the parcela carrying the remainder is off
    by up to (n-1) cents, times n)."""
    from . import statement_installments

    raw = txn.get("raw_data") or {}
    vals: list[tuple[float, float]] = []
    for v in (txn.get("amount"), raw.get("original_amount")):
        try:
            f = abs(float(v))
            if f > 0:
                vals.append((f, 0.005))
        except (TypeError, ValueError):
            pass
    inst = statement_installments.parse(txn.get("description"))
    if inst and vals:
        n = inst[2]
        vals.append((round(vals[0][0] * n, 2), (n - 1) ** 2 * 0.01 + 0.005))
    return vals


def _targets(txn: dict) -> list[float]:
    """Values an email may state for this line: the bill amount, the
    native-currency amount, and for a parcela the whole purchase."""
    return [v for v, _ in _targets_with_slack(txn)]


def _is_domestic(txn: dict) -> bool:
    raw = txn.get("raw_data") or {}
    return raw.get("section") == "domestic" or (raw.get("original_currency") or "").upper() == "BRL"


def _amount_evidence(txn: dict, nums: list[float]) -> Optional[tuple[str, float]]:
    """("exact", number) when the email states one of the line's values;
    otherwise ("near", number) for the closest number within the IOF/FX
    tolerance, on a line that is not domestic; else None."""
    best, best_gap = None, None
    near_ok = not _is_domestic(txn)
    for t, slack in _targets_with_slack(txn):
        for n in nums:
            if abs(n - t) <= slack:
                return ("exact", n)
            gap = abs(n - t) / t
            if near_ok and gap <= AMOUNT_TOLERANCE and (best_gap is None or gap < best_gap):
                best, best_gap = ("near", n), gap
    return best


_ADDR = re.compile(r"<?([^\s<>@]+)@([^\s<>]+)>?")


def _sender_words(sender: Optional[str]) -> list[str]:
    """Merchant-bearing words of a From header: the display name and the
    domain labels. The mailbox name (noreply, billing…) and TLDs are not."""
    sender = sender or ""
    m = _ADDR.search(sender)
    display = sender[: m.start()] if m else sender
    domain = m.group(2) if m else ""
    words = [w.lower() for w in _DROP_TOKENS.split(f"{display} {domain}")]
    return [w for w in words if len(w) >= 3 and w not in _SENDER_NOISE]


def _vendor_evidence(words: list[str], summary: dict) -> Optional[str]:
    """The word tying this email to the merchant, or None. Either one of
    the line's words appears in the sender or subject, or a sender/subject
    word is the leading part of a run-together descriptor word
    ("localiza" for LOCALIZAFAST)."""
    sender = _sender_words(summary.get("from"))
    subject = [w.lower() for w in _DROP_TOKENS.split(summary.get("subject") or "") if len(w) >= 3]
    hay_words = set(sender) | {w for w in subject if w not in _NOISE}
    hay = " ".join(sender + subject)
    for w in (x.lower() for x in words):
        # Short words must match whole; longer ones may sit inside a word.
        if (len(w) >= 5 and w in hay) or w in hay_words:
            return w
    squashed = [x.lower() for x in words if _is_squashed(x)]
    for h in sorted(hay_words, key=len, reverse=True):
        floor = 5 if h in sender else PREFIX_MIN
        if len(h) >= floor and any(x != h and x.startswith(h) for x in squashed):
            return h
    return None


def _evidence(
    txn: dict, summary: dict, body: str, *, alias: Optional[str] = None, pdf_text: str = ""
) -> dict:
    """Score in [0, 1] with human-readable reasons, plus which kinds of
    evidence it rests on (`amount`, `vendor`)."""
    score = 0.0
    reasons: list[str] = []
    text = f"{summary.get('subject') or ''} {summary.get('snippet') or ''} {body}"
    best = _amount_evidence(txn, _numbers_in(text))
    where = ""
    if pdf_text and not (best and best[0] == "exact"):
        in_pdf = _amount_evidence(txn, _numbers_in(pdf_text))
        if in_pdf and (best is None or in_pdf[0] == "exact"):
            best, where = in_pdf, " in the PDF"
    if best and best[0] == "exact":
        score += 0.5
        reasons.append(f"amount {best[1]:.2f} found{where}")
    elif best:
        score += 0.3
        reasons.append(f"amount {best[1]:.2f} within {int(AMOUNT_TOLERANCE * 100)}%{where}")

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

    hit = _vendor_evidence(charge_words(txn.get("description"), alias), summary)
    kind = None
    if hit:
        score += 0.2
        reasons.append(f'"{hit}" in sender/subject')
    else:
        # A kind of charge has no merchant word; a sender that issues that
        # kind (an airline for a boarding fee) stands in for it.
        kind = charge_kind(txn.get("description"))
        senders = _sender_words(summary.get("from")) if kind else []
        hit = next((w for w in senders if w in kind.senders), None) if kind else None
        if hit:
            score += 0.2
            reasons.append(f'{kind.label} "{hit}" in sender')
        else:
            kind = None

    booking = booking_code(txn.get("description"))
    booked = False
    if booking:
        code = booking[1]
        if re.search(rf"\b{code}\b", f"{text} {pdf_text}", re.I):
            booked = True
            score += 0.5
            reasons.append(f"booking code {code} in email")

    if summary.get("attachments"):
        score += 0.1
        reasons.append("has attachment")
    if not hit:
        score = min(score, NO_VENDOR_CAP)
    return {
        "score": min(1.0, round(score, 2)),
        "reasons": reasons,
        "amount": bool(best),
        "vendor": bool(hit),
        # The line's booking code is in the email (`booking_code`).
        "booking": booked,
        # Set when the vendor evidence is only the kind of sender.
        "kind": kind,
    }


def score_candidate(
    txn: dict, summary: dict, body: str, *, alias: Optional[str] = None
) -> tuple[float, list[str]]:
    """Evidence score in [0, 1] with human-readable reasons."""
    ev = _evidence(txn, summary, body, alias=alias)
    return ev["score"], ev["reasons"]


def _pdf_text(service, summary: dict) -> str:
    """Text of the email's main PDF attachment, for amounts the body does
    not state (a rental contract, an invoice). Empty when there is no PDF,
    it is too large, it has no text layer, or anything fails."""
    pdfs = [
        a
        for a in summary.get("attachments") or []
        if (a.get("mime") == "application/pdf" or (a.get("filename") or "").lower().endswith(".pdf"))
        and 0 < int(a.get("size") or 0) <= MAX_PDF_BYTES
    ]
    att = preferred_attachment(pdfs)
    if not att:
        return ""
    try:
        import fitz  # PyMuPDF

        data = fetch_attachment(service, summary["id"], att["id"])
        with fitz.open(stream=data, filetype="pdf") as doc:
            pages = [doc[i].get_text() for i in range(min(len(doc), MAX_PDF_PAGES))]
        return _WS_RE.sub(" ", " ".join(pages))
    except Exception as e:  # noqa: BLE001
        logger.info("gmail find: could not read PDF of %s: %s", summary.get("id"), e)
        return ""


def find_for_transactions(
    statement: dict,
    indices: list[int],
    *,
    max_per_txn: int = 3,
    max_messages: int = 25,
    service=None,
) -> list[dict]:
    """[{index, query, amount_query, candidates:[summary + score + reasons],
    skipped}] per line. `query` is None for a descriptor with no merchant
    words; such a line is searched by amount only.

    Each line is searched twice, by merchant words and by amount. A message
    is listed when it states the amount, or when it comes from the merchant
    and has an attachment or a receipt word in its subject; `skipped` counts
    the ones found but dropped. A merchant-matched email whose body states
    no amount gets its PDF read for one. Messages and PDFs are fetched once per run and shared between
    lines."""
    from . import vendor_aliases

    service = service or gmail_ingest.get_service()
    if service is None:
        raise RuntimeError("Gmail isn't connected")
    txns = statement.get("transactions") or []
    label_id = _find_label_id(service, settings.gmail_processed_label)
    index = gmail_dedupe.ReceiptIndex.load()
    aliases = vendor_aliases.get_map()
    cache: dict[str, tuple[dict, str]] = {}
    pdf_cache: dict[str, str] = {}
    out = []
    for i in indices:
        if i < 0 or i >= len(txns):
            continue
        t = txns[i]
        alias = vendor_aliases.alias_for(t.get("description"), aliases)
        q = query_for_charge(t.get("description") or "", t.get("date"), alias)
        q = build_query(q) if q else None
        amount_q = amount_query_for_charge(t)
        amount_q = build_query(amount_q) if amount_q else None
        ids: list[str] = []
        error = None
        for query in (q, amount_q):
            if not query:
                continue
            try:
                found = gmail_ingest.list_message_ids(service, query, max_messages)
            except Exception as e:  # noqa: BLE001
                logger.warning("gmail find failed for line %s: %s", i, e)
                error = str(e)
                continue
            ids.extend(m for m in found if m not in ids)
        if error and not ids:
            out.append({"index": i, "query": q, "amount_query": amount_q, "candidates": [], "skipped": 0, "error": error})
            continue
        cands = []
        skipped = 0
        peeks = 0
        for mid in ids:
            if mid not in cache:
                msg = gmail_ingest.fetch_message(service, mid)
                summary, body = summarize(msg, label_id), _body_text(msg)
                summary["existing_receipt"] = index.find_for_email(summary, _amounts(summary, body))
                cache[mid] = (summary, body)
            summary, body = cache[mid]
            ev = _evidence(t, summary, body, alias=alias)
            if ev["vendor"] and not ev["amount"] and (mid in pdf_cache or peeks < MAX_PDF_PEEKS):
                if mid not in pdf_cache:
                    peeks += 1
                    pdf_cache[mid] = _pdf_text(service, summary)
                if pdf_cache[mid]:
                    ev = _evidence(t, summary, body, alias=alias, pdf_text=pdf_cache[mid])
            # Listed: the amount is there, or it is from the merchant and
            # could hold a receipt (an attachment, or a receipt word in the
            # subject). A merchant's verification code or survey is not.
            # For a kind of charge the sender is only the right sort, so
            # the subject must speak of that kind (a booking, a flight).
            subject_words = ev["kind"].subject if ev["kind"] else _RECEIPT_WORDS
            holds_receipt = bool(summary.get("attachments")) or bool(
                subject_words.search(summary.get("subject") or "")
            )
            if not (ev["amount"] or ev["booking"] or (ev["vendor"] and holds_receipt)):
                skipped += 1
                continue
            cands.append({**summary, "score": ev["score"], "reasons": ev["reasons"]})
        cands.sort(key=lambda c: (-c["score"], c.get("date") or ""))
        out.append(
            {
                "index": i,
                "query": q,
                "amount_query": amount_q,
                "candidates": cands[:max_per_txn],
                "skipped": skipped,
            }
        )
    return out


def _proves_another_purchase(receipt_id: int, statement_id: int, transaction_index: int) -> bool:
    """True when the receipt is matched, and none of its matches is on this
    line or on another parcela of the same installment purchase."""
    existing = db.get_receipt_by_id(receipt_id)
    if not existing or existing.get("match_status") != "matched":
        return False
    from . import statement_installments

    line = (statement_id, transaction_index)
    held = [
        (m["statement_id"], m["transaction_index"])
        for m in db.get_all_matches()
        if m["receipt_id"] == receipt_id
    ]
    if not held:
        return False
    statements = db.get_all_statements()
    return not any(
        h == line or statement_installments.same_purchase(statements, h, line) for h in held
    )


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
    row is matched to the line instead, provided it is still unmatched. One
    exception: when the duplicate is only a guess (vendor + amount + date) and
    that receipt already proves a different purchase, this is a second
    purchase and the e-mail is imported after all."""
    statement = db.get_statement_by_id(statement_id)
    if not statement:
        raise LookupError("Statement not found")
    txns = statement.get("transactions") or []
    if transaction_index < 0 or transaction_index >= len(txns):
        raise LookupError("transaction_index out of range")
    result = import_message(message_id, attachment_ids, service=service, force=force)
    dup = result.get("duplicate_of")
    if (
        dup
        and not result.get("receipts")
        and not dup.get("certain")
        and _proves_another_purchase(dup["receipt_id"], statement_id, transaction_index)
    ):
        result = import_message(message_id, attachment_ids, service=service, force=True)
        dup = None
    rows = result.get("receipts") or []
    usable = [r for r in rows if not (r.get("metadata") or {}).get("error")]
    match_id = None
    warning = None
    matched_existing = False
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
