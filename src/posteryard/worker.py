import json
import logging
import time
from collections import Counter
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from urllib.parse import urlsplit

from PIL import Image

from posteryard import custom_art, hints, http, memory, ocr, overrides, pipeline, service_collections, titles
from posteryard.config import Config, EpisodeMode
from posteryard.encode import JPEG_QUALITY, jpeg, made_here
from posteryard.maintainerr import Maintainerr
from posteryard.notify import Notifier
from posteryard.server import Item, MediaServer, Target, is_target, label_tag, labels
from posteryard.settings import Settings
from posteryard.sources import Sources
from posteryard.store import Record, Status, Store
from posteryard.tmdb import Tmdb

log = logging.getLogger(__name__)
SUPPORTED = frozenset({"movie", "show", "season", "episode", "collection"})
ALERT_AFTER = 3
LEAVING_CACHE_SECONDS = 600
ITEM_TARGET = "item"
FANART = "fanart.tv"
NOUNS = {"poster": "poster", "art": "background", "thumb": "thumbnail"}


class Outcome(StrEnum):
    GONE = "gone"
    SKIPPED = "skipped"
    UNCHANGED = "unchanged"
    MANUAL = "manual"
    PREVIEW = "preview"
    UPLOADED = "uploaded"
    FAILED = "failed"


@dataclass
class Restored:
    restored: int = 0
    kept: int = 0
    failed: int = 0


@dataclass
class Leaving:
    days: dict[str, date]
    fetched: float


def saved_leaving_days(store: Store) -> dict[str, date]:
    saved = json.loads(store.meta("leaving_days", "{}"))
    return {k: date.fromisoformat(v) for k, v in saved.items()}


class Worker:
    def __init__(
        self, cfg: Config, server: MediaServer, store: Store, notifier: Notifier, tmdb: Tmdb | None = None
    ) -> None:
        self.cfg, self.server, self.store, self.notifier = cfg, server, store, notifier
        self.maintainerr = Maintainerr(cfg.maintainerr_url)
        settings = Settings.from_config(cfg, {}, date.today())
        sources = Sources.from_config(cfg, settings, tmdb=tmdb, state=store)
        self.ctx = pipeline.Context(settings, sources, server)
        self._leaving: Leaving | None = None
        self._rested = True
        self.fresh: list[tuple[str, bytes]] = []
        self._hinted: set[str] = set()
        self._repeats: Counter[str] = Counter()
        self._hints: dict[str, hints.Hint] = {}

    def leaving_days(self) -> dict[str, date]:
        if self._leaving and time.monotonic() - self._leaving.fetched < LEAVING_CACHE_SECONDS:
            return self._leaving.days
        try:
            days = self.maintainerr.action_days()
            self.store.set_meta("leaving_days", json.dumps({k: v.isoformat() for k, v in days.items()}))
            self.notifier.resolve("Maintainerr", "Maintainerr works again.")
        except (http.RequestError, ValueError, RecursionError) as exc:
            log.warning("Maintainerr unavailable, using its last known schedule", extra={"reason": str(exc)})
            self.notifier.alert("Maintainerr", f"Maintainerr is unavailable: {exc}")
            days = saved_leaving_days(self.store)
        self._leaving = Leaving(days, time.monotonic())
        return days

    def report_repeats(self) -> None:
        """Call when the queue is empty. The next failure of each kind shows its hint again."""
        for kind, count in sorted(self._repeats.items()):
            log.warning("more titles failed the same way", extra={"error_type": kind, "titles": count})
        self._repeats.clear()
        self._hinted.clear()

    def rest(self) -> None:
        if not self._rested:
            self.ctx.sources.forget()
            self.ctx.measures.forget()
            memory.release()
            self._rested = True
        ocr.close_idle()

    def allowed(self, item: Item) -> bool:
        if item.get("type") not in SUPPORTED:
            return False
        if item.get("type") == "collection" and not (
            self.cfg.collection_posters
            or (self.cfg.service_collections and service_collections.MANAGED_LABEL in labels(item))
        ):
            return False
        section = item.get("librarySectionTitle")
        if section not in self.cfg.libraries and item.get("type") != "collection":
            return False
        return self.in_scope(item)

    def in_scope(self, item: Item) -> bool:
        only = self.cfg.only_rating_keys
        related = {str(item.get(k, "")) for k in ("ratingKey", "parentRatingKey", "grandparentRatingKey")}
        return not only or bool(only & related)

    def process(self, rating_key: str, *, force: bool = False) -> Outcome:  # noqa: C901, PLR0912
        self._rested = False
        self.fresh = []
        self.ctx.sources.apple_unavailable = False
        title, kind = rating_key, ""
        try:
            item = self.server.item(rating_key)
            if item is None:
                self._confirm_server()
                self.store.forget(rating_key)
                self.store.reset_override(rating_key)
                self.store.drop_uploads(rating_key)
                return Outcome.GONE
            if not self.allowed(item) or overrides.IGNORE_LABEL in labels(item):
                self.store.forget_target(rating_key, ITEM_TARGET)
                return Outcome.SKIPPED
            title, kind = str(item.get("title", rating_key)), str(item.get("type"))
            self.ctx.settings.action_days = self.leaving_days()
            self.ctx.settings.today = date.today()
            redo_poster = self._follow_labels(item)
            poster = self.store.get(rating_key, "poster")
            if redo_poster and poster is not None and poster.status == Status.MANUAL:
                # The label is used up. A failed run must still redraw on the retry.
                self.store.forget_target(rating_key, "poster")
            if item.get("type") == "episode" and self.cfg.episodes == EpisodeMode.OFF:
                self._restore(item, "thumb")
            self.ctx.sources.apple_dropped = False
            self.ctx.sources.fanart_reached = False
            try:
                outcomes = self._apply_all(item, force, redo_poster)
            except http.RequestError:
                if not self.ctx.sources.retry_without_apple():
                    raise
                outcomes = self._apply_all(item, force, redo_poster)
            for cause in (self.server.name, "TMDB", *([FANART] if self.ctx.sources.fanart_reached else [])):
                self.notifier.resolve(cause, f"{cause} works again.")
        except pipeline.UnmatchedError as exc:
            self.store.forget_target(rating_key, ITEM_TARGET)
            level = logging.INFO if kind in ("movie", "show") else logging.DEBUG
            log.log(
                level,
                f"not matched to TMDB, match it in {self.server.name} to get a poster",
                extra={"title": title, "reason": str(exc)},
            )
            return Outcome.SKIPPED
        except ocr.StoppedError:
            log.info("stopped while reading text. The next sweep or daily check draws it again", extra={"title": title})
            return Outcome.SKIPPED
        except (http.RequestError, pipeline.NotFoundError, custom_art.ArtError, OSError, ValueError) as exc:
            self._failed(rating_key, title, exc)
            return Outcome.FAILED
        except Exception as exc:
            log.exception("unexpected error", extra={"title": title, "key": rating_key})
            self._failed(rating_key, title, exc)
            return Outcome.FAILED
        self.store.forget_target(rating_key, ITEM_TARGET)
        for outcome in (Outcome.UPLOADED, Outcome.PREVIEW, Outcome.MANUAL, Outcome.UNCHANGED):
            if outcome in outcomes:
                return outcome
        return Outcome.SKIPPED

    def _apply_all(self, item: Item, force: bool, redo_poster: bool) -> list[Outcome]:
        return [
            self._apply(plan, item, (force or redo_poster) and plan.target == "poster")
            for plan in pipeline.plan_item(self.ctx, item)
        ]

    def set_custom(self, rating_key: str, image: Image.Image) -> Outcome:
        path = custom_art.save(image, self.cfg.data_dir, rating_key)
        self.store.set_custom(rating_key, str(path), overrides.FROM_COMMAND)
        return self.process(rating_key, force=True)

    def next_art(self, rating_key: str) -> Outcome:
        item = self.server.item(rating_key)
        if item is None:
            raise pipeline.NotFoundError(f"{self.server.name} has no item {rating_key}")
        self._skip(rating_key, self._current_art(item))
        return self.process(rating_key, force=True)

    def reset_art(self, rating_key: str) -> Outcome:
        self.store.reset_override(rating_key)
        return self.process(rating_key, force=True)

    def restore_all(self) -> Restored:
        """Give every uploaded image back, also while DRY_RUN is on.

        Images changed by hand are left as they are and keep their record. A failed item keeps its record, so a second
        run retries it. An item without a selected image is restored again: a run that stopped halfway leaves it so.
        An upload that was stopped halfway is restored too. An upload whose record was forgotten is found in `uploads`.
        """
        counts = Restored()
        records = {(r.rating_key, r.target): r for r in self.store.with_upload()}
        for key, name in sorted(records.keys() | self.store.upload_targets()):
            if not is_target(name):
                continue
            target, record = name, records.get((key, name))
            title = record.title if record else key
            try:
                item = self.server.item(key)
                if item is None:
                    self._confirm_server()
                    self.store.forget_target(key, target)
                    continue
                selected = self.server.selected(key, target)
                ours = selected is not None and self.store.is_upload(key, target, selected)
                if record is not None:
                    ours = ours or selected in (record.image_key, None) or record.status == Status.UPLOADING
                ours = ours or (selected is not None and self.server.still_ours(item, target))
                if ours:
                    self.server.restore(item, target, self.store.original(key, target))
                    self.store.forget_target(key, target)
                    counts.restored += 1
                elif record is not None:
                    self.store.manual(key, target, record.title)
                    counts.kept += 1
            except Exception as exc:  # One malformed answer must not stop the other titles.
                log.warning(f"{NOUNS[target]} not restored", extra={"title": title, "reason": str(exc)})
                counts.failed += 1
        return counts

    def _confirm_server(self) -> None:
        """A proxy answers 404 while the server behind it is down. Only the server itself can say a title is gone."""
        known, current = self.store.meta("server"), self.server.server_id()
        if known and known != current:
            raise http.RequestError(f"{self.server.name} answered as another server", self.server.url)

    def _current_art(self, item: Item) -> str:
        poster = next((p for p in pipeline.plan_item(self.ctx, item) if p.target == "poster"), None)
        if poster is None:
            raise pipeline.NotFoundError(f"{item.get('title')} has no poster to replace")
        return str(poster.inputs["art"])

    def _skip(self, key: str, art: str) -> None:
        if art.startswith(custom_art.FILE_PREFIX):
            self.store.reset_override(key)
        else:
            self.store.add_skip(key, art)

    def _restore(self, item: Item, target: Target) -> None:
        key = str(item["ratingKey"])
        record = self.store.get(key, target)
        if record is None:
            return
        if record.status == Status.MANUAL:
            return
        if record.status in (Status.UPLOADED, Status.UPLOADING):
            if self.cfg.dry_run:
                return
            if record.status != Status.UPLOADING and self._changed_by_hand(item, target, record):
                self.store.manual(key, target, record.title)
                log.info(f"{NOUNS[target]} changed by hand, left alone", extra={"title": item.get("title")})
                return
            self.server.restore(item, target, self.store.original(key, target))
            log.info(f"{NOUNS[target]} restored", extra={"title": item.get("title")})
        self.store.forget_target(key, target)

    def _follow_labels(self, item: Item) -> bool:
        key, tags = str(item["ratingKey"]), labels(item)
        redo = False
        if item.get("type") == "collection":
            return redo
        if (next_tag := label_tag(item, overrides.NEXT_LABEL)) and self.cfg.dry_run:
            log.info("next art label left alone while DRY_RUN is on", extra={"title": item.get("title")})
        elif next_tag and item.get("type") == "episode":
            self.server.remove_label(item, next_tag)
            self.store.unlabel(overrides.NEXT_LABEL, key)
            log.info("next art label removed, an episode has one still", extra={"title": item.get("title")})
        elif next_tag:
            art = self._current_art(item)
            # Remove the label before saving the skip. A retry after a failed removal must not skip twice.
            self.server.remove_label(item, next_tag)
            self.store.unlabel(overrides.NEXT_LABEL, key)
            self._skip(key, art)
            log.info("switching to the next art", extra={"title": item.get("title")})
            redo = True
        current = self.store.override(key)
        if overrides.CUSTOM_LABEL in tags:
            selected = self.server.selected(key, "poster")
            if selected and not self.store.is_upload(key, "poster", selected):
                data = self.server.poster_bytes(item)
                if made_here(data):
                    return redo
                path = str(custom_art.save(custom_art.decode(data), self.cfg.data_dir, key))
                if current is None or current.custom != path:
                    self.store.set_custom(key, path, overrides.FROM_LABEL)
                    log.info("custom art taken from the server", extra={"title": item.get("title")})
                    redo = True
        elif current is not None and current.from_label:
            self.store.reset_override(key)
            log.info("custom art label removed, back to automatic art", extra={"title": item.get("title")})
            redo = True
        return redo

    def _save_preview(self, plan: pipeline.Plan, image: Image.Image, record: Record | None) -> None:
        folder, key, target = self.cfg.preview_dir, plan.rating_key, plan.target
        folder.mkdir(parents=True, exist_ok=True)
        name = titles.preview_name(key, target, plan.name)
        for old in {f"{key}-{target}.jpg", titles.preview_name(key, target, record.title if record else "")} - {name}:
            (folder / old).unlink(missing_ok=True)
        image.convert("RGB").save(folder / name, quality=JPEG_QUALITY)

    def _retitle_preview(self, plan: pipeline.Plan, record: Record) -> None:
        key, target = plan.rating_key, plan.target
        old = self.cfg.preview_dir / titles.preview_name(key, target, record.title)
        if old.exists():
            old.replace(self.cfg.preview_dir / titles.preview_name(key, target, plan.name))
        self.store.retitle(key, target, plan.name)

    def _apply(self, plan: pipeline.Plan, item: Item, force: bool) -> Outcome:  # noqa: C901
        key, target, noun = plan.rating_key, plan.target, NOUNS[plan.target]
        record = self.store.get(key, target)
        uploaded = record is not None and (
            record.status == Status.UPLOADING
            or (record.status in (Status.UPLOADED, Status.FAILED) and bool(record.image_key))
        )
        if record and not force:
            if record.status == Status.MANUAL:
                return Outcome.MANUAL
            # An empty fingerprint is a failed lock. A server refresh before the retry is not a change by hand.
            pending = record.status == Status.UPLOADING and self._chosen_during_retry(item, target, record)
            if pending or (
                record.status == Status.UPLOADED and record.fingerprint and self._changed_by_hand(item, target, record)
            ):
                if not self.cfg.dry_run:
                    self.store.manual(key, target, plan.name)
                log.info(f"{noun} changed by hand, left alone", extra={"title": plan.name})
                return Outcome.MANUAL
        done = (Status.PREVIEW, Status.UPLOADED) if self.cfg.dry_run else (Status.UPLOADED,)
        if record and record.status in done and record.fingerprint == plan.fingerprint and not force:
            if self.cfg.dry_run and record.status == Status.PREVIEW and record.title != plan.name:
                self._retitle_preview(plan, record)
            return Outcome.UNCHANGED
        if self.ctx.sources.apple_unavailable and not force and record and record.status == Status.UPLOADED:
            # An empty fingerprint is a failed lock. The caller drops the retry after this outcome.
            if not record.fingerprint and not self.cfg.dry_run:
                self.server.lock(item, target)
                self.store.uploaded(key, target, plan.name, plan.fingerprint, record.image_key)
            log.info(f"{noun} kept while Apple TV art is unavailable", extra={"title": plan.name})
            return Outcome.UNCHANGED
        image = plan.draw()
        if self.cfg.dry_run:
            self._save_preview(plan, image, record)
            # Keep the record of an upload. Going live again must still see posters changed by hand.
            if not uploaded:
                self.store.previewed(key, target, plan.name, plan.fingerprint)
            log.info(f"{noun} preview saved", extra={"title": plan.name, "using": "; ".join(plan.notes)})
            return Outcome.PREVIEW
        # Check before the mark. Restore treats a marked target as ours and deletes the image the server shows.
        self.server.check_upload(key, target)
        data = jpeg(image)
        self._remember_shown(key, target, record)
        # Mark the upload before it starts. A container killed during it must not look like a change by hand.
        self.store.uploading(key, target, plan.name)
        image_key = self.server.upload(key, target, data)
        try:
            self.server.lock(item, target)
        except http.RequestError:
            # The empty fingerprint makes the retry upload and lock again. A server refresh replaces an unlocked image.
            self.store.uploaded(key, target, plan.name, "", image_key)
            raise
        self.store.uploaded(key, target, plan.name, plan.fingerprint, image_key)
        log.info(f"{noun} uploaded", extra={"title": plan.name, "using": "; ".join(plan.notes)})
        if target == "poster" and record is None:
            self.fresh.append((plan.name, data))
        return Outcome.UPLOADED

    def _changed_by_hand(self, item: Item, target: Target, record: Record) -> bool:
        return self.server.selected(str(item["ratingKey"]), target) != record.image_key and not self._adopt_tag(
            item, target, record
        )

    def _chosen_during_retry(self, item: Item, target: Target, record: Record) -> bool:
        """An upload stopped halfway can be selected already. Plex gives no way to tell one upload from another."""
        key = str(item["ratingKey"])
        selected = self.server.selected(key, target)
        original = self.store.original(key, target)
        if not selected or original is None or selected in (record.image_key, original):
            return False
        if selected.startswith("upload://") or self.store.is_upload(key, target, selected):
            return False
        return not self.server.still_ours(item, target)

    def _adopt_tag(self, item: Item, target: Target, record: Record) -> bool:
        """Jellyfin and Emby tags follow the file's time. A restored backup changes them with no change by hand."""
        key = str(item["ratingKey"])
        selected = self.server.selected(key, target)
        if selected is None or not self.server.still_ours(item, target):
            return False
        self.store.uploaded(key, target, record.title, record.fingerprint, selected)
        return True

    def _remember_shown(self, key: str, target: Target, record: Record | None) -> None:
        """An upload stopped halfway, or a refresh of an unlocked upload, is not the image shown before."""
        if record is not None and (
            record.status == Status.UPLOADING or (record.status == Status.UPLOADED and not record.fingerprint)
        ):
            return
        shown = self.server.selected(key, target)
        if shown and not self.store.is_upload(key, target, shown):
            self.store.set_original(key, target, shown)

    def _failed(self, rating_key: str, title: str, exc: Exception) -> None:
        failures = self.store.failed(rating_key, ITEM_TARGET, title, str(exc))
        found = hints.explain(exc, self.server.name, self.server.url)
        reason = hints.short_reason(exc, found)
        fields: dict[str, object] = {"title": title, "key": rating_key, "attempt": failures}
        if found is None:
            log.warning("item failed", extra={**fields, "reason": reason})
        elif found.kind not in self._hinted:
            self._hinted.add(found.kind)
            self._hints[found.kind] = found
            log.warning("item failed", extra={**fields, "error_type": found.kind, "reason": reason, "hint": found.text})
        elif found.shared:
            self._repeats[found.kind] += 1
            log.debug("item failed", extra={**fields, "error_type": found.kind, "reason": reason})
        else:
            log.warning("item failed", extra={**fields, "error_type": found.kind, "reason": reason})
        if found is not None:
            log.debug("failure detail", extra={"title": title, "reason": str(exc)})
        if failures >= ALERT_AFTER:
            advice = f" {found.text}. Help: {hints.DOCS}" if found else ""
            self.notifier.alert(_upstream(exc, self.server), f"{title} failed {failures} times: {reason}.{advice}")


def _upstream(exc: Exception, server: MediaServer) -> str:
    if isinstance(exc, pipeline.NotFoundError):
        return "missing artwork"
    if isinstance(exc, http.RequestError):
        host = urlsplit(exc.url).hostname or ""
        if host == urlsplit(server.url).hostname:
            return server.name
        if host.endswith("themoviedb.org") or host.endswith("tmdb.org"):
            return "TMDB"
        if host == "fanart.tv" or host.endswith(".fanart.tv"):
            return FANART
    return "rendering"
