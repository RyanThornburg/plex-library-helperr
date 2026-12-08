"""models.py - the settings a config document builds"""

import re
from dataclasses import dataclass, field, fields
from datetime import timedelta
from types import NoneType, UnionType
from typing import Any, get_args, get_origin


def _is_type(value: Any, expected: Any) -> bool:
    if expected is bool:
        return isinstance(value, bool)
    if expected is int:
        return isinstance(value, int) and not isinstance(value, bool)
    if expected is NoneType:
        return value is None
    origin = get_origin(expected)
    if origin is UnionType:
        return any(_is_type(value, option) for option in get_args(expected))
    if origin is list:
        (item,) = get_args(expected)
        return isinstance(value, list) and all(_is_type(v, item) for v in value)
    if expected in (str, timedelta):
        return isinstance(value, expected)
    # nested settings (rules, RemoverSettings) are built by the loader, not read from json
    return True


def check_types(settings: Any) -> None:
    """ValueError naming the first field that isn't its declared type. The config is json:
    a string where a list belongs would be read letter by letter ("keep" excluding the
    tags k, e and p), and 0 for a dry_run would mean live"""
    for f in fields(settings):
        value = getattr(settings, f.name)
        if not _is_type(value, f.type):
            raise ValueError(f"{f.name} must be {_type_name(f.type)}, got {value!r}")


def _type_name(expected: Any) -> str:
    if get_origin(expected) is UnionType:
        return " or ".join(_type_name(option) for option in get_args(expected))
    if get_origin(expected) is list:
        return f"a list of {_type_name(get_args(expected)[0])}"
    names = {bool: "true or false", int: "a whole number", str: "text", NoneType: "empty", timedelta: "a duration"}
    return names.get(expected, getattr(expected, "__name__", str(expected)))


@dataclass
class ProfileRule:
    """ProfileRule class"""

    profile: str
    studios: list[str] = field(default_factory=list[str])
    networks: list[str] = field(default_factory=list[str])
    titles: list[str] = field(default_factory=list[str])
    monitored: bool | None = None

    def __post_init__(self):
        check_types(self)
        if not any((self.studios, self.networks, self.titles)):
            raise ValueError(
                "ProfileRule requires at least one of [Titles, Networks, Studios]"
            )

    def __repr__(self):
        fields: list[tuple[str, str | None | list[str] | bool]] = [
            ("profile", self.profile),
            ("studios", self.studios or None),
            ("networks", self.networks or None),
            ("titles", self.titles or None),
            ("monitored", self.monitored),
        ]

        return (
            f"ProfileRule({','.join(f'{k}={v}' for k, v in fields if v is not None)})"
        )


@dataclass
class MoverRule:
    """
    plex_library: (str) plex library to refresh after moving
    path: (str) Media path to move matches to
    exclude_paths: (list[str]) Skip matches found at these locations

    certifications: (list[str]) Match based on certification/ratings
    exclude_certifications: (list[str]) Skip these certifications

    genres: (list[str]) Genre to match on
    genre_match: (str) "any" genre must match or "all" genres must match
    exclude_genres: (list[str]) Skip if any of these genres found

    studios: (list[str]) Radarr only - match on studio
    networks: (list[str]) Sonarr only - match on network

    tags: (list[str]) Tag to match on
    tag_match: (str) "any" tag must match or "all" tags must match
    exclude_tags: (list[str]) Skip if tag is found
    """

    path: str
    plex_library: str | None = None
    exclude_paths: list[str] = field(default_factory=list[str])

    certifications: list[str] = field(default_factory=list[str])
    exclude_certifications: list[str] = field(default_factory=list[str])

    genres: list[str] = field(default_factory=list[str])
    genre_match: str = "any"
    exclude_genres: list[str] = field(default_factory=list[str])

    studios: list[str] = field(default_factory=list[str])
    networks: list[str] = field(default_factory=list[str])

    tags: list[str] = field(default_factory=list[str])
    tag_match: str = "any"
    exclude_tags: list[str] = field(default_factory=list[str])

    def __post_init__(self):
        check_types(self)
        if self.genres and self.genre_match not in ("any", "all"):
            raise ValueError(
                f"MoverRule.genre_match must be 'any' or 'all', got '{self.genre_match}'"
            )
        if self.tags and self.tag_match not in ("any", "all"):
            raise ValueError(
                f"MoverRule.tag_match must be 'any' or 'all', got '{self.tag_match}'"
            )

        if not any(
            (self.tags, self.networks, self.studios, self.certifications, self.genres)
        ):
            raise ValueError(
                "MoverRule requires at least one of [Tags, Networks, Studios, Certifications, Genres]"
            )

    def __repr__(self):
        fields: list[tuple[str, str | None | list[str]]] = [
            ("plex_library", self.plex_library or None),
            ("path", self.path),
            ("exclude_paths", self.exclude_paths or None),
            ("certifications", self.certifications or None),
            ("exclude_certifications", self.exclude_certifications or None),
            ("genres", self.genres if self.genres else None),
            ("genre_match", self.genre_match if self.genres else None),
            ("exclude_genres", self.exclude_genres or None),
            ("tags", self.tags or None),
            ("tag_match", self.tag_match if self.tags else None),
            ("exclude_tags", self.exclude_tags or None),
            ("studios", self.studios or None),
            ("networks", self.networks or None),
        ]

        return f"MoverRule({','.join(f'{k}={v}' for k, v in fields if v is not None)})"


REMOVER_TYPES = ("seasons", "episodes")


@dataclass
class RemoverRule:
    """
    type: (str) "seasons" removes whole seasons, "episodes" removes episode files
    keep: (int) Number of latest seasons/episodes (with files) to always keep
    tags: (list[str]) Series with any of these tags are checked by this rule
    min_age: (timedelta) Every file in a season (or the episode file) must be older than this
    exclude_tags: (list[str]) Skip series with any of these tags
    include_specials: (bool) Specials (season 0) are eligible for removal, never count toward keep
    skip_if_watched_within: (timedelta) Protect content from the earliest recently watched
        removal candidate onward
    plex_library: (str) Plex library to refresh after removing (if autoscan is not setup)
    """

    type: str
    keep: int
    tags: list[str]
    min_age: timedelta
    exclude_tags: list[str] = field(default_factory=list[str])
    include_specials: bool = False
    skip_if_watched_within: timedelta | None = None
    plex_library: str | None = None

    def __post_init__(self):
        check_types(self)
        if self.type not in REMOVER_TYPES:
            raise ValueError(
                f"RemoverRule.type must be 'seasons' or 'episodes', got '{self.type}'"
            )
        if self.keep < 1:
            raise ValueError(
                f"RemoverRule.keep must be an integer >= 1, got '{self.keep}'"
            )
        if not self.tags:
            raise ValueError("RemoverRule requires at least one tag")
        if self.min_age <= timedelta(0):
            raise ValueError("RemoverRule.min_age must be greater than 0")
        if (
            self.skip_if_watched_within is not None
            and self.skip_if_watched_within <= timedelta(0)
        ):
            raise ValueError(
                "RemoverRule.skip_if_watched_within must be greater than 0"
            )

    @property
    def key(self) -> str:
        """identifies the rule outside the config document, e.g. its auto-approve setting in the web
        app's database. Removers can't share a tag, so their tag sets are unique"""
        return ",".join(sorted({t.casefold() for t in self.tags}))

    @property
    def label(self) -> str:
        """how pages name the rule"""
        return ", ".join(self.tags)

    def __repr__(self):
        fields: list[tuple[str, str | int | bool | None | list[str] | timedelta]] = [
            ("type", self.type),
            ("keep", self.keep),
            ("tags", self.tags),
            ("exclude_tags", self.exclude_tags or None),
            ("min_age", self.min_age),
            ("include_specials", self.include_specials or None),
            ("skip_if_watched_within", self.skip_if_watched_within),
            ("plex_library", self.plex_library or None),
        ]
        return (
            f"RemoverRule({','.join(f'{k}={v}' for k, v in fields if v is not None)})"
        )


@dataclass
class MovieRemoverRule:
    """Radarr removers: delete old movies (and their files) from a root folder
    path: (str) Radarr root folder the rule checks, e.g. /data/media/movies/movies-hallmark
    min_age: (timedelta) Added to Radarr and released longer ago than this
    exclude_tags: (list[str]) Skip movies with any of these tags
    skip_if_ever_watched: (bool) Keep movies anyone has ever played
    skip_if_watched_within: (timedelta) Keep movies played within this
    plex_library: (str) Plex library to refresh after removing (if autoscan is not setup)
    """

    path: str
    min_age: timedelta
    exclude_tags: list[str] = field(default_factory=list[str])
    skip_if_ever_watched: bool = False
    skip_if_watched_within: timedelta | None = None
    plex_library: str | None = None

    def __post_init__(self):
        check_types(self)
        if not self.path.strip("/ "):
            raise ValueError("MovieRemoverRule requires a root folder path")
        if self.min_age <= timedelta(0):
            raise ValueError("MovieRemoverRule.min_age must be greater than 0")
        if (
            self.skip_if_watched_within is not None
            and self.skip_if_watched_within <= timedelta(0)
        ):
            raise ValueError(
                "MovieRemoverRule.skip_if_watched_within must be greater than 0"
            )
        if self.skip_if_ever_watched and self.skip_if_watched_within is not None:
            raise ValueError(
                "MovieRemoverRule: use skip_if_ever_watched or skip_if_watched_within, not both"
            )

    @property
    def root(self) -> str:
        return self.path.rstrip("/")

    @property
    def watch_check(self) -> bool:
        return self.skip_if_ever_watched or self.skip_if_watched_within is not None

    @property
    def key(self) -> str:
        """like RemoverRule.key. Removers can't share a root folder, and sonarr tags
        can't hold a ':', so this never matches a sonarr remover's key"""
        return f"radarr:{self.root}"

    @property
    def label(self) -> str:
        """how pages name the rule"""
        return self.root

    def __repr__(self):
        fields: list[tuple[str, str | bool | None | list[str] | timedelta]] = [
            ("path", self.path),
            ("min_age", self.min_age),
            ("exclude_tags", self.exclude_tags or None),
            ("skip_if_ever_watched", self.skip_if_ever_watched or None),
            ("skip_if_watched_within", self.skip_if_watched_within),
            ("plex_library", self.plex_library or None),
        ]
        return (
            f"MovieRemoverRule({','.join(f'{k}={v}' for k, v in fields if v is not None)})"
        )


@dataclass
class RemoverSettings:
    """
    max_deletes: (int) Skip all removals if a run would delete more files than this.
    There's no dry_run: removers only delete what was approved, by reviewing a plan or
    auto-approve
    """

    max_deletes: int | None = None

    def __post_init__(self):
        check_types(self)
        if self.max_deletes is not None and self.max_deletes < 1:
            raise ValueError(
                f"remover_settings.max_deletes must be an integer >= 1, got '{self.max_deletes}'"
            )


# which stuck downloads queue cleanup may remove, each the arrs' trackedDownloadStates
# it covers. A record that's only flagged warning/error (a download client hiccup can
# flag the whole queue) is never one of them
QUEUE_STATES: dict[str, tuple[str, ...]] = {
    "failed": ("failed", "failedPending"),
    "import_blocked": ("importBlocked",),
    "import_pending": ("importPending",),
}
# like the arrs' Remove: remove from the download client too, or the queue only
QUEUE_METHODS = ("client", "ignore")
# don't blocklist, blocklist and search for a replacement, blocklist only
QUEUE_BLOCKLIST = ("none", "search", "only")
# shorter than this and a download the arr is about to sort out itself would be removed
QUEUE_MIN_STUCK_FOR = timedelta(hours=1)


@dataclass
class QueueCleanup:
    """
    [radarr.queue_cleanup] / [sonarr.queue_cleanup]: remove downloads stuck in the
    queue, after the health checks have seen them stuck for stuck_for.
    enabled: (bool) Off unless turned on
    stuck_for: (timedelta) How long a download has to be stuck, at least an hour
    states: (list[str]) QUEUE_STATES keys it may remove
    method: (str) QUEUE_METHODS: remove from the download client too, or the queue only
    blocklist: (str) QUEUE_BLOCKLIST
    max_per_run: (int) Remove none when more than this are due at once (a missing
        mount blocks every import), 0 = no limit
    dry_run: (bool) Starts on, whatever [settings].dry_run says
    """

    enabled: bool = False
    stuck_for: timedelta = timedelta(hours=6)
    states: list[str] = field(default_factory=lambda: ["failed", "import_blocked"])
    method: str = "client"
    blocklist: str = "search"
    max_per_run: int = 10
    dry_run: bool = True

    def __post_init__(self):
        check_types(self)
        if self.stuck_for < QUEUE_MIN_STUCK_FOR:
            raise ValueError("stuck_for must be at least 1h")
        if not self.states:
            raise ValueError("states needs at least one of " + ", ".join(QUEUE_STATES))
        if unknown := [s for s in self.states if s not in QUEUE_STATES]:
            raise ValueError(f"unknown states {unknown}, expected {', '.join(QUEUE_STATES)}")
        if self.method not in QUEUE_METHODS:
            raise ValueError(f"method must be one of {', '.join(QUEUE_METHODS)}, got '{self.method}'")
        if self.blocklist not in QUEUE_BLOCKLIST:
            raise ValueError(
                f"blocklist must be one of {', '.join(QUEUE_BLOCKLIST)}, got '{self.blocklist}'"
            )
        if self.max_per_run < 0:
            raise ValueError(f"max_per_run must be an integer >= 0, got '{self.max_per_run}'")

    def tracked_states(self) -> set[str]:
        """the arrs' trackedDownloadStates it removes"""
        return {state for key in self.states for state in QUEUE_STATES[key]}


# a profile's score override, "custom format name = score"
SCORE_OVERRIDE = re.compile(r"^(?P<name>.+?)\s*=\s*(?P<score>[+-]?\d+)$")


def parse_score_override(text: str) -> tuple[str, int]:
    """("Language: Not Original", -30000) from "Language: Not Original = -30000" """
    match = SCORE_OVERRIDE.match(text.strip())
    if not match:
        raise ValueError(f"score override '{text}' must be 'custom format name = score'")
    return match["name"].strip(), int(match["score"])


@dataclass
class TrashProfile:
    """
    [[radarr.trash.profiles]] / [[sonarr.trash.profiles]]: an arr quality profile kept in
    line with a TRaSH Guides quality profile (trash_guides).
    profile: (str) The arr's quality profile, by name
    guide: (str) The guide profile's trash_id
    score_set: (str) Which of the guide's score sets to score with (e.g. german), empty
        is the guide profile's own
    settings: (bool) Also its qualities, cutoff, minimum scores and language. Off: only
        custom format scores
    scores: (list[str]) "custom format name = score" overrides, which win over the guide
    create: (bool) Imported: when the arr has no profile by this name, the sync plans
        making it from the guide profile. Needs settings on
    """

    profile: str
    guide: str
    score_set: str = ""
    settings: bool = False
    scores: list[str] = field(default_factory=list[str])
    create: bool = False

    def __post_init__(self):
        check_types(self)
        if not self.profile.strip():
            raise ValueError("profile is required")
        if not self.guide.strip():
            raise ValueError("guide is required")
        if self.create and not self.settings:
            raise ValueError("create needs settings on: a new profile needs its qualities")
        names = [parse_score_override(s)[0].casefold() for s in self.scores]
        if len(names) != len(set(names)):
            raise ValueError("a custom format has more than one score override")

    def overrides(self) -> dict[str, int]:
        """custom format name (casefolded) -> score"""
        return {name.casefold(): score for name, score in map(parse_score_override, self.scores)}


@dataclass
class TrashSettings:
    """
    [radarr.trash] / [sonarr.trash]: keep the arr in line with TRaSH Guides. Every change
    is planned for review by the trash_sync job.
    formats: (bool) Keep the definitions of custom formats named as in the guides in line
        (the ones linked profiles score are added either way)
    auto_formats: (bool) Apply custom format definition updates without review (adding
        one, and every score, still waits for review)
    quality_sizes: (str) The guide's quality sizes to follow (movie, series, anime...),
        empty leaves the arr's alone
    profiles: (list[TrashProfile]) Quality profiles kept in line with a guide profile
    """

    formats: bool = False
    auto_formats: bool = False
    quality_sizes: str = ""
    profiles: list[TrashProfile] = field(default_factory=list[TrashProfile])

    def __post_init__(self):
        check_types(self)
        names = [p.profile.casefold() for p in self.profiles]
        if len(names) != len(set(names)):
            raise ValueError("a quality profile is linked more than once")
        if self.auto_formats and not self.formats:
            raise ValueError("auto_formats needs formats on")

    @property
    def enabled(self) -> bool:
        return self.formats or bool(self.quality_sizes) or bool(self.profiles)


@dataclass
class EmptyTrashSettings:
    """
    libraries: (list[str]) Plex libraries to empty the trash of, empty means every movie/show library
    max_items: (int) Skip a library if its trash holds more items than this (a missing mount trashes everything)
    max_deleted_items: (int) Skip a library if more items than this are fully deleted (no
        version left) and weren't removed by the web app's removers
    dry_run: (bool) Defaults to the [settings] dry_run
    """

    libraries: list[str] = field(default_factory=list[str])
    max_items: int = 100
    max_deleted_items: int = 50
    dry_run: bool = False

    def __post_init__(self):
        check_types(self)
        if self.max_items < 1:
            raise ValueError(
                f"plex.empty_trash.max_items must be an integer >= 1, got '{self.max_items}'"
            )
        if self.max_deleted_items < 0:
            raise ValueError(
                "plex.empty_trash.max_deleted_items must be an integer >= 0, "
                f"got '{self.max_deleted_items}'"
            )


def _positive_span(value: timedelta, name: str) -> None:
    if value <= timedelta(0):
        raise ValueError(f"web.{name} must be greater than 0")


@dataclass
class DuplicatesSettings:
    """
    libraries: (list[str]) Plex libraries to check, empty means every movie/show library
    min_age: (timedelta) Skip an item whose Radarr/Sonarr file was added within this long
        (an upgrade or a converter may still be at work)
    max_deletes: (int) A run deletes no versions when it would delete more files than this
    """

    libraries: list[str] = field(default_factory=list[str])
    min_age: timedelta = timedelta(days=3)
    max_deletes: int = 100

    def __post_init__(self):
        check_types(self)
        if self.min_age < timedelta(hours=1):
            raise ValueError("plex.duplicates.min_age must be at least 1h")
        if self.max_deletes < 1:
            raise ValueError(f"plex.duplicates.max_deletes must be an integer >= 1, got '{self.max_deletes}'")


@dataclass
class WebDefaults:
    """
    followup_delay: (timedelta) Empty trash this long after a live run moved/removed files or an upgrade
    followup_attempts: (int) Follow-ups tried in all when blocked (e.g. a scan running), 0 is off
    followup_lookback: (timedelta) Runs and upgrades older than this aren't followed up
    plan_max_age: (timedelta) A removers plan older than this can't be applied
    min_free_gb: (int) Radarr/Sonarr root folders and SABnzbd's folders with less free space (GB) are a problem, 0 is off
    disk_full_percent: (int) a disk holding Radarr/Sonarr root folders this full (%) is a warning on Status's Library disk card, 0 is off
    disk_min_free_tb: (int) the same with less free space than this (TB), 0 is off; either one warns
    """

    followup_delay: timedelta = timedelta(minutes=15)
    followup_attempts: int = 3
    followup_lookback: timedelta = timedelta(days=2)
    plan_max_age: timedelta = timedelta(days=7)
    min_free_gb: int = 100
    disk_full_percent: int = 90
    disk_min_free_tb: int = 0

    def __post_init__(self):
        check_types(self)
        _positive_span(self.followup_delay, "followup_delay")
        _positive_span(self.followup_lookback, "followup_lookback")
        _positive_span(self.plan_max_age, "plan_max_age")
        if not 0 <= self.followup_attempts <= 10:
            raise ValueError(
                f"web.followup_attempts must be an integer from 0 to 10, got '{self.followup_attempts}'"
            )
        if self.min_free_gb < 0:
            raise ValueError(f"web.min_free_gb must be a whole number of GB, 0 or more, got '{self.min_free_gb}'")
        if not 0 <= self.disk_full_percent <= 100:
            raise ValueError(f"web.disk_full_percent must be a whole percent from 0 to 100, got '{self.disk_full_percent}'")
        if self.disk_min_free_tb < 0:
            raise ValueError(f"web.disk_min_free_tb must be a whole number of TB, 0 or more, got '{self.disk_min_free_tb}'")


@dataclass
class TautulliConfig:
    """Tautulli watch history for remover watch protection"""

    url: str
    apikey: str
    # where the status page links to away from home, url is the local one
    public_url: str | None = None

    def __repr__(self):
        public = f",public_url={self.public_url}" if self.public_url else ""
        return f"TautulliConfig(url={self.url}{public},apikey={len(self.apikey) * '*'})"


@dataclass
class SeerrConfig:
    """Seerr (Overseerr) requests, for request stats"""

    url: str
    apikey: str
    # where the status page links to away from home, url is the local one
    public_url: str | None = None

    def __repr__(self):
        public = f",public_url={self.public_url}" if self.public_url else ""
        return f"SeerrConfig(url={self.url}{public},apikey={len(self.apikey) * '*'})"


@dataclass
class SabnzbdConfig:
    """SABnzbd's queue and history, for the status page"""

    url: str
    apikey: str
    # where the status page links to away from home, url is the local one
    public_url: str | None = None

    def __repr__(self):
        public = f",public_url={self.public_url}" if self.public_url else ""
        return f"SabnzbdConfig(url={self.url}{public},apikey={len(self.apikey) * '*'})"


@dataclass
class BazarrConfig:
    """Bazarr's health, providers and wanted subtitles, for the status page"""

    # with its base url when it has one, e.g. http://192.168.1.15:6767/subs
    url: str
    apikey: str
    # where the status page links to away from home, url is the local one
    public_url: str | None = None

    def __repr__(self):
        public = f",public_url={self.public_url}" if self.public_url else ""
        return f"BazarrConfig(url={self.url}{public},apikey={len(self.apikey) * '*'})"


@dataclass
class UnraidConfig:
    """Unraid's array, disks, parity checks, containers and notifications, for the status
    page, through its GraphQL api with a read-only (Viewer) key"""

    # the server's web ui, e.g. http://192.168.1.15 (the api is its /graphql)
    url: str
    apikey: str
    # where the status page links to away from home, url is the local one
    public_url: str | None = None

    def __repr__(self):
        public = f",public_url={self.public_url}" if self.public_url else ""
        return f"UnraidConfig(url={self.url}{public},apikey={len(self.apikey) * '*'})"


@dataclass
class PlexHostConfig:
    """the machine Plex runs on, through Prometheus node_exporter's /metrics (web.host):
    its media mounts, disk space, load, memory, network, for the status page

    url: (str) node_exporter, e.g. http://192.168.1.25:9100
    username, password: (str) its basic auth (web-config.yml), when it has one
    mounts: (list[str]) paths that must be mounted, e.g. the media's NFS mounts. Every
        network mount node_exporter reports is checked either way; listed ones are
        also missed when they're gone
    min_free_gb: (int) a local disk with less free space is a warning, 0 is off. Its own
        rather than [web] min_free_gb: this machine holds Plex's data, not the media
    """

    url: str
    username: str | None = None
    password: str | None = None
    mounts: list[str] = field(default_factory=list[str])
    min_free_gb: int = 50

    def __post_init__(self):
        check_types(self)
        if self.min_free_gb < 0:
            raise ValueError(f"plex_host.min_free_gb must be 0 or more, got {self.min_free_gb}")
        for mount in self.mounts:
            if not mount.startswith("/"):
                raise ValueError(f"plex_host.mounts must be absolute paths, got '{mount}'")

    def __repr__(self):
        fields_: list[tuple[str, str | None]] = [
            ("url", self.url),
            ("username", self.username or None),
            ("password", len(self.password) * "*" if self.password else None),
            ("mounts", ",".join(self.mounts) or None),
            ("min_free_gb", str(self.min_free_gb)),
        ]
        return f"PlexHostConfig({','.join(f'{k}={v}' for k, v in fields_ if v is not None)})"


# the models the assistant can use (web.assistant), best first
ASSISTANT_MODELS = {
    "claude-opus-5-5": "Claude Opus 5.5",
    "claude-sonnet-5-5": "Claude Sonnet 5.5",
    "claude-haiku-5-5": "Claude Haiku 5.5",
}
# how hard it thinks: higher is more thorough and costs more
ASSISTANT_EFFORTS = ("low", "medium", "high", "xhigh", "max")


@dataclass
class AssistantConfig:
    """the Assistant page's chat (web.assistant): Claude through Anthropic's api, with
    helperr's read-only tools

    apikey: (str) an Anthropic API key (console.anthropic.com), billed per use
    model: (str) ASSISTANT_MODELS key
    effort: (str) ASSISTANT_EFFORTS
    max_tool_calls: (int) tool calls one question may make before it has to answer
    """

    apikey: str
    model: str = "claude-opus-5-5"
    effort: str = "high"
    max_tool_calls: int = 30

    def __post_init__(self):
        check_types(self)
        if self.model not in ASSISTANT_MODELS:
            raise ValueError(f"assistant.model must be one of {', '.join(ASSISTANT_MODELS)}, got '{self.model}'")
        if self.effort not in ASSISTANT_EFFORTS:
            raise ValueError(f"assistant.effort must be one of {', '.join(ASSISTANT_EFFORTS)}, got '{self.effort}'")
        if not 1 <= self.max_tool_calls <= 100:
            raise ValueError(f"assistant.max_tool_calls must be from 1 to 100, got {self.max_tool_calls}")

    def __repr__(self):
        return (
            f"AssistantConfig(model={self.model},effort={self.effort},"
            f"max_tool_calls={self.max_tool_calls},apikey={len(self.apikey) * '*'})"
        )


# the status page's services a link can sit next to
LINK_SERVICES = {
    "unraid": "Unraid", "plex": "Plex", "radarr": "Radarr", "sonarr": "Sonarr",
    "bazarr": "Bazarr", "sabnzbd": "SABnzbd", "seerr": "Seerr",
}


@dataclass
class LinkConfig:
    """another tool the status page links to, e.g. Tracearr"""

    name: str
    url: str | None = None
    public_url: str | None = None
    # shown next to this service's own link (LINK_SERVICES), else under the services
    service: str | None = None


@dataclass
class PlexConfig:
    """Plex class for refreshing library"""

    baseurl: str | None
    token: str | None

    def __repr__(self):
        fields: list[tuple[str, str | None]] = [
            ("baseurl", self.baseurl or None),
            ("token", len(self.token) * "*" if self.token else None),
        ]
        return f"PlexConfig({','.join(f'{k}={v}' for k, v in fields if v is not None)})"


@dataclass
class AutoscanConfig:
    """Autoscan manual trigger for scanning moved folders"""

    url: str
    username: str | None = None
    password: str | None = None

    def __repr__(self):
        fields: list[tuple[str, str | None]] = [
            ("url", self.url),
            ("username", self.username or None),
            ("password", len(self.password) * "*" if self.password else None),
        ]
        return f"AutoscanConfig({','.join(f'{k}={v}' for k, v in fields if v is not None)})"


@dataclass
class ArrConfig:
    """shared arr config"""

    baseurl: str | None
    apikey: str | None
    tag: str | None
    movers: list[MoverRule] = field(default_factory=list[MoverRule])
    profilers: list[ProfileRule] = field(default_factory=list[ProfileRule])
    # sonarr's are RemoverRules, radarr's MovieRemoverRules
    removers: list[RemoverRule | MovieRemoverRule] = field(
        default_factory=list[RemoverRule | MovieRemoverRule]
    )
    remover_settings: RemoverSettings = field(default_factory=RemoverSettings)
    queue_cleanup: QueueCleanup = field(default_factory=QueueCleanup)
    trash: TrashSettings = field(default_factory=TrashSettings)
    dry_run: bool = False
    # where the status page links to away from home, baseurl is the local one
    public_url: str | None = None

    def __post_init__(self):
        check_types(self)

    def __repr__(self):
        fields: list[
            tuple[
                str,
                str
                | bool
                | None
                | list[MoverRule]
                | list[ProfileRule]
                | list[RemoverRule | MovieRemoverRule]
                | RemoverSettings
                | QueueCleanup
                | TrashSettings,
            ]
        ] = [
            ("baseurl", self.baseurl or None),
            ("public_url", self.public_url or None),
            ("apikey", len(self.apikey) * "*" if self.apikey else None),
            ("movers", self.movers or None),
            ("profilers", self.profilers or None),
            ("removers", self.removers or None),
            ("remover_settings", self.remover_settings if self.removers else None),
            ("queue_cleanup", self.queue_cleanup if self.queue_cleanup.enabled else None),
            ("trash", self.trash if self.trash.enabled else None),
            ("dry_run", self.dry_run),
            ("tag", self.tag or None),
        ]
        return f"ArrConfig({','.join(f'{k}={v}' for k, v in fields if v is not None)})"


@dataclass
class ConfigSettings:
    """ConfigSettings"""

    plex: PlexConfig | None
    radarr: ArrConfig | None
    sonarr: ArrConfig | None
    filter_time: timedelta | None = None
    autoscan: AutoscanConfig | None = None
    tautulli: TautulliConfig | None = None
    seerr: SeerrConfig | None = None
    sabnzbd: SabnzbdConfig | None = None
    bazarr: BazarrConfig | None = None
    unraid: UnraidConfig | None = None
    plex_host: PlexHostConfig | None = None
    assistant: AssistantConfig | None = None
    links: list[LinkConfig] = field(default_factory=list[LinkConfig])
    empty_trash: EmptyTrashSettings = field(default_factory=EmptyTrashSettings)
    duplicates: DuplicatesSettings = field(default_factory=DuplicatesSettings)
    web: WebDefaults = field(default_factory=WebDefaults)

    def __repr__(self):
        return f"ConfigSettings(filter_time={self.filter_time}, web={self.web}, plex={self.plex}, empty_trash={self.empty_trash}, duplicates={self.duplicates}, tautulli={self.tautulli}, seerr={self.seerr}, sabnzbd={self.sabnzbd}, bazarr={self.bazarr}, unraid={self.unraid}, plex_host={self.plex_host}, assistant={self.assistant}, links={self.links}, autoscan={self.autoscan}, sonarr={self.sonarr}, radarr={self.radarr})"
