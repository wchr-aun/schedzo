# Architecture

Schedzo is a single-worker FastAPI application. HTTP requests and background jobs
call application services using explicit arguments. Services do not import routers,
FastAPI request objects, or HTTP request schemas. Routers must not import, receive,
construct, or fetch provider clients or their HTTP transports. They receive focused
application services instead of the full resource container.

## Boundaries

| Location | Responsibility |
| --- | --- |
| `app/main.py` | Compose the application and register routers |
| `app/config.py` | Load configuration and validate startup requirements |
| `app/runtime.py` | Define the typed resources shared by one application lifespan |
| `app/lifespan.py` | Construct resources and release owned resources, including failed startup |
| `app/background_jobs.py` | Register maintenance jobs and restore persisted occurrences |
| `app/http.py` | HTTP error sanitization, diagnostics, security middleware, and BFF-key exemptions for Monzo callbacks and webhooks |
| `app/dependencies.py` | Adapt shared resources and authentication to FastAPI dependencies |
| `app/routers/` | Parse requests, call services, and map results/errors to HTTP |
| `app/schemas/` | Define HTTP input/output contracts and expose shared resource DTOs |
| `app/domain/` | Define commands, results, errors, and pure recurrence/time rules |
| `app/services/` | Coordinate application workflows and external operations |
| `app/db/` | Define persistence models, session factories, and focused query helpers |
| `migrations/` | Apply schema changes through Alembic |

`ApplicationResources` is published as `app.state.resources`. Dependency providers
expose settings, session factories, transfer jobs, rate limiters, and application
services individually. `get_resource_service` and `get_oauth_service` construct
lightweight service instances with the lifespan-owned Monzo client. The private
client provider is used only within dependency composition and credential
resolution; routers never receive it or the full resource container. The underlying
scheduler remains available for maintenance jobs.
A SQLAlchemy session belongs to one logical operation; the shared object is the
session factory, never a live session.

## Scheduling and execution

`ScheduleTransferRequest.to_command()` converts HTTP input into a validated
`ScheduleTransferCommand`. The command also validates inputs when constructed by
non-HTTP callers. `services/schedules.py` creates, lists, edits, skips, cancels, and
resumes schedules. Creation, editing, and listing return `ScheduledTransferDetails`,
rather than SQLAlchemy models or APScheduler jobs. `UpdateScheduleCommand` carries an
edited amount, datetime, or monthly rule; `change_month_end_offset` distinguishes
keeping the rule from switching it to the same date each month (`None`). A
datetime or rule change cancels the pending occurrence and registers a
replacement, so a job that already fired for the old occurrence finds it
cancelled.

`domain/recurrence.py` operates on a `Recurrence` value. It preserves UK-local
schedule times across daylight-saving changes and clamps monthly occurrences to
short months while retaining the originally requested day. When a setup has a
`month_end_offset`, monthly occurrences instead count back that many days from
each month's last day.

`services/scheduler.py` owns APScheduler trigger registration and job removal.
The `TransferJobs` interface exposes scheduling/removal by occurrence ID and
timestamp; application services do not import APScheduler. Its adapter receives
the execution callback during application composition. Startup
reconciliation restores pending/running occurrences from active setups using the
same occurrence IDs and cancels occurrences belonging to inactive setups.

`services/transfer_execution.py` claims a pending occurrence atomically, resolves
provider credentials, performs the transfer, and records the outcome and next
occurrence. Per-user locks serialize execution and scheduling mutations. The
occurrence ID is also the provider deduplication ID. Database failure after job
registration removes the registered job; registration failure rolls back the
corresponding database changes.

`services/notifications.py` sends best-effort feed notifications after the outcome
is persisted, for scheduled transfers and payment-trigger deposits. Notification
failure does not alter the outcome.

## Payment triggers

`PaymentTriggerService` in `services/payment_triggers.py` receives the
lifespan-owned client, session factory, and settings through
`get_payment_trigger_service`. It creates, lists, edits, and deactivates rules,
lists executions, and processes Monzo webhooks. `domain/payment_triggers.py`
holds the commands, results, errors, and pure rules: what counts as an incoming
payment, whether a rule matches it, and the deposit amount.

Rule mutations, webhook deposits, and OAuth credential persistence hold per-user
`HybridLock` instances from `services/user_locks.py`. Sync callers acquire them
with a standard context manager; async callers use `hold_lock`, which awaits an
event-loop future rather than blocking the event loop or parking default-executor
worker threads. OAuth login acquires both the user execution lock and the Monzo
refresh lock via `hold_lock` after exchanging the authorization code, and if a
Monzo refresh overlapped with the exchange it checks `GET /ping/whoami` before
overwriting stored credentials so a superseded login token never replaces a live
refreshed token. Mutations recheck the application session inside the lock.

Webhook listing, orphan cleanup, registration, and deletion also hold the
account's webhook lock (`user_locks.account_webhook_lock`), because joint-account
holders share an account. Locks are taken in the order user execution lock,
Monzo refresh lock, account webhook lock; nothing takes a user or refresh lock
while holding an account lock.

Creating a rule first checks that the pot is an open pot of the account. The
first rule for an account registers a Monzo webhook and saves its registration
with the rule in one transaction; if saving fails, the new webhook is deleted.
Registration first removes this app's webhooks for the account that no stored
registration, of any user, tracks. Registrations are `active` or
`delete_pending`. Deactivating an account's last rule marks the registration
`delete_pending` in the same transaction, then resolves credentials and deletes
the webhook best effort, dropping the row only once Monzo confirms (2xx or 404).
Deactivation never depends on Monzo. A `delete_pending` registration rejects
events; the account's next rule reconciles it against Monzo's webhook list:
an absent webhook is replaced, a listed one is deleted and replaced, one Monzo
definitively refuses to delete with a non-approval 4xx is reactivated, and an
approval-required `403` (`forbidden.insufficient_permissions`) or transient
failure leaves the registration `delete_pending` and propagates the error
(`403 monzo_approval_required` / `502` / `503`) to the rule-creation caller.

Webhooks are unsigned. Each registration's URL carries a random query-string
token, and only its SHA-256 hash is stored. The query string keeps the token out
of logged paths and exported spans; HTTP middleware exempts only the exact
`/monzo-webhook` path from the BFF key and answers path variants with 404 so a
trailing-slash redirect cannot echo the token. Events for unknown or
`delete_pending` tokens are rejected. Events whose summary clearly cannot be an
incoming payment are ignored before contacting Monzo; omitted fields are left to
the fetched transaction. Candidates are fetched from Monzo with the user's
credentials, and rules are matched against that transaction: a supported
incoming scheme in GBP, created no earlier than the rule. A 401 from Monzo
reuses a token another request already rotated in, or refreshes once under the
refresh lock, and retries the request once. If transaction verification fails
retryably (such as pending Monzo SCA approval `403`, 401/renewal failure while
connected, unexpected redirect, or 5xx/timeout), the transaction ID is recorded
in `pending_webhook_verifications` (deduplicated and bounded per registration)
and cleared once verification succeeds, definitively ignores the event, or the
registration/user becomes inactive.

Under the user lock, the registration is rechecked, then each matching rule
inserts a `running` execution whose unique `(rule_id, monzo_transaction_id)` key
deduplicates repeated deliveries. The execution ID is the deposit's Monzo
deduplication ID. Completed, failed, and unknown executions are skipped on
redelivery; `running` ones are resumed with their stored amount and ID.
Transport errors, unexpected redirects, 401/credential-renewal failures,
pending Monzo SCA approval responses (`403 forbidden.insufficient_permissions`),
and 408, 429, and 5xx responses leave the execution `running` and return 503
after continuing remaining matching rules so Monzo retries (for example, once a
concurrent OAuth login saves its new token or the user approves access in
Monzo); other rejections mark a first-attempt execution `failed`, whereas a
non-retryable rejection on a resumed execution marks it `unknown` (with
`executed_at` unset) because an earlier ambiguous attempt may have moved money.
A periodic background job (`recover_unresolved_payment_triggers`) runs every
minute and resumes both pending webhook verifications and `running` executions
once they are at least 30 seconds old (including after Monzo's retry limit is
exhausted), for up to 24 hours. Recovery runs users with bounded concurrency,
acquires each user's execution lock per execution rather than across a whole
backlog, caps work per user per pass, and stops a user's pass on the first
retryable provider failure so slow responses cannot block disconnects or other
users. If a rule is deactivated, the user disconnects, or the recovery window
expires while an execution is still `running`, it likewise transitions to
`unknown` (with `executed_at` unset) rather than claiming a definitive failure.
The outcome is recorded before a best-effort feed notification. Transient
storage or provider failures return 503.

Disconnection deactivates rules in the same transaction as schedules. Provider
revocation first deletes the user's webhooks, renewing a rejected access token
when possible, and retries later on transient failures. A webhook Monzo refuses
to delete with another 4xx is kept as `delete_pending` so revocation can finish;
it is reconciled when the user next registers a webhook on that account.

## Authentication and sessions

`AuthenticationContext` contains the authenticated user, application session ID,
and bearer token. `MonzoSession` additionally contains usable provider credentials.
Credentials are excluded from their representations. HTTP dependencies distinguish
application authentication from resolving a usable Monzo connection.

`services/authorization.py` validates signed access claims and persisted session
state. Mutating workflows recheck authorization inside the user lock, so a request
authenticated before logout or disconnect cannot bypass later revocation.

`OAuthService` in `services/oauth.py` receives its client, settings, and session
factory through its constructor. It owns the Monzo login workflow: exchange the
authorization code through the client, then issue the application session. The callback router handles
the browser state cookie, HTTP error mapping, and response headers.

`services/sessions.py` owns issuance, logout, and application refresh rotation.
Issuance persists provider credentials and the new application session in one
transaction. Database query helpers do not commit. `services/token_crypto.py`
handles signing, hashing, and encryption without persistence or session policy.

`services/monzo_credentials.py` resolves and refreshes provider credentials using
separate per-user refresh locks; `refresh_rejected_monzo_access_token` replaces a
token Monzo rejected before it expired. `services/disconnection.py` deactivates schedules
and payment triggers, cancels pending transfers, and revokes app sessions before
deleting webhooks and attempting provider revocation, retaining retry state until
provider disconnection is confirmed.

Refresh rotation preserves the fixed five-second retry window, 60-day inactivity
expiry, persistent reuse detection, and session-specific logout. Retry results
remain bounded, process-local, and scoped to the application session factory.
Reconnection permits new schedules but does not reactivate cancelled setups.

## Monzo client ownership

`MonzoClient` receives an HTTPX async transport. Resource methods validate provider
payloads and raise sanitized errors defined in `domain/monzo_errors.py`; routers
map those errors to the
existing HTTP responses through `routers/provider_errors.py`. All resource routes call workflows in
`ResourceService` in `app/services/resources.py`, which receives the client through
its constructor and owns account aggregation, balance lookup, and pot lookup. The service provides a shared entry point for future business rules;
the client owns provider HTTP requests and response validation. Account aggregation
combines accounts and balances while tolerating individual balance failures.

Services do not own or close their injected clients and never retain user tokens
as instance state. Lightweight service construction creates no HTTP transports.
Request flows reuse the client owned by the application lifespan. Background
execution and disconnection run in separate `asyncio.run()` event loops, so each
owns a client scope in its own loop. That scope reuses its transport for credential
refresh, the transfer/revocation, and notifications, then closes it. An injected
client remains owned by its caller. Clients never retain a user's bearer token
as a shared default header.

## Verification

`tests/unit/test_architecture.py` guards against client imports, client access, and
full resource-container dependencies in routers. Service injection remains
overridable through FastAPI dependency overrides for HTTP tests.

Run `uv run pytest` for deterministic unit and mocked integration tests. Tests
cover recurrence, HTTP contracts, refresh replay/reuse, security races,
disconnection, rollback/job compensation, restart recovery, client ownership,
notification failures, failed startup cleanup, and payment-trigger webhook
authentication, verification, matching, deduplication, deposit resumption,
webhook reconciliation, and lock concurrency.

Before committing, stage the intended files and run
`uv run python scripts/check_sensitive_files.py`. Continue to apply migrations
with Alembic and run one application worker. Payment triggers add their tables in
`0021_payment_triggers`.

## Telemetry ownership

`app/telemetry/` owns explicit OpenTelemetry providers, bounded background
exporters, a sanitized application-event logging bridge, and the official
FastAPI instrumentor. The lifespan constructs providers, installs the library's
HTTP instrumentation, and removes it on cleanup; app imports start no export
workers. Library instrumentation observes security and body-limit rejections.
A small middleware adds request/log correlation, and a span processor filters
automatically captured attributes, exceptions, and trace state before export. Routers and business services
keep using the existing logging helpers. No provider is registered globally and
no monitoring transport uses the Monzo HTTP client. See
[observability](observability.md) for data boundaries and delivery limitations.
