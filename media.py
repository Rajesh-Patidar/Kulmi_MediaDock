"""Stateless media service. Extract metadata and produce a stream; no web framework, storage or job registry."""
import asyncio
import anyio
import importlib.util
import io
import json
import os
import re
import shutil
import signal
import sys
import time
import zipfile
from urllib.parse import urlsplit
from pathlib import Path

from safe_proxy import URL as PROXY_URL

CLOUD = os.getenv("MEDIA_RENDER") == "1" or os.getenv("RENDER") == "true"
PLAYLIST_LIMIT = 5 if CLOUD else 25
MAX_BYTES = (128 * 1024**2) if CLOUD else (2 * 1024**3)
MAX_JOB_SECONDS = 900 if CLOUD else 3600
MAX_METADATA_BYTES = (8 if CLOUD else 24) * 1024**2


def child_env():
    # No application credentials or inherited proxy exceptions in child processes.
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("MEDIA_PASSWORD", "MEDIA_USERNAME"))}
    if CLOUD:
        for k in list(env):
            if k.lower().endswith("_proxy"):
                env.pop(k)
        env.update({"http_proxy": PROXY_URL, "https_proxy": PROXY_URL,
                    "HTTP_PROXY": PROXY_URL, "HTTPS_PROXY": PROXY_URL,
                    "NO_PROXY": "", "no_proxy": ""})
    return env
DOMAINS = {
    "YouTube": ("youtube.com", "youtu.be", "youtube-nocookie.com"),
    "Instagram": ("instagram.com",),
    "Facebook": ("facebook.com", "fb.watch"),
    "X / Twitter": ("x.com", "twitter.com"),
    "TikTok": ("tiktok.com",),
    "Vimeo": ("vimeo.com",),
    "Dailymotion": ("dailymotion.com", "dai.ly"),
    "Reddit": ("reddit.com", "redd.it"),
    "Internet Archive": ("archive.org",),
}
VIDEO_FORMATS = {"mp4": "MP4", "webm": "WebM", "mkv": "MKV", "mov": "MOV", "ts": "MPEG-TS", "flv": "FLV"}
AUDIO_FORMATS = {"mp3": "MP3", "m4a": "M4A", "wav": "WAV", "aac": "AAC", "flac": "FLAC", "ogg": "OGG", "opus": "Opus"}
LOSSLESS_AUDIO = {"wav", "flac"}
AUDIO_BITRATES = [32, 48, 64, 96, 128, 160, 192, 224, 256, 320]
AUDIO_QUALITY = {str(b) for b in AUDIO_BITRATES} | {"best", "source"}
MIME_TYPES = {"zip": "application/zip", "mp4": "video/mp4", "webm": "video/webm",
              "mkv": "video/x-matroska", "mov": "video/quicktime", "ts": "video/mp2t",
              "flv": "video/x-flv", "mp3": "audio/mpeg", "m4a": "audio/mp4", "wav": "audio/wav",
              "aac": "audio/aac", "flac": "audio/flac", "ogg": "audio/ogg", "opus": "audio/ogg"}


def ffmpeg_executable():
    explicit = os.getenv("MEDIA_FFMPEG_BIN")
    if explicit:
        return explicit
    installed = shutil.which("ffmpeg")
    if installed:
        return installed
    # WinGet portable installations may not yet be on PATH.
    if os.name == "nt" and os.getenv("LOCALAPPDATA"):
        packages = Path(os.environ["LOCALAPPDATA"]) / "Microsoft" / "WinGet" / "Packages"
        for candidate in sorted(packages.glob("Gyan.FFmpeg*/**/bin/ffmpeg.exe"), reverse=True):
            if candidate.is_file():
                return str(candidate)
    return "ffmpeg"


def available_qualities(info, playlist=False):
    """Actual source format heights, intersected for a playlist; never invented."""
    entries = info.get("entries")
    if isinstance(entries, list):
        entries = entries[:PLAYLIST_LIMIT] if playlist else entries[:1]
    else:
        entries = [info]
    if not entries or any(not isinstance(item, dict) for item in entries):
        return {"video": [], "audio": [], "has_audio": False}
    height_sets, audio_caps, has_video = [], [], []
    for entry in entries:
        heights, audio_rates = set(), []
        audio_present = video_present = False
        for f in entry.get("formats") or entry.get("requested_formats") or [entry]:
            if not isinstance(f, dict) or f.get("has_drm") or entry.get("has_drm"):
                continue
            if urlsplit(str(f.get("url") or "")).scheme not in ({"https"} if CLOUD else {"http", "https"}):
                continue
            height = f.get("height")
            if f.get("vcodec") not in (None, "none") or (f.get("vcodec") is None and isinstance(height, int) and height > 0):
                video_present = True
                if isinstance(height, int) and 0 < height <= 10000:
                    heights.add(height)
            if f.get("acodec") not in (None, "none"):
                audio_present = True
                rate = f.get("abr")
                if not rate and f.get("vcodec") == "none":
                    rate = f.get("tbr")
                if isinstance(rate, (int, float)) and 0 < rate < 100000:
                    audio_rates.append(rate)
        has_video.append(video_present)
        height_sets.append(heights)
        audio_caps.append(max(audio_rates) if audio_rates else (None if audio_present else 0))
    common = set.intersection(*height_sets)
    names = {2160: "2160p (4K)", 1440: "1440p (2K)", 4320: "4320p (8K)"}
    video = [{"value": str(h), "label": names.get(h, f"{h}p")} for h in sorted(common, reverse=True)]
    if not video and all(has_video):
        video = [{"value": "best", "label": "Best available" + (" per item" if playlist else " (resolution unknown)")}]
    has_audio = all(cap != 0 for cap in audio_caps)
    audio = []
    if has_audio:
        cap = min(c for c in audio_caps if c is not None) if all(c is not None for c in audio_caps) else None
        audio = [{"value": "best", "label": "Automatic (source bitrate unknown)" if cap is None else f"Automatic (source ~{round(cap)} kbps)"}]
        if cap is not None:
            audio += [{"value": str(b), "label": f"{b} kbps output"} for b in reversed(AUDIO_BITRATES) if b <= cap]
    return {"video": video, "audio": audio, "has_audio": has_audio}


def validate_url(url):
    url = url.strip()
    try:
        p = urlsplit(url)
        host = (p.hostname or "").lower().rstrip(".")
        if p.scheme != "https" or p.username or p.password or p.port not in (None, 443):
            raise ValueError
    except ValueError:
        raise ValueError("Use a valid HTTPS link from a supported platform.")
    if any(ch.isspace() or ord(ch) < 32 for ch in url):
        raise ValueError("The link contains invalid whitespace.")
    for platform, domains in DOMAINS.items():
        if any(host == d or host.endswith("." + d) for d in domains):
            return url, platform
    raise ValueError("This website is not supported.")


def check_tools():
    executable = os.getenv("MEDIA_YTDLP_BIN")
    return {"yt_dlp": bool(shutil.which(executable)) if executable else importlib.util.find_spec("yt_dlp") is not None,
            "ffmpeg": bool(shutil.which(ffmpeg_executable()))}


def base_command():
    executable = os.getenv("MEDIA_YTDLP_BIN")
    prefix = [executable] if executable else [sys.executable, "-m", "yt_dlp"]
    return prefix + (["--proxy", PROXY_URL, "--force-ipv4"] if CLOUD else []) + ["--ignore-config", "--no-cache-dir", "--no-color",
            "--socket-timeout", "20", "--retries", "2", "--extractor-retries", "2",
            "--no-warnings", "--no-check-formats", "--no-mtime"]


def playlist_flags(playlist):
    return ["--yes-playlist", "--playlist-end", str(PLAYLIST_LIMIT)] if playlist else ["--no-playlist", "--playlist-end", "1"]


def format_selector(job):
    if job["format"] in AUDIO_FORMATS:
        return "bestaudio/best"
    cap = "" if job["quality"] == "best" else "[height=" + job["quality"] + "]"
    return f"bv{cap}+ba/b{cap}/bv{cap}"


def metadata_command(job):
    # Extraction only: yt-dlp never downloads or writes media.
    return base_command() + playlist_flags(job["playlist"]) + [
        "--skip-download", "--dump-single-json", "-f", format_selector(job), "--", job["url"]]


def safe_filename(name):
    name = re.sub(r'[^\w .()-]', '_', str(name), flags=re.UNICODE).strip(" .")
    return name[:120] or "media"


def build_ffmpeg(job, info):
    if info.get("is_live") or info.get("has_drm"):
        raise RuntimeError("Live or protected media is not supported.")
    sources = info.get("requested_formats") or [info]
    if not 1 <= len(sources) <= 2:
        raise RuntimeError("Unsupported media streams.")
    cmd = [ffmpeg_executable(), "-nostdin", "-hide_banner", "-loglevel", "error"]
    video_input = audio_input = None
    for i, source in enumerate(sources):
        url = source.get("url", "")
        parsed = urlsplit(url)
        if parsed.scheme not in ({"https"} if CLOUD else {"https", "http"}) or not parsed.hostname or parsed.username or parsed.password:
            raise RuntimeError("This source cannot be streamed directly.")
        if source.get("has_drm") or info.get("has_drm"):
            raise RuntimeError("Protected media is not supported.")
        # Avoid any file protocol and nested local-file access.
        cmd += ["-protocol_whitelist", "http,https,tcp,tls,crypto,httpproxy", "-rw_timeout", "30000000"]
        if CLOUD:
            cmd += ["-http_proxy", PROXY_URL, "-tls_verify", "1", "-threads", "1"]
        headers = source.get("http_headers") or info.get("http_headers") or {}
        safe_headers = []
        for key, value in headers.items():
            if key.lower() in {"user-agent", "referer", "origin", "accept", "accept-language"}:
                if "\r" not in str(value) and "\n" not in str(value):
                    safe_headers.append(f"{key}: {value}\r\n")
        if safe_headers:
            cmd += ["-headers", "".join(safe_headers)]
        cmd += ["-i", url]
        if source.get("vcodec") != "none" and video_input is None:
            video_input = i
        if source.get("acodec") != "none" and audio_input is None:
            audio_input = i
    fmt = job["format"]
    if fmt in AUDIO_FORMATS:
        if audio_input is None:
            raise RuntimeError("No audio stream available.")
        cmd += ["-map", f"{audio_input}:a:0", "-vn"]
        rate = job["quality"]
        if rate in {"best", "source"}:
            audio_source = sources[audio_input]
            abr = audio_source.get("abr") or (audio_source.get("tbr") if audio_source.get("vcodec") == "none" else None)
            rate = str(max((b for b in AUDIO_BITRATES if b <= abr), default=32)) if isinstance(abr, (int, float)) and abr > 0 else "192"
        if fmt == "wav":
            cmd += ["-c:a", "pcm_s16le", "-f", "wav"]
        elif fmt == "flac":
            cmd += ["-c:a", "flac", "-f", "flac"]
        else:
            encoder, muxer = {"mp3": ("libmp3lame", "mp3"), "m4a": ("aac", "mp4"),
                              "aac": ("aac", "adts"), "ogg": ("libvorbis", "ogg"), "opus": ("libopus", "opus")}[fmt]
            cmd += ["-c:a", encoder, "-b:a", rate+"k"]
            if fmt == "m4a":
                cmd += ["-movflags", "+frag_keyframe+empty_moov+default_base_moof"]
            cmd += ["-f", muxer]
    else:
        if video_input is None:
            raise RuntimeError("No video stream available.")
        cmd += ["-map", f"{video_input}:v:0"]
        if audio_input is not None:
            cmd += ["-map", f"{audio_input}:a:0?"]
        vcodec = str(sources[video_input].get("vcodec", "")).lower()
        acodec = str(sources[audio_input].get("acodec", "")).lower() if audio_input is not None else "none"
        h264 = vcodec.startswith(("avc1", "h264"))
        aac = acodec.startswith(("mp4a", "aac")) or acodec == "none"
        webv = vcodec.startswith(("vp8", "vp9", "vp09", "av01", "av1"))
        weba = acodec.startswith(("opus", "vorbis")) or acodec == "none"
        copy_video = CLOUD and (fmt == "mkv" or (fmt == "webm" and webv) or (fmt in {"mp4", "mov", "ts", "flv"} and h264))
        copy_audio = CLOUD and (fmt == "mkv" or (fmt == "webm" and weba) or (fmt in {"mp4", "mov", "ts", "flv"} and aac))
        height = sources[video_input].get("height") or info.get("height")
        if CLOUD and not copy_video and (not isinstance(height, int) or height > 720):
            raise RuntimeError("Render free plan supports high resolution only when the selected video can be remuxed without re-encoding. Try MKV or a lower quality.")
        if fmt == "webm":
            cmd += ["-c:v", "copy"] if copy_video else ["-c:v", "libvpx-vp9", "-deadline", "realtime", "-cpu-used", "8"]
            cmd += ["-c:a", "copy" if copy_audio else "libopus", "-f", "webm"]
        else:
            cmd += ["-c:v", "copy"] if copy_video else ["-c:v", "libx264", "-preset", "ultrafast" if CLOUD else "veryfast", "-pix_fmt", "yuv420p"]
            cmd += ["-c:a", "copy" if copy_audio else "aac"]
            if fmt in {"mp4", "mov"}:
                cmd += ["-movflags", "+frag_keyframe+empty_moov+default_base_moof", "-f", fmt]
            elif fmt == "flv":
                cmd += ["-flvflags", "no_duration_filesize", "-f", "flv"]
            else:
                cmd += ["-f", {"mkv": "matroska", "ts": "mpegts"}[fmt]]
    return cmd + (["-threads", "1"] if CLOUD else []) + ["pipe:1"]


def clean_error(value):
    value = re.sub(r"\x1b\[[0-9;]*m", "", value).strip()
    return value[-800:] or "The source rejected the request or the file is unavailable."


def check_deadline(deadline):
    if time.monotonic() > deadline:
        raise RuntimeError("Request timed out.")


async def kill_process(proc):
    if proc.returncode is None or os.name == "posix":
        try:
            if os.name == "posix":
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
        except ProcessLookupError:
            pass
    # Drain pipes even if the browser disconnected.
    with anyio.CancelScope(shield=True):
        try:
            await asyncio.wait_for(proc.communicate(), 5)
        except (asyncio.TimeoutError, RuntimeError):
            pass


def process_options():
    return {"start_new_session": True} if os.name == "posix" else {}


async def read_metadata(proc):
    data = bytearray()
    while True:
        chunk = await proc.stdout.read(65536)
        if not chunk:
            break
        if len(data) + len(chunk) > MAX_METADATA_BYTES:
            raise RuntimeError("Source metadata exceeds the allowed size.")
        data.extend(chunk)
    await proc.wait()
    return data


async def extract_metadata(job, deadline, preview=False):
    command = base_command() + playlist_flags(job["playlist"]) + ["--skip-download", "--dump-single-json", "-f", "best/bestvideo+bestaudio/bestaudio/bestvideo", "--", job["url"]] if preview else metadata_command(job)
    proc = await asyncio.create_subprocess_exec(*command,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        env={**child_env(), "PYTHONIOENCODING": "utf-8"}, **process_options())
    task = asyncio.create_task(read_metadata(proc))
    try:
        while not task.done():
            check_deadline(deadline)
            await asyncio.wait({task}, timeout=0.5)
        output = task.result()
        if proc.returncode != 0:
            raise RuntimeError("Source metadata could not be read. Check the URL and yt-dlp version.")
        try:
            return json.loads(output)
        except json.JSONDecodeError:
            raise RuntimeError("Invalid metadata returned by source.") from None
    finally:
        if not task.done():
            task.cancel()
            with anyio.CancelScope(shield=True):
                await asyncio.gather(task, return_exceptions=True)
        await kill_process(proc)


async def media_chunks(job, info, deadline):
    proc = await asyncio.create_subprocess_exec(*build_ffmpeg(job, info),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, env=child_env(), **process_options())
    try:
        while True:
            check_deadline(deadline)
            try:
                data = await asyncio.wait_for(proc.stdout.read(65536), timeout=1)
            except asyncio.TimeoutError:
                continue
            if not data:
                break
            yield data
        if await proc.wait() != 0:
            raise RuntimeError("Media conversion failed or source rejected the stream.")
    finally:
        await kill_process(proc)


class ZipPipe(io.RawIOBase):
    """Unseekable ZIP sink with only pending output chunks held in RAM."""
    def __init__(self):
        self.parts = []
    def writable(self):
        return True
    def seekable(self):
        return False
    def write(self, data):
        self.parts.append(bytes(data))
        return len(data)
    def drain(self):
        parts, self.parts = self.parts, []
        return parts


async def payload(job, info, deadline):
    entries = info.get("entries")
    if not job["playlist"]:
        entry = next((e for e in entries if e), None) if isinstance(entries, list) else info
        if not entry:
            raise RuntimeError("No media available.")
        from contextlib import aclosing
        async with aclosing(media_chunks(job, entry, deadline)) as chunks:
            async for data in chunks:
                yield data
        return
    entries = entries[:PLAYLIST_LIMIT] if isinstance(entries, list) else [info]
    if not entries or any(not e for e in entries):
        raise RuntimeError("One or more playlist items are unavailable.")
    sink = ZipPipe()
    from contextlib import aclosing
    with zipfile.ZipFile(sink, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as archive:
        for i, entry in enumerate(entries, 1):
            name = f"{i:02d} - {safe_filename(entry.get('title', 'media'))}.{job['format']}"
            with archive.open(name, "w", force_zip64=True) as member:
                async with aclosing(media_chunks(job, entry, deadline)) as chunks:
                    async for data in chunks:
                        member.write(data)
                        for part in sink.drain():
                            yield part
            for part in sink.drain():
                yield part
    for part in sink.drain():
        yield part


async def limited_payload(job, info, deadline):
    """Limit output without buffering a completed media file."""
    from contextlib import aclosing
    sent = 0
    async with aclosing(payload(job, info, deadline)) as chunks:
        async for chunk in chunks:
            check_deadline(deadline)
            sent += len(chunk)
            if sent > MAX_BYTES:
                raise RuntimeError(f"Response exceeded the {MAX_BYTES // (1024**2)} MB streaming limit.")
            yield chunk
    if not sent:
        raise RuntimeError("No media data received.")
