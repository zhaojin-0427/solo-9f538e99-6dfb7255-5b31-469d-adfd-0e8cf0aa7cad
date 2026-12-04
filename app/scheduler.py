"""Feasibility solver for quick-change dispatch.

Model
-----
* Each wardrobe staff member is a "machine" that can process at most one
  order at any instant (closed-open intervals ``[start, end)``).
* Each order is a unit-duration job that

  - cannot start before the actor has left the stage (``exit_sec``);
  - must finish no later than the actor's next entrance (``next_entry_sec``),
    i.e. ``start + duration <= next_entry_sec``;
  - can only be handled by its listed eligible staff.

Already dispatched orders are passed in as *fixed intervals*: they keep
occupying their staff member with the original duration until an early
completion is reported (the service layer removes/shrinks the interval then).

At most 12 jobs and 3 machines per round, so a DFS backtracking search with
the MRV (most-constrained-job-first) heuristic is more than fast enough and is
complete for this problem: jobs are placed at the earliest feasible slot of
each eligible staff member, because starting a job later can never help with
either its own deadline or the deadlines of other jobs.
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Interval:
    """A closed-open time interval [start, end) on one staff member."""

    crew_id: str
    start: int
    end: int

    def overlaps(self, start: int, end: int) -> bool:
        return start < self.end and self.start < end


@dataclass
class Job:
    order_id: str
    exit_sec: int          # earliest allowed start
    next_entry_sec: int    # latest allowed end
    duration: int
    eligible_crew: tuple[str, ...]
    forced: bool = False   # the order being claimed: must start exactly at forced_start
    forced_start: int | None = None


@dataclass
class JobPlacement:
    job: Job
    crew_id: str
    start: int

    @property
    def end(self) -> int:
        return self.start + self.job.duration


class Infeasible(Exception):
    """Raised when no feasible schedule exists.

    ``code`` is a stable machine-readable reason code and ``reasons`` carries
    per-order human-readable details when available.
    """

    def __init__(self, code: str, message: str, reasons: list[str] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.reasons = reasons or []


def _earliest_slot(
    busy: list[Interval], start_after: int, duration: int, deadline: int
) -> int | None:
    """Earliest start >= ``start_after`` that fits ``duration`` before deadline."""

    t = start_after
    while True:
        if t + duration > deadline:
            return None
        blocked = next(
            (iv for iv in busy if iv.overlaps(t, t + duration)),
            None,
        )
        if blocked is None:
            return t
        # Jump past the blocking interval and try again.
        t = blocked.end


def _prechecks(jobs: list[Job]) -> None:
    reasons: list[str] = []
    for job in jobs:
        if job.duration <= 0:
            reasons.append(
                f"order {job.order_id}: duration must be positive (got {job.duration})"
            )
            continue
        if job.exit_sec + job.duration > job.next_entry_sec:
            reasons.append(
                f"order {job.order_id}: needs {job.duration}s between exit "
                f"{job.exit_sec} and next entry {job.next_entry_sec}, "
                f"only {job.next_entry_sec - job.exit_sec}s available"
            )
        if not job.eligible_crew:
            reasons.append(f"order {job.order_id}: no eligible wardrobe staff listed")
    if reasons:
        raise Infeasible("ORDER_INFEASIBLE", "some orders cannot fit their own time window", reasons)


def solve(
    jobs: list[Job],
    fixed: list[Interval],
    crew_ids: tuple[str, ...],
) -> list[JobPlacement]:
    """Return a feasible placement for every job or raise :class:`Infeasible`.

    ``fixed`` intervals represent orders already dispatched/in progress and
    always occupy their staff member. Intervals of the returned placement for
    fixed (already dispatched) jobs are not included: they are already known.
    """

    _prechecks(jobs)

    # Per-staff busy intervals, kept sorted by start.
    busy: dict[str, list[Interval]] = {c: [] for c in crew_ids}
    for iv in fixed:
        if iv.crew_id not in busy:
            raise Infeasible(
                "UNKNOWN_CREW",
                f"fixed interval references unknown staff member {iv.crew_id}",
            )
        busy[iv.crew_id].append(iv)
    for ivs in busy.values():
        ivs.sort(key=lambda iv: iv.start)

    placements: dict[str, JobPlacement] = {}
    remaining: dict[str, Job] = {j.order_id: j for j in jobs}

    # 1) Forced jobs (the order being claimed) must start exactly at their
    #    forced_start (the current performance clock at claim time).
    for job in list(remaining.values()):
        if not job.forced:
            continue
        assert job.forced_start is not None
        # A forced job may have several eligible staff; try each at the fixed start.
        chosen: tuple[str, int] | None = None
        for crew_id in job.eligible_crew:
            iv = Interval(
                crew_id, job.forced_start, job.forced_start + job.duration
            )
            if not any(iv.overlaps(b.start, b.end) for b in busy[crew_id]):
                chosen = (crew_id, job.forced_start)
                break
        if chosen is None:
            raise Infeasible(
                "CLAIMED_ORDER_BLOCKED",
                f"order {job.order_id} cannot start at second {job.forced_start}: "
                "all eligible staff are occupied then",
                [
                    f"order {job.order_id}: every eligible staff member is busy at "
                    f"second {job.forced_start}"
                ],
            )
        crew_id, start = chosen
        busy[crew_id].append(Interval(crew_id, start, start + job.duration))
        busy[crew_id].sort(key=lambda iv: iv.start)
        placements[job.order_id] = JobPlacement(job, crew_id, start)
        del remaining[job.order_id]

    # 2) DFS over the remaining jobs, MRV: branch on the job with fewest
    #    feasible (crew, start) options first.
    def options_for(job: Job) -> list[tuple[str, int]]:
        opts: list[tuple[str, int]] = []
        for crew_id in job.eligible_crew:
            start = _earliest_slot(
                busy[crew_id], job.exit_sec, job.duration, job.next_entry_sec
            )
            if start is not None:
                opts.append((crew_id, start))
        return opts

    def dfs() -> bool:
        if not remaining:
            return True
        # Pick the unplaced job with the fewest placement options (MRV).
        chosen_job: Job | None = None
        chosen_opts: list[tuple[str, int]] | None = None
        for job in sorted(remaining.values(), key=lambda j: (j.next_entry_sec, j.order_id)):
            opts = options_for(job)
            if not opts:
                return False
            if chosen_opts is None or len(opts) < len(chosen_opts):
                chosen_job, chosen_opts = job, opts
                if len(opts) == 1:
                    break
        assert chosen_job is not None and chosen_opts is not None

        # Deterministic order: earliest start, then crew id.
        chosen_opts.sort(key=lambda o: (o[1], o[0]))
        for crew_id, start in chosen_opts:
            end = start + chosen_job.duration
            iv = Interval(crew_id, start, end)
            # Re-check because busy lists may have changed while building opts.
            if any(iv.overlaps(b.start, b.end) for b in busy[crew_id]):
                continue
            busy[crew_id].append(iv)
            busy[crew_id].sort(key=lambda x: x.start)
            placements[chosen_job.order_id] = JobPlacement(chosen_job, crew_id, start)
            del remaining[chosen_job.order_id]
            if dfs():
                return True
            # Backtrack.
            remaining[chosen_job.order_id] = chosen_job
            del placements[chosen_job.order_id]
            busy[crew_id].remove(iv)
            busy[crew_id].sort(key=lambda x: x.start)
        return False

    if not dfs():
        reasons = _explain_failure(list(remaining.values()), busy)
        raise Infeasible(
            "NO_FEASIBLE_SCHEDULE",
            "the claimed order and the remaining orders cannot all be completed on time",
            reasons,
        )

    return [placements[j.order_id] for j in jobs if j.order_id in placements]


def _explain_failure(
    jobs: list[Job], busy: dict[str, list[Interval]]
) -> list[str]:
    """Best-effort human-readable explanation of why scheduling failed."""

    reasons: list[str] = []
    for job in sorted(jobs, key=lambda j: (j.next_entry_sec, j.order_id)):
        blocked_crew = []
        for crew_id in job.eligible_crew:
            start = _earliest_slot(
                busy[crew_id], job.exit_sec, job.duration, job.next_entry_sec
            )
            if start is None:
                blockers = [
                    iv
                    for iv in busy[crew_id]
                    if iv.overlaps(job.exit_sec, job.next_entry_sec)
                ]
                blocked_crew.append(
                    f"{crew_id} (busy {', '.join(f'[{b.start},{b.end})' for b in blockers)})"
                )
        if blocked_crew:
            reasons.append(
                f"order {job.order_id}: window [{job.exit_sec}, {job.next_entry_sec}], "
                f"needs {job.duration}s, no free slot on "
                + "; ".join(blocked_crew)
            )
        else:
            reasons.append(
                f"order {job.order_id}: cannot be co-scheduled with the other pending orders"
            )
    return reasons
