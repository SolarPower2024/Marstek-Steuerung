"""FORK: source updates of the EEG grid target that arrive together are
calculated once (docs/fork/10-eeg-netzvorgabe.md); a peak does not wait."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from custom_components.omnibattery import ChargeDischargeController
from custom_components.omnibattery.const.integration_const import EGT_BUNDLE_S
from custom_components.omnibattery.control import eeg_grid_target_source as module
from custom_components.omnibattery.control.eeg_grid_target_source import (
    EegGridTargetSource,
)

from .test_eeg_grid_target import _entry, _hass


class _Timers:
    def __init__(self):
        self.pending = []

    def call_later(self, _hass, delay, action):
        timer = (delay, action)
        self.pending.append(timer)
        return lambda: self.pending.remove(timer)

    def fire(self):
        timers, self.pending = self.pending, []
        for _delay, action in timers:
            action(None)


@pytest.fixture
def timers(monkeypatch):
    fake = _Timers()
    monkeypatch.setattr(module, "async_call_later", fake.call_later, raising=False)
    return fake


def _source():
    hass = _hass()
    hass.loop = object()  # a running Home Assistant
    source = EegGridTargetSource(hass, _entry())
    values = []
    source.recalculate()
    source.add_listener(lambda: values.append(source.result.value_w))
    return source, hass, values


def test_one_telegram_is_calculated_once(timers):
    """Import moves from the community to the supplier: the real grid power is
    unchanged, only the state in between would show 600 W."""
    source, hass, values = _source()
    hass.states.set("sensor.supplier", 300)
    source._on_source(None)
    hass.states.set("sensor.community", 0)
    source._on_source(None)
    assert values == []
    assert [delay for delay, _action in timers.pending] == [EGT_BUNDLE_S]
    timers.fire()
    assert values == [300 - 2000]
    # The next telegram opens a new window.
    source._on_source(None)
    assert len(timers.pending) == 1


def test_peak_is_calculated_at_once(timers):
    source, hass, values = _source()
    source.is_urgent = lambda real_w: real_w >= 5000
    hass.states.set("sensor.supplier", 4000)
    source._on_source(None)
    assert values == [] and len(timers.pending) == 1
    hass.states.set("sensor.supplier", 4800)  # + 300 W from the community
    source._on_source(None)
    assert len(values) == 1
    assert timers.pending == []  # the pending calculation is covered


def test_stop_cancels_the_pending_calculation(timers):
    source, _, values = _source()
    source._on_source(None)
    source.async_stop()
    timers.fire()
    assert values == []


@pytest.mark.parametrize("enabled, active, real_w, urgent", [
    (True, False, 4999, False),
    (True, False, 5000, True),
    (True, True, 1000, True),
    (False, True, 9000, False),
])
def test_urgent_only_for_peak_shaving(enabled, active, real_w, urgent):
    ctrl = SimpleNamespace(
        capacity_protection_enabled=enabled, _capacity_protection_active=active,
        capacity_protection_limit=5000,
    )
    assert ChargeDischargeController._eeg_peak_urgent(ctrl, real_w) is urgent
