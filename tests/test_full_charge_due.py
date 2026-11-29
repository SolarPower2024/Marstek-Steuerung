"""FORK: full-charge obligation (docs/fork/09-vollladungs-pflicht.md).

When the battery has not been full for longer than the interval, discharge is
limited to peak shaving (effective capacity-protection threshold 100 %) until
it is full again. Charging from surplus stays allowed; there is no grid charge.
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from custom_components.omnibattery import ChargeDischargeController
from custom_components.omnibattery.const import (
    CONFIG_NUMBER_DEFINITIONS,
    CONF_CAPACITY_PROTECTION_ENABLED,
    CONF_FULL_CHARGE_DUE_ENABLED,
    CONF_FULL_CHARGE_DUE_INTERVAL_DAYS,
    DEFAULT_FULL_CHARGE_DUE_ENABLED,
    DEFAULT_FULL_CHARGE_DUE_INTERVAL_DAYS,
)
from custom_components.omnibattery.control.full_charge_due import (
    FULL_CHARGE_DUE_SOC_THRESHOLD,
    FullChargeDueManager,
)
from custom_components.omnibattery.sensors.aggregate_sensors import FullChargeDueSensor
from custom_components.omnibattery.switch import FullChargeDueSwitch

from .test_cp_chatter_fixes import _cp_controller

PKG = Path(__file__).resolve().parents[1] / "custom_components" / "omnibattery"
NOW = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)


class _Store:
    def __init__(self, data=None):
        self.data = data
        self.saved = None
        self.delayed = []

    async def async_load(self):
        return self.data

    async def async_save(self, data):
        self.saved = data

    def async_delay_save(self, factory, delay):
        self.delayed.append((factory(), delay))


def _battery(soc=50, *, manual=False, data=True):
    return SimpleNamespace(
        name="Venus",
        data={"battery_soc": soc} if data else None,
        battery_manual_mode_enabled=manual,
    )


def _ctrl(*, enabled=True, interval=7, full=False, batteries=None, cp=True):
    batteries = batteries if batteries is not None else [_battery()]
    full_flag = {"value": full}
    ctrl = SimpleNamespace(
        full_charge_due_enabled=enabled,
        full_charge_due_interval_days=interval,
        capacity_protection_enabled=cp,
        coordinators=batteries,
        _weekly_charge_mgr=SimpleNamespace(is_battery_full=lambda _c: full_flag["value"]),
    )
    return ctrl, full_flag


def _mgr(ctrl, store=None):
    return FullChargeDueManager(None, None, ctrl, store=store or _Store())


# --- manager ------------------------------------------------------------------

def test_defaults_are_off_and_seven_days():
    assert DEFAULT_FULL_CHARGE_DUE_ENABLED is False
    assert DEFAULT_FULL_CHARGE_DUE_INTERVAL_DAYS == 7
    assert CONF_FULL_CHARGE_DUE_ENABLED == "full_charge_due_enabled"
    assert CONF_FULL_CHARGE_DUE_INTERVAL_DAYS == "full_charge_due_interval_days"


def test_due_after_more_than_seven_days():
    ctrl, _ = _ctrl()
    mgr = _mgr(ctrl)
    mgr.last_full = NOW - timedelta(days=7, minutes=1)
    assert mgr.is_due(NOW) is True
    mgr.last_full = NOW - timedelta(days=6, hours=23)
    assert mgr.is_due(NOW) is False


def test_disabled_is_never_due_and_keeps_threshold():
    ctrl, _ = _ctrl(enabled=False)
    mgr = _mgr(ctrl)
    mgr.last_full = NOW - timedelta(days=40)
    assert mgr.is_due(NOW) is False
    assert mgr.effective_soc_threshold(40) == 40


def test_effective_threshold_is_100_while_due():
    ctrl, _ = _ctrl()
    mgr = _mgr(ctrl)
    mgr.last_full = datetime.now(timezone.utc) - timedelta(days=10)
    assert mgr.effective_soc_threshold(40) == FULL_CHARGE_DUE_SOC_THRESHOLD == 100


def test_first_activation_starts_counting_instead_of_blocking():
    ctrl, _ = _ctrl()
    store = _Store()
    mgr = _mgr(ctrl, store)
    mgr.update(NOW)
    assert mgr.last_full == NOW
    assert mgr.is_due(NOW) is False
    assert store.delayed, "first timestamp must be persisted"


def test_full_battery_resets_and_clears_due():
    ctrl, full = _ctrl()
    mgr = _mgr(ctrl)
    mgr.last_full = NOW - timedelta(days=12)
    mgr.update(NOW)
    assert mgr.is_due(NOW) is True
    assert mgr.status(NOW)["due_since"] == NOW.isoformat()

    later = NOW + timedelta(days=2)
    full["value"] = True  # SOC 100 % or confirmed BMS cutoff at 99 %
    mgr.update(later)
    assert mgr.last_full == later
    assert mgr.is_due(later) is False


def test_timestamp_refreshed_while_full_but_throttled():
    ctrl, full = _ctrl(full=True)
    store = _Store()
    mgr = _mgr(ctrl, store)
    mgr.update(NOW)
    assert mgr.last_full == NOW
    mgr.update(NOW + timedelta(minutes=5))
    assert mgr.last_full == NOW
    mgr.update(NOW + timedelta(minutes=11))
    assert mgr.last_full == NOW + timedelta(minutes=11)
    assert len(store.delayed) == 2


def test_tracks_full_charges_while_switched_off():
    ctrl, full = _ctrl(enabled=False, full=True)
    mgr = _mgr(ctrl)
    mgr.update(NOW)
    assert mgr.last_full == NOW
    assert mgr.status(NOW)["state"] == "disabled"


def test_manual_and_dataless_batteries_do_not_count_as_full():
    ctrl, _ = _ctrl(full=True, batteries=[_battery(manual=True), _battery(data=False)])
    mgr = _mgr(ctrl)
    ctrl.full_charge_due_enabled = False
    mgr.update(NOW)
    assert mgr.last_full is None


def test_interval_is_configurable_and_bad_values_fall_back():
    ctrl, _ = _ctrl(interval=3)
    mgr = _mgr(ctrl)
    mgr.last_full = NOW - timedelta(days=4)
    assert mgr.is_due(NOW) is True
    ctrl.full_charge_due_interval_days = "x"
    assert mgr.interval == timedelta(days=7)
    ctrl.full_charge_due_interval_days = 0
    assert mgr.interval == timedelta(days=7)


def test_switching_off_clears_due():
    ctrl, _ = _ctrl()
    mgr = _mgr(ctrl)
    mgr.last_full = NOW - timedelta(days=9)
    mgr.update(NOW)
    assert mgr.is_due(NOW)
    ctrl.full_charge_due_enabled = False
    mgr.update(NOW)
    assert not mgr.is_due(NOW)
    assert mgr.status(NOW)["due_since"] is None


def test_state_survives_restart():
    stored = {
        "last_full": (NOW - timedelta(days=9)).isoformat(),
        "due_since": (NOW - timedelta(days=2)).isoformat(),
    }
    ctrl, _ = _ctrl()
    mgr = _mgr(ctrl, _Store(stored))
    asyncio.run(mgr.load_state())
    assert mgr.last_full == NOW - timedelta(days=9)
    assert mgr.is_due(NOW) is True
    assert mgr.status(NOW)["due_since"] == stored["due_since"]

    store = _Store()
    mgr2 = _mgr(ctrl, store)
    mgr2.last_full = NOW
    asyncio.run(mgr2.async_flush_state())
    assert store.saved == {"last_full": NOW.isoformat(), "due_since": None}


def test_broken_store_is_ignored():
    ctrl, _ = _ctrl()
    mgr = _mgr(ctrl, _Store({"last_full": "kaputt"}))
    asyncio.run(mgr.load_state())
    assert mgr.last_full is None


@pytest.mark.parametrize(
    "enabled, cp, days, state",
    [
        (False, True, 10, "disabled"),
        (True, True, 3, "normal"),
        (True, True, 10, "due"),
        (True, False, 10, "due_inactive"),
    ],
)
def test_status_states(enabled, cp, days, state):
    ctrl, _ = _ctrl(enabled=enabled, cp=cp)
    mgr = _mgr(ctrl)
    mgr.last_full = NOW - timedelta(days=days)
    status = mgr.status(NOW)
    assert status["state"] == state
    assert status["days_since_full"] == days
    assert status["interval_days"] == 7
    assert status["due_at"] == (mgr.last_full + timedelta(days=7)).isoformat()


# --- capacity protection integration ---------------------------------------

def _cp_with_due(*, due: bool, soc: float, ac_power=0, previous_power=0.0):
    ctrl = _cp_controller(previous_power=previous_power, ac_power=ac_power)
    ctrl.coordinators[0].data["battery_soc"] = soc
    ctrl.coordinators[0].max_soc = 100
    ctrl._effective_peak_limit = lambda: 7000
    ctrl._measured_battery_power = lambda: 0.0
    ctrl.full_charge_due_enabled = True
    ctrl.full_charge_due_interval_days = 7
    mgr = FullChargeDueManager(None, None, ctrl, store=_Store())
    mgr.last_full = datetime.now(timezone.utc) - timedelta(days=10 if due else 2)
    ctrl._full_charge_due_mgr = mgr
    return ctrl


def test_due_blocks_house_discharge_above_configured_threshold():
    """SOC 60 % > 40 %: normally idle, while due only peaks may discharge."""
    ctrl = _cp_with_due(due=True, soc=60)

    ctrl._apply_capacity_protection(800.0, active_target=20.0)

    assert ctrl._capacity_protection_status["action"] == "conserving"
    assert ctrl._capacity_protection_block_discharge is True
    assert ctrl._capacity_protection_status["soc_threshold"] == 100
    assert ctrl._capacity_protection_status["full_charge_due"] is True
    assert ctrl.capacity_protection_soc_threshold == 40  # configuration untouched


def test_due_still_shaves_peaks():
    ctrl = _cp_with_due(due=True, soc=60)

    target, _ = ctrl._apply_capacity_protection(9000.0, active_target=20.0)

    assert ctrl._capacity_protection_status["action"] == "shaving"
    assert target == pytest.approx(7000)
    assert ctrl._capacity_protection_block_discharge is False


def test_due_lets_surplus_charge():
    ctrl = _cp_with_due(due=True, soc=60)

    target, _ = ctrl._apply_capacity_protection(-600.0, active_target=20.0)

    assert ctrl._capacity_protection_status["action"] == "charging"
    assert ctrl._capacity_protection_block_discharge is True
    assert target == pytest.approx(20.0)


def test_not_due_keeps_normal_self_consumption():
    ctrl = _cp_with_due(due=False, soc=60)

    ctrl._apply_capacity_protection(800.0, active_target=20.0)

    assert ctrl._capacity_protection_status["action"] == "idle"
    assert ctrl._capacity_protection_block_discharge is False
    assert ctrl._capacity_protection_status["soc_threshold"] == 40
    assert ctrl._capacity_protection_status["full_charge_due"] is False


def test_external_write_of_threshold_cannot_lift_the_block():
    """An automation writing the threshold entity (e.g. 20 %) changes nothing while due."""
    ctrl = _cp_with_due(due=True, soc=60)
    ctrl.capacity_protection_soc_threshold = 20

    ctrl._apply_capacity_protection(800.0, active_target=20.0)

    assert ctrl._capacity_protection_status["action"] == "conserving"
    assert ctrl._capacity_protection_status["soc_threshold"] == 100


def test_controller_without_manager_behaves_as_before():
    ctrl = _cp_controller(previous_power=0.0, ac_power=0)
    assert ChargeDischargeController._capacity_protection_effective_soc_threshold(ctrl) == 40


def test_read_config_defaults_and_values():
    ctrl = object.__new__(ChargeDischargeController)
    ChargeDischargeController._read_full_charge_due_config(ctrl, {})
    assert ctrl.full_charge_due_enabled is False
    assert ctrl.full_charge_due_interval_days == 7
    ChargeDischargeController._read_full_charge_due_config(
        ctrl, {CONF_FULL_CHARGE_DUE_ENABLED: True, CONF_FULL_CHARGE_DUE_INTERVAL_DAYS: 10}
    )
    assert ctrl.full_charge_due_enabled is True
    assert ctrl.full_charge_due_interval_days == 10


# --- entities -------------------------------------------------------------------

def test_sensor_reports_manager_status():
    ctrl, _ = _ctrl()
    mgr = _mgr(ctrl)
    mgr.last_full = datetime.now(timezone.utc) - timedelta(days=9)
    ctrl._full_charge_due_mgr = mgr
    sensor = FullChargeDueSensor(ctrl)
    assert sensor.native_value == "due"
    assert set(sensor.extra_state_attributes) == set(FullChargeDueSensor._ATTRS)
    assert sensor._attr_unique_id == "marstek_venus_system_full_charge_due"
    assert FullChargeDueSensor(SimpleNamespace()).native_value is None


def test_switch_is_a_config_flag():
    assert FullChargeDueSwitch._conf_key == CONF_FULL_CHARGE_DUE_ENABLED
    assert FullChargeDueSwitch._default is False


def test_interval_number_definition():
    d = {x["key"]: x for x in CONFIG_NUMBER_DEFINITIONS}[CONF_FULL_CHARGE_DUE_INTERVAL_DAYS]
    assert (d["min"], d["max"], d["step"], d["default"]) == (1, 60, 1, 7)
    assert d["condition"] == CONF_CAPACITY_PROTECTION_ENABLED


@pytest.mark.parametrize(
    "rel",
    ["strings.json"] + [f"translations/{l}.json" for l in ("en", "de", "es", "fr", "nl", "ca")],
)
def test_translations(rel):
    data = json.loads((PKG / rel).read_text(encoding="utf-8"))["entity"]
    assert data["switch"]["full_charge_due_enabled"]["name"]
    assert data["number"]["full_charge_due_interval_days"]["name"]
    sensor = data["sensor"]["system_full_charge_due"]
    assert set(sensor["state"]) == set(FullChargeDueSensor._STATES)


def test_german_names():
    de = json.loads((PKG / "translations/de.json").read_text(encoding="utf-8"))["entity"]
    assert de["switch"]["full_charge_due_enabled"]["name"] == "Vollladungs-Pflicht"
    assert de["sensor"]["system_full_charge_due"]["state"]["due"] == "Vollladung fällig"
