"""One driver failing to close must not abort the rest of the unload.

``asyncio.gather`` without ``return_exceptions`` re-raised the first
disconnect error, so the entry's ``hass.data`` was left behind.
"""
from __future__ import annotations

import asyncio
import inspect
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import custom_components.omnibattery as integration
from custom_components.omnibattery.const import DOMAIN


async def _noop(*_args, **_kwargs):
    return None


def _coordinator(name, *, fails=False):
    async def disconnect():
        if fails:
            raise ConnectionError("socket already gone")
        closed.append(name)

    closed = []
    coordinator = SimpleNamespace(
        name=name,
        _is_connected=False,  # skip the shutdown register writes
        disconnect=disconnect,
        set_shutting_down=lambda _flag: None,
        closed=closed,
    )
    return coordinator


def test_unload_completes_when_a_driver_fails_to_close(monkeypatch):
    monkeypatch.setattr(integration.asyncio, "sleep", _noop)
    cancelled = []

    async def _cancel():
        cancelled.append("recorder")

    controller = SimpleNamespace(
        _unloading=False,
        async_stop_background_tasks=_noop,
        _recorder_coordinator=SimpleNamespace(async_cancel=_cancel),
    )
    broken = _coordinator("broken", fails=True)
    healthy = _coordinator("healthy")
    entry = SimpleNamespace(entry_id="entry1")
    other_entry = SimpleNamespace(entry_id="entry2")

    async def unload_platforms(_entry, _platforms):
        return True

    hass = SimpleNamespace(
        data={
            DOMAIN: {
                "entry1": {"coordinators": [broken, healthy], "controller": controller}
            }
        },
        config_entries=SimpleNamespace(
            async_unload_platforms=unload_platforms,
            async_entries=lambda _domain: [entry, other_entry],
        ),
    )

    assert asyncio.run(integration.async_unload_entry(hass, entry)) is True

    assert healthy.closed == ["healthy"]
    assert cancelled == ["recorder"]
    assert "entry1" not in hass.data[DOMAIN]


class _Battery:
    """Records what the shutdown writes to a battery."""

    def __init__(self, name, *, connected=True, data=None, hang=False):
        self.name = self.host = name
        self._is_connected = connected
        self.data = data or {}
        self.backup_offgrid_threshold = 50
        self.capabilities = SimpleNamespace(has_rs485_control=True)
        self.writes = []
        self._hang = hang

    def set_shutting_down(self, _flag):
        self.writes.append("quiet")

    async def standby(self):
        if self._hang:
            await asyncio.Event().wait()
        self.writes.append("standby")

    async def set_rs485_control(self, enable):
        self.writes.append(f"rs485={enable}")


def _stop(coordinators, monkeypatch, timeout=5.0):
    monkeypatch.setattr(integration, "SHUTDOWN_RELEASE_TIMEOUT_S", timeout)
    order = []

    async def stop_tasks():
        order.append("tasks")

    controller = SimpleNamespace(
        _unloading=False, async_stop_background_tasks=stop_tasks, _recorder_coordinator=None
    )
    data = {
        "coordinators": coordinators,
        "controller": controller,
        "unsub_control": lambda: order.append("timer"),
    }
    hass = SimpleNamespace(data={DOMAIN: {"entry1": data}})
    asyncio.run(
        integration._async_stop_on_shutdown(hass, SimpleNamespace(entry_id="entry1"))
    )
    return controller, order


def test_stop_of_home_assistant_releases_the_batteries(monkeypatch):
    battery = _Battery("Venus")
    offline = _Battery("offline", connected=False)
    backup = _Battery("backup", data={"backup_function": 0, "ac_offgrid_power": 300})
    controller, order = _stop([offline, backup, battery], monkeypatch)
    # The control loop is off before the first write, or it would switch on again.
    assert controller._unloading is True
    assert order == ["timer", "tasks"]
    assert battery.writes == ["quiet", "standby", "rs485=False"]
    assert offline.writes == ["quiet"]
    assert backup.writes == ["quiet"], "keeps supplying the backup output"


class _V2(_Battery):
    """Max SOC lives in a register, which ``max_soc`` mirrors."""

    def __init__(self, name, *, register, configured, rs485_off=False, accepts=True, **kw):
        super().__init__(name, **kw)
        self.capabilities.hardware_soc_cutoff = True
        self.max_soc = register
        self.rs485_user_disabled = rs485_off
        self._accepts = accepts
        self._config_entry = SimpleNamespace(
            data={"batteries": [{"name": name, "max_soc": configured}]}
        )

    async def set_charge_cutoff(self, soc):
        self.writes.append(f"cutoff={soc}")
        return self._accepts


def test_release_restores_a_raised_charge_cutoff(monkeypatch):
    """Raised to 100 % for a full charge, it stayed there after the unload."""
    raised = _V2("raised", register=100, configured=90)
    normal = _V2("normal", register=90, configured=90)
    refuses = _V2("refuses", register=100, configured=90, accepts=False)
    handed_back = _V2("handed back", register=100, configured=90, rs485_off=True)
    not_polled_yet = _V2("not polled yet", register=90, configured=90)
    not_polled_yet.charge_cutoff_written = 100
    _stop([raised, normal, refuses, handed_back, not_polled_yet], monkeypatch)
    released = ["quiet", "standby", "cutoff=90", "rs485=False"]
    assert raised.writes == released
    assert normal.writes == ["quiet", "standby", "rs485=False"]
    assert refuses.writes == not_polled_yet.writes == released
    assert "cutoff=90" not in handed_back.writes


def test_stop_of_home_assistant_does_not_wait_forever(monkeypatch, caplog):
    healthy = _Battery("Venus")
    _stop([_Battery("hangs", hang=True), healthy], monkeypatch, timeout=1.0)
    assert healthy.writes == ["quiet", "standby", "rs485=False"], "not held up by the other"
    assert "not every battery confirmed" in caplog.text


def test_stop_without_loaded_entry_does_nothing():
    hass = SimpleNamespace(data={})
    asyncio.run(
        integration._async_stop_on_shutdown(hass, SimpleNamespace(entry_id="entry1"))
    )


def test_setup_listens_for_the_stop_of_home_assistant():
    source = inspect.getsource(integration._async_setup_entry)
    assert "async_listen_once(EVENT_HOMEASSISTANT_STOP, _on_hass_stop)" in source


def _unreachable(*, data=None, link_open=True, stop=True, connect=True):
    """A battery whose last poll failed, right before the unload."""
    battery = _coordinator("lost")
    battery.data = {"battery_power": -985} if data is None else data
    battery.capabilities = SimpleNamespace(has_rs485_control=True)
    battery.standby = stop if callable(stop) else AsyncMock(return_value=stop)
    battery.set_rs485_control = AsyncMock(return_value=True)
    battery.driver = SimpleNamespace(
        connected=link_open, connect=AsyncMock(return_value=connect),
    )
    return battery


def _unload(monkeypatch, battery):
    monkeypatch.setattr(integration.asyncio, "sleep", _noop)
    entry = SimpleNamespace(entry_id="entry1")
    hass = SimpleNamespace(
        data={DOMAIN: {"entry1": {"coordinators": [battery], "controller": None}}},
        config_entries=SimpleNamespace(
            async_unload_platforms=AsyncMock(return_value=True),
            async_entries=lambda _domain: [entry, SimpleNamespace(entry_id="entry2")],
        ),
    )
    assert asyncio.run(integration.async_unload_entry(hass, entry)) is True
    assert battery.closed == ["lost"]


def test_a_failed_last_poll_does_not_skip_the_final_stop(monkeypatch):
    battery = _unreachable()
    _unload(monkeypatch, battery)
    battery.standby.assert_awaited_once()
    battery.driver.connect.assert_not_awaited()
    battery.set_rs485_control.assert_awaited_once_with(False)


def test_a_closed_link_is_opened_once_for_the_final_stop(monkeypatch):
    battery = _unreachable(link_open=False)
    _unload(monkeypatch, battery)
    battery.driver.connect.assert_awaited_once()
    battery.standby.assert_awaited_once()


@pytest.mark.parametrize("answers", [
    {"stop": False}, {"link_open": False, "connect": False},
])
def test_a_stop_nobody_confirmed_is_said_in_the_log(monkeypatch, caplog, answers):
    battery = _unreachable(**answers)
    _unload(monkeypatch, battery)
    assert "lost" in caplog.text and "last power order" in caplog.text
    battery.set_rs485_control.assert_not_awaited()


def test_a_dead_battery_does_not_hold_the_unload(monkeypatch, caplog):
    async def never():
        await asyncio.Event().wait()

    monkeypatch.setattr(integration, "_UNREACHABLE_STOP_TIMEOUT_S", 0.01)
    _unload(monkeypatch, _unreachable(stop=never))
    assert "last power order" in caplog.text


@pytest.mark.parametrize("data", [{}, {"backup_function": 0, "ac_offgrid_power": 300}])
def test_never_read_or_feeding_the_backup_port_gets_no_stop(monkeypatch, data):
    battery = _unreachable(data=data)
    _unload(monkeypatch, battery)
    battery.standby.assert_not_awaited()
