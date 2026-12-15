import sys
import os
import ctypes
import ctypes.wintypes as wintypes
import sqlite3

if getattr(sys, 'frozen', False):
    sys.path.insert(0, os.path.dirname(sys.executable))
else:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QMessageBox

import storage
from storage import init_db, is_first_run
from monitor import WindowMonitor
from tray import TrayApp, _create_tray_icon


_INSTANCE_MUTEX_NAME = "Local\\DABIAN-afk.UsageTracker"
# 第二次启动时用它通知已运行的实例把面板弹出来
_SHOW_EVENT_NAME = "Local\\DABIAN-afk.UsageTracker.Show"


def _acquire_single_instance():
    """返回互斥量句柄；已有实例运行时返回 None。"""
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    handle = kernel32.CreateMutexW(None, False, _INSTANCE_MUTEX_NAME)
    if not handle:
        return None
    if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        kernel32.CloseHandle(handle)
        return None
    return handle


def _create_show_event():
    """创建自动复位的显示事件，供第二个实例 SetEvent 唤醒。"""
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateEventW.restype = wintypes.HANDLE
    kernel32.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL,
                                      wintypes.BOOL, wintypes.LPCWSTR]
    return kernel32.CreateEventW(None, False, False, _SHOW_EVENT_NAME)


def _signal_existing_instance():
    """已有实例在运行时，通知它把面板显示出来。"""
    kernel32 = ctypes.windll.kernel32
    kernel32.OpenEventW.restype = wintypes.HANDLE
    kernel32.OpenEventW.argtypes = [wintypes.DWORD, wintypes.BOOL,
                                    wintypes.LPCWSTR]
    kernel32.SetEvent.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel32.OpenEventW(0x0002, False, _SHOW_EVENT_NAME)  # EVENT_MODIFY_STATE
    if not handle:
        return False
    try:
        kernel32.SetEvent(handle)
    finally:
        kernel32.CloseHandle(handle)
    return True


def _consume_show_signal(handle):
    """非阻塞检查显示事件是否被触发（WAIT_OBJECT_0 == 0）。"""
    if not handle:
        return False
    kernel32 = ctypes.windll.kernel32
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    return kernel32.WaitForSingleObject(handle, 0) == 0


def _is_corrupt_error(exc):
    """区分"库文件损坏"和"被锁/无权限"等其它数据库错误。"""
    code = getattr(exc, "sqlite_errorcode", None)
    if code is not None and code in (
        getattr(sqlite3, "SQLITE_CORRUPT", 11),
        getattr(sqlite3, "SQLITE_NOTADB", 26),
    ):
        return True
    message = str(exc).lower()
    return ("not a database" in message or "malformed" in message
            or "corrupt" in message)


def _init_database():
    """初始化数据库；库文件损坏时改名备份后重建。

    返回损坏库的备份路径（没有发生重建时返回 None），其它错误原样抛出。
    """
    try:
        init_db()
        return None
    except sqlite3.DatabaseError as exc:
        if not _is_corrupt_error(exc):
            raise
        backup = storage.backup_corrupt_db()
        init_db()
        return backup


def main():
    instance_mutex = _acquire_single_instance()
    if instance_mutex is None:
        # 已经有一个实例在托盘里运行：让它把面板弹出来（相当于“再次打开应用”）
        _signal_existing_instance()
        return

    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    app.setWindowIcon(_create_tray_icon())

    try:
        backup = _init_database()
    except Exception as exc:
        QMessageBox.critical(
            None, "屏幕时间统计",
            f"数据库初始化失败，程序无法启动：\n{storage.DB_PATH}\n\n{exc}",
        )
        ctypes.windll.kernel32.CloseHandle(instance_mutex)
        sys.exit(1)
    if backup:
        QMessageBox.information(
            None, "屏幕时间统计",
            f"检测到数据库损坏，已备份为：\n{backup}\n并重新创建了空数据库。",
        )

    # 首次运行引导
    if is_first_run():
        from dashboard import _FirstRunWizard
        wizard = _FirstRunWizard()
        wizard.exec()

    monitor = WindowMonitor(poll_interval=1.0)
    monitor.start()

    tray = TrayApp(monitor)
    tray.show()

    show_event = _create_show_event()

    def _poll_show_signal():
        if _consume_show_signal(show_event):
            try:
                tray._show_dashboard()
            except Exception:
                pass

    show_timer = QTimer()
    show_timer.timeout.connect(_poll_show_signal)
    show_timer.start(300)

    exit_code = app.exec()
    ctypes.windll.kernel32.CloseHandle(instance_mutex)
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
