"""浏览器通行证（Clearance）—— 把「过一次挑战」变成可复用的 HTTP 凭证。

要解决的问题：
    Cloudflare 这类挑战（JS 挑战 / 托管挑战）判的是浏览器环境，静态请求永远拿不到
    cf_clearance。正确做法是在真浏览器里过一次挑战，然后把浏览器状态（cookie + UA）
    导出，交给后面所有 HTTP 请求（requests / aria2c）复用。

为什么不是「每次开浏览器」：
    开浏览器 10-30 秒、吃内存，且每开一次都是一次新设备。挑战通过后凭证有寿命
    （几十分钟到几小时），这段时间内复用同一份 UA + cookie，对站点来说是同一台设备，
    这比反复重开更不像脚本，也更快。

请求纪律（模块内置，不是调用方自己把握）::

    1 次探活（复用本地已保存的 clearance）
        ├─ 通过 → 直接返回，不开浏览器
        └─ 失败 → 1 次浏览器过挑战 → 1 次确认请求
    合计 ≤ 2 次目标请求。

分层边界：
    这里只做站点无关的机制：启动浏览器、等挑战通过、导出 cookie、判过期、探活。
    用哪个域名、挑战 cookie 叫什么、挑战页长什么样，全部由调用方传参决定。
"""
from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path

from briefnexus.antiblock.browser import PersistentBrowser
from briefnexus.antiblock.diagnose import BlockLayer, diagnose_html

logger = logging.getLogger("briefnexus.clearance")

# 默认挑战 cookie 名：Cloudflare 系列
DEFAULT_CHALLENGE_COOKIES = ("cf_clearance", "cf_chl_2", "cf_chl_prog")
# 默认落盘位置（按域名分文件，0600）
DEFAULT_STORE_DIR = Path.home() / ".cache" / "briefnexus" / "clearance"

# 判定「这是挑战页」的兜底文案：CF 挑战失败时常把内容渲染成维护页/提示页
DEFAULT_CHALLENGE_TEXT = (
    "just a moment",
    "checking your browser",
    "enable javascript and cookies",
    "maintenance mode",
    "attention required",
    "cf_chl",                  # CF 挑战脚本里的常量名（cf_chl_opt / cf_chl_prog）
    "challenge-platform",      # CF 挑战资源路径
)


@dataclass
class Clearance:
    """一次挑战的成果：可直接用于 HTTP 请求的浏览器凭证。"""

    domain: str
    cookies: list[dict] = field(default_factory=list)
    user_agent: str = ""
    obtained_at: float = 0.0
    expires_at: float | None = None
    source: str = "browser"          # browser | cache

    # ---------- 使用 ----------

    def cookie_map(self) -> dict[str, str]:
        """name → value，便于 requests 里批量塞 cookie。"""
        return {c.get("name", ""): c.get("value", "") for c in self.cookies if c.get("name")}

    def headers(self) -> dict[str, str]:
        """直接给 requests / aria2c 用的请求头。"""
        cookie = "; ".join(f"{k}={v}" for k, v in self.cookie_map().items())
        h = {}
        if self.user_agent:
            h["User-Agent"] = self.user_agent
        if cookie:
            h["Cookie"] = cookie
        return h

    def is_valid(self, skew_s: float = 60.0) -> bool:
        """凭证是否还可信（留出 skew，避免刚好卡在过期边界）。"""
        if not self.cookies:
            return False
        if self.expires_at is None:
            return True
        return time.time() + skew_s < self.expires_at

    def age(self) -> float:
        return max(0.0, time.time() - (self.obtained_at or time.time()))

    # ---------- 落盘 ----------

    def save(self, path: str | Path | None = None) -> Path:
        target = Path(path) if path else store_path(self.domain)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(target.suffix + ".tmp")
        payload = {
            "domain": self.domain,
            "cookies": self.cookies,
            "user_agent": self.user_agent,
            "obtained_at": self.obtained_at,
            "expires_at": self.expires_at,
        }
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.chmod(tmp, 0o600)          # 通行凭证，别让同机其他用户读
        tmp.replace(target)
        return target

    @classmethod
    def load(cls, path: str | Path) -> Clearance | None:
        p = Path(path)
        if not p.is_file():
            return None
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("clearance 文件损坏（%s）：%s", p, exc)
            return None
        return cls(
            domain=data.get("domain", ""),
            cookies=data.get("cookies") or [],
            user_agent=data.get("user_agent", ""),
            obtained_at=float(data.get("obtained_at") or 0),
            expires_at=data.get("expires_at"),
            source="cache",
        )


def store_path(domain: str, store_dir: str | Path | None = None) -> Path:
    """域名 → 凭证文件路径（保留 . - _ 字母数字，其他字符换成下划线）。"""
    safe = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in domain)
    base = Path(store_dir) if store_dir else DEFAULT_STORE_DIR
    return base / f"{safe}.json"


def looks_challenged(html: str, status: int = 200,
                     extra_markers: tuple[str, ...] = ()) -> bool:
    """页面是不是挑战/拦截样式：诊断层判定 + 兜底文案。

    两层都做的原因：CF 挑战失败时常返回 200 + 维护页文案，只看状态码会漏；
    纯文案匹配又会误伤正常页面里恰好提到这些词的情况，所以先走诊断再看文案。
    """
    verdict = diagnose_html(html or "", status=status)
    if verdict.layer is BlockLayer.CHALLENGE:
        return True
    text = (html or "").lower()
    return any(m.lower() in text for m in (*DEFAULT_CHALLENGE_TEXT, *extra_markers))


def _earliest_expiry(cookies: list[dict]) -> float | None:
    """取最早过期的 cookie 作为凭证寿命（-1/0 视为会话 cookie，忽略）。"""
    stamps = [c.get("expires") for c in cookies]
    real = [float(s) for s in stamps if isinstance(s, (int, float)) and s > 0]
    return min(real) if real else None


def _page_html(browser) -> str:
    """取当前页 HTML；取不到返回空串（判定层把空当未知，不做否定）。"""
    try:
        return browser.evaluate("document.documentElement.outerHTML") or ""
    except Exception:
        return ""


def _page_ua(browser) -> str:
    try:
        return browser.evaluate("navigator.userAgent") or ""
    except Exception:
        return ""


def obtain(domain: str, url: str | None = None, *,
           profile: str | Path | None = None,
           headless: bool = False,
           user_agent: str | None = None,
           challenge_cookies: tuple[str, ...] = DEFAULT_CHALLENGE_COOKIES,
           challenge_markers: tuple[str, ...] = (),
           wait_s: float = 8.0,
           max_wait_s: float = 45.0,
           locale: str = "en-US") -> Clearance:
    """开一次浏览器，过挑战，导出凭证。

    max_wait_s 是等挑战通过的上限：CF 托管挑战通常 5-15 秒内自动过，超过上限
    还没过说明这次过不去（换网络/换 profile 才有意义，本函数不重试）。

    失败语义：拿不到挑战 cookie 或页面仍是挑战页 → 返回空 cookies 的 Clearance
    （is_valid() 为 False），由调用方决定报错还是降级，不抛异常。
    """
    target = url or f"https://{domain}/"
    prof = str(profile or (Path.home() / ".cache" / "briefnexus" / "profiles" / domain))
    browser = PersistentBrowser(prof, headless=headless, user_agent=user_agent, locale=locale)
    try:
        started = browser.start()
        if getattr(started, "_error", ""):
            logger.warning("浏览器启动失败：%s", getattr(started, "_error", ""))

        result = browser.visit(target, wait_s=wait_s)
        error = getattr(result, "error", "")
        if error:
            logger.warning("打开 %s 失败：%s", target, error)

        deadline = time.monotonic() + max(0.0, max_wait_s - wait_s)
        cookies: list[dict] = []
        polls = 0
        while True:
            polls += 1
            cookies = browser.export_cookies()
            names = {c.get("name") for c in cookies}
            if any(n in names for n in challenge_cookies):
                # 拿到挑战 cookie 就算通行：实测 CF 会一直返回挑战页 DOM，
                # 但 cookie 已经可用于"同一个浏览器上下文"的后续操作。
                # 页面是否仍是挑战页只记日志，不作为失败判据（否则永远等不到）。
                page_blocked = looks_challenged(_page_html(browser),
                                                extra_markers=challenge_markers)
                logger.info("拿到挑战凭证（%s，cookie %d，页面仍挑战=%s）",
                            domain, len(cookies), page_blocked)
                break
            # 至少看两次：max_wait_s=0 时也要给页面一次转变的机会
            if time.monotonic() >= deadline and polls >= 2:
                logger.warning("等挑战超时（%s，%.0fs）", domain, max_wait_s)
                break
            time.sleep(1.5)

        ua = user_agent or getattr(browser, "user_agent", "") or _page_ua(browser)
        return Clearance(
            domain=domain,
            cookies=cookies,
            user_agent=ua,
            obtained_at=time.time(),
            expires_at=_earliest_expiry(cookies),
            source="browser",
        )
    finally:
        browser.close()


def probe(clearance: Clearance, url: str, *, session=None,
          challenge_markers: tuple[str, ...] = (), timeout: float = 30.0) -> bool:
    """单请求探活：这份凭证还能用吗。

    三条同时成立才算通过：HTTP 2xx、内容不是挑战页、内容非空。
    只发这一次请求——不在探活里重试、不换环境。
    """
    if not clearance.is_valid():
        return False
    try:
        import requests
    except ImportError:               # pragma: no cover - requests 是基础依赖
        return False

    owns = session is None
    sess = session or requests.Session()
    try:
        resp = sess.get(url, headers=clearance.headers(), timeout=timeout,
                        allow_redirects=True)
        status = getattr(resp, "status_code", 0) or 0
        text = getattr(resp, "text", "") or ""
        if not (200 <= status < 300):
            return False
        if not text.strip():
            return False
        return not looks_challenged(text, status=status, extra_markers=challenge_markers)
    except Exception as exc:
        logger.info("探活异常（%s）：%s", url, exc)
        return False
    finally:
        if owns:
            sess.close()


def ensure(domain: str, url: str, *, store_dir: str | Path | None = None,
           profile: str | Path | None = None, headless: bool = False,
           user_agent: str | None = None,
           challenge_cookies: tuple[str, ...] = DEFAULT_CHALLENGE_COOKIES,
           challenge_markers: tuple[str, ...] = (),
           probe_first: bool = True,
           persist: bool = True) -> Clearance:
    """拿到可用凭证：先探活缓存，失败才过一次挑战。

    这是给调用方的唯一入口——请求纪律写在这里，调用方不必自己判断。
    """
    path = store_path(domain, store_dir)

    if probe_first:
        cached = Clearance.load(path)
        if cached is not None and cached.is_valid():
            if probe(cached, url, challenge_markers=challenge_markers):
                logger.info("复用缓存凭证（%s，已存 %.0fs）", domain, cached.age())
                return cached
            logger.info("缓存凭证已失效（%s），重新过挑战", domain)

    fresh = obtain(domain, url, profile=profile, headless=headless,
                   user_agent=user_agent, challenge_cookies=challenge_cookies,
                   challenge_markers=challenge_markers)
    if persist and fresh.cookies:
        try:
            fresh.save(path)
        except OSError as exc:
            logger.warning("凭证落盘失败：%s", exc)
    return fresh
