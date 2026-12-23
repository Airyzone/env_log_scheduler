"""Safely compress historical env.phone_log records.

The command is dry-run by default.  In execute mode it writes adaptive path
points to env.phone_log_10min, verifies source coverage using source_count,
and only then deletes valid source rows from the processed time batch.
Invalid source rows are reported and deliberately retained for a separate
cleanup decision.
"""

import argparse
from contextlib import ExitStack
from datetime import datetime, timedelta
import hashlib
import json
from pathlib import Path
import os
import shutil
import sqlite3
import tempfile
from itertools import islice
import sys
import time
from typing import Any, Container, Dict, Iterable, Iterator, List, Optional, Tuple
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import pymongo
from bson import BSON
from pymongo import UpdateOne
from pymongo.errors import PyMongoError
from legacy_datetime import legacy_taiwan_now, parse_legacy_taiwan_datetime

from phone_path_compression import (
    AdaptivePhonePathCompressor,
    HybridPhonePathCompressor,
    CompressionPolicy,
    haversine_meters,
    normalize_record,
)


DEFAULT_MONGODB_URL = "mongodb://env.airyzone.com:27017/env?directConnection=true"
RAW_COLLECTION = "phone_log"
COMPACT_COLLECTION = "phone_log_10min"
RAW_DATETIME_INDEX = "datetime_1"
COMPACT_DATETIME_INDEX = "datetime_1"
COMPACT_UUID_DATETIME_INDEX = "uuid_1_datetime_1"
INTERVAL_HOURS = 24


class SpoolError(Exception):
    """暫存超出安全範圍，保留來源並停止這次排程。"""


def chunks(items: Iterable[Any], size: int) -> Iterator[List[Any]]:
    cursor = iter(items)
    while part := list(islice(cursor, size)):
        yield part


class BatchSpool:
    """以私有磁碟暫存完整批次；不持久化重跑進度。"""

    MAX_BYTES = 512 * 1024**2
    MIN_REMAINING_BYTES = 1024**3

    def __init__(self, stack: ExitStack) -> None:
        # Linux 的 /tmp 可能是 tmpfs，避免把暫存放回記憶體。
        base_dir = "/var/tmp" if sys.platform == "linux" else None
        directory = stack.enter_context(
            tempfile.TemporaryDirectory(prefix="phone-log-", dir=base_dir)
        )
        if shutil.disk_usage(directory).free < self.MAX_BYTES + self.MIN_REMAINING_BYTES:
            raise SpoolError("暫存磁碟空間不足，未寫入摘要或刪除來源")
        self.db = sqlite3.connect(os.path.join(directory, "batch.sqlite3"))
        stack.callback(self.db.close)
        # 暫存檔可重新建立，不需要復原日誌；不把 SQLite 暫存搬到 RAM。
        self.db.execute("PRAGMA journal_mode=OFF")
        self.db.execute("PRAGMA temp_store=FILE")
        self.db.execute("PRAGMA cache_size=-4096")
        page_size = self.db.execute("PRAGMA page_size").fetchone()[0]
        self.db.execute(f"PRAGMA max_page_count={self.MAX_BYTES // page_size}")
        self.db.executescript("""
            CREATE TABLE results (
                seq INTEGER PRIMARY KEY, uuid TEXT NOT NULL,
                dt TEXT NOT NULL, doc BLOB NOT NULL
            );
            CREATE INDEX results_order ON results(uuid, dt, seq);
            CREATE TABLE owners (key BLOB PRIMARY KEY, prior INTEGER NOT NULL)
            WITHOUT ROWID;
        """)
        self.reset()

    def reset(self) -> None:
        self.db.execute("DELETE FROM results")
        self.db.execute("DELETE FROM owners")
        self.db.commit()
        self.output_count = 0
        self.new_owners = 0
        self.prior_owners = 0

    @staticmethod
    def id_key(identity: Any) -> bytes:
        return BSON.encode({"id": identity})

    def __contains__(self, identity: Any) -> bool:
        return bool(self.prior_owners and self.db.execute(
            "SELECT 1 FROM owners WHERE key = ? AND prior = 1",
            (self.id_key(identity),),
        ).fetchone())

    def store_owners(self, row: Dict[str, Any], *, prior: bool) -> None:
        count = row.get("source_count")
        ids = row.get("source_ids", [row.get("source_id")])
        if type(count) is not int or count < 1 or not isinstance(ids, list) or len(ids) != count or None in ids:
            raise SpoolError("來源識別資訊不完整，保留 raw")
        try:
            self.db.executemany(
                "INSERT INTO owners VALUES (?, ?)",
                ((self.id_key(i), int(prior)) for i in ids),
            )
        except sqlite3.IntegrityError as exc:
            raise SpoolError("來源識別資訊重複，保留 raw") from exc
        if prior:
            self.prior_owners += count
        else:
            self.new_owners += count

    def append(self, output: Dict[str, Any]) -> None:
        self.store_owners(output, prior=False)
        self.db.execute(
            "INSERT INTO results(uuid, dt, doc) VALUES (?, ?, ?)",
            (output["uuid"], output["datetime"].isoformat(), BSON.encode(output)),
        )
        self.output_count += 1

    def outputs(self, *, chronological: bool = False) -> Iterator[Dict[str, Any]]:
        order = "uuid, dt, seq" if chronological else "seq"
        for (document,) in self.db.execute(f"SELECT doc FROM results ORDER BY {order}"):
            yield dict(BSON(document).decode())

    def owner_ids_digest(self) -> str:
        digest = hashlib.sha256()
        # BSON ID records are length-delimited and sorted by binary key.
        for (key,) in self.db.execute("SELECT key FROM owners ORDER BY key"):
            digest.update(key)
        return digest.hexdigest()

    def ids(self, *, prior_only: bool = False) -> Iterator[Any]:
        where = " WHERE prior = 1" if prior_only else ""
        for (key,) in self.db.execute("SELECT key FROM owners" + where + " ORDER BY key"):
            yield BSON(key).decode()["id"]


def emit(event: str, **fields: Any) -> None:
    print(
        json.dumps(
            {"event": event, **fields},
            ensure_ascii=False,
            default=lambda value: value.isoformat()
            if isinstance(value, datetime)
            else str(value),
        ),
        flush=True,
    )


def parse_datetime(value: str) -> datetime:
    try:
        # Keep the legacy Mongo storage clock: naive input is Taiwan wall
        # time; aware input is converted to Taiwan before tzinfo is removed.
        parsed = parse_legacy_taiwan_datetime(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            "時間格式必須是 ISO 8601，例如 2026-06-29T03:00:00"
        ) from exc
    return parsed


def floor_to_batch(value: datetime, batch_hours: int) -> datetime:
    day_start = value.replace(hour=0, minute=0, second=0, microsecond=0)
    elapsed_hours = int((value - day_start).total_seconds() // 3600)
    batch_start_hour = (elapsed_hours // batch_hours) * batch_hours
    return day_start + timedelta(hours=batch_start_hour)


def ensure_direct_connection(uri: str) -> str:
    """Prevent a replica set's internal 127.0.0.1 address from being followed."""

    parts = urlsplit(uri)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query.setdefault("directConnection", "true")
    path = parts.path or "/env"
    return urlunsplit(
        (parts.scheme, parts.netloc, path, urlencode(query), parts.fragment)
    )


def batch_query(start: datetime, end: datetime) -> Dict[str, Any]:
    return {"datetime": {"$gte": start, "$lt": end}}


def valid_query(start: datetime, end: datetime) -> Dict[str, Any]:
    query = batch_query(start, end)
    query.update(
        {
            "uuid": {"$type": "string", "$ne": ""},
            "lat": {"$type": "number", "$ne": 0},
            "lon": {"$type": "number", "$ne": 0},
        }
    )
    return query


def parse_reserved_history_days(value: str) -> frozenset[datetime]:
    """Explicit exact-day maintenance quarantine; remains after fence closes."""
    days = set()
    for item in value.split(","):
        day = item.strip()
        if not day:
            continue
        parsed = datetime.strptime(day, "%Y-%m-%d")
        if parsed.strftime("%Y-%m-%d") != day:
            raise ValueError("invalid reserved phone history date")
        days.add(parsed)
    return frozenset(days)


def next_valid_batch_start(
    raw_collection: Any,
    start: Optional[datetime],
    cutoff: datetime,
    batch_hours: int,
    max_time_ms: int,
    *,
    reserved_days: frozenset[datetime] = frozenset(),
) -> Optional[datetime]:
    """從仍未處理的有效 raw 續跑，略過明確保留的歷史回補日期。"""
    lower = start or datetime.min
    while lower < cutoff:
        oldest = raw_collection.find_one(
            valid_query(lower, cutoff),
            {"_id": 0, "datetime": 1},
            sort=[("datetime", pymongo.ASCENDING)],
            hint=RAW_DATETIME_INDEX,
            max_time_ms=max_time_ms,
        )
        if oldest is None:
            return None
        timestamp = oldest.get("datetime")
        if not isinstance(timestamp, datetime):
            raise ValueError("有效 phone_log 的 datetime 必須是 BSON date")
        day = timestamp.replace(hour=0, minute=0, second=0, microsecond=0)
        if day in reserved_days:
            lower = day + timedelta(days=1)
            continue
        return floor_to_batch(timestamp, batch_hours)
    return None


def source_pipeline(start: datetime, end: datetime) -> List[Dict[str, Any]]:
    return [
        {"$match": valid_query(start, end)},
        # Sorting only by datetime lets the existing datetime_1 index narrow
        # the scan. Each UUID keeps chronological order even when UUIDs are
        # interleaved, so the Python compressors can run independently.
        {"$sort": {"datetime": 1, "_id": 1}},
        {
            "$project": {
                "_id": 1,
                "uuid": 1,
                "datetime": 1,
                "lat": 1,
                "lon": 1,
                "beacon_id": 1,
                "beacon_ids": 1,
            }
        },
    ]


def compress_batch(
    raw_collection: Any,
    start: datetime,
    end: datetime,
    policy: CompressionPolicy,
    max_time_ms: int,
    excluded_source_ids: Optional[Container[Any]] = None,
    spool: Optional[BatchSpool] = None,
) -> Tuple[List[Dict[str, Any]], int, float, float]:
    compressors: Dict[str, AdaptivePhonePathCompressor] = {}
    hybrids: Dict[str, HybridPhonePathCompressor] = {}
    buffered_rows = 0
    compacted: List[Dict[str, Any]] = []
    append_output = compacted.append if spool is None else spool.append
    source_valid_count = 0
    source_distance_meters = 0.0
    previous_source_by_uuid: Dict[str, Dict[str, Any]] = {}
    cursor = raw_collection.aggregate(
        source_pipeline(start, end),
        allowDiskUse=True,
        maxTimeMS=max_time_ms,
    ).batch_size(5000)
    try:
        for record in cursor:
            if excluded_source_ids and record.get("_id") in excluded_source_ids:
                continue
            uuid = str(record.get("uuid") or "").strip()
            source_valid_count += 1
            normalized = normalize_record(record)
            if normalized is not None:
                previous_source = previous_source_by_uuid.get(uuid)
                if previous_source is not None:
                    source_distance_meters += haversine_meters(
                        previous_source, normalized
                    )
                previous_source_by_uuid[uuid] = normalized
            if policy.hybrid_gps_windows:
                hybrid = hybrids.get(uuid)
                if hybrid is None:
                    if len(hybrids) >= 1024:
                        raise SpoolError("hybrid UUID limit exceeded")
                    hybrid = hybrids[uuid] = HybridPhonePathCompressor(policy)
                before = hybrid.retained_rows
                try:
                    if len(BSON.encode(record)) > 4096:
                        raise SpoolError("hybrid input row byte limit exceeded")
                    for output in hybrid.add(record):
                        append_output(output)
                except ValueError as exc:
                    raise SpoolError(str(exc)) from exc
                buffered_rows += hybrid.retained_rows - before
                if buffered_rows > 32768:
                    raise SpoolError("hybrid global retained row limit exceeded")
            else:
                compressor = compressors.get(uuid)
                if compressor is None:
                    compressor = compressors[uuid] = AdaptivePhonePathCompressor(policy)
                output = compressor.add(record)
                if output is not None:
                    append_output(output)
    finally:
        cursor.close()

    for hybrid in hybrids.values():
        for output in hybrid.finish():
            append_output(output)

    for compressor in compressors.values():
        output = compressor.finish()
        if output is not None:
            append_output(output)

    previous_compact_by_uuid: Dict[str, Dict[str, Any]] = {}
    compressed_distance_meters = 0.0
    ordered_outputs = (
        sorted(compacted, key=lambda item: (item["uuid"], item["datetime"]))
        if spool is None else spool.outputs(chronological=True)
    )
    for output in ordered_outputs:
        previous_compact = previous_compact_by_uuid.get(output["uuid"])
        if previous_compact is not None:
            compressed_distance_meters += haversine_meters(
                previous_compact, output
            )
        previous_compact_by_uuid[output["uuid"]] = output

    return (
        compacted,
        source_valid_count,
        source_distance_meters,
        compressed_distance_meters,
    )


def target_document(
    output: Dict[str, Any], *, gps_first: bool = False, hybrid: bool = False
) -> Dict[str, Any]:
    source_id = output.get("source_id")
    identity = "|".join(
        (
            str(output["uuid"]),
            output["datetime"].isoformat(),
            str(source_id),
        )
    )
    document = dict(output)
    document["_id"] = identity
    document["compression_version"] = 2
    document["compression_mode"] = (
        "adaptive_gps_hybrid" if hybrid else (
            "adaptive_gps_first" if gps_first else "adaptive_movement_turn_beacon"
        )
    )
    return document


def represented_count(collection: Any, start: datetime, end: datetime) -> int:
    rows = list(
        collection.aggregate(
            [
                {"$match": batch_query(start, end)},
                {
                    "$group": {
                        "_id": None,
                        "represented": {
                            "$sum": {"$ifNull": ["$source_count", 0]}
                        },
                    }
                },
            ],
            allowDiskUse=True,
        )
    )
    return int(rows[0]["represented"]) if rows else 0


def write_compacted(
    collection: Any,
    outputs: Iterable[Dict[str, Any]],
    batch_size: int = 500,
    *,
    gps_first: bool = False,
    hybrid: bool = False,
) -> int:
    written = 0
    for batch in chunks(
        (target_document(output, gps_first=gps_first, hybrid=hybrid) for output in outputs),
        batch_size,
    ):
        operations = [
            UpdateOne({"_id": document["_id"]}, {"$set": document}, upsert=True)
            for document in batch
        ]
        if operations:
            collection.bulk_write(operations, ordered=False)
            written += len(operations)
    return written


def source_backup_matches(collection: Any, query: Dict[str, Any],
                          manifest: Dict[str, Any], max_time_ms: int) -> bool:
    """Verify exact same bounded full BSON stream as the restorable backup."""
    digest = hashlib.sha256()
    size = 0
    cursor = collection.find(query, hint=RAW_DATETIME_INDEX,
                             max_time_ms=max_time_ms, batch_size=2000)
    try:
        for row in cursor:
            data = BSON.encode(row)
            size += len(data)
            if size > 128 * 1024**2:
                return False
            digest.update(data)
    finally:
        cursor.close()
    return digest.hexdigest() == manifest["backup_sha256"]


def verified_hybrid_target(collection: Any, outputs: Iterable[Dict[str, Any]]) -> bool:
    """Confirm every persisted compact document, not merely aggregate counts."""
    for batch in chunks((target_document(row, gps_first=True, hybrid=True)
                         for row in outputs), 500):
        saved = {row["_id"]: row for row in collection.find(
            {"_id": {"$in": [row["_id"] for row in batch]}}
        )}
        if saved != {row["_id"]: row for row in batch}:
            return False
    return True


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="安全分批壓縮與清理歷史 phone_log"
    )
    parser.add_argument(
        "--cutoff",
        required=True,
        type=parse_datetime,
        help="只處理此時間以前的資料，例如 2026-07-20T00:00:00",
    )
    parser.add_argument(
        "--start",
        type=parse_datetime,
        help="指定 dry-run/手動批次起點；從範圍內最舊的有效 raw 批次開始",
    )
    parser.add_argument(
        "--batch-hours",
        type=int,
        default=INTERVAL_HOURS,
        help="每批時間範圍，預設 24 小時",
    )
    parser.add_argument(
        "--max-batches",
        type=int,
        default=1,
        help="本次最多處理幾個含有效來源的批次，預設只處理 1 批",
    )
    parser.add_argument(
        "--minimum-retention-days",
        type=int,
        default=30,
        help="cutoff 至少要保留幾天，預設 30 天",
    )
    parser.add_argument(
        "--pause-seconds",
        type=float,
        default=2.0,
        help="每批成功後暫停秒數",
    )
    parser.add_argument(
        "--max-time-ms",
        type=int,
        default=120000,
        help="單次 Mongo 查詢最長時間，預設 120 秒",
    )
    parser.add_argument(
        "--gps-first-preview",
        action="store_true",
        help="唯讀試算：Beacon 觀測不單獨產生 GPS 點，不可併用 --execute",
    )
    parser.add_argument(
        "--hybrid-preview", action="store_true",
        help="有界 GPS 混合版唯讀試算，不可併用 --execute、GPS-first 試點或預覽",
    )
    parser.add_argument(
        "--gps-first-pilot-manifest",
        type=Path,
        help="驗證過還原的單日原始備份清冊；試點一次只能處理清冊上的完整日期",
    )
    parser.add_argument(
        "--hybrid-pilot-manifest", type=Path,
        help="單日混合版試點：完整原始備份已驗證還原且內容雜湊相符",
    )
    parser.add_argument(
        "--hybrid-queue-dir", type=Path,
        help="常態混合版：依最舊有效完整日期選取已驗證還原的清冊，缺少即停止",
    )
    parser.add_argument(
        "--hybrid-data-volume", type=Path,
        help="常態混合版正式 MongoDB 資料磁碟掛載路徑",
    )
    parser.add_argument(
        "--execute",
        action="store_true",
        help="實際寫入 phone_log_10min 並刪除已驗證的 raw rows",
    )
    return parser


def verified_gps_first_recovery(args: argparse.Namespace) -> Optional[Dict[str, Any]]:
    hybrid_manifest = getattr(args, "hybrid_pilot_manifest", None)
    if hybrid_manifest and (args.gps_first_pilot_manifest or args.hybrid_preview):
        raise SystemExit("不可混用兩種試點或預覽")
    manifest_path = hybrid_manifest or args.gps_first_pilot_manifest
    if manifest_path is None:
        return None
    if not args.execute or args.gps_first_preview or args.batch_hours != 24 or args.max_batches != 1:
        raise SystemExit("GPS-first 試點必須明確執行一個完整日期")
    if args.start is None or args.start != floor_to_batch(args.start, 24) or args.cutoff != args.start + timedelta(days=1):
        raise SystemExit("GPS-first 試點時窗必須正好一個完整日期")
    try:
        if manifest_path.stat().st_size > 65_536:
            raise ValueError("清冊過大")
        manifest = json.loads(manifest_path.read_text())
        fields = ("backup_sha256", "valid_source_ids_sha256")
        if (
            manifest.get("date") != args.start.date().isoformat()
            or manifest.get("restore_verified") is not True
            or type(manifest.get("valid_source_count")) is not int
            or not 0 < manifest["valid_source_count"] <= 600_000
            or not all(isinstance(manifest.get(k), str) and len(manifest[k]) == 64
                       and all(c in "0123456789abcdef" for c in manifest[k]) for k in fields)
        ):
            raise ValueError("清冊日期、還原驗證、雜湊或來源筆數不符")
        path = Path(manifest["backup_path"])
        if not path.is_absolute() or not path.is_file() or path.stat().st_size > 128 * 1024**2:
            raise ValueError("找不到備份檔")
        with path.open("rb") as backup:
            if hashlib.file_digest(backup, "sha256").hexdigest() != manifest["backup_sha256"]:
                raise ValueError("備份雜湊不符")
        return manifest
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        raise SystemExit("GPS-first 試點未通過原始備份驗證") from None


def queue_recovery(args: argparse.Namespace, day: datetime) -> Dict[str, Any]:
    """Use only the manifest for the oldest eligible day; never skip or fall back."""
    try:
        root = args.hybrid_queue_dir.resolve(strict=True)
        volume = args.hybrid_data_volume.resolve(strict=True)
        # Leave 6 GiB and 20% free, with an additional 1 GiB batch margin.
        for path in (root, volume):
            usage = shutil.disk_usage(path)
            if usage.free < max(6 * 1024**3, usage.total // 5) + 1024**3:
                raise ValueError("常態混合版磁碟保護門檻不足")
        day_dir = root / day.date().isoformat()
        if day_dir.resolve(strict=True) != day_dir or not day_dir.is_dir():
            raise ValueError("日期備份資料夾缺少或非預期路徑")
        manifest_path = day_dir / "verified.json"
        backup_path = day_dir / "phone_log.raw.bson"
        if manifest_path.is_symlink() or backup_path.is_symlink():
            raise ValueError("備份不可為符號連結")
        if manifest_path.stat().st_size > 65_536:
            raise ValueError("清冊過大")
        manifest = json.loads(manifest_path.read_text())
        if manifest.get("backup_path") != str(backup_path):
            raise ValueError("清冊備份路徑不符")
        exact = argparse.Namespace(**vars(args))
        exact.start, exact.cutoff = day, day + timedelta(days=1)
        exact.hybrid_pilot_manifest = manifest_path
        recovery = verified_gps_first_recovery(exact)
        if recovery is None:
            raise ValueError("缺少已驗證的還原清冊")
        return recovery
    except (OSError, ValueError, TypeError, AttributeError, SystemExit):
        raise SpoolError(
            f"{day.date().isoformat()} 常態混合版備份、清冊或磁碟保護未通過；保留來源，不使用舊模式"
        ) from None


def main() -> int:
    args = build_parser().parse_args()
    if args.hybrid_queue_dir is not None or args.hybrid_data_volume is not None:
        if (
            args.hybrid_queue_dir is None or args.hybrid_data_volume is None
            or not args.hybrid_queue_dir.is_absolute()
            or not args.hybrid_data_volume.is_absolute()
            or not args.execute or args.start is not None
            or args.hybrid_preview or args.gps_first_preview
            or args.hybrid_pilot_manifest or args.gps_first_pilot_manifest
            or args.batch_hours != 24 or args.max_batches != 1
            or args.cutoff != floor_to_batch(args.cutoff, 24)
        ):
            raise SystemExit("常態混合版需獨立執行完整單日與已驗證備份隊列，不可混用模式")
    if args.hybrid_preview and (args.execute or args.gps_first_preview or args.gps_first_pilot_manifest or args.hybrid_pilot_manifest):
        raise SystemExit("混合版尚在驗證，只能單獨唯讀預覽")
    if args.gps_first_preview and args.execute:
        raise SystemExit("GPS-first 尚在驗證，只能唯讀預覽")
    if args.batch_hours <= 0 or 24 % args.batch_hours != 0:
        raise SystemExit("--batch-hours 必須是 24 的正整數因數，例如 1、6、12、24")
    if args.max_batches <= 0:
        raise SystemExit("--max-batches 必須大於 0")
    if args.minimum_retention_days < 30:
        raise SystemExit("--minimum-retention-days 不得小於 30 天")
    if args.start is not None and args.start >= args.cutoff:
        raise SystemExit("--start 必須早於 --cutoff")

    latest_allowed_cutoff = legacy_taiwan_now() - timedelta(
        days=args.minimum_retention_days
    )
    if args.cutoff > latest_allowed_cutoff:
        raise SystemExit(
            "cutoff 太新："
            f"至少必須保留 {args.minimum_retention_days} 天，"
            f"目前最晚允許 {latest_allowed_cutoff.isoformat()}"
        )

    args.gps_first_recovery = verified_gps_first_recovery(args)

    mongodb_url = ensure_direct_connection(
        os.environ.get("MONGODB_URL", DEFAULT_MONGODB_URL)
    )
    client = pymongo.MongoClient(
        mongodb_url,
        serverSelectionTimeoutMS=10000,
        appname="phone-log-compressor",
    )
    with ExitStack() as stack:
        stack.callback(client.close)
        try:
            return run(client, args)
        except (SpoolError, sqlite3.Error, OSError) as exc:
            emit("blocked", reason=f"本機暫存無法完成：{exc}")
            return 8


def run(client: Any, args: argparse.Namespace) -> int:
    with ExitStack() as stack:
        hello = client.admin.command("hello")
        if not hello.get("isWritablePrimary") and args.execute:
            raise SystemExit("目前連線節點不是 writable primary，停止清理")

        hybrid_preview = getattr(args, "hybrid_preview", False)
        hybrid_queue = getattr(args, "hybrid_queue_dir", None) is not None
        hybrid_pilot = getattr(args, "hybrid_pilot_manifest", None) is not None or hybrid_queue
        hybrid = hybrid_preview or hybrid_pilot
        if hybrid and args.execute and (hybrid_preview or (args.gps_first_recovery is None and not hybrid_queue)):
            raise SystemExit("混合版執行需要已驗證的單日備份")
        gps_first = hybrid or args.gps_first_preview or args.gps_first_recovery is not None
        reserved_days = parse_reserved_history_days(os.environ.get("PHONE_LOG_HISTORY_RESERVED_DATES", ""))
        if args.start is not None and floor_to_batch(args.start, 24) in reserved_days:
            raise SpoolError("指定日期屬於歷史回補保留範圍，不得由一般壓縮改寫")
        db = client.env
        raw_collection = db[RAW_COLLECTION]
        compact_collection = db[COMPACT_COLLECTION]
        indexes = {index["name"]: index for index in raw_collection.list_indexes()}
        if RAW_DATETIME_INDEX not in indexes:
            raise SystemExit(
                f"找不到預期的 raw phone_log 索引 {RAW_DATETIME_INDEX}，停止處理"
            )

        spool = BatchSpool(stack)
        if args.execute:
            compact_collection.create_index(
                [("uuid", pymongo.ASCENDING), ("datetime", pymongo.ASCENDING)],
                name=COMPACT_UUID_DATETIME_INDEX,
            )
            compact_collection.create_index(
                [("datetime", pymongo.ASCENDING)],
                name=COMPACT_DATETIME_INDEX,
            )

        emit(
            "preflight",
            mode="execute" if args.execute else "dry-run",
            cutoff=args.cutoff,
            batch_hours=args.batch_hours,
            max_batches=args.max_batches,
            minimum_retention_days=args.minimum_retention_days,
            start=args.start,
            replica_set=hello.get("setName"),
            compact_collection=COMPACT_COLLECTION,
            gps_first_preview=args.gps_first_preview,
            hybrid_preview=hybrid_preview,
            hybrid_pilot=hybrid_pilot,
            hybrid_queue=hybrid_queue,
            gps_first_pilot=args.gps_first_recovery is not None,
        )

        processed_batches = 0
        deleted_total = 0
        compacted_total = 0
        policy = CompressionPolicy(
            beacon_changes_create_anchors=not gps_first, hybrid_gps_windows=hybrid
        )
        next_batch_start = (
            floor_to_batch(args.start, args.batch_hours)
            if args.start is not None
            else None
        )

        while processed_batches < args.max_batches:
            # 每批直接尋找下一筆有效來源，略過空日期及刻意保留的無效 raw。
            # 核對後才刪除有效來源，因此新程序也能從剩餘 raw 安全續跑。
            batch_start = next_valid_batch_start(
                raw_collection,
                next_batch_start,
                args.cutoff,
                args.batch_hours,
                args.max_time_ms,
                reserved_days=reserved_days,
            )
            if batch_start is None:
                emit(
                    "complete",
                    processed_batches=processed_batches,
                    compacted_total=compacted_total,
                    deleted_total=deleted_total,
                )
                return 0
            batch_end = min(
                batch_start + timedelta(hours=args.batch_hours), args.cutoff
            )
            if hybrid_queue:
                args.gps_first_recovery = queue_recovery(args, batch_start)
                emit("hybrid_queue_verified", day=batch_start.date().isoformat())
            raw_query = batch_query(batch_start, batch_end)
            valid_source_query = valid_query(batch_start, batch_end)
            raw_count = raw_collection.count_documents(
                raw_query,
                hint=RAW_DATETIME_INDEX,
                maxTimeMS=args.max_time_ms,
            )
            valid_count = raw_collection.count_documents(
                valid_source_query,
                hint=RAW_DATETIME_INDEX,
                maxTimeMS=args.max_time_ms,
            )
            invalid_count = raw_count - valid_count
            spool.reset()
            existing_count = 0
            cursor = compact_collection.aggregate(
                [{"$match": raw_query}], maxTimeMS=args.max_time_ms,
            ).batch_size(500)
            try:
                for row in cursor:
                    if row.get("compression_version", 1) < 2:
                        emit("blocked", reason="舊版 compact 與 raw 重疊，保留 raw")
                        return 5
                    try:
                        spool.store_owners(row, prior=True)
                    except SpoolError as exc:
                        emit("blocked", reason=str(exc))
                        return 5
                    existing_count += 1
            finally:
                cursor.close()
            if args.gps_first_recovery is not None and existing_count:
                emit("blocked", reason="GPS-first 首日試點不覆寫或接管已有摘要")
                return 5
            existing_raw_count = sum(
                raw_collection.count_documents(
                    {**valid_source_query, "_id": {"$in": identities}},
                    maxTimeMS=args.max_time_ms,
                )
                for identities in chunks(spool.ids(prior_only=True), 1000)
            )
            valid_count -= existing_raw_count
            (
                _,
                source_valid_count,
                source_distance_meters,
                compressed_distance_meters,
            ) = compress_batch(
                raw_collection,
                batch_start,
                batch_end,
                policy,
                args.max_time_ms,
                excluded_source_ids=spool,
                spool=spool,
            )
            represented = spool.new_owners
            target_count_options: Dict[str, Any] = {
                "maxTimeMS": args.max_time_ms,
            }
            if args.execute:
                target_count_options["hint"] = COMPACT_DATETIME_INDEX
            existing_target_count = compact_collection.count_documents(
                raw_query,
                **target_count_options,
            )
            coverage_matches = (
                valid_count == source_valid_count == represented
                and invalid_count >= 0
            )

            preview_stats = {}
            if gps_first:
                preview_stats["encoded_bson_bytes_excluding_indexes"] = sum(
                    len(BSON.encode(target_document(row, gps_first=True, hybrid=hybrid)))
                    for row in spool.outputs()
                )
            emit(
                "batch_audit",
                batch=processed_batches + 1,
                start=batch_start,
                end=batch_end,
                raw_count=raw_count,
                valid_source_count=valid_count,
                already_represented_raw_count=existing_raw_count,
                compressed_point_count=spool.output_count,
                **preview_stats,
                represented_count=represented,
                invalid_count=invalid_count,
                existing_target_count=existing_target_count,
                coverage_matches=coverage_matches,
                source_distance_meters=round(source_distance_meters, 2),
                compressed_distance_meters=round(compressed_distance_meters, 2),
                compressed_distance_ratio=round(
                    compressed_distance_meters / source_distance_meters, 4
                )
                if source_distance_meters > 0
                else None,
            )

            if not coverage_matches:
                emit(
                    "blocked",
                    reason="raw valid count 與 compressor source_count 不一致",
                    start=batch_start,
                    end=batch_end,
                )
                return 3
            if not args.execute:
                emit(
                    "dry_run_complete",
                    next_start=batch_start,
                    next_end=batch_end,
                    deletable_count=valid_count,
                    invalid_retained_count=invalid_count,
                )
                return 0
            # A previous successful run may already have compacted the valid
            # rows in this batch, while invalid rows remain intentionally in
            # raw. If valid rows are present and the target already exists,
            # keep the original safety block; an empty compacted result can
            # safely advance past an invalid-only remainder batch.
            if existing_target_count != existing_count:
                emit(
                    "blocked",
                    reason="compact target 該時間批次已有資料，避免覆蓋或重複刪除",
                    existing_target_count=existing_target_count,
                )
                return 5

            recovery = args.gps_first_recovery
            if recovery is not None and (
                spool.new_owners != recovery["valid_source_count"]
                or spool.owner_ids_digest() != recovery["valid_source_ids_sha256"]
            ):
                emit("blocked", reason="來源集合與已驗證備份清冊不符，未寫摘要或刪 raw")
                return 9
            if hybrid_pilot:
                if recovery is None or not source_backup_matches(
                    raw_collection, raw_query, recovery, args.max_time_ms
                ):
                    emit("blocked", reason="混合試點 raw 完整內容與備份不符")
                    return 9
            written = write_compacted(
                compact_collection, spool.outputs(), gps_first=gps_first, hybrid=hybrid
            )
            compacted_total += written
            if spool.output_count:
                target_count = compact_collection.count_documents(
                    raw_query,
                    hint=COMPACT_DATETIME_INDEX,
                    maxTimeMS=args.max_time_ms,
                )
                target_represented = represented_count(
                    compact_collection, batch_start, batch_end
                )
                if target_count != existing_count + spool.output_count or target_represented != spool.prior_owners + valid_count:
                    emit(
                        "blocked",
                        reason="compact target 寫入後覆蓋率驗證失敗",
                        target_count=target_count,
                        expected_target_count=existing_count + spool.output_count,
                        target_represented=target_represented,
                        expected_represented=valid_count,
                    )
                    return 6

            if hybrid_pilot:
                if not verified_hybrid_target(compact_collection, spool.outputs()):
                    emit("blocked", reason="混合摘要實際內容核對失敗，保留 raw")
                    return 9
                if recovery is None or not source_backup_matches(
                    raw_collection, raw_query, recovery, args.max_time_ms
                ):
                    emit("blocked", reason="混合摘要寫入後 raw 內容已改變，保留 raw")
                    return 9

            if hybrid_queue:
                if queue_recovery(args, batch_start) != recovery:
                    emit("blocked", reason="常態混合版清冊已改變，保留 raw")
                    return 9

            deleted_count = 0
            for identities in chunks(spool.ids(), 1000):
                delete_result = raw_collection.delete_many(
                    {**valid_source_query, "_id": {"$in": identities}},
                    comment="phone-log-compressor verified source IDs",
                )
                deleted_count += delete_result.deleted_count
            remaining = raw_collection.count_documents(
                valid_source_query,
                hint=RAW_DATETIME_INDEX,
                maxTimeMS=args.max_time_ms,
            )
            if remaining != 0 or deleted_count != valid_count + existing_raw_count:
                emit(
                    "blocked",
                    reason="raw delete 後驗證不一致",
                    expected_deleted=valid_count,
                    deleted=deleted_count,
                    remaining=remaining,
                )
                return 7

            processed_batches += 1
            deleted_total += deleted_count
            next_batch_start = batch_end
            emit(
                "batch_deleted",
                batch=processed_batches,
                start=batch_start,
                end=batch_end,
                compacted=written,
                deleted=deleted_count,
                deleted_total=deleted_total,
                invalid_retained_count=invalid_count,
            )
            if processed_batches < args.max_batches and args.pause_seconds > 0:
                time.sleep(args.pause_seconds)

        pending_start = next_valid_batch_start(
            raw_collection,
            next_batch_start,
            args.cutoff,
            args.batch_hours,
            args.max_time_ms,
            reserved_days=reserved_days,
        )
        emit(
            "run_limit_reached" if pending_start is not None else "complete",
            processed_batches=processed_batches,
            compacted_total=compacted_total,
            deleted_total=deleted_total,
            next_start=pending_start,
        )
        return 0



if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        emit(
            "interrupted",
            warning=(
                "Mongo write/delete 可能在 client 中斷後繼續完成；"
                "重新執行前必須先查核 compact target 與 raw 剩餘筆數"
            ),
        )
        sys.exit(130)
    except PyMongoError as exc:
        emit("mongo_error", error=str(exc))
        sys.exit(10)
