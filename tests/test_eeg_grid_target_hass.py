"""FORK: EEG grid target with a real Home Assistant core (docs/fork/10-eeg-netzvorgabe.md).

Run WITHOUT the suite's default ``-p no:homeassistant`` flag, e.g.::

    .venv-test/Scripts/python -m pytest tests/test_eeg_grid_target_hass.py -o addopts=""
"""
from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.omnibattery.config_flow import OptionsFlowHandler
from custom_components.omnibattery.const import DOMAIN
from custom_components.omnibattery.const.integration_const import (
    CONF_EGT_ENABLED,
    CONF_EGT_EV_POWER_SENSOR,
    CONF_EGT_PHASE_SENSOR,
    CONF_EGT_PV_ONLY_HOLD_MIN,
    EGT_PARAM_DEFAULTS,
)
from custom_components.omnibattery.control.eeg_grid_target_source import (
    EegGridTargetSource,
)

from .test_eeg_grid_target import ENT


def _set_states(hass: HomeAssistant) -> None:
    values = {
        "sensor.supplier": 0, "sensor.community": 300, "sensor.export": 0,
        "sensor.feed_in": -2000, "sensor.pv": 0, "sensor.pv_rest": 0,
        "sensor.soc": 50, "number.soc_max": 100, "number.soc_min": 12,
        "sensor.phase": 500, "sensor.ac": 0, "sensor.ev": 0,
    }
    for entity_id, value in values.items():
        hass.states.async_set(entity_id, str(value))


async def _bundle_over(hass: HomeAssistant) -> None:
    """Let the events arrive and the bundle window pass."""
    await hass.async_block_till_done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=1))
    await hass.async_block_till_done()


async def test_source_tracks_state_changes(hass: HomeAssistant) -> None:
    _set_states(hass)
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_EGT_ENABLED: True, **ENT})
    entry.add_to_hass(hass)
    source = EegGridTargetSource(hass, entry)
    source.async_start()
    try:
        assert source.result.value_w == -1700
        hass.states.async_set("sensor.feed_in", "-1000")
        await _bundle_over(hass)
        assert source.result.value_w == -700
        hass.states.async_set("sensor.soc", "unavailable")
        await _bundle_over(hass)
        assert source.result is None
    finally:
        source.async_stop()
    hass.states.async_set("sensor.feed_in", "-500")
    await _bundle_over(hass)
    assert source.result is None  # no longer subscribed


def _flow(hass: HomeAssistant, entry: MockConfigEntry) -> OptionsFlowHandler:
    flow = OptionsFlowHandler(entry)
    flow.hass = hass
    flow.handler = entry.entry_id
    return flow


async def test_options_step_saves_sources_and_parameters(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data={"consumption_sensor": "sensor.grid"})
    entry.add_to_hass(hass)
    flow = _flow(hass, entry)
    form = await flow.async_step_eeg_grid_target()
    assert form["type"] == FlowResultType.FORM

    user_input = {CONF_EGT_ENABLED: True, **ENT, **EGT_PARAM_DEFAULTS, CONF_EGT_PV_ONLY_HOLD_MIN: 10}
    user_input.pop(CONF_EGT_EV_POWER_SENSOR)
    user_input["egt_manual_surplus_entity"] = "input_number.manual"
    with patch.object(hass.config_entries, "async_reload", return_value=True):
        result = await flow.async_step_eeg_grid_target(user_input)
        await hass.async_block_till_done()
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert entry.data[CONF_EGT_ENABLED] is True
    assert entry.data[CONF_EGT_PHASE_SENSOR] == "sensor.phase"
    assert entry.data[CONF_EGT_PV_ONLY_HOLD_MIN] == 10.0
    assert CONF_EGT_EV_POWER_SENSOR not in entry.data
    assert entry.data["egt_manual_surplus_entity"] == "input_number.manual"
    assert entry.data["consumption_sensor"] == "sensor.grid"


async def test_options_step_rejects_missing_sources(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data={"consumption_sensor": "sensor.grid"})
    entry.add_to_hass(hass)
    flow = _flow(hass, entry)
    user_input = {CONF_EGT_ENABLED: True, **ENT, **EGT_PARAM_DEFAULTS}
    user_input.pop(CONF_EGT_PHASE_SENSOR)
    result = await flow.async_step_eeg_grid_target(user_input)
    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {"base": "egt_sources_missing"}
    # Disabled with missing sources is fine (feature simply off).
    user_input[CONF_EGT_ENABLED] = False
    with patch.object(hass.config_entries, "async_reload", return_value=True):
        result = await flow.async_step_eeg_grid_target(user_input)
        await hass.async_block_till_done()
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert entry.data[CONF_EGT_ENABLED] is False
