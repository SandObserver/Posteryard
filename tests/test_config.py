import ast
import zoneinfo
from datetime import time
from pathlib import Path

import pytest

from posteryard import config
from posteryard.config import ConfigError, EpisodeMode, load, misspelled, renamed, require_server, unknown_tz
from posteryard.quality import AudioLevel, Badge, HdrLevel, VideoLevel


def test_defaults() -> None:
    cfg = load({"TMDB_API_KEY": "example"})
    assert cfg.regions == ("US",)
    assert (cfg.quality.video, cfg.quality.hdr, cfg.quality.audio) == (VideoLevel.UHD, HdrLevel.HDR10, AudioLevel.ATMOS)
    assert cfg.text_check
    assert not load({"TMDB_API_KEY": "example", "TEXT_CHECK": "false"}).text_check


def test_quality_minimums_are_validated() -> None:
    cfg = load({"TMDB_API_KEY": "example", "QUALITY_MIN_VIDEO": "1080", "QUALITY_MIN_AUDIO": "OFF"})
    assert cfg.quality.video == VideoLevel.FULL_HD
    assert cfg.quality.audio == AudioLevel.OFF
    with pytest.raises(ConfigError, match="QUALITY_MIN_HDR"):
        load({"TMDB_API_KEY": "example", "QUALITY_MIN_HDR": "hdr12"})


def test_secrets_can_come_from_files(tmp_path: Path) -> None:
    (tmp_path / "tmdb").write_text("from-file\n")
    cfg = load({"TMDB_API_KEY_FILE": str(tmp_path / "tmdb")})
    assert cfg.tmdb_api_key == "from-file"
    with pytest.raises(ConfigError, match="not both"):
        load({"TMDB_API_KEY": "a", "TMDB_API_KEY_FILE": str(tmp_path / "tmdb")})
    with pytest.raises(ConfigError, match="PLEX_TOKEN_FILE could not be read: FileNotFoundError"):
        load({"TMDB_API_KEY": "a", "PLEX_TOKEN_FILE": str(tmp_path / "missing")})


def test_log_level() -> None:
    assert load({"TMDB_API_KEY": "a"}).log_level == "info"
    assert load({"TMDB_API_KEY": "a", "LOG_LEVEL": "DEBUG"}).log_level == "debug"
    with pytest.raises(ConfigError, match="LOG_LEVEL must be one of"):
        load({"TMDB_API_KEY": "a", "LOG_LEVEL": "loud"})


def test_tmdb_key_is_required() -> None:
    with pytest.raises(ConfigError):
        load({})


def test_service_settings() -> None:
    cfg = load({"TMDB_API_KEY": "example", "DRY_RUN": "false", "ONLY_RATING_KEYS": "1, 2", "DAILY_AT": "3:05"})
    assert cfg.dry_run is False
    assert cfg.only_rating_keys == frozenset({"1", "2"})
    assert cfg.daily_at == time(3, 5)
    assert load({"TMDB_API_KEY": "example"}).dry_run is True


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("DRY_RUN", "maybe"),
        ("DAILY_AT", "25:00"),
        ("SWEEP_MINUTES", "0"),
        ("SWEEP_MINUTES", "²"),
        ("LISTEN_PORT", "٨٠"),
    ],
)
def test_bad_service_settings(name: str, value: str) -> None:
    with pytest.raises(ConfigError, match=name):
        load({"TMDB_API_KEY": "example", name: value})


def test_an_empty_library_list_is_rejected() -> None:
    with pytest.raises(ConfigError, match="PLEX_LIBRARIES"):
        load({"TMDB_API_KEY": "example", "PLEX_LIBRARIES": " , "})


def test_serve_needs_one_server() -> None:
    with pytest.raises(ConfigError, match="Set PLEX_URL and PLEX_TOKEN, or"):
        require_server(load({"TMDB_API_KEY": "example"}))
    plex = {"TMDB_API_KEY": "example", "PLEX_URL": "http://plex.example:32400", "PLEX_TOKEN": "example"}
    require_server(load(plex))
    jellyfin = {"TMDB_API_KEY": "example", "JELLYFIN_URL": "http://jellyfin.example:8096"}
    with pytest.raises(ConfigError, match="both required"):
        require_server(load(jellyfin))
    require_server(load({**jellyfin, "JELLYFIN_API_KEY": "example"}))
    with pytest.raises(ConfigError, match="not PLEX_URL and JELLYFIN_URL"):
        require_server(load({**plex, **jellyfin, "JELLYFIN_API_KEY": "example"}))
    emby = {"TMDB_API_KEY": "example", "EMBY_API_KEY": "example"}
    with pytest.raises(ConfigError, match="EMBY_URL and EMBY_API_KEY are both required"):
        require_server(load(emby))
    require_server(load({**emby, "EMBY_URL": "http://emby.example:8096"}))
    with pytest.raises(ConfigError, match="not JELLYFIN_URL and EMBY_URL"):
        require_server(load({**jellyfin, **emby, "EMBY_URL": "http://emby.example:8096"}))


def test_libraries_setting_wins_over_the_plex_name() -> None:
    cfg = load({"TMDB_API_KEY": "example", "LIBRARIES": "Films,Series", "PLEX_LIBRARIES": "Movies"})
    assert cfg.libraries == ("Films", "Series")
    assert load({"TMDB_API_KEY": "example", "PLEX_LIBRARIES": "Movies"}).libraries == ("Movies",)


def test_poster_options() -> None:
    cfg = load({"TMDB_API_KEY": "example"})
    assert cfg.accessibility == frozenset()
    assert cfg.episodes == EpisodeMode.PLAIN
    assert cfg.logo_languages == ("en",)
    assert cfg.prefer_wordmark is True
    assert cfg.status_labels is True
    assert (cfg.collection_posters, cfg.service_collections) == (False, False)
    cfg = load(
        {"TMDB_API_KEY": "example", "QUALITY_ACCESSIBILITY": "SDH, ad", "EPISODE_THUMBNAILS": "off",
         "LOGO_LANGUAGES": "fr,EN", "PREFER_WORDMARK": "false"}
    )  # fmt: skip
    assert cfg.accessibility == frozenset({Badge.SDH, Badge.AD})
    assert cfg.episodes == EpisodeMode.OFF
    assert cfg.logo_languages == ("fr", "en")
    with pytest.raises(ConfigError, match="QUALITY_ACCESSIBILITY"):
        load({"TMDB_API_KEY": "example", "QUALITY_ACCESSIBILITY": "sdh,braille"})
    with pytest.raises(ConfigError, match="LOGO_LANGUAGES"):
        load({"TMDB_API_KEY": "example", "LOGO_LANGUAGES": "french"})


@pytest.fixture
def zones(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "zone.tab").write_text(
        "# comment\nGB\t+513030-0000731\tEurope/London\nUS\t+404251-0740023\tAmerica/New_York\n"
        "BE\t+5050+00420\tEurope/Brussels\n"
    )
    (tmp_path / "tzdata.zi").write_text(
        "Z Europe/London 0 E GMT/BST\nL Europe/London GB\nL Europe/Brussels CET\nL Etc/UTC UTC\nL Etc/UTC Zulu\n"
    )
    monkeypatch.setattr(zoneinfo, "TZPATH", (str(tmp_path / "missing"), str(tmp_path)))
    return tmp_path


@pytest.mark.usefixtures("zones")
@pytest.mark.parametrize(
    ("tz", "regions", "source"),
    [
        ("Europe/London", ("GB", "US"), "from TZ Europe/London"),
        (":Europe/London", ("GB", "US"), "from TZ :Europe/London"),
        ("GB", ("GB", "US"), "from TZ GB"),
        ("America/New_York", ("US",), "from TZ America/New_York"),
        ("UTC", ("US",), "TZ UTC has no country"),
        ("CET", ("US",), "TZ CET has no country"),
        ("", ("US",), "TZ is empty"),
    ],
)
def test_regions_come_from_the_time_zone(tz: str, regions: tuple[str, ...], source: str) -> None:
    cfg = load({"TMDB_API_KEY": "a", "TZ": tz})
    assert (cfg.regions, cfg.regions_from) == (regions, source)


@pytest.mark.usefixtures("zones")
def test_set_regions_win_over_the_time_zone() -> None:
    cfg = load({"TMDB_API_KEY": "a", "TZ": "Europe/London", "STREAMING_REGIONS": "de, us"})
    assert (cfg.regions, cfg.regions_from) == (("DE", "US"), "set by STREAMING_REGIONS")


def test_regions_fall_back_to_the_us_without_zone_data(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(zoneinfo, "TZPATH", ())
    assert load({"TMDB_API_KEY": "a", "TZ": "Europe/London"}).regions == ("US",)


@pytest.mark.parametrize(
    ("tz", "expected"),
    [
        ("Europe/Londn", ("Europe/Londn", "Europe/London")),
        ("europe/brussels", ("europe/brussels", "Europe/Brussels")),
        ('"Europe/London"', ('"Europe/London"', "Europe/London")),
        ("Europe/London ", ("Europe/London ", "Europe/London")),
        ("GB", ("GB", "Europe/London")),
        ("CET", ("CET", None)),
        ("Mars/Olympus", ("Mars/Olympus", None)),
        ("a" * 300, ("a" * 300, None)),
        ("Europe", ("Europe", None)),
        ("Europe/London", None),
        (":Europe/London", None),
        ("EST5EDT", None),
        ("<+03>-3", None),
        ("UTC", None),
        ("utc", None),
        ("Zulu", None),
        (" ", None),
        ("", None),
    ],
)
def test_an_unknown_time_zone_names_the_closest_one(
    zones: Path, tz: str, expected: tuple[str, str | None] | None
) -> None:
    (zones / "Europe").mkdir()
    (zones / "Europe" / "London").touch()
    assert unknown_tz({"TZ": tz}) == expected


def test_a_misspelled_setting_names_the_setting() -> None:
    env = {
        "PLEX_TOKN": "a",
        "plex_url": "b",
        "DRY-RUN": "c",
        "TMDB_API_KEY": "d",
        "PATH": "e",
        "PUID": "f",
        "PLEX_UID": "g",
    }
    assert misspelled(env) == [("DRY-RUN", "DRY_RUN"), ("PLEX_TOKN", "PLEX_TOKEN"), ("plex_url", "PLEX_URL")]


def test_a_name_beside_its_setting_or_from_a_container_link_is_not_misspelled() -> None:
    env = {"TMDB_API_KEY": "a", "TVDB_API_KEY": "b", "JELLYFIN_PORT": "c", "MAINTAINERR_PORT_6246_TCP": "d"}
    assert misspelled(env) == []
    assert misspelled({"TMDB_API_KEY_FILE": "/run/secrets/tmdb", "TMDB_KEY": "a"}) == []
    assert misspelled({"TMDB_KEY": "a"}) == [("TMDB_KEY", "TMDB_API_KEY")]


def test_every_setting_read_is_a_known_name() -> None:
    read = set()
    for node in ast.walk(ast.parse(Path(config.__file__).read_text())):
        if not isinstance(node, ast.Call):
            continue
        args = [ast.unparse(arg) for arg in node.args]
        if isinstance(node.func, ast.Attribute) and ast.unparse(node.func.value) == "env":
            name = node.args[0]
        elif "env" in args[:-1]:
            name = node.args[args.index("env") + 1]
        else:
            continue
        if isinstance(name, ast.Constant):
            read.add(name.value)
    assert len(read) > 30
    assert read <= config.NAMES


def test_an_old_setting_name_gives_the_new_one() -> None:
    assert renamed({"PLEX_LIBRARIES": "Movies"}) == [("PLEX_LIBRARIES", "LIBRARIES", "0.13.0", False)]
    assert renamed({"PLEX_LIBRARIES": "Films", "LIBRARIES": "Movies"}) == [
        ("PLEX_LIBRARIES", "LIBRARIES", "0.13.0", True)
    ]
    assert renamed({"LIBRARIES": "Movies", "PLEX_LIBRARIES": " "}) == []


def test_a_misspelled_old_name_suggests_the_new_one() -> None:
    assert misspelled({"PLEX_LIBRARYS": "Movies"}) == [("PLEX_LIBRARYS", "LIBRARIES")]
    assert misspelled({"PLEX_LIBRARYS": "Movies", "LIBRARIES": "Movies"}) == []
