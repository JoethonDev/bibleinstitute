# Build wheels in a throwaway stage so the runtime image carries no compiler.
FROM python:3.11-slim AS builder

WORKDIR /app
RUN apt-get update && \
    apt-get install --no-install-recommends -y gcc libpq-dev && \
    rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip wheel --no-cache-dir --wheel-dir /wheels -r requirements.txt

FROM python:3.11-slim AS base

# Python runtime behaviour
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Only the runtime client library remains; psycopg2 needs libpq at import time.
RUN apt-get update && \
    apt-get install --no-install-recommends -y libpq5 && \
    rm -rf /var/lib/apt/lists/*

# Install the prebuilt wheels (no compiler in this image).
COPY --from=builder /wheels /wheels
COPY requirements.txt .
RUN pip install --no-cache-dir --no-index --find-links=/wheels -r requirements.txt && \
    rm -rf /wheels

# Copy application code
COPY . .

# Generate reproducible WebP derivatives beside their preserved originals.
# Pillow is already provided by the pinned qrcode[pil] dependency. The build
# command supplies a concrete host and key because settings refuse
# DEBUG=false with a wildcard/empty ALLOWED_HOSTS.
RUN DJANGO_SECRET_KEY=build-only-static-derivatives \
    DJANGO_ALLOWED_HOSTS=build.invalid \
    python manage.py build_static_image_derivatives && \
    groupadd --gid 10001 lms && \
    useradd --uid 10001 --gid 10001 --create-home lms && \
    mkdir -p /app/collectstatic /var/lib/lms-media-processing /var/lib/lms-live-streaming && \
    chown -R lms:lms /app /var/lib/lms-media-processing /var/lib/lms-live-streaming

EXPOSE 8000

# Production WSGI entry point. The application Compose services provide the
# production worker/thread/timeout options for both blue/green slots.
CMD ["gunicorn", "learning_platform.wsgi:application", "--bind", "0.0.0.0:8000"]

# Media worker target: `ffmpeg` ships ffprobe and runs the dedicated `media`
# Celery queue.
FROM base AS media
RUN apt-get update && \
    apt-get install --no-install-recommends -y ffmpeg && \
    rm -rf /var/lib/apt/lists/*
# Every container runs unprivileged. The static/media volume ownership is
# repaired by the deploy script before the slot starts.
USER 10001:10001

# Default final stage (web, default/general workers, admin jobs). It inherits
# the media stage because support-chat audio uploads are validated with ffprobe
# synchronously in the web process; no FFmpeg media pipeline runs there.
FROM media AS runtime
