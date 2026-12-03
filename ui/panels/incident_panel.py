"""
问题诊断与一键修复面板
========================
把「掉帧监控」与「Logcat 日志」按时间戳对齐成统一问题时间线：
- 左侧：问题事件列表（时间 / 类型 / 严重度 / 标题）
- 右侧：根因解释 + 对齐证据（掉帧区间 + 同窗口日志）+ 解决方案 + 一键修复

一键修复会先弹出确认框列出将执行的 ADB 动作与风险，确认后后台执行并回显结果。
"""

import time
from typing import List, Optional

from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QGroupBox, QLabel, QDoubleSpinBox,
    QPushButton, QPlainTextEdit, QListWidget, QListWidgetItem, QSplitter,
    QMessageBox, QFrame, QScrollArea,
)
from PyQt6.QtCore import Qt, QTimer, QThread, pyqtSignal
from PyQt6.QtGui import QFont, QColor

from loguru import logger

from core.analysis.incident import (
    Incident, Remedy, align_incidents, one_click_plan, execute_plan, execute_remedy,
)
from ui.styles.theme import Tokens as T


class _FixWorker(QThread):
    finished = pyqtSignal(list)

    def __init__(self, device, plan: List[Remedy], package: str, parent=None):
        super().__init__(parent)
        self._device = device
        self._plan = plan
        self._package = package

    def run(self):
        try:
            self.finished.emit(execute_plan(self._device, self._plan, self._package))
        except Exception as e:  # pragma: no cover
            logger.debug(f"一键修复执行异常: {e}")
            self.finished.emit([{"cmd": "-", "ok": False, "out": str(e),
                                 "remedy": "执行异常"}])


class IncidentPanel(QWidget):
    """问题时间线对齐 + 解决方案 + 一键修复"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._adb_device = None
        self._frame_panel = None
        self._logcat_panel = None
        self._incidents: List[Incident] = []
        self._selected_key = None
        self._worker: Optional[_FixWorker] = None
        self._signature = None
        self._init_ui()
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(1000)
        self._poll_timer.timeout.connect(self._poll)
        self._poll_timer.start()

    # ---------- 来源 / 设备 ----------

    def set_sources(self, frame_panel, logcat_panel):
        self._frame_panel = frame_panel
        self._logcat_panel = logcat_panel

    def set_adb_device(self, device):
        self._adb_device = device
        if device is not None:
            self._device_label.setText(device.device_id)
            self._device_label.setStyleSheet(
                f"color: {T.SUCCESS}; font-weight: bold; background: transparent;")
        else:
            self._device_label.setText("未连接")
            self._device_label.setStyleSheet(
                f"color: {T.TEXT_TERTIARY}; background: transparent;")
            self._incidents = []
            self._signature = None
            self._list.clear()
            self._clear_detail()
        self._update_fix_enabled()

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

        top = QHBoxLayout()
        top.setSpacing(8)
        top.addWidget(QLabel("关联窗口:"))
        self._window_spin = QDoubleSpinBox()
        self._window_spin.setRange(0.5, 10.0)
        self._window_spin.setSingleStep(0.5)
        self._window_spin.setValue(2.0)
        self._window_spin.setSuffix(" s")
        self._window_spin.setFixedWidth(90)
        self._window_spin.setToolTip("掉帧区间前后该秒数内的日志视为同一问题")
        self._window_spin.valueChanged.connect(self._force_refresh)
        top.addWidget(self._window_spin)
        self._refresh_btn = QPushButton("立即对齐")
        self._refresh_btn.clicked.connect(self._force_refresh)
        top.addWidget(self._refresh_btn)
        self._device_label = QLabel("未连接")
        self._device_label.setStyleSheet(f"color: {T.TEXT_TERTIARY};")
        top.addWidget(self._device_label)
        top.addStretch()
        self._status_label = QLabel("就绪：连接设备并开启掉帧监控 / Logcat 后自动对齐")
        self._status_label.setStyleSheet(f"color: {T.TEXT_SECONDARY}; background: transparent;")
        top.addWidget(self._status_label)
        layout.addLayout(top)

        split = QSplitter(Qt.Orientation.Horizontal)
        # 左：时间线
        left = QWidget()
        ll = QVBoxLayout(left)
        ll.setContentsMargins(0, 0, 0, 0)
        ll.addWidget(QLabel("问题时间线（按时间对齐）"))
        self._list = QListWidget()
        self._list.setFont(QFont("Consolas", 9))
        self._list.currentRowChanged.connect(self._on_select)
        ll.addWidget(self._list)
        split.addWidget(left)
        # 右：详情
        right = QWidget()
        rl = QVBoxLayout(right)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.setSpacing(8)
        self._title_label = QLabel("未选择问题")
        self._title_label.setStyleSheet(
            f"color: {T.TEXT_PRIMARY}; font-weight: bold; font-size: 11pt; background: transparent;")
        self._title_label.setWordWrap(True)
        rl.addWidget(self._title_label)
        self._meta_label = QLabel("")
        self._meta_label.setStyleSheet(f"color: {T.TEXT_SECONDARY}; background: transparent;")
        rl.addWidget(self._meta_label)

        cause_group = QGroupBox("根因解释")
        cl = QVBoxLayout(cause_group)
        self._cause_view = QPlainTextEdit()
        self._cause_view.setReadOnly(True)
        self._cause_view.setMaximumHeight(90)
        cl.addWidget(self._cause_view)
        rl.addWidget(cause_group)

        ev_group = QGroupBox("对齐证据（掉帧区间 + 同窗口日志）")
        el = QVBoxLayout(ev_group)
        self._evidence_view = QPlainTextEdit()
        self._evidence_view.setReadOnly(True)
        self._evidence_view.setFont(QFont("Consolas", 9))
        self._evidence_view.setMaximumHeight(150)
        el.addWidget(self._evidence_view)
        rl.addWidget(ev_group)

        fix_group = QGroupBox("解决方案 / 一键修复")
        fl = QVBoxLayout(fix_group)
        self._oneclick_btn = QPushButton("⚡ 一键修复（执行推荐动作链）")
        self._oneclick_btn.setEnabled(False)
        self._oneclick_btn.clicked.connect(self._one_click)
        fl.addWidget(self._oneclick_btn)
        self._remedy_box = QVBoxLayout()
        self._remedy_box.setSpacing(6)
        fl.addLayout(self._remedy_box)
        rl.addWidget(fix_group)

        res_group = QGroupBox("执行结果")
        sl = QVBoxLayout(res_group)
        self._result_view = QPlainTextEdit()
        self._result_view.setReadOnly(True)
        self._result_view.setFont(QFont("Consolas", 9))
        self._result_view.setMaximumHeight(120)
        sl.addWidget(self._result_view)
        rl.addWidget(res_group)
        rl.addStretch()
        split.addWidget(right)
        split.setSizes([340, 700])
        layout.addWidget(split, 1)

        scroll.setWidget(content)
        outer.addWidget(scroll)

    def _clear_detail(self):
        self._title_label.setText("未选择问题")
        self._meta_label.setText("")
        self._cause_view.clear()
        self._evidence_view.clear()
        self._result_view.clear()
        self._clear_remedy_rows()
        self._update_fix_enabled()

    def _clear_remedy_rows(self):
        while self._remedy_box.count():
            item = self._remedy_box.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

    # ---------- 轮询对齐 ----------

    def _force_refresh(self):
        self._signature = None
        self._poll()

    def _poll(self):
        frames = []
        entries = []
        if self._frame_panel is not None and getattr(self._frame_panel, "_monitor", None):
            frames = self._frame_panel._monitor.snapshot()
        if self._logcat_panel is not None and getattr(self._logcat_panel, "_monitor", None):
            entries = self._logcat_panel._monitor.snapshot()
        if not frames and not entries:
            return
        incidents = align_incidents(frames, entries, window=self._window_spin.value())
        sig = tuple((round(i.wall_time, 3), i.kind, i.title) for i in incidents)
        if sig == self._signature:
            return
        self._signature = sig
        self._incidents = incidents
        self._rebuild_list()
        self._status_label.setText(
            f"对齐到 {len(incidents)} 个问题（掉帧 {sum(1 for i in incidents if i.frame)} / "
            f"日志 {sum(1 for i in incidents if i.kind == 'log')}）")

    def _rebuild_list(self):
        self._list.blockSignals(True)
        self._list.clear()
        for inc in self._incidents:
            color = T.DANGER if inc.severity == "critical" else T.WARNING
            short = inc.title if len(inc.title) <= 20 else inc.title[:19] + "…"
            item = QListWidgetItem(
                f"{inc.time_label} [{inc.kind_label}] {short}")
            item.setForeground(QColor(color))
            item.setData(Qt.ItemDataRole.UserRole, inc.id)
            item.setToolTip(inc.title)
            self._list.addItem(item)
        self._list.blockSignals(False)
        # 恢复选择
        row = -1
        if self._selected_key is not None:
            for r, inc in enumerate(self._incidents):
                if (round(inc.wall_time, 3), inc.kind) == self._selected_key:
                    row = r
                    break
        if row < 0 and self._incidents:
            row = len(self._incidents) - 1
        if row >= 0:
            self._list.setCurrentRow(row)
        else:
            self._clear_detail()

    def _current(self) -> Optional[Incident]:
        row = self._list.currentRow()
        if 0 <= row < len(self._incidents):
            return self._incidents[row]
        return None

    def _on_select(self, row: int):
        inc = self._current()
        if inc is None:
            self._clear_detail()
            return
        self._selected_key = (round(inc.wall_time, 3), inc.kind)
        sev = "严重" if inc.severity == "critical" else "警告"
        self._title_label.setText(f"{inc.time_label}  {inc.title}")
        self._meta_label.setText(
            f"类型：{inc.kind_label}    严重度：{sev}    包名：{inc.package or '未知'}")
        self._cause_view.setPlainText(inc.diagnosis or "（无细分根因，见对齐证据）")
        self._evidence_view.setPlainText(self._format_evidence(inc))
        self._result_view.clear()
        self._rebuild_remedy_rows(inc)
        self._update_fix_enabled()

    def _format_evidence(self, inc: Incident) -> str:
        lines = []
        if inc.frame is not None:
            s = inc.frame
            lines.append(
                f"[掉帧] {time.strftime('%H:%M:%S', time.localtime(s.wall_time))} "
                f"FPS {s.fps:.1f} 帧 {s.frames} 掉帧 {s.janky} ({s.janky_percent:.1f}%) "
                f"P95 {s.p95}ms  {s.note}")
        for i in inc.issues:
            lines.append(f"[{i.kind_label}] {i.timestamp} {i.tag} {i.summary}")
            for ln in i.lines[:6]:
                lines.append(f"    {ln}")
        for e in inc.evidence:
            lines.append(f"[日志] {e.timestamp} {e.level}/{e.tag} {e.message.splitlines()[0] if e.message else ''}")
        return "\n".join(lines) or "（无对齐证据）"

    def _rebuild_remedy_rows(self, inc: Incident):
        self._clear_remedy_rows()
        for r in inc.remedies:
            row = QWidget()
            hl = QHBoxLayout(row)
            hl.setContentsMargins(0, 0, 0, 0)
            hl.setSpacing(6)
            txt = QLabel(f"{r.label}（{r.risk}）：{r.description}")
            txt.setWordWrap(True)
            txt.setStyleSheet(f"color: {T.TEXT_SECONDARY}; background: transparent;")
            hl.addWidget(txt, 1)
            btn = QPushButton("执行")
            btn.setFixedWidth(60)
            btn.clicked.connect(lambda _=False, rem=r: self._run_single(rem))
            hl.addWidget(btn)
            self._remedy_box.addWidget(row)

    # ---------- 修复 ----------

    def _update_fix_enabled(self):
        busy = self._worker is not None and self._worker.isRunning()
        has = self._current() is not None and self._adb_device is not None
        self._oneclick_btn.setEnabled(has and not busy)

    def _confirm(self, plan: List[Remedy], title: str) -> bool:
        detail = "\n".join(
            f"· {r.label}［{r.risk}］\n    " + "\n    ".join(r.commands)
            for r in plan)
        msg = QMessageBox(self)
        msg.setWindowTitle(title)
        msg.setText(f"将对设备执行以下 {len(plan)} 项动作，是否继续？")
        msg.setDetailedText(detail)
        msg.setIcon(QMessageBox.Icon.Question)
        msg.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        msg.setDefaultButton(QMessageBox.StandardButton.No)
        return msg.exec() == QMessageBox.StandardButton.Yes

    def _run_single(self, remedy: Remedy):
        inc = self._current()
        if inc is None or self._adb_device is None:
            return
        if not self._confirm([remedy], f"执行：{remedy.label}"):
            return
        self._start_worker([remedy], inc.package)

    def _one_click(self):
        inc = self._current()
        if inc is None or self._adb_device is None:
            return
        plan = one_click_plan(inc)
        if not plan:
            QMessageBox.information(self, "提示", "该问题没有可执行的安全修复动作")
            return
        if not self._confirm(plan, "一键修复"):
            return
        self._start_worker(plan, inc.package)

    def _start_worker(self, plan: List[Remedy], package: str):
        self._result_view.setPlainText("执行中…\n" + "\n".join(
            f"[{r.label}] " + "; ".join(r.commands) for r in plan))
        self._worker = _FixWorker(self._adb_device, plan, package, self)
        self._worker.finished.connect(self._on_fix_done)
        self._worker.start()
        self._update_fix_enabled()

    def _on_fix_done(self, results: list):
        ok = sum(1 for r in results if r.get("ok"))
        lines = [f"完成：{ok}/{len(results)} 条命令成功"]
        for r in results:
            flag = "OK " if r.get("ok") else "FAIL"
            lines.append(f"[{flag}] ({r.get('remedy', '')}) {r.get('cmd', '')}")
            if r.get("out"):
                lines.append(f"       {r['out']}")
        self._result_view.setPlainText("\n".join(lines))
        self._status_label.setText(f"修复执行完成：{ok}/{len(results)} 成功")
        self._worker = None
        self._update_fix_enabled()