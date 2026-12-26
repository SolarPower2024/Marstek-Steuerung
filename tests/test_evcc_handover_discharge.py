"""FORK: no discharge burst when evcc ends a grid charge.

Closed loop through the REAL control cycle (evcc interface, PD, feedforward,
zero-cross hold, minimum power, relay dwell, relay guard). The plant is a
battery that follows its set-point with a delay, a grid meter that lags behind
and a battery telemetry that is polled.

While the charge ramps down the meter still shows its power as house load. The
PD took that for a load and wound up a discharge for something that was already
gone; it ended up in the grid.
"""
from __future__ import annotations

import asyncio
from collections import deque
from datetime import UTC, datetime, timedelta
from types import MethodType, SimpleNamespace

import pytest

import custom_components.omnibattery as omni
from custom_components.omnibattery import ChargeDischargeController
from custom_components.omnibattery.control import evcc_interface as evcc
from custom_components.omnibattery.control.evcc_interface import EvccInterface
from custom_components.omnibattery.control.relay_guard import RelayGuard

from .test_control_sample_scheduling import _main_controller, _state
from .test_pd_quality_deadband import _no_rebalance

T0 = datetime(2026, 1, 1, tzinfo=UTC)
CHARGE_W = 1800
TARGET_W = 20.0
END_S = 60  # evcc switches to "normal"
_TARGET = {"read": lambda _ctrl: TARGET_W}

_REAL = (
    "_compute_pd_new_power", "_check_feedforward_step", "_compute_no_pd_new_power",
    "_apply_zero_cross_hold", "_apply_min_power", "_apply_relay_dwell",
    "_dwell_carried_power",
)


class _Plant:
    """House, battery and meter; all lags in seconds."""

    def __init__(self, house, *, battery_lag, meter_lag, poll):
        self.house = house
        self.battery_lag, self.meter_lag, self.poll = battery_lag, meter_lag, poll
        self.commands = [0.0]
        self.power, self.grid = deque(maxlen=60), deque(maxlen=60)
        self.telemetry = 0.0

    def step(self, t, command):
        self.commands.append(command)
        self.power.append(self.commands[max(0, len(self.commands) - 1 - self.battery_lag)])
        self.grid.append(self.house(t) + self.power[-1])
        if t % self.poll == 0:
            self.telemetry = self.power[-1]

    @property
    def meter(self):
        return self.grid[max(0, len(self.grid) - 1 - self.meter_lag)]


def _simulate(monkeypatch, house, *, battery_lag, meter_lag, poll, seconds=180, limit=7000):
    clock = {"t": 0}
    monkeypatch.setattr(omni.time, "monotonic", lambda: 1000.0 + clock["t"])
    monkeypatch.setattr(omni.dt_util, "utcnow", lambda: T0 + timedelta(seconds=clock["t"]))
    plant = _Plant(house, battery_lag=battery_lag, meter_lag=meter_lag, poll=poll)
    holder = {"state": _state(0, T0)}
    ctrl = _main_controller(holder, [])
    battery = ctrl.coordinators[0]
    battery.rs485_user_disabled = False
    battery.battery_manual_mode_enabled = False
    battery.capabilities = SimpleNamespace(actuator_latency_s=0.8)
    iface = EvccInterface()
    iface.set_request(evcc.REQUEST_GRID_CHARGE)
    iface.set_grid_charge_power(CHARGE_W)
    iface.record_limit_write(T0)

    async def _set(coordinator, charge, discharge, **_kw):
        coordinator.commanded_charge_power = charge
        coordinator.commanded_discharge_power = discharge
        return True

    guard = RelayGuard()
    guard.configure(enabled=True, min_off_s=60, direction_lock_s=30, engage_margin_w=0,
                    bypass_error_w=200, budget_per_hour=30)
    ctrl.__dict__.update(
        _evcc=iface, capacity_protection_enabled=True, capacity_protection_limit=limit,
        _capacity_protection_active=False, _capacity_protection_status={"action": "idle"},
        _icp_excluded_protection_w=0.0, _grid_view=None, _relay_guard=guard,
        min_charge_power=70, min_discharge_power=50, previous_power=0.0,
        _measured_battery_power=lambda: plant.telemetry,
        _battery_power_limit=lambda _c, _charging: 2500,
        _is_backup_function_active=lambda _c: False,
        get_charge_blockers=lambda _c=None: {}, _manual_slot_owned=set(),
        _set_battery_power=_set, compute_active_target=lambda: _TARGET["read"](ctrl),
        kp=0.35, ki=0.0, kd=0.3, dt=2.0, derivative_tau=3.0,
        max_power_change_per_cycle=800, direction_hysteresis=60,
        saturation_backcalc_threshold=1e9, saturation_backcalc_cycles=3,
        saturation_backcalc_fallback_s=1e9, _saturation_cycles=0,
        _saturation_shortfall_since=None, _step_candidate=None,
        _last_feedforward_monotonic=None, _last_feedforward_sign=0,
        _zero_cross_since=None, _flip_hyst_suppressed=False,
        _relay_shutoff_since=None, _relay_cooldown_s=60, last_output_sign=0,
        _should_log_rate_limiter=lambda _c: False, _clear_rate_limiter_state=lambda: None,
        oscillation_threshold=99,
        _fast_sensor_intervals=1000,  # no repair-issue bookkeeping
    )
    ctrl._power_distribution._rebalance_expired_load_sharing_hold = _no_rebalance
    for name in _REAL:
        setattr(ctrl, name, MethodType(getattr(ChargeDischargeController, name), ctrl))

    log = []
    for t in range(seconds):
        clock["t"] = t
        plant.step(t, battery.commanded_charge_power - battery.commanded_discharge_power)
        if t == END_S:
            iface.set_request(evcc.REQUEST_NORMAL)
        now = T0 + timedelta(seconds=t)
        holder["state"] = _state(round(plant.meter + (t % 2) * 0.1, 1), now)
        guard.observe(ctrl.previous_power, 1000.0 + t)
        asyncio.run(ctrl._run_control_cycle(now=now))
        log.append((t, ctrl.previous_power, plant.grid[-1]))
    return log


LAGS = pytest.mark.parametrize("battery_lag, meter_lag, poll", [
    (2, 0, 2), (3, 1, 2), (3, 3, 1), (4, 4, 1),
])


@LAGS
def test_no_discharge_burst_after_a_grid_charge(monkeypatch, battery_lag, meter_lag, poll):
    house = 300.0
    log = _simulate(monkeypatch, lambda _t: house,
                    battery_lag=battery_lag, meter_lag=meter_lag, poll=poll)
    assert log[END_S - 1][1] == CHARGE_W
    handover = [(p, grid) for t, p, grid in log if END_S <= t < END_S + evcc.HANDOVER_S]
    # Never more than the house needs, so nothing is pushed into the grid.
    assert min(p for p, _grid in handover) >= -(house + 40), handover
    assert min(grid for _p, grid in handover) >= -40, handover
    # The house is covered again once the handover is over.
    assert min(p for t, p, _g in log if t >= END_S + evcc.HANDOVER_S) < -200


@LAGS
def test_real_load_is_covered_after_the_settle_window(monkeypatch, battery_lag, meter_lag, poll):
    """A large house load is no phantom: the battery idles at its minimum
    charge, then flips to discharge without switching off in between."""
    log = _simulate(monkeypatch, lambda _t: 1500.0,
                    battery_lag=battery_lag, meter_lag=meter_lag, poll=poll)
    commands = [p for t, p, _g in log if t >= END_S]
    first = next(i for i, p in enumerate(commands) if p < 0)
    assert evcc.HANDOVER_SETTLE_S <= first <= evcc.HANDOVER_SETTLE_S + 10
    assert min(commands[:first]) > 0


# --- the window itself --------------------------------------------------------------

def _settle_ctrl(previous_power, *, shaving=False, settle=True):
    ctrl = SimpleNamespace(
        previous_power=previous_power, previous_error=0.0, derivative_filtered=5.0,
        _step_candidate=(0.0, 900.0, 0.0), min_charge_power=70,
        _capacity_protection_active=shaving,
        _capacity_protection_status={"action": "shaving" if shaving else "idle"},
        _icp_excluded_protection_w=0.0,
    )
    ctrl._evcc_handover_until = omni.time.monotonic() + evcc.HANDOVER_S
    if settle:
        ctrl._evcc_settle_until = omni.time.monotonic() + evcc.HANDOVER_SETTLE_S
    return ctrl


def _settle(ctrl, new_power, error=1500.0):
    return ChargeDischargeController._apply_evcc_settle(ctrl, new_power, error)


def test_discharge_is_held_and_the_pd_starts_clean():
    ctrl = _settle_ctrl(70.0)
    assert _settle(ctrl, -400.0) == 70
    assert (ctrl.previous_error, ctrl.derivative_filtered, ctrl._step_candidate) == (1500.0, 0.0, None)
    assert _settle(_settle_ctrl(0.0), -400.0) == 0


def test_peak_shaving_and_charging_pass():
    assert _settle(_settle_ctrl(70.0, shaving=True), -400.0) == -400.0
    assert _settle(_settle_ctrl(800.0), 600.0) == 600.0


def test_nothing_happens_without_a_grid_charge():
    ctrl = _settle_ctrl(70.0, settle=False)
    assert _settle(ctrl, -400.0) == -400.0
    assert ctrl.previous_error == 0.0


def test_a_kept_pv_charge_cannot_extend_the_window_beyond_the_handover():
    ctrl = _settle_ctrl(800.0)
    ctrl._evcc_handover_until = omni.time.monotonic() - 1
    assert _settle(ctrl, -400.0) == -400.0
    assert ctrl._evcc_settle_until is None


# --- a peak inside the window --------------------------------------------------------

PEAK_LIMIT = 4000


def _with_capacity_protection(monkeypatch, soc, threshold=40):
    """Let ``_simulate`` run the real capacity protection."""
    original = _main_controller

    def _make(holder, calls):
        ctrl = original(holder, calls)
        ctrl.coordinators[0].data["battery_soc"] = soc
        ctrl.__dict__.update(
            capacity_protection_soc_threshold=threshold, capacity_protection_soc_hysteresis=0,
            capacity_protection_excluded_devices=False, _excluded_included_adjustment=0.0,
            _setpoint_offsets={"user_target": TARGET_W}, _setpoint_overrides={},
            _effective_peak_limit=lambda: ctrl.capacity_protection_limit,
        )
        ctrl._non_responsive.is_excluded = lambda _c: False
        for name in ("_apply_capacity_protection", "_capacity_protection_coordinators",
                     "compute_active_target_excluding", "set_setpoint_override",
                     "remove_setpoint_override"):
            setattr(ctrl, name, MethodType(getattr(ChargeDischargeController, name), ctrl))
        return ctrl

    monkeypatch.setitem(globals(), "_main_controller", _make)
    # The override of the capacity protection must reach the cycle's target.
    monkeypatch.setitem(
        _TARGET, "read",
        lambda ctrl: ChargeDischargeController.compute_active_target(ctrl),
    )


@pytest.mark.parametrize("jump", [61, 63, 66, 70])
@LAGS
def test_peak_in_the_window_is_covered_at_any_soc(
    monkeypatch, battery_lag, meter_lag, poll, jump
):
    def _house(t):
        return 300.0 if t < jump else 5500.0

    first, logs = {}, {}
    for soc in (30, 80):
        with monkeypatch.context() as patch:
            _with_capacity_protection(patch, soc)
            logs[soc] = _simulate(patch, _house, battery_lag=battery_lag,
                                  meter_lag=meter_lag, poll=poll, limit=PEAK_LIMIT, seconds=110)
        first[soc] = next(t for t, p, _g in logs[soc] if t >= END_S and p < 0)
    # Only the 5 s every flip from charging to discharging has to persist are
    # added: they tell a peak from the charge that still shows in the meter.
    assert first[80] <= first[30] + 5
    assert max(g for t, _p, g in logs[80] if first[80] + 14 <= t) <= PEAK_LIMIT


@LAGS
def test_no_burst_without_a_peak_above_the_threshold(monkeypatch, battery_lag, meter_lag, poll):
    house = 3000.0  # with the charge still on the meter above the limit
    _with_capacity_protection(monkeypatch, 80)
    log = _simulate(monkeypatch, lambda _t: house, battery_lag=battery_lag,
                    meter_lag=meter_lag, poll=poll, limit=PEAK_LIMIT)
    handover = [p for t, p, _g in log if END_S <= t < END_S + evcc.HANDOVER_SETTLE_S]
    assert min(handover) >= 0, handover


def test_only_the_share_above_the_limit_passes_the_window():
    ctrl = _settle_ctrl(70.0)
    ctrl._cp_peak_excess_w = 900.0
    assert _settle(ctrl, -2500.0) == -900.0
    assert _settle(ctrl, -400.0) == -400.0
    assert ctrl._evcc_settle_until is not None
