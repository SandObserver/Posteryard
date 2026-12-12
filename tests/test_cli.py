import logging
import os
import sqlite3
import threading
from contextlib import closing
from datetime import date
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image, features

from posteryard import cli, http, pipeline, why
from posteryard.jellyfin import Emby
from posteryard.maintainerr import Maintainerr
from posteryard.notify import Notifier
from posteryard.plex import Plex
from posteryard.store import Store
from posteryard.worker import Restored
from tests.fakes import FakeWorker, LookupPlex, cli_main


@pytest.fixture
def run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    return cli_main(tmp_path, monkeypatch)


def test_art_next_by_name_without_quotes(run: Any, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(["art", "next", "the", "office"]) == 0
    assert FakeWorker.calls == [("next", "5646")]
    assert "The Office (2005, show): preview (DRY_RUN is on" in capsys.readouterr().out


def test_art_reset_a_season(run: Any, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(["art", "reset", "The Office", "--season", "2"]) == 0
    assert FakeWorker.calls == [("reset", "5648")]
    assert capsys.readouterr().out.strip() == "The Office (2005) Season 2: uploaded"


def test_an_ambiguous_name_changes_nothing(run: Any, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(["art", "set", "Dune", "--url", "https://example.org/a.jpg"]) == 1
    assert FakeWorker.calls == []
    out = capsys.readouterr().err
    assert 'posteryard art set "Dune 2021" --url https://example.org/a.jpg   or 8120' in out


def test_a_missing_season_changes_nothing(run: Any, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(["forget", "The Office", "--season", "7"]) == 1
    assert FakeWorker.calls == []
    assert "has no season 7" in capsys.readouterr().err


def test_forget_hands_the_title_back_and_renders_it(run: Any) -> None:
    assert run(["forget", "5646"]) == 0
    assert FakeWorker.calls == [("process", "5646")]


def test_find_lists_keys(run: Any, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(["find", "dune"]) == 0
    assert capsys.readouterr().out.splitlines() == ["  4411  Dune (1984, movie)", "  8120  Dune (2021, movie)"]
    assert run(["find", "zzyzx"]) == 1


def test_commands_that_change_plex_need_plex_settings(
    run: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("PLEX_TOKEN")
    assert run(["art", "next", "The Office"]) == 2
    assert "PLEX_URL and PLEX_TOKEN" in capsys.readouterr().err


def test_preview_needs_something_to_render(run: Any) -> None:
    assert run(["preview"]) == 2
    assert run(["preview", "--tmdb", "film:1"]) == 2


@pytest.mark.parametrize("shaping", [True, False])
def test_preview_warns_when_text_shaping_is_missing(
    run: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], shaping: bool
) -> None:
    monkeypatch.setattr(features, "check", lambda feature: shaping)
    assert run(["preview"]) == 2
    assert ("cannot load FriBiDi" in capsys.readouterr().err) is not shaping


def test_a_misspelled_setting_is_named_at_startup(
    run: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DRYRUN", "false")
    run(["preview"])
    assert 'msg="setting not known, ignored" setting=DRYRUN did_you_mean=DRY_RUN' in capsys.readouterr().out


def test_an_old_setting_name_is_named_at_startup(
    run: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PLEX_LIBRARIES", "Movies")
    run(["preview"])
    out = capsys.readouterr().out
    assert 'msg="setting renamed, the old name stops working in 0.13.0" setting=PLEX_LIBRARIES use=LIBRARIES' in out


def test_an_old_setting_name_beside_the_new_one_is_ignored(
    run: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PLEX_LIBRARIES", "Films")
    monkeypatch.setenv("LIBRARIES", "Movies")
    run(["preview"])
    out = capsys.readouterr().out
    assert 'msg="old setting name ignored, remove it" setting=PLEX_LIBRARIES use=LIBRARIES' in out
    assert "setting renamed" not in out


@pytest.mark.parametrize(
    ("tz", "advice"),
    [("Europe/Londn", "did_you_mean=Europe/London"), ("Mars/Olympus", 'hint="Use a name such as America/New_York"')],
)
def test_an_unknown_time_zone_is_named_at_startup(
    run: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tz: str, advice: str
) -> None:
    monkeypatch.setenv("TZ", tz)
    run(["preview"])
    assert f'msg="time zone not known, the clock runs on UTC" tz={tz} {advice}' in capsys.readouterr().out


def test_a_misspelled_key_is_named_before_the_missing_key_error(
    run: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("TMDB_API_KEY")
    monkeypatch.setenv("TMDB_APIKEY", "example")
    assert run(["preview"]) == 2
    out = capsys.readouterr()
    assert "setting=TMDB_APIKEY did_you_mean=TMDB_API_KEY" in out.out
    assert "TMDB_API_KEY is required" in out.err


def test_config_shows_the_settings_without_a_server(
    run: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("PLEX_TOKEN")
    monkeypatch.setenv("SWEEP_MINUTES", "30")
    assert run(["config"]) == 0
    assert "30  (default 15)" in capsys.readouterr().out


def test_test_alert_needs_a_service(run: Any, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(["test-alert"]) == 1
    assert "NOTIFY_URLS" in capsys.readouterr().err


def test_health_asks_the_service_on_its_port(
    run: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    status = [200]

    class Health(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(status[0] if self.path == "/healthz" else 404)
            self.end_headers()

        def log_message(self, *args: Any) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Health)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        monkeypatch.setenv("LISTEN_PORT", str(server.server_address[1]))
        assert run(["health"]) == 0
        status[0] = 503
        assert run(["health"]) == 1
        assert "HTTP 503" in capsys.readouterr().err
    finally:
        server.shutdown()
        server.server_close()
    assert run(["health"]) == 1
    assert "not reachable" in capsys.readouterr().err


def test_a_database_from_a_newer_release_stops_the_command(
    run: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with closing(sqlite3.connect(tmp_path / "state.db")) as db:
        db.execute("PRAGMA user_version=999")
    assert run(["forget", "5646"]) == 2
    assert "newer than this Posteryard supports" in capsys.readouterr().err


def test_restore_needs_all(run: Any) -> None:
    with pytest.raises(SystemExit):
        run(["restore"])


def test_debug_logging_keeps_url_logging_libraries_quiet(run: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOG_LEVEL", "debug")
    run(["find", "dune"])
    assert logging.getLogger().level == logging.DEBUG
    assert logging.getLogger("urllib3").level == logging.WARNING
    logging.getLogger().setLevel(logging.WARNING)


def test_a_data_folder_from_another_server_stops_the_command(
    run: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(["forget", "5646"]) == 0
    other = LookupPlex()
    other.identity = "emby:other"
    monkeypatch.setattr(cli, "Plex", lambda url, token: other)
    FakeWorker.calls = []
    assert run(["forget", "5646"]) == 2
    assert "belongs to another media server (plex:example)" in capsys.readouterr().err
    assert FakeWorker.calls == []


def plan(key: str) -> pipeline.Plan:
    return pipeline.Plan(key, "poster", "Example", {}, lambda: Image.new("RGB", (4, 6)), ["art from TMDB"])


def test_preview_from_tmdb_saves_each_plan_and_counts_failures(
    run: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def plan_tmdb(ctx: Any, kind: str, tmdb_id: int, seasons: list[int]) -> list[pipeline.Plan]:
        if tmdb_id == 404:
            raise pipeline.NotFoundError("TMDB has no movie 404")
        return [plan(f"{kind}-{tmdb_id}")]

    monkeypatch.setattr(pipeline, "plan_tmdb", plan_tmdb)
    out = tmp_path / "out"
    assert run(["preview", "--tmdb", "movie:603", "--out", str(out)]) == 0
    assert [p.name for p in out.iterdir()] == ["movie-603-poster-example.jpg"]
    assert run(["preview", "--tmdb", "movie:603", "--tmdb", "movie:404", "--out", str(out)]) == 1
    assert "movie:404: TMDB has no movie 404" in capsys.readouterr().err


def test_preview_of_a_title_renders_without_maintainerr(
    run: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    keys: list[str] = []

    def plan_preview(ctx: Any, key: str, episodes: int | None) -> list[pipeline.Plan]:
        keys.append(key)
        return [plan(key)]

    def unavailable(self: Any) -> Any:
        raise http.RequestError("ConnectionError", "http://maintainerr.example:6246/api/collections")

    monkeypatch.setattr(pipeline, "plan_preview", plan_preview)
    monkeypatch.setattr(Maintainerr, "action_days", unavailable)
    assert run(["preview", "The", "Office", "--season", "2", "--out", str(tmp_path / "out")]) == 0
    assert keys == ["5648"]
    assert "Maintainerr unavailable" in capsys.readouterr().out


def test_preview_of_a_title_reads_the_saved_state_without_changing_it(
    run: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with closing(Store(tmp_path / "state.db")) as store:
        store.set_custom("5646", str(tmp_path / "custom" / "5646-abc.jpg"), "command")
        store.set_meta("leaving_days", '{"5646": "2026-12-01"}')
        store.put_choice("tv:2316:posters", {"path": "/saved.jpg"})
    seen: list[Any] = []

    def plan_preview(ctx: Any, key: str, episodes: int | None) -> list[pipeline.Plan]:
        ctx.sources.choices.put_choice("tv:2316:posters", {"path": "/new.jpg"})
        seen.extend(
            [ctx.sources.overrides(key), ctx.settings.action_days, ctx.sources.choices.get_choice("tv:2316:posters")]
        )
        return [plan(key)]

    def unavailable(self: Any) -> Any:
        raise http.RequestError("ConnectionError", "http://maintainerr.example:6246/api/collections")

    monkeypatch.setattr(pipeline, "plan_preview", plan_preview)
    monkeypatch.setattr(Maintainerr, "action_days", unavailable)
    assert run(["preview", "5646", "--out", str(tmp_path / "out")]) == 0
    override, days, choice = seen
    assert override.custom == str(tmp_path / "custom" / "5646-abc.jpg")
    assert days == {"5646": date(2026, 12, 1)}
    assert choice == {"path": "/new.jpg"}
    with closing(Store(tmp_path / "state.db")) as store:
        assert store.get_choice("tv:2316:posters") == {"path": "/saved.jpg"}


def test_preview_renders_without_saved_choices_from_a_newer_release(
    run: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    with closing(sqlite3.connect(tmp_path / "state.db")) as db:
        db.execute("PRAGMA user_version=999")
    monkeypatch.setattr(pipeline, "plan_preview", lambda ctx, key, episodes: [plan(key)])
    assert run(["preview", "5646", "--out", str(tmp_path / "out")]) == 0
    assert "saved choices skipped" in capsys.readouterr().out
    with closing(sqlite3.connect(tmp_path / "state.db")) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 999


def test_preview_reads_saved_choices_from_a_folder_it_cannot_write(
    run: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with closing(Store(tmp_path / "state.db")) as store:
        store.set_custom("5646", str(tmp_path / "custom" / "5646-abc.jpg"), "command")
    seen: list[Any] = []

    def plan_preview(ctx: Any, key: str, episodes: int | None) -> list[pipeline.Plan]:
        seen.append(ctx.sources.overrides(key))
        return [plan(key)]

    monkeypatch.setattr(pipeline, "plan_preview", plan_preview)
    before = sorted(p.name for p in tmp_path.iterdir())
    tmp_path.chmod(0o555)
    try:
        assert run(["preview", "5646", "--out", str(tmp_path.parent / f"{tmp_path.name}-out")]) == 0
    finally:
        tmp_path.chmod(0o755)
    assert seen[0].custom == str(tmp_path / "custom" / "5646-abc.jpg")
    assert sorted(p.name for p in tmp_path.iterdir()) == before


def test_preview_skips_the_saved_state_of_another_server(
    run: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with closing(Store(tmp_path / "state.db")) as store:
        store.set_custom("5646", str(tmp_path / "custom" / "5646-abc.jpg"), "command")
        store.set_meta("server", "another-server")
    seen: list[Any] = []

    def plan_preview(ctx: Any, key: str, episodes: int | None) -> list[pipeline.Plan]:
        seen.append(ctx.sources.overrides(key))
        return [plan(key)]

    monkeypatch.setattr(pipeline, "plan_preview", plan_preview)
    monkeypatch.setattr(Maintainerr, "action_days", lambda self: {})
    assert run(["preview", "5646", "--out", str(tmp_path / "out")]) == 0
    assert seen == [None]


def test_preview_of_an_unknown_title_renders_nothing(run: Any, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(["preview", "zzyzx"]) == 1
    assert "zzyzx" in capsys.readouterr().err


def test_preview_reports_an_image_that_cannot_be_read(
    run: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def gone(*args: Any) -> list[pipeline.Plan]:
        raise FileNotFoundError("No such file or directory: '/data/custom/5646-0123456789ab.jpg'")

    monkeypatch.setattr(pipeline, "plan_preview", gone)
    assert run(["preview", "5646", "--out", str(tmp_path / "out")]) == 1
    assert "5646: No such file" in capsys.readouterr().err


def test_live_tv_preview_needs_plex_or_jellyfin(
    run: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "Plex", Plex)
    for name in ("PLEX_URL", "PLEX_TOKEN"):
        monkeypatch.delenv(name)
    monkeypatch.setenv("EMBY_URL", "http://emby.example:8096")
    monkeypatch.setenv("EMBY_API_KEY", "example")
    assert run(["preview", "--live-tv"]) == 2
    assert "not Emby" in capsys.readouterr().err
    monkeypatch.delenv("EMBY_URL")
    assert run(["preview", "--live-tv"]) == 2


def test_live_tv_is_left_out_on_emby(caplog: pytest.LogCaptureFixture) -> None:
    cfg = SimpleNamespace(live_tv=True)
    server = Emby("http://emby.example:8096", "example")
    assert cli._live_tv(cfg, server, None, None) is None  # type: ignore[arg-type]
    assert "Plex and Jellyfin only" in caplog.text
    assert cli._live_tv(SimpleNamespace(live_tv=False), server, None, None) is None  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "case",
    [
        (Restored(restored=3), 0, "out", "Gave 3 images back to Plex."),
        (Restored(restored=2, kept=1), 0, "out", "Left 1 images that were changed by hand."),
        (Restored(restored=1, failed=2), 1, "err", "2 images could not be restored."),
    ],
)
def test_restore_reports_what_it_did(
    run: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], case: tuple[Restored, int, str, str]
) -> None:
    counts, code, stream, text = case
    monkeypatch.setattr(FakeWorker, "restored", counts)
    assert run(["restore", "--all"]) == code
    assert text in getattr(capsys.readouterr(), stream)


def test_a_refused_test_alert_fails(
    run: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("NOTIFY_URLS", "json://alerts.example/hook")
    monkeypatch.setattr(Notifier, "send", lambda self, *args, **kwargs: False)
    assert run(["test-alert"]) == 1
    assert "did not accept" in capsys.readouterr().err
    monkeypatch.setattr(Notifier, "send", lambda self, *args, **kwargs: True)
    assert run(["test-alert"]) == 0


def test_art_set_from_a_missing_file_changes_nothing(
    run: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(["art", "set", "5646", "--file", str(tmp_path / "missing.jpg")]) == 1
    assert FakeWorker.calls == []
    assert "no such file" in capsys.readouterr().err


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file")
def test_art_set_from_an_unreadable_file_reports_it(
    run: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    locked = tmp_path / "locked.jpg"
    locked.write_bytes(b"not read")
    locked.chmod(0)
    try:
        assert run(["art", "set", "5646", "--file", str(locked)]) == 1
    finally:
        locked.chmod(0o600)
    assert FakeWorker.calls == []
    assert "Permission denied" in capsys.readouterr().err


def test_why_explains_or_reports_what_it_could_not_read(
    run: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(why, "report", lambda ctx, item, store: "result")
    monkeypatch.setattr(why, "lines", lambda label, result: [f"{label}: {result}"])
    assert run(["why", "Dune", "2021"]) == 0
    assert capsys.readouterr().out.strip() == "Dune (2021, movie): result"

    def gone(*args: Any) -> None:
        raise FileNotFoundError("No such file or directory: '/data/custom/8120-0123456789ab.jpg'")

    monkeypatch.setattr(why, "report", gone)
    assert run(["why", "8120"]) == 1
    assert "Dune (2021, movie): No such file" in capsys.readouterr().err
    assert run(["why", "Dune"]) == 1
    assert run(["why", "zzyzx"]) == 1
