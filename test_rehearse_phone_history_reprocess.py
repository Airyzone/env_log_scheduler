from bson import ObjectId
import pytest

import rehearse_phone_history_reprocess as r
from compress_phone_log import BatchSpool


def test_reject_remote_uri_before_any_client():
    for uri in (
        "mongodb://env.airyzone.com:27017/rehearsal_only",
        "mongodb://127.0.0.1:27017/env",
        "mongodb+srv://127.0.0.1/rehearsal_only",
    ):
        with pytest.raises(RuntimeError, match="isolated loopback"):
            r.open_isolated(uri)


def test_bson_fingerprint_order_insensitive_but_types_and_lists_matter():
    assert r.fingerprint({"b": 1, "a": [1, 2]}) == r.fingerprint({"a": [1, 2], "b": 1})
    assert r.fingerprint({"a": [2, 1], "b": 1}) != r.fingerprint({"a": [1, 2], "b": 1})
    assert r.fingerprint({"a": 1}) != r.fingerprint({"a": 1.0})


def test_owner_hour_contract_rejects_wrong_hour_and_duplicate():
    first, second = ObjectId(), ObjectId()
    source = {BatchSpool.id_key(first): ("test", r.START),
              BatchSpool.id_key(second): ("test", r.START)}
    row = {"_id": "summary", "uuid": "test", "datetime": r.START,
           "compression_version": 2, "compression_mode": r.NEW_MODE,
           "source_id": first, "source_ids": [first, second], "source_count": 2,
           "source_hour_counts": [{"datetime": r.START, "count": 2}]}
    assert len(r.owners(row, source, r.NEW_MODE)) == 2
    with pytest.raises(RuntimeError, match="source hour coverage"):
        r.owners(dict(row, source_hour_counts=[{"datetime": r.START.replace(hour=1), "count": 2}]),
                 source, r.NEW_MODE)
    with pytest.raises(RuntimeError, match="duplicate"):
        r.owners(dict(row, source_ids=[first, first]), source, r.NEW_MODE)


def test_file_rejects_nonprivate_mode(tmp_path):
    path = tmp_path / "data"
    path.write_bytes(b"test")
    path.chmod(0o644)
    with pytest.raises(RuntimeError, match="private"):
        r.sha_file(path)
    path.chmod(0o600)
    assert len(r.sha_file(path)) == 64


def test_late_id_namespace_is_distinct():
    values = [r.late_source_id() for _ in range(100)]
    assert len(set(values)) == 100
    assert all(r.LATE_PATTERN.fullmatch(v) for v in values)
    assert not r.LATE_PATTERN.fullmatch(str(ObjectId()))


def test_original_namespace_rejects_even_string_equivalent_source(tmp_path, monkeypatch):
    late = r.late_source_id()
    monkeypatch.setattr(r, "batch", lambda *args: {
        "old": [{"source_count": 1, "source_id": late}],
        "new": [{"source_count": 1, "source_id": ObjectId()}],
    })
    with pytest.raises(RuntimeError, match="reserved late namespace"):
        r.check_original_namespace(tmp_path, {"batches": [{}]})


def test_sealed_plan_publish_is_atomic_and_non_overwriting(tmp_path, monkeypatch):
    import hashlib
    import json
    from bson import BSON

    tmp_path.chmod(0o700)
    monkeypatch.setattr(r, "RAW_COUNT", 1)
    monkeypatch.setattr(r, "OLD_COUNT", 1)
    def failed(staging):
        r.write_private(staging / "0000.bson", b"incomplete")
        raise RuntimeError("injected interrupted build")
    with pytest.raises(RuntimeError, match="interrupted build"):
        r.publish_sealed_plan(tmp_path, "sealed", failed)
    assert not (tmp_path / "sealed").exists()
    assert len(list(tmp_path.glob(".staging-*"))) == 1

    def build(staging):
        payload = BSON.encode({"old": [{"_id": "old"}], "new": [{"_id": "new"}]})
        r.write_private(staging / "0000.bson", payload)
        manifest = {"date": r.DAY, "raw_sha256": r.SHA_RAW, "raw_count": 1,
                    "old_count": 1, "new_count": 1, "batches": [
                        {"old": 1, "new": 1, "bytes": len(payload),
                         "sha256": hashlib.sha256(payload).hexdigest()}]}
        r.write_private(staging / "plan.json", json.dumps(manifest).encode())
        assert not (tmp_path / "sealed").exists()

    final, plan, sha = r.publish_sealed_plan(tmp_path, "sealed", build)
    assert final == tmp_path / "sealed" and sha == r.sha_file(final / "plan.json")
    assert r.checked_plan(final) == plan
    with pytest.raises(RuntimeError, match="already exists"):
        r.publish_sealed_plan(tmp_path, "sealed", failed)
    assert r.sha_file(final / "plan.json") == sha


def test_writer_budget_fails_closed_at_each_threshold():
    limits = dict(root_free=8*r.GIB, root_total=30*r.GIB,
                  data_free=11*r.GIB, data_total=32*r.GIB,
                  mem_available=512*r.MIB, rss=192*r.MIB)
    r.check_writer_budget(**limits)
    for name, value in [("root_free", 6*r.GIB), ("data_free", 7*r.GIB),
                        ("mem_available", 512*r.MIB-1), ("rss", 192*r.MIB+1)]:
        with pytest.raises(RuntimeError):
            r.check_writer_budget(**(limits | {name: value}))
