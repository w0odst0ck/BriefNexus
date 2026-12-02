"""UA 池 + 与 Chrome 版本一致的 Client Hints。

用途：
    反爬检测里最便宜的一条规则是「UA 说是 Chrome 131，Sec-Ch-Ua 却写着 128」。
    所以 UA 和 Sec-Ch-Ua 系列必须由同一份数据推导，不能各写各的。

用法::

    from briefnexus.antiblock import UserAgentPool

    pool = UserAgentPool()
    ua = pool.pick()
    hints = pool.hints_for(ua)      # sec-ch-ua / mobile / platform
    headers = pool.headers()        # UA + hints + Accept 系列，直接塞给 requests

设计取舍：
    - 只内置桌面 Chrome（Windows/macOS/Linux）：移动端 UA 与 Client Hints 的
      对应关系更复杂，且多数采集目标是桌面站点。
    - 非 Chromium 内核的 UA 返回空 hints：给 Firefox/Safari 发 Client Hints
      反而自相矛盾，不如不发。
"""
from __future__ import annotations

import re
import threading

# 真实桌面 Chrome UA。版本号集中在这里，hints_for() 会从同一串 UA 里解析，
# 不存在「UA 和 hints 各写一份、改一处忘另一处」的问题。
DEFAULT_AGENTS = [
    (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36"
    ),
    (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36"
    ),
    (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
]

# 只认 Chrome/Chromium；Edge 等衍生内核的 brand 列表不同，这里不冒充。
_CHROME_RE = re.compile(r"(?:Chrome|Chromium)/(\d+)")
# Not_A Brand 的版本是 Chromium 的 GREASE 值，131~133 都是 24。
_NOT_A_BRAND_VERSION = "24"


def platform_of(ua: str) -> str:
    """从 UA 判断平台，返回 Windows / macOS / Linux / Android / iOS / Unknown。"""
    if "Windows" in ua:
        return "Windows"
    if "Macintosh" in ua or "Mac OS X" in ua:
        return "macOS"
    # Android UA 里同时含 "Linux"，必须先判 Android。
    if "Android" in ua:
        return "Android"
    if "iPhone" in ua or "iPad" in ua:
        return "iOS"
    if "Linux" in ua or "X11" in ua:
        return "Linux"
    return "Unknown"


def is_mobile(ua: str) -> bool:
    """UA 是否移动端（决定 sec-ch-ua-mobile 是 ?1 还是 ?0）。"""
    return any(token in ua for token in ("Mobile", "Android", "iPhone", "iPad"))


class UserAgentPool:
    """UA 池 + 与 Chrome 版本一致的 Client Hints。"""

    def __init__(self, agents: list[str] | None = None, rotate: bool = True):
        candidates = agents if agents else DEFAULT_AGENTS
        cleaned = [a.strip() for a in candidates if isinstance(a, str) and a.strip()]
        # 传入的全是空串/非法值时不至于把池子弄空，退回内置 UA。
        self.agents = tuple(cleaned or DEFAULT_AGENTS)
        self.rotate = bool(rotate)
        self._lock = threading.Lock()
        self._index = 0

    def pick(self) -> str:
        """取一个 UA。

        ``rotate=True`` 时按顺序轮换（确定性、利于复现问题），``rotate=False``
        时永远取第一个。两种模式都由锁保护，多线程下不会越界。
        """
        if not self.rotate:
            return self.agents[0]
        with self._lock:
            ua = self.agents[self._index]
            self._index = (self._index + 1) % len(self.agents)
        return ua

    @staticmethod
    def hints_for(ua: str) -> dict[str, str]:
        """从 UA 推导 Sec-Ch-Ua 系列请求头，保证与 UA 版本一致。

        非 Chromium 内核返回空 dict：Client Hints 是 Chromium 专有机制，
        给别的浏览器发反而暴露「请求头是人工拼的」。
        """
        ua = ua or ""
        match = _CHROME_RE.search(ua)
        if match is None:
            return {}

        major = match.group(1)
        platform = platform_of(ua)
        return {
            "sec-ch-ua": (
                f'"Chromium";v="{major}", '
                f'"Not_A Brand";v="{_NOT_A_BRAND_VERSION}"'
            ),
            "sec-ch-ua-mobile": "?1" if is_mobile(ua) else "?0",
            "sec-ch-ua-platform": f'"{platform}"',
        }

    def headers(self, ua: str | None = None) -> dict[str, str]:
        """完整请求头（UA + hints + Accept 系列）。

        ``ua`` 显式传入时用它（例如 ``rotate=False`` 想锁定首个 UA），否则
        按池子规则取一个。hints 永远从实际使用的那串 UA 推导。
        """
        if ua is None:
            ua = self.pick()
        merged = {
            "User-Agent": ua,
            "Accept": (
                "text/html,application/xhtml+xml,application/xml;q=0.9,"
                "image/avif,image/webp,*/*;q=0.8"
            ),
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            # 不写 br：requests 没装 brotli 时无法解压，会拿到二进制乱码。
            "Accept-Encoding": "gzip, deflate",
            "Upgrade-Insecure-Requests": "1",
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Site": "none",
            "Sec-Fetch-User": "?1",
        }
        merged.update(self.hints_for(ua))
        return merged
