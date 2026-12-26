"""FORK: closed-loop simulation of the full-charge obligation over 16 days.

A small plant model (house load, PV, one 5.12 kWh battery) drives the REAL
``FullChargeDueManager`` together with the REAL capacity-protection stage
``ChargeDischargeController._apply_capacity_protection`` and its discharge
block ``_apply_capacity_protection_discharge_block`` every 5 minutes. The PD
is replaced by an ideal one-step controller (battery moves the grid exactly to
the target), so every deviation comes from the decision logic under test.

An external writer (as an EV integration that writes the threshold entity)
changes the configured capacity-protection SOC threshold every 3 hours to
20 / 40 / 60 / 100 %. HA is restarted once in the middle of a due phase.

Scenario (PV peak per day, kW): two dark days, two sunny days, then dark
weeks again. The last full charge was 10 days before the start, so a full
charge is due from the first cycle.
"""
from __future__ import annotations

import asyncio
import math
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from custom_components.omnibattery import ChargeDischargeController
from custom_components.omnibattery.control import full_charge_due as fcd
from custom_components.omnibattery.control.full_charge_due import FullChargeDueManager

from .test_cp_chatter_fixes import _cp_controller

STEP = timedelta(minutes=5)
H = STEP.total_seconds() / 3600
START = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
DAYS = 16
CAP_WH = 5120.0
MAX_CHARGE = 1800.0
MAX_DISCHARGE = 2500.0
MIN_SOC = 12.0
PEAK_LIMIT = 7000.0
PV_PEAK_KW = [0.6, 0.8, 3.5, 3.5] + [0.7] * 12
EXTERNAL_THRESHOLDS = [20, 40, 60, 100]


class _Store:
    def __init__(self):
        self.data = None

    async def async_load(self):
        return self.data

    async def async_save(self, data):
        self.data = data

    def async_delay_save(self, factory, _delay):
        self.data = factory()


def _house_w(t: datetime) -> float:
    h = t.hour + t.minute / 60
    load = 350.0
    if 6.5 <= h < 8:
        load += 900
    if 17 <= h < 22:
        load += 1100
    # one short 9 kW peak (cooking + heat pump + EV) every evening at 18:00
    if 18 <= h < 18.25:
        load += 8000
    return load


def _pv_w(t: datetime) -> float:
    day = (t - START).days
    h = t.hour + t.minute / 60
    if not 8 <= h <= 16:
        return 0.0
    return 1000 * PV_PEAK_KW[day] * math.sin(math.pi * (h - 8) / 8)


def _run(monkeypatch):
    clock = {"now": START}
    monkeypatch.setattr(fcd.dt_util, "utcnow", lambda: clock["now"])

    ctrl = _cp_controller(previous_power=0.0, ac_power=0)
    ctrl.capacity_protection_limit = PEAK_LIMIT
    ctrl._effective_peak_limit = lambda: PEAK_LIMIT
    battery = ctrl.coordinators[0]
    battery.name = "Venus"
    battery.max_soc = 100
    battery.battery_manual_mode_enabled = False
    soc = {"value": 45.0}
    batt = {"w": 0.0}  # + charge / - discharge
    battery.data["battery_soc"] = soc["value"]
    ctrl._measured_battery_power = lambda: batt["w"]
    ctrl._weekly_charge_mgr = SimpleNamespace(
        is_battery_full=lambda _c: soc["value"] >= 100
    )
    ctrl._backup_cooldown_until = {}
    ctrl.full_charge_due_enabled = True
    ctrl.full_charge_due_interval_days = 7
    ctrl.capacity_protection_soc_hysteresis = 2

    store = _Store()
    mgr = FullChargeDueManager(None, None, ctrl, store=store)
    mgr.last_full = START - timedelta(days=10)
    ctrl._full_charge_due_mgr = mgr

    log = []
    restarted = False
    steps = int(DAYS * 24 / H)
    for i in range(steps):
        now = START + i * STEP
        clock["now"] = now

        # external writer: every 3 h another configured threshold
        if now.minute == 0 and now.hour % 3 == 0:
            ctrl.capacity_protection_soc_threshold = EXTERNAL_THRESHOLDS[
                (i // 36) % len(EXTERNAL_THRESHOLDS)
            ]

        # HA restart in the middle of the first due phase (day 1, 12:00)
        if not restarted and now == START + timedelta(days=1, hours=12):
            asyncio.run(mgr.async_flush_state())
            mgr = FullChargeDueManager(None, None, ctrl, store=store)
            asyncio.run(mgr.load_state())
            ctrl._full_charge_due_mgr = mgr
            restarted = True

        battery.data["battery_soc"] = soc["value"]
        mgr.update(now)
        due = mgr.is_due(now)

        net = _house_w(now) - _pv_w(now)  # grid without battery
        grid = net + batt["w"]
        ctrl.previous_power = batt["w"]
        target, sensor = ctrl._apply_capacity_protection(
            grid, active_target=20.0, physical_actual=grid
        )
        action = ctrl._capacity_protection_status["action"]
        new = batt["w"] + (target - sensor)  # ideal PD: grid -> target
        if ctrl._capacity_protection_force_idle:
            new = 0.0
            ctrl._capacity_protection_force_idle = False
        new = ctrl._apply_capacity_protection_discharge_block(new)
        new = max(-MAX_DISCHARGE, min(MAX_CHARGE, new))
        if new > 0 and soc["value"] >= 100:
            new = 0.0
        if new < 0 and soc["value"] <= MIN_SOC:
            new = 0.0
        batt["w"] = new
        soc["value"] = max(0.0, min(100.0, soc["value"] + new * H / CAP_WH * 100))

        log.append(
            dict(
                t=now,
                due=due,
                action=action,
                configured=ctrl.capacity_protection_soc_threshold,
                effective=ctrl._capacity_protection_status["soc_threshold"],
                batt=new,
                grid=net + new,
                soc=soc["value"],
            )
        )
    return log, mgr


def _day_table(log):
    rows = []
    for day in range(DAYS):
        part = [r for r in log if (r["t"] - START).days == day]
        house_dis = sum(-r["batt"] * H for r in part if r["batt"] < 0 and r["action"] != "shaving")
        shave = sum(-r["batt"] * H for r in part if r["batt"] < 0 and r["action"] == "shaving")
        charge = sum(r["batt"] * H for r in part if r["batt"] > 0)
        rows.append(
            dict(
                day=day,
                due_share=sum(r["due"] for r in part) / len(part),
                soc_min=min(r["soc"] for r in part),
                soc_max=max(r["soc"] for r in part),
                charge_wh=charge,
                house_discharge_wh=house_dis,
                shaving_wh=shave,
                grid_max=max(r["grid"] for r in part),
            )
        )
    return rows


@pytest.fixture(scope="module")
def sim():
    mp = pytest.MonkeyPatch()
    try:
        log, mgr = _run(mp)
    finally:
        mp.undo()
    return log, mgr, _day_table(log)


def test_due_from_the_start_and_effective_threshold_is_100(sim):
    log, _, _ = sim
    first = log[0]
    assert first["due"] is True
    due_rows = [r for r in log if r["due"]]
    assert {r["effective"] for r in due_rows} == {100}
    # the external writer really did vary the configured value meanwhile
    assert {r["configured"] for r in due_rows} == set(EXTERNAL_THRESHOLDS)


def test_no_house_discharge_while_due_whatever_the_configured_threshold(sim):
    log, _, _ = sim
    for r in log:
        if r["due"] and r["batt"] < 0:
            assert r["action"] == "shaving", r


def test_peaks_are_still_shaved_while_due(sim):
    log, _, _ = sim
    peaks = [r for r in log if r["due"] and r["t"].hour == 18 and r["t"].minute < 15]
    assert peaks
    for r in peaks:
        assert r["action"] == "shaving"
        assert r["batt"] < 0
        assert r["grid"] <= PEAK_LIMIT + 1


def test_full_charge_clears_due_and_restores_normal_operation(sim):
    log, mgr, _ = sim
    full = next(r for r in log if r["soc"] >= 100)
    after = [r for r in log if r["t"] > full["t"]]
    assert after[0]["due"] is False
    # normal operation follows the externally written threshold again
    assert any(r["effective"] == r["configured"] < 100 for r in after)
    # the battery serves the house again (evening discharge without a peak)
    assert any(r["batt"] < 0 and r["action"] != "shaving" for r in after)


def test_due_again_seven_days_after_the_last_full_charge(sim):
    log, mgr, _ = sim
    # last full step of the sunny days; afterwards it stays dark
    last_full_step = max(
        r["t"] for r in log if r["soc"] >= 100 and r["t"] < START + timedelta(days=5)
    )
    redue = next(r for r in log if r["t"] > last_full_step and r["due"])
    gap = redue["t"] - last_full_step
    assert timedelta(days=7) < gap <= timedelta(days=7, minutes=10)


def test_dark_days_fill_the_battery_over_several_days(sim):
    """Second due phase: no sun to speak of, PV fills it day by day."""
    _, _, rows = sim
    second = [r for r in rows if r["day"] >= 11]
    assert all(r["house_discharge_wh"] == 0 for r in second if r["due_share"] == 1)
    assert second[-1]["soc_max"] >= 100


def test_restart_keeps_the_due_state(sim):
    log, _, _ = sim
    around = [
        r for r in log
        if START + timedelta(days=1, hours=11) <= r["t"] <= START + timedelta(days=1, hours=13)
    ]
    assert all(r["due"] for r in around)


def test_print_daily_summary(sim, capsys):
    _, _, rows = sim
    with capsys.disabled():
        print("\nTag | fällig | SOC min-max | Laden kWh | Entladen Haus kWh | Peak kWh | Netz max W")
        for r in rows:
            print(
                f"{r['day']:>3} | {r['due_share']:>5.0%} | {r['soc_min']:5.1f}-{r['soc_max']:5.1f} |"
                f" {r['charge_wh'] / 1000:6.2f} | {r['house_discharge_wh'] / 1000:6.2f} |"
                f" {r['shaving_wh'] / 1000:5.2f} | {r['grid_max']:6.0f}"
            )
