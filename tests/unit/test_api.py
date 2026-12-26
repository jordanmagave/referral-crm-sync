import logging
from datetime import datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient

from referral_sync.api.main import build_app
from referral_sync.config import Config, InvalidConfig, load
from referral_sync.domain.referral import parse_referrals
from referral_sync.ports import Deal, Lead, ListedReferral
from tests.fakes import TODAY, FakeCrm, FakeNotifier, FakePlatform, platform_referral
from tests.unit.test_referral import PAYLOAD

ENV = {
    "BITRIX_WEBHOOK_URL": "https://example.bitrix24.com/rest/1/x/",
    "REFERRAL_API_TOKEN": "api",
    "REFERRAL_CAMPAIGN_TOKEN": "campaign-token",
    "REFERRAL_WEBHOOK_SECRET": "s3cr3t",
    "BITRIX_EVENT_TOKEN": "event-token",
    "TASK_TOKEN": "task-token",
}


@pytest.fixture
def config() -> Config:
    return load(ENV)


def _client(
    config: Config,
    crm: FakeCrm,
    platform: FakePlatform | None = None,
    notifier: FakeNotifier | None = None,
) -> TestClient:
    return TestClient(
        build_app(config, crm, platform or FakePlatform(), notifier or FakeNotifier())
    )


def test_config_requires_secrets() -> None:
    with pytest.raises(InvalidConfig, match="TASK_TOKEN"):
        load({k: v for k, v in ENV.items() if k != "TASK_TOKEN"})


def test_config_defaults(config: Config) -> None:
    assert config.categories == frozenset({0})
    assert config.title_prefix == "REFERRAL-"
    assert not config.policy.sync_lost
    assert config.bitrix.source_name == "Referral program"
    assert config.bitrix.lead_referral_field == "UF_CRM_REFERRAL_CODE"
    assert config.student_keys == frozenset({"student name", "1001"})
    assert config.campaign_start.isoformat() == "2026-09-01"


def test_config_overrides() -> None:
    c = load({**ENV, "REFERRAL_STUDENT_NAME_FIELDS": "Child, 99", "BITRIX_DEAL_CATEGORIES": "0,4"})
    assert c.student_keys == frozenset({"child", "99"})
    assert c.categories == frozenset({0, 4})
    with pytest.raises(InvalidConfig, match="CAMPAIGN_START"):
        load({**ENV, "CAMPAIGN_START": "01/09/2026"})


def test_health(config: Config) -> None:
    assert _client(config, FakeCrm()).get("/health").json() == {"ok": True}


def test_platform_webhook_creates_lead(config: Config) -> None:
    crm = FakeCrm()
    r = _client(config, crm).post("/webhooks/referrals/s3cr3t", json=[PAYLOAD])
    assert r.status_code == 200
    assert r.json() == {"leads": [{"lead": 101, "created": True}]}
    assert crm.created[101].title == "REFERRAL-MARIA SOUZA"


def test_platform_webhook_as_form_data(config: Config) -> None:
    crm = FakeCrm()
    r = _client(config, crm).post("/webhooks/referrals/s3cr3t", data=PAYLOAD)
    assert r.status_code == 200
    assert crm.created[101].referral_id == "REC123"


def test_platform_webhook_wrong_secret(config: Config) -> None:
    r = _client(config, FakeCrm()).post("/webhooks/referrals/wrong", json=[PAYLOAD])
    assert r.status_code == 401


def test_platform_webhook_other_campaign(config: Config) -> None:
    r = _client(config, FakeCrm()).post(
        "/webhooks/referrals/s3cr3t", json=[{**PAYLOAD, "token_campanha": "x"}]
    )
    assert r.status_code == 403


def test_platform_webhook_invalid_payload(config: Config) -> None:
    r = _client(config, FakeCrm()).post("/webhooks/referrals/s3cr3t", json=[{"x": 1}])
    assert r.status_code == 422


def _event(deal: str, token: str = "event-token", event: str = "ONCRMDEALUPDATE") -> dict[str, Any]:
    return {"event": event, "data[FIELDS][ID]": deal, "auth[application_token]": token}


def test_bitrix_event_for_won_deal_converts(config: Config) -> None:
    crm = FakeCrm(
        leads={5: Lead(5, "REC123", "S", TODAY)}, deals={10: Deal(10, 0, "S", 5, "", TODAY)}
    )
    platform = FakePlatform(referrals={"REC123": platform_referral()})
    r = _client(config, crm, platform).post("/webhooks/bitrix", data=_event("10"))
    assert r.json() == {"outcome": "sent"}
    assert platform.sent[0][2] == "Convertido"


def test_bitrix_event_wrong_token(config: Config) -> None:
    r = _client(config, FakeCrm()).post("/webhooks/bitrix", data=_event("10", token="x"))
    assert r.status_code == 401


def test_bitrix_event_of_another_type_is_ignored(config: Config) -> None:
    r = _client(config, FakeCrm()).post("/webhooks/bitrix", data=_event("10", event="ONCRMLEADADD"))
    assert r.json() == {"outcome": "ignored"}


def test_reconcile_requires_token(config: Config) -> None:
    client = _client(config, FakeCrm())
    assert client.post("/tasks/reconcile").status_code == 401
    r = client.post("/tasks/reconcile", headers={"x-task-token": "task-token"})
    assert r.status_code == 200


def test_without_event_token_the_bitrix_endpoint_is_off() -> None:
    off = load({k: v for k, v in ENV.items() if k != "BITRIX_EVENT_TOKEN"})
    client = TestClient(build_app(off, FakeCrm(), FakePlatform(), FakeNotifier()))
    assert client.post("/webhooks/bitrix", data=_event("10", token="")).status_code == 401


def test_refused_webhook_notifies_owner(config: Config) -> None:
    notifier = FakeNotifier()
    client = _client(config, FakeCrm(), notifier=notifier)
    client.post("/webhooks/referrals/s3cr3t", json=[{**PAYLOAD, "token_campanha": "x"}])
    client.post("/webhooks/referrals/s3cr3t", json=[{"x": 1}])
    assert len(notifier.messages) == 2
    assert all("sweep" in m for m in notifier.messages)


def test_wrong_secret_does_not_notify(config: Config) -> None:
    # A call without the secret is internet noise, not a platform failure.
    notifier = FakeNotifier()
    _client(config, FakeCrm(), notifier=notifier).post("/webhooks/referrals/x", json=[PAYLOAD])
    assert notifier.messages == []


def test_reconcile_runs_both_directions(config: Config) -> None:
    [r] = parse_referrals([PAYLOAD])
    platform = FakePlatform(campaign=[ListedReferral(r, "Indicado", datetime(2026, 9, 24, 14, 0))])
    notifier = FakeNotifier()
    resp = _client(config, FakeCrm(), platform, notifier).post(
        "/tasks/reconcile", headers={"x-task-token": "task-token"}
    )
    assert resp.json() == {"forward": {"created": 1}, "return": {}}
    assert len(notifier.messages) == 1


def test_logs_do_not_expose_urls_with_secrets(config: Config) -> None:
    # httpx logs the full URL at INFO, and the Bitrix webhook carries its token in the path.
    logging.getLogger().setLevel(logging.INFO)
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.NOTSET)
    _client(config, FakeCrm())
    assert logging.getLogger("httpx").getEffectiveLevel() >= logging.WARNING
    assert logging.getLogger("httpcore").getEffectiveLevel() >= logging.WARNING
