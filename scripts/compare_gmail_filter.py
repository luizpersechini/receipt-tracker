#!/usr/bin/env python
"""Side-by-side: local receipt rule vs Jev for Gmail search — READ-ONLY.

Runs one or more Gmail queries the way the search card does (date window,
promotions/social excluded), then prints for every e-mail what the local
rule says, what Jev says, and whether they agree. Use it to judge
`GMAIL_FILTER_BACKEND=typesafe` on your own mailbox before flipping it.

  local   — `gmail_search.looks_like_receipt`: a receipt-named attachment,
            or a receipt word in the subject plus an attachment or amount
  jev     — one batched `choice` per e-mail (receipt / payment_notice /
            not_receipt); only verdicts at or above TYPESAFE_MIN_CONFIDENCE
            would overrule the local rule ("<floor" marks the rest)

What is sent to TypeSafe per e-mail: sender, subject, a 200-character
snippet and attachment file names. Nothing else.

Usage:
  .venv/bin/python scripts/compare_gmail_filter.py "anthropic" "mercado livre" [--days 90] [--max 25] [--no-typesafe]
  .venv/bin/python scripts/compare_gmail_filter.py --vendors        # every saved vendor's query

Never imports, labels or writes anything — Gmail, the DB and the JSON stores
are only read.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.config import settings  # noqa: E402
from src.services import gmail_ingest, gmail_vendors  # noqa: E402
from src.services import gmail_search as gs  # noqa: E402
from src.services import typesafe_gmail_filter as tsf  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("queries", nargs="*", help="Gmail queries, as typed in the search card")
    ap.add_argument("--vendors", action="store_true", help="use every saved vendor's query")
    ap.add_argument("--days", type=int, default=gs.DEFAULT_WINDOW_DAYS, help="look-back window; 0 = no limit")
    ap.add_argument("--max", type=int, default=25, help="max e-mails per query")
    ap.add_argument("--no-typesafe", action="store_true")
    args = ap.parse_args()

    queries = list(args.queries)
    if args.vendors:
        queries += [v["query"] for v in gmail_vendors.list_vendors() if v.get("query")]
    if not queries:
        ap.error("give at least one query, or --vendors")

    service = gmail_ingest.get_service()
    if service is None:
        print("Gmail isn't connected (data/gmail/token.json).")
        return 1

    have_key = bool((settings.typesafe_api_key or os.environ.get("TYPESAFE_API_KEY") or "").strip())
    use_ts = have_key and not args.no_typesafe
    if not use_ts:
        print("Jev column skipped:", "flag --no-typesafe" if args.no_typesafe else "TYPESAFE_API_KEY unset")

    rows, seen = [], set()
    for q in queries:
        query = gs.build_query(q, include_imported=True, days=args.days or None)
        for summary, body in gs._collect(service, query, args.max, None):
            if summary["id"] in seen:
                continue
            seen.add(summary["id"])
            summary["_local"] = gs.looks_like_receipt(summary, gs._amounts(summary, body))
            rows.append(summary)
    if not rows:
        print("No e-mails matched.")
        return 0

    floor = float(settings.typesafe_min_confidence or 0.0)
    verdicts: list[dict | None] = [None] * len(rows)
    latency, usage = 0.0, {}
    if use_ts:
        try:
            for i in range(0, len(rows), tsf.MAX_MESSAGES):
                res = tsf.judge(rows[i : i + tsf.MAX_MESSAGES])
                verdicts[i : i + len(res["results"])] = res["results"]
                latency += res["latency_s"]
                for k, v in (res.get("usage") or {}).items():
                    if isinstance(v, (int, float)):
                        usage[k] = usage.get(k, 0) + v
        except Exception as e:  # noqa: BLE001
            print(f"TypeSafe call failed ({e}) — showing the local rule only.")
            use_ts = False

    agree = disagree = below = 0
    print(f"\n{'date':10}  {'local':7}  {'jev':22}  {'':3}  subject")
    for s, v in zip(rows, verdicts):
        local = "receipt" if s["_local"][0] else "hide"
        jev, mark = "—", ""
        if v:
            jev = f"{v['verdict']} {v['confidence']:.2f}"
            if v["confidence"] < floor:
                jev += " <floor"
                below += 1
            elif v["is_receipt"] == s["_local"][0]:
                agree += 1
            else:
                disagree += 1
                mark = "≠"
        print(f"{s.get('date') or '':10}  {local:7}  {jev:22}  {mark:3}  {(s.get('subject') or '')[:70]}")

    print(f"\n{len(rows)} e-mail(s) from {len(queries)} query(ies), window {args.days or 'all'} days.")
    if use_ts:
        print(f"Jev: agrees {agree}, overrules {disagree} (≠), below floor {floor:.2f}: {below}.")
        print(f"Latency {latency:.2f}s · usage {usage or 'n/a'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
