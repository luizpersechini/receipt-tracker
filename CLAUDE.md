# Receipt Tracker — FastAPI receipt OCR tracker using local LLM

## Stack

Python · FastAPI · Ollama (local LLM) · Pillow · pandas · openpyxl · SQLite

## Run

```
# Ollama must be running first:
ollama serve

# Then start the API (the DYLD var lets weasyprint find Homebrew's
# pango/cairo under uv's standalone Python):
DYLD_FALLBACK_LIBRARY_PATH=/opt/homebrew/lib uv run uvicorn src.main:app --reload
```

## Structure

- `src/main.py` — FastAPI app entry point (lifespan + router registration only)
- `src/config.py` — pydantic-settings config loaded from `.env`
- `src/db/` — SQLite database access (WAL, busy_timeout, FK pragmas)
- `src/services/` — OCR, FX, matching, CSV/PDF parsing, Excel/PDF reports,
  watch folder; shared helpers: `money.py` (locale-tolerant amount parser),
  `json_store.py` (atomic+locked JSON stores), `uploads.py` (size-capped
  uploads)
- `src/routers/` — FastAPI routers split by domain
- `src/schemas/` — Pydantic request/response models
- `static/` — frontend (`index.html`, `css/app.css`, `js/app.js`)
- `tests/` — pytest unit tests for pure-logic services
- `qa/` — disposable end-to-end QA harness (`run_qa.py`); boots the app on a
  throwaway db/data dir and drives the real flows. See `qa/README.md`.
- `scripts/` — one-off tooling; `compare_categories.py`,
  `compare_segments.py`, `blind_segments.py`, `compare_gmail_filter.py` are
  READ-ONLY evaluations of the TypeSafe assists against live data (run
  before flipping a flag)
- `data/` — SQLite DB, uploads, generated reports (auto-created, gitignored)
- `pyproject.toml` + `uv.lock` — Python deps (uv). Two derived files exist:
  `requirements.txt` (hand-maintained loose floors, pip fallback) and
  `requirements.lock` (exact pins consumed by `uv pip sync` in
  `scripts/build_mac_app.sh` / `test_paddle.sh`). After any `uv lock` change,
  regenerate the lock file so it can't drift:
  `uv export --format requirements-txt --no-hashes --no-emit-project -o requirements.lock`
- `.env.example` — copy to `.env` and edit

## Setup (first time)

```
uv sync              # builds .venv (Python 3.13) from the hash-pinned uv.lock
ollama pull llama3   # or whichever model is configured
```

uv (>=0.11) is the package manager. `uv.lock` pins every dep to an exact
version + sha256. `.python-version` pins CPython 3.13. To re-lock with a
7-day cooldown (skip just-published versions): `uv lock --exclude-newer
$(date -v-7d +%Y-%m-%d)`.

## Don't touch

- `data/` — live receipt data and DB; propose plan before any schema changes

## Notes

- Ollama must be running locally before starting the app when
  `STRUCTURE_BACKEND=ollama` (the structuring text model runs there); not
  needed when `STRUCTURE_BACKEND=anthropic`.
- OCR backend is platform-adaptive (blank `OCR_BACKEND` resolves per-OS):
  `apple_vision` on macOS, `paddle_ocr` (PaddleOCR, cross-platform) on
  Windows/Linux. Both do on-device text extraction + a structuring step — only
  the OCR engine differs, so the rest of the pipeline is identical. The
  `ollama_vision` one-shot vision path (glm-ocr/llava) scored 0% in the bake-off
  and was removed from the picker (still reachable via `OCR_BACKEND` in `.env`).
  Ollama calls run at temperature 0.
- Windows/Linux setup for `paddle_ocr`: `pip install paddleocr paddlepaddle`
  (CPU; first OCR run auto-downloads the small PP-OCR models). The Mac-only
  Apple Vision pyobjc deps are a no-op off Darwin. See `docs/WINDOWS_SETUP.md`.
- Structuring backend (`STRUCTURE_BACKEND`, separate from the OCR backend):
  `ollama` (default, fully local) structures OCR'd text into JSON with a local
  text model picked in the sidebar "OCR model" card — accuracy is strongly
  model-bound (8b ≫ 3b on totals); `anthropic` sends only the receipt _text_
  (never the image) to the hosted Claude API — opt-in, needs `ANTHROPIC_API_KEY`,
  lets a low-powered machine use a much stronger model (`claude-haiku-4-5` is the
  cheap default). OCR always stays local either way.
- Statement estornos/refunds are captured as negative `credit` rows; the
  PDF parser is Itaú-targeted (column-aware, year-boundary rollback) and
  skips the "Compras parceladas - próximas faturas" box (later bills' parcelas)
- A corporate PDF split per cardholder: every split statement shares the
  file, so its report's IOF is read from its own cardholder sections only.
- Reparse refuses a completed statement (409) and an empty parse (422).
  Rows and matches change in one DB transaction; per-line stores, receipt
  request marks included, follow their rows or drop.
- A reimbursement receipt is claimed once: a new report skips receipts on
  any issued report (completed or not), and a receipt matched to a statement
  line can't switch to Reimburse (409, unlink first).
- TypeSafe (Jev) assists, all opt-in and default off: `CATEGORY_BACKEND=typesafe`
  (`services/typesafe_categorizer.py`, batched post-pass over statement lines +
  the OCR invalid/"other" rescue), `SEGMENT_BACKEND=typesafe`
  (`services/typesafe_segmenter.py`, same/different-receipt verdict per nearby
  text-cluster pair, replaces the fixed merge-gap rule only above
  `TYPESAFE_MIN_CONFIDENCE`) and `GMAIL_FILTER_BACKEND=typesafe`
  (`services/typesafe_gmail_filter.py`, receipt / payment notice / neither per
  Gmail search result; sends sender, subject, snippet and attachment names).
  Key via `TYPESAFE_API_KEY` env only. The model is pinned
  (`TYPESAFE_MODEL`, default `jev-1.16.0`, never `jev-latest`) and the API
  root is `TYPESAFE_BASE_URL`. Every
  failure keeps the local result; tests stub the single `_post` seam and
  assert the default backends never call out. Evidence + recipe in
  `docs/typesafe-categorization-diagnostics.md`.
- Local/offline by default — no external API calls unless you opt into
  `STRUCTURE_BACKEND=anthropic`, `CATEGORY_BACKEND=typesafe`,
  `SEGMENT_BACKEND=typesafe` or `GMAIL_FILTER_BACKEND=typesafe` (FX rates,
  Gmail and the MetalpriceAPI portal also optional)
- Gmail receipt finder (`gmail_search.find_for_transactions`, Reconcile
  "Find receipts in Gmail"): per open line, one search by merchant words
  (noise dropped, leading parts of run-together words, alias first) and one
  by amount; lists an email only with amount or merchant evidence; reads a
  merchant email's PDF for the amount. Amount evidence: exact on a domestic
  line; within 7% (IOF/FX) on an international or unmarked one; a parcela
  matches the purchase total give or take the split's rounding cents. A
  descriptor naming a kind of charge
  (`CHARGE_KINDS`, e.g. TAXADEEMBARQUE → airlines) searches that kind's
  senders. An airline descriptor carrying a booking code
  (`BOOKING_AIRLINES`, e.g. AZULEW1PUD → Azul, EW1PUD) searches the code and
  the airline's senders; the code in the email lists it without the amount.
  Read-only until import. A small image the HTML shows by
  Content-ID (a logo) is layout, not an attachment.
- Gmail search (`services/gmail_search.py`): 60-day default window; hides
  e-mails already in the app by content (`services/gmail_dedupe.py`, checks
  the receipts table, not the Gmail label) and non-receipts; import has the
  same duplicate guard (`force` overrides). A duplicate judged only by
  vendor + amount + date is a guess: its e-mail is not labelled, and the
  finder imports it anyway when that receipt already proves another purchase.
  Saved vendors live in
  `data/gmail_vendors.json` (`services/gmail_vendors.py`), learned on import.
- Auto-match touches open statements only: a completed (archived) statement
  keeps its matches, carried ones included, and its receipts stay out of the
  pool until it is reopened.
- Installments: lines ending in `NN/MM` with the same descriptor stem,
  purchase date and count, and amounts within the split's rounding cents,
  are one purchase (`services/statement_installments.py`).
  A receipt is 1:1 with a line EXCEPT across those parcelas; open siblings get
  carried matches (`match_kind="installment"`, derived: wiped and recomputed
  by Auto-match, removed when their source match is unlinked).
- Vendor portals (`services/vendor_portals.py`): MetalpriceAPI e-mails no
  invoice, so Auto-match signs in to its site and downloads the invoices
  open `METALPRICEAPI` lines wait for. Off unless `METALPRICEAPI_EMAIL` and
  `METALPRICEAPI_PASSWORD` are set; ledger in `data/vendor_portals.json`;
  tests stub the single `_session` seam.
- Receipt requests (`services/receipt_requests.py`): rules in
  `data/receipt_requests.json` (descriptor pattern → whom to ask) drive a
  Reconcile banner that opens a written request in Outlook web or `mailto:`.
  The app never sends mail; names and addresses stay in `data/`, never in
  code or tests (the repo is public).
- Vendor aliases: a readable name per statement descriptor
  (`services/vendor_aliases.py`, `data/vendor_aliases.json`), keyed by the
  descriptor with spacing/case/`NN/MM` stripped. `manual` aliases are locked;
  `receipt` ones are learned from matched receipts, only for cut (`-CT`) or
  run-together descriptors. Shown on the Reconcile card; the matching engine
  uses an alias only when the amount fits too. Reports don't use it.
  Clearing an alias leaves a nameless `cleared` marker so it isn't learned
  back; deleting the receipt or statement a learned alias came from forgets it.
- Conta Contábil: company-wide chart (`contas`) + kind → account map
  (`conta_por_tipo`) + default (`conta_contabil`) in `report_profile.json`;
  a report row resolves override (`data/statement_contas.json`, per statement
  line) → its kind's account → default (`report_profile.account_for`). The
  chart itself is user data, never seeded in code.
- The dev server on :8000 may be a hand-started uvicorn without `--reload`
  (check `ps`); code and `.env` changes need a restart to take effect there.
- QA: `qa/run_qa.py --ocr mock` is the fast gate; `--corpus N --corpus-seed S`
  scores total accuracy on Portuguese (your own receipts) + English (SROIE)
  corpora; `--backend` / `--structure` A/B the OCR and structuring backends;
  `qa/bakeoff.py` compares OCR configs per-field (total/currency/date/vendor/
  category). Always run with `.venv/bin/python` (needs 3.10+).

<!-- api-credits-note -->
## Anthropic API credits
Luiz has monthly API credits (Claude Max plan, linked Console org; see platform.claude.com/settings/billing > Promotional credits). If this project needs Claude API calls (Messages, Batch, Agent SDK, `claude -p`), use an API key from that linked org and say so before suggesting other paid providers. Credits expire at end of each billing cycle (no rollover), so prefer spending them on batch/headless work. They do NOT cover interactive Claude Code. Never commit the key; keep it in `.env`/env var, and set `ANTHROPIC_API_KEY` only per-script, not globally.
