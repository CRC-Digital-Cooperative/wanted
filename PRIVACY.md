# Privacy

Wanted is a private, read-only helper that runs on your own computer. It has no accounts, no cloud service, no analytics and no telemetry. This page lists exactly what it contacts and what it never sends. **Settings → Privacy** shows the same list for your copy, with your actual addresses.

## Who it talks to

Every outbound request goes through one function that checks the destination against an allowlist **before** connecting, and checks again on every redirect. Anything not on the list is refused.

| Host | When | What is sent |
|---|---|---|
| Your Plex **or** Jellyfin server (whichever you picked) | Refresh, Test connection, posters, watch history | Your token / API key (as a header) and read-only requests for libraries, watched state, users, history and star ratings. Nothing is ever changed on the server. |
| Your download client (qBittorrent, Transmission, Deluge, SABnzbd or NZBGet — or none) | Refresh, Test connection | Your login / API key and read-only status requests. Wanted never adds, pauses, removes or searches for anything. |
| `api.tvmaze.com` | Refresh, schedules, Search | TVDB/IMDb ids, a date and country code, or a show name you typed. |
| `static.tvmaze.com` | Schedule posters (can be turned off with `schedule_images = false`) | Image requests only; images are cached on disk. |
| Your RSS feed's site (for example a tracker or indexer) | **Only if you add a feed** under Settings → RSS feed, every few minutes (15 by default) | A plain read-only request for the feed address you pasted. Nothing else: no library, titles, people or download info. Wanted only reads the list of release names and compares them on this PC. It never downloads a torrent or `.nzb`, never searches, and never sends anything back. |
| `api.themoviedb.org`, `image.tmdb.org` | **Only if you add a TMDB key** | Your TMDB key (as a header), TMDB/IMDb/TVDB ids, Discover filters, your country code, titles you search for in My list, and the provider ids of the streaming services you ticked (to ask which titles are on them). Posters are downloaded by the app and cached; your browser never contacts TMDB. Streaming services are shown by name only — no logos are fetched. |

With **No media server**, no media server is contacted at all.

Not contacted: plex.tv, jellyfin.org, Netflix or any streaming service, Google, Apple or Mozilla push services, any CDN, font or script host, any tracker, indexer or search site other than the one RSS feed you choose to add. Wanted has no torrent-download, tracker login or download-search features of any kind.

## In your browser

- The page only loads files from the app itself: no outside fonts, scripts, images or iframes.
- Strict headers on every response: `Content-Security-Policy: default-src 'self'` (scripts need a per-page nonce, images only from the app, `frame-ancestors 'none'`), `Referrer-Policy: no-referrer`, `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Cross-Origin-Opener-Policy` and `Cross-Origin-Resource-Policy: same-origin`.
- The only links to other sites are ones you click yourself: info links to TVmaze, TheTVDB and TMDB pages, the Ko-fi support link, and the **💡 Ideas & problems** link to GitHub Issues (`github.com/CRC-Digital-Cooperative/wanted/issues`). They open in a new tab with no referrer. The donate and feedback links are plain links — no widget or script is loaded, and the app never contacts Ko-fi or GitHub itself.
- **Copy app info** (Settings → About) only puts the app version, the media server type, the download client type and phone/desktop on *your* clipboard. No addresses, tokens, names, titles or counts, and nothing is sent — you decide what to paste. GitHub issues are public, so leave out tokens, IP addresses and private titles.

## Reminders and the calendar feed

- **No Web Push.** Push notifications would need the app to send through Google’s (FCM), Apple’s or Mozilla’s push servers. Wanted doesn’t: reminders are local notifications shown by the open app through its own service worker (`/sw.js`, served by the app, with no network code), plus your phone’s calendar.
- **Calendar feed** (`/cal/<token>.ics`): a random private token per person (stored in the local database, compared in constant time). Anyone with the link can read that person’s planned titles and times, so don’t share it; **Make a new private link** in the Planner turns the old one off. The token is blanked out of the app’s request log.
- Planner entries, Still watching answers, bumps, My list and episodes you marked stay in `data/wanted.db`.

## Secrets

- Tokens, API keys and passwords live only in `config.ini` (mode 600) or environment variables. The RSS feed address counts as a secret too, because it usually holds your private key: Settings only shows the feed's site name.
- They are never sent to the page (Settings shows only “Saved · ends in …1234”), never written to logs, exports (`wanted.txt`, `wanted.csv`), caches or error pages. Everything the app prints is passed through a filter that blanks any configured secret.
- Error pages are short and generic (no paths, versions or stack traces).

## Sharing

- By default the app answers only on this computer (`127.0.0.1`).
- If you make it reachable from other devices, **sign-in is required** (family mode turns on automatically). PINs are stored as salted PBKDF2 hashes; sessions use a signed HttpOnly cookie.
- Use it on your home network or over Tailscale only. **Never port-forward it** or put it on a public address.

## Your data

Everything stays in the `data/` folder next to the app: the SQLite database (tracked shows, ratings, requests, family members), caches and posters. Nothing is uploaded. Deleting `data/` removes it all.
