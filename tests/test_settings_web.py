import re
import threading
import time
"""Tests for the settings pages and config api, against a real store and fake lookups"""

from datetime import timedelta
from urllib.parse import urlencode

import html
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from config.models import ConfigSettings
from results import JobResult
from tests.test_main import make_movie, make_quality_profile, make_root_folder
from tests.test_web import FORM, ORIGIN, FakeKeys, auth
from tests.test_web import settings  # noqa: F401 (fixture)
from web.app import create_app
from web.db import ConfigSecret, RemoverRuleSetting
from web.jobs import utc_now
from web.lookups import ArrLibrary, LookupFailed
from web.settings_common import turns_live

NOW = utc_now()


def movie(added, **kwargs):
    m = make_movie(**kwargs)
    m.added = added
    return m


class FakeLookups:
    """a radarr library of three movies, and two plex libraries"""

    def __init__(self):
        self.cleared = 0
        self.library = ArrLibrary(
            media=[
                movie(id=1, title="Bluey", genres=["Family", "Animation"], added=NOW, path="/movies/main/Bluey"),
                movie(id=2, title="Frozen", genres=["Family"], added=NOW - timedelta(days=30), path="/movies/main/Frozen"),
                movie(id=3, title="Heat", genres=["Crime"], added=NOW, path="/movies/main/Heat"),
            ],
            root_folders=[make_root_folder("/movies/main"), make_root_folder("/movies/kids")],
            profiles=[make_quality_profile("HD-1080p"), make_quality_profile("NoDownload")],
            tags=["helperr", "kids"],
            fetched_at=NOW,
        )

    def clear(self):
        self.cleared += 1

    def arr_library(self, arr_name, arr, refresh=False):
        if arr is None or not arr.baseurl:
            raise LookupFailed(f"{arr_name.title()} isn't connected")
        return self.library

    def plex_libraries(self, plex):
        return [("Movies", "movie"), ("Kids Movies", "movie"), ("Music", "artist")]


@pytest.fixture
def runs():
    return []


@pytest.fixture
def client(settings, runs):  # noqa: F811
    def run_job(job: str, config: ConfigSettings) -> JobResult:
        runs.append(config)
        return JobResult(job)

    app = create_app(settings, keys=FakeKeys(), run_job=run_job, run_scheduler=False, lookups=FakeLookups())
    with TestClient(app) as c:
        yield c


def post(client, url: str, fields: dict | list | None = None):
    body = urlencode(fields or {}, doseq=True)
    return client.post(url, content=body, headers={**auth(), **FORM}, follow_redirects=False)


def version(client) -> int:
    return client.get("/api/config", headers=auth()).json()["version"]


def document(client) -> dict:
    return client.get("/api/config", headers=auth()).json()["config"]


def connect_radarr(client):
    response = post(
        client,
        "/settings/connections/radarr",
        {"version": version(client), "action": "save", "url": "http://radarr:7878/", "secret": "radarr-key"},
    )
    assert response.status_code == 303


def store(client):
    return client.app.state.store


def loaded(client, url: str) -> str:
    """the fingerprint a rule's form is opened with, saving or deleting it by number needs it"""
    return re.search(r'name="loaded" value="(\w+)"', client.get(url, headers=auth()).text).group(1)


class TestGeneral:
    def test_page(self, client):
        page = client.get("/settings", headers=auth()).text
        assert "Follow-up empty trash" in page
        assert 'value="15m"' in page

    def test_save(self, client):
        response = post(
            client,
            "/settings",
            {"version": 0, "dry_run": "on", "filter_time": "2d", "followup_delay": "30m",
             "followup_attempts": "0", "followup_lookback": "1d", "plan_max_age": "3d", "min_free_gb": "250",
             "disk_full_percent": "85", "disk_min_free_tb": "10"},
        )
        assert (response.status_code, response.headers["location"]) == (303, "/settings?saved=1")
        assert document(client) == {
            "settings": {"dry_run": True, "filter_time": "2d"},
            "web": {"followup_delay": "30m", "followup_attempts": 0, "followup_lookback": "1d", "plan_max_age": "3d", "min_free_gb": 250,
                    "disk_full_percent": 85, "disk_min_free_tb": 10},
        }
        assert client.app.state.runner.defaults().plan_max_age == timedelta(days=3)

    def test_disk_thresholds(self, client):
        fields = {"version": 0, "dry_run": "on", "filter_time": "", "followup_delay": "15m", "followup_attempts": "3",
                  "followup_lookback": "2d", "plan_max_age": "7d", "min_free_gb": "100"}
        response = post(client, "/settings", {**fields, "disk_full_percent": "101", "disk_min_free_tb": "-1"})
        assert response.status_code == 400
        assert "at most 100%" in response.text and "Library disk free space must be at least 0" in response.text
        # a page from before the fields existed keeps the defaults
        assert post(client, "/settings", fields).status_code == 303
        assert document(client)["web"]["disk_full_percent"] == 90
        assert 'name="disk_full_percent"' in client.get("/settings", headers=auth()).text

    def test_invalid_shows_errors_and_saves_nothing(self, client):
        response = post(
            client,
            "/settings",
            {"version": 0, "dry_run": "on", "filter_time": "1 day", "followup_delay": "15m",
             "followup_attempts": "x", "followup_lookback": "2d", "plan_max_age": "7d", "min_free_gb": "-1"},
        )
        assert response.status_code == 400
        assert "invalid duration &#39;1 day&#39;" in response.text
        assert "Follow-up attempts must be a whole number" in response.text
        assert "Low disk space must be at least 0" in response.text
        assert version(client) == 0

    def test_going_live_needs_confirming(self, client):
        fields = {"version": 0, "filter_time": "", "followup_delay": "15m", "followup_attempts": "3",
                  "followup_lookback": "2d", "plan_max_age": "7d", "min_free_gb": "100"}
        response = post(client, "/settings", fields)
        assert response.status_code == 200
        assert "Save and go live" in response.text
        assert "Empty Plex trash" in response.text
        assert version(client) == 0
        response = post(client, "/settings", {**fields, "confirm_live": "1"})
        assert response.status_code == 303
        assert document(client)["settings"]["dry_run"] is False

    def test_stale_page_conflicts(self, client):
        fields = {"dry_run": "on", "filter_time": "", "followup_delay": "15m", "followup_attempts": "3",
                  "followup_lookback": "2d", "plan_max_age": "7d", "min_free_gb": "100"}
        assert post(client, "/settings", {**fields, "version": 0}).status_code == 303
        response = post(client, "/settings", {**fields, "version": 0})
        assert response.status_code == 400
        assert "changed since this page was loaded" in response.text


class TestConnections:
    def test_each_service_is_a_folded_line(self, client):
        connect_radarr(client)
        page = client.get("/settings/connections", headers=auth()).text
        assert re.search(r'<li id="radarr">\s*<details>', page) and re.search(r'<li id="sonarr">\s*<details>', page)
        assert '<span class="line-state">connected</span>' in page and "http://radarr:7878" in page
        # a form with news opens: here a save that failed
        response = post(client, "/settings/connections/sonarr", {"version": version(client), "action": "save", "url": "nope"})
        assert re.search(r'<li id="sonarr">\s*<details open>', response.text)
        assert re.search(r'<li id="radarr">\s*<details>', response.text)

    def test_key_is_saved_encrypted_and_never_shown(self, client, runs):
        connect_radarr(client)
        page = client.get("/settings/connections", headers=auth()).text
        assert "radarr-key" not in page
        assert "saved, leave empty to keep" in page
        assert document(client)["radarr"] == {"baseurl": "http://radarr:7878"}
        assert "radarr-key" not in client.get("/api/config", headers=auth()).text
        assert client.app.state.lookups.cleared == 1
        # jobs run with it
        client.post("/api/jobs/movers", json={"dry_run": True}, headers={**auth(), **ORIGIN})
        client.app.state.runner.wait_idle()
        assert runs[0].radarr.apikey == "radarr-key"

    def test_connecting_while_general_is_live_starts_dry(self, client):
        # a new arr section would inherit General's live dry run, unconfirmed
        store(client).save({"settings": {"dry_run": False}}, "me", "live", 0)
        connect_radarr(client)
        assert document(client)["radarr"] == {"baseurl": "http://radarr:7878", "dry_run": True}
        assert store(client).load_settings().radarr.dry_run is True

    def test_rule_save_while_general_is_live_starts_dry(self, client):
        store(client).save({"settings": {"dry_run": False}}, "me", "live", 0)
        response = post(client, "/settings/radarr/movers/new", {"version": version(client), "action": "save", "path": "/movies/kids", "genres": "Family"})
        assert response.status_code == 303
        assert document(client)["radarr"]["dry_run"] is True

    def test_empty_key_keeps_the_saved_one(self, client):
        connect_radarr(client)
        post(client, "/settings/connections/radarr", {"version": version(client), "action": "save", "url": "http://RADARR:7878/radarr", "secret": ""})
        settings = store(client).load_settings()
        assert (settings.radarr.baseurl, settings.radarr.apikey) == ("http://RADARR:7878/radarr", "radarr-key")

    def test_saved_key_isnt_sent_to_another_server(self, client):
        """a changed url would get the saved key: it has to be entered again"""
        connect_radarr(client)
        response = post(client, "/settings/connections/radarr", {"version": version(client), "action": "save", "url": "http://elsewhere:7878", "secret": ""})
        assert response.status_code == 400
        assert "radarr.apikey is saved for another server" in response.text
        assert document(client)["radarr"]["baseurl"] == "http://radarr:7878"
        post(client, "/settings/connections/radarr", {"version": version(client), "action": "save", "url": "http://elsewhere:7878", "secret": "other-key"})
        settings = store(client).load_settings()
        assert (settings.radarr.baseurl, settings.radarr.apikey) == ("http://elsewhere:7878", "other-key")

    def test_api_cant_move_a_saved_key_either(self, client):
        connect_radarr(client)
        body = client.get("/api/config", headers=auth()).json()
        body["config"]["radarr"]["baseurl"] = "https://radarr:7878"
        response = client.put("/api/config", json={"version": body["version"], "config": body["config"]}, headers={**auth(), **ORIGIN})
        assert response.status_code == 422
        assert document(client)["radarr"]["baseurl"] == "http://radarr:7878"

    def test_test_with_another_url_needs_the_key(self, client, monkeypatch):
        connect_radarr(client)
        seen = []
        monkeypatch.setattr("web.connection_routes.check_connection", lambda service, values: seen.append(values) or "Radarr")
        response = post(client, "/settings/connections/radarr", {"version": version(client), "action": "test", "url": "http://elsewhere:7878"})
        assert "enter the key again to test another server" in response.text
        assert seen == []
        post(client, "/settings/connections/radarr", {"version": version(client), "action": "test", "url": "http://elsewhere:7878", "secret": "typed"})
        assert seen[0]["secret"] == "typed"

    def test_key_required_at_first(self, client):
        response = post(client, "/settings/connections/sonarr", {"version": 0, "action": "save", "url": "http://sonarr:8989"})
        assert response.status_code == 400
        assert "API key is required" in response.text

    def test_bad_url(self, client):
        response = post(client, "/settings/connections/plex", {"version": 0, "action": "save", "url": "plex:32400", "secret": "t"})
        assert "URL must start with http" in response.text

    def test_test_uses_the_saved_key(self, client, monkeypatch):
        connect_radarr(client)
        seen = []

        def check(service, values):
            seen.append((service, values))
            return "Radarr 6.4.4"

        monkeypatch.setattr("web.connection_routes.check_connection", check)
        response = post(client, "/settings/connections/radarr", {"version": version(client), "action": "test", "url": "http://radarr:7878"})
        assert "Connected to Radarr 6.4.4" in response.text
        assert seen == [("radarr", {"url": "http://radarr:7878", "public_url": "", "username": "", "secret": "radarr-key"})]
        assert "radarr-key" not in response.text

    def test_test_needs_only_its_own_key_to_decrypt(self, client, monkeypatch):
        # another connection's key saved under an old HELPERR_SECRET_KEY doesn't stop it
        connect_radarr(client)
        with Session(client.app.state.engine) as session:
            session.add(ConfigSecret(name="tautulli.apikey", value="saved-under-another-key", updated_at=utc_now()))
            session.commit()
        monkeypatch.setattr("web.connection_routes.check_connection", lambda service, values: "Radarr 6.4.4")
        response = post(client, "/settings/connections/radarr", {"version": version(client), "action": "test", "url": "http://radarr:7878"})
        assert "Connected to Radarr 6.4.4" in response.text

    def test_a_slow_test_doesnt_block_other_requests(self, client, monkeypatch):
        """a connection test runs in a worker thread: the app keeps answering while an
        arr takes its time (it used to run on the event loop and freeze everything)"""
        started, release = threading.Event(), threading.Event()

        def check(service, values):
            started.set()
            release.wait(5)
            return "Radarr 6.4.4"

        monkeypatch.setattr("web.connection_routes.check_connection", check)
        form = {"version": version(client), "action": "test", "url": "http://radarr:7878", "secret": "new-key"}
        testing = threading.Thread(target=post, args=(client, "/settings/connections/radarr", form))
        testing.start()
        try:
            assert started.wait(5)
            began = time.monotonic()
            assert client.get("/healthz").status_code == 200
            # answered while the test still waits, not after it gives up
            assert time.monotonic() - began < 2 and not release.is_set()
        finally:
            release.set()
            testing.join(5)

    def test_failed_test_is_shown_without_the_key(self, client, monkeypatch):
        def check(service, values):
            raise LookupFailed("ConnectionError: http://radarr:7878 refused")

        monkeypatch.setattr("web.connection_routes.check_connection", check)
        response = post(client, "/settings/connections/radarr", {"version": 0, "action": "test", "url": "http://radarr:7878", "secret": "new-key"})
        assert "Test failed: ConnectionError" in response.text
        assert version(client) == 0

    def test_disconnect_forgets_url_and_key_keeps_rules(self, client):
        connect_radarr(client)
        post(client, "/settings/radarr/movers/new", {"version": version(client), "action": "save", "path": "/movies/kids", "genres": "Family"})
        post(client, "/settings/connections/radarr", {"version": version(client), "action": "disconnect"})
        assert document(client)["radarr"] == {"movers": [{"path": "/movies/kids", "genres": ["Family"]}]}
        assert store(client).secret_info() == {}

    def test_public_url(self, client):
        fields = {"version": 0, "action": "save", "url": "http://sab:8080", "public_url": "https://sab.example.com/", "secret": "k"}
        post(client, "/settings/connections/sabnzbd", fields)
        assert store(client).load_settings().sabnzbd.public_url == "https://sab.example.com"
        response = post(client, "/settings/connections/sabnzbd", {**fields, "version": version(client), "public_url": "sab.example.com"})
        assert "Public URL must start with http" in response.text
        post(client, "/settings/connections/sabnzbd", {**fields, "version": version(client), "public_url": "", "secret": ""})
        assert store(client).load_settings().sabnzbd.public_url is None

    def test_unraid(self, client):
        assert 'placeholder="http://192.168.1.15"' in client.get("/settings/connections", headers=auth()).text
        fields = {"version": 0, "action": "save", "url": "http://192.168.1.15/", "public_url": "https://unraid.example.com", "secret": "viewer-key"}
        post(client, "/settings/connections/unraid", fields)
        unraid = store(client).load_settings().unraid
        assert (unraid.url, unraid.public_url, unraid.apikey) == ("http://192.168.1.15", "https://unraid.example.com", "viewer-key")
        # the key is kept out of the document and its history
        assert document(client)["unraid"] == {"url": "http://192.168.1.15", "public_url": "https://unraid.example.com"}

    def test_duplicates_settings(self, client):
        page = client.get("/settings/duplicates", headers=auth()).text
        assert 'name="min_age" value="3d"' in page and 'name="max_deletes" type="number" min="1" value="100"' in page
        response = post(client, "/settings/duplicates", {"version": 0, "min_age": "soon", "max_deletes": "5"})
        assert "invalid duration" in response.text
        post(client, "/settings/duplicates", {"version": 0, "min_age": "12h", "max_deletes": "5", "libraries": "TV Shows"})
        assert document(client)["plex"]["duplicates"] == {"min_age": "12h", "max_deletes": 5, "libraries": ["TV Shows"]}
        assert store(client).load_settings().duplicates.max_deletes == 5

    def test_disconnect_forgets_the_public_url(self, client):
        connect_radarr(client)
        post(client, "/settings/connections/radarr", {"version": version(client), "action": "save", "url": "http://radarr:7878", "public_url": "https://radarr.example.com"})
        assert document(client)["radarr"]["public_url"] == "https://radarr.example.com"
        post(client, "/settings/connections/radarr", {"version": version(client), "action": "disconnect"})
        assert "public_url" not in document(client).get("radarr", {})

    def test_other_links(self, client):
        add = {"action": "add", "name": "Tracearr", "url": "http://unraid:3000/", "public_url": ""}
        assert post(client, "/settings/links", {"version": 0, **add}).status_code == 303
        post(client, "/settings/links", {"version": version(client), **add, "name": "Unraid", "url": "", "public_url": "https://unraid.example.com"})
        assert document(client)["links"] == [
            {"name": "Tracearr", "url": "http://unraid:3000"}, {"name": "Unraid", "public_url": "https://unraid.example.com"},
        ]
        assert "Tracearr" in client.get("/settings/connections", headers=auth()).text
        post(client, "/settings/links", {"version": version(client), **add, "name": "Tracearr2", "service": "plex"})
        assert document(client)["links"][-1] == {"name": "Tracearr2", "url": "http://unraid:3000", "service": "plex"}
        assert "with Plex" in client.get("/settings/connections", headers=auth()).text
        post(client, "/settings/links", {"version": version(client), "action": "remove", "index": "3"})
        response = post(client, "/settings/links", {"version": version(client), **add, "url": "unraid:3000"})
        assert "url must start with http" in response.text
        post(client, "/settings/links", {"version": version(client), "action": "remove", "index": "1"})
        post(client, "/settings/links", {"version": version(client), "action": "remove", "index": "1"})
        assert "links" not in document(client)
        assert post(client, "/settings/links", {"version": version(client), "action": "remove", "index": "1"}).status_code == 404

    def test_history_a_page_at_a_time(self, client, monkeypatch):
        monkeypatch.setattr("web.settings_routes.HISTORY_PAGE", 2)
        for n in range(3):
            post(client, "/settings/links", {"version": version(client), "action": "add", "name": f"L{n}", "url": "http://x"})
        page = client.get("/settings/history", headers=auth()).text
        assert 'href="/settings/history/3"' in page and 'href="/settings/history/1"' not in page
        assert 'href="/settings/history?before=2">Older versions' in page
        page = client.get("/settings/history?before=2", headers=auth()).text
        assert 'href="/settings/history/1"' in page and '<span class="tag">current</span>' not in page

    def test_a_rule_changed_in_another_tab_isnt_overwritten(self, client):
        for path in ("/movies/a", "/movies/b"):
            post(client, "/settings/radarr/movers/new", {"version": version(client), "action": "save", "path": path, "genres": "Family"})
        opened = loaded(client, "/settings/radarr/movers/2")
        # another tab deletes mover 1, so this form's number 2 no longer exists... or is another rule
        post(client, "/settings/radarr/movers/new", {"version": version(client), "action": "save", "path": "/movies/c", "genres": "Family"})
        post(client, "/settings/radarr/movers/1/delete", {"version": version(client), "loaded": loaded(client, "/settings/radarr/movers/1")})
        response = post(client, "/settings/radarr/movers/2", {"version": version(client), "loaded": opened, "action": "save", "path": "/movies/b2", "genres": "Family"})
        assert "changed since this form was opened" in response.text
        assert [m["path"] for m in document(client)["radarr"]["movers"]] == ["/movies/b", "/movies/c"]

    def test_autoscan_without_password(self, client):
        response = post(client, "/settings/connections/autoscan", {"version": 0, "action": "save", "url": "http://autoscan:3030", "username": ""})
        assert response.status_code == 303
        assert store(client).load_settings().autoscan.url == "http://autoscan:3030"

    def plex(self, client, **fields):
        return post(client, "/settings/connections/plex", {
            "version": version(client), "action": "save", "url": "http://192.168.1.25:32400", **fields,
        })

    def test_plex_machine_stats_in_plexs_form(self, client):
        page = client.get("/settings/connections", headers=auth()).text
        # one form for the machine: no line of its own
        assert 'id="plex-host-url"' in page and 'id="plex_host"' not in page
        response = self.plex(
            client, secret="plex-token", host_url=" http://192.168.1.25:9100/ ", host_username="helperr",
            host_secret="node-secret", host_mounts="/mnt/unraid/data\n\n /mnt/unraid/backup \n", host_min_free_gb="20",
        )
        assert response.status_code == 303
        settings = store(client).load_settings()
        assert settings.plex.token == "plex-token"
        host = settings.plex_host
        assert (host.url, host.username, host.password, host.mounts, host.min_free_gb) == (
            "http://192.168.1.25:9100", "helperr", "node-secret", ["/mnt/unraid/data", "/mnt/unraid/backup"], 20,
        )
        # the password is a secret, never in the document
        assert document(client)["plex_host"] == {
            "url": "http://192.168.1.25:9100", "username": "helperr", "mounts": ["/mnt/unraid/data", "/mnt/unraid/backup"],
            "min_free_gb": 20,
        }
        page = client.get("/settings/connections", headers=auth()).text
        assert "/mnt/unraid/data\n/mnt/unraid/backup</textarea>" in page and 'value="20"' in page
        # saving again with the password field empty keeps it
        self.plex(client, host_url="http://192.168.1.25:9100", host_username="helperr", host_min_free_gb="50")
        assert store(client).load_settings().plex_host.password == "node-secret"
        assert "min_free_gb" not in document(client)["plex_host"]

    def test_an_empty_url_turns_the_machine_stats_off(self, client):
        self.plex(client, secret="plex-token", host_url="http://192.168.1.25:9100", host_secret="node-secret")
        self.plex(client, host_url="  ")
        settings = store(client).load_settings()
        assert settings.plex_host is None and settings.plex.token == "plex-token"
        assert "plex_host.password" not in store(client).secret_info()

    def test_disconnecting_plex_removes_its_machine_too(self, client):
        self.plex(client, secret="plex-token", host_url="http://192.168.1.25:9100", host_secret="node-secret")
        post(client, "/settings/connections/plex", {"version": version(client), "action": "disconnect"})
        assert "plex_host" not in document(client)
        assert "plex_host.password" not in store(client).secret_info()

    def test_bad_machine_fields(self, client):
        response = self.plex(client, secret="plex-token", host_url="http://192.168.1.25:9100", host_mounts="mnt/data", host_min_free_gb="lots")
        assert response.status_code == 400
        assert "Mounts must be absolute paths" in response.text and "whole number of GB" in response.text

    def test_test_checks_the_machine_too(self, client, monkeypatch):
        seen = []

        def check(service, values):
            seen.append((service, values))
            return {"plex": "Plex rattPlex 1.43.5", "plex_host": "node_exporter 1.10.2 on rattPlex"}[service]

        monkeypatch.setattr("web.connection_routes.check_connection", check)
        response = self.plex(client, action="test", secret="plex-token", host_url="http://192.168.1.25:9100", host_username="helperr", host_secret="node-secret")
        assert "Connected to Plex rattPlex 1.43.5, and its machine&#39;s stats: node_exporter 1.10.2 on rattPlex" in response.text
        assert seen[1] == ("plex_host", {"url": "http://192.168.1.25:9100", "username": "helperr", "secret": "node-secret"})
        assert "node-secret" not in response.text


class TestRules:
    def test_add_edit_move_delete_movers(self, client):
        connect_radarr(client)
        page = client.get("/settings/radarr/movers/new", headers=auth()).text
        # choices come from radarr and plex
        assert '<option value="/movies/kids">' in page
        assert '<option value="Kids Movies">' in page
        assert '<option value="Animation">' in page

        response = post(
            client,
            "/settings/radarr/movers/new",
            {"version": version(client), "action": "save", "path": "/movies/kids", "plex_library": "Kids Movies",
             "genres": "Family\nAnimation\nfamily", "genre_match": "all", "tag_match": "any"},
        )
        assert (response.status_code, response.headers["location"]) == (303, "/movers?saved=1")
        post(client, "/settings/radarr/movers/new", {"version": version(client), "action": "save", "path": "/movies/main", "certifications": "R"})
        assert document(client)["radarr"]["movers"] == [
            {"path": "/movies/kids", "plex_library": "Kids Movies", "genres": ["Family", "Animation"], "genre_match": "all"},
            {"path": "/movies/main", "certifications": ["R"]},
        ]
        page = client.get("/movers", headers=auth()).text
        assert "genres all of Family, Animation" in page

        post(client, "/settings/radarr/movers/2/move?direction=up", {"version": version(client)})
        assert [m["path"] for m in document(client)["radarr"]["movers"]] == ["/movies/main", "/movies/kids"]
        post(client, "/settings/radarr/movers/1", {"version": version(client), "loaded": loaded(client, "/settings/radarr/movers/1"), "action": "save", "path": "/movies/main", "certifications": "R\nNC-17"})
        assert document(client)["radarr"]["movers"][0]["certifications"] == ["R", "NC-17"]
        post(client, "/settings/radarr/movers/1/delete", {"version": version(client), "loaded": loaded(client, "/settings/radarr/movers/1")})
        assert [m["path"] for m in document(client)["radarr"]["movers"]] == ["/movies/kids"]
        notes = [v["note"] for v in client.get("/api/config/versions", headers=auth()).json()]
        assert notes[:3] == ["Radarr mover 1 deleted", "Radarr mover 1 edited", "Radarr mover 2 moved up"]

    @pytest.mark.parametrize("number", [0, -1, 3])
    def test_a_rule_number_that_doesnt_exist_changes_nothing(self, client, number):
        for path in ("/movies/a", "/movies/b"):
            post(client, "/settings/radarr/movers/new", {"version": version(client), "action": "save", "path": path, "genres": "Family"})
        opened = loaded(client, "/settings/radarr/movers/2")
        saved = post(client, f"/settings/radarr/movers/{number}", {"version": version(client), "loaded": opened, "action": "save", "path": "/movies/x", "genres": "Family"})
        deleted = post(client, f"/settings/radarr/movers/{number}/delete", {"version": version(client), "loaded": opened})
        assert "changed since this form was opened" in saved.text
        assert deleted.status_code == 409
        assert [m["path"] for m in document(client)["radarr"]["movers"]] == ["/movies/a", "/movies/b"]

    def test_deleting_a_rule_another_tab_moved_changes_nothing(self, client):
        for path in ("/movies/a", "/movies/b"):
            post(client, "/settings/radarr/movers/new", {"version": version(client), "action": "save", "path": path, "genres": "Family"})
        opened = loaded(client, "/settings/radarr/movers/1")
        # another tab moves /movies/b up: number 1 is a different rule now
        post(client, "/settings/radarr/movers/2/move?direction=up", {"version": version(client)})
        deleted = post(client, "/settings/radarr/movers/1/delete", {"version": version(client), "loaded": opened})
        assert deleted.status_code == 409 and "changed since this form was opened" in deleted.text
        assert [m["path"] for m in document(client)["radarr"]["movers"]] == ["/movies/b", "/movies/a"]

    def test_saving_by_number_needs_the_loaded_rule_and_version(self, client):
        post(client, "/settings/radarr/movers/new", {"version": 0, "action": "save", "path": "/movies/a", "genres": "Family"})
        rule = {"action": "save", "path": "/movies/x", "genres": "Family"}
        without_loaded = post(client, "/settings/radarr/movers/1", {"version": version(client), **rule})
        without_version = post(client, "/settings/radarr/movers/1", {"loaded": loaded(client, "/settings/radarr/movers/1"), **rule})
        assert "changed since this form was opened" in without_loaded.text
        assert "reload the page" in without_version.text
        assert document(client)["radarr"]["movers"] == [{"path": "/movies/a", "genres": ["Family"]}]

    def test_invalid_rule_is_refused(self, client):
        response = post(client, "/settings/radarr/movers/new", {"version": 0, "action": "save", "path": "/movies/kids"})
        assert response.status_code == 400
        assert "requires at least one of" in response.text
        assert version(client) == 0

    def test_unknown_rule(self, client):
        assert client.get("/settings/radarr/movers/1", headers=auth()).status_code == 404
        assert client.get("/settings/radarr/removers/1", headers=auth()).status_code == 404
        assert client.get("/settings/radarr/pruners/new", headers=auth()).status_code == 404
        assert client.get("/settings/lidarr", headers=auth()).status_code == 404

    def test_preview_saves_nothing(self, client):
        connect_radarr(client)
        response = post(
            client,
            "/settings/radarr/movers/new",
            {"version": version(client), "action": "preview", "path": "/movies/kids", "genres": "Family"},
        )
        assert response.status_code == 200
        assert "Matches <strong>2</strong>" in response.text
        assert "Bluey" in response.text and "Frozen" in response.text and "Heat" not in response.text
        assert "radarr" not in document(client) or "movers" not in document(client)["radarr"]

    def test_a_form_and_its_preview_load_the_settings_once(self, client, monkeypatch):
        connect_radarr(client)
        loads = []
        real = client.app.state.load_config
        monkeypatch.setattr(client.app.state, "load_config", lambda: loads.append(1) or real())
        client.get("/settings/radarr/movers/new", headers=auth())
        assert len(loads) == 1
        post(client, "/settings/radarr/movers/new", {"version": version(client), "action": "preview", "path": "/movies/kids", "genres": "Family"})
        assert len(loads) == 2

    def test_preview_counts_earlier_movers_and_filter_time(self, client):
        connect_radarr(client)
        post(client, "/settings/radarr/movers/new", {"version": version(client), "action": "save", "path": "/movies/kids", "genres": "Animation"})
        store(client).save({**document(client), "settings": {"dry_run": True, "filter_time": "1d"}}, None, "x", version(client))
        response = post(client, "/settings/radarr/movers/new", {"version": version(client), "action": "preview", "path": "/movies/kids", "genres": "Family"})
        # Bluey is the first mover's
        assert "Matches <strong>1</strong>" in response.text
        assert "1 more that an earlier mover matches first" in response.text
        assert "added within 1d: 0 of these" in response.text

    def test_preview_profiler(self, client):
        connect_radarr(client)
        response = post(client, "/settings/radarr/profilers/new", {"version": version(client), "action": "preview", "profile": "NoDownload", "titles": "Heat"})
        assert "Would change <strong>1</strong>" in response.text

    def test_choices_failing_still_allows_typing(self, client):
        page = client.get("/settings/radarr/movers/new", headers=auth()).text
        assert "Radarr isn&#39;t connected" in page
        assert '<input id="path" name="path"' in page

    def test_profiler(self, client):
        post(client, "/settings/sonarr/profilers/new", {"version": 0, "action": "save", "profile": "NoDownload", "networks": "HBO", "monitored": "false"})
        assert document(client)["sonarr"]["profilers"] == [{"profile": "NoDownload", "networks": ["HBO"], "monitored": False}]

    def test_arr_options(self, client):
        post(client, "/settings/sonarr", {"version": 0, "dry_run": "true", "tag": "helperr"})
        assert document(client)["sonarr"] == {"dry_run": True, "tag": "helperr"}
        response = post(client, "/settings/sonarr", {"version": version(client), "dry_run": "inherit", "tag": ""})
        assert response.status_code == 303
        assert document(client)["sonarr"] == {}


class TestMoversPage:
    def test_each_arrs_options_movers_and_profilers(self, client):
        post(client, "/settings/radarr/movers/new", {"version": 0, "action": "save", "path": "/movies/kids", "genres": "Family"})
        post(client, "/settings/sonarr/profilers/new", {"version": version(client), "action": "save", "profile": "NoDownload", "networks": "HBO"})
        page = client.get("/movers", headers=auth()).text
        assert '<section class="arr-rules" id="radarr">' in page and '<section class="arr-rules" id="sonarr">' in page
        assert "<code>/movies/kids</code>" in page and "NoDownload" in page
        # an options form per arr, its fields' ids unique on the page
        assert page.count('id="radarr-dry-run"') == 1 and page.count('id="sonarr-dry-run"') == 1
        assert 'href="/settings/sonarr/profilers/new"' in page and 'aria-current="page">' in page

    def test_the_old_arr_pages_lead_here(self, client):
        response = client.get("/settings/radarr", headers=auth(), follow_redirects=False)
        assert (response.status_code, response.headers["location"]) == (303, "/movers#radarr")
        assert client.get("/settings/lidarr", headers=auth(), follow_redirects=False).status_code == 404

    def test_an_options_error_shows_on_its_arr(self, client):
        response = post(client, "/settings/sonarr", {"version": 0, "dry_run": "maybe", "tag": "x"})
        assert response.status_code == 400
        sonarr = response.text[response.text.index('id="sonarr"'):]
        radarr = response.text[response.text.index('id="radarr"'):response.text.index('id="sonarr"')]
        assert "errors-list" in sonarr and "errors-list" not in radarr

    def test_a_rule_form_goes_back_to_movers(self, client):
        page = client.get("/settings/radarr/movers/new", headers=auth()).text
        assert 'href="/movers"' in page and "<title>New Radarr mover · Helperr</title>" in page


class TestRemovers:
    REMOVER = {"action": "save", "type": "seasons", "keep": "2", "tags": "rm-2", "min_age": "90d"}

    def test_add_and_list(self, client):
        response = post(client, "/settings/sonarr/removers/new", {**self.REMOVER, "version": 0})
        assert response.headers["location"] == "/removers?saved=1"
        assert document(client)["sonarr"]["removers"] == [{"type": "seasons", "keep": 2, "tags": ["rm-2"], "min_age": "90d"}]
        page = client.get("/removers", headers=auth()).text
        assert "rm-2" in page and "/settings/sonarr/removers/1" in page

    @pytest.mark.parametrize(
        "fields, error",
        [({"min_age": "90"}, "invalid duration"), ({"keep": "0"}, "Keep must be at least 1"), ({"tags": ""}, "at least one tag")],
    )
    def test_invalid(self, client, fields, error):
        response = post(client, "/settings/sonarr/removers/new", {**self.REMOVER, "version": 0, **fields})
        assert response.status_code == 400
        assert error in response.text

    def test_shared_tag_refused(self, client):
        post(client, "/settings/sonarr/removers/new", {**self.REMOVER, "version": 0})
        response = post(client, "/settings/sonarr/removers/new", {**self.REMOVER, "version": version(client), "type": "episodes"})
        assert "already used by remover #1" in response.text

    def test_editing_an_auto_approved_rule_turns_it_off(self, client):
        post(client, "/settings/sonarr/removers/new", {**self.REMOVER, "version": 0})
        with Session(client.app.state.engine) as session:
            session.add(RemoverRuleSetting(rule_key="rm-2", auto_approve=True, updated_at=utc_now()))
            session.commit()
        post(client, "/settings/sonarr/removers/1", {**self.REMOVER, "version": version(client), "loaded": loaded(client, "/settings/sonarr/removers/1"), "keep": "1"})
        with Session(client.app.state.engine) as session:
            assert session.get_one(RemoverRuleSetting, "rm-2").auto_approve is False

    def test_max_deletes(self, client):
        post(client, "/settings/sonarr/remover-settings", {"version": 0, "max_deletes": "50"})
        assert document(client)["sonarr"]["remover_settings"] == {"max_deletes": 50}
        post(client, "/settings/sonarr/remover-settings", {"version": version(client), "max_deletes": ""})
        assert document(client)["sonarr"] == {}


class TestMovieRemovers:
    REMOVER = {"path": "/movies/kids", "min_age": "730d", "watched": "always", "plex_library": "Kids Movies"}

    def test_form_offers_root_folders(self, client):
        connect_radarr(client)
        page = client.get("/settings/radarr/removers/new", headers=auth()).text
        assert 'value="/movies/kids"' in page and "Keep if anyone ever played it" in page

    def test_create(self, client):
        response = post(client, "/settings/radarr/removers/new", {**self.REMOVER, "version": 0})
        assert response.status_code == 303 and response.headers["location"] == "/removers?saved=1"
        assert document(client)["radarr"]["removers"] == [
            {"path": "/movies/kids", "min_age": "730d", "plex_library": "Kids Movies"}
        ]
        page = client.get("/removers", headers=auth()).text
        assert "/movies/kids" in page and "/settings/radarr/removers/1" in page and "removed too" in page

    @pytest.mark.parametrize(
        "watched, within, saved",
        [("ever", "", {"skip_if_ever_watched": True}), ("within", "180d", {"skip_if_watched_within": "180d"}),
         # a window typed in but not chosen isn't saved
         ("always", "180d", {})],
    )
    def test_watched_choice(self, client, watched, within, saved):
        fields = {**self.REMOVER, "version": 0, "watched": watched, "skip_if_watched_within": within}
        assert post(client, "/settings/radarr/removers/new", fields).status_code == 303
        rule = document(client)["radarr"]["removers"][0]
        assert {k: v for k, v in rule.items() if k.startswith("skip_")} == saved
        # the edit form shows the choice again
        page = client.get("/settings/radarr/removers/1", headers=auth()).text
        assert f'<option value="{watched}" selected' in page

    @pytest.mark.parametrize(
        "fields, error",
        [({"path": ""}, "Root folder is required"), ({"min_age": "2y"}, "invalid duration"),
         ({"watched": "within"}, "Played within is required"), ({"watched": "within", "skip_if_watched_within": "x"}, "invalid duration")],
    )
    def test_invalid(self, client, fields, error):
        response = post(client, "/settings/radarr/removers/new", {**self.REMOVER, "version": 0, **fields})
        assert response.status_code == 400
        assert error in response.text
        # the choice survives the error
        if fields.get("watched") == "within":
            assert '<option value="within" selected' in response.text

    def test_folder_used_twice_refused(self, client):
        post(client, "/settings/radarr/removers/new", {**self.REMOVER, "version": 0})
        response = post(client, "/settings/radarr/removers/new", {**self.REMOVER, "version": version(client), "path": "/movies/kids/"})
        assert "already used by remover #1" in response.text

    def test_auto_approve_and_editing_turns_it_off(self, client):
        post(client, "/settings/radarr/removers/new", {**self.REMOVER, "version": 0})
        # auto-approve needs a cap
        post(client, "/settings/radarr/remover-settings", {"version": version(client), "max_deletes": "5"})
        key = "radarr:/movies/kids"
        page = client.get("/removers/auto-approve?" + urlencode({"rule": key}), headers=auth()).text
        assert "delete movies and their files" in page and "watched or not" in page
        action = html.unescape(re.search(r'action="(/removers/auto-approve\?[^"]+)"', page).group(1))
        response = client.post(action, headers={**auth(), **ORIGIN}, follow_redirects=False)
        assert response.status_code == 303
        rules = [{k: v for k, v in r.items() if k != "fingerprint"} for r in client.get("/api/removers", headers=auth()).json()]
        assert {"rule": key, "auto_approve": True, "service": "RADARR", "path": "/movies/kids"} in rules
        post(client, "/settings/radarr/removers/1", {**self.REMOVER, "version": version(client), "loaded": loaded(client, "/settings/radarr/removers/1"), "min_age": "365d"})
        with Session(client.app.state.engine) as session:
            assert session.get_one(RemoverRuleSetting, key).auto_approve is False

    def test_max_deletes(self, client):
        post(client, "/settings/radarr/remover-settings", {"version": 0, "max_deletes": "5"})
        assert document(client)["radarr"]["remover_settings"] == {"max_deletes": 5}
        assert 'id="radarr_max_deletes" name="max_deletes" type="number" min="1" value="5"' in client.get("/removers", headers=auth()).text


class TestTrash:
    def test_libraries_from_plex(self, client):
        page = client.get("/settings/trash", headers=auth()).text
        # needs a plex connection, so typed in
        assert "Plex" in page
        post(client, "/settings/connections/plex", {"version": 0, "action": "save", "url": "http://plex:32400", "secret": "plex-token"})
        page = client.get("/settings/trash", headers=auth()).text
        assert 'value="Kids Movies"' in page and 'value="Music"' not in page

    def test_save(self, client):
        response = post(
            client,
            "/settings/trash",
            [("version", 0), ("libraries", "Movies"), ("libraries", "Kids Movies"), ("max_items", "500"),
             ("max_deleted_items", "0"), ("dry_run", "true")],
        )
        assert response.status_code == 303
        assert document(client)["plex"]["empty_trash"] == {
            "libraries": ["Movies", "Kids Movies"], "max_items": 500, "max_deleted_items": 0, "dry_run": True,
        }

    def test_going_live_needs_confirming(self, client):
        response = post(client, "/settings/trash", {"version": 0, "max_items": "100", "max_deleted_items": "50", "dry_run": "false"})
        assert "Save and go live" in response.text
        assert version(client) == 0


class TestQueueCleanup:
    def fields(self, **overrides):
        fields = {
            "version": None,
            "radarr_enabled": "1", "radarr_hours": "12", "radarr_states": ["failed", "import_blocked"],
            "radarr_method": "ignore", "radarr_blocklist": "only", "radarr_max_per_run": "5", "radarr_dry_run": "true",
        }
        return {**fields, **overrides}

    def test_needs_an_arr(self, client):
        page = client.get("/settings/queue", headers=auth()).text
        assert "Connect Radarr or Sonarr first" in page

    def test_page_shows_defaults(self, client):
        connect_radarr(client)
        page = client.get("/settings/queue", headers=auth()).text
        assert 'name="radarr_hours" type="number" min="1" value="6"' in page
        assert 'name="radarr_states" value="failed" checked' in page
        assert 'name="radarr_states" value="import_pending">' in page
        assert 'name="sonarr_hours"' not in page
        assert '<option value="true" selected>On: list what would be removed' in page

    def test_save(self, client):
        connect_radarr(client)
        response = post(client, "/settings/queue", self.fields(version=version(client)))
        assert response.status_code == 303
        assert document(client)["radarr"]["queue_cleanup"] == {
            "enabled": True, "stuck_for": "12h", "states": ["failed", "import_blocked"], "method": "ignore",
            "blocklist": "only", "max_per_run": 5, "dry_run": True,
        }
        assert "sonarr" not in document(client)
        page = client.get("/settings/queue", headers=auth()).text
        assert 'value="12"' in page and '<option value="only" selected>' in page

    def test_invalid_keeps_values(self, client):
        connect_radarr(client)
        response = post(client, "/settings/queue", self.fields(version=version(client), radarr_hours="0", radarr_states=[]))
        assert "Radarr: Stuck for must be at least 1" in response.text
        assert "Radarr: check at least one kind" in response.text
        assert "queue_cleanup" not in document(client)["radarr"]

    def test_going_live_needs_confirming(self, client):
        connect_radarr(client)
        before = version(client)
        response = post(client, "/settings/queue", self.fields(version=before, radarr_dry_run="false"))
        assert "Save and go live" in response.text
        assert "Clear stuck downloads" in response.text
        assert version(client) == before
        response = post(client, "/settings/queue", self.fields(version=before, radarr_dry_run="false", confirm_live="1"))
        assert response.status_code == 303
        assert document(client)["radarr"]["queue_cleanup"]["dry_run"] is False


class TestHistory:
    def test_error_banner_cant_come_from_the_url(self, client):
        post(client, "/settings/sonarr", {"version": 0, "dry_run": "true", "tag": "one"})
        page = client.get(f"/settings/history/{version(client)}?error=Call+support+now", headers=auth()).text
        assert "Call support now" not in page

    def test_diff_and_restore(self, client):
        post(client, "/settings/sonarr", {"version": 0, "dry_run": "true", "tag": "one"})
        first = version(client)
        post(client, "/settings/sonarr", {"version": first, "dry_run": "true", "tag": "two"})
        page = client.get(f"/settings/history/{version(client)}", headers=auth()).text
        assert '<span class="diff-del">-    &#34;tag&#34;: &#34;one&#34;</span>' in page
        assert '<span class="diff-add">+    &#34;tag&#34;: &#34;two&#34;</span>' in page
        assert "History" in client.get("/settings/history", headers=auth()).text

        response = post(client, f"/settings/history/{first}/restore", {"version": version(client)})
        assert response.status_code == 303
        assert document(client)["sonarr"]["tag"] == "one"
        assert client.get("/api/config/versions", headers=auth()).json()[0]["note"] == f"Restored version {first}"

    def test_restoring_a_live_version_needs_confirming(self, client):
        store(client).save({"settings": {"dry_run": False}}, None, "live", 0)
        live = version(client)
        store(client).save({"settings": {"dry_run": True}}, None, "dry", live)
        response = post(client, f"/settings/history/{live}/restore", {"version": version(client)})
        assert "Save and go live" in response.text

    def test_missing_version(self, client):
        assert client.get("/settings/history/9", headers=auth()).status_code == 404


class TestConfigApi:
    def test_put_and_get(self, client):
        body = {"version": 0, "config": {"settings": {"dry_run": True}, "radarr": {"movers": [{"path": "/m", "genres": ["a"], "genre_match": "any"}]}}}
        response = client.put("/api/config", json=body, headers={**auth(), **ORIGIN})
        assert response.status_code == 200
        data = client.get("/api/config", headers=auth()).json()
        assert data["version"] == response.json()["version"]
        assert data["config"]["radarr"]["movers"] == [{"path": "/m", "genres": ["a"]}]

    @pytest.mark.parametrize(
        "body, status, error",
        [
            ({"version": 5, "config": {}}, 409, "changed since"),
            ({"version": 0, "config": {"settings": {"filter_time": "x"}}}, 422, "filter_time"),
            ({"version": 0, "config": {"radarr": {"apikey": "k"}}}, 422, "secrets can only be set"),
            ({"version": 0, "config": {"settings": {"dry_run": False}, "radarr": {}}}, 422, "confirm_live"),
        ],
        ids=["conflict", "invalid", "secret", "live"],
    )
    def test_refused(self, client, body, status, error):
        response = client.put("/api/config", json=body, headers={**auth(), **ORIGIN})
        assert response.status_code == status
        assert error in response.json()["error"]

    def test_live_with_confirm(self, client):
        body = {"version": 0, "config": {"settings": {"dry_run": False}}, "confirm_live": True}
        assert client.put("/api/config", json=body, headers={**auth(), **ORIGIN}).status_code == 200

    def test_partly_live_to_fully_live_needs_confirming(self, client):
        store(client).save({"settings": {"dry_run": True}, "radarr": {"dry_run": False}, "sonarr": {}}, "me", "a", 0)
        body = {"version": version(client), "config": {"settings": {"dry_run": True}, "radarr": {"dry_run": False}, "sonarr": {"dry_run": False}}}
        response = client.put("/api/config", json=body, headers={**auth(), **ORIGIN})
        assert response.status_code == 422
        assert response.json()["live"] == ["movers"]

    def test_versions_and_restore(self, client):
        store(client).save({"settings": {"dry_run": True, "filter_time": "1d"}}, "me", "a", 0)
        first = version(client)
        store(client).save({"settings": {"dry_run": True}}, "me", "b", first)
        [latest, older] = client.get("/api/config/versions", headers=auth()).json()
        assert (older["id"], older["note"], older["created_by"]) == (first, "a", "me")
        assert client.get(f"/api/config/versions/{first}", headers=auth()).json()["config"]["settings"]["filter_time"] == "1d"
        response = client.post(f"/api/config/versions/{first}/restore", json={"version": latest["id"]}, headers={**auth(), **ORIGIN})
        assert response.status_code == 200
        assert document(client)["settings"]["filter_time"] == "1d"

    def test_needs_access(self, client):
        assert client.get("/api/config").status_code == 403
        assert client.get("/settings/connections").status_code == 403


def test_every_settings_page_renders(client):
    connect_radarr(client)
    post(client, "/settings/radarr/movers/new", {"version": version(client), "action": "save", "path": "/movies/kids", "genres": "Family"})
    for url in ("/settings", "/settings/connections", "/settings/radarr", "/settings/sonarr", "/settings/trash",
                "/settings/queue", "/settings/webhook", "/settings/history", f"/settings/history/{version(client)}",
                "/settings/radarr/movers/1", "/settings/radarr/profilers/new", "/settings/sonarr/removers/new", "/removers"):
        response = client.get(url, headers=auth())
        assert response.status_code == 200, url
        assert "Traceback" not in response.text



class TestTurnsLive:
    @pytest.mark.parametrize(
        "before, after, live",
        [
            ({}, {"settings": {"dry_run": False}}, ["empty_trash"]),
            ({}, {"settings": {"dry_run": False}, "radarr": {}}, ["movers", "empty_trash"]),
            # one arr live already, the other going live still asks
            ({"radarr": {"dry_run": False}, "sonarr": {}}, {"radarr": {"dry_run": False}, "sonarr": {"dry_run": False}}, ["movers"]),
            # a new arr inheriting a live General
            ({"settings": {"dry_run": False}}, {"settings": {"dry_run": False}, "sonarr": {}}, ["movers"]),
            ({"radarr": {"dry_run": False}}, {"radarr": {"dry_run": False}}, []),
            ({"radarr": {"dry_run": False}}, {"radarr": {"dry_run": True}}, []),
            # an invalid config before counts as dry
            ({"settings": {"dry_run": "x"}}, {"radarr": {"dry_run": False}}, ["movers"]),
        ],
    )
    def test_turns_live(self, before, after, live):
        assert turns_live(before, after) == live
