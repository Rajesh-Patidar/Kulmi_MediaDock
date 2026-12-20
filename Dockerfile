FROM denoland/deno:bin-2.9.9 AS deno
FROM python:3.12-slim-bookworm
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 MEDIA_RENDER=1 PORT=10000 DENO_DIR=/tmp/mediadock-deno
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates && rm -rf /var/lib/apt/lists/*
COPY --from=deno /deno /usr/local/bin/deno
WORKDIR /app
COPY requirements.txt .
RUN python -m pip install --no-cache-dir -r requirements.txt && useradd --create-home --uid 10001 mediadock
COPY main.py media.py safe_proxy.py ./
COPY static ./static
USER mediadock
EXPOSE 10000
CMD ["python", "main.py"]
