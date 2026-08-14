"""
Image-to-ASCII — backend server.

Serves the static site (index.html + assets) AND exposes a single AI image
generation endpoint that proxies APIMart (so the API key stays server-side).

Run:
    pip install -r requirements.txt
    export APIMART_API_KEY=sk-...        # or put it in .env / ~/.config/apimart/api_key
    uvicorn server:app --host 0.0.0.0 --port 8000

Endpoints:
    POST /api/generate   {prompt, size?}  -> {image: "data:image/...;base64,...", prompt}
    GET  /api/health                       -> {ok, model, key_configured}
    GET  /*                                -> static files (index.html at /)
"""
from __future__ import annotations

import base64
import datetime
import hmac
import json
import mimetypes
import os
import sqlite3
import threading
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

# Some slim base images don't register modern image types → served as
# application/octet-stream. Register them so StaticFiles sends correct MIME.
mimetypes.add_type("image/webp", ".webp")
mimetypes.add_type("image/avif", ".avif")

# ---------------------------------------------------------------- config ----
ROOT = Path(__file__).parent.resolve()
API_BASE = "https://api.apimart.ai/v1"
IMAGE_MODEL = os.environ.get("APIMART_IMAGE_MODEL", "gpt-image-2")
POLL_TIMEOUT = float(os.environ.get("APIMART_POLL_TIMEOUT", "180"))
INITIAL_WAIT = float(os.environ.get("APIMART_INITIAL_WAIT", "8"))
POLL_INTERVAL = 4.0

# Prompt engineering: nudge the model toward images that convert to crisp ASCII
# (high local contrast, one clear subject, clean background, bold edges).
ASCII_PROMPT_SUFFIX = (
    " — high contrast, one bold clear subject, strong directional lighting, "
    "clean uncluttered background, sharp well-defined edges and silhouette, "
    "no fine low-contrast texture; composed to read well as ASCII art."
)


def _dotenv() -> dict[str, str]:
    """Parse ./.env once, so local dev only needs the file — not exported vars.

    Servers set real environment variables (Coolify, systemd); those always win.
    """
    out: dict[str, str] = {}
    envf = ROOT / ".env"
    if envf.is_file():
        for line in envf.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    return out


_DOTENV = _dotenv()


def env_value(name: str, default: str = "") -> str:
    """Environment variable first, then ./.env, then the given default.

    An explicitly empty environment variable wins over .env — that is how you
    switch a feature off on a server whose repo still carries a dev .env.
    """
    v = os.environ.get(name)
    if v is not None:
        return v.strip()
    return _DOTENV.get(name, default)


# ----------------------------------------------------------------- quota ----
# AI generation is the only endpoint that costs money, so it gets a per-client
# daily cap. Counters live in SQLite rather than memory: the container runs a
# single uvicorn worker today, but an in-process dict would silently stop
# working the moment we add --workers or a second Coolify replica.
QUOTA_DB = env_value("QUOTA_DB", str(ROOT / "data" / "quota.db"))
DAILY_FREE = int(env_value("DAILY_FREE_GENERATIONS", "3"))
_quota_lock = threading.Lock()


def _quota_db() -> sqlite3.Connection:
    Path(QUOTA_DB).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(QUOTA_DB, timeout=5)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS usage ("
        "  day TEXT NOT NULL,"
        "  ident TEXT NOT NULL,"
        "  n INTEGER NOT NULL DEFAULT 0,"
        "  PRIMARY KEY (day, ident))"
    )
    return conn


def _utc_day() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")


# A Cloudflare Transform Rule stamps every proxied request with this shared
# secret. The origin IP is reachable directly (verified: curl -k -H "Host: ..."
# https://<origin>/ returns 200), so without the stamp anyone could spoof
# CF-Connecting-IP and mint themselves a fresh quota bucket per request.
ORIGIN_VERIFY_SECRET = env_value("ORIGIN_VERIFY_SECRET")


def via_cloudflare(request: Request) -> bool:
    """True when the request carries the stamp only our Cloudflare zone adds."""
    if not ORIGIN_VERIFY_SECRET:
        return True          # not configured yet — behave exactly as before
    return hmac.compare_digest(
        request.headers.get("x-origin-verify", ""), ORIGIN_VERIFY_SECRET
    )


def client_ident(request: Request) -> str:
    """The identity a daily quota is counted against.

    Cloudflare fronts this site, so request.client.host is an edge node — using
    it would bucket every visitor worldwide into one counter. CF-Connecting-IP
    carries the real client, but only as long as the request actually came
    through Cloudflare; on a direct hit it is just attacker-supplied text.
    """
    if via_cloudflare(request):
        cf = request.headers.get("cf-connecting-ip")
        if cf:
            return cf.strip()
        xff = request.headers.get("x-forwarded-for", "")
        if xff:
            return xff.split(",")[0].strip()
        return request.client.host if request.client else "unknown"

    # Bypassed Cloudflare: trust nothing in the headers. Everyone arriving this
    # way shares one bucket, so the whole bypass is worth DAILY_FREE per day
    # instead of DAILY_FREE per forged IP.
    return "direct-origin"


def quota_consume(ident: str) -> tuple[bool, int]:
    """Take one unit off today's allowance. Returns (allowed, remaining).

    The check and the increment are one statement on purpose. A SELECT followed
    by an INSERT leaves a window where two requests both read "2 used" and both
    write "3" — harmless with one worker, real the moment we add a replica.
    """
    day = _utc_day()
    with _quota_lock, closing(_quota_db()) as conn, conn:
        cur = conn.execute(
            "INSERT INTO usage (day, ident, n) VALUES (?, ?, 1) "
            "ON CONFLICT (day, ident) DO UPDATE SET n = n + 1 "
            "WHERE usage.n < ?",
            (day, ident, DAILY_FREE),
        )
        if cur.rowcount == 0:          # conflict hit and the guard rejected it
            return False, 0
        row = conn.execute(
            "SELECT n FROM usage WHERE day = ? AND ident = ?", (day, ident)
        ).fetchone()
        return True, max(DAILY_FREE - (row[0] if row else DAILY_FREE), 0)


def quota_refund(ident: str) -> None:
    """Give the unit back when the request never reached the image model."""
    day = _utc_day()
    with _quota_lock, closing(_quota_db()) as conn, conn:
        conn.execute(
            "UPDATE usage SET n = MAX(n - 1, 0) WHERE day = ? AND ident = ?",
            (day, ident),
        )


def quota_remaining(ident: str) -> int:
    day = _utc_day()
    with _quota_lock, closing(_quota_db()) as conn:
        row = conn.execute(
            "SELECT n FROM usage WHERE day = ? AND ident = ?", (day, ident)
        ).fetchone()
    return max(DAILY_FREE - (row[0] if row else 0), 0)


def seconds_until_utc_midnight() -> int:
    now = datetime.datetime.now(datetime.timezone.utc)
    tomorrow = (now + datetime.timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return int((tomorrow - now).total_seconds())


# ------------------------------------------------------------------ auth ----
# Google is the only identity provider on purpose. Supporting passwords would
# drag in storage, reset flows, verification mail and credential-stuffing
# defence — which is the actual bulk of an auth system, none of it differentiating.
GOOGLE_CLIENT_ID = env_value("GOOGLE_CLIENT_ID")
GOOGLE_CLIENT_SECRET = env_value("GOOGLE_CLIENT_SECRET")
GOOGLE_REDIRECT_URI = env_value(
    "GOOGLE_REDIRECT_URI", "https://imagetoascii.app/api/auth/google/callback"
)
GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"

# Signing key for session cookies. Generated per boot when unset, which means
# a restart logs everyone out — fine before the secret is configured, not after.
SESSION_SECRET = env_value("SESSION_SECRET") or base64.b64encode(os.urandom(32)).decode()
SESSION_COOKIE = "ia_session"
SESSION_MAX_AGE = 60 * 60 * 24 * 30
STATE_COOKIE = "ia_oauth_state"

USER_DB = env_value("USER_DB", str(ROOT / "data" / "app.db"))


def _user_db() -> sqlite3.Connection:
    Path(USER_DB).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(USER_DB, timeout=5)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS app_user ("
        "  id TEXT PRIMARY KEY,"
        "  email TEXT NOT NULL UNIQUE,"
        # Google's stable subject id. Emails change hands; sub does not, so it
        # is the join key even though email is what people recognise.
        "  google_sub TEXT NOT NULL UNIQUE,"
        "  name TEXT,"
        "  image TEXT,"
        "  created_at TEXT NOT NULL,"
        "  last_login_at TEXT)"
    )
    return conn


def _sign(value: str) -> str:
    mac = hmac.new(SESSION_SECRET.encode(), value.encode(), "sha256").hexdigest()[:32]
    return f"{value}.{mac}"


def _unsign(signed: str) -> str | None:
    if not signed or "." not in signed:
        return None
    value, _, mac = signed.rpartition(".")
    expected = hmac.new(SESSION_SECRET.encode(), value.encode(), "sha256").hexdigest()[:32]
    return value if hmac.compare_digest(mac, expected) else None


def current_user(request: Request) -> dict | None:
    raw = _unsign(request.cookies.get(SESSION_COOKIE, ""))
    if not raw:
        return None
    user_id, _, issued = raw.partition("|")
    try:
        if int(issued) + SESSION_MAX_AGE < int(datetime.datetime.now().timestamp()):
            return None
    except ValueError:
        return None
    with closing(_user_db()) as conn:
        row = conn.execute(
            "SELECT id, email, name, image FROM app_user WHERE id = ?", (user_id,)
        ).fetchone()
    if not row:
        return None
    return {"id": row[0], "email": row[1], "name": row[2], "image": row[3]}


def upsert_user(sub: str, email: str, name: str, image: str) -> str:
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with closing(_user_db()) as conn, conn:
        row = conn.execute(
            "SELECT id FROM app_user WHERE google_sub = ?", (sub,)
        ).fetchone()
        if row:
            conn.execute(
                "UPDATE app_user SET email = ?, name = ?, image = ?, last_login_at = ? WHERE id = ?",
                (email, name, image, now, row[0]),
            )
            user_id, is_new = row[0], False
        else:
            user_id = base64.urlsafe_b64encode(os.urandom(12)).decode().rstrip("=")
            conn.execute(
                "INSERT INTO app_user (id, email, google_sub, name, image, created_at, last_login_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (user_id, email, sub, name, image, now, now),
            )
            is_new = True
    if is_new and REGISTER_GIFT > 0:
        # Outside the transaction above: credits_add opens its own connection,
        # and nesting them on the same sqlite file would deadlock on the lock.
        credits_add(user_id, REGISTER_GIFT, "REGISTER_GIFT", "Welcome credits")
    return user_id


# --------------------------------------------------------------- credits ----
# Ledger design follows MkSaaS's schema (invoice_id UNIQUE for webhook
# idempotency, remaining_amount per lot for FIFO) but NOT its consumeCredits,
# which reads the balance, updates lots, re-reads and writes back what it read
# with no transaction or lock. Two concurrent requests both pass that check and
# the second write clobbers the first, so one credit buys two actions. The
# atomic conditional debit below is the same shape as quota_consume above,
# which was load-tested at 40 threads for exactly 3 grants.
REGISTER_GIFT = int(env_value("REGISTER_GIFT_CREDITS", "10"))
GENERATE_COST = int(env_value("GENERATE_COST_CREDITS", "1"))

# Paid tier = scale, not format. A single export in any format stays free, so
# the homepage's "free, no signup" promise and the SEO landing pages keep
# working; what costs credits is doing it twenty times at once (batch) or at
# print resolution (4x).
BATCH_COST = int(env_value("BATCH_COST_CREDITS", "1"))        # per image
HIRES_COST = int(env_value("HIRES_COST_CREDITS", "1"))        # per export
BATCH_MAX = int(env_value("BATCH_MAX_IMAGES", "50"))

# Off by default, and it must stay off until Stripe is in live mode. Charging
# for exports while checkout can only take test cards walks the visitor into a
# dead end: spend the ten welcome credits, then find no way to buy more. Flip
# EXPORT_PAYWALL=1 in the same change that ships the live keys.
PAYWALL_ON = env_value("EXPORT_PAYWALL", "") == "1"
_credit_lock = threading.Lock()


def _credit_db() -> sqlite3.Connection:
    conn = _user_db()
    conn.execute(
        "CREATE TABLE IF NOT EXISTS user_credit ("
        "  user_id TEXT PRIMARY KEY,"
        "  current_credits INTEGER NOT NULL DEFAULT 0,"
        "  updated_at TEXT NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS credit_transaction ("
        "  id TEXT PRIMARY KEY,"
        "  user_id TEXT NOT NULL,"
        "  type TEXT NOT NULL,"
        "  amount INTEGER NOT NULL,"
        "  remaining_amount INTEGER,"
        "  description TEXT,"
        "  invoice_id TEXT,"
        "  expiration_date TEXT,"
        "  created_at TEXT NOT NULL)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ct_user_fifo "
        "ON credit_transaction (user_id, expiration_date, created_at)"
    )
    return conn


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def credits_balance(user_id: str) -> int:
    with closing(_credit_db()) as conn:
        row = conn.execute(
            "SELECT current_credits FROM user_credit WHERE user_id = ?", (user_id,)
        ).fetchone()
    return row[0] if row else 0


def credits_add(user_id: str, amount: int, ctype: str, description: str = "",
                invoice_id: str | None = None, expires_days: int | None = None) -> None:
    """Credit an account and open a new lot for FIFO consumption."""
    if amount <= 0:
        return
    expiry = None
    if expires_days:
        expiry = (datetime.datetime.now(datetime.timezone.utc)
                  + datetime.timedelta(days=expires_days)).isoformat()
    with _credit_lock, closing(_credit_db()) as conn, conn:
        conn.execute(
            "INSERT INTO user_credit (user_id, current_credits, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT (user_id) DO UPDATE SET "
            "  current_credits = current_credits + excluded.current_credits, updated_at = excluded.updated_at",
            (user_id, amount, _now_iso()),
        )
        conn.execute(
            "INSERT INTO credit_transaction "
            "(id, user_id, type, amount, remaining_amount, description, invoice_id, expiration_date, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (base64.urlsafe_b64encode(os.urandom(12)).decode().rstrip("="),
             user_id, ctype, amount, amount, description, invoice_id, expiry, _now_iso()),
        )


def credits_consume(user_id: str, amount: int, description: str) -> bool:
    """Atomic debit. False when the balance is short; never partially spends."""
    if amount <= 0:
        return True
    now = _now_iso()
    with _credit_lock, closing(_credit_db()) as conn, conn:
        cur = conn.execute(
            "UPDATE user_credit SET current_credits = current_credits - ?, updated_at = ? "
            "WHERE user_id = ? AND current_credits >= ?",
            (amount, now, user_id, amount),
        )
        if cur.rowcount == 0:
            return False

        # Allocate against the oldest unexpired lots first.
        rows = conn.execute(
            "SELECT id, remaining_amount FROM credit_transaction "
            " WHERE user_id = ? AND remaining_amount > 0 "
            "   AND (expiration_date IS NULL OR expiration_date > ?) "
            " ORDER BY expiration_date IS NULL, expiration_date, created_at",
            (user_id, now),
        ).fetchall()

        left = amount
        for tx_id, remaining in rows:
            if left <= 0:
                break
            take = min(remaining, left)
            conn.execute(
                "UPDATE credit_transaction SET remaining_amount = remaining_amount - ? WHERE id = ?",
                (take, tx_id),
            )
            left -= take

        if left > 0:
            # The balance row and the lots disagree. Put the money back rather
            # than hand out credits no lot backs, and make the inconsistency loud.
            conn.execute(
                "UPDATE user_credit SET current_credits = current_credits + ? WHERE user_id = ?",
                (amount, user_id),
            )
            print(f"[credits] ledger inconsistent for {user_id}: short by {left}")
            return False

        conn.execute(
            "INSERT INTO credit_transaction (id, user_id, type, amount, description, created_at) "
            "VALUES (?, ?, 'USAGE', ?, ?, ?)",
            (base64.urlsafe_b64encode(os.urandom(12)).decode().rstrip("="),
             user_id, -amount, description, now),
        )
    return True


def credits_refund(user_id: str, amount: int, description: str) -> None:
    """Give credits back when the paid action never happened."""
    credits_add(user_id, amount, "REFUND", description)


# ---------------------------------------------------------------- stripe ----
# No SDK: a Checkout Session is a form POST and signature verification is plain
# HMAC-SHA256, both of which the standard library covers. Keeps this file's
# zero-dependency property intact.
STRIPE_SECRET_KEY = env_value("STRIPE_SECRET_KEY")
STRIPE_WEBHOOK_SECRET = env_value("STRIPE_WEBHOOK_SECRET")
STRIPE_API = "https://api.stripe.com/v1"
SITE_URL = env_value("SITE_URL", "https://imagetoascii.app")

# price_id -> credits granted. Set from env so prices can change without a deploy.
CREDIT_PACKS = {
    env_value("STRIPE_PRICE_SMALL"): int(env_value("STRIPE_PACK_SMALL_CREDITS", "50")),
    env_value("STRIPE_PRICE_LARGE"): int(env_value("STRIPE_PACK_LARGE_CREDITS", "200")),
}
CREDIT_PACKS.pop("", None)

# Stripe retries a failed delivery for up to three days, and may send the same
# event twice even on success, so duplicate arrivals are normal traffic rather
# than an anomaly. Three independent guards, because double-crediting is
# indistinguishable from giving money away.
def _billing_db() -> sqlite3.Connection:
    conn = _user_db()
    conn.execute(
        "CREATE TABLE IF NOT EXISTS webhook_event ("
        "  event_id TEXT PRIMARY KEY,"
        "  provider TEXT NOT NULL,"
        "  processed_at TEXT NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS payment ("
        "  id TEXT PRIMARY KEY,"
        "  user_id TEXT NOT NULL,"
        "  provider TEXT NOT NULL,"
        "  scene TEXT NOT NULL,"
        "  price_id TEXT,"
        "  session_id TEXT,"
        "  invoice_id TEXT UNIQUE,"      # <- the last line of defence
        "  amount_total INTEGER,"
        "  currency TEXT,"
        "  status TEXT NOT NULL,"
        "  created_at TEXT NOT NULL)"
    )
    return conn


def _stripe_post(path: str, fields: list[tuple[str, str]]) -> dict:
    """POST to Stripe. Fields are a list, not a dict: Stripe's nested syntax
    (line_items[0][price]) repeats keys, which a dict cannot express."""
    if not STRIPE_SECRET_KEY:
        raise HTTPException(503, "Payments are not configured on this server.")
    body = urllib.parse.urlencode(fields).encode()
    req = urllib.request.Request(
        STRIPE_API + path, data=body, method="POST",
        headers={
            "Authorization": "Bearer " + STRIPE_SECRET_KEY,
            "Content-Type": "application/x-www-form-urlencoded",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:300]
        print(f"[stripe] {path} failed: {detail}")
        raise HTTPException(502, "Payment provider rejected the request.")


def verify_stripe_signature(payload: bytes, header: str, tolerance: int = 300) -> bool:
    """Verify a Stripe-Signature header.

    Header shape: t=<unix>,v1=<hex>[,v1=<hex>][,v0=<hex>]
    signed_payload = "<t>.<raw body>", HMAC-SHA256 keyed with the endpoint secret.

    Only v1 is honoured — v0 exists for test fixtures and accepting any scheme
    would be a downgrade attack. Several v1 values can be present while a secret
    is being rolled, so any match counts. The timestamp is inside the signed
    material, so an attacker cannot move it; comparing it against now() is what
    stops a captured-and-replayed payload.
    """
    if not STRIPE_WEBHOOK_SECRET:
        return False
    ts = None
    sigs: list[str] = []
    for part in header.split(","):
        key, _, value = part.strip().partition("=")
        if key == "t":
            ts = value
        elif key == "v1":
            sigs.append(value)
    if not ts or not sigs:
        return False
    try:
        age = abs(int(datetime.datetime.now(datetime.timezone.utc).timestamp()) - int(ts))
    except ValueError:
        return False
    if age > tolerance:
        return False
    signed = ts.encode() + b"." + payload
    expected = hmac.new(STRIPE_WEBHOOK_SECRET.encode(), signed, "sha256").hexdigest()
    return any(hmac.compare_digest(expected, s) for s in sigs)


# ------------------------------------------------------------- turnstile ----
TURNSTILE_SECRET = env_value("TURNSTILE_SECRET")
# The site key is public by design (it ships in the HTML); only the secret is
# sensitive. Served to the client via /api/quota so there is one source of truth.
TURNSTILE_SITEKEY = env_value("TURNSTILE_SITEKEY", "0x4AAAAAAEO6rNW_4hk-IdMa")
TURNSTILE_VERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
# Fail-open while we watch the logs for a week: a Cloudflare outage should not
# take AI generation down with it. Flip to "0" to start rejecting on error.
TURNSTILE_FAIL_OPEN = env_value("TURNSTILE_FAIL_OPEN", "1") == "1"


if not TURNSTILE_SECRET:
    print(
        "[turnstile] WARNING: TURNSTILE_SECRET is not set — human verification "
        "is DISABLED. The daily quota keys off CF-Connecting-IP, which a direct "
        "caller can spoof, so AI generation is effectively unprotected."
    )


def verify_turnstile(token: str, ip: str) -> bool:
    """Validate a Turnstile token. No secret configured (local dev) -> allow."""
    if not TURNSTILE_SECRET:
        return True
    if not token:
        return False
    body = urllib.parse.urlencode(
        {"secret": TURNSTILE_SECRET, "response": token, "remoteip": ip}
    ).encode()
    req = urllib.request.Request(TURNSTILE_VERIFY_URL, data=body, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return bool(json.loads(resp.read()).get("success"))
    except Exception as exc:  # network blip, Cloudflare outage, malformed body
        print(f"[turnstile] verification error: {exc}")
        return TURNSTILE_FAIL_OPEN


def resolve_api_key() -> str | None:
    """Env var first (server deploy), then project .env, then the apimart CLI config."""
    k = os.environ.get("APIMART_API_KEY")
    if k:
        return k.strip()
    envf = ROOT / ".env"
    if envf.is_file():
        for line in envf.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("APIMART_API_KEY="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    cfg = Path.home() / ".config" / "apimart" / "api_key"
    if cfg.is_file():
        return cfg.read_text(encoding="utf-8").strip()
    return None


# ------------------------------------------------------------ apimart ----
def _auth(key: str) -> dict:
    return {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "image-to-ascii/1.0",
    }


def _post(path: str, key: str, body: dict) -> dict:
    req = urllib.request.Request(
        API_BASE + path, data=json.dumps(body).encode(), method="POST", headers=_auth(key)
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read())


def _get(path: str, key: str) -> dict:
    req = urllib.request.Request(API_BASE + path, method="GET", headers=_auth(key))
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read())


def _download(url: str) -> tuple[bytes, str]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (compatible; image-to-ascii/1.0)",
            "Accept": "image/*,*/*;q=0.8",
        },
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        ctype = resp.headers.get("Content-Type", "image/png").split(";")[0].strip()
        return resp.read(), ctype


def apimart_submit(prompt: str, size: str) -> str:
    """Submit a generation task and return the APIMart task_id immediately (no blocking)."""
    key = resolve_api_key()
    if not key:
        raise HTTPException(500, "APIMART_API_KEY is not configured on the server.")
    body: dict = {"model": IMAGE_MODEL, "prompt": prompt + ASCII_PROMPT_SUFFIX}
    if size:
        body["size"] = size
    try:
        resp = _post("/images/generations", key, body)
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")
        raise HTTPException(e.code, f"APIMart submit failed: {detail}")
    data = resp.get("data") or []
    task_id = data[0].get("task_id") if data else None
    if not task_id:
        raise HTTPException(502, f"APIMart returned no task_id: {json.dumps(resp)[:400]}")
    return task_id


def apimart_poll_once(task_id: str) -> dict:
    """Poll a task ONCE (fast). Returns {status, image?|error?} — never blocks."""
    key = resolve_api_key()
    if not key:
        raise HTTPException(500, "APIMART_API_KEY is not configured on the server.")
    try:
        r = _get(f"/tasks/{urllib.parse.quote(task_id)}", key)
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")
        raise HTTPException(e.code, f"APIMart poll failed: {detail}")
    d = r.get("data") or {}
    if isinstance(d, list):
        d = d[0] if d else {}
    status = d.get("status")
    if status == "completed":
        images = (d.get("result") or {}).get("images") or []
        urls: list[str] = []
        for img in images:
            if not isinstance(img, dict):
                continue
            u = img.get("url")
            if isinstance(u, str):
                urls.append(u)
            elif isinstance(u, list):
                urls.extend(x for x in u if isinstance(x, str))
        if not urls:
            raise HTTPException(502, "APIMart completed but returned no image URL.")
        img_bytes, ctype = _download(urls[0])
        b64 = base64.b64encode(img_bytes).decode()
        return {"status": "completed", "image": f"data:{ctype};base64,{b64}"}
    if status == "failed":
        err = (d.get("error") or {}).get("message") or json.dumps(r)[:300]
        return {"status": "failed", "error": err}
    return {"status": "processing"}


# ---------------------------------------------------------------- app ----
app = FastAPI(title="Image to ASCII")


@app.middleware("http")
async def _cache_control(request, call_next):
    """Tell Cloudflare/browser to revalidate the app shell + scripts so a new
    deploy is never served stale from cache. Static images still cache normally."""
    resp = await call_next(request)
    path = request.url.path
    if path == "/" or path.endswith((".html", ".js", ".css")):
        resp.headers["Cache-Control"] = "no-cache, must-revalidate"
    return resp


class GenerateRequest(BaseModel):
    prompt: str
    size: str | None = "1:1"
    turnstile_token: str | None = None


@app.get("/api/health")
def health():
    return {"ok": True, "model": IMAGE_MODEL, "key_configured": bool(resolve_api_key())}


@app.get("/api/quota")
def quota(request: Request):
    """What the UI shows before the user spends anything."""
    return {
        "remaining": quota_remaining(client_ident(request)),
        "limit": DAILY_FREE,
        "resets_in": seconds_until_utc_midnight(),
        "turnstile_sitekey": TURNSTILE_SITEKEY,
        # Diagnostics. Booleans only — never the secret itself.
        #   origin_stamped  : the header arrived at all
        #   origin_verified : ...and its value matched, i.e. this request really
        #                     came through our Cloudflare zone
        "origin_stamped": "x-origin-verify" in request.headers,
        "origin_verified": via_cloudflare(request),
    }


@app.post("/api/generate")
def generate(req: GenerateRequest, request: Request):
    """Async: submit to APIMart and return a task_id immediately (short request,
    never hits Cloudflare's ~100s proxy timeout). The client polls /api/status."""
    prompt = (req.prompt or "").strip()
    if not prompt:
        raise HTTPException(400, "A prompt is required.")
    if len(prompt) > 1000:
        raise HTTPException(400, "Prompt too long (max 1000 chars).")

    ident = client_ident(request)
    if not verify_turnstile(req.turnstile_token or "", ident):
        raise HTTPException(403, "Human verification failed. Reload the page and try again.")

    # Signed-in visitors spend credits; everyone else keeps the anonymous daily
    # allowance exactly as before. The anonymous path is untouched on purpose —
    # the homepage promises unlimited free conversion and no signup.
    user = current_user(request)
    if user:
        if not credits_consume(user["id"], GENERATE_COST, "AI image generation"):
            raise HTTPException(
                402,
                f"Not enough credits — this costs {GENERATE_COST}. "
                f"You have {credits_balance(user['id'])}.",
            )
        try:
            task_id = apimart_submit(prompt, req.size or "1:1")
        except Exception:
            credits_refund(user["id"], GENERATE_COST, "Generation failed upstream")
            raise
        return {"task_id": task_id, "credits": credits_balance(user["id"])}

    allowed, remaining = quota_consume(ident)
    if not allowed:
        raise HTTPException(
            429,
            f"Daily free limit reached ({DAILY_FREE} AI images per day). "
            f"Resets in {seconds_until_utc_midnight() // 3600 + 1}h.",
        )

    # Refund the unit if the request never made it to the image model — a
    # server-side failure must not cost the visitor one of their three.
    try:
        task_id = apimart_submit(prompt, req.size or "1:1")
    except Exception:
        quota_refund(ident)
        raise

    return {"task_id": task_id, "remaining": remaining}


@app.get("/api/status/{task_id}")
def status(task_id: str):
    """Fast, non-blocking poll. → {status:'processing'} or {status:'completed',image}
    or {status:'failed',error}. Each call returns in well under a second."""
    return apimart_poll_once(task_id)


@app.get("/api/auth/google")
def auth_google_start():
    """Kick off the OAuth dance."""
    if not GOOGLE_CLIENT_ID:
        raise HTTPException(503, "Google sign-in is not configured on this server.")
    state = base64.urlsafe_b64encode(os.urandom(18)).decode().rstrip("=")
    params = urllib.parse.urlencode({
        "client_id": GOOGLE_CLIENT_ID,
        "redirect_uri": GOOGLE_REDIRECT_URI,
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "prompt": "select_account",
    })
    resp = RedirectResponse(f"{GOOGLE_AUTH_URL}?{params}", status_code=302)
    # The state is echoed back by Google; comparing it to this cookie is what
    # stops an attacker from feeding us a code they obtained elsewhere.
    resp.set_cookie(
        STATE_COOKIE, _sign(state), max_age=600, httponly=True,
        secure=True, samesite="lax", path="/",
    )
    return resp


@app.get("/api/auth/google/callback")
def auth_google_callback(request: Request, code: str = "", state: str = ""):
    expected = _unsign(request.cookies.get(STATE_COOKIE, ""))
    if not code or not state or not expected or not hmac.compare_digest(state, expected):
        raise HTTPException(400, "Sign-in could not be verified. Start again from the site.")

    body = urllib.parse.urlencode({
        "code": code,
        "client_id": GOOGLE_CLIENT_ID,
        "client_secret": GOOGLE_CLIENT_SECRET,
        "redirect_uri": GOOGLE_REDIRECT_URI,
        "grant_type": "authorization_code",
    }).encode()
    try:
        req = urllib.request.Request(GOOGLE_TOKEN_URL, data=body, method="POST")
        with urllib.request.urlopen(req, timeout=20) as r:
            tokens = json.loads(r.read())
        info_req = urllib.request.Request(
            GOOGLE_USERINFO_URL,
            headers={"Authorization": "Bearer " + tokens["access_token"]},
        )
        with urllib.request.urlopen(info_req, timeout=20) as r:
            info = json.loads(r.read())
    except Exception as exc:
        print(f"[auth] google exchange failed: {exc}")
        raise HTTPException(502, "Google sign-in failed. Try again.")

    if not info.get("email_verified", True):
        raise HTTPException(403, "That Google account has an unverified email.")

    user_id = upsert_user(
        info["sub"], info.get("email", ""), info.get("name", ""), info.get("picture", "")
    )
    issued = int(datetime.datetime.now().timestamp())
    resp = RedirectResponse("/?signed_in=1", status_code=302)
    resp.set_cookie(
        SESSION_COOKIE, _sign(f"{user_id}|{issued}"), max_age=SESSION_MAX_AGE,
        httponly=True, secure=True, samesite="lax", path="/",
    )
    resp.delete_cookie(STATE_COOKIE, path="/")
    return resp


class CheckoutRequest(BaseModel):
    price_id: str


@app.post("/api/checkout/credits")
def checkout_credits(req: CheckoutRequest, request: Request):
    """Hand the visitor a Stripe-hosted payment page."""
    user = current_user(request)
    if not user:
        raise HTTPException(401, "Sign in before buying credits.")
    credits = CREDIT_PACKS.get(req.price_id)
    if not credits:
        raise HTTPException(400, "Unknown credit pack.")

    session = _stripe_post("/checkout/sessions", [
        ("mode", "payment"),
        ("line_items[0][price]", req.price_id),
        ("line_items[0][quantity]", "1"),
        ("success_url", f"{SITE_URL}/?purchase=success"),
        ("cancel_url", f"{SITE_URL}/?purchase=cancelled"),
        ("customer_email", user["email"]),
        # Carried back on the webhook. client_reference_id survives even if
        # metadata is stripped, so the user is identifiable either way.
        ("client_reference_id", user["id"]),
        ("metadata[user_id]", user["id"]),
        ("metadata[credits]", str(credits)),
        ("metadata[price_id]", req.price_id),
    ])
    return {"url": session.get("url"), "session_id": session.get("id")}


@app.post("/api/webhooks/stripe")
async def stripe_webhook(request: Request):
    # Raw bytes, not a parsed-and-re-serialised body: any reformatting changes
    # the signed material and verification fails.
    payload = await request.body()
    if not verify_stripe_signature(payload, request.headers.get("stripe-signature", "")):
        raise HTTPException(400, "Invalid signature.")

    event = json.loads(payload)
    event_id = event.get("id", "")

    # Guard 2: the same event id never gets processed twice.
    with closing(_billing_db()) as conn, conn:
        try:
            conn.execute(
                "INSERT INTO webhook_event (event_id, provider, processed_at) VALUES (?, 'stripe', ?)",
                (event_id, _now_iso()),
            )
        except sqlite3.IntegrityError:
            return {"ok": True, "duplicate": True}

    if event.get("type") != "checkout.session.completed":
        return {"ok": True, "ignored": event.get("type")}

    obj = (event.get("data") or {}).get("object") or {}
    if obj.get("payment_status") != "paid":
        return {"ok": True, "unpaid": True}

    meta = obj.get("metadata") or {}
    user_id = meta.get("user_id") or obj.get("client_reference_id") or ""
    credits = int(meta.get("credits") or 0)
    invoice_id = obj.get("payment_intent") or obj.get("id") or ""
    if not user_id or credits <= 0:
        print(f"[stripe] session {obj.get('id')} lacks user/credits metadata")
        return {"ok": True, "skipped": "missing metadata"}

    # Guard 3: invoice_id is UNIQUE. Even if both guards above were bypassed,
    # the ledger refuses to record the same payment twice.
    with closing(_billing_db()) as conn, conn:
        try:
            conn.execute(
                "INSERT INTO payment (id, user_id, provider, scene, price_id, session_id, "
                "invoice_id, amount_total, currency, status, created_at) "
                "VALUES (?, ?, 'stripe', 'credit', ?, ?, ?, ?, ?, 'paid', ?)",
                (base64.urlsafe_b64encode(os.urandom(12)).decode().rstrip("="),
                 user_id, meta.get("price_id", ""), obj.get("id", ""), invoice_id,
                 obj.get("amount_total"), obj.get("currency"), _now_iso()),
            )
        except sqlite3.IntegrityError:
            return {"ok": True, "duplicate_invoice": True}

    credits_add(user_id, credits, "PURCHASE", f"Credit pack ({credits})", invoice_id=invoice_id)
    print(f"[stripe] credited {credits} to {user_id} for {invoice_id}")
    return {"ok": True, "credited": credits}


class ExportRequest(BaseModel):
    kind: str
    count: int = 1


@app.post("/api/export/authorize")
def export_authorize(req: ExportRequest, request: Request):
    """Charge for a scale export and report the new balance.

    Metering, not enforcement. The whole ASCII engine runs in the browser
    because the homepage promises nothing is ever uploaded, so anyone reading
    the source can call the export functions directly and skip this. Moving the
    work server-side would buy real enforcement at the cost of that promise —
    the wrong trade for a tool whose main selling point is privacy. So this
    bills the honest path and leaves the bypass open, deliberately.
    """
    # Belt and braces: a cached copy of the old JS must not be able to bill
    # anyone after the paywall has been switched back off.
    if not PAYWALL_ON:
        return {"ok": True, "spent": 0, "credits": None, "paywall": False}

    user = current_user(request)
    if not user:
        raise HTTPException(401, "Sign in to use batch and 4x export.")

    if req.kind == "batch":
        if req.count < 1 or req.count > BATCH_MAX:
            raise HTTPException(400, f"Batch size must be 1-{BATCH_MAX} images.")
        cost, what = BATCH_COST * req.count, f"Batch export ({req.count} images)"
    elif req.kind == "hires":
        cost, what = HIRES_COST, "4x hi-res export"
    else:
        raise HTTPException(400, "Unknown export kind.")

    if not credits_consume(user["id"], cost, what):
        raise HTTPException(
            402,
            f"Not enough credits — this costs {cost}. "
            f"You have {credits_balance(user['id'])}.",
        )
    return {"ok": True, "spent": cost, "credits": credits_balance(user["id"])}


@app.get("/api/me")
def api_me(request: Request):
    user = current_user(request)
    return {
        "signed_in": bool(user),
        "user": user,
        "credits": credits_balance(user["id"]) if user else None,
        "google_configured": bool(GOOGLE_CLIENT_ID),
        # The UI prices the buttons from these rather than hard-coding numbers
        # that would drift the moment an env var changes.
        "paywall": PAYWALL_ON,
        "costs": {"batch_per_image": BATCH_COST, "hires": HIRES_COST, "batch_max": BATCH_MAX},
        "packs": [
            {"price_id": pid, "credits": n}
            for pid, n in sorted(CREDIT_PACKS.items(), key=lambda kv: kv[1])
        ],
    }


@app.post("/api/auth/logout")
def auth_logout():
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(SESSION_COOKIE, path="/")
    return resp


# Extensionless URLs for the content pages. StaticFiles(html=True) only
# resolves directory indexes — it will not append .html — so each clean URL
# needs its own route, declared before the mount below which otherwise
# swallows everything. Listed explicitly rather than matched with "/{page}":
# a catch-all at the root would also intercept /favicon.ico and every asset.
CLEAN_URL_PAGES = (
    "text-to-ascii-art",
    "image-to-ascii-python",
    "ascii-art-for-readme",
)


def _register_page(slug: str) -> None:
    @app.get(f"/{slug}", name=f"page_{slug.replace('-', '_')}")
    def _serve() -> FileResponse:
        return FileResponse(ROOT / f"{slug}.html")


for _slug in CLEAN_URL_PAGES:
    _register_page(_slug)


# Static site LAST so /api/* wins. html=True serves index.html at "/".
app.mount("/", StaticFiles(directory=str(ROOT), html=True), name="static")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
