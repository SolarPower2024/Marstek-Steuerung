"""FORK: runtime wrapper of the EEG grid target (docs/fork/10-eeg-netzvorgabe.md).

Reads the configured entities, keeps the state of the two oscillation brakes,
recalculates on source updates (those arriving together only once) plus a
periodic tick and notifies the sensor. The calculation itself lives in ``eeg_grid_target`` (pure).

A missing required source yields no result: the sensor goes unavailable and
the controller handles a missing consumption sensor as it always does, instead
of regulating on an invented number.
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.core import callback
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.util import dt as dt_util

from ..const.integration_const import (
    CONF_EGT_AC_MAX_AGE_S,
    CONF_EGT_BATTERY_AC_SENSOR,
    CONF_EGT_CAPACITY_KWH,
    CONF_EGT_COMMUNITY_IMPORT_SENSOR,
    CONF_EGT_ENABLED,
    CONF_EGT_EV_POWER_SENSOR,
    CONF_EGT_EV_THRESHOLD_W,
    CONF_EGT_EXPORT_SENSOR,
    CONF_EGT_FEED_IN_SENSOR,
    CONF_EGT_FORECAST_HYSTERESIS_KWH,
    CONF_EGT_MANUAL_SURPLUS_ENTITY,
    CONF_EGT_PHASE_LIMIT_ENABLED,
    CONF_EGT_PHASE_LIMIT_W,
    CONF_EGT_PHASE_SENSOR,
    CONF_EGT_PV_FORECAST_ENABLED,
    CONF_EGT_PV_ONLY_HOLD_MIN,
    CONF_EGT_PV_POWER_SENSOR,
    CONF_EGT_PV_REMAINING_FACTOR,
    CONF_EGT_PV_REMAINING_SAFETY,
    CONF_EGT_PV_REMAINING_SENSOR,
    CONF_EGT_PV_THRESHOLD_W,
    CONF_EGT_SOC_MAX_ENTITY,
    CONF_EGT_SOC_MIN_ENTITY,
    CONF_EGT_SOC_SENSOR,
    CONF_EGT_SOURCE_MAX_AGE_S,
    CONF_EGT_SUPPLIER_IMPORT_SENSOR,
    EGT_BUNDLE_S,
    EGT_DUE_MAX_AGE_S,
    EGT_ENTITY_KEYS,
    EGT_PARAM_DEFAULTS,
    EGT_REQUIRED_KEYS,
    EGT_TICK_S,
)
from .eeg_grid_target import (
    EegGridTargetInput,
    EegGridTargetParams,
    EegGridTargetResult,
    EegGridTargetSwitches,
    compute,
)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)


def egt_configured(data: dict[str, Any]) -> bool:
    """Enabled and every required source configured."""
    return bool(data.get(CONF_EGT_ENABLED)) and all(data.get(k) for k in EGT_REQUIRED_KEYS)


def egt_missing_keys(data: dict[str, Any]) -> list[str]:
    return [k for k in EGT_REQUIRED_KEYS if not data.get(k)]


def number_param(data: dict[str, Any], key: str) -> float:
    try:
        return float(data.get(key, EGT_PARAM_DEFAULTS[key]))
    except (TypeError, ValueError):
        return float(EGT_PARAM_DEFAULTS[key])


def params_from_data(data: dict[str, Any]) -> EegGridTargetParams:
    def num(key: str) -> float:
        return number_param(data, key)

    return EegGridTargetParams(
        phase_limit_w=num(CONF_EGT_PHASE_LIMIT_W),
        capacity_kwh=num(CONF_EGT_CAPACITY_KWH),
        pv_remaining_factor=num(CONF_EGT_PV_REMAINING_FACTOR),
        pv_remaining_safety=num(CONF_EGT_PV_REMAINING_SAFETY),
        pv_threshold_w=num(CONF_EGT_PV_THRESHOLD_W),
        ev_threshold_w=num(CONF_EGT_EV_THRESHOLD_W),
        ac_max_age_s=num(CONF_EGT_AC_MAX_AGE_S),
        forecast_hysteresis_kwh=num(CONF_EGT_FORECAST_HYSTERESIS_KWH),
        # Minutes in the form, seconds in the calculation.
        pv_only_hold_s=num(CONF_EGT_PV_ONLY_HOLD_MIN) * 60.0,
    )


def switches_from_data(data: dict[str, Any]) -> EegGridTargetSwitches:
    return EegGridTargetSwitches(
        phase_limit=bool(data.get(CONF_EGT_PHASE_LIMIT_ENABLED, True)),
        pv_forecast=bool(data.get(CONF_EGT_PV_FORECAST_ENABLED, True)),
    )


class EegGridTargetSource:
    """Keeps the EEG grid target up to date for one config entry."""

    def __init__(self, hass: HomeAssistant, entry: Any) -> None:
        self.hass = hass
        self.entry = entry
        self.result: EegGridTargetResult | None = None
        # Entity ID of the published sensor (set by the sensor itself, so a
        # renamed entity is recognised as the control sensor too).
        self.entity_id: str | None = None
        self.last_calculated = None
        # Brake state; deliberately not persisted (a restart decides freely).
        self._forecast_prev: bool | None = None
        self._pv_only_prev: bool | None = None
        self._pv_only_since: float | None = None
        self._listeners: list[Callable[[], None]] = []
        self._unsubs: list[Callable[[], None]] = []
        # Whether this real grid power (W) needs an immediate reaction (peak);
        # set by the controller.
        self.is_urgent: Callable[[float], bool] | None = None
        self._cancel_bundle: Callable[[], None] | None = None
        # Whether the surplus must be fresh (full charge due); set by the controller.
        self.surplus_must_be_fresh: Callable[[], bool] | None = None

    # --- lifecycle -------------------------------------------------------

    @property
    def data(self) -> dict[str, Any]:
        return dict(self.entry.data)

    def source_entities(self) -> list[str]:
        data = self.data
        return [data[k] for k in EGT_ENTITY_KEYS if data.get(k)]

    @callback
    def async_start(self) -> None:
        """Subscribe to the sources and calculate once immediately."""
        self.async_stop()
        entities = self.source_entities()
        if entities:
            self._unsubs.append(
                async_track_state_change_event(self.hass, entities, self._on_source)
            )
        self._unsubs.append(
            async_track_time_interval(
                self.hass, self._on_tick, timedelta(seconds=EGT_TICK_S)
            )
        )
        self.recalculate()

    @callback
    def async_stop(self) -> None:
        self._drop_bundle()
        for unsub in self._unsubs:
            try:
                unsub()
            except Exception:  # noqa: BLE001 - teardown must not raise
                pass
        self._unsubs = []

    @callback
    def add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        self._listeners.append(listener)

        def _remove() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return _remove

    @callback
    def _on_source(self, _event) -> None:
        """Bundle updates that arrive together into one calculation.

        One meter telegram writes several entities one after the other. A
        calculation in between mixes old and new values and starts a control
        cycle on them. The window counts from the first update, so steady
        updates cannot push the calculation back. A peak does not wait.
        """
        if getattr(self.hass, "loop", None) is None or self._peak_now():
            self.recalculate()
        elif self._cancel_bundle is None:
            self._cancel_bundle = async_call_later(
                self.hass, EGT_BUNDLE_S, self._on_bundle
            )

    @callback
    def _on_bundle(self, _now) -> None:
        self._cancel_bundle = None
        self.recalculate()

    @callback
    def _drop_bundle(self) -> None:
        if self._cancel_bundle is not None:
            self._cancel_bundle()
            self._cancel_bundle = None

    def _peak_now(self) -> bool:
        """Whether the real grid power needs an immediate reaction."""
        if self.is_urgent is None:
            return False
        data = self.data
        supplier = self._number(data.get(CONF_EGT_SUPPLIER_IMPORT_SENSOR))
        community = self._number(data.get(CONF_EGT_COMMUNITY_IMPORT_SENSOR))
        export = self._number(data.get(CONF_EGT_EXPORT_SENSOR))
        return self.is_urgent((supplier or 0.0) + (community or 0.0) - (export or 0.0))

    @callback
    def _on_tick(self, _now) -> None:
        self.recalculate()

    # --- reading ---------------------------------------------------------

    def _number(self, entity_id: str | None) -> float | None:
        if not entity_id:
            return None
        state = self.hass.states.get(entity_id)
        if state is None or state.state in ("unknown", "unavailable", None, ""):
            return None
        try:
            value = float(state.state)
        except (TypeError, ValueError):
            return None
        if value != value or value in (float("inf"), float("-inf")):
            return None
        return value

    def _age_s(self, entity_id: str | None) -> float | None:
        """Age of the last reported value (last_reported keeps a constant value fresh)."""
        if not entity_id:
            return None
        state = self.hass.states.get(entity_id)
        if state is None:
            return None
        stamp = getattr(state, "last_reported", None) or state.last_updated
        return (dt_util.utcnow() - stamp).total_seconds()

    def _frozen(self, entity_id: str | None, max_age_s: float) -> bool:
        """Whether a power value stopped updating while it was not 0.

        A power other than 0 changes all the time, so an old one is a source
        that hangs. An old 0 is normal: template sensors and cloud values are
        not written again while they stay 0 (no surplus at night).
        """
        if not self._number(entity_id):
            return False
        age = self._age_s(entity_id)
        return age is not None and age > max_age_s

    def meter_is_live(self, max_age_s: float) -> bool:
        """Whether there is a value and the own meter behind it still updates."""
        if self.result is None:
            return False
        return not self._meter_frozen_at_zero(max_age_s) and not any(
            self._frozen(self.data.get(key), max_age_s)
            for key in (CONF_EGT_SUPPLIER_IMPORT_SENSOR, CONF_EGT_EXPORT_SENSOR)
        )

    def _meter_frozen_at_zero(self, max_age_s: float) -> bool:
        """Whether the own grid meter hangs while all of its values are 0.

        One old 0 says nothing (see ``_frozen``), and supplier import and
        export are both 0 for hours while the community covers the house. But
        supplier import, export AND community import at 0 means no grid
        exchange at all; a live meter does not show that for minutes without
        writing a single value. Another power source must be fresh, otherwise
        Home Assistant itself has no new values and nothing can be told.
        Without an export sensor three zeros may simply be feed-in.
        """
        data = self.data
        meter = [
            data.get(key)
            for key in (
                CONF_EGT_SUPPLIER_IMPORT_SENSOR,
                CONF_EGT_EXPORT_SENSOR,
                CONF_EGT_COMMUNITY_IMPORT_SENSOR,
            )
        ]
        if any(self._number(entity_id) != 0 for entity_id in meter):
            return False
        if any((self._age_s(entity_id) or 0) <= max_age_s for entity_id in meter):
            return False
        for key in (
            CONF_EGT_PHASE_SENSOR,
            CONF_EGT_PV_POWER_SENSOR,
            CONF_EGT_BATTERY_AC_SENSOR,
            CONF_EGT_EV_POWER_SENSOR,
        ):
            age = self._age_s(data.get(key))
            if (
                age is not None
                and age <= max_age_s
                and self._number(data.get(key)) is not None
            ):
                return True
        return False

    def _surplus_entered_by_hand(self, surplus_w: float) -> bool:
        """Whether the surplus sensor passes on the value entered by hand.

        Such a value stays constant by design and must not count as frozen.
        """
        manual = self._number(self.data.get(CONF_EGT_MANUAL_SURPLUS_ENTITY))
        return manual is not None and abs(manual - surplus_w) < 1.0

    def build_input(self) -> EegGridTargetInput | None:
        data = self.data
        max_age = number_param(data, CONF_EGT_SOURCE_MAX_AGE_S)
        required = {
            key: self._number(data.get(key))
            for key in (
                CONF_EGT_SUPPLIER_IMPORT_SENSOR,
                CONF_EGT_COMMUNITY_IMPORT_SENSOR,
                CONF_EGT_FEED_IN_SENSOR,
                CONF_EGT_PV_POWER_SENSOR,
                CONF_EGT_PV_REMAINING_SENSOR,
                CONF_EGT_SOC_SENSOR,
                CONF_EGT_SOC_MAX_ENTITY,
                CONF_EGT_SOC_MIN_ENTITY,
            )
        }
        if any(v is None for v in required.values()):
            return None
        # The own meter behind the real grid power: frozen, no value. The import
        # from the community is not checked: it follows the other site's surplus
        # and is written only as often as that one, for a constant split the
        # sum with the supplier import stays right.
        if any(
            self._frozen(data.get(key), max_age)
            for key in (CONF_EGT_SUPPLIER_IMPORT_SENSOR, CONF_EGT_EXPORT_SENSOR)
        ):
            return None
        if self._meter_frozen_at_zero(max_age):
            return None
        surplus_max_age = max_age
        if self.surplus_must_be_fresh is not None and self.surplus_must_be_fresh():
            surplus_max_age = min(max_age, EGT_DUE_MAX_AGE_S)
        phase = data.get(CONF_EGT_PHASE_SENSOR)
        now = dt_util.utcnow().timestamp()
        return EegGridTargetInput(
            supplier_import_w=required[CONF_EGT_SUPPLIER_IMPORT_SENSOR],
            export_w=self._number(data.get(CONF_EGT_EXPORT_SENSOR)) or 0.0,
            community_import_w=required[CONF_EGT_COMMUNITY_IMPORT_SENSOR],
            community_feed_in_w=required[CONF_EGT_FEED_IN_SENSOR],
            pv_w=required[CONF_EGT_PV_POWER_SENSOR],
            pv_remaining_kwh=required[CONF_EGT_PV_REMAINING_SENSOR],
            soc=required[CONF_EGT_SOC_SENSOR],
            soc_max=required[CONF_EGT_SOC_MAX_ENTITY],
            soc_min=required[CONF_EGT_SOC_MIN_ENTITY],
            # Phase and AC may be missing: the formula has safe branches.
            phase_w=None if self._frozen(phase, max_age) else self._number(phase),
            battery_ac_w=self._number(data.get(CONF_EGT_BATTERY_AC_SENSOR)),
            battery_ac_age_s=self._age_s(data.get(CONF_EGT_BATTERY_AC_SENSOR)),
            ev_w=self._number(data.get(CONF_EGT_EV_POWER_SENSOR)) or 0.0,
            forecast_ok_prev=self._forecast_prev,
            pv_only_prev=self._pv_only_prev,
            pv_only_age_s=(
                now - self._pv_only_since if self._pv_only_since is not None else None
            ),
            surplus_stale=(
                required[CONF_EGT_FEED_IN_SENSOR] < 0
                and self._frozen(data.get(CONF_EGT_FEED_IN_SENSOR), surplus_max_age)
                and not self._surplus_entered_by_hand(required[CONF_EGT_FEED_IN_SENSOR])
            ),
        )

    # --- calculation -----------------------------------------------------

    @callback
    def recalculate(self) -> None:
        self._drop_bundle()  # this calculation reads the same values
        data = self.data
        previous = self.result
        inputs = self.build_input()
        if inputs is None:
            result = None
        else:
            try:
                result = compute(inputs, params_from_data(data), switches_from_data(data))
            except Exception:  # noqa: BLE001 - never crash the event loop
                _LOGGER.exception("EEG grid target: calculation failed")
                result = None
        self.result = result
        self.last_calculated = dt_util.utcnow()
        if result is not None:
            self._forecast_prev = result.forecast_ok
            # The timestamp moves only on an actual change, otherwise the hold
            # time would measure the distance between two calculations.
            if result.pv_only != self._pv_only_prev:
                self._pv_only_prev = result.pv_only
                self._pv_only_since = dt_util.utcnow().timestamp()
        self._log_changes(previous, result)
        for listener in list(self._listeners):
            listener()

    def _log_changes(
        self, before: EegGridTargetResult | None, now: EegGridTargetResult | None
    ) -> None:
        if now is None:
            if before is not None:
                _LOGGER.warning("EEG grid target: a required source is unavailable or frozen - no value")
            return
        if before is None:
            _LOGGER.info("EEG grid target: calculating")
            return
        for warning in sorted(set(now.warnings) - set(before.warnings)):
            _LOGGER.info("EEG grid target: warning %s", warning)
