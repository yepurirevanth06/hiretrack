"""Years of experience, computed in code from the dates the model extracted.

Asking an LLM to add up date ranges goes wrong in two ways: it doesn't know
today's date (so "2021 to present" can't be measured), and arithmetic isn't
what language models are reliable at. The evals showed both: an average error
of 2.4 years. So the model now only reads dates off the page, and this module
does the math, the same way every time.
"""

import re
from collections.abc import Iterable
from datetime import date
from typing import Any

_YEAR_MONTH = re.compile(r"^\s*(\d{4})(?:-(\d{1,2}))?")
_PRESENT = {"present", "current", "now", "today", "ongoing"}


def _month_index(value: str, *, is_end: bool) -> int | None:
    """'2021-03' -> a month counter. A bare year covers the whole year: it
    starts in January, and as an end date it runs through December, so
    '2019 to 2021' counts as 3 years."""
    match = _YEAR_MONTH.match(value)
    if not match:
        return None
    year = int(match.group(1))
    if not match.group(2):
        return year * 12 + 12 if is_end else year * 12
    month = int(match.group(2))
    if not 1 <= month <= 12:
        return None
    return year * 12 + (month - 1)


def _period(job: Any, today_index: int) -> tuple[int, int] | None:
    start_raw = (
        getattr(job, "start", None) if not isinstance(job, dict) else job.get("start")
    )
    end_raw = getattr(job, "end", None) if not isinstance(job, dict) else job.get("end")
    if not start_raw:
        return None
    start = _month_index(start_raw, is_end=False)
    if start is None or start > today_index:
        return None
    if end_raw is None or str(end_raw).strip().lower() in _PRESENT:
        end = today_index
    else:
        end = _month_index(str(end_raw), is_end=True)
        if end is None:
            return None
    end = min(end, today_index)  # a typo can't put a job in the future
    return (start, end) if end > start else None


def total_years(experience: Iterable[Any], today: date) -> float | None:
    """Total years across all jobs, counting overlapping periods once (two
    part-time jobs at the same time are not double the experience). None when
    no job has a usable start date, so the caller can fall back."""
    today_index = today.year * 12 + (today.month - 1)
    periods = sorted(p for job in experience if (p := _period(job, today_index)))
    if not periods:
        return None

    months = 0
    current_start, current_end = periods[0]
    for start, end in periods[1:]:
        if start <= current_end:  # overlaps the current block: extend it
            current_end = max(current_end, end)
        else:
            months += current_end - current_start
            current_start, current_end = start, end
    months += current_end - current_start
    return round(months / 12, 1)
