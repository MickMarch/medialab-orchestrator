# medialab-orchestrator

Front-door orchestrating gateway for the
[medialab](https://github.com/MickMarch/medialab) suite. The Discord bot talks
to exactly one service, this one. It brokers the whole lifecycle
(search -> download -> stop-seed -> resolve metadata -> rename -> Jellyfin
scan) and fans out to the downstream workers, torrent-downloader and
medialab-jellyfin, which are never client-facing.

A SQLite `pipeline_job` table is the system's spine: one row per torrent,
advanced one state at a time by an in-process asyncio worker and persisted
after each transition, so a restart resumes from the last committed state.

## Setup

```bash
uv sync --dev
cp .env.example .env     # then fill in the values
uv run medialab-orchestrator-dev   # dev, hot-reload
uv run medialab-orchestrator       # production
```

`.env.example` documents every variable: the gateway's own `API_KEY`, the two
downstream URL + key pairs, the media mount path, and the SQLite path.
Interactive docs at `/docs`.

The service runs as a container from the workspace `docker-compose.yml`, which
bind-mounts the host media dir and a volume for the SQLite file; see the
[workspace README](../README.md).

## API

All paths under `/api/v1`. Every endpoint except `/health` requires
`X-API-Key: <API_KEY>`.

`X-Medialab-Person` says for whom a call is made: the session of somebody who
signed in, `discord:<user id>`, or `emergency` for the emergency key of the web
UI. A call without it is one of the bot, the web UI or setup for itself, and may
only do what those need. `core/access.py` lists who may use each address:
everyone who was let in, whoever added the title, or only an admin. Refusals are
`401 SIGNED_OUT`, `403 ADMIN_ONLY` and `403 NOT_YOURS`.

| Method | Endpoint | Description |
|---|---|---|
| `GET` | `/health` | Public. Reachability of both downstream services, `needs_attention` (jobs waiting on a human), `vpn_interface_bound` (torrent-downloader's VPN assertion; `false` whenever the downloader is unreachable) and `credentials`: per-key health (`ok`, `invalid`, `unreachable`, `unknown`) for the TMDB, qBittorrent and Jellyfin keys as the workers report them, plus the bot's Discord login result. Only `invalid` needs a human. |
| `GET` | `/notices/pending` | Messages waiting to be sent, already worded; also marks the bot as seen. |
| `POST` | `/notices/results` | What Discord said about each: `sent`, `failed` or `retry`. |
| `GET` | `/notices` | Undelivered and recent messages, and any warnings. |
| `POST` | `/notices/{id}/retry`, `/notices/test` | Send a failed message again; queue a test message. |
| `PUT`, `DELETE` | `/notices/recipients/{discord_user_id}` | Turn messages on or off for one person. |
| `POST` | `/household/sign-in` | Checks a Jellyfin name and password. Answers the session of somebody who was let in; anyone new waits, and gets the names of the admins. At most 5 wrong passwords for a name and 20 from an address in 15 minutes, then `429 TOO_MANY_TRIES`. |
| `GET` | `/household/me` | Who the call is for, and their role. |
| `GET` | `/household` | Everyone who signed in. |
| `POST` | `/household/{person_id}/approve` | Let somebody in as `admin` or `general`. |
| `PUT`, `DELETE` | `/household/{person_id}` | Change the name, and for an admin the role and the Discord person; remove, which signs them out everywhere and keeps what they added. Who may use medialab is only decided on the website, so these are refused from Discord, except a name. The last admin stays (`409`). |
| `POST` | `/household/{person_id}/sign-out` | Sign this person out of the web UI on every device. |
| `GET`, `PUT`, `DELETE` | `/household/{person_id}/picture` | Their picture, kept in Jellyfin. `PUT` takes the file itself. |
| `GET` | `/bot/people` | Who may use the Discord bot, then the latest people who wrote to it and may not. |
| `PUT` | `/bot/people/{discord_user_id}` | The bot notes who wrote to it; answers whether they are approved. |
| `POST`, `DELETE` | `/bot/people/{discord_user_id}/approve`, `/bot/people/{discord_user_id}` | Approve; remove or forget. Removing stops their messages too. |
| `POST` | `/credentials/{name}` | The bot reports its Discord login result as a `CredentialState`; worker-owned names are refused with 422. |
| `GET` | `/search/tmdb?query=` | Proxy to torrent-downloader; each result gains `on_watchlist`, `watchlist_kind` and best-effort `in_library` (TMDB `tv` matches `show`). No job created. |
| `GET` | `/search/tmdb/{movie|show}/{tmdb_id}` | Proxy. Show detail carries the season list. |
| `GET` | `/search/tmdb/{movie|show}/{tmdb_id}/videos?season=` | Proxy: YouTube trailers and teasers, official first; `season` narrows a show to one season. |
| `DELETE` | `/search/cache` | Proxy to torrent-downloader `DELETE /cache`: drops cached search and TMDB result sets. |
| `GET` | `/search/torrents?query=&media_type=[&season=&episode=&alt_query=&title=&year=]` | Proxy; scope validated via `TorrentSearchScope`. `title` and `year` make each result carry `titleMatch`. |
| `GET` | `/search/torrents/progress?query=&media_type=[&season=&episode=&alt_query=]` | Proxy; where the search with the same parameters stands (`TorrentSearchProgress`). Default rate limit, polled by the web. |
| `GET` | `/discover/{movie\|show}[?genre=&list=&page=]` | Proxy to torrent-downloader: trending titles, popular in `genre`, or a `list` such as `christmas`. Sets `on_watchlist` and `watchlist_kind` from the watchlist and `in_library` from medialab-jellyfin (best effort, false on failure). `503` `TMDB_UNAVAILABLE` when TMDB is down. No job created. |
| `GET` | `/discover/{movie\|show}/genres` | Proxy: TMDB genre ids and names, usable as `genre`, and the `lists` on offer today, usable as `list`. |
| `GET` | `/titles/{movie\|show}/{tmdb_id}` | Proxy: a title with details, key crew, cast and crew (`TitleDetail`), with `on_watchlist`, `watchlist_kind` and `in_library` set. `404 TMDB_NOT_FOUND`, `503 TMDB_UNAVAILABLE` relayed. |
| `GET` | `/people/{person_id}?[page=&page_size=&sort=&kind=]` | Proxy: a person and one page of their movie and show credits (`PersonCreditsPage`). `page_size` is 10, 20 or 50 (else `422`); `sort` is `popular` or `newest` (undated first); `kind` is `all`, `movie` or `show`. Only the page shown gets the `in_library` badge (one best-effort Jellyfin lookup per media type). `404 TMDB_NOT_FOUND` relayed. |
| `GET` | `/search/people?query=&[page=]` | Proxy: one TMDB page of people by name (`PeopleSearchResponse`). |
| `GET` | `/shows/{tmdb_id}` | A show's header, seasons and episodes (`ShowBrowseResponse`). Each episode carries `aired`, `in_library` (best effort, false on failure), `release_season`/`release_episode` when the show's numbering maps it, and `queued_job_id`, the newest non-terminal job whose `season`/`episode` scope (release numbering) covers it. The header carries `on_watchlist` and `watchlist_kind`. `503` `TMDB_UNAVAILABLE` when TMDB is down. No job created. |
| `GET` | `/library[?details=]` | Every title in Jellyfin, from a kept list. One older than a minute is read anew behind the visit, for the next; `outdated_since` is set while Jellyfin does not answer. `details=true` adds genres, people, rating, length, whether a show ended, and whether anyone watched it. |
| `POST` | `/library/deletion-plans` | What deleting each of up to 50 whole titles (`item_ids`) would remove, from one listing of the library. A title Jellyfin no longer has is left out. No side effects. |
| `GET` | `/coming-up` | The Coming Up page: one card per title under `needs_you`, `downloading`, `waiting`, `ready` (7 days), `out_now` or `not_out`, the first that applies to the person who asks. A card has `counts` in episodes, `groups` of what is stuck by reason and `not_found` with why. `attention` is the same list as `GET /attention`. |
| `GET` | `/titles/{movie\|show}/{tmdb_id}/status` | The same card for one title; `404 TITLE_NOT_FOUND` when nothing is on its way and it is not on the list. |
| `DELETE` | `/coming-up/{movie\|show}/{tmdb_id}` | Cancel: takes the title off the list and deletes its unfinished downloads, for a general user their own. A title that somebody else added stays on the list. What is in the library stays. |
| `GET` | `/attention` | What needs somebody (`AttentionResponse`), each item with its `text` and the `actions` that are possible now. An admin gets everything, a general user their own stuck downloads. |
| `POST` | `/attention/{id}/{action}` | Do one of those actions; `text` says what came of it. `409` when it is not on the asker's list anymore, or for `choose_version` and `delete`, which need a choice first (`/jobs/{id}/redo`, `/library/delete`). Nobody is let in from Discord. |
| `POST` | `/titles/{media_type}/{tmdb_id}/attention/{action}` | One answer for several items of a title (`item_ids`): another copy, try again, keep waiting, ask an admin or give up. `202`, and carried out in the background; `run` on the card of the title has the progress, and for 10 minutes what came of it. `409` while another one runs for the title, or when nothing is left to answer. |
| `POST`, `DELETE` | `/titles/{media_type}/{tmdb_id}/search` | Admin. Look for other copies of stuck downloads (`item_ids`) and of `episodes` that were not found, with `options` `lower_quality` or `fewer_sharers`. `202`, and one at a time; `search` on the card has the progress and what was found, for an hour. Nothing starts. `DELETE` ends or forgets it. |
| `POST` | `/titles/{media_type}/{tmdb_id}/search/accept` | Admin. Get what the search `search_id` found, in the background like an answer for several. What was settled meanwhile is left alone. |
| `POST` | `/library/{item_id}/done-with` | Tell the admins that a title is not needed anymore. |
| `POST`, `DELETE` | `/titles/{media_type}/{tmdb_id}/add` | Add a title, or with `season` and `episode` one of them: written down and answered, then searched in the background. `DELETE` takes back what the asker added in the last minute. |
| `GET` | `/notifications` | News about followed titles and finished downloads of the last 90 days, newest first, each with `is_new`. Episodes of a season of which each came within 24 hours of the one before are one, with its `parts`. |
| `GET` | `/notifications/count` | How many are new, with the episodes of a season that are one line counted once. |
| `POST` | `/notifications/seen` | Body `{up_to}`: that one and all before it were seen. `204`. |
| `GET` | `/library/leftovers` | Files and torrents that belong to nothing anymore (`LeftoversResponse`), each with its reason and whether removing it is safe. No side effects. `409` while Tidy names is halfway or the media folder is empty. |
| `POST` | `/library/leftovers/remove` | Delete those with the given `fingerprints`, for good. One that changed since is kept and named in `problems`. |
| `GET` | `/library/tidy` | What giving every title Jellyfin's documented names would change (`TidyPreview`), and what is left alone with the reason. No side effects. |
| `POST` | `/library/tidy` | Rename the titles with the given `fingerprints`, in the background. `409` when the library changed since the preview, a run is going, or the last one stopped halfway a title. |
| `GET` | `/library/tidy/run` | The last run: each title's state, and why it stopped if it did. |
| `POST` | `/library/tidy/run/continue`, `/library/tidy/run/undo` | Go on with a run that stopped, or give its titles their old names back. |
| `GET` | `/watchlist/upcoming` | The release dates ahead of everything followed (`UpcomingResponse`), as read once a day after 9:00 local time (`TZ`) and at once for a new title: both dates of a movie, the start of a show's seasons and its next episode; `in_cinemas` lists the movies playing now, `undated` the rest that is not out with what it waits for, `ended` what was cancelled and the shows that have ended. A first or moved date, a cancelled title, an ended show, and with updates only the release itself, is a message to everyone who gets them. |
| `GET` | `/watchlist/movie/{tmdb_id}/release` | `MovieReleaseState`: the dates, `in_cinemas` and `out_at_home`. `404 TMDB_NOT_FOUND`, `503 TMDB_UNAVAILABLE` relayed. |
| `GET` | `/watchlist[?media_type=&kind=]` | The shared watchlist, newest first, with `in_library`. `kind` is `following`, or `saved` for a title that was added and not started yet; a following movie carries `movie` (`MovieFollowState`: quality, resolution, paused, dates and `stage`); a following item carries `follow` (start, resolution, paused, followed_at, last_checked_at, last_submitted). |
| `PUT` | `/watchlist/{movie\|show}/{tmdb_id}` | Body `{title, year, poster_path, overview}`. Idempotent upsert, `200` with the item; a repeat keeps the original `added_at` and any follow. |
| `DELETE` | `/watchlist/{movie\|show}/{tmdb_id}` | Removes the title: it is no longer downloaded automatically. Idempotent, `204` even when absent. A movie also leaves the list once it is in the library; a show stays. |
| `PUT` | `/watchlist/show/{tmdb_id}/follow` | Body `FollowRequest` (`start.mode` `new_only`, `from` with `season` and `episode`, or `beginning`; `resolution`, default `1080p`). The show must already be saved (`404` `WATCHLIST_ITEM_NOT_FOUND`); the UI saves, then follows. Sets `kind = following`, stamps `followed_at`, unpauses; idempotent. `422` for a movie. |
| `DELETE` | `/watchlist/{movie\|show}/{tmdb_id}/follow` | The same as deleting the title. |
| `POST` | `/watchlist/{movie\|show}/{tmdb_id}/follow/pause`, `/resume` | Updates only, and back to downloading (`paused`); the same as `level` on the follow. `200` with the item, `404` unless the title is on the list. |
| `POST` | `/watchlist/{movie\|show}/{tmdb_id}/follow/check` | Check now: runs one check for this title and returns `{"submitted": ["S02E05", ...]}`. `404` unless followed; `503` `TMDB_UNAVAILABLE` when the show view cannot be fetched. |
| `PUT` | `/watchlist/movie/{tmdb_id}/follow` | Body `MovieFollowRequest` (`quality` `home` or `cam_first`, `resolution`, defaults `home` and `1080p`, and `level`: `download` or `updates`). Follows it, or changes its options; without `level` it keeps its own. `404` unless the movie is on the list. |
| `POST` | `/watchlist/movie/resume-all` | Download every movie with updates only; the movies. |
| `POST` | `/watchlist/movie/{tmdb_id}/retry` | Search again for a movie whose download failed or was deleted. |
| `GET` | `/shows/{tmdb_id}/episode-groups` | The show's TMDB episode groups of type TV and `auto_group_id` (`EpisodeGroupsResponse`), proxied to torrent-downloader for the follow form's numbering choice. No job created. |
| `GET` | `/watchlist/show/{tmdb_id}/episodes` | `GET /shows/{tmdb_id}` plus, per episode, `submitted` (`submitted`, `ignored` or `null`) and `wanted` (the next tick will fetch it), and `seasons_follow`: one `SeasonFollowState` (`season`, `mode`, `attempts`, `last_tried_at`, `job_id`) per season that has one. `404` unless followed. |
| `DELETE` | `/watchlist/show/{tmdb_id}/episodes/{season}/{episode}/submission` | Retry: forgets the submission so the next tick may fetch the episode again. `204` even when absent. |
| `POST` | `/download` | Body `{source_url, media_type, tmdb_id}`, optional `release_name`, `season`, `episode` (the searched scope; both absent means the whole title). Creates a `pipeline_job`, forwards to torrent-downloader, stamps the returned `torrent_hash`. Returns the job (`202`). `503` `SOURCE_UNREACHABLE` (relayed) when the torrent's details page could not be fetched; retryable. `existing` says what to do about a copy of the movie in the library: `ask` (`409 COPY_IN_LIBRARY`), `keep` or `replace`; without it the copy is kept. A cinema recording is always replaced. The old copy goes only once the new one is in the library. `409 ALREADY_DOWNLOADED` when another job has the same release. |
| `POST` | `/download/best` | Body `BestDownloadRequest`. Downloads the best release at the resolution chosen for the title, else `preferred_resolution`. When there is none nothing starts, and `offer` names the best lower one. `409 COPY_IN_LIBRARY` as above; `422` for a show without a season. |
| `GET` | `/transfers` | Live downloader transfers merged with job rows. |
| `GET` | `/jobs[?status=][&media_type=&tmdb_id=]`, `GET /jobs/{id}` | Pipeline lifecycle view; `media_type` and `tmdb_id` together give the jobs of one title. Jobs in `DOWNLOAD_SUBMITTED` or `DOWNLOADING` carry live `progress` (`progress`, `download_speed`, `eta_seconds`, `state`) from one transfers read, or `null` when the read fails; an actively fetching submitted job is moved to `DOWNLOADING` on read. Each job carries `redo_of` (the job it replaces), `redone_by` (the newest job replacing it, computed on read), `dismissed_at`, and `attention_cause` (`TORRENT_GONE`, `DOWNLOAD_ERROR`, `RENAME`, `SCAN`, `MAY_BE_WRONG`, `OTHER`; `null` unless `FAILED` or `NEEDS_ATTENTION`), derived from `last_error` so a client can offer the action that resolves it. |
| `POST` | `/jobs/{id}/redo` | Body as `POST /download` (the newly picked torrent; `media_type` and `tmdb_id` must match the job's, else `422`). For a `DONE` job, or a `NEEDS_ATTENTION` job that placed nothing (`409` `JOB_NOT_DONE` otherwise), whose deletion plan is not refused (`409`). Creates the replacement job with `redo_of` and the old job's `season`/`episode`, deletes the old job (`DELETED`), then submits the download. Returns the new job (`202`). `502` `REDO_DELETION_FAILED` when the deletion fails: the old job is untouched and the replacement row is reused on the next call. |
| `GET` | `/jobs/{id}/deletion-plan` | What a delete would remove: torrent, download folder, placed files, Jellyfin path, or a refusal reason. No side effects. |
| `DELETE` | `/jobs/{id}` | Executes that plan; job becomes `DELETED`. `409` with the reason when refused. |
| `POST` | `/jobs/deletion-plan` | Body `{job_ids: [...]}` (1 to 100, duplicates collapsed). One `{job, plan}` per id in request order; an unknown id has `job: null` and a plan refused with `no such job`. No side effects. |
| `POST` | `/jobs/delete` | Body as above. Deletes each job exactly as `DELETE /jobs/{id}` does, one after another; a refusal or downstream failure is reported in that id's `error` and the rest still run. Always `200` for a valid body. |
| `POST` | `/jobs/{id}/retry` | Re-enter the worker from the last good state (`FAILED` or `NEEDS_ATTENTION`); resets the automatic retry budgets. `409` `JOB_NOT_RETRYABLE` for a `DELETED` or `DISMISSED` job, `409` if the job has no hash yet. |
| `POST` | `/jobs/{id}/dismiss` | Close a `FAILED` or `NEEDS_ATTENTION` job a human judged not worth pursuing: status `DISMISSED`, `dismissed_at` set, `last_error` and files untouched, the follow submission marked ignored. Idempotent. `409` `JOB_NOT_DISMISSABLE` for any other status. |
| `POST` | `/jobs/dismiss` | Body `{job_ids: [...]}` as the bulk delete. Dismisses each job as `POST /jobs/{id}/dismiss` does; a refusal or unknown id is reported in that id's `error`. Always `200` for a valid body. |
| `GET` | `/storage` | Disk usage of the media mount (measured here). |
| `GET` | `/settings` | Every service's runtime settings keyed by service name (`torrent-downloader` relayed, `medialab-orchestrator` local). |
| `PUT` | `/settings/{service}/{key}` | Override one setting (`{"value": ...}`) on the named service; `404` unknown service or key, `422` out of bounds. |
| `DELETE` | `/settings/{service}/{key}` | Drop the override. |
| `POST` | `/transfers/stop-seeding` | Proxy to torrent-downloader: pause every seeding (completed) torrent, never an in-progress download. `202`. No job involved. |
| `POST` | `/webhooks/torrent-complete` | Body `{hash, name}`, sent by the completion relay. Matches the job by hash (or orphan-inserts), advances it off the request thread, returns `202`. |

Errors: `{"status": "error", "code": "<ErrorCode>", "detail": "..."}`. Every
response includes an `X-Request-ID` UUID.

## Runtime settings

Declared in `core/settings.py`, read and overridden through `/settings`
(`medialab-orchestrator` service). Each has a `.env` default of the same name
in upper case; an override persists in `SETTINGS_PATH` and applies at the next
tick of the loop it tunes.

| Key | Range | Default | Tunes |
|---|---|---|---|
| `health_poll_interval_seconds` | 0 to 3600 | 300 | Seconds between health-poll ticks; 0 pauses it. |
| `auto_resume_max` | 0 to 10 | 3 | Resumes of a stalled download before `NEEDS_ATTENTION`. |
| `auto_retry_max` | 0 to 10 | 2 | Retries of a `FAILED` job before `NEEDS_ATTENTION`. |
| `dead_copy_hours` | 0 to 168 | 6 | Hours without any data after which somebody is asked about a download that stopped partway and that nobody shares, twice as many while a tracker lists somebody; 0 turns this off. |
| `unstarted_copy_hours` | 0 to 168 | 1 | Hours after which a download that never got any data and that nobody shares is replaced, or asked about when a person chose it, twice as many while a tracker lists somebody; 0 turns this off. |
| `preferred_resolution` | 4K, 1080p, 720p | 1080p | Resolution of the one-tap download. |
| `follow_poll_interval_seconds` | 0 to 604800 | 21600 | Seconds between follow-poll ticks; 0 pauses it. |
| `follow_max_submissions_per_tick` | 1 to 20 | 3 | Downloads of one followed show that are going at the same time; the next starts when one finishes, is paused or gets no data for an hour. Another copy of one that never started comes on top. |
| `follow_delay_hours` | 0 to 168 | 12 | Hours after an episode's air date (start of that day, UTC) before a follow fetches it. |
| `follow_minimum_seeders` | 0 to 1000 | 50 | Seeder floor passed to the downloader's automatic pick. |
| `movie_check_interval_hours` | 1 to 168 | 12 | Hours between two searches for the same movie. |
| `movie_home_fallback_days` | 0 to 365 | 180 | Days after its cinema release a movie without a home date on TMDB counts as out at home. |
| `follow_pack_minimum_seeders` | 0 to 1000 | 20 | Seeder floor for a season pack pick. |
| `follow_pack_timeout_seconds` | 5 to 120 | 30 | Search timeout for a season pack pick. |
| `follow_pack_retry_timeout_seconds` | 5 to 120 | 90 | Search timeout of the second look for a missing pack. |
| `follow_pack_retry_minimum_seeders` | 0 to 1000 | 5 | Seeder floor of the second look for a missing pack. |
| `media_notice_detail` | `off`, `discreet`, `full` | `discreet` | What the Discord message says when new media is ready. |
| `notice_overdue_minutes` | 5 to 1440 | 60 | Minutes an undelivered message or a silent bot is allowed before a warning. |
| `web_address` | text | empty | Address of the web UI at home, which the Discord bot gives to approved people. A bare address gets `http://` and port 8081. |

## Follow poll and the Discord notice

`services/follow.py` is the second loop beside the health poll. Every tick it
walks the unpaused followed shows: fetches the show view (`GET /shows/{id}`),
keeps the episodes on or after the start point that aired at least
`follow_delay_hours` ago, are not in the library, not queued and never
submitted, and groups them by season. A complete season (every listed episode
aired at least the delay ago) from which nothing is in the library, queued or
submitted is asked for as one season pack (`pick` with `season` only, the
`follow_pack_*` profile); a found pack is one season job and a submission row
for every episode of the season, so deleting or redoing it covers the whole
season. A missing pack is looked for once more with the `follow_pack_retry_*`
profile; still missing, the season goes to mode `episodes` in `follow_season`
and on in the same check, with the seeder floor of that second look. After a week
the pack is looked for again, as long as nothing of the season was found. Every other season is asked for episode by episode in
air order with `follow_minimum_seeders`. An ended show with two seasons or more
of which everything is wanted, and nothing is there or on its way, is first asked
for as one download (`whole_series_of`), once and only in the chosen resolution.
What a finished pack turns out not to contain is wanted again, one by one. The
limits of whoever added the show count at every step; a whole series over them
goes by season without asking anybody. Each candidate is submitted exactly as
`POST /download` would. `NO_CANDIDATE` moves on; a downloader error stops that
show until the next tick. One check starts searches for 20 minutes at most; what
it did not reach comes first in the next, and what was not found goes last.

### Movies

The same tick, and a second loop that wakes when a movie is started, checks the
unpaused movies (`services/movies.py`), each at most once per
`movie_check_interval_hours`. A movie waits until it is out at home; one set to
"cam until then" takes a recording while it is in cinemas. A movie in the
library leaves the list; when the library cannot be read, nothing is searched.
A download that was refused, failed for good or was deleted is not repeated
until Retry. Design: `docs/specs/auto-download.md`.

What a download replaces is written on its job (`replaces`) and deleted, with
the plan of the Library page, once the new files are in the library
(`services/copies.py`). What cannot go then is tried again on the next tick.

## Media-ready messages

When a job reaches `DONE`, a message for everyone who turned messages on in the bot
is stored in the same database step. medialab-bot collects waiting messages,
sends them privately and reports what Discord said. A message is `waiting`
until Discord accepts it (`sent`) or refuses it for good (`failed`, with the
reason); a disconnect, rate limit or outage keeps it waiting. Downloads that
finish before the bot collects share one message. At `full`, the episodes of a season
have a message of their own: one that comes within 24 hours of the last, or while it still waits,
is added to it, and it
goes out again with `replaces`, the Discord message the bot then deletes. Sent messages are kept 30
days; the others stay until they are delivered or the person turns messages off.
`GET /health` lists `notice_warnings` when a message failed, one is overdue, or
the bot has gone quiet.

`media_notice_detail` sets the wording: `off`, `discreet` (no titles, the
default) or `full`. The gateway words every message, so a title never leaves it
at `discreet`. Turning messages `off` holds what is waiting; turning them on
again delivers it.

## Wiring the qBittorrent completion hook

The post-download pipeline runs only when qBittorrent tells the orchestrator a
torrent finished. Without this, jobs sit at `DOWNLOAD_SUBMITTED` until the
health poll notices.

### Containerized qBittorrent (compose stack)

qBittorrent runs in the gluetun namespace and ships `curl`, so the hook is one
command in its preferences, seeded by the workspace provision script:

```
curl -s -X POST http://medialab-orchestrator:8000/api/v1/webhooks/torrent-complete -H "Content-Type: application/json" -H "X-API-Key: <the gateway API_KEY>" -d '{"hash":"%I","name":"%N","content_path":"%F"}'
```

`%I` is the info-hash, `%N` the torrent name, `%F` the content path: the real
root file or folder on disk, which the display name is not. gluetun must allow
egress to the compose subnet (`FIREWALL_OUTBOUND_SUBNETS`) for the call to
leave the namespace; the workspace compose sets that.

### Host-installed qBittorrent (deprecated)

`src/medialab_orchestrator/scripts/notify_complete.py` is a standalone,
stdlib-only relay for a qBittorrent that runs on the host. It stays for one
more release while host installs migrate to the compose layout, then goes.

1. Copy `notify_complete.py` anywhere on the host (e.g.
   `C:\medialab\notify_complete.py`).
2. Give it its env. qBittorrent's completion command inherits the qBittorrent
   process environment, so set these as user or system environment variables
   (or wrap the call in a `.bat` that sets them; keep that file out of git):
   `ORCHESTRATOR_URL=http://localhost:8000` and
   `ORCHESTRATOR_API_KEY=<the gateway API_KEY>`.
3. qBittorrent -> Tools -> Options -> Downloads -> "Run external program on
   torrent completion":
   ```
   python "C:\medialab\notify_complete.py" "%I" "%N" "%F"
   ```
   Use the full path to `python` if it is not on qBittorrent's PATH.

Verify with `GET /api/v1/jobs`: a completed torrent's job should leave
`DOWNLOAD_SUBMITTED` and progress to `DONE`.

### Windows write-lock note

If a download errors with `Couldn't write to file. Reason: 'Access is denied'`
and flips to upload-only, that is a transient file lock (typically Windows
Defender scanning the file mid-write), not a medialab bug. Add a Defender
exclusion for the media directory and `qBittorrent.exe`. Automatic recovery of
errored torrents is tracked in
[MickMarch/medialab#20](https://github.com/MickMarch/medialab/issues/20).

## Development

```bash
uv run pytest
uv run ruff check . && uv run ruff format --check . && uv run mypy src
```

Standards, workflow and release process: [workspace CLAUDE.md](../CLAUDE.md).
Code-local notes: [CLAUDE.md](CLAUDE.md).
