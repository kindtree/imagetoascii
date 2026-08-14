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
from fastapi.responses import FileResponse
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
