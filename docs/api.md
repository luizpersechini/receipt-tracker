# API reference

All endpoints are JSON in / JSON out. Root prefix is `/api`. The
SPA in `static/` is the only intended client but the API is plain
HTTP so curl works.

**Uploads** (receipt / statement / Uber CSV): multipart filenames are
reduced to their basename, and `MAX_UPLOAD_MB` (default 25) is enforced
— an oversized file gets `413` and nothing is written. Files rejected
mid-flow (bad CSV, parse failure) are cleaned up rather than orphaned.

## Receipts

### `POST /api/upload/receipt/preview`

First step of the bbox-editor flow. Saves the file, runs the
segmenter, returns suggested bounding boxes. PDFs are rasterised
page-by-page and **every page is queued for box review** (no OCR yet) —
the frontend opens the review flow so the user confirms/adjusts the
receipt boxes per page before OCR. See the box-review queue below.

The suggested boxes come from the local text-cluster segmenter; with
`SEGMENT_BACKEND=typesafe` the cluster merges are decided by Jev (one call
per image, falls back to the local rule on any error), which changes the
boxes but not the response shape.

**Body:** multipart `file`, plus optional form fields `single` and `queue`
(bool). When `single=true` (the "Single receipt — don't split" toggle),
segmentation is skipped for an image and the response is one full-image box
(`forced_single: true`, `auto_segmented: false`) — so a single receipt on a
large background isn't fragmented into many boxes. When `queue=true`
(multi-file uploads), the image is added to the box-review queue instead of
returning boxes for the inline editor, and the response is
`{review_queued: 1, pages: 1}` — each file is reviewed before OCR. `single`
and `queue` compose. Both are ignored for PDFs (already queued page-by-page).

**Response (image):**

```json
{
  "success": true,
  "filename": "receipt_20260526_120402_foo.jpg",
  "image_url": "/api/preview/receipt_20260526_120402_foo.jpg",
  "image_size": { "w": 1080, "h": 1440 },
  "bboxes": [{ "x": 10, "y": 10, "w": 200, "h": 400 }],
  "auto_segmented": false
}
```

**Response (PDF):** each page is pushed to the review queue; no receipts
are persisted yet.

```json
{
  "success": true,
  "filename": "receipt_20260526_120402_foo.pdf",
  "review_queued": 3,
  "pages": 3
}
```

### `POST /api/upload/receipt/commit`

Run OCR on user-confirmed bboxes. Body:

```json
{
  "filename": "receipt_20260526_...jpg",
  "bboxes": [{ "x": 10, "y": 10, "w": 200, "h": 400 }],
  "description": "team lunch"
}
```

### `POST /api/upload/receipt`

One-shot upload — saves file, segments, OCRs, persists. No bbox
review. Used by the bulk path.

## Box-review queue

Pages that hold more than one receipt wait here for the user to confirm
the receipt boxes before OCR runs. Two producers fill it: a **PDF
upload** (every page is queued) and a **folder scan** (only pages the
segmenter splits into >1 receipt — single-receipt files OCR straight
through). The frontend drains the queue through the same bbox editor used
for direct image uploads.

### `GET /api/review-queue`

Pages awaiting review, each with its page image + suggested boxes.

```json
{
  "items": [
    {
      "id": 7,
      "image_url": "/api/preview/receipt_20260526_120402_foo_p1.png",
      "image_size": { "w": 1654, "h": 2339 },
      "bboxes": [{ "x": 10, "y": 10, "w": 200, "h": 400 }],
      "source": "foo.pdf · p1/3",
      "description": null
    }
  ],
  "count": 1
}
```

### `POST /api/review-queue/{id}/commit`

OCR the user-confirmed boxes for one queued page (one receipt per box),
then drop the page from the queue. Body: `{ "bboxes": [{x,y,w,h}, ...] }`
— validated (1–20 boxes, non-negative ints). Returns
`{ success, count, receipts: [...] }`. 404 if the id is gone, 422 if the
box list is empty or malformed.

### `DELETE /api/review-queue/{id}`

Discard a queued page without OCR (best-effort removal of its page
image). `204` on success, `404` if the id is unknown.

### `GET /api/receipts`

List all receipts. Returns `{receipts: [...]}` with full metadata.

### `DELETE /api/receipts/{id}`

Remove a receipt and any matches that reference it. The underlying file
is deleted too once no other row references it (multi-receipt pages and
Uber CSV imports share one file across rows).

### `PATCH /api/receipts/{id}`

Edit metadata. Body keys go into the JSON blob: `vendor_name`,
`total_amount`, `currency`, `date`, `country`, `category`,
`description`, `expense_type`, `cost_centers` (the report's "Centro de
Custo+Uneg" — free text; comma-separate to list several for a split
bill), etc.

`date` must be a real `YYYY-MM-DD` with a year between 2000 and next
year, otherwise the call returns `422` and nothing is saved (`null` still
clears the field). This stops mistyped browser date fields — year `0026`,
`201620` — from being stored.

### `PATCH /api/receipts/{id}/expense-type`

Toggle between `corp_card` and `reimbursement`. Body: `{expense_type}`.
404 if the receipt doesn't exist.

### `POST /api/receipts/{id}/rotate`

Rotate the saved image 90° (clockwise). Useful when a phone photo
came in sideways.

### `POST /api/receipts/{id}/reocr`

Re-run OCR on the saved file and overwrite metadata. Doesn't touch
the `description` field. The image is never re-split (one row = one receipt).

Optional JSON body — per-call overrides, nothing persisted (the sidebar OCR
config and `.env` stay as they are):

```json
{
  "backend": "apple_vision | paddle_ocr | ollama_vision",
  "vision_model": "glm-ocr:latest",
  "text_model": "llama3.1:8b",
  "structure_backend": "ollama | anthropic"
}
```

Every key is optional; omitted ones use the global setting. `text_model` is
the Ollama structuring model, or the Claude model when
`structure_backend=anthropic`. Unknown values → 422. An OCR/structuring
failure → 500 with the engine's message in `detail`, and the row is left
unchanged. The UI exposes this as the per-row **OCR** button (and the
"OCR failed · retry" link) → "Re-run OCR" modal.

### `POST /api/receipts/bulk-delete`

Body: `{ids: [int]}`. Removes many at once.

### `POST /api/receipts/dedupe`

Walk the receipts table and merge near-duplicates (same vendor, same
date, amount diff < 0.01).

### `POST /api/receipts/dedupe-uber`

Same idea but Uber-specific — uses ride id / driver / pickup so two
imports from CSV and Gmail collapse into one row.

### `POST /api/receipts/backfill-country`

Walk all receipts and infer `country` from `state` / `city` /
`vendor_address` when missing.

### `POST /api/receipts/strip-times`

Walk all receipts and chop clock times off `date` fields
(`"10-Mar-2026 1:44 PM"` → `"10-Mar-2026"`). One-shot recovery.

### `POST /api/receipts/normalize-dates`

Walk all receipts and normalise `date` to ISO `YYYY-MM-DD`. Locale-
aware via the receipt's stored `language` and `country`. Keeps the
original printed string when parsing fails.

## Statements

### `POST /api/upload/statement`

Body: multipart `file`. Dispatcher routes by extension.

- `.csv` → pandas reader, column heuristics for English + Portuguese
- `.pdf` → Itaú PT-BR parser

Response: `{statement_id, filename, transaction_count}`.

### `GET /api/statements`

List of `{id, filename, filepath, transactions, uploaded_at,
cancelled_indices}`. Note: `transactions` is a parsed array, not a JSON
string. `cancelled_indices` lists the transaction indices (charges and
credits) that belong to an exact charge ↔ estorno pair, possibly with the
other side on another statement; the list UI skips them when counting
receipts expected.

### `DELETE /api/statements/{id}`

Removes the statement, any matches pointing to it, its per-line
overrides (notes / categories / labels / cost centers), and its file on
disk. Receipts that were matched only on this statement flip back to
`pending` so they reappear on the board.

### `POST /api/statements/{id}/archive`

Mark a statement **complete** (`{"archived": true}`, the default) or reopen
it (`{"archived": false}`). Archived statements are hidden from the active
list in the UI (Show: Active / Completed / All). Attached receipts are left
as-is — they're already `matched` and hidden from the active receipts
board. `GET /api/statements` still returns archived ones (with
`archived: 1`). 404 if the statement doesn't exist.

### `POST /api/statements/{id}/reparse`

Re-run the parser over the saved file and replace
`statements.transactions`. Matches and per-line overrides are keyed by
`transaction_index`, so when the reparse changes row order/count they
are **remapped by content** (date + amount + description). Rows that no
longer exist drop their matches/overrides instead of silently
re-anchoring to a different charge; affected receipts go back to
`pending`.

Response: `{success, transaction_count, reindexed, matches_kept,
matches_dropped, receipts_released}` — `reindexed: false` means the
parse came back in the same order and nothing was touched.

### `GET /api/statements/{id}/transactions`

Reconcile-board-ready view: each transaction annotated with its current
matches. A transaction can hold **multiple** matches (cumulative
pairing), so read `matches` (array). `match` is the first entry,
retained for older callers. `credit` is true for estorno/refund rows
(negative `amount` — no receipt expected; the board badges them and
keeps them out of the open-item counts). `installment` is `"02/03"` when
the row is one parcela of an installment purchase (descriptor ending in
`NN/MM`), else `null`; a match with `kind: "installment"` was carried from
a sibling parcela and names it in `carried_from` (`{statement_id,
transaction_index, installment}`). `alias` is the readable vendor name
saved for the row's descriptor (else `null`); `needs_alias` is true for an
open charge whose descriptor was cut by the issuer and has no alias yet.
`cancelled_by` is
`{statement_id, index, date, statement_filename}` for the other side of
an exact charge ↔ estorno pair (same description and amount within 60
days, any statement), else `null`; `settled` is true when the row needs
no receipt (a credit, or a charge cancelled by its refund). `category` is the
**effective** category
(matched → receipt's; else override; else parser) and `category_locked`
is true when a receipt is driving it; `note` is the open-item
justification. `detalhe` is the report "Detalhamento da despesa" label
(per-line override → auto label from category). `cost_center` is the
effective "Centro de Custo+Uneg" — matched → the receipt(s)' value, else
the per-line override (blank → profile default on the report); and
`cost_center_locked` is true when a matched receipt drives it (edit the
receipt, not the line).

```json
{
  "statement": { "id": 1, "filename": "...", "transaction_count": 98 },
  "transactions": [
    {
      "index": 0,
      "date": "2026-03-21",
      "description": "UBER* TRIP",
      "amount": 17.81,
      "currency": "BRL",
      "category": "transportation",
      "category_locked": false,
      "note": "",
      "detalhe": "UBER",
      "cost_center": "",
      "cost_center_locked": false,
      "city": null,
      "original_amount": null,
      "original_currency": null,
      "fx_to_brl": null,
      "matches": [],
      "match": null
    },
    {
      "index": 17,
      "date": "2026-03-06",
      "description": "TWIST T1 -CT",
      "amount": 148.31,
      "currency": "BRL",
      "category": "meals",
      "city": "MISSISSAUGA",
      "original_amount": 35.92,
      "original_currency": "CAD",
      "fx_to_brl": 5.46,
      "matches": [
        {
          "id": 287,
          "receipt_id": 1003,
          "receipt_vendor": "Twist Toronto",
          "receipt_amount": 35.92,
          "receipt_currency": "CAD",
          "score": 0.97,
          "kind": "auto"
        }
      ],
      "match": { "id": 287, "receipt_id": 1003, "...": "(first entry)" }
    }
  ]
}
```

### `GET /api/statements/{id}/guess-user`

Best-guess cardholder for a statement, by name. Returns
`{user_id, nome}` or `{user_id: null}` when nothing matches confidently.
See [reports.md](reports.md#name-auto-detection).

### `PUT /api/statements/{id}/transactions/{index}/note`

Save (or clear, when blank) a justification note for one transaction —
the open-item reason that prints on the report. Body `{note}`. The note
also appears on each transaction in the `/transactions` response. 400 if
the index is out of range, 404 if the statement is gone.

### `PUT /api/statements/{id}/transactions/{index}/category`

Override a transaction's category (which report column it lands in).
Body `{category}` — one of `meals`, `transportation`, `fuel`, `travel`,
`lodging`, `office_supplies`, `other`; blank/invalid clears it. Has no
effect while the transaction is matched (the receipt's category wins).
The effective `category` + a `category_locked` flag come back on each
transaction from `GET …/transactions`.

### `PUT /api/statements/{id}/transactions/{index}/detalhe`

Override the "Detalhamento da despesa" label that prints for this line on
the report. Body `{detalhe}`; blank clears the override (the report falls
back to the auto label derived from the category). 400 if the index is
out of range, 404 if the statement is gone.

### `PUT /api/statements/{id}/transactions/{index}/conta`

Body `{conta}`. Overrides the Conta Contábil of one statement line; blank
clears it. A row's account is this override, else the account mapped to its
kind (`conta_por_tipo`), else `conta_contabil`. Stored in
`data/statement_contas.json`, re-keyed on reparse and dropped with the
statement. 400 for an index out of range.

### `PUT /api/statements/{id}/transactions/{index}/cost-center`

Override the "Centro de Custo+Uneg" value for this line. Body
`{cost_center}`; blank clears it (the report falls back to the profile's
`centro_custo` default). 400 / 404 as above.

## Matching

### `POST /api/match`

Run the auto-matcher. **Preserves manual matches** — it deletes only
auto-kind rows, excludes manually-paired receipts/transaction slots from
the pool, scores the rest, and persists new matches with
`match_kind="auto"` and a `transaction_index`. Reimbursement receipts
and credit/estorno transactions are excluded. Assignment is global
best-score-first (a weak early match can't steal a transaction from a
better one), and amount-only coincidences are gated out — a pair needs
date support or a genuinely similar vendor.

Installment purchases: carried matches (`match_kind="installment"`) are
wiped before the run and recomputed after it, so every open parcela of a
purchase that has a receipt gets that receipt. The amount check also
accepts a receipt total equal to the installment amount × the count.

Vendor aliases: a line with an alias is scored on the closer of its
descriptor and its alias, when the amount fits as well. After the run
every cut or run-together descriptor that has a matched receipt and no
alias takes that receipt's vendor name (`aliases_learned`).

Response: `{success, matches, unmatched_receipts,
unmatched_transactions, total_matched, installments_carried,
aliases_learned, ...}`.

### `GET /api/matches`

Flat list of every match row with the joined receipt + statement
metadata.

### `POST /api/matches`

Create a manual match (drag-drop on the reconcile board).

```json
{ "receipt_id": 1003, "statement_id": 1, "transaction_index": 17 }
```

Returns `{id, kind: "manual", score: null, installments_carried}`. **N:1
allowed** — a transaction can take multiple receipts (cumulative pairing).
A single receipt is still 1:1: pairing it twice — on this or any other
statement — returns 409 (would double-count on the report). Exception: a
receipt may be matched to several lines when they are parcelas of the same
installment purchase; matching one carries it to the open siblings
(`installments_carried`).

### `DELETE /api/matches/{id}`

Remove a match (auto, manual or installment). Returns 204 with an empty
body. The linked receipt goes back to `pending` if no other matches
reference it. Removing a real match also removes the installment copies
carried from it, and the vendor alias it taught (typed aliases stay).

### `GET /api/vendor-aliases`

`{aliases: [{key, descriptor, alias, source, locked}]}`. `source` is
`manual` (typed, `locked: true`) or `receipt` (learned from a match).

### `PUT /api/vendor-aliases`

```json
{ "descriptor": "FELEMPREEND-CTTOSC", "alias": "FEL Empreendimentos" }
```

Names a descriptor for every statement line that carries it (spacing,
case and an `NN/MM` suffix are ignored). The alias is saved as `manual`.
A blank alias removes it. 422 when the descriptor is empty or the alias is
longer than 80 characters. Returns `{success, key, alias}`.

### `DELETE /api/vendor-aliases?descriptor=`

Removes the alias of that descriptor. Returns `{success}`.

## Receipt requests

### `GET /api/receipt-requests[?statement_id=]`

Per rule in `data/receipt_requests.json` with open lines:
`{requests: [{rule_id, label, to_name, lines: [{statement_id, index, date,
amount, description, requested_on}], email, reminder}]}`. `email` is
`{to, subject, body, url}` for the lines not asked yet (null when all were);
`reminder` is the same for every open line, once some were asked.

### `POST /api/receipt-requests/sent`

Body `{lines: [{statement_id, index}]}`. Marks them as asked today. Returns
`{success, marked}`; 422 on an empty or malformed list.

### `POST /api/receipt-requests/dismiss`

Body `{lines: [{statement_id, index}]}`. Stops the reminder for those lines;
a rule whose open lines are all dismissed comes back as `dismissed: true`
(the banner hides it). Returns `{success, dismissed}`.

`POST /api/upload/statement` also returns `receipt_requests`:
`[{statement_id, label, to_name, count, dates}]` for the new statement.
`POST /api/match` returns `portal`: `{vendor, configured, fetched: [{date,
file, receipt_ids}], skipped, error}` from the vendor-site download.

## Folder scan

### `GET /api/watch-folder/status`

`{enabled, folder, pending, last_processed}`. `pending` is the count
of supported files sitting in the inbox (not in `processed/` or
`failed/`).

### `POST /api/watch-folder/scan`

Process every supported file in the inbox. Each file moves to
`processed/` (on success) or `failed/` (on error). PDFs queue **every
page** for box review (same as a direct PDF upload). A dropped image is
OCR'd straight through unless the segmenter splits it into >1 receipt, in
which case it's queued too. Returns a summary with per-file results plus
`queued` (the number of pages deferred for review):

```json
{
  "scanned": 4,
  "files_ok": 4,
  "files_failed": 0,
  "imported_receipts": 3,
  "queued": 2,
  "results": [ ... ]
}
```

## Reports

### `GET /api/report`

HTML expense-report preview for in-browser viewing.

### `POST /api/reports/expense`

Generate an Excel report. Body:

```json
{
  "report_type": "all" | "corp_card" | "reimbursement",
  "period_start": "2026-04-01",
  "period_end": "2026-04-30",
  "target_currency": "BRL"
}
```

Returns the file path; download via `GET /api/reports/expense?id=...`.

### `GET /api/reports/expense`

Stream a previously-generated report by id.

## Combined PDF report + cardholders

See [reports.md](reports.md) for the full picture. Endpoints:

### `GET /api/statements/{id}/report?user_id=&vencimento=`

Build + stream the combined "Prestação de Contas" PDF (categorised
front page + receipt-image grid) for one statement. `user_id` picks a
roster cardholder's profile; omitted → guess by name → global default.
`vencimento` (optional, ISO or free text) is the statement due date
printed in the form header. `Content-Type: application/pdf`, attachment
download.

### `GET /api/statements/{id}/report.xlsx?user_id=&vencimento=`

Build + stream the **front-page expense table as an editable `.xlsx`** —
the spreadsheet twin of the PDF front page (header band, the categorised
table with live `=SUM` column totals, signature line; **no** receipt
images). Same `user_id` / `vencimento` resolution as the PDF, so the
numbers match. `Content-Type:
application/vnd.openxmlformats-officedocument.spreadsheetml.sheet`,
attachment download. Not recorded in report history (direct download).

### `GET /api/statements/{id}/report-rows?user_id=&vencimento=`

JSON view of the front-page expense table, for the **Review & edit**
modal that opens before PDF export. Resolves exactly like the PDF
(cardholder profile, GL accounts, cost-center default), so what's edited
here is what the PDF prints. Returns `columns` (the four category columns
with labels), `rows` (each with `index`, `receipt_ids`, `matched`,
`date`, `cost_center`, `cost_center_effective`, `conta`, `detalhe`,
`col`, `amount`, `note`), per-column `totals`, `grand_total`, `iof`, and
the resolved `nome` / `vencimento`. Edits are saved through the existing
per-line PUTs (detalhe / cost-center / category) for open items, or a
`PATCH /api/receipts/{id}` for matched rows (the receipt drives CC +
category). 404 if the statement is gone.

Each row also carries `kind`, `conta` (effective account), `conta_auto`
(what it would be without the per-line override) and `conta_override`; the
view adds `accounts` (the chart, for the Conta dropdown) and `iof_conta`.

### `GET /api/reports/reimbursement`

Build + stream the **reimbursement** PDF — the same form built from
`reimbursement`-type receipts (no statement, no matching). Query params,
all optional: `user_id` (cardholder profile), `date_from`, `date_to`
(YYYY-MM-DD), `currency` (scope to one currency). Every receipt is
**converted to BRL** at the latest FX rate and summed into **one
`TOTAL`** — `currency` only scopes which receipts are included, never the
output currency. A currency with no available rate falls back to its own
`TOTAL (XYZ)` bucket. Already-`reimbursed` receipts (claimed by a
completed report) are excluded. 404 when no receipts match.
`application/pdf` attachment.

### `GET` / `PUT` `/api/report-profile`

Get / save the **global** report config: the front-page defaults
(company code, nome, C/C, bank details, …) used as the template for new
cardholders and the no-match fallback, **and** the company-wide GL
accounts plus the default `centro_custo` (Centro de Custo+Uneg). Stored in
`data/report_profile.json`.

GL accounts are three keys:

- `conta_contabil` — the default account.
- `contas` — the chart of accounts, `[{codigo, nome}]`. Blank and duplicate
  codes are dropped on save.
- `conta_por_tipo` — `{kind: codigo}`: the account each kind of expense
  books to. Kinds are `meals`, `transportation`, `fuel`, `lodging`,
  `travel`, `car_rental` (recognised from the vendor name), `office_supplies`
  and `other`; unknown kinds are dropped. A PUT replaces the whole map.

`GET` also returns `account_kinds` (kind → label), reference data that is
not stored. A profile still holding the old one-account-per-form-column keys
(`conta_alimentacao` / `conta_abastecimento` / `conta_hospedagem` /
`conta_outros`, or the older `conta_combustivel` / `conta_taxi`) is read as
the equivalent `conta_por_tipo` until it is saved once.

### `GET /api/report-users`

List cardholders: `{users: [{id, nome, cost_center, ...}]}`.

### `POST /api/report-users`

Create a cardholder. Body is any subset of the profile fields (`nome`
recommended). Unknown keys are dropped; defaults fill the rest. Returns
the created user with its assigned `id`.

### `PUT /api/report-users/{id}`

Update a cardholder. Merges the patch over the existing record. 404 if
the id doesn't exist.

### `DELETE /api/report-users/{id}`

Remove a cardholder. Returns 204. 404 if not found.

### `GET /api/report-history`

List saved reports, newest first:
`{reports: [{id, created_at, kind, title, cardholder, currency, period,
size, file, download_name, receipt_ids, completed, completed_at}]}`.
`kind` is `statement` or `reimbursement`. `receipt_ids` (reimbursement
reports) records which receipts went in; `completed` / `completed_at`
track the Mark-completed state. Every statement / reimbursement PDF the
app builds is recorded here automatically. History is capped at **100
records** — the oldest entry (and its PDF) is pruned when a new one
lands.

### `GET /api/report-history/{id}/download`

Re-download a saved report PDF. 404 if the record or its file is gone.

### `DELETE /api/report-history/{id}`

Delete a saved report (index row + file). Returns 204. 404 if not found.

### `POST /api/report-history/{id}/complete`

Mark a reimbursement report **completed** (`{"completed": true}`, the
default) or **reopen** it (`{"completed": false}`). Flips the report's
linked `receipt_ids` via `match_status` — `reimbursed` when completing,
back to `pending` when reopening. Returns
`{success, completed, status, receipts_changed}`. 404 if the report is
gone. (Reports generated before `receipt_ids` were recorded have nothing
to flip.)

## FX rates

### `GET /api/fx/rates`

Cached rates keyed by date. Used to convert receipts into the
target reporting currency.

## Gmail (optional)

### `GET /api/gmail/status`

Connection state — `{configured, authorized, last_sync_at}`.

### `POST /api/gmail/credentials`

Upload a `credentials.json` for Google OAuth. Body: multipart `file`.

### `POST /api/gmail/auth/start`

Kick off the OAuth flow. Returns the auth URL the browser should
visit; tokens land in `data/gmail/token.json` after consent.

### `POST /api/gmail/sync`

Pull Uber receipt emails and turn them into receipts. Query params, all
optional: `business_only` (narrow to `[Business]` rides), `after` /
`before` (YYYY-MM-DD), `max_messages`, and `attach_only`.

- **`attach_only=false` (default — "Add new rows" on):** create a new row
  for each unmatched email. **Flood guard:** the UI pre-fills the **From**
  date with 90 days ago, and if it's left blank the sync still clamps to
  the last 90 days — a first sync with no date once pulled the entire
  mailbox and created dozens of stale rows.
- **`attach_only=true`:** the CSV is the source of truth — attach a
  matching email's PDF to an existing row (by date + amount + currency);
  never create rows. Unmatched emails come back in `unmatched` and stay
  re-syncable.

**Dedup.** Fast path is the receipt filename — `uber_<trip-id>.pdf`, or
`uber_gm-<msg-id>.pdf` when the email carries no trip id. Uber emails the
same ride more than once (trip receipt + tax/summary), so when an email
has **no trip id** the sync also matches any existing Uber row on
(date, amount, currency); this is gated on "no trip id" so two genuinely
distinct same-day same-fare rides (which carry distinct trip ids) are
never collapsed. Logic in `gmail_ingest.sync_new_receipts`.

Returns `{success, imported, upgraded, skipped, scanned, errors,
unmatched, business_only, attach_only}`.

### `GET /api/gmail/search`

Query: `q` (Gmail query, required), `max_results` (1–100, default 25),
`days` (look-back window, default 60, `0` = no limit), `include_imported`
(default false), `show_all` (default false). Read-only. The server appends
`-category:promotions -category:social`, `newer_than:<days>d` unless `q`
has its own date operator (`after:`, `before:`, `newer_than:`,
`older_than:`), and, unless `include_imported`,
`-label:<GMAIL_PROCESSED_LABEL>`. Returns `{query, messages:[{id,
thread_id, date, from, subject, snippet, attachments:[{id, filename, mime,
size}], has_html, imported, existing_receipt, receipt_like,
receipt_reason}], hidden:{in_app, not_receipt}}`. Only
PDF/JPEG/PNG/HEIC/WebP attachments are listed. 400 when Gmail isn't
connected, 502 on a Gmail API error.

Two filters run after the Gmail query, and `hidden` counts what each
removed. `hidden.in_app` also includes the e-mails this app imported itself:
those are excluded inside the Gmail query by their label, so they are counted
with a separate ids-only query. A search whose receipts are all imported
therefore returns no messages and `in_app: N`, which the UI words as "No new
receipts. N already in the app".

- **Already in the app** (`existing_receipt`, shown only with
  `include_imported`). Checked against the receipts table, not the Gmail
  label, so receipts that arrived by upload or folder scan count too.
  Evidence, strongest first: the row was imported from this message; an
  attachment's file name is inside a stored file name; a reference number
  in the subject appears in a stored file name, description or OCR text;
  same amount to the cent, dated within 3 days, and a word of the stored
  vendor in the sender or subject. Value: `{receipt_id, vendor, date,
  amount, currency, match_status, reason}`. Logic in
  `services/gmail_dedupe.py`.
- **Not a receipt** (`receipt_like=false`, shown only with `show_all`).
  Local rule: a receipt-named attachment, or a receipt word in the subject
  plus an attachment or an amount. With `GMAIL_FILTER_BACKEND=typesafe`
  Jev judges each e-mail (receipt / payment notice / neither) in one
  request and overrules the local rule above `TYPESAFE_MIN_CONFIDENCE`;
  it is sent the sender, subject, a 200-character snippet and attachment
  names only, and any failure keeps the local verdict.

### Saved Gmail vendors

Senders whose receipts always arrive by e-mail, kept in
`data/gmail_vendors.json` as named Gmail queries
(`{id, name, query, sender_email, sender_name, name_locked, imports,
last_import_at}`). A successful `/api/gmail/import` adds its sender
automatically (query `from:<address> from:"<display name>"`, so merchants
sharing a billing platform's address stay apart). After the user renames
an entry (`name_locked`), receipts imported from that sender take the
saved name; before that the saved name only fills in when OCR found no
vendor.

- `GET /api/gmail/vendors` → `{vendors:[…]}`
- `POST /api/gmail/vendors` `{name, query}` → the new entry
- `PUT /api/gmail/vendors/{id}` `{name?, query?}` → the entry; 404 unknown
- `DELETE /api/gmail/vendors/{id}` → `{success}`; 404 unknown
- `GET /api/gmail/vendors/check` (`days`, `include_imported`, `show_all`
  as in search) runs every saved query and returns `{vendors, messages,
  hidden, errors}`; each message carries `vendor`, newest first. Read-only.
- `POST /api/gmail/vendors/learn` seeds the list from e-mails already
  labelled as imported (Uber's senders excluded). Reads Gmail, writes only
  the local list.

### `POST /api/gmail/import`

Body `{message_id, attachment_ids, force?=false}`. Duplicate guard: unless
`force`, an e-mail whose receipt is already in the app (same checks as the
search, then vendor + total + date after OCR) creates no row — the response
has `receipts: []` and `duplicate_of` (the existing row), and the message
is still labelled so it stops appearing. New rows store `gmail_message_id`
and `gmail_from` in their metadata. `attachment_ids` omitted/null → one
attachment is imported: the file named like a receipt (`receipt`,
`recibo`, `comprovante`), else an invoice-ish name, else the first (an
Anthropic email carries invoice + receipt PDFs for one charge; importing
both made duplicate rows). Pass explicit ids to import several. `[]` →
attachments are ignored and the HTML body is rendered to a PDF
(WeasyPrint) instead. Each file is saved under
`data/receipts/` and run through the OCR pipeline exactly like an upload
(multi-receipt pages become one row per crop). The message is then labelled
`GMAIL_PROCESSED_LABEL`. Returns `{success, message_id, files, receipts:[{
receipt_id, filename, metadata}], duplicate_of, duplicates}`. 422 when the email has neither an
importable attachment nor an HTML body. Logic in `services/gmail_search.py`.

### `POST /api/gmail/find-receipts`

Body `{statement_id, indices?, max_per_txn?=3}`. Read-only. For each open
line (no match, not a credit, not cancelled by an estorno; intersected
with `indices` when given) runs the merchant-word query and the amount
query and returns `{statement_id, results:[{index, query, amount_query,
skipped, candidates:[<search message fields> + score (0–1), reasons:[str],
existing_receipt]}]}`, candidates ranked by score. `query` is null when the
descriptor has no merchant word; `skipped` counts emails found near the
date that showed neither the amount nor the merchant. May download PDF
attachments to look for the amount.
Scoring rules in `docs/reconcile.md`. 404 unknown statement, 400 when
Gmail isn't connected, 502 on a Gmail API error.

### `POST /api/gmail/import-and-match`

Body `{statement_id, transaction_index, message_id, attachment_ids?,
force?}`. When the receipt is already in the app nothing is imported: the
existing row is matched to the line if it is still unmatched
(`matched_existing: true`), otherwise `match_id` is null and `warning`
names the row. Otherwise runs the same import as `/import`, then pairs the first receipt row without
an OCR error (else the first row) with the line as a `manual` match and
flips it to `matched`. Returns the import result plus `match_id`. When OCR
failed on every imported row, the rows are kept (re-run OCR from the
receipts table) but no match is made: `match_id` is null and `warning`
says why. 404 for an unknown statement or index. PDFs are rasterised
(first page) by the pipeline, so e-mailed PDF receipts OCR like photos.

### `POST /api/gmail/render-pdfs`

Re-render PDFs for rows with `filepath="gmail://..."`. Useful after
the Uber receipt parser changes.

### `POST /api/gmail/reset`

Remove the `rt-processed` Gmail label so the next sync re-examines those
threads. Query param `only_unimported` (default `true`) keeps the label
on threads that did produce a row, clearing it only from un-imported
ones — so a re-sync recovers genuinely-missed rides without re-touching
what you already have. Returns `{success, cleared, kept_imported,
scanned}`. Power-user button.

## Uber CSV

### `POST /api/upload/uber-csv`

Bulk import from the Uber trip-history CSV. Query params filter by
profile (`business_only`) and date range (`date_from`, `date_to`).

## Preview / static

### `GET /api/preview/{filename}`

Transparently converts HEIC/HEIF to JPEG on the fly so browsers can
render the image. Falls back to the raw file for already-viewable
formats. Returns PDFs with `Content-Type: application/pdf`.

## Stats

### `GET /api/stats`

Topbar stats. Returns `{total_receipts, matched_receipts,
unmatched_receipts, pending_receipts, reimbursed_receipts,
corp_card_receipts, reimbursement_receipts, total_statements,
total_matches, total_receipt_amount, amounts_by_currency}`.
`reimbursed_receipts` counts receipts settled by a completed
reimbursement report (`match_status = 'reimbursed'`).

`amounts_by_currency` is `{BRL: 29933.26, CAD: 3024.07, ...}` — one sum
per currency (adding USD to BRL numerically meant nothing).
`total_receipt_amount` is kept for back-compat and is the **BRL-only**
sum.
