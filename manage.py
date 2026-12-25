#!/usr/bin/env python
"""Django's command-line utility for administrative tasks.

Local development is the default; set DJANGO_SETTINGS_MODULE explicitly for
test or production (``config.settings.test`` / ``config.settings.production``).
"""

import os
import sys


def main() -> None:
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings.local")
    from django.core.management import execute_from_command_line

    execute_from_command_line(sys.argv)


if __name__ == "__main__":
    main()
