# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Deterministic single-day dispatch to identical stations sharing a shift calendar."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from heapq import heappop, heappush

_DAY = 24 * 60
_MAX_JOBS = 4096
_MAX_NUMBER = 999_999_999


@dataclass(frozen=True, slots=True)
class Job:
    """Times are minutes from midnight. Lower priority numbers are served first."""

    number: int
    arrived: int
    priority: int
    duration: int
    due: int


@dataclass(frozen=True, slots=True)
class Result:
    """Counts in station order, sorted job numbers, and unfinished person-minutes."""

    completed: tuple[int, ...]
    late: tuple[int, ...]
    unfinished: tuple[int, ...]
    remaining: int


def _integer(value: int, minimum: int, maximum: int) -> bool:
    return type(value) is int and minimum <= value <= maximum


def _work_minutes(shifts: tuple[tuple[int, int], ...]) -> list[int]:
    if not isinstance(shifts, tuple) or not 1 <= len(shifts) <= _DAY:
        raise ValueError("Expected a nonempty single-day shift calendar")
    minutes: list[int] = []
    previous_end = 0
    for shift in shifts:
        if not isinstance(shift, tuple) or len(shift) != 2:
            raise ValueError("Expected a start and end for every shift")
        start, end = shift
        if not _integer(start, previous_end, _DAY - 1) or not _integer(end, start + 1, _DAY):
            raise ValueError("Shifts must be ordered, nonempty and non-overlapping within one day")
        minutes.extend(range(start, end))
        previous_end = end
    return minutes


def _index(jobs: tuple[Job, ...], cutoff: int) -> dict[int, Job]:
    if not isinstance(jobs, tuple) or len(jobs) > _MAX_JOBS:
        raise ValueError("Expected at most 4096 jobs")
    indexed: dict[int, Job] = {}
    for job in jobs:
        if not isinstance(job, Job) or not _integer(job.number, 0, _MAX_NUMBER) or job.number in indexed:
            raise ValueError("Expected a unique nonnegative job number of at most nine digits")
        if not _integer(job.arrived, 0, cutoff) or not _integer(job.due, job.arrived, _DAY):
            raise ValueError("Expected arrival by closing time and a same-day deadline at or after arrival")
        if not _integer(job.priority, 0, _MAX_NUMBER) or not _integer(job.duration, 1, _MAX_NUMBER):
            raise ValueError("Expected a nonnegative priority and positive duration of at most nine digits")
        indexed[job.number] = job
    return indexed


def _assignments(stations: int, minutes: list[int], jobs: tuple[Job, ...]) -> Iterator[tuple[int, int, Job]]:
    """Yield the station, first working slot and job. Deadlines never influence assignment."""
    pending = sorted(jobs, key=lambda job: job.arrived, reverse=True)
    ready: list[tuple[int, int, int, Job]] = []
    free = [0] * stations
    # Reserve consecutive *working* slots once per dispatch. A long job can
    # span many closed intervals without producing events beyond the 1440 slots.
    for slot, now in enumerate(minutes):
        while pending and pending[-1].arrived <= now:
            job = pending.pop()
            heappush(ready, (job.priority, job.arrived, job.number, job))
        for station, available in enumerate(free):
            if not ready:
                break
            if available > slot:
                continue
            # Job numbers are unique, so the heap never has to compare Job instances.
            _, _, _, job = heappop(ready)
            free[station] = slot + job.duration
            yield station, slot, job


def schedule(
    stations: int, shifts: tuple[tuple[int, int], ...], jobs: tuple[Job, ...], *, unfinished_late: bool = False
) -> Result:
    """Dispatch without preemption during half-open shifts, pausing in place across breaks.

    An arrival is eligible immediately. Ties use arrival time, then numeric job ID.
    Free stations choose in index order. Jobs finished exactly at their deadline
    are on time. By default, only unfinished jobs due by closing are late. Set
    ``unfinished_late`` to count every unfinished job as late instead.
    """
    if type(unfinished_late) is not bool:
        raise ValueError("Expected a boolean unfinished-job policy")
    if not _integer(stations, 1, 8):
        raise ValueError("Expected between one and eight stations")
    minutes = _work_minutes(shifts)
    cutoff = minutes[-1] + 1
    unfinished = _index(jobs, cutoff)
    completed = [0] * stations
    late: list[int] = []
    remaining = sum(job.duration for job in jobs)

    for station, slot, job in _assignments(stations, minutes, jobs):
        end = slot + job.duration
        remaining -= min(job.duration, len(minutes) - slot)
        if end <= len(minutes):
            completed[station] += 1
            del unfinished[job.number]
            # At a break the completion time is the start of the break,
            # even if the station next opens hours later.
            if minutes[end - 1] + 1 > job.due:
                late.append(job.number)

    late.extend(job.number for job in unfinished.values() if unfinished_late or job.due <= cutoff)
    return Result(tuple(completed), tuple(sorted(late)), tuple(sorted(unfinished)), remaining)
