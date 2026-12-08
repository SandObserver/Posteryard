from typing import Any

import pytest

from posteryard import config, settings_list

BASE = {"TMDB_API_KEY": "tmdb-secret", "DATA_DIR": "/data"}


def _row(env: dict[str, str], name: str) -> str:
    rows = settings_list.lines(config.load(env), env)
    return next(row for row in rows if row[2:].split(" ")[0] == name)


def test_every_setting_has_a_row() -> None:
    files = {f"{name}_FILE" for name in config.SECRETS}
    known = config.NAMES - files - set(config.REMOVED_NTFY) - set(config.RENAMED)
    assert {"TZ", *settings_list.VALUES} == known


def test_only_changed_settings_are_marked() -> None:
    env = BASE | {"DRY_RUN": "TRUE", "LIBRARIES": "Films, Shows", "SWEEP_MINUTES": "15"}
    assert _row(env, "DRY_RUN").split() == ["DRY_RUN", "true"]
    assert _row(env, "SWEEP_MINUTES").split() == ["SWEEP_MINUTES", "15"]
    assert _row(env, "DATA_DIR").split() == ["DATA_DIR", "/data"]
    assert _row(env, "LIBRARIES").startswith("* LIBRARIES ")
    assert _row(env, "LIBRARIES").endswith("  Films,Shows  (default Movies,TV Shows)")
    assert settings_list.lines(config.load(env), env)[0] == "36 settings, 2 changed from the default (*)"


def test_no_secret_is_shown(tmp_path: Any) -> None:
    secrets = {name: f"hush-{name.lower()}" for name in config.SECRETS}
    secrets["NOTIFY_URLS"] = "ntfys://hush-notify@example.org/topic"
    secrets["HEARTBEAT_URL"] = "https://example.org/hush-heartbeat"
    (tmp_path / "token").write_text(secrets.pop("PLEX_TOKEN"))
    env = secrets | {
        "PLEX_TOKEN_FILE": str(tmp_path / "token"),
        "PLEX_URL": "http://me:hush-password@192.168.1.10:32400",
    }
    assert "hush" not in "\n".join(settings_list.lines(config.load(env), env))
    assert _row(env, "PLEX_TOKEN").endswith("  hidden, from PLEX_TOKEN_FILE")
    assert "192.168.1.10:32400" in _row(env, "PLEX_URL")
    assert "hush" not in _row(BASE | {"PLEX_URL": "me:hush@192.168.1.10:32400"}, "PLEX_URL")
    assert _row(BASE, "PLEX_TOKEN").split() == ["PLEX_TOKEN", "empty"]


@pytest.mark.parametrize(
    ("env", "row"),
    [
        ({}, "US (TZ is empty)"),
        ({"STREAMING_REGIONS": "de,us"}, "DE,US  (default US)"),
    ],
)
def test_the_region_row_says_where_it_comes_from(env: dict[str, str], row: str) -> None:
    assert _row(BASE | env, "STREAMING_REGIONS").endswith(f"  {row}")
