# Wanted

A small, private, read-only dashboard that runs on the machine you use to download media. It works with **Plex or Jellyfin**, and can read status from **qBittorrent, Transmission, Deluge, SABnzbd or NZBGet** (or none). It looks at your TV libraries, compares them to official episode lists from TVmaze, and shows which aired episodes you still need. If qBittorrent’s Web UI is on this same machine, it can also mark episodes that are already downloaded but not in Plex yet.

It never adds, deletes, pauses, or searches for downloads. It never talks to indexers or trackers, except to read the one RSS feed you choose to add (optional). It makes no telemetry calls. The only outbound connections are:

- your media server — Plex **or** Jellyfin, whichever you pick (on your LAN)
- your download client, if you pick one — read-only status: qBittorrent (`GET /api/v2/torrents/info` and, for season packs, file names), Transmission (`torrent-get`), Deluge (`core.get_torrents_status`), SABnzbd (`mode=queue` / `mode=history`) or NZBGet (`listgroups` / `history`). It never adds, pauses, resumes, rechecks, or deletes anything
- `api.tvmaze.com` (official episode lists, by tvdb/imdb id only; What’s on uses the public schedule, sending only a date and country) and `static.tvmaze.com` (TVmaze posters, cached on disk)
- `api.themoviedb.org` and `image.tmdb.org` — **only if you add a TMDB key**
- your RSS feed's site — **only if you add a feed** (read-only: Wanted downloads the feed's list of names and nothing else) (Movies, For You, Discover, What to watch)

Every outbound request goes through one helper that refuses any other host (an allowlist), including redirects. **Settings → Privacy** lists the exact hosts this copy will contact. See [PRIVACY.md](PRIVACY.md).

Plex and Jellyfin are only ever read (library lists, watched counts, the list of users, watch history and star ratings). Nothing is changed on the media server.

Show posters on the airing cards come from TVmaze’s image server (`static.tvmaze.com`) and are cached on disk. Set `schedule_images = false` in `config.ini` to turn that off.

Posters are copied from Plex and cached locally.

Default address: [http://127.0.0.1:8787/](http://127.0.0.1:8787/) (this computer only).

## What you can do

- **Connection status** — the header shows a green / amber / red pill for Plex, qBittorrent, and TVmaze. qBittorrent is grey (“disabled”) if it is turned off in config. Hover a pill for the last error (tokens and passwords are never shown). Checks run when the page loads, about every 60 seconds, and when you click **Recheck**.
- **Shows** — the default tab. It opens on **In my library**: running shows already in your Plex libraries (posters, a clear network or streaming-service label, status, next airing, owned/missing counts, and Track / Don’t care). **Don’t care** hides a show everywhere (library, All airing this week, Not in library, New series, the New on streaming strip, and search results) with an Undo; hidden shows live under the **Don’t care** filter, each with a **Show again** button. “Airing this week” sits at the top when something in your library is due in the next seven days. Other chips: **All airing this week** (TVmaze US broadcast + streaming schedules for the last seven days and the next seven — country is configurable), **Not in library**, **New series** (premiered in the last 30 days, or S01E01), **Undecided** (running library shows and everything airing this week that you haven’t marked Track or Don’t care yet — a card leaves as soon as you mark it), **Tracked**, **Don’t care** (hidden shows), and **Ended**. Shows already in Plex have a bright green **In Plex · N eps** badge next to the title and a green edge on the card. “New on streaming” appears when All airing this week or New series is selected; season drops are labeled “Season N released <date>”. Filter by network or service, type, and text; sort by next airing, latest aired, name, popularity, or most missing. News, sports, and daily talk are hidden by default (toggles). Search TVmaze to add a show you don’t own. **Track** on a show you don’t have yet adds it so its aired episodes appear under Need to find. Schedules load when you open those filters, with a loading state, error message, and Retry if TVmaze can’t be reached.
- **Need to find** — missing *aired* episodes for tracked shows only (specials and unaired episodes are skipped). Codes are shown as `S01E01`, with ranges for long runs, fewest missing first. A badge marks items that are already downloaded in qBittorrent but not in Plex — single episodes (`S01E05`), multi-episode files (`S01E01E02`, `S01E01-E03`), and season packs (`S01`, `Season 1`, `S01-S03`, `Complete`); for packs Wanted reads the torrent’s file list (read-only) and uses the episode numbers inside. Torrents that aren’t finished get a loud tag instead: a red **STALLED** (qBittorrent says stalledDL, error, or missingFiles, or it has been stuck fetching metadata for 10+ minutes) or a blue **DOWNLOADING 42%** (downloading, queued, checking, or paused). Only fully finished torrents count as *Downloaded* — a finished torrent that is seeding or `stalledUP` is done, not stalled. A season pack’s tag applies to every episode it covers. Names must match the whole show title (a year after the title is fine), so `Digman!` never counts as `Dig`. Ignore an episode from the list if you don’t want it, or use **Ignore all** on a show’s header (admins) to ignore every episode missing right now — the whole list in one go, including episodes in a collapsed show — and episodes that air later still show up. For more than 10 episodes Wanted asks first in its own dialog (Enter = OK, Esc = Cancel) with a **Don’t ask again** box; the toast says *Ignored 12 episodes* and has **Undo**. The app never uses the browser’s own pop-ups, so Chrome’s “prevent this page from creating additional dialogs” can’t silently block anything. The by-air-date view has Ignore all per day too. **Copy** on a row copies `Show Name S02E05` (no date or episode name); **Copy all** on a show’s header copies every missing episode for that show, one per line, in season/episode order. Copy works over plain `http://` on your LAN (it falls back to the browser’s legacy copy, and if even that is blocked it shows the text selected in a box so you can press Ctrl+C). Family members can use Copy too. Copied (and exported) names are cleaned for searching: letters (accented ones too), digits and hyphens are kept, other punctuation and symbols are dropped, and spaces are collapsed — `Dexter: Resurrection` → `Dexter Resurrection S02E05`, `Grey's Anatomy` → `Greys Anatomy`, `CIA (2026)` → `CIA 2026`, `9-1-1` stays `9-1-1`. Titles on screen are unchanged.
  - **New since last visit** — episodes that showed up after your previous visit (for example from the 2 AM refresh) are highlighted with a **New** tag, the tab shows an “N new” badge, and **Mark all seen** clears them. A visit starts when you open the page after 30 minutes away. In family mode this is tracked per person. **New only** filters the list to just those.
  - **Season premiere / Season finale** tags mark episode 1 of a season and the last episode of a season (TVmaze’s episode count for that season; if TVmaze doesn’t list one, the last listed episode only once a later season exists or the show has ended).
  - **Sort** — *Group by show* (default) or *By air date, newest first*, grouped by day with a Copy all per day. Your choice is remembered in this browser.
- **This week** (was *Upcoming*; the badge still counts episodes in the next 7 days) — two columns for your tracked shows, using TVmaze air dates. **Recently aired** (left): Yesterday at the top, going back to 7 days ago. **Coming up** (right): Today at the top, going forward 6 days. Every aired row has a status pill — green **In Plex**, amber **Downloaded** (completed in qBittorrent), orange **Missing**, red **STALLED**, or blue **DOWNLOADING n%** — and rows not aired yet show **Airs 8:00 PM**. Missing, Stalled, and Downloading rows have **Copy** and (admins) **Ignore**, which uses the same ignore list as Need to find; In Plex and Downloaded rows have Copy. On phones the columns stack, Coming up first. Filter chips at the top — **All / In Plex / Downloaded / Downloading / Stalled / Missing**, with counts — apply to both columns (episodes not aired yet only show under All), empty days are hidden, and your choice is remembered in this browser. Tracked show cards also show **Season premiere** / **Season finale** for the next episode and **New season N starts <date>** when TVmaze has announced the next season.
- **Clickable names** — every show and movie name opens its info page in a new tab (small ↗ icon; underline on hover). Shows go to their **TVmaze** page, or **TheTVDB** if TVmaze doesn’t know the show, or **TMDB TV** as a last resort; movies go to their **TMDB** page and collection headers to the TMDB collection page. Links are built only from ids Wanted already has (never guessed — no id, plain text), open with `rel="noopener noreferrer"` and `referrerpolicy="no-referrer"` so your home address isn’t passed along, and add no new connections from the app. Clicking a name never collapses a group or presses a card button.
- **Movies** (optional, needs a free TMDB key — see *Movies setup* below) — reads your Plex movie libraries and compares them with real TMDB collection and franchise lists. Each collection you own at least one movie from shows what you own and what’s missing. Filter by release type: **Theatrical** (TMDB release types 2/3), **Streaming** (digital-only, type 4, or a streaming studio such as Netflix), and **Made-for-TV** (type 6, or a TV company such as Hallmark, Lifetime, or Great American). Types use the US release list by default (`[tmdb] country`). Only released movies count as missing; announced ones get an **Upcoming** tag (and an Upcoming filter). Admins can **Track** or **Ignore** each missing movie (tracked ones also go in `wanted.txt` under “Movies to find”). **Copy** gives `Title Year` (cleaned the same way, e.g. `John Wick Chapter 2 2017`) and **Copy all** copies a collection’s released missing movies, one per line. Members can **Request** a movie; it’s tracked right away when `auto_track_requests = true` and shows in the admin’s Requests tab with Untrack / Decline. Movies are re-checked during each refresh (the first check of a big library takes a few minutes; after that TMDB answers are cached).
- **My shows** (family members) — the shows and movies you asked for, whether each one is tracked and in Plex, how many episodes are still missing, the next airing, and episodes of your shows that were added to Plex in the last 14 days.
- **Refresh** — re-reads Plex (and qBittorrent, if enabled). Progress (shows processed / total) is shown in the header. If the library names in `config.ini` don’t match any TV section on Plex, the app falls back to every TV library and shows a banner with the names it found. By default the running app also refreshes itself every day at 2:00 AM Central (America/Chicago, DST-aware), including this week’s TVmaze schedule, and the header shows when the next auto-refresh is due. If the app was off or the computer was asleep at 2:00 AM, it catches up when it starts (unless the next 2:00 AM is less than an hour away). Set `daily_refresh = off` in `config.ini` to disable this. `interval_hours` can add extra refreshes; those are skipped if a daily refresh ran in the last hour.
- **RSS feed** (optional, Settings → RSS feed) — paste the RSS address your tracker or indexer gives you. Wanted reads it every 15 minutes (you can change this) and remembers every release name it has seen for 120 days, so an episode still counts after it scrolls off the feed. Missing episodes on Need to find and This week then get a green **In RSS** tag once the feed has listed them (single episodes, multi-episode files and season packs, matched by the whole show title like downloads are), or a grey **Too new** tag while nothing has shown up yet. Hover **In RSS** to see the release name. On Need to find, a dropdown next to the state filter shows only **In RSS**, only **Too new**, or only the other episodes (downloading, stalled or downloaded, which get no RSS tag). **Test feed** checks the address, **Check now** reads it right away, and **Remove** forgets the feed and every name remembered from it. Wanted only reads the feed: it never downloads a torrent, never searches, and sends nothing back. The feed address usually holds your private key, so it is kept in `config.ini` like a password (or the `RSS_FEED_URL` environment variable) and Settings only shows the site name.
- **Export** — download `wanted.txt` or `wanted.csv` (CSV includes air dates).
- **Quick stats** — a row of tiles under the header: missing episodes, downloading, stalled, finished-but-not-in-Plex, and episodes + movies added to Plex this week. Click a tile to jump to Need to find filtered to that state.
- **Stalled for days / not in Plex** — a stalled torrent says **STALLED 3 DAYS** once it has been stuck 2+ days (from qBittorrent’s last-activity time, or when it was added). A torrent that finished 1+ day ago but still isn’t in Plex gets an orange **Downloaded 2d ago, not in Plex – check naming/folder** tag (shorter in This week), because that usually means a file name Plex can’t match or a folder Plex doesn’t scan.
- **Ended / Cancelled** — a small tag next to shows TVmaze lists as ended or cancelled (Need to find, This week, show cards, requests).
- **Watch progress and seasons** — show cards in Plex show **Watched 6 of 10** (from Plex’s own watched counts, read-only) and one chip per season: green **S3 ✓** when the season is finished and complete, **S5 8/9 · airing** while it’s still airing, amber **S2 7/9** when episodes are missing (ignored episodes count as handled). Shows with every season complete get **✓ Complete**, and the **Hide complete** chip on Shows hides them.
- **Request status for family** — on **My shows** (and the admin’s Requests tab) every requested show says where it stands: **Missing N**, **DOWNLOADING N**, **STALLED N**, **Downloaded**, or **In Plex**.
- **Ratings** — 1–5 stars on every show card that’s in Plex, and on movies under *For You → Rate these / Your ratings*. Each person has their own ratings (the admin rates as themselves); click the same star again to clear it.
- **For You** (needs a TMDB key) — picks based on the shows and movies you rated 4–5 stars, using TMDB’s *recommendations* (and *similar* for 5-star titles). Anything already in Plex, Ignored, marked Don’t care (by anyone), or rated by you is left out, and titles close to things you rated 1–2 stars are pushed down. Each pick has a poster, an info link (TVmaze / TheTVDB / TMDB for shows, TMDB for movies), the reason (“Because you liked Slow Horses”), and **Track** / **Don’t care** (with Undo). For a family member, Track sends a request (“From For You”). Tracked movies show up under Movies in a **Picked from For You** group and in `wanted.txt`.
  - **Watching together** (family mode) — tick who’s on the couch. Their ratings are combined, titles several of you liked rank higher (“Because you both liked Dig”), anything close to a title one of you rated 1–2 stars is pushed down or dropped, and anyone’s Don’t care is excluded.
  - **Rate these** — things you watched in Plex but haven’t rated, newest first, with inline stars and **Skip**. It uses your own Plex user’s watch history if an admin linked it under *Settings → Watch history*, otherwise the server owner’s history.
- **Movies → Discover** (needs a TMDB key) — standalone films, not only collections, from TMDB Discover. Filter by year (one year or from–to), genre, type (Theatrical / Streaming / Made-for-TV, using TMDB release types for your country — an approximation), **Rating** (Any, G, PG, PG-13, R, NC-17, Up to PG, Up to PG-13 — US ratings; “Up to” leaves unrated films out), sort (most popular, top rated, newest), and minimum votes. Movies already in Plex (matched by TMDB id, else title + year) and Don’t care titles are left out; tick **Show movies already in Plex** to see them with an **In Plex** badge. Each row has a poster, a TMDB link, year, a content-rating badge (**G**, **PG**, **PG-13**, **R**, **NC-17**, or **NR** when there isn’t one), genres, and Track / Don’t care; **Load more** fetches the next page.
- **Content ratings** — every movie in the app carries the same badge: Movies tab (owned and missing movies in each collection, Upcoming, Tracked, Ignored, and the Picked from For You group), Discover, For You picks (solo and Watching together), Rate these and Your ratings, the admin’s Requests tab, and a member’s My shows. Owned movies use the rating Plex already has; missing ones come from the release info the movie refresh already reads, and anything else is looked up a few at a time (at most 24 per page load). The Movies tab has a **Rating** filter with the same choices as Discover (Any, G, PG, PG-13, R, NC-17, Up to PG, Up to PG-13; movies with no known rating are hidden while a filter is on), remembered in this browser. In `wanted.txt`, tracked movies end with their rating in brackets, e.g. `Heat 1995 [R]` (`wanted.csv` lists episodes only, so it has no rating column). Ratings come from TMDB’s release dates for your `[tmdb] country` (US by default), falling back to the US rating, then NR. Each movie is looked up once and stored (`movie_cert` table); unrated titles are re-checked after a week, rated ones after 90 days. With a non-US country the badge shows your country’s rating while the Rating filter still uses US ratings.

## Windows setup

**The easy way (no Python needed):**

1. On the [latest release](https://github.com/CRC-Digital-Cooperative/wanted/releases/latest), download **Wanted-Windows.zip**.
2. Unzip it somewhere you can write to, like `Documents\Wanted` (not Program Files).
3. Double-click **Wanted.exe**. A small window opens and your browser opens [http://127.0.0.1:8787/](http://127.0.0.1:8787/). Leave the window open while you use Wanted; close it to stop. The first time, Windows may say “Windows protected your PC” because the app is new and not signed yet: click **More info**, then **Run anyway**.
4. The first time, Wanted opens **⚙ Settings** with a short welcome. Enter your Plex address and token, click **Test connection**, tick your TV libraries, and click **Save**. Then click **Refresh now**; the first refresh can take a few minutes. (Details: *Settings* below.)

Your settings (`config.ini`) and data (`data\`) are kept next to `Wanted.exe`. To update, unzip the new version over the same folder. To start Wanted when you sign in, put a shortcut to `Wanted.exe` in the folder that opens from **Win+R → `shell:startup`**. **Restart app now** in Settings works here too.

**With Python instead:** install **Python 3.9 or newer** from [python.org](https://www.python.org/downloads/) (check **Add python.exe to PATH**), download the source zip (`wanted-….zip`) from the release, unzip it, and double-click `start.bat`.

Keep `config.ini` private. It may hold your Plex token and qBittorrent password. Do not email it, share it, or check it into git.

### Automatic refresh

With the app left running (or set up as a scheduled task that starts it at login), it refreshes itself every day at 2:00 AM Central by default. No Task Scheduler job is required for that. The time is set in `config.ini`:

```
[refresh]
daily_refresh = 02:00
timezone = America/Chicago
```

Use `daily_refresh = off` to turn it off. `timezone` uses the IANA name (DST-aware). On Windows, if time zones aren’t available, install the `tzdata` package (`pip install tzdata`) or the app falls back to this computer’s local time.

`interval_hours` (for example `6`) adds extra refreshes during the day; `0` leaves them off. An interval refresh is skipped if a daily refresh ran in the last hour.

A one-shot refresh from Task Scheduler still works if you want a backup when the app isn’t running:

```
python C:\Users\You\plex-wanted\plex_wanted.py --refresh
```

Start in `C:\Users\You\plex-wanted`.

### Command line

```
python plex_wanted.py
python plex_wanted.py --refresh --no-qbit
python plex_wanted.py --days 28 --years 2 --refresh
python plex_wanted.py --all-shows --refresh
python plex_wanted.py --show "9-1-1"
```

`--all-shows` also looks up TVmaze status for the whole library (slower, first run). `--no-qbit` skips qBittorrent.

## Linux setup (Mint, Ubuntu, and similar)

You need Python 3.9 or newer (`python3 --version`). Linux Mint 21+ ships 3.10 or 3.12. No `pip` packages are required.

1. On the [latest release](https://github.com/CRC-Digital-Cooperative/wanted/releases/latest), download **Wanted-Linux.zip** and unzip it in your home folder. It makes a `wanted` folder.
2. In a terminal:

```
cd ~/wanted
chmod +x start.sh
./start.sh
```

3. Open [http://127.0.0.1:8787/](http://127.0.0.1:8787/) in your browser. The first time, Wanted opens **⚙ Settings**: enter your Plex address and token, click **Test connection**, tick your TV libraries, and **Save**. Then click **Refresh now** (the first refresh can take a few minutes).

You don’t need to copy `config.example.ini` or edit `config.ini` by hand any more — Settings writes it for you. (Editing it by hand still works; restart afterwards.)

Keep `config.ini` private. It may hold your Plex token and qBittorrent password. Do not email it, share it, or check it into git.

### Optional: refresh on a schedule

**systemd user service** — to keep the dashboard running, create `~/.config/systemd/user/plex-wanted.service`:

```
[Unit]
Description=Wanted dashboard
After=network-online.target

[Service]
Type=simple
WorkingDirectory=%h/wanted
ExecStart=/usr/bin/python3 %h/wanted/plex_wanted.py
Restart=on-failure

[Install]
WantedBy=default.target
```

Then:

```
systemctl --user daemon-reload
systemctl --user enable --now plex-wanted.service
```

If this machine does not stay logged in, you may also want `loginctl enable-linger $USER`.

The running app (including the systemd user service above) refreshes itself every day at 2:00 AM Central by default. No cron job is required. Set this in `config.ini`:

```
[refresh]
daily_refresh = 02:00
timezone = America/Chicago
```

Use `daily_refresh = off` to turn it off. If the service wasn’t running at 2:00 AM, it catches up when it starts. `interval_hours` (for example `6`) adds extra refreshes; `0` leaves them off. An interval refresh is skipped if a daily refresh ran in the last hour.

**cron** is optional, only if you want a backup refresh when the app isn’t running:

```
30 6 * * * /usr/bin/python3 $HOME/wanted/plex_wanted.py --refresh
```

### Command line

```
python3 plex_wanted.py
python3 plex_wanted.py --refresh --no-qbit
python3 plex_wanted.py --days 28 --years 2 --refresh
python3 plex_wanted.py --all-shows --refresh
python3 plex_wanted.py --show "9-1-1"
```

## Docker

An image for amd64, arm64 and 32-bit ARM (Raspberry Pi) is published with every release:

```
docker run -d --name wanted -p 8787:8787 -v wanted-config:/config \
  --restart unless-stopped ghcr.io/crc-digital-cooperative/wanted:latest
```

Or with Docker Compose:

```yaml
services:
  wanted:
    image: ghcr.io/crc-digital-cooperative/wanted:latest
    container_name: wanted
    ports:
      - "8787:8787"
    volumes:
      - ./wanted-config:/config
    environment:
      - TZ=America/Chicago
    restart: unless-stopped
```

Then open `http://<your-server>:8787/`. Because the app is reachable from your network, the first visit asks you to create the admin (a name and PIN); then **⚙ Settings** walks you through the rest, the same as everywhere else. Nothing needs to be set with environment variables, and you never edit `config.ini` by hand.

- `config.ini` and `data/` are kept in `/config`, so keep that on a volume and your settings survive updates. The app runs as user 1000; with a bind mount like `./wanted-config`, make sure that folder is writable by uid 1000 (or add `user: "1000:1000"` to match your own user).
- Inside the container, `127.0.0.1` means the container itself. In Settings, give Plex, Jellyfin and your download client by their LAN address (like `http://192.168.1.10:32400`), not `127.0.0.1`. On Linux you can instead use `network_mode: host` (drop `ports:`) to make `127.0.0.1` reach the host.
- The container always listens on 8787 inside; change the outside port in `-p` / `ports:`. `wanted.local` (avahi) isn’t used in Docker.
- Update: `docker pull ghcr.io/crc-digital-cooperative/wanted:latest`, then recreate the container (`docker compose up -d`). To restart: `docker restart wanted`.

## Plex or Jellyfin

Pick the media server under **Settings → Media server**. Existing setups stay on Plex; nothing to change.

- **Plex** — address (e.g. `http://192.168.1.10:32400`) and your Plex token (or the `PLEX_TOKEN` environment variable).
- **Jellyfin** — address (e.g. `http://192.168.1.10:8096`) and an API key: in Jellyfin open **Dashboard → API Keys → +**, name it “Wanted”, copy the key into Settings (or set `JELLYFIN_API_KEY`). **Test connection** lists your TV and movie libraries. Optional: the Jellyfin user whose played/unplayed state counts for the household (blank = the first administrator). Wanted only makes GET requests (`/System/Info`, `/Users`, `/Library/VirtualFolders`, `/Items`); it matches shows and movies by the TMDB / TheTVDB ids Jellyfin stores, the same way it uses Plex’s ids. Missing (“virtual”) episodes Jellyfin shows as placeholders are ignored. In **Settings → Watch history**, link each person to their Jellyfin user.

By hand, in `config.ini`:

```ini
[media]
backend = jellyfin
[jellyfin]
url = http://192.168.1.10:8096
api_key = PASTE_KEY_HERE
```

## Download clients

Pick one under **Settings → Download client** (the fields change with the client), or **None**. Wanted only reads status, so it can mark episodes as **STALLED** (red), **DOWNLOADING xx%** (blue) or **Downloaded**, with when they were added and finished.

| Client | What to enter | Read-only calls used |
|---|---|---|
| qBittorrent | Web UI address (`http://127.0.0.1:8080`), username, password | `/api/v2/auth/login`, `/api/v2/torrents/info`, `/api/v2/torrents/files` |
| Transmission | RPC address (`http://127.0.0.1:9091`), username/password if set | `torrent-get` (with the normal session-id handshake) |
| Deluge | Web UI address (`http://127.0.0.1:8112`), Web UI password; the Web UI must be connected to its daemon | `auth.login`, `web.connected`, `core.get_torrents_status` |
| SABnzbd | Address (`http://127.0.0.1:8080`), API key (Config → General), optional username/password | `mode=version`, `mode=queue`, `mode=history` |
| NZBGet | Address (`http://127.0.0.1:6789`), control username and password | `version`, `listgroups`, `history` |

Passwords and keys can also come from the environment: `QBIT_PASSWORD`, `TRANSMISSION_PASSWORD`, `DELUGE_PASSWORD`, `SABNZBD_API_KEY`, `SABNZBD_PASSWORD`, `NZBGET_PASSWORD`.

## What to watch

The **▶ What to watch** tab (the highlighted button in the middle of the phone bar) is where you pick who’s watching: tap one or more family members at the top (your last pick is remembered on that device). It recommends titles **you already own** that nobody picked has finished, best first:

- something one person rated 4–5★ that the others haven’t seen (“Kid rated it 5★ in Jellyfin — new for you”),
- then owned titles TMDB links to things the group liked, using the same combined rating as For You. Anyone picked who rated a title (or a close match) 1–2★ vetoes it.
- Without a TMDB key you still get the unwatched list, newest first.

Tick **Also show picks not in the library** for a *Not in your library* section of TMDB picks with Track / Don’t care. This replaces the old *Watching together* chips on For You (For You is now just for you). On the phone, **This week** moved into **More** (with Planner, My list, Rate these, My shows, Requests, People and Settings).

**How long have you got?** Tap **30 min**, **1 hr**, **2 hr**, **3 hr+** or **Any** (remembered on that device). Movies must fit (movies with no known length only show for Any / 3 hr+). Shows suggest the next episodes that fit — “S2E4–E6 · 3 episodes, 1h 6m” — starting after the furthest-behind person picked. Lengths come from Plex/Jellyfin, else TMDB/TVmaze; “(about)” means it’s an estimate. **Mood** chips (Funny, Scary, Chill, Family, Action, Drama) filter by genre.

- **Next up** — shows the people picked are partway through, with the episodes that fit your time.
- **Still watching?** — a show someone started and then left for 14 days (change it in **Settings → Watch history**). **Keep going** opens *Plan to finish*; **Remind me later** asks again in a week; **Dropped it** stops the nudges and makes similar picks rank a little lower.
- **What got bumped** — when you started show B while show A sat unfinished, Wanted notes “B bumped A”. Shows that win get a small boost in picks; shows that keep getting bumped get a small penalty.
- **Not tonight** hides a pick for 3 days without counting against it.
- **Include streaming** (when you’ve ticked services in Settings) mixes in titles on your services, labeled **On Netflix**, **On Hulu** and so on. Library titles are labeled **In Plex** / **In Jellyfin**; when something is in both, the library copy wins.
- **This week** (in the Planner): hours watched, episodes, shows finished and top genre, per person. Worked out from local data only.

## Imported ratings

With **Settings → Watch history → Import ratings** on (the default), each refresh reads existing star ratings from your media server — read-only, nothing is ever written back:

- **Plex** stores ratings as 0–10; Wanted maps them to stars (8 → 4★, 10 → 5★). Plex only gives this app the **server owner’s** ratings (other Home/managed users’ ratings need their own plex.tv sign-in, which Wanted never contacts), so they go to the person linked to the owner’s account, or the admin.
- **Jellyfin** gives each user’s own rating (0–10) or ♥ favourite (= 5★) for every person linked to a Jellyfin user.

They show as “from Plex” / “from Jellyfin” and feed For You, What to watch and the Rate these list. A rating someone makes in Wanted always wins for that person. Turning the switch off forgets the imported ratings.

## Planner and reminders

**Plan it** on any pick puts it in the Planner (“Tonight 8:00 PM, 2 hr”). **Plan to finish** on a show spreads the remaining episodes over the days and times you pick (Weeknights / Weekends / Every day, or tap days; e.g. 8–10 PM) and shows the finish date before you save. Evenings that already have a plan are skipped. The **Planner** is a tab on a computer and under **More** on the phone; it lists what’s coming up, Still watching, What got bumped and this week’s recap.

Two ways to be reminded (15 minutes before):

1. **Your phone’s calendar (works everywhere — the reliable one).** In the Planner tap **Subscribe in Calendar** (or **Download .ics** for a one-off file). The feed is a private link only you have (`/cal/…`); **Make a new private link** turns the old one off. Your phone must be able to reach Wanted (same Wi-Fi, or Tailscale).
   - *iPhone:* tap **Subscribe in Calendar** → Subscribe. Or **Settings → Calendar → Accounts → Add Account → Other → Add Subscribed Calendar**, paste the link from *Calendar link and help*.
   - *Android:* Google Calendar’s **From URL** can’t use this link: Google fetches it from its own servers, which can’t reach a feed that lives on your home network. Install a calendar sync app that fetches it from the phone itself, such as the open-source **ICSx⁵** (free on F-Droid, paid on the Play Store): add a subscription, paste the link, and the plans appear in your phone’s calendar app and keep updating while the phone can reach Wanted. Or use **Download .ics** and open it; a downloaded file is a one-time copy and doesn’t update.
2. **Notifications from the app.** Tap **Turn on reminders** in the Planner. These come from the open app (and its service worker); there are **no push servers**, so:
   - *Android (Chrome or the home-screen app):* reminders pop up while Wanted is open or recently in the background.
   - *iPhone (home-screen app, iOS 16.4+):* reminders only appear while the app is open — use the calendar for anything later.
   - Browsers only allow notifications on **https** (or on the PC itself at `http://127.0.0.1`). Over plain `http://192.168…` or `http://100.x…` the button explains this and points you to the calendar.

**Optional: https on your phone with Tailscale.** If you already use Tailscale (see below): in the Tailscale admin console turn on **MagicDNS** and **HTTPS certificates** (DNS page), then on this PC run:

```
sudo tailscale serve --bg 8787
```

Open the `https://<this-pc>.<your-tailnet>.ts.net/` address it prints on your phone, and **Turn on reminders**. Keep **Family sharing** on so people still sign in. `sudo tailscale serve --bg off` undoes it. Wanted itself doesn’t change.

Why no Web Push? Real push would need Wanted to send messages through Google’s, Apple’s or Mozilla’s push servers — new outside hosts, and crypto Python doesn’t ship with. Wanted stays local, so it uses local notifications plus the calendar feed instead.

## My streaming services and My list

**Settings → My streaming services:** tick what your household pays for (Netflix, Hulu, Disney+, Max, Prime Video…, plus **Cable / Antenna**). This works with Plex, Jellyfin, or no media server. Wanted asks TMDB (only if you added a TMDB key) which titles are on those services in your country, and What to watch / For You label them **On Netflix** etc. Only the service names are shown; no logos are loaded.

**My list** (a tab on a computer, under **More** on the phone) is for things you watch outside Plex/Jellyfin. Search, tap **+ Add**, then mark episodes with the big buttons: **✓ Watched S1E3**, or **Episodes** → tap an episode (**Up to here** marks everything before it too). Marked episodes count for the people picked at the top of What to watch, and feed Next up, Still watching, the Planner and the recap. For shows on TV, My list shows the next airing from TVmaze — “New episode tonight at 8 PM on CBS”.

## No media server (streaming / cable only)

For households without Plex or Jellyfin: **Settings → Media server → No media server (streaming / cable only) → Use without a media server**. The phone bar becomes **My list · For You · Planner · What to watch**; the missing-episode views (Shows, Need to find, This week), exports and download-client status are hidden. Tick your services, add what you watch to My list, and add a free TMDB key for picks. **Settings → Look → Bigger text and buttons** makes everything easier to read and tap on that device.

```ini
[media]
backend = none
[streaming]
services = 8, 15, 337
cable = true
region = US
```

## Support this app

A **☕ Support this app** button sits in the footer and in **Settings → About**, and **♥ Support this app** is in the phone’s **More** menu and the ⋯ menu. After your 5th visit on a device, a one-time *Enjoying Wanted?* card appears; **No thanks** (or using the link) hides it for good on that device. All of these are plain links to the developer’s Ko-fi page (new tab, no referrer, no widget or script). The link is built into the app; it isn’t a setting.

## Feedback: ideas and problems

Feedback goes through **GitHub Issues** only: https://github.com/CRC-Digital-Cooperative/wanted/issues/new/choose (a free GitHub account is needed). The **💡 Ideas & problems** button sits right next to **☕ Support this app** — in the footer, **Settings → About**, the phone’s **More** menu and the ⋯ menu. It’s a plain link that opens GitHub in a new tab; Wanted never sends anything there itself.

- **Idea / feature request** — what you’d like and why it would help.
- **Problem / bug** — your version, media server, download client, phone or desktop, the steps, and what you expected vs what happened.

**Settings → About → Copy app info** copies three or four lines to your clipboard — Wanted version, media server type (Plex / Jellyfin / No media server), download client type, and phone or desktop — for you to paste into a bug report. It never includes addresses, tokens, names, titles or counts, and nothing is sent automatically.

Issues are public: **don’t paste** tokens, API keys, passwords, IP or server addresses (`192.168…`, `100.…`, `…plex.direct`), or library titles you want to keep private. Crop or cover them in screenshots.

## Tabs and badges

Every tab shows its count, including 0. The admin always sees **Requests**; in single-user mode it shows 0 with a short note and an **Open Settings → Sharing** button to turn on family sharing.

## Settings

Admins get a **⚙ Settings** tab (members never see it, and the server refuses it for them). Everything you change there is saved to `config.ini` for you: other settings and comments are kept, the previous file is kept as `config.ini.bak`, and both are readable only by your user (mode 600).

- **Media server** — Plex or Jellyfin (see *Plex or Jellyfin*). For Plex: address, token, and (rarely needed) a fixed connect IP. **Test connection** checks Plex and lists your TV and movie libraries as checkboxes. For `https://…plex.direct` addresses that your router can’t resolve, the IP is read from the address automatically. Save checks the connection first.
- **Download client** — None, qBittorrent, Transmission, Deluge, SABnzbd or NZBGet, with that client’s fields. Test and Save check it (Save refuses an unreachable client).
- **TMDB** — paste the API Read Access Token (starts with `eyJ`) or the 32-character v3 key; the type is detected. It’s checked with TMDB before saving, and the Movies tab works straight away (you’re offered **Refresh movies**).
- **Refresh** — daily time (or off), time zone, and an optional every-N-hours refresh. Applies right away.
- **Schedule** — country for *All airing this week*, and TVmaze posters on/off.
- **Local name and phone app** — the **wanted.local** switch (see *wanted.local and Add to Home Screen* below).
- **Look** — **Auto** (follows your device’s light/dark setting, the default), **Dark**, or **Light**. Saved in `config.ini` as `[server] theme`; each browser can also keep its own choice. **Reset confirmation prompts** turns back on every prompt you ticked “Don’t ask again” on (stored per browser).
- **Watch history** — link each person to their Plex home/managed user (**Load Plex users** reads the list from Plex) so *Rate these* uses what they actually watched. Unlinked people use the server owner’s history.
- **Privacy** — exactly which hosts this copy contacts and why, what is never sent, and the security headers in use.
- **About** — version and the Ko-fi support link.
- **Sharing** — *This computer only* or *Home network + Tailscale*, port, family sharing, and auto-track requests. These need a restart: Settings shows **Restart app now** (Linux/macOS) or run `systemctl --user restart plex-wanted`. The *Open on your phone* list shows the exact addresses to type on your phone.

Tokens and passwords are shown only as “Saved · ends in …1234” with **Replace** and **Remove**. They are never sent back to the page, logged, or exported. If `PLEX_TOKEN` or `TMDB_TOKEN` is set in the environment, Settings says so (`TMDB_TOKEN` overrides `config.ini`; `PLEX_TOKEN` is used only when `config.ini` has no token).

## Phone and away-from-home access (Tailscale)

1. In **Settings → Sharing**, pick **Home network + Tailscale**, turn on **Family sharing** (so people sign in), click **Save**, then **Restart app now**.
2. **At home:** on your phone (same Wi-Fi), open one of the *Open on your phone* addresses, for example `http://192.168.1.50:8787/`.
3. **Away from home:** use [Tailscale](https://tailscale.com) (free for personal use), a private network between your own devices. On this PC:

   ```
   curl -fsSL https://tailscale.com/install.sh | sh
   sudo tailscale up
   ```

   Install the Tailscale app on your phone and sign in with the same account. Reopen Settings: the list now shows a Tailscale address like `http://100.101.102.103:8787/`. Open that on your phone from anywhere.

No port forwarding is needed or wanted — Tailscale connects your devices directly and only your devices can reach that address. Wanted only reads this PC’s own network addresses (and runs `tailscale ip -4` if Tailscale is installed); it never contacts Tailscale’s servers or changes Tailscale’s settings. If Wanted is shared on the network while Family sharing is off, Settings shows a warning, because anyone who can reach it would have admin access.

## wanted.local and Add to Home Screen

So the family can type **http://wanted.local** instead of an IP address and port:

1. Use **Home network + Tailscale** sharing (the app must listen on the network) and turn on Family sharing.
2. In **Settings → Local name and phone app**, switch on **Local name (wanted.local)** and click **Save**. Wanted announces `wanted.local` on your home network (mDNS) pointing at this PC’s LAN address. It uses `avahi-publish` (Linux Mint has Avahi; if the tools are missing Settings shows `sudo apt install avahi-utils` with a copy button), or the Python `zeroconf` package if that happens to be installed. Nothing is installed for you.
3. **No port number:** to answer on port 80 as well as 8787, run this once (Settings shows it with a copy button), then restart the app:

   ```
   echo 'net.ipv4.ip_unprivileged_port_start=80' | sudo tee /etc/sysctl.d/60-wanted-port80.conf && sudo sysctl --system
   ```

   (Alternative: `sudo setcap 'cap_net_bind_service=+ep' "$(readlink -f "$(which python3)")"` — this lets *every* Python program on the PC use low ports, so the sysctl line is the tidier choice.) Without it, use `http://wanted.local:8787`.
4. Settings shows **Reachable at http://wanted.local** plus the IP address to fall back on. Some Android phones don’t resolve `.local` names — use the IP address there.
5. **Add to Home Screen:** open the address on the phone, then iPhone: Share → *Add to Home Screen*; Android/Chrome: ⋮ → *Add to Home screen* / *Install app*. It opens like an app with its own icon. Family members stay signed in for 180 days.

This is for your home network only. **Never forward port 80 or 8787 on your router.**

### On a phone

Below about 640px wide (phones, including the Home Screen app) Wanted switches to a phone layout:

- **Bottom bar** with Shows, To find, Week, Movies and For You (counts on each icon). **More** opens Requests, People and Settings (family members see My shows there).
- **Compact top bar:** the ↻ button refreshes and ⋯ holds Export TXT/CSV, Recheck and Sign out. The coloured dot shows the worst connection status; tap it to see the Plex / qBittorrent / TVmaze chips.
- The four stats sit in an even 2×2 grid, buttons are at least 44px tall, long titles wrap, and nothing scrolls sideways (This week, Need to find, Movies/Discover filters, Settings, For You and dialogs all stack into one column).

Desktop and tablet layouts are unchanged. If the Home Screen app still looks old after updating, close it and reopen it (or remove it and add it again).

## Sharing with family

Family sharing lets everyone on your home Wi-Fi open the dashboard, browse what’s airing, and tap **Request** on shows they want. You (the admin) approve or decline requests; approving sets the show to Tracked, so its missing episodes show up in **Need to find**.

1. In **Settings → Sharing**, choose **Home network + Tailscale**, tick **Family sharing**, and click **Save**. (Or in `config.ini` under `[server]`: `host = 0.0.0.0` and `family_mode = true`.)
2. Click **Restart app now**, or run `systemctl --user restart plex-wanted`.
3. On any phone or laptop on your home Wi-Fi, open one of the addresses under *Open on your phone* in Settings — for example `http://192.168.1.50:8787`. (`hostname -I` shows the same address.)
4. The first time, you’ll see a setup screen. Enter your name and a 4–6 digit PIN to create the **admin** account.
5. Open the **People** tab to add family members. A PIN is optional for members. From People you can also rename someone, set or clear their PIN, make someone an admin, or remove them — no database editing needed.
6. Family members pick their name (and enter their PIN if they have one). They see **Shows**, **Need to find**, and **My requests**. Each show card and TVmaze search result has a **Request** button with an optional note. Their requests show as Requested, Approved, or Declined.
7. **Requests are tracked automatically** (`auto_track_requests = true`, the default, under `[server]` in `config.ini`). When a member taps Request, the show is set to Tracked right away (and taken off Don’t care), so its missing episodes go straight to Need to find. The member sees **Added**.
8. You get a **Requests** tab listing every request, grouped by show: who asked, when, their note, and whether it’s already in Plex. The badge counts requests you haven’t seen yet and clears when you open the tab. **Untrack** puts the show back the way it was before the request; **Decline** does the same and tells them no; **Undo** tracks it again. Filter by All, Added, Untracked, or Declined.
9. Prefer to approve each request yourself? Set `auto_track_requests = false` and restart. Requests then wait as pending, the badge counts pending requests, and you use **Approve** (sets Tracked), **Decline**, or **Undo**, with Pending / Approved / Declined / All filters.

Members can’t change tracking, Don’t care, ignores, Settings, or run a refresh, and they don’t see connection error details.

**Never port-forward 8787 on your router** and never put this app on a public address. It is meant for your home network only. PINs are stored as salted PBKDF2 hashes, sign-in uses a signed HttpOnly cookie (the key is generated into `data/secret.key`), and repeated wrong PINs are slowed down.

To go back to single-user mode, set `family_mode = false` and `host = 127.0.0.1` and restart. (While the app is reachable from other devices, sign-in stays on unless you also set `require_sign_in = false`.) No login screen is shown in single-user mode; your Track and Don’t care choices are kept.

## How Plex shows are matched

A show you track from TVmaze search, *What’s on*, or a family request before it reaches Plex is linked to the Plex show as soon as Plex has it — by IMDb / TheTVDB / TMDB / TVmaze id first, then by title and year (`Dig (2026)` in Plex is `Dig`, premiered 2026, on TVmaze; the 2015 *Dig* stays separate). If the same show is in two Plex libraries, episodes in either one count as owned.

## Updating

1. Download the new **Wanted-Linux.zip** from the [latest release](https://github.com/CRC-Digital-Cooperative/wanted/releases/latest) and unzip it in the same place as before, letting it replace the old files (it unpacks into a `wanted` folder). If you installed an older copy into a `plex-wanted` folder, unzip the new one there instead, or move your `config.ini` and `data/` into the new folder.
2. Your `config.ini` and the `data/` folder are not in the zip, so your settings, tracked shows, and family accounts are kept.
3. Restart the service so the new code is running:

   ```
   systemctl --user restart plex-wanted
   ```

4. Reload the page in your browser and check the footer shows the new version (2026.12.03 adds runtimes, genres and episode-level watch history, so press **Refresh** once after updating). After an update that adds features, click **Refresh** once so new data (season status, watched counts, watch history) is filled in. Database changes are applied automatically when the app starts — no manual migration. If you ever see “The app needs a restart”, the page is newer than the running app — run the command above and reload.

## Movies setup (free TMDB key)

The Movies tab needs collection data from TMDB (The Movie Database). It’s free for personal use:

1. Create an account at https://www.themoviedb.org/signup and confirm your email.
2. Go to your avatar → **Settings** → **API** (https://www.themoviedb.org/settings/api) and click **Create** / request an API key. Pick **Developer**, accept the terms, and fill in the short form (personal use; any app name/URL such as `Wanted` / `http://localhost` is fine).
3. On the same API page, copy the long **API Read Access Token** (it starts with `eyJ…`).
4. **Paste your key in Settings:** open **⚙ Settings → TMDB** (or click **Paste your key in Settings** on the Movies tab), paste it, and click **Save**. Wanted checks it with TMDB first, saves it to `config.ini`, and the Movies tab works straight away — no restart. Click **Refresh movies** when offered.

   Prefer editing by hand? Add this to `config.ini` (keep this file private) and restart:

   ```ini
   [tmdb]
   read_token = PASTE_YOUR_READ_ACCESS_TOKEN_HERE
   ```

   The shorter v3 **API Key** also works instead: `api_key = PASTE_YOUR_V3_API_KEY_HERE`. The `TMDB_TOKEN` environment variable overrides `config.ini`.
5. Optional: pick which Plex movie libraries are read under **Settings → Plex** (none ticked = all of them).

Is there a keyless source? Wikidata has film-series data without a key, but it’s patchy for TV movies and its release types don’t map to theatrical / streaming / TV, so this app uses TMDB only. Plex’s own collections only list movies you already own, so they can’t show gaps.

## Privacy

Full details: [PRIVACY.md](PRIVACY.md).

- No accounts, no cloud, no analytics, no CDNs, no outside fonts or scripts. The page only loads files from this app (strict Content-Security-Policy, `Referrer-Policy: no-referrer`, no framing).
- Outbound requests are limited to an allowlist: your media server, your download client, TVmaze, and TMDB only with a key. Anything else is refused before a connection is made.
- When the app is reachable from other devices (host is not 127.0.0.1), **sign-in is required** (family mode turns on automatically; set `[server] require_sign_in = false` to opt out on a trusted network).
- No accounts, no cloud, no analytics.
- TVmaze is queried with tvdb/imdb identifiers only (or a name you type into Search). Your library paths and file names are not sent there.
- TMDB is contacted only if you add a TMDB key, and only with TMDB/IMDb/TheTVDB ids, Discover filters (year, genre, release type, rating, sort), and your country code (plus posters from TMDB’s image server, image.tmdb.org, downloaded by the app and saved in `data/` — your browser never contacts TMDB). Answers are cached (recommendations a week, ids, genres and movie ratings a month, Discover pages a day) to keep requests light. Your ratings stay in `data/wanted.db` and are never sent anywhere. The key is sent as a header, never shown in the page, logs, cache, or exports.
- Tokens and passwords are never written to `wanted.txt` / `wanted.csv`, never printed, and never included in app logs.
- All data lives in the `data/` folder next to the app (SQLite, TVmaze cache, local posters, exports).

## Requirements

- **Windows app:** Windows 10 or 11 (64-bit). Nothing else to install.
- **Docker:** any host that runs Linux containers (amd64, arm64 or armv7).
- **From source:** Python 3.9+, standard library only. No `pip` packages.
