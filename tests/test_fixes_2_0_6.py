"""FORK 2.0.6: relay hold, small imports, short peaks, EEG charging.

1 - The shut-off dwell must survive the 2-4 s in which the inverter still
    delivers its old setpoint, and the discharge floor must not cancel it.
4 - Below the SOC threshold a short small import must not stop a running charge.
5 - With the 15-minute window a short peak passes without the battery, as long
    as the battery could still make up for it within the quarter.
6 - With the EEG grid target as control sensor, community surplus may charge
    the battery below the SOC threshold too, and the real import including the
    charge stays at or below the peak limit.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from homeassistant.util import dt as dt_util

from custom_components.omnibattery import ChargeDischargeController
from custom_components.omnibattery.const import integration_const as c
from custom_components.omnibattery.control.eeg_grid_target import (
    EegGridTargetInput,
    EegGridTargetParams,
    compute,
)
from custom_components.omnibattery.control.grid_view import GridView
from custom_components.omnibattery.sensors.aggregate_sensors import EegGridTargetSensor

from .test_cp_chatter_fixes import _cp_controller

EEG_SENSOR = "sensor.eeg_grid_target"
LIMIT = 7000


# --- 1: shut-off dwell and discharge floor -----------------------------------

def _dwell_ctrl(previous, measured, *, floor=True, reliable=True, since=None, min_discharge=30):
    return SimpleNamespace(
        _relay_cooldown_s=60, previous_power=previous, deadband=40,
        min_charge_power=50, min_discharge_power=min_discharge,
        _relay_shutoff_since=since, _zero_cross_since=None,
        _measured_battery_power=lambda: measured,
        _delivered_power_reliable=lambda: reliable,
        _capacity_protection_status={},
        **{c.CONF_DISCHARGE_FLOOR_ENABLED: floor},
    )


def _stages(ctrl, new, error):
    new = ChargeDischargeController._apply_relay_dwell(ctrl, new, error)
    new = ChargeDischargeController._apply_capacity_protection_discharge_block(ctrl, new)
    return ChargeDischargeController._apply_discharge_floor(ctrl, new, error)


def test_dwell_holds_while_battery_still_delivers_the_old_setpoint():
    # Command already reduced to 500 W, 1800 W still flowing: export is our own.
    assert _stages(_dwell_ctrl(-500, -1800), 0, -1200) == -50


def test_floor_does_not_cancel_the_hold():
    ctrl = _dwell_ctrl(-50, -1700)
    assert _stages(ctrl, 0, -770) == -50
    assert ctrl._relay_shutoff_since is not None


def test_floor_disabled_keeps_minimum_power_hold():
    assert _stages(_dwell_ctrl(-500, -1800, floor=False), 0, -1200) == -30


def test_real_surplus_ends_the_hold_once_delivery_has_dropped():
    ctrl = _dwell_ctrl(-50, -50, since=dt_util.utcnow() - timedelta(seconds=4))
    assert _stages(ctrl, 0, -1200) == 0
    assert ctrl._relay_shutoff_since is None


def test_hold_ends_after_the_dwell_time():
    ctrl = _dwell_ctrl(-50, -1700, since=dt_util.utcnow() - timedelta(seconds=61))
    assert _stages(ctrl, 0, -770) == 0


@pytest.mark.parametrize("measured, reliable", [(None, True), (400, True), (-1800, False)])
def test_unusable_telemetry_falls_back_to_the_command(measured, reliable):
    assert _stages(_dwell_ctrl(-500, measured, reliable=reliable), 0, -1200) == 0


def test_charge_side_is_unchanged():
    # A charge that meets a big load still stops at once.
    assert _stages(_dwell_ctrl(100, 1800), 0, 1500) == 0


def test_capacity_protection_block_wins_over_the_hold():
    ctrl = _dwell_ctrl(-500, -1800)
    ctrl._capacity_protection_block_discharge = True
    assert _stages(ctrl, 0, -1200) == 0


def test_floor_without_hold_still_zeroes():
    ctrl = _dwell_ctrl(-300, -300)
    assert ChargeDischargeController._apply_discharge_floor(ctrl, -20, 0) == 0


# --- 6: EEG surplus and capacity protection ----------------------------------

def _egt(house, battery, surplus, **kw):
    """Real EEG calculation; ``battery`` + charge / - discharge."""
    values = dict(
        supplier_import_w=house + battery, export_w=0.0, community_import_w=0.0,
        community_feed_in_w=-float(surplus), pv_w=0.0, pv_remaining_kwh=0.0,
        soc=50.0, soc_max=100.0, soc_min=10.0, phase_w=0.0,
        battery_ac_w=-float(battery), battery_ac_age_s=1.0,
    )
    values.update(kw)
    return compute(EegGridTargetInput(**values), EegGridTargetParams(phase_limit_w=20000))


def _eeg_ctrl(*, soc, house, surplus, battery=0.0, control=EEG_SENSOR, **kw):
    ctrl = _cp_controller(previous_power=battery, ac_power=-battery)
    ctrl.coordinators[0].data["battery_soc"] = soc
    ctrl.capacity_protection_limit = LIMIT
    ctrl.offgrid_mode_enabled = False
    ctrl.primary_consumption_sensor = control
    ctrl._eeg_grid_target = SimpleNamespace(
        entity_id=EEG_SENSOR, result=_egt(house, battery, surplus, **kw)
    )
    return ctrl


def _run(ctrl, house, battery=0.0):
    value = ctrl._eeg_grid_target.result.value_w
    target, sensor = ctrl._apply_capacity_protection(
        value, active_target=20.0, physical_actual=house + battery
    )
    return sensor - target, ctrl._capacity_protection_status


def test_surplus_charges_below_the_soc_threshold():
    ctrl = _eeg_ctrl(soc=30, house=500, surplus=3000)
    error, status = _run(ctrl, 500)
    assert status["action"] == "charging"
    assert error == pytest.approx(-2520)  # charge
    assert ctrl._capacity_protection_force_idle is False
    assert ctrl._capacity_protection_block_discharge is True  # reserve untouched
    assert status["eeg_import_w"] == 3000


def test_running_surplus_charge_is_not_force_idled():
    ctrl = _eeg_ctrl(soc=30, house=500, surplus=3000, battery=1500)
    _error, status = _run(ctrl, 500, 1500)
    assert status["action"] == "charging"
    assert ctrl._capacity_protection_force_idle is False


@pytest.mark.parametrize("surplus", [0, 300])
def test_reserve_is_kept_when_surplus_does_not_cover_the_house(surplus):
    ctrl = _eeg_ctrl(soc=30, house=500, surplus=surplus)
    _error, status = _run(ctrl, 500)
    assert status["action"] == "conserving"
    assert ctrl._capacity_protection_block_discharge is True


def test_no_effect_when_another_sensor_controls():
    """The EEG sensor merely computing alongside changes nothing."""
    ctrl = _eeg_ctrl(soc=30, house=500, surplus=3000, control="sensor.other")
    _error, status = _run(ctrl, 500)
    assert status["action"] == "conserving"
    assert "eeg_import_w" not in status


def test_no_effect_without_a_calculated_value():
    ctrl = _eeg_ctrl(soc=30, house=500, surplus=3000)
    ctrl._eeg_grid_target.result = None
    ctrl._apply_capacity_protection(500.0, active_target=20.0, physical_actual=500.0)
    assert ctrl._capacity_protection_status["action"] == "conserving"


def test_house_above_limit_is_shaved_below_threshold():
    ctrl = _eeg_ctrl(soc=30, house=8500, surplus=10000)
    error, status = _run(ctrl, 8500)
    assert status["action"] == "shaving"
    assert error == pytest.approx(1500)


@pytest.mark.parametrize("soc", [30, 60])
def test_charge_is_limited_to_the_room_below_the_peak_limit(soc):
    ctrl = _eeg_ctrl(soc=soc, house=6000, surplus=10000, battery=1800)
    error, status = _run(ctrl, 6000, 1800)
    assert error == pytest.approx(800)  # 7800 W import, 800 W too much
    assert status["eeg_peak_capped"] is True
    assert status["action"] != "shaving"


def test_house_above_limit_is_shaved_above_threshold_despite_surplus():
    ctrl = _eeg_ctrl(soc=60, house=8500, surplus=10000)
    error, status = _run(ctrl, 8500)
    assert status["action"] == "shaving"
    assert error == pytest.approx(1500)


@pytest.mark.parametrize("house", [500, 8500])
def test_without_surplus_nothing_changes_above_threshold(house):
    ctrl = _eeg_ctrl(soc=60, house=house, surplus=0)
    error, status = _run(ctrl, house)
    assert error == pytest.approx(house - 20)  # full self-consumption, not only the peak
    assert status["action"] == "idle"
    assert "eeg_peak_capped" not in status


@pytest.mark.parametrize("soc", [30, 60])
def test_closed_loop_settles_at_the_peak_limit(soc):
    """P controller with lagging AC telemetry: no toggling, no lasting excess."""
    battery, delivered = 0.0, 0.0
    powers = []
    for k in range(120):
        house = 2000 if k < 40 else 5800 if k < 80 else 7600
        real = house + delivered
        ctrl = _eeg_ctrl(soc=soc, house=house, surplus=12000, battery=delivered)
        ctrl.previous_power = battery
        error, _status = _run(ctrl, house, delivered)
        assert ctrl._capacity_protection_force_idle is False
        delivered = battery  # one sample actuator lag
        if abs(error) >= 40:
            battery = max(-1800.0, min(1800.0, battery - 0.35 * error))
        powers.append(battery)
        if k % 40 >= 25:
            assert real <= LIMIT + 60
    assert powers[39] == pytest.approx(1800)
    assert powers[79] == pytest.approx(1200, abs=60)
    assert powers[119] == pytest.approx(-600, abs=60)
    signs = [(p > 0) - (p < 0) for p in powers]
    assert sum(a != b for a, b in zip(signs, signs[1:])) == 1


@pytest.mark.asyncio
async def test_sensor_publishes_its_entity_id():
    source = SimpleNamespace(
        entity_id=None, result=None,
        add_listener=lambda _cb: (lambda: None), recalculate=lambda: None,
    )
    sensor = EegGridTargetSensor(source)
    sensor.entity_id = "sensor.renamed"
    await sensor.async_added_to_hass()
    assert source.entity_id == "sensor.renamed"


# --- 4: short clouds below the SOC threshold ----------------------------------

def _cloud_sim(monkeypatch, hold):
    """Charging 300 W from solar surplus, every 40 s 10 s of 60 W net load."""
    clock = {"t": 1000.0}
    monkeypatch.setattr("custom_components.omnibattery.time.monotonic", lambda: clock["t"])
    ctrl = _cp_controller(previous_power=300.0, ac_power=-300)
    ctrl.deadband = 40
    ctrl.min_charge_power = 100
    setattr(ctrl, c.CONF_CHARGE_SPIKE_HOLD_ENABLED, hold)
    stops = 0
    for k in range(150):
        clock["t"] += 2
        house = 60.0 if k % 20 >= 15 else -300.0
        charge = ctrl.previous_power
        ctrl.coordinators[0].data["ac_power"] = -charge
        ctrl._capacity_protection_force_idle = False
        target, sensor = ctrl._apply_capacity_protection(house + charge, active_target=20.0)
        if ctrl._capacity_protection_force_idle:
            stops += 1
            ctrl.previous_power = 0.0
            continue
        new = max(0.0, charge - 0.35 * (sensor - target))
        ctrl.previous_power = ChargeDischargeController._apply_charge_spike_hold(
            ctrl, new, sensor - target
        )
    return stops


def test_short_clouds_do_not_stop_the_charge(monkeypatch):
    assert _cloud_sim(monkeypatch, hold=False) >= 7
    assert _cloud_sim(monkeypatch, hold=True) == 0


# --- 5: short peaks pass while the quarter has budget --------------------------

QUARTER = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
METER = "sensor.meter"


def _quarter(monkeypatch, load, *, window=True, max_discharge=1800.0, dt=2):
    """One quarter with the real GridView and capacity protection.

    ``load(t)`` in W; the battery covers the excess 6 s after "shaving" starts.
    Returns (time of the first shaving, mean import of the quarter).
    """
    clock = {"t": 0.0}
    monkeypatch.setattr("custom_components.omnibattery.time.monotonic", lambda: clock["t"])
    monkeypatch.setattr(dt_util, "utcnow", lambda: QUARTER + timedelta(seconds=clock["t"]))
    states = {}
    ctrl = _cp_controller(previous_power=0.0, ac_power=0)
    ctrl.hass = SimpleNamespace(states=states)
    ctrl.capacity_protection_limit = LIMIT
    ctrl.max_discharge_capacity = max_discharge
    setattr(ctrl, c.CONF_PEAK_WINDOW_15MIN_ENABLED, window)
    ctrl._grid_view = GridView()
    ctrl._grid_view.configure(
        physical_entity=METER, physical_inverted=False, limit_entity=None, limit_margin_pct=0
    )
    first, energy = None, 0.0
    queue = [0.0, 0.0, 0.0]
    for t in range(-20, 900, dt):
        clock["t"] = float(t)
        delivered = queue.pop(0)
        meter = load(max(t, 0)) - delivered
        now = dt_util.utcnow()
        states[METER] = SimpleNamespace(
            state=str(meter), attributes={}, last_reported=now, last_updated=now
        )
        physical = ctrl._grid_view.read_physical(states, now)
        ctrl.coordinators[0].data["ac_power"] = delivered
        ctrl._apply_capacity_protection(physical, 20.0, physical_actual=physical)
        status = ctrl._capacity_protection_status
        shave = 0.0
        if status["action"] == "shaving":
            shave = min(max_discharge, max(0.0, load(max(t, 0)) - status["peak_limit"]))
            first = t if first is None else first
        ctrl.previous_power = -shave
        queue.append(shave)
        if t >= 0:
            energy += max(0.0, meter) * dt
    return first, energy / 900


@pytest.mark.parametrize("start", [60, 300, 600])
def test_short_peak_does_not_start_the_battery(monkeypatch, start):
    def load(t):
        return 8000 if start <= t < start + 20 else 6500
    first, mean = _quarter(monkeypatch, load)
    assert first is None
    assert mean < LIMIT


def test_lasting_peak_is_covered_after_the_wait(monkeypatch):
    first, mean = _quarter(monkeypatch, lambda t: 7800 if t >= 100 else 6900)
    assert 128 <= first <= 134
    assert mean <= LIMIT + 5


@pytest.mark.parametrize("start", [0, 40, 200, 500, 700, 780, 840])
@pytest.mark.parametrize("excess", [300, 800, 1200, 1500])
def test_wait_never_costs_the_quarter(monkeypatch, start, excess):
    """Load at the limit all along (no budget), then a peak to the quarter's end."""
    def load(t):
        return LIMIT + excess if t >= start else LIMIT
    _first, waited = _quarter(monkeypatch, load)
    with monkeypatch.context() as patch:
        patch.setattr(ChargeDischargeController, "_peak_window_wait", lambda *_a: False)
        _first, direct = _quarter(patch, load)
    assert waited <= max(direct, LIMIT) + 5


def test_big_peak_without_reserve_is_covered_at_once(monkeypatch):
    first, _mean = _quarter(monkeypatch, lambda t: 8600 if t >= 100 else 6900)
    assert first == 100


@pytest.mark.parametrize("kw", [{"window": False}, {"max_discharge": 0.0}])
def test_no_wait_without_window_or_battery_power(monkeypatch, kw):
    first, _mean = _quarter(monkeypatch, lambda t: 7800 if t >= 100 else 6900, **kw)
    assert first == 100
