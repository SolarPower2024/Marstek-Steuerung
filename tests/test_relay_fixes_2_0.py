"""FORK 2.0: relay fixes from the field analysis, each behind its own switch."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

import custom_components.omnibattery as omni
from custom_components.omnibattery import ChargeDischargeController as C
from custom_components.omnibattery.const import (
    CHARGE_SPIKE_HOLD_S,
    CONF_CHARGE_SPIKE_HOLD_ENABLED,
    CONF_DISCHARGE_FLOOR_ENABLED,
    CONF_RG_ERROR_DEBOUNCE_ENABLED,
    CONF_RG_STALE_STRICT_ENABLED,
    FORK_FLAG_DEFAULTS,
)
from custom_components.omnibattery.control.relay_guard import RelayGuard


def _guard(**kw):
    g = RelayGuard()
    cfg = dict(enabled=True, min_off_s=60, direction_lock_s=90, engage_margin_w=0,
               bypass_error_w=200, budget_per_hour=30)
    cfg.update(kw)
    g.configure(**cfg)
    return g


def _filter(g, req, err, prev, now, **kw):
    return g.filter(req, err, previous_power=prev, min_charge_w=30, min_discharge_w=30,
                    peak_bypass=kw.pop("peak", False), stale_recalc=kw.pop("stale", False),
                    now=now, **kw)


def test_all_fixes_default_off():
    for key in (CONF_RG_STALE_STRICT_ENABLED, CONF_RG_ERROR_DEBOUNCE_ENABLED,
                CONF_CHARGE_SPIKE_HOLD_ENABLED, CONF_DISCHARGE_FLOOR_ENABLED):
        assert FORK_FLAG_DEFAULTS[key] is False


# --- 1) stale timer cycle may not re-engage ---------------------------------

def _guard_after_shutoff():
    """Discharge -30 W, then shut off at t=10 (min_off runs until t=70)."""
    g = _guard()
    g.observe(-30, 0.0)
    g.observe(0, 10.0)
    return g


def test_stale_cycle_reengages_without_the_switch():
    # Field case 05.12.: -30 / 0 / stale -30 inside min_off went through.
    g = _guard_after_shutoff()
    assert _filter(g, -30, 150, 0, 20.0, stale=True).power == -30


def test_stale_cycle_blocked_with_the_switch():
    g = _guard_after_shutoff()
    d = _filter(g, -30, 150, 0, 20.0, stale=True, stale_strict=True)
    assert (d.power, d.reason) == (0.0, "stale_block")
    assert g.status(20.0)["stale_blocked_today"] == 1
    # A fresh cycle is still judged normally (min_off).
    assert _filter(g, -30, 150, 0, 21.0, stale_strict=True).reason == "min_off"


def test_stale_strict_keeps_running_command_and_shutoff_and_peak():
    g = _guard()
    g.observe(-300, 0.0)
    assert _filter(g, -300, 0, -300, 5.0, stale=True, stale_strict=True).power == -300
    assert _filter(g, 0, 0, -300, 6.0, stale=True, stale_strict=True).power == 0
    g2 = _guard_after_shutoff()
    assert _filter(g2, -500, 900, 0, 20.0, stale=True, stale_strict=True, peak=True).power == -500


def test_stale_strict_blocks_a_flip():
    g = _guard()
    g.observe(200, 0.0)
    assert _filter(g, -30, 100, 200, 5.0, stale=True, stale_strict=True).power == 0


# --- 2) large error must persist before it bypasses ------------------------

def test_short_spike_no_longer_bypasses_budget_or_threshold():
    g = _guard(budget_per_hour=1)
    g.observe(0, 0.0)
    g.observe(200, 1.0)
    g.observe(0, 2.0)  # budget of 1 used up, min_off until 62
    t = 100.0
    # 8-s spike of +1500 W: with debounce the budget still holds it.
    for i in range(4):
        d = _filter(g, -300, 1500, 0, t + 2 * i, error_persist_s=15)
        assert d.reason == "budget"
    assert g.status(t)["error_debounced_today"] == 1
    # Without debounce the same spike bypasses.
    g2 = _guard(budget_per_hour=1)
    g2.observe(0, 0.0)
    g2.observe(200, 1.0)
    g2.observe(0, 2.0)
    assert _filter(g2, -300, 1500, 0, t).reason == "bypass_error"


def test_persistent_error_bypasses_after_15_s():
    g = _guard(budget_per_hour=1)
    g.observe(0, 0.0)
    g.observe(200, 1.0)
    g.observe(0, 2.0)
    t = 100.0
    for i in range(8):
        _filter(g, -300, 1500, 0, t + 2 * i, error_persist_s=15)
    assert _filter(g, -300, 1500, 0, t + 16, error_persist_s=15).reason == "bypass_error"


def test_error_below_threshold_resets_the_timer():
    g = _guard(budget_per_hour=1)
    g.observe(0, 0.0)
    g.observe(200, 1.0)
    g.observe(0, 2.0)
    _filter(g, -300, 1500, 0, 100.0, error_persist_s=15)
    _filter(g, 0, 50, 0, 110.0, error_persist_s=15)
    assert _filter(g, -300, 1500, 0, 116.0, error_persist_s=15).reason == "budget"


# --- 3) J: running charge held through a short spike ------------------------

def _ctrl(**kw):
    c = SimpleNamespace(previous_power=300.0, min_charge_power=30, min_discharge_power=30,
                        _capacity_protection_status={"action": "conserving"})
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def _clock(monkeypatch, start=1000.0):
    t = [start]
    monkeypatch.setattr(omni.time, "monotonic", lambda: t[0])
    return t


def test_spike_hold_off_by_default(monkeypatch):
    _clock(monkeypatch)
    c = _ctrl()
    assert C._apply_charge_spike_hold(c, 0, 1500) == 0


def test_spike_hold_keeps_minimum_charge_then_releases(monkeypatch):
    t = _clock(monkeypatch)
    c = _ctrl(**{CONF_CHARGE_SPIKE_HOLD_ENABLED: True})
    assert C._apply_charge_spike_hold(c, 0, 1500) == 30
    c.previous_power = 30
    t[0] += CHARGE_SPIKE_HOLD_S - 1
    assert C._apply_charge_spike_hold(c, -200, 1500) == 30
    t[0] += 2
    assert C._apply_charge_spike_hold(c, 0, 1500) == 0  # hold spent: stop goes through
    assert C._apply_charge_spike_hold(c, 0, 1500) == 0  # and does not re-arm
    assert c._spike_holds_today == 1


def test_spike_ends_and_charge_resumes(monkeypatch):
    _clock(monkeypatch)
    c = _ctrl(**{CONF_CHARGE_SPIKE_HOLD_ENABLED: True})
    assert C._apply_charge_spike_hold(c, 0, 1500) == 30
    c.previous_power = 30
    assert C._apply_charge_spike_hold(c, 250, -220) == 250
    assert c._spike_hold_since is None


def test_spike_hold_never_during_peak_shaving(monkeypatch):
    _clock(monkeypatch)
    c = _ctrl(**{CONF_CHARGE_SPIKE_HOLD_ENABLED: True})
    c._capacity_protection_status["action"] = "shaving"
    assert C._apply_charge_spike_hold(c, -500, 1500) == -500


def test_cp_conserving_request_holds_even_when_pd_still_charges(monkeypatch):
    _clock(monkeypatch)
    c = _ctrl(**{CONF_CHARGE_SPIKE_HOLD_ENABLED: True})
    assert C._charge_spike_hold_active(c, True) is True
    c._cp_spike_stop_request = True
    assert C._apply_charge_spike_hold(c, 290, 0) == 30


# --- 4) no discharge below 50 W --------------------------------------------

def test_discharge_floor(monkeypatch):
    c = _ctrl(previous_power=0)
    assert C._apply_discharge_floor(c, -30) == -30
    setattr(c, CONF_DISCHARGE_FLOOR_ENABLED, True)
    c._capacity_protection_status["action"] = "idle"
    assert C._apply_discharge_floor(c, -30) == 0
    assert C._apply_discharge_floor(c, -45) == 0
    assert C._apply_discharge_floor(c, -50) == -50
    assert C._apply_discharge_floor(c, -30) == 0
    assert C._apply_discharge_floor(c, 30) == 30
    assert c._discharge_floor_today == 2  # two episodes
    c._capacity_protection_status["action"] = "shaving"
    assert C._apply_discharge_floor(c, -30) == -30


def test_relay_guard_sensor_shows_the_counters():
    from custom_components.omnibattery.sensors.aggregate_sensors import RelayGuardSensor

    status = {"state": "pass", "stale_blocked_today": 3, "error_debounced_today": 2,
              "charge_spike_holds_today": 5, "discharge_floor_today": 1,
              "fixes": ["discharge_floor_enabled"]}
    sensor = RelayGuardSensor(SimpleNamespace(get_relay_guard_status=lambda: status))
    attrs = sensor.extra_state_attributes
    assert attrs["stale_blocked_today"] == 3
    assert attrs["charge_spike_holds_today"] == 5
    assert attrs["fixes"] == ["discharge_floor_enabled"]


# --- review fixes -------------------------------------------------------------

def test_floor_engages_at_the_floor_when_the_demand_is_there():
    c = _ctrl(previous_power=0, deadband=40)
    setattr(c, CONF_DISCHARGE_FLOOR_ENABLED, True)
    c._capacity_protection_status["action"] = "idle"
    # PD from idle asks -35 W for 100 W import: without the raise the demand
    # would never be covered (incremental PD restarts from 0 every cycle).
    assert C._apply_discharge_floor(c, -35, 100) == -50
    assert C._apply_discharge_floor(c, -30, 5) == 0  # small demand stays idle


def test_debounce_forgets_an_old_large_error_after_a_gap():
    g = _guard(budget_per_hour=1)
    g.observe(0, 0.0)
    g.observe(200, 1.0)
    g.observe(0, 2.0)
    _filter(g, -300, 1500, 0, 100.0, error_persist_s=15)
    # 60 s without a judged cycle (deadband exits), then a new spike:
    assert _filter(g, -300, 1500, 0, 160.0, error_persist_s=15).reason == "budget"
    assert _filter(g, -300, 1500, 0, 170.0, error_persist_s=15).reason == "budget"
    assert _filter(g, -300, 1500, 0, 176.0, error_persist_s=15).reason == "bypass_error"


def test_end_of_surplus_is_no_spike(monkeypatch):
    _clock(monkeypatch)
    c = _ctrl(deadband=40, **{CONF_CHARGE_SPIKE_HOLD_ENABLED: True})
    assert C._apply_charge_spike_hold(c, 0, 80) == 0  # slow end of surplus
    assert C._apply_charge_spike_hold(c, 0, 1300) == 30


def test_cp_conserving_spike_keeps_charge_and_lets_the_pd_see_it(monkeypatch):
    from .test_cp_chatter_fixes import _cp_controller

    _clock(monkeypatch)
    ctrl = _cp_controller(previous_power=300.0, ac_power=-300)
    ctrl.deadband = 40
    setattr(ctrl, CONF_CHARGE_SPIKE_HOLD_ENABLED, True)
    # Spike: grid +1250 W while charging 300 W -> house ~1550 W.
    target, _ = ctrl._apply_capacity_protection(1250.0, active_target=20.0)
    assert ctrl._capacity_protection_status["action"] == "conserving"
    assert ctrl._capacity_protection_force_idle is False
    assert target == pytest.approx(20.0)  # normal target, not target = actual
    assert ctrl._capacity_protection_block_discharge is True
    # The PD then steps down / asks to discharge: blocked, held at minimum.
    ctrl.min_charge_power = 30
    assert C._apply_charge_spike_hold(ctrl, 0, 1230.0) == 30


def test_cp_conserving_small_import_is_held_then_force_idles(monkeypatch):
    """2.0.6: a few watts of import no longer stop a running charge at once."""
    from .test_cp_chatter_fixes import _cp_controller

    clock = _clock(monkeypatch)
    ctrl = _cp_controller(previous_power=30.0, ac_power=-30)
    ctrl.deadband = 40
    setattr(ctrl, CONF_CHARGE_SPIKE_HOLD_ENABLED, True)
    ctrl._apply_capacity_protection(59.0, active_target=20.0)
    assert ctrl._capacity_protection_force_idle is False
    assert ctrl._capacity_protection_block_discharge is True  # reserve untouched
    clock[0] += 31
    ctrl._apply_capacity_protection(59.0, active_target=20.0)
    assert ctrl._capacity_protection_force_idle is True


def test_cp_conserving_without_switch_unchanged(monkeypatch):
    from .test_cp_chatter_fixes import _cp_controller

    _clock(monkeypatch)
    ctrl = _cp_controller(previous_power=300.0, ac_power=-300)
    ctrl.deadband = 40
    ctrl._apply_capacity_protection(1250.0, active_target=20.0)
    assert ctrl._capacity_protection_force_idle is True
