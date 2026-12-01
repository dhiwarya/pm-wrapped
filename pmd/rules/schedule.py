"""The feed schedule, evaluated in the configured local time zone."""

from datetime import datetime, time, timedelta

DEFAULTS = {
    "pulls": {"every_minutes": "15"},
    "issues": {"every_minutes": "15"},
    "docs": {"every_minutes": "60"},
    "prose": {"every_minutes": "120"},
    "health": {"at": "07:00"},
    "digest": {"at": "07:00"},
}
FEEDS = tuple(DEFAULTS)
WORK_HOURS = "08:00-20:00"


def settings(name, get):
    defaults = {"enabled": "1", **DEFAULTS[name]}
    result = {key: get(f"feed.{name}.{key}", value) for key, value in defaults.items()}
    if "every_minutes" in result:
        result["work_hours"] = get("work_hours", WORK_HOURS)
    return result


def due(now: datetime, last_success: datetime | None, options: dict[str, str]) -> bool:
    """Use local weekday and wall-clock hours, and elapsed time between interval reads."""
    if options["enabled"] != "1" or now.weekday() >= 5:
        return False
    last_local = last_success.astimezone(now.tzinfo) if last_success else None
    try:
        if "at" in options:
            return now.time() >= time.fromisoformat(options["at"]) and (
                last_local is None or last_local.date() < now.date()
            )
        start, end = map(time.fromisoformat, options["work_hours"].split("-"))
        interval = int(options["every_minutes"])
    except ValueError:
        return False
    return interval > 0 and start <= now.time() < end and (
        last_local is None or now.timestamp() - last_local.timestamp() >= timedelta(minutes=interval).total_seconds()
    )
