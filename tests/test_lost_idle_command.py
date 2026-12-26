"""FORK: a 0 W command that did not reach the battery is written again.

After a stop the controller assumes 0 W. Cycles that end in the deadband or
without a new meter sample write nothing, so a battery whose 0 W write got lost
ran on at its old power with nobody noticing.
"""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import custom_components.omnibattery as omni
from custom_components.omnibattery import ChargeDischargeController
from custom_components.omnibattery.const import (
    LOST_IDLE_MAX_RETRIES,
    LOST_IDLE_RETRY_S,
    LOST_IDLE_RETRY_SLOW_S,
)

from .test_control_sample_scheduling import _main_controller, _state
from .test_pd_quality_deadband import _no_rebalance
from .test_set_battery_power_skip import _controller, _Coord, _ok

T0 = datetime(2026, 1, 1, tzinfo=UTC)
RUNNING = {"force_mode": 2, "set_charge_power": 0, "set_discharge_power": 800,
           "battery_power": -800}
IDLE = {"force_mode": 0, "set_charge_power": 0, "set_discharge_power": 0,
        "battery_power": 0}


@pytest.fixture
def clock(monkeypatch):
    now = {"s": 0.0}
    monkeypatch.setattr(omni.time, "monotonic", lambda: 1000.0 + now["s"])
    monkeypatch.setattr(omni.dt_util, "utcnow", lambda: T0 + timedelta(seconds=now["s"]))
    return now


def _setup(data=None):
    coord = _Coord(dict(data or RUNNING))
    coord.apply_power = AsyncMock(return_value=_ok(0))  # accepted, but lost
    ctrl = _controller()
    ctrl.coordinators = [coord]
    ctrl._last_commanded_net_sign[coord] = 0
    ctrl._idle_commanded_started[coord] = T0
    ctrl._set_battery_power = ChargeDischargeController._set_battery_power.__get__(ctrl)
    return ctrl, coord


async def _tick(ctrl):
    await ChargeDischargeController._reassert_lost_idle(ctrl)


async def _run(ctrl, clock, seconds, step=2):
    for _ in range(int(seconds / step)):
        await _tick(ctrl)
        clock["s"] += step


async def test_waits_for_a_poll_newer_than_the_command(clock):
    ctrl, coord = _setup()
    clock["s"] = LOST_IDLE_RETRY_S - 1
    await _tick(ctrl)
    coord.apply_power.assert_not_called()
    clock["s"] = LOST_IDLE_RETRY_S
    await _tick(ctrl)
    assert coord.apply_power.await_args.args[0] == 0


async def test_repeats_are_limited(clock):
    ctrl, coord = _setup()
    await _run(ctrl, clock, LOST_IDLE_RETRY_S * (LOST_IDLE_MAX_RETRIES + 1))
    assert coord.apply_power.await_count == LOST_IDLE_MAX_RETRIES
    await _run(ctrl, clock, LOST_IDLE_RETRY_SLOW_S)
    assert coord.apply_power.await_count == LOST_IDLE_MAX_RETRIES + 1


async def test_a_later_stop_gets_its_own_repeats(clock):
    ctrl, coord = _setup()
    await _run(ctrl, clock, LOST_IDLE_RETRY_S * (LOST_IDLE_MAX_RETRIES + 1))
    ctrl._idle_commanded_started[coord] = T0 + timedelta(seconds=clock["s"])
    clock["s"] += LOST_IDLE_RETRY_S
    await _tick(ctrl)
    assert coord.apply_power.await_count == LOST_IDLE_MAX_RETRIES + 1


async def test_stops_once_the_battery_reads_0(clock):
    ctrl, coord = _setup()
    clock["s"] = 60
    await _tick(ctrl)
    coord.data = dict(IDLE)
    clock["s"] = 120
    await _tick(ctrl)
    assert coord.apply_power.await_count == 1


@pytest.mark.parametrize("sign", [-1, 1, None])
async def test_only_an_own_stop_is_repeated(clock, sign):
    """A running command, or a battery owned by manual mode (no own command)."""
    ctrl, coord = _setup()
    if sign is None:
        ctrl._last_commanded_net_sign.clear()
        ctrl._last_commanded_net_sign[object()] = 0
    else:
        ctrl._last_commanded_net_sign[coord] = sign
    clock["s"] = 60
    await _tick(ctrl)
    coord.apply_power.assert_not_called()


@pytest.mark.parametrize("owner", ["manual", "rs485", "slot", "backup"])
async def test_a_battery_commanded_by_someone_else_is_left_alone(clock, owner):
    ctrl, coord = _setup()
    ctrl._set_battery_power = AsyncMock()
    if owner == "manual":
        coord.battery_manual_mode_enabled = True
    elif owner == "rs485":
        coord.rs485_user_disabled = True
    elif owner == "slot":
        ctrl._manual_slot_owned = {coord}
    else:
        ctrl._is_backup_function_active = lambda _c: True
    clock["s"] = 60
    await _tick(ctrl)
    ctrl._set_battery_power.assert_not_called()


async def test_repeat_is_no_new_switch(clock):
    """The guard and the engage bookkeeping see one stop, not several."""
    ctrl, coord = _setup()
    clock["s"] = 60
    await _tick(ctrl)
    assert ctrl._idle_commanded_started[coord] == T0
    assert ctrl._last_commanded_net_sign[coord] == 0


# --- in the control cycle ----------------------------------------------------------

def _cycle_controller(value):
    holder = {"state": _state(value, T0)}
    ctrl = _main_controller(holder, [])
    battery = ctrl.coordinators[0]
    battery.data.update(RUNNING)
    battery.driver = SimpleNamespace(net_power_from_data=lambda data: -800)
    ctrl.previous_power = 0
    ctrl.last_output_sign = 0
    ctrl.ki = 0.0
    ctrl._zero_cross_since = None
    ctrl._is_backup_function_active = lambda _c: False
    ctrl._power_distribution._rebalance_expired_load_sharing_hold = _no_rebalance
    ctrl._last_commanded_net_sign = {battery: 0}
    ctrl._idle_commanded_started = {battery: T0 - timedelta(seconds=60)}
    writes = []

    async def _write(_coordinator, charge, discharge, **_kw):
        writes.append((charge, discharge))

    ctrl._set_battery_power = _write
    return ctrl, writes


def test_deadband_cycle_repeats_the_lost_stop():
    ctrl, writes = _cycle_controller(5)
    asyncio.run(ctrl._run_control_cycle(now=T0 + timedelta(seconds=1)))
    assert writes == [(0, 0)]
    assert ctrl.previous_power == 0


def test_cycle_without_a_new_sample_repeats_the_lost_stop():
    ctrl, writes = _cycle_controller(5)
    asyncio.run(ctrl._run_control_cycle(now=T0 + timedelta(seconds=1)))
    ctrl._lost_idle_retries.clear()
    asyncio.run(ctrl._run_control_cycle(now=T0 + timedelta(seconds=2)))
    assert writes == [(0, 0), (0, 0)]
    assert ctrl._cycle_kept_last_command is True
