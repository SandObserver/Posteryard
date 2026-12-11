# Jellyfin and Emby

[Back to the README](../README.md)

This guide goes from install to the first posters on Jellyfin or Emby. Notes marked **Emby** show where Emby differs. For Plex, see [Getting started](../README.md#getting-started).

You need [Docker](https://docs.docker.com/get-started/get-docker/) and a free [TMDB API key](https://www.themoviedb.org/settings/api). Posteryard is tested on Jellyfin 12.4 and Emby 4.10.3. Emby Premiere is not needed.

## 1. Make an API key

In Jellyfin, open **Dashboard > API Keys** and choose **New API Key**. Enter `Posteryard` as the **App name**, choose **Create**, and copy the key.

![The Jellyfin API Keys page with a key named Posteryard](jellyfin-api-key.png)

> **Emby:** open **API Keys** in the Emby dashboard and add a key named `Posteryard`.

## 2. Note your library names

Open **Dashboard > Libraries > Libraries**. Write down the names of the libraries you want posters for, exactly as shown, such as `Movies` and `Shows`.

## 3. Create the compose file

Save this as `compose.yml` and replace the example values.

```yaml
services:
  posteryard:
    image: ghcr.io/sandobserver/posteryard:latest
    container_name: posteryard
    restart: unless-stopped
    init: true
    read_only: true
    tmpfs:
      - /tmp
    cap_drop:
      - ALL
    security_opt:
      - no-new-privileges:true
    mem_limit: 1536m
    pids_limit: 512
    environment:
      - TMDB_API_KEY=your-tmdb-api-key
      # Jellyfin's network address. Not localhost.
      - JELLYFIN_URL=http://192.168.1.10:8096
      - JELLYFIN_API_KEY=your-jellyfin-api-key
      - LIBRARIES=Movies,Shows
      - TZ=America/New_York
      - DRY_RUN=true
    volumes:
      - ./data:/data
    ports:
      - "8000:8000"
```

> **Emby:** use `EMBY_URL=http://192.168.1.10:8096` and `EMBY_API_KEY=your-emby-api-key` in place of the two Jellyfin lines. Set only one server.

If the server runs in Docker on the same network, set the address to its container name, such as `http://jellyfin:8096`.

## 4. Start it

```sh
mkdir -p ./data && sudo chown 1000:1000 ./data
docker compose up -d
```

`docker logs -f posteryard` shows progress. The last line of the startup summary is `Mode` with `DRY_RUN, previews only, nothing is uploaded`.

## 5. Check the preview

The server is not changed yet. Posteryard saves each poster to `data/previews`. The file name starts with the item id and ends with the title, such as `65c431434e9fe18695d630bad79e8bc1-poster-the-matrix.jpg`. Open a few to check them.

## 6. Go live

Change `DRY_RUN=true` to `false` and run `docker compose up -d` again. The log shows `poster uploaded` for each title. Open a library in Jellyfin to see the new posters.

![A Jellyfin movie library with Posteryard posters](jellyfin-library.jpg)

## 7. New titles right away

Without this step, new titles get posters within 15 minutes.

1. Add `WEBHOOK_SECRET=` and any long random text to `compose.yml`, such as the output of `openssl rand -hex 16`. Run `docker compose up -d`.
2. In Jellyfin, open **Dashboard > Plugins** and choose **Available**. Search for **Webhook**, open it and choose **Install**. Restart Jellyfin.
3. Open **Dashboard > Plugins**, open **Webhook** and choose **Settings**. Choose **Add Generic Destination** and set:
   - **Webhook Url**: `http://SERVER-IP:8000/webhook/YOUR-WEBHOOK-SECRET`
   - **Notification Type**: **Item Added**
   - **Send All Properties (ignores template)**: on

   Leave every **Item Type** on. Choose **Save**.
4. In **Dashboard > Scheduled Tasks**, run **Webhook Item Added Notifier** once (▶). Then restart Jellyfin. Jellyfin 12.4 sends nothing until you do.

   ![The play button of Webhook Item Added Notifier in Scheduled Tasks](jellyfin-webhook-task.png)

New titles now get posters within about two minutes.

> **Emby:** no plugin is needed. Open **Notifications** in the Emby dashboard and add a **Webhooks** notification with the same URL and the event **New Media Added**. Both request types work.

## On Unraid

Install **Posteryard** from **Apps**. Leave **Plex URL** and **Plex Token** empty. Fill in **Jellyfin URL**, **Jellyfin API Key** and **Libraries**, or **Emby URL** and **Emby API Key**. Previews land in `/mnt/user/appdata/posteryard/previews`. The webhook port is `8098`, not `8000`.

## Differences from Plex on Jellyfin

- The [labels](commands.md#plex-labels) are Jellyfin **tags**. Add them in **Edit metadata > Tags**.
- Jellyfin has no image lock. It keeps an uploaded image unless you refresh with **Replace existing images**.
- Posteryard never replaces a poster or background file in the media folder, such as `poster.jpg` or `backdrop.jpg` from Radarr or Sonarr, while **Save artwork into media folders** is off. Jellyfin would bring the old file back at the next library scan. Posteryard reports such a title as failed. With the setting on and the media folder writable for Jellyfin, Jellyfin replaces the files itself.
- Live TV posters (`LIVE_TV`) go on every airing. See [Live TV](how-it-works.md#live-tv).
- A season without a season number, such as Jellyfin's **Season Unknown**, and its episodes keep their server images.
- Jellyfin collections belong to no library. `COLLECTION_POSTERS` covers all of them, and `SERVICE_COLLECTIONS` keeps one set for all TV libraries in `LIBRARIES`.

## Differences from Plex on Emby

- The [labels](commands.md#plex-labels) are Emby **tags**. Add them in **Edit metadata > Tags**.
- Emby keeps an uploaded image unless you refresh with **Replace existing images**. Posteryard does not lock items, because a locked item gets no metadata updates.
- Posteryard never replaces a poster or background file in the media folder, such as `poster.jpg` or `backdrop.jpg`, while **Save artwork into media folders** is off. Emby would delete the file. Posteryard reports such a title as failed. With the setting on and the media folder writable for Emby, Emby replaces the files itself.
- A refresh with **Replace all metadata** removes tags, including Posteryard's labels.
- Live TV posters (`LIVE_TV`) are not supported on Emby. Emby Live TV needs Emby Premiere.

To move from Plex or Jellyfin to Emby, start with a new data folder. The data folder belongs to one server, and Posteryard refuses to start with a data folder from another server.
