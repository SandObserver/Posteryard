# How it works

[Back to the README](../README.md)

## What it makes

| Image | Design |
| --- | --- |
| Movie and show poster | Textless art and the title logo, laid out like an Apple TV tile, with a soft black fade where the logo needs it. One status or Maintainerr label sits above the logo. Under it, on movies only: quality badges, then accessibility badges; the logo moves up only as far as those lines need. A movie with more than one version gets the quality badges of its best version, judged only on the badge kinds that are on. Shows get their streaming service mark top left, clear of the unwatched count Plex draws top right. A title without a TMDB logo gets its name set in white. |
| Season poster | The same, with the season number large in the top left corner, and no service mark. Specials say `Specials` under the logo. Uses the season's own art, or a show image no other season uses. A season keeps that show image when seasons are added or removed. Crops and other versions of a picture count as the same picture. |
| Episode thumbnail | The episode's still from TMDB with a light bottom shade. When the server numbers episodes in another order than TMDB, such as DVD order, the still is found by the episode's TVDB or IMDb id. With `EPISODE_THUMBNAILS=titled`, the bottom is blurred and faded, with `EPISODE N` and the title. |
| Background | Textless art, no title. |
| Collection poster | See [Collections](#collections). |

The service mark and season number are black or white, whichever reads better where they sit, with no shadow behind the mark. When a dark logo reads on the art, like Apple TV's New Releases row, the logo and badges are dark and the fade is left off. A one-colour logo is drawn dark itself, so every poster of a show keeps one logo design. A one-colour logo whose own colour does not reach 3:1 contrast with the art behind it is drawn white. Everywhere else the logo is white. On dark art, where the logo, labels and badges already read, there is no fade. Otherwise the logo sits over the fade, deepened where needed so it always reads.

## Where the art comes from

For a movie or show, Posteryard tries these sources in order and uses the first clean picture:

1. TMDB's textless posters.
2. With `APPLE_ART=true`, the key art from the title's Apple TV page. It is found through the title's Apple TV id on Wikidata, in the store of your first streaming country. Apple can change its pages without notice.
3. TMDB backdrops.
4. With `FANART_API_KEY`, fanart.tv's posters, then its backdrops. fanart.tv also fills in a missing title logo.

Backgrounds come from TMDB's textless backdrops, then, with `FANART_API_KEY`, from fanart.tv.

Art that prints the title or other large text is rejected, even when TMDB marks it as textless. `TEXT_CHECK=false` skips this check: Posteryard then uses about 350 MB less memory and renders much faster, but trusts TMDB's text-free label. In a test library, 3 to 5 in 100 posters then showed the title twice. Leave `APPLE_ART` off with `TEXT_CHECK=false`: Apple TV art is not labelled text-free, and about 1 in 6 has the title printed on it.

The title logo comes from TMDB, in the first of your `LOGO_LANGUAGES` that has one. When TMDB has both a wide logo with the name and a square emblem, `PREFER_WORDMARK=true` picks the wide one. A logo with a promotion printed on it, such as "exclusive", "only on" or "in theaters", is skipped for the next one. When no clean logo is left, the name is set in text. `TEXT_CHECK=false` turns this check off.

`art next`, `art set` and the [labels](commands.md#plex-labels) always win over the automatic choice.

## Labels

With `STATUS_LABELS=true`, a coloured label sits above the title: `JUST ADDED` for 14 days after a title arrives, `NEW EPISODE` or `NEW SEASON` for 7 days after one arrives, and `NEW SEASON OCT 21` from 30 days before a premiere. Labels sit above the logo, so they never move it.

With `MAINTAINERR_URL`, a title in a Maintainerr collection that deletes after a number of days gets a red label counting down to that day: `LEAVING IN 5 DAYS`, then `LEAVING TOMORROW`, then `LEAVING TODAY`. It stays when `STATUS_LABELS=false`.

## Streaming service

The streaming service is the first subscription, free or ad-supported offer in `STREAMING_REGIONS`, from TMDB's watch provider data by [JustWatch](https://www.justwatch.com). Posteryard goes through the countries in order and takes the first offer it finds. With `STREAMING_REGIONS` empty, the countries are the one of your `TZ`, then the US. A `TZ` with no country, such as `UTC` or `CET`, gives the US only. The startup log shows the countries in the `Region` row. Stores, live TV, cable on-demand services such as Spectrum On Demand, and add-on channels sold through Amazon, Apple TV or Roku are skipped. When that service's mark is left out, the poster has no mark; Posteryard does not move on to the next offer.

With `NETWORK_MARKS=true`, a show is marked with its network from TMDB instead: CBS for Tracker, Channel 4 for Taskmaster. A network that is one of the built-in services uses that mark. Any other network gets its TMDB logo in one colour. When TMDB lists several networks, the first one with a usable logo is used, which is not always the main one. A show whose networks have no usable logo keeps its streaming service. Service collections still go by streaming service.

Built-in marks: Netflix, Prime Video, Apple TV, Disney+, HBO Max, Hulu, Paramount+, Peacock, YouTube, Crave, Crunchyroll, Tubi, Pluto TV, Starz, MUBI, Viaplay, Sky, NOW, RTL+, Movistar Plus+, Channel 4 and ADN. Any other service gets its TMDB network logo in one colour, such as Exxen, SkyShowtime, U-NEXT, JioHotstar, BINGE, discovery+ or Shudder. When TMDB has no such logo, or the logo would lose its letters or turn into a block or loose specks in one colour, the mark is cut from the service's TMDB icon. When the icon would too, the poster has no mark.

## Collections

`COLLECTION_POSTERS=true` gives every collection a poster:

- A collection named after a streaming service, such as `Netflix` or `Netflix Movies`, gets Apple TV's channel tile: its newest show's art and logo over a band in the service's colour with its mark. Services Apple TV has no band for take the accent colour from their own site or app, darkened until the white mark reaches 7:1 contrast. A service without a known colour gets a grey band.
- Other collections get Apple TV's category tile: the newest title's art recoloured in two colours from Apple TV's genre tiles, with the collection's name bottom left (bottom right for right-to-left scripts). Collections named like an Apple TV genre, such as `Comedy` or `Sci-Fi`, use that genre's colours. The name is always kept at 4.5:1 contrast.

`SERVICE_COLLECTIONS=true` keeps a collection for each service with at least 3 shows in each TV library. Posteryard only changes collections it made; they carry the `posteryard-collection` label. You can rename them. A show the server has not matched, or TMDB no longer has, stays in the collections it is in. Nothing changes while `DRY_RUN` is on or `ONLY_RATING_KEYS` is set. Leave it off if another tool already makes these, and use `COLLECTION_POSTERS`.

## Live TV

`LIVE_TV=true` gives every show and movie in the Live TV guide a poster. It works with Plex and Jellyfin, not with Emby.

- A title that matches exactly one TMDB title gets a poster in the library style, without a label. When the guide gives a movie's year, only TMDB titles released within a year of it count. When several TMDB titles have that exact name, the one with at least 3 times the votes of the next is used; otherwise none. A note at the end of the guide title, such as `(Tekrar)`, is left out. Case and accents do not count. The logo is in the language of the guide's title. When TMDB has no logo in that language, the guide's title is written out. TMDB must have art in poster shape; a title with only wide art gets one of the posters below.
- A title with its own picture in the guide gets that picture with the title. A picture that several titles share, such as a channel promo, is not a title's own. A picture more than 4 times wider than high, or more than 4 times higher than wide, is left out.
- Any other title, and a block named after its channel, gets its channel's logo, large, over the logo's own colours blurred, with the title below. A dark logo sits on a light wash of its colours. A channel without a logo, or with an empty one, gives the title on dark grey.
- These posters carry the channel's logo in its own colours, where a TV show poster carries its streaming mark. Plex keeps one guide entry for a title on several channels, so its poster has no channel logo. When the title is left on one channel in the next 4 days, the poster is made again with that channel's logo.
- Plex's own guide, used with antenna tuners, comes with artwork. There only titles found on TMDB get a Posteryard poster; the rest keep Plex's image.
- Posteryard does not download a guide picture or channel logo from its own machine, a link-local address or a cloud metadata service, also after a redirect. Your media server and other hosts on your network are allowed. A redirect from TMDB, Wikidata or Apple TV gets the same check.

Plex rebuilds the guide at every guide refresh, about once a day, and shows the guide's own images again. Posteryard checks at the next sweep and selects its posters again without uploading them twice. Plex deletes these uploads when it cleans bundles, once a week by default and when a tool such as ImageMaid asks for it. Posteryard checks at every sweep and uploads them again. Plex can return the wrong entry for a title that starts another title, such as "News" and "News at Ten". Posteryard then puts the poster on the entry by its id. The channel logos left of the guide come from the guide; Plex takes no upload there. `posteryard preview --live-tv` saves all guide posters to a folder without changing the server.

Jellyfin keeps each airing as its own item, so every airing in the next 4 days gets the show's poster, about 60 KB each. Jellyfin keeps it until the guide changes that airing. Posteryard reads guide pictures from the XMLTV guide Jellyfin uses. A guide set up as a file path, one Posteryard cannot reach, one with more than about 4 million entries, or one that declares its own entities gives no guide pictures; the posters are made without them. If the guide's address redirects, the new address must pass the same check as a guide picture. The channel logos in Jellyfin stay as they are.

## When it runs

- **Webhook**: a new title is handled right away. A new episode also refreshes its season and show.
- **Sweep**, every `SWEEP_MINUTES` (15): titles added or changed since the last sweep, titles Maintainerr lists, and failed titles due for a retry.
- **Full pass**, daily at `DAILY_AT` and after an update or settings change: the whole library. Titles the server no longer has are forgotten.

Webhook and label changes go ahead of a running full pass.

Images that would come out the same are not rendered or uploaded again. If you change an image in Plex by hand, Posteryard leaves it alone until you run `forget TITLE`. Failed titles are retried from 15 minutes up to every 12 hours. See [Alerts](alerts-and-monitoring.md#alerts) for what is sent when, and [Monitoring](alerts-and-monitoring.md#monitoring) for health checks.

## What it changes

Posteryard changes images, removes the `posteryard-next` label, and keeps the collections it made. It never edits titles, descriptions or other metadata, and it has no access to your media files. With `DRY_RUN=true` it changes nothing.

| What | When | How to undo |
| --- | --- | --- |
| Posters, backgrounds and episode thumbnails | For every title in `LIBRARIES`. Plex images are locked, so a refresh keeps them. | `restore --all` gives every image back and unlocks it. `EPISODE_THUMBNAILS=off` gives back episode thumbnails only. `posteryard-ignore` stops changes to one title. |
| Collection posters | With `COLLECTION_POSTERS` or `SERVICE_COLLECTIONS`. | `restore --all`. |
| The `posteryard-next` label | Removed after the art is switched, and from an episode right away. No other label on a title is added or removed. | Nothing to undo. |
| Live TV guide posters | With `LIVE_TV`, on Plex and Jellyfin. | Set `LIVE_TV=false`. On Plex, the next guide refresh brings back the guide's own images. On Jellyfin, airings keep the poster until they end. |
| Collections | With `SERVICE_COLLECTIONS`: created per service, shows added and removed, and deleted below 3 shows. Only collections with the `posteryard-collection` label. | Delete the collections with the `posteryard-collection` label. |

On Jellyfin and Emby, a new background replaces all of a title's backgrounds, and `restore --all` deletes the uploaded image and refreshes the item, so the server downloads its own art again. An image you uploaded before Posteryard is not kept.
