"""
通用提速机制 - 单元测试
覆盖：输入感知的控件树缓存（无输入才复用）、initial_nodes 首轮复用。
"""

import time
import pytest

import core.device.adb_device as adb_mod
from core.device.adb_device import ADBDevice
from core.device.ui_automation import parse_dump

XML = ('<?xml version="1.0" ?><hierarchy>'
       '<node text="电池" content-desc="" class="android.widget.TextView" '
       'resource-id="com.android.settings:id/battery" bounds="[0,0][100,100]" '
       'clickable="true" focused="false" scrollable="false" enabled="true"/>'
       '</hierarchy>')


class _Result:
    returncode = 0
    stdout = XML.encode("utf-8")
    stderr = b""


@pytest.fixture
def dev(monkeypatch):
    d = ADBDevice("adb_test", {})
    monkeypatch.setattr(d, "shell", lambda *a, **k: (True, ""))
    return d


@pytest.fixture
def count_dump(monkeypatch):
    calls = [0]

    def fake_run(*a, **k):
        calls[0] += 1
        return _Result()

    monkeypatch.setattr(adb_mod.subprocess, "run", fake_run)
    return calls


class TestInputAwareCache:
    def test_reuse_without_input(self, dev, count_dump):
        a = dev.dump_ui(use_cache=True)
        b = dev.dump_ui(use_cache=True)
        assert a and b
        assert count_dump[0] == 1          # 无输入 → 复用，仅一次 dump

    def test_invalidated_by_tap(self, dev, count_dump):
        dev.dump_ui(use_cache=True)
        dev.input_tap(10, 10)
        dev.dump_ui(use_cache=True)
        assert count_dump[0] == 2          # 点击后缓存失效 → 重新 dump

    def test_invalidated_by_swipe_and_key(self, dev, count_dump):
        dev.dump_ui(use_cache=True)
        dev.input_swipe(0, 0, 10, 10)
        dev.dump_ui(use_cache=True)
        dev.keyevent(4)
        dev.dump_ui(use_cache=True)
        assert count_dump[0] == 3

    def test_fresh_default_ignores_cache(self, dev, count_dump):
        dev.dump_ui(use_cache=True)
        dev.dump_ui()                       # 默认强制新树
        assert count_dump[0] == 2

    def test_ttl_expiry(self, dev, count_dump):
        dev.dump_ui(use_cache=True)
        ts, nodes = dev._ui_cache
        dev._ui_cache = (time.time() - 5.0, nodes)   # 过期
        dev.dump_ui(use_cache=True)
        assert count_dump[0] == 2


class TestInitialNodes:
    def test_first_round_reuses_tree(self, dev, count_dump, monkeypatch):
        taps = []
        monkeypatch.setattr(dev, "input_tap", lambda x, y: taps.append((x, y)) or True)
        nodes = parse_dump(XML)
        ok, msg = dev.find_and_tap("电池", timeout=2, initial_nodes=nodes)
        assert ok and taps == [(50, 50)]
        assert count_dump[0] == 0          # 首轮复用传入树，零 dump

    def test_without_initial_nodes_dumps(self, dev, count_dump, monkeypatch):
        monkeypatch.setattr(dev, "input_tap", lambda x, y: True)
        ok, _ = dev.find_and_tap("电池", timeout=2)
        assert ok
        assert count_dump[0] >= 1