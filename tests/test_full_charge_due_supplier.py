"""FORK: a due full charge takes own PV and community surplus, never supplier power.

Closed loop through the REAL EEG grid target source, capacity protection and
control cycle. ``supplier_wh`` is the part of the battery charge that the
allocated community surplus and the own PV did not cover.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import MethodType, SimpleNamespace

import pytest

import custom_components.omnibattery as omni
from custom_components.omnibattery import ChargeDischargeController
from custom_components.omnibattery.const.integration_const import CONF_EGT_ENABLED
from custom_components.omnibattery.control.eeg_grid_target_source import (
    EegGridTargetSource,
)
from custom_components.omnibattery.control.full_charge_due import FullChargeDueManager
from custom_components.omnibattery.control.grid_view import GridView

from .test_control_sample_scheduling import _main_controller, _state
from .test_eeg_grid_target import ENT, _entry, _hass
from .test_evcc_handover_discharge import _REAL, TARGET_W, _Plant
from .test_pd_quality_deadband import _no_rebalance

T0 = datetime(2026, 1, 1, tzinfo=UTC)
EEG = "sensor.eeg_grid_target"
PHYSICAL = "sensor.physical"
HOUSE = 500.0

_REAL_CYCLE = (
    *_REAL, "_apply_capacity_protection", "_capacity_protection_coordinators",
    "compute_active_target", "compute_active_target_excluding",
    "set_setpoint_override", "remove_setpoint_override",
    "_check_main_sensor_liveness", "_live_sensor_report_time",
    "_apply_dead_meter_fallback", "_track_sensor_report", "_sensor_age_seconds",
)


def _simulate(monkeypatch, surplus, *, soc=95, soc_max=100, seconds=600,
              feed_in_ok=lambda _t: True, meter_ok=lambda _t: True,
              readable=lambda _t: True, house=lambda _t: HOUSE, pv=lambda _t: 0.0,
              limit=7000, interval=30, due=True):
    """``surplus(t)`` is real; the sensor writes it every ``interval`` seconds
    while ``feed_in_ok(t)``. ``readable`` False: the sensor is unavailable."""
    clock = {"t": 0}
    monkeypatch.setattr(omni.time, "monotonic", lambda: 1000.0 + clock["t"])
    monkeypatch.setattr(omni.dt_util, "utcnow", lambda: T0 + timedelta(seconds=clock["t"]))
    monkeypatch.setattr(omni.ir, "async_create_issue", lambda *_a, **_k: None)
    monkeypatch.setattr(omni.ir, "async_delete_issue", lambda *_a, **_k: None)
    hass = _hass(**{"sensor.soc": soc, "number.soc_max": soc_max, "sensor.feed_in": 0})
    source = EegGridTargetSource(hass, _entry({CONF_EGT_ENABLED: True, **ENT}))
    source.entity_id = EEG
    plant = _Plant(lambda t: house(t) - pv(t), battery_lag=2, meter_lag=1, poll=2)
    ctrl = _main_controller({"state": None}, [])
    battery = ctrl.coordinators[0]
    battery.data["battery_soc"] = soc
    battery.rs485_user_disabled = battery.battery_manual_mode_enabled = False
    battery.capabilities = SimpleNamespace(actuator_latency_s=0.8)

    async def _set(coordinator, charge, discharge, **_kw):
        coordinator.commanded_charge_power = charge
        coordinator.commanded_discharge_power = discharge
        return True

    view = GridView()
    view.configure(physical_entity=PHYSICAL, physical_inverted=False,
                   limit_entity=None, limit_margin_pct=0)
    ctrl.__dict__.update(
        hass=hass, consumption_sensor=EEG, primary_consumption_sensor=EEG,
        _eeg_grid_target=source, _grid_view=view,
        _evcc=None, _relay_guard=None, offgrid_mode_enabled=False, offgrid_power_sensor=None,
        capacity_protection_enabled=True, capacity_protection_limit=limit,
        capacity_protection_soc_threshold=40, capacity_protection_soc_hysteresis=0,
        capacity_protection_excluded_devices=False, _excluded_included_adjustment=0.0,
        _capacity_protection_soc_latched=False, _capacity_protection_block_discharge=False,
        _capacity_protection_active=False, _capacity_protection_status={"action": "idle"},
        full_charge_due_enabled=True, full_charge_due_interval_days=7,
        _setpoint_offsets={"user_target": TARGET_W}, _setpoint_overrides={},
        _icp_excluded_protection_w=0.0,
        min_charge_power=70, min_discharge_power=50, previous_power=0.0,
        _measured_battery_power=lambda: plant.telemetry,
        _battery_power_limit=lambda _c, _charging: 2500,
        _is_backup_function_active=lambda _c: False,
        get_charge_blockers=lambda _c=None: {}, _manual_slot_owned=set(),
        _set_battery_power=_set,
        kp=0.35, ki=0.0, kd=0.3, dt=2.0, derivative_tau=3.0,
        max_power_change_per_cycle=800, direction_hysteresis=60,
        saturation_backcalc_threshold=1e9, saturation_backcalc_cycles=3,
        saturation_backcalc_fallback_s=1e9, _saturation_cycles=0,
        _saturation_shortfall_since=None, _step_candidate=None,
        _last_feedforward_monotonic=None, _last_feedforward_sign=0,
        _zero_cross_since=None, _flip_hyst_suppressed=False,
        _relay_shutoff_since=None, _relay_cooldown_s=60, last_output_sign=0,
        _should_log_rate_limiter=lambda _c: False, _clear_rate_limiter_state=lambda: None,
        oscillation_threshold=99, _fast_sensor_intervals=1000,
        _meter_wait_since=None, _last_valid_meter_publication=None, _dead_sensor_issue_created=False,
        _main_sensor_dead=False, _main_sensor_never_reported=False,
        _dead_meter_fallback_engaged=False, _grid_filter_ema=None,
        _log_consumption_sensor_issue=lambda _s: None,
        _effective_peak_limit=lambda: limit,
        _sensor_report_time=ChargeDischargeController._sensor_report_time,
    )

    ctrl._full_charge_due_mgr = FullChargeDueManager(None, None, ctrl)
    ctrl._full_charge_due_mgr.last_full = T0 - timedelta(days=10 if due else 1)
    blocks = {}

    async def _stop_all(_direction):
        await _set(battery, 0, 0)
        ctrl.previous_power = 0

    ctrl.set_charge_block = lambda key, reason, **_kw: blocks.__setitem__(key, reason)
    ctrl.remove_charge_block = lambda key, **_kw: blocks.pop(key, None)
    ctrl.is_charge_blocked = lambda *_a, **_k: bool(blocks)
    ctrl._is_operation_allowed = lambda charging: not (charging and blocks)
    ctrl._stop_all_batteries_for_block = _stop_all
    ctrl._get_active_slot = ctrl._slot_manual_direction_for = lambda *_a: None
    ctrl._refresh_operation_blockers = (
        lambda: ChargeDischargeController._refresh_due_supply_block(ctrl)
    )
    source.surplus_must_be_fresh = ctrl._full_charge_due_mgr.surplus_only

    def _transform(state):
        try:
            return float(state.state)
        except (AttributeError, ValueError):
            return None

    ctrl._apply_meter_transform = _transform
    ctrl._power_distribution._rebalance_expired_load_sharing_hold = _no_rebalance
    for name in _REAL_CYCLE:
        setattr(ctrl, name, MethodType(getattr(ChargeDischargeController, name), ctrl))

    states = hass.states
    log = []
    feed_in = 0.0
    for t in range(seconds):
        clock["t"] = t
        now = T0 + timedelta(seconds=t)
        plant.step(t, battery.commanded_charge_power - battery.commanded_discharge_power)
        if t % interval == 0 and feed_in_ok(t):
            feed_in = surplus(t)
            states.set("sensor.feed_in", -feed_in)
        if not readable(t):
            states.set("sensor.feed_in", "unavailable")
        if meter_ok(t):
            meter = plant.meter + (t % 3) * 0.1
            community = min(max(0.0, meter), feed_in)
            states.set("sensor.supplier", max(0.0, meter) - community)
            states.set("sensor.community", community)
            states.set("sensor.export", max(0.0, -meter))
            states.set("sensor.phase", max(0.0, meter))
            states.set(PHYSICAL, meter)
        if t % plant.poll == 0:
            states.set("sensor.ac", -plant.telemetry)
        states.set("sensor.pv", pv(t))
        source.recalculate()
        value = "unavailable" if source.result is None else source.result.value_w
        previous = states.get(EEG)
        if source.result is not None or previous is None or previous.state != value:
            states._s[EEG] = _state(value, now)
        with pytest.raises(StopIteration):  # nothing in the cycle really waits
            ctrl._run_control_cycle(now=now).send(None)
        grid, power = plant.grid[-1], plant.power[-1]
        log.append(SimpleNamespace(
            t=t, battery=power, grid=grid,
            supplier=min(max(0.0, power), max(0.0, grid - surplus(t))),
        ))
    return log


def _wh(log, start=0):
    return sum(e.supplier for e in log if e.t >= start) / 3600


def _last_supplier(log):
    """Last second in which more than the normal control error came from the supplier."""
    return max((e.t for e in log if e.supplier > TARGET_W + 40), default=0)


def _until(t_end, value):
    return lambda t: value if t < t_end else 0.0


# The max-SOC entity of a v2 shows 100 % while the obligation is due; it is the
# SOC limit of the EEG grid target too.
SOC_MAX = pytest.mark.parametrize("soc_max", [90, 100])


@SOC_MAX
@pytest.mark.parametrize("surplus", [0.0, 300.0, 600.0, 2000.0, 5000.0])
def test_charge_never_exceeds_the_allocated_surplus(monkeypatch, soc_max, surplus):
    log = _simulate(monkeypatch, lambda _t: surplus, soc_max=soc_max)
    assert _last_supplier(log) == 0
    charged = log[-1].battery
    assert charged > 1000 if surplus >= 2000 else charged <= max(0.0, surplus - HOUSE) + TARGET_W


@SOC_MAX
def test_shrinking_surplus_reduces_the_charge(monkeypatch, soc_max):
    log = _simulate(monkeypatch, lambda t: max(0.0, 2500.0 - 5 * t), soc_max=soc_max)
    # Only the publication interval of the surplus sensor (30 s) lags behind.
    assert max(e.supplier for e in log) < 500
    assert _wh(log) < 25
    gone = _simulate(monkeypatch, _until(200, 2500.0), soc_max=soc_max)
    assert _last_supplier(gone) <= 200 + 30


def test_load_step_and_passing_cloud(monkeypatch):
    log = _simulate(monkeypatch, lambda _t: 2500.0,
                    house=lambda t: 500.0 if t < 200 else 3500.0)
    assert _last_supplier(log) <= 200 + 30
    log = _simulate(monkeypatch, lambda _t: 0.0, pv=_until(200, 2500.0))
    assert log[190].battery > 1000
    assert _last_supplier(log) <= 200 + 30


def test_frozen_surplus_ends_the_charge(monkeypatch):
    """Was 163 Wh from the supplier in 5 minutes."""
    log = _simulate(monkeypatch, _until(200, 2500.0), feed_in_ok=lambda t: t < 200, seconds=900)
    assert _last_supplier(log) <= 200 + 120 + 15
    assert log[-1].battery == 0


def test_frozen_surplus_keeps_charging_own_pv(monkeypatch):
    log = _simulate(monkeypatch, _until(200, 500.0), pv=lambda _t: 2500.0,
                    feed_in_ok=lambda t: t < 200, seconds=900)
    assert log[-1].battery > 1500
    assert log[-1].supplier <= TARGET_W + 40


def test_unreadable_surplus_ends_the_charge(monkeypatch):
    """Was 174 Wh: without a value the last command ran on for 5 minutes."""
    log = _simulate(monkeypatch, _until(200, 2500.0), readable=lambda t: t < 200, seconds=900)
    assert _last_supplier(log) <= 200 + 30
    assert log[-1].battery == 0


def test_short_dropout_does_not_switch_the_battery(monkeypatch):
    log = _simulate(monkeypatch, lambda _t: 2500.0,
                    readable=lambda t: not 205 <= t < 210)
    assert min(e.battery for e in log if e.t >= 190) > 1000


def test_frozen_meter_ends_the_charge(monkeypatch):
    """Was 343 Wh: the frozen meter hides a new house load."""
    log = _simulate(monkeypatch, lambda _t: 2500.0,
                    house=lambda t: 500.0 if t < 200 else 2500.0,
                    meter_ok=lambda t: t < 200, seconds=1000)
    assert _last_supplier(log) <= 200 + 120 + 15
    assert log[-1].battery == 0


def test_not_due_keeps_the_configured_source_age(monkeypatch):
    log = _simulate(monkeypatch, lambda _t: 2500.0, soc=95, due=False,
                    feed_in_ok=lambda t: t < 200, seconds=450)
    assert log[-1].battery > 1000
