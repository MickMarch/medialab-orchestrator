# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project
adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [2.32.0] - 2027-01-01

### Added

- `POST /titles/{type}/{id}/attention/{action}`: one answer for everything of a title that is stuck for the same reason. It is carried out in the background, with its progress on the card (MickMarch/medialab#286).
- `POST /titles/{type}/{id}/search`: an admin looks for other copies of what is stuck or was not found, with lower quality or fewer sharers. What it found is on the card, and starts with `POST .../search/accept` (MickMarch/medialab#286).

## [2.31.0] - 2027-01-01

### Added

- `POST` and `DELETE /titles/{media_type}/{tmdb_id}/add`: add a title, a season or an episode and be answered before anything is searched, and take that back. Seasons and episodes that were added by themselves are looked for one after the other, again every 6 hours, and a season without a download of its own episode by episode (MickMarch/medialab#298).

### Changed

- Episodes of a season that come in within 24 hours of each other are one notification, and one Discord message that is sent again with all of them when `media_notice_detail` is `full` (MickMarch/medialab#299).

## [2.30.0] - 2027-01-01

### Fixed

- Try another copy and Wrong show, pressed for several downloads in a row, wait for their turn instead of failing with a 429 of the downloader.

### Changed

- `GET /library` answers from a list that is kept. It is read anew after every download, deletion and rename, and behind a visit when it is older than a minute, so nobody waits for it. What is deleted is off the list at once, and while Jellyfin does not answer, `outdated_since` says from when the list is. Deleting still reads everything when it is asked (MickMarch/medialab#295).

## [2.29.0] - 2027-01-01

### Added

- `GET /coming-up` says how each title stands: `counts` in episodes that add up to what was asked for, `groups` of what is stuck by reason, and `not_found` with why the last search took no copy: too few sharers, only another quality, only copies that failed before, or not listed (MickMarch/medialab#286).
- `GET /titles/{media_type}/{tmdb_id}/status`: the same card for one title.
- A started download that got no data for an hour is `slow`.
- Who added a title that is not out yet.

### Changed

- A title is in one place on `GET /coming-up`: in `needs_you` when the person who looks can do something about it, else in the first group that applies. A title with only slow downloads is in `waiting`.

## [2.28.0] - 2027-01-01

### Added

- Setting `unstarted_copy_hours` (1 by default): a download that never got any data is replaced after that time instead of `dead_copy_hours`, which is now for downloads that stopped partway (MickMarch/medialab#291).

### Changed

- Auto-download starts the next episode of a show when a download finishes, fails, is deleted or gets no data for an hour, instead of at the next check. `follow_max_submissions_per_tick` is now how many downloads of one show are going at the same time (MickMarch/medialab#291).

## [2.27.1] - 2027-01-01

### Fixed

- A download that got no data for twice as long as `dead_copy_hours` counts as dead, also while a tracker lists sharers (MickMarch/medialab#287).
- A show with many missing episodes does not use up the searches of the others: Auto-download and the search for another copy spread their searches, and wait and go on when torrent-downloader refuses a call for coming too soon (MickMarch/medialab#288).
- A title that waits only for an admin is not under Not out yet as well for a general user (MickMarch/medialab#286).

## [2.27.0] - 2026-12-31

### Added

- A download that nobody shares is replaced by another copy, checked beside the health poll. A dead season pack goes on as single episodes. After three dead copies, without another one, or when part of it arrived or a person chose it, it is under Needs attention with `keep_waiting` as a new action. The setting `dead_copy_hours` says after how many hours (MickMarch/medialab#280).

## [2.26.0] - 2026-12-31

### Added

- Coming Up and Needs attention name the country of a show that shares its name with another (MickMarch/medialab#274).

## [2.25.0] - 2026-12-31

### Added

- Before a show that medialab chose by itself goes into the library, the sound languages and the length of its files are checked. One that does not fit is held under Needs attention, with "It's the right one" and "Wrong show" to choose from. A release that was the wrong show is never picked for that title again (MickMarch/medialab#274).

## [2.24.0] - 2026-12-31

### Changed

- Auto-download falls back by itself: an ended show is looked for as one download, then season by season, then episode by episode, all in the same check. A season that is not there in one piece no longer waits for a choice, and `POST /watchlist/show/{tmdb_id}/seasons/{season}/decision` is gone (MickMarch/medialab#274).

### Fixed

- A download that was given up no longer comes back when its torrent finishes later (MickMarch/medialab#274).
- Episodes a season download turned out not to contain are looked for one by one; they counted as fetched (MickMarch/medialab#274).

## [2.23.2] - 2026-12-31

### Fixed

- Auto-download took another show with a similar name, such as "Love Island US" for the Czech "Love Island", and renamed it to the wanted episode. The title, year, country and air date are checked now, as is the country for a download started with one press (MickMarch/medialab#274).
- A slow search no longer counts as a downloader that is down, which stopped a show at the same place on every check (MickMarch/medialab#274).

## [2.23.1] - 2026-12-31

### Fixed

- A download with a single file in its own folder could not be put into the library. Trying such a job again finds the file now (MickMarch/medialab#270).
- A download folder that another torrent still writes to is neither placed nor deleted (MickMarch/medialab#270).
- `DCPRip` releases count as cinema recordings: the movie stays on the list until the home release (MickMarch/medialab#270).

## [2.23.0] - 2026-12-31

### Added

- `GET /attention` and `POST /attention/{id}/{action}`: one list of what needs somebody, with what can be done about each item. A general user sees their own stuck downloads and can try another copy or ask an admin (MickMarch/medialab#263).
- "Try another copy" looks for the best copy again and leaves out those that failed. A general user has two tries, within their limits; after that the download goes to an admin (MickMarch/medialab#263).
- `POST /library/{item_id}/done-with` tells the admins that a title is not needed anymore (MickMarch/medialab#263).
- Admins get one Discord message about each item that needs them. A stuck download of somebody else is theirs for a day first, unless they hand it over (MickMarch/medialab#263).

### Changed

- "Ready to watch" messages go to whoever added the title, and to the admins with the name of who that was. Discord people without an account still hear about everything (MickMarch/medialab#263).
- `people_waiting` of `GET /coming-up` is empty; new people are part of `attention` (MickMarch/medialab#263).

### Removed

- `POST /coming-up/{media_type}/{tmdb_id}/over-limit`, replaced by the actions of `/attention` (MickMarch/medialab#263).

### Fixed

- Retrying a download that was not complete put the unfinished file into the library. It now goes on downloading, or says that the torrent is gone (MickMarch/medialab#263).
- Names and titles in Discord messages are shown as they are written, on one line: a name could hold a link that reads as something else (MickMarch/medialab#263).
- Whose account is switched off in Jellyfin gets no more "ready to watch" messages (MickMarch/medialab#263).
- Another copy of a cinema recording is still known as one (MickMarch/medialab#263).
- Lists of downloads wait at most a few seconds for the progress of downloads that run (MickMarch/medialab#263).

## [2.22.0] - 2026-12-30

### Added

- People sign in with their Jellyfin account and are let in by an admin, as admin or general user; names, roles, pictures and their Discord person under `/household`. Who may use medialab is only decided on the website, never from Discord (MickMarch/medialab#262).
- `POST /household/{id}/sign-out` ends the sessions of a person on every device (MickMarch/medialab#262).
- Titles and downloads remember who added them (MickMarch/medialab#262).
- A general user can add up to `limit_request_gb` of a title while `limit_free_disk_gb` stays free; an admin decides about the rest (MickMarch/medialab#262).
- Being kept posted about a title without adding it is for admins; a general user is refused, never given a download instead (MickMarch/medialab#262).
- `DELETE /coming-up/{media_type}/{tmdb_id}` cancels a title: off the list, and its unfinished downloads deleted (MickMarch/medialab#262).

### Changed

- Every address except `/health` has a rule for who may use it, checked with the `X-Medialab-Person` header. A call without it can no longer change anything for somebody (MickMarch/medialab#262).
- What is new under notifications is counted for each person (MickMarch/medialab#262).
- An invalid request is answered without repeating what was sent (MickMarch/medialab#262).

## [2.21.0] - 2026-12-30

### Added

- `GET /coming-up`: what needs attention, and one card per title in the first group that applies: downloading, waiting, ready to watch, not out yet (MickMarch/medialab#261).

## [2.20.0] - 2026-12-30

### Added

- A show can be added with only some of its seasons, and without the episodes that air later; such a show leaves the list once everything chosen has arrived (MickMarch/medialab#260).
- `GET /jobs?media_type=&tmdb_id=`: the jobs of one title (MickMarch/medialab#260).

### Changed

- A show that is added or changed is searched for at once instead of at the next check, one check of a show at a time (MickMarch/medialab#260).
- Choosing a whole show or a season again also brings back what was deleted from it, or fetched before and gone since (MickMarch/medialab#260).
- Changing what is followed keeps the day it started, except when only new episodes, or only what is out now, is chosen, or when only news was wanted before (MickMarch/medialab#260).
- The follow check waits while the library cannot be read, instead of taking it for empty (MickMarch/medialab#260).
- Following a title without naming a resolution takes the preferred one from the settings (MickMarch/medialab#260).
- Messages say "is ready to watch" instead of "available", and name the Coming Up page (MickMarch/medialab#260).

### Fixed

- A dismissed job no longer makes its episodes look queued (MickMarch/medialab#260).

## [2.19.0] - 2026-12-30

### Added

- `GET /library?details=true` adds genres, people, rating, length, running or ended, and watched to each title (MickMarch/medialab#256).
- `POST /library/deletion-plans`: the deletion plan of up to 50 titles at once (MickMarch/medialab#255).
- Notification centre: `GET /notifications`, `GET /notifications/count` and `POST /notifications/seen`. News about followed titles and finished downloads are kept for 90 days, also with messages off or nobody on Discord (MickMarch/medialab#258).
- Two new updates, also sent to Discord: a followed movie is in cinemas now, and a season was announced without a date (MickMarch/medialab#258).

## [2.18.0] - 2026-12-25

### Added

- `imdb_id` on `GET /titles/{media_type}/{tmdb_id}` (MickMarch/medialab#252).

## [2.17.0] - 2026-12-25

### Added

- `GET /watchlist/upcoming` lists the movies in cinemas now, and says what a title without a date waits for (MickMarch/medialab#247).

## [2.16.0] - 2026-12-25

### Fixed

- A show that is switched to updates only, or no longer followed, while it is
  being searched is not downloaded any more (MickMarch/medialab#242).
- With messages switched off, one about media that still waited no longer counts
  as overdue (MickMarch/medialab#242).

### Added

- Following has two levels: `level` on the follow routes, `follow_level` on every
  title. Updates only never downloads, also not on "check now"
  (MickMarch/medialab#242).
- `GET /watchlist/upcoming`: release dates of everything followed, read once a
  day; a first or moved date is a Discord message, and so is a release of a title
  with updates only. Cancelled titles and ended shows are listed apart,
  and the day it happens is a message (MickMarch/medialab#242).
- `GET /watchlist/movie/{tmdb_id}/release`: whether a movie is in cinemas or out
  at home (MickMarch/medialab#242).

## [2.15.0] - 2026-12-25

### Added

- `list` on `GET /discover/{movie|show}`, and `lists` on its genres: seasonal lists
  and Kids (MickMarch/medialab#241).

### Fixed

- Pausing, resuming, retrying or following a title answers with `in_library`, as
  the list does (MickMarch/medialab#241).

## [2.14.0] - 2026-12-23

### Added

- `GET /search/suggest`: names offered while typing, with its own rate limit; the list of bot people says who gets messages (MickMarch/medialab#237).

## [2.13.0] - 2026-12-23

### Changed

- Approving a person for the bot turns their messages on, and the hello says so (MickMarch/medialab#236).
- A message with titles says when a movie is a cam, whether the home release is still being watched for, and when it takes the place of the cam (MickMarch/medialab#236).

## [2.12.0] - 2026-12-23

### Changed

- `web_address` is checked, and a bare address is completed: `192.168.1.20` becomes `http://192.168.1.20:8081`. An address with a path is no longer taken (MickMarch/medialab#230).

## [2.11.1] - 2026-12-23

### Fixed

- An update no longer stops to ask for the optional `WEB_ADDRESS` (MickMarch/medialab#210).

## [2.11.0] - 2026-12-23

### Added

- Setting `web_address`: the address of the web UI at home, which the Discord bot gives to approved people (MickMarch/medialab#210).

### Fixed

- Changing the options of a followed show no longer resumes a paused one, and "new episodes only" keeps the day it started, so episodes in between are not skipped (MickMarch/medialab#210).

## [2.10.0] - 2026-12-23

### Added

- The list of people who may use the Discord bot, under `/bot/people`: the bot notes who wrote to it, the web UI approves or removes them, and an approved person gets a hello (MickMarch/medialab#213).

### Changed

- Only approved people can get messages. Anyone who has messages on already is approved by the update (MickMarch/medialab#213).

## [2.9.0] - 2026-12-22

### Added

- A download of a release that another job already has is refused with `409 ALREADY_DOWNLOADED` instead of being fetched a second time (MickMarch/medialab#205).
- Movies download automatically like shows do. A movie waits for its home release, or takes a cinema recording until then, which is replaced once the home release is in the library. New routes under `/watchlist/movie`: follow, pause, resume, check, retry and `resume-all` (MickMarch/medialab#205).
- `POST /download/best` downloads the best release at the preferred resolution, or names the best lower one without starting anything (MickMarch/medialab#215).
- `POST /download` takes `existing` (`ask`, `keep`, `replace`) for a movie that is in the library already. An old copy goes only once the new one is in (MickMarch/medialab#205).
- `existing=replace` answers `409 COPY_NOT_REPLACEABLE` for a copy that only the user can delete, such as a disc folder.
- Settings `preferred_resolution`, `movie_check_interval_hours` and `movie_home_fallback_days`.

- `POST /download/best` answers `not_out_yet` for a movie before its home release, and searches an episode by the number releases use.

### Changed

- A title is on the list to be downloaded; there are no bookmarks. Titles that were only saved become automatic downloads, paused, at the first start. Followed shows carry on unchanged (MickMarch/medialab#205).
- A cinema recording in the library is replaced by any new download of the movie, without asking.

### Fixed

- Names such as `The.Screener.1080p`, `MAX.TC.HDR` and `HDRip.TS` are no longer labelled as cinema recordings.

## [2.8.0] - 2026-12-22

### Added

- `GET /library/leftovers` lists what belongs to nothing anymore: folders without a video, text files from torrent sites, samples, programs, forgotten downloads and dead torrents. `POST /library/leftovers/remove` deletes the picked ones. What may be the only copy is never suggested (MickMarch/medialab#219).

### Fixed

- Deleting a download also removes the subtitles, pictures and metadata that belong to its videos, and the title's folder once no video is left in it. The deletion plan lists them (MickMarch/medialab#219).

## [2.7.0] - 2026-12-22

### Added

- Tidy names: `GET /library/tidy` previews giving every title already in the library Jellyfin's documented names, and `POST /library/tidy` renames the chosen ones in the background. Copies of one movie are joined as versions, play positions are carried over, jobs follow their files, and nothing is ever replaced. A run that stops can be continued or undone (`/library/tidy/run`, MickMarch/medialab#216).

## [2.6.1] - 2026-12-22

### Fixed

- Deleting an old job no longer takes a newer copy that has since got the same name, nor a download another job is still using (MickMarch/medialab#218).
- A download with a video type that cannot be placed, such as `.wmv`, fails before anything moves. A retry could report it as done with only its sample placed (MickMarch/medialab#218).
- A job deleted while it is being processed stays deleted, a season pack finishes when one of its placed episodes was deleted meanwhile, and a half-placed copy no longer makes the next one use a second folder (MickMarch/medialab#218).

## [2.6.0] - 2026-12-22

### Added

- New files carry a quality label (`Title (Year) [tmdbid-N] - 1080p.mkv`, `Title S01E01 - 1080p.mkv`), so Jellyfin shows several copies as versions of one title. A movie recorded in a cinema is labelled `CAM` (MickMarch/medialab#216).
- Movies on several discs, separate audio tracks and `.ssa`, `.sup` and `.smi` subtitles are placed with their movie or episode (MickMarch/medialab#216).

### Changed

- New title folders carry the TMDB id, as Jellyfin's documentation recommends. A title that is already there keeps its folder (MickMarch/medialab#216).

### Fixed

- Placing a download never overwrites a file: not a second copy, not after a retry or a restart, and not when two downloads finish together. Every move is written down first and a retry finishes exactly those (MickMarch/medialab#216).
- Deleting a job never takes a file another copy owns (MickMarch/medialab#216).
- A download without a video, such as a fake `.exe`, fails and is left alone. It was reported as done (MickMarch/medialab#216).
- A download is only looked for in the staging folder, never in the library (MickMarch/medialab#216).

## [2.5.0] - 2026-12-22

### Added

- `GET /library` lists every title Jellyfin holds. `POST /library/deletion-plan` and `POST /library/delete` remove a movie, show, season or episode whether or not a job placed it, after listing every file (MickMarch/medialab#187).

## [2.4.0] - 2026-12-22

### Added

- A private Discord message when new media is ready, stored in the same step that finishes the job and tracked per person until Discord accepts it: `/notices` routes, `media_notice_detail` and `notice_overdue_minutes` settings, and `notice_warnings` in `GET /health` (MickMarch/medialab#206).

### Changed

- `DISCORD_NOTIFY_WEBHOOK_URL` no longer posts every follow submission; the media-ready message replaces it (MickMarch/medialab#206).

### Fixed

- A failed step on an in-memory job store is rolled back instead of being kept by the next commit.

## [2.3.0] - 2026-12-22

### Added

- `GET /search/torrents` forwards `title` and `year` to torrent-downloader, whose results then carry `titleMatch` (MickMarch/medialab#197).

## [2.2.0] - 2026-12-21

### Changed

- A person's credits sorted by popularity put guest TV appearances last
  (MickMarch/medialab#195).

## [2.1.0] - 2026-12-21

### Added

- Title and person pages (MickMarch/medialab#191): `GET /titles/{media_type}/{tmdb_id}`
  (cast, crew, watchlist and library flags), `GET /people/{person_id}` (credits with watchlist and library flags,
  filtered by kind, sorted by popularity or newest, paged 10, 20 or 50, with
  the in-library badge) and `GET /search/people`. `TMDB_NOT_FOUND` is relayed
  as 404.

## [2.0.1] - 2026-12-18

### Fixed

- A job whose download never reached qBittorrent no longer stays
  `DOWNLOAD_SUBMITTED` forever (MickMarch/medialab#184). A download the
  downloader refuses flags the job `NEEDS_ATTENTION` with the reason and still
  returns the error, and the health poll flags any job still without a torrent
  hash `UNSUBMITTED_GRACE_SECONDS` (default 600) after it was created.

## [2.0.0] - 2026-11-20

### Removed

- **Breaking:** the Jellyfin Discover libraries and in-app requests
  (MickMarch/medialab#168). `POST /jellyfin/events` is gone (now `404`), as
  are the Discover reconcile and request loops, the `jellyfin_request` store
  and the Discover placeholder and favorites calls to medialab-jellyfin.
- **Breaking:** config and runtime settings `jellyfin_request_users`,
  `discover_refresh_seconds`, `discover_poll_seconds`,
  `discover_recommendations_per_title`, `jellyfin_request_retry_hours`,
  `jellyfin_request_resolution` and `JELLYFIN_WEBHOOK_SECRET`. The config
  rejects unknown keys in a `.env` file; `bin/medialab-setup.sh update`
  strips these from the service `.env` files.
- The `released` flag of the torrent-downloader discover call and the
  recommendations call, which only the reconcile used.

### Changed

- Startup drops the `jellyfin_request` table if it exists; watchlist entries
  a request created stay as ordinary saved or followed entries.
- Before that drop, an open request that had filed nothing yet (`requested`
  or `not_found`) is saved to the watchlist, so the title is not lost; a title
  already on the watchlist is left as it is, and a show is saved, not followed.

## [1.13.1] - 2026-11-20

### Fixed

- Rename reads an episode code with a release version (`S03E01v2`); PTN
  lost the season on these names and failed the whole pack
  (MickMarch/medialab#167).

## [1.13.0] - 2026-11-05

### Added

- Show numbering (MickMarch/medialab#162): a follow stores `numbering`
  (`auto`, `tmdb` or `group` with `episode_group_id`) and
  `prefer_multi_audio`. The follow poll groups packs by release season
  (`S03` for a TMDB single-season anime), picks an episode by its release
  code with its absolute number, and passes the audio preference. Changing a
  follow's numbering clears its season pack states.
- `GET /shows/{tmdb_id}/episode-groups`: the show's TV episode groups and
  the auto choice, for the web follow form.
- The show browse view carries each episode's release code
  (`release_season`, `release_episode`) when the show's numbering maps it.
- Rename maps release codes (`S03E01`) and fansub absolute names
  (`Title - 48 (1080p)`) to TMDB numbering through the show's numbering, so
  files land where Jellyfin matches them.

### Changed

- A season job's scope is read as the release season (what a season search
  finds); episode jobs stay in TMDB numbering. Both are unchanged for an
  unmapped show.
- Rename fails and retries when a show's numbering cannot be read, instead
  of placing a release code in the wrong season.
- The first start after upgrading clears follow season pack states once:
  they were written in TMDB seasons. A parked pack is tried again.
- medialab-contracts pinned to v1.7.0.

## [1.12.0] - 2026-11-04

### Added

- `POST /jellyfin/events`: the Jellyfin Webhook plugin's event wakes the
  request poll at once. Keyed by `JELLYFIN_WEBHOOK_SECRET` in the
  `X-Medialab-Webhook-Secret` header (constant-time), not the gateway API key;
  the body is not read (MickMarch/medialab#158).

### Security

- The gateway `X-API-Key` check compares in constant time.

## [1.11.0] - 2026-11-03

### Added

- `jellyfin_request_resolution` runtime setting (`JELLYFIN_REQUEST_RESOLUTION`,
  default `1080p`, choices `PICK_RESOLUTIONS`): the resolution a Jellyfin
  movie request picks at and a show request follows at
  (MickMarch/medialab#153).

## [1.10.0] - 2026-11-02

### Added

- Discover reconcile loop: at startup and every `discover_refresh_seconds`,
  writes Jellyfin Discover placeholders for the watchlist, released popular
  titles and released recommendations seeded by allowed users' library
  favorites, minus the library; removes stale `available` ones, never one in
  a request, and removes nothing when a source failed
  (MickMarch/medialab#142).

- Jellyfin requests: a favorite on a Discover placeholder from a
  `jellyfin_request_users` user files a request (`jellyfin_request` table).
  Movies get the automatic movie pick, retried every
  `jellyfin_request_retry_hours` while nothing is found; shows are followed
  from the beginning and checked at once. The placeholder title shows
  Requested, Downloading or Not found yet; it is removed when the title
  reaches the library (MickMarch/medialab#142).

## [1.9.1] - 2026-11-02

### Fixed

- `.env.example` leaves `JELLYFIN_REQUEST_USERS` commented out. An empty
  value made `medialab-setup update` stop and ask for it; unset already means
  nobody may request.

## [1.9.0] - 2026-11-02

### Added

- Client calls for Jellyfin in-app requests: Discover placeholder write,
  delete, list and refresh plus favorites on medialab-jellyfin; released
  discover, recommendations and movie-scope automatic picks on
  torrent-downloader (MickMarch/medialab#142).
- Runtime settings `jellyfin_request_users`, `discover_refresh_seconds`,
  `discover_poll_seconds`, `discover_recommendations_per_title` and
  `jellyfin_request_retry_hours` (MickMarch/medialab#142).

### Security

- certifi upgraded for PYSEC-2026-4320.

## [1.8.0] - 2026-10-07

### Added

- Credential health: `GET /api/v1/health` carries a `credentials` map merging
  each worker's per-key states with the bot's login report; an unreachable
  worker's keys read `unreachable`. `POST /api/v1/credentials/{name}` lets the
  bot report its Discord login result. On the health poll cadence the
  orchestrator posts one Discord notice per credential entering or leaving
  `invalid`, remembered in `CREDENTIALS_PATH` so a restart does not
  re-announce (MickMarch/medialab#136).

### Changed

- medialab-contracts pin moved to the release carrying the credential models.

## [1.7.0] - 2026-10-05

### Added

- `GET /search/torrents/progress`: proxy to torrent-downloader's progress
  read for a search in flight, same parameters as `/search/torrents`.

### Changed

- medialab-contracts pinned to the tag that carries `TorrentSearchProgress`.

## [1.6.0] - 2026-10-05

### Added

- RENAME: a show video whose file name carries no season and episode takes
  them from the nearest parent folder under the download root that does, then
  from the release name. Only one video may claim a folder-derived code; a
  second claimant, or a code a properly named file already owns, stays an
  extra. The placement is logged at INFO with the name it came from.

## [1.5.2] - 2026-10-04

### Fixed

- `POST /download` and `POST /jobs/{id}/redo` pass torrent-downloader's
  `503 SOURCE_UNREACHABLE` through with its status and code instead of
  collapsing it into `502 DOWNSTREAM_UNAVAILABLE`, so the bot and web can tell
  a retryable source fetch failure from a dead worker.

## [1.5.1] - 2026-10-04

### Fixed

- A show pack with a video that carries no episode number (a bundled movie, a
  featurette) no longer fails the whole job. Episodes are placed, the extra goes
  to `extras/` under the series folder, is listed in `placed_paths` and logged at
  WARNING. A pack where no video parses at all still fails `EPISODE_UNPARSEABLE`.

## [1.5.0] - 2026-10-04

### Added

- `DISMISSED` job status with `POST /jobs/{id}/dismiss` and bulk `POST /jobs/dismiss`:
  close a `FAILED` or `NEEDS_ATTENTION` job a human judged not worth pursuing. The
  error and files stay; the follow submission is marked ignored; the job leaves the
  health poll and the `needs_attention` count.
- `attention_cause` and `dismissed_at` on the job view, so clients can offer the
  action that resolves a flagged job (Redo for a vanished torrent, Retry otherwise).

### Changed

- `POST /jobs/{id}/redo` also accepts a `NEEDS_ATTENTION` job that placed nothing.
- `POST /jobs/{id}/retry` returns `409 JOB_NOT_RETRYABLE` for a `DELETED` or
  `DISMISSED` job.

## [1.4.1] - 2026-10-03

### Fixed

- Re-downloading a title whose earlier job is `DELETED` no longer fails on
  the unique `torrent_hash`: deletion moves the hash into a new
  `deleted_hash` column (existing deleted rows are migrated at startup), so
  the new job is stamped and a late completion webhook is treated as an
  orphan rather than advancing the deleted job. When a live job already owns
  the hash, the new job is marked `FAILED` with the owner's id instead of a
  500 (MickMarch/medialab#119).

## [1.4.0] - 2026-10-03

### Added

- `GET /health` carries `vpn_interface_bound`, torrent-downloader's VPN
  assertion, so the web UI and the bot can warn before a download is
  confirmed. `false` whenever the downloader is unreachable. Enforcement is
  unchanged and stays in torrent-downloader (MickMarch/medialab#113).

### Changed

- `.env.example` points `TORRENT_DOWNLOADER_URL` at `http://gluetun:8001`:
  the downloader runs inside the gluetun VPN namespace in the compose
  layout (MickMarch/medialab#113).

### Deprecated

- `scripts/notify_complete.py`, the host-side completion relay. The compose
  layout uses a `curl` autorun command inside the qBittorrent container
  instead; the README documents both. The relay is removed one release
  after the containerized stack ships.

## [1.3.1] - 2026-10-02

### Fixed

- An orphan job (a completion webhook with no matching job) resolves its
  title and year from the release name instead of asking TMDB for id 0 and
  landing under an empty title (MickMarch/medialab#29).

## [1.3.0] - 2026-10-02

### Added

- The follow poll fetches a complete season as one season pack when nothing
  of it has been fetched yet, including the season the follow starts in; a
  missing pack parks the season as `pack_not_found`, posts a Discord notice,
  and waits for the user's choice through
  `POST /watchlist/show/{tmdb_id}/seasons/{season}/decision` (retry with a
  longer search, retry with fewer seeders, the standard pack again, or
  episode by episode). `GET /watchlist/show/{tmdb_id}/episodes` carries the
  per-season state as `seasons_follow`. Four new runtime settings:
  `follow_pack_minimum_seeders`, `follow_pack_timeout_seconds`,
  `follow_pack_retry_timeout_seconds`, `follow_pack_retry_minimum_seeders`
  (MickMarch/medialab#104).
- medialab-contracts pinned to v1.1.0 for the season follow models.

## [1.2.0] - 2026-10-02

### Added

- `POST /jobs/deletion-plan` and `POST /jobs/delete` take a list of job ids
  and return one plan or one result per id, so a client can confirm and
  delete many downloads at once; each job is handled exactly as the single
  delete is, and a refused or failed job never stops the rest
  (MickMarch/medialab#105).

## [1.1.0] - 2026-09-27

### Added

- The follow poll (MickMarch/medialab#24): `services/follow.py` ticks every
  `follow_poll_interval_seconds` over every unpaused followed show, computes
  the wanted episodes (on or after the start point, aired at least
  `follow_delay_hours` ago, not in the library, not queued, never submitted),
  asks torrent-downloader's pick route for each in air order with
  `follow_minimum_seeders`, and submits the candidate through the
  `POST /download` path, at most `follow_max_submissions_per_tick` per show
  per tick. A downloader error stops that show for the tick; one show
  raising never stops the sweep; `last_checked_at` and `last_submitted` are
  stamped.
- `TorrentDownloaderClient.pick_torrent`: `GET /search/torrents/pick`,
  `None` on `NO_CANDIDATE`.
- Runtime settings `follow_poll_interval_seconds`,
  `follow_max_submissions_per_tick`, `follow_delay_hours` and
  `follow_minimum_seeders`, applied at the next follow tick.
- `DISCORD_NOTIFY_WEBHOOK_URL` (optional): each follow submission posts
  `Following <title>: submitted S02E05 (<release name>)` to the channel
  webhook; a failed notice is logged, never raised.
- Watchlist routes: `GET /watchlist/show/{tmdb_id}/episodes` (the show view
  with `submitted` and `wanted` per episode; `404` unless followed),
  `DELETE /watchlist/show/{tmdb_id}/episodes/{season}/{episode}/submission`
  (Retry, `204`), and `POST /watchlist/show/{tmdb_id}/follow/check` (runs one
  check now and returns `{"submitted": [...]}`).

## [1.0.0] - 2026-09-27

### Added

- Follow routes for the watchlist (MickMarch/medialab#24, storage and routes
  only; the follow poll and auto-submit come separately):
  `PUT /watchlist/show/{tmdb_id}/follow` with a `FollowRequest` body turns a
  saved show into a follow (`404` `WATCHLIST_ITEM_NOT_FOUND` when the show is
  not saved, `422` for a movie), `DELETE .../follow` returns it to saved,
  `POST .../follow/pause` and `/resume` flip `paused`. `GET /watchlist` takes
  `kind=saved|following`; a following item carries `follow` (start,
  resolution, paused, followed_at, last_checked_at, last_submitted).
- `watchlist_item` gains `kind` and the follow columns; a new
  `follow_submission` table records what a follow has submitted per episode.
  `DELETE /jobs/{id}` marks the job's submission `ignored`; a redo repoints it
  at the replacement job.
- Discover, TMDB search and the show header carry `watchlist_kind` beside
  `on_watchlist`.

### Changed

- **Breaking:** the wishlist is the watchlist. `/wishlist` routes are
  `/watchlist` with the same verbs; `on_wishlist` is `on_watchlist`. The
  `wishlist_item` table is renamed `watchlist_item` at startup with rows kept.
- A job reaching `DONE` removes only a saved title; a followed show stays.
- medialab-contracts pinned at v1.0.0.

## [0.20.0] - 2026-09-27

### Added

- `GET /search/tmdb/{media_type}/{tmdb_id}/videos?season=` proxies the
  downloader's trailers and teasers.

### Changed

- medialab-contracts pinned at v0.12.0.

## [0.19.0] - 2026-09-27

### Added

- `POST /jobs/{id}/redo` replaces a `DONE` job with a newly picked torrent in
  one action: body `DownloadRequest`; `409` `JOB_NOT_DONE` unless the job is
  `DONE`, `409` when its deletion plan is refused, `422` when `media_type` or
  `tmdb_id` differ from the job's. The replacement job is created first with
  `redo_of` set and the old job's `season` and `episode`, then the old job is
  deleted through the existing deletion service (`DELETED`), then the download
  is submitted as `POST /download` would. Returns `202` `DownloadResponse`
  with the new job. A failed deletion returns `502` `REDO_DELETION_FAILED`
  with the old job untouched and the replacement kept, so the next redo reuses
  it instead of creating another.
- Job views carry `redo_of` (stored) and `redone_by` (the newest job replacing
  this one, computed on read from one query per listing). The `pipeline_job`
  table gains a nullable `redo_of` column, added to an existing database at
  startup.

### Changed

- The submit path behind `POST /download` (create the row, resolve the title
  best effort, forward the download, stamp the hash) moved to
  `services/download.py` so redo and download share it.

## [0.18.0] - 2026-09-27

### Added

- `GET /shows/{tmdb_id}` returns a `ShowBrowseResponse`: the show's title,
  year, poster and overview from TMDB detail, its seasons and every episode
  (from torrent-downloader's episode listing) flagged `aired` (air date on or
  before today, UTC), `in_library` (best effort: a medialab-jellyfin lookup
  failure leaves it false) and `queued_job_id` (the newest non-terminal job
  whose scope covers the episode; a whole-series job covers every episode, a
  season job its season). Series-level `on_wishlist` and `in_library` as on
  discover. `503` `TMDB_UNAVAILABLE` relayed from the downloader.
- `POST /download` accepts optional `season` and `episode`, the scope the
  torrent was searched with; both are stored on the job and returned on every
  job view. Existing callers without them keep working. The `pipeline_job`
  table gains nullable `season` and `episode` columns, added to an existing
  database at startup.

### Changed

- medialab-contracts dependency bumped to v0.11.0 (`Episode`, `Season`,
  `EpisodeKey`, `EpisodeState`, `SeriesEpisodesResponse`,
  `LibraryEpisodesResponse`, `ShowBrowseResponse`).

## [0.17.0] - 2026-09-27

### Added

- `GET /jobs` and `GET /jobs/{id}` attach live `progress` (`JobProgress`:
  progress, download speed, ETA, qBittorrent state) to jobs in
  `DOWNLOAD_SUBMITTED` or `DOWNLOADING` with a torrent hash, from one
  transfers read per request and only when such a job is listed. qBittorrent's
  unknown ETA becomes `null`. A failed transfers read returns the jobs without
  progress. The same read moves a `DOWNLOAD_SUBMITTED` job to `DOWNLOADING`
  when qBittorrent is actively fetching it, using the health poll's rule.
- `GET /search/tmdb` results carry `on_wishlist` and `in_library` (best
  effort: a library lookup failure leaves it false), with one library lookup
  per media type present. TMDB `tv` results match `show` wishlist and library
  entries and keep their own `media_type` on the wire.

### Changed

- medialab-contracts dependency bumped to v0.10.0 (`JobProgress`,
  `ETA_UNKNOWN_SECONDS`).

## [0.16.1] - 2026-09-27

### Fixed

- Jobs now move from `DOWNLOAD_SUBMITTED` to `DOWNLOADING` when the health
  poll sees qBittorrent actively fetching the torrent.

## [0.16.0] - 2026-09-27

### Added

- `GET /discover/{movie|show}?genre=&page=` proxies torrent-downloader's
  trending and popular-by-genre titles, setting `on_wishlist` from the
  wishlist and `in_library` from medialab-jellyfin (best effort: a library
  lookup failure leaves it false). `GET /discover/{movie|show}/genres`
  proxies the genre list. A TMDB outage returns `503` `TMDB_UNAVAILABLE`.
- Shared wishlist in the SQLite file (`wishlist_item`, created at startup):
  `GET /wishlist?media_type=` newest first with `in_library`, idempotent
  `PUT /wishlist/{media_type}/{tmdb_id}` (`200` with the item; a repeat keeps
  the original `added_at`) and `DELETE /wishlist/{media_type}/{tmdb_id}`
  (`204` even when absent).
- A job reaching `DONE` removes its title from the wishlist; orphan jobs
  (no TMDB id) leave it untouched.

### Changed

- `medialab-contracts` pinned to v0.9.0 for the discover and wishlist models.

## [0.15.0] - 2026-09-26

### Added

- Runtime settings: `GET /settings` aggregates every service, `PUT` and
  `DELETE /settings/{service}/{key}` change one; the orchestrator's own
  health-poll budgets and interval persist in `SETTINGS_PATH` on the data
  volume.

### Changed

- The health poll reads its interval and budgets from config on every tick,
  so a settings change applies without a restart; interval `0` pauses the
  poll instead of disabling it at startup.

## [0.14.0] - 2026-09-26

### Added

- `POST /download` accepts `release_name` (the picked torrent's name) so a job
  is identifiable while it downloads; completion still overwrites it.

## [0.13.0] - 2026-09-26

### Added

- `GET /search/torrents` forwards `alt_query` to torrent-downloader.

## [0.12.0] - 2026-09-26

### Added

- `DELETE /search/cache` proxies torrent-downloader's cache clear so a client
  can drop stale search result sets.

## [0.11.1] - 2026-09-26

### Fixed

- `GET /storage` measures the media mount itself instead of proxying to
  torrent-downloader, which required a `path` it was never given (422 -> 502).

## [0.11.0] - 2026-09-26

### Changed

- RENAME reads the download from the staging directory
  (`<media>/_incoming/<Movies|Shows>`, contracts `STAGING_SUBDIR`) and places it
  into the library root; a download still sitting in the library root (from
  before staging) is found there for one release. The deletion plan names the
  staging folder.

### Fixed

- A legacy `source_path` holding a host root path (jobs from before the
  content_path fix) is ignored instead of being joined onto the media root in
  RENAME and in the deletion plan.

## [0.10.0] - 2026-09-26

### Fixed

- RENAME no longer reports DONE when a locked source file stayed behind
  after its copy landed (a Windows file lock right after completion left the
  film twice, once under the torrent name). A same-size leftover is removed,
  a partial destination is redone, and any video still in the download folder
  fails the job with `RENAME_INCOMPLETE` so the health poll retries it.

### Added

- `GET /jobs/{id}/deletion-plan` and `DELETE /jobs/{id}`: undo a download at
  any stage (torrent and its data via the downloader, the download folder,
  exactly the files RENAME placed, a Jellyfin `Deleted` notice); the job is
  kept as `DELETED`. RENAME records `placed_paths`; jobs that predate it are
  refused for shows (folder named) and fall back to the movie folder for
  movies. `deleted_at` column.

## [0.9.0] - 2026-09-25

### Fixed

- RENAME renames from qBittorrent's real on-disk root (`content_path`, via
  the relay's new `%F` argument or the transfer list at STOP_SEEDING) instead
  of the display name, which differs from the folder for most releases. A
  missing download folder now fails the job with `SOURCE_NOT_FOUND` instead of
  reporting DONE having moved nothing; a retry after a completed move still
  passes. `last_error` is cleared when a job reaches DONE. RESOLVE_META no
  longer calls the downloader's per-hash info endpoint.

## [0.8.1] - 2026-09-25

### Fixed

- RESOLVE_META no longer fails when torrent-downloader has no cached entry
  for the hash (its cache is wiped by an image rebuild); the job's own
  `media_type` and `tmdb_id` are what the pipeline needs, `source_path` is
  left empty. Seen on the first health-poll tick: five recovered jobs 404'd.

## [0.8.0] - 2026-09-25

### Added

- Health poll (`HEALTH_POLL_INTERVAL_SECONDS`, default 300): resumes errored
  downloads up to `AUTO_RESUME_MAX` times, runs the pipeline for completions
  the webhook missed, retries `FAILED` jobs up to `AUTO_RETRY_MAX` attempts,
  and parks anything past its budget in the new `NEEDS_ATTENTION` status with
  the reason in `last_error`. `POST /jobs/{id}/retry` accepts that status and
  resets both budgets. `GET /health` reports `needs_attention`.
- Job columns `remediations` and `seeding_removed_at`, added to an existing
  database at startup.

### Changed

- STOP_SEEDING removes the job's torrent from qBittorrent (files kept) via
  `DELETE /transfers/{hash}` instead of pausing every seeding torrent, so a
  finished download never errors in qBittorrent after RENAME empties its
  folder. Requires torrent-downloader with the per-hash endpoints.

## [0.7.0] - 2026-09-25

### Changed

- RENAME places every download to Jellyfin's documented layout: movies as
  `Title (Year)/Title (Year).ext` with other videos under `extras/`; shows as
  `Title (Year)/Season NN/Title SNNEMM.ext` per episode file, `Season 00` for
  specials, `SNNEMM-EMM` for multi-episode files, nested multi-season packs
  placed by each file's own season. Subtitles follow their video. Non-media
  files stay behind; the download folder is removed once it holds no video.
  `dest_path` is now the folder Jellyfin scans (series or movie folder).
- `SEASON_UNPARSEABLE` is replaced by `EPISODE_UNPARSEABLE`; any video file
  without a parseable season and episode fails the job before anything moves.

## [0.6.0] - 2026-09-24

### Added

- `POST /api/v1/transfers/stop-seeding`: pauses every seeding torrent via
  torrent-downloader, returns its `{status, message}` with 202. No job involved.

## [0.5.0] - 2026-09-21

### Changed

- Imports `API_PREFIX`, `API_KEY_HEADER`, `HEALTH_PATH` and `MEDIA_TYPE_SUBDIRS`
  from medialab-contracts v0.4.0; the per-client `_PREFIX` and the worker's
  media subdir map are gone. `scripts/notify_complete.py` keeps its literals
  by design (stdlib-only). Wire values unchanged.

### Changed

- CI calls the workspace's shared reusable workflow (`MickMarch/medialab`
  `python-ci.yml`) instead of carrying its own copy of the quality gate.
- Releases publish automatically from the CHANGELOG section matching the
  pushed tag (shared `release.yml`).
- Dependabot updates arrive grouped, one PR per ecosystem.

### Fixed

- `.env.example` pointed `MEDIALAB_JELLYFIN_URL` at port 8000; medialab-jellyfin
  listens on 8001. A fresh copy of the template now works.

## [0.4.2] - 2026-07-20

### Fixed

- Removed the per-download REGISTER pipeline step (and `JobStatus.REGISTER`).
  The Jellyfin library root is registered once at setup, not per download;
  adding a sub-path of an already-registered root makes Jellyfin return 404, so
  every real download failed at REGISTER. The pipeline now goes RENAME -> SCAN
  directly - Jellyfin recursively scans the already-covered path. Found by the
  first real end-to-end run (a completed movie failed `REGISTER: medialab-jellyfin
  returned 500/404`). `register_path` stays available for one-time setup use.

## [0.4.1] - 2026-07-20

### Changed

- The qBittorrent completion relay (`scripts/notify_complete.py`) is now
  standalone and standard-library-only (`urllib` instead of `httpx`, no package
  imports). It can be dropped in as a single file and run by qBittorrent's
  completion command on the host - no install, no venv - and runs unchanged
  inside the qBittorrent container later. Added a test suite covering arg
  handling, the keyed POST, and error paths.

### Docs

- README: how to wire qBittorrent's "Run external program on torrent
  completion" to the relay (the step that makes the post-download pipeline
  actually run), plus a Windows Defender write-lock note.

## [0.4.0] - 2026-07-20

### Changed

- **Jobs are now keyed by a surrogate `id` (uuid), not the torrent hash.** The
  `pipeline_job` primary key is a generated uuid; `torrent_hash` becomes a
  nullable, backfilled column. This decouples job identity from how the torrent
  was sourced, so a `.torrent`-URL download (whose info-hash is not known up
  front) creates a job the same way a magnet does. The hash is stamped from the
  downloader's response (or by the completion webhook).
- `POST /download` body field `magnet_uri` renamed to `source_url` (a magnet or
  an http `.torrent` URL), forwarded to torrent-downloader. The gateway no
  longer parses the hash itself - the downloader resolves it and returns
  `torrent_hash`, which the gateway stamps onto the job.
- `GET /jobs/{id}` and `POST /jobs/{id}/retry` are addressed by the surrogate
  `job_id`, not the hash. The completion webhook still matches by hash
  internally. Retry on a job with no stamped hash yet returns 409.
- `JobView.id` is now a string (uuid); `JobView.torrent_hash` is nullable.

### Migration

- The `pipeline_job` schema changed (uuid PK, nullable hash). Pre-1.0 homelab
  service: an existing `orchestrator.db` is not migrated - delete it and let the
  service recreate the table. In-flight jobs (if any) are lost; re-submit.

## [0.3.0] - 2026-07-02

### Added

- `GET /search/torrents` now forwards TV season/episode targeting to
  torrent-downloader. `media_type` is a required query param; shows accept
  optional `season`/`episode`. The gateway validates the combination via
  `TorrentSearchScope` (422 on movie+season or an orphan episode) before
  proxying. Search-steering only - no job-table change.

### Changed

- `medialab-contracts` pin bumped to v0.3.0 (`TorrentSearchScope`).

## [0.2.0] - 2026-06-29

### Changed

- `POST /download` now resolves the canonical `Title (Year)` from TMDB at submit
  time (the `tmdb_id` is already known), storing `resolved_title`/`resolved_year`
  on the job immediately so `GET /jobs` shows the title from the moment of
  download instead of only the hash. Best-effort: a metadata-lookup failure is
  logged and the download still proceeds (RESOLVE_META backfills later).
- Title/year extraction moved to a shared `services/metadata.py`
  (`extract_title_year` / `resolve_title_year`), used by both the submit path
  and the worker's RESOLVE_META step.

### Fixed

- Title/year extraction read the TMDB fields off the wrong dict level: the
  torrent-downloader detail response wraps the body under `data`, but the worker
  read the top level, so `resolved_title` would have come back empty even after
  the post-download pipeline ran. The shared helper now unwraps `data` and
  degrades to `("", 0)` on a missing/short body.

## [0.1.0] - 2026-06-26

### Added

- Front-door orchestrating gateway scaffold with full engineering standards
  from the first commit (ruff, mypy, pre-commit, CI lint/typecheck/test/audit,
  dependabot), consuming shared models from `medialab-contracts` v0.2.0.
- SQLite `pipeline_job` store (`store/jobs.py`): nine-state `JobStatus` lifecycle,
  `PipelineJob` model, `JobStore` with create/lookup/list/update, lowercase-hash
  normalisation, an update-column whitelist, and restart-resume persistence.
- Async downstream clients (`clients/`): a `DownstreamClient` base mapping any
  transport/HTTP failure to a single `DOWNSTREAM_UNAVAILABLE` error plus a
  reachability probe, and concrete `TorrentDownloaderClient` / `JellyfinClient`.
- Pipeline worker (`services/worker.py`): a forward-retry saga advancing a job
  one idempotent step at a time (stop-seed, resolve-meta, rename, register,
  scan), persisting after each transition and capturing failures as `FAILED`.
- TV-folder rename (`services/rename.py`): PTN season-number parsing only,
  TMDB-sourced `Title (Year)/Season NN/` destination, idempotent move, and a
  clear failure on unparseable/multi-season release names.
- Bot-facing gateway surface: stateless search proxies, `POST /download`
  (creates a job), `GET /transfers` (read-through merge with job rows),
  `GET /jobs` + `GET /jobs/{hash}` + `POST /jobs/{hash}/retry`, `GET /storage`,
  and a public `GET /health` aggregating downstream reachability.
- `POST /webhooks/torrent-complete` entry point (keyed) that records the release
  name, advances the matching job off the request thread, and tracks orphan
  completions.
- `scripts/notify_complete.py`: a dumb qBittorrent completion relay turning the
  hook's `%I`/`%N` args into one webhook POST.
