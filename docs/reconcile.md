# Reconciliation

How receipts get paired with statement transactions, and what to do
when the auto-matcher gets it wrong.

## The board

The Reconcile tab is a two-pane workspace. Pick a statement from the
dropdown at the top; the left pane fills with that statement's parsed
transactions, the right pane lists corp-card receipts from your
library.

```
┌─ Statement dropdown ─┐  [⚡ Auto-match]  75 / 98 paired ·  ☐ Show matched txns  ☐ Show matched receipts
├──────────────────────┴────────────┬────────────────────────────────────┐
│  STATEMENT TRANSACTIONS  23 of 98 │  RECEIPTS (UNMATCHED)  47           │
│  [🔍] [date] [ccy] [amount]       │  [🔍] [date] [ccy] [amount]         │
│                                   │                                    │
│  Mar 06  TWIST T1 -CT    CAD 35.92│  Mar 06  Twist Toronto              │
│                          R$148.31 │     [🖼]  CAD 35.92    CAD          │
│  ↳ drop a receipt here            │                                    │
│                                   │  Mar 10  Trees Coffee               │
│  Mar 09  PARKCHAMP PRK   CAD 29.12│     [🖼]  CAD 13.97    CAD          │
│                          R$117.98 │                                    │
│  ↳ drop a receipt here            │                                    │
└───────────────────────────────────┴────────────────────────────────────┘
```

Both panes sort by date ascending so a receipt's natural position
lines up with the corresponding transaction (makes drag targeting
easier on long statements).

## Filters & toggles

Each pane has its own filter strip. Both strips share the same
controls — they apply to their own column only.

- **Statement period** — each statement is labelled `start → end` in the
  dropdown, and picking one presets the receipt pane's date range to that
  window (5 days of lead). The start is the earliest *new* charge: later
  instalments ("…02/03") and credits keep their original purchase date, so
  they are ignored when finding where the billing cycle begins.
- **Search box** — substring match across description / city / vendor
- **Date range** — From / To, applied to the transaction or receipt date
- **Currency dropdown** — options are derived from data actually
  present (no point listing JPY if no row uses it). Receipt-pane uses
  the receipt's stored currency; txn-pane uses
  `original_currency` for international rows and `BRL` for domestic.
- **Amount range** — Min / Max in BRL for txns, native currency for receipts

Filter values persist to `localStorage` under `rt.recon.txnFilter` and
`rt.recon.receiptFilter`.

Two **header-level toggles** control which rows are even eligible to
appear:

- ☐ **Show matched transactions** — default off. Hides the
  transactions you've already paired so the left pane focuses on
  what still needs work (23 of 98 in the screenshot).
- ☐ **Show matched receipts** — default off. Hides paired receipts
  on the right.

The "paired" counter in the header always reflects the whole
statement, not the filtered subset.

## What's hidden by default (and why)

- **Reimbursement receipts** never appear on the right pane. The
  Reconcile tab is corp-card only — a reimbursement receipt is a
  personal-spend item that won't show up on a corp-card statement,
  so listing them would just add noise. The Receipts tab still
  shows everything; flip a row's expense type there if you want it
  considered.
- **Matched rows on both sides** are hidden by default (see toggles
  above). Tick the checkboxes to bring them back.

## Pairing modes

There are three ways a match gets created:

### 1. Auto-match

Click the **Auto-match** button. The matching engine
(`src/services/matching_engine.py`) walks every unmatched corp-card
receipt and scores it against every unmatched transaction using:

```
score = amount_score × 0.50  +  date_score × 0.30  +  vendor_score × 0.20
```

A pair is eligible above 0.5 **and** only with date support or a
genuinely similar vendor — an exact round amount alone can't clear the
gate (R$ 50.00 receipts used to pair with unrelated R$ 50.00 charges
months apart). Assignment is **global best-score-first** across all
eligible pairs, so a weak early receipt can't steal a transaction from
a later receipt that matches it far better. Credit/estorno rows
(negative amounts) are excluded — refunds never get receipts. Matches
are persisted with `match_kind = "auto"`, the raw score in
`match_score`, and a **`transaction_index`** that pins the match to a
specific row in the statement — without it the reconcile board can't
display the match.

**Amount scoring is currency-aware.** For an Itaú statement
transaction with `raw_data.original_currency = "CAD"` and
`original_amount = 21.88`, a CAD 21.88 receipt is compared CAD-to-CAD.
A BRL receipt against the same row would be compared against the BRL
bill total instead. If receipt currency and transaction currency
disagree entirely (e.g. CAD receipt ↔ pure BRL domestic txn), the
score drops by 70% — prevents matching by coincidence.

### 2. Drag-and-drop

Drag any receipt card from the right pane onto a transaction card on
the left. The whole transaction card is the drop target — the dashed
inner box from earlier designs is gone, replaced by a hover overlay
that says "Release to match →".

While a drag is in flight, candidate transactions get a faint dashed
border. Transactions that are a **good match** for the dragged
receipt (amount diff < 0.5, date diff ≤ 3 days, currency-compatible)
get a green "good match" ribbon in the top-right corner.

On drop the UI updates optimistically — the receipt fades out of the
right pane, the transaction card flips to its `.matched` state — then
fires `POST /api/matches`. If the server returns an error, the
optimistic update rolls back and a red flash banner appears under the
header.

Manual matches have `match_kind = "manual"` and `match_score = null`.

### Cumulative matching (N receipts → 1 charge)

A single statement charge sometimes covers several receipts — a hotel
folio that's billed once but has separate room / restaurant / parking
receipts. You can drop **multiple** receipts onto the same transaction:

- A matched transaction stays a drop target (tick "Show matched
  transactions" to keep it on screen).
- It renders one green tag per receipt, each with its own × to unlink
  just that one.
- A **progress chip** appears once ≥2 receipts are attached:
  `R$ 100 of R$ 120` — the running total of the attached receipts vs
  the bill amount. It turns green when the sum lands within R$ 0.50 of
  the charge.

A receipt is still **1:1** — you can't pair the same receipt onto two
transactions, on this or any other statement (it would double-count on
the report). Trying returns 409. The one exception is an installment
purchase, below.

### Installment purchases (1 receipt → every parcela)

A purchase paid in installments appears as several lines, on one bill or
on successive ones, each with the original purchase date and the same
descriptor ending in `NN/MM`: `MERCADOLIVRE*RCHSP01/03`, `…02/03`, `…03/03`.
There is one receipt for the purchase, so it serves all of them.

- Lines belong to the same purchase when the descriptor before the suffix,
  the purchase date and the installment count all agree. Each such line
  carries a grey **Parcela 02/03** badge.
- Match the receipt to any one parcela and the others that are still open
  get the same receipt automatically. This runs on **Auto-match**, after a
  drag-and-drop match and after "Import and match" from Gmail. Carried
  matches show a link icon and "same receipt as 01/03".
- A line that already has its own receipt is never overwritten, and a
  charge cancelled by an estorno is skipped.
- Auto-match also accepts a receipt whose total equals the installment
  amount × the count (3 × 493.83 = 1,481.49), so the first parcela can
  pair by itself. It is a scoring aid only; carry-over does not depend on
  the amounts.
- Unlinking a carried match removes just that one; it comes back on the
  next carry-over unless the line gets a receipt of its own. Unlinking the
  real match removes the copies carried from it.
- On the report each bill shows the receipt again as proof for its
  parcela, and the Detalhamento gains "(parcela 02/03)" unless the text
  already names it. Totals come from statement lines, so nothing is
  counted twice.

Logic in `services/statement_installments.py`; computed on read, with the
carried rows stored as `match_kind="installment"`.

### Vendor aliases (names for truncated descriptors)

The bill cuts merchant names: `FELEMPREEND-CTTOSC`, `HILTON GARDE-CT N
REBO` (the issuer overlays `-CT` after the 12th character). An alias gives
such a descriptor a readable name once. It belongs to the descriptor, not
to one line, so every line with the same descriptor shows it, on this and
on later bills. Spacing, case and an `NN/MM` suffix are ignored when
comparing descriptors.

- **Learned.** When a line with a cut or run-together descriptor is
  matched to a receipt, the receipt's vendor name becomes its alias. This
  happens on Auto-match (for every existing match), on a manual match and
  on a Gmail import. Generic descriptors (`MP *CLIENTES`) are not learned:
  they stand for many merchants. Unlinking the match that taught an alias
  forgets it.
- **Asked.** An open line whose descriptor is cut and has no alias shows a
  "Who is this?" field with a **Search** link (web search for the
  descriptor, new tab). The amber strip above the list counts those
  descriptors and can show only them.
- **Typed.** The pencil on any charge opens the same field. A typed name
  is locked: learning never replaces it. Saving it blank removes the alias.

The card shows the alias as its title and the printed descriptor in small
type under it. Auto-match scores a receipt's vendor against the alias as
well as the descriptor, but only when the amount fits too. The report is
unchanged. Stored in `data/vendor_aliases.json`
(`services/vendor_aliases.py`); with no file nothing changes.

### 3. Pre-existing

Matches created before the drag-drop board landed still show up — a
backfill in `git history` repaired their `transaction_index` so they
render alongside new matches. They display the original `match_score`
from when auto-match created them.

## Visual states

**Transaction card states:**

- _Unmatched_ (default) — plain card with date, merchant, amount,
  category badge, and city.
- _Matched_ — accent left-border, gradient background, paired-receipt
  badge in green, score chip (e.g. `97%`), and an unlink (×) button.
- _Drop-hover_ — full accent-colour outline + scale 1.02 + "Release
  to match →" overlay.

**Receipt card states:**

- _Pending_ — clickable / draggable, grip-dot affordance on hover.
- _Matched_ — opacity 0.55, dashed border, grayscale thumbnail. Only
  visible when "Show matched receipts" is ticked.

**Receipt thumbnails:** the 40×40 box on each receipt card now shows
the actual image. Click it to open the lightbox. By file type:

- `jpg / png / webp / gif` → image from `/receipts/<filename>`
- `heic / heif` → routed through `/api/preview/<filename>` so the
  server can JPEG-convert on the fly (browsers can't render HEIC)
- `pdf` → small "PDF" chip that opens the PDF in a new tab
- Uber-CSV synth rows (no physical file) → car-glyph placeholder
- Anything else → existing striped CSS placeholder

**International transactions** show the native amount as the
headline (e.g. `CAD 35.92`) with the BRL bill total underneath
(`R$ 148.31`). Receipts are always in their native currency, so this
layout makes amount-matching obvious at a glance.

## Unlinking and re-pairing

You can unlink from **either side**:

- **Transaction side** — each green match tag on a matched transaction
  has a × button.
- **Receipt side** — a matched receipt card (visible with "Show matched
  receipts" on) shows a "Matched to <txn>" line with its own × button.
  Handy when you spot a wrong pairing while looking at the receipts
  pane and don't want to hunt for the transaction.

Both call `DELETE /api/matches/{id}` (which returns **204 No Content** —
the `api()` helper tolerates the empty body, so unlink no longer shows
a spurious "failed" flash). The receipt flips back to `pending` if it
has no other matches anywhere.

## Editing a charge's category

Each **unmatched** transaction card has a category dropdown (Meals ·
Transport · Fuel/Parking · Travel · Lodging · Office · Other). It drives
which column the charge lands in on the report. Once you match a
receipt, the **receipt's category wins** and the card shows a locked
badge instead — to change a matched charge's category, edit the
receipt on the Receipts tab. Overrides persist per `(statement,
transaction)` in `data/statement_categories.json`. See
[reports.md](reports.md#editing-a-charges-category).

## Finding receipts in Gmail

**Find receipts in Gmail** (next to Auto-match; shown only when the Gmail
connection from the Receipts side panel is working) searches the mailbox
for every open line of the statement: no receipt, not a credit, not
cancelled by an estorno. Each open item also has a **Find receipt** button
for just that line.

Each line is searched twice, in a window from four days before to ten days
after the charge date, with promotions/social excluded:

- **By merchant words.** The descriptor's alphabetic words, OR-ed, with the
  vendor alias first when the line has one. Noise is dropped (`COM`, `WWW`,
  `LTDA`, `CLIENTES`, processor prefixes like `IFD`), camelCase is split
  (`UberRides`), and a run-together word of 10+ letters is also searched by
  its leading parts, because Gmail only matches whole words:
  `(LOCALIZAFAST OR LOCALIZAFAS OR … OR LOCALIZA OR LOCALIZ OR LOCALI)`.
  A descriptor with no merchant word (`EC*CLIENTES`) skips this search.
- **By amount.** Any email stating the line's value in Brazilian or US
  notation (`"136,67" OR "136.67"`): the BRL amount, the native amount on
  international lines, and for a parcela the purchase total (amount × count).

Every email found is scored: +0.5 when one of those amounts appears in the
subject, snippet or body, +0.3 when a number within 7% does (IOF/FX
spread, e.g. Anthropic R$550 vs the R$580.44 card line), +0.2 / +0.1 for a
date gap of ≤2 / ≤10 days, +0.2 for merchant evidence, +0.1 for a PDF/image
attachment. Merchant evidence is one of the line's words in the sender
(display name or domain, not the mailbox name) or subject, or a sender or
subject word that a run-together descriptor starts with (`localiza` for
`LOCALIZAFAST3DS`). Without merchant evidence the score is capped at 65%,
so an amount found in an unrelated email is never pre-ticked.

When an email is from the merchant but states no amount, its PDF attachment
is read for one (text PDFs up to 5 MB, three per line): a rental contract
or invoice often carries the total only there. The reason then reads
"amount … found in the PDF".

Some descriptors name a kind of charge, not a merchant. `TAXADEEMBARQUE`
(a boarding fee, charged apart from the fare on award tickets) is searched
by the senders that issue it, not by its own words:
`from:(latam OR gol OR voegol OR azul OR smiles …)`. Such a sender counts
as merchant evidence (`airline "gol" in sender`), and its email is listed
when the subject speaks of a booking or flight (reserva, voo, passagem,
bilhete, confirmação), with or without an attachment. These are leads at
30–40% unless the email states the amount. Kinds live in `CHARGE_KINDS`
in `services/gmail_search.py`, one entry each.

Some airlines write the booking code into the descriptor: `AZULEW1PUD` is
Azul plus reservation `EW1PUD`. Such a line is searched by its code and the
airline's senders: `(EW1PUD OR from:(azul OR voeazul OR tudoazul))`. The
booking email often shows the whole booking (every parcela, the boarding
fee, every passenger), not the line's amount, so the code in the email is
evidence on its own (`booking code EW1PUD in email`) and lists it. Airlines
live in `BOOKING_AIRLINES` in `services/gmail_search.py`; only Azul so far.

An email is listed only when it states the amount, or when it is from the
merchant and has an attachment or a receipt word in its subject. Being
near the date is not enough; those are counted and left out. Messages and
PDFs are fetched once per run and shared between lines of the same vendor.

The modal lists each line with its top three candidates, score and
reasons; the best one is pre-ticked when it scores ≥70%. **Import and
match selected** imports each ticked email (attachments, else the HTML
body rendered to PDF), runs OCR, creates a manual match between the first
usable receipt row and the line, labels the message processed, and
reloads the board. Lines you leave on "None of these" are untouched.

A candidate whose receipt is already in the app (uploaded, scanned or
imported earlier — see the duplicate checks in `docs/api.md`) is marked
"in app as #id". Confirming it does not import a second copy: the existing
receipt is matched to the line when it is still unmatched, and reported
when it is already matched elsewhere.

The **Search Gmail** card on the Receipts side panel remains for manual
digging; it imports without matching. It looks back 60 days by default,
hides e-mails whose receipt is already in the app and e-mails that aren't
receipts (both can be shown with a checkbox), and keeps a list of saved
vendors: one click searches a vendor, **Check all vendors** sweeps them all
for new receipts.

## Invoices from a vendor's website

MetalpriceAPI charges the card every month and e-mails nothing; the invoice
is a PDF on its billing page. With `METALPRICEAPI_EMAIL` and
`METALPRICEAPI_PASSWORD` in `.env`, **Auto-match** first signs in, reads the
invoice list and downloads the paid invoices dated within 3 days of an open
`METALPRICEAPI` line. Each PDF is OCR'd like a Gmail attachment (vendor name
fixed to MetalpriceAPI) and takes part in that same match run.

- Nothing is requested without both settings, or while no such line is open.
- An invoice is downloaded once: `data/vendor_portals.json` records which
  invoice date became which receipt.
- Only `https://pay.stripe.com` links that return a real PDF under 5 MB are
  accepted.
- A refused sign-in or a changed page is shown next to the Auto-match
  result and changes nothing.

Code: `services/vendor_portals.py`.

## Asking someone else for receipts

Some receipts never reach the cardholder: a driver paid by card hands his to
the office. A rule in `data/receipt_requests.json` names those lines and
whom to ask:

```json
{"rules": [{"id": "driver", "pattern": "*CLIENTES", "label": "João",
            "to": "someone@example.com", "to_name": "Ana",
            "signature": "Zé", "via": "outlook"}]}
```

`pattern` is compared with the descriptor after spacing and symbols are
removed (`*` and `?` are wildcards), so `*CLIENTES` covers `EC*CLIENTES`,
`MP *CLIENTES` and `MERCADOLIVRE*CLIENTES`.

- On statement upload the status line says how many such lines the
  statement has and their dates.
- Reconcile shows a banner counting the open ones across all open
  statements: **Ask Ana** opens the written request (Portuguese, one
  line per payment with date and amount) in Outlook on the web, ready to
  send. `"via": "mailto"` opens the default mail app instead.
- The app sends nothing itself. Opening the request marks those lines as
  asked (`requested` in the same file); the banner then reads "Asked … on"
  with **Ask again**, which lists every line still open.
- Once everything listed was asked, **Dismiss** hides the row (saved as
  `dismissed` in the same file). A new open line, e.g. next month's bill,
  brings it back with only that line to ask.
- A line leaves the list when it gets a receipt.

No file, no rules: nothing is shown. Code: `services/receipt_requests.py`.

## Justifying open items (no receipt)

When a transaction has no receipt and you can't match one — you lost it,
or it's an unidentified charge — type a justification right on the
unmatched card: the `+ justification (no receipt)` field. It prints on
the report's front page in place of the blank `justificativa: ____`
line. Saved per `(statement, transaction)` in
`data/statement_notes.json`; survives re-parses. See
[reports.md](reports.md#justifying-open-items).

## Generating the report

Once a statement is reconciled, **Generate report** (top of the
reconcile header) builds the combined "Prestação de Contas" PDF — a
categorised summary front page plus receipt-image grid pages. The
cardholder is auto-detected from the statement's name. Full detail in
[reports.md](reports.md).

## When the matcher gets it wrong

Common false-positive patterns:

| Pattern                                                          | Cause                                                                                                                                     | Fix                                                                                                                              |
| ---------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------- |
| Score = 0.5 exactly, amounts way off                             | Vendor name overlapped (e.g. "Uber" matched any UBER row) but amounts didn't fit any tolerance bracket — matcher fell back to vendor-only | Unlink, look for the actual receipt later                                                                                        |
| Cross-currency pair                                              | Pre-fix matches from before currency awareness was added                                                                                  | Run Auto-match again with `POST /api/match` (clears old matches first)                                                           |
| Two receipts on same date+amount                                 | Genuine ambiguity (e.g. two coffee runs at the same shop)                                                                                 | Unlink the wrong one, drag the right one onto the txn                                                                            |
| Reconcile board shows 0 paired but receipts table says N matched | Match rows missing `transaction_index` (legacy data from before that column existed)                                                      | Fixed in c152b85; legacy rows backfilled by a one-shot SQL script. If it recurs, the engine now writes the index on every match. |

The audit-trail approach: run Auto-match, scan the board for any
matches with `score < 0.7` (visible in the score chip), and verify
manually. Real matches are usually 0.8+.

## Edge cases worth knowing

- **Estornos/refunds show as credit rows.** Negative statement amounts
  get a green "Estorno" badge, are hidden from the "still needs
  pairing" view, and don't count toward paired/open — a statement
  containing refunds can read complete without them.
- **A charge and its exact refund cancel each other.** When a credit has
  the same description and the same amount (to the cent, opposite sign)
  as a charge within 60 days, the pair nets to zero: the charge gets a
  gray "Cancelado · estorno <date>" badge, needs no receipt, is hidden
  with the matched rows, and leaves the open count. The refund may sit
  on a later statement (the badge then names that file). Pairing is
  computed on read from the parsed rows — nothing is stored — and a
  charge that already has a receipt matched is never cancelled. Logic in
  `services/statement_cancellations.py`.
- **PDF statement re-parses preserve matches by content.** The reparse
  endpoint replaces `statements.transactions` and remaps matches +
  per-line overrides through a (date + amount + description) mapping
  when the row order/count changes. Rows that vanish drop their
  matches; the affected receipts return to `pending`.
- **Reimbursement receipts skip auto-match AND don't show on the
  board.** Only receipts with `expense_type = "corp_card"` are
  considered. Flip a row's expense type on the Receipts tab if you
  want it included.
- **Statements you don't want to match against can be deleted** —
  there's no "soft-disable" for a statement. Deletion is destructive
  but the file stays on disk so you can re-upload.
- **Auto-match preserves manual pairings.** Running it clears only the
  `auto`-kind matches and re-scores; anything you dragged by hand stays
  put, and its receipt + transaction slot are excluded from the new
  pass so they can't be clobbered. So you can hand-fix a few, then run
  Auto-match again to mop up the rest without losing your work.
- **The currency dropdown only lists currencies present in data.**
  After uploading a new statement or adding receipts in a new
  currency, switch tabs or reload the Reconcile page to refresh the
  options.
