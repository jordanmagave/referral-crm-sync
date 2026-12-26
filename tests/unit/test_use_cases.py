from datetime import date, datetime, timedelta

import pytest

from referral_sync.domain.referral import parse_referrals
from referral_sync.domain.status import PlatformStatus, SyncPolicy
from referral_sync.ports import Deal, Lead, ListedReferral, PlatformReferral
from referral_sync.use_cases.import_referrals import ImportReferrals, ReconcileForward
from referral_sync.use_cases.reconcile import Reconcile
from referral_sync.use_cases.register_referral import RegisterReferral, UnknownCampaign
from referral_sync.use_cases.sync_deal import Outcome, SyncDeal
from tests.fakes import TODAY, FakeCrm, FakeNotifier, FakePlatform, platform_referral
from tests.unit.test_referral import PAYLOAD

[REFERRAL] = parse_referrals([PAYLOAD])
CONVERSION_ONLY = SyncPolicy(sync_lost=False, sync_negotiation=False)
ENROLLMENT_PIPELINE = frozenset({0})


def _register(crm: FakeCrm, token: str = "campaign-token") -> RegisterReferral:
    return RegisterReferral(crm, title_prefix="REFERRAL-", campaign_token=token)


# --- Platform -> CRM --------------------------------------------------------------


def test_creates_lead_with_standard_title_and_referral_id() -> None:
    crm = FakeCrm()
    lead_id, created = _register(crm).run(REFERRAL)

    assert created
    lead = crm.created[lead_id]
    assert lead.title == "REFERRAL-MARIA SOUZA"
    assert lead.referral_id == "REC123"
    assert (lead.first_name, lead.last_name) == ("maria", "da conceição souza")
    assert lead.phone == "(11) 99999-0000"
    assert "Carlos Pereira" in lead.comments
    assert "Interested in 6th grade" in lead.comments


def test_lead_carries_the_student_name() -> None:
    payload = {**PAYLOAD, "additional_field_referral": '[{"FIELD": "1001", "VALUE": "Pedro"}]'}
    [r] = parse_referrals([payload])
    crm = FakeCrm()
    lead_id, _ = _register(crm).run(r)
    assert crm.created[lead_id].student_names == ("Pedro",)


def test_repeated_webhook_does_not_duplicate_the_lead() -> None:
    crm = FakeCrm()
    first, _ = _register(crm).run(REFERRAL)
    second, created = _register(crm).run(REFERRAL)
    assert (second, created) == (first, False)
    assert len(crm.created) == 1


def test_refuses_referral_from_another_campaign() -> None:
    with pytest.raises(UnknownCampaign):
        _register(FakeCrm(), token="other-campaign").run(REFERRAL)


def test_without_configured_token_accepts_any_campaign() -> None:
    _, created = _register(FakeCrm(), token="").run(REFERRAL)
    assert created


def test_warns_about_contact_already_in_the_crm() -> None:
    crm = FakeCrm(existing_contacts={"maria@example.com": ["CONTACT 7"]})
    lead_id, _ = _register(crm).run(REFERRAL)
    assert "CONTACT 7" in crm.created[lead_id].comments


def test_warns_about_suspected_self_referral() -> None:
    [selfref] = parse_referrals([{**PAYLOAD, "ds_email_referral": "carlos@example.com"}])
    crm = FakeCrm()
    lead_id, _ = _register(crm).run(selfref)
    assert "self-referral" in crm.created[lead_id].comments


# --- Canonical ID: webhook and API encode the same ID differently -----------------


def _with_platform(crm: FakeCrm, platform: FakePlatform) -> RegisterReferral:
    return RegisterReferral(crm, "REFERRAL-", "campaign-token", platform)


def test_webhook_stores_the_canonical_api_id() -> None:
    crm = FakeCrm()
    platform = FakePlatform(referrals={"CANON": platform_referral()}, aliases={"REC123": "CANON"})
    lead_id, _ = _with_platform(crm, platform).run(REFERRAL)  # REFERRAL arrives as REC123
    assert crm.created[lead_id].referral_id == "CANON"


def test_same_person_under_another_alias_does_not_duplicate() -> None:
    crm = FakeCrm()
    platform = FakePlatform(
        referrals={"CANON": platform_referral()}, aliases={"REC123": "CANON", "OTHER": "CANON"}
    )
    first, _ = _with_platform(crm, platform).run(REFERRAL)
    [other] = parse_referrals([{**PAYLOAD, "id_recommendation": "OTHER"}])
    second, created = _with_platform(crm, platform).run(other)
    assert (second, created) == (first, False)


def test_platform_down_during_webhook_stores_the_received_id() -> None:
    # The lead must not be lost; the return sync accepts any alias and the sweep translates later.
    crm = FakeCrm()
    lead_id, created = _with_platform(crm, FakePlatform(down=True)).run(REFERRAL)
    assert created
    assert crm.created[lead_id].referral_id == "REC123"


def test_sweep_recognizes_lead_stored_with_an_alias() -> None:
    crm = FakeCrm(leads={64755: Lead(64755, "zdj@", "F", TODAY)})  # webhook lead, alias code
    platform = FakePlatform(
        referrals={"dJGCxq": platform_referral()},
        aliases={"zdj@": "dJGCxq"},
        campaign=[_item("dJGCxq")],
    )
    r = ImportReferrals(platform, crm, _with_platform(crm, platform), START).run(apply=True)
    assert r.counts == {"already_has_lead": 1}
    assert crm.created == {}


def test_sweep_does_not_look_up_codes_that_already_match() -> None:
    crm = FakeCrm(leads={1: Lead(1, "A", "P", TODAY)})
    platform = FakePlatform(campaign=[_item("A")])
    ImportReferrals(platform, crm, _with_platform(crm, platform), START).run(apply=True)
    assert platform.lookups == 0


# --- CRM -> platform --------------------------------------------------------------
# The ID comes from the deal's code or, when empty, from the originating lead's code.
# What was already converted is read on the platform itself (SIGLA_STATUS).

START = date(2026, 9, 1)  # sweep window
OLD = date(2026, 6, 30)


def _lead(id_: int = 5, referral_id: str = "REC123", created: date = TODAY) -> Lead:
    return Lead(id_, referral_id, "S", created)


def _deal(semantic: str = "S", **kw: object) -> Deal:
    base: dict[str, object] = {
        "id": 10,
        "category": 0,
        "semantic": semantic,
        "lead_id": 5,
        "referral_id": "",
        "created_on": TODAY,
    }
    base.update(kw)
    return Deal(**base)  # type: ignore[arg-type]


def _crm_with(*deals: Deal, leads: tuple[Lead, ...] = (_lead(),)) -> FakeCrm:
    return FakeCrm(leads={x.id: x for x in leads}, deals={d.id: d for d in deals})


def _platform(**referrals: PlatformReferral) -> FakePlatform:
    return FakePlatform(referrals=dict(referrals) or {"REC123": platform_referral()})


def _sync(crm: FakeCrm, platform: FakePlatform) -> SyncDeal:
    return SyncDeal(crm, platform, CONVERSION_ONLY, ENROLLMENT_PIPELINE)


def test_won_deal_converts_via_lead_code_and_copies_it_to_the_deal() -> None:
    crm = _crm_with(_deal("S"))
    platform = _platform()

    assert _sync(crm, platform).run(10) is Outcome.SENT
    assert platform.sent == [("REC123", "P9", PlatformStatus.CONVERTED)]
    assert crm.deals[10].referral_id == "REC123"  # sales sees the code on the deal


def test_deal_code_works_even_without_a_lead() -> None:
    crm = _crm_with(_deal("S", lead_id=None, referral_id="REC123"), leads=())
    assert _sync(crm, _platform()).run(10) is Outcome.SENT
    assert crm.deal_writes == 0


def test_already_converted_on_platform_is_not_resent() -> None:
    crm = _crm_with(_deal("S", referral_id="REC123"))
    platform = _platform(REC123=platform_referral(status="Convertido"))
    assert _sync(crm, platform).run(10) is Outcome.ALREADY_SYNCED
    assert platform.sent == []


def test_second_pass_does_not_resend() -> None:
    crm = _crm_with(_deal("S"))
    platform = _platform()
    _sync(crm, platform).run(10)
    assert _sync(crm, platform).run(10) is Outcome.ALREADY_SYNCED
    assert len(platform.sent) == 1


def test_deal_in_progress_neither_looks_up_nor_sends() -> None:
    crm = _crm_with(_deal("P"))
    platform = FakePlatform(down=True)  # a lookup would raise
    assert _sync(crm, platform).run(10) is Outcome.NOTHING_TO_SEND


def test_ignores_pipeline_outside_configuration() -> None:
    crm = _crm_with(_deal("S", category=5))
    assert _sync(crm, _platform()).run(10) is Outcome.OUTSIDE_PIPELINE


def test_no_code_on_deal_or_lead() -> None:
    crm = _crm_with(_deal("S"), leads=(_lead(referral_id=""),))
    assert _sync(crm, _platform()).run(10) is Outcome.NO_REFERRAL


def test_missing_deal() -> None:
    assert _sync(FakeCrm(), FakePlatform()).run(99) is Outcome.NOT_FOUND


# Campaign lock: code fields also hold IDs from earlier campaigns. Only what the platform
# confirms belongs to the configured campaign is synced back (id + campaign_token filter).


def test_code_from_a_previous_campaign_never_goes_back() -> None:
    crm = _crm_with(_deal("S", referral_id="REC-OLD"), leads=(_lead(created=OLD),))
    platform = _platform()  # only knows REC123
    assert _sync(crm, platform).run(10) is Outcome.OUTSIDE_CAMPAIGN
    assert platform.sent == []


def test_code_that_is_not_a_platform_referral() -> None:
    crm = _crm_with(_deal("S", lead_id=None, referral_id="123456"), leads=())
    assert _sync(crm, _platform()).run(10) is Outcome.OUTSIDE_CAMPAIGN


def test_old_deal_reopened_with_a_campaign_referral_converts() -> None:
    # No date lock: a deal older than the campaign revived by a current referral counts.
    crm = _crm_with(_deal("S", lead_id=None, referral_id="REC123", created_on=OLD), leads=())
    assert _sync(crm, _platform()).run(10) is Outcome.SENT


def test_platform_down() -> None:
    crm = _crm_with(_deal("S", referral_id="REC123"))
    assert _sync(crm, FakePlatform(down=True)).run(10) is Outcome.ERROR


# --- Reconciliation (safety net for the CRM event) --------------------------------


def test_reconciliation_merges_campaign_leads_and_deals_with_code() -> None:
    crm = _crm_with(
        _deal("S", id=10, lead_id=1),  # code only on the lead
        _deal("S", id=11, lead_id=None, referral_id="REC-B"),  # code only on the deal
        _deal("S", id=12, lead_id=3, referral_id="REC-C"),  # already converted
        _deal("P", id=13, lead_id=4),  # in progress
        _deal("S", id=14, lead_id=6),  # old-campaign code: platform does not find it
        leads=(_lead(1, "REC-A"), _lead(3, "REC-C"), _lead(4, "REC-D"), _lead(6, "REC-OLD")),
    )
    platform = _platform(
        **{
            "REC-A": platform_referral(),
            "REC-B": platform_referral(),
            "REC-C": platform_referral(status="Convertido"),
            "REC-D": platform_referral(),
        }
    )

    counts = Reconcile(crm, _sync(crm, platform), ENROLLMENT_PIPELINE, START).run()

    assert sorted(i for i, _, _ in platform.sent) == ["REC-A", "REC-B"]
    assert counts[Outcome.SENT] == 2
    assert counts[Outcome.ALREADY_SYNCED] == 1
    assert counts[Outcome.OUTSIDE_CAMPAIGN] == 1


# --- Forward sweep: active campaign referrals without a lead -----------------------

NOW = datetime(2026, 9, 28, 15, 0)


def _item(id_: str, status: str = "Indicado", created: datetime | None = None) -> ListedReferral:
    [r] = parse_referrals([{**PAYLOAD, "id_recommendation": id_, "nm_referral": "Ana Lima"}])
    return ListedReferral(r, status, created or datetime(2026, 9, 24, 14, 21))


def _importer(crm: FakeCrm, platform: FakePlatform) -> ImportReferrals:
    return ImportReferrals(platform, crm, _register(crm), START)


def test_imports_only_active_referrals_without_duplicating() -> None:
    crm = FakeCrm()
    platform = FakePlatform(
        campaign=[
            _item("R1"),
            _item("R2", "EmNegociacao"),
            _item("R3", "Inativo"),
            _item("R4", "Convertido"),
            _item("R5", "Perdido"),
            _item("R6", created=datetime(2026, 8, 12, 15, 11)),  # before the start: still counts
        ]
    )
    first = _importer(crm, platform).run(apply=True)
    assert first.counts == {"created": 3, "skipped_status": 3}
    assert sorted(x.referral_id for x in crm.created.values()) == ["R1", "R2", "R6"]
    assert len(first.created_leads) == 3

    second = _importer(crm, platform).run(apply=True)
    assert second.counts == {"already_has_lead": 3, "skipped_status": 3}
    assert second.created_leads == []


def test_dry_run_creates_nothing() -> None:
    crm = FakeCrm()
    platform = FakePlatform(campaign=[_item("R1")])
    assert _importer(crm, platform).run(apply=False).counts == {"to_create": 1}
    assert crm.created == {}


def test_grace_period_leaves_recent_referrals_to_the_webhook() -> None:
    # Avoids the webhook-vs-sweep race creating the same lead twice.
    crm = FakeCrm()
    platform = FakePlatform(campaign=[_item("R1", created=NOW - timedelta(minutes=3))])
    r = _importer(crm, platform).run(apply=True, now=NOW)
    assert r.counts == {"in_grace_period": 1}


def test_forward_sweep_reports_what_the_webhook_missed() -> None:
    crm = FakeCrm()
    platform = FakePlatform(campaign=[_item("R1"), _item("R2")])
    notifier = FakeNotifier()

    counts = ReconcileForward(_importer(crm, platform), crm, notifier).run(NOW)

    assert counts == {"created": 2}
    [message] = notifier.messages
    assert "2 active referral(s)" in message
    assert "deleted lead" in message  # a deleted lead also makes the sweep recreate it
    assert "https://portal/crm/lead/details/101/" in message
    assert "Ana" not in message  # no personal data in the notification


def test_forward_sweep_without_news_does_not_notify() -> None:
    crm = FakeCrm()
    platform = FakePlatform(campaign=[_item("R1", "Inativo")])
    notifier = FakeNotifier()
    ReconcileForward(_importer(crm, platform), crm, notifier).run(NOW)
    assert notifier.messages == []


# --- Student name on the deal: CRM conversion usually copies it; the sweep fills gaps


def test_sweep_fills_empty_student_name_on_deal() -> None:
    crm = _crm_with(
        _deal("P", id=10, lead_id=1),
        _deal("P", id=11, lead_id=2, student_names=("Typed By Sales",)),
        leads=(
            Lead(1, "REC-A", "S", TODAY, student_names=("Pedro",)),
            Lead(2, "REC-B", "S", TODAY, student_names=("Pedro",)),
        ),
    )
    Reconcile(crm, _sync(crm, _platform()), ENROLLMENT_PIPELINE, START).run()
    assert crm.deals[10].student_names == ("Pedro",)
    assert crm.deals[11].student_names == ("Typed By Sales",)  # never overwrites sales
