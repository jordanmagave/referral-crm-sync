"""HTTP: platform webhook (forward), CRM event (return) and scheduled sweep (both directions).

No PII in logs: only referral, lead and deal IDs.
"""

import hmac
import json
import logging
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import FastAPI, HTTPException, Request

from referral_sync import config as cfg
from referral_sync.adapters.beeviral import BeeviralApi
from referral_sync.adapters.bitrix import BitrixCrm
from referral_sync.domain.referral import InvalidPayload, parse_referrals
from referral_sync.ports import Crm, IntegrationError, Notifier, ReferralPlatform
from referral_sync.use_cases.import_referrals import ImportReferrals, ReconcileForward
from referral_sync.use_cases.reconcile import Reconcile
from referral_sync.use_cases.register_referral import RegisterReferral, UnknownCampaign
from referral_sync.use_cases.sync_deal import SyncDeal

log = logging.getLogger("referral_sync")

DEAL_EVENTS = {"ONCRMDEALADD", "ONCRMDEALUPDATE"}
# The platform stores CREATION in local Brazilian time, without an offset.
PLATFORM_TZ = ZoneInfo("America/Sao_Paulo")
WEBHOOK_WARNING = (
    "Referral sync: the platform webhook {reason}. The 15-minute sweep will try to create "
    "the lead through the API; if it does not show up, check the campaign on the platform."
)


def build_app(
    config: cfg.Config | None = None,
    crm: Crm | None = None,
    platform: ReferralPlatform | None = None,
    notifier: Notifier | None = None,
) -> FastAPI:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    # httpx/httpcore log the full URL at INFO, and the Bitrix webhook carries its token in the path.
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    c = config or cfg.load()
    if crm is None or notifier is None:
        bitrix = BitrixCrm(c.bitrix)  # the same REST client is both CRM and notifier
        crm = crm or bitrix
        notifier = notifier or bitrix
    platform = platform or BeeviralApi(c.beeviral)
    warn = notifier

    register = RegisterReferral(crm, c.title_prefix, c.beeviral.campaign_token, platform)
    sync = SyncDeal(crm, platform, c.policy, c.categories)
    reconcile_return = Reconcile(crm, sync, c.categories, c.campaign_start)
    reconcile_forward = ReconcileForward(
        ImportReferrals(platform, crm, register, c.campaign_start), crm, warn
    )

    app = FastAPI(title="Referral platform <-> Bitrix24 sync", docs_url=None, redoc_url=None)

    @app.get("/health")
    def health() -> dict[str, bool]:
        return {"ok": True}

    @app.post("/webhooks/referrals/{secret}")
    async def platform_webhook(secret: str, request: Request) -> dict[str, Any]:
        _require(secret, c.platform_webhook_secret)
        body = await _platform_body(request)
        try:
            referrals = parse_referrals(body, c.student_keys)
            leads = []
            for referral in referrals:
                lead_id, created = register.run(referral)
                leads.append({"lead": lead_id, "created": created})
        except InvalidPayload as error:
            log.warning("invalid platform webhook: %s", error)
            warn.notify(WEBHOOK_WARNING.format(reason="arrived in an invalid format"))
            raise HTTPException(422, "invalid payload") from error
        except UnknownCampaign as error:
            log.warning("webhook from unknown campaign refused")
            warn.notify(WEBHOOK_WARNING.format(reason="came from another campaign and was refused"))
            raise HTTPException(403, "campaign not configured") from error
        except IntegrationError as error:
            log.error("CRM unavailable while registering referral: %s", error)
            warn.notify(WEBHOOK_WARNING.format(reason="failed to create the lead in the CRM"))
            raise HTTPException(502, "CRM unavailable") from error
        return {"leads": leads}

    @app.post("/webhooks/bitrix")
    async def bitrix_event(request: Request) -> dict[str, str]:
        form = await request.form()
        _require(str(form.get("auth[application_token]", "")), c.bitrix_event_token)
        event = str(form.get("event", "")).upper()
        deal = str(form.get("data[FIELDS][ID]", ""))
        if event not in DEAL_EVENTS or not deal.isdigit():
            return {"outcome": "ignored"}
        try:
            outcome = sync.run(int(deal))
        except IntegrationError as error:
            # The scheduled sweep retries; Bitrix does not redeliver events.
            log.error("deal %s: bitrix unavailable: %s", deal, error)
            return {"outcome": "error"}
        return {"outcome": outcome.value}

    @app.post("/tasks/reconcile")
    def reconcile_task(request: Request) -> dict[str, dict[str, int]]:
        _require(request.headers.get("x-task-token", ""), c.task_token)
        try:
            now = datetime.now(PLATFORM_TZ).replace(tzinfo=None)
            forward = reconcile_forward.run(now)
            back = {k.value: v for k, v in reconcile_return.run().items()}
        except IntegrationError as error:
            log.error("reconciliation interrupted: %s", error)
            raise HTTPException(502, "external system unavailable") from error
        log.info("reconciliation: forward=%s return=%s", forward, back)
        return {"forward": forward, "return": back}

    return app


def _require(received: str, expected: str) -> None:
    # Unset secret means the endpoint is off (compare_digest("", "") would be True).
    if not expected or not hmac.compare_digest(received.encode(), expected.encode()):
        raise HTTPException(401, "unauthorized")


async def _platform_body(request: Request) -> Any:
    """JSON (recommended) or form data, the two options in the platform's webhook settings."""
    if "json" in request.headers.get("content-type", ""):
        try:
            return json.loads(await request.body())
        except ValueError as error:
            raise HTTPException(422, "invalid JSON") from error
    form = await request.form()
    return {k: str(v) for k, v in form.items()}
