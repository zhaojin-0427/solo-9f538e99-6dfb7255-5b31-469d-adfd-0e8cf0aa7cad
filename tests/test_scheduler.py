"""Unit tests for the backtracking scheduler."""
from __future__ import annotations

import pytest

from app.scheduler import Infeasible, Interval, Job, solve


def job(oid, exit, entry, dur, crew, forced=False, forced_start=None):
    return Job(
        order_id=oid,
        exit_sec=exit,
        next_entry_sec=entry,
        duration=dur,
        eligible_crew=tuple(crew),
        forced=forced,
        forced_start=forced_start,
    )


def assert_placement_valid(placements, jobs, fixed):
    by_id = {j.order_id: j for j in jobs}
    seen = set()
    per_crew: dict[str, list] = {}
    for p in placements:
        j = by_id[p.job.order_id]
        assert p.start >= j.exit_sec
        assert p.end <= j.next_entry_sec
        assert p.crew_id in j.eligible_crew
        if j.forced:
            assert p.start == j.forced_start
        assert p.job.order_id not in seen
        seen.add(p.job.order_id)
        per_crew.setdefault(p.crew_id, []).append((p.start, p.end))
    assert seen == {j.order_id for j in jobs}
    for crew_id, ivs in per_crew.items():
        ivs.sort()
        for (s1, e1), (s2, e2) in zip(ivs, ivs[1:]):
            assert e1 <= s2
        for s, e in ivs:
            for f in fixed:
                if f.crew_id == crew_id:
                    assert not (s < f.end and f.start < e)


def test_simple_two_jobs_one_crew():
    jobs = [job("o1", 0, 20, 5, ["c1"]), job("o2", 0, 20, 5, ["c1"])]
    placements = solve(jobs, [], ("c1",))
    assert_placement_valid(placements, jobs, [])
    starts = sorted(p.start for p in placements)
    assert starts == [0, 5]


def test_release_times_respected():
    jobs = [job("o1", 10, 30, 5, ["c1"]), job("o2", 0, 30, 5, ["c1"])]
    placements = solve(jobs, [], ("c1",))
    assert_placement_valid(placements, jobs, [])
    by_order = {p.job.order_id: p for p in placements}
    assert by_order["o1"].start >= 10
    assert by_order["o2"].start >= 0


def test_infeasible_window_too_tight():
    with pytest.raises(Infeasible) as exc:
        solve([job("o1", 0, 4, 5, ["c1"])], [], ("c1",))
    assert exc.value.code == "ORDER_INFEASIBLE"


def test_no_eligible_crew():
    with pytest.raises(Infeasible) as exc:
        solve([job("o1", 0, 10, 2, [])], [], ("c1",))
    assert exc.value.code == "ORDER_INFEASIBLE"


def test_overloaded_single_crew():
    # 3 jobs of 8s in a 20s window on one crew -> impossible.
    jobs = [job(f"o{i}", 0, 20, 8, ["c1"]) for i in range(3)]
    with pytest.raises(Infeasible) as exc:
        solve(jobs, [], ("c1",))
    assert exc.value.code == "NO_FEASIBLE_SCHEDULE"
    assert exc.value.reasons  # explanation present


def test_two_crew_relieves_overload():
    jobs = [job(f"o{i}", 0, 20, 8, ["c1", "c2"]) for i in range(3)]
    placements = solve(jobs, [], ("c1", "c2"))
    assert_placement_valid(placements, jobs, [])
    used = {p.crew_id for p in placements}
    assert used == {"c1", "c2"}


def test_fixed_interval_blocks_and_reroutes():
    fixed = [Interval("c1", 0, 10)]
    jobs = [
        job("o1", 0, 20, 5, ["c1", "c2"]),
        job("o2", 0, 20, 5, ["c1", "c2"]),
        job("o3", 0, 20, 5, ["c1", "c2"]),
    ]
    placements = solve(jobs, fixed, ("c1", "c2"))
    assert_placement_valid(placements, jobs, fixed)
    # o on c1 cannot start before 10.
    for p in placements:
        if p.crew_id == "c1":
            assert p.start >= 10


def test_forced_job_must_start_at_forced_time():
    fixed = [Interval("c1", 5, 10)]
    jobs = [
        job("o1", 5, 20, 3, ["c1"], forced=True, forced_start=5),
        job("o2", 0, 20, 4, ["c1", "c2"]),
    ]
    with pytest.raises(Infeasible) as exc:
        solve(jobs, fixed, ("c1", "c2"))
    assert exc.value.code == "CLAIMED_ORDER_BLOCKED"


def test_forced_job_reroutes_to_free_crew():
    fixed = [Interval("c1", 5, 10)]
    jobs = [
        job("o1", 5, 20, 3, ["c1", "c2"], forced=True, forced_start=5),
        job("o2", 0, 20, 4, ["c1", "c2"]),
    ]
    placements = solve(jobs, fixed, ("c1", "c2"))
    assert_placement_valid(placements, jobs, fixed)
    forced = next(p for p in placements if p.job.order_id == "o1")
    assert forced.start == 5
    assert forced.crew_id == "c2"


def test_forced_start_can_lag_exit_time():
    # Claim happens at clock 8 though the actor exited at 5.
    jobs = [job("o1", 5, 20, 3, ["c1"], forced=True, forced_start=8)]
    placements = solve(jobs, [], ("c1",))
    assert placements[0].start == 8
    assert placements[0].end == 11


def test_max_scale_12_jobs_3_crew():
    # 12 jobs * 4s = 48s of work on 3 crew; tight but feasible within 20s each
    # windows when spread across crew and staggered release times.
    jobs = []
    for i in range(12):
        jobs.append(job(f"o{i:02d}", (i % 4) * 4, 60, 4, ["c1", "c2", "c3"]))
    placements = solve(jobs, [], ("c1", "c2", "c3"))
    assert_placement_valid(placements, jobs, [])


def test_deadline_force_ordering():
    # Urgent job must be scheduled first even though another is released earlier.
    jobs = [
        job("urgent", 0, 6, 5, ["c1"]),
        job("relaxed", 0, 30, 5, ["c1"]),
    ]
    placements = solve(jobs, [], ("c1",))
    by_order = {p.job.order_id: p for p in placements}
    assert by_order["urgent"].start == 0
    assert by_order["relaxed"].start == 5


def test_backtracking_recovers_from_bad_first_choice():
    # c1-only urgent job forces the flexible job onto c2.
    jobs = [
        job("flex", 0, 30, 6, ["c1", "c2"]),
        job("only-c1", 2, 10, 5, ["c1"]),
    ]
    placements = solve(jobs, [], ("c1", "c2"))
    assert_placement_valid(placements, jobs, [])
    by_order = {p.job.order_id: p for p in placements}
    assert by_order["only-c1"].crew_id == "c1"
    assert by_order["flex"].crew_id == "c2"
