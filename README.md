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

## Status

| Phase | What | State |
|---|---|---|
| 0 | Project setup, Docker, Postgres | done |
| 1 | Riot data: accounts, matches, highlight moments | done |
| 2 | Twitch recordings, alignment, game downloads, account discovery | done |
| 3 | Rendering with ffmpeg, thumbnails | |
| 4 | Admin panel (FastAPI + HTMX) | |
| 5 | YouTube upload and scheduling | |

## Quick start (Docker)

Needs Docker Desktop.

```bash
cp .env.example .env          # then put your Riot key and Twitch app credentials in .env
docker compose up -d db
docker compose run --rm app highlights db upgrade
docker compose run --rm app highlights seed config/streamers.toml
docker compose run --rm app highlights sync --days 2
docker compose run --rm app highlights games
docker compose run --rm app highlights download --max 2
```

Riot development keys expire every 24 hours: paste the new one into `.env`.

Downloaded games go to `data/raw/<streamer>/<match id>.mp4` and discovery screenshots to
`data/discovery/<streamer>/` (the `data/` folder is shared with the container). Downloads
stop when less than `MIN_FREE_DISK_GB` (20 GB) would be left.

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
| `highlights discover` | Look for games on stream that no known account explains |
| `highlights unknown` | List those games with links and screenshots (`unknown ignore ID` hides one) |
| `highlights games` | List the stored games: score, highlights, position in the broadcast, download |
| `highlights vods` | List the stored broadcasts and how many games each one shows |

## Development

`src/` is mounted into the container, so code changes apply without rebuilding. Rebuild
(`docker compose build app`) after changing dependencies.

```bash
docker compose run --rm app ruff check .
docker compose run --rm app ruff format src
```
