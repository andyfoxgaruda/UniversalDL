import asyncio
import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import sqlite3
import string
import time
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import db
from .config import ACTIVE, ENGINES, MEDIA, TERMINAL
from .net import safe_url, url
from .proc import ToolFailure, run
from .storage import StorageUnavailable, confined, folder_path, require_storage, storage_status

WEB = Path(__file__).with_name("web")
EXTENSION_PACKAGES = Path(__file__).with_name("extension_packages")
COOKIE = "udl_session"
SESSION_AGE = 43200
limits = {}


def secret(name):
    # Compose can provide a protected file instead of an environment variable.
    path = os.getenv(name + "_FILE")
    return Path(path).read_text().strip() if path else os.getenv(name, "")


def rate(request, group, maximum, period):
    now = time.monotonic()
    if len(limits) >= 4096:
        expired = [key for key, (_, expiry) in limits.items() if expiry <= now]
        for key in expired:
            del limits[key]
    key = (request.client.host if request.client else "unknown", group)
    if key not in limits and len(limits) >= 4096:
        raise HTTPException(429, "Rate limit reached")
    times, _ = limits.get(key, (deque(), 0))
    while times and times[0] <= now - period:
        times.popleft()
    if len(times) >= maximum:
        raise HTTPException(429, "Rate limit reached")
    times.append(now)
    limits[key] = times, now + period


def signed(value):
    password = saved_password()
    key = secret("UDL_SESSION_SECRET") + (":" + password if password else "")
    return hmac.new(key.encode(), value.encode(), hashlib.sha256).hexdigest()


def saved_password():
    with db.connect() as conn:
        row = conn.execute("SELECT value FROM runtime WHERE key='admin_password'").fetchone()
    return row[0] if row else None


def password_hash(value, salt=None):
    salt = salt or secrets.token_hex(16)
    digest = hashlib.scrypt(value.encode(), salt=bytes.fromhex(salt), n=32768, r=8, p=1, maxmem=64 * 1024 * 1024)
    return salt + ":" + digest.hex()


async def check_password(value, stored):
    if stored:
        computed = await asyncio.to_thread(password_hash, value, stored.split(":", 1)[0])
        return hmac.compare_digest(computed, stored)
    legacy = secret("UDL_ADMIN_PASSWORD")
    return bool(legacy) and hmac.compare_digest(value.encode(), legacy.encode())


def setup_allowed(request):
    if not request.client or any(key in request.headers for key in
                                 ("forwarded", "x-forwarded-for", "x-forwarded-proto", "x-real-ip")):
        return False
    try:
        peer = ipaddress.ip_address(request.client.host)
    except ValueError:
        return False
    return peer.is_loopback or any(peer in ipaddress.ip_network(network) for network in
                                   ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7"))


def authenticate(request: Request):
    value = request.headers.get("authorization", "")
    token = secret("UDL_API_TOKEN")
    if token and value.startswith("Bearer ") and hmac.compare_digest(value[7:].encode(), token.encode()):
        return "token"
    if value.startswith("Bearer udl_ext_"):
        digest = hashlib.sha256(value[7:].encode()).hexdigest()
        with db.connect() as conn:
            found = conn.execute("SELECT 1 FROM extension_tokens WHERE digest=?", (digest,)).fetchone()
        if not found:
            raise HTTPException(401, "Extension token is invalid or revoked")
        allowed = {("GET", "/api/extension/status"), ("POST", "/api/jobs")}
        if (request.method, request.scope["route"].path) not in allowed:
            raise HTTPException(403, "Extension tokens only support submission and active download status")
        return "extension"
    cookie = request.cookies.get(COOKIE, "")
    try:
        timestamp, nonce, signature = cookie.split(".")
        if not 0 <= time.time() - int(timestamp) <= SESSION_AGE or not hmac.compare_digest(signature, signed(f"{timestamp}.{nonce}")):
            raise ValueError
    except (ValueError, TypeError):
        raise HTTPException(401, "Sign in or provide a valid API token") from None
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        proof = request.headers.get("x-csrf-token", "")
        if not hmac.compare_digest(proof.encode(), signed("csrf." + nonce).encode()):
            raise HTTPException(403, "CSRF verification failed")
    return "session"


class Login(BaseModel):
    password: str = Field(max_length=512)


class SetupPassword(BaseModel):
    password: str = Field(min_length=6, max_length=128)


class ChangePassword(SetupPassword):
    current_password: str = Field(max_length=512)


class Submission(BaseModel):
    urls: list[str] = Field(min_length=1, max_length=30)
    mode: Literal["auto", "manual", "analyze"] = "auto"
    quality: int | None = Field(default=None, ge=0, le=4320)
    container: Literal["source", "mp4", "mkv"] | None = None
    folder: str | None = Field(default=None, max_length=200)
    filename: str = Field(default="", max_length=150)
    engine: Literal["auto", "direct", "static", "yt-dlp", "streamlink", "browser"] = "auto"
    deep: bool = False
    live_seconds: int | None = Field(default=None, ge=5, le=86400)


class Single(BaseModel):
    url: str = Field(max_length=8192)


class ExtensionToken(BaseModel):
    name: str = Field(min_length=1, max_length=80)


class Action(BaseModel):
    action: Literal["cancel", "pause", "resume", "retry", "priority", "select", "delete", "delete_file"]
    priority: int = Field(default=0, ge=-100, le=100)
    candidate: str = Field(default="", max_length=24)
    confirm: bool = False


class BulkAction(Action):
    ids: list[str] = Field(min_length=1, max_length=100)


class Settings(BaseModel):
    quality: int = Field(ge=0, le=4320)
    container: Literal["source", "mp4", "mkv"]
    folder: str = Field(max_length=200)
    template: str = Field(min_length=1, max_length=150)
    workers: int = Field(ge=1, le=8)
    browser_sessions: int = Field(ge=1, le=4)
    browser_timeout: int = Field(ge=3, le=120)
    engine_timeout: int = Field(ge=5, le=120)
    download_timeout: int = Field(ge=15, le=86400)
    job_timeout: int = Field(ge=20, le=172800)
    retries: int = Field(ge=0, le=5)
    engines: list[str] = Field(min_length=1, max_length=len(ENGINES))
    min_free_mib: int = Field(ge=0, le=1048576)
    live_seconds: int = Field(ge=5, le=86400)
    mode: Literal["low", "normal"]
    thumbnails: bool
    log_level: Literal["info", "debug"]
    notifications: bool


async def notifications():
    while True:
        try:
            token = secret("UDL_TELEGRAM_TOKEN")
            chat = os.getenv("UDL_TELEGRAM_CHAT", "")
            if token and chat and db.settings()["notifications"]:
                with db.connect() as conn:
                    prev = conn.execute("SELECT value FROM runtime WHERE key='notification_cursor'").fetchone()
                    cursor = json.loads(prev[0]) if prev else 0
                    rows = conn.execute("""SELECT e.seq,e.job,e.stage,j.title FROM events e JOIN jobs j ON j.id=e.job
                        WHERE e.seq>? AND e.stage IN ('completed','failed') AND e.time>? ORDER BY e.seq LIMIT 20""",
                        (cursor, time.time() - 86400)).fetchall()
                async with httpx.AsyncClient(trust_env=False, timeout=12) as client:
                    for row in rows:
                        result = await client.post(f"https://api.telegram.org/bot{token}/sendMessage",
                                                   json={"chat_id": chat, "text": f"UniversalDL · {row['stage']} · {row['title'] or row['job'][:10]}"})
                        result.raise_for_status()
                        db.runtime("notification_cursor", row["seq"])
        except (OSError, ValueError, httpx.HTTPError, sqlite3.Error):
            pass
        await asyncio.sleep(20)


@asynccontextmanager
async def lifespan(_):
    if len(secret("UDL_SESSION_SECRET")) < 32:
        raise RuntimeError("Configure UDL_SESSION_SECRET with at least 32 characters")
    db.init()
    task = asyncio.create_task(notifications())
    try:
        yield
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


app = FastAPI(title="UniversalDL", version="1.0.0", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
allowed = os.getenv("UDL_ALLOWED_HOSTS", "")
if allowed:
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", *(host.strip() for host in allowed.split(","))])
app.mount("/assets", StaticFiles(directory=WEB), name="assets")


@app.exception_handler(RequestValidationError)
async def validation_error(_, exc):
    errors = [{"loc": error["loc"], "msg": error["msg"], "type": error["type"]} for error in exc.errors()]
    return JSONResponse({"detail": errors}, status_code=422)


@app.middleware("http")
async def controls(request, call_next):
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        try:
            if int(request.headers.get("content-length", "0")) > 300000:
                return Response("Request body exceeds the limit", status_code=413)
        except ValueError:
            return Response(status_code=400)
        if "transfer-encoding" in request.headers:
            return Response("Content-Length is required", status_code=411)
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Content-Security-Policy"] = ("default-src 'self'; object-src 'none'; frame-ancestors 'none'; "
                                                    "base-uri 'none'; form-action 'self'; style-src 'self'; img-src 'self' data:")
    if request.url.path.startswith("/api/") or request.url.path == "/share":
        response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/", include_in_schema=False)
@app.get("/share", include_in_schema=False)
async def homepage():
    return FileResponse(WEB / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/sw.js", include_in_schema=False)
async def service_worker():
    return FileResponse(WEB / "sw.js", media_type="text/javascript", headers={"Cache-Control": "no-cache"})


@app.get("/health")
async def health():
    try:
        with db.connect() as conn:
            conn.execute("SELECT count(*) FROM settings").fetchone()
    except sqlite3.Error:
        return Response("Database unavailable", status_code=503)
    return {"ok": True}


@app.post("/api/login")
async def login(payload: Login, request: Request, response: Response):
    rate(request, "login", 8, 300)
    if request.headers.get("x-udl-client") != "web":
        raise HTTPException(403, "Missing browser request header")
    if not await check_password(payload.password, saved_password()):
        raise HTTPException(401, "Invalid password")
    return issue_session(request, response)


def issue_session(request, response):
    nonce = secrets.token_urlsafe(24)
    value = f"{int(time.time())}.{nonce}"
    response.set_cookie(COOKIE, value + "." + signed(value), max_age=SESSION_AGE,
                        secure=os.getenv("UDL_SECURE_COOKIE", "0") == "1" or request.url.scheme == "https",
                        httponly=True, samesite="strict")
    return {"csrf": signed("csrf." + nonce)}


@app.get("/api/setup")
async def setup_status(request: Request):
    needed = not saved_password() and not secret("UDL_ADMIN_PASSWORD")
    allowed = needed and setup_allowed(request)
    return {"needed": needed, "allowed": allowed, "storage": storage_status() if allowed else None}


@app.post("/api/setup")
async def setup_account(payload: SetupPassword, request: Request, response: Response):
    if not setup_allowed(request) or request.headers.get("x-udl-client") != "web":
        raise HTTPException(403, "Open UniversalDL directly on your local network to set it up")
    rate(request, "setup", 5, 60)
    if secret("UDL_ADMIN_PASSWORD") or saved_password():
        raise HTTPException(409, "Setup has already been completed")
    encoded = await asyncio.to_thread(password_hash, payload.password)
    with db.connect(True) as conn:
        if not conn.execute("INSERT OR IGNORE INTO runtime VALUES ('admin_password',?)", (encoded,)).rowcount:
            raise HTTPException(409, "Setup has already been completed")
    return issue_session(request, response)


@app.post("/api/account/password")
async def change_password(payload: ChangePassword, request: Request, response: Response, auth=Depends(authenticate)):
    if auth != "session":
        raise HTTPException(403, "Sign in to change the password")
    rate(request, "password", 8, 300)
    old = saved_password()
    if not await check_password(payload.current_password, old):
        raise HTTPException(403, "Current password is incorrect")
    encoded = await asyncio.to_thread(password_hash, payload.password)
    with db.connect(True) as conn:
        if old:
            updated = conn.execute("UPDATE runtime SET value=? WHERE key='admin_password' AND value=?", (encoded, old))
        else:
            updated = conn.execute("INSERT OR IGNORE INTO runtime VALUES ('admin_password',?)", (encoded,))
        if not updated.rowcount:
            raise HTTPException(409, "The password changed. Sign in again.")
    return issue_session(request, response)


@app.get("/api/session")
async def session(request: Request, auth=Depends(authenticate)):
    return {"csrf": signed("csrf." + request.cookies[COOKIE].split(".")[1]) if auth == "session" else ""}


@app.post("/api/logout")
async def logout(response: Response, _=Depends(authenticate)):
    response.delete_cookie(COOKIE)
    return {"ok": True}


def create_jobs(payload, request):
    rate(request, "submit", 24, 60)
    settings = db.settings()
    options = payload.model_dump(exclude={"urls"}, exclude_none=True)
    for key in ("quality", "container", "folder", "live_seconds"):
        if key not in options:
            options[key] = settings[key]
    if options["engine"] != "auto" and options["engine"] not in settings["engines"]:
        raise HTTPException(422, "That extraction engine is disabled")
    try:
        folder_path(options["folder"])
        sources = list(dict.fromkeys(url(item.strip()) for item in payload.urls))
    except (ValueError, UnicodeError) as exc:
        raise HTTPException(422, str(exc)) from None
    return {"jobs": [{"id": key, "duplicate": duplicate} for key, duplicate in (db.submit(source, options) for source in sources)]}


@app.post("/api/jobs", status_code=202)
async def create(payload: Submission, request: Request, _=Depends(authenticate)):
    return create_jobs(payload, request)


@app.get("/api/extension/tokens")
async def list_extension_tokens(_=Depends(authenticate)):
    with db.connect() as conn:
        rows = conn.execute("SELECT id,name,created FROM extension_tokens ORDER BY created DESC").fetchall()
    return {"tokens": [dict(row) for row in rows]}


@app.get("/api/extension/package/{browser}")
async def extension_package(browser: Literal["chromium", "firefox"], _=Depends(authenticate)):
    name = f"universaldl-{browser}.zip"
    path = EXTENSION_PACKAGES / name
    if not path.is_file():
        path = WEB.parents[1] / "dist" / name
    if not path.is_file():
        raise HTTPException(404, "Extension package is unavailable in this build")
    return FileResponse(path, filename=name, media_type="application/zip")


@app.post("/api/extension/tokens", status_code=201)
async def create_extension_token(payload: ExtensionToken, request: Request, _=Depends(authenticate)):
    rate(request, "extension-token", 10, 60)
    name = payload.name.strip()
    if not name:
        raise HTTPException(422, "Enter a token name")
    token = "udl_ext_" + secrets.token_urlsafe(32)
    with db.connect(True) as conn:
        conn.execute("INSERT INTO extension_tokens VALUES (?,?,?,?)",
                     (secrets.token_hex(12), hashlib.sha256(token.encode()).hexdigest(), name, time.time()))
    return {"token": token}


@app.delete("/api/extension/tokens/{key}", status_code=204)
async def revoke_extension_token(key: str, _=Depends(authenticate)):
    with db.connect(True) as conn:
        result = conn.execute("DELETE FROM extension_tokens WHERE id=?", (key,))
        if not result.rowcount:
            raise HTTPException(404, "Token not found")
    return Response(status_code=204)


@app.get("/api/extension/status")
async def extension_status(_=Depends(authenticate)):
    states = ("queued", "waiting_storage", *ACTIVE)
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT id, state, title, progress, size, speed, eta FROM jobs WHERE state IN ("
            + ",".join("?" for _ in states)
            + ") ORDER BY state IN ('queued','waiting_storage'), priority DESC, created LIMIT 25", states
        ).fetchall()
    response = {"ok": True, "jobs": [dict(row) for row in rows]}
    public = os.getenv("UDL_PUBLIC_URL", "").strip()
    try:
        parsed = urlsplit(public)
        if (parsed.scheme in {"http", "https"} and parsed.hostname and parsed.username is None
                and parsed.path in {"", "/"} and not parsed.query and not parsed.fragment
                and parsed.port != 0 and not any(ord(c) <= 32 or c == "\\" for c in public)):
            response["dashboard_url"] = public.rstrip("/")
    except ValueError:
        pass
    return response


@app.post("/api/analyze", status_code=202)
async def analyze(payload: Single, request: Request, _=Depends(authenticate)):
    return create_jobs(Submission(urls=[payload.url], mode="analyze"), request)


@app.post("/api/webhook", status_code=202)
async def webhook(payload: Single, request: Request, auth=Depends(authenticate)):
    if auth != "token":
        raise HTTPException(403, "Webhook requires an API token")
    return create_jobs(Submission(urls=[payload.url]), request)


def job_view(row, detail=False):
    fields = ("id", "state", "created", "updated", "attempt", "priority", "engine", "progress", "speed", "eta", "size",
              "title", "error", "final_path", "command")
    data = {key: row[key] for key in fields}
    parsed = urlsplit(row["url"])
    data |= {"source": parsed.hostname, "url": row["url"] if detail else safe_url(row["url"]),
             "metadata": json.loads(row["metadata"]), "candidate_count": len(json.loads(row["candidates"]))}
    return data


def get_row(job):
    row = db.get(job)
    if not row:
        raise HTTPException(404, "Job not found")
    return row


@app.get("/api/jobs")
@app.get("/api/history")
async def list_jobs(request: Request, state: str = "", q: str = "", sort: Literal["newest", "oldest", "size", "title"] = "newest",
                    page: int = 0, _=Depends(authenticate)):
    order = {"newest": "created DESC", "oldest": "created ASC", "size": "size DESC", "title": "title COLLATE NOCASE ASC"}[sort]
    filters, values = [], []
    if request.url.path == "/api/history":
        filters.append("state IN ('completed','failed','cancelled','analyzed')")
    if state:
        filters.append("state=?")
        values.append(state)
    if q:
        filters.append("(instr(lower(coalesce(title,'')),lower(?))>0 OR instr(lower(url),lower(?))>0 OR instr(lower(coalesce(final_path,'')),lower(?))>0)")
        values.extend([q[:200]] * 3)
    where = " WHERE " + " AND ".join(filters) if filters else ""
    with db.connect() as conn:
        data = conn.execute(f"SELECT * FROM jobs{where} ORDER BY {order} LIMIT 101 OFFSET ?", (*values, min(10000, max(0, page)) * 100)).fetchall()
    return {"jobs": [job_view(row) for row in data[:100]], "more": len(data) > 100}


@app.get("/api/jobs/{job}")
async def read_job(job: str, _=Depends(authenticate)):
    return job_view(get_row(job), detail=True)


@app.get("/api/jobs/{job}/candidates")
async def candidates(job: str, _=Depends(authenticate)):
    entries = json.loads(get_row(job)["candidates"])
    return {"candidates": [{key: value for key, value in item.items()
                            if key not in {"headers", "page", "url", "audio_url", "audio_headers", "variants"}}
                           | {"host": urlsplit(item["url"]).hostname, "separate_audio": bool(item.get("audio_url"))}
                           for item in entries]}


@app.get("/api/jobs/{job}/events")
async def events(job: str, _=Depends(authenticate)):
    get_row(job)
    with db.connect() as conn:
        return {"events": [dict(row) for row in conn.execute("SELECT time,stage,message FROM events WHERE job=? ORDER BY seq", (job,))]}


def perform(job, action):
    with db.connect(True) as conn:
        row = conn.execute("SELECT * FROM jobs WHERE id=?", (job,)).fetchone()
        if not row:
            raise HTTPException(404, "Job not found")
        state = row["state"]
        target = action.action
        set_sql, args = "", ()
        if target in ("cancel", "pause"):
            if state in ACTIVE:
                set_sql, args = "command=?", (target,)
            elif state in ("queued", "waiting_storage") or state == "paused" and target == "cancel":
                set_sql, args = "state=?,command=NULL", ("paused" if target == "pause" else "cancelled",)
        elif target == "resume" and state == "paused":
            set_sql = "state='queued',next_run=0,command=NULL,error=NULL"
        elif target == "retry" and state in ("failed", "cancelled", "analyzed"):
            set_sql = "state='queued',attempt=0,next_run=0,command=NULL,error=NULL,selected=NULL,progress=NULL"
        elif target == "priority" and state in (*ACTIVE, "queued", "waiting_storage", "paused"):
            set_sql, args = "priority=?", (action.priority,)
        elif target == "select" and state in ("analyzed", "failed", "completed", "cancelled"):
            found = next((item for item in json.loads(row["candidates"]) if item["id"] == action.candidate and item["status"] == "validated"), None)
            if not found:
                raise HTTPException(422, "Select a validated candidate")
            opts = json.loads(row["options"]) | {"mode": "auto"}
            if state == "completed":
                import uuid
                new = uuid.uuid4().hex
                now = time.time()
                conn.execute("""INSERT INTO jobs(id,url,source_key,state,options,candidates,selected,created,updated)
                    VALUES(?,?,?,'queued',?,?,?,?,?)""",
                    (new, row["url"], row["source_key"], json.dumps(opts, sort_keys=True), row["candidates"], action.candidate, now, now))
                return {"id": new, "ok": True}
            set_sql, args = ("options=?,selected=?,state='queued',next_run=0,attempt=0,error=NULL,progress=NULL",
                             (json.dumps(opts, sort_keys=True), action.candidate))
        elif target == "delete" and state in TERMINAL:
            if row["planned_path"]:
                raise HTTPException(409, "Recover the pending file before deleting this entry")
            conn.execute("DELETE FROM jobs WHERE id=?", (job,))
            return {"ok": True}
        elif target == "delete_file" and state == "completed" and row["final_path"] and action.confirm:
            try:
                require_storage()
                confined(MEDIA, row["final_path"]).unlink(missing_ok=True)
                confined(MEDIA, f".previews/{job}.jpg").unlink(missing_ok=True)
            except (StorageUnavailable, OSError, ValueError):
                raise HTTPException(409, "The media could not be removed from the download volume") from None
            set_sql = "final_path=NULL,fingerprint=NULL"
        if not set_sql:
            raise HTTPException(409, "Action is unavailable for this job state")
        conn.execute(f"UPDATE jobs SET {set_sql},updated=? WHERE id=?", (*args, time.time(), job))
    return {"ok": True}


@app.post("/api/jobs/{job}/action")
async def act(job: str, action: Action, _=Depends(authenticate)):
    return perform(job, action)


@app.post("/api/bulk")
async def bulk(action: BulkAction, _=Depends(authenticate)):
    if action.action in ("select", "delete_file"):
        raise HTTPException(422, "Perform this action on individual jobs")
    results = []
    for job in dict.fromkeys(action.ids):
        try:
            results.append({"id": job} | perform(job, action))
        except HTTPException as exc:
            results.append({"id": job, "ok": False, "error": exc.detail})
    return {"results": results}


@app.get("/api/jobs/{job}/file")
@app.get("/api/jobs/{job}/thumbnail")
async def media(job: str, request: Request, download: bool = False, _=Depends(authenticate)):
    row = get_row(job)
    try:
        require_storage()
    except StorageUnavailable:
        raise HTTPException(409, "The download volume is unavailable") from None
    if not row["final_path"]:
        raise HTTPException(404, "No saved file")
    preview = request.url.path.endswith("/thumbnail")
    path = confined(MEDIA, f".previews/{job}.jpg" if preview else row["final_path"])
    if preview and not path.is_file() and db.settings()["thumbnails"]:
        cover = json.loads(row["metadata"]).get("cover_stream")
        saved = confined(MEDIA, row["final_path"])
        if isinstance(cover, int) and saved.is_file():
            try:
                image = await run(["ffmpeg", "-v", "error", "-nostdin", "-protocol_whitelist", "file",
                                   "-i", saved, "-map", f"0:{cover}", "-frames:v", "1",
                                   "-c:v", "copy", "-f", "image2pipe", "pipe:1"], 5)
            except (OSError, TimeoutError, ToolFailure):
                image = b""
            if image:
                return Response(image, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})
    if not path.is_file():
        raise HTTPException(404, "The saved file is missing")
    return FileResponse(path, filename=path.name, content_disposition_type="attachment" if download else "inline")


@app.get("/api/storage")
async def storage(_=Depends(authenticate)):
    status = storage_status()
    settings = db.settings()
    if status["available"]:
        status["below_threshold"] = status["free"] < settings["min_free_mib"] * 1024 * 1024
        with os.scandir(MEDIA) as entries:
            status["folders"] = sorted(item.name for item in entries if not item.name.startswith(".") and item.is_dir(follow_symlinks=False))[:150]
    return status


@app.get("/api/settings")
async def read_settings(_=Depends(authenticate)):
    return db.settings()


@app.put("/api/settings")
async def configure(settings: Settings, _=Depends(authenticate)):
    if len(set(settings.engines)) != len(settings.engines) or set(settings.engines) - set(ENGINES):
        raise HTTPException(422, "Use each supported engine name at most once")
    try:
        folder_path(settings.folder)
        for _, field, spec, conversion in string.Formatter().parse(settings.template):
            if field is not None and (field not in {"title", "host", "quality", "id"} or spec or conversion):
                raise ValueError("Template accepts title, host, quality and id fields")
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    db.save_settings(settings.model_dump())
    return db.settings()


@app.get("/api/diagnostics")
@app.get("/api/engines")
async def diagnostics(_=Depends(authenticate)):
    with db.connect() as conn:
        runtime = {row["key"]: json.loads(row["value"]) for row in conn.execute("SELECT * FROM runtime WHERE key IN ('versions','worker')")}
        integrity = conn.execute("PRAGMA quick_check(1)").fetchone()[0]
        recent = [dict(row) for row in conn.execute("SELECT job,time,stage,message FROM events WHERE stage IN ('failed','retry','storage') ORDER BY seq DESC LIMIT 18")]
        browser = conn.execute("SELECT time,message FROM events WHERE stage='browser' AND message LIKE 'Chromium launched%' ORDER BY seq DESC LIMIT 1").fetchone()
    worker = runtime.get("worker", {})
    return {"database": integrity, "storage": storage_status(), "versions": runtime.get("versions", {}),
            "worker": worker, "worker_alive": (time.time() - worker.get("time", 0)) < 12,
            "browser": dict(browser) if browser else None, "errors": recent, "engines": db.settings()["engines"]}


@app.get("/api/openapi.json", include_in_schema=False)
async def schema(_=Depends(authenticate)):
    return app.openapi()


@app.get("/api/stream")
async def changes(request: Request, _=Depends(authenticate)):
    rate(request, "sse", 25, 60)

    async def generate():
        previous = None
        for frame in range(180):
            if await request.is_disconnected():
                break
            with db.connect() as conn:
                current = tuple(conn.execute("SELECT coalesce(max(updated),0),count(*) FROM jobs").fetchone())
            if current != previous:
                previous = current
                yield "event: change\ndata: {}\n\n"
            elif frame % 12 == 0:
                yield ": heartbeat\n\n"
            await asyncio.sleep(1.25)

    return StreamingResponse(generate(), media_type="text/event-stream", headers={"X-Accel-Buffering": "no"})
