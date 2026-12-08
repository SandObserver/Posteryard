# Contributing

## Setup

```sh
uv sync
```

Python 3.13. `onnxruntime` has no Python 3.14 wheels for Intel Macs, and none at all after 1.23, so Intel Macs stay on `onnxruntime` 1.23 while Linux and the image get the latest.

Pillow shapes Arabic, Hebrew, Persian and Indic text only when it can load FriBiDi. Install `libfribidi0` on Debian and Ubuntu, or `fribidi` with Homebrew. `uv run python -c "from PIL import features; print(features.check('raqm'))"` prints `True` when it works. Without it, `preview` prints a warning and draws those titles wrongly. The image always has it.

## Run it locally

Put your settings in `.env` (ignored by git), one `NAME=value` per line. Quote a value that has spaces: `LIBRARIES="Movies,TV Shows"`. Then:

```sh
uv run --env-file .env posteryard preview "The Office"
uv run --env-file .env posteryard serve
```

`--env-file` passes the settings to that one command only, and warns about a line it cannot read. `DATA_DIR` defaults to `./data`. `preview` never writes to the server. Keep `DRY_RUN=true` for `serve` unless you test uploads on a server you own.

To send `serve` a test webhook, use the `WEBHOOK_SECRET` from `.env` and the key or id of a title on your server:

```sh
# Plex
curl -F 'payload={"event":"library.new","Metadata":{"ratingKey":"12345"}}' http://localhost:8000/webhook/YOUR-WEBHOOK-SECRET
# Jellyfin
curl -H 'Content-Type: text/plain' -d '{"NotificationType":"ItemAdded","ItemId":"ITEM-ID"}' http://localhost:8000/webhook/YOUR-WEBHOOK-SECRET
# Emby
curl -F 'data={"Event":"library.new","Item":{"Id":"123"}}' http://localhost:8000/webhook/YOUR-WEBHOOK-SECRET
```

`tests/test_live_server.py` reads your server and checks that its answers still have the shape Posteryard reads. It never writes. It runs only when you ask for it:

```sh
POSTERYARD_LIVE=1 uv run --env-file .env pytest -m live --no-cov
```

To run the checks before each commit and the tests before each push:

```sh
uv tool install pre-commit
pre-commit install --hook-type pre-commit --hook-type pre-push
```

The hooks also check that `uv.lock` matches `pyproject.toml`. After changing a dependency, run `uv lock`.

## How it fits together

A title goes through these modules in order:

| Module | Job |
| --- | --- |
| `service.py` | Webhook server, sweep, daily full pass and the work queue. |
| `worker.py` | Handles one item: labels, overrides, plans, upload or preview, failures and alerts. |
| `pipeline.py` | Plans the images for one item and fingerprints each plan before anything is drawn. |
| `settings.py`, `sources.py`, `measures.py` | What a plan reads: the settings, art and metadata from TMDB, fanart.tv and Apple TV, and measurements of art and logos saved in `state.db`. `pipeline.Context` holds one of each. |
| `artwork.py`, `ocr.py` | Choose TMDB art and logos; reject art with printed text. |
| `render/` | Draw the designs: `designs.py` composes, `category.py` draws collection tiles, `lines.py` places the lines under the logo, `badges.py` and `layers.py` draw parts. `layers.font_for` picks a fallback font for scripts Inter lacks. |
| `store.py` | SQLite state: what was uploaded, overrides, cached art choices. |
| `overrides.py`, `custom_art.py` | Art set by hand: the override record and its labels; downloading, checking and saving custom art. |
| `encode.py` | The JPEG Posteryard uploads, with the marker that tells its own images apart. |
| `status.py` | Status labels such as JUST ADDED and LEAVING IN 3 DAYS. |
| `plex.py`, `jellyfin.py` | The media servers, behind the `MediaServer` protocol in `server.py`. Jellyfin and Emby (`jellyfin.py`) answer with Plex-shaped items. |
| `tmdb.py`, `fanart.py`, `apple.py`, `maintainerr.py`, `http.py` | Outside services. Every request goes through `http.request`. It hides a parameter or header whose name marks a credential (`SECRET_PARTS` in `http.py`) in logs and errors. |
| `notify.py` | Alerts. Apprise sends them with its own HTTP client, so the limits and redaction in `http.py` do not apply. Never put a credential in alert text. |
| `services.py`, `automarks.py` | Streaming marks: built-in marks first, then TMDB network logos matched through `src/posteryard/assets/networks.json` (and `provider_networks.json` for a service with no network in the region), then a cut of the provider icon. |
| `cli.py`, `config.py`, `settings_list.py` | Commands, settings, and the list `posteryard config` prints. |
| `livetv.py` | Live TV: reads the guide from Plex or Jellyfin (`GuideServer` in `server.py`), matches titles on TMDB, uploads guide posters and selects them again after a guide refresh. `render/livetv.py` draws the title, frosted and guide picture cards, and puts the channel logo in the corner of TMDB posters. |
| `why.py` | The `why` command: checks a poster's art candidates again and names the reason for each. |
| `logfmt.py` | The log format and the startup block. |
| `hints.py` | The `error_type` and hint for a failure the user can fix. Add each new type to `docs/troubleshooting.md`. |

Log a short fixed message and put the values in `extra`: `log.info("poster uploaded", extra={"title": name})`. Keys must not be `LogRecord` attribute names, such as `name`, `module` or `thread`: logging raises `KeyError`.

## Scripts in `tools/`

| Script | Job | Needs |
| --- | --- | --- |
| `build_marks.py` | Turns `assets/marks-src` into the white marks in `src/posteryard/assets/marks`. | |
| `build_fonts.py` | Fetches the fallback fonts for scripts Inter lacks. | Internet |
| `build_networks.py` | Rebuilds `networks.json` and `provider_networks.json` in `src/posteryard/assets` from TMDB. | `TMDB_API_KEY` |
| `ocr_readings.py` | Adds real OCR readings to `tests/ocr_readings.json`. `--check` reads every saved image again and exits 1 when a decision got worse. | `TMDB_API_KEY` |
| `record_answers.py` | Records real TMDB, fanart.tv, Wikidata and Apple TV answers in `tests/recorded_answers.json`, without credentials. `--check` reads the live services and exits 1 when an answer changed shape. | `TMDB_API_KEY`, optional `FANART_API_KEY` |
| `unraid_template.py` | Writes the settings help and `<Changes>` in `templates/posteryard.xml` from `README.md` and `CHANGELOG.md`. `--check` exits 1 when the settings are out of date. | |
| `dockerhub_description.py` | Prints `README.md` as the Docker Hub overview. | |

Run each with `uv run python tools/<script>`.

## Adding a streaming mark

1. Put the logo in `assets/marks-src/<key>.svg`. It must be public domain or CC0. Add its source and license to `assets/marks-src/SOURCES.md`. Use a `.png` only when no vector version exists; its white ink becomes the mark.
2. Run `uv run python tools/build_marks.py` and commit the new file in `src/posteryard/assets/marks`.
3. In `src/posteryard/services.py`, add the provider names TMDB uses to `SERVICE_PATTERNS` and the display name to `NAMES`.
4. Add the provider names to `test_new_services_and_add_on_channels` in `tests/test_services.py`. `test_every_service_has_a_built_in_mark` fails when a key in `NAMES` has no mark file.
5. Add the service to the "Built-in marks" list in `docs/how-it-works.md`.

## Adding an art source

1. Write a module such as `fanart.py`. Send every request through `http.request`. Put the credential in a parameter or header whose name holds a part in `SECRET_PARTS` in `http.py`, such as `token`, `secret` or `apikey`, or is named exactly `key`. Then logs and errors hide it. A name such as `access_key` is not hidden: add its exact name to `SECRET_PARAMS` or `SECRET_HEADERS`. Open downloaded images with `tmdb.open_image`.
2. Add its setting to `config.py`, and its name to `SECRETS` if it is a credential. Then add it everywhere a new setting goes, as "Before opening a PR" lists.
3. In `sources.py`, make `source_of` and `fetch_art` know its addresses. An address they do not know is fetched as a TMDB path. Add it to `Sources.art_order`, and to `logo` or `backdrop` if it has logos or backgrounds.
4. Name it where the texts list sources: `_no_art` and `_season_posters` in `pipeline.py`, and `_votes` in `why.py`.
5. In `worker.py`, return its name from `_upstream` for its hosts, and add it to the `resolve` loop in `Worker.process`. Otherwise its outages alert as `rendering` and never clear.
6. Add its switch to `Service.settings_signature`, so a change starts a full check, and to `Service.banner`.
7. Add a test module that patches `http.request`, and describe the source in `docs/how-it-works.md`.

## Adding a media server

1. Write a class that implements `MediaServer` in `server.py`, and `GuideServer` if the server has a Live TV guide. Set `name`, `collections_per_library`, `has_guide`, and a `server_id` with its own prefix. Return items in the Plex shape, as `jellyfin.py` does.
2. Add its settings to `config.py` and `SECRETS`, and the server to `require_server`. Then add it everywhere a new setting goes, as "Before opening a PR" lists.
3. Build it in `media_server` in `cli.py`. If it has a guide, name it in the Live TV messages there.
4. Read its webhook in `parse_webhook` and in the event branches of `do_POST` in `service.py`.
5. `Worker` treats a selected image that starts with `upload://` as Posteryard's own (`worker.py`). Check that the new server can tell its uploads apart the same way, or through `Store.is_upload`.
6. Subclass `FakeServer` in tests that need only a few calls. Test the class itself against a fake `http.request`, as `tests/test_jellyfin.py` does. Run `tests/test_live_server.py` against a real server.
7. Add a docs page such as `docs/jellyfin-and-emby.md`, and link it from the README.

## Before opening a PR

CI runs the same checks:

```sh
uv run --locked ruff format . && uv run --locked ruff check . && uv run --locked mypy && uv run --locked pytest -n auto
```

The tests need no API keys and no internet connection. `tests/conftest.py` fails a test that looks up or connects to anything but localhost, and runs every test in UTC. Ruff limits each function's complexity, branches and arguments. Split a new function that goes over a limit instead of adding a `noqa`. `pytest` measures coverage and fails below 85% or on any warning. While you work, `uv run --locked pytest -n auto -m "not slow" --no-cov` skips the tests marked `slow`, about two thirds of the test time. Mark a new test that takes 3 seconds or more with `@pytest.mark.slow`. A test still running after 120 seconds prints the stack of every thread. CI runs every test. CI also lints the workflows with `uv run --only-group workflows actionlint` and `uv run --only-group workflows zizmor --offline .github`, and scans the image with Grype; a fixable critical vulnerability fails the build.

Shared test doubles live in `tests/fakes.py`. `FakeServer` and `FakeTmdb` subclass the real `MediaServer` and `Tmdb`, so mypy checks every override; a test overrides only the calls it needs. A helper that more than one test module uses goes there too. Never import from another test module. Replace a method in a test with `monkeypatch.setattr`, not assignment. Code that reads the clock takes it from an attribute such as `Service.now` or `LiveTv.now`, so a test can set the time.

Render a few titles with `uv run posteryard preview` and look at them. A change that alters rendered images must bump `DESIGN_VERSION` in `src/posteryard/pipeline.py`. Without it, unchanged fingerprints keep old images in Plex. A change that alters only some posters can instead record what it changes in the plan inputs, as `ink` and `logo_ink` do, so only those posters are drawn again. The bump also measures the fade and logo ink of every poster again.

A change to a Live TV design bumps `LIVE_VERSION` in `src/posteryard/render/livetv.py` instead. It re-uploads only the guide posters.

`tests/test_golden.py` compares every design with the reference images in `tests/golden`. It fails when the output changes and `DESIGN_VERSION` (or `LIVE_VERSION` for a Live TV design) does not. It also fails when a channel band, brand colour, category palette or built-in mark changes, or a band, brand colour or palette is added, without a `DESIGN_VERSION` bump: these are drawn, but not part of the fingerprint. A new mark passes. After bumping, write the references again and commit them:

```sh
UPDATE_GOLDEN=1 uv run pytest --no-cov tests/test_golden.py
```

`UPDATE_GOLDEN=tile,channel` writes only the named references, for a new design. A failed comparison saves `expected.png`, `actual.png` and `diff.png` and prints their folder. Red pixels in the diff are the ones that count as changed.

`tests/test_recorded_answers.py` reads the recorded answers through the real clients. After an outside service changes, run `uv run python tools/record_answers.py --check`, then record again.

`tests/test_ocr_readings.py` checks the text rule against what OCR read on real TMDB art, kept as text in `tests/ocr_readings.json`. Add art the rule judges wrongly with `TMDB_API_KEY=... uv run python tools/ocr_readings.py movie:ID:/path.jpg=clean`, or `=text` for art with printed text. After a `rapidocr` or `onnxruntime` update, run `tools/ocr_readings.py --check` on Linux or an Apple silicon Mac. Intel Macs use an older `onnxruntime` than the image. A change to the rule that changes past decisions bumps `TEXTLESS_RULE` in `artwork.py`, so cached choices are made again. A change to the logo choice bumps `LOGO_RULE`. `serve` deletes cached rows from older versions at start.

A change to the database schema adds a new entry at the end of `MIGRATIONS` in `src/posteryard/store.py`. Never edit an entry that was released.

A new setting also goes into `settings_list.py`, the Unraid template, `templates/posteryard.xml`, and `site/settings.json`. The template takes each setting's description and default from its row in the `README.md` Settings table. Add the field with its name, display and mask, then run `uv run python tools/unraid_template.py`. `tests/test_unraid.py` fails when the settings are out of date, a template default does not load, or a template setting has no README row.

## Website

`site/` builds the landing page at https://posteryard.sandobserver.com. The version comes from `CHANGELOG.md`. Cloudflare Pages rebuilds the site on every push to `main`.

The install block comes from `site/public/setup.mjs`. The build fails when its compose file or `docker run` command differs from `README.md`, so change both together.

The settings section reads `site/settings.json`: each setting's label, control, default and choices. `tests/test_site_settings.py` fails when that file disagrees with `config.py` or the README, and names each setting that is missing. A setting the page leaves out goes under `elsewhere`, with the reason.

```sh
cd site && npm ci && npm run build
```

The build fails if a section it reads is missing from `README.md`.

The Plex preview shows either 12 random movies or 12 random shows from `site/posters.json` on each visit, as one Plex library. Each entry needs two WebP images in `site/public/img/posters`: `<id>.webp` at 400 x 600 and `<id>-240.webp` at 240 x 360, both converted from a `posteryard preview --tmdb` render made with `STREAMING_REGIONS=US`.

## Branches and PRs

- Branch: `type/short-description`, where type is `feat`, `fix`, `perf`, `security`, `refactor`, `docs`, `chore` or `release`.
- PR title: `Type: short description`, lowercase after the colon, where Type is `Fix`, `Feature`, `Add`, `Improve`, `Refactor`, `Security`, `Docs` or `Release`. `perf` and `chore` branches take `Improve`. The `PR title` check fails any other title.
- User-visible changes go under `Unreleased` in [CHANGELOG.md](CHANGELOG.md), one line each.

## Releases

Semantic versioning. Move the `Unreleased` entries in [CHANGELOG.md](CHANGELOG.md) under the new version with its date, set `version` in `pyproject.toml`, run `uv lock`, merge, and push a `vX.Y.Z` tag. The tag runs the CI checks, which build and check each platform on its own native runner. The release then pushes those images by digest, stops if a pushed image differs from the checked one, tags them `X.Y.Z`, `X.Y` and `latest` on `ghcr.io/sandobserver/posteryard`, copies the same image to `docker.io/sandobserver/posteryard`, publishes a GitHub release with the version's CHANGELOG section, and rewrites the Docker Hub page from `README.md` with `tools/dockerhub_description.py`, and opens a pull request that copies the release notes into the Unraid template and merges when its checks pass. That pull request needs the release GitHub App, through the secrets `RELEASE_APP_CLIENT_ID` and `RELEASE_APP_PRIVATE_KEY`. Docker Hub needs the repository secret `DOCKERHUB_TOKEN`, an access token with Read, Write and Delete. Docker Hub refuses to move an `X.Y.Z` tag, so a version cannot be published twice. If the Docker Hub copy fails, use Re-run failed jobs. The copy skips tags that already point at the image. The `Docker Hub page` workflow updates the page by hand. The release stops if the tag, `pyproject.toml` and a dated CHANGELOG section do not agree. A failed push job is safe to re-run: nothing is tagged until both platforms pass. The image carries an SBOM, build provenance and a GitHub attestation. A tag with a suffix, such as `v1.0.0-rc.1`, publishes a prerelease: only the `1.0.0-rc.1` image tag, and a GitHub release marked as prerelease.
