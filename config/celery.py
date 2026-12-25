"""Celery application for KamBhaau background work.

Start a worker with an explicit queue list (compose does this)::

    celery -A config worker -l info -Q ingest,indexing,maintenance

Settings come from ``django.conf:settings`` with the ``CELERY_`` prefix (see
``config/settings/base.py``). Tasks live in ``services/tasks.py``; the default
autodiscovery scans installed apps, and ``CELERY_IMPORTS`` / the explicit
``services`` package discovery load the service task module for workers.
"""

from __future__ import annotations

import os

from celery import Celery

# WSGI/ASGI/container default. manage.py sets local explicitly; pytest sets test.
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings.production")

app = Celery("kambhaau")
app.config_from_object("django.conf:settings", namespace="CELERY")
app.autodiscover_tasks()
app.autodiscover_tasks(["services"])
