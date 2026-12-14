"""
Monkey 测试面板
==============
参考 Android 官方 Monkey / 字节 Fastbot / Maxim / PerfDog 的成熟界面：
- 顶部：目标应用 + 运行控制
- 双列：运行配置 | 事件权重
- 指标卡片行：总事件 / 成功率 / Crash / ANR / 速度 / 已用时
- 进度条 + 可过滤实时日志
- 事件流水边跑边写日志文件，结束后自动记入「测试报告」执行记录并可导出

整体置于 QScrollArea 中，避免窗口高度不足时控件被压缩裁切。
"""

from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QGridLayout, QGroupBox,
    QLabel, QSpinBox, QPushButton, QProgressBar, QPlainTextEdit,
    QSlider, QComboBox, QCheckBox, QFrame, QScrollArea, QMessageBox,
    QFileDialog,
)
from PyQt6.QtCore import Qt, QTimer, pyqtSignal, QThread
import time
from pathlib import Path
from typing import Optional, List

from loguru import logger

from core.testing.monkey import MonkeyTester, MonkeyConfig, ActionType
from core.testing.monkey_report import (
    STOP_REASON_TEXT, build_monkey_suite, default_log_path, log_footer,
    log_header, stats_from_dict, write_log,
)
from ui.styles.theme import Tokens as T


class MonkeyWorker(QThread):
    """Monkey 测试工作线程（实时把事件流水写入日志文件，不受面板过滤/缓冲影响）"""

    action_signal = pyqtSignal(str)
    stats_signal = pyqtSignal(dict)
    finished_signal = pyqtSignal(dict)
    log_ready = pyqtSignal(str)

    def __init__(self, config: MonkeyConfig, adb_device=None,
                 log_path: str = "", parent=None):
        super().__init__(parent)
        self.config = config
        self._adb_device = adb_device
        self._tester: Optional[MonkeyTester] = None
        self.log_path = log_path
        self.started_at = time.time()
        self._log = None
        self._seq = 0

    def run(self):
        self._tester = MonkeyTester(self.config)
        if self._adb_device:
            self._tester.set_adb_device(self._adb_device)

        self._open_log()
        self._tester.on_action = self._on_action
        self._tester.on_stats = lambda s: self.stats_signal.emit(self._to_dict(s))
        stats = self._tester.run()
        payload = self._to_dict(stats)
        payload["log_path"] = self._close_log(stats)
        self.finished_signal.emit(payload)

    # ---------- 日志文件 ----------

    def _open_log(self):
        if not self.log_path:
            return
        try:
            self._log = open(self.log_path, "w", encoding="utf-8", buffering=1)
            for line in log_header(self.config,
                                   getattr(self._adb_device, "device_id", "") or "",
                                   self.started_at):
                self._log.write(line + "\n")
            self.log_ready.emit(self.log_path)
        except Exception as e:
            logger.warning(f"Monkey 日志文件创建失败: {e}")
            self._log = None

    def _on_action(self, a):
        text = f"[{a.action_type.value}] {a.detail}" + ("" if a.success else "（失败）")
        if self._log:
            try:
                self._seq += 1
                self._log.write(f"{time.strftime('%H:%M:%S')} #{self._seq} {text}\n")
            except Exception as e:
                logger.debug(f"Monkey 日志写入中断: {e}")
                self._log = None
        self.action_signal.emit(text)

    def _close_log(self, stats) -> str:
        if self._log is None:
            return ""
        try:
            for line in log_footer(stats):
                self._log.write(line + "\n")
        except Exception as e:
            logger.debug(f"Monkey 日志收尾写入失败: {e}")
        finally:
            try:
                self._log.close()
            except Exception:
                pass
            self._log = None
        return self.log_path

    def stop(self):
        if self._tester:
            self._tester.stop()

    def pause(self):
        if self._tester:
            self._tester.pause()

    def resume(self):
        if self._tester:
            self._tester.resume()

    @staticmethod
    def _to_dict(s) -> dict:
        return {
            "total": s.total_actions, "success": s.successful_actions,
            "failed": s.failed_actions, "crashes": s.crashes, "anrs": s.anrs,
            "success_rate": s.success_rate, "duration": s.duration,
            "aps": s.actions_per_second, "event_counts": dict(s.event_counts),
            "crash_details": list(s.crash_details),
            "anr_details": list(s.anr_details),
            "stop_reason": s.stop_reason,
        }


class _PackageLoader(QThread):
    """后台加载设备已安装应用列表"""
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


class MonkeyPanel(QWidget):
    """Monkey 测试面板"""

    report_requested = pyqtSignal(int)   # 执行记录 id，主窗口切到测试报告页

    def __init__(self, db=None, parent=None):
        super().__init__(parent)
        self._worker: Optional[MonkeyWorker] = None
        self._loader: Optional[_PackageLoader] = None
        self._config = MonkeyConfig()
        self._adb_device = None
        self._db = db
        self._log_entries: List[tuple] = []
        self._last: Optional[dict] = None       # 最近一次运行的完整统计
        self._last_record_id: Optional[int] = None

        self._init_ui()

        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(500)
        self._poll_timer.timeout.connect(self._poll_stats)

        self._sync_db_state()

    # ---------- 数据库 ----------

    def set_db(self, db):
        """接入 TestDatabase，Monkey 结果才能进测试报告闭环"""
        self._db = db
        self._sync_db_state()

    def _sync_db_state(self):
        if not hasattr(self, "_chk_report"):
            return
        has_db = self._db is not None
        self._chk_report.setEnabled(has_db)
        if not has_db:
            self._chk_report.setChecked(False)
            self._chk_report.setToolTip("未接入测试数据库，无法记入执行报告")

    # ---------- 设备 ----------

    def set_adb_device(self, device):
        self._adb_device = device
        if device is not None:
            size = None
            try:
                size = device.get_screen_size()
            except Exception as e:
                logger.debug(f"获取屏幕尺寸失败: {e}")
            if size:
                w, h = size
                self._width_spin.setValue(w)
                self._height_spin.setValue(h)
                self._device_label.setText(f"{device.device_id} · {w}×{h}")
            else:
                self._device_label.setText(device.device_id)
            self._device_label.setStyleSheet(
                f"color: {T.SUCCESS}; font-weight: bold; background: transparent;")
            self._refresh_packages()
        else:
            self._device_label.setText("未连接")
            self._device_label.setStyleSheet(
                f"color: {T.TEXT_TERTIARY}; background: transparent;")

    def _refresh_packages(self):
        if not self._adb_device or (self._loader and self._loader.isRunning()):
            return
        self._loader = _PackageLoader(self._adb_device, self)
        self._loader.loaded.connect(self._on_packages_loaded)
        self._loader.start()

    def _on_packages_loaded(self, packages: list):
        current = self._app_combo.currentText()
        self._app_combo.blockSignals(True)
        self._app_combo.clear()
        self._app_combo.addItem("不限制（当前前台应用）", "")
        for pkg in packages:
            self._app_combo.addItem(pkg, pkg)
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

        # ---- 顶部控制栏 ----
        top = QHBoxLayout()
        top.setSpacing(8)
        app_label = QLabel("目标应用:")
        top.addWidget(app_label)
        self._app_combo = QComboBox()
        self._app_combo.setEditable(True)
        self._app_combo.setMinimumWidth(240)
        self._app_combo.addItem("不限制（当前前台应用）", "")
        top.addWidget(self._app_combo, 1)
        self._refresh_btn = QPushButton("刷新")
        self._refresh_btn.clicked.connect(self._refresh_packages)
        top.addWidget(self._refresh_btn)
        self._device_label = QLabel("未连接")
        self._device_label.setStyleSheet(f"color: {T.TEXT_TERTIARY};")
        top.addWidget(self._device_label)
        top.addSpacing(12)
        self._start_btn = QPushButton("开始测试")
        self._start_btn.setDefault(True)
        self._start_btn.clicked.connect(self._on_start)
        top.addWidget(self._start_btn)
        self._pause_btn = QPushButton("暂停")
        self._pause_btn.setEnabled(False)
        self._pause_btn.clicked.connect(self._on_pause)
        top.addWidget(self._pause_btn)
        self._stop_btn = QPushButton("停止")
        self._stop_btn.setEnabled(False)
        self._stop_btn.clicked.connect(self._on_stop)
        top.addWidget(self._stop_btn)
        layout.addLayout(top)

        # ---- 产出：日志文件与报告记录（单独一行，避免和运行控制挤在一起）----
        out_row = QHBoxLayout()
        out_row.setSpacing(10)
        self._chk_log = QCheckBox("事件流水写入日志文件")
        self._chk_log.setChecked(True)
        self._chk_log.setToolTip(
            "边跑边写，事件流水 + Crash/ANR 明细 + 配置与统计，\n"
            "长测（数小时）日志可达数十 MB，请按磁盘情况取舍")
        out_row.addWidget(self._chk_log)
        self._chk_report = QCheckBox("结束后记入测试报告")
        self._chk_report.setChecked(True)
        self._chk_report.setToolTip(
            "把本次运行拆成「成功率 / 无 Crash / 无 ANR」三个检查项写入执行记录，\n"
            "在「📄 测试报告」页可导出 HTML / PDF / Excel / JUnit XML")
        out_row.addWidget(self._chk_report)
        self._btn_save_log = QPushButton("导出日志…")
        self._btn_save_log.setEnabled(False)
        self._btn_save_log.clicked.connect(self._on_save_log)
        out_row.addWidget(self._btn_save_log)
        self._btn_view_report = QPushButton("查看报告")
        self._btn_view_report.setEnabled(False)
        self._btn_view_report.setToolTip("跳到测试报告页查看本次 Monkey 执行记录")
        self._btn_view_report.clicked.connect(self._on_view_report)
        out_row.addWidget(self._btn_view_report)
        out_row.addStretch()
        self._out_hint = QLabel("")
        self._out_hint.setStyleSheet(f"color: {T.TEXT_TERTIARY}; background: transparent;")
        out_row.addWidget(self._out_hint)
        layout.addLayout(out_row)

        # ---- 双列：配置 | 事件权重 ----
        columns = QHBoxLayout()
        columns.setSpacing(10)

        config_group = QGroupBox("运行配置")
        cfg = QGridLayout(config_group)
        cfg.setHorizontalSpacing(12)
        cfg.setVerticalSpacing(10)
        cfg.setColumnStretch(1, 1)

        self._duration_spin = QSpinBox()
        self._duration_spin.setRange(10, 86400)
        self._duration_spin.setValue(300)
        self._duration_spin.setSuffix(" 秒")
        self._duration_spin.setFixedWidth(180)
        self._add_cfg_row(cfg, 0, "测试时长:", self._duration_spin)

        self._events_spin = QSpinBox()
        self._events_spin.setRange(0, 10000000)
        self._events_spin.setValue(0)
        self._events_spin.setSpecialValueText("不限")
        self._events_spin.setSuffix(" 个")
        self._events_spin.setFixedWidth(180)
        self._events_spin.setToolTip("总事件数上限，达到后停止；不限 = 仅按时长停止；与时长上限先到先停")
        self._add_cfg_row(cfg, 1, "总事件数:", self._events_spin)

        self._throttle_spin = QSpinBox()
        self._throttle_spin.setRange(0, 5000)
        self._throttle_spin.setValue(200)
        self._throttle_spin.setSuffix(" ms")
        self._throttle_spin.setFixedWidth(180)
        self._add_cfg_row(cfg, 2, "事件间隔:", self._throttle_spin)

        self._seed_spin = QSpinBox()
        self._seed_spin.setRange(0, 999999)
        self._seed_spin.setValue(0)
        self._seed_spin.setSpecialValueText("随机")
        self._seed_spin.setFixedWidth(180)
        self._add_cfg_row(cfg, 3, "随机种子:", self._seed_spin)

        screen = QWidget()
        sh = QHBoxLayout(screen)
        sh.setContentsMargins(0, 0, 0, 0)
        sh.setSpacing(6)
        self._width_spin = QSpinBox()
        self._width_spin.setRange(100, 3840)
        self._width_spin.setValue(1920)
        self._width_spin.setFixedWidth(90)
        sh.addWidget(self._width_spin)
        sh.addWidget(QLabel("×"))
        self._height_spin = QSpinBox()
        self._height_spin.setRange(100, 2160)
        self._height_spin.setValue(1080)
        self._height_spin.setFixedWidth(90)
        sh.addWidget(self._height_spin)
        sh.addStretch()
        self._add_cfg_row(cfg, 4, "屏幕尺寸:", screen)

        self._crash_check = QCheckBox("检测到 Crash 立即停止")
        self._crash_check.setChecked(True)
        cfg.addWidget(self._crash_check, 5, 1)
        self._anr_check = QCheckBox("检测到 ANR 立即停止")
        self._anr_check.setChecked(True)
        cfg.addWidget(self._anr_check, 6, 1)
        columns.addWidget(config_group, 1)

        weight_group = QGroupBox("事件权重")
        wg = QVBoxLayout(weight_group)
        wg.setSpacing(10)
        self._weight_sliders = {}
        for key, text, default in [
            ("tap", "点击", 40), ("swipe", "滑动", 20),
            ("long_press", "长按", 10), ("input", "输入", 10),
            ("key", "系统键", 10), ("app_switch", "应用切换", 10),
        ]:
            row, slider = self._weight_row(text, default)
            self._weight_sliders[key] = slider
            wg.addLayout(row)
        wg.addStretch()
        columns.addWidget(weight_group, 1)
        layout.addLayout(columns)

        # ---- 指标卡片 ----
        cards = QHBoxLayout()
        cards.setSpacing(10)
        self._total_card, self._total_value = self._metric_card("总事件数")
        self._rate_card, self._rate_value = self._metric_card("成功率")
        self._rate_value.setText("0.0%")
        self._crash_card, self._crash_value = self._metric_card("Crash", danger=True)
        self._anr_card, self._anr_value = self._metric_card("ANR", danger=True)
        self._speed_card, self._speed_value = self._metric_card("事件/秒")
        self._time_card, self._time_value = self._metric_card("已用时")
        for card in (self._total_card, self._rate_card, self._crash_card,
                     self._anr_card, self._speed_card, self._time_card):
            cards.addWidget(card, 1)
        layout.addLayout(cards)

        # ---- 进度条 ----
        self._progress_bar = QProgressBar()
        self._progress_bar.setRange(0, 100)
        self._progress_bar.setValue(0)
        layout.addWidget(self._progress_bar)

        # ---- 日志 ----
        log_group = QGroupBox("实时日志")
        log_layout = QVBoxLayout(log_group)
        log_header = QHBoxLayout()
        self._filter_combo = QComboBox()
        self._filter_combo.addItems(["全部", "仅事件", "仅 Crash/ANR"])
        self._filter_combo.currentIndexChanged.connect(self._render_log)
        log_header.addWidget(QLabel("过滤:"))
        log_header.addWidget(self._filter_combo)
        log_header.addStretch()
        clear_btn = QPushButton("清空")
        clear_btn.clicked.connect(self._clear_log)
        log_header.addWidget(clear_btn)
        log_layout.addLayout(log_header)
        self._log_text = QPlainTextEdit()
        self._log_text.setReadOnly(True)
        self._log_text.setMinimumHeight(160)
        log_layout.addWidget(self._log_text)
        layout.addWidget(log_group)

        scroll.setWidget(content)
        outer.addWidget(scroll)

    def _add_cfg_row(self, grid: QGridLayout, row: int, text: str, field: QWidget):
        label = QLabel(text)
        label.setFixedWidth(70)
        label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        grid.addWidget(label, row, 0)
        grid.addWidget(field, row, 1,
                       Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)

    def _weight_row(self, text: str, default: int):
        row = QHBoxLayout()
        row.setSpacing(10)
        label = QLabel(text)
        label.setFixedWidth(70)
        label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        slider = QSlider(Qt.Orientation.Horizontal)
        slider.setRange(0, 100)
        slider.setValue(default)
        value = QLabel(f"{default}%")
        value.setFixedWidth(44)
        value.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        slider.valueChanged.connect(lambda v: value.setText(f"{v}%"))
        row.addWidget(label)
        row.addWidget(slider, 1)
        row.addWidget(value)
        return row, slider

    def _metric_card(self, caption: str, danger: bool = False):
        card = QFrame()
        card.setStyleSheet(
            f"QFrame {{ background: {T.SURFACE}; border: 1px solid {T.BORDER}; "
            f"border-radius: {T.RADIUS_MD}; }}")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(12, 10, 12, 10)
        lay.setSpacing(2)
        value = QLabel("0")
        color = T.DANGER if danger else T.PRIMARY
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

    # ---------- 配置 ----------

    def _get_config(self) -> MonkeyConfig:
        sliders = self._weight_sliders
        total = sum(s.value() for s in sliders.values()) or 1
        pkg = self._app_combo.currentData()
        if pkg is None or self._app_combo.currentIndex() == 0:
            pkg = "" if self._app_combo.currentIndex() == 0 else self._app_combo.currentText().strip()
        return MonkeyConfig(
            duration=float(self._duration_spin.value()),
            max_events=self._events_spin.value(),
            throttle_ms=self._throttle_spin.value(),
            seed=self._seed_spin.value(),
            screen_width=self._width_spin.value(),
            screen_height=self._height_spin.value(),
            package=pkg or "",
            stop_on_crash=self._crash_check.isChecked(),
            stop_on_anr=self._anr_check.isChecked(),
            tap_prob=sliders["tap"].value() / total,
            swipe_prob=sliders["swipe"].value() / total,
            long_press_prob=sliders["long_press"].value() / total,
            input_prob=sliders["input"].value() / total,
            key_prob=sliders["key"].value() / total,
            app_switch_prob=sliders["app_switch"].value() / total,
        )

    # ---------- 控制 ----------

    def _on_start(self):
        if self._worker and self._worker.isRunning():
            return
        self._config = self._get_config()
        log_path = ""
        if self._chk_log.isChecked():
            try:
                log_path = default_log_path(
                    getattr(self._adb_device, "device_id", "") or "")
            except Exception as e:
                logger.warning(f"Monkey 日志目录准备失败: {e}")
                self._append_log("info", f"日志目录准备失败：{e}")
        self._worker = MonkeyWorker(self._config, adb_device=self._adb_device,
                                   log_path=log_path)
        self._worker.action_signal.connect(self._on_action)
        self._worker.stats_signal.connect(self._on_stats)
        self._worker.finished_signal.connect(self._on_finished)
        self._worker.log_ready.connect(self._on_log_ready)

        self._start_btn.setEnabled(False)
        self._stop_btn.setEnabled(True)
        self._pause_btn.setEnabled(True)
        self._pause_btn.setText("暂停")
        self._app_combo.setEnabled(False)
        self._refresh_btn.setEnabled(False)
        self._chk_log.setEnabled(False)
        self._chk_report.setEnabled(False)
        self._clear_log()
        self._last = None
        self._last_record_id = None
        self._btn_save_log.setEnabled(False)
        self._btn_view_report.setEnabled(False)
        self._out_hint.setText("日志：准备中…" if log_path else "本次不写日志文件")
        self._progress_bar.setRange(0, 100)
        self._progress_bar.setValue(0)
        self._poll_timer.start()

        self._append_log("info", "开始 Monkey 测试...")
        if self._adb_device:
            self._append_log("info", f"目标设备: {self._adb_device.device_id}")
        else:
            self._append_log("info", "未连接 ADB 设备，本地模拟模式")
        if self._config.package:
            self._append_log("info", f"目标应用: {self._config.package}")
        if self._config.max_events > 0:
            self._append_log("info", f"事件数上限: {self._config.max_events}（与时长先到先停）")
        self._worker.start()

    def _on_stop(self):
        if self._worker:
            self._worker.stop()
            self._append_log("info", "正在停止...")

    def _on_pause(self):
        if self._worker and self._worker._tester:
            if self._pause_btn.text() == "暂停":
                self._worker.pause()
                self._pause_btn.setText("继续")
                self._append_log("info", "已暂停")
            else:
                self._worker.resume()
                self._pause_btn.setText("暂停")
                self._append_log("info", "已继续")

    # ---------- 回调 ----------

    def _on_action(self, msg: str):
        kind = "crash" if ("[CRASH]" in msg or "[ANR]" in msg) else "action"
        self._append_log(kind, msg)

    def _on_stats(self, stats: dict):
        self._total_value.setText(str(stats["total"]))
        self._rate_value.setText(f"{stats['success_rate']:.1f}%")
        self._crash_value.setText(str(stats["crashes"]))
        self._anr_value.setText(str(stats["anrs"]))
        self._speed_value.setText(f"{stats['aps']:.1f}")
        self._time_value.setText(f"{stats['duration']:.0f}s")

    def _poll_stats(self):
        if not self._worker or not self._worker._tester:
            return
        stats = self._worker._tester.stats
        elapsed = stats.duration
        self._time_value.setText(f"{elapsed:.0f}s")
        pct = elapsed / self._config.duration if self._config.duration > 0 else 0.0
        count_text = f"{stats.total_actions} 次事件"
        if self._config.max_events > 0:
            pct = max(pct, stats.total_actions / self._config.max_events)
            count_text = f"{stats.total_actions}/{self._config.max_events} 次事件"
        pct = min(1.0, pct)
        self._progress_bar.setValue(int(pct * 100))
        self._progress_bar.setFormat(f"{count_text} | {int(pct * 100)}%")

    def _on_finished(self, stats: dict):
        self._poll_timer.stop()
        self._start_btn.setEnabled(True)
        self._stop_btn.setEnabled(False)
        self._pause_btn.setEnabled(False)
        self._pause_btn.setText("暂停")
        self._app_combo.setEnabled(True)
        self._refresh_btn.setEnabled(True)
        self._chk_log.setEnabled(True)
        self._sync_db_state()
        self._on_stats(stats)
        self._progress_bar.setValue(self._progress_bar.maximum())
        count_text = f"{stats['total']} 次事件"
        if self._config.max_events > 0:
            count_text = f"{stats['total']}/{self._config.max_events} 次事件"
        self._progress_bar.setFormat(f"{count_text} | 100%")

        self._last = stats
        log_path = stats.get("log_path") or ""
        reason = STOP_REASON_TEXT.get(stats.get("stop_reason", ""),
                                      stats.get("stop_reason") or "未知")
        if log_path:
            self._out_hint.setText(f"日志：{log_path}")
        else:
            self._out_hint.setText("本次未写日志文件（可勾选后用「导出日志…」保存面板流水）")
        self._append_log("info", f"测试完成（{reason}）")

        record_id = None
        if self._chk_report.isEnabled() and self._chk_report.isChecked():
            record_id = self._persist_report(stats)
        self._last_record_id = record_id
        self._btn_save_log.setEnabled(bool(log_path) or bool(self._log_entries))
        self._btn_view_report.setEnabled(record_id is not None)

        lines = [
            "Monkey 测试已完成",
            "",
            f"总事件数: {stats['total']}",
            f"成功率: {stats['success_rate']:.1f}%",
            f"Crash: {stats['crashes']}  ANR: {stats['anrs']}",
            f"用时: {stats['duration']:.1f} 秒（{reason}）",
        ]
        if log_path:
            lines.append(f"日志文件: {log_path}")
        if record_id:
            lines.append(f"测试报告: 执行记录 #{record_id}")

        findings = [f"[CRASH] {line[:120]}" for line in (stats.get("crash_details") or [])[:3]]
        findings += [f"[ANR] {line[:120]}" for line in (stats.get("anr_details") or [])[:3]]
        box = QMessageBox(self)
        box.setWindowTitle("Monkey 测试完成")
        box.setIcon(QMessageBox.Icon.Warning if findings
                    else QMessageBox.Icon.Information)
        box.setText("\n".join(lines))
        if findings:
            box.setInformativeText("\n".join(findings))
        box.setStandardButtons(QMessageBox.StandardButton.NoButton)
        box.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        box.addButton("关闭", QMessageBox.ButtonRole.RejectRole)
        if record_id:
            # 非模态：长测跑完先看到结果，不强制先关掉弹窗
            goto = box.addButton("前往测试报告", QMessageBox.ButtonRole.AcceptRole)
            box.setDefaultButton(goto)
            box.accepted.connect(self._on_view_report)
        box.open()

    def _on_log_ready(self, path: str):
        self._out_hint.setText(f"日志：{path}")
        self._append_log("info", f"日志文件: {path}")

    def _persist_report(self, stats: dict) -> Optional[int]:
        """把本次 Monkey 运行写成执行记录，交给测试报告页统一导出"""
        if self._db is None:
            return None
        try:
            suite = build_monkey_suite(
                stats_from_dict(stats), self._config,
                log_path=stats.get("log_path") or "",
                device_id=getattr(self._adb_device, "device_id", "") or "",
                started_at=self._worker.started_at if self._worker else 0.0,
            )
            record_id = self._db.save_execution(
                suite,
                environment=getattr(self._adb_device, "device_id", "") or "本地模拟",
                operator="Monkey",
            )
            if not record_id:
                self._append_log("info", "执行记录写入失败（数据库未返回记录号）")
                return None
            self._append_log("info", f"已写入测试报告：执行记录 #{record_id}")
            return int(record_id)
        except Exception as e:
            logger.warning(f"Monkey 执行记录写入失败: {e}")
            self._append_log("info", f"执行记录写入失败：{e}")
            return None

    def _on_view_report(self):
        if self._last_record_id:
            self.report_requested.emit(self._last_record_id)

    def _on_save_log(self):
        """导出完整日志文件；没开文件日志时退回面板流水（仅保留最近 2000 条）"""
        src = (self._last or {}).get("log_path") or ""
        suggested = Path(src).name if src else "monkey_log.txt"
        path, _ = QFileDialog.getSaveFileName(
            self, "导出 Monkey 日志", suggested, "日志 (*.log *.txt);;所有文件 (*)")
        if not path:
            return
        try:
            if src and Path(src).exists():
                lines = Path(src).read_text(encoding="utf-8", errors="replace").splitlines()
            else:
                self._append_log("info",
                                 "提示：本次未写文件日志，导出的是面板缓冲（最近 2000 条）")
                lines = [t for _, t in self._log_entries]
            out = write_log(path, lines)
            self._append_log("info", f"日志已导出: {out}")
            QMessageBox.information(self, "导出成功", f"Monkey 日志已保存到：\n{out}")
        except Exception as e:
            logger.warning(f"Monkey 日志导出失败: {e}")
            QMessageBox.warning(self, "导出失败", str(e))

    # ---------- 日志 ----------

    def _append_log(self, kind: str, text: str):
        self._log_entries.append((kind, text))
        if len(self._log_entries) > 2000:
            self._log_entries = self._log_entries[-2000:]
        if self._kind_visible(kind):
            self._log_text.appendPlainText(text)

    def _kind_visible(self, kind: str) -> bool:
        idx = self._filter_combo.currentIndex()
        if idx == 1:
            return kind == "action"
        if idx == 2:
            return kind == "crash"
        return True

    def _render_log(self):
        self._log_text.clear()
        for kind, text in self._log_entries:
            if self._kind_visible(kind):
                self._log_text.appendPlainText(text)

    def _clear_log(self):
        self._log_entries.clear()
        self._log_text.clear()