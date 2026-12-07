import logging
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from functools import lru_cache
from typing import Any, Protocol, cast

from PIL import Image

from posteryard import apple, custom_art, http, ocr, services
from posteryard.artwork import UNCHECKED, ChoiceCache, MemoryChoices, Picked, Picker
from posteryard.automarks import AutoMarks
from posteryard.config import Config
from posteryard.fanart import Fanart, FanartImages, is_fanart
from posteryard.overrides import Override
from posteryard.render.layers import preferred_family
from posteryard.settings import Settings
from posteryard.tmdb import ImageRef, Images, Kind, RegionOffers, ShowSeasons, Tmdb, open_image

log = logging.getLogger(__name__)
TITLE_CACHE_SECONDS = 600
APPLE_ART_DAYS = 30
APPLE_RETRY_SECONDS = 3600
LOOKUP_SIZE = 4096
# Downloaded images held in memory. Unbounded, a long-running service runs out of memory.
FETCH_CACHE = 8
FIND_RETRY = timedelta(days=30)


APPLE = "apple"
APPLE_TV, FANART, TMDB = "Apple TV", "fanart.tv", "TMDB"


def source_of(path: str) -> str:
    if apple.is_apple(path):
        return APPLE_TV
    return FANART if is_fanart(path) else TMDB


def fetch_art(path: str) -> Image.Image:
    source = source_of(path)
    if source == APPLE_TV:
        return open_image(http.request("GET", path, timeout=60, redirects=False))
    return Fanart.image(path) if source == FANART else Tmdb.image(path)


@dataclass(frozen=True)
class ArtGroup:
    name: str
    key: str
    # Art next reads the groups of one pool together. The Apple TV group is in no pool.
    pool: str
    refs: Callable[[], list[ImageRef]]


@dataclass(frozen=True)
class Title:
    kind: Kind
    tmdb_id: int
    name: str
    all_titles: list[str]
    service: str | None
    font: str = ""
    logo_languages: tuple[str, ...] | None = None
    service_name: str = ""


class State(ChoiceCache, Protocol):
    def override(self, rating_key: str) -> Override | None: ...


class ReadOnlyState:
    def __init__(self, store: State) -> None:
        self.store, self.memory = store, MemoryChoices()

    def get_choice(self, key: str) -> Mapping[str, Any] | None:
        return self.memory.get_choice(key) or self.store.get_choice(key)

    def put_choice(self, key: str, value: Mapping[str, Any]) -> None:
        self.memory.put_choice(key, value)

    def override(self, rating_key: str) -> Override | None:
        return self.store.override(rating_key)


@dataclass
class Sources:
    tmdb: Tmdb
    settings: Settings
    choices: ChoiceCache = field(default_factory=MemoryChoices)
    read: Callable[[Image.Image], list[ocr.TextLine]] = ocr.read
    overrides: Callable[[str], Override | None] = field(default=lambda _key: None)
    fetch: Callable[[str], Image.Image] = field(default_factory=lambda: lru_cache(maxsize=FETCH_CACHE)(fetch_art))
    fanart: Fanart | None = None
    marks: AutoMarks | None = None
    titles: dict[tuple[Kind, int], tuple[float, Title]] = field(default_factory=dict)
    apple_down_until: float = 0.0
    apple_dropped: bool = False
    fanart_reached: bool = False
    apple_failed: dict[str, tuple[float, bool]] = field(default_factory=dict)
    text_check: bool = True
    apple_unavailable: bool = False
    lookups: OrderedDict[tuple[str, ...], tuple[float, object]] = field(default_factory=OrderedDict)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    @classmethod
    def from_config(
        cls,
        cfg: Config,
        settings: Settings,
        *,
        tmdb: Tmdb | None = None,
        state: State | None = None,
        marks: bool = True,
    ) -> "Sources":
        choices: ChoiceCache = state if state is not None else MemoryChoices()
        return cls(
            tmdb or Tmdb(cfg.tmdb_api_key, cfg.logo_languages),
            settings,
            choices=choices,
            overrides=state.override if state is not None else lambda _key: None,
            fanart=Fanart(cfg.fanart_api_key) if cfg.fanart_api_key else None,
            marks=AutoMarks(cfg.data_dir / "marks", choices) if marks else None,
            text_check=cfg.text_check,
        )

    @property
    def picker(self) -> Picker:
        if not self.text_check:
            return Picker(self.choices, self.fetch, lambda _image: [], UNCHECKED)
        return Picker(self.choices, self.fetch, self.read)

    def remember[T](self, key: tuple[str, ...], load: Callable[[], T], *, fresh: bool = False) -> T:
        with self._lock:
            hit = self.lookups.get(key)
            if hit and not fresh and time.monotonic() - hit[0] < TITLE_CACHE_SECONDS:
                self.lookups.move_to_end(key)
                return cast(T, hit[1])
        value = load()
        with self._lock:
            self.lookups[key] = (time.monotonic(), value)
            self.lookups.move_to_end(key)
            while len(self.lookups) > LOOKUP_SIZE:
                self.lookups.popitem(last=False)
        return value

    def forget(self) -> None:
        if clear := getattr(self.fetch, "cache_clear", None):
            clear()
        now = time.monotonic()
        with self._lock:
            _drop_expired(self.lookups, now)
            _drop_expired(self.titles, now)
        for url in [url for url, (until, _) in self.apple_failed.items() if until <= now]:
            del self.apple_failed[url]

    def load(self, path: str) -> Image.Image:
        if path.startswith(custom_art.FILE_PREFIX):
            return custom_art.load(path)
        if source_of(path) == APPLE_TV and time.monotonic() < self.apple_down_until:
            self._drop_apple(path, gone=False)
            raise http.RequestError("Apple TV art is paused", path)
        try:
            return self.fetch(path)
        except http.RequestError as exc:
            if source_of(path) == APPLE_TV:
                if not http.gone(exc):
                    self.apple_down_until = time.monotonic() + APPLE_RETRY_SECONDS
                self._drop_apple(path, gone=http.gone(exc))
            raise

    def _drop_apple(self, url: str, *, gone: bool) -> None:
        self.apple_failed[url] = (time.monotonic() + APPLE_RETRY_SECONDS, gone)
        self.apple_dropped = True

    def retry_without_apple(self) -> bool:
        dropped, self.apple_dropped = self.apple_dropped, False
        return dropped

    def images(self, kind: Kind, tid: int) -> Images:
        images: Images = self.remember(("images", kind, str(tid)), lambda: self.tmdb.images(kind, tid))
        return images

    def fanart_images(self, kind: Kind, tid: int) -> FanartImages:
        """fanart.tv's images, or none while it is off. An outage raises, so the item fails and retries later."""
        fanart = self.fanart
        if fanart is None:
            return FanartImages()

        def load() -> FanartImages:
            tvdb = self.tmdb.tvdb_id(kind, tid) if kind == "tv" else None
            if kind == "tv" and not tvdb:
                return FanartImages()
            images = fanart.images(kind, tid, tvdb)
            self.fanart_reached = True
            return images

        images: FanartImages = self.remember(("fanart", kind, str(tid)), load)
        return images

    def apple_art(self, title: Title, *, look_up: bool = True) -> str | None:
        region = self.settings.apple_region
        if region is None:
            return None
        key = f"apple:{title.kind}:{title.tmdb_id}:{region}"
        hit = self.choices.get_choice(key)
        today = self.settings.today
        if hit is not None and (not look_up or (today - date.fromisoformat(str(hit["checked"]))).days < APPLE_ART_DAYS):
            return str(hit["url"]) or None
        if not look_up:
            return None
        details = self.tmdb.details(title.kind, title.tmdb_id)
        try:
            url = apple.find(title.kind, details, region)
        except (http.RequestError, ValueError) as exc:
            known = (str(hit["url"]) or None) if hit is not None else None
            log.warning("Apple TV art lookup failed", extra={
                "title": title.name, "using": "last Apple TV art found" if known else "other art", "reason": str(exc),
            })  # fmt: skip
            return known
        self.choices.put_choice(key, {"url": url or "", "checked": today.isoformat()})
        return url

    def apple_picked(self, title: Title) -> Picked | None:
        base = f"{title.kind}:{title.tmdb_id}"
        paused = time.monotonic() < self.apple_down_until
        url = self.apple_art(title, look_up=not paused)
        if url is None:
            return None
        key = f"{base}:apple"
        if failed := self.apple_failed.get(url):
            until, gone = failed
            if gone:
                self.picker.forget(key)
                self.apple_failed[url] = (until, False)
            if time.monotonic() < until:
                self.apple_unavailable = self.apple_unavailable or not gone
                return None
            del self.apple_failed[url]
        ref = apple.tall_ref(url)
        try:
            picked = self.picker.textless(key, [ref], title.all_titles, cached_only=paused)
            self.apple_unavailable = self.apple_unavailable or (paused and picked is None)
            return picked
        except http.RequestError as exc:
            log.warning(
                "Apple TV art not loaded", extra={"title": title.name, "using": "other art", "reason": str(exc)}
            )
            self.apple_down_until = time.monotonic() + APPLE_RETRY_SECONDS
            self.apple_unavailable = True
            return None

    def art_order(self, title: Title) -> list[ArtGroup]:
        """Apple TV and fanart.tv are asked only when their group is read."""
        kind, tid = title.kind, title.tmdb_id
        images = self.images(kind, tid)

        def apple_refs() -> list[ImageRef]:
            url = self.apple_art(title)
            return [apple.tall_ref(url)] if url else []

        order = [
            ArtGroup("TMDB posters", "posters", "pool", images.textless_posters),
            ArtGroup("Apple TV art", APPLE, "", apple_refs),
            ArtGroup("TMDB backdrops", "backdrops", "pool", images.textless_backdrops),
        ]
        if self.fanart is not None:

            def fanart_posters() -> list[ImageRef]:
                return self.fanart_images(kind, tid).images.textless_posters()

            def fanart_backdrops() -> list[ImageRef]:
                return self.fanart_images(kind, tid).images.textless_backdrops()

            order += [
                ArtGroup("fanart.tv posters", "fanart:posters", "fanart:pool", fanart_posters),
                ArtGroup("fanart.tv backdrops", "fanart:backdrops", "fanart:pool", fanart_backdrops),
            ]
        return order

    def art(self, title: Title) -> Picked | None:
        base = f"{title.kind}:{title.tmdb_id}"
        for group in self.art_order(title):
            if group.key == APPLE:
                picked = self.apple_picked(title)
            else:
                picked = self.picker.textless(f"{base}:{group.key}", group.refs(), title.all_titles)
            if picked is not None:
                return picked
        return None

    def logo(self, title: Title, *, dark: bool = False) -> str | None:
        base = f"{title.kind}:{title.tmdb_id}"
        languages, wordmark = self.settings.logo_languages, self.settings.prefer_wordmark
        images = self.images(title.kind, title.tmdb_id)
        if title.logo_languages is not None:
            languages = title.logo_languages
            key = ("logos", title.kind, str(title.tmdb_id), *languages)
            logos = (
                self.remember(key, lambda: self.tmdb.language_logos(title.kind, title.tmdb_id, languages))
                if languages
                else []
            )
            images = Images([], [], logos)
        path = self.picker.logo(base, images, languages, wordmark, dark=dark, titles=title.all_titles)
        if path is None and self.fanart is not None:
            extra = self.fanart_images(title.kind, title.tmdb_id).images
            path = self.picker.logo(f"{base}:fanart", extra, languages, wordmark, dark=dark, titles=title.all_titles)
        return path

    def backdrop(self, title: Title) -> Picked | None:
        base = f"{title.kind}:{title.tmdb_id}"
        picked = self.picker.background(base, self.images(title.kind, title.tmdb_id), title.all_titles)
        if picked is None and self.fanart is not None:
            extra = self.fanart_images(title.kind, title.tmdb_id).images
            picked = self.picker.background(f"{base}:fanart", extra, title.all_titles)
        return picked

    def season_images(self, tid: int, season: int) -> Images:
        key = ("season", str(tid), str(season))
        images: Images = self.remember(key, lambda: self.tmdb.season_images(tid, season))
        return images

    def show_seasons(self, tid: int) -> ShowSeasons:
        def load() -> ShowSeasons:
            full = self.tmdb.details("tv", tid)
            kept: ShowSeasons = {}
            if "seasons" in full:
                kept["seasons"] = full["seasons"]
            if "next_episode_to_air" in full:
                kept["next_episode_to_air"] = full["next_episode_to_air"]
            return kept

        return self.remember(("details", "tv", str(tid)), load)

    def find(self, kind: Kind, source: str, external_id: str) -> int | None:
        key = f"find:{source}:{external_id}"
        hit = self.choices.get_choice(key)
        if hit is None:
            found = self.remember(("find", source, external_id), lambda: self.tmdb.find(source, external_id))
            if found:
                self.choices.put_choice(key, found)
            hit = found
        value = hit.get(kind)
        return int(value) if value else None

    def find_episode(self, source: str, external_id: str, today: date) -> dict[str, int] | None:
        key = f"find-episode:{source}:{external_id}"
        hit = self.choices.get_choice(key)
        if hit is not None and ("show" in hit or today < date.fromisoformat(hit["checked"]) + FIND_RETRY):
            return {k: int(hit[k]) for k in ("show", "season", "episode")} if "show" in hit else None
        found = self.tmdb.find_episode(source, external_id)
        self.choices.put_choice(key, found or {"checked": today.isoformat()})
        return found

    def service(self, providers: Mapping[str, RegionOffers]) -> str | None:
        """The first offer is the service. When its mark is left out, the poster has no mark."""
        offer = self._first_offer(providers)
        if offer is None:
            return None
        if key := services.service_for(offer.name):
            return key
        mark = self.marks.get(offer, self.tmdb) if self.marks is not None else None
        if mark:
            self._remember_mark(offer.name, mark)
        return mark

    def service_name(self, providers: Mapping[str, RegionOffers]) -> str:
        offer = self._first_offer(providers)
        if offer is None:
            return ""
        key = services.service_for(offer.name)
        return services.NAMES[key] if key else services.display_name(offer.name)

    def network_service(self, networks: list[dict[str, Any]]) -> tuple[str, str] | None:
        """The mark and name of the show's own network, as the server's studio shows it. None when none has a mark."""
        for network in networks:
            name = str(network.get("name") or "")
            if key := services.service_for(name):
                return key, services.NAMES[key]
            if (
                self.marks is not None
                and network.get("id")
                and (mark := self.marks.network(int(network["id"]), self.tmdb))
            ):
                self._remember_mark(name, mark)
                return mark, name
        return None

    def _first_offer(self, providers: Mapping[str, RegionOffers]) -> services.Offer | None:
        return next(services.offers(providers, self.settings.regions), None)

    def _remember_mark(self, provider_name: str, mark: str) -> None:
        key = f"service-mark:{services.network_key(provider_name)}"
        hit = self.choices.get_choice(key)
        if not hit or hit.get("mark") != mark:
            self.choices.put_choice(key, {"mark": mark})

    def service_mark(self, collection_name: str) -> str | None:
        for base in sorted(services.collection_bases(collection_name)):
            hit = self.choices.get_choice(f"service-mark:{services.network_key(base)}")
            if hit and hit.get("mark"):
                return str(hit["mark"])
        return None

    def title(self, kind: Kind, tid: int, name: str, *, remember: bool = True) -> Title:
        """`remember=False` for a name that is not the library's: a cached title is reused by library items."""
        with self._lock:
            hit = self.titles.get((kind, tid))
        if hit and time.monotonic() - hit[0] < TITLE_CACHE_SECONDS:
            cached = hit[1]
            if cached.name == name:
                return cached
            every = cached.all_titles if name in cached.all_titles else [name, *cached.all_titles]
            return replace(cached, name=name, all_titles=every)
        every = list(dict.fromkeys([name, *self.tmdb.all_titles(kind, tid)]))
        details = self.tmdb.details(kind, tid)
        own = None
        if kind == "tv" and self.settings.network_marks:
            own = self.network_service(details.get("networks") or [])
        providers = self.tmdb.watch_providers(kind, tid) if kind == "tv" and own is None else {}
        service = own[0] if own else self.service(providers) if kind == "tv" else None
        service_name = own[1] if own else self.service_name(providers)
        font = preferred_family(str(details.get("original_language") or ""), details.get("origin_country") or [])
        title = Title(kind, tid, name, every, service, font, service_name=service_name)
        if remember:
            with self._lock:
                self.titles[(kind, tid)] = (time.monotonic(), title)
                while len(self.titles) > LOOKUP_SIZE:
                    del self.titles[next(iter(self.titles))]
        return title


def _drop_expired[K, V](cache: dict[K, tuple[float, V]], now: float) -> None:
    for key in [key for key, (stored, _) in cache.items() if now - stored >= TITLE_CACHE_SECONDS]:
        del cache[key]
