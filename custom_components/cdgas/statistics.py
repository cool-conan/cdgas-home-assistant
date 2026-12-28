"""Retain gas billing months and publish cumulative Recorder statistics."""

from calendar import monthrange
from collections import defaultdict
from collections.abc import Callable
from datetime import date, datetime, timedelta
from math import fsum
from zoneinfo import ZoneInfo

from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import async_add_external_statistics
from homeassistant.const import UnitOfVolume
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .api import Bill, Snapshot

BILLING_ZONE = ZoneInfo("Asia/Shanghai")
SOURCE = "cdgas"

type MonthlyTotals = dict[str, float]
type Ledger = dict[str, MonthlyTotals]


def _merge_months(
    archived: MonthlyTotals,
    months: dict[str, list[Bill]],
    amount: Callable[[Bill], float | None],
) -> MonthlyTotals:
    """Replace fully observed month totals, while retaining months outside the source window."""
    merged = archived.copy()
    for month, bills in months.items():
        amounts = [amount(bill) for bill in bills]
        if None not in amounts:
            merged[month] = fsum(value for value in amounts if value is not None)
    return merged


def _monthly_statistics(months: MonthlyTotals) -> list[StatisticData]:
    """Place each settled billing month's increment on its last calendar day.

    Chengdu Gas settles around the 20th, so the newest bill often belongs to
    the current calendar month and must still be included.
    """
    rows: list[StatisticData] = []
    total = 0.0
    for month, value in sorted(months.items()):
        period = date.fromisoformat(f"{month}-01")
        start = datetime(
            period.year,
            period.month,
            monthrange(period.year, period.month)[1],
            tzinfo=BILLING_ZONE,
        )
        # Rewrite the preceding baseline too, so loading an older month later
        # cannot leave a stale zero between two cumulative readings.
        rows.append(
            StatisticData(start=start - timedelta(hours=1), state=0.0, sum=total)
        )
        total = round(total + value, 8)
        rows.append(StatisticData(start=start, state=value, sum=total))
    return rows


class BillingStatistics:
    """Keep a durable per-card archive and upsert the same Recorder series on each change."""

    def __init__(self, hass: HomeAssistant, card_key: str) -> None:
        self._hass = hass
        self._card_key = card_key
        self._store: Store[Ledger] = Store(hass, 1, f"{SOURCE}.statistics.{card_key}")
        self._ledger: Ledger | None = None
        self._published: dict[str, list[StatisticData]] = {}

    @property
    def recent_months(self) -> list[dict[str, str | float | None]]:
        """Expose archived monthly totals for the dashboard's latest 12-month chart."""
        ledger = self._ledger or {}
        usage = ledger.get("usage", {})
        cost = ledger.get("cost", {})
        months = sorted(usage.keys() | cost.keys())[-12:]
        return [
            {"month": month, "usage": usage.get(month), "charge": cost.get(month)}
            for month in months
        ]

    async def async_load(self) -> None:
        """Load archived months for display even when the live API is unavailable."""
        if self._ledger is None:
            self._ledger = await self._store.async_load() or {}

    async def async_import(self, snapshot: Snapshot) -> None:
        """Retain older months and reapply all affected cumulative totals after a revision."""
        await self.async_load()
        ledger = self._ledger or {}
        grouped: dict[str, list[Bill]] = defaultdict(list)
        for bill in snapshot.bills:
            grouped[bill.month].append(bill)
        updated = {
            "usage": _merge_months(
                ledger.get("usage", {}), grouped, lambda b: b.usage_m3
            ),
            "cost": _merge_months(
                ledger.get("cost", {}), grouped, lambda b: b.charge_cny
            ),
        }
        if updated != self._ledger:
            await self._store.async_save(updated)
            self._ledger = updated

        for key, label, unit, unit_class in (
            ("usage", "月度账单用气量", UnitOfVolume.CUBIC_METERS, "volume"),
            ("cost", "月度账单燃气费", "CNY", None),
        ):
            rows = _monthly_statistics(updated[key])
            if not rows or rows == self._published.get(key):
                continue
            metadata = StatisticMetaData(
                statistic_id=f"{SOURCE}:monthly_{key}_{self._card_key}",
                source=SOURCE,
                name=f"成都燃气 · {label} · ••••{snapshot.card_suffix}",
                unit_of_measurement=unit,
                unit_class=unit_class,
                has_sum=True,
                has_mean=False,
                mean_type=StatisticMeanType.NONE,
            )
            async_add_external_statistics(self._hass, metadata, rows)
            self._published[key] = rows
