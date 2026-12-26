import threading
import time
from collections.abc import Mapping
from datetime import date, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from posteryard import apple, automarks, overrides, pipeline, services, sources
from posteryard import http as posteryard_http
from posteryard.artwork import MemoryChoices
from posteryard.automarks import AutoMarks
from posteryard.config import EpisodeMode
from posteryard.fanart import Fanart, FanartImages
from posteryard.ocr import TextLine
from posteryard.quality import Badge
from posteryard.render import designs
from posteryard.render.layers import APPLE_BLUE, APPLE_GREEN, APPLE_RED
from posteryard.render.lines import Badges, Caption, Label
from posteryard.server import Item
from posteryard.services import Offer
from posteryard.tmdb import Images, Kind, RegionOffers, Tmdb
from tests.fakes import APPLE_URL, FakeServer, context, detailed, fetch, ref, tmdb_of


class DatedPlex(FakeServer):
    def newest_added(
        self, section_key: str, kind: str, *, show: str | None = None, season: str | None = None
    ) -> int | None:
        if kind == "episode":
            return int(datetime(2026, 9, 29).timestamp())
        return int(datetime(2025, 1, 1).timestamp())


ITEM: Item = {"ratingKey": "1", "title": "Example Movie", "Guid": [{"id": "tmdb://42"}], "Media": []}


@pytest.mark.slow
def test_movie_uses_textless_art_that_shows_no_title() -> None:
    plans = pipeline.movie(context([ref("/english.jpg", None), ref("/textless.jpg", None)]), ITEM)
    assert [p.target for p in plans] == ["poster", "art"]
    assert plans[0].inputs["art"] == "/textless.jpg"
    assert plans[0].inputs["design"] == "tile"
    assert plans[0].inputs["label"] == Label("LEAVING IN 3 DAYS", APPLE_RED)
    assert plans[0].draw().size == (1000, 1500)


@pytest.mark.slow
def test_seasons_get_their_own_art_then_unused_series_art_then_the_show_art() -> None:
    ctx = context([ref("/textless.jpg", None)])
    title = ctx.sources.title("tv", 42, "Example Show")
    art = {
        n: pipeline.season(ctx, title, {"ratingKey": str(10 + n), "index": n, "parentRatingKey": "1"})[0].inputs["art"]
        for n in (1, 2, 3, 4)
    }
    assert art[1] == "/season1.jpg"
    assert art[3] == "/season3.jpg"
    assert art[2] == "/backdrop.jpg"
    assert art[4] == "/backdrop2.jpg"
    assert len(set(art.values())) == 4


@pytest.mark.slow
def test_seasons_with_their_own_art_read_no_series_art() -> None:
    ctx = context([ref("/textless.jpg", None)])
    reads: list[str] = []

    def read(image: Image.Image) -> list[TextLine]:
        reads.append(str(image.info["path"]))
        return []

    ctx.sources.read = read
    title = ctx.sources.title("tv", 42, "Example Show")
    reads.clear()
    assignment = pipeline._assign_seasons(ctx, title, "/textless.jpg", [1, 3])
    assert {n: path for n, (path, _) in assignment.items()} == {1: "/season1.jpg", 3: "/season3.jpg"}
    assert reads == ["/season1.jpg", "/season3.jpg"]


@pytest.mark.slow
def test_the_same_picture_under_another_name_is_not_reused() -> None:
    ctx = context([ref("/textless.jpg", None)])
    real = ctx.sources.fetch
    ctx.sources.fetch = lambda path: real("/season1.jpg" if path == "/backdrop.jpg" else path)
    title = ctx.sources.title("tv", 42, "Example Show")
    art = pipeline.season(ctx, title, {"ratingKey": "12", "index": 2})[0].inputs["art"]
    assert art == "/backdrop2.jpg"


@pytest.mark.slow
def test_a_season_falls_back_to_the_show_art_when_nothing_is_left() -> None:
    ctx = context([ref("/textless.jpg", None)], seasons=7)
    title = ctx.sources.title("tv", 42, "Example Show")
    plan = pipeline.season(ctx, title, {"ratingKey": "17", "index": 7})[0]
    assert plan.inputs["art"] == "/textless.jpg"
    assert plan.inputs["number"] == 7
    assert plan.inputs["service"] is None


@pytest.mark.slow
def test_specials_keep_a_caption_and_no_number() -> None:
    ctx = context([ref("/textless.jpg", None)])
    title = ctx.sources.title("tv", 42, "Example Show")
    plan = pipeline.season(ctx, title, {"ratingKey": "10", "index": 0})[0]
    assert plan.inputs["number"] is None
    assert plan.inputs["lines"] == [Caption("Specials")]


def test_a_show_added_long_ago_with_a_new_episode_says_so() -> None:
    ctx = context([ref("/textless.jpg", None)])
    ctx.server = DatedPlex()
    added = int(datetime(2025, 1, 1).timestamp())
    plan = pipeline.show(ctx, {**ITEM, "ratingKey": "5", "addedAt": added, "librarySectionID": 4})[0]
    assert plan.inputs["label"] == Label("NEW EPISODE", APPLE_BLUE)


class SpecialsPlex(DatedPlex):
    def children(self, rating_key: str) -> list[Item]:
        old, new = int(datetime(2025, 1, 1).timestamp()), int(datetime(2026, 9, 29).timestamp())
        return [{"ratingKey": "50", "index": 0, "addedAt": new}, {"ratingKey": "51", "index": 1, "addedAt": old}]


@pytest.mark.slow
def test_a_first_special_is_a_new_episode_not_a_new_season() -> None:
    ctx = context([ref("/textless.jpg", None)])
    ctx.server = SpecialsPlex()
    added = int(datetime(2025, 1, 1).timestamp())
    show: Item = {**ITEM, "ratingKey": "5", "addedAt": added, "librarySectionID": 4}
    assert pipeline.show(ctx, show)[0].inputs["label"] == Label("NEW EPISODE", APPLE_BLUE)
    title = ctx.sources.title("tv", 42, "Example Show")
    new = int(datetime(2026, 9, 29).timestamp())
    specials: Item = {"ratingKey": "50", "index": 0, "parentRatingKey": "5", "librarySectionID": 4, "addedAt": new}
    plan = pipeline.season(ctx, title, specials, date(2025, 1, 1))[0]
    assert plan.inputs["label"] == Label("NEW EPISODE", APPLE_BLUE)


@pytest.mark.slow
def test_a_season_shows_the_sooner_of_its_own_and_its_shows_leaving_date() -> None:
    ctx = context([ref("/textless.jpg", None)])
    ctx.settings.action_days = {"1": date(2026, 10, 4), "11": date(2026, 10, 11)}
    title = ctx.sources.title("tv", 42, "Example Show")
    plan = pipeline.season(ctx, title, {"ratingKey": "11", "index": 1, "parentRatingKey": "1"})[0]
    assert plan.inputs["label"] == Label("LEAVING IN 3 DAYS", APPLE_RED)
    ctx.settings.action_days = {"1": date(2026, 10, 11), "11": date(2026, 10, 4)}
    plan = pipeline.season(ctx, title, {"ratingKey": "11", "index": 1, "parentRatingKey": "1"})[0]
    assert plan.inputs["label"] == Label("LEAVING IN 3 DAYS", APPLE_RED)


@pytest.mark.slow
def test_labels_can_be_turned_off_but_leaving_stays() -> None:
    ctx = context([ref("/textless.jpg", None)])
    ctx.settings.labels = False
    plan = pipeline.movie(ctx, {**ITEM, "addedAt": int(datetime(2026, 9, 30).timestamp())})[0]
    assert plan.inputs["label"] == Label("LEAVING IN 3 DAYS", APPLE_RED)
    plan = pipeline.movie(ctx, {**ITEM, "ratingKey": "2", "addedAt": int(datetime(2026, 9, 30).timestamp())})[0]
    assert plan.inputs["label"] is None


def test_fingerprints_depend_on_the_design_version_not_the_package_version() -> None:
    plan = pipeline.Plan(
        "1", "poster", "Example", {"design": "tile", "art": "/a.jpg"}, lambda: Image.new("RGB", (1, 1))
    )
    assert plan.fingerprint == "d9725431849bc589f1e483a93c55afea"


def test_fingerprints_of_labels_and_lines_stay_the_same() -> None:
    inputs = {
        "design": "tile",
        "art": "/a.jpg",
        "label": Label("JUST ADDED", APPLE_GREEN),
        "lines": [Caption("Specials"), Badges(tuple(Badge))],
    }
    plan = pipeline.Plan("1", "poster", "Example", inputs, lambda: Image.new("RGB", (1, 1)))
    # A changed fingerprint uploads every labelled poster again.
    assert plan.fingerprint == "e62934c21cad99aebcc142ac9cf06939"


def test_custom_art_replaces_the_chosen_art(tmp_path: Path) -> None:
    custom = tmp_path / "1-abc.jpg"
    Image.new("RGB", (800, 1200), (200, 30, 30)).save(custom)
    ctx = context([ref("/textless.jpg", None)])
    ctx.sources.overrides = lambda key: overrides.Override(custom=str(custom), source="command") if key == "1" else None
    plan = pipeline.movie(ctx, ITEM)[0]
    assert plan.inputs["art"] == f"file:{custom}"
    assert plan.inputs["override"] == "1-abc.jpg"
    assert plan.draw().size == (1000, 1500)


def test_custom_art_works_when_no_source_has_clean_art(tmp_path: Path) -> None:
    custom = tmp_path / "1-abc.jpg"
    Image.new("RGB", (800, 1200), (200, 30, 30)).save(custom)
    ctx = context([])
    tmdb_of(ctx).backdrops = []
    with pytest.raises(pipeline.NotFoundError):
        pipeline.movie(ctx, ITEM)
    ctx.sources.overrides = lambda key: overrides.Override(custom=str(custom), source="command")
    assert pipeline.movie(ctx, ITEM)[0].inputs["art"] == f"file:{custom}"


@pytest.mark.slow
def test_next_art_skips_the_current_picture() -> None:
    ctx = context([ref("/textless.jpg", None)])
    ctx.sources.overrides = lambda key: overrides.Override(skip=frozenset({"/textless.jpg"}))
    plan = pipeline.movie(ctx, ITEM)[0]
    assert plan.inputs["art"] == "/backdrop.jpg"
    ctx.sources.overrides = lambda key: overrides.Override(skip=frozenset({"/textless.jpg", "/backdrop.jpg"}))
    assert pipeline.movie(ctx, ITEM)[0].inputs["art"] == "/backdrop2.jpg"


def test_next_art_steps_past_skipped_art_the_server_deleted() -> None:
    ctx = context([ref("/textless.jpg", None)])
    real = ctx.sources.fetch

    def gone(path: str) -> Image.Image:
        if path == "/deleted.jpg":
            raise posteryard_http.HttpError(404, "https://image.tmdb.org/t/p/original/deleted.jpg")
        return real(path)

    ctx.sources.fetch = gone
    ctx.sources.overrides = lambda key: overrides.Override(skip=frozenset({"/textless.jpg", "/deleted.jpg"}))
    assert pipeline.movie(ctx, ITEM)[0].inputs["art"] == "/backdrop.jpg"


def test_an_outage_while_comparing_art_still_fails_the_item() -> None:
    ctx = context([ref("/textless.jpg", None)])

    def down(path: str) -> Image.Image:
        raise posteryard_http.HttpError(503, "https://image.tmdb.org/t/p/original/x.jpg")

    ctx.sources.fetch = down
    with pytest.raises(posteryard_http.HttpError):
        ctx.measures.same_picture("/a.jpg", "/b.jpg")


def test_a_zoomed_version_counts_as_the_same_picture_only_when_redrawn_art_counts() -> None:
    ctx = context([ref("/textless.jpg", None)])
    poster = detailed(5)
    images = {"/a.jpg": poster, "/b.jpg": poster.crop((90, 135, 510, 765)).resize((600, 900)), "/c.jpg": detailed(6)}
    ctx.sources.fetch = images.__getitem__
    assert ctx.measures.same_picture("/a.jpg", "/b.jpg")
    assert not ctx.measures.same_picture("/a.jpg", "/b.jpg", redrawn=False)
    assert not ctx.measures.same_picture("/a.jpg", "/c.jpg")


def test_a_picture_comparison_and_an_art_shape_need_no_second_download() -> None:
    ctx = context([ref("/textless.jpg", None)])
    poster = detailed(5)
    images = {"/a.jpg": poster, "/b.jpg": poster.crop((30, 45, 570, 855)).resize((600, 900))}
    fetched: list[str] = []

    def fetch(path: str) -> Image.Image:
        fetched.append(path)
        return images[path]

    ctx.sources.fetch = fetch
    first = ctx.measures.same_picture("/a.jpg", "/b.jpg")
    assert pipeline._is_wide(ctx, "/a.jpg") is False
    fetched.clear()
    ctx.measures.thumbs.clear()
    ctx.measures.features.clear()
    assert ctx.measures.same_picture("/a.jpg", "/b.jpg") == first
    assert pipeline._is_wide(ctx, "/a.jpg") is False
    assert fetched == []


def test_a_detail_match_is_stored_under_the_current_match_settings() -> None:
    ctx = context([ref("/textless.jpg", None)])
    ctx.sources.choices = choices = RecordingChoices()
    poster = detailed(5)
    ctx.sources.fetch = {"/a.jpg": poster, "/b.jpg": poster.crop((90, 135, 510, 765)).resize((600, 900))}.__getitem__
    assert ctx.measures.same_picture("/a.jpg", "/b.jpg")
    [key] = [k for k in choices.keys if k.startswith("same-details:")]
    assert key.startswith(pipeline.CHOICE_FAMILIES["same-details:"])


@pytest.mark.slow
def test_without_overrides_fingerprints_stay_the_same() -> None:
    plan = pipeline.movie(context([ref("/textless.jpg", None)]), ITEM)[0]
    assert "override" not in plan.inputs


class TwoSeasonsPlex(FakeServer):
    """A show (1) with seasons 1 and 2 (11, 12), each with two episodes."""

    def __init__(self) -> None:
        show: Item = {"ratingKey": "1", "type": "show", "title": "Example Show", "Guid": [{"id": "tmdb://42"}]}
        self.items: dict[str, Item] = {"1": show}
        self.kids: dict[str, list[Item]] = {"1": []}
        for season in (1, 2):
            key = str(10 + season)
            self.items[key] = {"ratingKey": key, "type": "season", "index": season, "parentRatingKey": "1"}
            self.kids["1"].append(self.items[key])
            self.kids[key] = [
                {"ratingKey": f"{key}{n}", "type": "episode", "index": n, "parentIndex": season,
                 "grandparentRatingKey": "1", "title": f"Episode {n}"}
                for n in (1, 2)
            ]  # fmt: skip

    def item(self, rating_key: str) -> Item | None:
        return self.items.get(rating_key)

    def children(self, rating_key: str) -> list[Item]:
        return self.kids.get(rating_key, [])


@pytest.mark.slow
def test_preview_of_a_show_covers_seasons_and_episodes() -> None:
    ctx = context([ref("/textless.jpg", None)])
    ctx.server = TwoSeasonsPlex()
    plans = pipeline.plan_preview(ctx, "1", episodes=1)
    assert [(p.rating_key, p.target) for p in plans] == [
        ("1", "poster"), ("1", "art"), ("11", "poster"), ("111", "thumb"), ("12", "poster"), ("121", "thumb"),
    ]  # fmt: skip
    still = plans[3]
    assert still.inputs == {"design": "episode", "still": "/still-1-1.jpg", "mode": "plain"}
    assert still.draw().size == (1920, 1080)
    assert [p.rating_key for p in pipeline.plan_preview(ctx, "12", episodes=None)] == ["12", "121", "122"]


def test_episodes_of_one_show_read_the_show_once() -> None:
    class Counting(TwoSeasonsPlex):
        def __init__(self) -> None:
            super().__init__()
            self.reads = 0
            self.missing = False

        def item(self, rating_key: str) -> Item | None:
            if rating_key == "1":
                self.reads += 1
                if self.missing:
                    return None
            return super().item(rating_key)

    ctx = context([ref("/textless.jpg", None)])
    server = Counting()
    ctx.server = server
    for key in ("111", "112"):
        item = next(i for i in server.kids["11"] if i["ratingKey"] == key)
        pipeline.plan_item(ctx, item)
    assert server.reads == 1

    ctx = context([ref("/textless.jpg", None)])
    server = Counting()
    server.missing = True
    ctx.server = server
    item = server.kids["11"][0]
    for _ in range(2):
        with pytest.raises(pipeline.NotFoundError):
            pipeline.plan_item(ctx, item)
    assert server.reads == 2


def test_episode_modes() -> None:
    ctx = context([ref("/textless.jpg", None)])
    title = ctx.sources.title("tv", 42, "Example Show")
    item: Item = {"ratingKey": "111", "index": 1, "parentIndex": 1, "title": "Pilot"}
    ctx.settings.episodes = EpisodeMode.TITLED
    titled = pipeline.episode(ctx, title, item)[0]
    assert titled.inputs["title"] == "Pilot"
    assert titled.draw().size == (1920, 1080)
    ctx.settings.episodes = EpisodeMode.OFF
    assert pipeline.episode(ctx, title, item) == []


def test_an_episode_in_another_order_gets_its_own_still() -> None:
    ctx = context([ref("/textless.jpg", None)])
    title = ctx.sources.title("tv", 42, "Example Show")
    tmdb = tmdb_of(ctx)
    tmdb.episode_ids = {
        "5005": {"show": 42, "season": 1, "episode": 2},
        "6006": {"show": 99, "season": 3, "episode": 1},
    }
    ctx.settings.episodes = EpisodeMode.TITLED
    item: Item = {
        "ratingKey": "115",
        "index": 5,
        "parentIndex": 1,
        "title": "The Train Job",
        "Guid": [{"id": "tvdb://5005"}],
    }
    plan = pipeline.episode(ctx, title, item)[0]
    assert plan.inputs["still"] == "/still-1-2.jpg"
    assert plan.inputs["number"] == 5 and plan.inputs["title"] == "The Train Job"
    pipeline.episode(ctx, title, item)
    assert tmdb.finds.count("5005") == 1
    other: Item = {**item, "Guid": [{"id": "tvdb://6006"}]}
    assert pipeline.episode(ctx, title, other)[0].inputs["still"] == "/still-1-5.jpg"


def test_an_episode_with_the_same_name_needs_no_lookup() -> None:
    ctx = context([ref("/textless.jpg", None)])
    title = ctx.sources.title("tv", 42, "Example Show")
    item: Item = {
        "ratingKey": "112",
        "index": 2,
        "parentIndex": 1,
        "title": "Episode 1x2",
        "Guid": [{"id": "tvdb://7"}],
    }
    assert pipeline.episode(ctx, title, item)[0].inputs["still"] == "/still-1-2.jpg"
    assert tmdb_of(ctx).finds == []


def test_an_episode_tmdb_does_not_know_is_asked_again_after_a_month() -> None:
    ctx = context([ref("/textless.jpg", None)])
    tmdb = tmdb_of(ctx)
    today = date(2026, 11, 7)
    assert ctx.sources.find_episode("tvdb", "8", today) is None
    assert ctx.sources.find_episode("tvdb", "8", today + timedelta(days=29)) is None
    assert tmdb.finds == ["8"]
    tmdb.episode_ids["8"] = {"show": 42, "season": 2, "episode": 3}
    assert ctx.sources.find_episode("tvdb", "8", today + timedelta(days=30)) == {"show": 42, "season": 2, "episode": 3}


def test_a_title_without_a_logo_is_set_in_text() -> None:
    ctx = context([ref("/textless.jpg", None)])
    tmdb_of(ctx).logos = []
    plan = pipeline.movie(ctx, ITEM)[0]
    assert plan.inputs["logo"] is None
    assert plan.inputs["text_logo"] == "Example Movie"
    assert plan.draw().size == (1000, 1500)


def test_accessibility_badges_get_their_own_line() -> None:
    ctx = context([ref("/textless.jpg", None)])
    ctx.settings.accessibility = frozenset({Badge.SDH, Badge.AD})
    media = [
        {"Part": [{"Stream": [{"streamType": 3, "hearingImpaired": True}, {"streamType": 2, "title": "English AD"}]}]}
    ]
    plan = pipeline.movie(ctx, {**ITEM, "ratingKey": "2", "Media": media})[0]
    assert plan.inputs["lines"] == [Badges((Badge.SDH, Badge.AD))]


def test_preview_of_a_missing_item_fails() -> None:
    ctx = context([ref("/textless.jpg", None)])
    with pytest.raises(pipeline.NotFoundError, match="configured"):
        pipeline.plan_preview(ctx, "1")
    ctx.server = TwoSeasonsPlex()
    with pytest.raises(pipeline.NotFoundError, match="no item"):
        pipeline.plan_preview(ctx, "99")


@pytest.mark.slow
def test_tmdb_preview_without_plex() -> None:
    ctx = context([ref("/textless.jpg", None)])
    assert [p.target for p in pipeline.plan_tmdb(ctx, "movie", 42)] == ["poster", "art"]
    plans = pipeline.plan_tmdb(ctx, "tv", 42, [1, 3])
    assert [p.inputs.get("number") for p in plans] == [None, None, 1, 3]


def test_a_title_without_a_tmdb_id_is_unmatched() -> None:
    with pytest.raises(pipeline.UnmatchedError, match="no TMDB id"):
        pipeline.movie(context([ref("/textless.jpg", None)]), {**ITEM, "Guid": []})


def test_an_imdb_id_is_looked_up_once_and_remembered() -> None:
    ctx = context([ref("/textless.jpg", None)])
    item: Item = {**ITEM, "Guid": [{"id": "imdb://tt0000077"}]}
    assert pipeline.movie(ctx, item)[0].inputs["art"] == "/textless.jpg"
    assert ctx.sources.titles[("movie", 77)]
    ctx.sources.lookups.clear()
    pipeline.movie(ctx, item)
    assert tmdb_of(ctx).finds == ["tt0000077"]
    with pytest.raises(pipeline.NotFoundError, match="no TMDB id"):
        pipeline.movie(ctx, {**ITEM, "Guid": [{"id": "imdb://tt0000078"}]})


def test_titles_kept_in_memory_are_limited(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sources, "LOOKUP_SIZE", 2)
    ctx = context([ref("/textless.jpg", None)])
    for tid in (1, 2, 3):
        ctx.sources.title("tv", tid, "Example Show")
    assert [key[1] for key in ctx.sources.titles] == [2, 3]


def test_forget_drops_downloaded_images_and_expired_lookups() -> None:
    ctx = context([ref("/textless.jpg", None)])
    ctx.sources.fetch = lru_cache(maxsize=sources.FETCH_CACHE)(fetch)
    pipeline.movie(ctx, ITEM)
    old = time.monotonic() - sources.TITLE_CACHE_SECONDS
    ctx.sources.lookups[("old",)] = (old, None)
    fresh = set(ctx.sources.lookups) - {("old",)}
    ctx.sources.forget()
    assert ctx.sources.fetch.cache_info().currsize == 0
    assert set(ctx.sources.lookups) == fresh
    assert ("movie", 42) in ctx.sources.titles


class CollectionPlex(FakeServer):
    def collection_children(self, rating_key: str) -> list[Item]:
        return (
            [
                {"ratingKey": "1", "type": "show", "title": "Old Show", "addedAt": 100, "Guid": [{"id": "tmdb://41"}]},
                {"ratingKey": "2", "type": "show", "title": "New Show", "addedAt": 200, "Guid": [{"id": "tmdb://42"}]},
                {"ratingKey": "3", "type": "show", "title": "No Id", "addedAt": 300},
            ]
            if rating_key != "9"
            else []
        )


@pytest.mark.slow
def test_collections_take_art_from_their_newest_member() -> None:
    ctx = context([ref("/textless.jpg", None)])
    ctx.server = CollectionPlex()
    channel = pipeline.plan_item(ctx, {"ratingKey": "7", "type": "collection", "title": "Netflix"})[0]
    assert channel.inputs["design"] == "channel"
    assert channel.inputs["service"] == "netflix"
    assert channel.inputs["featured"] == "New Show"
    assert channel.draw().size == (1000, 1500)
    plain = pipeline.plan_item(ctx, {"ratingKey": "8", "type": "collection", "title": "Star Wars"})[0]
    assert plain.inputs == {"design": "category", "art": "/textless.jpg", "title": "Star Wars", "palette": "sports"}
    assert plain.draw().size == (1000, 1500)
    assert pipeline.plan_item(ctx, {"ratingKey": "9", "type": "collection", "title": "Empty"}) == []


def test_a_channel_tile_records_how_its_written_out_title_is_drawn(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = context([ref("/textless.jpg", None)])
    ctx.server = CollectionPlex()
    item: Item = {"ratingKey": "7", "type": "collection", "title": "Netflix"}
    assert "text_rule" not in pipeline.plan_item(ctx, item)[0].inputs
    monkeypatch.setattr(ctx.sources, "logo", lambda title, dark=False: None)
    assert pipeline.plan_item(ctx, item)[0].inputs["text_rule"] == designs.TEXT_RULE


def test_a_category_tile_records_only_a_font_other_than_the_default() -> None:
    ctx = context([ref("/textless.jpg", None)])
    ctx.server = CollectionPlex()
    item: Item = {"ratingKey": "8", "type": "collection", "title": "ქართული კინო"}
    assert pipeline.plan_item(ctx, item)[0].inputs["font"] == "NotoSansGeorgian"
    assert "font" not in pipeline.plan_item(ctx, {**item, "title": "Drama"})[0].inputs


@pytest.mark.parametrize("suffix", [".svg", ".png"])
def test_a_collection_ignores_a_stored_mark_from_an_unusable_logo(suffix: str) -> None:
    ctx = context([ref("/textless.jpg", None)])
    logo = automarks._short(min(automarks.UNUSABLE_LOGOS) + suffix)
    ctx.sources._remember_mark("NPO Start", f"net-6151-{logo}-v1")
    assert ctx.sources.service_mark("NPO Start") is None
    ctx.sources._remember_mark("NPO Start", f"net-6151-{automarks._short('/new.svg')}-v1")
    assert ctx.sources.service_mark("NPO Start") is not None


class FakeFanart(Fanart):
    def __init__(self) -> None:
        super().__init__("example")
        self.calls = 0

    def images(self, kind: Kind, tmdb_id: int, tvdb_id: int | None) -> FanartImages:
        self.calls += 1
        poster = ref("https://assets.fanart.tv/fanart/movies/42/movieposter/clean.jpg", None)
        logo = ref("https://assets.fanart.tv/fanart/movies/42/hdmovielogo/logo.png", "en")
        return FanartImages(Images([poster], [], [logo]))


@pytest.mark.slow
def test_fanart_is_used_only_when_tmdb_has_nothing_usable() -> None:
    ctx = context([ref("/english.jpg", "en")])
    tmdb = tmdb_of(ctx)
    tmdb.backdrops, tmdb.logos = [], []
    with pytest.raises(pipeline.NotFoundError, match="TMDB has no textless art"):
        pipeline.movie(ctx, ITEM)
    ctx.sources.fanart = FakeFanart()
    poster = pipeline.movie(ctx, ITEM)[0]
    assert poster.inputs["art"] == "https://assets.fanart.tv/fanart/movies/42/movieposter/clean.jpg"
    assert poster.inputs["logo"] == "https://assets.fanart.tv/fanart/movies/42/hdmovielogo/logo.png"
    with_tmdb_art = context([ref("/textless.jpg", None)])
    fanart = FakeFanart()
    with_tmdb_art.sources.fanart = fanart
    assert pipeline.movie(with_tmdb_art, ITEM)[0].inputs["art"] == "/textless.jpg"
    assert fanart.calls == 0


class BrokenFanart(Fanart):
    def images(self, kind: Kind, tmdb_id: int, tvdb_id: int | None) -> FanartImages:
        raise posteryard_http.RequestError("ConnectionError", "https://webservice.fanart.tv/v3/movies/42")


def test_a_fanart_outage_fails_the_item_instead_of_changing_its_poster() -> None:
    ctx = context([ref("/english.jpg", "en")])
    tmdb = tmdb_of(ctx)
    tmdb.backdrops, tmdb.logos = [], []
    ctx.sources.fanart = BrokenFanart("example")
    with pytest.raises(posteryard_http.RequestError):
        pipeline.movie(ctx, ITEM)
    assert not any(key[0] == "fanart" for key in ctx.sources.lookups)


def test_lookups_are_bounded_and_details_trimmed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sources, "LOOKUP_SIZE", 3)
    ctx = context([ref("/textless.jpg", None)])
    for n in "01234":
        ctx.sources.remember(("n", n), str)
    assert [key[1] for key in ctx.sources.lookups] == ["2", "3", "4"]
    monkeypatch.setattr(
        ctx.sources.tmdb, "details", lambda kind, tid: {"name": "A", "seasons": [], "images": {"posters": []}}
    )
    assert ctx.sources.show_seasons(7) == {"seasons": []}


class ImdbCollection(FakeServer):
    def collection_children(self, rating_key: str) -> list[Item]:
        return [{"ratingKey": "1", "type": "movie", "title": "Old", "addedAt": 1, "Guid": [{"id": "imdb://tt0000077"}]}]


def test_collections_use_imdb_ids_too() -> None:
    ctx = context([ref("/textless.jpg", None)])
    ctx.server = ImdbCollection()
    plans = pipeline.collection(ctx, {"ratingKey": "9", "type": "collection", "title": "Favourites"})
    assert plans[0].inputs["art"] == "/textless.jpg"


def test_a_textless_tmdb_poster_comes_before_apple_art(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(apple, "find", lambda kind, details, region: APPLE_URL)
    ctx = context([ref("/textless.jpg", None)])
    ctx.settings.apple_region = "CA"
    assert pipeline.movie(ctx, ITEM)[0].inputs["art"] == "/textless.jpg"


class RejectingMarks(AutoMarks):
    def get(self, offer: Offer, tmdb: Tmdb | None = None) -> str | None:
        return None


def test_a_left_out_mark_is_not_replaced_by_the_next_service(tmp_path: Path) -> None:
    ctx = context([ref("/textless.jpg", None)])
    ctx.sources.marks = RejectingMarks(tmp_path, MemoryChoices())
    providers: dict[str, RegionOffers] = {"CA": {"flatrate": [
        {"provider_id": 510, "provider_name": "Discovery+", "logo_path": "/d.jpg", "display_priority": 1},
        {"provider_id": 8, "provider_name": "Netflix", "logo_path": "/n.jpg", "display_priority": 2},
    ]}}  # fmt: skip
    assert ctx.sources.service(providers) is None
    assert ctx.sources.service_name(providers) == "Discovery+"


class NamedMarks(AutoMarks):
    def get(self, offer: Offer, tmdb: Tmdb | None = None) -> str | None:
        return "netflix"


def test_a_collection_named_after_a_service_with_an_automatic_mark_gets_the_channel_tile(tmp_path: Path) -> None:
    ctx = context([ref("/textless.jpg", None)])
    ctx.server = CollectionPlex()
    ctx.sources.marks = NamedMarks(tmp_path, MemoryChoices())
    providers: dict[str, RegionOffers] = {"CA": {"flatrate": [
        {"provider_id": 385, "provider_name": "BINGE", "logo_path": "/b.jpg", "display_priority": 1},
    ]}}  # fmt: skip
    assert ctx.sources.service(providers) == "netflix"
    assert ctx.sources.service_mark("BINGE Shows") == "netflix"
    assert ctx.sources.service_mark("Shudder") is None
    channel = pipeline.plan_item(ctx, {"ratingKey": "7", "type": "collection", "title": "BINGE"})[0]
    assert channel.inputs["design"] == "channel"
    assert channel.draw().size == (1000, 1500)
    assert "band" not in channel.inputs
    netflix = pipeline.plan_item(ctx, {"ratingKey": "7", "type": "collection", "title": "Netflix"})[0]
    assert "band" not in netflix.inputs
    crunchyroll = pipeline.plan_item(ctx, {"ratingKey": "7", "type": "collection", "title": "Crunchyroll"})[0]
    assert crunchyroll.inputs["band"] == "#{:02x}{:02x}{:02x}".format(*designs.channel_band(["crunchyroll"])[0])


@pytest.mark.slow
def test_apple_art_comes_before_backdrops_and_art_next_steps_past_it(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def find(kind: str, details: Any, region: str) -> str:
        calls.append(region)
        return APPLE_URL

    monkeypatch.setattr(apple, "find", find)
    ctx = context([ref("/english.jpg", "en")])
    ctx.settings.apple_region = "CA"
    assert pipeline.movie(ctx, ITEM)[0].inputs["art"] == APPLE_URL
    pipeline.movie(ctx, ITEM)
    assert calls == ["CA"]
    ctx.sources.overrides = lambda key: overrides.Override(skip=frozenset({APPLE_URL}))
    assert pipeline.movie(ctx, ITEM)[0].inputs["art"] == "/backdrop.jpg"


def test_apple_art_is_looked_up_again_after_a_month(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(apple, "find", lambda kind, details, region: calls.append(region))
    ctx = context([ref("/english.jpg", "en")])
    ctx.settings.apple_region = "CA"
    assert pipeline.movie(ctx, ITEM)[0].inputs["art"] == "/backdrop.jpg"
    ctx.settings.today += timedelta(days=sources.APPLE_ART_DAYS)
    pipeline.movie(ctx, ITEM)
    assert len(calls) == 2


def test_an_apple_outage_keeps_the_last_apple_art_or_uses_other_art(monkeypatch: pytest.MonkeyPatch) -> None:
    found: list[str | None] = [APPLE_URL]

    def find(kind: str, details: Any, region: str) -> str | None:
        if not found:
            raise posteryard_http.HttpError(429, "https://www.wikidata.org/wiki/Special:EntityData/Q1.json")
        return found.pop()

    monkeypatch.setattr(apple, "find", find)
    ctx = context([ref("/english.jpg", "en")])
    ctx.settings.apple_region = "CA"
    assert pipeline.movie(ctx, ITEM)[0].inputs["art"] == APPLE_URL
    ctx.settings.today += timedelta(days=sources.APPLE_ART_DAYS)
    assert pipeline.movie(ctx, ITEM)[0].inputs["art"] == APPLE_URL
    other: Item = {**ITEM, "Guid": [{"id": "tmdb://43"}]}
    assert pipeline.movie(ctx, other)[0].inputs["art"] == "/backdrop.jpg"


def test_apple_art_that_cannot_be_loaded_falls_back_to_other_art(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(apple, "find", lambda kind, details, region: APPLE_URL)
    ctx = context([ref("/english.jpg", "en")])
    ctx.settings.apple_region = "CA"

    def fetch_or_fail(path: str) -> Image.Image:
        if path == APPLE_URL:
            raise posteryard_http.HttpError(503, path)
        return fetch(path)

    ctx.sources.fetch = fetch_or_fail
    assert pipeline.movie(ctx, ITEM)[0].inputs["art"] == "/backdrop.jpg"


def test_light_art_takes_a_dark_logo_and_records_it(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = context([ref("/textless.jpg", None)])
    tmdb_of(ctx).logos = [ref("/logo.png", "en"), ref("/dark.png", "en")]
    ctx.sources.fetch = lambda path: (
        Image.new("RGBA", (600, 120), (20, 20, 20, 255))
        if path == "/dark.png"
        else Image.new("RGBA", (600, 120), (255, 255, 255, 255))
        if path.endswith(".png")
        else Image.new("RGB", (200, 300), "white")
    )
    poster = pipeline.movie(ctx, ITEM)[0]
    assert poster.inputs["logo"] == "/logo.png"
    assert poster.inputs["logo_ink"] == "dark"
    assert poster.inputs["ink"] == "dark"
    assert "fade" not in poster.inputs


def test_a_coloured_logo_on_light_art_uses_the_dark_logo(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = context([ref("/textless.jpg", None)])
    tmdb_of(ctx).logos = [ref("/logo.png", "en"), ref("/dark.png", "en")]

    def fetch(path: str) -> Image.Image:
        if path == "/dark.png":
            return Image.new("RGBA", (600, 120), (20, 20, 20, 255))
        if path.endswith(".png"):
            coloured = Image.new("RGBA", (600, 120), (255, 255, 255, 255))
            coloured.paste((240, 40, 40, 255), (0, 0, 300, 120))
            return coloured
        return Image.new("RGB", (200, 300), "white")

    ctx.sources.fetch = fetch
    poster = pipeline.movie(ctx, ITEM)[0]
    assert poster.inputs["logo"] == "/dark.png"
    assert "logo_ink" not in poster.inputs


def logo_context(logo: Image.Image | None, art: tuple[int, int, int] = (0, 0, 0)) -> pipeline.Context:
    ctx = context([ref("/textless.jpg", None)])
    tmdb_of(ctx).logos = [ref("/logo.png", "en")] if logo is not None else []
    ctx.sources.fetch = lambda path: logo if path.endswith(".png") and logo else Image.new("RGB", (200, 300), art)
    return ctx


def solid_logo(colour: tuple[int, int, int]) -> Image.Image:
    return Image.new("RGBA", (600, 120), (*colour, 255))


def one_colour_logo_on_dark_art(colour: tuple[int, int, int]) -> pipeline.Plan:
    # Item 2 has no leaving date. A bright leaving label would pass the light ink pixel check.
    return pipeline.movie(logo_context(solid_logo(colour)), {**ITEM, "ratingKey": "2"})[0]


@pytest.mark.parametrize("colour", [(10, 10, 10), (60, 60, 60), (80, 60, 60)])
def test_a_one_colour_logo_that_does_not_read_on_dark_art_is_drawn_in_the_light_ink(
    colour: tuple[int, int, int],
) -> None:
    poster = one_colour_logo_on_dark_art(colour)
    assert poster.inputs["logo_ink"] == "light"
    assert "ink" not in poster.inputs
    drawn = poster.draw().convert("L")
    assert max(drawn.crop((0, drawn.height // 2, drawn.width, drawn.height)).tobytes()) > 200


@pytest.mark.parametrize("colour", [(255, 255, 255), (130, 130, 130)])
def test_a_one_colour_logo_that_reads_on_dark_art_keeps_its_colour(colour: tuple[int, int, int]) -> None:
    assert "logo_ink" not in one_colour_logo_on_dark_art(colour).inputs


def test_a_grey_logo_on_grey_art_where_neither_ink_reads_is_drawn_light() -> None:
    poster = pipeline.movie(logo_context(solid_logo((130, 130, 130)), art=(110, 110, 110)), ITEM)[0]
    assert poster.inputs["logo_ink"] == "light"
    assert "ink" not in poster.inputs


def test_a_black_one_colour_logo_on_light_art_still_takes_the_dark_ink() -> None:
    poster = pipeline.movie(logo_context(solid_logo((10, 10, 10)), art=(250, 250, 250)), ITEM)[0]
    assert poster.inputs["logo_ink"] == "dark"
    assert poster.inputs["ink"] == "dark"


def test_a_title_without_a_logo_is_not_recoloured() -> None:
    assert "logo_ink" not in pipeline.movie(logo_context(None), ITEM)[0].inputs


def test_season_and_live_tv_posters_redraw_a_black_logo_too() -> None:
    ctx = logo_context(solid_logo((10, 10, 10)))
    title = ctx.sources.title("tv", 42, "Example Show")
    assert pipeline.season(ctx, title, {"ratingKey": "12", "index": 2})[0].inputs["logo_ink"] == "light"
    assert pipeline.live_poster(ctx, "movie", 42, "guide/x", "Example Movie").inputs["logo_ink"] == "light"


class DownFanart(Fanart):
    def images(self, kind: Kind, tmdb_id: int, tvdb_id: int | None) -> FanartImages:
        raise posteryard_http.HttpError(503, "https://webservice.fanart.tv/v3/movies/42")


def test_custom_art_needs_no_art_source(tmp_path: Path) -> None:
    custom = tmp_path / "1-abc.jpg"
    Image.new("RGB", (800, 1200), (200, 30, 30)).save(custom)
    ctx = context([])
    tmdb_of(ctx).backdrops = []
    ctx.sources.fanart = DownFanart("example")
    ctx.sources.overrides = lambda key: overrides.Override(custom=str(custom), source="command")
    plans = pipeline.movie(ctx, ITEM)
    assert [plan.target for plan in plans] == ["poster"]
    assert plans[0].inputs["art"] == f"file:{custom}"


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


def failing(*broken: str, status: int = 503) -> Any:
    def fetch_or_fail(path: str) -> Image.Image:
        if path in broken:
            raise posteryard_http.HttpError(status, path)
        return fetch(path)

    return fetch_or_fail


def test_apple_art_that_stops_loading_is_dropped_for_an_hour(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = Clock()
    monkeypatch.setattr(sources, "time", clock)
    monkeypatch.setattr(apple, "find", lambda kind, details, region: APPLE_URL)
    ctx = context([ref("/english.jpg", "en")])
    ctx.settings.apple_region = "CA"
    plan = pipeline.movie(ctx, ITEM)[0]
    assert plan.inputs["art"] == APPLE_URL
    ctx.sources.fetch = failing(APPLE_URL)
    with pytest.raises(posteryard_http.HttpError):
        plan.draw()
    assert ctx.sources.retry_without_apple()
    assert not ctx.sources.retry_without_apple()
    assert pipeline.movie(ctx, ITEM)[0].inputs["art"] == "/backdrop.jpg"
    clock.now += sources.APPLE_RETRY_SECONDS
    assert pipeline.movie(ctx, ITEM)[0].inputs["art"] == APPLE_URL


OTHER_APPLE_URL = APPLE_URL.replace("/ab/cd/", "/ef/gh/")
OTHER: Item = {**ITEM, "ratingKey": "2", "Guid": [{"id": "tmdb://43"}]}


def apple_per_title(monkeypatch: pytest.MonkeyPatch, ctx: pipeline.Context) -> None:
    monkeypatch.setattr(
        apple, "find", lambda kind, details, region: APPLE_URL if details.get("id") == 42 else OTHER_APPLE_URL
    )
    monkeypatch.setattr(type(tmdb_of(ctx)), "details", lambda self, kind, tid: {"id": tid, "title": "Example Movie"})
    ctx.settings.apple_region = "CA"


def test_an_apple_outage_keeps_apple_art_already_picked(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = context([ref("/english.jpg", "en")])
    apple_per_title(monkeypatch, ctx)
    before = pipeline.movie(ctx, ITEM)[0]
    ctx.sources.fetch = failing(OTHER_APPLE_URL)
    assert pipeline.movie(ctx, OTHER)[0].inputs["art"] == "/backdrop.jpg"
    assert ctx.sources.apple_down_until > 0
    after = pipeline.movie(ctx, ITEM)[0]
    assert after.inputs["art"] == APPLE_URL
    assert after.fingerprint == before.fingerprint


@pytest.mark.slow
def test_a_paused_apple_fails_the_draw_at_once_and_the_retry_uses_other_art(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def fetch_counted(path: str) -> Image.Image:
        calls.append(path)
        return fetch(path)

    monkeypatch.setattr(apple, "find", lambda kind, details, region: APPLE_URL)
    ctx = context([ref("/english.jpg", "en")])
    ctx.settings.apple_region = "CA"
    plan = pipeline.movie(ctx, ITEM)[0]
    ctx.sources.fetch = fetch_counted
    ctx.sources.apple_down_until = time.monotonic() + sources.APPLE_RETRY_SECONDS
    with pytest.raises(posteryard_http.RequestError, match="paused"):
        plan.draw()
    assert APPLE_URL not in calls
    assert ctx.sources.retry_without_apple()
    assert pipeline.movie(ctx, ITEM)[0].inputs["art"] == "/backdrop.jpg"


@pytest.mark.slow
def test_apple_art_that_is_gone_does_not_pause_apple_for_other_titles(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = Clock()
    monkeypatch.setattr(sources, "time", clock)
    ctx = context([ref("/english.jpg", "en")])
    apple_per_title(monkeypatch, ctx)
    plan = pipeline.movie(ctx, ITEM)[0]
    ctx.sources.fetch = failing(APPLE_URL, status=404)
    with pytest.raises(posteryard_http.HttpError):
        plan.draw()
    assert ctx.sources.apple_down_until == 0
    assert ctx.sources.retry_without_apple()
    assert pipeline.movie(ctx, ITEM)[0].inputs["art"] == "/backdrop.jpg"
    assert pipeline.movie(ctx, OTHER)[0].inputs["art"] == OTHER_APPLE_URL
    clock.now += sources.APPLE_RETRY_SECONDS
    assert pipeline.movie(ctx, ITEM)[0].inputs["art"] == "/backdrop.jpg"


def test_failed_apple_images_are_forgotten_after_the_hour(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = Clock()
    monkeypatch.setattr(sources, "time", clock)
    ctx = context([])
    ctx.sources.apple_failed = {APPLE_URL: (clock.now + 10, False)}
    ctx.sources.forget()
    assert APPLE_URL in ctx.sources.apple_failed
    clock.now += 10
    ctx.sources.forget()
    assert ctx.sources.apple_failed == {}


def test_a_missing_or_unreadable_candidate_is_passed_over() -> None:
    ctx = context([ref("/gone.jpg", None), ref("/broken.jpg", None), ref("/textless.jpg", None)])

    def fetch_some(path: str) -> Image.Image:
        if path == "/gone.jpg":
            raise posteryard_http.HttpError(404, path)
        if path == "/broken.jpg":
            raise OSError("cannot identify image file")
        return fetch(path)

    ctx.sources.fetch = fetch_some
    assert pipeline.movie(ctx, ITEM)[0].inputs["art"] == "/textless.jpg"


def test_a_candidate_on_an_overloaded_server_fails_the_item() -> None:
    ctx = context([ref("/busy.jpg", None), ref("/textless.jpg", None)])
    ctx.sources.fetch = failing("/busy.jpg")
    with pytest.raises(posteryard_http.HttpError):
        pipeline.movie(ctx, ITEM)


@pytest.mark.slow
def test_titles_drawn_in_a_fallback_font_name_it(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = context([ref("/textless.jpg", None)])
    monkeypatch.setattr(ctx.sources, "logo", lambda title, dark=False: None)
    latin = pipeline.movie(ctx, ITEM)[0].inputs
    korean = pipeline.movie(ctx, {**ITEM, "Guid": [{"id": "tmdb://43"}], "title": "기생충"})[0].inputs
    assert "font" not in latin
    assert korean["font"] == "Pretendard"


def test_the_title_cache_is_written_under_the_lock() -> None:
    ctx = context([ref("/textless.jpg", None)])
    with ctx.sources._lock:
        writer = threading.Thread(target=ctx.sources.title, args=("tv", 42, "Example Show"))
        writer.start()
        writer.join(0.5)
        assert writer.is_alive()
    writer.join(5)
    assert ("tv", 42) in ctx.sources.titles


def test_measurements_are_keyed_by_the_design_version() -> None:
    assert f"measured:{pipeline.DESIGN_VERSION}:" == pipeline.MEASURED


@pytest.mark.slow
def test_a_design_change_measures_the_art_again(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = context([ref("/textless.jpg", None)])
    measured: list[str] = []
    real = designs.fade_strength

    def fade_strength(*args: Any) -> float:
        measured.append("fade")
        return real(*args)

    monkeypatch.setattr(designs, "fade_strength", fade_strength)
    pipeline.movie(ctx, ITEM)
    pipeline.movie(ctx, ITEM)
    assert measured == ["fade"]
    ctx.measures.prefix = "measured:next:"
    pipeline.movie(ctx, ITEM)
    assert measured == ["fade", "fade"]


class RecordingChoices(MemoryChoices):
    def __init__(self) -> None:
        super().__init__()
        self.keys: list[str] = []

    def put_choice(self, key: str, value: Mapping[str, Any]) -> None:
        self.keys.append(key)
        super().put_choice(key, value)


def test_start_up_cleaning_keeps_every_choice_in_use() -> None:
    ctx = context([ref("/textless.jpg", None)])
    ctx.sources.choices = choices = RecordingChoices()
    pipeline.movie(ctx, ITEM)
    families = pipeline.CHOICE_FAMILIES.items()
    dropped = [k for k in choices.keys for f, keep in families if k.startswith(f) and not k.startswith(keep)]
    assert choices.keys and dropped == []


def test_start_up_cleaning_drops_fades_measured_under_an_older_rule() -> None:
    old = f"{pipeline.MEASURED}fade:/a.jpg:/logo.png:[]:"
    assert any(old.startswith(f) and not old.startswith(keep) for f, keep in pipeline.CHOICE_FAMILIES.items())


def test_a_new_text_rule_measures_a_written_out_title_again(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = context([ref("/textless.jpg", None)])
    measured: list[str] = []

    def reads(*args: Any) -> bool:
        measured.append("ink")
        return False

    monkeypatch.setattr(designs, "dark_logo_reads", reads)
    for rule in (1, 1, 2):
        monkeypatch.setattr(designs, "TEXT_RULE", rule)
        ctx.measures.dark_reads("/textless.jpg", None, "Example", [], label=None)
    assert measured == ["ink", "ink"]


SHOW: Item = {"ratingKey": "1", "title": "Example Show", "Guid": [{"id": "tmdb://42"}], "type": "show"}


def season_art(ctx: pipeline.Context, *numbers: int) -> dict[int, str]:
    title = ctx.sources.title("tv", 42, "Example Show")
    return {
        n: pipeline.season(ctx, title, {"ratingKey": str(10 + n), "index": n, "parentRatingKey": "1"})[0].inputs["art"]
        for n in numbers
    }


def test_a_season_with_its_own_art_needs_no_show_art() -> None:
    ctx = context([ref("/english.jpg", "en")])
    tmdb_of(ctx).backdrops = []
    assert season_art(ctx, 1) == {1: "/season1.jpg"}
    with pytest.raises(pipeline.NotFoundError):
        season_art(ctx, 2)


@pytest.mark.slow
def test_art_next_on_a_show_avoids_the_art_of_its_seasons() -> None:
    ctx = context([ref("/textless.jpg", None), ref("/textless2.jpg", None)])
    seasons = season_art(ctx, 1, 2, 3, 4)
    assert seasons[2] == "/textless2.jpg"
    ctx.sources.overrides = lambda key: overrides.Override(skip=frozenset({"/textless.jpg"})) if key == "1" else None
    after = pipeline.show(ctx, SHOW)[0].inputs["art"]
    assert after not in {"/textless.jpg", *seasons.values()}


def test_a_name_from_the_guide_joins_a_title_the_library_looked_up() -> None:
    ctx = context([ref("/textless.jpg", None)])
    library = ctx.sources.title("movie", 42, "Example Movie")
    guide = ctx.sources.title("movie", 42, "Ein Beispielfilm", remember=False)
    assert guide.all_titles == ["Ein Beispielfilm", *library.all_titles]
    assert ctx.sources.title("movie", 42, "Example Movie") is library


class SeasonsPlex(FakeServer):
    def __init__(self, numbers: list[int]) -> None:
        self.numbers = numbers

    def item(self, rating_key: str) -> Item | None:
        if rating_key == "1":
            return {"ratingKey": "1", "type": "show", "title": "Example Show", "Guid": [{"id": "tmdb://42"}]}
        return {"ratingKey": rating_key, "type": "season", "index": int(rating_key) - 10, "parentRatingKey": "1"}

    def children(self, rating_key: str) -> list[Item]:
        return [{"ratingKey": str(10 + n), "type": "season", "index": n, "parentRatingKey": "1"} for n in self.numbers]


def test_a_season_or_episode_without_a_number_is_left_alone() -> None:
    ctx = context([ref("/textless.jpg", None)])
    ctx.server = SeasonsPlex([1, 2])
    assert pipeline.plan_item(ctx, {"ratingKey": "19", "type": "season", "parentRatingKey": "1"}) == []
    episode: Item = {"ratingKey": "30", "type": "episode", "index": 4, "grandparentRatingKey": "1"}
    assert pipeline.plan_item(ctx, episode) == []
    assert pipeline.plan_item(ctx, {**episode, "parentIndex": 1}) != []


@pytest.mark.slow
def test_a_new_season_missing_from_the_remembered_list_gets_its_own_art() -> None:
    ctx = context([ref("/textless.jpg", None), ref("/textless2.jpg", None)])
    server = SeasonsPlex([1, 2])
    ctx.server = server
    item = server.item("11")
    assert item is not None and pipeline.plan_item(ctx, item)[0].inputs["art"] == "/season1.jpg"
    server.numbers = [1, 2, 3]
    item = server.item("13")
    assert item is not None and pipeline.plan_item(ctx, item)[0].inputs["art"] == "/season3.jpg"


@pytest.mark.slow
def test_a_new_season_steps_around_the_art_next_pick_of_its_show() -> None:
    ctx = context([ref("/textless.jpg", None), ref("/textless2.jpg", None)])
    server = SeasonsPlex([1, 2, 3, 4])
    ctx.server = server

    def art(key: str) -> str:
        item = server.item(key)
        assert item is not None
        return str(pipeline.plan_item(ctx, item)[0].inputs["art"])

    seasons = {n: art(str(10 + n)) for n in (1, 2, 3, 4)}
    ctx.sources.overrides = lambda key: overrides.Override(skip=frozenset({"/textless.jpg"})) if key == "1" else None
    picked = art("1")
    server.numbers = [1, 2, 3, 4, 6]
    assert {n: art(str(10 + n)) for n in (1, 2, 3, 4)} == seasons
    assert art("16") not in {picked, *seasons.values()}


@pytest.mark.slow
def test_art_next_on_a_season_tries_its_own_other_posters_first(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = context([ref("/textless.jpg", None), ref("/textless2.jpg", None)])
    season_posters = Images([ref("/season1-a.jpg", None), ref("/season1-b.jpg", None)], [], [])
    monkeypatch.setattr(tmdb_of(ctx), "season_images", lambda show_id, season: season_posters)
    assert season_art(ctx, 1) == {1: "/season1-a.jpg"}
    ctx.sources.overrides = lambda key: overrides.Override(skip=frozenset({"/season1-a.jpg"})) if key == "11" else None
    assert season_art(ctx, 1) == {1: "/season1-b.jpg"}


@pytest.mark.slow
def test_seasons_keep_their_art_when_a_season_is_added_or_removed() -> None:
    ctx = context([ref(f"/textless{n}.jpg", None) for n in range(6)])
    title = ctx.sources.title("tv", 42, "Example Show")
    show_art = ctx.sources.art(title)
    assert show_art is not None

    def assign(numbers: list[int]) -> dict[int, str]:
        found = pipeline._assign_seasons(ctx, title, [show_art.path], numbers)
        return {n: path for n, (path, _) in found.items()}

    before = assign([1, 2, 3, 4, 5])
    with_specials = assign([0, 1, 2, 3, 4, 5])
    without_two = assign([0, 1, 3, 4, 5])
    assert {n: with_specials[n] for n in before} == before
    assert {n: without_two[n] for n in (0, 1, 3, 4, 5)} == {n: with_specials[n] for n in (0, 1, 3, 4, 5)}
    assert len(set(with_specials.values())) == len(with_specials)


def test_art_next_offers_apple_art_before_backdrops(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(apple, "find", lambda kind, details, region: APPLE_URL)
    ctx = context([ref("/textless.jpg", None)])
    ctx.settings.apple_region = "CA"
    assert pipeline.movie(ctx, ITEM)[0].inputs["art"] == "/textless.jpg"
    ctx.sources.overrides = lambda key: overrides.Override(skip=frozenset({"/textless.jpg"}))
    assert pipeline.movie(ctx, ITEM)[0].inputs["art"] == APPLE_URL


FANART_POSTERS = [f"https://assets.fanart.tv/fanart/movies/42/movieposter/{name}.jpg" for name in ("a", "b")]


class TwoPosterFanart(Fanart):
    def images(self, kind: Kind, tmdb_id: int, tvdb_id: int | None) -> FanartImages:
        return FanartImages(Images([ref(path, None) for path in FANART_POSTERS], [], []))


def test_art_next_moves_on_through_fanart_art() -> None:
    ctx = context([ref("/english.jpg", "en")])
    tmdb_of(ctx).backdrops = []
    ctx.sources.fanart = TwoPosterFanart("example")
    assert pipeline.movie(ctx, ITEM)[0].inputs["art"] == FANART_POSTERS[0]
    ctx.sources.overrides = lambda key: overrides.Override(skip=frozenset({FANART_POSTERS[0]}))
    assert pipeline.movie(ctx, ITEM)[0].inputs["art"] == FANART_POSTERS[1]


class NetworkMarks(AutoMarks):
    def network(self, network: int, tmdb: Tmdb) -> str | None:
        return None if network == 99 else f"net-{network}"


@pytest.mark.parametrize(
    ("networks", "mark"),
    [
        ([{"id": 16, "name": "CBS"}], "net-16"),
        ([{"id": 26, "name": "Channel 4"}, {"id": 388, "name": "U&Dave"}], "channel4"),
        ([{"id": 213, "name": "Netflix"}], "netflix"),
        ([{"id": 6920, "name": "Movistar Plus"}], "movistar"),
        ([{"id": 1074, "name": "MAX"}], "net-1074"),
        ([{"id": 7380, "name": "NOW"}], "net-7380"),
        ([{"id": 99, "name": "No Logo TV"}, {"id": 16, "name": "CBS"}], "net-16"),
        ([{"id": 99, "name": "No Logo TV"}], None),
        ([{"id": None, "name": "CBS"}], None),
        ([], None),
    ],
)
def test_a_network_is_marked_by_its_id(tmp_path: Path, networks: list[dict[str, object]], mark: str | None) -> None:
    ctx = context([ref("/textless.jpg", None)])
    ctx.sources.marks = NetworkMarks(tmp_path, MemoryChoices())
    assert ctx.sources.network_mark(networks) == mark


def test_every_built_in_service_has_a_network() -> None:
    assert set(services.NETWORKS.values()) == set(services.NAMES)


def on_history(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, network: int) -> pipeline.Context:
    ctx = context([ref("/textless.jpg", None)])
    ctx.sources.marks = NetworkMarks(tmp_path, MemoryChoices())
    providers: dict[str, RegionOffers] = {"CA": {"flatrate": [
        {"provider_id": 337, "provider_name": "Disney Plus", "logo_path": "/d.jpg", "display_priority": 9},
    ]}}  # fmt: skip
    tmdb = tmdb_of(ctx)
    monkeypatch.setattr(tmdb, "details", lambda kind, tid: {"networks": [{"id": network, "name": "History"}]})
    monkeypatch.setattr(tmdb, "watch_providers", lambda kind, tid: providers)
    return ctx


@pytest.mark.parametrize(("on", "network", "mark"), [(False, 65, "disney"), (True, 65, "net-65"), (True, 99, "disney")])
def test_network_marks_change_the_mark_but_not_the_collection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, on: bool, network: int, mark: str
) -> None:
    ctx = on_history(tmp_path, monkeypatch, network)
    ctx.sources.settings.network_marks = on
    title = ctx.sources.title("tv", 1, "Project Blue Book", remember=False)
    assert (title.service, title.service_name) == (mark, "Disney+")
    assert ctx.sources.service_mark("History") is None


def test_network_marks_keep_the_streaming_mark_for_its_collection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = on_history(tmp_path, monkeypatch, 65)
    marks = ctx.sources.marks
    assert marks is not None
    monkeypatch.setattr(marks, "get", lambda offer, tmdb: "auto-151")
    providers: dict[str, RegionOffers] = {"CA": {"flatrate": [
        {"provider_id": 151, "provider_name": "BritBox", "logo_path": "/b.jpg", "display_priority": 1},
    ]}}  # fmt: skip
    monkeypatch.setattr(tmdb_of(ctx), "watch_providers", lambda kind, tid: providers)
    ctx.sources.settings.network_marks = True
    assert ctx.sources.title("tv", 1, "Ghosts", remember=False).service == "net-65"
    assert ctx.sources.service_mark("BritBox") == "auto-151"
