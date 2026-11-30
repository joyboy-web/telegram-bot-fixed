"""
payout_check.py - helper module for payout_routes.py (written from its usage only).

payout_routes.py uses exactly four names from here:
    STATUSES                     tuple of valid payout_logs.payout_status values (membership test)
    _window()                    timedelta added to "now" to get payout_logs.payout_due_at
    refresh(sb)                  housekeeping before the payout lists are read; return value ignored; never raises
    check_payout_status(sb, id)  the payout_logs row for one request id, or None

It only reads payout_logs, plus one status-label update (PENDING -> DELAYED once the due time has passed).
It never touches wallets, balances, withdrawal_requests, escrow_orders or any amount, and it never approves,
sends or rejects a payout: only process_manual_payout / reject_manual_payout (the database functions) do that.
"""

import logging
from datetime import datetime, timedelta, timezone

# Same values as the payout_logs.payout_status check constraint (payout_setup_atomic.sql).
STATUSES = ("PENDING", "QUEUED", "SENT", "DELAYED", "REJECTED")

# ASSUMED - NEEDS CONFIRMATION: how long after a request the payout is due.
PAYOUT_WINDOW_HOURS = 24


def _window():
    """How long after a payout request the payout is due (used for payout_logs.payout_due_at)."""
    return timedelta(hours=PAYOUT_WINDOW_HOURS)


def refresh(sb):
    """
    Marks still-PENDING payouts whose due time has passed as DELAYED (a label only: the admin can still
    pay or reject them exactly as before). Never raises, because the list routes call it before they read.
    Returns how many rows were relabelled.
    """
    try:
        now = datetime.now(timezone.utc).isoformat()
        res = (
            sb.table("payout_logs")
            .update({"payout_status": "DELAYED"})
            .eq("payout_status", "PENDING")
            .lt("payout_due_at", now)
            .execute()
        )
        return len(res.data or [])
    except Exception as e:
        logging.warning("payout_check.refresh: skipped (%s)", type(e).__name__)
        return 0


def check_payout_status(sb, order_id):
    """
    The payout_logs row for this withdrawal request id (payout_logs.order_id stores the request id as text),
    or None when there is no such row. Callers read row["payout_status"], row["seller_id"], row["seller_name"],
    row["amount"]. A database error is NOT swallowed here, so it can never be mistaken for "no row".
    """
    rows = (
        sb.table("payout_logs")
        .select("*")
        .eq("order_id", str(order_id))
        .limit(1)
        .execute()
        .data
        or []
    )
    return rows[0] if rows else None
