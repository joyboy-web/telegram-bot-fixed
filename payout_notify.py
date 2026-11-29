"""
payout_notify.py - NEW file. Messages sent after an admin marks a payout as done.

Imports nothing from the bot files: the caller passes the existing sender (app._tg_send) in.
A failed message NEVER rolls back the payout. One notification per order (payout_notifications.order_id is unique).
"""

import logging
import os
from datetime import datetime, timezone


def _fmt_naira(amount):
    try:
        return "₦{:,.2f}".format(float(amount)).replace(".00", "")
    except Exception:
        return "₦" + str(amount)


def notify_payout_sent(sb, send, payout, product_name, admin_name):
    """
    payout: the payout_logs row AFTER it became SENT. send(chat_id, text) -> bool (app._tg_send).
    Returns True if the seller message was accepted by Telegram.
    """
    order_id = str(payout.get("order_id"))
    ref = str(payout.get("payout_ref") or "")
    receipt = str(payout.get("payout_receipt_url") or "")
    when = (payout.get("marked_at") or datetime.now(timezone.utc).isoformat())[:10]
    amount = _fmt_naira(payout.get("amount"))
    product = str(product_name or "your product")

    seller_text = ("✅ PayLock Payout Successful\nProduct: {p}\nAmount: {a}\nRef: {r}\nDate: {d}\n"
                   "Check your bank. Thank you for using PayLock.").format(p=product, a=amount, r=ref, d=when)
    if receipt.startswith("https://"):
        seller_text += "\nReceipt: " + receipt

    # Idempotency: claim the notification first. A second call hits the unique order_id and stops here.
    try:
        sb.table("payout_notifications").insert({
            "order_id": order_id, "seller_id": str(payout.get("seller_id")),
            "message": seller_text[:1000], "payout_ref": ref,
        }).execute()
    except Exception:
        logging.info("payout_notify: already notified (or table missing) for order %s", order_id)
        return False

    seller_ok = False
    try:
        seller_ok = bool(send(int(payout.get("seller_id")), seller_text))
    except Exception as e:
        logging.warning("payout_notify: seller message failed for order %s (%s)", order_id, type(e).__name__)

    admin_text = "💰 Payout SENT - Order {o}, Seller {s}, Amount {a}, Ref {r}, By Admin {n}".format(
        o=order_id, s=payout.get("seller_name") or payout.get("seller_id"), a=amount, r=ref, n=admin_name)
    if receipt.startswith("https://"):
        admin_text += "\nReceipt: " + receipt
    chat = (os.environ.get("TELEGRAM_ADMIN_CHAT_ID") or "").strip()
    try:
        send(int(chat), admin_text) if chat else None
    except Exception as e:
        logging.warning("payout_notify: admin room message failed for order %s (%s)", order_id, type(e).__name__)

    if not seller_ok:
        # The payout stays SENT. Only flag the failure; an admin-entered receipt link is never overwritten.
        if not receipt:
            try:
                sb.table("payout_logs").update({"payout_receipt_url": "notify_failed"}) \
                    .eq("order_id", order_id).execute()
            except Exception as e:
                logging.warning("payout_notify: could not flag notify_failed (%s)", type(e).__name__)
        else:
            logging.warning("payout_notify: seller message not delivered for order %s (receipt link kept)", order_id)
    return seller_ok
