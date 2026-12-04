# plex-jellyfin-sync

**Keeps a Plex account and a Jellyfin user in step, both ways: what you've watched, where you stopped, your ratings, your watchlist and your playlists.**

Watch an episode in Jellyfin, and Plex shows it as watched a few minutes later. Stop a film halfway in Plex, and Jellyfin resumes it at the same spot. Add a film to your Plex watchlist from your phone, and it turns up in a Jellyfin collection. It works the other way round too.

It's made for a household where one person prefers Plex and another prefers Jellyfin, or for moving from one to the other without losing track. It's a single Python file with no dependencies, and it runs from cron or as a small Docker container.

## What it syncs

| Plex | Jellyfin | Notes |
|---|---|---|
| Watched / unwatched | Played / unplayed | Rewatches add to the play count on the other side too |
| Resume point | Resume point | A watched item gets no resume point, so it doesn't stay in Continue Watching. To keep one for a rewatch you stopped partway, set `KEEP_REWATCH_RESUME` |
| Star rating | Rating | Plex's 1–10 scale on both sides |
| Watchlist | A collection, "Want to watch" by default | A collection, not a playlist: adding a show to a Jellyfin playlist adds every episode |
| Playlists | Playlists | Adds, removals, new and deleted playlists. Smart playlists are left out |

Movies and episodes in Plex's movie and TV libraries are covered. Items are paired by file path, so both servers should read the same media files. If they mount them under different paths, set `PATH_MAP`. When the paths don't match, an IMDb, TMDb or TVDb id that only one item has on each side is used instead.

## How it decides

Each run, it reads both servers and compares them with what they looked like at the end of the last run (kept in `STATE_DIR`). Anything that changed on one side is copied to the other. That's how it tells "you unwatched this in Jellyfin" apart from "Plex never had it", and why it doesn't bounce changes back and forth.

- **Both sides changed the same item since the last run:** the newer change wins, by play time. An unwatch has no time of its own, so it counts as the time it was noticed.
- **Watched beats a resume point** on the same item: a watched film you've started again doesn't come back as half-watched.
- **Rewatches stopped partway** (`KEEP_REWATCH_RESUME=yes`, off by default): a watched item keeps its resume point and stays watched on both sides, with the same play count. Finishing the rewatch adds a play and clears the resume point on both sides. Use it when both your apps can hide a watched item from Continue Watching, or you don't mind it staying there until you finish it. Turning the setting on doesn't copy resume points that watched items already have; only changes after that are synced. Plex can't clear a watched item's resume point by itself, so to clear one there the tool marks the item unwatched and then watched again as many times as its play count (Plex adds no history entries for this).
- **First run (no state yet):** nothing is unwatched or removed. Watched on either side means watched on both. Between two resume points, the newer one wins (with `KEEP_REWATCH_RESUME`, also on items watched on both sides). Resume points older than 16 weeks (`RESUME_MAX_AGE_DAYS`) aren't copied; Plex's own Continue Watching ignores those too. The watchlist and same-name playlists are merged.
- **Watchlist:** a title added on either side is added to the other once it's in both libraries. A title not in your library yet stays on the Plex watchlist only, and moves into the collection when it arrives (from Overseerr/Jellyseerr, say). A movie you watch drops off both lists (`WATCHLIST_REMOVE_WATCHED_MOVIES`). Plex does the same with its own watchlist.
- **Safety limits:** a run that would unwatch more than `MAX_UNWATCH` items, or remove more than `MAX_REMOVALS` watchlist or playlist entries, changes nothing and exits with an error. This catches things like a library that's offline or a token for the wrong account. Once you've checked that it's right, run it once with `--force`. If an item disappears from one server, its watch state is not removed from the other.

## Requirements

- Plex Media Server and Jellyfin (tested with Jellyfin 12.4), both reachable from where it runs.
- Python 3.10 or newer (tested on 3.10 and 3.13), or Docker.
- A **Plex token** for the account to sync. The server owner's token is in Plex's `Preferences.xml` (`PlexOnlineToken`); `PLEX_PREFERENCES` can read it from there. Otherwise see Plex's article [Finding an authentication token](https://support.plex.tv/articles/204059436-finding-an-authentication-token-x-plex-token/). The watchlist lives on plex.tv, so this needs internet access.
- A **Jellyfin API key** (Dashboard → API Keys) and the name of the Jellyfin user to sync.

## Setup

### Docker

```sh
mkdir plex-jellyfin-sync && cd plex-jellyfin-sync
curl -O https://raw.githubusercontent.com/SamuelCGilbert/plex-jellyfin-sync/main/docker-compose.example.yml
mv docker-compose.example.yml docker-compose.yml
# fill in PLEX_TOKEN, JELLYFIN_API_KEY and JELLYFIN_USER, and the URLs if they aren't on this machine
```

Before the first real run, save a backup and look at what it would change:

```sh
docker compose run --rm plex-jellyfin-sync --backup /state/backup-before-first-run.json
docker compose run --rm plex-jellyfin-sync --dry-run
```

If the list looks right, start it. It syncs every 5 minutes:

```sh
docker compose up -d
docker compose logs -f
```

The image is `ghcr.io/samuelcgilbert/plex-jellyfin-sync` (amd64 and arm64). To build it yourself, run `docker build -t plex-jellyfin-sync .`

### Plain Python

```sh
git clone https://github.com/SamuelCGilbert/plex-jellyfin-sync.git
cd plex-jellyfin-sync
cp plex-jellyfin-sync.conf.example plex-jellyfin-sync.conf   # and fill it in
python3 plex_jellyfin_sync.py --config plex-jellyfin-sync.conf --backup backup.json
python3 plex_jellyfin_sync.py --config plex-jellyfin-sync.conf --dry-run
```

Then run it from cron, for example every 5 minutes:

```cron
*/5 * * * * cd /path/to/plex-jellyfin-sync && python3 plex_jellyfin_sync.py --config plex-jellyfin-sync.conf >> sync.log 2>&1
```

Or leave it running with `--loop 300`. Don't run two copies on the same `STATE_DIR` at once; with cron, `flock -n /tmp/plex-jellyfin-sync.lock python3 ...` prevents that.

### Unraid

Use the Docker setup: add the image as a container with host networking, a `/state` path under appdata, and the variables above. For the server owner's account, map Plex's `Preferences.xml` read-only to `/plex/Preferences.xml` and set `PLEX_PREFERENCES=/plex/Preferences.xml` instead of `PLEX_TOKEN`. Plex's appdata path is usually `/mnt/user/appdata/plex/Library/Application Support/Plex Media Server/Preferences.xml`, but it depends on the container.

The nightly appdata backup stops containers one at a time. A run that can't reach a server fails and tries again on the next round, so nothing needs to be done about that.

## Settings

Set them in the config file (`--config`), as environment variables, or both; environment variables win. [`plex-jellyfin-sync.conf.example`](plex-jellyfin-sync.conf.example) has them all with comments.

| Setting | Default | |
|---|---|---|
| `PLEX_URL` | `http://127.0.0.1:32400` | |
| `PLEX_TOKEN` / `PLEX_TOKEN_FILE` / `PLEX_PREFERENCES` | | One of them. `PLEX_PREFERENCES` reads the owner's token from `Preferences.xml` |
| `PLEX_LIBRARIES` | all movie and TV libraries | Comma-separated library names |
| `JELLYFIN_URL` | `http://127.0.0.1:8096` | |
| `JELLYFIN_API_KEY` / `JELLYFIN_API_KEY_FILE` | | |
| `JELLYFIN_USER` | | Required |
| `SYNC_WATCHED`, `SYNC_WATCHLIST`, `SYNC_PLAYLISTS` | `both` | `both`, `plex-to-jellyfin`, `jellyfin-to-plex` or `off` |
| `WATCHLIST_COLLECTION` | `Want to watch` | The collection is made when needed |
| `WATCHLIST_REMOVE_WATCHED_MOVIES` | `yes` | |
| `PATH_MAP` | | `plexprefix=jellyfinprefix`, several separated by `;` |
| `STATE_DIR` | `./state` (`/state` in Docker) | Must persist between runs |
| `MAX_UNWATCH`, `MAX_REMOVALS` | `25` | Safety limits per run |
| `RESUME_MAX_AGE_DAYS` | `112` | First run only |
| `KEEP_REWATCH_RESUME` | `no` | `yes`: a watched item keeps a resume point when you stop a rewatch partway. See [How it decides](#how-it-decides) |
| `INDEX_MAX_AGE_HOURS` | `24` | How often the full list of Plex items is re-read. New items are picked up sooner when needed |
| `HTTP_TIMEOUT` | `60` | Seconds |

Options: `--dry-run` prints what would change and writes nothing. `--backup FILE` saves both servers' current state (everything this tool can change) to JSON and exits. `--loop SECONDS` keeps running. `--force` goes past the safety limits once. `--reindex` re-reads the Plex library now.

The log prints one line per change, such as `-> Plex  Severance S02E03 Who Is Alive?: watched (2026-01-31 21:40)`, then a summary. A run with nothing to do prints `ok: no changes`.

## More than one person

One run syncs one Plex account with one Jellyfin user. For several people, run one copy per pair, each with its own `STATE_DIR` and that person's Plex token. A Plex Home user's token comes from switching to that user, for example at plex.tv.

## Limits

- Playlist order isn't synced (new items go at the end), and neither are playlist renames.
- An item goes on the Plex watchlist only if it's in a Plex library: the tool uses the library item to find it on plex.tv.
- Plex's "Remove from Continue Watching" and Jellyfin clients' own hide lists aren't synced. Neither server exposes them as watch state.
- Jellyfin's "Likes" (thumbs up/down) and favorites aren't synced. Plex has no equivalent.
- Plex can't set a past play date through its API, so an item marked watched from Jellyfin shows the sync time as its last-viewed date in Plex. Jellyfin gets the real date from Plex.

## Development

```sh
python -m unittest discover -s tests -v
```

The tests run whole syncs against in-memory fakes of both servers, including the check that a second run after any change does nothing.

## License

plex-jellyfin-sync is free software under the [GNU General Public License v3.0](LICENSE).

Plex is a trademark of Plex, Inc. This project isn't affiliated with Plex or Jellyfin.
