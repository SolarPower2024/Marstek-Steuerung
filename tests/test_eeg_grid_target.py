"""FORK: EEG grid target (docs/fork/10-eeg-netzvorgabe.md)."""
from __future__ import annotations

from dataclasses import replace

import pytest
from datetime import timedelta
from types import SimpleNamespace

from homeassistant.util import dt as dt_util

from custom_components.omnibattery.const.integration_const import (
    CONF_EGT_BATTERY_AC_SENSOR,
    CONF_EGT_COMMUNITY_IMPORT_SENSOR,
    CONF_EGT_ENABLED,
    CONF_EGT_EV_POWER_SENSOR,
    CONF_EGT_MANUAL_SURPLUS_ENTITY,
    CONF_EGT_EXPORT_SENSOR,
    CONF_EGT_FEED_IN_SENSOR,
    CONF_EGT_PHASE_LIMIT_ENABLED,
    CONF_EGT_PHASE_SENSOR,
    CONF_EGT_PV_ONLY_HOLD_MIN,
    CONF_EGT_PV_POWER_SENSOR,
    CONF_EGT_PV_REMAINING_SENSOR,
    CONF_EGT_SOC_MAX_ENTITY,
    CONF_EGT_SOC_MIN_ENTITY,
    CONF_EGT_SOC_SENSOR,
    CONF_EGT_SOURCE_MAX_AGE_S,
    CONF_EGT_SUPPLIER_IMPORT_SENSOR,
)
from custom_components.omnibattery.control import eeg_grid_target as egt
from custom_components.omnibattery.control.eeg_grid_target_source import (
    EegGridTargetSource,
    egt_configured,
    egt_missing_keys,
    params_from_data,
)
from custom_components.omnibattery.sensors.aggregate_sensors import EegGridTargetSensor

P = egt.EegGridTargetParams()


def _inp(**kw) -> egt.EegGridTargetInput:
    base = dict(
        supplier_import_w=0.0,
        export_w=0.0,
        community_import_w=0.0,
        community_feed_in_w=0.0,
        pv_w=0.0,
        pv_remaining_kwh=0.0,
        soc=50.0,
        soc_max=100.0,
        soc_min=12.0,
        phase_w=0.0,
        battery_ac_w=0.0,
        battery_ac_age_s=1.0,
    )
    base.update(kw)
    return egt.EegGridTargetInput(**base)


# --- pure calculation -------------------------------------------------------


def test_surplus_above_load_charges_the_rest_not_discharges():
    """Caps limit the charge power; they never force a discharge."""
    r = egt.compute(_inp(
        community_import_w=3254, community_feed_in_w=-4438,
        battery_ac_w=858, phase_w=576,
    ))
    assert r.load_w == pytest.approx(4112)
    assert r.phase_cap_w == pytest.approx(3166)
    assert r.target_w == pytest.approx(4438)
    assert r.value_w == -1184
    assert r.set_charge_w == pytest.approx(326)
    assert r.direction == egt.DIRECTION_CHARGE
    assert r.reason == egt.REASON_SURPLUS_IS_LIMIT


def test_no_surplus_discharges_for_house_load():
    r = egt.compute(_inp(supplier_import_w=500))
    assert r.value_w == 500
    assert r.direction == egt.DIRECTION_DISCHARGE
    assert r.reason == egt.REASON_NO_SURPLUS


def test_phase_cap_binds():
    r = egt.compute(_inp(community_import_w=300, community_feed_in_w=-5000, phase_w=3600))
    assert r.phase_cap_w == pytest.approx(1000)
    assert r.set_charge_w == pytest.approx(1000)
    assert r.value_w == 300 - 1300
    assert r.reason == egt.REASON_CAP_PHASE
    assert r.binding_cap == egt.CAP_PHASE


def test_unreadable_phase_blocks_charging():
    r = egt.compute(_inp(community_import_w=500, community_feed_in_w=-3000, phase_w=None))
    assert r.phase_cap_w == 0
    assert r.set_charge_w == pytest.approx(0)
    assert r.value_w == 0
    assert r.reason == egt.REASON_PHASE_UNKNOWN
    assert egt.WARN_PHASE_UNREADABLE in r.warnings


def test_pv_only_neutralises_community_surplus():
    r = egt.compute(_inp(
        community_import_w=300, community_feed_in_w=-3000,
        pv_w=600, pv_remaining_kwh=10, soc=50,
    ))
    assert r.pv_only is True
    assert r.community_cap_w == 0
    assert r.direction == egt.DIRECTION_IDLE
    assert r.value_w == 0
    assert r.reason == egt.REASON_CAP_COMMUNITY


def test_own_export_is_charged_even_in_pv_only():
    r = egt.compute(_inp(export_w=200, pv_w=600, pv_remaining_kwh=10, soc=50))
    assert r.pv_only is True
    assert r.load_w == pytest.approx(-200)
    assert r.community_cap_w == pytest.approx(200)
    assert r.set_charge_w == pytest.approx(200)
    assert r.value_w == -200
    assert r.reason == egt.REASON_OWN_EXPORT


def test_charging_ev_overrides_hold_time():
    r = egt.compute(_inp(
        community_feed_in_w=-3000, pv_w=600, pv_remaining_kwh=10, ev_w=5000,
        pv_only_prev=True, pv_only_age_s=10,
    ))
    assert r.ev_charging is True
    assert r.pv_only is False
    assert r.pv_only_held is False


def test_ev_standby_below_threshold_is_ignored():
    r = egt.compute(_inp(pv_w=600, pv_remaining_kwh=10, ev_w=50))
    assert r.ev_charging is False
    assert r.pv_only is True


def test_hold_time_keeps_previous_branch():
    r = egt.compute(_inp(pv_w=600, pv_remaining_kwh=0, pv_only_prev=True, pv_only_age_s=60))
    assert r.pv_only is True
    assert r.pv_only_held is True
    assert r.hold_remaining_s == pytest.approx(1140)
    expired = egt.compute(_inp(pv_w=600, pv_remaining_kwh=0, pv_only_prev=True, pv_only_age_s=1300))
    assert expired.pv_only is False


def test_forecast_schmitt_trigger_band():
    # need = 5.12 * 50 / 100 = 2.56 kWh; supply = rest * 0.7 * 0.9
    just_above = 2.56 / 0.63 + 0.1  # raw ok, but within the band
    off_before = egt.compute(_inp(pv_remaining_kwh=just_above, forecast_ok_prev=False))
    assert off_before.forecast_raw_ok is True
    assert off_before.forecast_ok is False
    on_before = egt.compute(_inp(pv_remaining_kwh=2.56 / 0.63 - 0.1, forecast_ok_prev=True))
    assert on_before.forecast_raw_ok is False
    assert on_before.forecast_ok is True
    no_prev = egt.compute(_inp(pv_remaining_kwh=just_above))
    assert no_prev.forecast_ok is True


def test_switch_phase_limit_off_uses_charge_wish():
    r = egt.compute(
        _inp(community_import_w=300, community_feed_in_w=-5000, phase_w=4500),
        P, egt.EegGridTargetSwitches(phase_limit=False),
    )
    assert r.phase_cap_w is None
    assert r.allowed_w == pytest.approx(4700)
    assert r.value_w == 300 - 5000
    assert egt.WARN_PHASE_LIMIT_OFF in r.warnings


def test_switch_pv_forecast_off():
    r = egt.compute(
        _inp(community_feed_in_w=-3000, pv_w=600, pv_remaining_kwh=10),
        P, egt.EegGridTargetSwitches(pv_forecast=False),
    )
    assert r.forecast_ok is True
    assert r.pv_only is False
    assert egt.WARN_FORECAST_OFF in r.warnings


def test_stale_ac_value_is_not_compensated():
    r = egt.compute(_inp(supplier_import_w=1000, battery_ac_w=-800, battery_ac_age_s=200, phase_w=1500))
    assert r.ac_fresh is False
    assert r.load_w == pytest.approx(1000)
    assert r.phase_without_battery_w == pytest.approx(1500)
    assert egt.WARN_AC_STALE in r.warnings


def test_rounding_is_bankers_rounding():
    assert egt.compute(_inp(supplier_import_w=0.5)).value_w == 0
    assert egt.compute(_inp(supplier_import_w=1.5)).value_w == 2


def test_attributes_are_json_safe():
    import json
    r = egt.compute(_inp(phase_w=None, battery_ac_w=None, battery_ac_age_s=None))
    json.dumps(r.as_attributes())


def test_params_from_data_converts_minutes_and_defaults():
    p = params_from_data({CONF_EGT_PV_ONLY_HOLD_MIN: 5, "egt_phase_limit_w": "bad"})
    assert p.pv_only_hold_s == 300
    assert p.phase_limit_w == 4600.0
    assert params_from_data({}) == replace(P)


# --- runtime source --------------------------------------------------------

ENT = {
    CONF_EGT_SUPPLIER_IMPORT_SENSOR: "sensor.supplier",
    CONF_EGT_COMMUNITY_IMPORT_SENSOR: "sensor.community",
    CONF_EGT_EXPORT_SENSOR: "sensor.export",
    CONF_EGT_FEED_IN_SENSOR: "sensor.feed_in",
    CONF_EGT_PV_POWER_SENSOR: "sensor.pv",
    CONF_EGT_PV_REMAINING_SENSOR: "sensor.pv_rest",
    CONF_EGT_SOC_SENSOR: "sensor.soc",
    CONF_EGT_SOC_MAX_ENTITY: "number.soc_max",
    CONF_EGT_SOC_MIN_ENTITY: "number.soc_min",
    CONF_EGT_PHASE_SENSOR: "sensor.phase",
    CONF_EGT_BATTERY_AC_SENSOR: "sensor.ac",
    CONF_EGT_EV_POWER_SENSOR: "sensor.ev",
}


class _States:
    def __init__(self):
        self._s = {}

    def set(self, entity_id, value):
        now = dt_util.utcnow()
        self._s[entity_id] = SimpleNamespace(
            state=str(value), last_updated=now, last_reported=now
        )

    def get(self, entity_id):
        return self._s.get(entity_id)


def _hass(**override):
    values = {
        "sensor.supplier": 0, "sensor.community": 300, "sensor.export": 0,
        "sensor.feed_in": -2000, "sensor.pv": 0, "sensor.pv_rest": 0,
        "sensor.soc": 50, "number.soc_max": 100, "number.soc_min": 12,
        "sensor.phase": 500, "sensor.ac": 0, "sensor.ev": 0,
    }
    values.update(override)
    states = _States()
    for entity_id, value in values.items():
        states.set(entity_id, value)
    return SimpleNamespace(states=states)


def _entry(data=None):
    return SimpleNamespace(data=dict(data if data is not None else {CONF_EGT_ENABLED: True, **ENT}))


def test_configured_requires_switch_and_all_sources():
    assert egt_configured({CONF_EGT_ENABLED: True, **ENT})
    assert not egt_configured(ENT)
    partial = {CONF_EGT_ENABLED: True, **ENT}
    partial.pop(CONF_EGT_PHASE_SENSOR)
    assert not egt_configured(partial)
    assert egt_missing_keys(partial) == [CONF_EGT_PHASE_SENSOR]
    without_optional = {CONF_EGT_ENABLED: True, **ENT}
    without_optional.pop(CONF_EGT_EV_POWER_SENSOR)
    without_optional.pop(CONF_EGT_EXPORT_SENSOR)
    assert egt_configured(without_optional)


def test_source_follows_entities_and_notifies():
    hass = _hass()
    source = EegGridTargetSource(hass, _entry())
    calls = []
    source.add_listener(lambda: calls.append(1))
    source.recalculate()
    assert source.result.value_w == 300 - 2000
    hass.states.set("sensor.feed_in", -1000)
    source._on_source(None)
    assert source.result.value_w == 300 - 1000
    assert len(calls) == 2
    # A required source going away -> no value (sensor unavailable).
    hass.states.set("sensor.soc", "unavailable")
    source.recalculate()
    assert source.result is None
    sensor = EegGridTargetSensor(source)
    assert sensor.available is False
    assert sensor.native_value is None
    hass.states.set("sensor.soc", 50)
    source.recalculate()
    assert sensor.available is True
    assert sensor.native_value == -700
    assert sensor.extra_state_attributes["reason"] == egt.REASON_SURPLUS_IS_LIMIT


def test_source_subscribes_to_all_configured_entities():
    source = EegGridTargetSource(_hass(), _entry())
    assert sorted(source.source_entities()) == sorted(ENT.values())


def test_source_reads_switches_from_entry():
    hass = _hass(**{"sensor.phase": 4500, "sensor.feed_in": -5000})
    entry = _entry()
    source = EegGridTargetSource(hass, entry)
    source.recalculate()
    assert source.result.reason == egt.REASON_CAP_PHASE
    entry.data[CONF_EGT_PHASE_LIMIT_ENABLED] = False
    source.recalculate()
    assert source.result.phase_cap_w is None
    assert source.result.switches == {"phase_limit": False, "pv_forecast": True}


def test_hold_timestamp_moves_only_on_change():
    hass = _hass(**{"sensor.pv": 600, "sensor.pv_rest": 10})
    source = EegGridTargetSource(hass, _entry())
    source.recalculate()
    assert source.result.pv_only is True
    since = source._pv_only_since
    source.recalculate()
    assert source._pv_only_since == since
    # Forecast drops: the hold time keeps the branch for now.
    hass.states.set("sensor.pv_rest", 0)
    source.recalculate()
    assert source.result.pv_only is True
    assert source.result.pv_only_held is True
    assert source._pv_only_since == since


def test_stale_ac_entity_by_timestamp():
    hass = _hass()
    old = dt_util.utcnow() - timedelta(seconds=500)
    hass.states._s["sensor.ac"] = SimpleNamespace(state="-800", last_updated=old, last_reported=old)
    source = EegGridTargetSource(hass, _entry())
    source.recalculate()
    assert source.result.ac_fresh is False


def _age(hass, entity_id, seconds):
    state = hass.states._s[entity_id]
    state.last_updated = state.last_reported = dt_util.utcnow() - timedelta(seconds=seconds)


@pytest.mark.parametrize("manual, counted", [(-2000, 2000), (-1500, 0), (0, 0), ("unavailable", 0)])
def test_surplus_entered_by_hand_is_not_frozen(manual, counted):
    """Only the value the surplus sensor really passes on is exempt."""
    hass = _hass(**{"input_number.manual": manual})
    data = {CONF_EGT_ENABLED: True, **ENT, CONF_EGT_MANUAL_SURPLUS_ENTITY: "input_number.manual"}
    source = EegGridTargetSource(hass, _entry(data))
    assert "input_number.manual" in source.source_entities()
    _age(hass, "sensor.feed_in", 200000)
    _age(hass, "input_number.manual", 200000)
    source.recalculate()
    assert source.result.surplus_w == counted
    assert (egt.WARN_SURPLUS_STALE in source.result.warnings) is (counted == 0)


def test_frozen_surplus_does_not_charge():
    hass = _hass()
    source = EegGridTargetSource(hass, _entry())
    _age(hass, "sensor.feed_in", 290)
    source.recalculate()
    assert source.result.surplus_w == 2000
    _age(hass, "sensor.feed_in", 310)
    source.recalculate()
    assert source.result.surplus_w == 0
    assert source.result.value_w == source.result.real_w == 300
    assert egt.WARN_SURPLUS_STALE in source.result.warnings
    # A fresh value counts again at once.
    hass.states.set("sensor.feed_in", -1500)
    source.recalculate()
    assert source.result.surplus_w == 1500


@pytest.mark.parametrize("entity_id", ["sensor.supplier", "sensor.export"])
def test_frozen_grid_value_gives_no_target(entity_id):
    hass = _hass(**{entity_id: 400})
    source = EegGridTargetSource(hass, _entry())
    _age(hass, entity_id, 310)
    source.recalculate()
    assert source.result is None


def test_rarely_written_community_import_keeps_the_target():
    hass = _hass(**{"sensor.supplier": 200})
    source = EegGridTargetSource(hass, _entry())
    _age(hass, "sensor.community", 1800)
    source.recalculate()
    assert source.result.real_w == 500


def test_frozen_phase_blocks_charging():
    hass = _hass()
    source = EegGridTargetSource(hass, _entry())
    _age(hass, "sensor.phase", 310)
    source.recalculate()
    assert source.result.phase_cap_w == 0
    assert egt.WARN_PHASE_UNREADABLE in source.result.warnings


def test_old_zero_is_not_frozen():
    """Template sensors do not write an unchanged 0 again, for days if need be."""
    hass = _hass(**{"sensor.community": 0, "sensor.feed_in": 0, "sensor.supplier": 450})
    source = EegGridTargetSource(hass, _entry())
    for entity_id in ("sensor.community", "sensor.export", "sensor.feed_in"):
        _age(hass, entity_id, 200000)
    source.recalculate()
    assert source.result.value_w == 450
    assert egt.WARN_SURPLUS_STALE not in source.result.warnings


METER = ("sensor.supplier", "sensor.export", "sensor.community")
OTHERS = ("sensor.phase", "sensor.pv", "sensor.ac", "sensor.ev")


def _zero_meter(**override):
    hass = _hass(**{"sensor.community": 0, "sensor.feed_in": 0, **override})
    for entity_id in METER:
        _age(hass, entity_id, 310)
    return hass


def test_meter_frozen_at_zero_gives_no_target():
    hass = _zero_meter()
    source = EegGridTargetSource(hass, _entry())
    source.recalculate()
    assert source.result is None
    # The first sign of life brings the value back.
    hass.states.set("sensor.supplier", 300)
    source.recalculate()
    assert source.result.value_w == 300


@pytest.mark.parametrize("fresh", METER)
def test_one_fresh_meter_value_is_enough(fresh):
    """Also the moment the community import drops to 0: the others follow."""
    hass = _zero_meter()
    hass.states.set(fresh, 0)
    source = EegGridTargetSource(hass, _entry())
    source.recalculate()
    assert source.result.real_w == 0


def test_old_zeros_are_normal_while_the_community_covers_the_house():
    hass = _zero_meter(**{"sensor.community": 471})
    _age(hass, "sensor.community", 20000)
    source = EegGridTargetSource(hass, _entry())
    source.recalculate()
    assert source.result.real_w == 471


def test_old_zeros_prove_nothing_without_a_fresh_source():
    hass = _zero_meter()
    for entity_id in OTHERS:
        _age(hass, entity_id, 310)
    source = EegGridTargetSource(hass, _entry())
    source.recalculate()
    assert source.result is not None


def test_old_zeros_without_export_sensor_may_be_feed_in():
    data = {CONF_EGT_ENABLED: True, **ENT}
    data.pop(CONF_EGT_EXPORT_SENSOR)
    source = EegGridTargetSource(_zero_meter(), _entry(data))
    source.recalculate()
    assert source.result is not None


def test_max_age_is_configurable():
    hass = _hass()
    source = EegGridTargetSource(
        hass, _entry({CONF_EGT_ENABLED: True, **ENT, CONF_EGT_SOURCE_MAX_AGE_S: 900})
    )
    _age(hass, "sensor.feed_in", 800)
    source.recalculate()
    assert source.result.surplus_w == 2000


def test_optional_sources_default_to_zero():
    data = {CONF_EGT_ENABLED: True, **ENT}
    data.pop(CONF_EGT_EXPORT_SENSOR)
    data.pop(CONF_EGT_EV_POWER_SENSOR)
    source = EegGridTargetSource(_hass(), _entry(data))
    source.recalculate()
    assert source.result is not None
    assert source.result.ev_charging is False


def test_translations_cover_options_step():
    import json
    from pathlib import Path
    from custom_components.omnibattery.const.integration_const import (
        EGT_ENTITY_KEYS, EGT_PARAM_DEFAULTS,
    )
    pkg = Path(__file__).resolve().parents[1] / "custom_components" / "omnibattery"
    for name in ("strings.json", "translations/en.json", "translations/de.json"):
        d = json.loads((pkg / name).read_text(encoding="utf-8"))
        fields = d["options"]["step"]["eeg_grid_target"]["data"]
        for key in [CONF_EGT_ENABLED, *EGT_ENTITY_KEYS, *EGT_PARAM_DEFAULTS]:
            assert key in fields, (name, key)
        assert "eeg_grid_target" in d["options"]["step"]["init"]["menu_options"]
        assert "egt_sources_missing" in d["options"]["error"]
