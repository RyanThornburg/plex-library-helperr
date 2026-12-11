"""results.py - what a job changed, or would have changed in a dry run"""

import logging
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal

logger = logging.getLogger(__name__)

# done: applied, dry_run: planned only, blocked: a safety check stopped it, failed: an api call failed
Status = Literal["done", "dry_run", "blocked", "failed"]

JOBS = ("movers", "removers", "duplicates", "empty_trash", "clear_stuck", "trash_sync")


def utc_now() -> datetime:
    """naive utc: how every time is stored and compared (arrapi's dates, the database)"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


@dataclass
class Change:
    """one change to a service: a bulk edit, a series removal, a library's trash, a scan"""

    service: str  # RADARR, SONARR, PLEX, AUTOSCAN
    action: str  # move, profile, remove, empty_trash, scan, refresh
    target: str  # root folder, quality profile, series title or plex library
    items: list[str]  # media titles, season/episode labels or folders
    status: Status
    detail: str = ""


@dataclass
class PlannedFile:
    id: int
    path: str


@dataclass
class PlannedRemoval:
    """one series' or movie's removal as planned, or the duplicate versions of a plex
    item, kept with the run so it can be reviewed and approved (see remover.run_removers',
    movie_remover.run_movie_removers' and duplicates.run_duplicates' `approved`). A
    duplicate's files are its versions' parts, each with the version's media id"""

    media_id: int  # the series id in sonarr, the movie id in radarr, or plex's rating key
    title: str
    rule: str
    labels: list[str]
    files: list[PlannedFile]
    status: Status
    detail: str = ""
    service: str = "SONARR"  # SONARR, RADARR, or PLEX for duplicate versions


@dataclass
class PlannedChange:
    """one change to an arr's settings a trash_sync run planned (trash_guides): a custom
    format to add or update, a quality profile's scores/settings, or the quality sizes.
    Approved by key, and applied only when the change worked out again from fresh data
    still has the same fingerprint, so what's applied is what was reviewed"""

    service: str  # RADARR or SONARR
    # radarr:format:<trash id>, radarr:profile:<profile id>, radarr:profile_add:<name>, radarr:sizes
    key: str
    kind: str  # format_add, format_update, profile, profile_add, sizes
    title: str
    lines: list[str]
    fingerprint: str
    status: Status
    detail: str = ""
    # the same change as data for the pages' tables (trash_guides' *_diff); runs from
    # before it have only lines
    diff: dict[str, Any] = field(default_factory=dict)


@dataclass
class TrashedItem:
    """a fully deleted plex item (no version left) that emptying the trash removes from
    the library. Upgrade leftovers, items with a version still there, are only counted"""

    library: str
    title: str
    files: list[str]
    # the removers run that deleted its files, when the web app knows
    removed_by_run: int | None = None


@dataclass
class JobResult:
    """everything a job run changed, the folders/libraries left to scan, errors that
    stopped part of the job early and warnings about what was left out without failing
    the run (details of skipped media stay in the log)"""

    job: str
    changes: list[Change] = field(default_factory=list[Change])
    scan_dirs: set[str] = field(default_factory=set[str])
    plex_libraries: set[str] = field(default_factory=set[str])
    errors: list[str] = field(default_factory=list[str])
    warnings: list[str] = field(default_factory=list[str])
    removals: list[PlannedRemoval] = field(default_factory=list[PlannedRemoval])
    trash: list[TrashedItem] = field(default_factory=list[TrashedItem])
    # trash_sync: the planned or applied changes, and the guides' commit they're from
    plan: list[PlannedChange] = field(default_factory=list[PlannedChange])
    guide_commit: str | None = None

    @property
    def failed(self) -> bool:
        return bool(self.errors) or any(c.status == "failed" for c in [*self.changes, *self.plan])

    def to_dict(self) -> dict[str, Any]:
        """json-safe, for storing with a job run"""
        return {
            "job": self.job,
            "changes": [asdict(c) for c in self.changes],
            "scan_dirs": sorted(self.scan_dirs),
            "plex_libraries": sorted(self.plex_libraries),
            "errors": list(self.errors),
            "warnings": list(self.warnings),
            "removals": [asdict(r) for r in self.removals],
            "trash": [asdict(t) for t in self.trash],
            "plan": [asdict(p) for p in self.plan],
            "guide_commit": self.guide_commit,
        }

    def log_summary(self) -> None:
        logger.info(
            "SUMMARY %s: %s changes, %s errors, %s warnings",
            self.job,
            len(self.changes),
            len(self.errors),
            len(self.warnings),
        )
        for c in self.changes:
            extra = [f"{len(c.items)} items"] if c.items else []
            extra += [c.detail] if c.detail else []
            logger.info(
                "SUMMARY %s %s [%s] %s%s",
                c.service,
                c.action,
                c.status,
                c.target,
                f" ({', '.join(extra)})" if extra else "",
            )
        for e in self.errors:
            logger.error("SUMMARY %s", e)
        for w in self.warnings:
            logger.warning("SUMMARY %s", w)
