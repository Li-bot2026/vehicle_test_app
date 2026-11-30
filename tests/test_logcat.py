"""
Logcat 抓取与错误分析 - 单元测试
"""

import pytest

from core.device.logcat import (
    LogEntry, LogIssue, LogcatMonitor, parse_line, parse_logcat,
    detect_issues, LEVEL_ORDER,
)
from core.ai.logcat_analyzer import analyze_logcat, format_report


CRASH_LOG = """11-30 10:00:00.100  1000  1000 I ActivityManager: Start proc com.demo.app
11-30 10:00:01.200  2000  2000 E AndroidRuntime: FATAL EXCEPTION: main
11-30 10:00:01.201  2000  2000 E AndroidRuntime: Process: com.demo.app, PID: 2000
11-30 10:00:01.202  2000  2000 E AndroidRuntime: java.lang.NullPointerException: Attempt to invoke virtual method on a null object reference
11-30 10:00:01.203  2000  2000 E AndroidRuntime: \tat com.demo.app.MainActivity.onCreate(MainActivity.java:42)
11-30 10:00:01.204  2000  2000 E AndroidRuntime: \tat android.app.Activity.performCreate(Activity.java:8000)
"""

ANR_LOG = """11-30 10:00:05.000  1000  1000 E ActivityManager: ANR in com.demo.nav
11-30 10:00:05.001  1000  1000 I ActivityManager: Reason: Input dispatching timed out
"""

NATIVE_LOG = """11-30 10:00:09.000  3000  3000 F DEBUG   : Fatal signal 11 (SIGSEGV), code 1, fault addr 0x0 in tid 3000
11-30 10:00:09.001  3000  3000 F DEBUG   : pid: 3000, tid: 3000, name: demo  >>> com.demo.native <<<
"""

OOM_LOG = "11-30 10:00:12.000  4000  4000 E AndroidRuntime: java.lang.OutOfMemoryError: Failed to allocate a 1048576 byte allocation\n"

DIED_LOG = "11-30 10:00:15.000  1000  1000 I ActivityManager: Process com.demo.app (pid 2000) has died\n"


class TestParsing:
    def test_parse_line(self):
        e = parse_line("11-30 10:00:01.200  2000  2000 E AndroidRuntime: FATAL EXCEPTION: main")
        assert e is not None
        assert e.level == "E"
        assert e.tag == "AndroidRuntime"
        assert e.pid == "2000"
        assert e.message == "FATAL EXCEPTION: main"
        assert e.timestamp == "11-30 10:00:01.200"

    def test_parse_line_non_header(self):
        assert parse_line("\tat com.demo.app.MainActivity.onCreate(MainActivity.java:42)") is None
        assert parse_line("--------- beginning of main") is None
        assert parse_line("") is None

    def test_parse_logcat_count(self):
        entries = parse_logcat(CRASH_LOG)
        assert len(entries) == 6
        assert [e.seq for e in entries] == list(range(6))

    def test_continuation_merged(self):
        text = ("11-30 10:00:01.200  2000  2000 E AndroidRuntime: java.lang.RuntimeException: boom\n"
                "Caused by: java.lang.IllegalStateException: bad state\n")
        entries = parse_logcat(text)
        assert len(entries) == 1
        assert "Caused by" in entries[0].message


class TestDetection:
    def test_crash(self):
        issues = detect_issues(parse_logcat(CRASH_LOG))
        assert len(issues) == 1
        issue = issues[0]
        assert issue.kind == "crash"
        assert issue.severity == "critical"
        assert issue.package == "com.demo.app"
        assert "NullPointerException" in issue.title
        assert len(issue.lines) == 5  # FATAL 行起的连续 AndroidRuntime 块
        assert "空指针" in issue.suggestion

    def test_anr(self):
        issues = detect_issues(parse_logcat(ANR_LOG))
        assert len(issues) == 1
        assert issues[0].kind == "anr"
        assert issues[0].package == "com.demo.nav"
        assert issues[0].severity == "critical"
        assert "输入事件" in issues[0].suggestion

    def test_native(self):
        issues = detect_issues(parse_logcat(NATIVE_LOG))
        assert len(issues) == 1
        assert issues[0].kind == "native"
        assert "SIGSEGV" in issues[0].title
        assert "非法内存访问" in issues[0].suggestion

    def test_oom(self):
        issues = detect_issues(parse_logcat(OOM_LOG))
        assert len(issues) == 1
        assert issues[0].kind == "oom"

    def test_process_died(self):
        issues = detect_issues(parse_logcat(DIED_LOG))
        assert len(issues) == 1
        assert issues[0].kind == "process_died"
        assert issues[0].package == "com.demo.app"

    def test_combined_sorted(self):
        text = CRASH_LOG + ANR_LOG + NATIVE_LOG + OOM_LOG + DIED_LOG
        issues = detect_issues(parse_logcat(text))
        kinds = [i.kind for i in issues]
        assert kinds == ["crash", "anr", "native", "oom", "process_died"]
        seqs = [i.start_seq for i in issues]
        assert seqs == sorted(seqs)

    def test_clean_log_no_issues(self):
        text = ("11-30 10:00:00.100  1000  1000 I ActivityManager: Start proc com.demo.app\n"
                "11-30 10:00:00.200  2000  2000 D DemoTag: hello world\n")
        assert detect_issues(parse_logcat(text)) == []


class TestMonitor:
    def test_load_and_stats(self):
        m = LogcatMonitor(buffer_size=5000)
        entries = parse_logcat(CRASH_LOG)
        m.load_entries(entries)
        stats = m.stats()
        assert stats["total"] == 6
        assert stats["buffered"] == 6
        assert stats["levels"]["E"] == 5
        assert stats["levels"]["I"] == 1

    def test_entries_after_incremental(self):
        m = LogcatMonitor()
        m.load_entries(parse_logcat(CRASH_LOG))
        new, latest = m.entries_after(-1)
        assert len(new) == 6
        assert latest == 5
        new2, latest2 = m.entries_after(latest)
        assert new2 == []
        assert latest2 == 5

    def test_clear_buffer(self):
        m = LogcatMonitor()
        m.load_entries(parse_logcat(CRASH_LOG))
        m.clear_buffer()
        assert m.stats()["total"] == 0
        assert m.snapshot() == []

    def test_start_without_device(self):
        m = LogcatMonitor()
        assert m.start() is False
        assert m.error

    def test_export_roundtrip(self, tmp_path):
        entries = parse_logcat(CRASH_LOG)
        out = tmp_path / "export.log"
        count = LogcatMonitor.export(entries, str(out))
        assert count == 6
        assert out.exists()
        reparsed = parse_logcat(out.read_text(encoding="utf-8"))
        assert len(reparsed) == 6


class TestAnalyzer:
    def test_rule_analysis(self):
        issues = detect_issues(parse_logcat(CRASH_LOG + ANR_LOG))
        result = analyze_logcat(None, issues, parse_logcat(CRASH_LOG + ANR_LOG))
        assert result["source"] == "rule"
        assert len(result["items"]) == 2
        assert result["overall"]
        assert result["items"][0]["suggestion"]

    def test_empty_issues(self):
        result = analyze_logcat(None, [], [])
        assert result["source"] == "rule"
        assert result["items"] == []
        assert "未检测到" in result["overall"]

    def test_format_report(self):
        entries = parse_logcat(CRASH_LOG)
        issues = detect_issues(entries)
        result = analyze_logcat(None, issues, entries)
        report = format_report(result, issues)
        assert "Logcat 错误分析报告" in report
        assert "内置规则引擎" in report
        assert issues[0].title in report
        assert "com.demo.app" in report


class TestLevelOrder:
    def test_order(self):
        assert LEVEL_ORDER["V"] < LEVEL_ORDER["D"] < LEVEL_ORDER["I"] \
            < LEVEL_ORDER["W"] < LEVEL_ORDER["E"] < LEVEL_ORDER["F"]