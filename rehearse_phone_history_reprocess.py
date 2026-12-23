"""Exact 2024-08-17 reversible hybrid history rehearsal.

Deliberately restricted to an isolated loopback MongoDB 4.4.29 replica set.
No production CLI, connection defaults, scheduler integration or raw deletion.
Private plans contain full original summaries: never publish or commit them.
"""
import argparse
from collections import Counter, defaultdict
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta
import fcntl
import hashlib
import json
import os
import re
import uuid
from pathlib import Path
import shutil
import tempfile
import stat
import time
import resource
import sys
from urllib.parse import urlsplit
from typing import Any

from bson import BSON, decode_file_iter
from pymongo import MongoClient, ReadPreference
from pymongo.read_concern import ReadConcern
from pymongo.write_concern import WriteConcern

from compress_phone_log import BatchSpool, batch_query, compress_batch, target_document, chunks, next_valid_batch_start
from phone_path_compression import CompressionPolicy, normalize_record
from phone_history_reprocess_fence import (
    COLLECTION, REGISTRY_ID, _state, open_fence, close_verified_fence,
    transfer_active_fence, claim_batch_in_transaction,
)

DAY = "2024-08-17"
START = datetime.fromisoformat(DAY)
END = START + timedelta(days=1)
QUERY = batch_query(START, END)
OLD_MODE = "adaptive_movement_turn_beacon"
NEW_MODE = "adaptive_gps_hybrid"
MAX_OLD, MAX_BYTES = 5000, 2 * 1024**2
RAW_COUNT, OLD_COUNT = 260557, 230552
MAX_PLAN_BYTES = 256 * 1024**2
MAX_MANIFEST_BYTES = 512 * 1024
MAX_BATCHES = 4096
MIB = 1024**2
GIB = 1024**3
LATE_PREFIX = "late-phone-v1:"
LATE_PATTERN = re.compile(r"late-phone-v1:[0-9a-f]{32}\Z")
SHA_RAW = "bf4da475cfb19638ab78ae6c9d01a073a7da8216f721fa9d0634cf90a6ebc2fd"


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def private_file(path):
    st = path.lstat()
    require(stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() and not st.st_mode & 0o077,
            "non-private or invalid file")


def private_directory(path):
    st = path.lstat()
    require(stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid() and not st.st_mode & 0o077,
            "non-private or invalid directory")
    require(shutil.disk_usage(path).free >= 2 * 1024**3, "insufficient private spool space")


def sha_file(path):
    private_file(path)
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def write_private(path, content):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as target:
        target.write(content)
        target.flush()
        os.fsync(target.fileno())


def canonical(x: Any) -> Any:
    if isinstance(x, dict):
        return {key: canonical(x[key]) for key in sorted(x)}
    if isinstance(x, list):
        return [canonical(v) for v in x]
    return x


def fingerprint(row):
    return hashlib.sha256(BSON.encode(canonical(row))).digest()


def state_rows(rows):
    result = {}
    for row in rows:
        identity = row["_id"]
        require(identity not in result, "duplicate compact ID")
        result[identity] = fingerprint(row)
    return result


def require_isolated(db):
    client = db.client
    hello = client.admin.command("hello")
    require(db.name == "rehearsal_only" and client.address is not None
            and client.address[0] == "127.0.0.1"
            and hello.get("setName") == "rs0test" and hello.get("isWritablePrimary")
            and client.server_info()["version"] == "4.4.29",
            "exact isolated loopback writable replica set/version required")


def open_isolated(uri):
    parts = urlsplit(uri)
    require(parts.scheme == "mongodb" and parts.hostname == "127.0.0.1" and parts.port
            and not parts.username and not parts.password and parts.path == "/rehearsal_only",
            "isolated loopback rehearsal database required")
    client = MongoClient(uri, directConnection=True, serverSelectionTimeoutMS=5000,
                         appname="historical-reprocess-rehearsal")
    try:
        require_isolated(client.rehearsal_only)
    except BaseException:
        client.close()
        raise
    return client


def hour(dt):
    require(isinstance(dt, datetime) and START <= dt < END, "timestamp outside exact day")
    return dt.replace(minute=0, second=0, microsecond=0)


def owners(row, source, mode):
    require(row.get("compression_version") == 2 and row.get("compression_mode") == mode,
            "unexpected compression version or mode")
    hour(row["datetime"])
    count = row.get("source_count")
    ids = row.get("source_ids") if count != 1 else [row.get("source_id")]
    require(type(count) is int and count > 0 and isinstance(ids, list) and len(ids) == count,
            "invalid source coverage")
    keys = [BatchSpool.id_key(i) for i in ids]
    require(len(set(keys)) == count and BatchSpool.id_key(row.get("source_id")) in keys,
            "duplicate or missing source anchor")
    expected = Counter()
    for key in keys:
        require(key in source and source[key][0] == row["uuid"], "source owner mismatch")
        expected[source[key][1]] += 1
    actual = Counter()
    if count == 1:
        actual[hour(row["datetime"])] = 1
    else:
        for entry in row.get("source_hour_counts", []):
            dt = entry["datetime"]
            require(dt == hour(dt) and type(entry["count"]) is int and entry["count"] > 0
                    and dt not in actual, "invalid or duplicate hourly count")
            actual[dt] = entry["count"]
    require(actual == expected, "source hour coverage mismatch")
    return keys


def build_plan(db, raw_path, source_manifest, old_path, directory):
    require_isolated(db)
    private_directory(directory)
    private_file(source_manifest)
    manifest = json.loads(source_manifest.read_text())
    require(manifest["date"] == DAY and manifest["restore_verified"] is True
            and manifest["actual_bson_roundtrip_exact"] is True
            and manifest["backup_sha256"] == SHA_RAW and manifest["source_count"] == RAW_COUNT
            and manifest["valid_source_count"] == RAW_COUNT and sha_file(raw_path) == SHA_RAW,
            "raw manifest invalid")
    require(raw_path.stat().st_size == manifest["bytes"], "raw size mismatch")
    require(db.raw_backup.count_documents({}) == RAW_COUNT
            and db.phone_log_10min.count_documents(QUERY) == OLD_COUNT
            and db.phone_log.count_documents(QUERY) == 0, "rehearsal initial state mismatch")
    source = {}
    with raw_path.open("rb") as raw:
        for row in decode_file_iter(raw):
            n = normalize_record(row)
            if n is None:
                raise RuntimeError("invalid source")
            key = BatchSpool.id_key(n["_id"])
            require(key not in source, "duplicate raw source")
            source[key] = (n["uuid"], hour(n["datetime"]))
    digest = hashlib.sha256()
    for key in sorted(source):
        digest.update(key)
    require(len(source) == RAW_COUNT and digest.hexdigest() == manifest["valid_source_ids_sha256"],
            "raw source digest mismatch")
    # Recheck independently restored full BSON in original input order (the
    # restore inserts ordered chunks; query by natural order in rehearsal).
    restored = hashlib.sha256()
    for row in db.raw_backup.find({}, batch_size=2000).sort("$natural", 1):
        restored.update(BSON.encode(row))
    require(restored.hexdigest() == SHA_RAW, "restored BSON stream mismatch")

    old = list(db.phone_log_10min.find(QUERY, batch_size=2000))
    private_file(old_path)
    with old_path.open("rb") as f:
        require(state_rows(decode_file_iter(f)) == state_rows(old), "old snapshot restore mismatch")
    owner_old = {}
    for idx, row in enumerate(old):
        for key in owners(row, source, OLD_MODE):
            require(key not in owner_old, "duplicate old owner")
            owner_old[key] = idx
    require(set(owner_old) == set(source), "incomplete old coverage")

    with ExitStack() as stack:
        spool = BatchSpool(stack)
        _, count, raw_m, new_m = compress_batch(db.raw_backup, START, END,
            CompressionPolicy(beacon_changes_create_anchors=False, hybrid_gps_windows=True),
            120000, spool=spool)
        new = [target_document(x, gps_first=True, hybrid=True) for x in spool.outputs()]
    require(count == RAW_COUNT and raw_m > 0 and new_m / raw_m >= .99,
            "distance or count check failed")
    parent = list(range(len(old)))
    def root(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    def union(a, b):
        parent[root(b)] = root(a)
    seen = set()
    linked = []
    for row in new:
        keys = owners(row, source, NEW_MODE)
        require(not seen.intersection(keys), "duplicate new owner")
        seen.update(keys)
        indices = [owner_old[key] for key in keys]
        for index in indices[1:]:
            union(indices[0], index)
        linked.append(indices[0])
    require(seen == set(source), "incomplete new coverage")
    old_groups = defaultdict(list)
    new_groups = defaultdict(list)
    for i, row in enumerate(old):
        old_groups[root(i)].append(row)
    for i, row in zip(linked, new):
        new_groups[root(i)].append(row)
    require(set(old_groups) == set(new_groups), "unpaired components")
    # IDs shared between different ownership groups would invalidate CAS.
    membership = {}
    payloads = []
    cur_old, cur_new = [], []
    size = 0
    for group in old_groups:
        a, b = old_groups[group], new_groups[group]
        for row in a + b:
            require(membership.setdefault(row["_id"], group) == group,
                    "compact ID crosses components")
        nbytes = sum(len(BSON.encode(x)) + 10 for x in a + b)
        require(len(a) <= MAX_OLD and nbytes < MAX_BYTES - 64, "oversized component")
        if cur_old and (len(cur_old) + len(a) > MAX_OLD or size + nbytes >= MAX_BYTES - 64):
            payloads.append((cur_old, cur_new))
            cur_old, cur_new, size = [], [], 0
        cur_old.extend(a)
        cur_new.extend(b)
        size += nbytes
    if cur_old:
        payloads.append((cur_old, cur_new))
    entries = []
    total = 0
    for index, (a, b) in enumerate(payloads):
        data = BSON.encode({"old": a, "new": b})
        require(len(data) <= MAX_BYTES, "transaction byte limit")
        path = directory / f"{index:04d}.bson"
        write_private(path, data)
        total += len(data)
        require(total <= MAX_PLAN_BYTES, "plan size bound")
        entries.append({"sha256": sha_file(path), "old": len(a), "new": len(b), "bytes": len(data)})
    plan = {"date": DAY, "raw_sha256": SHA_RAW, "raw_count": RAW_COUNT,
            "source_sha256": digest.hexdigest(), "old_snapshot_sha256": sha_file(old_path),
            "old_count": len(old), "new_count": len(new), "components": len(old_groups),
            "distance_ratio": new_m / raw_m, "batches": entries}
    write_private(directory / "plan.json", json.dumps(plan, sort_keys=True).encode())
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    return plan


def checked_plan(directory):
    private_directory(directory)
    private_file(directory / "plan.json")
    manifest = directory / "plan.json"
    require(0 < manifest.stat().st_size <= MAX_MANIFEST_BYTES, "plan manifest size limit")
    plan = json.loads(manifest.read_text())
    require(isinstance(plan.get("batches"), list) and 0 < len(plan["batches"]) <= MAX_BATCHES,
            "plan batch count limit")
    require(plan["date"] == DAY and plan["raw_sha256"] == SHA_RAW
            and plan["raw_count"] == RAW_COUNT and plan["old_count"] == OLD_COUNT
            and sum(e["old"] for e in plan["batches"]) == OLD_COUNT
            and sum(e["new"] for e in plan["batches"]) == plan["new_count"]
            and sum(e["bytes"] for e in plan["batches"]) <= MAX_PLAN_BYTES,
            "manifest mismatch")
    for index, entry in enumerate(plan["batches"]):
        path = directory / f"{index:04d}.bson"
        require(0 < entry["old"] <= MAX_OLD and 0 < entry["new"]
                and 0 < entry["bytes"] <= MAX_BYTES and path.stat().st_size == entry["bytes"]
                and sha_file(path) == entry["sha256"], "batch integrity failure")
    return plan


def batch(directory, plan, index):
    path = directory / f"{index:04d}.bson"
    private_file(path)
    require(0 < path.stat().st_size <= MAX_BYTES, "batch byte limit")
    data = path.read_bytes()
    e = plan["batches"][index]
    require(len(data) == e["bytes"] and hashlib.sha256(data).hexdigest() == e["sha256"],
            "batch changed after validation")
    rows = BSON(data).decode()
    require(len(rows["old"]) == e["old"] and len(rows["new"]) == e["new"], "batch size changed")
    return rows


def classify(collection, rows, session=None):
    old, new = state_rows(rows["old"]), state_rows(rows["new"])
    ids = list(old.keys() | new.keys())
    current = state_rows(collection.find({"_id": {"$in": ids}}, session=session))
    if current == old:
        return "old"
    if current == new:
        return "new"
    raise RuntimeError("mixed or unexpected component state")


def late_source_id():
    """Reserved namespace for future app writers, never a client-supplied id.

    Prototype only: both live API slots and all maintenance writers must adopt
    the exact-day policy before allowing a production replacement.
    """
    return LATE_PREFIX + uuid.uuid4().hex


def check_original_namespace(directory, plan):
    # The reader compares str(_id), not just BSON type. No source in either
    # sealed representation may use the reserved prefix.
    for i in range(len(plan["batches"])):
        rows = batch(directory, plan, i)
        for side in ("old", "new"):
            for row in rows[side]:
                ids = row.get("source_ids") if row.get("source_count") != 1 else [row.get("source_id")]
                require(isinstance(ids, list) and len(ids) == row.get("source_count"),
                        "invalid sealed source identities")
                require(all(value is not None and not str(value).startswith(LATE_PREFIX)
                            for value in ids), "reserved late namespace overlaps original source")


class UnclassifiedRaw(RuntimeError):
    """Source cannot be classified as a disjoint append-only late record."""


def check_raw(db, allow_late=False):
    if not allow_late:
        if db.phone_log.count_documents(QUERY) != 0:
            raise UnclassifiedRaw("late raw present; refuse replacement")
        return
    # Existing raw is append-only for this exact day; never delete or rewrite
    # it. Unknown or legacy IDs are not silently counted as new arrivals.
    # A supported concurrent writer can only add namespaced IDs, so arrivals
    # even after this check do not invalidate the sealed original ownership.
    for row in db.phone_log.find(QUERY, {"_id": 1}):
        identity = row["_id"]
        if not isinstance(identity, str) or LATE_PATTERN.fullmatch(identity) is None:
            raise UnclassifiedRaw("unclassified late raw; preserve and refuse replacement")


def next_rehearsal_unprotected_day(db, start, cutoff):
    """Show exact-day quarantine for scheduler and queue selection.

    Not connected to either live entry point. The protected range must remain
    reserved even when the historical read fence is inactive.
    """
    require_isolated(db)
    candidate = next_valid_batch_start(db.phone_log, start, cutoff, 24, 5000)
    if candidate == START:
        candidate = next_valid_batch_start(db.phone_log, END, cutoff, 24, 5000)
    return candidate


def checked_states(db, directory, plan, allow_late=False, *, allow_unknown=False):
    try:
        check_raw(db, allow_late)
    except UnclassifiedRaw:
        if not allow_unknown:
            raise
    col = db.phone_log_10min.with_options(read_concern=ReadConcern("majority"),
                                          read_preference=ReadPreference.PRIMARY)
    states = [classify(col, batch(directory, plan, i)) for i in range(len(plan["batches"]))]
    expected_count = sum(e[state] for e, state in zip(plan["batches"], states))
    require(col.count_documents(QUERY) == expected_count, "unexpected same-date rows")
    return states


@contextmanager
def plan_lock(directory):
    path = directory / "operation.lock"
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def check_writer_budget(*, root_free, root_total, data_free, data_total, mem_available, rss):
    # Conservative floor plus one GiB of transaction/backup headroom, matching
    # the existing nightly queue's capacity contract; resource values are bytes.
    for free, total in ((root_free, root_total), (data_free, data_total)):
        require(type(free) is int and type(total) is int and 0 < free <= total
                and free >= max(6 * GIB, total // 5) + GIB, "writer disk headroom insufficient")
    require(type(mem_available) is int and mem_available >= 512 * MIB,
            "writer available memory insufficient")
    require(type(rss) is int and 0 < rss <= 192 * MIB, "writer RSS budget exceeded")


def linux_writer_budget(root_spool, data_volume):
    """Read actual Linux resource limits. Never infer Mongo volume from spool.
    
    A future production runner must independently verify its host/data mount
    and invoke this before opening a fence and between every batch.
    """
    require(sys.platform.startswith("linux"), "Linux host resource probe required")
    root, data = shutil.disk_usage(root_spool), shutil.disk_usage(data_volume)
    with open("/proc/meminfo", encoding="ascii") as source:
        values = [line.split()[1] for line in source if line.startswith("MemAvailable:")]
    require(len(values) == 1, "host available memory unknown")
    check_writer_budget(root_free=root.free, root_total=root.total,
                        data_free=data.free, data_total=data.total,
                        mem_available=int(values[0]) * 1024,
                        rss=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024)


def publish_sealed_plan(parent, name, build):
    """Build privately, verify and atomically rename on the same filesystem.

    Parent must be owned/private and durable. Existing final plans are never
    overwritten, partial staging remains nonpublished for inspection. All
    supported publishers take this parent lock. No production transfer here.
    """
    private_directory(parent)
    require(isinstance(name, str) and name not in ("", ".", "..")
            and Path(name).name == name and not name.startswith("."), "invalid plan name")
    destination = parent / name
    with plan_lock(parent):
        require(not os.path.lexists(destination), "published plan already exists")
        staging = Path(tempfile.mkdtemp(prefix=".staging-", dir=parent))
        private_directory(staging)
        build(staging)
        plan = checked_plan(staging)
        checksum = sha_file(staging / "plan.json")
        # All files must have been fsynced by the builder. The manifest is
        # the last file published; sync directories around atomic rename.
        fd = os.open(staging, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        require(not os.path.lexists(destination), "published plan already exists")
        os.rename(staging, destination)
        fd = os.open(parent, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        require(sha_file(destination / "plan.json") == checksum, "published manifest mismatch")
        checked_plan(destination)
        return destination, plan, checksum


def bound_operation(op_id, direction, plan_sha, allow_late):
    require(isinstance(op_id, str) and 0 < len(op_id) <= 128, "invalid operation ID")
    return f"{op_id}:{direction}:{plan_sha}" + (":append-only-late-v1" if allow_late else "")


def execute(db, directory, direction, op_id, interrupt_after=None, simulate=False, *,
            allow_late=False, rollback_from=None, rollback_revision=None, resource_guard=None):
    require_isolated(db)
    require(direction in ("old", "new") and isinstance(op_id, str) and 0 < len(op_id) <= 128,
            "invalid rehearsal direction or operation ID")
    recovering = rollback_from is not None or rollback_revision is not None
    require(not recovering or (direction == "old" and isinstance(rollback_from, str)
                               and rollback_from != op_id and type(rollback_revision) is int
                               and rollback_revision >= 1), "invalid direct rollback request")
    with plan_lock(directory):
        if resource_guard is not None:
            resource_guard()
        plan = checked_plan(directory)
        if allow_late:
            check_original_namespace(directory, plan)
        # Bind the durable owner to the exact verified manifest and direction.
        plan_sha = sha_file(directory / "plan.json")
        op_id = bound_operation(op_id, direction, plan_sha, allow_late)
        current = _state(db, DAY)
        if current and not current["active"] and current["operation_id"] == op_id:
            states = checked_states(db, directory, plan, allow_late)
            require(all(x == direction for x in states), "finalized operation manifest mismatch")
            return {"noop": True, "replaced": 0}
        if recovering:
            previous = bound_operation(rollback_from, "new", plan_sha, allow_late)
            revision = transfer_active_fence(db, DAY, previous, rollback_revision, op_id)
        else:
            checked_states(db, directory, plan, allow_late)
            revision = open_fence(db, DAY, op_id)
        expected = {"active": True, "revision": revision, "operation_id": op_id}
        # Classify AFTER ownership is established. An obsolete writer may have
        # committed another whole batch before the transfer, never afterwards.
        states = checked_states(db, directory, plan, allow_late, allow_unknown=recovering)
        col = db.phone_log_10min
        count, max_elapsed, ambiguous, abort_ok = 0, 0., False, False
        for i, state in enumerate(states):
            if resource_guard is not None:
                resource_guard()
            require(_state(db, DAY) == expected, "fence lost")
            try:
                check_raw(db, allow_late)
            except UnclassifiedRaw:
                if not recovering:
                    raise
            if state == direction:
                continue
            rows = batch(directory, plan, i)
            before = time.monotonic()
            with db.client.start_session() as session:
                session.start_transaction(read_concern=ReadConcern("snapshot"),
                                          write_concern=WriteConcern("majority", wtimeout=5000),
                                          read_preference=ReadPreference.PRIMARY)
                try:
                    claim_batch_in_transaction(db, DAY, expected, session)
                    require(classify(col, rows, session) == state, "concurrent data change")
                    require(col.delete_many({"_id": {"$in": [x["_id"] for x in rows[state]]}},
                                             session=session).deleted_count == len(rows[state]),
                            "transaction delete mismatch")
                    col.insert_many(rows[direction], session=session, ordered=True)
                    require(classify(col, rows, session) == direction, "transaction verification mismatch")
                    if simulate and not abort_ok:
                        session.abort_transaction()
                        require(classify(col, rows) == state, "abort did not restore exact original")
                        abort_ok = True
                        # Re-enter on a fresh transaction (same batch).
                    else:
                        session.commit_transaction()
                        if simulate and not ambiguous:
                            ambiguous = True
                            # Simulate loss of a commit acknowledgment AFTER commit.
                            # Classification is the recovery mechanism; no blind replay.
                            require(classify(col, rows) == direction, "ambiguous commit did not reconcile")
                except BaseException:
                    if session.in_transaction:
                        session.abort_transaction()
                    raise
            if simulate and abort_ok and classify(col, rows) == state:
                # same transaction retried; previous explicit abort is independently verified
                with db.client.start_session() as s:
                    with s.start_transaction(read_concern=ReadConcern("snapshot"),
                                             write_concern=WriteConcern("majority", wtimeout=5000)):
                        claim_batch_in_transaction(db, DAY, expected, s)
                        require(classify(col, rows, s) == state, "retry state mismatch")
                        require(col.delete_many({"_id": {"$in": [x["_id"] for x in rows[state]]}},
                                                session=s).deleted_count == len(rows[state]), "retry delete mismatch")
                        col.insert_many(rows[direction], session=s)
                        require(classify(col, rows, s) == direction, "retry verification mismatch")
            require(classify(col, rows) == direction, "post-commit state mismatch")
            count += 1
            max_elapsed = max(max_elapsed, time.monotonic() - before)
            if interrupt_after and count == interrupt_after:
                return {"interrupted": True, "replaced": count, "max_seconds": max_elapsed,
                        "abort_ok": abort_ok, "commit_ack_simulated": ambiguous}
        require(all(x == direction for x in checked_states(
            db, directory, plan, allow_late, allow_unknown=recovering)), "final coverage mismatch")
        try:
            check_raw(db, allow_late)
        except UnclassifiedRaw:
            if not recovering:
                raise
            # Reversed compact is intact, but an original/unknown raw source
            # still requires reconciliation. Leave reads blocked, do not delete.
            return {"replaced": count, "held_for_unclassified_raw": True, "max_seconds": max_elapsed}
        if resource_guard is not None:
            resource_guard()
        close_verified_fence(db, DAY, op_id, revision)
        return {"replaced": count, "max_seconds": max_elapsed,
                "abort_ok": abort_ok, "commit_ack_simulated": ambiguous}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("uri")
    p.add_argument("plan_directory", type=Path)
    p.add_argument("--raw", type=Path)
    p.add_argument("--source-manifest", type=Path)
    p.add_argument("--old", type=Path)
    p.add_argument("--direction", choices=("old", "new"))
    p.add_argument("--operation-id")
    args = p.parse_args()
    with open_isolated(args.uri) as client:
        db = client.rehearsal_only
        if args.raw and args.source_manifest and args.old and not args.direction:
            _, plan, _ = publish_sealed_plan(
                args.plan_directory.parent, args.plan_directory.name,
                lambda staging: build_plan(db, args.raw, args.source_manifest, args.old, staging),
            )
            print(json.dumps({k: v for k, v in plan.items() if k != "batches"} |
                             {"batches": len(plan["batches"])}))
        elif args.direction and args.operation_id and not any((args.raw, args.old, args.source_manifest)):
            print(json.dumps(execute(db, args.plan_directory, args.direction, args.operation_id)))
        else:
            p.error("choose plan creation or existing plan direction and unique operation ID")


if __name__ == "__main__":
    main()
