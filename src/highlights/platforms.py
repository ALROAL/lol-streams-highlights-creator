"""Where streamers stream: Twitch or Kick. Both keep past broadcasts as HLS playlists that
the rest of the project reads the same way (video/hls.py, video/frames.py)."""

TWITCH = "twitch"
KICK = "kick"
PLATFORMS = (TWITCH, KICK)
NAMES = {TWITCH: "Twitch", KICK: "Kick"}

# A Kick broadcast's id here is "kick-" + its video uuid; Twitch's are plain numbers.
KICK_PREFIX = "kick-"


def kick_vod_id(uuid: str) -> str:
    return KICK_PREFIX + uuid


def vod_platform(vod_id: str) -> str:
    return KICK if vod_id.startswith(KICK_PREFIX) else TWITCH


def vod_page(vod_id: str, channel: str = "kick") -> str:
    """The broadcast's page, which yt-dlp opens. Kick's need a channel name in them, but
    any one will do for yt-dlp."""
    if vod_platform(vod_id) == KICK:
        return f"https://kick.com/{channel}/videos/{vod_id.removeprefix(KICK_PREFIX)}"
    return f"https://www.twitch.tv/videos/{vod_id}"


def vod_link(vod_id: str, t: float, channel: str = "") -> str:
    """A link to the broadcast at position t (seconds), for people."""
    s = max(0, round(t))
    if vod_platform(vod_id) == KICK:
        return f"{vod_page(vod_id, channel or 'kick')}?t={s}"
    return f"{vod_page(vod_id)}?t={s // 3600}h{s % 3600 // 60}m{s % 60}s"


def channel_url(platform: str, login: str) -> str:
    return f"https://kick.com/{login}" if platform == KICK else f"https://www.twitch.tv/{login}"
