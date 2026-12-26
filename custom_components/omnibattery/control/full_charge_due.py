"""FORK: full-charge obligation ("Vollladungs-Pflicht").

When the battery has not been full for longer than a configurable number of
days, discharge is limited to peak shaving until it is full again. Charging
from solar surplus is not touched, so the battery fills over one or several
days; there is no grid charging and no deadline.

While due, surplus may charge up to 100 % even if the configured max SOC is
lower, and neither the 3.60 V top-cell hold nor the charge hysteresis ends the
charge early - exactly as during the weekly full charge (``charge_unlocked``).
The configured max SOC itself is never changed. On a battery with a hardware
cutoff register (v2) the register is raised to 100 % for that time and set
back to the configured value afterwards (``async_sync_charge_cutoff``).

The block reuses the "peaks only" path of capacity protection: while a full
charge is due, the *effective* SOC threshold of capacity protection is raised
to 100 %. The configured threshold (number entity, possibly written by an
external automation) is never changed, so nothing outside can reset the block
by writing that entity.

"Full" means what the weekly full charge already uses: SOC 100 % or a
confirmed BMS cutoff while a charge is commanded (``is_battery_full``), for
every battery that can take part in charging (``_fleet_full``).

The time of the last full charge is tracked whenever the controller runs,
also while the feature is off, and persisted across restarts.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from ..const import DOMAIN
from ..const.integration_const import DEFAULT_FULL_CHARGE_DUE_INTERVAL_DAYS

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

# SOC threshold of capacity protection while a full charge is due.
FULL_CHARGE_DUE_SOC_THRESHOLD = 100
# While the battery stays full, refresh the stored timestamp at most this often.
_REFRESH_WHILE_FULL = timedelta(minutes=10)
# Coalesce writes to storage.
_SAVE_DELAY_S = 10
# Write the same hardware cutoff again only after this long: the register is
# polled every few seconds, and a refused write must not be repeated each cycle.
_CUTOFF_RETRY_S = 120.0
# A register that still has not taken the value after this many writes is only
# tried again at the slow interval.
_CUTOFF_FAST_TRIES = 5
_CUTOFF_RETRY_SLOW_S = 1800.0
# A battery that cannot take part in charging keeps the obligation up only for
# this long, so a short communication dropout never counts as "the rest is full".
NOT_PARTICIPATING_S = 600.0
_FULL_SOC = 100

STATE_DISABLED = "disabled"
STATE_NORMAL = "normal"
STATE_DUE = "due"
STATE_DUE_INACTIVE = "due_inactive"  # due, but capacity protection is off
STATES = [STATE_DISABLED, STATE_NORMAL, STATE_DUE, STATE_DUE_INACTIVE]


def _parse(value: Any) -> datetime | None:
    """Return an aware UTC datetime from a stored ISO string, else None."""
    if not isinstance(value, str):
        return None
    parsed = dt_util.parse_datetime(value)
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt_util.UTC)
    return dt_util.as_utc(parsed)


class FullChargeDueManager:
    """Tracks the last full charge and decides whether a full charge is due."""

    def __init__(
        self,
        hass: HomeAssistant | None,
        config_entry: ConfigEntry | None,
        controller: Any,
        *,
        store: Any = None,
    ) -> None:
        self._controller = controller
        if store is None and hass is not None and config_entry is not None:
            store = Store(hass, 1, f"{DOMAIN}.{config_entry.entry_id}.full_charge_due")
        self._store = store
        self.last_full: datetime | None = None
        self._due_since: datetime | None = None
        self._was_due = False
        self._was_full = False
        self._weekly_was_complete: bool | None = None
        # Batteries whose hardware cutoff this manager raised, and the last
        # write per battery as (target %, monotonic time).
        self._cutoff_raised: set[str] = set()
        self._cutoff_written: dict[str, tuple[int, float]] = {}
        # Writes of the current target that the register has not taken yet.
        self._cutoff_tries: dict[str, int] = {}
        # Since when (monotonic) a battery cannot take part in charging.
        self._out_since: dict[str, float] = {}

    # ------------------------------------------------------------------ config
    @property
    def enabled(self) -> bool:
        """Return True when the feature switch is on."""
        return bool(getattr(self._controller, "full_charge_due_enabled", False))

    @property
    def interval(self) -> timedelta:
        """Return the allowed time without a full charge."""
        raw = getattr(
            self._controller,
            "full_charge_due_interval_days",
            DEFAULT_FULL_CHARGE_DUE_INTERVAL_DAYS,
        )
        try:
            days = float(raw)
        except (TypeError, ValueError):
            days = float(DEFAULT_FULL_CHARGE_DUE_INTERVAL_DAYS)
        if days <= 0:
            days = float(DEFAULT_FULL_CHARGE_DUE_INTERVAL_DAYS)
        return timedelta(days=days)

    # ------------------------------------------------------------- persistence
    async def load_state(self) -> None:
        """Restore the last full-charge time from storage."""
        if self._store is None:
            return
        try:
            data = await self._store.async_load()
        except Exception as err:  # noqa: BLE001 - a broken store must not stop setup
            _LOGGER.error("Full charge due: failed to load state: %s", err)
            return
        if not isinstance(data, dict):
            return
        self.last_full = _parse(data.get("last_full"))
        self._due_since = _parse(data.get("due_since"))
        self._was_due = self._due_since is not None
        _LOGGER.debug(
            "Full charge due: restored last_full=%s due_since=%s",
            self.last_full,
            self._due_since,
        )

    def _data(self) -> dict:
        return {
            "last_full": self.last_full.isoformat() if self.last_full else None,
            "due_since": self._due_since.isoformat() if self._due_since else None,
        }

    def _schedule_save(self) -> None:
        if self._store is None:
            return
        delay_save = getattr(self._store, "async_delay_save", None)
        if callable(delay_save):
            delay_save(self._data, _SAVE_DELAY_S)

    async def async_flush_state(self) -> None:
        """Persist the current state immediately (config-entry unload)."""
        if self._store is None:
            return
        try:
            await self._store.async_save(self._data())
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("Full charge due: failed to save state: %s", err)

    # ---------------------------------------------------------------- decision
    def _fleet_full(self) -> bool:
        """Return True when every battery that can charge counts as full.

        A battery that cannot take part (see ``_can_charge``) is left out once
        that has lasted ``NOT_PARTICIPATING_S``; until then it keeps its last
        state, so a dropout never completes the obligation. Without a single
        battery that can charge nothing is full.
        """
        ctrl = self._controller
        manager = getattr(ctrl, "_weekly_charge_mgr", None)
        is_full = getattr(manager, "is_battery_full", None)
        if not callable(is_full):
            return False
        now = time.monotonic()
        counted = []
        any_charging = False
        for c in getattr(ctrl, "coordinators", []):
            if getattr(c, "battery_manual_mode_enabled", False):
                continue
            name = getattr(c, "name", None)
            if self._can_charge(c):
                self._out_since.pop(name, None)
                any_charging = True
            elif now - self._out_since.setdefault(name, now) >= NOT_PARTICIPATING_S:
                continue
            counted.append(c)
        return any_charging and all(is_full(c) for c in counted)

    def _can_charge(self, coordinator: Any) -> bool:
        """Whether this battery can currently be charged at all."""
        ctrl = self._controller
        backup_active = getattr(ctrl, "_is_backup_function_active", None)
        is_excluded = getattr(
            getattr(ctrl, "_non_responsive", None), "is_excluded", None
        )
        data = getattr(coordinator, "data", None)
        return not (
            not data
            or not getattr(coordinator, "is_available", True)
            or getattr(coordinator, "rs485_user_disabled", False)
            or not getattr(coordinator, "allow_charge", True)
            or (callable(backup_active) and backup_active(coordinator))
            or (callable(is_excluded) and is_excluded(coordinator))
            # Its register refuses 100 % and it has reached what it allows.
            or (
                self._cutoff_tries.get(getattr(coordinator, "name", None), 0)
                >= _CUTOFF_FAST_TRIES
                and not self._cutoff_open(coordinator)
                and data.get("battery_soc", 0) >= coordinator.max_soc
            )
        )

    def _weekly_just_completed(self) -> bool:
        """Return True once when the weekly full charge has completed.

        Its completion clears the cutoff counters before this manager runs, so
        a battery that its BMS cut off below 100 % no longer looks full here.
        """
        complete = bool(
            getattr(self._controller, "weekly_full_charge_complete", False)
        )
        before, self._weekly_was_complete = self._weekly_was_complete, complete
        return complete and before is False

    def is_due(self, now: datetime | None = None) -> bool:
        """Return True when the feature is on and the last full charge is too old."""
        if not self.enabled or self.last_full is None:
            return False
        now = now or dt_util.utcnow()
        return now - self.last_full > self.interval

    def update(self, now: datetime | None = None) -> None:
        """Advance the state once per control cycle."""
        now = now or dt_util.utcnow()
        changed = False

        full = self._weekly_just_completed() or self._fleet_full()
        if full:
            if (
                self.last_full is None
                or not self._was_full
                or now - self.last_full >= _REFRESH_WHILE_FULL
            ):
                if not self._was_full:
                    _LOGGER.info("Full charge due: battery full, timestamp updated")
                self.last_full = now
                changed = True
        self._was_full = full

        if self.enabled and self.last_full is None:
            # Nothing known yet: start counting from now instead of blocking
            # discharge immediately on the first activation.
            _LOGGER.info(
                "Full charge due: no full charge recorded yet, counting from now"
            )
            self.last_full = now
            changed = True

        due = self.is_due(now)
        if due and not self._was_due:
            self._due_since = now
            changed = True
            _LOGGER.info(
                "Full charge due: last full charge %s is older than %.1f days - "
                "discharge limited to peak shaving until the battery is full",
                self.last_full.isoformat() if self.last_full else None,
                self.interval.total_seconds() / 86400,
            )
        elif not due and self._was_due:
            self._due_since = None
            changed = True
            _LOGGER.info("Full charge due: cleared, normal discharge allowed again")
        self._was_due = due

        if changed:
            self._schedule_save()

    def effective_soc_threshold(self, configured: float) -> float:
        """Return the SOC threshold capacity protection should use now."""
        if self.is_due():
            return max(float(configured), float(FULL_CHARGE_DUE_SOC_THRESHOLD))
        return configured

    # ------------------------------------------------- charging to 100 % while due
    def _in_force(self) -> bool:
        """Due, and capacity protection is on to enforce it."""
        return self.is_due() and bool(
            getattr(self._controller, "capacity_protection_enabled", False)
        )

    def surplus_only(self) -> bool:
        """Return True while the obligation is in force: only surplus may charge."""
        return self._in_force()

    def _hardware_batteries(self) -> list:
        """Batteries whose hardware cutoff register this manager may write.

        Never one the user handed back with the RS485 switch: it belongs to the
        manufacturer's app until the user takes it back.
        """
        ctrl = self._controller
        backup_active = getattr(ctrl, "_is_backup_function_active", None)
        return [
            c
            for c in getattr(ctrl, "coordinators", [])
            if getattr(c, "data", None)
            and getattr(getattr(c, "capabilities", None), "hardware_soc_cutoff", False)
            and not getattr(c, "battery_manual_mode_enabled", False)
            and not getattr(c, "rs485_user_disabled", False)
            and getattr(c, "is_available", True)
            and not (callable(backup_active) and backup_active(c))
        ]

    def _configured_max_soc(self, coordinator: Any) -> int:
        """The user's max SOC; ``coordinator.max_soc`` mirrors the register."""
        read = getattr(
            getattr(self._controller, "_weekly_charge_mgr", None),
            "_get_configured_max_soc",
            None,
        )
        return int(read(coordinator)) if callable(read) else int(coordinator.max_soc)

    def charge_unlocked(self) -> bool:
        """Return True while surplus may charge at least one battery to 100 %."""
        return self._in_force() and any(
            self._cutoff_open(c)
            for c in getattr(self._controller, "coordinators", [])
            if not getattr(c, "battery_manual_mode_enabled", False)
        )

    def charge_unlocked_for(self, coordinator: Any) -> bool:
        """Return True while surplus may charge this battery to 100 %."""
        return self._in_force() and self._cutoff_open(coordinator)

    @staticmethod
    def _cutoff_open(coordinator: Any) -> bool:
        """Whether the hardware cutoff, if there is one, lets the charge pass.

        Otherwise the battery would refuse a commanded charge and count as not
        delivering. One battery whose register stays low holds back only itself.
        """
        hardware = getattr(
            getattr(coordinator, "capabilities", None), "hardware_soc_cutoff", False
        )
        return not hardware or coordinator.max_soc >= _FULL_SOC

    def user_charge_ceiling(self, coordinator: Any) -> int | None:
        """The configured max SOC while its hardware cutoff is raised, else None."""
        if getattr(coordinator, "name", None) not in self._cutoff_raised:
            return None
        return self._configured_max_soc(coordinator)

    async def async_sync_charge_cutoff(self) -> None:
        """Raise the hardware charge cutoffs while due, restore them afterwards.

        Setup writes the configured max SOC to the register, so a restart in
        between needs no stored state. A write the battery did not take then
        (``charge_cutoff_unconfirmed``) is repeated here.
        """
        in_force = self._in_force()
        weekly = getattr(self._controller, "_weekly_charge_mgr", None)
        weekly_active = getattr(weekly, "is_active", None)
        if callable(weekly_active) and weekly_active():
            return  # the weekly full charge raises and restores by itself
        for coordinator in self._hardware_batteries():
            name = coordinator.name
            if (
                getattr(coordinator, "charge_cutoff_unconfirmed", False)
                # Until the first read ``max_soc`` only repeats the setting.
                and "charging_cutoff_capacity" in coordinator.data
            ):
                coordinator.charge_cutoff_unconfirmed = False
                if coordinator.max_soc != self._configured_max_soc(coordinator):
                    self._cutoff_raised.add(name)
            raised = name in self._cutoff_raised
            if in_force:
                target = _FULL_SOC
                if coordinator.max_soc >= target:
                    self._cutoff_tries.pop(name, None)
                    continue
            elif raised:
                target = self._configured_max_soc(coordinator)
                if coordinator.max_soc == target:
                    self._cutoff_raised.discard(name)
                    self._cutoff_written.pop(name, None)
                    self._cutoff_tries.pop(name, None)
                    continue
            else:
                continue
            last = self._cutoff_written.get(name)
            now = time.monotonic()
            if last is None or last[0] != target:
                self._cutoff_tries[name] = 0
            tries = self._cutoff_tries.get(name, 0)
            wait = _CUTOFF_RETRY_S if tries < _CUTOFF_FAST_TRIES else _CUTOFF_RETRY_SLOW_S
            if tries and now - last[1] < wait:
                continue
            self._cutoff_tries[name] = tries + 1
            self._cutoff_written[name] = (target, now)
            self._cutoff_raised.add(name)
            if await coordinator.set_charge_cutoff(target):
                _LOGGER.info(
                    "%s: Hardware charge cutoff set to %d%%", name, target
                )
            else:
                _LOGGER.warning(
                    "%s: Setting the hardware charge cutoff to "
                    "%d%% failed, next try in %.0f s",
                    name, target,
                    _CUTOFF_RETRY_S if tries + 1 < _CUTOFF_FAST_TRIES
                    else _CUTOFF_RETRY_SLOW_S,
                )

    # ------------------------------------------------------------- diagnostics
    def status(self, now: datetime | None = None) -> dict:
        """Return diagnostics for the status sensor."""
        now = now or dt_util.utcnow()
        due = self.is_due(now)
        if not self.enabled:
            state = STATE_DISABLED
        elif due and not getattr(self._controller, "capacity_protection_enabled", False):
            state = STATE_DUE_INACTIVE
        elif due:
            state = STATE_DUE
        else:
            state = STATE_NORMAL
        days_since = (
            round((now - self.last_full).total_seconds() / 86400, 1)
            if self.last_full
            else None
        )
        interval_days = self.interval.total_seconds() / 86400
        due_at = self.last_full + self.interval if self.last_full else None
        return {
            "state": state,
            "last_full": self.last_full.isoformat() if self.last_full else None,
            "days_since_full": days_since,
            "interval_days": round(interval_days, 1),
            "due_at": due_at.isoformat() if due_at else None,
            "due_since": self._due_since.isoformat() if (due and self._due_since) else None,
        }
