"""What viewers see, in the channel's language (the channel_language setting): titles,
descriptions, tags, playlists, the cards, thumbnails, Shorts and the banner. The panel
and the logs stay in English.

Text is written in English and looked up here: `tr("FINAL BUILD")` is "BUILD FINAL" on a
Spanish channel. Text with blanks is a template: `tr("{streamer} on {platform}: {url}")`,
filled with .format() by the caller. Text missing from a language stays in English.

Gaming terms stay in English where Spanish-speaking players use them (user's choice): kill,
doble kill, pentakill, build, highlights, CS, KDA.
"""

from datetime import date

LANGUAGES = ["en", "es"]

# Data Dragon locale for champion, item, rune and summoner spell names: as in the game client.
DDRAGON_LOCALES = {"en": "en_US", "es": "es_ES"}

# YouTube's language codes for the videos' text and sound.
YOUTUBE_LANGUAGES = {"en": "en", "es": "es"}

MONTHS = {
    "en": (
        "January", "February", "March", "April", "May", "June",
        "July", "August", "September", "October", "November", "December",
    ),
    "es": (
        "enero", "febrero", "marzo", "abril", "mayo", "junio",
        "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre",
    ),
}  # fmt: skip
SHORT_MONTHS = {
    "en": ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"),
    "es": ("ENE", "FEB", "MAR", "ABR", "MAY", "JUN", "JUL", "AGO", "SEP", "OCT", "NOV", "DIC"),
}

ES = {
    # -- the channel ------------------------------------------------------------------
    "THE BEST FROM LEAGUE OF LEGENDS STREAMS": "LO MEJOR DE LOS STREAMS DE LEAGUE OF LEGENDS",
    "LIVE FROM THE STREAMS": "EN DIRECTO DESDE LOS STREAMS",
    "LEAGUE OF LEGENDS  //  STREAM HIGHLIGHTS": "LEAGUE OF LEGENDS  //  HIGHLIGHTS DE STREAMS",
    "MORE SHIMMER, EVERY GAME": "MÁS SHIMMER, CADA PARTIDA",
    # -- roles and queues -------------------------------------------------------------
    "JUNGLE": "JUNGLA",
    "normal draft": "normal (reclutamiento)",
    "ranked solo": "clasificatoria solo/dúo",
    "normal blind": "normal (a ciegas)",
    "ranked flex": "clasificatoria flexible",
    "swiftplay": "partida rápida",
    "quickplay": "partida rápida",
    # -- plays ------------------------------------------------------------------------
    "Double kill": "Doble kill",
    "Triple kill": "Triple kill",
    "Quadra kill": "Quadra kill",
    "Penta kill": "Pentakill",
    # -- title card and thumbnail -----------------------------------------------------
    "STREAM HIGHLIGHTS // {day}": "HIGHLIGHTS DEL STREAM // {day}",
    "SUMMONER SPELLS": "HECHIZOS DE INVOCADOR",
    "PATCH {patch}  //  {queue}  //  LIVE ON TWITCH": (
        "PARCHE {patch}  //  {queue}  //  EN DIRECTO EN TWITCH"
    ),
    "PATCH {patch}": "PARCHE {patch}",
    "RUNES": "RUNAS",
    "SPELLS": "HECHIZOS",
    "BUILD": "BUILD",
    # -- end card ---------------------------------------------------------------------
    "GAME OVER // {clock}": "FIN DE LA PARTIDA // {clock}",
    "VICTORY": "VICTORIA",
    "DEFEAT": "DERROTA",
    "DAMAGE": "DAÑO",
    "GOLD": "ORO",
    "KILL SHARE": "PART. EN KILLS",
    "VISION": "VISIÓN",
    "FINAL BUILD": "BUILD FINAL",
    " (PERFECT)": " (PERFECTO)",
    "THANKS FOR": "GRACIAS POR",
    "WATCHING": "VER",
    "LIKE  //  SUBSCRIBE": "LIKE  //  SUSCRÍBETE",
    # -- videos on YouTube ------------------------------------------------------------
    "{streamer} | {matchup} | Stream Highlights": "{streamer} | {matchup} | Highlights del stream",
    "{champion} {position} vs {enemy}": "{champion} {position} vs {enemy}",
    "{streamer} plays {champion} {position}{against} ({queue}, {day}).": (
        "{streamer} juega {champion} {position}{against} ({queue}, {day})."
    ),
    " against {enemy}": " contra {enemy}",
    "Runes: {runes}": "Runas: {runes}",
    "Summoner spells: {spells}": "Hechizos de invocador: {spells}",
    "Final build: {build}": "Build final: {build}",
    "Account: {account} ({region})": "Cuenta: {account} ({region})",
    "Patch {patch}": "Parche {patch}",
    "The game on stream: {url}": "La partida en el stream: {url}",
    "{streamer} on {platform}: {url}": "{streamer} en {platform}: {url}",
    "{streamer} Stream Highlights": "{streamer} Highlights del stream",
    "{streamer}'s League of Legends games, from the stream: the kills, the fights and the end "
    "of every game.": (
        "Las partidas de League of Legends de {streamer}, desde el stream: las kills, las "
        "peleas y el final de cada partida."
    ),
    # -- Shorts on YouTube ------------------------------------------------------------
    "{streamer}'s {play} on {champion} #shorts": "{Play} de {streamer} con {champion} #shorts",
    "{streamer}'s {champion} full game recap #shorts": (
        "{streamer} con {champion}: la partida entera en resumen #shorts"
    ),
    "{streamer}'s {play} on {champion} {position} ({queue}, {day}).": (
        "{Play} de {streamer} con {champion} {position} ({queue}, {day})."
    ),
    "{streamer}'s full game recap on {champion} {position} ({queue}, {day}).": (
        "Resumen de la partida entera de {streamer} con {champion} {position} ({queue}, {day})."
    ),
    "The whole game: {url}": "La partida completa: {url}",
    "More {streamer} highlights: {url}": "Más highlights de {streamer}: {url}",
    "game recap": "resumen de partida",
}

# Tags and hashtags: what people search for in the channel's language. {streamer},
# {champion}, {position}, {enemy} and {play} are filled in; empty ones are dropped.
VIDEO_TAGS = {
    "en": [
        "{streamer}",
        "{login}",
        "{streamer} highlights",
        "{champion}",
        "{champion} {position}",
        "{champion} vs {enemy}",
        "League of Legends",
        "LoL",
        "stream highlights",
        "League of Legends highlights",
        "{champion} gameplay",
    ],
    "es": [
        "{streamer}",
        "{login}",
        "{streamer} highlights",
        "{champion}",
        "{champion} {position}",
        "{champion} vs {enemy}",
        "League of Legends",
        "LoL",
        "LoL español",
        "League of Legends español",
        "highlights LoL",
        "{champion} gameplay español",
    ],
}
SHORT_TAGS = {
    "en": [
        "{streamer}",
        "{login}",
        "{streamer} {play}",
        "{champion}",
        "{champion} {play}",
        "League of Legends",
        "LoL",
        "shorts",
        "League of Legends shorts",
    ],
    "es": [
        "{streamer}",
        "{login}",
        "{streamer} {play}",
        "{champion}",
        "{champion} {play}",
        "League of Legends",
        "LoL",
        "LoL español",
        "shorts",
        "League of Legends shorts",
    ],
}
HASHTAGS = {
    "en": ["LeagueOfLegends"],
    "es": ["LeagueOfLegends", "LoLEspañol"],
}

TEXTS = {"es": ES}


def lang() -> str:
    from highlights.config import get_settings

    return get_settings().channel_language


def tr(text: str) -> str:
    return TEXTS.get(lang(), {}).get(text, text)


def long_date(d: date) -> str:
    """ "13 December 2026", "13 de diciembre de 2026"."""
    month = MONTHS.get(lang(), MONTHS["en"])[d.month - 1]
    return f"{d.day} de {month} de {d.year}" if lang() == "es" else f"{d.day} {month} {d.year}"


def card_date(d: date) -> str:
    """DEC 07 2026 or 07 DIC 2026: never 07/12, which is July 12 in the US."""
    month = SHORT_MONTHS.get(lang(), SHORT_MONTHS["en"])[d.month - 1]
    return f"{d.day:02d} {month} {d.year}" if lang() == "es" else f"{month} {d.day:02d} {d.year}"


def channel_name() -> str:
    from highlights.config import get_settings

    return get_settings().channel_name


def tags(templates: list[str], **values: str | None) -> list[str]:
    """The tag templates whose blanks are all known, filled in."""
    out = []
    for t in templates:
        try:
            filled = t.format(**{k: v for k, v in values.items() if v})
        except KeyError:
            continue
        out.append(filled)
    return out
