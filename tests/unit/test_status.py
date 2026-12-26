import pytest

from referral_sync.domain.status import PlatformStatus, SyncPolicy, desired_status

CONVERSION_ONLY = SyncPolicy(sync_lost=False, sync_negotiation=False)
EVERYTHING = SyncPolicy(sync_lost=True, sync_negotiation=True)


def test_won_deal_becomes_converted() -> None:
    assert desired_status("S", CONVERSION_ONLY) is PlatformStatus.CONVERTED


@pytest.mark.parametrize("semantic", ["F", "P", "", "X"])
def test_by_default_only_conversion_goes_back(semantic: str) -> None:
    assert desired_status(semantic, CONVERSION_ONLY) is None


def test_lost_and_negotiation_when_enabled() -> None:
    assert desired_status("F", EVERYTHING) is PlatformStatus.LOST
    assert desired_status("P", EVERYTHING) is PlatformStatus.IN_NEGOTIATION
