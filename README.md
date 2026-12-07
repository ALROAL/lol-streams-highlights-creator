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
   fine-tunes it (stream delay).

Accounts are **candidates** until their games line up with the streamer's recordings, then
they become **confirmed**.

## Status

| Phase | What | State |
|---|---|---|
| 0 | Project setup, Docker, Postgres | done |
| 1 | Riot data: accounts, matches, highlight moments | done |
| 2 | Twitch recordings, alignment, section downloads | in progress: broadcasts and clock check done |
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
```

Riot development keys expire every 24 hours: paste the new one into `.env`.

## Commands

| Command | What it does |
|---|---|
| `highlights streamer add LOGIN` | Track a Twitch streamer |
| `highlights account lookup "Name#TAG"` | Look up a Riot ID without saving anything |
| `highlights account add LOGIN "Name#TAG"` | Link a Riot account to a streamer (as a candidate by default) |
| `highlights account status "Name#TAG" confirmed` | Confirm or reject an account |
| `highlights account list` | List streamers and their accounts |
| `highlights seed FILE` | Add the streamers and accounts listed in a TOML file |
| `highlights sync` | Fetch recent ranked games and their highlight moments, find them in the streamers' broadcasts and check the position with the in-game clock |
| `highlights games` | List the stored games: score, highlights, position in the broadcast |
| `highlights vods` | List the stored broadcasts and how many games each one shows |

## Development

`src/` is mounted into the container, so code changes apply without rebuilding. Rebuild
(`docker compose build app`) after changing dependencies.

```bash
docker compose run --rm app ruff check .
docker compose run --rm app ruff format src
```
