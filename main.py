"""Thin HTTP layer. One form POST per operation, no database or persistent state."""
import os
import base64
import secrets
from contextlib import asynccontextmanager
from safe_proxy import ConnectProxy
import time
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import quote, urlsplit

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
import anyio
import media

ROOT = Path(__file__).resolve().parent
CLOUD = os.getenv("MEDIA_RENDER") == "1" or os.getenv("RENDER") == "true"
CLOUD_HOSTS = {h.strip().lower() for h in (
    os.getenv("RENDER_EXTERNAL_HOSTNAME", "") + "," + os.getenv("MEDIA_ALLOWED_HOSTS", "")
).split(",") if h.strip()}

@asynccontextmanager
async def lifespan(app):
    proxy = None
    if CLOUD:
        if not os.getenv("MEDIA_USERNAME") or len(os.getenv("MEDIA_PASSWORD", "")) < 16 or not CLOUD_HOSTS:
            raise RuntimeError("Set MEDIA_USERNAME, MEDIA_PASSWORD (16+ characters), and Render hostname before starting.")
        proxy = ConnectProxy()
        await proxy.start()
    try:
        yield
    finally:
        if proxy:
            await proxy.close()

app = FastAPI(title="Kulmi MediaDock", version="5.1", lifespan=lifespan)
ALLOWED_HOSTS = {"localhost", "127.0.0.1", "::1", "testserver"} | {
    host.strip().lower() for host in os.getenv("MEDIA_ALLOWED_HOSTS", "").split(",") if host.strip()
}
MAX_ACTIVE_JOBS = 1 if CLOUD else max(1, int(os.getenv("MEDIA_MAX_ACTIVE_JOBS", "1")))


class JobLimit:
    """Hold a slot until the complete streaming response finishes."""
    def __init__(self, app):
        self.app = app
        self.active = 0

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] not in {"/api/preview", "/api/download"}:
            return await self.app(scope, receive, send)
        if self.active >= MAX_ACTIVE_JOBS:
            return await JSONResponse({"detail": "Server is busy. Try again shortly."},
                                      status_code=429, headers={"Retry-After": "5", "Cache-Control": "no-store"})(scope, receive, send)
        self.active += 1
        try:
            await self.app(scope, receive, send)
        finally:
            self.active -= 1


app.add_middleware(JobLimit)
app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")


def authenticated(value):
    try:
        scheme, encoded = value.split(" ", 1)
        if scheme.lower() != "basic":
            return False
        supplied = base64.b64decode(encoded, validate=True)
    except (ValueError, UnicodeError):
        return False
    expected = (os.getenv("MEDIA_USERNAME", "") + ":" + os.getenv("MEDIA_PASSWORD", "")).encode()
    return secrets.compare_digest(supplied, expected)


@app.get("/healthz", include_in_schema=False)
def readiness():
    return {"status": "ok"}


@app.middleware("http")
async def local_only(request: Request, call_next):
    host = (request.url.hostname or "").lower()
    origin = request.headers.get("origin")
    if CLOUD and request.url.path == "/healthz" and request.method == "GET":
        return await call_next(request)
    if host not in (CLOUD_HOSTS if CLOUD else ALLOWED_HOSTS) or (
        origin and (urlsplit(origin).netloc != request.url.netloc or urlsplit(origin).scheme != ("https" if CLOUD else request.url.scheme))
    ) or request.headers.get("sec-fetch-site") == "cross-site":
        return JSONResponse({"detail": "Host or origin is not allowed."}, status_code=403)
    if CLOUD:
        if not authenticated(request.headers.get("authorization", "")):
            return JSONResponse({"detail": "Login required."}, status_code=401,
                                headers={"WWW-Authenticate": 'Basic realm="Kulmi MediaDock", charset="UTF-8"', "Cache-Control": "no-store"})
        if request.method == "POST":
            try:
                length = int(request.headers.get("content-length", "-1"))
            except ValueError:
                length = -1
            if not 0 <= length <= 16384:
                return JSONResponse({"detail": "Invalid request size."}, status_code=413)
    response = await call_next(request)
    if CLOUD or request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    return response


def validated_url(url, authorized):
    if not authorized:
        raise HTTPException(400, "Confirm that you have permission to download this media.")
    try:
        return media.validate_url(url)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@app.get("/")
def index():
    return FileResponse(ROOT / "static" / "index.html")


@app.get("/api/health")
def health():
    return {**media.check_tools(), "video_formats": media.VIDEO_FORMATS, "audio_formats": media.AUDIO_FORMATS, "playlist_limit": media.PLAYLIST_LIMIT, "render_mode": CLOUD}


@app.post("/api/preview")
async def preview(
    url: Annotated[str, Form(min_length=8, max_length=2048)],
    authorized: Annotated[bool, Form()] = False,
    playlist: Annotated[bool, Form()] = False,
):
    url, platform = validated_url(url, authorized)
    if not media.check_tools()["yt_dlp"]:
        raise HTTPException(503, "Install yt-dlp using requirements.txt.")
    try:
        info = await media.extract_metadata({"url": url, "playlist": playlist}, time.monotonic() + (180 if playlist else 90), preview=True)
        thumb = None if CLOUD else info.get("thumbnail")
        if thumb and urlsplit(thumb).scheme != "https":
            thumb = None
        entries = info.get("entries")
        return {
            "title": info.get("title") or url, "platform": platform,
            "thumbnail": thumb, "duration": info.get("duration"),
            "entries": len(entries) if isinstance(entries, list) else None,
            "qualities": media.available_qualities(info, playlist),
        }
    except (RuntimeError, OSError) as exc:
        raise HTTPException(422, str(exc)) from None


@app.post("/api/download")
async def download(
    url: Annotated[str, Form(min_length=8, max_length=2048)],
    format: Annotated[str, Form(max_length=10)] = "mp4",
    quality: Annotated[str, Form(max_length=10)] = "best",
    authorized: Annotated[bool, Form()] = False,
    playlist: Annotated[bool, Form()] = False,
):
    url, _ = validated_url(url, authorized)
    if format not in media.VIDEO_FORMATS and format not in media.AUDIO_FORMATS:
        raise HTTPException(400, "Invalid output format.")
    valid = (quality == "best" or (quality.isascii() and quality.isdigit() and 0 < int(quality) <= 10000)) if format in media.VIDEO_FORMATS else quality in media.AUDIO_QUALITY
    if not valid:
        raise HTTPException(400, "Invalid quality for this format.")
    if not all(media.check_tools().values()):
        raise HTTPException(503, "Install yt-dlp and FFmpeg.")
    job = {"url": url, "format": format, "quality": quality, "playlist": playlist}
    deadline = time.monotonic() + media.MAX_JOB_SECONDS
    chunks = None
    try:
        info = await media.extract_metadata(job, min(deadline, time.monotonic() + (180 if playlist else 120)))
        chunks = media.limited_payload(job, info, deadline)
        # Verify first output before returning attachment headers to browser.
        first = await anext(chunks)
    except BaseException as exc:
        if chunks is not None:
            with anyio.CancelScope(shield=True):
                await chunks.aclose()
        if not isinstance(exc, Exception):
            raise
        detail = str(exc) if isinstance(exc, RuntimeError) and str(exc).startswith("Render free plan supports high resolution") else "Unable to stream this media. Check the source link, quality and FFmpeg setup."
        raise HTTPException(422, detail) from None

    async def body():
        try:
            yield first
            async for chunk in chunks:
                yield chunk
        finally:
            with anyio.CancelScope(shield=True):
                await chunks.aclose()

    ext = "zip" if playlist else format
    filename = media.safe_filename(info.get("title") or "media") + "." + ext
    return StreamingResponse(body(), media_type=media.MIME_TYPES[ext], headers={
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}",
        "Cache-Control": "no-store", "X-Accel-Buffering": "no",
    })


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0" if CLOUD else "127.0.0.1",
                port=int(os.environ.get("PORT", "10000" if CLOUD else "8000")),
                access_log=False, proxy_headers=False, workers=1)
