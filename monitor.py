import time
import threading
import ctypes
import ctypes.wintypes as wintypes
from datetime import datetime

import win32gui
import win32process
import psutil

from storage import (
    record_fragments_batch, get_ignored_apps, get_app_rules, get_setting,
    canonical_app_name,
)


# ── Idle 检测 ─────────────────────────────────────────────────

class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint),
        ("dwTime", ctypes.c_uint),
    ]


def _get_idle_seconds():
    lii = LASTINPUTINFO()
    lii.cbSize = ctypes.sizeof(lii)
    if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii)):
        return 0.0
    ctypes.windll.kernel32.GetTickCount.restype = wintypes.DWORD
    tick = ctypes.windll.kernel32.GetTickCount()
    return _idle_seconds_from_ticks(tick, lii.dwTime)


def _idle_seconds_from_ticks(current_tick, last_input_tick):
    """计算空闲秒数，并正确处理 DWORD 回绕。"""
    elapsed_ms = (int(current_tick) - int(last_input_tick)) & 0xFFFFFFFF
    return elapsed_ms / 1000.0


def _active_time_cutoff(now, idle_seconds, idle_threshold):
    """返回当前应用最多可以计时到的墙钟时间。"""
    if idle_seconds <= idle_threshold:
        return now
    return now - idle_seconds + idle_threshold


# ── 锁屏检测 ──────────────────────────────────────────────────

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_user32.OpenInputDesktop.restype = wintypes.HANDLE
_user32.OpenInputDesktop.argtypes = [wintypes.DWORD, wintypes.BOOL,
                                     wintypes.DWORD]
_user32.CloseDesktop.argtypes = [wintypes.HANDLE]
_user32.GetUserObjectInformationW.argtypes = [
    wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
    wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
]

UOI_NAME = 2
DESKTOP_READOBJECTS = 0x0001

# 两次循环间隔超过这个秒数，说明进程被挂起过（睡眠/待机），这段时间不应计入
SLEEP_GAP = 5.0


def _is_locked():
    """判断当前是否处于锁屏 / UAC 安全桌面。

    锁屏后输入桌面从 "Default" 切到 "Winlogon"，此时前台窗口冻结在
    锁屏前的值、空闲计时又会被待机恢复重置，导致继续给旧应用累加时长。
    句柄拿不到一律按锁屏处理；API 异常时返回 False（宁可多记，不能停记）。
    """
    try:
        hdesk = _user32.OpenInputDesktop(0, False, DESKTOP_READOBJECTS)
        if not hdesk:
            return True
        try:
            buf = ctypes.create_unicode_buffer(64)
            needed = wintypes.DWORD()
            ok = _user32.GetUserObjectInformationW(
                hdesk, UOI_NAME, buf, ctypes.sizeof(buf),
                ctypes.byref(needed),
            )
            return (not ok) or (buf.value != "Default")
        finally:
            _user32.CloseDesktop(hdesk)
    except Exception:
        return False


# ── 忽略的系统进程 ────────────────────────────────────────────

_IGNORED = {
    "searchui.exe", "searchhost.exe", "shellexperiencehost.exe", "openwith.exe",
    "textinputhost.exe", "lockapp.exe", "applicationframehost.exe",
    "systemsettings.exe", "searchapp.exe", "startmenuexperiencehost.exe",
    "runtimebroker.exe", "sihost.exe", "fontdrvhost.exe",
    "dwm.exe", "csrss.exe",
    "usagetracker.exe", "usagetime.exe",
}


# ── 监控主类 ──────────────────────────────────────────────────

class WindowMonitor:
    # 写库持续失败时缓冲的上限，超出后丢弃最旧的片段
    _MAX_BUFFER = 2000

    def __init__(self, poll_interval=1.0):
        self.poll_interval = poll_interval
        self._running = False
        self._paused = False
        self._thread = None

        self._last_hwnd = None
        self._last_app = None
        self._last_title = None
        self._last_exe = None
        self._last_start = None

        self._was_idle = False
        self._idle_start = None
        self._idle_threshold = 300   # 最近一次读到的阈值，DB 读失败时沿用

        # 内存缓冲区，定期 flush 到 DB
        self._buffer = []
        self._buffer_lock = threading.Lock()
        # 计时状态和落库共用一把可重入锁：采集线程与界面线程（暂停/退出/清空）不能同时改
        self._state_lock = threading.RLock()
        self._flush_interval = 10.0  # 每 10 秒 flush 一次
        self._last_flush = time.monotonic()
        self._last_iter = None       # 上一轮循环的墙钟时间，用于结算挂起
        self._last_iter_mono = None  # 上一轮循环的单调时钟，用于识别挂起（不受改时间影响）

    @property
    def is_paused(self):
        return self._paused

    @property
    def idle_threshold(self):
        try:
            value = int(get_setting("idle_threshold", "300"))
        except (ValueError, TypeError):
            value = 300
        except Exception:
            # DB 暂时不可用：沿用上次的值，别让整轮 _tick 中断
            return self._idle_threshold
        self._idle_threshold = value
        return value

    def start(self):
        self._running = True
        self._last_start = None
        self._last_iter = None
        self._last_iter_mono = None
        self._last_flush = time.monotonic()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _reset_state(self):
        """清空当前窗口的计时状态（不碰缓冲区）。"""
        self._last_hwnd = None
        self._last_app = None
        self._last_title = None
        self._last_exe = None
        self._last_start = None

    def stop(self):
        self._running = False
        if self._thread:
            self._thread.join(timeout=5)
        with self._state_lock:
            now = time.time()
            try:
                if self._was_idle:
                    self._flush_idle(self._idle_start, now)
                elif not self._paused:
                    idle_secs = _get_idle_seconds()
                    self._flush_current(
                        _active_time_cutoff(now, idle_secs, self.idle_threshold)
                    )
            except Exception:
                pass
            self._was_idle = False
            self._idle_start = None
            self._reset_state()
            self._flush_to_db()

    def pause(self):
        with self._state_lock:
            if self._paused:
                return
            now = time.time()
            try:
                if self._was_idle:
                    self._flush_idle(self._idle_start, now)
                else:
                    idle_secs = _get_idle_seconds()
                    self._flush_current(
                        _active_time_cutoff(now, idle_secs, self.idle_threshold)
                    )
            except Exception:
                pass
            self._flush_to_db()
            # 结算后必须清状态，否则 stop() 会拿同一个 _last_start 再写一遍
            # （空闲后暂停再退出时，会把整段空闲当成使用时长记给旧应用）
            self._was_idle = False
            self._idle_start = None
            self._reset_state()
            self._paused = True

    def resume(self):
        with self._state_lock:
            if self._paused:
                self._paused = False
                self._was_idle = False
                self._idle_start = None
                self._reset_state()   # 暂停期间窗口可能已变，恢复后重新识别

    # ── 前台窗口检测（GetForegroundWindow） ─────────────────────

    def _get_active_window_info(self):
        """用 GetForegroundWindow 获取前台窗口信息。"""
        hwnd = win32gui.GetForegroundWindow()
        if not hwnd or not win32gui.IsWindowVisible(hwnd):
            return None, None, None, None

        title = win32gui.GetWindowText(hwnd)
        if not title or len(title) < 2:
            return None, None, None, None

        try:
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            proc = psutil.Process(pid)
            name = proc.name().lower()
            exe = proc.exe() or ""
        except (psutil.NoSuchProcess, psutil.AccessDenied, Exception):
            return None, None, None, None

        if name in _IGNORED:
            return None, None, None, None

        # 应用合并规则
        try:
            rules = get_app_rules()
        except Exception:
            rules = {}   # DB 暂时读不到：先不合并，别让本轮 tick 中断
        name = canonical_app_name(name, rules, exe)

        return hwnd, name, title, exe

    # ── 缓冲区操作 ─────────────────────────────────────────────

    def _add_to_buffer(self, fragment):
        with self._buffer_lock:
            self._buffer.append(fragment)

    def _flush_to_db(self):
        """将缓冲区中的片段写入数据库。

        先写库、成功后再清缓冲：写失败时片段留在缓冲里等下一轮重试，
        不会因为一次 DB 锁冲突就永久丢失。
        整个过程持 _state_lock，避免采集线程和界面线程各拿同一批片段写两遍。
        """
        with self._state_lock:
            with self._buffer_lock:
                if not self._buffer:
                    return
                batch = self._buffer[:]
            try:
                record_fragments_batch(batch)
            except Exception:
                # 写库失败：保留缓冲下次重试；缓冲过大时丢弃最旧的，防止无限增长
                with self._buffer_lock:
                    overflow = len(self._buffer) - self._MAX_BUFFER
                    if overflow > 0:
                        del self._buffer[:overflow]
                return
            with self._buffer_lock:
                del self._buffer[:len(batch)]

    def clear_buffer(self):
        """丢弃尚未落库的片段并重置计时状态（清空数据时调用）。"""
        with self._state_lock:
            with self._buffer_lock:
                self._buffer.clear()
            self._reset_state()
            self._was_idle = False
            self._idle_start = None

    # ── Flush ─────────────────────────────────────────────────

    def _flush_current(self, end_time=None):
        """将当前正在计时的片段 flush 到缓冲区。"""
        if not (self._last_app and self._last_start):
            return
        end_time = time.time() if end_time is None else end_time
        start_time = self._last_start
        duration = end_time - start_time
        # 放宽上限：正常片段最长是"空闲宽限期 + 几个 flush 周期"，超过说明中间有
        # tick 异常或时钟跳变，只记最近这一段，避免一次补记几小时
        max_duration = 2 * self._idle_threshold + 2 * self._flush_interval + 5
        if duration > max_duration:
            start_time = end_time - max_duration
            duration = max_duration
        if duration < 0.5:
            return
        try:
            ignored = get_ignored_apps()
        except Exception:
            ignored = ()   # DB 暂时读不到：先按未忽略入缓冲，统计查询本身也会过滤忽略项
        if self._last_app.lower() in ignored:
            return
        self._add_to_buffer({
            "app_name": self._last_app,
            "window_title": self._last_title,
            "exe_path": self._last_exe,
            "start_time": datetime.fromtimestamp(start_time).isoformat(),
            "end_time": datetime.fromtimestamp(end_time).isoformat(),
            "duration": duration,
            "is_idle": False,
        })

    def _flush_idle(self, idle_start, idle_end):
        duration = idle_end - idle_start
        if duration >= 0.5:
            start_iso = datetime.fromtimestamp(idle_start).isoformat()
            end_iso = datetime.fromtimestamp(idle_end).isoformat()
            self._add_to_buffer({
                "app_name": self._last_app or "idle",
                "window_title": "idle",
                "exe_path": "",
                "start_time": start_iso,
                "end_time": end_iso,
                "duration": duration,
                "is_idle": True,
            })

    # ── 主循环 ────────────────────────────────────────────────

    def _loop(self):
        while self._running:
            try:
                self._tick()
            except Exception:
                # 单轮出错（DB 被锁、磁盘满、API 异常）不能让采集线程死掉，
                # 否则程序还在托盘跑着却不再记录，且没有任何提示。
                pass
            time.sleep(self.poll_interval)

    def _tick(self):
        with self._state_lock:
            now = time.time()
            mono = time.monotonic()
            gap = mono - self._last_iter_mono if self._last_iter_mono is not None else 0.0
            self._last_iter_mono = mono
            self._last_iter = now

            if self._paused:
                return

            # 进程被挂起过（睡眠/待机）：结算到挂起前，挂起期间不计时
            if gap > SLEEP_GAP:
                cutoff = now - gap
                if self._was_idle:
                    self._flush_idle(self._idle_start, cutoff)
                else:
                    self._flush_current(cutoff)
                self._flush_to_db()
                self._was_idle = False
                self._idle_start = None
                self._reset_state()

            # 锁屏 / UAC 安全桌面：先结算，再停表；解锁后靠状态已清空重新起算
            if _is_locked():
                if self._was_idle:
                    self._flush_idle(self._idle_start, now)
                else:
                    self._flush_current()
                self._flush_to_db()
                self._was_idle = False
                self._idle_start = None
                self._reset_state()
                return

            idle_secs = _get_idle_seconds()
            idle_threshold = self.idle_threshold
            is_idle = idle_secs > idle_threshold
            now = time.time()

            if is_idle and not self._was_idle:
                # 刚进入 idle
                active_end = _active_time_cutoff(
                    now, idle_secs, idle_threshold
                )
                self._flush_current(active_end)
                self._idle_start = active_end
                self._was_idle = True

            elif not is_idle and self._was_idle:
                # 从 idle 恢复：空闲段结算掉，窗口重新识别
                self._flush_idle(self._idle_start, now)
                self._was_idle = False
                self._idle_start = None
                self._reset_state()

            elif not is_idle:
                # 正常计时
                hwnd, app_name, title, exe = self._get_active_window_info()
                if not hwnd:
                    # 忽略进程 / 提权进程 / 无标题窗口：结算并停表，
                    # 不能把这段时间继续记到上一个应用头上
                    self._flush_current()
                    self._reset_state()
                elif hwnd != self._last_hwnd:
                    self._flush_current()
                    self._last_hwnd = hwnd
                    self._last_app = app_name
                    self._last_title = title
                    self._last_exe = exe
                    self._last_start = time.time()

            # 定期 flush 缓冲区到 DB（空闲期间不 flush）
            if not self._was_idle and mono - self._last_flush >= self._flush_interval:
                self._flush_current()
                self._flush_to_db()
                if self._last_app:
                    self._last_start = time.time()
                self._last_flush = mono
