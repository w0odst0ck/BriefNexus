"""会话工厂：一次配好 UA / cookie / 代理 / 请求头，产出 requests.Session。

用途：
    采集器的基类签名是 ``crawl(self, sess)``。把 ``ThrottledSession`` 传进去，
    采集器一行不用改就自动获得「按域名节流 + 429/5xx 重试 + 代理轮换」。

用法::

    from briefnexus.antiblock import SessionFactory

    sf = SessionFactory()                 # 默认 UA 池 + 空代理池 + 1s 节流
    sess = sf.build(cookies={"k": "v"})   # 可直接传给采集器
    resp = sf.get("https://example.com")  # 便捷方法

设计取舍：
    - ``ThrottledSession`` 覆写 ``request()``，所以 ``sess.get/post/head`` 全部
      自动经过节流与重试，不需要调用方改代码。
    - 节流 key 用 URL 的 host：同一站点串行、不同站点并行，正是站点级反爬的
      边界。
    - 代理上报放在 ``finally`` 里而不是 ``except Exception``：既保证异常路径也
      会记账，又不把业务异常吞掉（只记完再原样抛出）。
    - 显式传 ``proxy=`` 时锁死该代理（``fixed_proxy``）；不传则每次请求从池里
      重新 ``pick()``，实现轮换。
"""
from __future__ import annotations

import threading
from urllib.parse import urlparse

import requests

from briefnexus.antiblock.proxy import ProxyPool
from briefnexus.antiblock.retry import RetryPolicy, with_retry
from briefnexus.antiblock.throttle import Throttle
from briefnexus.antiblock.useragent import UserAgentPool


def _host_key(url: str) -> str:
    """从 URL 提取节流 key（host）；相对 URL 退到 default。"""
    try:
        parsed = urlparse(str(url))
    except ValueError:
        return "default"
    return parsed.hostname or parsed.netloc or "default"


class ThrottledSession(requests.Session):
    """带节流 + 重试的 Session（requests.Session 子类，可直接传给采集器）。

    采集器基类签名叫 ``crawl(self, sess)``，把这个实例传进去即可：

    ::

        collector.crawl(ThrottledSession(throttle=Throttle(1.5)))

    线程安全说明：节流/重试/代理池自身的状态都有锁；但 ``requests.Session``
    的 cookie jar 不是线程安全的，跨线程并发建议每线程 ``build()`` 一个
    Session（创建成本很低），或者按站点分片。
    """

    def __init__(
        self,
        throttle: Throttle | None = None,
        retry_policy: RetryPolicy | None = None,
        proxy_pool: ProxyPool | None = None,
        fixed_proxy: str | None = None,
        ua_pool: UserAgentPool | None = None,
    ):
        super().__init__()
        self.throttle = throttle
        self.retry_policy = retry_policy or RetryPolicy()
        self.proxy_pool = proxy_pool
        self.fixed_proxy = fixed_proxy
        # 保留引用，方便采集器临时换 UA；headers 仍以 build 时写入的为准。
        self.ua_pool = ua_pool

    def _pick_proxy(self, kwargs: dict) -> str | None:
        """决定本次请求用不用代理；调用方显式传了 proxies 就尊重它。"""
        if kwargs.get("proxies"):
            return None
        if self.fixed_proxy:
            return self.fixed_proxy
        if self.proxy_pool is not None:
            return self.proxy_pool.pick()
        return None

    def _report_proxy(self, proxy: str, response) -> None:
        """按响应/异常给代理记账；不改变请求本身的成败语义。"""
        if self.proxy_pool is None:
            return
        if response is None:
            self.proxy_pool.report_fail(proxy)
            return
        status = getattr(response, "status_code", None)
        # 429 也记账为失败：这个代理已被限流，短期内不该再用
        if isinstance(status, int) and (status == 429 or status >= 500):
            self.proxy_pool.report_fail(proxy)
        else:
            self.proxy_pool.report_ok(proxy)

    def _backoff_on_429(self, url: str) -> None:
        """429 退让：把该域名的节流间隔翻倍（有上限），不重试。

        重试是升级导火索——风控看到死磕就判定脚本，从「限速」升级到「验证码」。
        退让（降频）反而让风控降级。
        """
        if self.throttle is None:
            return
        try:
            from urllib.parse import urlparse
            host = urlparse(url).netloc or "default"
        except Exception:
            host = "default"
        self.throttle.penalize(host)

    def request(self, method, url, *args, **kwargs):  # type: ignore[override]
        """先节流，再走重试；失败/成功都回报代理健康度。"""
        key = _host_key(url)
        proxy = self._pick_proxy(kwargs)
        if proxy:
            if self.proxy_pool is not None:
                proxies = self.proxy_pool.requests_proxies(proxy)
            else:
                # 直接构造 ThrottledSession 且只给 fixed_proxy 时，池子可能没有，
                # 这里补上 scheme 后自己转成 requests 格式。
                target = proxy if "://" in proxy else f"http://{proxy}"
                proxies = {"http": target, "https": target}
            if proxies:
                kwargs["proxies"] = proxies

        if self.throttle is not None:
            self.throttle.wait(key)

        response = None
        try:
            response = with_retry(
                # 用显式 super(类, self)：零参 super() 在闭包里拿不到 self。
                lambda: super(ThrottledSession, self).request(method, url, *args, **kwargs),
                self.retry_policy,
            )
            # 429 退让（不重试）：降该域名频率，让风控降级而不是升级
            if getattr(response, "status_code", None) == 429:
                self._backoff_on_429(url)
            # 成功请求逐步解除惩罚（风控会遗忘，我们也该遗忘）
            elif (self.throttle is not None
                  and getattr(response, "status_code", 0) < 400):
                self.throttle.reward(key)
            return response
        finally:
            if proxy:
                self._report_proxy(proxy, response)


class SessionFactory:
    """一次配好 UA / cookie / 代理 / 请求头，产出 requests.Session。"""

    def __init__(
        self,
        ua_pool: UserAgentPool | None = None,
        proxy_pool: ProxyPool | None = None,
        throttle: Throttle | None = None,
        retry_policy: RetryPolicy | None = None,
        default_headers: dict | None = None,
    ):
        self.ua_pool = ua_pool if ua_pool is not None else UserAgentPool()
        self.proxy_pool = proxy_pool if proxy_pool is not None else ProxyPool()
        self.throttle = throttle if throttle is not None else Throttle()
        self.retry_policy = retry_policy if retry_policy is not None else RetryPolicy()
        self.default_headers = dict(default_headers or {})

        self._lock = threading.Lock()
        self._session: ThrottledSession | None = None

    def build(
        self,
        cookies: dict | None = None,
        headers: dict | None = None,
        proxy: str | None = None,
        rotate_ua: bool = True,
    ) -> requests.Session:
        """建一个配好的 Session（实际返回 ThrottledSession）。"""
        if rotate_ua:
            ua = self.ua_pool.pick()
        else:
            ua = self.ua_pool.agents[0]

        merged = self.ua_pool.headers(ua=ua)
        merged.update(self.default_headers)
        if headers:
            merged.update(headers)

        # 显式指定代理时由 fixed_proxy 优先；池子仍传进去，便于上报健康度。
        session = ThrottledSession(
            throttle=self.throttle,
            retry_policy=self.retry_policy,
            proxy_pool=self.proxy_pool,
            fixed_proxy=proxy,
            ua_pool=self.ua_pool,
        )
        session.headers.update(merged)
        if cookies:
            session.cookies.update(cookies)
        if proxy:
            proxies = self.proxy_pool.requests_proxies(proxy)
            if proxies:
                session.proxies.update(proxies)
        return session

    def get(self, url: str, **kwargs) -> requests.Response:
        """便捷方法：走节流 + 重试 + 代理轮换发一次 GET。

        懒建并复用内部 Session（cookie 得以延续）。需要独立会话/独立 cookie
        时直接调 ``build()``。
        """
        with self._lock:
            if self._session is None:
                self._session = self.build()
            session = self._session
        return session.get(url, **kwargs)

    def close(self) -> None:
        """关闭内部复用的 Session（进程/线程退出时可选调用）。"""
        with self._lock:
            session, self._session = self._session, None
        if session is not None:
            session.close()
