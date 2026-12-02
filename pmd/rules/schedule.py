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
FEED_LABELS = dict(pulls="Pull requests", issues="Issues", docs="Documents and WBS",
                   prose="Prose", health="Gate health", digest="Digest")
WORK_HOURS = "08:00-20:00"
PROSE_DAILY_BUDGET = "5.00"


def settings(name, get):
    defaults = {"enabled": "1", **DEFAULTS[name]}
    result = {key: get(f"feed.{name}.{key}", value) for key, value in defaults.items()}
    if "every_minutes" in result:
        result["work_hours"] = get("work_hours", WORK_HOURS)
    return result


def due(now: datetime, last_completed: datetime | None, options: dict[str, str], *,
        last_failed: datetime | None = None, failed_today: int = 0, daily_limit_reached: bool = False) -> bool:
    """Check the local schedule. ``last_failed`` is the end of a failure newer than the last completion."""
    if options["enabled"] != "1" or now.weekday() >= 5 or failed_today >= 3 or daily_limit_reached:
        return False
    try:
        if "at" in options:
            in_schedule = now.time() >= time.fromisoformat(options["at"]) and (
                last_completed is None or last_completed.astimezone(now.tzinfo).date() < now.date()
            )
            retry_minutes = 30
        else:
            start, end = map(time.fromisoformat, options["work_hours"].split("-"))
            interval = int(options["every_minutes"])
            in_schedule = interval > 0 and start <= now.time() < end and (
                last_completed is None or _elapsed(now, last_completed, interval)
            )
            retry_minutes = min(interval, 30)
    except ValueError:
        return False
    return in_schedule and (last_failed is None or _elapsed(now, last_failed, retry_minutes))


def _elapsed(now: datetime, then: datetime, minutes: int) -> bool:
    return now.timestamp() - then.timestamp() >= timedelta(minutes=minutes).total_seconds()
