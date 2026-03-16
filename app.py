"""
LinkedIn Post Automation
Reads posts from Google Sheets and publishes to LinkedIn on schedule.
"""

import os
import csv
import json
import logging
import hashlib
import secrets
from datetime import date, datetime
from io import StringIO
from functools import wraps
from zoneinfo import ZoneInfo

import requests
from flask import Flask, redirect, request, session, jsonify, url_for
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

# ── Logging ──────────────────────────────────────────────────────────────────
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)

# ── Config ────────────────────────────────────────────────────────────────────
LINKEDIN_CLIENT_ID     = os.environ["LINKEDIN_CLIENT_ID"]
LINKEDIN_CLIENT_SECRET = os.environ["LINKEDIN_CLIENT_SECRET"]
SHEET_URL              = os.environ["SHEET_URL"]
POST_TIME              = os.environ.get("POST_TIME", "09:00")          # HH:MM
TIMEZONE               = os.environ.get("TIMEZONE", "Europe/London")
BASE_URL               = os.environ.get("BASE_URL", "http://localhost:5000")
API_KEY                = os.environ["API_KEY"]
FLASK_SECRET           = os.environ.get("FLASK_SECRET", secrets.token_hex(32))

# Derive CSV export URL from the standard Google Sheets URL
def _sheets_csv_url(url: str) -> str:
    """Convert a Google Sheets browser URL to a CSV-export URL."""
    import re
    m = re.search(r"/d/([a-zA-Z0-9_-]+)", url)
    if not m:
        raise ValueError(f"Cannot parse sheet ID from URL: {url}")
    sheet_id = m.group(1)
    gid_match = re.search(r"gid=([0-9]+)", url)
    gid = gid_match.group(1) if gid_match else "0"
    return f"https://docs.google.com/spreadsheets/d/{sheet_id}/export?format=csv&gid={gid}"

CSV_URL = _sheets_csv_url(SHEET_URL)

# ── Token store (file-based, survives restarts on Render persistent disk) ────
TOKEN_FILE = os.environ.get("TOKEN_FILE", "/tmp/linkedin_token.json")

def _load_token() -> dict | None:
    try:
        with open(TOKEN_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return None

def _save_token(data: dict):
    with open(TOKEN_FILE, "w") as f:
        json.dump(data, f)

# ── Google Sheets reader ──────────────────────────────────────────────────────
def fetch_posts() -> list[dict]:
    """Download the sheet as CSV and return list of {date, text} dicts."""
    log.info("Fetching posts from Google Sheets …")
    resp = requests.get(CSV_URL, timeout=30)
    resp.raise_for_status()
    reader = csv.DictReader(StringIO(resp.text))
    rows = list(reader)
    if not rows:
        log.warning("Sheet returned 0 rows")
        return []

    # Detect date and text columns (case-insensitive, flexible naming)
    headers = list(rows[0].keys())
    log.info("Sheet columns: %s", headers)

    date_col = next(
        (h for h in headers if "date" in h.lower()), headers[0]
    )
    text_col = next(
        (h for h in headers if any(k in h.lower() for k in ("post", "content", "text", "caption"))),
        headers[1] if len(headers) > 1 else headers[0],
    )
    log.info("Using columns — date: %r  text: %r", date_col, text_col)

    posts = []
    for row in rows:
        raw_date = row.get(date_col, "").strip()
        text     = row.get(text_col, "").strip()
        if not raw_date or not text:
            continue
        # Try common date formats
        parsed = None
        for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y", "%d-%m-%Y", "%d %b %Y", "%B %d, %Y"):
            try:
                parsed = datetime.strptime(raw_date, fmt).date()
                break
            except ValueError:
                continue
        if parsed is None:
            log.warning("Could not parse date %r — skipping row", raw_date)
            continue
        posts.append({"date": parsed, "text": text})

    log.info("Loaded %d posts from sheet", len(posts))
    return posts

def todays_post() -> str | None:
    """Return today's post text, or None if nothing scheduled."""
    tz = ZoneInfo(TIMEZONE)
    today = datetime.now(tz).date()
    for post in fetch_posts():
        if post["date"] == today:
            return post["text"]
    return None

# ── LinkedIn API ──────────────────────────────────────────────────────────────
LINKEDIN_AUTH_URL  = "https://www.linkedin.com/oauth/v2/authorization"
LINKEDIN_TOKEN_URL = "https://www.linkedin.com/oauth/v2/accessToken"
LINKEDIN_API_BASE  = "https://api.linkedin.com"

SCOPES = "openid profile w_member_social"

def _get_person_urn(access_token: str) -> str:
    resp = requests.get(
        f"{LINKEDIN_API_BASE}/v2/userinfo",
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=15,
    )
    resp.raise_for_status()
    sub = resp.json().get("sub")
    if not sub:
        raise ValueError("Could not retrieve LinkedIn user sub")
    return f"urn:li:person:{sub}"

def post_to_linkedin(text: str) -> dict:
    """Publish a text post to LinkedIn. Returns the API response JSON."""
    token_data = _load_token()
    if not token_data:
        raise RuntimeError("No LinkedIn token — visit /auth to authorise first")

    access_token = token_data["access_token"]
    person_urn   = token_data.get("person_urn") or _get_person_urn(access_token)

    # Cache person_urn
    token_data["person_urn"] = person_urn
    _save_token(token_data)

    payload = {
        "author": person_urn,
        "lifecycleState": "PUBLISHED",
        "specificContent": {
            "com.linkedin.ugc.ShareContent": {
                "shareCommentary": {"text": text},
                "shareMediaCategory": "NONE",
            }
        },
        "visibility": {"com.linkedin.ugc.MemberNetworkVisibility": "PUBLIC"},
    }

    resp = requests.post(
        f"{LINKEDIN_API_BASE}/v2/ugcPosts",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
            "X-Restli-Protocol-Version": "2.0.0",
        },
        json=payload,
        timeout=30,
    )
    resp.raise_for_status()
    log.info("Posted to LinkedIn: %s", resp.headers.get("X-RestLi-Id", "ok"))
    return resp.json() if resp.text else {"status": "ok"}

# ── Scheduled job ─────────────────────────────────────────────────────────────
def scheduled_post():
    log.info("Scheduler triggered — checking today's post …")
    try:
        text = todays_post()
        if text:
            post_to_linkedin(text)
            log.info("Post published successfully")
        else:
            log.info("No post scheduled for today")
    except Exception as exc:
        log.error("Scheduled post failed: %s", exc)

# ── Flask app ─────────────────────────────────────────────────────────────────
app = Flask(__name__)
app.secret_key = FLASK_SECRET

def require_api_key(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        key = request.headers.get("X-API-Key") or request.args.get("api_key")
        if key != API_KEY:
            return jsonify({"error": "Unauthorized"}), 401
        return f(*args, **kwargs)
    return decorated

# ── Routes ────────────────────────────────────────────────────────────────────

@app.get("/")
def index():
    token = _load_token()
    authorised = bool(token)
    try:
        posts = fetch_posts()
        upcoming = [
            {"date": str(p["date"]), "preview": p["text"][:80] + "…" if len(p["text"]) > 80 else p["text"]}
            for p in posts
            if p["date"] >= date.today()
        ][:7]
    except Exception as e:
        upcoming = []
        sheet_error = str(e)
    else:
        sheet_error = None

    return {
        "service": "LinkedIn Automation",
        "authorised": authorised,
        "post_time": f"{POST_TIME} {TIMEZONE}",
        "next_posts": upcoming,
        "sheet_error": sheet_error,
        "auth_url": url_for("auth_start", _external=True) if not authorised else None,
    }

@app.get("/auth")
def auth_start():
    state = secrets.token_urlsafe(16)
    session["oauth_state"] = state
    callback_url = f"{BASE_URL}/callback"
    params = {
        "response_type": "code",
        "client_id": LINKEDIN_CLIENT_ID,
        "redirect_uri": callback_url,
        "scope": SCOPES,
        "state": state,
    }
    url = requests.Request("GET", LINKEDIN_AUTH_URL, params=params).prepare().url
    return redirect(url)

@app.get("/callback")
def oauth_callback():
    error = request.args.get("error")
    if error:
        return jsonify({"error": error, "description": request.args.get("error_description")}), 400

    state = request.args.get("state")
    if state != session.pop("oauth_state", None):
        return jsonify({"error": "Invalid OAuth state"}), 400

    code = request.args.get("code")
    callback_url = f"{BASE_URL}/callback"

    resp = requests.post(
        LINKEDIN_TOKEN_URL,
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": callback_url,
            "client_id": LINKEDIN_CLIENT_ID,
            "client_secret": LINKEDIN_CLIENT_SECRET,
        },
        timeout=30,
    )
    resp.raise_for_status()
    token_data = resp.json()

    # Fetch and store person URN immediately
    token_data["person_urn"] = _get_person_urn(token_data["access_token"])
    token_data["authorised_at"] = datetime.utcnow().isoformat()
    _save_token(token_data)

    log.info("LinkedIn OAuth complete — person URN: %s", token_data["person_urn"])
    return jsonify({"status": "authorised", "person_urn": token_data["person_urn"]})

@app.get("/status")
@require_api_key
def status():
    token = _load_token()
    try:
        posts = fetch_posts()
        upcoming = [
            {"date": str(p["date"]), "text": p["text"]}
            for p in posts
            if p["date"] >= date.today()
        ]
    except Exception as e:
        upcoming = []
        sheet_error = str(e)
    else:
        sheet_error = None

    return jsonify({
        "authorised": bool(token),
        "person_urn": token.get("person_urn") if token else None,
        "authorised_at": token.get("authorised_at") if token else None,
        "post_time": f"{POST_TIME} {TIMEZONE}",
        "upcoming_posts": upcoming,
        "sheet_error": sheet_error,
    })

@app.post("/post-now")
@require_api_key
def post_now():
    """Manually trigger today's post (or a custom text via JSON body)."""
    body = request.get_json(silent=True) or {}
    text = body.get("text") or todays_post()
    if not text:
        return jsonify({"error": "No post scheduled for today and no text provided"}), 404
    try:
        result = post_to_linkedin(text)
        return jsonify({"status": "posted", "result": result})
    except Exception as e:
        log.error("/post-now error: %s", e)
        return jsonify({"error": str(e)}), 500

@app.post("/post-preview")
@require_api_key
def post_preview():
    """Preview what would be posted today without actually posting."""
    text = todays_post()
    if not text:
        return jsonify({"message": "No post scheduled for today"}), 404
    return jsonify({"text": text, "length": len(text)})

# ── Scheduler setup ───────────────────────────────────────────────────────────
hour, minute = POST_TIME.split(":")
scheduler = BackgroundScheduler(timezone=TIMEZONE)
scheduler.add_job(
    scheduled_post,
    CronTrigger(hour=int(hour), minute=int(minute), timezone=TIMEZONE),
    id="daily_post",
    replace_existing=True,
)
scheduler.start()
log.info("Scheduler started — posts at %s %s", POST_TIME, TIMEZONE)

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
