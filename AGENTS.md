# AGENTS.md

Single Home Assistant custom integration: `custom_components/cdgas` (domain `cdgas`). No tests, CI, packaging, or lint config in this repo. Verified against Home Assistant Core 2026.10.2; run it by copying `custom_components/cdgas` into an HA config directory and restarting HA at `<config>/custom_components/cdgas/manifest.json`.

## Key files and flow

- `api.py`: async client for the Chengdu Gas mobile web API (m.cdgas.com). All operations are read-only queries.
- `__init__.py`: `CdgasCoordinator` polls `CdgasClient.snapshot()` every 6h. Registers response-only service `cdgas.get_bill_history` (returns one page, not stored).
- `config_flow.py`: validates credentials by calling `snapshot()`, binds the entry's unique ID to the current default card (`card_key = sha256(consNo)`).
- `sensor.py` / `binary_sensor.py`: entity descriptions keyed by `translation_key`; `sensor.py` entity list, `services.yaml`, and both `translations/en.json` + `translations/zh-Hans.json` must be kept in sync.
- `snapshot_cache.py` / `statistics.py`: persistent HA `Store` data, see below.

## Protocol quirks (api.py)

- Handshake requires: GET portal entry page first (no redirects), a fresh 1024-bit client RSA key per login, `/sec/serverKey` key exchange, then AES-ECB-encrypted JSON POSTs and RSA-encrypted AES keys. Keep `MOBILE_USER_AGENT`; the portal rejects generic/desktop clients.
- Session expiry codes: `110`, `120`, `401`, plus `999` specifically from `/my/getUserInfo`. `_authenticated` re-logs in once on `SessionExpired`.
- Invalid login is inferred from Chinese `msg` substrings (no reliable error code).
- `_all_bills` pages with `HISTORY_PAGE_SIZE=50` and rejects incomplete or shifting results (checks page/totalCount/duplicate IDs). Service pagination uses `BILL_PAGE_SIZE=10`.
- Remote meter `/readMeter/flowData` is optional: failures return `None` and must not break billing fetches.
- All timestamps/statistics use `Asia/Shanghai`; dates are stored/compared as `YYYY-MM`.

## Coordinator and persistence behavior

- On `CdgasError`, keep last good data with `stale=True` and retry in 5 min; entities expose `data_stale` attribute. On success restore 6h interval.
- `InvalidAuth` -> `ConfigEntryAuthFailed`; `InvalidAuth`/`CardChanged`/`NoCard` invalidate the cached snapshot. A changed default card in the portal stops updates (`CardChanged`) until the user switches back or adds a new entry.
- `Snapshot` cached via `Store` key `cdgas.snapshot.{card_key}` (never stores credentials/session secrets). Changing `Snapshot`/`Tier`/`Bill` fields requires keeping `snapshot_cache.py` load/save compatible (new fields need defaults/optional handling).
- `BillingStatistics` archives monthly usage/cost in `cdgas.statistics.{card_key}`, retaining months outside the API's rolling window, and upserts external statistics `cdgas:monthly_usage_{card_key}` / `cdgas:monthly_cost_{card_key}` (manifest depends on `recorder`). Only closed months are published, at month-end with a baseline row 1h earlier.
- Config flow passes a freshly verified client+snapshot to the first coordinator refresh via `remember_verified_login` (60s in-memory bridge) to avoid duplicate logins; preserve this when changing setup/reauth.

## Safety

- Credentials are stored in HA config entries; cached stores must not contain login credentials or session tokens.
- Keep test/debug output free of phone numbers, card numbers, and bill data.
