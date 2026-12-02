"""通用反爬工具集（BF 层）。

只放站点无关的机制：节流、重试、UA 池、代理池、会话工厂。签名算法、API
端点、响应字段、凭证存储属于应用层（RC），不要往这里加。

快速开始::

    from briefnexus.antiblock import SessionFactory, Throttle

    sf = SessionFactory(throttle=Throttle(min_interval=1.5, jitter=0.5))
    sess = sf.build()
    resp = sess.get("https://example.com")
"""
from briefnexus.antiblock.proxy import ProxyPool
from briefnexus.antiblock.retry import RetryableError, RetryPolicy, with_retry
from briefnexus.antiblock.session import SessionFactory, ThrottledSession
from briefnexus.antiblock.throttle import Throttle
from briefnexus.antiblock.useragent import DEFAULT_AGENTS, UserAgentPool

__all__ = [
    "DEFAULT_AGENTS",
    "ProxyPool",
    "RetryPolicy",
    "RetryableError",
    "SessionFactory",
    "Throttle",
    "ThrottledSession",
    "UserAgentPool",
    "with_retry",
]
