"""Saved Gmail vendors: senders whose receipts always arrive by e-mail.

Each entry is a named, editable Gmail query (by default built from the
sender), so the search card can offer one-click vendor searches and a
"check all" sweep instead of retyping vendor words. Entries are learned
from successful imports and can be added, renamed or removed by hand.

Stored locally in `data/gmail_vendors.json`; nothing here calls Gmail.

Shape: {"id", "name", "query", "sender_email", "sender_name",
        "name_locked", "imports", "last_import_at", "created_at"}

`name_locked` is set once the user renames an entry: from then on receipts
imported from that sender take the saved name. Until then the saved name
only fills in when OCR found no vendor at all, because an auto-learned name
for a shared sender (PayPal, a payment processor) would mislabel receipts.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from email.utils import parseaddr
from pathlib import Path
from typing import Optional

from ..config import settings
from .json_store import locked, write_json

logger = logging.getLogger(__name__)


def _path() -> Path:
    return settings.data_dir / "gmail_vendors.json"


def _read() -> list[dict]:
    try:
        data = json.loads(_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as e:
        logger.warning("gmail_vendors.json unreadable (%s) — starting empty", e)
        return []
    return [v for v in data if isinstance(v, dict)] if isinstance(data, list) else []


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def parse_sender(from_header: Optional[str]) -> tuple[str, str]:
    """("Anthropic, PBC", "invoice+statements@stripe.com") from a From header."""
    name, email = parseaddr(from_header or "")
    name = name.strip().strip('"').strip()
    if name.lower() == email.lower():
        name = ""  # some senders repeat the address as the display name
    return name, email.strip().lower()


def query_for_sender(sender_email: str, sender_name: str = "") -> str:
    """Gmail query that pins both the address and the display name — billing
    platforms send for many merchants from one address, so the name is what
    tells Anthropic's receipts from everyone else's on the same sender."""
    parts = []
    if sender_email:
        parts.append(f"from:{sender_email}")
    if sender_name:
        parts.append('from:"' + sender_name.replace('"', "") + '"')
    return " ".join(parts)


def _same_sender(v: dict, sender_email: str, sender_name: str) -> bool:
    return (
        bool(sender_email)
        and (v.get("sender_email") or "").lower() == sender_email.lower()
        and (v.get("sender_name") or "").lower() == (sender_name or "").lower()
    )


def list_vendors() -> list[dict]:
    return sorted(_read(), key=lambda v: (v.get("name") or "").lower())


def match_sender(from_header: Optional[str]) -> Optional[dict]:
    name, email = parse_sender(from_header)
    return next((v for v in _read() if _same_sender(v, email, name)), None)


@locked(_path)
def add(name: str, query: str, *, sender_email: str = "", sender_name: str = "") -> dict:
    name, query = (name or "").strip(), (query or "").strip()
    if not name or not query:
        raise ValueError("A saved vendor needs a name and a Gmail query")
    data = _read()
    entry = {
        "id": max((int(v.get("id") or 0) for v in data), default=0) + 1,
        "name": name,
        "query": query,
        "sender_email": sender_email,
        "sender_name": sender_name,
        "name_locked": True,  # typed by the user
        "imports": 0,
        "last_import_at": None,
        "created_at": _now(),
    }
    data.append(entry)
    write_json(_path(), data)
    return entry


@locked(_path)
def update(vendor_id: int, *, name: Optional[str] = None, query: Optional[str] = None) -> Optional[dict]:
    data = _read()
    for v in data:
        if v.get("id") == vendor_id:
            if name is not None:
                if not name.strip():
                    raise ValueError("Name cannot be empty")
                if name.strip() != v.get("name"):
                    v["name"] = name.strip()
                    v["name_locked"] = True
            if query is not None:
                if not query.strip():
                    raise ValueError("Query cannot be empty")
                v["query"] = query.strip()
            write_json(_path(), data)
            return v
    return None


@locked(_path)
def delete(vendor_id: int) -> bool:
    data = _read()
    kept = [v for v in data if v.get("id") != vendor_id]
    if len(kept) == len(data):
        return False
    write_json(_path(), kept)
    return True


@locked(_path)
def record_import(
    from_header: Optional[str], fallback_name: str = "", *, count: bool = True
) -> Optional[dict]:
    """Remember the sender of an imported receipt. Creates the entry on first
    sight (named after the sender's display name, else `fallback_name`, else
    the address's domain); later calls only bump the counters."""
    name, email = parse_sender(from_header)
    if not email:
        return None
    data = _read()
    entry = next((v for v in data if _same_sender(v, email, name)), None)
    if entry is None:
        entry = {
            "id": max((int(v.get("id") or 0) for v in data), default=0) + 1,
            "name": name or (fallback_name or "").strip() or email.split("@")[-1],
            "query": query_for_sender(email, name),
            "sender_email": email,
            "sender_name": name,
            "name_locked": False,
            "imports": 0,
            "last_import_at": None,
            "created_at": _now(),
        }
        data.append(entry)
    if count:
        entry["imports"] = int(entry.get("imports") or 0) + 1
        entry["last_import_at"] = _now()
    write_json(_path(), data)
    return entry
