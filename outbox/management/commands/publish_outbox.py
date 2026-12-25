"""Relay outbox events to Celery (single pass or ``--loop``; compose relay)."""

from __future__ import annotations

import signal
import threading
from typing import Any

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError, CommandParser

from outbox.enums import RelayCounts
from outbox.relay import publish_outbox_batch


def _format_counts(counts: RelayCounts) -> str:
    return (
        f"claimed={counts.claimed} published={counts.published} "
        f"retried={counts.retried} failed={counts.failed}"
    )


class _StopSignal:
    """Install SIGTERM/SIGINT handlers that set an event instead of exiting."""

    def __init__(self) -> None:
        self.event = threading.Event()
        self._previous: dict[int, Any] = {}

    def __enter__(self) -> "_StopSignal":
        try:
            for signum in (signal.SIGTERM, signal.SIGINT):
                self._previous[signum] = signal.getsignal(signum)
                signal.signal(signum, self._handle)
        except ValueError:
            # Not the main thread (e.g. tests): leave signal handlers untouched.
            self._previous.clear()
        return self

    def __exit__(self, *exc_info: object) -> None:
        for signum, handler in self._previous.items():
            signal.signal(signum, handler)
        self._previous.clear()

    def _handle(self, signum: int, frame: object) -> None:
        self.event.set()


class Command(BaseCommand):
    help = (
        "Publish transactional-outbox events to Celery. Runs one pass by "
        "default (or with --once); --loop polls every --interval seconds "
        "(default OUTBOX_POLL_INTERVAL_SECONDS) until SIGTERM/SIGINT."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--once",
            action="store_true",
            help="Run a single pass (default when --loop is not given).",
        )
        parser.add_argument(
            "--loop",
            action="store_true",
            help="Keep polling until SIGTERM/SIGINT; survives transient errors.",
        )
        parser.add_argument(
            "--interval",
            type=float,
            default=None,
            help=(
                "Seconds between loop passes "
                f"(default {settings.OUTBOX_POLL_INTERVAL_SECONDS})."
            ),
        )
        parser.add_argument(
            "--batch-size",
            type=int,
            default=None,
            help=(
                "Maximum events claimed per pass "
                f"(default {settings.OUTBOX_BATCH_SIZE})."
            ),
        )

    def handle(self, *args: object, **options: object) -> None:
        loop = bool(options["loop"])
        once = bool(options["once"])
        if loop and once:
            raise CommandError("--loop and --once are mutually exclusive")
        interval = (
            float(settings.OUTBOX_POLL_INTERVAL_SECONDS)
            if options["interval"] is None
            else float(options["interval"])
        )
        batch_size = (
            int(settings.OUTBOX_BATCH_SIZE)
            if options["batch_size"] is None
            else int(options["batch_size"])
        )
        if interval <= 0:
            raise CommandError("--interval must be > 0")
        if batch_size < 1:
            raise CommandError("--batch-size must be >= 1")

        if not loop:
            counts = publish_outbox_batch(batch_size=batch_size)
            self.stdout.write(f"Outbox relay: {_format_counts(counts)}")
            return
        self._run_loop(interval=interval, batch_size=batch_size)

    def _run_loop(self, *, interval: float, batch_size: int) -> None:
        with _StopSignal() as stop:
            while not stop.event.is_set():
                try:
                    counts = publish_outbox_batch(batch_size=batch_size)
                except Exception as exc:  # keep the relay alive across DB blips
                    self.stderr.write(
                        "warning: outbox relay pass failed: "
                        f"{type(exc).__name__}: {exc}"
                    )
                else:
                    if counts.has_activity():
                        self.stdout.write(f"Outbox relay: {_format_counts(counts)}")
                stop.event.wait(interval)
        self.stdout.write("Outbox relay stopped")
