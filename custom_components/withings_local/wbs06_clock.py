"""Estimate dates for WBS06 records stamped with seconds since power-on."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from difflib import SequenceMatcher
from hashlib import sha256
import json
from typing import NotRequired, TypedDict

from .withings_wpp.measures import MeasureGroup

CLOCK_SET_AFTER = datetime(2020, 1, 1, tzinfo=UTC)


class StoreRecord(TypedDict):
    """A record fingerprint and the date assigned on its first read."""

    fingerprint: str
    measured_at: str
    # Older clock snapshots have estimates but did not send Logbook entries.
    logged: NotRequired[bool]


def _fingerprint(group: MeasureGroup) -> str:
    # Neither the UID nor the weight alone identifies a record. Store a digest
    # of its decoded fields to avoid writing measurement values to HA storage.
    fields = (
        int(group.time.timestamp()),
        group.uid,
        group.user_ids,
        group.attrib,
        sorted((measure.type, measure.value) for measure in group.measures),
    )
    return sha256(json.dumps(fields, separators=(",", ":")).encode()).hexdigest()


def estimate_dates(
    groups: list[MeasureGroup], previous: list[StoreRecord], now: datetime
) -> tuple[list[MeasureGroup], list[StoreRecord], list[MeasureGroup]]:
    """Return dated records, the updated snapshot, and records to log.

    Match the ordered snapshots so identical records can occupy separate positions
    across resets, even if a read misses the point where the clock went backwards.
    Place each run of new unset-clock records relative to the next known date or
    the sync time. A raw clock decrease starts a new period with an unknown gap.
    """
    fingerprints = [_fingerprint(group) for group in groups]
    matcher = SequenceMatcher(
        None, [record["fingerprint"] for record in previous], fingerprints, autojunk=False
    )
    known = {
        new + offset: previous[old + offset]
        for old, new, count in matcher.get_matching_blocks()
        for offset in range(count)
    }
    times = [group.time for group in groups]
    end = now
    next_raw = None
    for index in reversed(range(len(groups))):
        raw = groups[index].time
        if raw >= CLOCK_SET_AFTER:
            measured_at = raw
        elif index in known:
            measured_at = datetime.fromisoformat(known[index]["measured_at"])
        elif next_raw is not None and raw <= next_raw:
            measured_at = end - (next_raw - raw)
        else:
            measured_at = end if index == len(groups) - 1 else end - timedelta(seconds=1)
        times[index] = measured_at
        end = measured_at
        next_raw = raw if raw < CLOCK_SET_AFTER else None

    dated = [replace(group, time=measured_at) for group, measured_at in zip(groups, times, strict=True)]
    snapshot = [
        StoreRecord(fingerprint=fingerprint, measured_at=measured_at.isoformat(), logged=True)
        for fingerprint, measured_at in zip(fingerprints, times, strict=True)
    ]
    unlogged = [
        group for index, group in enumerate(dated)
        if (record := known.get(index)) is None or not record.get("logged")
    ]
    return dated, snapshot, unlogged
