"""Environment-specific settings package.

Pick one module explicitly, for example ``DJANGO_SETTINGS_MODULE=config.settings.local``.
The defaults are:

- ``manage.py`` -> ``config.settings.local``
- ``config.wsgi`` / ``config.asgi`` -> ``config.settings.production``
- ``pytest`` -> ``config.settings.test``
"""
