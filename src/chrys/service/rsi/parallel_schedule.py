# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Deterministic single-day dispatch to identical stations sharing a shift calendar."""

from __future__ import annotations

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


def schedule(stations: int, shifts: tuple[tuple[int, int], ...], jobs: tuple[Job, ...]) -> Result:
    """Dispatch without preemption during half-open shifts, pausing in place across breaks.

    An arrival is eligible immediately. Ties use arrival time, then numeric job ID.
    Free stations choose in index order. Jobs finished exactly at their deadline
    are on time. At the last shift end, unfinished jobs are late only if already due.
    """
    if not _integer(stations, 1, 8):
        raise ValueError("Expected between one and eight stations")
    minutes = _work_minutes(shifts)
    cutoff = minutes[-1] + 1
    unfinished = _index(jobs, cutoff)
    pending = sorted(jobs, key=lambda job: job.arrived, reverse=True)
    ready: list[tuple[int, int, int]] = []
    free = [0] * stations
    completed = [0] * stations
    late: list[int] = []
    remaining = sum(job.duration for job in jobs)

    # Reserve consecutive *working* slots once per dispatch. A long job can
    # span many closed intervals without producing events beyond the 1440 slots.
    for slot, now in enumerate(minutes):
        while pending and pending[-1].arrived <= now:
            job = pending.pop()
            heappush(ready, (job.priority, job.arrived, job.number))
        for station, available in enumerate(free):
            if not ready:
                break
            if available > slot:
                continue
            _, _, number = heappop(ready)
            job = unfinished[number]
            end = slot + job.duration
            free[station] = end
            remaining -= min(job.duration, len(minutes) - slot)
            if end <= len(minutes):
                completed[station] += 1
                del unfinished[number]
                # A job using the final minute before a break finishes at the
                # break's start, even when the station next opens hours later.
                if minutes[end - 1] + 1 > job.due:
                    late.append(number)

    late.extend(job.number for job in unfinished.values() if job.due <= cutoff)
    return Result(tuple(completed), tuple(sorted(late)), tuple(sorted(unfinished)), remaining)
