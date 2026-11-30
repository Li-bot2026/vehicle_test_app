"""
Logcat 日志抓取与错误分析
==========================
通过 `adb logcat -v threadtime` 实时抓取车机系统日志，解析为结构化条目，
检测崩溃 / ANR / Native 崩溃 / 内存溢出等问题，并给出离线规则解释。

设计要点：
- 抓取引擎 LogcatMonitor 不依赖 Qt，使用后台线程 + 环形缓冲，UI 通过轮询读取。
- 解析兼容 threadtime 格式，堆栈等续行自动并入上一条日志。
- 错误检测 detect_issues 纯函数，便于单元测试与离线导入分析。
"""

import re
import subprocess
import sys
import threading
from collections import deque
from dataclasses import dataclass, field
from typing import List, Optional, Dict, Tuple

from loguru import logger

if sys.platform == "win32":
    _CREATE_NO_WINDOW = subprocess.CREATE_NO_WINDOW
else:
    _CREATE_NO_WINDOW = 0


# 日志级别排序（用于过滤）
LEVEL_ORDER = {"V": 0, "D": 1, "I": 2, "W": 3, "E": 4, "F": 5}
LEVEL_NAMES = {"V": "Verbose", "D": "Debug", "I": "Info",
               "W": "Warn", "E": "Error", "F": "Fatal"}

# threadtime 行：日期 时间 PID TID 级别 TAG: 消息
_HEADER_RE = re.compile(
    r"^(\d{2}-\d{2})\s+(\d{2}:\d{2}:\d{2}\.\d{3})\s+(\d+)\s+(\d+)\s+"
    r"([VDIWEF])\s+(.+?)\s*:\s?(.*)$"
)
_SEPARATOR_RE = re.compile(r"^-+\s+beginning of", re.IGNORECASE)


@dataclass
class LogEntry:
    """一条结构化日志"""
    seq: int = 0
    date: str = ""
    time: str = ""
    pid: str = ""
    tid: str = ""
    level: str = "I"
    tag: str = ""
    message: str = ""
    raw: str = ""

    @property
    def timestamp(self) -> str:
        return f"{self.date} {self.time}".strip()


def parse_line(raw: str) -> Optional[LogEntry]:
    """解析单行 threadtime 日志；非标准行（续行/分隔符）返回 None"""
    line = raw.rstrip("\n")
    if not line.strip() or _SEPARATOR_RE.match(line):
        return None
    m = _HEADER_RE.match(line)
    if not m:
        return None
    date, time_, pid, tid, level, tag, message = m.groups()
    return LogEntry(date=date, time=time_, pid=pid, tid=tid,
                    level=level, tag=tag.strip(), message=message, raw=line)


def parse_logcat(text: str) -> List[LogEntry]:
    """
    解析整段 logcat 文本（用于文件导入）。
    续行（如崩溃堆栈中无行首的片段）并入上一条日志的 message/raw。
    """
    entries: List[LogEntry] = []
    seq = 0
    for raw in text.splitlines():
        entry = parse_line(raw)
        if entry is not None:
            entry.seq = seq
            seq += 1
            entries.append(entry)
        elif entries and raw.strip():
            entries[-1].message += "\n" + raw.rstrip()
            entries[-1].raw += "\n" + raw.rstrip()
    return entries


# ============================================================
# 错误检测
# ============================================================

@dataclass
class LogIssue:
    """检测到的一个问题"""
    kind: str = "error"            # crash/anr/native/oom/force_finish/process_died/low_memory/error
    severity: str = "warning"      # critical / warning
    title: str = ""
    timestamp: str = ""
    tag: str = ""
    package: str = ""
    summary: str = ""              # 异常类 + 消息 / 关键摘要
    lines: List[str] = field(default_factory=list)
    suggestion: str = ""           # 规则解释（离线）
    start_seq: int = 0

    @property
    def severity_label(self) -> str:
        return "严重" if self.severity == "critical" else "警告"

    @property
    def kind_label(self) -> str:
        return {
            "crash": "Java 崩溃", "anr": "ANR", "native": "Native 崩溃",
            "oom": "内存溢出", "force_finish": "强制结束",
            "process_died": "进程死亡", "low_memory": "低内存", "error": "错误",
        }.get(self.kind, self.kind)


_PROCESS_RE = re.compile(r"Process:\s*([A-Za-z0-9_.]+)")
_ANR_PKG_RE = re.compile(r"ANR in\s+([A-Za-z0-9_.]+)")
_EXC_RE = re.compile(r"^\s*((?:[A-Za-z0-9_$]+\.)*[A-Za-z0-9_$]+"
                     r"(?:Exception|Error|Throwable))(?::\s*(.*))?$")
_DIED_RE = re.compile(r"Process\s+([A-Za-z0-9_.]+)\s+\(pid\s+\d+\)\s+has died")
_SIGNAL_RE = re.compile(r"Fatal signal\s+\d+\s+\((SIG[A-Z]+)\)")


def _collect_block(entries: List[LogEntry], start: int, tag: str) -> Tuple[List[LogEntry], int]:
    """从 start 起收集同 tag 的连续条目，返回 (块, 结束下标)"""
    block = []
    i = start
    while i < len(entries) and entries[i].tag.strip() == tag:
        block.append(entries[i])
        i += 1
    return block, i


def detect_issues(entries: List[LogEntry]) -> List[LogIssue]:
    """扫描日志条目，检测崩溃/ANR/Native/OOM 等问题（按出现顺序）"""
    issues: List[LogIssue] = []
    consumed = set()
    n = len(entries)

    # 1) Java 崩溃（AndroidRuntime FATAL EXCEPTION）与 Native 崩溃（DEBUG Fatal signal）
    i = 0
    while i < n:
        e = entries[i]
        tag = e.tag.strip()
        if tag == "AndroidRuntime" and "FATAL EXCEPTION" in e.message:
            block, end = _collect_block(entries, i, "AndroidRuntime")
            issue = _build_crash_issue(block)
            issues.append(issue)
            consumed.update(range(i, end))
            i = end
            continue
        if tag == "DEBUG" and ("Fatal signal" in e.message or "signal " in e.message):
            block, end = _collect_block(entries, i, "DEBUG")
            issues.append(_build_native_issue(block))
            consumed.update(range(i, end))
            i = end
            continue
        i += 1

    # 2) 其余模式（跳过已被崩溃块占用的条目）
    for idx, e in enumerate(entries):
        if idx in consumed:
            continue
        msg = e.message
        tag = e.tag.strip()

        if "ANR in" in msg or "Input dispatching timed out" in msg \
                or "executing service" in msg or "Broadcast of Intent" in msg \
                or "ContentProvider not responding" in msg:
            issue, end = _build_anr_issue(e, entries, idx)
            issues.append(issue)
            consumed.update(range(idx, end))
            continue
        if "OutOfMemoryError" in msg:
            issues.append(LogIssue(
                kind="oom", severity="critical", title="内存溢出 (OutOfMemoryError)",
                timestamp=e.timestamp, tag=tag, package=_guess_package(msg),
                summary=_first_line(msg), lines=[e.raw], start_seq=e.seq,
                suggestion=_explain("oom", msg)))
            continue
        if "Force finishing activity" in msg:
            issues.append(LogIssue(
                kind="force_finish", severity="warning", title="Activity 被强制结束",
                timestamp=e.timestamp, tag=tag, package=_guess_package(msg),
                summary=_first_line(msg), lines=[e.raw], start_seq=e.seq,
                suggestion=_explain("force_finish", msg)))
            continue
        m = _DIED_RE.search(msg)
        if m:
            issues.append(LogIssue(
                kind="process_died", severity="warning", title=f"进程死亡: {m.group(1)}",
                timestamp=e.timestamp, tag=tag, package=m.group(1),
                summary=_first_line(msg), lines=[e.raw], start_seq=e.seq,
                suggestion=_explain("process_died", msg)))
            continue
        if "lowmemorykiller" in tag.lower() or "Low on memory" in msg:
            issues.append(LogIssue(
                kind="low_memory", severity="warning", title="系统低内存",
                timestamp=e.timestamp, tag=tag, package="",
                summary=_first_line(msg), lines=[e.raw], start_seq=e.seq,
                suggestion=_explain("low_memory", msg)))
            continue

    issues.sort(key=lambda x: x.start_seq)
    return issues


def _first_line(msg: str) -> str:
    return (msg.strip().splitlines() or [""])[0][:200]


def _guess_package(msg: str) -> str:
    m = _PROCESS_RE.search(msg) or _ANR_PKG_RE.search(msg)
    return m.group(1) if m else ""


def _build_crash_issue(block: List[LogEntry]) -> LogIssue:
    lines = [e.raw for e in block]
    text = "\n".join(e.message for e in block)
    pkg = _guess_package(text)
    exc_class, exc_msg = "", ""
    for e in block:
        m = _EXC_RE.match(e.message)
        if m:
            exc_class, exc_msg = m.group(1), (m.group(2) or "")
            break
    summary = f"{exc_class}: {exc_msg}".strip(": ") if exc_class else _first_line(block[0].message)
    title = f"Java 崩溃: {exc_class.split('.')[-1]}" if exc_class else "Java 崩溃 (FATAL EXCEPTION)"
    return LogIssue(
        kind="crash", severity="critical", title=title,
        timestamp=block[0].timestamp, tag="AndroidRuntime", package=pkg,
        summary=summary, lines=lines, start_seq=block[0].seq,
        suggestion=_explain("crash", text, exc_class))


def _build_native_issue(block: List[LogEntry]) -> LogIssue:
    lines = [e.raw for e in block]
    text = "\n".join(e.message for e in block)
    m = _SIGNAL_RE.search(text)
    signal = m.group(1) if m else "SIG"
    return LogIssue(
        kind="native", severity="critical", title=f"Native 崩溃 ({signal})",
        timestamp=block[0].timestamp, tag="DEBUG", package=_guess_package(text),
        summary=_first_line(block[0].message), lines=lines, start_seq=block[0].seq,
        suggestion=_explain("native", text, signal))


def _build_anr_issue(e: LogEntry, entries: List[LogEntry], idx: int) -> Tuple[LogIssue, int]:
    lines = [e.raw]
    end = idx + 1
    # 附带随后几条 ActivityManager 说明（Reason/CPU 等），并标记为已消费避免重复检测
    for j in range(idx + 1, min(idx + 6, len(entries))):
        nxt = entries[j]
        if nxt.tag.strip() in ("ActivityManager", "AnrManager") and nxt.level in ("E", "W", "I"):
            lines.append(nxt.raw)
            end = j + 1
        else:
            break
    text = "\n".join(lines)
    pkg = _guess_package(e.message)
    issue = LogIssue(
        kind="anr", severity="critical", title=f"ANR: {pkg or '应用无响应'}",
        timestamp=e.timestamp, tag=e.tag.strip(), package=pkg,
        summary=_first_line(e.message), lines=lines, start_seq=e.seq,
        suggestion=_explain("anr", text))
    return issue, end


def _explain(kind: str, text: str, hint: str = "") -> str:
    """离线规则解释：按问题类型与异常类给出原因与排查建议（中文）"""
    low = (text or "").lower()
    if kind == "crash":
        cls = (hint or "").split(".")[-1]
        specific = {
            "NullPointerException": "空指针引用：对象未初始化或已被释放即被访问。检查生命周期与判空。",
            "IllegalStateException": "非法状态：在错误的生命周期/线程状态下调用 API。核对调用时机。",
            "IllegalArgumentException": "非法参数：传入参数不满足方法约束。校验入参取值。",
            "IndexOutOfBoundsException": "数组/列表越界：访问了不存在的下标。检查边界与并发修改。",
            "ClassCastException": "类型转换错误：强制转换了不兼容的类型。确认实际类型。",
            "SecurityException": "权限不足：缺少所需权限或跨进程访问被拒。检查权限声明。",
            "RuntimeException": "运行时异常：查看堆栈首行定位具体抛出点。",
        }
        base = specific.get(cls, "应用发生未捕获异常导致进程崩溃。")
        return (f"{base}\n"
                "排查：1) 查看堆栈中首个应用自身包名的帧定位代码；"
                "2) 复现操作路径；3) 检查最近改动与资源/生命周期管理。")
    if kind == "anr":
        reason = "主线程被阻塞超过阈值（输入事件 5s / 广播 10s / 服务 20s）。"
        if "input dispatching" in low:
            reason = "输入事件分发超时：主线程 5 秒内未处理输入事件。"
        elif "executing service" in low:
            reason = "服务执行超时：前台服务 20 秒 / 后台服务 200 秒未完成。"
        elif "broadcast" in low:
            reason = "广播处理超时：onReceive 执行超过 10 秒。"
        return (f"{reason}\n"
                "排查：1) 查看 traces.txt / data/anr 中主线程堆栈；"
                "2) 将耗时操作（IO/网络/锁等待）移出主线程；3) 检查死锁与过度绘制。")
    if kind == "native":
        sig = (hint or "").upper()
        meaning = {
            "SIGSEGV": "非法内存访问（空指针/野指针/越界）。",
            "SIGABRT": "主动 abort（断言失败 / libc 检测到错误）。",
            "SIGBUS": "总线错误（内存对齐 / 映射失效）。",
            "SIGFPE": "算术异常（除零等）。",
        }.get(sig, "Native 层致命信号。")
        return (f"{meaning}\n"
                "排查：1) 用 addr2line/ndk-stack 解析 backtrace 定位 so 与行号；"
                "2) 检查 JNI 局部/全局引用与多线程访问；3) 核对 tombstone。")
    if kind == "oom":
        return ("Java 堆内存溢出：分配对象时超出进程堆上限。\n"
                "排查：1) 检查 Bitmap/大对象与缓存是否及时释放；"
                "2) 用 MAT/Profiler 分析泄漏；3) 避免在主线程一次性加载超大资源。")
    if kind == "force_finish":
        return ("Activity 被系统强制结束：通常因启动超时、崩溃或任务栈异常。\n"
                "排查：结合相邻崩溃/ANR 日志定位根因，检查启动流程耗时。")
    if kind == "process_died":
        return ("应用进程被结束：可能因崩溃、ANR 后被杀、或系统内存回收。\n"
                "排查：查看该进程此前的崩溃/ANR 与 lowmemorykiller 记录。")
    if kind == "low_memory":
        return ("系统内存紧张，lowmemorykiller 正在回收进程。\n"
                "排查：检查常驻进程内存占用，优化缓存与后台进程数量。")
    return "检测到错误级别日志，请结合上下文与堆栈进一步定位。"


# ============================================================
# 抓取引擎
# ============================================================

class LogcatMonitor:
    """adb logcat 实时抓取引擎（线程 + 环形缓冲，UI 轮询读取）"""

    def __init__(self, adb_device=None, buffer_size: int = 20000):
        self._device = adb_device
        self._buffer_size = max(1000, int(buffer_size))
        self._entries: deque = deque(maxlen=self._buffer_size)
        self._lock = threading.Lock()
        self._seq = 0
        self._running = False
        self._proc: Optional[subprocess.Popen] = None
        self._thread: Optional[threading.Thread] = None
        self._level_counts: Dict[str, int] = {l: 0 for l in LEVEL_ORDER}
        self._total = 0
        self._last: Optional[LogEntry] = None
        self.error = ""

    def set_device(self, device):
        self._device = device

    @property
    def running(self) -> bool:
        return self._running

    @property
    def buffer_size(self) -> int:
        return self._buffer_size

    def start(self, clear_first: bool = False, from_now: bool = False) -> bool:
        """启动抓取。clear_first 先清空设备缓冲；from_now 仅抓取启动后的新日志"""
        if self._running:
            return True
        if self._device is None:
            self.error = "未连接 ADB 设备"
            return False
        if clear_first:
            self.clear_device()
        cmd = self._device._build_cmd("logcat", "-v", "threadtime")
        if from_now:
            cmd += ["-T", "1"]
        try:
            self._proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, encoding="utf-8", errors="replace", bufsize=1,
                creationflags=_CREATE_NO_WINDOW,
            )
        except Exception as e:
            self.error = f"启动 logcat 失败: {e}"
            logger.error(self.error)
            return False
        self.error = ""
        self._running = True
        self._thread = threading.Thread(target=self._loop, daemon=True,
                                        name="LogcatMonitor")
        self._thread.start()
        return True

    def _loop(self):
        proc = self._proc
        try:
            for raw in proc.stdout:
                if not self._running:
                    break
                self._ingest(raw)
        except Exception as e:
            if self._running:
                self.error = f"logcat 读取异常: {e}"
                logger.debug(self.error)
        finally:
            self._running = False

    def _ingest(self, raw: str):
        entry = parse_line(raw)
        with self._lock:
            if entry is not None:
                entry.seq = self._seq
                self._seq += 1
                self._entries.append(entry)
                self._last = entry
                self._total += 1
                self._level_counts[entry.level] = self._level_counts.get(entry.level, 0) + 1
            elif self._last is not None and raw.strip():
                self._last.message += "\n" + raw.rstrip()
                self._last.raw += "\n" + raw.rstrip()

    def stop(self):
        self._running = False
        proc = self._proc
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=3.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3.0)
        self._proc = None

    def clear_device(self) -> bool:
        """清空设备端 logcat 缓冲（adb logcat -c）"""
        if self._device is None:
            return False
        try:
            ok, _ = self._device.shell("logcat -c", timeout=10.0)
            return ok
        except Exception as e:
            logger.debug(f"清空设备日志失败: {e}")
            return False

    def clear_buffer(self):
        with self._lock:
            self._entries.clear()
            self._last = None
            self._level_counts = {l: 0 for l in LEVEL_ORDER}
            self._total = 0

    def load_entries(self, entries: List[LogEntry]):
        """导入离线解析的日志（替换当前缓冲）"""
        with self._lock:
            self._entries.clear()
            self._level_counts = {l: 0 for l in LEVEL_ORDER}
            self._total = 0
            self._last = None
            for e in entries:
                e.seq = self._seq
                self._seq += 1
                self._entries.append(e)
                self._total += 1
                self._level_counts[e.level] = self._level_counts.get(e.level, 0) + 1
            if self._entries:
                self._last = self._entries[-1]

    def entries_after(self, seq: int) -> Tuple[List[LogEntry], int]:
        """返回 seq 之后的新条目及当前最大 seq（UI 增量轮询用）"""
        with self._lock:
            new = [e for e in self._entries if e.seq > seq]
            latest = self._seq - 1
            return new, latest

    def snapshot(self) -> List[LogEntry]:
        with self._lock:
            return list(self._entries)

    def stats(self) -> dict:
        with self._lock:
            return {
                "total": self._total,
                "running": self._running,
                "levels": dict(self._level_counts),
                "buffered": len(self._entries),
            }

    @staticmethod
    def export(entries: List[LogEntry], path: str) -> int:
        """导出日志原始行到文件，返回写入行数"""
        with open(path, "w", encoding="utf-8") as f:
            for e in entries:
                f.write(e.raw + "\n")
        return len(entries)