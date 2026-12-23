"""
GitHub Copilot - 2025-12-19 15:05:00
獨立排程器專案 - 每日 log_10min 預聚合任務
"""

import os
import json
import logging
from logging.handlers import TimedRotatingFileHandler
import subprocess
import sys
import time
from datetime import datetime, timedelta
from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger
from dotenv import load_dotenv
from build_log_10min import build_log_10min
from check_alive_task import run_check_alive
from city_cup_lottery_task import run_city_cup_lottery
from legacy_datetime import legacy_taiwan_now

SCHEDULER_TIMEZONE = "Asia/Taipei"

# 載入環境變數
load_dotenv()

# 設定 logging
LOG_DIR = os.environ.get("ENV_SCHEDULER_LOG_DIR",
                         os.path.join(os.getcwd(), "logs"))
os.makedirs(LOG_DIR, exist_ok=True)
LOG_FILE = os.path.join(LOG_DIR, "env_scheduler.log")

root_logger = logging.getLogger()
if root_logger.handlers:
    root_logger.handlers.clear()
root_logger.setLevel(logging.INFO)

log_formatter = logging.Formatter(
    '%(asctime)s - %(name)s - %(levelname)s - %(message)s')

file_handler = TimedRotatingFileHandler(
    LOG_FILE,
    when="midnight",
    interval=1,
    backupCount=14,
    encoding="utf-8"
)
file_handler.setFormatter(log_formatter)

stream_handler = logging.StreamHandler()
stream_handler.setFormatter(log_formatter)

root_logger.addHandler(file_handler)
root_logger.addHandler(stream_handler)

# GPT-5.2-Codex 2026-02-06 17:53:36 CST
logger = logging.getLogger(__name__)


def _log_subprocess_output(label, stdout, stderr):
    """Keep guarded maintenance failures diagnosable in the scheduler log."""

    if stdout:
        for line in stdout.splitlines():
            logger.info("%s: %s", label, line)
    if stderr:
        for line in stderr.splitlines():
            logger.warning("%s stderr: %s", label, line)


def job_prune_raw_log():
    """僅清理已由 log_10min 完整涵蓋、且超過保留期的 raw log。"""
    retention_days = int(os.environ.get("RAW_LOG_RETENTION_DAYS", 90))
    if retention_days < 90:
        raise ValueError("RAW_LOG_RETENTION_DAYS 不得小於 90（補傳上限）")

    cutoff = (
        legacy_taiwan_now().replace(microsecond=0)
        - timedelta(days=retention_days)
    )
    prune_script = os.path.join(os.path.dirname(__file__), "prune_raw_log.py")
    command = [
        sys.executable,
        prune_script,
        "--cutoff",
        cutoff.isoformat(),
        "--batch-hours",
        os.environ.get("RAW_LOG_PRUNE_BATCH_HOURS", "24"),
        "--max-batches",
        os.environ.get("RAW_LOG_PRUNE_MAX_BATCHES", "7"),
        "--minimum-retention-days",
        str(retention_days),
        "--pause-seconds",
        os.environ.get("RAW_LOG_PRUNE_PAUSE_SECONDS", "2"),
    ]
    max_scanned_batches = os.environ.get(
        "RAW_LOG_PRUNE_MAX_SCANNED_BATCHES"
    )
    if max_scanned_batches:
        command.extend(["--max-scanned-batches", max_scanned_batches])
    continue_on_mismatch = os.environ.get(
        "RAW_LOG_PRUNE_CONTINUE_ON_MISMATCH", "0"
    ).strip().lower() in {"1", "true", "yes", "on"}
    if continue_on_mismatch:
        command.append("--continue-on-mismatch")
    command.append("--execute")

    logger.info(
        "開始執行 raw log 清理，保留 %s 天，cutoff=%s，"
        "continue_on_mismatch=%s",
        retention_days,
        cutoff.isoformat(),
        continue_on_mismatch,
    )
    try:
        result = subprocess.run(
            command,
            check=True,
            text=True,
            capture_output=True,
        )
    except subprocess.CalledProcessError as error:
        _log_subprocess_output("raw log 清理", error.stdout, error.stderr)
        raise
    _log_subprocess_output("raw log 清理", result.stdout, result.stderr)
    logger.info("raw log 清理任務完成")


def job_build_log_10min():
    """執行預聚合任務"""
    try:
        logger.info("開始執行 log_10min 預聚合任務...")
        # 執行核心邏輯
        build_log_10min(thing_id=None, days=None, batch_days=7, force=False)
        logger.info("log_10min 預聚合任務完成")
    except Exception as e:
        logger.error(f"log_10min 預聚合任務失敗: {e}", exc_info=True)
    else:
        try:
            job_prune_raw_log()
        except Exception as e:
            logger.error(f"raw log 清理任務失敗: {e}", exc_info=True)

    try:
        job_compress_phone_log()
    except Exception as e:
        logger.error(f"phone_log 壓縮任務失敗: {e}", exc_info=True)


def job_compress_phone_log():
    """Run the guarded phone-log compressor only when explicitly enabled."""
    enabled = os.environ.get("PHONE_LOG_COMPACTION_ENABLED", "0").strip().lower()
    if enabled not in {"1", "true", "yes", "on"}:
        logger.info("phone_log 壓縮任務未啟用，跳過")
        return

    retention_days = int(
        os.environ.get("PHONE_LOG_RAW_RETENTION_DAYS", "30")
    )
    if retention_days < 30:
        raise ValueError("PHONE_LOG_RAW_RETENTION_DAYS 不得小於 30")

    now = legacy_taiwan_now().replace(microsecond=0)
    cutoff = now - timedelta(days=retention_days)
    pilot_run_date = os.environ.get("PHONE_LOG_GPS_FIRST_RUN_DATE", "").strip()
    pilot_source_date = os.environ.get("PHONE_LOG_GPS_FIRST_SOURCE_DATE", "").strip()
    pilot_manifest = os.environ.get("PHONE_LOG_GPS_FIRST_MANIFEST", "").strip()
    pilot_mode = os.environ.get("PHONE_LOG_PILOT_MODE", "gps_first").strip()
    if pilot_mode not in {"gps_first", "hybrid"}:
        raise ValueError("未知 phone_log 試點模式，保留來源")
    pilot_requested = any((pilot_run_date, pilot_source_date, pilot_manifest))
    if pilot_requested and not all((pilot_run_date, pilot_source_date, pilot_manifest)):
        raise ValueError("GPS-first 試點缺少完整配置，保留來源")
    pilot_active = pilot_requested and pilot_run_date == now.date().isoformat()
    hybrid_queue = os.environ.get("PHONE_LOG_HYBRID_QUEUE_DIR", "").strip()
    hybrid_volume = os.environ.get("PHONE_LOG_HYBRID_DATA_VOLUME", "").strip()
    if hybrid_queue or hybrid_volume:
        if not hybrid_queue or not hybrid_volume or pilot_requested:
            raise ValueError("常態混合版設定不完整或混用試點，保留來源")
        # The retention cutoff may fall in the middle of a day.
        cutoff = cutoff.replace(hour=0, minute=0, second=0, microsecond=0)
    if pilot_active:
        pilot_start = datetime.fromisoformat(pilot_source_date)
        if pilot_start.isoformat() != pilot_source_date + "T00:00:00":
            raise ValueError("GPS-first 試點日期只能使用 YYYY-MM-DD")
        pilot_end = pilot_start + timedelta(days=1)
        if pilot_end > cutoff:
            raise ValueError("GPS-first 試點日期未達資料保留期")
        cutoff = pilot_end
    compressor_script = os.path.join(
        os.path.dirname(__file__), "compress_phone_log.py"
    )
    command = [
        sys.executable,
        compressor_script,
        "--cutoff",
        cutoff.isoformat(),
        "--batch-hours",
        os.environ.get("PHONE_LOG_COMPACTION_BATCH_HOURS", "24"),
        "--max-batches",
        os.environ.get("PHONE_LOG_COMPACTION_MAX_BATCHES", "1"),
        "--minimum-retention-days",
        str(retention_days),
        "--pause-seconds",
        os.environ.get("PHONE_LOG_COMPACTION_PAUSE_SECONDS", "2"),
    ]
    execute = os.environ.get(
        "PHONE_LOG_COMPACTION_EXECUTE", "0"
    ).strip().lower()
    if hybrid_queue:
        if execute not in {"1", "true", "yes", "on"}:
            raise ValueError("常態混合版需要原有執行開關")
        if command[command.index("--batch-hours") + 1] != "24" or command[command.index("--max-batches") + 1] != "1":
            raise ValueError("常態混合版每日只允許一個完整日期")
        command.extend(["--hybrid-queue-dir", hybrid_queue,
                        "--hybrid-data-volume", hybrid_volume])
    if pilot_active:
        if execute not in {"1", "true", "yes", "on"}:
            raise ValueError("GPS-first 正式試點需要原有執行開關")
        command[command.index("--batch-hours") + 1] = "24"
        command[command.index("--max-batches") + 1] = "1"
        manifest_flag = ("--hybrid-pilot-manifest" if pilot_mode == "hybrid"
                         else "--gps-first-pilot-manifest")
        command.extend(["--start", pilot_start.isoformat(),
                        manifest_flag, pilot_manifest])
    if execute in {"1", "true", "yes", "on"}:
        command.append("--execute")

    logger.info(
        "開始執行 phone_log 自適應壓縮，保留 %s 天，cutoff=%s，execute=%s",
        retention_days,
        cutoff.isoformat(),
        execute in {"1", "true", "yes", "on"},
    )
    result = subprocess.run(
        command,
        check=False,
        text=True,
        capture_output=True,
    )
    _log_subprocess_output("phone_log 壓縮", result.stdout, result.stderr)
    if result.returncode != 0:
        raise RuntimeError(
            f"phone_log 壓縮工具返回非零狀態: {result.returncode}"
        )
    terminal_event = {}
    for line in result.stdout.splitlines():
        try:
            event = json.loads(line)
        except (ValueError, TypeError):
            continue
        if isinstance(event, dict):
            terminal_event = event
    event_name = terminal_event.get("event")
    if event_name == "run_limit_reached":
        logger.info(
            "phone_log 壓縮已達本次批次上限，尚有歷史資料待處理，next_start=%s",
            terminal_event.get("next_start"),
        )
    elif event_name == "complete":
        logger.info("phone_log 壓縮已完成 cutoff 之前有效來源的回補")
    elif event_name == "dry_run_complete":
        logger.info("phone_log 壓縮預檢完成，未變更資料")
    else:
        logger.warning("phone_log 壓縮本次執行結束，未取得回補完成確認")


if __name__ == "__main__":
    from data_retention_task import run_data_retention
    # 從環境變數讀取排程時間，預設凌晨 3:00
    hour = int(os.environ.get("SCHEDULER_HOUR", 3))
    minute = int(os.environ.get("SCHEDULER_MINUTE", 0))

    scheduler = BlockingScheduler()

    scheduler.add_job(
        run_data_retention, trigger=CronTrigger(hour=4, minute=0, timezone=SCHEDULER_TIMEZONE),
        id='data_retention_daily', name='每日舊資料保留維護', replace_existing=True,
        coalesce=True, max_instances=1, misfire_grace_time=3600,
    )

    scheduler.add_job(
        run_city_cup_lottery,
        trigger=CronTrigger(minute='*', timezone=SCHEDULER_TIMEZONE),
        id='city_cup_lottery_maintenance',
        name='城市盃抽獎入帳與遞補',
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=60,
    )

    # 註冊任務
    scheduler.add_job(
        job_build_log_10min,
        trigger=CronTrigger(
            hour=hour,
            minute=minute,
            timezone=SCHEDULER_TIMEZONE,
        ),
        id='build_log_10min_daily',
        name='每日 log_10min 預聚合',
        replace_existing=True,
        misfire_grace_time=3600
    )

    # 註冊 check_alive 任務 (每 5 分鐘執行一次，實際 silent push 冷卻 30 分鐘)
    scheduler.add_job(
        run_check_alive,
        trigger=CronTrigger(
            minute='*/5',
            timezone=SCHEDULER_TIMEZONE,
        ),
        id='check_alive_periodic',
        name='定期檢查裝置存活狀態',
        replace_existing=True,
        misfire_grace_time=300
    )

    logger.info("=" * 50)
    logger.info(f"獨立排程器已啟動，預計每日 {hour:02d}:{minute:02d} 執行任務")
    logger.info("已排程 check_alive 任務，每 5 分鐘執行一次")
    logger.info("=" * 50)

    try:
        scheduler.start()
    except (KeyboardInterrupt, SystemExit):
        logger.info("排程器已停止")
