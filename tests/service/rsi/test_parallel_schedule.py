# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Check the single-day dispatcher against manual schedules and a wall-clock simulation."""

from __future__ import annotations

from itertools import permutations
from random import Random

import pytest

from chrys.service.rsi.parallel_schedule import Job, Result, schedule


def test_arrivals_during_a_break_at_reopening_and_at_cutoff() -> None:
    jobs = (
        Job(1, 0, 2, 3, 3),
        Job(5, 2, 2, 1, 10),
        Job(3, 3, 1, 1, 8),
        Job(4, 5, 0, 1, 6),
        Job(2, 6, 0, 2, 9),
        Job(6, 9, 0, 1, 9),
    )
    # Job 1 finishes exactly at the break. At reopening, serve 4 before 2
    # using their real arrival times. Unstarted job 5 is not overdue yet.
    assert schedule(1, ((0, 3), (6, 9)), jobs) == Result((3,), (3, 4, 6), (3, 5, 6), 3)


def test_closing_policy_changes_only_unfinished_jobs_due_after_closing() -> None:
    jobs = (Job(1, 0, 0, 2, 2), Job(2, 0, 1, 4, 8), Job(3, 3, 0, 1, 3), Job(4, 3, 1, 2, 5))
    assert schedule(1, ((0, 3),), jobs) == Result((1,), (3,), (2, 3, 4), 6)
    assert schedule(1, ((0, 3),), jobs, unfinished_late=True) == Result((1,), (2, 3, 4), (2, 3, 4), 6)


@pytest.mark.parametrize("policy", [0, 1, "false", None])
def test_non_boolean_closing_policy(policy) -> None:
    with pytest.raises(ValueError):
        schedule(1, ((0, 3),), (), unfinished_late=policy)


def test_work_spans_several_breaks_without_losing_the_station() -> None:
    jobs = (
        Job(1, 10, 3, 6, 31),
        Job(2, 11, 0, 1, 12),
        Job(3, 12, 2, 4, 31),
        Job(4, 13, 0, 2, 33),
        Job(5, 20, 0, 3, 50),
        Job(6, 31, 0, 1, 32),
    )
    # Both long jobs finish at 31. The first station finishes 4 exactly at
    # closing. One minute remains for 5, plus one minute for unstarted 6.
    assert schedule(2, ((10, 13), (20, 22), (30, 33)), jobs) == Result((2, 2), (6,), (5, 6), 2)


def test_numeric_tie_break_priority_and_arrival_are_independent_of_input_order() -> None:
    jobs = (Job(10, 0, 1, 2, 2), Job(2, 0, 1, 1, 1), Job(1, 1, 0, 1, 2), Job(3, 2, 1, 1, 4))
    for order in permutations(jobs):
        assert schedule(1, ((0, 4),), order) == Result((3,), (3, 10), (3,), 1)


def test_lowest_free_station_gets_first_choice_after_an_idle_period() -> None:
    jobs = (Job(4, 0, 2, 1, 1), Job(8, 3, 1, 2, 5), Job(5, 3, 1, 1, 4), Job(7, 5, 1, 1, 6))
    assert schedule(3, ((0, 3), (3, 6)), jobs) == Result((3, 1, 0), (), (), 0)
    assert schedule(3, ((0, 6),), ()) == Result((0, 0, 0), (), (), 0)


def test_day_end_and_large_workload_do_not_extend_the_simulation() -> None:
    assert schedule(1, ((1438, 1440),), (Job(0, 0, 0, 2, 1440),)) == Result((1,), (), (), 0)
    ids = tuple(range(4096))
    jobs = tuple(Job(n, 0, 0, 999_999_999, 1440) for n in ids)
    shifts = tuple((n, n + 1) for n in range(1440))
    assert schedule(8, shifts, jobs) == Result((0,) * 8, ids, ids, len(ids) * 999_999_999 - 8 * 1440)
    with pytest.raises(ValueError):
        schedule(8, shifts, (*jobs, Job(4096, 0, 0, 1, 2)))


@pytest.mark.parametrize("stations", [False, True, 1.0, 0, -1, 9])
def test_invalid_station_count(stations) -> None:
    with pytest.raises(ValueError):
        schedule(stations, ((1, 3),), ())


@pytest.mark.parametrize(
    "shifts",
    [
        (),
        ((0, 1, 2),),
        ((False, 3),),
        ((0, 1.0),),
        ((-1, 10),),
        ((1, 1),),
        ((3, 2),),
        ((0, 1441),),
        ((2, 4), (3, 5)),
        ((5, 7), (1, 4)),
        (None,),
        None,
    ],
)
def test_invalid_calendar(shifts) -> None:
    with pytest.raises(ValueError):
        schedule(2, shifts, ())


@pytest.mark.parametrize(
    "jobs",
    [
        (Job(1, 0, 1, 1, 3), Job(1, 1, 0, 5, 4)),
        (Job(-1, 0, 0, 2, 3),),
        (Job(1, -1, 0, 2, 3),),
        (Job(1, 4, 0, 2, 5),),
        (Job(1, 0, -1, 2, 3),),
        (Job(1, 0, 0, 0, 3),),
        (Job(1, 0, 0, 1_000_000_000, 3),),
        (Job(1, 2, 0, 1, 1),),
        (Job(1, 0, 0, 2, 1441),),
        (Job(True, 0, 0, 2, 3),),
        (Job(1, False, 0, 2, 3),),
        (Job(1, 0, False, 2, 3),),
        (Job(1, 0, 0, True, 3),),
        (Job(1, 0, 0, 2, 3.0),),
        (None,),
        None,
    ],
)
def test_invalid_jobs(jobs) -> None:
    with pytest.raises(ValueError):
        schedule(2, ((0, 3),), jobs)


def _simulate(stations: int, shifts: tuple[tuple[int, int], ...], jobs: tuple[Job, ...]) -> Result:
    """Walk real minutes and decrement active jobs, including interrupted shifts."""
    cutoff = shifts[-1][1]
    pending = set(jobs)
    residual = {job.number: job.duration for job in jobs}
    active: list[Job | None] = [None] * stations
    done = [0] * stations
    late = []
    for now in range(cutoff):
        if not any(start <= now < end for start, end in shifts):
            continue
        for i, task in enumerate(active):
            if task is None:
                ready = [job for job in pending if job.arrived <= now]
                if not ready:
                    continue
                task = min(ready, key=lambda job: (job.priority, job.arrived, job.number))
                pending.remove(task)
                active[i] = task
            residual[task.number] -= 1
            if not residual[task.number]:
                active[i] = None
                done[i] += 1
                if now + 1 > task.due:
                    late.append(task.number)
    unfinished = [job for job in jobs if residual[job.number]]
    late.extend(job.number for job in unfinished if job.due <= cutoff)
    return Result(tuple(done), tuple(sorted(late)), tuple(sorted(j.number for j in unfinished)), sum(residual.values()))


def test_randomized_against_minute_by_minute_simulation() -> None:
    rng = Random(393474)
    for _ in range(500):
        stations = rng.randint(1, 8)
        boundaries = sorted(rng.sample(range(101), 2 * rng.randint(1, 8)))
        shifts = tuple(zip(boundaries[::2], boundaries[1::2], strict=True))
        jobs = []
        for number in rng.sample(range(900), rng.randint(0, 48)):
            arrived = rng.randint(0, boundaries[-1])
            jobs.append(Job(number, arrived, rng.randrange(4), rng.randint(1, 25), rng.randint(arrived, 110)))
        inputs = (stations, shifts, tuple(jobs))
        assert schedule(*inputs) == _simulate(*inputs), inputs
