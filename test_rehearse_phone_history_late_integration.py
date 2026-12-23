"""Opt-in synthetic integration. Never imports or connects to the production app."""
import hashlib
import importlib
import importlib.util
import json
import os
from pathlib import Path
from types import SimpleNamespace

from bson import BSON, ObjectId
import pytest

import rehearse_phone_history_reprocess as r
from compress_phone_log import next_valid_batch_start, parse_reserved_history_days

# These two modules have no app startup/global connection side effects.
# Use the actual production-intended reader contract in isolation.
import sys


def test_append_only_late_arrivals_forward_resume_reverse(tmp_path, monkeypatch):
    uri = os.environ.get("REHEARSAL_MONGO_URI")
    if not uri:
        pytest.skip("explicit isolated MongoDB 4.4.29 required")
    env_path = Path(__file__).resolve().parent.parent / "env"
    monkeypatch.syspath_prepend(str(env_path))
    guard = importlib.import_module("phone_history_guard")
    with r.open_isolated(uri) as client:
        db = client.rehearsal_only
        assert not db.list_collection_names(), "requires empty isolated rehearsal database"
        db[r.COLLECTION].insert_one({"_id": r.REGISTRY_ID, "days": {}})
        db.phone_log.create_index("datetime")
        db.phone_log_10min.create_index("datetime")
        ids = [ObjectId() for _ in range(3)]
        def summary(i, side):
            return {"_id": f"{side}-{i}", "uuid": "synthetic-phone",
                    "datetime": r.START.replace(hour=i), "lat": 23.1, "lon": 120.2,
                    "source_count": 1, "source_id": ids[i], "compression_version": 2,
                    "compression_mode": r.OLD_MODE if side == "old" else r.NEW_MODE}
        old = [summary(i, "old") for i in range(3)]
        new = [summary(i, "new") for i in range(3)]
        db.phone_log_10min.insert_many(old)
        monkeypatch.setattr(r, "RAW_COUNT", 3)
        monkeypatch.setattr(r, "OLD_COUNT", 3)
        tmp_path.chmod(0o700)
        batches = []
        for i in range(3):
            payload = BSON.encode({"old": [old[i]], "new": [new[i]]})
            f = tmp_path / f"{i:04d}.bson"
            r.write_private(f, payload)
            batches.append({"old": 1, "new": 1, "bytes": len(payload),
                            "sha256": hashlib.sha256(payload).hexdigest()})
        r.write_private(tmp_path / "plan.json", json.dumps({
            "date": r.DAY, "raw_sha256": r.SHA_RAW, "raw_count": 3,
            "old_count": 3, "new_count": 3, "batches": batches}).encode())
        # Load the actual ENV PhoneLog class without initializing any ENV
        # global connection or reading its .env. Only repository constructors
        # are replaced; add, heatmap, hourly and location are real methods.
        monkeypatch.setitem(sys.modules, "global_value", SimpleNamespace())
        monkeypatch.setitem(sys.modules, "log", SimpleNamespace(Log=lambda: None))
        monkeypatch.setitem(sys.modules, "thing", SimpleNamespace(Thing=lambda: None))
        spec = importlib.util.spec_from_file_location("rehearsal_env_phone_log", env_path / "phone_log.py")
        assert spec is not None and spec.loader is not None
        api = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(api)
        monkeypatch.setattr(api, "PHONE_LOG_HISTORY_RESERVED_DATES", api._reserved_history_days(r.DAY))
        monkeypatch.setattr(api, "PHONE_LOG_COMPACT_READ_ENABLED", True)
        svc = api.PhoneLog.__new__(api.PhoneLog)
        svc.client = SimpleNamespace(env=db)
        svc.phone_log_db = db.phone_log
        svc.phone_log_10min_db = db.phone_log_10min
        retained = {}
        def insert_late(hour):
            dt = r.START.replace(hour=hour)
            # External input cannot choose a source ID.
            svc.add({"_id": ids[0], "uuid": "synthetic-phone",
                     "datetime": dt, "lat": 23.2 + hour / 100, "lon": 120.3})
            doc = db.phone_log.find_one({"datetime": dt})
            assert doc is not None and r.LATE_PATTERN.fullmatch(doc["_id"])
            retained[doc["_id"]] = r.fingerprint(doc)
        monkeypatch.setattr(guard, "_ENABLED", True)
        monkeypatch.setattr(guard, "_SCOPE", (r.DAY,))
        def stats():
            return svc.get_day_hourly_stats("synthetic-phone", r.DAY)
        def check_view():
            assert stats() == {str(i): 1 for i in range(7)}
            assert svc.get_heatmap("synthetic-phone", 2024, 8) == {r.DAY: 7}
            records = svc.get_location("synthetic-phone", r.START,
                                       r.END - r.timedelta(seconds=1))
            assert len(records) == 7
            assert {round(rec["lat"], 2) for rec in records} >= {23.1, 23.23, 23.24, 23.25, 23.26}
        insert_late(3)  # already arrived before opening fence
        assert stats() == {"0": 1, "1": 1, "2": 1, "3": 1}
        assert r.execute(db, tmp_path, "new", "forward", interrupt_after=1,
                         allow_late=True)["interrupted"]
        insert_late(4)  # while mixed and interrupted
        with pytest.raises(guard.PhoneHistoryReprocessing):
            stats()
        with pytest.raises(RuntimeError, match="already owned"):
            r.execute(db, tmp_path, "new", "competitor", allow_late=True)
        # An exact original ID reappearing is not a late arrival. Do not delete it;
        # keep the fence active for manual reconciliation. Remove ONLY the test
        # fixture from this disposable DB so the successful case can resume.
        duplicate = {"_id": ids[0], "uuid": "synthetic-phone",
                     "datetime": r.START, "lat": 23.1, "lon": 120.2}
        db.phone_log.insert_one(duplicate)
        with pytest.raises(RuntimeError, match="unclassified late raw"):
            r.execute(db, tmp_path, "new", "forward", allow_late=True)
        assert db.phone_log.find_one({"_id": ids[0]}) == duplicate
        state = r._state(db, r.DAY)
        assert state is not None and state["active"]
        db.phone_log.delete_one({"_id": ids[0]})
        close = r.close_verified_fence
        def add_in_final_gap(*args):
            insert_late(5)
            return close(*args)
        monkeypatch.setattr(r, "close_verified_fence", add_in_final_gap)
        result = r.execute(db, tmp_path, "new", "forward", simulate=True, allow_late=True)
        assert result["replaced"] == 2 and result["abort_ok"]
        monkeypatch.setattr(r, "close_verified_fence", close)
        insert_late(6)  # after fence closes
        check_view()
        assert r.state_rows(db.phone_log_10min.find(r.QUERY)) == r.state_rows(new)
        assert r.execute(db, tmp_path, "new", "forward", allow_late=True)["noop"]
        r.execute(db, tmp_path, "old", "rollback", allow_late=True)
        check_view()
        assert r.state_rows(db.phone_log_10min.find(r.QUERY)) == r.state_rows(old)
        assert r.state_rows(db.phone_log.find(r.QUERY)) == retained
        # Existing scheduler and queue both select this date again, therefore
        # a future release must quarantine it in both entry points.
        db.phone_log.insert_one({"uuid": "other", "datetime": r.END, "lat": 23.1, "lon": 120.2})
        cutoff = r.END + r.timedelta(days=1)
        assert next_valid_batch_start(db.phone_log, None, cutoff, 24, 5000) == r.START
        reserved = parse_reserved_history_days("2024-08-17")
        assert next_valid_batch_start(db.phone_log, None, cutoff, 24, 5000, reserved_days=reserved) == r.END
        assert next_valid_batch_start(db.phone_log, None, cutoff, 6, 5000, reserved_days=reserved) == r.END
        assert r.next_rehearsal_unprotected_day(db, None, cutoff) == r.END
        assert r.next_rehearsal_unprotected_day(db, r.END, cutoff) == r.END

        # A second forward operation has two committed components and one old.
        result = r.execute(db, tmp_path, "new", "forward-two", interrupt_after=2,
                           allow_late=True)
        assert result["interrupted"]
        active = r._state(db, r.DAY)
        assert active and active["active"]
        revision = active["revision"]
        with pytest.raises(RuntimeError, match="owner/revision mismatch"):
            r.execute(db, tmp_path, "old", "bad-rollback", allow_late=True,
                      rollback_from="forward-two", rollback_revision=revision + 1)
        db.phone_log.insert_one(duplicate)
        # Restore even with an unclassified source; keep reads unavailable.
        result = r.execute(db, tmp_path, "old", "direct-rollback", interrupt_after=1,
                           allow_late=True, rollback_from="forward-two",
                           rollback_revision=revision)
        assert result["interrupted"]
        with pytest.raises(guard.PhoneHistoryReprocessing):
            stats()
        with pytest.raises(RuntimeError, match="unclassified late raw|already owned"):
            r.execute(db, tmp_path, "new", "forward-two", allow_late=True)
        result = r.execute(db, tmp_path, "old", "direct-rollback", allow_late=True,
                           rollback_from="forward-two", rollback_revision=revision)
        assert result["held_for_unclassified_raw"]
        assert r.state_rows(db.phone_log_10min.find(r.QUERY)) == r.state_rows(old)
        assert db.phone_log.find_one({"_id": ids[0]}) == duplicate
        with pytest.raises(guard.PhoneHistoryReprocessing):
            stats()
        # Only clean the injected fixture in this disposable DB.
        db.phone_log.delete_one({"_id": ids[0]})
        result = r.execute(db, tmp_path, "old", "direct-rollback", allow_late=True,
                           rollback_from="forward-two", rollback_revision=revision)
        assert result["replaced"] == 0
        check_view()
        assert r.state_rows(db.phone_log.find(r.QUERY)) == retained
        with pytest.raises(RuntimeError, match="retired"):
            r.execute(db, tmp_path, "new", "forward-two", allow_late=True)
        assert r.execute(db, tmp_path, "old", "direct-rollback", allow_late=True,
                         rollback_from="forward-two", rollback_revision=revision)["noop"]

        # Simulate a network acknowledgment loss by raising after MongoDB
        # actually commits. No blind replay, resume inspects sealed state.
        from pymongo.client_session import ClientSession
        from pymongo.errors import AutoReconnect, OperationFailure
        original_commit = ClientSession.commit_transaction
        faulted = False
        def commit_then_fail(session):
            nonlocal faulted
            original_commit(session)
            if not faulted:
                faulted = True
                raise AutoReconnect("synthetic lost commit acknowledgment")
        monkeypatch.setattr(ClientSession, "commit_transaction", commit_then_fail)
        with pytest.raises(AutoReconnect):
            r.execute(db, tmp_path, "new", "ack-loss", allow_late=True)
        monkeypatch.setattr(ClientSession, "commit_transaction", original_commit)
        state = r._state(db, r.DAY)
        assert state and state["active"]
        assert db.phone_log_10min.find_one({"_id": "new-0"}) is not None
        assert r.execute(db, tmp_path, "old", "ack-rollback", allow_late=True,
                         rollback_from="ack-loss", rollback_revision=state["revision"])["replaced"] == 1
        check_view()

        # A real transaction established a stale snapshot before transfer.
        # It may have read the previous owner, but its actual conditional write
        # must now conflict, so it cannot mutate compact after transfer.
        from pymongo.read_concern import ReadConcern
        from pymongo.write_concern import WriteConcern
        owner = "race-forward"
        rev = r.open_fence(db, r.DAY, owner)
        expected = r._state(db, r.DAY)
        assert expected and expected["revision"] == rev
        with client.start_session() as obsolete:
            obsolete.start_transaction(read_concern=ReadConcern("snapshot"),
                                       write_concern=WriteConcern("majority"))
            snapshot = db[r.COLLECTION].find_one({"_id": r.REGISTRY_ID}, session=obsolete)
            assert snapshot and snapshot["days"][r.DAY] == expected
            rollback_rev = r.transfer_active_fence(db, r.DAY, owner, rev, "race-rollback")
            assert rollback_rev == rev + 1
            with pytest.raises((OperationFailure, RuntimeError)):
                r.claim_batch_in_transaction(db, r.DAY, expected, obsolete)
            if obsolete.in_transaction:
                obsolete.abort_transaction()
        assert r.state_rows(db.phone_log_10min.find(r.QUERY)) == r.state_rows(old)
        r.close_verified_fence(db, r.DAY, "race-rollback", rollback_rev)

        # Reverse order: the old transaction first writes the registry. A
        # concurrent transfer must wait, or lose with no change, until that
        # transaction finishes. After transfer the old owner cannot claim.
        from concurrent.futures import ThreadPoolExecutor
        import threading
        owner = "race-held-forward"
        rev = r.open_fence(db, r.DAY, owner)
        expected = r._state(db, r.DAY)
        assert expected
        started = threading.Event()
        with ThreadPoolExecutor(max_workers=1) as pool:
            with client.start_session() as held:
                held.start_transaction(read_concern=ReadConcern("snapshot"),
                                       write_concern=WriteConcern("majority"))
                r.claim_batch_in_transaction(db, r.DAY, expected, held)
                def transfer():
                    started.set()
                    return r.transfer_active_fence(db, r.DAY, owner, rev, "race-held-rollback")
                future = pool.submit(transfer)
                assert started.wait(2)
                # The transfer cannot complete while the registry write is uncommitted.
                # A transactional write on an unrelated collection is included.
                import time
                time.sleep(0.15)
                assert not future.done()
                db.rehearsal_marker.insert_one({"_id": "old-committed-before-transfer"}, session=held)
                held.commit_transaction()
            next_rev = future.result(timeout=10)
        assert next_rev == rev + 1
        assert db.rehearsal_marker.find_one({"_id": "old-committed-before-transfer"})
        with client.start_session() as retry:
            retry.start_transaction(read_concern=ReadConcern("snapshot"),
                                    write_concern=WriteConcern("majority"))
            with pytest.raises(RuntimeError, match="fence lost"):
                r.claim_batch_in_transaction(db, r.DAY, expected, retry)
            retry.abort_transaction()
        r.close_verified_fence(db, r.DAY, "race-held-rollback", next_rev)
        check_view()

        # Resource protection stops mid-forward, leaving a recoverable fence.
        calls = 0
        def fail_budget():
            nonlocal calls
            calls += 1
            if calls >= 3:
                raise RuntimeError("synthetic writer disk headroom insufficient")
        with pytest.raises(RuntimeError, match="headroom insufficient"):
            r.execute(db, tmp_path, "new", "budget-stop", allow_late=True,
                      resource_guard=fail_budget)
        state = r._state(db, r.DAY)
        assert state and state["active"]
        assert db.phone_log_10min.find_one({"_id": "new-0"}) is not None
        assert r.execute(db, tmp_path, "old", "budget-rollback", allow_late=True,
                         rollback_from="budget-stop", rollback_revision=state["revision"],
                         resource_guard=lambda: None)["replaced"] == 1
        check_view()
