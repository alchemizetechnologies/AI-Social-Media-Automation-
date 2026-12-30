FROM python:3.12.8-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    MEDIA_STORAGE_DIR=/data/media \
    INSTAGRAM_AUTO_SYNC_FFMPEG_PATH=/usr/bin/ffmpeg \
    INSTAGRAM_AUTO_SYNC_FFPROBE_PATH=/usr/bin/ffprobe

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg curl postgresql-client \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
RUN useradd --create-home --uid 10001 app \
    && mkdir -p /data/media /var/log/app \
    && chown -R app:app /app /data /var/log/app
COPY requirements.txt ./
RUN pip install --upgrade pip==25.3 \
    && pip install -r requirements.txt

COPY --chown=app:app . .
RUN chmod 755 scripts/docker-entrypoint.sh
RUN chmod 755 scripts/docker-migrate.sh

USER app
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD curl --fail --silent http://127.0.0.1:8000/ || exit 1
CMD ["/app/scripts/docker-entrypoint.sh"]
