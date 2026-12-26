"""Platform -> CRM: create the `REFERRAL-FIRST LAST` lead, storing the referral ID on it."""

import hmac
import logging
from dataclasses import replace

from referral_sync.domain.referral import Referral, card_title, split_name
from referral_sync.ports import Crm, IntegrationError, NewLead, ReferralNotFound, ReferralPlatform

log = logging.getLogger(__name__)


class UnknownCampaign(ValueError):
    """Webhook from a campaign other than the configured one (another campaign or a forged call)."""


class RegisterReferral:
    def __init__(
        self,
        crm: Crm,
        title_prefix: str,
        campaign_token: str,
        platform: ReferralPlatform | None = None,
    ) -> None:
        self._crm = crm
        self._prefix = title_prefix
        self._token = campaign_token
        self._platform = platform

    def run(self, referral: Referral) -> tuple[int, bool]:
        """Returns (lead id, created now?). Idempotent on the referral ID."""
        if self._token and not hmac.compare_digest(
            referral.campaign_token.encode(), self._token.encode()
        ):
            raise UnknownCampaign(referral.campaign_name or "unnamed")

        received = referral.referral_id
        referral = replace(referral, referral_id=self._canonical_id(received))
        existing = self._crm.find_lead_by_referral(referral.referral_id)
        if existing is None and received != referral.referral_id:
            existing = self._crm.find_lead_by_referral(received)
        if existing is not None:
            log.info("referral %s already has lead %s", referral.referral_id, existing)
            return existing, False

        duplicates = self._crm.duplicates(referral.referred_email, referral.referred_phone)
        first, last = split_name(referral.referred_name)
        lead_id = self._crm.create_lead(
            NewLead(
                title=card_title(referral.referred_name, self._prefix),
                first_name=first,
                last_name=last,
                email=referral.referred_email,
                phone=referral.referred_phone,
                comments=_comments(referral, duplicates),
                referral_id=referral.referral_id,
                student_names=referral.student_names,
            )
        )
        # Labels only (never values): lets us check the webhook's extra-field format.
        log.info(
            "referral %s -> lead %s (referred fields: %s; student name: %s)",
            referral.referral_id,
            lead_id,
            list(referral.referred_field_labels),
            "yes" if referral.student_names else "no",
        )
        return lead_id, True

    def _canonical_id(self, received_id: str) -> str:
        """The webhook and the API encode the same ID differently; store the API form.

        If the platform does not answer, keep the received one: the return sync accepts
        either form and the sweep translates it later. The lead is never lost over this.
        """
        if self._platform is None:
            return received_id
        try:
            return self._platform.get_referral(received_id).canonical_id or received_id
        except ReferralNotFound:
            return received_id
        except IntegrationError as error:
            log.warning("no canonical id for %s: %s", received_id, error)
            return received_id


def _comments(r: Referral, duplicates: list[str]) -> str:
    lines = [
        f"Referral: campaign {r.campaign_name or '-'} (channel {r.channel or '-'})",
        f"Referral ID: {r.referral_id}",
        f"Referred by: {r.referrer_name or '-'} · {r.referrer_phone or '-'} · "
        f"{r.referrer_email or '-'}",
    ]
    if r.referred_message:
        lines.append(f"Message from the referred person: {r.referred_message}")
    if r.referred_content:
        lines.append(f"Additional information: {r.referred_content}")
    if duplicates:
        lines.append("WARNING: contact already exists in the CRM: " + ", ".join(duplicates))
    if r.suspected_self_referral():
        lines.append("WARNING: possible self-referral (same email or phone as the referrer).")
    return "\n".join(lines)
