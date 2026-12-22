"""FORK: EEG grid target ("EEG-Netzvorgabe"), see docs/fork/10-eeg-netzvorgabe.md.

A virtual grid meter for installations that buy from an energy community
(EEG) and from a supplier. The PD controller regulates its consumption sensor
to zero; this module computes the value that sensor should show so that the
battery charges from the community surplus within the configured caps and
discharges only when the surplus does not cover the house load.

Pure and deterministic: no Home Assistant import. The runtime wrapper in
``eeg_grid_target_source`` reads the entities and keeps the hysteresis state.

Formula::

    real    = supplier_import - export + community_import
    load    = real + battery_ac           (only with a fresh AC value)
    surplus = max(0, -community_feed_in)
    allowed = min(active caps)            (caps are charge powers)
    target  = min(surplus, load + allowed)
    value   = round(real - target)

Caps:

* phase cap - phase limit minus the non-battery load on the battery phase.
  Unreadable phase -> 0 (charging blocked, the safe direction).
* community cap - only while ``pv_only``: the community surplus is neutralised,
  not collected; own export (``-load``) is still charged.

``pv_only`` = the remaining own PV of the day covers the energy the battery
still needs. Two brakes keep it from oscillating (the charge itself changes
the need): a Schmitt trigger with an energy band around the need, and a
minimum hold time on the result. A charging EV disables the branch at once
(outside the hold time), because it takes the own PV first.

Switches remove the phase cap or the forecast branch from the calculation.
With no cap active, ``allowed`` is the charge wish ``max(0, surplus - load)``.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

REASON_PHASE_UNKNOWN = "phase_unknown"
REASON_NO_SURPLUS = "no_surplus"
REASON_OWN_EXPORT = "own_export"
REASON_SURPLUS_IS_LIMIT = "surplus_is_limit"
REASON_CAP_PHASE = "cap_phase"
REASON_CAP_COMMUNITY = "cap_community"
REASONS = [
    REASON_PHASE_UNKNOWN,
    REASON_NO_SURPLUS,
    REASON_OWN_EXPORT,
    REASON_SURPLUS_IS_LIMIT,
    REASON_CAP_PHASE,
    REASON_CAP_COMMUNITY,
]

CAP_PHASE = "phase"
CAP_COMMUNITY = "community"

DIRECTION_CHARGE = "charge"
DIRECTION_DISCHARGE = "discharge"
DIRECTION_IDLE = "idle"

WARN_AT_MAX_SOC = "at_max_soc"
WARN_PHASE_LIMIT_OFF = "phase_limit_off"
WARN_PHASE_UNREADABLE = "phase_unreadable"
WARN_AC_STALE = "ac_stale"
WARN_FORECAST_OFF = "forecast_off"
WARN_SURPLUS_STALE = "surplus_stale"


@dataclass(frozen=True)
class EegGridTargetParams:
    """Configurable numbers (defaults = values of the original template)."""

    phase_limit_w: float = 4600.0
    capacity_kwh: float = 5.12
    pv_remaining_factor: float = 0.7
    pv_remaining_safety: float = 0.9
    pv_threshold_w: float = 200.0
    ev_threshold_w: float = 100.0
    ac_max_age_s: float = 90.0
    forecast_hysteresis_kwh: float = 0.3
    pv_only_hold_s: float = 1200.0


@dataclass(frozen=True)
class EegGridTargetSwitches:
    """Which influences take part in the calculation (default: all)."""

    phase_limit: bool = True
    pv_forecast: bool = True

    def as_dict(self) -> dict[str, bool]:
        return {"phase_limit": self.phase_limit, "pv_forecast": self.pv_forecast}


@dataclass(frozen=True)
class EegGridTargetInput:
    """Snapshot of all source values. None = sensor not readable."""

    supplier_import_w: float
    export_w: float
    community_import_w: float
    community_feed_in_w: float
    pv_w: float
    pv_remaining_kwh: float
    soc: float
    soc_max: float
    soc_min: float
    phase_w: float | None
    battery_ac_w: float | None
    battery_ac_age_s: float | None
    ev_w: float = 0.0
    # Previous state for the brakes. None = unknown (restart) -> decide freely.
    forecast_ok_prev: bool | None = None
    pv_only_prev: bool | None = None
    # Seconds since the last actual change of pv_only. None = "long enough".
    pv_only_age_s: float | None = None
    # The community surplus is frozen: it does not count (no charging from it).
    surplus_stale: bool = False


@dataclass(frozen=True)
class EegGridTargetResult:
    value_w: float
    real_w: float
    allowed_w: float
    surplus_w: float
    load_w: float
    target_w: float
    charge_wish_w: float
    set_charge_w: float  # + charge, - discharge
    direction: str
    reason: str
    binding_cap: str | None
    phase_cap_w: float | None
    community_cap_w: float | None
    forecast_ok: bool
    forecast_raw_ok: bool
    pv_only: bool
    pv_only_held: bool
    hold_remaining_s: float
    energy_need_kwh: float
    pv_remaining_effective_kwh: float
    phase_without_battery_w: float | None
    ac_fresh: bool
    ev_charging: bool
    pv_free_w: float
    switches: dict[str, bool] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    def as_attributes(self) -> dict[str, Any]:
        """State attributes for the sensor (JSON safe, rounded)."""
        def r(value: float | None, digits: int = 1) -> float | None:
            return None if value is None else round(value, digits)

        return {
            "reason": self.reason,
            "direction": self.direction,
            "binding_cap": self.binding_cap,
            "real_w": r(self.real_w),
            "load_w": r(self.load_w),
            "surplus_w": r(self.surplus_w),
            "allowed_w": r(self.allowed_w),
            "target_w": r(self.target_w),
            "charge_wish_w": r(self.charge_wish_w),
            "set_charge_w": r(self.set_charge_w),
            "phase_cap_w": r(self.phase_cap_w),
            "community_cap_w": r(self.community_cap_w),
            "phase_without_battery_w": r(self.phase_without_battery_w),
            "ac_fresh": self.ac_fresh,
            "forecast_ok": self.forecast_ok,
            "forecast_raw_ok": self.forecast_raw_ok,
            "pv_only": self.pv_only,
            "pv_only_held": self.pv_only_held,
            "hold_remaining_s": round(self.hold_remaining_s),
            "energy_need_kwh": r(self.energy_need_kwh, 3),
            "pv_remaining_effective_kwh": r(self.pv_remaining_effective_kwh, 3),
            "ev_charging": self.ev_charging,
            "pv_free_w": r(self.pv_free_w),
            "switches": dict(self.switches),
            "warnings": list(self.warnings),
        }


def round_half_even(value: float) -> float:
    """Python round() (banker's rounding) - matches the original template."""
    return float(round(value))


def _forecast_with_hysteresis(
    *, supply: float, need: float, raw_ok: bool, prev: bool | None, band: float
) -> bool:
    """Schmitt trigger around ``supply >= need``; the band lies around the need."""
    if prev is None or band <= 0:
        return raw_ok
    if prev:
        return supply >= need - band
    return supply >= need + band


def _apply_hold(
    *, raw: bool, prev: bool | None, age_s: float | None, hold_s: float
) -> tuple[bool, bool, float]:
    """Minimum hold time for ``pv_only``. Returns (value, held, remaining_s)."""
    if prev is None or hold_s <= 0 or raw == prev:
        return raw, False, 0.0
    if age_s is None or age_s >= hold_s:
        return raw, False, 0.0
    return prev, True, hold_s - age_s


def _reason(
    charging_blocked: bool, surplus: float, load: float, allowed: float, cap_key: str | None
) -> str:
    if charging_blocked:
        return REASON_PHASE_UNKNOWN
    if surplus <= 0 and load >= 0:
        return REASON_NO_SURPLUS
    if load + allowed >= surplus or cap_key is None:
        return REASON_OWN_EXPORT if surplus <= 0 else REASON_SURPLUS_IS_LIMIT
    return REASON_CAP_PHASE if cap_key == CAP_PHASE else REASON_CAP_COMMUNITY


def compute(
    data: EegGridTargetInput,
    params: EegGridTargetParams | None = None,
    switches: EegGridTargetSwitches | None = None,
) -> EegGridTargetResult:
    """Compute the grid target and its decomposition."""
    p = params or EegGridTargetParams()
    s = switches or EegGridTargetSwitches()
    warnings: list[str] = []

    real = data.supplier_import_w - data.export_w + data.community_import_w

    # Forecast: does the remaining own PV still fill the battery today?
    pv_remaining_effective = data.pv_remaining_kwh * p.pv_remaining_factor
    energy_need = p.capacity_kwh * (data.soc_max - data.soc) / 100.0
    supply = pv_remaining_effective * p.pv_remaining_safety
    forecast_raw_ok = supply >= energy_need
    forecast_ok = _forecast_with_hysteresis(
        supply=supply,
        need=energy_need,
        raw_ok=forecast_raw_ok,
        prev=data.forecast_ok_prev,
        band=max(0.0, p.forecast_hysteresis_kwh),
    )
    if energy_need <= 0:
        warnings.append(WARN_AT_MAX_SOC)

    # Phase cap. battery_ac is negative while charging, so adding it removes
    # the battery share from the phase reading in both directions.
    phase_ok = data.phase_w is not None
    ac_fresh = (
        data.battery_ac_w is not None
        and data.battery_ac_age_s is not None
        and data.battery_ac_age_s < p.ac_max_age_s
    )
    if phase_ok:
        phase = float(data.phase_w)
        phase_without_battery = phase + float(data.battery_ac_w) if ac_fresh else phase
    else:
        phase_without_battery = None

    phase_cap: float | None
    if not s.phase_limit:
        phase_cap = None
        warnings.append(WARN_PHASE_LIMIT_OFF)
    elif phase_ok:
        phase_cap = max(0.0, p.phase_limit_w - phase_without_battery)
    else:
        phase_cap = 0.0
        warnings.append(WARN_PHASE_UNREADABLE)
    if phase_ok and not ac_fresh:
        warnings.append(WARN_AC_STALE)

    # Forecast branch. A charging EV switches it off immediately (after the
    # hold time, not inside it): the EV is not fed back by the battery.
    ev_w = max(0.0, data.ev_w)
    pv_free = max(0.0, data.pv_w - ev_w)
    ev_charging = ev_w > p.ev_threshold_w
    if s.pv_forecast:
        pv_only, pv_only_held, hold_remaining = _apply_hold(
            raw=forecast_ok and pv_free > p.pv_threshold_w,
            prev=data.pv_only_prev,
            age_s=data.pv_only_age_s,
            hold_s=max(0.0, p.pv_only_hold_s),
        )
        if ev_charging:
            pv_only, pv_only_held, hold_remaining = False, False, 0.0
    else:
        pv_only, pv_only_held, hold_remaining = False, False, 0.0
        if forecast_ok and not ev_charging and pv_free > p.pv_threshold_w:
            warnings.append(WARN_FORECAST_OFF)

    # House load without the battery. With a stale AC value both this and the
    # phase cap are uncompensated, and the errors cancel in load + allowed.
    load = real + float(data.battery_ac_w) if ac_fresh else real

    candidates: list[tuple[str, float]] = []
    if phase_cap is not None:
        candidates.append((CAP_PHASE, phase_cap))
    community_cap: float | None = None
    if pv_only:
        community_cap = max(0.0, -load)
        candidates.append((CAP_COMMUNITY, community_cap))

    surplus = max(0.0, -data.community_feed_in_w)
    if data.surplus_stale:
        surplus = 0.0
        warnings.append(WARN_SURPLUS_STALE)
    if candidates:
        cap_key, allowed = min(candidates, key=lambda kv: kv[1])
    else:
        cap_key, allowed = None, max(0.0, surplus - load)

    target = min(surplus, load + allowed)
    value = round_half_even(real - target)
    charge_wish = max(0.0, surplus - load)
    set_charge = target - load

    if set_charge > 0:
        direction = DIRECTION_CHARGE
    elif set_charge < 0:
        direction = DIRECTION_DISCHARGE
    else:
        direction = DIRECTION_IDLE

    reason = _reason(s.phase_limit and not phase_ok, surplus, load, allowed, cap_key)
    binding_cap = cap_key if reason in (REASON_CAP_PHASE, REASON_CAP_COMMUNITY) else None

    return EegGridTargetResult(
        value_w=value,
        real_w=real,
        allowed_w=allowed,
        surplus_w=surplus,
        load_w=load,
        target_w=target,
        charge_wish_w=charge_wish,
        set_charge_w=set_charge,
        direction=direction,
        reason=reason,
        binding_cap=binding_cap,
        phase_cap_w=phase_cap,
        community_cap_w=community_cap,
        forecast_ok=forecast_ok,
        forecast_raw_ok=forecast_raw_ok,
        pv_only=pv_only,
        pv_only_held=pv_only_held,
        hold_remaining_s=hold_remaining,
        energy_need_kwh=energy_need,
        pv_remaining_effective_kwh=pv_remaining_effective,
        phase_without_battery_w=phase_without_battery,
        ac_fresh=ac_fresh,
        ev_charging=ev_charging,
        pv_free_w=pv_free,
        switches=s.as_dict(),
        warnings=warnings,
    )

