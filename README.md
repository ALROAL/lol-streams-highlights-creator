# League of Legends stream highlights creator — v2

Finds League of Legends games in Twitch streams and turns them into highlight videos for YouTube.

This is a rewrite of the 2022 version, which no longer runs. The old code is kept in
[`legacy/`](legacy/) for reference while its logic is ported.

## How v2 finds games

Instead of scanning every frame for the scoreboard, v2 lines up timestamps:

1. Each streamer has one or more Riot accounts, in any region.
2. Riot's match history gives the real start and end time of every game.
3. Twitch's API (or Kick's, for streamers on Kick) gives the real start time of every
   stream recording.
4. The difference says where each game sits in the recording. A read of the in-game clock
   fine-tunes it (stream delay, usually 3-5 s).

Accounts are **candidates** until their games line up with the streamer's recordings, then
they become **confirmed** automatically (3 games that match the in-game clock).

The games picked for a video (see below) are then downloaded: only the game's part of the
recording, fetched straight from Twitch's HLS playlist, several segments at a time (about
40× real time, so a 30-minute game takes under a minute and ~1.5-2 GB at 1080p60).
Positions everywhere are counted along that playlist, the same way Twitch's player counts
them.

### Running on its own

Nothing needs doing by hand once it's set up. Every hour the worker runs **sync →
pick → shorts pick → download → render → shorts make → youtube upload → youtube stats →
cleanup** (Settings → Automation):

- **sync** finds the streamers' new games and where they are in the broadcasts.
- **pick** chooses which games become videos. There are more good games than publish
  times, and a video should still be recent when it goes public, so each publish time is
  filled as late as it can be: 1 to 2 hours before it (by the last run that leaves an hour
  to make the video), and the picked game keeps it. It picks among the games checked on
  stream and worth a video that ended at most 36 hours before the publish time (Settings →
  Choosing games); only when there's none, an older one, never older than 48 hours. Newest
  first, but it keeps a mix: a game counts as older by 6 hours for each video its streamer
  has had over their share of the last 7 days, and for each one they had in the last 24
  hours, and likewise for its role (mid 3, ADC 3, top 3, jungle 3, support 1 by default).
  A better game counts as newer, by up to half a day. The extra publish times are only
  filled with fresh games, when there are more of them than regular times in the next
  12 hours. A picked game that fails (its download or render fails 3 times, or it isn't
  made within a day) is given up and another one takes its time.
- **shorts pick** and **shorts make** do the same for the YouTube Shorts (see "Shorts").
- **download** and **render** only make the picked games. Videos are approved as soon as
  they're rendered (Settings → Automation → Review before upload brings back the review).
- **youtube upload** sends the videos and Shorts, scheduled for their publish time.
- **cleanup** deletes what isn't needed: a downloaded game once its video is uploaded, a
  video or Short once it's public on YouTube (thumbnails stay), and downloads, videos and
  Shorts that never made it to YouTube and previews 4 days after the game (Settings →
  Storage). The panel shows when a file was deleted.

`highlights pick --dry-run`, `highlights shorts pick --dry-run` and `highlights cleanup
--dry-run` show what they would do.

### Shorts

A Short is either one play or a whole-game recap, 1080x1920: the streamer's webcam on top, then the game's score
panel and what the streamer says as captions (the word being said lit up) on a blurred
band just tall enough for them, then the game following their champion (70% of the
screen's width, so the whole fight is in it), the game's HUD (abilities and all), and
the channel's picture and name on a band like the first, with the rest of the height.

- **Which plays:** a triple kill or more at any time, or a double kill in the first 9
  minutes, from any game of the last 48 hours checked on stream, not only the games that
  get a video. Plays in a game's last minute are left out (they'd show who won). For
  these, sync also fetches the timeline of every game with a multi-kill and checks it
  against the in-game clock.
- **Game recaps:** a game worth a video (Lowest score) can also get a 1 to 2.5 minute
  Short of the whole game: kills from the laning phase (the first 14 minutes, up to 60 s
  of it), then the mid and late game's fights, in game order, and always the end: the
  nexus falling and the 20 s before it, or the game's last fight if it's just before (40 s
  at most), then the victory or defeat banner. Only kills the streamer
  is in (their kills, assists and deaths) are on their screen; anyone's kills less than
  20 s apart make a fight. Each part shows the streamer's moments in it, from 8 s before
  to 4 s after (30 s at most), and the parts worth the most are kept: 3 points a kill, 1.5
  an assist, 0.5 a death, 0.75 for each kill of the fight. Parts where the streamer only
  dies are used only to reach a minute, and parts muted on Twitch are left out (no recap
  if the end is muted). **shorts make** downloads each part, checks its clock and
  joins them (hard cuts). A game can get both a recap and a best-play Short.
- **When:** each kind at its own times, between the videos' (Settings → Shorts, with the
  YouTube time zone and holidays):
  - best plays, 5 a day: weekdays 10:30, 13:30, 16:30, 19:30, 22:30; weekends 10:00,
    12:00, 15:30, 18:30, 21:30;
  - game recaps, 3 a day on weekdays (11:15, 14:15, 20:15) and 5 at weekends (10:45,
    13:30, 16:15, 19:30, 22:30).

  **shorts pick** fills each time 1 to 2 hours before it, as the videos are, from games
  that ended at most 36 hours before it (an older one only when there's none), newest
  first; a triple kill counts as 12 hours newer than a double, and a streamer who just
  had one waits. Recaps go to games without a long video first (one with a video counts
  as 12 hours older), and never before the game's video is public, so its description
  links to it. A game's recap and best play go public at least 12 hours apart.
- **Making one:** **shorts make** downloads the play's minute or the selected recap clips from
  the broadcast and checks its clock, finds the webcam, HUD and score panel on 24 frames
  taken across the game (a face detector, then the screen's still edges), follows the
  champion by its health bar, writes the captions with faster-whisper (run on this
  computer: the large-v3 turbo model, in the streamer's language, told the game's
  champions, the streamer's name and the game's terms, and hearing 4 s before the Short;
  the announcer's lines are left out, and so are the game's champions' voice lines, from
  the League of Legends Wiki's audio pages, the English one's and the Spanish one's, cached
  in `data/voicelines/`) and renders it to `data/shorts/<streamer>/`. A play Short shows from 12 s before
  the streak's first kill to 5 s after its last (20 to 45 s), then, like the videos'
  clips, starts up to 3 s earlier and goes on up to 12 s longer while the streamer is
  talking, so their reaction isn't cut off (60 s at most). A face the detector can't see (a
  cap over the eyes, like Rekkles's) is fine if the webcam is in a corner of the screen:
  it's found as the rectangle there that is partly moving (the streamer) and mostly still
  (the room). No webcam found: no Short, and another play takes its time.
- **Text:** "tyler1's triple kill on Draven #shorts". The description links the whole
  game's video when it's public by then, and the streamer's playlist. No result, no K/D/A.

The face detector (OpenCV's YuNet) and the speech model are downloaded to `data/models/`
the first time. The Shorts page of the panel shows the upcoming ones and plays them;
reject one there before it's uploaded, or make it again.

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
   A jungler's clips differ: a fight in the first 14 minutes (a gank) starts 28 s before
   its kill, to show the walk into the lane, and an objective they took with no fight of
   theirs within 30 s shows only the last 6 s before it and 4 s after.
2. Each clip is placed through the position of in-game 0:00 read in the downloaded file,
   and checked again against the in-game clock where it starts, in case the broadcast
   skipped or the game paused. Its edges then move to the quietest moment within 2.5 s,
   so cuts don't land mid-word, and if the streamer is talking there (a voice detector,
   Silero's, hears them over the game) the clip starts up to 3 s earlier, where they
   began, and goes on up to 10 s longer, until they pause, so a reaction isn't cut off
   (not the game's last clip: the end card has the streamer after the game).
3. The video opens with the game's best play: the biggest multi-kill, ace, fight or Baron
   from minute 16 on (a triple kill or more counts at any time; the end of the game never
   does, so the result stays a surprise). If nothing qualifies, it opens with the title
   card. The 4-second title card follows: streamer, champion and lane opponent, keystone
   and rune trees, summoner spells, date and patch, with the game's sound going on
   underneath.
4. After the last clip comes a 9-second end card: result, K/D/A, CS, damage, gold, kill
   share and the final build, with the champion on the right. The streamer's sound fades
   out over its first 3 seconds.
5. Everything is joined with 0.5 s crossfades in a single ffmpeg run (1080p60, x264).
6. Title, description (runes, spells, build and a link to the game in the Twitch
   recording; no timestamps, so YouTube doesn't make chapters) and a thumbnail are made
   from the match data. The thumbnail is in the title card's look, over the champion's
   splash art in its own colours: the channel, the streamer's name, the date and patch,
   champion, lane and lane opponent, keystone and rune trees, summoner spells and the
   final build. Nothing before the end card gives the result away: the thumbnail, title
   and description never show the K/D/A or who won. In the panel each clip is a chapter
   (the last one is "End of the game").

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
| Jobs | Run any command (sync, discover, pick, download, render, clean up, find an account, load the streamers file) or a pipeline of several steps; follow a job's progress and output live; stop it; run it again. |
| Shorts | The plays picked for the Shorts times and the Shorts made of them: watch them, see their publish time and captions, reject one before it's uploaded (or approve them, with the review turned on), make one again. |
| Videos | The rendered videos: watch them (the chapters jump through the video), edit the title and description, make the thumbnail again, render again, reject one before it's uploaded (or approve them, with the review turned on). An uploaded video's page shows its YouTube statistics and audience retention, with the chapters marked. |
| Games | Every game with its score, moments, clips, players and builds, where it sits in the broadcast, whether it was picked and its download. Tick games in the list (or open one) and press **Make the video(s)** to download and render them, whatever their score. |
| Broadcasts | The streamers' recordings, with a timeline of the games in each. |
| Unknown games | Games seen on stream that no known account played, with screenshots: type the name seen on stream to find the account, or ignore it. |
| Streamers | Add streamers and Riot accounts (looked up through Riot), confirm or reject accounts, keep notes. |
| Settings | Every setting, grouped, with help. Values saved here override `.env` (and are checked before they're saved); secrets are never shown. Includes the schedule and the game score's points (win, kill, assist, death, double to penta kill; saving them rescores every stored game). |
| Database | Browse and filter every table, open a row in full, and run read-only SQL. |
| YouTube | Connect the channel, follow the upload queue and the scheduled videos, and see how the videos and Shorts do: views per day, a table of every video (views, first 7 days, watch time, average view, thumbnail click rate, likes, subscribers) and comparisons by kind (video or Short), streamer, champion, role and length. |

Commands run in the **worker** container, not in the panel: the panel adds a row to the
`jobs` table and the worker runs it as `highlights <command>`, saving the output and the
progress. One job per lane runs at a time (Riot: sync, discover and accounts; downloads;
renders; YouTube uploads; YouTube statistics), so a render and a sync can run side by side. A pipeline's steps wait for each
other. Stopping a job sends it SIGTERM: half-written files are removed.

The worker also queues the pipeline on its own every **Settings → Automation → Every
(hours)** (see "Running on its own"; the YouTube steps once a channel is connected; 0
turns it off).

### YouTube

Set up once (the panel's YouTube page lists the same steps, with the exact redirect URI):

1. At console.cloud.google.com, make a project and turn on the **YouTube Data API v3**,
   **YouTube Analytics API** and **YouTube Reporting API**.
2. In Google Auth Platform, set an app name and your email (audience External), then
   **Publish app** (In production). Left in Testing, Google drops the access every 7 days.
   An app only you use needs no verification: Google warns that it's unverified when you
   connect (Advanced → continue).
3. Create an OAuth client of type **Web application** with the redirect URI
   `http://localhost:8000/youtube/callback` (the address you open the panel with: Google
   treats localhost and 127.0.0.1 as different addresses).
4. Put its id and secret in Settings → YouTube (or `YOUTUBE_CLIENT_ID` and
   `YOUTUBE_CLIENT_SECRET` in `.env`), then press **Connect a channel** on the YouTube page
   and pick the channel.

Then:

- **Uploads.** The upload step sends the approved videos (and approving one by hand
  queues it: Settings → YouTube → Upload on approval). By default a video goes up private
  and YouTube makes it public at the time its game was picked for, or else the next free
  publish time, one video each (UTC; all of it in Settings → YouTube):
  - weekdays: 09:00, 12:00, 15:00, 18:00 and 21:00, plus 09:45 and 18:45 while videos are
    waiting (when the next free one of the five is more than a day away);
  - weekends: 08:00, 09:00, 11:00, 13:00, 14:00, 17:00 and 20:00;
  - holidays and big gaming days (Dec 24, 25 and 31, Jan 1 and US Thanksgiving by default;
    add one-off days like a Worlds final): 08:00, 09:00, 12:00, 15:00, 17:00, 19:00 and
    21:00.

  The other choices are public right away, unlisted or private. Uploads are resumable: if a job stops, the next one
  carries on where it stopped. Each video gets its thumbnail (custom thumbnails need a
  verified channel: youtube.com/verify), tags and the Gaming category. It also goes in its
  streamer's playlist ("tyler1 Stream Highlights"), which is made when missing. After you
  edit the title or the description, or make the thumbnail again, the video's page can send
  them to YouTube. When the way descriptions are written changes, `youtube text` makes
  them all again (not those edited by hand) and updates the videos already on YouTube.
- **No chapters.** Descriptions have no timestamps, so YouTube makes no chapters from
  them. YouTube can also add automatic chapters on its own; the API can't turn that off,
  so untick it once in Studio → Settings → Upload defaults → Advanced settings → "Allow
  automatic chapters".
- **Statistics** (`youtube stats`, also a schedule step) come from three places:
  - the Data API: live views, likes and comments;
  - YouTube Analytics, 2-3 days behind: daily watch time, average view, subscribers gained
    and audience retention;
  - the Reporting API's daily reach reports: thumbnail impressions and click rate. The
    first run asks YouTube for them. They start a day or two later, with the 30 days
    before.
- **Quota.** Uploads have their own quota, 100 a day. Everything else shares 10,000 units a
  day: a thumbnail or a playlist item costs 50, and reading the statistics a few units.
  Both reset at midnight Pacific time.
- **No end screens or cards.** YouTube's API can't set them, so they would need YouTube
  Studio for every video; the videos don't use them. For a subscribe button on every video,
  set a watermark once: Studio → Customization → Branding → Video watermark.

The refresh token is kept in the database (`youtube_accounts`) and hidden on the panel's
Database pages. **Disconnect** withdraws it at Google too.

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
| 5 | YouTube upload, scheduling and analytics | done |
| 6 | YouTube Shorts of the best plays | done |

## Quick start (Docker)

Needs Docker Desktop.

```bash
cp .env.example .env          # then put your Riot key and Twitch app credentials in .env
docker compose up -d          # database, panel and worker; the panel sets up the database
```

Then open http://localhost:8000 and run **Load streamers file** from the Jobs page. From
then on the worker finds, picks, makes and uploads videos every hour (once a YouTube
channel is connected); the panel shows what it did.

Everything can still be run from a terminal:

```bash
docker compose run --rm app highlights seed config/streamers.toml
docker compose run --rm app highlights sync --days 2
docker compose run --rm app highlights games
docker compose run --rm app highlights download --max 2
docker compose run --rm app highlights render
```

Riot development keys expire every 24 hours: paste the new one into Settings → Riot API
(or `.env`). To run unattended, get a personal API key (developer.riotgames.com → Register
product → Personal API key), which doesn't expire.

Downloaded games go to `data/raw/<streamer>/<match id>.mp4`, videos and thumbnails to
`data/videos/<streamer>/` and discovery screenshots to `data/discovery/<streamer>/` (the
`data/` folder is shared with the container). The cleanup step deletes them when they
aren't needed any more (see "Running on its own"), and downloads and renders stop when
less than `MIN_FREE_DISK_GB` (20 GB) would be left.

## The Spanish channel (Shimmer Addict ESP)

A second instance runs next to the first, from the same code: its own database, files
(`data-es/`), panel (http://localhost:8001), streamers and connected channel. Everything
viewers see is in Spanish: titles, descriptions, tags, playlists, cards, thumbnails, Shorts
and their captions, and the names of champions, items, runes and spells (as in the Spanish
game client). Gaming terms stay as Spanish-speaking players say them (doble kill,
pentakill, build, highlights). The panel stays in English. The language and the channel's
name are the `CHANNEL_LANGUAGE` and `CHANNEL_NAME` settings (Settings → Channel, `.env`
only); see `src/highlights/i18n.py` for the text.

```bash
cp .env.es.example .env.es    # Spanish settings and publish times, on top of .env
docker compose -f docker-compose.yml -f docker-compose.es.yml up -d
docker compose -f docker-compose.yml -f docker-compose.es.yml run --rm app highlights seed config/streamers_es.toml
```

Every command works the same with both `-f` files. The Riot, Twitch and Google keys come
from `.env` and are shared: both instances use the same Riot rate limit (a 429 makes a
sync wait and retry, so it's only slower), and the same Google Cloud project's daily quota.
To connect the channel, add `http://localhost:8001/youtube/callback` to the OAuth client's
redirect URIs in Google Cloud, then connect from the YouTube page at
http://localhost:8001/youtube and choose Shimmer Addict ESP when Google asks which channel.

The publish times in `.env.es.example` suit Spain and Latin America (in UTC: times after
midnight are the evening before in America).

### Streamers on Kick

Some Spanish streamers stream on Kick, not Twitch (ElmiilloR and Sol1XD). In the streamers
file they have `streams_on = "kick"`, with their Kick channel as `twitch`; the panel's
Streamers page has the same choice. Kick broadcasts are read like Twitch's (they're HLS
playlists too, opened with yt-dlp), and video descriptions link to the streamer's Kick
channel. Kick's public API doesn't list past broadcasts, so sync uses the JSON Kick's own
website reads (`kick.com/api/v2/channels/<channel>/videos`): if Kick changes it, sync
reports an error for those streamers and carries on with the rest.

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
| `highlights pick` | Pick the games to make into videos for the publish times 1 to 2 hours ahead (`--dry-run`) |
| `highlights download` | Download the picked games, newest first (`--max N`, `--streamer`, `--dry-run`; `--match ID` downloads any game) |
| `highlights render` | Make highlight videos of the picked, downloaded games (`--max N`, `--streamer`, `--dry-run`; `--match ID` renders any downloaded game) |
| `highlights thumbnail MATCH_ID` | Make a game's thumbnail again |
| `highlights videos` | List the rendered videos |
| `highlights youtube status` | The connected channel and the uploads |
| `highlights youtube upload` | Upload the approved videos and Shorts not on YouTube yet (`--match ID`, `--max N`); an interrupted upload resumes |
| `highlights youtube text` | Make the titles and descriptions again (not those edited by hand) and update the videos on YouTube (`--match ID`, `--dry-run`) |
| `highlights youtube stats` | Read the channel's and the videos' statistics from YouTube (`--match ID`) |
| `highlights shorts pick` | Pick the plays to make into Shorts for the Shorts times 1 to 2 hours ahead (`--dry-run`) |
| `highlights shorts make` | Make the picked Shorts (`--max N`, `--dry-run`; `--id N` makes one again) |
| `highlights shorts list` | The Shorts picked lately: publish time, what became of them (`--days N`) |
| `highlights cleanup` | Delete the downloads, videos and Shorts that aren't needed any more (`--dry-run`) |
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
