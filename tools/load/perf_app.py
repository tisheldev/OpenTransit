"""Measurement-only app factory: the production app, optionally with a pinned clock.

``OT_PERF_NOW`` (ISO-8601 with an explicit offset) freezes the application clock so a
generation whose coverage or source check has passed can still be measured, and so every
response of a differential replay carries the same ``generatedAt`` and freshness.

``OT_PERF_NOW_FILE`` (a path; takes precedence) makes a *stepping* clock: every call of the
clock re-reads one ISO instant from that file, so a running process can fill its caches at
one instant and then be stepped to another (``golden_clocks.py --stepping``): the only way
to catch a cache that serves stale ``meta`` or skips the ``FEED_EXPIRED`` gate after the
clock moved. The file must exist before the app starts.

With neither set this is exactly ``opentransit.api.app:create_app``. Results from a pinned
or stepped clock are measurements on a simulated clock and must be labelled so; this module
is never part of a product image.

    uvicorn perf_app:create_app --factory   (with tools/load on PYTHONPATH)
"""

import os
from datetime import datetime
from pathlib import Path

from opentransit.api.app import create_app as _create_app


def _instant(value: str, source: str) -> datetime:
    parsed = datetime.fromisoformat(value.strip())
    if parsed.utcoffset() is None:
        raise ValueError(f"{source} needs an explicit UTC offset")
    return parsed


def pinned_now() -> datetime | None:
    value = os.environ.get("OT_PERF_NOW")
    if not value:
        return None
    return _instant(value, "OT_PERF_NOW")


def create_app():
    stepping = os.environ.get("OT_PERF_NOW_FILE")
    if stepping:
        path = Path(stepping)
        return _create_app(
            clock=lambda: _instant(path.read_text(encoding="ascii"), stepping)
        )
    now = pinned_now()
    if now is None:
        return _create_app()
    return _create_app(clock=lambda: now)
