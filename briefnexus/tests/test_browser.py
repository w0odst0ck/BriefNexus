"""PersistentBrowser 测试 —— 不启动真实浏览器、不需要安装 playwright。

全部用 ``unittest.mock`` 打桩：浏览器对象、context、page 都是假的，
所以在只装了 ``briefnexus[dev]`` 的环境里也能跑。真实 Xvfb 验证由验收
命令单独执行，不进单元测试（否则 CI 无网/无屏时会挂）。
"""
from __future__ import annotations

import builtins
import logging
import sys
import types
from unittest import mock

import pytest

from briefnexus.antiblock import (
    PageResult,
    PersistentBrowser,
    ensure_display,
    launch_args_default,
)

_LOGGER_NAME = "briefnexus.antiblock.browser"


def _cookie(name: str, domain: str = "a.com", **overrides) -> dict:
    """构造一条 playwright add_cookies 格式的 cookie。"""
    cookie = {"name": name, "value": f"v-{name}", "domain": domain, "path": "/"}
    cookie.update(overrides)
    return cookie


def _browser_with_context(tmp_path, context) -> PersistentBrowser:
    """造一个「已启动」的浏览器，把 context 换成 Mock。

    ``_started=True`` 让所有方法直接跳过 start()，从而绝不真的 import/启动
    playwright —— 即便测试跑在装了 playwright 的渲染 venv 里。
    """
    browser = PersistentBrowser(tmp_path / "profile")
    browser._started = True
    browser._context = context
    return browser


# ---------------------------------------------------------------------------
# 构造 / 工具函数
# ---------------------------------------------------------------------------


def test_empty_profile_dir_raises_value_error():
    """唯一允许抛异常的地方：没有落盘目录就谈不上持久 profile。"""
    with pytest.raises(ValueError):
        PersistentBrowser("")
    with pytest.raises(ValueError):
        PersistentBrowser("   ")
    with pytest.raises(ValueError):
        PersistentBrowser(None)  # type: ignore[arg-type]


def test_launch_args_default_contains_automation_override():
    args = launch_args_default()

    assert "--disable-blink-features=AutomationControlled" in args
    assert "--no-sandbox" in args
    # 返回副本：调用方改列表不能污染下一次默认值。
    args.append("--evil-flag")
    assert "--evil-flag" not in launch_args_default()


def test_ensure_display_without_display(monkeypatch):
    monkeypatch.delenv("DISPLAY", raising=False)

    available, hint = ensure_display()

    assert available is False
    assert "xvfb-run" in hint, "无 DISPLAY 时必须给出可操作的 xvfb-run 提示"


def test_ensure_display_with_display(monkeypatch):
    monkeypatch.setenv("DISPLAY", ":99")

    available, hint = ensure_display()

    assert available is True
    assert ":99" in hint


def test_page_result_ok_semantics():
    base = {
        "url": "https://example.com",
        "title": "t",
        "text": "hello",
        "html": "<html></html>",
        "status": 200,
        "elapsed_s": 0.1,
    }

    assert PageResult(**base).ok is True
    assert PageResult(**base, error="").ok is True
    assert PageResult(**base, error="导航失败").ok is False


# ---------------------------------------------------------------------------
# 生命周期
# ---------------------------------------------------------------------------


def test_start_without_playwright_does_not_raise(tmp_path):
    """缺 playwright 时 start() 只记录 _error，返回自身，绝不抛异常。"""
    browser = PersistentBrowser(tmp_path / "profile")
    real_import = builtins.__import__

    def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "playwright" or name.startswith("playwright."):
            raise ImportError("模拟环境没有 playwright")
        return real_import(name, globals, locals, fromlist, level)

    with mock.patch("builtins.__import__", side_effect=fake_import):
        returned = browser.start()

    assert returned is browser
    assert browser._error, "缺依赖时必须有明确 error"
    assert "playwright" in browser._error.lower()
    assert browser._context is None


def test_start_is_idempotent(tmp_path):
    """重复 start() 只启动一次，不会 launch 两个浏览器。"""
    context = mock.Mock()
    playwright_obj = mock.Mock()
    playwright_obj.chromium.launch_persistent_context.return_value = context
    starter = mock.Mock()
    starter.start.return_value = playwright_obj
    sync_playwright = mock.Mock(return_value=starter)

    fake_pkg = types.ModuleType("playwright")
    fake_pkg.__path__ = []  # 让 import 机制把它当包看待
    fake_sync_api = types.ModuleType("playwright.sync_api")
    fake_sync_api.sync_playwright = sync_playwright
    fake_pkg.sync_api = fake_sync_api

    browser = PersistentBrowser(tmp_path / "profile")
    with mock.patch.dict(
        sys.modules,
        {"playwright": fake_pkg, "playwright.sync_api": fake_sync_api},
    ):
        browser.start()
        browser.start()

    sync_playwright.assert_called_once()
    playwright_obj.chromium.launch_persistent_context.assert_called_once()
    # stealth 默认开：context 级注入一次，覆盖后续所有页面。
    context.add_init_script.assert_called_once()
    call = playwright_obj.chromium.launch_persistent_context.call_args
    assert call.args[0] == str(tmp_path / "profile"), "必须用持久 profile 目录"
    assert call.kwargs["headless"] is False

    browser.close()
    context.close.assert_called_once()
    playwright_obj.stop.assert_called_once()


def test_headless_true_logs_warning(tmp_path, caplog):
    with caplog.at_level(logging.WARNING, logger=_LOGGER_NAME):
        PersistentBrowser(tmp_path / "profile", headless=True)

    assert any("headless" in record.getMessage().lower() for record in caplog.records)


def test_headless_false_does_not_warn(tmp_path, caplog):
    with caplog.at_level(logging.WARNING, logger=_LOGGER_NAME):
        PersistentBrowser(tmp_path / "profile", headless=False)

    assert not [r for r in caplog.records if "headless" in r.getMessage().lower()]


def test_with_statement_calls_close(tmp_path):
    browser = PersistentBrowser(tmp_path / "profile")
    browser._started = True  # 跳过真实启动

    with mock.patch.object(PersistentBrowser, "close") as close_mock, browser as entered:
        assert entered is browser

    close_mock.assert_called_once()


def test_with_statement_closes_on_exception(tmp_path):
    browser = PersistentBrowser(tmp_path / "profile")
    browser._started = True

    with (
        mock.patch.object(PersistentBrowser, "close") as close_mock,
        pytest.raises(RuntimeError),
        browser,
    ):
        raise RuntimeError("body 炸了")

    close_mock.assert_called_once()


def test_close_is_idempotent(tmp_path):
    context = mock.Mock()
    playwright_obj = mock.Mock()
    browser = PersistentBrowser(tmp_path / "profile")
    browser._started = True
    browser._context = context
    browser._playwright = playwright_obj

    browser.close()
    browser.close()  # 第二次不应再碰已关闭的对象

    context.close.assert_called_once()
    playwright_obj.stop.assert_called_once()
    assert browser._context is None
    assert browser._playwright is None


def test_close_stops_playwright_even_if_context_close_fails(tmp_path):
    """context.close() 抛异常也要 stop playwright，否则 driver 会残留。"""
    context = mock.Mock()
    context.close.side_effect = RuntimeError("close 失败")
    playwright_obj = mock.Mock()
    browser = PersistentBrowser(tmp_path / "profile")
    browser._started = True
    browser._context = context
    browser._playwright = playwright_obj

    browser.close()

    context.close.assert_called_once()
    playwright_obj.stop.assert_called_once()
    assert browser._context is None
    assert browser._playwright is None


# ---------------------------------------------------------------------------
# cookie
# ---------------------------------------------------------------------------


def test_export_cookies_filters_by_domain(tmp_path):
    context = mock.Mock()
    context.cookies.return_value = [
        _cookie("sid", ".a.com"),
        _cookie("token", "www.a.com"),
        _cookie("other", "b.com"),
        _cookie("lookalike", "nota.com"),
    ]
    browser = _browser_with_context(tmp_path, context)

    export_dom = [c["name"] for c in browser.export_cookies(domain_filter="a.com")]
    export_all = browser.export_cookies()

    assert export_dom == ["sid", "token"], "子域应命中，nota.com 不能误命中"
    assert len(export_all) == 4


def test_export_cookies_keeps_expires_and_normalizes(tmp_path):
    context = mock.Mock()
    context.cookies.return_value = [
        {
            "name": "persistent",
            "value": "v",
            "domain": ".a.com",
            "path": "/",
            "expires": 1893456000,
            "httpOnly": True,
            "secure": True,
            "sameSite": "Lax",  # 不在归一化输出里，应被裁掉
        },
        {
            "name": "session",
            "value": "w",
            "domain": "a.com",
            "path": "/",
            "expires": -1,
            "httpOnly": False,
            "secure": False,
        },
        {
            "name": "missing-expires",
            "value": "x",
            "domain": "a.com",
            "path": "/",
        },
    ]
    browser = _browser_with_context(tmp_path, context)

    exported = {c["name"]: c for c in browser.export_cookies()}

    expected_keys = {"name", "value", "domain", "path", "expires", "httpOnly", "secure"}
    assert set(exported["persistent"]) == expected_keys
    assert exported["persistent"]["expires"] == 1893456000
    assert exported["persistent"]["httpOnly"] is True
    assert exported["persistent"]["secure"] is True
    assert exported["session"]["expires"] == -1, "session cookie 必须保持 -1"
    assert exported["missing-expires"]["expires"] == -1


def test_export_cookies_returns_empty_on_failure(tmp_path):
    context = mock.Mock()
    context.cookies.side_effect = RuntimeError("context 已崩")
    browser = _browser_with_context(tmp_path, context)

    assert browser.export_cookies() == []


def test_inject_cookies_skips_failed_entries(tmp_path):
    """一条失败不能中断整批：前面成功，后面继续，最后返回成功条数。"""
    context = mock.Mock()
    context.add_cookies.side_effect = [
        None,
        RuntimeError("域不匹配"),
        None,
    ]
    browser = _browser_with_context(tmp_path, context)

    cookies = [
        _cookie("good1"),
        _cookie("bad"),
        _cookie("good2"),
        {"value": "no-name"},  # 非法条目：直接跳过，不进 add_cookies
    ]

    added = browser.inject_cookies(cookies)

    assert added == 2
    assert context.add_cookies.call_count == 3


def test_inject_cookies_empty_returns_zero(tmp_path):
    browser = PersistentBrowser(tmp_path / "profile")
    assert browser.inject_cookies([]) == 0


def test_has_cookies_requires_all_names(tmp_path):
    context = mock.Mock()
    context.cookies.return_value = [
        _cookie("sid", "a.com"),
        _cookie("token", "a.com"),
        _cookie("other", "b.com"),
    ]
    browser = _browser_with_context(tmp_path, context)

    assert browser.has_cookies(["sid", "token"]) is True
    assert browser.has_cookies(["sid"]) is True
    assert browser.has_cookies(["sid", "other"]) is True
    assert browser.has_cookies(["sid", "missing"]) is False
    # 指定域过滤后 other 不在 a.com 下
    assert browser.has_cookies(["sid", "other"], domain_filter="a.com") is False
    # 空判定列表不应误报登录态
    assert browser.has_cookies([]) is False


# ---------------------------------------------------------------------------
# 导航
# ---------------------------------------------------------------------------


def test_visit_navigation_failure_returns_error_result(tmp_path):
    page = mock.Mock()
    page.is_closed.return_value = False
    page.goto.side_effect = RuntimeError("导航超时")
    page.url = "https://example.com/final"
    page.title.return_value = "部分标题"
    page.content.return_value = "<html><body>partial</body></html>"
    page.inner_text.return_value = "partial"
    context = mock.Mock()
    context.pages = [page]
    browser = _browser_with_context(tmp_path, context)
    browser._page = page

    result = browser.visit("https://example.com", wait_s=0)

    assert result.ok is False
    assert "导航超时" in result.error
    # 失败也尽量返回已加载内容，便于排查反爬
    assert result.title == "部分标题"
    assert "partial" in result.text


def test_visit_without_browser_returns_error(tmp_path):
    browser = PersistentBrowser(tmp_path / "profile")
    browser._error = "playwright 未安装"

    with mock.patch.object(browser, "start", return_value=browser):
        result = browser.visit("https://example.com", wait_s=0)

    assert result.ok is False
    assert "playwright" in result.error


def test_evaluate_returns_none_on_failure(tmp_path):
    page = mock.Mock()
    page.is_closed.return_value = False
    page.evaluate.side_effect = RuntimeError("JS 报错")
    context = mock.Mock()
    context.pages = [page]
    browser = _browser_with_context(tmp_path, context)
    browser._page = page

    assert browser.evaluate("1 + 1") is None


def test_construction_is_pure_configuration(tmp_path):
    """构造不启动浏览器，纯配置对象（回归：不能让构造依赖 playwright）。"""
    browser = PersistentBrowser(
        tmp_path / "profile",
        user_agent="Mozilla/5.0 (X11; Linux x86_64) Chrome/131.0.0.0 Safari/537.36",
        stealth=False,
    )

    assert browser.headless is False
    assert browser.profile_dir == tmp_path / "profile"
    assert browser._context is None
