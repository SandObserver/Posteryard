import os
from collections.abc import Callable, Mapping

from posteryard import config, http, notify, quality
from posteryard.config import Config


def _flag(value: bool) -> str:
    return "true" if value else "false"


# Never show a secret here. People paste this list into public issues.
VALUES: dict[str, Callable[[Config], str]] = {
    "TMDB_API_KEY": lambda cfg: cfg.tmdb_api_key,
    "PLEX_URL": lambda cfg: cfg.plex_url,
    "PLEX_TOKEN": lambda cfg: cfg.plex_token,
    "JELLYFIN_URL": lambda cfg: cfg.jellyfin_url,
    "JELLYFIN_API_KEY": lambda cfg: cfg.jellyfin_api_key,
    "EMBY_URL": lambda cfg: cfg.emby_url,
    "EMBY_API_KEY": lambda cfg: cfg.emby_api_key,
    "DRY_RUN": lambda cfg: _flag(cfg.dry_run),
    "LIBRARIES": lambda cfg: ",".join(cfg.libraries),
    "ONLY_RATING_KEYS": lambda cfg: ",".join(sorted(cfg.only_rating_keys)),
    "QUALITY_MIN_VIDEO": lambda cfg: cfg.quality.video.value,
    "QUALITY_MIN_HDR": lambda cfg: cfg.quality.hdr.value,
    "QUALITY_MIN_AUDIO": lambda cfg: cfg.quality.audio.value,
    "QUALITY_ACCESSIBILITY": lambda cfg: ",".join(b.value for b in quality.ACCESSIBILITY if b in cfg.accessibility),
    "STATUS_LABELS": lambda cfg: _flag(cfg.status_labels),
    "MAINTAINERR_URL": lambda cfg: cfg.maintainerr_url,
    "STREAMING_REGIONS": lambda cfg: ",".join(cfg.regions),
    "NETWORK_MARKS": lambda cfg: _flag(cfg.network_marks),
    "FANART_API_KEY": lambda cfg: cfg.fanart_api_key,
    "APPLE_ART": lambda cfg: _flag(cfg.apple_art),
    "TEXT_CHECK": lambda cfg: _flag(cfg.text_check),
    "LOGO_LANGUAGES": lambda cfg: ",".join(cfg.logo_languages),
    "PREFER_WORDMARK": lambda cfg: _flag(cfg.prefer_wordmark),
    "EPISODE_THUMBNAILS": lambda cfg: cfg.episodes.value,
    "COLLECTION_POSTERS": lambda cfg: _flag(cfg.collection_posters),
    "SERVICE_COLLECTIONS": lambda cfg: _flag(cfg.service_collections),
    "LIVE_TV": lambda cfg: _flag(cfg.live_tv),
    "NOTIFY_URLS": lambda cfg: " ".join(cfg.notify_urls),
    "NOTIFY_EVENTS": lambda cfg: ",".join(e.value for e in notify.Event if e in cfg.notify_events),
    "HEARTBEAT_URL": lambda cfg: cfg.heartbeat_url,
    "SWEEP_MINUTES": lambda cfg: str(cfg.sweep_minutes),
    "WEBHOOK_SECRET": lambda cfg: cfg.webhook_secret,
    "DAILY_AT": lambda cfg: f"{cfg.daily_at:%H:%M}",
    "LOG_LEVEL": lambda cfg: cfg.log_level.value,
    "LISTEN_PORT": lambda cfg: str(cfg.listen_port),
    "DATA_DIR": lambda cfg: str(cfg.data_dir),
}


def _shown(name: str, value: str, env: Mapping[str, str]) -> str:
    if not value:
        return "empty"
    if name in config.SECRETS:
        return f"hidden, from {name}_FILE" if env.get(f"{name}_FILE", "").strip() else "hidden"
    if not name.endswith("_URL"):
        return value
    # redact finds a password only after "://".
    return http.redact(value) if "://" in value or "@" not in value else "hidden"


def lines(cfg: Config, env: Mapping[str, str] = os.environ) -> list[str]:
    tz = env.get("TZ", "").strip()
    default = config.load({"TMDB_API_KEY": "default", "DATA_DIR": "/data", "TZ": tz})
    rows = [("TZ", tz or "empty", "", bool(tz))]
    for name, read in VALUES.items():
        value, usual = read(cfg), "" if name == "TMDB_API_KEY" else read(default)
        shown = _shown(name, value, env)
        if name == "STREAMING_REGIONS" and not env.get(name, "").strip():
            shown += f" ({cfg.regions_from})"
        rows.append((name, shown, usual, value != usual))
    width = max(len(name) for name, *_ in rows)
    changed = sum(row[3] for row in rows)
    return [
        f"{len(rows)} settings, {changed} changed from the default (*)",
        "",
        *(
            f"{'*' if differs else ' '} {name:<{width}}  {shown}{f'  (default {usual})' if differs and usual else ''}"
            for name, shown, usual, differs in rows
        ),
    ]
