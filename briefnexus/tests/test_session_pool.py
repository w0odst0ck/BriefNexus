"""常驻浏览器会话池测试 —— 全 fake，不启动真实浏览器、不发网络请求。

覆盖任务书 15 条：
  1  acquire 复用不重启            9   health 复用已持活 page（不新 launch）
  2  不同 key 独立实例            10  visit 异常 → 重启 + 重试一次
  3  release 返回值 / keys         11  export_cookies 透传 domain_filter
  4  release_all                  12  keepalive 数量 / 升序 / 避开 quiet_hours
  5  is_alive 假 → acquire 重启    13  keepalive 同 seed 可复现、异 seed 不同
  6  超过 max_restarts 抛异常      14  keepalive 参数校验
  7  health markers 命中/未命中    15  线程安全冒烟
  8  health login_url_hint

实现方式：把 ``session_pool.PersistentBrowser`` 换成 :class:`FakeBrowser`。
FakeBrowser 复刻 PersistentBrowser 中被池依赖的公开面 + 少量内部状态
（``_started`` / ``_context`` / ``_current_page``），因此池代码路径与真机一致，
只是落在假对象上。
"""

from __future__ import annotations

import threading
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from briefnexus.antiblock import PageResult, StealthProfile, session_pool
from briefnexus.antiblock.session_pool import (
    BrowserSessionPool,
    SessionPoolError,
    SessionRestartLimitError,
    SessionVisitError,
    keepalive_schedule,
)

TZ = ZoneInfo("Asia/Shanghai")


# ---------------------------------------------------------------------------
# 测试替身
# ---------------------------------------------------------------------------


class FakePage:
    """假 page：记录导航，提供 inner_text / content / title。"""

    def __init__(self, url: str = "about:blank", text: str = "", title: str = ""):
        self.url = url
        self._text = text
        self._title = title
        self.goto_calls: list[tuple[str, str]] = []
        self._closed = False

    def goto(self, url: str, *, wait_until: str = "load", timeout: float | None = None):
        self.url = url
        self.goto_calls.append((url, wait_until))
        if FakeBrowser.goto_raises:
            raise RuntimeError("fake goto 异常")

    def title(self) -> str:
        return self._title

    def inner_text(self, selector: str) -> str:
        return self._text

    def content(self) -> str:
        return f"<html><body>{self._text}</body></html>"

    def is_closed(self) -> bool:
        return self._closed

    def wait_for_timeout(self, ms: int) -> None:
        return None


class FakeContext:
    """假 persistent context：browser 指回 FakeBrowser，供 is_connected 判定。"""

    def __init__(self, browser: FakeBrowser):
        self.browser = browser
        self.pages: list[FakePage] = []
        self.new_page_calls = 0
        self.closed = False

    def new_page(self) -> FakePage:
        self.new_page_calls += 1
        page = FakePage()
        self.pages.append(page)
        return page

    def cookies(self) -> list[dict]:
        return [dict(cookie) for cookie in FakeBrowser.cookies]

    def add_cookies(self, cookies: list[dict]) -> None:
        return None

    def add_init_script(self, script: str | None = None) -> None:
        return None

    def close(self) -> None:
        self.closed = True


class FakeBrowser:
    """假 PersistentBrowser：类级开关控制启动失败 / visit 失败。"""

    instances: list[FakeBrowser] = []
    fail_start = False
    visit_fail_times = 0
    visit_error = ""
    goto_raises = False
    cookies = [{"name": "sid", "value": "v", "domain": "a.com", "path": "/"}]

    @classmethod
    def reset(cls) -> None:
        cls.instances = []
        cls.fail_start = False
        cls.visit_fail_times = 0
        cls.visit_error = ""
        cls.goto_raises = False
        cls.cookies = [{"name": "sid", "value": "v", "domain": "a.com", "path": "/"}]

    def __init__(
        self,
        profile_dir,
        *,
        launch_args=None,
        headless=False,
        locale="zh-CN",
        timezone_id="Asia/Shanghai",
        viewport=(1920, 1080),
        timeout_s=60.0,
        user_agent=None,
        stealth=True,
    ):
        self.profile_dir = str(profile_dir)
        self.launch_args = launch_args
        self.headless = headless
        self.locale = locale
        self.timezone_id = timezone_id
        self.viewport = viewport
        self.timeout_s = timeout_s
        self.user_agent = user_agent
        self.stealth = stealth

        self._started = False
        self._context: FakeContext | None = None
        self._page: FakePage | None = None
        self._error = ""
        self.closed = False
        self.visit_calls: list[tuple[str, str, float]] = []
        self.export_calls: list[str | None] = []
        FakeBrowser.instances.append(self)

    # -- 生命周期 ------------------------------------------------------

    def start(self) -> FakeBrowser:
        if FakeBrowser.fail_start:
            self._error = "fake 启动失败"
            return self
        self._started = True
        self._context = FakeContext(self)
        self._page = FakePage()
        self._context.pages.append(self._page)
        return self

    def is_connected(self) -> bool:
        return self._started and not self.closed

    def close(self) -> None:
        self.closed = True
        self._started = False
        self._context = None
        self._page = None

    # -- 池依赖的内部面 -------------------------------------------------

    def _current_page(self) -> FakePage:
        page = self._page
        if page is not None and not page.is_closed():
            return page
        assert self._context is not None
        return self._context.new_page()

    def visit(
        self, url: str, *, wait_s: float = 5.0, wait_until: str = "load"
    ) -> PageResult:
        self.visit_calls.append((url, wait_until, wait_s))
        if FakeBrowser.visit_fail_times > 0:
            FakeBrowser.visit_fail_times -= 1
            raise RuntimeError("fake 导航异常")
        if FakeBrowser.visit_error:
            return PageResult(
                url=url,
                title="",
                text="",
                html="",
                status=0,
                elapsed_s=0.0,
                error=FakeBrowser.visit_error,
            )
        page = self._current_page()
        page.url = url
        return PageResult(
            url=url,
            title="title",
            text="body",
            html="<html>body</html>",
            status=200,
            elapsed_s=0.0,
        )

    def export_cookies(self, domain_filter: str | None = None) -> list[dict]:
        self.export_calls.append(domain_filter)
        return [dict(cookie) for cookie in FakeBrowser.cookies]


@pytest.fixture(autouse=True)
def _fake_browser(monkeypatch):
    """每个用例都换上一个干净的 FakeBrowser（绝不 import/启动 playwright）。"""
    FakeBrowser.reset()
    monkeypatch.setattr(session_pool, "PersistentBrowser", FakeBrowser)
    yield


def _profile(tmp_path, name: str = "profile") -> str:
    return str(tmp_path / name)


def _kill(session) -> None:
    """模拟底层浏览器崩溃：直接关掉 fake，但不走池的 release。"""
    session._browser.close()


# ---------------------------------------------------------------------------
# 1-4：acquire / release 生命周期
# ---------------------------------------------------------------------------


def test_acquire_starts_once_and_reuses_same_session(tmp_path):
    """1: 新 key 启动一次；再 acquire 同 key → 同一对象、不重启。"""
    pool = BrowserSessionPool()
    first = pool.acquire("acc", profile_dir=_profile(tmp_path))
    again = pool.acquire("acc", profile_dir=_profile(tmp_path))

    assert first is again
    assert len(FakeBrowser.instances) == 1, "同 key 复用不允许重新 launch"
    assert first.restarts == 0


def test_acquire_different_keys_get_independent_sessions(tmp_path):
    """2: 不同 key → 各自独立实例。"""
    pool = BrowserSessionPool()
    a = pool.acquire("a", profile_dir=_profile(tmp_path, "a"))
    b = pool.acquire("b", profile_dir=_profile(tmp_path, "b"))

    assert a is not b
    assert a.key == "a" and b.key == "b"
    assert len(FakeBrowser.instances) == 2
    assert a._browser is not b._browser
    assert pool.keys() == ["a", "b"]


def test_release_returns_bool_and_removes_key(tmp_path):
    """3: release 存在→True 并关闭；不存在→False；keys() 不含该 key。"""
    pool = BrowserSessionPool()
    session = pool.acquire("acc", profile_dir=_profile(tmp_path))
    browser = session._browser

    assert pool.release("acc") is True
    assert browser.closed is True, "release 必须关闭底层浏览器（落盘 profile）"
    assert pool.keys() == []
    assert pool.release("acc") is False


def test_release_all_releases_everything(tmp_path):
    """4: release_all 释放全部并返回数量。"""
    pool = BrowserSessionPool()
    for key in ("a", "b", "c"):
        pool.acquire(key, profile_dir=_profile(tmp_path, key))
    browsers = [session._browser for session in pool._sessions.values()]

    assert pool.release_all() == 3
    assert pool.keys() == []
    assert all(browser.closed for browser in browsers)
    assert pool.release_all() == 0


def test_acquire_passes_stealth_profile_dimensions(tmp_path):
    """补充：给了 StealthProfile 时四维身份与启动参数都传给 PersistentBrowser。"""
    profile = StealthProfile.windows_zh()
    pool = BrowserSessionPool()
    session = pool.acquire(
        "acc", profile_dir=_profile(tmp_path), stealth=profile, headless=True
    )
    browser = session._browser

    assert browser.user_agent == profile.user_agent
    assert browser.locale == profile.locale
    assert browser.timezone_id == profile.timezone_id
    assert browser.viewport == profile.viewport
    assert browser.headless is True
    # 复用 browser.launch_args_default()，而不是在池里另抄一份启动参数。
    assert "--disable-blink-features=AutomationControlled" in browser.launch_args


def test_acquire_after_release_starts_fresh_session(tmp_path):
    """补充：release 后再 acquire 是全新会话（重启计数从 0 开始）。"""
    pool = BrowserSessionPool()
    first = pool.acquire("acc", profile_dir=_profile(tmp_path))
    pool.release("acc")
    second = pool.acquire("acc", profile_dir=_profile(tmp_path))

    assert second is not first
    assert second.restarts == 0
    assert len(FakeBrowser.instances) == 2


# ---------------------------------------------------------------------------
# 5-6：自动重启与上限
# ---------------------------------------------------------------------------


def test_acquire_restarts_dead_session_and_counts(tmp_path):
    """5: is_alive=False → acquire 重启，restarts 累加，profile 目录不变。"""
    pool = BrowserSessionPool(max_restarts=2)
    session = pool.acquire("acc", profile_dir=_profile(tmp_path))
    assert session.is_alive() is True

    _kill(session)
    assert session.is_alive() is False

    same = pool.acquire("acc", profile_dir=_profile(tmp_path))

    assert same is session, "重启应复用同一个 ManagedSession 对象"
    assert session.restarts == 1
    assert len(FakeBrowser.instances) == 2
    assert session.is_alive() is True
    assert session._browser.profile_dir == _profile(tmp_path), (
        "重启必须保留 profile 目录"
    )


def test_restart_limit_raises_and_marks_unavailable(tmp_path):
    """6: 重启超过 max_restarts → 抛异常，会话标记不可用，不再 launch。"""
    pool = BrowserSessionPool(max_restarts=1)
    session = pool.acquire("acc", profile_dir=_profile(tmp_path))

    _kill(session)
    pool.acquire("acc", profile_dir=_profile(tmp_path))
    assert session.restarts == 1
    assert len(FakeBrowser.instances) == 2

    _kill(session)
    with pytest.raises(SessionRestartLimitError) as excinfo:
        pool.acquire("acc", profile_dir=_profile(tmp_path))

    assert "max_restarts" in str(excinfo.value)
    assert session.is_alive() is False
    assert len(FakeBrowser.instances) == 2, "超限后不允许再尝试启动"

    # 再 acquire 仍明确报错（不静默降级成新会话）。
    with pytest.raises(SessionRestartLimitError):
        pool.acquire("acc", profile_dir=_profile(tmp_path))


def test_max_restarts_zero_disables_auto_restart(tmp_path):
    """补充：max_restarts=0 禁用自动重启（测试/严格模式）。"""
    pool = BrowserSessionPool(max_restarts=0)
    session = pool.acquire("acc", profile_dir=_profile(tmp_path))
    _kill(session)

    with pytest.raises(SessionRestartLimitError):
        pool.acquire("acc", profile_dir=_profile(tmp_path))
    assert len(FakeBrowser.instances) == 1


def test_explicit_restart_bypasses_limit(tmp_path):
    """补充：显式 restart 是运维动作，不受上限约束，但仍计数。"""
    pool = BrowserSessionPool(max_restarts=0)
    session = pool.acquire("acc", profile_dir=_profile(tmp_path))

    session.restart()

    assert session.restarts == 1
    assert session.is_alive() is True
    assert len(FakeBrowser.instances) == 2


def test_is_alive_survives_context_closed_error(tmp_path):
    """补充：context 已关闭时访问 .browser 会抛，is_alive 必须归一为 False。"""

    class _ClosedContext:
        @property
        def browser(self):
            raise RuntimeError("context 已关闭")

    pool = BrowserSessionPool()
    session = pool.acquire("acc", profile_dir=_profile(tmp_path))
    session._browser._context = _ClosedContext()

    assert session.is_alive() is False


def test_initial_start_failure_raises_and_does_not_enter_pool(tmp_path):
    """补充：首次启动失败 → 明确异常，且失败会话不入池。"""
    FakeBrowser.fail_start = True
    pool = BrowserSessionPool()

    with pytest.raises(SessionPoolError) as excinfo:
        pool.acquire("acc", profile_dir=_profile(tmp_path))

    assert "启动" in str(excinfo.value)
    assert pool.keys() == []


# ---------------------------------------------------------------------------
# 7-9：会话内探活
# ---------------------------------------------------------------------------


def test_health_markers_hit_and_miss(tmp_path):
    """7: markers 命中 → ok=True；未命中 → ok=False 且 reason 非空。"""
    pool = BrowserSessionPool()
    session = pool.acquire("acc", profile_dir=_profile(tmp_path))
    page = session.page()
    page._text = "欢迎回来，我的简历"
    page._title = "个人中心"

    hit = pool.health("acc", markers=["我的简历"])
    assert hit.ok is True
    assert hit.reason == ""
    assert hit.evidence["matched"] == ["我的简历"]
    assert hit.url == "about:blank"

    miss = pool.health("acc", markers=["退出登录"])
    assert miss.ok is False
    assert miss.reason, "未命中必须给出非空原因"
    assert miss.evidence["matched"] == []


def test_health_login_url_hint_wins_over_markers(tmp_path):
    """8: 最终 URL 出现 login_url_hint → ok=False（即使标记词也命中）。"""
    pool = BrowserSessionPool()
    session = pool.acquire("acc", profile_dir=_profile(tmp_path))
    page = session.page()
    page._text = "我的简历"  # 标记词能命中，但 URL 说明已跳登录页
    page.url = "https://example.com/passport/login?redirect=/home"

    health = pool.health("acc", markers=["我的简历"], login_url_hint="passport")

    assert health.ok is False
    assert "passport" in health.reason
    assert health.url.endswith("/passport/login?redirect=/home")


def test_health_reuses_held_page_without_new_launch(tmp_path):
    """9: 探活复用已持活 page/context —— 不新 launch、不新开 tab。"""
    pool = BrowserSessionPool()
    session = pool.acquire("acc", profile_dir=_profile(tmp_path))
    page = session.page()
    page._text = "我的简历"
    context = session._browser._context

    health = pool.health("acc", markers=["我的简历"])
    assert health.ok is True

    assert len(FakeBrowser.instances) == 1, "探活不允许新 launch"
    assert context.new_page_calls == 0
    assert session.page() is page
    assert page.goto_calls == [], "url=None 时不应导航"


def test_health_navigates_when_url_given(tmp_path):
    """补充：给了 url 才导航，最终 URL 写进结果。"""
    pool = BrowserSessionPool()
    session = pool.acquire("acc", profile_dir=_profile(tmp_path))
    page = session.page()

    health = pool.health("acc", markers=["我的简历"], url="https://example.com/home")

    assert health.url == "https://example.com/home"
    assert page.goto_calls and page.goto_calls[0][0] == "https://example.com/home"
    assert health.ok is False  # 假页面正文为空，未命中


def test_health_dead_or_unknown_session_is_not_ok(tmp_path):
    """补充：未知 key / 已死会话 → ok=False，原因明确（探活不顺手重启）。"""
    pool = BrowserSessionPool()
    unknown = pool.health("nope", markers=["x"])
    assert unknown.ok is False and unknown.reason

    session = pool.acquire("acc", profile_dir=_profile(tmp_path))
    _kill(session)
    dead = pool.health("acc", markers=["x"])
    assert dead.ok is False and dead.reason
    assert len(FakeBrowser.instances) == 1, "探活失败不应自动重启"


# ---------------------------------------------------------------------------
# 10-11：visit 重试与 cookie 透传
# ---------------------------------------------------------------------------


def test_visit_retries_once_after_exception(tmp_path):
    """10a: 首次 visit 抛异常 → 自动重启 + 重试一次成功。"""
    pool = BrowserSessionPool()
    session = pool.acquire("acc", profile_dir=_profile(tmp_path))
    FakeBrowser.visit_fail_times = 1

    result = session.visit("https://example.com/page")

    assert result.ok is True
    assert session.restarts == 1
    assert len(FakeBrowser.instances) == 2
    assert result.url == "https://example.com/page"


def test_visit_raises_after_second_failure(tmp_path):
    """10b: 两次都失败 → 上抛 SessionVisitError，不静默返回坏结果。"""
    pool = BrowserSessionPool()
    session = pool.acquire("acc", profile_dir=_profile(tmp_path))
    FakeBrowser.visit_fail_times = 2

    with pytest.raises(SessionVisitError) as excinfo:
        session.visit("https://example.com/page")

    assert "重启后重试" in str(excinfo.value)
    assert session.restarts == 1
    assert len(FakeBrowser.instances) == 2


def test_visit_treats_failed_page_result_as_failure(tmp_path):
    """补充：PersistentBrowser 的 visit 不抛异常，返回 error 也算失败并重试。"""
    pool = BrowserSessionPool()
    session = pool.acquire("acc", profile_dir=_profile(tmp_path))
    FakeBrowser.visit_error = "页面内容为空"

    with pytest.raises(SessionVisitError):
        session.visit("https://example.com/page")
    assert session.restarts == 1


def test_visit_restart_limit_propagates(tmp_path):
    """补充：visit 触发重启但已超限 → 直接抛 SessionRestartLimitError。"""
    pool = BrowserSessionPool(max_restarts=0)
    session = pool.acquire("acc", profile_dir=_profile(tmp_path))
    FakeBrowser.visit_fail_times = 1

    with pytest.raises(SessionRestartLimitError):
        session.visit("https://example.com/page")


def test_visit_passes_timeout_and_wait_until(tmp_path):
    """补充：visit 把 timeout 覆盖到浏览器、把 wait_until 透传。"""
    pool = BrowserSessionPool()
    session = pool.acquire("acc", profile_dir=_profile(tmp_path))

    session.visit("https://example.com/page", wait_until="load", timeout=12.5)

    browser = session._browser
    assert browser.timeout_s == 12.5
    assert browser.visit_calls == [("https://example.com/page", "load", 5.0)]


def test_export_cookies_passthrough(tmp_path):
    """11: export_cookies 把 domain_filter 原样透传给 PersistentBrowser。"""
    pool = BrowserSessionPool()
    session = pool.acquire("acc", profile_dir=_profile(tmp_path))

    cookies = session.export_cookies("example.com")
    session.export_cookies()

    browser = session._browser
    assert browser.export_calls == ["example.com", None]
    assert cookies[0]["name"] == "sid"


# ---------------------------------------------------------------------------
# 12-14：keepalive_schedule
# ---------------------------------------------------------------------------


def test_keepalive_schedule_count_ascending_and_quiet_hours():
    """12: count 个、升序、全部避开 quiet_hours（默认 23:00-08:00）。"""
    start = datetime(2026, 1, 5, 22, 0, tzinfo=TZ).timestamp()
    schedule = keepalive_schedule(count=8, start_at=start, seed=7)

    assert len(schedule) == 8
    assert schedule == sorted(schedule)
    assert len(set(schedule)) == 8, "时刻不应重复"
    assert all(ts > start for ts in schedule)

    for ts in schedule:
        local = datetime.fromtimestamp(ts, TZ)
        minute_of_day = local.hour * 60 + local.minute + local.second / 60.0
        assert not (minute_of_day >= 23 * 60 or minute_of_day < 8 * 60), (
            f"{local} 落在静默段内"
        )


def test_keepalive_schedule_custom_quiet_hours():
    """12b: 自定义静默段（同日不跨零点）同样被避开。"""
    start = datetime(2026, 1, 5, 8, 0, tzinfo=TZ).timestamp()
    schedule = keepalive_schedule(
        count=6,
        start_at=start,
        interval_s=3600.0,
        quiet_hours=("12:00", "14:00"),
        seed=3,
    )

    for ts in schedule:
        local = datetime.fromtimestamp(ts, TZ)
        minute_of_day = local.hour * 60 + local.minute + local.second / 60.0
        assert not (12 * 60 <= minute_of_day < 14 * 60)


def test_keepalive_schedule_seed_reproducible():
    """13: 同 seed 可复现；不同 seed 不同（且不扰动全局 random）。"""
    start = datetime(2026, 1, 5, 9, 0, tzinfo=TZ).timestamp()

    first = keepalive_schedule(count=6, start_at=start, seed=7)
    second = keepalive_schedule(count=6, start_at=start, seed=7)
    other = keepalive_schedule(count=6, start_at=start, seed=8)

    assert first == second
    assert first != other


@pytest.mark.parametrize(
    "kwargs",
    [
        {"count": 0},  # count >= 1
        {"interval_s": 0},  # interval_s > 0
        {"jitter_fraction": -0.1},  # 下界
        {"jitter_fraction": 0.6},  # 上界
    ],
)
def test_keepalive_schedule_rejects_invalid_params(kwargs):
    """14: 四类非法参数各抛 ValueError。"""
    with pytest.raises(ValueError):
        keepalive_schedule(**kwargs)


# ---------------------------------------------------------------------------
# 15：线程安全
# ---------------------------------------------------------------------------


def test_thread_safety_same_key_single_instance(tmp_path):
    """15a: 多线程同时 acquire 同 key → 同一实例、只 launch 一次。"""
    pool = BrowserSessionPool()
    workers = 8
    barrier = threading.Barrier(workers)
    sessions: list = []
    errors: list[BaseException] = []

    def acquire_worker() -> None:
        try:
            barrier.wait(timeout=5)
            sessions.append(pool.acquire("same", profile_dir=_profile(tmp_path)))
        except BaseException as exc:  # 测试要收集所有异常
            errors.append(exc)

    threads = [threading.Thread(target=acquire_worker) for _ in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert errors == []
    assert len(sessions) == workers
    assert len({id(session) for session in sessions}) == 1
    assert len(FakeBrowser.instances) == 1

    # 并发 release：只有一个 True，其余 False，最终池为空。
    released: list[bool] = []
    release_errors: list[BaseException] = []
    release_barrier = threading.Barrier(workers)

    def release_worker() -> None:
        try:
            release_barrier.wait(timeout=5)
            released.append(pool.release("same"))
        except BaseException as exc:  # 测试要收集所有异常
            release_errors.append(exc)

    threads = [threading.Thread(target=release_worker) for _ in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert release_errors == []
    assert sum(1 for item in released if item) == 1
    assert pool.keys() == []


def test_thread_safety_stress_acquire_release(tmp_path):
    """15b: 反复并发 acquire/release 同 key 不崩，最终池为空。"""
    pool = BrowserSessionPool(max_restarts=100)
    errors: list[BaseException] = []

    def worker() -> None:
        for _ in range(10):
            try:
                pool.acquire("same", profile_dir=_profile(tmp_path))
                pool.release("same")
            except BaseException as exc:  # 测试要收集所有异常
                errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)

    assert errors == []
    assert pool.keys() == []


class _FailingLaunchSession:
    """重启时 launch 必失败的 stub（验证状态一致性）。"""

    def __init__(self, *a, **kw):
        self.fail_launch = True

    def start(self):
        if self.fail_launch:
            raise RuntimeError("模拟 launch 失败")
        return self


def test_restart_launch_failure_marks_dead():
    """重启时 launch 抛异常 → 会话标记 dead + 错误可读。

    历史 bug：launch 失败后会话留在池里（_browser=None 但 _dead=False），
    下次 acquire 又触发重启、计数空跑，最终以「超过上限」的错信息掩盖真因。
    """
    from briefnexus.antiblock.session_pool import (
        ManagedSession,
    )

    sess = ManagedSession.__new__(ManagedSession)
    calls = {"n": 0}

    def _boom():
        calls["n"] += 1
        raise RuntimeError("launch 炸了")

    sess._key = "k"
    sess._lock = __import__("threading").Lock()
    sess._browser = None
    sess._dead = False
    sess._error = ""
    sess._restarts = 0
    sess._max_restarts = 3
    sess._startup_timeout = 1.0
    sess._launch = _boom
    sess._close_browser_locked = lambda: None

    import pytest

    with pytest.raises(RuntimeError, match="launch 炸了"):
        sess._restart_locked(enforce_limit=True, reason="测试")
    assert sess._dead is True, "launch 失败后必须标记 dead"
    assert "重启失败" in sess._error
    assert calls["n"] == 1


def test_health_success_resets_restart_counter():
    """探活成功后重启计数归零（否则累积到上限会话永久不可用）。"""
    from briefnexus.antiblock.session_pool import ManagedSession

    sess = ManagedSession.__new__(ManagedSession)
    import threading

    sess._key = "k"
    sess._lock = threading.Lock()
    sess._restarts = 2
    sess._dead = False
    sess._error = ""

    class _Page:
        url = "https://example.com/ok"

        def goto(self, *a, **kw):
            return None

        def title(self):
            return "首页"

        def inner_text(self, *a, **kw):
            return "欢迎 我的简历"

    class _Browser:
        _started = True          # is_alive 检查这个标记

        @property
        def _context(self):
            class _Ctx:
                pages = [_Page()]

                class browser:          # playwright persistent context 的形状
                    @staticmethod
                    def is_connected():
                        return True

            return _Ctx()

        def _current_page(self):
            return _Page()

    sess._browser = _Browser()
    sess._startup_timeout = 5.0

    health = sess.health(markers=["我的简历"])
    assert health.ok is True
    assert sess._restarts == 0, "探活成功应重置重启计数"
