"""Add streamers and accounts listed in a TOML file (see config/streamers.toml)."""

import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy.orm import Session

from highlights.models import AccountSource, AccountStatus
from highlights.riot import NotFoundError, RiotClient
from highlights.services.accounts import AccountConflictError, add_account, get_or_create_streamer


@dataclass
class SeedReport:
    streamers_added: list[str] = field(default_factory=list)
    accounts_added: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


def seed_from_file(session: Session, client: RiotClient, path: Path) -> SeedReport:
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    report = SeedReport()
    for entry in data.get("streamers", []):
        streamer, created = get_or_create_streamer(
            session, entry["twitch"], entry.get("name"), entry.get("streams_on")
        )
        if created:
            report.streamers_added.append(streamer.twitch_login)
        if "speaks" in entry:
            streamer.language = entry["speaks"] or None
        for acc in entry.get("accounts", []):
            try:
                account, created = add_account(
                    session,
                    client,
                    streamer,
                    acc["riot_id"],
                    status=AccountStatus(acc.get("status", "candidate")),
                    source=AccountSource(acc.get("source", "manual")),
                    platform=acc.get("platform"),
                    notes=acc.get("notes"),
                )
            except NotFoundError:
                report.problems.append(f"{acc['riot_id']}: no such Riot ID")
                continue
            except AccountConflictError as exc:
                report.problems.append(str(exc))
                continue
            if created:
                report.accounts_added.append(f"{streamer.twitch_login}: {account.riot_id}")
        session.commit()
    return report
