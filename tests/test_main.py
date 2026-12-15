import os
import sqlite3
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import main
import storage


class SingleInstanceTests(unittest.TestCase):
    @patch("main.ctypes.windll.kernel32")
    def test_existing_instance_is_rejected(self, kernel32):
        kernel32.CreateMutexW = MagicMock(return_value=123)
        kernel32.GetLastError.return_value = 183

        handle = main._acquire_single_instance()

        self.assertIsNone(handle)
        kernel32.CloseHandle.assert_called_once_with(123)

    @patch("main.ctypes.windll.kernel32")
    def test_first_instance_keeps_mutex_handle(self, kernel32):
        kernel32.CreateMutexW = MagicMock(return_value=123)
        kernel32.GetLastError.return_value = 0

        handle = main._acquire_single_instance()

        self.assertEqual(handle, 123)
        kernel32.CloseHandle.assert_not_called()


class DatabaseInitTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.original_db_path = storage.DB_PATH
        self.addCleanup(setattr, storage, "DB_PATH", self.original_db_path)
        self.addCleanup(storage.close_conn)
        storage.DB_PATH = os.path.join(self.temp_dir.name, "usage.db")

    def test_healthy_database_needs_no_backup(self):
        self.assertIsNone(main._init_database())
        self.assertTrue(os.path.exists(storage.DB_PATH))

    def test_corrupt_database_is_backed_up_and_recreated(self):
        with open(storage.DB_PATH, "wb") as fh:
            fh.write(b"not a database" * 64)

        backup = main._init_database()

        self.assertIsNotNone(backup)
        self.assertTrue(os.path.exists(backup))
        self.assertTrue(os.path.exists(storage.DB_PATH))
        self.assertEqual(storage.get_setting("idle_threshold"), "300")
        self.assertEqual(storage.get_daily_total("2026-08-10"), 0)

    def test_corrupt_error_is_distinguished_from_locked_error(self):
        self.assertFalse(main._is_corrupt_error(
            sqlite3.OperationalError("database is locked")))
        self.assertTrue(main._is_corrupt_error(
            sqlite3.DatabaseError("file is not a database")))


class ShowDashboardSignalTests(unittest.TestCase):
    @patch("main.ctypes.windll.kernel32")
    def test_second_launch_signals_running_instance(self, kernel32):
        kernel32.OpenEventW.return_value = 456

        self.assertTrue(main._signal_existing_instance())

        kernel32.SetEvent.assert_called_once_with(456)
        kernel32.CloseHandle.assert_called_once_with(456)

    @patch("main.ctypes.windll.kernel32")
    def test_second_launch_without_event_returns_false(self, kernel32):
        kernel32.OpenEventW.return_value = 0

        self.assertFalse(main._signal_existing_instance())
        kernel32.SetEvent.assert_not_called()

    @patch("main.ctypes.windll.kernel32")
    def test_show_signal_is_consumed(self, kernel32):
        kernel32.WaitForSingleObject.return_value = 0
        self.assertTrue(main._consume_show_signal(789))
        kernel32.WaitForSingleObject.assert_called_once_with(789, 0)

        kernel32.WaitForSingleObject.return_value = 258  # WAIT_TIMEOUT
        self.assertFalse(main._consume_show_signal(789))
        self.assertFalse(main._consume_show_signal(None))


if __name__ == "__main__":
    unittest.main()
