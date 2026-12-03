"""进程内一步抓取：给 URL，返回结构化 Document。

不需要起服务、不需要建任务、不需要轮询。

    from briefnexus import fetch

    doc = fetch("https://example.com/article")
    if doc.ok:
        print(doc.title, len(doc.text), doc.method)   # method: static | render

设计约束（与 GenericUrlCollector 同源，避免两套行为漂移）：
  - 抓取三级降级：静态 requests → CDP 渲染 → 明确失败
  - 正文抽取三级：trafilatura → readabilipy → bs4 兜底
  - 失败必须有明确原因，不静默返回空
"""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field

import requests

from briefnexus.core.urlguard import is_safe_url

logger = logging.getLogger("briefnexus.fetch")

# 与 antiblock.UserAgentPool 的首个 UA 对齐：build(rotate_ua=False) 会用它，
# 若这里换成别的版本，UA 与 Sec-Ch-Ua 请求头就会自相矛盾。
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# 默认会话的节流参数：同域第二次请求起最多多等 0.5s，开箱即用且延迟可控。
DEFAULT_MIN_INTERVAL = 0.2
DEFAULT_JITTER = 0.3

# 进程内共享的默认会话（惰性创建，双检锁保证线程安全）。
_shared_session: requests.Session | None = None
_shared_session_lock = threading.Lock()


@dataclass
class Document:
    """一次抓取的结果。"""
    url: str
    status: str = "ok"          # ok | empty | failed
    title: str = ""
    text: str = ""
    method: str = ""            # static | render
    extractor: str = ""         # trafilatura | readabilipy | bs4
    quality: str = "good"       # good | thin
    elapsed_s: float = 0.0
    error: str = ""
    links: list[str] = field(default_factory=list)
    images: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    def __len__(self) -> int:
        return len(self.text)


def fetch(url: str, *, force_render: bool = False, max_chars: int = 50_000,
          timeout: float = 20.0, session: requests.Session | None = None,
          cookies: dict | list | None = None, headers: dict | None = None,
          user_agent: str | None = None,
          proxy: str | None = None,
          allow_private: bool = False) -> Document:
    """抓一个 URL 并抽正文。

    Args:
        url: 目标地址（http/https）
        force_render: 强制走 CDP 渲染（慢，但能过 JS 站）
        max_chars: 正文上限字符数
        timeout: 单次 HTTP 超时秒数
        session: 复用外部 requests.Session
        allow_private: 允许访问回环/私有/链路本地地址。默认 False（防 SSRF）；
            自托管部署要抓本机或内网服务时必须显式传 True。
        cookies: 凭证 cookie。dict{name:value} 或 list[{name,value,domain,path}]
                 ⚠️ 本库**不存储、不管理**凭证 —— 由调用方（应用层）负责
        headers: 额外请求头
        user_agent: 覆盖默认 UA
        proxy: 代理地址，如 "http://127.0.0.1:7890"

    返回 Document。失败时 status != "ok" 且 error 有明确原因，**不抛异常**。

    凭证注入示例（凭证来源由调用方决定，库不关心）:

        from briefnexus import fetch
        doc = fetch(url, cookies={"session": "abc"}, user_agent="...")
    
    """
    # SSRF 防护：拦截回环/私有/链路本地/非 HTTP(S)/无主机名。库层拒绝，
    # 不抛异常，保持 fetch 的「不抛」契约。
    safe, reason = is_safe_url(url, allow_private=allow_private)
    if not safe:
        return Document(url=url, status="failed", error=f"URL 不安全：{reason}")

    # 凭证归一化（dict 或 list 都接受）
    norm_cookies = _normalize_cookies(cookies)

    # 会话准备：未显式传 session 时用进程内共享会话；显式传入则原样使用。
    # ⚠️ 共享单例绝不能被逐次调用改写：headers/proxy 必须走**派生副本**，
    # 否则 A 的 Cookie 会泄到 B，A 的代理会拖住整个进程。
    if session is not None:
        # ⚠️ 调用方的会话：默认**不永久改动**它（有 proxy/cookies 覆盖时复制一份），
        # 否则一次 fetch 就把对方的代理池/cookie jar 改掉，影响后续所有请求。
        need_copy = bool(proxy or cookies or headers or user_agent)
        sess = _copy_session(session) if need_copy else session
        if headers:
            sess.headers.update(headers)
        if user_agent:
            sess.headers["User-Agent"] = user_agent
        if proxy:
            # 与克隆分支同口径：ThrottledSession 优先 fixed_proxy/proxy_pool，
            # 只改 .proxies 会被忽略，必须一并设 fixed_proxy 并清空 proxy_pool。
            sess.proxies.update({"http": proxy, "https": proxy})
            if hasattr(sess, "fixed_proxy"):
                sess.fixed_proxy = proxy
            if hasattr(sess, "proxy_pool"):
                sess.proxy_pool = None
    elif headers or user_agent or proxy or cookies:
        # 有临时覆盖（含 cookies）→ 复制共享会话：
        # 直接往共享会话的 cookie jar 里注入凭证会污染其他并发请求。
        sess = _copy_session(_default_session())
        if headers:
            sess.headers.update(headers)
        if user_agent:
            sess.headers["User-Agent"] = user_agent
        if proxy:
            # ⚠️ ThrottledSession 优先用 fixed_proxy/proxy_pool，光改 .proxies 会被覆盖；
            # 必须同时设 fixed_proxy 并清空 proxy_pool，否则临时 proxy 静默失效。
            sess.proxies.update({"http": proxy, "https": proxy})
            if hasattr(sess, "fixed_proxy"):
                sess.fixed_proxy = proxy
            if hasattr(sess, "proxy_pool"):
                sess.proxy_pool = None
    else:
        sess = _default_session()

    # 委托给 GenericUrlCollector，保证与平台侧行为完全一致
    from briefnexus.collectors.generic_url import GenericUrlCollector

    collector = GenericUrlCollector(
        url=url, force_render=force_render,
        max_chars=max_chars, timeout=timeout,
        cookies=norm_cookies, allow_private=allow_private,
    )
    try:
        items = collector.crawl(sess)
    except Exception as e:                        # 采集器本身承诺不抛，这里兜底
        logger.exception("fetch 未预期异常")
        return Document(url=url, status="failed", error=f"{type(e).__name__}: {e}")

    if not items:
        return Document(url=url, status="failed",
                        error="抓取失败（无内容）—— 可能被反爬或站点不可达")

    item = items[0]
    raw = item.raw_data or {}
    text = raw.get("text") or ""

    if not text:
        return Document(url=url, status="empty", title=item.title,
                        method=raw.get("method", ""), extractor=raw.get("extractor", ""),
                        elapsed_s=raw.get("elapsed_s", 0.0),
                        error="页面已抓到但正文抽取为空（可能是纯 JS 站或需登录）")

    return Document(
        url=url, status="ok", title=item.title, text=text,
        method=raw.get("method", ""), extractor=raw.get("extractor", ""),
        quality=raw.get("quality", "good"),
        elapsed_s=raw.get("elapsed_s", 0.0),
        links=raw.get("links", []) or [], images=raw.get("images", []) or [],
    )


def _normalize_cookies(cookies: dict | list | None) -> dict | None:
    """统一成 requests 用的 {name: value}。

    接受两种形态：
      dict  —— {"a": "1"}（调用方自己从存储里取的）
      list  —— [{"name": "a", "value": "1", ...}]（浏览器导出格式）
    """
    if not cookies:
        return None
    if isinstance(cookies, dict):
        return {str(k): str(v) for k, v in cookies.items() if v is not None}
    out = {}
    for c in cookies:
        if isinstance(c, dict) and c.get("name") and c.get("value") is not None:
            out[str(c["name"])] = str(c["value"])
    return out or None


def _copy_session(src: requests.Session) -> requests.Session:
    """轻量副本：共享节流器/连接池，但头部、代理、cookie 互相隔离。

    用途：fetch() 有临时 headers/UA/proxy 覆盖时，**不能改写共享单例会**，
    否则 A 的 Cookie 会泄给 B。复制比临时改回更可靠（异常路径也不会漏复原）。
    """
    try:
        clone = type(src)()
    except Exception:
        clone = requests.Session()
    clone.headers.clear()
    clone.headers.update(src.headers)
    clone.proxies = dict(src.proxies)
    clone.cookies = requests.cookies.merge_cookies(
        requests.cookies.RequestsCookieJar(), src.cookies)
    # 全新 Session 自带 adapters；**不要**复用源的 adapters：
    # 那样会与共享会话共用一个连接池，而克隆后续可能改 fixed_proxy/清 proxy_pool，
    # 造成代理设置与连接池池化对象不匹配。连接复用收益远小于行为正确。
    # （如有需要，可后续改成按 host 分片复用，但不要跨代理配置共用。）
    # antiblock 的 ThrottledSession 把状态存在这五个属性上（节流/重试/代理池/UA池）
    for attr in ("throttle", "retry_policy", "proxy_pool", "fixed_proxy", "ua_pool"):
        if hasattr(src, attr):
            try:
                setattr(clone, attr, getattr(src, attr))
            except (AttributeError, TypeError):
                pass
    return clone


def _default_session() -> requests.Session:
    """返回进程内共享的默认会话（ThrottledSession，惰性创建且线程安全）。"""
    global _shared_session
    if _shared_session is not None:
        return _shared_session
    with _shared_session_lock:
        if _shared_session is None:
            _shared_session = _build_shared_session()
    return _shared_session


def _build_shared_session() -> requests.Session:
    """用 antiblock 构建默认会话：轻节流 + 抖动 + UA 池，开箱即用。

    显式传入 ``session`` 的调用方不会经过这里——外部会话原样使用，不做包装，
    以保证行为可预测。
    """
    from briefnexus.antiblock import SessionFactory, Throttle

    factory = SessionFactory(
        throttle=Throttle(min_interval=DEFAULT_MIN_INTERVAL, jitter=DEFAULT_JITTER),
        default_headers={"User-Agent": DEFAULT_UA},
    )
    return factory.build(rotate_ua=False)