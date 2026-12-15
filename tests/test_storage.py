import os
import tempfile
import unittest
from unittest.mock import patch

import storage


class StorageDateTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.original_db_path = storage.DB_PATH
        self.addCleanup(setattr, storage, "DB_PATH", self.original_db_path)
        # 连接是复用的：测试结束前必须关掉，否则临时库文件被占用删不掉
        self.addCleanup(storage.close_conn)
        storage.DB_PATH = os.path.join(self.temp_dir.name, "usage.db")
        storage.init_db()

    def test_fragment_crossing_midnight_is_split_between_days(self):
        storage.record_fragment(
            "example.exe",
            "Example",
            "C:/Example/example.exe",
            "2026-08-10T23:59:55",
            "2026-08-11T00:00:05",
            10.0,
        )

        self.assertEqual(storage.get_daily_total("2026-08-10"), 5.0)
        self.assertEqual(storage.get_daily_total("2026-08-11"), 5.0)
        self.assertEqual(len(storage.get_fragments_for_date("2026-08-10")), 1)
        self.assertEqual(len(storage.get_fragments_for_date("2026-08-11")), 1)

    def test_ads_processes_are_merged_and_use_the_main_executable(self):
        storage.record_fragment(
            "hpeesofde.exe", "ADS", "D:/ADS/bin/hpeesofde.exe",
            "2026-08-10T10:00:00", "2026-08-10T10:01:00", 60.0,
        )
        storage.record_fragment(
            "hpeesofdds.exe", "ADS", "D:/ADS/bin/hpeesofdds.exe",
            "2026-08-10T10:01:00", "2026-08-10T10:03:00", 120.0,
        )

        stats = storage.get_stats("2026-08-10")

        self.assertEqual(len(stats), 1)
        self.assertEqual(stats[0]["app_name"], "hpeesofde.exe")
        self.assertEqual(stats[0]["display_name"], "Keysight ADS")
        self.assertEqual(stats[0]["total_seconds"], 180.0)
        self.assertEqual(stats[0]["exe_path"], "D:/ADS/bin/hpeesofdds.exe")

    def test_wechat_legacy_rule_is_migrated_to_weixin(self):
        storage.add_app_rule("wechatappex.exe", "wechat.exe", "微信")

        storage.init_db()
        rules = storage.get_app_rules()

        self.assertEqual(rules["wechatappex.exe"], "weixin.exe")
        self.assertEqual(
            storage.canonical_app_name("wechat.exe", rules),
            "weixin.exe",
        )

    def test_codex_package_chatgpt_process_is_merged_into_codex(self):
        path = (
            "C:/Program Files/WindowsApps/"
            "OpenAI.Codex_26.803.5235.0_x64/app/ChatGPT.exe"
        )
        storage.record_fragment(
            "chatgpt.exe", "Codex", path,
            "2026-08-10T10:00:00", "2026-08-10T10:01:00", 60.0,
        )
        storage.record_fragment(
            "codex.exe", "Codex", "C:/Apps/Codex.exe",
            "2026-08-10T10:01:00", "2026-08-10T10:02:00", 60.0,
        )

        stats = storage.get_stats("2026-08-10")

        self.assertEqual(len(stats), 1)
        self.assertEqual(stats[0]["app_name"], "codex.exe")
        self.assertEqual(stats[0]["total_seconds"], 120.0)

    @patch("icons.get_shortcut_info")
    def test_known_system_name_beats_unrelated_shortcut(self, shortcut_info):
        shortcut_info.return_value = {
            "display_name": "Origin 2024 示例数据",
            "icon_path": "C:/Windows/explorer.exe",
            "icon_index": 0,
        }

        name = storage.get_display_name("explorer.exe")

        self.assertEqual(name, "文件资源管理器")
        shortcut_info.assert_not_called()

    def test_init_removes_usage_tracker_from_statistics(self):
        storage.record_fragment(
            "usagetracker.exe", "UsageTracker", "C:/UsageTracker.exe",
            "2026-08-10T10:00:00", "2026-08-10T10:01:00", 60.0,
        )

        storage.init_db()

        self.assertEqual(storage.get_daily_total("2026-08-10"), 0)
        self.assertEqual(storage.get_stats("2026-08-10"), [])


class IgnoredAndConsistencyTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.original_db_path = storage.DB_PATH
        self.addCleanup(setattr, storage, "DB_PATH", self.original_db_path)
        self.addCleanup(storage.close_conn)
        storage.DB_PATH = os.path.join(self.temp_dir.name, "usage.db")
        storage.init_db()

    def _record(self, app, start, end, duration):
        storage.record_fragment(app, app, f"C:/{app}", start, end, duration)

    def test_ignored_apps_are_excluded_from_all_stats_queries(self):
        self._record("a.exe", "2026-08-10T10:00:00", "2026-08-10T10:01:00", 60.0)
        self._record("b.exe", "2026-08-10T10:01:00", "2026-08-10T10:02:00", 60.0)
        self._record("b.exe", "2026-08-11T10:00:00", "2026-08-11T10:01:00", 60.0)
        storage.add_ignored_app("b.exe")

        self.assertEqual(
            [s["app_name"] for s in storage.get_stats("2026-08-10")], ["a.exe"])
        self.assertEqual(storage.get_daily_total("2026-08-10"), 60.0)
        self.assertEqual(
            [d["total_seconds"] for d in storage.get_week_stats("2026-08-11")],
            [0, 0, 0, 0, 0, 60.0, 0],
        )
        self.assertEqual(
            [s["app_name"] for s in storage.get_week_app_stats("2026-08-11")],
            ["a.exe"])
        self.assertEqual(
            [d["total_seconds"] for d in storage.get_month_stats("2026-08-11")],
            [0.0] * 9 + [60.0, 0.0],
        )
        self.assertEqual(
            [s["app_name"] for s in storage.get_month_app_stats("2026-08-11")],
            ["a.exe"])
        self.assertEqual(storage.get_hourly_stats("2026-08-10")[10], 60.0)
        self.assertEqual(storage.get_hourly_stats("2026-08-11"), [0.0] * 24)

    def test_app_usage_and_fragments_use_the_same_rounded_duration(self):
        self._record(
            "a.exe", "2026-08-10T10:00:00", "2026-08-10T10:00:01.234000", 1.234)
        self._record(
            "a.exe", "2026-08-10T10:00:02", "2026-08-10T10:00:03.234000", 1.234)

        fragments = storage.get_fragments_for_date("2026-08-10")
        self.assertEqual(
            [f["duration_seconds"] for f in fragments], [1.23, 1.23])
        self.assertAlmostEqual(storage.get_daily_total("2026-08-10"), 2.46)

    def test_rule_changes_are_visible_to_subsequent_rule_reads(self):
        storage.get_app_rules()   # 先把规则缓存填上
        storage.add_app_rule("child.exe", "parent.exe", "Parent")
        self.assertEqual(storage.get_app_rules()["child.exe"], "parent.exe")
        storage.remove_app_rule("child.exe")
        # 缓存里也要同步失效，而不是等下次规则变更
        self.assertIsNone(storage.get_app_rules().get("child.exe"))

    def test_corrupt_db_can_be_backed_up_and_recreated(self):
        storage.close_conn()
        with open(storage.DB_PATH, "wb") as fh:
            fh.write(b"this is not a sqlite database" * 100)
        with self.assertRaises(storage.sqlite3.DatabaseError):
            storage.init_db()

        backup = storage.backup_corrupt_db()

        self.assertTrue(os.path.exists(backup))
        self.assertFalse(os.path.exists(storage.DB_PATH))
        storage.init_db()
        self.assertEqual(storage.get_daily_total("2026-08-10"), 0)
        self.assertEqual(storage.get_setting("idle_threshold"), "300")

    def test_recent_exe_paths_follow_the_latest_fragment(self):
        self._record("a.exe", "2026-08-10T10:00:00", "2026-08-10T10:01:00", 60.0)
        storage.record_fragment(
            "a.exe", "A", "D:/other/a.exe",
            "2026-08-10T10:01:00", "2026-08-10T10:02:00", 60.0,
        )
        self.assertEqual(
            [r["exe_path"] for r in storage._get_recent_exe_paths()],
            ["D:/other/a.exe", "C:/a.exe"],
        )
        # 回到旧路径时，旧路径重新排到最前
        storage.record_fragment(
            "a.exe", "A", "C:/a.exe",
            "2026-08-10T10:02:00", "2026-08-10T10:03:00", 60.0,
        )
        self.assertEqual(
            [r["exe_path"] for r in storage._get_recent_exe_paths()],
            ["C:/a.exe", "D:/other/a.exe"],
        )

    def test_app_meta_backfills_existing_fragments_on_upgrade(self):
        self._record(
            "legacy.exe", "2026-08-10T10:00:00", "2026-08-10T10:01:00", 60.0)
        # 模拟老版本数据库：app_meta 还没有数据，也没写过回填标记
        with storage._lock, storage._get_conn() as conn:
            conn.execute("DELETE FROM app_meta")
            conn.execute("DELETE FROM settings WHERE key = 'app_meta_ready'")

        storage.init_db()

        self.assertEqual(
            [r["app_name"] for r in storage._get_recent_exe_paths()],
            ["legacy.exe"],
        )

    def test_clear_all_data_clears_app_meta(self):
        self._record("a.exe", "2026-08-10T10:00:00", "2026-08-10T10:01:00", 60.0)
        storage.clear_all_data()
        self.assertEqual(storage._get_recent_exe_paths(), [])


if __name__ == "__main__":
    unittest.main()
