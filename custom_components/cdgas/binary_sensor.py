"""Heating and settlement status."""

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import CdgasConfigEntry
from .entity import CdgasEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: CdgasConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add account heating and last bill settlement entities."""
    coordinator = entry.runtime_data
    async_add_entities(
        [Heating(coordinator, "heating"), BillSettled(coordinator, "bill_settled")]
    )


class Heating(CdgasEntity, BinarySensorEntity):
    """Whether the gas supplier classifies the card as a heating customer."""

    _attr_icon = "mdi:radiator"

    @property
    def is_on(self) -> bool | None:
        return self.coordinator.data.heating


class BillSettled(CdgasEntity, BinarySensorEntity):
    """Whether the latest available gas bill has been fully settled."""

    _attr_icon = "mdi:receipt-text-check-outline"

    @property
    def is_on(self) -> bool | None:
        bills = self.coordinator.data.bills
        status = bills[0].settlement if bills else None
        return status == "settled" if status is not None else None
