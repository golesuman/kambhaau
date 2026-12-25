"""Django project package; exposes the Celery app for ``-A config``."""

from config.celery import app as celery_app

__all__ = ("celery_app",)
