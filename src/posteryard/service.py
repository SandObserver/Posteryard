import contextlib
import hmac
import itertools
import json
import logging
import platform
import queue
import signal
import socket
import sqlite3
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterable
from datetime import datetime
from datetime import time as dt_time
from email import policy
from email.parser import BytesParser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Protocol

from posteryard import __version__, hints, http, logfmt, memory, ocr, overrides, pipeline, service_collections
from posteryard.config import Config
from posteryard.notify import Event
from posteryard.server import Item, MediaServer, is_item_key
from posteryard.store import Store
from posteryard.worker import Outcome, Worker

log = logging.getLogger(__name__)
MAX_BODY = 2 * 1024 * 1024
MAX_CONNECTIONS = 16
REQUEST_SECONDS = 15
# The server's 0.5-second poll, STOP_SECONDS and OCR_STOP_SECONDS must stay below 9 seconds. Docker kills at 10.
STOP_SECONDS = 7
OCR_STOP_SECONDS = 1
NEW_EVENTS = frozenset({"library.new"})
JELLYFIN_EVENTS = frozenset({"ItemAdded"})
KINDS = {"movie": ("movie",), "show": ("show", "season", "episode")}
RESTART_LOOKBACK = 6 * 3600
SWEEP_LOOKBACK = 60
MAX_AHEAD = 86400
WORKER_STALL = 600
WORKER_RESTART = 3 * WORKER_STALL
TICK = 30
STOP = "stop"
HEARTBEAT_SECONDS = 60
RETRY_SECONDS = 120
MAX_NETWORK_FAILURES = 3
ADDED = "added"
URGENT = frozenset({"webhook", ADDED, "label", "unignored"})
BACKGROUND = frozenset({"daily", "unlisted"})
KEPT = frozenset({"label", "unignored", "leaving"})
NEW_REASONS = frozenset({"webhook", "changed", "retry"})
NEW_BATCH_SECONDS = 900
NEW_WAIT_SECONDS = 300
RESUMED = "resumed after a restart"
PENDING_KEYS = "pending_keys"
LIVE_TV = "live-tv"
RELEASE_EVERY = 25
DREW = frozenset({Outcome.PREVIEW, Outcome.UPLOADED, Outcome.FAILED})
EVENT_NAMES = {Event.PROBLEMS: "problems", Event.NEW: "new posters", Event.SUMMARY: "daily summary"}


def _pass_position(item: Item) -> tuple[str, str]:
    parent = str(item.get("parentRatingKey") or "")
    return str(item.get("grandparentRatingKey") or parent or item["ratingKey"]), parent


def _changed_at(item: Item) -> int:
    return max((int(v) for f in ("updatedAt", "addedAt") if isinstance(v := item.get(f), int | str)), default=0)


def parse_webhook(content_type: str, body: bytes) -> dict[str, Any] | None:
    """Plex posts multipart/form-data with the event JSON in the `payload` field, Emby in the `data` field. Jellyfin's
    Webhook plugin posts the JSON itself, labelled text/plain. Raises ValueError on bad JSON."""
    raw: bytes | None = None
    if not content_type.startswith("multipart/"):
        raw = body
    else:
        message = BytesParser(policy=policy.HTTP).parsebytes(
            b"Content-Type: " + content_type.encode() + b"\r\n\r\n" + body
        )
        if message.is_multipart():
            for part in message.iter_parts():
                if part.get_param("name", header="content-disposition") in ("payload", "data"):
                    payload = part.get_payload(decode=True)
                    raw = payload if isinstance(payload, bytes) else None
                    break
    if raw is None:
        return None
    try:
        data = json.loads(raw)
    except RecursionError:
        raise ValueError("the payload is nested too deeply") from None
    except ValueError:
        if content_type.startswith(("application/json", "multipart/")):
            raise
        return None
    return data if isinstance(data, dict) else None


def other_server(server: MediaServer, store: Store) -> str | None:
    """The data folder records the server it belongs to. Plex and Emby both number items from 1, so records must not
    carry over to another server."""
    current = server.server_id()
    known = store.meta("server")
    if known and known != current:
        return (
            f"The data folder belongs to another media server ({known}), not this {server.name} ({current}). "
            "Use a new data folder, or delete state.db in it to start over."
        )
    if not known:
        store.set_meta("server", current)
    return None


def related_keys(item: object) -> list[str]:
    if not isinstance(item, dict):
        return []
    keys = [item.get("ratingKey"), item.get("parentRatingKey"), item.get("grandparentRatingKey")]
    return [str(k) for k in keys if k and is_item_key(str(k))]


def daily_due(last_full: str | None, now: datetime, daily_at: dt_time) -> bool:
    return not last_full or (last_full != now.date().isoformat() and now.time() >= daily_at)


def _hang_up(request: socket.socket) -> None:
    with contextlib.suppress(OSError):
        request.shutdown(socket.SHUT_RDWR)


class WebhookServer(ThreadingHTTPServer):
    """Refuses connections over the limit and hangs up after the time limit. Slow clients must not pile up threads."""

    daemon_threads = True

    def __init__(self, address: tuple[str, int], handler: type[BaseHTTPRequestHandler]) -> None:
        super().__init__(address, handler)
        self._slots = threading.BoundedSemaphore(MAX_CONNECTIONS)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        timer = threading.Timer(REQUEST_SECONDS, _hang_up, (request,))
        timer.daemon = True
        timer.start()
        try:
            super().process_request_thread(request, client_address)
        finally:
            timer.cancel()
            self._slots.release()

    def handle_error(self, request: Any, client_address: Any) -> None:
        log.warning("webhook request failed", extra={"reason": type(sys.exception()).__name__})


class GuidePosters(Protocol):
    def due(self) -> bool: ...

    def run(self, *, tick: Callable[[], bool]) -> object: ...


class Service:
    def __init__(
        self, cfg: Config, server: MediaServer, store: Store, worker: Worker, live_tv: GuidePosters | None = None
    ) -> None:
        self.cfg, self.server, self.store, self.worker, self.live_tv = cfg, server, store, worker, live_tv
        self.now: Callable[[], datetime] = datetime.now
        self.queue: queue.PriorityQueue[tuple[int, int, str, str]] = queue.PriorityQueue()
        self._queued: dict[str, int] = {}
        self._order = itertools.count()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self.worker_beat = time.monotonic()
        self.last_sweep_ok = time.monotonic()
        self.threads: list[threading.Thread] = []
        self.exit_code = 0
        self.server_checked = threading.Event()
        self._live_tv_running = threading.Event()
        self._swept = False
        self._pending = self._saved_pending()
        self._last_heartbeat = float("-inf")
        self._connected = False
        self._tally: Counter[Outcome] = Counter()
        self._full_started: float | None = None
        self._new: list[str] = []
        self._new_poster: bytes | None = None
        self._new_since = 0.0
        self._last_new = float("-inf")

    def enqueue(self, keys: Iterable[str], reason: str) -> None:
        priority = 0 if reason in URGENT else 2 if reason in BACKGROUND else 1
        keys = list(keys)
        if reason in KEPT and not set(keys) <= self._pending:
            # The sweep saves label and leaving state before the worker runs. A restart must still find the work.
            with self._lock:
                self._pending.update(keys)
                pending = sorted(self._pending)
            self.store.set_meta(PENDING_KEYS, json.dumps(pending))
        for key in keys:
            with self._lock:
                if self._queued.get(key, priority + 1) <= priority:
                    continue
                self._queued[key] = priority
                self.queue.put((priority, next(self._order), key, reason))

    def _saved_pending(self) -> set[str]:
        try:
            return {str(key) for key in json.loads(self.store.meta(PENDING_KEYS, "[]"))}
        except (ValueError, TypeError):
            return set()

    def _processed(self, key: str) -> None:
        with self._lock:
            if key not in self._pending:
                return
            self._pending.discard(key)
            pending = sorted(self._pending)
        try:
            self.store.set_meta(PENDING_KEYS, json.dumps(pending))
        except (sqlite3.Error, OSError) as exc:
            log.warning("pending titles not saved", extra={"reason": str(exc)})

    def stop(self) -> None:
        """Wake the worker. It must not sleep through a stop: see STOP_SECONDS."""
        self._stop.set()
        self.queue.put((-1, next(self._order), "", STOP))

    def take(self, timeout: float) -> tuple[str, str]:
        while True:
            priority, _, key, reason = self.queue.get(timeout=timeout)
            if reason == STOP:
                raise queue.Empty
            with self._lock:
                if self._queued.get(key) == priority:
                    del self._queued[key]
                    return key, reason

    def item_added(self, item_id: object) -> None:
        """Queue only. The server lookup runs on the worker: a webhook must not hold a connection slot for it."""
        key = str(item_id or "").replace("-", "").lower()
        if is_item_key(key):
            self.enqueue([key], ADDED)

    def queue_with_parents(self, key: str) -> None:
        try:
            item = self.server.item(key)
        except http.RequestError as exc:
            log.warning("webhook item not readable", extra={"key": key, "reason": str(exc)})
            item = None
        except Exception:  # The worker thread runs this. It must survive a malformed answer.
            log.exception("webhook item not readable", extra={"key": key})
            item = None
        self.enqueue(related_keys(dict(item)) if item else [key], "webhook")

    def _not_a_title(self, key: str, reason: str) -> bool:
        if key == LIVE_TV:
            self._live_tv()
        elif reason == ADDED:
            self.queue_with_parents(key)
            self.worker_beat = time.monotonic()
        else:
            return False
        return True

    def _work(self) -> None:
        since_release = 0
        while not self._stop.is_set():
            if not self.server_checked.is_set():
                self.worker_beat = time.monotonic()
                self._stop.wait(1)
                continue
            try:
                key, reason = self.take(TICK)
            except queue.Empty:
                self.worker_beat = time.monotonic()
                if self._stop.is_set():
                    return
                self.worker.report_repeats()
                self.idle()
                self.announce_new(idle=True)
                self.worker.rest()
                continue
            if self._not_a_title(key, reason):
                continue
            started = time.monotonic()
            try:
                outcome = self.worker.process(key)
            except Exception:
                log.exception("unexpected error", extra={"key": key})
                outcome = Outcome.FAILED
            self._processed(key)
            took = logfmt.took(time.monotonic() - started)
            log.debug("item processed", extra={"key": key, "outcome": outcome, "trigger": reason, "took": took})
            if self._full_started is not None:
                self._tally[outcome] += 1
            if reason in NEW_REASONS:
                self.collect_new(self.worker.fresh)
            self.announce_new(idle=False)
            since_release += 1
            if outcome in DREW or since_release >= RELEASE_EVERY:
                memory.release()
                since_release = 0
            self.worker_beat = time.monotonic()

    def check_live_tv(self) -> None:
        if self.live_tv is None or self._live_tv_running.is_set():
            return
        try:
            due = self.live_tv.due()
        except (http.RequestError, OSError, ValueError) as exc:
            log.warning("live TV guide not checked, trying again at the next sweep", extra={"reason": str(exc)})
            return
        if due:
            self.enqueue([LIVE_TV], "live tv")

    def _urgent_waiting(self) -> bool:
        with self._lock:
            return any(priority == 0 for priority in self._queued.values())

    def _live_tv(self) -> None:
        """A webhook or label change waiting pauses the run. It starts again after them; done shows stay unchanged."""
        if self.live_tv is None:
            return
        paused = False

        def tick() -> bool:
            nonlocal paused
            self.worker_beat = time.monotonic()
            paused = self._urgent_waiting()
            return not (self._stop.is_set() or paused)

        self._live_tv_running.set()
        try:
            self.live_tv.run(tick=tick)
        except (http.RequestError, OSError, ValueError) as exc:
            log.warning("live TV posters not checked, trying again later", extra={"reason": str(exc)})
        except Exception:
            log.exception("unexpected error", extra={"key": LIVE_TV})
        finally:
            self._live_tv_running.clear()
        if paused and not self._stop.is_set():
            self.enqueue([LIVE_TV], "live tv")
        memory.release()
        self.worker_beat = time.monotonic()

    def collect_new(self, fresh: list[tuple[str, bytes]]) -> None:
        if not fresh:
            return
        if not self._new:
            self._new_since = time.monotonic()
        self._new.extend(name for name, _ in fresh)
        self._new_poster = fresh[0][1] if len(self._new) == 1 else None

    def announce_new(self, *, idle: bool) -> None:
        """One message for a group of new posters, at most once per NEW_BATCH_SECONDS."""
        now = time.monotonic()
        if not self._new or now - self._last_new < NEW_BATCH_SECONDS:
            return
        if not idle and now - self._new_since < NEW_WAIT_SECONDS:
            return
        self.worker.notifier.new_posters(self._new, self._new_poster)
        self._new, self._new_poster, self._last_new = [], None, now

    def _kinds(self, section: Item) -> tuple[str, ...]:
        kinds = KINDS[str(section["type"])]
        if self.cfg.collection_posters or self.cfg.service_collections:
            kinds = (*kinds, "collection")
        return kinds

    def _media_libraries(self) -> list[str]:
        return [str(s.get("title")) for s in self.server.sections() if s.get("type") in KINDS]

    @staticmethod
    def _library_hint(media: list[str]) -> str:
        return f"Set LIBRARIES={','.join(media)} to manage every movie and TV library"

    def _sections(self) -> list[Item]:
        sections = [
            s for s in self.server.sections() if s.get("title") in self.cfg.libraries and s.get("type") in KINDS
        ]
        if not sections:
            if not (media := self._media_libraries()):
                raise LookupError(f"{self.server.name} has no movie or TV library")
            raise LookupError(
                f"{self.server.name} has no movie or TV library named {', '.join(self.cfg.libraries)}. "
                f"Its movie and TV libraries are {', '.join(media)}. {self._library_hint(media)}"
            )
        return sections

    def _keys(self, items: Iterable[Item]) -> list[str]:
        return [str(i["ratingKey"]) for i in items if self.worker.in_scope(i)]

    def _scoped(self, keys: Iterable[str]) -> list[str]:
        """Keys without their item: those in ONLY_RATING_KEYS, or with a record, which only an item in scope gets."""
        if not (only := self.cfg.only_rating_keys):
            return list(keys)
        known = self.store.keys()
        return [k for k in keys if k in only or k in known]

    def _server_now(self, started: int) -> int:
        """Older titles are not queued as new. The full pass covers them."""
        found = [
            stamp
            for section in self._sections()
            for kind in self._kinds(section)
            if (stamp := self.server.newest_added(str(section["key"]), kind)) is not None
            and stamp <= started + MAX_AHEAD
        ]
        return max(found, default=started)

    def _sweep_window(self, started: int, stored: str, lookback: int) -> tuple[int, int, int]:
        """Where this sweep starts, the newest time seen, and the newest time seen that is not ahead of this machine."""
        if stored and self.store.meta("sweep_clock") == "server":
            newest = int(stored)
            # One item dated ahead of this machine must not hide titles added now. The edge stops them repeating.
            behind = int(self.store.meta("sweep_behind") or newest)
            return min(newest, started, behind) - lookback, newest, behind
        # A cursor from an older release is on this machine's clock. The next sweep starts at the server's newest.
        server_now = self._server_now(started)
        newest = server_now + SWEEP_LOOKBACK
        return min(int(stored) - lookback, server_now) if stored else server_now, newest, min(newest, started)

    def sweep(self, lookback: int = SWEEP_LOOKBACK) -> None:
        """The cursor is a time on the server's clock. This machine's clock can differ from it."""
        started = int(time.time())
        stored = self.store.meta("sweep_cursor")
        since, newest, behind = self._sweep_window(started, stored, lookback)
        # The queue is lost on restart. The first sweep queues every labelled title and every item at the cursor.
        # Items at the cursor are found again by the next sweep.
        # A time far ahead of this machine's clock is a wrong value. It must not move the cursor.
        edge: dict[str, int] = json.loads(self.store.meta("sweep_edge", "{}")) if self._swept else {}
        stamps: dict[str, int] = {}
        labelled: dict[str, set[str]] = {overrides.CUSTOM_LABEL: set(), overrides.NEXT_LABEL: set()}
        for section in self._sections():
            for kind in self._kinds(section):
                changed = self.server.changed_since(str(section["key"]), kind, since)
                fresh = []
                for item in changed:
                    key, stamp = str(item["ratingKey"]), _changed_at(item)
                    stamps[key] = stamp
                    if stamp <= started + MAX_AHEAD:
                        newest = max(newest, stamp)
                    if stored and edge.get(key) != stamp:
                        fresh.append(item)
                        # An item dated ahead reaches this machine's date before the server's. Only a new stamp counts.
                        if stamp <= started:
                            behind = max(behind, stamp)
                self.enqueue(self._keys(fresh), "changed")
                for label, keys in labelled.items():
                    # Adding or removing a label does not change an item's updatedAt, so changed_since misses it.
                    keys.update(self._keys(self.server.section_items(str(section["key"]), kind, label=label)))
        for label, keys in labelled.items():
            gained, lost = self.store.relabel(label, keys)
            self.enqueue(sorted(gained if self._swept else keys), "label")
            self.enqueue(self._scoped(sorted(lost)), "label")
        ignored = {
            str(i["ratingKey"])
            for section in self._sections()
            for kind in self._kinds(section)
            for i in self.server.section_items(str(section["key"]), kind, label=overrides.IGNORE_LABEL)
        }
        # A removed label leaves updatedAt untouched too, so items that lost the ignore label are found here.
        # Their old records are dropped: a poster chosen while ignored must not count as a manual change.
        released = sorted(set(json.loads(self.store.meta("ignored_keys", "[]"))) - ignored)
        scoped = self._scoped(released)
        for key in released:
            self.store.forget(key)
        self.enqueue(scoped, "unignored")
        self.store.set_meta("ignored_keys", json.dumps(sorted(ignored)))
        previous: dict[str, str] = json.loads(self.store.meta("leaving_dates", "{}"))
        current = {key: day.isoformat() for key, day in self.worker.leaving_days().items()}
        today = self.now().date().isoformat()
        new_day = self.store.meta("leaving_checked") != today
        leaving = self._scoped(
            sorted(k for k in previous.keys() | current.keys() if new_day or previous.get(k) != current.get(k))
        )
        self.enqueue(leaving, "leaving")
        self.enqueue(self._seasons(leaving), "leaving")
        self.enqueue(self._scoped(self.store.retry_due()), "retry")
        self.store.set_meta("leaving_dates", json.dumps(current, sort_keys=True))
        self.store.set_meta("leaving_checked", today)
        self.store.set_meta("sweep_cursor", str(newest))
        self.store.set_meta("sweep_behind", str(behind))
        self.store.set_meta("sweep_clock", "server")
        self.store.set_meta(
            "sweep_edge",
            json.dumps({k: v for k, v in sorted(stamps.items()) if v > min(newest, started, behind) - SWEEP_LOOKBACK}),
        )
        self._swept = True
        self.last_sweep_ok = time.monotonic()

    def _seasons(self, keys: Iterable[str]) -> list[str]:
        found: list[str] = []
        failures = 0
        for key in keys:
            if failures >= MAX_NETWORK_FAILURES:
                break
            try:
                item = self.server.item(key)
                if item is None or item.get("type") != "show":
                    continue
                children = self.server.children(key)
            except http.RequestError as exc:
                failures = failures + 1 if http.temporary(exc) else failures
                if not (isinstance(exc, http.HttpError) and exc.status == HTTPStatus.NOT_FOUND):
                    log.warning("seasons of a leaving title not readable", extra={"key": key, "reason": str(exc)})
                continue
            except (ValueError, KeyError, TypeError) as exc:
                log.warning("seasons of a leaving title not readable", extra={"key": key, "reason": str(exc)})
                continue
            found.extend(str(child["ratingKey"]) for child in children if child.get("type") == "season")
        return found

    def idle(self) -> None:
        with self._lock:
            busy = bool(self._queued)
        if not busy and self.store.meta("full_pending") == "1":
            self.store.set_meta("full_pending", "0")
            self.report_full()

    def report_full(self) -> None:
        tally, started = self._tally, self._full_started
        self._tally, self._full_started = Counter(), None
        took = logfmt.took(time.monotonic() - started) if started is not None else None
        changed = tally[Outcome.PREVIEW] if self.cfg.dry_run else tally[Outcome.UPLOADED]
        log.info("full check done", extra={
            "took": took, "previews" if self.cfg.dry_run else "uploaded": changed,
            "unchanged": tally[Outcome.UNCHANGED], "by_hand": tally[Outcome.MANUAL], "skipped": tally[Outcome.SKIPPED],
            "removed": tally[Outcome.GONE], "failed": tally[Outcome.FAILED],
        })  # fmt: skip
        if self.store.meta("full_reason") == "daily" and (changed or tally[Outcome.FAILED]):
            parts = [f"{changed:,} {'previewed' if self.cfg.dry_run else 'updated'}"]
            if tally[Outcome.FAILED]:
                parts.append(f"{tally[Outcome.FAILED]:,} failed")
            checked = f"Checked {sum(tally.values()):,} items" + (f" in {took}" if took else "")
            self.worker.notifier.summary(f"{checked}: {', '.join(parts)}.", failed=bool(tally[Outcome.FAILED]))

    def resume(self) -> None:
        if self.store.meta("full_pending") == "1":
            self.full(RESUMED)
        with self._lock:
            pending = sorted(self._pending)
        self.enqueue(self._scoped(pending), "label")

    def _sync_collections(self) -> None:
        shows = [s for s in self._sections() if s.get("type") == "show"]
        if self.cfg.dry_run:
            log.info("service collections not changed while DRY_RUN is on")
            return
        if self.cfg.only_rating_keys:
            log.info("service collections not changed while ONLY_RATING_KEYS is set")
            return
        keys = [str(s["key"]) for s in shows]
        batches = [[key] for key in keys] if self.server.collections_per_library else [keys] if keys else []
        failed = False
        for batch in batches:
            try:
                service_collections.sync(self.server, self.worker.ctx, batch)
            except (http.RequestError, OSError, ValueError) as exc:
                failed = True
                titles = ", ".join(str(s.get("title")) for s in shows if str(s["key"]) in batch)
                log.warning("service collections failed", extra={"library": titles, "reason": str(exc)})
                self.worker.notifier.alert("collections", f"Service collections could not be updated: {exc}")
        if not failed:
            self.worker.notifier.resolve("collections", "Service collections update again.")

    def full(self, reason: str) -> None:
        listed: set[str] = set()
        seen: dict[str, tuple[str, str]] = {}
        if self.cfg.service_collections:
            self._sync_collections()
        for section in self._sections():
            for kind in self._kinds(section):
                for item in self.server.section_items(str(section["key"]), kind):
                    key = str(item["ratingKey"])
                    listed.add(key)
                    if self.worker.in_scope(item):
                        seen[key] = _pass_position(item)
        unlisted = sorted(self.store.keys() - listed)
        self.enqueue(sorted(seen, key=lambda key: (*seen[key], key)), "daily")
        self.enqueue(unlisted, "unlisted")
        self.store.set_meta("full_pending", "1")
        if reason != RESUMED:
            self.store.set_meta("full_reason", reason)
        self.store.set_meta("last_full", self.now().date().isoformat())
        self._tally, self._full_started = Counter(), time.monotonic()
        log.info("full check started", extra={"reason": reason, "items": len(seen), "missing": len(unlisted)})

    def settings_signature(self) -> str:
        cfg = self.cfg
        return json.dumps(
            {
                "version": __version__,
                "dry_run": cfg.dry_run,
                "only": sorted(cfg.only_rating_keys),
                "libraries": cfg.libraries,
                "regions": cfg.regions,
                "quality": [cfg.quality.video, cfg.quality.hdr, cfg.quality.audio],
                "status_labels": cfg.status_labels,
                "accessibility": sorted(cfg.accessibility),
                "episodes": cfg.episodes,
                "logo_languages": cfg.logo_languages,
                "prefer_wordmark": cfg.prefer_wordmark,
                "network_marks": cfg.network_marks,
                "collection_posters": cfg.collection_posters,
                "service_collections": cfg.service_collections,
                "fanart": bool(cfg.fanart_api_key),
                "apple_art": cfg.apple_art,
                "text_check": cfg.text_check,
            },
            sort_keys=True,
        )

    def _schedule(self) -> None:  # noqa: C901
        next_sweep = 0.0
        lookback = RESTART_LOOKBACK
        resumed = False
        retry_at = 0.0
        self.worker.notifier.resolve("restart", "Posteryard is running again.")
        while not self._stop.is_set():
            if time.monotonic() < retry_at:
                self._stop.wait(TICK)
                continue
            try:
                if not self.server_checked.is_set():
                    if problem := other_server(self.server, self.store):
                        log.error("data folder belongs to another server", extra={"reason": problem})
                        self.worker.notifier.alert("server", problem)
                        self.exit_code = 2
                        self.stop()
                        return
                    self.server_checked.set()
                if not self._connected:
                    self.connect()
                # Sweep first. A library that cannot be listed in full must not stop new titles and retries.
                if time.monotonic() >= next_sweep:
                    self.sweep(lookback)
                    lookback = SWEEP_LOOKBACK
                    next_sweep = time.monotonic() + self.cfg.sweep_minutes * 60
                    self.check_live_tv()
                signature = self.settings_signature()
                if not resumed:
                    if self.store.meta("settings_signature") == signature:
                        self.resume()
                    resumed = True
                if self.store.meta("settings_signature") != signature:
                    self.full("version or settings changed" if self.store.meta("settings_signature") else "first run")
                    self.store.set_meta("settings_signature", signature)
                if daily_due(self.store.meta("last_full"), self.now(), self.cfg.daily_at):
                    self.full("daily")
                self.worker.notifier.resolve("schedule", "Scheduled runs work again.")
            except (http.RequestError, OSError, ValueError, LookupError) as exc:
                self._log_run_failure(exc)
                self.worker.notifier.alert("schedule", f"A scheduled run failed: {exc}")
                retry_at = time.monotonic() + RETRY_SECONDS
            except Exception as exc:  # The schedule thread must survive any error.
                log.exception("scheduled run failed, trying again in 2 minutes")
                self.worker.notifier.alert("schedule", f"A scheduled run failed: {type(exc).__name__}: {exc}")
                retry_at = time.monotonic() + RETRY_SECONDS
            self._stop.wait(TICK)

    def _log_run_failure(self, exc: Exception) -> None:
        found = hints.explain(exc, self.server.name, self.server.url)
        hinted = {"error_type": found.kind, "hint": found.text} if found else {}
        log.warning(
            "scheduled run failed, trying again in 2 minutes",
            extra={**hinted, "reason": hints.short_reason(exc, found)},
        )
        if found is not None:
            log.debug("failure detail", extra={"reason": str(exc)})

    def connect(self) -> None:
        found = [str(s.get("title")) for s in self._sections()]
        log.info("media server connected", extra={"server": self.server.name, "libraries": ", ".join(found)})
        if missing := [name for name in self.cfg.libraries if name not in found]:
            media = self._media_libraries()
            log.warning(
                "library not found",
                extra={
                    "library": ", ".join(missing),
                    "server": self.server.name,
                    "server_libraries": ", ".join(media),
                    "hint": self._library_hint(media),
                },
            )
        self._connected = True

    def heartbeat(self) -> None:
        now = time.monotonic()
        if not self.cfg.heartbeat_url or now - self._last_heartbeat < HEARTBEAT_SECONDS:
            return
        try:
            healthy = self.healthy()
        except Exception as exc:  # The watch thread calls this. It must survive any error.
            log.warning("heartbeat not sent, health not readable", extra={"reason": type(exc).__name__})
            return
        if not healthy:
            return
        self._last_heartbeat = now
        try:
            http.request("GET", self.cfg.heartbeat_url, timeout=10, retries=1)
        except http.HttpError as exc:
            log.warning("HEARTBEAT_URL refused the call", extra={"reason": f"HTTP {exc.status}"})
        except http.RequestError:
            log.warning("HEARTBEAT_URL not reachable")
        except Exception as exc:  # The watch thread calls this. It must survive any error.
            log.warning("HEARTBEAT_URL not reachable", extra={"reason": type(exc).__name__})

    def status(self) -> dict[str, Any]:
        now = time.monotonic()
        sweep_limit = max(3 * self.cfg.sweep_minutes * 60, 900)
        checks = {
            "threads_running": all(thread.is_alive() for thread in self.threads),
            "worker_responsive": now - self.worker_beat < WORKER_STALL,
            "sweep_recent": now - self.last_sweep_ok < sweep_limit,
        }
        return {
            "ok": all(checks.values()),
            "checks": checks,
            "last_sweep_seconds_ago": round(now - self.last_sweep_ok),
            "last_full_pass": self.store.meta("last_full") or None,
            "full_pass_running": self.store.meta("full_pending") == "1",
            "queue": len(self._queued),
            "images": self.store.counts(),
            "dry_run": self.cfg.dry_run,
            "version": __version__,
        }

    def healthy(self) -> bool:
        return bool(self.status()["ok"])

    def _watch(self, server: ThreadingHTTPServer) -> None:
        try:
            while not self._stop.wait(TICK):
                http.close_idle()
                self.heartbeat()
                dead = [thread.name for thread in self.threads if not thread.is_alive()]
                stuck = time.monotonic() - self.worker_beat >= WORKER_RESTART
                if dead or stuck:
                    reason = (
                        f"{', '.join(dead)} stopped" if dead else f"one title took over {WORKER_RESTART // 60} minutes"
                    )
                    log.error("exiting so the container restarts", extra={"reason": reason})
                    # Stop before the alert. A failing alert must not keep a broken process running.
                    self.exit_code = 1
                    self.stop()
                    self.worker.notifier.alert("restart", f"Posteryard restarts because {reason}.")
        finally:
            server.shutdown()

    def handler(self) -> type[BaseHTTPRequestHandler]:  # noqa: C901
        service = self
        webhook_path = f"/webhook/{self.cfg.webhook_secret}" if self.cfg.webhook_secret else None

        class Handler(BaseHTTPRequestHandler):
            timeout = 10

            def log_message(self, format: str, *args: Any) -> None:
                """Silent: the request line holds the webhook secret."""

            def _reply(self, code: int, body: dict[str, Any]) -> None:
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:
                path = self.path.split("?")[0]
                if path == "/healthz":
                    status = service.status()
                    self._reply(200 if status["ok"] else 503, status)
                else:
                    self._reply(404, {"error": "not found"})

            def do_HEAD(self) -> None:
                if self.path.split("?")[0] != "/healthz":
                    self.send_response(404)
                else:
                    self.send_response(200 if service.healthy() else 503)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_POST(self) -> None:
                # Do not accept a webhook without a secret. The address would then be open to anyone.
                if webhook_path is None or not hmac.compare_digest(
                    self.path.split("?")[0].encode(), webhook_path.encode()
                ):
                    self._reply(404, {"error": "not found"})
                    return
                raw_length = self.headers.get("Content-Length") or "0"
                length = int(raw_length) if raw_length.isascii() and raw_length.isdigit() else 0
                if not 0 < length <= MAX_BODY:
                    self._reply(413, {"error": "bad size"})
                    return
                try:
                    payload = parse_webhook(self.headers.get("Content-Type", ""), self.rfile.read(length))
                except ValueError:
                    self._reply(400, {"error": "bad payload"})
                    return
                if payload and payload.get("event") in NEW_EVENTS and payload.get("Metadata"):
                    service.enqueue(related_keys(payload["Metadata"]), "webhook")
                elif payload and payload.get("NotificationType") in JELLYFIN_EVENTS:
                    service.item_added(payload.get("ItemId"))
                elif payload and payload.get("Event") in NEW_EVENTS and isinstance(payload.get("Item"), dict):
                    service.item_added(payload["Item"].get("Id"))
                self._reply(200, {"ok": True})

        return Handler

    def banner(self) -> str:
        cfg = self.cfg
        art = [
            "TMDB",
            *(["fanart.tv"] if cfg.fanart_api_key else []),
            *([f"Apple TV ({cfg.regions[0]})"] if cfg.apple_art and cfg.regions else []),
        ]
        extras = [
            *(["status labels"] if cfg.status_labels else []),
            *(["leaving labels from Maintainerr"] if cfg.maintainerr_url else []),
            *(["collection posters"] if cfg.collection_posters else []),
            *(["service collections"] if cfg.service_collections else []),
            *(["Live TV posters"] if self.live_tv is not None else []),
        ]
        services = len(cfg.notify_urls)
        alerts = (
            f"{services} service{'s' if services != 1 else ''}: "
            + ", ".join(EVENT_NAMES[e] for e in Event if e in cfg.notify_events)
            if services
            else "off, NOTIFY_URLS is empty"
        )
        rows = [
            ("Server", f"{self.server.name}, libraries {', '.join(cfg.libraries)}"),
            ("Art", ", ".join(art)),
            ("Region", ", then ".join(cfg.regions) + (f", {cfg.regions_from}" if cfg.regions_from else "")),
            ("Extras", ", ".join(extras) or "none"),
            ("Schedule", f"new items every {cfg.sweep_minutes} min, full check daily at {cfg.daily_at:%H:%M}"),
            ("Alerts", alerts),
            ("Heartbeat", "on" if cfg.heartbeat_url else "off"),
            (
                "Webhook",
                f":{cfg.listen_port} in the container" if cfg.webhook_secret else "off, WEBHOOK_SECRET is empty",
            ),
            ("Data", str(cfg.data_dir)),
            ("Help", hints.DOCS),
        ]
        if cfg.only_rating_keys:
            rows.append(("Only", f"{len(cfg.only_rating_keys)} items from ONLY_RATING_KEYS"))
        if not cfg.text_check:
            rows.append(("Text check", "off, art is not checked for printed titles"))
        if cfg.dry_run:
            rows.append(("Mode", "DRY_RUN, previews only, nothing is uploaded"))
        return logfmt.banner(f"Posteryard {__version__} · Python {platform.python_version()}", rows)

    def drop_old_choices(self) -> None:
        dropped = sum(self.store.drop_choices(family, keep) for family, keep in pipeline.CHOICE_FAMILIES.items())
        if dropped:
            log.info("old cached choices deleted", extra={"rows": dropped})

    def run(self) -> int:
        try:
            server = WebhookServer(("0.0.0.0", self.cfg.listen_port), self.handler())
        except OSError as exc:
            log.error(
                "webhook port unavailable. Stop what uses it or set LISTEN_PORT",
                extra={"port": self.cfg.listen_port, "reason": exc.strerror or str(exc)},
            )
            return 1
        print(self.banner(), flush=True)
        self.drop_old_choices()
        log.info(
            "service ready", extra={"version": __version__, "port": self.cfg.listen_port, "dry_run": self.cfg.dry_run}
        )
        if self.cfg.dry_run:
            log.warning("DRY_RUN is on: posters are saved as previews and not uploaded. Set DRY_RUN=false to upload")
        self.threads = [
            threading.Thread(target=self._work, daemon=True, name="worker"),
            threading.Thread(target=self._schedule, daemon=True, name="schedule"),
        ]
        for thread in self.threads:
            thread.start()

        def stop(signum: int, _frame: object) -> None:
            log.info("shutting down", extra={"signal": signal.Signals(signum).name})
            self.stop()
            threading.Thread(target=server.shutdown, daemon=True).start()

        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        threading.Thread(target=self._watch, args=(server,), daemon=True, name="watch").start()
        server.serve_forever()
        server.server_close()
        deadline = time.monotonic() + STOP_SECONDS
        for thread in self.threads:
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
        ocr.stop()
        # A thread that still writes while Python exits aborts the process.
        deadline = time.monotonic() + OCR_STOP_SECONDS
        for thread in self.threads:
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
        if busy := [thread.name for thread in self.threads if thread.is_alive()]:
            log.warning(
                "stopped before the current title finished. The next sweep or daily check draws it again",
                extra={"threads": ", ".join(busy)},
            )
        return self.exit_code
