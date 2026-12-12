# Troubleshooting

[Back to the README](../README.md)


Read the log first: `docker logs --tail 100 posteryard`. After a start, Posteryard prints the settings it runs with. After that, each line has the time in UTC, a level (`INF`, `WRN` or `ERR`), the message, and details such as the title and the reason:

```text
2026-10-04T19:50:02.001Z WRN msg="item failed" title="The Invite" key=20106 attempt=1 reason="TMDB has no textless art for The Invite"
```

When Posteryard knows the cause, the line also has an `error_type` and a short `hint`. The table below explains each `error_type`. The startup block links to this page under **Help**.

```text
2026-11-25T02:52:13.104Z WRN msg="item failed" title="2 Guns" key=06e1a127fc0151ae3c0bfeaf03915e93 attempt=1 error_type=media_folder_file reason="Jellyfin kept the new poster in its metadata folder" hint="Make the media folder writable for Jellyfin"
```

Only the first title with a cause shows the hint. When many titles fail for the same setup problem, one `more titles failed the same way` line gives the count. `LOG_LEVEL=debug` adds a `failure detail` line with the full reason and the address of the request.

`LOG_LEVEL=debug` also shows every item Posteryard checks.

| Message or reason | What to do |
| --- | --- |
| `setting not known, ignored` | A setting name is misspelled, so Posteryard uses the default. Rename the setting to the name in `did_you_mean`. |
| `setting renamed, the old name stops working in ...` | The setting in `setting` has a new name. Rename it to the name in `use` and keep its value. |
| `old setting name ignored, remove it` | Both the old name in `setting` and the new name in `use` are set. Posteryard uses the new name. Remove the old one. |
| `time zone not known, the clock runs on UTC` | `TZ` is misspelled, in quotes, or an old name such as `Asia/Calcutta`. `DAILY_AT` then counts in UTC. Set `TZ` to the name in `did_you_mean`, or to a name such as `America/New_York`. |
| `library not found` | One name in `LIBRARIES` is not on the server. `server_libraries` lists the server's movie and TV libraries. Copy the `LIBRARIES` line from `hint`, or keep only the names you want. |
| `has no movie or TV library named ...` | No name in `LIBRARIES` is on the server. The message lists the server's movie and TV libraries and the `LIBRARIES` line to set. |
| `has no movie or TV library` | The server has no movie or TV library. Add one on the server. |
| `not matched to TMDB, match it in ... to get a poster` | The title is unmatched, or matched by an agent without TMDB, IMDb or TVDB ids, such as HAMA. Posteryard skips it until it is matched. In Plex, choose **Fix Match** or **Refresh Metadata**. In Jellyfin and Emby, choose **Identify**. |
| `TMDB has no textless art for ...` | TMDB has no usable art yet. Set `FANART_API_KEY` to try fanart.tv too, use `art set` with your own image, or add the `posteryard-ignore` label. |
| `error_type=server_unreachable` | Posteryard cannot reach the server. Check `PLEX_URL`, `JELLYFIN_URL` or `EMBY_URL` from inside the container: `docker exec posteryard python -c "import urllib.request; urllib.request.urlopen('http://192.168.1.10:32400/identity')"`. A host name such as `jellyfin` works only when both containers share a Docker network. Otherwise use the server's IP address. |
| `error_type=server_auth` | The server refused the key. `PLEX_TOKEN`, `JELLYFIN_API_KEY` or `EMBY_API_KEY` is wrong or was removed. |
| `error_type=server_tls` | The address starts with `https://`, but the server answers plain HTTP on that port, or its certificate is not valid for that address. Plex's certificate is valid only for its `plex.direct` address, not for an IP address. Use `http://`, or an address the certificate is valid for. |
| `error_type=server_image_change` | Jellyfin or Emby could not change an image. Jellyfin sends no reason, so read the server's own log, such as `docker logs jellyfin`. `Read-only file system` there means the media folder is mounted read-only (`:ro`) or is not writable for the server. Posteryard replaces images in the media folder when the server keeps artwork there. |
| `error_type=media_folder_file` | A poster or background file in the media folder is in the way. Posteryard never replaces such a file while **Save artwork into media folders** is off, and Jellyfin brings an old poster file back when it cannot write to the media folder. Turn on **Save artwork into media folders** for the library and make the media folder writable for the server. If an old poster still comes back on Jellyfin, delete `poster.jpg` from the title's folder and run `forget TITLE`. |
| `error_type=server_error` | The server failed the request. Its own log names the cause. |
| `error_type=tmdb_auth` | TMDB refused `TMDB_API_KEY`. Copy the API key or the API Read Access Token again from [TMDB](https://www.themoviedb.org/settings/api). |
| `error_type=tmdb_unreachable` | Posteryard cannot reach TMDB. Check the container's DNS and internet access. |
| `refused a redirect (HTTP 301)` from Plex | `PLEX_URL` points at an address that redirects, often `http://` where Plex or a proxy wants `https://`. Set `PLEX_URL` to the address the redirect goes to. Posteryard does not follow redirects, so the token never goes to another host. |
| `saved choices skipped: the state database could not be read` | `preview` could not read `state.db`, often because it comes from a newer release. The preview renders without art set by hand and the last known Maintainerr dates. `preview` never changes `state.db`. |
| `stopped before the current title finished` | Normal after `docker stop` while a poster was being drawn. Posteryard stops within 9 seconds so Docker does not kill it. The next sweep or daily check draws that title again. |
| `is not writable by user 1000:1000` | Posteryard cannot write to the data folder, so it does not start. Give the user it names ownership of `./data` and everything in it: `sudo chown -R 1000:1000 ./data`. On a NAS without `sudo`, set the owner in the NAS's file manager, or set `user:` to the ids of a user that owns the folder. |
| `docker ps` shows `unhealthy` | Open `http://SERVER-IP:8000/healthz`. The check that is `false` names the cause. See [Monitoring](alerts-and-monitoring.md#monitoring). |
| The container restarts on its own | Run `docker inspect -f '{{.State.OOMKilled}}' posteryard`. `true` means it ran out of memory: raise `mem_limit`, or set `TEXT_CHECK=false`. With `false`, read the lines before the restart in `docker logs --tail 200 posteryard`. Posteryard exits when an internal thread stops or one title takes 30 minutes. |
| New titles wait for the next sweep | The webhook does not reach Posteryard. Plex sends webhooks only when the server owner has Plex Pass. Test the address from another machine: `curl -X POST http://SERVER-IP:8000/webhook/YOUR-WEBHOOK-SECRET` answers `{"error": "bad size"}` when the address and secret are right, and `{"error": "not found"}` when not. On Unraid the port is `8098`. Jellyfin's plugin sends nothing until Jellyfin restarts once. With `LOG_LEVEL=debug`, each title the webhook sends logs `item processed` with `trigger=webhook`. |
| A poster has art you do not expect | Run `why TITLE`. It lists the art checked in order and why each was used or not. `art next` switches to the next one. |
| A poster you set by hand is not replaced | Expected: Posteryard leaves hand-made changes alone. Run `forget TITLE` to hand it back. |

