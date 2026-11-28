#!/bin/sh
# Web-slot entrypoint: make sure the shared static volume is populated even when
# the stack is started without the blue/green deploy script. A collectstatic
# failure (volume permission, provider config) must not stop the slot: the
# deploy script is the authoritative collectstatic owner and the health gate
# needs gunicorn to start.
set -e
if [ "${SKIP_COLLECTSTATIC:-0}" != "1" ]; then
    python manage.py collectstatic --noinput || \
        echo "[WARN] collectstatic failed; continuing with the existing static volume." >&2
fi
exec "$@"
