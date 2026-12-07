"""持久 profile 浏览器会话 —— 登录态跨进程保留的通用浏览器管理器。

为什么需要它：
    ``core/render.py`` 每次请求 launch → close，适合「抓一个 URL 就完事」，
    但每次都要重新注入 cookie；需要登录的站因此既慢又容易被风控盯上。
    本模块用 ``launch_persistent_context(user_data_dir=...)`` 复用 profile，
    cookie / localStorage 落盘，下一个进程启动时直接是已登录状态。

为什么默认 ``headless=False``：
    实测多数需要登录的站能识别 headless / 无头特征并返回 ``about:blank``；
    把有头窗口移出屏幕同样会被「窗口不可见」检测命中。正确做法是在 Xvfb
    虚拟屏里跑**有头**浏览器（见 :func:`ensure_display` 的提示）。

为什么 import 要延迟：
    playwright 是可选依赖（``pip install briefnexus[render]``）。若本模块在
    顶层 import 它，没装渲染依赖的环境连 ``import briefnexus`` 都会失败，
    所以只在 :meth:`PersistentBrowser.start` 里 import。

分层边界：
    这里只做站点无关的机制：持久 profile、cookie 注入/导出、stealth 注入、
    Xvfb 适配。用哪个 UA、访问哪个 URL、判定哪些 cookie 名、凭证存哪，
    都属于应用层（RC），不要往这里加。

用法::

    from briefnexus.antiblock import PersistentBrowser

    with PersistentBrowser("/var/lib/me/profile") as browser:
        browser.inject_cookies(cookies)    # cookie 内容由应用层决定
        result = browser.visit(url)        # 访问哪个 URL 由应用层决定
        if browser.has_cookies(names):     # 判定哪些 cookie 名由应用层决定
            ...                            # 应用层自己判定登录态

失败语义：
    除构造参数错误外，任何方法都不抛异常 —— 采集器协议要求采集过程绝不
    因浏览器问题中断。``start()`` 失败时 :attr:`_error` 有值；``visit()``
    失败时返回带 ``error`` 的 :class:`PageResult`；cookie 方法失败返回
    ``0`` / ``[]``。
"""
from __future__ import annotations

import dataclasses
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path

# stealth 只产出参数与 JS 字符串，本身不 import playwright，可以顶层复用。
# _GPU_INTEL_LINUX 是模块私有常量：Linux 自洽身份需要与平台匹配的 GPU 字符串，
# 这里直接复用而不是在 browser.py 里再抄一份（抄两份早晚会改漏一处）。
from briefnexus.antiblock.stealth import (
    _GPU_INTEL_LINUX,
    StealthProfile,
    apply_context_options,
    apply_launch_args,
    build_stealth_js,
)
from briefnexus.antiblock.useragent import platform_of

logger = logging.getLogger("briefnexus.antiblock.browser")

# 记录一个页面兜底用：持久 context 里复用同一个标签页，避免每次 visit 都
# 新开标签把 profile 越开越肥。


@dataclass
class PageResult:
    """一次导航的结果。

    ``error`` 非空即视为失败；其余字段即使失败也尽量填（部分加载的 DOM 仍
    有诊断价值）。``status`` 拿不到时为 0，因为重定向 / 连接失败时 playwright
    可能不返回 Response 对象。
    """

    url: str  # 最终 URL（可能有重定向）
    title: str
    text: str  # body 可见文字
    html: str  # 完整 HTML
    status: int  # HTTP 状态（拿不到为 0）
    elapsed_s: float
    error: str = ""  # 非空表示失败

    @property
    def ok(self) -> bool:
        """成功与否只看 error：反爬返回空白页不算异常，由调用方看 text 判定。"""
        return not self.error


def launch_args_default() -> list[str]:
    """默认启动参数（反检测 + 容器友好）。

    反检测部分直接复用 stealth 的 :func:`apply_launch_args`，
    避免两处维护 ``--disable-blink-features=AutomationControlled`` 这类参数。
    容器相关：``/dev/shm`` 往往很小、进程常以 root 运行，不加 ``--no-sandbox``
    会直接起不来。窗口固定到 (0,0)：移到屏幕外会被「不可见窗口」检测命中，
    这正是本模块默认 headless=False 却仍要显式给窗口位置的原因。
    """
    return [
        *apply_launch_args(),  # 已含 --disable-blink-features / --disable-dev-shm-usage
        "--no-sandbox",
        "--disable-setuid-sandbox",
        "--window-size=1920,1080",
        "--window-position=0,0",
    ]


def ensure_display() -> tuple[bool, str]:
    """检查 DISPLAY 是否可用。返回 ``(可用, 说明)``。

    只检查环境变量而不真正连 X server：连不上时再报错已经太晚，而这里
    的目的是在启动浏览器**之前**给出可操作提示。无 DISPLAY 时提示用
    ``xvfb-run``，因为把窗口移出屏幕或直接 headless 都会被常见风控识别。
    """
    display = (os.environ.get("DISPLAY") or "").strip()
    if display:
        return True, f"DISPLAY={display}（检测到 X 显示，可直接跑有头浏览器）"
    return False, (
        "未检测到 DISPLAY：headless=True 会被多数需登录的站识别并返回空白页，"
        "把窗口移出屏幕也会被「不可见窗口」检测命中。"
        '请用虚拟屏运行，例如：xvfb-run -a --server-args="-screen 0 1920x1080x24" '
        "python your_script.py；或先启动 Xvfb 再 export DISPLAY=:99。"
    )


def _languages_for(locale: str) -> list[str]:
    """由 locale 推导 navigator.languages，保证首项就是 locale。

    真实浏览器的 ``navigator.languages`` 与 ``Accept-Language`` 同源；两者
    对不上（请求头 en-US、JS 报 zh-CN）是经典破绽，所以这里统一生成。
    """
    locale = (locale or "zh-CN").strip() or "zh-CN"
    primary = locale.split("-")[0]
    languages = [locale]
    if primary and primary != locale:
        languages.append(primary)
    if "en" not in languages:
        languages.append("en")
    return languages


def _expires_int(value) -> int:
    """cookie 过期时间归一为 unix 秒；session cookie（playwright 给 -1）保持 -1。"""
    try:
        expires = int(value)
    except (TypeError, ValueError):
        return -1
    return expires if expires >= 0 else -1


def _domain_matches(domain: str, domain_filter: str) -> bool:
    """域名过滤：精确匹配或子域匹配。

    过滤值应命中同名域及其所有子域，但**不能**命中只是后缀相同的形似域
    —— 用 ``in`` 判断会把形似域误放行，登录态判定就可能被错误的 cookie
    带偏。
    """
    target = (domain or "").lstrip(".").lower()
    expected = (domain_filter or "").lstrip(".").lower()
    if not target or not expected:
        return False
    return target == expected or target.endswith("." + expected)


def _to_int(value) -> int:
    """状态码归一化：拿不到 / 非法值一律 0。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


class PersistentBrowser:
    """持久 profile 浏览器会话（Xvfb 友好）。

    与 ``core/render.py`` 的区别：
        render.py           每次 launch → close，无状态，适合单次抓取
        PersistentBrowser   复用 profile，登录态跨进程保留，适合需登录的站
    """

    def __init__(
        self,
        profile_dir: str | Path,
        *,
        user_agent: str | None = None,
        locale: str = "zh-CN",
        timezone_id: str = "Asia/Shanghai",
        viewport: tuple[int, int] = (1920, 1080),
        headless: bool = False,  # ⚠️ 默认 False：headless 会被检测
        stealth: bool = True,  # 是否注入反检测脚本
        launch_args: list[str] | None = None,
        timeout_s: float = 60.0,
        accept_downloads: bool = False,  # 需要浏览器自己下载文件时置 True
    ):
        # 唯一允许抛异常的地方：没有落盘目录就谈不上「持久 profile」。
        if profile_dir is None or not str(profile_dir).strip():
            raise ValueError("profile_dir 不能为空：持久 profile 需要一个落盘目录")

        self.profile_dir: Path = Path(profile_dir)
        self.user_agent = user_agent
        self.locale = locale or "zh-CN"
        self.timezone_id = timezone_id or "Asia/Shanghai"
        self.viewport = tuple(viewport)
        self.headless = bool(headless)
        self.stealth = bool(stealth)
        # 拷贝调用方的列表：之后外部改它不能影响正在使用的浏览器参数。
        self.launch_args = (
            list(launch_args) if launch_args is not None else launch_args_default()
        )
        self.timeout_s = float(timeout_s)
        self.accept_downloads = bool(accept_downloads)

        self._playwright = None
        self._context = None
        self._page = None
        self._started = False
        self._error = ""

        if self.headless:
            logger.warning(
                "headless=True：多数需登录的站会检测到并拒绝渲染，"
                "建议用 Xvfb 虚拟屏跑有头浏览器（见 ensure_display 的提示）"
            )

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    def start(self) -> PersistentBrowser:
        """启动浏览器与 context。重复调用是幂等的。

        失败不抛异常：``_error`` 记录原因并返回自身，调用方通过后续方法的
        空返回值感知失败。``sync_playwright().start()`` 若在 launch 之前
        成功、launch 却失败，必须立刻 stop，否则会留下僵尸 driver 进程。
        """
        if self._started:
            return self

        try:
            self.profile_dir.mkdir(parents=True, exist_ok=True)
        except Exception as e:  # 权限/路径非法都归一为 error，不向上抛
            logger.error("创建 profile 目录失败(%s): %s", self.profile_dir, e)
            self._error = f"profile 目录不可用: {e}"
            return self

        try:
            # 延迟 import：没装 playwright 时不能让 import briefnexus 失败。
            from playwright.sync_api import sync_playwright
        except ImportError as e:
            logger.error("需要 playwright：%s", e)
            self._error = "playwright 未安装"
            return self

        try:
            profile = self._stealth_profile() if self.stealth else None
            options = (
                apply_context_options(profile)
                if profile is not None
                else self._plain_context_options()
            )
            self._playwright = sync_playwright().start()
            # 关键：persistent context 而不是 launch() + new_context()，
            # cookie / localStorage 才会写回 profile_dir。
            self._context = self._playwright.chromium.launch_persistent_context(
                str(self.profile_dir),
                headless=self.headless,
                args=list(self.launch_args),
                **options,
            )
            if profile is not None:
                # context 级注入：之后创建的每个页面自动生效。必须在任何
                # goto 之前做，页面加载完再注入指纹早被读走了。
                self._context.add_init_script(script=build_stealth_js(profile))
            self._started = True
            self._error = ""
        except Exception as e:  # launch / 参数 / 注入脚本失败都不外抛
            logger.error("浏览器启动失败: %s", e)
            self._error = f"浏览器启动失败: {e}"
            self._safe_stop()
        return self

    def close(self) -> None:
        """关闭并落盘 profile（cookie 会写回磁盘）。幂等。"""
        if self._context is None and self._playwright is None:
            self._started = False
            self._page = None
            return
        self._safe_stop()

    def __enter__(self) -> PersistentBrowser:  # noqa: PYI034 — 需兼容 py3.10，无 typing.Self
        # 用 with 就是「我要一个可用浏览器」：进入时启动，失败也返回自身，
        # 后续方法给出空结果，不让 with 体因 ImportError 崩掉。
        self.start()
        return self

    def __exit__(self, *exc) -> None:
        # 无论 with 体成功还是抛异常都走这里，保证 chrome 进程被回收。
        self.close()

    def _safe_stop(self) -> None:
        """关闭 context + playwright，任何一步失败都继续下一步。

        先把引用置空再关闭，保证重复调用不会把同一个对象关两次；context
        关闭失败也要 stop playwright，否则 driver 会残留。
        """
        context, playwright = self._context, self._playwright
        self._context = None
        self._playwright = None
        self._page = None
        self._started = False

        if context is not None:
            try:
                context.close()  # persistent context 关闭时会落盘 profile
            except Exception as e:
                logger.error("关闭浏览器 context 失败: %s", e)
        if playwright is not None:
            try:
                playwright.stop()
            except Exception as e:
                logger.error("停止 playwright 失败: %s", e)

    # ------------------------------------------------------------------
    # cookie
    # ------------------------------------------------------------------

    def inject_cookies(self, cookies: list[dict]) -> int:
        """注入 cookie（playwright add_cookies 格式）。返回成功条数。

        逐条注入而不是整批：不同源的 cookie 域可能不匹配，整批提交会一条
        失败全批回滚。失败条目跳过并记日志，不中断后续条目；日志只写
        name/domain/异常类型，不 echo 异常原文（可能带 cookie 值）。
        """
        if not cookies:
            return 0
        self.start()
        if self._context is None:
            logger.error("注入 cookie 失败：浏览器未启动(%s)", self._error or "未知原因")
            return 0

        added = 0
        for cookie in cookies:
            if not isinstance(cookie, dict) or not cookie.get("name"):
                logger.warning("跳过非法 cookie 条目（非 dict 或缺 name）")
                continue
            try:
                self._context.add_cookies([cookie])
                added += 1
            except Exception as e:
                logger.warning(
                    "cookie 注入失败已跳过: name=%r domain=%r 原因=%s",
                    cookie.get("name"),
                    cookie.get("domain"),
                    type(e).__name__,
                )
        return added

    def export_cookies(self, domain_filter: str | None = None) -> list[dict]:
        """导出当前 cookie。``domain_filter`` 为空则全导。

        返回归一化格式（含 ``expires``，unix 秒，session cookie 为 -1）：
        ``[{"name","value","domain","path","expires","httpOnly","secure"}]``。
        playwright 的 ``context.cookies()`` 本来就带这些字段，这里只做裁剪与
        类型归一，绝不丢 ``expires`` —— 应用层要靠它判断登录态是否快过期。
        """
        self.start()
        if self._context is None:
            logger.error("导出 cookie 失败：浏览器未启动(%s)", self._error or "未知原因")
            return []

        try:
            raw = self._context.cookies() or []
        except Exception as e:
            logger.error("导出 cookie 失败: %s", e)
            return []

        exported: list[dict] = []
        for cookie in raw:
            if not isinstance(cookie, dict):
                continue
            domain = cookie.get("domain") or ""
            if domain_filter and not _domain_matches(domain, domain_filter):
                continue
            exported.append(
                {
                    "name": cookie.get("name", ""),
                    "value": cookie.get("value", ""),
                    "domain": domain,
                    "path": cookie.get("path", "/"),
                    "expires": _expires_int(cookie.get("expires", -1)),
                    "httpOnly": bool(cookie.get("httpOnly", False)),
                    "secure": bool(cookie.get("secure", False)),
                }
            )
        return exported

    def has_cookies(self, names: list[str], domain_filter: str | None = None) -> bool:
        """是否同时包含指定的全部 cookie 名（用于判定登录态）。

        空列表返回 False：调用方没给判定依据时，不应误报「已登录」。
        """
        wanted = {str(name) for name in (names or []) if name}
        if not wanted:
            return False
        present = {cookie["name"] for cookie in self.export_cookies(domain_filter)}
        return wanted <= present

    # ------------------------------------------------------------------
    # 导航
    # ------------------------------------------------------------------

    def visit(
        self, url: str, *, wait_s: float = 5.0, wait_until: str = "load"
    ) -> PageResult:
        """访问 URL 并返回页面结果。

        ``wait_s`` 是导航完成后的额外等待（给前端渲染/接口请求留时间）；
        导航本身的硬超时由构造参数 ``timeout_s`` 控制。导航失败也尽量抓取
        已加载的 DOM：部分刷新出来的内容对排查反爬仍有价值。
        """
        started_at = time.monotonic()
        self.start()
        if self._context is None:
            return PageResult(
                url=url,
                title="",
                text="",
                html="",
                status=0,
                elapsed_s=round(time.monotonic() - started_at, 3),
                error=self._error or "浏览器未启动",
            )

        page = None
        status = 0
        error = ""
        try:
            page = self._current_page()
            response = page.goto(
                url, timeout=int(self.timeout_s * 1000), wait_until=wait_until
            )
            if response is not None:
                status = _to_int(getattr(response, "status", 0))
            if wait_s and wait_s > 0:
                page.wait_for_timeout(int(wait_s * 1000))
        except Exception as e:
            # 导航异常不抛出：返回带 error 的 PageResult，由采集器决定降级。
            logger.error("访问失败 %s: %s", url, e)
            error = f"导航失败: {type(e).__name__}: {e}"

        title, text, html, final_url = "", "", "", url
        if page is not None:
            # 每项单独 try：某一项取不到（例如无 body）不影响其它项。
            try:
                final_url = page.url or url
            except Exception:
                final_url = url
            try:
                title = page.title() or ""
            except Exception:
                title = ""
            try:
                html = page.content() or ""
            except Exception:
                html = ""
            try:
                text = page.inner_text("body")
            except Exception:
                try:
                    text = page.evaluate(
                        "document.body ? document.body.innerText : ''"
                    ) or ""
                except Exception:
                    text = ""

        if not str(html).strip() and not error:
            error = "页面内容为空"

        return PageResult(
            url=final_url,
            title=title,
            text=text or "",
            html=html or "",
            status=status,
            elapsed_s=round(time.monotonic() - started_at, 3),
            error=error,
        )

    def evaluate(self, js: str):
        """在当前页执行 JS（调试用）。失败返回 None，不抛异常。"""
        self.start()
        if self._context is None:
            logger.error("evaluate 失败：浏览器未启动(%s)", self._error or "未知原因")
            return None
        try:
            return self._current_page().evaluate(js)
        except Exception as e:
            logger.error("evaluate 失败: %s", e)
            return None

    # ------------------------------------------------------------------
    # 内部：profile / page 管理
    # ------------------------------------------------------------------

    def _base_profile(self) -> StealthProfile:
        """选一个与目标平台自洽的基础身份，再由调用方覆盖可变字段。

        为什么按 UA 而不是只按 locale 选：profile 的 platform / GPU 必须与 UA
        的系统一致，否则「UA 是 Windows、navigator.platform 报 Linux」这种
        矛盾本身就是一条可疑特征。
        """
        if self.user_agent:
            os_name = platform_of(self.user_agent)
            if os_name == "macOS":
                return StealthProfile.macos_en()
            if os_name in ("Linux", "Android", "iOS"):
                # stealth 没有公开的 Linux 工厂；用完整 Windows 身份作底再
                # 换成 Linux 自洽的 platform / GPU。GPU 字符串复用 stealth 常量。
                return dataclasses.replace(
                    StealthProfile.windows_zh(),
                    platform="Linux x86_64",
                    gpu_vendor=_GPU_INTEL_LINUX[0],
                    gpu_renderer=_GPU_INTEL_LINUX[1],
                    screen=(1920, 1080),
                    device_scale_factor=1.0,
                )
            return StealthProfile.windows_zh()

        if self.locale.lower().startswith("zh"):
            return StealthProfile.windows_zh()
        return StealthProfile.macos_en()

    def _stealth_profile(self) -> StealthProfile:
        """把构造参数合并进一份自洽 profile（调用方给的 user_agent 优先）。"""
        base = self._base_profile()
        return dataclasses.replace(
            base,
            user_agent=self.user_agent or base.user_agent,
            locale=self.locale,
            timezone_id=self.timezone_id,
            languages=_languages_for(self.locale),
            viewport=tuple(self.viewport),
        )

    def _plain_context_options(self) -> dict:
        """stealth=False 时仍尊重构造参数，只是不注入反检测脚本。"""
        options = {
            "locale": self.locale,
            "timezone_id": self.timezone_id,
            "viewport": {
                "width": int(self.viewport[0]),
                "height": int(self.viewport[1]),
            },
            "screen": {
                "width": int(self.viewport[0]),
                "height": int(self.viewport[1]),
            },
            "device_scale_factor": 1.0,
            "accept_downloads": self.accept_downloads,
        }
        if self.user_agent:
            options["user_agent"] = self.user_agent
        return options

    def _current_page(self):
        """复用同一个标签页；已关闭或不存在时再取/新建。"""
        page = self._page
        if page is not None:
            try:
                if not page.is_closed():
                    return page
            except Exception as e:
                # 页面对象处于异常状态时退回 context.pages 重新取，不让 visit 崩
                logger.debug("检查页面是否关闭失败，回退到 context.pages: %s", e)
        pages = getattr(self._context, "pages", None) or []
        page = pages[0] if pages else self._context.new_page()
        self._page = page
        return page
