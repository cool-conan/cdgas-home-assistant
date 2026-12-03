"""Common entities for the configured gas card."""

from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import DOMAIN, CdgasCoordinator


class CdgasEntity(CoordinatorEntity[CdgasCoordinator]):
    """Group billing entities by stable card identity."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: CdgasCoordinator, key: str) -> None:
        super().__init__(coordinator)
        self._attr_translation_key = key
        self._attr_unique_id = f"{coordinator.card_key}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, coordinator.card_key)},
            name=f"Chengdu Gas ••••{coordinator.data.card_suffix}",
            manufacturer="Chengdu Gas",
            entry_type=DeviceEntryType.SERVICE,
        )

    @property
    def extra_state_attributes(self) -> dict:
        return {"data_stale": self.coordinator.data.stale}
