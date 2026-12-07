"""League of Legends regions and the Riot API hosts that serve them.

Riot has two kinds of routing values:
- platforms (euw1, na1, kr, ...) serve region-specific APIs such as spectator-v5;
- regional clusters (americas, asia, europe, sea) serve match-v5 and account-v1.
"""

PLATFORM_TO_CLUSTER: dict[str, str] = {
    "na1": "americas",
    "br1": "americas",
    "la1": "americas",
    "la2": "americas",
    "kr": "asia",
    "jp1": "asia",
    "euw1": "europe",
    "eun1": "europe",
    "tr1": "europe",
    "ru": "europe",
    "me1": "europe",
    "oc1": "sea",
    "sg2": "sea",
    "tw2": "sea",
    "vn2": "sea",
}

PLATFORMS = tuple(PLATFORM_TO_CLUSTER)


class UnknownRegionError(ValueError):
    pass


def normalize_platform(platform: str) -> str:
    p = platform.strip().lower()
    if p not in PLATFORM_TO_CLUSTER:
        raise UnknownRegionError(
            f"Unknown League region {platform!r}. Known: {', '.join(PLATFORMS)}"
        )
    return p


def cluster_for_platform(platform: str) -> str:
    return PLATFORM_TO_CLUSTER[normalize_platform(platform)]


def platform_for_match_id(match_id: str) -> str:
    """Match ids start with the platform, e.g. EUW1_8064415568."""
    prefix, sep, _ = match_id.partition("_")
    if not sep:
        raise ValueError(f"Not a match id: {match_id!r}")
    return normalize_platform(prefix)


def cluster_for_match_id(match_id: str) -> str:
    return cluster_for_platform(platform_for_match_id(match_id))
