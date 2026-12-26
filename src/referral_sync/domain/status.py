"""Which status to send back to the referral platform, given the CRM deal stage.

Bitrix24 classifies every stage with `STAGE_SEMANTIC_ID`: P (in progress), S (won), F (lost).
Using the semantic class instead of the stage ID keeps the rule valid in any pipeline.
"""

from dataclasses import dataclass
from enum import StrEnum


class PlatformStatus(StrEnum):
    """Values accepted by `RECOMMENDATION.STATUS` (and returned as `SIGLA_STATUS`) in API v2."""

    REFERRED = "Indicado"
    IN_NEGOTIATION = "EmNegociacao"
    CONVERTED = "Convertido"
    LOST = "Perdido"
    INACTIVE = "Inativo"


@dataclass(frozen=True, slots=True)
class SyncPolicy:
    sync_lost: bool
    sync_negotiation: bool


def desired_status(semantic: str, policy: SyncPolicy) -> PlatformStatus | None:
    """None means nothing to send. By default only conversion goes back (it unlocks rewards)."""
    if semantic == "S":
        return PlatformStatus.CONVERTED
    if semantic == "F" and policy.sync_lost:
        return PlatformStatus.LOST
    if semantic == "P" and policy.sync_negotiation:
        return PlatformStatus.IN_NEGOTIATION
    return None
