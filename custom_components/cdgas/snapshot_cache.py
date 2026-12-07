"""Save the most recent successful read for one configured gas card."""

from dataclasses import asdict

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .api import Bill, MeterReading, Snapshot, Tier


class SnapshotCache:
    """Restore entity values without storing login credentials or session secrets."""

    def __init__(self, hass: HomeAssistant, card_key: str) -> None:
        self._card_key = card_key
        self._store: Store[dict] = Store(
            hass, 1, f"cdgas.snapshot.{card_key}", private=True
        )
        self.snapshot: Snapshot | None = None

    async def async_load(self) -> None:
        """Load a previously verified snapshot for the configured card."""
        data = await self._store.async_load()
        if not isinstance(data, dict) or data.get("card_key") != self._card_key:
            return
        try:
            meter = data.get("meter_reading")
            self.snapshot = Snapshot(
                card_key=self._card_key,
                card_suffix=data["card_suffix"],
                arrears_cny=data["arrears_cny"],
                heating=data["heating"],
                tiers={
                    int(level): Tier(**value) for level, value in data["tiers"].items()
                },
                bills=tuple(Bill(**value) for value in data["bills"]),
                meter_reading=MeterReading(**meter) if isinstance(meter, dict) else None,
            )
        except (AttributeError, KeyError, TypeError, ValueError):
            self.snapshot = None

    async def async_save(self, snapshot: Snapshot) -> None:
        """Persist a new successful read atomically."""
        if snapshot != self.snapshot:
            data = asdict(snapshot)
            data["tiers"] = {str(level): tier for level, tier in data["tiers"].items()}
            await self._store.async_save(data)
            self.snapshot = snapshot

    async def async_invalidate(self) -> None:
        """Drop cached values when the account or configured card is rejected."""
        if self.snapshot is not None:
            self.snapshot = None
            await self._store.async_remove()
