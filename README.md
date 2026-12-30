<p align="center">
  <img src="docs/logo.png" width="180" alt="Spudnik logo: a potato satellite with antennae and a film-strip visor">
</p>

<h1 align="center">Spudnik</h1>

<p align="center">
  <b>Renames your movie downloads and moves them where they belong.</b><br>
  A small, careful, CouchPotato-style renamer with a web UI.
</p>

<p align="center">
  <a href="https://github.com/pugsley21/spudnik/actions/workflows/docker.yml"><img alt="Build" src="https://github.com/pugsley21/spudnik/actions/workflows/docker.yml/badge.svg"></a>
  <a href="https://github.com/pugsley21/spudnik/pkgs/container/spudnik"><img alt="Image" src="https://img.shields.io/badge/ghcr.io-pugsley21%2Fspudnik-2f6feb?logo=docker&logoColor=white"></a>
  <a href="LICENSE"><img alt="MIT licence" src="https://img.shields.io/badge/licence-MIT-3fb950"></a>
</p>

<p align="center">
  <img src="docs/screenshot-main.png" width="880" alt="Spudnik main page: a release that needs a decision, with three TMDb candidates to choose from">
</p>

Spudnik watches a folder of finished downloads, works out which movie each one is, renames
the folder and files to a clean `Title (Year)` and moves them to a "ready" folder for your
media server or Radarr to pick up. Every move is logged, so you can check it never renamed
anything stupidly. Anything it is not sure about is left alone and listed for you to settle
with one click.

It does one job. No wanted lists, no indexers, no downloading, no library management.

## Features

- **Careful matching.** IMDb IDs in the name or an `.nfo` are used first. Otherwise the
  name and year are matched against [TMDB](https://www.themoviedb.org/), and only an exact
  title match with a single movie for that year is accepted automatically.
- **Nothing guessed.** Anything ambiguous goes to "Needs your attention" with the TMDB
  candidates, posters and the reason. Pick one, search again, retry or ignore.
- **Subtitles kept and renamed**, including `Subs/` folders, language codes and
  forced/SDH tags: `Subs/2_English.srt` becomes `Movie (2020).en.srt`.
- **Junk cleared**: nfo, images, samples, `.par2`, `.nzb`, checksums, `Thumbs.db` and the like.
  A folder with anything unrecognised (for example `.rar` files from a failed unpack) is
  kept, and the History says why.
- **Dry run by default.** See exactly what it would do before it touches anything. Your
  dry-run decisions, including manual picks, are carried out as-is when you go live.
- **Instant moves** when both folders are on one filesystem (a plain rename), with a
  server-side copy or a checked copy otherwise. A failed move is rolled back.
- **Reason files**, like CouchPotato's `.ignore`: a `<name>.spudnik.ignore` next to anything
  it could not rename says why. Delete it to make Spudnik try again.
- **Everything set in the web UI**: folders (with a folder browser), timings, language,
  notifications. No restart needed.
- **Notifications** through [Apprise](https://github.com/caronc/apprise): Telegram,
  Discord, Pushover, email and 100+ more.
- **Searchable, paged History** of every move and how it was decided.

## Quick start

1. Get a free TMDB API key: https://www.themoviedb.org/settings/api
2. Save this as `compose.yaml`, changing the paths, user and timezone to suit:

   ```yaml
   services:
     spudnik:
       image: ghcr.io/pugsley21/spudnik:latest
       container_name: spudnik
       restart: unless-stopped
       user: "1000:1000"                      # a user that can read and write your media folders
       environment:
         - TZ=Etc/UTC                         # your timezone, e.g. Europe/London
         - INPUT_DIR=/media/downloads/movies  # where finished downloads land
         - OUTPUT_DIR=/media/movies_ready     # where renamed movies go
         - MEDIA_ROOT_HOST=/srv/media         # display only: what /media is on the host
       volumes:
         - ./config:/config
         - /srv/media:/media                  # one mount holding both folders = instant moves
       ports:
         - 5050:5050
   ```

3. `docker compose up -d`, open `http://<server>:5050`, click the cog and paste your TMDB key.
4. Spudnik starts in **dry run** (the orange tag in the header). After a scan or two, check
   the History. When it looks right, untick **Dry run** in Settings.

Images are published for `linux/amd64` and `linux/arm64`. Use `:latest`, or pin a version
such as `:1.0.0`.

> **There is no login.** Keep port 5050 on your LAN, or put it behind a reverse proxy that
> adds authentication.

## How it decides

1. **IMDb ID first.** An ID like `tt0133093` (or an IMDb link) in the folder name, an
   `.nfo` or a `.txt` is looked up on TMDB. That is an exact match, so it is used at once.
2. **Otherwise, by name and year.** The name is read with
   [guessit](https://github.com/guessit-io/guessit) and searched on TMDB. It is only
   accepted automatically when a TMDB title is the **same** as the name (ignoring case,
   punctuation, a leading The/A/An, and treating "Part One" as "Part 1"), and exactly
   **one** such movie has that year, or failing that, exactly one is within the year
   tolerance.
3. **Everything else waits for you**: no year, no exact title match, several movies with
   the same title and year, several main videos that are not numbered parts, or a target
   folder that already exists.

A download is left alone until nothing in it has changed for the settle time, so a file
that is still being unpacked or copied is never picked up.

## What it produces

```
Matrix.1999.1080p.BluRay.x264-GRP/            Matrix, The (1999)/
  matrix.1999.1080p.bluray.x264-grp.mkv   ->    Matrix, The (1999).mkv
  matrix.1999.1080p.bluray.x264-grp.srt   ->    Matrix, The (1999).srt
  Subs/3_English.srt                       ->    Matrix, The (1999).en.srt
  Subs/4_French.srt                        ->    Matrix, The (1999).fr.srt
  matrix.eng.forced.srt                    ->    Matrix, The (1999).en.forced.srt
  Sample/, *.nfo, *.jpg, *.par2, *.nzb     ->    deleted
```

- Numbered parts (cd1/cd2, part1/part2, disc1...) become `... - cd1.avi`, `... - cd2.avi`.
- VobSub `.idx` + `.sub` pairs stay together.
- Colons are removed, or replaced with ` -`. Characters Windows cannot store are removed.

<p align="center">
  <img src="docs/screenshot-history.png" width="880" alt="The History page listing renamed movies and how each was matched">
</p>

## Settings

Click the cog. Every option can be changed there and applies from the next scan. Values are
checked before saving: folders must exist, be writable and sit inside `MEDIA_ROOT`, and input
and output must be separate. Settings saved in the web UI are kept in `/config/settings.json`
and win over environment variables. **Reset to defaults** goes back to the environment
values, or the built-in defaults below.

<p align="center">
  <img src="docs/screenshot-settings.png" width="880" alt="The Settings window with folder browser, timings, language and notification options">
</p>

Each setting can also be given as an environment variable. None are required.

| Variable | Default | Meaning |
|---|---|---|
| `INPUT_DIR` | `/input` | Folder watched for finished downloads |
| `OUTPUT_DIR` | `/output` | Where renamed movies go |
| `MEDIA_ROOT` | `/media` | Folders chosen in the web UI must be inside this |
| `MEDIA_ROOT_HOST` | empty | Display only: the host path behind `MEDIA_ROOT` |
| `DRY_RUN` | `true` | Log what would happen, change nothing |
| `SCAN_MINUTES` | `10` | How often to look at the input folder |
| `SETTLE_MINUTES` | `10` | How long a download must be unchanged before it is processed |
| `MIN_VIDEO_MB` | `200` | Smaller videos are treated as samples |
| `YEAR_TOLERANCE` | `1` | Accept a year this far out when only one movie fits |
| `TMDB_LANGUAGE` | `en-US` | Language for titles |
| `COLON_REPLACEMENT` | `delete` | `delete` or `dash` |
| `DELETE_LEFTOVERS` | `true` | Delete junk left in the source folder after a move |
| `MARKER_FILES` | `true` | Write `.spudnik.ignore` reason files |
| `APPRISE_URLS` | empty | Notification targets, comma or space separated |
| `TMDB_API_KEY` | empty | Only if you would rather not enter it in the web UI |

The TMDB key can be a v3 API key or a v4 read access token. Entered in the web UI, it is
stored in `/config/tmdb_api_key`, readable only by the container user, and never shown back.

## Fast moves

If the input and output folders are on the **same filesystem inside the container**, every
move is a rename: instant, whatever the size. Two separate network mounts count as two
filesystems even when they are on the same disk on the server, so mount one share that holds
both folders. Otherwise Spudnik copies, using a server-side copy where the filesystem supports
it, checks the size, and only then deletes the original. The log says which it is doing.

## Build from source

```bash
git clone https://github.com/pugsley21/spudnik.git
cd spudnik
docker build -t spudnik:local .
```

Then use `image: spudnik:local` in your compose file. State (the review list and history) is
kept in `/config/spudnik.db`.

## Credits

Made by [pugsley21](https://github.com/pugsley21). Inspired by the renamer in
[CouchPotato](https://github.com/CouchPotato/CouchPotatoServer).
Name parsing by [guessit](https://github.com/guessit-io/guessit), notifications by
[Apprise](https://github.com/caronc/apprise).

This product uses the [TMDB](https://www.themoviedb.org/) API but is not endorsed or certified by TMDB.

## Licence

[MIT](LICENSE)
