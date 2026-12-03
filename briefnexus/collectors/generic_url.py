"""通用 URL 采集器 — 输入任意网址，自动选路抓取并抽取正文。

三级降级（实测依据 2026-11-25）：
  ① 静态 requests 抓取（0.1-2s）—— 覆盖约 70% 站点（cninfo/eastmoney/sspai）
  ② 内容不足 → CDP 渲染（15-20s）—— 覆盖约 20%（依赖 JS 的站）
  ③ 仍不足 → 明确失败并说明原因（SPA/反爬/需登录，如 36kr）

正文抽取三级：
  ① trafilatura（主）—— 学术级抽取，保留段落/标题结构
  ② readabilipy（备）—— Mozilla readability 移植，覆盖 trafilatura 失败场景
  ③ BeautifulSoup 去噪（兜底）—— 零依赖，质量较低但绝不返回空

设计约束：
  - crawl 永不抛异常（采集器协议）
  - 失败必须有明确 error，不静默返回空（nag 假绿灯教训）
  - 单 URL 采集，不做批量（批量由调用方循环）
"""
from __future__ import annotations

import logging
import re
import time
from typing import ClassVar
from urllib.parse import urljoin, urlparse, urlsplit

import requests
from bs4 import BeautifulSoup

from briefnexus.core.base import BaseCollector, NewsItem

logger = logging.getLogger("briefnexus.generic_url")

# 正文足够的判定阈值（字符数）——低于此值触发降级
MIN_STATIC_CHARS = 500
# 单次抓取上限（字符数），防超大页面撑爆内存
MAX_CHARS = 50_000
# 手动跟重定向的上限（与 requests 默认一致）。每跳都要过 SSRF 校验，
# 所以必须有硬上限，防止重定向链无限循环。
MAX_REDIRECTS = 10
# 提取链接上限
MAX_LINKS = 200
# 429 限流重试：退避指数 + 遵守 Retry-After，但不无限等
MAX_429_RETRY = 2            # 最多重试 2 次（共 3 次请求）
RETRY_429_BASE = 2.0         # 首次退避秒数
RETRY_429_CAP = 30.0         # 单次退避上限，再长就该直接报错
RETRY_AFTER_CAP = 60.0       # 服务端 Retry-After 上限（防被挂几分钟）

def _parse_retry_after(headers) -> float | None:
    """解析 Retry-After（秒数形式）；非法/缺失返回 None。

    只支持 delta-seconds 形式（多数 API 用它）；HTTP-date 形式这里不解析，
    返回 None 让调用方走指数退避。
    """
    if not headers:
        return None
    raw = None
    for k in ("Retry-After", "retry-after"):
        if k in headers:
            raw = headers[k]
            break
    if raw is None:
        return None
    try:
        return min(max(float(str(raw).strip()), 0.0), RETRY_AFTER_CAP)
    except (TypeError, ValueError):
        return None


DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)


class GenericUrlCollector(BaseCollector):
    """任意 URL → NewsItem（type=page，正文/链接/图片放 raw_data）"""

    source_name = "generic_url"
    display_name = "通用网址采集"
    domains = ["generic"]

    PARAM_SCHEMA: ClassVar[dict] = {
        "url": {"type": "str", "required": True, "desc": "目标网址（http/https）"},
        "force_render": {"type": "bool", "default": False,
                         "desc": "强制用 CDP 渲染（慢但能过 JS 站）"},
        "max_chars": {"type": "int", "default": MAX_CHARS,
                      "min": 1000, "max": 200000, "desc": "正文上限字符数"},
        "include_links": {"type": "bool", "default": True, "desc": "是否提取页面链接"},
        "include_images": {"type": "bool", "default": True, "desc": "是否提取图片地址"},
        "timeout": {"type": "float", "default": 20.0, "min": 5, "max": 120},
        "max_age": {"type": "int", "default": 7, "min": 1, "max": 90},
    }

    def __init__(self, url: str = "", force_render: bool = False,
                 max_chars: int = MAX_CHARS, include_links: bool = True,
                 include_images: bool = True, timeout: float = 20.0,
                 max_age: int = 7, cookies: dict | None = None,
                 allow_private: bool = False, **kwargs):
        super().__init__(max_age=max_age)
        self.url = (url or "").strip()
        self.force_render = bool(force_render)
        self.max_chars = int(max_chars)
        self.include_links = bool(include_links)
        self.include_images = bool(include_images)
        self.timeout = float(timeout)
        self.cookies = cookies or None   # 调用方注入，本类不存储不持久化
        # 与 fetch() 同名参数：渲染路径的 SSRF 校验必须跟调用方意图一致，
        # 否则 allow_private=True 的静态请求会在回落渲染时被误杀。
        self.allow_private = bool(allow_private)
        self._http_error = 0        # 静态/渲染任一路径遇到的 HTTP 错误码（0=无）
        self._fail_reason = ""      # 失败原因（给上层/调用方看，不含敏感信息）
        self._retry_after = None    # 429 时服务端给的 Retry-After（秒）

    # ---------- 主流程 ----------

    def crawl(self, sess) -> list[NewsItem]:
        """永不抛异常。失败返回 [] 并记 error 日志。"""
        if not self._valid_url(self.url):
            logger.error("URL 非法或非 http(s)：%r", self.url[:120])
            return []

        started = time.time()
        html = ""
        method = ""

        # ① 静态抓取（除非强制渲染）
        if not self.force_render:
            html, _status = self._fetch_static(sess)
            method = "static"

        # ①a 429 限流 → 按退避重试静态抓取（渲染同样会被限流，没必要降级）
        if not self.force_render and self._http_error == 429:
            retries = 0
            while retries < MAX_429_RETRY:
                delay = self._backoff_seconds(retries)
                logger.warning("遇到 429 限流，%.1fs 后重试（第 %d/%d 次）：%s",
                               delay, retries + 1, MAX_429_RETRY, self.url[:80])
                time.sleep(delay)
                retries += 1
                self._http_error = 0
                self._retry_after = None
                html, _status = self._fetch_static(sess)
                if self._http_error != 429:
                    break
            if self._http_error == 429:
                return [self._error_item(
                    f"目标持续限流（HTTP 429），已重试 {MAX_429_RETRY} 次")]

        # ①b 明确的客户端/服务端错误 → 直接失败，不进渲染降级
        # 404/410 渲染还是 404，白白多等几十秒
        if self._http_error >= 400 and self._http_error != 429:
            logger.error("目标返回 HTTP %d，跳过渲染降级：%s",
                         self._http_error, self.url[:100])
            # 保持「永不抛异常」契约：返回带错误的空 Item，上层据此给可读原因
            self._fail_reason = f"HTTP {self._http_error}"
            return [self._error_item(f"目标返回 HTTP {self._http_error}")]

        # ② 静态不足 → 渲染降级
        text_probe = self._extract(html)[0] if html else ""
        need_render = self.force_render or len(text_probe) < MIN_STATIC_CHARS

        if need_render:
            rendered = self._fetch_render()
            if rendered:
                render_text = self._extract(rendered)[0]
                # 渲染结果更好才替换（避免渲染反而不如静态）
                if len(render_text) > len(text_probe):
                    html, method = rendered, "render"
                else:
                    logger.info("渲染内容未优于静态（%d vs %d 字），保留静态",
                                len(render_text), len(text_probe))
            elif not html:
                logger.error("静态与渲染均失败：%s", self.url[:120])
                return []

        if not html:
            logger.error("抓取失败（无内容）：%s", self.url[:120])
            return []

        # ③ 正文抽取（三级）
        text, extractor = self._extract(html)
        full_chars = len(text)
        truncated = full_chars > self.max_chars
        if truncated:
            logger.info("正文 %d 字超过上限 %d，已截断", full_chars, self.max_chars)
            text = text[: self.max_chars]
        soup = BeautifulSoup(html, "html.parser")
        title = self._title(soup)

        elapsed = round(time.time() - started, 2)
        if not text:
            logger.error("正文抽取为空（%s）：%s", extractor, self.url[:120])
            # 仍返回一条含 title 的条目，让调用方知道抓到页面但无正文
            return [self._make_item(title, "", method, extractor, elapsed, soup)]

        # 内容过少时给出明确提示（而非让调用方以为抓到的是全部）
        # 典型场景：JS 渲染站 + 环境无 playwright → 静态只能拿到壳
        quality = "good" if len(text) >= MIN_STATIC_CHARS else "thin"
        if quality == "thin":
            logger.warning("正文过少（%d 字）：%s —— 可能是 JS 站，且本环境渲染不可用",
                           len(text), self.url[:60])

        logger.info("抓取成功 %s | %s/%s | %d 字 | %.2fs",
                    self.url[:60], method, extractor, len(text), elapsed)
        return [self._make_item(title, text, method, extractor, elapsed, soup, quality,
                                full_chars=full_chars)]

    # ---------- 抓取 ----------

    def _fetch_static(self, sess) -> tuple[str, int]:
        """静态抓取。关闭自动重定向，逐跳校验后再跟——否则首跳公网 + 二跳内网
        （302 Location: http://169.254.169.254/）就能绕过入口处的 SSRF 检查。"""
        try:
            from briefnexus.core.urlguard import is_safe_url
        except ImportError as exc:                                  # pragma: no cover
            # 安全边界上不能 fail-open：守卫不可用时就**不访问**目标
            logger.error("SSRF 守卫不可用，拒绝抓取：%s", exc)
            self._fail_reason = "SSRF 守卫不可用"
            return "", 0

        allow_private = getattr(self, "allow_private", False)
        # 首跳校验（fetch() 里也做过，这里兜采集器被直接实例化的路径）
        safe, reason = is_safe_url(self.url, allow_private=allow_private)
        if not safe:
            logger.warning("静态抓取拒绝（SSRF 防护）：%s — %s", reason, self.url[:80])
            self._fail_reason = f"URL 不安全：{reason}"
            return "", 0

        try:
            headers = {"User-Agent": DEFAULT_UA,
                       "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                       "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"}
            # 关自动重定向，手动逐跳校验
            r = sess.get(self.url, timeout=self.timeout, headers=headers,
                         cookies=self.cookies, allow_redirects=False)
            hops = 0
            # 用状态码判重定向（不依赖 resp.is_redirect 属性，便于测试替身与不同实现）
            while r.status_code in (301, 302, 303, 307, 308) and hops < MAX_REDIRECTS:
                nxt = r.headers.get("Location", "")
                nxt = requests.compat.urljoin(r.url, nxt) if nxt else ""
                if not nxt:
                    break
                safe, reason = is_safe_url(nxt, allow_private=allow_private)
                if not safe:
                    logger.warning("重定向目标拒绝（SSRF 防护）：%s → %s", reason, nxt[:80])
                    self._fail_reason = f"URL 不安全（重定向）：{reason}"
                    self._http_error = 0
                    return "", 0
                hops += 1
                # 跨域重定向时不得继续带原站 cookie（否则凭证会泄漏给第三方）
                # cookie 只跟随「入口主机」。self.cookies 是调用方给最初 URL 的凭证，
                # 一旦 A→B 发生跨域，后续即便 B→B2 同站也不能把 A 的凭证发给 B。
                # 故基准恒为 self.url，不随跳转漂移（漂移会造成凭证泄漏）。
                # 用 hostname 而非 netloc：netloc 会带上 user:pass@ 与端口。
                same_host = urlsplit(nxt).hostname == urlsplit(self.url).hostname
                hop_cookies = self.cookies if same_host else None
                r = sess.get(nxt, timeout=self.timeout, headers=headers,
                             cookies=hop_cookies, allow_redirects=False)
            if r.status_code in (301, 302, 303, 307, 308):
                logger.warning("重定向次数超出上限（%d），放弃：%s", MAX_REDIRECTS, self.url[:80])
                return "", 0
            r.raise_for_status()
            # 部分中文站声明错误编码，用 apparent_encoding 兜底
            if not r.encoding or r.encoding.lower() in ("iso-8859-1", "ascii"):
                r.encoding = r.apparent_encoding or "utf-8"
            return r.text, r.status_code
        except requests.HTTPError as e:
            logger.warning("静态抓取 HTTP 错误：%s", e)
            # 记下状态码：404/410 这类「页面本来就不存在」不该反复重试或渲染
            if e.response is not None:
                self._http_error = e.response.status_code
                if self._http_error == 429:
                    self._retry_after = _parse_retry_after(
                        getattr(e.response, "headers", None))
            return "", 0
        except requests.RequestException as e:
            logger.warning("静态抓取失败（%s）：%s", type(e).__name__, e)
            return "", 0

    def _fetch_render(self) -> str:
        """CDP 渲染。失败返回空串（绝不抛异常）。

        ⚠️ 这里必须再做一次 SSRF 校验：渲染器会带着浏览器直接访问 url，
        ``fetch(url, force_render=True)`` 或静态抓取回落都能绕开 fetcher 层的守卫。
        校验放在真正发起请求之前，拒绝时按「抓取失败」返回空串。
        """
        try:
            from briefnexus.core.urlguard import is_safe_url
        except ImportError as e:
            logger.warning("urlguard 不可用：%s", e)
            return ""
        safe, reason = is_safe_url(self.url, allow_private=getattr(self, "allow_private", False))
        if not safe:
            logger.warning("渲染拒绝（SSRF 防护）：%s — %s", reason, self.url[:80])
            self._http_error = 0
            return ""
        try:
            from briefnexus.core.render import RenderExecutor
        except ImportError as e:
            logger.warning("渲染模块不可用：%s", e)
            return ""
        try:
            ex = RenderExecutor(default_timeout=max(30.0, self.timeout))
            result = ex.render(self.url, cookies=self._render_cookies(),
                               allow_private=getattr(self, "allow_private", False))
            if result.ok and result.html:
                # 渲染也会拿到 4xx/5xx 的错误页（如 404 提示），只判 ok 会把
                # 「页面不存在」当成抓取成功返回给调用方。
                code = result.status_code or 0
                if code >= 400:
                    logger.warning("渲染返回 HTTP %d，视为失败：%s", code, self.url[:80])
                    self._http_error = code
                    return ""
                return result.html
            logger.warning("渲染失败：%s", (result.error or "")[:120])
            return ""
        except Exception as e:      # 渲染模块任何异常都不得中断采集
            logger.warning("渲染异常：%s", e)
            return ""

    # ---------- 正文抽取（三级） ----------

    def _extract(self, html: str) -> tuple[str, str]:
        """返回 (正文, 抽取器名)。三级降级，绝不返回 None。"""
        if not html:
            return "", "none"

        # ① trafilatura
        try:
            import trafilatura
            # 不用 favor_precision：实测会把 eastmoney 正文从 1319 字压到 138 字
            # （列表页/新闻列表结构被当成噪声剔除）。默认参数最均衡。
            text = trafilatura.extract(
                html, include_comments=False, include_tables=True,
                include_images=False)
            if text and text.strip():
                return self._clean(text), "trafilatura"
        except Exception as e:
            logger.debug("trafilatura 失败：%s", e)

        # ② readabilipy（Mozilla readability 移植）
        try:
            from readabilipy import simple_json_from_html_string
            article = simple_json_from_html_string(html, use_readability=False)
            plain = article.get("plain_text") or []
            text = "\n\n".join(p.get("text", "") for p in plain if p.get("text"))
            if text.strip():
                return self._clean(text), "readabilipy"
        except Exception as e:
            logger.debug("readabilipy 失败：%s", e)

        # ③ BeautifulSoup 去噪兜底
        try:
            soup = BeautifulSoup(html, "html.parser")
            for tag in soup(["script", "style", "nav", "footer", "header",
                             "aside", "form", "noscript", "iframe"]):
                tag.decompose()
            body = soup.body or soup
            text = body.get_text("\n", strip=True)
            return self._clean(text), "bs4"
        except Exception as e:
            logger.warning("bs4 兜底也失败：%s", e)
            return "", "none"

    @staticmethod
    def _clean(text: str) -> str:
        """压缩空白，去掉过短的行（导航/按钮碎片）"""
        lines = []
        for raw in text.splitlines():
            line = re.sub(r"[ \t\u3000]+", " ", raw).strip()
            # 保留 >=6 字的行（过滤单字导航）
            if len(line) >= 6:
                lines.append(line)
        return "\n".join(lines)

    @staticmethod
    def _title(soup: BeautifulSoup) -> str:
        if soup.title and soup.title.string:
            return soup.title.string.strip()[:300]
        h1 = soup.find("h1")
        if h1:
            return h1.get_text(strip=True)[:300]
        return ""

    # ---------- 辅助 ----------

    def _backoff_seconds(self, attempt: int) -> float:
        """429 退避时长：优先听 Retry-After，否则指数退避，均受上限约束。"""
        if self._retry_after is not None:
            return self._retry_after
        return min(RETRY_429_BASE * (2 ** attempt), RETRY_429_CAP)

    def _render_cookies(self) -> list[dict] | None:
        """dict{name:value} → playwright 的 add_cookies 格式。

        渲染器要 list[dict]（含 domain/path），而注入进来的常是简单 dict。
        domain 不写会让 playwright 按当前页自动推断，这里显式给目标域更稳。
        """
        if not self.cookies:
            return None
        if isinstance(self.cookies, list):
            return self.cookies or None
        from urllib.parse import urlparse
        host = urlparse(self.url).hostname or ""
        return [{"name": k, "value": str(v), "domain": host, "path": "/"}
                for k, v in self.cookies.items()]

    def _error_item(self, reason: str) -> NewsItem:
        """失败产物：一条 type=error 的 Item，把原因带给上层。

        平台在 items 非空时不会判 source_empty，调用方能从 raw_data.error
        看到具体原因（HTTP 404 / 反爬 / 超时），而不是笼统的 source_empty。
        """
        item = NewsItem(title=f"[抓取失败] {self.url[:80]}", url=self.url,
                        source=self.source_name, domain="", type="error")
        item.raw_data = {"text": "", "error": reason, "method": "none",
                         "extractor": "none", "elapsed_s": 0, "quality": "none"}
        return item

    def _make_item(self, title: str, text: str, method: str,
                   extractor: str, elapsed: float,
                   soup: BeautifulSoup, quality: str = "good",
                   full_chars: int | None = None) -> NewsItem:
        base = self.url
        raw = {
            "url": self.url,
            "method": method,           # static | render
            "extractor": extractor,     # trafilatura | readabilipy | bs4
            "elapsed_s": elapsed,
            "text": text,
            "text_chars": len(text),
            # good=内容充实；thin=可能只抓到页面壳（JS 站且渲染不可用）
            "quality": quality,
        }
        # 截断标记：调用方需要知道拿到的是全文还是前 N 字
        if full_chars is not None and full_chars > len(text):
            raw["truncated"] = True
            raw["full_chars"] = full_chars
        if self.include_links:
            raw["links"] = self._links(soup, base)
        if self.include_images:
            raw["images"] = self._images(soup, base)

        return NewsItem(
            title=title or self.url,
            url=self.url,
            summary=text[:300],
            source=self.display_name,
            domain="generic",
            type="page",
            raw_data=raw,
        )

    @staticmethod
    def _links(soup: BeautifulSoup, base: str) -> list[dict]:
        seen, out = set(), []
        for a in soup.find_all("a", href=True):
            href = urljoin(base, a["href"].strip())
            if not href.startswith(("http://", "https://")) or href in seen:
                continue
            text = a.get_text(strip=True)[:120]
            if not text:
                continue
            seen.add(href)
            out.append({"text": text, "href": href})
            if len(out) >= MAX_LINKS:
                break
        return out

    @staticmethod
    def _images(soup: BeautifulSoup, base: str) -> list[dict]:
        seen, out = set(), []
        for img in soup.find_all("img", src=True):
            src = urljoin(base, img["src"].strip())
            if not src.startswith(("http://", "https://")) or src in seen:
                continue
            seen.add(src)
            out.append({"src": src, "alt": (img.get("alt") or "").strip()[:200]})
            if len(out) >= MAX_LINKS:
                break
        return out

    @staticmethod
    def _valid_url(url: str) -> bool:
        if not url:
            return False
        try:
            p = urlparse(url)
            return p.scheme in ("http", "https") and bool(p.netloc)
        except ValueError:
            return False