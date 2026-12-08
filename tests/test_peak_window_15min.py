"""FORK 2.0: 15-minute window for the peak limit (ported from upstream #506 step 4)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from custom_components.omnibattery.const import (
    CONF_PEAK_WINDOW_15MIN_ENABLED,
    FORK_FLAG_DEFAULTS,
)
from custom_components.omnibattery.control.grid_view import GridView, window_cap_w

T0 = datetime(2026, 12, 7, 12, 0, 0, tzinfo=timezone.utc)
METER = "sensor.grid"


class _States(dict):
    def set(self, value, at):
        self[METER] = SimpleNamespace(state=str(value), attributes={}, last_reported=at,
                                      last_updated=at)


def _view():
    v = GridView()
    v.configure(physical_entity=METER, physical_inverted=False, limit_entity=None,
                limit_margin_pct=0)
    return v


def _feed(view, states, start, seconds, watts, step=2):
    t = start
    for _ in range(int(seconds / step)):
        states.set(watts, t)
        view.read_physical(states, t)
        t += timedelta(seconds=step)
    return t


def test_window_cap_formula():
    # Half the quarter at the limit: the rest may draw the limit again.
    assert window_cap_w(6000, T0, T0 + timedelta(seconds=450), 0.75) == 6000
    # Nothing drawn yet after 5 min: 1.5x for the remaining 10 min.
    assert round(window_cap_w(6000, T0, T0 + timedelta(seconds=300), 0.0)) == 9000
    # Budget spent: 0.
    assert window_cap_w(6000, T0, T0 + timedelta(seconds=600), 2.0) == 0.0
    # Guard bands never exceed the limit.
    assert window_cap_w(6000, T0, T0 + timedelta(seconds=10), 0.0) == 6000
    assert window_cap_w(6000, T0, T0 + timedelta(seconds=880), 0.0) == 6000


def test_first_quarter_after_start_is_untrusted():
    v, s = _view(), _States()
    t = _feed(v, s, T0 + timedelta(minutes=5), 120, 1000)
    assert v.window_limit(6000, t) == 6000
    assert v.window_status()["window_valid"] is False


def test_trusted_quarter_lets_a_short_spike_through():
    v, s = _view(), _States()
    t = _feed(v, s, T0 - timedelta(seconds=60), 60, 500)  # live across the boundary
    t = _feed(v, s, t, 300, 1000)  # 5 min at 1 kW
    limit = v.window_limit(6000, t)
    assert v.window_status()["window_valid"] is True
    assert limit > 8000  # a spike above 6 kW passes, the quarter has budget
    assert v.window_status()["window_cap_w"] == round(limit)


def test_spent_budget_lowers_the_limit():
    v, s = _view(), _States()
    t = _feed(v, s, T0 - timedelta(seconds=60), 60, 500)
    t = _feed(v, s, t, 600, 9000)  # 10 min at 9 kW = 1.5 kWh = whole budget at 6 kW
    assert v.window_limit(6000, t) < 100


def test_meter_gap_makes_the_quarter_untrusted():
    v, s = _view(), _States()
    t = _feed(v, s, T0 - timedelta(seconds=60), 60, 500)
    t = _feed(v, s, t, 120, 1000)
    s[METER] = SimpleNamespace(state="unavailable", attributes={}, last_reported=t,
                               last_updated=t)
    v.read_physical(s, t)
    assert v.window_limit(6000, t) == 6000
    t = _feed(v, s, t + timedelta(seconds=2), 60, 1000)
    assert v.window_limit(6000, t) == 6000  # stays untrusted until the next quarter


def test_long_interval_between_reads_breaks_trust():
    v, s = _view(), _States()
    t = _feed(v, s, T0 - timedelta(seconds=60), 60, 500)
    t = _feed(v, s, t, 60, 1000)
    t += timedelta(seconds=45)
    _feed(v, s, t, 4, 1000)
    assert v.window_status()["window_valid"] is False


def test_export_counts_as_zero_import():
    v, s = _view(), _States()
    t = _feed(v, s, T0 - timedelta(seconds=60), 60, -500)
    t = _feed(v, s, t, 300, -2000)
    v.window_limit(6000, t)
    assert v.window_status()["window_import_kwh"] == 0.0


def test_flag_is_off_by_default():
    assert FORK_FLAG_DEFAULTS[CONF_PEAK_WINDOW_15MIN_ENABLED] is False


def test_controller_uses_the_window_only_with_the_flag():
    from custom_components.omnibattery import ChargeDischargeController

    v, s = _view(), _States()
    t = _feed(v, s, T0 - timedelta(seconds=60), 60, 500)
    t = _feed(v, s, t, 300, 1000)
    ctrl = SimpleNamespace(_grid_view=v, hass=SimpleNamespace(states=s),
                           capacity_protection_limit=6000)
    import custom_components.omnibattery as omni

    orig = omni.dt_util.utcnow
    omni.dt_util.utcnow = lambda: t
    try:
        assert ChargeDischargeController._effective_peak_limit(ctrl) == 6000
        setattr(ctrl, CONF_PEAK_WINDOW_15MIN_ENABLED, True)
        assert ChargeDischargeController._effective_peak_limit(ctrl) > 8000
    finally:
        omni.dt_util.utcnow = orig


def test_status_carries_budget_limit_and_quarter_start_for_the_panel():
    v, s = _view(), _States()
    t = _feed(v, s, T0 - timedelta(seconds=60), 60, 500)
    t = _feed(v, s, t, 300, 1000)
    v.window_limit(6000, t)
    st = v.window_status()
    assert st["window_limit_w"] == 6000
    assert st["window_quarter_start"] == T0.isoformat()
    v.configure(physical_entity=None, physical_inverted=False, limit_entity=None,
                limit_margin_pct=0)
    st = v.window_status()
    assert st["window_limit_w"] is None and st["window_quarter_start"] is None
