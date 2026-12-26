import hashlib
import json
import logging
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date
from pathlib import Path
from typing import Any, Literal

from PIL import Image

from posteryard import custom_art, http, quality, services, similar, status
from posteryard.artwork import (
    LOGO_RULE,
    MAX_CANDIDATES,
    POOL_SIZE,
    TEXTLESS_RULE,
    UNCHECKED,
    remember,
)
from posteryard.config import EpisodeMode
from posteryard.measures import FADE_RULE, Measures
from posteryard.render import category, designs, lines
from posteryard.render.layers import NEAR_BLACK, WHITE, family_for, trim
from posteryard.server import Item, MediaServer, Target, external_ids, tmdb_id
from posteryard.settings import Settings
from posteryard.sources import APPLE, TMDB, ArtGroup, Sources, Title, source_of
from posteryard.titles import plain
from posteryard.tmdb import Episode, ImageRef, Kind

log = logging.getLogger(__name__)
# Part of every fingerprint. Change it only when rendered output changes: every image is then re-rendered and
# re-uploaded. A release that renders the same images keeps it.
DESIGN_VERSION = "0.4.1"
MEASURED = f"measured:{DESIGN_VERSION}:"
# Each cache key family, with the prefixes still in use. Rows of a family under any other prefix are deleted at start.
CHOICE_FAMILIES: dict[str, tuple[str, ...]] = {
    "measured:": (MEASURED,),
    f"{MEASURED}fade": (f"{MEASURED}fade{FADE_RULE}:",),
    "poster-": ("poster-hash:",),
    "same-details:": (f"same-details:{similar.FEATURE_RULE}:",),
    "same-thumb:": (f"same-thumb:{similar.THUMB_RULE}:",),
    "logo": (f"logo{LOGO_RULE}:",),
    "textless": (f"textless{TEXTLESS_RULE}:", f"textless-all{TEXTLESS_RULE}:"),
    UNCHECKED: (
        f"{UNCHECKED}textless{TEXTLESS_RULE}:",
        f"{UNCHECKED}textless-all{TEXTLESS_RULE}:",
        f"{UNCHECKED}logo{LOGO_RULE}:",
    ),
    "titled:": (),
    "automark:": (),
}
SEASON_ART = "season-art:"
SHOW_PICK = "show-pick:"
NUMBER_FIELDS = {"season": ("index",), "episode": ("index", "parentIndex")}


class NotFoundError(Exception):
    pass


class UnmatchedError(NotFoundError):
    pass


def art_source(path: str) -> str:
    if path.startswith(custom_art.FILE_PREFIX):
        return "custom file"
    source = source_of(path)
    if source != TMDB:
        return source
    return f"TMDB {path}" if path.startswith("/") else path


@dataclass
class Plan:
    rating_key: str
    target: Target
    name: str
    inputs: dict[str, Any]
    draw: Callable[[], Image.Image]
    notes: list[str] = field(default_factory=list)

    @property
    def fingerprint(self) -> str:
        blob = json.dumps({"version": DESIGN_VERSION, **self.inputs}, sort_keys=True, default=str)
        return hashlib.sha256(blob.encode()).hexdigest()[:32]


@dataclass
class Context:
    settings: Settings
    sources: Sources
    server: MediaServer | None = None
    measures: Measures = field(init=False)

    def __post_init__(self) -> None:
        self.measures = Measures(self.sources, MEASURED)


def _no_art(ctx: Context, name: str) -> NotFoundError:
    sources = "TMDB and fanart.tv have" if ctx.sources.fanart is not None else "TMDB has"
    return NotFoundError(f"{sources} no textless art for {name}")


def resolve_tmdb(ctx: Context, item: Item, kind: Kind) -> int | None:
    tid = tmdb_id(item)
    if tid is not None:
        return tid
    ids = external_ids(item)
    for source in ("imdb", "tvdb"):
        if source in ids and (found := ctx.sources.find(kind, source, ids[source])) is not None:
            return found
    return None


def _require_tmdb(ctx: Context, item: Item, kind: Kind) -> int:
    tid = resolve_tmdb(ctx, item, kind)
    if tid is not None:
        return tid
    raise UnmatchedError(
        f"{item.get('title')} ({item.get('ratingKey')}) has no TMDB id, and TMDB knows no IMDb or TVDB id of it"
    )


def _season_label(number: int) -> str:
    return "Specials" if number == 0 else f"Season {number}"


def _assignment(ctx: Context, title: Title, show_art: str | None, numbers: Sequence[int]) -> dict[int, tuple[str, str]]:
    shown = [path for path in (show_art, _show_pick(ctx, title)) if path]
    key = ("seasons", str(title.tmdb_id), *map(str, numbers), *shown)
    assignment: dict[int, tuple[str, str]] = ctx.sources.remember(
        key, lambda: _assign_seasons(ctx, title, shown, numbers)
    )
    return assignment


def _show_pick(ctx: Context, title: Title) -> str | None:
    """The art `art next` gave the show. A season without art of its own must not take it."""
    path = (ctx.sources.choices.get_choice(f"{SHOW_PICK}{title.kind}:{title.tmdb_id}") or {}).get("path")
    return str(path) if path else None


def _keep_show_pick(ctx: Context, title: Title, path: str | None) -> None:
    key = f"{SHOW_PICK}{title.kind}:{title.tmdb_id}"
    if (ctx.sources.choices.get_choice(key) or {}).get("path") != path:
        ctx.sources.choices.put_choice(key, {"path": path} if path else {})


def _season_art(
    ctx: Context, title: Title, season: int, show_art: str | None, numbers: Sequence[int]
) -> tuple[str, str] | None:
    if found := _assignment(ctx, title, show_art, numbers).get(season):
        return found
    return (show_art, f"show art from {art_source(show_art)}") if show_art else None


def _neighbours(
    ctx: Context, title: Title, show_art: str | None, siblings: Sequence[int], season: int | None
) -> list[tuple[str, str]]:
    assignment = _assignment(ctx, title, show_art, siblings)
    shown = [(path, "the show") for path in (show_art, _show_pick(ctx, title)) if path] if season is not None else []
    return shown + [(path, _season_label(number)) for number, (path, _) in assignment.items() if number != season]


def season_neighbours(ctx: Context, item: Item) -> list[tuple[str, str]]:
    title = _show(ctx, item)[0]
    show_art = ctx.sources.art(title)
    siblings = _sibling_seasons(ctx, title, item)
    return _neighbours(ctx, title, show_art.path if show_art else None, siblings, int(item.get("index", 0)))


def same_as(ctx: Context, path: str, neighbours: Sequence[tuple[str, str]]) -> str | None:
    return next((name for other, name in neighbours if _seen(ctx, path, [other])), None)


def _assign_seasons(
    ctx: Context, title: Title, shown: Sequence[str], numbers: Sequence[int]
) -> dict[int, tuple[str, str]]:
    """TMDB stores one picture under several file names and crops, so "used" compares pictures, not names."""
    base = f"{title.kind}:{title.tmdb_id}"
    used = list(shown)
    assignment: dict[int, tuple[str, str]] = {}
    own: dict[int, str] = {}
    for number in numbers:
        picked = ctx.sources.picker.textless(f"{base}:s{number}", _season_refs(ctx, title, number), title.all_titles)
        if picked is None:
            continue
        own[number] = picked.path
        if not _seen(ctx, picked.path, used):
            used.append(picked.path)
            assignment[number] = (picked.path, f"season art from {art_source(picked.path)}")
    pool = ctx.sources.picker.textless_pool(
        f"{base}:pool", ctx.sources.images(title.kind, title.tmdb_id).textless_art(), title.all_titles
    )
    reserved = [path for number, path in own.items() if number not in assignment]
    earlier = ctx.sources.choices.get_choice(f"{SEASON_ART}{base}") or {}
    kept = {
        number: path
        for number in numbers
        if number not in assignment and (path := earlier.get(str(number))) and path in pool
    }
    for number in numbers:
        if number not in assignment and (
            choice := _shared_art(ctx, pool, number, own=own, used=used, reserved=reserved, kept=kept)
        ):
            used.append(choice)
            assignment[number] = (
                choice,
                f"{'season' if choice == own.get(number) else 'series'} art from {art_source(choice)}",
            )
    ctx.sources.choices.put_choice(f"{SEASON_ART}{base}", {str(n): path for n, (path, _) in assignment.items()})
    return assignment


def _shared_art(  # noqa: PLR0913
    ctx: Context,
    pool: Iterable[str],
    number: int,
    *,
    own: Mapping[int, str],
    used: Sequence[str],
    reserved: Sequence[str],
    kept: Mapping[int, str],
) -> str | None:
    held = [path for other, path in kept.items() if other != number]
    if (choice := kept.get(number)) is not None and not _seen(ctx, choice, [*used, *held]):
        return choice
    others = [path for other, path in own.items() if other != number and path not in used]
    if (choice := next((p for p in pool if not _seen(ctx, p, [*used, *others, *held])), None)) is not None:
        return choice
    if number in own and not _seen(ctx, own[number], used, redrawn=False):
        return own[number]
    return next((p for p in pool if not _seen(ctx, p, [*used, *reserved, *held], redrawn=False)), None)


def _season_posters(ctx: Context, title: Title, number: int) -> tuple[str, list[ImageRef]]:
    if own := ctx.sources.season_images(title.tmdb_id, number).textless_posters():
        return "TMDB", own
    fanart = ctx.sources.fanart_images(title.kind, title.tmdb_id).seasons.get(number, [])
    return "fanart.tv", [r for r in fanart if r.language is None]


def _season_refs(ctx: Context, title: Title, number: int) -> list[ImageRef]:
    return _season_posters(ctx, title, number)[1]


def _next_unused(
    ctx: Context, title: Title, avoid: Sequence[str], skip: frozenset[str], season: int | None
) -> str | None:
    used = [*avoid, *skip]
    return next((path for path in _art_in_order(ctx, title, season) if not _seen(ctx, path, used)), None)


def _art_in_order(ctx: Context, title: Title, season: int | None = None) -> Iterator[str]:
    """An image is read only when iteration reaches it."""
    base = f"{title.kind}:{title.tmdb_id}"
    if season is not None:
        refs = _season_refs(ctx, title, season)
        yield from ctx.sources.picker.textless_pool(f"{base}:s{season}:pool", refs, title.all_titles)
    yield from _walk(ctx, title, ctx.sources.art_order(title))


def _pool_refs(order: list[ArtGroup], pool: str) -> tuple[list[ImageRef], dict[str, int]]:
    refs: list[ImageRef] = []
    owner: dict[str, int] = {}
    for at, group in enumerate(order):
        if group.pool == pool:
            for ref in group.refs():
                owner.setdefault(ref.path, at)
                refs.append(ref)
    return refs, owner


def _walk(ctx: Context, title: Title, order: list[ArtGroup]) -> Iterator[str]:
    """Each pool is read as one list. Apple TV art comes when the walk passes its place in the order."""
    pending = next((at for at, group in enumerate(order) if group.key == APPLE), None)
    pools = list(dict.fromkeys(group.pool for group in order if group.pool))
    starts = [next(at for at, group in enumerate(order) if group.pool == pool) for pool in pools] + [len(order)]

    def apple_before(at: int) -> Iterator[str]:
        nonlocal pending
        if pending is not None and pending < at:
            pending = None
            if picked := ctx.sources.apple_picked(title):
                yield picked.path

    base = f"{title.kind}:{title.tmdb_id}"
    for number, pool in enumerate(pools):
        yield from apple_before(starts[number])
        refs, owner = _pool_refs(order, pool)
        for path in ctx.sources.picker.textless_pool(f"{base}:{pool}", refs, title.all_titles):
            yield from apple_before(owner[path])
            yield path
        yield from apple_before(starts[number + 1])
    yield from apple_before(len(order) + 1)


def _next_art_groups(order: list[ArtGroup]) -> list[tuple[str, list[ImageRef]]]:
    """The groups as art next walks them: each pool holds at most POOL_SIZE images."""
    pooled: dict[str, list[tuple[int, ImageRef]]] = {}
    for at, group in enumerate(order):
        if group.pool:
            pooled.setdefault(group.pool, []).extend((at, ref) for ref in group.refs())
    kept = {(at, ref.path) for members in pooled.values() for at, ref in members[:POOL_SIZE]}
    return [
        (group.name, [ref for ref in group.refs() if (at, ref.path) in kept] if group.pool else group.refs())
        for at, group in enumerate(order)
    ]


def _seen(ctx: Context, path: str, used: Sequence[str], *, redrawn: bool = True) -> bool:
    return any(path == other or ctx.measures.same_picture(path, other, redrawn=redrawn) for other in used)


def _bottom_ink(  # noqa: PLR0913
    ctx: Context, title: Title, art: str, logo: str | None, below: list[lines.Line], *, label: lines.Label | None
) -> tuple[str | None, bool, bool]:
    """The logo to draw, whether it is dark with no fade, and whether a one-colour logo is drawn in the ink.

    A one-colour logo is drawn dark itself, so every poster of a title keeps one logo design. One whose own colour
    does not read on the art is drawn in the light ink.
    """
    if logo is None:
        return None, ctx.measures.dark_reads(art, None, title.name, below, label=label, prefer=title.font), False
    if ctx.measures.one_colour(logo):
        dark = ctx.measures.dark_reads(art, logo, title.name, below, label=label)
        return logo, dark, dark or not ctx.measures.own_colour_reads(art, logo, below, label=label)
    dark_logo = ctx.sources.logo(title, dark=True)
    if dark_logo is not None and ctx.measures.dark_reads(art, dark_logo, title.name, below, label=label):
        return dark_logo, True, False
    return logo, False, False


def written_title(text: str, prefer: str = "") -> dict[str, Any]:
    """Plan inputs of an image that draws `text` with `designs.text_logo`."""
    family = family_for(text, prefer)
    return {"text_rule": designs.TEXT_RULE, **({"font": family} if family != "Inter" else {})}


def _drawn_with(
    text_logo: str | None, dark_bottom: bool, dark_corner: bool, fade: float, prefer: str = ""
) -> dict[str, Any]:
    """Plan inputs that differ from the default look, so unchanged posters keep their fingerprints."""
    drawn: dict[str, Any] = {}
    if text_logo is not None:
        drawn["text_logo"] = text_logo
        drawn.update(written_title(text_logo, prefer))
    if dark_bottom:
        drawn["ink"] = "dark"
    if dark_corner:
        drawn["corner"] = "dark"
    if fade != 1.0:
        drawn["fade"] = fade
    return drawn


def _lines_below(
    season: int | None, badges: list[quality.Badge], access: list[quality.Badge] | None
) -> list[lines.Line]:
    below: list[lines.Line] = []
    if season == 0:
        below.append(lines.Caption(_season_label(0)))
    if badges:
        below.append(lines.Badges(tuple(badges)))
    if access:
        below.append(lines.Badges(tuple(access)))
    return below


def _automatic_art(  # noqa: PLR0913
    ctx: Context,
    title: Title,
    key: str,
    name: str,
    *,
    season: int | None,
    siblings: Sequence[int],
    skip: frozenset[str],
) -> tuple[str, str]:
    show_art = ctx.sources.art(title)
    show_path = show_art.path if show_art else None
    if season is None:
        if show_path is None:
            raise _no_art(ctx, name)
        art_path, note = show_path, f"art from {art_source(show_path)}"
        if title.kind == "tv" and skip:
            siblings = _sibling_seasons(ctx, title, {"parentRatingKey": key})
    else:
        found = _season_art(ctx, title, season, show_path, siblings)
        if found is None:
            raise _no_art(ctx, name)
        art_path, note = found
    if not skip:
        return art_path, note
    others = [path for path, _ in _neighbours(ctx, title, show_path, siblings, season)] if siblings else []
    replacement = _next_unused(ctx, title, others, skip, season)
    if replacement is None:
        return art_path, note + ", no other art left to switch to"
    return replacement, f"next art from {art_source(replacement)}"


def _poster(  # noqa: PLR0913
    ctx: Context,
    title: Title,
    key: str,
    name: str,
    *,
    season: int | None,
    siblings: Sequence[int] = (),
    badges: list[quality.Badge],
    label: lines.Label | None,
    access: list[quality.Badge] | None = None,
) -> Plan:
    override = ctx.sources.overrides(key)
    extra: dict[str, Any] = {}
    if override and override.custom:
        art_path, note = custom_art.FILE_PREFIX + override.custom, "custom art"
        extra["override"] = Path(override.custom).name
    else:
        skip = override.skip if override else frozenset()
        art_path, note = _automatic_art(ctx, title, key, name, season=season, siblings=siblings, skip=skip)
        if skip:
            extra["override"] = sorted(skip)
    logo = ctx.sources.logo(title)
    below = _lines_below(season, badges, access)
    number = season or None
    service = title.service if season is None else None
    logo_path, dark_bottom, recoloured = _bottom_ink(ctx, title, art_path, logo, below, label=label)
    corner = "mark" if service else "number" if number is not None else None
    dark_corner = corner is not None and ctx.measures.corner_dark(art_path, corner)
    ink = NEAR_BLACK if dark_bottom else WHITE
    corner_ink = NEAR_BLACK if dark_corner else WHITE
    fade = (
        1.0
        if dark_bottom
        else ctx.measures.fade(art_path, logo_path, title.name, below, label=label, prefer=title.font)
    )

    def draw() -> Image.Image:
        if logo_path is None:
            mark = designs.text_logo(title.name, ink, title.font)
        else:
            mark = trim(ctx.sources.fetch(logo_path))
            mark = designs.recolour(mark, ink) if recoloured else mark
        return designs.tile_poster(
            ctx.sources.load(art_path), mark, lines_below=below, label=label, number=number, service=service,
            ink=ink, corner_ink=corner_ink, fade=fade,
        )  # fmt: skip

    if recoloured:
        extra["logo_ink"] = "dark" if dark_bottom else "light"
    if service and not dark_corner:
        extra["corner"] = "light"
    extra.update(_drawn_with(None if logo_path else title.name, dark_bottom, dark_corner, fade, title.font))
    inputs = {
        "design": "tile", "art": art_path, "logo": logo_path, "label": label, "lines": below,
        "number": number, "service": service, **extra,
    }  # fmt: skip
    return Plan(key, "poster", name, inputs, draw, [note])


def _background(ctx: Context, title: Title, key: str) -> list[Plan]:
    try:
        picked = ctx.sources.backdrop(title)
    except http.RequestError as exc:
        log.warning("background skipped until the next pass", extra={"title": title.name, "reason": str(exc)})
        return []
    if picked is None:
        return []
    path = picked.path

    def draw() -> Image.Image:
        return designs.background(ctx.sources.fetch(path))

    return [
        Plan(key, "art", title.name, {"design": "background", "art": path}, draw, [f"backdrop from {art_source(path)}"])
    ]


def movie(ctx: Context, item: Item) -> list[Plan]:
    key = str(item["ratingKey"])
    title = ctx.sources.title("movie", _require_tmdb(ctx, item, "movie"), str(item.get("title", "")))
    badges = quality.badges(quality.best(item.get("Media") or [], ctx.settings.minimums), ctx.settings.minimums)
    access = quality.accessibility(item.get("Media") or [], ctx.settings.accessibility)
    label = _label(ctx, status.Dates(added=status.from_timestamp(item.get("addedAt"))), ctx.settings.leaving(key))
    poster = _poster(ctx, title, key, title.name, season=None, badges=badges, label=label, access=access)
    return [poster, *_background(ctx, title, key)]


def show(ctx: Context, item: Item) -> list[Plan]:
    key = str(item["ratingKey"])
    title = ctx.sources.title("tv", _require_tmdb(ctx, item, "tv"), str(item.get("title", "")))
    dates = status.Dates(
        added=status.from_timestamp(item.get("addedAt")),
        newest_season=_newest_season(ctx, key),
        newest_episode=_newest(ctx, item, "episode", "show", key),
        next_season=status.next_season(ctx.sources.show_seasons(title.tmdb_id)) if ctx.settings.labels else None,
    )
    poster = _poster(
        ctx, title, key, title.name, season=None, badges=[], label=_label(ctx, dates, ctx.settings.leaving(key))
    )
    override = ctx.sources.overrides(key)
    _keep_show_pick(ctx, title, poster.inputs["art"] if override and override.skip and not override.custom else None)
    return [poster, *_background(ctx, title, key)]


def season(ctx: Context, title: Title, item: Item, show_added: date | None = None) -> list[Plan]:
    key, number = str(item["ratingKey"]), int(item.get("index", 0))
    leaving = ctx.settings.leaving(key, str(item.get("parentRatingKey", "")))
    dates = status.Dates(
        added=show_added,
        newest_season=status.from_timestamp(item.get("addedAt")) if number else None,
        newest_episode=_newest(ctx, item, "episode", "season", key),
    )
    name = f"{title.name} · {_season_label(number)}"
    siblings = _sibling_seasons(ctx, title, item)
    label = _label(ctx, dates, leaving)
    return [_poster(ctx, title, key, name, season=number, siblings=siblings, badges=[], label=label)]


def _label(ctx: Context, dates: status.Dates, leaving: str | None) -> lines.Label | None:
    return status.label(dates if ctx.settings.labels else status.Dates(), ctx.settings.today, leaving)


def _newest(ctx: Context, item: Item, kind: str, parent: Literal["show", "season"], key: str) -> date | None:
    section = str(item.get("librarySectionID", ""))
    if not ctx.settings.labels or ctx.server is None or not section:
        return None
    server = ctx.server
    found = ctx.sources.remember(
        ("newest", kind, parent, key),
        lambda: (
            server.newest_added(section, kind, show=key)
            if parent == "show"
            else server.newest_added(section, kind, season=key)
        ),
    )
    return status.from_timestamp(found)


def _newest_season(ctx: Context, key: str) -> date | None:
    if not ctx.settings.labels or ctx.server is None:
        return None
    server = ctx.server
    seasons = ctx.sources.remember(("children", key), lambda: server.children(key))
    added = [day for s in seasons if int(s.get("index", 0)) and (day := status.from_timestamp(s.get("addedAt")))]
    return max(added, default=None)


def _sibling_seasons(ctx: Context, title: Title, item: Item) -> list[int]:
    parent = str(item.get("parentRatingKey", ""))
    if ctx.server is not None and parent:
        server = ctx.server
        children = ctx.sources.remember(("children", parent), lambda: server.children(parent))
        numbers = sorted(int(child["index"]) for child in children if child.get("index") is not None)
        if item.get("index") is not None and int(item["index"]) not in numbers:
            children = ctx.sources.remember(("children", parent), lambda: server.children(parent), fresh=True)
            numbers = sorted(int(child["index"]) for child in children if child.get("index") is not None)
        return numbers
    return sorted(int(s["season_number"]) for s in ctx.sources.show_seasons(title.tmdb_id).get("seasons") or [])


def _tmdb_episode(ctx: Context, title: Title, item: Item) -> Episode | None:
    """TMDB's entry for an episode. The server's numbers can follow another order, such as DVD or absolute order."""
    season, number = int(item.get("parentIndex", 0)), int(item.get("index", 0))
    listed = ctx.sources.tmdb.episode(title.tmdb_id, season, number)
    if listed and plain(str(listed.get("name") or "")) == plain(str(item.get("title") or "")):
        return listed
    ids = external_ids(item)
    for source in ("tvdb", "imdb"):
        if source not in ids:
            continue
        found = ctx.sources.find_episode(source, ids[source], ctx.settings.today)
        if found and found["show"] == title.tmdb_id:
            return ctx.sources.tmdb.episode(title.tmdb_id, found["season"], found["episode"])
    return listed


def episode(ctx: Context, title: Title, item: Item) -> list[Plan]:
    if ctx.settings.episodes == EpisodeMode.OFF:
        return []
    key, number = str(item["ratingKey"]), int(item.get("index", 0))
    season_number, name = int(item.get("parentIndex", 0)), str(item.get("title", ""))
    still = (_tmdb_episode(ctx, title, item) or {}).get("still_path")
    if not still:
        return []
    path = str(still)

    titled = ctx.settings.episodes == EpisodeMode.TITLED

    def draw() -> Image.Image:
        return designs.episode_still(ctx.sources.fetch(path), number, name if titled else None, title.font)

    inputs = {
        "design": "episode",
        "still": path,
        **({"number": number, "title": name} if titled else {"mode": "plain"}),
        **({"font": family} if titled and (family := family_for(name, title.font)) != "Inter" else {}),
    }
    return [
        Plan(
            key,
            "thumb",
            f"{title.name} · S{season_number} E{number} · {name}",
            inputs,
            draw,
            [f"still from {art_source(path)}"],
        )
    ]


def collection(ctx: Context, item: Item) -> list[Plan]:
    if ctx.server is None:
        raise NotFoundError("No media server is configured")
    key, name = str(item["ratingKey"]), str(item.get("title", ""))
    members = [
        (m, tid)
        for m in ctx.server.collection_children(key)
        if m.get("type") in ("movie", "show")
        and (tid := resolve_tmdb(ctx, m, "movie" if m.get("type") == "movie" else "tv")) is not None
    ]
    if not members:
        return []
    featured, featured_id = max(members, key=lambda pair: int(pair[0].get("addedAt") or 0))
    kind: Kind = "movie" if featured.get("type") == "movie" else "tv"
    title = ctx.sources.title(kind, featured_id, str(featured.get("title", "")))
    art = ctx.sources.art(title)
    if art is None:
        raise _no_art(ctx, f"{title.name}, the newest title in {name}")
    art_path = art.path
    service = services.service_named(name) or ctx.sources.service_mark(name)
    if service:
        logo = ctx.sources.logo(title)
        names = [services.network_key(base) for base in sorted(services.collection_bases(name))]
        band = designs.channel_band([service, *names])

        def channel() -> Image.Image:
            featured_logo = trim(ctx.sources.fetch(logo)) if logo else designs.text_logo(title.name, prefer=title.font)
            return designs.channel_tile(ctx.sources.fetch(art_path), featured_logo, service, band)

        inputs = {"design": "channel", "art": art_path, "logo": logo, "featured": title.name, "service": service}
        if band not in (designs.CHANNEL_DEFAULT_BAND, *designs.CHANNEL_BANDS.values()):
            inputs["band"] = "#{:02x}{:02x}{:02x}".format(*band[0])
        if not logo:
            inputs.update(written_title(title.name, title.font))
        return [Plan(key, "poster", name, inputs, channel, [f"art of {title.name} from {art_source(art_path)}"])]

    def tile() -> Image.Image:
        return category.category_tile(ctx.sources.fetch(art_path), name)

    inputs = {"design": "category", "art": art_path, "title": name, "palette": category.palette_for(name)}
    if (family := family_for(name)) != "Inter":
        inputs["font"] = family
    return [Plan(key, "poster", name, inputs, tile, [f"art of {title.name} from {art_source(art_path)}"])]


def _show(ctx: Context, item: Item) -> tuple[Title, Item]:
    if ctx.server is None:
        raise NotFoundError("No media server is configured")
    show_key = str(item["parentRatingKey"] if item.get("type") == "season" else item["grandparentRatingKey"])
    server = ctx.server

    def load() -> Item:
        found = server.item(show_key)
        if found is None:
            raise NotFoundError(f"{server.name} has no show {show_key}")
        return found

    show_item: Item = ctx.sources.remember(("show", show_key), load)
    return ctx.sources.title("tv", _require_tmdb(ctx, show_item, "tv"), str(show_item.get("title", ""))), show_item


def plan_item(ctx: Context, item: Item) -> list[Plan]:
    kind = item.get("type")
    if kind == "movie":
        return movie(ctx, item)
    if kind == "show":
        return show(ctx, item)
    if kind in ("season", "episode") and any(item.get(f) is None for f in NUMBER_FIELDS[kind]):
        log.info(
            "left alone, it has no season or episode number",
            extra={"title": item.get("title"), "key": item.get("ratingKey")},
        )
        return []
    if kind == "season":
        title, show_item = _show(ctx, item)
        return season(ctx, title, item, status.from_timestamp(show_item.get("addedAt")))
    if kind == "episode":
        return episode(ctx, _show(ctx, item)[0], item)
    if kind == "collection":
        return collection(ctx, item)
    return []


def art_candidates(ctx: Context, item: Item, *, next_art: bool = False) -> list[tuple[str, list[ImageRef]]]:
    """The poster art a movie, show or season can get, grouped in the order the picker checks it."""
    kind = item.get("type")
    if kind == "season":
        title = _show(ctx, item)[0]
        number = int(item.get("index", 0))
        source, own = _season_posters(ctx, title, number)
        group = f"{source} {_season_label(number).lower()} posters"
        if next_art:
            return [(group, own[:POOL_SIZE]), *_next_art_groups(ctx.sources.art_order(title))]
        pool = ctx.sources.images("tv", title.tmdb_id).textless_art()[:POOL_SIZE]
        return [(group, own[:MAX_CANDIDATES]), ("TMDB series art", pool)]
    if kind not in ("movie", "show"):
        raise NotFoundError(f"{item.get('title')} is not a movie, show or season")
    tmdb_kind: Kind = "movie" if kind == "movie" else "tv"
    title = ctx.sources.title(tmdb_kind, _require_tmdb(ctx, item, tmdb_kind), str(item.get("title", "")))
    order = ctx.sources.art_order(title)
    if next_art:
        return _next_art_groups(order)
    return [(group.name, group.refs()[:MAX_CANDIDATES]) for group in order]


def plan_preview(ctx: Context, rating_key: str, episodes: int | None = 0) -> list[Plan]:
    if ctx.server is None:
        raise NotFoundError("No media server is configured")
    item = ctx.server.item(rating_key)
    if item is None:
        raise NotFoundError(f"{ctx.server.name} has no item {rating_key}")
    plans = plan_item(ctx, item)
    kind = item.get("type")
    seasons = ctx.server.children(rating_key) if kind == "show" else [item] if kind == "season" else []
    for season_item in seasons:
        if season_item is not item:
            plans += plan_item(ctx, season_item)
        if episodes != 0:
            for episode_item in ctx.server.children(str(season_item["ratingKey"]))[:episodes]:
                plans += plan_item(ctx, episode_item)
    return plans


def live_poster(ctx: Context, kind: Kind, tid: int, key: str, name: str) -> Plan:
    """A guide entry's poster: the guide's own name, and no service mark or label.

    The title logo must read like the guide: a logo in the original language when the guide uses the original
    title, and the guide's name as text when TMDB has no logo in that language.
    """
    details = ctx.sources.tmdb.details(kind, tid)
    wanted = plain(name)
    languages: tuple[str, ...] | None = None
    if wanted != plain(str(details.get("title") or details.get("name") or "")):
        same = wanted == plain(str(details.get("original_title") or details.get("original_name") or ""))
        original = str(details.get("original_language") or "")
        languages = (original,) if same and original else ()
    title = replace(
        ctx.sources.title(kind, tid, name, remember=False), name=name, service=None, logo_languages=languages
    )
    picked = ctx.sources.art(title)
    if picked is not None and _is_wide(ctx, picked.path):
        raise NotFoundError(f"TMDB has only wide art for {name}, which a poster would crop")
    plan = _poster(ctx, title, key, name, season=None, badges=[], label=None)
    if languages is not None:
        plan.inputs["logo_languages"] = list(languages)
    return plan


def _is_wide(ctx: Context, path: str) -> bool:
    def measure() -> Mapping[str, Any]:
        art = ctx.sources.load(path)
        return {"wide": art.width >= art.height}

    return bool(remember(ctx.sources.choices, f"art-shape:{path}", measure)["wide"])


def plan_tmdb(ctx: Context, kind: Kind, tid: int, seasons: Sequence[int] = ()) -> list[Plan]:
    details = ctx.sources.tmdb.details(kind, tid)
    name = str(details.get("title") or details.get("name") or tid)
    item: Item = {"ratingKey": f"tmdb-{kind}-{tid}", "title": name, "Guid": [{"id": f"tmdb://{tid}"}]}
    if kind == "movie":
        return movie(ctx, item)
    plans = show(ctx, item)
    title = ctx.sources.title("tv", tid, name)
    for number in seasons:
        plans += season(ctx, title, {"ratingKey": f"tmdb-tv-{tid}-s{number}", "index": number})
    return plans
