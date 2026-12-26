"""FORK: evcc interface (docs/fork/12-evcc-schnittstelle.md).

evcc says only WHAT should apply; the controller regulates itself and stays
safe when evcc is gone. Same names and rules as the integration
"evcc Peak Fronius" (``regelung.py``), so evcc can drive both storages with
the same code:

- request ``normal`` / ``grid_charge`` / ``hold`` (select, written by evcc),
- grid charge power in W (number, only used with ``grid_charge``),
- sign of life: evcc writes the peak limit at least once per quarter hour,
  also with the same value. The time of the write counts, not a change.
  Until ``HEARTBEAT_GRACE_S`` into a quarter a write of the previous quarter
  still counts. Without a sign of life (and after a start, until the first
  write) every request acts as ``normal``; peak shaving keeps running with
  the limit of the options.

The functions here are pure so the rules can be tested without Home
Assistant; the controller (``__init__.py``, ``# FORK: evcc``) gathers the
inputs and writes the batteries.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta

# Requests evcc sets on the select entity (as in evcc Peak Fronius).
REQUEST_NORMAL = "normal"
REQUEST_GRID_CHARGE = "grid_charge"
REQUEST_HOLD = "hold"
REQUESTS = [REQUEST_NORMAL, REQUEST_GRID_CHARGE, REQUEST_HOLD]

# States of the status sensor.
STATUS_NO_EVCC = "no_evcc"
STATUS_NORMAL = "normal"
STATUS_GRID_CHARGE = "grid_charge"
STATUS_HOLD = "hold"
STATUSES = [STATUS_NO_EVCC, STATUS_NORMAL, STATUS_GRID_CHARGE, STATUS_HOLD]

# Why the grid charge power is below the request (attribute
# ``grid_charge_limited_by``); None = not limited.
LIMITED_PEAK = "peak_limit"
LIMITED_MAX_SOC = "max_soc"
LIMITED_PHASE = "phase_limit"
LIMITED_BATTERY = "battery_limit"
LIMITED_BLOCKED = "blocked"
LIMITED_NO_BATTERY = "no_battery"

# Charge blockers that mean "battery full" for the status.
MAX_SOC_BLOCKERS = ("max_soc", "charge_hysteresis", "bms_cutoff_retry")

# Effective capacity-protection SOC threshold while evcc asks to hold: no
# discharge except for peaks above the limit (like the full-charge obligation).
HOLD_SOC_THRESHOLD = 100.0
HOLD_MODE_PEAKS_ONLY = "peaks_only"  # capacity protection on: peaks are shaved
HOLD_MODE_BLOCK_DISCHARGE = "block_discharge"  # capacity protection off

# Planned transition after an evcc request (grid_charge, hold) ended: for
# this long the power step does not bypass the relay guard and no engage
# below HANDOVER_MIN_ENGAGE_W is sent.
HANDOVER_S = 60.0
HANDOVER_MIN_ENGAGE_W = 100.0
# After a grid charge the meter keeps showing the charge power until battery and
# meter have caught up. No discharge for this long after the charge was commanded
# down: it would be sized to a load that is already gone.
HANDOVER_SETTLE_S = 12.0

QUARTER_S = 15 * 60
HEARTBEAT_GRACE_S = 120  # evcc has 2 min of each quarter to write the limit
GRID_CHARGE_STEP_W = 50  # grid charge power is rounded down to this step
# Raised again under the peak limit only by this much or more (fewer writes
# while the house load moves); lowered at once.
GRID_CHARGE_RAISE_MIN_W = 100
# A grid charge paused at the peak limit resumes only with this much room
# above the minimum charge power (no on/off at the limit, relay protection).
GRID_CHARGE_RESUME_MARGIN_W = 200


def quarter_start(now: datetime) -> datetime:
    """Return the start of the clock aligned 15 minute window of ``now``."""
    seconds = now.minute * 60 + now.second + now.microsecond / 1e6
    return now - timedelta(seconds=seconds % QUARTER_S)


def evcc_alive(
    written_at: datetime | None, now: datetime, timeout_min: float = 0
) -> bool:
    """Return whether evcc wrote the limit recently enough.

    Quarter rule as in evcc Peak Fronius: a write in the running quarter, or
    in the previous one while the running quarter is younger than
    ``HEARTBEAT_GRACE_S``. ``timeout_min`` > 0 adds a shorter deadline: the
    last write must also be at most that many minutes old.
    """
    if written_at is None:
        return False
    if written_at > now:
        # clock jump backwards: count it as just written
        written_at = now
    start = quarter_start(now)
    if now - start < timedelta(seconds=HEARTBEAT_GRACE_S):
        start -= timedelta(seconds=QUARTER_S)
    if written_at < start:
        return False
    try:
        timeout = float(timeout_min or 0)
    except (TypeError, ValueError):
        timeout = 0.0
    if timeout > 0 and now - written_at > timedelta(minutes=timeout):
        return False
    return True


def heartbeat_deadline(
    written_at: datetime | None, timeout_min: float = 0
) -> datetime | None:
    """Return when a write at ``written_at`` stops counting as sign of life."""
    if written_at is None:
        return None
    deadline = quarter_start(written_at) + timedelta(seconds=QUARTER_S + HEARTBEAT_GRACE_S)
    try:
        timeout = float(timeout_min or 0)
    except (TypeError, ValueError):
        timeout = 0.0
    if timeout > 0:
        deadline = min(deadline, written_at + timedelta(minutes=timeout))
    return deadline


def floor_step(value: float) -> float:
    """Round down to the grid charge step (stays within every limit)."""
    return math.floor(value / GRID_CHARGE_STEP_W) * GRID_CHARGE_STEP_W


@dataclass(frozen=True)
class GridCharge:
    """Result of one grid charge decision."""

    power_w: float
    limited_by: str | None
    paused: bool


def grid_charge_power(
    *,
    requested_w: float,
    max_w: float,
    min_w: float,
    headroom_w: float | None,
    last_w: float = 0.0,
    paused: bool = False,
) -> GridCharge:
    """Return the grid charge power for one cycle.

    ``requested_w``: what evcc asks for. ``max_w``: what the batteries may
    take (max charge power, taper, temperature). ``headroom_w``: how much more
    the grid may import before the (15-min) peak limit, ``None`` without a
    limit. ``last_w``/``paused``: result of the previous cycle.

    The power is cut down to the room under the limit, not only paused. Under
    the limit it is lowered at once and raised only in steps of
    ``GRID_CHARGE_RAISE_MIN_W``. Below the minimum charge power it pauses and
    resumes only ``GRID_CHARGE_RESUME_MARGIN_W`` above it.
    """
    try:
        requested = max(0.0, float(requested_w or 0))
    except (TypeError, ValueError):
        requested = 0.0
    if requested <= 0:
        return GridCharge(0.0, None, False)

    power = requested
    limited: str | None = None
    ceiling = max(0.0, float(max_w or 0))
    if ceiling < power:
        power, limited = ceiling, LIMITED_BATTERY
    if headroom_w is not None and headroom_w < power:
        power, limited = max(0.0, float(headroom_w)), LIMITED_PEAK
    power = floor_step(power)

    minimum = max(float(min_w or 0), float(GRID_CHARGE_STEP_W))
    if power < minimum:
        return GridCharge(0.0, limited or LIMITED_BATTERY, True)
    if limited == LIMITED_PEAK:
        if paused and power < minimum + GRID_CHARGE_RESUME_MARGIN_W:
            return GridCharge(0.0, limited, True)
        if 0 < last_w < power and power - last_w < GRID_CHARGE_RAISE_MIN_W:
            power = last_w
    return GridCharge(power, limited, False)


def max_soc_reason(blockers: dict) -> str:
    """Map the charge blockers of a battery to a ``limited_by`` value."""
    if any(key in blockers for key in MAX_SOC_BLOCKERS):
        return LIMITED_MAX_SOC
    return LIMITED_BLOCKED


class EvccInterface:
    """What evcc wrote and what the controller made of it.

    Written by the entities (request, grid charge power, limit write time),
    read by the controller each cycle. ``effective_request`` is the request
    that applies now: ``normal`` without a sign of life.
    """

    def __init__(self) -> None:
        self.request: str = REQUEST_NORMAL
        self.grid_charge_power_w: float = 0.0
        # Not restored after a restart: the sign of life starts expired.
        self.limit_written_at: datetime | None = None
        self.timeout_min: float = 0.0
        # Result of the last cycle (status sensor).
        self.grid_charge_w: float = 0.0
        self.grid_charge_limited_by: str | None = None
        self.grid_charge_paused: bool = False
        self.grid_charge_running: bool = False
        self.hold_mode: str | None = None
        self.last_effective: str = REQUEST_NORMAL

    def configure(self, timeout_min) -> None:
        """Shorter heartbeat deadline in minutes (0 = quarter rule only)."""
        try:
            self.timeout_min = max(0.0, float(timeout_min or 0))
        except (TypeError, ValueError):
            self.timeout_min = 0.0

    def record_limit_write(self, now: datetime) -> None:
        """evcc (or anyone) wrote the peak limit: sign of life."""
        self.limit_written_at = now

    def set_request(self, request: str) -> bool:
        """Take a request; an unknown value is refused."""
        if request not in REQUESTS:
            return False
        self.request = request
        return True

    def set_grid_charge_power(self, power) -> None:
        try:
            self.grid_charge_power_w = max(0.0, float(power or 0))
        except (TypeError, ValueError):
            self.grid_charge_power_w = 0.0

    def alive(self, now: datetime) -> bool:
        return evcc_alive(self.limit_written_at, now, self.timeout_min)

    def effective_request(self, now: datetime) -> str:
        """The request that applies now (``normal`` without sign of life)."""
        return self.request if self.alive(now) else REQUEST_NORMAL

    def state(self, now: datetime) -> str:
        if not self.alive(now):
            return STATUS_NO_EVCC
        return {
            REQUEST_GRID_CHARGE: STATUS_GRID_CHARGE,
            REQUEST_HOLD: STATUS_HOLD,
        }.get(self.request, STATUS_NORMAL)

    def status(self, now: datetime) -> dict:
        alive = self.alive(now)
        grid_charge = alive and self.request == REQUEST_GRID_CHARGE
        return {
            "state": self.state(now),
            "request": self.request,
            "effective_request": self.request if alive else REQUEST_NORMAL,
            "heartbeat": "ok" if alive else "expired",
            "limit_written_at": self.limit_written_at,
            "heartbeat_deadline": heartbeat_deadline(self.limit_written_at, self.timeout_min),
            "heartbeat_timeout_min": self.timeout_min,
            "grid_charge_power_requested": self.grid_charge_power_w,
            "grid_charge_power": self.grid_charge_w if grid_charge else 0.0,
            "grid_charge_limited_by": self.grid_charge_limited_by if grid_charge else None,
            "hold_mode": self.hold_mode if alive and self.request == REQUEST_HOLD else None,
        }
