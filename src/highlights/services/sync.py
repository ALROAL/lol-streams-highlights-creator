"""Fetch recent matches for tracked accounts and work out their highlight moments."""

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from highlights.config import Settings
from highlights.models import AccountStatus, Match, PlayerGame, RiotAccount
from highlights.moments import Moment, extract_moments, participant_id, short_plays
from highlights.regions import platform_for_match_id
from highlights.riot import RiotClient
from highlights.scoring import game_score, skip_reason

log = logging.getLogger(__name__)


@dataclass
class SyncReport:
    account: str
    new_matches: int = 0
    new_games: int = 0
    timelines: int = 0
    errors: list[str] = field(default_factory=list)


def _ms_to_dt(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, UTC)


def match_from_details(details: dict) -> Match:
    info = details["info"]
    started = _ms_to_dt(info["gameStartTimestamp"])
    ended = (
        _ms_to_dt(info["gameEndTimestamp"])
        if info.get("gameEndTimestamp")
        else started + timedelta(seconds=info["gameDuration"])
    )
    match_id = details["metadata"]["matchId"]
    return Match(
        match_id=match_id,
        platform=platform_for_match_id(match_id),
        queue_id=info["queueId"],
        game_version=info["gameVersion"],
        started_at=started,
        ended_at=ended,
        duration_s=info["gameDuration"],
        details=details,
    )


def player_game_from_details(
    match: Match, account: RiotAccount, p: dict, settings: Settings
) -> PlayerGame:
    return PlayerGame(
        match=match,
        account=account,
        participant_id=p["participantId"],
        champion=p["championName"],
        position=p.get("teamPosition") or "",
        win=p["win"],
        kills=p["kills"],
        deaths=p["deaths"],
        assists=p["assists"],
        score=game_score(p, settings),
        largest_multi_kill=p.get("largestMultiKill"),
        skip_reason=skip_reason(
            match.details,
            p,
            min_duration_s=settings.min_game_duration_s,
            excluded_positions=settings.excluded_positions,
        ),
    )


def _link_tracked_players(
    session: Session, match: Match, tracked: dict[str, RiotAccount], settings: Settings
) -> int:
    """Create player_games for every tracked account in this match. Returns how many."""
    have = {pg.account_id for pg in match.players}
    created = 0
    for p in match.details["info"]["participants"]:
        account = tracked.get(p["puuid"])
        if account is None or account.id in have:
            continue
        session.add(player_game_from_details(match, account, p, settings))
        created += 1
        _follow_rename(account, match, p)
    return created


def _follow_rename(account: RiotAccount, match: Match, p: dict) -> None:
    """Riot IDs can change. A game newer than the name we know shows the current one."""
    name, tag = p.get("riotIdGameName"), p.get("riotIdTagline")
    if not (name and tag) or match.started_at <= account.name_seen_at:
        return
    if (name, tag) != (account.game_name, account.tag_line):
        log.info("%s is now %s#%s", account.riot_id, name, tag)
        account.game_name, account.tag_line = name, tag
    account.name_seen_at = match.started_at


def rescore(session: Session, settings: Settings) -> int:
    """Score every game again with the current weights, and check again whether its role
    and length let it have a video. Returns how many changed."""
    changed = 0
    for pg in session.scalars(select(PlayerGame).options(selectinload(PlayerGame.match))):
        p = next(
            (
                x
                for x in pg.match.details["info"]["participants"]
                if x["participantId"] == pg.participant_id
            ),
            None,
        )
        if p is None:
            continue
        score = game_score(p, settings)
        reason = skip_reason(
            pg.match.details,
            p,
            min_duration_s=settings.min_game_duration_s,
            excluded_positions=settings.excluded_positions,
        )
        if score != pg.score or reason != pg.skip_reason:
            pg.score, pg.skip_reason, changed = score, reason, changed + 1
    session.commit()
    return changed


def worth_a_video(pg: PlayerGame, settings: Settings) -> bool:
    return pg.skip_reason is None and pg.score >= settings.min_score


def may_have_a_short(pg: PlayerGame) -> bool:
    """A multi-kill: the timeline tells when, so whether it makes a Short."""
    return (pg.largest_multi_kill or 0) >= 2 and pg.skip_reason != "remake"


def worth_a_short(pg: PlayerGame) -> bool:
    """A play for a Short (see moments.short_plays), once the moments are known."""
    return (
        may_have_a_short(pg)
        and pg.moments is not None
        and bool(short_plays([Moment.from_dict(m) for m in pg.moments], pg.match.duration_s))
    )


def wants_moments(pg: PlayerGame, settings: Settings) -> bool:
    return pg.moments is None and (worth_a_video(pg, settings) or may_have_a_short(pg))


def fetch_moments(client: RiotClient, pg: PlayerGame) -> None:
    """The player's highlight moments, from the match timeline (fetched once per match).
    Sync does this for games worth a video and games with a multi-kill (for a Short); a
    game picked by hand gets it here.
    Raises KeyError/LookupError if the player can't be found in the timeline."""
    match = pg.match
    if match.timeline is None:
        match.timeline = client.timeline(match.match_id)
    pid = participant_id(match.timeline, pg.account.puuid)
    pg.moments = [m.to_dict() for m in extract_moments(match.timeline, pid)]


def sync_account(
    session: Session,
    client: RiotClient,
    account: RiotAccount,
    settings: Settings,
    *,
    since: datetime | None = None,
) -> SyncReport:
    report = SyncReport(account.riot_id)
    since = since or datetime.now(UTC) - timedelta(days=settings.sync_lookback_days)
    tracked = {
        a.puuid: a
        for a in session.scalars(
            select(RiotAccount).where(RiotAccount.status != AccountStatus.REJECTED)
        )
    }

    ids = client.match_ids(
        account.puuid, account.platform, since=since, match_type=settings.match_type
    )
    log.info("%s: %d matches since %s", account.riot_id, len(ids), since.date())

    for match_id in reversed(ids):  # oldest first
        match = session.get(Match, match_id)
        if match is None:
            match = match_from_details(client.match(match_id))
            session.add(match)
            report.new_matches += 1
        report.new_games += _link_tracked_players(session, match, tracked, settings)
        session.commit()  # keep progress if a later request fails

    pending = session.scalars(
        select(PlayerGame)
        .join(Match)
        .where(PlayerGame.account_id == account.id, Match.started_at >= since)
        .order_by(Match.started_at)
    )
    for pg in pending:
        if not wants_moments(pg, settings):
            continue
        if pg.match.timeline is None:
            report.timelines += 1
        try:
            fetch_moments(client, pg)
        except (KeyError, LookupError) as exc:
            report.errors.append(f"{pg.match_id}: {exc}")
        session.commit()

    account.last_synced_at = datetime.now(UTC)
    session.commit()
    return report
