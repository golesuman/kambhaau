"""Primary/replica database router for production read splitting.

Only installed by ``config.settings.production`` when a ``replica`` database
alias exists (``POSTGRES_REPLICA_HOST`` set). Local and test settings never use
this router.

- Writes always go to the primary (``default``).
- Discovery reads of catalog read models go to the replica, unless a hint pins
  the query to a specific database (already-loaded instance, explicit ``using``).
- Migrations only ever run on the primary. The replica is a physical standby
  created with ``pg_basebackup``, so it receives schema changes by WAL replay.
"""

from __future__ import annotations

from typing import Any

READ_MODEL_LABELS = frozenset(
    {
        "catalog.canonicalproduct",
        "catalog.shop",
        "catalog.shopprice",
        "catalog.pricehistory",
    }
)
KNOWN_ALIASES = frozenset({"default", "replica"})


class PrimaryReplicaRouter:
    def db_for_read(self, model: Any, **hints: Any) -> str:
        # An explicit ``using`` hint wins over an instance hint: callers use it
        # to force a specific database (e.g. read-after-write on the primary).
        using = hints.get("using")
        if using:
            return using
        instance = hints.get("instance")
        if instance is not None and instance._state.db:
            return instance._state.db
        if model._meta.label_lower in READ_MODEL_LABELS:
            return "replica"
        return "default"

    def db_for_write(self, model: Any, **hints: Any) -> str:
        return "default"

    def allow_relation(self, obj1: Any, obj2: Any, **hints: Any) -> bool | None:
        if obj1._state.db in KNOWN_ALIASES and obj2._state.db in KNOWN_ALIASES:
            return True
        return None

    def allow_migrate(
        self,
        db: str,
        app_label: str,
        model_name: str | None = None,
        **hints: Any,
    ) -> bool:
        return db == "default"
