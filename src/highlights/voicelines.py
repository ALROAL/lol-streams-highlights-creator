"""Champions' voice lines, to tell them from the streamer's words in the Shorts' captions.

From the League of Legends Wiki's audio pages: the English one's, and the Spanish one's
(Latin America's dub). Cached under the data directory and fetched again after a month
(new champions and reworks).
"""

import json
import logging
import re
import time
from pathlib import Path

import httpx

log = logging.getLogger(__name__)

# language -> the wiki's API and a champion's audio page on it
SOURCES = {
    "en": ("https://wiki.leagueoflegends.com/en-us/api.php", "{name}/Audio"),
    "es": ("https://leagueoflegends.fandom.com/es/api.php", "{name}/LoL/Audio"),
}
MAX_AGE_S = 30 * 24 * 3600
USER_AGENT = "highlights-voicelines/1.0"
QUOTE_RE = re.compile(r"''\"(.+?)\"\.?''")
LINK_RE = re.compile(r"\[\[(?:[^|\]]*\|)?([^\]]*)\]\]")
TEMPLATE_RE = re.compile(r"\{\{[^{}]*\}\}")
TAG_RE = re.compile(r"<[^>]+>")


def quotes(wikitext: str) -> list[str]:
    """The quoted lines on an audio page, without the wiki's markup."""
    found = []
    for raw in QUOTE_RE.findall(wikitext):
        text = TAG_RE.sub(" ", TEMPLATE_RE.sub(" ", LINK_RE.sub(r"\1", raw)))
        text = re.sub(r"\s+", " ", text.replace("'''", "").replace("''", "")).strip()
        if text:
            found.append(text)
    return list(dict.fromkeys(found))


class VoiceLines:
    def __init__(self, cache_dir: Path, client: httpx.Client | None = None) -> None:
        self.cache_dir = cache_dir
        self._client = client or httpx.Client(
            timeout=30, follow_redirects=True, headers={"User-Agent": USER_AGENT}
        )

    def __enter__(self) -> "VoiceLines":
        return self

    def __exit__(self, *exc: object) -> None:
        self._client.close()

    def _page(self, api: str, title: str) -> str | None:
        response = self._client.get(
            api,
            params={
                "action": "parse",
                "page": title,
                "prop": "wikitext",
                "redirects": "1",
                "format": "json",
            },
        )
        response.raise_for_status()
        data = response.json()
        return None if "error" in data else data["parse"]["wikitext"]["*"]

    def lines(self, champion: str, language: str) -> list[str]:
        """A champion's lines (by its English name, e.g. "Kai'Sa") in a language, or none
        if the wiki can't be reached or hasn't the page."""
        if language not in SOURCES:
            return []
        path = self.cache_dir / language / f"{re.sub(r'[^A-Za-z0-9]', '_', champion)}.json"
        if path.exists() and time.time() - path.stat().st_mtime < MAX_AGE_S:
            return json.loads(path.read_text(encoding="utf-8"))
        api, page = SOURCES[language]
        try:
            text = None
            # "Nunu & Willump" is "Nunu" on the wikis.
            for name in dict.fromkeys([champion, champion.split(" & ")[0]]):
                text = self._page(api, page.format(name=name))
                if text is not None:
                    break
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("No %s voice lines for %s: %s", language, champion, exc)
            return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
        found = quotes(text or "")
        if not found:
            log.warning("No %s voice lines for %s on the wiki", language, champion)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(found, ensure_ascii=False), encoding="utf-8")
        return found
