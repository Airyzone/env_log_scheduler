from datetime import datetime, timedelta

from phone_path_compression import (
    AdaptivePhonePathCompressor,
    CompressionPolicy,
    compress_records,
)


def _record(timestamp: datetime, lat: float = 25.0330, **extra):
    return {
        "_id": f"source-{timestamp.isoformat()}",
        "uuid": "phone-1",
        "datetime": timestamp,
        "lat": lat,
        "lon": 121.5654,
        **extra,
    }


def test_stationary_records_are_sparse_but_source_coverage_is_exact():
    start = datetime(2026, 8, 19, 0, 0, 0)
    records = [_record(start + timedelta(minutes=10 * i)) for i in range(7)]

    compressed = compress_records(records)

    assert [item["datetime"] for item in compressed] == [
        start,
        start + timedelta(minutes=30),
        start + timedelta(minutes=60),
    ]
    assert sum(item["source_count"] for item in compressed) == len(records)


def test_movement_is_kept_even_before_stationary_interval():
    start = datetime(2026, 8, 19, 1, 0, 0)
    records = [
        _record(start, lat=25.0330),
        _record(start + timedelta(minutes=5), lat=25.0334),
        _record(start + timedelta(minutes=10), lat=25.0338),
    ]

    compressed = compress_records(records)

    assert len(compressed) == 3
    assert sum(item["source_count"] for item in compressed) == len(records)


def test_beacon_change_is_kept_at_the_same_location():
    start = datetime(2026, 8, 19, 2, 0, 0)
    records = [
        _record(start, beacon_id="beacon-a"),
        _record(start + timedelta(minutes=5), beacon_id="beacon-b"),
    ]

    compressed = compress_records(records)

    assert len(compressed) == 2
    assert set(compressed[1]["beacon_ids"]) == {"beacon-a", "beacon-b"}
    assert sum(item["source_count"] for item in compressed) == len(records)


def test_turn_is_kept_when_distance_is_below_full_movement_threshold():
    policy = CompressionPolicy(
        movement_distance_meters=100.0,
        turn_min_distance_meters=5.0,
        turn_angle_degrees=30.0,
    )
    start = datetime(2026, 8, 19, 3, 0, 0)
    records = [
        _record(start, lat=25.0330, lon=121.5654),
        _record(start + timedelta(minutes=2), lat=25.0332, lon=121.5654),
        _record(start + timedelta(minutes=4), lat=25.0332, lon=121.5657),
    ]

    compressed = compress_records(records, policy)

    assert len(compressed) == 2
    assert compressed[-1]["datetime"] == start + timedelta(minutes=4)
    assert sum(item["source_count"] for item in compressed) == len(records)


def test_invalid_records_are_not_represented():
    start = datetime(2026, 8, 19, 4, 0, 0)
    records = [
        _record(start),
        _record(start + timedelta(minutes=1), lat=0.0),
        {"uuid": "phone-1", "datetime": start + timedelta(minutes=2)},
    ]

    compressed = compress_records(records)

    assert len(compressed) == 1
    assert sum(item["source_count"] for item in compressed) == 1


def test_compressor_rejects_out_of_order_records():
    compressor = AdaptivePhonePathCompressor()
    start = datetime(2026, 8, 19, 5, 0, 0)
    compressor.add(_record(start))

    try:
        compressor.add(_record(start - timedelta(minutes=1)))
    except ValueError as error:
        assert "sorted" in str(error)
    else:
        raise AssertionError("out-of-order records must be rejected")


def test_cross_hour_sources_keep_exact_counts_and_ownership_without_anchor_duplication():
    start = datetime(2026, 8, 19, 8, 49)
    records = [_record(start + timedelta(minutes=i)) for i in (0, 5, 12, 20)]
    compressed = compress_records(records)
    assert sum(row['source_count'] for row in compressed) == 4
    assert compressed[-1]['source_hour_counts'] == [
        {'datetime': datetime(2026, 8, 19, 8), 'count': 1},
        {'datetime': datetime(2026, 8, 19, 9), 'count': 2},
    ]
    assert compressed[-1]['source_ids'] == [row['_id'] for row in records[1:]]


def test_gps_first_ignores_beacon_flapping_but_keeps_sightings_and_coverage():
    start = datetime(2024, 8, 17, 2, 59, 55)
    data = [_record(start + timedelta(seconds=i), beacon_id=("a" if i % 2 else "b"))
            for i in range(12)]
    old = compress_records(data)
    new = compress_records(data, CompressionPolicy(beacon_changes_create_anchors=False))
    assert len(old) == 12 and len(new) == 2
    assert new[0]["source_id"] == data[0]["_id"]
    assert new[-1]["source_ids"] == [row["_id"] for row in data[1:]]
    assert new[-1]["source_hour_counts"] == [
        {"datetime": start.replace(minute=0, second=0), "count": 4},
        {"datetime": start.replace(hour=3, minute=0, second=0), "count": 7},
    ]
    assert set(new[-1]["beacon_ids"]) == {"a", "b"}
    sightings = {item["beacon_id"]: item for item in new[-1]["beacon_sightings"]}
    assert sightings["a"] == dict(beacon_id="a", first_at=data[1]["datetime"],
                                    last_at=data[11]["datetime"], observations=6)
    assert sightings["b"]["observations"] == 5  # preceding anchor isn't counted twice


def test_gps_first_preserves_movement_even_with_different_beacons():
    start = datetime(2024, 8, 17)
    data = [_record(start + timedelta(seconds=i), lat=25.033 + i * 0.0004,
                    beacon_id=str(i)) for i in range(5)]
    assert [row["datetime"] for row in compress_records(
        data, CompressionPolicy(beacon_changes_create_anchors=False)
    )] == [row["datetime"] for row in data]


def test_gps_first_distinguishes_sparse_anchors_from_a_real_reporting_gap():
    start = datetime(2024, 8, 17, 8)
    policy = CompressionPolicy(beacon_changes_create_anchors=False)
    frequent = [_record(start + timedelta(seconds=t)) for t in range(0, 601, 30)]
    sparse = [_record(start), _record(start + timedelta(minutes=10))]
    full, gapped = [compress_records(rows, policy) for rows in (frequent, sparse)]
    assert [row["datetime"] for row in full] == [row["datetime"] for row in gapped]
    assert full[-1]["source_first_owned_datetime"] == start + timedelta(seconds=30)
    assert gapped[-1]["source_first_owned_datetime"] == start + timedelta(minutes=10)
    assert full[-1]["source_max_observation_gap_ms"] == 30_000
    assert gapped[-1]["source_max_observation_gap_ms"] == 600_000
    assert "source_max_observation_gap_ms" not in compress_records(frequent)[-1]



def test_gps_first_does_not_carry_beacon_to_the_next_anchor():
    start = datetime(2024, 8, 18)
    records = [
        {"_id": "first", "uuid": "fixture", "datetime": start,
         "lat": 23.0, "lon": 120.0, "beacon_id": "only-at-first"},
        {"_id": "next", "uuid": "fixture",
         "datetime": start + timedelta(minutes=30),
         "lat": 23.0, "lon": 120.0},
    ]
    output = compress_records(
        records, CompressionPolicy(beacon_changes_create_anchors=False)
    )
    assert len(output) == 2
    assert output[0]["beacon_ids"] == ["only-at-first"]
    assert output[0]["beacon_sightings"][0]["observations"] == 1
    assert "beacon_ids" not in output[1]
    assert "beacon_sightings" not in output[1]
    assert compress_records(records)[1]["beacon_ids"] == ["only-at-first"]


def test_hybrid_preserves_short_turnback_and_observation_hole_and_ownership():
    from phone_path_compression import HybridPhonePathCompressor
    start = datetime(2024, 8, 17, 0, 59, 50)
    samples = [(0, 0), (5, 8), (10, 18), (15, 26), (20, 13), (25, 0),
               (26, 0), (27, 0), (29, 0), (390, 0), (400, 0), (410, 0), (420, 0)]
    records = [_record(start + timedelta(seconds=t), lat=25 + m/111195,
                       beacon_id="a" if i % 2 else "b")
               for i, (t, m) in enumerate(samples)]
    compressor = HybridPhonePathCompressor(CompressionPolicy(
        beacon_changes_create_anchors=False, hybrid_gps_windows=True))
    outputs = [point for row in records for point in compressor.add(row)]
    outputs.extend(compressor.finish())
    ids = [identity for point in outputs
           for identity in point.get("source_ids", [point["source_id"]])]
    assert ids == [row["_id"] for row in records]
    anchors = {point["source_id"]: point for point in outputs}
    for i in (0, 3, 8, 9, len(records)-1):
        assert records[i]["_id"] in anchors
    assert anchors[records[9]["_id"]]["source_max_observation_gap_ms"] == 361000
    assert sum(x["source_count"] for x in outputs) == len(records)
    assert sum(x["observations"] for row in outputs for x in row["beacon_sightings"]) == len(records)


def test_hybrid_stationary_window_and_pending_limit():
    from phone_path_compression import HybridPhonePathCompressor
    start = datetime(2024, 8, 17)
    records = [_record(start + timedelta(seconds=i), beacon_id=str(i % 2))
               for i in range(180)]
    compressor = HybridPhonePathCompressor(CompressionPolicy(
        beacon_changes_create_anchors=False, hybrid_gps_windows=True))
    outputs = []
    for row in records:
        outputs.extend(compressor.add(row))
    outputs.extend(compressor.finish())
    assert len(outputs) == 2
    assert sum(x["source_count"] for x in outputs) == 180
    compressor = HybridPhonePathCompressor(CompressionPolicy(
        beacon_changes_create_anchors=False, hybrid_gps_windows=True))
    compressor.MAX_WINDOW_ROWS = 3
    import pytest
    for row in records[:3]:
        compressor.add(row)
    with pytest.raises(ValueError, match="window row limit"):
        compressor.add(records[3])
