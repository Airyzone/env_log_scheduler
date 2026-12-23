"""Permanent per-day writer fence for a verified historical replacement.

This is a contract helper, not a command-line maintenance job. The caller must
verify both API slots enforce the matching reader guard before opening a fence,
hold it through the entire forward/rollback verification, and never delete it.
"""
from datetime import datetime
from hashlib import sha256
from pymongo import ReadPreference, timeout
from pymongo.read_concern import ReadConcern
from pymongo.write_concern import WriteConcern

COLLECTION = "phone_history_reprocess_fence"
REGISTRY_ID = "historical-reprocess-v1"


def _collection(database):
    return database[COLLECTION].with_options(
        read_preference=ReadPreference.PRIMARY,
        read_concern=ReadConcern("linearizable"),
        write_concern=WriteConcern(w="majority", wtimeout=5000),
    )


def _state(database, day):
    if datetime.strptime(day, "%Y-%m-%d").strftime("%Y-%m-%d") != day:
        raise ValueError("invalid maintenance day")
    with timeout(6):
        doc = _collection(database).find_one({"_id": REGISTRY_ID}, max_time_ms=5000)
    if not isinstance(doc, dict) or not isinstance(doc.get("days"), dict):
        raise RuntimeError("history fence registry not initialized")
    current = doc["days"].get(day)
    if current is not None and (
        not isinstance(current, dict)
        or type(current.get("revision")) is not int
        or current["revision"] < 1
        or type(current.get("active")) is not bool
        or not isinstance(current.get("operation_id"), str)
    ):
        raise RuntimeError("invalid history fence state")
    return current


def _retired_key(day, operation_id):
    # Registry is permanent: a superseded writer must never regain ownership,
    # even after the rollback closes. The hash avoids Mongo field-name syntax.
    return f"retired_operations.{day}.{sha256(operation_id.encode()).hexdigest()}"


def open_fence(database, day, operation_id):
    """Caller supplies a durable unique operation ID; retry same ID on ambiguity."""
    if not isinstance(operation_id, str) or not operation_id:
        raise ValueError("operation ID required")
    current = _state(database, day)
    key = f"days.{day}"
    if current is not None:
        if current["active"] and current["operation_id"] == operation_id:
            return current["revision"]
        if current["active"] or current["operation_id"] == operation_id:
            raise RuntimeError("history fence already owned or operation finalized")
    rev = 1 if current is None else current["revision"] + 1
    condition = {"$exists": False} if current is None else current
    with timeout(6):
        result = _collection(database).update_one(
            {"_id": REGISTRY_ID, key: condition, _retired_key(day, operation_id): {"$exists": False}},
            {"$set": {key: {"active": True, "revision": rev, "operation_id": operation_id}}},
        )
    if result.matched_count != 1:
        raise RuntimeError("history fence changed concurrently or operation retired")
    # Majority write acknowledgment plus linearizable readback are mandatory.
    if _state(database, day) != {"active": True, "revision": rev, "operation_id": operation_id}:
        raise RuntimeError("history fence did not remain owned")
    return rev


def close_verified_fence(database, day, operation_id, revision):
    """Call only after full forward or full reverse manifest reconciliation."""
    expected = {"active": True, "revision": revision, "operation_id": operation_id}
    final = dict(expected, active=False, revision=revision + 1)
    current = _state(database, day)
    if current == final:
        return
    if current != expected:
        raise RuntimeError("history fence ownership mismatch")
    key = f"days.{day}"
    with timeout(6):
        result = _collection(database).update_one(
            {"_id": REGISTRY_ID, key: expected}, {"$set": {key: final}},
        )
    if result.matched_count != 1 or _state(database, day) != final:
        raise RuntimeError("historical fence close not verified")


def transfer_active_fence(database, day, old_operation, old_revision, rollback_operation):
    """Explicitly supersede a verified active forward owner without opening reads.

    Only call after verifying the same sealed plan and rollback direction.
    The original owner/revision and new unique operation ID are mandatory;
    retry the same transfer on ambiguous acknowledgment. Never clear retired.
    """
    if (not isinstance(old_operation, str) or not old_operation
            or not isinstance(rollback_operation, str) or not rollback_operation
            or old_operation == rollback_operation or type(old_revision) is not int
            or old_revision < 1):
        raise ValueError("invalid history fence transfer")
    expected = {"active": True, "revision": old_revision, "operation_id": old_operation}
    final = {"active": True, "revision": old_revision + 1, "operation_id": rollback_operation}
    current = _state(database, day)
    key, retired = f"days.{day}", _retired_key(day, old_operation)
    if current == final:
        with timeout(6):
            found = _collection(database).find_one({"_id": REGISTRY_ID, retired: True},
                                                   {"_id": 1}, max_time_ms=5000)
        if not found:
            raise RuntimeError("active rollback transfer not recorded")
        return final["revision"]
    if current != expected:
        raise RuntimeError("active forward owner/revision mismatch")
    with timeout(6):
        result = _collection(database).update_one(
            {"_id": REGISTRY_ID, key: expected, retired: {"$exists": False},
             _retired_key(day, rollback_operation): {"$exists": False}},
            {"$set": {key: final, retired: True}},
        )
    if result.matched_count != 1 or _state(database, day) != final:
        raise RuntimeError("active rollback transfer not verified")
    return final["revision"]


def claim_batch_in_transaction(database, day, expected, session):
    """Force an actual write conflict with owner transfer/close in every txn.

    A snapshot read of the registry is insufficient: old writes can commit
    following transfer unless they also write that exact registry document.
    The independent serial must not modify the visible day revision.
    """
    if not session.in_transaction or expected.get("active") is not True:
        raise RuntimeError("active transaction fence required")
    result = database[COLLECTION].update_one(
        {"_id": REGISTRY_ID, f"days.{day}": expected},
        {"$inc": {"batch_serial": 1}}, session=session,
    )
    if result.matched_count != 1 or result.modified_count != 1:
        raise RuntimeError("transaction fence lost")
