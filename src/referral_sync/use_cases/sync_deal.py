"""CRM -> platform: a won deal becomes a converted referral (which unlocks both rewards).

The ID comes from the deal's referral code or, when empty, from the originating lead's code.
Idempotency relies on the state stored on the platform itself (`SIGLA_STATUS`): nothing is
written to the CRM for control, so there is no echo event and no loop.

Campaign lock: referral-code fields also hold IDs from earlier campaigns. The platform lookup
filters by id + campaign_token, so only referrals of the configured campaign are synced.
"""

import logging
from enum import StrEnum

from referral_sync.domain.status import SyncPolicy, desired_status
from referral_sync.ports import Crm, Deal, IntegrationError, ReferralNotFound, ReferralPlatform

log = logging.getLogger(__name__)


class Outcome(StrEnum):
    SENT = "sent"
    ALREADY_SYNCED = "already_synced"
    NOTHING_TO_SEND = "nothing_to_send"
    OUTSIDE_PIPELINE = "outside_pipeline"
    NO_REFERRAL = "no_referral"
    OUTSIDE_CAMPAIGN = "outside_campaign"
    NOT_FOUND = "not_found"
    ERROR = "error"


class SyncDeal:
    def __init__(
        self,
        crm: Crm,
        platform: ReferralPlatform,
        policy: SyncPolicy,
        categories: frozenset[int],
    ) -> None:
        self._crm = crm
        self._platform = platform
        self._policy = policy
        self._categories = categories

    def run(self, deal_id: int) -> Outcome:
        deal = self._crm.get_deal(deal_id)
        if deal is None:
            return Outcome.NOT_FOUND
        if deal.category not in self._categories:
            return Outcome.OUTSIDE_PIPELINE
        # Before any lookup: the event fires on every edit of every deal.
        status = desired_status(deal.semantic, self._policy)
        if status is None:
            return Outcome.NOTHING_TO_SEND

        referral_id = self._referral_id(deal)
        if not referral_id:
            return Outcome.NO_REFERRAL

        try:
            referral = self._platform.get_referral(referral_id)
            if referral.status == status.value:
                return Outcome.ALREADY_SYNCED
            queue = self._platform.update_status(referral_id, referral.participant_id, status)
        except ReferralNotFound:
            log.warning("deal %s: code is not a referral of this campaign", deal.id)
            return Outcome.OUTSIDE_CAMPAIGN
        except IntegrationError as error:
            log.warning("deal %s: failed to send %s: %s", deal.id, status, error)
            return Outcome.ERROR

        log.info("deal %s: referral %s -> %s (queue %s)", deal.id, referral_id, status, queue)
        return Outcome.SENT

    def _referral_id(self, deal: Deal) -> str:
        if deal.referral_id:
            return deal.referral_id
        lead = None if deal.lead_id is None else self._crm.get_lead(deal.lead_id)
        if lead is None or not lead.referral_id:
            return ""
        # Lead conversion does not always copy the code; copying it makes it visible to sales.
        self._crm.write_referral_on_deal(deal.id, lead.referral_id)
        return lead.referral_id
