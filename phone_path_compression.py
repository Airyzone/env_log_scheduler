"""Adaptive compression for historical phone location records.

The output is intentionally not a fixed one-point-per-ten-minutes sample.
Stationary records can be sparse, while movement, beacon changes, and turns
are retained by the legacy policy. GPS-first preview keeps Beacon metadata
without using individual scan changes as GPS anchors.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
import math
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple


Record = Dict[str, Any]


@dataclass(frozen=True)
class CompressionPolicy:
    """Thresholds for adaptive historical path compression."""

    movement_distance_meters: float = 25.0
    turn_min_distance_meters: float = 10.0
    turn_angle_degrees: float = 45.0
    moving_interval: timedelta = timedelta(minutes=10)
    stationary_interval: timedelta = timedelta(minutes=30)
    beacon_changes_create_anchors: bool = True
    hybrid_gps_windows: bool = False


def normalize_beacon_ids(value: Any) -> Tuple[str, ...]:
    """Normalize legacy string/list beacon values into stable unique IDs."""

    values: List[Any]
    if value is None:
        values = []
    elif isinstance(value, str):
        values = value.split(",")
    elif isinstance(value, (list, tuple, set)):
        values = list(value)
    else:
        values = [value]

    normalized: Set[str] = set()
    for item in values:
        if item is None:
            continue
        if isinstance(item, str):
            normalized.update(
                part.strip() for part in item.split(",") if part.strip()
            )
        else:
            text = str(item).strip()
            if text:
                normalized.add(text)
    return tuple(sorted(normalized))


def _coordinate(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def normalize_record(record: Record) -> Optional[Record]:
    """Return only the fields needed by the compressor, or skip invalid data."""

    uuid = str(record.get("uuid") or "").strip()
    timestamp = record.get("datetime")
    lat = _coordinate(record.get("lat"))
    lon = _coordinate(record.get("lon"))
    if (
        not uuid
        or not isinstance(timestamp, datetime)
        or lat is None
        or lon is None
        or lat == 0.0
        or lon == 0.0
    ):
        return None

    return {
        "_id": record.get("_id"),
        "uuid": uuid,
        "datetime": timestamp,
        "lat": lat,
        "lon": lon,
        "beacons": normalize_beacon_ids(record.get("beacon_id"))
        + normalize_beacon_ids(record.get("beacon_ids")),
    }


def haversine_meters(first: Record, second: Record) -> float:
    radius = 6_371_000.0
    first_lat = math.radians(first["lat"])
    second_lat = math.radians(second["lat"])
    delta_lat = math.radians(second["lat"] - first["lat"])
    delta_lon = math.radians(second["lon"] - first["lon"])
    value = (
        math.sin(delta_lat / 2) ** 2
        + math.cos(first_lat)
        * math.cos(second_lat)
        * math.sin(delta_lon / 2) ** 2
    )
    return radius * 2 * math.atan2(math.sqrt(value), math.sqrt(1 - value))


def bearing_degrees(first: Record, second: Record) -> Optional[float]:
    """Return the initial bearing, or None when the points are coincident."""

    first_lat = math.radians(first["lat"])
    second_lat = math.radians(second["lat"])
    delta_lon = math.radians(second["lon"] - first["lon"])
    if abs(delta_lon) < 1e-12 and abs(second["lat"] - first["lat"]) < 1e-12:
        return None

    y = math.sin(delta_lon) * math.cos(second_lat)
    x = (
        math.cos(first_lat) * math.sin(second_lat)
        - math.sin(first_lat) * math.cos(second_lat) * math.cos(delta_lon)
    )
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def angle_difference(first: float, second: float) -> float:
    return abs((second - first + 180.0) % 360.0 - 180.0)


class AdaptivePhonePathCompressor:
    """Compress one UUID's time-ordered records without fixed resampling."""

    def __init__(self, policy: Optional[CompressionPolicy] = None) -> None:
        self.policy = policy or CompressionPolicy()
        self._uuid: Optional[str] = None
        self._last_raw: Optional[Record] = None
        self._previous_raw: Optional[Record] = None
        self._last_kept: Optional[Record] = None
        self._pending_start: Optional[Record] = None
        self._pending_count = 0
        self._pending_beacons: Set[str] = set()
        self._pending_hours: Dict[datetime, int] = {}
        self._pending_ids: List[Any] = []
        self._pending_sightings: Dict[str, Tuple[datetime, datetime, int]] = {}
        self._pending_first_owned_at: Optional[datetime] = None
        self._pending_max_gap = timedelta(0)

    def add(self, record: Record, *, force_anchor: bool = False) -> Optional[Record]:
        current = normalize_record(record)
        if current is None:
            return None

        if self._uuid is not None and current["uuid"] != self._uuid:
            raise ValueError("AdaptivePhonePathCompressor accepts one UUID at a time")
        self._uuid = current["uuid"]

        if self._last_raw is not None and current["datetime"] < self._last_raw[
            "datetime"
        ]:
            raise ValueError("phone records must be sorted by datetime")

        self._pending_beacons.update(current["beacons"])
        if not self.policy.beacon_changes_create_anchors:
            # These describe actual observations owned by this segment, not a
            # continuous contact. The preceding GPS anchor is not counted again.
            timestamp = current["datetime"]
            if self._pending_first_owned_at is None:
                self._pending_first_owned_at = timestamp
            if self._last_raw is not None:
                self._pending_max_gap = max(
                    self._pending_max_gap, timestamp - self._last_raw["datetime"]
                )
            for beacon in set(current["beacons"]):
                first, _, count = self._pending_sightings.get(
                    beacon, (timestamp, timestamp, 0)
                )
                self._pending_sightings[beacon] = (first, timestamp, count + 1)
        hour = current["datetime"].replace(minute=0, second=0, microsecond=0)
        self._pending_hours[hour] = self._pending_hours.get(hour, 0) + 1
        self._pending_ids.append(current.get("_id"))
        if self._last_kept is None:
            self._last_raw = current
            self._last_kept = current
            self._pending_start = current
            self._pending_count = 1
            output = self._make_output(current)
            self._reset_pending(current)
            return output

        self._pending_count += 1
        should_keep = force_anchor or self._should_keep(current)
        self._previous_raw = self._last_raw
        self._last_raw = current
        if not should_keep:
            return None

        output = self._make_output(current)
        self._last_kept = current
        self._reset_pending(current)
        return output

    def finish(self) -> Optional[Record]:
        """Keep the final point of the stream if it was not already emitted."""

        if self._last_raw is None or self._pending_count == 0:
            return None
        output = self._make_output(self._last_raw)
        self._last_kept = self._last_raw
        self._reset_pending(self._last_raw)
        return output

    def _should_keep(self, current: Record) -> bool:
        assert self._last_kept is not None
        assert self._pending_start is not None

        elapsed = current["datetime"] - self._last_kept["datetime"]
        distance = haversine_meters(self._last_kept, current)
        beacon_changed = bool(
            set(current["beacons"]) - set(self._last_kept["beacons"])
            or set(self._last_kept["beacons"]) - set(current["beacons"])
        )
        if (
            (self.policy.beacon_changes_create_anchors and beacon_changed)
            or distance >= self.policy.movement_distance_meters
        ):
            return True

        if elapsed >= self.policy.stationary_interval:
            return True

        if elapsed >= self.policy.moving_interval and distance >= self.policy.turn_min_distance_meters:
            return True

        if self._previous_raw is not None and self._last_raw is not None:
            previous_bearing = bearing_degrees(self._previous_raw, self._last_raw)
            current_bearing = bearing_degrees(self._last_raw, current)
            if previous_bearing is not None and current_bearing is not None:
                if angle_difference(previous_bearing, current_bearing) >= self.policy.turn_angle_degrees:
                    return distance >= self.policy.turn_min_distance_meters

        return False

    def _make_output(self, current: Record) -> Record:
        assert self._pending_start is not None
        output: Record = {
            "uuid": current["uuid"],
            "datetime": current["datetime"],
            "lat": current["lat"],
            "lon": current["lon"],
            "source_count": self._pending_count,
            "source_start_datetime": self._pending_start["datetime"],
            "source_end_datetime": current["datetime"],
            "source_id": current.get("_id"),
        }
        if self._pending_beacons:
            output["beacon_ids"] = sorted(self._pending_beacons)
        if self._pending_first_owned_at is not None:
            output["source_first_owned_datetime"] = self._pending_first_owned_at
            output["source_max_observation_gap_ms"] = int(
                self._pending_max_gap / timedelta(milliseconds=1)
            )
        if self._pending_sightings:
            output["beacon_sightings"] = [
                {
                    "beacon_id": beacon,
                    "first_at": first,
                    "last_at": last,
                    "observations": count,
                }
                for beacon, (first, last, count) in sorted(
                    self._pending_sightings.items()
                )
            ]
        if self._pending_count > 1:
            output["source_hour_counts"] = [
                {"datetime": hour, "count": count}
                for hour, count in sorted(self._pending_hours.items())
            ]
            output["source_ids"] = list(self._pending_ids)
        return output

    def _reset_pending(self, current: Record) -> None:
        self._pending_start = current
        self._pending_count = 0
        # A preceding anchor can define geometry, but is not a new Beacon
        # observation owned by the next GPS-first segment. Preserve legacy rows.
        self._pending_beacons = (
            set(current["beacons"])
            if self.policy.beacon_changes_create_anchors
            else set()
        )
        self._pending_hours = {}
        self._pending_ids = []
        self._pending_sightings = {}
        self._pending_first_owned_at = None
        self._pending_max_gap = timedelta(0)


def compress_records(
    records: Iterable[Record], policy: Optional[CompressionPolicy] = None
) -> List[Record]:
    compressor = AdaptivePhonePathCompressor(policy)
    output: List[Record] = []
    for record in records:
        emitted = compressor.add(record)
        if emitted is not None:
            output.append(emitted)
    final = compressor.finish()
    if final is not None:
        output.append(final)
    return output


class HybridPhonePathCompressor:
    """Bounded look-ahead for GPS geometry, reusing the same ownership logic.

    A 30-second window is classified only after its boundary is known.
    A long observation hole keeps its two real endpoints, never interpolates.
    Oversized windows fail closed before any compact target writes.
    """

    MAX_WINDOW_ROWS = 2048
    MAX_PENDING_ROWS = 2048
    GAP = timedelta(minutes=3)
    WINDOW = timedelta(seconds=30)

    def __init__(self, policy: CompressionPolicy) -> None:
        if policy.beacon_changes_create_anchors:
            raise ValueError("hybrid requires GPS-first observation ownership")
        self.compressor = AdaptivePhonePathCompressor(policy)
        self.window: List[Tuple[Record, Record]] = []
        self.force_start = True

    @property
    def retained_rows(self) -> int:
        return len(self.window) + self.compressor._pending_count

    def add(self, record: Record) -> List[Record]:
        point = normalize_record(record)
        if point is None:
            return []
        emitted: List[Record] = []
        if self.window:
            first = self.window[0][1]
            last = self.window[-1][1]
            if point["uuid"] != first["uuid"] or point["datetime"] < last["datetime"]:
                raise ValueError("hybrid records must have one UUID and sorted datetime")
            gap = point["datetime"] - last["datetime"] > self.GAP
            if gap or point["datetime"] - first["datetime"] >= self.WINDOW:
                emitted = self._flush(force_end=gap)
                self.force_start = gap
        if len(self.window) >= self.MAX_WINDOW_ROWS:
            raise ValueError("hybrid window row limit exceeded")
        self.window.append((record, point))
        return emitted

    def _flush(self, *, force_end: bool) -> List[Record]:
        if not self.window:
            return []
        first, last = self.window[0][1], self.window[-1][1]
        stationary = (
            len(self.window) >= 3
            and last["datetime"] - first["datetime"] >= timedelta(seconds=10)
            and haversine_meters(first, last) <= 10
            and all(haversine_meters(first, pt) <= 15 for _, pt in self.window)
        )
        emitted = []
        anchor = previous = first
        accumulated = 0.0
        for i, (raw, point) in enumerate(self.window):
            end = i == len(self.window) - 1
            accumulated += haversine_meters(previous, point)
            forced = ((i == 0 and self.force_start) or (end and force_end))
            if not stationary:
                forced = forced or i == 0 or end or (
                    haversine_meters(anchor, point) >= 5 or accumulated >= 15
                )
            if forced:
                anchor, accumulated = point, 0.0
            result = self.compressor.add(
                raw, force_anchor=forced or self.compressor._pending_count >= self.MAX_PENDING_ROWS - 1
            )
            if result is not None:
                emitted.append(result)
            previous = point
        self.window.clear()
        return emitted

    def finish(self) -> List[Record]:
        return self._flush(force_end=True)
