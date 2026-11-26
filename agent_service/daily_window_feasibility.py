"""Offline evidence for one opening interval and one availability interval per candidate."""

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Literal


@dataclass(frozen=True)
class Candidate:
    """Source timestamps with full dates and explicit offsets; None means missing."""

    opens_at: str | None
    closes_at: str | None
    last_entry: str | None
    available_from: str | None
    available_until: str | None


@dataclass(frozen=True)
class Evidence:
    """Original offsets in source; inclusive entry bounds in UTC when feasible.

    shared_time measures opening/availability overlap before applying last_entry.
    It is zero for no positive overlap and None for undetermined inputs.
    """

    source: Candidate
    required_stay: timedelta
    status: Literal["feasible", "infeasible", "undetermined"]
    reason: str
    shared_time: timedelta | None = None
    entry_range_utc: tuple[datetime, datetime] | None = None


_STAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}"
    r"(?::[0-9]{2}(?:\.[0-9]{1,6})?)?"
    r"(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)


def _utc(stamp: str | None) -> datetime:
    if not isinstance(stamp, str) or not _STAMP.fullmatch(stamp) or stamp.endswith("-00:00"):
        raise ValueError("expected a full date and time with a known offset (Z or ±HH:MM)")
    iso_stamp = stamp[:-1] + "+00:00" if stamp.endswith("Z") else stamp
    return datetime.fromisoformat(iso_stamp).astimezone(timezone.utc)


def evaluate(candidate: Candidate, required_stay: timedelta) -> Evidence:
    """Evaluate elapsed time, not wall-clock time, without inferring dates or zones.

    Entry at the opening, availability start, or last-entry cutoff is allowed;
    exit exactly at closing or availability end is allowed. Overnight endpoints
    need their actual dates. Reversed intervals or unclear inputs are undetermined.
    """
    zero = timedelta(0)
    if not isinstance(required_stay, timedelta) or required_stay <= zero:
        return Evidence(candidate, required_stay, "undetermined", "required_stay must be positive")

    instants = {}
    for field in ("opens_at", "closes_at", "last_entry", "available_from", "available_until"):
        try:
            instants[field] = _utc(getattr(candidate, field))
        except (ValueError, OverflowError) as error:
            return Evidence(candidate, required_stay, "undetermined", f"{field}: {error}")

    opens_at, closes_at = instants["opens_at"], instants["closes_at"]
    available_from, available_until = instants["available_from"], instants["available_until"]
    if closes_at < opens_at:
        return Evidence(candidate, required_stay, "undetermined", "closes_at is before opens_at")
    if available_until < available_from:
        return Evidence(candidate, required_stay, "undetermined", "available_until is before available_from")

    earliest = max(opens_at, available_from)
    end = min(closes_at, available_until)
    shared_time = max(zero, end - earliest)
    if shared_time == zero:
        return Evidence(candidate, required_stay, "infeasible", "no positive overlap", shared_time)
    if shared_time < required_stay:
        reason = f"overlap is {shared_time}, shorter than required stay of {required_stay}"
        return Evidence(candidate, required_stay, "infeasible", reason, shared_time)

    cutoff = instants["last_entry"]
    latest = min(cutoff, end - required_stay)
    if latest < earliest:
        reason = f"last entry ({cutoff.isoformat()}) is before overlap start ({earliest.isoformat()})"
        return Evidence(candidate, required_stay, "infeasible", reason, shared_time)
    return Evidence(
        candidate, required_stay, "feasible",
        "any entry in the inclusive UTC range fits the full stay",
        shared_time, (earliest, latest),
    )
