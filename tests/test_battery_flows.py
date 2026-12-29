"""FORK: battery flows for the Energy dashboard (docs/fork/13-energie-dashboard.md)."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

import custom_components.omnibattery as integration
from custom_components.omnibattery import ChargeDischargeController
from custom_components.omnibattery.const.integration_const import (
    CONF_EGT_COMMUNITY_IMPORT_SENSOR,
)
from custom_components.omnibattery.control.grid_view import GridView
from custom_components.omnibattery.sensors.aggregate_sensors import (
    BatteryFlowEnergySensor,
    BatteryFlowPowerSensor,
)
from custom_components.omnibattery.tracking import battery_flows
from custom_components.omnibattery.tracking.battery_flows import (
    BatteryFlows,
    BatteryFlowTracker,
    FlowReading,
    flows_kwh,
    flows_w,
)

EEG_SENSOR = "sensor.omnibattery_eeg_grid_target"


def _reading(grid, battery, community=0.0):
    return FlowReading(("x",), grid, battery, community)


# grid, battery (+ discharging), community import
# -> grid>bat, solar>bat, bat>home, bat>grid, of that eeg>bat
CASES = [
    ((1500, -1000, 0), (1000, 0, 0, 0, 0)),
    ((-200, -1000, 0), (0, 1000, 0, 0, 0)),
    ((300, -1000, 0), (300, 700, 0, 0, 0)),
    ((200, 1000, 0), (0, 0, 1000, 0, 0)),
    ((-600, 1000, 0), (0, 0, 400, 600, 0)),
    ((800, 0, 800), (0, 0, 0, 0, 0)),
    # The community covers everything.
    ((1500, -1000, 1500), (0, 1000, 0, 0, 1000)),
    # It covers the house (500 W) first; the supplier adds the rest.
    ((1500, -1000, 1200), (300, 700, 0, 0, 700)),
    # It does not even cover the house.
    ((1500, -1000, 400), (1000, 0, 0, 0, 0)),
    # Own surplus and community together.
    ((300, -1000, 300), (0, 1000, 0, 0, 300)),
    # A lagging community value never exceeds the grid charge.
    ((1500, -1000, 9000), (0, 1000, 0, 0, 1000)),
    # No community charge while discharging.
    ((200, 1000, 200), (0, 0, 1000, 0, 0)),
]


@pytest.mark.parametrize("values, expected", CASES)
def test_split(values, expected):
    reading = _reading(*values)
    assert flows_w(reading) == pytest.approx(expected)
    assert flows_kwh(reading, reading, 1.0) == pytest.approx([w / 1000 for w in expected])


def test_sign_crossing_inside_an_interval():
    flows = flows_kwh(_reading(500, -500, 500), _reading(-500, -500), 1.0)
    # The 0.125 kWh imported before the crossing all came from the community.
    assert flows == pytest.approx((0.0, 0.5, 0.0, 0.0, 0.125))


class _Store:
    saved = None

    def __init__(self, *_args):
        pass

    async def async_load(self):
        return _Store.saved

    async def async_save(self, data):
        _Store.saved = data

    def async_delay_save(self, data_func, _delay):
        _Store.saved = data_func()


class _World:
    def __init__(self, monkeypatch):
        _Store.saved = None
        monkeypatch.setattr(battery_flows, "Store", _Store)
        self.mono = 1000.0
        monkeypatch.setattr(battery_flows, "monotonic", lambda: self.mono)
        self.states = {}
        self.hass = SimpleNamespace(states=SimpleNamespace(get=self.states.get))
        self.battery = SimpleNamespace(
            name="Venus", is_available=True, data={"ac_power": 0.0},
            async_add_listener=lambda _cb: (lambda: None),
        )
        self.ctrl = SimpleNamespace(
            consumption_sensor="sensor.grid", offgrid_mode_enabled=False,
            coordinators=[self.battery], _grid_view=GridView(), _eeg_grid_target=None,
            meter_inverted=False,
        )
        self.ctrl._apply_meter_transform = (
            lambda state: ChargeDischargeController._apply_meter_transform(self.ctrl, state)
        )
        self.tracker = BatteryFlowTracker(self.hass, self.ctrl)

    def set(self, entity, value, age_s=0.0):
        stamp = datetime.now(timezone.utc) - timedelta(seconds=age_s)
        self.states[entity] = SimpleNamespace(
            state=str(value), attributes={"unit_of_measurement": "W"},
            last_reported=stamp, last_updated=stamp,
        )

    def eeg(self, real_w, community_w):
        """Control on the EEG grid target: its own value stays near 0."""
        self.ctrl.consumption_sensor = EEG_SENSOR
        self.set(EEG_SENSOR, 0)
        self.ctrl._eeg_grid_target = SimpleNamespace(
            entity_id=EEG_SENSOR,
            result=None if real_w is None else SimpleNamespace(real_w=real_w),
            data={CONF_EGT_COMMUNITY_IMPORT_SENSOR: "sensor.community"},
            _number=lambda _entity: community_w,
        )

    def run(self, seconds, step=10.0):
        for _ in range(int(seconds / step)):
            self.mono += step
            self.tracker.sample()


@pytest.fixture
def world(monkeypatch):
    return _World(monkeypatch)


def test_virtual_control_sensor_is_never_the_grid(world):
    """The EEG target reads 0 W while 1500 W come from the grid."""
    world.battery.data["ac_power"] = -1000.0
    world.eeg(real_w=1500.0, community_w=1200.0)
    world.tracker.sample()
    world.run(3600)
    assert world.tracker.totals == pytest.approx({
        "grid_to_battery": 0.3, "solar_to_battery": 0.7, "battery_to_home": 0.0,
        "battery_to_grid": 0.0, "eeg_to_battery": 0.7,
    })


def test_no_eeg_value_counts_nothing(world):
    world.battery.data["ac_power"] = -1000.0
    world.eeg(real_w=None, community_w=1200.0)
    world.tracker.sample()
    world.run(600)
    assert set(world.tracker.totals.values()) == {0.0}


def test_unreadable_community_import_counts_as_grid(world):
    world.battery.data["ac_power"] = -1000.0
    world.eeg(real_w=1500.0, community_w=None)
    flows = flows_w(battery_flows.read_flows(world.hass, world.ctrl))
    assert (flows.eeg_to_battery, flows.grid_to_battery) == (0.0, 1000.0)


def test_real_meter_goes_first_and_an_old_value_falls_back(world):
    world.ctrl._grid_view.configure(
        physical_entity="sensor.real", physical_inverted=True,
        limit_entity=None, limit_margin_pct=0,
    )
    world.battery.data["ac_power"] = -1000.0
    world.eeg(real_w=1500.0, community_w=0.0)
    world.set("sensor.real", -1600)
    reading = battery_flows.read_flows(world.hass, world.ctrl)
    assert (reading.source[0], reading.grid_w) == ("physical", 1600.0)
    # Looking must not touch the state peak shaving works with.
    assert world.ctrl._grid_view.status()["physical_w"] is None
    world.set("sensor.real", -1600, age_s=300)
    reading = battery_flows.read_flows(world.hass, world.ctrl)
    assert (reading.source[0], reading.grid_w) == ("eeg", 1500.0)


def test_plain_control_sensor_gaps_and_offgrid(world):
    world.battery.data["ac_power"] = 1000.0
    world.set("sensor.grid", 0)
    world.tracker.sample()
    world.run(360)
    assert world.tracker.totals["battery_to_home"] == pytest.approx(0.1)
    world.mono += 120  # gap
    world.tracker.sample()
    world.set("sensor.grid", "unavailable")
    world.run(60)
    world.set("sensor.grid", 0)
    world.run(10)
    world.battery.is_available = False
    world.run(60)
    world.battery.is_available = True
    world.ctrl.offgrid_mode_enabled = True
    world.run(60)
    assert world.tracker.totals["battery_to_home"] == pytest.approx(0.1)


def test_a_broken_reading_does_not_reach_the_control_cycle(world, caplog):
    world.battery.data["ac_power"] = "broken"
    world.set("sensor.grid", 0)
    world.run(30)
    assert caplog.text.count("sample failed") == 1


def test_control_cycle_samples_and_unload_saves(world):
    calls = []
    ctrl = SimpleNamespace(
        previous_power=0, no_pd_mode_enabled=False, _no_pd_command_delay=0,
        _min_cycle_interval_s=0, _last_cycle_monotonic=0.0,
        _battery_flows=SimpleNamespace(sample=lambda: calls.append("sample")),
    )

    async def cycle(_now):
        calls.append("cycle")

    async def run():
        ctrl._control_lock = asyncio.Lock()
        ctrl._run_control_cycle = cycle
        await ChargeDischargeController.async_update_charge_discharge(ctrl)

    asyncio.run(run())
    assert calls == ["sample", "cycle"]

    world.tracker.totals["eeg_to_battery"] = 2.5
    asyncio.run(integration._async_save_battery_flows(
        {"controller": SimpleNamespace(_battery_flows=world.tracker)}
    ))
    restored = BatteryFlowTracker(world.hass, world.ctrl)
    asyncio.run(restored.async_load())
    assert restored.totals["eeg_to_battery"] == 2.5
    # Damaged values never reset a running total.
    _Store.saved = {"eeg_to_battery": "unavailable", "battery_to_home": -5}
    asyncio.run(restored.async_load())
    assert restored.totals["eeg_to_battery"] == 2.5


@pytest.mark.parametrize("with_eeg, expected", [(False, 8), (True, 10)])
def test_platform_adds_the_eeg_share_only_with_the_eeg_target(
    world, monkeypatch, with_eeg, expected
):
    from custom_components.omnibattery import sensor as platform
    from custom_components.omnibattery.sensors import balance_sensors

    async def nothing(*_args):
        return None

    monkeypatch.setattr(platform, "_remove_obsolete_solar_entities", lambda *_a: None)
    monkeypatch.setattr(balance_sensors, "async_setup_entry", nothing)
    if with_eeg:
        world.eeg(real_w=0.0, community_w=0.0)
    world.ctrl._battery_flows = world.tracker
    world.ctrl.weekly_full_charge_enabled = False
    world.ctrl.coordinators = []
    world.hass.data = {"omnibattery": {"e": {"coordinators": [], "controller": world.ctrl}}}
    added = []
    asyncio.run(platform.async_setup_entry(
        world.hass, SimpleNamespace(entry_id="e", data={}), added.extend
    ))
    flows = [e for e in added if isinstance(e, (BatteryFlowEnergySensor, BatteryFlowPowerSensor))]
    assert len(flows) == expected
    assert len({e.unique_id for e in added}) == len(added)


def test_sensors(world):
    world.battery.data["ac_power"] = -1000.0
    world.eeg(real_w=1500.0, community_w=1200.0)
    world.tracker.totals["eeg_to_battery"] = 1.23456
    names = json.loads(
        (Path(integration.__file__).parent / "strings.json").read_text()
    )["entity"]["sensor"]
    for flow in BatteryFlows._fields:
        energy = BatteryFlowEnergySensor(world.tracker, flow)
        power = BatteryFlowPowerSensor(world.hass, world.ctrl, flow)
        assert energy.entity_id == f"sensor.omnibattery_{flow}_energy"
        assert energy.unique_id == f"marstek_venus_system_{flow}_energy"
        assert (energy.device_class, energy.state_class) == ("energy", "total_increasing")
        assert (power.device_class, power.state_class) == ("power", "measurement")
        assert energy.translation_key in names and power.translation_key in names
    assert BatteryFlowEnergySensor(world.tracker, "eeg_to_battery").native_value == 1.235
    assert BatteryFlowPowerSensor(world.hass, world.ctrl, "eeg_to_battery").native_value == 700
