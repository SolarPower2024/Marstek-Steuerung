"""Anti-chatter guard for the battery relay (fork addition, pure logic).

No Home Assistant imports. Time is passed in as ``now`` (float seconds,
monotonic). Sign convention: power + = charge, - = discharge; error + = grid
draw above target (discharge demand), error - = surplus (charge demand).

The guard only ever passes a requested power through unchanged or replaces it
with 0; it never raises or creates power, so it cannot defeat a protection.

Specification gaps and decisions:
* ``budget_per_hour <= 0`` disables the switch budget; ``bypass_error_w <= 0``
  disables the error bypass (otherwise every error would bypass).
* Before the first ``observe`` (or without a recorded shut-off) no lock applies.
  The very first observation only initialises the state, it is no switch.
* A direct flip (charge <-> discharge without idle) counts as one switch but is
  no shut-off: it starts no ``min_off_s`` and, because the new direction is then
  the last active one, no direction lock either. After the direct-flip
  ``direction_lock_s`` check, the engage threshold of the new direction applies.
* Switch budget (hard limit): with ``budget_per_hour > 0`` and at least that
  many switches in the last 3600 s, every engage from idle and every direct
  direction flip is set to 0 (reason ``budget``, ``remaining_s`` = time until
  enough old switches leave the window, i.e. the oldest one when the count
  equals the budget). Shut-offs (request 0) and continuing in the same
  direction stay allowed, and the bypasses (stale, peak, error) take
  precedence. Check order on engage: stale/peak bypass, budget, min_off,
  direction_lock, engage_threshold. min_off_s / direction_lock_s are never
  scaled. ``status()["throttled"]`` means "budget exhausted".
* Error bypass (fix F, 28.11.2026): ``|error| >= bypass_error_w`` skips the
  budget and the engage threshold, but not ``min_off`` / ``direction_lock``.
  A large error inside a time lock is blocked like any other engage or flip;
  only the peak bypass still overrides the time locks. Without a direction
  change a large error passes with reason ``bypass_error`` as before.
* ``reason`` / ``remaining_s`` of a stale pass are not stored: ``stale_recalc``
  leaves all state, including ``status()["state"]``, untouched.
* ``engage_threshold`` has ``remaining_s`` 0 (no time-based lock).
* ``blocked_today`` counts blocking episodes (a block after a non-block
  decision), not every blocked cycle. ``switches_today`` / ``blocked_today``
  are cleared by ``reset_daily()`` (called by the owner at midnight).
* ``last_switch`` is the ``now`` value of the last switch (monotonic seconds),
  or None; the caller may convert it to a wall-clock time for display.
* Fork 2.0, each off unless the caller passes it (own switch each):
  - ``stale_strict``: a safety recalculation without a new meter sample may
    not engage from idle or flip the direction (reason ``stale_block``, state
    untouched, counted in ``stale_blocked_today``). It used to pass unchecked,
    so a timer cycle re-engaged a 30 W discharge while ``min_off`` ran.
    Shut-offs and continuing pass; the peak bypass still wins.
  - ``planned_transition`` (evcc interface): the step at the end of an evcc
    request is planned; a large error does not bypass the guard then.
  - ``error_persist_s`` > 0: a large error counts for the error bypass only
    after it has stood for that long. ``error_debounced_today`` counts the
    episodes in which a large error was held back at least once.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass

_WINDOW_S = 3600.0
_BLOCK_REASONS = ("budget", "min_off", "direction_lock", "engage_threshold")


@dataclass
class GuardDecision:
    power: float  # passed through or set to 0
    reason: str  # pass, min_off, direction_lock, engage_threshold,
    # bypass_error, bypass_peak, disabled
    remaining_s: float = 0.0  # remaining time of the active lock, else 0


def _sign(p: float) -> int:
    return (p > 0) - (p < 0)


class RelayGuard:
    def __init__(self) -> None:
        self._enabled = True
        self._min_off_s = 0.0
        self._direction_lock_s = 0.0
        self._engage_margin_w = 0.0
        self._bypass_error_w = 0.0
        self._budget = 0
        self._state: int | None = None  # observed -1 / 0 / 1
        self._last_dir = 0  # last active direction
        self._dir_start: float | None = None  # start of current direction
        self._dir_end: float | None = None  # end of last dir (set on idle)
        self._last_off: float | None = None  # last shut-off to idle
        self._last_switch: float | None = None
        self._switches: deque[float] = deque()
        self._switches_today = 0
        self._blocked_today = 0
        self._in_block = False
        self._reason = "pass"
        self._until: float | None = None
        self._large_since: float | None = None  # FORK 2.0: error debounce
        self._large_seen: float | None = None  # last judged cycle
        self._debounce_counted = False
        self._error_debounced_today = 0
        self._stale_blocked_today = 0

    def configure(self, *, enabled: bool, min_off_s: float,
                  direction_lock_s: float, engage_margin_w: float,
                  bypass_error_w: float, budget_per_hour: int) -> None:
        self._enabled = bool(enabled)
        self._min_off_s = float(min_off_s)
        self._direction_lock_s = float(direction_lock_s)
        self._engage_margin_w = float(engage_margin_w)
        self._bypass_error_w = float(bypass_error_w)
        self._budget = int(budget_per_hour)

    def reset_daily(self) -> None:
        self._switches_today = 0
        self._blocked_today = 0
        self._error_debounced_today = 0
        self._stale_blocked_today = 0

    def observe(self, commanded_power: float, now: float) -> None:
        """Track state changes of the command actually sent (once per cycle)."""
        s = _sign(commanded_power)
        if self._state is None:
            self._state = s
            if s:
                self._last_dir, self._dir_start = s, now
            return
        if s == self._state:
            return
        self._switches.append(now)
        self._switches_today += 1
        self._last_switch = now
        if s == 0:
            self._last_off = self._dir_end = now
        else:
            self._last_dir, self._dir_start, self._dir_end = s, now, None
        self._state = s

    def _count(self, now: float) -> int:
        while self._switches and self._switches[0] <= now - _WINDOW_S:
            self._switches.popleft()
        return len(self._switches)

    def _result(self, power: float, reason: str, remaining: float = 0.0,
                until: float | None = None) -> GuardDecision:
        blocked = reason in _BLOCK_REASONS
        if blocked and not self._in_block:
            self._blocked_today += 1
        self._in_block = blocked
        self._reason = reason
        self._until = until if blocked else None
        return GuardDecision(power, reason, remaining if blocked else 0.0)

    def filter(self, requested: float, error: float, *, previous_power: float,
               min_charge_w: float, min_discharge_w: float, peak_bypass: bool,
               stale_recalc: bool, now: float, stale_strict: bool = False,
               error_persist_s: float = 0.0,
               planned_transition: bool = False) -> GuardDecision:
        if not self._enabled:
            return self._result(requested, "disabled")
        req, prev = _sign(requested), _sign(previous_power)
        if stale_recalc:
            if stale_strict and not peak_bypass and req != 0 and req != prev:
                self._stale_blocked_today += 1
                return GuardDecision(0.0, "stale_block", 0.0)
            return GuardDecision(requested, "pass", 0.0)
        if peak_bypass:
            return self._result(requested, "bypass_peak")
        large_error = self._large_error(error, now, error_persist_s)
        if planned_transition:
            # FORK: a power step the controller caused itself (end of an evcc
            # request) is no load step: it does not bypass the guard.
            large_error = False
        if req == 0 or req == prev:
            return self._result(requested,
                                "bypass_error" if large_error else "pass")

        # FORK: fix F (28.11.2026) - a large error skips budget and engage
        # threshold, but no longer the time locks min_off / direction_lock.
        # A ~2 kW load cycling every 30-60 s otherwise flipped charge <->
        # discharge each time (46 switches, 32 of them in 2.7 h).
        count = self._count(now)
        if (not large_error and self._budget > 0
                and count >= self._budget):
            end = self._switches[count - self._budget] + _WINDOW_S
            return self._result(0.0, "budget", end - now, end)
        if prev == 0:  # engage from idle
            if self._last_off is not None:
                end = self._last_off + self._min_off_s
                if now < end:
                    return self._result(0.0, "min_off", end - now, end)
            if (self._last_dir not in (0, req) and self._dir_end is not None):
                end = self._dir_end + self._direction_lock_s
                if now < end:
                    return self._result(0.0, "direction_lock", end - now, end)
        elif self._dir_start is not None:  # direct direction flip
            end = self._dir_start + self._direction_lock_s
            if now < end:
                return self._result(0.0, "direction_lock", end - now, end)

        if large_error:
            return self._result(requested, "bypass_error")
        min_w = min_charge_w if req > 0 else min_discharge_w
        if min_w > 0:
            demand = -error if req > 0 else error
            if demand < min_w + self._engage_margin_w:
                return self._result(0.0, "engage_threshold")
        return self._result(requested, "pass")

    def _large_error(self, error: float, now: float, persist_s: float) -> bool:
        """``|error| >= bypass_error_w``, and with ``persist_s`` > 0 for that long."""
        raw = self._bypass_error_w > 0 and abs(error) >= self._bypass_error_w
        last, self._large_seen = getattr(self, "_large_seen", None), now
        if last is not None and persist_s > 0 and now - last > persist_s:
            # No judged cycle for longer than the persistence (deadband exits,
            # stale or forced-idle cycles): what stood before is not proof.
            self._large_since = None
            self._debounce_counted = False
        if not raw:
            self._large_since = None
            self._debounce_counted = False
            return False
        if self._large_since is None:
            self._large_since = now
        if persist_s <= 0 or now - self._large_since >= persist_s:
            return True
        if not self._debounce_counted:
            self._debounce_counted = True
            self._error_debounced_today += 1
        return False

    def status(self, now: float) -> dict:
        remaining = 0.0
        if self._reason in _BLOCK_REASONS and self._until is not None:
            remaining = max(0.0, self._until - now)
        count = self._count(now)
        return {
            "state": self._reason,
            "remaining_s": remaining,
            "switches_last_hour": count,
            "switches_today": self._switches_today,
            "blocked_today": self._blocked_today,
            "throttled": self._budget > 0 and count >= self._budget,
            "last_switch": self._last_switch,
            "error_debounced_today": self._error_debounced_today,
            "stale_blocked_today": self._stale_blocked_today,
        }
