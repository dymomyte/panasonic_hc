"""Hourly energy statistics from the controller's hourly ring."""

from __future__ import annotations

import asyncio
import datetime
import logging

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import EnergyConverter

from .const import DOMAIN
from .panasonic_hc import PanasonicHC

_LOGGER = logging.getLogger(__name__)

HOUR = datetime.timedelta(hours=1)
# How far past now an hour may seem to end before the clock and the ring are taken to disagree.
FUTURE_SLACK = datetime.timedelta(minutes=15)


class HourlyEnergyStatistics:
    """Each hour's energy as a long-term statistic, recorded at the hour it was used.

    Daily Energy only learns an hour's figure when the controller stores it, about half an
    hour after the hour ends, so its statistics put each hour in the hour after (and a day's
    last hour in the next day). This writes the controller's own figure for every hour to
    the statistic panasonic_hc:<address>_energy, for the Energy dashboard.

    Hours are only added after the newest one already recorded, so a recorded hour is never
    changed. The ring holds yesterday and today by the controller's clock: hours that left it
    while Home Assistant was not reading it are missing. In a time zone with a half-hour
    offset, each hour is recorded at the nearest whole UTC hour.
    """

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, thermostat: PanasonicHC
    ) -> None:
        """Initialize the hourly statistics writer."""

        self._hass = hass
        self._entry = entry
        self._thermostat = thermostat
        address = thermostat.mac_address.replace(":", "").lower()
        self.statistic_id = f"{DOMAIN}:{address}_energy"
        self._last: tuple[datetime.datetime, float] | None = None  # newest hour, its sum
        self._loaded = False  # _last read from the database
        self._handled: datetime.datetime | None = None  # newest ring hour already handed on
        self._lock = asyncio.Lock()

    @callback
    def async_on_update(self) -> None:
        """Write any hours newer than the newest recorded one."""

        hours = self._thermostat.energy_hours
        if not hours or "recorder" not in self._hass.config.components:
            return
        if hours[-1][0] == self._handled:
            return
        self._handled = hours[-1][0]
        self._entry.async_create_background_task(
            self._hass, self._async_write(list(hours)), f"{DOMAIN} hourly energy"
        )

    async def _async_write(self, hours: list[tuple[datetime.datetime, float]]) -> None:
        async with self._lock:
            if not self._loaded:
                last = await get_instance(self._hass).async_add_executor_job(
                    get_last_statistics, self._hass, 1, self.statistic_id, False, {"sum"}
                )
                if rows := last.get(self.statistic_id):
                    self._last = (
                        dt_util.utc_from_timestamp(rows[0]["start"]),
                        rows[0].get("sum") or 0.0,
                    )
                self._loaded = True

            if hours[-1][0] + HOUR > dt_util.utcnow() + FUTURE_SLACK:
                # An hour that has not ended yet: the clock reading and the ring disagree.
                _LOGGER.debug("Hourly energy: newest hour %s is in the future", hours[-1])
                return
            after, total = self._last if self._last is not None else (None, 0.0)
            statistics = []
            for start, kwh in hours:
                if after is not None and start <= after:
                    continue
                total = round(total + kwh, 1)
                statistics.append(StatisticData(start=start, state=kwh, sum=total))
            if not statistics:
                return
            async_add_external_statistics(self._hass, self._metadata(), statistics)
            self._last = (statistics[-1]["start"], total)
            _LOGGER.debug(
                "Hourly energy: recorded %s hours, %s to %s, sum %s kWh",
                len(statistics),
                statistics[0]["start"],
                statistics[-1]["start"],
                total,
            )

    def _metadata(self) -> StatisticMetaData:
        devices = dr.async_entries_for_config_entry(dr.async_get(self._hass), self._entry.entry_id)
        name = (devices[0].name_by_user or devices[0].name) if devices else self._entry.title
        return StatisticMetaData(
            mean_type=StatisticMeanType.NONE,
            has_sum=True,
            name=f"{name} Hourly Energy",
            source=DOMAIN,
            statistic_id=self.statistic_id,
            unit_class=EnergyConverter.UNIT_CLASS,
            unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        )
