import json
from datetime import date
from typing import Any

import httpx
import pytest

from referral_sync.adapters.bitrix import BitrixConfig, BitrixCrm
from referral_sync.ports import IntegrationError, Lead, NewLead

URL = "https://example.bitrix24.com/rest/1/secret/"
CODE = "UF_CRM_REFERRAL_CODE"  # lead "referral code" field (config default)
DEAL_CODE = "UF_CRM_DEAL_REFERRAL_CODE"  # deal "referral code" field
STUDENT_LEAD = "UF_CRM_STUDENT_NAME"
STUDENT_DEAL = "UF_CRM_DEAL_STUDENT_NAME"


class Portal:
    """Fake Bitrix: records calls and answers per method."""

    def __init__(self, responses: dict[str, list[dict[str, Any]]]) -> None:
        self.responses = responses
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        method = req.url.path.rsplit("/", 1)[-1].removesuffix(".json")
        self.calls.append((method, json.loads(req.content)))
        queue = self.responses[method]
        body = queue.pop(0) if len(queue) > 1 else queue[0]
        return httpx.Response(400 if "error" in body else 200, json=body)


def _crm(portal: Portal, **kw: Any) -> BitrixCrm:
    cfg = BitrixConfig(webhook_url=URL, interval=0, **kw)
    return BitrixCrm(cfg, httpx.Client(transport=httpx.MockTransport(portal)))


LEAD = NewLead(
    title="REFERRAL-MARIA SOUZA",
    first_name="Maria",
    last_name="Souza",
    email="maria@example.com",
    phone="11999990000",
    comments="line 1\n<b>line 2</b>",
    referral_id="REC123",
    student_names=("Pedro Souza",),
)
SOURCES = {
    "result": [
        {"STATUS_ID": "WEB", "NAME": "Website"},
        {"STATUS_ID": "UC_REFERRAL", "NAME": "Referral program"},
    ]
}


def test_creates_inbox_lead_with_referral_source() -> None:
    portal = Portal({"crm.status.list": [SOURCES], "crm.lead.add": [{"result": 321}]})
    assert _crm(portal).create_lead(LEAD) == 321

    [(m1, lookup), (m2, body)] = portal.calls
    assert (m1, lookup["filter"]) == ("crm.status.list", {"ENTITY_ID": "SOURCE"})
    fields = body["fields"]
    assert m2 == "crm.lead.add"
    assert fields["TITLE"] == "REFERRAL-MARIA SOUZA"
    assert fields["STATUS_ID"] == "NEW"
    assert fields["SOURCE_ID"] == "UC_REFERRAL"
    assert fields[CODE] == "REC123"
    assert fields["PHONE"] == [{"VALUE": "11999990000", "VALUE_TYPE": "MOBILE"}]
    assert fields["COMMENTS"] == "line 1<br>&lt;b&gt;line 2&lt;/b&gt;"
    assert fields[STUDENT_LEAD] == ["Pedro Souza"]
    # Ownership is left to the CRM automation that distributes the inbox.
    assert "ASSIGNED_BY_ID" not in fields


def test_source_resolved_once_per_process() -> None:
    portal = Portal({"crm.status.list": [SOURCES], "crm.lead.add": [{"result": 1}]})
    crm = _crm(portal)
    crm.create_lead(LEAD)
    crm.create_lead(LEAD)
    assert [m for m, _ in portal.calls].count("crm.status.list") == 1


def test_source_matches_name_ignoring_case_and_accents() -> None:
    portal = Portal({"crm.status.list": [SOURCES], "crm.lead.add": [{"result": 1}]})
    _crm(portal, source_name="  referral PRÓGRAM ").create_lead(LEAD)
    assert portal.calls[-1][1]["fields"]["SOURCE_ID"] == "UC_REFERRAL"


def test_explicit_source_id_skips_the_lookup() -> None:
    portal = Portal({"crm.lead.add": [{"result": 1}]})
    _crm(portal, source_id="OTHER").create_lead(LEAD)
    [(method, body)] = portal.calls
    assert (method, body["fields"]["SOURCE_ID"]) == ("crm.lead.add", "OTHER")


def test_missing_source_does_not_block_the_lead() -> None:
    # Losing the referral is worse than a lead without source; the log says to fix it.
    portal = Portal({"crm.status.list": [{"result": []}], "crm.lead.add": [{"result": 9}]})
    assert _crm(portal).create_lead(LEAD) == 9
    assert "SOURCE_ID" not in portal.calls[-1][1]["fields"]


def test_finds_lead_by_referral_id() -> None:
    portal = Portal({"crm.lead.list": [{"result": [{"ID": "55"}]}]})
    assert _crm(portal).find_lead_by_referral("REC123") == 55
    assert portal.calls[0][1]["filter"] == {CODE: "REC123"}


def test_duplicates_by_email_and_phone() -> None:
    portal = Portal({"crm.duplicate.findbycomm": [{"result": {"CONTACT": [3]}}, {"result": []}]})
    assert _crm(portal).duplicates("maria@example.com", "119") == ["CONTACT 3"]
    assert [c[1]["type"] for c in portal.calls] == ["EMAIL", "PHONE"]


def test_get_deal_maps_fields() -> None:
    portal = Portal(
        {
            "crm.deal.get": [
                {
                    "result": {
                        "ID": "10",
                        "CATEGORY_ID": "0",
                        "STAGE_SEMANTIC_ID": "S",
                        "LEAD_ID": "5",
                        "DATE_CREATE": "2026-09-20T09:00:00-03:00",
                        DEAL_CODE: "REC123",
                    }
                }
            ]
        }
    )
    deal = _crm(portal).get_deal(10)
    assert deal is not None
    assert (deal.category, deal.semantic, deal.lead_id) == (0, "S", 5)
    assert (deal.referral_id, deal.created_on) == ("REC123", date(2026, 9, 20))


def test_deals_with_code_filter_pipeline_and_date_and_refilter_client_side() -> None:
    rows = [
        {"ID": "1", "CATEGORY_ID": "0", "DATE_CREATE": "2026-09-10", DEAL_CODE: "A"},
        {"ID": "2", "CATEGORY_ID": "0", "DATE_CREATE": "2026-05-10", DEAL_CODE: "V"},
        {"ID": "3", "CATEGORY_ID": "11", "DATE_CREATE": "2026-09-10", DEAL_CODE: "X"},
    ]
    portal = Portal({"crm.deal.list": [{"result": rows}]})
    deals = _crm(portal).deals_with_referral(frozenset({0}), date(2026, 9, 1))
    assert [d.id for d in deals] == [1]
    assert portal.calls[0][1]["filter"] == {
        f"!{DEAL_CODE}": "",
        "@CATEGORY_ID": [0],
        ">=DATE_CREATE": "2026-09-01",
    }


def test_copies_code_to_deal_without_posting_to_the_feed() -> None:
    portal = Portal({"crm.deal.update": [{"result": True}]})
    _crm(portal).write_referral_on_deal(10, "REC123")
    [(method, body)] = portal.calls
    assert method == "crm.deal.update"
    assert body["fields"] == {DEAL_CODE: "REC123"}
    assert body["params"] == {"REGISTER_SONET_EVENT": "N"}


def test_get_lead_reads_code_and_creation_date() -> None:
    portal = Portal(
        {
            "crm.lead.get": [
                {
                    "result": {
                        "ID": "5",
                        "STATUS_SEMANTIC_ID": "S",
                        "DATE_CREATE": "2026-09-28T10:15:00-03:00",
                        CODE: "REC123",
                    }
                }
            ]
        }
    )
    assert _crm(portal).get_lead(5) == Lead(5, "REC123", "S", date(2026, 9, 28))


def test_missing_deal_becomes_none() -> None:
    portal = Portal({"crm.deal.get": [{"error": "", "error_description": "Not found"}]})
    assert _crm(portal).get_deal(99) is None


def test_campaign_leads_paginate_and_refilter_client_side() -> None:
    portal = Portal(
        {
            "crm.lead.list": [
                {
                    "result": [
                        {"ID": "1", "DATE_CREATE": "2026-09-10T08:00:00-03:00", CODE: "A"},
                        {"ID": "2", "DATE_CREATE": "2026-09-11T08:00:00-03:00", CODE: ""},
                    ],
                    "next": 50,
                },
                # If Bitrix ignores the date filter, the old lead must not get through.
                {"result": [{"ID": "3", "DATE_CREATE": "2026-06-30T08:00:00-03:00", CODE: "V"}]},
            ]
        }
    )
    leads = _crm(portal).converted_leads_with_referral(date(2026, 9, 1))
    assert [x.id for x in leads] == [1]
    assert portal.calls[0][1]["filter"] == {
        "STATUS_SEMANTIC_ID": "S",
        f"!{CODE}": "",
        ">=DATE_CREATE": "2026-09-01",
    }
    assert [c[1]["start"] for c in portal.calls] == [0, 50]


def test_retries_on_rate_limit() -> None:
    portal = Portal({"crm.lead.list": [{"error": "QUERY_LIMIT_EXCEEDED"}, {"result": []}]})
    assert _crm(portal).find_lead_by_referral("X") is None
    assert len(portal.calls) == 2


def test_bitrix_error_becomes_integration_error() -> None:
    portal = Portal({"crm.lead.add": [{"error": "ACCESS_DENIED", "error_description": "no"}]})
    with pytest.raises(IntegrationError, match="ACCESS_DENIED"):
        _crm(portal, source_id="X").create_lead(NewLead("T", "N", "S", "", "", "", "R"))


def test_referral_ids_that_already_have_a_lead() -> None:
    rows = [
        {"ID": "1", "DATE_CREATE": "2026-09-28T10:00:00-03:00", CODE: "A"},
        {"ID": "2", "DATE_CREATE": "2026-09-28T10:00:00-03:00", CODE: ""},
    ]
    portal = Portal({"crm.lead.list": [{"result": rows}]})
    assert _crm(portal).referrals_with_lead(date(2026, 9, 1)) == {"A"}
    assert portal.calls[0][1]["filter"] == {f"!{CODE}": "", ">=DATE_CREATE": "2026-09-01"}


def test_lead_link_on_the_portal() -> None:
    assert _crm(Portal({})).lead_link(7) == "https://example.bitrix24.com/crm/lead/details/7/"


def test_notifies_the_configured_user() -> None:
    portal = Portal({"im.notify.system.add": [{"result": 1}]})
    _crm(portal, notify_user_id="42").notify("hi")
    assert portal.calls == [("im.notify.system.add", {"USER_ID": "42", "MESSAGE": "hi"})]


def test_without_configured_user_does_not_notify() -> None:
    portal = Portal({})
    _crm(portal).notify("hi")
    assert portal.calls == []


def test_notify_failure_does_not_raise() -> None:
    portal = Portal({"im.notify.system.add": [{"error": "ACCESS_DENIED"}]})
    _crm(portal, notify_user_id="42").notify("hi")


def test_lead_without_student_name_omits_the_field() -> None:
    portal = Portal({"crm.lead.add": [{"result": 1}]})
    _crm(portal, source_id="X").create_lead(NewLead("T", "N", "S", "", "", "", "R"))
    assert STUDENT_LEAD not in portal.calls[0][1]["fields"]


def test_reads_student_name_from_lead_and_deal() -> None:
    portal = Portal(
        {
            "crm.lead.get": [
                {"result": {"ID": "5", "DATE_CREATE": "2026-09-28", STUDENT_LEAD: ["A"]}}
            ],
            "crm.deal.get": [
                {"result": {"ID": "9", "DATE_CREATE": "2026-09-28", STUDENT_DEAL: "B"}}
            ],
        }
    )
    crm = _crm(portal)
    lead = crm.get_lead(5)
    deal = crm.get_deal(9)
    assert lead is not None and lead.student_names == ("A",)
    assert deal is not None and deal.student_names == ("B",)


def test_writes_student_name_on_deal() -> None:
    portal = Portal({"crm.deal.update": [{"result": True}]})
    _crm(portal).write_student_names_on_deal(10, ("Pedro",))
    assert portal.calls[0][1]["fields"] == {STUDENT_DEAL: ["Pedro"]}
