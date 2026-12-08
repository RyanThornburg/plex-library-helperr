"""Tests for library growth: snapshots of each root folder, the estimated past, the
report and its page"""

from datetime import date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from config.models import ArrConfig, ConfigSettings
from tests.test_web import ORIGIN, FakeKeys, auth
from tests.test_web import settings  # noqa: F401 (fixture)
from web import growth
from web.app import create_app
from web.db import LibrarySnapshot, make_engine, migrate
from web.growth import (
    FileFact,
    Point,
    RootTotals,
    arrival,
    backfill_rows,
    disk_for,
    media_totals,
    month_ends,
    movie_facts,
    parse_time,
    report,
    series_facts,
    snapshot_rows,
    value_at,
)
from web.growth_routes import added_chart, how_long, level, nice_step, size_chart
from web.sync import sync_status

GB = 1024**3
TB = 1024**4
DISKS = [
    {"path": "/", "freeSpace": 1, "totalSpace": 2},
    {"path": "/data", "freeSpace": 36 * TB, "totalSpace": 128 * TB},
]
ROOTS = [
    {"path": "/data/media/movies/movies", "freeSpace": 36 * TB},
    {"path": "/data/media/movies/movies-kids/", "freeSpace": 36 * TB},
]


@pytest.fixture
def engine(tmp_path):
    engine = make_engine(tmp_path / "helperr.db")
    migrate(engine)
    return engine


def movie(id, root="/data/media/movies/movies", size=10 * GB, added="2020-01-01T00:00:00Z", file_added="2020-01-02T00:00:00Z", release=None, has_file=True):
    return {
        "id": id, "rootFolderPath": root, "hasFile": has_file, "sizeOnDisk": size if has_file else 0,
        "added": added, "releaseDate": release,
        "movieFile": {"size": size, "dateAdded": file_added} if has_file else None,
    }


def series(id, root="/data/media/tv/tv", files=2, size=4 * GB, added="2019-06-01T00:00:00Z"):
    return {
        "id": id, "rootFolderPath": root, "added": added,
        "statistics": {"episodeFileCount": files, "sizeOnDisk": size},
    }


# ---------------------------------------------------------------------------
# reading
# ---------------------------------------------------------------------------


class TestParsing:
    def test_times(self):
        assert parse_time("2022-10-31T16:30:56Z") == datetime(2022, 10, 31, 16, 30, 56)
        assert parse_time("2022-10-31T12:00:00-04:00") == datetime(2022, 10, 31, 16, 0)
        assert parse_time("0001-01-01T00:00:00Z") is None
        assert parse_time("soon") is None
        assert parse_time(None) is None

    def test_disk_is_the_longest_mount_holding_the_path(self):
        assert disk_for("/data/media/tv", DISKS)["path"] == "/data"
        assert disk_for("/database", DISKS)["path"] == "/"
        assert disk_for("/x", [{"path": "/data"}]) is None


class TestArrival:
    def test_an_upgraded_file_arrived_when_the_item_did(self):
        # re-downloaded in 2026, the movie came in 2020
        assert arrival(datetime(2026, 10, 12), datetime(2020, 1, 1), None) == datetime(2020, 1, 1)

    def test_a_file_cant_arrive_before_it_aired(self):
        assert arrival(datetime(2024, 5, 3), datetime(2016, 1, 1), datetime(2024, 5, 2)) == datetime(2024, 5, 2)

    def test_the_file_date_is_the_latest_it_could_be(self):
        # requested before release, found earlier than the release date says
        assert arrival(datetime(2023, 1, 5), datetime(2022, 6, 1), datetime(2023, 3, 1)) == datetime(2023, 1, 5)

    def test_missing_dates(self):
        assert arrival(None, datetime(2020, 1, 1), None) == datetime(2020, 1, 1)
        assert arrival(datetime(2020, 1, 1), None, None) == datetime(2020, 1, 1)
        assert arrival(None, None, None) is None

    def test_movie_facts(self):
        facts = movie_facts([
            movie(1, file_added="2026-10-12T00:00:00Z"),
            movie(2, has_file=False),
            movie(3, release="0001-01-01T00:00:00Z", added="2021-03-01T00:00:00Z", file_added="2021-03-02T00:00:00Z"),
        ])
        assert [(f.item, f.arrived) for f in facts] == [(1, datetime(2020, 1, 1)), (3, datetime(2021, 3, 1))]
        assert facts[0].size == 10 * GB

    def test_series_facts_use_each_files_first_episode(self):
        s = series(5, added="2016-01-01T00:00:00Z")
        files = [
            {"id": 11, "size": GB, "dateAdded": "2026-10-12T00:00:00Z"},  # re-downloaded
            {"id": 12, "size": 2 * GB, "dateAdded": "2024-05-03T00:00:00Z"},
        ]
        episodes = [
            {"episodeFileId": 11, "airDateUtc": "2015-01-01T00:00:00Z"},
            {"episodeFileId": 12, "airDateUtc": "2024-05-02T01:00:00Z"},
            {"episodeFileId": 12, "airDateUtc": "2024-05-02T02:00:00Z"},  # multi-episode file
            {"episodeFileId": 0, "airDateUtc": "2024-06-01T00:00:00Z"},  # no file
        ]
        facts = series_facts(s, files, episodes)
        assert [(f.size, f.arrived, f.episodes) for f in facts] == [
            (GB, datetime(2016, 1, 1), 1),
            (2 * GB, datetime(2024, 5, 2, 1), 2),
        ]


class TestSnapshot:
    def test_radarr_totals_per_root(self):
        totals = media_totals("radarr", [movie(1), movie(2, size=5 * GB), movie(3, has_file=False, root="/data/media/movies/movies-kids")])
        assert totals["/data/media/movies/movies"] == RootTotals(2, 2, 15 * GB)
        # a root with only missing movies is still there, empty
        assert totals["/data/media/movies/movies-kids"] == RootTotals()

    def test_sonarr_totals_come_from_statistics(self):
        totals = media_totals("sonarr", [series(1), series(2, files=0, size=0)])
        assert totals["/data/media/tv/tv"] == RootTotals(1, 2, 4 * GB)

    def test_rows_cover_every_root_folder(self):
        now = datetime(2026, 12, 8, 12)
        rows = snapshot_rows("radarr", now.date(), ROOTS, DISKS, {"/data/media/movies/movies": RootTotals(2, 2, 15 * GB)}, now)
        by_root = {r["root_folder"]: r for r in rows}
        assert set(by_root) == {"/data/media/movies/movies", "/data/media/movies/movies-kids"}
        movies = by_root["/data/media/movies/movies"]
        assert (movies["items"], movies["size_bytes"], movies["free_bytes"], movies["total_bytes"], movies["disk"]) == (
            2, 15 * GB, 36 * TB, 128 * TB, "/data"
        )
        assert by_root["/data/media/movies/movies-kids"]["size_bytes"] == 0


class TestBackfill:
    def test_month_ends(self):
        assert month_ends(date(2025, 11, 15), date(2026, 2, 3)) == [
            date(2025, 11, 30), date(2025, 12, 31), date(2026, 1, 31)
        ]
        assert month_ends(date(2026, 2, 1), date(2026, 2, 28)) == []

    def test_rows_count_what_had_arrived_by_each_months_end(self):
        now = datetime(2026, 3, 10)
        facts = [
            FileFact("/tv", 1, GB, datetime(2026, 1, 5)),
            FileFact("/tv", 1, GB, datetime(2026, 1, 31, 23, 59)),
            FileFact("/tv", 2, 3 * GB, datetime(2026, 2, 20), episodes=2),
        ]
        rows = backfill_rows("sonarr", facts, date(2026, 3, 10), now)
        assert [(r["taken_on"], r["items"], r["files"], r["size_bytes"]) for r in rows] == [
            (date(2026, 1, 31), 1, 2, 2 * GB),
            (date(2026, 2, 28), 2, 4, 5 * GB),
        ]
        assert all(r["estimated"] and r["free_bytes"] is None for r in rows)


# ---------------------------------------------------------------------------
# the sync
# ---------------------------------------------------------------------------


class FakeArr:
    calls: list[str] = []
    fail: set[str] = set()

    def __init__(self, baseurl, apikey):
        self.arr = "radarr" if "radarr" in baseurl else "sonarr"

    def root_folders(self):
        if self.arr in FakeArr.fail:
            raise ConnectionError("refused")
        return ROOTS if self.arr == "radarr" else [{"path": "/data/media/tv/tv", "freeSpace": 36 * TB}]

    def disks(self):
        return DISKS

    def media(self, arr):
        if arr == "radarr":
            return [movie(1), movie(2, file_added="2026-10-12T00:00:00Z", added="2024-02-01T00:00:00Z")]
        return [series(7)]

    def episode_files(self, series_id):
        FakeArr.calls.append(f"files {series_id}")
        return [{"id": 1, "size": 2 * GB, "dateAdded": "2019-06-02T00:00:00Z"}, {"id": 2, "size": 2 * GB, "dateAdded": "2025-01-01T00:00:00Z"}]

    def episodes(self, series_id):
        return [{"episodeFileId": 2, "airDateUtc": "2024-12-30T00:00:00Z"}]


def two_arrs() -> ConfigSettings:
    return ConfigSettings(
        plex=None,
        radarr=ArrConfig(baseurl="http://radarr", apikey="k", tag=None),
        sonarr=ArrConfig(baseurl="http://sonarr", apikey="k", tag=None),
    )


@pytest.fixture
def fake_arr(monkeypatch):
    FakeArr.calls = []
    FakeArr.fail = set()
    monkeypatch.setattr(growth, "GrowthArr", FakeArr)
    return FakeArr


def snapshots(engine, estimated=None):
    with Session(engine) as session:
        query = select(LibrarySnapshot).order_by(LibrarySnapshot.arr, LibrarySnapshot.taken_on, LibrarySnapshot.root_folder)
        if estimated is not None:
            query = query.where(LibrarySnapshot.estimated.is_(estimated))
        return list(session.scalars(query))


class TestSync:
    def test_first_sync_snapshots_and_estimates_the_past(self, engine, fake_arr):
        status = growth.sync(engine, two_arrs())
        assert status.error is None
        assert status.library_items == 3
        today = snapshots(engine, estimated=False)
        assert {(r.arr, r.root_folder, r.items) for r in today} == {
            ("radarr", "/data/media/movies/movies", 2),
            ("radarr", "/data/media/movies/movies-kids", 0),
            ("sonarr", "/data/media/tv/tv", 1),
        }
        past = snapshots(engine, estimated=True)
        radarr = [r for r in past if r.arr == "radarr"]
        # the 2026 re-download counts from 2024, when the movie was added
        assert radarr[0].taken_on == date(2020, 1, 31) and radarr[0].items == 1
        feb_2024 = next(r for r in radarr if r.taken_on == date(2024, 2, 29))
        assert feb_2024.items == 2 and feb_2024.size_bytes == 20 * GB
        sonarr = [r for r in past if r.arr == "sonarr"]
        assert sonarr[0].taken_on == date(2019, 6, 30) and sonarr[0].files == 1
        assert next(r for r in sonarr if r.taken_on == date(2024, 12, 31)).files == 2
        assert fake_arr.calls == ["files 7"]
        assert growth.backfilled(engine) == {"radarr", "sonarr"}

    def test_later_syncs_replace_todays_snapshot_and_dont_estimate_again(self, engine, fake_arr):
        growth.sync(engine, two_arrs())
        estimated = len(snapshots(engine, estimated=True))
        growth.sync(engine, two_arrs())
        assert len(snapshots(engine, estimated=False)) == 3
        assert len(snapshots(engine, estimated=True)) == estimated
        assert fake_arr.calls == ["files 7"]

    def test_one_arr_failing_keeps_the_other(self, engine, fake_arr):
        fake_arr.fail = {"sonarr"}
        status = growth.sync(engine, two_arrs())
        assert status.error.startswith("Sonarr:")
        assert {r.arr for r in snapshots(engine)} == {"radarr"}
        assert growth.backfilled(engine) == {"radarr"}
        # sonarr's past is estimated once it can be read
        fake_arr.fail = set()
        growth.sync(engine, two_arrs())
        assert growth.backfilled(engine) == {"radarr", "sonarr"}

    def test_no_arrs(self, engine, fake_arr):
        status = growth.sync(engine, ConfigSettings(plex=None, radarr=None, sonarr=None))
        assert "Connect Radarr or Sonarr" in status.error
        assert sync_status(engine, growth.STATUS_SETTING).error == status.error


# ---------------------------------------------------------------------------
# the report
# ---------------------------------------------------------------------------


def row(day, size, arr="radarr", root="/data/movies", estimated=False, free=None, total=128 * TB, items=1, files=1):
    return LibrarySnapshot(
        taken_on=day, arr=arr, root_folder=root, items=items, files=files, size_bytes=size,
        free_bytes=None if estimated else free, total_bytes=None if estimated else total,
        disk=None if estimated else "/data", estimated=estimated, recorded_at=datetime(2026, 12, 8),
    )


class TestReport:
    def test_value_at(self):
        points = [Point(date(2026, 1, 31), 1, 1, 10, True), Point(date(2026, 2, 28), 1, 1, 20, True)]
        assert value_at(points, date(2026, 1, 1)) is None
        assert value_at(points, date(2026, 2, 27)).size == 10
        assert value_at(points, date(2026, 3, 1)).size == 20

    def test_months_roots_and_totals(self):
        today = date(2026, 12, 8)
        rows = [
            row(date(2026, 10, 31), 80 * TB, estimated=True),
            row(date(2026, 11, 30), 90 * TB, estimated=True),
            row(today, 92 * TB, free=36 * TB, items=4000, files=4000),
            row(date(2026, 11, 30), TB, arr="sonarr", root="/data/tv", estimated=True),
            row(today, 2 * TB, arr="sonarr", root="/data/tv", free=36 * TB, items=10, files=300),
        ]
        r = report(rows, today)
        assert r.size == 94 * TB and r.items == 4010 and r.files == 4300
        assert [(m.end, m.size // TB, m.estimated) for m in r.months] == [
            (date(2026, 10, 31), 80, True),
            (date(2026, 11, 30), 91, True),
            (today, 94, False),
        ]
        assert [m.added and m.added // TB for m in r.months] == [None, 11, 3]
        movies = r.roots[0]
        assert (movies.path, movies.change_30d // TB, movies.change_365d) == ("/data/movies", 12, None)
        assert round(movies.share) == 98
        assert r.measured_since == today and r.estimated_since == date(2026, 10, 31)

    def test_a_root_folder_no_longer_read_sinks_and_doesnt_count(self):
        today = date(2026, 12, 8)
        rows = [row(today, 10 * TB, free=TB), row(date(2026, 12, 1), 3 * TB, root="/data/old", free=TB)]
        r = report(rows, today)
        assert [(x.path, x.current) for x in r.roots] == [("/data/movies", True), ("/data/old", False)]
        assert r.size == 10 * TB

    def test_forecast_from_the_librarys_growth_until_a_month_is_measured(self):
        today = date(2026, 12, 8)
        rows = [
            row(today - timedelta(days=100), 80 * TB, estimated=True),
            row(today, 89 * TB, free=36 * TB),
            row(today, TB, arr="sonarr", root="/data/tv", free=36 * TB),
        ]
        (f,) = report(rows, today).forecasts
        assert (f.disk, f.arrs, f.basis, f.free, f.total) == ("/data", ["Radarr", "Sonarr"], "library", 36 * TB, 128 * TB)
        # sonarr has no estimate 90 days back, so only radarr's 9 TB in 90 days counts
        assert f.rate == pytest.approx(9 * TB / 90)
        assert f.days_left == 360

    def test_forecast_from_measured_free_space(self):
        today = date(2026, 12, 8)
        rows = [
            row(today - timedelta(days=60), 80 * TB, free=42 * TB),
            row(today - timedelta(days=200), 70 * TB, free=60 * TB),  # outside the window
            row(today, 81 * TB, free=36 * TB),
        ]
        (f,) = report(rows, today).forecasts
        assert f.basis == "measured"
        assert f.rate == pytest.approx(6 * TB / 60)
        assert f.days_left == 360

    def test_not_filling(self):
        today = date(2026, 12, 8)
        rows = [row(today - timedelta(days=60), 80 * TB, free=30 * TB), row(today, 79 * TB, free=36 * TB)]
        (f,) = report(rows, today).forecasts
        assert f.rate is None and f.days_left is None

    def test_empty(self):
        r = report([], date(2026, 12, 8))
        assert r.roots == [] and r.months == [] and r.forecasts == []


class TestCharts:
    def test_nice_step(self):
        assert nice_step(100) == 50
        assert nice_step(92) == 50
        assert nice_step(8) == 2
        assert nice_step(0.3) == pytest.approx(0.1)
        assert nice_step(0) == 1.0

    def test_size_chart_dashes_the_estimated_past(self):
        r = report(
            [
                row(date(2026, 10, 31), 80 * TB, estimated=True),
                row(date(2026, 11, 30), 90 * TB, estimated=True),
                row(date(2026, 12, 8), 92 * TB, free=36 * TB),
            ],
            date(2026, 12, 8),
        )
        chart = size_chart(r.months)
        assert chart.estimated_path.count("L") == 2  # into the first measured point
        assert chart.measured_path.startswith("M") and "L" not in chart.measured_path
        assert chart.end[2] == "92.0 TB"
        assert len(chart.hits) == 3 and chart.hits[0][2].endswith("(estimated)")
        assert [label for _, label in chart.y_ticks] == ["0 TB", "50 TB", "100 TB"]
        assert size_chart(r.months[:1]) is None

    def test_added_chart_draws_shrinking_months_below_the_line(self):
        r = report(
            [
                row(date(2026, 10, 31), 80 * TB, free=TB),
                row(date(2026, 11, 30), 78 * TB, free=TB),
                row(date(2026, 12, 8), 81 * TB, free=TB),
            ],
            date(2026, 12, 8),
        )
        chart = added_chart(r.months)
        assert len(chart.bars) == 2
        (down, _, down_tip), (up, _, up_tip) = chart.bars
        assert down_tip == "Nov 2026: -2.0 TB" and up_tip == "Dec 2026: +3.0 TB so far"
        assert any(label.startswith("-") for _, label in chart.y_ticks)

    def test_words(self):
        assert level(None) == "" and level(400) == "" and level(200) == "warn" and level(30) == "bad"
        assert how_long(1) == "1 day" and how_long(45) == "45 days" and how_long(360) == "12 months"
        assert how_long(1000) == "2.7 years"


# ---------------------------------------------------------------------------
# the page
# ---------------------------------------------------------------------------


@pytest.fixture
def client(settings):  # noqa: F811
    app = create_app(settings, keys=FakeKeys(), load_config=two_arrs, run_scheduler=False)
    with TestClient(app) as c:
        yield c


class TestPage:
    def test_empty(self, client):
        page = client.get("/library/growth", headers=auth())
        assert page.status_code == 200
        assert "Nothing read yet" in page.text
        assert 'href="/library/growth"' in page.text  # the sidebar's sub page

    def test_with_snapshots(self, client):
        today = datetime.now().date()
        with Session(client.app.state.engine) as session:
            session.add_all([
                row(today - timedelta(days=100), 80 * TB, estimated=True),
                row(today - timedelta(days=40), 85 * TB, estimated=True),
                row(today, 89 * TB, free=36 * TB, items=4256),
            ])
            session.commit()
        page = client.get("/library/growth", headers=auth())
        assert page.status_code == 200
        assert "4,256 movies and shows" in page.text
        assert "chart-line-estimated" in page.text and "chart-bar" in page.text
        assert "/data/movies" in page.text and "full in about" in page.text
        data = client.get("/api/library/growth", headers=auth()).json()
        assert data["size_bytes"] == 89 * TB
        assert data["disks"][0]["basis"] == "library" and data["disks"][0]["days_left"] > 0
        assert data["months"][-1]["estimated"] is False

    def test_sync_now(self, client, monkeypatch):
        woken = []
        monkeypatch.setattr(client.app.state.growth, "sync_now", lambda: woken.append(1))
        response = client.post("/library/growth/sync", headers={**auth(), **ORIGIN}, follow_redirects=False)
        assert response.status_code == 303 and woken == [1]


# ---------------------------------------------------------------------------
# the status page's Library disk card
# ---------------------------------------------------------------------------


from config.models import WebDefaults  # noqa: E402
from web.growth import Forecast, disk_problem, library_answers, library_status  # noqa: E402
from web.health import with_webhooks  # noqa: E402
from web.status import ServiceStatus  # noqa: E402


def disk(free_tb, total_tb=128, days_left=700):
    return Forecast("/data", ["Radarr"], free_tb * TB, total_tb * TB, TB / 30, "library", days_left)


class TestLibraryCard:
    def test_under_both_thresholds_is_fine(self):
        assert disk_problem(disk(32.7), WebDefaults()) is None

    def test_percent_full(self):
        level, text = disk_problem(disk(12), WebDefaults(disk_full_percent=90))
        assert level == "warn"
        assert text == "/data is 91% full, 12.0 TB free of 128.0 TB, full in about 23 months at the current rate (the warning is at 90% full)"

    def test_space_remaining(self):
        level, text = disk_problem(disk(8, days_left=None), WebDefaults(disk_full_percent=0, disk_min_free_tb=10))
        assert level == "warn"
        assert text == "/data is 94% full, 8.0 TB free of 128.0 TB (the warning is under 10 TB free)"
        assert disk_problem(disk(8), WebDefaults(disk_full_percent=0, disk_min_free_tb=0)) is None

    def test_both_and_filling_within_a_month_is_an_error(self):
        level, text = disk_problem(disk(2, days_left=20), WebDefaults(disk_full_percent=90, disk_min_free_tb=5))
        assert level == "bad"
        assert "full in about 20 days" in text
        assert text.endswith("(the warning is at 90% full and the warning is under 5 TB free)")

    def test_card(self):
        today = date(2026, 12, 8)
        r = report([row(today - timedelta(days=100), 100 * TB, estimated=True), row(today, 116 * TB, free=12 * TB)], today)
        status = library_answers(ServiceStatus("library", "Library disk"), r, WebDefaults(), today)
        assert status.state == "warn"
        assert [(p.key, p.level) for p in status.problems] == [("fill:/data", "warn")]
        assert dict(status.facts)["/data"] == "91% used, 12.0 TB free of 128.0 TB · full in about 2 months"
        assert dict(status.facts)["Library"] == "116.0 TB in 1 movies and shows"

    def test_healthy_card_folds_to_a_summary(self):
        today = date(2026, 12, 8)
        r = report([row(today, 90 * TB, free=33 * TB)], today)
        status = library_answers(ServiceStatus("library", "Library disk"), r, WebDefaults(), today)
        assert status.state == "ok" and status.problems == []
        assert status.summary == "/data 74% used, not filling"

    def test_off_before_any_snapshot_and_warns_when_they_stop(self):
        today = date(2026, 12, 8)
        off = library_answers(ServiceStatus("library", "Library disk"), report([], today), WebDefaults(), today)
        assert off.state == "off"
        r = report([row(today - timedelta(days=3), 90 * TB, free=33 * TB)], today)
        stale = library_answers(ServiceStatus("library", "Library disk"), r, WebDefaults(), today)
        assert [(p.key, p.level) for p in stale.problems] == [("stale", "warn")]

    def test_on_every_status_check(self, engine):
        today = datetime.now()
        with Session(engine) as session:
            session.add(row(today.date(), 120 * TB, free=4 * TB))  # 96.9% used
            session.commit()
        cards = with_webhooks(engine, [], today, WebDefaults(disk_full_percent=95))
        library = cards[-1]
        assert (library.service, library.state, library.problems[0].key) == ("library", "warn", "fill:/data")
        # [web]'s thresholds decide
        assert "under 10 TB free" in with_webhooks(engine, [], today, WebDefaults(disk_full_percent=0, disk_min_free_tb=10))[-1].problems[0].text
        assert library_status(engine, WebDefaults(disk_full_percent=97), today.date()).state == "ok"
