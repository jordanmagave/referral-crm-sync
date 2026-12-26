# referral-crm-sync

Two-way sync between a referral-marketing platform ([Beeviral](https://beeviral.app)) and
**Bitrix24 CRM**, built for a K-12 school's "refer a family" enrollment campaign.

- **Forward:** every new referral becomes a CRM lead, ready for the sales inbox.
- **Return:** when the enrollment deal is won, the referral is marked *converted* on the
  platform, which releases the reward to both families.
- **Safety net:** a scheduled sweep catches anything a lost webhook or event missed,
  in both directions.

> This is a public, sanitized extract of a service that runs in production. Client names,
> CRM field IDs, campaign data and internal runbooks were removed; everything that is
> specific to one CRM portal is configuration. See [What was left out](#what-was-left-out).

## Why it exists

Before this service, referrals were copied from the platform into the CRM by hand, and
conversions were reported back at the end of the campaign. Leads arrived late, some were
lost, and families waited weeks for their reward. The goal was simple: zero manual steps
between "a parent shares a link" and "the reward is released", with no duplicate leads and
no chance of rewarding the wrong campaign.

## How it works

```mermaid
flowchart LR
    P[Referral platform] -- webhook --> W["/webhooks/referrals/{secret}"]
    W --> R[RegisterReferral]
    R -- crm.lead.add --> B[(Bitrix24)]
    B -- ONCRMDEALUPDATE --> E["/webhooks/bitrix"]
    E --> S[SyncDeal]
    S -- PUT status=Converted --> P
    C[Scheduler every 15 min] --> T["/tasks/reconcile"]
    T --> I[ImportReferrals: forward]
    T --> X[Reconcile: return]
```

| Step | What happens |
|---|---|
| Referral created | The platform calls the webhook. The service validates the campaign token (constant-time compare), translates the ID to its canonical API form, checks for an existing lead and creates one titled `REFERRAL-FIRST LAST`, with the referrer's details and warnings for duplicate contacts and suspected self-referrals in the comments. |
| Deal won | Bitrix24 sends `ONCRMDEALUPDATE`. The service reads the deal, takes the referral ID from the deal or its originating lead, asks the platform for the current status and sends `Converted` only if it is not there yet. |
| Every 15 minutes | Forward: active campaign referrals with no lead are created (with a grace period so it never races the webhook) and the owner is notified with links, without personal data. Return: every converted lead and deal with a referral code goes through the same rule as the event. |

## Design decisions

- **Idempotency without control fields.** The platform's own status is the source of truth
  for "already synced". Nothing is written back to the CRM to mark progress, so there are no
  echo events and no loops. Re-running the sweep any number of times is safe.
- **Campaign lock lives on the platform.** Referral-code fields in the CRM also contain IDs
  from earlier campaigns. Every lookup filters by `id + campaign_token`, so a code from last
  year can never trigger a reward this year, regardless of dates.
- **Canonical IDs.** The webhook and the API encode the same referral ID differently. The
  service stores the API form when it can, accepts either form on the way back, and the
  sweep translates mismatches through the API, querying only codes that do not already match.
- **The lead is never lost.** If the platform is down during the webhook, the lead is created
  with the received ID and fixed later. A missing lead source is logged, not fatal.
- **No PII in logs or notifications.** Logs carry only IDs; `httpx` logging is silenced
  because the Bitrix webhook URL embeds its token; the container runs without access logs
  because the platform webhook path embeds its secret.
- **Rate limits.** Bitrix24 calls are paced (about 2 requests per second) with exponential
  backoff on `QUERY_LIMIT_EXCEEDED`.

## Architecture

Ports and adapters (hexagonal). Use cases only talk to `Protocol`s, so the whole flow is
tested with in-memory fakes and no network.

```
src/referral_sync/
  domain/        referral parsing, title and name rules, status policy (pure)
  ports.py       Crm, ReferralPlatform, Notifier protocols and DTOs
  use_cases/     register_referral, sync_deal, reconcile, import_referrals
  adapters/      bitrix.py (REST webhook client), beeviral.py (API v2 client)
  api/main.py    FastAPI app: webhooks, scheduled task, health
  config.py      environment-only configuration
tests/
  unit/          domain, use cases and API against fakes
  adapters/      HTTP clients against httpx.MockTransport
```

## Tech stack

Python 3.13 · FastAPI · httpx · uv · pytest · ruff · mypy `--strict` · Docker.
Deployed as a container on Google Cloud Run with Cloud Scheduler calling `/tasks/reconcile`
and secrets in Secret Manager. It runs on any container platform.

## Running locally

```bash
uv sync
./scripts/check.sh            # ruff, format, mypy --strict, pytest (no credentials needed)

cp .env.example .env          # fill in your own portal and campaign values
uv run uvicorn referral_sync.api.main:build_app --factory --reload
```

| Endpoint | Auth | Purpose |
|---|---|---|
| `GET /health` | none | liveness |
| `POST /webhooks/referrals/{secret}` | secret in path | platform webhook (JSON or form data) |
| `POST /webhooks/bitrix` | Bitrix `application_token` | deal add/update events |
| `POST /tasks/reconcile` | `x-task-token` header | both sweeps, for a scheduler |

## What was left out

The production repository also holds the client's CRM field IDs, campaign names and dates,
the Cloud Run project, deploy scripts and an internal wiki with runbooks and API notes.
Those are specific to one organization, so this extract replaces them with configuration
defaults (`UF_CRM_REFERRAL_CODE`, "Referral program", and so on) and synthetic test data.
The code paths, the tests and the design are the same.

## License

MIT
