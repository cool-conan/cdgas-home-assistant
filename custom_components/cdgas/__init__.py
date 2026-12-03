"""Chengdu Gas for Home Assistant."""

import logging
from dataclasses import asdict, replace
from datetime import timedelta

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, Platform
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util.hass_dict import HassKey

from .api import CardChanged, CdgasClient, CdgasError, InvalidAuth, NoCard, Snapshot
from .snapshot_cache import SnapshotCache
from .statistics import BillingStatistics

DOMAIN = "cdgas"
PLATFORMS = (Platform.SENSOR, Platform.BINARY_SENSOR)
SERVICE_HISTORY = "get_bill_history"
POLL_INTERVAL = timedelta(hours=6)
STALE_RETRY_INTERVAL = timedelta(minutes=5)
_LOGGER = logging.getLogger(__name__)
_VERIFIED_LOGINS: HassKey[dict[str, tuple[CdgasClient, Snapshot]]] = HassKey(
    "cdgas_verified_logins"
)

_INITIAL_FAILURES: HassKey[dict[str, str]] = HassKey("cdgas_initial_failures")

type CdgasConfigEntry = ConfigEntry[CdgasCoordinator]


def remember_verified_login(
    hass: HomeAssistant, client: CdgasClient, snapshot: Snapshot
) -> None:
    """Pass a successful manual login to the entry's first refresh in memory."""
    pending = hass.data.setdefault(_VERIFIED_LOGINS, {})
    verified = (client, snapshot)
    pending[snapshot.card_key] = verified

    @callback
    def discard(_now) -> None:
        if pending.get(snapshot.card_key) is verified:
            pending.pop(snapshot.card_key)

    async_call_later(hass, 60, discard)


class CdgasCoordinator(DataUpdateCoordinator[Snapshot]):
    """Poll one configured default gas card."""

    def __init__(self, hass: HomeAssistant, entry: CdgasConfigEntry) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            config_entry=entry,
            update_interval=POLL_INTERVAL,
            always_update=False,
        )
        self.card_key = entry.data["card_key"]
        verified = hass.data.get(_VERIFIED_LOGINS, {}).pop(self.card_key, None)
        if verified is None:
            self.client = CdgasClient(
                async_get_clientsession(hass),
                entry.data[CONF_USERNAME],
                entry.data[CONF_PASSWORD],
            )
            self._initial_snapshot = None
        else:
            self.client, self._initial_snapshot = verified
        self.statistics = BillingStatistics(hass, self.card_key)
        self.cache = SnapshotCache(hass, self.card_key)
        self._initial_failures = hass.data.setdefault(_INITIAL_FAILURES, {})

    async def _async_setup(self) -> None:
        await self.cache.async_load()
        await self.statistics.async_load()

    def _log_initial_failure(self, error: CdgasError) -> None:
        reason = str(error)
        if self._initial_failures.get(self.card_key) != reason:
            self._initial_failures[self.card_key] = reason
            _LOGGER.warning("Chengdu Gas first refresh failed: %s", reason)

    async def _async_update_data(self) -> Snapshot:
        try:
            if (snapshot := self._initial_snapshot) is None:
                snapshot = await self.client.snapshot(self.card_key)
            self._initial_snapshot = None
        except (InvalidAuth, CardChanged, NoCard) as err:
            self.update_interval = POLL_INTERVAL
            if self.data is None:
                self._log_initial_failure(err)
            await self.cache.async_invalidate()
            if isinstance(err, InvalidAuth):
                raise ConfigEntryAuthFailed(str(err)) from err
            raise UpdateFailed(str(err)) from err
        except CdgasError as err:
            if self.data is None:
                self._log_initial_failure(err)
            cached = (
                self.data
                if self.last_update_success and self.data is not None
                else self.cache.snapshot
            )
            if cached is None:
                raise UpdateFailed(str(err)) from err
            self.update_interval = STALE_RETRY_INTERVAL
            if self.data is None or not self.data.stale:
                _LOGGER.warning(
                    "Keeping last Chengdu Gas data, retrying in 5 minutes: %s", err
                )
                return replace(cached, stale=True)
            _LOGGER.debug("Chengdu Gas retry still failing: %s", err)
            return self.data

        self.update_interval = POLL_INTERVAL
        had_startup_failure = self._initial_failures.pop(self.card_key, None)
        if had_startup_failure or (self.data is not None and self.data.stale):
            _LOGGER.info("Chengdu Gas data is current again")
        try:
            await self.cache.async_save(snapshot)
        except (HomeAssistantError, OSError) as err:
            _LOGGER.warning("Could not save the last Chengdu Gas read: %s", err)
        try:
            await self.statistics.async_import(snapshot)
        except (HomeAssistantError, OSError) as err:
            _LOGGER.warning("Could not save Chengdu Gas billing statistics: %s", err)
        return snapshot


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Register the read-only bill history action."""

    async def get_bill_history(call: ServiceCall) -> dict:
        entry = hass.config_entries.async_get_entry(call.data["config_entry_id"])
        if (
            entry is None
            or entry.domain != DOMAIN
            or entry.state is not ConfigEntryState.LOADED
        ):
            raise HomeAssistantError("Select a loaded Chengdu Gas configuration entry")
        coordinator = getattr(entry, "runtime_data", None)
        if coordinator is None:
            raise HomeAssistantError("The selected Chengdu Gas entry is unavailable")
        try:
            result = await coordinator.client.bill_page(
                coordinator.card_key, call.data["page"]
            )
        except InvalidAuth as err:
            entry.async_start_reauth(hass)
            raise HomeAssistantError(str(err)) from err
        except CdgasError as err:
            raise HomeAssistantError(str(err)) from err
        return asdict(result) | {"bills": [asdict(bill) for bill in result.bills]}

    hass.services.async_register(
        DOMAIN,
        SERVICE_HISTORY,
        get_bill_history,
        schema=vol.Schema(
            {
                vol.Required("config_entry_id"): cv.string,
                vol.Optional("page", default=1): vol.All(
                    vol.Coerce(int), vol.Range(min=1)
                ),
            }
        ),
        supports_response=SupportsResponse.ONLY,
    )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: CdgasConfigEntry) -> bool:
    """Set up sensors after the first successful refresh."""
    coordinator = CdgasCoordinator(hass, entry)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: CdgasConfigEntry) -> bool:
    """Unload the config entry and its platforms."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
