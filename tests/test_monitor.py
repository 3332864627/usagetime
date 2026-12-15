import threading
import time
import unittest
from datetime import datetime
from unittest.mock import patch

from monitor import (
    WindowMonitor,
    _active_time_cutoff,
    _idle_seconds_from_ticks,
)


class IdleTimeTests(unittest.TestCase):
    def test_tick_counter_wrap_keeps_idle_time_positive(self):
        self.assertAlmostEqual(
            _idle_seconds_from_ticks(0x00000010, 0xFFFFFFF0),
            0.032,
        )

    def test_active_time_is_capped_after_a_long_sleep(self):
        now = 7_200.0
        idle_seconds = 3_600.0
        threshold = 300

        self.assertEqual(
            _active_time_cutoff(now, idle_seconds, threshold),
            3_900.0,
        )

    def test_recent_activity_uses_current_time(self):
        self.assertEqual(_active_time_cutoff(1_000.0, 30.0, 300), 1_000.0)

    @patch("monitor.get_ignored_apps", return_value=set())
    def test_flush_current_accepts_an_idle_cutoff(self, _ignored_apps):
        monitor = WindowMonitor()
        monitor._last_app = "example.exe"
        monitor._last_title = "Example"
        monitor._last_exe = "C:/Example/example.exe"
        monitor._last_start = 100.0

        monitor._flush_current(160.0)

        self.assertEqual(len(monitor._buffer), 1)
        self.assertEqual(monitor._buffer[0]["duration"], 60.0)
        self.assertEqual(
            datetime.fromisoformat(monitor._buffer[0]["end_time"]),
            datetime.fromtimestamp(160.0),
        )

    @patch("monitor.record_fragments_batch")
    @patch("monitor.get_ignored_apps", return_value=set())
    @patch("monitor.get_setting", return_value="300")
    @patch("monitor._get_idle_seconds", return_value=3_600.0)
    @patch("monitor.time.time", return_value=7_200.0)
    def test_stop_after_sleep_does_not_count_the_whole_sleep(
        self,
        _time,
        _idle_seconds,
        _setting,
        _ignored_apps,
        record_batch,
    ):
        monitor = WindowMonitor()
        monitor._last_app = "example.exe"
        monitor._last_title = "Example"
        monitor._last_exe = "C:/Example/example.exe"
        monitor._last_start = 3_500.0

        monitor.stop()

        fragments = record_batch.call_args.args[0]
        self.assertEqual(len(fragments), 1)
        self.assertEqual(fragments[0]["duration"], 400.0)


def _make_monitor(app="x.exe", start=100.0, hwnd=111):
    monitor = WindowMonitor()
    monitor._last_hwnd = hwnd
    monitor._last_app = app
    monitor._last_title = "X"
    monitor._last_exe = "C:/x.exe"
    monitor._last_start = start
    return monitor


def _written(record):
    return [
        fragment
        for call in record.call_args_list
        for fragment in call.args[0]
    ]


def _ignore_set():
    return patch("monitor.get_ignored_apps", return_value=set())


def _setting_300():
    return patch("monitor.get_setting", return_value="300")


class PauseStopTests(unittest.TestCase):
    def test_stop_after_pause_does_not_write_the_paused_span_again(self):
        monitor = _make_monitor(start=100.0)
        with patch("monitor.record_fragments_batch") as record, \
                _ignore_set(), _setting_300(), \
                patch("monitor._get_idle_seconds", return_value=0.0), \
                patch("monitor.time.time", return_value=110.0):
            monitor.pause()
        with patch("monitor.record_fragments_batch", record), \
                _setting_300(), \
                patch("monitor._get_idle_seconds", return_value=20.0), \
                patch("monitor.time.time", return_value=130.0):
            monitor.stop()

        fragments = _written(record)
        self.assertEqual(len(fragments), 1)
        self.assertEqual(fragments[0]["duration"], 10.0)
        self.assertIsNone(monitor._last_app)
        self.assertIsNone(monitor._last_start)

    def test_stop_after_idle_pause_does_not_turn_idle_into_usage(self):
        monitor = _make_monitor(start=100.0)
        monitor._idle_start = 200.0
        monitor._was_idle = True
        with patch("monitor.record_fragments_batch") as record, \
                _setting_300(), \
                patch("monitor.time.time", return_value=5000.0):
            monitor.pause()
        with patch("monitor.record_fragments_batch", record), \
                _setting_300(), \
                patch("monitor._get_idle_seconds", return_value=0.0), \
                patch("monitor.time.time", return_value=5010.0):
            monitor.stop()

        fragments = _written(record)
        self.assertEqual(len(fragments), 1)
        self.assertTrue(fragments[0]["is_idle"])
        self.assertEqual(fragments[0]["duration"], 4800.0)

    def test_resume_starts_a_fresh_fragment_from_the_current_window(self):
        monitor = _make_monitor(start=100.0)
        with patch("monitor.record_fragments_batch"), _ignore_set(), \
                _setting_300(), \
                patch("monitor._get_idle_seconds", return_value=0.0), \
                patch("monitor.time.time", return_value=110.0):
            monitor.pause()
        monitor.resume()
        self.assertFalse(monitor.is_paused)
        self.assertIsNone(monitor._last_app)
        self.assertIsNone(monitor._last_hwnd)


class TickStateTests(unittest.TestCase):
    def test_foreground_window_unavailable_ends_the_old_app_fragment(self):
        monitor = _make_monitor(start=100.0)
        monitor._last_iter_mono = 105.0
        monitor._last_flush = 90.0
        with patch("monitor.record_fragments_batch") as record, \
                patch("monitor._is_locked", return_value=False), \
                patch("monitor._get_idle_seconds", return_value=0.5), \
                _setting_300(), _ignore_set(), \
                patch("monitor.WindowMonitor._get_active_window_info",
                      return_value=(None, None, None, None)), \
                patch("monitor.time.time", return_value=105.0), \
                patch("monitor.time.monotonic", return_value=105.0):
            monitor._tick()
            self.assertIsNone(monitor._last_app)
            self.assertIsNone(monitor._last_hwnd)
            with patch("monitor.time.time", return_value=106.0), \
                    patch("monitor.time.monotonic", return_value=106.0):
                monitor._tick()

        fragments = _written(record)
        self.assertEqual(len(fragments), 1)
        self.assertEqual(fragments[0]["app_name"], "x.exe")
        self.assertEqual(fragments[0]["duration"], 5.0)
        self.assertEqual(record.call_count, 1)

    def test_lock_settles_once_and_does_not_accumulate_while_locked(self):
        monitor = _make_monitor(start=100.0)
        monitor._last_iter_mono = 105.0
        monitor._last_flush = 105.0
        with patch("monitor.record_fragments_batch") as record, \
                patch("monitor._is_locked", return_value=True), \
                patch("monitor.time.time", return_value=105.0), \
                patch("monitor.time.monotonic", return_value=105.0):
            monitor._tick()
            with patch("monitor.time.time", return_value=106.0), \
                    patch("monitor.time.monotonic", return_value=106.0):
                monitor._tick()

        fragments = _written(record)
        self.assertEqual(len(fragments), 1)
        self.assertEqual(fragments[0]["duration"], 5.0)
        self.assertIsNone(monitor._last_app)

    def test_sleep_gap_flushes_to_cutoff_and_does_not_count_sleep(self):
        monitor = _make_monitor(start=100.0)
        monitor._last_iter_mono = 105.0
        monitor._last_flush = 105.0
        with patch("monitor.record_fragments_batch") as record, \
                patch("monitor._is_locked", return_value=True), \
                patch("monitor.time.time", return_value=3705.0), \
                patch("monitor.time.monotonic", return_value=3705.0):
            monitor._tick()

        fragments = _written(record)
        self.assertEqual(len(fragments), 1)
        self.assertEqual(fragments[0]["duration"], 5.0)
        self.assertIsNone(monitor._last_app)

    def test_wake_without_lock_does_not_backfill_sleep_as_usage(self):
        monitor = _make_monitor(start=100.0)
        monitor._last_iter_mono = 105.0
        monitor._last_flush = 105.0
        with patch("monitor.record_fragments_batch") as record, \
                patch("monitor._is_locked", return_value=False), \
                patch("monitor._get_idle_seconds", return_value=3600.0), \
                _setting_300(), _ignore_set(), \
                patch("monitor.time.time", return_value=3705.0), \
                patch("monitor.time.monotonic", return_value=3705.0):
            monitor._tick()

        fragments = _written(record)
        self.assertEqual(len(fragments), 1)
        self.assertEqual(fragments[0]["duration"], 5.0)
        self.assertEqual(
            fragments[0]["start_time"],
            datetime.fromtimestamp(100.0).isoformat(),
        )
        self.assertTrue(monitor._was_idle)

    def test_wall_clock_jump_is_not_treated_as_sleep(self):
        monitor = _make_monitor(start=100.0)
        monitor._last_iter_mono = 105.0
        monitor._last_flush = 105.0
        # 墙钟被往前调了 1 小时，但单调时钟只过了 1 秒：不算挂起
        with patch("monitor.record_fragments_batch") as record, \
                patch("monitor._is_locked", return_value=False), \
                patch("monitor._get_idle_seconds", return_value=0.5), \
                _setting_300(), _ignore_set(), \
                patch("monitor.WindowMonitor._get_active_window_info",
                      return_value=(111, "x.exe", "X", "C:/x.exe")), \
                patch("monitor.time.time", return_value=3706.0), \
                patch("monitor.time.monotonic", return_value=106.0):
            monitor._tick()

        self.assertEqual(_written(record), [])
        self.assertEqual(monitor._last_app, "x.exe")
        self.assertEqual(monitor._last_start, 100.0)

    def test_idle_recovery_settles_idle_without_crediting_the_old_app(self):
        monitor = _make_monitor(start=100.0)
        monitor._last_iter_mono = 1004.0
        monitor._last_flush = 105.0
        monitor._was_idle = True
        monitor._idle_start = 405.0
        with patch("monitor.record_fragments_batch") as record, \
                patch("monitor._is_locked", return_value=False), \
                patch("monitor._get_idle_seconds", return_value=1.0), \
                _setting_300(), _ignore_set(), \
                patch("monitor.WindowMonitor._get_active_window_info",
                      return_value=(None, None, None, None)), \
                patch("monitor.time.time", return_value=1005.0), \
                patch("monitor.time.monotonic", return_value=1005.0):
            monitor._tick()

        fragments = _written(record)
        self.assertEqual(len(fragments), 1)
        self.assertTrue(fragments[0]["is_idle"])
        self.assertEqual(fragments[0]["duration"], 600.0)
        self.assertFalse(monitor._was_idle)
        self.assertIsNone(monitor._last_app)
        self.assertIsNone(monitor._last_start)

    def test_db_read_failures_do_not_abort_the_tick(self):
        monitor = _make_monitor(start=100.0)
        monitor._last_iter_mono = 105.0
        monitor._last_flush = 90.0
        with patch("monitor.record_fragments_batch") as record, \
                patch("monitor._is_locked", return_value=False), \
                patch("monitor._get_idle_seconds", return_value=0.5), \
                patch("monitor.get_setting",
                      side_effect=RuntimeError("database is locked")), \
                patch("monitor.get_ignored_apps",
                      side_effect=RuntimeError("database is locked")), \
                patch("monitor.WindowMonitor._get_active_window_info",
                      return_value=(111, "x.exe", "X", "C:/x.exe")), \
                patch("monitor.time.time", return_value=105.0), \
                patch("monitor.time.monotonic", return_value=105.0):
            monitor._tick()

        fragments = _written(record)
        self.assertEqual(len(fragments), 1)
        self.assertEqual(fragments[0]["duration"], 5.0)


class FlushTests(unittest.TestCase):
    FRAGMENT = {
        "app_name": "x.exe",
        "window_title": None,
        "exe_path": "",
        "start_time": "2026-12-15T10:00:00",
        "end_time": "2026-12-15T10:00:10",
        "duration": 10.0,
        "is_idle": False,
    }

    def test_failed_flush_keeps_buffer_and_retries(self):
        monitor = WindowMonitor()
        monitor._buffer.append(dict(self.FRAGMENT))
        with patch("monitor.record_fragments_batch",
                   side_effect=[RuntimeError("locked"), None]) as record:
            monitor._flush_to_db()
            self.assertEqual(len(monitor._buffer), 1)
            monitor._flush_to_db()

        self.assertEqual(record.call_count, 2)
        self.assertEqual(monitor._buffer, [])

    def test_concurrent_flush_writes_each_fragment_once(self):
        monitor = WindowMonitor()
        monitor._buffer.append(dict(self.FRAGMENT))
        started = threading.Event()
        release = threading.Event()

        def slow_write(batch):
            started.set()
            release.wait(2.0)

        with patch("monitor.record_fragments_batch",
                   side_effect=slow_write) as record:
            first = threading.Thread(target=monitor._flush_to_db)
            first.start()
            self.assertTrue(started.wait(2.0))
            second = threading.Thread(target=monitor._flush_to_db)
            second.start()
            time.sleep(0.05)
            release.set()
            first.join(2.0)
            second.join(2.0)

        self.assertEqual(record.call_count, 1)
        self.assertEqual(monitor._buffer, [])

    def test_flush_current_caps_a_stalled_span(self):
        monitor = _make_monitor(start=100.0)
        monitor._idle_threshold = 300
        with _ignore_set():
            monitor._flush_current(end_time=3700.0)

        self.assertEqual(len(monitor._buffer), 1)
        expected = 2 * 300 + 2 * monitor._flush_interval + 5
        self.assertEqual(monitor._buffer[0]["duration"], expected)
        self.assertEqual(
            monitor._buffer[0]["start_time"],
            datetime.fromtimestamp(3700.0 - expected).isoformat(),
        )

    def test_ignored_app_fragment_is_not_buffered(self):
        monitor = _make_monitor(app="ignored.exe", start=100.0)
        with patch("monitor.get_ignored_apps", return_value={"ignored.exe"}):
            monitor._flush_current(end_time=105.0)
        self.assertEqual(monitor._buffer, [])

    def test_clear_buffer_drops_pending_fragments_and_resets_state(self):
        monitor = _make_monitor(start=100.0)
        monitor._buffer.append(dict(self.FRAGMENT))
        monitor._was_idle = True
        monitor._idle_start = 50.0
        monitor._last_iter_mono = 105.0

        monitor.clear_buffer()

        self.assertEqual(monitor._buffer, [])
        self.assertIsNone(monitor._last_app)
        self.assertIsNone(monitor._last_hwnd)
        self.assertIsNone(monitor._last_start)
        self.assertFalse(monitor._was_idle)
        self.assertFalse(monitor.is_paused)


if __name__ == "__main__":
    unittest.main()
