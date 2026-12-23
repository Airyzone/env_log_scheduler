import os
import tempfile
import unittest
from unittest.mock import Mock, patch

# Tests import main, whose file handler otherwise defaults to the repository's
# production-style logs/ directory. Keep mock results out of that log path.
os.environ.setdefault(
    "ENV_SCHEDULER_LOG_DIR",
    tempfile.mkdtemp(prefix="env_log_scheduler_test_"),
)

import main


class RawLogPruneJobTest(unittest.TestCase):
    @patch.dict(
        os.environ,
        {
            "RAW_LOG_RETENTION_DAYS": "90",
            "RAW_LOG_PRUNE_BATCH_HOURS": "24",
            "RAW_LOG_PRUNE_MAX_BATCHES": "7",
            "RAW_LOG_PRUNE_PAUSE_SECONDS": "2",
        },
        clear=False,
    )
    @patch("main.subprocess.run")
    def test_prune_job_executes_guarded_cli(self, run_mock):
        run_mock.return_value = Mock(stdout="", stderr="")

        main.job_prune_raw_log()

        command = run_mock.call_args.args[0]
        self.assertEqual(command[0], main.sys.executable)
        self.assertTrue(command[1].endswith("prune_raw_log.py"))
        self.assertIn("--execute", command)
        self.assertEqual(command[command.index("--batch-hours") + 1], "24")
        self.assertEqual(command[command.index("--max-batches") + 1], "7")
        self.assertEqual(
            command[command.index("--minimum-retention-days") + 1],
            "90",
        )
        run_mock.assert_called_once_with(
            command,
            check=True,
            text=True,
            capture_output=True,
        )

    @patch.dict(
        os.environ,
        {
            "RAW_LOG_RETENTION_DAYS": "90",
            "RAW_LOG_PRUNE_BATCH_HOURS": "24",
            "RAW_LOG_PRUNE_MAX_BATCHES": "7",
            "RAW_LOG_PRUNE_MAX_SCANNED_BATCHES": "70",
            "RAW_LOG_PRUNE_CONTINUE_ON_MISMATCH": "1",
            "RAW_LOG_PRUNE_PAUSE_SECONDS": "2",
        },
        clear=False,
    )
    @patch("main.subprocess.run")
    def test_prune_job_can_continue_past_legacy_mismatch(self, run_mock):
        run_mock.return_value = Mock(stdout="", stderr="")

        main.job_prune_raw_log()

        command = run_mock.call_args.args[0]
        self.assertIn("--continue-on-mismatch", command)
        self.assertEqual(
            command[command.index("--max-scanned-batches") + 1],
            "70",
        )
        self.assertIn("--execute", command)

    @patch.dict(
        os.environ,
        {"RAW_LOG_RETENTION_DAYS": "89"},
        clear=False,
    )
    @patch("main.subprocess.run")
    def test_prune_job_rejects_retention_below_90_days(self, run_mock):
        with self.assertRaisesRegex(ValueError, "不得小於 90"):
            main.job_prune_raw_log()

        run_mock.assert_not_called()

    @patch.dict(
        os.environ,
        {
            "RAW_LOG_RETENTION_DAYS": "90",
            "RAW_LOG_PRUNE_BATCH_HOURS": "24",
            "RAW_LOG_PRUNE_MAX_BATCHES": "7",
            "RAW_LOG_PRUNE_PAUSE_SECONDS": "2",
        },
        clear=False,
    )
    @patch("main.subprocess.run")
    def test_prune_job_logs_child_output_when_exit_code_is_nonzero(
        self, run_mock
    ):
        error = main.subprocess.CalledProcessError(
            3,
            ["prune_raw_log.py"],
            output='{"event":"batch_audit"}',
            stderr="coverage mismatch",
        )
        run_mock.side_effect = error

        with self.assertRaises(main.subprocess.CalledProcessError):
            main.job_prune_raw_log()

        run_mock.assert_called_once()

    @patch("main.job_prune_raw_log")
    @patch("main.build_log_10min")
    def test_prune_runs_only_after_successful_aggregation(
        self,
        build_mock,
        prune_mock,
    ):
        build_mock.side_effect = RuntimeError("aggregation failed")

        main.job_build_log_10min()

        prune_mock.assert_not_called()

    @patch("main.job_prune_raw_log")
    @patch("main.build_log_10min")
    def test_prune_runs_after_successful_aggregation(
        self,
        build_mock,
        prune_mock,
    ):
        main.job_build_log_10min()

        build_mock.assert_called_once_with(
            thing_id=None,
            days=None,
            batch_days=7,
            force=False,
        )
        prune_mock.assert_called_once_with()


class PhoneLogCompactionJobTest(unittest.TestCase):
    @patch.dict(os.environ, {"PHONE_LOG_COMPACTION_ENABLED": "1"}, clear=False)
    @patch("main.subprocess.run")
    def test_phone_compaction_logs_batch_limit_separately_from_completion(self, run_mock):
        run_mock.return_value = Mock(
            returncode=0,
            stdout='{"event":"run_limit_reached","next_start":"2024-01-01T00:00:00"}\n',
            stderr="",
        )

        with self.assertLogs("main", level="INFO") as logs:
            main.job_compress_phone_log()

        self.assertTrue(any("尚有歷史資料待處理" in line for line in logs.output))
        self.assertFalse(any("已完成 cutoff" in line for line in logs.output))

    @patch.dict(os.environ, {"PHONE_LOG_COMPACTION_ENABLED": "1"}, clear=False)
    @patch("main.subprocess.run")
    def test_phone_compaction_logs_verified_completion(self, run_mock):
        run_mock.return_value = Mock(
            returncode=0, stdout='{"event":"complete"}\n', stderr="",
        )

        with self.assertLogs("main", level="INFO") as logs:
            main.job_compress_phone_log()

        self.assertTrue(any("已完成 cutoff" in line for line in logs.output))

    @patch.dict(
        os.environ,
        {
            "PHONE_LOG_COMPACTION_ENABLED": "1",
            "PHONE_LOG_RAW_RETENTION_DAYS": "30",
            "PHONE_LOG_COMPACTION_BATCH_HOURS": "24",
            "PHONE_LOG_COMPACTION_MAX_BATCHES": "1",
            "PHONE_LOG_COMPACTION_PAUSE_SECONDS": "2",
            "PHONE_LOG_COMPACTION_EXECUTE": "0",
        },
        clear=False,
    )
    @patch("main.subprocess.run")
    def test_phone_compaction_defaults_to_dry_run(self, run_mock):
        run_mock.return_value = Mock(returncode=0, stdout="", stderr="")

        main.job_compress_phone_log()

        command = run_mock.call_args.args[0]
        self.assertTrue(command[1].endswith("compress_phone_log.py"))
        self.assertIn("--cutoff", command)
        self.assertIn("--minimum-retention-days", command)
        self.assertNotIn("--execute", command)
        run_mock.assert_called_once_with(
            command,
            check=False,
            text=True,
            capture_output=True,
        )

    @patch.dict(
        os.environ,
        {
            "PHONE_LOG_COMPACTION_ENABLED": "1",
            "PHONE_LOG_RAW_RETENTION_DAYS": "29",
        },
        clear=False,
    )
    @patch("main.subprocess.run")
    def test_phone_compaction_rejects_retention_below_30(self, run_mock):
        with self.assertRaisesRegex(ValueError, "不得小於 30"):
            main.job_compress_phone_log()

        run_mock.assert_not_called()


class SchedulerTriggerCompatibilityTest(unittest.TestCase):
    def test_taiwan_daily_and_five_minute_triggers_keep_existing_times(self):
        from datetime import datetime, timedelta, timezone

        taiwan = timezone(timedelta(hours=8))
        now = datetime(2026, 10, 27, 2, 59, 59, tzinfo=taiwan)
        daily = main.CronTrigger(hour=3, minute=0, timezone=main.SCHEDULER_TIMEZONE)
        periodic = main.CronTrigger(minute="*/5", timezone=main.SCHEDULER_TIMEZONE)
        expected = datetime(2026, 10, 27, 3, 0, 0, tzinfo=taiwan)
        self.assertEqual(daily.get_next_fire_time(None, now), expected)
        self.assertEqual(periodic.get_next_fire_time(None, now), expected)
        self.assertEqual(
            periodic.get_next_fire_time(expected, expected),
            datetime(2026, 10, 27, 3, 5, 0, tzinfo=taiwan),
        )


if __name__ == "__main__":
    unittest.main()


def test_sensor_failure_does_not_skip_independent_phone_backfill():
    with patch('main.build_log_10min', side_effect=RuntimeError('sensor failed')), patch('main.job_prune_raw_log') as prune, patch('main.job_compress_phone_log') as phone:
        main.job_build_log_10min()
    prune.assert_not_called()
    phone.assert_called_once_with()


def test_gps_first_pilot_uses_one_source_day_only_on_armed_scheduler_date(monkeypatch):
    from datetime import datetime
    for key, value in {
        "PHONE_LOG_COMPACTION_ENABLED": "1",
        "PHONE_LOG_COMPACTION_EXECUTE": "1",
        "PHONE_LOG_COMPACTION_MAX_BATCHES": "7",
        "PHONE_LOG_GPS_FIRST_RUN_DATE": "2026-12-13",
        "PHONE_LOG_GPS_FIRST_SOURCE_DATE": "2024-08-17",
        "PHONE_LOG_GPS_FIRST_MANIFEST": "/verified/one-day.json",
    }.items():
        monkeypatch.setenv(key, value)
    with patch("main.subprocess.run") as run, patch("main.legacy_taiwan_now") as now:
        run.return_value = Mock(returncode=0, stdout='{"event":"complete"}', stderr="")
        now.return_value = datetime(2026, 12, 13, 3, 0)
        main.job_compress_phone_log()
        command = run.call_args.args[0]
        assert command[command.index("--start") + 1] == "2024-08-17T00:00:00"
        assert command[command.index("--cutoff") + 1] == "2024-08-18T00:00:00"
        assert command[command.index("--max-batches") + 1] == "1"
        assert "--gps-first-pilot-manifest" in command and "--execute" in command
        now.return_value = datetime(2026, 12, 14, 3, 0)
        main.job_compress_phone_log()
        assert "--gps-first-pilot-manifest" not in run.call_args.args[0]



def test_phone_pilot_never_changes_sensor_log_prune_cutoff(monkeypatch):
    from datetime import datetime, timedelta

    now = datetime(2026, 12, 14, 3)
    monkeypatch.setenv("RAW_LOG_RETENTION_DAYS", "90")
    monkeypatch.setenv("PHONE_LOG_GPS_FIRST_RUN_DATE", "2026-12-14")
    monkeypatch.setenv("PHONE_LOG_GPS_FIRST_SOURCE_DATE", "2024-08-18")
    monkeypatch.setenv("PHONE_LOG_GPS_FIRST_MANIFEST", "/fixture/verified.json")
    with patch("main.legacy_taiwan_now", return_value=now), patch(
        "main.subprocess.run", return_value=Mock(stdout="", stderr="")
    ) as run:
        main.job_prune_raw_log()
    command = run.call_args.args[0]
    assert command[command.index("--cutoff") + 1] == (
        now - timedelta(days=90)
    ).isoformat()


def test_hybrid_pilot_is_armed_for_one_night_only(monkeypatch):
    from datetime import datetime
    for key, value in {
        "PHONE_LOG_COMPACTION_ENABLED": "1",
        "PHONE_LOG_COMPACTION_EXECUTE": "1",
        "PHONE_LOG_COMPACTION_MAX_BATCHES": "1",
        "PHONE_LOG_GPS_FIRST_RUN_DATE": "2026-12-23",
        "PHONE_LOG_GPS_FIRST_SOURCE_DATE": "2024-08-27",
        "PHONE_LOG_GPS_FIRST_MANIFEST": "/verified/one-day.json",
        "PHONE_LOG_PILOT_MODE": "hybrid",
    }.items():
        monkeypatch.setenv(key, value)
    with patch("main.subprocess.run") as run, patch("main.legacy_taiwan_now") as now:
        run.return_value = Mock(returncode=0, stdout='{"event":"complete"}', stderr="")
        now.return_value = datetime(2026, 12, 23, 3, 0)
        main.job_compress_phone_log()
        command = run.call_args.args[0]
        assert "--hybrid-pilot-manifest" in command and "--execute" in command
        assert command[command.index("--max-batches")+1] == "1"
        now.return_value = datetime(2026, 12, 24, 3, 0)
        main.job_compress_phone_log()
        assert "--hybrid-pilot-manifest" not in run.call_args.args[0]


def test_hybrid_queue_every_night_without_pilot_or_old_fallback(monkeypatch):
    import pytest
    from datetime import datetime
    for key, value in {
        "PHONE_LOG_COMPACTION_ENABLED": "1",
        "PHONE_LOG_COMPACTION_EXECUTE": "1",
        "PHONE_LOG_COMPACTION_MAX_BATCHES": "1",
        "PHONE_LOG_COMPACTION_BATCH_HOURS": "24",
        "PHONE_LOG_HYBRID_QUEUE_DIR": "/fixture/queue",
        "PHONE_LOG_HYBRID_DATA_VOLUME": "/fixture/data",
    }.items():
        monkeypatch.setenv(key, value)
    with patch("main.subprocess.run") as run, patch("main.legacy_taiwan_now") as now:
        run.return_value = Mock(returncode=0, stdout='{"event":"complete"}', stderr="")
        for day in (23, 24):
            now.return_value = datetime(2026, 12, day, 3)
            main.job_compress_phone_log()
            command = run.call_args.args[0]
            assert "--hybrid-queue-dir" in command and "--execute" in command
            assert command[command.index("--cutoff")+1].endswith("T00:00:00")
        monkeypatch.delenv("PHONE_LOG_HYBRID_DATA_VOLUME")
        run.reset_mock()
        with pytest.raises(ValueError, match="設定不完整"):
            main.job_compress_phone_log()
        run.assert_not_called()
