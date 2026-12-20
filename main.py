"""Thin HTTP layer. One form POST per operation, no database or persistent state."""
import os
from collections import deque
import re
from contextlib import asynccontextmanager
from safe_proxy import ConnectProxy
import time
from pathlib import Path
from typing import Annotated
from urllib.parse import quote, urlsplit, parse_qs, urlencode, urlunsplit

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
import anyio
import media

ROOT = Path(__file__).resolve().parent
CLOUD = os.getenv("MEDIA_RENDER") == "1" or os.getenv("RENDER") == "true"
def configured_hosts(*values):
    """Accept comma-separated hostnames or HTTPS service URLs, never wildcards."""
    result = set()
    for value in values:
        for item in value.split(","):
            item = item.strip()
            if not item:
                continue
            try:
                parsed = urlsplit(item if "://" in item else "//" + item)
                name = (parsed.hostname or "").lower().rstrip(".")
                if (parsed.scheme not in {"", "http", "https"}
                        or parsed.username is not None or parsed.password is not None
                        or parsed.query or parsed.fragment
                        or parsed.path not in {"", "/"}
                        or not re.fullmatch(r"[a-z0-9.-]+|::1", name)):
                    continue
                _ = parsed.port
                result.add(name)
            except ValueError:
                continue
    return result


CLOUD_HOSTS = configured_hosts(
    os.getenv("RENDER_EXTERNAL_HOSTNAME", ""),
    os.getenv("RENDER_EXTERNAL_URL", ""),
    os.getenv("MEDIA_ALLOWED_HOSTS", ""),
)

@asynccontextmanager
async def lifespan(app):
    proxy = None
    if CLOUD:
        if not CLOUD_HOSTS:
            raise RuntimeError("Set MEDIA_ALLOWED_HOSTS to your Render hostname.")
        print(f"Public Render mode enabled. Allowed hosts: {sorted(CLOUD_HOSTS)!r}", flush=True)
        print("Supported public media links enabled. No login required.", flush=True)
        proxy = ConnectProxy()
        await proxy.start()
    try:
        yield
    finally:
        if proxy:
            await proxy.close()

app = FastAPI(title="Kulmi MediaDock", version="5.4-public", lifespan=lifespan)
ALLOWED_HOSTS = {"localhost", "127.0.0.1", "::1", "testserver"} | configured_hosts(
    os.getenv("MEDIA_ALLOWED_HOSTS", "")
)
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


# No per-video environment list is needed. Public requests accept recognized
# media permalink patterns on exact known platform hosts, not generic pages,
# redirects or arbitrary domains. Tracking query parameters are discarded.
# The existing CONNECT proxy checks public DNS destinations for media traffic.
# It is not kernel-level network isolation.
PUBLIC_MEDIA_PATHS = (
    ({"youtu.be"}, r"/[A-Za-z0-9_-]{11}/?", None),
    ({"youtube.com", "www.youtube.com", "m.youtube.com", "youtube-nocookie.com", "www.youtube-nocookie.com"},
     r"/(?:shorts|embed|live)/[A-Za-z0-9_-]{11}/?", None),
    ({"youtube.com", "www.youtube.com", "m.youtube.com"}, r"/watch/?", ("v", r"[A-Za-z0-9_-]{11}")),
    ({"instagram.com", "www.instagram.com", "m.instagram.com"}, r"/(?:p|reel|reels|tv)/[A-Za-z0-9_-]+/?", None),
    ({"facebook.com", "www.facebook.com", "m.facebook.com", "web.facebook.com"},
     r"/watch/?", ("v", r"[0-9]+")),
    ({"facebook.com", "www.facebook.com", "m.facebook.com", "web.facebook.com"},
     r"/(?:reel/[0-9]+|[A-Za-z0-9_.-]+/videos/[0-9]+|share/(?:r|v)/[A-Za-z0-9_-]+)/?", None),
    ({"fb.watch"}, r"/[A-Za-z0-9_-]+/?", None),
    ({"x.com", "www.x.com", "twitter.com", "www.twitter.com", "mobile.twitter.com"},
     r"/(?:[A-Za-z0-9_]+/status|i/web/status)/[0-9]+(?:/video/[0-9]+)?/?", None),
    ({"tiktok.com", "www.tiktok.com", "m.tiktok.com"},
     r"/@[A-Za-z0-9_.-]+/video/[0-9]+/?", None),
    ({"vm.tiktok.com", "vt.tiktok.com"}, r"/[A-Za-z0-9_-]+/?", None),
    ({"vimeo.com", "www.vimeo.com"}, r"/[0-9]+/?", None),
    ({"dailymotion.com", "www.dailymotion.com"}, r"/(?:embed/)?video/[A-Za-z0-9_-]+/?", None),
    ({"dai.ly"}, r"/[A-Za-z0-9_-]+/?", None),
    ({"reddit.com", "www.reddit.com", "old.reddit.com"},
     r"/(?:r/[A-Za-z0-9_]+/)?comments/[A-Za-z0-9]+(?:/[A-Za-z0-9_-]+)?/?", None),
    ({"redd.it"}, r"/[A-Za-z0-9]+/?", None),
    ({"archive.org", "www.archive.org"}, r"/details/[A-Za-z0-9_-][A-Za-z0-9_.-]*/?", None),
)


def public_media_url(value):
    parsed = urlsplit(value)
    host = (parsed.hostname or "").lower().rstrip(".")
    if parsed.scheme != "https" or parsed.port not in (None, 443):
        raise HTTPException(400, "Use an HTTPS media link.")
    for hosts, pattern, query_rule in PUBLIC_MEDIA_PATHS:
        if host not in hosts or not re.fullmatch(pattern, parsed.path):
            continue
        clean_query = ""
        if query_rule:
            key, value_pattern = query_rule
            try:
                params = parse_qs(parsed.query, keep_blank_values=True, max_num_fields=32)
            except ValueError:
                break
            values = params.get(key, [])
            if len(values) != 1 or not re.fullmatch(value_pattern, values[0]):
                break
            clean_query = urlencode({key: values[0]})
        return urlunsplit(("https", host, parsed.path, clean_query, ""))
    raise HTTPException(400, "Paste a direct public video or audio permalink from a supported platform.")


# In-memory global timestamps only. No media URL, user identifier, IP, history
# or database is stored. A single worker makes these limits process-wide.
PREVIEW_EVENTS = deque()
DOWNLOAD_EVENTS = deque()

def public_quota(download=False):
    if not CLOUD:
        return
    now = time.monotonic()
    events = DOWNLOAD_EVENTS if download else PREVIEW_EVENTS
    window = 3600 if download else 600
    maximum = 4 if download else 12
    while events and now - events[0] >= window:
        events.popleft()
    if len(events) >= maximum:
        retry = max(1, int(window - (now - events[0])) + 1)
        raise HTTPException(429, "Public download service limit reached. Please try again later.",
                            headers={"Retry-After": str(retry), "Cache-Control": "no-store"})
    events.append(now)


@app.get("/healthz", include_in_schema=False)
def readiness():
    return {"status": "ok"}


def authority(value):
    """Read the actual HTTP Host authority rather than the internal ASGI URL."""
    if not value or any(c.isspace() or ord(c) < 33 for c in value):
        return None, None
    try:
        parsed = urlsplit("//" + value)
        if (parsed.username is not None or parsed.password is not None
                or parsed.path or parsed.query or parsed.fragment):
            return None, None
        name = (parsed.hostname or "").lower().rstrip(".")
        return name or None, parsed.port
    except ValueError:
        return None, None


def allowed_origin(origin, host, host_port, scheme):
    try:
        parsed = urlsplit(origin)
        if (parsed.scheme != scheme or parsed.username is not None
                or parsed.password is not None or parsed.path
                or parsed.query or parsed.fragment):
            return False
        default_port = 443 if scheme == "https" else 80
        return ((parsed.hostname or "").lower().rstrip(".") == host
                and (parsed.port or default_port) == (host_port or default_port))
    except ValueError:
        return False


@app.middleware("http")
async def local_only(request: Request, call_next):
    if CLOUD and request.url.path == "/healthz" and request.method == "GET":
        return await call_next(request)

    raw_host = request.headers.get("host", "")
    host, host_port = authority(raw_host)
    allowed = CLOUD_HOSTS if CLOUD else ALLOWED_HOSTS
    if host not in allowed:
        # Log only routing information; never passwords, tokens or request bodies.
        print(f"Host validation failed: received={raw_host[:200]!r}, allowed={sorted(allowed)!r}", flush=True)
        return JSONResponse({"detail": "Host is not allowed."}, status_code=403,
                            headers={"Cache-Control": "no-store"})

    # A normal browser navigation from another site is allowed. Authentication
    # still applies to all pages. Protect state-changing requests from CSRF.
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        origin = request.headers.get("origin")
        if origin and not allowed_origin(
            origin, host, 443 if CLOUD else host_port,
            "https" if CLOUD else request.url.scheme
        ):
            return JSONResponse({"detail": "Origin is not allowed."}, status_code=403,
                                headers={"Cache-Control": "no-store"})
        if request.headers.get("sec-fetch-site", "").lower() == "cross-site":
            return JSONResponse({"detail": "Cross-site request is not allowed."}, status_code=403,
                                headers={"Cache-Control": "no-store"})
    if CLOUD:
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


def validated_url(url, authorized, playlist=False, download=False):
    if not authorized:
        raise HTTPException(400, "Confirm that you have permission to download this media.")
    try:
        valid_url, platform = media.validate_url(url)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    if CLOUD:
        valid_url = public_media_url(valid_url)
        if playlist:
            raise HTTPException(400, "Public Render mode supports individual media, not playlists.")
        public_quota(download)
    return valid_url, platform


@app.get("/")
def index():
    return FileResponse(ROOT / "static" / "index.html")


@app.get("/api/health")
def health():
    return {**media.check_tools(), "video_formats": media.VIDEO_FORMATS, "audio_formats": media.AUDIO_FORMATS, "playlist_limit": media.PLAYLIST_LIMIT, "render_mode": CLOUD, "public_mode": CLOUD}


@app.post("/api/preview")
async def preview(
    url: Annotated[str, Form(min_length=8, max_length=2048)],
    authorized: Annotated[bool, Form()] = False,
    playlist: Annotated[bool, Form()] = False,
):
    url, platform = validated_url(url, authorized, playlist=playlist)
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
    url, _ = validated_url(url, authorized, playlist=playlist, download=True)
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
