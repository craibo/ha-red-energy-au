# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What This Is

A Home Assistant custom integration for Red Energy (Australian energy provider) that polls a private API for electricity and gas usage data. Deployed via HACS. The current version is in `custom_components/red_energy/manifest.json`.

## Branch Workflow

Always work on a feature/fix branch — never commit directly to `main`. Create a PR to merge into `main`.

When starting a new branch, bump the `version` field in `custom_components/red_energy/manifest.json` as the first commit, following semantic versioning (MAJOR.MINOR.PATCH): PATCH for bug fixes, MINOR for new features, MAJOR for breaking changes.

## Personal Information and Real Data

Never use real personal information — the user's own or anyone else's — anywhere it could end up committed: code, tests, fixtures, commit messages, PR descriptions/comments, or scratch/audit files. This includes but is not limited to:

- Account numbers, consumer numbers, customer numbers (Red Energy or otherwise)
- Physical addresses, street names, suburbs (even ones that look innocuous, like a test fixture's "property address")
- Names, emails, phone numbers, or other identifying details pulled from live debugging sessions (e.g. a SQLite dump, live API response, or log file)

Always use clearly-fake example data instead — e.g. account numbers like `1000001`/`2000002`, addresses like `1 Example Street, Testville`, emails like `test@example.com`. This applies even when real data would make a test fixture or reproduction case more "realistic" — fake data that exercises the same code path is just as effective and carries no risk.

- If a file containing real data is genuinely needed for local debugging, keep it untracked (gitignored) and local-only — never let it reach a commit.
- This applies retroactively too: if real personal information is found in already-tracked files, replace it with a placeholder rather than leaving it as precedent for future work.
- This data isn't necessarily a login credential, but it's still real personal information belonging to the user (or whoever's account/data is being debugged) and shouldn't leak into a public repository's history going forward.

## Commands

```bash
# Install test dependencies
pip install -r requirements-test.txt

# Run all tests
pytest tests/ -v

# Run a single test file
pytest tests/test_coordinator.py -v

# Run a single test
pytest tests/test_coordinator.py::test_data_validation_basic -v

# Lint (syntax errors only — strict)
flake8 custom_components --count --select=E9,F63,F7,F82 --show-source --statistics

# Lint (full — max-complexity=10, max-line-length=127)
flake8 custom_components --count --exit-zero --max-complexity=10 --max-line-length=127 --statistics

# Type checking
mypy custom_components/red_energy --ignore-missing-imports
```

CI runs Python 3.14 (matching Home Assistant's supported Python baseline). pytest and mypy failures are `continue-on-error: true` in CI.

## Architecture

All integration code lives in `custom_components/red_energy/`.

### Authentication

Red Energy uses **OAuth2 PKCE via Okta** (redenergy.okta.com). The flow in `api.py`:
1. POST credentials → Okta session token (`https://redenergy.okta.com/api/v1/authn`)
2. Fetch OAuth2 endpoints from discovery URL (`https://login.redenergy.com.au/oauth2/default/.well-known/openid-configuration`)
3. Generate PKCE code_verifier (48-char random) / code_challenge (SHA256)
4. Exchange sessionToken + PKCE challenge → authorization code
5. Exchange code → access + refresh tokens
6. Bearer token on all API calls; auto-refresh on expiry (default 1hr)

**Browser sign-in (issue #103)** — for SSO/email-code users with no password. The org is Okta Identity Engine, but `CLIENT_ID` only allows the `authorization_code` + `refresh_token` grants, so the IDX/interaction-code API is unavailable. Instead `async_create_browser_login()` builds a PKCE authorize URL without a `sessionToken`. The user signs in on the hosted page and pastes the `au.com.redenergy://callback?code=…` URL (taken from the 302 `location` header in the browser's Network tab). `async_complete_browser_login()` exchanges it. These entries store `auth_method: "browser"` + `refresh_token` (no password). Okta rotates the refresh token on every refresh, so the coordinator persists each new one via `set_refresh_token_listener`. It logs in with `authenticate_with_refresh_token()` and raises `ConfigEntryAuthFailed` (→ `async_step_reauth`) only when the token endpoint returns 400/401. Entries without `auth_method` are password entries, so no config migration is needed.

Sign-in errors: `RedEnergyAuthError` means rejected (HTTP 400/401/403, non-`SUCCESS` Okta status, redirect `error=`); a plain `RedEnergyAPIError` means it couldn't be completed (429, 5xx, network, unexpected responses) and must show "cannot connect", never "invalid password". `RedEnergyAuthError` subclasses `RedEnergyAPIError`, so catch it first.

Okta client ID is hardcoded in `const.py`. VPN must be disabled when authenticating.

### Data Flow

```
config_flow.py       → validates credentials, discovers properties, stores config entry
coordinator.py       → polls API on schedule (default 30min), caches data in self.data
sensor.py            → CoordinatorEntity subclasses that read from coordinator.data
```

Saving changed options reloads the entry (`OptionsFlowWithReload`). There is deliberately no update listener: rotated refresh tokens are written to `entry.data` and must not reload. The polling interval is read from `entry.options` when the coordinator is created.

**Important**: Red Energy's API only updates usage data once daily (~3am AEST). Polling more frequently than 30 minutes has no benefit.

### Key API Endpoints (via `api.py`)

Base URL: `https://selfservice.services.retail.energy/v1`

- `GET /customers/current` — customer info
- `GET /properties` — property/account list
- `GET /usage/interval?consumerNumber=X&fromDate=Y&toDate=Z` — daily summaries with 48 half-hourly intervals per day
- `GET /usage/billed?consumerNumber=X&fromDate=Y&toDate=Z` — one summary per billed period (`consumptionMj`, `consumptionKwh`, `totalChargesDollar`, ...). Used instead of `/usage/interval` for gas and BASIC meters (`coordinator.service_has_interval_usage`), which 400 on the interval endpoint. Only the latest period is kept (`data_validation.validate_billed_usage`).
- `GET /bills` — every bill on the login (no parameters). Gas services take `meterReadings[0].registers[0]` `previousRead`/`currentRead` (m³) from the consumer's latest bill (`data_validation.validate_meter_reading`). `consumerNumber` is an int in this response.

### API Field Mappings

The Red Energy API uses non-standard field names:

| API Field | Internal Field | Notes |
|-----------|---------------|-------|
| `consumers` | `services` | Array of utility services |
| `utility: "E"` | `type: "electricity"` | Utility code mapping |
| `utility: "G"` | `type: "gas"` | Utility code mapping |
| `consumerNumber` | `consumer_number` | camelCase → snake_case |
| `status: "ON"` | `active: true` | String → bool |
| `propertyPhysicalNumber` + `accountNumber` | `id` | `{physical}.{account}`, used when there's no `id`/`propertyNumber`; falls back to `accountNumber`, then a synthetic `property_...` ID built from the address |
| `suburb` | `city` | Australian terminology |
| `displayAddresses.shortForm` | `name` | Preferred property display name |

Address fields can be `null` in the API — always use `(data.get("field") or "").strip()` not `data.get("field", "").strip()`.

### Usage Data Structure

The `/usage/interval` endpoint returns an **array of daily summaries**, each with 48 half-hourly intervals:

```json
[
  {
    "usageDate": "2025-09-06",
    "halfHours": [
      {
        "intervalStart": "2025-09-06T00:00:00+10:00",
        "primaryConsumptionTariffComponent": "OFFPEAK",
        "consumptionKwh": 0.128,
        "generationKwh": 0.0,
        "consumptionDollar": 0.03,
        "generationDollar": 0.0
      }
    ],
    "consumptionDollar": 1.65,
    "generationDollar": -0.3279,
    "carbonEmissionTonne": 0.0057
  }
]
```

`api.py` transforms this via `_transform_usage_data()` and `_normalize_usage_entry()`. Each normalized entry includes `import_usage`, `export_usage`, `import_cost`, `export_credit`, time-period breakdowns (peak/offpeak/shoulder), `max_demand_kw`, and `carbon_emission_tonne`.

### Sensor Architecture (`sensor.py`)

Two tiers of sensors per service (electricity or gas) per property:

- **Core sensors** (25 for interval electricity, 20 for gas, always created): daily/total import/export usage and cost, account metadata, billing dates, plan name
- **Advanced sensors** (16 for interval electricity, none for gas/BASIC, optional toggle): time-of-use breakdown (peak/offpeak/shoulder), peak demand, carbon emissions, service/demand charge accrual, projected net cost/charges

Gas and BASIC meters don't get the interval usage sensors (`_requires_usage_data = True`); they get three billed-period sensors instead (Billed Gas/Electricity Usage, Billed Average Daily Usage, Billed Average Daily Cost), fed from `/usage/billed`. Gas also gets Previous Read and Current Read, fed from `/bills`.

Unique IDs follow the pattern: `{domain}_{entry_id}_{property_id}_{service_type}_{sensor_type}`

Current-period `TOTAL` state-class sensors (e.g. `current_period_import_usage`, `current_period_export_credit`) set `last_reset` to the day after `lastBillDate` so HA's Energy Dashboard statistics reset correctly at the billing period boundary.

### Billing Period

`coordinator.py:_get_usage_period_dates()` starts the usage fetch the day after the service's `lastBillDate` (falling back to 30 days if missing, invalid or in the future) and ends it today, capped at the day before `nextBillDate`.

### Stage 5 Components

Production enhancements (not all are wired into the polling path):

| File | Role |
|------|------|
| `state_manager.py` | Loaded/saved on setup/unload; no sensor records state into it |
| `device_manager.py` | Manages device registry entries per property |
| `error_recovery.py` | Circuit breaker + backoff; not used by normal polling (transient retries are in `coordinator._async_update_data`) |
| `performance.py` | Timing and memory metrics |
| `config_migration.py` | Migrates config entries to `CURRENT_CONFIG_VERSION` automatically |

### Supporting Files

- `data_validation.py` — validates and transforms all API responses before coordinator stores them
- `services.py` — implements `red_energy.refresh_data`, `red_energy.update_credentials`, `red_energy.export_data` (the last two are admin services). `update_credentials` saves a password only after a successful sign-in. Services are registered in `async_setup` and never removed, so handlers must cope with no loaded entry (`hass.data[DOMAIN]` absent)
- `export.py` — writes `export_data` files (one export at a time) to `<config>/red_energy_exports/` (never `www/`; 0700/0600, no symlinks or overwrites). Fields are allowlisted: no personal data or property IDs in files
- `button.py` — a "Refresh metadata" button per account
- `diagnostics.py` — provides debug data for HA diagnostics download (personal data redacted)
- `statistics.py` — optional backdated hourly statistics import for the Energy Dashboard

Energy Dashboard compatibility comes from sensors declaring `state_class: total`/`device_class: energy` in `sensor.py` — there is no separate `EnergyPlatform` integration file (a prior `energy.py` was removed; it was dead code that also triggered a blocking `import_module` warning at HA startup, since HA auto-imports any `<domain>/energy.py` module regardless of whether it's used).

## Testing

Tests use pytest; no live API calls. Most use mocks, but a MagicMock `hass` accepts attributes that don't exist, so test anything that calls Home Assistant APIs with the `real_hass` fixture. Key test infrastructure:

- `tests/conftest.py` — shared fixtures
- `tests/real_hass.py` — a real Home Assistant instance (`real_hass`) with the Red Energy API faked (`red_energy`)
- `tests/test_mocks.py` — mock API responses and fake property/usage data

When adding sensors, update both `sensor.py` and the corresponding sensor tests. When changing API response handling, update `data_validation.py` and `test_data_validation_errors.py`.

## HACS

`hacs.json` accepts only `name`, `country`, and `homeassistant` keys — do not add `domains` or `iot_class` there (those belong in `manifest.json`). Required GitHub repository topics: `home-assistant`, `homeassistant`, `custom-component`, `integration`.

## Enable Debug Logging

To diagnose issues, add to `configuration.yaml`:

```yaml
logger:
  logs:
    custom_components.red_energy: debug
```

Users paste these logs into public issues, so never log response bodies or personal data: log a payload's shape with `data_validation.describe_shape()`. Account and consumer numbers are deliberately logged. Address-derived (synthetic) property IDs are replaced by a logging filter (`data_validation.install_log_redaction`); a new module with a logger must be added to `_LOGGING_MODULES`. Don't log `entity_id`s (they're built from the address).
