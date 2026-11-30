"""
掉帧 / 帧率监控面板
====================
基于 dumpsys gfxinfo 定时采样，实时展示 FPS、掉帧率与掉帧事件，
绘制 FPS 趋势曲线，支持阈值判定、过滤与 CSV 导出。

布局：
- 顶部：测量路径(gfxinfo/SurfaceFlinger) + 目标应用/图层 + 采样间隔 + 开始/停止/重置/导出
- 阈值行：掉帧率阈值 / 最低 FPS / 仅看掉帧
- 指标卡片：实时 FPS / 平均 FPS / 累计帧数 / 掉帧率 / 掉帧次数
- FPS 趋势曲线 + 采样明细日志
"""

import time
from typing import List, Optional

from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QGroupBox, QLabel, QSpinBox,
    QDoubleSpinBox, QPushButton, QPlainTextEdit, QComboBox, QCheckBox,
    QFrame, QScrollArea, QMessageBox, QFileDialog,
)
from PyQt6.QtCore import Qt, QTimer, QThread, pyqtSignal
from PyQt6.QtGui import QFont, QColor, QPainter, QPen

from loguru import logger

from core.device.frame_monitor import FrameMonitor, FrameSample, cause_summary, CAUSE_INFO
from core.device.surface_flinger import SurfaceMonitor, app_layers
from ui.styles.theme import Tokens as T


class _PackageLoader(QThread):
    loaded = pyqtSignal(list)

    def __init__(self, device, parent=None):
        super().__init__(parent)
        self._device = device

    def run(self):
        try:
            self.loaded.emit(self._device.list_packages())
        except Exception as e:
            logger.debug(f"加载应用列表失败: {e}")
            self.loaded.emit([])


class _LayerLoader(QThread):
    loaded = pyqtSignal(list)

    def __init__(self, device, parent=None):
        super().__init__(parent)
        self._device = device

    def run(self):
        try:
            ok, out = self._device.shell("dumpsys SurfaceFlinger --list", timeout=10.0)
            self.loaded.emit(app_layers(out) if ok else [])
        except Exception as e:
            logger.debug(f"加载图层列表失败: {e}")
            self.loaded.emit([])


class TrendWidget(QWidget):
    """轻量 FPS 趋势曲线（掉帧点标红，附最低 FPS 参考线）"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._points: List[FrameSample] = []
        self._min_fps = 30.0
        self.setMinimumHeight(150)

    def set_data(self, points: List[FrameSample], min_fps: float):
        self._points = points[-200:]
        self._min_fps = min_fps
        self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = self.width(), self.height()
        p.fillRect(self.rect(), QColor(T.SURFACE))
        left, right, top, bottom = 36, 10, 12, 20
        plot_w = max(1, w - left - right)
        plot_h = max(1, h - top - bottom)
        max_fps = max([60.0] + [s.fps for s in self._points]) * 1.1

        # 网格与 Y 轴刻度
        p.setPen(QPen(QColor(T.BORDER), 1))
        font = QFont("Consolas", 8)
        p.setFont(font)
        for frac in (0, 0.25, 0.5, 0.75, 1.0):
            y = top + plot_h * (1 - frac)
            p.drawLine(left, int(y), w - right, int(y))
            p.setPen(QPen(QColor(T.TEXT_TERTIARY), 1))
            p.drawText(2, int(y) + 4, f"{int(max_fps * frac)}")
            p.setPen(QPen(QColor(T.BORDER), 1))

        # 最低 FPS 参考线
        if max_fps > 0:
            y = top + plot_h * (1 - min(self._min_fps, max_fps) / max_fps)
            p.setPen(QPen(QColor(T.WARNING), 1, Qt.PenStyle.DashLine))
            p.drawLine(left, int(y), w - right, int(y))

        n = len(self._points)
        if n >= 2:
            step = plot_w / (n - 1)
            # FPS 折线
            p.setPen(QPen(QColor(T.PRIMARY), 2))
            prev = None
            for i, s in enumerate(self._points):
                x = left + step * i
                y = top + plot_h * (1 - min(s.fps, max_fps) / max_fps)
                if prev is not None:
                    p.drawLine(int(prev[0]), int(prev[1]), int(x), int(y))
                prev = (x, y)
            # 掉帧点标红
            for i, s in enumerate(self._points):
                if s.dropped:
                    x = left + step * i
                    y = top + plot_h * (1 - min(s.fps, max_fps) / max_fps)
                    p.setPen(QPen(QColor(T.DANGER), 1))
                    p.setBrush(QColor(T.DANGER))
                    p.drawEllipse(int(x) - 3, int(y) - 3, 6, 6)
        else:
            p.setPen(QPen(QColor(T.TEXT_TERTIARY), 1))
            p.drawText(left + 8, top + 20, "开始监控后显示 FPS 趋势")

        p.setPen(QPen(QColor(T.TEXT_SECONDARY), 1))
        p.drawText(left, h - 6, "FPS 趋势（红点=掉帧，虚线=最低 FPS）")
        p.end()


class FramePanel(QWidget):
    """掉帧 / 帧率监控面板"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._adb_device = None
        self._monitor: Optional[FrameMonitor] = None
        self._loader: Optional[_PackageLoader] = None
        self._samples: List[FrameSample] = []
        self._last_seq = -1
        self._init_ui()
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(500)
        self._poll_timer.timeout.connect(self._poll)

    # ---------- 设备 ----------

    def set_adb_device(self, device):
        was_running = self._monitor.running if self._monitor else False
        if was_running:
            self._stop()
        self._adb_device = device
        self._monitor = self._make_monitor(device)
        self._samples.clear()
        self._last_seq = -1
        self._log_view.clear()
        self._trend.set_data([], self._min_fps_spin.value())
        if device is not None:
            self._device_label.setText(device.device_id)
            self._device_label.setStyleSheet(
                f"color: {T.SUCCESS}; font-weight: bold; background: transparent;")
            self._start_btn.setEnabled(True)
            self._reset_btn.setEnabled(True)
            self._refresh_targets()
        else:
            self._device_label.setText("未连接")
            self._device_label.setStyleSheet(
                f"color: {T.TEXT_TERTIARY}; background: transparent;")
            self._start_btn.setEnabled(False)
            self._reset_btn.setEnabled(False)

    def _make_monitor(self, device):
        if self._source_combo.currentData() == "surface":
            return SurfaceMonitor(device)
        return FrameMonitor(device)

    def _on_source_changed(self):
        if self._monitor and self._monitor.running:
            self._stop()
        surface = self._source_combo.currentData() == "surface"
        self._target_label.setText("目标图层:" if surface else "目标应用:")
        self._app_combo.setToolTip(
            "SurfaceFlinger 图层名，如 SurfaceView[com.pkg/com.Activity]#0；"
            "留空自动匹配前台应用主图层" if surface else "应用包名；留空监控当前前台应用")
        self._monitor = self._make_monitor(self._adb_device)
        self._samples.clear()
        self._last_seq = -1
        self._log_view.clear()
        self._trend.set_data([], self._min_fps_spin.value())
        self._update_stats()
        self._refresh_targets()

    def _refresh_targets(self):
        if not self._adb_device or (self._loader and self._loader.isRunning()):
            return
        if self._source_combo.currentData() == "surface":
            self._loader = _LayerLoader(self._adb_device, self)
        else:
            self._loader = _PackageLoader(self._adb_device, self)
        self._loader.loaded.connect(self._on_targets_loaded)
        self._loader.start()

    def _on_targets_loaded(self, items: list):
        surface = self._source_combo.currentData() == "surface"
        current = self._app_combo.currentText()
        self._app_combo.blockSignals(True)
        self._app_combo.clear()
        self._app_combo.addItem("自动（前台应用图层）" if surface else "当前前台应用", "")
        for it in items:
            self._app_combo.addItem(it, it)
        idx = self._app_combo.findText(current)
        if idx >= 0:
            self._app_combo.setCurrentIndex(idx)
        self._app_combo.blockSignals(False)

    # ---------- UI ----------

    def _init_ui(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(10)

        # 顶部控制栏
        top = QHBoxLayout()
        top.setSpacing(8)
        top.addWidget(QLabel("测量路径:"))
        self._source_combo = QComboBox()
        self._source_combo.addItem("应用 UI 渲染 (gfxinfo)", "gfxinfo")
        self._source_combo.addItem("独立渲染层 (SurfaceFlinger)", "surface")
        self._source_combo.setToolTip(
            "gfxinfo：应用 View 体系渲染；SurfaceFlinger：视频/游戏等 SurfaceView 独立送显层")
        self._source_combo.currentIndexChanged.connect(self._on_source_changed)
        top.addWidget(self._source_combo)
        self._target_label = QLabel("目标应用:")
        top.addWidget(self._target_label)
        self._app_combo = QComboBox()
        self._app_combo.setEditable(True)
        self._app_combo.setMinimumWidth(220)
        self._app_combo.addItem("当前前台应用", "")
        top.addWidget(self._app_combo, 1)
        self._refresh_btn = QPushButton("刷新")
        self._refresh_btn.clicked.connect(self._refresh_targets)
        top.addWidget(self._refresh_btn)
        self._device_label = QLabel("未连接")
        self._device_label.setStyleSheet(f"color: {T.TEXT_TERTIARY};")
        top.addWidget(self._device_label)
        top.addStretch()
        layout.addLayout(top)

        # 控制行（独立成行，避免窄面板下顶部溢出）
        ctrl = QHBoxLayout()
        ctrl.setSpacing(8)
        ctrl.addWidget(QLabel("间隔:"))
        self._interval_spin = QDoubleSpinBox()
        self._interval_spin.setRange(0.2, 10.0)
        self._interval_spin.setSingleStep(0.1)
        self._interval_spin.setValue(1.0)
        self._interval_spin.setSuffix(" s")
        self._interval_spin.setFixedWidth(90)
        ctrl.addWidget(self._interval_spin)
        self._start_btn = QPushButton("开始监控")
        self._start_btn.setEnabled(False)
        self._start_btn.clicked.connect(self._start)
        ctrl.addWidget(self._start_btn)
        self._stop_btn = QPushButton("停止")
        self._stop_btn.setEnabled(False)
        self._stop_btn.clicked.connect(self._stop)
        ctrl.addWidget(self._stop_btn)
        self._reset_btn = QPushButton("重置计数")
        self._reset_btn.setEnabled(False)
        self._reset_btn.setToolTip("清零设备端渲染统计（gfxinfo reset / SurfaceFlinger latency-clear）并清空本地采样")
        self._reset_btn.clicked.connect(self._reset)
        ctrl.addWidget(self._reset_btn)
        self._export_btn = QPushButton("导出 CSV")
        self._export_btn.clicked.connect(self._export)
        ctrl.addWidget(self._export_btn)
        ctrl.addStretch()
        layout.addLayout(ctrl)

        # 阈值行
        thr = QHBoxLayout()
        thr.setSpacing(8)
        thr.addWidget(QLabel("掉帧率阈值:"))
        self._jank_spin = QDoubleSpinBox()
        self._jank_spin.setRange(1.0, 100.0)
        self._jank_spin.setValue(10.0)
        self._jank_spin.setSuffix(" %")
        self._jank_spin.setFixedWidth(90)
        self._jank_spin.setToolTip("区间掉帧率达到此值判为掉帧")
        thr.addWidget(self._jank_spin)
        thr.addWidget(QLabel("最低 FPS:"))
        self._min_fps_spin = QDoubleSpinBox()
        self._min_fps_spin.setRange(1.0, 120.0)
        self._min_fps_spin.setValue(30.0)
        self._min_fps_spin.setFixedWidth(90)
        self._min_fps_spin.setToolTip("区间 FPS 低于此值判为掉帧")
        thr.addWidget(self._min_fps_spin)
        self._drop_only_check = QCheckBox("仅看掉帧")
        self._drop_only_check.stateChanged.connect(self._render_log)
        thr.addWidget(self._drop_only_check)
        thr.addStretch()
        self._status_label = QLabel("就绪")
        self._status_label.setStyleSheet(f"color: {T.TEXT_SECONDARY}; background: transparent;")
        thr.addWidget(self._status_label)
        layout.addLayout(thr)

        # 指标卡片
        cards = QHBoxLayout()
        cards.setSpacing(10)
        self._fps_card, self._fps_value = self._metric_card("实时 FPS")
        self._avg_card, self._avg_value = self._metric_card("平均 FPS")
        self._frames_card, self._frames_value = self._metric_card("累计帧数")
        self._rate_card, self._rate_value = self._metric_card("掉帧率", warning=True)
        self._drop_card, self._drop_value = self._metric_card("掉帧次数", danger=True)
        for c in (self._fps_card, self._avg_card, self._frames_card,
                  self._rate_card, self._drop_card):
            cards.addWidget(c, 1)
        layout.addLayout(cards)

        # 趋势曲线
        trend_group = QGroupBox("FPS 趋势")
        tl = QVBoxLayout(trend_group)
        self._trend = TrendWidget()
        tl.addWidget(self._trend)
        layout.addWidget(trend_group)

        # 掉帧原因分析
        cause_group = QGroupBox("掉帧原因分析")
        cl = QVBoxLayout(cause_group)
        self._cause_summary_label = QLabel("累计成因：无细分成因")
        self._cause_summary_label.setStyleSheet(
            f"color: {T.TEXT_PRIMARY}; font-weight: bold; background: transparent;")
        cl.addWidget(self._cause_summary_label)
        self._cause_detail_label = QLabel("开始监控后，掉帧区间会在此给出根因与排查建议。")
        self._cause_detail_label.setWordWrap(True)
        self._cause_detail_label.setStyleSheet(
            f"color: {T.TEXT_SECONDARY}; font-size: {T.FONT_SIZE_SM}pt; background: transparent;")
        cl.addWidget(self._cause_detail_label)
        layout.addWidget(cause_group)

        # 采样明细
        log_group = QGroupBox("采样明细")
        ll = QVBoxLayout(log_group)
        self._log_view = QPlainTextEdit()
        self._log_view.setReadOnly(True)
        self._log_view.setFont(QFont("Consolas", 9))
        self._log_view.setMinimumHeight(160)
        ll.addWidget(self._log_view)
        layout.addWidget(log_group)

        scroll.setWidget(content)
        outer.addWidget(scroll)

    def _metric_card(self, caption: str, danger=False, warning=False):
        card = QFrame()
        card.setStyleSheet(
            f"QFrame {{ background: {T.SURFACE}; border: 1px solid {T.BORDER}; "
            f"border-radius: {T.RADIUS_MD}; }}")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(12, 10, 12, 10)
        lay.setSpacing(2)
        value = QLabel("0")
        color = T.DANGER if danger else (T.WARNING if warning else T.PRIMARY)
        value.setStyleSheet(
            f"font-size: 16pt; font-weight: bold; color: {color}; "
            f"border: none; background: transparent;")
        cap = QLabel(caption)
        cap.setStyleSheet(
            f"font-size: {T.FONT_SIZE_SM}pt; color: {T.TEXT_SECONDARY}; "
            f"border: none; background: transparent;")
        lay.addWidget(value)
        lay.addWidget(cap)
        return card, value

    # ---------- 控制 ----------

    def _start(self):
        if self._monitor is None or self._adb_device is None:
            QMessageBox.information(self, "提示", "请先在左侧连接 ADB 设备")
            return
        pkg = self._app_combo.currentData()
        if pkg is None:
            pkg = self._app_combo.currentText().strip()
        if isinstance(self._monitor, SurfaceMonitor):
            self._monitor.set_layer(pkg or "")
        else:
            self._monitor.set_package(pkg or "")
        self._monitor._interval = self._interval_spin.value()
        self._monitor.jank_threshold = self._jank_spin.value()
        self._monitor.min_fps = self._min_fps_spin.value()
        if not self._monitor.start():
            QMessageBox.warning(self, "启动失败", self._monitor.error or "无法启动监控")
            return
        self._start_btn.setEnabled(False)
        self._stop_btn.setEnabled(True)
        self._app_combo.setEnabled(False)
        self._refresh_btn.setEnabled(False)
        self._interval_spin.setEnabled(False)
        self._poll_timer.start()
        self._status_label.setText(f"监控中：{pkg or '当前前台应用'}")

    def _stop(self):
        self._poll_timer.stop()
        if self._monitor:
            self._monitor.stop()
        self._start_btn.setEnabled(self._adb_device is not None)
        self._stop_btn.setEnabled(False)
        self._app_combo.setEnabled(True)
        self._refresh_btn.setEnabled(True)
        self._interval_spin.setEnabled(True)
        self._poll()
        self._status_label.setText("已停止")

    def _reset(self):
        if self._monitor and self._monitor.reset_device_stats():
            self._samples.clear()
            self._last_seq = self._monitor._seq - 1
            self._log_view.clear()
            self._trend.set_data([], self._min_fps_spin.value())
            self._update_stats()
            self._status_label.setText("已重置设备计数")
        else:
            QMessageBox.warning(self, "提示", "重置失败，请检查设备连接与目标应用")

    # ---------- 轮询 ----------

    def _poll(self):
        if self._monitor is None:
            return
        new, latest = self._monitor.samples_after(self._last_seq)
        self._last_seq = latest
        if new:
            self._samples.extend(new)
            if len(self._samples) > 3600:
                self._samples = self._samples[-3600:]
            for s in new:
                if self._visible(s):
                    self._append_sample(s)
            self._trend.set_data(self._samples, self._min_fps_spin.value())
        self._update_stats()
        if self._monitor.error:
            self._status_label.setText(self._monitor.error)

    def _visible(self, s: FrameSample) -> bool:
        return (not self._drop_only_check.isChecked()) or s.dropped

    def _append_sample(self, s: FrameSample):
        ts = time.strftime("%H:%M:%S", time.localtime(s.wall_time))
        flag = "掉帧" if s.dropped else "正常"
        color = T.DANGER if s.severity == "critical" else (
            T.WARNING if s.dropped else T.TEXT_SECONDARY)
        text = (f"{ts}  FPS {s.fps:5.1f}  帧 {s.frames:4d}  掉帧 {s.janky:3d} "
                f"({s.janky_percent:4.1f}%)  P95 {s.p95:3d}ms  [{flag}] {s.note}")
        self._log_view.appendHtml(
            f'<span style="color:{color}; white-space:pre;">{text}</span>')
        if s.dropped and s.diagnosis:
            self._log_view.appendHtml(
                f'<span style="color:{T.TEXT_SECONDARY}; white-space:pre;">'
                f'        ↳ 原因：{s.diagnosis}</span>')
        sb = self._log_view.verticalScrollBar()
        sb.setValue(sb.maximum())

    def _render_log(self):
        self._log_view.clear()
        for s in self._samples:
            if self._visible(s):
                self._append_sample(s)

    def _update_stats(self):
        st = self._monitor.stats() if self._monitor else {}
        self._fps_value.setText(f"{st.get('last_fps', 0):.1f}")
        self._avg_value.setText(f"{st.get('avg_fps', 0):.1f}")
        self._frames_value.setText(str(st.get('total_frames', 0)))
        self._rate_value.setText(f"{st.get('janky_percent', 0):.1f}%")
        self._drop_value.setText(str(st.get('drop_count', 0)))
        self._cause_summary_label.setText(
            "累计成因：" + cause_summary(st.get("causes", {})))
        last_drop = next((s for s in reversed(self._samples) if s.dropped), None)
        if last_drop is not None and last_drop.diagnosis:
            self._cause_detail_label.setText(
                f"最近掉帧（{time.strftime('%H:%M:%S', time.localtime(last_drop.wall_time))}）："
                f"{last_drop.diagnosis}")
        elif st.get('drop_count', 0) == 0:
            self._cause_detail_label.setText("当前无掉帧。掉帧区间会在此给出根因与排查建议。")

    def _export(self):
        samples = [s for s in self._samples if self._visible(s)]
        if not samples:
            QMessageBox.information(self, "提示", "当前没有可导出的采样数据")
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "导出采样 CSV", "frame_monitor.csv", "CSV 文件 (*.csv)")
        if not path:
            return
        try:
            count = FrameMonitor.export(samples, path)
            self._status_label.setText(f"已导出 {count} 条采样到 {path}")
        except Exception as e:
            QMessageBox.warning(self, "导出失败", str(e))