"""UUIDv7 identifier helpers backed by the maintained ``uuid-utils`` library.

PostgreSQL defaults use the ``pg_uuidv7`` extension (``uuid_generate_v7()``)
for parity with the original DDL; Django inserts generated IDs from here so
app-side IDs, seed IDs, and DB defaults stay time-ordered.
"""

from __future__ import annotations

import uuid

from uuid_utils import uuid7 as _uuid7

__all__ = ["new_uuid", "uuid7_string"]


def new_uuid() -> uuid.UUID:
    """Return a fresh version-7 UUID as a standard-library ``uuid.UUID``."""
    return uuid.UUID(str(_uuid7()))


def uuid7_string() -> str:
    """Canonical hyphenated string form, used by seed scripts and payloads."""
    return str(new_uuid())
