"""The time of day for a device that has no clock of its own."""

import logging
from datetime import UTC, datetime, tzinfo
from functools import lru_cache
from typing import Any
from zoneinfo import ZoneInfo


logger = logging.getLogger(__name__)


@lru_cache(maxsize=4)
def _zone(name: str) -> ZoneInfo | None:
    if not name:
        return None
    try:
        return ZoneInfo(name)
    except (KeyError, OSError, ValueError):  # KeyError: ZoneInfoNotFoundError
        logger.warning("TIME_ZONE %r is not known; the zone of the system is used", name)
        return None


def local_zone(zone_name: str) -> tzinfo:
    """An empty or unknown zone means the system's own."""
    return _zone(zone_name.strip()) or datetime.now().astimezone().tzinfo or UTC


def local_time(zone_name: str, now: datetime) -> datetime:
    """An empty or unknown zone means the system's own."""
    return now.astimezone(_zone(zone_name.strip()))


def clock_payload(zone_name: str, now: datetime | None = None) -> dict[str, Any]:
    """UTC, and how far the local time is from it. An empty or unknown zone means the system's own."""
    now = now or datetime.now(UTC)
    zone = _zone(zone_name.strip())
    local = local_time(zone_name, now)
    offset = local.utcoffset()
    return {
        "epoch_ms": int(now.timestamp() * 1000),
        "utc_offset_s": int(offset.total_seconds()) if offset is not None else 0,
        "local_time": local.strftime("%H:%M"),
        "time_zone": zone.key if zone is not None else None,
    }
