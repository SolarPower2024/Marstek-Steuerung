"""FORK: where the battery's energy came from and where it went.

See docs/fork/13-energie-dashboard.md. Based on upstream 2.1 (#994), for Home
Assistant's Energy dashboard option "Separately for grid, solar and home".

The split compares the real grid power ``g`` (+ import) with the grid power the
house would have without the battery, ``h = g + b`` (``b``: AC power of the
batteries, + discharging). Import the battery added came from the grid, export
it swallowed came from the sun; a discharge is the mirror of that.

Two differences to upstream:

* ``g`` is the REAL grid power. With the EEG grid target as control sensor the
  controller's own meter is a virtual one that sits near 0, and splitting on it
  would call every community charge solar.
* Import from the energy community (EEG) is solar power of a neighbour and counts
  as solar, not as grid. The community covers the house first, only what is left
  of its import is the battery's: ``eeg = community_import - max(h, 0)``.
"""
from __future__ import annotations

import logging
import math
from time import monotonic
from typing import TYPE_CHECKING, Any, NamedTuple

from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from ..const import DOMAIN
from ..const.integration_const import CONF_EGT_COMMUNITY_IMPORT_SENSOR
from ..control.residual_load import _battery_ac_power_w as battery_ac_power_w

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

# No entry_id in the key: the running totals must survive deleting and adding
# the integration again, which gives the entry a new id.
STORE_KEY = f"{DOMAIN}.battery_flows"
STORE_VERSION = 1
_SAVE_EVERY_S = 300.0
# Two samples further apart than this are a gap (restart, dead meter), not an
# interval to integrate over.
_MAX_INTERVAL_S = 60.0


class BatteryFlows(NamedTuple):
    """Battery flows over an interval (kWh) or at an instant (W), never negative.

    ``eeg_to_battery`` is part of ``solar_to_battery``, not a further source.
    """

    grid_to_battery: float
    solar_to_battery: float
    battery_to_home: float
    battery_to_grid: float
    eeg_to_battery: float


# What Home Assistant's Energy dashboard asks for, and the community share that
# exists only with the EEG grid target.
DASHBOARD_FLOWS = BatteryFlows._fields[:4]
EEG_FLOWS = BatteryFlows._fields[4:]


class FlowReading(NamedTuple):
    """One coherent look at the meters."""

    # What was read; an interval between two different sources is not integrated.
    source: tuple
    grid_w: float
    battery_w: float
    community_w: float  # import from the community, 0 without one


def split_energy(prev_w: float, curr_w: float, hours: float) -> tuple[float, float]:
    """Import and export kWh of one interval (trapezoid, split at a zero crossing)."""
    if (prev_w >= 0) == (curr_w >= 0):
        kwh = (prev_w + curr_w) / 2000.0 * hours
        return (kwh, 0.0) if kwh >= 0 else (0.0, -kwh)
    first_h = hours * abs(prev_w) / (abs(prev_w) + abs(curr_w))
    first = prev_w / 2000.0 * first_h
    second = curr_w / 2000.0 * (hours - first_h)
    return max(first, 0.0) + max(second, 0.0), max(-first, 0.0) + max(-second, 0.0)


def _flows(imp: float, exp: float, imp_wo: float, exp_wo: float, eeg: float) -> BatteryFlows:
    """Flows from the real totals and those without the battery (``_wo``)."""
    from_grid = max(imp - imp_wo, 0.0)
    eeg = min(max(eeg, 0.0), from_grid)
    return BatteryFlows(
        grid_to_battery=from_grid - eeg,
        solar_to_battery=max(exp_wo - exp, 0.0) + eeg,
        battery_to_home=max(imp_wo - imp, 0.0),
        battery_to_grid=max(exp - exp_wo, 0.0),
        eeg_to_battery=eeg,
    )


def _community_left_w(reading: FlowReading) -> float:
    """Community import the house does not use itself."""
    return max(reading.community_w - max(reading.grid_w + reading.battery_w, 0.0), 0.0)


def flows_w(reading: FlowReading) -> BatteryFlows:
    """Instantaneous flows in W."""
    without = reading.grid_w + reading.battery_w
    return _flows(
        max(reading.grid_w, 0.0), max(-reading.grid_w, 0.0),
        max(without, 0.0), max(-without, 0.0),
        _community_left_w(reading),
    )


def flows_kwh(prev: FlowReading, curr: FlowReading, hours: float) -> BatteryFlows:
    """Flows in kWh between two readings."""
    imp, exp = split_energy(prev.grid_w, curr.grid_w, hours)
    imp_wo, exp_wo = split_energy(
        prev.grid_w + prev.battery_w, curr.grid_w + curr.battery_w, hours
    )
    eeg = (_community_left_w(prev) + _community_left_w(curr)) / 2000.0 * hours
    return _flows(imp, exp, imp_wo, exp_wo, eeg)


def _real_grid_w(hass: HomeAssistant, controller: Any) -> tuple[str, float] | None:
    """Real grid power in W (+ import) and where it came from, or None.

    The real meter first, then the one behind the EEG grid target. The value of
    the EEG grid target itself is virtual and never used.
    """
    if getattr(controller, "offgrid_mode_enabled", False):
        return None
    view = getattr(controller, "_grid_view", None)
    if view is not None and view.has_physical:
        value = view.peek(hass.states, dt_util.utcnow())
        if value is not None:
            return "physical", value
    sensor = getattr(controller, "consumption_sensor", None)
    if not sensor:
        return None
    eeg = getattr(controller, "_eeg_grid_target", None)
    if eeg is not None and eeg.entity_id == sensor:
        return None if eeg.result is None else ("eeg", float(eeg.result.real_w))
    value = controller._apply_meter_transform(hass.states.get(sensor))
    return None if value is None else ("control", float(value))


def read_flows(hass: HomeAssistant, controller: Any) -> FlowReading | None:
    """Read the meters, or None without a usable grid or battery value."""
    grid = _real_grid_w(hass, controller)
    if grid is None or not math.isfinite(grid[1]):
        return None
    source, grid_w = grid
    names, battery_w = [], 0.0
    for coordinator in getattr(controller, "coordinators", ()):
        power = battery_ac_power_w(coordinator)
        if power is not None and math.isfinite(power):
            names.append(coordinator.name)
            battery_w += power
    if not names:
        return None
    eeg = getattr(controller, "_eeg_grid_target", None)
    community_w = None
    if eeg is not None:
        community_w = eeg._number(eeg.data.get(CONF_EGT_COMMUNITY_IMPORT_SENSOR))
    return FlowReading((source, *names), grid_w, battery_w, max(community_w or 0.0, 0.0))


class BatteryFlowTracker:
    """Running totals of the battery flows in kWh."""

    def __init__(self, hass: HomeAssistant, controller: Any) -> None:
        self._hass = hass
        self._controller = controller
        self._store: Store = Store(hass, STORE_VERSION, STORE_KEY)
        self.totals: dict[str, float] = dict.fromkeys(BatteryFlows._fields, 0.0)
        self._last: tuple[float, FlowReading] | None = None
        self._last_save = monotonic()
        self._error_logged = False

    async def async_load(self) -> None:
        try:
            data = await self._store.async_load()
        except Exception:  # noqa: BLE001 - a bad file must not stop setup
            _LOGGER.exception("Could not load the battery flow totals")
            return
        if not isinstance(data, dict):
            return
        for key in self.totals:
            try:
                value = float(data[key])
            except (KeyError, TypeError, ValueError):
                continue
            if math.isfinite(value) and value >= 0.0:
                self.totals[key] = value

    async def async_save(self) -> None:
        await self._store.async_save(dict(self.totals))

    def sample(self) -> None:
        """Add the interval since the last sample. Never disturbs the control cycle."""
        try:
            self._sample()
        except Exception:  # noqa: BLE001 - statistics must not stop the control
            self._last = None
            if not self._error_logged:
                self._error_logged = True
                _LOGGER.exception("Battery flow totals: sample failed")

    def _sample(self) -> None:
        now = monotonic()
        reading = read_flows(self._hass, self._controller)
        last, self._last = self._last, None if reading is None else (now, reading)
        if last is None or reading is None or last[1].source != reading.source:
            return
        seconds = now - last[0]
        if not 0 < seconds <= _MAX_INTERVAL_S:
            return
        flows = flows_kwh(last[1], reading, seconds / 3600.0)
        for key, kwh in flows._asdict().items():
            self.totals[key] += kwh
        if now - self._last_save >= _SAVE_EVERY_S:
            self._last_save = now
            self._store.async_delay_save(lambda: dict(self.totals), 0)
