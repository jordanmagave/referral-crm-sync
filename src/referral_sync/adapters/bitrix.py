"""Bitrix24 adapter over an inbound REST webhook (`crm` scope).

Custom fields are configured, never hard-coded: one "referral code" field on the lead,
one on the deal, and optional multi-value "student name" fields on both.
"""

import html
import logging
import time
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date
from typing import Any, cast

import httpx

from referral_sync.ports import Deal, IntegrationError, Lead, NewLead

log = logging.getLogger(__name__)

_RATE_LIMIT_ERRORS = {"QUERY_LIMIT_EXCEEDED", "OPERATION_TIME_LIMIT"}


@dataclass(frozen=True, slots=True)
class BitrixConfig:
    webhook_url: str
    lead_referral_field: str = "UF_CRM_REFERRAL_CODE"
    deal_referral_field: str = "UF_CRM_DEAL_REFERRAL_CODE"
    lead_student_field: str = "UF_CRM_STUDENT_NAME"
    deal_student_field: str = "UF_CRM_DEAL_STUDENT_NAME"
    source_name: str = "Referral program"  # looked up in crm.status.list (ENTITY_ID=SOURCE)
    source_id: str = ""  # when set, skips the lookup by name
    notify_user_id: str = ""  # who receives warnings (im.notify); empty disables them
    interval: float = 0.35  # about 2 requests per second, the plan's rate limit
    attempts: int = 3


class BitrixCrm:
    def __init__(self, config: BitrixConfig, client: httpx.Client | None = None) -> None:
        self._c = config
        self._http = client or httpx.Client(timeout=20)
        self._base = config.webhook_url.rstrip("/") + "/"
        self._source_id = config.source_id

    # --- Crm port ---------------------------------------------------------------

    def find_lead_by_referral(self, referral_id: str) -> int | None:
        leads = self._call(
            "crm.lead.list",
            {"filter": {self._c.lead_referral_field: referral_id}, "select": ["ID"]},
        )
        return int(leads[0]["ID"]) if leads else None

    def duplicates(self, email: str, phone: str) -> list[str]:
        found: list[str] = []
        for kind, value in (("EMAIL", email), ("PHONE", phone)):
            if not value:
                continue
            result = self._call("crm.duplicate.findbycomm", {"type": kind, "values": [value]})
            if isinstance(result, dict):
                for entity, ids in result.items():
                    found.extend(f"{entity} {i}" for i in ids)
        return sorted(set(found))

    def create_lead(self, lead: NewLead) -> int:
        fields: dict[str, Any] = {
            "TITLE": lead.title,
            "NAME": lead.first_name,
            "LAST_NAME": lead.last_name,
            "STATUS_ID": "NEW",
            "OPENED": "Y",
            "COMMENTS": "<br>".join(html.escape(x) for x in lead.comments.splitlines()),
            self._c.lead_referral_field: lead.referral_id,
        }
        if lead.student_names:
            fields[self._c.lead_student_field] = list(lead.student_names)
        if lead.email:
            fields["EMAIL"] = [{"VALUE": lead.email, "VALUE_TYPE": "HOME"}]
        if lead.phone:
            fields["PHONE"] = [{"VALUE": lead.phone, "VALUE_TYPE": "MOBILE"}]
        # No ASSIGNED_BY_ID: a CRM automation distributes the inbox among the sales team.
        source = self._source()
        if source:
            fields["SOURCE_ID"] = source
        new = self._call(
            "crm.lead.add", {"fields": fields, "params": {"REGISTER_SONET_EVENT": "Y"}}
        )
        return int(new)

    def get_lead(self, lead_id: int) -> Lead | None:
        data = self._get("crm.lead.get", lead_id)
        return None if data is None else self._lead(data)

    def get_deal(self, deal_id: int) -> Deal | None:
        data = self._get("crm.deal.get", deal_id)
        return None if data is None else self._deal(data)

    def write_referral_on_deal(self, deal_id: int, referral_id: str) -> None:
        self._update_deal(deal_id, {self._c.deal_referral_field: referral_id})

    def write_student_names_on_deal(self, deal_id: int, names: tuple[str, ...]) -> None:
        self._update_deal(deal_id, {self._c.deal_student_field: list(names)})

    def converted_leads_with_referral(self, since: date) -> list[Lead]:
        filters = {
            "STATUS_SEMANTIC_ID": "S",
            f"!{self._c.lead_referral_field}": "",
            ">=DATE_CREATE": since.isoformat(),
        }
        select = [
            "ID",
            "STATUS_SEMANTIC_ID",
            "DATE_CREATE",
            self._c.lead_referral_field,
            self._c.lead_student_field,
        ]
        leads = (self._lead(x) for x in self._list("crm.lead.list", filters, select))
        # Filter repeated client-side: if Bitrix ignores a criterion, old leads do not leak in.
        return [x for x in leads if x.referral_id and x.created_on >= since]

    def deals_of_lead(self, lead_id: int) -> list[Deal]:
        return [
            self._deal(x)
            for x in self._list("crm.deal.list", {"LEAD_ID": lead_id}, self._deal_select())
        ]

    def deals_with_referral(self, categories: frozenset[int], since: date) -> list[Deal]:
        filters = {
            f"!{self._c.deal_referral_field}": "",
            "@CATEGORY_ID": sorted(categories),
            ">=DATE_CREATE": since.isoformat(),
        }
        deals = (self._deal(x) for x in self._list("crm.deal.list", filters, self._deal_select()))
        # Client-side refilter: if Bitrix ignores a criterion, old deals do not leak in.
        return [
            d for d in deals if d.referral_id and d.category in categories and d.created_on >= since
        ]

    def referrals_with_lead(self, since: date) -> set[str]:
        filters = {f"!{self._c.lead_referral_field}": "", ">=DATE_CREATE": since.isoformat()}
        select = ["ID", "DATE_CREATE", self._c.lead_referral_field]
        leads = (self._lead(x) for x in self._list("crm.lead.list", filters, select))
        return {x.referral_id for x in leads if x.referral_id}

    def lead_link(self, lead_id: int) -> str:
        url = httpx.URL(self._c.webhook_url)
        return f"{url.scheme}://{url.host}/crm/lead/details/{lead_id}/"

    # --- Notifier port ----------------------------------------------------------

    def notify(self, message: str) -> None:
        if not self._c.notify_user_id:
            return
        try:
            self._call(
                "im.notify.system.add", {"USER_ID": self._c.notify_user_id, "MESSAGE": message}
            )
        except IntegrationError as error:
            log.error("failed to notify on Bitrix: %s", error)

    # --- plumbing ---------------------------------------------------------------

    def _source(self) -> str:
        """Lead source ID, looked up by name once per process."""
        if self._source_id or not self._c.source_name:
            return self._source_id
        target = _normalize(self._c.source_name)
        sources = self._call("crm.status.list", {"filter": {"ENTITY_ID": "SOURCE"}}) or []
        for source in sources:
            if _normalize(_text(source.get("NAME"))) == target:
                self._source_id = _text(source.get("STATUS_ID"))
                return self._source_id
        log.warning(
            "lead source '%s' does not exist in Bitrix; lead created without source", target
        )
        return ""

    def _deal_select(self) -> list[str]:
        return [
            "ID",
            "CATEGORY_ID",
            "STAGE_SEMANTIC_ID",
            "LEAD_ID",
            "DATE_CREATE",
            self._c.deal_referral_field,
            self._c.deal_student_field,
        ]

    def _lead(self, data: dict[str, Any]) -> Lead:
        return Lead(
            id=int(data["ID"]),
            referral_id=_text(data.get(self._c.lead_referral_field)),
            semantic=_text(data.get("STATUS_SEMANTIC_ID")),
            created_on=_date(data.get("DATE_CREATE")),
            student_names=_values(data.get(self._c.lead_student_field)),
        )

    def _deal(self, data: dict[str, Any]) -> Deal:
        lead = _text(data.get("LEAD_ID"))
        return Deal(
            id=int(data["ID"]),
            category=int(data.get("CATEGORY_ID") or 0),
            semantic=_text(data.get("STAGE_SEMANTIC_ID")),
            lead_id=int(lead) if lead else None,
            referral_id=_text(data.get(self._c.deal_referral_field)),
            created_on=_date(data.get("DATE_CREATE")),
            student_names=_values(data.get(self._c.deal_student_field)),
        )

    def _get(self, method: str, entity_id: int) -> dict[str, Any] | None:
        try:
            return cast(dict[str, Any], self._call(method, {"id": entity_id}))
        except IntegrationError as error:
            if "Not found" in str(error) or "NOT_FOUND" in str(error):
                return None
            raise

    def _update_deal(self, deal_id: int, fields: dict[str, Any]) -> None:
        self._call(
            "crm.deal.update",
            {"id": deal_id, "fields": fields, "params": {"REGISTER_SONET_EVENT": "N"}},
        )

    def _list(
        self, method: str, filters: dict[str, Any], select: list[str]
    ) -> Iterator[dict[str, Any]]:
        start: int | None = 0
        while start is not None:
            body = self._post(
                method,
                {"filter": filters, "select": select, "order": {"ID": "ASC"}, "start": start},
            )
            yield from body.get("result") or []
            nxt = body.get("next")
            start = int(nxt) if nxt is not None else None

    def _call(self, method: str, params: dict[str, Any]) -> Any:
        return self._post(method, params).get("result")

    def _post(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        for attempt in range(1, self._c.attempts + 1):
            if self._c.interval:
                time.sleep(self._c.interval)
            try:
                response = self._http.post(f"{self._base}{method}.json", json=params)
                body = cast(dict[str, Any], response.json())
            except (httpx.HTTPError, ValueError) as error:
                if attempt == self._c.attempts:
                    raise IntegrationError(f"bitrix {method}: {type(error).__name__}") from error
                continue
            code = str(body.get("error", ""))
            if code in _RATE_LIMIT_ERRORS and attempt < self._c.attempts:
                time.sleep(self._c.interval * 2**attempt)
                continue
            if code or response.status_code >= 400:
                description = str(body.get("error_description", ""))[:200]
                raise IntegrationError(
                    f"bitrix {method}: {code or response.status_code} {description}"
                )
            return body
        raise IntegrationError(f"bitrix {method}: attempts exhausted")


def _normalize(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return " ".join("".join(c for c in decomposed if not unicodedata.combining(c)).lower().split())


def _date(value: Any) -> date:
    """`2026-09-28T10:00:00-03:00` -> date. No date counts as old (outside the campaign)."""
    try:
        return date.fromisoformat(_text(value)[:10])
    except ValueError:
        return date.min


def _values(value: Any) -> tuple[str, ...]:
    """Bitrix multi-value field: a list (or a single text), without empties."""
    items = value if isinstance(value, list) else [value]
    return tuple(t for t in (_text(x) for x in items) if t)


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()
