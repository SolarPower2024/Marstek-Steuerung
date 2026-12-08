"""FORK: evcc interface (docs/fork/12-evcc-schnittstelle.md).

evcc writes a request (normal / grid_charge / hold), a grid charge power and,
as sign of life, the peak limit at least once per quarter hour. The controller
regulates itself and falls back to "normal" without a sign of life.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from custom_components.omnibattery import ChargeDischargeController
from custom_components.omnibattery.const import (
    CONFIG_NUMBER_DEFINITIONS,
    CONF_CAPACITY_PROTECTION_LIMIT,
    CONF_EVCC_HEARTBEAT_TIMEOUT_MIN,
    DOMAIN,
)
from custom_components.omnibattery.control import evcc_interface as evcc
from custom_components.omnibattery.control.evcc_interface import (
    EvccInterface,
    evcc_alive,
    grid_charge_power,
    heartbeat_deadline,
)
from custom_components.omnibattery.number import (
    EvccGridChargePowerNumber,
    MarstekConfigNumberEntity,
)
from custom_components.omnibattery.select import EvccRequestSelect
from custom_components.omnibattery.sensors.aggregate_sensors import EvccInterfaceSensor

from .test_control_sample_scheduling import _main_controller, _state
from .test_cp_chatter_fixes import _cp_controller

UTC = timezone.utc
Q = datetime(2026, 12, 7, 12, 15, tzinfo=UTC)  # start of a quarter
_DT = "custom_components.omnibattery.dt_util.utcnow"


# --- sign of life -------------------------------------------------------------

def test_no_write_is_no_sign_of_life():
    assert evcc_alive(None, Q) is False


def test_write_in_running_quarter_counts():
    assert evcc_alive(Q + timedelta(minutes=1), Q + timedelta(minutes=14, seconds=59))


def test_same_value_write_counts_by_time_not_by_change():
    """Only the time of the write matters: the interface stores no value."""
    iface = EvccInterface()
    iface.record_limit_write(Q - timedelta(minutes=10))
    assert iface.alive(Q + timedelta(minutes=5)) is False
    iface.record_limit_write(Q + timedelta(minutes=5))  # same limit again
    assert iface.alive(Q + timedelta(minutes=5)) is True


@pytest.mark.parametrize(
    "now, alive",
    [
        (Q + timedelta(seconds=119), True),   # grace: previous quarter counts
        (Q + timedelta(seconds=120), False),  # grace over
        (Q + timedelta(minutes=10), False),
    ],
)
def test_grace_two_minutes_into_next_quarter(now, alive):
    written = Q - timedelta(minutes=14)  # early in the previous quarter
    assert evcc_alive(written, now) is alive


def test_write_two_quarters_back_never_counts():
    assert evcc_alive(Q - timedelta(minutes=16), Q + timedelta(seconds=30)) is False


def test_shorter_timeout_is_optional():
    written = Q + timedelta(minutes=1)
    now = Q + timedelta(minutes=7)
    assert evcc_alive(written, now, timeout_min=0) is True
    assert evcc_alive(written, now, timeout_min=10) is True
    assert evcc_alive(written, now, timeout_min=5) is False


def test_timeout_does_not_extend_the_quarter_rule():
    written = Q - timedelta(minutes=14)
    assert evcc_alive(written, Q + timedelta(minutes=3), timeout_min=15) is False


def test_heartbeat_deadline():
    written = Q + timedelta(minutes=3)
    assert heartbeat_deadline(written) == Q + timedelta(minutes=17)
    assert heartbeat_deadline(written, 5) == Q + timedelta(minutes=8)
    assert heartbeat_deadline(None) is None


def test_start_without_write_acts_as_normal():
    """After a (re)start the request is restored, the sign of life is not."""
    iface = EvccInterface()
    iface.set_request(evcc.REQUEST_GRID_CHARGE)
    assert iface.effective_request(Q) == evcc.REQUEST_NORMAL
    assert iface.state(Q) == evcc.STATUS_NO_EVCC
    iface.record_limit_write(Q)
    assert iface.effective_request(Q + timedelta(seconds=5)) == evcc.REQUEST_GRID_CHARGE
    assert iface.state(Q + timedelta(seconds=5)) == evcc.STATUS_GRID_CHARGE


def test_unknown_request_is_refused():
    iface = EvccInterface()
    assert iface.set_request("boost") is False
    assert iface.request == evcc.REQUEST_NORMAL


def test_status_attributes():
    iface = EvccInterface()
    iface.set_request(evcc.REQUEST_HOLD)
    iface.record_limit_write(Q)
    iface.hold_mode = evcc.HOLD_MODE_PEAKS_ONLY
    status = iface.status(Q + timedelta(minutes=1))
    assert status["state"] == "hold"
    assert status["heartbeat"] == "ok"
    assert status["limit_written_at"] == Q
    assert status["hold_mode"] == "peaks_only"
    expired = iface.status(Q + timedelta(minutes=30))
    assert expired["state"] == "no_evcc"
    assert expired["heartbeat"] == "expired"
    assert expired["effective_request"] == "normal"
    assert expired["hold_mode"] is None


# --- grid charge power (pure) --------------------------------------------------

def test_grid_charge_full_power_with_room():
    r = grid_charge_power(requested_w=1500, max_w=2500, min_w=30, headroom_w=5000)
    assert (r.power_w, r.limited_by, r.paused) == (1500, None, False)


def test_grid_charge_is_cut_to_the_room_under_the_limit():
    """Not only paused: cut down to what the limit leaves, in 50 W steps."""
    r = grid_charge_power(requested_w=2000, max_w=2500, min_w=30, headroom_w=1234)
    assert (r.power_w, r.limited_by) == (1200, evcc.LIMITED_PEAK)


def test_grid_charge_battery_limit():
    r = grid_charge_power(requested_w=4000, max_w=2500, min_w=30, headroom_w=None)
    assert (r.power_w, r.limited_by) == (2500, evcc.LIMITED_BATTERY)


def test_grid_charge_pauses_without_room_and_resumes_with_margin():
    r = grid_charge_power(requested_w=2000, max_w=2500, min_w=30, headroom_w=20)
    assert (r.power_w, r.paused) == (0, True)
    r = grid_charge_power(requested_w=2000, max_w=2500, min_w=30, headroom_w=150,
                          paused=True)
    assert (r.power_w, r.paused) == (0, True)
    r = grid_charge_power(requested_w=2000, max_w=2500, min_w=30, headroom_w=260,
                          paused=True)
    assert (r.power_w, r.paused) == (250, False)


def test_grid_charge_lowered_at_once_raised_in_steps():
    down = grid_charge_power(requested_w=2000, max_w=2500, min_w=30, headroom_w=950,
                             last_w=1000)
    assert down.power_w == 950
    small_up = grid_charge_power(requested_w=2000, max_w=2500, min_w=30,
                                 headroom_w=1060, last_w=1000)
    assert small_up.power_w == 1000
    big_up = grid_charge_power(requested_w=2000, max_w=2500, min_w=30,
                               headroom_w=1120, last_w=1000)
    assert big_up.power_w == 1100


def test_grid_charge_zero_request():
    r = grid_charge_power(requested_w=0, max_w=2500, min_w=30, headroom_w=5000)
    assert (r.power_w, r.limited_by, r.paused) == (0, None, False)


# --- controller: grid charge ---------------------------------------------------

class _Bat(SimpleNamespace):
    __hash__ = object.__hash__


def _gc_controller(*, soc=50, measured=0.0, limit=7000, cp=True, blockers=None,
                   alive=True, request=evcc.REQUEST_GRID_CHARGE, power=2000):
    bat = _Bat(name="Venus", data={"battery_soc": soc}, is_available=True,
               rs485_user_disabled=False, commanded_charge_power=0)
    ctrl = object.__new__(ChargeDischargeController)
    ctrl.coordinators = [bat]
    ctrl._non_responsive = SimpleNamespace(is_excluded=lambda _c: False)
    ctrl._manual_slot_owned = set()
    ctrl.capacity_protection_enabled = cp
    ctrl.capacity_protection_limit = limit
    ctrl.max_contracted_power = 0
    ctrl.min_charge_power = 30
    ctrl.previous_power = 0.0
    ctrl._grid_view = None
    ctrl.hass = None
    ctrl._phase_power_limiter = SimpleNamespace(enabled=False, _limited_batteries={})
    ctrl._measured_battery_power = lambda: measured
    ctrl._battery_power_limit = lambda _c, _charging: 2500
    ctrl._is_backup_function_active = lambda _c: False
    ctrl.get_charge_blockers = lambda _c=None: dict(blockers or {})
    writes = []

    async def _set(coordinator, charge, discharge, **_kw):
        writes.append((charge, discharge))
        coordinator.commanded_charge_power = charge
        return True

    ctrl._set_battery_power = _set
    ctrl.schedule_control_cycle = lambda *a, **k: None
    ctrl._evcc = EvccInterface()
    ctrl._evcc.set_request(request)
    ctrl._evcc.set_grid_charge_power(power)
    if alive:
        ctrl._evcc.record_limit_write(Q)
    return ctrl, writes


def _run(ctrl, grid, physical=None, now=Q + timedelta(minutes=1)):
    with patch(_DT, return_value=now):
        return asyncio.run(
            ChargeDischargeController._apply_evcc_grid_charge(ctrl, grid, physical)
        )


def test_grid_charge_owns_the_cycle_with_full_power():
    ctrl, writes = _gc_controller()
    assert _run(ctrl, grid=500) is True
    assert writes == [(2000, 0)]
    assert ctrl.previous_power == 2000
    assert ctrl._evcc.grid_charge_limited_by is None


def test_grid_charge_stays_under_the_peak_limit():
    """house 6000 W + charge must stay under 7000 W: charge is cut to 1000 W."""
    ctrl, writes = _gc_controller(limit=7000)
    assert _run(ctrl, grid=6000) is True
    assert writes == [(1000, 0)]
    assert ctrl._evcc.grid_charge_limited_by == evcc.LIMITED_PEAK


def test_grid_charge_counts_its_own_charge_out_of_the_meter():
    """Meter 7500 W while charging 2000 W: house 5500 W, room 1500 W."""
    ctrl, writes = _gc_controller(limit=7000, measured=2000)
    ctrl._evcc.grid_charge_running = True
    ctrl._evcc.grid_charge_w = 2000
    ctrl.previous_power = 2000
    assert _run(ctrl, grid=7500) is True
    assert writes[-1] == (1500, 0)


def test_grid_charge_uses_the_real_meter_when_configured():
    ctrl, writes = _gc_controller(limit=7000)
    assert _run(ctrl, grid=100, physical=6500) is True
    assert writes == [(500, 0)]


def test_grid_charge_without_peak_shaving_ignores_the_limit():
    ctrl, writes = _gc_controller(limit=7000, cp=False)
    assert _run(ctrl, grid=6900) is True
    assert writes == [(2000, 0)]


def test_grid_charge_max_soc_idles_and_reports():
    ctrl, writes = _gc_controller(soc=100, blockers={"max_soc": {}})
    assert _run(ctrl, grid=500) is True
    assert writes == [(0, 0)]
    assert ctrl._evcc.grid_charge_limited_by == evcc.LIMITED_MAX_SOC


def test_grid_charge_house_above_limit_hands_over_to_peak_shaving():
    ctrl, writes = _gc_controller(limit=7000)
    ctrl._evcc.grid_charge_running = True
    assert _run(ctrl, grid=8000) is False
    assert writes == [(0, 0)]  # running charge stopped
    assert ctrl._evcc_cycle_hold is True
    assert ctrl._evcc.grid_charge_limited_by == evcc.LIMITED_PEAK
    ctrl.capacity_protection_soc_threshold = 40
    with patch(_DT, return_value=Q + timedelta(minutes=1)):
        assert ChargeDischargeController._capacity_protection_effective_soc_threshold(ctrl) == 100


def test_grid_charge_stops_without_sign_of_life():
    """evcc crashes mid-charge: the charge stops after the grace."""
    ctrl, writes = _gc_controller()
    assert _run(ctrl, grid=500) is True
    assert writes == [(2000, 0)]
    assert _run(ctrl, grid=2500, now=Q + timedelta(minutes=16, seconds=59)) is True
    assert _run(ctrl, grid=2500, now=Q + timedelta(minutes=17)) is False
    assert writes[-1] == (0, 0)
    assert ctrl.previous_power == 0
    assert ctrl._evcc.grid_charge_running is False


def test_grid_charge_stops_when_request_returns_to_normal():
    ctrl, writes = _gc_controller()
    _run(ctrl, grid=500)
    ctrl._evcc.set_request(evcc.REQUEST_NORMAL)
    assert _run(ctrl, grid=2500) is False
    assert writes[-1] == (0, 0)


def test_no_grid_charge_without_sign_of_life():
    ctrl, writes = _gc_controller(alive=False)
    assert _run(ctrl, grid=500) is False
    assert writes == []


def test_normal_request_does_nothing():
    ctrl, writes = _gc_controller(request=evcc.REQUEST_NORMAL)
    assert _run(ctrl, grid=500) is False
    assert writes == []


def test_grid_charge_owns_the_full_control_cycle():
    """In the real cycle the PD is skipped while evcc grid charges."""
    first = datetime(2026, 1, 1, tzinfo=UTC)
    holder = {"state": _state(500, first)}
    pd_calls = []
    ctrl = _main_controller(holder, pd_calls)
    writes = []

    async def _set(coordinator, charge, discharge, **_kw):
        writes.append((charge, discharge))
        return True

    iface = EvccInterface()
    iface.set_request(evcc.REQUEST_GRID_CHARGE)
    iface.set_grid_charge_power(1000)
    iface.record_limit_write(first)
    ctrl.coordinators[0].rs485_user_disabled = False
    ctrl.coordinators[0].battery_manual_mode_enabled = False
    ctrl.__dict__.update(
        _evcc=iface,
        capacity_protection_enabled=True,
        capacity_protection_limit=7000,
        _grid_view=None,
        min_charge_power=30,
        _measured_battery_power=lambda: 0.0,
        _battery_power_limit=lambda _c, _charging: 2500,
        _is_backup_function_active=lambda _c: False,
        get_charge_blockers=lambda _c=None: {},
        _set_battery_power=_set,
        _manual_slot_owned=set(),
    )
    with patch(_DT, return_value=first + timedelta(seconds=1)):
        asyncio.run(ctrl._run_control_cycle(now=first + timedelta(seconds=1)))
    assert pd_calls == []
    assert writes == [(1000, 0)]


# --- controller: hold ------------------------------------------------------------

def _hold_controller(*, soc, alive=True, request=evcc.REQUEST_HOLD):
    ctrl = _cp_controller(previous_power=0.0, ac_power=0)
    ctrl.coordinators[0].data["battery_soc"] = soc
    ctrl._evcc = EvccInterface()
    ctrl._evcc.set_request(request)
    if alive:
        ctrl._evcc.record_limit_write(Q)
    ctrl._evcc_cycle_hold = False
    return ctrl


def _cp(ctrl, grid):
    with patch(_DT, return_value=Q + timedelta(minutes=1)):
        ctrl._apply_capacity_protection(grid, active_target=20.0)
    return ctrl._capacity_protection_status


def test_hold_keeps_configured_threshold_but_acts_at_100():
    ctrl = _hold_controller(soc=80)
    status = _cp(ctrl, grid=500)
    assert ctrl.capacity_protection_soc_threshold == 40  # unchanged
    assert status["soc_threshold"] == 100
    assert status["evcc_hold"] is True
    assert status["full_charge_due"] is False
    assert status["action"] == "conserving"
    assert ctrl._capacity_protection_block_discharge is True


def test_hold_still_shaves_peaks_above_the_limit():
    ctrl = _hold_controller(soc=80)
    status = _cp(ctrl, grid=8000)  # limit 7000
    assert status["action"] == "shaving"
    assert ctrl._capacity_protection_block_discharge is False


def test_hold_allows_pv_surplus_charging():
    ctrl = _hold_controller(soc=80)
    status = _cp(ctrl, grid=-800)
    assert status["action"] == "charging"
    assert ctrl._capacity_protection_block_discharge is True  # charge only


def test_hold_without_sign_of_life_is_normal():
    ctrl = _hold_controller(soc=80, alive=False)
    status = _cp(ctrl, grid=500)
    assert status["soc_threshold"] == 40
    assert status["action"] == "idle"
    assert status["evcc_hold"] is False


def test_hold_without_peak_shaving_blocks_discharge():
    ctrl = _hold_controller(soc=80)
    ctrl.capacity_protection_enabled = False
    blocks = {}
    ctrl.set_discharge_block = lambda source, reason, *a, **k: blocks.__setitem__(source, reason)
    ctrl.remove_discharge_block = lambda source, *a, **k: blocks.pop(source, None)
    with patch(_DT, return_value=Q + timedelta(minutes=1)):
        ChargeDischargeController._refresh_evcc_hold_block(ctrl)
    assert blocks == {"evcc_hold": "evcc_hold"}
    ctrl._evcc.set_request(evcc.REQUEST_NORMAL)
    with patch(_DT, return_value=Q + timedelta(minutes=1)):
        ChargeDischargeController._refresh_evcc_hold_block(ctrl)
    assert blocks == {}


def test_hold_block_ends_when_evcc_is_gone():
    ctrl = _hold_controller(soc=80)
    ctrl.capacity_protection_enabled = False
    blocks = {"evcc_hold": "evcc_hold"}
    ctrl.set_discharge_block = lambda source, reason, *a, **k: blocks.__setitem__(source, reason)
    ctrl.remove_discharge_block = lambda source, *a, **k: blocks.pop(source, None)
    with patch(_DT, return_value=Q + timedelta(minutes=20)):
        ChargeDischargeController._refresh_evcc_hold_block(ctrl)
    assert blocks == {}


# --- entities --------------------------------------------------------------------

class _Ctrl:
    def __init__(self):
        self._evcc = EvccInterface()
        self.limit_writes = 0
        self.scheduled = 0
        self.updated = 0

    def record_evcc_limit_write(self):
        self.limit_writes += 1

    def set_evcc_request(self, request):
        return ChargeDischargeController.set_evcc_request(self, request)

    def set_evcc_grid_charge_power(self, power):
        ChargeDischargeController.set_evcc_grid_charge_power(self, power)

    def schedule_control_cycle(self, *a, **k):
        self.scheduled += 1

    def update_pd_parameters(self):
        self.updated += 1


def test_limit_number_write_is_the_sign_of_life_also_with_same_value():
    definition = next(d for d in CONFIG_NUMBER_DEFINITIONS if d["key"] == CONF_CAPACITY_PROTECTION_LIMIT)
    ctrl = _Ctrl()
    entry = SimpleNamespace(entry_id="e", data={CONF_CAPACITY_PROTECTION_LIMIT: 6900})
    hass = SimpleNamespace(
        data={DOMAIN: {"e": {"controller": ctrl}}},
        config_entries=SimpleNamespace(async_update_entry=lambda *_a, **_k: False),
    )
    entity = MarstekConfigNumberEntity(hass, entry, definition)
    entity.async_write_ha_state = lambda: None
    asyncio.run(entity.async_set_native_value(6900))
    asyncio.run(entity.async_set_native_value(6900))
    assert ctrl.limit_writes == 2


def test_other_numbers_are_no_sign_of_life():
    definition = next(d for d in CONFIG_NUMBER_DEFINITIONS if d["key"] == CONF_EVCC_HEARTBEAT_TIMEOUT_MIN)
    assert definition["default"] == 0 and "condition" not in definition
    ctrl = _Ctrl()
    entry = SimpleNamespace(entry_id="e", data={})
    hass = SimpleNamespace(
        data={DOMAIN: {"e": {"controller": ctrl}}},
        config_entries=SimpleNamespace(async_update_entry=lambda *_a, **_k: False),
    )
    entity = MarstekConfigNumberEntity(hass, entry, definition)
    entity.async_write_ha_state = lambda: None
    asyncio.run(entity.async_set_native_value(5))
    assert ctrl.limit_writes == 0


def test_request_select_and_grid_power_number():
    ctrl = _Ctrl()
    select = EvccRequestSelect(ctrl)
    select.async_write_ha_state = lambda: None
    assert select.entity_id == "select.omnibattery_evcc_request"
    assert select.options == ["normal", "grid_charge", "hold"]
    assert select.current_option == "normal"
    asyncio.run(select.async_select_option("hold"))
    assert select.current_option == "hold"
    with pytest.raises(ValueError):
        asyncio.run(select.async_select_option("boost"))

    number = EvccGridChargePowerNumber(ctrl)
    number.async_write_ha_state = lambda: None
    assert number.entity_id == "number.omnibattery_evcc_grid_charge_power"
    asyncio.run(number.async_set_native_value(1500))
    assert number.native_value == 1500
    assert ctrl.scheduled == 2


def test_status_sensor():
    iface = EvccInterface()
    ctrl = SimpleNamespace(get_evcc_status=lambda: iface.status(Q + timedelta(minutes=1)))
    sensor = EvccInterfaceSensor(ctrl)
    assert sensor.entity_id == "sensor.omnibattery_evcc_status"
    assert sensor.native_value == "no_evcc"
    iface.record_limit_write(Q)
    iface.set_request(evcc.REQUEST_GRID_CHARGE)
    iface.grid_charge_w = 800
    iface.grid_charge_limited_by = evcc.LIMITED_PEAK
    assert sensor.native_value == "grid_charge"
    attrs = sensor.extra_state_attributes
    assert attrs["grid_charge_power"] == 800
    assert attrs["grid_charge_limited_by"] == "peak_limit"
    assert attrs["heartbeat"] == "ok"
    assert attrs["limit_written_at"] == Q


# --- integration status ----------------------------------------------------------

def _status_sensor(iface, *, cp_action=None):
    from custom_components.omnibattery.sensor import IntegrationStatusSensor

    ctrl = SimpleNamespace(
        _evcc=iface,
        manual_mode_enabled=False,
        weekly_full_charge_enabled=False,
        get_charge_blockers=lambda _c=None: {},
        get_discharge_blockers=lambda _c=None: {},
        coordinators=[],
        _capacity_protection_active=cp_action is not None,
        _capacity_protection_status={"action": cp_action},
        _backup_cooldown_until={},
        _manual_slot_owned=set(),
        first_execution=False,
        previous_power=1000.0,
    )
    return IntegrationStatusSensor(None, None, ctrl)


def test_integration_status_shows_evcc_grid_charge():
    iface = EvccInterface()
    iface.grid_charge_running = True
    assert _status_sensor(iface, cp_action="conserving").native_value == "evcc_grid_charge"


def test_integration_status_shows_evcc_hold_unless_shaving():
    iface = EvccInterface()
    iface.set_request(evcc.REQUEST_HOLD)
    with patch("custom_components.omnibattery.sensor.dt_util.utcnow", return_value=Q + timedelta(minutes=1)):
        iface.record_limit_write(Q)
        assert _status_sensor(iface, cp_action="conserving").native_value == "evcc_hold"
        assert _status_sensor(iface, cp_action="shaving").native_value == "peak_shaving"


def test_integration_status_without_evcc_is_unchanged():
    iface = EvccInterface()
    iface.set_request(evcc.REQUEST_HOLD)  # no sign of life
    assert _status_sensor(iface).native_value == "charging"
