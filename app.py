# =============================================================================
# PayLock — Production Flask backend
# Deploy: gunicorn main:app --bind 0.0.0.0:$PORT   (Procfile: web: gunicorn main:app)
#
# Required env vars:
#   SUPABASE_URL, SUPABASE_SERVICE_KEY
#   PAYSTACK_SECRET_KEY, PAYSTACK_PUBLIC_KEY
#   BOT_TOKEN
#   PAYSTACK_BASE (optional, defaults to https://api.paystack.co)
#
# Required Supabase migrations:
#   users.pin_hash, users.pin_fail_count, users.pin_locked_until
#   users.deleted_at, users.email, users.phone, users.account_name
#   products.is_hidden (see supabase_migration.sql)
#   escrow_orders table
#   products.owner_id (NOT NULL) — must be populated alongside seller_id
#   products.title (NOT NULL) — must be populated alongside name
#   products.price (NOT NULL) — must be populated alongside price_kobo
#
# Optional env vars (additive): ADMIN_ID (Telegram id of the admin; empty = every
#   /api/admin/* route returns 403 and bot /admin answers "Admin only"),
#   BOT_USERNAME (default PayLockOfficialBot), APP_SHORT_NAME (the Mini App short
#   name from BotFather, used for t.me/<bot>/<app>?startapp= bot buttons).
#
# Additive schema this file expects (every use is guarded: a missing table or
# column makes that one feature answer 501 NOT_READY / fall back, never crash):
#   products.code, sales_count, avg_rating, is_boosted, boosted_until, visible
#   users.banned, banned_permanent, referred_by
#   tables: ratings (unique order_id), disputes, product_reports, appeals,
#           referrals (+ commission_count int default 0,
#                        total_commission_kobo bigint default 0), webhook_logs,
#           extra_images
#   NEW tables (all optional, all guarded):
#     support_tickets(id, user_id bigint, message text, order_id text null,
#                     status text default 'pending', created_at timestamptz)
#     chat_messages(id, order_id text, sender_id bigint, text text,
#                   created_at timestamptz default now())
#     referral_commissions(id, order_id text UNIQUE, referrer_id bigint,
#                          referred_id bigint (= the SELLER of the order),
#                          seller_id bigint, price_kobo bigint,
#                          platform_fee_kobo bigint, commission_kobo bigint,
#                          status text default 'pending' (pending/paid/failed),
#                          created_at timestamptz)
#   products.deleted_at (optional; if absent, hidden products are the only
#     'not active' signal used by the seller check)
# =============================================================================

import os
import re
import io
import json
import time
import math
import uuid
import secrets
import threading
import hmac
import hashlib
import base64
import shutil
import subprocess
import tempfile
import zipfile
import logging
from functools import wraps
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl, unquote

import requests
import bcrypt
from flask import Flask, request, jsonify, send_from_directory, abort, Response
from flask_cors import CORS
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from supabase import create_client, Client
from dotenv import load_dotenv
from werkzeug.middleware.proxy_fix import ProxyFix

# -----------------------------------------------------------------------------
# Env + clients
# -----------------------------------------------------------------------------

load_dotenv()

SUPABASE_URL = os.environ.get("SUPABASE_URL")
SUPABASE_SERVICE_KEY = os.environ.get("SUPABASE_SERVICE_KEY")
PAYSTACK_SECRET_KEY = os.environ.get("PAYSTACK_SECRET_KEY")
PAYSTACK_PUBLIC_KEY = os.environ.get("PAYSTACK_PUBLIC_KEY")
BOT_TOKEN = (os.environ.get("BOT_TOKEN") or "").strip()
PAYSTACK_BASE = os.environ.get("PAYSTACK_BASE", "https://api.paystack.co")
WEBAPP_URL = os.environ.get("WEBAPP_URL", "").rstrip("/")
MINI_APP_URL = "https://telegram-bot-fixed-uqmt.onrender.com"
# Shared secret Telegram sends back in X-Telegram-Bot-Api-Secret-Token on every /webhook call.
# Allowed characters: A-Z a-z 0-9 _ -  (1-256 chars). Without it /webhook refuses everything.
TELEGRAM_WEBHOOK_SECRET = (os.environ.get("TELEGRAM_WEBHOOK_SECRET") or "").strip()

logging.basicConfig(level=logging.INFO)
# httpx (used by python-telegram-bot and supabase) logs every request URL at INFO,
# and the Telegram URL contains BOT_TOKEN. Keep these loggers at WARNING.
for _noisy in ("httpx", "httpcore", "hpack", "urllib3"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)

if not all([SUPABASE_URL, SUPABASE_SERVICE_KEY, PAYSTACK_SECRET_KEY, PAYSTACK_PUBLIC_KEY, BOT_TOKEN]):
    logging.warning("One or more required environment variables are missing.")

# Boot safety: a missing SUPABASE_URL / SUPABASE_SERVICE_KEY must not crash the
# import. It logs a clear error instead; requests that need the database will
# fail individually until the variables are set.
supabase: Client = None
try:
    if not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        raise ValueError("SUPABASE_URL and/or SUPABASE_SERVICE_KEY is not set")
    supabase = create_client(SUPABASE_URL, SUPABASE_SERVICE_KEY)
except Exception as exc:
    logging.error(
        "Supabase client was NOT created (%s). Set SUPABASE_URL and "
        "SUPABASE_SERVICE_KEY; database features are unavailable until then.",
        exc,
    )
    supabase = None

PAYSTACK_HEADERS = {
    "Authorization": f"Bearer {PAYSTACK_SECRET_KEY}",
    "Content-Type": "application/json",
}

# -----------------------------------------------------------------------------
# App init
# -----------------------------------------------------------------------------

app = Flask(__name__, static_folder=None)

# Render terminates TLS at its proxy. Trust exactly one proxy hop so that
# get_remote_address (rate limiter) sees the real client IP, not the proxy's.
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)

CORS(app)

# NOTE: memory:// storage is per-process. It is NOT shared across gunicorn
# workers. With more than 1 worker, switch to a Redis storage_uri.
limiter = Limiter(
    get_remote_address,
    app=app,
    default_limits=["200 per minute"],
    storage_uri="memory://",
)

# -----------------------------------------------------------------------------
# Constants
# -----------------------------------------------------------------------------

PLATFORM_FEE_KOBO = 20000          # NGN 200 clean platform profit per sale
PAYSTACK_FEE_CAP_KOBO = 200000     # NGN 2000 cap

WITHDRAWAL_MIN_KOBO = 100000       # NGN 1000 minimum withdrawal
PIN_FAIL_LIMIT = 5
PIN_LOCK_MINUTES = 15

ESCROW_HOLD_HOURS = 48

# Buyer decision reminder (additive). One push + in-chat notice when 24h remain before auto-release.
# Optional column (run once in Supabase; without it the reminder is simply skipped, nothing breaks):
#   alter table escrow_orders add column if not exists reminder_sent_at timestamptz;
DECISION_REMINDER_HOURS = 24
DECISION_REMINDER_TEXT = (
    "You have 1 day left to Confirm Delivery or request a Refund for this order. "
    "If you do nothing, the money will automatically go to the seller."
)

ALLOWED_COVER_EXT = {"jpg", "jpeg", "png", "webp"}
ALLOWED_PRODUCT_EXT = {"zip", "pdf", "mp4", "docx"}
MAX_COVER_BYTES = 5 * 1024 * 1024
MAX_PRODUCT_BYTES = 50 * 1024 * 1024

COVER_BUCKET = "product-covers"
PRODUCT_FILE_BUCKET = "product-files"

INIT_DATA_MAX_AGE_SECONDS = 7 * 24 * 60 * 60  # 7 days — soft/warn-only check

# --- CONFIG (additive) --------------------------------------------------------
BOT_USERNAME = os.environ.get("BOT_USERNAME", "PayLockOfficialBot")
# REPLACE WITH REAL BOT USERNAME / APP SHORT NAME BEFORE DEPLOY
# (set the BOT_USERNAME and APP_SHORT_NAME env vars on Render, or edit here).
_APP_SHORT_NAME_PLACEHOLDER = "REPLACE_WITH_APP_SHORT_NAME"
APP_SHORT_NAME = (os.environ.get("APP_SHORT_NAME") or "app").strip()  # must equal the BotFather Mini App short name (index.html gate uses /app)
# Leave empty until you fill it in (here or via the ADMIN_ID env var).
# While empty, EVERY /api/admin/* route returns 403.
ADMIN_ID = str(os.environ.get("ADMIN_ID", "") or "").strip()

BAN_THRESHOLD = 5                  # CONFIRMED reports/disputes before auto-ban
BOOST_FEE_KOBO = 50000             # NGN 500 per boost
BOOST_HOURS = 24
DAILY_LISTING_LIMIT = 10
PRODUCT_CODE_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
REPORT_REASONS = {"scam": "Scam", "fake": "Fake", "wrong file": "Wrong file", "spam": "Spam"}

# --- CONFIG (additive: referral / support / chat) -----------------------------
REFERRAL_RATE = 0.009              # 0.9% of the sale price ...
REFERRAL_MAX_SALES = 10            # ... on the referred buyer's first 10 released sales
SUPPORT_MESSAGE_MAX = 1000
CHAT_TEXT_MAX = 500

# -----------------------------------------------------------------------------
# Fee model (LOCKED — do not alter)
# -----------------------------------------------------------------------------

def round_half_up(value):
    return int(math.floor(value + 0.5))


PAYSTACK_FLAT_KOBO = 10000            # NGN 100
PAYSTACK_WAIVER_BELOW_KOBO = 250000   # NGN 100 is waived ONLY if Buyer Pays < NGN 2,500


def paystack_fee_kobo(buyer_pays_kobo):
    """1.5% of Buyer Pays (+NGN100 unless Buyer Pays < NGN2,500), capped at NGN2,000. Integer maths only."""
    b = int(buyer_pays_kobo)
    fee = (3 * b + 100) // 200          # exactly round_half_up(b * 0.015)
    if b >= PAYSTACK_WAIVER_BELOW_KOBO:
        fee += PAYSTACK_FLAT_KOBO
    return min(fee, PAYSTACK_FEE_CAP_KOBO)


def _buyer_share_kobo(p):
    """Smallest integer b with b == ceil((PLATFORM_FEE + Paystack(p + b)) / 2). Paystack depends on Buyer Pays, so this is solved, not guessed."""
    seeds = ((20000000 + 15 * p) // 1985,    # waiver branch  (Buyer Pays < NGN 2,500)
             (30000000 + 15 * p) // 1985,    # +NGN100 branch
             (PLATFORM_FEE_KOBO + PAYSTACK_FEE_CAP_KOBO + 1) // 2)   # capped branch
    found = []
    for seed in seeds:
        for b in range(max(0, seed - 6), seed + 7):
            if b == (PLATFORM_FEE_KOBO + paystack_fee_kobo(p + b) + 1) // 2:
                found.append(b)
    if not found:
        raise ValueError("no exact fee solution")
    return min(found)


def calc_fees(price_kobo):
    """PayLock profit (spread - Paystack fee) is EXACTLY PLATFORM_FEE_KOBO (NGN 200.00) for every price."""
    p = int(price_kobo)
    b = _buyer_share_kobo(p)
    ps = paystack_fee_kobo(p + b)
    total = PLATFORM_FEE_KOBO + ps      # spread that must be collected
    s = total - b                       # seller share: equals b, or b-1 kobo when total is odd
    return {
        "paystack_fee_kobo": ps,
        "platform_fee_kobo": PLATFORM_FEE_KOBO,
        "split_kobo": b,
        "seller_share_kobo": s,
        "buyer_pays_kobo": p + b,
        "seller_gets_kobo": p - s,
    }

# -----------------------------------------------------------------------------
# Helpers — generic
# -----------------------------------------------------------------------------

def secure_name(filename):
    name = re.sub(r"[^a-zA-Z0-9._-]", "_", filename or "file")
    return name[-120:]


def _allowed_file(filename, allowed_exts):
    if not filename or "." not in filename:
        return False
    ext = filename.rsplit(".", 1)[-1].lower()
    return ext in allowed_exts


def _lock_seconds_remaining(locked_until):
    """
    Seconds left on a PIN lock (0 if there is no lock, it has expired, or the
    stored value cannot be parsed).
    """
    if not locked_until:
        return 0
    try:
        lu = datetime.fromisoformat(str(locked_until).replace("Z", "+00:00"))
        if lu.tzinfo is None:
            lu = lu.replace(tzinfo=timezone.utc)
        remaining = (lu - datetime.now(timezone.utc)).total_seconds()
        if remaining > 0:
            return int(math.ceil(remaining))
    except ValueError:
        pass
    return 0


def _pin_failure_response(tid, u, error="Incorrect PIN", code="PIN_INVALID"):
    """
    Counts one wrong attempt (PIN or reset code) on users.pin_fail_count and locks at
    PIN_FAIL_LIMIT for PIN_LOCK_MINUTES. Returns the ready (response, status) tuple.
    """
    fails = int(u.get("pin_fail_count") or 0) + 1
    if fails >= PIN_FAIL_LIMIT:
        locked_until = (datetime.now(timezone.utc) + timedelta(minutes=PIN_LOCK_MINUTES)).isoformat()
        supabase.table("users").update({
            "pin_fail_count": 0,
            "pin_locked_until": locked_until,
        }).eq("telegram_id", tid).execute()
        return jsonify({
            "error": "Too many wrong PIN attempts. Try again later.",
            "code": "RATE_LIMITED",
            "retry_after": PIN_LOCK_MINUTES * 60,
        }), 429
    supabase.table("users").update({"pin_fail_count": fails}).eq("telegram_id", tid).execute()
    return jsonify({
        "error": error,
        "code": code,
        "attempts_left": PIN_FAIL_LIMIT - fails,
    }), 401


def _check_pin_and_track(tid, u, pin):
    """
    THE one PIN check (bcrypt vs users.pin_hash) with failure counting + lockout.
    Used by /api/wallet/verify-pin (app entry), withdraw, delete, change-pin,
    deactivate and log-out-all.
    `u` is the users row (needs pin_hash, pin_fail_count, pin_locked_until).
    Returns None when the PIN is correct, otherwise a ready (response, status) tuple.
    """
    pin_hash = u.get("pin_hash")
    try:
        pin_ok = bcrypt.checkpw(pin.encode(), str(pin_hash).encode())
    except ValueError:
        pin_ok = False

    if not pin_ok:
        return _pin_failure_response(tid, u)

    if int(u.get("pin_fail_count") or 0) != 0 or u.get("pin_locked_until"):
        supabase.table("users").update({
            "pin_fail_count": 0,
            "pin_locked_until": None,
        }).eq("telegram_id", tid).execute()
    return None


def _require_pin_if_set(tid, data):
    """
    Server-side PIN gate for sensitive account actions (deactivate, log out all devices).
    Returns None when allowed (correct PIN, or the user has no PIN at all), otherwise a
    ready (response, status) tuple. Same bcrypt check + lockout as every other PIN use.
    """
    res = (
        supabase.table("users")
        .select("pin_hash,pin_fail_count,pin_locked_until")
        .eq("telegram_id", tid)
        .limit(1)
        .execute()
    )
    rows = res.data or []
    if not rows:
        return jsonify({"error": "User not found"}), 404
    u = rows[0]
    if not u.get("pin_hash"):
        return None
    pin = str(data.get("pin") or "")
    if not re.fullmatch(r"\d{4}", pin):
        return jsonify({"error": "A 4-digit PIN is required", "code": "PIN_REQUIRED"}), 400
    remaining = _lock_seconds_remaining(u.get("pin_locked_until"))
    if remaining > 0:
        return jsonify({
            "error": "Too many wrong PIN attempts. Try again later.",
            "code": "RATE_LIMITED",
            "retry_after": remaining,
        }), 429
    return _check_pin_and_track(tid, u, pin)


def _notify_pin_changed(tid, how):
    """Best-effort Telegram message so an unexpected PIN change is noticed. Never raises, never contains the PIN."""
    try:
        _async(_tg_send, tid, f"Your PayLock PIN was {how}. If this was not you, contact support right away.")
    except Exception as e:
        logging.warning("_notify_pin_changed: failed (%s)", type(e).__name__)


def extract_init_data():
    """
    Looks for Telegram initData across every transport method the frontend may
    use, in priority order:
      1. X-Telegram-Init-Data header
      2. Authorization: tma <initData> header
      3. JSON body key: init_data
      4. JSON body key: initData
      5. Form data key: init_data or initData
    Returns the raw initData string, or '' if none found.
    """
    header_val = request.headers.get("X-Telegram-Init-Data", "").strip()
    if header_val:
        return header_val

    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("tma "):
        candidate = auth_header[4:].strip()
        if candidate:
            return candidate

    data = request.get_json(silent=True) or {}
    if data.get("init_data"):
        return str(data["init_data"]).strip()
    if data.get("initData"):
        return str(data["initData"]).strip()

    form_val = request.form.get("init_data") or request.form.get("initData")
    if form_val:
        return form_val.strip()

    return ""


def verify_init_data(init_data):
    """
    Validates Telegram WebApp initData per Telegram's documented HMAC scheme.

    auth_date expiry is a SOFT check (warns only, never blocks) — hard-blocking
    on age caused false "Verification failed" errors for legitimate sessions
    carrying slightly older initData (e.g. across BOT_TOKEN rotation/revoke,
    backgrounded WebApp resumes). Only a hash mismatch blocks authentication.
    """
    try:
        parsed = dict(parse_qsl(init_data, keep_blank_values=True))
    except ValueError:
        logging.warning(
            "verify_init_data: parse_qsl failed, init_data length=%s",
            len(init_data or ""),
        )
        return None

    received_hash = parsed.pop("hash", None)
    if not received_hash:
        logging.warning("verify_init_data: no hash field present in initData")
        return None

    data_check_string = "\n".join(f"{k}={parsed[k]}" for k in sorted(parsed.keys()))
    secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    computed_hash = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()

    if not hmac.compare_digest(computed_hash, received_hash):
        logging.warning(
            "verify_init_data: HASH MISMATCH. received_hash=%s computed_hash=%s bot_token_len=%s",
            received_hash, computed_hash, len(BOT_TOKEN or ""),
        )
        return None

    auth_date = parsed.get("auth_date")
    if auth_date:
        try:
            age_seconds = time.time() - int(auth_date)
            if age_seconds > INIT_DATA_MAX_AGE_SECONDS:
                logging.warning(
                    "verify_init_data: initData is %.0f seconds old (>7 days) — allowing, warn-only",
                    age_seconds,
                )
        except ValueError:
            pass

    user_json = parsed.get("user")
    if not user_json:
        logging.warning("verify_init_data: no 'user' field present in initData")
        return None

    try:
        return json.loads(user_json)
    except (TypeError, ValueError):
        logging.warning("verify_init_data: failed to json.loads the 'user' field")
        return None


def get_or_create_user(tg_user):
    telegram_id = int(tg_user.get("id"))
    try:
        res = supabase.table("users").select("*").eq("telegram_id", telegram_id).limit(1).execute()
        rows = res.data or []
        if rows:
            return rows[0]

        insert_res = supabase.table("users").insert({
            "telegram_id": telegram_id,
            "first_name": tg_user.get("first_name") or "",
            "last_name": tg_user.get("last_name") or "",
            "username": tg_user.get("username") or "",
            "balance_kobo": 0,
        }).execute()
        rows = insert_res.data or []
        return rows[0] if rows else None
    except Exception:
        logging.exception("get_or_create_user failed for telegram_id=%s", telegram_id)
        return None


def require_auth(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        init_data = extract_init_data()
        if not init_data:
            return jsonify({"error": "Unauthorized"}), 401

        tg_user = verify_init_data(init_data)
        if not tg_user:
            return jsonify({"error": "Invalid Telegram session"}), 401

        user = get_or_create_user(tg_user)
        if not user:
            return jsonify({"error": "Could not load user"}), 401

        if user.get("deleted_at"):
            return jsonify({"error": "Account deleted", "code": "ACCOUNT_DELETED"}), 403

        # "Log out all devices": initData issued before the revoke time is refused.
        # _session_revoked fails open, so a database hiccup never locks anyone out.
        if _session_revoked(user, init_data):
            return jsonify({"error": "Session expired. Please reopen the app.", "code": "SESSION_REVOKED"}), 401

        return f(user, *args, **kwargs)
    return wrapper


def _save_card_from_authorization(telegram_id, authorization):
    auth_code = authorization.get("authorization_code")
    if not auth_code:
        return

    existing = (
        supabase.table("saved_cards")
        .select("id")
        .eq("user_id", telegram_id)
        .eq("authorization_code", auth_code)
        .limit(1)
        .execute()
    )
    if existing.data:
        return

    has_any = supabase.table("saved_cards").select("id").eq("user_id", telegram_id).limit(1).execute()
    is_first = not bool(has_any.data)

    supabase.table("saved_cards").insert({
        "user_id": telegram_id,
        "authorization_code": auth_code,
        "last4": authorization.get("last4"),
        "exp_month": authorization.get("exp_month"),
        "exp_year": authorization.get("exp_year"),
        "brand": authorization.get("brand") or authorization.get("card_type"),
        "is_default": is_first,
    }).execute()


def get_held_kobo(telegram_id):
    """
    Sum of seller_gets_kobo currently sitting in escrow (status='held') for this
    user as a seller. Wrapped defensively: if escrow_orders doesn't exist yet
    (migration not run), this returns 0 instead of crashing wallet/balance.
    """
    try:
        res = (
            supabase.table("escrow_orders")
            .select("seller_gets_kobo")
            .eq("seller_id", telegram_id)
            .eq("status", "held")
            .execute()
        )
        return sum(int(r.get("seller_gets_kobo") or 0) for r in (res.data or []))
    except Exception:
        logging.exception("get_held_kobo: escrow_orders lookup failed for telegram_id=%s", telegram_id)
        return 0


# -----------------------------------------------------------------------------
# Helpers — wallet
# -----------------------------------------------------------------------------

def _amount_kobo_from(data):
    """
    Reads an amount from a JSON body. Priority: amount_kobo (kobo),
    amount_naira (naira), amount (naira). Returns int kobo, or None if invalid.
    """
    try:
        if data.get("amount_kobo") not in (None, ""):
            return int(round_half_up(float(data["amount_kobo"])))
        if data.get("amount_naira") not in (None, ""):
            return int(round_half_up(float(data["amount_naira"]) * 100))
        if data.get("amount") not in (None, ""):
            return int(round_half_up(float(data["amount"]) * 100))
    except (TypeError, ValueError):
        return None
    return None


def _restore_balance(telegram_id, amount_kobo):
    """Adds a previously debited amount back onto the user's current balance."""
    res = supabase.table("users").select("balance_kobo").eq("telegram_id", telegram_id).limit(1).execute()
    rows = res.data or []
    current = int(rows[0].get("balance_kobo") or 0) if rows else 0
    supabase.table("users").update({"balance_kobo": current + int(amount_kobo)}).eq("telegram_id", telegram_id).execute()


def _wallet_funding_already_credited(reference):
    """True if a wallet_transactions row for this reference is already marked wallet_funding."""
    res = (
        supabase.table("wallet_transactions")
        .select("id")
        .eq("reference", reference)
        .eq("reason", "wallet_funding")
        .limit(1)
        .execute()
    )
    return bool(res.data)


def _funding_amount_ok(tx, pdata, paid_kobo):
    """True only if Paystack charged NGN and exactly the amount saved when the payment was initialised."""
    try:
        expected = int(tx.get("amount_kobo") or 0)
    except (TypeError, ValueError):
        expected = 0
    currency = str((pdata or {}).get("currency") or "NGN").upper()
    return expected > 0 and int(paid_kobo) == expected and currency == "NGN"


def _credit_wallet_funding(tx, paid_kobo):
    """
    Credits a verified Paystack payment to the wallet exactly once.
    Shared by /api/wallet/verify-transaction and /api/webhook/paystack.

    Returns the new balance (int) if this call credited the wallet, or None if
    the payment was already credited (nothing is credited again).
    """
    reference = tx["reference"]
    user_id = tx["user_id"]

    # Re-check right before crediting (verify + webhook race guard).
    if _wallet_funding_already_credited(reference):
        return None

    # Atomic claim: only one caller can flip pending -> wallet_funding.
    claim = (
        supabase.table("wallet_transactions")
        .update({"reason": "wallet_funding", "amount_kobo": paid_kobo})
        .eq("reference", reference)
        .eq("user_id", user_id)
        .eq("reason", "wallet_funding_pending")
        .execute()
    )
    if not claim.data:
        return None

    try:
        user_res = supabase.table("users").select("balance_kobo").eq("telegram_id", user_id).limit(1).execute()
        rows = user_res.data or []
        current_balance = int(rows[0].get("balance_kobo") or 0) if rows else 0
        new_balance = current_balance + int(paid_kobo)
        supabase.table("users").update({"balance_kobo": new_balance}).eq("telegram_id", user_id).execute()
    except Exception:
        # Credit failed: release the claim so verify/webhook can retry.
        try:
            (
                supabase.table("wallet_transactions")
                .update({"reason": "wallet_funding_pending"})
                .eq("reference", reference)
                .eq("user_id", user_id)
                .eq("reason", "wallet_funding")
                .execute()
            )
        except Exception:
            logging.exception("_credit_wallet_funding: failed to release claim for %s", reference)
        raise

    return new_balance


# =============================================================================
# Helpers — additions (admin, ban, products, escrow, logs, PDF)
# =============================================================================

def _now_iso():
    return datetime.now(timezone.utc).isoformat()


def _parse_ts(value):
    """Parses a Supabase/ISO timestamp to an aware datetime, or None."""
    if not value:
        return None
    s = str(value).replace("Z", "+00:00")
    # Python < 3.11 only accepts 3 or 6 fractional digits; normalise to 6.
    s = re.sub(r"\.(\d+)", lambda m: "." + (m.group(1) + "000000")[:6], s, count=1)
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _is_schema_missing(exc):
    s = str(exc).lower()
    return any(m in s for m in (
        "does not exist", "schema cache", "pgrst205", "pgrst204", "42p01", "42703",
    ))


def _missing_column_in(exc, col):
    s = str(exc).lower()
    return (f"'{col}' column" in s) or (f'column "{col}"' in s) or (f"products.{col}" in s)


def _not_ready():
    return jsonify({"error": "This feature is not available yet", "code": "NOT_READY"}), 501


def _db_error(exc, log_msg):
    """501 NOT_READY when a table/column is missing, otherwise a logged 500."""
    if _is_schema_missing(exc):
        logging.warning("%s: schema not ready (%s)", log_msg, exc)
        return _not_ready()
    logging.exception(log_msg)
    return jsonify({"error": "Something went wrong"}), 500


def _is_admin(user):
    return bool(ADMIN_ID) and str(user.get("telegram_id")) == ADMIN_ID


def admin_only(f):
    """Use BELOW @require_auth. Empty ADMIN_ID means nobody is admin (403)."""
    @wraps(f)
    def wrapper(user, *args, **kwargs):
        if not _is_admin(user):
            return jsonify({"error": "Forbidden", "code": "ADMIN_ONLY"}), 403
        return f(user, *args, **kwargs)
    return wrapper


def _auth_user_or_none():
    """Same checks as require_auth, for routes that are public unless asked."""
    init_data = extract_init_data()
    if not init_data:
        return None
    tg_user = verify_init_data(init_data)
    if not tg_user:
        return None
    user = get_or_create_user(tg_user)
    if not user or user.get("deleted_at"):
        return None
    return user


def _sync_username(telegram_id, username):
    """
    Keeps users.username current. DISPLAY-ONLY: telegram_id is the permanent key
    and is the only thing any lookup uses. Never raises.
    """
    try:
        (
            supabase.table("users")
            .update({"username": username or ""})
            .eq("telegram_id", int(telegram_id))
            .execute()
        )
    except Exception:
        logging.warning("_sync_username: skipped for telegram_id=%s", telegram_id, exc_info=True)


def _banned_response(user):
    if user.get("banned"):
        return jsonify({"error": "Account temporarily banned", "code": "ACCOUNT_BANNED"}), 403
    return None


def _redact_payload(obj, depth=0):
    """Strips card/customer data before anything is written to webhook_logs."""
    sensitive = {"authorization", "authorization_code", "customer", "card", "bin"}
    if depth > 6:
        return None
    if isinstance(obj, dict):
        return {k: _redact_payload(v, depth + 1) for k, v in obj.items() if k not in sensitive}
    if isinstance(obj, list):
        return [_redact_payload(v, depth + 1) for v in obj[:50]]
    return obj


def _log_webhook(reference, event, payload, status):
    try:
        supabase.table("webhook_logs").insert({
            "reference": reference or None,
            "event": event,
            "payload": _redact_payload(payload),
            "status": status,
            "created_at": _now_iso(),
        }).execute()
    except Exception as exc:
        logging.warning("_log_webhook: insert failed (%s)", exc)


def _fetch_all(build, page=1000, max_pages=20):
    """build(start, end) -> query; pages past Supabase's 1000-row default cap."""
    rows = []
    for i in range(max_pages):
        chunk = build(i * page, i * page + page - 1).execute().data or []
        rows.extend(chunk)
        if len(chunk) < page:
            break
    return rows


# ---- products ----------------------------------------------------------------

PRODUCT_EXTRA_COLUMNS = "code,sales_count,avg_rating,is_boosted,boosted_until"


def _new_product_code():
    """6 chars A-Z0-9, unique when the code column exists."""
    for _ in range(10):
        code = "".join(secrets.choice(PRODUCT_CODE_ALPHABET) for _ in range(6))
        try:
            res = supabase.table("products").select("id").eq("code", code).limit(1).execute()
            if not res.data and not _code_tombstoned(code):  # never reuse a live OR a deleted code
                return code
        except Exception:
            return code  # column missing: cannot check; insert fallback handles it
    return ""  # never hand back a colliding code (products_create then lists without one)


def _ensure_code(row):
    """Backfills a missing code on an old product. No-op if the column is absent."""
    if "code" not in row or row.get("code") or row.get("id") is None:
        return
    try:
        code = _new_product_code()
        if not code:
            return
        supabase.table("products").update({"code": code}).eq("id", row["id"]).execute()
        row["code"] = code
    except Exception:
        logging.exception("_ensure_code: backfill failed for product %s", row.get("id"))


def _products_select(apply, with_fees=False):
    """
    apply(columns) -> executed query. Tries the extended column list first and
    falls back to the original columns if the new product columns are not
    migrated yet, so the marketplace never goes blank.
    """
    tail = ",platform_fee_kobo,paystack_fee_kobo" if with_fees else ""
    base = PRODUCT_PUBLIC_COLUMNS + ",is_hidden" + tail
    try:
        return apply(base + "," + PRODUCT_EXTRA_COLUMNS).data or []
    except Exception:
        logging.warning("_products_select: extended columns unavailable, using base columns")
    return apply(base).data or []


def _boost_active(row):
    until = _parse_ts(row.get("boosted_until"))
    if until:
        return until > datetime.now(timezone.utc)
    return bool(row.get("is_boosted"))


def _normalize_product(row):
    row["visible"] = not bool(row.pop("is_hidden", False))
    try:
        row["sales_count"] = int(row.get("sales_count") or 0)
    except (TypeError, ValueError):
        row["sales_count"] = 0
    try:
        row["avg_rating"] = round(float(row.get("avg_rating") or 0), 2)
    except (TypeError, ValueError):
        row["avg_rating"] = 0
    row["is_boosted"] = _boost_active(row)
    row.setdefault("code", None)
    if row.get("code"):
        bare = str(row["code"])
        while bare.lower().startswith("prod_"):  # strip every prod_ prefix, add it once
            bare = bare[5:]
        row["share_link"] = _app_link(f"prod_{bare}") or f"https://t.me/{BOT_USERNAME}?start=prod_{bare}"
    return row


def _code_tombstoned(code):
    """True if this product code belonged to a product that was deleted. False if unknown."""
    try:
        res = supabase.table("deleted_product_codes").select("code").eq("code", str(code).upper()).limit(1).execute()
        return bool(res.data)
    except Exception:
        return False


def _find_product(key, mode="any", include_hidden=False):
    """
    Finds one PUBLIC product by code or id (hidden products return None unless
    include_hidden=True, in which case the row comes back with visible=False).
    mode='code' looks at the code column only (GET /api/products?code=).
    """
    key = str(key or "").strip()
    if not key:
        return None
    code = (key[5:] if key.lower().startswith("prod_") else key).upper()
    code_ok = bool(re.fullmatch(r"[A-Z0-9]{6}", code))

    if mode == "code" or key.lower().startswith("prod_"):
        if code_ok and _code_tombstoned(code):
            return None  # deleted link: 404, never falls through to another product
        order = [("code", code)] if code_ok else []
    elif key.isdigit():
        order = [("id", key)] + ([("code", code)] if code_ok else [])
    else:
        order = ([("code", code)] if code_ok else []) + [("id", key)]

    for col, val in order:
        try:
            rows = _products_select(
                lambda cols: supabase.table("products").select(cols).eq(col, val).limit(1).execute(),
                with_fees=True,
            )
        except Exception:
            continue  # bad id format for the column type, or column missing
        if not rows:
            continue
        row = rows[0]
        if row.get("is_hidden") and not include_hidden:
            return None
        _ensure_code(row)
        return _normalize_product(row)
    return None


def _fresh_product(product_id):
    """One product read straight from the database (hidden ones included). None on any failure."""
    try:
        return _find_product(product_id, mode="any", include_hidden=True)
    except Exception:
        logging.warning("_fresh_product: lookup failed for %s", product_id, exc_info=True)
        return None


MAX_EXTRA_IMAGES = 3


def _save_extra_images(tid, product_id):
    """
    Reads extra_images (repeatable), extra_image_1..3 from the current multipart
    request; keeps at most 3 valid JPG/PNG/WEBP files of <= 5MB; uploads them to
    COVER_BUCKET and records them in extra_images. Invalid files are skipped and
    a missing extra_images table is skipped silently. Returns the saved count.
    """
    candidates = list(request.files.getlist("extra_images"))
    for key in ("extra_image_1", "extra_image_2", "extra_image_3"):
        candidates.extend(request.files.getlist(key))

    saved = 0
    for f in candidates:
        if saved >= MAX_EXTRA_IMAGES:
            break
        try:
            if not f or not f.filename or not _allowed_file(f.filename, ALLOWED_COVER_EXT):
                continue
            blob = f.read()
            if not blob or len(blob) > MAX_COVER_BYTES:
                continue
            position = saved + 1
            path = f"{tid}/{uuid.uuid4().hex}_extra_{position}_{secure_name(f.filename)}"
            supabase.storage.from_(COVER_BUCKET).upload(
                path=path,
                file=blob,
                file_options={"content-type": f.mimetype or "image/jpeg"},
            )
            url = supabase.storage.from_(COVER_BUCKET).get_public_url(path)
            try:
                supabase.table("extra_images").insert({
                    "product_id": product_id,
                    "image_url": url,
                    "position": position,
                    "created_at": _now_iso(),
                }).execute()
            except Exception as exc:
                if _is_schema_missing(exc):
                    return saved  # table not created yet: skip silently
                logging.warning("_save_extra_images: insert failed for product %s", product_id, exc_info=True)
                continue
            saved += 1
        except Exception:
            logging.warning("_save_extra_images: one image skipped for product %s", product_id, exc_info=True)
    return saved


def _refresh_product_sales(product_id):
    try:
        res = (
            supabase.table("escrow_orders")
            .select("id", count="exact")
            .eq("product_id", product_id)
            .eq("status", "released")
            .execute()
        )
        supabase.table("products").update({"sales_count": int(res.count or 0)}).eq("id", product_id).execute()
    except Exception:
        logging.warning("_refresh_product_sales: skipped for product %s", product_id, exc_info=True)


def _refresh_product_rating(product_id):
    try:
        rows = _fetch_all(lambda a, b: (
            supabase.table("ratings").select("stars").eq("product_id", product_id).order("id").range(a, b)
        ))
        stars = [int(r["stars"]) for r in rows if r.get("stars")]
        avg = round(sum(stars) / len(stars), 2) if stars else 0
        supabase.table("products").update({"avg_rating": avg}).eq("id", product_id).execute()
    except Exception:
        logging.warning("_refresh_product_rating: skipped for product %s", product_id, exc_info=True)


# ---- escrow ------------------------------------------------------------------

def _credit_balance(telegram_id, amount_kobo):
    """Adds money to a wallet with a compare-and-set so concurrent changes are not lost."""
    for _ in range(5):
        res = supabase.table("users").select("balance_kobo").eq("telegram_id", telegram_id).limit(1).execute()
        rows = res.data or []
        if not rows:
            raise RuntimeError("user not found")
        current = int(rows[0].get("balance_kobo") or 0)
        upd = (
            supabase.table("users")
            .update({"balance_kobo": current + int(amount_kobo)})
            .eq("telegram_id", telegram_id)
            .eq("balance_kobo", current)
            .execute()
        )
        if upd.data:
            return current + int(amount_kobo)
    raise RuntimeError("balance kept changing, credit not applied")


def _escrow_get(order_id):
    try:
        res = supabase.table("escrow_orders").select("*").eq("id", order_id).limit(1).execute()
        rows = res.data or []
        return rows[0] if rows else None
    except Exception:
        logging.warning("_escrow_get: lookup failed for %s", order_id, exc_info=True)
        return None


def _mark_referral_rewarded(*user_ids):
    """Flags (does not pay) the referral reward on a referred user's first release."""
    for uid in user_ids:
        try:
            (
                supabase.table("referrals")
                .update({"rewarded": True})
                .eq("referred_id", int(uid))
                .eq("rewarded", False)
                .execute()
            )
        except Exception:
            logging.warning("_mark_referral_rewarded: skipped for %s", uid, exc_info=True)


# ---- referral commission (paid ONLY out of the order's own platform fee) -------

def _referral_commission_amount(price_kobo, platform_fee_kobo):
    """
    Commission = MIN( round(price_kobo * 0.9%), platform_fee_kobo of THIS order ).
    No platform fee collected -> 0. Never negative, never above the fee.
    """
    try:
        price = int(price_kobo or 0)
        fee = int(platform_fee_kobo or 0)
    except (TypeError, ValueError):
        return 0
    if price <= 0 or fee <= 0:
        return 0
    return max(0, min(round_half_up(price * REFERRAL_RATE), fee))


def _is_seller(telegram_id):
    """
    True ONLY if the user has at least one ACTIVE listing: is_hidden = False AND
    deleted_at IS NULL. Hidden or deleted listings do not count, so a former
    seller with 0 active listings is a buyer and may earn commission.
    Returns False if there is no active listing, None if it could not be checked
    (callers treat None as 'do not pay').
    """
    try:
        key = str(int(telegram_id))

        def active(check_deleted):
            q = supabase.table("products").select("id").eq("seller_id", key).eq("is_hidden", False)
            if check_deleted:
                q = q.is_("deleted_at", "null")
            return q.limit(1).execute().data or []

        try:
            return bool(active(True))
        except Exception as exc:
            if not _is_schema_missing(exc):
                raise
            # products.deleted_at is not migrated: deleted accounts' products are
            # is_hidden=True already, so the is_hidden check alone is still correct.
            return bool(active(False))
    except Exception:
        logging.warning("_is_seller: lookup failed for %s", telegram_id, exc_info=True)
        return None


def _bump_referral_totals(referred_id, commission_kobo):
    """referrals.commission_count +1 and total_commission_kobo += commission (compare-and-set)."""
    for _ in range(5):
        rows = (
            supabase.table("referrals").select("commission_count,total_commission_kobo")
            .eq("referred_id", int(referred_id)).limit(1).execute()
        ).data or []
        if not rows:
            return
        cnt = int(rows[0].get("commission_count") or 0)
        tot = int(rows[0].get("total_commission_kobo") or 0)
        upd = (
            supabase.table("referrals")
            .update({"commission_count": cnt + 1, "total_commission_kobo": tot + int(commission_kobo)})
            .eq("referred_id", int(referred_id))
            .eq("commission_count", cnt)
            .execute()
        )
        if upd.data:
            return
    logging.warning("_bump_referral_totals: gave up for referred_id=%s", referred_id)


def _settle_commission(row):
    """
    Pays ONE referral_commissions row (status pending/failed) to the referrer.
    Idempotent: the row is claimed with a compare-and-set on status, and an
    existing REF-<order_id> wallet transaction is never credited twice.
    On a credit failure the row is KEPT with status='failed' so a later retry
    can pay it. Returns {"status": paid|already_paid|failed|zero_commission, ...}.
    """
    order_id = str(row["order_id"])
    referrer_id = int(row["referrer_id"])
    referred_id = int(row["referred_id"])
    amount = int(row.get("commission_kobo") or 0)
    if amount <= 0:
        return {"status": "zero_commission", "commission_kobo": 0}

    claim = (
        supabase.table("referral_commissions")
        .update({"status": "paid"})
        .eq("order_id", order_id)
        .in_("status", ["pending", "failed"])
        .execute()
    )
    if not claim.data:
        return {"status": "already_paid", "commission_kobo": 0}  # paid, or another caller holds it

    reference = f"REF-{order_id}"
    already_credited = False
    try:
        already_credited = bool(
            (supabase.table("wallet_transactions").select("id").eq("reference", reference).limit(1).execute()).data
        )
        if not already_credited:
            _credit_balance(referrer_id, amount)
    except Exception:
        logging.exception("_settle_commission: credit failed for order %s, keeping row as failed", order_id)
        try:
            (
                supabase.table("referral_commissions")
                .update({"status": "failed"})
                .eq("order_id", order_id)
                .eq("status", "paid")
                .execute()
            )
        except Exception:
            logging.exception("_settle_commission: CRITICAL could not mark order %s failed", order_id)
        return {"status": "failed", "commission_kobo": 0}

    if not already_credited:
        try:
            supabase.table("wallet_transactions").insert({
                "user_id": referrer_id,
                "type": "credit",
                "amount_kobo": amount,
                "reason": "referral_commission",
                "reference": reference,
            }).execute()
        except Exception:
            logging.exception("_settle_commission: credited but transaction row failed for order %s", order_id)
        try:
            _bump_referral_totals(referred_id, amount)
        except Exception:
            logging.warning("_settle_commission: referrals totals not updated for %s", referred_id, exc_info=True)
    return {"status": "paid", "commission_kobo": amount}


def _retry_pending_commissions(referrer_id=None, limit=25):
    """
    Retries referral_commissions rows with status pending/failed (optionally only
    one referrer's). Safe to call any number of times: _settle_commission claims
    each row, so the same order_id can never pay twice. Never raises.
    Returns the number of rows paid by this call.
    """
    try:
        q = supabase.table("referral_commissions").select("*").in_("status", ["pending", "failed"])
        if referrer_id is not None:
            q = q.eq("referrer_id", int(referrer_id))
        rows = q.limit(int(limit)).execute().data or []
    except Exception as exc:
        if _is_schema_missing(exc):
            logging.info("_retry_pending_commissions: schema not ready (%s)", exc)
        else:
            logging.warning("_retry_pending_commissions: lookup failed", exc_info=True)
        return 0
    paid = 0
    for r in rows:
        try:
            if _settle_commission(r).get("status") == "paid":
                paid += 1
        except Exception:
            logging.warning("_retry_pending_commissions: row skipped (order %s)", r.get("order_id"), exc_info=True)
    return paid


def _pay_referral_commission(order, prior_status="held"):
    """
    Pays the referrer of the SELLER 0.9% of the sale, capped at the platform fee
    collected on this exact order. Commission is on the referred person's sales
    AS A SELLER: referred_id = order.seller_id, referrer = users.referred_by of
    the seller, and the "first 10" limit counts released orders where
    seller_id = referred_id (the referred user's own purchases never count).
    Called ONLY by _release_escrow, ONLY for held -> released. Never raises into
    the release; returns {"status": ..., "commission_kobo": n}.
    Statuses: paid, failed (row kept, retried later), pending, already_paid,
              not_applicable, blocked_*, limit_reached, zero_commission, not_ready, error.
    """
    try:
        if prior_status != "held":
            return {"status": "not_applicable", "commission_kobo": 0}  # disputed/refunded never pay

        order_id = str(order.get("id"))
        buyer_id = int(order["buyer_id"])
        seller_id = int(order["seller_id"])          # the referred user (earner of the sale)
        if buyer_id == seller_id:
            return {"status": "blocked_self_sale", "commission_kobo": 0}

        # Referrer = users.referred_by of the SELLER (never of the buyer).
        seller_rows = (
            supabase.table("users").select("telegram_id,referred_by")
            .eq("telegram_id", seller_id).limit(1).execute()
        ).data or []
        if not seller_rows or not seller_rows[0].get("referred_by"):
            return {"status": "not_applicable", "commission_kobo": 0}
        referrer_id = int(seller_rows[0]["referred_by"])
        referred_id = seller_id

        if referrer_id == referred_id:
            return {"status": "blocked_self_referral", "commission_kobo": 0}
        if referrer_id == buyer_id:
            return {"status": "blocked_circular_sale", "commission_kobo": 0}

        commission = _referral_commission_amount(order.get("price_kobo"), order.get("platform_fee_kobo"))
        if commission <= 0:
            return {"status": "zero_commission", "commission_kobo": 0}

        # Seller-Ban ON: a referrer with an ACTIVE listing earns N0. Unknown -> do not pay.
        if _is_seller(referrer_id) is not False:
            return {"status": "blocked_seller_inviter", "commission_kobo": 0}

        inviter = (
            supabase.table("users").select("telegram_id,deleted_at")
            .eq("telegram_id", referrer_id).limit(1).execute()
        ).data or []
        if not inviter or inviter[0].get("deleted_at"):
            return {"status": "blocked_inviter_unavailable", "commission_kobo": 0}

        # One row per order (unique order_id). An existing unpaid row is left to the retry.
        existing = (
            supabase.table("referral_commissions").select("status")
            .eq("order_id", order_id).limit(1).execute()
        ).data or []
        if existing:
            return {"status": "already_paid" if existing[0].get("status") == "paid" else "pending",
                    "commission_kobo": 0}

        # First 10 released sales of the referred user AS SELLER (this order is already
        # 'released', so it is counted: the 11th released sale gives a count of 11).
        sales = int((
            supabase.table("escrow_orders").select("id", count="exact")
            .eq("seller_id", referred_id).eq("status", "released").execute()
        ).count or 0)
        if sales > REFERRAL_MAX_SALES:
            return {"status": "limit_reached", "commission_kobo": 0}

        # Insert as pending FIRST (unique(order_id) stops a concurrent double insert),
        # then try to credit. The row is never deleted on failure.
        try:
            supabase.table("referral_commissions").insert({
                "order_id": order_id,
                "referrer_id": referrer_id,
                "referred_id": referred_id,
                "seller_id": seller_id,
                "price_kobo": int(order.get("price_kobo") or 0),
                "platform_fee_kobo": int(order.get("platform_fee_kobo") or 0),
                "commission_kobo": commission,
                "status": "pending",
                "created_at": _now_iso(),
            }).execute()
        except Exception as exc:
            if "duplicate" in str(exc).lower() or "23505" in str(exc):
                return {"status": "already_paid", "commission_kobo": 0}
            raise

        return _settle_commission({
            "order_id": order_id, "referrer_id": referrer_id,
            "referred_id": referred_id, "commission_kobo": commission,
        })
    except Exception as exc:
        if _is_schema_missing(exc):
            logging.warning("_pay_referral_commission: schema not ready (%s)", exc)
            return {"status": "not_ready", "commission_kobo": 0}
        logging.exception("_pay_referral_commission: failed for order %s", order.get("id"))
        return {"status": "error", "commission_kobo": 0}


def _release_escrow(order_id, from_statuses=("held",)):
    """
    Atomically moves the order to 'released' and pays the seller.
    Returns the order row, or None if it was not in a releasable state.
    Raises only if the seller could not be credited (status is put back first).
    """
    order = _escrow_get(order_id)
    if not order or order.get("status") not in from_statuses:
        return None
    prior = order["status"]
    claim = (
        supabase.table("escrow_orders")
        .update({"status": "released"})
        .eq("id", order_id)
        .eq("status", prior)
        .execute()
    )
    if not claim.data:
        return None

    seller_id = int(order["seller_id"])
    amount = int(order.get("seller_gets_kobo") or 0)
    try:
        _credit_balance(seller_id, amount)
    except Exception:
        logging.exception("_release_escrow: crediting seller failed for order %s", order_id)
        try:
            supabase.table("escrow_orders").update({"status": prior}).eq("id", order_id).eq("status", "released").execute()
        except Exception:
            logging.exception("_release_escrow: CRITICAL could not restore status for order %s", order_id)
        raise

    try:
        supabase.table("wallet_transactions").insert({
            "user_id": seller_id,
            "type": "credit",
            "amount_kobo": amount,
            "reason": "escrow_release",
            "reference": f"{order.get('reference') or order_id}-REL",
        }).execute()
    except Exception:
        logging.exception("_release_escrow: seller credited but transaction row failed for order %s", order_id)

    _refresh_product_sales(order.get("product_id"))
    _mark_referral_rewarded(order.get("buyer_id"), seller_id)
    # Referral commission: separate credit to the referrer, funded only from this
    # order's platform fee. seller_gets_kobo above is untouched. Never blocks a release.
    try:
        _pay_referral_commission(order, prior)
    except Exception:
        logging.exception("_release_escrow: referral commission step failed for order %s", order_id)
    order["status"] = "released"
    try:
        _async(_deliver_after_release, dict(order))   # bot sends the CLEAN file + receipt link; never blocks a release
    except Exception:
        logging.warning("_release_escrow: delivery step skipped for order %s", order_id, exc_info=True)
    return order


def _refund_escrow(order_id, from_statuses=("held", "disputed")):
    """
    Auto-refund helper: pays buyer_pays_kobo back to the buyer, sets the order to
    'refunded' and logs an escrow_refund transaction. Returns the order or None.
    """
    order = _escrow_get(order_id)
    if not order or order.get("status") not in from_statuses:
        return None
    prior = order["status"]
    claim = (
        supabase.table("escrow_orders")
        .update({"status": "refunded"})
        .eq("id", order_id)
        .eq("status", prior)
        .execute()
    )
    if not claim.data:
        return None

    buyer_id = int(order["buyer_id"])
    amount = int(order.get("buyer_pays_kobo") or 0)
    try:
        _credit_balance(buyer_id, amount)
    except Exception:
        logging.exception("_refund_escrow: crediting buyer failed for order %s", order_id)
        try:
            supabase.table("escrow_orders").update({"status": prior}).eq("id", order_id).eq("status", "refunded").execute()
        except Exception:
            logging.exception("_refund_escrow: CRITICAL could not restore status for order %s", order_id)
        raise

    try:
        supabase.table("wallet_transactions").insert({
            "user_id": buyer_id,
            "type": "credit",
            "amount_kobo": amount,
            "reason": "escrow_refund",
            "reference": f"{order.get('reference') or order_id}-REF",
        }).execute()
    except Exception:
        logging.exception("_refund_escrow: buyer credited but transaction row failed for order %s", order_id)

    order["status"] = "refunded"
    return order


def _open_dispute(user, order_id, reason, require_reason=False):
    """Shared by /api/dispute and /api/escrow/dispute. Returns (response, status)."""
    tid = int(user["telegram_id"])
    order_id = str(order_id or "").strip()
    reason = str(reason or "").strip()[:1000]
    if not order_id:
        return jsonify({"error": "order_id required"}), 400
    if require_reason and not reason:
        return jsonify({"error": "reason is required"}), 400

    order = _escrow_get(order_id)
    if not order:
        return jsonify({"error": "Order not found"}), 404
    if tid not in (int(order.get("buyer_id") or 0), int(order.get("seller_id") or 0)):
        return jsonify({"error": "Forbidden"}), 403
    if order.get("status") != "held":
        return jsonify({"error": "Only held orders can be disputed", "code": "ORDER_NOT_HELD"}), 400

    # Freeze first: this is what protects the money.
    claim = (
        supabase.table("escrow_orders")
        .update({"status": "disputed"})
        .eq("id", order_id)
        .eq("status", "held")
        .execute()
    )
    if not claim.data:
        return jsonify({"error": "Order changed, please retry"}), 409

    try:
        supabase.table("disputes").insert({
            "order_id": order.get("id"),
            "product_id": order.get("product_id"),
            "opener_id": tid,
            "buyer_id": order.get("buyer_id"),
            "seller_id": order.get("seller_id"),
            "reason": reason,
            "status": "open",
            "created_at": _now_iso(),
        }).execute()
    except Exception:
        logging.exception("_open_dispute: escrow frozen but dispute record failed for order %s", order_id)
    return jsonify({"ok": True, "status": "success"}), 200


# ---- ban / appeal ------------------------------------------------------------

def _update_user_flags(telegram_id, fields):
    try:
        supabase.table("users").update(fields).eq("telegram_id", telegram_id).execute()
    except Exception as exc:
        if "banned_permanent" in fields and _is_schema_missing(exc):
            reduced = {k: v for k, v in fields.items() if k != "banned_permanent"}
            supabase.table("users").update(reduced).eq("telegram_id", telegram_id).execute()
        else:
            raise


def _ban_user(seller_id, permanent=False):
    fields = {"banned": True}
    if permanent:
        fields["banned_permanent"] = True
    _update_user_flags(int(seller_id), fields)
    try:
        supabase.table("products").update({"is_hidden": True}).eq("seller_id", str(seller_id)).execute()
    except Exception:
        logging.exception("_ban_user: hiding products failed for %s", seller_id)


def _unban_user(seller_id):
    _update_user_flags(int(seller_id), {"banned": False, "banned_permanent": False})
    try:
        res = supabase.table("users").select("deleted_at").eq("telegram_id", int(seller_id)).limit(1).execute()
        rows = res.data or []
        if rows and not rows[0].get("deleted_at"):  # never unhide a deleted account's products
            supabase.table("products").update({"is_hidden": False}).eq("seller_id", str(seller_id)).execute()
    except Exception:
        logging.exception("_unban_user: unhiding products failed for %s", seller_id)


def _check_auto_ban(seller_id):
    """Bans the seller once BAN_THRESHOLD (5) CONFIRMED reports+disputes exist. Never on 3."""
    try:
        seller_id = int(seller_id)
    except (TypeError, ValueError):
        return False
    total = 0
    for table in ("product_reports", "disputes"):
        try:
            res = (
                supabase.table(table)
                .select("id", count="exact")
                .eq("seller_id", seller_id)
                .eq("status", "confirmed")
                .execute()
            )
            total += int(res.count or 0)
        except Exception:
            logging.warning("_check_auto_ban: could not count %s", table, exc_info=True)
    if total < BAN_THRESHOLD:
        return False
    try:
        _ban_user(seller_id)
        return True
    except Exception:
        logging.exception("_check_auto_ban: ban failed for %s", seller_id)
        return False


# ---- referral ----------------------------------------------------------------

def _handle_referral(user, init_data):
    """
    ref_<id> / inv_<id> start_param -> users.referred_by + referrals row. prod_* is ignored.
    Blocked: self-referral, double referral, deleted/unknown inviter, seller inviter.
    """
    try:
        sp = dict(parse_qsl(init_data, keep_blank_values=True)).get("start_param") or ""
        m = re.fullmatch(r"(?:ref|inv)_(\d{1,15})", sp)
        if not m:
            return
        inviter = int(m.group(1))
        me = int(user["telegram_id"])
        if inviter == me:
            return "self"
        if user.get("referred_by"):
            return "already"
        inv = supabase.table("users").select("telegram_id,deleted_at").eq("telegram_id", inviter).limit(1).execute()
        rows = inv.data or []
        if not rows or rows[0].get("deleted_at"):
            return "invalid"
        if _is_seller(inviter) is True:  # Seller-Ban: buyer-only referral
            return "blocked_seller"
        upd = (
            supabase.table("users")
            .update({"referred_by": inviter})
            .eq("telegram_id", me)
            .is_("referred_by", "null")
            .execute()
        )
        if not upd.data:
            return "already"
        user["referred_by"] = inviter
        supabase.table("referrals").insert({
            "referrer_id": inviter,
            "referred_id": me,
            "created_at": _now_iso(),
            "rewarded": False,
        }).execute()
        return "recorded"
    except Exception:
        logging.warning("_handle_referral: skipped", exc_info=True)
        return "error"


# ---- minimal PDF writer (no extra dependency) --------------------------------

def _pdf_text(value, limit=90):
    s = re.sub(r"[\r\n\t]", " ", str(value if value is not None else "-"))[:limit]
    s = s.encode("latin-1", "replace").decode("latin-1")
    return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _build_simple_pdf(title, rows):
    """One-page A4 text PDF (Helvetica). rows = [(label, value), ...]."""
    ops = [f"BT /F2 20 Tf 50 790 Td ({_pdf_text(title)}) Tj ET"]
    y = 750
    for label, value in rows:
        ops.append(f"BT /F2 11 Tf 50 {y} Td ({_pdf_text(label, 40)}) Tj ET")
        ops.append(f"BT /F1 11 Tf 210 {y} Td ({_pdf_text(value)}) Tj ET")
        y -= 22
    stream = "\n".join(ops).encode("latin-1", "replace")
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
        b"/Resources << /Font << /F1 4 0 R /F2 5 0 R >> >> /Contents 6 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
    ]
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objs, start=1):
        offsets.append(out.tell())
        out.write(f"{i} 0 obj\n".encode() + body + b"\nendobj\n")
    xref = out.tell()
    out.write(f"xref\n0 {len(objs) + 1}\n".encode())
    out.write(b"0000000000 65535 f \n")
    for off in offsets:
        out.write(f"{off:010d} 00000 n \n".encode())
    out.write(f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return out.getvalue()


# ---- Telegram delivery helpers (support + chat push) -------------------------

def _async(fn, *args):
    """Runs a notification in a daemon thread so the request never waits on Telegram."""
    try:
        threading.Thread(target=fn, args=args, daemon=True).start()
    except Exception:
        logging.warning("_async: could not start thread", exc_info=True)


def _tg_send(chat_id, text):
    """Bot API sendMessage with an Open PayLock button. True only if Telegram accepted it. Never raises."""
    try:
        if not BOT_TOKEN or not chat_id:
            return False
        res = requests.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
            json={
                "chat_id": int(chat_id),
                "text": str(text)[:4000],
                "reply_markup": {"inline_keyboard": [[{"text": "Open PayLock", "web_app": {"url": MINI_APP_URL}}]]},
            },
            timeout=8,
        )
        return bool(res.ok)
    except Exception as e:
        logging.warning("_tg_send: failed for chat_id=%s (%s)", chat_id, type(e).__name__)   # type only: the exception text/URL contains the bot token
        return False


def _notify_admin_support(ticket):
    """Tells the admin about a new ticket; on success the ticket becomes 'delivered'."""
    try:
        if not ADMIN_ID.isdigit() or not isinstance(ticket, dict):
            return
        text = (
            f"New support ticket #{ticket.get('id', '')}\n"
            f"From: {_user_label(ticket.get('user_id'))}\n\n{ticket.get('message', '')}\n\n"
            "Reply in PayLock: Settings > Admin Panel > Support Inbox"
        )
        if _tg_send(ADMIN_ID, text) and ticket.get("id") is not None:
            (
                supabase.table("support_tickets").update({"status": "delivered"})
                .eq("id", ticket["id"]).eq("status", "sent").execute()
            )
    except Exception:
        logging.warning("_notify_admin_support: skipped", exc_info=True)


def _notify_chat_recipient(order, sender_id, text):
    """Pushes a seller<->buyer chat message to the other party (respects notify_message)."""
    try:
        buyer, seller = int(order.get("buyer_id") or 0), int(order.get("seller_id") or 0)
        to = seller if int(sender_id) == buyer else buyer
        if not to or to == int(sender_id):
            return
        try:
            if _settings_get_row(to).get("notify_message") is False:
                return
        except Exception:
            pass
        role = "buyer" if int(sender_id) == buyer else "seller"
        _tg_send(to, f"New message from the {role} on your PayLock order:\n\n{str(text)[:300]}")
    except Exception:
        logging.warning("_notify_chat_recipient: skipped", exc_info=True)


# ---- support tickets (shared by POST /api/support and bot /support) ----------

def _create_support_ticket(telegram_id, message, order_id=None):
    """
    Inserts a pending support ticket and returns the saved row. Raises on any
    database error (a missing table/column is mapped to 501 / a bot notice by
    the callers).
    """
    payload = {
        "user_id": int(telegram_id),
        "message": str(message)[:SUPPORT_MESSAGE_MAX],
        "status": "pending",
        "created_at": _now_iso(),
    }
    if order_id:
        payload["order_id"] = str(order_id)
    payload["status"] = "sent"  # saved on the server (single tick); 'delivered' once the admin is notified
    try:
        rows = supabase.table("support_tickets").insert(payload).execute().data or []
    except Exception as exc:
        if _is_schema_missing(exc):
            raise
        payload["status"] = "pending"  # a status check constraint refused 'sent'
        rows = supabase.table("support_tickets").insert(payload).execute().data or []
    ticket = rows[0] if rows else payload
    _async(_notify_admin_support, ticket)
    return ticket


# ---- admin summary (shared by bot /admin; same tables as /api/admin/*) --------

def _count_rows(table, col="id", **eq):
    q = supabase.table(table).select(col, count="exact")
    for k, v in eq.items():
        q = q.eq(k, v)
    return int(q.execute().count or 0)


def _admin_stats():
    """Text-ready admin numbers. Every figure is guarded: a failure shows 'n/a'."""
    stats = {
        "orders_today": "n/a", "volume_today_kobo": None, "open_disputes": "n/a",
        "reports": "n/a", "appeals": "n/a", "users": "n/a",
    }
    today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    try:
        rows = _fetch_all(lambda a, b: (
            supabase.table("escrow_orders").select("id,price_kobo")
            .gte("created_at", today).order("id").range(a, b)
        ))
        stats["orders_today"] = len(rows)
        stats["volume_today_kobo"] = sum(int(r.get("price_kobo") or 0) for r in rows)
    except Exception:
        logging.warning("_admin_stats: orders unavailable", exc_info=True)
    for key, table, col, eq in (
        ("open_disputes", "disputes", "id", {"status": "open"}),
        ("reports", "product_reports", "id", {"status": "pending"}),
        ("appeals", "appeals", "id", {"status": "pending"}),
        ("users", "users", "telegram_id", {}),
    ):
        try:
            stats[key] = _count_rows(table, col, **eq)
        except Exception:
            logging.warning("_admin_stats: %s unavailable", table, exc_info=True)
    return stats


# =============================================================================
# Health
# =============================================================================

@app.route("/api/health", methods=["GET"])
def health():
    return jsonify({"status": "ok", "time": datetime.now(timezone.utc).isoformat()}), 200


# =============================================================================
# Auth
# =============================================================================

@app.route("/api/auth/validate", methods=["POST"])
@limiter.limit("30 per minute")
def auth_validate():
    init_data = extract_init_data()

    if not init_data:
        return jsonify({"error": "init_data is required"}), 400

    tg_user = verify_init_data(init_data)
    if not tg_user:
        return jsonify({"error": "Invalid Telegram session"}), 401

    user = get_or_create_user(tg_user)
    if not user:
        return jsonify({"error": "Could not load user"}), 500

    if user and user.get("deleted_at"):
        return jsonify(error="Account deleted", code="ACCOUNT_DELETED"), 403

    # Every WebApp open: refresh the display username (telegram_id stays the key).
    _sync_username(user["telegram_id"], tg_user.get("username"))
    user["username"] = tg_user.get("username") or ""

    ref_status = _handle_referral(user, init_data)

    body = {
        "ok": True,
        "user": {
            "telegram_id": user["telegram_id"],
            "first_name": user.get("first_name"),
            "last_name": user.get("last_name"),
            "username": user.get("username"),
            "banned": bool(user.get("banned")),
            "banned_permanent": bool(user.get("banned_permanent")),
        },
    }
    body.update(_auth_extra_fields(user))  # is_admin, has_consented, accepted-terms flags
    body["user"]["referral_status"] = ref_status
    return jsonify(body), 200


# =============================================================================
# Products
# =============================================================================

PRODUCT_PUBLIC_COLUMNS = (
    "id,name,title,description,price,price_kobo,buyer_pays_kobo,"
    "seller_gets_kobo,image_url,seller_id,owner_id,"
    "created_at,category"

)


@app.route("/api/products", methods=["GET"])
def products_list():
    # Explicit columns only. Never select("*"), never reference is_public.
    # Hidden products (deleted sellers, owner-hidden, banned) are excluded via is_hidden.
    # Always read straight from the database: no server-side cache (and the
    # after_request hook below sends Cache-Control: no-store for these GETs).

    # ?code=XXXX -> a single product (deep link)
    code = (request.args.get("code") or "").strip()
    if code:
        product = _find_product(code, mode="code")
        if not product:
            return jsonify({"error": "Product not found", "code": "PRODUCT_NOT_FOUND"}), 404
        return jsonify({"product": product}), 200

    # ?mine=1 -> only the signed-in seller's products (hidden ones included)
    if (request.args.get("mine") or "").strip().lower() in ("1", "true", "yes"):
        user = _auth_user_or_none()
        if not user:
            return jsonify({"error": "Unauthorized"}), 401
        try:
            rows = _products_select(lambda cols: (
                supabase.table("products")
                .select(cols)
                .eq("seller_id", str(user["telegram_id"]))
                .order("created_at", desc=True)
                .limit(200)
                .execute()
            ))
            boost_meta = _renew_expired_boosts(rows)  # auto-reboost (lazy); never raises
            products = [_normalize_product(r) for r in rows]
            _attach_boost_info(products, boost_meta)  # auto_reboost, boost_days, boost_text
            _attach_event_counts(products)  # adds views / clicks to each product
            return jsonify({"products": products}), 200
        except Exception:
            logging.exception("products_list: failed to load own products")
            return jsonify({"products": []}), 200

    try:
        rows = _products_select(lambda cols: (
            supabase.table("products")
            .select(cols)
            .eq("is_hidden", False)
            .order("created_at", desc=True)
            .limit(200)
            .execute()
        ))
        _renew_expired_boosts(rows)  # auto-reboost (lazy); never raises
        backfilled = 0
        for r in rows:  # old products get a code gradually (25 per request)
            if "code" in r and not r.get("code") and backfilled < 25:
                _ensure_code(r)
                backfilled += 1
        products = [_normalize_product(r) for r in rows]
        # boosted first, then most sales; created_at desc is kept for ties (stable sort)
        def _boost_key(p):
            if not p["is_boosted"]:
                return (1, 0, -p["sales_count"])
            until = _parse_ts(p.get("boosted_until"))
            return (0, -(until.timestamp() if until else 0), -p["sales_count"])   # newest boost first
        products.sort(key=_boost_key)
        _attach_event_counts(products)  # adds views / clicks to each product
        return jsonify({"products": products}), 200
    except Exception:
        logging.exception("products_list: failed to load products")
        return jsonify({"products": []}), 200


@app.route("/api/products/<product_id>/images", methods=["GET"])
def products_images(product_id):
    # Public for visible products; a hidden product's images are only shown to its owner.
    product = _find_product(product_id, mode="any", include_hidden=True)
    if not product:
        return jsonify({"error": "Product not found", "code": "PRODUCT_NOT_FOUND"}), 404
    if not product.get("visible", True):
        user = _auth_user_or_none()
        if not user or str(user["telegram_id"]) not in (str(product.get("seller_id")), str(product.get("owner_id"))):
            return jsonify({"error": "Product not found", "code": "PRODUCT_NOT_FOUND"}), 404
    try:
        rows = (
            supabase.table("extra_images")
            .select("image_url,position")
            .eq("product_id", product["id"])
            .order("position")
            .limit(10)
            .execute()
        ).data or []
    except Exception:
        return jsonify({"images": []}), 200  # table missing or lookup failed
    return jsonify({"images": [
        {"image_url": r.get("image_url"), "position": r.get("position")} for r in rows
    ]}), 200


@app.route("/api/products/<product_id>", methods=["GET"])
def products_get(product_id):
    # <product_id> may be a product id OR its 6-char / prod_XXXXXX code.
    product = _find_product(product_id, mode="any")
    if not product:
        return jsonify({"error": "Product not found", "code": "PRODUCT_NOT_FOUND"}), 404
    return jsonify({"product": product}), 200


@app.route("/api/products", methods=["POST"])
@require_auth
@limiter.limit("10 per minute")
def products_create(user):
    tid = user["telegram_id"]

    blocked = _banned_response(user)
    if blocked:
        return blocked
    if _seller_low_rating_blocked(tid):  # low-rating temp ban: no new listings
        return jsonify({"error": "Your seller account is temporarily banned. You can appeal from your account.", "code": "SELLER_TEMP_BANNED"}), 403

    name = (request.form.get("name") or "").strip()
    description = (request.form.get("description") or "").strip()
    category = (request.form.get("category") or "").strip()

    if not name:
        return jsonify({"error": "Product name is required"}), 400

    price_kobo = None
    try:
        if request.form.get("price_kobo"):
            price_kobo = int(request.form.get("price_kobo"))
        else:
            naira_raw = request.form.get("price_naira") or request.form.get("price")
            if naira_raw:
                price_kobo = round_half_up(float(naira_raw) * 100)
    except (TypeError, ValueError):
        price_kobo = None

    if not price_kobo or price_kobo <= 0:
        return jsonify({"error": "A valid price is required"}), 400

    fees = calc_fees(price_kobo)
    if fees["seller_gets_kobo"] <= 0:
        return jsonify({"error": "Price is too low to cover fees"}), 400

    # Duplicate + daily-limit guards (rolling 24h). A failed lookup never blocks listing.
    try:
        since = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
        recent = (
            supabase.table("products")
            .select("id,name,price_kobo")
            .eq("seller_id", str(tid))
            .gte("created_at", since)
            .limit(100)
            .execute()
        ).data or []
    except Exception:
        logging.exception("products_create: duplicate/daily lookup failed for telegram_id=%s", tid)
        recent = []
    for r in recent:
        if str(r.get("name") or "").strip().lower() == name.lower() and int(r.get("price_kobo") or 0) == price_kobo:
            return jsonify({"error": "Duplicate product", "code": "DUPLICATE_PRODUCT"}), 409
    if len(recent) >= DAILY_LISTING_LIMIT:
        return jsonify({"error": "Daily limit reached (10/day)", "code": "DAILY_LIMIT"}), 429

    cover = request.files.get("cover")
    if not cover or not cover.filename:
        return jsonify({"error": "Cover image is required"}), 400
    if not _allowed_file(cover.filename, ALLOWED_COVER_EXT):
        return jsonify({"error": "Cover must be JPG, PNG or WEBP"}), 400

    cover_bytes = cover.read()
    if not cover_bytes:
        return jsonify({"error": "Cover image is empty"}), 400
    if len(cover_bytes) > MAX_COVER_BYTES:
        return jsonify({"error": "Cover image must be 5MB or less"}), 400

    product_file = request.files.get("product_file")
    file_bytes = None
    if product_file and product_file.filename:
        if not _allowed_file(product_file.filename, ALLOWED_PRODUCT_EXT):
            return jsonify({"error": "Product file must be ZIP, PDF, MP4 or DOCX"}), 400
        file_bytes = product_file.read()
        if not file_bytes:
            return jsonify({"error": "Product file is empty"}), 400
        if len(file_bytes) > MAX_PRODUCT_BYTES:
            return jsonify({"error": "Product file must be 50MB or less"}), 400

    image_url = None
    try:
        cover_path = f"{tid}/{uuid.uuid4().hex}_{secure_name(cover.filename)}"
        supabase.storage.from_(COVER_BUCKET).upload(
            path=cover_path,
            file=cover_bytes,
            file_options={"content-type": cover.mimetype or "image/jpeg"},
        )
        image_url = supabase.storage.from_(COVER_BUCKET).get_public_url(cover_path)
    except Exception:
        logging.exception("products_create: cover upload failed for telegram_id=%s", tid)
        return jsonify({"error": "Cover upload failed"}), 500

    file_url = None
    if file_bytes is not None:
        try:
            file_path = f"{tid}/{uuid.uuid4().hex}_{secure_name(product_file.filename)}"
            supabase.storage.from_(PRODUCT_FILE_BUCKET).upload(
                path=file_path,
                file=file_bytes,
                file_options={"content-type": product_file.mimetype or "application/octet-stream"},
            )
            file_url = supabase.storage.from_(PRODUCT_FILE_BUCKET).get_public_url(file_path)
        except Exception:
            logging.exception("products_create: product file upload failed for telegram_id=%s", tid)
            return jsonify({"error": "Product file upload failed"}), 500

    # NEVER insert is_public. owner_id/title/price are NOT NULL columns and must
    # be populated alongside seller_id/name/price_kobo.
    insert_payload = {
        "owner_id": str(tid),
        "seller_id": str(tid),
        "title": name,
        "name": name,
        "price": price_kobo,
        "price_kobo": price_kobo,
        "buyer_pays_kobo": fees["buyer_pays_kobo"],
        "seller_gets_kobo": fees["seller_gets_kobo"],
        "platform_fee_kobo": fees["platform_fee_kobo"],
        "paystack_fee_kobo": fees["paystack_fee_kobo"],
        "description": description,
        "image_url": image_url,
        "file_url": file_url,
        "category": category,
    }
    product_code = _new_product_code()
    if product_code:
        insert_payload["code"] = product_code

    try:
        res = supabase.table("products").insert(insert_payload).execute()
        rows = res.data or []
    except Exception as exc:
        # If the products table has no category (or code) column, the insert fails
        # on that key alone. Retry once WITHOUT it so listings keep working.
        drop = set()
        if "category" in str(exc).lower():
            drop.add("category")
        if _missing_column_in(exc, "code"):
            drop.add("code")
        if drop:
            logging.warning(
                "products_create: insert failed on column(s) %s, retrying without them for telegram_id=%s",
                sorted(drop), tid,
            )
            fallback_payload = {k: v for k, v in insert_payload.items() if k not in drop}
            try:
                res = supabase.table("products").insert(fallback_payload).execute()
                rows = res.data or []
                insert_payload = fallback_payload
            except Exception:
                logging.exception("products_create: fallback insert (no category) failed for telegram_id=%s", tid)
                return jsonify({"error": "Could not create product"}), 500
        else:
            logging.exception("products_create: insert failed for telegram_id=%s", tid)
            return jsonify({"error": "Could not create product"}), 500

    # Optional extra images (max 3). Runs only AFTER the product exists and can never fail it.
    try:
        if rows and rows[0].get("id") is not None:
            _save_extra_images(tid, rows[0]["id"])
    except Exception:
        logging.warning("products_create: extra images skipped for telegram_id=%s", tid, exc_info=True)

    # The insert is already committed (PostgREST autocommit). Hand back the product
    # re-read from the database, merged over the inserted row so no key is lost.
    created = rows[0] if rows else None
    if created and created.get("id") is not None:
        fresh = _fresh_product(created["id"])
        if fresh:
            merged = dict(created)
            merged.update(fresh)
            created = merged
    # file_url is private: only /api/download/<order_id> may hand the file out.
    if isinstance(created, dict):
        created.pop("file_url", None)
    safe_payload = {k: v for k, v in insert_payload.items() if k != "file_url"}
    return jsonify({"product": created if created else safe_payload}), 201


# =============================================================================
# Wallet — balance + transactions
# =============================================================================

@app.route("/api/wallet/balance", methods=["GET"])
@require_auth
def wallet_balance(user):
    tid = user["telegram_id"]
    balance = int(user.get("balance_kobo") or 0)
    return jsonify({
        "balance_kobo": balance,
        "held_kobo": get_held_kobo(tid),
        "available_kobo": balance,
    }), 200


@app.route("/api/wallet/transactions", methods=["GET"])
@require_auth
def wallet_transactions(user):
    tid = user["telegram_id"]
    res = (
        supabase.table("wallet_transactions")
        .select("*")
        .eq("user_id", tid)
        .order("created_at", desc=True)
        .limit(100)
        .execute()
    )
    return jsonify({"transactions": res.data or []}), 200


# =============================================================================
# Wallet — funding (Paystack)
# =============================================================================

@app.route("/api/wallet/fund/initialize", methods=["POST"])
@require_auth
@limiter.limit("10 per minute")
def wallet_fund_initialize(user):
    tid = user["telegram_id"]
    data = request.get_json(silent=True) or {}

    amount_kobo = _amount_kobo_from(data)
    if amount_kobo is None or amount_kobo < 10000:
        return jsonify({"error": "Minimum funding amount is ₦100"}), 400

    email = (data.get("email") or "").strip()
    if not email or "@" not in email:
        return jsonify({"error": "A valid email is required"}), 400

    reference = "PLK-" + uuid.uuid4().hex[:20]

    supabase.table("wallet_transactions").insert({
        "user_id": tid,
        "type": "credit",
        "amount_kobo": amount_kobo,
        "reason": "wallet_funding_pending",
        "reference": reference,
    }).execute()

    return jsonify({
        "public_key": PAYSTACK_PUBLIC_KEY,
        "reference": reference,
        "amount_kobo": amount_kobo,
        "email": email,
    }), 200


@app.route("/api/wallet/verify-transaction", methods=["POST"])
@require_auth
@limiter.limit("20 per minute")
def wallet_verify_transaction(user):
    tid = user["telegram_id"]
    data = request.get_json(silent=True) or {}
    reference = (data.get("reference") or "").strip()
    if not reference:
        return jsonify({"error": "reference is required"}), 400

    tx_res = (
        supabase.table("wallet_transactions")
        .select("*")
        .eq("reference", reference)
        .limit(1)
        .execute()
    )
    rows = tx_res.data or []
    if not rows:
        return jsonify({"error": "Transaction not found"}), 404

    tx = rows[0]
    if int(tx.get("user_id")) != int(tid):
        return jsonify({"error": "Forbidden"}), 403

    if tx.get("reason") == "wallet_funding":
        return jsonify({
            "status": "success",
            "credited": True,
            "already_credited": True,
            "amount_kobo": int(tx.get("amount_kobo") or 0),
            "reference": reference,
        }), 200

    if tx.get("reason") != "wallet_funding_pending":
        return jsonify({"error": "Not a funding reference"}), 400

    try:
        ps_res = requests.get(
            f"{PAYSTACK_BASE}/transaction/verify/{reference}",
            headers=PAYSTACK_HEADERS,
            timeout=20,
        )
        ps_body = ps_res.json()
    except (requests.RequestException, ValueError):
        logging.exception("wallet_verify_transaction: Paystack verify failed for %s", reference)
        _log_webhook(reference, "verify-transaction", {"error": "paystack unreachable"}, "error")
        return jsonify({"error": "Could not reach Paystack"}), 502

    pdata = ps_body.get("data") or {}
    _log_webhook(
        reference, "verify-transaction", ps_body,
        "success" if (ps_body.get("status") and pdata.get("status") == "success") else "failed",
    )
    if not ps_body.get("status") or pdata.get("status") != "success":
        return jsonify({"status": "failed", "error": "Payment was not successful"}), 400

    try:
        paid_kobo = int(pdata.get("amount") or 0)
    except (TypeError, ValueError):
        paid_kobo = 0
    if paid_kobo <= 0:
        return jsonify({"status": "failed", "error": "Invalid payment amount"}), 400
    if not _funding_amount_ok(tx, pdata, paid_kobo):      # amount / currency differs from what was initialised: never credit
        logging.warning("wallet_verify_transaction: amount mismatch for %s", reference)
        _log_webhook(reference, "verify-transaction", {"error": "amount mismatch"}, "failed")
        return jsonify({"status": "failed", "error": "Payment amount does not match. Contact support."}), 400

    new_balance = _credit_wallet_funding(tx, paid_kobo)
    if new_balance is None:
        return jsonify({
            "status": "success",
            "credited": True,
            "already_credited": True,
            "amount_kobo": paid_kobo,
            "reference": reference,
        }), 200

    authorization = pdata.get("authorization") or {}
    if authorization.get("reusable"):
        try:
            _save_card_from_authorization(tid, authorization)
        except Exception:
            logging.exception("wallet_verify_transaction: saving card failed for %s", reference)

    return jsonify({
        "status": "success",
        "credited": True,
        "amount_kobo": paid_kobo,
        "reference": reference,
    }), 200


# =============================================================================
# Wallet — saved cards
# =============================================================================

@app.route("/api/wallet/cards", methods=["GET"])
@require_auth
def wallet_cards(user):
    tid = user["telegram_id"]
    res = (
        supabase.table("saved_cards")
        .select("id,last4,exp_month,exp_year,brand,is_default")
        .eq("user_id", tid)
        .execute()
    )
    return jsonify({"cards": res.data or []}), 200


@app.route("/api/wallet/cards/<card_id>", methods=["DELETE"])
@require_auth
def wallet_cards_delete(user, card_id):
    tid = user["telegram_id"]
    supabase.table("saved_cards").delete().eq("id", card_id).eq("user_id", tid).execute()
    return jsonify({"status": "success"}), 200


# =============================================================================
# Wallet — PIN
# =============================================================================

@app.route("/api/wallet/pin-status", methods=["GET"])
@require_auth
def wallet_pin_status(user):
    tid = user["telegram_id"]
    res = supabase.table("users").select("pin_hash").eq("telegram_id", tid).limit(1).execute()
    rows = res.data or []
    has_pin = bool(rows and rows[0].get("pin_hash"))
    return jsonify({"has_pin": has_pin}), 200


@app.route("/api/wallet/set-pin", methods=["POST"])
@require_auth
@limiter.limit("5 per minute")
def wallet_set_pin(user):
    tid = user["telegram_id"]
    data = request.get_json(silent=True) or {}

    pin = str(data.get("pin") or "")
    confirm_pin = str(data.get("confirm_pin") or data.get("pin_confirm") or data.get("confirm") or "")

    if not re.fullmatch(r"\d{4}", pin):
        return jsonify({"error": "PIN must be exactly 4 digits"}), 400
    if pin != confirm_pin:
        return jsonify({"error": "PINs do not match"}), 400

    res = supabase.table("users").select("pin_hash").eq("telegram_id", tid).limit(1).execute()
    rows = res.data or []
    if rows and rows[0].get("pin_hash"):
        return jsonify({"error": "PIN already set", "code": "PIN_ALREADY_SET"}), 409

    pin_hash = bcrypt.hashpw(pin.encode(), bcrypt.gensalt()).decode()
    supabase.table("users").update({
        "pin_hash": pin_hash,
        "pin_fail_count": 0,
        "pin_locked_until": None,
    }).eq("telegram_id", tid).execute()

    return jsonify({"status": "success", "success": True, "has_pin": True}), 200


@app.route("/api/wallet/verify-pin", methods=["POST"])
@require_auth
@limiter.limit("10 per minute")
def wallet_verify_pin(user):
    """App entry / app lock check. Same PIN, same bcrypt check, same lockout as withdrawals."""
    tid = user["telegram_id"]
    data = request.get_json(silent=True) or {}
    pin = str(data.get("pin") or "")
    if not re.fullmatch(r"\d{4}", pin):
        return jsonify({"error": "A 4-digit PIN is required", "code": "PIN_INVALID"}), 400

    res = (
        supabase.table("users")
        .select("pin_hash,pin_fail_count,pin_locked_until")
        .eq("telegram_id", tid)
        .limit(1)
        .execute()
    )
    rows = res.data or []
    if not rows:
        return jsonify({"error": "User not found"}), 404
    u = rows[0]

    if not u.get("pin_hash"):
        return jsonify({"error": "No PIN set", "code": "PIN_NOT_SET"}), 403

    remaining = _lock_seconds_remaining(u.get("pin_locked_until"))
    if remaining > 0:
        return jsonify({
            "error": "Too many wrong PIN attempts. Try again later.",
            "code": "RATE_LIMITED",
            "retry_after": remaining,
        }), 429

    pin_fail = _check_pin_and_track(tid, u, pin)
    if pin_fail is not None:
        return pin_fail
    return jsonify({"status": "success", "success": True, "verified": True}), 200


@app.route("/api/wallet/change-pin", methods=["POST"])
@require_auth
@limiter.limit("5 per minute")
def wallet_change_pin(user):
    """Change the ONE PIN. Needs the current PIN (same check + lockout as everywhere else)."""
    tid = user["telegram_id"]
    data = request.get_json(silent=True) or {}
    old_pin = str(data.get("old_pin") or "")
    new_pin = str(data.get("new_pin") or "")

    if not re.fullmatch(r"\d{4}", old_pin):
        return jsonify({"error": "A 4-digit PIN is required", "code": "PIN_INVALID"}), 400
    if not re.fullmatch(r"\d{4}", new_pin):
        return jsonify({"error": "New PIN must be exactly 4 digits", "code": "PIN_FORMAT"}), 400
    if new_pin == old_pin:
        return jsonify({"error": "New PIN must be different from your current PIN", "code": "PIN_SAME"}), 400

    res = (
        supabase.table("users")
        .select("pin_hash,pin_fail_count,pin_locked_until")
        .eq("telegram_id", tid)
        .limit(1)
        .execute()
    )
    rows = res.data or []
    if not rows:
        return jsonify({"error": "User not found"}), 404
    u = rows[0]

    if not u.get("pin_hash"):
        return jsonify({"error": "No PIN set", "code": "PIN_NOT_SET"}), 403

    remaining = _lock_seconds_remaining(u.get("pin_locked_until"))
    if remaining > 0:
        return jsonify({
            "error": "Too many wrong PIN attempts. Try again later.",
            "code": "RATE_LIMITED",
            "retry_after": remaining,
        }), 429

    pin_fail = _check_pin_and_track(tid, u, old_pin)
    if pin_fail is not None:
        return pin_fail

    new_hash = bcrypt.hashpw(new_pin.encode(), bcrypt.gensalt()).decode()
    supabase.table("users").update({
        "pin_hash": new_hash,
        "pin_fail_count": 0,
        "pin_locked_until": None,
    }).eq("telegram_id", tid).execute()

    _notify_pin_changed(tid, "changed")
    return jsonify({"status": "success", "success": True}), 200


# Forgot-PIN reset code: a 6-digit code derived with HMAC from a server secret, the user id,
# the CURRENT pin_hash and a 10-minute window. Nothing is stored, it is delivered only through
# the PayLock bot chat, it expires, and it stops working the moment the PIN changes (single use).
RESET_OTP_WINDOW_SECONDS = 600


def _reset_otp_code(tid, pin_hash, window):
    key = hashlib.sha256(("paylock-pin-reset|" + str(BOT_TOKEN)).encode()).digest()
    digest = hmac.new(key, f"{tid}|{pin_hash}|{window}".encode(), hashlib.sha256).digest()
    return f"{int.from_bytes(digest[:8], 'big') % 1000000:06d}"


@app.route("/api/wallet/reset-pin", methods=["POST"])
@require_auth
@limiter.limit("10 per hour")
def wallet_reset_pin(user):
    """
    Forgot PIN. ONE route, two steps:
      1) body {}                      -> sends a 6-digit code to the user's PayLock bot chat
      2) body {code, new_pin}         -> verifies the code, then sets the new PIN
    Wrong codes count on the same 5-try / 15-minute lockout as wrong PINs.
    """
    tid = user["telegram_id"]
    data = request.get_json(silent=True) or {}
    code = str(data.get("code") or "").strip()

    res = (
        supabase.table("users")
        .select("pin_hash,pin_fail_count,pin_locked_until")
        .eq("telegram_id", tid)
        .limit(1)
        .execute()
    )
    rows = res.data or []
    if not rows:
        return jsonify({"error": "User not found"}), 404
    u = rows[0]
    pin_hash = u.get("pin_hash")

    if not pin_hash:
        return jsonify({"error": "No PIN set", "code": "PIN_NOT_SET"}), 403

    remaining = _lock_seconds_remaining(u.get("pin_locked_until"))
    if remaining > 0:
        return jsonify({
            "error": "Too many wrong attempts. Try again later.",
            "code": "RATE_LIMITED",
            "retry_after": remaining,
        }), 429

    window = int(time.time() // RESET_OTP_WINDOW_SECONDS)

    if not code:
        otp = _reset_otp_code(tid, pin_hash, window)
        otp = _reset_code_issue(tid, otp)                     # saved (hashed) copy of the exact code that is sent
        if otp is None:                                       # could not save it: send nothing, PIN reset stays blocked
            return jsonify({"error": "PIN reset is temporarily unavailable. Try again later.", "code": "RESET_UNAVAILABLE"}), 503
        sent = _tg_send(
            tid,
            f"Your PayLock PIN reset code is {otp}. It expires in 10 to 20 minutes. "
            "Never share it with anyone. If you did not ask for this, ignore this message: your PIN has not changed.",
        )
        if not sent:
            return jsonify({
                "error": "Could not send the code. Open the PayLock bot in Telegram, tap Start, then try again.",
                "code": "OTP_SEND_FAILED",
            }), 502
        return jsonify({"status": "success", "success": True, "sent": True}), 200

    new_pin = str(data.get("new_pin") or "")
    if not re.fullmatch(r"\d{6}", code):
        return jsonify({"error": "Enter the 6-digit code", "code": "OTP_INVALID"}), 400
    if not re.fullmatch(r"\d{4}", new_pin):
        return jsonify({"error": "New PIN must be exactly 4 digits", "code": "PIN_FORMAT"}), 400

    code_ok = False
    for w in (window, window - 1):
        if hmac.compare_digest(code, _reset_otp_code(tid, pin_hash, w)):
            code_ok = True
    code_ok = _reset_saved_final(tid, code)                   # the code must have passed /api/verify-reset-code; fails closed
    if not code_ok:
        return _pin_failure_response(tid, u, error="Incorrect code", code="OTP_INVALID")

    new_hash = bcrypt.hashpw(new_pin.encode(), bcrypt.gensalt()).decode()
    supabase.table("users").update({
        "pin_hash": new_hash,
        "pin_fail_count": 0,
        "pin_locked_until": None,
    }).eq("telegram_id", tid).execute()

    _reset_code_consume(tid)
    _notify_pin_changed(tid, "reset")
    return jsonify({"status": "success", "success": True}), 200


# ---- Saved reset codes (additive): the code that was sent is stored HASHED, expires in 10 minutes, works once,
# only the newest code can pass, and 5 wrong tries lock code entry for 10 minutes. Table: password_reset_codes
# (reset_code_setup.sql). If that table is missing, PIN reset FAILS CLOSED (no code is sent, no PIN can be changed).
RESET_CODE_PURPOSE = "password_reset"
RESET_CODE_TTL_SECONDS = 600
RESET_CODE_MAX_WRONG = 5
RESET_CODE_LOCK_SECONDS = 600
RESET_CODE_BAD = "Invalid or expired code. Request a new code."


def _reset_code_hash(tid, code):
    key = hashlib.sha256(("paylock-reset-code-store|" + str(BOT_TOKEN)).encode()).digest()
    return hmac.new(key, f"{tid}|{code}".encode(), hashlib.sha256).hexdigest()


def _reset_code_rows(tid):
    return (
        supabase.table("password_reset_codes").select("*")
        .eq("user_id", tid).eq("purpose", RESET_CODE_PURPOSE)
        .order("created_at", desc=True).limit(10).execute().data or []
    )


def _reset_code_issue(tid, legacy_otp):
    """Called right before the code is sent. Saves a NEW random code (hashed) and returns it, so the code in the bot chat
    is the code on file. Any older code stops working. Returns None if it could not be saved: FAIL CLOSED, nothing is sent."""
    try:
        now = datetime.now(timezone.utc)
        code = f"{secrets.randbelow(1000000):06d}"
        ins = supabase.table("password_reset_codes").insert({
            "user_id": tid, "code_hash": _reset_code_hash(tid, code), "purpose": RESET_CODE_PURPOSE,
            "created_at": now.isoformat(), "expires_at": (now + timedelta(seconds=RESET_CODE_TTL_SECONDS)).isoformat(),
            "used": False, "invalidated": False, "attempts": 0,
        }).execute()
    except Exception as e:
        logging.warning("_reset_code_issue: saved codes unavailable (%s); reset blocked (run reset_code_setup.sql)", type(e).__name__)
        return None
    try:
        new_id = (ins.data or [{}])[0].get("id")
        q = supabase.table("password_reset_codes").update({"invalidated": True}) \
            .eq("user_id", tid).eq("purpose", RESET_CODE_PURPOSE).eq("invalidated", False)
        if new_id is not None:
            q = q.neq("id", new_id)
        q.execute()
    except Exception:
        logging.warning("_reset_code_issue: could not retire older codes (newest code still wins)")
    return code


def _reset_saved_final(tid, code):
    """For the final 'set new PIN' step. True only if this exact code was verified, is the newest, and is still unused.
    FAIL CLOSED: table missing, database error or no saved code all return False (PIN change blocked)."""
    try:
        rows = _reset_code_rows(tid)
    except Exception:
        return False
    if not rows:
        return False
    r = rows[0]                                           # only the newest code counts
    return bool(
        r.get("used") and not r.get("invalidated") and not r.get("consumed_at")
        and _lock_seconds_remaining(r.get("valid_until")) > 0
        and hmac.compare_digest(str(r.get("code_hash") or ""), _reset_code_hash(tid, code))
    )


def _reset_code_consume(tid):
    try:
        supabase.table("password_reset_codes").update({
            "consumed_at": datetime.now(timezone.utc).isoformat(), "invalidated": True,
        }).eq("user_id", tid).eq("purpose", RESET_CODE_PURPOSE).eq("invalidated", False).execute()
    except Exception:
        logging.warning("_reset_code_consume: could not mark the code consumed")


@app.route("/api/verify-reset-code", methods=["POST"])
@require_auth
@limiter.limit("30 per hour")
def verify_reset_code(user):
    """Step 2 of Forgot PIN, checked by the SERVER before the 'new PIN' screen opens. The user is the signed-in Telegram
    user, never a value typed in the browser."""
    tid = user["telegram_id"]
    data = request.get_json(silent=True) or {}
    code = str(data.get("code") or "").strip()
    if not re.fullmatch(r"\d{6}", code):
        return jsonify({"error": RESET_CODE_BAD, "code": "OTP_INVALID"}), 400
    try:
        rows = _reset_code_rows(tid)
    except Exception as e:
        logging.warning("verify_reset_code: saved codes unavailable (%s); blocked (run reset_code_setup.sql)", type(e).__name__)
        return jsonify({"error": "PIN reset is temporarily unavailable. Try again later.", "code": "RESET_UNAVAILABLE"}), 503
    lock = max([_lock_seconds_remaining(r.get("locked_until")) for r in rows] or [0])
    if lock > 0:
        return jsonify({"error": "Too many wrong codes. Try again later.", "code": "RATE_LIMITED", "retry_after": lock}), 429
    latest = rows[0] if rows else None
    if not latest or latest.get("used") or latest.get("invalidated") or _lock_seconds_remaining(latest.get("expires_at")) <= 0:
        return jsonify({"error": RESET_CODE_BAD, "code": "OTP_INVALID"}), 400
    if hmac.compare_digest(str(latest.get("code_hash") or ""), _reset_code_hash(tid, code)):
        now = datetime.now(timezone.utc)
        try:
            claim = supabase.table("password_reset_codes").update({
                "used": True, "used_at": now.isoformat(),
                "valid_until": (now + timedelta(seconds=RESET_CODE_TTL_SECONDS)).isoformat(),
            }).eq("id", latest["id"]).eq("used", False).eq("invalidated", False).execute()
        except Exception as e:
            logging.warning("verify_reset_code: could not mark the code used (%s)", type(e).__name__)
            return jsonify({"error": "Could not verify the code. Try again.", "code": "TRY_AGAIN"}), 503
        if not (claim.data or []):                         # someone else used it a moment ago: one time only
            return jsonify({"error": RESET_CODE_BAD, "code": "OTP_INVALID"}), 400
        return jsonify({"status": "success", "success": True, "verified": True}), 200
    attempts = int(latest.get("attempts") or 0) + 1
    try:
        if attempts >= RESET_CODE_MAX_WRONG:
            supabase.table("password_reset_codes").update({
                "attempts": attempts, "invalidated": True,
                "locked_until": (datetime.now(timezone.utc) + timedelta(seconds=RESET_CODE_LOCK_SECONDS)).isoformat(),
            }).eq("id", latest["id"]).execute()
            return jsonify({"error": "Too many wrong codes. Try again later.", "code": "RATE_LIMITED",
                            "retry_after": RESET_CODE_LOCK_SECONDS}), 429
        supabase.table("password_reset_codes").update({"attempts": attempts}).eq("id", latest["id"]).execute()
    except Exception as e:
        logging.warning("verify_reset_code: could not count the wrong try (%s)", type(e).__name__)
    return jsonify({"error": RESET_CODE_BAD, "code": "OTP_INVALID", "attempts_left": max(0, RESET_CODE_MAX_WRONG - attempts)}), 400


# =============================================================================
# Banks
# =============================================================================

_BANKS_CACHE = {}
_BANKS_CACHE_TTL = 6 * 60 * 60


@app.route("/api/banks", methods=["GET"])
@require_auth
def banks_list(user):
    # In-memory cache (6h) so Paystack's bank list is fetched once, not per request.
    _cached = _BANKS_CACHE.get("banks")
    if _cached and (time.time() - _BANKS_CACHE.get("ts", 0)) < _BANKS_CACHE_TTL:
        return jsonify({"banks": _cached}), 200

    banks = []
    next_cursor = None
    try:
        for _ in range(5):
            params = {"currency": "NGN", "perPage": 100, "use_cursor": "true"}
            if next_cursor:
                params["next"] = next_cursor
            ps_res = requests.get(
                f"{PAYSTACK_BASE}/bank",
                headers=PAYSTACK_HEADERS,
                params=params,
                timeout=20,
            )
            body = ps_res.json()
            if not body.get("status"):
                logging.warning("banks_list: Paystack error: %s", body)
                if not banks:
                    return jsonify({"error": body.get("message") or "Could not load banks"}), 502
                break
            for b in (body.get("data") or []):
                if b.get("active") is False:
                    continue
                banks.append({"name": b.get("name"), "code": b.get("code")})
            next_cursor = (body.get("meta") or {}).get("next")
            if not next_cursor:
                break
    except (requests.RequestException, ValueError):
        logging.exception("banks_list: request to Paystack failed")
        if not banks:
            return jsonify({"error": "Could not reach Paystack"}), 502

    banks.sort(key=lambda b: (b.get("name") or "").lower())
    if banks:
        _BANKS_CACHE["banks"] = banks
        _BANKS_CACHE["ts"] = time.time()
    return jsonify({"banks": banks}), 200


@app.route("/api/banks/resolve", methods=["POST"])
@require_auth
@limiter.limit("20 per minute")
def banks_resolve(user):
    data = request.get_json(silent=True) or {}
    account_number = str(data.get("account_number") or "").strip()
    bank_code = str(data.get("bank_code") or "").strip()

    if not account_number or not bank_code:
        return jsonify({"error": "account_number and bank_code are required"}), 400

    logging.info(
        "banks_resolve: request bank_code=%s account_number=******%s",
        bank_code, account_number[-4:],
    )

    try:
        ps_res = requests.get(
            f"{PAYSTACK_BASE}/bank/resolve",
            headers=PAYSTACK_HEADERS,
            params={"account_number": account_number, "bank_code": bank_code},
            timeout=20,
        )
        body = ps_res.json()
    except (requests.RequestException, ValueError) as exc:
        logging.exception("banks_resolve: request to Paystack failed")
        return jsonify({"error": f"Could not reach Paystack: {exc}"}), 502

    logging.info("banks_resolve: http=%s status=%s", ps_res.status_code, body.get("status"))

    if not body.get("status"):
        return jsonify({"error": body.get("message") or "Could not resolve account"}), 400

    info = body.get("data") or {}
    return jsonify({"account_name": info.get("account_name")}), 200


@app.route("/api/resolve", methods=["GET"])
@require_auth
@limiter.limit("20 per minute")
def banks_resolve_get(user):
    account_number = str(request.args.get("account_number") or "").strip()
    bank_code = str(request.args.get("bank_code") or "").strip()

    if not re.fullmatch(r"\d{10}", account_number) or not bank_code:
        return jsonify({"error": "A 10-digit account_number and bank_code are required"}), 400

    try:
        ps_res = requests.get(
            f"{PAYSTACK_BASE}/bank/resolve",
            headers=PAYSTACK_HEADERS,
            params={"account_number": account_number, "bank_code": bank_code},
            timeout=20,
        )
        body = ps_res.json()
    except (requests.RequestException, ValueError):
        logging.exception("banks_resolve_get: request to Paystack failed")
        return jsonify({"error": "Could not reach Paystack"}), 502

    if not body.get("status"):
        return jsonify({"error": body.get("message") or "Could not resolve account"}), 400

    info = body.get("data") or {}
    return jsonify({
        "account_name": info.get("account_name"),
        "account_number": info.get("account_number") or account_number,
    }), 200


# =============================================================================
# Wallet — withdrawals
# =============================================================================

# Transfer recipients already created in this process, keyed by
# (telegram_id, bank_code, account_number). In-process only: it resets on
# restart and is not shared across gunicorn workers.
_RECIPIENT_CACHE = {}

# Paystack transfer statuses that mean the money will NOT be sent.
_TRANSFER_FAILED_STATUSES = {"failed", "reversed", "rejected", "blocked", "abandoned"}


def _paystack_post(path, payload):
    """POSTs JSON to Paystack. Returns (http_status, body_dict)."""
    ps_res = requests.post(
        f"{PAYSTACK_BASE}{path}",
        headers=PAYSTACK_HEADERS,
        json=payload,
        timeout=30,
    )
    try:
        body = ps_res.json()
    except ValueError:
        body = {}
    return ps_res.status_code, body


_WITHDRAWAL_OPEN_STATUSES = ("pending", "processing", "otp", "queued", "received")


def _verify_transfer(reference):
    """
    Asks Paystack for the real state of a transfer.
    Returns (state, status): state is 'found', 'not_found' or 'unknown'
    (timeout / network / 5xx); status is Paystack's lowercase status when found.
    """
    try:
        res = requests.get(
            f"{PAYSTACK_BASE}/transfer/verify/{reference}",
            headers=PAYSTACK_HEADERS,
            timeout=15,
        )
        try:
            body = res.json()
        except ValueError:
            body = {}
        if res.status_code == 404:
            return "not_found", None
        if res.status_code >= 400 or not body.get("status"):
            return "unknown", None
        return "found", str((body.get("data") or {}).get("status") or "").lower()
    except Exception as e:
        logging.warning("_verify_transfer: failed (%s)", type(e).__name__)
        return "unknown", None


def _refund_failed_withdrawal(reference, new_status="failed", from_statuses=_WITHDRAWAL_OPEN_STATUSES):
    """
    Returns a failed / reversed withdrawal to the user's wallet EXACTLY ONCE.
    The withdrawals row is claimed first (status compare-and-set), so a webhook
    and a status check racing each other can never credit twice.
    Returns the withdrawal row if this call refunded it, otherwise None.
    """
    reference = str(reference or "").strip()
    if not reference:
        return None
    rows = supabase.table("withdrawals").select("*").eq("reference", reference).limit(1).execute().data or []
    if not rows:
        return None
    w = rows[0]
    prior = str(w.get("status") or "").lower()
    if prior not in from_statuses:
        return None
    claim = (
        supabase.table("withdrawals")
        .update({"status": new_status})
        .eq("reference", reference)
        .eq("status", w.get("status"))
        .execute()
    )
    if not claim.data:
        return None

    tid = int(w["user_id"])
    amount = int(w.get("amount_kobo") or 0)
    try:
        _credit_balance(tid, amount)
    except Exception:
        logging.exception("_refund_failed_withdrawal: crediting failed for %s", reference)
        try:
            supabase.table("withdrawals").update({"status": w.get("status")}).eq("reference", reference).eq("status", new_status).execute()
        except Exception:
            logging.exception("_refund_failed_withdrawal: CRITICAL could not restore status for %s", reference)
        raise
    try:
        supabase.table("wallet_transactions").insert({
            "user_id": tid,
            "type": "credit",
            "amount_kobo": amount,
            "reason": "withdrawal_refund",
            "reference": f"{reference}-WDREF",
        }).execute()
    except Exception:
        logging.exception("_refund_failed_withdrawal: user credited but transaction row failed for %s", reference)
    return w


def _reconcile_withdrawal(reference):
    """
    Checks a PENDING withdrawal with Paystack. Refunds ONLY if Paystack confirms the
    transfer FAILED/REVERSED; marks it success if Paystack says so; otherwise leaves it
    pending (including when Paystack cannot be reached or does not know the reference yet).
    Returns the resulting status string.
    """
    state, status = _verify_transfer(reference)
    if state != "found" or not status:
        return "pending"
    if status in _TRANSFER_FAILED_STATUSES:
        _refund_failed_withdrawal(reference, "reversed" if status == "reversed" else "failed")
        return "reversed" if status == "reversed" else "failed"
    if status == "success":
        try:
            (
                supabase.table("withdrawals").update({"status": "success"})
                .eq("reference", reference).in_("status", list(_WITHDRAWAL_OPEN_STATUSES)).execute()
            )
        except Exception:
            logging.warning("_reconcile_withdrawal: could not mark success for %s", reference, exc_info=True)
        return "success"
    return "pending"


def _withdrawal_pending_response(tid, reference, amount_kobo):
    """Outcome unknown: keep the withdrawal PENDING, check Paystack once, refund only on a confirmed failure."""
    try:
        supabase.table("withdrawals").update({"status": "pending"}).eq("reference", reference).execute()
    except Exception:
        logging.warning("wallet_withdraw: could not keep withdrawal pending for %s", reference, exc_info=True)
    final = _reconcile_withdrawal(reference)
    if final in ("failed", "reversed"):
        return jsonify({"error": "Withdrawal failed. Your money has been returned to your wallet.", "code": "WITHDRAWAL_FAILED"}), 500
    return jsonify({
        "status": final,
        "reference": reference,
        "amount_kobo": amount_kobo,
        "message": "Your withdrawal is being processed. We are confirming it with the bank.",
    }), 202


def _notify_withdrawal(telegram_id, amount_kobo, bank_name, account_number, reference, status):
    """
    Texts the user (Telegram Bot API) that a withdrawal was placed. Called only
    AFTER Paystack accepted the transfer. Never raises and never affects the payout.
    The account number is masked.
    """
    try:
        if not BOT_TOKEN:
            return
        masked = "****" + str(account_number or "")[-4:]
        text = (
            "Withdrawal placed\n"
            f"Amount: NGN {format(int(amount_kobo) / 100, ',.2f')}\n"
            f"To: {bank_name or 'Bank'} {masked}\n"
            f"Status: {status}\n"
            f"Ref: {reference}"
        )
        requests.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
            json={"chat_id": int(telegram_id), "text": text},
            timeout=10,
        )
    except Exception as e:
        logging.warning("_notify_withdrawal: failed (%s)", type(e).__name__)


def _get_recipient_code(tid, bank_code, account_number, account_name):
    """
    Returns a Paystack transfer recipient_code for this user + account, reusing
    one created earlier in this process instead of creating a duplicate.
    Raises RuntimeError if Paystack does not return a recipient.
    """
    key = (int(tid), bank_code, account_number)
    cached = _RECIPIENT_CACHE.get(key)
    if cached:
        return cached

    http_status, body = _paystack_post("/transferrecipient", {
        "type": "nuban",
        "name": account_name,
        "account_number": account_number,
        "bank_code": bank_code,
        "currency": "NGN",
    })
    code = (body.get("data") or {}).get("recipient_code")
    logging.info(
        "wallet_withdraw: transferrecipient http=%s status=%s",
        http_status, body.get("status"),
    )
    if not body.get("status") or not code:
        raise RuntimeError(f"Paystack transferrecipient failed: {body.get('message')}")

    _RECIPIENT_CACHE[key] = code
    return code


def _manual_payout_hold_kobo(telegram_id):
    """Money held for a bank payout the seller requested and an admin has not paid yet (withdrawal_requests, status PENDING)."""
    try:
        rows = (
            supabase.table("withdrawal_requests").select("amount_kobo")
            .eq("seller_id", str(telegram_id)).eq("status", "PENDING").execute().data or []
        )
        return sum(int(r.get("amount_kobo") or 0) for r in rows)
    except Exception:
        logging.warning("_manual_payout_hold_kobo: hold lookup skipped", exc_info=True)   # table not created yet / database hiccup
        return 0


@app.route("/api/wallet/withdraw", methods=["POST"])
@require_auth
@limiter.limit("10 per minute")
def wallet_withdraw(user):
    tid = user["telegram_id"]
    data = request.get_json(silent=True) or {}

    amount_kobo = _amount_kobo_from(data)
    if amount_kobo is None or amount_kobo < WITHDRAWAL_MIN_KOBO:
        return jsonify({"error": "Minimum withdrawal is ₦1,000", "code": "AMOUNT_TOO_LOW"}), 400

    bank_code = str(data.get("bank_code") or "").strip()
    bank_name = str(data.get("bank_name") or "").strip()
    account_number = str(data.get("account_number") or "").strip()
    account_name = str(data.get("account_name") or "").strip()
    if not bank_code or not account_number or not account_name:
        return jsonify({"error": "Bank details are required"}), 400

    pin = str(data.get("pin") or "")
    if not re.fullmatch(r"\d{4}", pin):
        return jsonify({"error": "A 4-digit PIN is required", "code": "PIN_INVALID"}), 400

    user_res = (
        supabase.table("users")
        .select("balance_kobo,pin_hash,pin_fail_count,pin_locked_until")
        .eq("telegram_id", tid)
        .limit(1)
        .execute()
    )
    rows = user_res.data or []
    if not rows:
        return jsonify({"error": "User not found"}), 404
    u = rows[0]

    pin_hash = u.get("pin_hash")
    if not pin_hash:
        return jsonify({"error": "Set a PIN before withdrawing", "code": "PIN_NOT_SET"}), 403

    remaining = _lock_seconds_remaining(u.get("pin_locked_until"))
    if remaining > 0:
        return jsonify({
            "error": "Too many wrong PIN attempts. Try again later.",
            "code": "RATE_LIMITED",
            "retry_after": remaining,
        }), 429

    pin_fail = _check_pin_and_track(tid, u, pin)
    if pin_fail is not None:
        return pin_fail

    balance = int(u.get("balance_kobo") or 0)
    if amount_kobo > balance:
        return jsonify({"error": "Insufficient balance", "code": "INSUFFICIENT_BALANCE"}), 400
    if amount_kobo > balance - _manual_payout_hold_kobo(tid):      # pending bank payout holds part of the wallet
        return jsonify({"error": "Amount held for bank payout", "code": "AMOUNT_HELD"}), 400

    # Debit (guarded so a concurrent balance change cannot be overwritten).
    debit = (
        supabase.table("users")
        .update({"balance_kobo": balance - amount_kobo})
        .eq("telegram_id", tid)
        .eq("balance_kobo", balance)
        .execute()
    )
    if not debit.data:
        return jsonify({"error": "Balance changed, please retry"}), 409

    # Paystack requires transfer references to be lowercase letters, digits,
    # "-" or "_" (16-50 chars), so the reference is generated lowercase.
    reference = "wd-" + uuid.uuid4().hex[:20]

    # Balance is now debited. If either insert fails, revert the debit before
    # returning the error so no money is lost.
    tx_inserted = False
    try:
        supabase.table("wallet_transactions").insert({
            "user_id": tid,
            "type": "debit",
            "amount_kobo": amount_kobo,
            "reason": "withdrawal",
            "reference": reference,
        }).execute()
        tx_inserted = True

        supabase.table("withdrawals").insert({
            "user_id": tid,
            "amount_kobo": amount_kobo,
            "bank_code": bank_code,
            "bank_name": bank_name,
            "account_number": account_number,
            "account_name": account_name,
            "status": "pending",
            "reference": reference,
        }).execute()
    except Exception:
        logging.exception("wallet_withdraw: insert failed after debit, reverting balance for telegram_id=%s", tid)
        try:
            _restore_balance(tid, amount_kobo)
        except Exception:
            logging.exception("wallet_withdraw: CRITICAL balance revert failed for telegram_id=%s amount=%s", tid, amount_kobo)
        if tx_inserted:
            try:
                supabase.table("wallet_transactions").delete().eq("reference", reference).execute()
            except Exception:
                logging.exception("wallet_withdraw: could not remove orphan transaction %s", reference)
        return jsonify({"error": "Withdrawal could not be created. Your balance was not changed."}), 500

    # Debit + both rows exist. Now actually pay the user through Paystack.
    transfer_status = "pending"

    def _revert_withdrawal():
        """Paystack definitively did NOT create a transfer: undo the debit and the rows."""
        _RECIPIENT_CACHE.pop((int(tid), bank_code, account_number), None)
        try:
            _restore_balance(tid, amount_kobo)
        except Exception:
            logging.exception("wallet_withdraw: CRITICAL balance revert failed for telegram_id=%s amount=%s", tid, amount_kobo)
        try:
            supabase.table("wallet_transactions").delete().eq("reference", reference).execute()
        except Exception:
            logging.exception("wallet_withdraw: could not remove orphan transaction %s", reference)
        try:
            supabase.table("withdrawals").delete().eq("reference", reference).execute()
        except Exception:
            logging.exception("wallet_withdraw: could not remove orphan withdrawal %s", reference)

    # Step 1: recipient. No transfer has been requested yet, so a failure here is safe to revert.
    try:
        recipient_code = _get_recipient_code(tid, bank_code, account_number, account_name)
    except Exception:
        logging.exception("wallet_withdraw: recipient step failed, reverting for telegram_id=%s reference=%s", tid, reference)
        _revert_withdrawal()
        return jsonify({"error": "Withdrawal could not be created. Your balance was not changed."}), 500

    # Step 2: the transfer. A timeout / network error / 5xx means the outcome is UNKNOWN:
    # Paystack may have created the transfer. NEVER refund on those. Keep it PENDING and ask Paystack.
    try:
        http_status, body = _paystack_post("/transfer", {
            "source": "balance",
            "amount": amount_kobo,
            "recipient": recipient_code,
            "reference": reference,
            "reason": "PayLock withdrawal",
        })
    except Exception:
        logging.exception("wallet_withdraw: transfer outcome unknown (timeout/network), keeping PENDING reference=%s", reference)
        return _withdrawal_pending_response(tid, reference, amount_kobo)
    logging.info(
        "wallet_withdraw: transfer http=%s status=%s reference=%s",
        http_status, body.get("status"), reference,
    )
    if http_status >= 500 or (not body.get("status") and http_status < 400):
        logging.warning("wallet_withdraw: ambiguous Paystack answer http=%s, keeping PENDING reference=%s", http_status, reference)
        return _withdrawal_pending_response(tid, reference, amount_kobo)
    if not body.get("status"):
        # 4xx with status=false: Paystack answered and refused to create the transfer.
        logging.warning("wallet_withdraw: Paystack rejected transfer http=%s msg=%s reference=%s", http_status, body.get("message"), reference)
        _revert_withdrawal()
        return jsonify({"error": "Withdrawal could not be created. Your balance was not changed."}), 500

    transfer_status = str((body.get("data") or {}).get("status") or "pending").lower()
    if transfer_status in _TRANSFER_FAILED_STATUSES:
        # Paystack itself reports the transfer as FAILED: confirmed, safe to revert.
        logging.warning("wallet_withdraw: Paystack returned status=%s reference=%s", transfer_status, reference)
        _revert_withdrawal()
        return jsonify({"error": "Withdrawal could not be created. Your balance was not changed."}), 500

    # Transfer accepted by Paystack: record its status. Never revert from here,
    # the money is already on its way.
    try:
        supabase.table("withdrawals").update({"status": transfer_status}).eq("reference", reference).execute()
    except Exception:
        logging.exception("wallet_withdraw: could not update withdrawal status for %s", reference)

    # Text the user that the withdrawal was placed (never affects the payout).
    _notify_withdrawal(tid, amount_kobo, bank_name, account_number, reference, transfer_status)

    return jsonify({
        "status": "success",
        "reference": reference,
        "amount_kobo": amount_kobo,
    }), 200


@app.route("/api/wallet/withdrawals", methods=["GET"])
@require_auth
def wallet_withdrawals(user):
    tid = user["telegram_id"]
    res = (
        supabase.table("withdrawals")
        .select("*")
        .eq("user_id", tid)
        .order("created_at", desc=True)
        .limit(100)
        .execute()
    )
    rows = res.data or []
    # Pending withdrawals older than a minute: ask Paystack (max 3 per call). Never breaks the list.
    checked = 0
    now = datetime.now(timezone.utc)
    for w in rows:
        if checked >= 3:
            break
        if str(w.get("status") or "").lower() not in _WITHDRAWAL_OPEN_STATUSES:
            continue
        created = _parse_ts(w.get("created_at"))
        if created and (now - created).total_seconds() < 60:
            continue
        checked += 1
        try:
            w["status"] = _reconcile_withdrawal(w.get("reference"))
        except Exception:
            logging.warning("wallet_withdrawals: status check failed for %s", w.get("reference"), exc_info=True)
    return jsonify({"withdrawals": rows}), 200


# =============================================================================
# Wallet — buy (escrow)
# =============================================================================

# Boost fee taken from the SELLER's share on each sale of a currently boosted product (NGN 85).
BOOST_PER_SALE_FEE_KOBO = 8500


@app.route("/api/wallet/buy/<product_id>", methods=["POST"])
@require_auth
@limiter.limit("10 per minute")
def wallet_buy(user, product_id):
    tid = user["telegram_id"]

    # <product_id> may be a numeric/uuid id, a 6-char code, or prod_<code> (deep link).
    # Hidden products are included here so they still answer 410 (as before), not 404.
    product = _find_product(product_id, include_hidden=True)
    if not product:
        return jsonify({"error": "Product not found", "code": "PRODUCT_NOT_FOUND"}), 404

    if not product.get("visible", True):  # _find_product turns is_hidden into visible
        return jsonify({"error": "Product is no longer available", "code": "PRODUCT_UNAVAILABLE"}), 410

    if str(product.get("seller_id")) == str(tid):
        return jsonify({"error": "You cannot buy your own product"}), 400

    try:
        seller_id_int = int(product.get("seller_id"))
    except (TypeError, ValueError):
        return jsonify({"error": "Product has no valid seller"}), 400

    # A banned or deleted seller cannot be paid: refuse BEFORE the buyer is debited.
    try:
        seller_rows = (
            supabase.table("users")
            .select("telegram_id,banned,deleted_at")
            .eq("telegram_id", seller_id_int)
            .limit(1)
            .execute()
        ).data or []
    except Exception as exc:
        if not _missing_column_in(exc, "banned") and "banned" not in str(exc).lower():
            logging.exception("wallet_buy: seller lookup failed for product %s", product.get("id"))
            return jsonify({"error": "Could not verify the seller. Please try again."}), 500
        # users.banned not migrated yet: check deletion only
        try:
            seller_rows = (
                supabase.table("users").select("telegram_id,deleted_at")
                .eq("telegram_id", seller_id_int).limit(1).execute()
            ).data or []
        except Exception:
            logging.exception("wallet_buy: seller lookup failed for product %s", product.get("id"))
            return jsonify({"error": "Could not verify the seller. Please try again."}), 500
    if not seller_rows or seller_rows[0].get("banned") or seller_rows[0].get("deleted_at"):
        return jsonify({"error": "Product is no longer available", "code": "PRODUCT_UNAVAILABLE"}), 410

    if _seller_low_rating_blocked(seller_id_int):  # low-rating temp ban: no new orders
        return jsonify({"error": "This seller is temporarily unavailable", "code": "SELLER_TEMP_BANNED"}), 403

    buyer_pays = int(product.get("buyer_pays_kobo") or 0)
    if buyer_pays <= 0:
        return jsonify({"error": "Product price is invalid"}), 400

    balance = int(user.get("balance_kobo") or 0)
    if balance < buyer_pays:
        return jsonify({"error": "Insufficient balance", "code": "INSUFFICIENT_BALANCE"}), 400

    # Debit (guarded so a concurrent balance change cannot be overwritten).
    debit = (
        supabase.table("users")
        .update({"balance_kobo": balance - buyer_pays})
        .eq("telegram_id", tid)
        .eq("balance_kobo", balance)
        .execute()
    )
    if not debit.data:
        return jsonify({"error": "Balance changed, please retry"}), 409

    reference = "ESC-" + uuid.uuid4().hex[:20]
    release_at = (datetime.now(timezone.utc) + timedelta(hours=ESCROW_HOLD_HOURS)).isoformat()

    # Boost fee: NGN 85 comes out of the SELLER's share only (never added to what the buyer pays),
    # only while the product is boosted, and never when it would leave the seller with nothing.
    seller_gets = int(product.get("seller_gets_kobo") or 0)
    boost_fee = BOOST_PER_SALE_FEE_KOBO if _boost_active(product) else 0
    if boost_fee >= seller_gets:
        boost_fee = 0

    # Balance is now debited. On any failure below, revert the debit and remove
    # the orphan wallet transaction before returning the error.
    try:
        supabase.table("wallet_transactions").insert({
            "user_id": tid,
            "type": "debit",
            "amount_kobo": buyer_pays,
            "reason": "escrow_purchase",
            "reference": reference,
        }).execute()

        order_payload = {
            "product_id": product.get("id"),
            "buyer_id": int(tid),
            "seller_id": seller_id_int,
            "price_kobo": int(product.get("price_kobo") or 0),
            "buyer_pays_kobo": buyer_pays,
            "seller_gets_kobo": seller_gets - boost_fee,
            "platform_fee_kobo": int(product.get("platform_fee_kobo") or PLATFORM_FEE_KOBO),
            "status": "held",
            "reference": reference,
            "release_at": release_at,
        }
        order_res = supabase.table("escrow_orders").insert(order_payload).execute()
        order_rows = order_res.data or []
    except Exception:
        logging.exception("wallet_buy: failed after debit, reverting balance for telegram_id=%s", tid)
        try:
            _restore_balance(tid, buyer_pays)
        except Exception:
            logging.exception("wallet_buy: CRITICAL balance revert failed for telegram_id=%s amount=%s", tid, buyer_pays)
        try:
            supabase.table("wallet_transactions").delete().eq("reference", reference).execute()
        except Exception:
            logging.exception("wallet_buy: could not remove orphan transaction %s", reference)
        return jsonify({"error": "Purchase failed. Your balance was not changed."}), 500

    if boost_fee > 0:
        boost_ref = f"{reference}-BOOST"
        try:
            already = (
                supabase.table("wallet_transactions").select("id")
                .eq("reference", boost_ref).limit(1).execute()
            ).data
            if not already:
                # type "debit" so Transaction History shows it as Boost fee -N85.00
                supabase.table("wallet_transactions").insert({
                    "user_id": seller_id_int,
                    "type": "debit",
                    "amount_kobo": boost_fee,
                    "reason": "boost_fee",
                    "reference": boost_ref,
                }).execute()
        except Exception:
            # Purchase already succeeded and the seller's share is already reduced.
            # Not recorded in wallet_transactions: reconstruct from this log line.
            logging.exception(
                "BOOST_FEE_UNRECORDED order=%s reference=%s seller=%s amount_kobo=%s",
                order_rows[0].get("id") if order_rows else None, boost_ref, seller_id_int, boost_fee,
            )

    return jsonify({
        "status": "success",
        "reference": reference,
        "order": order_rows[0] if order_rows else order_payload,
    }), 201


# =============================================================================
# Paystack webhook (NO auth decorator — authenticated by HMAC signature)
# =============================================================================

@app.route("/api/webhook/paystack", methods=["POST"])
def paystack_webhook():
    if not PAYSTACK_SECRET_KEY:
        logging.error("paystack_webhook: PAYSTACK_SECRET_KEY is not set")
        return jsonify({"error": "Webhook not configured"}), 500

    raw_body = request.get_data()
    signature = request.headers.get("x-paystack-signature", "")
    computed = hmac.new(PAYSTACK_SECRET_KEY.encode(), raw_body, hashlib.sha512).hexdigest()
    if not hmac.compare_digest(computed, signature):
        return jsonify({"error": "Invalid signature"}), 401

    try:
        event = json.loads(raw_body)
    except (TypeError, ValueError):
        return jsonify({"error": "Invalid payload"}), 400

    # Logged only AFTER the signature check, so unauthenticated callers cannot fill the table.
    _log_webhook(
        str((event.get("data") or {}).get("reference") or "").strip(),
        event.get("event"), event, "received",
    )

    if event.get("event") in ("transfer.failed", "transfer.reversed"):
        ref = str((event.get("data") or {}).get("reference") or "").strip()
        reversed_ = event.get("event") == "transfer.reversed"
        try:
            # A reversal can arrive after the transfer was marked success, so it may claim from 'success' too.
            allowed = _WITHDRAWAL_OPEN_STATUSES + (("success",) if reversed_ else ())
            refunded = _refund_failed_withdrawal(ref, "reversed" if reversed_ else "failed", from_statuses=allowed)
            _log_webhook(ref, event.get("event"), {"refunded": bool(refunded)}, "refunded" if refunded else "ignored")
        except Exception:
            logging.exception("paystack_webhook: %s handling failed for %s", event.get("event"), ref)
            _log_webhook(ref, event.get("event"), {}, "error")
            return jsonify({"error": "Processing failed"}), 500  # Paystack retries
        return jsonify({"status": "received"}), 200

    if event.get("event") != "charge.success":
        return jsonify({"status": "received"}), 200

    try:
        pdata = event.get("data") or {}
        reference = str(pdata.get("reference") or "").strip()
        if not reference:
            return jsonify({"status": "received"}), 200

        tx_res = (
            supabase.table("wallet_transactions")
            .select("*")
            .eq("reference", reference)
            .limit(1)
            .execute()
        )
        tx_rows = tx_res.data or []
        if not tx_rows:
            return jsonify({"status": "received"}), 200

        tx = tx_rows[0]
        if tx.get("reason") == "wallet_funding":
            return jsonify({"status": "received"}), 200

        try:
            paid_kobo = int(pdata.get("amount") or 0)
        except (TypeError, ValueError):
            paid_kobo = 0
        if paid_kobo <= 0:
            return jsonify({"status": "received"}), 200
        if not _funding_amount_ok(tx, pdata, paid_kobo):   # amount / currency differs from what was initialised: never credit
            logging.warning("paystack_webhook: amount mismatch for %s", reference)
            _log_webhook(reference, "charge.success", {"error": "amount mismatch"}, "failed")
            return jsonify({"status": "received"}), 200

        new_balance = _credit_wallet_funding(tx, paid_kobo)
        if new_balance is None:
            return jsonify({"status": "received"}), 200
        _log_webhook(reference, "charge.success", {"amount": paid_kobo}, "credited")

        authorization = pdata.get("authorization") or {}
        if authorization.get("reusable"):
            try:
                _save_card_from_authorization(tx["user_id"], authorization)
            except Exception:
                logging.exception("paystack_webhook: saving card failed for %s", reference)
    except Exception:
        logging.exception("paystack_webhook: processing failed")
        _log_webhook(str((event.get("data") or {}).get("reference") or ""), event.get("event"), {}, "error")
        return jsonify({"error": "Processing failed"}), 500

    return jsonify({"status": "received"}), 200


# =============================================================================
# Account deletion
# =============================================================================

@app.route("/api/account", methods=["DELETE"])
@require_auth
@limiter.limit("3 per hour")
def account_delete(user):
    tid = user["telegram_id"]
    data = request.get_json(silent=True) or {}

    user_res = (
        supabase.table("users")
        .select("balance_kobo,pin_hash,pin_fail_count,pin_locked_until,deleted_at")
        .eq("telegram_id", tid)
        .limit(1)
        .execute()
    )
    rows = user_res.data or []
    if not rows:
        return jsonify({"error": "User not found"}), 404
    u = rows[0]

    if u.get("deleted_at"):
        return jsonify({"error": "Account deleted", "code": "ACCOUNT_DELETED"}), 403

    pin_hash = u.get("pin_hash")

    if pin_hash:
        remaining = _lock_seconds_remaining(u.get("pin_locked_until"))
        if remaining > 0:
            return jsonify({
                "error": "Too many wrong PIN attempts. Try again later.",
                "code": "RATE_LIMITED",
                "retry_after": remaining,
            }), 429

    balance = int(u.get("balance_kobo") or 0)
    if balance > 0:
        return jsonify({
            "error": "Withdraw your wallet balance before deleting your account.",
            "code": "FUNDS_PENDING",
        }), 409

    # Fail-closed: if open escrow cannot be verified, do not delete.
    try:
        open_res = (
            supabase.table("escrow_orders")
            .select("id")
            .in_("status", ["held", "disputed"])
            .or_(f"buyer_id.eq.{tid},seller_id.eq.{tid}")
            .limit(1)
            .execute()
        )
        has_open_escrow = bool(open_res.data)
    except Exception:
        logging.exception("account_delete: escrow check failed for telegram_id=%s", tid)
        return jsonify({"error": "Could not delete account. Please try again.", "code": "DELETE_FAILED"}), 500

    if has_open_escrow:
        return jsonify({
            "error": "You have open escrow orders. Complete or resolve them first.",
            "code": "FUNDS_PENDING",
        }), 409

    if pin_hash:
        pin = str(data.get("pin") or "")
        if not re.fullmatch(r"\d{4}", pin):
            return jsonify({"error": "A 4-digit PIN is required", "code": "PIN_REQUIRED"}), 400

        pin_fail = _check_pin_and_track(tid, u, pin)
        if pin_fail is not None:
            return pin_fail
    else:
        if data.get("confirm") is not True:
            return jsonify({"error": "Confirmation required", "code": "CONFIRM_REQUIRED"}), 400

    # Hide the user's products by BOTH seller_id and owner_id.
    try:
        supabase.table("products").update({"is_hidden": True}).eq("seller_id", str(tid)).execute()
        supabase.table("products").update({"is_hidden": True}).eq("owner_id", str(tid)).execute()
    except Exception:
        logging.exception("account_delete: hiding products failed for telegram_id=%s", tid)
        return jsonify({"error": "Account could not be deleted. Please try again.", "code": "DELETE_FAILED"}), 500

    # Soft-delete + anonymize.
    try:
        supabase.table("users").update({
            "deleted_at": datetime.now(timezone.utc).isoformat(),
            "email": "deleted_" + str(tid) + "@deleted.local",
            "phone": "",
            "account_name": "DELETED",
        }).eq("telegram_id", tid).execute()
    except Exception:
        logging.exception("account_delete: soft-delete failed for telegram_id=%s", tid)
        return jsonify({"error": "Account could not be deleted. Please try again.", "code": "DELETE_FAILED"}), 500

    return jsonify({"deleted": True}), 200


# =============================================================================
# Low-rating seller ban ladder (added)
#   LOW = 1 - 2.5 stars, counted once per order per buyer, high ratings never count.
#   7 low  -> TEMP BAN (no new listings, no new orders; existing orders untouched) + admin alert
#   15 low -> flagged "READY FOR MANUAL BAN"; NEVER auto-permanent. Seller stays temp banned.
#   Accepting an appeal removes the ban but NEVER resets the count.
# Needs this table (run once in the Supabase SQL editor):
#
#   create table if not exists seller_low_rating_cases (
#     seller_id bigint primary key,
#     status text not null default 'temp_banned',  -- temp_banned | awaiting_manual_ban | cleared | manual_banned
#     low_count int not null default 0,
#     temp_banned_at timestamptz,
#     manual_flagged_at timestamptz,
#     appeal_status text not null default 'none',   -- none | pending | accepted | rejected
#     appeal_text text,
#     appeal_at timestamptz,
#     appeal_history jsonb not null default '[]'::jsonb,
#     updated_at timestamptz
#   );
#   alter table seller_low_rating_cases enable row level security;  -- service_role only
# =============================================================================

LOW_RATING_MAX = 2.5          # 1 - 2.5 stars is LOW; 2.6 - 5 is HIGH
LOW_TEMP_BAN_AT = 7
LOW_MANUAL_FLAG_AT = 15
LOW_CASES_TABLE = "seller_low_rating_cases"
_LOW_BLOCK_STATUSES = ("temp_banned", "awaiting_manual_ban")
_LOW_STATUS_LABEL = {
    "temp_banned": "Temp Banned",
    "awaiting_manual_ban": "Awaiting Manual Ban",
    "cleared": "Appeal Accepted",
    "manual_banned": "Manually Banned",
}


def _is_low_rating(stars):
    try:
        return 1 <= float(stars) <= LOW_RATING_MAX
    except (TypeError, ValueError):
        return False


def _low_rating_rows(seller_id):
    """Every LOW rating of this seller, one per (order, buyer), oldest first."""
    def fetch(cols):
        return _fetch_all(lambda a, b: (
            supabase.table("ratings").select(cols)
            .eq("seller_id", int(seller_id)).order("id").range(a, b)
        ))
    try:
        rows = fetch("id,order_id,product_id,buyer_id,stars,complaint_text,created_at")
    except Exception:  # ratings.created_at not migrated: same data without it
        rows = fetch("id,order_id,product_id,buyer_id,stars,complaint_text")
    seen, out = set(), []
    for r in rows:
        if not _is_low_rating(r.get("stars")):
            continue
        key = (str(r.get("order_id")), str(r.get("buyer_id")))
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
    return out


def _low_case_get(seller_id):
    """The seller's case row, or None (also None when the table is not created yet)."""
    try:
        rows = supabase.table(LOW_CASES_TABLE).select("*").eq("seller_id", int(seller_id)).limit(1).execute().data or []
        return rows[0] if rows else None
    except Exception as exc:
        if _is_schema_missing(exc):
            logging.warning("_low_case_get: table %s is missing, low-rating bans are inactive", LOW_CASES_TABLE)
        else:
            logging.warning("_low_case_get: lookup failed for %s", seller_id, exc_info=True)
        return None


def _seller_low_rating_blocked(seller_id):
    """True while the seller is on the low-rating temp ban (cannot list, cannot receive new orders)."""
    try:
        case = _low_case_get(seller_id)
    except Exception:
        return False
    return bool(case and case.get("status") in _LOW_BLOCK_STATUSES)


def _low_rating_evaluate(seller_id):
    """Run after a LOW rating is saved. Triggers fire once each and never reset the count."""
    seller_id = int(seller_id)
    count = len(_low_rating_rows(seller_id))
    case = _low_case_get(seller_id)
    now = _now_iso()

    if case is None:
        if count < LOW_TEMP_BAN_AT:
            return
        try:
            supabase.table(LOW_CASES_TABLE).insert({
                "seller_id": seller_id, "status": "temp_banned", "low_count": count,
                "temp_banned_at": now, "appeal_status": "none", "appeal_history": [], "updated_at": now,
            }).execute()
        except Exception as exc:
            if _is_schema_missing(exc):
                logging.warning("_low_rating_evaluate: table %s missing, seller %s NOT banned", LOW_CASES_TABLE, seller_id)
                return
            case = _low_case_get(seller_id)   # a parallel rating may have created it
            if case is None:
                raise
        else:
            _async(_tg_send, ADMIN_ID, (
                "LOW-RATING TEMP BAN\n"
                f"Seller: {_user_label(seller_id)}\nSeller ID: {seller_id}\n"
                f"Total low ratings: {count}\nOpen Admin Panel > Seller Low Ratings."
            ))
            case = _low_case_get(seller_id)
    else:
        try:
            supabase.table(LOW_CASES_TABLE).update({"low_count": count, "updated_at": now}).eq("seller_id", seller_id).execute()
        except Exception:
            logging.warning("_low_rating_evaluate: could not refresh count for %s", seller_id, exc_info=True)

    if (
        case and count >= LOW_MANUAL_FLAG_AT
        and not case.get("manual_flagged_at")
        and case.get("status") != "manual_banned"
    ):
        claim = (
            supabase.table(LOW_CASES_TABLE)
            .update({"status": "awaiting_manual_ban", "manual_flagged_at": now, "low_count": count, "updated_at": now})
            .eq("seller_id", seller_id).is_("manual_flagged_at", "null").execute()
        )
        if claim.data:
            _async(_tg_send, ADMIN_ID, (
                f"READY FOR MANUAL BAN - {LOW_MANUAL_FLAG_AT} LOW RATINGS\n"
                f"Seller: {_user_label(seller_id)}\nSeller ID: {seller_id}\n"
                f"Total low ratings: {count}\nThe seller stays temp banned until you ban manually."
            ))


def _low_case_public(case, with_ratings=False):
    seller_id = int(case["seller_id"])
    out = {
        "seller_id": seller_id,
        "seller_name": _user_label(seller_id),
        "status": case.get("status"),
        "status_label": _LOW_STATUS_LABEL.get(case.get("status"), str(case.get("status"))),
        "low_count": int(case.get("low_count") or 0),
        "appeal_status": case.get("appeal_status") or "none",
        "appeal_text": case.get("appeal_text"),
        "appeal_at": case.get("appeal_at"),
        "appeal_history": case.get("appeal_history") or [],
        "temp_banned_at": case.get("temp_banned_at"),
        "manual_flagged_at": case.get("manual_flagged_at"),
        "ready_for_manual_ban": case.get("status") == "awaiting_manual_ban",
        "banner": (f"READY FOR MANUAL BAN - {LOW_MANUAL_FLAG_AT} LOW RATINGS" if case.get("status") == "awaiting_manual_ban" else None),
    }
    if with_ratings:
        lows = _low_rating_rows(seller_id)
        out["low_count"] = len(lows)
        out["low_ratings"] = [{
            "order_id": r.get("order_id"), "product_id": r.get("product_id"), "buyer_id": r.get("buyer_id"),
            "stars": r.get("stars"), "reason": r.get("complaint_text"), "created_at": r.get("created_at"),
        } for r in lows]
    return out


@app.route("/api/seller/low-rating-status", methods=["GET"])
@require_auth
def seller_low_rating_status(user):
    """What the seller sees in their account: banned or not, and whether they may appeal."""
    case = _low_case_get(user["telegram_id"])
    if not case or case.get("status") not in _LOW_BLOCK_STATUSES:
        return jsonify({"blocked": False, "status": (case or {}).get("status")}), 200
    return jsonify({
        "blocked": True,
        "status": case.get("status"),
        "status_label": "Temp Banned",
        "appeal_status": case.get("appeal_status") or "none",
        "can_appeal": (case.get("appeal_status") or "none") != "pending",
    }), 200


@app.route("/api/seller/low-rating-appeal", methods=["POST"])
@require_auth
@limiter.limit("5 per hour")
def seller_low_rating_appeal(user):
    tid = int(user["telegram_id"])
    data = request.get_json(silent=True) or {}
    message = str(data.get("message") or "").strip()[:1000]
    if not message:
        return jsonify({"error": "message is required"}), 400
    case = _low_case_get(tid)
    if not case or case.get("status") not in _LOW_BLOCK_STATUSES:
        return jsonify({"error": "Your seller account is not temporarily banned", "code": "NOT_BANNED"}), 400
    if (case.get("appeal_status") or "none") == "pending":
        return jsonify({"error": "You already have a pending appeal", "code": "APPEAL_PENDING"}), 409
    now = _now_iso()
    history = list(case.get("appeal_history") or [])
    history.append({"text": message, "status": "pending", "at": now})
    try:
        claim = (
            supabase.table(LOW_CASES_TABLE)
            .update({"appeal_status": "pending", "appeal_text": message, "appeal_at": now, "appeal_history": history, "updated_at": now})
            .eq("seller_id", tid).neq("appeal_status", "pending").execute()
        )
    except Exception as exc:
        return _db_error(exc, "seller_low_rating_appeal: save failed")
    if not claim.data:
        return jsonify({"error": "You already have a pending appeal", "code": "APPEAL_PENDING"}), 409
    _async(_tg_send, ADMIN_ID, f"LOW-RATING APPEAL\nSeller: {_user_label(tid)}\nSeller ID: {tid}\n{message[:500]}")
    return jsonify({"ok": True}), 201


@app.route("/api/admin/low-rating-cases", methods=["GET"])
@require_auth
@admin_only
def admin_low_rating_cases(user):
    status = (request.args.get("status") or "active").strip().lower()
    try:
        q = supabase.table(LOW_CASES_TABLE).select("*")
        if status == "active":
            q = q.in_("status", list(_LOW_BLOCK_STATUSES))
        elif status != "all":
            q = q.eq("status", status)
        rows = q.limit(100).execute().data or []
    except Exception as exc:
        return _db_error(exc, "admin_low_rating_cases: lookup failed")
    cases = []
    for r in rows:
        try:
            cases.append(_low_case_public(r, with_ratings=True))
        except Exception:
            logging.warning("admin_low_rating_cases: could not build case %s", r.get("seller_id"), exc_info=True)
    cases.sort(key=lambda c: (0 if c["status"] == "awaiting_manual_ban" else 1, 0 if c["appeal_status"] == "pending" else 1))
    return jsonify({"cases": cases}), 200


@app.route("/api/admin/low-rating-cases/action", methods=["POST"])
@require_auth
@admin_only
@limiter.limit("30 per minute")
def admin_low_rating_action(user):
    data = request.get_json(silent=True) or {}
    action = str(data.get("action") or "").strip().lower()
    try:
        seller_id = int(data.get("seller_id"))
    except (TypeError, ValueError):
        return jsonify({"error": "seller_id is required"}), 400
    if action not in ("accept_appeal", "reject_appeal", "manual_ban"):
        return jsonify({"error": "action must be accept_appeal, reject_appeal or manual_ban"}), 400

    case = _low_case_get(seller_id)
    if not case:
        return jsonify({"error": "Case not found"}), 404
    now = _now_iso()
    prior = case.get("status")

    if action in ("accept_appeal", "reject_appeal"):
        if (case.get("appeal_status") or "none") != "pending":
            return jsonify({"error": "No pending appeal", "code": "NO_PENDING_APPEAL"}), 409
        accepted = action == "accept_appeal"
        history = list(case.get("appeal_history") or [])
        if history and history[-1].get("status") == "pending":
            history[-1] = dict(history[-1], status="accepted" if accepted else "rejected", decided_at=now)
        fields = {"appeal_status": "accepted" if accepted else "rejected", "appeal_history": history, "updated_at": now}
        if accepted:
            fields["status"] = "cleared"      # ban removed; low_count is NOT touched
        try:
            claim = (
                supabase.table(LOW_CASES_TABLE).update(fields)
                .eq("seller_id", seller_id).eq("appeal_status", "pending").execute()
            )
        except Exception as exc:
            return _db_error(exc, "admin_low_rating_action: update failed")
        if not claim.data:
            return jsonify({"error": "Appeal already handled", "code": "ALREADY_HANDLED"}), 409
        return jsonify({"ok": True, "status": fields.get("status", prior)}), 200

    # manual_ban: only once the seller was flagged at 15 low ratings
    if prior != "awaiting_manual_ban":
        return jsonify({"error": "Seller is not flagged for a manual ban", "code": "NOT_FLAGGED"}), 409
    try:
        claim = (
            supabase.table(LOW_CASES_TABLE).update({"status": "manual_banned", "updated_at": now})
            .eq("seller_id", seller_id).eq("status", "awaiting_manual_ban").execute()
        )
        if not claim.data:
            return jsonify({"error": "Case changed, please retry"}), 409
        _ban_user(seller_id, permanent=True)
    except Exception as exc:
        return _db_error(exc, "admin_low_rating_action: manual ban failed")
    return jsonify({"ok": True, "status": "manual_banned"}), 200

# =============================================================================
# Ratings — Block E only, Rating Alone
# =============================================================================

@app.route("/api/rate", methods=["POST"])
@require_auth
@limiter.limit("10 per minute")
def rate_seller(user):
    tid = user["telegram_id"]
    data = request.get_json(silent=True) or {}

    order_id = str(data.get("order_id") or "").strip()
    stars = data.get("stars")
    complaint_text = data.get("complaint_text")

    try:
        stars = int(stars)
    except (TypeError, ValueError):
        return jsonify({"error": "stars 1-5 required"}), 400
    if stars < 1 or stars > 5:
        return jsonify({"error": "stars 1-5 required"}), 400
    if not order_id:
        return jsonify({"error": "order_id required"}), 400

    if complaint_text is not None:
        complaint_text = str(complaint_text).strip()[:500]
        if stars >= 3:
            complaint_text = None
        if not complaint_text:
            complaint_text = None

    try:
        existing = supabase.table("ratings").select("id,stars,complaint_text").eq("order_id", order_id).limit(1).execute()
        if existing.data:
            return jsonify({
                "error": "already_rated", "already_rated": True,
                "stars": existing.data[0].get("stars"),
                "has_reason": bool(existing.data[0].get("complaint_text")),
            }), 409
    except Exception:
        pass

    order = _escrow_get(order_id)
    if not order:
        return jsonify({"error": "Order not found"}), 404
    # buyer_id / seller_id / product_id from the request body are ignored on purpose:
    # everything is taken from the order itself.
    if int(order.get("buyer_id")) != int(tid):
        return jsonify({"error": "Forbidden - only buyer can rate"}), 403
    order_status = order.get("status")
    if order_status not in ("held", "released"):
        return jsonify({"error": "Can only rate a held or released order"}), 400

    seller_id = int(order.get("seller_id"))
    real_product_id = str(order.get("product_id"))

    try:
        res = supabase.table("ratings").insert({
            "order_id": order_id,
            "product_id": real_product_id,
            "buyer_id": int(tid),
            "seller_id": seller_id,
            "stars": stars,
            "complaint_text": complaint_text,
        }).execute()
    except Exception as exc:
        # A unique(order_id) constraint turns a double-submit race into a 409.
        if "duplicate" in str(exc).lower() or "23505" in str(exc):
            return jsonify({"error": "already_rated", "already_rated": True}), 409
        logging.exception("rate_seller failed order_id=%s", order_id)
        return jsonify({"error": "Could not save rating"}), 500

    _refresh_product_rating(order.get("product_id"))

    # A rating NEVER moves money. The escrow stays exactly as it was; the buyer then chooses
    # Refund or Confirm Delivery (see /api/escrow/refund and /api/escrow/confirm).
    # A LOW rating (1 - 2.5) counts once toward the seller's low-rating ban ladder.
    if _is_low_rating(stars):
        try:
            _low_rating_evaluate(seller_id)
        except Exception:
            logging.exception("rate_seller: low-rating check failed for seller %s", seller_id)

    return jsonify({
        "ok": True,
        "status": "success",
        "released": False,
        "low": _is_low_rating(stars),
        "rating": res.data[0] if res.data else {},
    }), 201


@app.route("/api/rate/reason", methods=["POST"])
@require_auth
@limiter.limit("10 per minute")
def rate_reason(user):
    """Saves the buyer's 'Why did you give a low rating?' text on their own low rating (once)."""
    tid = int(user["telegram_id"])
    data = request.get_json(silent=True) or {}
    order_id = str(data.get("order_id") or "").strip()
    reason = str(data.get("reason") or "").strip()[:500]
    if not order_id:
        return jsonify({"error": "order_id required"}), 400
    if not reason:
        return jsonify({"error": "Please tell us why you gave a low rating"}), 400
    try:
        rows = supabase.table("ratings").select("id,stars,buyer_id,complaint_text").eq("order_id", order_id).limit(1).execute().data or []
    except Exception as exc:
        return _db_error(exc, "rate_reason: lookup failed")
    if not rows:
        return jsonify({"error": "Rate the order first"}), 404
    rating = rows[0]
    if int(rating.get("buyer_id") or 0) != tid:
        return jsonify({"error": "Forbidden"}), 403
    if not _is_low_rating(rating.get("stars")):
        return jsonify({"error": "A reason is only needed for a low rating"}), 400
    if rating.get("complaint_text"):
        return jsonify({"ok": True, "already_saved": True}), 200
    try:
        (
            supabase.table("ratings").update({"complaint_text": reason})
            .eq("id", rating["id"]).execute()
        )
    except Exception as exc:
        return _db_error(exc, "rate_reason: save failed")
    return jsonify({"ok": True}), 200
# =============================================================================
# Escrow — list / confirm / dispute / refund
# (these three routes were missing from the supplied file; the frontend calls them)
# =============================================================================

def _send_decision_reminders(orders, limit=25):
    """
    Once per order: when a HELD order has <= DECISION_REMINDER_HOURS left before release_at,
    stamp escrow_orders.reminder_sent_at (compare-and-set, so concurrent calls cannot double send)
    and push the existing Telegram notification to the buyer. Returns the set of order ids stamped.
    Never raises. Missing column => logs and returns empty (no reminder, no spam).
    """
    done = set()
    now = datetime.now(timezone.utc)
    sent = 0
    for o in orders:
        if sent >= limit:
            break
        try:
            if o.get("status") != "held" or o.get("reminder_sent_at"):
                continue
            due = _parse_ts(o.get("release_at"))
            if not due or due <= now or (due - now).total_seconds() > DECISION_REMINDER_HOURS * 3600:
                continue
            claim = (
                supabase.table("escrow_orders")
                .update({"reminder_sent_at": _now_iso()})
                .eq("id", o["id"]).eq("status", "held").is_("reminder_sent_at", "null")
                .execute()
            )
            if not (claim.data or []):
                continue  # someone else already claimed it, or it is no longer held
            sent += 1
            done.add(o["id"])
            buyer_id = o.get("buyer_id")
            if buyer_id:
                try:
                    row = _settings_get_row(buyer_id)
                    if row.get("notify_order") is not False:
                        _async(_tg_send, int(buyer_id), DECISION_REMINDER_TEXT)
                except Exception:
                    logging.warning("decision reminder: push skipped for order %s", o.get("id"), exc_info=True)
        except Exception as exc:
            if _is_schema_missing(exc):
                logging.warning("decision reminder skipped: escrow_orders.reminder_sent_at missing")
                return done
            logging.warning("decision reminder failed for order %s", o.get("id"), exc_info=True)
    return done


@app.route("/api/escrow/list", methods=["GET"])
@require_auth
def escrow_list(user):
    tid = user["telegram_id"]
    try:
        def mine():  # fresh builder each time (builders are mutable)
            return supabase.table("escrow_orders").select("*").or_(f"buyer_id.eq.{tid},seller_id.eq.{tid}")
        try:
            orders = mine().order("created_at", desc=True).limit(100).execute().data or []
        except Exception:
            orders = mine().limit(100).execute().data or []
    except Exception:
        logging.exception("escrow_list: lookup failed for telegram_id=%s", tid)
        return jsonify({"orders": []}), 200

    # Hold period over and not disputed: release to the seller (there is no background job).
    now = datetime.now(timezone.utc)
    for o in orders:
        due = _parse_ts(o.get("release_at"))
        if o.get("status") == "held" and due and due <= now:
            try:
                if _release_escrow(o["id"]):
                    o["status"] = "released"
            except Exception:
                logging.exception("escrow_list: auto-release failed for order %s", o.get("id"))

    # One-time buyer reminder when 24h remain. Runs for every order in this list, so the SELLER
    # opening the app also triggers the BUYER's push (it is always sent to the order's buyer_id).
    # Never breaks the list.
    try:
        for oid in _send_decision_reminders(orders):
            for o in orders:
                if o.get("id") == oid:
                    o["reminder_sent_at"] = _now_iso()
    except Exception:
        logging.warning("escrow_list: decision reminder skipped", exc_info=True)

    # Pay any referral commission whose earlier credit failed. Never breaks the list.
    try:
        _retry_pending_commissions()
    except Exception:
        logging.warning("escrow_list: commission retry skipped", exc_info=True)

    ids = list({o.get("product_id") for o in orders if o.get("product_id") is not None})
    names = {}
    if ids:
        try:
            pr = supabase.table("products").select("id,name,title").in_("id", ids).execute()
            for p in pr.data or []:
                names[str(p["id"])] = p.get("name") or p.get("title")
        except Exception:
            logging.warning("escrow_list: product names unavailable", exc_info=True)
    for o in orders:
        o["product_name"] = names.get(str(o.get("product_id")))

    # last_message / last_message_at / unread_count per order. Never breaks the list.
    try:
        _attach_chat_summary(orders, tid)
    except Exception:
        logging.warning("escrow_list: chat summary skipped", exc_info=True)
    return jsonify({"orders": orders}), 200


@app.route("/api/escrow/confirm", methods=["POST"])
@require_auth
@limiter.limit("20 per minute")
def escrow_confirm(user):
    tid = int(user["telegram_id"])
    data = request.get_json(silent=True) or {}
    order_id = str(data.get("order_id") or "").strip()
    if not order_id:
        return jsonify({"error": "order_id required"}), 400

    order = _escrow_get(order_id)
    if not order:
        return jsonify({"error": "Order not found"}), 404
    if int(order.get("buyer_id") or 0) != tid:
        return jsonify({"error": "Only the buyer can confirm delivery"}), 403
    if order.get("status") == "released":  # e.g. a 3+ star rating already released it
        return jsonify({"ok": True, "status": "success", "already_released": True}), 200
    if order.get("status") != "held":
        return jsonify({"error": "Order is not held", "code": "ORDER_NOT_HELD"}), 400

    try:
        released = _release_escrow(order_id)
    except Exception:
        return jsonify({"error": "Could not release funds. Please try again."}), 500
    if not released:
        return jsonify({"error": "Order changed, please retry"}), 409
    return jsonify({"ok": True, "status": "success"}), 200


@app.route("/api/escrow/dispute", methods=["POST"])
@require_auth
@limiter.limit("10 per minute")
def escrow_dispute(user):
    data = request.get_json(silent=True) or {}
    return _open_dispute(user, data.get("order_id"), data.get("reason"), require_reason=False)


@app.route("/api/dispute", methods=["POST"])
@require_auth
@limiter.limit("10 per minute")
def dispute_create(user):
    data = request.get_json(silent=True) or {}
    return _open_dispute(user, data.get("order_id"), data.get("reason"), require_reason=True)


@app.route("/api/escrow/refund", methods=["POST"])
@require_auth
@limiter.limit("10 per minute")
def escrow_refund(user):
    """
    Buyer chose 'Refund' after rating a still-held order (low OR high rating).
    The rating itself never refunds: this route is the buyer's explicit choice.
    One-time claim (held -> refunded) inside _refund_escrow, so it can never credit twice.
    """
    tid = int(user["telegram_id"])
    data = request.get_json(silent=True) or {}
    order_id = str(data.get("order_id") or "").strip()
    if not order_id:
        return jsonify({"error": "order_id required"}), 400

    order = _escrow_get(order_id)
    if not order:
        return jsonify({"error": "Order not found"}), 404
    if int(order.get("buyer_id") or 0) != tid:
        return jsonify({"error": "Only the buyer can request this refund"}), 403
    if order.get("status") != "held":
        return jsonify({"error": "Order is not held", "code": "ORDER_NOT_HELD"}), 400

    try:
        rated = supabase.table("ratings").select("stars,complaint_text").eq("order_id", order_id).limit(1).execute().data or []
    except Exception as exc:
        return _db_error(exc, "escrow_refund: rating lookup failed")
    if not rated:
        return jsonify({"error": "Rate the order before choosing a refund", "code": "RATING_REQUIRED"}), 400
    if _is_low_rating(rated[0].get("stars")) and not str(rated[0].get("complaint_text") or "").strip():
        return jsonify({"error": "Tell us why you gave a low rating first", "code": "REASON_REQUIRED"}), 400

    try:
        refunded = _refund_escrow(order_id, from_statuses=("held",))
    except Exception:
        return jsonify({"error": "Could not refund. Please try again."}), 500
    if not refunded:
        return jsonify({"error": "Order changed, please retry"}), 409
    return jsonify({"ok": True, "status": "success", "product_removed": True}), 200


def _storage_path_from_url(url):
    """'.../object/public/product-files/<path>' -> '<path>' (None if it is not in the file bucket)."""
    marker = f"/{PRODUCT_FILE_BUCKET}/"
    url = str(url or "")
    i = url.find(marker)
    if i < 0:
        return None
    path = unquote(url[i + len(marker):].split("?", 1)[0]).strip("/")
    return path or None


@app.route("/api/download/<order_id>", methods=["GET"])
@require_auth
@limiter.limit("20 per minute")
def download_product_file(user, order_id):
    """
    The ONLY way to get a paid product file. products.file_url is never sent to the app.
    Allowed for the buyer of the order ONLY once delivery is confirmed (status 'released').
    Held (in escrow), disputed (under review), refunded and any other state get a 403.
    """
    tid = int(user["telegram_id"])
    order = _escrow_get(str(order_id or "").strip())
    if not order:
        return jsonify({"error": "Order not found"}), 404
    if int(order.get("buyer_id") or 0) != tid:
        logging.warning("download blocked: not the buyer (order=%s user=%s)", order_id, tid)
        return jsonify({"error": "Forbidden"}), 403
    if order.get("status") != "released":
        # Not confirmed yet (held / disputed) or refunded: no file. The buyer uses the watermarked Preview instead.
        logging.warning("download blocked: order=%s user=%s status=%s", order_id, tid, order.get("status"))
        return jsonify({
            "error": "Your file unlocks after you confirm delivery. Use Preview to check it first.",
            "code": "DOWNLOAD_LOCKED",
        }), 403

    try:
        prow = supabase.table("products").select("file_url").eq("id", order.get("product_id")).limit(1).execute().data or []
    except Exception:
        logging.exception("download_product_file: product lookup failed for order %s", order_id)
        return jsonify({"error": "Could not load the file. Please try again."}), 500
    path = _storage_path_from_url(prow[0].get("file_url")) if prow else None
    if not path:
        return jsonify({"error": "This product has no file", "code": "NO_FILE"}), 404

    try:
        blob = supabase.storage.from_(PRODUCT_FILE_BUCKET).download(path)
    except Exception:
        logging.exception("download_product_file: storage download failed for order %s", order_id)
        return jsonify({"error": "Could not load the file. Please try again."}), 502

    raw_name = path.rsplit("/", 1)[-1]
    filename = raw_name.split("_", 1)[1] if "_" in raw_name else raw_name   # strip the uuid prefix
    filename = secure_name(filename) or "download"
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    mime = {
        "pdf": "application/pdf", "zip": "application/zip", "mp4": "video/mp4",
        "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    }.get(ext, "application/octet-stream")
    resp = Response(blob, mimetype=mime)
    resp.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    resp.headers["Content-Length"] = str(len(blob))
    resp.headers["Cache-Control"] = "private, no-store"
    return resp


# =============================================================================
# Receipt PDF
# =============================================================================

def _user_label(telegram_id):
    try:
        res = supabase.table("users").select("first_name,username").eq("telegram_id", int(telegram_id)).limit(1).execute()
        rows = res.data or []
        if rows:
            name = rows[0].get("first_name") or "User"
            return f"{name} (@{rows[0]['username']})" if rows[0].get("username") else name
    except Exception:
        logging.warning("_user_label: lookup failed for %s", telegram_id, exc_info=True)
    return f"User {telegram_id}"


@app.route("/api/receipt/<order_id>", methods=["GET"])
@require_auth
def receipt_pdf(user, order_id):
    tid = int(user["telegram_id"])
    order = _escrow_get(str(order_id))
    if not order:
        return jsonify({"error": "Order not found"}), 404
    try:
        buyer_id, seller_id = int(order.get("buyer_id")), int(order.get("seller_id"))
    except (TypeError, ValueError):
        return jsonify({"error": "Order not found"}), 404
    if tid not in (buyer_id, seller_id):
        return jsonify({"error": "Forbidden"}), 403

    product_name = "-"
    try:
        pr = supabase.table("products").select("name,title").eq("id", order.get("product_id")).limit(1).execute().data or []
        if pr:
            product_name = pr[0].get("name") or pr[0].get("title") or "-"
    except Exception:
        logging.warning("receipt_pdf: product lookup failed", exc_info=True)

    def naira(kobo):
        return "NGN " + format(int(kobo or 0) / 100, ",.2f")

    price = int(order.get("price_kobo") or 0)
    buyer_pays = int(order.get("buyer_pays_kobo") or 0)
    seller_gets = int(order.get("seller_gets_kobo") or 0)
    when = _parse_ts(order.get("created_at"))
    reference = str(order.get("reference") or order.get("id"))

    rows = [
        ("Order ID", str(order.get("id"))),
        ("Reference", reference),
        ("Product", product_name),
        ("Product price", naira(price)),
        ("Buyer fee share", naira(buyer_pays - price)),
        ("Seller fee share", naira(price - seller_gets)),
        ("Escrow fee", naira(order.get("platform_fee_kobo") or PLATFORM_FEE_KOBO)),
        ("Buyer paid", naira(buyer_pays)),
        ("Seller received", naira(seller_gets)),
        ("Buyer", _user_label(buyer_id)),
        ("Seller", _user_label(seller_id)),
        ("Date", when.strftime("%Y-%m-%d %H:%M UTC") if when else "-"),
        ("Status", "Confirmed" if order.get("status") == "released" else str(order.get("status") or "-").capitalize()),
    ]
    pdf = _build_simple_pdf("PayLock Receipt", rows)
    return Response(pdf, mimetype="application/pdf", headers={
        "Content-Disposition": f'attachment; filename="paylock-receipt-{secure_name(reference)}.pdf"',
        "Cache-Control": "no-store",
    })


# =============================================================================
# Protected preview (before Confirm Delivery) + clean delivery (after it)
# =============================================================================
# The buyer can look at a LOW-RES, PARTIAL, WATERMARKED preview of the paid file at most PREVIEW_MAX times
# while the order is in escrow. The real file is only handed out by /api/download/<order_id> once the order
# is 'released' (delivery confirmed). Nothing here ever changes or stores the original file.
#
# Needs these escrow_orders columns (see the SQL in the handover notes):
#     preview_count int not null default 0,  preview_ref text
# Without them the preview FAILS CLOSED (503) and the download stays locked.
#
# Optional libraries (imported lazily, the app boots without them): Pillow (all previews), PyMuPDF (PDF pages),
# ffmpeg on PATH (video clip). A file type that cannot be rendered returns "no visual preview" and costs nothing.

PREVIEW_MAX = 3
PREVIEW_MAX_SIDE = 720                      # px, longest side: low resolution on purpose
PREVIEW_MAX_SOURCE_BYTES = 150 * 1024 * 1024
PREVIEW_MAX_PAYLOAD_BYTES = 6 * 1024 * 1024
PREVIEW_VIDEO_SECONDS = 12
PREVIEW_WM_OPACITY = 0.18                   # 15-20% light grey, diagonal, repeated


def _wm_text(order):
    """@buyer_username | Order #id | PayLock  (unique per buyer and order, so a leak is traceable)."""
    buyer_id = order.get("buyer_id")
    who = None
    try:
        rows = supabase.table("users").select("username").eq("telegram_id", int(buyer_id)).limit(1).execute().data or []
        if rows and rows[0].get("username"):
            who = "@" + re.sub(r"[^A-Za-z0-9_]", "", str(rows[0]["username"]))
    except Exception:
        logging.warning("_wm_text: username lookup failed", exc_info=True)
    who = who or f"user{buyer_id}"
    return f"{who} | Order #{str(order.get('id'))[:12]} | PayLock"


def _wm_font(size):
    from PIL import ImageFont
    for name in ("DejaVuSans.ttf", "LiberationSans-Regular.ttf", "Arial.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except Exception:
            continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _wm_alpha(size, text):
    """'L' mask the size of the preview: the watermark text tiled diagonally at PREVIEW_WM_OPACITY."""
    from PIL import Image, ImageDraw
    w, h = size
    fs = max(13, int(min(w, h) / 24))
    font = _wm_font(fs)
    l, t, r, b = ImageDraw.Draw(Image.new("L", (1, 1))).textbbox((0, 0), text, font=font)
    pad = int(fs * 0.8)
    tile = Image.new("L", ((r - l) + pad * 2, (b - t) + pad * 2), 0)
    ImageDraw.Draw(tile).text((pad - l, pad - t), text, font=font, fill=255)
    tile = tile.rotate(28, expand=True, resample=Image.BICUBIC)
    faint = tile.point(lambda a: int(a * PREVIEW_WM_OPACITY))
    hard = tile.point(lambda a: 255 if a else 0)
    mask = Image.new("L", (w, h), 0)
    sx, sy = max(1, int(tile.width * 0.92)), max(1, int(tile.height * 0.92))
    row = 0
    for y in range(-tile.height, h + tile.height, sy):
        off = (sx // 2) if row % 2 else 0
        for x in range(-tile.width + off, w + tile.width, sx):
            mask.paste(faint, (x, y), hard)
        row += 1
    return mask


def _wm_apply(img, text):
    """Low-res + watermarked RGB copy. The stored original is never touched."""
    from PIL import Image
    img = img.convert("RGB")
    img.thumbnail((PREVIEW_MAX_SIDE, PREVIEW_MAX_SIDE))
    grey = Image.new("RGB", img.size, (128, 128, 128))
    return Image.composite(grey, img, _wm_alpha(img.size, text))


def _jpeg_data_uri(img):
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=55, optimize=True)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def _text_page(title, lines):
    """Renders text as a page IMAGE (so it cannot be selected or copied)."""
    import textwrap
    from PIL import Image, ImageDraw
    img = Image.new("RGB", (794, 1000), (255, 255, 255))
    d = ImageDraw.Draw(img)
    d.text((40, 34), title[:90], font=_wm_font(22), fill=(20, 20, 20))
    y, font = 80, _wm_font(17)
    for raw in lines:
        for ln in (textwrap.wrap(raw, 78) or [""]):
            if y > 950:
                return img
            d.text((40, y), ln, font=font, fill=(45, 45, 45))
            y += 25
        y += 6
    return img


def _preview_pdf(blob, wm):
    try:
        import fitz  # PyMuPDF
    except Exception:
        return None, "PDF previews need PyMuPDF on the server"
    from PIL import Image
    doc = fitz.open(stream=blob, filetype="pdf")
    if getattr(doc, "needs_pass", False) or doc.page_count < 1:
        return None, "This PDF cannot be previewed"
    take = max(1, min(3, int(math.ceil(doc.page_count * 0.25))))      # partial: first quarter, at most 3 pages
    pages = []
    for i in range(take):
        pix = doc.load_page(i).get_pixmap(matrix=fitz.Matrix(0.9, 0.9))
        pages.append(_jpeg_data_uri(_wm_apply(Image.frombytes("RGB", (pix.width, pix.height), pix.samples), wm)))
    return {"kind": "images", "pages": pages, "note": f"Showing {take} of {doc.page_count} pages"}, None


def _preview_docx(blob, wm):
    import html as _html
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        info = z.getinfo("word/document.xml")
        if info.file_size > 8 * 1024 * 1024:
            return None, "This document is too large to preview"
        xml = z.read("word/document.xml").decode("utf-8", "ignore")
    paras = []
    for ptxt in re.findall(r"<w:p[ >].*?</w:p>", xml, flags=re.S):
        t = _html.unescape("".join(re.findall(r"<w:t[^>]*>(.*?)</w:t>", ptxt, flags=re.S))).strip()
        if t:
            paras.append(t)
        if len(paras) >= 40:
            break
    if not paras:
        return None, "No readable text to preview"
    return {"kind": "images", "pages": [_jpeg_data_uri(_wm_apply(_text_page("Document preview (first part)", paras), wm))],
            "note": "Showing the first part only"}, None


def _preview_zip(blob, wm):
    from PIL import Image
    z = zipfile.ZipFile(io.BytesIO(blob))
    infos = [i for i in z.infolist() if not i.is_dir() and "__MACOSX" not in i.filename]
    if not infos:
        return None, "This archive is empty"
    lines = [re.sub(r"[^\x20-\x7E]", "?", i.filename)[:70] + f"   ({i.file_size // 1024 + 1} KB)" for i in infos[:40]]
    if len(infos) > 40:
        lines.append(f"... and {len(infos) - 40} more files")
    pages = [_jpeg_data_uri(_wm_apply(_text_page(f"ZIP contents: {len(infos)} files", lines), wm))]
    for i in infos:
        if i.filename.rsplit(".", 1)[-1].lower() in ("png", "jpg", "jpeg", "webp") and i.file_size <= 4 * 1024 * 1024:
            try:
                pages.append(_jpeg_data_uri(_wm_apply(Image.open(io.BytesIO(z.read(i))), wm)))
            except Exception:
                logging.warning("_preview_zip: image entry skipped", exc_info=True)
            break
    return {"kind": "images", "pages": pages, "note": "File list and one sample image only"}, None


def _preview_video(blob, wm):
    ff = shutil.which("ffmpeg")
    if not ff:
        return None, "Video previews need ffmpeg on the server"
    from PIL import Image
    W, H = 480, 270
    with tempfile.TemporaryDirectory() as td:
        src, ovp, out = (os.path.join(td, n) for n in ("in.mp4", "wm.png", "out.mp4"))
        with open(src, "wb") as fh:
            fh.write(blob)
        ov = Image.new("RGBA", (W, H), (128, 128, 128, 0))
        ov.putalpha(_wm_alpha((W, H), wm))
        ov.save(ovp, "PNG")
        cmd = [
            ff, "-y", "-v", "error", "-t", str(PREVIEW_VIDEO_SECONDS), "-i", src, "-i", ovp,
            "-filter_complex",
            f"[0:v]scale={W}:{H}:force_original_aspect_ratio=decrease,pad={W}:{H}:(ow-iw)/2:(oh-ih)/2[v];[v][1:v]overlay=0:0[o]",
            "-map", "[o]", "-map", "0:a?", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "34", "-r", "15",
            "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "32k", "-ac", "1", "-movflags", "+faststart", out,
        ]
        try:
            subprocess.run(cmd, check=True, timeout=45, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            with open(out, "rb") as fh:
                clip = fh.read()
        except Exception:
            logging.warning("_preview_video: ffmpeg failed", exc_info=True)
            return None, "This video cannot be previewed"
    if not clip or len(clip) > PREVIEW_MAX_PAYLOAD_BYTES:
        return None, "This video cannot be previewed"
    return {"kind": "video", "video": "data:video/mp4;base64," + base64.b64encode(clip).decode("ascii"),
            "note": f"First {PREVIEW_VIDEO_SECONDS} seconds, low quality"}, None


def _render_preview(ext, blob, wm):
    """-> (payload, None) or (None, reason). Never raises."""
    try:
        import PIL  # noqa: F401
    except Exception:
        return None, "Previews are not available right now"
    try:
        if ext == "pdf":
            return _preview_pdf(blob, wm)
        if ext == "docx":
            return _preview_docx(blob, wm)
        if ext == "zip":
            return _preview_zip(blob, wm)
        if ext in ("mp4", "mov", "webm", "m4v"):
            return _preview_video(blob, wm)
        if ext in ("png", "jpg", "jpeg", "webp"):
            from PIL import Image
            return {"kind": "images", "pages": [_jpeg_data_uri(_wm_apply(Image.open(io.BytesIO(blob)), wm))], "note": "Low resolution"}, None
    except Exception:
        logging.warning("_render_preview: failed for .%s", ext, exc_info=True)
    return None, "No visual preview for this file type"


def _preview_ref(path):
    """Short hash of the storage path. The path itself is never stored on the order (escrow_list returns whole rows)."""
    return hashlib.sha256(str(path).encode()).hexdigest()[:16]


@app.route("/api/preview/<order_id>", methods=["POST"])
@require_auth
@limiter.limit("10 per minute")
def preview_product_file(user, order_id):
    """
    One call = one preview (max PREVIEW_MAX per order while it is in escrow). Buyer only, status 'held' only.
    The count is saved in the database and enforced here, not in the app.
    """
    tid = int(user["telegram_id"])
    order = _escrow_get(str(order_id or "").strip())
    if not order:
        return jsonify({"error": "Order not found"}), 404
    if int(order.get("buyer_id") or 0) != tid:
        logging.warning("preview blocked: not the buyer (order=%s user=%s)", order_id, tid)
        return jsonify({"error": "Forbidden"}), 403
    status = order.get("status")
    if status != "held":
        logging.warning("preview blocked: order=%s user=%s status=%s", order_id, tid, status)
        msg = "Delivery is confirmed. Download your file instead." if status == "released" else "Preview is not available for this order."
        return jsonify({"error": msg, "code": "PREVIEW_LOCKED"}), 403
    if "preview_count" not in order and _ensure_escrow_columns():      # columns missing: create them once, then re-read
        order = _escrow_get(str(order_id or "").strip()) or order
    if "preview_count" not in order:
        logging.error("preview: escrow_orders.preview_count / preview_ref columns are missing - set DATABASE_URL so they are created automatically")
        return jsonify({"error": "Preview is not available right now.", "code": "PREVIEW_UNAVAILABLE"}), 503

    try:
        prow = supabase.table("products").select("file_url").eq("id", order.get("product_id")).limit(1).execute().data or []
    except Exception:
        logging.exception("preview: product lookup failed for order %s", order_id)
        return jsonify({"error": "Could not load the preview. Please try again."}), 500
    path = _storage_path_from_url(prow[0].get("file_url")) if prow else None
    if not path:
        return jsonify({"ok": True, "available": False, "used": int(order.get("preview_count") or 0), "max": PREVIEW_MAX,
                        "message": "This product has no file to preview. Read the description or chat with the seller."}), 200

    ref = _preview_ref(path)
    stored = int(order.get("preview_count") or 0)
    stored_ref = order.get("preview_ref")
    used = 0 if (stored_ref and stored_ref != ref) else stored      # seller uploaded a new version: count starts again
    if used >= PREVIEW_MAX:
        logging.warning("preview blocked: limit reached (order=%s user=%s)", order_id, tid)
        return jsonify({"error": "You have used all previews. Please confirm delivery or request refund.",
                        "code": "PREVIEW_LIMIT", "used": used, "max": PREVIEW_MAX}), 403

    try:
        blob = supabase.storage.from_(PRODUCT_FILE_BUCKET).download(path)
    except Exception:
        logging.exception("preview: storage download failed for order %s", order_id)
        return jsonify({"error": "Could not load the preview. Please try again."}), 502
    if not blob or len(blob) > PREVIEW_MAX_SOURCE_BYTES:
        return jsonify({"ok": True, "available": False, "used": used, "max": PREVIEW_MAX,
                        "message": "This file is too large for a preview. Chat with the seller if you have questions."}), 200

    ext = path.rsplit(".", 1)[-1].lower() if "." in path else ""
    payload, reason = _render_preview(ext, blob, _wm_text(order))
    if payload is None:       # nothing was shown, so no preview is used up
        return jsonify({"ok": True, "available": False, "used": used, "max": PREVIEW_MAX, "message": reason}), 200

    # Claim the preview atomically (only if the stored count is still what we read), so parallel calls cannot beat the limit.
    try:
        q = supabase.table("escrow_orders").update({"preview_count": used + 1, "preview_ref": ref}).eq("id", order["id"]).eq("status", "held")
        q = q.eq("preview_count", stored) if order.get("preview_count") is not None else q.is_("preview_count", "null")
        claimed = bool(q.execute().data)
    except Exception:
        logging.exception("preview: could not save the preview count for order %s", order_id)
        return jsonify({"error": "Preview is not available right now.", "code": "PREVIEW_UNAVAILABLE"}), 503
    if not claimed:
        return jsonify({"error": "Please try again.", "code": "PREVIEW_BUSY"}), 409

    payload.update({"ok": True, "available": True, "used": used + 1, "max": PREVIEW_MAX, "watermark": _wm_text(order)})
    resp = jsonify(payload)
    resp.headers["Cache-Control"] = "private, no-store"
    return resp, 200


def _tg_send_document(chat_id, filename, blob, caption):
    """Bot API sendDocument (Telegram bots can upload up to 50 MB). True only if Telegram accepted it. Never raises."""
    try:
        if not BOT_TOKEN or not chat_id:
            return False
        res = requests.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendDocument",
            data={"chat_id": int(chat_id), "caption": str(caption)[:1000]},
            files={"document": (filename, blob)},
            timeout=120,
        )
        return bool(res.ok)
    except Exception as e:
        logging.warning("_tg_send_document: failed for chat_id=%s (%s)", chat_id, type(e).__name__)   # type only: the exception text/URL contains the bot token
        return False


def _tg_send_link(chat_id, text, button_text, link):
    """sendMessage with one button. link=None falls back to opening the Mini App. Never raises."""
    try:
        if not BOT_TOKEN or not chat_id:
            return False
        button = {"text": button_text, "url": link} if link else {"text": button_text, "web_app": {"url": MINI_APP_URL}}
        res = requests.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
            json={"chat_id": int(chat_id), "text": str(text)[:4000], "reply_markup": {"inline_keyboard": [[button]]}},
            timeout=8,
        )
        return bool(res.ok)
    except Exception as e:
        logging.warning("_tg_send_link: failed for chat_id=%s (%s)", chat_id, type(e).__name__)   # type only: the exception text/URL contains the bot token
        return False


def _deliver_after_release(order):
    """
    Runs in the background right after delivery is confirmed (order 'released').
    1) the bot sends the CLEAN original file (no watermark, downloadable)
    2) the bot sends the transaction receipt link (opens that transaction in Transaction History)
    Refunded / disputed orders never get here, and the status is re-checked first. Never raises.
    """
    try:
        oid = str(order.get("id"))
        fresh = _escrow_get(oid)
        if not fresh or fresh.get("status") != "released":
            return
        buyer = int(fresh.get("buyer_id"))
        name, path = "your product", None
        try:
            pr = supabase.table("products").select("name,title,file_url").eq("id", fresh.get("product_id")).limit(1).execute().data or []
            if pr:
                name = pr[0].get("name") or pr[0].get("title") or name
                path = _storage_path_from_url(pr[0].get("file_url"))
        except Exception:
            logging.warning("_deliver_after_release: product lookup failed for order %s", oid, exc_info=True)

        if path:
            sent = False
            try:
                blob = supabase.storage.from_(PRODUCT_FILE_BUCKET).download(path)
                if blob and len(blob) <= 49 * 1024 * 1024:
                    raw = path.rsplit("/", 1)[-1]
                    fname = secure_name(raw.split("_", 1)[1] if "_" in raw else raw) or "download"
                    sent = _tg_send_document(buyer, fname, blob, f"Delivery confirmed. Here is your file for {name}.")
            except Exception as e:
                logging.warning("_deliver_after_release: failed (%s)", type(e).__name__)
            if not sent:
                _tg_send_link(buyer, f"Delivery confirmed for {name}. Open PayLock to download your file.", "Open PayLock", _app_link())

        _tg_send_link(
            buyer,
            f"Transaction receipt\nOrder #{oid[:12]}\n{name}\nStatus: Confirmed\nTap below to view it and download the PDF.",
            "View receipt",
            _app_link(f"tx_{re.sub(r'[^A-Za-z0-9_-]', '', oid)[:60]}"),
        )
    except Exception:
        logging.warning("_deliver_after_release: skipped", exc_info=True)


# =============================================================================
# Report + blacklist
# =============================================================================

@app.route("/api/report", methods=["POST"])
@require_auth
@limiter.limit("10 per minute")
def report_product(user):
    tid = int(user["telegram_id"])
    data = request.get_json(silent=True) or {}
    product_id = str(data.get("product_id") or "").strip()
    reason = REPORT_REASONS.get(str(data.get("reason") or "").strip().lower())
    if not product_id:
        return jsonify({"error": "product_id required"}), 400
    if not reason:
        return jsonify({"error": "reason must be one of: Scam, Fake, Wrong file, Spam"}), 400

    try:
        prod = supabase.table("products").select("id,seller_id,owner_id").eq("id", product_id).limit(1).execute().data or []
    except Exception:
        prod = []
    if not prod:
        return jsonify({"error": "Product not found", "code": "PRODUCT_NOT_FOUND"}), 404
    prod = prod[0]
    try:
        seller_id = int(prod.get("seller_id") or prod.get("owner_id"))
    except (TypeError, ValueError):
        return jsonify({"error": "Product has no valid seller"}), 400
    if seller_id == tid:
        return jsonify({"error": "You cannot report your own product"}), 400

    try:
        dup = (
            supabase.table("product_reports").select("id")
            .eq("product_id", prod["id"]).eq("reporter_id", tid).limit(1).execute()
        ).data
        if dup:
            return jsonify({"error": "You already reported this product", "code": "ALREADY_REPORTED"}), 409
        supabase.table("product_reports").insert({
            "product_id": prod["id"],
            "seller_id": seller_id,
            "reporter_id": tid,
            "reason": reason,
            "status": "pending",
            "created_at": _now_iso(),
        }).execute()
    except Exception as exc:
        return _db_error(exc, "report_product: save failed")
    return jsonify({"ok": True}), 201


# =============================================================================
# Visibility, analytics, boost
# =============================================================================

def _owns_product(prod, tid):
    return str(prod.get("seller_id")) == str(tid) or str(prod.get("owner_id")) == str(tid)


@app.route("/api/toggle-visibility", methods=["POST"])
@require_auth
@limiter.limit("30 per minute")
def toggle_visibility(user):
    tid = user["telegram_id"]
    blocked = _banned_response(user)
    if blocked:
        return blocked
    data = request.get_json(silent=True) or {}
    product_id = str(data.get("product_id") or "").strip()
    visible = data.get("visible")
    if isinstance(visible, str) and visible.strip().lower() in ("true", "false"):
        visible = visible.strip().lower() == "true"
    if not product_id or not isinstance(visible, bool):
        return jsonify({"error": "product_id and visible (true/false) are required"}), 400

    try:
        rows = supabase.table("products").select("id,seller_id,owner_id").eq("id", product_id).limit(1).execute().data or []
    except Exception:
        rows = []
    if not rows:
        return jsonify({"error": "Product not found", "code": "PRODUCT_NOT_FOUND"}), 404
    if not _owns_product(rows[0], tid):
        return jsonify({"error": "Forbidden"}), 403

    try:
        # is_hidden is what the marketplace and the buy route enforce; `visible` is kept in step when it exists.
        try:
            supabase.table("products").update({"is_hidden": not visible, "visible": visible}).eq("id", rows[0]["id"]).execute()
        except Exception as exc:
            if not _is_schema_missing(exc):
                raise
            supabase.table("products").update({"is_hidden": not visible}).eq("id", rows[0]["id"]).execute()
    except Exception:
        logging.exception("toggle_visibility: update failed for product %s", product_id)
        return jsonify({"error": "Could not update visibility"}), 500
    return jsonify({"ok": True, "visible": visible, "product": _fresh_product(rows[0]["id"])}), 200


@app.route("/api/analytics", methods=["GET"])
@require_auth
def analytics(user):
    tid = int(user["telegram_id"])
    total_sales, revenue_kobo, avg_rating = 0, 0, 0
    try:
        rows = _fetch_all(lambda a, b: (
            supabase.table("escrow_orders").select("id,seller_gets_kobo")
            .eq("seller_id", tid).eq("status", "released").order("id").range(a, b)
        ))
        total_sales = len(rows)
        revenue_kobo = sum(int(r.get("seller_gets_kobo") or 0) for r in rows)
    except Exception:
        logging.warning("analytics: orders unavailable", exc_info=True)
    try:
        rows = _fetch_all(lambda a, b: (
            supabase.table("ratings").select("stars").eq("seller_id", tid).order("id").range(a, b)
        ))
        stars = [int(r["stars"]) for r in rows if r.get("stars")]
        avg_rating = round(sum(stars) / len(stars), 2) if stars else 0
    except Exception:
        logging.warning("analytics: ratings unavailable", exc_info=True)
    return jsonify({"analytics": {
        "total_sales": total_sales,
        "total_revenue_kobo": revenue_kobo,
        "avg_rating": avg_rating,
    }}), 200


# ---- boost: NGN 85 per purchase (taken in wallet_buy), NOTHING charged up front ----
# Duration 1 / 2 / 3 days (default 1, max 3). Max 3 active boosted products, max 5
# boosts per week, 1 hour cooldown before re-boosting the same product.
# Optional additive schema (guarded; see the SQL note delivered with this file):
#   products.boost_days int, products.auto_reboost bool,
#   table boost_log(id, product_id text, seller_id bigint, days int, kind text, created_at timestamptz)

BOOST_ALLOWED_DAYS = (1, 2, 3)
BOOST_DEFAULT_DAYS = 1
BOOST_MAX_DAYS = 3
BOOST_MAX_ACTIVE = 3
BOOST_MAX_PER_WEEK = 5
BOOST_COOLDOWN_MINUTES = 60
_LAGOS_TZ = timezone(timedelta(hours=1))


def _boost_days_from(value):
    """1 / 2 / 3 -> int. Missing -> 1. Anything else -> None."""
    if value in (None, ""):
        return BOOST_DEFAULT_DAYS
    try:
        days = int(value)
    except (TypeError, ValueError):
        return None
    return days if days in BOOST_ALLOWED_DAYS else None


def _boost_text(until, auto):
    """'Boosted until 21 Nov 2026 - Extend - Auto-Reboost ON' (Lagos date)."""
    if not until:
        return None
    local = until.astimezone(_LAGOS_TZ)
    return f"Boosted until {local.day} {local.strftime('%b %Y')} - Extend - Auto-Reboost {'ON' if auto else 'OFF'}"


def _boost_meta(ids):
    """{product_id: {auto_reboost, boost_days}}. {} when the optional columns are not migrated."""
    meta = {}
    try:
        for chunk in _in_chunks([str(i) for i in ids], 100):
            for r in (
                supabase.table("products").select("id,auto_reboost,boost_days")
                .in_("id", chunk).execute()
            ).data or []:
                meta[str(r["id"])] = r
    except Exception:
        logging.info("_boost_meta: auto_reboost / boost_days columns not available")
        return {}
    return meta


def _boosts_this_week(seller_id):
    """Boost actions by this seller in the last 7 days. None if boost_log is unavailable (callers fail open)."""
    try:
        since = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
        res = (
            supabase.table("boost_log").select("id", count="exact")
            .eq("seller_id", int(seller_id)).gte("created_at", since).execute()
        )
        return int(res.count or 0)
    except Exception:
        logging.info("_boosts_this_week: boost_log not available, weekly limit not enforced")
        return None


def _log_boost(product_id, seller_id, days, kind):
    try:
        supabase.table("boost_log").insert({
            "product_id": str(product_id),
            "seller_id": int(seller_id),
            "days": int(days),
            "kind": kind,
            "created_at": _now_iso(),
        }).execute()
    except Exception:
        logging.info("_log_boost: boost_log not available, boost not logged")


def _active_boost_count(seller_id, exclude_id=None):
    """Visible, currently boosted listings of this seller (raises on a database error)."""
    rows = _fetch_all(lambda a, b: (
        supabase.table("products").select("id,is_hidden,is_boosted,boosted_until")
        .eq("seller_id", str(seller_id)).order("id").range(a, b)
    ))
    return sum(
        1 for r in rows
        if not r.get("is_hidden") and _boost_active(r) and str(r.get("id")) != str(exclude_id)
    )


def _renew_expired_boosts(rows):
    """
    Auto-Reboost, run lazily whenever listings are read (there is no background
    job). For each product whose boost has ended and whose auto_reboost is ON and
    which is still in stock (visible), the SAME duration is applied again, as long
    as the weekly limit allows. Mutates the row dicts (boosted_until / is_boosted)
    and returns {product_id: meta} for the products it looked at. Never raises.
    """
    try:
        cands = [r for r in rows if r.get("id") is not None and (r.get("is_boosted") or r.get("boosted_until"))]
        if not cands:
            return {}
        meta = _boost_meta([r["id"] for r in cands])
        now = datetime.now(timezone.utc)
        for r in cands:
            m = meta.get(str(r["id"])) or {}
            until = _parse_ts(r.get("boosted_until"))
            if not m.get("auto_reboost") or not until or until > now:
                continue
            if r.get("is_hidden"):
                continue  # not in stock: the boost simply ends
            try:
                seller = int(r.get("seller_id"))
            except (TypeError, ValueError):
                continue
            used = _boosts_this_week(seller)
            if used is not None and used >= BOOST_MAX_PER_WEEK:
                continue
            days = m.get("boost_days") if m.get("boost_days") in BOOST_ALLOWED_DAYS else BOOST_DEFAULT_DAYS
            new_until = (now + timedelta(days=days)).isoformat()
            try:
                upd = (
                    supabase.table("products")
                    .update({"is_boosted": True, "boosted_until": new_until})
                    .eq("id", r["id"])
                    .eq("boosted_until", r.get("boosted_until"))  # compare-and-set: renew once
                    .execute()
                )
            except Exception:
                logging.warning("_renew_expired_boosts: update failed for %s", r.get("id"), exc_info=True)
                continue
            if not upd.data:
                continue
            r["is_boosted"] = True
            r["boosted_until"] = new_until
            _log_boost(r["id"], seller, days, "auto")
        return meta
    except Exception:
        logging.warning("_renew_expired_boosts: skipped", exc_info=True)
        return {}


def _attach_boost_info(products, meta):
    """Adds auto_reboost, boost_days and boost_text to each (normalized) product. Never raises."""
    for p in products:
        try:
            m = (meta or {}).get(str(p.get("id"))) or {}
            auto = bool(m.get("auto_reboost"))
            p["auto_reboost"] = auto
            p["boost_days"] = m.get("boost_days") or BOOST_DEFAULT_DAYS
            p["boost_text"] = _boost_text(_parse_ts(p.get("boosted_until")), auto) if p.get("is_boosted") else None
        except Exception:
            logging.warning("_attach_boost_info: skipped one product", exc_info=True)


def _boost_core(user, product_id, data):
    """Shared by POST /api/products/<id>/boost and the legacy POST /api/boost. No fee is charged here."""
    tid = user["telegram_id"]
    blocked = _banned_response(user)
    if blocked:
        return blocked

    pid = str(product_id or "").strip()
    if not pid:
        return jsonify({"error": "product_id required"}), 400

    raw_days = data.get("days")
    if raw_days in (None, ""):
        raw_days = data.get("duration")
    days = _boost_days_from(raw_days)
    if days is None:
        return jsonify({"error": "days must be 1, 2 or 3", "code": "INVALID_DURATION"}), 400
    auto = _as_bool(data.get("auto_reboost"))

    try:
        rows = (
            supabase.table("products").select("id,seller_id,owner_id,is_hidden,is_boosted,boosted_until")
            .eq("id", pid).limit(1).execute()
        ).data or []
    except Exception as exc:
        return _db_error(exc, "product_boost: product lookup failed")
    if not rows:
        return jsonify({"error": "Product not found", "code": "PRODUCT_NOT_FOUND"}), 404
    prod = rows[0]
    if not _owns_product(prod, tid):
        return jsonify({"error": "Forbidden"}), 403

    try:
        accepted = bool(_settings_get_row(tid).get("has_accepted_boosting_terms"))
    except Exception as exc:
        return _db_error(exc, "product_boost: terms lookup failed")
    if not accepted:
        return jsonify({
            "error": "Accept the Boosting Terms first",
            "code": "BOOST_TERMS_REQUIRED",
        }), 403

    if prod.get("is_hidden"):
        return jsonify({"error": "Make the product visible before boosting it"}), 400

    now = datetime.now(timezone.utc)
    active = _boost_active(prod)
    until_old = _parse_ts(prod.get("boosted_until"))

    # 1 hour cooldown before RE-boosting a product whose boost has just ended.
    if not active and until_old and (now - until_old) < timedelta(minutes=BOOST_COOLDOWN_MINUTES):
        wait = int(math.ceil(BOOST_COOLDOWN_MINUTES * 60 - (now - until_old).total_seconds()))
        return jsonify({
            "error": "Please wait before boosting this product again",
            "code": "BOOST_COOLDOWN",
            "retry_after": wait,
        }), 429

    # Max 5 boosts per week (fails open if boost_log is not created yet).
    used = _boosts_this_week(tid)
    if used is not None and used >= BOOST_MAX_PER_WEEK:
        return jsonify({
            "error": "Weekly boost limit reached (5 per week)",
            "code": "BOOST_LIMIT_WEEKLY",
        }), 429

    # Max 3 active boosted products (extending one that is already active does not count again).
    if not active:
        try:
            current = _active_boost_count(tid, exclude_id=prod["id"])
        except Exception as exc:
            return _db_error(exc, "product_boost: active count failed")
        if current >= BOOST_MAX_ACTIVE:
            return jsonify({
                "error": "You can have at most 3 active boosted products",
                "code": "BOOST_LIMIT_ACTIVE",
            }), 409

    # Duration: 1 / 2 / 3 days, never more than 3 days from now in total.
    running = active and until_old and until_old > now
    base = until_old if running else now
    new_until = min(base + timedelta(days=days), now + timedelta(days=BOOST_MAX_DAYS))
    if running and new_until <= until_old:
        return jsonify({
            "error": "This boost is already at the 3-day maximum",
            "code": "BOOST_MAX_DURATION",
        }), 400

    fields = {"is_boosted": True, "boosted_until": new_until.isoformat()}
    extras = {"boost_days": days}
    if auto is not None:
        extras["auto_reboost"] = auto
    saved_extras = True
    try:
        try:
            supabase.table("products").update({**fields, **extras}).eq("id", prod["id"]).execute()
        except Exception as exc:
            if not _is_schema_missing(exc):
                raise
            saved_extras = False  # boost_days / auto_reboost not migrated: boost still works
            supabase.table("products").update(fields).eq("id", prod["id"]).execute()
    except Exception as exc:
        return _db_error(exc, "product_boost: update failed")

    _log_boost(prod["id"], tid, days, "extend" if running else "boost")

    auto_now = False
    if saved_extras:
        if auto is not None:
            auto_now = auto
        else:
            auto_now = bool((_boost_meta([prod["id"]]).get(str(prod["id"])) or {}).get("auto_reboost"))

    return jsonify({
        "ok": True,
        "is_boosted": True,
        "boosted_until": new_until.isoformat(),
        "boost_days": days,
        "auto_reboost": auto_now,
        "boost_text": _boost_text(new_until, auto_now),
        "fee_per_sale_kobo": BOOST_PER_SALE_FEE_KOBO,
        "product": _fresh_product(prod["id"]),
    }), 200


# DEPRECATED: kept so older clients still work. It no longer charges anything up
# front: it now runs the same logic as POST /api/products/<id>/boost
# (N85 is taken per purchase in wallet_buy).
@app.route("/api/boost", methods=["POST"])
@require_auth
@limiter.limit("10 per minute")
def boost_product(user):
    data = request.get_json(silent=True) or {}
    return _boost_core(user, data.get("product_id"), data)


# =============================================================================
# Appeals + admin
# =============================================================================

@app.route("/api/appeal", methods=["POST"])
@require_auth
@limiter.limit("5 per hour")
def appeal_submit(user):
    tid = int(user["telegram_id"])
    data = request.get_json(silent=True) or {}
    message = str(data.get("message") or "").strip()[:1000]
    if not message:
        return jsonify({"error": "message is required"}), 400
    if not user.get("banned"):
        return jsonify({"error": "Your account is not banned", "code": "NOT_BANNED"}), 400
    if user.get("banned_permanent"):
        return jsonify({"error": "This ban is permanent", "code": "BAN_PERMANENT"}), 403
    try:
        pending = (
            supabase.table("appeals").select("id")
            .eq("user_id", tid).eq("status", "pending").limit(1).execute()
        ).data
        if pending:
            return jsonify({"error": "You already have a pending appeal", "code": "APPEAL_PENDING"}), 409
        supabase.table("appeals").insert({
            "user_id": tid,
            "message": message,
            "status": "pending",
            "created_at": _now_iso(),
        }).execute()
    except Exception as exc:
        return _db_error(exc, "appeal_submit: save failed")
    return jsonify({"ok": True}), 201


def _admin_list(table, key, default_status="pending"):
    status = (request.args.get("status") or default_status).strip().lower()
    def build():  # fresh builder each time (builders are mutable)
        q = supabase.table(table).select("*")
        return q if status == "all" else q.eq("status", status)

    try:
        try:
            rows = build().order("created_at", desc=True).limit(100).execute().data or []
        except Exception:
            rows = build().limit(100).execute().data or []
    except Exception as exc:
        return _db_error(exc, f"_admin_list: {table} lookup failed")  # missing table = 501, real failure = 500, never a fake empty list
    return jsonify({key: rows}), 200


@app.route("/api/admin/appeals", methods=["GET"])
@require_auth
@admin_only
def admin_appeals(user):
    return _admin_list("appeals", "appeals")


@app.route("/api/admin/appeals/action", methods=["POST"])
@require_auth
@admin_only
@limiter.limit("30 per minute")
def admin_appeal_action(user):
    data = request.get_json(silent=True) or {}
    appeal_id = str(data.get("appeal_id") or "").strip()
    action = str(data.get("action") or "").strip().lower()
    if not appeal_id or action not in ("unban", "permanent"):
        return jsonify({"error": "appeal_id and action (unban/permanent) are required"}), 400
    try:
        rows = supabase.table("appeals").select("*").eq("id", appeal_id).limit(1).execute().data or []
    except Exception as exc:
        return _db_error(exc, "admin_appeal_action: lookup failed")
    if not rows:
        return jsonify({"error": "Appeal not found"}), 404
    appeal = rows[0]
    if appeal.get("status") != "pending":
        return jsonify({"error": "Appeal already handled", "code": "ALREADY_HANDLED"}), 409
    try:
        if action == "unban":
            _unban_user(appeal["user_id"])
            new_status = "approved"
        else:
            _ban_user(appeal["user_id"], permanent=True)
            new_status = "rejected"
        supabase.table("appeals").update({"status": new_status}).eq("id", appeal_id).execute()
    except Exception as exc:
        return _db_error(exc, "admin_appeal_action: update failed")
    return jsonify({"ok": True, "status": new_status}), 200


@app.route("/api/admin/reports", methods=["GET"])
@require_auth
@admin_only
def admin_reports(user):
    return _admin_list("product_reports", "reports")


@app.route("/api/admin/reports/action", methods=["POST"])
@require_auth
@admin_only
@limiter.limit("60 per minute")
def admin_report_action(user):
    data = request.get_json(silent=True) or {}
    report_id = str(data.get("report_id") or "").strip()
    action = str(data.get("action") or "").strip().lower()
    if not report_id or action not in ("confirm", "dismiss"):
        return jsonify({"error": "report_id and action (confirm/dismiss) are required"}), 400
    try:
        rows = supabase.table("product_reports").select("*").eq("id", report_id).limit(1).execute().data or []
        if not rows:
            return jsonify({"error": "Report not found"}), 404
        if rows[0].get("status") != "pending":
            return jsonify({"error": "Report already handled", "code": "ALREADY_HANDLED"}), 409
        new_status = "confirmed" if action == "confirm" else "dismissed"
        supabase.table("product_reports").update({"status": new_status}).eq("id", report_id).execute()
    except Exception as exc:
        return _db_error(exc, "admin_report_action: failed")
    banned = _check_auto_ban(rows[0].get("seller_id")) if action == "confirm" else False
    return jsonify({"ok": True, "status": new_status, "banned": banned}), 200


@app.route("/api/admin/disputes", methods=["GET"])
@require_auth
@admin_only
def admin_disputes(user):
    return _admin_list("disputes", "disputes", default_status="open")


@app.route("/api/admin/disputes/resolve", methods=["POST"])
@require_auth
@admin_only
@limiter.limit("60 per minute")
def admin_dispute_resolve(user):
    """outcome=buyer -> refund buyer + counts as a CONFIRMED dispute against the seller; outcome=seller -> release."""
    data = request.get_json(silent=True) or {}
    dispute_id = str(data.get("dispute_id") or "").strip()
    outcome = str(data.get("outcome") or "").strip().lower()
    if not dispute_id or outcome not in ("buyer", "seller"):
        return jsonify({"error": "dispute_id and outcome (buyer/seller) are required"}), 400
    try:
        rows = supabase.table("disputes").select("*").eq("id", dispute_id).limit(1).execute().data or []
    except Exception as exc:
        return _db_error(exc, "admin_dispute_resolve: lookup failed")
    if not rows:
        return jsonify({"error": "Dispute not found"}), 404
    dispute = rows[0]
    if dispute.get("status") != "open":
        return jsonify({"error": "Dispute already resolved", "code": "ALREADY_HANDLED"}), 409

    try:
        if outcome == "buyer":
            moved = _refund_escrow(dispute["order_id"], from_statuses=("disputed",))
        else:
            moved = _release_escrow(dispute["order_id"], from_statuses=("disputed",))
    except Exception:
        return jsonify({"error": "Could not move the funds. Please try again."}), 500
    if not moved:
        return jsonify({"error": "Order is no longer disputed", "code": "ORDER_NOT_DISPUTED"}), 409

    new_status = "confirmed" if outcome == "buyer" else "dismissed"
    try:
        supabase.table("disputes").update({"status": new_status}).eq("id", dispute_id).execute()
    except Exception:
        logging.exception("admin_dispute_resolve: funds moved but dispute status update failed for %s", dispute_id)
    banned = _check_auto_ban(dispute.get("seller_id")) if outcome == "buyer" else False
    return jsonify({"ok": True, "status": new_status, "banned": banned}), 200


ADMIN_USER_COLUMNS = "telegram_id,first_name,last_name,username,balance_kobo,banned,banned_permanent,deleted_at,created_at"


@app.route("/api/admin/users", methods=["GET"])
@require_auth
@admin_only
def admin_users(user):
    status = (request.args.get("status") or "all").strip().lower()
    # Strip everything that could alter the PostgREST filter string (commas, parentheses, wildcards...).
    term = re.sub(r"[^\w .-]", "", (request.args.get("search") or "").strip().lstrip("@"))[:50].strip()

    # (columns, order column): degrade gracefully if banned / created_at are not migrated.
    variants = [
        (ADMIN_USER_COLUMNS, "created_at"),
        (ADMIN_USER_COLUMNS.replace(",created_at", ""), "telegram_id"),
        ("telegram_id,first_name,last_name,username,balance_kobo,deleted_at", "telegram_id"),
    ]
    # "active" is filtered in Python (banned may be NULL on old rows), so fetch a wider window.
    window = 300 if status == "active" else 100

    rows, ok_query = [], False
    for cols, order_col in variants:
        try:
            q = supabase.table("users").select(cols)
            if status == "banned":
                q = q.eq("banned", True)
            if term:
                parts = [f"first_name.ilike.*{term}*", f"username.ilike.*{term}*"]
                if term.isdigit():
                    parts.append(f"telegram_id.eq.{term}")
                q = q.or_(",".join(parts))
            rows = q.order(order_col, desc=True).limit(window).execute().data or []
            ok_query = True
            break
        except Exception:
            logging.warning("admin_users: query variant failed (%s)", cols, exc_info=True)
    if not ok_query:
        return jsonify({"users": []}), 200

    if status == "active":
        rows = [r for r in rows if not r.get("banned") and not r.get("deleted_at")]
    return jsonify({"users": rows[:100]}), 200


@app.route("/api/admin/orders", methods=["GET"])
@require_auth
@admin_only
def admin_orders(user):
    status = (request.args.get("status") or "all").strip().lower()
    allowed = {"held", "released", "disputed", "refunded"}

    def build():  # fresh builder each time (builders are mutable)
        q = supabase.table("escrow_orders").select("*")
        return q.eq("status", status) if status in allowed else q

    try:
        try:
            orders = build().order("created_at", desc=True).limit(100).execute().data or []
        except Exception:
            orders = build().limit(100).execute().data or []
    except Exception:
        logging.exception("admin_orders: lookup failed")
        return jsonify({"orders": []}), 200

    ids = list({o.get("product_id") for o in orders if o.get("product_id") is not None})
    names = {}
    if ids:
        try:
            pr = supabase.table("products").select("id,name,title").in_("id", ids).execute()
            for p in pr.data or []:
                names[str(p["id"])] = p.get("name") or p.get("title")
        except Exception:
            logging.warning("admin_orders: product names unavailable", exc_info=True)
    for o in orders:
        o["product_name"] = names.get(str(o.get("product_id")))
    return jsonify({"orders": orders}), 200


@app.route("/api/admin/webhook-logs", methods=["GET"])
@require_auth
@admin_only
def admin_webhook_logs(user):
    try:
        rows = supabase.table("webhook_logs").select("*").order("created_at", desc=True).limit(50).execute().data or []
    except Exception as exc:
        if _is_schema_missing(exc):
            return jsonify({"logs": []}), 200
        logging.exception("admin_webhook_logs: lookup failed")
        return jsonify({"logs": []}), 200
    shaped = []
    for r in rows:  # adds amount_kobo + error_message; a bad row is passed through unchanged
        try:
            shaped.append(_shape_webhook_log(r))
        except Exception:
            logging.warning("admin_webhook_logs: could not shape one log row", exc_info=True)
            shaped.append(r)
    return jsonify({"logs": shaped}), 200


# =============================================================================
# Support tickets (additive — Prompt 1)
# =============================================================================

@app.route("/api/support", methods=["POST"])
@require_auth
@limiter.limit("10 per hour")
def support_create(user):
    tid = int(user["telegram_id"])
    data = request.get_json(silent=True) or {}
    message = str(data.get("message") or "").strip()[:SUPPORT_MESSAGE_MAX]
    if not message:
        return jsonify({"error": "message is required"}), 400

    order_id = str(data.get("order_id") or "").strip() or None
    if order_id:
        order = _escrow_get(order_id)
        if not order:
            return jsonify({"error": "Order not found"}), 404
        if tid not in (int(order.get("buyer_id") or 0), int(order.get("seller_id") or 0)):
            return jsonify({"error": "Forbidden"}), 403
        order_id = str(order.get("id"))

    try:
        ticket = _create_support_ticket(tid, message, order_id)
    except Exception as exc:
        return _db_error(exc, "support_create: save failed")  # missing table/column -> 501
    return jsonify({"ok": True, "ticket": ticket}), 201


@app.route("/api/support/attachment", methods=["POST"])
@require_auth
@limiter.limit("10 per hour")
def support_attachment(user):
    """Picture for Support Chat (JPG / PNG / WEBP, 5 MB). Saved as a normal ticket whose message is '[img]<url>'."""
    tid = int(user["telegram_id"])
    f = request.files.get("image")
    if not f or not f.filename:
        return jsonify({"error": "image is required"}), 400
    if not _allowed_file(f.filename, ALLOWED_COVER_EXT):
        return jsonify({"error": "Picture must be JPG, PNG or WEBP"}), 400
    blob = f.read(MAX_COVER_BYTES + 1)
    if not blob:
        return jsonify({"error": "Picture is empty"}), 400
    if len(blob) > MAX_COVER_BYTES:
        return jsonify({"error": "Picture must be 5MB or less"}), 400
    ext, content_type = _sniff_image(blob)
    if not ext:
        return jsonify({"error": "File is not a valid JPG, PNG or WEBP image"}), 400
    try:      # re-encode: drops EXIF (GPS) data and anything hidden in the file; skipped only if Pillow is absent
        from PIL import Image
        im = Image.open(io.BytesIO(blob))
        im.load()
        buf = io.BytesIO()
        if ext == "png":
            im.save(buf, "PNG")
        elif ext == "webp":
            im.save(buf, "WEBP", quality=88)
        else:
            im.convert("RGB").save(buf, "JPEG", quality=88)
        blob = buf.getvalue()
    except ImportError:
        pass
    except Exception:
        return jsonify({"error": "File is not a valid image"}), 400
    try:
        path = f"support/{tid}/{uuid.uuid4().hex}.{ext}"
        supabase.storage.from_(COVER_BUCKET).upload(path=path, file=blob, file_options={"content-type": content_type})
        url = supabase.storage.from_(COVER_BUCKET).get_public_url(path)
    except Exception:
        logging.exception("support_attachment: upload failed for user %s", tid)
        return jsonify({"error": "Picture upload failed"}), 500
    try:
        ticket = _create_support_ticket(tid, "[img]" + str(url))
    except Exception as exc:
        return _db_error(exc, "support_attachment: save failed")
    return jsonify({"ok": True, "ticket": ticket}), 201


@app.route("/api/support", methods=["GET"])
@require_auth
def support_list(user):
    tid = int(user["telegram_id"])

    def mine():  # fresh builder each time (builders are mutable)
        return supabase.table("support_tickets").select("*").eq("user_id", tid)

    try:
        try:
            rows = mine().order("created_at", desc=True).limit(100).execute().data or []
        except Exception:
            rows = mine().limit(100).execute().data or []
    except Exception as exc:
        return _db_error(exc, "support_list: lookup failed")  # missing table -> 501
    _attach_support_replies(rows)  # reply / admin_reply / response / replies
    return jsonify({"tickets": rows}), 200


# ---- admin: support inbox + analytics (the routes the frontend already calls) ----

@app.route("/api/admin/support", methods=["GET"])
@require_auth
@admin_only
def admin_support_list(user):
    def build():  # fresh builder each time (builders are mutable)
        return supabase.table("support_tickets").select("*")

    try:
        try:
            rows = build().order("created_at", desc=True).limit(200).execute().data or []
        except Exception:
            rows = build().limit(200).execute().data or []
    except Exception as exc:
        return _db_error(exc, "admin_support_list: lookup failed")  # missing table -> 501

    try:  # the admin opening the inbox = delivered
        supabase.table("support_tickets").update({"status": "delivered"}).in_("status", ["sent", "pending"]).execute()
        for r in rows:
            if r.get("status") in ("sent", "pending"):
                r["status"] = "delivered"
    except Exception:
        logging.warning("admin_support_list: could not mark delivered", exc_info=True)

    prof = {}
    ids = list({int(r["user_id"]) for r in rows if r.get("user_id") is not None})
    for chunk in _in_chunks(ids, 100):
        try:
            for u in (
                supabase.table("users").select("telegram_id,first_name,username")
                .in_("telegram_id", chunk).execute()
            ).data or []:
                prof[int(u["telegram_id"])] = u
        except Exception:
            logging.warning("admin_support_list: names unavailable", exc_info=True)

    _attach_support_replies(rows)
    out = []
    for r in rows:
        try:
            uid = int(r.get("user_id"))
            u = prof.get(uid, {})
            reply = r.get("admin_reply")
            resolved = str(r.get("status") or "").lower() in ("resolved", "closed")
            msgs = [{"role": "user", "text": r.get("message"), "created_at": r.get("created_at")}]
            if reply:
                msgs.append({"role": "staff", "text": reply, "created_at": r.get("replied_at")})
            r.update({
                "telegram_id": uid,
                "username": u.get("username") or "",
                "first_name": u.get("first_name") or "",
                "last_message": reply or r.get("message"),
                "unread_count": 0 if (reply or resolved) else 1,
                "messages": msgs,
            })
        except Exception:
            logging.warning("admin_support_list: could not shape one ticket", exc_info=True)
        out.append(r)
    return jsonify({"tickets": out}), 200


@app.route("/api/admin/support/reply", methods=["POST"])
@require_auth
@admin_only
@limiter.limit("60 per minute")
def admin_support_reply(user):
    data = request.get_json(silent=True) or {}
    ticket_id = str(data.get("ticket_id") or "").strip()
    message = str(data.get("message") or "").strip()[:SUPPORT_MESSAGE_MAX]
    if not ticket_id or not message:
        return jsonify({"error": "ticket_id and message are required"}), 400
    try:
        rows = supabase.table("support_tickets").select("*").eq("id", ticket_id).limit(1).execute().data or []
    except Exception as exc:
        return _db_error(exc, "admin_support_reply: lookup failed")
    if not rows:
        return jsonify({"error": "Ticket not found"}), 404
    t = rows[0]
    prev = str(t.get("admin_reply") or "").strip()
    combined = (prev + "\n\n" + message) if prev else message
    try:
        (
            supabase.table("support_tickets")
            .update({"admin_reply": combined[:4000], "replied_at": _now_iso(), "status": "answered"})
            .eq("id", t["id"]).execute()
        )
    except Exception as exc:
        return _db_error(exc, "admin_support_reply: save failed")  # admin_reply column missing -> 501
    _async(_tg_send, t.get("user_id"), "PayLock Support replied:\n\n" + message)
    return jsonify({"ok": True, "status": "answered"}), 200


@app.route("/api/admin/support/resolve", methods=["POST"])
@require_auth
@admin_only
@limiter.limit("60 per minute")
def admin_support_resolve(user):
    data = request.get_json(silent=True) or {}
    ticket_id = str(data.get("ticket_id") or "").strip()
    if not ticket_id:
        return jsonify({"error": "ticket_id is required"}), 400
    try:
        upd = supabase.table("support_tickets").update({"status": "resolved"}).eq("id", ticket_id).execute()
    except Exception as exc:
        return _db_error(exc, "admin_support_resolve: failed")
    if not upd.data:
        return jsonify({"error": "Ticket not found"}), 404
    return jsonify({"ok": True, "status": "resolved"}), 200


@app.route("/api/admin/analytics", methods=["GET"])
@require_auth
@admin_only
def admin_analytics(user):
    s = _admin_stats()
    out = {
        "total_users": s["users"],
        "orders_today": s["orders_today"],
        "volume_today_kobo": s["volume_today_kobo"],
        "open_disputes": s["open_disputes"],
        "pending_reports": s["reports"],
        "pending_appeals": s["appeals"],
    }
    try:
        out["active_products"] = _count_rows("products", "id", is_hidden=False)
    except Exception:
        logging.warning("admin_analytics: products unavailable", exc_info=True)
    try:
        rel = _fetch_all(lambda a, b: (
            supabase.table("escrow_orders").select("id,platform_fee_kobo")
            .eq("status", "released").order("id").range(a, b)
        ))
        out["released_orders"] = len(rel)
        out["platform_fees_kobo"] = sum(int(r.get("platform_fee_kobo") or 0) for r in rel)
    except Exception:
        logging.warning("admin_analytics: orders unavailable", exc_info=True)
    try:
        out["open_tickets"] = int(
            supabase.table("support_tickets").select("id", count="exact").neq("status", "resolved").execute().count or 0
        )
    except Exception:
        logging.warning("admin_analytics: tickets unavailable", exc_info=True)
    return jsonify({"analytics": out}), 200


# =============================================================================
# Seller <-> buyer chat (additive — Prompt 5)
# =============================================================================

def _chat_order_for(user, order_id):
    """Returns (order, error_response). Only the order's buyer or seller may pass."""
    order_id = str(order_id or "").strip()
    if not order_id:
        return None, (jsonify({"error": "order_id required"}), 400)
    order = _escrow_get(order_id)
    if not order:
        return None, (jsonify({"error": "Order not found"}), 404)
    tid = int(user["telegram_id"])
    if tid not in (int(order.get("buyer_id") or 0), int(order.get("seller_id") or 0)):
        return None, (jsonify({"error": "Forbidden"}), 403)
    return order, None


@app.route("/api/chat/send", methods=["POST"])
@require_auth
@limiter.limit("30 per minute")
def chat_send(user):
    data = request.get_json(silent=True) or {}
    order, err = _chat_order_for(user, data.get("order_id"))
    if err:
        return err
    text = str(data.get("text") or "").strip()
    if not text:
        return jsonify({"error": "text is required"}), 400
    if len(text) > CHAT_TEXT_MAX:
        return jsonify({"error": f"text must be {CHAT_TEXT_MAX} characters or less"}), 400
    if text.startswith("[img]"):   # pictures only come from /api/chat/image (no hot-linking arbitrary URLs)
        return jsonify({"error": "Use the picture button to send a picture"}), 400

    client_id = re.sub(r"[^A-Za-z0-9_-]", "", str(data.get("client_id") or ""))[:64] or None
    payload = {
        "order_id": str(order.get("id")),
        "sender_id": int(user["telegram_id"]),
        "text": text,
        "created_at": _now_iso(),
    }
    if client_id:
        try:  # same client_id twice (the app's 5s retry) = same message, never a second row
            dup = (
                supabase.table("chat_messages").select("*")
                .eq("order_id", payload["order_id"]).eq("client_id", client_id).limit(1).execute()
            ).data or []
            if dup:
                return jsonify({"ok": True, "message": dup[0], "duplicate": True}), 200
            payload["client_id"] = client_id
        except Exception:
            pass  # chat_messages.client_id not migrated: send without it
    try:
        try:
            rows = supabase.table("chat_messages").insert(payload).execute().data or []
        except Exception as exc:
            if "client_id" not in payload or not _is_schema_missing(exc):
                raise
            payload.pop("client_id", None)
            rows = supabase.table("chat_messages").insert(payload).execute().data or []
    except Exception as exc:
        if "duplicate" in str(exc).lower() or "23505" in str(exc):
            return jsonify({"ok": True, "duplicate": True}), 200
        return _db_error(exc, "chat_send: save failed")  # missing table -> 501
    _async(_notify_chat_recipient, order, int(user["telegram_id"]), text)  # real delivery to the other party
    return jsonify({"ok": True, "message": rows[0] if rows else {"text": text}}), 201


@app.route("/api/chat/<order_id>", methods=["GET"])
@require_auth
def chat_list(user, order_id):
    order, err = _chat_order_for(user, order_id)
    if err:
        return err
    tid = int(user["telegram_id"])

    def build():  # fresh builder each time (builders are mutable)
        return supabase.table("chat_messages").select("*").eq("order_id", str(order.get("id")))

    try:
        try:
            rows = build().order("created_at", desc=False).limit(200).execute().data or []
        except Exception:
            rows = build().limit(200).execute().data or []
    except Exception as exc:
        return _db_error(exc, "chat_list: lookup failed")  # missing table -> 501

    other_read = None  # when the OTHER party last read this chat (read BEFORE we mark our own read)
    try:
        other_id = int(order.get("seller_id") if str(tid) == str(order.get("buyer_id")) else order.get("buyer_id"))
        rr = (
            supabase.table("chat_reads").select("last_read_at")
            .eq("order_id", str(order.get("id"))).eq("user_id", other_id).limit(1).execute()
        ).data or []
        other_read = _parse_ts(rr[0].get("last_read_at")) if rr else None
    except Exception:
        other_read = None
    for r in rows:
        r["is_mine"] = str(r.get("sender_id")) == str(tid)
        r["sender_role"] = "buyer" if str(r.get("sender_id")) == str(order.get("buyer_id")) else "seller"
        if r["is_mine"]:  # saved = 'sent' (single tick); read by the other party = 'read'
            sent = _parse_ts(r.get("created_at"))
            r["status"] = "read" if (other_read and sent and other_read >= sent) else "sent"
    _chat_mark_read(order.get("id"), tid)  # opening the chat marks it read (never raises)
    return jsonify({"messages": rows}), 200


@app.route("/api/chat/image", methods=["POST"])
@require_auth
@limiter.limit("10 per minute")
def chat_send_image(user):
    """Picture for the buyer <-> seller chat (JPG / PNG / WEBP, 5 MB). Saved as a normal chat message: '[img]<url>'."""
    order, err = _chat_order_for(user, request.form.get("order_id"))
    if err:
        return err
    tid = int(user["telegram_id"])
    f = request.files.get("image")
    if not f or not f.filename:
        return jsonify({"error": "image is required"}), 400
    if not _allowed_file(f.filename, ALLOWED_COVER_EXT):
        return jsonify({"error": "Picture must be JPG, PNG or WEBP"}), 400
    blob = f.read(MAX_COVER_BYTES + 1)
    if not blob:
        return jsonify({"error": "Picture is empty"}), 400
    if len(blob) > MAX_COVER_BYTES:
        return jsonify({"error": "Picture must be 5MB or less"}), 400
    ext, content_type = _sniff_image(blob)
    if not ext:
        return jsonify({"error": "File is not a valid JPG, PNG or WEBP image"}), 400
    try:      # re-encode: drops EXIF (GPS) metadata and anything hidden in the file; skipped only if Pillow is absent
        from PIL import Image
        im = Image.open(io.BytesIO(blob))
        im.load()
        buf = io.BytesIO()
        if ext == "png":
            im.save(buf, "PNG")
        elif ext == "webp":
            im.save(buf, "WEBP", quality=88)
        else:
            im.convert("RGB").save(buf, "JPEG", quality=88)
        blob = buf.getvalue()
    except ImportError:
        pass
    except Exception:
        return jsonify({"error": "File is not a valid image"}), 400

    try:
        path = f"chat/{order.get('id')}/{uuid.uuid4().hex}.{ext}"
        supabase.storage.from_(COVER_BUCKET).upload(path=path, file=blob, file_options={"content-type": content_type})
        url = supabase.storage.from_(COVER_BUCKET).get_public_url(path)
    except Exception:
        logging.exception("chat_send_image: upload failed for order %s", order.get("id"))
        return jsonify({"error": "Picture upload failed"}), 500

    payload = {"order_id": str(order.get("id")), "sender_id": tid, "text": "[img]" + str(url), "created_at": _now_iso()}
    try:
        rows = supabase.table("chat_messages").insert(payload).execute().data or []
    except Exception as exc:
        return _db_error(exc, "chat_send_image: save failed")
    _async(_notify_chat_recipient, order, tid, "Sent you a picture")
    return jsonify({"ok": True, "message": rows[0] if rows else {"text": payload["text"]}}), 201


# =============================================================================
# Referrals (additive — Prompt 2)
# =============================================================================

def _in_chunks(items, size=100):
    for i in range(0, len(items), size):
        yield items[i:i + size]


@app.route("/api/referrals/mine", methods=["GET"])
@require_auth
def referrals_mine(user):
    tid = int(user["telegram_id"])

    # Pay any of this referrer's commissions whose earlier credit failed. Never breaks mine.
    try:
        _retry_pending_commissions(referrer_id=tid)
    except Exception:
        logging.warning("referrals_mine: commission retry skipped", exc_info=True)

    try:
        refs = _fetch_all(lambda a, b: (
            supabase.table("referrals").select("*").eq("referrer_id", tid).order("referred_id").range(a, b)
        ))
    except Exception as exc:
        return _db_error(exc, "referrals_mine: lookup failed")  # missing table -> 501

    referred_ids = [int(r["referred_id"]) for r in refs if r.get("referred_id") is not None]

    # Commission rows are the source of truth; referrals.* columns are the fallback.
    comm_by_user, comm_ok = {}, False
    try:
        crows = _fetch_all(lambda a, b: (
            supabase.table("referral_commissions").select("referred_id,commission_kobo,status")
            .eq("referrer_id", tid).order("order_id").range(a, b)
        ))
        for c in crows:
            if c.get("status") != "paid":
                continue  # pending / failed are not earned yet; the retry pays them
            slot = comm_by_user.setdefault(int(c["referred_id"]), {"count": 0, "kobo": 0})
            slot["count"] += 1
            slot["kobo"] += int(c.get("commission_kobo") or 0)
        comm_ok = True
    except Exception:
        logging.warning("referrals_mine: referral_commissions unavailable", exc_info=True)

    shown = referred_ids[:100]
    sales, names = {}, {}
    for chunk in _in_chunks(shown):
        try:
            orders = (
                supabase.table("escrow_orders").select("seller_id")
                .in_("seller_id", chunk).eq("status", "released").limit(5000).execute()
            ).data or []
            for o in orders:  # sales AS SELLER only; the referred user's purchases do not count
                sales[int(o["seller_id"])] = sales.get(int(o["seller_id"]), 0) + 1
        except Exception:
            logging.warning("referrals_mine: sales counts unavailable", exc_info=True)
        try:
            for u in (
                supabase.table("users").select("telegram_id,first_name,username")
                .in_("telegram_id", chunk).execute()
            ).data or []:
                names[int(u["telegram_id"])] = u.get("first_name") or u.get("username") or "User"
        except Exception:
            logging.warning("referrals_mine: names unavailable", exc_info=True)

    referred, total_count, total_kobo = [], 0, 0
    for r in refs:
        rid = int(r["referred_id"])
        if comm_ok:
            cnt = comm_by_user.get(rid, {}).get("count", 0)
            kobo = comm_by_user.get(rid, {}).get("kobo", 0)
        else:
            cnt = int(r.get("commission_count") or 0)
            kobo = int(r.get("total_commission_kobo") or 0)
        total_count += cnt
        total_kobo += kobo
        if rid in shown:
            referred.append({
                "referred_id": rid,
                "name": names.get(rid, "User"),
                "sales_count": sales.get(rid, 0),
                "commission_count": cnt,
                "commission_progress": f"{min(cnt, REFERRAL_MAX_SALES)} / {REFERRAL_MAX_SALES}",
                "total_commission_kobo": kobo,
            })

    return jsonify({
        "referral_count": len(refs),
        "commission_count": total_count,
        "total_commission_kobo": total_kobo,
        "pending_commission_kobo": _pending_commission_kobo(tid),
        "max_sales_per_referred": REFERRAL_MAX_SALES,
        "referred": referred,
    }), 200


# =============================================================================
# Part 1 (additive): settings, profile photo, passcode sync, sessions,
# deactivate, listing terms
# =============================================================================

SETTINGS_BOOL_KEYS = (
    "auto_reply_on", "auto_close", "notify_order", "notify_message",
    "notify_dispute", "passcode_on",
)
SETTINGS_DEFAULTS = {
    "display_name": None,
    "phone": None,
    "backup_email": None,
    "bot_message_mode": None,
    "bot_custom_message": None,
    "auto_reply_on": False,
    "auto_reply_text": None,
    "auto_close": False,
    "notify_order": True,
    "notify_message": True,
    "notify_dispute": True,
    "chat_expiry_days": None,
    "has_accepted_listing_terms": False,
    "has_accepted_boosting_terms": False,
    "has_consented": False,
    "theme_mode": None,
    "passcode_on": False,
    "photo_url": None,
}
# (the old client passcode lock ladder was removed: the ONE PIN uses users.pin_* with PIN_FAIL_LIMIT / PIN_LOCK_MINUTES)


def _as_bool(value):
    """True / False for bool-like input, None when it is not a recognisable boolean."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        v = value.strip().lower()
        if v in ("true", "1", "yes", "on"):
            return True
        if v in ("false", "0", "no", "off"):
            return False
    return None


def _settings_get_row(telegram_id):
    """The user's user_settings row, or {} if none yet. Raises if the table is missing."""
    rows = (
        supabase.table("user_settings").select("*")
        .eq("telegram_id", int(telegram_id)).limit(1).execute()
    ).data or []
    return rows[0] if rows else {}


def _settings_upsert(telegram_id, fields):
    payload = dict(fields)
    payload["telegram_id"] = int(telegram_id)
    payload["updated_at"] = _now_iso()
    supabase.table("user_settings").upsert(payload, on_conflict="telegram_id").execute()


def _settings_public(row):
    """Only the contract keys (never any PIN / session fields), defaults filled in."""
    out = {}
    for key, default in SETTINGS_DEFAULTS.items():
        value = row.get(key)
        out[key] = default if value is None else value
    return out


def _settings_response(row, status=200):
    pub = _settings_public(row)
    body = {"ok": True, "settings": pub}
    body.update(pub)  # flat keys too, so either response shape works
    return jsonify(body), status


def _auth_extra_fields(user):
    """Extra keys for /api/auth/validate. Never raises; falls back to safe defaults."""
    extra = {
        "is_admin": _is_admin(user),
        "has_consented": bool(user.get("has_consented")),
        "has_accepted_listing_terms": False,
        "has_accepted_boosting_terms": False,
    }
    try:
        rows = (
            supabase.table("user_settings")
            .select("has_consented,has_accepted_listing_terms,has_accepted_boosting_terms")
            .eq("telegram_id", int(user["telegram_id"])).limit(1).execute()
        ).data or []
        if rows:
            extra["has_consented"] = extra["has_consented"] or bool(rows[0].get("has_consented"))
            extra["has_accepted_listing_terms"] = bool(rows[0].get("has_accepted_listing_terms"))
            extra["has_accepted_boosting_terms"] = bool(rows[0].get("has_accepted_boosting_terms"))
    except Exception:
        logging.warning("_auth_extra_fields: user_settings unavailable, using defaults", exc_info=True)
    return extra


def _clean_settings(data):
    """Validates the posted settings. Returns (fields, None) or (None, error_message)."""
    fields = {}

    if "display_name" in data:
        v = re.sub(r"[\x00-\x1f\x7f]", "", str(data.get("display_name") or "")).strip()
        if len(v) > 50:
            return None, "display_name must be 50 characters or less"
        fields["display_name"] = v or None

    if "phone" in data:
        v = str(data.get("phone") or "").strip()
        if v and not re.fullmatch(r"\+?[0-9][0-9 \-]{5,18}", v):
            return None, "Invalid phone number"
        fields["phone"] = v or None

    if "backup_email" in data:
        v = str(data.get("backup_email") or "").strip().lower()
        if v and (len(v) > 120 or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", v)):
            return None, "Invalid backup email"
        fields["backup_email"] = v or None

    if "bot_message_mode" in data:
        v = str(data.get("bot_message_mode") or "").strip()
        if v and not re.fullmatch(r"[A-Za-z0-9_\-]{1,30}", v):
            return None, "Invalid bot_message_mode"
        fields["bot_message_mode"] = v or None

    if "theme_mode" in data:
        v = str(data.get("theme_mode") or "").strip().lower()
        if v and not re.fullmatch(r"[a-z_\-]{1,20}", v):
            return None, "Invalid theme_mode"
        fields["theme_mode"] = v or None

    for key in ("bot_custom_message", "auto_reply_text"):
        if key in data:
            v = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", str(data.get(key) or "")).strip()
            if len(v) > 500:
                return None, f"{key} must be 500 characters or less"
            fields[key] = v or None

    for key in SETTINGS_BOOL_KEYS:
        if key in data:
            b = _as_bool(data.get(key))
            if b is None:
                return None, f"{key} must be true or false"
            fields[key] = b

    if "chat_expiry_days" in data:
        raw = data.get("chat_expiry_days")
        if raw in (None, ""):
            fields["chat_expiry_days"] = None
        else:
            try:
                days = int(raw)
            except (TypeError, ValueError):
                return None, "chat_expiry_days must be a whole number"
            if days < 0 or days > 365:
                return None, "chat_expiry_days must be between 0 and 365"
            fields["chat_expiry_days"] = days

    # Acceptance / consent flags are ONE-WAY: true is saved, false is ignored,
    # so a stray POST can never reset a user's accepted terms.
    for key in ("has_accepted_listing_terms", "has_accepted_boosting_terms", "has_consented"):
        if key in data and _as_bool(data.get(key)) is True:
            fields[key] = True

    # Legacy cleanup only: the old client passcode hash can be CLEARED, never written.
    if "passcode_hash" in data:
        fields["passcode_hash"] = None

    return fields, None


def _session_revoked(user, init_data):
    """
    True if this initData was issued before the user's last 'log out all devices'.
    Fails OPEN (False) on any error so a database hiccup can never lock everyone out.
    Called from require_auth.
    """
    try:
        auth_date = int(dict(parse_qsl(init_data, keep_blank_values=True)).get("auth_date") or 0)
        rows = (
            supabase.table("user_settings").select("sessions_revoked_at")
            .eq("telegram_id", int(user["telegram_id"])).limit(1).execute()
        ).data or []
        revoked = _parse_ts(rows[0].get("sessions_revoked_at")) if rows else None
        return bool(revoked and auth_date and auth_date < revoked.timestamp())
    except Exception:
        return False


def _sniff_image(blob):
    """(ext, content_type) from the file's real bytes, or (None, None)."""
    if blob[:3] == b"\xff\xd8\xff":
        return "jpg", "image/jpeg"
    if blob[:8] == b"\x89PNG\r\n\x1a\n":
        return "png", "image/png"
    if blob[:4] == b"RIFF" and blob[8:12] == b"WEBP":
        return "webp", "image/webp"
    return None, None


# ---- /api/settings -----------------------------------------------------------

@app.route("/api/settings", methods=["GET"])
@require_auth
def settings_get(user):
    try:
        row = _settings_get_row(user["telegram_id"])
    except Exception as exc:
        return _db_error(exc, "settings_get: lookup failed")
    return _settings_response(row)


@app.route("/api/settings", methods=["POST"])
@require_auth
@limiter.limit("30 per minute")
def settings_save(user):
    tid = int(user["telegram_id"])
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "JSON body required"}), 400

    fields, err = _clean_settings(data)
    if err:
        return jsonify({"error": err}), 400
    if not fields:
        return jsonify({"error": "No valid settings provided"}), 400

    try:
        row = _settings_get_row(tid)
        _settings_upsert(tid, fields)
    except Exception as exc:
        return _db_error(exc, "settings_save: save failed")

    merged = dict(row)
    merged.update(fields)
    return _settings_response(merged)


# ---- /api/listing/accept-terms -----------------------------------------------

@app.route("/api/listing/accept-terms", methods=["POST"])
@require_auth
@limiter.limit("20 per minute")
def listing_accept_terms(user):
    try:
        _settings_upsert(user["telegram_id"], {"has_accepted_listing_terms": True})
    except Exception as exc:
        return _db_error(exc, "listing_accept_terms: save failed")
    return jsonify({"ok": True, "has_accepted_listing_terms": True}), 200


# ---- /api/profile/photo ------------------------------------------------------

@app.route("/api/profile/photo", methods=["POST"])
@require_auth
@limiter.limit("10 per minute")
def profile_photo(user):
    tid = int(user["telegram_id"])
    f = request.files.get("photo")
    if not f or not f.filename:
        return jsonify({"error": "photo is required"}), 400
    if not _allowed_file(f.filename, ALLOWED_COVER_EXT):
        return jsonify({"error": "Photo must be JPG, PNG or WEBP"}), 400

    blob = f.read(MAX_COVER_BYTES + 1)
    if not blob:
        return jsonify({"error": "Photo is empty"}), 400
    if len(blob) > MAX_COVER_BYTES:
        return jsonify({"error": "Photo must be 5MB or less"}), 400
    ext, content_type = _sniff_image(blob)
    if not ext:
        return jsonify({"error": "File is not a valid JPG, PNG or WEBP image"}), 400

    try:
        path = f"profiles/{tid}/{uuid.uuid4().hex}.{ext}"
        supabase.storage.from_(COVER_BUCKET).upload(
            path=path, file=blob, file_options={"content-type": content_type},
        )
        url = supabase.storage.from_(COVER_BUCKET).get_public_url(path)
    except Exception:
        logging.exception("profile_photo: upload failed for telegram_id=%s", tid)
        return jsonify({"error": "Photo upload failed"}), 500

    try:
        _settings_upsert(tid, {"photo_url": url})
    except Exception as exc:
        return _db_error(exc, "profile_photo: could not save photo_url")
    return jsonify({"ok": True, "photo_url": url}), 200


# ---- /api/sessions/logout-all ------------------------------------------------

@app.route("/api/sessions/logout-all", methods=["POST"])
@require_auth
@limiter.limit("5 per minute")
def sessions_logout_all(user):
    gate = _require_pin_if_set(user["telegram_id"], request.get_json(silent=True) or {})
    if gate is not None:
        return gate
    revoked_at = _now_iso()
    try:
        _settings_upsert(user["telegram_id"], {"sessions_revoked_at": revoked_at})
    except Exception as exc:
        return _db_error(exc, "sessions_logout_all: save failed")
    return jsonify({"ok": True, "revoked_at": revoked_at}), 200


# ---- /api/account/deactivate (reversible; NOT the GDPR delete) ---------------

@app.route("/api/account/deactivate", methods=["POST"])
@require_auth
@limiter.limit("3 per hour")
def account_deactivate(user):
    """
    Takes the seller's store offline. Only products that are CURRENTLY visible are
    changed; products the seller had already hidden are left exactly as they are.
    The ids this call hides are saved in user_settings.deactivated_product_ids.
    Wallet, escrow orders, withdrawals and login are untouched; no money moves.
    """
    tid = int(user["telegram_id"])
    gate = _require_pin_if_set(tid, request.get_json(silent=True) or {})
    if gate is not None:
        return gate
    try:
        row = _settings_get_row(tid)
    except Exception as exc:
        return _db_error(exc, "account_deactivate: settings lookup failed")

    def visible_ids(col):
        try:
            rows = supabase.table("products").select("id,is_hidden,visible").eq(col, str(tid)).execute().data or []
        except Exception as exc:
            if not _is_schema_missing(exc):
                raise
            rows = supabase.table("products").select("id,is_hidden").eq(col, str(tid)).execute().data or []
        return [str(r["id"]) for r in rows if not r.get("is_hidden") and r.get("visible") is not False]

    try:
        ids = list(dict.fromkeys(visible_ids("seller_id") + visible_ids("owner_id")))
    except Exception:
        logging.exception("account_deactivate: product lookup failed for telegram_id=%s", tid)
        return jsonify({"error": "Could not deactivate. Please try again."}), 500

    previous = row.get("deactivated_product_ids") if row.get("deactivated_at") else []
    previous = [str(x) for x in previous] if isinstance(previous, list) else []
    saved = list(dict.fromkeys(previous + ids))

    # Save the record BEFORE hiding, so the list is never lost if hiding fails midway.
    try:
        _settings_upsert(tid, {"deactivated_at": _now_iso(), "deactivated_product_ids": saved})
    except Exception as exc:
        return _db_error(exc, "account_deactivate: save failed")

    try:
        for chunk in _in_chunks(ids, 100):
            try:
                supabase.table("products").update({"visible": False, "is_hidden": True}).in_("id", chunk).execute()
            except Exception as exc:
                if not _is_schema_missing(exc):
                    raise
                supabase.table("products").update({"is_hidden": True}).in_("id", chunk).execute()
    except Exception:
        logging.exception("account_deactivate: hiding products failed for telegram_id=%s", tid)
        return jsonify({"error": "Could not deactivate. Please try again."}), 500
    return jsonify({"ok": True, "deactivated": True, "hidden_count": len(ids)}), 200


# =============================================================================
# Part 2 (additive): product visibility / boost / delete, leaderboard, network,
# analytics series, product views+clicks, chat unread summary
# =============================================================================

# ---- helpers -----------------------------------------------------------------

def _attach_event_counts(products):
    """Adds views / clicks to each product dict. Never raises; falls back to 0."""
    by_id = {}
    for p in products:
        p["views"] = 0
        p["clicks"] = 0
        if p.get("id") is not None:
            by_id[str(p["id"])] = p
    if not by_id:
        return
    try:
        for chunk in _in_chunks(list(by_id), 100):
            rows = _fetch_all(lambda a, b, chunk=chunk: (
                supabase.table("product_events").select("id,product_id,event_type")
                .in_("product_id", chunk).order("id").range(a, b)
            ))
            for r in rows:
                p = by_id.get(str(r.get("product_id")))
                if p is None:
                    continue
                if r.get("event_type") == "view":
                    p["views"] += 1
                elif r.get("event_type") == "click":
                    p["clicks"] += 1
    except Exception:
        logging.warning("_attach_event_counts: product_events unavailable", exc_info=True)


def _chat_mark_read(order_id, telegram_id):
    """Records that this user has read the order's chat up to now. Never raises."""
    try:
        supabase.table("chat_reads").upsert(
            {"order_id": str(order_id), "user_id": int(telegram_id), "last_read_at": _now_iso()},
            on_conflict="order_id,user_id",
        ).execute()
    except Exception:
        logging.warning("_chat_mark_read: skipped for order %s", order_id, exc_info=True)


def _attach_chat_summary(orders, tid):
    """
    Adds last_message, last_message_at, unread_count to each order dict.
    Unread = messages from the OTHER party newer than this user's chat_reads row.
    Never raises; falls back to null / 0.
    """
    by_id = {}
    for o in orders:
        o["last_message"] = None
        o["last_message_at"] = None
        o["unread_count"] = 0
        if o.get("id") is not None:
            by_id[str(o["id"])] = o
    if not by_id:
        return
    ids = list(by_id)

    reads = {}
    try:
        for chunk in _in_chunks(ids, 50):
            for r in (
                supabase.table("chat_reads").select("order_id,last_read_at")
                .eq("user_id", int(tid)).in_("order_id", chunk).execute()
            ).data or []:
                reads[str(r["order_id"])] = _parse_ts(r.get("last_read_at"))
    except Exception:
        logging.warning("_attach_chat_summary: chat_reads unavailable, unread_count stays 0", exc_info=True)
        reads = None  # without read markers an unread count would be wrong

    try:
        for chunk in _in_chunks(ids, 50):
            rows = (
                supabase.table("chat_messages").select("order_id,sender_id,text,created_at")
                .in_("order_id", chunk).order("created_at", desc=True).limit(2000).execute()
            ).data or []
            seen = set()
            for m in rows:  # newest first
                oid = str(m.get("order_id"))
                o = by_id.get(oid)
                if o is None:
                    continue
                if oid not in seen:
                    seen.add(oid)
                    o["last_message"] = str(m.get("text") or "")[:120]
                    o["last_message_at"] = m.get("created_at")
                if reads is not None and str(m.get("sender_id")) != str(tid):
                    last_read = reads.get(oid)
                    sent = _parse_ts(m.get("created_at"))
                    if last_read is None or (sent and sent > last_read):
                        o["unread_count"] += 1
    except Exception:
        logging.warning("_attach_chat_summary: chat_messages unavailable", exc_info=True)


def _count_by(rows, key):
    counts = {}
    for r in rows:
        try:
            k = int(r.get(key))
        except (TypeError, ValueError):
            continue
        counts[k] = counts.get(k, 0) + 1
    return counts


def _rank_of(counts, telegram_id):
    """1-based rank (ties share a rank), or None if the user has a zero score."""
    mine = counts.get(int(telegram_id), 0)
    if mine <= 0:
        return None
    return 1 + sum(1 for v in counts.values() if v > mine)


def _public_names(ids):
    """{telegram_id: display name} for NON-banned, NON-deleted users only."""
    names = {}
    for chunk in _in_chunks([int(i) for i in ids], 100):
        try:
            try:
                urows = (
                    supabase.table("users").select("telegram_id,first_name,username,banned,deleted_at")
                    .in_("telegram_id", chunk).execute()
                ).data or []
            except Exception as exc:
                if not _is_schema_missing(exc):
                    raise
                urows = (
                    supabase.table("users").select("telegram_id,first_name,username,deleted_at")
                    .in_("telegram_id", chunk).execute()
                ).data or []
        except Exception:
            logging.warning("_public_names: users lookup failed", exc_info=True)
            continue
        custom = {}
        try:
            for s in (
                supabase.table("user_settings").select("telegram_id,display_name")
                .in_("telegram_id", chunk).execute()
            ).data or []:
                if s.get("display_name"):
                    custom[int(s["telegram_id"])] = s["display_name"]
        except Exception:
            logging.info("_public_names: user_settings not available, using Telegram names")
        for u in urows:
            if u.get("banned") or u.get("deleted_at"):
                continue
            uid = int(u["telegram_id"])
            names[uid] = custom.get(uid) or u.get("first_name") or u.get("username") or "User"
    return names


# ---- POST /api/products/<id>/visibility --------------------------------------

@app.route("/api/products/<product_id>/visibility", methods=["POST"])
@require_auth
@limiter.limit("30 per minute")
def product_visibility(user, product_id):
    tid = user["telegram_id"]
    blocked = _banned_response(user)
    if blocked:
        return blocked
    data = request.get_json(silent=True) or {}
    visible = _as_bool(data.get("visible"))
    if visible is None:
        return jsonify({"error": "visible (true/false) is required"}), 400

    pid = str(product_id or "").strip()
    try:
        rows = supabase.table("products").select("id,seller_id,owner_id").eq("id", pid).limit(1).execute().data or []
    except Exception:
        rows = []
    if not rows:
        return jsonify({"error": "Product not found", "code": "PRODUCT_NOT_FOUND"}), 404
    if not _owns_product(rows[0], tid):
        return jsonify({"error": "Forbidden"}), 403

    try:
        # is_hidden is what the marketplace and buy route enforce; `visible` is kept in step when it exists.
        try:
            supabase.table("products").update({"is_hidden": not visible, "visible": visible}).eq("id", rows[0]["id"]).execute()
        except Exception as exc:
            if not _is_schema_missing(exc):
                raise
            supabase.table("products").update({"is_hidden": not visible}).eq("id", rows[0]["id"]).execute()
    except Exception:
        logging.exception("product_visibility: update failed for product %s", pid)
        return jsonify({"error": "Could not update visibility"}), 500
    return jsonify({"ok": True, "visible": visible, "product": _fresh_product(rows[0]["id"])}), 200


# ---- POST /api/products/<id>/boost (NO fee here: N85 is taken per purchase) ----

@app.route("/api/products/<product_id>/boost", methods=["POST"])
@require_auth
@limiter.limit("10 per minute")
def product_boost(user, product_id):
    data = request.get_json(silent=True) or {}
    return _boost_core(user, product_id, data)


# ---- POST /api/products/<id>/auto-reboost ------------------------------------

@app.route("/api/products/<product_id>/auto-reboost", methods=["POST"])
@require_auth
@limiter.limit("30 per minute")
def product_auto_reboost(user, product_id):
    tid = user["telegram_id"]
    blocked = _banned_response(user)
    if blocked:
        return blocked
    data = request.get_json(silent=True) or {}
    enabled = _as_bool(data.get("enabled"))
    if enabled is None:
        enabled = _as_bool(data.get("auto_reboost"))
    if enabled is None:
        return jsonify({"error": "enabled (true/false) is required"}), 400

    pid = str(product_id or "").strip()
    try:
        rows = (
            supabase.table("products").select("id,seller_id,owner_id,is_boosted,boosted_until")
            .eq("id", pid).limit(1).execute()
        ).data or []
    except Exception as exc:
        return _db_error(exc, "product_auto_reboost: lookup failed")
    if not rows:
        return jsonify({"error": "Product not found", "code": "PRODUCT_NOT_FOUND"}), 404
    prod = rows[0]
    if not _owns_product(prod, tid):
        return jsonify({"error": "Forbidden"}), 403

    try:
        supabase.table("products").update({"auto_reboost": enabled}).eq("id", prod["id"]).execute()
    except Exception as exc:
        return _db_error(exc, "product_auto_reboost: update failed")  # column missing -> 501

    until = _parse_ts(prod.get("boosted_until"))
    return jsonify({
        "ok": True,
        "auto_reboost": enabled,
        "boost_text": _boost_text(until, enabled) if _boost_active(prod) and until else None,
    }), 200


# ---- DELETE /api/products/<id> -----------------------------------------------

@app.route("/api/products/<product_id>", methods=["DELETE"])
@require_auth
@limiter.limit("10 per minute")
def products_delete(user, product_id):
    tid = user["telegram_id"]
    pid = str(product_id or "").strip()
    try:
        rows = supabase.table("products").select("id,seller_id,owner_id").eq("id", pid).limit(1).execute().data or []
    except Exception:
        rows = []
    if not rows:
        return jsonify({"error": "Product not found", "code": "PRODUCT_NOT_FOUND"}), 404
    prod = rows[0]
    if not _owns_product(prod, tid):
        return jsonify({"error": "Forbidden"}), 403

    # Fail-closed: if open escrow cannot be verified, nothing is deleted.
    try:
        open_rows = (
            supabase.table("escrow_orders").select("id")
            .eq("product_id", prod["id"]).in_("status", ["held", "disputed"]).limit(1).execute()
        ).data or []
    except Exception:
        logging.exception("products_delete: escrow check failed for product %s", pid)
        return jsonify({"error": "Could not delete the product. Please try again."}), 500
    if open_rows:
        return jsonify({
            "error": "This product has open orders. Complete or resolve them first.",
            "code": "PRODUCT_HAS_OPEN_ORDERS",
        }), 409

    # Any order, in any status, pins the product (escrow_orders_product_id_fkey).
    # Checked up front so the answer is a clean 409, not a database error.
    try:
        any_orders = (
            supabase.table("escrow_orders").select("id")
            .eq("product_id", prod["id"]).limit(1).execute()
        ).data or []
    except Exception:
        logging.exception("products_delete: order-history check failed for product %s", pid)
        return jsonify({"error": "Could not delete the product. Please try again."}), 500
    if any_orders:
        return jsonify({
            "error": "Cannot delete product with orders",
            "code": "PRODUCT_HAS_ORDERS",
        }), 409

    dead_code = None  # read BEFORE the delete; the tombstone is written only after the delete succeeds
    try:
        crow = supabase.table("products").select("code").eq("id", prod["id"]).limit(1).execute().data or []
        dead_code = crow[0].get("code") if crow else None
    except Exception:
        dead_code = None
    try:
        supabase.table("products").delete().eq("id", prod["id"]).execute()
    except Exception as exc:
        low = str(exc).lower()
        if "23503" in low or "foreign key" in low:
            # A table with a foreign key to products still points at this row; Postgres refused, nothing was deleted.
            logging.warning("products_delete: blocked by foreign key for product %s: %s", pid, exc)
            return jsonify({
                "error": "This product has order history and cannot be deleted. Hide it instead.",
                "code": "PRODUCT_HAS_LINKED_RECORDS",
            }), 409
        logging.exception("products_delete: delete failed for product %s", pid)
        return jsonify({"error": "Could not delete the product. Please try again."}), 500

    if dead_code:  # tombstone: this code can never point to another product
        try:
            supabase.table("deleted_product_codes").upsert(
                {"code": str(dead_code).upper(), "product_id": str(prod["id"]), "deleted_at": _now_iso()},
                on_conflict="code",
            ).execute()
        except Exception:
            logging.warning("products_delete: tombstone not saved for product %s", pid, exc_info=True)
    # Best-effort cleanup of rows that belong only to this product. The delete already succeeded.
    for table in ("extra_images", "product_events"):
        try:
            supabase.table(table).delete().eq("product_id", str(prod["id"])).execute()
        except Exception:
            logging.info("products_delete: %s cleanup skipped for product %s", table, pid)
    return jsonify({"ok": True, "deleted": True}), 200


# ---- GET /api/leaderboard ----------------------------------------------------

LEADERBOARD_TYPES = ("sales", "purchases", "referrals", "boosts")
LEADERBOARD_SIZE = 10


def _leaderboard_counts(kind):
    """{telegram_id: score}. sales/purchases = RELEASED orders; boosts = visible, currently boosted listings."""
    if kind == "sales":
        rows = _fetch_all(lambda a, b: (
            supabase.table("escrow_orders").select("id,seller_id").eq("status", "released").order("id").range(a, b)
        ))
        return _count_by(rows, "seller_id")
    if kind == "purchases":
        rows = _fetch_all(lambda a, b: (
            supabase.table("escrow_orders").select("id,buyer_id").eq("status", "released").order("id").range(a, b)
        ))
        return _count_by(rows, "buyer_id")
    if kind == "referrals":
        rows = _fetch_all(lambda a, b: (
            supabase.table("referrals").select("referred_id,referrer_id").order("referred_id").range(a, b)
        ))
        return _count_by(rows, "referrer_id")
    rows = _fetch_all(lambda a, b: (
        supabase.table("products").select("id,seller_id,is_hidden,is_boosted,boosted_until").order("id").range(a, b)
    ))
    return _count_by([r for r in rows if not r.get("is_hidden") and _boost_active(r)], "seller_id")


@app.route("/api/leaderboard", methods=["GET"])
@require_auth
@limiter.limit("30 per minute")
def leaderboard(user):
    tid = int(user["telegram_id"])
    kind = (request.args.get("type") or "sales").strip().lower()
    if kind not in LEADERBOARD_TYPES:
        return jsonify({"error": "type must be one of: sales, purchases, referrals, boosts"}), 400
    try:
        counts = _leaderboard_counts(kind)
    except Exception as exc:
        return _db_error(exc, "leaderboard: lookup failed")

    ordered = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    candidates = ordered[:LEADERBOARD_SIZE * 5]  # spare rows, in case some are banned / deleted
    names = _public_names([uid for uid, _ in candidates])
    leaders = []
    for uid, value in candidates:
        if uid not in names:
            continue
        leaders.append({
            "rank": 1 + sum(1 for v in counts.values() if v > value),
            "name": names[uid],
            "value": value,
        })
        if len(leaders) >= LEADERBOARD_SIZE:
            break
    return jsonify({"leaders": leaders, "me": {"rank": _rank_of(counts, tid)}}), 200


# ---- GET /api/network --------------------------------------------------------

@app.route("/api/network", methods=["GET"])
@require_auth
@limiter.limit("30 per minute")
def network(user):
    tid = int(user["telegram_id"])
    try:
        refs = _fetch_all(lambda a, b: (
            supabase.table("referrals").select("referrer_id,referred_id,created_at").order("referred_id").range(a, b)
        ))
    except Exception as exc:
        return _db_error(exc, "network: lookup failed")

    rank = _rank_of(_count_by(refs, "referrer_id"), tid)
    mine = [r for r in refs if str(r.get("referrer_id")) == str(tid) and r.get("referred_id") is not None]
    mine.sort(key=lambda r: str(r.get("created_at") or ""), reverse=True)
    shown = [int(r["referred_id"]) for r in mine[:100]]

    sales, profiles = {}, {}
    for chunk in _in_chunks(shown):
        try:
            orders = (
                supabase.table("escrow_orders").select("seller_id")
                .in_("seller_id", chunk).eq("status", "released").limit(5000).execute()
            ).data or []
            for o in orders:  # sales AS SELLER only
                sales[int(o["seller_id"])] = sales.get(int(o["seller_id"]), 0) + 1
        except Exception:
            logging.warning("network: sales counts unavailable", exc_info=True)
        try:
            for u in (
                supabase.table("users").select("telegram_id,first_name,username")
                .in_("telegram_id", chunk).execute()
            ).data or []:
                profiles[int(u["telegram_id"])] = {"name": u.get("first_name") or u.get("username") or "User", "photo_url": None}
        except Exception:
            logging.warning("network: names unavailable", exc_info=True)
        try:
            for s in (
                supabase.table("user_settings").select("telegram_id,display_name,photo_url")
                .in_("telegram_id", chunk).execute()
            ).data or []:
                p = profiles.setdefault(int(s["telegram_id"]), {"name": "User", "photo_url": None})
                if s.get("display_name"):
                    p["name"] = s["display_name"]
                p["photo_url"] = s.get("photo_url")
        except Exception:
            logging.info("network: user_settings not available")

    members = []
    for r in mine[:100]:
        rid = int(r["referred_id"])
        p = profiles.get(rid, {})
        members.append({
            "telegram_id": rid,
            "name": p.get("name") or "User",
            "sales_count": sales.get(rid, 0),
            "joined_at": r.get("created_at"),
            "photo_url": p.get("photo_url"),
        })
    return jsonify({"rank": rank, "total": len(mine), "members": members}), 200


# ---- GET /api/analytics/series -----------------------------------------------

SERIES_METRICS = ("sales", "views", "clicks")
SERIES_RANGES = {            # buckets, bucket size
    "day": (24, timedelta(hours=1)),
    "week": (7, timedelta(days=1)),
    "month": (30, timedelta(days=1)),
}


@app.route("/api/analytics/series", methods=["GET"])
@require_auth
@limiter.limit("30 per minute")
def analytics_series(user):
    tid = int(user["telegram_id"])
    metric = (request.args.get("metric") or "sales").strip().lower()
    rng = (request.args.get("range") or "week").strip().lower()
    if metric not in SERIES_METRICS:
        return jsonify({"error": "metric must be one of: sales, views, clicks"}), 400
    if rng not in SERIES_RANGES:
        return jsonify({"error": "range must be one of: day, week, month"}), 400

    n, step = SERIES_RANGES[rng]
    now = datetime.now(timezone.utc)
    if rng == "day":
        end_floor = now.replace(minute=0, second=0, microsecond=0)
    else:
        end_floor = now.replace(hour=0, minute=0, second=0, microsecond=0)
    start = end_floor - step * (n - 1)

    stamps = []
    try:
        if metric == "sales":
            rows = _fetch_all(lambda a, b: (
                supabase.table("escrow_orders").select("id,created_at")
                .eq("seller_id", tid).eq("status", "released")
                .gte("created_at", start.isoformat()).order("id").range(a, b)
            ))
            stamps = [r.get("created_at") for r in rows]
        else:
            prods = _fetch_all(lambda a, b: (
                supabase.table("products").select("id").eq("seller_id", str(tid)).order("id").range(a, b)
            ))
            ids = [str(p["id"]) for p in prods]
            etype = "view" if metric == "views" else "click"
            for chunk in _in_chunks(ids, 100):
                rows = _fetch_all(lambda a, b, chunk=chunk: (
                    supabase.table("product_events").select("id,created_at")
                    .in_("product_id", chunk).eq("event_type", etype)
                    .gte("created_at", start.isoformat()).order("id").range(a, b)
                ))
                stamps.extend(r.get("created_at") for r in rows)
    except Exception as exc:
        return _db_error(exc, "analytics_series: lookup failed")

    buckets = [0] * n
    for s in stamps:
        ts = _parse_ts(s)
        if not ts or ts < start:
            continue
        idx = int((ts - start) / step)
        if 0 <= idx < n:
            buckets[idx] += 1
    points = [{"t": (start + step * i).isoformat(), "v": buckets[i]} for i in range(n)]
    return jsonify({"points": points}), 200


# =============================================================================
# Part 3 (additive): product events, pending commission, webhook log shaping,
# support admin replies
# =============================================================================

# ---- helpers -----------------------------------------------------------------

def _pending_commission_kobo(referrer_id):
    """Sum of this referrer's commissions still pending or failed (not yet paid). Never raises; 0 on error."""
    try:
        rows = _fetch_all(lambda a, b: (
            supabase.table("referral_commissions").select("order_id,commission_kobo,status")
            .eq("referrer_id", int(referrer_id)).in_("status", ["pending", "failed"])
            .order("order_id").range(a, b)
        ))
        return sum(int(r.get("commission_kobo") or 0) for r in rows)
    except Exception:
        logging.warning("_pending_commission_kobo: unavailable for %s", referrer_id, exc_info=True)
        return 0


def _shape_webhook_log(row):
    """
    Keeps every stored column and adds amount_kobo + error_message, both derived
    from the (already redacted) payload. No new columns are needed.
    """
    out = dict(row)
    payload = row.get("payload")
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            payload = None
    if not isinstance(payload, dict):
        payload = {}
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}

    amount = None
    for cand in (payload.get("amount"), data.get("amount")):
        try:
            if cand not in (None, ""):
                amount = int(cand)
                break
        except (TypeError, ValueError):
            continue

    status = str(row.get("status") or "").lower()
    event = str(row.get("event") or "")
    clean = status in ("success", "credited") or (status == "received" and event == "charge.success")
    error_message = payload.get("error")
    if not error_message and not clean:
        error_message = data.get("gateway_response") or payload.get("message")

    out["amount_kobo"] = amount
    out["error_message"] = str(error_message)[:300] if error_message else None
    return out


def _attach_support_replies(rows):
    """
    Adds reply / admin_reply / response / replies to each ticket dict.
    Source: support_tickets.admin_reply (or an existing reply / response column).
    Never raises.
    """
    for r in rows:
        try:
            text = ""
            for key in ("admin_reply", "reply", "response"):
                v = r.get(key)
                if isinstance(v, str) and v.strip():
                    text = v.strip()
                    break
            r["reply"] = text or None
            r["admin_reply"] = text or None
            r["response"] = text or None
            existing = r.get("replies")
            if isinstance(existing, list) and existing:
                continue  # keep a replies list that already exists
            r["replies"] = (
                [{"message": text, "created_at": r.get("replied_at"), "from": "admin"}] if text else []
            )
        except Exception:
            logging.warning("_attach_support_replies: skipped one ticket", exc_info=True)


# ---- POST /api/products/<id>/event -------------------------------------------

@app.route("/api/products/<product_id>/event", methods=["POST"])
@require_auth
@limiter.limit("30 per minute")
def product_event(user, product_id):
    data = request.get_json(silent=True) or {}
    etype = str(data.get("type") or "").strip().lower()
    if etype not in ("view", "click"):
        return jsonify({"error": "type must be view or click"}), 400

    product = _find_product(product_id, mode="any")  # public products only; hidden -> None
    if not product:
        return jsonify({"error": "Product not found", "code": "PRODUCT_NOT_FOUND"}), 404

    if user.get("banned"):  # banned users are ignored: nothing is recorded
        return jsonify({"ok": True}), 200

    try:
        supabase.table("product_events").insert({
            "product_id": str(product["id"]),
            "user_id": int(user["telegram_id"]),
            "event_type": etype,
            "created_at": _now_iso(),
        }).execute()
    except Exception as exc:
        return _db_error(exc, "product_event: save failed")  # missing table -> 501
    return jsonify({"ok": True}), 200


# =============================================================================
# Frontend (serves ONLY index.html)
# =============================================================================

@app.route("/", defaults={"path": ""})
@app.route("/<path:path>")
def serve_frontend(path):
    if path.startswith("api/") or path in ("webhook", "set-webhook"):
        abort(404)
    if path and path != "index.html":
        abort(404)
    return send_from_directory(app.root_path, "index.html")


# =============================================================================
# Error handlers
# =============================================================================

@app.errorhandler(404)
def handle_404(e):
    return jsonify({"error": "Not found"}), 404


@app.errorhandler(429)
def handle_429(e):
    return jsonify({"error": "Too many requests", "code": "RATE_LIMITED"}), 429


@app.errorhandler(500)
def handle_500(e):
    original = getattr(e, "original_exception", None)
    logging.error("Internal server error: %r", original or e, exc_info=original)
    return jsonify({"error": "Internal server error"}), 500


@app.after_request
def _no_store_for_listings(resp):
    """Marketplace / Active Listings must always be read fresh: never cached by a browser or proxy."""
    try:
        if request.method == "GET" and request.path.startswith("/api/products"):
            resp.headers["Cache-Control"] = "no-store, max-age=0"
    except Exception:
        pass
    return resp


@app.after_request
def _security_headers(resp):
    """Security headers on every response. Headers only: the body, status and Content-Length are never touched."""
    h = resp.headers
    # CSP: 'unsafe-inline' is required because index.html uses inline JS / CSS. Telegram and Paystack are allowed.
    # Added beyond the plain list so the app still loads: bare telegram.org (the *. wildcard does not match it),
    # checkout.paystack.com (the payment iframe, a .com domain), Google Fonts files, and data: video for previews.
    h["Content-Security-Policy"] = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline' https://telegram.org https://*.telegram.org https://*.paystack.co https://*.paystack.com; "
        "style-src 'self' 'unsafe-inline' https:; "
        "img-src 'self' data: https: blob:; "
        "font-src 'self' data: https:; "
        "media-src 'self' data: blob: https:; "
        "frame-src 'self' https://*.paystack.co https://*.paystack.com; "
        "connect-src 'self' https://telegram.org https://*.telegram.org https://*.paystack.co https://*.paystack.com https://*.supabase.co wss: https:; "
        "frame-ancestors https://*.telegram.org https://web.telegram.org https://*.telegram.me; "
        "form-action 'self'; base-uri 'self'"
    )
    h["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"   # no preload on the first deploy
    h["X-Content-Type-Options"] = "nosniff"
    h["Referrer-Policy"] = "strict-origin-when-cross-origin"
    h["Cross-Origin-Opener-Policy"] = "same-origin-allow-popups"
    h["Cross-Origin-Resource-Policy"] = "same-origin"
    # X-Frame-Options is deliberately NOT set: DENY or SAMEORIGIN would stop Telegram from framing this Mini App.
    # Framing is controlled by CSP frame-ancestors above (Telegram only).
    h["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    return resp


# =============================================================================
# Telegram bot (webhook mode) — thin handlers, no business logic
# =============================================================================

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
from telegram import BotCommand, BotCommandScopeChat
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters
import asyncio

_WELCOME_TEXT = "Welcome to PayLock — Sell, buy and get paid safely with escrow."
_WELCOME_BACK_TEXT = "Welcome back! Tap Open PayLock below."


def _app_link(startapp=None):
    """
    t.me/<BOT_USERNAME>/<APP_SHORT_NAME>[?startapp=<param>]. Telegram only passes
    initData.start_param to the Mini App for this kind of link (a plain WEBAPP_URL query string never carries it).
    Returns None while BOT_USERNAME / APP_SHORT_NAME are unset or still placeholders.
    """
    if not BOT_USERNAME or not APP_SHORT_NAME or APP_SHORT_NAME == _APP_SHORT_NAME_PLACEHOLDER:
        return None
    link = f"https://t.me/{BOT_USERNAME}/{APP_SHORT_NAME}"
    return f"{link}?startapp={startapp}" if startapp else link


def _open_button(startapp=None):
    link = _app_link(startapp) if startapp else None
    if link:  # a t.me/<bot>/<app>?startapp= link is the only button type that delivers start_param
        return InlineKeyboardMarkup([[InlineKeyboardButton(text="Open PayLock", url=link)]])
    return InlineKeyboardMarkup([[
        InlineKeyboardButton(text="Open PayLock", web_app=WebAppInfo(url=MINI_APP_URL))
    ]])


def _product_button(product):
    """
    'Open PayLock' button for a product deep link: opens index.html?product=<id>
    (the page scrolls to that product). Falls back to the t.me startapp=prod_<code>
    link when WEBAPP_URL is not set, then to the plain button.
    """
    pid = re.sub(r"[^A-Za-z0-9_-]", "", str((product or {}).get("id") or ""))
    code = (product or {}).get("code")
    key = code or pid
    if key and _app_link(f"prod_{key}"):
        return _open_button(f"prod_{key}")  # startapp link: product id survives the app opening
    if WEBAPP_URL and pid:
        url = f"{WEBAPP_URL}/?product={pid}"  # fallback; index.html now reads ?product=
        return InlineKeyboardMarkup([[InlineKeyboardButton("Open PayLock", web_app=WebAppInfo(url=url))]])
    return _open_button()


async def _bot_start(update, context):
    if update.message is None:
        return
    if update.effective_user is not None:  # keep the display username current (telegram_id is the key)
        _sync_username(update.effective_user.id, update.effective_user.username)
    kb = _open_button()
    text = _WELCOME_TEXT
    try:
        arg = str((context.args or [""])[0] or "").strip()[:64]
        if arg:
            m_ref = re.fullmatch(r"(?:ref|inv)_(\d{1,15})", arg, flags=re.IGNORECASE)
            m_product = re.fullmatch(r"product_([A-Za-z0-9-]{1,40})", arg, flags=re.IGNORECASE)
            m_prod = re.fullmatch(r"prod_([A-Za-z0-9]{1,12})", arg, flags=re.IGNORECASE)
            m_code = re.fullmatch(r"[A-Za-z0-9]{6}", arg)
            if m_ref:
                text = _WELCOME_TEXT + "\n\nYou were invited to PayLock. Tap below to get started."
                kb = _open_button(f"ref_{m_ref.group(1)}") or _open_button()  # startapp=ref_<id>
            elif m_product:
                # /start product_123 -> index.html?product=123 (id or code)
                product = _find_product(m_product.group(1), mode="any")
                if product:
                    name = product.get("name") or product.get("title") or "Product"
                    price = "NGN " + format(int(product.get("price_kobo") or 0) / 100, ",.2f")
                    text = _WELCOME_TEXT + f"\n\n{name}\nPrice: {price}"
                    kb = _product_button(product)
                else:
                    text = _WELCOME_TEXT + "\n\nProduct not found."
            elif m_prod or m_code:
                code = (m_prod.group(1) if m_prod else arg).upper()
                product = _find_product("prod_" + code, mode="code")
                if product:
                    name = product.get("name") or product.get("title") or "Product"
                    price = "NGN " + format(int(product.get("price_kobo") or 0) / 100, ",.2f")
                    text = _WELCOME_TEXT + f"\n\n{name}\nPrice: {price}"
                    kb = _product_button(product)
                else:
                    text = _WELCOME_TEXT + "\n\nProduct not found."
            # any other arg: plain welcome, no crash
    except Exception as e:
        logging.warning("_bot_start: failed (%s)", type(e).__name__)
        text, kb = _WELCOME_TEXT, _open_button()
    await update.message.reply_text(text, reply_markup=kb)


async def _bot_support(update, context):
    if update.message is None:
        return
    text = " ".join(context.args or []).strip()[:SUPPORT_MESSAGE_MAX]
    if not text or update.effective_user is None:
        await update.message.reply_text(
            "Support: send /support followed by your issue, e.g. /support I need help with my order. "
            "Include your Order ID / Reference for orders. Our team will reply.",
            reply_markup=_open_button(),
        )
        return
    try:
        ticket = _create_support_ticket(update.effective_user.id, text)
    except Exception as exc:
        if _is_schema_missing(exc):
            logging.warning("_bot_support: support_tickets not ready (%s)", exc)
            await update.message.reply_text(
                "Support tickets are not available yet. Please try again later.",
                reply_markup=_open_button(),
            )
        else:
            logging.exception("_bot_support: ticket save failed")
            await update.message.reply_text(
                "Could not save your ticket right now. Please try again.",
                reply_markup=_open_button(),
            )
        return
    ref = ticket.get("id") if isinstance(ticket, dict) else None
    await update.message.reply_text(
        "Your support ticket has been received" + (f" (#{ref})" if ref is not None else "") +
        ". Our team will reply.",
        reply_markup=_open_button(),
    )


async def _bot_balance(update, context):
    await update.message.reply_text("Open PayLock to see your balance:", reply_markup=_open_button())


async def _bot_wallet(update, context):
    if update.message is None:
        return
    await update.message.reply_text("Open PayLock to see your wallet:", reply_markup=_open_button())


async def _bot_orders(update, context):
    if update.message is None:
        return
    await update.message.reply_text("Open PayLock to see your orders:", reply_markup=_open_button())


async def _bot_help(update, context):
    if update.message is None:
        return
    await update.message.reply_text(
        "/start - Open PayLock\n/wallet - Your wallet\n/orders - Your orders\n"
        "/support - Contact support\n/balance - Check balance\n/help - Show this",
        reply_markup=_open_button(),
    )


async def _bot_fallback(update, context):
    """Any other text or unknown command: same keyboard as /start, never a dead end."""
    if update.message is None:
        return
    await update.message.reply_text(_WELCOME_BACK_TEXT, reply_markup=_open_button())


async def _bot_admin(update, context):
    """Admin summary is TEXT ONLY in the bot chat: no WebApp button, no web route."""
    if update.message is None:
        return
    if update.effective_user is None or not ADMIN_ID or str(update.effective_user.id) != str(ADMIN_ID):
        await update.message.reply_text("Admin only")
        return
    s = _admin_stats()
    vol = s["volume_today_kobo"]
    volume = "n/a" if vol is None else "NGN " + format(int(vol) / 100, ",.2f")
    await update.message.reply_text(
        "Admin Summary\n"
        f"Orders today: {s['orders_today']}\n"
        f"Volume today: {volume}\n"
        f"Open disputes: {s['open_disputes']}\n"
        f"Reports (pending): {s['reports']}\n"
        f"Appeals (pending): {s['appeals']}\n"
        f"Users: {s['users']}"
    )


def _get_bot_app():
    app_bot = Application.builder().token(BOT_TOKEN).build()
    app_bot.add_handler(CommandHandler("start", _bot_start))
    app_bot.add_handler(CommandHandler("support", _bot_support))
    app_bot.add_handler(CommandHandler("balance", _bot_balance))
    app_bot.add_handler(CommandHandler("wallet", _bot_wallet))
    app_bot.add_handler(CommandHandler("orders", _bot_orders))
    app_bot.add_handler(CommandHandler("help", _bot_help))
    app_bot.add_handler(CommandHandler("admin", _bot_admin))
    # Last: catches any other text / unknown command (the first matching handler wins).
    app_bot.add_handler(MessageHandler(filters.TEXT, _bot_fallback))
    return app_bot

# One coroutine per request: a single asyncio.run() keeps the bot's HTTP client
# on one event loop (separate asyncio.run() calls reuse a client bound to a closed loop).
async def _process_telegram_update(data):
    bot_app = _get_bot_app()
    await bot_app.initialize()
    try:
        update = Update.de_json(data, bot_app.bot)
        await bot_app.process_update(update)
    finally:
        await bot_app.shutdown()

_PUBLIC_BOT_COMMANDS = [
    BotCommand("start", "Open PayLock"),
    BotCommand("wallet", "Your wallet"),
    BotCommand("orders", "Your orders"),
    BotCommand("support", "Contact support"),
    BotCommand("balance", "Check balance"),
    BotCommand("help", "Show help"),
]

async def _configure_telegram(url):
    bot_app = _get_bot_app()
    await bot_app.initialize()
    try:
        ok = await bot_app.bot.set_webhook(url, secret_token=TELEGRAM_WEBHOOK_SECRET or None)
        if ok:
            # Default scope (everyone): NO /admin.
            await bot_app.bot.set_my_commands(_PUBLIC_BOT_COMMANDS)
            # Admin chat only: same list plus /admin.
            if ADMIN_ID.isdigit():
                await bot_app.bot.set_my_commands(
                    _PUBLIC_BOT_COMMANDS + [BotCommand("admin", "Admin panel")],
                    scope=BotCommandScopeChat(chat_id=int(ADMIN_ID)),
                )
        return ok
    finally:
        await bot_app.shutdown()

@app.route("/webhook", methods=["POST"])
def telegram_webhook():
    # Only Telegram knows the secret it was registered with (set_webhook secret_token).
    # Fail closed: no secret configured, or a wrong / missing header, means the update is refused.
    if not TELEGRAM_WEBHOOK_SECRET:
        logging.error("telegram_webhook: TELEGRAM_WEBHOOK_SECRET is not set; refusing all updates")
        return jsonify({"ok": False, "error": "Webhook not configured"}), 503
    header = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not hmac.compare_digest(header.encode(), TELEGRAM_WEBHOOK_SECRET.encode()):
        return jsonify({"ok": False, "error": "Forbidden"}), 403
    try:
        data = request.get_json(force=True, silent=True) or {}
        asyncio.run(_process_telegram_update(data))
        return jsonify({"ok": True})
    except Exception:
        logging.exception("telegram_webhook: processing failed")
        return jsonify({"ok": False}), 200

@app.route("/set-webhook", methods=["GET"])
def set_webhook():
    # Admin only. Either the signed-in admin (Telegram initData) or the operator who holds
    # TELEGRAM_WEBHOOK_SECRET (open /set-webhook?key=<secret> once in a browser after deploy).
    key = request.args.get("key") or ""
    key_ok = bool(TELEGRAM_WEBHOOK_SECRET) and hmac.compare_digest(key.encode(), TELEGRAM_WEBHOOK_SECRET.encode())
    if not key_ok:
        caller = _auth_user_or_none()
        if not caller or not _is_admin(caller):
            return jsonify({"error": "Forbidden", "code": "ADMIN_ONLY"}), 403
    if not TELEGRAM_WEBHOOK_SECRET:
        return jsonify({"ok": False, "error": "TELEGRAM_WEBHOOK_SECRET not set"}), 500
    try:
        if not WEBAPP_URL:
            return jsonify({"ok": False, "error": "WEBAPP_URL not set"}), 500
        url = WEBAPP_URL + "/webhook"
        ok = asyncio.run(_configure_telegram(url))
        return jsonify({"ok": ok, "url": url})
    except Exception as e:
        logging.exception("set_webhook failed")
        return jsonify({"ok": False, "error": type(e).__name__}), 500


# Optional speed helpers (speed_assistant.py). If the file is missing or fails, the app runs exactly the same.
try:
    import speed_assistant as _speed
    _speed.install(app)
except Exception:
    _speed = None

# Optional Payout Patch (payout_routes.py + payout_check.py + payout_notify.py). If a file is missing, the app runs exactly the same.
try:
    import payout_routes as _payout_routes
    import sys as _sys
    _payout_routes.register(app, _sys.modules[__name__])
except Exception:
    logging.warning("payout patch not loaded", exc_info=True)

# =============================================================================
# Auto-migration (additive): creates the escrow_orders columns the preview + reminder features need.
# Supabase's REST API cannot run DDL, so this needs a direct Postgres connection string in ONE env var:
#   DATABASE_URL  (Supabase > Project Settings > Database > Connection string; the "Session pooler" URI works)
# Safe to run on every start: "add column if not exists". Never raises, never logs the connection string.
# Without DATABASE_URL (or without psycopg2 / psycopg installed) it does nothing and the preview stays fail-closed.
# =============================================================================
_MIGRATE_SQL = (
    "alter table escrow_orders add column if not exists preview_count int not null default 0",
    "alter table escrow_orders add column if not exists preview_ref text",
    "alter table escrow_orders add column if not exists reminder_sent_at timestamptz",
    "notify pgrst, 'reload schema'",
)
_migrate_state = {"done": False, "last": 0.0}
_migrate_lock = threading.Lock()


def _ensure_escrow_columns():
    """True if the migration ran. Idempotent; retried at most once a minute until it succeeds."""
    dsn = (os.environ.get("DATABASE_URL") or os.environ.get("SUPABASE_DB_URL") or "").strip()
    if not dsn:
        return False
    with _migrate_lock:
        if _migrate_state["done"]:
            return True
        if time.time() - _migrate_state["last"] < 60:
            return False
        _migrate_state["last"] = time.time()
        try:
            try:
                import psycopg2 as _pg
            except ImportError:
                import psycopg as _pg
            conn = _pg.connect(dsn, connect_timeout=10)
            try:
                conn.autocommit = True
                cur = conn.cursor()
                for stmt in _MIGRATE_SQL:
                    cur.execute(stmt)
                cur.close()
            finally:
                conn.close()
            _migrate_state["done"] = True
            logging.info("escrow_orders columns checked/created (preview_count, preview_ref, reminder_sent_at)")
            return True
        except Exception as exc:
            logging.warning("escrow_orders auto-migration skipped: %s", type(exc).__name__)
            return False


try:
    threading.Thread(target=_ensure_escrow_columns, daemon=True).start()
except Exception:
    pass


if __name__ == "__main__":
    port = int(os.environ.get("PORT") or 5000)
    app.run(host="0.0.0.0", port=port)
