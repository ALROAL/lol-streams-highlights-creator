"""Streamers and the Riot accounts they play on."""

from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from highlights.models import AccountSource, AccountStatus, RiotAccount, Streamer
from highlights.platforms import PLATFORMS, TWITCH
from highlights.regions import normalize_platform
from highlights.riot import RiotClient, split_riot_id


class AccountConflictError(Exception):
    pass


def find_streamer(session: Session, twitch_login: str) -> Streamer | None:
    return session.scalar(select(Streamer).where(Streamer.twitch_login == twitch_login.lower()))


def get_or_create_streamer(
    session: Session,
    twitch_login: str,
    display_name: str | None = None,
    platform: str | None = None,
) -> tuple[Streamer, bool]:
    """`twitch_login` is the channel's login on its platform (Twitch unless given)."""
    if platform is not None and platform not in PLATFORMS:
        raise ValueError(f"{platform!r} isn't one of {', '.join(PLATFORMS)}")
    streamer = find_streamer(session, twitch_login)
    if streamer:
        if display_name and streamer.display_name != display_name:
            streamer.display_name = display_name
        if platform and streamer.platform != platform:
            streamer.platform = platform
            streamer.twitch_user_id = None  # the old platform's id
        return streamer, False
    streamer = Streamer(
        twitch_login=twitch_login.lower(),
        display_name=display_name or twitch_login,
        platform=platform or TWITCH,
    )
    session.add(streamer)
    session.flush()
    return streamer, True


def find_account(session: Session, riot_id: str) -> RiotAccount | None:
    name, tag = split_riot_id(riot_id)
    return session.scalar(
        select(RiotAccount).where(
            func.lower(RiotAccount.game_name) == name.lower(),
            func.lower(RiotAccount.tag_line) == tag.lower(),
        )
    )


def add_account(
    session: Session,
    client: RiotClient,
    streamer: Streamer,
    riot_id: str,
    *,
    status: AccountStatus = AccountStatus.CANDIDATE,
    source: AccountSource = AccountSource.MANUAL,
    platform: str | None = None,
    notes: str | None = None,
) -> tuple[RiotAccount, bool]:
    """Resolve a Riot ID and link it to a streamer. Returns (account, created).

    The platform is looked up from Riot unless given. Raises NotFoundError if the Riot ID
    does not exist and AccountConflictError if it belongs to another streamer.
    """
    name, tag = split_riot_id(riot_id)
    found = client.account_by_riot_id(name, tag)

    existing = session.scalar(select(RiotAccount).where(RiotAccount.puuid == found.puuid))
    if existing:
        if existing.streamer_id != streamer.id:
            raise AccountConflictError(
                f"{found.riot_id} is already linked to {existing.streamer.twitch_login}"
            )
        existing.game_name, existing.tag_line = found.game_name, found.tag_line
        existing.name_seen_at = datetime.now(UTC)
        return existing, False

    account = RiotAccount(
        streamer=streamer,
        puuid=found.puuid,
        game_name=found.game_name,
        tag_line=found.tag_line,
        name_seen_at=datetime.now(UTC),
        platform=normalize_platform(platform) if platform else client.lol_region(found.puuid),
        status=status,
        source=source,
        notes=notes,
    )
    session.add(account)
    session.flush()
    return account, True


def tracked_accounts(session: Session, streamer: Streamer | None = None) -> list[RiotAccount]:
    """Accounts that sync should follow: everything not rejected, of active streamers."""
    query = (
        select(RiotAccount)
        .join(Streamer)
        .where(RiotAccount.status != AccountStatus.REJECTED, Streamer.active)
        .order_by(Streamer.twitch_login, RiotAccount.id)
    )
    if streamer:
        query = query.where(RiotAccount.streamer_id == streamer.id)
    return list(session.scalars(query))
