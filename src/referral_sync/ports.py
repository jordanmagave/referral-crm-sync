"""Ports: every piece of I/O in the use cases goes through these Protocols (fakes in tests/)."""

from dataclasses import dataclass
from datetime import date, datetime
from typing import Protocol

from referral_sync.domain.referral import Referral
from referral_sync.domain.status import PlatformStatus


@dataclass(frozen=True, slots=True)
class NewLead:
    title: str
    first_name: str
    last_name: str
    email: str
    phone: str
    comments: str
    referral_id: str
    student_names: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Lead:
    id: int
    referral_id: str
    semantic: str
    created_on: date
    student_names: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Deal:
    id: int
    category: int
    semantic: str
    lead_id: int | None
    referral_id: str
    created_on: date
    student_names: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class PlatformReferral:
    """Referral state on the platform: the source of truth for whether the sync already ran."""

    participant_id: str
    status: str
    # The platform encodes the same ID differently per channel (webhook vs API): API form.
    canonical_id: str = ""


@dataclass(frozen=True, slots=True)
class ListedReferral:
    """Item of the campaign listing: the referral, its current status and creation time."""

    referral: Referral
    status: str
    created_at: datetime | None


class IntegrationError(RuntimeError):
    """Communication failure or unexpected response from an external system."""


class ReferralNotFound(IntegrationError):
    """The code is not a referral of the configured campaign (older campaign, other code)."""


class Crm(Protocol):
    def find_lead_by_referral(self, referral_id: str) -> int | None: ...

    def duplicates(self, email: str, phone: str) -> list[str]:
        """Existing records with the same contact data, such as 'LEAD 12' / 'CONTACT 3'."""
        ...

    def create_lead(self, lead: NewLead) -> int: ...

    def get_lead(self, lead_id: int) -> Lead | None: ...

    def get_deal(self, deal_id: int) -> Deal | None: ...

    def write_referral_on_deal(self, deal_id: int, referral_id: str) -> None: ...

    def write_student_names_on_deal(self, deal_id: int, names: tuple[str, ...]) -> None: ...

    def converted_leads_with_referral(self, since: date) -> list[Lead]:
        """Converted leads created since `since` that carry a referral ID."""
        ...

    def deals_of_lead(self, lead_id: int) -> list[Deal]: ...

    def deals_with_referral(self, categories: frozenset[int], since: date) -> list[Deal]:
        """Deals in the given pipelines, created since `since`, with the referral code filled."""
        ...

    def referrals_with_lead(self, since: date) -> set[str]:
        """Referral IDs that already have a lead created since `since` (one listing call)."""
        ...

    def lead_link(self, lead_id: int) -> str: ...


class Notifier(Protocol):
    def notify(self, message: str) -> None:
        """Warns the integration owner. Never raises: notifying is secondary."""
        ...


class ReferralPlatform(Protocol):
    def get_referral(self, referral_id: str) -> PlatformReferral:
        """Only within the configured campaign; outside it raises ReferralNotFound."""
        ...

    def list_campaign_referrals(self) -> list[ListedReferral]:
        """Every referral of the campaign, with status (`SIGLA_STATUS`) and creation time."""
        ...

    def update_status(self, referral_id: str, participant_id: str, status: PlatformStatus) -> str:
        """Returns the ID of the platform's asynchronous processing queue item."""
        ...
