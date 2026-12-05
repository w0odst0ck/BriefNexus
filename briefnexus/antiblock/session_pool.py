"""常驻浏览器会话池（库级原语）。

设计目标：凭证自动维持的通用机制——同一设备上下文长期持活，养号与
采集共用同一个浏览器实例，避免「多环境重放」触发风控。

背景：部分站点的登录票据（例如 ``__zp_stoken__``）绑定设备指纹，把 cookie
注入任何新环境（requests / 新 browser context / 新 profile）都会被判
「凭证重放」。唯一可行路线是**同一设备上下文长期持活**：登录、养号、采集
全在同一个浏览器实例里完成。本模块把这条路线沉淀成可复用的池化原语。

BF 只提供机制；站点知识（登录态标记词、访问哪个 URL）由调用方传入。
本模块不含任何站点名 / 域名 / 标记词。

用法::

    from briefnexus.antiblock import BrowserSessionPool

    pool = BrowserSessionPool()
    sess = pool.acquire("account-a", profile_dir="/var/lib/app/profile-a")
    sess.visit("https://example.com")           # URL 由应用层决定
    health = pool.health("account-a", markers=["某登录态特征词"],
                         login_url_hint="passport")
    if not health.ok:
        ...                                     # 应用层决定重新登录
    pool.release("account-a")

设计约束：
  - 同一 key 只允许一个活跃实例；acquire 已存在的 key = 复用（不重启）
  - 崩溃/异常自动重启（max_restarts 上限，超限标记不可用并上报）
  - 会话内探活复用**已持活 context**（``ctx.new_page()`` 可以，
    重新 ``launch_persistent_context`` 不行——那就是新设备）
  - 不含任何站点知识（标记词、URL 全由调用方给）
  - 不负责进程守护（常驻是部署层的事，RC 用 systemd 做）

与 ``probe.probe_schedule`` 的分工：
  probe_schedule     探活通道节拍（分钟~小时级，用于判死活）
  keepalive_schedule 养号节拍（小时级，用于维持会话活跃）

失败语义：
  构造参数错误抛 ``ValueError`` / ``TypeError``；浏览器启动失败、重启
  超限、visit 连续失败抛 :class:`SessionPoolError`（子类区分场景），
  绝不静默吞掉——池的可用性变化必须让调用方看见。
"""

from __future__ import annotations

import logging
import random
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from briefnexus.antiblock.browser import (
    PageResult,
    PersistentBrowser,
    launch_args_default,
)

if TYPE_CHECKING:
    # stealth 只在类型注解里出现：运行期不需要 import，保持可注入、可单测。
    from briefnexus.antiblock.stealth import StealthProfile

logger = logging.getLogger("briefnexus.antiblock.session_pool")

# 健康检查导航的硬超时（秒）：探活要快，不能拿启动超时（可能 60s）去挂页面。
_HEALTH_TIMEOUT_S = 30.0

# 静默段结束后额外留出的随机延迟上限（秒）：避免所有人都 08:00:00 整点上线。
_QUIET_MARGIN_MAX_S = 1800.0
_QUIET_MARGIN_MIN_S = 60.0


class SessionPoolError(RuntimeError):
    """会话池操作失败（启动失败 / 重启超限 / 访问连续失败）的基类。"""


class SessionRestartLimitError(SessionPoolError):
    """自动重启次数超过 ``max_restarts``，会话已被标记为不可用。"""


class SessionVisitError(SessionPoolError):
    """``visit`` 在「自动重启 + 重试一次」之后仍然失败。"""


@dataclass
class SessionHealth:
    """一次会话健康检查的结果。

    判定登录态需要站点知识，本类只承载调用方给的标记词命中情况与诊断信息，
    **不做任何站点相关解释**。
    """

    ok: bool
    reason: str = ""
    url: str = ""  # 检查时的最终 URL（跳登录页可诊断）
    evidence: dict = field(default_factory=dict)


# ---------------------------------------------------------------------------
# 页面取值小工具（每项单独兜底：某一项取不到不影响其它项）
# ---------------------------------------------------------------------------


def _page_url(page) -> str:
    """读页面最终 URL；异常返回空串。"""
    try:
        return str(page.url or "")
    except Exception:
        return ""


def _page_title(page) -> str:
    """读页面标题；异常返回空串。"""
    try:
        return str(page.title() or "")
    except Exception:
        return ""


def _page_text(page) -> str:
    """读页面可见文字；``inner_text`` 不可用时退回 ``content()``。"""
    try:
        text = page.inner_text("body")
    except Exception:
        text = ""
    if not text:
        try:
            text = page.content()
        except Exception:
            text = ""
    return str(text or "")


class ManagedSession:
    """池托管的单个会话（薄包装 :class:`PersistentBrowser`）。

    生命周期与 ``profile_dir`` 绑定：重启只关浏览器、不删 profile，设备身份
    因此保持不变（删 profile = 换设备 = 之前的登录态全部作废）。

    线程安全：内部用 ``RLock`` 串行化重启与页面访问；``is_alive`` 只查连接
    状态，不发任何网络请求。
    """

    def __init__(
        self,
        key: str,
        *,
        profile_dir: str,
        stealth: StealthProfile | None = None,
        headless: bool = False,
        locale: str = "zh-CN",
        timezone_id: str = "Asia/Shanghai",
        viewport: tuple[int, int] = (1920, 1080),
        max_restarts: int = 3,
        startup_timeout: float = 60.0,
    ) -> None:
        """创建并立即启动底层浏览器；启动失败抛 :class:`SessionPoolError`。"""
        if not isinstance(key, str) or not key.strip():
            raise ValueError("key 不能为空：池按 key 隔离会话")
        if not profile_dir or not str(profile_dir).strip():
            raise ValueError("profile_dir 不能为空：常驻会话需要落盘设备身份")
        if startup_timeout <= 0:
            raise ValueError(f"startup_timeout 必须 > 0，收到: {startup_timeout!r}")

        self._key = key
        self._profile_dir = str(profile_dir)
        self._stealth = stealth
        self._headless = bool(headless)
        self._locale = locale or "zh-CN"
        self._timezone_id = timezone_id or "Asia/Shanghai"
        self._viewport = tuple(viewport)
        self._max_restarts = int(max_restarts)
        self._startup_timeout = float(startup_timeout)

        self._lock = threading.RLock()
        self._browser: PersistentBrowser | None = None
        self._restarts = 0
        self._dead = False
        self._error = ""

        self._launch()

    # ------------------------------------------------------------------
    # 只读属性
    # ------------------------------------------------------------------

    @property
    def key(self) -> str:
        """池内唯一标识（调用方定义）。"""
        return self._key

    @property
    def restarts(self) -> int:
        """已重启次数（初启不算重启）。"""
        with self._lock:
            return self._restarts

    @property
    def error(self) -> str:
        """最近一次失败原因；正常为空串。"""
        with self._lock:
            return self._error

    # ------------------------------------------------------------------
    # 存活与重启
    # ------------------------------------------------------------------

    def is_alive(self) -> bool:
        """底层浏览器是否还活着（快速检查，**不发网络请求**）。

        判定顺序：会话未被标记不可用 → 浏览器已启动 → context 存在 →
        playwright 的 ``is_connected()``（拿得到时）。全程只读本地状态，
        不会触发 ``start()``（否则「检查」会变成「偷偷重启」）。
        """
        with self._lock:
            return self._is_alive_locked()

    def _is_alive_locked(self) -> bool:
        """``is_alive`` 的实现体；调用方必须已持有 ``self._lock``。

        存在的理由：``health()`` 已持锁，若它调 ``is_alive()`` 会重入
        普通 ``Lock`` → 死锁（同日 forget/save 踩过同一个坑）。
        """
        if True:  # 保持缩进结构，原实现体原样搬入
            if self._dead:
                return False
            browser = self._browser
            if browser is None:
                return False
            if not getattr(browser, "_started", False):
                return False
            context = getattr(browser, "_context", None)
            if context is None:
                return False
            # playwright 的 persistent context 上 ``.browser`` 即底层 Browser；
            # is_connected() 只看 CDP 连接，不产生网络请求。
            try:
                inner = context.browser
            except Exception:
                # context 已关闭时访问属性本身就会抛：等价于「不存活」。
                return False
            checker = getattr(inner, "is_connected", None)
            if callable(checker):
                try:
                    return bool(checker())
                except Exception:
                    return False
            # 退路（测试替身 / 老版本 playwright）：读 pages 不抛即视为存活。
            try:
                list(getattr(context, "pages", None) or [])
            except Exception:
                return False
            return True

    def restart(self) -> None:
        """重启底层浏览器，保留 profile 目录（设备身份不变）。

        显式重启是运维动作：不受 ``max_restarts`` 约束（但仍累加计数并清除
        「不可用」标记）。自动重启走 acquire/visit 内部路径，受上限约束。
        """
        with self._lock:
            self._restart_locked(enforce_limit=False, reason="显式重启")

    def close(self) -> None:
        """关闭浏览器并落盘 profile（幂等，不抛异常）。"""
        with self._lock:
            self._close_browser_locked()

    def _auto_restart(self, *, reason: str) -> None:
        """自动重启入口（受上限约束）；超限抛 :class:`SessionRestartLimitError`。"""
        with self._lock:
            self._restart_locked(enforce_limit=True, reason=reason)

    def _restart_locked(self, *, enforce_limit: bool, reason: str) -> None:
        """重启实现；调用方必须已持有 ``self._lock``。

        上限语义：``restarts`` 是**本轮**自动重启次数，超过 ``max_restarts``
        即标记不可用并抛异常。``max_restarts=0`` 表示禁用自动重启。
        """
        if enforce_limit and self._restarts + 1 > self._max_restarts:
            self._dead = True
            self._error = (
                f"自动重启超过上限 max_restarts={self._max_restarts}"
                f"（{reason}）；会话已标记不可用，需 release 后重新 acquire"
            )
            logger.error("[%s] %s", self._key, self._error)
            self._close_browser_locked()
            raise SessionRestartLimitError(self._error)

        self._close_browser_locked()
        self._restarts += 1
        logger.warning("[%s] 会话重启第 %d 次：%s", self._key, self._restarts, reason)
        try:
            self._launch()
        except Exception as exc:
            # 启动失败必须标记 dead + 记错误：否则会话留在池里
            # （_browser=None 但 _dead=False），下次 acquire 又触发重启，
            # 重启计数空跑、错误信息错位。
            self._dead = True
            self._error = f"重启失败（{reason}）：{type(exc).__name__}: {exc}"
            logger.error("[%s] %s", self._key, self._error)
            raise
        self._dead = False
        self._error = ""

    def _make_browser(self) -> PersistentBrowser:
        """按配置构造 PersistentBrowser（stealth profile 覆盖身份四维）。"""
        options = {
            "headless": self._headless,
            "locale": self._locale,
            "timezone_id": self._timezone_id,
            "viewport": self._viewport,
            "timeout_s": self._startup_timeout,
            # 显式复用 browser.py 的默认启动参数（反检测 + 容器友好），
            # 不在这里另抄一份 --disable-blink-features 之类的列表。
            "launch_args": launch_args_default(),
        }
        profile = self._stealth
        if profile is not None:
            # PersistentBrowser 不接受 profile 对象，只接受四维字段；把
            # profile 的 UA / locale / 时区 / 视口 传进去，platform 与 GPU
            # 由 browser.py 按同一 UA 推导，保证「四维自洽」不被拆散。
            options.update(
                user_agent=profile.user_agent,
                locale=profile.locale,
                timezone_id=profile.timezone_id,
                viewport=profile.viewport,
            )
        return PersistentBrowser(self._profile_dir, **options)

    def _launch(self) -> None:
        """启动浏览器；失败抛 ``SessionPoolError`` 并回收半启动的资源。"""
        browser = self._make_browser()
        try:
            browser.start()
        except Exception as exc:
            try:
                browser.close()
            except Exception as close_exc:
                logger.debug("[%s] 回收半启动浏览器失败: %s", self._key, close_exc)
            raise SessionPoolError(
                f"会话 {self._key!r} 启动异常: {type(exc).__name__}: {exc}"
            ) from exc

        started = bool(getattr(browser, "_started", False))
        error = str(getattr(browser, "_error", "") or "")
        if not started or error:
            try:
                browser.close()
            except Exception as close_exc:
                logger.debug("[%s] 回收半启动浏览器失败: %s", self._key, close_exc)
            raise SessionPoolError(
                f"会话 {self._key!r} 启动失败: {error or '未知原因'}"
            )
        self._browser = browser

    def _close_browser_locked(self) -> None:
        """关闭底层浏览器；调用方必须已持有 ``self._lock``。"""
        browser, self._browser = self._browser, None
        if browser is None:
            return
        try:
            browser.close()
        except Exception as exc:
            logger.error("[%s] 关闭浏览器失败: %s", self._key, exc)

    # ------------------------------------------------------------------
    # 页面访问
    # ------------------------------------------------------------------

    def visit(
        self,
        url: str,
        *,
        wait_until: str = "networkidle",
        timeout: float = 60.0,
    ) -> PageResult:
        """访问页面。内部异常 / 失败结果 → 自动重启并重试一次。

        两次都失败才抛 :class:`SessionVisitError`：一次瞬时故障（导航超时、
        页面崩溃）不该直接让采集器断掉。重启保留 profile，设备身份不变。
        """
        with self._lock:
            if self._browser is None:
                raise SessionPoolError(f"会话 {self._key!r} 未启动（可能已 release）")

            first_error = ""
            try:
                result = self._visit_once(url, wait_until=wait_until, timeout=timeout)
            except Exception as exc:
                first_error = f"{type(exc).__name__}: {exc}"
            else:
                if result is not None and result.ok:
                    return result
                first_error = (
                    getattr(result, "error", "") if result is not None else "返回空结果"
                ) or "未知错误"

            logger.warning(
                "[%s] visit 首次失败(%s)，自动重启后重试", self._key, first_error
            )
            # 超限会抛 SessionRestartLimitError，直接上抛（明确报错，不静默）。
            self._restart_locked(
                enforce_limit=True, reason=f"visit 失败: {first_error}"
            )

            try:
                result = self._visit_once(url, wait_until=wait_until, timeout=timeout)
            except Exception as exc:
                raise SessionVisitError(
                    f"会话 {self._key!r} 访问 {url!r} 失败（重启后重试仍异常）: "
                    f"{type(exc).__name__}: {exc}"
                ) from exc
            if result is None or not result.ok:
                detail = (
                    getattr(result, "error", "") if result is not None else "返回空结果"
                ) or "未知错误"
                raise SessionVisitError(
                    f"会话 {self._key!r} 访问 {url!r} 失败（重启后重试仍失败）: {detail}"
                )
            return result

    def _visit_once(self, url: str, *, wait_until: str, timeout: float) -> PageResult:
        """单次导航。``PersistentBrowser`` 的导航超时是构造参数，这里按调用覆盖。"""
        browser = self._browser
        if browser is None:
            raise SessionPoolError(f"会话 {self._key!r} 未启动")
        browser.timeout_s = float(timeout)
        return browser.visit(url, wait_until=wait_until)

    def page(self):
        """暴露底层 playwright page（调用方要自定义交互时用）。

        复用当前标签页（必要时在**已持活 context** 里 ``new_page()``），
        绝不重新 ``launch_persistent_context``——那会变成一台新设备。
        """
        with self._lock:
            browser = self._browser
            if browser is None:
                raise SessionPoolError(f"会话 {self._key!r} 未启动（可能已 release）")
            # PersistentBrowser 没有公开的取页方法；红线禁止改 browser.py，
            # 这里复用其「同标签页优先」的内部实现，语义与 visit 完全一致。
            return browser._current_page()

    def export_cookies(self, domain_filter: str | None = None) -> list[dict]:
        """导出当前 cookie；``domain_filter`` 原样透传给 PersistentBrowser。"""
        with self._lock:
            browser = self._browser
            if browser is None:
                return []
            return browser.export_cookies(domain_filter)

    # ------------------------------------------------------------------
    # 会话内探活
    # ------------------------------------------------------------------

    def health(
        self,
        *,
        markers: list[str],
        url: str | None = None,
        login_url_hint: str | None = None,
    ) -> SessionHealth:
        """在**已持活会话内部**探活（不新开 context）。

        判定顺序：
          1. 会话是否存活（不存活直接失败，不尝试重启——探活是只读动作）
          2. 给了 ``url`` 就先导航；导航失败 → ok=False
          3. 最终 URL 命中 ``login_url_hint`` → 判定跳了登录页
          4. 任一 marker 出现在标题或正文 → ok=True
        """
        with self._lock:
            if not self._is_alive_locked():      # 已持锁：不能再调 is_alive()（重入死锁）
                return SessionHealth(
                    ok=False,
                    reason=f"会话 {self._key!r} 不可用：底层浏览器已断开",
                )

            browser = self._browser
            try:
                page = browser._current_page()
            except Exception as exc:
                return SessionHealth(
                    ok=False,
                    reason=f"取当前页面失败: {type(exc).__name__}: {exc}",
                )

            navigate_error = ""
            if url:
                try:
                    page.goto(
                        url,
                        timeout=int(
                            min(self._startup_timeout, _HEALTH_TIMEOUT_S) * 1000
                        ),
                        wait_until="domcontentloaded",
                    )
                except Exception as exc:
                    navigate_error = f"{type(exc).__name__}: {exc}"

            final_url = _page_url(page)
            if navigate_error:
                return SessionHealth(
                    ok=False,
                    reason=f"访问失败: {navigate_error}",
                    url=final_url or (url or ""),
                    evidence={"error": navigate_error},
                )

            if login_url_hint and login_url_hint in final_url:
                return SessionHealth(
                    ok=False,
                    reason=f"最终 URL 命中登录页特征 {login_url_hint!r}（疑似未登录）",
                    url=final_url,
                    evidence={"login_url_hint": login_url_hint, "url": final_url},
                )

            wanted = [str(marker) for marker in (markers or []) if marker]
            title = _page_title(page)
            text = _page_text(page)
            matched = [marker for marker in wanted if marker in f"{title}\n{text}"]
            evidence = {
                "markers": wanted,
                "matched": matched,
                "title": title,
                "text_len": len(text),
            }

            if not wanted:
                return SessionHealth(
                    ok=False,
                    reason="未提供登录态标记词，无法判定",
                    url=final_url,
                    evidence=evidence,
                )
            if matched:
                # 探活成功 = 会话已稳定，重置本轮重启计数（否则累积到上限后
                # 会话永久不可用，与「连续失败才判死」的防抖思路相违）。
                self._restarts = 0
                return SessionHealth(
                    ok=True, reason="", url=final_url, evidence=evidence
                )
            return SessionHealth(
                ok=False,
                reason="未命中登录态标记词（疑似未登录）",
                url=final_url,
                evidence=evidence,
            )


class BrowserSessionPool:
    """按 key 管理的常驻浏览器会话池。

    用法::

        pool = BrowserSessionPool()
        sess = pool.acquire("boss", profile_dir="/path/to/profile")
        sess.visit("https://example.com")
        health = pool.health("boss", markers=["我的简历"],
                             login_url_hint="passport")
        pool.release("boss")

    设计约束：
      - 同一 key 只允许一个活跃实例；acquire 已存在的 key = 复用（不重启）
      - 崩溃/异常自动重启（max_restarts 上限，超限标记不可用并上报）
      - 不含任何站点知识（标记词、URL 全由调用方给）
      - 不负责进程守护（常驻是部署层的事，RC 用 systemd 做）
    """

    def __init__(self, *, max_restarts: int = 3, startup_timeout: float = 60.0) -> None:
        """空池起步。``max_restarts<=0`` 时禁用自动重启（测试用）。"""
        if not isinstance(max_restarts, int) or isinstance(max_restarts, bool):
            raise TypeError(f"max_restarts 必须是整数，收到: {max_restarts!r}")
        if max_restarts < 0:
            raise ValueError(f"max_restarts 不能为负，收到: {max_restarts!r}")
        if not isinstance(startup_timeout, (int, float)) or isinstance(
            startup_timeout, bool
        ):
            raise TypeError(f"startup_timeout 必须是数字，收到: {startup_timeout!r}")
        if startup_timeout <= 0:
            raise ValueError(f"startup_timeout 必须 > 0，收到: {startup_timeout!r}")

        self.max_restarts = int(max_restarts)
        self.startup_timeout = float(startup_timeout)
        self._sessions: dict[str, ManagedSession] = {}
        # RLock：acquire 内部会在持锁时检查/重启现有会话，风格与 Throttle /
        # AntiblockMemory 一致。启动慢时其它 key 会被串行化，这是刻意取舍：
        # 宁可短暂排队，也不允许同一 key 起出两个实例（双实例 = 双设备 = 风控）。
        self._lock = threading.RLock()

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    def acquire(
        self,
        key: str,
        *,
        profile_dir: str,
        stealth: StealthProfile | None = None,
        headless: bool = False,
        locale: str = "zh-CN",
        timezone_id: str = "Asia/Shanghai",
        viewport: tuple[int, int] = (1920, 1080),
    ) -> ManagedSession:
        """取会话。已存在且存活 → 复用；不存在/已死 → 启动（受重启上限约束）。

        自动重启超限抛 :class:`SessionRestartLimitError`；首次启动失败抛
        :class:`SessionPoolError`（失败会话不入池，下次 acquire 会重试初启）。
        """
        if not isinstance(key, str) or not key.strip():
            raise ValueError("key 不能为空：池按 key 隔离会话")

        with self._lock:
            session = self._sessions.get(key)
            if session is not None:
                if session.is_alive():
                    # 核心约束：同 key 复用，不重启（重启会白白丢页面状态）。
                    return session
                # 已死 → 自动重启（内部计数 + 上限检查，超限上抛）。
                session._auto_restart(reason="acquire 发现会话已断开")
                return session

            session = ManagedSession(
                key,
                profile_dir=profile_dir,
                stealth=stealth,
                headless=headless,
                locale=locale,
                timezone_id=timezone_id,
                viewport=viewport,
                max_restarts=self.max_restarts,
                startup_timeout=self.startup_timeout,
            )
            self._sessions[key] = session
            return session

    def release(self, key: str) -> bool:
        """关闭并落盘 profile。不存在的 key → False。"""
        with self._lock:
            session = self._sessions.pop(key, None)
            if session is None:
                return False
            session.close()
            return True

    def release_all(self) -> int:
        """全部释放（进程退出用）。返回释放数量。"""
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
            for session in sessions:
                session.close()
            return len(sessions)

    def keys(self) -> list[str]:
        """当前托管的 key 列表（插入序）。"""
        with self._lock:
            return list(self._sessions)

    # ------------------------------------------------------------------
    # 探活
    # ------------------------------------------------------------------

    def health(
        self,
        key: str,
        *,
        markers: list[str],
        url: str | None = None,
        login_url_hint: str | None = None,
    ) -> SessionHealth:
        """在**已持活会话内部**探活（不新开 context——这是本类的核心价值）。

        markers:          登录态特征词（命中任一 → 视为已登录）
        url:              要访问的地址；None → 用会话当前页面
        login_url_hint:   URL 里出现该子串 → 判定跳了登录页

        未知 key / 会话已死都返回 ``ok=False``（探活是只读动作，不顺手重启）。
        """
        with self._lock:
            session = self._sessions.get(key)
        if session is None:
            return SessionHealth(ok=False, reason=f"未知会话: {key!r}")
        return session.health(
            markers=markers,
            url=url,
            login_url_hint=login_url_hint,
        )


# ---------------------------------------------------------------------------
# 会话保持时刻表
# ---------------------------------------------------------------------------


def _zone(tz: str) -> ZoneInfo:
    """解析 IANA 时区；非法值转成带说明的 ValueError。"""
    try:
        return ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"未知时区: {tz}") from exc


def _clock_minutes(value: str) -> int:
    """把 ``"HH:MM"`` 解析成「当日第几分钟」（0-1439）。"""
    text = str(value).strip()
    parts = text.split(":")
    if len(parts) != 2:
        raise ValueError(f"时间格式应为 HH:MM，收到: {value!r}")
    try:
        hour = int(parts[0])
        minute = int(parts[1])
    except (TypeError, ValueError) as exc:
        raise ValueError(f"时间格式应为 HH:MM，收到: {value!r}") from exc
    if not 0 <= hour <= 23:
        raise ValueError(f"小时必须在 0-23，收到: {value!r}")
    if not 0 <= minute <= 59:
        raise ValueError(f"分钟必须在 0-59，收到: {value!r}")
    return hour * 60 + minute


def _in_quiet(minute_of_day: float, start_min: int, end_min: int) -> bool:
    """本地「当日分钟」是否落在静默段内（左闭右开，支持跨零点）。"""
    if start_min == end_min:
        # 起止相同视为「没有静默段」，与「整天静默」相比更符合直觉。
        return False
    if start_min < end_min:
        return start_min <= minute_of_day < end_min
    return minute_of_day >= start_min or minute_of_day < end_min


def _next_quiet_end(ts: float, start_min: int, end_min: int, zone: ZoneInfo) -> float:
    """静默段内的时间点顺延到该段结束（下一次允许活动的起点）。"""
    local = datetime.fromtimestamp(ts, zone)
    hour, minute = divmod(end_min, 60)
    target = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target.timestamp() <= ts:
        # 今天的结束点已经过去（跨零点的静默段）→ 顺延到明天。
        target += timedelta(days=1)
    return target.timestamp()


def _avoid_quiet(
    ts: float,
    start_min: int,
    end_min: int,
    zone: ZoneInfo,
    rng,
    interval_s: float,
) -> float:
    """把落在静默段内的时刻推到段外，并留一小段随机延迟。

    延迟的意义：所有人都 08:00:00 整点上线，本身就是一个机械信号。
    """
    local = datetime.fromtimestamp(ts, zone)
    minute_of_day = local.hour * 60 + local.minute + local.second / 60.0
    if not _in_quiet(minute_of_day, start_min, end_min):
        return ts

    pushed = _next_quiet_end(ts, start_min, end_min, zone)
    margin = min(_QUIET_MARGIN_MAX_S, max(_QUIET_MARGIN_MIN_S, interval_s * 0.1))
    return pushed + rng.uniform(0.0, margin)


def keepalive_schedule(
    *,
    count: int = 8,
    start_at: float | None = None,
    interval_s: float = 10800.0,  # 3 小时
    jitter_fraction: float = 0.15,  # ±15%
    quiet_hours: tuple[str, str] = ("23:00", "08:00"),
    tz: str = "Asia/Shanghai",
    seed: int | None = None,
) -> list[float]:
    """生成会话保持时刻表（Unix 时间戳，升序）。

    与 :func:`probe_schedule` 的区别：
      probe_schedule    = 探活通道节拍（分钟~小时级，用于判死活）
      keepalive_schedule = 养号节拍（小时级，用于维持会话活跃）

    ``quiet_hours`` 内不排（夜间人不活动，半夜访问本身是信号）。落在静默段
    内的节拍顺延到段结束后，并加 0~30 分钟的随机延迟，避免整点打卡。

    参数校验：count>=1 / interval_s>0 / 0<=jitter_fraction<=0.5，
    违反 → ValueError。``quiet_hours`` 形如 ``("23:00", "08:00")``，
    左闭右开、支持跨零点；起止相同表示没有静默段。

    ``start_at`` 为 None 时取当前墙上时钟；给定时必须为 Unix 时间戳。
    ``seed`` 固定则结果可复现（不扰动全局 ``random``）。
    """
    if not isinstance(count, int) or isinstance(count, bool):
        raise TypeError(f"count 必须是整数，收到: {count!r}")
    if count < 1:
        raise ValueError(f"count 必须 >= 1，收到: {count!r}")
    if not isinstance(interval_s, (int, float)) or isinstance(interval_s, bool):
        raise TypeError(f"interval_s 必须是数字，收到: {interval_s!r}")
    if interval_s <= 0:
        raise ValueError(f"interval_s 必须 > 0，收到: {interval_s!r}")
    if not isinstance(jitter_fraction, (int, float)) or isinstance(
        jitter_fraction, bool
    ):
        raise TypeError(f"jitter_fraction 必须是数字，收到: {jitter_fraction!r}")
    if not 0.0 <= jitter_fraction <= 0.5:
        raise ValueError(f"jitter_fraction 必须在 [0, 0.5]，收到: {jitter_fraction!r}")

    if not isinstance(quiet_hours, (tuple, list)) or len(quiet_hours) != 2:
        raise ValueError(f"quiet_hours 必须是 (开始, 结束)，收到: {quiet_hours!r}")
    quiet_start = _clock_minutes(quiet_hours[0])
    quiet_end = _clock_minutes(quiet_hours[1])
    zone = _zone(tz)

    if start_at is None:
        start_ts = time.time()
    else:
        if not isinstance(start_at, (int, float)) or isinstance(start_at, bool):
            raise TypeError(f"start_at 必须是 Unix 时间戳，收到: {start_at!r}")
        start_ts = float(start_at)
    if start_ts < 0:
        raise ValueError(f"start_at 不能为负，收到: {start_at!r}")

    # 独立随机源：传 seed 时不碰全局 random（与 probe_schedule 一致）。
    rng = random if seed is None else random.Random(seed)
    jitter_s = float(interval_s) * float(jitter_fraction)
    interval = float(interval_s)

    schedule: list[float] = []
    cursor = start_ts
    for _ in range(count):
        candidate = cursor + interval + rng.uniform(-jitter_s, jitter_s)
        # 抖动不能把时刻推到起点之前（否则首项可能「早于现在」）。
        candidate = max(candidate, start_ts)
        candidate = _avoid_quiet(candidate, quiet_start, quiet_end, zone, rng, interval)
        # 兜底升序：理论上不可达（间隔按 (1-jitter) 仍为正），防御浮点边界。
        if schedule and candidate <= schedule[-1]:
            candidate = schedule[-1] + max(1.0, interval * 0.05)
            candidate = _avoid_quiet(
                candidate, quiet_start, quiet_end, zone, rng, interval
            )
        schedule.append(candidate)
        cursor = candidate

    return schedule
