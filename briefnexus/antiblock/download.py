"""浏览器内下载 —— 挑战、链接生成、落盘全在同一个浏览器上下文完成。

为什么需要它：
    需要过挑战的站点（如 Cloudflare 后面的文件托管站），静态 HTTP 客户端拿不到
    cf_clearance，导出的 cookie 也未必被接受。稳妥做法是让浏览器自己下载：
    挑战由浏览器过，下载链接由浏览器生成，文件也由浏览器写盘——整条链路没有断点。

与 clearance 的分工：
    download()            主路径：浏览器全流程，不依赖任何 cookie 导出
    clearance + aria2     可选加速：只有验证过 cookie 对被托管站有效时才值得用

设计取舍：
    - 浏览器下载是单连接，比 aria2 多线程慢；但它能过挑战，快慢是次要的
    - 大文件分批由网站决定（多分卷/单文件），本模块只负责「一个 URL → 一个本地文件」
    - 下载失败不重试：重试等于对同一个目标连打，容易被升级成更严的风控
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from pathlib import Path

from briefnexus.antiblock.browser import PersistentBrowser
from briefnexus.antiblock.clearance import looks_challenged

logger = logging.getLogger("briefnexus.download")


@dataclass
class DownloadResult:
    """一次浏览器下载的结果。"""

    url: str
    path: Path | None = None
    bytes_written: int = 0
    ok: bool = False
    error: str = ""
    elapsed_s: float = 0.0

    @property
    def size_mb(self) -> float:
        return round(self.bytes_written / 1024 / 1024, 1)


def download(url: str, dest: str | Path, *,
             profile: str | Path | None = None,
             headless: bool = False,
             challenge_markers: tuple[str, ...] = (),
             challenge_wait_s: float = 8.0,
             click_text: str | None = None,
             click_selector: str | None = None,
             click_timeout_s: float = 20.0,
             settle_ms: int = 1500,
             timeout_ms: int = 30 * 60 * 1000,
             overwrite: bool = False,
             browser: PersistentBrowser | None = None) -> DownloadResult:
    """用浏览器打开 url 并触发下载，保存到 dest。

    dest 若是目录，文件名取浏览器给出的建议名；若是文件路径则原样保存。

    overwrite=False 时，目标文件已存在且非空 → 直接返回 ok（不重复下载；
    断点续传由站点的 Range 支持决定，浏览器下载不提供续传，所以这里只做「跳过」）。

    失败语义：任何环节失败都返回 ok=False + error，不抛异常——批量下载时
    一个分卷失败不该打断其余分卷。
    """
    started = time.monotonic()
    target = Path(dest)
    owns_browser = browser is None

    if target.is_file() and target.stat().st_size > 0 and not overwrite:
        logger.info("目标已存在，跳过下载：%s", target)
        return DownloadResult(url=url, path=target, bytes_written=target.stat().st_size,
                              ok=True, error="", elapsed_s=0.0)

    prof = str(profile or (Path.home() / ".cache" / "briefnexus" / "profiles" / "download"))
    br = browser or PersistentBrowser(prof, headless=headless, accept_downloads=True)
    try:
        br.start()
        page = br._current_page()          # 同包内部：复用已开标签页，不新建上下文
        page.set_default_timeout(timeout_ms)

        try:
            if click_text or click_selector:
                # 托管站形态：先落地页/挑战页，再点按钮才生成文件链接
                page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
                page.wait_for_timeout(settle_ms)
                target = _locate(page, click_text=click_text,
                                 selector=click_selector, timeout_s=click_timeout_s)
                with page.expect_download(timeout=timeout_ms) as dl_info:
                    target.click()
                dl = dl_info.value
            else:
                with page.expect_download(timeout=timeout_ms) as dl_info:
                    page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
                dl = dl_info.value
        except Exception as exc:
            # 可能是挑战页：给挑战一点时间后再看一次页面状态，用于给出可读的错误
            time.sleep(max(0.0, challenge_wait_s))
            html = _safe_html(page)
            if looks_challenged(html, extra_markers=challenge_markers):
                return DownloadResult(url=url, ok=False,
                                      error="下载被挑战页拦截（未通过验证）",
                                      elapsed_s=time.monotonic() - started)
            return DownloadResult(url=url, ok=False,
                                  error=f"未触发下载：{type(exc).__name__}: {exc}",
                                  elapsed_s=time.monotonic() - started)

        suggested = dl.suggested_filename or "download.bin"
        final = target / suggested if target.is_dir() or target.suffix == "" else target
        final.parent.mkdir(parents=True, exist_ok=True)
        dl.save_as(str(final))
        size = final.stat().st_size if final.is_file() else 0
        logger.info("下载完成：%s（%.1f MB）", final.name, size / 1024 / 1024)
        return DownloadResult(url=url, path=final, bytes_written=size, ok=True,
                              elapsed_s=time.monotonic() - started)
    except Exception as exc:
        return DownloadResult(url=url, ok=False,
                              error=f"{type(exc).__name__}: {exc}",
                              elapsed_s=time.monotonic() - started)
    finally:
        if owns_browser:
            br.close()


def _locate(page, *, click_text: str | None, selector: str | None,
           timeout_s: float):
    """找到要点击的元素：优先 CSS 选择器，否则按可见文本模糊匹配。

    文本匹配用 get_by_text(exact=False)，因为托管站的按钮常带图标/额外文字
    （如 "Free Download  ▾"）。
    """
    deadline = time.monotonic() + max(1.0, timeout_s)
    last_err = ""
    while time.monotonic() < deadline:
        try:
            if selector:
                el = page.query_selector(selector)
                if el is not None and el.is_visible():
                    return el
            elif click_text:
                el = page.get_by_text(click_text, exact=False).first
                if el is not None and el.is_visible():
                    return el
        except Exception as exc:
            last_err = f"{type(exc).__name__}: {exc}"
        page.wait_for_timeout(500)
    raise TimeoutError(
        f"没找到可点击元素（selector={selector!r} text={click_text!r}）：{last_err}"
    )


def _safe_html(page) -> str:
    try:
        return page.content() or ""
    except Exception:
        return ""


def download_all(pairs, *, dest_dir: str | Path, **kwargs) -> list[DownloadResult]:
    """批量下载：pairs = [(url, 文件名或 None), ...]，共用一个浏览器。

    共用浏览器的原因：每次新开浏览器都要重新过挑战，而且对站点来说是新设备。
    """
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    prof = str(kwargs.pop("profile", None) or
               (Path.home() / ".cache" / "briefnexus" / "profiles" / "download"))
    br = PersistentBrowser(prof, headless=kwargs.pop("headless", False), accept_downloads=True)
    results: list[DownloadResult] = []
    try:
        br.start()
        for url, name in pairs:
            target = dest / name if name else dest
            results.append(download(url, target, browser=br, **kwargs))
    finally:
        br.close()
    return results
