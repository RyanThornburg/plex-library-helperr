"""health.py - health checks: the status page's checks every CHECK_INTERVAL, with each
problem kept as an incident from when it was first seen to when it cleared, so problems
show even when nobody had the status page open.

A problem is the same from one check to the next by its key (Problem.key, or its text),
so a count or countdown in the text doesn't start a new incident, and one that clears
and comes back within REOPEN_WITHIN continues the same incident. A service that can't
be checked gets a "down" incident and its other incidents stay as they were: nobody
knows whether they cleared. During a maintenance window (web.maintenance) what stopped
containers look like opens no new incident"""

import logging
import threading
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import Engine, delete, select
from sqlalchemy.orm import Session

from config.models import ConfigSettings, WebDefaults
from logging_config import redacted
from web.db import HealthIncident
from web.jobs import JobRunner, utc_now
from web import maintenance, play_sessions
from web.growth import library_status
from web.kometa import kometa_status
from web.status import LEVELS, Item, Problem, ServiceStatus, check_all
from web.sync import BackgroundSync, SyncStatus, save_status

logger = logging.getLogger(__name__)

CHECK_INTERVAL = timedelta(minutes=5)
REOPEN_WITHIN = timedelta(minutes=15)
KEEP = timedelta(days=365)
STATUS_SETTING = "health_check"
LABELS = {
    "unraid": "Unraid",
    "plex": "Plex",
    "plex_host": "Plex host",
    "radarr": "Radarr",
    "sonarr": "Sonarr",
    "bazarr": "Bazarr",
    "sabnzbd": "SABnzbd",
    "seerr": "Seerr",
    "kometa": "Kometa",
    "library": "Library disk",
}
# work waiting for someone rather than something wrong, left out of the history
NOT_RECORDED = {("seerr", "pending"), ("seerr", "issues")}
# radarr/sonarr cards list stuck queue records as items, plex lists streams
QUEUE_SERVICES = ("radarr", "sonarr")


@dataclass(frozen=True)
class Issue:
    key: str
    level: str  # warn or bad
    text: str


def problem_key(problem: Problem) -> str:
    """redacted like the text: a problem without a key is keyed by its text, which is
    stored and put in the status page's mute attribute"""
    return redacted(problem.key or problem.text)[:500]


def item_key(item: Item) -> str:
    """a stuck download's key: its download id, so a season pack is one incident and a
    title change doesn't start a new one; its title when the arr gives no id"""
    return f"queue:{item.key or item.title}"[:500]


def issues(status: ServiceStatus) -> list[Issue]:
    """what's wrong with a service now, as the history records it"""
    if status.error:
        return [Issue("down", "bad", redacted(f"{status.label} can't be checked: {status.error}"))]
    found = [
        Issue(problem_key(p), p.level, redacted(p.text)[:1000])
        for p in status.problems
        if p.level in ("warn", "bad") and (status.service, p.key) not in NOT_RECORDED
    ]
    if status.service in QUEUE_SERVICES:
        found += [
            Issue(item_key(item), item.level, redacted(f"Stuck in the queue: {item.title}: {item.detail}")[:1000])
            for item in status.items
            if item.level in ("warn", "bad")
        ]
    # one incident per key, the worst of them
    by_key: dict[str, Issue] = {}
    for issue in found:
        if issue.key not in by_key or LEVELS[issue.level] > LEVELS[by_key[issue.key].level]:
            by_key[issue.key] = issue
    return list(by_key.values())


def _worse(a: str, b: str) -> str:
    return a if LEVELS.get(a, 0) >= LEVELS.get(b, 0) else b


# the health check and a Status page view can record at once: one at a time, so both
# don't open the same new incident
_recording = threading.Lock()


def record(engine: Engine, statuses: Iterable[ServiceStatus], now: datetime) -> int:
    """open, update and close incidents from one round of checks, delete those that
    ended more than KEEP ago. Returns the incidents open now"""
    with _recording, Session(engine) as session:
        session.execute(delete(HealthIncident).where(HealthIncident.ended_at < now - KEEP))
        current = {
            (i.service, i.key): i
            for i in session.scalars(select(HealthIncident).where(HealthIncident.ended_at.is_(None)))
        }
        # newest last, so the latest wins
        recent = {
            (i.service, i.key): i
            for i in session.scalars(
                select(HealthIncident)
                .where(HealthIncident.ended_at >= now - REOPEN_WITHIN)
                .order_by(HealthIncident.ended_at)
            )
        }
        # a backup stopping containers on purpose: what that looks like isn't a new incident
        window = maintenance.active(session, now)
        for status in statuses:
            seen = set()
            for issue in issues(status):
                key = (status.service, issue.key)
                if window is not None and key not in current and maintenance.quieted(*key):
                    continue
                seen.add(key)
                incident = current.get(key) or recent.get(key)
                if incident is None:
                    incident = HealthIncident(
                        service=status.service, key=issue.key, level=issue.level,
                        text=issue.text, started_at=now, last_seen_at=now,
                    )
                    session.add(incident)
                    current[key] = incident
                    logger.info("HEALTH\t %s: %s", status.label, issue.text)
                else:
                    incident.level = _worse(incident.level, issue.level)
                    incident.text = issue.text
                    incident.last_seen_at = now
                    incident.ended_at = None
                    current[key] = incident
            for key, incident in current.items():
                if key[0] != status.service or key in seen or incident.ended_at is not None:
                    continue
                # a service that can't be checked only clears its "down"
                if status.error and key[1] != "down":
                    continue
                incident.ended_at = now
                logger.info("HEALTH\t %s cleared: %s", status.label, incident.text)
        session.commit()
        return sum(i.ended_at is None for i in current.values())


def all_statuses(engine: Engine, settings: ConfigSettings, now: datetime) -> list[ServiceStatus]:
    """every service's card: the ones asked now (web.status), then what webhooks sent"""
    return with_webhooks(engine, check_all(settings, now), now, settings.web)


def with_webhooks(
    engine: Engine, found: list[ServiceStatus], now: datetime, web: WebDefaults | None = None
) -> list[ServiceStatus]:
    """the cards asked now, with what webhooks and syncs stored: failed starts (Tautulli's)
    on Plex's card while it's connected and checked, then Kometa's card and the library
    disk's (web.growth's snapshots, against [web] disk_full_percent/disk_min_free_tb)"""
    plex = next((s for s in found if s.service == "plex"), None)
    if plex is not None and plex.state != "off" and not plex.error:
        try:
            for problem in play_sessions.problems(engine, now):
                plex.problem(problem.level, problem.text, problem.key)
            plex.problems.sort(key=lambda p: -LEVELS.get(p.level, 0))
        except Exception:
            logger.exception("HEALTH\t Couldn't read Plex sessions")
    return found + [kometa_status(engine, now), library_status(engine, web or WebDefaults(), now.date())]


def check(
    engine: Engine,
    settings: ConfigSettings,
    after: Callable[[list[ServiceStatus], datetime], None] | None = None,
) -> SyncStatus:
    """one round of checks, recorded, then `after` (queue cleanup) sees them. Never
    raises: the error is in the status"""
    status = SyncStatus(started_at=utc_now())
    try:
        statuses = all_statuses(engine, settings, status.started_at)  # type: ignore[arg-type]
        record(engine, statuses, status.started_at)  # type: ignore[arg-type]
        if after is not None:
            after(statuses, status.started_at)  # type: ignore[arg-type]
    except Exception as e:
        # check_all keeps each service's errors (redacted) on its card, this is the db
        status.error = f"{type(e).__name__}: {e}"
        logger.error("HEALTH\t Check failed: %s", status.error)
    status.finished_at = utc_now()
    save_status(engine, status, STATUS_SETTING)
    return status


class HealthMonitor(BackgroundSync):
    """checks at start, every CHECK_INTERVAL, and when sync_now() is called. With a
    runner, a check that finds a stuck download due for queue cleanup queues a
    clear_stuck run"""

    interval = CHECK_INTERVAL
    status_key = STATUS_SETTING
    thread_name = "health-check"

    def __init__(self, engine: Engine, load_config: Callable[[], ConfigSettings], runner: JobRunner | None = None):
        super().__init__(engine, load_config)
        self.runner = runner

    def sync(self, settings: ConfigSettings) -> SyncStatus:
        if self.runner is None:
            return check(self.engine, settings)
        return check(self.engine, settings, lambda statuses, now: self.queue_cleanup(settings, statuses, now))

    def queue_cleanup(self, settings: ConfigSettings, statuses: list[ServiceStatus], now: datetime) -> None:
        from web.queue_cleanup import due_services

        if (services := due_services(self.engine, settings, statuses, now)) and self.runner:
            self.runner.submit_soon("clear_stuck", "health", "health check: stuck in " + ", ".join(services))


# ---------------------------------------------------------------------------
# what the pages show
# ---------------------------------------------------------------------------


def incidents(engine: Engine, since: datetime, service: str | None = None) -> list[HealthIncident]:
    """incidents that lasted into the period (still open, or ended since then), newest
    first"""
    query = select(HealthIncident).where(
        (HealthIncident.ended_at.is_(None)) | (HealthIncident.ended_at >= since)
    )
    if service:
        query = query.where(HealthIncident.service == service)
    with Session(engine) as session:
        return list(session.scalars(query.order_by(HealthIncident.started_at.desc(), HealthIncident.id.desc())))


def lasted(incident: HealthIncident, now: datetime) -> timedelta:
    return (incident.ended_at or now) - incident.started_at


def span(delta: timedelta) -> str:
    """2d 4h, 3h 12m, 25m; under a check apart is "under 5m" """
    minutes = int(delta.total_seconds() // 60)
    if minutes < CHECK_INTERVAL.total_seconds() // 60:
        return f"under {int(CHECK_INTERVAL.total_seconds() // 60)}m"
    days, minutes = divmod(minutes, 24 * 60)
    hours, minutes = divmod(minutes, 60)
    if days:
        return f"{days}d {hours}h"
    return f"{hours}h {minutes}m" if hours else f"{minutes}m"


def incident_dict(incident: HealthIncident, now: datetime) -> dict[str, Any]:
    return {
        "id": incident.id,
        "service": incident.service,
        "label": LABELS.get(incident.service, incident.service),
        "key": incident.key,
        "level": incident.level,
        "text": incident.text,
        "started_at": incident.started_at,
        "last_seen_at": incident.last_seen_at,
        "ended_at": incident.ended_at,
        "ongoing": incident.ended_at is None,
        "seconds": int(lasted(incident, now).total_seconds()),
        "lasted": span(lasted(incident, now)),
    }


def summary(rows: list[HealthIncident], since: datetime, now: datetime) -> list[dict[str, Any]]:
    """per service: incidents, how many are open, and how long it was down within the
    period"""
    by_service: dict[str, list[HealthIncident]] = defaultdict(list)
    for incident in rows:
        by_service[incident.service].append(incident)
    result = []
    for service in LABELS:
        group = by_service.get(service, [])
        if not group:
            continue
        down = sum(
            ((i.ended_at or now) - max(i.started_at, since) for i in group if i.key == "down"),
            timedelta(),
        )
        result.append(
            {
                "service": service,
                "label": LABELS[service],
                "incidents": len(group),
                "ongoing": sum(i.ended_at is None for i in group),
                "down_seconds": int(down.total_seconds()),
                "down": span(down) if down else None,
            }
        )
    return result
