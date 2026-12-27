# ------------------------------
# Think.4U - Charity Platform
# ------------------------------
from flask_mail import Mail, Message
import os
import io
import csv
import secrets
import re
import threading
from decimal import Decimal, InvalidOperation
import time
import logging
import hashlib
import hmac
import html
import json as pyjson
import uuid
from collections import defaultdict, deque
from functools import wraps
from urllib.parse import urlparse
from flask import Flask, render_template, request, redirect, url_for, flash, session, jsonify, send_file, abort, Response, make_response
from flask_login import LoginManager, UserMixin, login_user, logout_user, login_required, current_user
from dotenv import load_dotenv
from werkzeug.utils import secure_filename
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.exceptions import HTTPException
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
import traceback
import tempfile
import qrcode
import httpx
from io import BytesIO
import base64
import sys
from num2words import num2words
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.lib import colors
from reportlab.pdfgen import canvas
from reportlab.lib.utils import ImageReader
from io import BytesIO
from PIL import Image, ImageDraw

try:
    import jwt as pyjwt
except ImportError:
    pyjwt = None

# Load environment variables
load_dotenv()

# Vercel Neon integration can prefix variable names (for example NCHARITY4U_DATABASE_URL).
if not (os.getenv("DATABASE_URL") or "").strip():
    _prefixed_db_url = (os.getenv("NCHARITY4U_DATABASE_URL") or os.getenv("POSTGRES_URL") or os.getenv("NEON_DATABASE_URL") or "").strip()
    if not _prefixed_db_url:
        for _env_name, _env_value in os.environ.items():
            _upper_name = _env_name.upper()
            if _upper_name.endswith("_DATABASE_URL") and not _upper_name.endswith("_UNPOOLED") and (_env_value or "").strip():
                _prefixed_db_url = _env_value.strip()
                break
    if _prefixed_db_url:
        os.environ["DATABASE_URL"] = _prefixed_db_url

# ── Payment Gateway imports ───────────────────────────────────────────────
from payment_gateways.cashfree_gateway import CashfreeGateway
from payment_gateways.razorpay_gateway import RazorpayGateway
# ─────────────────────────────────────────────────────────────────────────
from sms_service import (
    generate_and_send_mobile_otp,
    verify_mobile_otp,
    normalize_phone as normalize_mobile_phone
)
from auth_social import (
    is_google_auth_configured,
    get_google_auth_url,
    exchange_code_for_google_user,
    verify_google_credential_token
)
from r2_storage import (
    is_r2_configured,
    upload_to_r2,
    fetch_and_store_to_r2,
    is_r2_media_url,
    format_r2_url,
    delete_from_r2,
    extract_r2_key_from_url,
    check_r2_status
)

logging.basicConfig(
    level=getattr(logging, os.getenv("LOG_LEVEL", "INFO").upper(), logging.INFO),
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    stream=sys.stdout,
)

class RedactingFilter(logging.Filter):
    def __init__(self, patterns=None):
        super().__init__()
        self.patterns = [p for p in (patterns or []) if p]

    def filter(self, record):
        if not record.msg:
            return True
        msg_str = str(record.msg)
        for pattern in self.patterns:
            msg_str = msg_str.replace(pattern, "[REDACTED]")
        record.msg = msg_str

        if record.args:
            new_args = []
            for arg in record.args:
                arg_str = str(arg)
                for pattern in self.patterns:
                    arg_str = arg_str.replace(pattern, "[REDACTED]")
                new_args.append(arg_str)
            record.args = tuple(new_args)
        return True

# Silence third-party logger details to prevent API key leaks in headers
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logging.getLogger("urllib3").setLevel(logging.WARNING)

# Extract database password for redaction
_db_password = None
try:
    _parsed_db = urlparse(os.getenv("DATABASE_URL") or "")
    if _parsed_db.password:
        _db_password = _parsed_db.password
except Exception:
    pass

# Apply redacting filter to root logger — keeps secrets out of log output
redact_patterns = [
    _db_password,
    os.getenv("DATABASE_URL"),
    os.getenv("SECRET_KEY"),
    os.getenv("RAZOR_KEY_SECRET"),
    os.getenv("RAZORPAY_WEBHOOK_SECRET"),
    os.getenv("CASHFREE_SECRET_KEY"),
    os.getenv("CASHFREE_CLIENT_SECRET"),
    os.getenv("CLOUDFLARE_R2_SECRET_ACCESS_KEY"),
    os.getenv("JITSI_JWT_PRIVATE_KEY"),
    os.getenv("JITSI_JWT_SECRET"),
    os.getenv("MAIL_PASSWORD"),
]
logging.getLogger().addFilter(RedactingFilter(redact_patterns))


class _NoOpResponse:
    """Returned by the no-op DB stub when no database is configured."""
    def __init__(self):
        self.data = []
        self.count = 0


class _NoOpQuery:
    """Silently absorbs any chained call and returns an empty response."""
    def __getattr__(self, _name):
        return lambda *args, **kwargs: self

    def execute(self):
        return _NoOpResponse()


class _NoOpDB:
    """No-op database stub used when no DB backend is available."""
    def table(self, _table_name):
        return _NoOpQuery()

    class storage:
        @staticmethod
        def from_(_bucket):
            return _NoOpQuery()

        @staticmethod
        def create_bucket(_name, options=None):
            return None

    @property
    def is_connected(self):
        return False


# ------------------------------
# Flask App Configuration
# ------------------------------
app = Flask(__name__)
app.secret_key = os.getenv('SECRET_KEY', 'dev-secret-key-change-in-production')
UPI_VPA = os.getenv("UPI_VPA")
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.getenv("SESSION_COOKIE_SECURE", "false").lower() == "true",
    REMEMBER_COOKIE_HTTPONLY=True,
    REMEMBER_COOKIE_SAMESITE="Lax",
    REMEMBER_COOKIE_SECURE=os.getenv("SESSION_COOKIE_SECURE", "false").lower() == "true",
    PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
)

if app.secret_key == "dev-secret-key-change-in-production":
    app.logger.warning("SECRET_KEY is using the default value. Set a strong SECRET_KEY before production.")

ENFORCE_HTTPS = os.getenv("ENFORCE_HTTPS", "false").lower() == "true"
OTP_EXPIRY_SECONDS = int(os.getenv("OTP_EXPIRY_SECONDS", "600"))
# ---------------------------------------------------------------------------
# DONOR VERIFICATION TOGGLE
# Email OTP verification is on by default: donors verify their email before
# payment. Set VERIFICATION_ENABLED=false to turn it off. SMS verification is
# disabled; the SMS implementation is retained intact below.
# ---------------------------------------------------------------------------
VERIFICATION_ENABLED = os.getenv("VERIFICATION_ENABLED", "true").strip().lower() in ("1", "true", "yes", "on")
LOGIN_MAX_ATTEMPTS = int(os.getenv("LOGIN_MAX_ATTEMPTS", "5"))
LOGIN_BLOCK_SECONDS = int(os.getenv("LOGIN_BLOCK_SECONDS", "900"))
RATE_LIMIT_WINDOW_SECONDS = int(os.getenv("RATE_LIMIT_WINDOW_SECONDS", "60"))
RATE_LIMIT_MAX_REQUESTS = int(os.getenv("RATE_LIMIT_MAX_REQUESTS", "90"))
AUTH_RATE_LIMIT_MAX_REQUESTS = int(os.getenv("AUTH_RATE_LIMIT_MAX_REQUESTS", "20"))
INACTIVITY_TIMEOUT_SECONDS = int(os.getenv("INACTIVITY_TIMEOUT_SECONDS", "900"))
ALLOW_DEV_OTP_FALLBACK = os.getenv("ALLOW_DEV_OTP_FALLBACK", "true").lower() == "true"
DEV_OTP_FALLBACK_ENABLED = ALLOW_DEV_OTP_FALLBACK and not ENFORCE_HTTPS
# ---------------------------------------------------------------------------
# Geo-blocking
# GEO_BLOCK_ENABLED=false disables all country checks (useful in dev/testing).
# ALLOWED_COUNTRIES is a comma-separated list of ISO-3166-1 alpha-2 codes.
# Default: India only.  Example: ALLOWED_COUNTRIES=IN,AU,GB
# ---------------------------------------------------------------------------
GEO_BLOCK_ENABLED = os.getenv("GEO_BLOCK_ENABLED", "true").lower() == "true"
_raw_allowed = os.getenv("ALLOWED_COUNTRIES", "IN")
ALLOWED_COUNTRIES: set = {c.strip().upper() for c in _raw_allowed.split(",") if c.strip()}
PAYMENT_PENDING_TIMEOUT_MINUTES = int(os.getenv("PAYMENT_PENDING_TIMEOUT_MINUTES", "15"))

def get_public_site_url():
    """Return the canonical public website URL, defaulting to the original think4u.org domain."""
    url = os.getenv("PUBLIC_APP_URL", "").strip()
    if not url or "vercel.app" in url:
        return "https://think4u.org"
    return url.rstrip("/")

JITSI_MEET_DOMAIN = os.getenv("JITSI_MEET_DOMAIN", "meet.domain.com").strip()
JITSI_API_SCRIPT_URL = os.getenv("JITSI_API_SCRIPT_URL", "").strip()
JITSI_ROOM_PREFIX = os.getenv("JITSI_ROOM_PREFIX", "Think4U").strip() or "Think4U"
JITSI_JWT_KID = os.getenv("JITSI_JWT_KID", "").strip()
JITSI_JWT_PRIVATE_KEY = os.getenv("JITSI_JWT_PRIVATE_KEY", "").strip()
JITSI_JWT_PRIVATE_KEY_FILE = os.getenv("JITSI_JWT_PRIVATE_KEY_FILE", "").strip()
JITSI_JWT_SECRET = os.getenv("JITSI_JWT_SECRET", "").strip()
JITSI_JWT_KEY_ID = os.getenv("JITSI_JWT_KEY_ID", "").strip()
JITSI_JWT_ISSUER = os.getenv("JITSI_JWT_ISSUER", "chat").strip()
JITSI_JWT_AUDIENCE = os.getenv("JITSI_JWT_AUDIENCE", "jitsi").strip()
JITSI_JWT_SUBJECT = os.getenv("JITSI_JWT_SUBJECT", "").strip()
JITSI_JWT_ROOM_CLAIM = os.getenv("JITSI_JWT_ROOM_CLAIM", "").strip()
JITSI_JWT_TTL_SECONDS = int(os.getenv("JITSI_JWT_TTL_SECONDS", "900"))
JITSI_REQUIRE_JWT = os.getenv("JITSI_REQUIRE_JWT", "true").lower() == "true"
JITSI_ENABLE_E2EE = os.getenv("JITSI_ENABLE_E2EE", "true").lower() == "true"
# Let invited participants reach Jitsi before the scheduled start so the
# server-side waiting room can hold them until the coordinator arrives.
# This is deliberately bounded; it is not an unrestricted early-entry bypass.
JITSI_PARTICIPANT_EARLY_JOIN_SECONDS = max(
    0, int(os.getenv("JITSI_PARTICIPANT_EARLY_JOIN_SECONDS", "3600"))
)
JITSI_DEFAULT_USER_ID = os.getenv("JITSI_DEFAULT_USER_ID", "").strip()
JITSI_DEFAULT_AVATAR_URL = os.getenv("JITSI_DEFAULT_AVATAR_URL", "").strip()
JITSI_FEATURE_LIVESTREAMING = os.getenv("JITSI_FEATURE_LIVESTREAMING", "false").lower() == "true"
JITSI_FEATURE_FILE_UPLOAD = os.getenv("JITSI_FEATURE_FILE_UPLOAD", "false").lower() == "true"
JITSI_FEATURE_OUTBOUND_CALL = os.getenv("JITSI_FEATURE_OUTBOUND_CALL", "false").lower() == "true"
JITSI_FEATURE_SIP_OUTBOUND_CALL = os.getenv("JITSI_FEATURE_SIP_OUTBOUND_CALL", "false").lower() == "true"
JITSI_FEATURE_TRANSCRIPTION = os.getenv("JITSI_FEATURE_TRANSCRIPTION", "false").lower() == "true"
JITSI_FEATURE_LIST_VISITORS = os.getenv("JITSI_FEATURE_LIST_VISITORS", "false").lower() == "true"
JITSI_FEATURE_RECORDING = os.getenv("JITSI_FEATURE_RECORDING", "false").lower() == "true"
JITSI_FEATURE_FLIP = os.getenv("JITSI_FEATURE_FLIP", "false").lower() == "true"
JITSI_FEATURE_SCREEN_SHARING = os.getenv("JITSI_FEATURE_SCREEN_SHARING", "true").lower() == "true"
MAIL_ASYNC_DELIVERY = os.getenv("MAIL_ASYNC_DELIVERY", "false").lower() == "true"
JITSI_JWT_ALGORITHM = os.getenv("JITSI_JWT_ALGORITHM", "RS256").strip()
MEETING_TIMEZONE_NAME = os.getenv("MEETING_TIMEZONE", "Asia/Kolkata").strip() or "Asia/Kolkata"
try:
    MEETING_TIMEZONE = ZoneInfo(MEETING_TIMEZONE_NAME)
except ZoneInfoNotFoundError:
    # Keep the app usable in a minimal runtime, while logging the configuration issue.
    MEETING_TIMEZONE = timezone.utc
    logging.getLogger(__name__).warning("Unknown MEETING_TIMEZONE %s; using UTC.", MEETING_TIMEZONE_NAME)
SITE_MEDIA_BUCKET = os.getenv("SITE_MEDIA_BUCKET", "site-media")
APP_RELEASE_VERSION = os.getenv("APP_RELEASE_VERSION", "2.4.0").strip() or "2.4.0"
# Vercel exposes this on Git-connected deployments. GitHub Actions/other hosts
# can supply GITHUB_SHA or APP_BUILD_SHA. The short revision makes every push
# visible without hand-editing a version string.
APP_BUILD_SHA = (
    os.getenv("VERCEL_GIT_COMMIT_SHA")
    or os.getenv("GITHUB_SHA")
    or os.getenv("APP_BUILD_SHA")
    or "local"
).strip()
APP_VERSION = f"{APP_RELEASE_VERSION}+{APP_BUILD_SHA[:7]}"

# Cloudflare Turnstile Configuration
TURNSTILE_SITE_KEY = (os.getenv("TURNSTILE_SITE_KEY") or "").strip() or None
TURNSTILE_SECRET_KEY = (os.getenv("TURNSTILE_SECRET_KEY") or "").strip() or None

@app.context_processor
def inject_turnstile():
    return dict(turnstile_site_key=TURNSTILE_SITE_KEY)

def get_turnstile_token():
    """Extract Turnstile token from form data or JSON payload."""
    if request.is_json:
        data = request.get_json(silent=True) or {}
        return (
            data.get("cf-turnstile-response")
            or data.get("turnstile_token")
            or data.get("cf_turnstile_response")
        )
    try:
        data = request.get_json(silent=True)
        if data and isinstance(data, dict):
            token = (
                data.get("cf-turnstile-response")
                or data.get("turnstile_token")
                or data.get("cf_turnstile_response")
            )
            if token:
                return token
    except Exception:
        pass
    return (
        request.form.get("cf-turnstile-response")
        or request.form.get("turnstile_token")
        or request.form.get("cf_turnstile_response")
    )

def verify_turnstile(token, ip=None):
    """Verify Cloudflare Turnstile token."""
    if not TURNSTILE_SECRET_KEY:
        app.logger.warning("TURNSTILE_SECRET_KEY not set. Skipping Turnstile verification.")
        return True

    # In local development (localhost / 127.0.0.1), allow development requests if token is omitted
    host_name = (request.host.split(":")[0].lower() if request else "")
    is_local = host_name in {"localhost", "127.0.0.1"} or (ip and ip in {"127.0.0.1", "::1", "unknown"})
    if DEV_OTP_FALLBACK_ENABLED and is_local and not token:
        app.logger.info("DEV mode: Skipping Turnstile verification for local developer request.")
        return True

    if not token or not str(token).strip():
        app.logger.warning("Turnstile verification failed: missing token.")
        return False

    try:
        import requests
        data = {
            "secret": TURNSTILE_SECRET_KEY,
            "response": str(token).strip(),
        }
        if ip and ip not in {"127.0.0.1", "::1", "unknown"}:
            data["remoteip"] = ip
        response = requests.post(
            "https://challenges.cloudflare.com/turnstile/v0/siteverify",
            data=data,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36"},
            timeout=10.0,
        )
        if response.status_code != 200:
            app.logger.error(f"Turnstile API returned status code {response.status_code}")
            return False
        res_data = response.json()
        if res_data.get("success"):
            return True
        else:
            app.logger.warning(f"Turnstile verification failed. Error codes: {res_data.get('error-codes')}")
            return False
    except Exception as e:
        app.logger.error(f"Error during Turnstile verification: {e}")
        return False


REQUEST_RATE_STATE = defaultdict(deque)
FAILED_LOGIN_STATE = {}
CMS_CACHE = {}
CMS_CACHE_EXPIRY = {}
CMS_FAILURE_UNTIL = 0
MAINTENANCE_LAST_KNOWN = {}
MAINTENANCE_LOOKUP_ERROR_LOGGED = False
CMS_CACHE_TTL_SECONDS = int(os.getenv("CMS_CACHE_TTL_SECONDS", "300"))
CMS_FAILURE_BACKOFF_SECONDS = int(os.getenv("CMS_FAILURE_BACKOFF_SECONDS", "30"))
# Short TTL cache for maintenance check — avoids a DB query on every request.
# 30 s is short enough to react quickly to an admin enabling the lock.
MAINTENANCE_CACHE_TTL = int(os.getenv("MAINTENANCE_CACHE_TTL", "30"))
_maintenance_cache: dict = {}
_maintenance_cache_until: float = 0.0

# ------------------------------
# Flask-Login Setup
# ------------------------------
login_manager = LoginManager()
login_manager.init_app(app)
login_manager.login_view = 'login'
login_manager.session_protection = "strong"

# -----------------------------------------------------------------------------
# Database Configuration - Neon Serverless PostgreSQL (DATABASE_URL)
# -----------------------------------------------------------------------------
DATABASE_URL = os.getenv('DATABASE_URL')
DB_HOST = urlparse(DATABASE_URL or "").hostname or ""
DB_BACKEND = "none"
DB_ENABLED = False
DB_INIT_ERROR = None
db = None

if DATABASE_URL:
    try:
        from neon_db import NeonClient
        db = NeonClient(DATABASE_URL)
        if db.is_connected:
            DB_ENABLED = True
            DB_BACKEND = "neon"
            app.logger.info("Connected to Neon DB successfully (%s)", DB_HOST)
        else:
            app.logger.error("Failed to connect to Neon DB pool. Check DATABASE_URL.")
            _db_error_detail = str(getattr(db, "last_error", "") or "").strip()
            for _secret_val in (_db_password, os.getenv("DATABASE_URL")):
                if _secret_val:
                    _db_error_detail = _db_error_detail.replace(_secret_val, "[redacted]")
            DB_INIT_ERROR = "Neon connection failed. Check DATABASE_URL."
            if _db_error_detail:
                DB_INIT_ERROR += f" ({_db_error_detail[:260]})"
            db = _NoOpDB()
    except Exception as neon_init_error:
        app.logger.error(f"Neon DB initialization failed: {neon_init_error}")
        DB_INIT_ERROR = "Neon DB initialization failed."
        db = _NoOpDB()
else:
    app.logger.warning("DATABASE_URL environment variable is missing. Running in limited no-op mode.")
    DB_INIT_ERROR = "DATABASE_URL is not configured."
    db = _NoOpDB()

# Primary database client & compatibility alias
supabase = db
SUPABASE_ENABLED = DB_ENABLED



# ---------------------------------------------------------------------------
# Payment Gateway – Active (restored from archive)
# ---------------------------------------------------------------------------
RAZOR_KEY = os.getenv('RAZOR_KEY_ID', '')
RAZOR_SECRET = os.getenv('RAZOR_KEY_SECRET', '')
CASHFREE_APP_ID = (os.getenv('CASHFREE_APP_ID') or os.getenv('CASHFREE_CLIENT_ID') or '').strip()
CASHFREE_SECRET_KEY = (os.getenv('CASHFREE_SECRET_KEY') or os.getenv('CASHFREE_CLIENT_SECRET') or '').strip()

ONLINE_PAYMENTS_ENABLED = True
RAZORPAY_ENABLED = bool(RAZOR_KEY and RAZOR_SECRET)


class _ArchivedCallbackHandler:
    """Safely verifies incoming callbacks/webhooks for outstanding payments without active SDK/gateway dependency."""
    gateway_id = "archived"
    gateway_name = "Archived Gateway"

    def is_configured(self) -> bool:
        return False

    def create_order(self, *args, **kwargs):
        raise RuntimeError("Payment creation is currently under maintenance. New orders cannot be created.")

    def verify_payment(self, payload: dict) -> dict:
        """Verify payment return for pending transactions initiated prior to archival."""
        order_id = payload.get("order_id") or payload.get("cf_order_id") or payload.get("razorpay_order_id") or payload.get("order_token")
        payment_id = payload.get("payment_id") or payload.get("cf_payment_id") or payload.get("razorpay_payment_id") or payload.get("payment_token")
        signature = payload.get("checkout_signature") or payload.get("razorpay_signature")

        # Razorpay HMAC verification if secret and signature present
        if signature and order_id and payment_id and RAZOR_SECRET:
            try:
                msg = f"{order_id}|{payment_id}".encode("utf-8")
                expected = hmac.new(RAZOR_SECRET.encode("utf-8"), msg, hashlib.sha256).hexdigest()
                if hmac.compare_digest(expected, signature):
                    return {
                        "verified": True,
                        "status": "PAID",
                        "order_id": order_id,
                        "payment_id": payment_id,
                        "payment_method": "Razorpay",
                        "error": None
                    }
            except Exception as e:
                app.logger.warning(f"Archived Razorpay verification error: {e}")

        # Cashfree status check fallback if secret present
        if order_id and order_id.upper().startswith("CF_") and CASHFREE_APP_ID and CASHFREE_SECRET_KEY:
            try:
                env = os.getenv("CASHFREE_ENV", "").upper()
                base_url = "https://api.cashfree.com/pg" if env == "PROD" else "https://sandbox.cashfree.com/pg"
                api_version = os.getenv("CASHFREE_API_VERSION", "2023-08-01").strip()
                headers = {
                    "x-client-id": CASHFREE_APP_ID,
                    "x-client-secret": CASHFREE_SECRET_KEY,
                    "x-api-version": api_version,
                    "Content-Type": "application/json"
                }
                with httpx.Client(timeout=10.0) as client:
                    resp = client.get(f"{base_url}/orders/{order_id}", headers=headers)
                if resp.status_code == 200:
                    data = resp.json()
                    if (data.get("order_status") or "").upper() == "PAID":
                        return {
                            "verified": True,
                            "status": "PAID",
                            "order_id": order_id,
                            "payment_id": payment_id or f"cf_{order_id}",
                            "amount_paise": amount_to_paise(data.get("order_amount")),
                            "payment_method": "Cashfree",
                            "error": None
                        }
            except Exception as e:
                app.logger.warning(f"Archived Cashfree verification error: {e}")

        return {"verified": False, "error": "Gateway is under maintenance and verification could not be validated."}

    def verify_webhook(self, headers: dict, raw_body: bytes) -> dict:
        """Verify webhooks for pending transactions initiated prior to archival."""
        # Check Cashfree webhook signature
        cf_sig = headers.get("x-webhook-signature") or headers.get("X-Webhook-Signature")
        cf_ts = headers.get("x-webhook-timestamp") or headers.get("X-Webhook-Timestamp")
        if cf_sig and cf_ts and CASHFREE_SECRET_KEY:
            try:
                data_to_sign = cf_ts.encode("utf-8") + raw_body
                computed = base64.b64encode(
                    hmac.new(CASHFREE_SECRET_KEY.encode("utf-8"), data_to_sign, hashlib.sha256).digest()
                ).decode("utf-8")
                if hmac.compare_digest(computed, cf_sig):
                    data = pyjson.loads(raw_body.decode("utf-8"))
                    order_data = data.get("data", {}).get("order", {})
                    payment_data = data.get("data", {}).get("payment", {})
                    status = (payment_data.get("payment_status") or "").upper()
                    return {
                        "verified": True,
                        "order_id": order_data.get("order_id", ""),
                        "payment_id": str(payment_data.get("cf_payment_id", "")),
                        "status": "PAID" if status == "SUCCESS" else "FAILED",
                        "error": None
                    }
            except Exception as e:
                return {"verified": False, "error": str(e)}

        # Check Razorpay webhook signature
        rzp_sig = headers.get("X-Razorpay-Signature") or headers.get("x-razorpay-signature")
        rzp_sec = (os.getenv("RAZORPAY_WEBHOOK_SECRET") or "").strip()
        if rzp_sig and rzp_sec:
            try:
                expected = hmac.new(rzp_sec.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
                if hmac.compare_digest(expected, rzp_sig):
                    data = pyjson.loads(raw_body.decode("utf-8"))
                    entity = data.get("payload", {}).get("payment", {}).get("entity", {})
                    status = entity.get("status", "")
                    return {
                        "verified": True,
                        "order_id": entity.get("order_id", ""),
                        "payment_id": entity.get("id", ""),
                        "status": "PAID" if status == "captured" else "FAILED",
                        "error": None
                    }
            except Exception as e:
                return {"verified": False, "error": str(e)}

        return {"verified": False, "error": "No valid gateway signature or webhook secret configured."}


class _ArchivedPaymentManager:
    def list_gateways(self):
        return {
            "cashfree": {"name": "Cashfree", "configured": bool(CASHFREE_APP_ID and CASHFREE_SECRET_KEY)},
            "razorpay": {"name": "Razorpay", "configured": bool(RAZOR_KEY and RAZOR_SECRET)}
        }


_archived_handler = _ArchivedCallbackHandler()
_archived_manager = _ArchivedPaymentManager()


def get_active_payment_gateway(gateway_id=None):
    gid = (gateway_id or os.getenv("PAYMENT_GATEWAY", "cashfree")).strip().lower()
    if gid == "razorpay":
        return RazorpayGateway()
    return CashfreeGateway()


def get_active_gateway(gateway_id=None):
    return get_active_payment_gateway(gateway_id)


payment_manager = _archived_manager
ACTIVE_PAYMENT_GW = get_active_payment_gateway()
app.logger.info("Payment gateways (Cashfree + Razorpay) restored and active.")


# ------------------------------
# Admin Credentials
# ------------------------------
app.config.update(
    MAIL_SERVER=os.getenv("MAIL_SERVER", "smtp.gmail.com"),
    MAIL_PORT=int(os.getenv("MAIL_PORT", "587")),
    MAIL_USE_TLS=os.getenv("MAIL_USE_TLS", "true").lower() in ("true", "1", "yes"),
    MAIL_USE_SSL=os.getenv("MAIL_USE_SSL", "false").lower() in ("true", "1", "yes"),
    MAIL_USERNAME=os.getenv("MAIL_USERNAME"),
    MAIL_PASSWORD=(os.getenv("MAIL_PASSWORD") or "").strip(),
    MAIL_DEFAULT_SENDER=(os.getenv("MAIL_DEFAULT_SENDER_NAME", "Think.4U"), os.getenv("MAIL_USERNAME") or os.getenv("MAIL_DEFAULT_SENDER", "verify-otp@think4u.org"))
)
# Resend transactional email (https://resend.com) is the primary delivery channel.
# Set RESEND_API_KEY to send through Resend; Flask-Mail stays as a fallback for
# environments where only SMTP credentials are configured.
RESEND_API_KEY = (os.getenv("RESEND_API_KEY") or "").strip()
RESEND_FROM = (os.getenv("RESEND_FROM") or "Think.4U <noreply@think4u.org>").strip()
app.config["MAIL_TIMEOUT"] = 20

mail = Mail(app)


# ------------------------------
# Upload Configuration
# ------------------------------
if os.environ.get("VERCEL") or os.environ.get("RENDER"):
    UPLOAD_FOLDER = tempfile.gettempdir()  # /tmp
else:
    UPLOAD_FOLDER = "static/uploads"
    os.makedirs(UPLOAD_FOLDER, exist_ok=True)
ALLOWED_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif'}
app.config['UPLOAD_FOLDER'] = UPLOAD_FOLDER
MAX_IMAGE_UPLOAD_MB = int(os.getenv("MAX_IMAGE_UPLOAD_MB", "15"))
MAX_VIDEO_UPLOAD_MB = int(os.getenv("MAX_VIDEO_UPLOAD_MB", "150"))
MAX_UPLOAD_MB = int(os.getenv("MAX_UPLOAD_MB", str(max(MAX_IMAGE_UPLOAD_MB, MAX_VIDEO_UPLOAD_MB))))
MAX_FORM_MEMORY_MB = int(os.getenv("MAX_FORM_MEMORY_MB", "16"))
app.config['MAX_CONTENT_LENGTH'] = MAX_UPLOAD_MB * 1024 * 1024
app.config['MAX_FORM_MEMORY_SIZE'] = MAX_FORM_MEMORY_MB * 1024 * 1024
app.config['MAX_FORM_PARTS'] = 1000



def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS

def ensure_meeting_settings_defaults(settings_dict=None):
    defaults = {
        "show_chat": True,
        "show_screen_share": True,
        "show_raise_hand": True,
        "show_participants": True,
        "record_meeting": False,
        "start_audio_muted": False,
        "start_video_hidden": False,
        "follow_me_enabled": False,
        "holidays": [],
        "request_start_time": "09:00",
        "request_end_time": "17:00",
        "allow_custom_requests": True,
        "reschedule_default_time": "10:00",
        "release_limit_date": None
    }
    if not isinstance(settings_dict, dict):
        return defaults
    for k, v in defaults.items():
        settings_dict.setdefault(k, v)
    return settings_dict


import psycopg2
from psycopg2.extras import RealDictCursor, Json as PgJson

def get_db_connection():
    db_url = os.getenv("DATABASE_URL")
    if db_url and db_url.startswith("postgres://"):
        db_url = db_url.replace("postgres://", "postgresql://", 1)
    return psycopg2.connect(db_url)

def cleanup_expired_slots_and_meetings():
    try:
        slots_res = supabase.table("appointment_slots").select("id,slot_date,slot_time,duration_minutes").eq("status", "available").execute()
        slots = slots_res.data or []
        ids_to_delete = []
        for slot in slots:
            s_date = slot.get("slot_date")
            s_time = slot.get("slot_time")
            duration = slot.get("duration_minutes") or 30
            if s_date and s_time:
                try:
                    s_time_clean = str(s_time)[:5]
                    slot_dt = datetime.strptime(f"{s_date} {s_time_clean}", "%Y-%m-%d %H:%M")
                    slot_end_dt = slot_dt + timedelta(minutes=duration)
                    if slot_end_dt < meeting_now_naive():
                        ids_to_delete.append(slot["id"])
                except Exception:
                    pass
        if ids_to_delete:
            for i in range(0, len(ids_to_delete), 50):
                chunk = ids_to_delete[i:i+50]
                supabase.table("appointment_slots").delete().in_("id", chunk).execute()
        
        meetings_res = supabase.table("appointments").select("id,appointment_date,appointment_time,requested_date,requested_time").in_("status", ["requested", "pending"]).execute()
        meetings = meetings_res.data or []
        m_ids_to_delete = []
        for m in meetings:
            m_date = m.get("appointment_date") or m.get("requested_date")
            m_time = m.get("appointment_time") or m.get("requested_time") or "00:00"
            if m_time == "TBA":
                m_time = "23:59"
            else:
                m_time = str(m_time)[:5]
            if m_date:
                try:
                    if len(m_time) == 5 and ":" in m_time:
                        m_dt = datetime.strptime(f"{m_date} {m_time}", "%Y-%m-%d %H:%M")
                    else:
                        m_dt = datetime.strptime(f"{m_date} 23:59", "%Y-%m-%d %H:%M")
                    if m_dt < meeting_now_naive():
                        m_ids_to_delete.append(m["id"])
                except Exception:
                    pass
        if m_ids_to_delete:
            for i in range(0, len(m_ids_to_delete), 50):
                chunk = m_ids_to_delete[i:i+50]
                supabase.table("appointments").delete().in_("id", chunk).execute()
    except Exception as e:
        app.logger.warning(f"cleanup_expired_slots_and_meetings failed: {e}")



# ------------------------------
# User Model for Flask-Login
# ------------------------------
class User(UserMixin):
    def __init__(self, id, email, name=None, is_admin=False, role="donor", phone=None, address=None, global_meeting_settings=None):
        self.id = id
        self.email = email
        self.name = name or 'User'
        self.is_admin = bool(is_admin)
        self.role = role or "donor"
        self.is_coordinator = self.role == "coordinator"
        self.phone = phone or ""
        self.address = address or ""
        self.username = name or email.split('@')[0]  # Extract username from email if no name
        self.global_meeting_settings = ensure_meeting_settings_defaults(global_meeting_settings)

    
    def get_display_name(self):
        """Get user's display name"""
        return self.name or self.email
    
    def get_initials(self):
        """Get user's initials for avatar"""
        if self.name:
            parts = self.name.split()
            if len(parts) >= 2:
                return (parts[0][0] + parts[-1][0]).upper()
            return self.name[0].upper()
        return self.email[0].upper()


@login_manager.user_loader
def load_user(user_id):
    """Load user from Supabase — selects only the columns needed by User()."""
    try:
        lookup_id = int(user_id) if str(user_id).isdigit() else user_id
        # Fix 5: select only the columns consumed by User.__init__ instead of
        # select('*'), which downloaded every column on every authenticated request.
        response = supabase.table('users').select(
            'id,email,name,is_admin,role,phone,address,global_meeting_settings'
        ).eq('id', lookup_id).limit(1).execute()
        if response.data:
            u = response.data[0]
            return User(
                id=u['id'],
                email=u['email'],
                name=u.get('name'),
                is_admin=u.get('is_admin', False),
                role=u.get('role', 'donor'),
                phone=u.get('phone'),
                address=u.get('address'),
                global_meeting_settings=u.get('global_meeting_settings')
            )
        return None
    except Exception as e:
        app.logger.error(f"Error loading user from Supabase: {e}")
        return None


@login_manager.unauthorized_handler
def unauthorized():
    flash("Please log in to access this page", "error")
    next_path = request.full_path.rstrip('?') if request.query_string else request.path
    return redirect(url_for('login', next=next_path))


def get_client_ip():
    forwarded_for = request.headers.get("X-Forwarded-For", "")
    if forwarded_for:
        return forwarded_for.split(",")[0].strip()
    return request.remote_addr or "unknown"


# ---------------------------------------------------------------------------
# Geo-blocking helper — country look-up with a simple in-memory cache.
# Uses ip-api.com (free tier, no key required, 45 req/min limit).
# Private / loopback IPs are never blocked (returns None).
# ---------------------------------------------------------------------------
_GEO_CACHE: dict = {}          # { ip: (country_code | None, expires_ts) }
_GEO_CACHE_TTL = 86400         # 24 hours
_GEO_CACHE_MAX = 4096          # evict oldest when full

_PRIVATE_IP_PREFIXES = (
    "127.", "10.", "192.168.", "::1", "fc", "fd",
    "169.254.", "172.16.", "172.17.", "172.18.", "172.19.",
    "172.20.", "172.21.", "172.22.", "172.23.", "172.24.",
    "172.25.", "172.26.", "172.27.", "172.28.", "172.29.",
    "172.30.", "172.31.",
)

def _is_private_ip(ip: str) -> bool:
    return ip in ("unknown", "localhost") or any(ip.startswith(p) for p in _PRIVATE_IP_PREFIXES)


def get_ip_country(ip: str) -> str | None:
    """Return the ISO-3166-1 alpha-2 country code for *ip*, or None on failure."""
    if _is_private_ip(ip):
        return None  # never block local/private IPs

    now = time.time()
    cached = _GEO_CACHE.get(ip)
    if cached:
        code, expires = cached
        if now < expires:
            return code
        del _GEO_CACHE[ip]

    try:
        resp = httpx.get(
            f"http://ip-api.com/json/{ip}",
            params={"fields": "status,countryCode"},
            timeout=2.5,
        )
        data = resp.json()
        code = data.get("countryCode") if data.get("status") == "success" else None
    except Exception:
        code = None  # fail open — don't block on lookup error

    # Evict oldest entry if cache is full
    if len(_GEO_CACHE) >= _GEO_CACHE_MAX:
        oldest_key = next(iter(_GEO_CACHE))
        del _GEO_CACHE[oldest_key]

    _GEO_CACHE[ip] = (code, now + _GEO_CACHE_TTL)
    return code


def clean_text(value, max_length=255, keep_new_lines=False):
    text = "" if value is None else str(value).strip()
    if not keep_new_lines:
        text = text.replace("\n", " ").replace("\r", " ")
    text = re.sub(r"[\x00-\x1f\x7f]", "", text)
    text = text.replace("<", "").replace(">", "")
    return text[:max_length]


def normalize_currency_text(value):
    text = str(value or "")
    text = text.replace("\u20B9", "Rs ")
    text = text.replace("â‚¹", "Rs ").replace("Ã¢â€šÂ¹", "Rs ").replace("ÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¹", "Rs ")
    text = re.sub(r"(?<!\w)\?(?=\s*\d)", "Rs ", text)
    return text


def normalize_email(value):
    email = clean_text(value, max_length=320).lower()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        return None
    return email


def normalize_phone(value):
    digits = re.sub(r"\D", "", value or "")
    return digits if len(digits) == 10 else None


def normalize_url(value, max_length=800):
    url = clean_text(value, max_length)
    if not url:
        return ""
    if not re.match(r"^https://", url, flags=re.IGNORECASE):
        return ""
    return url


def is_safe_redirect_url(target):
    """Ensure redirect destination is a relative local path, preventing open redirects."""
    if not target or not isinstance(target, str):
        return False
    parsed = urlparse(target)
    return parsed.scheme == "" and parsed.netloc == "" and target.startswith("/") and not target.startswith("//")



def normalize_meeting_time(value):
    """Return a validated 24-hour HH:MM time, or an empty string."""
    raw_value = clean_text(value, 20)
    if not raw_value:
        return ""
    for time_format in ("%H:%M", "%H:%M:%S", "%I:%M %p", "%I:%M%p"):
        try:
            return datetime.strptime(raw_value, time_format).strftime("%H:%M")
        except ValueError:
            continue
    return ""


def meeting_now_naive():
    """Current coordinator/participant time in the configured meeting timezone."""
    return datetime.now(MEETING_TIMEZONE).replace(tzinfo=None)


def db_id(value):
    """Return int ids for the existing schema while tolerating UUID strings."""
    if value is None:
        return None
    text = str(value)
    return int(text) if text.isdigit() else text


def current_db_user_id():
    if not current_user.is_authenticated:
        return None
    return db_id(current_user.id)


def coordinator_required(view_func):
    @wraps(view_func)
    @login_required
    def wrapper(*args, **kwargs):
        if current_user.is_admin or getattr(current_user, "role", "") == "coordinator":
            return view_func(*args, **kwargs)
        flash("Coordinator access required.", "error")
        return redirect(url_for("dashboard"))
    return wrapper


def validate_password_strength(password):
    if not password or len(password) < 8:
        return False, "Password must be at least 8 characters."
    if not re.search(r"[A-Z]", password):
        return False, "Password must include at least one uppercase letter."
    if not re.search(r"[a-z]", password):
        return False, "Password must include at least one lowercase letter."
    if not re.search(r"\d", password):
        return False, "Password must include at least one number."
    if not re.search(r"[^A-Za-z0-9]", password):
        return False, "Password must include at least one special character."
    return True, ""


def validate_image_upload(file_obj):
    if not file_obj or not file_obj.filename:
        return False, "No file selected"

    filename = secure_filename(file_obj.filename)
    extension = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if extension not in {"png", "jpg", "jpeg", "gif", "webp"}:
        return False, "Invalid file type. Use PNG, JPG, JPEG, GIF, or WEBP"

    file_size = get_upload_size(file_obj)
    if file_size and file_size > MAX_IMAGE_UPLOAD_MB * 1024 * 1024:
        return False, f"Image is too large. Maximum image size is {MAX_IMAGE_UPLOAD_MB} MB"

    if not (file_obj.content_type or "").startswith("image/"):
        return False, "Invalid image content type"

    try:
        probe = Image.open(file_obj.stream)
        probe.verify()
        file_obj.stream.seek(0)
    except Exception:
        return False, "Uploaded file is not a valid image"

    return True, filename


def get_upload_size(file_obj):
    try:
        current_pos = file_obj.stream.tell()
        file_obj.stream.seek(0, os.SEEK_END)
        size = file_obj.stream.tell()
        file_obj.stream.seek(current_pos)
        return size
    except Exception:
        return int(file_obj.content_length or 0)


def validate_media_upload(file_obj, media_type):
    if not file_obj or not file_obj.filename:
        return False, "No file selected"

    filename = secure_filename(file_obj.filename)
    extension = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if media_type == "video":
        if extension not in {"mp4", "webm", "mov"}:
            return False, "Invalid video type. Use MP4, WEBM, or MOV"
        file_size = get_upload_size(file_obj)
        if file_size and file_size > MAX_VIDEO_UPLOAD_MB * 1024 * 1024:
            return False, f"Video is too large. Maximum video size is {MAX_VIDEO_UPLOAD_MB} MB"
        ctype = (file_obj.content_type or "").lower()
        if not ctype.startswith("video/") and ctype != "application/octet-stream":
            return False, "Invalid video content type"
        return True, filename

    return validate_image_upload(file_obj)


def upload_site_media(file_obj, media_type, folder="home"):
    is_valid, validation_message = validate_media_upload(file_obj, media_type)
    if not is_valid:
        raise ValueError(validation_message)

    safe_filename = secure_filename(file_obj.filename)
    name, ext = os.path.splitext(safe_filename)
    unique_filename = f"{folder}/{media_type}/{name}_{uuid.uuid4().hex[:12]}{ext.lower()}"
    file_obj.stream.seek(0)
    file_data = file_obj.read()

    # Priority 1: Cloudflare R2 (https://media.think4u.org/...)
    if is_r2_configured():
        ok, r2_url, r2_err = upload_to_r2(file_data, unique_filename, content_type=file_obj.content_type)
        if ok and r2_url:
            return r2_url
        app.logger.warning(f"R2 upload failed, falling back: {r2_err}")

    # Priority 2: Local uploads fallback with media.think4u.org URL formatting
    clean_folder = folder.strip("/").strip()
    uploads_dir = os.path.join(os.getcwd(), "static", "uploads", clean_folder, media_type)
    os.makedirs(uploads_dir, exist_ok=True)
    local_filename = f"{name}_{uuid.uuid4().hex[:12]}{ext.lower()}"
    local_path = os.path.join(uploads_dir, local_filename)
    with open(local_path, "wb") as f:
        f.write(file_data)
    return format_r2_url(f"{clean_folder}/{media_type}/{local_filename}")


def is_allowed_media_url(media_url):
    """Validate a media URL is from an accepted source (Cloudflare R2 or local uploads)."""
    url_str = (media_url or "").strip()
    if not url_str:
        return False
    # Cloudflare R2 media domain (starts with media.think4u.org)
    if is_r2_media_url(url_str) or "media.think4u.org" in url_str:
        return True
    if url_str.startswith("/static/uploads/"):
        return True
    return False


# Backward-compatible alias kept for any code still referencing the old name.
is_allowed_supabase_media_url = is_allowed_media_url


# ---------------------------------------------------------------------------
# MEDIA PROXY LAYER
# ---------------------------------------------------------------------------
# Public pages NEVER expose media.think4u.org URLs directly.
# Every media asset is served through /m/<uuid>, which looks up the real R2
# URL in the DB and proxies or redirects the request server-side.
# The media.think4u.org domain is an internal implementation detail only.
# ---------------------------------------------------------------------------

def attach_media_display_urls(media_rows):
    """Replace raw R2 URLs with the internal proxy URL /m/<uuid> so that
    media.think4u.org is never exposed to the browser."""
    for row in media_rows:
        uid = row.get("uuid")
        if uid:
            row["display_url"] = f"/m/{str(uid)}"
        else:
            # Fallback: still hide the origin; serve via legacy /site-media/<id>
            row["display_url"] = url_for("site_media_proxy", media_id=row["id"], _external=False)
    return media_rows


def attach_program_image_display_urls(program_rows):
    for row in program_rows:
        img_url = row.get("image_url") or ""
        if img_url and ("media.think4u.org" in img_url or is_r2_media_url(img_url)):
            row["image_display_url"] = url_for("program_image_proxy", program_id=row.get("id"), _external=False)
        else:
            row["image_display_url"] = img_url
    return program_rows


def stream_remote_media(media_url, fallback_mime="application/octet-stream"):
    if not is_allowed_media_url(media_url):
        abort(404)

    client = httpx.Client(
        timeout=httpx.Timeout(30.0, connect=10.0),
        follow_redirects=True,
    )
    upstream_headers = {"Accept-Encoding": "identity"}
    if request.headers.get("Range"):
        upstream_headers["Range"] = request.headers["Range"]

    try:
        upstream_request = client.build_request("GET", media_url, headers=upstream_headers)
        upstream_response = client.send(upstream_request, stream=True)
    except httpx.HTTPError as exc:
        client.close()
        app.logger.warning("Media proxy fetch failed: %s", exc)
        abort(502)

    if upstream_response.status_code in {401, 403, 404} or upstream_response.status_code >= 500:
        status_code = upstream_response.status_code
        upstream_response.close()
        client.close()
        abort(404 if status_code in {401, 403, 404} else 502)

    response_headers = {}
    for header_name in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges", "ETag", "Last-Modified"):
        value = upstream_response.headers.get(header_name)
        if value:
            response_headers[header_name] = value
    response_headers.setdefault("Content-Type", fallback_mime)
    # Long cache on the proxy — R2 file content is immutable once written
    response_headers["Cache-Control"] = "public, max-age=86400, s-maxage=604800"

    def generate():
        try:
            for chunk in upstream_response.iter_bytes():
                if chunk:
                    yield chunk
        finally:
            upstream_response.close()
            client.close()

    return Response(
        generate(),
        status=upstream_response.status_code,
        headers=response_headers,
        direct_passthrough=True,
    )


@app.route("/m/<media_uuid>")
@app.route("/<media_uuid>")
def media_proxy(media_uuid):
    """Public media proxy: /m/<uuid> or /<uuid> -> looks up real R2 URL in DB -> streams.
    The media.think4u.org origin is never revealed to the client."""
    # Validate UUID format to prevent injection / route conflicts
    try:
        import uuid as _uuid_mod
        parsed_uuid = str(_uuid_mod.UUID(str(media_uuid).strip()))
    except (ValueError, AttributeError):
        abort(404)

    try:
        response = supabase.table("media_assets").select("uuid,url,media_type,is_published") \
            .eq("uuid", parsed_uuid).limit(1).execute()
        media = (response.data or [None])[0]
    except Exception as exc:
        app.logger.warning("Media proxy lookup failed: %s", exc)
        abort(404)

    if not media:
        abort(404)
    # Unpublished assets are only accessible to admins
    if not media.get("is_published") and not (
        current_user.is_authenticated and getattr(current_user, "is_admin", False)
    ):
        abort(404)

    fallback_mime = "video/mp4" if media.get("media_type") == "video" else "image/jpeg"
    target_url = media.get("url")
    if not target_url:
        abort(404)

    # For external / CDN hosted media (like Cloudflare R2), redirect via 307 Temporary Redirect.
    # This keeps think4u.org/m/<uuid> as the canonical link in DB and templates while
    # allowing the browser to stream directly from Cloudflare R2's global edge without
    # hitting serverless payload limits (4.5MB on Vercel) or execution timeouts.
    if is_allowed_media_url(target_url) and target_url.startswith("http"):
        resp = redirect(target_url, code=307)
        resp.headers["Cache-Control"] = "public, max-age=86400, s-maxage=604800"
        return resp

    return stream_remote_media(target_url, fallback_mime=fallback_mime)


@app.route("/site-media/<media_id>")
def site_media_proxy(media_id):
    """Legacy route kept for backwards compatibility with old bookmarked URLs."""
    try:
        response = supabase.table("media_assets").select("*").eq("id", db_id(media_id)).limit(1).execute()
        media = (response.data or [None])[0]
    except Exception as exc:
        app.logger.warning("Media proxy lookup failed: %s", exc)
        abort(404)

    if not media:
        abort(404)
    if not media.get("is_published") and not (current_user.is_authenticated and getattr(current_user, "is_admin", False)):
        abort(404)

    # Redirect to the canonical UUID URL if available
    if media.get("uuid"):
        return redirect(url_for("media_proxy", media_uuid=str(media["uuid"])), 301)

    fallback_mime = "video/mp4" if media.get("media_type") == "video" else "image/jpeg"
    return stream_remote_media(media.get("url"), fallback_mime=fallback_mime)



@app.route("/program-image/<program_id>")
def program_image_proxy(program_id):
    try:
        response = supabase.table("programs").select("id,status,image_url").eq("id", db_id(program_id)).limit(1).execute()
        program = (response.data or [None])[0]
    except Exception as exc:
        app.logger.warning("Program image proxy lookup failed: %s", exc)
        abort(404)

    if not program:
        abort(404)
    if (program.get("status") or "").lower() != "active" and not (current_user.is_authenticated and getattr(current_user, "is_admin", False)):
        abort(404)
    return stream_remote_media(program.get("image_url"), fallback_mime="image/jpeg")


def fetch_media_assets(placement=None, media_type=None, limit=12):
    try:
        query = supabase.table("media_assets").select("*").eq("is_published", True)
        if placement:
            query = query.eq("placement", placement)
        if media_type:
            query = query.eq("media_type", media_type)
        response = query.order("sort_order").order("created_at", desc=True).limit(limit).execute()
        return attach_media_display_urls(response.data or [])
    except Exception as e:
        app.logger.warning(f"Media assets lookup skipped: {e}")
        return []


CMS_DEFAULTS = {
    "site_title": "Think.4U - Community Charity Platform",
    "meta_description": "Think.4U supports education, empowerment, health, and community impact programs.",
    "hero_subtitle": "Making a Difference in Our Community",
    "mission_text": "Think.4U is a community charity platform dedicated to education, empowerment, health, and measurable social impact.",
    "impact_people": "10K+",
    "impact_education": "2K+",
    "impact_families": "5K+",
    "cta_title": "Ready to Make a Difference?",
    "cta_subtitle": "Support a program, fundraiser, or event and track your contribution securely.",
    "org_name": "Think.4U Trust",
    "reg_number": "",
    "tax_id": "",
    "cert_80g": "",
    "contact_email": "info@think4u.org",
    "contact_phone": "+91 99591 28946",
    "contact_whatsapp": "+91 99591 28946",
    "contact_address": "Flat no: 203, Surabhi residency gangastan dullapally hyderabad Telangana pin 500014",
    "geo_latitude": "17.5485038",
    "geo_longitude": "78.4631349",
    "google_maps_url": "https://www.google.com/maps/place/17%C2%B032'54.6%22N+78%C2%B027'47.3%22E/@17.5485038,78.46056,17z/data=!3m1!4b1!4m4!3m3!8m2!3d17.5485038!4d78.4631349?hl=en&entry=ttu&g_ep=EgoyMDI2MDkxMy4wIKXMDSoASAFQAw%3D%3D",
    "google_maps_embed_url": "https://www.google.com/maps?q=17.5485038,78.4631349&output=embed",
    "social_facebook": "",
    "social_twitter": "",
    "social_instagram": "https://www.instagram.com/think.4u",
    "social_youtube": "https://www.youtube.com/@Think.4U-h9g",
    "social_linkedin": "",
    "maintenance_enabled": "false",
    "maintenance_start": "",
    "maintenance_end": "",
    "maintenance_message": "We are performing scheduled maintenance. Please try again shortly.",
    "maintenance_status": "Maintenance in progress",
    "maintenance_components": "Website and user dashboard\nAppointment booking and secure meetings\nDonations and payment verification\nNotifications and account services",
    "app_version": APP_RELEASE_VERSION,
    "app_version_notes": "",
}


def upsert_cms_value(key, value):
    clean_key = clean_text(key, 120)
    if not clean_key:
        return
    clean_value = clean_text(value, 3000, keep_new_lines=True)
    supabase.table("cms_content").upsert({
        "key": clean_key,
        "value": clean_value,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }, on_conflict="key").execute()
    CMS_CACHE[clean_key] = clean_value
    CMS_CACHE_EXPIRY[clean_key] = int(datetime.now(timezone.utc).timestamp()) + CMS_CACHE_TTL_SECONDS


def ensure_cms_defaults():
    try:
        existing_response = supabase.table("cms_content").select("key").execute()
        existing_keys = {item.get("key") for item in (existing_response.data or [])}
        missing_rows = [
            {"key": key, "value": value, "created_at": datetime.now(timezone.utc).isoformat()}
            for key, value in CMS_DEFAULTS.items()
            if key not in existing_keys
        ]
        if missing_rows:
            supabase.table("cms_content").insert(missing_rows).execute()
    except Exception as e:
        app.logger.warning(f"CMS defaults could not be ensured: {e}")


def get_recent_user_donations(user_id, email=None, limit=5):
    try:
        response = supabase.table("donations") \
            .select("*") \
            .eq("user_id", db_id(user_id)) \
            .order("created_at", desc=True) \
            .limit(limit) \
            .execute()
        rows = response.data or []
        if rows or not email:
            return rows
    except Exception:
        rows = []

    try:
        response = supabase.table("donations") \
            .select("*") \
            .eq("email", email) \
            .order("created_at", desc=True) \
            .limit(limit) \
            .execute()
        return response.data or []
    except Exception:
        return []


def normalize_donation_purpose(data):
    raw_type = clean_text(data.get("purpose_type") or "self", 40).lower()
    purpose_type = raw_type if raw_type in {"self", "program", "fundraiser", "event"} else "self"
    purpose_id = clean_text(data.get("purpose_id"), 80)
    purpose_label = clean_text(data.get("purpose_label"), 220)

    if purpose_type == "self":
        return "self", "", purpose_label or "Self donation"

    if not purpose_label and purpose_id:
        table_name = {
            "program": "programs",
            "fundraiser": "fundraisers",
            "event": "volunteer_events",
        }.get(purpose_type)
        try:
            response = supabase.table(table_name).select("title").eq("id", db_id(purpose_id)).limit(1).execute()
            row = (response.data or [None])[0]
            purpose_label = row.get("title") if row else ""
        except Exception:
            purpose_label = ""

    return purpose_type, purpose_id, purpose_label or f"{purpose_type.title()} donation"


def donation_context_from_args(args):
    data = {
        "purpose_type": args.get("purpose_type") or "self",
        "purpose_id": args.get("purpose_id") or "",
        "purpose_label": args.get("purpose_label") or "",
    }
    for key, purpose_type in (("program_id", "program"), ("fundraiser_id", "fundraiser"), ("event_id", "event")):
        if args.get(key):
            data["purpose_type"] = purpose_type
            data["purpose_id"] = args.get(key)
    purpose_type, purpose_id, purpose_label = normalize_donation_purpose(data)
    return {
        "purpose_type": purpose_type,
        "purpose_id": purpose_id,
        "purpose_label": purpose_label,
    }


def get_next_donation_number(user_id=None, email=None):
    try:
        query = supabase.table("donations").select("id", count="exact")
        if user_id is not None:
            query = query.eq("user_id", db_id(user_id))
        elif email:
            query = query.eq("email", email)
        response = query.execute()
        return (response.count or len(response.data or [])) + 1
    except Exception:
        return secrets.randbelow(900000) + 100000


def make_donation_ref(user_id=None, email=None):
    donation_number = get_next_donation_number(user_id=user_id, email=email)
    user_part = str(user_id or "SELF").replace("-", "").upper()
    if len(user_part) > 12:
        user_part = user_part[-12:]
    return f"T4U-U{user_part}-D{donation_number:06d}-{secrets.token_hex(2).upper()}", donation_number


def generated_password():
    return f"{secrets.token_urlsafe(12)}A1!"


def send_generated_password_email(email, name, password):
    safe_name = clean_text(name, 120) or "Supporter"
    body = render_template(
        "emails/account_created_email.html",
        recipient_name=safe_name,
        email=normalize_email(email),
        temporary_password=password,
    )
    send_email_async(
        subject="Think.4U account created",
        recipients=[email],
        html=build_branded_email("Your Think.4U account is ready", body)
    )


def get_or_create_public_donor(name, email=None, phone=None, address=""):
    generated = None
    try:
        existing_row = None
        if email:
            existing_response = supabase.table("users").select("*").eq("email", email).limit(1).execute()
            existing_row = (existing_response.data or [None])[0]
        if not existing_row and phone:
            existing_response = supabase.table("users").select("*").eq("phone", phone).limit(1).execute()
            existing_row = (existing_response.data or [None])[0]

        if existing_row:
            update_payload = {
                "name": existing_row.get("name") or clean_text(name, 120),
                "phone": existing_row.get("phone") or phone,
                "address": existing_row.get("address") or clean_text(address, 500),
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
            if email and not existing_row.get("email"):
                update_payload["email"] = email
            if email:
                update_payload["email_verified"] = True
            try:
                updated = supabase.table("users").update(update_payload).eq("id", existing_row["id"]).execute()
                return (updated.data or [existing_row])[0], generated
            except Exception:
                return existing_row, generated

        generated = generated_password()
        final_email = email or f"donor_{phone or secrets.token_hex(4)}@think4u.local"
        payload = {
            "email": final_email,
            "name": clean_text(name, 120) or final_email.split("@")[0],
            "phone": phone,
            "address": clean_text(address, 500),
            "password_hash": generate_password_hash(generated),
            "is_admin": False,
            "role": "donor",
            "email_verified": bool(email),
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        try:
            created = supabase.table("users").insert(payload).execute()
        except Exception:
            payload.pop("phone", None)
            payload.pop("address", None)
            payload.pop("email_verified", None)
            created = supabase.table("users").insert(payload).execute()
        return (created.data or [None])[0], generated
    except Exception as e:
        app.logger.error(f"Public donor create failed: {e}")
        return None, None


def update_fundraiser_raised(donation):
    if donation.get("purpose_type") != "fundraiser" or not donation.get("purpose_id"):
        return
    try:
        fundraiser_id = db_id(donation.get("purpose_id"))
        response = supabase.table("fundraisers").select("raised_amount").eq("id", fundraiser_id).limit(1).execute()
        row = (response.data or [None])[0]
        current_raised = Decimal(str((row or {}).get("raised_amount") or 0))
        amount_rupees = Decimal(str(int(donation.get("amount") or 0))) / Decimal("100")
        supabase.table("fundraisers").update({
            "raised_amount": current_raised + amount_rupees,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }).eq("id", fundraiser_id).execute()
    except Exception as e:
        app.logger.warning(f"Fundraiser raised amount update skipped: {e}")


def apply_paid_donation_effects(donation):
    user_id = donation.get("user_id")
    if user_id:
        create_notification_for_user(
            user_id,
            "Donation successful",
            f"Your donation of Rs {donation.get('amount', 0)/100:.2f} for {donation.get('purpose_label') or 'Think.4U'} was received successfully."
        )
    update_fundraiser_raised(donation)
    try:
        send_donation_receipt_email_if_needed(donation)
    except Exception as e:
        app.logger.warning(f"Auto-receipt email dispatch failed: {e}")


def jitsi_domain():
    domain = (JITSI_MEET_DOMAIN or "meet.domain.com").strip()
    domain = re.sub(r"^https?://", "", domain, flags=re.IGNORECASE).strip("/")
    return domain or "meet.domain.com"


def jitsi_origin():
    return f"https://{jitsi_domain()}"


def jitsi_api_script_url():
    if JITSI_API_SCRIPT_URL:
        return JITSI_API_SCRIPT_URL
    return f"{jitsi_origin()}/external_api.js"


def jitsi_room_slug(seed_text):
    slug = re.sub(r"[^A-Za-z0-9-]+", "-", seed_text or "").strip("-")
    if not slug:
        slug = uuid.uuid4().hex[:12]
    prefix = re.sub(r"[^A-Za-z0-9-]+", "-", JITSI_ROOM_PREFIX).strip("-") or "Think4U"
    if not slug.lower().startswith(prefix.lower()):
        slug = f"{prefix}-{slug}"
    return slug[:96]


def jitsi_room_name(seed_text):
    return jitsi_room_slug(seed_text)


def jitsi_room_slug_from_name(room_name):
    room_name = (room_name or "").strip("/")
    return room_name.rsplit("/", 1)[-1] if "/" in room_name else room_name


def jitsi_room_from_url_or_seed(meet_url, seed_text):
    parsed = urlparse((meet_url or "").strip())
    path = parsed.path.strip("/") if parsed.scheme and parsed.netloc else ""
    if path:
        return jitsi_room_name(path.rsplit("/", 1)[-1])
    return jitsi_room_name(seed_text)


def build_meet_url(seed_text):
    return f"{jitsi_origin()}/{jitsi_room_name(seed_text)}"


def read_jitsi_private_key():
    if JITSI_JWT_PRIVATE_KEY:
        return JITSI_JWT_PRIVATE_KEY.replace("\\n", "\n")
    if JITSI_JWT_PRIVATE_KEY_FILE:
        try:
            with open(JITSI_JWT_PRIVATE_KEY_FILE, "r", encoding="utf-8") as key_file:
                return key_file.read()
        except OSError as exc:
            app.logger.warning("Unable to read Jitsi private key file: %s", exc)
    return ""


def jitsi_jwt_kid():
    return (JITSI_JWT_KID or JITSI_JWT_KEY_ID or "").strip()


def build_jitsi_jwt(room_name, display_name, email=None, moderator=False, user_id=None, avatar_url=None):
    signing_key = read_jitsi_private_key() or JITSI_JWT_SECRET
    jwt_kid = jitsi_jwt_kid()
    if not signing_key or not pyjwt:
        if signing_key and not pyjwt:
            app.logger.warning("Jitsi JWT private key is configured but PyJWT is not installed.")
        return ""

    now = int(datetime.now(timezone.utc).timestamp())
    room_slug = jitsi_room_slug_from_name(room_name)
    room_claim = JITSI_JWT_ROOM_CLAIM.replace("{room}", room_slug) if JITSI_JWT_ROOM_CLAIM else room_slug
    payload = {
        "aud": JITSI_JWT_AUDIENCE or "jitsi",
        "iss": JITSI_JWT_ISSUER or "chat",
        "sub": JITSI_JWT_SUBJECT or jitsi_domain(),
        "room": room_claim,
        "nbf": now - 10,
        "iat": now,
        "exp": now + max(300, JITSI_JWT_TTL_SECONDS),
        "context": {
            "features": {
                "livestreaming": JITSI_FEATURE_LIVESTREAMING,
                "file-upload": JITSI_FEATURE_FILE_UPLOAD,
                "outbound-call": JITSI_FEATURE_OUTBOUND_CALL,
                "sip-outbound-call": JITSI_FEATURE_SIP_OUTBOUND_CALL,
                "transcription": JITSI_FEATURE_TRANSCRIPTION,
                "list-visitors": JITSI_FEATURE_LIST_VISITORS,
                "recording": JITSI_FEATURE_RECORDING,
                "flip": JITSI_FEATURE_FLIP,
                # A token is the policy boundary: standard participants do
                # not receive permission to start screen sharing.
                "screen-sharing": bool(moderator and JITSI_FEATURE_SCREEN_SHARING),
            },
            "user": {
                "hidden-from-recorder": False,
                "id": clean_text(user_id or JITSI_DEFAULT_USER_ID or email or display_name, 160),
                "name": clean_text(display_name, 120) or "Think.4U User",
                "avatar": normalize_url(avatar_url or JITSI_DEFAULT_AVATAR_URL),
                "email": normalize_email(email) or "",
                # token_affiliation on the Jitsi server maps owner/member to
                # moderator/participant. Do not rely on room defaults here.
                "affiliation": "owner" if moderator else "member",
                "moderator": bool(moderator),
            }
        },
    }
    return pyjwt.encode(
        payload,
        signing_key,
        algorithm=JITSI_JWT_ALGORITHM,
        headers={"kid": jwt_kid} if jwt_kid else None,
    )


def generate_ics_string(appointment, attendee_email=None, meet_url=None, coordinator_email=None):
    date_str = str(appointment.get("scheduled_date") or appointment.get("appointment_date")).strip()
    time_str = str(appointment.get("scheduled_time") or appointment.get("appointment_time") or "").strip()
    dt_str = f"{date_str} {time_str}".strip()
    
    parsed_dt = None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%d-%m-%Y %H:%M:%S", "%d-%m-%Y %H:%M"):
        try:
            parsed_dt = datetime.strptime(dt_str, fmt)
            break
        except ValueError:
            continue
            
    if not parsed_dt:
        parsed_dt = datetime.now() + timedelta(days=1)
        
    start_ics = parsed_dt.strftime("%Y%m%dT%H%M%S")
    end_ics = (parsed_dt + timedelta(minutes=30)).strftime("%Y%m%dT%H%M%S")
    now_ics = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    
    uid = appointment.get('uuid') or secrets.token_urlsafe(8)
    summary = appointment.get('purpose', 'Meeting')
    description = f"Join your secure Think.4U meeting via your dashboard.\\n"
    if meet_url:
        description += f"Meeting Link: {meet_url}"
    organizer_email = coordinator_email if coordinator_email else "noreply@think4u.org"
    
    ics_lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Think.4U//Appointments//EN",
        "METHOD:REQUEST",
        "BEGIN:VEVENT",
        f"UID:{uid}@think4u.org",
        f"DTSTAMP:{now_ics}",
        f"DTSTART:{start_ics}",
        f"DTEND:{end_ics}",
        f"SUMMARY:Think.4U Appointment: {summary}",
        f"DESCRIPTION:{description}",
        f"ORGANIZER;CN=Think.4U Coordinator:mailto:{organizer_email}"
    ]
    if attendee_email:
        ics_lines.append(f"ATTENDEE;ROLE=REQ-PARTICIPANT;PARTSTAT=NEEDS-ACTION;RSVP=TRUE:mailto:{attendee_email}")
    if coordinator_email and coordinator_email != attendee_email:
        ics_lines.append(f"ATTENDEE;ROLE=REQ-PARTICIPANT;PARTSTAT=ACCEPTED;RSVP=FALSE:mailto:{coordinator_email}")
        
    ics_lines.extend(["END:VEVENT", "END:VCALENDAR"])
    return "\r\n".join(ics_lines)


def appointment_join_url(appointment, external=False):
    appointment_uuid = appointment.get("uuid") if appointment else None
    if appointment_uuid:
        try:
            return url_for("meeting_room", appointment_uuid=appointment_uuid, _external=external)
        except RuntimeError:
            pass
    return (appointment or {}).get("meet_url") or ""


def send_meeting_update_email(recipient, name, appointment, subject="Think.4U meeting update", coordinator_email=None, coordinator_name=None):
    if not recipient:
        return
    meet_url = appointment_join_url(appointment, external=True)
    scheduled_date = appointment.get("scheduled_date") or appointment.get("appointment_date") or "TBA"
    scheduled_time = appointment.get("scheduled_time") or appointment.get("appointment_time") or "TBA"
    ics_url = url_for("download_calendar", appointment_uuid=appointment.get("uuid"), _external=True)
    
    # 1. Send to User
    ics_data_user = generate_ics_string(appointment, attendee_email=recipient, meet_url=meet_url, coordinator_email=coordinator_email)
    attachments_user = [("invite.ics", "text/calendar; method=REQUEST", ics_data_user, "inline", {"Content-Class": "urn:content-classes:calendarmessage"})]
    
    user_html = render_template(
        "emails/meeting_scheduled_email.html",
        recipient_name=clean_text(name, 120) or "Supporter",
        scheduled_date=str(scheduled_date), scheduled_time=str(scheduled_time),
        coordinator_name=clean_text(coordinator_name, 120), meeting_url=meet_url,
        calendar_url=ics_url,
    )
    
    send_email_async(
        subject=subject,
        recipients=[recipient],
        attachments=attachments_user,
        html=build_branded_email("Think.4U Meeting Schedule", user_html)
    )
    
    # 2. Send to Coordinator
    if coordinator_email and coordinator_email != recipient:
        ics_data_coord = generate_ics_string(appointment, attendee_email=recipient, meet_url=meet_url, coordinator_email=coordinator_email)
        attachments_coord = [("invite.ics", "text/calendar; method=REQUEST", ics_data_coord, "inline", {"Content-Class": "urn:content-classes:calendarmessage"})]
        
        coord_html = render_template(
            "emails/meeting_scheduled_email.html",
            recipient_name=clean_text(coordinator_name, 120) or "Coordinator",
            scheduled_date=str(scheduled_date), scheduled_time=str(scheduled_time),
            coordinator_name="", meeting_url=meet_url, calendar_url=ics_url,
        )
        
        send_email_async(
            subject=f"Coordinator: {subject}",
            recipients=[coordinator_email],
            attachments=attachments_coord,
            html=build_branded_email("Think.4U Meeting Schedule", coord_html)
        )


class SimplePagination:
    def __init__(self, items, total, page, per_page):
        self.items = items
        self.total = total
        self.page = page
        self.per_page = per_page
        self.pages = (total + per_page - 1) // per_page if total else 1
        self.has_prev = page > 1
        self.has_next = page < self.pages
        self.prev_num = page - 1 if self.has_prev else None
        self.next_num = page + 1 if self.has_next else None


def generate_csrf_token():
    token = session.get("_csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        session["_csrf_token"] = token
    return token


def verify_csrf_token():
    if request.method in {"GET", "HEAD", "OPTIONS"}:
        return True
    if request.endpoint in {"payment_success_redirect", "payment_webhook", "api_payment_webhook", "auth_google_credential"}:
        return True
    # Accept the standard header and the legacy spelling used by older cached
    # meeting pages. Both values are verified against the per-session token.
    provided = (
        request.form.get("csrf_token")
        or request.headers.get("X-CSRF-Token")
        or request.headers.get("X-CSRFToken")
    )
    if not provided and request.is_json:
        try:
            body = request.get_json(silent=True) or {}
            provided = body.get("csrf_token") or body.get("_csrf_token")
        except Exception:
            pass
    expected = session.get("_csrf_token")
    return bool(expected and provided and secrets.compare_digest(provided, expected))


def rate_limit_key(endpoint, identifier=None):
    ip = get_client_ip()
    suffix = identifier or ip
    return f"{endpoint}:{suffix}"


def is_rate_limited(key, max_requests=RATE_LIMIT_MAX_REQUESTS, window_seconds=RATE_LIMIT_WINDOW_SECONDS):
    now = datetime.now(timezone.utc).timestamp()
    queue = REQUEST_RATE_STATE[key]
    while queue and (now - queue[0]) > window_seconds:
        queue.popleft()
    if len(queue) >= max_requests:
        return True
    queue.append(now)
    return False


def record_failed_login(identity):
    now = datetime.now(timezone.utc).timestamp()
    state = FAILED_LOGIN_STATE.get(identity, {"count": 0, "blocked_until": 0})
    if now < state["blocked_until"]:
        return
    state["count"] += 1
    if state["count"] >= LOGIN_MAX_ATTEMPTS:
        state["blocked_until"] = now + LOGIN_BLOCK_SECONDS
        state["count"] = 0
    FAILED_LOGIN_STATE[identity] = state


def reset_failed_login(identity):
    FAILED_LOGIN_STATE.pop(identity, None)


def get_login_block_remaining(identity):
    state = FAILED_LOGIN_STATE.get(identity)
    if not state:
        return 0
    remaining = int(state.get("blocked_until", 0) - datetime.now(timezone.utc).timestamp())
    return remaining if remaining > 0 else 0


def generate_math_captcha(purpose):
    a = secrets.randbelow(9) + 1
    b = secrets.randbelow(9) + 1
    answer = a + b
    session[f"captcha_{purpose}"] = str(answer)
    return f"{a} + {b} = ?"


def verify_math_captcha(purpose, answer):
    expected = session.get(f"captcha_{purpose}")
    return bool(expected and answer and expected == str(answer).strip())


def generate_otp():
    return f"{secrets.randbelow(1000000):06d}"


# OTP codes are stored only as keyed HMAC-SHA256 hashes (salted per code).
# The key comes from the server environment, so a leaked session cookie cannot
# be used to brute-force the 6 digit code offline.
OTP_HASH_SECRET = (os.getenv("OTP_SECRET") or os.getenv("SECRET_KEY") or "dev-otp-secret").encode("utf-8")
OTP_HASH_PREFIX = "hmac_sha256"


def hash_otp_code(otp_code):
    """Hash an OTP code with a random salt and the server secret."""
    salt = secrets.token_hex(16)
    code = clean_text(str(otp_code or ""), 10)
    digest = hmac.new(OTP_HASH_SECRET, f"{salt}:{code}".encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{OTP_HASH_PREFIX}${salt}${digest}"


def verify_otp_hash(stored_hash, otp_code):
    """Check an OTP code against its stored hash. Old werkzeug hashes still work."""
    stored_hash = str(stored_hash or "")
    code = clean_text(str(otp_code or ""), 10)
    if not stored_hash or not code:
        return False
    if stored_hash.startswith(OTP_HASH_PREFIX + "$"):
        parts = stored_hash.split("$", 2)
        if len(parts) != 3:
            return False
        _, salt, digest = parts
        candidate = hmac.new(OTP_HASH_SECRET, f"{salt}:{code}".encode("utf-8"), hashlib.sha256).hexdigest()
        return secrets.compare_digest(candidate, digest)
    try:
        return check_password_hash(stored_hash, code)
    except Exception:
        return False


def set_pending_otp(flow, email, payload):
    otp = generate_otp()
    session[f"pending_{flow}"] = {
        "email": email,
        "otp_hash": hash_otp_code(otp),
        "expires_at": int(datetime.now(timezone.utc).timestamp()) + OTP_EXPIRY_SECONDS,
        "attempts": 0,
        "payload": payload,
    }
    return otp


def validate_pending_otp(flow, otp_code):
    pending = session.get(f"pending_{flow}")
    if not pending:
        return False, "Verification session expired. Please try again."
    if int(datetime.now(timezone.utc).timestamp()) > pending.get("expires_at", 0):
        session.pop(f"pending_{flow}", None)
        return False, "OTP expired. Please try again."
    if not verify_otp_hash(pending.get("otp_hash", ""), clean_text(otp_code, 10)):
        pending["attempts"] = pending.get("attempts", 0) + 1
        session[f"pending_{flow}"] = pending
        if pending["attempts"] >= 5:
            session.pop(f"pending_{flow}", None)
            return False, "Too many invalid OTP attempts. Please start again."
        return False, "Invalid OTP."
    return True, pending


def send_otp_email(email, otp_code, flow_label):
    subject = f"Think.4U {flow_label} OTP"
    site_url = get_public_site_url()
    html_content = render_template(
        "emails/otp_email.html",
        otp=otp_code,
        expires_minutes=max(1, OTP_EXPIRY_SECONDS // 60),
        flow_label=flow_label,
        logo_url=f"{site_url}/static/images/updated_main_logo.jpeg",
        website_url=site_url,
    )
    ok, _err = send_email_sync(subject=subject, recipients=[email], html=html_content)
    return ok


@app.route("/resend-otp/<flow>", methods=["POST"])
def resend_otp(flow):
    pending = session.get(f"pending_{flow}")
    if not pending:
        return jsonify({"error": "No pending verification found. Please start over."}), 400
        
    email = pending.get("email")
    if not email:
        return jsonify({"error": "Invalid session data."}), 400
        
    otp = generate_otp()
    pending["otp_hash"] = hash_otp_code(otp)
    pending["expires_at"] = int(datetime.now(timezone.utc).timestamp()) + OTP_EXPIRY_SECONDS
    pending["attempts"] = 0
    session[f"pending_{flow}"] = pending
    
    flow_labels = {
        "login": "Login",
        "signup": "Account Verification",
        "donation_public": "Donation Verification",
        "profile_update": "Profile Update"
    }
    label = flow_labels.get(flow, "Verification")
    
    email_sent = send_otp_email(email, otp, label)
    if not email_sent:
        if DEV_OTP_FALLBACK_ENABLED:
            app.logger.warning(f"DEV OTP fallback (resend {flow}) for {email}: {otp}")
            return jsonify({"ok": True, "message": "Development OTP printed in server terminal"}), 200
        return jsonify({"error": "Unable to send OTP email right now."}), 503
        
    return jsonify({"ok": True, "message": "A new OTP has been sent to your email."}), 200


def create_notification_for_user(user_id, title, body):
    try:
        supabase.table("notifications").insert({
            "user_id": user_id,
            "title": clean_text(title, 120),
            "body": clean_text(normalize_currency_text(body), 500, keep_new_lines=True),
            "created_at": datetime.now(timezone.utc).isoformat()
        }).execute()
        trim_user_notifications(user_id=user_id, max_keep=4)
    except Exception as e:
        app.logger.warning(f"Notification insert skipped: {e}")


def create_notification_for_email(email, title, body):
    try:
        user_response = supabase.table("users").select("id").eq("email", email).limit(1).execute()
        if user_response.data:
            create_notification_for_user(user_response.data[0]["id"], title, body)
    except Exception as e:
        app.logger.warning(f"Notification by email skipped: {e}")


def trim_user_notifications(user_id, max_keep=4):
    """Keep only latest notification records for a user."""
    try:
        rows_response = supabase.table("notifications") \
            .select("id") \
            .eq("user_id", db_id(user_id)) \
            .order("created_at", desc=True) \
            .execute()
        rows = rows_response.data or []
        stale_ids = [item["id"] for item in rows[max_keep:] if item.get("id") is not None]
        if stale_ids:
            supabase.table("notifications").delete().in_("id", stale_ids).execute()
    except Exception as e:
        app.logger.warning(f"Notification cleanup skipped: {e}")


def ensure_event_for_program(program_row):
    """Programs and events are treated as the same registration unit."""
    if not program_row or not program_row.get("id"):
        return None

    program_id = db_id(program_row["id"])
    existing_event = None

    try:
        existing_response = supabase.table("volunteer_events") \
            .select("*") \
            .eq("program_id", program_id) \
            .limit(1) \
            .execute()
        existing_event = (existing_response.data or [None])[0]
    except Exception:
        existing_event = None

    if existing_event:
        return existing_event

    try:
        legacy_response = supabase.table("volunteer_events") \
            .select("*") \
            .eq("title", program_row.get("title")) \
            .limit(1) \
            .execute()
        existing_event = (legacy_response.data or [None])[0]
        if existing_event:
            return existing_event
    except Exception:
        pass

    event_payload = {
        "title": clean_text(program_row.get("title"), 200) or "Program Event",
        "description": clean_text(program_row.get("description"), 2000, keep_new_lines=True),
        "event_date": (program_row.get("created_at") or "")[:10] or datetime.now(timezone.utc).date().isoformat(),
        "location": "Program Venue",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "program_id": program_id,
    }

    try:
        create_response = supabase.table("volunteer_events").insert(event_payload).execute()
        created_event = (create_response.data or [None])[0]
        if created_event:
            return created_event
    except Exception:
        fallback_payload = {
            "title": event_payload["title"],
            "description": event_payload["description"],
            "event_date": event_payload["event_date"],
            "location": event_payload["location"],
            "created_at": event_payload["created_at"],
        }
        try:
            create_response = supabase.table("volunteer_events").insert(fallback_payload).execute()
            return (create_response.data or [None])[0]
        except Exception as e:
            app.logger.warning(f"Program-event sync failed: {e}")

    return None


def donation_failure_fields(reason="", payment_id=None, status="failed"):
    """Fields stored when a donation payment fails, is cancelled, abandoned, or times out."""
    now = datetime.now(timezone.utc).isoformat()
    norm_status = str(status or "failed").lower()
    fields = {
        "status": norm_status,
        "failure_reason": clean_text(reason, 500) or "Payment failed",
        "failed_at": now,
        "updated_at": now,
    }
    if norm_status in ("abandoned", "cancelled", "expired"):
        fields["abandoned_at"] = now
    if payment_id:
        fields["razorpay_payment_id"] = clean_text(payment_id, 120)
        fields["cf_payment_id"] = clean_text(payment_id, 120)
    return fields


def _as_decimal(value):
    """Convert a numeric value to Decimal without binary floating-point math."""
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        number = Decimal(text)
    except (InvalidOperation, ValueError):
        return None
    if not number.is_finite():
        return None
    return number


def amount_to_paise(value):
    """Convert a gateway rupee amount to exact integer paise, or None if invalid."""
    number = _as_decimal(value)
    if number is None or number < 0:
        return None
    paise = number * Decimal("100")
    if paise != paise.to_integral_value():
        return None
    return int(paise)


def format_inr_amount(amount_paise):
    """Format integer paise as rupees with Indian grouping and two decimals."""
    number = _as_decimal(amount_paise)
    if number is None:
        number = Decimal("0")
    rupees = (number / Decimal("100")).quantize(Decimal("0.01"))
    sign = "-" if rupees < 0 else ""
    whole, fraction = f"{abs(rupees):.2f}".split(".")
    if len(whole) > 3:
        last_three = whole[-3:]
        rest = whole[:-3]
        groups = []
        while len(rest) > 2:
            groups.insert(0, rest[-2:])
            rest = rest[:-2]
        if rest:
            groups.insert(0, rest)
        whole = ",".join(groups + [last_three])
    return f"{sign}{whole}.{fraction}"


def format_inr_currency(amount_paise):
    """Format paise as an Indian rupee display string with two decimals."""
    return f"₹{format_inr_amount(amount_paise)}"


def verify_exact_payment_amounts(
    expected_amount_paise,
    expected_currency,
    order_amount_paise,
    payment_amount_paise,
    order_currency,
    payment_currency,
):
    """Require exact amount and INR currency equality using Decimal comparisons.

    Returns (True, "") on success, else (False, reason).
    """
    expected = _as_decimal(expected_amount_paise)
    if expected is None or expected <= 0:
        return False, "Expected donation amount is missing or invalid."
    if expected != expected.to_integral_value():
        return False, "Expected donation amount is not in whole paise."

    exp_cur = str(expected_currency or "").strip().upper()
    ord_cur = str(order_currency or "").strip().upper()
    pay_cur = str(payment_currency or "").strip().upper()
    if exp_cur != "INR" or ord_cur != "INR" or pay_cur != "INR":
        return (
            False,
            "Currency mismatch or missing currency "
            f"(expected INR, order={ord_cur or 'missing'}, payment={pay_cur or 'missing'}).",
        )

    if order_amount_paise is None or str(order_amount_paise).strip() == "":
        return False, "Cashfree order amount is missing."
    order_paise = _as_decimal(order_amount_paise)
    if order_paise is None:
        return False, "Cashfree order amount is invalid."
    if order_paise < expected:
        return False, f"Underpayment: expected {expected_amount_paise} paise, order has {order_amount_paise} paise."
    if order_paise > expected:
        return False, f"Overpayment: expected {expected_amount_paise} paise, order has {order_amount_paise} paise."

    if payment_amount_paise is None or str(payment_amount_paise).strip() == "":
        return False, "Cashfree payment amount is missing."
    payment_paise = _as_decimal(payment_amount_paise)
    if payment_paise is None:
        return False, "Cashfree payment amount is invalid."
    if payment_paise < expected:
        return False, f"Underpayment: expected {expected_amount_paise} paise, payment has {payment_amount_paise} paise."
    if payment_paise > expected:
        return False, f"Overpayment: expected {expected_amount_paise} paise, payment has {payment_amount_paise} paise."
    return True, ""


def build_webhook_idempotency_key(event_type, order_id="", payment_id="", event_time="", header_key=""):
    """Use Cashfree's idempotency header or a stable fallback fingerprint."""
    header_value = str(header_key or "").strip()
    if header_value:
        return header_value
    evt = str(event_type or "").strip().upper()
    if not evt:
        return ""
    parts = [evt, str(order_id or "").strip(), str(payment_id or "").strip(), str(event_time or "").strip()]
    if not any(parts[1:]):
        return ""
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


_TABLE_COLUMNS_CACHE = {}
_DONATION_COLUMNS_CACHE = {"columns": None, "expires_at": 0.0}
PENDING_DONATION_SESSION_KEY = "pending_donations"
PENDING_DONATION_FORM_SESSION_KEY = "pending_donation_form"


def get_table_columns(table_name):
    """Return the current columns for a public table, or None if unreadable."""
    now = time.time()
    cached = _TABLE_COLUMNS_CACHE.get(table_name)
    if cached and now < cached["expires_at"]:
        return cached["columns"]
    columns = None
    try:
        if hasattr(db, "execute_sql"):
            rows = db.execute_sql(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = %s",
                (table_name,),
            )
            found = {row.get("column_name") for row in (rows or []) if row.get("column_name")}
            if found:
                columns = found
    except Exception as e:
        app.logger.warning(f"Could not read {table_name} columns: {e}")
    if columns:
        _TABLE_COLUMNS_CACHE[table_name] = {"columns": columns, "expires_at": now + 300}
    return columns


def get_donation_table_columns():
    """Return the current donations table columns, or None if unreadable."""
    cols = get_table_columns("donations")
    if cols:
        _DONATION_COLUMNS_CACHE["columns"] = cols
        _DONATION_COLUMNS_CACHE["expires_at"] = time.time() + 300
    return cols


def filter_table_fields(table_name, payload):
    columns = get_table_columns(table_name)
    if not columns:
        return dict(payload)
    return {key: value for key, value in payload.items() if key in columns}


def filter_donation_fields(payload):
    """Drop keys that the live donations table does not have."""
    return filter_table_fields("donations", payload)


def find_donation_by_order_id(order_id):
    """Find an existing donation by Cashfree/legacy order_id."""
    if not order_id:
        return None
    columns = get_donation_table_columns() or set()
    # Try primary order_id column first (razorpay_order_id holds CF_... for backwards compat)
    try:
        resp = supabase.table("donations").select("*").eq("razorpay_order_id", order_id).limit(1).execute()
        if resp.data:
            return resp.data[0]
    except Exception as e:
        app.logger.warning(f"Donation lookup by razorpay_order_id failed for {order_id}: {e}")
    # Also try cf_order_id if the column exists
    if "cf_order_id" in columns:
        try:
            resp = supabase.table("donations").select("*").eq("cf_order_id", order_id).limit(1).execute()
            if resp.data:
                return resp.data[0]
        except Exception as e:
            app.logger.warning(f"Donation lookup by cf_order_id failed for {order_id}: {e}")
    return None


def record_payment_attempt(
    donation_id,
    order_id,
    cf_payment_id="",
    payment_status="PENDING",
    payment_amount_paise=None,
    payment_currency="INR",
    payment_method="",
    payment_group="",
    payment_message="",
    bank_reference="",
    payment_time=None,
    gateway_response=None,
    gateway="cashfree",
):
    """Safely record a payment attempt without breaking if the table isn't migrated yet."""
    cols = get_table_columns("payment_attempts")
    if not cols or not order_id:
        return None
    now_iso = datetime.now(timezone.utc).isoformat()
    payload = {
        "donation_id": donation_id,
        "gateway": gateway,
        "order_id": str(order_id),
        "cf_payment_id": str(cf_payment_id or "") or None,
        "payment_status": str(payment_status or "PENDING").upper(),
        "payment_amount_paise": int(payment_amount_paise) if payment_amount_paise is not None else None,
        "payment_currency": str(payment_currency or "INR").upper(),
        "payment_method": clean_text(payment_method, 100) or None,
        "payment_group": clean_text(payment_group, 60) or None,
        "payment_message": clean_text(payment_message, 300) or None,
        "bank_reference": clean_text(bank_reference, 120) or None,
        "payment_time": payment_time or None,
        "gateway_response": gateway_response or {},
        "updated_at": now_iso,
    }
    filtered = {k: v for k, v in payload.items() if k in cols}
    cf_pid = str(cf_payment_id or "").strip()
    if hasattr(db, "execute_sql"):
        try:
            from psycopg2.extras import Json as PgJson
            insert_fields = dict(filtered)
            insert_fields["created_at"] = now_iso
            insert_fields = {k: v for k, v in insert_fields.items() if k in cols}
            field_names = list(insert_fields.keys())
            if not all(re.fullmatch(r"[a-z_][a-z0-9_]*", c) for c in field_names):
                return None
            quoted = ", ".join(f'"{c}"' for c in field_names)
            placeholders = ", ".join(["%s"] * len(field_names))
            params = []
            for c in field_names:
                val = insert_fields[c]
                if c == "gateway_response" and isinstance(val, dict):
                    val = PgJson(val)
                params.append(val)
            if cf_pid:
                update_cols = [c for c in field_names if c != "created_at"]
                set_sql = ", ".join(f'"{c}" = EXCLUDED."{c}"' for c in update_cols)
                sql = (
                    f"INSERT INTO public.payment_attempts ({quoted}) VALUES ({placeholders}) "
                    "ON CONFLICT (order_id, cf_payment_id) "
                    "WHERE cf_payment_id IS NOT NULL AND cf_payment_id <> '' "
                    f"DO UPDATE SET {set_sql} RETURNING id"
                )
            else:
                sql = f"INSERT INTO public.payment_attempts ({quoted}) VALUES ({placeholders}) RETURNING id"
            rows = db.execute_sql(sql, params)
            return rows[0].get("id") if rows else None
        except Exception as e:
            app.logger.warning(f"payment_attempts upsert skipped for {order_id}/{cf_payment_id}: {e}")
            return None
    try:
        filtered["created_at"] = now_iso
        res = db.table("payment_attempts").insert(filtered).execute()
        row = (res.data or [None])[0]
        return row.get("id") if row else None
    except Exception as e:
        app.logger.warning(f"payment_attempts write skipped for {order_id}/{cf_payment_id}: {e}")
        return None


def is_webhook_duplicate(idempotency_key):
    """Return True if a webhook with this idempotency_key was already processed."""
    if not idempotency_key:
        return False
    cols = get_table_columns("webhook_events")
    if not cols or "idempotency_key" not in cols:
        return False
    try:
        rows = db.execute_sql(
            "SELECT id, processing_status FROM public.webhook_events "
            "WHERE idempotency_key = %s LIMIT 1",
            (str(idempotency_key),),
        )
        if rows and str(rows[0].get("processing_status") or "").lower() in ("processed", "duplicate", "ignored"):
            return True
    except Exception as e:
        app.logger.warning(f"Webhook duplicate check skipped: {e}")
    return False


def log_webhook_event(
    event_type,
    order_id="",
    cf_payment_id="",
    donation_id=None,
    idempotency_key="",
    webhook_version="",
    webhook_attempt=None,
    event_time=None,
    processing_status="received",
    processing_error=None,
    payload_summary=None,
    gateway="cashfree",
):
    """Safely record a webhook event for audit & idempotency."""
    cols = get_table_columns("webhook_events")
    if not cols:
        return None
    now_iso = datetime.now(timezone.utc).isoformat()
    payload = {
        "gateway": gateway,
        "event_type": clean_text(event_type or "UNKNOWN", 100),
        "idempotency_key": clean_text(idempotency_key, 200) or None,
        "webhook_version": clean_text(webhook_version, 40) or None,
        "webhook_attempt": webhook_attempt,
        "order_id": clean_text(order_id, 120) or None,
        "cf_payment_id": clean_text(cf_payment_id, 120) or None,
        "donation_id": donation_id,
        "event_time": event_time or None,
        "processing_status": clean_text(processing_status, 40) or "received",
        "processing_error": clean_text(processing_error, 500) if processing_error else None,
        "payload_summary": payload_summary or {},
        "processed_at": now_iso if processing_status in ("processed", "ignored", "duplicate") else None,
        "updated_at": now_iso,
    }
    filtered = {k: v for k, v in payload.items() if k in cols}
    try:
        if idempotency_key and hasattr(db, "execute_sql"):
            existing = db.execute_sql(
                "SELECT id FROM public.webhook_events WHERE idempotency_key = %s LIMIT 1",
                (str(idempotency_key),),
            )
            if existing:
                ev_id = existing[0]["id"]
                db.table("webhook_events").update(filtered).eq("id", ev_id).execute()
                return ev_id
        filtered["received_at"] = now_iso
        res = db.table("webhook_events").insert(filtered).execute()
        row = (res.data or [None])[0]
        return row.get("id") if row else None
    except Exception as e:
        if idempotency_key and hasattr(db, "execute_sql"):
            try:
                existing = db.execute_sql(
                    "SELECT id FROM public.webhook_events WHERE idempotency_key = %s LIMIT 1",
                    (str(idempotency_key),),
                )
                if existing:
                    ev_id = existing[0]["id"]
                    db.table("webhook_events").update(filtered).eq("id", ev_id).execute()
                    return ev_id
            except Exception:
                pass
        app.logger.warning(f"webhook_events write skipped for {event_type}/{order_id}: {e}")
        return None


def update_donation_by_id(donation_id, payload, only_pending=False):
    """Update a donation row directly by primary key."""
    if donation_id is None:
        return []
    filtered = filter_donation_fields(payload)
    if not filtered:
        return []
    try:
        query = supabase.table("donations").update(filtered).eq("id", db_id(donation_id))
        if only_pending:
            query = query.eq("status", "pending")
        return query.execute().data or []
    except Exception as e:
        app.logger.warning(f"Donation update by id {donation_id} failed: {e}")
        base_keys = ("status", "razorpay_order_id", "razorpay_payment_id", "razorpay_signature", "payment_method")
        base = {key: value for key, value in filtered.items() if key in base_keys}
        if base and base != filtered:
            try:
                query = supabase.table("donations").update(base).eq("id", db_id(donation_id))
                if only_pending:
                    query = query.eq("status", "pending")
                return query.execute().data or []
            except Exception as e2:
                app.logger.error(f"Donation base update by id {donation_id} failed: {e2}")
        return []


def _atomic_donation_update(donation_id, fields, condition_sql, log_label):
    """Run a single conditional UPDATE so only one concurrent request can win."""
    if donation_id is None or not hasattr(db, "execute_sql"):
        return []
    filtered = filter_donation_fields(fields or {})
    if not filtered:
        return []
    cols = list(filtered.keys())
    if not all(re.fullmatch(r"[a-z_][a-z0-9_]*", c) for c in cols):
        return []
    set_sql = ", ".join(f'"{col}" = %s' for col in cols)
    params = []
    for col in cols:
        value = filtered[col]
        if isinstance(value, (dict, list)):
            value = PgJson(value)
        params.append(value)
    params.append(db_id(donation_id))
    sql = (
        f"UPDATE public.donations SET {set_sql} "
        f"WHERE id = %s AND {condition_sql} RETURNING *"
    )
    try:
        return db.execute_sql(sql, params) or []
    except Exception as e:
        app.logger.error(f"Atomic {log_label} update failed for donation {donation_id}: {e}")
        return []


def transition_donation_to_paid(donation_id, fields):
    """Atomically move a donation to paid. Only the winning request gets a row back."""
    return _atomic_donation_update(
        donation_id,
        fields,
        "LOWER(COALESCE(status, '')) <> 'paid'",
        "paid transition",
    )


def update_donation_if_pending(donation_id, fields):
    """Atomically mark a pending donation failed/abandoned. Paid rows never change."""
    return _atomic_donation_update(
        donation_id,
        fields,
        "LOWER(COALESCE(status, '')) = 'pending'",
        "pending failure",
    )


def insert_donation_record(payload):
    """Insert a donation row using only columns that exist in the table."""
    filtered = filter_donation_fields(payload)
    if not filtered:
        return None
    try:
        response = supabase.table("donations").insert(filtered).execute()
        return (response.data or [None])[0]
    except Exception as e:
        app.logger.error(f"Donation insert failed: {e}")
        return None


def update_donation_record(order_id, payload, only_pending=False):
    """Update a donation by gateway order id using only existing columns."""
    if not order_id:
        return []
    filtered = filter_donation_fields(payload)
    if not filtered:
        return []

    def _run(data):
        query = supabase.table("donations").update(data).eq("razorpay_order_id", order_id)
        if only_pending:
            query = query.eq("status", "pending")
        return query.execute().data or []

    try:
        return _run(filtered)
    except Exception as e:
        app.logger.warning(f"Donation update failed for {order_id}: {e}")
        base_keys = ("status", "razorpay_payment_id", "razorpay_signature", "payment_method")
        base = {key: value for key, value in filtered.items() if key in base_keys}
        if base and base != filtered:
            try:
                return _run(base)
            except Exception as e2:
                app.logger.error(f"Donation base update failed for {order_id}: {e2}")
        return []


def record_donation_failure(order_id, reason="", payment_id=None, status="failed"):
    """Mark a pending donation as failed or cancelled and store the reason."""
    if not order_id:
        return False
    failure_fields = donation_failure_fields(reason, payment_id, status)
    existing = []
    try:
        existing = supabase.table("donations").select("id").eq("razorpay_order_id", order_id).limit(1).execute().data or []
    except Exception as e:
        app.logger.warning(f"Donation failure lookup failed for {order_id}: {e}")
    if not existing:
        pending = dict(session.get(PENDING_DONATION_SESSION_KEY) or {}).get(str(order_id))
        if pending:
            pop_pending_donation(order_id)
            now_iso = datetime.now(timezone.utc).isoformat()
            payload = {
                "user_id": pending.get("user_id"),
                "razorpay_order_id": order_id,
                "razorpay_payment_id": payment_id or "",
                "amount": max(int(pending.get("amount") or 0), 1),
                "currency": pending.get("currency") or "INR",
                "payment_method": pending.get("payment_method") or "cashfree",
                "name": pending.get("name") or "",
                "email": pending.get("email") or "",
                "phone": pending.get("phone") or "",
                "address": pending.get("address") or "",
                "purpose_type": pending.get("purpose_type") or "self",
                "purpose_id": pending.get("purpose_id") or "",
                "purpose_label": pending.get("purpose_label") or "Think.4U Donation",
                "donation_ref": pending.get("donation_ref"),
                "donation_number": pending.get("donation_number"),
                "created_at": pending.get("created_at") or now_iso,
            }
            payload.update(failure_fields)
            if insert_donation_record(payload):
                return True
    update_donation_record(order_id, failure_fields, only_pending=True)
    return True


def remember_pending_donation(order_id, record):
    """Store short-lived order details in the session so a paid order can be recovered."""
    if not order_id:
        return
    pending = dict(session.get(PENDING_DONATION_SESSION_KEY) or {})
    pending[str(order_id)] = record
    if len(pending) > 3:
        for old_key in list(pending.keys())[:-3]:
            pending.pop(old_key, None)
    session[PENDING_DONATION_SESSION_KEY] = pending


def pop_pending_donation(order_id):
    pending = dict(session.get(PENDING_DONATION_SESSION_KEY) or {})
    record = pending.pop(str(order_id), None)
    session[PENDING_DONATION_SESSION_KEY] = pending
    return record or {}


def can_recover_donation(order_id, verification_result, user=None):
    """Allow recovery only when the paid order belongs to the logged-in donor."""
    pending = session.get(PENDING_DONATION_SESSION_KEY) or {}
    if str(order_id) in pending:
        return True
    if not user or not getattr(user, "is_authenticated", False):
        return False
    raw_response = verification_result.get("raw_response") or {}
    customer = raw_response.get("customer_details") or {}
    order_email = normalize_email(customer.get("customer_email", ""))
    user_email = normalize_email(getattr(user, "email", "") or "")
    if order_email and user_email and order_email == user_email:
        return True
    customer_id = str(customer.get("customer_id") or "")
    return bool(customer_id and customer_id == str(getattr(user, "id", "")))


def build_paid_donation_payload(order_id, verification_result, payment_id, signature, gw):
    """Rebuild a missing donation row from the verified gateway data and session."""
    raw_response = verification_result.get("raw_response") or {}
    customer = raw_response.get("customer_details") or {}
    pending = pop_pending_donation(order_id)
    user = current_user if current_user.is_authenticated else None
    now_iso = datetime.now(timezone.utc).isoformat()
    email = (
        pending.get("email")
        or normalize_email(customer.get("customer_email", ""))
        or (getattr(user, "email", "") or "")
    )
    user_id = pending.get("user_id") or (current_db_user_id() if user else None)
    px_amount = amount_to_paise(raw_response.get("order_amount")) or 0
    amount_paise = pending.get("amount") or verification_result.get("amount_paise") or px_amount or 0
    donation_ref = pending.get("donation_ref")
    donation_number = pending.get("donation_number")
    if not donation_ref:
        try:
            donation_ref, donation_number = make_donation_ref(user_id=user_id, email=email)
        except Exception:
            donation_ref, donation_number = None, None
    final_payment_id = verification_result.get("payment_id") or payment_id or f"{gw.gateway_id}_{order_id}"
    payment_method_label = verification_result.get("payment_method") or gw.gateway_name
    return {
        "user_id": user_id,
        "razorpay_order_id": order_id,
        "razorpay_payment_id": final_payment_id,
        "razorpay_signature": signature or f"{gw.gateway_id}_verified",
        "amount": max(int(amount_paise or 0), 1),
        "currency": pending.get("currency") or raw_response.get("order_currency") or "INR",
        "status": "pending",
        "payment_method": payment_method_label,
        "name": pending.get("name") or clean_text(customer.get("customer_name", ""), 100) or (getattr(user, "name", "") or "Donor"),
        "email": email or (getattr(user, "email", "") or "donor@think4u.org"),
        "phone": pending.get("phone") or clean_text(customer.get("customer_phone", ""), 20) or (getattr(user, "phone", "") or ""),
        "address": pending.get("address") or (getattr(user, "address", "") or ""),
        "purpose_type": pending.get("purpose_type") or "self",
        "purpose_id": pending.get("purpose_id") or "",
        "purpose_label": pending.get("purpose_label") or clean_text(raw_response.get("order_note", ""), 200) or "Think.4U Donation",
        "donation_ref": donation_ref,
        "donation_number": donation_number,
        "created_at": pending.get("created_at") or now_iso,
        "updated_at": now_iso,
    }


def build_webhook_donation_payload(order_id, res, gw):
    """Build a missing donation row from a verified Cashfree webhook payload."""
    raw = res.get("raw_data") or {}
    data = raw.get("data") or {}
    order_data = data.get("order") or {}
    payment_data = data.get("payment") or {}
    customer = data.get("customer_details") or {}
    now_iso = datetime.now(timezone.utc).isoformat()
    email = normalize_email(customer.get("customer_email", ""))
    amount_paise = amount_to_paise(order_data.get("order_amount")) or 0
    payment_id = str(payment_data.get("cf_payment_id") or res.get("payment_id") or "")
    pay_method = clean_text(payment_data.get("payment_group", ""), 40)
    method_label = f"{gw.gateway_name} ({pay_method})" if pay_method and pay_method.lower() != gw.gateway_name.lower() else gw.gateway_name
    user_id = None
    if email:
        try:
            user_resp = supabase.table("users").select("id").eq("email", email).limit(1).execute()
            user_row = (user_resp.data or [None])[0]
            if user_row:
                user_id = user_row.get("id")
        except Exception:
            user_id = None
    donation_ref, donation_number = None, None
    try:
        donation_ref, donation_number = make_donation_ref(user_id=user_id, email=email)
    except Exception:
        pass
    return {
        "user_id": user_id,
        "razorpay_order_id": order_id,
        "razorpay_payment_id": payment_id,
        "amount": max(amount_paise, 1),
        "currency": order_data.get("order_currency") or "INR",
        "status": "pending",
        "payment_method": method_label,
        "name": clean_text(customer.get("customer_name", ""), 100) or "Donor",
        "email": email or "donor@think4u.org",
        "phone": clean_text(customer.get("customer_phone", ""), 20),
        "purpose_type": "self",
        "purpose_label": clean_text(order_data.get("order_note", ""), 200) or "Think.4U Donation",
        "donation_ref": donation_ref,
        "donation_number": donation_number,
        "created_at": order_data.get("created_at") or now_iso,
        "updated_at": now_iso,
    }


def expire_stale_pending_donations(user_id=None, email=None):
    """Mark pending donations older than timeout as failed."""
    if user_id is None and not email:
        return 0

    timeout_cutoff = (datetime.now(timezone.utc) - timedelta(minutes=PAYMENT_PENDING_TIMEOUT_MINUTES)).isoformat()
    updated_count = 0

    try:
        if user_id is not None:
            response = supabase.table("donations").update(
                donation_failure_fields("Payment timed out (not completed in time)", status="abandoned")
            ).eq(
                "status", "pending"
            ).eq(
                "user_id", db_id(user_id)
            ).lte(
                "created_at", timeout_cutoff
            ).execute()
            updated_count += len(response.data or [])
    except Exception as e:
        app.logger.warning(f"Donation timeout update by user failed: {e}")

    try:
        if email:
            response = supabase.table("donations").update(
                donation_failure_fields("Payment timed out (not completed in time)", status="abandoned")
            ).eq(
                "status", "pending"
            ).eq(
                "email", email
            ).lte(
                "created_at", timeout_cutoff
            ).execute()
            updated_count += len(response.data or [])
    except Exception as e:
        app.logger.warning(f"Donation timeout update by email failed: {e}")

    return updated_count


def get_maintenance_settings_live():
    """Read maintenance lock controls, with a short in-process TTL cache.

    A 30-second cache eliminates per-request Supabase queries from bots and
    anonymous visitors while still reacting quickly when an admin toggles
    maintenance mode.  The cache is bypassed (and reset) by the admin save
    path so a newly-enabled lock takes effect within one cache window at most.
    """
    global _maintenance_cache, _maintenance_cache_until
    defaults = {
        "maintenance_enabled": "false",
        "maintenance_start": "",
        "maintenance_end": "",
        "maintenance_message": CMS_DEFAULTS["maintenance_message"],
        "maintenance_status": CMS_DEFAULTS["maintenance_status"],
        "maintenance_components": CMS_DEFAULTS["maintenance_components"],
    }
    # A deliberate deployment-level emergency switch is independent of the
    # database. It is for use only when Supabase itself is unavailable.
    if os.getenv("MAINTENANCE_EMERGENCY_LOCK", "false").strip().lower() == "true":
        return {
            "maintenance_enabled": "true",
            "maintenance_start": "2000-01-01T00:00",
            "maintenance_end": "2100-01-01T00:00",
            "maintenance_message": os.getenv("MAINTENANCE_EMERGENCY_MESSAGE", defaults["maintenance_message"]),
            "maintenance_status": "Emergency maintenance in progress",
            "maintenance_components": defaults["maintenance_components"],
        }
    # Fix 3: Return the cached result if it is still fresh.
    now = time.time()
    if now < _maintenance_cache_until and _maintenance_cache:
        return dict(_maintenance_cache)
    try:
        response = supabase.table("cms_content").select("key,value").in_("key", list(defaults)).execute()
        values = {row.get("key"): row.get("value") for row in (response.data or [])}
        settings = {key: str(values.get(key) or default) for key, default in defaults.items()}
        MAINTENANCE_LAST_KNOWN.clear()
        MAINTENANCE_LAST_KNOWN.update(settings)
        # Populate the cache for the next MAINTENANCE_CACHE_TTL seconds.
        _maintenance_cache = dict(settings)
        _maintenance_cache_until = now + MAINTENANCE_CACHE_TTL
        return settings
    except Exception as exc:
        global MAINTENANCE_LOOKUP_ERROR_LOGGED
        if not MAINTENANCE_LOOKUP_ERROR_LOGGED:
            app.logger.error("Maintenance state lookup failed; using last known maintenance state: %s", exc)
            MAINTENANCE_LOOKUP_ERROR_LOGGED = True
        # The admin save path stores each new value in this process cache. This
        # protects a just-enabled lock from a short-lived Supabase interruption.
        fallback = dict(defaults)
        fallback.update({key: str(CMS_CACHE[key]) for key in defaults if key in CMS_CACHE})
        fallback.update(MAINTENANCE_LAST_KNOWN)
        return fallback



def maintenance_window_is_active(settings=None):
    """Return whether the administrator-scheduled maintenance window is active."""
    settings = settings or get_maintenance_settings_live()
    if settings["maintenance_enabled"].strip().lower() != "true":
        return False
    start_value = settings["maintenance_start"].strip()
    end_value = settings["maintenance_end"].strip()
    try:
        start = datetime.fromisoformat(start_value)
        end = datetime.fromisoformat(end_value)
        return start <= meeting_now_naive() < end
    except (TypeError, ValueError):
        # An enabled but invalid configuration must never lock users out.
        app.logger.warning("Ignoring invalid maintenance window configuration")
        return False


@app.before_request
def apply_security_controls():
    # ------------------------------------------------------------------
    # Geo-blocking: reject requests from countries not in ALLOWED_COUNTRIES.
    # Exempted paths: static assets, webhooks (payment gateway IPs differ),
    # and the health-check endpoint.
    # ------------------------------------------------------------------
    if GEO_BLOCK_ENABLED and ALLOWED_COUNTRIES:
        _geo_exempt_endpoints = {
            "static", "healthz", "health",
            "payment_webhook", "api_payment_webhook",
        }
        _geo_exempt_prefixes = ("/static/", "/payment-webhook", "/api/payment/webhook")
        _is_exempt = (
            (request.endpoint or "") in _geo_exempt_endpoints
            or any(request.path.startswith(p) for p in _geo_exempt_prefixes)
        )
        if not _is_exempt:
            # Cloudflare sets CF-IPCountry header — use it when available (fastest, no extra call).
            cf_country = request.headers.get("CF-IPCountry", "").strip().upper()
            if cf_country and cf_country not in ("XX", "T1"):
                visitor_country = cf_country
            else:
                visitor_country = get_ip_country(get_client_ip())

            if visitor_country and visitor_country not in ALLOWED_COUNTRIES:
                app.logger.warning(
                    "geo_blocked ip=%s country=%s path=%s",
                    get_client_ip(), visitor_country, request.path,
                )
                if request.path.startswith("/api/") or request.is_json:
                    return jsonify({
                        "error": "Access restricted",
                        "message": "This service is not available in your region.",
                    }), 403
                return render_template("403_geo.html", country=visitor_country), 403

    if ENFORCE_HTTPS and not app.debug and not request.is_secure:
        proto = request.headers.get("X-Forwarded-Proto", "http")
        if proto != "https" and request.host.split(":")[0] not in {"localhost", "127.0.0.1"}:
            return redirect(request.url.replace("http://", "https://", 1), code=301)

    endpoint = request.endpoint or ""

    # During an active, scheduled maintenance window, only administrators may
    # use the application. Login/static/error paths stay reachable so an admin
    # can authenticate and end maintenance early. This protects web and API
    # requests equally instead of relying on client-side hiding.
    maintenance_exempt_endpoints = {
        "static",
        "login",
        "verify_login",
        "login_phone",
        "resend_otp",
        "api_sms_send_otp",
        "api_sms_verify_otp",
        "auth_google",
        "auth_google_callback",
        "auth_google_credential",
        "logout",
        "favicon",
        "health",
        "healthz",
    }
    maintenance_settings = get_maintenance_settings_live()
    if (
        endpoint not in maintenance_exempt_endpoints
        and not request.path.startswith("/static/")
        and maintenance_window_is_active(maintenance_settings)
        and not (current_user.is_authenticated and getattr(current_user, "is_admin", False))
    ):
        message = maintenance_settings["maintenance_message"]
        if request.path.startswith("/api/") or request.is_json:
            return jsonify({"error": "Maintenance in progress", "message": message}), 503
        def format_maintenance_time(value):
            try:
                return datetime.fromisoformat(value).strftime("%d %B %Y — %I:%M %p IST")
            except (TypeError, ValueError):
                return "To be confirmed"
        return render_template(
            "maintenance.html",
            message=message,
            start_time=format_maintenance_time(maintenance_settings["maintenance_start"]),
            restoration_time=format_maintenance_time(maintenance_settings["maintenance_end"]),
            status=maintenance_settings["maintenance_status"],
            affected_components=[item.strip() for item in maintenance_settings["maintenance_components"].splitlines() if item.strip()][:12],
        ), 503
    if current_user.is_authenticated and endpoint != "static":
        now_ts = int(datetime.now(timezone.utc).timestamp())
        last_activity = session.get("last_activity_ts")
        try:
            last_activity = int(last_activity) if last_activity is not None else None
        except (TypeError, ValueError):
            last_activity = None

        if last_activity and (now_ts - last_activity) > INACTIVITY_TIMEOUT_SECONDS:
            logout_user()
            session.pop("pending_login", None)
            session.pop("pending_signup", None)
            session.pop("last_activity_ts", None)
            if request.is_json or request.path.startswith("/api/"):
                return jsonify({"error": "Session expired due to inactivity"}), 401
            timeout_minutes = max(1, INACTIVITY_TIMEOUT_SECONDS // 60)
            flash(f"Session expired after {timeout_minutes} minute(s) of inactivity. Please log in again.", "warning")
            next_path = request.full_path.rstrip("?") if request.query_string else request.path
            return redirect(url_for("login", next=next_path))

        session.permanent = True
        session["last_activity_ts"] = now_ts
    else:
        session.pop("last_activity_ts", None)

    if request.method == "POST":
        auth_endpoint = request.endpoint in {"login", "signup", "verify_login", "verify_signup"}
        limit = AUTH_RATE_LIMIT_MAX_REQUESTS if auth_endpoint else RATE_LIMIT_MAX_REQUESTS
        if is_rate_limited(rate_limit_key(request.endpoint or "post"), max_requests=limit):
            return (jsonify({"error": "Too many requests"}), 429) if request.is_json else abort(429)

    # Authorize role-specific areas before CSRF validation. This both enforces
    # IAM consistently for every admin/coordinator route and avoids presenting
    # a misleading CSRF error to a user who is simply not allowed there.
    admin_area = request.path.startswith("/admin") or endpoint in {
        "api_analytics", "chart_donations", "chart_volunteers"
    }
    coordinator_area = request.path.startswith("/coordinator")
    if admin_area:
        if not current_user.is_authenticated:
            return unauthorized()
        if not getattr(current_user, "is_admin", False):
            if request.path.startswith("/api/") or request.is_json:
                return jsonify({"error": "Admin access required"}), 403
            flash("Admin access required.", "error")
            return redirect(url_for("dashboard"))
    elif coordinator_area:
        if not current_user.is_authenticated:
            return unauthorized()
        if not (getattr(current_user, "is_admin", False) or getattr(current_user, "role", "") == "coordinator"):
            flash("Coordinator access required.", "error")
            return redirect(url_for("dashboard"))

    if not verify_csrf_token():
        if request.is_json:
            return jsonify({"error": "Invalid CSRF token"}), 403
        flash("Security validation failed. Please refresh and try again.", "error")
        return redirect(request.referrer or url_for("index"))

@app.after_request
def set_security_headers(response):
    jitsi_src_values = [
        jitsi_origin(),
        "https://meet.jit.si",
        "https://meet.domain.com",
    ]
    jitsi_src = " ".join(dict.fromkeys(jitsi_src_values))
    jitsi_permission_origins = [
        jitsi_origin(),
        "https://meet.jit.si",
        "https://meet.domain.com",
    ]
    jitsi_permissions = " ".join(f'"{origin}"' for origin in dict.fromkeys(jitsi_permission_origins))
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-XSS-Protection"] = "1; mode=block"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = (
        f"camera=(self {jitsi_permissions}), "
        f"microphone=(self {jitsi_permissions}), "
        "geolocation=(), "
        "accelerometer=*, "
        "gyroscope=*, "
        "magnetometer=*, "
        'private-state-token-redemption=(self "https://challenges.cloudflare.com"), '
        'private-state-token-issuance=(self "https://challenges.cloudflare.com")'
    )
    response.headers["Cross-Origin-Opener-Policy"] = "same-origin-allow-popups"
    # same-origin CORP blocks Turnstile/Vercel challenge workers from reading
    # first-party assets during bot verification and surfaces Cloudflare's
    # "%{placeholder.com}" interstitial with Ray ID undefined.
    response.headers["Cross-Origin-Resource-Policy"] = "cross-origin"
    response.headers["X-Permitted-Cross-Domain-Policies"] = "none"
    response.headers["Origin-Agent-Cluster"] = "?1"
    if ENFORCE_HTTPS:
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    challenge_src = "https://challenges.cloudflare.com https://*.cloudflare.com https://vercel.live https://va.vercel-scripts.com"
    # Cashfree and Razorpay checkout SDKs must be loadable for donations to work.
    payment_src = "https://sdk.cashfree.com https://checkout.razorpay.com https://api.razorpay.com"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "frame-ancestors 'none'; "
        "img-src 'self' data: blob: https: https://media.think4u.org; "
        "media-src 'self' blob: data: https: https://media.think4u.org; "
        "worker-src 'self' blob: https://challenges.cloudflare.com; "
        "child-src 'self' blob: https://challenges.cloudflare.com; "
        f"script-src 'self' 'unsafe-inline' 'wasm-unsafe-eval' blob: https://unpkg.com https://cdn.jsdelivr.net https://accounts.google.com {challenge_src} {jitsi_src} {payment_src}; "
        f"script-src-elem 'self' 'unsafe-inline' 'wasm-unsafe-eval' blob: https://unpkg.com https://cdn.jsdelivr.net https://accounts.google.com {challenge_src} {jitsi_src} {payment_src}; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com https://accounts.google.com; "
        "style-src-elem 'self' 'unsafe-inline' https://fonts.googleapis.com https://accounts.google.com; "
        "font-src 'self' https://fonts.gstatic.com data:; "
        f"connect-src 'self' https://ipapi.co https://unpkg.com https://cdn.jsdelivr.net https://*.google.com https://accounts.google.com https://oauth2.googleapis.com https://vitals.vercel-insights.com {challenge_src} {jitsi_src} {payment_src}; "
        f"frame-src 'self' https://accounts.google.com https://www.google.com https://maps.google.com https://*.google.com {challenge_src} {jitsi_src} {payment_src}; "
        "base-uri 'self'; "
        "form-action 'self' https://accounts.google.com https://api.cashfree.com https://sandbox.cashfree.com; "
        "object-src 'none'"
    )
    if current_user.is_authenticated and not request.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    elif (
        request.method == "GET"
        and response.status_code == 200
        and not request.path.startswith(("/api/", "/static/", "/login", "/auth"))
        and "Cache-Control" not in response.headers
    ):
        # Fix 2: Cache public GET pages (homepage, events, programs, fundraising)
        # at the Vercel edge CDN and in user browsers for 60 seconds.
        # This dramatically cuts Supabase queries triggered by bot crawls and traffic spikes.
        response.headers["Cache-Control"] = "public, max-age=60, s-maxage=60, stale-while-revalidate=120"
    return response


# ===================================
# HELPER FUNCTIONS
# ===================================
def build_branded_email(title, body_html, preheader=""):
    """Render the reusable branded transactional-email layout."""
    site_url = get_public_site_url()
    logo_url = f"{site_url}/static/images/updated_main_logo.jpeg"
    return render_template(
        "emails/base_email.html",
        email_title=title,
        preheader=preheader or title,
        body_html=body_html,
        logo_url=logo_url,
        website_url=site_url,
        organization_name=get_cms_content("org_name", "Think.4U Trust"),
    )


def send_email_async(subject, recipients, html, attachments=None):
    """Send email reliably; background mode is opt-in for persistent servers."""
    # Serverless hosts may terminate work after the response is returned.
    # Deliver synchronously by default so transactional messages are not lost.
    if not MAIL_ASYNC_DELIVERY:
        return send_email_sync(subject, recipients, html, attachments)

    def send():
        try:
            with app.app_context():
                msg = Message(subject=subject, recipients=recipients, html=html)
                if attachments:
                    for att in attachments:
                        if len(att) == 3:
                            msg.attach(att[0], att[1], att[2])
                        elif len(att) == 4:
                            msg.attach(att[0], att[1], att[2], disposition=att[3])
                        elif len(att) >= 5:
                            msg.attach(att[0], att[1], att[2], disposition=att[3], headers=att[4])
                mail.send(msg)
                app.logger.info(f"Email sent to {recipients}")
        except Exception as e:
            app.logger.warning(f"Email failed: {e}")

    threading.Thread(target=send, daemon=True).start()


def send_email_via_resend(subject, recipients, html):
    """Send a transactional email through the Resend HTTP API.

    Returns (success, error_message) so callers can react to delivery failures.
    """
    if not RESEND_API_KEY:
        return False, "RESEND_API_KEY is not configured"
    clean_recipients = [r.strip() for r in (recipients or []) if r and str(r).strip()]
    if not clean_recipients:
        return False, "No recipients supplied"
    try:
        import resend

        resend.api_key = RESEND_API_KEY
        result = resend.Emails.send({
            "from": RESEND_FROM,
            "to": clean_recipients,
            "subject": subject,
            "html": html,
        })
        email_id = result.get("id") if isinstance(result, dict) else getattr(result, "id", None)
        app.logger.info("Resend email queued for %s (id=%s)", clean_recipients, email_id)
        return True, None
    except Exception as e:
        app.logger.warning("Resend delivery failed for %s: %s", clean_recipients, e, exc_info=True)
        return False, str(e)


def send_email_sync(subject, recipients, html, attachments=None):
    """Send email synchronously and return success status"""
    if RESEND_API_KEY and not attachments:
        return send_email_via_resend(subject, recipients, html)
    try:
        with app.app_context():
            msg = Message(subject=subject, recipients=recipients, html=html)
            if attachments:
                for att in attachments:
                    if len(att) == 3:
                        msg.attach(att[0], att[1], att[2])
                    elif len(att) == 4:
                        msg.attach(att[0], att[1], att[2], disposition=att[3])
                    elif len(att) >= 5:
                        msg.attach(att[0], att[1], att[2], disposition=att[3], headers=att[4])
            mail.send(msg)
        app.logger.info("Email sent to %s", recipients)
        return True, None
    except Exception as e:
        app.logger.warning("Email failed for %s: %s", recipients, e, exc_info=True)
        return False, str(e)

# ===================================
# PUBLIC ROUTES
# ===================================
@app.route("/robots.txt")
def robots_txt():
    """robots.txt tells web crawlers allowed and disallowed paths, and references the XML sitemap."""
    site_url = get_public_site_url()
    content = (
        "User-agent: *\n"
        "Allow: /\n"
        "Allow: /events\n"
        "Allow: /fundraising\n"
        "Allow: /program/\n"
        "Allow: /about\n"
        "Allow: /governingbody\n"
        "Allow: /managingteam\n"
        "Allow: /coreteam\n"
        "Allow: /contact\n"
        "Allow: /sitemap\n"
        "Allow: /sitemap.xml\n"
        "Disallow: /admin\n"
        "Disallow: /coordinator\n"
        "Disallow: /dashboard\n"
        "Disallow: /api/\n"
        "Disallow: /site-media/\n"
        "Disallow: /program-image/\n\n"
        f"Sitemap: {site_url}/sitemap.xml\n"
    )
    resp = make_response(content, 200)
    resp.headers["Content-Type"] = "text/plain; charset=utf-8"
    resp.headers["Cache-Control"] = "public, max-age=60, s-maxage=60"
    return resp


@app.route("/sitemap.xml")
def sitemap_xml():
    """Search Engine XML Sitemap listing all public URLs for SEO indexing."""
    site_url = get_public_site_url()
    now_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    static_urls = [
        {"loc": f"{site_url}/", "changefreq": "daily", "priority": "1.0"},
        {"loc": f"{site_url}/about", "changefreq": "weekly", "priority": "0.9"},
        {"loc": f"{site_url}/programs", "changefreq": "daily", "priority": "0.9"},
        {"loc": f"{site_url}/entrepreneurship", "changefreq": "weekly", "priority": "0.9"},
        {"loc": f"{site_url}/campus-ambassadors", "changefreq": "weekly", "priority": "0.9"},
        {"loc": f"{site_url}/ecovision", "changefreq": "weekly", "priority": "0.9"},
        {"loc": f"{site_url}/mission-hunger", "changefreq": "weekly", "priority": "0.9"},
        {"loc": f"{site_url}/partners", "changefreq": "weekly", "priority": "0.9"},
        {"loc": f"{site_url}/events", "changefreq": "daily", "priority": "0.9"},
        {"loc": f"{site_url}/previous-events", "changefreq": "daily", "priority": "0.9"},
        {"loc": f"{site_url}/fundraising", "changefreq": "daily", "priority": "0.9"},
        {"loc": f"{site_url}/donate", "changefreq": "monthly", "priority": "0.9"},
        {"loc": f"{site_url}/donate-upi", "changefreq": "monthly", "priority": "0.8"},
        {"loc": f"{site_url}/volunteer", "changefreq": "weekly", "priority": "0.8"},
        {"loc": f"{site_url}/governingbody", "changefreq": "monthly", "priority": "0.7"},
        {"loc": f"{site_url}/managingteam", "changefreq": "monthly", "priority": "0.7"},
        {"loc": f"{site_url}/coreteam", "changefreq": "monthly", "priority": "0.7"},
        {"loc": f"{site_url}/contact", "changefreq": "monthly", "priority": "0.8"},
        {"loc": f"{site_url}/grievance", "changefreq": "monthly", "priority": "0.7"},
        {"loc": f"{site_url}/terms-of-service", "changefreq": "monthly", "priority": "0.5"},
        {"loc": f"{site_url}/privacy-policy", "changefreq": "monthly", "priority": "0.5"},
        {"loc": f"{site_url}/refund-policy", "changefreq": "monthly", "priority": "0.5"},
        {"loc": f"{site_url}/cookie-policy", "changefreq": "monthly", "priority": "0.5"},
        {"loc": f"{site_url}/disclaimer", "changefreq": "monthly", "priority": "0.5"},
        {"loc": f"{site_url}/tax-notice", "changefreq": "monthly", "priority": "0.5"},
        {"loc": f"{site_url}/fcra-notice", "changefreq": "monthly", "priority": "0.5"},
        {"loc": f"{site_url}/grievance-policy", "changefreq": "monthly", "priority": "0.5"},
        {"loc": f"{site_url}/security-policy", "changefreq": "monthly", "priority": "0.5"},
        {"loc": f"{site_url}/governance-policies", "changefreq": "monthly", "priority": "0.5"},
        {"loc": f"{site_url}/sitemap", "changefreq": "weekly", "priority": "0.6"},
    ]

    xml_lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">',
    ]

    for item in static_urls:
        xml_lines.append("  <url>")
        xml_lines.append(f"    <loc>{item['loc']}</loc>")
        xml_lines.append(f"    <lastmod>{now_date}</lastmod>")
        xml_lines.append(f"    <changefreq>{item['changefreq']}</changefreq>")
        xml_lines.append(f"    <priority>{item['priority']}</priority>")
        xml_lines.append("  </url>")

    # Fetch active programs (minimal egress: only id and updated_at)
    try:
        programs_res = supabase.table("programs").select("id,updated_at,created_at").eq("status", "active").limit(50).execute()
        for prog in (programs_res.data or []):
            pid = prog.get("id")
            if pid:
                mod = (prog.get("updated_at") or prog.get("created_at") or now_date)[:10]
                xml_lines.append("  <url>")
                xml_lines.append(f"    <loc>{site_url}/program/{pid}</loc>")
                xml_lines.append(f"    <lastmod>{mod}</lastmod>")
                xml_lines.append("    <changefreq>weekly</changefreq>")
                xml_lines.append("    <priority>0.8</priority>")
                xml_lines.append("  </url>")
    except Exception as exc:
        app.logger.warning(f"Sitemap program query skipped: {exc}")

    xml_lines.append("</urlset>")
    xml_content = "\n".join(xml_lines)

    resp = make_response(xml_content, 200)
    resp.headers["Content-Type"] = "application/xml; charset=utf-8"
    resp.headers["Cache-Control"] = "public, max-age=3600, s-maxage=3600, stale-while-revalidate=86400"
    return resp


@app.route("/sitemap")
@app.route("/sitemap.html")
def sitemap_page():
    """HTML Sitemap page showing organized site navigation and directory."""
    site_url = get_public_site_url()
    return render_template("sitemap.html", site_url=site_url)


@app.route("/programs")
def programs_overview():
    """Programs overview portal showcasing Entrepreneurship, Campus Ambassadors, Partners, and SDG initiatives."""
    try:
        response = supabase.table('programs').select(
            'id,title,description,image_url,status,created_at'
        ).eq("status", "active").order("created_at", desc=True).limit(12).execute()
        programs = attach_program_image_display_urls(response.data if response.data else [])
    except Exception as e:
        app.logger.warning(f"Error fetching programs for overview: {e}")
        programs = []
    return render_template("programs_overview.html", programs=programs)


@app.route("/entrepreneurship")
@app.route("/programs/entrepreneurship")
@app.route("/entrepreneur")
def entrepreneurship():
    """Entrepreneurship Mission: Free courses, practical training, mentorship for college students."""
    return render_template("entrepreneurship.html")


@app.route("/campus-ambassadors")
@app.route("/campus_ambassadors")
@app.route("/programs/campus-ambassadors")
@app.route("/ca")
def campus_ambassadors():
    """Campus Ambassador Programme: Be the Voice. Lead the Change."""
    return render_template("campus_ambassadors.html")


@app.route("/ecovision")
@app.route("/eco-vision")
@app.route("/programs/ecovision")
def ecovision():
    """EcoVision 4U: tree plantation, environmental awareness and sustainable development."""
    return render_template("ecovision.html")


@app.route("/mission-hunger")
@app.route("/mission_hunger")
@app.route("/programs/mission-hunger")
def mission_hunger():
    """Mission Hunger: food and drinking-water distribution for underprivileged communities."""
    return render_template("mission_hunger.html")


@app.route("/food-drive")
@app.route("/food_drive")
@app.route("/programs/food-drive")
def food_drive():
    """Food Drive: collection and distribution of food and essential grocery items."""
    return render_template("food_drive.html")


@app.route("/cloth-drive")
@app.route("/cloth_drive")
@app.route("/programs/cloth-drive")
def cloth_drive():
    """Cloth Drive: collection, sorting and distribution of wearable clothes."""
    return render_template("cloth_drive.html")


@app.route("/partners", methods=["GET", "POST"])
@app.route("/programs/partners", methods=["GET", "POST"])
def partners():
    """Our Partners & Collaboration Network with partner inquiry submission."""
    if request.method == "POST":
        turnstile_token = get_turnstile_token()
        # If turnstile is configured on server, verify the token
        if TURNSTILE_SITE_KEY and not verify_turnstile(turnstile_token, get_client_ip()):
            flash("Security verification failed. Please try again.", "error")
            return redirect(url_for("partners") + "#partner-form")

        org_name = clean_text(request.form.get("name"), 140)
        contact_person = clean_text(request.form.get("contact_person"), 120)
        email = normalize_email(request.form.get("email"))
        phone = normalize_phone(request.form.get("phone"))
        partner_domain = clean_text(request.form.get("partner_domain") or "General Collaboration", 120)
        message_body = clean_text(request.form.get("message"), 3000, keep_new_lines=True)

        if not org_name or not email or not message_body:
            flash("Organization name, valid email address, and collaboration proposal are required.", "error")
            return redirect(url_for("partners") + "#partner-form")

        sender_label = f"{contact_person} ({org_name})" if contact_person else org_name
        full_message = (
            f"Organization: {org_name}\n"
            f"Contact Person: {contact_person or '-'}\n"
            f"Domain: {partner_domain}\n"
            f"Phone: {phone or '-'}\n"
            f"Email: {email}\n\n"
            f"Proposal / Details:\n{message_body}"
        )

        saved_ok = False
        try:
            supabase.table("contact_messages").insert({
                "user_id": current_db_user_id() if current_user.is_authenticated else None,
                "name": sender_label,
                "email": email,
                "phone": phone,
                "subject": f"Partnership Proposal: {partner_domain} - {org_name}",
                "message": full_message,
                "status": "open",
                "created_at": datetime.now(timezone.utc).isoformat(),
            }).execute()
            saved_ok = True
        except Exception as se:
            app.logger.warning(f"Supabase partner proposal insert failed, attempting Neon: {se}")
            try:
                conn = get_db_connection()
                if conn:
                    with conn.cursor() as cur:
                        cur.execute(
                            """
                            INSERT INTO contact_messages (user_id, name, email, phone, subject, message, status, created_at)
                            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                            """,
                            (
                                current_db_user_id() if current_user.is_authenticated else None,
                                sender_label,
                                email,
                                phone,
                                f"Partnership Proposal: {partner_domain} - {org_name}",
                                full_message,
                                "open",
                                datetime.now(timezone.utc),
                            )
                        )
                        conn.commit()
                        saved_ok = True
            except Exception as ne:
                app.logger.error(f"Neon DB partner proposal insert failed: {ne}")

        try:

            admin_email = get_cms_content("contact_email", app.config.get("MAIL_USERNAME") or "")
            if admin_email:
                send_email_async(
                    subject=f"Think.4U Partnership Proposal: {org_name} ({partner_domain})",
                    recipients=[admin_email],
                    html=f"""
                    <div style="font-family: Arial, sans-serif; line-height: 1.6; color: #0f172a;">
                        <h2 style="color:#7c2d12;">New Partnership Proposal Received</h2>
                        <p><strong>Organization:</strong> {html.escape(org_name)}</p>
                        <p><strong>Contact Person:</strong> {html.escape(contact_person or '-')}</p>
                        <p><strong>Email:</strong> {html.escape(email)}</p>
                        <p><strong>Phone:</strong> {html.escape(phone or '-')}</p>
                        <p><strong>Partnership Domain:</strong> {html.escape(partner_domain)}</p>
                        <hr style="border:0;border-top:1px solid #e2e8f0;margin:16px 0;">
                        <p><strong>Proposal Details:</strong></p>
                        <p>{html.escape(message_body).replace(chr(10), '<br>')}</p>
                    </div>
                    """
                )
            flash("Thank you for reaching out! Your partnership proposal has been submitted successfully. Our leadership team will connect with you shortly.", "success")
            return redirect(url_for("partners") + "#partner-form")
        except Exception as e:
            app.logger.error(f"Partner proposal submission failed: {e}")
            flash("Unable to submit proposal right now. Please email us directly at info@think4u.org.", "error")
            return redirect(url_for("partners") + "#partner-form")

    return render_template("partners.html", turnstile_site_key=TURNSTILE_SITE_KEY)


@app.route("/previous-events")
@app.route("/events/previous")
@app.route("/events/impact-gallery")
def previous_events():
    """Previous Events & Impact Gallery showcase page."""
    return render_template("previous_events.html")



@app.route("/")
def index():
    """Homepage with stats"""
    try:
        # Fix 6: Select only needed columns and limit to 12 active programs instead of
        # downloading the entire table with all descriptions and image fields.
        response = supabase.table('programs').select(
            'id,title,description,image_url,status,created_at'
        ).eq("status", "active").order("created_at", desc=True).limit(12).execute()
        programs = attach_program_image_display_urls(response.data if response.data else [])
    except Exception as e:
        app.logger.warning(f"Error fetching programs: {e}")
        programs = []

    available_events = []
    try:
        today = datetime.now(timezone.utc).date().isoformat()
        response = supabase.table("volunteer_events") \
            .select("id,title,event_date,event_time,location,city,image_url") \
            .gte("event_date", today) \
            .order("event_date") \
            .limit(6) \
            .execute()
        available_events = response.data or []
    except Exception:
        try:
            response = supabase.table("volunteer_events").select(
                "id,title,event_date,event_time,location,city,image_url"
            ).order("event_date").limit(6).execute()
            available_events = response.data or []
        except Exception as e:
            app.logger.warning(f"Error fetching events for home: {e}")
            available_events = []

    fundraisers = []
    try:
        response = supabase.table("fundraisers") \
            .select("id,title,description,target_amount,raised_amount,status,image_url") \
            .eq("status", "active") \
            .order("created_at", desc=True) \
            .limit(3) \
            .execute()
        fundraisers = response.data or []
    except Exception as e:
        app.logger.warning(f"Error fetching fundraisers for home: {e}")
        fundraisers = []

    hero_media = fetch_media_assets(placement="home_hero", media_type="image", limit=8)
    gallery_photos = fetch_media_assets(placement="home_gallery", media_type="image", limit=12)
    gallery_videos = fetch_media_assets(placement="home_video", media_type="video", limit=6)
    
    # Calculate stats
    stats = {
        'total_donations': 0,
        'total_volunteers': 0,
        'total_programs': len(programs)
    }
    
    # Fix 6: Select only 'id' with count='exact' so Supabase doesn't download the
    # entire row payload for every donation and volunteer in the database just to count them.
    try:
        donations_response = supabase.table('donations').select('id', count='exact').eq("status", "paid").execute()
        stats['total_donations'] = donations_response.count if donations_response.count is not None else len(donations_response.data or [])
    except Exception as e:
        app.logger.warning(f"Error fetching donation count: {e}")
    
    try:
        volunteers_response = supabase.table('volunteers').select('id', count='exact').execute()
        stats['total_volunteers'] = volunteers_response.count if volunteers_response.count is not None else len(volunteers_response.data or [])
    except Exception as e:
        app.logger.warning(f"Error fetching volunteer count: {e}")
    
    return render_template("index.html", 
                          programs=programs, 
                          available_events=available_events,
                          fundraisers=fundraisers,
                          hero_media=hero_media,
                          gallery_photos=gallery_photos,
                          gallery_videos=gallery_videos,
                          stats=stats)


@app.route("/favicon.ico")
@app.route("/favicon.png")
def favicon():
    if request.path.endswith(".png"):
        return redirect(url_for("static", filename="images/favicon.png"))
    return redirect(url_for("static", filename="images/favicon.ico"))


@app.route("/healthz")
@app.route("/api/health")
def healthz():
    active_gw = get_active_payment_gateway()
    db_health = {"healthy": False, "status": "unconfigured"}
    if hasattr(db, "get_health_status"):
        db_health = db.get_health_status()
    elif DB_ENABLED:
        db_health = {"healthy": True, "status": "connected"}
    else:
        db_health = {
            "healthy": False,
            "status": "unconfigured" if not (DATABASE_URL or "").strip() else "unhealthy",
            "error": DB_INIT_ERROR or "Database is not configured.",
        }

    overall_healthy = db_health.get("healthy", False) or not DATABASE_URL
    return jsonify({
        "status": "ok" if overall_healthy else "degraded",
        "version": APP_VERSION,
        "database": db_health,
        "storage": check_r2_status(),
        "active_gateway": active_gw.gateway_id,
        "active_gateway_name": active_gw.gateway_name,
        "payment_enabled": active_gw.is_configured(),
        "gateways": payment_manager.list_gateways(),
    }), 200 if overall_healthy else 503



@app.route("/donate")
@login_required
def donate():
    """Donation page – choose Cashfree or QR/Bank Transfer."""
    saved_draft = session.pop(PENDING_DONATION_FORM_SESSION_KEY, None) or {}
    donation_context = {
        "purpose_type": request.args.get("purpose_type") or saved_draft.get("purpose_type") or "self",
        "purpose_id": request.args.get("purpose_id") or saved_draft.get("purpose_id") or "",
        "purpose_label": request.args.get("purpose_label") or saved_draft.get("purpose_label") or "Self donation",
    }
    donor_name = saved_draft.get("name") or ""
    donor_email = ""
    donor_phone = saved_draft.get("phone") or ""
    donor_address = saved_draft.get("address") or ""
    if current_user.is_authenticated:
        if not donor_name:
            donor_name = getattr(current_user, "name", "") or ""
        donor_email = getattr(current_user, "email", "") or ""
        if not donor_phone:
            donor_phone = getattr(current_user, "phone", "") or ""
        if not donor_address:
            donor_address = getattr(current_user, "address", "") or ""
    amount_display = request.args.get("amount", "")
    if not amount_display and saved_draft.get("amount"):
        try:
            amount_display = str(int(saved_draft["amount"]) // 100) if int(saved_draft["amount"]) % 100 == 0 else f"{int(saved_draft['amount']) / 100:.2f}"
        except Exception:
            amount_display = ""
    is_donation_verified = session.get("donation_otp_verified", False)
    turnstile_site_key = os.getenv("CLOUDFLARE_TURNSTILE_SITE_KEY", "")
    payment_retry_window_minutes = int(os.getenv("PAYMENT_RETRY_WINDOW_MINUTES", "15"))
    return render_template(
        "donate.html",
        donation_context=donation_context,
        donor_name=donor_name,
        donor_email=donor_email,
        donor_phone=donor_phone,
        donor_address=donor_address,
        amount_display=amount_display,
        is_donation_verified=is_donation_verified,
        turnstile_site_key=turnstile_site_key,
        payment_retry_window_minutes=payment_retry_window_minutes,
        account_email=getattr(current_user, "email", "") if current_user.is_authenticated else "",
    )


@app.route("/donation/start", methods=["POST"])
def start_public_donation_verification():
    """Send an email OTP to the donor for verification before payment."""
    data = request.get_json(silent=True) or request.form or {}
    channel = clean_text(data.get("channel", "email"), 10).lower() or "email"
    name = clean_text(data.get("name", "Donor"), 100)

    # ------------------------------------------------------------------
    # DONATION VERIFICATION DISABLED (email + SMS) — payments run without OTP.
    # The email/SMS delivery code below is kept intact; set
    # VERIFICATION_ENABLED=true to restore verification.
    # ------------------------------------------------------------------
    if not VERIFICATION_ENABLED:
        return jsonify({
            "error": "Verification is temporarily disabled. No OTP is required — please proceed directly to payment."
        }), 410

    # Turnstile check for unauthenticated users
    if not current_user.is_authenticated:
        turnstile_token = data.get("cf-turnstile-response") or data.get("turnstile_token") or ""
        if os.getenv("CLOUDFLARE_TURNSTILE_SECRET_KEY") and not verify_turnstile(turnstile_token, get_client_ip()):
            return jsonify({"error": "Security verification failed. Please try again."}), 400

    if channel == "phone":
        return jsonify({"error": "Mobile SMS verification is currently unavailable. Please verify via email."}), 400

    # ------------------------------------------------------------------
    # PHONE (SMS) OTP DELIVERY — DISABLED
    # Email is the active verification channel. The SMS implementation is
    # retained in sms_service.py (generate_and_send_mobile_otp /
    # verify_mobile_otp); uncomment this block to restore phone OTPs.
    #
    # phone = clean_text(data.get("phone", ""), 20)
    # if not phone:
    #     return jsonify({"error": "Phone number is required."}), 400
    # success, msg, norm_phone = generate_and_send_mobile_otp(
    #     phone_input=phone,
    #     purpose="donation",
    #     ip=get_client_ip()
    # )
    # if not success:
    #     return jsonify({"error": msg}), 400
    # session["donation_otp_phone"] = norm_phone
    # session["donation_otp_name"] = name
    # return jsonify({"ok": True, "message": msg, "channel": "phone"}), 200
    # ------------------------------------------------------------------

    # Email OTP flow (delivered through Resend)
    email = normalize_email(data.get("email", ""))
    if not email:
        return jsonify({"error": "A valid email address is required."}), 400

    otp_code = f"{secrets.randbelow(900000) + 100000}"
    session["donation_otp_email"] = email
    session["donation_otp_email_code"] = hash_otp_code(otp_code)
    session["donation_otp_email_expires_at"] = int(datetime.now(timezone.utc).timestamp()) + OTP_EXPIRY_SECONDS
    session["donation_otp_email_attempts"] = 0
    session["donation_otp_name"] = name

    site_url = get_public_site_url()
    email_html = render_template(
        "emails/otp_email.html",
        otp=otp_code,
        expires_minutes=max(1, OTP_EXPIRY_SECONDS // 60),
        flow_label="Donation Verification",
        logo_url=f"{site_url}/static/images/updated_main_logo.jpeg",
        website_url=site_url,
    )
    sent, send_error = send_email_sync(
        subject="Think.4U Donation Verification OTP",
        recipients=[email],
        html=email_html,
    )
    if not sent:
        for key in (
            "donation_otp_email",
            "donation_otp_email_code",
            "donation_otp_email_expires_at",
            "donation_otp_email_attempts",
        ):
            session.pop(key, None)
        app.logger.error("Failed to send donation email OTP to %s: %s", email, send_error)
        return jsonify({"error": "Could not send the verification email. Please check your email address and try again."}), 502
    return jsonify({"ok": True, "message": f"OTP sent to {email}", "channel": "email"}), 200


@app.route("/donation/verify", methods=["POST"])
def verify_public_donation():
    """Verify donor email OTP and mark the session as verified."""
    data = request.get_json(silent=True) or request.form or {}
    otp = clean_text(data.get("otp", ""), 10)
    channel = clean_text(data.get("channel", "email"), 10).lower() or "email"

    # ------------------------------------------------------------------
    # DONATION VERIFICATION DISABLED (email + SMS) — see /donation/start.
    # ------------------------------------------------------------------
    if not VERIFICATION_ENABLED:
        return jsonify({
            "error": "Verification is temporarily disabled. No OTP is required — please proceed directly to payment."
        }), 410

    if not otp or not otp.isdigit() or len(otp) != 6:
        return jsonify({"error": "Invalid OTP. Please enter the 6-digit code."}), 400

    if channel == "phone":
        # ------------------------------------------------------------------
        # PHONE (SMS) VERIFICATION — DISABLED (email verification is active).
        # The SMS implementation is kept intact below; uncomment to restore.
        # phone = clean_text(data.get("phone", ""), 20)
        # verified, msg, _ = verify_mobile_otp(phone, otp, purpose="donation")
        # if not verified:
        #     return jsonify({"error": msg}), 400
        # ------------------------------------------------------------------
        return jsonify({"error": "Mobile SMS verification is currently unavailable. Please verify via email."}), 400
    else:
        stored_email = session.get("donation_otp_email")
        stored_hash = session.get("donation_otp_email_code")
        expires_at = int(session.get("donation_otp_email_expires_at", 0) or 0)
        attempts = int(session.get("donation_otp_email_attempts", 0) or 0)
        email = normalize_email(data.get("email", ""))

        if not stored_email or not stored_hash:
            return jsonify({"error": "No active email verification found. Please request a new OTP."}), 400
        if datetime.now(timezone.utc).timestamp() > expires_at:
            for key in ("donation_otp_email", "donation_otp_email_code", "donation_otp_email_expires_at"):
                session.pop(key, None)
            return jsonify({"error": "This OTP has expired. Please request a new one."}), 400
        if email != stored_email:
            return jsonify({"error": "OTP was sent to a different email address. Please request a new OTP."}), 400
        if attempts >= 5:
            session.pop("donation_otp_email_code", None)
            return jsonify({"error": "Too many invalid attempts. Please request a new OTP."}), 429
        if not verify_otp_hash(stored_hash, otp):
            session["donation_otp_email_attempts"] = attempts + 1
            return jsonify({"error": "OTP is incorrect. Please check the code and try again."}), 400

        session.pop("donation_otp_email_code", None)
        session.pop("donation_otp_email_expires_at", None)
        session.pop("donation_otp_email_attempts", None)

    session["donation_otp_verified"] = True
    return jsonify({"ok": True, "verified": True, "message": "Verification successful!"}), 200


@app.route("/donate-upi")
@login_required
def donate_upi():
    """UPI donation – redirect to main donate page."""
    return redirect(url_for("donate"))


@app.route("/donate-upi/verify", methods=["POST"])
def donate_upi_verify():
    """UPI manual verification – redirect to main donate."""
    return jsonify({"ok": True, "message": "Please use the main donation page."}), 200


@app.route("/create-order", methods=["POST"])
@login_required
def create_order():
    """Validate donation form, save PENDING row in Neon DB first, then create Cashfree order."""
    data = request.get_json(silent=True) or {}
    gateway_name = clean_text(data.get("gateway", "cashfree"), 20).lower()
    if gateway_name == "razorpay":
        return jsonify({"error": "Razorpay is no longer available. Please choose Cashfree or QR / Bank Transfer."}), 400

    try:
        amount_paise = int(data.get("amount", 0))
    except (TypeError, ValueError):
        return jsonify({"error": "Invalid donation amount."}), 400

    if amount_paise < 100:
        return jsonify({"error": "Minimum donation amount is Rs 1 (100 paise)."}), 400

    donor_name = clean_text(data.get("name", ""), 100)
    entered_email = normalize_email(data.get("email", ""))
    donor_phone = clean_text(data.get("phone", ""), 20)
    donor_address = clean_text(data.get("address", ""), 200)
    purpose_type = clean_text(data.get("purpose_type", "self"), 30) or "self"
    purpose_id = clean_text(data.get("purpose_id", ""), 80)
    purpose_label = clean_text(data.get("purpose_label", "Think.4U Donation"), 80) or "Think.4U Donation"

    if not donor_name:
        return jsonify({"error": "Please enter your full name."}), 400
    if not entered_email or "@" not in entered_email:
        return jsonify({"error": "Please enter a valid email address."}), 400

    account_email = normalize_email(getattr(current_user, "email", "") or "")
    if not account_email:
        return jsonify({"error": "Your account email is missing. Please log in again."}), 401

    # Scenario B: Entered email differs from logged-in account email.
    # Block Cashfree checkout, preserve form draft in session, prompt user to sign up/log in.
    if entered_email != account_email:
        session[PENDING_DONATION_FORM_SESSION_KEY] = {
            "name": donor_name,
            "email": entered_email,
            "phone": donor_phone,
            "address": donor_address,
            "amount": amount_paise,
            "purpose_type": purpose_type,
            "purpose_id": purpose_id,
            "purpose_label": purpose_label,
        }
        next_donate_url = url_for("donate")
        return jsonify({
            "error": (
                f"The donation email ({entered_email}) differs from your logged-in account email "
                f"({account_email}). Please sign up or log in with {entered_email} to continue. "
                "Your entered donation details have been saved."
            ),
            "code": "EMAIL_MISMATCH",
            "entered_email": entered_email,
            "account_email": account_email,
            "signup_url": url_for("signup", email=entered_email, next=next_donate_url),
            "login_url": url_for("login", next=next_donate_url),
        }), 409

    user_id = current_db_user_id()
    donor = {
        "name": donor_name,
        "email": account_email,
        "phone": donor_phone,
        "address": donor_address,
        "user_id": user_id,
    }
    notes = {
        "purpose": purpose_label,
        "purpose_type": purpose_type,
    }

    gw = CashfreeGateway()
    if not gw.is_configured():
        return jsonify({"error": f"{gw.gateway_name} is not configured. Please contact support."}), 503

    # Pre-generate deterministic order_id so it is saved in DB BEFORE redirecting to Cashfree.
    ts_part = int(datetime.now(timezone.utc).timestamp())
    order_id = f"CF_{ts_part}_{secrets.token_hex(4).upper()}"
    donation_ref, donation_number = make_donation_ref(user_id=user_id, email=account_email)
    now_iso = datetime.now(timezone.utc).isoformat()
    currency = "INR"

    # STEP 1: Save PENDING donation record into Neon PostgreSQL FIRST.
    pending_payload = {
        "user_id": user_id,
        "name": donor_name,
        "email": account_email,
        "phone": donor_phone,
        "address": donor_address,
        "amount": amount_paise,
        "currency": currency,
        "status": "pending",
        "payment_method": gateway_name,
        "purpose_type": purpose_type,
        "purpose_id": purpose_id,
        "purpose_label": purpose_label,
        "donation_ref": donation_ref,
        "donation_number": donation_number,
        "razorpay_order_id": order_id,
        "cf_order_id": order_id,
        "created_at": now_iso,
        "updated_at": now_iso,
    }
    created_donation = insert_donation_record(pending_payload)
    if not created_donation or not created_donation.get("id"):
        app.logger.error(f"Aborting Cashfree order creation: failed to save pending donation for user {user_id}.")
        return jsonify({
            "error": "Could not save your donation record before payment. Please try again in a moment."
        }), 500

    donation_id = created_donation["id"]
    notes["donation_ref"] = donation_ref
    return_url = url_for("payment_success_redirect", _external=True)
    notify_url = url_for("payment_webhook", _external=True)

    # STEP 2: Only after DB insert succeeds, create the Cashfree order.
    try:
        order = gw.create_order(
            amount_paise=amount_paise,
            currency=currency,
            donor_details=donor,
            notes=notes,
            return_url=return_url,
            notify_url=notify_url,
            order_id=order_id,
        )
    except RuntimeError as e:
        app.logger.error(f"Cashfree order creation error for donation {donation_id}: {e}")
        update_donation_by_id(donation_id, donation_failure_fields(f"Order creation failed: {str(e)[:300]}", status="failed"))
        return jsonify({"error": str(e), "donation_id": donation_id, "donation_ref": donation_ref}), 503
    except Exception as e:
        app.logger.error(f"Unexpected Cashfree order creation error for donation {donation_id}: {e}")
        update_donation_by_id(donation_id, donation_failure_fields("Order creation failed unexpectedly.", status="failed"))
        return jsonify({"error": "Failed to create payment order. Please try again.", "donation_id": donation_id, "donation_ref": donation_ref}), 500

    # STEP 3: Associate Cashfree order_id & payment_session_id with the saved donation row.
    cf_order_id = order.get("order_id") or order_id
    payment_session_id = order.get("payment_session_id") or ""
    update_fields = {
        "razorpay_order_id": cf_order_id,
        "cf_order_id": cf_order_id,
        "payment_session_id": payment_session_id,
        "currency": order.get("currency", currency),
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "gateway_response": {
            "gateway": "cashfree",
            "order_id": cf_order_id,
            "cf_order_status": (order.get("raw_response") or {}).get("order_status") or "ACTIVE",
        },
    }
    updated = update_donation_by_id(donation_id, update_fields)
    if not updated:
        app.logger.error(f"Failed to attach Cashfree order_id {cf_order_id} to donation {donation_id}.")

    remember_pending_donation(cf_order_id, {
        "donation_id": donation_id,
        "user_id": user_id,
        "name": donor_name,
        "email": account_email,
        "phone": donor_phone,
        "address": donor_address,
        "amount": amount_paise,
        "currency": order.get("currency", currency),
        "purpose_type": purpose_type,
        "purpose_id": purpose_id,
        "purpose_label": purpose_label,
        "donation_ref": donation_ref,
        "donation_number": donation_number,
        "created_at": now_iso,
        "payment_method": gateway_name,
    })
    session.pop(PENDING_DONATION_FORM_SESSION_KEY, None)

    order["donation_id"] = donation_id
    order["donation_ref"] = donation_ref
    return jsonify(order), 200


@app.route("/payment-status", methods=["POST"])
@login_required
def payment_status_update():
    """Record client-side payment failure, cancel, or abandon events for the owner's donation only."""
    data = request.get_json(silent=True) or {}
    order_id = clean_text(data.get("order_id", ""), 120)
    status = clean_text(data.get("status", ""), 40).lower()
    reason = clean_text(data.get("reason", ""), 300)
    if not order_id or status not in ("failed", "cancelled", "abandoned"):
        return jsonify({"ok": False, "error": "Invalid order or status."}), 400

    existing = find_donation_by_order_id(order_id)
    if not existing:
        return jsonify({"ok": True}), 200

    owner_id = existing.get("user_id")
    owner_email = normalize_email(existing.get("email") or "")
    cur_email = normalize_email(getattr(current_user, "email", "") or "")
    is_owner = (
        (owner_id is not None and str(owner_id) == str(current_user.id))
        or (bool(owner_email) and bool(cur_email) and owner_email == cur_email)
    )
    if not current_user.is_admin and not is_owner:
        return jsonify({"error": "Forbidden"}), 403

    # Never downgrade a verified paid donation.
    if str(existing.get("status") or "").lower() == "paid":
        return jsonify({"ok": True, "status": "paid"}), 200

    mapped_status = "abandoned" if status in ("cancelled", "abandoned") else "failed"
    failure_fields = donation_failure_fields(reason or mapped_status.title(), status=mapped_status)
    if hasattr(db, "execute_sql"):
        update_donation_if_pending(existing["id"], failure_fields)
    else:
        update_donation_by_id(existing["id"], failure_fields, only_pending=True)
    return jsonify({"ok": True, "status": mapped_status}), 200


@app.route("/payment-success", methods=["GET", "POST"])
def payment_success_redirect():
    """Handle payment success redirect for Cashfree, Razorpay, or pluggable gateway."""
    params = request.values
    order_id = clean_text(
        params.get("order_id") or params.get("order_token") or params.get("razorpay_order_id") or params.get("cf_order_id"),
        120
    )
    gateway_param = clean_text(params.get("gateway"), 40).lower()

    # Auto-detect gateway if not explicitly supplied
    if not gateway_param:
        if order_id.upper().startswith("CF_") or params.get("cf_order_id"):
            gateway_param = "cashfree"
        elif params.get("razorpay_signature") or params.get("checkout_signature"):
            gateway_param = "razorpay"
        else:
            gateway_param = get_active_gateway().gateway_id

    gw = get_active_gateway(gateway_param)

    if not gw.is_configured():
        flash("Payment verification service unavailable. Please contact support.", "error")
        return redirect(url_for("donate") if current_user.is_authenticated else url_for("index"))

    payment_id = clean_text(params.get("payment_token") or params.get("razorpay_payment_id") or params.get("cf_payment_id") or params.get("payment_id"), 120)
    signature = clean_text(params.get("checkout_signature") or params.get("razorpay_signature"), 250)
    error_code = clean_text(params.get("error_code"), 80)
    error_description = clean_text(params.get("error_description"), 250)

    if order_id and (error_code or error_description):
        record_donation_failure(
            order_id,
            error_description or error_code or "Payment failed or was cancelled.",
            payment_id=payment_id,
        )
        flash(error_description or "Payment failed or was cancelled.", "error")
        return redirect(url_for("donate") if current_user.is_authenticated else url_for("index"))

    if not order_id:
        flash("Invalid payment return data: missing order reference.", "error")
        return redirect(url_for("donate") if current_user.is_authenticated else url_for("index"))

    verify_payload = {
        "order_id": order_id,
        "order_token": order_id,
        "razorpay_order_id": order_id,
        "payment_id": payment_id,
        "payment_token": payment_id,
        "razorpay_payment_id": payment_id,
        "checkout_signature": signature,
        "razorpay_signature": signature,
    }

    try:
        verification_result = gw.verify_payment(verify_payload)
        verified_status = str(verification_result.get("status") or "").upper()
        existing_donation = find_donation_by_order_id(order_id)

        # Record any payment attempts returned by Cashfree server-side API
        for attempt in (verification_result.get("payments") or []):
            if not isinstance(attempt, dict):
                continue
            att_amount_paise = amount_to_paise(attempt.get("payment_amount"))
            record_payment_attempt(
                donation_id=existing_donation["id"] if existing_donation else None,
                order_id=order_id,
                cf_payment_id=str(attempt.get("cf_payment_id") or ""),
                payment_status=str(attempt.get("payment_status") or "PENDING").upper(),
                payment_amount_paise=att_amount_paise,
                payment_currency=str(attempt.get("payment_currency") or "INR").upper(),
                payment_method=f"{gw.gateway_name} ({attempt.get('payment_group')})" if attempt.get("payment_group") else gw.gateway_name,
                payment_group=str(attempt.get("payment_group") or ""),
                payment_message=str(attempt.get("payment_message") or ""),
                bank_reference=str(attempt.get("bank_reference") or ""),
                payment_time=attempt.get("payment_time") or None,
                gateway_response={
                    "payment_status": attempt.get("payment_status"),
                    "payment_group": attempt.get("payment_group"),
                    "payment_message": attempt.get("payment_message"),
                    "bank_reference": attempt.get("bank_reference"),
                },
                gateway=gw.gateway_id,
            )

        if not verification_result.get("verified"):
            err_msg = verification_result.get("error") or "Payment verification failed."
            app.logger.warning(f"Payment verification not paid for order {order_id} via {gw.gateway_name}: {err_msg} (status={verified_status})")
            # If the order is already marked paid in DB (e.g. webhook won race), never downgrade it!
            if existing_donation and str(existing_donation.get("status") or "").lower() == "paid":
                flash("Thank you for your generous donation!", "success")
                if current_user.is_authenticated:
                    return redirect(url_for("donation_receipt", donation_id=existing_donation["id"]))
                return redirect(url_for("login", next=url_for("user_donations")))

            if verified_status == "PENDING":
                flash("Your payment is still being confirmed by the bank. Your dashboard will update automatically once confirmed.", "info")
                return redirect(url_for("dashboard") if current_user.is_authenticated else url_for("index"))

            mapped_fail_status = "abandoned" if verified_status == "ABANDONED" else "failed"
            if existing_donation:
                fail_fields = donation_failure_fields(
                    err_msg,
                    payment_id=payment_id or verification_result.get("payment_id"),
                    status=mapped_fail_status,
                )
                if hasattr(db, "execute_sql"):
                    update_donation_if_pending(existing_donation["id"], fail_fields)
                else:
                    update_donation_by_id(existing_donation["id"], fail_fields, only_pending=True)
            else:
                record_donation_failure(
                    order_id,
                    err_msg,
                    payment_id=payment_id or verification_result.get("payment_id"),
                    status=mapped_fail_status,
                )
            flash("Payment verification failed. If your account was debited, our team will verify it shortly.", "error")
            return redirect(url_for("donate") if current_user.is_authenticated else url_for("index"))

        if not existing_donation:
            # The payment is verified, but the pending row was not saved earlier.
            # Rebuild it from the verified Cashfree data and the logged-in donor.
            recovered = None
            if can_recover_donation(order_id, verification_result, current_user):
                recovered_payload = build_paid_donation_payload(
                    order_id, verification_result, payment_id, signature, gw
                )
                recovered = insert_donation_record(recovered_payload)
            if not recovered:
                app.logger.error(f"Paid order {order_id} has no donation record and recovery failed.")
                flash(
                    f"Payment received, but the donation record could not be saved. Please contact support with order ID {order_id}.",
                    "warning",
                )
                return redirect(url_for("dashboard") if current_user.is_authenticated else url_for("index"))
            existing_donation = recovered

        # SECURITY CHECK: Verify exact order amount, payment amount, and currency (Decimal).
        expected_amount_paise = int(existing_donation.get("amount") or 0)
        expected_currency = str(existing_donation.get("currency") or "").upper()
        amounts_ok, amount_error = verify_exact_payment_amounts(
            expected_amount_paise,
            expected_currency,
            verification_result.get("amount_paise"),
            verification_result.get("payment_amount_paise"),
            verification_result.get("order_currency"),
            verification_result.get("payment_currency"),
        )
        if not amounts_ok:
            app.logger.error(
                f"SECURITY ALERT: Payment verification rejected for order {order_id}: {amount_error}"
            )
            flash("Payment verification failed due to amount or currency mismatch.", "error")
            return redirect(url_for("donate") if current_user.is_authenticated else url_for("index"))

        was_already_paid = str(existing_donation.get("status") or "").lower() == "paid"
        final_payment_id = verification_result.get("payment_id") or payment_id or f"{gw.gateway_id}_{order_id}"
        payment_method_label = verification_result.get("payment_method") or gw.gateway_name
        now_iso = datetime.now(timezone.utc).isoformat()

        if was_already_paid:
            # Repeated visit to return_url or webhook won the race — no duplicate side effects.
            pop_pending_donation(order_id)
            donation = existing_donation
            try:
                send_donation_receipt_email_if_needed(donation)
            except Exception as receipt_error:
                app.logger.warning(f"Receipt retry skipped: {receipt_error}")
        else:
            verified_amount_paise = verification_result.get("amount_paise")
            verified_currency = str(verification_result.get("order_currency") or "").upper()
            updated_rows = transition_donation_to_paid(existing_donation["id"], {
                "razorpay_order_id": order_id,
                "cf_order_id": order_id,
                "razorpay_payment_id": final_payment_id,
                "cf_payment_id": final_payment_id,
                "razorpay_signature": signature or f"{gw.gateway_id}_verified",
                "status": "paid",
                "payment_method": payment_method_label,
                "failure_reason": None,
                "paid_at": verification_result.get("payment_time") or now_iso,
                "verified_at": now_iso,
                "updated_at": now_iso,
                "gateway_response": {
                    "gateway": gw.gateway_id,
                    "status": verified_status or "PAID",
                    "order_id": order_id,
                    "cf_payment_id": final_payment_id,
                    "amount_paise": verified_amount_paise,
                    "payment_amount_paise": verification_result.get("payment_amount_paise"),
                    "currency": verified_currency,
                    "payment_method": payment_method_label,
                    "bank_reference": verification_result.get("bank_reference") or "",
                },
            })
            if updated_rows:
                pop_pending_donation(order_id)
                donation = updated_rows[0]
                try:
                    apply_paid_donation_effects(donation)
                except Exception as effect_error:
                    app.logger.warning(f"Donation side effects skipped: {effect_error}")
            else:
                fresh_rows = []
                try:
                    fresh_rows = supabase.table("donations").select("*").eq("id", existing_donation["id"]).limit(1).execute().data or []
                except Exception as fresh_error:
                    app.logger.warning(f"Fresh donation lookup failed: {fresh_error}")
                fresh_donation = fresh_rows[0] if fresh_rows else None
                if fresh_donation and str(fresh_donation.get("status") or "").lower() == "paid":
                    pop_pending_donation(order_id)
                    donation = fresh_donation
                    try:
                        send_donation_receipt_email_if_needed(donation)
                    except Exception as receipt_error:
                        app.logger.warning(f"Receipt retry skipped: {receipt_error}")
                else:
                    app.logger.error(f"Could not update donation {existing_donation['id']} (order {order_id}) to paid.")
                    flash(
                        f"Payment verified, but the donation record could not be updated. Please contact support with order ID {order_id}.",
                        "error",
                    )
                    return redirect(url_for("dashboard") if current_user.is_authenticated else url_for("index"))

        flash("Thank you for your generous donation!", "success")
        if current_user.is_authenticated:
            owner_id = donation.get("user_id")
            owner_email = normalize_email(donation.get("email") or "")
            cur_email = normalize_email(getattr(current_user, "email", "") or "")
            if (owner_id is not None and str(owner_id) == str(current_user.id)) or (owner_email and owner_email == cur_email):
                return redirect(url_for("donation_receipt", donation_id=donation["id"]))
            return redirect(url_for("dashboard"))
        return redirect(url_for("login", next=url_for("user_donations")))

    except Exception as e:
        app.logger.error(f"Payment success handling error: {e}")
        flash("Error processing payment verification.", "error")

    return redirect(url_for("donate") if current_user.is_authenticated else url_for("index"))


@app.route("/payment-webhook", methods=["GET", "POST"])
@app.route("/api/payment/webhook", methods=["GET", "POST"])
def payment_webhook():
    """Server-to-server webhook endpoint for Cashfree & Razorpay payment confirmations."""

    # Cashfree may send a GET request to verify the URL is reachable.
    if request.method == "GET":
        return jsonify({"status": "ok", "service": "think4u-webhook"}), 200

    raw_body = request.get_data()

    # Empty body = Cashfree dashboard test ping (URL reachability check).
    # Respond 200 immediately so the dashboard marks the endpoint as valid.
    if not raw_body or raw_body.strip() in (b"", b"null", b"{}"):
        return jsonify({"status": "ok"}), 200

    # Try to detect a Cashfree test event even without a valid signature.
    # Cashfree sends test pings with a recognisable event type field.
    try:
        _test_body = pyjson.loads(raw_body)
        _event_type = (
            _test_body.get("type") or
            _test_body.get("event_type") or
            _test_body.get("data", {}).get("payment", {}).get("payment_status", "")
        )
        if str(_event_type).upper() in ("TEST", "TEST_WEBHOOK", "PING", "WEBHOOK_TEST"):
            return jsonify({"status": "ok"}), 200
    except Exception:
        pass

    headers = dict(request.headers)

    # Detect gateway from headers
    if "x-webhook-signature" in request.headers or "X-Webhook-Signature" in request.headers:
        gw = get_active_gateway("cashfree")
    elif "X-Razorpay-Signature" in request.headers or "x-razorpay-signature" in request.headers:
        gw = get_active_gateway("razorpay")
    else:
        gw = get_active_gateway()

    res = gw.verify_webhook(headers, raw_body)
    if not res.get("verified"):
        app.logger.warning(f"Webhook signature rejected for {gw.gateway_name}: {res.get('error')}")
        return jsonify({"error": "Invalid signature"}), 400

    event_type = str(res.get("event_type") or "").upper()
    idempotency_key = res.get("idempotency_key") or ""
    webhook_version = res.get("webhook_version") or ""
    webhook_attempt = res.get("webhook_attempt")
    event_time = res.get("event_time") or None
    order_id = str(res.get("order_id") or "")
    payment_id = str(res.get("payment_id") or "")
    status = str(res.get("status") or "").upper()
    if not idempotency_key:
        idempotency_key = build_webhook_idempotency_key(event_type, order_id, payment_id, event_time)

    # Handle HEALTH_ALERT separately: log incident, do NOT touch donations, return HTTP 200.
    if res.get("is_health_alert") or event_type == "HEALTH_ALERT":
        app.logger.warning(f"Cashfree HEALTH_ALERT webhook received: version={webhook_version}")
        log_webhook_event(
            event_type=event_type or "HEALTH_ALERT",
            idempotency_key=idempotency_key,
            webhook_version=webhook_version,
            webhook_attempt=webhook_attempt,
            event_time=event_time,
            processing_status="processed",
            payload_summary=res.get("raw_data") or {},
            gateway=gw.gateway_id,
        )
        return jsonify({"status": "ok", "event": "HEALTH_ALERT"}), 200

    # Idempotency check: skip duplicate webhook deliveries safely.
    if idempotency_key and is_webhook_duplicate(idempotency_key):
        app.logger.info(f"Duplicate webhook skipped: event={event_type} order={order_id} idem={idempotency_key}")
        return jsonify({"status": "ok", "duplicate": True}), 200

    summary = {
        "event_type": event_type,
        "order_id": order_id,
        "cf_payment_id": payment_id,
        "payment_status": res.get("payment_status"),
        "order_amount_paise": res.get("order_amount_paise"),
        "order_currency": res.get("order_currency"),
        "payment_amount_paise": res.get("payment_amount_paise"),
        "payment_currency": res.get("payment_currency"),
        "payment_group": res.get("payment_group"),
    }

    if status == "OTHER" or not order_id:
        log_webhook_event(
            event_type=event_type or "OTHER",
            order_id=order_id,
            cf_payment_id=payment_id,
            idempotency_key=idempotency_key,
            webhook_version=webhook_version,
            webhook_attempt=webhook_attempt,
            event_time=event_time,
            processing_status="ignored",
            payload_summary=summary,
            gateway=gw.gateway_id,
        )
        return jsonify({"status": "ok", "ignored": True}), 200

    try:
        donation = find_donation_by_order_id(order_id)

        if status == "PAID":
            if not donation:
                app.logger.error(f"Webhook {event_type} received for missing donation order_id={order_id} cf_payment_id={payment_id}")
                recovered_payload = build_webhook_donation_payload(order_id, res, gw)
                recovered_payload["cf_order_id"] = order_id
                if payment_id:
                    recovered_payload["cf_payment_id"] = payment_id
                donation = insert_donation_record(recovered_payload)
                if not donation:
                    log_webhook_event(
                        event_type=event_type,
                        order_id=order_id,
                        cf_payment_id=payment_id,
                        idempotency_key=idempotency_key,
                        webhook_version=webhook_version,
                        webhook_attempt=webhook_attempt,
                        event_time=event_time,
                        processing_status="error",
                        processing_error=f"Donation record not found and recovery insert failed for order {order_id}",
                        payload_summary=summary,
                        gateway=gw.gateway_id,
                    )
                    return jsonify({"error": "Donation record synchronization failed"}), 500

            # Always record/update the payment attempt history.
            record_payment_attempt(
                donation_id=donation["id"],
                order_id=order_id,
                cf_payment_id=payment_id,
                payment_status=res.get("payment_status") or "SUCCESS",
                payment_amount_paise=res.get("payment_amount_paise") or res.get("order_amount_paise"),
                payment_currency=res.get("payment_currency") or res.get("order_currency") or "INR",
                payment_method=f"{gw.gateway_name} ({res.get('payment_group')})" if res.get("payment_group") else gw.gateway_name,
                payment_group=res.get("payment_group") or "",
                payment_message=res.get("payment_message") or "",
                bank_reference=res.get("bank_reference") or "",
                payment_time=res.get("payment_time") or None,
                gateway_response=summary,
                gateway=gw.gateway_id,
            )

            # Verify exact order amount, payment amount, and INR currency (Decimal).
            expected_amount = int(donation.get("amount") or 0)
            expected_currency = str(donation.get("currency") or "").upper()
            amounts_ok, amount_error = verify_exact_payment_amounts(
                expected_amount,
                expected_currency,
                res.get("order_amount_paise"),
                res.get("payment_amount_paise"),
                res.get("order_currency"),
                res.get("payment_currency"),
            )
            if not amounts_ok:
                err_msg = f"Payment verification rejected on webhook: {amount_error}"
                app.logger.error(f"SECURITY ALERT [{order_id}]: {err_msg}")
                log_webhook_event(
                    event_type=event_type,
                    order_id=order_id,
                    cf_payment_id=payment_id,
                    donation_id=donation["id"],
                    idempotency_key=idempotency_key,
                    webhook_version=webhook_version,
                    webhook_attempt=webhook_attempt,
                    event_time=event_time,
                    processing_status="error",
                    processing_error=err_msg,
                    payload_summary=summary,
                    gateway=gw.gateway_id,
                )
                return jsonify({"error": amount_error, "code": "PAYMENT_MISMATCH"}), 400

            now_iso = datetime.now(timezone.utc).isoformat()
            pay_group = res.get("payment_group") or ""
            method_label = f"{gw.gateway_name} ({pay_group})" if pay_group else gw.gateway_name
            paid_fields = {
                "razorpay_order_id": order_id,
                "cf_order_id": order_id,
                "razorpay_payment_id": payment_id or f"{gw.gateway_id}_{order_id}",
                "cf_payment_id": payment_id or f"{gw.gateway_id}_{order_id}",
                "status": "paid",
                "payment_method": method_label,
                "failure_reason": None,
                "paid_at": res.get("payment_time") or now_iso,
                "verified_at": now_iso,
                "updated_at": now_iso,
                "gateway_response": summary,
            }
            updated_rows = transition_donation_to_paid(donation["id"], paid_fields)
            if updated_rows:
                donation = updated_rows[0]
                try:
                    apply_paid_donation_effects(donation)
                except Exception as e:
                    app.logger.warning(f"Webhook side effects skipped: {e}")
            else:
                fresh_rows = []
                try:
                    fresh_rows = supabase.table("donations").select("*").eq("id", donation["id"]).limit(1).execute().data or []
                except Exception:
                    fresh_rows = []
                fresh_donation = fresh_rows[0] if fresh_rows else None
                if fresh_donation and str(fresh_donation.get("status") or "").lower() == "paid":
                    donation = fresh_donation
                    try:
                        send_donation_receipt_email_if_needed(donation)
                    except Exception as receipt_error:
                        app.logger.warning(f"Webhook receipt retry skipped: {receipt_error}")
                else:
                    log_webhook_event(
                        event_type=event_type,
                        order_id=order_id,
                        cf_payment_id=payment_id,
                        donation_id=donation["id"],
                        idempotency_key=idempotency_key,
                        webhook_version=webhook_version,
                        webhook_attempt=webhook_attempt,
                        event_time=event_time,
                        processing_status="error",
                        processing_error="Database update to paid returned no rows.",
                        payload_summary=summary,
                        gateway=gw.gateway_id,
                    )
                    return jsonify({"error": "Failed to update donation status"}), 500

            log_webhook_event(
                event_type=event_type,
                order_id=order_id,
                cf_payment_id=payment_id,
                donation_id=donation["id"],
                idempotency_key=idempotency_key,
                webhook_version=webhook_version,
                webhook_attempt=webhook_attempt,
                event_time=event_time,
                processing_status="processed",
                payload_summary=summary,
                gateway=gw.gateway_id,
            )
            return jsonify({"status": "ok"}), 200

        if status in ("FAILED", "CANCELLED", "EXPIRED", "ABANDONED"):
            mapped_status = "abandoned" if status in ("ABANDONED", "CANCELLED", "EXPIRED") else "failed"
            if donation:
                record_payment_attempt(
                    donation_id=donation["id"],
                    order_id=order_id,
                    cf_payment_id=payment_id,
                    payment_status=res.get("payment_status") or status,
                    payment_amount_paise=res.get("payment_amount_paise") or res.get("order_amount_paise"),
                    payment_currency=res.get("payment_currency") or res.get("order_currency") or "INR",
                    payment_method=f"{gw.gateway_name} ({res.get('payment_group')})" if res.get("payment_group") else gw.gateway_name,
                    payment_group=res.get("payment_group") or "",
                    payment_message=res.get("payment_message") or "",
                    bank_reference=res.get("bank_reference") or "",
                    payment_time=res.get("payment_time") or None,
                    gateway_response=summary,
                    gateway=gw.gateway_id,
                )
                # Never downgrade a verified paid donation because of a later failed attempt.
                fail_reason = res.get("payment_message") or res.get("error") or event_type or "Payment failed"
                fail_fields = donation_failure_fields(fail_reason, payment_id=payment_id, status=mapped_status)
                if hasattr(db, "execute_sql"):
                    update_donation_if_pending(donation["id"], fail_fields)
                else:
                    update_donation_by_id(donation["id"], fail_fields, only_pending=True)
            else:
                app.logger.warning(f"Webhook {event_type} for unknown order_id={order_id}")

            log_webhook_event(
                event_type=event_type,
                order_id=order_id,
                cf_payment_id=payment_id,
                donation_id=donation["id"] if donation else None,
                idempotency_key=idempotency_key,
                webhook_version=webhook_version,
                webhook_attempt=webhook_attempt,
                event_time=event_time,
                processing_status="processed" if donation else "ignored",
                processing_error=None if donation else f"No donation found for order_id={order_id}",
                payload_summary=summary,
                gateway=gw.gateway_id,
            )
            return jsonify({"status": "ok"}), 200

    except Exception as e:
        app.logger.error(f"Webhook processing error for {event_type}/{order_id}: {e}")
        log_webhook_event(
            event_type=event_type,
            order_id=order_id,
            cf_payment_id=payment_id,
            idempotency_key=idempotency_key,
            webhook_version=webhook_version,
            webhook_attempt=webhook_attempt,
            event_time=event_time,
            processing_status="error",
            processing_error=str(e)[:500],
            payload_summary=summary,
            gateway=gw.gateway_id,
        )
        # Return 500 so Cashfree retries transient DB/processing failures.
        return jsonify({"error": "Processing failed"}), 500

    return jsonify({"status": "ok"}), 200




@app.route("/upi-qr")
def upi_qr():
    """UPI QR code generation - disabled while donation services are under maintenance."""
    return redirect(url_for("donate"))


@app.route("/donation-receipt/<donation_id>")
@login_required
def donation_receipt(donation_id):
    donation_id = db_id(donation_id)
    try:
        response = supabase.table("donations").select("*").eq("id", donation_id).execute()

        if not response.data:
            flash("Donation not found", "error")
            return redirect(url_for("donate"))

        donation = response.data[0]

        owner_id = donation.get("user_id")
        owner_email = (donation.get("email") or "").strip().lower()
        cur_email = (getattr(current_user, "email", "") or "").strip().lower()
        is_owner = (
            (owner_id is not None and str(owner_id) == str(current_user.id))
            or (bool(owner_email) and bool(cur_email) and owner_email == cur_email)
        )

        if not current_user.is_admin and not is_owner:
            flash("You can only view your own donation receipts.", "error")
            return redirect(url_for("user_donations"))

        if donation.get("status") != "paid":
            flash("Payment not completed", "warning")
            return redirect(url_for("donate"))

        created_at_raw = donation.get("created_at")
        if created_at_raw:
            donation["created_at"] = datetime.fromisoformat(created_at_raw.replace("Z", "+00:00"))

        receipt_url = url_for("donation_receipt", donation_id=donation_id, _external=True)
        qr_code = generate_qr(receipt_url)

        context = {
            "donation": donation,
            "amount": donation.get("amount", 0),
            "display_amount": format_inr_currency(donation.get("amount", 0)),
            "payment_method": donation.get("payment_method", "Online"),
            "qr_code": qr_code,
            "receipt_url": receipt_url,
        }

        send_donation_receipt_email_if_needed(donation, context)

        return render_template("emails/donation_receipt.html", **context)

    except Exception:
        traceback.print_exc()
        flash("Error loading receipt", "error")
        return redirect(url_for("donate"))


@app.route("/donation-receipt/<donation_id>/download")
@login_required
def download_donation_receipt_pdf(donation_id):
    """Return the signed-in donor's official PDF receipt."""
    donation_id = db_id(donation_id)
    try:
        response = supabase.table("donations").select("*").eq("id", donation_id).execute()
        if not response.data:
            abort(404)

        donation = response.data[0]
        owner_id = donation.get("user_id")
        owner_email = (donation.get("email") or "").strip().lower()
        cur_email = (getattr(current_user, "email", "") or "").strip().lower()
        is_owner = (
            (owner_id is not None and str(owner_id) == str(current_user.id))
            or (bool(owner_email) and bool(cur_email) and owner_email == cur_email)
        )
        if not current_user.is_admin and not is_owner:
            abort(403)
        if donation.get("status") != "paid":
            abort(404)

        created_at_raw = donation.get("created_at")
        if isinstance(created_at_raw, str):
            donation["created_at"] = datetime.fromisoformat(created_at_raw.replace("Z", "+00:00"))

        receipt_url = url_for("donation_receipt", donation_id=donation_id, _external=True)
        pdf = generate_receipt_pdf({
            "donation": donation,
            "amount": donation.get("amount", 0),
            "display_amount": format_inr_currency(donation.get("amount", 0)),
            "payment_method": donation.get("payment_method", "Online"),
            "qr_code": generate_qr(receipt_url),
            "receipt_url": receipt_url,
        })
        receipt_number = secure_filename(str(donation.get("donation_ref") or f"T4U-{donation_id}"))
        return send_file(
            BytesIO(pdf),
            mimetype="application/pdf",
            as_attachment=True,
            download_name=f"Think4U-Donation-Receipt-{receipt_number}.pdf",
            max_age=0,
        )
    except HTTPException:
        raise
    except Exception:
        app.logger.exception("Could not generate receipt PDF for donation %s", donation_id)
        flash("The receipt PDF could not be generated. Please try again.", "error")
        return redirect(url_for("donation_receipt", donation_id=donation_id))


def generate_receipt_pdf(context):
    """Create a single-page, official Think.4U donation receipt PDF."""
    buffer = BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=A4, pageCompression=1)
    page_width, page_height = A4
    donation = context["donation"]
    created_at = donation.get("created_at") or datetime.now(timezone.utc)
    if isinstance(created_at, str):
        created_at = datetime.fromisoformat(created_at.replace("Z", "+00:00"))

    navy = colors.HexColor("#12344D")
    teal = colors.HexColor("#078B98")
    green = colors.HexColor("#168144")
    pale_blue = colors.HexColor("#EDF6FA")
    line = colors.HexColor("#C9D8DF")
    ink = colors.HexColor("#17252B")
    muted = colors.HexColor("#62747C")
    left, right = 38, page_width - 38
    amount_paise = context.get("amount") or 0
    formatted_amount = format_inr_amount(amount_paise)
    receipt_number = str(donation.get("donation_ref") or f"T4U-{donation.get('id')}")
    reference = str(donation.get("razorpay_payment_id") or donation.get("payment_id") or "Payment verified")

    def text(value, limit=96):
        value = str(value or "—").replace("\n", ", ").strip()
        return value if len(value) <= limit else value[:limit - 1] + "…"

    def draw_wrapped(value, x, y, width, size=8, leading=11, color=ink, max_lines=3, font="Helvetica"):
        words, lines, current = text(value, 240).split(), [], ""
        for word in words:
            candidate = (current + " " + word).strip()
            if pdf.stringWidth(candidate, font, size) <= width or not current:
                current = candidate
            else:
                lines.append(current)
                current = word
        if current:
            lines.append(current)
        for index, value_line in enumerate(lines[:max_lines]):
            pdf.setFillColor(color)
            pdf.setFont(font, size)
            pdf.drawString(x, y - index * leading, value_line)
        return y - min(len(lines), max_lines) * leading

    # Background and brand strip.
    pdf.setFillColor(colors.white)
    pdf.rect(0, 0, page_width, page_height, stroke=0, fill=1)
    for offset, width, colour in ((0, 210, teal), (210, 190, colors.HexColor("#8FD4C1")), (400, page_width - 400, colors.HexColor("#F29A3C"))):
        pdf.setFillColor(colour)
        pdf.rect(offset, page_height - 8, width, 8, stroke=0, fill=1)

    # Subtle watermark; transparency is best-effort on older ReportLab builds.
    try:
        pdf.setFillAlpha(0.055)
    except AttributeError:
        pass
    pdf.saveState()
    pdf.translate(page_width / 2, page_height / 2)
    pdf.rotate(32)
    pdf.setFillColor(colors.HexColor("#61B7BA"))
    pdf.setFont("Helvetica-Bold", 49)
    pdf.drawCentredString(0, 0, "THINK.4U")
    pdf.restoreState()
    try:
        pdf.setFillAlpha(1)
    except AttributeError:
        pass

    logo_path = os.path.join(app.root_path, "static", "images", "think4u-main-logo.jpeg")
    if os.path.isfile(logo_path):
        try:
            pdf.drawImage(ImageReader(logo_path), left, page_height - 107, 76, 76, preserveAspectRatio=True, mask="auto")
        except Exception:
            app.logger.warning("Receipt logo could not be embedded")
    pdf.setFillColor(navy)
    pdf.setFont("Helvetica-Bold", 20)
    pdf.drawString(left + 87, page_height - 54, get_cms_content("org_name", "Think.4U Charitable Trust"))
    pdf.setFont("Helvetica", 8)
    pdf.setFillColor(muted)
    pdf.drawString(left + 87, page_height - 69, "Love in action, care with compassion")
    pdf.drawString(left + 87, page_height - 82, "Registered charitable organisation")
    pdf.setStrokeColor(line)
    pdf.line(right - 155, page_height - 31, right - 155, page_height - 105)
    pdf.setFillColor(ink)
    pdf.setFont("Helvetica", 8)
    draw_wrapped(get_cms_content("contact_address", "Hyderabad, Telangana, India"), right - 143, page_height - 49, 135, 8, 10, ink, 3)
    pdf.drawString(right - 143, page_height - 84, text(get_cms_content("contact_email", "info@think4u.org"), 32))
    pdf.drawString(right - 143, page_height - 97, text(get_cms_content("contact_phone", ""), 32))

    y = page_height - 125
    pdf.setStrokeColor(line)
    pdf.line(left, y, right, y)
    y -= 27
    pdf.setFillColor(navy)
    pdf.setFont("Times-Bold", 19)
    pdf.drawCentredString(page_width / 2, y, "OFFICIAL CHARITY DONATION RECEIPT")
    pdf.setFillColor(teal)
    pdf.setFont("Times-Italic", 10)
    pdf.drawCentredString(page_width / 2, y - 16, "Thank you for your generous contribution towards a better tomorrow.")

    y -= 61
    # Receipt identity strip.
    pdf.setFillColor(navy)
    pdf.roundRect(left, y - 44, 275, 44, 6, stroke=0, fill=1)
    pdf.setFillColor(colors.white)
    pdf.setFont("Helvetica-Bold", 7)
    pdf.drawString(left + 12, y - 16, "RECEIPT NO.")
    pdf.drawString(left + 144, y - 16, "PAYMENT REFERENCE ID")
    pdf.setFont("Helvetica-Bold", 10)
    pdf.drawString(left + 12, y - 31, text(receipt_number, 22))
    pdf.drawString(left + 144, y - 31, text(reference, 24))
    pdf.setFillColor(colors.HexColor("#EFF4FB"))
    pdf.roundRect(left + 291, y - 44, 126, 44, 6, stroke=0, fill=1)
    pdf.setFillColor(navy)
    pdf.setFont("Helvetica-Bold", 7)
    pdf.drawString(left + 304, y - 16, "RECEIPT DATE")
    pdf.setFont("Helvetica-Bold", 10)
    try:
        _ist = ZoneInfo("Asia/Kolkata")
    except Exception:
        _ist = timezone(timedelta(hours=5, minutes=30))
    pdf.drawString(left + 304, y - 31, created_at.astimezone(_ist).strftime("%d %b %Y"))
    pdf.setStrokeColor(green)
    pdf.setFillColor(colors.HexColor("#F0FAF3"))
    pdf.roundRect(right - 119, y - 44, 119, 44, 6, stroke=1, fill=1)
    pdf.setFillColor(green)
    pdf.setFont("Helvetica-Bold", 10)
    pdf.drawCentredString(right - 59, y - 23, "✓  VERIFIED")
    pdf.setFont("Helvetica", 7)
    pdf.drawCentredString(right - 59, y - 34, "Transaction verified")

    y -= 64
    column_gap, column_width = 14, (right - left - 14) / 2
    for x, title in ((left, "DONOR DETAILS"), (left + column_width + column_gap, "DONATION DETAILS")):
        pdf.setStrokeColor(line)
        pdf.setFillColor(colors.white)
        pdf.roundRect(x, y - 143, column_width, 143, 6, stroke=1, fill=1)
        pdf.setFillColor(pale_blue)
        pdf.roundRect(x, y - 27, column_width, 27, 6, stroke=0, fill=1)
        pdf.setFillColor(navy)
        pdf.setFont("Helvetica-Bold", 9)
        pdf.drawString(x + 13, y - 17, title)
    donor_x, details_x = left + 13, left + column_width + column_gap + 13
    pdf.setFillColor(ink)
    pdf.setFont("Helvetica-Bold", 11)
    pdf.drawString(donor_x, y - 48, text(donation.get("name") or "Anonymous Donor", 40))
    pdf.setFont("Helvetica", 8)
    pdf.setFillColor(muted)
    donor_y = draw_wrapped(donation.get("email") or "", donor_x, y - 64, column_width - 26, 8, 11, muted, 1)
    donor_y = draw_wrapped(donation.get("phone") or "", donor_x, donor_y - 2, column_width - 26, 8, 11, muted, 1)
    draw_wrapped(donation.get("address") or "Address not provided", donor_x, donor_y - 5, column_width - 26, 8, 10, muted, 3)
    pdf.setFillColor(navy)
    pdf.setFont("Helvetica-Bold", 18)
    pdf.drawString(details_x, y - 53, f"Rs {formatted_amount}")
    pdf.setFont("Helvetica", 8)
    pdf.setFillColor(muted)
    pdf.drawString(details_x, y - 70, amount_to_inr_words(amount_paise))
    pdf.setFillColor(ink)
    pdf.setFont("Helvetica-Bold", 8)
    pdf.drawString(details_x, y - 93, "Purpose / For")
    pdf.setFont("Helvetica", 8)
    draw_wrapped(donation.get("purpose_label") or "General charitable donation", details_x + 84, y - 93, column_width - 98, 8, 10, ink, 2)
    pdf.setFont("Helvetica-Bold", 8)
    pdf.drawString(details_x, y - 117, "Payment method")
    pdf.setFont("Helvetica", 8)
    pdf.drawString(details_x + 84, y - 117, text(context.get("payment_method") or "Online payment", 30))

    y -= 162
    pdf.setStrokeColor(line)
    pdf.roundRect(left, y - 86, right - left, 86, 6, stroke=1, fill=0)
    qr_raw = context.get("qr_code")
    if qr_raw:
        try:
            pdf.drawImage(ImageReader(BytesIO(base64.b64decode(qr_raw))), left + 13, y - 74, 62, 62, mask="auto")
        except Exception:
            app.logger.warning("Receipt QR code could not be embedded")
    pdf.setFillColor(navy)
    pdf.setFont("Helvetica-Bold", 10)
    pdf.drawString(left + 89, y - 28, "VERIFY THIS RECEIPT")
    pdf.setFont("Helvetica", 8)
    pdf.setFillColor(muted)
    draw_wrapped("Scan the QR code to verify this digitally recorded donation receipt online.", left + 89, y - 43, 190, 8, 11, muted, 3)
    pdf.setFillColor(teal)
    pdf.setFont("Helvetica-Bold", 7)
    pdf.drawString(left + 89, y - 73, text(context.get("receipt_url") or "", 42))
    pdf.setStrokeColor(line)
    pdf.line(right - 160, y - 8, right - 160, y - 78)
    pdf.setFillColor(green)
    pdf.setFont("Helvetica-Bold", 9)
    pdf.drawCentredString(right - 80, y - 30, "PAYMENT RECEIVED")
    pdf.setFillColor(muted)
    pdf.setFont("Helvetica", 7)
    pdf.drawCentredString(right - 80, y - 47, "This receipt is digitally recorded")
    pdf.drawCentredString(right - 80, y - 59, "and securely verifiable online.")

    y -= 108
    pdf.setStrokeColor(line)
    pdf.line(left, y, right, y)
    pdf.setFillColor(navy)
    pdf.setFont("Times-Bold", 11)
    pdf.drawCentredString(page_width / 2, y - 17, "OUR STATUTORY DETAILS")
    pdf.setFont("Helvetica", 8)
    pdf.setFillColor(ink)
    statutory = [
        ("PAN", get_cms_content("tax_id", "Available on request")),
        ("80G CERTIFICATE", get_cms_content("cert_80g", "Available on request")),
        ("REGISTRATION NO.", get_cms_content("registration_number", "131/2025 (Govt. of Telangana)")),
        ("FCRA REGISTRATION", get_cms_content("fcra_registration", "Not applicable")),
    ]
    stat_y = y - 40
    stat_width = (right - left) / 4
    for index, (label, value) in enumerate(statutory):
        x = left + index * stat_width
        if index:
            pdf.setStrokeColor(line)
            pdf.line(x, stat_y - 18, x, stat_y + 20)
        pdf.setFillColor(muted)
        pdf.setFont("Helvetica-Bold", 6.5)
        pdf.drawCentredString(x + stat_width / 2, stat_y + 11, label)
        pdf.setFillColor(ink)
        pdf.setFont("Helvetica", 7.5)
        pdf.drawCentredString(x + stat_width / 2, stat_y - 3, text(value, 24))

    y -= 79
    pdf.setFillColor(colors.HexColor("#EFFAF2"))
    pdf.setStrokeColor(green)
    pdf.roundRect(left, y - 28, right - left, 28, 5, stroke=1, fill=1)
    pdf.setFillColor(green)
    pdf.setFont("Helvetica-Bold", 8.5)
    pdf.drawCentredString(page_width / 2, y - 13, "✓  THIS IS AN AUTO-GENERATED RECEIPT AND DOES NOT REQUIRE A SIGNATURE.")
    pdf.setFont("Helvetica", 7)
    pdf.drawCentredString(page_width / 2, y - 23, "Computer generated and digitally verified by Think.4U Charitable Trust.")
    pdf.setFillColor(navy)
    pdf.setFont("Helvetica-Bold", 8)
    pdf.drawCentredString(page_width / 2, 25, "THANK YOU FOR BEING THE REASON OF CHANGE.")
    pdf.showPage()
    pdf.save()
    return buffer.getvalue()


def claim_donation_receipt_email(donation_id):
    """Atomically claim the single receipt email send for a paid donation."""
    if donation_id is None or not hasattr(db, "execute_sql"):
        return False
    try:
        rows = db.execute_sql(
            "UPDATE public.donations SET receipt_emailed = TRUE, updated_at = NOW() "
            "WHERE id = %s AND LOWER(COALESCE(status, '')) = 'paid' "
            "AND COALESCE(receipt_emailed, FALSE) = FALSE RETURNING id",
            (db_id(donation_id),),
        )
        return bool(rows)
    except Exception as e:
        app.logger.warning(f"Receipt email claim failed for donation {donation_id}: {e}")
        return False


def release_donation_receipt_email_claim(donation_id):
    """Release a failed receipt claim so a later request can retry."""
    if donation_id is None or not hasattr(db, "execute_sql"):
        return
    try:
        db.execute_sql(
            "UPDATE public.donations SET receipt_emailed = FALSE, updated_at = NOW() WHERE id = %s",
            (db_id(donation_id),),
        )
    except Exception as e:
        app.logger.warning(f"Receipt email claim release failed for donation {donation_id}: {e}")


def send_donation_receipt_email_if_needed(donation, context=None):
    """Email a paid donation receipt once, with its official PDF attached."""
    if donation.get("status") != "paid" or donation.get("receipt_emailed") or not donation.get("email"):
        return False
    donation_id = donation.get("id")
    if not claim_donation_receipt_email(donation_id):
        return False
    try:
        created_at_raw = donation.get("created_at")
        if isinstance(created_at_raw, str):
            donation["created_at"] = datetime.fromisoformat(created_at_raw.replace("Z", "+00:00"))
        receipt_url = url_for("donation_receipt", donation_id=donation_id, _external=True)
        donation_amount = donation.get("amount", 0)
        context = context or {
            "donation": donation,
            "amount": donation_amount,
            "display_amount": format_inr_currency(donation_amount),
            "payment_method": donation.get("payment_method", "Online"),
            "qr_code": generate_qr(receipt_url),
            "receipt_url": receipt_url,
        }
        context.setdefault("receipt_url", receipt_url)
        context.setdefault("display_amount", format_inr_currency(donation_amount))
        email_html = render_template(
            "emails/donation_receipt_email.html",
            donation=donation,
            display_amount=context["display_amount"],
            receipt_url=receipt_url,
        )
        receipt_number = donation.get("donation_ref") or f"T4U-{donation_id}"
        sent, error = send_email_sync(
            subject="Thank you for your donation - Think.4U (80G Eligible)",
            recipients=[donation["email"]],
            html=email_html,
            attachments=[(
                f"Think4U-Donation-Receipt-{secure_filename(str(receipt_number))}.pdf",
                "application/pdf",
                generate_receipt_pdf(context),
            )],
        )
        if sent:
            return True
        release_donation_receipt_email_claim(donation_id)
        app.logger.warning("Receipt email not sent for donation %s: %s", donation_id, error)
    except Exception:
        release_donation_receipt_email_claim(donation_id)
        app.logger.exception("Receipt email failed for donation %s", donation.get("id"))
    return False


@app.route("/volunteer", methods=["GET", "POST"])
@login_required
def volunteer():
    """Volunteer registration for logged-in users"""
    existing_application = None

    try:
        existing_response = supabase.table('volunteers') \
            .select('*') \
            .eq('user_id', current_db_user_id()) \
            .order('created_at', desc=True) \
            .limit(1) \
            .execute()
        if existing_response.data:
            existing_application = existing_response.data[0]
    except Exception:
        try:
            fallback_response = supabase.table('volunteers') \
                .select('*') \
                .eq('email', current_user.email) \
                .order('created_at', desc=True) \
                .limit(1) \
                .execute()
            if fallback_response.data:
                existing_application = fallback_response.data[0]
        except Exception as e:
            app.logger.warning(f"Volunteer lookup failed: {e}")

    if request.method == "POST":
        if existing_application and existing_application.get("status") in {"pending", "approved"}:
            flash("You already have an active volunteer registration.", "info")
            return redirect(url_for("volunteer"))

        phone = normalize_phone(request.form.get("phone"))
        message = clean_text(request.form.get("message"), 1000, keep_new_lines=True)
        interest = clean_text(request.form.get("interest"), 80)

        if not phone:
            flash("Please enter a valid 10-digit phone number.", "error")
            return redirect(url_for("volunteer"))

        try:
            supabase.table('volunteers').insert({
                "user_id": current_db_user_id(),
                "name": clean_text(current_user.name, 120),
                "email": current_user.email,
                "phone": phone,
                "interest": interest,
                "message": message,
                "status": "pending",
                "created_at": datetime.now(timezone.utc).isoformat()
            }).execute()

            create_notification_for_user(
                current_user.id,
                "Volunteer request submitted",
                "Your volunteer application is pending admin review."
            )
            if current_user.email:
                submit_html = f"""
                <div style='font-family: Arial, sans-serif; line-height: 1.6; color: #0f172a;'>
                    <h2 style='color:#0ea5e9;'>Thank you for your submission</h2>
                    <p>Hello {html.escape(clean_text(current_user.name, 120) or 'Volunteer')},</p>
                    <p>We received your volunteer request successfully.</p>
                    <p>Our team will get back to you soon.</p>
                </div>
                """
                send_email_async(
                    subject="Think.4U Volunteer Submission Received",
                    recipients=[current_user.email],
                    html=submit_html
                )
            flash("Volunteer registration submitted. We will notify you after review.", "success")
            return redirect(url_for("volunteer"))
        except Exception as e:
            app.logger.error(f"Error creating volunteer: {e}")
            flash("Error submitting volunteer form. Please try again.", "error")

    volunteer_events = []
    if existing_application and existing_application.get("status") == "approved":
        try:
            events_response = supabase.table("volunteer_events") \
                .select("*") \
                .order("event_date") \
                .limit(20) \
                .execute()
            volunteer_events = events_response.data or []
        except Exception:
            volunteer_events = [
                {
                    "title": "Community Food Drive",
                    "event_date": datetime.now(timezone.utc).date().isoformat(),
                    "location": "Main Community Hall",
                    "description": "Distribute food kits and support local families."
                }
            ]

    return render_template(
        "volunteer.html",
        existing_application=existing_application,
        volunteer_events=volunteer_events,
    )


# ===================================
# AUTH ROUTES
# ===================================
@app.route("/signup", methods=["GET", "POST"])
def signup():
    if current_user.is_authenticated:
        return redirect(url_for("dashboard" if not current_user.is_admin else "admin_dashboard"))

    if request.method == "POST":
        name = clean_text(request.form.get("name"), 120)
        email = normalize_email(request.form.get("email"))
        password = request.form.get("password", "")
        confirm_password = request.form.get("confirm_password", "")
        role = clean_text(request.form.get("role") or "donor", 20).lower()
        captcha_answer = request.form.get("captcha_answer")
        turnstile_token = get_turnstile_token()
        next_page = request.args.get("next") or request.form.get("next")
        # New: handle optional phone verification
        phone_raw = clean_text(request.form.get("phone", ""), 20)
        phone_otp = clean_text(request.form.get("phone_otp", ""), 10)
        if phone_raw:
            verified_phone, phone_msg, _ = verify_mobile_otp(phone_raw, phone_otp, purpose="signup")
            if not verified_phone:
                flash(f"Phone verification failed: {phone_msg}", "error")
                return render_template("signup.html", captcha_question=generate_math_captcha("signup"), phone=phone_raw)

        if not verify_math_captcha("signup", captcha_answer):
            flash("Captcha verification failed.", "error")
            return render_template("signup.html", captcha_question=generate_math_captcha("signup"))

        if not verify_turnstile(turnstile_token, get_client_ip()):
            flash("Security verification failed. Please try again.", "error")
            return render_template("signup.html", captcha_question=generate_math_captcha("signup"))

        if not name or not email:
            flash("Name and a valid email are required.", "error")
            return render_template("signup.html", captcha_question=generate_math_captcha("signup"))

        password_ok, password_error = validate_password_strength(password)
        if not password_ok:
            flash(password_error, "error")
            return render_template("signup.html", captcha_question=generate_math_captcha("signup"))

        if password != confirm_password:
            flash("Passwords do not match.", "error")
            return render_template("signup.html", captcha_question=generate_math_captcha("signup"))

        if role not in {"donor", "volunteer", "both"}:
            role = "donor"

        try:
            existing = supabase.table("users").select("id").eq("email", email).limit(1).execute()
            if existing.data:
                flash("Account already exists. Please log in.", "info")
                return redirect(url_for("login"))

            norm_phone_signup = normalize_mobile_phone(phone_raw) if phone_raw else None
            otp = set_pending_otp("signup", email, {
                "name": name,
                "password_hash": generate_password_hash(password),
                "role": role,
                "phone": norm_phone_signup,
                "next_page": next_page if is_safe_redirect_url(next_page) else "",
            })
            email_sent = send_otp_email(email, otp, "Signup Verification")
            if email_sent:
                flash("Signup OTP sent to your email.", "success")
            else:
                if DEV_OTP_FALLBACK_ENABLED:
                    app.logger.warning(f"DEV OTP fallback (signup) for {email}: {otp}")
                    flash("Email OTP failed. In dev mode, use the OTP shown in server logs.", "warning")
                else:
                    session.pop("pending_signup", None)
                    flash("Unable to send OTP email. Please verify mail settings and try again.", "error")
                    return redirect(url_for("signup"))
            return redirect(url_for("verify_signup"))
        except Exception as e:
            app.logger.error(f"Signup error: {e}")
            flash("Unable to start signup. Please try again.", "error")
            return render_template("signup.html", captcha_question=generate_math_captcha("signup"))

    return render_template("signup.html", captcha_question=generate_math_captcha("signup"))


@app.route("/verify-signup", methods=["GET", "POST"])
def verify_signup():
    wants_json = request.is_json

    def _fail(message, status=400):
        if wants_json:
            return jsonify({"error": message}), status
        flash(message, "error")
        return redirect(url_for("verify_signup"))

    pending = session.get("pending_signup")
    if not pending:
        if wants_json:
            return jsonify({
                "error": "Signup session expired. Please sign up again.",
                "redirect": url_for("signup"),
            }), 400
        flash("Signup session expired. Please sign up again.", "error")
        return redirect(url_for("signup"))

    if request.method == "POST":
        data = request.get_json(silent=True) or {} if wants_json else request.form

        turnstile_token = get_turnstile_token()
        if not verify_turnstile(turnstile_token, get_client_ip()):
            return _fail("Security verification failed. Please try again.")

        otp_code = clean_text(data.get("otp"), 10)
        ok, payload_or_message = validate_pending_otp("signup", otp_code)
        if not ok:
            return _fail(payload_or_message)

        payload = payload_or_message.get("payload", {})
        email = payload_or_message.get("email")

        try:
            existing = supabase.table("users").select("*").eq("email", email).limit(1).execute()
            if existing.data:
                session.pop("pending_signup", None)
                if wants_json:
                    return jsonify({
                        "error": "Account already exists. Please login.",
                        "redirect": url_for("login"),
                    }), 409
                flash("Account already exists. Please login.", "info")
                return redirect(url_for("login"))

            insert_payload = {
                "email": email,
                "name": clean_text(payload.get("name"), 120),
                "password_hash": payload.get("password_hash"),
                "role": payload.get("role", "donor"),
                "is_admin": False,
                "email_verified": True,
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
            if payload.get("phone"):
                insert_payload["phone"] = payload["phone"]

            try:
                create_response = supabase.table("users").insert(insert_payload).execute()
            except Exception:
                fallback_payload = {
                    "email": insert_payload["email"],
                    "name": insert_payload["name"],
                    "password_hash": insert_payload["password_hash"],
                    "role": insert_payload["role"],
                    "is_admin": False,
                    "created_at": insert_payload["created_at"],
                }
                create_response = supabase.table("users").insert(fallback_payload).execute()

            user_row = (create_response.data or [None])[0]
            if not user_row:
                fetch_response = supabase.table("users").select("*").eq("email", email).limit(1).execute()
                user_row = (fetch_response.data or [None])[0]

            if not user_row:
                raise ValueError("User could not be created")

            user = User(
                id=user_row["id"],
                email=user_row["email"],
                name=user_row.get("name", "User"),
                is_admin=user_row.get("is_admin", False),
                role=user_row.get("role", "donor")
            )
            login_user(user)
            session.pop("pending_signup", None)

            create_notification_for_user(
                int(user.id),
                "Welcome to Think.4U",
                "Your account is ready. You can now donate, volunteer, and access your dashboard."
            )

            next_page = payload.get("next_page")
            redirect_target = next_page if next_page and is_safe_redirect_url(next_page) else url_for("dashboard")
            if wants_json:
                return jsonify({
                    "ok": True,
                    "verified": True,
                    "message": "Signup complete. Welcome!",
                    "redirect": redirect_target,
                }), 200

            flash("Signup complete. Welcome!", "success")
            return redirect(redirect_target)
        except Exception as e:
            app.logger.error(f"Signup verification error: {e}")
            if wants_json and not DB_ENABLED:
                return jsonify({"error": "Database is not connected. Please try again later."}), 503
            if wants_json:
                return jsonify({"error": "Unable to verify signup. Please try again."}), 500
            flash("Unable to verify signup. Please try again.", "error")

    return render_template("verify_otp.html", flow="signup")


@app.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        return redirect(url_for("admin_dashboard" if current_user.is_admin else "dashboard"))

    if request.method == "POST":
        email = normalize_email(request.form.get("email"))
        password = request.form.get("password", "")
        captcha_answer = request.form.get("captcha_answer")
        turnstile_token = get_turnstile_token()
        next_page = request.args.get("next") or request.form.get("next")

        if not email:
            flash("Please enter a valid email address.", "error")
            return render_template("login.html", captcha_question=generate_math_captcha("login"), next_page=next_page)

        identity = f"{get_client_ip()}:{email}"
        blocked_for = get_login_block_remaining(identity)
        if blocked_for > 0:
            flash(f"Too many attempts. Try again in {blocked_for // 60 + 1} minute(s).", "error")
            return render_template("login.html", captcha_question=generate_math_captcha("login"), next_page=next_page)

        if not verify_math_captcha("login", captcha_answer):
            record_failed_login(identity)
            flash("Captcha verification failed.", "error")
            return render_template("login.html", captcha_question=generate_math_captcha("login"), next_page=next_page)

        if not verify_turnstile(turnstile_token, get_client_ip()):
            record_failed_login(identity)
            flash("Security verification failed. Please try again.", "error")
            return render_template("login.html", captcha_question=generate_math_captcha("login"), next_page=next_page)

        try:
            response = supabase.table('users').select('*').eq('email', email).limit(1).execute()
            if not response.data:
                record_failed_login(identity)
                flash("No account found. Please sign up first.", "info")
                return redirect(url_for("signup"))

            user_data = response.data[0]
            if not check_password_hash(user_data.get('password_hash', ''), password):
                record_failed_login(identity)
                flash("Invalid email or password.", "error")
                return render_template("login.html", captcha_question=generate_math_captcha("login"), next_page=next_page)

            reset_failed_login(identity)

            otp = set_pending_otp("login", email, {
                "id": user_data["id"],
                "email": user_data["email"],
                "name": user_data.get("name", "User"),
                "is_admin": user_data.get("is_admin", False),
                "role": user_data.get("role", "donor"),
                "next_page": next_page,
            })
            email_sent = send_otp_email(email, otp, "Login Verification")
            if email_sent:
                flash("OTP sent to your email.", "success")
            else:
                if DEV_OTP_FALLBACK_ENABLED:
                    app.logger.warning(f"DEV OTP fallback (login) for {email}: {otp}")
                    flash("Email OTP failed. In dev mode, use the OTP shown in server logs.", "warning")
                else:
                    session.pop("pending_login", None)
                    flash("Unable to send OTP email. Please verify mail settings and try again.", "error")
                    return redirect(url_for("login"))
            return redirect(url_for("verify_login"))
        except Exception as e:
            app.logger.error(f"Login error: {e}")
            flash("Login error. Please try again.", "error")
            return render_template("login.html", captcha_question=generate_math_captcha("login"), next_page=next_page)

    return render_template("login.html", captcha_question=generate_math_captcha("login"))


@app.route("/verify-login", methods=["GET", "POST"])
def verify_login():
    pending = session.get("pending_login")
    if not pending:
        flash("Login session expired. Please login again.", "error")
        return redirect(url_for("login"))

    if request.method == "POST":
        turnstile_token = get_turnstile_token()
        if not verify_turnstile(turnstile_token, get_client_ip()):
            flash("Security verification failed. Please try again.", "error")
            return redirect(url_for("verify_login"))

        otp_code = clean_text(request.form.get("otp"), 10)
        ok, payload_or_message = validate_pending_otp("login", otp_code)
        if not ok:
            flash(payload_or_message, "error")
            return redirect(url_for("verify_login"))

        payload = payload_or_message.get("payload", {})
        user = User(
            id=payload.get("id"),
            email=payload.get("email"),
            name=payload.get("name", "User"),
            is_admin=payload.get("is_admin", False),
            role=payload.get("role", "donor"),
        )
        login_user(user)
        session.pop("pending_login", None)

        flash("Logged in successfully.", "success")
        next_page = payload.get("next_page")
        if next_page and is_safe_redirect_url(next_page):
            return redirect(next_page)
        if user.role == "coordinator":
            return redirect(url_for("coordinator_portal"))
        return redirect(url_for("admin_dashboard" if user.is_admin else "dashboard"))

    return render_template("verify_otp.html", flow="login")


# ==============================================================================
# SMS OTP & Mobile Verification Routes
# ==============================================================================
@app.route("/api/sms/send-otp", methods=["POST"])
def api_sms_send_otp():
    """Send SMS OTP to Indian mobile number with rate limiting and turnstile check."""
    data = request.get_json(silent=True) or request.form or {}
    phone = clean_text(data.get("phone"), 20)
    purpose = clean_text(data.get("purpose") or "login", 30).lower()

    # ------------------------------------------------------------------
    # SMS INTEGRATIONS DISABLED — Resend email is the only OTP channel.
    # Commented-out dispatch is retained below in sms_service.py.
    # ------------------------------------------------------------------
    if not os.getenv("SMS_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on"):
        return jsonify({"error": "SMS verification is disabled. Please verify with your email address instead."}), 400

    if not phone:
        return jsonify({"error": "Phone number is required."}), 400

    turnstile_token = get_turnstile_token()
    if not verify_turnstile(turnstile_token, get_client_ip()):
        return jsonify({"error": "Security verification failed. Please try again."}), 400

    success, msg, norm_phone = generate_and_send_mobile_otp(
        phone_input=phone,
        purpose=purpose,
        ip=get_client_ip()
    )
    if not success:
        return jsonify({"error": msg}), 400

    return jsonify({
        "ok": True,
        "message": msg,
        "phone": norm_phone
    }), 200


@app.route("/api/sms/verify-otp", methods=["POST"])
def api_sms_verify_otp():
    """Verify SMS OTP for mobile number."""
    data = request.get_json(silent=True) or request.form or {}
    phone = clean_text(data.get("phone"), 20)
    otp = clean_text(data.get("otp"), 10)
    purpose = clean_text(data.get("purpose") or "login", 30).lower()

    if not phone or not otp:
        return jsonify({"error": "Phone number and OTP code are required."}), 400

    verified, msg, metadata = verify_mobile_otp(phone, otp, purpose=purpose)
    if not verified:
        return jsonify({"error": msg}), 400

    return jsonify({
        "ok": True,
        "verified": True,
        "message": msg
    }), 200


@app.route("/login-phone", methods=["GET", "POST"])
def login_phone():
    """Direct mobile login with SMS OTP, or phone verification / linking for logged-in user."""
    if request.method == "POST":
        phone_raw = request.form.get("phone", "")
        otp_code = request.form.get("otp", "")
        turnstile_token = get_turnstile_token()

        if turnstile_token and not verify_turnstile(turnstile_token, get_client_ip()):
            flash("Security verification failed. Please try again.", "error")
            return render_template("login_phone.html", phone=phone_raw)

        verified, msg, _ = verify_mobile_otp(phone_raw, otp_code, purpose="login")
        if not verified:
            flash(msg, "error")
            return render_template("login_phone.html", phone=phone_raw)

        norm_phone = normalize_mobile_phone(phone_raw)
        try:
            # Case 1: If current user is logged in, link this verified phone to their account
            if current_user.is_authenticated:
                check_conflict = supabase.table("users").select("id").eq("phone", norm_phone).limit(1).execute()
                conflict_row = (check_conflict.data or [None])[0]
                if conflict_row and str(conflict_row.get("id")) != str(current_user.id):
                    flash("This phone number is already linked to another account.", "error")
                    return render_template("login_phone.html", phone=phone_raw)

                supabase.table("users").update({
                    "phone": norm_phone,
                    "updated_at": datetime.now(timezone.utc).isoformat()
                }).eq("id", current_db_user_id()).execute()
                current_user.phone = norm_phone
                flash("Phone number successfully verified and linked to your account!", "success")
                return redirect(url_for("profile"))

            # Case 2: Not logged in. Check if user exists with this phone number
            existing = supabase.table("users").select("*").eq("phone", norm_phone).limit(1).execute()
            user_row = (existing.data or [None])[0]

            if not user_row:
                # Check synthetic email
                synthetic_email = f"user_{norm_phone}@think4u.local"
                email_check = supabase.table("users").select("*").eq("email", synthetic_email).limit(1).execute()
                if email_check.data:
                    user_row = email_check.data[0]
                else:
                    insert_data = {
                        "email": synthetic_email,
                        "name": f"User {norm_phone[-4:]}",
                        "phone": norm_phone,
                        "password_hash": generate_password_hash(secrets.token_urlsafe(16)),
                        "role": "donor",
                        "is_admin": False,
                        "email_verified": True,
                        "created_at": datetime.now(timezone.utc).isoformat()
                    }
                    try:
                        create_res = supabase.table("users").insert(insert_data).execute()
                        user_row = (create_res.data or [None])[0]
                    except Exception:
                        insert_data.pop("phone", None)
                        create_res = supabase.table("users").insert(insert_data).execute()
                        user_row = (create_res.data or [None])[0]

            if not user_row:
                flash("Could not sign in with this mobile number. Please try again.", "error")
                return render_template("login_phone.html")

            user = User(
                id=user_row["id"],
                email=user_row["email"],
                name=user_row.get("name", "User"),
                is_admin=user_row.get("is_admin", False),
                role=user_row.get("role", "donor"),
                phone=user_row.get("phone", norm_phone)
            )
            login_user(user)
            flash("Signed in successfully with mobile number!", "success")
            return redirect(url_for("admin_dashboard" if user.is_admin else "dashboard"))

        except Exception as e:
            app.logger.error(f"Mobile login error: {e}")
            flash("Error during mobile login. Please try again.", "error")
            return render_template("login_phone.html")

    # GET request
    if current_user.is_authenticated and getattr(current_user, "phone", ""):
        flash(f"Your account is already linked with phone number {current_user.phone}", "info")
        return redirect(url_for("profile"))

    return render_template("login_phone.html")


# ==============================================================================
# Social Authentication Routes (Google OAuth 2.0 & Google Sign-In)
# ==============================================================================
@app.route("/auth/google")
def auth_google():
    """Initiate Google OAuth 2.0 login/signup or account linking."""
    if not is_google_auth_configured():
        flash("Google sign-in is not configured yet. Please configure GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET or use email/mobile login.", "info")
        return redirect(url_for("login"))

    state = secrets.token_urlsafe(32)
    session["_google_oauth_state"] = state
    if current_user.is_authenticated:
        session["_link_google_user_id"] = str(current_user.id)
    else:
        session.pop("_link_google_user_id", None)
        next_url = request.args.get("next")
        if next_url and is_safe_redirect_url(next_url):
            session["_google_next_url"] = next_url

    redirect_uri = url_for("auth_google_callback", _external=True)
    google_url = get_google_auth_url(redirect_uri, state)
    return redirect(google_url)


@app.route("/auth/google/callback")
def auth_google_callback():
    """Handle Google OAuth 2.0 callback."""
    state = request.args.get("state")
    code = request.args.get("code")
    error = request.args.get("error")

    expected_state = session.pop("_google_oauth_state", None)
    linking_user_id = session.pop("_link_google_user_id", None)
    next_url = session.pop("_google_next_url", None)

    if error:
        flash(f"Google sign-in was cancelled or encountered an error: {error}", "error")
        return redirect(url_for("profile" if current_user.is_authenticated else "login"))

    if not state or not expected_state or not secrets.compare_digest(state, expected_state):
        flash("Security validation failed during Google sign-in. Please try again.", "error")
        return redirect(url_for("profile" if current_user.is_authenticated else "login"))

    if not code:
        flash("No authorization code returned from Google.", "error")
        return redirect(url_for("profile" if current_user.is_authenticated else "login"))

    redirect_uri = url_for("auth_google_callback", _external=True)
    ok, google_user, err_msg = exchange_code_for_google_user(code, redirect_uri)
    if not ok:
        flash(f"Could not complete Google sign-in: {err_msg}", "error")
        return redirect(url_for("profile" if current_user.is_authenticated else "login"))

    email = google_user["email"]
    name = google_user.get("name") or email.split("@")[0]

    try:
        # 1. Linking mode or user currently authenticated
        target_user_id = linking_user_id or (current_user.id if current_user.is_authenticated else None)
        if target_user_id:
            conflict_res = supabase.table("users").select("id").eq("email", email).limit(1).execute()
            conflict_row = (conflict_res.data or [None])[0]
            if conflict_row and str(conflict_row.get("id")) != str(target_user_id):
                switch_res = supabase.table("users").select("*").eq("id", conflict_row["id"]).limit(1).execute()
                sw_row = switch_res.data[0]
                user = User(
                    id=sw_row["id"],
                    email=sw_row["email"],
                    name=sw_row.get("name", name),
                    is_admin=sw_row.get("is_admin", False),
                    role=sw_row.get("role", "donor"),
                    phone=sw_row.get("phone")
                )
                login_user(user)
                flash(f"Switched to your existing account for {email}!", "success")
                return redirect(url_for("dashboard"))
            else:
                update_data = {
                    "email": email,
                    "email_verified": True,
                    "updated_at": datetime.now(timezone.utc).isoformat()
                }
                if not getattr(current_user, "name", None) or current_user.name.startswith("User"):
                    update_data["name"] = clean_text(name, 120)
                supabase.table("users").update(update_data).eq("id", db_id(target_user_id)).execute()
                current_user.email = email
                if update_data.get("name"):
                    current_user.name = update_data["name"]
                flash("Google account successfully linked!", "success")
                return redirect(url_for("profile"))

        # 2. Not authenticated: find existing account by email to link
        existing = supabase.table("users").select("*").eq("email", email).limit(1).execute()
        user_row = (existing.data or [None])[0]

        if not user_row:
            insert_payload = {
                "email": email,
                "name": clean_text(name, 120),
                "password_hash": generate_password_hash(secrets.token_urlsafe(32)),
                "role": "donor",
                "is_admin": False,
                "email_verified": True,
                "created_at": datetime.now(timezone.utc).isoformat()
            }
            create_resp = supabase.table("users").insert(insert_payload).execute()
            user_row = (create_resp.data or [None])[0]

        if not user_row:
            flash("Unable to create or load your account.", "error")
            return redirect(url_for("login"))

        if not user_row.get("email_verified"):
            supabase.table("users").update({"email_verified": True}).eq("id", user_row["id"]).execute()

        user = User(
            id=user_row["id"],
            email=user_row["email"],
            name=user_row.get("name", name),
            is_admin=user_row.get("is_admin", False),
            role=user_row.get("role", "donor"),
            phone=user_row.get("phone")
        )
        login_user(user)
        flash(f"Welcome, {user.name}! Signed in with Google.", "success")

        if next_url and is_safe_redirect_url(next_url):
            return redirect(next_url)
        return redirect(url_for("admin_dashboard" if user.is_admin else "dashboard"))

    except Exception as e:
        app.logger.error(f"Google login callback exception: {e}")
        flash("An error occurred while finishing Google sign-in. Please try again.", "error")
        return redirect(url_for("login"))


@app.route("/auth/google/credential", methods=["POST"])
def auth_google_credential():
    """Verify Google One Tap / Sign-In credential token via JSON POST with account linking."""
    data = request.get_json(silent=True) or {}
    token = data.get("credential")
    if not token:
        return jsonify({"error": "Missing Google credential token"}), 400

    ok, google_user, err_msg = verify_google_credential_token(token)
    if not ok:
        return jsonify({"error": err_msg}), 400

    email = google_user["email"]
    name = google_user.get("name") or email.split("@")[0]

    try:
        if current_user.is_authenticated:
            conflict_res = supabase.table("users").select("id").eq("email", email).limit(1).execute()
            conflict_row = (conflict_res.data or [None])[0]
            if conflict_row and str(conflict_row.get("id")) != str(current_user.id):
                switch_res = supabase.table("users").select("*").eq("id", conflict_row["id"]).limit(1).execute()
                sw_row = switch_res.data[0]
                user = User(
                    id=sw_row["id"],
                    email=sw_row["email"],
                    name=sw_row.get("name", name),
                    is_admin=sw_row.get("is_admin", False),
                    role=sw_row.get("role", "donor"),
                    phone=sw_row.get("phone")
                )
                login_user(user)
                target_url = url_for("admin_dashboard" if user.is_admin else "dashboard")
                return jsonify({"ok": True, "redirect": target_url, "linked": True}), 200
            else:
                update_data = {
                    "email": email,
                    "email_verified": True,
                    "updated_at": datetime.now(timezone.utc).isoformat()
                }
                if not getattr(current_user, "name", None) or current_user.name.startswith("User"):
                    update_data["name"] = clean_text(name, 120)
                supabase.table("users").update(update_data).eq("id", current_db_user_id()).execute()
                current_user.email = email
                if update_data.get("name"):
                    current_user.name = update_data["name"]
                return jsonify({"ok": True, "redirect": url_for("profile"), "linked": True}), 200

        existing = supabase.table("users").select("*").eq("email", email).limit(1).execute()
        user_row = (existing.data or [None])[0]

        if not user_row:
            insert_payload = {
                "email": email,
                "name": clean_text(name, 120),
                "password_hash": generate_password_hash(secrets.token_urlsafe(32)),
                "role": "donor",
                "is_admin": False,
                "email_verified": True,
                "created_at": datetime.now(timezone.utc).isoformat()
            }
            create_resp = supabase.table("users").insert(insert_payload).execute()
            user_row = (create_resp.data or [None])[0]

        if not user_row:
            return jsonify({"error": "Unable to initialize account"}), 500

        if not user_row.get("email_verified"):
            supabase.table("users").update({"email_verified": True}).eq("id", user_row["id"]).execute()

        user = User(
            id=user_row["id"],
            email=user_row["email"],
            name=user_row.get("name", name),
            is_admin=user_row.get("is_admin", False),
            role=user_row.get("role", "donor"),
            phone=user_row.get("phone")
        )
        login_user(user)

        target_url = url_for("admin_dashboard" if user.is_admin else "dashboard")
        return jsonify({"ok": True, "redirect": target_url}), 200

    except Exception as e:
        app.logger.error(f"Google credential auth error: {e}")
        return jsonify({"error": "Authentication failed"}), 500


@app.route("/logout")
@login_required
def logout():
    """Logout"""
    reason = clean_text(request.args.get("reason", ""), 40).lower()
    logout_user()
    session.pop("pending_login", None)
    session.pop("pending_signup", None)
    session.pop("last_activity_ts", None)
    if reason == "inactive":
        timeout_minutes = max(1, INACTIVITY_TIMEOUT_SECONDS // 60)
        flash(f"You were logged out after {timeout_minutes} minute(s) of inactivity.", "warning")
        return redirect(url_for("login"))
    flash("Logged out successfully", "info")
    return redirect("/")


@app.route("/dashboard")
@login_required
def dashboard():
    if current_user.is_admin:
        return redirect(url_for("admin_dashboard"))
    if getattr(current_user, "role", "") == "coordinator":
        return redirect(url_for("coordinator_portal"))

    recent_donations = []
    all_donations = []
    notifications = []
    volunteer_application = None
    volunteer_events = []
    approved_certificates_count = 0
    donation_records_count = 0

    expire_stale_pending_donations(user_id=current_user.id, email=current_user.email)

    try:
        recent_response = supabase.table("donations") \
            .select("*") \
            .eq("user_id", current_db_user_id()) \
            .order("created_at", desc=True) \
            .limit(4) \
            .execute()
        recent_donations = recent_response.data or []

        full_response = supabase.table("donations") \
            .select("*") \
            .eq("user_id", current_db_user_id()) \
            .order("created_at", desc=True) \
            .execute()
        all_donations = full_response.data or []

        if not recent_donations and not all_donations:
            recent_response = supabase.table("donations") \
                .select("*") \
                .eq("email", current_user.email) \
                .order("created_at", desc=True) \
                .limit(4) \
                .execute()
            recent_donations = recent_response.data or []

            full_response = supabase.table("donations") \
                .select("*") \
                .eq("email", current_user.email) \
                .order("created_at", desc=True) \
                .execute()
            all_donations = full_response.data or []
    except Exception as e:
        app.logger.warning(f"Dashboard donations lookup failed: {e}")
        recent_donations = []
        all_donations = []

    try:
        trim_user_notifications(user_id=current_user.id, max_keep=4)
        notifications_response = supabase.table("notifications") \
            .select("*") \
            .eq("user_id", current_db_user_id()) \
            .order("created_at", desc=True) \
            .limit(4) \
            .execute()
        notifications = notifications_response.data or []
        for notification in notifications:
            notification["body_display"] = normalize_currency_text(notification.get("body", ""))
    except Exception:
        notifications = []

    try:
        volunteer_response = supabase.table("volunteers") \
            .select("*") \
            .eq("user_id", current_db_user_id()) \
            .order("created_at", desc=True) \
            .limit(1) \
            .execute()
        volunteer_application = (volunteer_response.data or [None])[0]

        if volunteer_application and volunteer_application.get("status") == "approved":
            events_response = supabase.table("volunteer_events") \
                .select("*") \
                .order("event_date") \
                .limit(10) \
                .execute()
            volunteer_events = events_response.data or []
    except Exception:
        volunteer_application = volunteer_application or None

    try:
        cert_response = supabase.table("event_certificates") \
            .select("id") \
            .eq("user_id", current_db_user_id()) \
            .eq("status", "approved") \
            .execute()
        approved_certificates_count = len(cert_response.data or [])
    except Exception:
        approved_certificates_count = 0

    paid_donations = [d for d in all_donations if str(d.get("status") or "").lower() == "paid"]
    total_donated = sum((d.get("amount") or 0) for d in paid_donations) / 100
    donation_records_count = len(paid_donations)

    return render_template(
        "dashboard.html",
        recent_donations=recent_donations,
        notifications=notifications,
        total_donated=total_donated,
        donation_records_count=donation_records_count,
        volunteer_application=volunteer_application,
        volunteer_events=volunteer_events,
        approved_certificates_count=approved_certificates_count,
    )


@app.route("/dashboard/donations")
@login_required
def user_donations():
    donations = []
    expire_stale_pending_donations(user_id=current_user.id, email=current_user.email)

    try:
        response = supabase.table("donations") \
            .select("*") \
            .eq("user_id", current_db_user_id()) \
            .order("created_at", desc=True) \
            .execute()
        donations = response.data or []

        if not donations:
            response = supabase.table("donations") \
                .select("*") \
                .eq("email", current_user.email) \
                .order("created_at", desc=True) \
                .execute()
            donations = response.data or []
    except Exception as e:
        app.logger.warning(f"User donations lookup failed: {e}")

    paid_donations = [d for d in donations if str(d.get("status") or "").lower() == "paid"]
    total_donated = sum((d.get("amount") or 0) for d in paid_donations) / 100

    return render_template(
        "donation_history.html",
        donations=donations,
        total_donated=total_donated,
        donation_records_count=len(paid_donations),
    )


@app.route("/previous-donations")
@login_required
def previous_donations():
    return redirect(url_for("user_donations"))


@app.route("/profile")
@login_required
def profile():
    user_profile = {
        "name": current_user.name,
        "email": current_user.email,
        "phone": getattr(current_user, "phone", ""),
        "address": getattr(current_user, "address", ""),
    }
    try:
        response = supabase.table("users").select("*").eq("id", current_db_user_id()).limit(1).execute()
        row = (response.data or [None])[0]
        if row:
            user_profile.update({
                "name": row.get("name") or user_profile["name"],
                "email": row.get("email") or user_profile["email"],
                "phone": row.get("phone") or "",
                "address": row.get("address") or "",
            })
    except Exception as e:
        app.logger.warning(f"Profile lookup failed: {e}")
    return render_template("profile.html", user_profile=user_profile)


@app.route("/profile/request-update", methods=["POST"])
@login_required
def request_profile_update():
    name = clean_text(request.form.get("name"), 120)
    email = normalize_email(request.form.get("email"))
    phone = normalize_phone(request.form.get("phone"))
    address = clean_text(request.form.get("address"), 500, keep_new_lines=True)

    if not name or not email or not phone:
        flash("Name, valid email, and 10 digit phone are required.", "error")
        return redirect(url_for("profile"))

    try:
        if email != current_user.email:
            existing = supabase.table("users").select("id").eq("email", email).limit(1).execute()
            existing_row = (existing.data or [None])[0]
            if existing_row and str(existing_row.get("id")) != str(current_user.id):
                flash("That email is already used by another account.", "error")
                return redirect(url_for("profile"))
    except Exception as e:
        app.logger.warning(f"Profile email uniqueness check failed: {e}")

    otp = set_pending_otp("profile_update", current_user.email, {
        "name": name,
        "email": email,
        "phone": phone,
        "address": address,
    })
    if send_otp_email(current_user.email, otp, "Profile Update Verification"):
        flash("Profile update OTP sent to your current email.", "success")
    elif DEV_OTP_FALLBACK_ENABLED:
        app.logger.warning(f"DEV OTP fallback (profile) for {current_user.email}: {otp}")
        flash("Email OTP failed. In dev mode, use the OTP shown in server logs.", "warning")
    else:
        session.pop("pending_profile_update", None)
        flash("Unable to send OTP email right now.", "error")
        return redirect(url_for("profile"))
    return redirect(url_for("verify_profile_update"))


@app.route("/profile/verify", methods=["GET", "POST"])
@login_required
def verify_profile_update():
    pending = session.get("pending_profile_update")
    if not pending:
        flash("Profile update session expired. Please try again.", "error")
        return redirect(url_for("profile"))

    if request.method == "POST":
        turnstile_token = get_turnstile_token()
        if not verify_turnstile(turnstile_token, get_client_ip()):
            flash("Security verification failed. Please try again.", "error")
            return redirect(url_for("verify_profile_update"))

        ok, payload_or_message = validate_pending_otp("profile_update", request.form.get("otp"))
        if not ok:
            flash(payload_or_message, "error")
            return redirect(url_for("verify_profile_update"))

        payload = payload_or_message.get("payload", {})
        update_payload = {
            "name": clean_text(payload.get("name"), 120),
            "email": normalize_email(payload.get("email")) or current_user.email,
            "phone": normalize_phone(payload.get("phone")) or "",
            "address": clean_text(payload.get("address"), 500, keep_new_lines=True),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        try:
            try:
                response = supabase.table("users").update(update_payload).eq("id", current_db_user_id()).execute()
            except Exception:
                fallback_payload = {
                    "name": update_payload["name"],
                    "email": update_payload["email"],
                    "updated_at": update_payload["updated_at"],
                }
                response = supabase.table("users").update(fallback_payload).eq("id", current_db_user_id()).execute()

            row = (response.data or [None])[0] or {}
            login_user(User(
                id=row.get("id", current_user.id),
                email=row.get("email", update_payload["email"]),
                name=row.get("name", update_payload["name"]),
                is_admin=row.get("is_admin", current_user.is_admin),
                role=row.get("role", current_user.role),
                phone=row.get("phone", update_payload["phone"]),
                address=row.get("address", update_payload["address"]),
            ))
            session.pop("pending_profile_update", None)
            create_notification_for_user(current_user.id, "Profile updated", "Your profile details were updated after OTP verification.")
            flash("Profile updated successfully.", "success")
            return redirect(url_for("profile"))
        except Exception as e:
            app.logger.error(f"Profile update failed: {e}")
            flash("Unable to update profile right now.", "error")

    return render_template("verify_otp.html", flow="profile_update")


@app.route("/api/notifications/latest")
@login_required
def latest_notifications():
    try:
        response = supabase.table("notifications") \
            .select("*") \
            .eq("user_id", current_db_user_id()) \
            .order("created_at", desc=True) \
            .limit(4) \
            .execute()
        notifications = response.data or []
        for item in notifications:
            item["body_display"] = normalize_currency_text(item.get("body", ""))
        return jsonify({"notifications": notifications})
    except Exception as e:
        app.logger.warning(f"Notification API failed: {e}")
        return jsonify({"notifications": []})


@app.route("/appointments", methods=["GET", "POST"])
@login_required
def appointments():
    cleanup_expired_slots_and_meetings()
    if request.method == "POST":
        appointment_date = clean_text(request.form.get("appointment_date"), 20)
        appointment_time = clean_text(request.form.get("appointment_time"), 20)
        purpose = clean_text(request.form.get("purpose"), 120)
        notes = clean_text(request.form.get("notes"), 1000, keep_new_lines=True)

        if not purpose:
            flash("Please enter the appointment purpose.", "error")
            return redirect(url_for("appointments"))

        # Check if user already has an active appointment scheduled on this day (Limit 1 per day)
        if appointment_date:
            try:
                conn = get_db_connection()
                cur = conn.cursor(cursor_factory=RealDictCursor)
                cur.execute("""
                    SELECT id FROM public.appointments
                    WHERE user_id = %s AND (appointment_date = %s OR scheduled_date = %s)
                      AND status NOT IN ('cancelled', 'completed')
                    LIMIT 1;
                """, (current_db_user_id(), appointment_date, appointment_date))
                dup_appt = cur.fetchone()
                cur.close()
                conn.close()
                if dup_appt:
                    flash("You already have an active appointment scheduled on this day. Limit 1 per day.", "warning")
                    return redirect(url_for("appointments"))
            except Exception as e:
                app.logger.warning(f"Failed to check duplicate day appointment: {e}")

        # Check if there is an available slot matching this date and time
        if appointment_date and appointment_time:
            try:
                conn = get_db_connection()
                cur = conn.cursor(cursor_factory=RealDictCursor)
                cur.execute("""
                    SELECT id FROM public.appointment_slots 
                    WHERE slot_date = %s AND slot_time = %s AND status = 'available'
                    LIMIT 1;
                """, (appointment_date, appointment_time))
                matched_slot = cur.fetchone()
                cur.close()
                conn.close()
                if matched_slot:
                    slot_id = matched_slot["id"]
                    return redirect(url_for("book_appointment_slot", slot_id=slot_id), code=307)
            except Exception as e:
                app.logger.warning(f"Failed to find matching slot in POST appointments: {e}")

        try:
            status = "requested"
            reschedule_warning = None
            
            if appointment_date:
                # A. Strict Past date-time check
                try:
                    if appointment_time and appointment_time != "TBA":
                        req_dt = datetime.strptime(f"{appointment_date} {appointment_time}", "%Y-%m-%d %H:%M")
                        if req_dt < meeting_now_naive():
                            flash("Cannot request an appointment in the past.", "error")
                            return redirect(url_for("appointments"))
                    else:
                        req_date = datetime.strptime(appointment_date, "%Y-%m-%d").date()
                        if req_date < meeting_now_naive().date():
                            flash("Cannot request an appointment in the past.", "error")
                            return redirect(url_for("appointments"))
                except Exception:
                    pass
                    
                # B. Sunday check
                if status == "requested":
                    try:
                        dt = datetime.strptime(appointment_date, "%Y-%m-%d")
                        if dt.weekday() == 6:
                            status = "rescheduled"
                            reschedule_warning = "Sundays are holidays."
                    except Exception:
                        pass
                
                # C. Custom holiday check (any coordinator holiday) and Request Window check
                coord_settings_list = []
                if status == "requested":
                    holidays = set()
                    try:
                        coord_res = supabase.table("users").select("global_meeting_settings").eq("role", "coordinator").execute()
                        for row in (coord_res.data or []):
                            g_settings = ensure_meeting_settings_defaults(row.get("global_meeting_settings"))
                            coord_settings_list.append(g_settings)
                            h_list = g_settings.get("holidays") or []
                            for h in h_list:
                                holidays.add(h)
                    except Exception as e:
                        app.logger.warning(f"Failed to fetch coordinator settings: {e}")
                    
                    if appointment_date in holidays:
                        status = "rescheduled"
                        reschedule_warning = "The requested date is a scheduled holiday."
                        
                    if status == "requested" and appointment_date:
                        for g_settings in coord_settings_list:
                            lim = g_settings.get("release_limit_date")
                            if lim and appointment_date > lim:
                                status = "rescheduled"
                                reschedule_warning = f"The requested date is past the coordinator's release limit date ({lim})."
                                break
                        
                # D. Match available slot dates check OR allowed request window check
                if status == "requested":
                    slot_dates = set()
                    try:
                        slots_res = supabase.table("appointment_slots").select("slot_date").eq("status", "available").execute()
                        for row in (slots_res.data or []):
                            slot_dates.add(row.get("slot_date"))
                    except Exception as e:
                        app.logger.warning(f"Failed to fetch slot dates: {e}")
                    
                    # Check if requested time is within the allowed request window of any coordinator
                    in_request_window = False
                    if appointment_time:
                        for g_settings in coord_settings_list:
                            if g_settings.get("allow_custom_requests", True):
                                start_str = g_settings.get("request_start_time", "09:00")
                                end_str = g_settings.get("request_end_time", "17:00")
                                try:
                                    t = list(map(int, appointment_time.split(':')))
                                    s = list(map(int, start_str.split(':')))
                                    e = list(map(int, end_str.split(':')))
                                    t_min = t[0] * 60 + t[1]
                                    s_min = s[0] * 60 + s[1]
                                    e_min = e[0] * 60 + e[1]
                                    if s_min <= t_min <= e_min:
                                        in_request_window = True
                                        break
                                except Exception:
                                    pass
                    
                    if appointment_date not in slot_dates and not in_request_window:
                        status = "rescheduled"
                        reschedule_warning = "There are no available coordinator slots and the selected time is outside allowed coordinator request hours."
            else:
                status = "rescheduled"
                reschedule_warning = "No date was selected."

            payload = {
                "user_id": current_db_user_id(),
                "name": clean_text(current_user.name, 120),
                "email": current_user.email,
                "appointment_date": appointment_date or datetime.now(timezone.utc).date().isoformat(),
                "appointment_time": appointment_time or "TBA",
                "purpose": purpose,
                "notes": notes,
                "status": status,
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
            try:
                payload["requested_date"] = appointment_date or None
                payload["requested_time"] = appointment_time or None
                supabase.table("appointments").insert(payload).execute()
            except Exception:
                payload.pop("requested_date", None)
                payload.pop("requested_time", None)
                supabase.table("appointments").insert(payload).execute()

            create_notification_for_user(
                current_user.id,
                "Appointment submitted",
                f"Your appointment request status: {status.title()}."
            )
            if status == "rescheduled":
                flash(f"Meeting status set to Rescheduled: {reschedule_warning} Please select a valid coordinator slot date.", "warning")
            else:
                flash("Appointment request submitted.", "success")
            return redirect(url_for("appointments"))
        except Exception as e:
            app.logger.error(f"Appointment save failed: {e}")
            flash("Could not save appointment. Please contact support.", "error")

    items = []
    slots = []
    try:
        response = supabase.table("appointments") \
            .select("*") \
            .eq("user_id", current_db_user_id()) \
            .order("created_at", desc=True) \
            .limit(200) \
            .execute()
        items = response.data or []
    except Exception:
        items = []
    attach_meeting_audit_details(items)

    try:
        response = supabase.table("appointment_slots") \
            .select("*") \
            .eq("status", "available") \
            .order("slot_date") \
            .order("slot_time") \
            .limit(30) \
            .execute()
        slots = response.data or []
    except Exception:
        slots = []

    active_appointments = []
    past_appointments = []
    now_dt = meeting_now_naive()

    for a in items:
        a["duration_minutes"] = 30
        is_past = False
        if a.get("status") in ["completed", "cancelled"]:
            is_past = True
        else:
            date_part = str(a.get('scheduled_date') or a.get('appointment_date')).strip()
            time_part = str(a.get('scheduled_time') or a.get('appointment_time') or '').strip()
            dt_str = f"{date_part} {time_part}".strip()
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%d-%m-%Y %H:%M:%S", "%d-%m-%Y %H:%M", "%Y-%m-%d"):
                try:
                    parsed_dt = datetime.strptime(dt_str, fmt)
                    if len(fmt) <= 10:
                        parsed_dt = parsed_dt.replace(hour=23, minute=59)
                    if (now_dt - parsed_dt).total_seconds() > 10800:
                        is_past = True
                    break
                except ValueError:
                    continue
        if is_past:
            past_appointments.append(a)
        else:
            active_appointments.append(a)

    show_all = request.args.get("show_all") == "true"
    has_more = (len(active_appointments) > 3) or (len(past_appointments) > 3)
    
    display_active = active_appointments if show_all else active_appointments[:3]
    display_past = past_appointments if show_all else past_appointments[:3]

    global_settings = ensure_meeting_settings_defaults(None)
    try:
        coord_res = supabase.table("users").select("global_meeting_settings").eq("role", "coordinator").execute()
        if coord_res and hasattr(coord_res, "data") and isinstance(coord_res.data, list) and len(coord_res.data) > 0:
            global_settings = ensure_meeting_settings_defaults(coord_res.data[0].get("global_meeting_settings"))
    except Exception as e:
        app.logger.warning(f"Failed to fetch coordinator settings for rendering: {e}")

    active_user_dates = []
    try:
        res = supabase.table("appointments").select("scheduled_date, appointment_date").eq("user_id", current_db_user_id()).neq("status", "cancelled").neq("status", "completed").execute()
        if res.data:
            dates = set()
            for r in res.data:
                adate = r.get("scheduled_date") or r.get("appointment_date")
                if adate:
                    dates.add(str(adate))
            active_user_dates = list(dates)
    except Exception as e:
        app.logger.warning(f"Failed to load active user appointment dates: {e}")

    return render_template(
        "appointments.html",
        active_appointments=display_active,
        past_appointments=display_past,
        slots=slots,
        show_all=show_all,
        has_more=has_more,
        global_settings=global_settings,
        active_user_dates=active_user_dates
    )



@app.route("/appointments/slot/<slot_id>/book", methods=["POST"])
@login_required
def book_appointment_slot(slot_id):
    slot_id = db_id(slot_id)
    purpose = clean_text(request.form.get("purpose"), 120) or "Coordinator meeting"
    notes = clean_text(request.form.get("notes"), 1000, keep_new_lines=True)

    try:
        # 1. Get the slot
        slot_res = supabase.table("appointment_slots").select("*").eq("id", slot_id).execute()
        if not slot_res.data:
            flash("This appointment slot is no longer available.", "warning")
            return redirect(url_for("appointments"))
            
        slot = slot_res.data[0]
        if slot.get("status") != "available":
            flash("This appointment slot is no longer available.", "warning")
            return redirect(url_for("appointments"))

        # Past Slot check
        slot_date = slot.get("slot_date")
        slot_time = slot.get("slot_time")
        duration = slot.get("duration_minutes") or 30
        if slot_date and slot_time:
            try:
                date_str = str(slot_date)
                time_str = str(slot_time)[:5]
                slot_dt = datetime.strptime(f"{date_str} {time_str}", "%Y-%m-%d %H:%M")
                slot_end_dt = slot_dt + timedelta(minutes=duration)
                if slot_end_dt < meeting_now_naive():
                    flash("Cannot book a past slot.", "warning")
                    return redirect(url_for("appointments"))
            except Exception as e:
                app.logger.warning(f"Past slot check failed: {e}")
                
        # Release Limit Date check
        coordinator_id = slot.get("coordinator_id")
        if coordinator_id:
            try:
                user_res = supabase.table("users").select("global_meeting_settings").eq("id", coordinator_id).execute()
                if user_res.data:
                    g_settings = ensure_meeting_settings_defaults(user_res.data[0].get("global_meeting_settings"))
                    lim = g_settings.get("release_limit_date")
                    if lim and slot_date and str(slot_date) > lim:
                        flash(f"This slot date is past the coordinator's booking limit date ({lim}).", "warning")
                        return redirect(url_for("appointments"))
            except Exception as e:
                app.logger.warning(f"Failed to check coordinator release limit during booking: {e}")
        
        uid = current_db_user_id()
        # Daily Limit check (Limit 1 per day)
        if slot_date:
            app_res = supabase.table("appointments").select("id, appointment_date, scheduled_date").eq("user_id", uid).neq("status", "cancelled").neq("status", "completed").execute()
            if app_res.data:
                for appt in app_res.data:
                    if appt.get("appointment_date") == slot_date or appt.get("scheduled_date") == slot_date:
                        flash("You already have an active appointment scheduled on this day. Limit 1 per day.", "warning")
                        return redirect(url_for("appointments"))

        # 2. Prevent duplicate bookings
        dup_res = supabase.table("appointments").select("id").eq("slot_id", slot_id).eq("user_id", uid).neq("status", "cancelled").neq("status", "completed").execute()
        if dup_res.data:
            flash("You have already booked this slot.", "warning")
            return redirect(url_for("appointments"))

        # 3. Count active bookings
        count_res = supabase.table("appointments").select("id", count="exact").eq("slot_id", slot_id).neq("status", "cancelled").neq("status", "completed").execute()
        active_count = count_res.count if hasattr(count_res, 'count') and count_res.count is not None else len(count_res.data or [])

        limit = slot.get("registration_limit") or 1
        if active_count >= limit:
            flash("This appointment slot has reached its registration limit.", "warning")
            return redirect(url_for("appointments"))

        # 4. Insert appointment
        meet_url = slot.get("meet_url") or build_meet_url(secrets.token_urlsafe(16))
        slot_settings = ensure_meeting_settings_defaults(slot.get("meeting_settings"))
        status = "booked" if slot.get("auto_accept") else "scheduled"
        
        new_appt = {
            "user_id": uid,
            "name": clean_text(current_user.name, 120),
            "email": current_user.email,
            "appointment_date": slot.get("slot_date"),
            "appointment_time": slot.get("slot_time"),
            "requested_date": slot.get("slot_date"),
            "requested_time": slot.get("slot_time"),
            "scheduled_date": slot.get("slot_date"),
            "scheduled_time": slot.get("slot_time"),
            "coordinator_id": slot.get("coordinator_id"),
            "slot_id": slot_id,
            "purpose": purpose,
            "notes": notes,
            "meet_url": meet_url,
            "status": status,
            "meeting_settings": slot_settings,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "uuid": str(uuid.uuid4())
        }
        
        # Supabase may return an empty body for a successful INSERT (the normal
        # `return=minimal` behaviour). Do not turn that booking into an error.
        insert_res = supabase.table("appointments").insert(new_appt).execute()
        appointment = (getattr(insert_res, "data", None) or [new_appt])[0]

        # 5. Update slot
        is_now_full = (active_count + 1) >= limit
        update_data = {
            "booked_by_user_id": uid,
            "updated_at": datetime.now(timezone.utc).isoformat()
        }
        if is_now_full:
            update_data["status"] = "booked"
            
        supabase.table("appointment_slots").update(update_data).eq("id", slot_id).execute()
        
        create_notification_for_user(
            current_user.id,
            "Appointment booked",
            f"Your meeting is scheduled for {slot.get('slot_date')} at {slot.get('slot_time')}."
        )
        # Get coordinator email for syncing
        coordinator_email = None
        coordinator_name = None
        if slot.get("coordinator_id"):
            try:
                coord_res = supabase.table("users").select("email, name").eq("id", slot.get("coordinator_id")).limit(1).execute()
                if coord_res.data:
                    coordinator_email = coord_res.data[0].get("email")
                    coordinator_name = coord_res.data[0].get("name")
            except Exception as e:
                app.logger.warning(f"Failed to fetch coordinator info: {e}")
                
        send_meeting_update_email(
            current_user.email, 
            current_user.name, 
            appointment, 
            "Think.4U appointment booked",
            coordinator_email=coordinator_email,
            coordinator_name=coordinator_name
        )
        flash("Appointment slot booked successfully.", "success")
        
    except Exception as e:
        app.logger.error(f"Appointment slot booking failed: {e}")
        flash("Unable to book this appointment slot.", "error")

    return redirect(url_for("appointments"))


def can_join_appointment(appointment):
    if not appointment or not current_user.is_authenticated:
        return False
    if getattr(current_user, "is_admin", False):
        return True
    if getattr(current_user, "role", "") == "coordinator":
        coordinator_id = appointment.get("coordinator_id")
        return coordinator_id in {None, "", current_db_user_id(), str(current_db_user_id())}
    return (
        str(appointment.get("user_id")) == str(current_db_user_id())
        or normalize_email(appointment.get("email")) == current_user.email
    )


def can_manage_coordinator_record(record):
    """Return whether the current coordinator may change this slot or meeting."""
    if not record or not current_user.is_authenticated:
        return False
    if getattr(current_user, "is_admin", False):
        return True
    if getattr(current_user, "role", "") != "coordinator":
        return False
    owner_id = record.get("coordinator_id")
    return owner_id in {None, "", current_db_user_id(), str(current_db_user_id())}


def is_current_time_near_scheduled(scheduled_date, scheduled_time):
    if not scheduled_date or not scheduled_time:
        return True  # Fallback if not set
    
    # Clean the date and time strings
    date_str = str(scheduled_date).strip()
    time_str = str(scheduled_time).strip()
    
    dt_str = f"{date_str} {time_str}"
    parsed_dt = None
    
    # Support various parsing formats
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%d-%m-%Y %H:%M:%S", "%d-%m-%Y %H:%M"):
        try:
            parsed_dt = datetime.strptime(dt_str, fmt)
            break
        except ValueError:
            continue
            
    if not parsed_dt:
        # Check date-only formats as fallback
        for fmt in ("%Y-%m-%d", "%d-%m-%Y"):
            try:
                parsed_dt = datetime.strptime(date_str, fmt)
                # If date-only, allow any time on that date (set hour/minute to now).
                now = meeting_now_naive()
                parsed_dt = parsed_dt.replace(hour=now.hour, minute=now.minute)
                break
            except ValueError:
                continue
                
    if not parsed_dt:
        return True  # Fallback if we cannot parse
        
    # Participants may open Jitsi before the start and wait in the server-side
    # coordinator lobby.  They are still restricted to this bounded window and
    # cannot create or moderate the meeting.
    diff = meeting_now_naive() - parsed_dt
    return -JITSI_PARTICIPANT_EARLY_JOIN_SECONDS <= diff.total_seconds() <= 10800


def meeting_allowed_participants(record):
    """Return the authorised people for a meeting without relying on Jitsi presence."""
    record = record or {}
    participants = []
    seen = set()

    def add_person(person, role_label="Participant"):
        if not person:
            return
        email = normalize_email(person.get("email")) or ""
        user_id = str(person.get("user_id") or person.get("id") or "")
        identity = email or user_id
        if not identity or identity in seen:
            return
        seen.add(identity)
        participants.append({
            "name": clean_text(person.get("name"), 120) or email or "User",
            "email": email,
            "role": role_label,
        })

    try:
        meet_url = record.get("meet_url")
        slot_id = record.get("slot_id")
        query = supabase.table("appointments").select("user_id,name,email,status")
        if meet_url:
            response = query.eq("meet_url", meet_url).limit(100).execute()
        elif slot_id:
            response = query.eq("slot_id", slot_id).limit(100).execute()
        else:
            response = None
        for appointment in ((response.data or []) if response else [record]):
            if appointment.get("status") not in {"cancelled", "completed"}:
                add_person(appointment)
    except Exception as exc:
        app.logger.warning("Could not load meeting participants: %s", exc)
        add_person(record)

    try:
        coordinator_id = record.get("coordinator_id")
        if coordinator_id:
            response = supabase.table("users").select("id,name,email").eq("id", coordinator_id).limit(1).execute()
            add_person((response.data or [None])[0], "Coordinator")
    except Exception as exc:
        app.logger.warning("Could not load meeting coordinator: %s", exc)

    # A coordinator opening an unused slot has no appointment record yet.
    if getattr(current_user, "is_authenticated", False):
        add_person({"id": current_db_user_id(), "name": current_user.name, "email": current_user.email},
                   "Coordinator" if getattr(current_user, "is_admin", False) or getattr(current_user, "role", "") == "coordinator" else "Participant")
    return participants


def attach_meeting_audit_details(records):
    """Add non-sensitive joined counts/recording state for authorised dashboards."""
    records = records or []
    keys = list({row.get("meet_url") or str(row.get("uuid")) for row in records if row.get("meet_url") or row.get("uuid")})
    counts = {}
    if keys:
        try:
            audit = supabase.table("meeting_attendance").select("meeting_key,user_id").in_("meeting_key", keys).limit(1000).execute()
            for row in audit.data or []:
                key = row.get("meeting_key")
                counts.setdefault(key, set()).add(str(row.get("user_id")))
        except Exception as exc:
            app.logger.debug("Meeting audit details unavailable: %s", exc)
    for record in records:
        key = record.get("meet_url") or str(record.get("uuid"))
        record["joined_participant_count"] = len(counts.get(key, set()))
        record["recording_available"] = bool(record.get("recording_url"))
    return records


def render_jitsi_room(record, seed_text, title, return_url):
    room_name = jitsi_room_from_url_or_seed((record or {}).get("meet_url"), seed_text)
    is_moderator = bool(getattr(current_user, "is_admin", False) or getattr(current_user, "role", "") == "coordinator")
    jwt_token = build_jitsi_jwt(
        room_name,
        current_user.name or current_user.email,
        email=current_user.email,
        moderator=is_moderator,
        user_id=getattr(current_user, "id", "") or JITSI_DEFAULT_USER_ID,
    )
    if JITSI_REQUIRE_JWT and not jwt_token:
        app.logger.error("Refusing to open meeting %s without a Jitsi JWT.", room_name)
        return render_template(
            "meeting_room.html",
            is_invalid=True,
            invalid_reason="Secure meeting access is temporarily unavailable. Please contact support.",
            title="Meeting Unavailable",
            return_url=return_url,
            domain=jitsi_domain(), api_script_url="", room_name="", jwt_token="",
            display_name="", user_email="", direct_meet_url="", jwt_required=True,
            jwt_enabled=False, is_coordinator=False, appointment_uuid=None,
            meeting_settings={}, participants=[]
        ), 503

    # Keep the JWT out of the browser address bar and referrer headers. The
    # External API receives it directly when it creates the authenticated room.
    return render_template(
        "meeting_room.html",
        is_invalid=False,
        title=title,
        return_url=return_url,
        domain=jitsi_domain(),
        api_script_url=jitsi_api_script_url(),
        room_name=room_name,
        jwt_token=jwt_token,
        display_name=current_user.name or current_user.email,
        user_email=current_user.email,
        direct_meet_url="",
        jwt_required=JITSI_REQUIRE_JWT,
        jwt_enabled=bool(jwt_token),
        e2ee_enabled=JITSI_ENABLE_E2EE,
        is_coordinator=is_moderator,
        appointment_uuid=(record or {}).get("uuid"),
        meeting_settings=ensure_meeting_settings_defaults((record or {}).get("meeting_settings")),
        participants=meeting_allowed_participants(record),
        # Jitsi's native lobby is incompatible with the strict token-affiliation
        # policy used here.  Non-coordinators therefore wait in Think.4U until
        # the authorized coordinator has actually joined the conference.
        wait_for_coordinator=bool(
            (record or {}).get("uuid")
            and not is_moderator
            and not (record or {}).get("actual_start_time")
        ),
    )


@app.route("/meeting/<uuid:appointment_uuid>")
@login_required
def meeting_room(appointment_uuid):
    try:
        response = supabase.table("appointments").select("*").eq("uuid", str(appointment_uuid)).limit(1).execute()
        appointment = (response.data or [None])[0]
    except Exception as exc:
        app.logger.warning("Meeting lookup failed: %s", exc)
        appointment = None

    if not appointment or not can_join_appointment(appointment):
        if not current_user.is_authenticated:
            flash("Please log in to join the meeting.", "error")
            session["next"] = request.url
            return redirect(url_for("login"))
        flash("You do not have access to this meeting.", "error")
        return redirect(url_for("appointments"))

    # Apply the join window to every role. Staff receive moderator claims but
    # must not be able to mint an active room token far outside its schedule.
    is_staff = getattr(current_user, "is_admin", False) or getattr(current_user, "role", "") == "coordinator"
    scheduled_date = appointment.get("scheduled_date") or appointment.get("appointment_date")
    scheduled_time = appointment.get("scheduled_time") or appointment.get("appointment_time")
    if not is_current_time_near_scheduled(scheduled_date, scheduled_time):
        return render_template(
                "meeting_room.html",
                is_invalid=True,
                invalid_reason="You can only join the meeting around its scheduled time.",
                title="Meeting Closed",
                return_url=url_for("coordinator_portal") if is_staff else url_for("appointments"),
                domain=jitsi_domain(),
                api_script_url="",
                room_name="",
                jwt_token="",
                display_name="",
                user_email="",
                direct_meet_url="",
                jwt_required=False,
                jwt_enabled=False,
                is_coordinator=False,
                appointment_uuid=None,
                meeting_settings={},
                participants=[]
        )

    if appointment.get("status") in {"completed", "cancelled"}:
        return render_template(
            "meeting_room.html",
            is_invalid=True,
            invalid_reason="This meeting has already ended and cannot be joined.",
            title="Meeting Closed",
            return_url=url_for("coordinator_portal") if is_staff else url_for("appointments"),
            domain=jitsi_domain(),
            api_script_url="",
            room_name="",
            jwt_token="",
            display_name="",
            user_email="",
            direct_meet_url="",
            jwt_required=False,
            jwt_enabled=False,
            is_coordinator=False,
            appointment_uuid=None,
            meeting_settings={},
            participants=[]
        )

    seed_text = f"appointment-{appointment.get('uuid')}"
    return render_jitsi_room(
        appointment,
        seed_text,
        title=f"Think.4U Meeting - {appointment.get('purpose') or 'Appointment'}",
        return_url=url_for("coordinator_portal") if is_staff else url_for("appointments"),
    )


@app.route("/meeting/<uuid:appointment_uuid>/end", methods=["POST"])
@login_required
def end_meeting(appointment_uuid):
    try:
        response = supabase.table("appointments").select("*").eq("uuid", str(appointment_uuid)).limit(1).execute()
        appointment = (response.data or [None])[0]
    except Exception as exc:
        app.logger.warning("Meeting lookup failed: %s", exc)
        appointment = None

    if not appointment or not can_join_appointment(appointment):
        flash("You do not have access to this meeting.", "error")
        return redirect(url_for("appointments"))

    is_staff = getattr(current_user, "is_admin", False) or getattr(current_user, "role", "") == "coordinator"
    if not is_staff:
        flash("Only coordinators/admins can end meetings.", "error")
        return redirect(url_for("appointments"))

    try:
        now_utc = datetime.now(timezone.utc)
        
        # Calculate actual_duration_minutes
        actual_duration = 30
        actual_start_time_str = appointment.get("actual_start_time")
        if actual_start_time_str:
            try:
                start_dt = datetime.fromisoformat(actual_start_time_str.replace("Z", "+00:00"))
                diff = now_utc - start_dt
                actual_duration = int(diff.total_seconds() / 60)
            except Exception:
                pass
                
        # Get scheduled duration from slot if possible, defaulting to 30
        scheduled_duration = appointment.get("duration_minutes", 30)
        
        # Check if duration exceeded
        duration_exceeded = actual_duration > scheduled_duration

        update_payload = {
            "status": "completed",
            "actual_end_time": now_utc.isoformat(),
            "actual_duration_minutes": actual_duration,
            "updated_at": now_utc.isoformat(),
        }

        # Mark all appointments sharing the same meet_url as completed to lock the meeting
        meet_url = appointment.get("meet_url")
        if meet_url:
            supabase.table("appointments").update(update_payload).eq("meet_url", meet_url).execute()
        else:
            supabase.table("appointments").update(update_payload).eq("id", appointment["id"]).execute()
            
        # Conflict Resolution: Check if next meeting overlaps
        try:
            coordinator_id = current_user.id
            next_meetings_res = supabase.table("appointments")\
                .select("*")\
                .eq("coordinator_id", coordinator_id)\
                .in_("status", ["scheduled", "booked"])\
                .execute()
            
            now_local = meeting_now_naive()
            for next_apt in (next_meetings_res.data or []):
                date_str = str(next_apt.get("scheduled_date") or next_apt.get("appointment_date")).strip()
                time_str = str(next_apt.get("scheduled_time") or next_apt.get("appointment_time") or "").strip()
                dt_str = f"{date_str} {time_str}".strip()
                next_dt = None
                for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%d-%m-%Y %H:%M:%S", "%d-%m-%Y %H:%M"):
                    try:
                        next_dt = datetime.strptime(dt_str, fmt)
                        break
                    except ValueError:
                        continue
                        
                if next_dt and now_local > next_dt:
                    supabase.table("appointments").update({
                        "status": "rescheduled",
                        "notes": (next_apt.get("notes") or "") + "\n[Auto-Rescheduled: Coordinator's previous meeting ran overtime.]"
                    }).eq("id", next_apt["id"]).execute()
                    
                    send_email_async(
                        subject="Think.4U Meeting Rescheduled",
                        recipients=[next_apt.get("email")],
                        html=f"<p>Hello {html.escape(next_apt.get('name') or 'User')},</p><p>We apologize, but your coordinator's previous meeting ran over time. Your meeting has been rescheduled. Please log in to your dashboard to request a new time slot.</p>"
                    )
        except Exception as ce:
            app.logger.error(f"Error in conflict resolution: {ce}")
            
        # Email reporting to user and coordinator
        report_subject = f"Think.4U Meeting Summary - {appointment.get('purpose', 'Session')}"
        joined_count = 0
        try:
            meeting_key = meet_url or str(appointment.get("uuid"))
            attendance_res = supabase.table("meeting_attendance").select("user_id").eq("meeting_key", meeting_key).limit(500).execute()
            joined_count = len({str(row.get("user_id")) for row in (attendance_res.data or [])})
        except Exception as exc:
            app.logger.debug("Meeting summary attendance unavailable: %s", exc)
        recording_text = "No recording is available." if not appointment.get("recording_url") else "A server-side recording is available to authorised staff."
        report_html = render_template(
            "emails/meeting_summary_email.html",
            recipient_name=appointment.get("name") or "there",
            started_at=appointment.get("actual_start_time") or now_utc.isoformat(),
            ended_at=now_utc.isoformat(), duration_minutes=actual_duration,
            joined_count=joined_count, recording_status=recording_text,
        )
        recipients = [appointment.get("email")]
        if getattr(current_user, "email", None):
            recipients.append(current_user.email)
            
        if duration_exceeded:
            report_html += f"<p><em>Because the meeting exceeded its scheduled time, a new appointment request has been automatically created for you to schedule a follow-up.</em></p>"
            # Create a duplicate requested appointment for follow-up
            try:
                supabase.table("appointments").insert({
                    "user_id": appointment.get("user_id"),
                    "coordinator_id": appointment.get("coordinator_id"),
                    "name": appointment.get("name"),
                    "email": appointment.get("email"),
                    "purpose": f"Follow-up: {appointment.get('purpose', 'Session')}",
                    "notes": "[Auto-created] Previous meeting exceeded duration.",
                    "status": "requested",
                    "uuid": str(uuid.uuid4())
                }).execute()
            except Exception as re:
                app.logger.error(f"Auto-reschedule failed: {re}")
                
        send_email_async(subject=report_subject, recipients=recipients, html=build_branded_email("Meeting summary", report_html))


        flash(f"Meeting ended successfully. Duration: {actual_duration} mins.", "success")
    except Exception as e:
        app.logger.error(f"Error ending meeting: {e}")
        flash("Unable to end meeting.", "error")

    return redirect(url_for("coordinator_portal") if is_staff else url_for("appointments"))

@app.route("/api/meeting/<uuid:appointment_uuid>/host-status")
@login_required
def meeting_host_status(appointment_uuid):
    """Return whether the authorized coordinator has entered this meeting."""
    try:
        response = supabase.table("appointments").select(
            "uuid,status,actual_start_time,scheduled_date,scheduled_time,appointment_date,appointment_time,user_id,email,meet_url,slot_id"
        ).eq("uuid", str(appointment_uuid)).limit(1).execute()
        appointment = (response.data or [None])[0]
    except Exception as exc:
        app.logger.warning("Meeting host status lookup failed: %s", exc)
        appointment = None

    if not appointment:
        return jsonify({"error": "Not found"}), 404
    if not can_join_appointment(appointment):
        return jsonify({"error": "Unauthorized"}), 403
    if appointment.get("status") in {"completed", "cancelled"}:
        return jsonify({"host_ready": False, "meeting_closed": True}), 200

    scheduled_date = appointment.get("scheduled_date") or appointment.get("appointment_date")
    scheduled_time = appointment.get("scheduled_time") or appointment.get("appointment_time")
    if not is_current_time_near_scheduled(scheduled_date, scheduled_time):
        return jsonify({"host_ready": False, "meeting_closed": True}), 200

    host_ready = bool(appointment.get("actual_start_time"))
    # A group slot creates one appointment row per participant.  Every row
    # shares the same meeting URL, so check the group rather than making each
    # participant wait for a coordinator who started a sibling row.
    if not host_ready and appointment.get("meet_url"):
        try:
            response = supabase.table("appointments").select("actual_start_time").eq(
                "meet_url", appointment["meet_url"]
            ).limit(100).execute()
            host_ready = any(row.get("actual_start_time") for row in (response.data or []))
        except Exception as exc:
            app.logger.warning("Meeting group host status lookup failed: %s", exc)

    return jsonify({"host_ready": host_ready, "meeting_closed": False}), 200


@app.route("/api/meeting/<uuid:appointment_uuid>/attendance", methods=["POST"])
@login_required
def record_meeting_attendance(appointment_uuid):
    """Record an authenticated join for the meeting audit trail.

    The endpoint derives identity and the meeting key from server-side records;
    the browser cannot submit an arbitrary participant or room.
    """
    try:
        response = supabase.table("appointments").select("id,uuid,meet_url,status,user_id,email").eq(
            "uuid", str(appointment_uuid)
        ).limit(1).execute()
        appointment = (response.data or [None])[0]
    except Exception as exc:
        app.logger.warning("Attendance lookup failed: %s", exc)
        appointment = None

    if not appointment:
        return jsonify({"error": "Meeting not found"}), 404
    if not can_join_appointment(appointment):
        return jsonify({"error": "Unauthorized"}), 403
    if appointment.get("status") in {"completed", "cancelled"}:
        return jsonify({"error": "Meeting closed"}), 409

    meeting_key = appointment.get("meet_url") or str(appointment_uuid)
    payload = {
        "meeting_key": meeting_key,
        "appointment_id": appointment.get("id"),
        "user_id": str(current_db_user_id()),
        "email": normalize_email(current_user.email),
        "name": clean_text(current_user.name, 120) or "User",
        "role": "admin" if getattr(current_user, "is_admin", False) else (
            "coordinator" if getattr(current_user, "role", "") == "coordinator" else "participant"
        ),
        "joined_at": datetime.now(timezone.utc).isoformat(),
        "last_seen_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        supabase.table("meeting_attendance").upsert(
            payload, on_conflict="meeting_key,user_id"
        ).execute()
        return jsonify({"success": True}), 200
    except Exception as exc:
        # Deployments without the migration remain usable; the data migration
        # below enables this audit feature without changing access control.
        app.logger.warning("Meeting attendance audit unavailable: %s", exc)
        return jsonify({"success": False, "message": "Audit storage unavailable"}), 503


@app.route("/api/meeting/<uuid:appointment_uuid>/start", methods=["POST"])
@login_required
def start_meeting(appointment_uuid):
    try:
        response = supabase.table("appointments").select("*").eq("uuid", str(appointment_uuid)).limit(1).execute()
        appointment = (response.data or [None])[0]
        slot = None
        if not appointment:
            # Coordinators can open an unbooked/group slot directly.  That
            # page sends the slot UUID, not an appointment UUID.
            slot_response = supabase.table("appointment_slots").select("*").eq(
                "uuid", str(appointment_uuid)
            ).limit(1).execute()
            slot = (slot_response.data or [None])[0]

        if not appointment and not slot:
            return jsonify({"error": "Not found"}), 404

        is_staff = getattr(current_user, "is_admin", False) or getattr(current_user, "role", "") == "coordinator"
        if not is_staff:
            return jsonify({"error": "Unauthorized"}), 403

        if appointment:
            if not can_join_appointment(appointment) or not can_manage_coordinator_record(appointment):
                return jsonify({"error": "Unauthorized"}), 403
        elif not can_manage_coordinator_record(slot):
            return jsonify({"error": "Unauthorized"}), 403

        update_payload = {
            "actual_start_time": datetime.now(timezone.utc).isoformat(),
            "updated_at": datetime.now(timezone.utc).isoformat()
        }
        if slot:
            # A slot may have multiple booked appointment rows. Marking all
            # of them ready releases every authorized participant together.
            supabase.table("appointments").update(update_payload).eq("slot_id", slot["id"]).execute()
        elif appointment.get("meet_url"):
            supabase.table("appointments").update(update_payload).eq("meet_url", appointment["meet_url"]).execute()
        else:
            supabase.table("appointments").update(update_payload).eq("uuid", str(appointment_uuid)).execute()

        return jsonify({"success": True}), 200
    except Exception as e:
        app.logger.error(f"Failed to start meeting: {e}")
        return jsonify({"error": "Internal error"}), 500

@app.route("/appointments/<uuid:appointment_uuid>/calendar.ics")
def download_calendar(appointment_uuid):
    try:
        response = supabase.table("appointments").select("*").eq("uuid", str(appointment_uuid)).limit(1).execute()
        appointment = (response.data or [None])[0]
        if not appointment:
            # Fallback to appointment_slots for grouped meetings
            slot_res = supabase.table("appointment_slots").select("*").eq("uuid", str(appointment_uuid)).limit(1).execute()
            appointment = (slot_res.data or [None])[0]
            if not appointment:
                return "Not found", 404
            # Map slot fields to match what the function expects
            appointment["scheduled_date"] = appointment.get("slot_date")
            appointment["scheduled_time"] = appointment.get("slot_time")
            appointment["purpose"] = "Meeting Slot"
        date_str = str(appointment.get("scheduled_date") or appointment.get("appointment_date")).strip()
        time_str = str(appointment.get("scheduled_time") or appointment.get("appointment_time") or "").strip()
        dt_str = f"{date_str} {time_str}".strip()
        
        parsed_dt = None
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%d-%m-%Y %H:%M:%S", "%d-%m-%Y %H:%M"):
            try:
                parsed_dt = datetime.strptime(dt_str, fmt)
                break
            except ValueError:
                continue
                
        if not parsed_dt:
            parsed_dt = datetime.now() + timedelta(days=1)
            
        start_ics = parsed_dt.strftime("%Y%m%dT%H%M%S")
        end_ics = (parsed_dt + timedelta(minutes=30)).strftime("%Y%m%dT%H%M%S")
        now_ics = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        
        ics_content = f"BEGIN:VCALENDAR\nVERSION:2.0\nPRODID:-//Think.4U//Appointments//EN\nBEGIN:VEVENT\nUID:{appointment.get('uuid')}@think4u.org\nDTSTAMP:{now_ics}\nDTSTART:{start_ics}\nDTEND:{end_ics}\nSUMMARY:Think.4U Appointment: {appointment.get('purpose', 'Meeting')}\nDESCRIPTION:Join your secure Think.4U meeting via your dashboard.\nEND:VEVENT\nEND:VCALENDAR"
        
        response_obj = make_response(ics_content)
        response_obj.headers["Content-Disposition"] = f"attachment; filename=meeting_{appointment_uuid}.ics"
        response_obj.headers["Content-Type"] = "text/calendar"
        return response_obj
    except Exception as e:
        app.logger.error(f"Error generating ICS: {e}")
        return "Internal Error", 500


@app.route("/meeting/<uuid:appointment_uuid>/upload_recording_auto", methods=["POST"])
@login_required
def upload_recording_auto(appointment_uuid):
    # Browser capture/video uploads were removed: recordings must come from a
    # controlled server-side recorder and be attached by an administrator.
    return jsonify({"success": False, "message": "Browser video uploads are disabled."}), 410


@app.route("/meeting/slot/<uuid:slot_uuid>")
@coordinator_required
def meeting_slot_room(slot_uuid):
    try:
        response = supabase.table("appointment_slots").select("*").eq("uuid", str(slot_uuid)).limit(1).execute()
        slot = (response.data or [None])[0]
    except Exception as exc:
        app.logger.warning("Meeting slot lookup failed: %s", exc)
        slot = None

    if not slot:
        flash("Meeting slot not found.", "error")
        return redirect(url_for("coordinator_portal"))
    if not current_user.is_authenticated:
        flash("Please log in to join the meeting.", "error")
        session["next"] = request.url
        return redirect(url_for("login"))
        
    assigned_coord = slot.get("coordinator_id")
    if not current_user.is_admin:
        if not assigned_coord or str(assigned_coord) != str(current_db_user_id()):
            flash("You do not have access to this meeting slot.", "error")
            return redirect(url_for("coordinator_portal"))

    seed_text = f"slot-{slot.get('uuid')}"
    return render_jitsi_room(
        slot,
        seed_text,
        title=f"Think.4U Slot - {slot.get('slot_date')} {slot.get('slot_time')}",
        return_url=url_for("coordinator_portal"),
    )


@app.route("/fundraising")
def fundraising():
    campaigns = []
    try:
        response = supabase.table("fundraisers").select("*").eq("status", "active").order("created_at", desc=True).limit(30).execute()
        campaigns = response.data or []
    except Exception:
        try:
            response = supabase.table("fundraisers").select("*").order("created_at", desc=True).limit(30).execute()
            campaigns = response.data or []
        except Exception:
            campaigns = [
                {
                    "title": "Education Scholarship Fund",
                    "description": "Support school and college scholarships for underprivileged students.",
                    "target_amount": 500000,
                    "raised_amount": 125000,
                },
                {
                    "title": "Rural Health Access",
                    "description": "Help us run preventive health camps in remote communities.",
                    "target_amount": 350000,
                    "raised_amount": 78000,
                }
            ]

    return render_template("fundraising.html", campaigns=campaigns)


@app.route("/events")
def events_page():
    events = []
    registration_map = {}
    certificate_map = {}

    try:
        # Fix 6: Only select columns needed to check/create linked events
        programs_response = supabase.table("programs").select("id,title,description,created_at").order("created_at", desc=True).limit(50).execute()
        for program in (programs_response.data or []):
            ensure_event_for_program(program)
    except Exception as e:
        app.logger.warning(f"Program-event sync skipped: {e}")

    try:
        response = supabase.table("volunteer_events").select(
            "id,title,description,event_date,event_time,location,city,image_url,max_registrations,program_id"
        ).order("event_date").limit(50).execute()
        events = response.data or []
    except Exception:
        events = []

    # Get participant counts — Fix 6: filter to non-cancelled status and only active events
    participant_counts = {}
    active_event_ids = [e["id"] for e in events if "id" in e]
    try:
        if active_event_ids:
            participants_response = supabase.table("event_participants") \
                .select("event_id,status") \
                .in_("event_id", active_event_ids) \
                .neq("status", "cancelled") \
                .execute()
            for p in (participants_response.data or []):
                eid = p.get("event_id")
                if eid is not None:
                    eid_key = db_id(eid)
                    participant_counts[eid_key] = participant_counts.get(eid_key, 0) + 1
                    participant_counts[str(eid)] = participant_counts.get(str(eid), 0) + 1
    except Exception as e:
        app.logger.warning(f"Error fetching participant counts: {e}")

    if current_user.is_authenticated:
        try:
            registration_response = supabase.table("event_participants") \
                .select("id,event_id,status,created_at") \
                .eq("user_id", current_db_user_id()) \
                .execute()
            registrations = registration_response.data or []
            if not registrations:
                fallback_response = supabase.table("event_participants") \
                    .select("*") \
                    .eq("email", current_user.email) \
                    .execute()
                registrations = fallback_response.data or []
            for item in registrations:
                event_id = item.get("event_id")
                if event_id is not None:
                    registration_map[db_id(event_id)] = item
                    registration_map[str(event_id)] = item
        except Exception:
            registration_map = {}

        try:
            certificate_response = supabase.table("event_certificates") \
                .select("*") \
                .eq("user_id", current_db_user_id()) \
                .execute()
            for item in (certificate_response.data or []):
                event_id = item.get("event_id")
                if event_id is not None:
                    certificate_map[db_id(event_id)] = item
        except Exception:
            certificate_map = {}

    if not events and not request.args.get("all"):
        return redirect(url_for("previous_events"))

    return render_template(
        "events.html",
        events=events,
        registration_map=registration_map,
        certificate_map=certificate_map,
        participant_counts=participant_counts
    )


@app.route("/events/register/<event_id>", methods=["POST"])
@login_required
def register_for_event(event_id):
    event_id = db_id(event_id)
    conn = None
    try:
        conn = get_db_connection()
        cur = conn.cursor(cursor_factory=RealDictCursor)
        
        # 1. Lock the event row
        cur.execute("SELECT * FROM public.volunteer_events WHERE id = %s FOR UPDATE;", (event_id,))
        event_row = cur.fetchone()
        
        if not event_row:
            conn.rollback()
            flash("Event not found.", "error")
            return redirect(url_for("events_page"))

        # Past Event Check
        event_date_str = event_row.get("event_date")
        if event_date_str:
            try:
                event_dt = datetime.strptime(event_date_str, "%Y-%m-%d")
                if event_dt.date() < datetime.now().date():
                    conn.rollback()
                    flash("Cannot register for a past event.", "error")
                    return redirect(url_for("events_page"))
            except Exception:
                pass

        # 2. Check registration limit
        max_regs = event_row.get("max_registrations")
        if max_regs is not None:
            try:
                max_regs = int(max_regs)
                # Count active registrations
                cur.execute("""
                    SELECT COUNT(*) as count FROM public.event_participants 
                    WHERE event_id = %s AND status != 'cancelled';
                """, (event_id,))
                current_count = cur.fetchone()["count"]
                
                if current_count >= max_regs:
                    conn.rollback()
                    flash("This event has reached its maximum registration limit.", "error")
                    return redirect(url_for("events_page"))
            except (ValueError, TypeError):
                pass

        # 3. Check duplicate registration
        cur.execute("""
            SELECT id FROM public.event_participants 
            WHERE event_id = %s AND (user_id = %s OR email = %s) AND status != 'cancelled';
        """, (event_id, current_db_user_id(), current_user.email))
        if cur.fetchone():
            conn.rollback()
            flash("You are already registered for this event.", "info")
            return redirect(url_for("events_page"))

        # 4. Insert participant
        role = current_user.role if current_user.role in {"donor", "volunteer", "both", "admin"} else "donor"
        cur.execute("""
            INSERT INTO public.event_participants (
                event_id, user_id, name, email, role, status, created_at
            ) VALUES (%s, %s, %s, %s, %s, 'registered', %s)
            RETURNING id;
        """, (
            event_id,
            current_db_user_id(),
            clean_text(current_user.name, 120),
            current_user.email,
            role,
            datetime.now(timezone.utc).isoformat()
        ))

        # 5. Upsert certificate request
        try:
            cur.execute("""
                INSERT INTO public.event_certificates (event_id, user_id, status, created_at)
                VALUES (%s, %s, 'pending', %s)
                ON CONFLICT (event_id, user_id) DO UPDATE 
                SET status = 'pending', updated_at = %s;
            """, (
                event_id,
                current_db_user_id(),
                datetime.now(timezone.utc).isoformat(),
                datetime.now(timezone.utc).isoformat()
            ))
        except Exception as cert_error:
            app.logger.warning(f"Certificate request upsert skipped: {cert_error}")

        conn.commit()

        create_notification_for_user(
            current_user.id,
            "Event registration confirmed",
            f"You are registered for {event_row.get('title', 'the event')}. Certificate status will update after admin review."
        )
        flash("Event registration successful.", "success")
        
    except Exception as e:
        if conn:
            conn.rollback()
        app.logger.error(f"Event registration failed: {e}")
        flash("Unable to register for event right now.", "error")
    finally:
        if conn:
            conn.close()

    return redirect(url_for("events_page"))


@app.route("/certificates")
@login_required
def certificates_page():
    participation_rows = []
    certificate_rows = []
    event_map = {}
    certificate_map = {}
    rows = []

    try:
        response = supabase.table("event_participants") \
            .select("*") \
            .eq("user_id", current_db_user_id()) \
            .order("created_at", desc=True) \
            .execute()
        participation_rows = response.data or []
        if not participation_rows:
            fallback = supabase.table("event_participants") \
                .select("*") \
                .eq("email", current_user.email) \
                .order("created_at", desc=True) \
                .execute()
            participation_rows = fallback.data or []
    except Exception:
        participation_rows = []

    event_ids = sorted({
        db_id(item.get("event_id"))
        for item in participation_rows
        if item.get("event_id") is not None
    }, key=str)

    if event_ids:
        try:
            events_response = supabase.table("volunteer_events") \
                .select("*") \
                .in_("id", event_ids) \
                .execute()
            event_map = {db_id(evt["id"]): evt for evt in (events_response.data or [])}
            event_map.update({str(evt["id"]): evt for evt in (events_response.data or [])})
        except Exception:
            event_map = {}

        try:
            cert_response = supabase.table("event_certificates") \
                .select("*") \
                .eq("user_id", current_db_user_id()) \
                .in_("event_id", event_ids) \
                .execute()
            certificate_rows = cert_response.data or []
            certificate_map = {
                db_id(item["event_id"]): item
                for item in certificate_rows
                if item.get("event_id") is not None
            }
            certificate_map.update({
                str(item["event_id"]): item
                for item in certificate_rows
                if item.get("event_id") is not None
            })
        except Exception:
            certificate_rows = []
            certificate_map = {}

    for item in participation_rows:
        event_id = item.get("event_id")
        if event_id is None:
            continue
        event_id = db_id(event_id)
        event_row = event_map.get(event_id) or event_map.get(str(event_id), {})
        cert_row = certificate_map.get(event_id) or certificate_map.get(str(event_id), {})
        rows.append({
            "event_id": event_id,
            "event_title": event_row.get("title", "Event"),
            "event_date": event_row.get("event_date") or event_row.get("date"),
            "event_location": event_row.get("location"),
            "participation_status": item.get("status", "registered"),
            "registered_at": item.get("created_at"),
            "certificate_status": cert_row.get("status", "pending"),
            "certificate_url": cert_row.get("certificate_url"),
            "certificate_note": cert_row.get("review_note"),
        })

    approved_count = sum(1 for item in rows if item.get("certificate_status") == "approved")

    return render_template(
        "certificates.html",
        certificates=rows,
        approved_count=approved_count
    )


@app.route("/tax-exemption")
@login_required
def tax_exemption_page():
    return render_template("tax_exemption.html")


@app.route("/grievance", methods=["GET", "POST"])
@login_required
def grievance_feedback():
    if request.method == "POST":
        issue_type = clean_text(request.form.get("issue_type"), 40)
        subject = clean_text(request.form.get("subject"), 120)
        message = clean_text(request.form.get("message"), 2000, keep_new_lines=True)
        related_donation_id = clean_text(request.form.get("related_donation_id"), 80)

        if not issue_type or not subject or not message:
            flash("Please fill all grievance fields.", "error")
            return redirect(url_for("grievance_feedback"))

        try:
            payload = {
                "user_id": current_db_user_id(),
                "name": clean_text(current_user.name, 120),
                "email": current_user.email,
                "issue_type": issue_type,
                "subject": subject,
                "message": message,
                "status": "open",
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
            if issue_type == "donation" and related_donation_id:
                payload["related_donation_id"] = db_id(related_donation_id)
            try:
                supabase.table("grievances").insert(payload).execute()
            except Exception:
                payload.pop("related_donation_id", None)
                supabase.table("grievances").insert(payload).execute()

            create_notification_for_user(
                current_user.id,
                "Grievance submitted",
                "Your grievance/feedback has been submitted. Our team will follow up soon."
            )
            if current_user.email:
                grievance_html = f"""
                <div style='font-family: Arial, sans-serif; line-height: 1.6; color: #0f172a;'>
                    <h2 style='color:#0ea5e9;'>Thank you for your submission</h2>
                    <p>Hello {html.escape(clean_text(current_user.name, 120) or 'Supporter')},</p>
                    <p>We received your grievance/feedback successfully.</p>
                    <p>Our support team will get back to you soon.</p>
                </div>
                """
                send_email_async(
                    subject="Think.4U Support Request Received",
                    recipients=[current_user.email],
                    html=grievance_html
                )
            flash("Your grievance/feedback has been submitted.", "success")
            return redirect(url_for("grievance_feedback"))
        except Exception as e:
            app.logger.error(f"Grievance save failed: {e}")
            flash("Unable to submit grievance right now.", "error")

    items = []
    recent_donations = []
    try:
        response = supabase.table("grievances") \
            .select("*") \
            .eq("user_id", current_db_user_id()) \
            .order("created_at", desc=True) \
            .limit(20) \
            .execute()
        items = response.data or []
    except Exception:
        items = []

    recent_donations = get_recent_user_donations(current_user.id, current_user.email, limit=5)
    return render_template("grievance.html", grievances=items, recent_donations=recent_donations)


@app.route("/about")
@app.route("/about-us")
def about():
    return render_template("about.html")


# ==============================================================================
# Management Module: Governing Body, Core Team & Managing Team
# Cloudflare R2 images starting with https://media.think4u.org/...
# ==============================================================================

DEFAULT_MANAGEMENT_MEMBERS = [
    {
        "id": "seed-1",
        "category": "governing_body",
        "name": "Ms. Madurakola Malavika",
        "role": "Founder & Chairperson",
        "image_url": "https://media.think4u.org/team/malavika.jpg",
        "tags": "Founder, Chairperson, Innovation Strategist",
        "description": "Accomplished academician, startup mentor, researcher, innovation strategist, and social entrepreneur, currently serving as Head Innovations & Entrepreneurship at Vignan Group, Hyderabad. Dedicated to nurturing innovation, research, and inclusive societal welfare.",
        "sort_order": 1,
        "is_active": True,
        "social_links": {"linkedin": "", "email": "info@think4u.org"}
    },
    {
        "id": "seed-2",
        "category": "governing_body",
        "name": "Mr. Rajesh Reddy",
        "role": "Trustee",
        "image_url": "https://media.think4u.org/team/rajesh_reddy.png",
        "tags": "Trustee, Community Builder, Social Entrepreneur",
        "description": "Dedicated trustee and community builder committed to advancing educational equity, youth skill programs, and grassroots empowerment.",
        "sort_order": 2,
        "is_active": True,
        "social_links": {"linkedin": "", "email": ""}
    },
    {
        "id": "seed-3",
        "category": "core_team",
        "name": "Mr. Abdul Muqeeth",
        "role": "CEO – Chief Executive Officer",
        "image_url": "https://media.think4u.org/team/abdul_muqeeth.jpg",
        "tags": "CEO, Entrepreneurship, Brand Strategist",
        "description": "Entrepreneur, brand strategist, and community builder with proven experience across marketing, entrepreneurship, technology, business development, and student initiatives across 30+ colleges and institutions.",
        "sort_order": 1,
        "is_active": True,
        "social_links": {"linkedin": "", "email": ""}
    },
    {
        "id": "seed-4",
        "category": "core_team",
        "name": "Ms. K. Sankirthana",
        "role": "Director - Communication & Public Relations",
        "image_url": "https://media.think4u.org/team/sankirthana.jpg",
        "tags": "Public Relations, Communication, Media Strategy",
        "description": "Leading communications, media relations, and stakeholder engagement to amplify Think.4U's societal footprint.",
        "sort_order": 2,
        "is_active": True,
        "social_links": {"linkedin": "", "email": ""}
    },
    {
        "id": "seed-5",
        "category": "core_team",
        "name": "Ms. Sharmila Devi",
        "role": "Director - Communication & Public Relations",
        "image_url": "https://media.think4u.org/team/sharmila_devi.png",
        "tags": "PR, Corporate Relations, Media Outreach",
        "description": "Driving communication strategy, institutional partnerships, and public relation campaigns.",
        "sort_order": 3,
        "is_active": True,
        "social_links": {"linkedin": "", "email": ""}
    },
    {
        "id": "seed-6",
        "category": "managing_team",
        "name": "Ms. Madurakola Malavika",
        "role": "Managing Trustee",
        "image_url": "https://media.think4u.org/team/malavika.jpg",
        "tags": "Managing Trustee, Executive Leadership",
        "description": "Heading strategic governance, program formulation, and institutional development for the trust.",
        "sort_order": 1,
        "is_active": True,
        "social_links": {"linkedin": "", "email": ""}
    },
    {
        "id": "seed-7",
        "category": "managing_team",
        "name": "Mr. Abdul Muqeeth",
        "role": "Chief Executive Officer",
        "image_url": "https://media.think4u.org/team/abdul_muqeeth.jpg",
        "tags": "CEO, Operations, Strategic Execution",
        "description": "Overseeing operational delivery, strategic collaborations, and project execution across initiatives.",
        "sort_order": 2,
        "is_active": True,
        "social_links": {"linkedin": "", "email": ""}
    }
]


def get_management_members(category=None, active_only=False):
    """
    Fetch management members from Supabase management_members table.
    Falls back gracefully to CMS JSON storage or pre-seeded default records if table does not exist.
    """
    try:
        query = supabase.table("management_members").select("*")
        if category:
            query = query.eq("category", category)
        if active_only:
            query = query.eq("is_active", True)
        res = query.order("sort_order").order("created_at").execute()
        if res.data:
            return res.data
    except Exception as e:
        app.logger.warning(f"Could not load from management_members table: {e}")

    # Fallback to CMS content store
    try:
        cms_val = get_cms_content("management_members_json", "")
        if cms_val:
            items = pyjson.loads(cms_val)
            if category:
                items = [m for m in items if m.get("category") == category]
            if active_only:
                items = [m for m in items if (m.get("is_active") is True or str(m.get("is_active")).lower() == "true")]
            items.sort(key=lambda x: int(x.get("sort_order") or 100))
            return items
    except Exception as e:
        app.logger.warning(f"Could not parse CMS management_members_json: {e}")

    # Fallback to pre-seeded records for admin management panel
    if not active_only:
        items = [dict(m) for m in DEFAULT_MANAGEMENT_MEMBERS]
        if category:
            items = [m for m in items if m.get("category") == category]
        items.sort(key=lambda x: int(x.get("sort_order") or 100))
        return items

    return []


def save_management_member(member_data, member_id=None):
    """
    Save or update a management member. Handles Supabase table or CMS JSON fallback.
    """
    now_iso = datetime.now(timezone.utc).isoformat()
    member_data["updated_at"] = now_iso

    # Try saving to management_members table
    try:
        if member_id and not str(member_id).startswith("seed-"):
            clean_payload = {k: v for k, v in member_data.items() if k != "id"}
            res = supabase.table("management_members").update(clean_payload).eq("id", db_id(member_id)).execute()
            if res.data:
                return res.data[0]
        else:
            clean_payload = {k: v for k, v in member_data.items() if k != "id"}
            clean_payload["created_at"] = now_iso
            res = supabase.table("management_members").insert(clean_payload).execute()
            if res.data:
                return res.data[0]
    except Exception as e:
        app.logger.warning(f"Failed to save directly to management_members table: {e}. Saving to CMS backup.")

    # Fallback: Save to CMS JSON
    existing_items = get_management_members(active_only=False)
    if member_id:
        found = False
        for idx, it in enumerate(existing_items):
            if str(it.get("id")) == str(member_id):
                existing_items[idx] = {**it, **member_data, "id": str(member_id)}
                found = True
                break
        if not found:
            member_data["id"] = str(uuid.uuid4().hex[:8])
            existing_items.append(member_data)
    else:
        member_data["id"] = str(uuid.uuid4().hex[:8])
        existing_items.append(member_data)

    try:
        cms_json = pyjson.dumps(existing_items)
        existing_cms = supabase.table("cms_content").select("id").eq("key", "management_members_json").limit(1).execute()
        if existing_cms.data:
            supabase.table("cms_content").update({"value": cms_json, "updated_at": now_iso}).eq("id", existing_cms.data[0]["id"]).execute()
        else:
            supabase.table("cms_content").insert({"key": "management_members_json", "value": cms_json, "created_at": now_iso, "updated_at": now_iso}).execute()
        CMS_CACHE["management_members_json"] = cms_json
        CMS_CACHE_EXPIRY["management_members_json"] = int(datetime.now(timezone.utc).timestamp()) + CMS_CACHE_TTL_SECONDS
    except Exception as exc:
        app.logger.error(f"Failed to update CMS backup: {exc}")

    return member_data


def delete_management_member(member_id):
    """Delete member from table or CMS JSON fallback."""
    try:
        if not str(member_id).startswith("seed-"):
            supabase.table("management_members").delete().eq("id", db_id(member_id)).execute()
    except Exception as e:
        app.logger.warning(f"Failed to delete from management_members table: {e}")

    # Also update CMS JSON if present
    try:
        items = get_management_members(active_only=False)
        items = [it for it in items if str(it.get("id")) != str(member_id)]
        cms_json = pyjson.dumps(items)
        existing_cms = supabase.table("cms_content").select("id").eq("key", "management_members_json").limit(1).execute()
        if existing_cms.data:
            supabase.table("cms_content").update({"value": cms_json}).eq("id", existing_cms.data[0]["id"]).execute()
        CMS_CACHE["management_members_json"] = cms_json
    except Exception as exc:
        app.logger.warning(f"Failed to update CMS during delete: {exc}")


@app.route("/governingbody")
@app.route("/governing-body")
def governingbody():
    members = get_management_members(category="governing_body", active_only=True)
    return render_template("governingbody.html", members=members)


@app.route("/managingteam")
@app.route("/managing-team")
def managingteam():
    members = get_management_members(category="managing_team", active_only=True)
    return render_template("managingteam.html", members=members)


@app.route("/coreteam")
@app.route("/core-team")
def coreteam():
    members = get_management_members(category="core_team", active_only=True)
    return render_template("coreteam.html", members=members)


# ------------------------------------------------------------------------------
# Admin Management Routes (/admin/management)
# ------------------------------------------------------------------------------
@app.route("/admin/management", methods=["GET"])
@login_required
def admin_management():
    category = clean_text(request.args.get("category", ""), 40).lower()
    if category not in {"governing_body", "core_team", "managing_team"}:
        category = ""
    members = get_management_members(category=category if category else None, active_only=False)
    return render_template(
        "admin/management.html",
        members=members,
        current_category=category
    )


@app.route("/admin/management/add", methods=["POST"])
@login_required
def admin_management_add():
    category = clean_text(request.form.get("category"), 40).lower()
    name = clean_text(request.form.get("name"), 140)
    role = clean_text(request.form.get("role"), 160)
    tags = clean_text(request.form.get("tags"), 240)
    description = clean_text(request.form.get("description"), 4000, keep_new_lines=True)
    sort_order_raw = request.form.get("sort_order", "100")
    try:
        sort_order = int(sort_order_raw)
    except ValueError:
        sort_order = 100
    is_active = request.form.get("is_active") == "on"

    if category not in {"governing_body", "core_team", "managing_team"}:
        flash("Please select a valid management category.", "error")
        return redirect(url_for("admin_management"))

    if not name or not role:
        flash("Name and Role are required.", "error")
        return redirect(url_for("admin_management"))

    image_url = ""
    image_file = request.files.get("image_file")
    fetch_url = clean_text(request.form.get("fetch_image_url"), 1000)
    direct_url = clean_text(request.form.get("image_url"), 1000)

    if image_file and image_file.filename:
        try:
            image_url = upload_site_media(image_file, "image", folder="team")
        except Exception as e:
            flash(f"Image upload failed: {e}", "error")
            return redirect(url_for("admin_management"))
    elif fetch_url:
        ok, r2_fetched, err = fetch_and_store_to_r2(fetch_url, folder="team")
        if ok and r2_fetched:
            image_url = r2_fetched
        else:
            flash(f"Could not fetch image from URL: {err}", "warning")
            image_url = fetch_url
    elif direct_url:
        image_url = direct_url

    member_payload = {
        "category": category,
        "name": name,
        "role": role,
        "image_url": image_url,
        "tags": tags,
        "description": description,
        "sort_order": sort_order,
        "is_active": is_active,
        "social_links": {
            "linkedin": clean_text(request.form.get("linkedin"), 300),
            "email": clean_text(request.form.get("email"), 120),
        }
    }

    try:
        save_management_member(member_payload)
        flash(f"Member '{name}' added successfully to {category.replace('_', ' ').title()}.", "success")
    except Exception as e:
        app.logger.error(f"Error adding management member: {e}")
        flash(f"Could not save member: {e}", "error")

    return redirect(url_for("admin_management", category=category))


@app.route("/admin/management/<member_id>/edit", methods=["GET", "POST"])
@login_required
def admin_management_edit(member_id):
    members = get_management_members(active_only=False)
    member = next((m for m in members if str(m.get("id")) == str(member_id)), None)
    if not member:
        flash("Management member not found.", "error")
        return redirect(url_for("admin_management"))

    if request.method == "POST":
        category = clean_text(request.form.get("category"), 40).lower()
        name = clean_text(request.form.get("name"), 140)
        role = clean_text(request.form.get("role"), 160)
        tags = clean_text(request.form.get("tags"), 240)
        description = clean_text(request.form.get("description"), 4000, keep_new_lines=True)
        try:
            sort_order = int(request.form.get("sort_order", "100"))
        except ValueError:
            sort_order = 100
        is_active = request.form.get("is_active") == "on"

        if category not in {"governing_body", "core_team", "managing_team"}:
            category = member.get("category", "governing_body")

        image_url = member.get("image_url", "")
        image_file = request.files.get("image_file")
        fetch_url = clean_text(request.form.get("fetch_image_url"), 1000)
        direct_url = clean_text(request.form.get("image_url"), 1000)

        if image_file and image_file.filename:
            try:
                image_url = upload_site_media(image_file, "image", folder="team")
            except Exception as e:
                flash(f"Image upload failed: {e}", "error")
        elif fetch_url:
            ok, r2_fetched, err = fetch_and_store_to_r2(fetch_url, folder="team")
            if ok and r2_fetched:
                image_url = r2_fetched
            else:
                flash(f"Could not fetch image: {err}", "warning")
        elif direct_url:
            image_url = direct_url

        updated_payload = {
            "category": category,
            "name": name or member.get("name"),
            "role": role or member.get("role"),
            "image_url": image_url,
            "tags": tags,
            "description": description,
            "sort_order": sort_order,
            "is_active": is_active,
            "social_links": {
                "linkedin": clean_text(request.form.get("linkedin"), 300),
                "email": clean_text(request.form.get("email"), 120),
            }
        }

        try:
            save_management_member(updated_payload, member_id=member_id)
            flash(f"Member '{name}' updated successfully.", "success")
            return redirect(url_for("admin_management", category=category))
        except Exception as e:
            app.logger.error(f"Error updating member: {e}")
            flash(f"Update failed: {e}", "error")

    return render_template("admin/management_edit.html", member=member)


@app.route("/admin/management/<member_id>/delete", methods=["POST"])
@login_required
def admin_management_delete(member_id):
    try:
        delete_management_member(member_id)
        flash("Management member deleted.", "success")
    except Exception as e:
        app.logger.error(f"Error deleting member: {e}")
        flash(f"Delete failed: {e}", "error")
    return redirect(url_for("admin_management"))


@app.route("/admin/management/<member_id>/toggle", methods=["POST"])
@login_required
def admin_management_toggle(member_id):
    try:
        members = get_management_members(active_only=False)
        member = next((m for m in members if str(m.get("id")) == str(member_id)), None)
        if member:
            new_status = not bool(member.get("is_active", True))
            save_management_member({"is_active": new_status}, member_id=member_id)
            status_text = "published" if new_status else "hidden"
            flash(f"Member visibility updated to {status_text}.", "success")
    except Exception as e:
        app.logger.error(f"Error toggling member status: {e}")
        flash("Failed to update status.", "error")
    return redirect(url_for("admin_management"))


@app.route("/policy-terms")
@app.route("/legal")
def policy_terms():
    return render_template("legal/legal_hub.html", active_policy="hub")


@app.route("/terms")
@app.route("/terms-of-service")
def terms_of_service():
    return render_template("legal/terms_of_service.html", active_policy="terms")


@app.route("/privacy")
@app.route("/privacy-policy")
def privacy_policy():
    return render_template("legal/privacy_policy.html", active_policy="privacy")


@app.route("/refund-policy")
@app.route("/donation-refund-policy")
@app.route("/donation-cancellation-refund-policy")
def refund_policy():
    return render_template("legal/refund_policy.html", active_policy="refund")


@app.route("/tax-notice")
@app.route("/80g-tax-notice")
@app.route("/80g-notice")
def tax_notice():
    return render_template("legal/tax_notice.html", active_policy="tax")


@app.route("/fcra-notice")
@app.route("/india-fcra-notice")
@app.route("/india-only-notice")
def fcra_notice():
    return render_template("legal/fcra_notice.html", active_policy="fcra")


@app.route("/disclaimer")
@app.route("/website-disclaimer")
def disclaimer():
    return render_template("legal/disclaimer.html", active_policy="disclaimer")


@app.route("/grievance-policy")
@app.route("/grievance-redressal")
def grievance_policy():
    return render_template("legal/grievance_policy.html", active_policy="grievance")


@app.route("/cookie-policy")
@app.route("/cookies")
def cookie_policy():
    return render_template("legal/cookie_policy.html", active_policy="cookie")


@app.route("/security-policy")
@app.route("/security-disclosure")
@app.route("/security-vulnerability-disclosure")
@app.route("/bug-bounty-policy")
def security_policy():
    return render_template("legal/security_policy.html", active_policy="security")


@app.route("/governance-policies")
@app.route("/compliance-policies")
@app.route("/legal-compliance-policies")
def governance_policies():
    return render_template("legal/governance_policies.html", active_policy="governance")



@app.route("/contact", methods=["GET", "POST"])
def contact():
    if request.method == "POST":
        turnstile_token = get_turnstile_token()
        if not verify_turnstile(turnstile_token, get_client_ip()):
            flash("Security verification failed. Please try again.", "error")
            return redirect(url_for("contact"))

        name = clean_text(request.form.get("name"), 120)
        email = normalize_email(request.form.get("email"))
        phone = normalize_phone(request.form.get("phone"))
        subject = clean_text(request.form.get("subject"), 160)
        message = clean_text(request.form.get("message"), 2000, keep_new_lines=True)

        if not name or not email or not subject or not message:
            flash("Name, valid email, subject, and message are required.", "error")
            return redirect(url_for("contact"))

        try:
            supabase.table("contact_messages").insert({
                "user_id": current_db_user_id() if current_user.is_authenticated else None,
                "name": name,
                "email": email,
                "phone": phone,
                "subject": subject,
                "message": message,
                "status": "open",
                "created_at": datetime.now(timezone.utc).isoformat(),
            }).execute()

            admin_email = get_cms_content("contact_email", app.config.get("MAIL_USERNAME") or "")
            if admin_email:
                send_email_async(
                    subject=f"Think.4U Contact: {subject}",
                    recipients=[admin_email],
                    html=f"""
                    <div style="font-family: Arial, sans-serif; line-height: 1.6; color: #0f172a;">
                        <h2 style="color:#7c2d12;">New Contact Message</h2>
                        <p><strong>Name:</strong> {html.escape(name)}</p>
                        <p><strong>Email:</strong> {html.escape(email)}</p>
                        <p><strong>Phone:</strong> {html.escape(phone or '-')}</p>
                        <p><strong>Subject:</strong> {html.escape(subject)}</p>
                        <p>{html.escape(message).replace(chr(10), '<br>')}</p>
                    </div>
                    """
                )
            flash("Thanks. Your message has been submitted.", "success")
            return redirect(url_for("contact"))
        except Exception as e:
            app.logger.error(f"Contact message save failed: {e}")
            flash("Unable to submit contact message right now.", "error")

    return render_template("contact.html")


@app.route("/api/cookie-consent", methods=["POST"])
def cookie_consent():
    payload = request.get_json(silent=True) or {}
    anon_id = session.get("anon_session_id")
    if not anon_id:
        anon_id = uuid.uuid4().hex
        session["anon_session_id"] = anon_id

    ip_hash = hmac.new(
        app.secret_key.encode("utf-8"),
        get_client_ip().encode("utf-8"),
        hashlib.sha256
    ).hexdigest()
    try:
        supabase.table("cookie_consents").insert({
            "user_id": current_db_user_id() if current_user.is_authenticated else None,
            "anon_session_id": anon_id,
            "accepted": bool(payload.get("accepted", True)),
            "policy_version": clean_text(payload.get("policy_version") or APP_VERSION, 40),
            "ip_hash": ip_hash,
            "user_agent": clean_text(request.headers.get("User-Agent"), 500),
            "created_at": datetime.now(timezone.utc).isoformat(),
        }).execute()
    except Exception as e:
        app.logger.warning(f"Cookie consent DB store skipped: {e}")
    return jsonify({"ok": True})


@app.route("/error-help")
def error_help():
    return render_template("error_help.html")


def _render_error(status_code, title, message):
    if request.path.startswith("/api/") or request.is_json:
        return jsonify({
            "status": status_code,
            "error": title,
            "message": message,
        }), status_code
    return render_template(
        "errors/error_page.html",
        status_code=status_code,
        error_title=title,
        error_message=message,
    ), status_code


@app.errorhandler(403)
def handle_403(_error):
    return _render_error(403, "Access denied", "You do not have permission to access this page.")


@app.errorhandler(400)
def handle_400(_error):
    return _render_error(400, "Bad request", "The request could not be understood. Please try again.")


@app.errorhandler(413)
def handle_413(_error):
    max_mb = app.config.get("MAX_CONTENT_LENGTH", 0) // (1024 * 1024)
    message = f"The uploaded file is too large. Maximum upload size is {max_mb} MB."
    if request.path.startswith("/admin/media"):
        flash(message, "error")
        return redirect(url_for("admin_media"))
    return _render_error(413, "Upload too large", message)


@app.errorhandler(404)
def handle_404(_error):
    return _render_error(404, "Page not found", "The page you requested does not exist or may have been moved.")


@app.errorhandler(405)
def handle_405(_error):
    return _render_error(405, "Method not allowed", "This action is not allowed for the requested page.")


@app.errorhandler(429)
def handle_429(_error):
    return _render_error(429, "Too many requests", "You are sending requests too quickly. Please wait and try again.")


@app.errorhandler(500)
def handle_500(error):
    app.logger.error(f"Server error: {error}", exc_info=True)
    return _render_error(500, "Server error", "Something went wrong on our side. Please try again shortly.")


@app.errorhandler(Exception)
def handle_unexpected_error(error):
    if isinstance(error, HTTPException):
        return error
    app.logger.error(f"Unhandled exception: {error}", exc_info=True)
    return _render_error(500, "Unexpected error", "An unexpected error occurred. Please try again.")


# ===================================
# ADMIN ROUTES
# ===================================
@app.route("/api/analytics")
@login_required
def api_analytics():
    """API endpoint for analytics"""
    try:
        # Get total donations
        donations_response = supabase.table('donations') \
            .select("amount", count='exact') \
            .eq('status', 'paid') \
            .execute()
        
        total_donations = sum(d['amount'] for d in donations_response.data) / 100 if donations_response.data else 0
        
        # Get counts — Fix 6: use 'id' instead of '*' so full row payloads are not downloaded
        volunteers_response = supabase.table('volunteers').select("id", count='exact').execute()
        programs_response = supabase.table('programs').select("id", count='exact').eq('status', 'active').execute()
        try:
            grievances_response = supabase.table('grievances').select("id", count='exact').in_('status', ['open', 'in_progress']).execute()
        except Exception:
            grievances_response = supabase.table('grievances').select("id", count='exact').execute()
        try:
            fundraising_response = supabase.table('fundraisers').select("id", count='exact').eq('status', 'active').execute()
        except Exception:
            fundraising_response = supabase.table('fundraisers').select("id", count='exact').execute()
        
        return jsonify({
            'total_donations': total_donations,
            'donation_count': donations_response.count or 0,
            'volunteer_count': volunteers_response.count or 0,
            'program_count': programs_response.count or 0,
            'open_grievance_count': grievances_response.count or 0,
            'active_fundraising_count': fundraising_response.count or 0,
        })
    except Exception as e:
        app.logger.error(f"Analytics error: {e}")
        return jsonify({'error': str(e)}), 500
    
@app.route("/api/chart-donations")
@login_required
def chart_donations():
    """Get donation data for chart — only queries the last 7 days of paid donations."""
    try:
        from datetime import datetime, timedelta, timezone
        
        # Get donations from last 7 days
        today = datetime.now(timezone.utc)
        days = []
        labels = []
        data = []
        
        for i in range(6, -1, -1):
            day = (today - timedelta(days=i)).date()
            days.append(day)
            labels.append(day.strftime('%a'))  # Mon, Tue, etc.
        
        # Fix 4: Query only the last 7 days of paid donations, limited to 500 rows,
        # instead of downloading every paid donation since inception on every chart render.
        cutoff_iso = (today - timedelta(days=7)).replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
        response = supabase.table('donations') \
            .select("amount, created_at") \
            .eq('status', 'paid') \
            .gte('created_at', cutoff_iso) \
            .limit(500) \
            .execute()
        
        # Group by day
        day_totals = {day: 0 for day in days}
        
        for donation in response.data:
            created_date = datetime.fromisoformat(donation['created_at'].replace('Z', '+00:00')).date()
            if created_date in day_totals:
                day_totals[created_date] += donation['amount'] / 100  # Convert to rupees
        
        # Convert to list for chart
        data = [day_totals[day] for day in days]
        
        return jsonify({
            "labels": labels,
            "data": data
        })
    except Exception as e:
        app.logger.error(f"Chart donations error: {e}")
        # Return empty data instead of error
        return jsonify({
            "labels": ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'],
            "data": [0, 0, 0, 0, 0, 0, 0]
        })


@app.route("/api/chart-volunteers")
@login_required
def chart_volunteers():
    """Get volunteer status data for chart"""
    try:
        # Get volunteer counts by status
        response = supabase.table('volunteers').select("status").execute()
        
        statuses = {
            'approved': 0,
            'pending': 0,
            'rejected': 0
        }
        
        for volunteer in response.data:
            status = volunteer.get('status', 'pending').lower()
            if status in statuses:
                statuses[status] += 1
        
        return jsonify({
            "labels": ['Approved', 'Pending', 'Rejected'],
            "data": [statuses['approved'], statuses['pending'], statuses['rejected']]
        })
    except Exception as e:
        app.logger.error(f"Chart volunteers error: {e}")
        return jsonify({
            "labels": ['Approved', 'Pending', 'Rejected'],
            "data": [0, 0, 0]
        })


@app.route("/admin/media", methods=["GET", "POST"])
@login_required
def admin_media():
    if request.method == "POST":
        media_type = clean_text(request.form.get("media_type"), 20).lower()
        placement = clean_text(request.form.get("placement"), 40).lower()
        title = clean_text(request.form.get("title"), 160)
        media_url = normalize_url(request.form.get("media_url"))
        media_file = request.files.get("media_file")
        is_published = request.form.get("is_published") == "on"
        try:
            sort_order = int(request.form.get("sort_order", "100"))
        except ValueError:
            sort_order = 100

        if media_type not in {"image", "video"}:
            flash("Choose image or video media type.", "error")
            return redirect(url_for("admin_media"))
        if placement not in {"home_hero", "home_gallery", "home_video"}:
            flash("Choose a valid home placement.", "error")
            return redirect(url_for("admin_media"))

        try:
            final_url = ""
            if media_file and media_file.filename:
                final_url = upload_site_media(media_file, media_type, folder=placement)
            elif media_url:
                if is_r2_configured() and not is_r2_media_url(media_url):
                    ok, r2_url, _ = fetch_and_store_to_r2(media_url, folder=placement)
                    final_url = r2_url if (ok and r2_url) else media_url
                else:
                    final_url = media_url

            if not final_url:
                flash("Upload a file or enter a valid media URL to fetch/save.", "error")
                return redirect(url_for("admin_media"))

            supabase.table("media_assets").insert({
                "media_type": media_type,
                "placement": placement,
                "title": title or placement.replace("_", " ").title(),
                "url": final_url,
                "uuid": str(uuid.uuid4()),
                "is_published": is_published,
                "sort_order": sort_order,
                "created_by_user_id": current_db_user_id(),
                "created_at": datetime.now(timezone.utc).isoformat(),
            }).execute()
            flash("Media asset saved.", "success")
        except Exception as e:
            app.logger.error(f"Media save failed: {e}")
        return redirect(url_for("admin_media"))

    try:
        res = supabase.table("media_assets").select("*").order("created_at", desc=True).limit(200).execute()
        media_items = attach_media_display_urls(res.data or [])
    except Exception as e:
        app.logger.warning(f"Error fetching media assets: {e}")
        media_items = []

    return render_template(
        "admin/media.html",
        media_items=media_items,
        max_image_upload_mb=int(os.getenv("MAX_IMAGE_UPLOAD_MB", "15")),
        max_video_upload_mb=int(os.getenv("MAX_VIDEO_UPLOAD_MB", "150")),
    )


@app.route("/admin/media/fetch-url", methods=["POST"])
@login_required
def admin_media_fetch_url():
    """Admin option to fetch remote image or video from an external link and store in Cloudflare R2."""
    data = request.get_json(silent=True) or request.form or {}
    url = clean_text(data.get("url"), 1000)
    folder = clean_text(data.get("folder") or "home", 50)
    media_type = clean_text(data.get("media_type") or "image", 20).lower()
    placement = clean_text(data.get("placement") or "home_gallery", 40)
    title = clean_text(data.get("title") or "", 160)
    save_to_assets = data.get("save_to_assets") in {True, "true", "on", "1"}

    if not url:
        if request.is_json:
            return jsonify({"ok": False, "error": "URL is required"}), 400
        flash("URL is required to fetch media.", "error")
        return redirect(url_for("admin_media"))

    ok, r2_url, err = fetch_and_store_to_r2(url, folder=folder)
    if not ok:
        if request.is_json:
            return jsonify({"ok": False, "error": err}), 400
        flash(f"Failed to fetch media from URL: {err}", "error")
        return redirect(url_for("admin_media"))

    asset_uuid = str(uuid.uuid4())
    if save_to_assets:
        try:
            supabase.table("media_assets").insert({
                "media_type": media_type,
                "placement": placement,
                "title": title or placement.replace("_", " ").title(),
                "url": r2_url,
                "uuid": asset_uuid,
                "is_published": True,
                "sort_order": 100,
                "created_by_user_id": current_db_user_id(),
                "created_at": datetime.now(timezone.utc).isoformat(),
            }).execute()
        except Exception as e:
            app.logger.warning(f"Could not auto-insert into media_assets: {e}")

    # Return the proxy URL, not the raw R2 URL
    proxy_url = url_for("media_proxy", media_uuid=asset_uuid, _external=True)

    if request.is_json:
        return jsonify({
            "ok": True,
            "url": proxy_url,
            "r2_url": r2_url,  # Admin-only: show R2 URL in admin panel for reference
            "uuid": asset_uuid,
            "message": f"Successfully fetched and stored. Public proxy link: {proxy_url}"
        }), 200

    flash(f"Media fetched successfully! Proxy link: {proxy_url}", "success")
    return redirect(url_for("admin_media"))


@app.route("/admin/media/<media_id>/toggle", methods=["POST"])
@login_required
def admin_media_toggle(media_id):
    media_id = db_id(media_id)
    is_published = request.form.get("is_published") == "on"
    try:
        supabase.table("media_assets").update({
            "is_published": is_published,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }).eq("id", media_id).execute()
        flash("Media visibility updated.", "success")
    except Exception as e:
        app.logger.error(f"Media toggle failed: {e}")
        flash("Unable to update media visibility.", "error")
    return redirect(url_for("admin_media"))


@app.route("/admin/media/<media_id>/delete", methods=["POST"])
@login_required
def admin_media_delete(media_id):
    media_id = db_id(media_id)
    try:
        res = supabase.table("media_assets").select("storage_path").eq("id", media_id).execute()
        if res.data:
            storage_path = res.data[0].get("storage_path")
            if storage_path:
                try:
                    supabase.storage.from_("site_media").remove([storage_path])
                except Exception as e:
                    app.logger.warning(f"Could not remove from storage: {e}")
        
        supabase.table("media_assets").delete().eq("id", media_id).execute()
        flash("Media deleted successfully.", "success")
    except Exception as e:
        app.logger.error(f"Media delete failed: {e}")
        flash("Unable to delete media.", "error")
    return redirect(url_for("admin_media"))


@app.route("/admin/events", methods=["GET", "POST"])
@login_required
def admin_events():
    if request.method == "POST":
        title = clean_text(request.form.get("title"), 200)
        description = clean_text(request.form.get("description"), 2000, keep_new_lines=True)
        event_date = clean_text(request.form.get("event_date"), 20)
        location = clean_text(request.form.get("location"), 220)
        max_regs = request.form.get("max_registrations")

        if not title or not event_date:
            flash("Event title and date are required.", "error")
            return redirect(url_for("admin_events"))

        try:
            payload = {
                "title": title,
                "description": description,
                "event_date": event_date,
                "location": location,
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
            if max_regs and max_regs.strip():
                try:
                    payload["max_registrations"] = int(max_regs)
                except ValueError:
                    pass
            supabase.table("volunteer_events").insert(payload).execute()
            flash("Event created.", "success")
        except Exception as e:
            app.logger.error(f"Event create failed: {e}")
            flash("Unable to create event.", "error")
        return redirect(url_for("admin_events"))

    events = []
    participant_counts = {}
    try:
        response = supabase.table("volunteer_events").select("*").order("event_date", desc=True).limit(200).execute()
        events = response.data or []
        
        participants_response = supabase.table("event_participants").select("event_id,status").execute()
        for p in (participants_response.data or []):
            eid = p.get("event_id")
            if eid is not None and p.get("status") != "cancelled":
                eid_key = db_id(eid)
                participant_counts[eid_key] = participant_counts.get(eid_key, 0) + 1
                participant_counts[str(eid)] = participant_counts.get(str(eid), 0) + 1
    except Exception as e:
        app.logger.warning(f"Admin events load failed: {e}")
    return render_template("admin/events.html", events=events, participant_counts=participant_counts)


@app.route("/admin/notifications", methods=["GET", "POST"])
@login_required
def admin_notifications():
    if request.method == "POST":
        action = request.form.get("action", "notification")
        if action == "maintenance":
            force_start = request.form.get("force_start") == "true"
            extend_minutes = request.form.get("extend_minutes", "").strip()
            enabled = (request.form.get("maintenance_enabled") == "on" or force_start) and request.form.get("force_end") != "true"
            start_value = clean_text(request.form.get("maintenance_start"), 40)
            end_value = clean_text(request.form.get("maintenance_end"), 40)
            message = clean_text(request.form.get("maintenance_message"), 500, keep_new_lines=True)
            status_text = clean_text(request.form.get("maintenance_status"), 120) or CMS_DEFAULTS["maintenance_status"]
            components_text = clean_text(request.form.get("maintenance_components"), 1600, keep_new_lines=True) or CMS_DEFAULTS["maintenance_components"]
            if enabled:
                try:
                    start_dt = meeting_now_naive() if force_start else datetime.fromisoformat(start_value)
                    end_dt = datetime.fromisoformat(end_value) if end_value else start_dt + timedelta(hours=1)
                except ValueError:
                    flash("Enter valid maintenance start and end date/time values.", "error")
                    return redirect(url_for("admin_notifications"))
                if force_start and end_dt <= start_dt:
                    end_dt = start_dt + timedelta(hours=1)
                if end_dt <= start_dt:
                    flash("Maintenance end must be after the start.", "error")
                    return redirect(url_for("admin_notifications"))
                if extend_minutes:
                    try:
                        extension = int(extend_minutes)
                    except ValueError:
                        flash("Extension must be a whole number of minutes.", "error")
                        return redirect(url_for("admin_notifications"))
                    if not 1 <= extension <= 1440:
                        flash("Extension must be between 1 and 1440 minutes.", "error")
                        return redirect(url_for("admin_notifications"))
                    end_dt += timedelta(minutes=extension)
                start_value = start_dt.isoformat(timespec="minutes")
                end_value = end_dt.isoformat(timespec="minutes")
            try:
                upsert_cms_value("maintenance_enabled", "true" if enabled else "false")
                upsert_cms_value("maintenance_start", start_value if enabled else "")
                upsert_cms_value("maintenance_end", end_value if enabled else "")
                upsert_cms_value("maintenance_message", message or CMS_DEFAULTS["maintenance_message"])
                upsert_cms_value("maintenance_status", status_text)
                upsert_cms_value("maintenance_components", components_text)
                # Bust the maintenance cache so the new state is visible immediately.
                _maintenance_cache_until = 0.0
                if enabled and request.form.get("send_maintenance_email") == "on":
                    users = supabase.table("users").select("id,email,name").eq("is_admin", False).limit(500).execute().data or []
                    start_label = start_dt.strftime("%d %B %Y — %I:%M %p IST")
                    end_label = end_dt.strftime("%d %B %Y — %I:%M %p IST")
                    duration_label = f"Approximately {max(1, round((end_dt - start_dt).total_seconds() / 3600, 1)):g} hour(s)"
                    email_failures = 0
                    for user_row in users:
                        create_notification_for_user(user_row["id"], "Scheduled maintenance", message or CMS_DEFAULTS["maintenance_message"])
                        if user_row.get("email"):
                            body = render_template("emails/maintenance_email.html", recipient_name=user_row.get("name") or "there", message=message or CMS_DEFAULTS["maintenance_message"], start_label=start_label, end_label=end_label, duration_label=duration_label)
                            delivered = send_email_async("Think.4U scheduled maintenance", [user_row["email"]], build_branded_email("Scheduled maintenance in progress", body))
                            if isinstance(delivered, tuple) and not delivered[0]:
                                email_failures += 1
                detail = f" {email_failures} email(s) failed; use Email delivery test and server logs." if enabled and request.form.get("send_maintenance_email") == "on" and email_failures else ""
                action_label = "Maintenance extended." if enabled and extend_minutes else ("Maintenance schedule saved." if enabled else "Maintenance ended. User access has been restored.")
                flash(action_label + detail, "warning" if detail else "success")
            except Exception as exc:
                app.logger.error("Maintenance schedule failed: %s", exc)
                flash("Unable to save the maintenance schedule.", "error")
            return redirect(url_for("admin_notifications"))

        if action == "service_restored":
            try:
                upsert_cms_value("maintenance_enabled", "false")
                # Bust the maintenance cache so access is restored immediately.
                _maintenance_cache_until = 0.0
                users = supabase.table("users").select("id,email,name").eq("is_admin", False).limit(500).execute().data or []
                email_failures = 0
                for user_row in users:
                    create_notification_for_user(user_row["id"], "Service restored", "Scheduled maintenance has been completed. Think.4U is available again.")
                    if user_row.get("email"):
                        body = render_template("emails/service_restored_email.html", recipient_name=user_row.get("name") or "there", restoration_time=meeting_now_naive().strftime("%d %B %Y — %I:%M %p IST"))
                        delivered = send_email_async("Think.4U services restored", [user_row["email"]], build_branded_email("Service restoration", body))
                        if isinstance(delivered, tuple) and not delivered[0]:
                            email_failures += 1
                detail = f" {email_failures} email(s) failed; use Email delivery test and server logs." if email_failures else ""
                flash(f"Access restored and notification sent to {len(users)} user(s)." + detail, "warning" if detail else "success")
            except Exception as exc:
                app.logger.error("Service restoration notice failed: %s", exc)
                flash("Access was restored, but one or more notices could not be sent.", "warning")
            return redirect(url_for("admin_notifications"))

        if action == "test_email":
            recipient = normalize_email(request.form.get("test_email")) or normalize_email(current_user.email)
            body = "<p>This confirms that Think.4U can deliver authenticated transactional email from the current mail configuration.</p>"
            ok, error = send_email_sync("Think.4U email delivery test", [recipient], build_branded_email("Email delivery test", body))
            flash("Test email sent." if ok else "Test email failed. Check the server mail log.", "success" if ok else "error")
            if error:
                app.logger.warning("Admin mail test failed: %s", error)
            return redirect(url_for("admin_notifications"))

        target = clean_text(request.form.get("target"), 40)
        email = normalize_email(request.form.get("email"))
        title = clean_text(request.form.get("title"), 120)
        body = clean_text(request.form.get("body"), 500, keep_new_lines=True)
        send_mail = request.form.get("send_mail") == "on"

        if target not in {"all", "email"} or not title or not body:
            flash("Choose target and enter notification title/body.", "error")
            return redirect(url_for("admin_notifications"))
        if target == "email" and not email:
            flash("Enter a valid recipient email.", "error")
            return redirect(url_for("admin_notifications"))

        try:
            if target == "all":
                users_response = supabase.table("users").select("id,email,name").eq("is_admin", False).limit(500).execute()
                recipients = users_response.data or []
            else:
                user_response = supabase.table("users").select("id,email,name").eq("email", email).limit(1).execute()
                recipients = user_response.data or []

            email_failures = 0
            for user_row in recipients:
                create_notification_for_user(user_row["id"], title, body)
                if send_mail and user_row.get("email"):
                    message_body = render_template("emails/announcement_email.html", recipient_name=user_row.get("name") or "there", message=body, action_url=get_public_site_url())
                    delivered = send_email_async(
                        subject=f"Think.4U: {title}",
                        recipients=[user_row["email"]],
                        html=build_branded_email(title, message_body)
                    )
                    if isinstance(delivered, tuple) and not delivered[0]:
                        email_failures += 1

            detail = f" {email_failures} email(s) failed; use Email delivery test and server logs." if email_failures else ""
            flash(f"Notification sent to {len(recipients)} user(s)." + detail, "warning" if detail else "success")
        except Exception as e:
            app.logger.error(f"Admin notification failed: {e}")
            flash("Unable to send notification.", "error")
        return redirect(url_for("admin_notifications"))

    recent_notifications = []
    users = []
    try:
        recent_response = supabase.table("notifications").select("*").order("created_at", desc=True).limit(50).execute()
        recent_notifications = recent_response.data or []
        users_response = supabase.table("users").select("id,email,name").eq("is_admin", False).order("created_at", desc=True).limit(200).execute()
        users = users_response.data or []
    except Exception as e:
        app.logger.warning(f"Admin notification page load failed: {e}")
    live_maintenance = get_maintenance_settings_live()
    maintenance_settings = {
        "enabled": live_maintenance["maintenance_enabled"].lower() == "true",
        "start": live_maintenance["maintenance_start"],
        "end": live_maintenance["maintenance_end"],
        "message": live_maintenance["maintenance_message"],
        "status": live_maintenance["maintenance_status"],
        "components": live_maintenance["maintenance_components"],
    }
    return render_template("admin/notifications.html", recent_notifications=recent_notifications, users=users, maintenance_settings=maintenance_settings, deployment_version=APP_VERSION, release_version=APP_RELEASE_VERSION)


@app.route("/admin/coordinators", methods=["GET", "POST"])
@login_required
def admin_coordinators():
    if request.method == "POST":
        name = clean_text(request.form.get("name"), 120)
        email = normalize_email(request.form.get("email"))
        password = request.form.get("password") or generated_password()
        auto_generated = not request.form.get("password")

        if not name or not email:
            flash("Coordinator name and email are required.", "error")
            return redirect(url_for("admin_coordinators"))
        password_ok, password_error = validate_password_strength(password)
        if not password_ok:
            flash(password_error, "error")
            return redirect(url_for("admin_coordinators"))

        try:
            existing = supabase.table("users").select("id").eq("email", email).limit(1).execute()
            existing_row = (existing.data or [None])[0]
            payload = {
                "name": name,
                "email": email,
                "password_hash": generate_password_hash(password),
                "is_admin": False,
                "role": "coordinator",
                "email_verified": True,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
            if existing_row:
                supabase.table("users").update(payload).eq("id", existing_row["id"]).execute()
                flash("Coordinator account updated.", "success")
            else:
                payload["created_at"] = datetime.now(timezone.utc).isoformat()
                supabase.table("users").insert(payload).execute()
                flash("Coordinator account created.", "success")
            if auto_generated:
                send_generated_password_email(email, name, password)
        except Exception as e:
            app.logger.error(f"Coordinator create failed: {e}")
            flash("Unable to create coordinator. Make sure SQL role check allows coordinator.", "error")
        return redirect(url_for("admin_coordinators"))

    coordinators = []
    recent_meetings = []
    slots = []
    try:
        coordinators_response = supabase.table("users").select("id,email,name,created_at").eq("role", "coordinator").order("created_at", desc=True).execute()
        coordinators = coordinators_response.data or []
    except Exception:
        coordinators = []
    try:
        meetings_response = supabase.table("appointments").select("*").order("created_at", desc=True).limit(20).execute()
        recent_meetings = meetings_response.data or []
    except Exception:
        recent_meetings = []
    try:
        slots_response = supabase.table("appointment_slots").select("*").order("slot_date", desc=True).limit(30).execute()
        slots = slots_response.data or []
    except Exception:
        slots = []
    return render_template("admin/coordinators.html", coordinators=coordinators, recent_meetings=recent_meetings, slots=slots)


def do_reschedule_past_meetings(coordinator_id):
    today_str = datetime.now(timezone.utc).date().isoformat()
    try:
        # Fix 7: Filter server-side by coordinator_id and date instead of a full-table scan.
        # Exclude completed and cancelled rows in the DB query, and limit to 100 rows.
        response = supabase.table("appointments") \
            .select("id,appointment_date,appointment_time,scheduled_date,scheduled_time,coordinator_id,status,purpose,user_id,email,name") \
            .eq("coordinator_id", coordinator_id) \
            .neq("status", "completed") \
            .neq("status", "cancelled") \
            .limit(100) \
            .execute()
        appointments_list = response.data or []
    except Exception as e:
        app.logger.error(f"Failed to fetch appointments for rescheduling: {e}")
        return 0
        
    try:
        coord_res = supabase.table("users").select("global_meeting_settings").eq("id", coordinator_id).execute()
        g_settings = (coord_res.data or [{}])[0].get("global_meeting_settings") or {}
    except Exception:
        g_settings = {}
    g_settings = ensure_meeting_settings_defaults(g_settings)
    
    reschedule_time = g_settings.get("reschedule_default_time", "10:00")
    holidays = set(g_settings.get("holidays") or [])
    rescheduled_count = 0

    # Fix 7: Calculate the target next date once and fetch available slots in a single batch
    # instead of issuing a separate Supabase query per appointment (which was an N+1 pattern).
    next_date = datetime.now(timezone.utc).date() + timedelta(days=1)
    while next_date.weekday() == 6 or next_date.isoformat() in holidays:
        next_date += timedelta(days=1)
    next_date_str = next_date.isoformat()

    slot_time = None
    slot_id = None
    slot_registration_limit = 1
    try:
        slots_res = supabase.table("appointment_slots") \
            .select("id,slot_time,registration_limit") \
            .eq("coordinator_id", coordinator_id) \
            .eq("slot_date", next_date_str) \
            .eq("status", "available") \
            .limit(1) \
            .execute()
        avail_slots = slots_res.data or []
        if avail_slots:
            slot_time = avail_slots[0].get("slot_time")
            slot_id = avail_slots[0].get("id")
            slot_registration_limit = avail_slots[0].get("registration_limit") or 1
    except Exception as e:
        app.logger.warning(f"Failed to query slot for reschedule: {e}")

    new_time = slot_time or reschedule_time
    
    for appt in appointments_list:
        status = appt.get("status")
        if status in ("completed", "cancelled"):
            continue
            
        appt_date = appt.get("scheduled_date") or appt.get("appointment_date")
        if not appt_date or appt_date >= today_str:
            continue
            
        appt_coord_id = appt.get("coordinator_id")
        if appt_coord_id and str(appt_coord_id) != str(coordinator_id):
            continue
        
        update_payload = {
            "appointment_date": next_date_str,
            "appointment_time": new_time,
            "scheduled_date": next_date_str,
            "scheduled_time": new_time,
            "status": "scheduled",
            "updated_at": datetime.now(timezone.utc).isoformat()
        }
        if slot_id:
            update_payload["slot_id"] = slot_id
            
        try:
            supabase.table("appointments").update(update_payload).eq("id", appt["id"]).execute()
            
            if slot_id:
                active_res = supabase.table("appointments").select("id").eq("slot_id", slot_id).neq("status", "cancelled").neq("status", "completed").execute()
                active_count = len(active_res.data or [])
                limit = slot_registration_limit
                if active_count >= limit:
                    supabase.table("appointment_slots").update({
                        "status": "booked",
                        "updated_at": datetime.now(timezone.utc).isoformat()
                    }).eq("id", slot_id).execute()
            
            user_id = appt.get("user_id")
            if user_id:
                create_notification_for_user(
                    user_id,
                    "Meeting Rescheduled",
                    f"Your meeting '{appt.get('purpose')}' has been rescheduled to {next_date_str} at {new_time}."
                )
            
            send_meeting_update_email(
                appt.get("email"), 
                appt.get("name"), 
                {**appt, **update_payload}, 
                "Think.4U meeting rescheduled",
                coordinator_email=current_user.email if hasattr(current_user, 'email') else None,
                coordinator_name=current_user.name if hasattr(current_user, 'name') else None
            )
            rescheduled_count += 1
        except Exception as e:
            app.logger.error(f"Failed to update rescheduled appointment {appt['id']}: {e}")
            
    return rescheduled_count


@app.route("/coordinator")
@coordinator_required
def coordinator_portal():
    cleanup_expired_slots_and_meetings()
    requests = []
    meetings = []
    slots = []
    coordinator_id = current_db_user_id()
    
    # Auto-reschedule past uncompleted meetings
    try:
        do_reschedule_past_meetings(coordinator_id)
    except Exception as e:
        app.logger.warning(f"Auto-rescheduling past meetings failed: {e}")
    try:
        response = supabase.table("appointments").select("*").order("created_at", desc=True).limit(200).execute()
        rows = response.data or []
        if current_user.is_admin:
            visible_rows = rows
        else:
            visible_rows = [
                row for row in rows
                if row.get("coordinator_id") in {None, coordinator_id, str(coordinator_id)}
            ]
        requests = [row for row in visible_rows if row.get("status") in {"requested", "pending"}]
        
        # Filter all visible active scheduled meetings
        raw_meetings = [row for row in visible_rows if row.get("status") not in {"requested", "pending"}]
        
        # Group meetings by meet_url
        grouped_meetings = {}
        for row in raw_meetings:
            meet_url = row.get("meet_url")
            key = meet_url or f"{row.get('scheduled_date')}-{row.get('scheduled_time')}"
            m_settings = ensure_meeting_settings_defaults(row.get("meeting_settings"))

            if key not in grouped_meetings:
                grouped_meetings[key] = {
                    "meet_url": meet_url,
                    "scheduled_date": row.get("scheduled_date") or row.get("appointment_date"),
                    "scheduled_time": row.get("scheduled_time") or row.get("appointment_time"),
                    "purpose": row.get("purpose"),
                    "status": row.get("status"),
                    "uuid": row.get("uuid"),
                    "id": row.get("id"),
                    "slot_id": row.get("slot_id"),
                    "meeting_settings": m_settings,
                    "participants": []
                }
            # If any appointment in the group is completed/cancelled, reflect completed if all are, or keep active
            if row.get("status") not in {"completed", "cancelled"} and grouped_meetings[key]["status"] in {"completed", "cancelled"}:
                grouped_meetings[key]["status"] = row.get("status")
                grouped_meetings[key]["uuid"] = row.get("uuid")
                grouped_meetings[key]["id"] = row.get("id")
            grouped_meetings[key]["participants"].append({
                "id": row.get("id"),
                "name": row.get("name"),
                "email": row.get("email"),
                "status": row.get("status")
            })
        meetings = list(grouped_meetings.values())
    except Exception as e:
        app.logger.warning(f"Coordinator appointments load failed: {e}")

    # Count bookings per slot
    slot_bookings = {}
    try:
        bookings_response = supabase.table("appointments").select("slot_id").neq("status", "cancelled").neq("status", "completed").execute()
        for b in (bookings_response.data or []):
            sid = b.get("slot_id")
            if sid:
                slot_bookings[str(sid)] = slot_bookings.get(str(sid), 0) + 1
    except Exception as e:
        app.logger.warning(f"Failed to count slot bookings: {e}")

    try:
        response = supabase.table("appointment_slots").select("*").order("slot_date").order("slot_time").limit(200).execute()
        rows = response.data or []
        if current_user.is_admin:
            slots = rows
        else:
            slots = [
                row for row in rows
                if row.get("coordinator_id") in {None, coordinator_id, str(coordinator_id)}
            ]
        for slot in slots:
            slot_id_str = str(slot.get("id"))
            slot["bookings_count"] = slot_bookings.get(slot_id_str, 0)
            slot["registration_limit"] = slot.get("registration_limit") or 1
            slot["meeting_settings"] = ensure_meeting_settings_defaults(slot.get("meeting_settings"))
    except Exception as e:
        app.logger.warning(f"Coordinator slots load failed: {e}")

    events = []
    participant_counts = {}
    try:
        events_response = supabase.table("volunteer_events").select("*").order("event_date", desc=True).limit(100).execute()
        events = events_response.data or []
        
        participants_response = supabase.table("event_participants").select("event_id,status").execute()
        for p in (participants_response.data or []):
            eid = p.get("event_id")
            if eid is not None and p.get("status") != "cancelled":
                eid_key = db_id(eid)
                participant_counts[eid_key] = participant_counts.get(eid_key, 0) + 1
                participant_counts[str(eid)] = participant_counts.get(str(eid), 0) + 1
    except Exception as e:
        app.logger.warning(f"Coordinator events load failed: {e}")

    display_meetings = meetings[:3]
    display_slots = slots[:5]
    global_settings = ensure_meeting_settings_defaults(getattr(current_user, "global_meeting_settings", None))

    return render_template(
        "coordinator/dashboard.html",
        requests=requests,
        meetings=display_meetings,
        slots=display_slots,
        all_slots=slots,
        events=events,
        participant_counts=participant_counts,
        meet_domain=jitsi_domain(),
        global_settings=global_settings
    )


@app.route("/coordinator/slots", methods=["POST"])
@coordinator_required
def coordinator_create_slot():
    slot_date = clean_text(request.form.get("slot_date"), 20)
    slot_time = normalize_meeting_time(request.form.get("slot_time"))
    try:
        duration_minutes = int(request.form.get("duration_minutes", "30"))
    except ValueError:
        duration_minutes = 30
    auto_accept = request.form.get("auto_accept") == "on"
    meet_url = normalize_url(request.form.get("meet_url"))
    if not meet_url:
        meet_url = build_meet_url(secrets.token_urlsafe(16))

    try:
        registration_limit = int(request.form.get("registration_limit", "1"))
    except ValueError:
        registration_limit = 1

    global_settings = ensure_meeting_settings_defaults(getattr(current_user, "global_meeting_settings", None))
    meeting_settings = {
        **global_settings,
        "show_chat": request.form.get("show_chat") == "on",
        "show_screen_share": request.form.get("show_screen_share") == "on",
        "show_raise_hand": request.form.get("show_raise_hand") == "on",
        "show_participants": request.form.get("show_participants") == "on",
        "record_meeting": request.form.get("record_meeting") == "on",
        "start_audio_muted": request.form.get("start_audio_muted") == "on",
        "start_video_hidden": request.form.get("start_video_hidden") == "on",
        "follow_me_enabled": request.form.get("follow_me_enabled") == "on",
    }

    if not slot_date or not slot_time:
        flash("Slot date and time are required.", "error")
        return redirect(url_for("coordinator_portal"))

    release_limit_date = global_settings.get("release_limit_date")
    if release_limit_date and slot_date > release_limit_date:
        flash(f"Slots cannot be created after the release limit date ({release_limit_date}).", "error")
        return redirect(url_for("coordinator_portal"))

    try:
        supabase.table("appointment_slots").insert({
            "coordinator_id": current_db_user_id(),
            "slot_date": slot_date,
            "slot_time": slot_time,
            "duration_minutes": max(15, min(duration_minutes, 180)),
            "meet_url": meet_url,
            "auto_accept": auto_accept,
            "status": "available",
            "registration_limit": registration_limit,
            "meeting_settings": meeting_settings,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }).execute()
        flash("Appointment slot created.", "success")
    except Exception as e:
        app.logger.error(f"Coordinator slot create failed: {e}")
        flash("Unable to create slot.", "error")
    return redirect(url_for("coordinator_portal"))


@app.route("/coordinator/slot/<slot_id>/delete", methods=["POST"])
@coordinator_required
def coordinator_slot_delete(slot_id):
    slot_id = db_id(slot_id)
    try:
        slot_res = supabase.table("appointment_slots").select("id,coordinator_id").eq("id", slot_id).limit(1).execute()
        slot = (slot_res.data or [None])[0]
        if not can_manage_coordinator_record(slot):
            flash("You do not have permission to delete this slot.", "error")
            return redirect(url_for("coordinator_portal"))
        supabase.table("appointments").update({"status": "cancelled", "updated_at": datetime.now(timezone.utc).isoformat()}).eq("slot_id", slot_id).neq("status", "completed").execute()
        supabase.table("appointment_slots").delete().eq("id", slot_id).execute()
        flash("Slot deleted and associated appointments cancelled.", "success")
    except Exception as e:
        app.logger.error(f"Coordinator slot delete failed: {e}")
        flash("Unable to delete slot.", "error")
    return redirect(request.referrer or url_for("coordinator_portal"))


@app.route("/coordinator/slot/<slot_id>/merge", methods=["POST"])
@coordinator_required
def coordinator_slot_merge(slot_id):
    slot_id = db_id(slot_id)
    target_slot_id = request.form.get("target_slot_id")
    if not target_slot_id:
        flash("Target slot must be selected to merge.", "error")
        return redirect(request.referrer or url_for("coordinator_portal"))
        
    try:
        source_res = supabase.table("appointment_slots").select("id,coordinator_id").eq("id", slot_id).limit(1).execute()
        source_slot = (source_res.data or [None])[0]
        target_res = supabase.table("appointment_slots").select("*").eq("id", target_slot_id).limit(1).execute()
        if not target_res.data:
            flash("Target slot not found.", "error")
            return redirect(request.referrer or url_for("coordinator_portal"))
            
        target_slot = target_res.data[0]
        if not can_manage_coordinator_record(source_slot) or not can_manage_coordinator_record(target_slot):
            flash("You do not have permission to merge these slots.", "error")
            return redirect(url_for("coordinator_portal"))
        
        update_data = {
            "slot_id": target_slot_id,
            "scheduled_date": target_slot.get("slot_date"),
            "scheduled_time": target_slot.get("slot_time"),
            "meet_url": target_slot.get("meet_url"),
            "updated_at": datetime.now(timezone.utc).isoformat()
        }
        
        supabase.table("appointments").update(update_data).eq("slot_id", slot_id).execute()
        supabase.table("appointment_slots").delete().eq("id", slot_id).execute()
        
        flash("Slot merged successfully.", "success")
    except Exception as e:
        app.logger.error(f"Coordinator slot merge failed: {e}")
        flash("Unable to merge slot.", "error")
    return redirect(request.referrer or url_for("coordinator_portal"))


@app.route("/coordinator/meeting/<appointment_id>/add_participant", methods=["POST"])
@coordinator_required
def coordinator_add_participant(appointment_id):
    appointment_id = db_id(appointment_id)
    email = normalize_email(request.form.get("email"))
    if not email:
        flash("Participant email is required.", "error")
        return redirect(url_for("coordinator_portal"))

    try:
        # Get source appointment details
        src_res = supabase.table("appointments").select("*").eq("id", appointment_id).limit(1).execute()
        src_meeting = (src_res.data or [None])[0]
        if not src_meeting:
            flash("Meeting not found.", "error")
            return redirect(url_for("coordinator_portal"))
        if not can_manage_coordinator_record(src_meeting):
            flash("You do not have permission to manage this meeting.", "error")
            return redirect(url_for("coordinator_portal"))

        # Find target user by email
        user_res = supabase.table("users").select("*").eq("email", email).limit(1).execute()
        user_row = (user_res.data or [None])[0]
        if not user_row:
            flash(f"User with email {email} is not registered on Think.4U.", "error")
            return redirect(url_for("coordinator_portal"))

        # Check if already a participant
        meet_url = src_meeting.get("meet_url")
        if meet_url:
            existing_res = supabase.table("appointments").select("id").eq("meet_url", meet_url).eq("user_id", user_row["id"]).neq("status", "cancelled").execute()
            if existing_res.data:
                flash("User is already a participant in this meeting.", "warning")
                return redirect(url_for("coordinator_portal"))

        # Create new appointment for the added participant
        new_appointment = {
            "user_id": user_row["id"],
            "name": user_row.get("name") or email,
            "email": email,
            "appointment_date": src_meeting.get("appointment_date"),
            "appointment_time": src_meeting.get("appointment_time"),
            "requested_date": src_meeting.get("requested_date"),
            "requested_time": src_meeting.get("requested_time"),
            "scheduled_date": src_meeting.get("scheduled_date"),
            "scheduled_time": src_meeting.get("scheduled_time"),
            "coordinator_id": src_meeting.get("coordinator_id") or current_db_user_id(),
            "slot_id": src_meeting.get("slot_id"),
            "purpose": src_meeting.get("purpose") or "Coordinator meeting",
            "notes": src_meeting.get("notes"),
            "meet_url": meet_url,
            "status": "scheduled",
            "meeting_settings": src_meeting.get("meeting_settings"),
            "created_at": datetime.now(timezone.utc).isoformat(),
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "uuid": str(uuid.uuid4())
        }
        supabase.table("appointments").insert(new_appointment).execute()

        # Send email update to added participant
        send_meeting_update_email(
            email, 
            user_row.get("name") or email, 
            new_appointment, 
            "Think.4U meeting invitation",
            coordinator_email=current_user.email,
            coordinator_name=current_user.name
        )
        create_notification_for_user(user_row["id"], "Added to meeting", f"You have been added to the meeting on {new_appointment['scheduled_date']} at {new_appointment['scheduled_time']}.")

        flash(f"Successfully added {email} to the meeting.", "success")
    except Exception as e:
        app.logger.error(f"Failed to add participant: {e}")
        flash("Unable to add participant.", "error")

    return redirect(url_for("coordinator_portal"))


@app.route("/coordinator/meeting/<appointment_id>/update_settings", methods=["POST"])
@coordinator_required
def coordinator_update_meeting_settings(appointment_id):
    appointment_id = db_id(appointment_id)
    show_chat = request.form.get("show_chat") == "on"
    show_screen_share = request.form.get("show_screen_share") == "on"
    show_raise_hand = request.form.get("show_raise_hand") == "on"
    show_participants = request.form.get("show_participants") == "on"
    record_meeting = request.form.get("record_meeting") == "on"
    start_audio_muted = request.form.get("start_audio_muted") == "on"
    start_video_hidden = request.form.get("start_video_hidden") == "on"
    follow_me_enabled = request.form.get("follow_me_enabled") == "on"

    settings = {
        "show_chat": show_chat,
        "show_screen_share": show_screen_share,
        "show_raise_hand": show_raise_hand,
        "show_participants": show_participants,
        "record_meeting": record_meeting,
        "start_audio_muted": start_audio_muted,
        "start_video_hidden": start_video_hidden,
        "follow_me_enabled": follow_me_enabled
    }

    try:
        # Get the meeting
        meet_res = supabase.table("appointments").select("meet_url,coordinator_id").eq("id", appointment_id).limit(1).execute()
        meet_row = (meet_res.data or [None])[0]
        if not can_manage_coordinator_record(meet_row):
            flash("You do not have permission to change this meeting.", "error")
            return redirect(url_for("coordinator_portal"))
        if meet_row and meet_row.get("meet_url"):
            # Update all appointments sharing this meet_url
            supabase.table("appointments").update({
                "meeting_settings": settings,
                "updated_at": datetime.now(timezone.utc).isoformat()
            }).eq("meet_url", meet_row["meet_url"]).execute()
        else:
            # Fallback to single appointment
            supabase.table("appointments").update({
                "meeting_settings": settings,
                "updated_at": datetime.now(timezone.utc).isoformat()
            }).eq("id", appointment_id).execute()

        flash("Meeting settings updated successfully.", "success")
    except Exception as e:
        app.logger.error(f"Failed to update meeting settings: {e}")
        flash("Unable to update meeting settings.", "error")

    referrer = request.referrer
    if referrer and "/coordinator/meeting/" in referrer:
        return redirect(referrer)
    return redirect(url_for("coordinator_portal"))


@app.route("/coordinator/settings", methods=["GET", "POST"])
@coordinator_required
def coordinator_settings():
    if request.method == "POST":
        show_chat = request.form.get("show_chat") == "on"
        show_screen_share = request.form.get("show_screen_share") == "on"
        show_raise_hand = request.form.get("show_raise_hand") == "on"
        show_participants = request.form.get("show_participants") == "on"
        record_meeting = request.form.get("record_meeting") == "on"
        start_audio_muted = request.form.get("start_audio_muted") == "on"
        start_video_hidden = request.form.get("start_video_hidden") == "on"
        follow_me_enabled = request.form.get("follow_me_enabled") == "on"
        
        holidays_raw = request.form.get("holidays_list", "")
        holidays_list = []
        for line in holidays_raw.splitlines():
            line = line.strip()
            if line and re.match(r"^\d{4}-\d{2}-\d{2}$", line):
                holidays_list.append(line)
        
        settings = {
            "show_chat": show_chat,
            "show_screen_share": show_screen_share,
            "show_raise_hand": show_raise_hand,
            "show_participants": show_participants,
            "record_meeting": record_meeting,
            "start_audio_muted": start_audio_muted,
            "start_video_hidden": start_video_hidden,
            "follow_me_enabled": follow_me_enabled,
            "holidays": holidays_list
        }
        
        try:
            supabase.table("users").update({
                "global_meeting_settings": settings
            }).eq("id", current_db_user_id()).execute()
            
            current_user.global_meeting_settings = settings
            flash("Global meeting defaults updated successfully.", "success")
        except Exception as e:
            app.logger.error(f"Failed to update global meeting settings: {e}")
            flash("Unable to update global meeting defaults.", "error")
        return redirect(url_for("coordinator_settings"))

    global_settings = ensure_meeting_settings_defaults(getattr(current_user, "global_meeting_settings", None))
    holidays_str = "\n".join(global_settings.get("holidays", []))
    return render_template("coordinator/settings.html", global_settings=global_settings, holidays_str=holidays_str)


@app.route("/coordinator/history")
@coordinator_required
def coordinator_history():
    meetings = []
    slots = []
    coordinator_id = current_db_user_id()
    
    try:
        response = supabase.table("appointments").select("*").order("created_at", desc=True).limit(200).execute()
        rows = response.data or []
        if current_user.is_admin:
            visible_rows = rows
        else:
            visible_rows = [
                row for row in rows
                if row.get("coordinator_id") in {None, coordinator_id, str(coordinator_id)}
            ]
        
        raw_meetings = [row for row in visible_rows if row.get("status") not in {"requested", "pending"}]
        
        grouped_meetings = {}
        for row in raw_meetings:
            meet_url = row.get("meet_url")
            key = meet_url or f"{row.get('scheduled_date')}-{row.get('scheduled_time')}"
            if key not in grouped_meetings:
                grouped_meetings[key] = {
                    "meet_url": meet_url,
                    "scheduled_date": row.get("scheduled_date") or row.get("appointment_date"),
                    "scheduled_time": row.get("scheduled_time") or row.get("appointment_time"),
                    "purpose": row.get("purpose"),
                    "status": row.get("status"),
                    "uuid": row.get("uuid"),
                    "id": row.get("id"),
                    "slot_id": row.get("slot_id"),
                    "participants": []
                }
            if row.get("status") not in {"completed", "cancelled"} and grouped_meetings[key]["status"] in {"completed", "cancelled"}:
                grouped_meetings[key]["status"] = row.get("status")
                grouped_meetings[key]["uuid"] = row.get("uuid")
                grouped_meetings[key]["id"] = row.get("id")
            grouped_meetings[key]["participants"].append({
                "id": row.get("id"),
                "name": row.get("name"),
                "email": row.get("email"),
                "status": row.get("status")
            })
        meetings = list(grouped_meetings.values())
    except Exception as e:
        app.logger.warning(f"Coordinator appointments load failed: {e}")

    slot_bookings = {}
    try:
        bookings_response = supabase.table("appointments").select("slot_id").neq("status", "cancelled").neq("status", "completed").execute()
        for b in (bookings_response.data or []):
            sid = b.get("slot_id")
            if sid:
                slot_bookings[str(sid)] = slot_bookings.get(str(sid), 0) + 1
    except Exception as e:
        app.logger.warning(f"Failed to count slot bookings: {e}")

    try:
        response = supabase.table("appointment_slots").select("*").order("slot_date", desc=True).order("slot_time", desc=True).limit(200).execute()
        rows = response.data or []
        if current_user.is_admin:
            slots = rows
        else:
            slots = [
                row for row in rows
                if row.get("coordinator_id") in {None, coordinator_id, str(coordinator_id)}
            ]
        for slot in slots:
            slot_id_str = str(slot.get("id"))
            slot["bookings_count"] = slot_bookings.get(slot_id_str, 0)
            slot["registration_limit"] = slot.get("registration_limit") or 1
    except Exception as e:
        app.logger.warning(f"Coordinator slots load failed: {e}")

    return render_template("coordinator/history.html", meetings=meetings, slots=slots, all_slots=slots)


@app.route("/coordinator/meeting/<appointment_id>", methods=["GET", "POST"])
@coordinator_required
def coordinator_meeting_detail(appointment_id):
    appointment_id = db_id(appointment_id)
    try:
        response = supabase.table("appointments").select("*").eq("id", appointment_id).limit(1).execute()
        appointment = (response.data or [None])[0]
    except Exception as exc:
        app.logger.error("Failed to load appointment detail: %s", exc)
        appointment = None

    if not appointment:
        flash("Meeting not found.", "error")
        return redirect(url_for("coordinator_history"))

    appointment["meeting_settings"] = ensure_meeting_settings_defaults(appointment.get("meeting_settings"))

    coordinator_id = current_db_user_id()
    assigned_coord = appointment.get("coordinator_id")
    if not current_user.is_admin:
        if not assigned_coord or str(assigned_coord) != str(coordinator_id):
            flash("Unauthorized access to this meeting's details.", "error")
            return redirect(url_for("coordinator_history"))

    if request.method == "POST":
        action = request.form.get("action")
        if action == "toggle_share":
            share_recording = request.form.get("share_recording") == "on"
            try:
                meet_url = appointment.get("meet_url")
                if meet_url:
                    supabase.table("appointments").update({"share_recording": share_recording}).eq("meet_url", meet_url).execute()
                else:
                    supabase.table("appointments").update({"share_recording": share_recording}).eq("id", appointment_id).execute()
                flash("Recording sharing preference updated.", "success")
            except Exception as e:
                app.logger.error(f"Failed to toggle share recording: {e}")
                flash("Unable to update sharing preference.", "error")
            return redirect(url_for("coordinator_meeting_detail", appointment_id=appointment_id))

    participants = []
    attendance = []
    meet_url = appointment.get("meet_url")
    if meet_url:
        try:
            participants_res = supabase.table("appointments").select("name,email,status").eq("meet_url", meet_url).neq("status", "cancelled").execute()
            participants = participants_res.data or []
        except Exception as e:
            app.logger.warning(f"Failed to fetch meeting participants: {e}")

    try:
        meeting_key = meet_url or str(appointment.get("uuid"))
        attendance_res = supabase.table("meeting_attendance").select(
            "name,email,role,joined_at,last_seen_at"
        ).eq("meeting_key", meeting_key).order("joined_at").limit(200).execute()
        attendance = attendance_res.data or []
    except Exception as e:
        app.logger.debug("Meeting attendance detail unavailable: %s", e)

    return render_template("coordinator/details.html", appointment=appointment, participants=participants, attendance=attendance)


@app.route("/coordinator/events", methods=["POST"])
@coordinator_required
def coordinator_create_event():
    title = clean_text(request.form.get("title"), 200)
    description = clean_text(request.form.get("description"), 2000, keep_new_lines=True)
    event_date = clean_text(request.form.get("event_date"), 20)
    location = clean_text(request.form.get("location"), 220)
    max_regs = request.form.get("max_registrations")

    if not title or not event_date:
        flash("Event title and date are required.", "error")
        return redirect(url_for("coordinator_portal"))

    try:
        payload = {
            "title": title,
            "description": description,
            "event_date": event_date,
            "location": location,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        if max_regs and max_regs.strip():
            try:
                payload["max_registrations"] = int(max_regs)
            except ValueError:
                pass
        supabase.table("volunteer_events").insert(payload).execute()
        flash("Volunteer Event created successfully.", "success")
    except Exception as e:
        app.logger.error(f"Coordinator event create failed: {e}")
        flash("Unable to create event.", "error")
    return redirect(url_for("coordinator_portal"))


@app.route("/coordinator/appointment/<appointment_id>/schedule", methods=["POST"])
@coordinator_required
def coordinator_schedule_appointment(appointment_id):
    appointment_id = db_id(appointment_id)
    scheduled_date = clean_text(request.form.get("scheduled_date"), 20)
    scheduled_time = normalize_meeting_time(request.form.get("scheduled_time"))
    meet_url = normalize_url(request.form.get("meet_url"))
    status = clean_text(request.form.get("status") or "scheduled", 30).lower()
    if status not in {"scheduled", "rescheduled", "booked", "completed", "cancelled"}:
        status = "scheduled"
    if not scheduled_date or not scheduled_time:
        flash("Schedule date and time are required.", "error")
        return redirect(url_for("coordinator_portal"))

    if scheduled_date and scheduled_time and status not in {"completed", "cancelled"}:
        try:
            sched_dt = datetime.strptime(f"{scheduled_date} {scheduled_time}", "%Y-%m-%d %H:%M")
            if sched_dt < meeting_now_naive():
                flash("Cannot schedule or reschedule a meeting in the past.", "error")
                return redirect(url_for("coordinator_portal"))
        except Exception:
            pass

    if not meet_url:
        meet_url = build_meet_url(secrets.token_urlsafe(16))

    try:
        current_response = supabase.table("appointments").select("*").eq("id", appointment_id).limit(1).execute()
        current_row = (current_response.data or [None])[0]
        if not can_manage_coordinator_record(current_row):
            flash("You do not have permission to schedule this meeting.", "error")
            return redirect(url_for("coordinator_portal"))
        
        global_settings = ensure_meeting_settings_defaults(getattr(current_user, "global_meeting_settings", None))
        meeting_settings = ensure_meeting_settings_defaults((current_row or {}).get("meeting_settings") or global_settings)

        update_payload = {
            "coordinator_id": current_db_user_id(),
            "scheduled_date": scheduled_date,
            "scheduled_time": scheduled_time,
            "appointment_date": scheduled_date,
            "appointment_time": scheduled_time,
            "meet_url": meet_url,
            "status": status,
            "meeting_settings": meeting_settings,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        try:
            response = supabase.table("appointments").update(update_payload).eq("id", appointment_id).execute()
        except Exception:
            fallback = {
                "appointment_date": scheduled_date,
                "appointment_time": scheduled_time,
                "status": status,
            }
            response = supabase.table("appointments").update(fallback).eq("id", appointment_id).execute()
        appointment = (response.data or [current_row or update_payload])[0]
        user_id = appointment.get("user_id")
        if user_id:
            create_notification_for_user(
                user_id,
                "Appointment scheduled",
                f"Your meeting is {status} for {scheduled_date} at {scheduled_time}."
            )
        send_meeting_update_email(
            appointment.get("email"), 
            appointment.get("name"), 
            appointment, 
            "Think.4U appointment scheduled",
            coordinator_email=current_user.email,
            coordinator_name=current_user.name
        )
        flash("Appointment schedule updated.", "success")
    except Exception as e:
        app.logger.error(f"Coordinator schedule failed: {e}")
        flash("Unable to update appointment schedule.", "error")
    return redirect(url_for("coordinator_portal"))


@app.route("/coordinator/bulk_slots", methods=["GET", "POST"])
@coordinator_required
def coordinator_bulk_slots():
    cleanup_expired_slots_and_meetings()
    coordinator_id = current_db_user_id()
    global_settings = ensure_meeting_settings_defaults(getattr(current_user, "global_meeting_settings", None))
    
    if request.method == "POST":
        action = request.form.get("action")
        
        if action == "upload_csv":
            file = request.files.get("csv_file")
            if not file or file.filename == "":
                flash("No file selected for upload.", "error")
                return redirect(url_for("coordinator_bulk_slots"))

            if not file.filename.lower().endswith(".csv"):
                flash("Invalid file format. Please upload a CSV file.", "error")
                return redirect(url_for("coordinator_bulk_slots"))

            try:
                stream = io.StringIO(file.stream.read().decode("utf-8"), newline=None)
                csv_reader = csv.DictReader(stream)
                
                headers = [h.strip().lower() for h in (csv_reader.fieldnames or [])]
                if "date" not in headers or "time" not in headers:
                    flash("CSV must contain at least 'date' and 'time' columns.", "error")
                    return redirect(url_for("coordinator_bulk_slots"))
                
                slots_to_insert = []
                release_limit_date = global_settings.get("release_limit_date")
                for row in csv_reader:
                    clean_row = {k.strip().lower(): v.strip() for k, v in row.items() if k and v}
                    
                    slot_date = clean_row.get("date")
                    slot_time = clean_row.get("time")
                    
                    if not slot_date or not slot_time:
                        continue
                        
                    # Standardize date YYYY-MM-DD
                    if not re.match(r"^\d{4}-\d{2}-\d{2}$", slot_date):
                        try:
                            dt = datetime.strptime(slot_date, "%Y/%m/%d")
                            slot_date = dt.date().isoformat()
                        except Exception:
                            try:
                                dt = datetime.strptime(slot_date, "%d-%m-%Y")
                                slot_date = dt.date().isoformat()
                            except Exception:
                                continue

                    if release_limit_date and slot_date > release_limit_date:
                        flash(f"CSV contains a slot after the release limit date ({release_limit_date}).", "error")
                        return redirect(url_for("coordinator_bulk_slots"))
                                
                    pass
                                
                    # Standardize time HH:MM
                    if not re.match(r"^\d{2}:\d{2}$", slot_time):
                        try:
                            dt = datetime.strptime(slot_time, "%I:%M %p")
                            slot_time = dt.strftime("%H:%M")
                        except Exception:
                            try:
                                dt = datetime.strptime(slot_time, "%H:%M:%S")
                                slot_time = dt.strftime("%H:%M")
                            except Exception:
                                continue
                                
                    try:
                        duration = int(clean_row.get("duration_minutes", clean_row.get("duration", "30")))
                    except ValueError:
                        duration = 30
                        
                    try:
                        limit = int(clean_row.get("registration_limit", clean_row.get("limit", "1")))
                    except ValueError:
                        limit = 1
                        
                    auto_accept = clean_row.get("auto_accept", "true").lower() in ("true", "1", "yes", "on")
                    meet_url = build_meet_url(secrets.token_urlsafe(16))
                    
                    slots_to_insert.append({
                        "coordinator_id": coordinator_id,
                        "slot_date": slot_date,
                        "slot_time": slot_time,
                        "duration_minutes": max(15, min(duration, 180)),
                        "meet_url": meet_url,
                        "auto_accept": auto_accept,
                        "status": "available",
                        "registration_limit": limit,
                        "meeting_settings": global_settings,
                        "created_at": datetime.now(timezone.utc).isoformat()
                    })
                    
                if slots_to_insert:
                    supabase.table("appointment_slots").insert(slots_to_insert).execute()
                    flash(f"Successfully uploaded {len(slots_to_insert)} slots.", "success")
                else:
                    flash("No valid slots found in CSV.", "warning")
            except Exception as e:
                app.logger.error(f"Bulk slots CSV upload failed: {e}")
                flash(f"Error parsing CSV file: {e}", "error")
            return redirect(url_for("coordinator_bulk_slots"))
            
        elif action == "generate_slots":
            start_date_str = request.form.get("start_date")
            end_date_str = request.form.get("end_date")
            start_time_str = normalize_meeting_time(request.form.get("start_time"))
            end_time_str = normalize_meeting_time(request.form.get("end_time"))
            
            try:
                duration = int(request.form.get("duration_minutes", "30"))
            except ValueError:
                duration = 30
            try:
                limit = int(request.form.get("registration_limit", "1"))
            except ValueError:
                limit = 1
            auto_accept = request.form.get("auto_accept") == "on"
            days_of_week = request.form.getlist("days_of_week")
            
            if not start_date_str or not end_date_str or not start_time_str or not end_time_str:
                flash("Start date, end date, start time, and end time are required.", "error")
                return redirect(url_for("coordinator_bulk_slots"))

            try:
                start_date = datetime.strptime(start_date_str, "%Y-%m-%d").date()
                end_date = datetime.strptime(end_date_str, "%Y-%m-%d").date()
                release_limit_date = global_settings.get("release_limit_date")
                if release_limit_date and end_date.isoformat() > release_limit_date:
                    flash(f"Slots cannot be generated after the release limit date ({release_limit_date}).", "error")
                    return redirect(url_for("coordinator_bulk_slots"))
                sh, sm = map(int, start_time_str.split(":"))
                eh, em = map(int, end_time_str.split(":"))
                if (eh, em) <= (sh, sm):
                    flash("Daily end time must be after daily start time.", "error")
                    return redirect(url_for("coordinator_bulk_slots"))
                
                day_count = (end_date - start_date).days + 1
                dates_list = [start_date + timedelta(days=i) for i in range(day_count)]
                
                slots_to_insert = []
                selected_weekdays = {int(d) for d in days_of_week if d.isdigit()}
                holidays = set(global_settings.get("holidays") or [])
                
                for cur_date in dates_list:
                    if selected_weekdays and cur_date.weekday() not in selected_weekdays:
                        continue
                    if cur_date.weekday() == 6 and 6 not in selected_weekdays:  # Skip Sunday automatically unless selected
                        continue
                    if cur_date.isoformat() in holidays:
                        continue
                        
                    current_time = datetime.combine(cur_date, datetime.min.time().replace(hour=sh, minute=sm))
                    end_time_limit = datetime.combine(cur_date, datetime.min.time().replace(hour=eh, minute=em))
                    
                    while current_time + timedelta(minutes=duration) <= end_time_limit:
                        if current_time < meeting_now_naive():
                            current_time += timedelta(minutes=duration)
                            continue
                        slot_date = cur_date.isoformat()
                        slot_time = current_time.strftime("%H:%M")
                        meet_url = build_meet_url(secrets.token_urlsafe(16))
                        
                        slots_to_insert.append({
                            "coordinator_id": coordinator_id,
                            "slot_date": slot_date,
                            "slot_time": slot_time,
                            "duration_minutes": duration,
                            "meet_url": meet_url,
                            "auto_accept": auto_accept,
                            "status": "available",
                            "registration_limit": limit,
                            "meeting_settings": global_settings,
                            "created_at": datetime.now(timezone.utc).isoformat()
                        })
                        current_time += timedelta(minutes=duration)
                        
                if slots_to_insert:
                    supabase.table("appointment_slots").insert(slots_to_insert).execute()
                    flash(f"Successfully generated {len(slots_to_insert)} slots across the date range.", "success")
                else:
                    flash("No slots were generated. Check your date range and weekday selections.", "warning")
            except Exception as e:
                app.logger.error(f"Generate slots failed: {e}")
                flash(f"Error generating slots: {e}", "error")
            return redirect(url_for("coordinator_bulk_slots"))

    # GET requests: render the template
    recent_requests = []
    slots = []
    try:
        response = supabase.table("appointments").select("*").order("created_at", desc=True).limit(200).execute()
        rows = response.data or []
        visible_rows = [
            row for row in rows
            if row.get("coordinator_id") in {None, coordinator_id, str(coordinator_id)}
        ]
        recent_requests = [row for row in visible_rows if row.get("status") in {"requested", "pending"}]
    except Exception as e:
        app.logger.warning(f"Recent requests load failed: {e}")
        
    try:
        response = supabase.table("appointment_slots").select("*").eq("coordinator_id", coordinator_id).order("slot_date", desc=True).order("slot_time", desc=True).limit(10).execute()
        slots = response.data or []
    except Exception as e:
        app.logger.warning(f"Active slots load failed: {e}")
        
    return render_template(
        "coordinator/bulk_slots.html",
        global_settings=global_settings,
        requests=recent_requests,
        slots=slots,
        meet_domain=jitsi_domain()
    )


@app.route("/coordinator/bulk_slots/settings", methods=["POST"])
@coordinator_required
def coordinator_bulk_slots_settings():
    request_start_time = normalize_meeting_time(request.form.get("request_start_time"))
    request_end_time = normalize_meeting_time(request.form.get("request_end_time"))
    allow_custom_requests = request.form.get("allow_custom_requests") == "on"
    reschedule_default_time = normalize_meeting_time(request.form.get("reschedule_default_time"))
    release_limit_date = clean_text(request.form.get("release_limit_date"), 10) or None
    
    if not request_start_time or not request_end_time or not reschedule_default_time:
        flash("Enter valid times in HH:MM format.", "error")
        return redirect(url_for("coordinator_bulk_slots"))
    if request_end_time <= request_start_time:
        flash("Allowed end time must be after allowed start time.", "error")
        return redirect(url_for("coordinator_bulk_slots"))

    if release_limit_date:
        try:
            limit_date = datetime.strptime(release_limit_date, "%Y-%m-%d").date()
            if limit_date < meeting_now_naive().date():
                flash("Release limit date cannot be in the past.", "error")
                return redirect(url_for("coordinator_bulk_slots"))
        except ValueError:
            flash("Invalid Release Limit Date format. Use YYYY-MM-DD.", "error")
            return redirect(url_for("coordinator_bulk_slots"))

    try:
        global_settings = ensure_meeting_settings_defaults(getattr(current_user, "global_meeting_settings", None))
        global_settings["request_start_time"] = request_start_time
        global_settings["request_end_time"] = request_end_time
        global_settings["allow_custom_requests"] = allow_custom_requests
        global_settings["reschedule_default_time"] = reschedule_default_time
        global_settings["release_limit_date"] = release_limit_date
        
        supabase.table("users").update({
            "global_meeting_settings": global_settings
        }).eq("id", current_db_user_id()).execute()
        
        current_user.global_meeting_settings = global_settings
        flash("Custom request hours, reschedule settings, and release limit date updated.", "success")
    except Exception as e:
        app.logger.error(f"Failed to update bulk slots settings: {e}")
        flash("Unable to update settings.", "error")
        
    return redirect(url_for("coordinator_bulk_slots"))


@app.route("/coordinator/bulk_slots/reschedule_past", methods=["POST"])
@coordinator_required
def coordinator_bulk_slots_reschedule_past():
    try:
        rescheduled_count = do_reschedule_past_meetings(current_db_user_id())
        if rescheduled_count > 0:
            flash(f"Successfully rescheduled {rescheduled_count} past uncompleted meetings.", "success")
        else:
            flash("No past uncompleted meetings found to reschedule.", "info")
    except Exception as e:
        app.logger.error(f"Failed to reschedule past meetings manually: {e}")
        flash(f"Error rescheduling meetings: {e}", "error")
    return redirect(url_for("coordinator_bulk_slots"))


@app.route("/admin")
@login_required
def admin_dashboard():
    """Admin dashboard"""
    try:
        # Fix 6: Select only columns needed for the recent donations table in dashboard
        donations_response = supabase.table('donations') \
            .select("id,donation_ref,amount,name,email,purpose_label,purpose_type,created_at,status") \
            .eq('status', 'paid') \
            .order('created_at', desc=True) \
            .limit(10) \
            .execute()
        
        recent_donations = donations_response.data if donations_response.data else []
        
        total_response = supabase.table('donations') \
            .select("amount", count="exact") \
            .eq('status', 'paid') \
            .execute()
        paid_rows = total_response.data or []
        total_donations = sum(d.get('amount', 0) for d in paid_rows) / 100
        donation_count = total_response.count or len(paid_rows)
        
        # Fix 6: Use 'id' count instead of '*' so full volunteer row bodies are not downloaded
        volunteers_response = supabase.table('volunteers').select("id", count='exact').execute()
        
        return render_template(
            "admin/dashboard.html",
            total_donations=total_donations,
            donation_count=donation_count,
            volunteer_count=volunteers_response.count or 0,
            recent_donations=recent_donations
        )
    except Exception as e:
        app.logger.error(f"Dashboard error: {e}")
        flash("Error loading dashboard", "error")
        return render_template("admin/dashboard.html", total_donations=0, donation_count=0, volunteer_count=0, recent_donations=[])

@app.route("/admin/donations")
@login_required
def admin_donations():
    """View all donations"""
    try:
        page = request.args.get('page', 1, type=int)
        per_page = 20
        offset = (page - 1) * per_page

        filters = {
            "search": clean_text(request.args.get("search"), 120),
            "status": clean_text(request.args.get("status"), 30).lower(),
            "purpose_type": clean_text(request.args.get("purpose_type"), 30).lower(),
            "date_from": clean_text(request.args.get("date_from"), 20),
            "date_to": clean_text(request.args.get("date_to"), 20),
        }

        query = supabase.table('donations').select("*").order('created_at', desc=True)
        if filters["status"]:
            query = query.eq("status", filters["status"])
        if filters["purpose_type"]:
            query = query.eq("purpose_type", filters["purpose_type"])
        if filters["date_from"]:
            query = query.gte("created_at", filters["date_from"])
        if filters["date_to"]:
            query = query.lte("created_at", f"{filters['date_to']}T23:59:59")

        response = query.limit(1000).execute()
        rows = response.data or []
        if filters["search"]:
            needle = filters["search"].lower()
            rows = [
                row for row in rows
                if needle in (row.get("email") or "").lower()
                or needle in (row.get("name") or "").lower()
                or needle in (row.get("donation_ref") or "").lower()
                or needle in (row.get("razorpay_payment_id") or "").lower()
            ]

        donations = SimplePagination(rows[offset:offset + per_page], len(rows), page, per_page)

        return render_template("admin/donations.html", donations=donations, filters=filters)
    except Exception as e:
        app.logger.error(f"Donations page error: {e}")
        flash("Error loading donations", "error")
        return redirect('/admin')

@app.route("/admin/donations/export")
@login_required
def export_donations():
    """Export donations to CSV"""
    try:
        status = clean_text(request.args.get("status") or "paid", 30).lower()
        purpose_type = clean_text(request.args.get("purpose_type"), 30).lower()
        search = clean_text(request.args.get("search"), 120).lower()
        date_from = clean_text(request.args.get("date_from"), 20)
        date_to = clean_text(request.args.get("date_to"), 20)

        query = supabase.table('donations').select("*").order("created_at", desc=True)
        if status:
            query = query.eq('status', status)
        if purpose_type:
            query = query.eq("purpose_type", purpose_type)
        if date_from:
            query = query.gte("created_at", date_from)
        if date_to:
            query = query.lte("created_at", f"{date_to}T23:59:59")

        response = query.limit(5000).execute()
        donations = response.data or []
        if search:
            donations = [
                d for d in donations
                if search in (d.get("email") or "").lower()
                or search in (d.get("name") or "").lower()
                or search in (d.get("donation_ref") or "").lower()
            ]
        
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(['Donation Ref', 'Numeric ID', 'Amount (Rs)', 'Purpose', 'Gateway Payment ID', 'Email', 'Phone', 'Date', 'Status'])
        
        for d in donations:
            writer.writerow([
                d.get('donation_ref') or f"T4U-{d.get('id')}",
                d.get('id'),
                f"{d['amount']/100:.2f}",
                d.get('purpose_label') or d.get('purpose_type') or 'Self donation',
                d.get('razorpay_payment_id', ''),
                d.get('email', ''),
                d.get('phone', ''),
                d['created_at'],
                d['status']
            ])
        
        output.seek(0)
        return send_file(
            io.BytesIO(output.getvalue().encode('utf-8')),
            mimetype='text/csv',
            as_attachment=True,
            download_name=f'donations_{datetime.now().strftime("%Y%m%d")}.csv'
        )
    except Exception as e:
        flash(f"Export failed: {str(e)}", "error")
        return redirect('/admin/donations')


@app.route("/admin/donation/<donation_id>/status", methods=["POST"])
@login_required
def admin_donation_status(donation_id):
    donation_id = db_id(donation_id)
    new_status = clean_text(request.form.get("status"), 30).lower()
    if new_status not in {"paid", "pending", "failed", "cancelled"}:
        flash("Invalid donation status.", "error")
        return redirect(url_for("admin_donations"))
    try:
        existing_response = supabase.table("donations").select("*").eq("id", donation_id).limit(1).execute()
        existing = (existing_response.data or [None])[0]
        was_paid = bool(existing and existing.get("status") == "paid")
        now_iso = datetime.now(timezone.utc).isoformat()
        if new_status == "paid":
            updated_rows = transition_donation_to_paid(donation_id, {"status": "paid", "updated_at": now_iso})
            donation = (updated_rows or [existing or {}])[0]
            if updated_rows and not was_paid:
                apply_paid_donation_effects(donation)
            elif updated_rows:
                try:
                    send_donation_receipt_email_if_needed(donation)
                except Exception as receipt_error:
                    app.logger.warning(f"Admin receipt retry skipped: {receipt_error}")
        else:
            response = supabase.table("donations").update({
                "status": new_status,
                "updated_at": now_iso,
            }).eq("id", donation_id).execute()
            donation = (response.data or [existing or {}])[0]
        if donation.get("user_id"):
            create_notification_for_user(
                donation["user_id"],
                "Donation status updated",
                f"Donation {donation.get('donation_ref') or donation.get('id')} is now {new_status}."
            )
        flash("Donation status updated.", "success")
    except Exception as e:
        app.logger.error(f"Admin donation status update failed: {e}")
        flash("Unable to update donation status.", "error")
    return redirect(request.referrer or url_for("admin_donations"))





@app.route("/admin/volunteers")
@login_required
def admin_volunteers():
    """View all volunteers"""
    try:
        page = request.args.get('page', 1, type=int)
        per_page = 20
        offset = (page - 1) * per_page
        
        response = supabase.table('volunteers') \
            .select("*", count='exact') \
            .order('created_at', desc=True) \
            .range(offset, offset + per_page - 1) \
            .execute()
        
        class Pagination:
            def __init__(self, items, total, page, per_page):
                self.items = items
                self.total = total
                self.page = page
                self.per_page = per_page
                self.pages = (total + per_page - 1) // per_page
                self.has_prev = page > 1
                self.has_next = page < self.pages
                self.prev_num = page - 1 if self.has_prev else None
                self.next_num = page + 1 if self.has_next else None
        
        volunteers = Pagination(
            response.data if response.data else [],
            response.count or 0,
            page,
            per_page
        )
        
        return render_template("admin/volunteers.html", volunteers=volunteers)
    except Exception as e:
        app.logger.error(f"Volunteers page error: {e}")
        flash("Error loading volunteers", "error")
        return redirect('/admin')
    
@app.route("/admin/volunteers/export")
@login_required
def export_volunteers():
    """Export volunteers to CSV"""
    try:
        response = supabase.table('volunteers').select("*").execute()
        volunteers = response.data
        
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(['ID', 'Name', 'Email', 'Phone', 'Status', 'Date'])
        
        for v in volunteers:
            writer.writerow([
                v['id'],
                v['name'],
                v.get('email', ''),
                v.get('phone', ''),
                v['status'],
                v['created_at']
            ])
        
        output.seek(0)
        return send_file(
            io.BytesIO(output.getvalue().encode('utf-8')),
            mimetype='text/csv',
            as_attachment=True,
            download_name=f'volunteers_{datetime.now().strftime("%Y%m%d")}.csv'
        )
    except Exception as e:
        flash(f"Export failed: {str(e)}", "error")
        return redirect('/admin/volunteers')

@app.route("/admin/volunteer/<vid>/action", methods=["POST"])
@login_required
def volunteer_action(vid):
    """Update volunteer status"""
    vid = db_id(vid)
    action = clean_text(request.form.get("action"), 20)
    
    try:
        if action not in {"approve", "reject"}:
            flash("Invalid action", "error")
            return redirect(url_for("admin_volunteers"))

        status = "approved" if action == "approve" else "rejected"
        
        response = supabase.table('volunteers') \
            .update({"status": status}) \
            .eq('id', vid) \
            .execute()
        
        if response.data:
            volunteer = response.data[0]
            recipient = volunteer.get("email")
            if recipient:
                status_label = "approved" if status == "approved" else "not approved"
                mail_html = f"""
                <div style='font-family: Arial, sans-serif; line-height: 1.6; color: #0f172a;'>
                    <h2 style='color:#0ea5e9;'>Think.4U Volunteer Update</h2>
                    <p>Hello {html.escape(volunteer.get('name', 'Volunteer'))},</p>
                    <p>Your volunteer registration has been <strong>{status_label}</strong> by our admin team.</p>
                    <p>Please log in to your Think.4U dashboard to view your latest status and opportunities.</p>
                </div>
                """
                send_email_async(
                    subject="Think.4U Volunteer Application Status",
                    recipients=[recipient],
                    html=mail_html
                )
                create_notification_for_email(
                    recipient,
                    "Volunteer application update",
                    f"Your volunteer application was marked as {status} by admin."
                )
            flash(f"Volunteer {volunteer['name']} {status}!", "success")
        
    except Exception as e:
        flash(f"Action failed: {str(e)}", "error")
    
    return redirect(url_for("admin_volunteers"))

# ===================================
# VOLUNTEER INFO ROUTE
# ===================================
@app.route("/admin/volunteer/<vid>/info")
@login_required
def volunteer_info(vid):
    """Get volunteer information as JSON"""
    vid = db_id(vid)
    try:
        response = supabase.table('volunteers').select('*').eq('id', vid).execute()
        
        if not response.data:
            return jsonify({"error": "Volunteer not found"}), 404
        
        return jsonify({"volunteer": response.data[0]})
    except Exception as e:
        app.logger.error(f"Error fetching volunteer info: {e}")
        return jsonify({"error": str(e)}), 500


# ===================================
# VOLUNTEER DONATIONS ROUTE
# ===================================
@app.route("/admin/volunteer/<vid>/donations")
@login_required
def volunteer_donations(vid):
    """View donations made by a volunteer"""
    vid = db_id(vid)
    try:
        # Get volunteer info
        volunteer_response = supabase.table('volunteers').select('*').eq('id', vid).execute()
        
        if not volunteer_response.data:
            flash('Volunteer not found', 'error')
            return redirect('/admin/volunteers')
        
        volunteer = volunteer_response.data[0]
        
        # Get donations by matching email
        donations_response = supabase.table('donations') \
            .select('*') \
            .eq('email', volunteer['email']) \
            .order('created_at', desc=True) \
            .execute()
        
        donations = donations_response.data if donations_response.data else []
        
        successful_donations = [d for d in donations if d.get("status") == "paid"]
        total_donated = sum(d.get('amount', 0) for d in successful_donations) / 100
        successful_donations_count = len(successful_donations)
        
        return render_template('admin/volunteer_donations.html',
                             volunteer=volunteer,
                             donations=donations,
                             total_donated=total_donated,
                             successful_donations_count=successful_donations_count)
    except Exception as e:
        app.logger.error(f"Error fetching volunteer donations: {e}")
        flash('Error loading donations', 'error')
        return redirect('/admin/volunteers')


# ===================================
# DELETE VOLUNTEER ROUTE
# ===================================
@app.route("/admin/volunteer/<vid>/delete", methods=["DELETE"])
@login_required
def delete_volunteer(vid):
    """Delete a volunteer"""
    vid = db_id(vid)
    try:
        # Check if volunteer exists
        check_response = supabase.table('volunteers').select('id').eq('id', vid).execute()
        
        if not check_response.data:
            return jsonify({"error": "Volunteer not found"}), 404
        
        # Delete volunteer
        supabase.table('volunteers').delete().eq('id', vid).execute()
        
        app.logger.info(f"Volunteer {vid} deleted")
        
        return jsonify({"success": True, "message": "Volunteer removed successfully"})
    except Exception as e:
        app.logger.error(f"Error deleting volunteer: {e}")
        return jsonify({"error": str(e)}), 500


    

@app.route("/admin/certificates")
@login_required
def admin_certificates():
    participation_rows = []
    event_map = {}
    cert_map = {}
    user_map = {}
    rows = []

    try:
        participants_response = supabase.table("event_participants") \
            .select("*") \
            .order("created_at", desc=True) \
            .limit(300) \
            .execute()
        participation_rows = participants_response.data or []
    except Exception as e:
        app.logger.error(f"Admin certificates participant load failed: {e}")
        participation_rows = []

    event_ids = sorted({
        db_id(item.get("event_id"))
        for item in participation_rows
        if item.get("event_id") is not None
    }, key=str)
    user_ids = sorted({
        db_id(item.get("user_id"))
        for item in participation_rows
        if item.get("user_id") is not None
    }, key=str)

    if event_ids:
        try:
            events_response = supabase.table("volunteer_events") \
                .select("*") \
                .in_("id", event_ids) \
                .execute()
            event_map = {db_id(item["id"]): item for item in (events_response.data or [])}
            event_map.update({str(item["id"]): item for item in (events_response.data or [])})
        except Exception as e:
            app.logger.warning(f"Admin certificate events lookup failed: {e}")
            event_map = {}

    if user_ids:
        try:
            users_response = supabase.table("users") \
                .select("id,email,name") \
                .in_("id", user_ids) \
                .execute()
            user_map = {db_id(item["id"]): item for item in (users_response.data or [])}
            user_map.update({str(item["id"]): item for item in (users_response.data or [])})
        except Exception as e:
            app.logger.warning(f"Admin certificate users lookup failed: {e}")
            user_map = {}

    try:
        cert_response = supabase.table("event_certificates").select("*").execute()
        cert_map = {
            f"{item.get('event_id')}:{item.get('user_id')}": item
            for item in (cert_response.data or [])
            if item.get("event_id") is not None and item.get("user_id") is not None
        }
    except Exception as e:
        app.logger.warning(f"Admin certificate status lookup failed: {e}")
        cert_map = {}

    for item in participation_rows:
        event_id = item.get("event_id")
        user_id = item.get("user_id")
        if event_id is None or user_id is None:
            continue
        event_id = db_id(event_id)
        user_id = db_id(user_id)

        cert_key = f"{event_id}:{user_id}"
        cert_row = cert_map.get(cert_key, {})
        event_row = event_map.get(event_id) or event_map.get(str(event_id), {})
        user_row = user_map.get(user_id) or user_map.get(str(user_id), {})

        rows.append({
            "event_id": event_id,
            "user_id": user_id,
            "event_title": event_row.get("title", "Event"),
            "event_date": event_row.get("event_date") or event_row.get("date"),
            "participant_name": item.get("name") or user_row.get("name") or "Participant",
            "participant_email": item.get("email") or user_row.get("email"),
            "participation_status": item.get("status", "registered"),
            "certificate_status": cert_row.get("status", "pending"),
            "certificate_url": cert_row.get("certificate_url"),
            "review_note": cert_row.get("review_note"),
            "reviewed_at": cert_row.get("reviewed_at"),
        })

    return render_template("admin/certificates.html", items=rows)


@app.route("/admin/certificates/action", methods=["POST"])
@login_required
def admin_certificate_action():
    action = clean_text(request.form.get("action"), 20).lower()
    certificate_url = clean_text(request.form.get("certificate_url"), 500)
    review_note = clean_text(request.form.get("review_note"), 500, keep_new_lines=True)

    event_id = db_id(request.form.get("event_id"))
    user_id = db_id(request.form.get("user_id"))

    if not event_id or not user_id or action not in {"approve", "reject"}:
        flash("Invalid certificate action request.", "error")
        return redirect(url_for("admin_certificates"))

    new_status = "approved" if action == "approve" else "rejected"

    try:
        now_iso = datetime.now(timezone.utc).isoformat()
        existing_response = supabase.table("event_certificates") \
            .select("*") \
            .eq("event_id", event_id) \
            .eq("user_id", user_id) \
            .limit(1) \
            .execute()
        existing_row = (existing_response.data or [None])[0]

        update_payload = {
            "event_id": event_id,
            "user_id": user_id,
            "status": new_status,
            "certificate_url": certificate_url or None,
            "review_note": review_note or None,
            "reviewed_by_user_id": current_db_user_id(),
            "reviewed_at": now_iso,
            "created_at": now_iso,
        }

        if existing_row:
            update_payload.pop("created_at", None)
            supabase.table("event_certificates").update(update_payload) \
                .eq("event_id", event_id) \
                .eq("user_id", user_id) \
                .execute()
        else:
            supabase.table("event_certificates").insert(update_payload).execute()

        user_response = supabase.table("users").select("email,name").eq("id", user_id).limit(1).execute()
        user_row = (user_response.data or [None])[0]
        event_response = supabase.table("volunteer_events").select("title").eq("id", event_id).limit(1).execute()
        event_row = (event_response.data or [None])[0]

        event_title = (event_row or {}).get("title", "your event")
        participant_name = (user_row or {}).get("name", "Participant")
        recipient = (user_row or {}).get("email")

        create_notification_for_user(
            user_id,
            f"Certificate {new_status}",
            f"Your certificate status for {event_title} is now {new_status}."
        )

        if recipient:
            mail_html = f"""
            <div style='font-family: Arial, sans-serif; line-height: 1.6; color: #0f172a;'>
                <h2 style='color:#0ea5e9;'>Think.4U Certificate Update</h2>
                <p>Hello {html.escape(participant_name)},</p>
                <p>Your certificate request for <strong>{html.escape(event_title)}</strong> is now <strong>{new_status}</strong>.</p>
                <p>Please log in to your dashboard and open the Certificates section.</p>
            </div>
            """
            send_email_async(
                subject="Think.4U Event Certificate Status",
                recipients=[recipient],
                html=mail_html
            )

        flash(f"Certificate marked as {new_status}.", "success")
    except Exception as e:
        app.logger.error(f"Admin certificate action failed: {e}")
        flash("Unable to update certificate status right now.", "error")

    return redirect(url_for("admin_certificates"))


@app.route("/admin/certificates/preview/<event_id>/<user_id>")
@login_required
def admin_certificate_preview(event_id, user_id):
    event_id = db_id(event_id)
    user_id = db_id(user_id)
    try:
        event_response = supabase.table("volunteer_events").select("*").eq("id", event_id).limit(1).execute()
        user_response = supabase.table("users").select("id,email,name").eq("id", user_id).limit(1).execute()
        participant_response = supabase.table("event_participants") \
            .select("*") \
            .eq("event_id", event_id) \
            .eq("user_id", user_id) \
            .limit(1) \
            .execute()
        event_row = (event_response.data or [None])[0]
        user_row = (user_response.data or [None])[0]
        participant = (participant_response.data or [None])[0]
        if not event_row or not user_row:
            flash("Certificate preview record not found.", "error")
            return redirect(url_for("admin_certificates"))
        return render_template(
            "admin/certificate_preview.html",
            event=event_row,
            user=user_row,
            participant=participant,
            certificate_id=f"CERT-{event_id}-{user_id}",
            issued_date=datetime.now(timezone.utc).date().isoformat(),
        )
    except Exception as e:
        app.logger.error(f"Certificate preview failed: {e}")
        flash("Unable to preview certificate.", "error")
        return redirect(url_for("admin_certificates"))


# ===================================
# ADMIN SUPPORT / FUNDRAISING
# ===================================
@app.route("/admin/grievances")
@login_required
def admin_grievances():
    try:
        page = request.args.get("page", 1, type=int)
        per_page = 25
        offset = (page - 1) * per_page

        response = supabase.table("grievances") \
            .select("*", count="exact") \
            .order("created_at", desc=True) \
            .range(offset, offset + per_page - 1) \
            .execute()

        class Pagination:
            def __init__(self, items, total, page_num, page_size):
                self.items = items
                self.total = total
                self.page = page_num
                self.per_page = page_size
                self.pages = (total + page_size - 1) // page_size if total else 1
                self.has_prev = page_num > 1
                self.has_next = page_num < self.pages
                self.prev_num = page_num - 1 if self.has_prev else None
                self.next_num = page_num + 1 if self.has_next else None

        grievances = Pagination(response.data or [], response.count or 0, page, per_page)
        return render_template("admin/grievances.html", grievances=grievances)
    except Exception as e:
        app.logger.error(f"Grievances page load failed: {e}")
        flash("Unable to load grievance/support requests.", "error")
        return redirect(url_for("admin_dashboard"))


@app.route("/admin/grievance/<gid>/action", methods=["POST"])
@login_required
def admin_grievance_action(gid):
    gid = db_id(gid)
    new_status = clean_text(request.form.get("status"), 30).lower()
    admin_note = clean_text(request.form.get("admin_note"), 1000, keep_new_lines=True)
    if new_status not in {"open", "in_progress", "resolved", "closed"}:
        flash("Invalid grievance status.", "error")
        return redirect(url_for("admin_grievances"))

    try:
        updated_payload = {
            "status": new_status,
            "admin_note": admin_note,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        try:
            response = supabase.table("grievances").update(updated_payload).eq("id", gid).execute()
        except Exception:
            response = supabase.table("grievances").update({"status": new_status}).eq("id", gid).execute()
        grievance = (response.data or [None])[0]
        if grievance:
            user_id = grievance.get("user_id")
            if user_id:
                create_notification_for_user(
                    db_id(user_id),
                    "Support request updated",
                    f"Your grievance status is now {new_status.replace('_', ' ')}."
                )
            recipient = grievance.get("email")
            if recipient:
                send_email_async(
                    subject="Think.4U Support Request Update",
                    recipients=[recipient],
                    html=f"""
                    <div style='font-family: Arial, sans-serif; line-height: 1.6; color: #0f172a;'>
                        <h2 style='color:#0ea5e9;'>Support Request Update</h2>
                        <p>Your grievance/feedback status is now <strong>{new_status.replace('_', ' ')}</strong>.</p>
                        <p>Thank you for your patience.</p>
                    </div>
                    """
                )
        flash("Grievance updated successfully.", "success")
    except Exception as e:
        app.logger.error(f"Grievance update failed: {e}")
        flash("Unable to update grievance right now.", "error")
    return redirect(url_for("admin_grievances"))


@app.route("/admin/fundraising", methods=["GET", "POST"])
@login_required
def admin_fundraising():
    if request.method == "POST":
        title = clean_text(request.form.get("title"), 200)
        description = clean_text(request.form.get("description"), 2000, keep_new_lines=True)
        try:
            target_amount = float(request.form.get("target_amount", "0"))
        except (TypeError, ValueError):
            target_amount = 0

        if not title or target_amount <= 0:
            flash("Title and valid target amount are required.", "error")
            return redirect(url_for("admin_fundraising"))

        try:
            payload = {
                "title": title,
                "description": description,
                "target_amount": target_amount,
                "raised_amount": 0,
                "status": "active",
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
            try:
                supabase.table("fundraisers").insert(payload).execute()
            except Exception:
                payload.pop("status", None)
                supabase.table("fundraisers").insert(payload).execute()
            flash("Fundraising campaign created.", "success")
        except Exception as e:
            app.logger.error(f"Fundraising create failed: {e}")
            flash("Unable to create fundraising campaign.", "error")

        return redirect(url_for("admin_fundraising"))

    campaigns = []
    try:
        response = supabase.table("fundraisers").select("*").order("created_at", desc=True).limit(100).execute()
        campaigns = response.data or []
    except Exception as e:
        app.logger.warning(f"Fundraising list load failed: {e}")

    return render_template("admin/fundraising.html", campaigns=campaigns)


@app.route("/admin/fundraising/<fid>/update", methods=["POST"])
@login_required
def admin_fundraising_update(fid):
    fid = db_id(fid)
    title = clean_text(request.form.get("title"), 200)
    description = clean_text(request.form.get("description"), 2000, keep_new_lines=True)
    status = clean_text(request.form.get("status"), 20).lower()
    try:
        target_amount = float(request.form.get("target_amount", "0"))
    except (TypeError, ValueError):
        target_amount = 0
    try:
        raised_amount = float(request.form.get("raised_amount", "0"))
    except (TypeError, ValueError):
        raised_amount = 0

    if status not in {"active", "closed", "paused"}:
        status = "active"

    if not title or target_amount <= 0:
        flash("Invalid campaign data.", "error")
        return redirect(url_for("admin_fundraising"))

    try:
        update_payload = {
            "title": title,
            "description": description,
            "target_amount": target_amount,
            "raised_amount": max(0, raised_amount),
            "status": status,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        try:
            supabase.table("fundraisers").update(update_payload).eq("id", fid).execute()
        except Exception:
            update_payload.pop("status", None)
            update_payload.pop("updated_at", None)
            supabase.table("fundraisers").update(update_payload).eq("id", fid).execute()
        flash("Fundraising campaign updated.", "success")
    except Exception as e:
        app.logger.error(f"Fundraising update failed: {e}")
        flash("Unable to update campaign.", "error")
    return redirect(url_for("admin_fundraising"))


@app.route("/admin/fundraising/<fid>/delete", methods=["POST"])
@login_required
def admin_fundraising_delete(fid):
    fid = db_id(fid)
    try:
        supabase.table("fundraisers").delete().eq("id", fid).execute()
        flash("Fundraising campaign deleted.", "success")
    except Exception as e:
        app.logger.error(f"Fundraising delete failed: {e}")
        flash("Unable to delete campaign.", "error")
    return redirect(url_for("admin_fundraising"))


# ===================================
# PROGRAMS ROUTES (Supabase)
# ===================================

@app.route("/program/<program_id>")
def program_detail(program_id):
    """Display program details from Supabase"""
    program_id = db_id(program_id)
    registration = None
    certificate = None
    linked_event = None

    try:
        response = supabase.table('programs').select('*').eq('id', program_id).execute()
        
        if not response.data:
            flash('Program not found', 'error')
            return redirect(url_for('index'))
        
        program = attach_program_image_display_urls([response.data[0]])[0]
        linked_event = ensure_event_for_program(program)

        if current_user.is_authenticated and linked_event and linked_event.get("id") is not None:
            event_id = db_id(linked_event["id"])
            try:
                reg_response = supabase.table("event_participants") \
                    .select("*") \
                    .eq("event_id", event_id) \
                    .eq("user_id", current_db_user_id()) \
                    .limit(1) \
                    .execute()
                registration = (reg_response.data or [None])[0]
                if not registration:
                    fallback_reg = supabase.table("event_participants") \
                        .select("*") \
                        .eq("event_id", event_id) \
                        .eq("email", current_user.email) \
                        .limit(1) \
                        .execute()
                    registration = (fallback_reg.data or [None])[0]
            except Exception:
                registration = None

            try:
                cert_response = supabase.table("event_certificates") \
                    .select("*") \
                    .eq("event_id", event_id) \
                    .eq("user_id", current_db_user_id()) \
                    .limit(1) \
                    .execute()
                certificate = (cert_response.data or [None])[0]
            except Exception:
                certificate = None

        return render_template(
            "program_detail.html",
            program=program,
            linked_event=linked_event,
            registration=registration,
            certificate=certificate
        )
    except Exception as e:
        app.logger.error(f"Error fetching program: {e}")
        flash('Error loading program', 'error')
        return redirect(url_for('index'))


@app.route("/program/<program_id>/register", methods=["POST"])
@login_required
def register_for_program(program_id):
    program_id = db_id(program_id)
    try:
        program_response = supabase.table("programs").select("*").eq("id", program_id).limit(1).execute()
        program_row = (program_response.data or [None])[0]
        if not program_row:
            flash("Program not found.", "error")
            return redirect(url_for("index"))

        linked_event = ensure_event_for_program(program_row)
        if not linked_event or linked_event.get("id") is None:
            flash("Unable to prepare event registration for this program.", "error")
            return redirect(url_for("program_detail", program_id=program_id))

        event_id = db_id(linked_event["id"])

        existing_response = supabase.table("event_participants") \
            .select("id") \
            .eq("event_id", event_id) \
            .eq("user_id", current_db_user_id()) \
            .limit(1) \
            .execute()
        existing_data = existing_response.data or []
        if not existing_data:
            email_existing_response = supabase.table("event_participants") \
                .select("id") \
                .eq("event_id", event_id) \
                .eq("email", current_user.email) \
                .limit(1) \
                .execute()
            existing_data = email_existing_response.data or []

        if existing_data:
            flash("You are already registered for this program event.", "info")
            return redirect(url_for("program_detail", program_id=program_id))

        supabase.table("event_participants").insert({
            "event_id": event_id,
            "user_id": current_db_user_id(),
            "name": clean_text(current_user.name, 120),
            "email": current_user.email,
            "role": current_user.role if current_user.role in {"donor", "volunteer", "both", "admin"} else "donor",
            "status": "registered",
            "created_at": datetime.now(timezone.utc).isoformat(),
        }).execute()

        try:
            supabase.table("event_certificates").upsert({
                "event_id": event_id,
                "user_id": current_db_user_id(),
                "status": "pending",
                "created_at": datetime.now(timezone.utc).isoformat(),
            }, on_conflict="event_id,user_id").execute()
        except Exception as cert_error:
            app.logger.warning(f"Program certificate upsert skipped: {cert_error}")

        create_notification_for_user(
            current_user.id,
            "Program registration confirmed",
            f"You are registered for {program_row.get('title', 'this program')}."
        )
        flash("Program registration successful.", "success")
        return redirect(url_for("program_detail", program_id=program_id))
    except Exception as e:
        app.logger.error(f"Program registration failed: {e}")
        flash("Unable to register for this program right now.", "error")
        return redirect(url_for("program_detail", program_id=program_id))


@app.route("/admin/programs", methods=["GET", "POST"])
@login_required
def admin_programs():
    """Manage programs - supports URL and file upload to Supabase Storage"""
    
    if request.method == "POST":
        title = request.form.get("title", "").strip()
        description = request.form.get("description", "").strip()
        image_url = request.form.get("image_url", "").strip()
        image_file = request.files.get("image")
        
        # Validation
        if not title or not description:
            flash("Title and description are required", "error")
            return redirect(url_for('admin_programs'))
        
        try:
            final_image_url = None
            
            # Handle file upload to Supabase Storage
            if image_file and image_file.filename:
                is_valid, validation_message = validate_image_upload(image_file)
                if not is_valid:
                    flash(validation_message, "error")
                    return redirect(url_for('admin_programs'))

                safe_filename = secure_filename(image_file.filename)
                timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
                name, ext = os.path.splitext(safe_filename)
                unique_filename = f"programs/{name}_{timestamp}{ext}"

                try:
                    file_data = image_file.read()

                    try:
                        supabase.storage.from_('program-images').list()
                    except Exception:
                        try:
                            supabase.storage.create_bucket('program-images', options={'public': True})
                        except Exception as create_error:
                            app.logger.error(f"Could not create storage bucket: {create_error}")
                            flash("Storage bucket not found. Please create 'program-images' bucket in Supabase Storage.", "error")
                            return redirect(url_for('admin_programs'))

                    supabase.storage.from_('program-images').upload(
                        unique_filename,
                        file_data,
                        file_options={"content-type": image_file.content_type, "cacheControl": "31536000"}
                    )

                    final_image_url = supabase.storage.from_('program-images').get_public_url(unique_filename)

                except Exception as storage_error:
                    app.logger.error(f"Supabase storage error: {storage_error}")
                    flash(f"Error uploading image: {str(storage_error)}", "error")
                    return redirect(url_for('admin_programs'))
            
            # Use image URL if no file uploaded
            elif image_url:
                final_image_url = image_url
            
            # Insert into Supabase database
            program_data = {
                "title": title,
                "description": description,
                "image_url": final_image_url,
                "created_at": datetime.now(timezone.utc).isoformat()
            }
            
            response = supabase.table('programs').insert(program_data).execute()
            
            if response.data:
                created_program = response.data[0]
                ensure_event_for_program(created_program)
                app.logger.info(f"Program created: {title}")
                flash("Program created successfully!", "success")
            else:
                flash("Error: No data returned from Supabase", "error")
            
            return redirect(url_for('admin_programs'))
            
        except Exception as e:
            app.logger.error(f"Error creating program: {e}")
            import traceback
            traceback.print_exc()
            flash(f'Error creating program: {str(e)}', 'error')
    
    # GET request - Fetch all programs
    try:
        response = supabase.table('programs').select('*').order('created_at', desc=True).execute()
        programs = response.data if response.data else []
        app.logger.info(f"Loaded {len(programs)} programs")
    except Exception as e:
        app.logger.warning(f"Error fetching programs: {e}")
        programs = []
        flash('Error loading programs', 'error')
    
    return render_template("admin/programs.html", programs=programs)







@app.route("/admin/programs/edit/<pid>", methods=["GET", "POST"])
@login_required
def admin_program_edit(pid):
    """Edit program in Supabase"""
    pid = db_id(pid)
    if not current_user.is_admin:
        return redirect(url_for('index'))

    # Fetch program
    try:
        response = supabase.table('programs').select('*').eq('id', pid).execute()
        
        if not response.data:
            flash('Program not found', 'error')
            return redirect(url_for('admin_programs'))
        
        program = response.data[0]
    except Exception as e:
        app.logger.error(f"Error fetching program: {e}")
        flash('Error loading program', 'error')
        return redirect(url_for('admin_programs'))

    if request.method == "POST":
        title = request.form.get("title")
        description = request.form.get("description")
        image_url = request.form.get("image_url")
        
        try:
            # Update in Supabase
            supabase.table('programs').update({
                "title": title,
                "description": description,
                "image_url": image_url,
                "updated_at": datetime.now(timezone.utc).isoformat()
            }).eq('id', pid).execute()

            linked_event = ensure_event_for_program({
                "id": pid,
                "title": title,
                "description": description,
                "created_at": program.get("created_at")
            })
            if linked_event and linked_event.get("id"):
                try:
                    supabase.table("volunteer_events").update({
                        "title": clean_text(title, 200),
                        "description": clean_text(description, 2000, keep_new_lines=True),
                        "program_id": pid
                    }).eq("id", linked_event["id"]).execute()
                except Exception:
                    supabase.table("volunteer_events").update({
                        "title": clean_text(title, 200),
                        "description": clean_text(description, 2000, keep_new_lines=True)
                    }).eq("id", linked_event["id"]).execute()
             
            flash("Program updated successfully!", "success")
            return redirect(url_for("admin_programs"))
        except Exception as e:
            app.logger.error(f"Error updating program: {e}")
            flash(f'Error updating program: {str(e)}', 'error')

    return render_template("admin/program_edit.html", program=program)


@app.route("/admin/program/<pid>/delete", methods=["POST", "DELETE"])
@login_required
def admin_program_delete(pid):
    """Delete program from Supabase"""
    pid = db_id(pid)

    
    try:
        try:
            supabase.table('volunteer_events').delete().eq('program_id', pid).execute()
        except Exception:
            pass
        supabase.table('programs').delete().eq('id', pid).execute()
        flash("Program deleted successfully!", "success")
    except Exception as e:
        app.logger.error(f"Error deleting program: {e}")
        flash(f'Error deleting program: {str(e)}', 'error')
    
    return redirect(url_for('admin_programs'))



# ------------------------------
# CMS Content Management Routes
# ------------------------------

@app.route("/admin/cms", methods=["GET", "POST"])
@login_required
def admin_cms():
    """Manage website content"""

    
    if request.method == "POST":
        content_id = request.form.get("content_id")
        key = request.form.get("key", "").strip()
        value = request.form.get("value", "").strip()
        
        if not key or not value:
            flash("Key and value are required", "error")
            return redirect(url_for('admin_cms'))
        
        try:
            if content_id:  # Update existing
                response = supabase.table('cms_content').update({
                "key": key,
                "value": value,
                "updated_at": datetime.now(timezone.utc).isoformat()
                }).eq('id', db_id(content_id)).execute()
                flash("Content updated successfully!", "success")
            else:  # Create new
                response = supabase.table('cms_content').upsert({
                "key": key,
                "value": value,
                "updated_at": datetime.now(timezone.utc).isoformat()
                }, on_conflict="key").execute()
                flash("Content added successfully!", "success")
            CMS_CACHE[key] = value
            CMS_CACHE_EXPIRY[key] = int(datetime.now(timezone.utc).timestamp()) + CMS_CACHE_TTL_SECONDS
            
            return redirect(url_for('admin_cms'))
        except Exception as e:
            app.logger.error(f"Error saving content: {e}")
            flash(f"Error: {str(e)}", "error")
    
    # GET - Fetch all content
    try:
        ensure_cms_defaults()
        response = supabase.table('cms_content').select('*').order('created_at', desc=True).execute()
        content_items = response.data if response.data else []
    except Exception as e:
        app.logger.error(f"Error fetching content: {e}")
        content_items = []
        flash("Error loading content", "error")
    
    return render_template("admin/cms.html", content_items=content_items)


@app.route("/admin/cms/delete/<content_id>", methods=["DELETE"])
@login_required
def admin_cms_delete(content_id):
    """Delete CMS content"""
    content_id = db_id(content_id)
    try:
        supabase.table('cms_content').delete().eq('id', content_id).execute()
        return jsonify({"success": True})
    except Exception as e:
        app.logger.error(f"Error deleting content: {e}")
        return jsonify({"error": str(e)}), 500
    
# ------------------------------
# CMS Helper Function
# ------------------------------

def get_cms_content(key, default=""):
    """Get CMS content by key"""
    global CMS_FAILURE_UNTIL
    now_ts = int(datetime.now(timezone.utc).timestamp())

    cached_expiry = CMS_CACHE_EXPIRY.get(key, 0)
    if cached_expiry > now_ts:
        return CMS_CACHE.get(key, default)

    if now_ts < CMS_FAILURE_UNTIL:
        return default

    try:
        response = supabase.table('cms_content').select('value').eq('key', key).execute()
        if response.data and len(response.data) > 0:
            value = response.data[0]['value']
            CMS_CACHE[key] = value
            CMS_CACHE_EXPIRY[key] = now_ts + CMS_CACHE_TTL_SECONDS
            return value
        CMS_CACHE[key] = default
        CMS_CACHE_EXPIRY[key] = now_ts + CMS_CACHE_TTL_SECONDS
    except Exception as e:
        app.logger.warning(f"Error fetching CMS content '{key}': {e}")
        CMS_FAILURE_UNTIL = now_ts + CMS_FAILURE_BACKOFF_SECONDS
    return default


# Make CMS helper available in all templates
@app.context_processor
def inject_cms():
    """Inject CMS helper and other utilities into templates"""
    base_site_url = get_public_site_url()
    try:
        path = request.path
    except Exception:
        path = "/"
    return dict(
        get_cms=get_cms_content,
        csrf_token=generate_csrf_token,
        current_year=datetime.now(timezone.utc).year,
        inactivity_timeout_minutes=max(1, INACTIVITY_TIMEOUT_SECONDS // 60),
        app_version=APP_VERSION,
        site_url=base_site_url,
        canonical_url=f"{base_site_url}{path}",
    )



@app.route("/admin/settings", methods=["GET", "POST"])
@login_required
def admin_settings():
    """Admin settings page"""
    
    if request.method == "POST":
        form_type = request.form.get('form_type')
        
        try:
            if form_type == 'organization':
                # Save organization settings to CMS
                org_data = {
                    'org_name': request.form.get('org_name'),
                    'reg_number': request.form.get('reg_number'),
                    'tax_id': request.form.get('tax_id'),
                    'cert_80g': request.form.get('cert_80g')
                }
                
                for key, value in org_data.items():
                    supabase.table('cms_content').upsert({
                        'key': key,
                        'value': value
                    }).execute()
                
                flash('Organization information updated successfully!', 'success')
            
            elif form_type == 'contact':
                # Save contact settings
                contact_data = {
                    'contact_email': request.form.get('contact_email'),
                    'contact_phone': request.form.get('contact_phone'),
                    'contact_whatsapp': request.form.get('whatsapp'),
                    'contact_address': request.form.get('contact_address')
                }
                
                for key, value in contact_data.items():
                    supabase.table('cms_content').upsert({
                        'key': key,
                        'value': value
                    }).execute()
                
                flash('Contact information updated successfully!', 'success')
            
            elif form_type == 'payment':
                # Save payment settings safely: UPI ID and Razorpay public Key ID
                payment_data = {
                    'razorpay_key': clean_text(request.form.get('razorpay_key'), 80),
                    'upi_id': clean_text(request.form.get('upi_id'), 120)
                }
                
                for key, value in payment_data.items():
                    if value:  # Only save if provided
                        supabase.table('cms_content').upsert({
                            'key': key,
                            'value': value
                        }).execute()

                secret_input = request.form.get('razorpay_secret', '').strip()
                if secret_input and not set(secret_input) <= {'•', '*'}:
                    flash(
                        'Public payment settings saved. Note: Sensitive API secrets (Razorpay Secret, Cashfree Secret Key) are managed securely via server environment variables (RAZOR_KEY_SECRET, CASHFREE_SECRET_KEY) to prevent exposure.',
                        'warning'
                    )
                else:
                    flash('Payment settings updated successfully!', 'success')
            
            elif form_type == 'social':
                # Save social media links
                social_data = {
                    'social_facebook': request.form.get('facebook'),
                    'social_twitter': request.form.get('twitter'),
                    'social_instagram': request.form.get('instagram'),
                    'social_linkedin': request.form.get('linkedin')
                }
                
                for key, value in social_data.items():
                    supabase.table('cms_content').upsert({
                        'key': key,
                        'value': value
                    }).execute()
                
                flash('Social media links updated successfully!', 'success')
            
            elif form_type == 'password':
                flash(
                    'For security reasons, admin passwords are not stored in CMS. Update credentials via environment variables.',
                    'warning'
                )
            elif form_type == "create_admin_user":
                admin_email = normalize_email(request.form.get("admin_email"))
                admin_name = clean_text(request.form.get("admin_name"), 120)
                admin_password = request.form.get("admin_password", "")

                if not admin_email:
                    flash("Please enter a valid admin email.", "error")
                    return redirect(url_for("admin_settings"))
                password_ok, password_error = validate_password_strength(admin_password)
                if not password_ok:
                    flash(password_error, "error")
                    return redirect(url_for("admin_settings"))

                existing_response = supabase.table("users") \
                    .select("id") \
                    .eq("email", admin_email) \
                    .limit(1) \
                    .execute()
                existing_row = (existing_response.data or [None])[0]

                payload = {
                    "email": admin_email,
                    "name": admin_name or "Admin",
                    "password_hash": generate_password_hash(admin_password),
                    "is_admin": True,
                    "role": "admin",
                    "email_verified": True,
                    "created_at": datetime.now(timezone.utc).isoformat(),
                }

                if existing_row:
                    payload.pop("created_at", None)
                    supabase.table("users").update(payload).eq("id", existing_row["id"]).execute()
                    flash("Admin user updated successfully.", "success")
                else:
                    supabase.table("users").insert(payload).execute()
                    flash("Admin user created successfully.", "success")
             
        except Exception as e:
            app.logger.info(f"Error saving settings: {e}")
            flash(f'Error updating settings: {str(e)}', 'error')
        
        return redirect(url_for('admin_settings'))
    
    # GET request - Load settings
    try:
        # Fetch all settings from CMS
        response = supabase.table('cms_content').select('*').execute()
        settings_dict = {item['key']: item['value'] for item in response.data} if response.data else {}
        
        # Organize settings
        org_settings = {
            'name': settings_dict.get('org_name', ''),
            'reg_number': settings_dict.get('reg_number', ''),
            'tax_id': settings_dict.get('tax_id', ''),
            'cert_80g': settings_dict.get('cert_80g', '')
        }
        
        contact_settings = {
            'email': settings_dict.get('contact_email', ''),
            'phone': settings_dict.get('contact_phone', ''),
            'whatsapp': settings_dict.get('contact_whatsapp', ''),
            'address': settings_dict.get('contact_address', '')
        }
        
        payment_settings = {
            'razorpay_key': settings_dict.get('razorpay_key', '') or os.getenv('RAZOR_KEY_ID', ''),
            'razorpay_secret': '••••••••••••••••' if (os.getenv('RAZOR_KEY_SECRET') or settings_dict.get('razorpay_secret')) else '',
            'upi_id': settings_dict.get('upi_id', '') or os.getenv('UPI_VPA', '')
        }
        
        social_settings = {
            'facebook': settings_dict.get('social_facebook', ''),
            'twitter': settings_dict.get('social_twitter', ''),
            'instagram': settings_dict.get('social_instagram', ''),
            'linkedin': settings_dict.get('social_linkedin', '')
        }
        
    except Exception as e:
        app.logger.info(f"Error loading settings: {e}")
        org_settings = {}
        contact_settings = {}
        payment_settings = {}
        social_settings = {}
    
    return render_template("admin/settings.html",
                         org_settings=org_settings,
                         contact_settings=contact_settings,
                         payment_settings=payment_settings,
                         social_settings=social_settings)

def generate_qr(data):
    qr = qrcode.QRCode(
        version=1,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=6,
        border=2,
    )
    qr.add_data(data)
    qr.make(fit=True)

    img = qr.make_image(fill_color="black", back_color="white")

    buf = BytesIO()
    img.save(buf)
    buf.seek(0)

    return base64.b64encode(buf.read()).decode("utf-8")


def amount_to_words(amount):
    return num2words(amount, lang='en_IN').replace('-', ' ').title()


def amount_to_inr_words(amount_paise):
    """Spell an integer paise amount as rupees and paise."""
    paise = int(Decimal(str(amount_paise or 0)))
    rupees, paise_part = divmod(abs(paise), 100)
    if paise_part:
        return f"{amount_to_words(rupees)} Rupees And {amount_to_words(paise_part)} Paise Only"
    return f"{amount_to_words(rupees)} Rupees Only"

# ===================================
# RUN APP
# ===================================
if __name__ == "__main__":
    debug_mode = os.getenv("FLASK_DEBUG", "false").lower() == "true"
    host = os.getenv("FLASK_HOST", "0.0.0.0")
    port = int(os.getenv("PORT", os.getenv("FLASK_PORT", "5000")))
    app.logger.info(
        "Starting Think.4U on %s:%s | debug=%s | enforce_https=%s | secure_cookie=%s | dev_otp_fallback=%s",
        host,
        port,
        debug_mode,
        ENFORCE_HTTPS,
        app.config.get("SESSION_COOKIE_SECURE"),
        DEV_OTP_FALLBACK_ENABLED,
    )
    app.run(debug=debug_mode, host=host, port=port)

