"""Per-phase current guard: a software relief in front of the main breaker.

Reads the worst import and the worst export phase current and, when one stays over
the trip level, steps down what the integration controls: first the EV current cap,
then an EV pause, then grid charging (import branch); the export cap (export branch).
The two branches are evaluated independently. A branch that is over the level never
touches the other one: reducing consumption on an exporting phase would only raise
the export.

The result is a restriction, never an authorisation: `grid_charge_enabled=True` does
not mean charging is allowed, that is always composed with a valid grant and the tariff.
Raising the EV ceiling or un-pausing the car is only taken when, on the worst phase, the load
the step adds still leaves `raise_reserve_a` below the trip level, for the whole waiting time (a
reading in between restarts the wait); a trip soon after a raise makes the next wait longer.
While the car is not charging, the ceiling is held at `soft_start_a` (a lower one returns to it
by the same steps), so every session starts there and is raised step by step. Un-pausing counts
as a raise for the backoff.
The guard is not a writer; it does not replace the electrical protection of the
installation.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

TRIP_A = 21.0
RELEASE_A = 17.0
TRIP_HOLD_S = 10.0
RELEASE_HOLD_S = 300.0
STALE_S = 30.0
EV_CURRENT_STEP_A = 2.0
EV_CURRENT_MIN_A = 6.0
RAISE_RESERVE_A = 1.0  # headroom below the trip level that must remain after a raise or un-pause
RELEASE_BACKOFF_FACTOR = 2.0  # the wait for a raise grows this much after a repeated trip
RELEASE_BACKOFF_MAX_S = 2400.0  # ... up to this
BACKOFF_WINDOW_S = 1800.0  # a trip this soon after a raise counts as a repeated one
BACKOFF_RESET_S = 3600.0  # without a trip this long the wait is back to `release_hold_s`
SOFT_START_A = 12.0  # the ceiling a charging session starts from; it is raised like a release
EXPORT_STEP_W = 1000.0
EXPORT_MIN_W = 0.0


@dataclass(frozen=True)
class PhaseGuardState:
    ev_current_cap_a: float
    ev_paused: bool
    grid_charge_enabled: bool
    export_cap_w: float
    import_over_since: datetime | None = None
    import_under_since: datetime | None = None
    export_over_since: datetime | None = None
    export_under_since: datetime | None = None
    release_backoff_s: float = RELEASE_HOLD_S  # the current wait before the ceiling is raised
    last_raise_at: datetime | None = None
    last_trip_at: datetime | None = None
    ev_was_charging: bool = True  # the car drew power at the previous evaluation


@dataclass(frozen=True)
class PhaseGuardDecision:
    ev_current_cap_a: float
    ev_paused: bool
    grid_charge_enabled: bool
    export_cap_w: float
    notify: bool
    next_state: PhaseGuardState


def _step_import_branch(
    cap_a: float, paused: bool, grid_on: bool, *, min_a: float, step_a: float,
    ev_charging: bool = True,
) -> tuple[float, bool, bool]:
    if not ev_charging:  # the car draws nothing: lowering its current cannot help
        return cap_a, paused, False
    if paused:
        return cap_a, True, False  # next level after the pause: grid charging off
    if cap_a - step_a >= min_a:
        return cap_a - step_a, False, grid_on
    return cap_a, True, grid_on  # next level: pause the EV


def _release_import_branch(
    cap_a: float, paused: bool, grid_on: bool, *, step_a: float, default_a: float, min_a: float
) -> tuple[float, bool, bool]:
    if not grid_on:
        return cap_a, paused, True  # first restore grid charging
    if paused:
        return min_a, False, grid_on  # then un-pause at the minimum
    return min(default_a, cap_a + step_a), False, grid_on


def phase_guard(
    state: PhaseGuardState,
    *,
    now: datetime,
    measured_at: datetime,
    max_import_phase_a: float | None,
    max_export_phase_a: float | None,
    default_export_cap_w: float,
    default_ev_current_cap_a: float,
    trip_a: float = TRIP_A,
    release_a: float = RELEASE_A,
    trip_hold_s: float = TRIP_HOLD_S,
    release_hold_s: float = RELEASE_HOLD_S,
    stale_s: float = STALE_S,
    ev_charging: bool = True,
    raise_reserve_a: float = RAISE_RESERVE_A,
    soft_start_a: float = SOFT_START_A,
) -> PhaseGuardDecision:
    """One evaluation step.

    `max_import_phase_a` / `max_export_phase_a` are the worst values over all phases for
    the branch (a phase that imports counts for the import branch, one that exports for
    the export branch). Every `trip_hold_s` of continued excess takes one more step; the
    release steps back every `release_hold_s` below `release_a`. Raising the ceiling and
    un-pausing also need the load they add to leave `raise_reserve_a` below the trip level on the
    worst phase, for the whole wait. A trip that comes within `BACKOFF_WINDOW_S` of a raise
    doubles the wait for the next raise (up to `RELEASE_BACKOFF_MAX_S`); it returns to
    `release_hold_s` after `BACKOFF_RESET_S` without a trip. With stale or missing
    data the restriction in force is kept, but the timers are dropped: a gap without
    trustworthy data breaks continuity, so it never counts towards a release. When the car is not
    charging (`ev_charging` false) its stages are skipped: grid charging is the first thing to go.
    The ceiling of a car that is not charging is held at `soft_start_a` (never below the wallbox
    minimum); it is not raised until charging has begun and the wait has passed.
    """
    stale = (now - measured_at).total_seconds() > stale_s
    if stale or max_import_phase_a is None or max_export_phase_a is None:
        frozen = PhaseGuardState(
            state.ev_current_cap_a, state.ev_paused, state.grid_charge_enabled, state.export_cap_w,
            release_backoff_s=state.release_backoff_s, last_raise_at=state.last_raise_at,
            last_trip_at=state.last_trip_at, ev_was_charging=state.ev_was_charging,
        )
        return PhaseGuardDecision(
            state.ev_current_cap_a,
            state.ev_paused,
            state.grid_charge_enabled,
            state.export_cap_w,
            False,
            frozen,
        )

    cap_a, paused, grid_on = state.ev_current_cap_a, state.ev_paused, state.grid_charge_enabled
    import_over_since = state.import_over_since
    import_under_since = state.import_under_since
    notify = False
    start_a = max(soft_start_a, EV_CURRENT_MIN_A)
    backoff_s, last_raise_at, last_trip_at = (
        state.release_backoff_s, state.last_raise_at, state.last_trip_at)
    if last_trip_at is not None and (now - last_trip_at).total_seconds() >= BACKOFF_RESET_S:
        backoff_s = release_hold_s
    if state.ev_was_charging and not ev_charging:
        last_raise_at = None  # a raise before the end of a session says nothing about the next
    # the ceiling a raise leads to: a car that is not charging only returns to the soft start
    target_a = default_ev_current_cap_a if ev_charging else min(default_ev_current_cap_a, start_a)
    cap_raise = grid_on and not paused
    if not grid_on:  # grid charging comes back first: it is judged like before
        release_ok = max_import_phase_a < release_a
    else:  # a raise or un-pause: the load it adds must still leave the reserve
        added_a = EV_CURRENT_STEP_A if cap_raise else EV_CURRENT_MIN_A
        release_ok = max_import_phase_a + added_a <= trip_a - raise_reserve_a
    wait_s = backoff_s if grid_on else release_hold_s  # un-pausing waits like a raise

    if max_import_phase_a > trip_a:
        import_under_since = None
        import_over_since = import_over_since or now
        if (now - import_over_since).total_seconds() >= trip_hold_s:
            if ev_charging:
                if last_raise_at is not None and (
                        now - last_raise_at).total_seconds() <= BACKOFF_WINDOW_S:
                    backoff_s = min(backoff_s * RELEASE_BACKOFF_FACTOR, RELEASE_BACKOFF_MAX_S)
                last_raise_at, last_trip_at = None, now  # one raise counts for one backoff
            cap_a, paused, grid_on = _step_import_branch(
                cap_a, paused, grid_on, min_a=EV_CURRENT_MIN_A, step_a=EV_CURRENT_STEP_A,
                ev_charging=ev_charging,
            )
            import_over_since = now
            if not grid_on and (paused or not ev_charging):
                notify = True
    elif release_ok:
        import_over_since = None
        import_under_since = import_under_since or now
        restricted = paused or not grid_on or cap_a < target_a
        if restricted and (now - import_under_since).total_seconds() >= wait_s:
            if grid_on and (ev_charging or paused):  # raise while charging, or an un-pause
                last_raise_at = now
            cap_a, paused, grid_on = _release_import_branch(
                cap_a,
                paused,
                grid_on,
                step_a=EV_CURRENT_STEP_A,
                default_a=target_a,
                min_a=EV_CURRENT_MIN_A,
            )
            import_under_since = now
    else:
        import_over_since = None
        import_under_since = None

    if not ev_charging:
        cap_a = min(cap_a, start_a)  # the next session starts soft
        if grid_on and not paused and cap_a >= start_a:
            import_under_since = None  # the wait for a raise starts when charging does

    export_cap = state.export_cap_w
    export_over_since = state.export_over_since
    export_under_since = state.export_under_since

    if max_export_phase_a > trip_a:
        export_under_since = None
        export_over_since = export_over_since or now
        if (now - export_over_since).total_seconds() >= trip_hold_s:
            if export_cap - EXPORT_STEP_W >= EXPORT_MIN_W:
                export_cap -= EXPORT_STEP_W
            else:
                export_cap = EXPORT_MIN_W
                notify = True
            export_over_since = now
    elif max_export_phase_a < release_a:
        export_over_since = None
        export_under_since = export_under_since or now
        if export_cap < default_export_cap_w and (
            now - export_under_since
        ).total_seconds() >= release_hold_s:
            export_cap = min(default_export_cap_w, export_cap + EXPORT_STEP_W)
            export_under_since = now
    else:
        export_over_since = None
        export_under_since = None

    next_state = PhaseGuardState(
        cap_a,
        paused,
        grid_on,
        export_cap,
        import_over_since,
        import_under_since,
        export_over_since,
        export_under_since,
        backoff_s,
        last_raise_at,
        last_trip_at,
        ev_charging,
    )
    return PhaseGuardDecision(cap_a, paused, grid_on, export_cap, notify, next_state)


def branch_currents(
    currents_a: tuple[float | None, ...], powers_w: tuple[float | None, ...]
) -> tuple[float | None, float | None]:
    """Worst import and worst export phase current from per-phase RMS currents (no sign)
    and per-phase active power (+ import, - export). A phase with power >= 0 counts for
    the import branch, a negative one for the export branch; a branch without any phase
    is 0 A. `None` for both when any phase is missing: nothing is guessed."""
    if len(currents_a) != len(powers_w) or not currents_a:
        return None, None
    worst_import, worst_export = 0.0, 0.0
    for current, power in zip(currents_a, powers_w, strict=True):
        if current is None or power is None:
            return None, None
        if power >= 0:
            worst_import = max(worst_import, current)
        else:
            worst_export = max(worst_export, current)
    return worst_import, worst_export
