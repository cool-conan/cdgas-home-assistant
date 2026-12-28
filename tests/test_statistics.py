"""Unit tests for the billing-month Recorder statistics."""

import sys
import types
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

# Windows installations without tzdata have no IANA database; HA always runs
# with Asia/Shanghai = UTC+8 for this integration.
BILLING_ZONE = timezone(timedelta(hours=8))
_zoneinfo = types.ModuleType("zoneinfo")
_zoneinfo.ZoneInfo = lambda key: BILLING_ZONE
sys.modules["zoneinfo"] = _zoneinfo


class StatisticData:
    def __init__(self, start, state, sum):
        self.start = start
        self.state = state
        self.sum = sum

    def __repr__(self):
        return f"StatisticData({self.start.isoformat()}, {self.state}, {self.sum})"


def _fake_module(name, **attrs):
    module = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    sys.modules[name] = module
    return module


def _load_statistics():
    for name in (
        "homeassistant",
        "homeassistant.components",
        "homeassistant.components.recorder",
        "homeassistant.helpers",
    ):
        _fake_module(name)
    _fake_module(
        "homeassistant.components.recorder.models",
        StatisticData=StatisticData,
        StatisticMeanType=types.SimpleNamespace(NONE="none"),
        StatisticMetaData=object,
    )
    _fake_module(
        "homeassistant.components.recorder.statistics",
        async_add_external_statistics=lambda *args, **kwargs: None,
    )
    _fake_module(
        "homeassistant.const",
        UnitOfVolume=types.SimpleNamespace(CUBIC_METERS="m³"),
    )
    _fake_module("homeassistant.core", HomeAssistant=object)
    _fake_module("homeassistant.helpers.storage", Store=object)
    package_dir = Path(__file__).resolve().parents[1] / "custom_components" / "cdgas"
    package = _fake_module("cdgas")
    package.__path__ = [str(package_dir)]
    _fake_module("cdgas.api", Bill=object, Snapshot=object)
    from cdgas import statistics

    return statistics


STATISTICS = _load_statistics()


class MonthlyStatisticsTest(unittest.TestCase):
    def test_current_month_settled_bill_is_included(self):
        """A bill settled on the 20th must not be dropped just because the month is current."""
        months = {"2026-10": 13.0, "2026-12": 65.0}
        rows = STATISTICS._monthly_statistics(months)
        self.assertEqual(
            [(row.start, row.state, row.sum) for row in rows if row.state > 0],
            [
                (datetime(2026, 10, 31, tzinfo=BILLING_ZONE), 13.0, 13.0),
                (datetime(2026, 12, 31, tzinfo=BILLING_ZONE), 65.0, 78.0),
            ],
        )
        starts = [row.start for row in rows]
        self.assertEqual(starts, sorted(starts))
        self.assertEqual(len(set(starts)), len(starts))

    def test_empty_months(self):
        self.assertEqual(STATISTICS._monthly_statistics({}), [])

    def test_cumulative_sum_across_years(self):
        months = {"2025-12": 10.0, "2026-12": 65.0}
        rows = STATISTICS._monthly_statistics(months)
        self.assertEqual([row.sum for row in rows if row.state > 0], [10.0, 75.0])
        self.assertEqual(
            [row.start.date() for row in rows if row.state > 0],
            [date(2025, 12, 31), date(2026, 12, 31)],
        )


if __name__ == "__main__":
    unittest.main()
