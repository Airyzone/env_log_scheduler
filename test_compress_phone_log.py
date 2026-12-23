import json
import sys
from contextlib import redirect_stdout
from datetime import datetime
from io import StringIO
from unittest.mock import patch

import compress_phone_log


def test_parse_datetime_converts_aware_input_to_legacy_wall_clock():
    assert compress_phone_log.parse_datetime(
        "2026-08-18T19:00:00Z"
    ) == datetime(2026, 8, 19, 3, 0, 0)


def _matches(document, query):
    for key, expected in query.items():
        if key == "$or":
            if not any(_matches(document, item) for item in expected):
                return False
            continue
        if key == "$nor":
            if any(_matches(document, item) for item in expected):
                return False
            continue

        actual = document.get(key)
        if isinstance(expected, dict):
            if "$in" in expected and actual not in expected["$in"]:
                return False
            if "$gte" in expected and not (actual is not None and actual >= expected["$gte"]):
                return False
            if "$gt" in expected and not (actual is not None and actual > expected["$gt"]):
                return False
            if "$lt" in expected and not (actual is not None and actual < expected["$lt"]):
                return False
            if "$lte" in expected and not (actual is not None and actual <= expected["$lte"]):
                return False
            if "$ne" in expected and actual == expected["$ne"]:
                return False
            if "$type" in expected:
                type_name = expected["$type"]
                if type_name == "string" and not isinstance(actual, str):
                    return False
                if type_name == "number" and (
                    isinstance(actual, bool)
                    or not isinstance(actual, (int, float))
                ):
                    return False
            continue
        if actual != expected:
            return False
    return True


class _Cursor(list):
    def batch_size(self, _size):
        return self

    def close(self):
        return None


class _DeleteResult:
    def __init__(self, deleted_count):
        self.deleted_count = deleted_count


class _Collection:
    def __init__(self, documents=None):
        self.documents = list(documents or [])

    def list_indexes(self):
        return [{"name": "datetime_1", "key": {"datetime": 1}}]

    def create_index(self, *_args, **_kwargs):
        return None

    def find_one(self, query, _projection=None, sort=None, **_kwargs):
        matches = [doc for doc in self.documents if _matches(doc, query)]
        if not matches:
            return None
        if sort:
            field, direction = sort[0]
            matches.sort(key=lambda item: item.get(field), reverse=direction < 0)
        return dict(matches[0])

    def find(self, query, **_kwargs):
        return _Cursor([dict(row) for row in self.documents if _matches(row, query)])

    def count_documents(self, query, **_kwargs):
        return sum(1 for doc in self.documents if _matches(doc, query))

    def aggregate(self, pipeline, **_kwargs):
        documents = self.documents
        if pipeline and "$match" in pipeline[0]:
            documents = [
                doc for doc in documents if _matches(doc, pipeline[0]["$match"])
            ]

        group = next(
            (stage["$group"] for stage in pipeline if "$group" in stage),
            None,
        )
        if group and "represented" in group:
            return _Cursor([
                {
                    "_id": None,
                    "represented": sum(
                        int(doc.get("source_count") or 0) for doc in documents
                    ),
                }
            ])

        if any("$sort" in stage for stage in pipeline):
            documents = sorted(
                documents,
                key=lambda item: (item.get("datetime"), str(item.get("_id"))),
            )
        return _Cursor([dict(document) for document in documents])

    def bulk_write(self, operations, **_kwargs):
        for operation in operations:
            document = dict(operation._doc["$set"])
            self.documents = [
                item
                for item in self.documents
                if item.get("_id") != document.get("_id")
            ]
            self.documents.append(document)

    def delete_many(self, query, **_kwargs):
        kept = [doc for doc in self.documents if not _matches(doc, query)]
        deleted = len(self.documents) - len(kept)
        self.documents = kept
        return _DeleteResult(deleted)


class _Database:
    def __init__(self, raw_documents=None, compact_documents=None):
        self.collections = {
            "phone_log": _Collection(raw_documents),
            "phone_log_10min": _Collection(compact_documents),
        }

    def __getitem__(self, name):
        return self.collections[name]


class _Admin:
    @staticmethod
    def command(name):
        assert name == "hello"
        return {"isWritablePrimary": True, "setName": "rs0"}


class _Client:
    def __init__(self, raw_documents=None, compact_documents=None):
        self.env = _Database(raw_documents, compact_documents)
        self.admin = _Admin()

    def close(self):
        return None


def _run_main(client, *arguments):
    output = StringIO()
    with patch.object(compress_phone_log.pymongo, "MongoClient", return_value=client):
        with patch.object(sys, "argv", ["compress_phone_log.py", *arguments]):
            with redirect_stdout(output):
                return_code = compress_phone_log.main()
    events = [json.loads(line) for line in output.getvalue().splitlines()]
    return return_code, events


def _valid_record(timestamp, source_id="valid"):
    return {
        "_id": source_id,
        "uuid": "phone-1",
        "datetime": timestamp,
        "lat": 25.033,
        "lon": 121.5654,
    }


def _invalid_record(timestamp, source_id="invalid"):
    return {
        "_id": source_id,
        "uuid": "",
        "datetime": timestamp,
        "lat": 23.0126,
        "lon": 120.2675,
    }


def test_invalid_and_empty_days_do_not_consume_batch_limit():
    start = datetime(2021, 6, 30)
    client = _Client(
        raw_documents=[
            _invalid_record(start + compress_phone_log.timedelta(hours=1)),
            _valid_record(
                datetime(2024, 10, 16, 1),
                source_id="valid-after-gap",
            ),
        ]
    )

    return_code, events = _run_main(
        client,
        "--start",
        "2021-06-30T00:00:00",
        "--cutoff",
        "2024-10-17T00:00:00",
        "--batch-hours",
        "24",
        "--max-batches",
        "1",
        "--minimum-retention-days",
        "30",
        "--pause-seconds",
        "0",
        "--execute",
    )

    assert return_code == 0
    deleted_events = [event for event in events if event["event"] == "batch_deleted"]
    assert len(deleted_events) == 1
    assert deleted_events[0]["start"] == "2024-10-16T00:00:00"
    assert deleted_events[0]["deleted"] == 1
    assert len(client.env["phone_log"].documents) == 1
    assert client.env["phone_log"].documents[0]["uuid"] == ""
    assert len(client.env["phone_log_10min"].documents) == 1
    assert events[-1]["event"] == "complete"


def test_existing_compact_target_does_not_block_invalid_remainder():
    start = datetime(2021, 6, 30)
    client = _Client(
        raw_documents=[_invalid_record(start + compress_phone_log.timedelta(hours=1))]
    )
    compacted = {
        "_id": "existing-target",
        "uuid": "phone-1",
        "datetime": start,
        "lat": 25.033,
        "lon": 121.5654,
        "source_count": 1,
    }
    client.env["phone_log_10min"].documents.append(compacted)

    return_code, events = _run_main(
        client,
        "--start",
        "2021-06-30T00:00:00",
        "--cutoff",
        "2021-07-01T00:00:00",
        "--batch-hours",
        "24",
        "--max-batches",
        "1",
        "--minimum-retention-days",
        "30",
        "--pause-seconds",
        "0",
        "--execute",
    )

    assert return_code == 0
    assert not any(event["event"] == "blocked" for event in events)
    assert not any(event["event"] == "batch_deleted" for event in events)
    assert events[-1]["event"] == "complete"
    assert len(client.env["phone_log"].documents) == 1
    assert client.env["phone_log_10min"].documents == [compacted]


def test_separate_runs_resume_from_remaining_valid_raw_despite_old_invalid_rows():
    client = _Client(raw_documents=[
        _invalid_record(datetime(2022, 12, 16), "old-invalid"),
        _valid_record(datetime(2023, 1, 20, 1), "first-valid"),
        _valid_record(datetime(2024, 10, 16, 1), "second-valid"),
    ])
    arguments = (
        "--cutoff", "2024-10-17T00:00:00",
        "--max-batches", "1", "--pause-seconds", "0", "--execute",
    )

    code, first_events = _run_main(client, *arguments)
    assert code == 0
    assert first_events[-1]["event"] == "run_limit_reached"
    assert first_events[-1]["next_start"] == "2024-10-16T00:00:00"
    assert {r["_id"] for r in client.env["phone_log"].documents} == {
        "old-invalid", "second-valid",
    }

    code, second_events = _run_main(client, *arguments)
    assert code == 0
    assert second_events[-1]["event"] == "complete"
    assert len(client.env["phone_log_10min"].documents) == 2
    assert [r["_id"] for r in client.env["phone_log"].documents] == ["old-invalid"]


def test_dry_run_previews_first_valid_day_without_mutating_sources_or_targets():
    rows = [
        _invalid_record(datetime(2022, 12, 16), "old-invalid"),
        _valid_record(datetime(2024, 10, 16, 1)),
    ]
    client = _Client(raw_documents=rows)

    code, events = _run_main(client, "--cutoff", "2024-10-17T00:00:00")

    assert code == 0
    audit = next(r for r in events if r["event"] == "batch_audit")
    assert audit["start"] == "2024-10-16T00:00:00"
    assert audit["represented_count"] == audit["valid_source_count"] == 1
    assert events[-1]["event"] == "dry_run_complete"
    assert client.env["phone_log"].documents == rows
    assert client.env["phone_log_10min"].documents == []


def test_explicit_start_and_cutoff_keep_out_of_range_sources():
    client = _Client(raw_documents=[
        _valid_record(datetime(2023, 1, 20), "before-start"),
        _valid_record(datetime(2024, 10, 16, 1), "in-range"),
        _valid_record(datetime(2024, 10, 17), "at-cutoff"),
    ])

    code, events = _run_main(
        client, "--start", "2024-01-01T00:00:00",
        "--cutoff", "2024-10-17T00:00:00", "--execute", "--pause-seconds", "0",
    )

    assert code == 0
    assert events[-1]["event"] == "complete"
    assert {r["_id"] for r in client.env["phone_log"].documents} == {
        "before-start", "at-cutoff",
    }


def test_existing_target_with_valid_raw_still_blocks_deletion():
    source = _valid_record(datetime(2024, 10, 16, 1))
    target = dict(source, _id="existing-target", source_count=1)
    client = _Client(raw_documents=[source], compact_documents=[target])

    code, events = _run_main(
        client, "--cutoff", "2024-10-17T00:00:00", "--execute",
    )

    assert code == 5
    assert events[-1]["event"] == "blocked"
    assert client.env["phone_log"].documents == [source]
    assert client.env["phone_log_10min"].documents == [target]


def test_source_coverage_mismatch_keeps_raw_and_target_unchanged():
    source = _valid_record(datetime(2024, 10, 16, 1))
    client = _Client(raw_documents=[source])

    with patch.object(compress_phone_log, "compress_batch", return_value=([], 1, 0.0, 0.0)):
        code, events = _run_main(
            client, "--cutoff", "2024-10-17T00:00:00", "--execute",
        )

    assert code == 3
    assert events[-1]["event"] == "blocked"
    assert client.env["phone_log"].documents == [source]
    assert client.env["phone_log_10min"].documents == []


def test_target_coverage_mismatch_never_deletes_raw():
    source = _valid_record(datetime(2024, 10, 16, 1))
    client = _Client(raw_documents=[source])

    with patch.object(compress_phone_log, "represented_count", return_value=0):
        code, events = _run_main(
            client, "--cutoff", "2024-10-17T00:00:00", "--execute",
        )

    assert code == 6
    assert events[-1]["event"] == "blocked"
    assert client.env["phone_log"].documents == [source]


def test_valid_batch_keeps_invalid_rows_from_the_same_day():
    day = datetime(2024, 10, 16)
    invalid = _invalid_record(day, "invalid-same-day")
    client = _Client(raw_documents=[
        invalid,
        _valid_record(day + compress_phone_log.timedelta(hours=1)),
    ])

    code, events = _run_main(
        client, "--cutoff", "2024-10-17T00:00:00", "--execute",
    )

    assert code == 0
    audit = next(r for r in events if r["event"] == "batch_audit")
    assert audit["raw_count"] == 2
    assert audit["valid_source_count"] == audit["represented_count"] == 1
    assert audit["invalid_count"] == 1
    assert client.env["phone_log"].documents == [invalid]
    assert len(client.env["phone_log_10min"].documents) == 1


def test_v2_retry_after_target_write_and_late_raw_preserves_exact_ownership():
    day = datetime(2024, 10, 16, 1)
    source = _valid_record(day, 'first')
    target = compress_phone_log.target_document({
        'uuid': 'phone-1', 'datetime': day, 'lat': 25.033, 'lon': 121.5654,
        'source_count': 1, 'source_id': 'first', 'source_start_datetime': day, 'source_end_datetime': day,
    })
    late = _valid_record(day + compress_phone_log.timedelta(minutes=5), 'late')
    client = _Client([source, late], [target])
    code, events = _run_main(client, '--cutoff', '2024-10-17T00:00:00', '--execute')
    assert code == 0
    assert not client.env['phone_log'].documents
    rows = client.env['phone_log_10min'].documents
    assert sum(row['source_count'] for row in rows) == 2
    assert {row['source_id'] for row in rows} == {'first', 'late'}


def test_new_raw_arriving_during_delete_is_retained_and_next_run_recovers():
    day = datetime(2024, 10, 16, 1)
    source = _valid_record(day, 'first')
    late = _valid_record(day + compress_phone_log.timedelta(minutes=5), 'late')
    client = _Client([source])
    raw = client.env['phone_log']
    original = raw.delete_many
    def racing_delete(query, **kwargs):
        raw.documents.append(late)
        return original(query, **kwargs)
    with patch.object(raw, 'delete_many', side_effect=racing_delete):
        code, _ = _run_main(client, '--cutoff', '2024-10-17T00:00:00', '--execute')
    assert code == 7
    assert raw.documents == [late]
    code, _ = _run_main(client, '--cutoff', '2024-10-17T00:00:00', '--execute')
    assert code == 0
    assert not raw.documents
    assert sum(row['source_count'] for row in client.env['phone_log_10min'].documents) == 2

def test_spooled_compression_matches_existing_points_and_distance():
    from contextlib import ExitStack
    from datetime import timedelta

    day = datetime(2024, 10, 16)
    sources = []
    for i in range(2500):
        row = _valid_record(day + timedelta(seconds=i // 2), f"{i:05d}")
        row["uuid"] = f"phone-{i % 7}"
        row["lat"] += (i // 9 % 17) * 0.0002
        if i % 5 == 0:
            row["beacon_id"] = "fixture"
        sources.append(row)
    args = (_Collection(sources), day, day + timedelta(days=1),
            compress_phone_log.CompressionPolicy(), 1000)
    expected, *metrics = compress_phone_log.compress_batch(*args)
    with ExitStack() as stack:
        spool = compress_phone_log.BatchSpool(stack)
        in_memory, *candidate = compress_phone_log.compress_batch(*args, spool=spool)
        assert not in_memory
        assert list(spool.outputs()) == expected
        assert candidate == metrics
        assert spool.new_owners == len(sources)


def test_disk_headroom_failure_blocks_before_target_or_source_mutation():
    source = _valid_record(datetime(2024, 10, 16, 1))
    client = _Client(raw_documents=[source])
    with patch.object(compress_phone_log.shutil, "disk_usage", return_value=type("Disk", (), {"free": 0})()):
        status, events = _run_main(client, "--cutoff", "2024-10-17", "--execute")
    assert status == 8 and events[-1]["event"] == "blocked"
    assert client.env["phone_log"].documents == [source]
    assert not client.env["phone_log_10min"].documents


def test_duplicate_source_ownership_is_rejected_before_deletion():
    source = _valid_record(datetime(2024, 10, 16, 1))
    output = dict(
        source, source_count=1, source_id=source["_id"], compression_version=2
    )
    client = _Client([source], [dict(output, _id="a"), dict(output, _id="b")])
    status, events = _run_main(client, "--cutoff", "2024-10-17", "--execute")
    assert status == 5 and events[-1]["event"] == "blocked"
    assert client.env["phone_log"].documents == [source]


def test_partial_target_write_never_deletes_raw_and_restart_reconciles_ids():
    from pymongo.errors import PyMongoError
    import pytest
    day = datetime(2024, 10, 16)
    sources = [dict(_valid_record(day, str(i)), uuid=f"test-phone-{i}") for i in range(5)]
    client = _Client(sources)
    target = client.env["phone_log_10min"]
    write = target.bulk_write
    def partial_write(ops, **kwargs):
        write(ops[:2], **kwargs)
        raise PyMongoError("fixture interrupted")
    with patch.object(target, "bulk_write", side_effect=partial_write):
        with pytest.raises(PyMongoError):
            _run_main(client, "--cutoff", "2024-10-17", "--execute")
    assert client.env["phone_log"].documents == sources
    assert len(target.documents) == 2
    status, _ = _run_main(client, "--cutoff", "2024-10-17", "--execute")
    assert status == 0
    assert not client.env["phone_log"].documents
    assert {doc["source_id"] for doc in target.documents} == {r["_id"] for r in sources}
    assert len(target.documents) == len(sources)

def test_spool_byte_limit_halts_immediately_without_deleting_or_writing():
    from datetime import timedelta
    day = datetime(2024, 10, 16)
    rows = [dict(
        _valid_record(day + timedelta(seconds=i), str(i)), uuid=f"phone-{i}",
    ) for i in range(500)]
    client = _Client(rows)
    with patch.object(compress_phone_log.BatchSpool, "MAX_BYTES", 64 * 1024):
        status, events = _run_main(client, "--cutoff", "2024-10-17", "--execute")
    assert status == 8 and events[-1]["event"] == "blocked"
    assert client.env["phone_log"].documents == rows
    assert not client.env["phone_log_10min"].documents


def test_gps_first_preview_rejects_execute_before_database_connection():
    import pytest
    with patch.object(sys, "argv", ["compress_phone_log.py", "--cutoff",
                      "2024-10-17T00:00:00", "--gps-first-preview", "--execute"]), \
         patch.object(compress_phone_log.pymongo, "MongoClient") as connect:
        with pytest.raises(SystemExit, match="只能唯讀預覽"):
            compress_phone_log.main()
        connect.assert_not_called()


def test_gps_first_preview_uses_production_entry_point_without_writes():
    from datetime import timedelta
    start = datetime(2024, 10, 16, 1)
    rows = []
    for i in range(8):
        row = _valid_record(start + timedelta(seconds=i))
        row["_id"] = f"r{i}"
        row["beacon_id"] = "a" if i % 2 else "b"
        rows.append(row)
    client = _Client(raw_documents=rows)
    code, events = _run_main(client, "--cutoff", "2024-10-17T00:00:00",
                             "--gps-first-preview")
    assert code == 0
    audit = next(row for row in events if row["event"] == "batch_audit")
    assert audit["compressed_point_count"] == 2
    assert audit["encoded_bson_bytes_excluding_indexes"] > 0
    assert audit["represented_count"] == 8 and audit["coverage_matches"]
    assert client.env["phone_log"].documents == rows
    assert not client.env["phone_log_10min"].documents


def _gps_pilot_args(tmp_path, rows):
    import hashlib
    from bson import BSON
    backup = tmp_path / "restored-source.bson"
    backup.write_bytes(b"".join(BSON.encode(row) for row in rows))
    source_keys = sorted(BSON.encode({"id": row["_id"]}) for row in rows)
    manifest = tmp_path / "verified.json"
    manifest.write_text(json.dumps(dict(
        date="2024-10-16", restore_verified=True,
        backup_path=str(backup), backup_sha256=hashlib.sha256(backup.read_bytes()).hexdigest(),
        valid_source_count=len(rows),
        valid_source_ids_sha256=hashlib.sha256(b"".join(source_keys)).hexdigest(),
    )))
    return ["--start", "2024-10-16", "--cutoff", "2024-10-17",
            "--gps-first-pilot-manifest", str(manifest), "--execute"], backup


def test_gps_pilot_exact_day_uses_gps_first_and_preserves_other_dates(tmp_path):
    from datetime import timedelta
    start = datetime(2024, 10, 16, 1)
    rows = [dict(_valid_record(start + timedelta(seconds=i), str(i)),
                 beacon_id=f"b{i%2}") for i in range(8)]
    next_day = _valid_record(start + timedelta(days=1), "next-day")
    args, _ = _gps_pilot_args(tmp_path, rows)
    client = _Client(raw_documents=[*rows, next_day])

    code, events = _run_main(client, *args)

    assert code == 0
    assert len(client.env["phone_log_10min"].documents) == 2
    assert {d["compression_mode"] for d in client.env["phone_log_10min"].documents} == {"adaptive_gps_first"}
    assert client.env["phone_log"].documents == [next_day]
    assert next(e["deleted_total"] for e in events if e["event"] == "batch_deleted") == 8


def test_gps_pilot_refuses_unbacked_late_source_without_writing(tmp_path):
    start = datetime(2024, 10, 16, 1)
    backed = _valid_record(start, "backed")
    args, _ = _gps_pilot_args(tmp_path, [backed])
    late = _valid_record(start, "late")
    client = _Client(raw_documents=[backed, late])
    code, events = _run_main(client, *args)
    assert code == 9
    assert events[-1]["event"] == "blocked"
    assert len(client.env["phone_log"].documents) == 2
    assert not client.env["phone_log_10min"].documents


def test_gps_pilot_refuses_tampered_backup_before_connecting(tmp_path):
    import pytest
    args, backup = _gps_pilot_args(tmp_path, [_valid_record(datetime(2024, 10, 16, 1))])
    backup.write_bytes(b"altered")
    with patch.object(sys, "argv", ["compress_phone_log.py", *args]), \
         patch.object(compress_phone_log.pymongo, "MongoClient") as connect:
        with pytest.raises(SystemExit, match="未通過原始備份驗證"):
            compress_phone_log.main()
        connect.assert_not_called()


def test_hybrid_pilot_full_content_verified_and_one_day_only(tmp_path):
    from datetime import timedelta
    start = datetime(2024, 10, 16, 1)
    rows = [dict(_valid_record(start + timedelta(seconds=i), str(i)),
                 beacon_id=f"b{i%2}") for i in range(12)]
    args, _ = _gps_pilot_args(tmp_path, rows)
    args[args.index("--gps-first-pilot-manifest")] = "--hybrid-pilot-manifest"
    after = _valid_record(start + timedelta(days=1), "next")
    client = _Client(raw_documents=[*rows, after])
    code, events = _run_main(client, *args)
    assert code == 0
    assert client.env["phone_log"].documents == [after]
    summaries = client.env["phone_log_10min"].documents
    assert {d["compression_mode"] for d in summaries} == {"adaptive_gps_hybrid"}
    assert sum(d["source_count"] for d in summaries) == len(rows)


def test_hybrid_pilot_modified_content_same_ids_never_deletes(tmp_path):
    start = datetime(2024, 10, 16, 1)
    rows = [_valid_record(start, "same-id")]
    args, _ = _gps_pilot_args(tmp_path, rows)
    args[args.index("--gps-first-pilot-manifest")] = "--hybrid-pilot-manifest"
    changed = [dict(rows[0], lat=26.1)]
    client = _Client(raw_documents=changed)
    code, _ = _run_main(client, *args)
    assert code == 9
    assert client.env["phone_log"].documents == changed
    assert not client.env["phone_log_10min"].documents


def test_hybrid_target_mismatch_never_deletes(tmp_path):
    rows = [_valid_record(datetime(2024, 10, 16, 1), "same-id")]
    args, _ = _gps_pilot_args(tmp_path, rows)
    args[args.index("--gps-first-pilot-manifest")] = "--hybrid-pilot-manifest"
    client = _Client(raw_documents=rows)
    with patch.object(compress_phone_log, "verified_hybrid_target", return_value=False):
        code, _ = _run_main(client, *args)
    assert code == 9
    assert client.env["phone_log"].documents == rows


def test_hybrid_preview_cannot_execute():
    import pytest
    with patch.object(sys, "argv", ["compress_phone_log.py", "--cutoff",
                      "2024-10-17T00:00:00", "--hybrid-preview", "--execute"]), \
         patch.object(compress_phone_log.pymongo, "MongoClient") as connect:
        with pytest.raises(SystemExit, match="只能單獨唯讀預覽"):
            compress_phone_log.main()
        connect.assert_not_called()


def _queue_args(tmp_path, rows):
    from unittest.mock import Mock
    source_dir = tmp_path / "2024-10-16"
    source_dir.mkdir()
    _, backup = _gps_pilot_args(source_dir, rows)
    final = source_dir / "phone_log.raw.bson"
    backup.rename(final)
    path = source_dir / "verified.json"
    manifest = json.loads(path.read_text())
    manifest["backup_path"] = str(final)
    path.write_text(json.dumps(manifest))
    return (["--cutoff", "2024-10-20", "--hybrid-queue-dir", str(tmp_path),
             "--hybrid-data-volume", str(tmp_path), "--execute"], final,
            Mock(total=32*1024**3, free=12*1024**3))


def test_queue_oldest_verified_day_only_and_keeps_next_day(tmp_path):
    from datetime import timedelta
    rows = [_valid_record(datetime(2024, 10, 16, 1) + timedelta(seconds=i), str(i))
            for i in range(10)]
    after = _valid_record(datetime(2024, 10, 17, 1), "next")
    args, backup, usage = _queue_args(tmp_path, rows)
    client = _Client(raw_documents=[*rows, after])
    with patch.object(compress_phone_log.shutil, "disk_usage", return_value=usage):
        code, events = _run_main(client, *args)
    assert code == 0 and backup.exists()
    assert client.env["phone_log"].documents == [after]
    summaries = client.env["phone_log_10min"].documents
    assert {d["compression_mode"] for d in summaries} == {"adaptive_gps_hybrid"}
    assert sum(d["source_count"] for d in summaries) == len(rows)
    assert events[-1]["event"] == "run_limit_reached"


def test_queue_missing_oldest_never_skips_to_later_manifest(tmp_path):
    rows = [_valid_record(datetime(2024, 10, 16, 1))]
    args, _, usage = _queue_args(tmp_path, rows)
    prior = _valid_record(datetime(2024, 10, 15, 1), "earlier")
    client = _Client(raw_documents=[prior, *rows])
    with patch.object(compress_phone_log.shutil, "disk_usage", return_value=usage):
        code, events = _run_main(client, *args)
    assert code == 8 and events[-1]["event"] == "blocked"
    assert len(client.env["phone_log"].documents) == 2
    assert not client.env["phone_log_10min"].documents


def test_queue_backup_mutated_and_disk_low_fail_closed(tmp_path):
    rows = [_valid_record(datetime(2024, 10, 16, 1))]
    args, backup, usage = _queue_args(tmp_path, rows)
    usage.free = 6*1024**3
    client = _Client(raw_documents=rows)
    with patch.object(compress_phone_log.shutil, "disk_usage", return_value=usage):
        assert _run_main(client, *args)[0] == 8
    usage.free = 12*1024**3
    backup.write_bytes(b"tampered")
    with patch.object(compress_phone_log.shutil, "disk_usage", return_value=usage):
        assert _run_main(client, *args)[0] == 8
    assert client.env["phone_log"].documents == rows
    assert not client.env["phone_log_10min"].documents


def test_queue_same_id_changed_raw_rejected(tmp_path):
    rows = [_valid_record(datetime(2024, 10, 16, 1))]
    args, _, usage = _queue_args(tmp_path, rows)
    changed = [dict(rows[0], lat=26.1)]
    client = _Client(raw_documents=changed)
    with patch.object(compress_phone_log.shutil, "disk_usage", return_value=usage):
        assert _run_main(client, *args)[0] == 9
    assert client.env["phone_log"].documents == changed
    assert not client.env["phone_log_10min"].documents


def test_queue_refuses_partial_window_and_mixed_modes(tmp_path):
    import pytest
    args = ["--hybrid-queue-dir", str(tmp_path), "--hybrid-data-volume",
            str(tmp_path), "--execute"]
    for extra in (["--cutoff", "2024-10-20T03:00:00"],
                  ["--cutoff", "2024-10-20", "--max-batches", "2"],
                  ["--cutoff", "2024-10-20", "--hybrid-preview"]):
        with patch.object(sys, "argv", ["compress_phone_log.py", *args, *extra]), \
             patch.object(compress_phone_log.pymongo, "MongoClient") as connect:
            with pytest.raises(SystemExit, match="常態混合版"):
                compress_phone_log.main()
            connect.assert_not_called()
