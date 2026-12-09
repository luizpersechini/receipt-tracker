"""Is this e-mail's receipt already in the app?

The Gmail `rt-processed` label only knows about e-mails this app imported
from Gmail. Receipts that arrived another way (upload, folder scan, a
statement-driven import of a sibling e-mail) leave the message unlabelled,
so searches kept offering them again. This module answers the question from
the receipts table instead, with evidence ordered from certain to likely:

  message id   the row was imported from this very message
  file name    an attachment's name is inside a stored file name
               ("Receipt-2395-1174-8664.pdf" → "receipt_…_Receipt-2395-…")
  reference    a reference number in the subject ("#2395-1174-8664")
               appears in a stored file name, description or OCR text
  content      same amount to the cent, dated within 3 days of the e-mail,
               and a word of the stored vendor is in the sender/subject

`find_for_receipt` is the after-OCR variant: same vendor, total and date.

Pure lookups — nothing here writes.
"""

from __future__ import annotations

import json
import re
from datetime import date
from typing import Optional

from ..db import database as db

EMAIL_DATE_WINDOW_DAYS = 3
# Reasons that identify the very same document. The other two ("same amount,
# date and vendor", "same vendor, total and date") are a guess that two
# separate purchases can also satisfy: parking at R$20 on consecutive days.
CERTAIN_REASONS = frozenset({"same e-mail", "same file name", "same reference number"})
RECEIPT_DATE_WINDOW_DAYS = 1

_NORM = re.compile(r"[^a-z0-9]+")
# The app's own filename prefix: receipt_20260820_171043_, gmail_20261102_200336_1_
_APP_PREFIX = re.compile(r"^(?:receipt|gmail|statement)_\d{8}_\d{6}_(?:\d+_)?", re.I)
_REF_RE = re.compile(r"[A-Za-z0-9]{2,}(?:[-/.][A-Za-z0-9]{2,})+|\d{8,}")
_DATE_LIKE = re.compile(r"^(?:\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4})$")
_WORD = re.compile(r"[A-Za-zÀ-ÿ]{4,}")
_GENERIC_WORDS = {
    "ltda", "brasil", "brazil", "pagamentos", "pagamento", "payments", "payment",
    "store", "loja", "company", "servicos", "serviços", "comercio", "comércio",
    "unknown", "receipt", "recibo", "invoice", "from", "your", "inc", "corp",
}  # fmt: skip


def _norm(s) -> str:
    return _NORM.sub("", str(s or "").lower())


def _iso(s) -> Optional[date]:
    try:
        return date.fromisoformat(str(s or "")[:10])
    except ValueError:
        return None


def _num(v) -> Optional[float]:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f > 0 else None


def vendor_words(name) -> set[str]:
    return {w.lower() for w in _WORD.findall(str(name or ""))} - _GENERIC_WORDS


def reference_patterns(subject: str) -> list[re.Pattern]:
    """Reference-looking tokens in a subject, as separator-tolerant regexes.

    A token needs ≥4 digits and ≥8 characters and must not be a date. The
    regex keeps the token's alphanumeric groups in order with up to two
    non-alphanumerics between them, bounded on both sides — so "2395-1174-8664"
    finds "2395 1174 8664" but not a digit run inside a longer number."""
    out = []
    for m in _REF_RE.finditer(subject or ""):
        tok = m.group(0)
        if _DATE_LIKE.match(tok):
            continue
        flat = _norm(tok)
        if len(flat) < 8 or sum(c.isdigit() for c in flat) < 4:
            continue
        groups = [re.escape(g) for g in re.split(r"[^A-Za-z0-9]+", tok) if g]
        out.append(
            re.compile(r"(?<![A-Za-z0-9])" + r"[\W_]{0,2}".join(groups) + r"(?![A-Za-z0-9])", re.I)
        )
    return out


def _attachment_key(filename: str) -> Optional[str]:
    """Normalised attachment stem, or None when too generic to identify a
    document ("invoice.pdf", "fatura_2026.pdf")."""
    stem = _norm(re.sub(r"\.[A-Za-z0-9]{2,5}$", "", filename or ""))
    if len(stem) >= 12 and sum(c.isdigit() for c in stem) >= 4:
        return stem
    return None


class ReceiptIndex:
    """Snapshot of the receipts table shaped for duplicate lookups."""

    def __init__(self, receipts: list[dict]):
        self.rows = []
        for r in receipts:
            try:
                meta = json.loads(r.get("metadata") or "{}")
            except (TypeError, ValueError):
                meta = {}
            if not isinstance(meta, dict):
                meta = {}
            fname = _APP_PREFIX.sub("", str(r.get("filename") or ""))
            self.rows.append(
                {
                    "id": r.get("id"),
                    "fname_norm": _norm(fname),
                    "haystack": " ".join(
                        [fname, str(r.get("description") or ""), str(meta.get("ocr_text") or "")]
                    ),
                    "vendor": str(meta.get("vendor_name") or ""),
                    "words": vendor_words(meta.get("vendor_name")),
                    "date": _iso(meta.get("date")),
                    "total": _num(meta.get("total_amount")),
                    "currency": str(meta.get("currency") or "").upper(),
                    "match_status": r.get("match_status"),
                    "gmail_message_id": meta.get("gmail_message_id"),
                }
            )

    @classmethod
    def load(cls) -> "ReceiptIndex":
        return cls(db.get_all_receipts())

    @staticmethod
    def _hit(row: dict, reason: str) -> dict:
        return {
            "receipt_id": row["id"],
            "vendor": row["vendor"],
            "date": row["date"].isoformat() if row["date"] else None,
            "amount": row["total"],
            "currency": row["currency"] or None,
            "match_status": row["match_status"],
            "reason": reason,
            "certain": reason in CERTAIN_REASONS,
        }

    def find_for_email(self, summary: dict, amounts=()) -> Optional[dict]:
        """Receipt row this e-mail would duplicate, or None. `summary` is a
        `gmail_search.summarize` dict; `amounts` are the money figures found
        in its subject, snippet and body."""
        mid = summary.get("id")
        if mid:
            for row in self.rows:
                if row["gmail_message_id"] == mid:
                    return self._hit(row, "same e-mail")

        keys = [k for k in (_attachment_key(a.get("filename")) for a in summary.get("attachments") or []) if k]
        if keys:
            for row in self.rows:
                if any(k in row["fname_norm"] for k in keys):
                    return self._hit(row, "same file name")

        refs = reference_patterns(summary.get("subject") or "")
        if refs:
            for row in self.rows:
                if any(p.search(row["haystack"]) for p in refs):
                    return self._hit(row, "same reference number")

        when = _iso(summary.get("date"))
        amounts = [a for a in amounts if a and a > 0]
        if when and amounts:
            hay = f"{summary.get('from') or ''} {summary.get('subject') or ''}".lower()
            for row in self.rows:
                if row["total"] is None or row["date"] is None or not row["words"]:
                    continue
                if abs((when - row["date"]).days) > EMAIL_DATE_WINDOW_DAYS:
                    continue
                if not any(abs(a - row["total"]) < 0.005 for a in amounts):
                    continue
                if any(w in hay for w in row["words"]):
                    return self._hit(row, "same amount, date and vendor")
        return None

    def find_for_receipt(self, meta: dict) -> Optional[dict]:
        """After OCR: an existing row with the same vendor, total and date."""
        total, when = _num(meta.get("total_amount")), _iso(meta.get("date"))
        words = vendor_words(meta.get("vendor_name"))
        flat = _norm(meta.get("vendor_name"))
        cur = str(meta.get("currency") or "").upper()
        if total is None or when is None or not flat:
            return None
        for row in self.rows:
            if row["total"] is None or row["date"] is None:
                continue
            if abs(row["total"] - total) >= 0.005:
                continue
            if abs((when - row["date"]).days) > RECEIPT_DATE_WINDOW_DAYS:
                continue
            if cur and row["currency"] and cur != row["currency"]:
                continue
            other = _norm(row["vendor"])
            same_vendor = bool(words & row["words"]) or (
                len(flat) >= 4 and len(other) >= 4 and (flat in other or other in flat)
            )
            if same_vendor:
                return self._hit(row, "same vendor, total and date")
        return None
