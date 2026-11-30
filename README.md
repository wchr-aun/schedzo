# Schedzo

A Python 3.14+ FastAPI service for connecting to Monzo and scheduling recurring
savings-pot deposits and withdrawals. It uses SQLite, SQLAlchemy, Alembic, and
APScheduler. Run one application worker: the scheduler, user locks, request
limits, and refresh retry cache are process-local.

## Architecture

Routes handle HTTP concerns, application services coordinate workflows, and
`app/domain/` contains reusable commands, results, and recurrence rules. Shared
resources are typed and owned by the application lifespan. Routers receive resource
and OAuth services through dependency injection; provider clients stay inside
services and composition code. See
[the architecture guide](docs/architecture.md) for module responsibilities,
transaction boundaries, and HTTP client ownership.

## Local setup

Install [uv](https://docs.astral.sh/uv/), then install the locked dependencies:

```sh
uv sync --frozen
cp .env.example .env
chmod 600 .env
```

Edit `.env` with your Monzo OAuth client credentials and registered redirect URI.
The local default is `http://127.0.0.1:8000/monzo-callback`; use that same host when
starting login so the browser sends the OAuth state cookie to the callback.
Generate separate signing and encryption keys:

```sh
uv run python -c 'import secrets; print(secrets.token_urlsafe(32))'
uv run python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'
```

Save the first value as `JWT_SECRET_KEY` and the second as
`TOKEN_ENCRYPTION_KEY` in `.env`. Keep this file private and out of Git.
Apply migrations before starting the app:

```sh
uv run alembic upgrade head
uv run uvicorn main:app --reload
```

Open `http://127.0.0.1:8000/docs` for the interactive API documentation.
`GET /health` returns `{"message":"ok"}`; it is a liveness endpoint, not a
check of the Monzo connection. ReDoc and the schema are available at `/redoc`
and `/openapi.json`.

## Configuration

Settings load from environment variables and the root `.env` file. Existing
environment variables take precedence.

| Variable | Purpose / default |
| --- | --- |
| `MONZO_CLIENT_ID` | Monzo OAuth client ID; required for login |
| `MONZO_CLIENT_SECRET` | Monzo OAuth client secret; required for token exchange |
| `MONZO_REDIRECT_URI` | Registered callback URI; defaults to `http://127.0.0.1:8000/monzo-callback` |
| `DATABASE_URL` | Defaults to `sqlite:///./monzo_scheduler.db` |
| `JWT_SECRET_KEY` | Signing secret of at least 32 bytes; required at startup |
| `TOKEN_ENCRYPTION_KEY` | Valid Fernet key; required at startup and for token migrations |
| `BFF_API_KEY` | Random secret of at least 32 bytes shared only by the API and Next.js BFF; required at startup |
| `JWT_EXPIRATION_SECONDS` | Access-token lifetime, 1–3600 seconds; defaults to 900 |
| `APP_ENV` | `development` (default) or `production` |

The app does not create its schema at startup. Always run Alembic with the same
database URL and encryption key as the application. Losing the encryption key
makes stored Monzo credentials unreadable; replacing it requires re-encrypting
those credentials.

The Next.js BFF must send `X-BFF-API-Key` on requests to this API. Configure the
same randomly generated value as `BFF_API_KEY` on both servers and keep it out of
browser code. `/health`, API documentation, and `/monzo-callback` are exempt so
health checks, documentation, and Monzo's direct OAuth redirect continue to
work. This authenticates the BFF to the API; normal user authentication still
uses application bearer tokens.

## Authentication and sessions

Start login in a browser at `GET /monzo-redirect`. Monzo redirects back to
`GET /monzo-callback`; the callback validates signed, ten-minute OAuth state
against an HttpOnly browser cookie and persists consumption to prevent reuse.
The callback returns JSON containing `token`, `expiresIn`, `refreshToken`, and
`refreshExpiresIn`.

Send the application access token as `Authorization: Bearer <token>` to the
protected endpoints below. If Monzo account access returns a 403 with detail code
`monzo_approval_required`, allow data access in the Monzo app.

When the access JWT expires, call `POST /auth/refresh` with
`{"refreshToken":"..."}`. This endpoint uses the refresh token in the body;
it does not require a bearer token. It returns the same fields as the callback,
including a rotated refresh token. Refresh tokens expire after 60 days without a
successful rotation (`refreshExpiresIn` is 5,184,000 seconds). Ordinary API calls
and duplicate retries do not extend that deadline. There is no absolute session
lifetime or rotation-count ceiling.

Serialize refresh requests per session and save replacement tokens atomically.
The immediately previous refresh token can return the same token pair within a
fixed five-second retry window, while that rotation remains the latest. Retries
do not extend the window. Reuse outside the window or of an older predecessor
revokes that session, including its latest JWT. The bounded retry cache is held
in memory and lost on restart; retrying a consumed token after restart requires
login again. Unknown tokens return 401 without revoking unrelated sessions.
A refresh quota 429 is temporary; retain the current token and respect
`Retry-After`.

Multiple devices or browsers can keep separate sessions. Login preserves
existing sessions. Logout and refresh-token reuse invalidate the affected
session; legacy JWTs without a session ID invalidate all sessions on logout.
Disconnect invalidates all sessions for the user.

## Protected endpoints

| Method and path | Behavior |
| --- | --- |
| `GET /accounts-with-balances` | Optional `account_type`; an account's `balance_details` is `null` if its balance request fails |
| `GET /balance?account_id=<account_id>` | Account balance |
| `GET /pots?current_account_id=<account_id>` | Savings pots |
| `GET /scheduled-transfers` | Paginated transfer occurrences and their setup status |
| `POST /schedule-transfer` | Create a recurring schedule |
| `POST /schedule-transfer/<setup_id>/skip` | Skip the setup's pending occurrence and schedule the next one; returns the new occurrence, or 409 if nothing is pending |
| `PATCH /schedule-transfer/<setup_id>` | Change an active schedule's `amount`, `datetime`, and/or monthly `month_end_offset`; returns its pending occurrence |
| `DELETE /schedule-transfer/<setup_id>` | Deactivate the setup and cancel its pending occurrence; returns 204 |
| `POST /logout` | Revoke the current app session; preserves schedules and the Monzo connection; returns 204 |
| `POST /disconnect` | Deactivate schedules, cancel pending transfers, revoke all app sessions, and disconnect Monzo |

Transfer history returns `items`, `total`, `limit`, and `offset`. The default
limit is 50 (maximum 100); offset defaults to 0. Filter by `account_id`, `pot_id`,
or comma-separated `status` values: `pending`, `running`, `completed`, `failed`,
`cancelled`, and `skipped`. The default status filter excludes cancelled and
skipped transfers.

Disconnect lets any in-flight transfer finish before cancelling pending work.
It returns 204 after confirmed provider revocation, or 202 when revocation
remains pending. A 202 still means schedules are deactivated, pending transfers
are cancelled, all app sessions are revoked, and the stored connection is blocked.
Revocation retries every minute, including after restart. Login is blocked until
revocation finishes. Stored Monzo tokens are erased after confirmation. Reconnect
through OAuth to create new schedules; disconnected setups stay deactivated.

## Scheduling

Use a future UK local datetime with the correct `Europe/London` UTC offset,
aligned to a whole minute. Winter uses `+00:00` (or `Z`); summer uses `+01:00`.
Choose `daily`, `weekly`, or `monthly`, and `deposit` or `withdraw`:

```json
{
  "datetime": "2030-01-31T09:15:00Z",
  "interval": "monthly",
  "type": "deposit",
  "amount": 1250,
  "pot_id": "pot_123",
  "account_id": "acc_123"
}
```

Amounts are positive signed 64-bit integers in minor currency units: `1250`
means £12.50 for GBP. Account and pot IDs must contain only letters, digits,
underscores, or hyphens and be 1–255 characters long. Extra request fields are
rejected. Creation and resume require a valid app session, without a recent-login
requirement or application-level monetary caps.

Monthly schedules on days 29–31 use the last valid day of shorter months, then
return to the requested day when it exists. To repeat relative to the end of the
month instead, add `month_end_offset`: `0` is the last day, `1` the second last,
`2` the third last, and `3` the fourth last. It is only accepted with `monthly`,
and `datetime` must fall on that day of its month. For example, `"datetime":
"2030-01-30T09:15:00Z"` with `"month_end_offset": 1` runs on 30 January,
27 February, 30 March, then 29 April. Responses include `month_end_offset`, which
is `null` for date-based schedules.

To edit an active schedule, send any of `amount`, `datetime`, and
`month_end_offset` to `PATCH /schedule-transfer/<setup_id>`. Other fields are
rejected. A new amount applies to the pending occurrence and later ones; executed
occurrences keep the amount they sent. A new `datetime` must be in the future; it
cancels the pending occurrence, creates a replacement with a new `transfer_id`, and
becomes the time and day for later occurrences.

`month_end_offset` changes a monthly schedule's repeat rule and returns 422 for
other intervals. Omit it to keep the current rule, send `null` to repeat on the
same date each month, or send `0`–`3` to repeat relative to the month's end. The
new rule is checked against the new `datetime`, or against the pending
occurrence's date when `datetime` is omitted; if that date does not fit the rule,
the request returns 422 and you must send a `datetime` on the right day. Changing
the rule replaces the pending occurrence the same way a `datetime` change does.
Switching to `null` makes the pending occurrence's day the requested day, clamped
in shorter months. Editing returns 404 for an unknown setup and 409 when the
setup is deactivated or has no pending occurrence.

Each setup is active or deactivated;
its occurrences are pending, running, completed, failed, cancelled, or skipped.
Skipping keeps the setup active and moves to the first occurrence after the skipped
one that is still in the future. A running occurrence cannot be skipped. Recurrence
continues after completed or failed occurrences while the setup remains active.
On restart, pending and interrupted running occurrences from active setups are
restored, with overdue work scheduled immediately. After execution, the next
occurrence skips elapsed intervals rather than replaying every missed interval.
The service refreshes expired Monzo access tokens when possible.

## Limits, storage, and logging

The app applies these limits:

- 120 requests per client address per minute, plus five login starts per ten minutes.
- 64 simultaneous requests, 16 KiB request bodies, and ten seconds to receive a body.
  Capacity, size, and timeout failures return 503, 413, and 408 respectively.
- 50 active schedules per user and 100 schedule creations per rolling day;
  cancelling a setup does not remove it from the creation budget.
- Session issuance and refresh budgets of 20 app sessions per rolling day and
  60 refresh rotations per rolling hour, enforced using stored authentication records.

Monzo access and refresh tokens are encrypted with Fernet; app refresh tokens are
stored as hashes. Maintenance runs at startup and hourly, deleting expired app
sessions, sessions revoked for at least a day, their used-token hashes, and expired
OAuth state records. Used-token hashes for live sessions accumulate for reuse
detection. Schedule definitions and transfer history are retained indefinitely.
Protect the database, exports, and backups as financial data.

Application logs go to standard error and omit query strings and authentication
credentials. Requests reaching the request-logging middleware receive
`X-Request-ID`, which is also logged for failed requests; earlier transport/body
rejections can lack that header. Responses use `Cache-Control: no-store` and
`Pragma: no-cache`. Validation errors omit submitted values, context, and untrusted
field names. Configure proxy logs and monitoring to exclude OAuth query strings,
authentication bodies, cookies, and Authorization headers too.

Production requires an HTTPS redirect URI and rejects HTTP requests and invalid
production signing/encryption settings. API docs remain available. Configure the
trusted local proxy to replace forwarding headers and report the real client
address. See the [deployment guide](docs/deployment-security.md) and
[historical token exposure recovery guide](docs/token-exposure-recovery.md).

## Development

The entry point is `main.py`; app construction and lifespan resources live in
`app/main.py`. HTTP handlers are in `app/routers/`, business logic in
`app/services/`, schemas in `app/schemas/`, and database models in `app/db/`.
Schema migrations live in `migrations/versions/`.

Run the unit and integration suite and the Git-index sensitive-file check:

```sh
uv run pytest
uv run python scripts/check_sensitive_files.py
```

Integration tests mock Monzo with `respx` and run offline. The sensitive-file
check inspects staged/tracked content, not unstaged changes or Git history.
Declare dependency changes in `pyproject.toml` and update `uv.lock` with `uv lock`.

## Continuous integration and deployment

[CI](.github/workflows/ci.yaml) runs on every push and pull request, and can also
be started manually. On Ubuntu with Python 3.14 it checks that `uv.lock` matches
`pyproject.toml`, installs the locked dependencies, checks installed dependency
compatibility, and runs the full unit and integration suite and sensitive-file
check. A separate job installs production dependencies only, applies migrations
to a temporary SQLite database, and checks application startup and `/health` in
production mode. CI generates temporary keys and needs no Monzo or deployment
secrets. This service runs from source; it has no wheel or container build.

Require the `Tests` and `Production readiness` checks, along with the existing
`sensitive-files` check, in GitHub branch protection or a ruleset for `main` to
prevent merging failing changes. Workflows report failures; required checks
enforce the merge gate. When adding dependencies, commit both `pyproject.toml`
and the updated `uv.lock`.

The [deployment workflow](.github/workflows/deploy.yaml) reuses these CI jobs
before deploying a tested commit from `main` to DigitalOcean. Configure the
production environment and server prerequisites in the
[deployment guide](docs/deployment-security.md) before enabling deployment.

## License

Licensed under the [MIT License](LICENSE). Copyright (c) 2026 wchr-aun.

## Application telemetry

Optional OpenTelemetry export sends endpoint metrics, application event logs, and
request traces directly to Grafana Cloud. It is disabled by default. See the
[observability guide](docs/observability.md) for configuration, data protection,
resource limits, offline verification, and the importable Grafana dashboard.
