"""最小 CDP 驱动单测——不起浏览器，只测参数/工具函数与结果语义。"""
from __future__ import annotations

import json

import pytest

from briefnexus.antiblock import cdp


def test_base_args_never_enable_automation():
    """核心承诺：启动参数里不能出现自动化声明，否则站点一眼识破。"""
    joined = " ".join(cdp.BASE_ARGS)
    assert "--enable-automation" not in joined
    assert "remote-debugging-pipe" not in joined


def test_find_chrome_explicit_missing_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        cdp.find_chrome(tmp_path / "nope")


def test_find_chrome_explicit_existing(tmp_path):
    exe = tmp_path / "chrome"
    exe.write_text("#!/bin/sh\n", encoding="utf-8")
    exe.chmod(0o755)
    assert cdp.find_chrome(exe) == str(exe)


def test_cdp_result_defaults():
    r = cdp.CDPResult(ok=True)
    assert r.value is None and r.error == ""


class _FakeWS:
    """替身：按顺序吐出事件与响应，验证 _send 只挑自己 id 的响应。"""

    def __init__(self, script):
        self.script = list(script)
        self.sent = []

    async def send(self, payload):
        self.sent.append(json.loads(payload))

    async def recv(self):
        return json.dumps(self.script.pop(0))

    async def close(self):
        return None


def test_send_ignores_events_and_matches_id():
    drv = cdp.CDPDriver(port=0, ws_url="ws://x", proc=None)
    fake = _FakeWS([
        {"method": "Page.frameNavigated", "params": {}},      # 无 id 的事件
        {"id": 2, "result": {"ok": True}},                    # 目标是第 2 条命令
    ])
    drv._ws = fake

    import asyncio
    drv._loop = asyncio.new_event_loop()
    try:
        drv._seq = 1                                        # 下一条命令 id = 2
        msg = drv._send("Page.navigate", {"url": "https://example.com/"})
        assert msg["result"] == {"ok": True}
        assert fake.sent[0]["method"] == "Page.navigate"
        assert fake.sent[0]["params"]["url"] == "https://example.com/"
    finally:
        drv._loop.close()


def test_evaluate_returns_none_on_protocol_error():
    drv = cdp.CDPDriver(port=0, ws_url="ws://x", proc=None)
    drv._send = lambda method, params=None: {"error": {"code": -32000, "message": "boom"}}
    assert drv.evaluate("1+1") is None


def test_evaluate_returns_none_on_js_exception():
    drv = cdp.CDPDriver(port=0, ws_url="ws://x", proc=None)
    drv._send = lambda method, params=None: {
        "result": {"result": {"subtype": "error", "description": "ReferenceError"}}}
    assert drv.evaluate("nope()") is None


def test_evaluate_unwraps_value():
    drv = cdp.CDPDriver(port=0, ws_url="ws://x", proc=None)
    drv._send = lambda method, params=None: {"result": {"result": {"value": "hello"}}}
    assert drv.evaluate("'hello'") == "hello"
