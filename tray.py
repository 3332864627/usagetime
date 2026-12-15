import os

from PySide6.QtWidgets import QSystemTrayIcon, QMenu
from PySide6.QtGui import QIcon, QPixmap, QPainter, QColor
from PySide6.QtCore import Qt, QTimer

from autostart import is_autostart_enabled, toggle_autostart


def _create_tray_icon():
    """加载自定义图标，裁剪为圆形，不存在则用默认绘制。"""
    icon_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "图标.png")
    if os.path.exists(icon_path):
        src = QPixmap(icon_path)
        if not src.isNull():
            size = 64
            px = QPixmap(size, size)
            px.fill(QColor(0, 0, 0, 0))
            p = QPainter(px)
            p.setRenderHint(QPainter.Antialiasing)
            p.setRenderHint(QPainter.SmoothPixmapTransform)
            # 圆形裁剪
            p.setBrush(QColor(255, 255, 255))
            p.setPen(Qt.NoPen)
            p.drawEllipse(0, 0, size, size)
            p.setCompositionMode(QPainter.CompositionMode_SourceIn)
            scaled = src.scaled(size, size, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
            x = (scaled.width() - size) // 2
            y = (scaled.height() - size) // 2
            p.drawPixmap(0, 0, scaled, x, y, size, size)
            p.end()
            return QIcon(px)
    # fallback: 自绘
    px = QPixmap(64, 64)
    px.fill(QColor(0, 0, 0, 0))
    p = QPainter(px)
    p.setRenderHint(QPainter.Antialiasing)
    p.setBrush(QColor(10, 132, 255))
    p.setPen(Qt.NoPen)
    p.drawEllipse(2, 2, 60, 60)
    p.setPen(QColor(255, 255, 255))
    p.drawLine(32, 16, 32, 32)
    p.drawLine(32, 32, 46, 38)
    p.setBrush(QColor(255, 255, 255))
    p.drawEllipse(29, 29, 6, 6)
    p.end()
    return QIcon(px)


class TrayApp(QSystemTrayIcon):
    def __init__(self, monitor, parent=None):
        super().__init__(parent)
        self.monitor = monitor
        self.dashboard = None

        self.setIcon(_create_tray_icon())
        self.setToolTip("屏幕时间统计")

        menu = QMenu()

        act_show = menu.addAction("查看统计")
        act_show.triggered.connect(self._show_dashboard)

        self.act_pause = menu.addAction("暂停统计")
        self.act_pause.triggered.connect(self._toggle_pause)

        self.act_autostart = menu.addAction("开机自启")
        self.act_autostart.setCheckable(True)
        self.act_autostart.setChecked(is_autostart_enabled())
        self.act_autostart.triggered.connect(self._toggle_autostart)

        menu.addSeparator()

        act_quit = menu.addAction("退出")
        act_quit.triggered.connect(self._quit)

        self.setContextMenu(menu)
        self.activated.connect(self._on_activated)

        # 启动后在空闲时预热面板，避免第一次点"查看统计"、第一次切 本周/本月 时卡顿
        self._prewarm_timer = QTimer(self)
        self._prewarm_timer.setSingleShot(True)
        self._prewarm_timer.timeout.connect(self.prewarm_dashboard)
        self._prewarm_timer.start(2500)

    def _ensure_dashboard(self):
        if self.dashboard is None:
            from dashboard import Dashboard
            self.dashboard = Dashboard(self.monitor)
            self.dashboard.tray = self
        return self.dashboard

    def prewarm_dashboard(self):
        """提前建好面板控件、解析图标/显示名，并预取三个页签的数据。

        冷启动时这些一次性工作约 2~3 秒（首次进程扫描、快捷方式扫描、图标提取），
        放到空闲时做掉，之后打开面板和切换 今日/本周/本月 都只剩毫秒级查询。
        """
        if self.dashboard is not None and self.dashboard.isVisible():
            return
        try:
            dashboard = self._ensure_dashboard()
            if dashboard.isVisible():
                return
            for tab in ("weekly", "month", "daily"):
                dashboard._switch_tab(tab)
            dashboard.sync_from_tray()
        except Exception:
            pass

    def _show_dashboard(self):
        try:
            dashboard = self._ensure_dashboard()
        except Exception:
            return
        dashboard.sync_from_tray()
        dashboard.show()
        dashboard.raise_()
        dashboard.activateWindow()
        try:
            dashboard._refresh()
        except Exception:
            # 刷新失败（如 DB 被占用）也不能让面板打不开
            pass

    def _toggle_pause(self):
        if self.monitor.is_paused:
            self.monitor.resume()
        else:
            self.monitor.pause()
        self.sync_from_dashboard()
        if self.dashboard is not None:
            self.dashboard.sync_from_tray()

    def _toggle_autostart(self):
        enabled = toggle_autostart()
        self.act_autostart.setChecked(enabled)
        try:
            from storage import set_setting
            set_setting("autostart", "1" if enabled else "0")
        except Exception:
            pass
        if self.dashboard is not None:
            self.dashboard.sync_from_tray()

    def sync_from_dashboard(self):
        """面板里的操作（暂停、自启）同步到托盘菜单，避免两处显示不一致。"""
        try:
            self.act_pause.setText(
                "继续统计" if self.monitor.is_paused else "暂停统计")
            self.act_autostart.setChecked(is_autostart_enabled())
        except Exception:
            pass

    def _on_activated(self, reason):
        if reason == QSystemTrayIcon.Trigger:
            self._show_dashboard()

    def _quit(self):
        if self.dashboard:
            self.dashboard.close()
        self.monitor.stop()
        from PySide6.QtWidgets import QApplication
        QApplication.quit()
