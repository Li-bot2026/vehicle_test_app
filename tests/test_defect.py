"""
缺陷证据链 / 一键提交缺陷平台 - 单元测试
"""

import time
import pytest

from core.analysis import defect
from core.analysis.defect import (
    EvidenceBundle, render_description, capture_evidence, submit_defect,
    submit_github, submit_jira, submit_zentao, submit_webhook,
)
from core.analysis.incident import Incident
from core.device.frame_monitor import FrameSample
from core.device.logcat import LogIssue
from config.settings import DefectConfig


BASE = 1700000000.0


def _inc():
    frame = FrameSample(seq=0, wall_time=BASE, interval=1.0, package="com.demo",
                        frames=60, janky=15, janky_percent=25.0, fps=60.0, p95=30,
                        dropped=True, severity="critical", note="掉帧率 25%",
                        causes={"slow_ui": 12}, diagnosis="UI 线程慢×12")
    issue = LogIssue(kind="crash", severity="critical", title="crash",
                     timestamp="11-14 22:13:20.000", tag="AndroidRuntime",
                     package="com.demo", summary="NPE", lines=["at com.demo.Main"])
    from core.analysis.incident import recommend_remedies
    inc = Incident(id=1, wall_time=BASE, kind="combined", severity="critical",
                   title="掉帧 25% · Java 崩溃", package="com.demo",
                   frame=frame, issues=[issue], causes={"slow_ui": 12},
                   diagnosis="UI 线程慢×12")
    inc.remedies = recommend_remedies(inc)
    return inc


class _FakeDevice:
    device_id = "fake-1"

    def screencap_bytes(self):
        return b"\x89PNG-fake-bytes"

    def shell(self, cmd, timeout=30.0):
        if "ro.product.model" in cmd:
            return True, "TestModel"
        if "ro.build.version.release" in cmd:
            return True, "13"
        if "ro.build.display.id" in cmd:
            return True, "TP1A.123"
        if "versionName" in cmd:
            return True, "versionName=2.3.4"
        return True, ""


class TestEvidence:
    def test_render_sections(self):
        desc = render_description(_inc(), {"model": "M"}, {"fps": 60.0}, True)
        for sec in ["问题概述", "环境信息", "现象与指标", "对齐证据", "根因分析", "建议修复", "附件"]:
            assert sec in desc
        assert "screenshot.png" in desc

    def test_capture_writes_files(self, tmp_path):
        b = capture_evidence(_FakeDevice(), _inc(), str(tmp_path))
        assert b.screenshot_path and b.logs_path and b.report_path
        from pathlib import Path
        assert Path(b.screenshot_path).read_bytes() == b"\x89PNG-fake-bytes"
        assert b.env["model"] == "TestModel"
        assert b.env["android"] == "13"
        assert b.env["app_version"].startswith("versionName")
        assert b.metrics["fps"] == 60.0
        assert "问题概述" in Path(b.report_path).read_text(encoding="utf-8")

    def test_capture_no_device(self, tmp_path):
        b = capture_evidence(None, _inc(), str(tmp_path))
        assert b.screenshot_path == ""
        assert b.report_path  # 报告仍生成


class TestGithub:
    def _cfg(self):
        return DefectConfig(platform="github", token="t", owner="o", project="r", branch="main")

    def test_submit_with_upload(self, monkeypatch, tmp_path):
        calls = {}

        def fake_put(url, headers, payload, timeout=30.0):
            calls["put"] = (url, payload)
            return 201, {}

        def fake_post(url, headers, payload, timeout=30.0):
            calls["post"] = (url, payload)
            return 201, {"html_url": "https://github.com/o/r/issues/7", "number": 7}

        monkeypatch.setattr(defect, "_put_json", fake_put)
        monkeypatch.setattr(defect, "_post_json", fake_post)
        b = capture_evidence(_FakeDevice(), _inc(), str(tmp_path))
        res = submit_github(b, self._cfg())
        assert res["ok"] and res["key"] == "7"
        assert "incident-evidence/" in calls["put"][0]
        assert calls["put"][1]["branch"] == "main"
        assert "raw.githubusercontent.com/o/r/main/" in calls["post"][1]["body"]
        assert calls["post"][0].endswith("/repos/o/r/issues")

    def test_upload_fail_still_creates(self, monkeypatch, tmp_path):
        monkeypatch.setattr(defect, "_put_json", lambda *a, **k: (403, {}))
        monkeypatch.setattr(defect, "_post_json",
                            lambda *a, **k: (201, {"html_url": "u", "number": 1}))
        b = capture_evidence(_FakeDevice(), _inc(), str(tmp_path))
        res = submit_github(b, self._cfg())
        assert res["ok"] and "截图上传失败" in res["message"]


class TestJira:
    def test_submit_and_attach(self, monkeypatch, tmp_path):
        calls = {}

        def fake_post(url, headers, payload, timeout=30.0):
            calls["issue"] = (url, payload)
            return 201, {"key": "IVI-42"}

        def fake_mp(url, headers, path, field_name="file", timeout=60.0):
            calls["attach"] = url
            return 200, {}

        monkeypatch.setattr(defect, "_post_json", fake_post)
        monkeypatch.setattr(defect, "_post_multipart", fake_mp)
        cfg = DefectConfig(platform="jira", base_url="https://jira.example.com",
                           token="t", username="u@x.com", project="IVI")
        b = capture_evidence(_FakeDevice(), _inc(), str(tmp_path))
        res = submit_jira(b, cfg)
        assert res["ok"] and res["key"] == "IVI-42"
        assert res["url"] == "https://jira.example.com/browse/IVI-42"
        assert calls["issue"][1]["fields"]["project"]["key"] == "IVI"
        assert calls["attach"].endswith("/issue/IVI-42/attachments")


class TestZentao:
    def test_submit(self, monkeypatch, tmp_path):
        monkeypatch.setattr(defect, "_post_json",
                            lambda *a, **k: (201, {"id": 99}))
        monkeypatch.setattr(defect, "_post_multipart", lambda *a, **k: (200, {}))
        cfg = DefectConfig(platform="zentao", base_url="https://zt.example.com",
                           token="t", project="3")
        b = capture_evidence(_FakeDevice(), _inc(), str(tmp_path))
        res = submit_zentao(b, cfg)
        assert res["ok"] and res["key"] == "99"
        assert res["url"].endswith("/bug-view-99.html")


class TestWebhook:
    def test_payload(self, monkeypatch, tmp_path):
        calls = {}

        def fake_post(url, headers, payload, timeout=30.0):
            calls["payload"] = payload
            return 200, {}

        monkeypatch.setattr(defect, "_post_json", fake_post)
        cfg = DefectConfig(platform="webhook", base_url="https://hook.example.com/bug")
        b = capture_evidence(_FakeDevice(), _inc(), str(tmp_path))
        res = submit_webhook(b, cfg)
        assert res["ok"]
        p = calls["payload"]
        assert p["title"] and p["screenshot_base64"] and p["logs"]
        assert p["severity"] == "critical"


class TestDispatch:
    def test_unknown_platform(self):
        res = submit_defect(EvidenceBundle(), DefectConfig(platform="nope"))
        assert not res["ok"]

    def test_missing_token(self):
        res = submit_defect(EvidenceBundle(), DefectConfig(platform="github", owner="o", project="r"))
        assert not res["ok"] and "令牌" in res["message"]

    def test_missing_repo(self):
        res = submit_defect(EvidenceBundle(), DefectConfig(platform="github", token="t"))
        assert not res["ok"] and "owner" in res["message"]

    def test_missing_webhook_url(self):
        res = submit_defect(EvidenceBundle(), DefectConfig(platform="webhook"))
        assert not res["ok"]