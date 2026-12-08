"""growth.py - library growth: a snapshot of each Radarr/Sonarr root folder (items, files,
size on disk, its disk's free and total space) every day, kept for good, and before the
first one an estimate of the past from the files the library holds now.

GrowthSync takes today's snapshot at start and every INTERVAL (the day's last one wins).
The first time an arr is read it's also backfilled: a row per root folder at each month's
end before its first snapshot, `estimated`. Only files the library still has are in it
(deleted ones are gone, an upgrade counts at today's size), so the past reads smaller
than it was. A file's arrival is guessed by arrival(): its dateAdded resets on every
upgrade and re-download (the October 2026 disk8 re-downloads would be a spike), so the
item's added date or its air/release date, whichever is later, wins when earlier"""

import json
import logging
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import Engine, delete, select
from sqlalchemy.orm import Session

from arr_client import ArrV3
from config.models import ArrConfig, ConfigSettings, WebDefaults
from logging_config import failure_text
from web.db import AppSetting, LibrarySnapshot
from web.jobs import utc_now
from web.status import ServiceStatus, size
from web.sync import BackgroundSync, SyncError, SyncStatus, save_status

logger = logging.getLogger(__name__)

INTERVAL = timedelta(hours=6)
STATUS_SETTING = "growth_sync"
# the arrs whose past has been estimated, a json list
BACKFILLED_SETTING = "growth_backfilled"
ARRS = ("radarr", "sonarr")
LABELS = {"radarr": "Radarr", "sonarr": "Sonarr"}
# how far back the growth rate for "full in" is read
RATE_WINDOW = timedelta(days=90)
# measured free space this long ago or more is used for the rate, else the library's growth
MIN_MEASURED = timedelta(days=30)
# months on the "added each month" chart
MONTHS_SHOWN = 24
# arrs write 0001-01-01 for no date
NO_DATE_BEFORE = datetime(1900, 1, 1)
# the Library disk card: an error once a disk past a threshold fills within this, a
# warning when no snapshot is this old (the sync is failing)
FILLS_WITHIN = 30
STALE_AFTER = timedelta(days=2)
TB = 1024**4


# ---------------------------------------------------------------------------
# reading the arrs
# ---------------------------------------------------------------------------


class GrowthArr(ArrV3):
    def root_folders(self) -> list[dict[str, Any]]:
        return self._request("GET", "rootfolder")

    def disks(self) -> list[dict[str, Any]]:
        return self._request("GET", "diskspace")

    def media(self, arr: str) -> list[dict[str, Any]]:
        return self._request("GET", "movie" if arr == "radarr" else "series")

    def episode_files(self, series_id: int) -> list[dict[str, Any]]:
        return self._request("GET", "episodefile", params={"seriesId": series_id})

    def episodes(self, series_id: int) -> list[dict[str, Any]]:
        return self._request("GET", "episode", params={"seriesId": series_id})


def parse_time(value: object) -> datetime | None:
    """an arr's iso time as naive utc; None for none, garbage or 0001-01-01"""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(UTC).replace(tzinfo=None)
    return parsed if parsed >= NO_DATE_BEFORE else None


def _int(value: object) -> int:
    try:
        return max(int(value), 0)  # type: ignore[arg-type]
    except TypeError, ValueError:
        return 0


def clean_path(path: object) -> str:
    text = str(path or "")
    return text.rstrip("/") or text


def disk_for(path: str, disks: Iterable[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    """the arr's diskspace entry holding path: the longest mount path it's under"""
    best: Mapping[str, Any] | None = None
    for disk in disks:
        mount = clean_path(disk.get("path"))
        if not mount:
            continue
        under = mount == "/" or path == mount or path.startswith(mount + "/")
        if under and (best is None or len(mount) > len(clean_path(best.get("path")))):
            best = disk
    return best


# ---------------------------------------------------------------------------
# today's snapshot
# ---------------------------------------------------------------------------


@dataclass
class RootTotals:
    items: int = 0
    files: int = 0
    size: int = 0


def media_totals(arr: str, media: Iterable[Mapping[str, Any]]) -> dict[str, RootTotals]:
    """per root folder: items with a file, their files and size on disk. A movie is one
    file; a series' come from its statistics"""
    totals: dict[str, RootTotals] = defaultdict(RootTotals)
    for item in media:
        root = clean_path(item.get("rootFolderPath"))
        if not root:
            continue
        if arr == "radarr":
            files = 1 if item.get("hasFile") else 0
            size = _int(item.get("sizeOnDisk"))
        else:
            stats = item.get("statistics") or {}
            files = _int(stats.get("episodeFileCount"))
            size = _int(stats.get("sizeOnDisk"))
        t = totals[root]  # every root an item is in shows, even with nothing on disk yet
        if files:
            t.items += 1
            t.files += files
            t.size += size
    return totals


def snapshot_rows(
    arr: str,
    day: date,
    roots: list[Mapping[str, Any]],
    disks: list[Mapping[str, Any]],
    totals: Mapping[str, RootTotals],
    now: datetime,
) -> list[dict[str, Any]]:
    """a row per root folder: the arr's root folders, and any other an item is in"""
    free = {clean_path(r.get("path")): r.get("freeSpace") for r in roots}
    paths = sorted(set(free) | set(totals))
    rows = []
    for path in paths:
        t = totals.get(path, RootTotals())
        disk = disk_for(path, disks)
        free_bytes = free.get(path)
        if free_bytes is None and disk is not None:
            free_bytes = disk.get("freeSpace")
        rows.append(
            {
                "taken_on": day,
                "arr": arr,
                "root_folder": path,
                "items": t.items,
                "files": t.files,
                "size_bytes": t.size,
                "free_bytes": _int(free_bytes) if free_bytes is not None else None,
                "total_bytes": (_int(disk.get("totalSpace")) or None) if disk else None,
                "disk": clean_path(disk.get("path")) if disk else None,
                "estimated": False,
                "recorded_at": now,
            }
        )
    return rows


# ---------------------------------------------------------------------------
# the past, estimated
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FileFact:
    """a file the library has now: its root folder, item, size and when it arrived, and
    for sonarr the episodes it holds (its statistics count episodes with a file)"""

    root: str
    item: int
    size: int
    arrived: datetime
    episodes: int = 1


def arrival(file_added: datetime | None, item_added: datetime | None, aired: datetime | None) -> datetime | None:
    """when a file's content arrived. Its dateAdded is when this copy was imported, reset
    by upgrades and re-downloads, so it's only an upper bound; it can't have come before
    the item was added or aired, and that later date is what usually happened"""
    known = [d for d in (item_added, aired) if d is not None]
    lower = max(known) if known else None
    if file_added is None:
        return lower
    if lower is None:
        return file_added
    return min(file_added, lower)


def movie_facts(movies: Iterable[Mapping[str, Any]]) -> list[FileFact]:
    facts = []
    for movie in movies:
        file = movie.get("movieFile")
        root = clean_path(movie.get("rootFolderPath"))
        if not movie.get("hasFile") or not isinstance(file, Mapping) or not root:
            continue
        when = arrival(
            parse_time(file.get("dateAdded")),
            parse_time(movie.get("added")),
            parse_time(movie.get("releaseDate")),
        )
        if when is not None:
            size = _int(file.get("size")) or _int(movie.get("sizeOnDisk"))
            facts.append(FileFact(root, _int(movie.get("id")), size, when))
    return facts


def series_facts(
    series: Mapping[str, Any], files: Iterable[Mapping[str, Any]], episodes: Iterable[Mapping[str, Any]]
) -> list[FileFact]:
    """a series' files; a multi-episode file aired with its first episode"""
    root = clean_path(series.get("rootFolderPath"))
    if not root:
        return []
    aired: dict[int, datetime] = {}
    held: dict[int, int] = defaultdict(int)
    for episode in episodes:
        file_id = _int(episode.get("episodeFileId"))
        if not file_id:
            continue
        held[file_id] += 1
        when = parse_time(episode.get("airDateUtc"))
        if when is not None and (file_id not in aired or when < aired[file_id]):
            aired[file_id] = when
    added = parse_time(series.get("added"))
    facts = []
    for file in files:
        file_id = _int(file.get("id"))
        when = arrival(parse_time(file.get("dateAdded")), added, aired.get(file_id))
        if when is not None:
            facts.append(
                FileFact(root, _int(series.get("id")), _int(file.get("size")), when, held.get(file_id) or 1)
            )
    return facts


def month_end(day: date) -> date:
    following = date(day.year + day.month // 12, day.month % 12 + 1, 1)
    return following - timedelta(days=1)


def month_ends(first: date, before: date) -> list[date]:
    """the last day of every month from first's to the one before `before`'s"""
    ends = []
    end = month_end(first)
    while end < before.replace(day=1):
        ends.append(end)
        end = month_end(end + timedelta(days=1))
    return ends


def backfill_rows(arr: str, facts: list[FileFact], before: date, now: datetime) -> list[dict[str, Any]]:
    """a row per root folder at each month's end before `before`, counting the files
    that had arrived by then"""
    by_root: dict[str, list[FileFact]] = defaultdict(list)
    for fact in facts:
        by_root[fact.root].append(fact)
    rows = []
    for root, root_facts in sorted(by_root.items()):
        root_facts.sort(key=lambda f: f.arrived)
        items: set[int] = set()
        files = size = 0
        i = 0
        for end in month_ends(root_facts[0].arrived.date(), before):
            limit = datetime.combine(end, datetime.max.time())
            while i < len(root_facts) and root_facts[i].arrived <= limit:
                items.add(root_facts[i].item)
                files += root_facts[i].episodes
                size += root_facts[i].size
                i += 1
            rows.append(
                {
                    "taken_on": end,
                    "arr": arr,
                    "root_folder": root,
                    "items": len(items),
                    "files": files,
                    "size_bytes": size,
                    "free_bytes": None,
                    "total_bytes": None,
                    "disk": None,
                    "estimated": True,
                    "recorded_at": now,
                }
            )
    return rows


# ---------------------------------------------------------------------------
# the sync
# ---------------------------------------------------------------------------


def backfilled(engine: Engine) -> set[str]:
    with Session(engine) as session:
        setting = session.get(AppSetting, BACKFILLED_SETTING)
    try:
        return set(json.loads(setting.value)) if setting else set()
    except ValueError, TypeError:
        return set()


def _mark_backfilled(session: Session, arrs: set[str], now: datetime) -> None:
    setting = session.get(AppSetting, BACKFILLED_SETTING) or AppSetting(key=BACKFILLED_SETTING)
    setting.value = json.dumps(sorted(arrs))
    setting.updated_at = now
    session.add(setting)


def save_snapshot(engine: Engine, arr: str, rows: list[dict[str, Any]]) -> None:
    """today's rows replace any taken earlier today"""
    if not rows:
        return
    with Session(engine) as session:
        session.execute(
            delete(LibrarySnapshot).where(
                LibrarySnapshot.arr == arr,
                LibrarySnapshot.taken_on == rows[0]["taken_on"],
                LibrarySnapshot.estimated.is_(False),
            )
        )
        session.add_all(LibrarySnapshot(**row) for row in rows)
        session.commit()


def save_backfill(engine: Engine, arr: str, rows: list[dict[str, Any]], now: datetime) -> None:
    """the estimated rows, replacing any earlier estimate, and the arr marked done"""
    with Session(engine) as session:
        session.execute(
            delete(LibrarySnapshot).where(
                LibrarySnapshot.arr == arr, LibrarySnapshot.estimated.is_(True)
            )
        )
        session.add_all(LibrarySnapshot(**row) for row in rows)
        setting = session.get(AppSetting, BACKFILLED_SETTING)
        try:
            done = set(json.loads(setting.value)) if setting else set()
        except ValueError, TypeError:
            done = set()
        _mark_backfilled(session, done | {arr}, now)
        session.commit()


def first_snapshot(engine: Engine, arr: str) -> date | None:
    with Session(engine) as session:
        return session.scalar(
            select(LibrarySnapshot.taken_on)
            .where(LibrarySnapshot.arr == arr, LibrarySnapshot.estimated.is_(False))
            .order_by(LibrarySnapshot.taken_on)
            .limit(1)
        )


def read_facts(api: GrowthArr, arr: str, media: list[dict[str, Any]]) -> list[FileFact]:
    """every file the arr has, for the backfill: radarr's come with its movies, sonarr's
    take two requests per series with files (~0.05s each)"""
    if arr == "radarr":
        return movie_facts(media)
    facts = []
    for series in media:
        if not _int((series.get("statistics") or {}).get("episodeFileCount")):
            continue
        series_id = _int(series.get("id"))
        facts += series_facts(series, api.episode_files(series_id), api.episodes(series_id))
    return facts


def sync_arr(engine: Engine, arr: str, config: ArrConfig, now: datetime) -> int:
    """today's snapshot of one arr, and its past the first time; returns its items"""
    api = GrowthArr(config.baseurl or "", config.apikey or "")
    roots = api.root_folders()
    disks = api.disks()
    media = api.media(arr)
    totals = media_totals(arr, media)
    save_snapshot(engine, arr, snapshot_rows(arr, now.date(), roots, disks, totals, now))
    if arr not in backfilled(engine):
        first = first_snapshot(engine, arr) or now.date()
        facts = read_facts(api, arr, media)
        rows = backfill_rows(arr, facts, first, now)
        save_backfill(engine, arr, rows, now)
        logger.info(
            "WEB\t Library growth: estimated %s's past from %d files, %d monthly rows",
            LABELS[arr],
            len(facts),
            len(rows),
        )
    return sum(t.items for t in totals.values())


def connected(settings: ConfigSettings) -> dict[str, ArrConfig]:
    arrs = {}
    for arr in ARRS:
        config = getattr(settings, arr)
        if config is not None and config.baseurl and config.apikey:
            arrs[arr] = config
    return arrs


def sync(engine: Engine, settings: ConfigSettings) -> SyncStatus:
    status = SyncStatus(started_at=utc_now())
    try:
        arrs = connected(settings)
        if not arrs:
            raise SyncError("Connect Radarr or Sonarr to track the library's growth")
        errors = []
        for arr, config in arrs.items():
            try:
                status.library_items += sync_arr(engine, arr, config, status.started_at)
            except Exception as e:
                logger.warning("WEB\t Library growth: %s failed: %s", LABELS[arr], failure_text(e))
                errors.append(f"{LABELS[arr]}: {failure_text(e)}")
        status.error = "; ".join(errors) or None
    except SyncError as e:
        status.error = str(e)
    status.finished_at = utc_now()
    save_status(engine, status, STATUS_SETTING)
    return status


class GrowthSync(BackgroundSync):
    """at start, every INTERVAL and when sync_now() is called"""

    interval = INTERVAL
    status_key = STATUS_SETTING
    thread_name = "growth-sync"

    def sync(self, settings: ConfigSettings) -> SyncStatus:
        return sync(self.engine, settings)


# ---------------------------------------------------------------------------
# what it means
# ---------------------------------------------------------------------------


@dataclass
class Point:
    day: date
    items: int
    files: int
    size: int
    estimated: bool


@dataclass
class Root:
    arr: str
    path: str
    items: int
    files: int
    size: int
    # size this long ago, None before the data starts
    size_30d: int | None
    size_365d: int | None
    # in the latest snapshot: False for a root folder the arr no longer has
    current: bool
    share: float = 0.0

    @property
    def change_30d(self) -> int | None:
        return None if self.size_30d is None else self.size - self.size_30d

    @property
    def change_365d(self) -> int | None:
        return None if self.size_365d is None else self.size - self.size_365d


@dataclass
class Month:
    end: date
    size: int
    # size added that month (negative when more left than came)
    added: int | None
    estimated: bool


@dataclass
class Forecast:
    """when a disk fills at the current rate"""

    disk: str
    arrs: list[str]
    free: int
    total: int
    # bytes a day, None when it isn't growing
    rate: float | None
    # "measured" (free space over time) or "library" (the library's growth)
    basis: str
    days_left: int | None


@dataclass
class Report:
    roots: list[Root] = field(default_factory=list)
    months: list[Month] = field(default_factory=list)
    forecasts: list[Forecast] = field(default_factory=list)
    size: int = 0
    items: int = 0
    files: int = 0
    # the first and the newest measured day, None before any
    measured_since: date | None = None
    newest: date | None = None
    estimated_since: date | None = None


def value_at(points: list[Point], day: date) -> Point | None:
    """the latest point on or before day"""
    found = None
    for point in points:
        if point.day > day:
            break
        found = point
    return found


def series_by_root(rows: Iterable[LibrarySnapshot]) -> dict[tuple[str, str], list[Point]]:
    series: dict[tuple[str, str], list[Point]] = defaultdict(list)
    for row in rows:
        series[(row.arr, row.root_folder)].append(
            Point(row.taken_on, row.items, row.files, row.size_bytes, row.estimated)
        )
    for points in series.values():
        points.sort(key=lambda p: p.day)
    return series


def total_at(series: Mapping[tuple[str, str], list[Point]], day: date) -> tuple[int, bool] | None:
    """every root folder's size on a day, and whether any of it is estimated; None
    before the data starts"""
    found = [p for points in series.values() if (p := value_at(points, day)) is not None]
    if not found:
        return None
    return sum(p.size for p in found), any(p.estimated for p in found)


def forecasts(rows: list[LibrarySnapshot], series: Mapping[tuple[str, str], list[Point]], today: date) -> list[Forecast]:
    """per disk (the arrs' diskspace mount and its size: radarr's and sonarr's /data
    are one disk when both report the same size)"""
    latest: dict[tuple[str, int], list[LibrarySnapshot]] = defaultdict(list)
    newest_day = max((r.taken_on for r in rows if not r.estimated), default=None)
    if newest_day is None:
        return []
    for row in rows:
        if not row.estimated and row.taken_on == newest_day and row.disk and row.total_bytes:
            latest[(row.disk, row.total_bytes)].append(row)
    result = []
    for (disk, total), disk_rows in sorted(latest.items()):
        free = min(r.free_bytes for r in disk_rows if r.free_bytes is not None) if any(
            r.free_bytes is not None for r in disk_rows
        ) else None
        if free is None:
            continue
        keys = {(r.arr, r.root_folder) for r in disk_rows}
        # measured: the disk's free space RATE_WINDOW ago, if it was snapshotted that long
        since = today - RATE_WINDOW
        past = [
            r for r in rows
            if not r.estimated and r.disk == disk and r.total_bytes == total
            and r.free_bytes is not None and r.taken_on >= since
        ]
        rate: float | None = None
        basis = "library"
        if past:
            oldest_day = min(r.taken_on for r in past)
            if (newest_day - oldest_day) >= MIN_MEASURED:
                then = min(r.free_bytes for r in past if r.taken_on == oldest_day)  # type: ignore[type-var]
                rate = (then - free) / (newest_day - oldest_day).days
                basis = "measured"
        if basis == "library":
            # only root folders with a size at both ends: one with no data back then
            # (not estimated yet) would count its whole size as growth
            disk_series = {
                k: v for k, v in series.items() if k in keys and value_at(v, since) is not None
            }
            now_total = total_at(disk_series, today)
            then_total = total_at(disk_series, since)
            if now_total and then_total:
                rate = (now_total[0] - then_total[0]) / RATE_WINDOW.days
        days_left = int(free / rate) if rate and rate > 0 else None
        result.append(
            Forecast(
                disk, sorted({LABELS[r.arr] for r in disk_rows}), free, total,
                rate if rate and rate > 0 else None, basis, days_left,
            )
        )
    return result


def report(rows: list[LibrarySnapshot], today: date) -> Report:
    out = Report()
    if not rows:
        return out
    series = series_by_root(rows)
    measured = [r.taken_on for r in rows if not r.estimated]
    estimated = [r.taken_on for r in rows if r.estimated]
    out.measured_since = min(measured) if measured else None
    out.estimated_since = min(estimated) if estimated else None
    newest = out.newest = max(measured) if measured else None
    for (arr, path), points in sorted(series.items()):
        last = points[-1]
        before_30 = value_at(points, today - timedelta(days=30))
        before_365 = value_at(points, today - timedelta(days=365))
        out.roots.append(
            Root(
                arr, path, last.items, last.files, last.size,
                before_30.size if before_30 else None,
                before_365.size if before_365 else None,
                current=newest is not None and last.day == newest and not last.estimated,
            )
        )
    current = [r for r in out.roots if r.current] or out.roots
    out.size = sum(r.size for r in current)
    out.items = sum(r.items for r in current)
    out.files = sum(r.files for r in current)
    for root in out.roots:
        root.share = 100 * root.size / out.size if out.size and root.current else 0.0
    out.roots.sort(key=lambda r: (not r.current, -r.size))
    first = min(p.day for points in series.values() for p in points)
    ends = month_ends(first, today) + [today]
    previous: int | None = None
    for end in ends:
        total = total_at(series, end)
        if total is None:
            continue
        size, is_estimate = total
        out.months.append(Month(end, size, None if previous is None else size - previous, is_estimate))
        previous = size
    out.forecasts = forecasts(rows, series, today)
    return out


def load_report(engine: Engine, today: date) -> Report:
    with Session(engine) as session:
        rows = list(session.scalars(select(LibrarySnapshot)))
    return report(rows, today)


# ---------------------------------------------------------------------------
# the status page's Library disk card
# ---------------------------------------------------------------------------


def how_long(days: int) -> str:
    """days as the unit a person would say"""
    if days < 60:
        return f"{days} day{'s' if days != 1 else ''}"
    if days < 730:
        return f"{round(days / 30.4)} months"
    years = days / 365.25
    return f"{years:.1f} years" if years < 10 else f"{years:.0f} years"


def used_percent(f: Forecast) -> float:
    return 100 * (f.total - f.free) / f.total if f.total else 0.0


def disk_problem(f: Forecast, web: WebDefaults) -> tuple[str, str] | None:
    """(level, text) when a disk is past [web] disk_full_percent or under
    disk_min_free_tb (0 turns either off); an error when it fills within FILLS_WITHIN days"""
    used = used_percent(f)
    reasons = []
    if web.disk_full_percent and used >= web.disk_full_percent:
        reasons.append(f"the warning is at {web.disk_full_percent}% full")
    if web.disk_min_free_tb and f.free < web.disk_min_free_tb * TB:
        reasons.append(f"the warning is under {web.disk_min_free_tb:,} TB free")
    if not reasons:
        return None
    text = f"{f.disk} is {used:.0f}% full, {size(f.free)} free of {size(f.total)}"
    if f.days_left is not None:
        text += f", full in about {how_long(f.days_left)} at the current rate"
    text += f" ({' and '.join(reasons)})"
    level = "bad" if f.days_left is not None and f.days_left <= FILLS_WITHIN else "warn"
    return level, text


def library_answers(status: ServiceStatus, r: Report, web: WebDefaults, today: date) -> ServiceStatus:
    """the card from the growth report: off before any snapshot, a disk past a
    threshold a problem keyed fill:<disk>, an old snapshot a warning"""
    if r.measured_since is None:
        status.state = "off"
        return status
    newest = r.newest
    summary = []
    for f in r.forecasts:
        used = f"{used_percent(f):.0f}% used, {size(f.free)} free of {size(f.total)}"
        full = f"full in about {how_long(f.days_left)}" if f.days_left is not None else "not filling"
        status.facts.append((f.disk, f"{used} · {full}"))
        summary.append(f"{f.disk} {used_percent(f):.0f}% used, {full}")
        if found := disk_problem(f, web):
            status.problem(found[0], found[1], f"fill:{f.disk}")
    status.facts.append(("Library", f"{size(r.size)} in {r.items:,} movies and shows"))
    if newest is not None and today - newest >= STALE_AFTER:
        status.problem(
            "warn",
            f"Library growth hasn't been read since {newest.isoformat()}, see Library → Growth",
            "stale",
        )
    status.summary = "; ".join(summary)
    return status


def library_status(engine: Engine, web: WebDefaults, today: date) -> ServiceStatus:
    """the Library disk card; a database problem is its error rather than the page's"""
    status = ServiceStatus("library", "Library disk")
    try:
        r = load_report(engine, today)
    except Exception:
        logger.exception("WEB\t Couldn't read the library snapshots")
        status.error = "Couldn't read the library snapshots from the database (see the web log)"
        status.state = "bad"
        return status
    return library_answers(status, r, web, today)
