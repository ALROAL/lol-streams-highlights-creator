import httpx
import pytest

from highlights.riot import AuthError, NotFoundError, RiotClient, split_riot_id
from tests.fakes import FakeClock


class Recorder:
    """An httpx transport that answers from a list of (status, body, headers)."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        status, body, headers = self.responses.pop(0)
        return httpx.Response(status, json=body, headers=headers or {})


def client(responses, clock: FakeClock | None = None):
    rec = Recorder(responses)
    clock = clock or FakeClock()
    c = RiotClient(
        "RGAPI-test",
        transport=httpx.MockTransport(rec),
        sleep=clock.sleep,
        limiter_kwargs={"clock": clock},
        limits="1000:1",
    )
    return c, rec


ACCOUNT = {"puuid": "p1", "gameName": "LR Nemesis", "tagLine": "LRAT"}


def test_split_riot_id():
    assert split_riot_id(" LR Nemesis#LRAT ") == ("LR Nemesis", "LRAT")
    assert split_riot_id("a#b#KR1") == ("a#b", "KR1")
    with pytest.raises(ValueError):
        split_riot_id("NoTag")


def test_account_lookup_sends_key_in_header_and_encodes_name():
    c, rec = client([(200, ACCOUNT, None)])
    acc = c.account_by_riot_id("LR Nemesis", "LRAT")
    assert acc.riot_id == "LR Nemesis#LRAT"
    req = rec.requests[0]
    assert req.headers["X-Riot-Token"] == "RGAPI-test"
    assert "api_key" not in str(req.url)
    assert req.url.raw_path == b"/riot/account/v1/accounts/by-riot-id/LR%20Nemesis/LRAT"
    assert req.url.host == "europe.api.riotgames.com"


def test_lol_region():
    c, _ = client([(200, {"puuid": "p1", "game": "lol", "region": "EUW1"}, None)])
    assert c.lol_region("p1") == "euw1"


def test_retries_after_429_waiting_retry_after():
    clock = FakeClock()
    c, rec = client([(429, {}, {"Retry-After": "3"}), (200, ACCOUNT, None)], clock)
    assert c.account_by_puuid("p1").puuid == "p1"
    assert len(rec.requests) == 2
    assert sum(clock.slept) == pytest.approx(3)


def test_retries_server_errors():
    clock = FakeClock()
    c, _ = client([(503, {}, None), (200, ACCOUNT, None)], clock)
    c.account_by_puuid("p1")
    assert clock.slept == [1]


def test_not_found():
    c, _ = client([(404, {"status": {"status_code": 404, "message": "Data not found"}}, None)])
    with pytest.raises(NotFoundError, match="Data not found"):
        c.account_by_riot_id("x", "y")


def test_expired_key():
    c, _ = client([(403, {"status": {"status_code": 403, "message": "Forbidden"}}, None)])
    with pytest.raises(AuthError):
        c.match("EUW1_1")


def test_match_routes_by_match_id():
    c, rec = client([(200, {"metadata": {}}, None)])
    c.match("KR_123")
    assert rec.requests[0].url.host == "asia.api.riotgames.com"


def test_match_ids_pages_and_filters():
    page1 = [f"EUW1_{i}" for i in range(100)]
    page2 = [f"EUW1_{i}" for i in range(100, 130)]
    c, rec = client([(200, page1, None), (200, page2, None)])
    ids = c.match_ids("p1", "euw1", match_type="ranked", limit=500)
    assert len(ids) == 130
    first, second = (dict(r.url.params) for r in rec.requests)
    assert first == {"start": "0", "count": "100", "type": "ranked"}
    assert second["start"] == "100"


def test_learns_limits_from_headers():
    c, _ = client([(200, ACCOUNT, {"X-App-Rate-Limit": "500:10,30000:600"})])
    c.account_by_puuid("p1")
    assert c._limiters["europe"].limits == [(500, 10.0), (30000, 600.0)]


def test_missing_key():
    with pytest.raises(AuthError):
        RiotClient("")
