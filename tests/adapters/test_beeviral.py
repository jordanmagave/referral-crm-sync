import json
from datetime import datetime

import httpx
import pytest

from referral_sync.adapters.beeviral import BeeviralApi, BeeviralConfig
from referral_sync.domain.status import PlatformStatus
from referral_sync.ports import IntegrationError, PlatformReferral, ReferralNotFound

CFG = BeeviralConfig(api_token="api-tok", campaign_token="camp-tok")


def _api(handler: httpx.MockTransport) -> BeeviralApi:
    return BeeviralApi(CFG, httpx.Client(transport=handler))


def test_lookup_only_within_the_configured_campaign() -> None:
    seen: list[httpx.Request] = []
    record = {"ID": "REC1", "PARTICIPANT": {"ID": "P9"}, "SIGLA_STATUS": "Convertido"}

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json=[{"Result": [record]}])

    assert _api(httpx.MockTransport(handler)).get_referral("REC1") == PlatformReferral(
        "P9", "Convertido", "REC1"
    )
    [req] = seen
    assert req.url.path == "/api/v2/Recommendation"
    # id + campaign_token: an ID from a previous campaign comes back empty.
    assert json.loads(req.url.params["filter"]) == {"id": "REC1", "campaign_token": "camp-tok"}
    assert req.headers["x-token-beeviral"] == "api-tok"


def test_referral_outside_campaign_or_missing() -> None:
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json=[{"Result": []}]))
    with pytest.raises(ReferralNotFound):
        _api(transport).get_referral("X")


def test_invalid_id_format_is_referral_not_found() -> None:
    # Response for a code that is not a platform ID, such as "123456".
    body = {"Message": "Parâmetro inválido! - id", "ExceptionType": "System.Exception"}
    transport = httpx.MockTransport(lambda _: httpx.Response(400, json=body))
    with pytest.raises(ReferralNotFound):
        _api(transport).get_referral("123456")


def test_other_400_stays_an_integration_error() -> None:
    transport = httpx.MockTransport(lambda _: httpx.Response(400, json={"Message": "other"}))
    with pytest.raises(IntegrationError) as error:
        _api(transport).get_referral("R")
    assert not isinstance(error.value, ReferralNotFound)


def test_lists_campaign_referrals_with_pagination() -> None:
    pages = {
        "1": [
            {
                "ID": f"R{i}",
                "NAME": "Maria Souza",
                "EMAIL": "m@example.com",
                "PHONE": "11999990000",
                "MESSAGE": "",
                "CHANNEL": "Manual",
                "SIGLA_STATUS": "Indicado",
                "CREATION": "2026-09-24T14:21:05.123",
                "PARTICIPANT": {"ID": "P1", "NAME": "Carlos"},
                "CAMPAIGN": {"NAME": "Spring Referral Campaign"},
                "ADDITIONAL_FIELD": [
                    {"FIELD": "Student name", "VALUE": "Pedro"},
                    {"FIELD": "1001", "VALUE": "Pedro"},
                ],
            }
            for i in range(20)
        ],
        "2": [{"ID": "R20", "NAME": "Ana", "SIGLA_STATUS": "Inativo"}],
    }
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json=[{"Result": pages.get(req.url.params["page"], [])}])

    items = _api(httpx.MockTransport(handler)).list_campaign_referrals()

    assert len(items) == 21
    first = items[0].referral
    assert (first.referral_id, first.referred_name) == ("R0", "Maria Souza")
    assert items[0].status == "Indicado"
    assert items[0].created_at == datetime(2026, 9, 24, 14, 21, 5, 123000)
    assert first.referrer_name == "Carlos"
    assert first.student_names == ("Pedro",)
    assert first.campaign_token == "camp-tok"
    assert (items[-1].status, items[-1].created_at) == ("Inativo", None)
    assert [r.url.params["page"] for r in seen] == ["1", "2"]
    assert json.loads(seen[0].url.params["filter"]) == {"campaign_token": "camp-tok"}


def test_conversion_put_in_api_v2_format() -> None:
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json={"ID": "QUEUE7", "MESSAGE": "ok"})

    queue = _api(httpx.MockTransport(handler)).update_status("REC1", "P9", PlatformStatus.CONVERTED)
    assert queue == "QUEUE7"
    [req] = seen
    assert (req.method, req.url.path) == ("PUT", "/api/v2/Recommendation/REC1")
    assert json.loads(req.content) == {
        "CAMPAIGN_TOKEN": "camp-tok",
        "RECOMMENDATION": {"STATUS": "Convertido", "ASSOCIATE_PARTICIPANT": {"ID": "P9"}},
    }


@pytest.mark.parametrize("body", [{"MESSAGE": "ok"}, {}, [], "ok"])
def test_put_accepted_without_queue_id(body: object) -> None:
    # The PUT can succeed while the response carries no "ID".
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json=body))
    assert _api(transport).update_status("R", "P", PlatformStatus.CONVERTED) == ""


@pytest.mark.parametrize(("code", "fragment"), [(401, "token"), (302, "HTTP 302"), (500, "500")])
def test_http_errors(code: int, fragment: str) -> None:
    transport = httpx.MockTransport(lambda _: httpx.Response(code, json={}))
    with pytest.raises(IntegrationError, match=fragment):
        _api(transport).update_status("R", "P", PlatformStatus.CONVERTED)
