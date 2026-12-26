"""Forward sync by sweep: active campaign referrals that still have no lead become leads.

Covers the initial load (referrals created before the webhook existed) and lost webhooks,
since the platform does not document redelivery. Idempotent on the referral ID.
"""

from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from referral_sync.domain.status import PlatformStatus
from referral_sync.ports import Crm, Notifier, ReferralNotFound, ReferralPlatform
from referral_sync.use_cases.register_referral import RegisterReferral

# Only what sales can still work on; converted, lost or inactive referrals never become leads.
ACTIVE = {PlatformStatus.REFERRED.value, PlatformStatus.IN_NEGOTIATION.value}
# Referrals newer than this are left to the webhook (avoids creating the same lead twice).
GRACE_PERIOD = timedelta(minutes=10)


@dataclass
class ImportResult:
    counts: dict[str, int] = field(default_factory=dict)
    created_leads: list[int] = field(default_factory=list)


class ImportReferrals:
    def __init__(
        self,
        platform: ReferralPlatform,
        crm: Crm,
        register: RegisterReferral,
        campaign_start: date,
    ) -> None:
        self._platform = platform
        self._crm = crm
        self._register = register
        self._start = campaign_start

    def run(self, apply: bool, now: datetime | None = None) -> ImportResult:
        """`now` turns the grace period on (sweep); the manual initial load runs without it."""
        items = self._platform.list_campaign_referrals()
        with_lead = self._canonical(
            self._crm.referrals_with_lead(self._start),
            {i.referral.referral_id for i in items},
        )
        counts: Counter[str] = Counter()
        created: list[int] = []
        for item in items:
            if item.status not in ACTIVE:
                counts["skipped_status"] += 1
            elif item.referral.referral_id in with_lead:
                counts["already_has_lead"] += 1
            elif (
                now
                and item.created_at
                and item.created_at.replace(tzinfo=None) > now - GRACE_PERIOD
            ):
                counts["in_grace_period"] += 1
            elif not apply:
                counts["to_create"] += 1
            else:
                lead_id, was_created = self._register.run(item.referral)
                counts["created" if was_created else "already_has_lead"] += 1
                if was_created:
                    created.append(lead_id)
        return ImportResult(dict(counts), created)

    def _canonical(self, codes: set[str], api_ids: set[str]) -> set[str]:
        """A code that does not match the listing may be the same ID encoded differently
        (lead created by the webhook): translate it through the API. Only mismatches are queried."""
        result = codes & api_ids
        for code in codes - api_ids:
            try:
                result.add(self._platform.get_referral(code).canonical_id or code)
            except ReferralNotFound:
                continue  # code from another campaign, or not a platform referral at all
        return result


class ReconcileForward:
    """Runs in the 15-minute sweep and tells the owner what the webhook missed."""

    def __init__(self, importer: ImportReferrals, crm: Crm, notifier: Notifier) -> None:
        self._importer = importer
        self._crm = crm
        self._notifier = notifier

    def run(self, now: datetime) -> dict[str, int]:
        result = self._importer.run(apply=True, now=now)
        if result.created_leads:
            links = ", ".join(
                f"[URL={self._crm.lead_link(i)}]lead {i}[/URL]" for i in result.created_leads
            )
            self._notifier.notify(
                f"Referral sync: {len(result.created_leads)} active referral(s) on the platform "
                f"had no CRM lead and were created by the sweep: {links}. "
                "Cause: lost webhook or deleted lead. Do not delete referral leads; to discard "
                "one, mark it as unqualified or deactivate the referral on the platform."
            )
        return result.counts
