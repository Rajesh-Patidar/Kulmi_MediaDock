# Kulmi MediaDock — Render Python Edition

A minimal FastAPI app for authorized media from supported platforms. It
extracts actual source qualities with yt-dlp, then streams FFmpeg output
directly to the browser. No database, server-side media files, conversion
temp files or download-history registry. The browser saves the final file.
Deno may use an ephemeral JavaScript code cache (not media).

## Deploy to Render free web service

1. Extract this ZIP. Create a new GitHub repository (private recommended)
   and upload the contents **inside UniversalMediaDownloader** including
   Dockerfile, render.yaml, main.py, media.py, safe_proxy.py, requirements.txt
   and static/. Do not upload a venv, secrets, or downloaded media.
2. Sign into https://dashboard.render.com/ and choose New > Web Service.
   Connect the repository and choose the branch.
3. Set Name (e.g. kulmi-mediadock), Runtime/Language **Docker**,
   Instance Type **Free**, and the root directory containing Dockerfile.
   If the folder itself is committed rather than its contents, set Root
   Directory to UniversalMediaDownloader.
4. Under Environment Variables add:
   - MEDIA_USERNAME: choose your username
   - MEDIA_PASSWORD: a unique strong password of at least 16 characters.
     Do not commit it to GitHub. A missing/short password prevents startup.
5. Under Advanced set Health Check Path to /healthz.
   Do not change the Docker start command; it runs python main.py and uses
   Render's PORT (default 10000) on 0.0.0.0. Render supplies the public
   hostname in RENDER_EXTERNAL_HOSTNAME. If necessary, set MEDIA_ALLOWED_HOSTS
   to the exact hostname without https:// or trailing slash.
6. Deploy. Wait for the image to build and the service to become Live.
   Open its actual HTTPS onrender.com address and enter your login.
   No additional database, disk, Nginx or FFmpeg setup is necessary.
7. Paste a link you own or have permission to download. Test a small 360p
   video first. Choose the detected quality, format and download.

Alternatively choose New > Blueprint and connect the repo with render.yaml
at its root. Supply the two secret environment variables as prompted; verify
the plan is Free before applying. Neither method requires a shell script.

## Free plan safety and limits

Render free instances have 512 MB RAM and 0.1 CPU. There is a 15-minute idle
spin-down, possible restarts, and monthly outbound bandwidth limits.
Check https://render.com/docs/free and https://render.com/pricing for current
limits. If you want to avoid overage charges, do not add a payment method:
Render may suspend the service after the allowance is exhausted.
Review https://render.com/acceptable-use; use only authorized media and low
personal traffic. This project has not been specifically approved by Render.

- Personal authenticated use only. Anonymous use is not enabled.
- One preview/download job at a time, maximum 128 MiB output per request,
  up to 5 playlist items, 15-minute processing deadline.
- When possible, compatible video/audio codecs are copied without expensive
  re-encoding. 4K may be listed if the source offers it; high-resolution
  processing is supported only if the video can be copied (try MKV).
  Re-encoding over 720p is rejected, and even lower resolutions may be slow.
  A stream beyond the limit can be cut off and the browser may retain a
  partial file. The app does not store media.
- Render mode only supports HTTPS source media. A loopback CONNECT proxy
  resolves public IPv4 destinations once, rejects private/reserved IPs,
  and pins the numeric address. It is configured for yt-dlp and FFmpeg;
  HTTP-only/IPv6-only or incompatible sources may not work.
  Defense in depth only: the proxy is NOT kernel-level egress isolation.
  Do not attach sensitive services, tokens or data to this Render project;
  only share the password with trusted people. Do not remove authentication
  or publicly expose the proxy. If hard network isolation is required, use
  the dedicated OCI VM edition instead.
- Cloud datacenter IPs may be rejected by source platforms. An update of
  yt-dlp may help normal extractor compatibility; private or DRM content
  is not bypassed. Rebuild the image to update dependencies.
- Render HTTPS terminates at its managed proxy, and Basic Auth protects all
  pages and APIs other than the minimal health endpoint. Static content is
  protected too. Browser credentials are not forwarded to subprocesses.
  To add a custom domain, set MEDIA_ALLOWED_HOSTS to the exact hostname and
  configure the domain in Render. Thumbnail requests are disabled in
  Render mode to reduce browser-side untrusted URL exposure.

## Run locally on Windows

Install Python 3.11+ and FFmpeg (WinGet is supported). In PowerShell:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe main.py
```

Open http://127.0.0.1:8000. Local mode binds to localhost and preserves the
original 25-item playlist limit and 2 GiB streaming limit.

## File structure

- main.py: web app, host/origin checks, Basic Auth, concurrency, streaming
- media.py: source quality detection and FFmpeg commands
- safe_proxy.py: HTTPS-only CONNECT proxy for cloud mode
- static/: existing Kulmi MediaDock UI and theme
- Dockerfile: Python 3.12, FFmpeg, Deno, non-root user
- render.yaml: optional Render Blueprint
- requirements.txt: dependencies
- tests/: offline format, streaming, validation and Render checks

## Tests

```bash
python -m pip install -r requirements.txt httpx
python -m unittest discover -s tests -v
```

Tests use synthetic FFmpeg output, mocked metadata and a loopback proxy.
No real provider download, Docker build or Render deployment was performed
in the preparation environment. Provider support and ongoing free hosting
are not guaranteed.
