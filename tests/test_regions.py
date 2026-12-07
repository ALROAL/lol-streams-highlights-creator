import pytest

from highlights.regions import (
    UnknownRegionError,
    cluster_for_match_id,
    cluster_for_platform,
    normalize_platform,
    platform_for_match_id,
)


@pytest.mark.parametrize(
    ("platform", "cluster"),
    [("euw1", "europe"), ("NA1", "americas"), ("kr", "asia"), ("oc1", "sea"), ("tr1", "europe")],
)
def test_cluster_for_platform(platform, cluster):
    assert cluster_for_platform(platform) == cluster


def test_match_id_routing():
    assert platform_for_match_id("EUW1_8064415568") == "euw1"
    assert cluster_for_match_id("KR_7000000000") == "asia"


def test_unknown_region():
    with pytest.raises(UnknownRegionError):
        normalize_platform("mars1")
    with pytest.raises(ValueError):
        platform_for_match_id("nonsense")
