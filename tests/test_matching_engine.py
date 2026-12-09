"""Unit tests for the receipt-to-statement matcher."""

import json

from src.services.matching_engine import match_receipts_to_statements


def _receipt(rid, *, date, vendor, amount, expense_type="corp_card"):
    return {
        "id": rid,
        "filename": f"receipt_{rid}.jpg",
        "expense_type": expense_type,
        "metadata": json.dumps({
            "date": date,
            "vendor_name": vendor,
            "total_amount": amount,
        }),
    }


def _statement(sid, transactions):
    return {"id": sid, "transactions": transactions}


def test_exact_match_scores_high():
    receipts = [_receipt(1, date="2026-04-30", vendor="Starbucks", amount=12.50)]
    statements = [_statement(10, [
        {"date": "2026-04-30", "description": "STARBUCKS #123", "amount": 12.50},
    ])]
    result = match_receipts_to_statements(receipts, statements)
    assert len(result["matches"]) == 1
    assert result["matches"][0]["match_score"] >= 0.8
    assert result["unmatched_receipts"] == []
    assert result["unmatched_transactions"] == []


def test_date_within_settlement_window_matches():
    """Corp-card transactions can post a few days after the receipt date."""
    receipts = [_receipt(1, date="2026-04-25", vendor="Uber", amount=24.50)]
    statements = [_statement(10, [
        {"date": "2026-04-28", "description": "UBER TRIP", "amount": 24.50},
    ])]
    result = match_receipts_to_statements(receipts, statements)
    assert len(result["matches"]) == 1


def test_unmatched_when_amount_and_date_diverge():
    receipts = [_receipt(1, date="2026-01-01", vendor="Foo", amount=100.0)]
    statements = [_statement(10, [
        {"date": "2026-04-30", "description": "Bar", "amount": 5.0},
    ])]
    result = match_receipts_to_statements(receipts, statements)
    assert result["matches"] == []
    assert len(result["unmatched_receipts"]) == 1
    assert len(result["unmatched_transactions"]) == 1


def test_each_transaction_only_used_once():
    receipts = [
        _receipt(1, date="2026-04-30", vendor="Starbucks", amount=12.50),
        _receipt(2, date="2026-04-30", vendor="Starbucks", amount=12.50),
    ]
    statements = [_statement(10, [
        {"date": "2026-04-30", "description": "STARBUCKS", "amount": 12.50},
    ])]
    result = match_receipts_to_statements(receipts, statements)
    assert len(result["matches"]) == 1
    assert len(result["unmatched_receipts"]) == 1


def test_amount_alone_does_not_match():
    """Regression: an exact round amount with no date/vendor support used to
    clear the 0.5 threshold and pair unrelated receipts months apart."""
    receipts = [_receipt(1, date="2026-01-05", vendor="Padaria Sol", amount=50.00)]
    statements = [_statement(10, [
        {"date": "2026-06-02", "description": "POSTO SHELL BR", "amount": 50.00},
    ])]
    result = match_receipts_to_statements(receipts, statements)
    assert result["matches"] == []


def test_global_assignment_prevents_stealing():
    """Regression: receipt 1 (weak match) used to claim the transaction first,
    leaving receipt 2 (near-perfect match) unmatched."""
    receipts = [
        _receipt(1, date="2026-04-28", vendor="Cafe", amount=12.50),
        _receipt(2, date="2026-04-30", vendor="Starbucks", amount=12.50),
    ]
    statements = [_statement(10, [
        {"date": "2026-04-30", "description": "STARBUCKS #123", "amount": 12.50},
    ])]
    result = match_receipts_to_statements(receipts, statements)
    assert len(result["matches"]) == 1
    assert result["matches"][0]["receipt_id"] == 2


def test_no_date_receipt_still_matches_on_strong_vendor():
    receipts = [_receipt(1, date=None, vendor="Starbucks", amount=12.50)]
    statements = [_statement(10, [
        {"date": "2026-04-30", "description": "STARBUCKS #123", "amount": 12.50},
    ])]
    result = match_receipts_to_statements(receipts, statements)
    assert len(result["matches"]) == 1


def test_unmatched_transactions_hide_internal_keys():
    receipts = []
    statements = [_statement(10, [
        {"date": "2026-04-30", "description": "X", "amount": 1.0},
    ])]
    result = match_receipts_to_statements(receipts, statements)
    txn = result["unmatched_transactions"][0]["transaction"]
    assert "_statement_id" not in txn
    assert "_txn_index" not in txn


def test_credit_transactions_never_auto_match():
    """An estorno (negative amount) with the SAME date+vendor as a receipt
    reaches the 0.5 gate on date+vendor alone — it must be excluded from the
    candidate pool entirely (refunds don't get receipts)."""
    receipts = [_receipt(1, date="2026-04-30", vendor="Starbucks", amount=12.50)]
    statements = [_statement(10, [
        {"date": "2026-04-30", "description": "STARBUCKS #123", "amount": -12.50,
         "raw_data": {"credit": True}},
    ])]
    result = match_receipts_to_statements(receipts, statements)
    assert result["matches"] == []
    assert len(result["unmatched_receipts"]) == 1


def test_cancelled_charge_is_not_offered_to_the_matcher():
    """A charge netted by an exact estorno needs no receipt — a same-vendor
    receipt must not be paired with it (and the row isn't 'unmatched')."""
    receipts = [_receipt(1, date="2026-09-08", vendor="Booking.com", amount=1920.60)]
    statements = [_statement(10, [
        {"date": "2026-09-08", "description": "EBN*BOOKING COM", "amount": 1920.60},
        {"date": "2026-09-08", "description": "EBN*BOOKING COM", "amount": -1920.60,
         "raw_data": {"credit": True}},
    ])]
    result = match_receipts_to_statements(receipts, statements)
    assert result["matches"] == []
    assert [r["id"] for r in result["unmatched_receipts"]] == [1]
    assert result["unmatched_transactions"] == []


# ─── amount disagreement ─────────────────────────────────────────────────────
#
# Exact date + vendor alone reaches the 0.5 gate. That is only allowed to pair
# when the amounts can't be compared; two known amounts in one currency that
# are nowhere near each other rule the pair out.


def test_same_day_same_vendor_different_amount_does_not_match():
    """Two Uber rides on one day: the receipt for the R$18.40 ride must not be
    pinned to the R$45.90 line just because date and vendor agree."""
    receipts = [_receipt(1, date="2026-04-30", vendor="Uber", amount=18.40)]
    statements = [_statement(10, [
        {"date": "2026-04-30", "description": "UBER *TRIP", "amount": 45.90},
    ])]
    result = match_receipts_to_statements(receipts, statements)
    assert result["matches"] == []
    assert [r["id"] for r in result["unmatched_receipts"]] == [1]


def test_leftover_receipt_is_not_paired_with_a_line_of_another_amount():
    """Once the exact-amount pair is taken, the other receipt (R$30.00) must
    stay open rather than land on the remaining R$45.90 line."""
    receipts = [
        _receipt(1, date="2026-04-30", vendor="Uber", amount=18.40),
        _receipt(2, date="2026-04-30", vendor="Uber", amount=30.00),
    ]
    statements = [_statement(10, [
        {"date": "2026-04-30", "description": "UBER *TRIP", "amount": 18.40},
        {"date": "2026-04-30", "description": "UBER *TRIP", "amount": 45.90},
    ])]
    result = match_receipts_to_statements(receipts, statements)
    assert [(m["receipt_id"], m["transaction_amount"]) for m in result["matches"]] == [(1, 18.40)]
    assert [r["id"] for r in result["unmatched_receipts"]] == [2]


def test_receipt_without_amount_still_pairs_on_date_and_vendor():
    """No amount on the receipt (OCR missed it): nothing to contradict, so
    exact date + vendor still pairs as before."""
    receipts = [_receipt(1, date="2026-04-30", vendor="Uber", amount=None)]
    statements = [_statement(10, [
        {"date": "2026-04-30", "description": "UBER *TRIP", "amount": 45.90},
    ])]
    result = match_receipts_to_statements(receipts, statements)
    assert [m["receipt_id"] for m in result["matches"]] == [1]


def test_other_currency_receipt_still_pairs_on_date_and_vendor():
    """A USD receipt against a BRL-only line: the numbers can't be compared,
    so a different figure is not a contradiction."""
    receipt = _receipt(1, date="2026-04-30", vendor="Uber", amount=18.40)
    receipt["metadata"] = json.dumps({**json.loads(receipt["metadata"]), "currency": "USD"})
    statements = [_statement(10, [
        {"date": "2026-04-30", "description": "UBER *TRIP", "amount": 45.90},
    ])]
    result = match_receipts_to_statements([receipt], statements)
    assert [m["receipt_id"] for m in result["matches"]] == [1]
