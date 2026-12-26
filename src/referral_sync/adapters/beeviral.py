"""Adapter for the Beeviral referral platform, API v2.

Public reference: https://documenter.getpostman.com/view/37977574/2sAXjJ6t5A
Field names (`SIGLA_STATUS`, `PARTICIPANT`, `ADDITIONAL_FIELD`...) are the platform's own.
"""

import json
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import httpx

from referral_sync.domain.referral import STUDENT_NAME_KEYS, Referral, student_names_from
from referral_sync.domain.status import PlatformStatus
from referral_sync.ports import IntegrationError, ListedReferral, PlatformReferral, ReferralNotFound

log = logging.getLogger(__name__)

_PAGE_SIZE = 20  # the API returns at most 20 items per page
_MAX_PAGES = 500


@dataclass(frozen=True, slots=True)
class BeeviralConfig:
    api_token: str
    campaign_token: str
    base_url: str = "https://account.beeviral.app/api/v2"
    student_keys: frozenset[str] = STUDENT_NAME_KEYS


class BeeviralApi:
    def __init__(self, config: BeeviralConfig, client: httpx.Client | None = None) -> None:
        self._c = config
        self._http = client or httpx.Client(timeout=20)
        self._base = config.base_url.rstrip("/")

    def get_referral(self, referral_id: str) -> PlatformReferral:
        body = self._request(
            "GET",
            "/Recommendation",
            # id + campaign_token: an ID from another campaign comes back empty.
            params={
                "filter": json.dumps({"id": referral_id, "campaign_token": self._c.campaign_token}),
                "limit": "1",
                "page": "1",
            },
        )
        records = _results(body)
        if not records:
            raise ReferralNotFound(referral_id)
        record = records[0]
        participant = record.get("PARTICIPANT") or {}
        participant_id = str(participant.get("ID") or "").strip()
        if not participant_id:
            raise IntegrationError(f"platform: referral {referral_id} has no participant")
        return PlatformReferral(
            participant_id=participant_id,
            status=_status(record),
            canonical_id=str(record.get("ID") or referral_id).strip(),
        )

    def list_campaign_referrals(self) -> list[ListedReferral]:
        items: list[ListedReferral] = []
        for page in range(1, _MAX_PAGES + 1):
            records = _results(
                self._request(
                    "GET",
                    "/Recommendation",
                    params={
                        "filter": json.dumps({"campaign_token": self._c.campaign_token}),
                        "limit": str(_PAGE_SIZE),
                        "page": str(page),
                        "sort": "asc",
                    },
                )
            )
            items += [
                ListedReferral(self._referral(r), _status(r), _timestamp(r.get("CREATION")))
                for r in records
            ]
            if len(records) < _PAGE_SIZE:
                break
        return items

    def _referral(self, r: dict[str, Any]) -> Referral:
        """The GET does not include the referrer's email or phone, only the participant name."""

        def txt(value: object) -> str:
            return " ".join(str(value or "").split())

        participant = r.get("PARTICIPANT") or {}
        campaign = r.get("CAMPAIGN") or {}
        return Referral(
            referral_id=txt(r.get("ID")),
            campaign_token=self._c.campaign_token,
            campaign_name=txt(campaign.get("NAME")),
            channel=txt(r.get("CHANNEL")),
            referred_name=txt(r.get("NAME")),
            referred_email=txt(r.get("EMAIL")),
            referred_phone=txt(r.get("PHONE")),
            referred_message=txt(r.get("MESSAGE")),
            referred_content="",
            referrer_name=txt(participant.get("NAME")),
            referrer_email="",
            referrer_phone="",
            student_names=student_names_from(r.get("ADDITIONAL_FIELD"), self._c.student_keys),
        )

    def update_status(self, referral_id: str, participant_id: str, status: PlatformStatus) -> str:
        body = self._request(
            "PUT",
            f"/Recommendation/{referral_id}",
            json={
                "CAMPAIGN_TOKEN": self._c.campaign_token,
                "RECOMMENDATION": {
                    "STATUS": status.value,
                    "ASSOCIATE_PARTICIPANT": {"ID": participant_id},
                },
            },
        )
        # 2xx means accepted. The response does not always carry the queue "ID";
        # confirmation comes from SIGLA_STATUS on the next lookup.
        return str(body.get("ID") or "") if isinstance(body, dict) else ""

    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        try:
            response = self._http.request(
                method, self._base + path, headers={"x-token-beeviral": self._c.api_token}, **kwargs
            )
        except httpx.HTTPError as error:
            raise IntegrationError(f"platform {method} {path}: {type(error).__name__}") from error
        if response.status_code == 401:
            raise IntegrationError("platform: invalid API token (401)")
        if response.status_code == 400 and "- id" in response.text:
            # Code outside the platform's ID format (for example an old numeric coupon).
            raise ReferralNotFound("id in invalid format")
        if response.status_code >= 300:
            raise IntegrationError(f"platform {method} {path}: HTTP {response.status_code}")
        try:
            return response.json()
        except ValueError as error:
            raise IntegrationError(f"platform {method} {path}: response is not JSON") from error


def _results(body: Any) -> list[dict[str, Any]]:
    """The listing comes as `[{"Result": [...]}]`; `{"Result": [...]}` is accepted too."""
    if isinstance(body, list):
        body = body[0] if body else {}
    if not isinstance(body, dict):
        return []
    records = body.get("Result") or []
    return [r for r in records if isinstance(r, dict)]


def _status(record: dict[str, Any]) -> str:
    return str(record.get("SIGLA_STATUS") or record.get("STATUS") or "").strip()


def _timestamp(value: object) -> datetime | None:
    """`CREATION` is ISO with milliseconds (`2026-09-24T14:21:05.123`)."""
    try:
        return datetime.fromisoformat(str(value or "").strip())
    except ValueError:
        return None
