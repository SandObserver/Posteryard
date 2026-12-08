import http.client
import io
import json
import logging
import os
import signal
import socket
import sqlite3
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import date, datetime
from datetime import time as dt_time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from posteryard import config, ocr, service_collections
from posteryard import http as posteryard_http
from posteryard.notify import Notifier
from posteryard.server import Item
from posteryard.service import (
    MAX_AHEAD,
    NEW_REASONS,
    OCR_STOP_SECONDS,
    STOP_SECONDS,
    WORKER_RESTART,
    Service,
    WebhookServer,
    daily_due,
    other_server,
    parse_webhook,
    related_keys,
)
from posteryard.store import Store
from posteryard.worker import Outcome
from tests import fakes
from tests.fakes import Alerts, FakeServer, LocalHttpServer, open_idle


def test_multipart_webhook_payload() -> None:
    payload = {"event": "library.new", "Metadata": {"ratingKey": "7", "type": "episode"}}
    boundary = "XyZ"
    body = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="payload"\r\nContent-Type: application/json\r\n\r\n'
        f"{json.dumps(payload)}\r\n--{boundary}--\r\n"
    ).encode()
    assert parse_webhook(f"multipart/form-data; boundary={boundary}", body) == payload


def plex_part(boundary: str, name: str, headers: str, content: bytes) -> bytes:
    disposition = f'Content-Disposition: form-data; name="{name}"' + (
        '; filename="image.jpg"' if name == "thumb" else ""
    )
    return f"--{boundary}\r\n{disposition}\r\n{headers}\r\n\r\n".encode() + content + b"\r\n"


@pytest.mark.parametrize("thumb_first", [False, True])
def test_a_plex_webhook_with_a_thumb_image_reads_the_payload(thumb_first: bool) -> None:
    payload = {"event": "library.new", "Metadata": {"ratingKey": "7", "type": "movie"}}
    picture = io.BytesIO()
    Image.new("RGB", (60, 90), (200, 30, 30)).save(picture, "JPEG")
    boundary = "------------------------9c8d0b0ae0d4c1f2"
    parts = [
        plex_part(boundary, "payload", "Content-Type: application/json", json.dumps(payload).encode()),
        plex_part(boundary, "thumb", "Content-Type: image/jpeg", picture.getvalue()),
    ]
    body = b"".join(parts[::-1] if thumb_first else parts) + f"--{boundary}--\r\n".encode()
    assert parse_webhook(f"multipart/form-data; boundary={boundary}", body) == payload


def test_a_multipart_webhook_without_a_payload_is_ignored() -> None:
    boundary = "XyZ"
    body = plex_part(boundary, "thumb", "Content-Type: image/jpeg", b"\xff\xd8\xff") + f"--{boundary}--\r\n".encode()
    assert parse_webhook(f"multipart/form-data; boundary={boundary}", body) is None


def test_emby_multipart_webhook_payload() -> None:
    payload = {"Event": "library.new", "Item": {"Id": "245", "Type": "Episode", "SeriesId": "13", "SeasonId": "14"}}
    boundary = "4ce19780-c225-48f2-aa29-129d10f8fa16"
    body = (
        f"--{boundary}\r\nContent-Type: application/json; charset=utf-8\r\n"
        f"Content-Disposition: form-data; name=data\r\n\r\n{json.dumps(payload)}\r\n--{boundary}--\r\n"
    ).encode()
    assert parse_webhook(f'multipart/form-data; boundary="{boundary}"', body) == payload


def test_json_webhook_and_garbage() -> None:
    assert parse_webhook("application/json", b'{"event": "media.play"}') == {"event": "media.play"}
    assert parse_webhook("text/plain", b"hello") is None


def test_a_webhook_body_that_is_not_an_object_is_refused() -> None:
    assert parse_webhook("application/json", b"[1, 2]") is None
    assert parse_webhook("application/json", b'"text"') is None
    with pytest.raises(ValueError):
        parse_webhook("application/json", b"\xff\xfe")
    with pytest.raises(ValueError, match="nested"):
        parse_webhook("application/json", b"[" * 100_000 + b"]" * 100_000)


def test_an_episode_brings_its_season_and_show() -> None:
    assert related_keys({"ratingKey": 7, "parentRatingKey": 6, "grandparentRatingKey": 5}) == ["7", "6", "5"]
    assert related_keys({"ratingKey": "9"}) == ["9"]
    assert related_keys("x") == []
    assert related_keys({"ratingKey": "../../x", "parentRatingKey": "6", "grandparentRatingKey": "5a"}) == ["6"]


class SweepPlex(FakeServer):
    def __init__(self) -> None:
        self.ignored: list[Item] = []

    def sections(self) -> list[Item]:
        return [{"key": "3", "title": "Movies", "type": "movie"}]

    def section_items(self, section_key: str, kind: str, *, label: str | None = None) -> list[Item]:
        if label == "posteryard-next":
            return [{"ratingKey": "9"}]
        if label == "posteryard-ignore":
            return self.ignored
        if label is not None:
            return []
        return [{"ratingKey": "1"}, {"ratingKey": "2"}]


def queued(service: Service) -> list[str]:
    with service._lock:
        entries = sorted(service.queue.queue)
        return [key for priority, _, key, _ in entries if service._queued.get(key) == priority]


def make_service(tmp_path: Path, plex: SweepPlex | None = None) -> Service:
    cfg = config.load({"TMDB_API_KEY": "example", "DATA_DIR": str(tmp_path)})
    return start(cfg, plex or SweepPlex())


def start(
    cfg: config.Config, server: FakeServer, store: Store | None = None, notifier: Notifier | None = None
) -> Service:
    store = store or Store(cfg.state_path)
    return Service(cfg, server, store, fakes.worker(cfg, server, store, notifier))


def test_a_full_pass_stays_pending_until_the_queue_drains(tmp_path: Path) -> None:
    service = make_service(tmp_path)
    service.full("daily")
    assert service.store.meta("full_pending") == "1"
    service.idle()
    assert service.store.meta("full_pending") == "1"
    while queued(service):
        service.take(0)
    service.idle()
    assert service.store.meta("full_pending") == "0"


def test_a_restart_resumes_an_unfinished_full_pass(tmp_path: Path) -> None:
    make_service(tmp_path).full("daily")
    restarted = make_service(tmp_path)
    restarted.resume()
    assert len(queued(restarted)) == 2
    finished = make_service(tmp_path)
    finished.store.set_meta("full_pending", "0")
    finished.resume()
    assert queued(finished) == []


def test_only_rating_keys_limits_what_is_queued(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = config.load({"TMDB_API_KEY": "example", "DATA_DIR": str(tmp_path), "ONLY_RATING_KEYS": "2"})
    service = start(cfg, SweepPlex())
    monkeypatch.setattr(service.worker, "leaving_days", dict)
    service.full("daily")
    assert queued(service) == ["2"]
    while queued(service):
        service.take(0)
    service.sweep()
    assert queued(service) == []


def test_only_rating_keys_limits_leaving_retried_and_unignored_titles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = config.load({"TMDB_API_KEY": "example", "DATA_DIR": str(tmp_path), "ONLY_RATING_KEYS": "2"})
    service = start(cfg, SweepPlex())
    monkeypatch.setattr(service.worker, "leaving_days", lambda: {"2": date(2026, 11, 1), "7": date(2026, 11, 1)})
    service.store.set_meta("ignored_keys", '["8"]')
    service.store.failed("9", "poster", "Nine", "boom")
    service.store.failed("2", "poster", "Two", "boom")
    service.sweep(lookback=0)
    assert "7" not in queued(service) and "8" not in queued(service)
    assert "2" in queued(service)


def test_a_season_released_from_ignore_is_queued_when_only_rating_keys_names_its_show(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = config.load({"TMDB_API_KEY": "example", "DATA_DIR": str(tmp_path), "ONLY_RATING_KEYS": "10"})
    service = start(cfg, SweepPlex())
    monkeypatch.setattr(service.worker, "leaving_days", dict)
    service.store.set_meta("ignored_keys", '["11", "12"]')
    service.store.uploaded("11", "poster", "Example Show · Season 1", "abc", "upload-1")
    service.sweep(lookback=0)
    assert "11" in queued(service) and "12" not in queued(service)
    assert service.store.get("11", "poster") is None


def test_the_sweep_queues_labelled_items(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service = make_service(tmp_path)
    monkeypatch.setattr(service.worker, "leaving_days", dict)
    service.sweep()
    assert queued(service) == ["9"]


def test_a_label_is_queued_when_it_is_added_or_removed_and_after_a_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plex = SweepPlex()
    service = make_service(tmp_path, plex)
    monkeypatch.setattr(service.worker, "leaving_days", dict)

    def swept(target: Service) -> list[str]:
        target.sweep()
        keys = queued(target)
        while queued(target):
            target.take(0)
        return keys

    assert swept(service) == ["9"]
    assert swept(service) == []
    with monkeypatch.context() as patch:
        patch.setattr(
            plex,
            "section_items",
            lambda *_a, **f: [] if f.get("label") else SweepPlex.section_items(plex, "3", "movie", **f),
        )
        service.store.uploaded("9", "poster", "Example", "fp", "upload-1")
        assert swept(service) == ["9"]
    assert swept(service) == ["9"]
    restarted = make_service(tmp_path, plex)
    monkeypatch.setattr(restarted.worker, "leaving_days", dict)
    assert swept(restarted) == ["9"]


def test_the_sweep_queues_leaving_items_that_changed_and_all_of_them_once_a_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = make_service(tmp_path)
    clock = [datetime(2026, 10, 30, 23, 59)]
    monkeypatch.setattr(service, "now", lambda: clock[0])
    days = {"20": date(2026, 11, 1), "21": date(2026, 11, 2)}
    monkeypatch.setattr(service.worker, "leaving_days", lambda: dict(days))

    def swept() -> list[str]:
        service.sweep()
        keys = [key for key in queued(service) if key != "9"]
        while queued(service):
            service.take(0)
        return keys

    assert swept() == ["20", "21"]
    assert swept() == []
    days.pop("20")
    days["21"], days["22"] = date(2026, 11, 3), date(2026, 11, 4)
    assert swept() == ["20", "21", "22"]
    clock[0] = datetime(2026, 10, 31, 0, 1)
    assert swept() == ["21", "22"]


class ShowPlex(SweepPlex):
    def item(self, rating_key: str) -> Item | None:
        return {"ratingKey": rating_key, "type": "movie" if rating_key == "22" else "show"}

    def children(self, rating_key: str) -> list[Item]:
        if rating_key == "22":
            raise posteryard_http.HttpError(400, "http://plex.example:32400/library/metadata/22/children")
        if rating_key == "20":
            return [{"ratingKey": "201", "type": "season"}, {"ratingKey": "202", "type": "season"}]
        if rating_key == "21":
            raise posteryard_http.HttpError(404, "http://plex.example:32400/library/metadata/21/children")
        return [{"ratingKey": f"{rating_key}1", "type": "episode"}]


def test_the_sweep_queues_the_seasons_of_a_leaving_show(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    service = make_service(tmp_path, ShowPlex())
    leaving = {"20": date(2026, 11, 1), "21": date(2026, 11, 1), "22": date(2026, 11, 1)}
    monkeypatch.setattr(service.worker, "leaving_days", lambda: leaving)
    service.sweep()
    assert [key for key in queued(service) if key != "9"] == ["20", "21", "22", "201", "202"]
    assert "not readable" not in caplog.text


class ClockPlex(SweepPlex):
    def __init__(self) -> None:
        super().__init__()
        self.now = int(time.time()) - 3600
        self.changes: dict[str, int] = {"1": self.now - 7200}

    def newest_added(
        self, section_key: str, kind: str, *, show: str | None = None, season: str | None = None
    ) -> int | None:
        return self.changes["1"]

    def changed_since(self, section_key: str, kind: str, since: int) -> list[Item]:
        return [{"ratingKey": k, "updatedAt": at} for k, at in self.changes.items() if at > since]


def test_the_sweep_follows_the_server_clock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plex = ClockPlex()
    service = make_service(tmp_path, plex)
    monkeypatch.setattr(service.worker, "leaving_days", dict)

    def changed(target: Service) -> list[str]:
        target.sweep()
        keys = [k for k in queued(target) if k != "9"]
        while queued(target):
            target.take(0)
        return keys

    assert changed(service) == []
    plex.changes["2"] = plex.now
    assert changed(service) == ["2"]
    assert changed(service) == []
    plex.changes["2"] = plex.now + 5
    plex.changes["3"] = int(time.time()) + 2 * MAX_AHEAD
    assert changed(service) == ["2", "3"]
    assert int(service.store.meta("sweep_cursor")) == plex.now + 5
    restarted = make_service(tmp_path, plex)
    monkeypatch.setattr(restarted.worker, "leaving_days", dict)
    assert changed(restarted) == ["2", "3"]


def test_a_cursor_from_an_older_release_moves_to_the_server_clock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plex = ClockPlex()
    service = make_service(tmp_path, plex)
    monkeypatch.setattr(service.worker, "leaving_days", dict)
    service.store.set_meta("sweep_cursor", str(int(time.time())))
    plex.changes["2"] = plex.now
    service.sweep()
    assert "2" in queued(service)
    assert service.store.meta("sweep_clock") == "server"


class GarbledPlex(ShowPlex):
    def item(self, rating_key: str) -> Item | None:
        if rating_key == "23":
            raise ValueError("invalid literal for int() with base 10: '2020a'")
        return super().item(rating_key)


def test_a_garbled_leaving_title_does_not_stop_the_sweep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    service = make_service(tmp_path, GarbledPlex())
    leaving = {"20": date(2026, 11, 1), "23": date(2026, 11, 1)}
    monkeypatch.setattr(service.worker, "leaving_days", lambda: leaving)
    service.sweep()
    assert [key for key in queued(service) if key != "9"] == ["20", "23", "201", "202"]
    assert service.store.meta("sweep_cursor") is not None
    assert [r.__dict__.get("reason") for r in caplog.records] == ["invalid literal for int() with base 10: '2020a'"]


def test_an_item_that_loses_the_ignore_label_is_queued(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plex = SweepPlex()
    service = make_service(tmp_path, plex)
    monkeypatch.setattr(service.worker, "leaving_days", dict)
    plex.ignored = [{"ratingKey": "5"}]
    service.sweep()
    assert "5" not in queued(service)
    service.store.uploaded("5", "poster", "Example", "fp", "old-upload")
    plex.ignored = []
    service.sweep()
    assert "5" in queued(service)
    assert service.store.get("5", "poster") is None


class BrokenPlex(SweepPlex):
    def sections(self) -> list[Item]:
        raise AttributeError("unexpected answer")


class UnreachablePlex(SweepPlex):
    def __init__(self) -> None:
        super().__init__()
        self.calls = 0

    def sections(self) -> list[Item]:
        self.calls += 1
        raise posteryard_http.RequestError("ConnectionError", "http://plex.example:32400/library/sections")


def test_a_failed_scheduled_run_waits_before_trying_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("posteryard.service.TICK", 0.01)
    plex = UnreachablePlex()
    service = make_service(tmp_path, plex)
    thread = threading.Thread(target=service._schedule, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5
    while not plex.calls and time.monotonic() < deadline:
        time.sleep(0.01)
    time.sleep(0.3)
    service.stop()
    thread.join(timeout=5)
    assert plex.calls == 1


class SlowPlex(SweepPlex):
    def __init__(self, url: str) -> None:
        super().__init__()
        self.url = url
        self.asked = threading.Event()
        self.release = threading.Event()

    def changed_since(self, section_key: str, kind: str, since: int) -> list[Item]:
        posteryard_http.request("GET", f"{self.url}/library/sections/{section_key}/all")
        self.asked.set()
        self.release.wait(30)
        return []


def test_idle_connections_close_while_a_sweep_step_is_slow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("posteryard.service.TICK", 0.01)
    plex = LocalHttpServer()
    plex.answers = [(200, {}, b"{}")]
    slow = SlowPlex(plex.url)
    service = make_service(tmp_path, slow)
    schedule = threading.Thread(target=service._schedule, daemon=True)
    stub = type("S", (), {"shutdown": lambda self: None})()
    watch = threading.Thread(target=service._watch, args=(stub,), daemon=True)
    schedule.start()
    watch.start()
    try:
        assert slow.asked.wait(5)
        deadline = time.monotonic() + 2
        while open_idle() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert open_idle() == 0
    finally:
        slow.release.set()
        service.stop()
        schedule.join(timeout=5)
        watch.join(timeout=5)
        plex.close()


def test_the_schedule_survives_an_unexpected_error(tmp_path: Path) -> None:
    service = make_service(tmp_path, BrokenPlex())
    alerts = Alerts()
    service.worker.notifier = alerts
    thread = threading.Thread(target=service._schedule, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5
    while not alerts.messages and time.monotonic() < deadline:
        time.sleep(0.05)
    assert thread.is_alive()
    assert alerts.messages and "unexpected answer" in alerts.messages[0]
    service._stop.set()
    thread.join(timeout=5)


def test_a_dead_thread_is_unhealthy(tmp_path: Path) -> None:
    service = make_service(tmp_path)
    assert service.healthy()
    dead = threading.Thread(target=lambda: None)
    dead.start()
    dead.join()
    service.threads = [dead]
    assert not service.healthy()


def test_no_matching_library_stops_the_pass_and_keeps_records(tmp_path: Path) -> None:
    store = Store(tmp_path / "state.db")
    store.manual("1", "poster", "Example")
    cfg = config.load({"TMDB_API_KEY": "example", "DATA_DIR": str(tmp_path), "PLEX_LIBRARIES": "Movie"})
    service = start(cfg, SweepPlex(), store)
    with pytest.raises(LookupError, match="Movie"):
        service.full("daily")
    assert store.get("1", "poster") is not None
    assert queued(service) == []


def test_no_matching_library_names_the_server_libraries(tmp_path: Path) -> None:
    cfg = config.load({"TMDB_API_KEY": "example", "DATA_DIR": str(tmp_path), "LIBRARIES": "Films"})
    with pytest.raises(LookupError) as found:
        start(cfg, SweepPlex()).connect()
    assert str(found.value) == (
        "Plex has no movie or TV library named Films. Its movie and TV libraries are Movies. "
        "Set LIBRARIES=Movies to manage every movie and TV library"
    )
    empty = SweepPlex()
    empty.sections = lambda: []  # type: ignore[method-assign]
    with pytest.raises(LookupError, match=r"^Plex has no movie or TV library$"):
        start(cfg, empty).connect()


def test_a_full_pass_rechecks_unlisted_items_instead_of_forgetting_them(tmp_path: Path) -> None:
    service = make_service(tmp_path)
    service.store.manual("5", "poster", "Example")
    service.full("daily")
    assert sorted(queued(service)) == ["1", "2", "5"]
    assert service.store.get("5", "poster") is not None


def test_a_full_pass_keeps_the_items_of_a_show_together(tmp_path: Path) -> None:
    class Shows(SweepPlex):
        def sections(self) -> list[Item]:
            return [{"key": "3", "title": "TV Shows", "type": "show"}]

        def section_items(self, section_key: str, kind: str, *, label: str | None = None) -> list[Item]:
            if label is not None:
                return []
            listing: dict[str, list[Item]] = {
                "show": [{"ratingKey": "b", "type": "show"}, {"ratingKey": "e", "type": "show"}],
                "season": [
                    {"ratingKey": "a", "type": "season", "parentRatingKey": "e"},
                    {"ratingKey": "c", "type": "season", "parentRatingKey": "b"},
                ],
                "episode": [
                    {"ratingKey": "0", "type": "episode", "parentRatingKey": "a", "grandparentRatingKey": "e"},
                    {"ratingKey": "d", "type": "episode", "parentRatingKey": "c", "grandparentRatingKey": "b"},
                    {"ratingKey": "1", "type": "episode", "parentRatingKey": "c", "grandparentRatingKey": "b"},
                ],
            }
            return listing[kind]

    service = make_service(tmp_path, Shows())
    service.full("daily")
    assert queued(service) == ["b", "c", "1", "d", "e", "0", "a"]


@pytest.mark.slow
@pytest.mark.parametrize(("outcome", "expected"), [(Outcome.UNCHANGED, 2), (Outcome.UPLOADED, 7)])
def test_memory_is_released_after_a_drawn_item_or_every_few_items(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: Outcome, expected: int
) -> None:
    service = make_service(tmp_path)
    service.server_checked.set()
    done: list[str] = []
    released: list[int] = []

    def process(rating_key: str, *, force: bool = False) -> Outcome:
        done.append(rating_key)
        return outcome

    def release() -> None:
        released.append(len(done))

    monkeypatch.setattr("posteryard.service.RELEASE_EVERY", 3)
    monkeypatch.setattr("posteryard.service.memory.release", release)
    monkeypatch.setattr(service.worker, "process", process)
    monkeypatch.setattr(service.worker, "rest", lambda: None)
    service.enqueue([str(n) for n in range(7)], "test")
    thread = threading.Thread(target=service._work, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5
    while len(done) < 7 and time.monotonic() < deadline:
        time.sleep(0.01)
    time.sleep(0.05)
    service._stop.set()
    thread.join(timeout=5)
    assert len(released) == expected


@pytest.mark.slow
def test_the_webhook_server_limits_slow_connections(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("posteryard.service.MAX_CONNECTIONS", 2)
    monkeypatch.setattr("posteryard.service.REQUEST_SECONDS", 3)
    cfg = config.load({"TMDB_API_KEY": "example", "DATA_DIR": str(tmp_path), "WEBHOOK_SECRET": "example-secret"})
    server = WebhookServer(("127.0.0.1", 0), start(cfg, SweepPlex()).handler())
    threading.Thread(target=server.serve_forever, daemon=True).start()
    address = ("127.0.0.1", int(server.server_address[1]))
    slow = [socket.create_connection(address, timeout=5) for _ in range(2)]
    try:
        for connection in slow:
            connection.sendall(b"GET /healthz HTTP/1.1\r\n")
        time.sleep(0.1)
        with socket.create_connection(address, timeout=5) as refused:
            assert refused.recv(1) == b""
        for connection in slow:
            connection.setblocking(False)
            with pytest.raises(BlockingIOError):
                connection.recv(1)
            connection.settimeout(5)
        for connection in slow:
            assert connection.recv(1) == b""
        for _ in range(50):
            healthz = http.client.HTTPConnection(*address, timeout=5)
            try:
                healthz.request("GET", "/healthz")
                assert healthz.getresponse().status in (200, 503)
                break
            except ConnectionError:
                time.sleep(0.05)
            finally:
                healthz.close()
        else:
            pytest.fail("the server never freed its connection slots")
    finally:
        for connection in slow:
            connection.close()
        server.shutdown()
        server.server_close()


def test_the_webhook_server_answers_malformed_requests(tmp_path: Path) -> None:
    cfg = config.load({"TMDB_API_KEY": "example", "DATA_DIR": str(tmp_path), "WEBHOOK_SECRET": "example-secret"})
    service = start(cfg, SweepPlex())
    server = ThreadingHTTPServer(("127.0.0.1", 0), service.handler())
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]

    def post(path: str, body: bytes, headers: dict[str, str]) -> int:
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        connection.request("POST", path, body, headers)
        status = connection.getresponse().status
        connection.close()
        return status

    json_type = {"Content-Type": "application/json"}
    good = b'{"event": "library.new", "Metadata": {"ratingKey": "7"}}'
    try:
        assert post("/webhook/wrong", good, json_type) == 404
        assert post("/webhook/example-secret", b"[1]", json_type) == 200
        assert post("/webhook/example-secret", b"{", json_type) == 400
        assert post("/webhook/example-secret", b'{"event": "library.new", "Metadata": "x"}', json_type) == 200
        assert post("/webhook/example-secret", good, {**json_type, "Content-Length": "abc"}) == 413
        assert post("/webhook/example-secret", good, json_type) == 200
        bad_key = b'{"event": "library.new", "Metadata": {"ratingKey": "../../x"}}'
        assert post("/webhook/example-secret", bad_key, json_type) == 200
        assert queued(service) == ["7"]
        emby = b'{"Event": "library.new", "Item": {"Id": "245", "Type": "Episode"}}'
        assert post("/webhook/example-secret", emby, {"Content-Type": "application/json; charset=utf-8"}) == 200
        assert post("/webhook/example-secret", b'{"Event": "library.new", "Item": "x"}', json_type) == 200
        assert queued(service) == ["7", "245"]
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        connection.request("HEAD", "/healthz")
        assert connection.getresponse().status == 200
        connection.close()
    finally:
        server.shutdown()
        server.server_close()


def test_the_webhook_is_off_without_a_secret(tmp_path: Path) -> None:
    service = make_service(tmp_path)
    server = ThreadingHTTPServer(("127.0.0.1", 0), service.handler())
    threading.Thread(target=server.serve_forever, daemon=True).start()
    good = b'{"event": "library.new", "Metadata": {"ratingKey": "7"}}'
    try:
        for path in ("/webhook/", "/webhook", "/webhook/x"):
            connection = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
            connection.request("POST", path, good, {"Content-Type": "application/json"})
            assert connection.getresponse().status == 404
            connection.close()
        assert queued(service) == []
    finally:
        server.shutdown()
        server.server_close()


def test_status_explains_health(tmp_path: Path) -> None:
    service = make_service(tmp_path)
    status = service.status()
    assert status["ok"] is True
    assert set(status["checks"]) == {"threads_running", "worker_responsive", "sweep_recent"}
    service.last_sweep_ok -= 10_000
    status = service.status()
    assert status["ok"] is False and status["checks"]["sweep_recent"] is False


def test_heartbeat_is_called_only_while_healthy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    class Receiver(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            calls.append(self.path)
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            pass

    receiver = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
    threading.Thread(target=receiver.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{receiver.server_address[1]}/api/push/example?status=up"
    cfg = config.load({"TMDB_API_KEY": "example", "DATA_DIR": str(tmp_path), "HEARTBEAT_URL": url})
    service = start(cfg, SweepPlex())
    try:
        service.heartbeat()
        service.heartbeat()
        assert calls == ["/api/push/example?status=up"]
        monkeypatch.setattr(service, "_last_heartbeat", float("-inf"))
        service.last_sweep_ok -= 10_000
        service.heartbeat()
        assert len(calls) == 1
    finally:
        receiver.shutdown()
        receiver.server_close()


def test_an_unexpected_heartbeat_error_leaves_the_schedule_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(*args: Any, **kwargs: Any) -> bytes:
        raise ValueError("Port could not be cast to integer value")

    cfg = config.load({"TMDB_API_KEY": "example", "DATA_DIR": str(tmp_path), "HEARTBEAT_URL": "http://kuma.example/x"})
    service = start(cfg, SweepPlex())
    monkeypatch.setattr(posteryard_http, "request", broken)
    service.heartbeat()
    assert "HEARTBEAT_URL not reachable" in caplog.text


def test_an_unreadable_health_state_skips_the_heartbeat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    cfg = config.load({"TMDB_API_KEY": "example", "DATA_DIR": str(tmp_path), "HEARTBEAT_URL": "http://kuma.example/x"})
    service = start(cfg, SweepPlex())

    def locked(*args: Any) -> str:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(service.store, "meta", locked)
    service.heartbeat()
    assert "heartbeat not sent, health not readable" in caplog.text


def test_a_bad_heartbeat_url_is_rejected() -> None:
    with pytest.raises(config.ConfigError, match="HEARTBEAT_URL"):
        config.load({"TMDB_API_KEY": "example", "HEARTBEAT_URL": "kuma.example/api/push/x"})


def test_the_watchdog_stops_the_server_when_a_thread_dies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("posteryard.service.TICK", 0.01)
    service = make_service(tmp_path)
    alerts = Alerts()
    service.worker.notifier = alerts
    dead = threading.Thread(target=lambda: None, name="worker")
    dead.start()
    dead.join()
    service.threads = [dead]
    stopped: list[bool] = []
    service._watch(type("S", (), {"shutdown": lambda self: stopped.append(True)})())
    assert stopped == [True]
    assert service.exit_code == 1
    assert alerts.messages and "worker" in alerts.messages[0]


def test_the_watchdog_stops_even_when_the_alert_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("posteryard.service.TICK", 0.01)
    service = make_service(tmp_path)

    class Failing(Alerts):
        def alert(self, subject: str, message: str) -> None:
            raise RuntimeError("alert failed")

    service.worker.notifier = Failing()
    service.worker_beat = time.monotonic() - WORKER_RESTART - 1
    stopped: list[bool] = []
    with pytest.raises(RuntimeError):
        service._watch(type("S", (), {"shutdown": lambda self: stopped.append(True)})())
    assert stopped == [True]
    assert service.exit_code == 1
    assert service._stop.is_set()


class LabelPlex(SweepPlex):
    def __init__(self) -> None:
        super().__init__()
        self.custom: list[Item] = [{"ratingKey": "9"}]
        self.ignored = [{"ratingKey": "8"}]

    def section_items(self, section_key: str, kind: str, *, label: str | None = None) -> list[Any]:
        if label == "posteryard-custom":
            return self.custom
        if label == "posteryard-next":
            return []
        return SweepPlex.section_items(self, section_key, kind, label=label)


def test_removed_labels_are_queued_after_a_restart(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plex = LabelPlex()
    service = make_service(tmp_path, plex)
    monkeypatch.setattr(service.worker, "leaving_days", dict)
    service.sweep()
    while queued(service):
        service._processed(service.take(0)[0])
    plex.custom, plex.ignored = [], []
    service.sweep()
    assert {"9", "8"} <= set(queued(service))
    restarted = make_service(tmp_path, plex)
    restarted.resume()
    assert {"9", "8"} <= set(queued(restarted))
    for key in ("9", "8"):
        restarted._processed(key)
    assert make_service(tmp_path, plex)._pending == set()


def test_a_failed_pending_save_does_not_stop_the_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    plex = LabelPlex()
    service = make_service(tmp_path, plex)
    monkeypatch.setattr(service.worker, "leaving_days", dict)
    service.sweep()
    key = sorted(service._pending)[0]

    def full(key: str, value: str) -> None:
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(service.store, "set_meta", full)
    service._processed(key)
    assert key not in service._pending
    assert "pending titles not saved" in caplog.text


def test_the_watchdog_sends_the_heartbeat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("posteryard.service.TICK", 0.01)
    service = make_service(tmp_path)
    beats: list[bool] = []

    def beat() -> None:
        beats.append(True)
        service.stop()

    monkeypatch.setattr(service, "heartbeat", beat)
    threading.Timer(2, service.stop).start()
    service._watch(type("S", (), {"shutdown": lambda self: None})())
    assert beats == [True]


def test_the_watchdog_restarts_when_the_worker_is_stuck(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("posteryard.service.TICK", 0.01)
    service = make_service(tmp_path)
    alerts = Alerts()
    service.worker.notifier = alerts
    service.worker_beat = time.monotonic() - WORKER_RESTART - 1
    stopped: list[bool] = []
    service._watch(type("S", (), {"shutdown": lambda self: stopped.append(True)})())
    assert stopped == [True]
    assert service.exit_code == 1
    assert alerts.messages and "30 minutes" in alerts.messages[0]


def test_the_worker_loop_processes_each_queued_key_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("posteryard.service.TICK", 0.01)
    service = make_service(tmp_path)
    service.server_checked.set()
    done: list[str] = []

    def process(rating_key: str, *, force: bool = False) -> Outcome:
        done.append(rating_key)
        if rating_key == "2":
            raise RuntimeError("unexpected")
        return Outcome.UPLOADED

    monkeypatch.setattr(service.worker, "process", process)
    monkeypatch.setattr(service.worker, "rest", lambda: None)
    service.enqueue(["1", "2", "1"], "test")
    thread = threading.Thread(target=service._work, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5
    while len(done) < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    service._stop.set()
    thread.join(timeout=5)
    assert done == ["1", "2"]
    assert not thread.is_alive()


@pytest.mark.parametrize("checked", [True, False])
def test_a_stop_wakes_the_idle_worker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, checked: bool) -> None:
    service = make_service(tmp_path)
    if checked:
        service.server_checked.set()
    monkeypatch.setattr(service.worker, "rest", lambda: None)
    thread = threading.Thread(target=service._work, daemon=True)
    thread.start()
    time.sleep(0.1)
    started = time.monotonic()
    service.stop()
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert time.monotonic() - started < 2


def test_a_webhook_item_queues_the_item_and_its_parents(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service = make_service(tmp_path)
    episode: Item = {"ratingKey": "d" * 32, "parentRatingKey": "c" * 32, "grandparentRatingKey": "b" * 32}
    monkeypatch.setattr(service.server, "item", lambda key: episode if key == "d" * 32 else None)
    service.item_added("dddddddd-dddd-dddd-dddd-dddddddddddd")
    assert service.take(0) == ("d" * 32, "added")
    service.queue_with_parents("d" * 32)
    assert queued(service) == ["d" * 32, "c" * 32, "b" * 32]
    service.item_added("../etc")
    service.item_added(None)
    service.item_added("a" * 32)
    service.item_added(245)
    assert queued(service)[-2:] == ["a" * 32, "245"]


def test_a_malformed_webhook_item_answer_still_queues_the_item(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service = make_service(tmp_path)

    def broken(key: str) -> Item:
        raise KeyError("Items")

    monkeypatch.setattr(service.server, "item", broken)
    service.queue_with_parents("e" * 32)
    assert queued(service) == ["e" * 32]


def test_a_webhook_answers_before_the_server_lookup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = config.load({"TMDB_API_KEY": "example", "DATA_DIR": str(tmp_path), "WEBHOOK_SECRET": "example-secret"})
    service = start(cfg, SweepPlex())
    looked_up: list[str] = []
    monkeypatch.setattr(service.server, "item", looked_up.append)
    server = WebhookServer(("127.0.0.1", 0), service.handler())
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        connection = http.client.HTTPConnection("127.0.0.1", int(server.server_address[1]), timeout=5)
        body = b'{"NotificationType": "ItemAdded", "ItemId": "' + b"e" * 32 + b'"}'
        connection.request("POST", "/webhook/example-secret", body, {"Content-Type": "application/json"})
        assert connection.getresponse().status == 200
        connection.close()
    finally:
        server.shutdown()
        server.server_close()
    assert looked_up == []
    assert queued(service) == ["e" * 32]


def test_a_failed_webhook_request_logs_one_line(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    class Broken(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            raise BrokenPipeError

    server = WebhookServer(("127.0.0.1", 0), Broken)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with socket.create_connection(("127.0.0.1", int(server.server_address[1])), timeout=5) as connection:
            connection.sendall(b"GET / HTTP/1.1\r\nHost: example\r\n\r\n")
            assert connection.recv(1) == b""
    finally:
        server.shutdown()
        server.server_close()
    assert [r.getMessage() for r in caplog.records] == ["webhook request failed"]
    assert caplog.records[0].__dict__["reason"] == "BrokenPipeError"
    assert "Exception occurred during processing of request" not in capsys.readouterr().err


def test_webhook_items_go_before_the_full_pass(tmp_path: Path) -> None:
    service = make_service(tmp_path)
    service.enqueue(["1", "2", "3"], "daily")
    service.enqueue(["4"], "changed")
    service.enqueue(["3", "5"], "webhook")
    service.enqueue(["5"], "daily")
    assert queued(service) == ["3", "5", "4", "1", "2"]
    assert [service.take(0) for _ in range(5)] == [
        ("3", "webhook"), ("5", "webhook"), ("4", "changed"), ("1", "daily"), ("2", "daily"),
    ]  # fmt: skip
    assert service.status()["queue"] == 0


def test_jellyfin_posts_json_as_text() -> None:
    body = b'{"NotificationType": "ItemAdded", "ItemId": "e58e4e34025383f58942a3e8447eb6ce", "ItemType": "Episode"}'
    payload = parse_webhook("text/plain; charset=utf-8", body)
    assert payload is not None and payload["ItemId"] == "e58e4e34025383f58942a3e8447eb6ce"


class FakeNotifier(Notifier):
    def __init__(self) -> None:
        super().__init__()
        self.sent: list[str] = []

    def alert(self, subject: str, message: str) -> None:
        self.sent.append(subject)

    def resolve(self, cause: str, message: str) -> None:
        self.sent.append(f"resolved {cause}")


class TwoShowLibraries(SweepPlex):
    def sections(self) -> list[Item]:
        return [{"key": "4", "title": "TV Shows", "type": "show"}, {"key": "5", "title": "Anime", "type": "show"}]


def collections_service(tmp_path: Path, plex: SweepPlex, **env: str) -> tuple[Service, list[str], FakeNotifier]:
    cfg = config.load({"TMDB_API_KEY": "example", "DATA_DIR": str(tmp_path), "SERVICE_COLLECTIONS": "true",
                       "LIBRARIES": "TV Shows,Anime", **env})  # fmt: skip
    notifier = FakeNotifier()
    return start(cfg, plex, notifier=notifier), [], notifier


def test_service_collections_wait_for_dry_run_off_and_a_full_library(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    synced: list[list[str]] = []

    def record(server: object, ctx: object, keys: list[str]) -> list[str]:
        synced.append(keys)
        return []

    monkeypatch.setattr(service_collections, "sync", record)
    service, _, _ = collections_service(tmp_path, TwoShowLibraries())
    service._sync_collections()
    assert synced == []
    service, _, _ = collections_service(tmp_path, TwoShowLibraries(), DRY_RUN="false")
    service._sync_collections()
    assert synced == [["4"], ["5"]]
    service, _, _ = collections_service(tmp_path, TwoShowLibraries(), DRY_RUN="false", ONLY_RATING_KEYS="1")
    service._sync_collections()
    assert synced == [["4"], ["5"]]


def test_jellyfin_collections_cover_every_tv_library_at_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    synced: list[list[str]] = []

    def record(server: object, ctx: object, keys: list[str]) -> list[str]:
        synced.append(keys)
        return []

    monkeypatch.setattr(service_collections, "sync", record)
    plex = TwoShowLibraries()
    plex.collections_per_library = False
    service, _, _ = collections_service(tmp_path, plex, DRY_RUN="false")
    service._sync_collections()
    assert synced == [["4", "5"]]


@pytest.mark.parametrize(
    "error",
    [
        posteryard_http.RequestError("HTTP 404", "https://api.themoviedb.org/3/tv/1"),
        PermissionError("cannot write the marks folder"),
    ],
)
def test_a_failed_collection_sync_does_not_stop_the_full_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    def fail(server: object, ctx: object, keys: list[str]) -> list[str]:
        raise error

    monkeypatch.setattr(service_collections, "sync", fail)
    service, _, notifier = collections_service(tmp_path, TwoShowLibraries(), DRY_RUN="false")
    service.full("daily")
    assert notifier.sent == ["collections", "collections"]
    assert service.store.meta("last_full")


class OtherServer(SweepPlex):
    def server_id(self) -> str:
        return "emby:other"


def test_the_service_stops_on_a_data_folder_from_another_server(tmp_path: Path) -> None:
    first = make_service(tmp_path)
    assert other_server(first.server, first.store) is None
    first.store.close()
    service = make_service(tmp_path, OtherServer())
    alerts = Alerts()
    service.worker.notifier = alerts
    service._schedule()
    assert service.exit_code == 2
    assert service._stop.is_set() and not service.server_checked.is_set()
    assert alerts.messages and "plex:example" in alerts.messages[0]


def test_the_worker_waits_for_the_server_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("posteryard.service.TICK", 0.01)
    service = make_service(tmp_path)
    service.enqueue(["1"], "test")
    service.worker_beat = 0.0
    thread = threading.Thread(target=service._work, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5
    while not service.worker_beat and time.monotonic() < deadline:
        time.sleep(0.01)
    service._stop.set()
    thread.join(timeout=5)
    assert queued(service) == ["1"]
    assert service.worker_beat > 0


class Messages(Notifier):
    def __init__(self) -> None:
        super().__init__()
        self.summaries: list[str] = []
        self.new: list[tuple[list[str], bytes | None]] = []

    def summary(self, message: str, *, failed: bool) -> None:
        self.summaries.append(message)

    def new_posters(self, names: Sequence[str], poster: bytes | None = None) -> None:
        self.new.append((list(names), poster))


def messages_service(tmp_path: Path) -> tuple[Service, Messages]:
    notifier = Messages()
    cfg = config.load({"TMDB_API_KEY": "example", "DATA_DIR": str(tmp_path), "DRY_RUN": "false"})
    return start(cfg, SweepPlex(), notifier=notifier), notifier


def test_a_full_check_ends_with_a_summary(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    service, notifier = messages_service(tmp_path)
    service.full("daily")
    service._tally.update({Outcome.UPLOADED: 2, Outcome.UNCHANGED: 5, Outcome.FAILED: 1})
    while queued(service):
        service.take(0)
    with caplog.at_level(logging.INFO):
        service.idle()
    done = next(r for r in caplog.records if r.getMessage() == "full check done")
    assert (vars(done)["uploaded"], vars(done)["unchanged"], vars(done)["failed"]) == (2, 5, 1)
    assert notifier.summaries[0].startswith("Checked 8 items in ")
    assert notifier.summaries[0].endswith(": 2 updated, 1 failed.")


def test_a_quiet_full_check_sends_no_summary(tmp_path: Path) -> None:
    service, notifier = messages_service(tmp_path)
    service.full("daily")
    service._tally.update({Outcome.UNCHANGED: 7})
    while queued(service):
        service.take(0)
    service.idle()
    assert notifier.summaries == []


@pytest.mark.parametrize("reason", ["first run", "version or settings changed"])
def test_only_the_daily_full_check_sends_a_summary(tmp_path: Path, reason: str) -> None:
    service, notifier = messages_service(tmp_path)
    service.full(reason)
    service._tally.update({Outcome.UPLOADED: 3})
    while queued(service):
        service.take(0)
    service.idle()
    assert notifier.summaries == []


def test_a_resumed_daily_check_still_sends_a_summary(tmp_path: Path) -> None:
    service, notifier = messages_service(tmp_path)
    service.full("daily")
    service.resume()
    service._tally.update({Outcome.UPLOADED: 3})
    while queued(service):
        service.take(0)
    service.idle()
    assert len(notifier.summaries) == 1


def test_new_posters_are_grouped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service, notifier = messages_service(tmp_path)
    service.collect_new([("Dune", b"dune")])
    service.announce_new(idle=False)
    assert notifier.new == []
    service.announce_new(idle=True)
    assert notifier.new == [(["Dune"], b"dune")]
    service.collect_new([("Severance · Season 2", b"s2")])
    service.collect_new([("The Batman", b"batman")])
    service.announce_new(idle=True)
    assert len(notifier.new) == 1
    monkeypatch.setattr(service, "_last_new", float("-inf"))
    service.announce_new(idle=True)
    assert notifier.new[1] == (["Severance · Season 2", "The Batman"], None)


def test_a_missing_library_is_named(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    service = make_service(tmp_path)
    with caplog.at_level(logging.INFO):
        service.connect()
    connected, missing = caplog.records
    assert vars(connected)["libraries"] == "Movies"
    assert (missing.getMessage(), vars(missing)["library"]) == ("library not found", "TV Shows")
    assert vars(missing)["server_libraries"] == "Movies"
    assert vars(missing)["hint"] == "Set LIBRARIES=Movies to manage every movie and TV library"


def test_the_startup_block_lists_the_settings(tmp_path: Path) -> None:
    service, _ = messages_service(tmp_path)
    lines = service.banner().splitlines()
    assert lines[1].startswith("  Posteryard ")
    assert "  Server     Plex, libraries Movies, TV Shows" in lines
    assert "  Alerts     off, NOTIFY_URLS is empty" in lines
    assert "  Region     US, TZ is empty" in lines
    assert "  Webhook    off, WEBHOOK_SECRET is empty" in make_service(tmp_path).banner().splitlines()
    assert not any(line.startswith("  Mode") for line in lines)
    assert any(line.startswith("  Mode") for line in make_service(tmp_path).banner().splitlines())


def test_one_failed_library_keeps_the_collections_problem_open(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def second_fails(server: object, ctx: object, keys: list[str]) -> list[str]:
        if keys == ["4"]:
            raise posteryard_http.RequestError("HTTP 500", "http://plex.example:32400/library/collections")
        return []

    monkeypatch.setattr(service_collections, "sync", second_fails)
    service, _, notifier = collections_service(tmp_path, TwoShowLibraries(), DRY_RUN="false")
    service._sync_collections()
    assert notifier.sent == ["collections"]
    monkeypatch.setattr(service_collections, "sync", lambda server, ctx, key: [])
    service._sync_collections()
    assert notifier.sent == ["collections", "resolved collections"]


class ChangedSince(SweepPlex):
    def __init__(self) -> None:
        super().__init__()
        self.since: list[int] = []

    def changed_since(self, section_key: str, kind: str, since: int) -> list[Item]:
        self.since.append(since)
        return [{"ratingKey": "1"}] if since < 1_000_000_000 else []


def test_a_new_data_folder_sweeps_from_now(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plex = ChangedSince()
    service = make_service(tmp_path, plex)
    monkeypatch.setattr(service.worker, "leaving_days", dict)
    before = int(time.time())
    service.sweep(6 * 3600)
    assert min(plex.since) >= before
    assert "1" not in queued(service)
    service.sweep(6 * 3600)
    assert min(plex.since[1:]) < before


def test_a_retried_title_counts_as_new(tmp_path: Path) -> None:
    assert {"webhook", "changed", "retry"} <= NEW_REASONS
    assert not {"daily", "unlisted", "unignored", "label"} & NEW_REASONS


class StubLiveTv:
    def __init__(self, due: bool, error: Exception | None = None) -> None:
        self.is_due, self.error, self.runs = due, error, 0

    def due(self) -> bool:
        return self.is_due

    def run(self, tick: Callable[[], bool]) -> None:
        self.runs += 1
        assert tick()
        if self.error:
            raise self.error


@pytest.mark.parametrize(
    "error", [None, posteryard_http.RequestError("refused", "http://plex.example"), ZeroDivisionError("float division")]
)
def test_live_tv_is_queued_when_due_and_run_by_the_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception | None
) -> None:
    monkeypatch.setattr("posteryard.service.TICK", 0.01)
    service = make_service(tmp_path)
    live = StubLiveTv(due=True, error=error)
    service.live_tv = live
    service.check_live_tv()
    assert queued(service) == ["live-tv"]
    monkeypatch.setattr(service.worker, "process", lambda *_a, **_k: pytest.fail("not a library item"))
    monkeypatch.setattr(service.worker, "rest", lambda: None)
    service.server_checked.set()
    thread = threading.Thread(target=service._work, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5
    while not live.runs and time.monotonic() < deadline:
        time.sleep(0.01)
    time.sleep(0.05)
    alive = thread.is_alive()
    service._stop.set()
    thread.join(timeout=5)
    assert live.runs == 1
    assert alive
    assert "Live TV posters" in service.banner()


def test_live_tv_is_not_queued_when_not_due(tmp_path: Path) -> None:
    service = make_service(tmp_path)
    service.live_tv = StubLiveTv(due=False)
    service.check_live_tv()
    assert queued(service) == []


def test_a_waiting_webhook_pauses_live_tv_and_it_goes_on_after(tmp_path: Path) -> None:
    service = make_service(tmp_path)
    stops: list[bool] = []

    class Paused(StubLiveTv):
        def run(self, tick: Callable[[], bool]) -> None:
            self.runs += 1
            service.enqueue(["7"], "webhook")
            stops.append(tick())

    service.live_tv = Paused(due=True)
    service._live_tv()
    assert stops == [False]
    assert queued(service) == ["7", "live-tv"]


def test_a_running_live_tv_pass_is_not_queued_again(tmp_path: Path) -> None:
    service = make_service(tmp_path)
    during: list[str] = []

    class Long(StubLiveTv):
        def run(self, tick: Callable[[], bool]) -> None:
            self.runs += 1
            service.check_live_tv()
            during.extend(queued(service))

    service.live_tv = Long(due=True)
    service._live_tv()
    assert during == []
    service.check_live_tv()
    assert queued(service) == ["live-tv"]


def test_a_failing_guide_check_is_logged_and_skipped(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    class Broken(StubLiveTv):
        def due(self) -> bool:
            raise posteryard_http.RequestError("refused", "http://plex.example")

    service = make_service(tmp_path)
    service.live_tv = Broken(due=True)
    service.check_live_tv()
    assert queued(service) == []
    assert "live TV guide not checked" in caplog.text


def test_a_library_that_cannot_be_listed_does_not_stop_the_sweep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = make_service(tmp_path)
    service.store.set_meta("settings_signature", service.settings_signature())
    service.cfg = replace(service.cfg, daily_at=dt_time(0, 0))
    service.store.set_meta("last_full", "2020-01-01")
    swept: list[int] = []

    def full(reason: str) -> None:
        service._stop.set()
        raise posteryard_http.HttpError(500, "http://plex.example:32400/library/sections/1/all")

    monkeypatch.setattr(service, "full", full)
    monkeypatch.setattr(service, "sweep", lambda lookback=60: swept.append(lookback))
    monkeypatch.setattr(service, "connect", lambda: None)
    monkeypatch.setattr(service, "check_live_tv", lambda: None)
    service._schedule()
    assert len(swept) == 1


def test_leaving_seasons_stop_after_repeated_network_failures(tmp_path: Path) -> None:
    calls: list[str] = []

    class Down(SweepPlex):
        def item(self, rating_key: str) -> Item | None:
            calls.append(rating_key)
            raise posteryard_http.TemporaryError("ConnectTimeoutError", "http://plex.example:32400/x")

    service = make_service(tmp_path, Down())
    assert service._seasons([str(n) for n in range(10)]) == []
    assert len(calls) == 3


class DatedPlex(SweepPlex):
    def __init__(self, newest: int, rows: dict[str, int]) -> None:
        super().__init__()
        self.newest, self.rows = newest, rows

    def newest_added(
        self, section_key: str, kind: str, *, show: str | None = None, season: str | None = None
    ) -> int | None:
        return self.newest

    def changed_since(self, section_key: str, kind: str, since: int) -> list[Item]:
        return [{"ratingKey": k, "updatedAt": v, "addedAt": v} for k, v in self.rows.items() if v >= since]


def test_the_first_sweep_of_a_new_data_folder_queues_nothing_as_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = int(time.time())
    service = make_service(tmp_path, DatedPlex(now - 86400, {"1": now - 3600}))
    monkeypatch.setattr(service.worker, "leaving_days", dict)
    service.sweep()
    assert "1" not in queued(service)


def test_an_item_dated_ahead_does_not_hide_new_titles(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    now = int(time.time())
    plex = DatedPlex(now, {"1": now + 12 * 3600})
    service = make_service(tmp_path, plex)
    monkeypatch.setattr(service.worker, "leaving_days", dict)
    service.sweep()
    service.sweep()
    while queued(service):
        service.take(0)
    plex.rows["2"] = now + 1
    service.sweep()
    assert queued(service).count("2") == 1 and "1" not in queued(service)


def test_an_item_dated_ahead_does_not_hide_new_titles_when_the_server_is_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = int(time.time())
    plex = DatedPlex(now - 600, {"1": now + 12 * 3600})
    service = make_service(tmp_path, plex)
    monkeypatch.setattr(service.worker, "leaving_days", dict)
    service.sweep()
    service.sweep()
    while queued(service):
        service.take(0)
    plex.rows["2"] = now - 599
    service.sweep()
    assert queued(service).count("2") == 1


def test_an_item_reaching_its_date_does_not_hide_titles_when_the_server_is_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = int(time.time())
    date = now + 3600
    plex = DatedPlex(now - 600, {"1": date})
    service = make_service(tmp_path, plex)
    monkeypatch.setattr(service.worker, "leaving_days", dict)
    service.sweep()
    service.sweep()
    while queued(service):
        service.take(0)
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + 3700)
    plex.newest = date
    service.sweep()
    while queued(service):
        service.take(0)
    plex.rows["2"] = date - 540
    service.sweep()
    assert queued(service).count("2") == 1


def test_serve_stops_before_starting_when_the_port_is_taken(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    with socket.socket() as taken:
        taken.bind(("0.0.0.0", 0))
        taken.listen()
        port = str(taken.getsockname()[1])
        cfg = config.load(
            {"TMDB_API_KEY": "example", "DATA_DIR": str(tmp_path), "WEBHOOK_SECRET": "example", "LISTEN_PORT": port}
        )
        service = start(cfg, SweepPlex())
        assert service.run() == 1
    assert service.threads == []
    assert "webhook port unavailable" in caplog.text
    assert "service ready" not in caplog.text


@pytest.mark.parametrize(
    ("last_full", "now", "due"),
    [
        (None, "2026-11-19 01:00", True),
        ("2026-11-19", "2026-11-19 05:00", False),
        ("2026-11-18", "2026-11-19 02:59", False),
        ("2026-11-18", "2026-11-19 03:00", True),
        ("2026-11-10", "2026-11-19 23:59", True),
        ("2026-11-20", "2026-11-19 04:00", True),
    ],
)
def test_the_daily_pass_is_due_once_a_day_after_daily_at(last_full: str | None, now: str, due: bool) -> None:
    assert daily_due(last_full, datetime.fromisoformat(now), dt_time(3, 0)) is due


class Ticks(threading.Event):
    def __init__(self, count: int) -> None:
        super().__init__()
        self.count, self.limit = 0, count

    def wait(self, timeout: float | None = None) -> bool:
        self.count += 1
        if self.count >= self.limit:
            self.set()
        return self.is_set()


def test_the_schedule_runs_the_daily_pass_once_per_day(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    moments = ["2026-11-19 01:00", "2026-11-19 03:00", "2026-11-19 03:30", "2026-11-20 02:59", "2026-11-20 03:01"]
    service = make_service(tmp_path)
    service.cfg = replace(service.cfg, daily_at=dt_time(3, 0))
    service.store.set_meta("settings_signature", service.settings_signature())
    service.store.set_meta("last_full", "2026-11-18")
    ticks = Ticks(len(moments))
    passes: list[str] = []
    full = service.full
    monkeypatch.setattr(service, "_stop", ticks)
    monkeypatch.setattr(service, "now", lambda: datetime.fromisoformat(moments[min(ticks.count, len(moments) - 1)]))

    def counted(reason: str) -> None:
        passes.append(f"{reason} {service.now()}")
        full(reason)

    monkeypatch.setattr(service, "full", counted)
    monkeypatch.setattr(service, "sweep", lambda lookback=60: None)
    monkeypatch.setattr(service, "check_live_tv", lambda: None)
    service._schedule()
    assert passes == ["daily 2026-11-19 03:00:00", "daily 2026-11-20 03:01:00"]
    assert service.store.meta("last_full") == "2026-11-20"


def stop_by_signal(service: Service) -> int:
    handlers = signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT)

    def send_stop() -> None:
        deadline = time.monotonic() + 10
        while signal.getsignal(signal.SIGTERM) is handlers[0] and time.monotonic() < deadline:
            time.sleep(0.01)
        if signal.getsignal(signal.SIGTERM) is not handlers[0]:
            os.kill(os.getpid(), signal.SIGTERM)

    threading.Thread(target=send_stop, daemon=True).start()
    try:
        return service.run()
    finally:
        signal.signal(signal.SIGTERM, handlers[0])
        signal.signal(signal.SIGINT, handlers[1])


def test_a_stop_signal_ends_the_service_before_docker_kills_it(tmp_path: Path) -> None:
    service = make_service(tmp_path)
    service.cfg = replace(service.cfg, listen_port=0)
    started = time.monotonic()
    assert stop_by_signal(service) == 0
    assert time.monotonic() - started < 10
    assert not any(thread.is_alive() for thread in service.threads)


def test_the_longest_stop_stays_within_the_documented_nine_seconds() -> None:
    assert 0.5 + STOP_SECONDS + OCR_STOP_SECONDS <= 9


def test_a_title_still_drawing_does_not_hold_up_the_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr("posteryard.service.STOP_SECONDS", 0.5)
    service = make_service(tmp_path)
    service.cfg = replace(service.cfg, listen_port=0)
    drawing, release = threading.Event(), threading.Event()

    def process(key: str) -> Outcome:
        drawing.set()
        release.wait(30)
        return Outcome.UNCHANGED

    monkeypatch.setattr(service.worker, "process", process)
    service.server_checked.set()
    service.enqueue(["7"], "webhook")
    started = time.monotonic()
    try:
        assert stop_by_signal(service) == 0
    finally:
        release.set()
    assert drawing.is_set()
    assert time.monotonic() - started < 5
    assert "stopped before the current title finished" in caplog.text


def test_a_title_waiting_on_ocr_ends_before_the_service_exits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("posteryard.service.STOP_SECONDS", 0.5)
    service = make_service(tmp_path)
    service.cfg = replace(service.cfg, listen_port=0)
    drawing = threading.Event()

    def process(key: str) -> Outcome:
        drawing.set()
        while not ocr._process.stopped:
            time.sleep(0.01)
        time.sleep(0.2)
        return Outcome.UNCHANGED

    monkeypatch.setattr(service.worker, "process", process)
    service.server_checked.set()
    service.enqueue(["7"], "webhook")
    assert stop_by_signal(service) == 0
    assert drawing.is_set()
    assert not any(thread.is_alive() for thread in service.threads)


def test_switching_network_marks_starts_a_full_check(tmp_path: Path) -> None:
    service = make_service(tmp_path)
    before = service.settings_signature()
    service.cfg = replace(service.cfg, network_marks=True)
    assert service.settings_signature() != before
