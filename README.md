# League of Legends stream highlights creator — v2

Finds League of Legends games in Twitch streams and turns them into highlight videos for YouTube.

This is a rewrite of the 2022 version, which no longer runs. The old code is kept in
[`legacy/`](legacy/) for reference while its logic is ported.

## How v2 finds games

Instead of scanning every frame for the scoreboard, v2 lines up timestamps:

1. Each streamer has one or more Riot accounts, in any region.
2. Riot's match history gives the real start and end time of every game.
3. Twitch's API gives the real start time of every stream recording.
4. The difference says where each game sits in the recording. A read of the in-game clock
   fine-tunes it (stream delay, usually 3-5 s).

Accounts are **candidates** until their games line up with the streamer's recordings, then
they become **confirmed** automatically (3 games that match the in-game clock).

Games worth a video are then downloaded: only the game's part of the recording, fetched
straight from Twitch's HLS playlist, several segments at a time (about 40× real time, so
a 30-minute game takes under a minute and ~1.5-2 GB at 1080p60). Positions everywhere are
counted along that playlist, the same way Twitch's player counts them.

### Finding accounts we don't know about

`highlights discover` reads the in-game clock every 3 minutes in the parts of each
recording that no known game explains. A game found there is first compared with the
known accounts' games of every queue (normals, ARAM, ...). If none matches, it is listed
by `highlights unknown` with a Twitch link and screenshots (loading screen with all
players' names, and two in-game frames where the streamer's name shows above their
champion and in the chat log). With the name:

```bash
highlights account guess loltyler1 "Name" --unknown 7          # tries common tags
highlights account guess loltyler1 "Name" --tag ABC --unknown 7  # a tag looked up on op.gg
```

If that account played the game, it is added as a candidate and confirmed automatically
once its games match the clock. Streamers who use streamer mode hide all names, so their
accounts have to come from elsewhere (e.g. lolpros.gg).

### Making the videos

`highlights render` turns each downloaded game into a video:

1. The game's moments (kills, deaths, assists, multi-kills, objectives, towers, the start
   and the end) become clips; moments close together share one clip.
2. Each clip is placed through the position of in-game 0:00 read in the downloaded file,
   and checked again against the in-game clock where it starts, in case the broadcast
   skipped or the game paused. Its edges then move to the quietest moment within 2.5 s,
   so cuts don't land mid-word.
3. The video opens with the game's best play: the biggest multi-kill, ace, fight or Baron
   from minute 16 on (a triple kill or more counts at any time; the end of the game never
   does, so the result stays a surprise). If nothing qualifies, it opens with the title
   card. The 4-second title card follows: streamer, champion and lane opponent, keystone
   and rune trees, summoner spells, date and patch, with the game's sound going on
   underneath.
4. After the last clip comes a 9-second end card: result, K/D/A, CS, damage, gold, kill
   share and the final build, with room on the right for YouTube's end screen (a video
   and the subscribe button; YouTube's API can't add those, so they're set in YouTube
   Studio, where "Import from video" copies them from an earlier video). The streamer's
   sound fades out over its first 3 seconds.
5. Everything is joined with 0.5 s crossfades in a single ffmpeg run (1080p60, x264).
6. Title, description (with YouTube chapters for every clip, runes, spells, build and a
   link to the game in the Twitch recording) and a thumbnail are made from the match
   data. The thumbnail shows the streamer's name, the champion's splash art, runes,
   summoner spells, lane and lane opponent, final build, KDA and result.

The cards are drawn frame by frame in the channel's look (Arcane's Shimmer with a
cyberpunk HUD) with the fonts in `assets/fonts/` (Chakra Petch and Share Tech Mono, both
under the SIL Open Font License). **Settings → Rendering** can switch back to
`assets/intro.mp4` and `assets/outro.mp4`, or to no intro and outro.

Icons and splash art come from Riot's Data Dragon and are cached in `data/ddragon/`.
`highlights thumbnail MATCH_ID` makes a thumbnail again without rendering the video.
`highlights render --match MATCH_ID --preview [--intro STYLE] [--outro STYLE]` renders a
game to `data/previews/` without touching its saved video, to try a look.
`highlights banner` makes the YouTube channel banner (2560x1440, in the cards' look) at
`data/brand/banner.jpg`.

### The admin panel

`docker compose up -d` starts Postgres, the panel (http://localhost:8000) and the worker.

| Page | What it's for |
|---|---|
| Dashboard | How many games are at each step, recent jobs, whether the worker runs and the Riot and Twitch keys work, disk space, what needs attention. Buttons for the main commands. |
| Jobs | Run any command (sync, discover, download, render, find an account, load the streamers file) or a pipeline of several steps; follow a job's progress and output live; stop it; run it again. |
| Videos | Review rendered videos: watch them (the chapters jump through the video), edit the title and description, make the thumbnail again, render again, approve or reject. Approved videos are the ones phase 5 will upload. |
| Games | Every game with its score, moments, clips, players and builds, where it sits in the broadcast and its download. Tick games in the list (or open one) and press **Make the video(s)** to download and render them, whatever their score. |
| Broadcasts | The streamers' recordings, with a timeline of the games in each. |
| Unknown games | Games seen on stream that no known account played, with screenshots: type the name seen on stream to find the account, or ignore it. |
| Streamers | Add streamers and Riot accounts (looked up through Riot), confirm or reject accounts, keep notes. |
| Settings | Every setting, grouped, with help. Values saved here override `.env` (and are checked before they're saved); secrets are never shown. Includes the schedule. |
| Database | Browse and filter every table, open a row in full, and run read-only SQL. |
| YouTube | A placeholder until phase 5 (upload, scheduling, analytics). |

Commands run in the **worker** container, not in the panel: the panel adds a row to the
`jobs` table and the worker runs it as `highlights <command>`, saving the output and the
progress. One job per lane runs at a time (Riot: sync, discover and accounts; downloads;
renders), so a render and a sync can run side by side. A pipeline's steps wait for each
other. Stopping a job sends it SIGTERM: half-written files are removed.

With **Settings → Automation → Run every N hours** set, the worker queues the pipeline
(sync, download and render by default) on its own.

Settings come from, in order: the defaults in `src/highlights/config.py`, `.env`, then
the panel. The database address, folders and `ADMIN_PASSWORD` can only be set in `.env`.
The panel listens on 127.0.0.1 only; set `ADMIN_PASSWORD` to make it ask for a password
too.

## Status

| Phase | What | State |
|---|---|---|
| 0 | Project setup, Docker, Postgres | done |
| 1 | Riot data: accounts, matches, highlight moments | done |
| 2 | Twitch recordings, alignment, game downloads, account discovery | done |
| 3 | Rendering with ffmpeg, thumbnails | done |
| 4 | Admin panel (FastAPI + HTMX) and worker | done |
| 5 | YouTube upload, scheduling and analytics | |

## Quick start (Docker)

Needs Docker Desktop.

```bash
cp .env.example .env          # then put your Riot key and Twitch app credentials in .env
docker compose up -d          # database, panel and worker; the panel sets up the database
```

Then open http://localhost:8000: run **Load streamers file** and the pipeline from the
Jobs page, and review the videos as they come.

Everything can still be run from a terminal:

```bash
docker compose run --rm app highlights seed config/streamers.toml
docker compose run --rm app highlights sync --days 2
docker compose run --rm app highlights games
docker compose run --rm app highlights download --max 2
docker compose run --rm app highlights render
```

Riot development keys expire every 24 hours: paste the new one into Settings → Riot API
(or `.env`).

Downloaded games go to `data/raw/<streamer>/<match id>.mp4`, videos and thumbnails to
`data/videos/<streamer>/` and discovery screenshots to `data/discovery/<streamer>/` (the
`data/` folder is shared with the container). Downloads and renders stop when less than
`MIN_FREE_DISK_GB` (20 GB) would be left.

## Commands

| Command | What it does |
|---|---|
| `highlights streamer add LOGIN` | Track a Twitch streamer |
| `highlights account lookup "Name#TAG"` | Look up a Riot ID without saving anything |
| `highlights account add LOGIN "Name#TAG"` | Link a Riot account to a streamer (as a candidate by default) |
| `highlights account status "Name#TAG" confirmed` | Confirm or reject an account |
| `highlights account guess LOGIN "Name"` | Find an account from a name seen on stream (`--tag`, `--unknown ID`) |
| `highlights account list` | List streamers and their accounts |
| `highlights seed FILE` | Add the streamers and accounts listed in a TOML file |
| `highlights sync` | Fetch recent ranked games and their highlight moments, find them in the streamers' broadcasts and check the position with the in-game clock |
| `highlights download` | Download the games worth a video, newest first (`--max N`, `--streamer`, `--match ID`, `--dry-run`) |
| `highlights render` | Make highlight videos of the downloaded games (`--max N`, `--streamer`, `--match ID`, `--dry-run`) |
| `highlights thumbnail MATCH_ID` | Make a game's thumbnail again |
| `highlights videos` | List the rendered videos |
| `highlights discover` | Look for games on stream that no known account explains |
| `highlights unknown` | List those games with links and screenshots (`unknown ignore ID` hides one) |
| `highlights games` | List the stored games: score, highlights, position in the broadcast, download |
| `highlights vods` | List the stored broadcasts and how many games each one shows |
| `highlights web` | Run the admin panel (`--reload` for development) |
| `highlights worker` | Run the jobs queued in the panel and the schedule |

## Development

`src/` is mounted into the containers, so code changes apply without rebuilding: the panel
reloads on its own, the worker needs `docker compose restart worker` (the commands it runs
always use the current code). Rebuild (`docker compose build`) after changing dependencies.

```bash
docker compose run --rm app ruff check .
docker compose run --rm app ruff format src
```
