"""Prepare one AZ02 phone-log day with a real independent restore and sealed manifest.

Run from the authorized Mac only. This never executes production compression.
Use the exact historical source date. Temporary local copies and the isolated
MongoDB container are removed on exit; original server archives are retained.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta
from typing import Any

from bson import BSON, decode_file_iter
from pymongo import MongoClient
from pymongo.errors import PyMongoError

from compress_phone_log import (
    RAW_DATETIME_INDEX, COMPACT_DATETIME_INDEX, COMPACT_UUID_DATETIME_INDEX,
    batch_query, valid_query, source_backup_matches, chunks,
)

MAX_BYTES = 128 * 1024**2
MAX_ROWS = 600_000
QUEUE = "/home/azureuser/deploy_backups/phone-hybrid-queue"
REMOTE_PREAMBLE = '''
from datetime import datetime, timedelta
from pathlib import Path
import hashlib, json, os, sys, shutil, tempfile
from bson import BSON
from pymongo import MongoClient
from dotenv import dotenv_values
from compress_phone_log import ensure_direct_connection, valid_query, batch_query, source_backup_matches, parse_reserved_history_days
day = datetime.fromisoformat(sys.argv[1])
assert day == day.replace(hour=0,minute=0,second=0,microsecond=0)
end = day + timedelta(days=1)
assert day not in parse_reserved_history_days(dotenv_values(".env").get("PHONE_LOG_HISTORY_RESERVED_DATES") or "")
from legacy_datetime import legacy_taiwan_now
assert end <= legacy_taiwan_now()-timedelta(days=30)
cli = MongoClient(ensure_direct_connection(dotenv_values(".env")["MONGODB_URL"]),
                  serverSelectionTimeoutMS=5000)
db = cli.env
q = batch_query(day,end)
vq = valid_query(day,end)
assert db.phone_log_10min.count_documents(q, hint="datetime_1",maxTimeMS=120000)==0
'''
# Export exact full BSON in the same date-index order used by the recovery check.
REMOTE_EXPORT = REMOTE_PREAMBLE + '''
cursor = db.phone_log.find(q,hint="datetime_1",batch_size=2000,max_time_ms=120000)
size = count = 0
try:
    for row in cursor:
        data=BSON.encode(row)
        size+=len(data)
        count+=1
        if size>128*1024**2 or count>600000:
            raise RuntimeError("bounded backup exceeded")
        sys.stdout.buffer.write(data)
finally:
    cursor.close()
assert 0<count<=600000
'''
REMOTE_PUBLISH = REMOTE_PREAMBLE + '''
root = Path("/home/azureuser/deploy_backups/phone-hybrid-queue")
root.mkdir(mode=0o700,exist_ok=True)
assert root.resolve()==root and root.stat().st_uid==os.getuid() and not root.stat().st_mode & 0o077
target = root/day.date().isoformat()
assert not target.exists()
manifest = json.loads(sys.stdin.buffer.readline(65537))
assert manifest["date"]==day.date().isoformat() and manifest["restore_verified"] is True
assert manifest["backup_path"]==str(target/"phone_log.raw.bson")
assert 0<manifest["raw_count"]<=600000 and 0<manifest["backup_bytes"]<=128*1024**2
used=0
for p in root.rglob("*"):
    assert not p.is_symlink()
    if p.is_file():
        used+=p.stat().st_size
assert used+manifest["backup_bytes"]+65536<=1024**3
usage=shutil.disk_usage(root)
assert usage.free-manifest["backup_bytes"]>=max(6*1024**3,usage.total//5)+1024**3
temp=Path(tempfile.mkdtemp(prefix=".incoming-",dir=root))
try:
    backup=temp/"phone_log.raw.bson"
    h=hashlib.sha256()
    size=0
    with backup.open("xb") as f:
        os.chmod(backup,0o600)
        while part:=sys.stdin.buffer.read(1024*1024):
            size+=len(part)
            assert size<=manifest["backup_bytes"]
            h.update(part)
            f.write(part)
        f.flush()
        os.fsync(f.fileno())
    assert size==manifest["backup_bytes"] and h.hexdigest()==manifest["backup_sha256"]
    assert db.phone_log.count_documents(q,hint="datetime_1",maxTimeMS=120000)==manifest["raw_count"]
    assert db.phone_log.count_documents(vq,hint="datetime_1",maxTimeMS=120000)==manifest["valid_source_count"]
    assert source_backup_matches(db.phone_log,q,manifest,120000)
    assert db.phone_log_10min.count_documents(q,hint="datetime_1",maxTimeMS=120000)==0
    with (temp/"verified.json").open("x") as f:
        os.chmod(temp/"verified.json",0o600)
        json.dump(manifest,f,sort_keys=True)
        f.flush()
        os.fsync(f.fileno())
    directory=os.open(temp,os.O_RDONLY)
    try: os.fsync(directory)
    finally: os.close(directory)
    # The final directory must be absent: no preexisting backup is replaced.
    assert not target.exists()
    temp.rename(target)
    directory=os.open(root,os.O_RDONLY)
    try: os.fsync(directory)
    finally: os.close(directory)
    print(json.dumps({"published":day.date().isoformat(),"rows":manifest["raw_count"],
                      "bytes":size,"sha256":h.hexdigest()}))
finally:
    if temp.exists():
        shutil.rmtree(temp)
'''


def remote(code: str, day: str) -> list[str]:
    command = ('test "$(hostname -s):$(id -un)" = az02:azureuser && '
               'cd "$HOME/webroot/env_log_scheduler" && '
               '.venv/bin/python -E -c ' + shlex.quote(code) + ' ' + shlex.quote(day))
    return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "airyzone-vm", command]



REMOTE_STATUS = """
from datetime import timedelta
from pathlib import Path
import hashlib,json
from dotenv import dotenv_values
from pymongo import MongoClient
from compress_phone_log import ensure_direct_connection,next_valid_batch_start,parse_reserved_history_days
from legacy_datetime import legacy_taiwan_now
cfg=dotenv_values(".env")
retention=int(cfg.get("PHONE_LOG_RAW_RETENTION_DAYS","30"))
assert retention>=30
cutoff=(legacy_taiwan_now()-timedelta(days=retention)).replace(hour=0,minute=0,second=0,microsecond=0)
root=Path("/home/azureuser/deploy_backups/phone-hybrid-queue")
db=MongoClient(ensure_direct_connection(cfg["MONGODB_URL"]),serverSelectionTimeoutMS=5000).env
start=None
reserved=parse_reserved_history_days(cfg.get("PHONE_LOG_HISTORY_RESERVED_DATES") or "")
out=[]
for _ in range(3):
    day=next_valid_batch_start(db.phone_log,start,cutoff,24,120000,reserved_days=reserved)
    if day is None: break
    key=day.date().isoformat()
    dest=root/key
    state="missing"
    if dest.exists():
        m=json.loads((dest/"verified.json").read_text())
        p=dest/"phone_log.raw.bson"
        assert m["date"]==key and m["restore_verified"] is True and m["backup_path"]==str(p)
        assert 0<p.stat().st_size<=128*1024**2 and not p.is_symlink()
        with p.open("rb") as f: assert hashlib.file_digest(f,"sha256").hexdigest()==m["backup_sha256"]
        state="ready"
    out.append({"date":key,"state":state})
    start=day+timedelta(days=1)
print(json.dumps(out))
"""

def restore_and_verify(backup: Path, date: str, local_queue: Path,
                       verify_execute: bool) -> dict[str, Any]:
    name = f"phone-hybrid-queue-{os.getpid()}"
    subprocess.run(["docker", "run", "--pull", "never", "--rm", "-d", "--name", name,
                    "-p", "127.0.0.1::27017", "--memory=2g", "mongo:4.4.29",
                    "--bind_ip_all"], check=True, capture_output=True, timeout=45)
    try:
        endpoint = subprocess.check_output(["docker", "port", name, "27017/tcp"],
                                           text=True, timeout=10).strip()
        if not endpoint.startswith("127.0.0.1:") or not endpoint.split(":")[1].isdigit():
            raise RuntimeError("isolated endpoint not loopback")
        url = f"mongodb://{endpoint}/env?directConnection=true"
        with MongoClient(url, serverSelectionTimeoutMS=2000) as cli:
            for attempt in range(30):
                try:
                    cli.admin.command("ping")
                    break
                except PyMongoError:
                    if attempt == 29:
                        raise
                    time.sleep(1)
            if cli.server_info()["version"] != "4.4.29":
                raise RuntimeError("isolated version mismatch")
            db = cli.env
            day = datetime.fromisoformat(date)
            end = day + timedelta(days=1)
            q, vq = batch_query(day, end), valid_query(day, end)
            with backup.open("rb") as f:
                digest = hashlib.file_digest(f, "sha256").hexdigest()
            count = 0
            with backup.open("rb") as f:
                for batch in chunks(decode_file_iter(f), 2000):
                    count += len(batch)
                    if count > MAX_ROWS:
                        raise RuntimeError("row limit")
                    db.phone_log.insert_many(batch, ordered=True)
            db.phone_log.create_index([("datetime", 1)], name=RAW_DATETIME_INDEX)
            db.phone_log.create_index([("uuid", 1), ("datetime", 1)])
            db.phone_log_10min.create_index([("datetime", 1)], name=COMPACT_DATETIME_INDEX)
            db.phone_log_10min.create_index([("uuid", 1), ("datetime", 1)],
                                             name=COMPACT_UUID_DATETIME_INDEX)
            manifest: dict[str, Any] = {
                "date": date, "restore_verified": True,
                "backup_path": str(Path(QUEUE) / date / "phone_log.raw.bson"),
                "backup_bytes": backup.stat().st_size, "backup_sha256": digest,
                "raw_count": count, "valid_source_count": db.phone_log.count_documents(vq),
            }
            if (count != db.phone_log.count_documents(q) or not count or
                    not 0 < manifest["valid_source_count"] <= MAX_ROWS or
                    not source_backup_matches(db.phone_log, q, manifest, 120000)):
                raise RuntimeError("restored full BSON mismatch")
            keys = sorted(BSON.encode({"id": row["_id"]})
                          for row in db.phone_log.find(vq, {"_id": 1}, batch_size=2000))
            h = hashlib.sha256()
            for key in keys:
                h.update(key)
            if len(keys) != manifest["valid_source_count"]:
                raise RuntimeError("valid ID mismatch")
            manifest["valid_source_ids_sha256"] = h.hexdigest()
            del keys
            if verify_execute:
                source = local_queue / date
                source.mkdir(mode=0o700)
                candidate_backup = source / "phone_log.raw.bson"
                os.link(backup, candidate_backup)
                local_manifest = dict(manifest, backup_path=str(candidate_backup))
                (source/"verified.json").write_text(json.dumps(local_manifest))
                old_stats = db.command("collStats", "phone_log")
                command_env = dict(os.environ, MONGODB_URL=url)
                # APFS shares capacity across volumes; Mac may have <20% free
                # despite tens of GiB available. Model AZ02's verified disk size
                # only for the explicit local fixture directory. Actual space is
                # still checked and the production CLI is entirely unchanged.
                if __import__("shutil").disk_usage(local_queue).free < 8 * 1024**3:
                    raise RuntimeError("isolated Mac disk truly lacks space")
                fixture = """
import pathlib,runpy,shutil,sys
from collections import namedtuple
script=sys.argv[1]
fixture=pathlib.Path(sys.argv[2]).resolve()
original=shutil.disk_usage
def disk_usage(path):
    actual=original(path)
    if pathlib.Path(path).resolve()==fixture:
        assert actual.free >= 8 * 1024**3
        return namedtuple("Usage","total used free")(32*1024**3,20*1024**3,12*1024**3)
    return actual
shutil.disk_usage=disk_usage
sys.argv=[script,*sys.argv[3:]]
runpy.run_path(script,run_name="__main__")
"""
                result = subprocess.run([
                    sys.executable, "-c", fixture, str(Path(__file__).with_name("compress_phone_log.py")), str(local_queue),
                    "--cutoff", (end+timedelta(days=1)).isoformat(),
                    "--hybrid-queue-dir", str(local_queue), "--hybrid-data-volume",
                    str(local_queue), "--execute",
                ], env=command_env, capture_output=True, text=True, timeout=300)
                if result.returncode != 0:
                    # Only compressor aggregate events should be shown.
                    for line in result.stdout.splitlines():
                        try:
                            event = json.loads(line)
                            if event.get("event") == "blocked":
                                print(json.dumps(event, ensure_ascii=False))
                        except (ValueError, AttributeError):
                            pass
                    raise RuntimeError("isolated hybrid execution failed")
                events = [json.loads(line) for line in result.stdout.splitlines()]
                audit = next(e for e in events if e["event"] == "batch_audit")
                if (not audit["coverage_matches"] or audit["represented_count"] != manifest["valid_source_count"]
                    or db.phone_log.count_documents(vq) != 0):
                    raise RuntimeError("isolated execution failed coverage")
                stats = db.command("collStats", "phone_log_10min")
                print(json.dumps({"isolated_queue_execute": date, "disk_guard_fixture": "AZ02-sized; actual Mac free >=8 GiB", "audit": audit,
                                  "raw_indexed_allocated": old_stats["storageSize"]+old_stats["totalIndexSize"],
                                  "summary_indexed_allocated": stats["storageSize"]+stats["totalIndexSize"]}))
            return manifest
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=45)


def prepare_day(date: str, verify_execute: bool) -> None:
    os.umask(0o077)
    with tempfile.TemporaryDirectory(prefix="phone-hybrid-queue-") as dirname:
        folder=Path(dirname).resolve()
        backup=folder/"export.bson"
        with backup.open("xb") as f:
            result=subprocess.run(remote(REMOTE_EXPORT,date), stdout=f,
                                  stderr=subprocess.PIPE, timeout=180)
        if result.returncode or not 0<backup.stat().st_size<=MAX_BYTES:
            raise SystemExit("read-only full export failed or was too large")
        manifest=restore_and_verify(backup,date,folder,verify_execute)
        # Build a private bounded upload stream (manifest line + exact BSON).
        payload=folder/"upload"
        with payload.open("xb") as f, backup.open("rb") as source:
            f.write(json.dumps(manifest).encode()+b"\n")
            while part:=source.read(1024*1024):
                f.write(part)
        with payload.open("rb") as f:
            result=subprocess.run(remote(REMOTE_PUBLISH,date),stdin=f,capture_output=True,timeout=240)
        if result.returncode:
            raise SystemExit("verified backup publication blocked; no production compression")
        published=json.loads(result.stdout)
        if (published.get("published")!=date or
            published.get("sha256")!=manifest["backup_sha256"]):
            raise SystemExit("publication receipt mismatch; inspect actual state before retry")
        print(json.dumps(published))


def main() -> None:
    parser=argparse.ArgumentParser(description=__doc__)
    select=parser.add_mutually_exclusive_group(required=True)
    select.add_argument("--date")
    select.add_argument("--fill", action="store_true",
                        help="Check and prepare the oldest three eligible days")
    parser.add_argument("--verify-execute", action="store_true")
    args=parser.parse_args()
    if args.fill:
        result=subprocess.run(remote(REMOTE_STATUS,"unused"),
                              capture_output=True,timeout=180)
        if result.returncode:
            raise SystemExit("queue status verification failed; do not overwrite")
        rows=json.loads(result.stdout)
        if len(rows)>3:
            raise SystemExit("queue status bounds exceeded")
        print(json.dumps({"queue_status":rows}),flush=True)
        for row in rows:
            date=datetime.fromisoformat(row["date"]).date().isoformat()
            if date!=row["date"] or row["state"] not in {"missing","ready"}:
                raise SystemExit("invalid queue status")
            if row["state"]=="missing":
                prepare_day(date,args.verify_execute)
    else:
        date=datetime.fromisoformat(args.date).date().isoformat()
        if date!=args.date:
            raise SystemExit("Use YYYY-MM-DD")
        prepare_day(date,args.verify_execute)


if __name__=="__main__":
    main()
