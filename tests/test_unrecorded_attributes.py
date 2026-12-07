"""#990: fast-changing attributes stay out of the Recorder."""
from __future__ import annotations

import pytest

from custom_components.omnibattery.select import ChargePrioritySelect
from custom_components.omnibattery.sensor import (
    DischargeWindowSensor,
    IntegrationStatusSensor,
    ThreePhaseProtectionSensor,
)
from custom_components.omnibattery.sensors.aggregate_sensors import (
    MarstekVenusAggregateSensor,
    PdControlQualitySensor,
)
from custom_components.omnibattery.sensors.balance_sensors import CellDeltaSensor
from custom_components.omnibattery.switch import PrimaryFeedforwardSwitch

# The Recorder keeps these even under MATCH_ALL; naming one would drop it.
_KEPT_BY_RECORDER = {"device_class", "state_class", "unit_of_measurement", "friendly_name"}


@pytest.mark.parametrize(
    ("cls", "expected"),
    [
        (IntegrationStatusSensor, {"previous_power_w", "setpoint_overrides"}),
        (ThreePhaseProtectionSensor, {"phases"}),
        (DischargeWindowSensor, {"*"}),
        (MarstekVenusAggregateSensor, {"raw_balance_w"}),
        (PdControlQualitySensor, {"rms_error_w", "metric_age_s"}),
        (CellDeltaSensor, {"history", "packs_mV"}),
        (ChargePrioritySelect, {"order"}),
        (PrimaryFeedforwardSwitch, {"feedforward_w"}),
    ],
)
def test_fast_changing_attributes_are_not_recorded(cls, expected):
    unrecorded = cls._unrecorded_attributes

    assert expected <= unrecorded
    assert not unrecorded & _KEPT_BY_RECORDER


def test_daily_reset_date_is_still_recorded():
    assert "reset_date" not in MarstekVenusAggregateSensor._unrecorded_attributes


def test_status_keeps_the_fields_field_analyses_read():
    # FORK: the capacity protection block and the state history stay recorded.
    unrecorded = IntegrationStatusSensor._unrecorded_attributes
    assert "*" not in unrecorded
    assert "capacity_protection" not in unrecorded
