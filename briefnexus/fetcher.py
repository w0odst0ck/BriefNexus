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
from dataclasses import dataclass, field
from urllib.parse import urlparse

import requests

logger = logging.getLogger("briefnexus.fetch")

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)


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
          proxy: str | None = None) -> Document:
    """抓一个 URL 并抽正文。

    Args:
        url: 目标地址（http/https）
        force_render: 强制走 CDP 渲染（慢，但能过 JS 站）
        max_chars: 正文上限字符数
        timeout: 单次 HTTP 超时秒数
        session: 复用外部 requests.Session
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
    if not _valid_url(url):
        return Document(url=url, status="failed",
                        error="URL 非法或非 http(s)")

    # 凭证归一化（dict 或 list 都接受）
    norm_cookies = _normalize_cookies(cookies)

    # 会话准备：注入凭证，只作用于本次请求
    sess = session or _default_session()
    if headers:
        sess.headers.update(headers)
    if user_agent:
        sess.headers["User-Agent"] = user_agent
    if proxy:
        sess.proxies.update({"http": proxy, "https": proxy})

    # 委托给 GenericUrlCollector，保证与平台侧行为完全一致
    from briefnexus.collectors.generic_url import GenericUrlCollector

    collector = GenericUrlCollector(
        url=url, force_render=force_render,
        max_chars=max_chars, timeout=timeout,
        cookies=norm_cookies,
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


def _valid_url(url: str) -> bool:
    try:
        p = urlparse(url)
        return p.scheme in ("http", "https") and bool(p.netloc)
    except Exception:
        return False


def _default_session() -> requests.Session:
    s = requests.Session()
    s.headers["User-Agent"] = DEFAULT_UA
    return s