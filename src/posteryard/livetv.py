"""Posters for the shows and movies in a Live TV guide, uploaded to the guide itself.

Plex rebuilds guide entries on every guide refresh and selects the guide's own image again. It keeps the uploaded
image, so after a refresh the stored upload is selected again without uploading it twice. Jellyfin keeps an upload
on an airing until the guide changes that airing, and has one item per airing, so each airing gets the poster.
"""

import hashlib
import json
import logging
import re
import time
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from functools import lru_cache, partial
from pathlib import Path
from typing import Any

import urllib3
from PIL import Image

from posteryard import http, pipeline
from posteryard.encode import JPEG_QUALITY, jpeg
from posteryard.render import designs, livetv
from posteryard.server import Airing, GuideServer
from posteryard.store import GuideRecord, Store
from posteryard.titles import plain, slug
from posteryard.tmdb import Kind, open_image

log = logging.getLogger(__name__)
WINDOW_SECONDS = 4 * 86400
CHECK_SECONDS = 86400
RETRY_SECONDS = 3600
FORGET_SECONDS = 14 * 86400
MATCH_PREFIX = "livetv-match:"
UPLOADING = "uploading:"
MATCH_HIT_SECONDS = 30 * 86400
MATCH_MISS_SECONDS = 7 * 86400
# Several exact matches: the most voted one wins only with this many times the votes of the next.
VOTE_LEAD = 3
# The zero-width non-joiner stays: Persian needs it.
SYMBOLS = re.compile("[\ufe0e\ufe0f\u200d]")
# Modifier symbols Inter draws. Any other one, such as a skin tone, moves the title to a fallback font.
ACCENTS = frozenset("^`\u00a8\u00af\u00b4\u00b8\u02d8\u02d9\u02da\u02db\u02dc\u02dd")
ACCENT_APOSTROPHE = re.compile(r"(?<=\w)[\u00b4`](?=\w)")
LOGO_CACHE = 16
MAX_NETWORK_FAILURES = 3
HTTP_NOT_FOUND = 404
PROBES = 3
CONFIRMED = frozenset({"uploaded", "unchanged", "selected again"})
# Plex's own guide comes with artwork. Only a TMDB poster replaces it.
OWN_ART = ("tv.plex.providers.epg.cloud:",)


class LeftAloneError(Exception):
    pass


@dataclass(frozen=True)
class GuideShow:
    provider: str
    key: str
    kind: Kind
    title: str
    channel: str
    logo: str
    picture: str
    guid: str = ""
    targets: tuple[str, ...] = ()
    # The guide's picture before shared pictures are dropped. Stored, so a later run can count its users.
    guide_picture: str = ""
    year: int | None = None

    def record_key(self, target: str) -> str:
        return f"{self.provider}/{target}"


def shown(text: str) -> str:
    """A guide title as drawn: without emoji, which the fonts lack, and with single spaces.

    An accent between letters becomes an apostrophe. Guides write "Grey\u00b4s" for "Grey's"."""
    text = ACCENT_APOSTROPHE.sub("\u2019", text)
    kept = "".join(ch for ch in SYMBOLS.sub("", text) if _drawn(ch))
    return " ".join(kept.split()) or " ".join(text.split())


def _drawn(ch: str) -> bool:
    category = unicodedata.category(ch)
    return category not in ("So", "Cs") and (category != "Sk" or ch in ACCENTS)


def without_notes(text: str) -> str:
    """The title without trailing notes in brackets, such as "(Tekrar)" or "[HD]". Linear in the title length."""
    end, cut = len(text.rstrip()), None
    while end and text[end - 1] in ")]":
        opener, i = None, end - 2
        while i >= 0 and text[i] not in ")]":
            if text[i] in "([":
                opener = i
            i -= 1
        if opener is None:
            break
        while opener and text[opener - 1].isspace():
            opener -= 1
        cut = end = opener
    return text if cut is None else text[:cut]


def norm(text: str) -> str:
    return plain(without_notes(text))


def _web(url: str) -> bool:
    return url.startswith(("http://", "https://"))


def guide_shows(
    provider: str, airings: Iterable[Airing], remembered: Callable[[str], str] = lambda _: ""
) -> list[GuideShow]:
    """One entry per show or movie. A picture that several shows share is a channel image, not the show's own.

    Plex keeps one entry for a title on several channels, so its one poster gets no channel logo.
    `remembered` gives the guide picture stored for a record key. Plex shows an upload in place of the picture.
    """
    shows: dict[str, GuideShow] = {}
    users: dict[str, set[str]] = {}
    channels: dict[str, set[str]] = {}
    for airing in airings:
        movie = airing.get("type") == "movie"
        key = str((airing.get("ratingKey") if movie else airing.get("grandparentRatingKey")) or "")
        title = str((airing.get("title") if movie else airing.get("grandparentTitle")) or "")
        if not key or not title:
            continue
        media = (airing.get("Media") or [{}])[0]
        logo = str(media.get("channelThumb") or "")
        thumb = str((airing.get("thumb") if movie else airing.get("grandparentThumb")) or "")
        target = str(airing.get("targetKey") or key)
        picture = thumb if _web(thumb) and thumb != logo else ""
        if thumb.startswith("/"):
            picture = remembered(f"{provider}/{target}")
        if picture:
            # The same show on several channels has one key per channel on Jellyfin. Its title is the same.
            users.setdefault(picture, set()).add(norm(title) or key)
        channels.setdefault(key, set()).add(str(media.get("channelCallSign") or media.get("channelTitle") or ""))
        if key not in shows:
            channel = str(media.get("channelCallSign") or media.get("channelTitle") or "")
            guid = str((airing.get("guid") if movie else airing.get("grandparentGuid")) or "")
            kind: Kind = "movie" if movie else "tv"
            # An episode's year is when it aired, not when the show began. Only a movie's year names the film.
            year = airing.get("year") if movie and isinstance(airing.get("year"), int) else None
            shows[key] = GuideShow(provider, key, kind, title, channel, logo, picture, guid, (target,), picture, year)
        else:
            known = shows[key]
            targets = known.targets if target in known.targets else (*known.targets, target)
            picture = known.picture or picture
            shows[key] = replace(known, picture=picture, targets=targets, guide_picture=picture)
    return [
        replace(
            show,
            picture="" if show.picture and len(users[show.picture]) > 1 else show.picture,
            logo="" if len(channels[key]) > 1 else show.logo,
        )
        for key, show in shows.items()
    ]


def _released(result: Mapping[str, Any]) -> int | None:
    found = str(result.get("release_date") or result.get("first_air_date") or "")[:4]
    return int(found) if found.isdigit() else None


def _origin(url: str) -> tuple[str | None, str | None, int | None]:
    parts = urllib3.util.parse_url(url)
    return parts.scheme, parts.host, parts.port or {"http": 80, "https": 443}.get(parts.scheme or "")


def fetch_image(url: str, server: str = "") -> Image.Image:
    """Only the media server at `server` may be on this machine. Guide content names every other host."""
    if not _web(url):
        raise ValueError(f"not a web address: {url}")
    untrusted = not server or _origin(url) != _origin(server)
    return open_image(http.request("GET", url, timeout=60, untrusted=untrusted))


class LiveTv:
    def __init__(  # noqa: PLR0913
        self,
        server: GuideServer,
        store: Store,
        ctx: pipeline.Context,
        *,
        dry_run: bool,
        preview_dir: Path,
        fetch: Callable[[str], Image.Image] | None = None,
    ) -> None:
        self.server, self.store, self.ctx = server, store, ctx
        self.dry_run, self.preview_dir = dry_run, preview_dir
        self._fetch = fetch or partial(fetch_image, server=server.url)
        self._outage = False
        self._unreadable: dict[str, bool] = {}
        self._degraded: set[str] = set()
        self._confirmed: list[str] = []
        self._cycle: dict[str, int] | None = None
        self._done: set[str] = set()
        self._tally: Counter[str] = Counter()
        self._retry = False
        self.now: Callable[[], float] = time.time

    def due(self, now: float | None = None) -> bool:
        now = self.now() if now is None else now
        known = json.loads(self.store.meta("livetv_refreshed", "{}"))
        current = {g.provider: g.refreshed_at for g in self.server.guides()}
        checked = float(self.store.meta("livetv_checked", "0"))
        return (
            current != known
            or now - checked >= CHECK_SECONDS
            or self.store.meta("livetv_dry_run", "") != str(self.dry_run)
            or (not self.dry_run and self._upload_gone())
        )

    def _upload_gone(self) -> bool:
        """Plex deletes all guide uploads at once when it cleans bundles. Checking a few in turn is enough."""
        keys: list[str] = json.loads(self.store.meta("livetv_confirmed", "[]"))
        if not keys:
            return False
        start = int(self.store.meta("livetv_probe", "0")) % len(keys)
        picked = [keys[(start + i) % len(keys)] for i in range(min(PROBES, len(keys)))]
        self.store.set_meta("livetv_probe", str(start + len(picked)))
        for key in picked:
            record = self.store.guide(key)
            if record is None:
                continue
            provider, _, target = record.key.partition("/")
            try:
                images = self.server.guide_images(provider, target)
            except http.HttpError as exc:
                if exc.status == HTTP_NOT_FOUND:
                    continue
                raise
            if record.image_key not in {str(image.get("ratingKey")) for image in images}:
                log.info("a live TV poster is gone from the server, checking the guide", extra={"title": record.title})
                return True
        return False

    def run(self, now: float | None = None, tick: Callable[[], bool] = lambda: True) -> Counter[str]:
        """`tick` runs before each show. When it returns False, the run stops; the next run goes on from there."""
        now = self.now() if now is None else now
        guides = self.server.guides()
        refreshed = {g.provider: g.refreshed_at for g in guides}
        if refreshed != self._cycle:
            self._cycle, self._done, self._tally, self._confirmed = refreshed, set(), Counter(), []
            self._retry = False
        fetch = lru_cache(maxsize=LOGO_CACHE)(self._fetch)
        tally = self._tally
        failures = 0
        for guide in guides:
            airings = self.server.guide_airings(guide.provider, int(now), int(now + WINDOW_SECONDS))
            shows = guide_shows(guide.provider, airings, self._remembered_picture)
            self._unreadable = {}
            self._degraded = set()
            for show in shows:
                done = show.record_key(show.key)
                if done in self._done:
                    continue
                if not tick():
                    return tally
                result = self.apply(show, fetch)
                tally.update(result)
                self._retry = self._retry or (self._outage and result["failed"] > 0)
                self._done.add(done)
                failures = failures + 1 if self._outage else 0
                if failures >= MAX_NETWORK_FAILURES:
                    log.warning("live TV run stopped after repeated network failures, the next run goes on")
                    return tally
            self.store.guide_seen([show.record_key(t) for show in shows for t in show.targets], now)
        self.store.guide_drop_unseen(now - FORGET_SECONDS)
        self.store.set_meta("livetv_refreshed", json.dumps(refreshed))
        self.store.set_meta("livetv_checked", str(now - CHECK_SECONDS + RETRY_SECONDS if self._retry else now))
        self.store.set_meta("livetv_confirmed", json.dumps(self._confirmed))
        self._cycle, self._done, self._tally, self._confirmed = None, set(), Counter(), []
        self._retry = False
        self.store.set_meta("livetv_dry_run", str(self.dry_run))
        log.info("live TV posters checked", extra={k.replace(" ", "_"): v for k, v in sorted(tally.items())})
        return tally

    def _remembered_picture(self, record_key: str) -> str:
        record = self.store.guide(record_key)
        return record.picture if record else ""

    def apply(self, show: GuideShow, fetch: Callable[[str], Image.Image]) -> Counter[str]:
        first = self.store.guide(show.record_key(show.targets[0])) if show.targets else None
        self._outage = False
        self.ctx.sources.apple_unavailable = False
        try:
            plan = self.plan(show, fetch)
            if self.dry_run:
                return Counter([self._preview(show, plan, first)])
        except LeftAloneError:
            return Counter({"left alone": len(show.targets)})
        except (http.RequestError, pipeline.NotFoundError, OSError, ValueError) as exc:
            log.warning("live TV poster failed", extra={"title": show.title, "reason": str(exc)})
            self._outage = isinstance(exc, http.RequestError) and http.temporary(exc)
            return Counter({"failed": len(show.targets)})
        tally: Counter[str] = Counter()
        drawn: list[bytes] = []
        for index, target in enumerate(show.targets):
            try:
                outcome, direct = self._apply_target(show, target, plan, drawn)
            except (http.RequestError, pipeline.NotFoundError, OSError, ValueError) as exc:
                log.warning("live TV poster failed", extra={"title": show.title, "reason": str(exc)})
                if isinstance(exc, http.RequestError) and http.temporary(exc):
                    self._outage = True
                    tally["failed"] += len(show.targets) - index
                    break
                tally["failed"] += 1
                continue
            tally[outcome] += 1
            record = self.store.guide(show.record_key(target))
            if outcome in CONFIRMED and direct and record and self.server.guide_keeps(record.image_key):
                self._confirmed.append(record.key)
        if tally["uploaded"]:
            log.info("live TV poster uploaded", extra={"title": show.title, "using": "; ".join(plan.notes)})
        return tally

    def _apply_target(self, show: GuideShow, target: str, plan: pipeline.Plan, drawn: list[bytes]) -> tuple[str, bool]:
        """The outcome, and whether the target itself reaches the entry. The record stays under the target."""
        where = self.server.guide_target(show.provider, target, show.guid)
        if where is None:
            log.info("the server returns another guide entry for this title, skipped", extra={"title": show.title})
            return "skipped", False
        return self._apply_at(show, target, where, plan, drawn), where == target

    def _apply_at(self, show: GuideShow, target: str, where: str, plan: pipeline.Plan, drawn: list[bytes]) -> str:
        record = self.store.guide(show.record_key(target))
        images = self.server.guide_images(show.provider, where)
        selected = next((str(i.get("ratingKey")) for i in images if i.get("selected")), "")
        ours = record.image_key if record else ""
        uploading = ours.startswith(UPLOADING)
        ours = ours.removeprefix(UPLOADING)
        if not uploading and self.server.guide_by_hand(selected, ours):
            return "manual"
        stored = {str(i.get("ratingKey")) for i in images}
        if record and ours in stored and record.fingerprint == plan.fingerprint:
            if selected == ours:
                return "unchanged"
            self.server.guide_select(show.provider, where, ours)
            return "selected again"
        if ours and (show.key in self._degraded or self.ctx.sources.apple_unavailable):
            return "kept"
        if not drawn:
            drawn.append(jpeg(plan.draw()))
        if self.server.guide_target(show.provider, where, show.guid) != where:
            return "skipped"
        key = show.record_key(target)
        # Mark the upload before it starts. A container stopped during it must not look like a change by hand.
        self.store.guide_uploaded(key, show.title, "", UPLOADING + ours, show.guide_picture)
        image_key = self.server.guide_upload(show.provider, where, drawn[0])
        self.store.guide_uploaded(key, show.title, plan.fingerprint, image_key, show.guide_picture)
        return "uploaded"

    def _preview(self, show: GuideShow, plan: pipeline.Plan, record: GuideRecord | None) -> str:
        if record and record.fingerprint == plan.fingerprint:
            return "unchanged"
        self.preview_dir.mkdir(parents=True, exist_ok=True)
        name = slug(show.title, 40) or "show"
        digest = hashlib.sha1(show.record_key(show.key).encode(), usedforsecurity=False).hexdigest()[:8]
        path = self.preview_dir / f"livetv-{name}-{digest}.jpg"
        plan.draw().convert("RGB").save(path, quality=JPEG_QUALITY)
        # Keep the record of an upload. Going live again must still know which poster is Posteryard's.
        if show.targets and not (record and record.image_key):
            self.store.guide_uploaded(
                show.record_key(show.targets[0]), show.title, plan.fingerprint, "", show.guide_picture
            )
        log.info("live TV preview saved", extra={"title": show.title, "using": "; ".join(plan.notes)})
        return "preview"

    def match(self, show: GuideShow) -> int | None:
        """A TMDB id only for an exact title match. A near match is never used."""
        name = norm(show.title)
        if not name:
            return None
        cache_key = f"{MATCH_PREFIX}{show.kind}:{name}" + (f":{show.year}" if show.year else "")
        hit = self.store.get_choice(cache_key)
        if hit is not None:
            found = int(hit.get("id") or 0)
            if self.now() - float(hit.get("at") or 0) < (MATCH_HIT_SECONDS if found else MATCH_MISS_SECONDS):
                return found or None
        results = self.ctx.sources.tmdb.search(show.kind, without_notes(show.title).strip())
        label, original = ("title", "original_title") if show.kind == "movie" else ("name", "original_name")
        exact = [
            r
            for r in results
            if r.get("id") and name in {norm(str(r.get(label) or "")), norm(str(r.get(original) or ""))}
        ]
        # Release years differ by country. Allow one year either way.
        dated = [r for r in exact if show.year and abs((_released(r) or 0) - show.year) <= 1]
        exact = dated if show.year else exact
        exact.sort(key=lambda r: -int(r.get("vote_count") or 0))
        lead = len(exact) == 1 or (
            len(exact) > 1
            and int(exact[0].get("vote_count") or 0) >= VOTE_LEAD * max(1, int(exact[1].get("vote_count") or 0))
        )
        found = int(exact[0]["id"]) if exact and lead else 0
        self.store.put_choice(cache_key, {"id": found, "at": self.now()})
        return found or None

    def _image(self, fetch: Callable[[str], Image.Image], url: str, show: GuideShow, what: str) -> Image.Image | None:
        """An image the poster cannot use, such as an SVG logo or a broken link, is left out instead of failing."""
        if not url:
            return None
        if url in self._unreadable:
            if self._unreadable[url]:
                self._degraded.add(show.key)
            return None
        try:
            image = fetch(url)
            return livetv.logo_mark(image) if what == "logo" else livetv.guide_picture(image)
        except (http.RequestError, OSError, ValueError) as exc:
            self._unreadable[url] = isinstance(exc, http.RequestError) and http.temporary(exc)
            if self._unreadable[url]:
                self._degraded.add(show.key)
                self._outage = True
            log.warning(
                f"{what} could not be read, posters are made without it",
                extra={"channel": show.channel, "url": http.redact(url), "reason": str(exc)},
            )
            return None

    def plan(self, show: GuideShow, fetch: Callable[[str], Image.Image]) -> pipeline.Plan:
        """Use `fetch` for channel logos only. Its cache holds full images."""
        key = show.record_key(show.key)
        mark = self._image(fetch, show.logo, show, "logo")
        logo = show.logo if mark is not None else ""
        base = {"live": livetv.LIVE_VERSION, "title": show.title}
        own_art = show.provider.startswith(OWN_ART)
        placeholder = norm(show.title) == norm(show.channel)
        tid = None if placeholder else self.match(show)
        plan: pipeline.Plan | None = None
        if tid is not None:
            name = shown(without_notes(show.title)) or shown(show.title)
            try:
                plan = pipeline.live_poster(self.ctx, show.kind, tid, key, name)
            except pipeline.NotFoundError as exc:
                log.debug("live TV show has no TMDB art", extra={"title": show.title, "reason": str(exc)})
        if plan is None and own_art:
            raise LeftAloneError(show.title)
        use_picture = plan is None and not placeholder
        picture = self._image(self._fetch, show.picture, show, "guide picture") if use_picture else None
        text = shown(show.title)
        written = pipeline.written_title(text)
        if plan is None and picture is not None:
            plan = pipeline.Plan(
                key, "poster", show.title, {**base, **written, "design": "live-picture", "picture": show.picture},
                lambda: livetv.picture_card(picture, designs.text_logo(text, rows=3)),
                [f"picture from the guide {http.redact(show.picture)}"],
            )  # fmt: skip
        if plan is None:
            return pipeline.Plan(
                key, "poster", show.title,
                {**base, **written, "design": "live-frosted" if logo else "live-title", "logo": logo},
                lambda: livetv.title_card(mark, designs.text_logo(text, rows=3)),
                [f"channel logo {http.redact(logo)}" if logo else "no channel logo"],
            )  # fmt: skip
        plan.inputs.update(live=livetv.LIVE_VERSION, channel_logo=logo)
        if mark is not None:
            draw = plan.draw
            plan.draw = lambda: livetv.with_channel(draw(), mark)
        return plan
