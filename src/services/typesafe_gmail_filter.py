""""Is this e-mail a receipt?" via TypeSafe's Jev (System One) API.

Opt-in (`settings.gmail_filter_backend == "typesafe"`). The Gmail search
shows receipts and hides the rest; locally that is a keyword rule (an
attachment or an amount plus a receipt word). With this backend one batched
`choice` question per e-mail asks Jev instead, and the answer replaces the
local rule only above `settings.typesafe_min_confidence`. Any failure keeps
the local verdict.

What leaves the machine, per e-mail: sender, subject, a 200-character
snippet and the attachment file names. Never the body or the attachments.

Single HTTP seam: reuses `typesafe_categorizer._post` so tests stub one
function for every TypeSafe assist.
"""

from __future__ import annotations

import logging
import time

from ..config import settings
from . import typesafe_categorizer as _ts

logger = logging.getLogger(__name__)

MAX_MESSAGES = 50  # one request per search
SNIPPET_CHARS = 200

VERDICT_CRITERIA = {
    "receipt": (
        "Proof of ONE specific purchase or charge the recipient paid: a receipt, "
        "invoice, nota fiscal, order confirmation or payment confirmation that "
        "states the amount paid, or attaches a document that does"
    ),
    "payment_notice": (
        "About money but not a receipt for one purchase: an account statement or "
        "monthly summary, a payment reminder or bill not yet paid, a failed or "
        "declined payment, a refund notice, credits or a balance being added, a "
        "price change"
    ),
    "not_receipt": (
        "Anything else: newsletters, marketing, product or usage tips, security "
        "and sign-in alerts, invitations, account or policy updates, shipping and "
        "delivery updates that don't state the amount paid"
    ),
}


def is_enabled() -> bool:
    return (settings.gmail_filter_backend or "local").strip().lower() == "typesafe"


def build_payload(messages: list[dict]) -> dict:
    state = {
        "emails": [
            {
                "from": m.get("from") or "",
                "subject": m.get("subject") or "",
                "snippet": (m.get("snippet") or "")[:SNIPPET_CHARS],
                "attachments": [a.get("filename") or "" for a in m.get("attachments") or []],
            }
            for m in messages
        ]
    }
    questions = {}
    for i in range(len(messages)):
        questions[f"q{i}"] = {
            "type": "choice",
            "instructions": (
                f"`emails[{i}]` is one e-mail from a personal inbox: its sender, subject, "
                "the first words of its body and the names of its attached files. "
                "Someone is collecting receipts for an expense report. What kind of "
                "e-mail is this? E-mails are in English or Portuguese."
            ),
            "criteria": VERDICT_CRITERIA,
        }
    return {"state": state, "model": settings.typesafe_model, "questions": questions}


def judge(messages: list[dict]) -> dict:
    """Judge up to MAX_MESSAGES e-mail summaries in ONE request.

    Returns {"results": [{verdict, is_receipt, confidence, probabilities}],
    "latency_s", "usage"} in input order. Raises TypeSafeError on
    config/transport failure — callers keep the local rule."""
    if not messages:
        return {"results": [], "latency_s": 0.0, "usage": {}}
    if len(messages) > MAX_MESSAGES:
        raise ValueError(f"{len(messages)} messages exceeds MAX_MESSAGES={MAX_MESSAGES}")
    t0 = time.perf_counter()
    body = _ts._post(build_payload(messages))
    latency = time.perf_counter() - t0
    answers = body.get("answers") or {}
    results = []
    for i in range(len(messages)):
        ans = answers.get(f"q{i}") or {}
        verdict = ans.get("choice")
        if verdict not in VERDICT_CRITERIA:
            logger.warning("TypeSafe returned unexpected e-mail verdict %r", verdict)
            verdict, conf = "not_receipt", 0.0
        else:
            conf = float(ans.get("confidence") or 0.0)
        results.append(
            {
                "verdict": verdict,
                "is_receipt": verdict == "receipt",
                "confidence": conf,
                "probabilities": ans.get("probabilities") or {},
            }
        )
    return {"results": results, "latency_s": latency, "usage": body.get("usage") or {}}
