"""db.py - sqlite database, schema changes go through alembic migrations in web/migrations"""

import pathlib
from datetime import date, datetime
from typing import Any

from alembic import command
from alembic.config import Config
from sqlalchemy import (
    JSON,
    BigInteger,
    Engine,
    ForeignKey,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    event,
    false,
    true,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, defer, mapped_column, relationship

MIGRATIONS_DIR = pathlib.Path(__file__).parent / "migrations"


class Base(DeclarativeBase):
    pass


class AppSetting(Base):
    """a setting edited in the ui, by key (e.g. the webhook api key)"""

    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[datetime]


class ConfigVersion(Base):
    """one saved version of the config document (TOML-style sections, no secrets), the
    newest is the config. Restoring an old version saves it again as a new one"""

    __tablename__ = "config_versions"

    id: Mapped[int] = mapped_column(primary_key=True)
    document: Mapped[dict[str, Any]] = mapped_column(JSON)
    # what changed, e.g. "Radarr mover 2 edited", shown in the history
    note: Mapped[str] = mapped_column(String(500))
    created_at: Mapped[datetime]
    created_by: Mapped[str | None] = mapped_column(String(320))


class ConfigSecret(Base):
    """an api key/token/password of the config, by config.document.SECRET_FIELDS name.
    Encrypted with HELPERR_SECRET_KEY, and never versioned"""

    __tablename__ = "config_secrets"

    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[datetime]
    updated_by: Mapped[str | None] = mapped_column(String(320))


class Schedule(Base):
    """runs a job whenever its cron expression matches, in its own time zone"""

    __tablename__ = "schedules"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    job: Mapped[str] = mapped_column(String(32))
    cron: Mapped[str] = mapped_column(String(100))
    # IANA name, so the cron doesn't depend on the container's TZ
    timezone: Mapped[str] = mapped_column(String(64), server_default="UTC")
    # like JobRun.dry_run: true forces dry run, false uses the config's dry_run settings
    dry_run: Mapped[bool] = mapped_column(server_default=true())
    enabled: Mapped[bool] = mapped_column(server_default=true())
    created_at: Mapped[datetime]
    # any edit counts as a fresh start, so a schedule never fires for times before it
    updated_at: Mapped[datetime]
    last_fired_at: Mapped[datetime | None]


class RemoverRuleSetting(Base):
    """web app settings for a remover rule of the config, keyed by RemoverRule.key.
    Editing or deleting a rule turns its auto-approve off (web.config_store)"""

    __tablename__ = "remover_rule_settings"

    rule_key: Mapped[str] = mapped_column(String(1000), primary_key=True)
    # delete this rule's removals without review, needs REMOVERS_ALLOW_APPLY
    auto_approve: Mapped[bool] = mapped_column(server_default=false())
    updated_at: Mapped[datetime]
    updated_by: Mapped[str | None] = mapped_column(String(320))


class JobRun(Base):
    """one run of a job, with its JobResult and captured log"""

    __tablename__ = "job_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    job: Mapped[str] = mapped_column(String(32))
    # manual, schedule, api, followup (empty trash after moves/removals/upgrades), webhook
    trigger: Mapped[str] = mapped_column(String(16))
    requested_by: Mapped[str | None] = mapped_column(String(320))
    # true when the run was asked to be dry, false means the config's dry_run settings applied
    dry_run: Mapped[bool] = mapped_column(server_default=false())
    # queued, running, succeeded, failed
    status: Mapped[str] = mapped_column(String(16), index=True)
    created_at: Mapped[datetime]  # naive utc, like the rest of the app
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]
    result: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    log: Mapped[str | None] = mapped_column(Text)
    # the schedule that queued it, null for manual/api runs or a deleted schedule
    schedule_id: Mapped[int | None] = mapped_column(
        ForeignKey("schedules.id", ondelete="SET NULL"), index=True
    )
    # joined: runs are shown after their session has closed
    schedule: Mapped[Schedule | None] = relationship(lazy="joined")
    # set on a run that applies a reviewed removers plan: the plan's run, and the
    # approved series/movies as [{"service", "media_id", "title", "file_ids"}]
    plan_run_id: Mapped[int | None] = mapped_column(
        ForeignKey("job_runs.id", ondelete="SET NULL"), index=True
    )
    approved: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON)


# for queries listing runs: a run's log can be a megabyte, and only its page shows it.
# Reading it from a run loaded this way raises, rather than quietly loading it after all
WITHOUT_LOG = defer(JobRun.log, raiseload=True)


class TrashEvent(Base):
    """a radarr/sonarr webhook for a change that leaves files in plex's trash (an upgrade
    replaced a file), followed up with an empty trash like moves/removals (web.scheduler).
    Kept for WebDefaults.followup_lookback"""

    __tablename__ = "trash_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    received_at: Mapped[datetime] = mapped_column(index=True)  # naive utc
    # the webhook's eventType, e.g. Download
    event: Mapped[str] = mapped_column(String(32))
    # e.g. "Sonarr: Survivor (2000) S01E02", like JobRun.requested_by
    source: Mapped[str] = mapped_column(String(320))


class GuideSnapshot(Base):
    """the TRaSH Guides' json at a commit, as trash_guides.snapshot_from_tarball keeps
    it, so a plan is applied from the guides it was made from (web.guides)"""

    __tablename__ = "guide_snapshots"

    commit: Mapped[str] = mapped_column(String(40), primary_key=True)
    fetched_at: Mapped[datetime] = mapped_column(index=True)  # naive utc
    data: Mapped[dict[str, Any]] = mapped_column(JSON)


class KometaRun(Base):
    """a Kometa run, from its webhooks (web.kometa): run_start, the errors it sent, then
    run_end. Times are when helperr got them, since kometa sends its own local time
    without a zone. Kept for web.kometa.KEEP"""

    __tablename__ = "kometa_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    started_at: Mapped[datetime] = mapped_column(index=True)  # naive utc
    # None while it runs, or when kometa stopped without a run_end
    finished_at: Mapped[datetime | None]
    # run_end's run time
    run_seconds: Mapped[int | None]
    # run_end's counts, web.kometa.COUNTS
    counts: Mapped[dict[str, int] | None] = mapped_column(JSON)
    # its error events: [{"text", "where", "critical"}]
    errors: Mapped[list[dict[str, Any]]] = mapped_column(JSON)
    # the version event, which kometa sends when a newer version is out
    version: Mapped[str | None] = mapped_column(String(64))
    latest_version: Mapped[str | None] = mapped_column(String(64))


class PlaySession(Base):
    """a Plex session, from Tautulli's playback start/stop/error webhooks
    (web.play_sessions): every attempt, including those too short for Tautulli's history,
    so a title or device someone can't start shows. Times are when helperr got them.
    Kept for web.play_sessions.KEEP"""

    __tablename__ = "play_sessions"

    id: Mapped[int] = mapped_column(primary_key=True)
    # plex's session key: a stop or error goes to the open session with it
    session_key: Mapped[str] = mapped_column(String(64), index=True)
    started_at: Mapped[datetime] = mapped_column(index=True)  # naive utc
    # None while it plays (or when its stop never came)
    ended_at: Mapped[datetime | None]
    user_id: Mapped[int] = mapped_column(index=True)
    user: Mapped[str] = mapped_column(String(255))
    rating_key: Mapped[int | None]
    title: Mapped[str] = mapped_column(String(500))
    media_type: Mapped[str | None] = mapped_column(String(16))
    player: Mapped[str | None] = mapped_column(String(255))
    product: Mapped[str | None] = mapped_column(String(64))
    platform: Mapped[str | None] = mapped_column(String(64))
    location: Mapped[str | None] = mapped_column(String(16))  # lan, wan
    quality_profile: Mapped[str | None] = mapped_column(String(64))
    transcode_decision: Mapped[str | None] = mapped_column(String(32))
    video_decision: Mapped[str | None] = mapped_column(String(32))
    audio_decision: Mapped[str | None] = mapped_column(String(32))
    subtitle_decision: Mapped[str | None] = mapped_column(String(32))
    # the file's
    container: Mapped[str | None] = mapped_column(String(32))
    video_codec: Mapped[str | None] = mapped_column(String(32))
    video_resolution: Mapped[str | None] = mapped_column(String(16))
    audio_codec: Mapped[str | None] = mapped_column(String(32))
    audio_channels: Mapped[int | None]
    audio_profile: Mapped[str | None] = mapped_column(String(64))
    # where in the item it started and where it last was, in seconds
    start_offset: Mapped[int | None]
    end_offset: Mapped[int | None]
    # how long it streamed (tautulli's, less pauses), at its stop
    stream_seconds: Mapped[int | None]
    # tautulli sent playback error for it
    error: Mapped[bool] = mapped_column(default=False)


class Play(Base):
    """a play from Tautulli's history, copied by web.stats so request stats don't read all
    of it every time. Matched to requests by plex guid, which survives a move to another
    library (a rating key doesn't), and a show's by its rating key too, which covers
    episodes plex no longer has"""

    __tablename__ = "plays"

    # tautulli's history id
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    started_at: Mapped[datetime] = mapped_column(index=True)  # naive utc
    stopped_at: Mapped[datetime | None]
    # plex account id, like a seerr user's plexId
    user_id: Mapped[int] = mapped_column(index=True)
    username: Mapped[str] = mapped_column(String(255))
    # movie, episode, track...
    media_type: Mapped[str] = mapped_column(String(16))
    rating_key: Mapped[int | None]
    # an episode's show
    grandparent_rating_key: Mapped[int | None] = mapped_column(index=True)
    season: Mapped[int | None]
    episode: Mapped[int | None]
    # plex://movie/..., plex://episode/... (local://... for unmatched files), or before
    # plex's new agents com.plexapp.agents.thetvdb://121361/6/1 (?lang= dropped)
    guid: Mapped[str] = mapped_column(String(255), index=True)
    title: Mapped[str] = mapped_column(String(500))
    percent_complete: Mapped[int]
    # reached tautulli's watched percent
    watched: Mapped[bool]
    play_duration: Mapped[int | None]  # seconds
    # direct play, copy, transcode
    transcode_decision: Mapped[str | None] = mapped_column(String(32))
    platform: Mapped[str | None] = mapped_column(String(64))
    product: Mapped[str | None] = mapped_column(String(64))
    player: Mapped[str | None] = mapped_column(String(255))


class MediaRequest(Base):
    """a seerr request with how much of it the requester watched, rewritten by every
    web.stats sync"""

    __tablename__ = "media_requests"

    # seerr's request id
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    # movie or tv
    media_type: Mapped[str] = mapped_column(String(8))
    tmdb_id: Mapped[int | None]
    tvdb_id: Mapped[int | None]
    title: Mapped[str] = mapped_column(String(500))
    year: Mapped[int | None]
    # the request's: pending, approved, declined, failed, completed
    status: Mapped[str] = mapped_column(String(16))
    # the media's: pending, processing, partially available, available, deleted...
    media_status: Mapped[str] = mapped_column(String(32))
    is_4k: Mapped[bool]
    # requested seasons, empty for a movie
    seasons: Mapped[list[int]] = mapped_column(JSON)
    requested_at: Mapped[datetime] = mapped_column(index=True)
    available_at: Mapped[datetime | None]
    # seerr's user id and display name
    requester_id: Mapped[int] = mapped_column(index=True)
    requester: Mapped[str] = mapped_column(String(255))
    # the requester's plex account (Play.user_id), None when no tautulli user matched
    requester_user_id: Mapped[int | None]
    # 1 for a movie in plex, or the episodes plex has of the requested seasons
    items: Mapped[int]
    # of those, how many the requester finished / played at all
    watched: Mapped[int]
    started: Mapped[int]
    # the requester's plays of it, including episodes plex no longer has
    requester_plays: Mapped[int]
    last_played_at: Mapped[datetime | None]
    # other people who played any of it
    other_viewers: Mapped[int]
    synced_at: Mapped[datetime]


class LibraryItem(Base):
    """a movie, show or season in plex with everyone's plays of it, for the library page.
    Rewritten by every web.stats sync"""

    __tablename__ = "library_items"

    id: Mapped[int] = mapped_column(primary_key=True)
    # movie, show or season
    kind: Mapped[str] = mapped_column(String(8), index=True)
    # plex's rating key of the movie or show (a season's show)
    rating_key: Mapped[int]
    # a season's number, None for a movie or show
    season: Mapped[int | None]
    # the plex library's name
    library: Mapped[str] = mapped_column(String(255))
    title: Mapped[str] = mapped_column(String(500))
    year: Mapped[int | None]
    # for matching seerr requests
    tmdb_id: Mapped[int | None]
    tvdb_id: Mapped[int | None]
    # plex's addedAt; a season's is its first episode's
    added_at: Mapped[datetime | None]
    # episodes plex has of a show or season, None for a movie
    episodes: Mapped[int | None]
    # everyone's plays, including episodes plex no longer has
    plays: Mapped[int]
    viewers: Mapped[int]
    last_played_at: Mapped[datetime | None]
    last_viewer: Mapped[str | None] = mapped_column(String(255))
    synced_at: Mapped[datetime]


class LibrarySnapshot(Base):
    """a radarr/sonarr root folder on a day, for library growth (web.growth): one a day,
    the day's last read winning, kept for good; `estimated` rows are the past worked out
    from the files the library had when it was first read, one per month's end"""

    __tablename__ = "library_snapshots"
    __table_args__ = (UniqueConstraint("taken_on", "arr", "root_folder", "estimated"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    taken_on: Mapped[date] = mapped_column(index=True)
    # radarr or sonarr
    arr: Mapped[str] = mapped_column(String(8))
    root_folder: Mapped[str] = mapped_column(String(1000))
    # movies/series with a file, their files (sonarr: episodes with a file, as its
    # statistics count them) and size on disk
    items: Mapped[int]
    files: Mapped[int]
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    # the root folder's free space and its disk (the arr's diskspace mount and size);
    # None on estimated rows
    free_bytes: Mapped[int | None] = mapped_column(BigInteger)
    total_bytes: Mapped[int | None] = mapped_column(BigInteger)
    disk: Mapped[str | None] = mapped_column(String(1000))
    estimated: Mapped[bool]
    recorded_at: Mapped[datetime]


class Playback(Base):
    """a play from the last few weeks of Tautulli's history with how plex streamed it
    (get_stream_data), for the playback page. web.playback deletes older ones: it's about
    what happens now, not what happened before players or files changed"""

    __tablename__ = "playbacks"

    # tautulli's history id
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    started_at: Mapped[datetime] = mapped_column(index=True)  # naive utc
    # plex account id and tautulli's friendly name
    user_id: Mapped[int] = mapped_column(index=True)
    user: Mapped[str] = mapped_column(String(255))
    media_type: Mapped[str] = mapped_column(String(16))
    rating_key: Mapped[int | None]
    title: Mapped[str] = mapped_column(String(500))
    platform: Mapped[str | None] = mapped_column(String(64))
    product: Mapped[str | None] = mapped_column(String(64))
    player: Mapped[str | None] = mapped_column(String(255))
    # lan or wan
    location: Mapped[str | None] = mapped_column(String(16))
    # direct play, copy (direct stream), transcode
    transcode_decision: Mapped[str | None] = mapped_column(String(32))
    # False when tautulli had no stream data for it, the columns below are then empty
    details: Mapped[bool]
    # the player's quality setting: Original, or a limit like "4 Mbps 720p"
    quality_profile: Mapped[str | None] = mapped_column(String(64))
    # the file's, then what was streamed
    container: Mapped[str | None] = mapped_column(String(32))
    stream_container: Mapped[str | None] = mapped_column(String(32))
    container_decision: Mapped[str | None] = mapped_column(String(32))
    video_decision: Mapped[str | None] = mapped_column(String(32))
    video_codec: Mapped[str | None] = mapped_column(String(32))
    stream_video_codec: Mapped[str | None] = mapped_column(String(32))
    video_resolution: Mapped[str | None] = mapped_column(String(16))
    stream_video_resolution: Mapped[str | None] = mapped_column(String(16))
    video_dynamic_range: Mapped[str | None] = mapped_column(String(32))
    stream_video_dynamic_range: Mapped[str | None] = mapped_column(String(32))
    audio_decision: Mapped[str | None] = mapped_column(String(32))
    audio_codec: Mapped[str | None] = mapped_column(String(32))
    stream_audio_codec: Mapped[str | None] = mapped_column(String(32))
    audio_channels: Mapped[int | None]
    stream_audio_channels: Mapped[int | None]
    # burn, copy, transcode
    subtitle_decision: Mapped[str | None] = mapped_column(String(32))
    subtitle_codec: Mapped[str | None] = mapped_column(String(32))
    # kbps
    bitrate: Mapped[int | None]
    stream_bitrate: Mapped[int | None]
    hw_decoding: Mapped[bool | None]
    hw_encoding: Mapped[bool | None]


class HealthIncident(Base):
    """a problem a service had, from when web.health's checks first saw it to when it
    cleared (ended_at None while it lasts). Kept for web.health.KEEP"""

    __tablename__ = "health_incidents"

    id: Mapped[int] = mapped_column(primary_key=True)
    # unraid, radarr, sonarr, sabnzbd, bazarr, seerr, plex
    service: Mapped[str] = mapped_column(String(16), index=True)
    # the same problem from one check to the next: "down", "disk:/data", a health
    # message, "queue:<title>"...
    key: Mapped[str] = mapped_column(String(500))
    # the worst it was: warn or bad
    level: Mapped[str] = mapped_column(String(8))
    # the latest text
    text: Mapped[str] = mapped_column(String(1000))
    started_at: Mapped[datetime] = mapped_column(index=True)  # naive utc
    last_seen_at: Mapped[datetime]
    ended_at: Mapped[datetime | None] = mapped_column(index=True)
    # a stuck download's: what queue cleanup last did with it (done, dry_run, blocked,
    # failed) and when, so the health check doesn't queue a run for it every check
    # (web.queue_cleanup)
    cleanup: Mapped[str | None] = mapped_column(String(16))
    cleanup_at: Mapped[datetime | None]
    # a stuck download's: since when it has been in a state queue cleanup removes, which
    # stuck_for counts from (a download stalled for hours, then import blocked, isn't
    # due the minute it's blocked). None while it isn't, or cleanup is off
    removable_since: Mapped[datetime | None]


class LoginSession(Base):
    """a browser signed in with the password (AUTH_MODE=password, web.login). The cookie
    holds a random token, only its sha256 is stored, so the database can't sign anyone in"""

    __tablename__ = "login_sessions"

    # sha256 hex of the cookie's token
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    username: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime]  # naive utc
    last_seen_at: Mapped[datetime]


class AssistantChat(Base):
    """a conversation on the Assistant page (web.assistant). Kept for web.assistant.KEEP
    after its last question"""

    __tablename__ = "assistant_chats"

    id: Mapped[int] = mapped_column(primary_key=True)
    # the first question, cut short
    title: Mapped[str] = mapped_column(String(200))
    created_at: Mapped[datetime]  # naive utc
    updated_at: Mapped[datetime] = mapped_column(index=True)
    created_by: Mapped[str | None] = mapped_column(String(320))
    # idle, running (answering a question), failed (the last question got no answer)
    status: Mapped[str] = mapped_column(String(16))
    # why the last question got no answer, redacted
    error: Mapped[str | None] = mapped_column(Text)
    # what the chat has used of the api, summed over its questions
    input_tokens: Mapped[int] = mapped_column(server_default="0")
    output_tokens: Mapped[int] = mapped_column(server_default="0")
    cache_read_tokens: Mapped[int] = mapped_column(server_default="0")
    cache_write_tokens: Mapped[int] = mapped_column(server_default="0")
    tool_calls: Mapped[int] = mapped_column(server_default="0")


class AssistantMessage(Base):
    """one message of a chat as the api takes it back, in order: content blocks are
    stored exactly as the api sent them (thinking blocks must go back unchanged)"""

    __tablename__ = "assistant_messages"

    id: Mapped[int] = mapped_column(primary_key=True)
    chat_id: Mapped[int] = mapped_column(ForeignKey("assistant_chats.id", ondelete="CASCADE"), index=True)
    # question (a user message: the context, then the question), answer (Claude's,
    # with its tool calls) or results (a user message of tool results)
    kind: Mapped[str] = mapped_column(String(16))
    content: Mapped[list[dict[str, Any]]] = mapped_column(JSON)
    # a question's own words, as asked
    text: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime]


class AssistantAction(Base):
    """a fix Claude proposed (web.assistant_actions), done only when someone confirms it"""

    __tablename__ = "assistant_actions"

    id: Mapped[int] = mapped_column(primary_key=True)
    chat_id: Mapped[int] = mapped_column(ForeignKey("assistant_chats.id", ondelete="CASCADE"), index=True)
    # the propose_action call it came from
    tool_use_id: Mapped[str] = mapped_column(String(64))
    # web.assistant_actions.ACTIONS key
    kind: Mapped[str] = mapped_column(String(32))
    params: Mapped[dict[str, Any]] = mapped_column(JSON)
    # what it does, written by helperr from the services' data, not by Claude
    description: Mapped[str] = mapped_column(Text)
    # Claude's reason
    reason: Mapped[str] = mapped_column(Text)
    # proposed, done, failed, dismissed
    status: Mapped[str] = mapped_column(String(16))
    result: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime]
    acted_at: Mapped[datetime | None]
    acted_by: Mapped[str | None] = mapped_column(String(320))
    # Claude was told what became of it, with the next question
    reported: Mapped[bool] = mapped_column(server_default=false())


def make_engine(path: pathlib.Path) -> Engine:
    engine = create_engine(f"sqlite:///{path}")

    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(dbapi_connection: Any, _record: Any) -> None:
        cursor = dbapi_connection.cursor()
        # wal lets the ui read while a job writes; busy_timeout waits instead of failing
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=5000")
        # the container's filesystem is read-only, so temp files sqlite spills to (e.g.
        # the statement journal of a migration's DROP TABLE) would fail with disk I/O error
        cursor.execute("PRAGMA temp_store=MEMORY")
        cursor.close()

    return engine


def migrate(engine: Engine) -> None:
    """bring the database to the latest schema"""
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    with engine.begin() as connection:
        cfg.attributes["connection"] = connection
        command.upgrade(cfg, "head")
