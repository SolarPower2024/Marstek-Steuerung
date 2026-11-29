"""FORK: full-charge obligation ("Vollladungs-Pflicht").

When the battery has not been full for longer than a configurable number of
days, discharge is limited to peak shaving until it is full again. Charging
from solar surplus is not touched, so the battery fills over one or several
days; there is no grid charging.

The block reuses the "peaks only" path of capacity protection: while a full
charge is due, the *effective* SOC threshold of capacity protection is raised
to 100 %. The configured threshold (number entity, possibly written by an
external automation) is never changed, so nothing outside can reset the block
by writing that entity.

"Full" means what the weekly full charge already uses: SOC 100 % or a
confirmed BMS cutoff while a charge is commanded (``is_battery_full``).

The time of the last full charge is tracked whenever the controller runs,
also while the feature is off, and persisted across restarts.
"""
from __future__ import annotations

import logging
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
        """Return True when every automatic battery with data counts as full."""
        ctrl = self._controller
        manager = getattr(ctrl, "_weekly_charge_mgr", None)
        is_full = getattr(manager, "is_battery_full", None)
        if not callable(is_full):
            return False
        batteries = [
            c
            for c in getattr(ctrl, "coordinators", [])
            if getattr(c, "data", None)
            and not getattr(c, "battery_manual_mode_enabled", False)
        ]
        return bool(batteries) and all(is_full(c) for c in batteries)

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

        full = self._fleet_full()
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
