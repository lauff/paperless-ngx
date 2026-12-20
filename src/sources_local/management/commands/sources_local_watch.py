"""Watch local source folders and sync them right after changes.

Runs as its own process next to the consumer (Docker: s6 service
``svc-sources-watcher``). Exits with status 0 right away when sources or the
watcher are disabled; the service then stays down.
"""

from __future__ import annotations

import logging
import signal
import threading

from django.core.management.base import BaseCommand

from sources import conf as sources_conf
from sources_local import conf
from sources_local.watcher import LocalWatcher

logger = logging.getLogger("paperless.sources.local.watch")


class Command(BaseCommand):
    help = (
        "Watch local source folders for changes and queue a sync right away "
        "(the periodic sync stays the fallback)."
    )

    #: Set by tests (or signals) to end :meth:`handle`.
    stop_event: threading.Event | None = None

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--refresh-interval",
            type=float,
            default=60.0,
            help="Seconds between two reloads of the list of local drives",
        )
        parser.add_argument(
            "--tick",
            type=float,
            default=0.5,
            help="Seconds between two checks for settled changes",
        )

    def handle(self, *args, **options) -> None:
        if not sources_conf.enabled():
            logger.info("Sources are disabled (PAPERLESS_SOURCES_ENABLED), exiting")
            return
        if not conf.watch_enabled():
            logger.info("Watcher is disabled (PAPERLESS_SOURCES_LOCAL_WATCH), exiting")
            return
        stop = self.stop_event or threading.Event()
        previous = {}
        if threading.current_thread() is threading.main_thread():
            for sig in (signal.SIGINT, signal.SIGTERM):
                previous[sig] = signal.signal(sig, lambda *_: stop.set())
        watcher = LocalWatcher()
        logger.info(
            "Watching local folders (debounce %gs, polling interval %gs%s)",
            watcher.delay,
            watcher.polling_interval,
            ", polling forced" if watcher.force_polling else "",
        )
        try:
            watcher.run(
                stop,
                tick=options["tick"],
                refresh_interval=options["refresh_interval"],
            )
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
        logger.info("Watcher stopped")
