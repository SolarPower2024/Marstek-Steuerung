"""FORK: charging to 100 % while the full-charge obligation is due.

The obligation limits discharge until the battery is full, but two things kept
it from ever getting full: a configured max SOC below 100 %, and the charge
hysteresis that latched at 3.60 V top-cell voltage with 99 % SOC. Only surplus
charges; the configured max SOC is never changed.
"""
from __future__ import annotations

import inspect
from datetime import UTC, datetime, timedelta
from types import MethodType, SimpleNamespace

import pytest

import custom_components.omnibattery as omni
from custom_components.omnibattery import ChargeDischargeController
from custom_components.omnibattery.control import evcc_interface as evcc
from custom_components.omnibattery.control import full_charge_due as fcd
from custom_components.omnibattery.control.full_charge_due import FullChargeDueManager
from custom_components.omnibattery.control.weekly_full_charge import (
    WeeklyFullChargeManager,
)

from .test_charge_hysteresis import _controller, _Coord

_CHARGING = 2
_STANDBY = 1


class _Battery(_Coord):
    """v2: ``max_soc`` mirrors the cutoff register, the entry keeps the setting."""

    def __init__(self, *, soc, max_soc, hardware=True, write_ok=True, **kw):
        super().__init__(soc=soc, max_soc=max_soc, pct=2, **kw)
        self.capabilities = SimpleNamespace(
            hardware_soc_cutoff=hardware, engage_grace_s=0
        )
        self._config_entry = SimpleNamespace(
            data={"batteries": [{"name": self.name, "max_soc": max_soc}]}
        )
        self.commanded_charge_power = 200
        self.data.update(battery_power=200, inverter_state=_CHARGING)
        self.write_ok = write_ok
        self.writes: list[int] = []

    async def set_charge_cutoff(self, soc):
        self.writes.append(soc)
        return self.write_ok

    def poll(self):
        """The next poll reads the register back."""
        if self.writes and self.write_ok:
            self.max_soc = self.writes[-1]


@pytest.fixture
def mono(monkeypatch):
    clock = {"t": 1000.0}
    monkeypatch.setattr(fcd.time, "monotonic", lambda: clock["t"])
    return clock


def _setup(battery, *, due=True, cp=True, request=evcc.REQUEST_NORMAL, manual_slot=None):
    ctrl = _controller(battery)
    weekly = WeeklyFullChargeManager.__new__(WeeklyFullChargeManager)
    weekly._controller = ctrl
    weekly._bms_cutoff_counts = {}
    weekly._bms_charge_commanded_at = {battery.name: 0.0}
    weekly._already_complete_logged = False
    weekly.is_active = lambda: False
    ctrl._weekly_charge_mgr = weekly
    ctrl.weekly_full_charge_complete = False
    ctrl._non_responsive = SimpleNamespace(is_excluded=lambda _c: False)
    ctrl._is_backup_function_active = lambda _c: False
    ctrl._is_manual_slot_owned = lambda _c: False
    ctrl.capacity_protection_enabled = cp
    ctrl.full_charge_due_enabled = True
    ctrl.full_charge_due_interval_days = 7
    ctrl._evcc = SimpleNamespace(effective_request=lambda _now: request)
    ctrl._get_active_slot = lambda _c, _d="any": manual_slot
    ctrl._slot_manual_direction_for = lambda slot, _c: slot and slot["manual"]
    for name in ("_weekly_full_charge_unlocked", "_effective_charge_max_soc"):
        setattr(ctrl, name, MethodType(getattr(ChargeDischargeController, name), ctrl))
    mgr = FullChargeDueManager(None, None, ctrl)
    mgr.last_full = datetime.now(UTC) - timedelta(days=10 if due else 2)
    ctrl._full_charge_due_mgr = mgr
    return ctrl, weekly, mgr


def _finish(coro):
    """Run a coroutine that never really waits; no event loop per cycle."""
    with pytest.raises(StopIteration):
        coro.send(None)


def _run(ctrl, weekly, mgr):
    """One control cycle in the order of the controller."""
    weekly.tick_bms_cutoff()
    mgr.update()
    _finish(mgr.async_sync_charge_cutoff())
    ChargeDischargeController._refresh_battery_charge_limit_blocks(ctrl)
    available = ChargeDischargeController._get_available_batteries(ctrl, True, False)
    return bool(available) and not ctrl._blocks.get(ctrl.coordinators[0])


# --- 99 % / 3.60 V --------------------------------------------------------------

def test_top_cell_at_99_percent_does_not_end_the_charge():
    """Was stuck here: the hysteresis latched, nothing was commanded any more,
    so the BMS cutoff that ends the obligation could never be confirmed."""
    battery = _Battery(soc=99, max_soc=100, vmax=3.60)
    ctrl, weekly, mgr = _setup(battery)
    for _ in range(50):
        assert _run(ctrl, weekly, mgr) is True
    assert mgr.is_due()  # still accepting charge: not full yet


def test_bms_cutoff_at_99_percent_ends_the_obligation(bms_cutoff_clock):
    battery = _Battery(soc=99, max_soc=100, vmax=3.63)
    ctrl, weekly, mgr = _setup(battery)
    assert _run(ctrl, weekly, mgr) is True
    battery.data.update(battery_power=0, inverter_state=_STANDBY)
    assert _run(ctrl, weekly, mgr) is True
    assert mgr.is_due(), "a single refusal is no proof"
    for _ in range(20):
        _run(ctrl, weekly, mgr)
    assert not mgr.is_due()
    assert _run(ctrl, weekly, mgr) is False  # full: normal limits hold again
    assert battery._hysteresis_active is True


def test_pause_of_the_surplus_does_not_count_as_full(bms_cutoff_clock):
    battery = _Battery(soc=99, max_soc=100, vmax=3.60)
    ctrl, weekly, mgr = _setup(battery)
    battery.commanded_charge_power = 0
    battery.data.update(battery_power=0, inverter_state=_STANDBY)
    for _ in range(100):
        assert _run(ctrl, weekly, mgr) is True
    assert mgr.is_due()


def test_not_due_keeps_the_normal_hold():
    battery = _Battery(soc=99, max_soc=100, vmax=3.60)
    ctrl, weekly, mgr = _setup(battery, due=False)
    assert _run(ctrl, weekly, mgr) is False


# --- configured max SOC below 100 % -----------------------------------------------

def test_software_max_soc_is_lifted_only_while_due():
    battery = _Battery(soc=95, max_soc=90, hardware=False, battery_version="v3")
    ctrl, weekly, mgr = _setup(battery)
    assert _run(ctrl, weekly, mgr) is True
    battery.data["battery_soc"] = 100
    assert _run(ctrl, weekly, mgr) is False
    assert not mgr.is_due()
    battery.data["battery_soc"] = 95
    assert _run(ctrl, weekly, mgr) is False
    assert battery.max_soc == 90
    assert battery.writes == []


def test_hardware_cutoff_is_raised_and_restored(mono):
    battery = _Battery(soc=90, max_soc=90)
    ctrl, weekly, mgr = _setup(battery)
    # Written, but the register still says 90 %: no charge the BMS would refuse.
    assert _run(ctrl, weekly, mgr) is False
    assert _run(ctrl, weekly, mgr) is False
    assert battery.writes == [100]
    battery.poll()
    assert _run(ctrl, weekly, mgr) is True

    battery.data["battery_soc"] = 100
    assert _run(ctrl, weekly, mgr) is False
    assert battery.writes == [100, 90]
    # Until the register reads back the raised value is not the user's ceiling.
    battery.data["battery_soc"] = 95
    assert _run(ctrl, weekly, mgr) is False
    battery.poll()
    _run(ctrl, weekly, mgr)
    assert battery.max_soc == 90
    assert battery.writes == [100, 90]
    assert mgr.user_charge_ceiling(battery) is None
    assert battery._config_entry.data["batteries"][0]["max_soc"] == 90


def test_refused_cutoff_write_is_retried_slowly(mono):
    battery = _Battery(soc=90, max_soc=90, write_ok=False)
    ctrl, weekly, mgr = _setup(battery)
    for _ in range(50):
        assert _run(ctrl, weekly, mgr) is False
    assert battery.writes == [100]
    mono["t"] += 121
    _run(ctrl, weekly, mgr)
    assert battery.writes == [100, 100]


def test_switching_the_obligation_off_restores_the_cutoff(mono):
    battery = _Battery(soc=92, max_soc=90)
    ctrl, weekly, mgr = _setup(battery)
    _run(ctrl, weekly, mgr)
    battery.poll()
    ctrl.full_charge_due_enabled = False
    assert _run(ctrl, weekly, mgr) is False
    assert battery.writes == [100, 90]


def test_full_max_soc_needs_no_register_write():
    battery = _Battery(soc=60, max_soc=100)
    ctrl, weekly, mgr = _setup(battery)
    assert _run(ctrl, weekly, mgr) is True
    assert battery.writes == []


# --- never from the grid ----------------------------------------------------------

@pytest.mark.parametrize(
    "kw",
    [
        {"request": evcc.REQUEST_GRID_CHARGE},
        {"manual_slot": {"manual": ("charge", 1000)}},
        {"cp": False},
    ],
)
@pytest.mark.parametrize("hardware", [False, True])
def test_other_charges_keep_the_configured_max_soc(mono, kw, hardware):
    battery = _Battery(soc=95, max_soc=90, hardware=hardware)
    ctrl, weekly, mgr = _setup(battery, **kw)
    for _ in range(3):
        assert _run(ctrl, weekly, mgr) is False
        battery.poll()


def test_obligation_alone_commands_nothing():
    """It only opens the ceiling; the controller charges from surplus as before."""
    battery = _Battery(soc=50, max_soc=100)
    battery.commanded_charge_power = 0
    ctrl, weekly, mgr = _setup(battery)
    _run(ctrl, weekly, mgr)
    assert battery.commanded_charge_power == 0


# --- weekly full charge --------------------------------------------------------------

def test_weekly_completion_counts_as_full():
    """Its completion clears the BMS cutoff counters in the same cycle."""
    battery = _Battery(soc=99, max_soc=100)
    ctrl, _, mgr = _setup(battery)
    mgr.update()
    assert mgr.is_due()
    ctrl.weekly_full_charge_complete = True
    mgr.update()
    assert not mgr.is_due()


def test_restored_weekly_completion_is_no_new_full_charge():
    battery = _Battery(soc=60, max_soc=100)
    ctrl, _, mgr = _setup(battery)
    ctrl.weekly_full_charge_complete = True  # restored after a restart
    mgr.update()
    assert mgr.is_due()


def test_weekly_charge_owns_the_register(mono):
    battery = _Battery(soc=90, max_soc=90)
    ctrl, weekly, mgr = _setup(battery)
    weekly.is_active = lambda: True
    _run(ctrl, weekly, mgr)
    assert battery.writes == []


# --- batteries that cannot take part --------------------------------------------------

def _pair(first, second, **kw):
    ctrl, weekly, mgr = _setup(first, **kw)
    ctrl.coordinators.append(second)
    weekly._bms_charge_commanded_at[second.name] = 0.0
    return ctrl, weekly, mgr


def _may_charge(ctrl, battery):
    available = ChargeDischargeController._get_available_batteries(ctrl, True, False)
    return battery in available and not ctrl._blocks.get(battery)


def _cycles(ctrl, weekly, mgr, mono, n, *polled):
    for _ in range(n):
        mono["t"] += 2
        _run(ctrl, weekly, mgr)
        for battery in polled:
            battery.poll()


def test_battery_handed_back_by_rs485_is_never_written(mono):
    a = _Battery(soc=90, max_soc=90, name="A")
    b = _Battery(soc=60, max_soc=90, name="B")
    b.rs485_user_disabled = True
    ctrl, weekly, mgr = _pair(a, b)
    _cycles(ctrl, weekly, mgr, mono, 500, a, b)
    assert b.writes == []
    assert a.writes == [100]
    assert _may_charge(ctrl, a)


def test_battery_handed_back_while_raised_is_not_written(mono):
    battery = _Battery(soc=92, max_soc=90)
    ctrl, weekly, mgr = _setup(battery)
    _cycles(ctrl, weekly, mgr, mono, 2, battery)
    battery.rs485_user_disabled = True
    ctrl.full_charge_due_enabled = False
    _cycles(ctrl, weekly, mgr, mono, 300, battery)
    assert battery.writes == [100]
    battery.rs485_user_disabled = False  # back under control: restored
    _cycles(ctrl, weekly, mgr, mono, 2, battery)
    assert battery.writes == [100, 90]


def test_refusing_register_holds_back_only_its_own_battery(mono):
    a = _Battery(soc=90, max_soc=90, name="A")
    b = _Battery(soc=90, max_soc=90, name="B", write_ok=False)
    ctrl, weekly, mgr = _pair(a, b)
    _cycles(ctrl, weekly, mgr, mono, 3, a, b)
    assert _may_charge(ctrl, a)
    assert not _may_charge(ctrl, b)
    # Below its own cutoff it charges as usual.
    b.data["battery_soc"] = 80
    _cycles(ctrl, weekly, mgr, mono, 1, a, b)
    assert _may_charge(ctrl, b)


def test_refusing_register_is_written_less_and_less_often(mono):
    battery = _Battery(soc=90, max_soc=90, write_ok=False)
    ctrl, weekly, mgr = _setup(battery)
    _cycles(ctrl, weekly, mgr, mono, 1800)  # one hour
    assert 5 <= len(battery.writes) <= 7


def _out(ctrl, battery, how):
    if how == "unavailable":
        battery.is_available = False
    elif how == "no_data":
        battery.data = {}
        battery.is_available = False
    elif how == "rs485":
        battery.rs485_user_disabled = True
    elif how == "backup":
        ctrl._is_backup_function_active = lambda c: c is battery
    elif how == "charge_off":
        battery.allow_charge = False
    elif how == "excluded":
        ctrl._non_responsive = SimpleNamespace(is_excluded=lambda c: c is battery)


OUT = pytest.mark.parametrize(
    "how", ["unavailable", "no_data", "rs485", "backup", "charge_off", "excluded"]
)


@OUT
def test_battery_that_cannot_charge_does_not_keep_the_obligation(mono, how):
    a = _Battery(soc=100, max_soc=100, name="A")
    b = _Battery(soc=60, max_soc=100, name="B")
    ctrl, weekly, mgr = _pair(a, b)
    _cycles(ctrl, weekly, mgr, mono, 10)
    _out(ctrl, b, how)
    # A short dropout proves nothing.
    _cycles(ctrl, weekly, mgr, mono, int(fcd.NOT_PARTICIPATING_S / 2) - 10)
    assert mgr.is_due()
    _cycles(ctrl, weekly, mgr, mono, 20)
    assert not mgr.is_due()


def test_repeated_dropouts_do_not_add_up(mono):
    a = _Battery(soc=100, max_soc=100, name="A")
    b = _Battery(soc=60, max_soc=100, name="B")
    ctrl, weekly, mgr = _pair(a, b)
    for _ in range(4):
        b.is_available = False
        _cycles(ctrl, weekly, mgr, mono, int(fcd.NOT_PARTICIPATING_S / 2) - 10)
        b.is_available = True
        _cycles(ctrl, weekly, mgr, mono, 1)
    assert mgr.is_due()


@OUT
def test_without_a_participating_battery_nothing_is_fulfilled(mono, how):
    battery = _Battery(soc=100, max_soc=100)
    ctrl, weekly, mgr = _setup(battery)
    _out(ctrl, battery, how)
    _cycles(ctrl, weekly, mgr, mono, int(fcd.NOT_PARTICIPATING_S))
    assert mgr.is_due()


def test_battery_stuck_at_its_cutoff_does_not_keep_the_obligation(mono):
    """Its register refuses 100 %, so it can never get full."""
    a = _Battery(soc=100, max_soc=90, name="A")
    b = _Battery(soc=90, max_soc=90, name="B", write_ok=False)
    ctrl, weekly, mgr = _pair(a, b)
    _cycles(ctrl, weekly, mgr, mono, 200, a, b)
    assert mgr.is_due()
    _cycles(ctrl, weekly, mgr, mono, 600, a, b)
    assert not mgr.is_due()


# --- the register at the start --------------------------------------------------

def _after_failed_setup(register, **kw):
    battery = _Battery(soc=60, max_soc=90, **kw)
    battery.max_soc = register
    battery.charge_cutoff_unconfirmed = True
    battery.data["charging_cutoff_capacity"] = register
    return battery


def test_cutoff_not_taken_at_the_start_is_written_again(mono):
    battery = _after_failed_setup(100, write_ok=False)
    ctrl, weekly, mgr = _setup(battery, due=False)
    _cycles(ctrl, weekly, mgr, mono, 1)
    assert battery.writes == [90]
    assert mgr.user_charge_ceiling(battery) == 90  # software keeps the setting meanwhile
    _cycles(ctrl, weekly, mgr, mono, 360)
    assert 5 <= len(battery.writes) <= 8, "bounded"
    battery.write_ok = True
    _cycles(ctrl, weekly, mgr, mono, 400, battery)
    assert battery.max_soc == 90
    assert mgr.user_charge_ceiling(battery) is None


def test_cutoff_that_is_right_after_all_is_not_written(mono):
    battery = _after_failed_setup(90)
    ctrl, weekly, mgr = _setup(battery, due=False)
    _cycles(ctrl, weekly, mgr, mono, 10)
    assert battery.writes == []


def test_unread_register_stays_open_until_it_is_read(mono):
    """Before the first read ``max_soc`` only repeats the setting."""
    battery = _after_failed_setup(90)
    del battery.data["charging_cutoff_capacity"]
    ctrl, weekly, mgr = _setup(battery, due=False)
    _cycles(ctrl, weekly, mgr, mono, 3)
    battery.max_soc = battery.data["charging_cutoff_capacity"] = 100
    _cycles(ctrl, weekly, mgr, mono, 1)
    assert battery.writes == [90]


def test_handed_back_battery_is_not_written_after_a_failed_setup(mono):
    battery = _after_failed_setup(100)
    battery.rs485_user_disabled = True
    ctrl, weekly, mgr = _setup(battery, due=False)
    _cycles(ctrl, weekly, mgr, mono, 10)
    assert battery.writes == []


def test_setup_marks_a_rejected_configuration():
    source = inspect.getsource(omni._async_setup_entry)
    assert "coordinator.charge_cutoff_unconfirmed = not await coordinator.apply_config(" in source
