"""Measurement-only app factory: the production app, optionally with a pinned clock.

``OT_PERF_NOW`` (ISO-8601 with an explicit offset) freezes the application clock so a
generation whose coverage or source check has passed can still be measured, and so every
response of a differential replay carries the same ``generatedAt`` and freshness. Unset, this
is exactly ``opentransit.api.app:create_app``. Results from a pinned clock are measurements
on a simulated clock and must be labelled so; this module is never part of an image.

    uvicorn perf_app:create_app --factory   (with tools/load on PYTHONPATH)
"""

import os
from datetime import datetime

from opentransit.api.app import create_app as _create_app


def pinned_now() -> datetime | None:
    value = os.environ.get("OT_PERF_NOW")
    if not value:
        return None
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        raise ValueError("OT_PERF_NOW needs an explicit UTC offset")
    return parsed


def create_app():
    now = pinned_now()
    if now is None:
        return _create_app()
    return _create_app(clock=lambda: now)
