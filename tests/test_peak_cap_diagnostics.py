"""FORK: peak limit diagnostics ported from upstream #506 (requested/delivered, 30 s warning)."""
from __future__ import annotations

import logging
from types import SimpleNamespace

import custom_components.omnibattery as omni
from custom_components.omnibattery import ChargeDischargeController

update = ChargeDischargeController._update_peak_cap_diagnostics


def _ctrl():
    return SimpleNamespace(_capacity_protection_status={}, deadband=40)


def test_requested_and_delivered(monkeypatch):
    c = _ctrl()
    update(c, 7400.0, 6900.0, -450.0)
    assert c._capacity_protection_status == {"cap_requested_w": 500, "cap_delivered_w": 450}


def test_below_limit_requests_nothing_and_charge_delivers_nothing():
    c = _ctrl()
    update(c, 3000.0, 6900.0, 800.0)
    assert c._capacity_protection_status == {"cap_requested_w": 0, "cap_delivered_w": 0}


def test_warns_once_after_30_s_shortfall(monkeypatch, caplog):
    clock = [1000.0]
    monkeypatch.setattr(omni.time, "monotonic", lambda: clock[0])
    c = _ctrl()
    caplog.set_level(logging.WARNING)
    update(c, 8000.0, 6900.0, -300.0)  # shortfall 800 W starts the episode
    clock[0] += 29
    update(c, 8000.0, 6900.0, -300.0)
    assert "could not keep" not in caplog.text
    clock[0] += 2
    update(c, 8000.0, 6900.0, -300.0)
    clock[0] += 5
    update(c, 8000.0, 6900.0, -300.0)
    assert caplog.text.count("could not keep") == 1


def test_episode_ends_when_battery_covers(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(omni.time, "monotonic", lambda: clock[0])
    c = _ctrl()
    update(c, 8000.0, 6900.0, -300.0)
    assert c._cap_shortfall_since == 0.0
    update(c, 8000.0, 6900.0, -1200.0)
    assert c._cap_shortfall_since is None and c._cap_shortfall_warned is False


def test_small_shortfall_inside_deadband_does_not_start_an_episode():
    c = _ctrl()
    update(c, 7000.0, 6900.0, -20.0)  # 80 W short, below max(100, deadband)
    assert getattr(c, "_cap_shortfall_since", None) is None
