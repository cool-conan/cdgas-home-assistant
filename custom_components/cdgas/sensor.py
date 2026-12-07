"""Billing and tariff sensors."""

from collections.abc import Callable
from dataclasses import asdict, dataclass

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE, UnitOfVolume
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import CdgasConfigEntry, CdgasCoordinator
from .api import Snapshot, Tier
from .entity import CdgasEntity


@dataclass(frozen=True, kw_only=True)
class CdgasSensorDescription(SensorEntityDescription):
    """Read one value from the coordinator snapshot."""

    value: Callable[[Snapshot], str | float | None]
    tier_number: int | None = None


def _used_percent(tier: Tier | None) -> float | None:
    if tier is None or not tier.total_m3 or tier.total_m3 < 0 or tier.used_m3 is None:
        return None
    return round(100 * tier.used_m3 / tier.total_m3, 2)


SENSORS = (
    CdgasSensorDescription(
        key="arrears",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement="CNY",
        value=lambda data: data.arrears_cny,
    ),
    CdgasSensorDescription(
        key="bill_month",
        icon="mdi:calendar-month",
        value=lambda data: data.bills[0].month if data.bills else None,
    ),
    CdgasSensorDescription(
        key="bill_usage",
        device_class=SensorDeviceClass.GAS,
        native_unit_of_measurement=UnitOfVolume.CUBIC_METERS,
        value=lambda data: data.bills[0].usage_m3 if data.bills else None,
    ),
    CdgasSensorDescription(
        key="bill_charge",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement="CNY",
        value=lambda data: data.bills[0].charge_cny if data.bills else None,
    ),
    CdgasSensorDescription(
        key="bill_arrears",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement="CNY",
        value=lambda data: data.bills[0].arrears_cny if data.bills else None,
    ),
    *(
        CdgasSensorDescription(
            key=f"tier_{level}_remaining",
            tier_number=level,
            native_unit_of_measurement=UnitOfVolume.CUBIC_METERS,
            icon="mdi:counter",
            value=lambda data, level=level: (
                data.tiers.get(level, Tier(None, None)).remaining_m3
            ),
        )
        for level in (1, 2)
    ),
    *(
        CdgasSensorDescription(
            key=f"tier_{level}_used_percent",
            tier_number=level,
            native_unit_of_measurement=PERCENTAGE,
            icon="mdi:meter-gas",
            value=lambda data, level=level: _used_percent(data.tiers.get(level)),
        )
        for level in (1, 2)
    ),
    *(
        CdgasSensorDescription(
            key=f"tier_{level}_price",
            native_unit_of_measurement="CNY/m³",
            icon="mdi:currency-cny",
            value=lambda data, level=level: (
                data.tiers.get(level, Tier(None, None)).price_cny_per_m3
            ),
        )
        for level in (1, 2, 3)
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: CdgasConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add current billing and tariff entities."""
    coordinator = entry.runtime_data
    async_add_entities([
        *(CdgasSensor(coordinator, description) for description in SENSORS),
        CdgasMeterSensor(coordinator),
    ])


class CdgasMeterSensor(CdgasEntity, SensorEntity):
    """Expose the cumulative reading when the portal confirms remote data."""

    _attr_device_class = SensorDeviceClass.GAS
    _attr_native_unit_of_measurement = UnitOfVolume.CUBIC_METERS
    _attr_state_class = SensorStateClass.TOTAL_INCREASING

    def __init__(self, coordinator: CdgasCoordinator) -> None:
        super().__init__(coordinator, "remote_meter_reading")
        self.entity_id = f"sensor.cdgas_{coordinator.card_key[:12]}_remote_meter_reading"

    @property
    def available(self) -> bool:
        return super().available and self.coordinator.data.meter_reading is not None

    @property
    def native_value(self) -> float | None:
        reading = self.coordinator.data.meter_reading
        return reading.volume_m3 if reading is not None else None

    @property
    def extra_state_attributes(self) -> dict:
        attributes = super().extra_state_attributes
        if (reading := self.coordinator.data.meter_reading) is not None:
            attributes["read_at"] = reading.read_at
        return attributes


class CdgasSensor(CdgasEntity, SensorEntity):
    """Expose a current amount or the recent bill list."""

    entity_description: CdgasSensorDescription

    def __init__(
        self, coordinator: CdgasCoordinator, description: CdgasSensorDescription
    ) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description
        if description.native_unit_of_measurement == PERCENTAGE:
            self.entity_id = (
                f"sensor.cdgas_{coordinator.card_key[:12]}_{description.key}"
            )

    @property
    def native_value(self) -> str | float | None:
        return self.entity_description.value(self.coordinator.data)

    @property
    def extra_state_attributes(self) -> dict:
        attributes = super().extra_state_attributes
        if self.entity_description.key == "bill_month":
            return attributes | {
                "recent_bills": [
                    asdict(bill) for bill in self.coordinator.data.bills[:12]
                ],
                "monthly_bill_history": self.coordinator.statistics.recent_months,
            }
        if (level := self.entity_description.tier_number) is not None:
            tier = self.coordinator.data.tiers.get(level)
            if tier is not None:
                attributes.update(total_m3=tier.total_m3, used_m3=tier.used_m3)
                if self.native_unit_of_measurement != PERCENTAGE:
                    return attributes
                attributes["remaining_m3"] = tier.remaining_m3
                if tier.remaining_m3 is not None and tier.total_m3 is not None:
                    attributes["quota_summary"] = (
                        f"{tier.remaining_m3:g}/{tier.total_m3:g} m³"
                    )
                return attributes
        return attributes
