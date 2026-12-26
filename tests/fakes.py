"""In-memory fakes for the ports."""

from dataclasses import dataclass, field, replace
from datetime import date

from referral_sync.domain.status import PlatformStatus
from referral_sync.ports import (
    Deal,
    IntegrationError,
    Lead,
    ListedReferral,
    NewLead,
    PlatformReferral,
    ReferralNotFound,
)

TODAY = date(2026, 9, 28)


@dataclass
class FakeCrm:
    leads: dict[int, Lead] = field(default_factory=dict)
    created: dict[int, NewLead] = field(default_factory=dict)
    deals: dict[int, Deal] = field(default_factory=dict)
    existing_contacts: dict[str, list[str]] = field(default_factory=dict)
    deal_writes: int = 0
    _next: int = 100

    def find_lead_by_referral(self, referral_id: str) -> int | None:
        for lead in self.leads.values():
            if lead.referral_id == referral_id:
                return lead.id
        return None

    def duplicates(self, email: str, phone: str) -> list[str]:
        return self.existing_contacts.get(email, []) + self.existing_contacts.get(phone, [])

    def create_lead(self, lead: NewLead) -> int:
        self._next += 1
        self.created[self._next] = lead
        self.leads[self._next] = Lead(self._next, lead.referral_id, "P", TODAY)
        return self._next

    def get_lead(self, lead_id: int) -> Lead | None:
        return self.leads.get(lead_id)

    def get_deal(self, deal_id: int) -> Deal | None:
        return self.deals.get(deal_id)

    def write_referral_on_deal(self, deal_id: int, referral_id: str) -> None:
        self.deal_writes += 1
        self.deals[deal_id] = replace(self.deals[deal_id], referral_id=referral_id)

    def write_student_names_on_deal(self, deal_id: int, names: tuple[str, ...]) -> None:
        self.deal_writes += 1
        self.deals[deal_id] = replace(self.deals[deal_id], student_names=names)

    def converted_leads_with_referral(self, since: date) -> list[Lead]:
        return [
            x
            for x in self.leads.values()
            if x.semantic == "S" and x.referral_id and x.created_on >= since
        ]

    def deals_of_lead(self, lead_id: int) -> list[Deal]:
        return [d for d in self.deals.values() if d.lead_id == lead_id]

    def referrals_with_lead(self, since: date) -> set[str]:
        return {
            x.referral_id for x in self.leads.values() if x.referral_id and x.created_on >= since
        }

    def lead_link(self, lead_id: int) -> str:
        return f"https://portal/crm/lead/details/{lead_id}/"

    def deals_with_referral(self, categories: frozenset[int], since: date) -> list[Deal]:
        return [
            d
            for d in self.deals.values()
            if d.referral_id and d.category in categories and d.created_on >= since
        ]


@dataclass
class FakePlatform:
    """`referrals`: only those of the configured campaign (id -> participant and current status)."""

    referrals: dict[str, PlatformReferral] = field(default_factory=dict)
    campaign: list[ListedReferral] = field(default_factory=list)
    # The platform encodes the ID differently per channel (webhook vs API): alias -> canonical.
    aliases: dict[str, str] = field(default_factory=dict)
    lookups: int = 0
    sent: list[tuple[str, str, PlatformStatus]] = field(default_factory=list)
    down: bool = False

    def get_referral(self, referral_id: str) -> PlatformReferral:
        self.lookups += 1
        if self.down:
            raise IntegrationError("platform is down")
        canonical = self.aliases.get(referral_id, referral_id)
        if canonical not in self.referrals:
            raise ReferralNotFound(referral_id)
        return replace(self.referrals[canonical], canonical_id=canonical)

    def list_campaign_referrals(self) -> list[ListedReferral]:
        if self.down:
            raise IntegrationError("platform is down")
        return list(self.campaign)

    def update_status(self, referral_id: str, participant_id: str, status: PlatformStatus) -> str:
        self.sent.append((referral_id, participant_id, status))
        canonical = self.aliases.get(referral_id, referral_id)
        self.referrals[canonical] = replace(self.referrals[canonical], status=status.value)
        return f"QUEUE-{len(self.sent)}"


def platform_referral(participant: str = "P9", status: str = "Indicado") -> PlatformReferral:
    return PlatformReferral(participant, status)


@dataclass
class FakeNotifier:
    messages: list[str] = field(default_factory=list)

    def notify(self, message: str) -> None:
        self.messages.append(message)
