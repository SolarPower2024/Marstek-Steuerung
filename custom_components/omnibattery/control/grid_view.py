"""GridView: optional second (physical) grid sensor and dynamic peak limit.

Pure logic, no Home Assistant imports. ``states`` is any object with
``.get(entity_id)`` returning a State-like object (``.state``,
``.attributes``, ``.last_reported`` / ``.last_updated``). ``now`` is a
timezone-aware datetime supplied by the caller.

Sign convention: positive = grid import, negative = export.

Design decision: ``read_physical`` returns the raw (unsmoothed) value. EMA
smoothing was left out because it would make exact-value expectations and
``physical_is_new`` (value changed vs. previous read) ambiguous.

Age limit (``PHYSICAL_MAX_AGE_S``): the age is taken from ``last_reported``
(falls back to ``last_updated`` on HA versions without it). A meter
integration that re-writes an identical value advances ``last_reported`` and
stays usable. Sensors that only write on a CHANGE do not: a template sensor
whose inputs did not change, or a sensor with a ``delta`` /
``throttle`` filter, becomes unusable after 60 s of identical readings. The
caller then falls back to the control sensor; while peak shaving runs, the
controller's peak exit hold (PEAK_EXIT_HOLD_S) keeps the last command for a
few seconds before stopping, so a quiet meter does not cut a peak discharge
instantly. Choose a meter that publishes regularly.

Frozen value (``PHYSICAL_FROZEN_S``): a meter whose integration keeps
re-reporting a cached value looks fresh by timestamp. The controller calls
``latch_frozen`` only while peak shaving runs on the real meter; once the
value has not changed for longer than PHYSICAL_FROZEN_S the reading is
treated as unusable ("fallback") until the value changes again. Outside peak
shaving there is no frozen check (a quiet meter at low load is normal).

Limit entity: a value outside PEAK_LIMIT_MIN_W..PEAK_LIMIT_MAX_W (e.g. a kW
number without unit, or a transient 0) is treated as unusable (held value,
else static limit) and logged once, instead of being clamped.

15-minute window (ported from upstream #506 step 4, off by default): the real
meter's import is summed per quarter hour. With the window on and the quarter
trusted, ``window_limit`` turns the peak limit into the import the rest of the
quarter may still draw so the quarter's mean stays at the limit: a short spike
passes while the quarter has budget left, a spent budget lowers it (to 0).
Quarters are counted on ``now`` as given (UTC); for time zones with whole or
half-hour offsets they coincide with local quarters. A quarter is trusted only
when its first sample followed a live one within WINDOW_GUARD_S; a gap, an
unusable reading or a restart makes it untrusted until the next boundary, and
the plain limit applies.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

_LOGGER = logging.getLogger(__name__)

PHYSICAL_MAX_AGE_S = 60
PHYSICAL_FROZEN_S = 60
PEAK_LIMIT_MIN_W = 500.0
PEAK_LIMIT_MAX_W = 20000.0
PEAK_LIMIT_HOLD = timedelta(minutes=15)
WINDOW_S = 900.0
WINDOW_GUARD_S = 30.0  # meter clock drift tolerated at a quarter boundary


def window_cap_w(cap_w: float, quarter_start: datetime, sample_at: datetime,
                 import_kwh: float) -> float:
    """Import allowed for the rest of the quarter so its mean stays <= ``cap_w``.

    Within the guard band at either end it never exceeds ``cap_w``: the
    meter's own quarter may be a few seconds off ours. Past the quarter end
    (a stale sample) the configured value holds. (upstream #506)
    """
    elapsed = (sample_at - quarter_start).total_seconds()
    remaining = WINDOW_S - elapsed
    if remaining <= 0:
        return cap_w
    allowed = max(0.0, (cap_w * WINDOW_S - import_kwh * 3.6e6) / remaining)
    if elapsed < WINDOW_GUARD_S or remaining < WINDOW_GUARD_S:
        allowed = min(allowed, cap_w)
    return allowed


def _read_watts(state) -> float | None:
    """Numeric state in W (kW converted), or None if unusable."""
    if state is None or state.state in ("unknown", "unavailable"):
        return None
    try:
        value = float(state.state)
    except (ValueError, TypeError):
        return None
    if value != value or value in (float("inf"), float("-inf")):
        return None
    attributes = getattr(state, "attributes", None) or {}
    if attributes.get("unit_of_measurement", "W") == "kW":
        value *= 1000.0
    return value


class GridView:
    def __init__(self) -> None:
        self._physical_entity: str | None = None
        self._inverted = False
        self._limit_entity: str | None = None
        self._margin_pct = 0.0
        self._last_w: float | None = None
        self._prev_w: float | None = None
        self._unusable_since: datetime | None = None
        self._changed_at: datetime | None = None
        self._frozen = False
        self._source = "none"
        self._held_w: float | None = None
        self._held_at: datetime | None = None
        self._limit_w: float | None = None
        self._limit_source = "static"
        self._limit_warned = False
        self._win_quarter: datetime | None = None
        self._win_import_kwh = 0.0
        self._win_sample_at: datetime | None = None
        self._win_prev_w: float | None = None
        self._win_valid = False
        self._win_cap_w: float | None = None
        self._win_limit_w: float | None = None

    def configure(self, *, physical_entity, physical_inverted,
                  limit_entity, limit_margin_pct) -> None:
        self._physical_entity = physical_entity or None
        self._inverted = bool(physical_inverted)
        self._limit_entity = limit_entity or None
        self._margin_pct = float(limit_margin_pct or 0.0)
        if not self._physical_entity:
            self._last_w = self._prev_w = self._unusable_since = None
            self._changed_at = None
            self._frozen = False
            self._source = "none"
            self._window_reset()

    @property
    def has_physical(self) -> bool:
        return self._physical_entity is not None

    def _sample(self, states, now) -> float | None:
        """Usable, sign-corrected value in W, or None. No state is modified."""
        state = states.get(self._physical_entity)
        value = _read_watts(state)
        if value is not None:
            ts = getattr(state, "last_reported", None) or getattr(
                state, "last_updated", None)
            if ts is not None and (now - ts).total_seconds() > PHYSICAL_MAX_AGE_S:
                value = None
        if value is not None and self._inverted:
            value = -value
        return value

    def peek(self, states, now) -> float | None:
        """Real grid power in W like ``read_physical``, without touching any state."""
        if not self._physical_entity or self._frozen:
            return None
        return self._sample(states, now)

    def latch_frozen(self, now) -> bool:
        """Mark the value unusable if unchanged for > PHYSICAL_FROZEN_S.

        Called by the controller only while peak shaving runs on the real
        meter. The latch clears on the next value change (``read_physical``).
        """
        if (self._physical_entity and self._changed_at is not None
                and (now - self._changed_at).total_seconds() > PHYSICAL_FROZEN_S):
            self._frozen = True
        return self._frozen

    def _mark_unusable(self, now) -> None:
        if self._unusable_since is None:
            self._unusable_since = now
        self._source = "fallback"

    def read_physical(self, states, now) -> float | None:
        """Real grid power in W (+import / -export), or None if unusable."""
        if not self._physical_entity:
            self._source = "none"
            return None
        value = self._sample(states, now)
        if value is None:
            self._mark_unusable(now)
            self._window_gap()
            return None
        if value != self._last_w or self._changed_at is None:
            self._changed_at = now
            self._frozen = False
        if self._frozen:
            # Same cached value as before: no new sample, still unusable.
            self._prev_w = self._last_w
            self._mark_unusable(now)
            self._window_gap()
            return None
        self._window_add(value, now)
        self._unusable_since = None
        self._prev_w = self._last_w
        self._last_w = value
        self._source = "physical"
        return value

    # -- 15-minute window (upstream #506 step 4) -------------------------

    def _window_reset(self) -> None:
        self._win_quarter = self._win_sample_at = self._win_prev_w = None
        self._win_import_kwh = 0.0
        self._win_valid = False
        self._win_cap_w = None
        self._win_limit_w = None

    def _window_gap(self) -> None:
        """An unusable reading: the quarter's sum is no longer complete."""
        self._win_valid = False
        self._win_prev_w = None

    def _window_add(self, value_w: float, now: datetime) -> None:
        """Add the interval since the last usable sample to the quarter.

        The previous reading is held over the interval (a meter reports a
        value until it changes). A boundary-crossing interval counts whole for
        the new quarter (one sample of error, inside the guard band).
        """
        interval_s = None
        if self._win_sample_at is not None and self._win_prev_w is not None:
            interval_s = (now - self._win_sample_at).total_seconds()
            if interval_s < 0 or interval_s > WINDOW_GUARD_S:
                interval_s = None
        import_kwh = 0.0
        if interval_s is not None:
            import_kwh = max(0.0, self._win_prev_w) * interval_s / 3.6e6
        quarter = now.replace(minute=now.minute - now.minute % 15, second=0, microsecond=0)
        if quarter != self._win_quarter:
            self._win_valid = self._win_quarter is not None and interval_s is not None
            self._win_quarter = quarter
            self._win_import_kwh = 0.0
        elif interval_s is None:
            self._win_valid = False
        self._win_import_kwh += import_kwh
        self._win_sample_at = now
        self._win_prev_w = value_w

    def window_limit(self, limit_w: float, now: datetime) -> float:
        """Peak limit turned into the import the quarter may still draw.

        The plain limit while the quarter is not trusted or the last sample
        is from an earlier quarter.
        """
        self._win_cap_w = None
        self._win_limit_w = limit_w if limit_w > 0 else None
        if (not self._win_valid or self._win_quarter is None
                or self._win_sample_at is None or limit_w <= 0):
            return limit_w
        sample_at = self._win_sample_at
        if (now - self._win_quarter).total_seconds() >= WINDOW_S:
            return limit_w
        self._win_cap_w = window_cap_w(limit_w, self._win_quarter, sample_at,
                                       self._win_import_kwh)
        return self._win_cap_w

    def window_can_wait(self, load_w: float, delay_s: float, max_shave_w: float) -> bool:
        """True if covering a peak may start ``delay_s`` later.

        Worst case: ``load_w`` lasts to the end of the quarter. The quarter's
        mean still stays at the limit if the battery, starting after the delay,
        can deliver what is then missing (``max_shave_w``). Uses the cap of the
        last ``window_limit`` call; False while the quarter is not trusted or
        too little of it is left.
        """
        if self._win_cap_w is None or self._win_quarter is None or self._win_sample_at is None:
            return False
        remaining = WINDOW_S - (self._win_sample_at - self._win_quarter).total_seconds()
        after = remaining - delay_s
        if after < WINDOW_GUARD_S:
            return False
        return (load_w - self._win_cap_w) * remaining / after <= max_shave_w

    def window_status(self) -> dict:
        return {
            "window_valid": self._win_valid,
            "window_import_kwh": round(self._win_import_kwh, 3) if self._win_valid else None,
            "window_cap_w": round(self._win_cap_w) if self._win_cap_w is not None else None,
            # FORK: panel row (budget = limit x 15 min, quarter clock)
            "window_limit_w": round(self._win_limit_w) if self._win_limit_w is not None else None,
            "window_quarter_start": (
                self._win_quarter.isoformat() if self._win_quarter is not None else None
            ),
        }

    def physical_is_new(self) -> bool:
        """True if the last value read differs from the one read before."""
        return self._last_w is not None and self._last_w != self._prev_w

    def peak_limit(self, states, static_limit_w, now) -> float:
        """Effective peak limit in W.

        The margin applies only to the entity value, not to the static limit.
        An entity value outside PEAK_LIMIT_MIN_W..PEAK_LIMIT_MAX_W counts as
        unusable (held value, else static), with a single log warning.
        """
        if self._limit_entity:
            value = _read_watts(states.get(self._limit_entity))
            if value is not None and not PEAK_LIMIT_MIN_W <= value <= PEAK_LIMIT_MAX_W:
                if not self._limit_warned:
                    self._limit_warned = True
                    _LOGGER.warning(
                        "Peak limit entity %s reports %.0f W, outside %.0f-%.0f W; "
                        "ignoring it (held or static limit applies)",
                        self._limit_entity, value, PEAK_LIMIT_MIN_W, PEAK_LIMIT_MAX_W,
                    )
                value = None
            if value is not None:
                self._limit_warned = False
                value *= 1.0 - self._margin_pct / 100.0
                self._held_w, self._held_at = value, now
                return self._set_limit(value, "entity")
            if (self._held_w is not None and self._held_at is not None
                    and now - self._held_at <= PEAK_LIMIT_HOLD):
                return self._set_limit(self._held_w, "held")
        return self._set_limit(static_limit_w, "static")

    def _set_limit(self, value, source) -> float:
        self._limit_w, self._limit_source = value, source
        return value

    def status(self) -> dict:
        return {
            "physical_entity": self._physical_entity,
            "physical_w": self._last_w,
            "physical_source": self._source,
            "unusable_since": self._unusable_since,
            "peak_limit_w": self._limit_w,
            "peak_limit_source": self._limit_source,
        }
