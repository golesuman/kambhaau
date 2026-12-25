#!/bin/sh
# Web container entrypoint: apply migrations on the primary, warm optional read
# indexes once (not per Gunicorn worker), then exec the CMD (Gunicorn).
set -eu

cd /app

python manage.py migrate --noinput

# Redis GEO / Meilisearch are opt-in derived read indexes; a failed warm-up must
# not stop the API because reads fall back to PostgreSQL/PostGIS.
python manage.py rebuild_read_indexes || \
  echo "warning: derived read index rebuild failed; API will use PostgreSQL fallbacks" >&2

exec "$@"
