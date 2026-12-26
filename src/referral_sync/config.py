"""Configuration from the environment only (a secret manager in production). See `.env.example`."""

import os
from dataclasses import dataclass
from datetime import date

from referral_sync.adapters.beeviral import BeeviralConfig
from referral_sync.adapters.bitrix import BitrixConfig
from referral_sync.domain.status import SyncPolicy


class InvalidConfig(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class Config:
    bitrix: BitrixConfig
    beeviral: BeeviralConfig
    policy: SyncPolicy
    categories: frozenset[int]
    campaign_start: date
    student_keys: frozenset[str]
    title_prefix: str
    platform_webhook_secret: str
    bitrix_event_token: str
    task_token: str


def load(env: dict[str, str] | None = None) -> Config:
    e = dict(os.environ) if env is None else env

    def required(key: str) -> str:
        value = e.get(key, "").strip()
        if not value:
            raise InvalidConfig(f"missing required environment variable: {key}")
        return value

    def optional(key: str, default: str = "") -> str:
        return e.get(key, default).strip()

    def flag(key: str) -> bool:
        return optional(key, "false").lower() in {"1", "true", "yes"}

    try:
        categories = frozenset(int(x) for x in optional("BITRIX_DEAL_CATEGORIES", "0").split(","))
    except ValueError as error:
        raise InvalidConfig("BITRIX_DEAL_CATEGORIES must be a list of integers") from error

    try:
        start = date.fromisoformat(optional("CAMPAIGN_START", "2026-09-01"))
    except ValueError as error:
        raise InvalidConfig("CAMPAIGN_START must be YYYY-MM-DD") from error

    student_keys = frozenset(
        k.strip().lower()
        for k in optional("REFERRAL_STUDENT_NAME_FIELDS", "Student name,1001").split(",")
        if k.strip()
    )

    return Config(
        bitrix=BitrixConfig(
            webhook_url=required("BITRIX_WEBHOOK_URL"),
            lead_referral_field=optional("BITRIX_LEAD_REFERRAL_FIELD", "UF_CRM_REFERRAL_CODE"),
            deal_referral_field=optional("BITRIX_DEAL_REFERRAL_FIELD", "UF_CRM_DEAL_REFERRAL_CODE"),
            source_name=optional("BITRIX_LEAD_SOURCE_NAME", "Referral program"),
            source_id=optional("BITRIX_LEAD_SOURCE_ID"),
            notify_user_id=optional("BITRIX_NOTIFY_USER_ID"),
            lead_student_field=optional("BITRIX_LEAD_STUDENT_FIELD", "UF_CRM_STUDENT_NAME"),
            deal_student_field=optional("BITRIX_DEAL_STUDENT_FIELD", "UF_CRM_DEAL_STUDENT_NAME"),
        ),
        beeviral=BeeviralConfig(
            api_token=required("REFERRAL_API_TOKEN"),
            campaign_token=required("REFERRAL_CAMPAIGN_TOKEN"),
            base_url=optional("REFERRAL_BASE_URL", "https://account.beeviral.app/api/v2"),
            student_keys=student_keys,
        ),
        policy=SyncPolicy(sync_lost=flag("SYNC_LOST"), sync_negotiation=flag("SYNC_NEGOTIATION")),
        categories=categories,
        campaign_start=start,
        student_keys=student_keys,
        title_prefix=optional("TITLE_PREFIX", "REFERRAL-"),
        platform_webhook_secret=required("REFERRAL_WEBHOOK_SECRET"),
        # Optional: without the outbound CRM webhook, the 15-minute sweep handles the return sync.
        bitrix_event_token=optional("BITRIX_EVENT_TOKEN"),
        task_token=required("TASK_TOKEN"),
    )
