"""Game assets from Data Dragon, Riot's public CDN: champion names, splash art and icons for
champions, items, summoner spells and runes. Lane icons come from CommunityDragon, which
mirrors the game client's files.

Everything is cached under the data directory: the lists for a day (they change with
patches), images for good.
"""

import json
import time
from pathlib import Path
from typing import Any

import httpx

BASE = "https://ddragon.leagueoflegends.com"
CDRAGON_POSITIONS = (
    "https://raw.communitydragon.org/latest/plugins/rcp-fe-lol-clash/global/default/assets/"
    "images/position-selector/positions/icon-position-{}.png"
)
LIST_MAX_AGE_S = 24 * 3600


class DataDragon:
    def __init__(self, cache_dir: Path, client: httpx.Client | None = None) -> None:
        self.cache_dir = cache_dir
        self._client = client or httpx.Client(timeout=30, follow_redirects=True)
        self._lists: dict[str, Any] = {}

    def __enter__(self) -> "DataDragon":
        return self

    def __exit__(self, *exc: object) -> None:
        self._client.close()

    def _get(self, url: str) -> httpx.Response:
        response = self._client.get(url)
        response.raise_for_status()
        return response

    def _list(self, name: str, url: str) -> Any:
        """A JSON document, cached on disk for a day."""
        if name not in self._lists:
            path = self.cache_dir / f"{name}.json"
            if path.exists() and time.time() - path.stat().st_mtime < LIST_MAX_AGE_S:
                self._lists[name] = json.loads(path.read_text(encoding="utf-8"))
            else:
                self._lists[name] = self._get(url).json()
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(self._lists[name], ensure_ascii=False), "utf-8")
        return self._lists[name]

    def _image(self, url: str, relative: str) -> Path:
        path = self.cache_dir / "img" / relative
        if not path.exists():
            data = self._get(url).content
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        return path

    @property
    def version(self) -> str:
        return self._list("versions", f"{BASE}/api/versions.json")[0]

    # -- champions ------------------------------------------------------------

    def champion_names(self) -> dict[str, str]:
        """Data Dragon id -> display name, e.g. "MonkeyKing" -> "Wukong"."""
        data = self._list("champions", f"{BASE}/cdn/{self.version}/data/en_US/champion.json")
        return {c["id"]: c["name"] for c in data["data"].values()}

    def champion_id(self, riot_name: str) -> str:
        """Match-v5's championName as a Data Dragon id. They differ only in case at times
        ("FiddleSticks" vs "Fiddlesticks")."""
        by_lower = {k.lower(): k for k in self.champion_names()}
        return by_lower.get(riot_name.lower(), riot_name)

    def display_name(self, riot_name: str) -> str:
        """ "Chogath" -> "Cho'Gath", "MonkeyKing" -> "Wukong"."""
        return self.champion_names().get(self.champion_id(riot_name), riot_name)

    def splash(self, riot_name: str, skin: int = 0) -> Path:
        """The champion's splash art (1215x717)."""
        champion = self.champion_id(riot_name)
        return self._image(
            f"{BASE}/cdn/img/champion/splash/{champion}_{skin}.jpg", f"splash/{champion}_{skin}.jpg"
        )

    def champion_icon(self, riot_name: str) -> Path:
        """Square portrait (120x120)."""
        champion = self.champion_id(riot_name)
        return self._image(
            f"{BASE}/cdn/{self.version}/img/champion/{champion}.png", f"champion/{champion}.png"
        )

    # -- items, summoner spells, runes ------------------------------------------------

    def _items(self) -> dict[str, Any]:
        return self._list("items", f"{BASE}/cdn/{self.version}/data/en_US/item.json")["data"]

    def item_name(self, item_id: int) -> str | None:
        item = self._items().get(str(item_id)) if item_id else None
        return item["name"] if item else None

    def item_icon(self, item_id: int) -> Path | None:
        """64x64; None for an empty slot or an item no longer in the game."""
        if not item_id:
            return None
        try:
            return self._image(
                f"{BASE}/cdn/{self.version}/img/item/{item_id}.png", f"item/{item_id}.png"
            )
        except httpx.HTTPStatusError:
            return None

    def _spell(self, spell_key: int) -> dict[str, Any] | None:
        """Summoner spell by match-v5 id (4 = Flash, ...)."""
        data = self._list("summoners", f"{BASE}/cdn/{self.version}/data/en_US/summoner.json")
        return next((s for s in data["data"].values() if s["key"] == str(spell_key)), None)

    def spell_name(self, spell_key: int) -> str | None:
        spell = self._spell(spell_key)
        return spell["name"] if spell else None

    def spell_icon(self, spell_key: int) -> Path | None:
        """64x64."""
        spell = self._spell(spell_key)
        if spell is None:
            return None
        name = spell["image"]["full"]
        return self._image(f"{BASE}/cdn/{self.version}/img/spell/{name}", f"spell/{name}")

    def _runes(self) -> dict[int, tuple[str, str]]:
        """Rune and rune tree ids -> (name, icon path on the CDN)."""
        trees = self._list("runes", f"{BASE}/cdn/{self.version}/data/en_US/runesReforged.json")
        runes = {}
        for tree in trees:
            runes[tree["id"]] = (tree["name"], tree["icon"])
            for slot in tree["slots"]:
                for rune in slot["runes"]:
                    runes[rune["id"]] = (rune["name"], rune["icon"])
        return runes

    def rune_name(self, rune_id: int) -> str | None:
        rune = self._runes().get(rune_id)
        return rune[0] if rune else None

    def rune_icon(self, rune_id: int) -> Path | None:
        """A keystone (256x256) or rune tree icon."""
        rune = self._runes().get(rune_id)
        if rune is None:
            return None
        icon = rune[1]
        return self._image(f"{BASE}/cdn/img/{icon}", f"runes/{Path(icon).name}")

    # -- lanes ----------------------------------------------------------------

    def position_icon(self, team_position: str) -> Path | None:
        """TOP, JUNGLE, MIDDLE, BOTTOM or UTILITY."""
        if not team_position:
            return None
        name = team_position.lower()
        try:
            return self._image(CDRAGON_POSITIONS.format(name), f"position/{name}.png")
        except httpx.HTTPError:
            return None
