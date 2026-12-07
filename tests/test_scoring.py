from highlights.scoring import game_score, skip_reason
from tests.factories import match_details, participant

RULES = {"min_duration_s": 12 * 60, "excluded_positions": ["JUNGLE"]}


def test_score_matches_2022_formula():
    p = participant(1, win=True, kills=10, assists=5, doubleKills=2, tripleKills=1)
    # 0.20 + 10*0.025 + 5*0.01 + 2*0.01 + 1*0.0625
    assert game_score(p) == 0.5825


def test_loss_without_kills_scores_zero():
    assert game_score(participant(6, win=False)) == 0


def test_skip_reasons():
    m = match_details()
    assert skip_reason(m, participant(1), **RULES) is None
    assert skip_reason(m, participant(1, teamPosition="JUNGLE"), **RULES) == "position jungle"
    assert skip_reason(m, participant(1, gameEndedInEarlySurrender=True), **RULES) == "remake"
    assert skip_reason(match_details(duration_s=600), participant(1), **RULES) == "too short"
