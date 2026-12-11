"""Tests for the job runner and dry run helpers"""

import dataclasses
import logging
import threading
from datetime import timedelta

import pytest
from sqlalchemy.orm import Session

import config
from config.models import ArrConfig, ConfigSettings, EmptyTrashSettings, QueueCleanup, RemoverSettings
from logging_config import hide_secrets
from results import Change, JobResult, PlannedFile, PlannedRemoval
from web.db import JobRun, RemoverRuleSetting, make_engine, migrate
from web.jobs import AlreadyActive, ApplyRefused, JobRunner, configured_mode, run_mode, utc_now

logger = logging.getLogger("tests.jobs")


def arr(dry_run: bool = False) -> ArrConfig:
    return ArrConfig(
        baseurl="http://arr",
        apikey="key",
        tag=None,
        dry_run=dry_run,
        remover_settings=RemoverSettings(max_deletes=10),
        queue_cleanup=QueueCleanup(enabled=True, dry_run=False),
    )


def live_settings() -> ConfigSettings:
    return ConfigSettings(
        plex=None,
        radarr=arr(),
        sonarr=arr(),
        empty_trash=EmptyTrashSettings(dry_run=False),
    )


def dry_run_fields(obj: object) -> list[bool]:
    """every dry_run anywhere in the settings tree"""
    found: list[bool] = []
    if dataclasses.is_dataclass(obj):
        for f in dataclasses.fields(obj):
            value = getattr(obj, f.name)
            if f.name == "dry_run":
                found.append(value)
            else:
                found.extend(dry_run_fields(value))
    return found


# ---------------------------------------------------------------------------
# dry run helpers
# ---------------------------------------------------------------------------


class TestForceDryRun:
    def test_turns_on_every_dry_run(self):
        settings = live_settings()
        assert not any(dry_run_fields(settings))
        config.force_dry_run(settings)
        fields = dry_run_fields(settings)
        # radarr, sonarr, their queue cleanups and empty_trash
        assert len(fields) == 5
        assert all(fields)


class TestConfigDryRun:
    def test_movers_live_when_all_arrs_live(self):
        assert config.config_dry_run("movers", live_settings()) is False

    def test_movers_mixed(self):
        settings = ConfigSettings(plex=None, radarr=arr(True), sonarr=arr(False))
        assert config.config_dry_run("movers", settings) is None

    def test_movers_without_arrs_does_nothing(self):
        settings = ConfigSettings(plex=None, radarr=None, sonarr=None)
        assert config.config_dry_run("movers", settings) is True

    def test_removers_only_plan(self):
        # they delete approvals, the web app reports auto-approved rules
        assert config.config_dry_run("removers", live_settings()) is True

    def test_empty_trash(self):
        assert config.config_dry_run("empty_trash", live_settings()) is False


# ---------------------------------------------------------------------------
# job runner
# ---------------------------------------------------------------------------


@pytest.fixture
def engine(tmp_path):
    engine = make_engine(tmp_path / "helperr.db")
    migrate(engine)
    return engine


@pytest.fixture(autouse=True)
def info_logs(caplog):
    # the app configures the root logger at DEBUG, pytest leaves it at WARNING
    caplog.set_level(logging.INFO)


def make_runner(engine, run_job, load_config=live_settings, allow_apply=False) -> JobRunner:
    runner = JobRunner(engine, run_job, load_config, allow_apply)
    runner.start()
    return runner


def get(engine, run_id: int) -> JobRun:
    with Session(engine) as session:
        return session.get_one(JobRun, run_id)


class TestJobRunner:
    def test_run_is_stored(self, engine):
        def run_job(job, settings):
            logger.info("moving things")
            return JobResult(job, changes=[Change("RADARR", "move", "/m", ["A"], "done")])

        runner = make_runner(engine, run_job)
        run_id = runner.submit("movers", False, "manual", "me@example.com")
        runner.wait_idle()
        run = get(engine, run_id)
        assert run.status == "succeeded"
        assert run.requested_by == "me@example.com"
        assert run.started_at and run.finished_at
        assert run.result["changes"][0]["items"] == ["A"]
        assert "moving things" in run.log
        assert "SUMMARY movers: 1 changes" in run.log
        runner.stop()

    def test_secrets_never_reach_a_runs_log_or_result(self, engine):
        hide_secrets("SUPERSECRETAPIKEY1234")

        def run_job(job, settings):
            try:
                raise ConnectionError("Max retries exceeded with url: /api/v3/system/status?apikey=SUPERSECRETAPIKEY1234")
            except ConnectionError:
                logger.exception("RADARR\t Failed")
            return JobResult(job, errors=["RADARR failed: ?apikey=SUPERSECRETAPIKEY1234"])

        runner = make_runner(engine, run_job)
        run_id = runner.submit("movers", False, "manual", None)
        runner.wait_idle()
        run = get(engine, run_id)
        assert "Max retries exceeded" in run.log and "apikey=***" in run.log
        assert "SUPERSECRETAPIKEY1234" not in run.log + str(run.result)
        runner.stop()

    def test_a_run_that_cant_be_stored_doesnt_stop_the_next(self, engine, monkeypatch):
        runner = make_runner(engine, lambda job, settings: JobResult(job))
        real = runner._execute
        calls = []

        def execute(run_id):
            calls.append(run_id)
            if len(calls) == 1:
                raise RuntimeError("database is locked")
            return real(run_id)

        monkeypatch.setattr(runner, "_execute", execute)
        first = runner.submit("movers", False, "manual", None)
        runner.wait_idle()
        second = runner.submit("movers", False, "manual", None)
        runner.wait_idle()
        assert get(engine, first).status == "failed"
        assert get(engine, second).status == "succeeded"
        runner.stop()

    def test_forced_dry_run_reaches_the_job(self, engine):
        seen: list[bool] = []

        def run_job(job, settings):
            seen.extend(dry_run_fields(settings))
            return JobResult(job)

        runner = make_runner(engine, run_job)
        runner.submit("movers", True, "manual", None)
        runner.submit("removers", False, "manual", None)
        runner.wait_idle()
        assert all(seen[:5])
        assert not any(seen[5:])
        runner.stop()

    def test_failed_result_is_failed(self, engine):
        runner = make_runner(engine, lambda job, s: JobResult(job, errors=["SONARR down"]))
        run_id = runner.submit("removers", True, "manual", None)
        runner.wait_idle()
        assert get(engine, run_id).status == "failed"
        runner.stop()

    def test_warnings_alone_dont_fail_a_run(self, engine):
        runner = make_runner(engine, lambda job, s: JobResult(job, warnings=["Radarr: German Scene: not synced"]))
        run_id = runner.submit("movers", True, "manual", None)
        runner.wait_idle()
        run = get(engine, run_id)
        assert run.status == "succeeded"
        assert run.result["warnings"] == ["Radarr: German Scene: not synced"]
        runner.stop()

    def test_exception_is_failed_with_traceback_in_log(self, engine):
        def run_job(job, settings):
            raise RuntimeError("boom")

        runner = make_runner(engine, run_job)
        run_id = runner.submit("movers", True, "manual", None)
        runner.wait_idle()
        run = get(engine, run_id)
        assert run.status == "failed"
        assert run.result is None
        assert "RuntimeError: boom" in run.log
        runner.stop()

    def test_bad_config_is_failed(self, engine):
        def load_config():
            raise ValueError("RemoverRule.keep must be an integer >= 1")

        runner = make_runner(engine, lambda job, s: JobResult(job), load_config)
        run_id = runner.submit("removers", True, "manual", None)
        runner.wait_idle()
        run = get(engine, run_id)
        assert run.status == "failed"
        assert "keep must be an integer" in run.log
        runner.stop()

    def test_active_job_cant_be_queued_twice(self, engine):
        release = threading.Event()

        def run_job(job, settings):
            release.wait(5)
            return JobResult(job)

        runner = make_runner(engine, run_job)
        first = runner.submit("movers", True, "manual", None)
        with pytest.raises(AlreadyActive) as e:
            runner.submit("movers", False, "manual", None)
        assert e.value.run_id == first
        # a different job queues behind it
        runner.submit("empty_trash", True, "manual", None)
        release.set()
        runner.wait_idle()
        # finished, so it can run again
        runner.submit("movers", True, "manual", None)
        runner.wait_idle()
        runner.stop()

    def test_unknown_job_rejected(self, engine):
        runner = make_runner(engine, lambda job, s: JobResult(job))
        with pytest.raises(ValueError):
            runner.submit("rm -rf", True, "manual", None)
        runner.stop()

    def test_other_threads_logs_not_captured(self, engine):
        def run_job(job, settings):
            t = threading.Thread(target=lambda: logger.info("request log from elsewhere"))
            t.start()
            t.join()
            logger.info("job log")
            return JobResult(job)

        runner = make_runner(engine, run_job)
        run_id = runner.submit("movers", True, "manual", None)
        runner.wait_idle()
        log = get(engine, run_id).log
        assert "job log" in log
        assert "request log from elsewhere" not in log
        runner.stop()

    def test_interrupted_runs_marked_failed_and_not_resumed(self, engine):
        with Session(engine) as session:
            for status in ("queued", "running", "succeeded"):
                session.add(
                    JobRun(job="removers", trigger="manual", status=status, created_at=utc_now())
                )
            session.commit()
        calls: list[str] = []
        runner = make_runner(engine, lambda job, s: calls.append(job) or JobResult(job))
        runner.wait_idle()
        with Session(engine) as session:
            runs = session.query(JobRun).order_by(JobRun.id).all()
        assert [r.status for r in runs] == ["failed", "failed", "succeeded"]
        assert "Interrupted" in runs[0].log
        assert calls == []
        runner.stop()


# ---------------------------------------------------------------------------
# applying a removers plan
# ---------------------------------------------------------------------------


def removal(series_id: int, status="dry_run", files=(1,)) -> PlannedRemoval:
    return PlannedRemoval(
        media_id=series_id,
        title=f"Show {series_id}",
        rule="seasons, keep 2 (rm)",
        labels=["S01"],
        files=[PlannedFile(f, f"/tv/Show {series_id}/S01E{f:02d}.mkv") for f in files],
        status=status,
    )


def add_plan(engine, *removals: PlannedRemoval, age=timedelta(0), **values) -> int:
    with Session(engine) as session:
        run = JobRun(
            job=values.pop("job", "removers"),
            trigger="manual",
            status=values.pop("status", "succeeded"),
            dry_run=True,
            created_at=utc_now() - age,
            result=JobResult("removers", removals=list(removals)).to_dict(),
            **values,
        )
        session.add(run)
        session.commit()
        return run.id


class TestApply:
    def setup_method(self):
        self.calls: list[tuple] = []

    def run_job(self, job, settings, approved=None):
        self.calls.append((job, approved, dry_run_fields(settings)))
        return JobResult(job)

    def test_queues_a_live_run_with_the_approved_files(self, engine):
        plan_id = add_plan(engine, removal(1, files=(1, 2)), removal(2), removal(3, "blocked"))
        runner = make_runner(engine, self.run_job, allow_apply=True)
        run_id = runner.submit_apply(plan_id, ["sonarr:3", "sonarr:1"], "manual", "me@example.com")
        runner.wait_idle()
        run = get(engine, run_id)
        assert run.plan_run_id == plan_id
        assert run.dry_run is False
        assert run.approved == [
            {"service": "SONARR", "media_id": 1, "title": "Show 1", "file_ids": [1, 2]},
            {"service": "SONARR", "media_id": 3, "title": "Show 3", "file_ids": [1]},
        ]
        [(job, approved, dry_runs)] = self.calls
        assert job == "removers"
        assert approved == {"SONARR": {1: {1, 2}, 3: {1}}}
        # the config's settings, not forced dry
        assert not any(dry_runs)
        runner.stop()

    def test_refused_when_turned_off(self, engine):
        plan_id = add_plan(engine, removal(1))
        runner = make_runner(engine, self.run_job, allow_apply=False)
        with pytest.raises(ApplyRefused, match="REMOVERS_ALLOW_APPLY"):
            runner.submit_apply(plan_id, ["sonarr:1"], "manual", None)
        runner.stop()

    @pytest.mark.parametrize(
        "plan, series, message",
        [
            ({"age": timedelta(days=8)}, ["sonarr:1"], "older than 7d"),
            ({"job": "movers"}, ["sonarr:1"], "no planned removals"),
            ({"status": "running"}, ["sonarr:1"], "no planned removals"),
            ({}, [], "Select at least one"),
            ({}, ["sonarr:1", "sonarr:9"], "aren't in this plan"),
            ({}, ["radarr:1"], "aren't in this plan"),
        ],
        ids=["expired", "not-removers", "still-running", "nothing-selected", "unknown-series", "wrong-arr"],
    )
    def test_refused(self, engine, plan, series, message):
        # started first, or it would mark a running plan as interrupted
        runner = make_runner(engine, self.run_job, allow_apply=True)
        plan_id = add_plan(engine, removal(1), **plan)
        with pytest.raises(ApplyRefused, match=message):
            runner.submit_apply(plan_id, series, "manual", None)
        runner.stop()

    def test_done_removals_cant_be_approved(self, engine):
        plan_id = add_plan(engine, removal(1, "done"))
        runner = make_runner(engine, self.run_job, allow_apply=True)
        with pytest.raises(ApplyRefused, match="no planned removals"):
            runner.submit_apply(plan_id, ["sonarr:1"], "manual", None)
        runner.stop()

    def test_applied_once(self, engine):
        plan_id = add_plan(engine, removal(1), removal(2))
        runner = make_runner(engine, self.run_job, allow_apply=True)
        first = runner.submit_apply(plan_id, ["sonarr:1"], "manual", None)
        runner.wait_idle()
        with pytest.raises(ApplyRefused, match=f"already applied by run {first}"):
            runner.submit_apply(plan_id, ["sonarr:2"], "manual", None)
        runner.stop()

    def test_an_apply_run_isnt_a_plan(self, engine):
        plan_id = add_plan(engine, removal(1))
        runner = make_runner(engine, self.run_job, allow_apply=True)
        run_id = runner.submit_apply(plan_id, ["sonarr:1"], "manual", None)
        runner.wait_idle()
        with Session(engine) as session:
            run = session.get_one(JobRun, run_id)
            run.result = JobResult("removers", removals=[removal(1)]).to_dict()
            session.commit()
        with pytest.raises(ApplyRefused, match="no planned removals"):
            runner.submit_apply(run_id, ["sonarr:1"], "manual", None)
        runner.stop()

    def test_missing_plan(self, engine):
        runner = make_runner(engine, self.run_job, allow_apply=True)
        with pytest.raises(LookupError):
            runner.submit_apply(42, ["sonarr:1"], "manual", None)
        runner.stop()

    def test_waits_for_an_active_removers_run(self, engine):
        plan_id = add_plan(engine, removal(1))
        release = threading.Event()

        def slow(job, settings, approved=None):
            release.wait(5)
            return JobResult(job)

        runner = make_runner(engine, slow, allow_apply=True)
        active = runner.submit("removers", True, "manual", None)
        with pytest.raises(AlreadyActive) as e:
            runner.submit_apply(plan_id, ["sonarr:1"], "manual", None)
        assert e.value.run_id == active
        release.set()
        runner.wait_idle()
        runner.stop()


class TestApplyTurnedOffWhileQueued:
    def test_the_run_checks_again_and_deletes_nothing(self, engine):
        # REMOVERS_ALLOW_APPLY checked when the run starts too, not only when it's queued
        plan_id = add_plan(engine, removal(1))
        release = threading.Event()
        calls = []

        def run_job(job, settings, approved=None):
            if job == "movers":
                release.wait(5)
            calls.append((job, approved))
            return JobResult(job)

        runner = make_runner(engine, run_job, allow_apply=True)
        runner.submit("movers", True, "manual", None)
        run_id = runner.submit_apply(plan_id, ["sonarr:1"], "manual", None)
        runner.allow_apply = False
        release.set()
        runner.wait_idle()
        run = get(engine, run_id)
        assert run.status == "failed" and "REMOVERS_ALLOW_APPLY is off" in run.log
        assert calls == [("movers", None)]
        runner.stop()


class TestApplyMovies:
    def setup_method(self):
        self.calls: list[tuple] = []

    def run_job(self, job, settings, approved=None, movie_plays=None):
        self.calls.append((job, approved, movie_plays))
        return JobResult(job)

    def test_approvals_are_grouped_by_arr(self, engine):
        movie = dataclasses.replace(removal(1, files=(10,)), title="Old (2024)", service="RADARR")
        plan_id = add_plan(engine, removal(1), movie)
        runner = make_runner(engine, self.run_job, movie_settings, allow_apply=True)
        run_id = runner.submit_apply(plan_id, ["radarr:1", "sonarr:1"], "manual", None)
        runner.wait_idle()
        assert get(engine, run_id).approved == [
            {"service": "RADARR", "media_id": 1, "title": "Old (2024)", "file_ids": [10]},
            {"service": "SONARR", "media_id": 1, "title": "Show 1", "file_ids": [1]},
        ]
        [(_, approved, movie_plays)] = self.calls
        assert approved == {"RADARR": {1: {10}}, "SONARR": {1: {1}}}
        assert callable(movie_plays)
        runner.stop()

    def test_movie_plays_only_with_radarr_removers(self, engine):
        runner = make_runner(engine, lambda job, settings: self.calls.append(job) or JobResult(job))
        runner.submit("removers", False, "manual", None)
        runner.wait_idle()
        assert self.calls == ["removers"]
        runner.stop()


def movie_settings() -> ConfigSettings:
    from config.models import MovieRemoverRule

    settings = live_settings()
    settings.radarr.removers = [MovieRemoverRule(path="/movies/hallmark", min_age=timedelta(days=730))]
    return settings


class TestAutoApproveRunner:
    def setup_method(self):
        self.calls: list[tuple] = []

    def run_job(self, job, settings, approved=None, auto_approve=None):
        self.calls.append((job, auto_approve))
        return JobResult(job)

    def turn_on(self, engine, *keys):
        with Session(engine) as session:
            for key in keys:
                session.add(RemoverRuleSetting(rule_key=key, auto_approve=True, updated_at=utc_now()))
            session.add(RemoverRuleSetting(rule_key="off", auto_approve=False, updated_at=utc_now()))
            session.commit()

    def test_config_run_passes_auto_approved_rules(self, engine):
        self.turn_on(engine, "rm-housewives")
        runner = make_runner(engine, self.run_job, allow_apply=True)
        runner.submit("removers", False, "schedule", None)
        runner.wait_idle()
        assert self.calls == [("removers", frozenset({"rm-housewives"}))]
        runner.stop()

    @pytest.mark.parametrize(
        "job, dry_run, allow_apply",
        [("removers", True, True), ("removers", False, False), ("movers", False, True)],
        ids=["forced-dry-run", "apply-off", "other-job"],
    )
    def test_not_passed(self, engine, job, dry_run, allow_apply):
        self.turn_on(engine, "rm-housewives")
        runner = make_runner(engine, self.run_job, allow_apply=allow_apply)
        runner.submit(job, dry_run, "manual", None)
        runner.wait_idle()
        assert self.calls == [(job, None)]
        runner.stop()


class TestRemovedFiles:
    def test_empty_trash_gets_the_removers_deleted_file_names(self, engine):
        seen = []

        def run_job(job, settings, removed_files=None):
            seen.append(removed_files)
            return JobResult(job)

        add_plan(engine, removal(1, "done", files=(1, 2)), removal(2, "dry_run", files=(3,)), status="succeeded")
        with Session(engine) as session:
            session.get_one(JobRun, 1).finished_at = utc_now()
            session.commit()
        runner = make_runner(engine, run_job)
        runner.submit("empty_trash", False, "manual", None)
        runner.wait_idle()
        # done removals only, by file name
        assert seen == [{"S01E01.mkv": 1, "S01E02.mkv": 1}]
        runner.stop()

    def test_nothing_passed_without_removals(self, engine):
        runner = make_runner(engine, lambda job, settings: JobResult(job))
        run_id = runner.submit("empty_trash", False, "manual", None)
        runner.wait_idle()
        assert get(engine, run_id).status == "succeeded"
        runner.stop()


class TestSubmitSoon:
    def test_reuses_a_queued_run(self, engine):
        release = threading.Event()

        def slow(job, settings):
            release.wait(5)
            return JobResult(job)

        runner = make_runner(engine, slow)
        # removers occupies the worker, so movers stays queued
        runner.submit("removers", True, "manual", None)
        first = runner.submit_soon("movers", "webhook", "Radarr: A")
        assert runner.submit_soon("movers", "webhook", "Radarr: B") == first
        release.set()
        runner.wait_idle()
        run = get(engine, first)
        assert (run.trigger, run.dry_run, run.requested_by) == ("webhook", False, "Radarr: A")
        runner.stop()

    def test_a_queued_forced_dry_run_is_followed_by_a_live_one(self, engine):
        # a webhook asking for movers while a dry run is queued must still get a live run
        release = threading.Event()

        def slow(job, settings):
            release.wait(5)
            return JobResult(job)

        runner = make_runner(engine, slow)
        runner.submit("removers", True, "manual", None)
        dry = runner.submit("movers", True, "manual", "me@example.com")
        assert runner.submit_soon("movers", "webhook", "Radarr: A") is None
        release.set()
        runner.wait_idle()
        live = get(engine, dry + 1)
        assert (live.job, live.trigger, live.dry_run, live.requested_by) == ("movers", "webhook", False, "Radarr: A")
        assert live.status == "succeeded"
        runner.stop()

    def test_a_run_asked_for_during_a_failed_one_still_runs(self, engine, monkeypatch):
        # a webhook during a run that then fails to store still gets its movers run
        runner = make_runner(engine, lambda job, settings: JobResult(job))
        real = runner._execute
        running, release = threading.Event(), threading.Event()
        # the first run the worker executes fails. Not "run_id == first": the worker can
        # pick the run up before submit() returns and `first` is assigned
        failing: list[int] = []

        def execute(run_id):
            if not failing:
                failing.append(run_id)
                running.set()
                release.wait(5)
                raise RuntimeError("database is locked")
            return real(run_id)

        monkeypatch.setattr(runner, "_execute", execute)
        first = runner.submit("movers", True, "manual", None)
        assert running.wait(5) and failing == [first]
        assert runner.submit_soon("movers", "webhook", "Radarr: A") is None
        release.set()
        runner.wait_idle()
        runner.wait_idle()
        followup = get(engine, first + 1)
        assert followup is not None and (followup.trigger, followup.status) == ("webhook", "succeeded")
        runner.stop()


class TestModes:
    def test_configured(self):
        assert configured_mode("movers", False) == "live"
        assert configured_mode("empty_trash", True) == "dry_run"
        assert configured_mode("movers", None) == "mixed"
        # removers only plan, unless a rule is auto-approved
        assert configured_mode("removers", True) == "review"
        assert configured_mode("removers", None, auto_approve=True) == "review_auto"

    def test_a_run_says_what_it_did(self):
        def run(**kw):
            return JobRun(**{"job": "movers", "trigger": "manual", "status": "succeeded", "dry_run": False, **kw})

        assert run_mode(run(dry_run=True, result={"mode": "live"})) == "dry_run"
        assert run_mode(run(job="removers", plan_run_id=3)) == "apply"
        assert run_mode(run(result={"mode": "mixed", "changes": []})) == "mixed"
        # runs from before the mode was stored: read from what they changed
        done = Change("RADARR", "move", "/movies/kids", ["Bluey"], "done")
        assert run_mode(run(result={"changes": [dataclasses.asdict(done)]})) == "live"
        dry = dataclasses.replace(done, status="dry_run")
        assert run_mode(run(result={"changes": [dataclasses.asdict(dry)]})) == "dry_run"
        assert run_mode(run(job="removers", result={"changes": []})) == "review"
        assert run_mode(run(result=None)) == "unknown"
